import sys
import unittest
from pathlib import Path

import torch

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))
import train_gold_frozen_ranker as trainer
from model import DynamicEdgeConfig, DynamicEdgeRanker
from route_graph import RouteGraph


class GoldTrainerTests(unittest.TestCase):
    def setUp(self):
        torch.manual_seed(240)
        self.ids = ["methods", "results", "method_detail", "result_detail", "topic_only", "unreachable"]
        vectors = torch.eye(len(self.ids))
        self.query = vectors[4]
        pages = [1, 1, 2, 2, 3, 5]
        node_meta = {node: {"doc": "report", "page": page} for node, page in zip(self.ids, pages)}
        edges = [
            {"source_id": source, "target_id": target, "provenance": ["same_document_adjacent_page"]}
            for source in ("methods", "results")
            for target in ("method_detail", "result_detail")
        ]
        self.graph = RouteGraph(edges)
        self.corpus = trainer.Corpus(self.ids, node_meta, vectors, self.graph)
        self.similarities = vectors @ self.query
        self.dense_ids = ["topic_only", "methods", "results", "result_detail", "method_detail", "unreachable"]
        self.model = DynamicEdgeRanker(config=DynamicEdgeConfig(input_dim=6, dim=8, hidden=16, dropout=0))

    def test_graph_expansion_and_route_mask_use_only_available_directed_edges(self):
        for selected in ([], ["methods"], ["method_detail"]):
            with self.subTest(selected=selected):
                candidates = trainer.propose(self.dense_ids, selected, self.graph, self.corpus.index, 1)
                expected = {"topic_only"}
                if selected == ["methods"]:
                    expected.update(("method_detail", "result_detail"))
                self.assertEqual(set(candidates), expected)
                self.assertEqual(len(candidates), len(expected))
                result = trainer.forward_state(
                    self.model, self.query, selected, candidates, self.corpus, self.similarities, "cpu"
                )
                reached = dict(zip(candidates, result["has_route"][0].tolist()))
                self.assertFalse(reached["topic_only"])
                self.assertEqual(result["work_counts"]["route_updates"], len(expected) - 1)
                self.assertTrue(all(reached[target] for target in expected - {"topic_only"}))

    def test_training_keeps_opposite_preferences_and_masks_unknowns(self):
        query = torch.tensor([1.0, 0.9, 0.1, 0.05, 0.2, 0.0])
        gold_ids = ["methods", "results", "unreachable"]
        record = {
            "draft_id": "q", "question": "How was the experiment run and what did it find?",
            "gold_evidence_draft": [
                {"canonical_node_id": node, "evidence_index": i, "document_id": "report"}
                for i, node in enumerate(gold_ids)
            ],
            "answer_claims": [{"supporting_evidence_indices": [i]} for i in range(len(gold_ids))],
        }
        reviewed = {
            frozenset(["methods"]): {"result_detail": 1, "method_detail": 0},
            frozenset(["results"]): {"method_detail": 1, "result_detail": 0},
        }
        groups, _ = trainer.make_samples([record], self.corpus, query[None], {"q": reviewed}, 3, 5)
        samples = {frozenset(sample.selected): sample for sample in groups[0]}
        for selected, judgement in reviewed.items():
            sample = samples[selected]
            self.assertNotIn("unreachable", sample.candidates)
            gains = dict(zip(sample.candidates, sample.gains))
            self.assertIsNone(gains["topic_only"])
            for node, grade in judgement.items():
                self.assertEqual(gains[node], grade)

            scores = torch.zeros(1, len(sample.candidates), requires_grad=True)
            trainer.state_loss(scores, sample.gains).backward()
            grads = dict(zip(sample.candidates, scores.grad[0].tolist()))
            self.assertEqual(grads["topic_only"], 0.0)
            for node, grade in judgement.items():
                if grade == 0:
                    self.assertGreater(grads[node], 0.0)
                else:
                    self.assertLess(grads[node], 0.0)

    def test_reachable_partial_candidates_can_train_without_reviewed_negatives(self):
        record = {
            "draft_id": "claim-counts", "question": "What facts do these two sections establish?",
            "gold_evidence_draft": [{"canonical_node_id": node, "evidence_index": i}
                                    for i, node in enumerate(("methods", "results"))],
            "answer_claims": [{"supporting_evidence_indices": [i]} for i in (0, 0, 1)],
        }
        groups, audit = trainer.make_samples([record], self.corpus, self.query[None], {}, 6, 5)
        sample = next(sample for sample in groups[0] if not sample.selected)
        self.assertEqual(audit["states_with_graded_gain_pairs"], 0)
        self.assertEqual(audit["states_with_partial_claim_pairs"], 1)
        scores = torch.zeros(1, len(sample.candidates), requires_grad=True)
        trainer.state_loss(scores, sample.gains, sample.claim_counts).backward()
        gradients = dict(zip(sample.candidates, scores.grad[0].tolist()))
        self.assertLess(gradients["methods"], 0.0)
        self.assertGreater(gradients["results"], 0.0)
        self.assertEqual(gradients["topic_only"], 0.0)

    def test_second_step_uses_model_selected_node_to_reach_a_candidate(self):
        query = torch.tensor([0.8, 0.9, 0.1, 0.05, 0.2, 0.0])
        # Dense would pick results first. This scorer picks methods, and then
        # reaches result_detail through the actual directed edge from methods.
        observed = []

        def score_targets(module, args, kwargs, output):
            selected = kwargs["selected_content"][0][kwargs["selected_mask"][0]]
            observed.append([self.ids[index] for index in selected.argmax(-1).tolist()])
            preference = torch.tensor([5.0, 1.0, 3.0, 7.0, 0.0, -1.0])
            output["scores"] = kwargs["target_content"] @ preference
            return output

        hook = self.model.register_forward_hook(score_targets, with_kwargs=True)
        try:
            predicted, route_updates = trainer.rollout(self.model, query, self.corpus, 2, 2, "cpu")
        finally:
            hook.remove()
        self.assertEqual(list(predicted), ["methods", "result_detail"])
        self.assertEqual(observed, [[], ["methods"]])
        self.assertGreater(route_updates, 0)

    def test_multiple_pairs_share_forward_without_cross_pair_labels(self):
        scores = torch.tensor([[0.2, -0.3, 0.5, 0.1]], requires_grad=True)
        pairs = ((0, 1), (2, 3))
        loss = trainer.state_loss(scores, (None,) * 4, preference_pairs=pairs)
        expected = (torch.nn.functional.softplus(scores[0, 1] - scores[0, 0])
                    + torch.nn.functional.softplus(scores[0, 3] - scores[0, 2])) / 2
        self.assertTrue(torch.allclose(loss, expected))
        loss.backward()
        self.assertLess(scores.grad[0, 0], 0)
        self.assertGreater(scores.grad[0, 1], 0)
        self.assertLess(scores.grad[0, 2], 0)
        self.assertGreater(scores.grad[0, 3], 0)


if __name__ == "__main__":
    unittest.main()
