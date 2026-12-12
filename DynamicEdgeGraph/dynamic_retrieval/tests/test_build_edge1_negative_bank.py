import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from build_edge1_negative_bank import ambiguous_nodes, edge_vectors, phrase, select_group, support_phrases


def test_borderline_fact_copy_with_an_inserted_footnote_is_quarantined():
    sentence = "The region has one of the lowest levels of water availability in the world"
    original = phrase(sentence)
    alternative = phrase(sentence.replace("region", "region (1)"))
    nodes = {"a": original, "b": " unrelated facts ", "c": alternative}
    reasons = ambiguous_nodes(list(nodes), ("a", "b"), {"a": {original}, "b": {nodes["b"]}},
                              {n: ("doc", i) for i, n in enumerate(nodes)},
                              nodes, {n: {n} for n in nodes})
    assert reasons["a"]["c"] == ["review_long_fact_overlap"]


def test_exclude_fact_copies_preserves_numeric_distinctions():
    question = {"draft_id": "q", "answer_claims": [
        {"claim_text": "The table reports 1.2%.",
         "evidence_spans": [{"canonical_node_id": "a", "text": "rate ≤ 1.2%"}]},
        {"claim_text": "red was second",
         "evidence_spans": [{"canonical_node_id": "b", "text": "red was second"}]}]}
    docs = {"a": "baseline text", "b": "second section", "x": "The rate ≤ 1.2% (table)",
            "y": "The rate > 1.2% (table)", "z": "<td>the table reports 1.2%.</td>"}
    norms = {n: phrase(t) for n, t in docs.items()}
    pages = {n: ("doc", i) for i, n in enumerate(docs)}
    reasons = ambiguous_nodes(list(docs), ("a", "b"), support_phrases(question, ("a", "b")),
                              pages, norms, {n: set(t.split()) for n, t in docs.items()})
    assert set(reasons["a"]) == {"x", "z"}
    assert all(v == ["annotated_fact_present"] for v in reasons["a"].values())


def test_mining_keeps_highest_scores_and_only_uses_cluster_matches_near_top():
    rows = [{"pair": ("a", str(i)), "cluster": 1 if i in (0, 5, 6, 8) else 0}
            for i in range(10)]
    selected = select_group(rows, 4, gold_cluster=1)
    assert [(n["pair"][1], n["selection"]) for n in selected] == [
        ("0", "bge_hard"), ("1", "bge_hard"), ("5", "same_cluster"), ("6", "same_cluster")]
    assert [n["pair"] for n in select_group(rows, 4, -1)] == [n["pair"] for n in rows[:4]]


def test_edge_mining_representation_is_order_independent():
    nodes = np.array([[0.7, 0.3, -0.5], [0.2, -0.4, 0.2]], dtype=np.float32)
    result = edge_vectors(nodes, np.array([[0, 1], [1, 0]]))
    np.testing.assert_array_equal(result[0], result[1])
