"""Validate train-only unordered evidence pairs and schedule reproducible negative draws."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
import hashlib
import math
import random


@dataclass(frozen=True)
class Negative:
    pair: tuple[str, str]
    group: str
    selection: str
    base_score: float


def _pair(values, description):
    if (not isinstance(values, (tuple, list)) or len(values) != 2
            or not all(isinstance(node, str) and node for node in values)
            or values[0] == values[1]):
        raise ValueError(f"{description} must contain two distinct node IDs")
    return tuple(sorted(values))


def training_pools(packets, train_gold, pool_size, shortlist):
    """Verify packet labels against Train and use the trainer's actual BGE shortlist."""
    pools = {}
    seen = set()
    for packet in packets:
        qid = packet["draft_id"]
        gold = _pair(packet["gold_ids"], f"{qid} packet Gold")
        if qid in seen or qid not in train_gold or gold != tuple(sorted(train_gold[qid])):
            raise ValueError(f"{qid}: duplicate, non-Train, or mismatched Gold packet")
        seen.add(qid)
        ids, scores = packet["rrf_pool"], packet["base_logits"]
        if (len(ids) != len(scores) or len(set(ids)) != len(ids)
                or not all(math.isfinite(score) for score in scores)):
            raise ValueError(f"{qid}: malformed candidate IDs or BGE scores")
        logits = dict(zip(ids, scores))
        usable = {node: logits[node] for node in shortlist(packet, pool_size)}
        if set(gold) <= usable.keys():
            pools[qid] = (gold, usable)
    return pools


def validate_bank(rows, pools, count):
    if count < 1:
        raise ValueError("The negative-bank draw size must be positive")
    bank = {}
    for row in rows:
        qid = row["draft_id"]
        if qid in bank or qid not in pools:
            raise ValueError(f"{qid}: duplicate or outside the eligible training pool")
        gold, logits = pools[qid]
        if _pair(row["gold_ids"], f"{qid} bank Gold") != gold:
            raise ValueError(f"{qid}: bank Gold mismatch")
        if not isinstance(row.get("negatives"), list):
            raise ValueError(f"{qid}: missing list of negatives")
        candidates = {}
        for item in row["negatives"]:
            pair = _pair(item["pair"], f"{qid} negative")
            if pair in candidates or pair == gold or not set(pair) <= logits.keys():
                raise ValueError(f"{qid}: duplicate, positive, or out-of-pool negative {pair}")
            group = ("keep_left" if gold[0] in pair else
                     "keep_right" if gold[1] in pair else "zero_gold")
            if item.get("group") != group:
                raise ValueError(f"{qid}: wrong endpoint group for {pair}")
            selection = item.get("selection")
            if selection not in ("bge_hard", "same_cluster"):
                raise ValueError(f"{qid}: unknown selection for {pair}")
            if selection == "same_cluster" and "gold_cluster" in row and item.get("cluster") != row["gold_cluster"]:
                raise ValueError(f"{qid}: same-cluster selection disagrees with cluster ID for {pair}")
            score = item.get("base_score")
            expected = logits[pair[0]] + logits[pair[1]]
            if (isinstance(score, bool) or not isinstance(score, (float, int))
                    or not math.isfinite(score)
                    or not math.isclose(score, expected, abs_tol=1e-5, rel_tol=1e-6)):
                raise ValueError(f"{qid}: stale or invalid BGE score for {pair}")
            candidates[pair] = Negative(pair, group, selection, expected)
        if count > len(candidates):
            raise ValueError(f"{qid}: requested {count} negatives, bank has {len(candidates)}")
        if count < len({(n.group, n.selection) for n in candidates.values()}):
            raise ValueError(f"{qid}: draw too small to represent the populated bank strata")
        bank[qid] = sorted(candidates.values(), key=lambda n: (-n.base_score, n.pair))
    missing = pools.keys() - bank.keys()
    if missing or not bank:
        raise ValueError(f"Missing eligible training questions: {len(missing)} (e.g. {sorted(missing)[:3]})")
    return bank


def epoch_draws(qid, negatives, count, epochs, seed):
    """Cover populated strata, rotate top BGE anchors, and prioritize least-used pairs."""
    by_stratum = defaultdict(list)
    for n in negatives:
        by_stratum[n.group, n.selection].append(n)
    ranked = sorted(negatives, key=lambda n: (-n.base_score, n.pair))
    hard = [n for n in ranked if n.selection == "bge_hard"] or ranked
    anchors = hard[:math.ceil(len(negatives) / count)]
    rng = random.Random(hashlib.sha256(f"{seed}/{qid}".encode()).digest())
    shuffled = sorted(negatives, key=lambda n: n.pair)
    rng.shuffle(shuffled)
    order = {n: i for i, n in enumerate(shuffled)}
    anchor_offset = rng.randrange(len(anchors))
    uses = Counter()
    draws = []
    for epoch in range(epochs):
        chosen = [anchors[(epoch + anchor_offset) % len(anchors)]]
        for stratum, members in sorted(by_stratum.items()):
            if stratum != (chosen[0].group, chosen[0].selection):
                chosen.append(min(members, key=lambda n: (uses[n], order[n])))
        while len(chosen) < count:
            # Give equally exposed pairs from underrepresented strata priority.
            taken = Counter((n.group, n.selection) for n in chosen)
            def priority(n):
                stratum = n.group, n.selection
                return uses[n], taken[stratum] / len(by_stratum[stratum]), order[n]
            chosen.append(min((n for n in negatives if n not in chosen), key=priority))
        uses.update(chosen)
        draws.append(chosen)
    return draws
