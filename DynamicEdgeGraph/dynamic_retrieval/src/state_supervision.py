"""Offline labels for the additional evidence a candidate supplies in a retrieval state."""
from __future__ import annotations

from collections import Counter
import json
from pathlib import Path


def claim_supports(record):
    """Translate a Gold200 claim's required evidence indices to a joint set of canonical IDs.

    An absent claim annotation supplies no automatic supervision. Do not silently drop
    an individual ungrounded claim: that could turn partial evidence into completion.
    """
    claims = record.get("answer_claims")
    if not claims:
        return ()
    evidence = {}
    for item in record["gold_evidence_draft"]:
        index, node = item["evidence_index"], item["canonical_node_id"]
        if type(index) is not int or index < 0 or index in evidence or not isinstance(node, str) or not node:
            raise ValueError(f"{record.get('draft_id')}: invalid evidence index or node ID")
        evidence[index] = node
    supports = []
    claim_ids = set()
    for claim in claims:
        claim_id = claim.get("claim_id")
        if claim_id is not None:
            if claim_id in claim_ids:
                raise ValueError(f"{record.get('draft_id')}: duplicate claim ID {claim_id}")
            claim_ids.add(claim_id)
        indices = claim.get("supporting_evidence_indices")
        if not isinstance(indices, list) or not indices:
            raise ValueError(f"{record.get('draft_id')}: claim has no support indices")
        if any(type(index) is not int or index not in evidence for index in indices):
            raise ValueError(f"{record.get('draft_id')}: claim refers to unknown evidence index")
        supports.append(frozenset(evidence[index] for index in indices))
    return tuple(supports)


def _missing_claims(supports, selected):
    """Count uncovered claims and those a single additional node can complete."""
    known_nodes = set()
    missing_total = 0
    completed_by = Counter()
    for support in supports:
        known_nodes.update(support)
        remaining = support - selected
        if remaining:
            missing_total += 1
        if len(remaining) == 1:
            completed_by.update(remaining)
    if not selected <= known_nodes:
        return 0, {}
    return missing_total, completed_by


def state_gains(supports, selected_ids, candidate_ids, reviewed=None):
    """Return per-target labels (0 no gain, 1 partial, 2 complete, None unknown).

    The Gold annotation only describes its own support bundles. An external selected
    node could already cover any of the claims. In that case use explicit judgements
    for this state alone. Completing no annotated claim is never evidence of zero
    gain: the candidate may be a prerequisite or support an alternative proof.
    """
    selected = frozenset(selected_ids)
    reviewed = {} if reviewed is None else reviewed
    missing_total, completed_by = _missing_claims(supports, selected)
    labels = []
    for node in candidate_ids:
        label = None
        if node not in selected:
            if node in reviewed:
                label = reviewed[node]
            elif completed_by.get(node):
                label = 2 if completed_by[node] == missing_total else 1
        labels.append(label)
    return labels


def partial_claim_counts(supports, selected_ids, candidate_ids, reviewed=None):
    """Count fully acquired claims for unreviewed candidates with inferred partial gain.

    A review supplies a categorical judgement, without necessarily establishing
    which claims were completed. Leave its exact count unknown.
    """
    selected = frozenset(selected_ids)
    reviewed = {} if reviewed is None else reviewed
    missing_total, completed_by = _missing_claims(supports, selected)
    partial_counts = {node: count for node, count in completed_by.items()
                      if count < missing_total and node not in reviewed}
    return [partial_counts.get(node) for node in candidate_ids]


def reversed_preferences(states):
    """Count distinct positive/zero candidate pairs reversing in equal-size states of one query.

    Call with (selected_ids, {retrieved_candidate_id: gain}) after candidate retrieval.
    Counting only simultaneous alternatives rules out reversals caused by dropping
    the previous winner from the candidate pool.
    """
    seen = {}
    reversals = set()
    for selected_ids, gains in states:
        selected = frozenset(selected_ids)
        positives = [node for node, gain in gains.items() if gain in (1, 2) and node not in selected]
        negatives = [node for node, gain in gains.items() if gain == 0 and node not in selected]
        for positive in positives:
            for negative in negatives:
                reverse_key = (len(selected), negative, positive)
                if any(other != selected for other in seen.get(reverse_key, ())):
                    reversals.add(frozenset((positive, negative)))
                seen.setdefault((len(selected), positive, negative), set()).add(selected)
    return len(reversals)


def load_reviews(path: str | Path | None, records, allowed_nodes):
    """Index train-only JSONL judgements by query, exact unordered state and target.

    Required keys are draft_id, selected_ids, candidate_id, gain, rationale.
    Additional evidence and reviewer metadata may travel in the same file.
    """
    reviews = {}
    if path is None:
        return reviews
    train_ids = {row["draft_id"] for row in records}
    allowed_nodes = set(allowed_nodes)
    with Path(path).open(encoding="utf-8") as handle:
        for line_num, line in enumerate(handle, 1):
            if not line.strip():
                continue
            where = f"{path}:{line_num}"
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError(f"{where}: expected a review object")
            query, targets, candidate = row.get("draft_id"), row.get("selected_ids"), row.get("candidate_id")
            if not isinstance(query, str) or query not in train_ids:
                raise ValueError(f"{where}: unrecognised training query {query!r}")
            if not isinstance(targets, list) or any(not isinstance(node, str) for node in targets):
                raise ValueError(f"{where}: selected_ids must be an array of canonical node IDs")
            selected = frozenset(targets)
            if len(selected) != len(targets) or not selected <= allowed_nodes:
                raise ValueError(f"{where}: duplicate or unknown selected node")
            if not isinstance(candidate, str) or candidate not in allowed_nodes or candidate in selected:
                raise ValueError(f"{where}: target must be an unselected training node")
            gain = row.get("gain")
            if type(gain) is not int or gain not in (0, 1, 2):
                raise ValueError(f"{where}: gain must be 0, 1 or 2")
            if not isinstance(row.get("rationale"), str) or not row["rationale"].strip():
                raise ValueError(f"{where}: missing rationale for judgement")
            labels = reviews.setdefault(query, {}).setdefault(selected, {})
            if candidate in labels and labels[candidate] != gain:
                raise ValueError(f"{where}: conflicting judgements for the same query, state and target")
            labels[candidate] = gain
    return reviews
