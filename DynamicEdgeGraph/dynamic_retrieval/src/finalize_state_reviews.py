#!/usr/bin/env python3
"""Validate raw VLM reviews and emit train-compatible labels plus an audit report."""
from __future__ import annotations

import argparse
from collections import Counter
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
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        for value in values:
            handle.write(json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n")
    temporary.replace(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidates", action="append", type=Path, required=True)
    parser.add_argument("--raw", action="append", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    expected = {}
    for path in args.candidates:
        for row in rows(path):
            key = (row["draft_id"], tuple(row["selected_ids"]), row["candidate_id"])
            if key in expected:
                raise ValueError(f"duplicate candidate key: {key}")
            expected[key] = row
    observed = {}
    duplicate_rows = 0
    for path in args.raw:
        for row in rows(path):
            key = (row.get("draft_id"), tuple(row.get("selected_ids", [])), row.get("candidate_id"))
            if key not in expected:
                raise ValueError(f"review does not match an input candidate: {key}")
            if key in observed:
                duplicate_rows += 1
                if observed[key].get("gain") != row.get("gain"):
                    raise ValueError(f"conflicting duplicate reviews: {key}")
            observed[key] = row
    valid, unknown = [], []
    gains = Counter()
    by_state = Counter()
    by_modality = Counter()
    parse_errors = Counter()
    models = Counter()
    model_hashes = Counter()
    image_counts = Counter()
    for key in expected:
        row = observed.get(key)
        if row is None:
            continue
        gain = row.get("gain")
        state_name = "nonempty" if row["selected_ids"] else "empty"
        by_state[state_name] += 1
        modality = expected[key].get("candidate_modality", "unspecified")
        by_modality[modality] += 1
        models[row.get("model", "unspecified")] += 1
        model_hashes[row.get("model_config_sha256", "unspecified")] += 1
        image_counts[str(row.get("images_used", 0))] += 1
        if type(gain) is int and gain in (0, 1, 2) and row.get("rationale", "").strip():
            valid.append({
                "draft_id": row["draft_id"], "selected_ids": row["selected_ids"],
                "candidate_id": row["candidate_id"], "gain": gain,
                "rationale": row["rationale"],
                "candidate_supporting_quote": row.get("candidate_supporting_quote", ""),
                "new_information": row.get("new_information", ""),
                "remaining_gap": row.get("remaining_gap", ""),
                "confidence": row.get("confidence"), "model": row.get("model"),
                "model_config_sha256": row.get("model_config_sha256"),
                "candidate_origin": row.get("candidate_origin"),
                "images_used": row.get("images_used", 0), "reviewed_at": row.get("reviewed_at"),
            })
            gains[str(gain)] += 1
        else:
            unknown.append(row)
            gains["Unknown"] += 1
            parse_errors[row.get("parse_error") or "model_chose_unknown"] += 1
    dump(args.output / "reviewed_states.jsonl", valid)
    dump(args.output / "unknown_reviews.jsonl", unknown)
    report = {
        "expected_candidates": len(expected), "observed_unique": len(observed),
        "missing": len(expected) - len(observed), "duplicate_raw_rows": duplicate_rows,
        "valid_training_labels": len(valid), "unknown_excluded_from_training": len(unknown),
        "gain_distribution": dict(gains), "reviewed_state_distribution": dict(by_state),
        "candidate_modality_distribution": dict(by_modality),
        "model_distribution": dict(models), "model_config_sha256_distribution": dict(model_hashes),
        "images_used_per_review": dict(sorted(image_counts.items(), key=lambda item: int(item[0]))),
        "reviews_with_images": sum(int(count) for images, count in image_counts.items() if int(images) > 0),
        "parse_error_distribution": dict(parse_errors),
        "raw_input_sha256": {str(path): sha(path) for path in args.raw},
        "candidate_input_sha256": {str(path): sha(path) for path in args.candidates},
        "policy": "Unknown and invalid model output remain in unknown_reviews.jsonl and are excluded from reviewed_states.jsonl",
    }
    (args.output / "review_audit.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
