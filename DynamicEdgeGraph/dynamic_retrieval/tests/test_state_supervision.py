import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))
from state_supervision import claim_supports, load_reviews, partial_claim_counts, reversed_preferences, state_gains


class StateSupervisionTests(unittest.TestCase):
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
