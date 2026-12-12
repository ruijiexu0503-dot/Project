import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))
from state_supervision import claim_supports, load_reviews, partial_claim_counts, reversed_preferences, state_gains
from build_qwen35_pairwise_preferences import convert_reviews, expected_pairs
from train_gold_frozen_ranker import load_preferences


class StateSupervisionTests(unittest.TestCase):
    def test_pairwise_reviews_map_choices_to_node_ids_and_mask_ties(self):
        candidates = [{"draft_id": "q", "candidate_id": "C", "selected_ids": ["S"],
                       "paired_positive_target_ids": ["T", "T2"]}]
        expected = expected_pairs(candidates)
        reviews = []
        for pair_id, pair in expected.items():
            candidate_position = pair["candidate_display"]
            reviews.append({"pair_id": pair_id, **pair,
                            "choice": candidate_position if pair["comparison_target_id"] == "T" else "TIE",
                            "confidence": 0.9, "parse_error": None})
        qwen, combined, conflicts, report = convert_reviews(candidates, reviews, {"q"}, [])
        self.assertEqual(len(qwen), 1)
        self.assertEqual(conflicts, [])
        self.assertEqual(qwen[0]["preferred_candidate_id"], "C")
        self.assertEqual(qwen[0]["dispreferred_candidate_id"], "T")
        self.assertEqual(combined, qwen)
        self.assertEqual(report["ties_and_unknowns_masked"], 1)
        self.assertEqual(report["candidate_win_position_counts"]["A"]["candidate_wins"], 1)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "preferences.jsonl"
            path.write_text(json.dumps(qwen[0]) + "\n", encoding="utf-8")
            indexed = load_preferences(path, [{"draft_id": "q"}], {"S", "C", "T", "T2"})
        self.assertEqual(indexed["q"][frozenset({"S"})], [("C", "T")])

    def test_pairwise_conflicts_are_reported_but_excluded_from_training(self):
        candidates = [{"draft_id": "q", "candidate_id": "C", "selected_ids": ["S"],
                       "paired_positive_target_ids": ["T"]}]
        pair_id, pair = next(iter(expected_pairs(candidates).items()))
        review = {"pair_id": pair_id, **pair, "choice": pair["candidate_display"],
                  "confidence": 0.9, "parse_error": None}
        baseline = [{"draft_id": "q", "selected_ids": ["S"],
                     "preferred_candidate_id": "T", "dispreferred_candidate_id": "C",
                     "preferred_outcome_utility": 1.0, "dispreferred_outcome_utility": 0.0}]
        qwen, combined, conflicts, report = convert_reviews(candidates, [review], {"q"}, baseline)
        self.assertEqual(qwen, [])
        self.assertEqual(combined, baseline)
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(report["conflicts_with_existing_preference"], 1)

    def test_indices_are_keys_and_joint_claim_needs_both_nodes(self):
        record = {
            "draft_id": "q",
            "gold_evidence_draft": [
                {"evidence_index": 3, "canonical_node_id": "B"},
                {"evidence_index": 1, "canonical_node_id": "A"},
                {"evidence_index": 9, "canonical_node_id": "C"},
            ],
            "answer_claims": [
                {"supporting_evidence_indices": [1, 3]},
                {"supporting_evidence_indices": [9]},
            ],
        }
        supports = claim_supports(record)
        self.assertEqual(state_gains(supports, [], ["A", "B", "C", "noise"]), [None, None, 1, None])
        self.assertEqual(state_gains(supports, ["C", "A"], ["A", "B", "noise"]), [None, 2, None])
        self.assertEqual(state_gains(supports, ["alternate", "A"], ["B"]), [None])
        self.assertEqual(state_gains(supports, ["alternate", "A"], ["B"], {"B": 2}), [2])
        for claim in record["answer_claims"]:
            claim["claim_id"] = "repeated"
        with self.assertRaisesRegex(ValueError, "duplicate claim ID"):
            claim_supports(record)
        record["answer_claims"][0]["supporting_evidence_indices"] = [5]
        with self.assertRaisesRegex(ValueError, "unknown evidence"):
            claim_supports(record)

    def test_partial_claim_counts_use_only_newly_completed_annotated_claims(self):
        supports = tuple(map(frozenset, [{"A"}, {"A", "B"}, {"B"}, {"C"}]))
        candidates = ["A", "B", "C", "other"]
        self.assertEqual(partial_claim_counts(supports, [], candidates), [1, 1, 1, None])
        self.assertEqual(partial_claim_counts(supports, ["A"], candidates), [None, 2, 1, None])
        self.assertEqual(partial_claim_counts(supports, ["A"], ["C", "B"], {"B": 1}), [1, None])
        self.assertEqual(partial_claim_counts(supports, ["A", "C"], ["B"]), [None])
        self.assertEqual(partial_claim_counts(supports, ["other"], candidates), [None] * 4)

    def test_a_review_is_valid_only_for_its_question_and_exact_state(self):
        reviews = [
            {"draft_id": "q", "selected_ids": [source], "candidate_id": node, "gain": gain,
             "rationale": "Synthetic fixture to validate state-specific reviewed targets."}
            for source, a, b in [("S1", 0, 2), ("S2", 2, 0)]
            for node, gain in [("A", a), ("B", b)]
        ]
        allowed = {"S1", "S2", "A", "B", "unknown"}
        records = [{"draft_id": "q"}]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "reviews.jsonl"
            path.write_text("\n".join(map(json.dumps, reviews)), encoding="utf-8")
            states = load_reviews(path, records, allowed)["q"]
            gains = state_gains((), ["S1"], ["A", "B", "unknown"], states[frozenset({"S1"})])
            self.assertEqual(gains, [0, 2, None])
            self.assertEqual(reversed_preferences(states.items()), 1)
            self.assertEqual(reversed_preferences([(["S1"], {"A": 0, "B": 2}),
                                                   (["S2"], {"A": 2})]), 0)
            self.assertEqual(reversed_preferences([(["S1"], {"A": 0, "B": 2}),
                                                   ([], {"A": 2, "B": 0})]), 0)
            invalid = [({"draft_id": "heldout"}, "training query"),
                       ({"selected_ids": ["unknown-id"]}, "unknown selected"),
                       ({"candidate_id": "S1"}, "unselected"),
                       ({"gain": False}, "gain must"),
                       ({"rationale": " "}, "rationale")]
            for changes, error in invalid:
                with self.subTest(changes=changes):
                    path.write_text(json.dumps({**reviews[0], **changes}), encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, error):
                        load_reviews(path, records, allowed)
            path.write_text("\n".join(map(json.dumps, [reviews[0], {**reviews[0], "gain": 1}])))
            with self.assertRaisesRegex(ValueError, "conflicting"):
                load_reviews(path, records, allowed)


if __name__ == "__main__":
    unittest.main()
