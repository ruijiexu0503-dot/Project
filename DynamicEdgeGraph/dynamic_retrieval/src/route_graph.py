"""Directed retrieval proposals and the shared 12-field model input for each real route."""
from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path

import numpy as np


# Indices are the first five entries of the checkpoint's route_feature_schema.
_SOURCE_FAMILY = {
    "semantic": 0, "within_document_embedding_topk": 0,
    "lexical_or_entity": 1, "lexical": 1, "entity": 1,
    "structural": 2, "same_document_adjacent_page": 2,
    "explicit_reference": 3, "other": 4,
}


def _document(node):
    document = node.get("document_id", node.get("doc"))
    if not isinstance(document, str) or not document:
        raise ValueError("missing document ID for a graph endpoint")
    return document


def _page(node):
    page = node.get("page_number", node.get("page"))
    if page is None:
        return None
    if isinstance(page, bool) or isinstance(page, float) and not page.is_integer():
        raise ValueError("page number must be integral")
    return int(page)


def _local_edges(node_ids, node_meta, vectors, semantic_neighbors, page_neighbors):
    """Emit document-local neighbours. Break cosine ties by canonical ID."""
    vectors = np.asarray(vectors)
    if vectors.ndim != 2 or vectors.shape[0] != len(node_ids):
        raise ValueError("node/vector row mismatch")
    if len(set(node_ids)) != len(node_ids):
        raise ValueError("duplicate canonical node IDs")
    if min(semantic_neighbors, page_neighbors) < 0:
        raise ValueError("neighbour counts must be nonnegative")
    groups = defaultdict(list)
    for index, node_id in enumerate(node_ids):
        groups[_document(node_meta[node_id])].append(index)
    for indices in groups.values():
        indices.sort(key=node_ids.__getitem__)
        ids = [node_ids[index] for index in indices]
        pages = [_page(node_meta[node_id]) for node_id in ids]
        by_page = defaultdict(list)
        for node_id, page in zip(ids, pages):
            if page is not None:
                by_page[page].append(node_id)
        mat = np.asarray(vectors[indices], dtype=np.float32)
        if not np.isfinite(mat).all():
            raise ValueError("nonfinite node vectors")
        mat /= np.maximum(np.linalg.norm(mat, axis=1, keepdims=True), 1e-12)
        top_k = min(semantic_neighbors, len(ids) - 1)
        for start in range(0, len(ids), 128):
            similarities = mat[start:start + 128] @ mat.T if top_k else None
            for offset, source in enumerate(ids[start:start + 128]):
                local = start + offset
                if top_k:
                    scores = similarities[offset]
                    scores[local] = -np.inf
                    for rank, target in enumerate(np.argsort(-scores, kind="stable")[:top_k], 1):
                        yield {"source_id": source, "target_id": ids[target],
                               "provenance": ["within_document_embedding_topk"],
                               "source_rank": rank, "semantic_cosine": float(scores[target])}
                if pages[local] is not None and page_neighbors:
                    page = pages[local]
                    adjacent = by_page[page - 1] + by_page[page + 1]
                    for target in sorted(adjacent)[:page_neighbors]:
                        yield {"source_id": source, "target_id": target,
                               "provenance": ["same_document_adjacent_page"]}


class RouteGraph:
    """One indexed record per directed endpoint pair. No query or label inputs."""

    def __init__(self, edge_records):
        self._out = defaultdict(dict)
        for record in edge_records:
            source, target = record["source_id"], record["target_id"]
            if not all(isinstance(value, str) and value for value in (source, target)):
                raise ValueError("directed edge requires source_id and target_id")
            if source == target:
                raise ValueError("self edge is not a candidate for expansion")
            names = record["provenance"]
            if isinstance(names, str):
                names = [names]
            if not names or not all(isinstance(name, str) and name for name in names):
                raise ValueError("edge provenance must identify a discovery source")
            rank = record.get("source_rank")
            if rank is not None and (type(rank) is not int or rank < 1):
                raise ValueError("source rank must be a positive integer")
            cosine = record.get("semantic_cosine")
            if cosine is not None and not np.isfinite(cosine):
                raise ValueError("nonfinite semantic cosine")
            edge = self._out[source].setdefault(target, {
                "names": set(), "rank_key": (5, float("inf")), "cosine": None,
            })
            edge["names"].update(names)
            if rank is not None:
                family = min(_SOURCE_FAMILY.get(name, 4) for name in names)
                edge["rank_key"] = min(edge["rank_key"], (family, rank))
            if cosine is not None:
                if edge["cosine"] is not None and edge["cosine"] != cosine:
                    raise ValueError("conflicting semantic cosine for the same directed edge")
                edge["cosine"] = cosine

    @classmethod
    def from_jsonl(cls, path):
        with Path(path).open(encoding="utf-8") as handle:
            return cls(json.loads(line) for line in handle if line.strip())

    @classmethod
    def for_corpus(cls, node_ids, node_meta, node_vec, *, semantic_neighbors=3, page_neighbors=2):
        return cls(_local_edges(node_ids, node_meta, node_vec, semantic_neighbors, page_neighbors))

    def records(self):
        for source in sorted(self._out):
            for target in sorted(self._out[source]):
                edge = self._out[source][target]
                rank = edge["rank_key"][1]
                yield {"source_id": source, "target_id": target, "provenance": sorted(edge["names"]),
                       "source_rank": rank if np.isfinite(rank) else None,
                       "semantic_cosine": edge["cosine"]}

    def targets(self, source_id):
        return tuple(sorted(self._out.get(source_id, ())))

    def routes(self, selected, candidates, node_meta, *, depths=None, max_hops=2, max_routes=3):
        """Return (source ID, features) only for observed edges out of visible sources.

        depths is optional and keyed by the exact traversed directed pair. Without
        an observed hop count the depth input is -1, even for a nonempty prefix.
        """
        if max_hops < 1 or max_routes < 0:
            raise ValueError("expected positive max_hops and nonnegative max_routes")
        selected = sorted(set(selected))
        rows = []
        for target in candidates:
            families = [[] for _ in range(5)]
            for source in selected:
                edge = self._out.get(source, {}).get(target)
                if edge is None:
                    continue
                source_families = {_SOURCE_FAMILY.get(name, 4) for name in edge["names"]}
                same_doc = _document(node_meta[source]) == _document(node_meta[target])
                src_page, dst_page = _page(node_meta[source]), _page(node_meta[target])
                has_delta = same_doc and src_page is not None and dst_page is not None
                delta = dst_page - src_page if has_delta else 0
                rank = edge["rank_key"][1]
                has_rank = bool(np.isfinite(rank))
                depth = None if depths is None else depths.get((source, target))
                if depth is not None and (type(depth) is not int or not 1 <= depth <= max_hops):
                    raise ValueError("route depth outside the configured hop budget")
                features = tuple(float(i in source_families) for i in range(5)) + (
                    float(same_doc), float(has_delta and delta == 0),
                    max(-8, min(8, delta)) / 8, float(has_delta),
                    1 / rank if has_rank else 0.0, float(has_rank),
                    -1.0 if depth is None else depth / max_hops,
                )
                families[min(source_families)].append((rank, source, features))
            for family in families:
                family.sort()
            chosen = []
            for index in range(min(max_routes, max(map(len, families)))):
                for family in families:
                    if index < len(family):
                        _, source, features = family[index]
                        chosen.append((source, features))
                if len(chosen) >= max_routes:
                    break
            rows.append(chosen[:max_routes])
        return rows
