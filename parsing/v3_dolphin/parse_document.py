#!/usr/bin/env python3
"""Parse one v3 document with page-level, run-scoped checkpoints."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import socket
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import pymupdf
import torch
import transformers
from PIL import Image


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RUN = PROJECT_ROOT / "parsing" / "runs" / "pdf_dataset_v3_dolphin_v2_20261204"


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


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


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def load_manifest_row(path: Path, array_index: int) -> dict:
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                row = json.loads(line)
                if int(row["array_index"]) == array_index:
                    return row
    raise SystemExit(f"No manifest row for array index {array_index}")


def render_page(page: pymupdf.Page, max_side: int) -> tuple[Image.Image, float]:
    scale = max_side / max(page.rect.width, page.rect.height)
    pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
    return Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples), scale


def checkpoint_valid(page_dir: Path, source: dict, metadata: dict) -> bool:
    status_path = page_dir / "page_status.json"
    output_path = page_dir / "output_json" / f"{page_dir.name}.json"
    markdown_path = page_dir / "markdown" / f"{page_dir.name}.md"
    source_image = page_dir / "source.png"
    if not all(path.is_file() for path in (status_path, output_path, markdown_path, source_image)):
        return False
    try:
        status = load_json(status_path)
    except Exception:
        return False
    return (
        status.get("status") == "complete"
        and status.get("source_sha256") == source["sha256"]
        and status.get("model_fingerprint_sha256") == metadata["model_fingerprint_sha256"]
        and status.get("parser_config_sha256") == metadata["parser_config_sha256"]
    )


def publish_document(document_dir: Path, source: dict, metadata: dict) -> dict:
    pages = []
    markdown = []
    elapsed = 0.0
    labels: Counter[str] = Counter()
    failed_pages = []
    peak_allocated = 0
    peak_reserved = 0
    for page_number in range(1, int(source["page_count"]) + 1):
        page_id = f"page_{page_number:04d}"
        page_dir = document_dir / "pages" / page_id
        if not checkpoint_valid(page_dir, source, metadata):
            failed_pages.append(page_number)
            continue
        page_status = load_json(page_dir / "page_status.json")
        elements = load_json(page_dir / "output_json" / f"{page_id}.json")
        elapsed += float(page_status["elapsed_seconds"])
        labels.update(page_status["label_distribution"])
        peak_allocated = max(peak_allocated, int(page_status.get("cuda_peak_allocated_bytes", 0)))
        peak_reserved = max(peak_reserved, int(page_status.get("cuda_peak_reserved_bytes", 0)))
        pages.append(
            {
                "document_id": source["document_id"],
                "page": page_number,
                "page_id": page_id,
                "source_image": f"pages/{page_id}/source.png",
                "layout_raw": f"pages/{page_id}/layout_raw.txt",
                "layout_visualization": f"pages/{page_id}/layout_visualization/{page_id}_layout.png",
                "markdown": f"pages/{page_id}/markdown/{page_id}.md",
                "elements": elements,
                "render": page_status["render"],
            }
        )
        page_markdown = (page_dir / "markdown" / f"{page_id}.md").read_text(encoding="utf-8")
        page_markdown = page_markdown.replace(
            "figures/", f"pages/{page_id}/markdown/figures/"
        )
        markdown.append(f"\n\n<!-- page: {page_number} -->\n\n{page_markdown}")

    pages_path = document_dir / "pages.jsonl"
    with pages_path.open("w", encoding="utf-8") as handle:
        for row in pages:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    (document_dir / "document.md").write_text("".join(markdown), encoding="utf-8")
    summary = {
        "document_id": source["document_id"],
        "source_relative_path": source["relative_path"],
        "source_sha256": source["sha256"],
        "expected_pages": source["page_count"],
        "completed_pages": len(pages),
        "failed_or_pending_pages": failed_pages,
        "status": "complete" if not failed_pages else "failed",
        "element_count": sum(len(row["elements"]) for row in pages),
        "label_distribution": dict(labels),
        "inference_seconds": round(elapsed, 3),
        "cuda_peak_allocated_bytes": peak_allocated,
        "cuda_peak_reserved_bytes": peak_reserved,
        "model_fingerprint_sha256": metadata["model_fingerprint_sha256"],
        "parser_config_sha256": metadata["parser_config_sha256"],
        "updated_at": now(),
    }
    atomic_json(document_dir / "summary.json", summary)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-root", type=Path, default=DEFAULT_RUN)
    parser.add_argument("--array-index", type=int, default=os.environ.get("SLURM_ARRAY_TASK_ID"))
    parser.add_argument("--max-pages", type=int)
    parser.add_argument("--force", action="store_true", help="Ignore this run's valid checkpoints")
    args = parser.parse_args()
    if args.array_index is None:
        raise SystemExit("Pass --array-index or set SLURM_ARRAY_TASK_ID")

    metadata = load_json(args.run_root / "run_metadata.json")
    manifest_path = Path(metadata["parsing_manifest"])
    source = load_manifest_row(manifest_path, args.array_index)
    dataset_root = Path(metadata["dataset_root"])
    pdf_path = dataset_root / source["relative_path"]
    model_path = Path(metadata["model_path"])
    vendor_path = Path(metadata["vendor_path"])
    config = metadata["parser_config"]
    document_dir = args.run_root / "documents" / source["document_id"]
    document_dir.mkdir(parents=True, exist_ok=True)

    job_record = {
        "document_id": source["document_id"],
        "array_index": args.array_index,
        "status": "running",
        "started_at": now(),
        "hostname": socket.gethostname(),
        "pid": os.getpid(),
        "slurm_job_id": os.environ.get("SLURM_JOB_ID"),
        "slurm_job_account": os.environ.get("SLURM_JOB_ACCOUNT"),
        "slurm_job_partition": os.environ.get("SLURM_JOB_PARTITION"),
        "slurm_job_gpus": os.environ.get("SLURM_JOB_GPUS"),
        "slurm_array_job_id": os.environ.get("SLURM_ARRAY_JOB_ID"),
        "slurm_array_task_id": os.environ.get("SLURM_ARRAY_TASK_ID"),
        "cuda_visible_devices": os.environ.get("CUDA_VISIBLE_DEVICES"),
    }
    atomic_json(document_dir / "job_status.json", job_record)

    sys.path.insert(0, str(vendor_path))
    from demo_page import DOLPHIN, process_elements  # noqa: E402
    from utils.utils import save_outputs, setup_output_dirs  # noqa: E402

    model = DOLPHIN(str(model_path))
    gpu_name = torch.cuda.get_device_name(0) if torch.cuda.is_available() else None
    job_record["gpu_name"] = gpu_name
    job_record["runtime"] = {
        "python": sys.version,
        "torch": torch.__version__,
        "transformers": transformers.__version__,
        "pymupdf": pymupdf.version,
    }
    job_record["model_loaded_at"] = now()
    atomic_json(document_dir / "job_status.json", job_record)

    failures = []
    with pymupdf.open(pdf_path) as pdf:
        if len(pdf) != int(source["page_count"]):
            raise RuntimeError(f"Page count changed: expected {source['page_count']}, found {len(pdf)}")
        page_numbers = list(range(1, len(pdf) + 1))
        if args.max_pages is not None:
            page_numbers = page_numbers[: args.max_pages]
        for page_number in page_numbers:
            page_id = f"page_{page_number:04d}"
            page_dir = document_dir / "pages" / page_id
            if not args.force and checkpoint_valid(page_dir, source, metadata):
                print(f"[skip] {source['document_id']} {page_id}", flush=True)
                continue
            if page_dir.exists():
                # This removes only an incomplete/mismatched page inside the
                # current run. Historical runs are outside args.run_root.
                shutil.rmtree(page_dir)
            setup_output_dirs(str(page_dir))
            started = time.monotonic()
            atomic_json(
                page_dir / "page_status.json",
                {
                    "document_id": source["document_id"],
                    "page": page_number,
                    "status": "running",
                    "started_at": now(),
                    "source_sha256": source["sha256"],
                    "model_fingerprint_sha256": metadata["model_fingerprint_sha256"],
                    "parser_config_sha256": metadata["parser_config_sha256"],
                },
            )
            try:
                if torch.cuda.is_available():
                    torch.cuda.reset_peak_memory_stats()
                page = pdf[page_number - 1]
                image, scale = render_page(page, int(config["render_max_side"]))
                image.save(page_dir / "source.png")
                layout_raw = model.chat(config["prompt"], image)
                (page_dir / "layout_raw.txt").write_text(layout_raw, encoding="utf-8")
                elements = process_elements(
                    layout_raw,
                    image,
                    model,
                    int(config["max_batch_size"]),
                    str(page_dir),
                    page_id,
                )
                save_outputs(elements, image, page_id, str(page_dir), post_process=False)
                labels = Counter(str(item.get("label", "UNKNOWN")) for item in elements)
                status = {
                    "document_id": source["document_id"],
                    "page": page_number,
                    "status": "complete",
                    "completed_at": now(),
                    "elapsed_seconds": round(time.monotonic() - started, 3),
                    "element_count": len(elements),
                    "label_distribution": dict(labels),
                    "source_sha256": source["sha256"],
                    "model_fingerprint_sha256": metadata["model_fingerprint_sha256"],
                    "parser_config_sha256": metadata["parser_config_sha256"],
                    "gpu_name": gpu_name,
                    "cuda_peak_allocated_bytes": torch.cuda.max_memory_allocated() if torch.cuda.is_available() else 0,
                    "cuda_peak_reserved_bytes": torch.cuda.max_memory_reserved() if torch.cuda.is_available() else 0,
                    "render": {
                        "pdf_width_points": page.rect.width,
                        "pdf_height_points": page.rect.height,
                        "scale": scale,
                        "image_width": image.width,
                        "image_height": image.height,
                        "colorspace": "RGB",
                    },
                }
                atomic_json(page_dir / "page_status.json", status)
                print(
                    f"[done] {source['document_id']} {page_id}: {len(elements)} elements, "
                    f"{status['elapsed_seconds']:.1f}s",
                    flush=True,
                )
            except Exception as exc:
                failure = {
                    "document_id": source["document_id"],
                    "page": page_number,
                    "status": "failed",
                    "failed_at": now(),
                    "elapsed_seconds": round(time.monotonic() - started, 3),
                    "error": repr(exc),
                    "source_sha256": source["sha256"],
                    "model_fingerprint_sha256": metadata["model_fingerprint_sha256"],
                    "parser_config_sha256": metadata["parser_config_sha256"],
                }
                atomic_json(page_dir / "page_status.json", failure)
                failures.append(failure)
                print(f"[failed] {source['document_id']} {page_id}: {exc!r}", flush=True)
            finally:
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()

    summary = publish_document(document_dir, source, metadata)
    if args.max_pages is not None:
        summary["smoke_max_pages"] = args.max_pages
        summary["status"] = "smoke_complete" if not failures else "failed"
        atomic_json(document_dir / "summary.json", summary)
    job_record.update(
        {
            "status": summary["status"],
            "finished_at": now(),
            "completed_pages": summary["completed_pages"],
            "expected_pages": summary["expected_pages"],
            "failure_count": len(failures),
            "cuda_peak_allocated_bytes": summary["cuda_peak_allocated_bytes"],
            "cuda_peak_reserved_bytes": summary["cuda_peak_reserved_bytes"],
        }
    )
    atomic_json(document_dir / "job_status.json", job_record)
    print(json.dumps(job_record, ensure_ascii=False, indent=2), flush=True)
    if failures or (args.max_pages is None and summary["status"] != "complete"):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
