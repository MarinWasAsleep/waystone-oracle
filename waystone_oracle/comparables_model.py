"""Nearest-comparable price model over the locally collected listings.

A Waystone is priced from the real asks of the closest Waystones on the five
header stats, whether they are slightly better or slightly worse. Requiring
comparables to beat the item on every stat threw most of that signal away.

Run ``python -m waystone_oracle.backtest`` to measure the accuracy of this model
on the local database before changing any constant below.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Sequence

# Typical spread of each stat (eff, iir, mrar, pack, drop), so that a difference
# counts the same whatever the stat's natural scale.
STAT_SCALES = (16.0, 18.0, 22.0, 11.0, 18.0)
TIER_PENALTY = 1.0  # squared-distance cost of a T15 <-> T16 neighbour
NEIGHBOURS = 8
DISTANCE_FLOOR = 0.3

# Below this many listings the model is not better than the previous logic.
MIN_LISTINGS = 400
MAX_AGE_HOURS = 72.0
# Farther than this, the item has no real comparable: do not extrapolate.
MAX_DISTANCE = 1.5

# Confidence limits (distance of the 3rd neighbour, log-price spread).
SURE_DISTANCE, SURE_SPREAD = 0.5, 0.41
FAIR_DISTANCE, FAIR_SPREAD = 1.0, 1.1
SURE_MAX_AGE_HOURS = 24.0

SURE, FAIR, WEAK = 2, 1, 0


@dataclass(frozen=True)
class Sample:
    seller: str
    price: float
    tier: int
    stats: tuple[int, int, int, int, int]
    fetched_at: float
    payload: Any = None


@dataclass(frozen=True)
class ModelResult:
    price: float
    quick_sell: float
    low: float
    high: float
    distance: float  # of the 3rd closest comparable
    spread: float
    age_hours: float
    level: int  # SURE, FAIR or WEAK
    neighbours: tuple[Sample, ...]


def _quantile(values: Sequence[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))]


def _weighted_quantile(pairs: Sequence[tuple[float, float]], q: float) -> float:
    """``pairs`` are (value, weight)."""
    ordered = sorted(pairs)
    target = sum(weight for _value, weight in ordered) * q
    total = 0.0
    for value, weight in ordered:
        total += weight
        if total >= target:
            return value
    return ordered[-1][0]


def estimate(
    tier: int,
    stats: Sequence[int],
    samples: Sequence[Sample],
    now: float,
    *,
    min_listings: int = MIN_LISTINGS,
) -> ModelResult | None:
    """Price one item, or None when the data cannot support an estimate."""
    if len(samples) < max(3, min_listings):
        return None
    scored: list[tuple[float, float, str, Sample]] = []
    for sample in samples:
        squared = sum(
            ((mine - theirs) / scale) ** 2
            for mine, theirs, scale in zip(stats, sample.stats, STAT_SCALES)
        )
        if sample.tier != tier:
            squared += TIER_PENALTY
        scored.append((squared, sample.price, sample.seller, sample))
    scored.sort(key=lambda entry: entry[:3])

    picked: list[tuple[float, Sample]] = []
    sellers: set[str] = set()
    for squared, _price, seller, sample in scored:
        key = seller.strip().lower()
        if key in sellers:  # one voice per seller
            continue
        sellers.add(key)
        picked.append((math.sqrt(squared), sample))
        if len(picked) == NEIGHBOURS:
            break
    if len(picked) < 3 or picked[2][0] > MAX_DISTANCE:
        return None

    logs = [math.log(sample.price) for _distance, sample in picked]
    pairs = [
        (math.log(sample.price), 1.0 / (distance + DISTANCE_FLOOR) ** 2)
        for distance, sample in picked
    ]
    price = math.exp(_weighted_quantile(pairs, 0.5))
    quick = min(price, math.exp(_weighted_quantile(pairs, 0.25)))
    low = min(price, math.exp(_quantile(logs, 0.2)))
    high = max(price, math.exp(_quantile(logs, 0.8)))
    spread = _quantile(logs, 0.8) - _quantile(logs, 0.2)
    distance = picked[2][0]
    age_hours = max(
        0.0, (now - _quantile([s.fetched_at for _d, s in picked], 0.5)) / 3600.0
    )
    if (
        distance <= SURE_DISTANCE
        and spread <= SURE_SPREAD
        and age_hours <= SURE_MAX_AGE_HOURS
    ):
        level = SURE
    elif distance <= FAIR_DISTANCE and spread <= FAIR_SPREAD:
        level = FAIR
    else:
        level = WEAK
    return ModelResult(
        price,
        quick,
        low,
        high,
        distance,
        spread,
        age_hours,
        level,
        tuple(sample for _distance, sample in picked),
    )
