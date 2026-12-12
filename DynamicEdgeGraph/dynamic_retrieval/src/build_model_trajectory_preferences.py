#!/usr/bin/env python3
"""Build strict terminal-outcome preferences from the model's real train trajectories."""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import sys

import numpy as np
import torch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from checkpoint import load_checkpoint  # noqa: E402
from train_gold_frozen_ranker import forward_state, rows, sha  # noqa: E402
from train_pdf_v3_residual_ranker import (  # noqa: E402
    make_corpus, policy_candidates, precompute_retrieval,
)


def write_jsonl(path, values):
    with path.open("w", encoding="utf-8") as handle:
        for value in values:
            handle.write(json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n")


@torch.inference_mode()
def score_candidates(model, query, corpus, retrieval, selected, candidates, device,
                     base_only_policy=False):
    if base_only_policy:
        scores = np.asarray([retrieval.hybrid.base_scores[corpus.index[node]]
                             for node in candidates], dtype=np.float32)
    else:
        result = forward_state(model, query, selected, candidates, corpus, retrieval.dense,
                               device, base_scores=retrieval.hybrid.base_scores)
        scores = result["scores"][0].detach().cpu().numpy()
    # Stable candidate order breaks exact score ties.
    order = np.lexsort((np.arange(len(scores)), -scores))
    return scores, order


@torch.inference_mode()
def beam_after_action(model, query, corpus, retrieval, prefix, action, remaining,
                      device, beam_width, branch_k, initial_k, expansion_k,
                      base_only_policy=False):
    beams = [(tuple(prefix) + (action,), 0.0)]
    trace = [{"depth": len(prefix) + 1, "selected_ids": list(beams[0][0]),
              "forced_action": action, "cumulative_policy_score": 0.0}]
    for _ in range(remaining):
        expanded = []
        for selected, cumulative in beams:
            candidates = policy_candidates(corpus, retrieval, selected, initial_k, expansion_k)
            if not candidates:
                expanded.append((selected, cumulative)); continue
            scores, order = score_candidates(model, query, corpus, retrieval, selected, candidates,
                                             device, base_only_policy)
            for position in order[:branch_k]:
                # Raw scores are used only to keep the same target-blind policy
                # ordering inside the bounded beam; Gold is evaluated terminally.
                expanded.append((selected + (candidates[int(position)],),
                                 cumulative + float(scores[int(position)])))
        if not expanded:
            break
        expanded.sort(key=lambda item: (-item[1], item[0]))
        deduplicated = []
        seen = set()
        for selected, cumulative in expanded:
            if selected not in seen:
                deduplicated.append((selected, cumulative)); seen.add(selected)
            if len(deduplicated) >= beam_width:
                break
        beams = deduplicated
        trace.extend({"depth": len(selected), "selected_ids": list(selected),
                      "cumulative_policy_score": cumulative}
                     for selected, cumulative in beams)
    return beams, trace


def best_terminal(beams, gold):
    # Gold is used only here for offline terminal evaluation, never for proposing actions.
    def outcome(item):
        selected, policy_score = item
        hits = len(set(selected) & gold)
        return (int(hits == len(gold)), hits / len(gold), policy_score, tuple(selected))
    selected, policy_score = max(beams, key=outcome)
    hits = sorted(set(selected) & gold)
    return {"selected_ids": list(selected), "gold_ids_recalled": hits,
            "complete": len(hits) == len(gold), "recall": len(hits) / len(gold),
            "policy_score": policy_score}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--canonical", type=Path, required=True)
    parser.add_argument("--retrieval-views", type=Path, required=True)
    parser.add_argument("--query-views", type=Path, required=True)
    parser.add_argument("--node-vectors", type=Path, required=True)
    parser.add_argument("--query-vectors", type=Path, required=True)
    parser.add_argument("--graph", type=Path, required=True)
    parser.add_argument("--checkpoint", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--initial-k", type=int, default=48)
    parser.add_argument("--beam-width", type=int, default=4)
    parser.add_argument("--branch-k", type=int, default=4)
    parser.add_argument("--action-k", type=int, default=4)
    parser.add_argument("--expansion-k", type=int, default=0)
    parser.add_argument("--device", default="cuda" if torch.cuda.is_available() else "cpu")
    args = parser.parse_args()
    if args.output.exists(): parser.error(f"output already exists: {args.output}")
    args.output.mkdir(parents=True)

    records = rows(args.data / "train.jsonl")
    canonical_rows, retrieval_views, query_views = rows(args.canonical), rows(args.retrieval_views), rows(args.query_views)
    if [row["canonical_node_id"] for row in canonical_rows] != [row["node_id"] for row in retrieval_views]:
        raise ValueError("canonical/retrieval view row order mismatch")
    retrieval_by_id = {row["node_id"]: row["retrieval_text"] for row in retrieval_views}
    canonical_index = {row["canonical_node_id"]: i for i, row in enumerate(canonical_rows)}
    query_index = {row["node_id"]: i for i, row in enumerate(query_views)}
    node_matrix = np.load(args.node_vectors, mmap_mode="r", allow_pickle=False)
    query_matrix = np.load(args.query_vectors, mmap_mode="r", allow_pickle=False)
    corpus, _ = make_corpus(records, canonical_rows, retrieval_by_id, node_matrix,
                            canonical_index, args.graph)
    queries = torch.from_numpy(np.asarray(query_matrix[
        [query_index[row["draft_id"]] for row in records]], dtype=np.float32).copy())
    retrievals = precompute_retrieval(records, queries, corpus)
    model, payload = load_checkpoint(args.checkpoint, map_location=args.device)
    if model.config.scoring_mode != "residual":
        raise ValueError("trajectory checkpoint must use residual scoring")
    model = model.to(args.device).eval()
    base_only_policy = (model.config.scoring_mode == "residual"
                        and torch.count_nonzero(model.rank_mlp[3].weight).item() == 0
                        and torch.count_nonzero(model.rank_mlp[3].bias).item() == 0)

    preferences, trajectories = [], []
    counts = Counter()
    depth_counts = Counter(); skipped = Counter()
    for query_index_value, (record, query, retrieval) in enumerate(zip(records, queries, retrievals)):
        gold = set(record["target_node_ids"]); selected = []
        query_trace = []
        for step in range(5):
            candidates = policy_candidates(corpus, retrieval, selected, args.initial_k,
                                           args.expansion_k)
            if not candidates: break
            scores, order = score_candidates(model, query, corpus, retrieval, selected, candidates,
                                             args.device, base_only_policy)
            chosen = candidates[int(order[0])]
            visible_gold = [node for node in candidates if node in gold]
            proposed = []
            for position in order[:args.action_k]: proposed.append(candidates[int(position)])
            for node in visible_gold:
                if node not in proposed: proposed.append(node)
            remaining = 4 - len(selected)
            outcomes = []
            for action in proposed:
                beams, beam_trace = beam_after_action(
                    model, query, corpus, retrieval, selected, action, remaining,
                    args.device, args.beam_width, args.branch_k, args.initial_k,
                    args.expansion_k, base_only_policy)
                terminal = best_terminal(beams, gold)
                outcomes.append({"action_id": action, "action_is_gold": action in gold,
                                 "terminal": terminal, "beam_trace": beam_trace})
            outcome_key = lambda item: (int(item["terminal"]["complete"]), item["terminal"]["recall"])
            best_key = max(map(outcome_key, outcomes))
            winners = [item for item in outcomes if outcome_key(item) == best_key]
            losers = [item for item in outcomes if outcome_key(item) < best_key]
            # Use the current-policy strongest best action as the unique anchor;
            # do not cross-combine unrelated winners and losers.
            winner = min(winners, key=lambda item: proposed.index(item["action_id"]))
            for loser in losers:
                preference = {
                    "preference_id": f"model_trajectory::{len(preferences):07d}",
                    "draft_id": record["draft_id"], "selected_ids": list(selected),
                    "preferred_candidate_id": winner["action_id"],
                    "dispreferred_candidate_id": loser["action_id"],
                    "preferred_terminal_recall": winner["terminal"]["recall"],
                    "dispreferred_terminal_recall": loser["terminal"]["recall"],
                    "preferred_outcome_utility": (1.0 if winner["terminal"]["complete"] else 0.0)
                        + winner["terminal"]["recall"],
                    "dispreferred_outcome_utility": (1.0 if loser["terminal"]["complete"] else 0.0)
                        + loser["terminal"]["recall"],
                    "preferred_terminal_ids": winner["terminal"]["selected_ids"],
                    "dispreferred_terminal_ids": loser["terminal"]["selected_ids"],
                    "retrieval_budget": 5, "remaining_after_forced_action": remaining,
                    "beam_width": args.beam_width, "branch_k": args.branch_k,
                    "candidate_strategy": ("rrf48_plus_global_rrf_ranked_out_neighbors"
                                           if args.expansion_k else "fixed_rrf_top48"),
                    "label_source": "strict bounded-beam terminal complete-then-recall comparison",
                }
                preferences.append(preference); depth_counts[len(selected)] += 1
            if losers: counts["states_with_strict_preference"] += 1
            else: skipped["all_compared_actions_tied"] += 1
            counts["states"] += 1
            counts["nonempty_states"] += bool(selected)
            counts["zero_gold_nonempty_states"] += bool(selected) and not (set(selected) & gold)
            counts["partial_gold_states"] += bool(set(selected) & gold) and not gold <= set(selected)
            counts["states_with_visible_gold"] += bool(visible_gold)
            query_trace.append({"step": step + 1, "selected_prefix": list(selected),
                                "candidates": candidates, "model_action": chosen,
                                "visible_gold_ids": visible_gold, "compared_outcomes": outcomes})
            selected.append(chosen)
        trajectories.append({"draft_id": record["draft_id"], "gold_ids": sorted(gold),
                             "final_selected_ids": selected, "steps": query_trace})
        counts["questions"] += 1
        if any(step["compared_outcomes"] for step in query_trace):
            counts["questions_with_compared_actions"] += 1
        if (query_index_value + 1) % 50 == 0:
            print(json.dumps({"queries": query_index_value + 1, "preferences": len(preferences)}), flush=True)

    write_jsonl(args.output / "trajectory_preferences.jsonl", preferences)
    write_jsonl(args.output / "train_model_trajectories.jsonl", trajectories)
    report = {"status": "complete", "training_only": True,
              "candidate_strategy": ("rrf48_plus_global_rrf_ranked_out_neighbors"
                                     if args.expansion_k else "fixed_rrf_top48"),
              "expansion_k": args.expansion_k, "output_budget": 5,
              "beam_width": args.beam_width, "branch_k": args.branch_k, "action_k": args.action_k,
              "base_only_equivalent_fast_path": base_only_policy,
              "counts": dict(counts), "preference_pairs": len(preferences),
              "preference_states_by_depth": dict(sorted(depth_counts.items())),
              "skipped": dict(skipped), "gold_usage": "terminal offline evaluation only",
              "checkpoint_selected_epoch": payload.get("metadata", {}).get("selected_epoch"),
              "input_hashes": {"train": sha(args.data / "train.jsonl"),
                  "checkpoint": sha(args.checkpoint), "graph": sha(args.graph),
                  "node_vectors": sha(args.node_vectors), "query_vectors": sha(args.query_vectors)}}
    (args.output / "trajectory_preference_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
