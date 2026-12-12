#!/usr/bin/env python3
"""State-conditioned Gain review with a local Qwen VLM; resumable JSONL output."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

import torch
from PIL import Image
from transformers import AutoProcessor, Qwen2_5_VLForConditionalGeneration


SYSTEM = """You are auditing evidence for state-conditioned document retrieval.
Judge only the incremental information supplied by the Candidate relative to the
Query, Golden Answer and CURRENT Selected Nodes. Use the Golden Evidence as the
grounding standard, but do not assume a non-Golden candidate is negative.

Gain 0: no new valid evidence for the answer, irrelevant, or already covered.
Gain 1: useful partial new evidence or a necessary prerequisite, but not enough
to complete all evidence still required by the Query.
Gain 2: completes all evidence still required for the Query from this state.
Unknown: the supplied text/images are insufficient for a reliable judgement.

Candidate facts must come ONLY from the section labelled Candidate Node (and its
Candidate crop), never from Golden Evidence. If gain is 1 or 2, copy a short
verbatim substring from Candidate content into candidate_supporting_quote. If
the Candidate does not state the claimed fact, use gain 0 or Unknown.

Return exactly one JSON object with keys gain, confidence, rationale,
candidate_supporting_quote, new_information, remaining_gap. gain must be 0, 1,
2, or "Unknown"; confidence must be a number from 0 to 1. Do not use Markdown.
Example: {"gain":0,"confidence":0.95,"rationale":"...","candidate_supporting_quote":"","new_information":"","remaining_gap":"..."}."""


def rows(path):
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def sha(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def extract_json(text):
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        raise ValueError("no JSON object")
    return json.loads(match.group(0))


def normalized(parsed):
    gain = parsed.get("gain")
    if isinstance(gain, str) and gain.strip().lower() == "unknown":
        gain = None
    if gain not in (None, 0, 1, 2) or isinstance(gain, bool):
        raise ValueError("gain must be 0/1/2/Unknown")
    raw_confidence = parsed.get("confidence", 0.0)
    confidence_map = {"high": 0.9, "medium": 0.6, "partial": 0.5, "low": 0.3}
    confidence = confidence_map.get(str(raw_confidence).strip().lower(), raw_confidence)
    confidence = float(confidence)
    if not 0 <= confidence <= 1:
        raise ValueError("confidence outside [0,1]")
    rationale = str(parsed.get("rationale", "")).strip()
    if not rationale:
        raise ValueError("empty rationale")
    return {
        "gain": gain,
        "confidence": confidence,
        "rationale": rationale,
        "candidate_supporting_quote": str(parsed.get("candidate_supporting_quote", "")).strip(),
        "new_information": str(parsed.get("new_information", "")).strip(),
        "remaining_gap": str(parsed.get("remaining_gap", "")).strip(),
    }


def node_text(node, limit=5000):
    text = (node.get("content_text") or "").strip()
    return (
        f"Node ID: {node['canonical_node_id']}\n"
        f"Document: {node['document_title']}\nPage: {node['page_number']}\n"
        f"Modality: {node['modality']}\nContent:\n{text[:limit]}"
    )


def crop(node, root):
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
        region = image.crop((left, top, right, bottom))
        region.thumbnail((1400, 1400))
        destination.parent.mkdir(parents=True, exist_ok=True)
        region.save(destination)
    return destination


def prompt_content(task, qa, nodes, crop_root):
    content = []
    selected = [nodes[node] for node in task["selected_ids"]]
    candidate = nodes[task["candidate_id"]]
    gold = [nodes[item["canonical_node_id"]] for item in qa["gold_evidence_draft"]]
    sections = [
        f"Query:\n{qa['question']}",
        f"Golden Answer:\n{qa['golden_answer']}",
        "CURRENT Selected Nodes:\n" + (
            "\n\n".join(node_text(node) for node in selected) if selected else "[EMPTY STATE]"
        ),
        "Candidate Node:\n" + node_text(candidate),
        "Necessary Golden Evidence map (reference metadata; do not quote as Candidate):\n" +
        "\n".join(
            f"{node['canonical_node_id']} | {node['document_title']} | page {node['page_number']} | {node['modality']}"
            for node in gold
        ),
    ]
    image_nodes = [("Candidate", candidate)]
    image_nodes.extend(("Selected", node) for node in selected)
    image_nodes.extend(("Golden", node) for node in gold)
    seen = set()
    for role, node in image_nodes:
        path = crop(node, crop_root)
        if path is None or path in seen:
            continue
        seen.add(path)
        content.append({"type": "text", "text": f"[{role} real crop: {node['canonical_node_id']}]"})
        content.append({"type": "image", "image": str(path)})
    content.append({"type": "text", "text": "\n\n".join(sections)})
    return content


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidates", type=Path, required=True)
    parser.add_argument("--train", type=Path, required=True)
    parser.add_argument("--canonical", type=Path, required=True)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--start", type=int, default=0)
    parser.add_argument("--count", type=int)
    parser.add_argument("--max-new-tokens", type=int, default=320)
    args = parser.parse_args()
    tasks = rows(args.candidates)
    stop = len(tasks) if args.count is None else min(len(tasks), args.start + args.count)
    tasks = tasks[args.start:stop]
    qa = {row["draft_id"]: row for row in rows(args.train)}
    nodes = {row["canonical_node_id"]: row for row in rows(args.canonical)}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    completed = {}
    if args.output.is_file():
        for row in rows(args.output):
            completed[(row["draft_id"], tuple(row["selected_ids"]), row["candidate_id"])] = row
    model = Qwen2_5_VLForConditionalGeneration.from_pretrained(
        args.model, torch_dtype=torch.bfloat16,
        local_files_only=True, trust_remote_code=True,
    ).to("cuda").eval()
    processor = AutoProcessor.from_pretrained(
        args.model, min_pixels=256 * 28 * 28, max_pixels=1280 * 28 * 28,
        local_files_only=True, trust_remote_code=True,
    )
    crop_root = args.output.parent / "crops"
    with args.output.open("a", encoding="utf-8") as handle:
        for offset, task in enumerate(tasks, args.start):
            key = (task["draft_id"], tuple(task["selected_ids"]), task["candidate_id"])
            if key in completed:
                continue
            content = prompt_content(task, qa[task["draft_id"]], nodes, crop_root)
            messages = [
                {"role": "system", "content": [{"type": "text", "text": SYSTEM}]},
                {"role": "user", "content": content},
            ]
            rendered = processor.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
            opened_images = [
                Image.open(item["image"]).convert("RGB")
                for item in content if item.get("type") == "image"
            ]
            inputs = processor(
                text=[rendered], images=opened_images or None,
                padding=True, return_tensors="pt"
            )
            inputs = {name: value.to(model.device) for name, value in inputs.items()}
            with torch.inference_mode():
                generated = model.generate(**inputs, max_new_tokens=args.max_new_tokens, do_sample=False)
            for image in opened_images:
                image.close()
            raw = processor.batch_decode(
                generated[:, inputs["input_ids"].shape[1]:], skip_special_tokens=True
            )[0].strip()
            parse_error = None
            try:
                review = normalized(extract_json(raw))
                candidate_text = (nodes[task["candidate_id"]].get("content_text") or "").strip()
                quote = review["candidate_supporting_quote"]
                if review["gain"] in (1, 2) and candidate_text and (
                    not quote or quote.casefold() not in candidate_text.casefold()
                ):
                    raise ValueError("positive gain lacks a verbatim Candidate grounding quote")
            except Exception as exc:
                parse_error = str(exc)
                review = {"gain": None, "confidence": 0.0, "rationale": "Model output could not be parsed reliably.", "new_information": "", "remaining_gap": ""}
            record = {
                "draft_id": task["draft_id"],
                "selected_ids": task["selected_ids"],
                "candidate_id": task["candidate_id"],
                **review,
                "model": str(args.model.resolve()),
                "model_config_sha256": sha(args.model / "config.json"),
                "reviewed_at": datetime.now(timezone.utc).isoformat(),
                "candidate_origin": task.get("candidate_origin"),
                "images_used": sum(item.get("type") == "image" for item in content),
                "parse_error": parse_error,
                "raw_model_output": raw,
            }
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
            handle.flush()
            print(json.dumps({"index": offset, "gain": review["gain"], "images": record["images_used"], "parse_error": parse_error}), flush=True)


if __name__ == "__main__":
    main()
