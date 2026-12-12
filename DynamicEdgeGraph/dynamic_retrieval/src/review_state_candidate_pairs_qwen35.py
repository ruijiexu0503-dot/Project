#!/usr/bin/env python3
"""Pairwise state-conditioned evidence review with local Qwen3.5.

Each audit candidate is expanded against every paired Golden target.  The
display order is deterministically randomized, and TIE/UNKNOWN are retained
instead of being coerced into a preference.  Output is append-only and
resumable by pair_id.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image


ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "EvidenceNet"))
from evidence_graph.llm_client import TransformersLLM, extract_json  # noqa: E402


SYSTEM = """You are a conservative pairwise evidence reviewer for document retrieval.
Given a Query, Golden Answer, CURRENT Selected Nodes, and two candidate nodes,
decide which candidate supplies more NEW, VALID information needed to answer the
Query from the current state.

Choose A only if A is materially more useful than B; choose B only if B is
materially more useful than A. Choose TIE if both provide comparably useful
evidence (including equivalent or complementary evidence with no clear winner).
Choose UNKNOWN if the supplied content/images are insufficient for a reliable
comparison. Do not prefer a node merely because it looks like a Golden node,
matches wording, is longer, or is shown first. Do not treat every non-Golden
node as negative. Facts must be grounded in the displayed node content or its
real crop.

Return exactly one JSON object with keys choice, confidence, rationale,
a_new_information, b_new_information, and remaining_gap. choice must be A, B,
TIE, or UNKNOWN; confidence must be a number from 0 to 1. No Markdown."""


def rows(path: Path):
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def sha(path: Path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def node_text(node, limit=5000):
    return (
        f"Node ID: {node['canonical_node_id']}\n"
        f"Document: {node.get('document_title', node.get('document_id', ''))}\n"
        f"Page: {node.get('page_number')}\nModality: {node.get('modality')}\n"
        f"Content:\n{(node.get('content_text') or '').strip()[:limit]}"
    )


def crop(node, root: Path):
    if node.get("modality") not in {"TABLE", "VISUAL", "COMPOSITE"}:
        return None
    source = Path(node.get("page_image") or "")
    boxes = node.get("bbox") or []
    if not source.is_file() or not boxes:
        return None
    destination = root / f"{node['canonical_node_id']}.png"
    if destination.is_file():
        return destination
    with Image.open(source) as image:
        image = image.convert("RGB")
        left = max(0, min(int(box[0]) for box in boxes) - 16)
        top = max(0, min(int(box[1]) for box in boxes) - 16)
        right = min(image.width, max(int(box[2]) for box in boxes) + 16)
        bottom = min(image.height, max(int(box[3]) for box in boxes) + 16)
        if right <= left or bottom <= top:
            return None
        region = image.crop((left, top, right, bottom))
        region.thumbnail((1400, 1400))
        destination.parent.mkdir(parents=True, exist_ok=True)
        region.save(destination)
    return destination


def expand(tasks):
    expanded = []
    for task_index, task in enumerate(tasks):
        for target_index, target_id in enumerate(task["paired_positive_target_ids"]):
            pair_id = f"qwen35_pair::{task_index:04d}::{target_index:02d}"
            # Stable, approximately balanced order without relying on process hash salt.
            candidate_first = int(hashlib.sha256(pair_id.encode()).hexdigest(), 16) % 2 == 0
            a_id, b_id = ((task["candidate_id"], target_id) if candidate_first
                          else (target_id, task["candidate_id"]))
            expanded.append({**task, "pair_id": pair_id, "comparison_target_id": target_id,
                             "a_id": a_id, "b_id": b_id,
                             "candidate_display": "A" if candidate_first else "B"})
    return expanded


def normalized(raw):
    parsed = extract_json(raw)
    choice = str(parsed.get("choice", "")).strip().upper()
    if choice not in {"A", "B", "TIE", "UNKNOWN"}:
        raise ValueError("choice must be A/B/TIE/UNKNOWN")
    confidence = float(parsed.get("confidence", 0.0))
    if not 0 <= confidence <= 1:
        raise ValueError("confidence outside [0,1]")
    rationale = str(parsed.get("rationale", "")).strip()
    if not rationale:
        raise ValueError("empty rationale")
    return {"choice": choice, "confidence": confidence, "rationale": rationale,
            "a_new_information": str(parsed.get("a_new_information", "")).strip(),
            "b_new_information": str(parsed.get("b_new_information", "")).strip(),
            "remaining_gap": str(parsed.get("remaining_gap", "")).strip()}


def build_prompt(task, qa, nodes, crop_root):
    selected = [nodes[node_id] for node_id in task["selected_ids"]]
    a_node, b_node = nodes[task["a_id"]], nodes[task["b_id"]]
    text = "\n\n".join([
        f"Query:\n{qa['question']}",
        f"Golden Answer (answering goal, not evidence to copy):\n{qa['golden_answer']}",
        "CURRENT Selected Nodes:\n" + ("\n\n".join(node_text(n) for n in selected)
                                        if selected else "[EMPTY STATE]"),
        "Candidate A:\n" + node_text(a_node),
        "Candidate B:\n" + node_text(b_node),
    ])
    image_paths = []
    image_labels = []
    for label, node in [("Selected", n) for n in selected] + [("A", a_node), ("B", b_node)]:
        path = crop(node, crop_root)
        if path is not None and str(path) not in image_paths:
            image_paths.append(str(path)); image_labels.append(f"{label}:{node['canonical_node_id']}")
    if image_labels:
        text += "\n\nImages are supplied in this order: " + ", ".join(image_labels)
    return text, image_paths


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidates", type=Path, required=True)
    parser.add_argument("--train", type=Path, required=True)
    parser.add_argument("--canonical", type=Path, required=True)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--start", type=int, default=0)
    parser.add_argument("--count", type=int)
    parser.add_argument("--max-new-tokens", type=int, default=384)
    args = parser.parse_args()

    tasks = expand(rows(args.candidates))
    stop = len(tasks) if args.count is None else min(len(tasks), args.start + args.count)
    selected_tasks = tasks[args.start:stop]
    qa = {row["draft_id"]: row for row in rows(args.train)}
    nodes = {row["canonical_node_id"]: row for row in rows(args.canonical)}
    missing = {node_id for task in selected_tasks
               for node_id in task["selected_ids"] + [task["a_id"], task["b_id"]]
               if node_id not in nodes}
    if missing:
        raise ValueError(f"missing canonical nodes: {sorted(missing)[:5]}")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    completed = {row["pair_id"] for row in rows(args.output)} if args.output.is_file() else set()
    llm = TransformersLLM(str(args.model), dtype="bfloat16", max_new_tokens=args.max_new_tokens,
                          device_map="auto", require_cuda=True, enable_thinking=False)
    crop_root = args.output.parent / "crops"
    with args.output.open("a", encoding="utf-8") as handle:
        for index, task in enumerate(selected_tasks, args.start):
            if task["pair_id"] in completed:
                continue
            prompt, image_paths = build_prompt(task, qa[task["draft_id"]], nodes, crop_root)
            generation = (llm.generate_raw_with_images(SYSTEM, prompt, image_paths)
                          if image_paths else llm.generate_json(SYSTEM, prompt))
            raw = generation.raw
            parse_error = None
            try:
                review = normalized(raw)
            except Exception as exc:
                parse_error = str(exc)
                review = {"choice": "UNKNOWN", "confidence": 0.0,
                          "rationale": "Model output could not be parsed reliably.",
                          "a_new_information": "", "b_new_information": "", "remaining_gap": ""}
            record = {
                "pair_id": task["pair_id"], "draft_id": task["draft_id"],
                "selected_ids": task["selected_ids"], "a_id": task["a_id"], "b_id": task["b_id"],
                "audit_candidate_id": task["candidate_id"],
                "comparison_target_id": task["comparison_target_id"],
                "candidate_display": task["candidate_display"], **review,
                "model": str(args.model.resolve()), "model_config_sha256": sha(args.model / "config.json"),
                "candidates_sha256": sha(args.candidates), "train_sha256": sha(args.train),
                "canonical_sha256": sha(args.canonical),
                "images_used": len(image_paths), "parse_error": parse_error,
                "raw_model_output": raw, "reviewed_at": datetime.now(timezone.utc).isoformat(),
                "label_semantics": "state-conditioned pairwise semantic utility; tie/unknown masked",
            }
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"); handle.flush()
            print(json.dumps({"index": index, "pair_id": task["pair_id"],
                              "choice": review["choice"], "confidence": review["confidence"],
                              "images": len(image_paths), "parse_error": parse_error}), flush=True)


if __name__ == "__main__":
    main()
