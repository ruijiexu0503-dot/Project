#!/usr/bin/env python3
"""Select a reproducible complex/multimodal subset of real route-state reviews."""
from __future__ import annotations

import argparse
import json
from pathlib import Path


def rows(path):
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidates", type=Path, required=True)
    parser.add_argument("--train", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--count", type=int, default=192)
    args = parser.parse_args()
    qa = {row["draft_id"]: row for row in rows(args.train)}
    candidates = rows(args.candidates)
    candidates.sort(key=lambda row: (
        row.get("candidate_modality") == "TEXT",
        -qa[row["draft_id"]].get("target_node_count", len(qa[row["draft_id"]]["target_node_ids"])),
        not qa[row["draft_id"]].get("is_mixed_modality", False),
        -qa[row["draft_id"]].get("required_document_count", 1),
        row["draft_id"], row["candidate_id"],
    ))
    selected = candidates[:args.count]
    temporary = args.output.with_suffix(args.output.suffix + ".tmp")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with temporary.open("w", encoding="utf-8") as handle:
        for row in selected:
            handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
    temporary.replace(args.output)
    print(json.dumps({
        "available": len(candidates), "selected": len(selected),
        "nonempty": sum(bool(row["selected_ids"]) for row in selected),
        "route_connected": sum(row["candidate_origin"]["route_from_selected"] for row in selected),
        "non_text_candidates": sum(row.get("candidate_modality") != "TEXT" for row in selected),
        "target_count_3_to_5": sum(qa[row["draft_id"]]["target_node_count"] >= 3 for row in selected),
        "mixed_modality_qa": sum(qa[row["draft_id"]].get("is_mixed_modality", False)
                                  for row in selected),
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
