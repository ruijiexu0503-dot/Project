#!/usr/bin/env python3
"""Train the frozen-encoder Gold200 ranker with reachable, claim-labelled states."""
from __future__ import annotations

import argparse
import copy
from collections import Counter
from dataclasses import dataclass, field
import hashlib
from itertools import combinations
import json
from pathlib import Path
import random

import numpy as np
import torch
import torch.nn.functional as F

from checkpoint import load_checkpoint, save_checkpoint
from losses import multi_positive_ranking_loss
from model import DynamicEdgeConfig, DynamicEdgeRanker
from route_graph import RouteGraph
from state_supervision import claim_supports, load_reviews, partial_claim_counts, reversed_preferences, state_gains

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


def load_preferences(path, records, allowed_nodes):
    """Load gain-free, train-only pair preferences indexed by exact state."""
    indexed = {}
    if path is None:
        return indexed
    train_ids = {row["draft_id"] for row in records}
    allowed_nodes = set(allowed_nodes)
    for line_number, row in enumerate(rows(path), 1):
        where = f"{path}:{line_number}"
        draft_id = row.get("draft_id")
        selected_list = row.get("selected_ids")
        preferred = row.get("preferred_candidate_id")
        dispreferred = row.get("dispreferred_candidate_id")
        if draft_id not in train_ids:
            raise ValueError(f"{where}: preference is not for a training query")
        if not isinstance(selected_list, list) or any(not isinstance(node, str) for node in selected_list):
            raise ValueError(f"{where}: selected_ids must be an array of node IDs")
        selected = frozenset(selected_list)
        if len(selected) != len(selected_list) or not selected <= allowed_nodes:
            raise ValueError(f"{where}: duplicate or unknown selected node")
        if preferred not in allowed_nodes or dispreferred not in allowed_nodes:
            raise ValueError(f"{where}: preference candidate is outside the training corpus")
        if preferred == dispreferred or preferred in selected or dispreferred in selected:
            raise ValueError(f"{where}: invalid preference endpoints")
        high = row.get("preferred_outcome_utility", row.get("preferred_terminal_recall"))
        low = row.get("dispreferred_outcome_utility", row.get("dispreferred_terminal_recall"))
        if not isinstance(high, (int, float)) or not isinstance(low, (int, float)) or high <= low:
            raise ValueError(f"{where}: terminal reward must strictly prefer the preferred candidate")
        indexed.setdefault(draft_id, {}).setdefault(selected, []).append((preferred, dispreferred))
    return indexed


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
    preference_pairs: tuple = ()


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
                content = (row.get("content_text") or "").strip()
                entry = {"doc": row["document_id"], "page": row["page_number"],
                         "text": content, "modality": row.get("modality", row.get("node_type"))}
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


def forward_state(model, query, selected, candidates, corpus, similarities, device,
                  return_diagnostics=False, base_scores=None):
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
    base = None if base_scores is None else torch.as_tensor(
        [base_scores[corpus.index[node]] for node in candidates], dtype=target.dtype, device=device
    ).unsqueeze(0)
    return model(
        query_embedding=query.reshape(1, -1).to(device),
        selected_content=history.unsqueeze(0),
        selected_mask=torch.ones((1, len(selected)), dtype=torch.bool, device=device),
        target_content=target.unsqueeze(0), source_content=source.unsqueeze(0),
        route_features=features.unsqueeze(0), route_mask=mask.unsqueeze(0),
        dense_similarity=similarities[ids].to(device).unsqueeze(0),
        dense_similarity_mask=torch.ones((1, len(candidates)), dtype=torch.bool, device=device),
        base_score=base,
        base_score_mask=(torch.ones((1, len(candidates)), dtype=torch.bool, device=device)
                         if base is not None else None),
        return_diagnostics=return_diagnostics,
    )


def _ordered_losses(scores, levels):
    labels = torch.tensor([[-1 if value is None else value for value in levels]], device=scores.device)
    grades = sorted(set(levels) - {None})
    for grade in grades[1:]:
        lower = (labels >= 0) & (labels < grade)
        loss, _ = multi_positive_ranking_loss(scores, labels == grade, lower)
        yield loss


def state_loss(scores, gains, claim_counts=(), preference_pairs=()):
    """Compare gain grades, and partial Gold targets with different audited claim counts."""
    losses = list(_ordered_losses(scores, gains))
    if claim_counts:
        losses.extend(_ordered_losses(scores, claim_counts))
    if preference_pairs:
        # Preserve every adjudicated pair exactly. Combining all winners and
        # losers into masks would invent unreviewed cross-pair comparisons.
        pair_losses = [F.softplus(scores[0, dispreferred] - scores[0, preferred])
                       for preferred, dispreferred in preference_pairs]
        losses.append(torch.stack(pair_losses).mean())
    if not losses:
        raise ValueError("ranking requires two distinct judged gains or partial claim counts")
    return torch.stack(losses).mean()


def make_samples(records, corpus, query_vectors, reviews, dense_k, output_k, preferences=None):
    preferences = {} if preferences is None else preferences
    groups = {}
    counts = Counter(dict.fromkeys(("usable_states", "usable_nonempty_states",
                                    "states_with_route_to_judged_candidate", "states_with_graded_gain_pairs",
                                    "states_with_partial_claim_pairs"), 0))
    for qi, record in enumerate(records):
        similarities = corpus.vectors @ query_vectors[qi]
        dense = dense_shortlist(similarities, corpus, dense_k)
        by_state = reviews.get(record["draft_id"], {})
        preference_by_state = preferences.get(record["draft_id"], {})
        supports = claim_supports(record)
        gold = sorted(set().union(*supports))
        # Annotated histories determine which states to inspect, never their candidates.
        requested = {frozenset(), *by_state, *preference_by_state}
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
        retrieved_preferences = []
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
                retrieved_preferences.append((selected, dict(zip(candidates, gains))))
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
            state_has_retrieved_preference = False
            for preferred, dispreferred in preference_by_state.get(state, ()):
                if preferred not in candidates or dispreferred not in candidates:
                    counts["unretrieved_preference_pairs"] += 1
                    continue
                pair_levels = tuple(
                    1 if node == preferred else 0 if node == dispreferred else None
                    for node in candidates
                )
                samples.append(Sample(selected, candidates, pair_levels, ()))
                preferences_for_state = {preferred: 1, dispreferred: 0}
                retrieved_preferences.append((selected, preferences_for_state))
                state_has_retrieved_preference = True
                counts["retrieved_preference_pairs"] += 1
                counts["usable_preference_states"] += 1
                counts["usable_nonempty_preference_states"] += bool(selected)
                counts["states_with_route_to_preference_candidate"] += bool(selected) and any(
                    {preferred, dispreferred}.intersection(corpus.graph.targets(source))
                    for source in selected
                )
            if state_has_retrieved_preference and not (has_gain_pair or has_claim_pair):
                counts["usable_states"] += 1
                counts["usable_nonempty_states"] += bool(selected)
        counts["review_labels_total"] += sum(map(len, by_state.values()))
        counts["preference_pairs_total"] += sum(map(len, preference_by_state.values()))
        counts["unreachable_review_states"] += len(by_state.keys() - proposals.keys())
        counts["reviewed_reversals_before_retrieval"] += reversed_preferences(by_state.items())
        counts["reversals_after_retrieval"] += reversed_preferences(retrieved_preferences)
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


def prepare_split(records, nodes, external_graph, args, frozen_node_vectors=None,
                  frozen_query_vectors=None, all_qa_index=None, corpus_documents=None):
    docs = split_documents(records) if corpus_documents is None else set(corpus_documents)
    meta = {node: row for node, row in nodes.items() if row["doc"] in docs}
    for record in records:
        evidence = record["gold_evidence_draft"]
        if not evidence:
            raise ValueError(f"{record['draft_id']}: no Gold evidence")
        for entry in evidence:
            node = entry["canonical_node_id"]
            if node not in meta or meta[node]["doc"] != entry["document_id"]:
                raise ValueError(f"{record['draft_id']}: missing or mismatched canonical node {node}")
    # Dict insertion order is the canonical JSONL order and therefore the exact
    # row order of the frozen embedding export.
    ids = list(meta)
    if frozen_node_vectors is None:
        if args.model is None:
            raise ValueError("--model is required when frozen vectors are not supplied")
        texts = [meta[node]["text"] for node in ids] + [r["question"] for r in records]
        embedded = embed(texts, args.model, args.batch_size, args.device)
        vectors = embedded[:len(ids)]
        queries = embedded[len(ids):]
    else:
        canonical_index = args._canonical_index
        vectors = torch.from_numpy(np.asarray(
            frozen_node_vectors[[canonical_index[node] for node in ids]], dtype=np.float32
        ).copy())
        if frozen_query_vectors is None or all_qa_index is None:
            raise ValueError("frozen query vectors and all-QA index are required together")
        queries = torch.from_numpy(np.asarray(
            frozen_query_vectors[[all_qa_index[r["draft_id"]] for r in records]], dtype=np.float32
        ).copy())
    if external_graph is None:
        graph = RouteGraph.for_corpus(ids, meta, vectors.numpy())
    else:
        graph = RouteGraph(edge for edge in external_graph.records()
                           if edge["source_id"] in meta and edge["target_id"] in meta)
    if vectors.shape[1] != queries.shape[1]:
        raise ValueError("node/query frozen embedding dimensions differ")
    return Corpus(ids, meta, vectors, graph), queries


def _gradient_norm(model, prefixes):
    values = [parameter.grad.detach().float().pow(2).sum()
              for name, parameter in model.named_parameters()
              if any(name.startswith(prefix) for prefix in prefixes) and parameter.grad is not None]
    return float(torch.stack(values).sum().sqrt().item()) if values else 0.0


def _parameter_snapshot(model):
    return {name: value.detach().cpu().clone() for name, value in model.named_parameters()}


def _parameter_deltas(before, model):
    groups = {"edge_base": ("edge_base",), "edge_update": ("edge_update", "state_to_edge"),
              "state_encoder": ("state_mlp", "state_norm", "empty_state")}
    result = {}
    current = dict(model.named_parameters())
    for label, prefixes in groups.items():
        squared = [
            (current[name].detach().cpu() - old).float().pow(2).sum()
            for name, old in before.items() if any(name.startswith(prefix) for prefix in prefixes)
        ]
        result[label] = float(torch.stack(squared).sum().sqrt().item()) if squared else 0.0
    return result


def train(model, groups, corpus, queries, epochs, device, rng, validation_callback=None):
    optimizer = torch.optim.AdamW(model.parameters(), lr=2e-4, weight_decay=.01)
    order = list(groups)
    history = []
    best = None
    for epoch in range(1, epochs + 1):
        model.train()
        rng.shuffle(order)
        total = 0.0
        nonzero_steps = Counter()
        gradient_sums = Counter()
        for qi in order:
            query = queries[qi]
            similarities = corpus.vectors @ query
            optimizer.zero_grad(set_to_none=True)
            samples = groups[qi]
            for sample in samples:
                result = forward_state(model, query, sample.selected, sample.candidates,
                                       corpus, similarities, device)
                loss = state_loss(result["scores"], sample.gains, sample.claim_counts,
                                  sample.preference_pairs) / len(samples)
                loss.backward()
                total += loss.detach().item()
            # Check ranking gradients before AdamW applies weight decay.
            measured = {
                "edge_base": _gradient_norm(model, ("edge_base",)),
                "edge_update": _gradient_norm(model, ("edge_update", "state_to_edge")),
                "state_encoder": _gradient_norm(model, ("state_mlp", "state_norm", "empty_state")),
            }
            for label, value in measured.items():
                gradient_sums[label] += value
                nonzero_steps[label] += value > 0
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0, error_if_nonfinite=True)
            optimizer.step()
        row = {"epoch": epoch, "loss": total / len(order), "optimizer_steps": len(order),
               "nonzero_gradient_steps": dict(nonzero_steps),
               "mean_preclip_gradient_norm": {
                   key: gradient_sums[key] / len(order) for key in measured
               }}
        if validation_callback is not None:
            row["validation"] = validation_callback(model)
            key = (row["validation"][f"complete_evidence_recall_at_{model.config.output_k}"],
                   row["validation"][f"recall_at_{model.config.output_k}"])
            if best is None or key > best["key"]:
                best = {"key": key, "epoch": epoch,
                        "model_state": copy.deepcopy(model.state_dict()),
                        "metrics": dict(row["validation"])}
        print(json.dumps(row), flush=True)
        history.append(row)
    return optimizer, history, best


def graph_hash(graph):
    digest = hashlib.sha256()
    for edge in graph.records():
        digest.update((json.dumps(edge, sort_keys=True) + "\n").encode())
    return digest.hexdigest()


@torch.inference_mode()
def edge_probe(model, groups, corpus, queries, device):
    """Capture one routed edge under its state and under a different query."""
    model.eval()
    for qi, samples in groups.items():
        for sample in samples:
            if not sample.selected:
                continue
            similarities = corpus.vectors @ queries[qi]
            result = forward_state(model, queries[qi], sample.selected, sample.candidates,
                                   corpus, similarities, device, return_diagnostics=True)
            route_positions = result["route_mask"].nonzero()
            if not len(route_positions):
                continue
            position = tuple(route_positions[0].tolist())
            dynamic = result["dynamic_edge"][position].detach().cpu()
            base = result["e0"][position].detach().cpu()
            other_qi = next((index for index in groups if index != qi), qi)
            other_similarities = corpus.vectors @ queries[other_qi]
            alternate = forward_state(model, queries[other_qi], sample.selected, sample.candidates,
                                      corpus, other_similarities, device, return_diagnostics=True)
            alternate_dynamic = alternate["dynamic_edge"][position].detach().cpu()
            _, candidate_index, route_index = position
            incoming = corpus.graph.routes(sample.selected, sample.candidates, corpus.node_meta)
            source_id = incoming[candidate_index][route_index][0]
            state_dynamic = None
            extra = next((node for node in corpus.node_ids
                          if node not in sample.selected and node not in sample.candidates), None)
            if extra is not None and len(sample.selected) < model.config.output_k:
                alternate_selected = tuple(sample.selected) + (extra,)
                state_result = forward_state(
                    model, queries[qi], alternate_selected, sample.candidates,
                    corpus, similarities, device, return_diagnostics=True)
                alternate_incoming = corpus.graph.routes(
                    alternate_selected, sample.candidates, corpus.node_meta)
                source_positions = [index for index, (source, _) in
                                    enumerate(alternate_incoming[candidate_index]) if source == source_id]
                if source_positions:
                    state_dynamic = state_result["dynamic_edge"][
                        0, candidate_index, source_positions[0]].detach().cpu()
            return {
                "query_index": qi,
                "alternate_query_index": other_qi,
                "selected_ids": list(sample.selected),
                "candidate_id": sample.candidates[candidate_index],
                "source_id": source_id,
                "base": base,
                "dynamic": dynamic,
                "alternate_dynamic": alternate_dynamic,
                "query_conditioned_l2": float((dynamic - alternate_dynamic).norm().item()),
                "state_conditioned_l2": (float((dynamic - state_dynamic).norm().item())
                                          if state_dynamic is not None else None),
            }
    return None


def probe_summary(before, after):
    if before is None or after is None:
        return {"available": False}
    same = (before["source_id"], before["candidate_id"]) == (after["source_id"], after["candidate_id"])
    return {
        "available": True,
        "same_edge": same,
        "source_id": after["source_id"],
        "candidate_id": after["candidate_id"],
        "edge_base_training_change_l2": float((before["base"] - after["base"]).norm().item()),
        "dynamic_edge_training_change_l2": float((before["dynamic"] - after["dynamic"]).norm().item()),
        "dynamic_edge_query_conditioning_l2_before": before["query_conditioned_l2"],
        "dynamic_edge_query_conditioning_l2_after": after["query_conditioned_l2"],
        "dynamic_edge_state_conditioning_l2_before": before["state_conditioned_l2"],
        "dynamic_edge_state_conditioning_l2_after": after["state_conditioned_l2"],
    }


def write_report(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def canonical_order(paths):
    order = []
    for path in paths:
        for row in rows(path):
            order.append(row["canonical_node_id"])
    if len(order) != len(set(order)):
        raise ValueError("canonical inputs contain duplicate node IDs")
    return order


def filtered_route_graph(path, allowed):
    if path is None:
        return None
    allowed = set(allowed)
    def retained():
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                row = json.loads(line)
                if row["source_id"] in allowed and row["target_id"] in allowed:
                    yield row
    return RouteGraph(retained())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True,
                        help="directory with train.jsonl, validation.jsonl and test.jsonl")
    parser.add_argument("--model", type=Path, help="local encoder; fallback only")
    parser.add_argument("--out", type=Path, required=True, help="fresh run directory")
    parser.add_argument("--nodes", action="append", type=Path, required=True,
                        help="canonical JSONL (repeatable); no legacy Gold200 default")
    parser.add_argument("--edges", type=Path, help="frozen directed edges JSONL")
    parser.add_argument("--reviews", type=Path, help="training state judgements JSONL")
    parser.add_argument("--no-reviews", action="store_true",
                        help="disable reviewed Gain labels, including data-directory auto-discovery")
    parser.add_argument("--preferences", type=Path,
                        help="gain-free pair preferences from retrieval outcomes")
    parser.add_argument("--node-vectors", type=Path, help="frozen vectors in canonical JSONL order")
    parser.add_argument("--query-vectors", type=Path, help="frozen vectors in --all-qa order")
    parser.add_argument("--all-qa", type=Path, help="complete QA JSONL defining query-vector order")
    parser.add_argument("--init-checkpoint", type=Path,
                        help="strict compatible DynamicEdge checkpoint to fine-tune")
    parser.add_argument("--train-corpus-source", type=Path,
                        help="optional full training split defining the retrieval corpus during a QA smoke subset")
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
    validation = rows(args.data / "validation.jsonl")
    testing = rows(args.data / "test.jsonl")
    all_split_records = training + validation + testing
    if not training or not validation or not testing:
        parser.error("expected nonempty train, validation, and test splits")
    if len({r["draft_id"] for r in all_split_records}) != len(all_split_records):
        parser.error("duplicate draft_id within or across splits")
    train_docs = split_documents(training)
    validation_docs = split_documents(validation)
    test_docs = split_documents(testing)
    if train_docs & validation_docs or train_docs & test_docs or validation_docs & test_docs:
        parser.error("document leakage across train/validation/test")
    train_corpus_docs = train_docs
    if args.train_corpus_source:
        train_corpus_docs = split_documents(rows(args.train_corpus_source))
        if not train_docs <= train_corpus_docs:
            parser.error("smoke training documents are not contained in --train-corpus-source")
        if train_corpus_docs & (validation_docs | test_docs):
            parser.error("--train-corpus-source leaks validation/test documents")
    node_paths = args.nodes
    if args.no_reviews and args.reviews is not None:
        parser.error("--no-reviews and --reviews are mutually exclusive")
    review_path = None if args.no_reviews else args.reviews
    if not args.no_reviews and review_path is None and (args.data / "reviewed_states.jsonl").is_file():
        review_path = args.data / "reviewed_states.jsonl"
    preference_path = args.preferences
    if preference_path is None and (args.data / "retrieval_outcome_preferences.jsonl").is_file():
        preference_path = args.data / "retrieval_outcome_preferences.jsonl"
    nodes = read_canonical_nodes(node_paths, train_corpus_docs | validation_docs | test_docs)
    reviews = load_reviews(review_path, training,
                           [node for node, row in nodes.items() if row["doc"] in train_corpus_docs])
    preferences = load_preferences(
        preference_path, training,
        [node for node, row in nodes.items() if row["doc"] in train_corpus_docs])
    order = canonical_order(node_paths)
    args._canonical_index = {node: index for index, node in enumerate(order)}
    frozen_nodes = frozen_queries = None
    all_qa_index = None
    vector_args = (args.node_vectors, args.query_vectors, args.all_qa)
    if any(value is not None for value in vector_args):
        if not all(value is not None for value in vector_args):
            parser.error("--node-vectors, --query-vectors and --all-qa must be supplied together")
        frozen_nodes = np.load(args.node_vectors, mmap_mode="r", allow_pickle=False)
        frozen_queries = np.load(args.query_vectors, mmap_mode="r", allow_pickle=False)
        all_qa = rows(args.all_qa)
        all_qa_index = {row["draft_id"]: index for index, row in enumerate(all_qa)}
        if frozen_nodes.shape[0] != len(order) or frozen_queries.shape[0] != len(all_qa):
            parser.error("frozen embedding row counts do not match canonical/all-QA order")
        if any(record["draft_id"] not in all_qa_index for record in all_split_records):
            parser.error("split query missing from --all-qa")
    elif args.model is None:
        parser.error("supply frozen vector arguments or --model")
    try:
        args.out.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        parser.error(f"use a fresh output directory to preserve previous runs: {args.out}")
    rng = random.Random(args.seed)
    torch.manual_seed(args.seed)
    train_allowed = [node for node, row in nodes.items() if row["doc"] in train_corpus_docs]
    train_graph = filtered_route_graph(args.edges, train_allowed) if args.edges else None
    train_corpus, train_queries = prepare_split(
        training, nodes, train_graph, args, frozen_nodes, frozen_queries, all_qa_index,
        corpus_documents=train_corpus_docs)
    output_k = 5
    groups, audit = make_samples(
        training, train_corpus, train_queries, reviews, args.dense_k, output_k, preferences)
    audit.update({"train_nodes": len(train_corpus.index), "train_documents": len(train_corpus_docs),
                  "supervised_qa_documents": len(train_docs),
                  "dense_k": args.dense_k, "output_k": output_k,
                  "encoder": str(args.model) if args.model else "frozen_external_vectors",
                  "route_policy": "external" if args.edges else "document_local_top3_adjacent2",
                  "feature_policy": "directed_provenance_v1", "unknown_labels": "masked",
                  "supervision_policy": ("gain_and_outcome_preferences" if reviews and preferences
                                         else "outcome_preferences" if preferences else "gain_reviews"),
                  "train_graph_edges": sum(1 for _ in train_corpus.graph.records())})
    write_report(args.out / "supervision_audit.json", audit)
    print(json.dumps(audit), flush=True)
    if args.audit_only:
        return
    if not groups:
        parser.exit(2, "No reachable state has a judged ranking pair. See supervision_audit.json.\n")

    validation_allowed = [node for node, row in nodes.items() if row["doc"] in validation_docs]
    validation_graph = filtered_route_graph(args.edges, validation_allowed) if args.edges else None
    validation_corpus, validation_queries = prepare_split(
        validation, nodes, validation_graph, args, frozen_nodes, frozen_queries, all_qa_index)
    if args.init_checkpoint:
        ranker, init_payload = load_checkpoint(args.init_checkpoint, map_location=args.device)
        if ranker.config.input_dim != train_corpus.vectors.shape[1] or ranker.config.output_k != output_k:
            parser.error("--init-checkpoint embedding dimension/output_k is incompatible")
        ranker = ranker.to(args.device)
    else:
        init_payload = None
        config = DynamicEdgeConfig(input_dim=train_corpus.vectors.shape[1], dim=128, hidden=256,
                                   dropout=.1, output_k=output_k)
        ranker = DynamicEdgeRanker(config=config).to(args.device)
    parameters_before = _parameter_snapshot(ranker)
    probe_before = edge_probe(ranker, groups, train_corpus, train_queries, args.device)
    validation_callback = lambda model: evaluate(
        model, validation, validation_corpus, validation_queries,
        args.dense_k, output_k, args.device)
    optimizer, history, best = train(
        ranker, groups, train_corpus, train_queries, args.epochs, args.device, rng,
        validation_callback=validation_callback)
    if best is not None:
        ranker.load_state_dict(best["model_state"], strict=True)
    probe_after = edge_probe(ranker, groups, train_corpus, train_queries, args.device)
    encoder_hash = sha(args.node_vectors) if args.node_vectors else sha(args.model / "config.json")
    metadata = {"encoder_hash": encoder_hash,
                "encoder_hash_scope": "frozen_node_vectors" if args.node_vectors else "config.json",
                "graph_hash": graph_hash(train_corpus.graph), "data_hash": sha(args.data / "train.jsonl"),
                "review_hash": sha(review_path) if review_path else None,
                "preference_hash": sha(preference_path) if preference_path else None,
                "canonical_snapshot_hashes": [sha(path) for path in node_paths],
                "random_seed": args.seed, "epochs": args.epochs, "supervision": audit,
                "init_checkpoint": str(args.init_checkpoint) if args.init_checkpoint else None,
                "selected_epoch": best["epoch"] if best else args.epochs}
    checkpoint_tmp = args.out / "final_checkpoint.tmp"
    save_checkpoint(checkpoint_tmp, ranker, metadata=metadata, optimizer=optimizer)
    checkpoint_tmp.replace(args.out / "final_checkpoint.pt")

    # Strict round-trip before any Test evaluation.
    replay, replay_payload = load_checkpoint(args.out / "final_checkpoint.pt", map_location=args.device)
    replay = replay.to(args.device).eval()
    validation_replay = evaluate(replay, validation, validation_corpus, validation_queries,
                                 args.dense_k, output_k, args.device)
    validation_selected = evaluate(ranker, validation, validation_corpus, validation_queries,
                                   args.dense_k, output_k, args.device)
    if validation_replay != validation_selected:
        raise RuntimeError("strict checkpoint reload did not reproduce validation inference")
    test_allowed = [node for node, row in nodes.items() if row["doc"] in test_docs]
    test_graph = filtered_route_graph(args.edges, test_allowed) if args.edges else None
    test_corpus, test_queries = prepare_split(
        testing, nodes, test_graph, args, frozen_nodes, frozen_queries, all_qa_index)
    metrics = evaluate(ranker, testing, test_corpus, test_queries, args.dense_k, output_k, args.device)
    # Preserve the frozen-embedding export's node/query ordering convention.
    all_ids = train_corpus.node_ids + validation_corpus.node_ids + test_corpus.node_ids
    index_order = sorted(range(len(all_ids)), key=all_ids.__getitem__)
    embedding_tmp = args.out / "frozen_embeddings.tmp"
    torch.save({"node_ids": [all_ids[i] for i in index_order],
                "node_vectors": torch.cat((train_corpus.vectors, validation_corpus.vectors,
                                             test_corpus.vectors))[index_order],
                "query_vectors": torch.cat((train_queries, validation_queries, test_queries))},
               embedding_tmp)
    embedding_tmp.replace(args.out / "frozen_embeddings.pt")
    report = {"status": "complete", "train_queries": len(training),
              "validation_queries": len(validation), "test_queries": len(testing),
              "train_states": audit["usable_states"], "test_nodes": len(test_corpus.index),
              "encoder_frozen": True, "a_head_enabled": False, "supervision": audit,
              "history": history, "best_validation": best["metrics"] if best else validation_selected,
              "selected_epoch": best["epoch"] if best else args.epochs,
              "parameter_change_l2": _parameter_deltas(parameters_before, ranker),
              "edge_embedding_probe": probe_summary(probe_before, probe_after),
              "strict_checkpoint_reload": {"passed": True, "validation": validation_replay,
                                             "schema": replay_payload["checkpoint_schema_version"]},
              "test_metrics_not_used_for_selection": metrics}
    write_report(args.out / "training_report.json", report)
    print(json.dumps(metrics), flush=True)


if __name__ == "__main__":
    main()
