#!/usr/bin/env python3
"""Validate Dolphin-v2 page artifacts and report measured throughput."""

from __future__ import annotations

import argparse
import json
import statistics
from collections import Counter
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RUN = PROJECT_ROOT / "parsing" / "runs" / "pdf_dataset_v3_dolphin_v2_20261204"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-root", type=Path, default=DEFAULT_RUN)
    parser.add_argument("--allow-partial", action="store_true")
    args = parser.parse_args()
    metadata = json.loads((args.run_root / "run_metadata.json").read_text(encoding="utf-8"))
    manifest_path = args.run_root / "parsing_manifest.jsonl"
    rows = [json.loads(line) for line in manifest_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    problems = []
    durations = []
    gpu_names: Counter[str] = Counter()
    peak_allocated = 0
    peak_reserved = 0
    element_labels: Counter[str] = Counter()
    total_elements = 0
    distorted_pages = 0
    complete_documents = 0
    complete_pages = 0
    for row in rows:
        document_dir = args.run_root / "documents" / row["document_id"]
        summary_path = document_dir / "summary.json"
        if not summary_path.is_file():
            if not args.allow_partial:
                problems.append({"document_id": row["document_id"], "error": "missing_summary"})
            continue
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        if summary.get("source_sha256") != row["sha256"]:
            problems.append({"document_id": row["document_id"], "error": "source_sha_mismatch"})
        if summary.get("model_fingerprint_sha256") != metadata["model_fingerprint_sha256"]:
            problems.append({"document_id": row["document_id"], "error": "model_mismatch"})
        if summary.get("parser_config_sha256") != metadata["parser_config_sha256"]:
            problems.append({"document_id": row["document_id"], "error": "config_mismatch"})
        if summary.get("status") == "complete" and summary.get("completed_pages") == row["page_count"]:
            complete_documents += 1
        elif not args.allow_partial and summary.get("status") != "complete":
            problems.append({"document_id": row["document_id"], "error": "document_incomplete"})
        for page_number in range(1, int(row["page_count"]) + 1):
            page_id = f"page_{page_number:04d}"
            page_dir = document_dir / "pages" / page_id
            status_path = page_dir / "page_status.json"
            if not status_path.is_file():
                if not args.allow_partial:
                    problems.append({"document_id": row["document_id"], "page": page_number, "error": "missing_page"})
                continue
            status = json.loads(status_path.read_text(encoding="utf-8"))
            if status.get("status") != "complete":
                problems.append({"document_id": row["document_id"], "page": page_number, "error": "page_failed"})
                continue
            expected = (
                page_dir / "source.png",
                page_dir / "layout_raw.txt",
                page_dir / "output_json" / f"{page_id}.json",
                page_dir / "markdown" / f"{page_id}.md",
                page_dir / "layout_visualization" / f"{page_id}_layout.png",
            )
            missing = [str(path.relative_to(args.run_root)) for path in expected if not path.is_file()]
            if missing:
                problems.append({"document_id": row["document_id"], "page": page_number, "error": "missing_outputs", "paths": missing})
                continue
            try:
                elements = json.loads(expected[2].read_text(encoding="utf-8"))
            except Exception as exc:
                problems.append({"document_id": row["document_id"], "page": page_number, "error": "invalid_output_json", "detail": repr(exc)})
                continue
            if not isinstance(elements, list):
                problems.append({"document_id": row["document_id"], "page": page_number, "error": "elements_not_list"})
                continue
            if not elements:
                problems.append({"document_id": row["document_id"], "page": page_number, "error": "empty_elements"})
                continue
            markdown_text = expected[3].read_text(encoding="utf-8").strip()
            if not markdown_text:
                problems.append({"document_id": row["document_id"], "page": page_number, "error": "empty_markdown"})
                continue
            complete_pages += 1
            total_elements += len(elements)
            labels = Counter(str(item.get("label", "UNKNOWN")) for item in elements)
            element_labels.update(labels)
            if labels.get("distorted_page", 0):
                distorted_pages += 1
            durations.append(float(status["elapsed_seconds"]))
            if status.get("gpu_name"):
                gpu_names[str(status["gpu_name"])] += 1
            peak_allocated = max(peak_allocated, int(status.get("cuda_peak_allocated_bytes", 0)))
            peak_reserved = max(peak_reserved, int(status.get("cuda_peak_reserved_bytes", 0)))

    expected_pages = sum(int(row["page_count"]) for row in rows)
    if complete_pages >= 3 and distorted_pages / complete_pages > 0.67:
        problems.append(
            {
                "error": "excessive_distorted_page_fallback",
                "distorted_pages": distorted_pages,
                "complete_pages": complete_pages,
            }
        )
    mean_seconds = statistics.mean(durations) if durations else None
    report = {
        "status": "pass" if not problems else "fail",
        "run_root": str(args.run_root.resolve()),
        "documents_complete": complete_documents,
        "documents_expected": len(rows),
        "pages_complete": complete_pages,
        "pages_expected": expected_pages,
        "element_count": total_elements,
        "label_distribution": dict(element_labels),
        "distorted_page_count": distorted_pages,
        "gpu_page_counts": dict(gpu_names),
        "cuda_peak_allocated_gib": round(peak_allocated / 2**30, 3),
        "cuda_peak_reserved_gib": round(peak_reserved / 2**30, 3),
        "throughput": {
            "mean_seconds_per_page": round(mean_seconds, 3) if mean_seconds is not None else None,
            "median_seconds_per_page": round(statistics.median(durations), 3) if durations else None,
            "pages_per_gpu_hour": round(3600 / mean_seconds, 2) if mean_seconds else None,
            "estimated_total_gpu_hours": round(expected_pages * mean_seconds / 3600, 2) if mean_seconds else None,
            "estimated_wall_hours_at_8_gpus": round(expected_pages * mean_seconds / 3600 / 8, 2) if mean_seconds else None,
        },
        "problem_count": len(problems),
        "problems": problems,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if problems:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
