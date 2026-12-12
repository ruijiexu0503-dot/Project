#!/usr/bin/env python3
"""Generate gain-free outcome preferences for every Training QA.

State trajectories are teacher-forced only by terminal Target recall. Candidate
rollouts themselves use a frozen, target-blind query/node cosine policy over the
already frozen directed graph. No Validation/Test record is read.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path

import numpy as np

from build_retrieval_outcome_preferences import dump, propose, rollout, rows, sha


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--train", type=Path, required=True)
    parser.add_argument("--all-qa", type=Path, required=True)
    parser.add_argument("--canonical", type=Path, required=True)
    parser.add_argument("--graph", type=Path, required=True)
    parser.add_argument("--node-vectors", type=Path, required=True)
    parser.add_argument("--query-vectors", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--dense-k", type=int, default=48)
    parser.add_argument("--output-k", type=int, default=5)
    parser.add_argument("--candidate-eval-k", type=int, default=64)
    parser.add_argument("--discounted-recall-weight", type=float, default=0.1,
                        help="tie-break terminal recall by rewarding earlier Target discovery")
    args = parser.parse_args()
    if args.output.exists():
        parser.error(f"output already exists: {args.output}")
    if min(args.dense_k, args.output_k, args.candidate_eval_k) < 1:
        parser.error("all K values must be positive")
    if not 0 <= args.discounted_recall_weight < 1:
        parser.error("--discounted-recall-weight must be in [0,1)")

    train = rows(args.train)
    all_qa = rows(args.all_qa)
    qa_index = {row["draft_id"]: index for index, row in enumerate(all_qa)}
    canonical = rows(args.canonical)
    canonical_ids = [row["canonical_node_id"] for row in canonical]
    global_index = {node: index for index, node in enumerate(canonical_ids)}
    train_docs = {doc for row in train for doc in row["document_ids"]}
    train_ids = [row["canonical_node_id"] for row in canonical if row["document_id"] in train_docs]
    allowed = set(train_ids)
    local_index = {node: index for index, node in enumerate(train_ids)}
    global_rows = np.asarray([global_index[node] for node in train_ids], dtype=np.int64)
    node_vectors = np.load(args.node_vectors, mmap_mode="r", allow_pickle=False)
    query_vectors = np.load(args.query_vectors, mmap_mode="r", allow_pickle=False)
    if node_vectors.shape[0] != len(canonical) or query_vectors.shape[0] != len(all_qa):
        raise ValueError("embedding rows do not match canonical/all-QA order")
    corpus_vectors = np.asarray(node_vectors[global_rows], dtype=np.float32)

    adjacency = defaultdict(list)
    graph_scanned = graph_retained = 0
    with args.graph.open(encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            graph_scanned += 1
            edge = json.loads(line)
            if edge["source_id"] in allowed and edge["target_id"] in allowed:
                adjacency[edge["source_id"]].append(edge["target_id"])
                graph_retained += 1
    for source in adjacency:
        adjacency[source] = tuple(sorted(set(adjacency[source])))

    output = []
    counts = Counter()
    by_target_count = defaultdict(Counter)
    for query_number, record in enumerate(train):
        draft_id = record["draft_id"]
        query = np.asarray(query_vectors[qa_index[draft_id]], dtype=np.float32)
        similarities = corpus_vectors @ query
        top = min(args.dense_k, len(similarities))
        shortlist = np.argpartition(-similarities, top - 1)[:top]
        shortlist = shortlist[np.lexsort((shortlist, -similarities[shortlist]))]
        dense = [train_ids[index] for index in shortlist]
        targets = set(record["target_node_ids"])
        selected = []
        query_preferences = 0
        for state_number in range(args.output_k):
            candidates = propose(dense, selected, adjacency, allowed)
            if not candidates or len(selected) >= args.output_k:
                break
            route_candidates = {
                node for source in selected for node in adjacency.get(source, ())
                if node in allowed and node not in selected
            }
            # Evaluate all currently available Gold nodes, the strongest route
            # candidates, and the strongest remaining candidates. This keeps the
            # procedure bounded without hiding a reachable annotated target.
            mandatory = [node for node in candidates if node in targets]
            route_ranked = sorted(
                route_candidates.intersection(candidates),
                key=lambda node: (-float(similarities[local_index[node]]), node),
            )[:args.candidate_eval_k // 2]
            global_ranked = sorted(
                candidates,
                key=lambda node: (-float(similarities[local_index[node]]), node),
            )
            evaluated = []
            seen = set()
            for node in mandatory + route_ranked + global_ranked:
                if node not in seen:
                    evaluated.append(node)
                    seen.add(node)
                if len(evaluated) >= args.candidate_eval_k and all(
                    target in seen for target in mandatory
                ):
                    break

            results = []
            for candidate in evaluated:
                terminal, trace = rollout(
                    candidate, selected, dense, similarities, local_index,
                    adjacency, allowed, args.output_k,
                )
                hits = targets.intersection(terminal)
                acquired = set(selected).intersection(targets)
                discounted_sum = weight_sum = 0.0
                for step, node in enumerate(trace):
                    acquired.add(node)
                    weight = 0.8 ** step
                    discounted_sum += weight * (len(acquired) / len(targets))
                    weight_sum += weight
                discounted_recall = discounted_sum / weight_sum if weight_sum else 0.0
                terminal_recall = len(hits) / len(targets)
                results.append({"candidate": candidate, "hits": hits, "trace": trace,
                                "reward": terminal_recall,
                                "discounted_recall": discounted_recall,
                                "utility": terminal_recall + args.discounted_recall_weight * discounted_recall})
            best_utility = max(result["utility"] for result in results)
            best = [result for result in results if result["utility"] == best_utility]
            worse = [result for result in results if result["utility"] < best_utility]
            preferred = dispreferred = None
            if worse:
                # Prefer a route endpoint when it achieves the best outcome; if
                # not, choose a route endpoint as the lower outcome. This creates
                # direct edge supervision without changing rewards.
                preferred = min(best, key=lambda result: (
                    result["candidate"] not in route_candidates,
                    result["candidate"] not in targets,
                    -float(similarities[local_index[result["candidate"]]]),
                    result["candidate"],
                ))
                dispreferred = min(worse, key=lambda result: (
                    result["candidate"] not in route_candidates,
                    result["reward"],
                    float(similarities[local_index[result["candidate"]]]),
                    result["candidate"],
                ))
                output.append({
                    "preference_id": f"retrieval_outcome_full::{len(output):07d}",
                    "draft_id": draft_id,
                    "selected_ids": list(selected),
                    "preferred_candidate_id": preferred["candidate"],
                    "dispreferred_candidate_id": dispreferred["candidate"],
                    "preferred_terminal_target_ids": sorted(preferred["hits"]),
                    "dispreferred_terminal_target_ids": sorted(dispreferred["hits"]),
                    "preferred_terminal_recall": preferred["reward"],
                    "dispreferred_terminal_recall": dispreferred["reward"],
                    "preferred_discounted_recall": preferred["discounted_recall"],
                    "dispreferred_discounted_recall": dispreferred["discounted_recall"],
                    "preferred_outcome_utility": preferred["utility"],
                    "dispreferred_outcome_utility": dispreferred["utility"],
                    "reward_margin": preferred["utility"] - dispreferred["utility"],
                    "preferred_rollout_trace": preferred["trace"],
                    "dispreferred_rollout_trace": dispreferred["trace"],
                    "retrieval_budget": args.output_k,
                    "dense_k": args.dense_k,
                    "evaluated_candidates": len(evaluated),
                    "preferred_is_route_candidate": preferred["candidate"] in route_candidates,
                    "dispreferred_is_route_candidate": dispreferred["candidate"] in route_candidates,
                    "rollout_policy": "frozen_query_node_cosine_greedy_target_blind_v1",
                    "state_policy": "terminal_target_recall_teacher_trajectory_v1",
                    "label_source": "strict terminal target recall comparison; no gain; ties masked",
                })
                query_preferences += 1
                counts["preferences"] += 1
                counts["nonempty_preferences"] += bool(selected)
                counts["route_preferences"] += bool(route_candidates.intersection(
                    {preferred["candidate"], dispreferred["candidate"]}
                ))
            else:
                counts["tied_states"] += 1

            # Follow the strict outcome winner. When all candidates tie, advance
            # only through a currently reachable Gold node; otherwise stop.
            if preferred is not None:
                next_node = preferred["candidate"]
            else:
                reachable_targets = [node for node in candidates if node in targets and node not in selected]
                if not reachable_targets:
                    break
                next_node = min(
                    reachable_targets,
                    key=lambda node: (-float(similarities[local_index[node]]), node),
                )
            if next_node in selected:
                break
            selected.append(next_node)
        counts["questions_with_preferences"] += query_preferences > 0
        counts["questions_without_preferences"] += query_preferences == 0
        by_target_count[str(len(targets))]["questions"] += 1
        by_target_count[str(len(targets))]["preferences"] += query_preferences
        if (query_number + 1) % 100 == 0:
            print(json.dumps({"queries": query_number + 1, **counts}), flush=True)

    args.output.mkdir(parents=True)
    dump(args.output / "retrieval_outcome_preferences.jsonl", output)
    report = {
        "version": "retrieval_outcome_preferences_full_train_v2",
        "training_only": True,
        "training_queries": len(train),
        "gain_labels_used": False,
        "raw_retrieval_rank_used_as_truth": False,
        "counts": dict(counts),
        "by_target_node_count": {key: dict(value) for key, value in sorted(by_target_count.items())},
        "dense_k": args.dense_k, "output_k": args.output_k,
        "candidate_eval_k": args.candidate_eval_k,
        "discounted_recall_weight": args.discounted_recall_weight,
        "graph_edges_scanned": graph_scanned,
        "training_graph_edges_retained": graph_retained,
        "input_hashes": {
            "train": sha(args.train), "all_qa": sha(args.all_qa),
            "canonical": sha(args.canonical), "graph": sha(args.graph),
            "node_vectors": sha(args.node_vectors), "query_vectors": sha(args.query_vectors),
        },
        "leakage_policy": "only Training JSONL is loaded for states/targets; Validation/Test are absent",
    }
    (args.output / "retrieval_outcome_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
