"""Cache frozen question-conditioned Qwen endpoint vectors for the Edge-1 heads."""
from __future__ import annotations

import argparse
import errno
import json
import tempfile
from pathlib import Path

import torch

import edge1_pair_experiment as edge


MODEL_PATH = edge.ROOT / "EvidenceNet/models/Qwen3-Embedding-4B"
TRAIN_CANDIDATES = edge.SPLIT / "edge1_lora_20261209_v1/prepared/train_candidates.jsonl"
INPUT_FILES = (TRAIN_CANDIDATES, edge.SPLIT / "validation.jsonl", edge.VALIDATION_BGE,
               edge.STAGE1 / "inputs/retrieval_views.jsonl")
FORMAT = "edge1_endpoint_cache_v1"
COUNTS = {"train": 369, "validation": 254}
POOL_SIZE = 24
QUESTION_PREFIX = "Question: "
NODE_PREFIX = "\nNode: "
QUESTION_LIMIT = 96
NODE_LIMIT = 192
TEMPLATE = {"question_prefix": QUESTION_PREFIX, "node_prefix": NODE_PREFIX,
            "question_max_tokens": QUESTION_LIMIT, "node_max_tokens": NODE_LIMIT,
            "tokenization": "prefix and content tokenized separately, no automatic special tokens",
            "suffix": "tokenizer.eos_token_id", "padding": "right", "pooling": "last_nonpad",
            "normalization": "none"}


def select_cohort(packets, split):
    rows = {}
    for packet in packets:
        ids = edge.pool_ids(packet, POOL_SIZE)
        if len(set(ids)) != POOL_SIZE:
            raise ValueError(f"Expected {POOL_SIZE} distinct endpoints for {packet['draft_id']}")
        if split == "train" and not set(packet["gold_ids"]).issubset(ids):
            continue
        draft = packet["draft_id"]
        if draft in rows:
            raise ValueError(f"Duplicate draft ID in {split}: {draft}")
        rows[draft] = (packet["question"], ids)
    return rows


def prepare_cohorts():
    cohorts = {"train": select_cohort(edge.read_jsonl(TRAIN_CANDIDATES), "train"),
               "validation": select_cohort(edge.validation_packets(), "validation")}
    sizes = {split: len(rows) for split, rows in cohorts.items()}
    if sizes != COUNTS or cohorts["train"].keys() & cohorts["validation"].keys():
        raise ValueError(f"Unexpected or overlapping train/validation cohorts: {sizes}")
    return cohorts


@torch.inference_mode()
def encode_split(cohort, texts, tokenizer, model, device, batch_size):
    if batch_size <= 0:
        raise ValueError("batch_size must be positive")
    eos = tokenizer.eos_token_id
    if eos is None:
        raise ValueError("An explicit EOS token is required")
    pad = eos if tokenizer.pad_token_id is None else tokenizer.pad_token_id
    question_mark = tokenizer.encode(QUESTION_PREFIX, add_special_tokens=False)
    node_mark = tokenizer.encode(NODE_PREFIX, add_special_tokens=False)
    cache = {}
    for index, (draft, (question, ids)) in enumerate(cohort.items(), 1):
        question_ids = tokenizer.encode(question, add_special_tokens=False, truncation=True,
                                        max_length=QUESTION_LIMIT)
        prefix = question_mark + question_ids + node_mark
        vectors = []
        for start in range(0, len(ids), batch_size):
            nodes = ids[start:start + batch_size]
            body_ids = tokenizer([texts[node] for node in nodes], add_special_tokens=False,
                                 truncation=True, max_length=NODE_LIMIT)["input_ids"]
            tokens = [prefix + body + [eos] for body in body_ids]
            lengths = torch.tensor([len(row) for row in tokens], device=device)
            width = max(map(len, tokens))
            inputs = torch.tensor([row + [pad] * (width - len(row)) for row in tokens], device=device)
            mask = torch.arange(width, device=device)[None, :] < lengths[:, None]
            hidden = model(input_ids=inputs, attention_mask=mask.long(), use_cache=False).last_hidden_state
            last = hidden[torch.arange(len(nodes), device=device), lengths - 1]
            vectors.append(last.to(device="cpu", dtype=torch.bfloat16))
        hidden = torch.cat(vectors)
        if hidden.shape != (len(ids), model.config.hidden_size) or not torch.isfinite(hidden).all():
            raise ValueError(f"Unexpected endpoint vectors for {draft}: {tuple(hidden.shape)}")
        cache[draft] = {"ids": ids, "hidden": hidden}
        if index % 50 == 0:
            print(f"Encoded {index}/{len(cohort)} questions", flush=True)
    return cache


def verify_existing(output, provenance):
    manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
    if any(manifest.get(key) != value for key, value in provenance.items()):
        raise ValueError(f"Cache inputs or encoder settings differ at {output}")
    for split in COUNTS:
        name = f"{split}.pt"
        if edge.sha256(output / name) != manifest["outputs_sha256"][name]:
            raise ValueError(f"Cache digest mismatch at {output / name}")


def build(output, batch_size):
    from transformers import AutoConfig, AutoModel, AutoTokenizer, __version__ as transformers_version

    if batch_size <= 0:
        raise ValueError("batch_size must be positive")
    if not torch.cuda.is_available() or not torch.cuda.is_bf16_supported():
        raise RuntimeError("The frozen Qwen encoder requires a CUDA device with BF16 support")
    config = AutoConfig.from_pretrained(MODEL_PATH, local_files_only=True)
    tokenizer = AutoTokenizer.from_pretrained(MODEL_PATH, local_files_only=True)
    model_files = [path for path in MODEL_PATH.iterdir() if path.is_file()
                   and path.suffix in {".json", ".txt", ".safetensors"}]
    provenance = {
        "format": FORMAT, "model_path": str(MODEL_PATH), "hidden_size": config.hidden_size,
        "dtype": "bfloat16", "pool_size": POOL_SIZE, "counts": COUNTS, "template": TEMPLATE,
        "eos_token_id": tokenizer.eos_token_id, "torch_version": str(torch.__version__),
        "transformers_version": transformers_version,
        "input_sha256": {p.name: edge.sha256(p) for p in INPUT_FILES},
        "model_sha256": {p.name: edge.sha256(p) for p in sorted(model_files)},
    }
    if output.exists():
        verify_existing(output, provenance)
        print(f"Reused verified cache at {output}")
        return
    cohorts = prepare_cohorts()
    texts = edge.load_texts()
    model = AutoModel.from_pretrained(MODEL_PATH, config=config, local_files_only=True,
                                     dtype=torch.bfloat16).requires_grad_(False).eval().to("cuda")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f".{output.name}-", dir=output.parent) as tmp:
        stage = Path(tmp) / "cache"
        stage.mkdir()
        hashes = {}
        for split, cohort in cohorts.items():
            print(f"Encoding {split} ({len(cohort)} questions)", flush=True)
            cache = encode_split(cohort, texts, tokenizer, model, "cuda", batch_size)
            path = stage / f"{split}.pt"
            torch.save(cache, path)
            hashes[path.name] = edge.sha256(path)
            del cache
        manifest = {**provenance, "outputs_sha256": hashes, "batch_size": batch_size}
        edge.write_json_atomic(stage / "manifest.json", manifest)
        try:
            stage.rename(output)
        except OSError as exc:
            if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                raise
            verify_existing(output, provenance)
    print(f"Endpoint cache ready at {output}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--batch-size", type=int, default=24)
    args = parser.parse_args()
    build(args.output, args.batch_size)
