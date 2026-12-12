#!/usr/bin/env python3
"""Build gain-free pair preferences from counterfactual retrieval outcomes.

Candidates come from the already frozen graph/dense retrieval process.  Gold is
used only to score the terminal selected set; it never changes the graph or the
rollout policy.  Ties remain unlabeled.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path

import numpy as np


def rows(path):
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def sha(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def dump(path, values):
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        for value in values:
            handle.write(json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n")
    temporary.replace(path)


def propose(dense, selected, adjacency, allowed):
    seen = set(selected)
    result = []
    for node in dense:
        if node in allowed and node not in seen:
            result.append(node)
            seen.add(node)
    for source in sorted(selected):
        for node in adjacency.get(source, ()):
            if node in allowed and node not in seen:
                result.append(node)
                seen.add(node)
    return result


def rollout(first, selected, dense, similarities, index, adjacency, allowed, output_k):
    chosen = list(selected)
    if first in chosen:
        raise ValueError("first action is already selected")
    chosen.append(first)
    trace = [first]
    while len(chosen) < output_k:
        candidates = propose(dense, chosen, adjacency, allowed)
        if not candidates:
            break
        # Fixed, target-blind policy: highest frozen query/node cosine, then ID.
        next_node = min(candidates, key=lambda node: (-float(similarities[index[node]]), node))
        chosen.append(next_node)
        trace.append(next_node)
    return chosen, trace


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidates", action="append", type=Path, required=True)
    parser.add_argument("--train", type=Path, required=True)
    parser.add_argument("--all-qa", type=Path, required=True)
    parser.add_argument("--canonical", type=Path, required=True)
    parser.add_argument("--graph", type=Path, required=True)
    parser.add_argument("--node-vectors", type=Path, required=True)
    parser.add_argument("--query-vectors", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--dense-k", type=int, default=48)
    parser.add_argument("--output-k", type=int, default=5)
    args = parser.parse_args()
    if args.output.exists():
        parser.error(f"output already exists: {args.output}")
    train = rows(args.train)
    train_by_id = {row["draft_id"]: row for row in train}
    all_qa = rows(args.all_qa)
    qa_index = {row["draft_id"]: i for i, row in enumerate(all_qa)}
    canonical = rows(args.canonical)
    canonical_ids = [row["canonical_node_id"] for row in canonical]
    global_index = {node: i for i, node in enumerate(canonical_ids)}
    train_docs = {doc for row in train for doc in row["document_ids"]}
    train_ids = [row["canonical_node_id"] for row in canonical if row["document_id"] in train_docs]
    allowed = set(train_ids)
    local_index = {node: i for i, node in enumerate(train_ids)}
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

    tasks = []
    seen = set()
    for path in args.candidates:
        for row in rows(path):
            key = (row["draft_id"], tuple(row["selected_ids"]), row["candidate_id"])
            if key not in seen:
                tasks.append(row)
                seen.add(key)

    cache = {}
    output = []
    counts = Counter()
    for task in tasks:
        draft_id = task["draft_id"]
        record = train_by_id.get(draft_id)
        if record is None:
            counts["non_training_task"] += 1
            continue
        if draft_id not in cache:
            query = np.asarray(query_vectors[qa_index[draft_id]], dtype=np.float32)
            similarities = corpus_vectors @ query
            top = min(args.dense_k, len(similarities))
            shortlist = np.argpartition(-similarities, top - 1)[:top]
            shortlist = shortlist[np.lexsort((shortlist, -similarities[shortlist]))]
            cache[draft_id] = (similarities, [train_ids[i] for i in shortlist])
        similarities, dense = cache[draft_id]
        selected = tuple(task["selected_ids"])
        loser = task["candidate_id"]
        current = propose(dense, selected, adjacency, allowed)
        positives = [node for node in task.get("paired_positive_target_ids", []) if node in current]
        if loser not in current or not positives:
            counts["pair_not_in_current_candidates"] += 1
            continue
        targets = set(record["target_node_ids"])
        loser_selected, loser_trace = rollout(
            loser, selected, dense, similarities, local_index, adjacency, allowed, args.output_k)
        loser_hits = targets.intersection(loser_selected)
        best = None
        for winner in positives:
            winner_selected, winner_trace = rollout(
                winner, selected, dense, similarities, local_index, adjacency, allowed, args.output_k)
            winner_hits = targets.intersection(winner_selected)
            key = (len(winner_hits), winner)
            if best is None or key > best[0]:
                best = (key, winner, winner_selected, winner_trace, winner_hits)
        _, winner, winner_selected, winner_trace, winner_hits = best
        margin = (len(winner_hits) - len(loser_hits)) / len(targets)
        if margin <= 0:
            counts["tie_or_loser_not_worse"] += 1
            continue
        output.append({
            "preference_id": f"retrieval_outcome::{len(output):06d}",
            "draft_id": draft_id,
            "selected_ids": list(selected),
            "preferred_candidate_id": winner,
            "dispreferred_candidate_id": loser,
            "preferred_terminal_target_ids": sorted(winner_hits),
            "dispreferred_terminal_target_ids": sorted(loser_hits),
            "preferred_terminal_recall": len(winner_hits) / len(targets),
            "dispreferred_terminal_recall": len(loser_hits) / len(targets),
            "reward_margin": margin,
            "preferred_rollout_trace": winner_trace,
            "dispreferred_rollout_trace": loser_trace,
            "retrieval_budget": args.output_k,
            "dense_k": args.dense_k,
            "rollout_policy": "frozen_query_node_cosine_greedy_target_blind_v1",
            "candidate_origin": task.get("candidate_origin"),
            "label_source": "terminal_target_recall_comparison; no gain label; ties masked",
        })
        counts["preferences"] += 1
        counts["nonempty_preferences"] += bool(selected)

    args.output.mkdir(parents=True)
    dump(args.output / "retrieval_outcome_preferences.jsonl", output)
    report = {
        "version": "retrieval_outcome_preferences_v1",
        "training_only": True,
        "gain_labels_used": False,
        "raw_retrieval_rank_used_as_truth": False,
        "tasks": len(tasks), "counts": dict(counts),
        "graph_edges_scanned": graph_scanned, "training_graph_edges_retained": graph_retained,
        "policy": "compare terminal Gold target recall after target-blind frozen-cosine rollouts; emit only strict preferences; ties/unknowns omitted",
        "input_hashes": {
            "train": sha(args.train), "all_qa": sha(args.all_qa),
            "canonical": sha(args.canonical), "graph": sha(args.graph),
            "node_vectors": sha(args.node_vectors), "query_vectors": sha(args.query_vectors),
            "candidate_packets": {str(path): sha(path) for path in args.candidates},
        },
    }
    (args.output / "retrieval_outcome_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
