"""Build the document-local graph from the same directed proposals used by the trainer."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np

from route_graph import RouteGraph


def rows(path):
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--embeddings", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--semantic-neighbors", type=int, default=3)
    parser.add_argument("--page-neighbors", type=int, default=2)
    args = parser.parse_args()
    views = rows(args.data / "representations/retrieval_views.jsonl")
    ids = rows(args.data / "representations/embedding_ids.jsonl")
    vector_path = args.embeddings / "qwen3_0_6b_dense/view_vectors.npy"
    vectors = np.load(vector_path, mmap_mode="r")
    if len(views) != len(ids) or len(ids) != len(vectors):
        raise ValueError("view/ID/vector mismatch")
    if any(row["embedding_row"] != i or row["node_id"] != views[i]["node_id"]
           for i, row in enumerate(ids)):
        raise ValueError("noncanonical embedding row mapping")
    node_ids = [row["node_id"] for row in ids]
    graph = RouteGraph.for_corpus(
        node_ids, dict(zip(node_ids, views)), vectors,
        semantic_neighbors=args.semantic_neighbors, page_neighbors=args.page_neighbors,
    )
    args.out.mkdir(parents=True, exist_ok=False)
    count = 0
    with (args.out / "edges.jsonl").open("w", encoding="utf-8") as out:
        for record in graph.records():
            out.write(json.dumps(record, sort_keys=True) + "\n")
            count += 1
    manifest = {
        "nodes": len(ids), "edges": count, "documents": len({row["document_id"] for row in views}),
        "embedding_path": str(vector_path), "semantic_neighbors": args.semantic_neighbors,
        "page_neighbors": args.page_neighbors,
        "candidate_policy": "document-local exact vector top-k plus adjacent-page topology",
        "cross_document_policy": "Dense retrieval only in initial release",
    }
    (args.out / "graph_manifest.json").write_text(json.dumps(manifest, indent=2) + "\n",
                                                  encoding="utf-8")
    print(json.dumps(manifest))


if __name__ == "__main__":
    main()
