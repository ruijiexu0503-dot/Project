"""Deterministic dense + BM25 reciprocal-rank fusion for PDF-v3 retrieval."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
import math
import re

import numpy as np


TOKEN_PATTERN = r"[^\W_]+"
TOKEN = re.compile(TOKEN_PATTERN, re.UNICODE)


def tokenize(text: str) -> list[str]:
    return TOKEN.findall(text.casefold())


def stable_order(scores) -> np.ndarray:
    values = np.asarray(scores)
    return np.lexsort((np.arange(len(values), dtype=np.int64), -values))


class BM25:
    """Exact project BM25: k1=1.2, b=.75 and query term-frequency weighting."""

    def __init__(self, texts, k1=1.2, b=0.75):
        self.k1, self.b = float(k1), float(b)
        self.lengths = np.asarray([len(tokenize(text)) for text in texts], dtype=np.float32)
        self.average_length = float(self.lengths.mean())
        postings = defaultdict(list)
        for index, text in enumerate(texts):
            for term, frequency in Counter(tokenize(text)).items():
                postings[term].append((index, frequency))
        total = len(texts)
        self.postings = {}
        for term, values in postings.items():
            indices = np.fromiter((item[0] for item in values), dtype=np.int64)
            frequencies = np.fromiter((item[1] for item in values), dtype=np.float32)
            inverse_document_frequency = math.log1p(
                (total - len(values) + 0.5) / (len(values) + 0.5)
            )
            self.postings[term] = (indices, frequencies, inverse_document_frequency)

    def score(self, query: str) -> np.ndarray:
        scores = np.zeros(len(self.lengths), dtype=np.float32)
        normalizer = self.k1 * (1 - self.b + self.b * self.lengths / self.average_length)
        for term, query_frequency in Counter(tokenize(query)).items():
            posting = self.postings.get(term)
            if posting is None:
                continue
            indices, frequencies, inverse_document_frequency = posting
            scores[indices] += (query_frequency * inverse_document_frequency
                                * frequencies * (self.k1 + 1)
                                / (frequencies + normalizer[indices]))
        return scores


@dataclass(frozen=True)
class HybridRanking:
    order: np.ndarray
    ranks: np.ndarray
    rrf_scores: np.ndarray
    base_scores: np.ndarray
    dense_ranks: np.ndarray
    bm25_ranks: np.ndarray


def rank_hybrid(dense_scores, bm25_scores, rrf_k=60) -> HybridRanking:
    dense_order, bm25_order = stable_order(dense_scores), stable_order(bm25_scores)
    total = len(dense_order)
    dense_ranks = np.empty(total, dtype=np.int64)
    bm25_ranks = np.empty(total, dtype=np.int64)
    dense_ranks[dense_order] = np.arange(1, total + 1)
    bm25_ranks[bm25_order] = np.arange(1, total + 1)
    rrf_scores = 1.0 / (rrf_k + dense_ranks) + 1.0 / (rrf_k + bm25_ranks)
    order = stable_order(rrf_scores)
    ranks = np.empty(total, dtype=np.int64)
    ranks[order] = np.arange(1, total + 1)
    # Global log-rank utility is comparable for initial and graph-expanded nodes,
    # bounded in [0,1], and preserves the exact RRF ordering. The rank-1 case is 1.
    denominator = math.log(max(2, total))
    base_scores = 1.0 - np.log(ranks.astype(np.float64)) / denominator
    return HybridRanking(order, ranks, rrf_scores, base_scores.astype(np.float32),
                         dense_ranks, bm25_ranks)
