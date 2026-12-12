"""Fit symmetric pair heads on a shared frozen endpoint cache."""
from __future__ import annotations

import argparse
import json
import math
import random
import shlex
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

import torch

import edge1_pair_experiment as edge
from edge1_endpoint_heads import EndpointPairHead
from edge1_pair_features import PairFeatureIndex


POOL = 24
EPOCHS = 3
NEGATIVES = 8
ACCUMULATION = 8
CANDIDATES = edge.SPLIT / "edge1_lora_20261209_v1/prepared/train_candidates.jsonl"
BANK = edge.SPLIT / "edge1_hard_negative_bank_v2/train_negative_bank.jsonl"
VIEWS = edge.STAGE1 / "inputs/retrieval_views.jsonl"


def load_cache(cache_dir, packets):
    manifest = json.loads((cache_dir / "manifest.json").read_text())
    if (manifest["format"], manifest["pool_size"], manifest["dtype"]) != (
            "edge1_endpoint_cache_v1", POOL, "bfloat16"):
        raise ValueError("Incompatible endpoint cache format, pool size, or dtype")
    hidden_size = manifest["hidden_size"]
    if not isinstance(hidden_size, int) or hidden_size <= 0:
        raise ValueError("Invalid cached hidden dimension")
    for path in (CANDIDATES, edge.SPLIT / "validation.jsonl", edge.VALIDATION_BGE, VIEWS):
        if edge.sha256(path) != manifest["input_sha256"][path.name]:
            raise ValueError(f"{path}: input SHA-256 differs from the endpoint cache")
    caches = {}
    for split, rows in packets.items():
        path = cache_dir / f"{split}.pt"
        if edge.sha256(path) != manifest["outputs_sha256"][path.name]:
            raise ValueError(f"{path}: cache SHA-256 mismatch")
        cache = torch.load(path, map_location="cpu", weights_only=True)
        if set(cache) != {p["draft_id"] for p in rows} or len(cache) != manifest["counts"][split]:
            raise ValueError(f"{path}: question IDs or manifest count mismatch")
        for packet in rows:
            row = cache[packet["draft_id"]]
            hidden = row["hidden"]
            if (row["ids"] != edge.pool_ids(packet, POOL) or len(set(row["ids"])) != POOL
                    or hidden.dtype != torch.bfloat16 or hidden.shape != (POOL, hidden_size)
                    or not torch.isfinite(hidden).all().item()):
                raise ValueError(f"{path}: corrupt or stale endpoints for {packet['draft_id']}")
        caches[split] = cache
    return manifest, caches


def base_scores(pairs, logits, device):
    return torch.tensor([logits[a] + logits[b] for a, b in pairs], dtype=torch.float32, device=device)


@dataclass
class ValidationQuestion:
    packet: dict
    pairs: list
    base: torch.Tensor
    legal: tuple
    gold_index: int | None
    matched_wrong: tuple


def validation_questions(packets, edges, structure, device):
    questions = []
    for packet in packets:
        pairs = edge.enumerate_pairs(packet, POOL)
        gold = edge.canonical_pair(*packet["gold_ids"])
        gi = pairs.index(gold) if gold in pairs else None
        matched_wrong = ()
        if gi is not None:
            features = structure.batch(pairs, "cpu")
            matches = (features == features[gi]).all(dim=1).tolist()
            matched_wrong = tuple(i for i, pair in enumerate(pairs)
                                  if matches[i] and len(set(gold).intersection(pair)) == 1)
        questions.append(ValidationQuestion(
            packet, pairs, base_scores(pairs, edge.base_logit_map(packet), device),
            tuple(pair in edges for pair in pairs), gi, matched_wrong))
    return questions


def prediction_row(question, corrections, scores):
    pairs, gold_i = question.pairs, question.gold_index
    ranked = sorted(range(len(pairs)), key=lambda i: (-scores[i], pairs[i]))
    gold_rank = ranked.index(gold_i) + 1 if gold_i is not None else None
    edge_i = next((i for i in ranked if question.legal[i]), None)
    wrong_i = next(i for i in ranked if i != gold_i)
    gold_score = scores[gold_i] if gold_i is not None else None
    competitors = question.matched_wrong
    hardest = min(competitors, key=lambda i: (-scores[i], pairs[i])) if competitors else None
    margin = gold_score - scores[hardest] if hardest is not None else None
    base = question.base.tolist()
    return {
        "draft_id": question.packet["draft_id"], "gold_ids": question.packet["gold_ids"],
        "open_selected_ids": pairs[ranked[0]],
        "edge_selected_ids": pairs[edge_i] if edge_i is not None else [],
        "open_score": scores[ranked[0]], "pairs_scored": len(pairs),
        "gold_pair_rank": gold_rank, "gold_pair_score": gold_score,
        "highest_wrong_pair": pairs[wrong_i], "highest_wrong_score": scores[wrong_i],
        "gold_minus_highest_wrong": gold_score - scores[wrong_i] if gold_i is not None else None,
        "same_structure_competitors": len(competitors),
        "same_structure_highest_wrong_pair": pairs[hardest] if hardest is not None else None,
        "same_structure_gold_margin": margin,
        "pair_scores": [
            {"ids": pairs[i], "rank": rank, "base_score": base[i],
             "correction_score": corrections[i], "total_score": scores[i],
             "is_gold": i == gold_i, "is_direct_edge": question.legal[i]}
            for rank, i in enumerate(ranked, 1)],
    }


@torch.no_grad()
def evaluate(head, questions, cache, edges, device, destination, best_at_zero=None):
    head.eval()
    ij = torch.triu_indices(POOL, POOL, offset=1, device=device)
    open_predictions, legal_predictions, exact = {}, {}, set()
    probe = dict(questions=0, comparisons=0, strict_wins=0, ties=0, losses=0)
    correction_count = 0
    absolute_sum = square_sum = max_abs = 0.0

    def rows():
        nonlocal correction_count, absolute_sum, square_sum, max_abs
        for question in questions:
            qid = question.packet["draft_id"]
            z = head.project(cache[qid]["hidden"].to(device))
            delta = head.combine(z[ij[0]], z[ij[1]])
            total = question.base + delta
            if not torch.isfinite(total).all().item():
                raise ValueError(f"Nonfinite validation score for {qid}")
            corrections = delta.tolist()
            row = prediction_row(question, corrections, total.tolist())
            open_predictions[qid] = row["open_selected_ids"]
            legal_predictions[qid] = row["edge_selected_ids"] or None
            if row["gold_pair_rank"] == 1:
                exact.add(qid)
            margin = row["same_structure_gold_margin"]
            if margin is not None:
                probe["questions"] += 1
                probe["comparisons"] += row["same_structure_competitors"]
                probe["strict_wins" if margin > 0 else "losses" if margin < 0 else "ties"] += 1
            correction_count += len(corrections)
            absolute_sum += sum(abs(v) for v in corrections)
            square_sum += sum(v * v for v in corrections)
            max_abs = max(max_abs, max(abs(v) for v in corrections))
            yield row

    edge.write_jsonl_atomic(destination, rows())
    packets = [q.packet for q in questions]
    open_metrics = edge.evaluate_predictions(packets, open_predictions, edges, POOL)
    legal_metrics = edge.evaluate_predictions(packets, legal_predictions, edges, POOL)
    open_metrics.pop("rows")
    legal_metrics.pop("rows")
    baseline = exact if best_at_zero is None else best_at_zero
    open_metrics["relative_to_epoch0_base"] = {
        "base_exact": len(baseline), "model_exact": len(exact),
        "gained_exact_ids": sorted(exact - baseline), "lost_exact_ids": sorted(baseline - exact)}
    return {"open": open_metrics, "edge_constrained": legal_metrics, "same_structure": probe,
            "correction": {"pairs": correction_count, "mean_abs": absolute_sum / correction_count,
                           "rms": math.sqrt(square_sum / correction_count), "max_abs": max_abs}}, exact


def train_epoch(head, optimizer, examples, cache, schedules, epoch, device, output, seed):
    random.Random(seed + epoch).shuffle(examples)
    draw_path = output / f"train_negative_draw_epoch_{epoch:03d}.jsonl"
    edge.write_jsonl_atomic(draw_path, (
        {"draft_id": p["draft_id"], "gold_ids": edge.canonical_pair(*p["gold_ids"]),
         "negatives": [asdict(n) for n in schedules[p["draft_id"]][epoch - 1]]}
        for p in examples))
    head.train()
    optimizer.zero_grad(set_to_none=True)
    losses, updates = [], 0
    for index, packet in enumerate(examples, 1):
        qid = packet["draft_id"]
        draw = schedules[qid][epoch - 1]
        pairs = [edge.canonical_pair(*packet["gold_ids"])] + [n.pair for n in draw]
        row = cache[qid]
        node_index = {node: i for i, node in enumerate(row["ids"])}
        ij = torch.tensor([(node_index[a], node_index[b]) for a, b in pairs], device=device)
        z = head.project(row["hidden"].to(device))
        delta = head.combine(z[ij[:, 0]], z[ij[:, 1]])
        total = base_scores(pairs, edge.base_logit_map(packet), device) + delta
        loss = edge.pair_set_loss(total, "listwise")
        if not torch.isfinite(loss).item():
            raise ValueError(f"Nonfinite training loss for {qid}")
        (loss / ACCUMULATION).backward()
        losses.append(loss.item())
        if index % ACCUMULATION == 0 or index == len(examples):
            torch.nn.utils.clip_grad_norm_(head.parameters(), 1.0, error_if_nonfinite=True)
            optimizer.step()
            optimizer.zero_grad(set_to_none=True)
            updates += 1
    return {"mean_question_loss": sum(losses) / len(losses), "optimizer_steps": updates,
            "negative_draw_sha256": edge.sha256(draw_path)}


def checkpoint(path, head, epoch, config):
    state = {k: v.detach().cpu() for k, v in head.state_dict().items()}
    tmp = path.with_suffix(".pt.tmp")
    torch.save({"format": "edge1_endpoint_head_v1", "head": head.mode,
                "epoch": epoch, "config": config, "state_dict": state}, tmp)
    tmp.replace(path)


def run(args):
    device = torch.device(args.device)
    random.seed(args.seed)
    torch.manual_seed(args.seed)
    bank_args = argparse.Namespace(candidates=CANDIDATES, negative_bank=BANK, negative_manifest=None,
                                   pool_size=POOL, negatives=NEGATIVES, epochs=EPOCHS, seed=args.seed)
    train_packets = edge.read_jsonl(CANDIDATES)
    schedules, bank_metadata = edge.prepare_bank_draws(bank_args, train_packets)
    examples = [p for p in train_packets if p["draft_id"] in schedules]
    packets = edge.validation_packets()
    if (len(examples), len(packets)) != (369, 254):
        raise ValueError("Expected 369 eligible train and 254 validation questions")
    cache_manifest, cache = load_cache(args.cache, {"train": examples, "validation": packets})
    nodes = {n for p in packets for n in edge.pool_ids(p, POOL)}
    edges = edge.load_adjacency(nodes)
    structure = PairFeatureIndex(edge.read_jsonl(VIEWS))
    questions = validation_questions(packets, edges, structure, device)
    head = EndpointPairHead(cache_manifest["hidden_size"], args.head).to(device)
    optimizer = torch.optim.AdamW([{"params": head.projection.parameters(), "lr": 1e-4},
                                   {"params": [head.readout], "lr": 1e-2}], weight_decay=0.01)
    initial = {k: v.detach().clone() for k, v in head.state_dict().items()}
    args.output.mkdir(parents=True, exist_ok=True)
    if any(args.output.iterdir()):
        raise FileExistsError(f"Use an empty output directory: {args.output}")
    config = {"head": args.head, "hidden_size": cache_manifest["hidden_size"], "width": head.width,
              "seed": args.seed, "epochs": EPOCHS, "pool_size": POOL, "negatives": NEGATIVES,
              "gradient_accumulation": ACCUMULATION, "clip_grad_norm": 1.0,
              "optimizer": "AdamW", "weight_decay": 0.01, "loss_type": "listwise",
              "projection_lr": 1e-4, "readout_lr": 1e-2, "effective_questions": len(examples),
              "device": str(device), "torch": str(torch.__version__), "cache": str(args.cache.resolve()),
              "cache_manifest_sha256": edge.sha256(args.cache / "manifest.json"),
              "structure_metadata_sha256": structure.metadata_sha256, **bank_metadata,
              "command": shlex.join([sys.executable, str(Path(__file__).resolve()), "--head", args.head,
                                     "--cache", str(args.cache.resolve()), "--output", str(args.output.resolve()),
                                     "--seed", str(args.seed), "--device", str(device)])}
    edge.write_json_atomic(args.output / "training_manifest.json", config)
    baseline = None
    history = []
    best_key, best_epoch = -1, None
    for epoch in range(EPOCHS + 1):
        log = train_epoch(head, optimizer, examples, cache["train"], schedules, epoch, device,
                          args.output, args.seed) if epoch else {}
        prefix = f"validation_epoch_{epoch:03d}"
        metrics, exact = evaluate(head, questions, cache["validation"], edges, device,
                                  args.output / f"{prefix}_predictions.jsonl", baseline)
        if epoch == 0:
            baseline = exact
            probe = metrics["same_structure"]
            observed = (len(exact), metrics["edge_constrained"]["edge_pair_exact"],
                        probe["questions"], probe["comparisons"], probe["strict_wins"], probe["ties"],
                        metrics["correction"]["max_abs"])
            if observed != (18, 9, 74, 486, 32, 0, 0):
                raise RuntimeError(f"Epoch-0 baseline mismatch: {observed}")
        edge.write_json_atomic(args.output / f"{prefix}.json", metrics)
        checkpoint(args.output / f"trained_epoch_{epoch:03d}_checkpoint.pt", head, epoch, config)
        if len(exact) > best_key:
            best_key, best_epoch = len(exact), epoch
            checkpoint(args.output / "best_checkpoint.pt", head, epoch, config)
        log.update({"epoch": epoch, "validation": metrics, "l2_change_from_initial": {
            k: (v - initial[k]).norm().item() for k, v in head.state_dict().items()}})
        history.append(log)
        print(f"epoch={epoch} open={len(exact)}/254 edge={metrics['edge_constrained']['edge_pair_exact']}/254 "
              f"same_structure={metrics['same_structure']['strict_wins']}/74", flush=True)
    edge.write_json_atomic(args.output / "training_report.json", {
        "best_epoch": best_epoch, "best_open_exact": best_key, "history": history, "config": config})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--head", choices=EndpointPairHead.modes, required=True)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--device", choices=("cpu", "cuda"), default="cpu")
    parser.add_argument("--seed", type=int, default=20261210)
    run(parser.parse_args())
