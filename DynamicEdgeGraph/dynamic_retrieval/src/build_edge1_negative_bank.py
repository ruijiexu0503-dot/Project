"""Mine a versioned, train-only Edge-1 negative bank locally from cached vectors."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from html import unescape
from itertools import combinations
import json
import math
from pathlib import Path
import re
import sys
import tempfile
import unicodedata

import numpy as np

import edge1_pair_experiment as edge

sys.path.append(str(edge.ROOT / "DynamicEdgeGraph/stage2_edge_construction/src"))
from cluster_edges import kmeans, l2_rows


QUOTAS = {"keep_left": 8, "keep_right": 8, "zero_gold": 16}
DEFAULT_CACHE = edge.SPLIT / "edge1_lora_20261209_v1/prepared/train_candidates.jsonl"
DEFAULT_OUTPUT = edge.SPLIT / "edge1_hard_negative_bank_v2"
TABLE_TAG = re.compile(r"</?(?:table|thead|tbody|tr|th|td|br|sup|sub|span|b|i)(?:\s+[^>]*)?\s*/?>")


def phrase(text):
    cleaned = unicodedata.normalize("NFKC", unescape(text)).casefold()
    tokens = re.findall(r"\w+|[^\w\s]", TABLE_TAG.sub(" ", cleaned))
    return " " + " ".join(tokens) + " " if tokens else ""


def support_phrases(question, gold):
    phrases = defaultdict(set)
    for claim in question["answer_claims"]:
        spans = claim["evidence_spans"]
        nodes = {s["canonical_node_id"] for s in spans}
        for span in spans:
            phrases[span["canonical_node_id"]].add(phrase(span["text"]))
        if len(nodes) == 1:
            phrases[next(iter(nodes))].add(phrase(claim["claim_text"]))
    if set(phrases) != set(gold) or any("" in parts for parts in phrases.values()):
        raise ValueError(f"Incomplete training claim mapping for {question['draft_id']}")
    return phrases


def edge_vectors(projected, indices):
    left, right = projected[indices[:, 0]], projected[indices[:, 1]]
    difference = l2_rows(np.abs(left - right))
    product = l2_rows(left * right)
    return l2_rows(np.concatenate((difference, product), axis=1))


def fit_clusters(pools, used_nodes, index, vectors, seed):
    rng = np.random.default_rng(seed)
    subset = np.asarray(vectors[[index[n] for n in used_nodes]], dtype=np.float32)
    mean = subset.mean(axis=0)
    projection = rng.standard_normal((subset.shape[1], 64)).astype(np.float32)
    projected = l2_rows((subset - mean) @ projection)
    node_index = {node: i for i, node in enumerate(used_nodes)}
    sample = set()
    # Sample before reading Gold annotations for mining. Each training question
    # contributes the same budget, including questions with incomplete recall.
    for pool in pools.values():
        pairs = list(combinations(sorted(node_index[n] for n in pool), 2))
        sample.update(pairs[i] for i in rng.choice(len(pairs), size=16, replace=False))
    material = edge_vectors(projected, np.array(sorted(sample)))
    _, centers, iterations = kmeans(material, clusters=16, seed=seed, iterations=35)
    labels = (material @ centers.T).argmax(axis=1)
    sizes = np.bincount(labels, minlength=len(centers)).tolist()
    return projected, node_index, dict(mean=mean, projection=projection, centers=centers), {
        "distinct_fit_pairs": len(sample), "fit_cluster_sizes": sizes, "iterations": iterations}


def overlap_windows(parts):
    """Conservative review screen for a mostly copied fact inside a longer node."""
    windows = set()
    for part in parts:
        words = re.findall(r"[^\W_]+", part)
        size = max(8, math.ceil(len(words) * 0.65))
        windows.update(" " + " ".join(words[i:i + size]) + " "
                       for i in range(len(words) - size + 1))
    return windows


def ambiguous_nodes(pool, gold, supports, pages, normalized, token_sets):
    masked = defaultdict(dict)
    review_windows = {target: overlap_windows(supports[target]) for target in gold}
    for other in pool:
        if other in gold:
            continue
        words = " " + " ".join(re.findall(r"[^\W_]+", normalized[other])) + " "
        for target in gold:
            reasons = []
            if pages[other] == pages[target]:
                reasons.append("same_document_page")
            left, right = token_sets[other], token_sets[target]
            if left and right and len(left & right) / len(left | right) >= 0.90:
                reasons.append("near_duplicate")
            if any(part in normalized[other] for part in supports[target]):
                reasons.append("annotated_fact_present")
            elif any(part in words for part in review_windows[target]):
                reasons.append("review_long_fact_overlap")
            if reasons:
                masked[target][other] = reasons
    return masked


def select_group(rows, quota, gold_cluster):
    # Rows arrive in descending BGE order. Guarantee difficult baseline
    # competitors, then prefer cluster matches within a bounded rank window.
    selected = {}
    def take(row, reason):
        key = row["pair"]
        if len(selected) < quota and key not in selected:
            selected[key] = dict(row, selection=reason)
    for row in rows[:quota // 2]:
        take(row, "bge_hard")
    for row in rows[:2 * quota]:
        if row["cluster"] == gold_cluster:
            take(row, "same_cluster")
    for row in rows:
        take(row, "bge_hard")
    if len(selected) != quota:
        raise ValueError(f"Only {len(selected)} eligible candidates for quota {quota}")
    return list(selected.values())


def build(output, seed):
    train_path = edge.SPLIT / "train.jsonl"
    views_path = edge.STAGE1 / "inputs/retrieval_views.jsonl"
    vector_dir = edge.STAGE1 / "models/qwen3_0_6b_dense"
    vector_path = vector_dir / "view_vectors.npy"
    qa = {r["draft_id"]: r for r in edge.read_jsonl(train_path)}
    packets = sorted(edge.read_jsonl(DEFAULT_CACHE), key=lambda p: p["draft_id"])
    pools = {p["draft_id"]: edge.pool_ids(p, 24) for p in packets}
    expected = {key for key, row in qa.items() if len(set(row["target_node_ids"])) == 2}
    if set(pools) != expected or len(pools) != len(packets):
        raise ValueError("Cache must contain every two-target training question exactly once")
    docs = {e["document_id"] for q in qa.values() for e in q["gold_evidence_draft"]}
    views = edge.read_jsonl(views_path)
    summary = json.loads((vector_dir / "embedding_summary.json").read_text())
    vectors = np.load(vector_path, mmap_mode="r")
    if summary["views_sha256"] != edge.sha256(views_path) or len(views) != len(vectors):
        raise ValueError("Node embeddings and retrieval view row order disagree")
    index = {r["node_id"]: i for i, r in enumerate(views) if r["document_id"] in docs}
    used = sorted({n for pool in pools.values() for n in pool})
    if not set(used).issubset(index) or any(len(set(pool)) != 24 for pool in pools.values()):
        raise ValueError("Top24 pools must contain distinct nodes from training documents")
    projected, node_index, space, cluster_report = fit_clusters(pools, used, index, vectors, seed)
    pages = {n: (views[index[n]]["document_id"], views[index[n]]["page_number"]) for n in used}
    normalized = {n: phrase(views[index[n]]["retrieval_text"]) for n in used}
    token_sets = {n: edge.normalized_tokens(views[index[n]]["retrieval_text"]) for n in used}
    rows, mask_rows = [], []
    counts, mask_counts = Counter(), Counter()
    for packet in packets:
        qid = packet["draft_id"]
        gold = edge.canonical_pair(*packet["gold_ids"])
        if set(qa[qid]["target_node_ids"]) != set(gold) or qa[qid]["question"] != packet["question"]:
            raise ValueError(f"Candidate cache / train label mismatch at {qid}")
        pool = pools[qid]
        if not set(gold).issubset(pool):
            continue
        supports = support_phrases(qa[qid], gold)
        if any(part in normalized[keep] for keep, miss in (gold, gold[::-1]) for part in supports[miss]):
            raise ValueError(f"Retained Gold already quotes the other Gold fact at {qid}")
        masked = ambiguous_nodes(pool, gold, supports, pages, normalized, token_sets)
        for target, nodes in masked.items():
            for other, reasons in nodes.items():
                mask_rows.append(dict(draft_id=qid, gold_id=target, node_id=other, reasons=reasons))
                mask_counts.update(reasons)
        scores = edge.base_logit_map(packet)
        pairs = sorted((edge.canonical_pair(a, b) for a, b in combinations(pool, 2)),
                       key=lambda pair: (-sum(scores[n] for n in pair), pair))
        indices = np.array([(node_index[a], node_index[b]) for a, b in pairs])
        labels = (edge_vectors(projected, indices) @ space["centers"].T).argmax(axis=1).tolist()
        gold_rank = pairs.index(gold)
        gold_cluster = labels[gold_rank]
        by_group = defaultdict(list)
        for rank, (pair, label) in enumerate(zip(pairs, labels), 1):
            if pair == gold:
                continue
            missing = set(gold).difference(pair)
            if any(n in masked[m] for m in missing for n in pair if n not in gold):
                continue
            group = ("keep_left" if gold[0] in pair else
                     "keep_right" if gold[1] in pair else "zero_gold")
            by_group[group].append(dict(pair=pair, group=group, cluster=label,
                                        pool_bge_rank=rank, group_rank=len(by_group[group])+1,
                                        base_score=sum(scores[n] for n in pair)))
        selected = [n for group, quota in QUOTAS.items()
                    for n in select_group(by_group[group], quota, gold_cluster)]
        counts.update(n["selection"] for n in selected)
        rows.append(dict(draft_id=qid, gold_ids=gold, gold_cluster=gold_cluster,
                         gold_bge_rank=gold_rank+1, negatives=selected))
    bank = output / "train_negative_bank.jsonl"
    edge.write_jsonl_atomic(bank, rows)
    edge.write_jsonl_atomic(output / "ambiguity_masks.jsonl", mask_rows)
    np.savez(output / "edge_cluster_space.npz", **space)
    report = dict(split="train", seed=seed, pool_size=24, train_two_target=len(packets),
                  mask_policy="exact support or claim, same page, near duplicate, or review "
                              "quarantine for >=8 consecutive words covering >=65% of a fact",
                  eligible_questions=len(rows), coverage_excluded=len(packets)-len(rows),
                  quotas=QUOTAS, negatives=sum(len(r["negatives"]) for r in rows),
                  selected_by=dict(counts), questions_with_same_cluster_selection=sum(
                      any(n["selection"] == "same_cluster" for n in r["negatives"]) for r in rows),
                  ambiguity_mask_counts_per_question_target_node=dict(mask_counts),
                  cluster_fit_train_nodes=len(used), cluster_fit=cluster_report,
                  representation="centered frozen Qwen3-Embedding-0.6B nodes, 64-D seeded projection, "
                                 "symmetric normalized abs difference and product; spherical k-means",
                  source_sha256={str(path.relative_to(edge.ROOT)): edge.sha256(path)
                                 for path in (train_path, DEFAULT_CACHE, views_path, vector_path)},
                  bank_sha256=edge.sha256(bank))
    edge.write_json_atomic(output / "bank_report.json", report)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--seed", type=int, default=20261211)
    args = parser.parse_args()
    output = args.output.resolve()
    if output.exists():
        parser.error(f"Choose a fresh output directory: {output}")
    output.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        staging = Path(temp) / "bank"
        staging.mkdir()
        report = build(staging, args.seed)
        staging.rename(output)
    print(json.dumps(report, indent=2))
