#!/usr/bin/env python3
"""Report page/batch progress for the PDF_Dataset_v3 node run."""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "EvidenceNet/output/pdf_dataset_v3_nodes_20261205/prepared_b32/manifest.json"
OUTPUT = ROOT / "EvidenceNet/output/pdf_dataset_v3_nodes_20261205/nodes"

manifest = json.loads(SOURCE.read_text())
complete_batches = invalid_batches = complete_pages = 0
for index, tasks in enumerate(manifest["batches"]):
    audit = OUTPUT / f"batch_{index}" / "audit.json"
    if not audit.exists():
        continue
    record = json.loads(audit.read_text())
    if record.get("valid"):
        complete_batches += 1
        complete_pages += len(record.get("pages", tasks))
    else:
        invalid_batches += 1
print(json.dumps({
    "documents": manifest["documents"],
    "total_pages": manifest["pages"],
    "total_batches": len(manifest["batches"]),
    "completed_pages": complete_pages,
    "completed_batches": complete_batches,
    "invalid_batches": invalid_batches,
    "pending_batches": len(manifest["batches"]) - complete_batches - invalid_batches,
}, indent=2))
