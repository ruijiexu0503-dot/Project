#!/usr/bin/env python3
"""Train the frozen-encoder Gold200 ranker with reachable, claim-labelled states."""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass, field
import hashlib
from itertools import combinations
import json
from pathlib import Path
import random

import torch
import torch.nn.functional as F

from checkpoint import save_checkpoint
from losses import multi_positive_ranking_loss
from model import DynamicEdgeConfig, DynamicEdgeRanker
from route_graph import RouteGraph
from state_supervision import claim_supports, load_reviews, partial_claim_counts, reversed_preferences, state_gains

DATASETS = Path(__file__).resolve().parents[2] / "datasets"
DEFAULT_NODES = (
    DATASETS / "nodefirst_qa_scale300_20261119_snapshot_d/snapshot_D_formal_canonical_nodes.jsonl",
    DATASETS / "nodefirst_qa_scale300_20261117/snapshot_C_canonical_nodes.jsonl",
)


def load_tokenizer(model_path, padding_side):
    from transformers import AutoTokenizer, PreTrainedTokenizerFast
    try:
        return AutoTokenizer.from_pretrained(
            model_path, local_files_only=True, trust_remote_code=True,
            padding_side=padding_side)
    except ImportError:
        tokenizer_file = Path(model_path) / "tokenizer.json"
        config_file = Path(model_path) / "tokenizer_config.json"
        if not tokenizer_file.exists() or not config_file.exists():
            raise
        config = json.loads(config_file.read_text(encoding="utf-8"))
        special = {key: config[key] for key in ("bos_token", "eos_token", "unk_token", "pad_token")
                   if config.get(key)}
        tokenizer = PreTrainedTokenizerFast(tokenizer_file=str(tokenizer_file), **special)
        tokenizer.padding_side = padding_side
        tokenizer.model_max_length = config.get("model_max_length", tokenizer.model_max_length)
        return tokenizer


def rows(path):
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def sha(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def embed(texts, model_path, batch, device):
    from transformers import AutoModel

    tokenizer = load_tokenizer(model_path, "left")
    bf16 = torch.device(device).type == "cuda" and torch.cuda.is_bf16_supported()
    options = dict(local_files_only=True, trust_remote_code=True,
                   torch_dtype=torch.bfloat16 if bf16 else torch.float32)
    try:
        model = AutoModel.from_pretrained(model_path, attn_implementation="sdpa", **options)
    except (TypeError, ValueError):
        model = AutoModel.from_pretrained(model_path, **options)
    model = model.to(device).eval()
    embeddings = []
    with torch.inference_mode():
        for start in range(0, len(texts), batch):
            inputs = tokenizer(texts[start:start + batch], padding=True, truncation=True,
                               max_length=512, return_tensors="pt").to(device)
            if getattr(model.config, "use_cache", None) is not None:
                inputs["use_cache"] = False
            # The tokenizer left-pads every sequence, so its last token is effective.
            last = model(**inputs).last_hidden_state[:, -1]
            embeddings.append(F.normalize(last.float(), p=2, dim=1).cpu())
    return torch.cat(embeddings)


@dataclass
class Corpus:
    node_ids: list
    node_meta: dict
    vectors: torch.Tensor
    graph: RouteGraph
    index: dict = field(init=False)

    def __post_init__(self):
        self.index = {node: i for i, node in enumerate(self.node_ids)}
        if len(self.index) != len(self.node_ids) or self.vectors.shape[0] != len(self.index):
            raise ValueError("canonical nodes and embedding rows must be one-to-one")


@dataclass(frozen=True)
class Sample:
    selected: tuple
    candidates: tuple
    gains: tuple
    claim_counts: tuple = ()


def read_canonical_nodes(paths, documents):
    nodes = {}
    for path in paths:
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                row = json.loads(line)
                if row["document_id"] not in documents:
                    continue
                node = row["canonical_node_id"]
                content = (row["content_text"] or "").strip()
                if not content:
                    continue
                entry = {"doc": row["document_id"], "page": row["page_number"], "text": content}
                if node in nodes and nodes[node] != entry:
                    raise ValueError(f"conflicting canonical content for {node}")
                nodes[node] = entry
    return nodes


def propose(dense_ids, selected, graph, node_index, dense_k):
    """Use the same dense shortlist and selected nodes' outgoing edges at fit and rollout."""
    seen = set(selected)
    candidates = []
    for node in dense_ids[:dense_k]:
        if node in node_index and node not in seen:
            candidates.append(node)
            seen.add(node)
    for source in sorted(selected):
        for node in graph.targets(source):
            if node in node_index and node not in seen:
                candidates.append(node)
                seen.add(node)
    return candidates


def dense_shortlist(similarities, corpus, dense_k):
    indices = torch.argsort(similarities, descending=True, stable=True)[:dense_k].tolist()
    return [corpus.node_ids[index] for index in indices]


def forward_state(model, query, selected, candidates, corpus, similarities, device):
    routes = corpus.graph.routes(selected, candidates, corpus.node_meta)
    ids = [corpus.index[node] for node in candidates]
    target = corpus.vectors[ids].to(device)
    width = max(1, max(map(len, routes), default=0))
    source = target.new_zeros((len(candidates), width, target.shape[-1]))
    features = target.new_zeros((len(candidates), width, model.config.edge_feature_dim))
    mask = torch.zeros(source.shape[:2], dtype=torch.bool, device=device)
    for i, incoming in enumerate(routes):
        if incoming:
            n = len(incoming)
            source[i, :n] = corpus.vectors[[corpus.index[u] for u, _ in incoming]].to(device)
            features[i, :n] = target.new_tensor([values for _, values in incoming])
            mask[i, :n] = True
    history = corpus.vectors[[corpus.index[node] for node in selected]].to(device)
    return model(
        query_embedding=query.reshape(1, -1).to(device),
        selected_content=history.unsqueeze(0),
        selected_mask=torch.ones((1, len(selected)), dtype=torch.bool, device=device),
        target_content=target.unsqueeze(0), source_content=source.unsqueeze(0),
        route_features=features.unsqueeze(0), route_mask=mask.unsqueeze(0),
        dense_similarity=similarities[ids].to(device).unsqueeze(0),
        dense_similarity_mask=torch.ones((1, len(candidates)), dtype=torch.bool, device=device),
        return_diagnostics=False,
    )


def _ordered_losses(scores, levels):
    labels = torch.tensor([[-1 if value is None else value for value in levels]], device=scores.device)
    grades = sorted(set(levels) - {None})
    for grade in grades[1:]:
        lower = (labels >= 0) & (labels < grade)
        loss, _ = multi_positive_ranking_loss(scores, labels == grade, lower)
        yield loss


def state_loss(scores, gains, claim_counts=()):
    """Compare gain grades, and partial Gold targets with different audited claim counts."""
    losses = list(_ordered_losses(scores, gains))
    if claim_counts:
        losses.extend(_ordered_losses(scores, claim_counts))
    if not losses:
        raise ValueError("ranking requires two distinct judged gains or partial claim counts")
    return torch.stack(losses).mean()


def make_samples(records, corpus, query_vectors, reviews, dense_k, output_k):
    groups = {}
    counts = Counter(dict.fromkeys(("usable_states", "usable_nonempty_states",
                                    "states_with_route_to_judged_candidate", "states_with_graded_gain_pairs",
                                    "states_with_partial_claim_pairs"), 0))
    for qi, record in enumerate(records):
        similarities = corpus.vectors @ query_vectors[qi]
        dense = dense_shortlist(similarities, corpus, dense_k)
        by_state = reviews.get(record["draft_id"], {})
        supports = claim_supports(record)
        gold = sorted(set().union(*supports))
        # Annotated histories determine which states to inspect, never their candidates.
        requested = {frozenset(), *by_state}
        if dense:
            requested.add(frozenset(dense[:1]))
        for size in range(1, min(len(gold), output_k - 1) + 1):
            requested.update(frozenset(ids) for ids in combinations(gold, size))

        # Test every reviewed state for an actual discovery sequence. Intermediate
        # subsets are needed if a reviewed history includes non-Gold nodes.
        necessary = set()
        for state in requested:
            if len(state) < output_k:
                for size in range(len(state) + 1):
                    necessary.update(map(frozenset, combinations(sorted(state), size)))
        proposals = {}
        samples = []
        preferences = []
        for state in sorted(necessary, key=lambda ids: (len(ids), sorted(ids))):
            if state and not any(node in proposals.get(state - {node}, ()) for node in state):
                continue
            selected = tuple(sorted(state))
            candidates = tuple(propose(dense, selected, corpus.graph, corpus.index, dense_k))
            proposals[state] = candidates
            if state not in requested:
                continue
            review = by_state.get(state, {})
            gains = tuple(state_gains(supports, selected, candidates, review))
            counts["review_labels_retrieved"] += len(set(candidates) & review.keys())
            counts["reachable_states"] += 1
            counts["unknown_candidate_labels"] += gains.count(None)
            counts["judged_candidate_labels"] += len(gains) - gains.count(None)
            claim_counts = tuple(partial_claim_counts(supports, selected, candidates, review))
            has_gain_pair = len(set(gains) - {None}) >= 2
            has_claim_pair = len(set(claim_counts) - {None}) >= 2
            if has_gain_pair or has_claim_pair:
                samples.append(Sample(selected, candidates, gains, claim_counts))
                preferences.append((selected, dict(zip(candidates, gains))))
                counts["states_with_graded_gain_pairs"] += has_gain_pair
                counts["states_with_partial_claim_pairs"] += has_claim_pair
                participants = {
                    node for node, grade, count in zip(candidates, gains, claim_counts)
                    if (has_gain_pair and grade is not None) or (has_claim_pair and count is not None)
                }
                counts["states_with_route_to_judged_candidate"] += any(
                    participants.intersection(corpus.graph.targets(source)) for source in selected
                )
                counts["usable_nonempty_states"] += bool(selected)
                counts["usable_states"] += 1
        counts["review_labels_total"] += sum(map(len, by_state.values()))
        counts["unreachable_review_states"] += len(by_state.keys() - proposals.keys())
        counts["reviewed_reversals_before_retrieval"] += reversed_preferences(by_state.items())
        counts["reversals_after_retrieval"] += reversed_preferences(preferences)
        if samples:
            groups[qi] = samples
    counts["questions_with_supervision"] = len(groups)
    counts["questions_total"] = len(records)
    return groups, dict(counts)


@torch.inference_mode()
def rollout(model, query, corpus, dense_k, output_k, device):
    similarities = corpus.vectors @ query
    dense = dense_shortlist(similarities, corpus, dense_k)
    selected = []
    updates = 0
    for _ in range(output_k):
        candidates = propose(dense, selected, corpus.graph, corpus.index, dense_k)
        if not candidates:
            break
        result = forward_state(model, query, selected, candidates, corpus, similarities, device)
        updates += result["work_counts"]["route_updates"]
        selected.append(candidates[result["scores"][0].argmax().item()])
    return selected, updates


def evaluate(model, records, corpus, queries, dense_k, output_k, device):
    model.eval()
    recall, complete, updates = 0.0, 0, 0
    for record, query in zip(records, queries):
        selected, route_updates = rollout(model, query, corpus, dense_k, output_k, device)
        gold = {node["canonical_node_id"] for node in record["gold_evidence_draft"]}
        recall += len(gold.intersection(selected)) / len(gold)
        complete += gold.issubset(selected)
        updates += route_updates
    return {f"recall_at_{output_k}": recall / len(records),
            f"complete_evidence_recall_at_{output_k}": complete / len(records),
            "queries": len(records), "route_updates": updates}


def split_documents(records):
    return {entry["document_id"] for record in records for entry in record["gold_evidence_draft"]}


def prepare_split(records, nodes, external_graph, args):
    docs = split_documents(records)
    meta = {node: row for node, row in nodes.items() if row["doc"] in docs}
    for record in records:
        evidence = record["gold_evidence_draft"]
        if not evidence:
            raise ValueError(f"{record['draft_id']}: no Gold evidence")
        for entry in evidence:
            node = entry["canonical_node_id"]
            if node not in meta or meta[node]["doc"] != entry["document_id"]:
                raise ValueError(f"{record['draft_id']}: missing or mismatched canonical node {node}")
    ids = sorted(meta)
    texts = [meta[node]["text"] for node in ids] + [r["question"] for r in records]
    embedded = embed(texts, args.model, args.batch_size, args.device)
    vectors = embedded[:len(ids)]
    if external_graph is None:
        graph = RouteGraph.for_corpus(ids, meta, vectors.numpy())
    else:
        graph = RouteGraph(edge for edge in external_graph.records()
                           if edge["source_id"] in meta and edge["target_id"] in meta)
    return Corpus(ids, meta, vectors, graph), embedded[len(ids):]


def train(model, groups, corpus, queries, epochs, device, rng):
    optimizer = torch.optim.AdamW(model.parameters(), lr=2e-4, weight_decay=.01)
    order = list(groups)
    history = []
    for epoch in range(1, epochs + 1):
        model.train()
        rng.shuffle(order)
        total = 0.0
        edge_steps = 0
        for qi in order:
            query = queries[qi]
            similarities = corpus.vectors @ query
            optimizer.zero_grad(set_to_none=True)
            samples = groups[qi]
            for sample in samples:
                result = forward_state(model, query, sample.selected, sample.candidates,
                                       corpus, similarities, device)
                loss = state_loss(result["scores"], sample.gains, sample.claim_counts) / len(samples)
                loss.backward()
                total += loss.detach().item()
            # Check ranking gradients before AdamW applies weight decay.
            grad = model.edge_update[0].weight.grad
            if grad is not None and torch.count_nonzero(grad).item():
                edge_steps += 1
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0, error_if_nonfinite=True)
            optimizer.step()
        row = {"epoch": epoch, "loss": total / len(order), "optimizer_steps": len(order),
               "steps_with_edge_update_gradient": edge_steps}
        print(json.dumps(row), flush=True)
        history.append(row)
    return optimizer, history


def graph_hash(graph):
    digest = hashlib.sha256()
    for edge in graph.records():
        digest.update((json.dumps(edge, sort_keys=True) + "\n").encode())
    return digest.hexdigest()


def write_report(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True, help="directory with train.jsonl and test.jsonl")
    parser.add_argument("--model", type=Path, required=True, help="local frozen encoder")
    parser.add_argument("--out", type=Path, required=True, help="fresh run directory")
    parser.add_argument("--nodes", action="append", type=Path, help="canonical JSONL (repeatable)")
    parser.add_argument("--edges", type=Path, help="frozen directed edges JSONL")
    parser.add_argument("--reviews", type=Path, help="training state judgements JSONL")
    parser.add_argument("--epochs", type=int, default=12)
    parser.add_argument("--batch-size", type=int, default=64)
    parser.add_argument("--seed", type=int, default=17)
    parser.add_argument("--dense-k", type=int, default=48)
    parser.add_argument("--device", default="cuda" if torch.cuda.is_available() else "cpu")
    parser.add_argument("--audit-only", action="store_true")
    args = parser.parse_args()
    if min(args.epochs, args.batch_size, args.dense_k) < 1:
        parser.error("epochs, batch size, and dense k must be positive")

    training = rows(args.data / "train.jsonl")
    testing = rows(args.data / "test.jsonl")
    if not training or not testing:
        parser.error("expected a nonempty training split and test split")
    if len({r["draft_id"] for r in training + testing}) != len(training) + len(testing):
        parser.error("duplicate draft_id within or across splits")
    train_docs = split_documents(training)
    test_docs = split_documents(testing)
    if train_docs & test_docs:
        parser.error("training and test documents overlap")
    node_paths = args.nodes or DEFAULT_NODES
    review_path = args.reviews
    if review_path is None and (args.data / "reviewed_states.jsonl").is_file():
        review_path = args.data / "reviewed_states.jsonl"
    nodes = read_canonical_nodes(node_paths, train_docs | test_docs)
    reviews = load_reviews(review_path, training, [node for node, row in nodes.items() if row["doc"] in train_docs])
    external_graph = RouteGraph.from_jsonl(args.edges) if args.edges else None
    try:
        args.out.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        parser.error(f"use a fresh output directory to preserve previous runs: {args.out}")
    rng = random.Random(args.seed)
    torch.manual_seed(args.seed)
    train_corpus, train_queries = prepare_split(training, nodes, external_graph, args)
    output_k = 5
    groups, audit = make_samples(training, train_corpus, train_queries, reviews, args.dense_k, output_k)
    audit.update({"train_nodes": len(train_corpus.index), "train_documents": len(train_docs),
                  "dense_k": args.dense_k, "output_k": output_k, "encoder": str(args.model),
                  "route_policy": "external" if args.edges else "document_local_top3_adjacent2",
                  "feature_policy": "directed_provenance_v1", "unknown_labels": "masked",
                  "train_graph_edges": sum(1 for _ in train_corpus.graph.records())})
    write_report(args.out / "supervision_audit.json", audit)
    print(json.dumps(audit), flush=True)
    if args.audit_only:
        return
    if not groups:
        parser.exit(2, "No reachable state has a judged ranking pair. See supervision_audit.json.\n")

    config = DynamicEdgeConfig(input_dim=train_corpus.vectors.shape[1], dim=128, hidden=256,
                               dropout=.1, output_k=output_k)
    ranker = DynamicEdgeRanker(config=config).to(args.device)
    optimizer, history = train(ranker, groups, train_corpus, train_queries, args.epochs, args.device, rng)
    metadata = {"encoder_hash": sha(args.model / "config.json"), "encoder_hash_scope": "config.json",
                "graph_hash": graph_hash(train_corpus.graph), "data_hash": sha(args.data / "train.jsonl"),
                "review_hash": sha(review_path) if review_path else None,
                "canonical_snapshot_hashes": [sha(path) for path in node_paths],
                "random_seed": args.seed, "epochs": args.epochs, "supervision": audit}
    checkpoint_tmp = args.out / "final_checkpoint.tmp"
    save_checkpoint(checkpoint_tmp, ranker, metadata=metadata, optimizer=optimizer)
    checkpoint_tmp.replace(args.out / "final_checkpoint.pt")

    test_corpus, test_queries = prepare_split(testing, nodes, external_graph, args)
    metrics = evaluate(ranker, testing, test_corpus, test_queries, args.dense_k, output_k, args.device)
    # Preserve the frozen-embedding export's node/query ordering convention.
    all_ids = train_corpus.node_ids + test_corpus.node_ids
    index_order = sorted(range(len(all_ids)), key=all_ids.__getitem__)
    embedding_tmp = args.out / "frozen_embeddings.tmp"
    torch.save({"node_ids": [all_ids[i] for i in index_order],
                "node_vectors": torch.cat((train_corpus.vectors, test_corpus.vectors))[index_order],
                "query_vectors": torch.cat((train_queries, test_queries))}, embedding_tmp)
    embedding_tmp.replace(args.out / "frozen_embeddings.pt")
    report = {"status": "complete", "train_queries": len(training), "test_queries": len(testing),
              "train_states": audit["usable_states"], "test_nodes": len(test_corpus.index),
              "encoder_frozen": True, "a_head_enabled": False, "supervision": audit,
              "history": history, "metrics": metrics}
    write_report(args.out / "training_report.json", report)
    print(json.dumps(metrics), flush=True)


if __name__ == "__main__":
    main()
