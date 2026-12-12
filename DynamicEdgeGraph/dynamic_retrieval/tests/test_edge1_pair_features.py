import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import torch
from torch import nn

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import edge1_pair_experiment as edge
from edge1_pair_features import FEATURE_NAMES, PairFeatureIndex


CPU = torch.device("cpu")
ROWS = [
    {"node_id": "a", "document_id": "d", "page_number": 2, "modality": "TEXT"},
    {"node_id": "b", "document_id": "d", "page_number": 8, "modality": "TABLE"},
    {"node_id": "c", "document_id": "e", "page_number": 2, "modality": "VISUAL"},
    {"node_id": "u", "modality": "unseen"},
]


def test_symmetric_features_and_missing_metadata():
    index = PairFeatureIndex(ROWS)
    pairs = [("a", "b"), ("a", "c"), ("a", "u")]
    features = index.batch(pairs, CPU)
    torch.testing.assert_close(features, index.batch([(b, a) for a, b in pairs], CPU))
    assert features[0, :4].tolist() == [1, 1, 1, 0]
    assert 0 < features[0, 4] < 1
    assert features[1, :5].tolist() == [1, 0, 0, 0, 0]
    assert features[2, :5].tolist() == [0, 0, 0, 0, 0]
    assert features[2, FEATURE_NAMES.index("modality_TEXT_UNKNOWN")] == 1
    assert features[:, 5:].sum(dim=1).tolist() == [1, 1, 1]
    assert PairFeatureIndex(reversed(ROWS)).metadata_sha256 == index.metadata_sha256
    with pytest.raises(ValueError, match="Duplicate metadata"):
        PairFeatureIndex(ROWS + ROWS[:1])


class ToyTokenizer:
    pad_token_id, bos_token_id, eos_token_id = 0, None, 1

    def encode(self, text, add_special_tokens=False):
        return [ord(c) % 17 + 1 for c in text]


class ToyBackbone(nn.Module):
    def __init__(self):
        super().__init__()
        self.config = SimpleNamespace(hidden_size=4)
        self.q_proj = nn.Linear(4, 4, bias=False)
        self.v_proj = nn.Linear(4, 4, bias=False)
        with torch.no_grad():
            self.q_proj.weight.copy_(torch.eye(4))
            self.v_proj.weight.copy_(torch.eye(4))

    def forward(self, input_ids, attention_mask):
        value = (input_ids.float() * attention_mask).cumsum(1).unsqueeze(-1) / 100
        x = torch.cat((value, value * 0.1, value * 0.2, value * 0.3), dim=-1)
        return SimpleNamespace(last_hidden_state=self.q_proj(x) + self.v_proj(x))


@pytest.fixture
def backbone(monkeypatch):
    def factory(make):
        return SimpleNamespace(from_pretrained=lambda *args, **kwargs: make())
    monkeypatch.setitem(sys.modules, "transformers", SimpleNamespace(
        AutoConfig=factory(lambda: SimpleNamespace(model_type="qwen3", num_hidden_layers=1)),
        AutoModel=factory(ToyBackbone), AutoModelForSequenceClassification=factory(ToyBackbone),
        AutoTokenizer=factory(ToyTokenizer)))


@pytest.mark.parametrize("mode", ["B", "C"])
def test_feature_training_and_checkpoint(backbone, mode):
    index = PairFeatureIndex(ROWS)
    torch.manual_seed(7)
    model = edge.JointPairRanker(Path("toy"), mode, CPU, edge_features="structural", feature_index=index)
    model.eval()
    pairs, texts = [("a", "b"), ("a", "c")], {"a": "aaa", "b": "bbb", "c": "ccc"}
    queries, base = ["q", "q"], torch.tensor([0.3, -0.5])
    start = edge.adapter_state(model)
    scores = model.score(queries, pairs, base, texts, CPU)
    torch.testing.assert_close(scores, base, atol=0, rtol=0)
    torch.nn.functional.softplus(scores[1] - scores[0]).backward()
    assert model.feature_head.weight.grad.norm() > 0
    torch.optim.SGD(model.parameters(), lr=0.01).step()
    assert torch.count_nonzero(start["feature_head.weight"]) == 0
    learned = model.score(queries, pairs, base, texts, CPU)
    assert not torch.equal(learned, base)
    torch.testing.assert_close(learned, model.score(queries, [(b, a) for a, b in pairs], base, texts, CPU))
    # Isolate the structural branch to test its dependence on the question.
    with torch.no_grad():
        model.head[-1].weight.zero_()
        model.head[-1].bias.zero_()
    assert not torch.equal(model.score(queries, pairs, base, texts, CPU),
                           model.score(["different question"] * 2, pairs, base, texts, CPU))
    state = edge.adapter_state(model)
    checkpoint = {"format": "edge1_joint_pair_v1", "model_path": "toy", "mode": mode,
                  "config": {"edge_features": model.edge_feature_config()}, "state_dict": state}
    loaded = edge.load_pair_checkpoint(checkpoint, CPU, feature_index=index)
    torch.testing.assert_close(model.score(queries, pairs, base, texts, CPU),
                               loaded.score(queries, pairs, base, texts, CPU))
    with pytest.raises(RuntimeError, match="missing"):
        edge.load_adapter_state(loaded, {k: v for k, v in state.items() if k != "feature_head.bias"})


def test_legacy_epoch_checkpoint_without_feature_fields(backbone):
    model = edge.JointPairRanker(Path("toy"), "B", CPU)
    state = edge.adapter_state(model)
    assert set(state) == {"head.0.weight", "head.0.bias", "head.3.weight", "head.3.bias"}
    checkpoint = {"format": "edge1_joint_pair_v1", "mode": "B", "config": {}, "state_dict": state}
    restored = edge.load_pair_checkpoint(checkpoint, CPU)
    assert restored.edge_feature_config() == {"mode": "none"}
    for k, v in edge.adapter_state(restored).items():
        torch.testing.assert_close(v, state[k])
