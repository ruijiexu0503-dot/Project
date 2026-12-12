#!/usr/bin/env python3
"""Reproduce V3 candidate states and audit why ranking supervision is empty."""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter, defaultdict
from itertools import combinations
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from state_supervision import (
    claim_supports,
    load_reviews,
    partial_claim_counts,
    reversed_preferences,
    state_gains,
)


def rows(path):
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def sha(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def dump(path, records):
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    temporary.replace(path)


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
    parser.add_argument("--reviews", type=Path)
    parser.add_argument("--review-state-policy", choices=("any", "empty", "nonempty"), default="any")
    parser.add_argument("--review-candidates-per-query", type=int, default=1)
    args = parser.parse_args()
    if args.output.exists():
        parser.error(f"output already exists: {args.output}")

    train = rows(args.train)
    all_qa = rows(args.all_qa)
    canonical = rows(args.canonical)
    all_qa_index = {record["draft_id"]: index for index, record in enumerate(all_qa)}
    canonical_ids = [record["canonical_node_id"] for record in canonical]
    canonical_index = {node: index for index, node in enumerate(canonical_ids)}
    train_docs = {doc for record in train for doc in record["document_ids"]}
    train_node_indices = np.asarray(
        [index for index, record in enumerate(canonical) if record["document_id"] in train_docs],
        dtype=np.int64,
    )
    train_node_ids = [canonical_ids[index] for index in train_node_indices]
    train_node_set = set(train_node_ids)
    train_index = {node: index for index, node in enumerate(train_node_ids)}
    selected_sources = {node for record in train for node in record["target_node_ids"]}
    reviews = load_reviews(args.reviews, train, train_node_ids)
    modality = {row["canonical_node_id"]: row.get("modality", row.get("node_type", "UNKNOWN"))
                for row in canonical}

    adjacency = defaultdict(set)
    graph_edges_scanned = graph_edges_retained = 0
    with args.graph.open(encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            graph_edges_scanned += 1
            row = json.loads(line)
            if row["source_id"] in selected_sources and row["target_id"] in train_node_set:
                adjacency[row["source_id"]].add(row["target_id"])
                graph_edges_retained += 1

    node_vectors = np.load(args.node_vectors, mmap_mode="r", allow_pickle=False)
    query_vectors = np.load(args.query_vectors, mmap_mode="r", allow_pickle=False)
    if node_vectors.shape[0] != len(canonical) or query_vectors.shape[0] != len(all_qa):
        raise ValueError("embedding rows do not match canonical nodes / all-QA order")
    corpus_vectors = np.asarray(node_vectors[train_node_indices], dtype=np.float32)

    counts = Counter()
    gain_labels = Counter()
    claim_count_labels = Counter()
    target_retrieval = Counter()
    by_target_count = defaultdict(Counter)
    review_candidates = []
    per_query = []
    for query_number, record in enumerate(train):
        query = np.asarray(query_vectors[all_qa_index[record["draft_id"]]], dtype=np.float32)
        similarities = corpus_vectors @ query
        top = min(args.dense_k, len(similarities))
        shortlist = np.argpartition(-similarities, top - 1)[:top]
        shortlist = shortlist[np.lexsort((shortlist, -similarities[shortlist]))]
        dense = [train_node_ids[index] for index in shortlist]
        supports = claim_supports(record)
        gold = sorted(set().union(*supports))
        requested = {frozenset()}
        if dense:
            requested.add(frozenset(dense[:1]))
        for size in range(1, min(len(gold), args.output_k - 1) + 1):
            requested.update(frozenset(items) for items in combinations(gold, size))
        necessary = set()
        for state in requested:
            if len(state) < args.output_k:
                for size in range(len(state) + 1):
                    necessary.update(map(frozenset, combinations(sorted(state), size)))
        proposals = {}
        query_counts = Counter()
        review_written = 0
        reviewed_preferences = []
        for state in sorted(necessary, key=lambda ids: (len(ids), sorted(ids))):
            if state and not any(node in proposals.get(state - {node}, ()) for node in state):
                counts["unreachable_states"] += state in requested
                continue
            selected = tuple(sorted(state))
            seen = set(selected)
            candidates = []
            for node in dense:
                if node not in seen:
                    candidates.append(node)
                    seen.add(node)
            for source in selected:
                for node in sorted(adjacency.get(source, ())):
                    if node not in seen:
                        candidates.append(node)
                        seen.add(node)
            proposals[state] = tuple(candidates)
            if state not in requested:
                continue
            state_reviews = reviews.get(record["draft_id"], {}).get(state, {})
            gains = state_gains(supports, selected, candidates, state_reviews)
            partial = partial_claim_counts(supports, selected, candidates, state_reviews)
            reviewed_preferences.append((selected, dict(zip(candidates, gains))))
            counts["review_labels_retrieved"] += len(set(candidates) & state_reviews.keys())
            counts["reachable_states"] += 1
            query_counts["reachable_states"] += 1
            for value in gains:
                gain_labels["Unknown" if value is None else str(value)] += 1
            for value in partial:
                claim_count_labels["Unknown" if value is None else str(value)] += 1
            known_gains = set(gains) - {None}
            known_claims = set(partial) - {None}
            has_gain_pair = len(known_gains) >= 2
            has_claim_pair = len(known_claims) >= 2
            counts["states_with_graded_gain_pairs"] += has_gain_pair
            counts["states_with_partial_claim_pairs"] += has_claim_pair
            counts["usable_states"] += has_gain_pair or has_claim_pair
            if has_gain_pair or has_claim_pair:
                counts["usable_nonempty_states"] += bool(selected)
                participants = {
                    node for node, gain, claim_count in zip(candidates, gains, partial)
                    if (has_gain_pair and gain is not None)
                    or (has_claim_pair and claim_count is not None)
                }
                counts["states_with_route_to_judged_candidate"] += bool(selected) and any(
                    participants.intersection(adjacency.get(source, ())) for source in selected
                )
            positives = [node for node, gain in zip(candidates, gains) if gain in (1, 2)]
            zeros = [node for node, gain in zip(candidates, gains) if gain == 0]
            unknown_non_gold = [
                node for node, gain in zip(candidates, gains)
                if gain is None and node not in gold
            ]
            counts["states_with_positive"] += bool(positives)
            counts["states_with_gain_zero"] += bool(zeros)
            counts["positive_states_without_zero"] += bool(positives) and not zeros
            counts["states_with_unknown_non_gold"] += bool(unknown_non_gold)
            state_allowed = (
                args.review_state_policy == "any"
                or (args.review_state_policy == "empty" and not selected)
                or (args.review_state_policy == "nonempty" and bool(selected))
            )
            if positives and unknown_non_gold and state_allowed \
                    and review_written < args.review_candidates_per_query:
                # Non-empty audits must train the edge path, so prefer a candidate
                # discovered from an actually selected source. Then favour non-text.
                unknown_non_gold.sort(key=lambda node: (
                    not any(node in adjacency.get(source, ()) for source in selected),
                    modality.get(node) == "TEXT",
                    node,
                ))
                for candidate in unknown_non_gold:
                    if review_written >= args.review_candidates_per_query:
                        break
                    route_sources = [source for source in selected
                                     if candidate in adjacency.get(source, ())]
                    if args.review_state_policy == "nonempty" and not route_sources:
                        continue
                    review_candidates.append({
                        "draft_id": record["draft_id"],
                        "selected_ids": list(selected),
                        "candidate_id": candidate,
                        "candidate_modality": modality.get(candidate, "UNKNOWN"),
                        "selected_modalities": [modality.get(node, "UNKNOWN") for node in selected],
                        "gain": None,
                        "paired_positive_target_ids": positives,
                        "candidate_origin": {
                            "dense_top_k": candidate in dense,
                            "route_from_selected": bool(route_sources),
                            "route_source_ids": route_sources,
                        },
                        "required_action": "review candidate against the query, Golden Answer claims, and cited evidence; assign gain 0/1/2 with rationale or leave unknown",
                    })
                    review_written += 1
            for node in gold:
                if node in candidates:
                    target_retrieval["retrieved"] += 1
                else:
                    target_retrieval["not_retrieved"] += 1
        by_target_count[str(len(gold))].update(query_counts)
        counts["reviewed_reversals_after_retrieval"] += reversed_preferences(reviewed_preferences)
        per_query.append({
            "draft_id": record["draft_id"],
            "target_node_count": len(gold),
            **query_counts,
        })

    report = {
        "version": "pdf_v3_no_bge_supervision_audit_v1",
        "training_queries": len(train),
        "training_documents": len(train_docs),
        "training_corpus_nodes": len(train_node_ids),
        "dense_k": args.dense_k,
        "output_k": args.output_k,
        "graph_edges_scanned": graph_edges_scanned,
        "graph_edges_retained_for_training_gold_sources": graph_edges_retained,
        "state_counts": dict(counts),
        "gain_label_distribution": dict(gain_labels),
        "partial_claim_count_distribution": dict(claim_count_labels),
        "gold_target_candidate_retrieval": dict(target_retrieval),
        "by_target_node_count": {key: dict(value) for key, value in sorted(by_target_count.items())},
        "claim_topology": {
            "all_claims_single_node": all(
                len(support) == 1 for record in train for support in claim_supports(record)
            ),
            "claims_equal_target_nodes": all(
                len(claim_supports(record)) == len(record["target_node_ids"])
                for record in train
            ),
        },
        "negative_supervision": {
            "automatic_gain_zero_labels": gain_labels.get("0", 0),
            "review_candidates_written": len(review_candidates),
            "policy": "non-Gold candidates remain Unknown; the review packet is not a label file",
        },
        "reviews": {
            "path": str(args.reviews) if args.reviews else None,
            "labels_total": sum(len(labels) for states in reviews.values() for labels in states.values()),
            "review_state_policy_for_new_packet": args.review_state_policy,
            "review_candidates_per_query": args.review_candidates_per_query,
        },
        "input_hashes": {
            "train": sha(args.train),
            "all_qa": sha(args.all_qa),
            "canonical": sha(args.canonical),
            "graph": sha(args.graph),
            "node_vectors": sha(args.node_vectors),
            "query_vectors": sha(args.query_vectors),
            "reviews": sha(args.reviews) if args.reviews else None,
        },
    }
    args.output.mkdir(parents=True)
    (args.output / "supervision_audit.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    dump(args.output / "state_review_candidates_unlabelled.jsonl", review_candidates)
    dump(args.output / "per_query_state_audit.jsonl", per_query)
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
