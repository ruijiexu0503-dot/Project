#!/usr/bin/env python3
"""Validate complete Qwen pairwise reviews and merge decisive labels with outcomes."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path


def rows(path: Path):
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def dump(path: Path, records):
    with path.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")


def sha(path: Path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def expected_pairs(candidates):
    expected = {}
    for task_index, task in enumerate(candidates):
        for target_index, target_id in enumerate(task["paired_positive_target_ids"]):
            pair_id = f"qwen35_pair::{task_index:04d}::{target_index:02d}"
            candidate_first = int(hashlib.sha256(pair_id.encode()).hexdigest(), 16) % 2 == 0
            candidate_id = task["candidate_id"]
            a_id, b_id = ((candidate_id, target_id) if candidate_first
                          else (target_id, candidate_id))
            expected[pair_id] = {
                "draft_id": task["draft_id"],
                "selected_ids": task["selected_ids"],
                "audit_candidate_id": candidate_id,
                "comparison_target_id": target_id,
                "a_id": a_id,
                "b_id": b_id,
                "candidate_display": "A" if candidate_first else "B",
            }
    return expected


def preference_key(row):
    return (row["draft_id"], tuple(sorted(row["selected_ids"])),
            frozenset((row["preferred_candidate_id"], row["dispreferred_candidate_id"])))


def convert_reviews(candidates, reviews, train_ids, outcome_preferences):
    expected = expected_pairs(candidates)
    seen = set()
    counts = Counter()
    position = defaultdict(Counter)
    qwen_preferences = []
    conflicts = []
    known = {}
    for row in outcome_preferences:
        key = preference_key(row)
        direction = (row["preferred_candidate_id"], row["dispreferred_candidate_id"])
        if key in known and known[key] != direction:
            raise ValueError("outcome preferences contain conflicting duplicate pairs")
        known[key] = direction

    for review in reviews:
        pair_id = review.get("pair_id")
        if pair_id not in expected or pair_id in seen:
            raise ValueError(f"unknown or duplicate pair_id: {pair_id}")
        seen.add(pair_id)
        task = expected[pair_id]
        for field, value in task.items():
            if review.get(field) != value:
                raise ValueError(f"{pair_id}: {field} does not match frozen candidate packet")
        if task["draft_id"] not in train_ids:
            raise ValueError(f"{pair_id}: review is not for a training query")
        if set(task["selected_ids"]) & {task["audit_candidate_id"], task["comparison_target_id"]}:
            raise ValueError(f"{pair_id}: a compared candidate is already selected")

        choice = str(review.get("choice", "")).upper()
        if choice not in {"A", "B", "TIE", "UNKNOWN"}:
            raise ValueError(f"{pair_id}: invalid choice {choice!r}")
        try:
            confidence = float(review["confidence"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"{pair_id}: invalid confidence") from exc
        if not 0 <= confidence <= 1:
            raise ValueError(f"{pair_id}: confidence outside [0, 1]")
        counts[choice.lower()] += 1
        counts["parse_errors"] += review.get("parse_error") is not None
        display = task["candidate_display"]
        position[display]["reviews"] += 1
        if choice in {"A", "B"}:
            winner = task["a_id"] if choice == "A" else task["b_id"]
            candidate_won = winner == task["audit_candidate_id"]
            position[display]["candidate_wins"] += candidate_won
            position[display]["target_wins"] += not candidate_won
            preferred, dispreferred = (winner,
                                       task["comparison_target_id"] if candidate_won
                                       else task["audit_candidate_id"])
            converted = {
                "preference_id": f"qwen35_pairwise::{pair_id}",
                "draft_id": task["draft_id"],
                "selected_ids": task["selected_ids"],
                "preferred_candidate_id": preferred,
                "dispreferred_candidate_id": dispreferred,
                "preferred_outcome_utility": 1.0,
                "dispreferred_outcome_utility": 0.0,
                "label_source": "qwen35_state_conditioned_pairwise_semantic_utility",
                "teacher_confidence": confidence,
                "teacher_pair_id": pair_id,
            }
            key = preference_key(converted)
            direction = (preferred, dispreferred)
            if key in known:
                if known[key] == direction:
                    counts["duplicate_agreements"] += 1
                else:
                    counts["conflicts_with_existing_preference"] += 1
                    conflicts.append({
                        **converted,
                        "existing_preferred_candidate_id": known[key][0],
                        "existing_dispreferred_candidate_id": known[key][1],
                    })
            else:
                known[key] = direction
                qwen_preferences.append(converted)

    missing = set(expected) - seen
    if missing:
        raise ValueError(f"incomplete reviews: {len(missing)} of {len(expected)} pair IDs missing")
    report = {
        "expected_pairs": len(expected),
        "review_records": len(reviews),
        "choice_counts": {key: counts[key] for key in ("a", "b", "tie", "unknown")},
        "parse_errors": counts["parse_errors"],
        "candidate_win_position_counts": {key: dict(value) for key, value in sorted(position.items())},
        "qwen_preferences_added": len(qwen_preferences),
        "duplicate_agreements": counts["duplicate_agreements"],
        "conflicts_with_existing_preference": counts["conflicts_with_existing_preference"],
        "ties_and_unknowns_masked": counts["tie"] + counts["unknown"],
    }
    return qwen_preferences, outcome_preferences + qwen_preferences, conflicts, report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidates", type=Path, required=True)
    parser.add_argument("--reviews", type=Path, nargs="+", required=True)
    parser.add_argument("--train", type=Path, required=True)
    parser.add_argument("--outcome-preferences", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    if args.output_dir.exists():
        parser.error(f"output directory already exists: {args.output_dir}")

    candidate_rows = rows(args.candidates)
    review_rows = [review for path in args.reviews for review in rows(path)]
    train_ids = {row["draft_id"] for row in rows(args.train)}
    outcome_preferences = rows(args.outcome_preferences)
    qwen, combined, conflicts, report = convert_reviews(
        candidate_rows, review_rows, train_ids, outcome_preferences)
    args.output_dir.mkdir(parents=True)
    dump(args.output_dir / "qwen35_preferences.jsonl", qwen)
    dump(args.output_dir / "combined_preferences.jsonl", combined)
    dump(args.output_dir / "preference_conflicts.jsonl", conflicts)
    report.update({
        "version": "qwen35_pairwise_preferences_v1",
        "training_only": True,
        "candidate_packet_sha256": sha(args.candidates),
        "train_sha256": sha(args.train),
        "outcome_preferences_sha256": sha(args.outcome_preferences),
        "review_files": {str(path): sha(path) for path in args.reviews},
    })
    (args.output_dir / "conversion_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()