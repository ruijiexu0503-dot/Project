#!/usr/bin/env python3
"""Compare next actions under identical legal RRF prefixes on validation."""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import sys

import numpy as np
import torch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from checkpoint import load_checkpoint  # noqa: E402
from hybrid_retrieval import stable_order  # noqa: E402
from train_gold_frozen_ranker import forward_state, rows  # noqa: E402
from train_pdf_v3_residual_ranker import make_corpus, precompute_retrieval  # noqa: E402


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("data", "canonical", "retrieval-views", "query-views", "node-vectors",
                 "query-vectors", "graph", "legacy-checkpoint", "residual-checkpoint", "output"):
        p.add_argument("--" + name, type=Path, required=True)
    p.add_argument("--device", default="cpu")
    args = p.parse_args()
    if args.output.exists(): p.error(f"output exists: {args.output}")
    args.output.mkdir(parents=True)
    records, canonical, views, query_views = (rows(args.data / "validation.jsonl"),
        rows(args.canonical), rows(args.retrieval_views), rows(args.query_views))
    retrieval_by_id = {row["node_id"]: row["retrieval_text"] for row in views}
    canonical_index = {row["canonical_node_id"]: i for i, row in enumerate(canonical)}
    query_index = {row["node_id"]: i for i, row in enumerate(query_views)}
    node_matrix = np.load(args.node_vectors, mmap_mode="r", allow_pickle=False)
    query_matrix = np.load(args.query_vectors, mmap_mode="r", allow_pickle=False)
    corpus, _ = make_corpus(records, canonical, retrieval_by_id, node_matrix, canonical_index, args.graph)
    queries = torch.from_numpy(np.asarray(query_matrix[
        [query_index[row["draft_id"]] for row in records]], dtype=np.float32).copy())
    retrievals = precompute_retrieval(records, queries, corpus)
    legacy, _ = load_checkpoint(args.legacy_checkpoint, map_location=args.device)
    residual, _ = load_checkpoint(args.residual_checkpoint, map_location=args.device)
    legacy, residual = legacy.to(args.device).eval(), residual.to(args.device).eval()
    counts = {name: Counter() for name in ("legacy_network", "legacy_fused_3_to_1", "residual_C")}
    output = []
    with torch.inference_mode():
        for record, query, retrieval in zip(records, queries, retrievals):
            pool = [corpus.node_ids[i] for i in retrieval.hybrid.order[:48]]
            gold = set(record["target_node_ids"])
            for depth in range(5):
                prefix = pool[:depth]
                candidates = [node for node in pool if node not in prefix]
                if not gold.intersection(candidates):
                    continue
                legacy_result = forward_state(legacy, query, prefix, candidates, corpus,
                                              retrieval.dense, args.device)
                legacy_scores = legacy_result["scores"][0].cpu().numpy()
                legacy_order = stable_order(legacy_scores)
                legacy_choice = candidates[int(legacy_order[0])]
                m = len(candidates); net_rank = np.empty(m, dtype=np.int64)
                net_rank[legacy_order] = np.arange(1, m + 1)
                exact_fusion = 3 * (m - np.arange(1, m + 1)) + (m - net_rank)
                fused_choice = candidates[int(np.argmax(exact_fusion))]
                residual_result = forward_state(residual, query, prefix, candidates, corpus,
                    retrieval.dense, args.device, base_scores=retrieval.hybrid.base_scores)
                residual_choice = candidates[int(residual_result["scores"][0].argmax().item())]
                choices = {"legacy_network": legacy_choice,
                           "legacy_fused_3_to_1": fused_choice, "residual_C": residual_choice}
                category = ("zero_gold_nonempty" if prefix and not gold.intersection(prefix)
                            else "partial_gold" if gold.intersection(prefix) and not gold <= set(prefix)
                            else "empty")
                for name, choice in choices.items():
                    counts[name]["denominator"] += 1
                    counts[name]["correct_gold_next"] += choice in gold
                    counts[name][f"{category}_denominator"] += 1
                    counts[name][f"{category}_correct"] += choice in gold
                output.append({"draft_id": record["draft_id"], "depth": depth,
                               "prefix": prefix, "prefix_category": category,
                               "visible_gold_ids": sorted(gold.intersection(candidates)),
                               "choices": choices,
                               "correct": {name: choice in gold for name, choice in choices.items()}})
    with (args.output / "fixed_prefix_actions.jsonl").open("w", encoding="utf-8") as handle:
        for row in output: handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
    report = {name: dict(value) for name, value in counts.items()}
    (args.output / "fixed_prefix_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__": main()
