#!/usr/bin/env python3
"""Train/evaluate the PDF-v3 residual DynamicEdge ranker on fixed RRF candidates."""
from __future__ import annotations

import argparse
import copy
from collections import Counter, defaultdict
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import random
import re
import sys

import numpy as np
import torch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from checkpoint import load_checkpoint, save_checkpoint  # noqa: E402
from hybrid_retrieval import BM25, HybridRanking, rank_hybrid  # noqa: E402
from model import DynamicEdgeConfig, DynamicEdgeRanker  # noqa: E402
from route_graph import RouteGraph  # noqa: E402
from train_gold_frozen_ranker import (  # noqa: E402
    Corpus, Sample, _gradient_norm, _parameter_deltas, _parameter_snapshot,
    forward_state, rows, sha, split_documents, state_loss,
)


@dataclass(frozen=True)
class QueryRetrieval:
    dense: torch.Tensor
    hybrid: HybridRanking


def dump_json(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def make_corpus(records, canonical_rows, retrieval_by_id, node_matrix, canonical_index, graph_path):
    documents = split_documents(records)
    selected_rows = [index for index, row in enumerate(canonical_rows)
                     if row["document_id"] in documents]
    ids = [canonical_rows[index]["canonical_node_id"] for index in selected_rows]
    metadata = {
        canonical_rows[index]["canonical_node_id"]: {
            "doc": canonical_rows[index]["document_id"],
            "page": canonical_rows[index]["page_number"],
            "text": (canonical_rows[index].get("content_text") or "").strip(),
            "retrieval_text": retrieval_by_id[canonical_rows[index]["canonical_node_id"]],
            "modality": canonical_rows[index].get("modality", canonical_rows[index].get("node_type")),
        } for index in selected_rows
    }
    allowed = set(ids)
    def retained():
        with graph_path.open(encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    edge = json.loads(line)
                    if edge["source_id"] in allowed and edge["target_id"] in allowed:
                        yield edge
    vectors = torch.from_numpy(np.asarray(
        node_matrix[[canonical_index[node] for node in ids]], dtype=np.float32).copy())
    return Corpus(ids, metadata, vectors, RouteGraph(retained())), documents


def precompute_retrieval(records, queries, corpus):
    bm25 = BM25([corpus.node_meta[node]["retrieval_text"] for node in corpus.node_ids])
    result = []
    for number, (record, query) in enumerate(zip(records, queries), 1):
        dense = corpus.vectors @ query
        hybrid = rank_hybrid(dense.numpy(), bm25.score(record["question"]))
        result.append(QueryRetrieval(dense, hybrid))
        if number % 250 == 0:
            print(json.dumps({"retrieval_precomputed": number, "total": len(records)}), flush=True)
    return result


def fixed_candidates(corpus, retrieval, selected, initial_k):
    selected_set = set(selected)
    return [corpus.node_ids[index] for index in retrieval.hybrid.order[:initial_k]
            if corpus.node_ids[index] not in selected_set]


def policy_candidates(corpus, retrieval, selected, initial_k, expansion_k=0):
    initial = fixed_candidates(corpus, retrieval, selected, initial_k)
    if expansion_k <= 0 or not selected:
        return initial
    initial_pool = {corpus.node_ids[index] for index in retrieval.hybrid.order[:initial_k]}
    excluded = initial_pool | set(selected)
    neighbors = {target for source in selected for target in corpus.graph.targets(source)
                 if target in corpus.index and target not in excluded}
    ranked = sorted(neighbors, key=lambda node: (int(retrieval.hybrid.ranks[corpus.index[node]]), node))
    return initial + ranked[:expansion_k]


def preference_samples(records, corpus, retrievals, preference_path, initial_k, output_k,
                       expansion_k=0):
    by_query = defaultdict(list)
    for line_number, row in enumerate(rows(preference_path), 1):
        selected = tuple(sorted(row["selected_ids"]))
        preferred, dispreferred = row["preferred_candidate_id"], row["dispreferred_candidate_id"]
        high = row.get("preferred_outcome_utility", row.get("preferred_terminal_recall"))
        low = row.get("dispreferred_outcome_utility", row.get("dispreferred_terminal_recall"))
        if not isinstance(high, (int, float)) or not isinstance(low, (int, float)) or high <= low:
            raise ValueError(f"{preference_path}:{line_number}: preference is not strict")
        by_query[row["draft_id"]].append((selected, preferred, dispreferred))
    groups, counts = {}, Counter()
    for index, record in enumerate(records):
        samples = []
        pool = {corpus.node_ids[position] for position in retrievals[index].hybrid.order[:initial_k]}
        usable_by_state = defaultdict(list)
        for selected, preferred, dispreferred in by_query.get(record["draft_id"], ()):
            counts["pairs_total"] += 1
            if len(selected) >= output_k or not set(selected) <= pool:
                counts["pairs_unreachable_prefix"] += 1
                continue
            candidates = tuple(policy_candidates(corpus, retrievals[index], selected,
                                                 initial_k, expansion_k))
            if preferred not in candidates or dispreferred not in candidates:
                counts["pairs_endpoint_not_in_fixed_pool"] += 1
                continue
            pair = (candidates.index(preferred), candidates.index(dispreferred))
            if pair not in usable_by_state[selected]:
                usable_by_state[selected].append(pair)
            counts["pairs_usable"] += 1
            counts[f"states_depth_{len(selected)}"] += 1
            counts["zero_gold_nonempty_prefixes"] += bool(selected) and not (
                set(selected) & set(record["target_node_ids"])
            )
        for selected, pairs in usable_by_state.items():
            candidates = tuple(policy_candidates(corpus, retrievals[index], selected,
                                                 initial_k, expansion_k))
            samples.append(Sample(selected, candidates, tuple(None for _ in candidates), (),
                                  tuple(pairs)))
            counts["usable_states"] += 1
        if samples:
            groups[index] = samples
    counts["questions_with_supervision"] = len(groups)
    counts["questions_total"] = len(records)
    return groups, dict(counts)


@torch.inference_mode()
def rollout(model, record, query, corpus, retrieval, initial_k, output_k, device, expansion_k=0):
    selected, trace = [], []
    gold = set(record["target_node_ids"])
    for step in range(output_k):
        candidates = policy_candidates(corpus, retrieval, selected, initial_k, expansion_k)
        if not candidates:
            break
        result = forward_state(
            model, query, selected, candidates, corpus, retrieval.dense, device,
            return_diagnostics=True, base_scores=retrieval.hybrid.base_scores)
        scores = result["scores"][0]
        chosen_position = int(scores.argmax().item())
        chosen = candidates[chosen_position]
        initial_pool = {corpus.node_ids[index] for index in retrieval.hybrid.order[:initial_k]}
        trace.append({
            "step": step + 1, "selected_prefix": list(selected), "chosen_id": chosen,
            "chosen_is_gold": chosen in gold, "candidate_count": len(candidates),
            "expanded_candidate_count": sum(node not in initial_pool for node in candidates),
            "chosen_outside_initial_pool": chosen not in initial_pool,
            "gold_candidates": [node for node in candidates if node in gold],
            "expanded_gold_candidates": [node for node in candidates
                                         if node in gold and node not in initial_pool],
            "score": float(scores[chosen_position].item()),
            "base_score": float(result["base_score"][0, chosen_position].item()),
            "delta_score": float(result["delta_score"][0, chosen_position].item()),
            "route_updates": result["work_counts"]["route_updates"],
        })
        selected.append(chosen)
    return selected, trace


def is_locator(record):
    question = record["question"]
    return bool(re.search(r"\bpage\s+\d+\b", question, re.I)
                and ('“' in question or '"' in question or "'" in question))


@torch.inference_mode()
def evaluate(model, records, queries, corpus, retrievals, initial_k, output_k, device,
             prediction_path=None, expansion_k=0):
    model.eval()
    counters = Counter(); recall = 0.0; rows_out = []
    high_count_recall = locator_recall = nonlocator_recall = 0.0
    for record, query, retrieval in zip(records, queries, retrievals):
        selected, trace = rollout(model, record, query, corpus, retrieval,
                                  initial_k, output_k, device, expansion_k)
        gold, chosen = set(record["target_node_ids"]), set(selected)
        fraction = len(gold & chosen) / len(gold)
        complete = gold <= chosen
        recall += fraction; counters["complete"] += complete
        counters["initial_pool_complete"] += gold <= {
            corpus.node_ids[index] for index in retrieval.hybrid.order[:initial_k]}
        if len(gold) >= 3:
            counters["high_count_queries"] += 1; counters["high_count_complete"] += complete
            high_count_recall += fraction
        locator = is_locator(record)
        counters["locator_queries" if locator else "nonlocator_queries"] += 1
        counters["locator_complete" if locator else "nonlocator_complete"] += complete
        if locator: locator_recall += fraction
        else: nonlocator_recall += fraction
        if trace and not trace[0]["chosen_is_gold"]:
            counters["first_step_miss"] += 1
            counters["first_miss_final_any"] += bool(gold & chosen)
            counters["first_miss_final_complete"] += complete
            if len(trace) > 1 and trace[1]["gold_candidates"]:
                counters["second_step_gold_visible_after_miss"] += 1
                counters["second_step_selected_gold"] += trace[1]["chosen_is_gold"]
        counters["candidate_steps"] += len(trace)
        counters["candidate_count_sum"] += sum(item["candidate_count"] for item in trace)
        counters["expanded_candidate_count_sum"] += sum(item["expanded_candidate_count"] for item in trace)
        counters["steps_with_expanded_gold_visible"] += sum(
            bool(item["expanded_gold_candidates"]) for item in trace)
        counters["unique_expanded_gold_visible"] += len({node for item in trace
            for node in item["expanded_gold_candidates"]})
        outside_positions = [i for i, item in enumerate(trace) if item["chosen_outside_initial_pool"]]
        counters["outside_initial_pool_selected"] += len(outside_positions)
        counters["outside_initial_pool_direct_gold"] += sum(trace[i]["chosen_is_gold"] for i in outside_positions)
        if outside_positions:
            first_outside = min(outside_positions)
            counters["gold_selected_after_first_outside"] += sum(
                item["chosen_is_gold"] for item in trace[first_outside + 1:])
        rows_out.append({"draft_id": record["draft_id"], "question": record["question"],
                         "gold_ids": sorted(gold), "selected_ids": selected,
                         "complete": complete, "node_recall": fraction, "trace": trace})
    metrics = {
        "queries": len(records), "macro_node_recall_at_5": recall / len(records),
        "complete_hits": counters["complete"], "complete_rate": counters["complete"] / len(records),
        "initial_rrf48_complete_coverage": [counters["initial_pool_complete"], len(records)],
        "evidence_count_3_to_5": {"queries": counters["high_count_queries"],
            "macro_node_recall_at_5": high_count_recall / max(1, counters["high_count_queries"]),
            "complete_hits": counters["high_count_complete"]},
        "explicit_title_page_locator": {"queries": counters["locator_queries"],
            "macro_node_recall_at_5": locator_recall / max(1, counters["locator_queries"]),
            "complete_hits": counters["locator_complete"]},
        "other_queries": {"queries": counters["nonlocator_queries"],
            "macro_node_recall_at_5": nonlocator_recall / max(1, counters["nonlocator_queries"]),
            "complete_hits": counters["nonlocator_complete"]},
        "after_first_step_miss": {"queries": counters["first_step_miss"],
            "final_any_gold": counters["first_miss_final_any"],
            "final_complete": counters["first_miss_final_complete"]},
        "second_step_gold_visible_after_first_miss": {
            "queries": counters["second_step_gold_visible_after_miss"],
            "selected_gold_now": counters["second_step_selected_gold"]},
        "average_candidates_per_step": counters["candidate_count_sum"] / max(1, counters["candidate_steps"]),
        "expansion": {"per_step_limit": expansion_k,
            "average_expanded_candidates_per_step": counters["expanded_candidate_count_sum"] / max(1, counters["candidate_steps"]),
            "steps_with_expanded_gold_visible": counters["steps_with_expanded_gold_visible"],
            "expanded_gold_visibility_sum_per_query": counters["unique_expanded_gold_visible"],
            "outside_initial_pool_selected": counters["outside_initial_pool_selected"],
            "outside_initial_pool_direct_gold": counters["outside_initial_pool_direct_gold"],
            "gold_selected_after_first_outside": counters["gold_selected_after_first_outside"]},
    }
    if prediction_path is not None:
        with prediction_path.open("w", encoding="utf-8") as handle:
            for row in rows_out:
                handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
    return metrics, rows_out


def train(model, groups, records, queries, corpus, retrievals, epochs, device, seed,
          validation_callback, epoch_zero_metrics, learning_rate):
    optimizer = torch.optim.AdamW(model.parameters(), lr=learning_rate, weight_decay=.01)
    rng = random.Random(seed); order = list(groups)
    history = [{"epoch": 0, "loss": None, "optimizer_steps": 0,
                "validation": epoch_zero_metrics}]
    best = {"key": (epoch_zero_metrics["complete_hits"],
                    epoch_zero_metrics["macro_node_recall_at_5"]),
            "epoch": 0, "model_state": copy.deepcopy(model.state_dict()),
            "metrics": dict(epoch_zero_metrics)}
    for epoch in range(1, epochs + 1):
        model.train(); rng.shuffle(order); total = 0.0
        gradients = Counter(); nonzero = Counter()
        for query_index in order:
            optimizer.zero_grad(set_to_none=True)
            query = queries[query_index]
            samples = groups[query_index]
            for sample in samples:
                result = forward_state(
                    model, query, sample.selected, sample.candidates, corpus,
                    retrievals[query_index].dense, device,
                    base_scores=retrievals[query_index].hybrid.base_scores)
                loss = state_loss(result["scores"], sample.gains,
                                  preference_pairs=sample.preference_pairs) / len(samples)
                loss.backward(); total += float(loss.detach())
            measured = {
                "edge_base": _gradient_norm(model, ("edge_base",)),
                "edge_update": _gradient_norm(model, ("edge_update", "state_to_edge")),
                "state_encoder": _gradient_norm(model, ("state_mlp", "state_norm", "empty_state")),
                "delta_head": _gradient_norm(model, ("rank_mlp",)),
            }
            for name, value in measured.items():
                gradients[name] += value; nonzero[name] += value > 0
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0, error_if_nonfinite=True)
            optimizer.step()
        validation = validation_callback(model, epoch)
        row = {"epoch": epoch, "loss": total / len(order), "optimizer_steps": len(order),
               "nonzero_gradient_steps": dict(nonzero),
               "mean_preclip_gradient_norm": {name: gradients[name] / len(order)
                                                for name in measured},
               "validation": validation}
        key = (validation["complete_hits"], validation["macro_node_recall_at_5"])
        if key > best["key"]:
            best = {"key": key, "epoch": epoch,
                    "model_state": copy.deepcopy(model.state_dict()), "metrics": dict(validation)}
        history.append(row); print(json.dumps(row), flush=True)
    return optimizer, history, best


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--canonical", type=Path, required=True)
    parser.add_argument("--retrieval-views", type=Path, required=True)
    parser.add_argument("--query-views", type=Path, required=True)
    parser.add_argument("--node-vectors", type=Path, required=True)
    parser.add_argument("--query-vectors", type=Path, required=True)
    parser.add_argument("--graph", type=Path, required=True)
    parser.add_argument("--preferences", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--epochs", type=int, default=3)
    parser.add_argument("--learning-rate", type=float, default=2e-4)
    parser.add_argument("--residual-delta-max", type=float,
                        help="use delta=max*tanh(raw); omit for the unbounded ablation")
    parser.add_argument("--initial-k", type=int, default=48)
    parser.add_argument("--expansion-k", type=int, default=0)
    parser.add_argument("--seed", type=int, default=20261208)
    parser.add_argument("--init-checkpoint", type=Path)
    parser.add_argument("--device", default="cuda" if torch.cuda.is_available() else "cpu")
    parser.add_argument("--audit-only", action="store_true")
    parser.add_argument("--max-supervised-queries", type=int,
                        help="deterministic training smoke limit; retrieval/validation remain full")
    args = parser.parse_args()
    if args.output.exists(): parser.error(f"output already exists: {args.output}")
    args.output.mkdir(parents=True)

    train_records, validation_records = rows(args.data / "train.jsonl"), rows(args.data / "validation.jsonl")
    canonical_rows, retrieval_views, query_views = rows(args.canonical), rows(args.retrieval_views), rows(args.query_views)
    if [row["canonical_node_id"] for row in canonical_rows] != [row["node_id"] for row in retrieval_views]:
        raise ValueError("canonical/retrieval view row order mismatch")
    retrieval_by_id = {row["node_id"]: row["retrieval_text"] for row in retrieval_views}
    canonical_index = {row["canonical_node_id"]: index for index, row in enumerate(canonical_rows)}
    query_index = {row["node_id"]: index for index, row in enumerate(query_views)}
    node_matrix = np.load(args.node_vectors, mmap_mode="r", allow_pickle=False)
    query_matrix = np.load(args.query_vectors, mmap_mode="r", allow_pickle=False)
    train_corpus, train_docs = make_corpus(train_records, canonical_rows, retrieval_by_id,
                                            node_matrix, canonical_index, args.graph)
    validation_corpus, validation_docs = make_corpus(validation_records, canonical_rows, retrieval_by_id,
                                                      node_matrix, canonical_index, args.graph)
    if train_docs & validation_docs: raise ValueError("train/validation document leakage")
    train_queries = torch.from_numpy(np.asarray(query_matrix[
        [query_index[row["draft_id"]] for row in train_records]], dtype=np.float32).copy())
    validation_queries = torch.from_numpy(np.asarray(query_matrix[
        [query_index[row["draft_id"]] for row in validation_records]], dtype=np.float32).copy())
    train_retrieval = precompute_retrieval(train_records, train_queries, train_corpus)
    validation_retrieval = precompute_retrieval(validation_records, validation_queries, validation_corpus)
    groups, supervision = preference_samples(train_records, train_corpus, train_retrieval,
                                               args.preferences, args.initial_k, 5, args.expansion_k)
    if args.max_supervised_queries is not None:
        if args.max_supervised_queries < 1:
            parser.error("--max-supervised-queries must be positive")
        retained = sorted(groups)[:args.max_supervised_queries]
        groups = {index: groups[index] for index in retained}
        supervision["training_smoke_query_limit"] = args.max_supervised_queries
        supervision["training_smoke_queries_retained"] = len(groups)
    dump_json(args.output / "supervision_audit.json", supervision)
    if args.audit_only:
        print(json.dumps(supervision)); return

    torch.manual_seed(args.seed)
    if args.init_checkpoint:
        model, init_payload = load_checkpoint(args.init_checkpoint, map_location=args.device)
        if model.config.scoring_mode != "residual":
            parser.error("--init-checkpoint must use residual scoring")
        model = model.to(args.device)
    else:
        init_payload = None
        model = DynamicEdgeRanker(config=DynamicEdgeConfig(
            input_dim=train_corpus.vectors.shape[1], dim=128, hidden=256, dropout=.1,
            output_k=5, scoring_mode="residual", base_score_formula="global_log_rrf_rank_v1",
            residual_delta_mode=("bounded_tanh" if args.residual_delta_max is not None
                                 else "unbounded"),
            residual_delta_scale=(args.residual_delta_max if args.residual_delta_max is not None
                                  else 1.0),
        )).to(args.device)
    parameters_before = _parameter_snapshot(model)
    epoch_zero, epoch_zero_rows = evaluate(model, validation_records, validation_queries,
        validation_corpus, validation_retrieval, args.initial_k, 5, args.device,
        args.output / "validation_epoch_000.jsonl", expansion_k=args.expansion_k)
    pure_rrf = [[validation_corpus.node_ids[index] for index in retrieval.hybrid.order[:5]]
                for retrieval in validation_retrieval]
    mismatches = sum(row["selected_ids"] != expected
                     for row, expected in zip(epoch_zero_rows, pure_rrf))
    if mismatches and not args.init_checkpoint:
        raise RuntimeError(f"epoch-zero residual model differs from pure RRF on {mismatches} queries")
    epoch_zero["pure_rrf_selected_id_mismatches"] = mismatches

    def validate(current_model, epoch):
        metrics, _ = evaluate(current_model, validation_records, validation_queries,
            validation_corpus, validation_retrieval, args.initial_k, 5, args.device,
            args.output / f"validation_epoch_{epoch:03d}.jsonl", expansion_k=args.expansion_k)
        return metrics
    optimizer, history, best = train(model, groups, train_records, train_queries, train_corpus,
                                     train_retrieval, args.epochs, args.device, args.seed,
                                     validate, epoch_zero, args.learning_rate)
    model.load_state_dict(best["model_state"], strict=True)
    final_metrics, _ = evaluate(model, validation_records, validation_queries, validation_corpus,
        validation_retrieval, args.initial_k, 5, args.device,
        args.output / "validation_selected.jsonl", expansion_k=args.expansion_k)
    metadata = {
        "encoder_hash": sha(args.node_vectors), "graph_hash": sha(args.graph),
        "data_hash": sha(args.data / "train.jsonl"), "random_seed": args.seed,
        "preference_hash": sha(args.preferences),
        "candidate_strategy": ("rrf48_plus_global_rrf_ranked_out_neighbors"
                               if args.expansion_k else "fixed_rrf_top48"),
        "base_retrieval": "dense_qwen3_0_6b_plus_exact_bm25_equal_rrf_k60",
        "base_score_formula": "1-log(global_rrf_rank)/log(split_corpus_size)",
        "initial_k": args.initial_k, "expansion_k": args.expansion_k,
        "output_k": 5, "selected_epoch": best["epoch"],
        "learning_rate": args.learning_rate,
        "residual_delta_mode": model.config.residual_delta_mode,
        "residual_delta_scale": model.config.residual_delta_scale,
        "init_checkpoint": str(args.init_checkpoint) if args.init_checkpoint else None,
        "validation_only_during_development": True,
    }
    save_checkpoint(args.output / "final_checkpoint.pt", model, metadata=metadata, optimizer=optimizer)
    replay, _ = load_checkpoint(args.output / "final_checkpoint.pt", map_location=args.device)
    replay = replay.to(args.device).eval()
    replay_metrics, replay_rows = evaluate(replay, validation_records, validation_queries,
        validation_corpus, validation_retrieval, args.initial_k, 5, args.device,
        expansion_k=args.expansion_k)
    if replay_metrics != final_metrics:
        raise RuntimeError("strict checkpoint reload did not reproduce validation metrics")
    selected_ids = [row["selected_ids"] for row in replay_rows]
    saved_ids = [json.loads(line)["selected_ids"] for line in
                 (args.output / "validation_selected.jsonl").open(encoding="utf-8") if line.strip()]
    if selected_ids != saved_ids:
        raise RuntimeError("strict checkpoint reload did not reproduce selected_ids")
    report = {"status": "complete", "experiment": "B_fixed_rrf48_residual_reference_preferences",
              "train_queries": len(train_records), "validation_queries": len(validation_records),
              "train_nodes": len(train_corpus.node_ids), "validation_nodes": len(validation_corpus.node_ids),
              "supervision": supervision, "epoch_zero": epoch_zero, "history": history,
              "selected_epoch": best["epoch"], "selected_validation": final_metrics,
              "parameter_change_l2": _parameter_deltas(parameters_before, model),
              "checkpoint_strict_replay": True, "test_evaluated": False, "metadata": metadata}
    dump_json(args.output / "training_report.json", report)
    print(json.dumps(report, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
