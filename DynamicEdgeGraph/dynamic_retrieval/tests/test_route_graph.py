import json
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))
from route_graph import RouteGraph


class RouteGraphTests(unittest.TestCase):
    def setUp(self):
        self.nodes = {
            "a": {"doc": "d", "page": 2}, "b": {"doc": "d", "page": 11},
            "c": {"doc": "e", "page": 2}, "x": {"doc": "d", "page": None},
        }

    def test_feature_contract_and_real_directed_edges(self):
        graph = RouteGraph([
            {"source_id": "a", "target_id": "b", "provenance": ["semantic"], "source_rank": 2},
            {"source_id": "a", "target_id": "b", "provenance": ["explicit_reference"]},
            {"source_id": "c", "target_id": "b", "provenance": ["unfamiliar"]},
            {"source_id": "x", "target_id": "b", "provenance": ["structural"]},
        ])
        inbound = graph.routes(["x", "a", "c", "a"], ["b", "a"], self.nodes, depths={("a", "b"): 1})
        self.assertEqual(inbound[1], [])
        self.assertEqual(dict(inbound[0])["a"], (1, 0, 0, 1, 0, 1, 0, 1, 1, .5, 1, .5))
        self.assertEqual(dict(inbound[0])["c"], (0, 0, 0, 0, 1, 0, 0, 0, 0, 0, 0, -1))
        self.assertEqual(dict(inbound[0])["x"], (0, 0, 1, 0, 0, 1, 0, 0, 0, 0, 0, -1))
        self.assertEqual(graph.routes(["b"], ["a"], self.nodes), [[]])
        self.assertEqual(graph.routes([], ["a", "c"], self.nodes), [[], []])
        self.assertEqual(len(inbound[0]), 3)

    def test_default_graph_and_imported_graph_are_identical(self):
        ids = ["a", "b", "c", "x"]
        self.nodes["b"]["page"] = 3
        vecs = np.array([[1., 0.], [1., 0.], [1., 0.], [0., 1.]])
        graph = RouteGraph.for_corpus(ids, self.nodes, vecs, semantic_neighbors=1, page_neighbors=1)
        self.assertEqual(graph.targets("c"), ())
        self.assertEqual(graph.targets("a"), ("b",))
        self.assertIn("within_document_embedding_topk", next(graph.records())["provenance"])
        self.assertIn("same_document_adjacent_page", next(graph.records())["provenance"])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "edges.jsonl"
            path.write_text("".join(json.dumps(row) + "\n" for row in graph.records()))
            restored = RouteGraph.from_jsonl(path)
        self.assertEqual(list(graph.records()), list(restored.records()))
        self.assertEqual(graph.routes(["a", "c"], ["b"], self.nodes),
                         restored.routes(["a", "c"], ["b"], self.nodes))

    def test_invalid_depth_is_rejected(self):
        graph = RouteGraph([{"source_id": "a", "target_id": "b", "provenance": "entity"}])
        with self.assertRaisesRegex(ValueError, "depth"):
            graph.routes(["a"], ["b"], self.nodes, depths={("a", "b"): 3})


if __name__ == "__main__":
    unittest.main()
