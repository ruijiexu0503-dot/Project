#!/usr/bin/env python3
"""Analyze—not mutate—V3 QAs that could support genuinely joint claims."""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path


EXAMPLES = {
    "pdf_v3_complex_gold_20261206::06::0025": (
        "Project-level generation progress is supported jointly by the monitoring variables, "
        "the stated 100 MW construction target, and the reported 2020 generation trajectory."
    ),
    "pdf_v3_complex_gold_20261206::08::0026": (
        "The driver implements processor-light microstepping control through a defined enable/indexer "
        "mechanism whose usable interfaces are identified in the pin diagram."
    ),
    "pdf_v3_modality_gold_20261206::0829": (
        "An integrated land response can address mitigation, adaptation, desertification, degradation, "
        "and food security only when the response-option matrix is interpreted with the report's coordination finding."
    ),
    "pdf_v3_modality_gold_20261206::0842": (
        "An actionable flood-warning workflow requires event/rainfall inputs, warning lead time, and resolution "
        "of the implementation barriers represented in the process diagram."
    ),
    "pdf_v3_modality_gold_20261206::0845": (
        "The geothermal project's results chain links its investment/capacity-building components to a named "
        "generation-capacity indicator and the corresponding results-framework definition."
    ),
}


def rows(path):
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--qa", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    data = rows(args.qa)
    index = {row["draft_id"]: row for row in data}
    topology = Counter()
    candidate_pool = Counter()
    for row in data:
        supports = [claim.get("supporting_evidence_indices", []) for claim in row.get("answer_claims", [])]
        topology["claims"] += len(supports)
        topology["joint_claims"] += sum(len(support) > 1 for support in supports)
        topology["single_node_claims"] += sum(len(support) == 1 for support in supports)
        if row.get("target_node_count", 0) >= 3:
            candidate_pool["target_3_to_5"] += 1
            candidate_pool["mixed_modality"] += bool(row.get("is_mixed_modality"))
            candidate_pool["cross_document"] += row.get("required_document_count", 1) > 1
            candidate_pool["same_document"] += row.get("required_document_count", 1) == 1
    examples = []
    for draft_id, proposed in EXAMPLES.items():
        row = index[draft_id]
        examples.append({
            "draft_id": draft_id, "question": row["question"],
            "golden_answer": row["golden_answer"],
            "current_atomic_claims": row["answer_claims"],
            "target_node_ids": row["target_node_ids"],
            "modalities": row["evidence_modalities"],
            "documents": row["document_ids"],
            "proposed_joint_claim_for_future_dataset_version": proposed,
            "required_evidence_indices": list(range(len(row["gold_evidence_draft"]))),
            "formal_dataset_modified": False,
        })
    report = {
        "scope": "analysis only; formal QA JSONL is unchanged",
        "qa_records": len(data), "current_topology": dict(topology),
        "complex_candidate_pool": dict(candidate_pool),
        "finding": (
            "The current claim schema is entirely atomic (one evidence node per claim). "
            "A safe future joint-claim layer should add only an answer-level proposition whose truth or completeness "
            "requires all listed evidence indices; it must retain the atomic claims rather than concatenating them."
        ),
        "rejection_policy": (
            "Reject keyword-only multi-source bundles, unrelated subquestions, duplicated facts, and any proposed "
            "joint claim that remains true after removing one required evidence node."
        ),
        "representative_examples": examples,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: report[key] for key in ("qa_records", "current_topology", "complex_candidate_pool")},
                     ensure_ascii=False))


if __name__ == "__main__":
    main()
