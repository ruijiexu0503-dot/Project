"""Symmetric structural features for an unordered pair of evidence nodes."""
from __future__ import annotations

import hashlib
import json
import math
from itertools import combinations_with_replacement
from typing import NamedTuple

import torch


MODALITIES = ("TEXT", "TABLE", "VISUAL", "CAPTION", "COMPOSITE", "UNKNOWN")
MODALITY_PAIRS = tuple(combinations_with_replacement(range(len(MODALITIES)), 2))
PAIR_INDEX = {pair: index for index, pair in enumerate(MODALITY_PAIRS)}
FEATURE_NAMES = (
    "documents_known", "same_document", "within_document_page_distance_known",
    "same_page", "log1p_abs_page_distance_capped_at_32_over_log33",
) + tuple(f"modality_{MODALITIES[a]}_{MODALITIES[b]}" for a, b in MODALITY_PAIRS)


class NodeMetadata(NamedTuple):
    document: str | None
    page: int | None
    modality: int


class PairFeatureIndex:
    def __init__(self, rows):
        self.nodes = {}
        for row in rows:
            node = row["node_id"]
            if node in self.nodes:
                raise ValueError(f"Duplicate metadata for node {node}")
            doc = row.get("document_id")
            page = row.get("page_number", row.get("page"))
            page = int(page) if str(page).isdigit() else None
            modality = str(row.get("modality") or row.get("node_type") or "").upper()
            modality_id = MODALITIES.index(modality) if modality in MODALITIES else MODALITIES.index("UNKNOWN")
            self.nodes[node] = NodeMetadata(str(doc) if doc else None, page, modality_id)
        digest = hashlib.sha256()
        for node, metadata in sorted(self.nodes.items()):
            digest.update(json.dumps([node, *metadata], ensure_ascii=False).encode("utf-8") + b"\n")
        self.metadata_sha256 = digest.hexdigest()

    def batch(self, pairs, device):
        rows = []
        for a, b in pairs:
            u, v = self.nodes[a], self.nodes[b]
            docs_known = u.document is not None and v.document is not None
            same_doc = docs_known and u.document == v.document
            distance_known = same_doc and u.page is not None and v.page is not None
            distance = abs(u.page - v.page) if distance_known else 0
            features = [float(docs_known), float(same_doc), float(distance_known),
                        float(distance_known and distance == 0),
                        math.log1p(min(distance, 32)) / math.log(33)] + [0.0] * len(MODALITY_PAIRS)
            features[5 + PAIR_INDEX[tuple(sorted((u.modality, v.modality)))]] = 1.0
            rows.append(features)
        return torch.tensor(rows, device=device, dtype=torch.float32).reshape(-1, len(FEATURE_NAMES))
