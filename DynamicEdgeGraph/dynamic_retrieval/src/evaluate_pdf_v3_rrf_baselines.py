#!/usr/bin/env python3
"""Reproduce PDF-v3 dense/BM25 RRF and legacy-ranker validation baselines."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import hashlib
import json
import math
from pathlib import Path
import re
import sys

import numpy as np
import torch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from checkpoint import load_checkpoint  # noqa: E402
from route_graph import RouteGraph  # noqa: E402
from train_gold_frozen_ranker import (  # noqa: E402
    Corpus, forward_state, propose, read_canonical_nodes, rows, split_documents,
)


TOKEN = re.compile(r"[^\W_]+", re.UNICODE)


def sha(path: Path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def tokenize(text):
    return TOKEN.findall(text.casefold())


class BM25:
    def __init__(self, texts, k1=1.2, b=0.75):
        self.k1, self.b = k1, b
        self.lengths = np.asarray([len(tokenize(text)) for text in texts], dtype=np.float32)
        self.average_length = float(self.lengths.mean())
        postings = defaultdict(list)
        for index, text in enumerate(texts):
            for term, frequency in Counter(tokenize(text)).items():
                postings[term].append((index, frequency))
        total = len(texts)
        self.postings = {}
        for term, values in postings.items():
            indices = np.fromiter((item[0] for item in values), dtype=np.int64)
            frequencies = np.fromiter((item[1] for item in values), dtype=np.float32)
            inverse_document_frequency = math.log1p(
                (total - len(values) + 0.5) / (len(values) + 0.5)
            )
            self.postings[term] = (indices, frequencies, inverse_document_frequency)

    def score(self, query):
        scores = np.zeros(len(self.lengths), dtype=np.float32)
        normalizer = self.k1 * (1 - self.b + self.b * self.lengths / self.average_length)
        for term, query_frequency in Counter(tokenize(query)).items():
            posting = self.postings.get(term)
            if posting is None:
                continue
            indices, frequencies, inverse_document_frequency = posting
            scores[indices] += (query_frequency * inverse_document_frequency
                                * frequencies * (self.k1 + 1)
                                / (frequencies + normalizer[indices]))
        return scores


def stable_order(scores):
    original = np.arange(len(scores), dtype=np.int64)
    return np.lexsort((original, -np.asarray(scores)))


def reciprocal_rank_fusion(dense_scores, bm25_scores, k=60):
    dense_order, bm25_order = stable_order(dense_scores), stable_order(bm25_scores)
    dense_rank = np.empty(len(dense_order), dtype=np.int64)
    bm25_rank = np.empty(len(bm25_order), dtype=np.int64)
    dense_rank[dense_order] = np.arange(1, len(dense_order) + 1)
    bm25_rank[bm25_order] = np.arange(1, len(bm25_order) + 1)
    scores = 1.0 / (k + dense_rank) + 1.0 / (k + bm25_rank)
    return scores, stable_order(scores), dense_rank, bm25_rank


def fixed_rollout(model, query, corpus, similarities, fixed_ids, output_k, device,
                  network_weight):
    selected, trace = [], []
    for step in range(output_k):
        candidates = [node for node in fixed_ids if node not in selected]
        if not candidates:
            break
        result = forward_state(model, query, selected, candidates, corpus, similarities, device)
        network = result["scores"][0].detach().cpu().numpy()
        network_order = stable_order(network)
        network_rank = np.empty(len(candidates), dtype=np.int64)
        network_rank[network_order] = np.arange(1, len(candidates) + 1)
        count = len(candidates)
        if count == 1:
            base_percentile = network_percentile = np.ones(1, dtype=np.float64)
        else:
            # candidates retain the fixed RRF order, so their current base ranks
            # are exactly 1..m. The requested p=(m-r)/(m-1) is therefore stable.
            base_rank = np.arange(1, count + 1)
            base_percentile = (count - base_rank) / (count - 1)
            network_percentile = (count - network_rank) / (count - 1)
        fused = (1 - network_weight) * base_percentile + network_weight * network_percentile
        # Compare the requested 3:1 rank blend as exact integers. Computing the
        # algebraically equivalent normalized floats can split mathematical ties
        # by a few ulps and violate the specified original-RRF tie order.
        if network_weight == 0.25:
            comparison_score = 3 * (count - np.arange(1, count + 1)) + (count - network_rank)
        elif network_weight == 1.0:
            comparison_score = count - network_rank
        else:
            comparison_score = fused
        # np.argmax keeps the earliest candidate and hence the original RRF order on ties.
        chosen_position = int(np.argmax(comparison_score))
        chosen = candidates[chosen_position]
        trace.append({"step": step + 1, "chosen_id": chosen,
                      "candidate_count": count,
                      "network_score": float(network[chosen_position]),
                      "base_percentile": float(base_percentile[chosen_position]),
                      "network_percentile": float(network_percentile[chosen_position]),
                      "fused_score": float(fused[chosen_position]),
                      "route_updates": result["work_counts"]["route_updates"]})
        selected.append(chosen)
    return selected, trace


def expanding_rollout(model, query, corpus, similarities, dense_ids, dense_k, output_k, device):
    selected, trace = [], []
    for step in range(output_k):
        candidates = propose(dense_ids, selected, corpus.graph, corpus.index, dense_k)
        if not candidates:
            break
        result = forward_state(model, query, selected, candidates, corpus, similarities, device)
        chosen_position = int(result["scores"][0].argmax().item())
        chosen = candidates[chosen_position]
        trace.append({"step": step + 1, "chosen_id": chosen,
                      "candidate_count": len(candidates),
                      "network_score": float(result["scores"][0, chosen_position].item()),
                      "route_updates": result["work_counts"]["route_updates"]})
        selected.append(chosen)
    return selected, trace


def summarize(predictions, records):
    recall = complete = 0
    for prediction, record in zip(predictions, records):
        gold = {item["canonical_node_id"] for item in record["gold_evidence_draft"]}
        selected = set(prediction)
        recall += len(gold & selected) / len(gold)
        complete += gold <= selected
    return {"queries": len(records), "macro_node_recall_at_5": recall / len(records),
            "complete_hits": int(complete), "complete_rate": complete / len(records)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", type=Path, required=True)
    parser.add_argument("--canonical", type=Path, required=True)
    parser.add_argument("--retrieval-views", type=Path, required=True)
    parser.add_argument("--query-views", type=Path, required=True)
    parser.add_argument("--node-vectors", type=Path, required=True)
    parser.add_argument("--query-vectors", type=Path, required=True)
    parser.add_argument("--graph", type=Path, required=True)
    parser.add_argument("--checkpoint", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--device", default="cpu")
    parser.add_argument("--dense-k", type=int, default=48)
    args = parser.parse_args()
    if args.output.exists():
        parser.error(f"output already exists: {args.output}")

    validation = rows(args.split / "validation.jsonl")
    validation_docs = split_documents(validation)
    canonical_rows = rows(args.canonical)
    retrieval_views = rows(args.retrieval_views)
    query_views = rows(args.query_views)
    if len(canonical_rows) != len(retrieval_views):
        raise ValueError("canonical/retrieval view row count mismatch")
    for canonical, view in zip(canonical_rows, retrieval_views):
        if canonical["canonical_node_id"] != view["node_id"]:
            raise ValueError("canonical/retrieval view row order mismatch")
    canonical_index = {row["canonical_node_id"]: index for index, row in enumerate(canonical_rows)}
    query_index = {row["node_id"]: index for index, row in enumerate(query_views)}
    node_matrix = np.load(args.node_vectors, mmap_mode="r", allow_pickle=False)
    query_matrix = np.load(args.query_vectors, mmap_mode="r", allow_pickle=False)
    if node_matrix.shape[0] != len(canonical_rows) or query_matrix.shape[0] != len(query_views):
        raise ValueError("embedding row count mismatch")

    validation_rows = [index for index, row in enumerate(canonical_rows)
                       if row["document_id"] in validation_docs]
    node_ids = [canonical_rows[index]["canonical_node_id"] for index in validation_rows]
    view_texts = [retrieval_views[index]["retrieval_text"] for index in validation_rows]
    vectors = torch.from_numpy(np.asarray(node_matrix[validation_rows], dtype=np.float32).copy())
    queries = torch.from_numpy(np.asarray(
        query_matrix[[query_index[row["draft_id"]] for row in validation]], dtype=np.float32
    ).copy())
    if len(node_ids) != 5160 or len(validation_docs) != 27:
        raise ValueError(f"unexpected validation corpus: {len(validation_docs)} docs/{len(node_ids)} nodes")

    metadata = read_canonical_nodes([args.canonical], validation_docs)
    allowed = set(node_ids)
    def retained_edges():
        with args.graph.open(encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    edge = json.loads(line)
                    if edge["source_id"] in allowed and edge["target_id"] in allowed:
                        yield edge
    graph = RouteGraph(retained_edges())
    corpus = Corpus(node_ids, metadata, vectors, graph)
    model, checkpoint_payload = load_checkpoint(args.checkpoint, map_location=args.device)
    model = model.to(args.device).eval()
    bm25 = BM25(view_texts)

    predictions = defaultdict(list)
    traces = []
    for number, (record, query) in enumerate(zip(validation, queries), 1):
        dense_scores = (vectors @ query).numpy()
        lexical_scores = bm25.score(record["question"])
        rrf_scores, rrf_order, dense_rank, bm25_rank = reciprocal_rank_fusion(
            dense_scores, lexical_scores)
        rrf_ids = [node_ids[index] for index in rrf_order]
        pure = rrf_ids[:5]
        expanding, expanding_trace = expanding_rollout(
            model, query, corpus, torch.from_numpy(dense_scores),
            [node_ids[index] for index in stable_order(dense_scores)], args.dense_k, 5, args.device)
        independent, independent_trace = fixed_rollout(
            model, query, corpus, torch.from_numpy(dense_scores), rrf_ids[:48], 5,
            args.device, network_weight=1.0)
        fused, fused_trace = fixed_rollout(
            model, query, corpus, torch.from_numpy(dense_scores), rrf_ids[:48], 5,
            args.device, network_weight=0.25)
        predictions["rrf_top5"].append(pure)
        predictions["legacy_dense48_expanding"].append(expanding)
        predictions["legacy_fixed_rrf48_network"].append(independent)
        predictions["legacy_fixed_rrf48_fused_3_to_1"].append(fused)
        gold = [item["canonical_node_id"] for item in record["gold_evidence_draft"]]
        traces.append({"draft_id": record["draft_id"], "gold_ids": gold,
                       "initial_rrf48_gold_count": len(set(gold) & set(rrf_ids[:48])),
                       "predictions": {"rrf_top5": pure,
                                       "legacy_dense48_expanding": expanding,
                                       "legacy_fixed_rrf48_network": independent,
                                       "legacy_fixed_rrf48_fused_3_to_1": fused},
                       "traces": {"legacy_dense48_expanding": expanding_trace,
                                  "legacy_fixed_rrf48_network": independent_trace,
                                  "legacy_fixed_rrf48_fused_3_to_1": fused_trace},
                       "gold_ranks": [{"node_id": node,
                                       "dense_rank": int(dense_rank[corpus.index[node]]),
                                       "bm25_rank": int(bm25_rank[corpus.index[node]]),
                                       "rrf_rank": int(np.where(rrf_order == corpus.index[node])[0][0] + 1)}
                                      for node in gold]})
        if number % 25 == 0:
            print(json.dumps({"processed": number}), flush=True)

    metrics = {name: summarize(values, validation) for name, values in predictions.items()}
    args.output.mkdir(parents=True)
    with (args.output / "validation_predictions.jsonl").open("w", encoding="utf-8") as handle:
        for row in traces:
            handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
    report = {
        "status": "complete", "validation_queries": len(validation),
        "validation_documents": len(validation_docs), "validation_nodes": len(node_ids),
        "bm25": {"tokenizer": "re.findall(r'[^\\W_]+', text.casefold())", "k1": 1.2,
                 "b": 0.75, "idf": "log1p((N-df+0.5)/(df+0.5))", "query_tf": True},
        "rrf": {"k": 60, "dense_weight": 1.0, "bm25_weight": 1.0,
                "full_rank_before_truncation": True, "stable_tie_order": "retrieval_views row"},
        "fixed_fusion": {"base_weight": 0.75, "network_weight": 0.25,
                         "percentile": "(m-r)/(m-1); rank starts at 1"},
        "metrics": metrics,
        "input_hashes": {name: sha(path) for name, path in {
            "validation": args.split / "validation.jsonl", "canonical": args.canonical,
            "retrieval_views": args.retrieval_views, "query_views": args.query_views,
            "node_vectors": args.node_vectors, "query_vectors": args.query_vectors,
            "graph": args.graph, "checkpoint": args.checkpoint}.items()},
        "checkpoint_metadata": checkpoint_payload.get("metadata", {}),
    }
    (args.output / "baseline_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
