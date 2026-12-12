import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from DynamicEdgeGraph.stage1_candidate_pruning.src import build_pdf_v3_route_graph
from DynamicEdgeGraph.stage1_candidate_pruning.src import vldocir_merge_embedding_shards


class PdfV3RouteGraphTests(unittest.TestCase):
    def test_union_preserves_route_scores_rank_priority_and_modality(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            run = root / "graph"
            routes = run / "route_candidates"
            routes.mkdir(parents=True)
            nodes = [
                {"canonical_node_id": "a", "document_id": "d", "page_number": 1,
                 "modality": "TEXT", "node_type": "TEXT", "content_text": "text"},
                {"canonical_node_id": "b", "document_id": "d", "page_number": 2,
                 "modality": "VISUAL", "node_type": "VISUAL", "content_text": "visual"},
                {"canonical_node_id": "c", "document_id": "e", "page_number": 1,
                 "modality": "VISUAL", "node_type": "CAPTION", "content_text": "other"},
            ]
            (root / "nodes.jsonl").write_text(
                "".join(json.dumps(node) + "\n" for node in nodes), encoding="utf-8"
            )
            (root / "views.jsonl").write_text(
                "".join(json.dumps({"node_id": node["canonical_node_id"]}) + "\n" for node in nodes),
                encoding="utf-8",
            )
            np.save(root / "node_vectors.npy", np.asarray([[1.0, 0.0], [0.9, 0.1], [0.0, 1.0]], dtype=np.float32))
            candidates = {
                "qwen3_0_6b_dense": [
                    {"source_id": "a", "target_id": "b", "rank": 3,
                     "raw_score": 0.8, "model": "qwen"},
                ],
                "bm25": [
                    {"source_id": "a", "target_id": "b", "rank": 1,
                     "raw_score": 4.1, "model": "bm25"},
                ],
                "structural": [
                    {"source_id": "b", "target_id": "c", "rank": 1,
                     "raw_score": 0.5, "model": "page-window"},
                ],
            }
            for route, records in candidates.items():
                (routes / f"{route}.jsonl").write_text(
                    "".join(json.dumps(record) + "\n" for record in records),
                    encoding="utf-8",
                )

            with patch(
                "sys.argv",
                [
                    "build_pdf_v3_route_graph",
                    "--run", str(run),
                    "--canonical", str(root / "nodes.jsonl"),
                    "--views", str(root / "views.jsonl"),
                    "--node-vectors", str(root / "node_vectors.npy"),
                    "--skip-evaluation",
                    "--routes", "qwen3_0_6b_dense", "bm25", "structural",
                    "within_document_embedding_topk", "same_document_adjacent_page",
                ],
            ):
                build_pdf_v3_route_graph.main()

            directed = [
                json.loads(line)
                for line in (run / "route_graph_directed.jsonl").read_text().splitlines()
            ]
            edge = next(row for row in directed if row["source_id"] == "a")
            self.assertEqual(edge["source_rank"], 1)
            self.assertAlmostEqual(edge["semantic_cosine"], 0.9 / (0.9**2 + 0.1**2) ** 0.5)
            self.assertEqual(edge["route_features"][:5], [1.0, 1.0, 1.0, 0.0, 0.0])
            self.assertEqual(edge["route_features"][9], 1.0)
            self.assertEqual(edge["route_features"][-1], -1.0)

            report = json.loads((run / "graph_evaluation_report.json").read_text())
            self.assertEqual(report["directed_edges_after_union"], 3)
            self.assertEqual(report["undirected_edges_after_union"], 2)
            self.assertEqual(report["edge_scope"]["cross_modality"], 1)
            self.assertEqual(report["modality_pair_edges"]["TEXT+VISUAL"], 1)
            self.assertEqual(report["routes"]["within_document_embedding_topk"], 2)
            self.assertEqual(report["routes"]["same_document_adjacent_page"], 2)
            self.assertEqual(report["candidate_records_before_union"], 7)

    def test_embedding_shards_merge_only_when_view_manifests_match(self):
        with tempfile.TemporaryDirectory() as temp:
            model_dir = Path(temp) / "qwen3_0_6b_dense"
            shards = model_dir / "shards"
            shards.mkdir(parents=True)
            for start, end, rows in ((0, 2, [[1.0, 0.0], [0.0, 1.0]],), (2, 3, [[1.0, 1.0]],)):
                array_path = shards / f"{start:06d}_{end:06d}.npy"
                np.save(array_path, np.asarray(rows, dtype=np.float32))
                summary = {
                    "route": "qwen3_0_6b_dense",
                    "range": {"start": start, "end": end, "total_views": 3},
                    "dimensions": 2,
                    "model_config_sha256": {"config.json": "same"},
                    "views_sha256": "same-view-hash",
                    "embedding": {"pooling": "last_token", "padding_side": "left", "max_length": 512},
                }
                (shards / f"{start:06d}_{end:06d}.json").write_text(
                    json.dumps(summary), encoding="utf-8"
                )

            with patch(
                "sys.argv",
                ["vldocir_merge_embedding_shards", "--model-dir", str(model_dir), "--expected-views", "3"],
            ):
                vldocir_merge_embedding_shards.main()

            merged = np.load(model_dir / "view_vectors.npy")
            self.assertEqual(merged.shape, (3, 2))
            self.assertEqual(merged[2].tolist(), [1.0, 1.0])

            second = shards / "000002_000003.json"
            summary = json.loads(second.read_text())
            summary["views_sha256"] = "different-view-hash"
            second.write_text(json.dumps(summary), encoding="utf-8")
            with patch(
                "sys.argv",
                ["vldocir_merge_embedding_shards", "--model-dir", str(model_dir), "--expected-views", "3"],
            ):
                with self.assertRaisesRegex(ValueError, "incompatible shard"):
                    vldocir_merge_embedding_shards.main()


if __name__ == "__main__":
    unittest.main()
