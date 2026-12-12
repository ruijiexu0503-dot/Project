import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from edge1_negative_bank import epoch_draws, validate_bank


def fixture_bank():
    ids = list("abcdefghijkl")
    scores = {n: float(i) for i, n in enumerate(ids)}
    items = []
    for i, other in enumerate(ids[2:]):
        kept = ids[i % 2]
        items.append({"pair": [kept, other], "group": "keep_left" if kept == "a" else "keep_right",
                      "selection": "bge_hard", "base_score": scores[kept] + scores[other]})
    for a, b in zip(ids[2:-1], ids[3:]):
        items.append({"pair": [a, b], "group": "zero_gold", "selection": "same_cluster",
                      "cluster": 5, "base_score": scores[a] + scores[b]})
    row = {"draft_id": "q", "gold_ids": ["b", "a"], "gold_cluster": 5, "negatives": items}
    return row, {"q": (("a", "b"), scores)}


def test_draws_replay_after_row_reorder_and_rotate():
    row, pools = fixture_bank()
    def run():
        return epoch_draws("q", validate_bank([row], pools, 8)["q"], 8, 3, 21)
    draws = run()
    row["negatives"].reverse()
    assert run() == draws
    for draw in draws:
        assert len({n.pair for n in draw}) == 8
        assert {n.group for n in draw} == {"keep_left", "keep_right", "zero_gold"}
        assert {n.selection for n in draw} == {"same_cluster", "bge_hard"}
    assert len({n for draw in draws for n in draw}) > 8


@pytest.mark.parametrize("defect", ["positive", "duplicate", "stale_score", "category", "cluster", "missing"])
def test_bank_rejects_bad_rows(defect):
    row, pools = fixture_bank()
    candidates = row["negatives"]
    if defect == "positive":
        candidates[0]["pair"] = row["gold_ids"]
    elif defect == "duplicate":
        candidates.append(dict(candidates[0], pair=list(reversed(candidates[0]["pair"]))))
    elif defect == "stale_score":
        candidates[0]["base_score"] += .25
    elif defect == "category":
        candidates[0]["group"] = "zero_gold"
    elif defect == "cluster":
        candidates[-1]["cluster"] = 0
    else:
        pools["uncovered-by-bank"] = pools["q"]
    with pytest.raises(ValueError):
        validate_bank([row], pools, 8)
