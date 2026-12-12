#!/usr/bin/env python3
"""Evaluate one residual checkpoint on validation with fixed/expanded RRF candidates."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

import numpy as np
import torch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from checkpoint import load_checkpoint  # noqa: E402
from train_gold_frozen_ranker import rows, sha  # noqa: E402
from train_pdf_v3_residual_ranker import evaluate, make_corpus, precompute_retrieval  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--canonical", type=Path, required=True)
    parser.add_argument("--retrieval-views", type=Path, required=True)
    parser.add_argument("--query-views", type=Path, required=True)
    parser.add_argument("--node-vectors", type=Path, required=True)
    parser.add_argument("--query-vectors", type=Path, required=True)
    parser.add_argument("--graph", type=Path, required=True)
    parser.add_argument("--checkpoint", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--expansion-k", type=int, nargs="+", default=[0, 8])
    parser.add_argument("--split-name", choices=["validation", "test"], default="validation")
    parser.add_argument("--device", default="cpu")
    args = parser.parse_args()
    if args.output.exists(): parser.error(f"output already exists: {args.output}")
    args.output.mkdir(parents=True)
    records = rows(args.data / f"{args.split_name}.jsonl")
    canonical, views, query_views = rows(args.canonical), rows(args.retrieval_views), rows(args.query_views)
    if [row["canonical_node_id"] for row in canonical] != [row["node_id"] for row in views]:
        raise ValueError("canonical/retrieval view row order mismatch")
    retrieval_by_id = {row["node_id"]: row["retrieval_text"] for row in views}
    canonical_index = {row["canonical_node_id"]: i for i, row in enumerate(canonical)}
    query_index = {row["node_id"]: i for i, row in enumerate(query_views)}
    node_matrix = np.load(args.node_vectors, mmap_mode="r", allow_pickle=False)
    query_matrix = np.load(args.query_vectors, mmap_mode="r", allow_pickle=False)
    corpus, documents = make_corpus(records, canonical, retrieval_by_id, node_matrix,
                                    canonical_index, args.graph)
    queries = torch.from_numpy(np.asarray(query_matrix[
        [query_index[row["draft_id"]] for row in records]], dtype=np.float32).copy())
    retrievals = precompute_retrieval(records, queries, corpus)
    model, payload = load_checkpoint(args.checkpoint, map_location=args.device)
    model = model.to(args.device).eval()
    metrics, predictions = {}, {}
    for expansion in args.expansion_k:
        name = f"expansion_k{expansion}"
        metrics[name], predictions[name] = evaluate(
            model, records, queries, corpus, retrievals, 48, 5, args.device,
            args.output / f"{args.split_name}_{name}.jsonl", expansion_k=expansion)
    base = {row["draft_id"]: row for row in predictions[f"expansion_k{args.expansion_k[0]}"]}
    comparisons = {}
    for expansion in args.expansion_k[1:]:
        name = f"expansion_k{expansion}"
        current = {row["draft_id"]: row for row in predictions[name]}
        comparisons[name] = {
            "complete_gained": sorted(q for q in base if current[q]["complete"] and not base[q]["complete"]),
            "complete_lost": sorted(q for q in base if base[q]["complete"] and not current[q]["complete"]),
            "node_recall_improved": sum(current[q]["node_recall"] > base[q]["node_recall"] for q in base),
            "node_recall_worsened": sum(current[q]["node_recall"] < base[q]["node_recall"] for q in base),
        }
    report = {"status": "complete", "split": args.split_name, "queries": len(records),
              "documents": len(documents), "nodes": len(corpus.node_ids),
              "checkpoint_metadata": payload.get("metadata", {}), "metrics": metrics,
              "comparisons_to_first_arm": comparisons,
              "expansion_policy": "union outgoing neighbors of selected nodes; exclude selected and initial RRF48; sort by global RRF rank then node ID; keep first K",
              "input_hashes": {args.split_name: sha(args.data / f"{args.split_name}.jsonl"),
                  "checkpoint": sha(args.checkpoint), "graph": sha(args.graph)}}
    (args.output / "evaluation_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
