"""Edge-1 unordered evidence-pair experiment for PDF Dataset v3.

Commands are intentionally restartable and write atomically.  Gold labels are
used only to build offline pair preferences and to evaluate predictions; they
are never part of the model input or online candidate ranking.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import re
import time
from collections import defaultdict
from dataclasses import asdict, dataclass
from itertools import combinations
from pathlib import Path
from typing import Iterable, Sequence

import numpy as np
import torch
from torch import nn
from torch.nn import functional as F

from edge1_negative_bank import epoch_draws, training_pools, validate_bank

from edge1_pair_features import FEATURE_NAMES, PairFeatureIndex


ROOT = Path(__file__).resolve().parents[3]
PACKAGE = ROOT / "DynamicEdgeGraph/dynamic_retrieval"
SPLIT = PACKAGE / "runs/pdf_v3_no_bge_document_split_seed20261206_v2"
STAGE1 = ROOT / "DynamicEdgeGraph/stage1_candidate_pruning/outputs/pdf_dataset_v3_potential_edges_20261206"
MODEL_PATH = ROOT / "EvidenceNet/models/bge-reranker-v2-m3"
VALIDATION_BGE = SPLIT / "external_bge_reranker_validation_20261209_v1/validation_predictions.jsonl"
GRAPH_PATH = STAGE1 / "graph_no_bge/route_graph_directed.jsonl"


def read_jsonl(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def write_jsonl_atomic(path: Path, rows: Iterable[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    tmp.replace(path)


def write_json_atomic(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def canonical_pair(a: str, b: str) -> tuple[str, str]:
    if a == b:
        raise ValueError("An evidence pair must contain two distinct nodes")
    return tuple(sorted((a, b)))


def stable_score_order(ids: Sequence[str], scores: Sequence[float]) -> list[int]:
    """Descending score with the experiment's fixed node-ID tie-break."""
    return sorted(range(len(ids)), key=lambda i: (-float(scores[i]), ids[i]))


def load_adjacency(restrict: set[str] | None = None) -> set[tuple[str, str]]:
    edges: set[tuple[str, str]] = set()
    with GRAPH_PATH.open(encoding="utf-8") as handle:
        for line in handle:
            row = json.loads(line)
            a, b = row["source_id"], row["target_id"]
            if a != b and (restrict is None or (a in restrict and b in restrict)):
                edges.add(canonical_pair(a, b))
    return edges


def validation_packets(target_count: int | None = 2) -> list[dict]:
    qa = {row["draft_id"]: row for row in read_jsonl(SPLIT / "validation.jsonl")}
    packets = []
    for cached in read_jsonl(VALIDATION_BGE):
        row = qa[cached["draft_id"]]
        gold = sorted(set(row["target_node_ids"]))
        if target_count is not None and len(gold) != target_count:
            continue
        packets.append({
            "draft_id": row["draft_id"],
            "question": row["question"],
            "gold_ids": gold,
            "rrf_pool": cached["rrf_pool"],
            "base_logits": cached["raw_bge_logits_in_rrf_order"],
            "gold_documents": sorted({e["document_id"] for e in row["gold_evidence_draft"]}),
        })
    if target_count == 2:
        assert len(packets) == 254
    elif target_count is None:
        assert len(packets) == 382
    return packets


def pool_ids(packet: dict, size: int) -> list[str]:
    order = stable_score_order(packet["rrf_pool"], packet["base_logits"])
    return [packet["rrf_pool"][i] for i in order[:size]]


def base_logit_map(packet: dict) -> dict[str, float]:
    return {node: float(score) for node, score in zip(packet["rrf_pool"], packet["base_logits"])}


def enumerate_pairs(packet: dict, size: int) -> list[tuple[str, str]]:
    return [canonical_pair(a, b) for a, b in combinations(pool_ids(packet, size), 2)]


def select_base_pair(packet: dict, pairs: Sequence[tuple[str, str]]) -> tuple[str, str] | None:
    if not pairs:
        return None
    logits = base_logit_map(packet)
    return min(pairs, key=lambda p: (-(logits[p[0]] + logits[p[1]]), p))


def evaluate_predictions(packets: Sequence[dict], predictions: dict[str, tuple[str, str] | None],
                         edges: set[tuple[str, str]], pool_size: int) -> dict:
    open_hits = edge_hits = open_covered = edge_covered = 0
    same = {"queries": 0, "open_exact": 0, "edge_exact": 0}
    cross = {"queries": 0, "open_exact": 0, "edge_exact": 0}
    node_recalls, any_hits = [], 0
    rows = []
    for packet in packets:
        gold = canonical_pair(*packet["gold_ids"])
        pool = set(pool_ids(packet, pool_size))
        pred = predictions.get(packet["draft_id"])
        gold_open = set(gold).issubset(pool)
        gold_edge = gold_open and gold in edges
        exact = pred == gold
        pred_edge = pred in edges if pred else False
        node_hits = len(set(pred or ()) & set(gold))
        node_recalls.append(node_hits / len(gold))
        any_hits += int(node_hits > 0)
        open_covered += gold_open
        edge_covered += gold_edge
        open_hits += exact
        edge_hits += exact and pred_edge
        group = cross if len(packet["gold_documents"]) > 1 else same
        group["queries"] += 1
        group["open_exact"] += int(exact)
        group["edge_exact"] += int(exact and pred_edge)
        rows.append({"draft_id": packet["draft_id"], "gold_ids": list(gold),
                     "selected_ids": list(pred) if pred else [], "exact": exact,
                     "selected_is_edge": pred_edge, "gold_in_pool": gold_open,
                     "gold_edge_in_pool": gold_edge})
    return {"queries": len(packets), "pool_size": pool_size,
            "open_pair_exact": open_hits, "open_pair_coverage": open_covered,
            "edge_pair_exact": edge_hits, "edge_pair_coverage": edge_covered,
            "conditional_open_exact": [open_hits, open_covered],
            "conditional_edge_exact": [edge_hits, edge_covered],
            "macro_node_recall_at_2": sum(node_recalls) / len(node_recalls),
            "any_node_hit": any_hits,
            "same_document": same, "cross_document": cross, "rows": rows}


def command_baseline(args: argparse.Namespace) -> None:
    packets = validation_packets()
    all_nodes = {n for p in packets for n in p["rrf_pool"]}
    edges = load_adjacency(all_nodes)
    report = {"definition": "sum of cached raw BGE endpoint logits; unordered node-ID tie-break",
              "validation_cache": str(VALIDATION_BGE.relative_to(ROOT)), "arms": {}}
    prediction_rows = {}
    for size in (48, args.pool_size):
        open_predictions = {}
        edge_predictions = {}
        for packet in packets:
            pairs = enumerate_pairs(packet, size)
            open_predictions[packet["draft_id"]] = select_base_pair(packet, pairs)
            edge_predictions[packet["draft_id"]] = select_base_pair(
                packet, [pair for pair in pairs if pair in edges])
        open_metrics = evaluate_predictions(packets, open_predictions, edges, size)
        edge_metrics = evaluate_predictions(packets, edge_predictions, edges, size)
        rows = []
        for a, b in zip(open_metrics.pop("rows"), edge_metrics.pop("rows")):
            rows.append({"draft_id": a["draft_id"], "gold_ids": a["gold_ids"],
                         "open_selected_ids": a["selected_ids"], "edge_selected_ids": b["selected_ids"],
                         "gold_in_pool": a["gold_in_pool"], "gold_edge_in_pool": b["gold_edge_in_pool"]})
        report["arms"][f"bge_sum_pool{size}"] = {"open": open_metrics, "edge_constrained": edge_metrics}
        prediction_rows[size] = rows
    expected = report["arms"]["bge_sum_pool48"]
    assert expected["open"]["open_pair_exact"] == 18
    assert expected["open"]["open_pair_coverage"] == 120
    assert expected["edge_constrained"]["edge_pair_exact"] == 9
    assert expected["edge_constrained"]["edge_pair_coverage"] == 71
    output = Path(args.output)
    write_json_atomic(output / "baseline_report.json", report)
    for size, rows in prediction_rows.items():
        write_jsonl_atomic(output / f"baseline_pool{size}_predictions.jsonl", rows)
    print(json.dumps(report, indent=2))


def build_retrieval_pools(split_name: str) -> list[dict]:
    # Import locally so baseline/unit tests do not need retrieval dependencies.
    import sys
    sys.path.insert(0, str(PACKAGE / "src"))
    from hybrid_retrieval import BM25, rank_hybrid

    all_qa = read_jsonl(SPLIT / f"{split_name}.jsonl")
    qa = [row for row in all_qa if len(set(row["target_node_ids"])) == 2]
    # The retrieval corpus is the complete document-disjoint split, not merely
    # documents that happen to occur in the two-target evaluation subset.
    documents = {e["document_id"] for row in all_qa for e in row["gold_evidence_draft"]}
    views = read_jsonl(STAGE1 / "inputs/retrieval_views.jsonl")
    corpus_indices = [i for i, row in enumerate(views) if row["document_id"] in documents]
    node_ids = [views[i]["node_id"] for i in corpus_indices]
    texts = [views[i]["retrieval_text"] for i in corpus_indices]
    node_vectors = np.load(STAGE1 / "models/qwen3_0_6b_dense/view_vectors.npy", mmap_mode="r")
    vectors = torch.from_numpy(np.array(node_vectors[corpus_indices], dtype=np.float32))
    query_vectors = np.load(STAGE1 / "query_models/qwen3_0_6b_dense/view_vectors.npy", mmap_mode="r")
    query_index = {r["node_id"]: i for i, r in enumerate(read_jsonl(STAGE1 / "inputs/query_views.jsonl"))}
    bm25 = BM25(texts)
    packets = []
    for offset, row in enumerate(qa):
        qvec = torch.from_numpy(np.array(query_vectors[query_index[row["draft_id"]]], dtype=np.float32))
        ranked = rank_hybrid((vectors @ qvec).numpy(), bm25.score(row["question"]))
        pool = [node_ids[i] for i in ranked.order[:48]]
        packets.append({"draft_id": row["draft_id"], "question": row["question"],
                        "gold_ids": sorted(set(row["target_node_ids"])), "rrf_pool": pool,
                        "gold_documents": sorted({e["document_id"] for e in row["gold_evidence_draft"]})})
        if (offset + 1) % 100 == 0:
            print(f"retrieval pools {offset + 1}/{len(qa)}", flush=True)
    return packets


def load_texts() -> dict[str, str]:
    return {row["node_id"]: row["retrieval_text"] for row in read_jsonl(STAGE1 / "inputs/retrieval_views.jsonl")}


def load_node_locations() -> dict[str, tuple[str, str]]:
    rows = read_jsonl(STAGE1 / "inputs/retrieval_views.jsonl")
    return {row["node_id"]: (str(row.get("document_id", "")), str(row.get("page", row.get("page_number", ""))))
            for row in rows}


def score_single_nodes(packets: list[dict], batch_size: int, checkpoint: Path) -> None:
    from transformers import AutoModelForSequenceClassification, AutoTokenizer
    if not torch.cuda.is_available():
        raise RuntimeError("CUDA is required to score the full train RRF48 pools")
    texts = load_texts()
    tokenizer = AutoTokenizer.from_pretrained(MODEL_PATH, local_files_only=True)
    model = AutoModelForSequenceClassification.from_pretrained(
        MODEL_PATH, local_files_only=True, torch_dtype=torch.float16).eval().cuda()
    shape = (len(packets), 48)
    if checkpoint.is_file():
        scores = np.lib.format.open_memmap(checkpoint, mode="r+")
        if scores.shape != shape:
            raise RuntimeError(f"Checkpoint shape {scores.shape} does not match {shape}")
    else:
        checkpoint.parent.mkdir(parents=True, exist_ok=True)
        scores = np.lib.format.open_memmap(checkpoint, mode="w+", dtype=np.float32, shape=shape)
        scores[:] = np.nan
        scores.flush()
    work = [(qi, rank, node) for qi, packet in enumerate(packets)
            for rank, node in enumerate(packet["rrf_pool"]) if not np.isfinite(scores[qi, rank])]
    print(f"single-node logits remaining {len(work)}/{len(packets) * 48}", flush=True)
    with torch.inference_mode():
        for offset in range(0, len(work), batch_size):
            batch = work[offset:offset + batch_size]
            encoded = tokenizer([packets[qi]["question"] for qi, _, _ in batch],
                                [texts[node] for _, _, node in batch], padding=True,
                                truncation="only_second", max_length=512,
                                return_tensors="pt").to("cuda")
            logits = model(**encoded).logits.reshape(-1).float().cpu().numpy()
            for (qi, rank, _), value in zip(batch, logits):
                scores[qi, rank] = value
            if offset % (batch_size * 100) == 0:
                scores.flush()
                print(f"single-node logits {offset + len(batch)}/{len(work)}", flush=True)
    scores.flush()
    assert np.isfinite(scores).all()
    for packet, values in zip(packets, scores):
        packet["base_logits"] = values.tolist()


def command_prepare(args: argparse.Namespace) -> None:
    output = Path(args.output)
    existing = output / "train_candidates.jsonl"
    report_path = output / "prepare_report.json"
    if existing.is_file() and report_path.is_file() and not args.force:
        print(f"Already complete: {existing}")
        return
    if existing.is_file() and not args.force:
        packets = read_jsonl(existing)
    else:
        pools_path = output / "train_rrf48_pools.jsonl"
        if pools_path.is_file():
            packets = read_jsonl(pools_path)
        else:
            packets = build_retrieval_pools("train")
            write_jsonl_atomic(pools_path, packets)
        if args.retrieval_only:
            print(f"Retrieval pools complete: {pools_path}")
            return
        score_single_nodes(packets, args.batch_size, output / "train_base_logits_checkpoint.npy")
        write_jsonl_atomic(existing, packets)
    candidate_nodes = {node for packet in packets for node in packet["rrf_pool"]}
    edges = load_adjacency(candidate_nodes)
    gold_rrf48 = sum(set(p["gold_ids"]).issubset(p["rrf_pool"]) for p in packets)
    gold_direct = sum(set(p["gold_ids"]).issubset(p["rrf_pool"]) and
                      canonical_pair(*p["gold_ids"]) in edges for p in packets)
    direct_cross_document = sum(set(p["gold_ids"]).issubset(p["rrf_pool"]) and
                                canonical_pair(*p["gold_ids"]) in edges and
                                len(p["gold_documents"]) > 1 for p in packets)
    report = {"split": "train", "two_node_queries": len(packets),
              "both_gold_rrf48": gold_rrf48,
              "both_gold_bge_top24": sum(set(p["gold_ids"]).issubset(pool_ids(p, 24)) for p in packets),
              "both_gold_rrf48_and_direct_edge": gold_direct,
              "direct_edge_cross_document": direct_cross_document,
              "model": str(MODEL_PATH.relative_to(ROOT)), "batch_size": args.batch_size,
              "candidate_definition": "raw-text BM25 + frozen Qwen equal RRF60 top48",
              "hashes": {"train": sha256(SPLIT / "train.jsonl")}}
    if (len(packets), gold_rrf48, gold_direct, direct_cross_document) != (1195, 446, 268, 14):
        raise RuntimeError("Train candidate audit does not match the frozen Edge-1 plan: "
                           f"{(len(packets), gold_rrf48, gold_direct, direct_cross_document)}")
    write_json_atomic(report_path, report)
    print(json.dumps(report, indent=2))


class LoRALinear(nn.Module):
    """Minimal LoRA wrapper; the pretrained linear layer remains frozen."""
    def __init__(self, base: nn.Linear, rank: int, alpha: float, dropout: float):
        super().__init__()
        self.base = base
        for parameter in self.base.parameters():
            parameter.requires_grad_(False)
        self.lora_A = nn.Parameter(torch.empty(rank, base.in_features))
        self.lora_B = nn.Parameter(torch.zeros(base.out_features, rank))
        nn.init.kaiming_uniform_(self.lora_A, a=math.sqrt(5))
        self.dropout = nn.Dropout(dropout)
        self.scale = alpha / rank

    def forward(self, inputs: torch.Tensor) -> torch.Tensor:
        result = self.base(inputs)
        delta = F.linear(F.linear(self.dropout(inputs).float(), self.lora_A), self.lora_B)
        return result + delta.to(result.dtype) * self.scale


def install_lora(module: nn.Module, rank: int = 8, alpha: float = 16.0,
                 dropout: float = 0.05, target_names: set[str] | None = None,
                 expected_count: int = 48) -> list[str]:
    target_names = target_names or {"query", "value"}
    targets = [(name, child) for name, child in module.named_modules()
               if isinstance(child, nn.Linear) and name.rsplit(".", 1)[-1] in target_names]
    names = []
    for name, child in targets:
        parent = module
        parts = name.split(".")
        for part in parts[:-1]:
            parent = getattr(parent, part)
        setattr(parent, parts[-1], LoRALinear(child, rank, alpha, dropout))
        names.append(name)
    if len(names) != expected_count:
        raise RuntimeError(f"Expected {expected_count} LoRA projections, found {len(names)}")
    return names


class PairTokenizer:
    def __init__(self, tokenizer, query_budget: int = 96, node_budget: int = 192):
        self.tokenizer = tokenizer
        self.query_budget = query_budget
        self.node_budget = node_budget
        self.marker_a = tokenizer.encode("Node A:", add_special_tokens=False)
        self.marker_b = tokenizer.encode("Node B:", add_special_tokens=False)
        self.marker_q = tokenizer.encode("Question:", add_special_tokens=False)

    def one(self, question: str, text_a: str, text_b: str) -> list[int]:
        q = self.tokenizer.encode(question, add_special_tokens=False)[:self.query_budget]
        a = self.tokenizer.encode(text_a, add_special_tokens=False)[:self.node_budget]
        b = self.tokenizer.encode(text_b, add_special_tokens=False)[:self.node_budget]
        if not a or not b:
            raise ValueError("Both evidence endpoints must contribute at least one token")
        second = self.marker_a + a + self.marker_b + b
        if hasattr(self.tokenizer, "build_inputs_with_special_tokens"):
            ids = self.tokenizer.build_inputs_with_special_tokens(q, second)
        else:
            # Decoder-only embedding models do not expose the legacy pair
            # builder.  Delimit all three fields explicitly and pool the final
            # EOS representation.
            ids = []
            if self.tokenizer.bos_token_id is not None:
                ids.append(self.tokenizer.bos_token_id)
            ids += self.marker_q + q + second
            if self.tokenizer.eos_token_id is not None:
                ids.append(self.tokenizer.eos_token_id)
        if len(ids) > 512:
            raise ValueError(f"Symmetric token budgets produced {len(ids)} tokens")
        return ids

    def batch(self, examples: Sequence[tuple[str, str, str]], device: torch.device) -> dict[str, torch.Tensor]:
        ids = [self.one(*example) for example in examples]
        longest = max(map(len, ids))
        pad = self.tokenizer.pad_token_id
        input_ids = torch.tensor([row + [pad] * (longest - len(row)) for row in ids], device=device)
        mask = torch.tensor([[1] * len(row) + [0] * (longest - len(row)) for row in ids], device=device)
        return {"input_ids": input_ids, "attention_mask": mask}


class JointPairRanker(nn.Module):
    def __init__(self, model_path: Path, mode: str, device: torch.device, *,
                 edge_features: str = "none", feature_index: PairFeatureIndex | None = None):
        super().__init__()
        from transformers import AutoConfig, AutoModel, AutoModelForSequenceClassification, AutoTokenizer
        self.mode = mode
        self.tokenizer = AutoTokenizer.from_pretrained(model_path, local_files_only=True)
        config = AutoConfig.from_pretrained(model_path, local_files_only=True)
        self.model_type = config.model_type
        if self.model_type == "xlm-roberta":
            classifier = AutoModelForSequenceClassification.from_pretrained(
                model_path, local_files_only=True, dtype=torch.float16)
            self.encoder = classifier.roberta
            del classifier
            self.pooling = "cls"
            lora_targets, expected_lora = {"query", "value"}, 48
        else:
            self.encoder = AutoModel.from_pretrained(
                model_path, local_files_only=True, dtype=torch.bfloat16)
            self.pooling = "last_non_padding"
            layers = int(getattr(config, "num_hidden_layers", 0))
            lora_targets, expected_lora = {"q_proj", "v_proj"}, layers * 2
        for parameter in self.encoder.parameters():
            parameter.requires_grad_(False)
        self.lora_modules = install_lora(
            self.encoder, target_names=lora_targets, expected_count=expected_lora) if mode == "C" else []
        hidden = self.encoder.config.hidden_size
        self.head = nn.Sequential(nn.Linear(hidden, 256), nn.GELU(), nn.Dropout(0.05), nn.Linear(256, 1))
        nn.init.zeros_(self.head[-1].weight)
        nn.init.zeros_(self.head[-1].bias)
        if edge_features not in ("none", "structural"):
            raise ValueError(f"Unknown edge feature mode: {edge_features}")
        self.edge_features = edge_features
        self.feature_index = None
        self.feature_head = None
        if edge_features == "structural":
            self.feature_index = feature_index
            if self.feature_index is None:
                self.feature_index = PairFeatureIndex(read_jsonl(STAGE1 / "inputs/retrieval_views.jsonl"))
            # The joint query/pair representation sets the weight for each structural feature.
            self.feature_head = nn.Linear(hidden, len(FEATURE_NAMES))
            nn.init.zeros_(self.feature_head.weight)
            nn.init.zeros_(self.feature_head.bias)
        self.pair_tokenizer = PairTokenizer(self.tokenizer)
        self.to(device)

    def edge_feature_config(self) -> dict:
        if self.feature_head is None:
            return {"mode": "none"}
        return {"mode": self.edge_features, "schema": "unordered_structure_v1",
                "features": list(FEATURE_NAMES), "metadata_sha256": self.feature_index.metadata_sha256}

    def correction(self, questions: Sequence[str], pairs: Sequence[tuple[str, str]],
                   texts: dict[str, str], device: torch.device) -> torch.Tensor:
        forward = [(q, texts[a], texts[b]) for q, (a, b) in zip(questions, pairs)]
        reverse = [(q, texts[b], texts[a]) for q, (a, b) in zip(questions, pairs)]
        encoded = self.pair_tokenizer.batch(forward + reverse, device)
        if self.mode == "B":
            self.encoder.eval()
            with torch.no_grad():
                output = self.encoder(**encoded).last_hidden_state
        else:
            output = self.encoder(**encoded).last_hidden_state
        if self.pooling == "cls":
            hidden = output[:, 0].float()
        else:
            final = encoded["attention_mask"].sum(dim=1) - 1
            hidden = output[torch.arange(output.shape[0], device=device), final].float()
        values = self.head(hidden).reshape(2, len(pairs)).mean(dim=0)
        if self.feature_head is not None:
            symmetric_hidden = hidden.reshape(2, len(pairs), -1).mean(dim=0)
            weights = self.feature_head(symmetric_hidden)
            features = self.feature_index.batch(pairs, device)
            values = values + (weights * features).sum(dim=-1)
        return values

    def score(self, questions: Sequence[str], pairs: Sequence[tuple[str, str]],
              base_scores: torch.Tensor, texts: dict[str, str], device: torch.device) -> torch.Tensor:
        return base_scores + self.correction(questions, pairs, texts, device)


def normalized_tokens(text: str) -> set[str]:
    return set(re.findall(r"[^\W_]+", text.casefold()))


def near_duplicate(a: str, b: str) -> bool:
    left, right = normalized_tokens(a), normalized_tokens(b)
    if not left or not right:
        return False
    return len(left & right) / len(left | right) >= 0.90


def training_examples(packet: dict, texts: dict[str, str], locations: dict[str, tuple[str, str]], pool_size: int,
                      negatives: int) -> tuple[tuple[str, str], list[tuple[str, str]], int]:
    gold = canonical_pair(*packet["gold_ids"])
    pool = pool_ids(packet, pool_size)
    if not set(gold).issubset(pool):
        return gold, [], 0
    logits = base_logit_map(packet)
    candidates = []
    skipped_equivalent = 0
    for keep, replaced in ((gold[0], gold[1]), (gold[1], gold[0])):
        for other in pool:
            if other in gold or other == keep:
                continue
            # A non-target node on the exact Gold page can be an unannotated
            # equivalent span.  Mask it instead of manufacturing a negative.
            if locations[other] == locations[replaced] or near_duplicate(texts[other], texts[replaced]):
                skipped_equivalent += 1
                continue
            pair = canonical_pair(keep, other)
            candidates.append((-(logits[pair[0]] + logits[pair[1]]), pair))
    ordered = []
    seen = set()
    for _, pair in sorted(candidates):
        if pair not in seen:
            seen.add(pair)
            ordered.append(pair)
        if len(ordered) == negatives:
            break
    return gold, ordered, skipped_equivalent


def pair_set_loss(scores: torch.Tensor, loss_type: str) -> torch.Tensor:
    """One question-level loss over Gold at index zero and its competitors."""
    if scores.ndim != 1 or scores.numel() < 2:
        raise ValueError("pair-set scores must be a one-dimensional Gold-plus-negatives tensor")
    if loss_type == "pairwise":
        return F.softplus(scores[1:] - scores[0]).mean()
    if loss_type == "listwise":
        return F.cross_entropy(scores.unsqueeze(0), scores.new_zeros(1, dtype=torch.long))
    raise ValueError(f"Unknown loss type: {loss_type}")


def _equivalent_to(node: str, gold: str, texts: dict[str, str],
                   locations: dict[str, tuple[str, str]]) -> bool:
    return locations[node] == locations[gold] or near_duplicate(texts[node], texts[gold])


def mixed_training_example(packet: dict, texts: dict[str, str],
                           locations: dict[str, tuple[str, str]], pool_size: int = 24,
                           strict: bool = True) -> tuple[
                               tuple[str, str], list[dict], dict[str, int]
                           ]:
    """Deterministic 2 keep-a + 2 keep-b + 4 both-wrong manifest row."""
    gold = canonical_pair(*packet["gold_ids"])
    pool = pool_ids(packet, pool_size)
    if not set(gold).issubset(pool):
        return gold, [], {"keep_a": 0, "keep_b": 0, "both_wrong": 0}
    logits = base_logit_map(packet)

    def ranked(items: Iterable[tuple[str, str]]) -> list[tuple[str, str]]:
        unique = set(items)
        return sorted(unique, key=lambda p: (-(logits[p[0]] + logits[p[1]]), p))

    a, b = gold
    keep_a = ranked(canonical_pair(a, node) for node in pool
                    if node not in gold and not _equivalent_to(node, b, texts, locations))
    keep_b = ranked(canonical_pair(b, node) for node in pool
                    if node not in gold and not _equivalent_to(node, a, texts, locations))
    wrong_nodes = [node for node in pool if node not in gold and
                   not _equivalent_to(node, a, texts, locations) and
                   not _equivalent_to(node, b, texts, locations)]
    both_wrong = ranked(canonical_pair(left, right) for left, right in combinations(wrong_nodes, 2))
    eligible = {"keep_a": len(keep_a), "keep_b": len(keep_b), "both_wrong": len(both_wrong)}
    selections = [("keep_a", pair) for pair in keep_a[:2]]
    selections += [("keep_b", pair) for pair in keep_b[:2]]
    selections += [("both_wrong", pair) for pair in both_wrong[:4]]
    if strict and (len(selections) != 8 or len({pair for _, pair in selections}) != 8):
        raise RuntimeError(f"Mixed negatives incomplete for {packet['draft_id']}: {eligible}")
    rows = [{"ids": list(pair), "category": category,
             "base_score": logits[pair[0]] + logits[pair[1]]}
            for category, pair in selections]
    return gold, rows, eligible


def command_prepare_negatives(args: argparse.Namespace) -> None:
    packets = read_jsonl(Path(args.candidates))
    texts = load_texts()
    locations = load_node_locations()
    rows, ambiguity = [], []
    eligible_min = {"keep_a": 10**9, "keep_b": 10**9, "both_wrong": 10**9}
    for packet in packets:
        gold, negatives, eligible = mixed_training_example(packet, texts, locations, args.pool_size)
        if not negatives:
            continue
        for key in eligible_min:
            eligible_min[key] = min(eligible_min[key], eligible[key])
        rows.append({"draft_id": packet["draft_id"], "gold_ids": list(gold),
                     "negatives": negatives, "eligible_counts": eligible})
        for negative in negatives:
            similarities = []
            for node in negative["ids"]:
                if node in gold:
                    continue
                left = normalized_tokens(texts[node])
                for target in gold:
                    right = normalized_tokens(texts[target])
                    similarities.append(len(left & right) / len(left | right) if left and right else 0.0)
            ambiguity.append({"draft_id": packet["draft_id"], "gold_ids": list(gold),
                              "negative": negative, "max_token_jaccard": max(similarities),
                              "negative_locations": [locations[node] for node in negative["ids"]],
                              "gold_locations": [locations[node] for node in gold],
                              "negative_text": [" ".join(texts[node].split())[:500] for node in negative["ids"]],
                              "gold_text": [" ".join(texts[node].split())[:500] for node in gold]})
    if len(rows) != 369 or sum(len(row["negatives"]) for row in rows) != 2952:
        raise RuntimeError(f"Expected 369 questions and 2952 negatives, got {len(rows)} and "
                           f"{sum(len(row['negatives']) for row in rows)}")
    output = Path(args.output)
    write_jsonl_atomic(output, rows)
    digest = sha256(output)
    ambiguity.sort(key=lambda row: (-row["max_token_jaccard"], row["draft_id"],
                                    row["negative"]["ids"]))
    write_jsonl_atomic(output.with_name("mixed_negative_ambiguity_examples.jsonl"), ambiguity[:30])
    report = {"questions": len(rows), "negatives": 2952,
              "category_counts": {"keep_a": 738, "keep_b": 738, "both_wrong": 1476},
              "eligible_minimum": eligible_min, "sha256": digest,
              "source_candidates": str(Path(args.candidates).resolve()),
              "pool_size": args.pool_size,
              "mask": "same document/page or token-set Jaccard >= 0.90 against replaced Gold"}
    write_json_atomic(output.with_name("mixed_negative_manifest_report.json"), report)
    print(json.dumps(report, indent=2), flush=True)


@torch.no_grad()
def evaluate_model(model: JointPairRanker, packets: Sequence[dict], texts: dict[str, str],
                   locations: dict[str, tuple[str, str]], edges: set[tuple[str, str]],
                   pool_size: int, batch_size: int,
                   device: torch.device) -> tuple[dict, list[dict]]:
    model.eval()
    open_predictions = {}
    edge_predictions = {}
    detailed = []
    for qi, packet in enumerate(packets):
        pairs = enumerate_pairs(packet, pool_size)
        logits = base_logit_map(packet)
        scores, base_scores, corrections = [], [], []
        for offset in range(0, len(pairs), batch_size):
            batch = pairs[offset:offset + batch_size]
            base = torch.tensor([logits[a] + logits[b] for a, b in batch], device=device)
            correction = model.correction([packet["question"]] * len(batch), batch, texts, device)
            values = base + correction
            scores.extend(values.float().cpu().tolist())
            base_scores.extend(base.float().cpu().tolist())
            corrections.extend(correction.float().cpu().tolist())
        ranked = sorted(zip(scores, pairs), key=lambda item: (-item[0], item[1]))
        open_predictions[packet["draft_id"]] = ranked[0][1]
        legal = [item for item in ranked if item[1] in edges]
        edge_predictions[packet["draft_id"]] = legal[0][1] if legal else None
        score_by_pair = {pair: {"base_score": base, "correction_score": correction, "total_score": score}
                         for pair, base, correction, score in zip(pairs, base_scores, corrections, scores)}
        gold = canonical_pair(*packet["gold_ids"])
        ranked_pairs = [pair for _, pair in ranked]
        gold_rank = ranked_pairs.index(gold) + 1 if gold in score_by_pair else None
        wrong = next(((score, pair) for score, pair in ranked if pair != gold), None)
        gold_score = score_by_pair[gold]["total_score"] if gold in score_by_pair else None
        pair_rows = []
        for rank, (_, pair) in enumerate(ranked, start=1):
            values = score_by_pair[pair]
            pair_rows.append({"ids": list(pair), "rank": rank,
                              "base_score": values["base_score"],
                              "correction_score": values["correction_score"],
                              "total_score": values["total_score"],
                              "is_gold": pair == gold, "is_direct_edge": pair in edges})
        detailed.append({"draft_id": packet["draft_id"], "gold_ids": packet["gold_ids"],
                         "open_selected_ids": list(ranked[0][1]),
                         "edge_selected_ids": list(legal[0][1]) if legal else [],
                         "open_score": ranked[0][0], "pairs_scored": len(pairs),
                         "gold_pair_rank": gold_rank, "gold_pair_score": gold_score,
                         "highest_wrong_pair": list(wrong[1]) if wrong else None,
                         "highest_wrong_score": wrong[0] if wrong else None,
                         "gold_minus_highest_wrong": gold_score - wrong[0]
                         if gold_score is not None and wrong else None,
                         "pair_scores": pair_rows})
        if (qi + 1) % 10 == 0:
            print(f"validation {qi + 1}/{len(packets)}", flush=True)
    open_metrics = evaluate_predictions(packets, open_predictions, edges, pool_size)
    edge_metrics = evaluate_predictions(packets, edge_predictions, edges, pool_size)
    base_predictions = {packet["draft_id"]: select_base_pair(packet, enumerate_pairs(packet, pool_size))
                        for packet in packets}
    gold_by_id = {packet["draft_id"]: canonical_pair(*packet["gold_ids"]) for packet in packets}
    base_exact = {draft_id for draft_id, pair in base_predictions.items()
                  if pair == gold_by_id[draft_id]}
    model_exact = {draft_id for draft_id, pair in open_predictions.items()
                   if pair == gold_by_id[draft_id]}
    open_metrics["relative_to_epoch0_base"] = {
        "base_exact": len(base_exact), "model_exact": len(model_exact),
        "gained_exact_ids": sorted(model_exact - base_exact),
        "lost_exact_ids": sorted(base_exact - model_exact),
    }
    open_metrics.pop("rows")
    edge_metrics.pop("rows")
    probes = {}
    for policy in ("shared", "mixed"):
        pair_wins = pair_total = question_wins = covered = 0
        by_category: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        rows_by_id = {row["draft_id"]: row for row in detailed}
        for packet in packets:
            if not set(packet["gold_ids"]).issubset(pool_ids(packet, pool_size)):
                continue
            gold = canonical_pair(*packet["gold_ids"])
            if policy == "shared":
                _, negative_pairs, _ = training_examples(packet, texts, locations, pool_size, 8)
                negatives = [{"ids": list(pair), "category": "shared"} for pair in negative_pairs]
            else:
                _, negatives, _ = mixed_training_example(packet, texts, locations, pool_size, strict=False)
            if len(negatives) != 8:
                continue
            score_map = {tuple(item["ids"]): item["total_score"]
                         for item in rows_by_id[packet["draft_id"]]["pair_scores"]}
            gold_value = score_map[gold]
            wins = []
            for negative in negatives:
                pair = tuple(negative["ids"])
                won = int(gold_value > score_map[pair])
                wins.append(won)
                by_category[negative["category"]][0] += won
                by_category[negative["category"]][1] += 1
            pair_wins += sum(wins)
            pair_total += len(wins)
            question_wins += int(all(wins))
            covered += 1
        probes[policy] = {"questions": covered, "pairwise_strict_wins": pair_wins,
                          "pairwise_comparisons": pair_total, "gold_first_in_set": question_wins,
                          "by_category": {key: {"wins": value[0], "comparisons": value[1]}
                                          for key, value in sorted(by_category.items())}}
    return {"open": open_metrics, "edge_constrained": edge_metrics,
            "negative_set_probes": probes}, detailed


def trainable_summary(model: nn.Module) -> dict:
    named = [(name, p) for name, p in model.named_parameters() if p.requires_grad]
    return {"parameters": sum(p.numel() for _, p in named),
            "tensors": len(named), "names": [name for name, _ in named]}


def input_truncation_audit(model: JointPairRanker, packets: Sequence[dict], texts: dict[str, str],
                           pool_size: int) -> dict:
    questions = [packet["question"] for packet in packets]
    endpoint_slots = [node for packet in packets for node in pool_ids(packet, pool_size)]
    unique_nodes = sorted(set(endpoint_slots))
    query_lengths = model.tokenizer(questions, add_special_tokens=False, return_length=True)["length"]
    node_lengths = {}
    for offset in range(0, len(unique_nodes), 1024):
        batch = unique_nodes[offset:offset + 1024]
        lengths = model.tokenizer([texts[node] for node in batch], add_special_tokens=False,
                                  return_length=True)["length"]
        node_lengths.update(zip(batch, lengths))
    return {"queries": len(questions), "queries_over_96": sum(n > 96 for n in query_lengths),
            "max_query_tokens": max(query_lengths), "unique_nodes": len(unique_nodes),
            "unique_nodes_over_192": sum(node_lengths[node] > 192 for node in unique_nodes),
            "endpoint_slots": len(endpoint_slots),
            "endpoint_slots_over_192": sum(node_lengths[node] > 192 for node in endpoint_slots),
            "max_node_tokens": max(node_lengths.values())}


@torch.no_grad()
def evaluate_auxiliary_groups(model: JointPairRanker, packets: Sequence[dict], texts: dict[str, str],
                              pool_size: int, batch_size: int, device: torch.device) -> tuple[dict, list[dict]]:
    model.eval()
    rows = []
    for qi, packet in enumerate(packets):
        pairs = enumerate_pairs(packet, pool_size)
        logits = base_logit_map(packet)
        scored = []
        for offset in range(0, len(pairs), batch_size):
            batch = pairs[offset:offset + batch_size]
            base = torch.tensor([logits[a] + logits[b] for a, b in batch], device=device)
            values = model.score([packet["question"]] * len(batch), batch, base, texts, device)
            scored.extend(zip(values.float().cpu().tolist(), batch))
        selected = min(scored, key=lambda item: (-item[0], item[1]))[1]
        gold = set(packet["gold_ids"])
        hits = len(gold.intersection(selected))
        rows.append({"draft_id": packet["draft_id"], "target_node_count": len(gold),
                     "gold_ids": packet["gold_ids"], "selected_ids": list(selected),
                     "node_recall_at_2": hits / len(gold), "complete_at_2": hits == len(gold)})
        if (qi + 1) % 20 == 0:
            print(f"auxiliary validation {qi + 1}/{len(packets)}", flush=True)
    report = {}
    groups = {"one_target": [r for r in rows if r["target_node_count"] == 1],
              "three_to_five_targets": [r for r in rows if 3 <= r["target_node_count"] <= 5]}
    for name, group in groups.items():
        report[name] = {"queries": len(group),
                        "macro_node_recall_at_2": sum(r["node_recall_at_2"] for r in group) / len(group),
                        "complete_at_2": sum(r["complete_at_2"] for r in group)}
    return report, rows


def adapter_state(model: JointPairRanker) -> dict[str, torch.Tensor]:
    return {name: value.detach().to(device="cpu", copy=True) for name, value in model.named_parameters()
            if value.requires_grad}


def load_adapter_state(model: JointPairRanker, state: dict[str, torch.Tensor]) -> None:
    expected = {name for name, value in model.named_parameters() if value.requires_grad}
    if set(state) != expected:
        raise RuntimeError(f"Adapter load mismatch: missing={sorted(expected - state.keys())}, "
                           f"unexpected={sorted(state.keys() - expected)}")
    model.load_state_dict(state, strict=False)


def load_pair_checkpoint(checkpoint: dict, device: torch.device, *,
                         feature_index: PairFeatureIndex | None = None) -> JointPairRanker:
    if checkpoint.get("format") != "edge1_joint_pair_v1":
        raise ValueError("Unsupported Edge-1 checkpoint format")
    manifest = checkpoint["config"]
    config = manifest.get("edge_features", {"mode": "none"})
    # Early BGE epoch checkpoints omitted the backbone path; it was fixed to MODEL_PATH.
    model_path = Path(checkpoint.get("model_path") or manifest.get("joint_model") or MODEL_PATH)
    model = JointPairRanker(ROOT / model_path, checkpoint["mode"], device,
                            edge_features=config["mode"], feature_index=feature_index)
    if config["mode"] == "structural":
        if config.get("schema") != "unordered_structure_v1" or config.get("features") != list(FEATURE_NAMES):
            raise ValueError("Checkpoint uses an incompatible structural feature schema")
        if feature_index is None and model.feature_index.metadata_sha256 != config["metadata_sha256"]:
            raise ValueError("Node metadata differs from checkpoint; pass feature_index to evaluate a new corpus")
    load_adapter_state(model, checkpoint["state_dict"])
    return model.eval()


def prepare_bank_draws(args, train_packets):
    """Validate labels, shortlist membership and source scores before allocating a GPU model."""
    if not args.negative_bank or args.negative_manifest:
        raise ValueError("Use --negative-bank PATH with --negative-policy bank")
    bank_path = Path(args.negative_bank)
    train_gold = {row["draft_id"]: set(row["target_node_ids"])
                  for row in read_jsonl(SPLIT / "train.jsonl")}
    pools = training_pools(train_packets, train_gold, args.pool_size, pool_ids)
    bank = validate_bank(read_jsonl(bank_path), pools, args.negatives)
    schedules = {qid: epoch_draws(qid, negatives, args.negatives, max(1, args.epochs), args.seed)
                 for qid, negatives in bank.items()}
    metadata = {"negative_bank": str(bank_path.resolve()), "negative_bank_sha256": sha256(bank_path),
                "training_candidates_sha256": sha256(Path(args.candidates)),
                "bank_questions": len(bank), "bank_pairs": sum(map(len, bank.values())),
                "bank_draw_policy": "stratified_least_used_rotating_bge_anchor_v1",
                "bank_epoch_draw_file_pattern": "train_negative_draw_epoch_NNN.jsonl"}
    return schedules, metadata


def command_train(args: argparse.Namespace) -> None:
    if not torch.cuda.is_available():
        raise RuntimeError("CUDA is required for BGE pair training")
    run_start = time.monotonic()
    random.seed(args.seed)
    np.random.seed(args.seed)
    torch.manual_seed(args.seed)
    device = torch.device("cuda")
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    train_packets = read_jsonl(Path(args.candidates))
    bank_schedules, bank_metadata = {}, {}
    if args.negative_policy == "bank":
        bank_schedules, bank_metadata = prepare_bank_draws(args, train_packets)
    elif args.negative_bank:
        raise ValueError("--negative-bank requires --negative-policy bank")
    val_packets = validation_packets()
    texts = load_texts()
    locations = load_node_locations()
    nodes = {n for p in val_packets for n in p["rrf_pool"]}
    edges = load_adjacency(nodes)
    joint_model_path = Path(args.joint_model_path).resolve()
    model = JointPairRanker(joint_model_path, args.mode, device, edge_features=args.edge_features)
    summary = trainable_summary(model)
    if joint_model_path == MODEL_PATH.resolve():
        expected = 262657 + (786432 if args.mode == "C" else 0)
        if model.feature_head is not None:
            expected += sum(p.numel() for p in model.feature_head.parameters())
        if summary["parameters"] != expected:
            raise RuntimeError(f"Unexpected trainable parameters {summary['parameters']} != {expected}")
    elif summary["parameters"] <= 0 or (args.mode == "C" and not model.lora_modules):
        raise RuntimeError("The larger joint encoder has no trainable head/LoRA parameters")
    head_parameters = [p for name, p in model.named_parameters()
                       if p.requires_grad and name.startswith(("head.", "feature_head."))]
    lora_parameters = [p for name, p in model.named_parameters()
                       if p.requires_grad and ".lora_" in name]
    parameter_groups = [{"params": head_parameters, "lr": args.learning_rate}]
    if lora_parameters:
        parameter_groups.append({"params": lora_parameters, "lr": args.lora_learning_rate})
    optimizer = torch.optim.AdamW(parameter_groups, weight_decay=0.01)

    examples = []
    equivalent_skips = 0
    mixed_rows = {}
    negative_manifest_hash = None
    if args.negative_policy == "mixed":
        if not args.negative_manifest:
            raise ValueError("--negative-manifest is required for --negative-policy mixed")
        negative_path = Path(args.negative_manifest)
        mixed_rows = {row["draft_id"]: row for row in read_jsonl(negative_path)}
        negative_manifest_hash = sha256(negative_path)
    for packet in train_packets:
        if args.negative_policy == "shared":
            positive, negatives, skipped = training_examples(
                packet, texts, locations, args.pool_size, args.negatives)
            categories = ["shared"] * len(negatives)
            equivalent_skips += skipped
        elif args.negative_policy == "bank":
            qid = packet["draft_id"]
            if qid not in bank_schedules:
                continue
            positive = canonical_pair(*packet["gold_ids"])
            first_draw = bank_schedules[qid][0]
            negatives = [item.pair for item in first_draw]
            categories = [item.group for item in first_draw]
        else:
            row = mixed_rows.get(packet["draft_id"])
            if row is None:
                continue
            positive = canonical_pair(*packet["gold_ids"])
            if list(positive) != row["gold_ids"]:
                raise RuntimeError(f"Mixed manifest Gold mismatch for {packet['draft_id']}")
            negatives = [canonical_pair(*item["ids"]) for item in row["negatives"]]
            categories = [item["category"] for item in row["negatives"]]
            skipped = 0
        if len(negatives) == args.negatives:
            examples.append((packet, positive, negatives, categories))
    truncation = {"train": input_truncation_audit(model, train_packets, texts, args.pool_size),
                  "validation": input_truncation_audit(model, val_packets, texts, args.pool_size)}
    manifest = {"mode": args.mode, "seed": args.seed, "pool_size": args.pool_size,
                "negative_pairs_per_question": args.negatives, "effective_questions": len(examples),
                "loss_type": args.loss_type, "negative_policy": args.negative_policy,
                **bank_metadata,
                "negative_manifest": str(Path(args.negative_manifest).resolve()) if args.negative_manifest else None,
                "negative_manifest_sha256": negative_manifest_hash,
                "head_learning_rate": args.learning_rate,
                "lora_learning_rate": args.lora_learning_rate if lora_parameters else None,
                "equivalent_candidates_masked": None if bank_schedules else equivalent_skips,
                "unknown_mask": ("applied offline while generating the negative bank; see its bank_report.json"
                                 if bank_schedules else
                                 "non-target candidate on replaced Gold endpoint's document/page, or token-Jaccard >= 0.90"),
                "score": ("raw_bge(q,u)+raw_bge(q,v)+mean(h(q,u,v),h(q,v,u))"
                          + ("+dot(query_pair_weights,unordered_structure)" if model.feature_head is not None else "")),
                "edge_features": model.edge_feature_config(),
                "token_budgets": {"query": 96, "each_node": 192, "max_length": 512},
                "truncation_audit": truncation,
                "joint_model": str(joint_model_path), "joint_model_type": model.model_type,
                "lora": {"targets": ["query", "value"] if model.model_type == "xlm-roberta" else ["q_proj", "v_proj"], "rank": 8, "alpha": 16,
                         "dropout": 0.05, "installed_modules": model.lora_modules},
                "trainable": summary, "candidate_file": str(Path(args.candidates).resolve()),
                "validation": "254 two-target questions; BGE-top24 within formal RRF48",
                "gpu": torch.cuda.get_device_name(0), "job_id": os.getenv("SLURM_JOB_ID")}
    write_json_atomic(output / "run_manifest.json", manifest)

    # Smoke: symmetric score, both endpoint tokens, exact zero-correction baseline.
    smoke_packet, smoke_positive, smoke_negatives, _ = examples[0]
    pair = smoke_positive
    model.eval()
    base_value = sum(base_logit_map(smoke_packet)[n] for n in pair)
    with torch.no_grad():
        s1 = model.score([smoke_packet["question"]], [pair], torch.tensor([base_value], device=device), texts, device)
        s2 = model.score([smoke_packet["question"]], [(pair[1], pair[0])], torch.tensor([base_value], device=device), texts, device)
    symmetry_error = float((s1 - s2).abs().item())
    baseline_error = float(abs(s1.item() - base_value))
    if symmetry_error > 1e-6 or baseline_error > 1e-5:
        raise RuntimeError(f"Epoch-0 invariant failed: symmetry={symmetry_error}, baseline={baseline_error}")

    epoch0_start = time.monotonic()
    epoch0, epoch0_rows = evaluate_model(model, val_packets, texts, locations, edges, args.pool_size,
                                          args.eval_batch_size, device)
    if args.pool_size == 24:
        observed = (epoch0["open"]["open_pair_exact"],
                    epoch0["edge_constrained"]["edge_pair_exact"])
        if observed != (18, 9):
            raise RuntimeError(f"Epoch-0 did not reproduce pool24 A baseline: {observed} != (18, 9)")
    write_json_atomic(output / "validation_epoch_000.json", epoch0)
    write_jsonl_atomic(output / "validation_epoch_000_predictions.jsonl", epoch0_rows)

    history = [{"epoch": 0, "validation": epoch0,
                "validation_seconds": time.monotonic() - epoch0_start}]
    best_key = (epoch0["open"]["open_pair_exact"], epoch0["open"]["conditional_open_exact"][0])
    best_epoch = 0
    best_state = adapter_state(model)
    initial_state = {k: v.clone() for k, v in best_state.items()}
    gradient_report = {}
    for epoch in range(1, args.epochs + 1):
        epoch_start = time.monotonic()
        random.Random(args.seed + epoch).shuffle(examples)
        if bank_schedules:
            draw_rows = []
            epoch_examples = []
            for packet, positive, _, _ in examples:
                qid = packet["draft_id"]
                draw = bank_schedules[qid][epoch - 1]
                epoch_examples.append((packet, positive, [n.pair for n in draw], [n.group for n in draw]))
                draw_rows.append({"draft_id": qid, "gold_ids": positive,
                                  "negatives": [asdict(n) for n in draw]})
            draw_path = output / f"train_negative_draw_epoch_{epoch:03d}.jsonl"
            write_jsonl_atomic(draw_path, draw_rows)
        else:
            epoch_examples = examples
        model.train()
        optimizer.zero_grad(set_to_none=True)
        losses = []
        updates = 0
        for qi, (packet, positive, negatives, _) in enumerate(epoch_examples):
            pairs = [positive] + negatives
            logits = base_logit_map(packet)
            base = torch.tensor([logits[a] + logits[b] for a, b in pairs], device=device)
            scores = model.score([packet["question"]] * len(pairs), pairs, base, texts, device)
            loss = pair_set_loss(scores, args.loss_type) / args.gradient_accumulation
            loss.backward()
            losses.append(float(loss.item() * args.gradient_accumulation))
            if (qi + 1) % args.gradient_accumulation == 0 or qi + 1 == len(examples):
                if not gradient_report:
                    gradient_report = {name: float(p.grad.float().norm().item()) if p.grad is not None else 0.0
                                       for name, p in model.named_parameters() if p.requires_grad}
                torch.nn.utils.clip_grad_norm_([p for p in model.parameters() if p.requires_grad], 1.0)
                optimizer.step()
                optimizer.zero_grad(set_to_none=True)
                updates += 1
            if (qi + 1) % 25 == 0:
                print(f"epoch {epoch} questions {qi + 1}/{len(examples)} loss={np.mean(losses[-25:]):.5f}", flush=True)
        training_seconds = time.monotonic() - epoch_start
        trained_state = adapter_state(model)
        torch.save({"format": "edge1_joint_pair_v1", "mode": args.mode,
                    "epoch": epoch, "config": manifest, "state_dict": trained_state},
                   output / f"trained_epoch_{epoch:03d}_checkpoint.pt")
        validation_start = time.monotonic()
        metrics, rows = evaluate_model(model, val_packets, texts, locations, edges, args.pool_size,
                                       args.eval_batch_size, device)
        write_json_atomic(output / f"validation_epoch_{epoch:03d}.json", metrics)
        write_jsonl_atomic(output / f"validation_epoch_{epoch:03d}_predictions.jsonl", rows)
        history.append({"epoch": epoch, "mean_question_loss": float(np.mean(losses)),
                        "optimizer_steps": updates, "training_seconds": training_seconds,
                        "validation_seconds": time.monotonic() - validation_start,
                        "validation": metrics})
        if bank_schedules:
            history[-1]["negative_draw_sha256"] = sha256(draw_path)
        key = (metrics["open"]["open_pair_exact"], metrics["open"]["conditional_open_exact"][0])
        if key > best_key:
            best_key, best_epoch, best_state = key, epoch, adapter_state(model)

    checkpoint = {"format": "edge1_joint_pair_v1", "mode": args.mode,
                  "model_path": str(joint_model_path), "epoch": best_epoch,
                  "config": manifest, "state_dict": best_state}
    torch.save(checkpoint, output / "best_checkpoint.pt")
    final_state = adapter_state(model)
    changes = {name: float((final_state[name].float() - initial_state[name].float()).norm().item())
               for name in final_state}
    # Strict adapter/head reload and exact inference reproduction on smoke pair.
    reloaded = load_pair_checkpoint(checkpoint, device)
    load_adapter_state(model, best_state)
    model.eval()
    with torch.no_grad():
        left = model.score([smoke_packet["question"]], [pair], torch.tensor([base_value], device=device), texts, device)
        right = reloaded.score([smoke_packet["question"]], [pair], torch.tensor([base_value], device=device), texts, device)
    reload_error = float((left - right).abs().item())
    if reload_error > 1e-6:
        raise RuntimeError(f"Checkpoint reload mismatch: {reload_error}")
    auxiliary_packets = [packet for packet in validation_packets(target_count=None)
                         if len(packet["gold_ids"]) != 2]
    auxiliary_start = time.monotonic()
    auxiliary, auxiliary_rows = evaluate_auxiliary_groups(
        model, auxiliary_packets, texts, args.pool_size, args.eval_batch_size, device)
    write_jsonl_atomic(output / "validation_auxiliary_best_predictions.jsonl", auxiliary_rows)
    report = {"manifest": manifest, "smoke": {"symmetry_error": symmetry_error,
              "epoch0_base_score_error": baseline_error, "checkpoint_reload_error": reload_error},
              "gradient_norms_first_update": gradient_report,
              "parameter_change_norms": changes, "best_epoch": best_epoch,
              "auxiliary_validation": auxiliary,
              "auxiliary_validation_seconds": time.monotonic() - auxiliary_start,
              "elapsed_seconds": time.monotonic() - run_start,
              "peak_cuda_memory_bytes": torch.cuda.max_memory_allocated(),
              "selection_rule": "open exact; ties select the earlier epoch; epoch 0 eligible",
              "history": history}
    write_json_atomic(output / "training_report.json", report)
    print(json.dumps({"best_epoch": best_epoch, "history": history}, indent=2), flush=True)


def command_model_smoke(args: argparse.Namespace) -> None:
    """Load the real local checkpoint and exercise B/C invariants on one pair."""
    if not torch.cuda.is_available():
        raise RuntimeError("CUDA is required for the real-model smoke test")
    device = torch.device("cuda")
    torch.manual_seed(20261209)
    packet = validation_packets()[0]
    texts = load_texts()
    pair = enumerate_pairs(packet, 24)[0]
    logits = base_logit_map(packet)
    base = torch.tensor([logits[pair[0]] + logits[pair[1]]], device=device)
    report = {"gpu": torch.cuda.get_device_name(0), "pair": list(pair), "modes": {}}
    joint_model_path = Path(args.joint_model_path).resolve()
    for mode in ("B", "C"):
        model = JointPairRanker(joint_model_path, mode, device, edge_features=args.edge_features)
        summary = trainable_summary(model)
        optimizer = torch.optim.AdamW([p for p in model.parameters() if p.requires_grad], lr=2e-5)
        model.eval()
        with torch.no_grad():
            normal = model.score([packet["question"]], [pair], base, texts, device)
            swapped = model.score([packet["question"]], [(pair[1], pair[0])], base, texts, device)
        baseline_error = float((normal - base).abs().item())
        symmetry_error = float((normal - swapped).abs().item())
        # First update opens the zero-initialized terminal layer; the second must
        # propagate into the upstream head and, for C, the LoRA adapters.
        gradient_passes = []
        for _ in range(2):
            model.train()
            optimizer.zero_grad(set_to_none=True)
            value = model.score([packet["question"]], [pair], base, texts, device)
            F.softplus(-value).backward()
            gradient_passes.append({name: float(p.grad.float().norm().item()) if p.grad is not None else 0.0
                                    for name, p in model.named_parameters() if p.requires_grad})
            optimizer.step()
        if baseline_error > 1e-5 or symmetry_error > 1e-6:
            raise RuntimeError(f"{mode} invariant failure")
        if mode == "C" and not any(value > 0 for name, value in gradient_passes[1].items()
                                    if ".lora_" in name):
            raise RuntimeError("LoRA adapters received no gradient on the second backward pass")
        report["modes"][mode] = {"trainable": summary, "edge_features": model.edge_feature_config(),
                                  "epoch0_base_error": baseline_error,
                                  "symmetry_error": symmetry_error,
                                  "first_gradient_norms": gradient_passes[0],
                                  "second_gradient_norms": gradient_passes[1]}
        del model, optimizer
        torch.cuda.empty_cache()
    write_json_atomic(Path(args.output), report)
    print(json.dumps(report, indent=2), flush=True)


def command_supervision_smoke(args: argparse.Namespace) -> None:
    """Exercise the new fixed-negative/listwise path on the real 4B model."""
    if not torch.cuda.is_available():
        raise RuntimeError("CUDA is required for the supervision smoke test")
    device = torch.device("cuda")
    torch.manual_seed(20261210)
    packets = read_jsonl(Path(args.candidates))
    manifest_rows = {row["draft_id"]: row for row in read_jsonl(Path(args.negative_manifest))}
    texts = load_texts()
    locations = load_node_locations()
    packet = next(packet for packet in packets if packet["draft_id"] in manifest_rows)
    gold = canonical_pair(*packet["gold_ids"])
    _, shared, _ = training_examples(packet, texts, locations, 24, 8)
    mixed = [canonical_pair(*item["ids"])
             for item in manifest_rows[packet["draft_id"]]["negatives"]]
    if len(shared) != 8 or len(mixed) != 8:
        raise RuntimeError("Smoke question does not have both complete negative sets")

    synthetic = torch.tensor([1.0, 0.4, -0.2, 0.8])
    original_loss = pair_set_loss(synthetic, "listwise")
    raised_loss = pair_set_loss(synthetic + torch.tensor([0.5, 0.0, 0.0, 0.0]), "listwise")
    permuted_loss = pair_set_loss(synthetic[[0, 3, 1, 2]], "listwise")
    if not (torch.isfinite(original_loss) and raised_loss < original_loss and
            torch.allclose(original_loss, permuted_loss, rtol=1e-6, atol=1e-7)):
        raise RuntimeError("Listwise loss invariants failed")

    model_path = Path(args.joint_model_path).resolve()
    model = JointPairRanker(model_path, "B", device, edge_features=args.edge_features)
    optimizer = torch.optim.AdamW([p for p in model.parameters() if p.requires_grad], lr=1e-4)
    pairs = [gold] + shared
    logits = base_logit_map(packet)
    base = torch.tensor([logits[a] + logits[b] for a, b in pairs], device=device)
    model.train()
    optimizer.zero_grad(set_to_none=True)
    before = adapter_state(model)
    scores = model.score([packet["question"]] * len(pairs), pairs, base, texts, device)
    loss = pair_set_loss(scores, "listwise")
    loss.backward()
    gradients = {name: float(parameter.grad.float().norm().item())
                 if parameter.grad is not None else 0.0
                 for name, parameter in model.named_parameters() if parameter.requires_grad}
    if not any(value > 0 for value in gradients.values()):
        raise RuntimeError("The listwise smoke update produced no trainable gradient")
    optimizer.step()
    state = adapter_state(model)
    parameter_delta = sum(float((state[name].float() - before[name].float()).norm().item())
                          for name in before)
    model.eval()
    with torch.no_grad():
        normal = model.score([packet["question"]], [gold], base[:1], texts, device)
        swapped = model.score([packet["question"]], [(gold[1], gold[0])], base[:1], texts, device)
    symmetry_error = float((normal - swapped).abs().item())
    expected_score = normal.detach().cpu()
    feature_config = model.edge_feature_config()
    del optimizer, model
    torch.cuda.empty_cache()

    reloaded = load_pair_checkpoint({"format": "edge1_joint_pair_v1", "model_path": str(model_path),
                                     "mode": "B", "config": {"edge_features": feature_config},
                                     "state_dict": state}, device)
    with torch.no_grad():
        actual_score = reloaded.score([packet["question"]], [gold], base[:1], texts, device).cpu()
    reload_error = float((expected_score - actual_score).abs().item())
    if symmetry_error > 1e-6 or reload_error > 1e-6 or parameter_delta <= 0:
        raise RuntimeError(f"Supervision smoke failed: symmetry={symmetry_error}, "
                           f"reload={reload_error}, delta={parameter_delta}")
    report = {
        "gpu": torch.cuda.get_device_name(0), "draft_id": packet["draft_id"],
        "shared_negatives": len(shared), "mixed_negatives": len(mixed), "edge_features": feature_config,
        "listwise_loss": float(original_loss), "listwise_loss_after_raising_gold": float(raised_loss),
        "negative_permutation_error": float((original_loss - permuted_loss).abs()),
        "training_loss": float(loss.detach().cpu()), "gradient_norms": gradients,
        "head_parameter_delta": parameter_delta, "symmetry_error": symmetry_error,
        "checkpoint_reload_error": reload_error,
        "negative_manifest_sha256": sha256(Path(args.negative_manifest)),
    }
    write_json_atomic(Path(args.output), report)
    print(json.dumps(report, indent=2), flush=True)


def command_benchmark(args: argparse.Namespace) -> None:
    if not torch.cuda.is_available():
        raise RuntimeError("CUDA required")
    device = torch.device("cuda")
    packets = validation_packets()[:args.queries]
    texts = load_texts()
    locations = load_node_locations()
    nodes = {node for packet in packets for node in packet["rrf_pool"]}
    edges = load_adjacency(nodes)
    model = JointPairRanker(Path(args.joint_model_path).resolve(), args.mode, device,
                            edge_features=args.edge_features)
    started = time.monotonic()
    metrics, _ = evaluate_model(model, packets, texts, locations, edges, 24, 16, device)
    report = {"mode": args.mode, "edge_features": model.edge_feature_config(),
              "queries": len(packets), "pairs_per_query": 276,
              "seconds": time.monotonic() - started, "metrics": metrics,
              "gpu": torch.cuda.get_device_name(0)}
    write_json_atomic(Path(args.output), report)
    print(json.dumps(report, indent=2), flush=True)


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser()
    commands = root.add_subparsers(dest="command", required=True)
    baseline = commands.add_parser("baseline")
    baseline.add_argument("--output", required=True)
    baseline.add_argument("--pool-size", type=int, default=24)
    baseline.set_defaults(func=command_baseline)
    prepare = commands.add_parser("prepare-train")
    prepare.add_argument("--output", required=True)
    prepare.add_argument("--batch-size", type=int, default=32)
    prepare.add_argument("--force", action="store_true")
    prepare.add_argument("--retrieval-only", action="store_true")
    prepare.set_defaults(func=command_prepare)
    negatives = commands.add_parser("prepare-negatives")
    negatives.add_argument("--candidates", required=True)
    negatives.add_argument("--output", required=True)
    negatives.add_argument("--pool-size", type=int, default=24)
    negatives.set_defaults(func=command_prepare_negatives)
    train = commands.add_parser("train")
    train.add_argument("--mode", choices=("B", "C"), required=True)
    train.add_argument("--candidates", required=True)
    train.add_argument("--output", required=True)
    train.add_argument("--pool-size", type=int, default=24)
    train.add_argument("--negatives", type=int, default=8)
    train.add_argument("--epochs", type=int, default=1)
    train.add_argument("--learning-rate", type=float, default=2e-5)
    train.add_argument("--lora-learning-rate", type=float, default=1e-5)
    train.add_argument("--gradient-accumulation", type=int, default=8)
    train.add_argument("--eval-batch-size", type=int, default=16)
    train.add_argument("--seed", type=int, default=20261209)
    train.add_argument("--joint-model-path", default=str(MODEL_PATH))
    train.add_argument("--loss-type", choices=("pairwise", "listwise"), default="pairwise")
    train.add_argument("--negative-policy", choices=("shared", "mixed", "bank"), default="shared")
    train.add_argument("--negative-manifest")
    train.add_argument("--negative-bank", help="Train-only audited bank for per-epoch stratified draws")
    train.set_defaults(func=command_train)
    smoke = commands.add_parser("model-smoke")
    smoke.add_argument("--output", required=True)
    smoke.add_argument("--joint-model-path", default=str(MODEL_PATH))
    smoke.set_defaults(func=command_model_smoke)
    supervision_smoke = commands.add_parser("supervision-smoke")
    supervision_smoke.add_argument("--candidates", required=True)
    supervision_smoke.add_argument("--negative-manifest", required=True)
    supervision_smoke.add_argument("--output", required=True)
    supervision_smoke.add_argument("--joint-model-path", default=str(MODEL_PATH))
    supervision_smoke.set_defaults(func=command_supervision_smoke)
    benchmark = commands.add_parser("benchmark")
    benchmark.add_argument("--mode", choices=("B", "C"), default="C")
    benchmark.add_argument("--queries", type=int, default=10)
    benchmark.add_argument("--output", required=True)
    benchmark.add_argument("--joint-model-path", default=str(MODEL_PATH))
    benchmark.set_defaults(func=command_benchmark)
    for subcommand in (train, smoke, supervision_smoke, benchmark):
        subcommand.add_argument("--edge-features", choices=("none", "structural"), default="none",
                                help="add query-conditioned unordered document, page and modality features")
    return root


def main() -> None:
    args = parser().parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
