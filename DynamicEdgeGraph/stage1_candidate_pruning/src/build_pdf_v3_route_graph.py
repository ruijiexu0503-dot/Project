#!/usr/bin/env python3
"""Union existing V3 candidate routes, freeze a RouteGraph, then evaluate Gold."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from collections import Counter, defaultdict, deque
from itertools import combinations
from pathlib import Path

import numpy as np

ROUTES = [
    "qwen3_0_6b_dense",
    "gte_qwen2_1_5b_dense",
    "bge_en_icl_dense",
    "mxbai_dense",
    "gte_large_dense",
    "bm25",
    "structural",
    "within_document_embedding_topk",
    "same_document_adjacent_page",
]
SEMANTIC_ROUTES = {
    "qwen3_0_6b_dense",
    "gte_qwen2_1_5b_dense",
    "bge_en_icl_dense",
    "mxbai_dense",
    "gte_large_dense",
    "within_document_embedding_topk",
}
LOCAL_ROUTES = ("within_document_embedding_topk", "same_document_adjacent_page")
FEATURE_SCHEMA = [
    "semantic", "lexical_or_entity", "structural", "explicit_reference", "other",
    "same_document", "same_page", "normalized_page_delta", "has_page_delta",
    "reciprocal_source_rank", "has_source_rank", "normalized_depth",
]


def rows(path):
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                yield json.loads(line)


def dump(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        for record in data:
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    tmp.replace(path)


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def sha(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def route_path(run, route):
    path = run / "route_candidates" / f"{route}.jsonl"
    if not path.exists():
        path = run / "route_candidates" / "top20" / f"{route}.jsonl"
    if not path.is_file():
        raise FileNotFoundError(f"missing candidate route {route}: {path}")
    return path


def source_rank(route_details):
    for family in ("semantic", "lexical", "structural"):
        ranks = [
            detail["rank"]
            for route, detail in route_details.items()
            if (
                route in SEMANTIC_ROUTES if family == "semantic"
                else route == "bm25" if family == "lexical"
                else route in {"structural", "same_document_adjacent_page"}
            )
            and type(detail.get("rank")) is int
        ]
        if ranks:
            return min(ranks)
    return None


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument(
        "--candidate-run",
        type=Path,
        help="Read precomputed non-local route candidates from this run; defaults to --run.",
    )
    parser.add_argument("--canonical", type=Path, required=True)
    parser.add_argument("--views", type=Path, required=True)
    parser.add_argument("--qa", type=Path)
    parser.add_argument("--node-vectors", type=Path, required=True)
    parser.add_argument("--query-vectors", type=Path)
    parser.add_argument("--dense-k", type=int, default=48)
    parser.add_argument("--skip-evaluation", action="store_true")
    parser.add_argument("--routes", nargs="+", choices=ROUTES, default=ROUTES)
    args = parser.parse_args()
    if args.candidate_run is None:
        args.candidate_run = args.run
    if not args.skip_evaluation and any(
        value is None for value in (args.qa, args.node_vectors, args.query_vectors)
    ):
        parser.error("--qa, --node-vectors and --query-vectors are required for evaluation")
    return args


def main():
    args = parse_args()
    nodes = list(rows(args.canonical))
    views = list(rows(args.views))
    meta = {node["canonical_node_id"]: node for node in nodes}
    ids = list(meta)
    if len(meta) != len(nodes):
        raise ValueError("duplicate canonical node IDs")
    if [view["node_id"] for view in views] != ids:
        raise ValueError("retrieval-view node order does not match the canonical node database")
    idset = set(ids)

    sys.path.insert(
        0, str(Path(__file__).resolve().parents[2] / "dynamic_retrieval" / "src")
    )
    from route_graph import RouteGraph

    node_vectors = np.load(args.node_vectors, mmap_mode="r", allow_pickle=False)
    if node_vectors.ndim != 2 or node_vectors.shape[0] != len(ids):
        raise ValueError("Qwen node vectors do not align with the canonical node order")
    summary_path = args.node_vectors.parent / "embedding_summary.json"
    if summary_path.exists():
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        if (
            summary.get("route") != "qwen3_0_6b_dense"
            or summary.get("views") != len(views)
            or summary.get("views_sha256") != sha(args.views)
            or summary.get("range", {}).get("start") != 0
            or summary.get("range", {}).get("end") != len(views)
        ):
            raise ValueError("Qwen node embedding manifest does not match V3 retrieval views")

    local_meta = {
        node_id: {
            "document_id": meta[node_id]["document_id"],
            "page_number": meta[node_id]["page_number"],
        }
        for node_id in ids
    }
    local_graph = RouteGraph.for_corpus(
        ids, local_meta, node_vectors, semantic_neighbors=3, page_neighbors=2
    )
    local_records = list(local_graph.records())
    local_candidates = {route: [] for route in LOCAL_ROUTES}
    page_ranks = Counter()
    for record in local_records:
        names = set(record["provenance"])
        if "within_document_embedding_topk" in names:
            local_candidates["within_document_embedding_topk"].append(
                {
                    "source_id": record["source_id"],
                    "target_id": record["target_id"],
                    "route": "within_document_embedding_topk",
                    "direction": "forward",
                    "rank": record["source_rank"],
                    "raw_score": record["semantic_cosine"],
                    "model": "Qwen3-Embedding-0.6B",
                    "retrieval_engine": "RouteGraph._local_edges",
                    "candidate_bounded": True,
                }
            )
        if "same_document_adjacent_page" in names:
            source = record["source_id"]
            page_ranks[source] += 1
            local_candidates["same_document_adjacent_page"].append(
                {
                    "source_id": source,
                    "target_id": record["target_id"],
                    "route": "same_document_adjacent_page",
                    "direction": "forward",
                    "rank": page_ranks[source],
                    "raw_score": None,
                    "model": "structural:same-document-adjacent-page",
                    "retrieval_engine": "RouteGraph._local_edges",
                    "candidate_bounded": True,
                }
            )
    for route, candidates in local_candidates.items():
        dump(args.run / "route_candidates" / f"{route}.jsonl", candidates)
    write_json(
        args.run / "route_resources" / "local_routes.json",
        {
            "routes": {route: len(candidates) for route, candidates in local_candidates.items()},
            "semantic_neighbors": 3,
            "page_neighbors": 2,
            "embedding": str(args.node_vectors),
            "embedding_sha256": sha(args.node_vectors),
            "canonical_sha256": sha(args.canonical),
            "views_sha256": sha(args.views),
            "all_pairs_scored": False,
        },
    )

    directed = {}
    undirected = {}
    route_counts = {}
    route_hashes = {}
    candidate_records = 0
    for route in args.routes:
        count = 0
        candidate_root = args.run if route in LOCAL_ROUTES else args.candidate_run
        candidates_path = route_path(candidate_root, route)
        route_hashes[route] = sha(candidates_path)
        for record in rows(candidates_path):
            source, target = record["source_id"], record["target_id"]
            if source not in idset or target not in idset or source == target:
                raise ValueError(f"bad route endpoint {route}: {source}->{target}")
            rank = record.get("rank")
            score = record.get("raw_score")
            if type(rank) is not int or rank < 1:
                raise ValueError(f"invalid rank in route {route}: {rank!r}")
            if score is not None and not math.isfinite(float(score)):
                raise ValueError(f"non-finite score in route {route}: {source}->{target}")

            count += 1
            candidate_records += 1
            edge = directed.setdefault(
                (source, target),
                {"source_id": source, "target_id": target, "route_details": {}, "provenance": set()},
            )
            family = "semantic" if route in SEMANTIC_ROUTES else (
                "lexical" if route == "bm25" else "structural"
            )
            edge["provenance"].add(family)
            if route in LOCAL_ROUTES:
                edge["provenance"].add(route)
            edge["route_details"][route] = {
                "rank": rank,
                "raw_score": score,
                "model": record.get("model"),
                "retrieval_engine": record.get("retrieval_engine"),
            }

            pair = tuple(sorted((source, target)))
            undirected_edge = undirected.setdefault(
                pair,
                {
                    "source_id": pair[0],
                    "target_id": pair[1],
                    "route_details": {},
                    "directed_observations": 0,
                },
            )
            undirected_edge["route_details"].setdefault(route, []).append(
                {
                    "source_id": source,
                    "target_id": target,
                    "rank": rank,
                    "raw_score": score,
                    "model": record.get("model"),
                    "retrieval_engine": record.get("retrieval_engine"),
                }
            )
            undirected_edge["directed_observations"] += 1
        route_counts[route] = count

    graph_rows = []
    for (source, target), edge in sorted(directed.items()):
        details = edge["route_details"]
        qwen_scores = [
            detail["raw_score"]
            for route, detail in details.items()
            if route in {"qwen3_0_6b_dense", "within_document_embedding_topk"}
            and detail["raw_score"] is not None
        ]
        source_node, target_node = meta[source], meta[target]
        same_document = source_node["document_id"] == target_node["document_id"]
        same_page = same_document and source_node["page_number"] == target_node["page_number"]
        graph_rows.append(
            {
                "source_id": source,
                "target_id": target,
                "provenance": sorted(edge["provenance"]),
                "source_rank": source_rank(details),
                "semantic_cosine": max(qwen_scores) if qwen_scores else None,
                "route_details": details,
                "route_features_static": {
                    "route_count": len(details),
                    "dense_route_count": sum(route.endswith("_dense") for route in details),
                    "has_bm25": int("bm25" in details),
                    "has_structural": int("structural" in details),
                    "same_document": int(same_document),
                    "same_page": int(same_page),
                    "cross_modality": int(source_node["modality"] != target_node["modality"]),
                },
            }
        )

    route_graph = RouteGraph(graph_rows)
    grouped_records = defaultdict(list)
    for record in graph_rows:
        grouped_records[record["source_id"]].append(record)
    for source, records in grouped_records.items():
        targets = [record["target_id"] for record in records]
        features = route_graph.routes([source], targets, meta)
        for record, incoming in zip(records, features):
            if len(incoming) != 1 or incoming[0][0] != source:
                raise ValueError(f"failed to derive RouteGraph feature for {source}")
            record["route_features"] = list(incoming[0][1])

    dump(args.run / "route_graph_directed.jsonl", graph_rows)
    dump(
        args.run / "potential_edges_undirected.jsonl",
        (undirected[pair] for pair in sorted(undirected)),
    )

    outgoing = defaultdict(set)
    degree = Counter()
    cross_document = cross_page = cross_modality = 0
    directed_scope = Counter()
    directed_modality_pairs = Counter()
    modality_pairs = Counter()
    node_type_pairs = Counter()
    for record in graph_rows:
        outgoing[record["source_id"]].add(record["target_id"])
        source_node = meta[record["source_id"]]
        target_node = meta[record["target_id"]]
        directed_scope["cross_document"] += source_node["document_id"] != target_node["document_id"]
        directed_scope["cross_page_same_document"] += (
            source_node["document_id"] == target_node["document_id"]
            and source_node["page_number"] != target_node["page_number"]
        )
        directed_scope["cross_modality"] += source_node["modality"] != target_node["modality"]
        directed_modality_pairs[
            "+".join(sorted((source_node["modality"], target_node["modality"])))
        ] += 1
    for (source, target) in undirected:
        degree[source] += 1
        degree[target] += 1
        left, right = meta[source], meta[target]
        cross_document += left["document_id"] != right["document_id"]
        cross_page += (
            left["document_id"] == right["document_id"]
            and left["page_number"] != right["page_number"]
        )
        cross_modality += left["modality"] != right["modality"]
        modality_pairs["+".join(sorted((left["modality"], right["modality"])))] += 1
        node_type_pairs["+".join(sorted((left["node_type"], right["node_type"])))] += 1

    degree_values = np.asarray([degree.get(node, 0) for node in ids], dtype=np.int64)
    degree_histogram = Counter(map(int, degree_values))

    def distance(source, target, limit=8):
        if source == target:
            return 0
        queue = deque([(source, 0)])
        seen = {source}
        while queue:
            current, hops = queue.popleft()
            if hops == limit:
                continue
            for neighbor in outgoing.get(current, ()):
                if neighbor == target:
                    return hops + 1
                if neighbor not in seen:
                    seen.add(neighbor)
                    queue.append((neighbor, hops + 1))
        return None

    report = {
        "nodes": len(ids),
        "routes": route_counts,
        "candidate_records_before_union": candidate_records,
        "directed_edges_after_union": len(graph_rows),
        "undirected_edges_after_union": len(undirected),
        "candidate_policy": {
            "dense_and_bm25_top_k": 20,
            "structural_page_window": 2,
            "within_document_semantic_neighbors": 3,
            "adjacent_page_neighbors": 2,
            "gold_or_query_used_for_candidate_discovery": False,
            "precomputed_candidate_run": str(args.candidate_run),
        },
        "route_feature_schema": FEATURE_SCHEMA,
        "degree": {
            "min": int(degree_values.min()),
            "p50": float(np.quantile(degree_values, 0.5)),
            "p90": float(np.quantile(degree_values, 0.9)),
            "p99": float(np.quantile(degree_values, 0.99)),
            "max": int(degree_values.max()),
            "mean": float(degree_values.mean()),
            "histogram": {str(key): value for key, value in sorted(degree_histogram.items())},
        },
        "isolated_nodes": int((degree_values == 0).sum()),
        "edge_scope": {
            "cross_document": int(cross_document),
            "cross_page_same_document": int(cross_page),
            "cross_modality": int(cross_modality),
        },
        "directed_edge_scope": dict(sorted(directed_scope.items())),
        "modality_pair_edges": dict(sorted(modality_pairs.items())),
        "directed_modality_pair_edges": dict(sorted(directed_modality_pairs.items())),
        "node_type_pair_edges": dict(sorted(node_type_pairs.items())),
        "gold_evaluation_only_after_graph_freeze": True,
        "files": {
            "route_graph_directed": "route_graph_directed.jsonl",
            "potential_edges_undirected": "potential_edges_undirected.jsonl",
        },
        "input_hashes": {
            "canonical": sha(args.canonical),
            "retrieval_views": sha(args.views),
            "node_vectors": sha(args.node_vectors),
            "route_candidates": route_hashes,
        },
    }

    if not args.skip_evaluation:
        qa = list(rows(args.qa))
        missing_targets = sorted(
            {
                target
                for record in qa
                for target in record["target_node_ids"]
                if target not in idset
            }
        )
        if missing_targets:
            raise ValueError(f"Golden QA contains targets absent from the graph: {missing_targets[:5]}")

        pair_total = pair_hit = directed_pair_hit = directed_pair_any_hit = 0
        unique_gold_pairs = set()
        unique_gold_pair_hits = set()
        hop_pairs = Counter()
        hop_buckets = Counter()
        qa_hops = Counter()
        by_count = defaultdict(Counter)
        by_modality = defaultdict(Counter)
        for record in qa:
            targets = record["target_node_ids"]
            pairs = list(combinations(sorted(set(targets)), 2))
            pair_total += len(pairs)
            pair_hit += sum(tuple(sorted(pair)) in undirected for pair in pairs)
            unique_gold_pairs.update(tuple(sorted(pair)) for pair in pairs)
            unique_gold_pair_hits.update(
                tuple(sorted(pair)) for pair in pairs if tuple(sorted(pair)) in undirected
            )
            directed_pair_any_hit += sum(
                (left, right) in directed or (right, left) in directed
                for left, right in pairs
            )
            directed_pair_hit += sum(
                (left, right) in directed and (right, left) in directed
                for left, right in pairs
            )
            distances = []
            for source in targets:
                for target in targets:
                    if source == target:
                        continue
                    hops = distance(source, target)
                    distances.append(hops)
                    hop_pairs["beyond_8_or_unreachable" if hops is None else str(hops)] += 1
                    bucket = (
                        "beyond_8_or_unreachable" if hops is None else
                        "1_hop" if hops == 1 else
                        "2_hops" if hops == 2 else
                        "3_to_8_hops" if hops > 2 else
                        "0_hop"
                    )
                    hop_buckets[bucket] += 1
            maximum = None if any(hops is None for hops in distances) else max(distances, default=0)
            label = "beyond_8_or_unreachable" if maximum is None else (
                "3_to_8_hops" if maximum > 2 else str(maximum)
            )
            qa_hops[label] += 1
            by_count[len(targets)][label] += 1
            by_modality[record["modality_combination"]][label] += 1

        import torch
        from train_gold_frozen_ranker import Corpus, make_samples

        query_vectors = np.load(args.query_vectors, mmap_mode="r", allow_pickle=False)
        if node_vectors.shape[0] != len(ids) or query_vectors.shape[0] != len(qa):
            raise ValueError("embedding row count does not match canonical nodes / Golden QA")
        if query_vectors.shape[1] != node_vectors.shape[1]:
            raise ValueError("query and node embedding dimensions differ")
        corpus = Corpus(
            ids,
            {
                node_id: {
                    "doc": meta[node_id]["document_id"],
                    "page": meta[node_id]["page_number"],
                    "text": meta[node_id]["content_text"],
                }
                for node_id in ids
            },
            torch.from_numpy(np.asarray(node_vectors, dtype=np.float32)),
            route_graph,
        )
        _, supervision = make_samples(
            qa,
            corpus,
            torch.from_numpy(np.asarray(query_vectors, dtype=np.float32)),
            {},
            args.dense_k,
            5,
        )
        report.update(
            {
                "qa_count": len(qa),
                "gold_target_pair_coverage": {
                    "qa_pair_occurrences": {
                        "covered": pair_hit,
                        "total": pair_total,
                        "ratio": pair_hit / max(1, pair_total),
                    },
                    "unique_target_pairs": {
                        "covered": len(unique_gold_pair_hits),
                        "total": len(unique_gold_pairs),
                        "ratio": len(unique_gold_pair_hits) / max(1, len(unique_gold_pairs)),
                    },
                },
                "directed_target_pair_coverage": {
                    "at_least_one_direction": directed_pair_any_hit,
                    "bidirectional": directed_pair_hit,
                    "total": pair_total,
                },
                "directed_target_pair_shortest_hops": dict(sorted(hop_pairs.items())),
                "gold_evidence_pair_reachability": {
                    "hop_cap": 8,
                    "ordered_target_pairs": sum(hop_buckets.values()),
                    "by_shortest_hop_bucket": dict(sorted(hop_buckets.items())),
                },
                "qa_complete_directed_reachability_max_hop": dict(sorted(qa_hops.items())),
                "qa_reachability_by_target_count": {
                    str(count): dict(sorted(values.items()))
                    for count, values in sorted(by_count.items())
                },
                "qa_reachability_by_modality_combination": {
                    key: dict(sorted(values.items()))
                    for key, values in sorted(by_modality.items())
                },
                "actual_training_candidate_logic": {
                    "dense_k": args.dense_k,
                    "output_k": 5,
                    **supervision,
                },
                "input_hashes": {
                    **report["input_hashes"],
                    "qa": sha(args.qa),
                    "query_vectors": sha(args.query_vectors),
                },
            }
        )

    write_json(args.run / "graph_evaluation_report.json", report)
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
