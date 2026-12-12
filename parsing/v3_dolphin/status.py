#!/usr/bin/env python3
"""Summarize v3 parsing state and emit retry array indices."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RUN = PROJECT_ROOT / "parsing" / "runs" / "pdf_dataset_v3_dolphin_v2_20261204"


def compact_ranges(values: list[int]) -> str:
    if not values:
        return ""
    ranges = []
    start = previous = values[0]
    for value in values[1:]:
        if value == previous + 1:
            previous = value
            continue
        ranges.append(str(start) if start == previous else f"{start}-{previous}")
        start = previous = value
    ranges.append(str(start) if start == previous else f"{start}-{previous}")
    return ",".join(ranges)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-root", type=Path, default=DEFAULT_RUN)
    parser.add_argument("--retry-array", action="store_true")
    parser.add_argument("--details", action="store_true")
    args = parser.parse_args()
    manifest = args.run_root / "parsing_manifest.jsonl"
    rows = [json.loads(line) for line in manifest.read_text(encoding="utf-8").splitlines() if line.strip()]
    counts: Counter[str] = Counter()
    details = []
    retry = []
    completed_pages = 0
    for row in rows:
        status = "pending"
        summary_path = args.run_root / "documents" / row["document_id"] / "summary.json"
        job_path = args.run_root / "documents" / row["document_id"] / "job_status.json"
        summary = None
        if summary_path.is_file():
            try:
                summary = json.loads(summary_path.read_text(encoding="utf-8"))
            except Exception:
                status = "failed"
            else:
                completed_pages += int(summary.get("completed_pages", 0))
                if summary.get("status") == "complete" and summary.get("completed_pages") == row["page_count"]:
                    status = "complete"
                elif summary.get("status") == "failed":
                    status = "failed"
        if status == "pending" and job_path.is_file():
            try:
                job = json.loads(job_path.read_text(encoding="utf-8"))
                if job.get("status") == "running":
                    status = "running"
                elif job.get("status") == "failed":
                    status = "failed"
            except Exception:
                status = "failed"
        counts[status] += 1
        if status in {"failed", "pending"}:
            retry.append(int(row["array_index"]))
        details.append({"array_index": row["array_index"], "document_id": row["document_id"], "status": status})
    if args.retry_array:
        print(compact_ranges(sorted(retry)))
        return
    output = {
        "run_root": str(args.run_root),
        "documents": {
            "complete": counts["complete"],
            "running": counts["running"],
            "failed": counts["failed"],
            "pending": counts["pending"],
            "total": len(rows),
        },
        "pages": {"complete": completed_pages, "expected": sum(row["page_count"] for row in rows)},
        "retry_array": compact_ranges(sorted(retry)),
    }
    if args.details:
        output["details"] = details
    print(json.dumps(output, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
