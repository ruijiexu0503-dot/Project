#!/usr/bin/env python3
"""Prepare the completed PDF_Dataset_v3 Dolphin run for node generation.

Only parser outputs and a whitelisted document title enter the prepared
representation. Dataset topics, selection notes, and manually recorded
complementarity are deliberately neither read into nor written to this run.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path

from prepare_vldocir_nodes import adapt


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PARSED = ROOT / "parsing/runs/pdf_dataset_v3_dolphin_v2_20261204"
DEFAULT_SOURCE = ROOT / "datasets/PDF_Dataset_v3/source_manifest_downloaded.jsonl"
DEFAULT_OUTPUT = ROOT / "EvidenceNet/output/pdf_dataset_v3_nodes_20261205/prepared"


def jsonl(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_unchanged_or_new(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if path.read_text(encoding="utf-8") != text:
            raise ValueError(f"Refusing to overwrite changed prepared artifact: {path}")
        return
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)


def link_unchanged_or_new(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists() or destination.is_symlink():
        if not destination.is_symlink() or destination.resolve() != source.resolve():
            raise ValueError(f"Refusing to replace prepared image: {destination}")
        return
    destination.symlink_to(source.resolve())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--parsed-run", type=Path, default=DEFAULT_PARSED)
    parser.add_argument("--source-manifest", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--batch-size", type=int, default=4)
    parser.add_argument("--limit-pages", type=int)
    args = parser.parse_args()
    if args.batch_size < 1:
        parser.error("--batch-size must be positive")

    run_metadata = json.loads((args.parsed_run / "run_metadata.json").read_text())
    parsing_rows = jsonl(args.parsed_run / "parsing_manifest.jsonl")
    # Whitelist only titles. In particular, never propagate primary_topic,
    # secondary_topics, selection_reason, or complementary_document_ids.
    titles = {row["document_id"]: str(row.get("title") or "")
              for row in jsonl(args.source_manifest)}
    tasks: list[str] = []
    document_count = 0
    model_fingerprint = run_metadata["model_fingerprint_sha256"]
    parser_config = run_metadata["parser_config_sha256"]

    for document in parsing_rows:
        document_id = document["document_id"]
        document_dir = args.parsed_run / "documents" / document_id
        job = json.loads((document_dir / "job_status.json").read_text())
        summary = json.loads((document_dir / "summary.json").read_text())
        expected = int(document["page_count"])
        if (job.get("status") != "complete" or summary.get("status") != "complete"
                or int(summary.get("completed_pages", -1)) != expected
                or summary.get("source_sha256") != document["sha256"]
                or summary.get("model_fingerprint_sha256") != model_fingerprint
                or summary.get("parser_config_sha256") != parser_config):
            raise ValueError(f"Incomplete, stale, or mixed parsing output: {document_id}")
        document_count += 1

        for page_number in range(1, expected + 1):
            if args.limit_pages is not None and len(tasks) >= args.limit_pages:
                break
            page_id = f"page_{page_number:04d}"
            source = document_dir / "pages" / page_id
            status = json.loads((source / "page_status.json").read_text())
            if (status.get("status") != "complete"
                    or status.get("source_sha256") != document["sha256"]
                    or status.get("model_fingerprint_sha256") != model_fingerprint
                    or status.get("parser_config_sha256") != parser_config):
                raise ValueError(f"Incomplete, stale, or mixed page: {document_id}/{page_id}")
            render = status["render"]
            image = source / "source.png"
            image_sha = sha256(image)
            elements = json.loads((source / "output_json" / f"{page_id}.json").read_text())
            scale = float(render["scale"])
            adapted = adapt(
                elements,
                {"document_id": document_id, "page_number": page_number, "sha256": image_sha},
                {"image_size": [int(render["image_width"]), int(render["image_height"])],
                 "scale_to_original": [1.0 / scale, 1.0 / scale]},
                {"title": titles.get(document_id, ""), "data_source": "pdf"},
            )
            adapted.update({
                "source_pdf_sha256": document["sha256"],
                "source_image_sha256": image_sha,
                "parser_model_fingerprint_sha256": model_fingerprint,
                "parser_config_sha256": parser_config,
                "dataset_annotations_used": False,
            })
            target = args.output / document_id / page_id
            write_unchanged_or_new(
                target / "input_representation.json",
                json.dumps(adapted, ensure_ascii=False, indent=2) + "\n",
            )
            link_unchanged_or_new(image, target / "original.png")
            tasks.append(f"{document_id}/{page_id}")
        if args.limit_pages is not None and len(tasks) >= args.limit_pages:
            break

    manifest = {
        "tasks": tasks,
        "pages": len(tasks),
        "documents": document_count,
        "batch_size": args.batch_size,
        "batches": [tasks[i:i + args.batch_size] for i in range(0, len(tasks), args.batch_size)],
        "source_parsing_run": str(args.parsed_run.resolve()),
        "source_parsing_manifest": str((args.parsed_run / "parsing_manifest.jsonl").resolve()),
        "model_fingerprint_sha256": model_fingerprint,
        "parser_config_sha256": parser_config,
        "uses_gold_annotations": False,
        "uses_dataset_topics": False,
        "uses_manual_complementarity": False,
        "raw_text_is_immutable_source": True,
    }
    write_unchanged_or_new(
        args.output / "manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    )
    print(json.dumps({"documents": document_count, "pages": len(tasks),
                      "batches": len(manifest["batches"]), "output": str(args.output.resolve())}))


if __name__ == "__main__":
    main()
