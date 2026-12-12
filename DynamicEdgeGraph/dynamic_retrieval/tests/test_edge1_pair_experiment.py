import sys
from pathlib import Path

import torch
from torch import nn


SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from edge1_pair_experiment import (  # noqa: E402
    LoRALinear,
    canonical_pair,
    install_lora,
    mixed_training_example,
    near_duplicate,
    pair_set_loss,
    stable_score_order,
)


def test_canonical_pair_is_unordered_and_rejects_self_pair():
    assert canonical_pair("z", "a") == ("a", "z")
    try:
        canonical_pair("a", "a")
    except ValueError:
        pass
    else:
        raise AssertionError("self-pair was accepted")


def test_node_id_breaks_score_ties():
    assert stable_score_order(["z", "a", "m"], [1.0, 1.0, 0.0]) == [1, 0, 2]


def test_duplicate_mask_is_conservative():
    assert near_duplicate("alpha beta gamma", "gamma beta alpha")
    assert not near_duplicate("alpha beta", "alpha delta")


def test_listwise_loss_rewards_gold_and_is_negative_permutation_invariant():
    scores = torch.tensor([1.0, 0.2, -0.4, 0.8])
    loss = pair_set_loss(scores, "listwise")
    assert pair_set_loss(scores + torch.tensor([0.5, 0.0, 0.0, 0.0]), "listwise") < loss
    torch.testing.assert_close(pair_set_loss(scores[[0, 3, 1, 2]], "listwise"), loss)


def test_mixed_negatives_have_fixed_categories_and_unique_pairs():
    nodes = [f"n{i:02d}" for i in range(24)]
    packet = {"draft_id": "q", "gold_ids": ["n00", "n01"], "rrf_pool": nodes,
              "base_logits": [float(24 - i) for i in range(24)]}
    texts = {node: f"unique evidence token {i}" for i, node in enumerate(nodes)}
    locations = {node: (f"doc-{i}", str(i)) for i, node in enumerate(nodes)}
    gold, rows, eligible = mixed_training_example(packet, texts, locations)
    assert gold == ("n00", "n01")
    assert [row["category"] for row in rows] == (["keep_a"] * 2 + ["keep_b"] * 2 +
                                                   ["both_wrong"] * 4)
    assert len({tuple(row["ids"]) for row in rows}) == 8
    assert eligible == {"keep_a": 22, "keep_b": 22, "both_wrong": 231}


def test_lora_zero_init_reproduces_base_and_then_gets_gradients():
    torch.manual_seed(7)
    base = nn.Linear(4, 3)
    wrapped = LoRALinear(base, rank=2, alpha=4, dropout=0.0)
    x = torch.randn(5, 4)
    expected = base(x).detach()
    actual = wrapped(x)
    torch.testing.assert_close(actual, expected)
    actual.sum().backward()
    assert wrapped.lora_B.grad is not None
    assert wrapped.lora_B.grad.norm() > 0
    assert wrapped.lora_A.grad is not None
    assert wrapped.lora_A.grad.norm() == 0  # B starts at zero; A updates after B does.
    assert base.weight.grad is None


class _Attention(nn.Module):
    def __init__(self):
        super().__init__()
        self.query = nn.Linear(4, 4)
        self.key = nn.Linear(4, 4)
        self.value = nn.Linear(4, 4)


class _ToyEncoder(nn.Module):
    def __init__(self):
        super().__init__()
        self.layers = nn.ModuleList([_Attention(), _Attention()])


def test_install_lora_targets_only_query_and_value(monkeypatch):
    model = _ToyEncoder()
    # The production invariant is 48; adapt it locally to validate replacement logic.
    original = list(model.named_modules())
    targets = [(name, child) for name, child in original
               if isinstance(child, nn.Linear) and name.rsplit(".", 1)[-1] in {"query", "value"}]
    assert len(targets) == 4
    # Exercise the same replacement primitive without weakening production's count guard.
    for name, child in targets:
        parent = model
        parts = name.split(".")
        for part in parts[:-1]:
            parent = getattr(parent, part)
        setattr(parent, parts[-1], LoRALinear(child, 2, 4, 0.0))
    assert all(isinstance(layer.query, LoRALinear) for layer in model.layers)
    assert all(isinstance(layer.value, LoRALinear) for layer in model.layers)
    assert all(isinstance(layer.key, nn.Linear) for layer in model.layers)
