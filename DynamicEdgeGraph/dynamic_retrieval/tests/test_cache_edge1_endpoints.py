import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import torch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import cache_edge1_endpoints as endpoints


class Tokenizer:
    pad_token_id = 1
    eos_token_id = 1

    def encode(self, text, add_special_tokens, truncation=False, max_length=None):
        assert not add_special_tokens
        return [ord(c) for c in text[:max_length]]

    def __call__(self, texts, **kwargs):
        return {"input_ids": [self.encode(t, **kwargs) for t in texts]}


class Encoder:
    config = SimpleNamespace(hidden_size=2)

    def __init__(self):
        self.unpadded = []

    def __call__(self, input_ids, attention_mask, use_cache):
        assert not use_cache and not torch.is_grad_enabled()
        self.unpadded.extend(row[mask.bool()].tolist() for row, mask in zip(input_ids, attention_mask))
        # A distinct position and preceding token reveal selection of a padded token.
        positions = torch.arange(input_ids.shape[1]).expand_as(input_ids)
        hidden = torch.stack((positions, input_ids.roll(1, dims=1)), dim=-1).float()
        return SimpleNamespace(last_hidden_state=hidden)


def test_encodes_question_and_node_with_budgets_and_pools_last_real_eos():
    model = Encoder()
    ids = ["b", "c", "a"]
    cache = endpoints.encode_split({"draft": ("q" * 150, ids)}, {"b": "abc", "a": "", "c": "z" * 200},
                                   Tokenizer(), model, "cpu", batch_size=2)
    prefix = "Question: " + "q" * 96 + "\nNode: "
    expected = [[ord(c) for c in prefix + body] + [1] for body in ["abc", "z" * 192, ""]]
    assert model.unpadded == expected
    assert cache["draft"]["ids"] == ids
    expected_vectors = torch.tensor([[len(row) - 1, row[-2]] for row in expected], dtype=torch.bfloat16)
    hidden = cache["draft"]["hidden"]
    assert hidden.device.type == "cpu" and hidden.dtype == torch.bfloat16
    torch.testing.assert_close(hidden, expected_vectors)


def test_train_uses_covered_gold_only_and_validation_retains_all_queries():
    ids = [str(n).zfill(2) for n in range(25)]
    candidates = {"draft_id": "covered", "question": "q", "rrf_pool": list(reversed(ids)),
                  "base_logits": [0] * len(ids), "gold_ids": ["00", "01"]}
    uncovered = dict(candidates, draft_id="uncovered", gold_ids=["00", "24"])
    packets = [candidates, uncovered]
    assert endpoints.select_cohort(packets, "train") == {"covered": ("q", ids[:24])}
    assert endpoints.select_cohort(packets, "validation") == {
        "covered": ("q", ids[:24]), "uncovered": ("q", ids[:24])}


def test_verify_cache_detects_changed_sources_and_corrupted_outputs(tmp_path):
    provenance = {"format": endpoints.FORMAT, "input_sha256": {"validation.jsonl": "a"}}
    hashes = {}
    for split in endpoints.COUNTS:
        path = tmp_path / f"{split}.pt"
        torch.save({}, path)
        hashes[path.name] = endpoints.edge.sha256(path)
    (tmp_path / "manifest.json").write_text(json.dumps({**provenance, "outputs_sha256": hashes}))
    endpoints.verify_existing(tmp_path, provenance)
    with pytest.raises(ValueError, match="inputs"):
        endpoints.verify_existing(tmp_path, {**provenance, "input_sha256": {}})
    (tmp_path / "validation.pt").write_bytes(b"partial")
    with pytest.raises(ValueError, match="digest"):
        endpoints.verify_existing(tmp_path, provenance)
