#!/usr/bin/env python3
"""Verify v3 inputs and create a relation-free parsing manifest."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import tempfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import pymupdf


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATASET = PROJECT_ROOT / "datasets" / "PDF_Dataset_v3"
DEFAULT_RUN = PROJECT_ROOT / "parsing" / "runs" / "pdf_dataset_v3_dolphin_v2_20261204"
DEFAULT_MODEL = PROJECT_ROOT / "parsing" / "experiments" / "dolphin_v2_pilot" / "models" / "Dolphin-v2"
DEFAULT_VENDOR = PROJECT_ROOT / "parsing" / "experiments" / "dolphin_v2_pilot" / "vendor" / "Dolphin"
MODEL_FILES = (
    "config.json",
    "generation_config.json",
    "preprocessor_config.json",
    "tokenizer_config.json",
    "model.safetensors.index.json",
    "model-00001-of-00002.safetensors",
    "model-00002-of-00002.safetensors",
)
PARSER_CONFIG = {
    "parser": "Dolphin-v2",
    "prompt": "Parse the reading order of this document.",
    "render_max_side": 2000,
    "max_batch_size": 2,
    "post_process": False,
    "torch_dtype": "bfloat16_on_cuda",
    "page_numbering": "one_based",
    "output_schema": "pdf_dataset_v3_dolphin_page_v1",
}


def sha256(path: Path, chunk_size: int = 8 * 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


def json_digest(value: object) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def atomic_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def vendor_commit(vendor: Path) -> str:
    return subprocess.check_output(
        ["git", "-C", str(vendor), "rev-parse", "HEAD"], text=True
    ).strip()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--run-root", type=Path, default=DEFAULT_RUN)
    parser.add_argument("--model", type=Path, default=DEFAULT_MODEL)
    parser.add_argument("--vendor", type=Path, default=DEFAULT_VENDOR)
    parser.add_argument("--expected-documents", type=int, default=166)
    parser.add_argument("--expected-pages", type=int, default=5378)
    args = parser.parse_args()

    source_manifest = args.dataset / "source_manifest_downloaded.jsonl"
    required = (
        source_manifest,
        args.dataset / "source_manifest.jsonl",
        args.dataset / "corpus_inventory.csv",
        args.dataset / "corpus_quality_report.md",
    )
    missing = [str(path) for path in required if not path.is_file()]
    if missing:
        raise SystemExit(f"Missing required dataset files: {missing}")
    missing_model = [str(args.model / name) for name in MODEL_FILES if not (args.model / name).is_file()]
    if missing_model:
        raise SystemExit(f"Incomplete Dolphin-v2 model: {missing_model}")
    if not (args.vendor / "demo_page.py").is_file():
        raise SystemExit(f"Missing Dolphin vendor code: {args.vendor}")

    source_rows = []
    with source_manifest.open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, 1):
            if line.strip():
                try:
                    source_rows.append(json.loads(line))
                except json.JSONDecodeError as exc:
                    raise SystemExit(f"Invalid JSON at {source_manifest}:{line_number}: {exc}")

    ids = [row.get("document_id") for row in source_rows]
    duplicate_ids = sorted(key for key, count in Counter(ids).items() if count > 1)
    if duplicate_ids or None in ids:
        raise SystemExit(f"Invalid or duplicate document IDs: {duplicate_ids}")
    unsafe_ids = sorted(document_id for document_id in ids if not re.fullmatch(r"[A-Za-z0-9._-]+", document_id))
    if unsafe_ids:
        raise SystemExit(f"Unsafe document IDs: {unsafe_ids}")
    if len(source_rows) != args.expected_documents:
        raise SystemExit(f"Expected {args.expected_documents} manifest rows, found {len(source_rows)}")

    sanitized = []
    failures = []
    actual_paths = set()
    for array_index, row in enumerate(source_rows):
        relative = Path(row["relative_path"])
        if relative.is_absolute() or ".." in relative.parts or relative.parts[0] != "pdfs":
            failures.append({"document_id": row["document_id"], "error": "unsafe_relative_path", "path": str(relative)})
            continue
        pdf_path = args.dataset / relative
        if not pdf_path.is_file():
            failures.append({"document_id": row["document_id"], "error": "missing_pdf", "path": str(relative)})
            continue
        actual_paths.add(pdf_path.resolve())
        actual_sha = sha256(pdf_path)
        expected_sha = str(row.get("sha256", "")).lower()
        try:
            with pymupdf.open(pdf_path) as document:
                actual_pages = len(document)
        except Exception as exc:
            failures.append({"document_id": row["document_id"], "error": "pdf_open_failed", "detail": repr(exc)})
            continue
        expected_pages = int(row["page_count"])
        if actual_sha != expected_sha or actual_pages != expected_pages:
            failures.append(
                {
                    "document_id": row["document_id"],
                    "error": "integrity_mismatch",
                    "expected_sha256": expected_sha,
                    "actual_sha256": actual_sha,
                    "expected_pages": expected_pages,
                    "actual_pages": actual_pages,
                }
            )
            continue
        # Intentionally exclude topics, selection notes, URLs, and recorded
        # document relationships from the parsing manifest.
        sanitized.append(
            {
                "array_index": array_index,
                "document_id": row["document_id"],
                "relative_path": relative.as_posix(),
                "sha256": actual_sha,
                "page_count": actual_pages,
                "byte_size": pdf_path.stat().st_size,
            }
        )

    disk_pdfs = {path.resolve() for path in (args.dataset / "pdfs").rglob("*.pdf")}
    extras = sorted(str(path.relative_to(args.dataset)) for path in disk_pdfs - actual_paths)
    if extras:
        failures.append({"error": "unmanifested_pdfs", "count": len(extras), "paths": extras})
    if sum(row["page_count"] for row in sanitized) != args.expected_pages:
        failures.append(
            {
                "error": "page_total_mismatch",
                "expected": args.expected_pages,
                "actual": sum(row["page_count"] for row in sanitized),
            }
        )

    model_hashes = {name: sha256(args.model / name) for name in MODEL_FILES}
    model_fingerprint = json_digest(model_hashes)
    parser_config_sha256 = json_digest(PARSER_CONFIG)
    manifest_path = args.run_root / "parsing_manifest.jsonl"
    args.run_root.mkdir(parents=True, exist_ok=True)
    with manifest_path.open("w", encoding="utf-8") as handle:
        for row in sanitized:
            handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")

    report = {
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "dataset_root": str(args.dataset.resolve()),
        "source_manifest": str(source_manifest.resolve()),
        "source_manifest_sha256": sha256(source_manifest),
        "document_count": len(sanitized),
        "page_count": sum(row["page_count"] for row in sanitized),
        "byte_size": sum(row["byte_size"] for row in sanitized),
        "failures": failures,
        "status": "pass" if not failures else "fail",
    }
    atomic_json(args.run_root / "input_integrity.json", report)
    metadata = {
        "run_id": args.run_root.name,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "fresh_run": True,
        "historical_results_reused": False,
        "dataset_root": str(args.dataset.resolve()),
        "parsing_manifest": str(manifest_path.resolve()),
        "parsing_manifest_sha256": sha256(manifest_path),
        "model_path": str(args.model.resolve()),
        "model_fingerprint_sha256": model_fingerprint,
        "model_file_sha256": model_hashes,
        "vendor_path": str(args.vendor.resolve()),
        "vendor_commit": vendor_commit(args.vendor),
        "parser_config": PARSER_CONFIG,
        "parser_config_sha256": parser_config_sha256,
        "forbidden_metadata_excluded": [
            "primary_topic",
            "secondary_topics",
            "selection_reason",
            "complementary_document_ids",
        ],
    }
    atomic_json(args.run_root / "run_metadata.json", metadata)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
