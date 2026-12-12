#!/usr/bin/env python3
"""Audit QA/node/document-disjoint splits and freeze the V3 document split."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
from collections import Counter, defaultdict
from itertools import combinations
from pathlib import Path


SPLITS = ("train", "validation", "test")
RATIOS = {"train": 0.70, "validation": 0.15, "test": 0.15}


def rows(path):
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def sha(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def dump(path, records):
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    temporary.replace(path)


class DSU:
    def __init__(self, size):
        self.parent = list(range(size))

    def find(self, value):
        while self.parent[value] != value:
            self.parent[value] = self.parent[self.parent[value]]
            value = self.parent[value]
        return value

    def union(self, left, right):
        left, right = self.find(left), self.find(right)
        if left != right:
            self.parent[right] = left


def components(records, key):
    dsu, owner = DSU(len(records)), {}
    for index, record in enumerate(records):
        values = record[key]
        for value in set(values):
            if value in owner:
                dsu.union(index, owner[value])
            else:
                owner[value] = index
    grouped = defaultdict(list)
    for index in range(len(records)):
        grouped[dsu.find(index)].append(index)
    return list(grouped.values()), len(owner)


def attributes(record):
    return (
        ("target_node_count", str(record["target_node_count"])),
        ("modality_combination", record["modality_combination"]),
        ("cross_document", str(record["required_document_count"] > 1)),
        ("primary_topic", record["primary_topic"]),
    )


def objective(records, assignment, target_sizes):
    bins = {name: [] for name in SPLITS}
    for component, split in zip(assignment["components"], assignment["labels"]):
        bins[split].extend(component)
    total_attributes = Counter(pair for record in records for pair in attributes(record))
    score = 0.0
    for split in SPLITS:
        size = len(bins[split])
        score += 10000.0 * ((size - target_sizes[split]) / max(1, target_sizes[split])) ** 2
        observed = Counter(pair for index in bins[split] for pair in attributes(records[index]))
        for pair, total in total_attributes.items():
            expected = total * size / len(records)
            score += ((observed[pair] - expected) / max(2.0, math.sqrt(expected + 1))) ** 2
    return score


def assign_components(records, component_rows, seed, iterations):
    rng = random.Random(seed)
    target_sizes = {name: round(len(records) * RATIOS[name]) for name in SPLITS}
    target_sizes["train"] += len(records) - sum(target_sizes.values())
    ordered = sorted(component_rows, key=lambda group: (-len(group), min(group)))
    labels, sizes = [], Counter()
    for component in ordered:
        choices = sorted(
            SPLITS,
            key=lambda split: (
                sizes[split] / max(1, target_sizes[split]),
                rng.random(),
            ),
        )
        labels.append(choices[0])
        sizes[choices[0]] += len(component)
    state = {"components": ordered, "labels": labels}
    current = objective(records, state, target_sizes)
    best_labels, best = list(labels), current
    for step in range(iterations):
        proposal = list(labels)
        if rng.random() < 0.55:
            index = rng.randrange(len(proposal))
            proposal[index] = rng.choice([name for name in SPLITS if name != proposal[index]])
        else:
            left, right = rng.sample(range(len(proposal)), 2)
            proposal[left], proposal[right] = proposal[right], proposal[left]
        candidate_state = {"components": ordered, "labels": proposal}
        candidate = objective(records, candidate_state, target_sizes)
        temperature = max(0.01, 2.0 * (1 - step / max(1, iterations)))
        if candidate < current or rng.random() < math.exp((current - candidate) / temperature):
            labels, current = proposal, candidate
            if current < best:
                best_labels, best = list(labels), current
    result = {name: [] for name in SPLITS}
    for component, split in zip(ordered, best_labels):
        result[split].extend(component)
    for split in SPLITS:
        result[split].sort()
    return result, best


def qa_disjoint(records, seed):
    rng = random.Random(seed)
    groups = defaultdict(list)
    for index, record in enumerate(records):
        groups[tuple(attributes(record))].append(index)
    result = {name: [] for name in SPLITS}
    fractions = (0.70, 0.85)
    for key in sorted(groups, key=str):
        values = groups[key]
        rng.shuffle(values)
        train_end = round(len(values) * fractions[0])
        valid_end = round(len(values) * fractions[1])
        result["train"].extend(values[:train_end])
        result["validation"].extend(values[train_end:valid_end])
        result["test"].extend(values[valid_end:])
    for split in SPLITS:
        result[split].sort()
    return result


def split_sets(records, indices):
    selected = [records[index] for index in indices]
    queries = {record["question"].strip().casefold() for record in selected}
    nodes = {node for record in selected for node in record["target_node_ids"]}
    pairs = {
        pair
        for record in selected
        for pair in combinations(sorted(set(record["target_node_ids"])), 2)
    }
    documents = {doc for record in selected for doc in record["document_ids"]}
    return {"queries": queries, "nodes": nodes, "pairs": pairs, "documents": documents}


def distribution(records, indices):
    selected = [records[index] for index in indices]
    return {
        "qa": len(selected),
        "target_node_count": dict(sorted(Counter(str(row["target_node_count"]) for row in selected).items())),
        "modality_combination": dict(sorted(Counter(row["modality_combination"] for row in selected).items())),
        "required_document_count": dict(sorted(Counter(str(row["required_document_count"]) for row in selected).items())),
        "cross_document": sum(row["required_document_count"] > 1 for row in selected),
        "primary_topic": dict(sorted(Counter(row["primary_topic"] for row in selected).items())),
        "unique_target_nodes": len({node for row in selected for node in row["target_node_ids"]}),
        "unique_documents": len({doc for row in selected for doc in row["document_ids"]}),
    }


def pairwise_overlap(sets_by_split, field):
    return {
        f"{left}__{right}": len(sets_by_split[left][field] & sets_by_split[right][field])
        for left, right in combinations(SPLITS, 2)
    }


def graph_edge_sets(graph, target_sets_by_scheme):
    result = {
        scheme: {split: set() for split in SPLITS}
        for scheme in target_sets_by_scheme
    }
    with graph.open(encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            row = json.loads(line)
            edge = (row["source_id"], row["target_id"])
            for scheme, split_sets_ in target_sets_by_scheme.items():
                for split, nodes in split_sets_.items():
                    if edge[0] in nodes and edge[1] in nodes:
                        result[scheme][split].add(edge)
    return result


def audit_scheme(records, split, edge_sets):
    sets = {name: split_sets(records, split[name]) for name in SPLITS}
    return {
        "sizes": {name: len(split[name]) for name in SPLITS},
        "distributions": {name: distribution(records, split[name]) for name in SPLITS},
        "overlap": {
            field: pairwise_overlap(sets, field)
            for field in ("queries", "nodes", "pairs", "documents")
        },
        "actual_graph_edges_induced_by_target_nodes": {
            "counts": {name: len(edge_sets[name]) for name in SPLITS},
            "overlap": {
                f"{left}__{right}": len(edge_sets[left] & edge_sets[right])
                for left, right in combinations(SPLITS, 2)
            },
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--qa", type=Path, required=True)
    parser.add_argument("--graph", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=20261206)
    args = parser.parse_args()
    if args.output.exists():
        parser.error(f"output already exists: {args.output}")
    records = rows(args.qa)
    node_components, unique_nodes = components(records, "target_node_ids")
    document_components, unique_documents = components(records, "document_ids")
    schemes = {"qa_disjoint": qa_disjoint(records, args.seed)}
    schemes["node_disjoint"], node_score = assign_components(
        records, node_components, args.seed + 1, 3000
    )
    schemes["document_disjoint"], document_score = assign_components(
        records, document_components, args.seed + 2, 20000
    )
    target_sets = {
        scheme: {
            split: split_sets(records, indices)["nodes"]
            for split, indices in split_rows.items()
        }
        for scheme, split_rows in schemes.items()
    }
    edge_sets = graph_edge_sets(args.graph, target_sets)
    audits = {
        scheme: audit_scheme(records, split_rows, edge_sets[scheme])
        for scheme, split_rows in schemes.items()
    }
    args.output.mkdir(parents=True)
    selected = schemes["document_disjoint"]
    output_hashes = {}
    for split in SPLITS:
        path = args.output / f"{split}.jsonl"
        dump(path, (records[index] for index in selected[split]))
        output_hashes[path.name] = sha(path)
    manifest = {
        "version": "pdf_v3_document_disjoint_seed20261206_v1",
        "selected_policy": "document_disjoint connected components",
        "seed": args.seed,
        "ratios_requested": RATIOS,
        "source": str(args.qa.resolve()),
        "source_sha256": sha(args.qa),
        "graph": str(args.graph.resolve()),
        "graph_sha256": sha(args.graph),
        "output_sha256": output_hashes,
        "component_analysis": {
            "node_disjoint": {
                "unique_keys": unique_nodes,
                "components": len(node_components),
                "largest_qa_components": sorted(map(len, node_components), reverse=True)[:20],
                "largest_fraction": max(map(len, node_components)) / len(records),
                "objective": node_score,
            },
            "document_disjoint": {
                "unique_keys": unique_documents,
                "components": len(document_components),
                "largest_qa_components": sorted(map(len, document_components), reverse=True)[:20],
                "largest_fraction": max(map(len, document_components)) / len(records),
                "objective": document_score,
            },
        },
        "scheme_audits": audits,
        "selected_split": audits["document_disjoint"],
        "no_records_dropped": sum(map(len, selected.values())) == len(records),
    }
    (args.output / "split_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps({
        "output": str(args.output),
        "sizes": audits["document_disjoint"]["sizes"],
        "document_overlap": audits["document_disjoint"]["overlap"]["documents"],
        "node_overlap": audits["document_disjoint"]["overlap"]["nodes"],
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
