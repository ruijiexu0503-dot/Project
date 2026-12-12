#!/usr/bin/env python3
"""Create a deterministic 16–32 QA smoke split without changing formal splits."""
from __future__ import annotations

import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path


def rows(path):
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def sha(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def dump(path, values):
    with path.open("w", encoding="utf-8") as handle:
        for value in values:
            handle.write(json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", type=Path, required=True)
    parser.add_argument("--reviews", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--train-count", type=int, default=24)
    parser.add_argument("--eval-count", type=int, default=16)
    args = parser.parse_args()
    if args.output.exists():
        parser.error(f"output already exists: {args.output}")
    train = rows(args.split / "train.jsonl")
    validation = rows(args.split / "validation.jsonl")
    test = rows(args.split / "test.jsonl")
    reviews = rows(args.reviews)
    by_query = defaultdict(list)
    for row in reviews:
        by_query[row["draft_id"]].append(row)
    candidates = [row for row in train
                  if any(review["selected_ids"] for review in by_query.get(row["draft_id"], []))]
    candidates.sort(key=lambda row: (
        -row.get("target_node_count", len(row["target_node_ids"])),
        not row.get("is_mixed_modality", False),
        -row.get("required_document_count", 1), row["draft_id"],
    ))
    chosen = candidates[:args.train_count]
    if len(chosen) < args.train_count:
        raise ValueError(f"only {len(chosen)} QAs have valid nonempty-state labels")
    chosen_ids = {row["draft_id"] for row in chosen}
    chosen_reviews = [row for row in reviews if row["draft_id"] in chosen_ids]
    args.output.mkdir(parents=True)
    dump(args.output / "train.jsonl", chosen)
    dump(args.output / "validation.jsonl", validation[:args.eval_count])
    dump(args.output / "test.jsonl", test[:args.eval_count])
    dump(args.output / "reviewed_states.jsonl", chosen_reviews)
    manifest = {
        "purpose": "one-epoch training smoke only",
        "formal_split_unchanged": True,
        "selection": "nonempty route-state supervision; then target count, mixed modality, document count, draft_id",
        "counts": {"train": len(chosen), "validation": min(args.eval_count, len(validation)),
                   "test": min(args.eval_count, len(test)), "reviews": len(chosen_reviews)},
        "train_target_node_count": {
            str(size): sum(row["target_node_count"] == size for row in chosen) for size in range(1, 6)
        },
        "train_mixed_modality": sum(row.get("is_mixed_modality", False) for row in chosen),
        "source_hashes": {
            name: sha(args.split / name) for name in ("train.jsonl", "validation.jsonl", "test.jsonl")
        },
        "reviews_sha256": sha(args.reviews),
    }
    (args.output / "smoke_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(manifest, ensure_ascii=False))


if __name__ == "__main__":
    main()
