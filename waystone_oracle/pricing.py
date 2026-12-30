"""WaystoneOracle V2 Pricing Engine: Monotonic Bounds [L, U] + Cascade Live Budget.

Design (validated with Claude Opus):
- Zero k-NN, zero regression, zero arbitrary brick multipliers (danger mods are
  treated neutrally: in PoE 2 they bundle extra rewards and sell normally).
- Computes mathematically valid monotonic bounds [L, U] from SQLite `floor_quotes`
  and `listings`, widened by age m(age) (5% fresh -> 20% at 60 min).
- Gapless 4-tier classification:
    GRAY  : Tier <= 14 or price < 1c
    BLUE  : 1c <= price <= 10c
    GREEN : 10c < price < 20c
    GOLD  : price >= 20c (only when proven/verified; never forced)
- Cascade live verification (stash scan, site-only):
    1. Instant 0-ms local pass over the entire tab from SQLite.
    2. Iteratively picks official site-default Waystone buckets (status='site',
       all currencies, exact tier/rarity/corruption and all 5 header stats as
       exact minimums) for uncertain T15+ items, ranked by composite stat score.
       Identical site buckets share one query; a parallel wave spans egress IPs.
    3. Each fresh site query's raw listings/total/route are captured and directly
       queried items use the exact Ctrl+C estimation logic (live_results first 7
       in API order + total_matches). Other items use local kNN over SQLite,
       enriched by every freshly ingested site listing.
    4. Hard cap per scan (default max_auto_searches_per_scan = 12 auto searches).
       Remaining uncertain items stay numeric "Peu fiable" (never UNKNOWN).
- Proactive ISP-only background cache warmer (`warm_cache_pass`): refreshes
  stale base anchors and cached site-faithful buckets after a fraction of their
  TTL, one search+fetch job per usable ISP proxy route per pass, never `direct`.
"""

from __future__ import annotations

import inspect
import math
import re
import statistics
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from typing import Any, Callable

from dataclasses import replace
from waystone_oracle import comparables_model
from waystone_oracle.market_store import (
    FloorQuoteRow,
    MarketStore,
    comparable_distance,
    convert_to_chaos,
)
from waystone_oracle.models import (
    CONFIDENCE_A_CONFIRMER,
    CONFIDENCE_FIABLE,
    CONFIDENCE_PEU_FIABLE,
    BucketKey,
    ComparableListing,
    MonotonicBounds,
    PriceEstimate,
    PriceTier,
    WaystoneItem,
    WaystoneStats,
)
from waystone_oracle.trade_client import Trade2ApiError

# Last real exchange rate stays preferable to the manual default this long.
RATES_MAX_STALE_SECONDS = 7 * 86400.0

STAT_KEYS = (
    "monster_effectiveness",
    "item_rarity",
    "monster_rarity",
    "pack_size",
    "waystone_drop_chance",
)


def round_down_step(value: int, step: int) -> int:
    if value <= 0 or step <= 1:
        return max(0, value)
    return (value // step) * step


def _config_float(
    config: dict[str, Any],
    key: str,
    default: float,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
) -> float:
    raw = config.get(key, default)
    if isinstance(raw, bool):
        return float(default)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(value):
        return float(default)
    if minimum is not None and value < minimum:
        return float(default)
    if maximum is not None and value > maximum:
        return float(default)
    return value


def _config_int(
    config: dict[str, Any],
    key: str,
    default: int,
    *,
    minimum: int | None = None,
) -> int:
    raw = config.get(key, default)
    if isinstance(raw, bool):
        return int(default)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return int(default)
    if minimum is not None and value < minimum:
        return int(default)
    return value


def _config_bool(config: dict[str, Any], key: str, default: bool) -> bool:
    raw = config.get(key, default)
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return bool(raw)
    if isinstance(raw, str):
        low = raw.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
    return bool(default)


def tier_for_price_chaos(price_c: float, thresholds: dict[str, Any]) -> PriceTier:
    """Gapless 4-tier mapping with upward safety margins."""
    try:
        value = float(price_c)
    except (TypeError, ValueError):
        return PriceTier.GRAY
    if not math.isfinite(value):
        # NaN / Inf can never be classified as a valuable GOLD tier.
        return PriceTier.GRAY
    gray_max = float(thresholds.get("tier_gray_max_chaos", 1.0))
    blue_max = float(thresholds.get("tier_blue_max_chaos", 10.0))
    gold_min = float(thresholds.get("tier_gold_min_chaos", 20.0))

    if value < gray_max:
        return PriceTier.GRAY
    if value <= blue_max:
        return PriceTier.BLUE
    if value < gold_min:
        return PriceTier.GREEN
    return PriceTier.GOLD


DEFAULT_HIGH_ANCHOR_STATS: dict[str, int] = {
    "monster_effectiveness": 45,
    "item_rarity": 55,
    "monster_rarity": 65,
    "pack_size": 35,
    "waystone_drop_chance": 140,
}

DEFAULT_FLOOR_STATS: dict[str, int] = {
    "item_rarity": 30,
    "pack_size": 20,
    "monster_rarity": 35,
    "monster_effectiveness": 25,
    "waystone_drop_chance": 80,
}


def stat_value_score(
    item: WaystoneItem,
    thresholds: dict[str, Any] | None = None,
) -> float:
    """Composite stat-only value score (no price data) used to prioritize searches.

    Drop chance is dominant; eff / rarity / pack / mrar contribute with squared
    normalization. Hitting anchor or floor thresholds adds bonuses, and T16
    gets a small boost. Aimed at ranking (not tiering) items.
    """
    th = thresholds or {}
    stats = item.stats.as_dict()
    drop = max(0, int(stats.get("waystone_drop_chance", 0)))
    eff = max(0, int(stats.get("monster_effectiveness", 0)))
    iir = max(0, int(stats.get("item_rarity", 0)))
    pack = max(0, int(stats.get("pack_size", 0)))
    mrar = max(0, int(stats.get("monster_rarity", 0)))
    score = (
        3.0 * (drop / 140.0) ** 2
        + 1.5 * (eff / 55.0) ** 2
        + 0.8 * (iir / 60.0) ** 2
        + 0.7 * (pack / 40.0) ** 2
        + 0.5 * (mrar / 70.0) ** 2
    )
    anchor = th.get("anchor_mono_stats") or DEFAULT_HIGH_ANCHOR_STATS
    floor = th.get("floor_stats") or DEFAULT_FLOOR_STATS
    anchor_hits = sum(
        1 for key in STAT_KEYS
        if int(anchor.get(key, 0)) > 0 and int(stats.get(key, 0)) >= int(anchor.get(key, 0))
    )
    floor_hits = sum(
        1 for key in STAT_KEYS
        if int(floor.get(key, 0)) > 0 and int(stats.get(key, 0)) >= int(floor.get(key, 0))
    )
    score += 1.0 * anchor_hits + 0.25 * floor_hits
    if item.tier >= 16:
        score += 0.6
    return round(float(score), 4)


def _finite_weighted_pairs(
    values: list[float], weights: list[float]
) -> list[tuple[float, float]]:
    """Return finite (value, non-negative finite weight) pairs, sorted by value."""
    pairs: list[tuple[float, float]] = []
    for value, weight in zip(values, weights):
        try:
            v = float(value)
            w = float(weight)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(v) or not math.isfinite(w):
            continue
        pairs.append((v, max(0.0, w)))
    pairs.sort(key=lambda pair: pair[0])
    return pairs


def weighted_median(values: list[float], weights: list[float]) -> float:
    """Weighted median of ``values`` (weights must be positive-ish)."""
    positive = _finite_weighted_pairs(values, weights)
    if not positive:
        raise ValueError("weighted_median requires at least one finite value")
    total = sum(w for _, w in positive)
    if total <= 0:
        return float(statistics.median(v for v, _w in positive))
    cutoff = total / 2.0
    cumulative = 0.0
    for idx, (val, weight) in enumerate(positive):
        cumulative += weight
        if cumulative > cutoff:
            return float(val)
        if cumulative == cutoff and idx + 1 < len(positive):
            return float((val + positive[idx + 1][0]) / 2.0)
    return float(positive[-1][0])


def weighted_quantile(values: list[float], weights: list[float], q: float) -> float:
    """Weighted lower/upper quantile (simple cumulative interpolation)."""
    positive = _finite_weighted_pairs(values, weights)
    if not positive:
        raise ValueError("weighted_quantile requires at least one finite value")
    total = sum(w for _, w in positive)
    if total <= 0:
        ordered = [v for v, _w in positive]
        idx = min(len(ordered) - 1, max(0, int(round(q * (len(ordered) - 1)))))
        return float(ordered[idx])
    target = max(0.0, min(1.0, q)) * total
    cumulative = 0.0
    for val, weight in positive:
        cumulative += weight
        if cumulative >= target:
            return float(val)
    return float(positive[-1][0])


def _fmt_c(value: float) -> str:
    """Format a chaos amount for concise French explanation lines."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        v = 0.0
    if not math.isfinite(v):
        v = 0.0
    v = max(0.0, v)
    return f"{v:.1f}"


def _safe_price_range(
    low: Any,
    high: Any,
    anchor: Any,
    *,
    fallback_pct: float = 0.35,
) -> tuple[float, float]:
    """Return a finite, non-negative (low, high) range containing ``anchor``."""
    try:
        a = float(anchor)
    except (TypeError, ValueError):
        a = 0.0
    if not math.isfinite(a) or a < 0.0:
        a = 0.0
    try:
        lo = float(low)
        hi = float(high)
    except (TypeError, ValueError):
        lo = float("nan")
        hi = float("nan")
    if not (math.isfinite(lo) and math.isfinite(hi)):
        lo = max(0.0, a * (1.0 - fallback_pct))
        hi = max(0.0, a * (1.0 + fallback_pct))
    lo = max(0.0, lo)
    hi = max(0.0, hi)
    # Normalize reversed bounds BEFORE clamping around the anchor.
    if lo > hi:
        lo, hi = hi, lo
    lo = min(lo, a)
    hi = max(hi, a)
    if not math.isfinite(lo):
        lo = 0.0
    if not math.isfinite(hi):
        hi = max(0.0, a)
    return float(lo), float(hi)


def _finite_entries(
    entries: list[tuple[float, float, ComparableListing]],
) -> list[tuple[float, float, ComparableListing]]:
    """Keep only entries with finite, positive prices and finite distances."""
    clean: list[tuple[float, float, ComparableListing]] = []
    for price, dist, listing in entries:
        try:
            p = float(price)
            d = float(dist)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(p) or p <= 0.0 or not math.isfinite(d):
            continue
        clean.append((p, d, listing))
    return clean


def _stats_satisfy_min_stats(
    stats: WaystoneStats | None,
    min_stats: tuple[tuple[str, int], ...] | dict[str, int] | None,
) -> bool:
    """True if ``stats`` meets every positive ``(stat_key, minimum)`` pair."""
    if not min_stats:
        return True
    if isinstance(min_stats, dict):
        raw_items = list(min_stats.items())
    else:
        try:
            raw_items = list(min_stats)
        except TypeError:
            return True
    if stats is None or not hasattr(stats, "as_dict"):
        return False
    values = stats.as_dict()
    for entry in raw_items:
        try:
            key, raw_min = entry
        except (TypeError, ValueError):
            continue
        if isinstance(raw_min, bool):
            continue
        try:
            minimum = int(raw_min)
        except (TypeError, ValueError, OverflowError):
            continue
        if minimum <= 0:
            continue
        try:
            value = int(values.get(str(key), 0) or 0)
        except (TypeError, ValueError):
            value = 0
        if value < minimum:
            return False
    return True


def _is_global_rate_limit_error(exc: BaseException) -> bool:
    """True when an error clearly signals a global rate-limit/ISP cooldown."""
    text = str(exc or "").lower()
    markers = (
        "429",
        "rate limit",
        "rate-limit",
        "too many requests",
        "cooldown",
        "retry-after",
        "retry after",
        "isp",
    )
    return any(marker in text for marker in markers)


def _price_dispersion(
    entries: list[tuple[float, float, ComparableListing]],
    median_c: float,
) -> float:
    """Relative price dispersion of comparable entries: (p75-p25)/median.

    Falls back to (max-min)/median when the interquartile spread is zero.
    """
    entries = _finite_entries(entries)
    if not entries:
        return 0.0
    try:
        med = float(median_c)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(med) or med <= 0.0:
        return 0.0
    prices = [float(p) for p, _d, _l in entries]
    weights = [math.exp(-0.5 * float(d) * float(d)) for _p, d, _l in entries]
    try:
        p25 = weighted_quantile(prices, weights, 0.25)
        p75 = weighted_quantile(prices, weights, 0.75)
        disp = (p75 - p25) / med
    except Exception:
        disp = 0.0
    if not math.isfinite(disp) or disp < 0.0:
        disp = 0.0
    if disp <= 0.0 and len(prices) > 1:
        disp = (max(prices) - min(prices)) / med
    if not math.isfinite(disp) or disp < 0.0:
        disp = 0.0
    return float(disp)


def _range_from_entries(
    entries: list[tuple[float, float, ComparableListing]],
    median_c: float,
    *,
    p_low: float = 0.2,
    p_high: float = 0.8,
    fallback_pct: float = 0.35,
    flat_weights: bool = False,
) -> tuple[float, float]:
    """Weighted quantile price range (fallback ±fallback_pct around median).

    ``flat_weights=True`` ignores distance so far cheap substitutes contribute
    to a wide, honest fallback range instead of being crushed by distance decay.
    """
    entries = _finite_entries(entries)
    if entries:
        prices = [float(p) for p, _d, _l in entries]
        if flat_weights:
            weights = [1.0] * len(entries)
        else:
            weights = [
                math.exp(-0.5 * float(d) * float(d)) for _p, d, _l in entries
            ]
        try:
            lo = weighted_quantile(prices, weights, p_low)
            hi = weighted_quantile(prices, weights, p_high)
        except Exception:
            lo = min(prices)
            hi = max(prices)
        return _safe_price_range(lo, hi, median_c, fallback_pct=fallback_pct)
    return _safe_price_range(None, None, median_c, fallback_pct=fallback_pct)


def _weighted_price_center(
    entries: list[tuple[float, float, ComparableListing]],
    weights: list[float],
    min_cluster: int = 3,
) -> tuple[float, float, float, bool]:
    """Robust weighted center with price-dispersion awareness.

    Returns ``(center_c, quick_sell_c, dispersion, extreme)``. Normal sets keep
    the historical weighted median / F3 quick-sell. When the spread is extreme
    (dispersion > 80% or max/min > 4), the center switches to the weighted 0.35
    quantile (and quick-sell to 0.25) so a thin illiquid overpriced cluster
    cannot dominate pricing; callers lower confidence when ``extreme`` is True.
    If fewer than ``min_cluster`` prices sit at/below that q35 (two isolated
    lowballs), the flat median and the ``min_cluster``-th sorted price are used
    instead so a tiny lowball cluster cannot define the market price.
    """
    filtered: list[tuple[float, float, ComparableListing]] = []
    filtered_weights: list[float] = []
    for idx, entry in enumerate(entries):
        try:
            p = float(entry[0])
        except (TypeError, ValueError):
            continue
        if not math.isfinite(p):
            continue
        weight = weights[idx] if idx < len(weights) else 1.0
        try:
            w = float(weight)
        except (TypeError, ValueError):
            w = 1.0
        if not math.isfinite(w):
            w = 1.0
        filtered.append((p, entry[1], entry[2]))
        filtered_weights.append(max(1e-9, w))
    if not filtered:
        return 1e-6, 1e-6, 0.0, False
    entries = filtered
    prices = [float(p) for p, _d, _l in entries]
    clean_weights = filtered_weights
    raw_median = float(weighted_median(prices, clean_weights))
    dispersion = _price_dispersion(entries, raw_median)
    min_p = min(prices)
    max_p = max(prices)
    ratio = (max_p / min_p) if min_p > 0 else (1.0 if max_p <= 0 else float("inf"))
    extreme = len(prices) > 1 and (
        dispersion > 0.80 or (math.isfinite(ratio) and ratio > 4.0)
    )
    if extreme:
        # Ignore distance weighting here: a near-exact cluster with huge weight
        # must not overwhelm a broader set of cheaper substitutes.
        flat_weights = [1.0] * len(prices)
        q35 = float(weighted_quantile(prices, flat_weights, 0.35))
        cluster_size = sum(1 for p in prices if p <= q35)
        cluster_floor = max(1, int(min_cluster))
        if cluster_size < cluster_floor:
            center = float(weighted_median(prices, flat_weights))
            sorted_prices = sorted(prices)
            quick_sell = float(
                sorted_prices[min(len(sorted_prices) - 1, cluster_floor - 1)]
            )
        else:
            center = q35
            quick_sell = float(weighted_quantile(prices, flat_weights, 0.25))
    else:
        center = raw_median
        sorted_prices = sorted(prices)
        if len(sorted_prices) >= 3:
            quick_sell = float(sorted_prices[2])
        else:
            quick_sell = float(weighted_quantile(prices, clean_weights, 0.25))
    quick_sell = min(quick_sell, center)
    return max(1e-6, center), max(1e-6, quick_sell), float(dispersion), bool(extreme)


_THRESHOLD_LABELS: tuple[tuple[str, str], ...] = (
    ("waystone_drop_chance", "Drop"),
    ("item_rarity", "IIR"),
    ("monster_rarity", "MRar"),
    ("monster_effectiveness", "Eff"),
    ("pack_size", "Pack"),
)


def _thresholds_explanation_line(
    item: WaystoneItem, thresholds: dict[str, Any] | None
) -> str:
    th = thresholds if isinstance(thresholds, dict) else {}
    stats = item.stats.as_dict()
    anchor = th.get("anchor_mono_stats")
    floor = th.get("floor_stats")
    if not isinstance(anchor, dict) or not anchor:
        anchor = DEFAULT_HIGH_ANCHOR_STATS
    if not isinstance(floor, dict) or not floor:
        floor = DEFAULT_FLOOR_STATS
    hits: list[str] = []
    for key, label in _THRESHOLD_LABELS:
        value = int(stats.get(key, 0) or 0)
        anchor_val = int(anchor.get(key, 0) or 0)
        floor_val = int(floor.get(key, 0) or 0)
        if anchor_val > 0 and value >= anchor_val:
            hits.append(f"{label}≥{anchor_val}")
        elif floor_val > 0 and value >= floor_val:
            hits.append(f"{label}≥{floor_val}")
    if hits:
        return "Seuils d'acheteur atteints : " + ", ".join(hits)
    return "Seuils d'acheteur : aucun seuil clé atteint"


def _build_explanation(
    confidence: str,
    confidence_detail: str,
    price_line: str,
    source_line: str,
    item: WaystoneItem,
    thresholds: dict[str, Any] | None,
) -> list[str]:
    lines = [
        f"Confiance {confidence} : {confidence_detail}",
        price_line,
        source_line,
        _thresholds_explanation_line(item, thresholds),
    ]
    if item.modifier_count is not None:
        try:
            mods = int(item.modifier_count)
        except (TypeError, ValueError):
            mods = None
        if mods is not None and mods >= 0:
            lines.append(f"Mods : {mods}")
    return lines[:5]


def _price_line_text(
    market_c: float,
    quick_sell_c: float,
    low_c: float,
    high_c: float,
    *,
    prefix: str = "",
) -> str:
    price_txt = f"{prefix}{_fmt_c(market_c)}c" if prefix else f"{_fmt_c(market_c)}c"
    return (
        f"Prix {price_txt} · à afficher {_fmt_c(quick_sell_c)}c · "
        f"fourchette {_fmt_c(low_c)}–{_fmt_c(high_c)}c"
    )


def _route_explanation_suffix(route_id: str | None, direct_fallback: bool) -> str:
    if not route_id:
        return ""
    if direct_fallback or route_id == "direct":
        return " via direct (secours ISP)"
    return f" via {route_id}"


def is_obvious_big_peak(item: WaystoneItem, thresholds: dict[str, Any]) -> bool:
    """Check if a T15/T16 Waystone hits an obvious high-value peak threshold."""
    if item.tier < 15:
        return False

    peak = thresholds.get("peak_stats", {})
    t16_high = thresholds.get("t16_high_stats", {})
    stats = item.stats.as_dict()

    for key in STAT_KEYS:
        threshold = int(peak.get(key, 9999) or 0)
        if threshold > 0 and stats.get(key, 0) >= threshold:
            return True

    if item.tier >= 16:
        high_count = 0
        for key in STAT_KEYS:
            threshold = int(t16_high.get(key, 9999) or 0)
            if threshold > 0 and stats.get(key, 0) >= threshold:
                high_count += 1
        if high_count >= 2:
            return True

    return False


def build_bucket_key(
    item: WaystoneItem,
    thresholds: dict[str, Any],
    currency: str = "chaos",
    league: str = "",
    step: int = 5,
    exact: bool = False,
) -> BucketKey:
    """Build a rounded-down query key so its floor F(q) stays a valid lower bound for `item`.

    `step` controls how coarse the bucket is (5 = precise, 10 = groups very
    similar Waystones into one search, saving API searches). With
    ``exact=True``, returns the item's exact-stats ``status='comparable'`` key
    (see ``build_exact_bucket_key``).
    """
    if exact:
        return build_exact_bucket_key(
            item, thresholds, currency=currency, league=league
        )
    stats = item.stats.as_dict()
    step = max(1, int(step))

    # Include ALL five stats rounded down: a query then matches maps at or
    # just below the item's real stats (e.g. Eff 42/Drop 85/Rar 15/Pack 5/MRar 25
    # instead of only "Eff>=40, Drop>=80"), so the floor quote is a much tighter
    # lower bound and fetched listings can provide a real upper bound.
    selected: list[tuple[str, int]] = []
    for key in STAT_KEYS:
        val = int(stats.get(key, 0))
        if val <= 0:
            continue
        rounded = round_down_step(val, step)
        if rounded > 0:
            selected.append((key, rounded))

    selected.sort(key=lambda pair: pair[0])

    # Waystone explicit "danger" mods are NOT treated as bricks: in PoE 2 they come
    # bundled with extra rewards (more Waystones/Rarity/Pack Size) and sell fine on
    # the trade. All items share the same bucket/pricing (brick_mode='any').
    return BucketKey(
        tier=item.tier,
        corrupted=item.corrupted,
        revives_zero=item.revives_zero,
        top_stats=tuple(selected),
        exclude_bricks=False,
        currency=currency,
        league=league,
        status="securable",
    )


def build_exact_bucket_key(
    item: WaystoneItem,
    thresholds: dict[str, Any] | None = None,
    currency: str = "chaos",
    league: str = "",
) -> BucketKey:
    """Build a query key for the item's EXACT positive stats.

    The bucket uses ``status='comparable'`` (not ``'securable'``) so its floor
    quote is NEVER reused as a monotone lower bound in ``compute_bounds``.
    Listings fetched by this query still populate dominating comparables.
    """
    del thresholds  # kept for API symmetry with build_bucket_key
    stats = item.stats.as_dict()
    selected: list[tuple[str, int]] = []
    for key in STAT_KEYS:
        val = int(stats.get(key, 0))
        if val > 0:
            selected.append((key, val))
    selected.sort(key=lambda pair: pair[0])
    return BucketKey(
        tier=item.tier,
        corrupted=item.corrupted,
        revives_zero=item.revives_zero,
        top_stats=tuple(selected),
        exclude_bricks=False,
        currency=currency,
        league=league,
        status="comparable",
    )


def build_site_bucket_key(
    item: WaystoneItem,
    thresholds: dict[str, Any] | None = None,
    league: str = "",
    config: dict[str, Any] | None = None,
) -> BucketKey:
    """Build the official site-default Waystone query bucket (all currencies).

    Mirrors the user-requested trade site behavior: exact tier, exact rarity,
    corrupted state, and ALL five positive header stats as exact minimums
    (no top-2 selection, no ratio threshold, no rounding down). Secondary
    stats are kept alongside the dominant ones so a T15/T16 query selects all
    of the item's modifiers. All-zero items return a floor query. No
    price-currency, collapse, revives or max filters.
    The optional ``min_mod_count`` affix filter is opt-in via config
    ``waystone_mod_count_filter`` (default False -> legacy payload unchanged).
    """
    stats = item.stats.as_dict()
    selected: list[tuple[str, int]] = []
    for key in STAT_KEYS:
        val = max(0, int(stats.get(key, 0) or 0))
        if val > 0:
            selected.append((key, val))
    selected.sort(key=lambda pair: pair[0])
    mod_filter_on = False
    if isinstance(config, dict):
        mod_filter_on = _config_bool(config, "waystone_mod_count_filter", False)
    if not mod_filter_on and isinstance(thresholds, dict):
        # Also accept a full config dict passed in place of thresholds.
        mod_filter_on = _config_bool(thresholds, "waystone_mod_count_filter", False)
    min_mod_count: int | None = None
    if mod_filter_on and item.modifier_count is not None:
        try:
            mc = int(item.modifier_count)
        except (TypeError, ValueError):
            mc = 0
        if mc >= 1:
            min_mod_count = mc
    return BucketKey(
        tier=item.tier,
        corrupted=item.corrupted,
        revives_zero=item.revives_zero,
        top_stats=tuple(selected),
        exclude_bricks=False,
        currency="any",
        league=league,
        status="site",
        max_stats=(),
        rarity=(item.rarity or "rare"),
        min_mod_count=min_mod_count,
    )

def build_band_bucket_key(
    item: WaystoneItem,
    thresholds: dict[str, Any] | None = None,
    currency: str = "chaos",
    league: str = "",
) -> BucketKey:
    """Build a targeted comparable-box query (min AND max on all 5 stats).

    The box is centered near the item's stats:
      min = max(0, floor5(stat) - 5)   (omitted when 0)
      max = floor5(stat) + 25          (10 for zero stats to allow small comps)
    Status is ``'band'`` so its quote is NEVER reused as a monotonic lower
    bound (``compute_bounds`` keeps only ``status='securable'``). Listings
    fetched by the query feed the local kNN comparables model.
    """
    del thresholds  # kept for API symmetry with build_bucket_key
    stats = item.stats.as_dict()
    min_selected: list[tuple[str, int]] = []
    max_selected: list[tuple[str, int]] = []
    for key in STAT_KEYS:
        val = max(0, int(stats.get(key, 0)))
        if val <= 0:
            max_selected.append((key, 10))
            continue
        rd = round_down_step(val, 5)
        min_v = max(0, rd - 5)
        max_v = rd + 25
        if key == "waystone_drop_chance":
            max_v = min(300, max_v)
        if min_v > 0:
            min_selected.append((key, min_v))
        max_selected.append((key, max_v))
    min_selected.sort(key=lambda pair: pair[0])
    max_selected.sort(key=lambda pair: pair[0])
    return BucketKey(
        tier=item.tier,
        corrupted=item.corrupted,
        revives_zero=item.revives_zero,
        top_stats=tuple(min_selected),
        exclude_bricks=False,
        currency=currency,
        league=league,
        status="band",
        max_stats=tuple(max_selected),
    )


def _seller_key(listing: Any) -> str:
    """Stable seller dedup key; tolerates missing/None account names."""
    account = getattr(listing, "account_name", None)
    if account is not None:
        key = str(account).strip().lower()
        if key:
            return key
    listing_id = getattr(listing, "listing_id", None)
    if listing_id is not None:
        key = str(listing_id).strip().lower()
        if key:
            return key
    return f"__listing_{id(listing)}"


def deduplicate_by_seller(listings: list[ComparableListing]) -> list[ComparableListing]:
    """Keep only the cheapest listing per seller, sorted by raw price ascending.

    Callers must pass prices already normalized to the SAME currency (typically
    chaos). Account names may be None/absent: ``listing_id`` is used as fallback.
    """
    best_by_seller: dict[str, ComparableListing] = {}
    for lst in listings:
        try:
            price = float(lst.price_amount)
        except (TypeError, ValueError, AttributeError):
            continue
        if not math.isfinite(price):
            continue
        key = _seller_key(lst)
        prev = best_by_seller.get(key)
        if prev is None or price < float(prev.price_amount):
            best_by_seller[key] = lst

    return sorted(
        best_by_seller.values(),
        key=lambda x: (
            float(x.price_amount),
            str(getattr(x, "account_name", None) or "").lower(),
            str(getattr(x, "listing_id", "") or ""),
        ),
    )


# A price level is real once enough sellers ask within this factor of it.
MAJORITY_BAND = 1.2
MAJORITY_SHARE = 0.4
# Fallback for spread-out markets: an ask under this share of the median is a lowball.
LOWBALL_RATIO = 0.8


def majority_floor(prices: list[float]) -> tuple[float, int]:
    """(cheapest price that a real group of sellers holds, lowballs under it).

    Takes one price per seller. A group is at least 3 sellers and 40 % of the
    listings, so a few price fixers are skipped while a large cheap group is
    the market. Never skips more than half of the sellers.
    """
    ordered = sorted(float(price) for price in prices)
    need = max(3, math.ceil(MAJORITY_SHARE * len(ordered)))
    for index, price in enumerate(ordered[: len(ordered) // 2 + 1]):
        held = sum(1 for other in ordered[index:] if other <= price * MAJORITY_BAND)
        if held >= need:
            return price, index
    limit = LOWBALL_RATIO * statistics.median(ordered)
    skipped = sum(1 for price in ordered if price < limit)
    return ordered[skipped], skipped


def majority_price(prices: list[float]) -> tuple[float, float, int]:
    """(price to list at, typical price of the majority, lowballs skipped)."""
    floor, skipped = majority_floor(prices)
    group = [float(q) for q in prices if floor <= float(q) <= floor * MAJORITY_BAND]
    return just_under(floor), float(statistics.median(group)), skipped


def just_under(price: float) -> float:
    """The price to list at so that it sells before the majority."""
    if price >= 5.0:
        return price - max(1.0, float(int(price * 0.02)))
    if price >= 2.0:
        return price - 0.5
    return price


def compute_robust_prices(
    listings: list[ComparableListing],
) -> tuple[float | None, float | None, list[ComparableListing]]:
    """Return (price to list at, majority price, listings deduplicated by seller)."""
    deduped = deduplicate_by_seller(listings)
    if not deduped:
        return None, None, []

    if len(deduped) >= 3:
        quick_sell, typical, _skipped = majority_price(
            [float(x.price_amount) for x in deduped]
        )
        return quick_sell, typical, deduped

    # Fewer than 3 distinct sellers: there is no majority to speak of (None)
    return None, None, deduped


def base_anchor_keys(league: str, thresholds: dict[str, Any]) -> list[BucketKey]:
    """The 7 lean base anchors: 2 floors (T15/T16) + 5 mono-stat T15 clean anchors."""
    anchors: list[BucketKey] = [
        BucketKey(
            tier=15, corrupted=True, revives_zero=True,
            top_stats=(), exclude_bricks=False, currency="chaos", league=league,
        ),
        BucketKey(
            tier=16, corrupted=True, revives_zero=True,
            top_stats=(), exclude_bricks=False, currency="chaos", league=league,
        ),
    ]
    mono = thresholds.get("anchor_mono_stats", {})
    for stat_key in STAT_KEYS:
        val = int(mono.get(stat_key, 0))
        if val > 0:
            anchors.append(
                BucketKey(
                    tier=15, corrupted=True, revives_zero=True,
                    top_stats=((stat_key, val),), exclude_bricks=False, currency="chaos", league=league,
                )
            )
    return anchors


def item_satisfies_anchor(item: WaystoneItem, anchor: BucketKey) -> bool:
    """True if `anchor` is a valid lower-bound query for `item`."""
    if item.tier != anchor.tier or item.corrupted != anchor.corrupted or item.revives_zero != anchor.revives_zero:
        return False
    if anchor.exclude_bricks and item.has_major_brick:
        return False
    i_vec = item.stats.as_tuple()
    q_vec = anchor.stat_vector()
    return all(q_vec[i] <= i_vec[i] for i in range(5))


def _blocked_reason(exc: BaseException) -> str:
    """Plain-language cause of an interrupted online check."""
    match = re.search(r"(?:blocked|wait):(\d+)", str(exc))
    if match:
        minutes = max(1, math.ceil(int(match.group(1)) / 60))
        return f"trop de requêtes, réessayez dans environ {minutes} min."
    if _is_global_rate_limit_error(exc):
        return "le site limite le nombre de requêtes, réessayez dans 10 minutes."
    return "le site n'a pas répondu."


def needs_online_check(est: Any) -> bool:
    """Uncertain and not searched online yet (each batch moves on to new ones)."""
    if not getattr(est, "unverified", False):
        return False
    if getattr(est, "live_results", None):
        return False
    return "vérif live" not in str(getattr(est, "reason", "") or "")


class WaystonePricer:
    """V2 Pricer backed by SQLite MarketStore, monotonic bounds [L, U], and cascade budget."""

    def __init__(
        self,
        config: dict[str, Any],
        trade_client: Any,
        market_store: MarketStore,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self.trade_client = trade_client
        self.store = market_store
        self.clock = clock
        self._cache_warm_lock = threading.Lock()

    @property
    def thresholds(self) -> dict[str, Any]:
        return self.config.get("thresholds", {})

    def ensure_currency_rates(self, force: bool = False) -> Any:
        """Refresh/cached auto rates (divine & exalted in chaos) via the trade_client."""
        if not bool(self.config.get("auto_currency_rates", True)):
            return None
        getter = getattr(self.trade_client, "get_currency_rates", None)
        if not callable(getter):
            return None
        try:
            rates = getter(self._current_league(), force_refresh=force)
        except Exception:
            return None
        self._reprice_stored_listings(rates)
        return rates

    def _reprice_stored_listings(self, rates: Any) -> None:
        """Stored asks must follow the rate, not the day they were collected."""
        reprice = getattr(self.store, "reprice_listings", None)
        if not callable(reprice) or getattr(rates, "source", "") not in ("auto", "cache"):
            return
        key = (rates.league, rates.divine_to_chaos, rates.exalted_to_chaos)
        if key == getattr(self, "_repriced_at", None):
            return
        try:
            reprice(*key)
        except Exception:
            return
        self._repriced_at = key

    def _manual_currency_rate(self, key: str, default: float) -> float:
        raw = self.config.get(key, default)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return float(default)
        if not math.isfinite(value) or value <= 0.0:
            return float(default)
        return value

    def _rates_ttl_seconds(self) -> float:
        raw = self.config.get("currency_rates_ttl_minutes", 30)
        try:
            minutes = float(raw)
        except (TypeError, ValueError):
            minutes = 30.0
        if not math.isfinite(minutes) or minutes < 0.0:
            minutes = 30.0
        return minutes * 60.0

    @staticmethod
    def _rate_leg_timestamp(rates: Any, leg: str) -> float:
        """Best timestamp for one currency leg; 0 when the fake has none."""
        def _num(attr: str) -> float:
            try:
                value = float(getattr(rates, attr, 0.0) or 0.0)
            except (TypeError, ValueError):
                return 0.0
            return value if math.isfinite(value) and value > 0.0 else 0.0

        div_ts = _num("divine_fetched_at")
        exa_ts = _num("exalted_fetched_at")
        if div_ts > 0.0 or exa_ts > 0.0:
            return div_ts if leg == "divine" else exa_ts
        return _num("fetched_at")

    def _resolve_rates_pair(self, rates: Any) -> tuple[float, float]:
        """Validate each leg independently and reject stale/unusable values."""
        manual_div = self._manual_currency_rate("divine_to_chaos_ratio", 22.3)
        manual_exa = self._manual_currency_rate("exalted_to_chaos_ratio", 0.0556)
        if rates is None:
            return manual_div, manual_exa
        source = str(getattr(rates, "source", "") or "").strip().lower()
        stale_flag = bool(getattr(rates, "stale", False)) or source == "fallback"
        now = self.clock()
        ttl = self._rates_ttl_seconds()

        def _leg(leg: str, attr: str, manual: float) -> float:
            try:
                value = float(getattr(rates, attr, 0.0) or 0.0)
            except (TypeError, ValueError):
                value = 0.0
            if not math.isfinite(value) or value <= 0.0:
                return manual
            ts = self._rate_leg_timestamp(rates, leg)
            if ts <= 0.0:
                # Fakes without any timestamp keep their values unless stale.
                return manual if stale_flag else value
            if now - ts > ttl:
                # A real market rate a few days old beats a hand-written default.
                if source in ("auto", "cache") and now - ts <= RATES_MAX_STALE_SECONDS:
                    return value
                return manual
            return value

        return (
            _leg("divine", "divine_to_chaos", manual_div),
            _leg("exalted", "exalted_to_chaos", manual_exa),
        )

    @property
    def divine_to_chaos(self) -> float:
        rates = self.ensure_currency_rates()
        if rates is None:
            return self._manual_currency_rate("divine_to_chaos_ratio", 22.3)
        return self._resolve_rates_pair(rates)[0]

    @property
    def exalted_to_chaos(self) -> float:
        rates = self.ensure_currency_rates()
        if rates is None:
            return self._manual_currency_rate("exalted_to_chaos_ratio", 0.0556)
        return self._resolve_rates_pair(rates)[1]

    def current_rates(self, league: str | None = None) -> tuple[float, float]:
        """Known (divine, exalted) -> chaos rates without any network I/O."""
        peek = getattr(self.trade_client, "peek_currency_rates", None)
        rates: Any = None
        if callable(peek):
            try:
                if league is not None:
                    try:
                        rates = peek(league)
                    except TypeError:
                        rates = peek()
                else:
                    try:
                        rates = peek()
                    except TypeError:
                        rates = peek(
                            self._current_league(allow_metadata_network=False)
                        )
            except Exception:
                rates = None
        return self._resolve_rates_pair(rates)

    @property
    def quote_ttl_sec(self) -> float:
        return float(self.config.get("anchor_ttl_minutes", 60)) * 60.0

    @property
    def listing_ttl_sec(self) -> float:
        return float(self.config.get("listing_ttl_minutes", 120)) * 60.0

    @property
    def min_sellers(self) -> int:
        return int(self.thresholds.get("min_distinct_sellers", 3))

    @property
    def comparable_max_distance(self) -> float:
        return float(self.config.get("comparable_max_distance", 2.0))

    @property
    def comparable_verified_distance(self) -> float:
        return float(self.config.get("comparable_verified_distance", 1.5))

    @property
    def comparable_nearest_distance(self) -> float:
        return float(self.config.get("comparable_nearest_distance", 1.0))

    @property
    def comparable_k(self) -> int:
        return max(1, int(self.config.get("comparable_k", 8)))

    @property
    def comparable_worse_penalty(self) -> float:
        return float(self.config.get("comparable_worse_penalty", 1.2))

    @property
    def comparable_better_factor(self) -> float:
        return float(self.config.get("comparable_better_factor", 0.9))

    @property
    def search_score_min(self) -> float:
        return float(self.config.get("search_value_score_min", 2.5))

    def _current_league(self, allow_metadata_network: bool = True) -> str:
        meta = getattr(self.trade_client, "metadata", None)
        if meta is None:
            peek = getattr(self.trade_client, "peek_metadata", None)
            if callable(peek):
                try:
                    meta = peek()
                except Exception:
                    meta = None
        if meta is not None:
            return str(meta.league)
        cfg_league = str(self.config.get("league", "auto")).strip()
        if cfg_league and cfg_league.lower() != "auto":
            return cfg_league
        if not allow_metadata_network:
            return "Conquerors of Wraeclast"
        try:
            return str(self.trade_client.ensure_metadata().league)
        except Exception:
            return "Conquerors of Wraeclast"

    def clear_cache(self) -> None:
        self.store.clear_all()

    def _log_calibration_safe(
        self,
        league: str,
        item_tier: int,
        confidence: str,
        local_price_c: float | None,
        live_price_c: float | None,
        route: str = "",
    ) -> None:
        try:
            if local_price_c is None or live_price_c is None:
                return
            if isinstance(local_price_c, bool) or isinstance(live_price_c, bool):
                return
            local = float(local_price_c)
            live = float(live_price_c)
            if not math.isfinite(local) or not math.isfinite(live):
                return
            if local <= 0.0 or live <= 0.0:
                return
            logger = getattr(self.store, "log_price_calibration", None)
            if callable(logger):
                logger(league, item_tier, confidence, local, live, route)
        except Exception:
            pass

    def calibration_stats(self, league: str | None = None) -> dict:
        """Aggregated local-vs-live calibration summary (never raises)."""
        try:
            getter = getattr(self.store, "calibration_summary", None)
            if callable(getter):
                summary = getter(league=league)
                if isinstance(summary, dict):
                    return summary
        except Exception:
            pass
        return {
            "count": 0,
            "within_15pct": 0.0,
            "median_abs_pct_error": None,
            "by_confidence": {
                CONFIDENCE_FIABLE: {"count": 0, "within_15pct": 0.0},
                CONFIDENCE_A_CONFIRMER: {"count": 0, "within_15pct": 0.0},
                CONFIDENCE_PEU_FIABLE: {"count": 0, "within_15pct": 0.0},
            },
        }

    def _is_verified_quote(self, quote: FloorQuoteRow | None) -> bool:
        """A quote is a confident comparable only with enough sellers AND real F3/median."""
        return (
            quote is not None
            and quote.n_sellers >= self.min_sellers
            and quote.f3_price_c is not None
            and quote.median_price_c is not None
        )

    def _default_trade_url(self, bucket: BucketKey, league: str) -> str:
        if getattr(self.trade_client, "metadata", None) is not None and hasattr(
            self.trade_client, "build_price_query"
        ):
            try:
                q_payload = self.trade_client.build_price_query(
                    bucket, self.trade_client.metadata
                )
                return self.trade_client.build_trade_web_url(q_payload, league)
            except Exception:
                return ""
        return ""

    def _local_cache_suspected_biased_gold(
        self, price_c: float, bounds: MonotonicBounds
    ) -> bool:
        """Detect a suspicious local-cache GOLD far above the known floor anchor.

        A stale/biased SQLite cache can contain only strict-query expensive
        listings (e.g. T15 32-45c) that satisfy the relaxed key-stat bucket while
        the true market is 2-3c. When a positive lower anchor/floor exists (T15
        floor 1c, mono anchors...) and the local GOLD estimate is many times
        above it, the cache comparables are not trusted as the main price.
        """
        try:
            price = float(price_c)
        except (TypeError, ValueError):
            return False
        if not math.isfinite(price) or price < 20.0:
            return False
        if tier_for_price_chaos(price, self.thresholds) != PriceTier.GOLD:
            return False
        lower: float | None = None
        for candidate in (bounds.lower_c, bounds.lower_widened_c):
            if candidate is None or isinstance(candidate, bool):
                continue
            try:
                value = float(candidate)
            except (TypeError, ValueError):
                continue
            if math.isfinite(value) and value > 0.0:
                lower = value if lower is None else max(lower, value)
        if lower is None or lower <= 0.0:
            return False
        max_ratio = _config_float(
            self.config, "local_gold_max_lower_ratio", 4.0, minimum=1.0
        )
        return price > lower * max_ratio

    def _local_low_cache_needs_live(
        self,
        item: WaystoneItem,
        price_c: float,
        entries: list[tuple[float, float, ComparableListing]],
        site_bucket: BucketKey,
    ) -> bool:
        """A cheap T15 local kNN backed only by mono-currency cache is not Fiable.

        Real T15 low items are often priced in Exalted (0.3c) while the SQLite
        cache only has old chaos anchors/listings around 1c. Without a recent
        site quote for the exact bucket, keep the numeric estimate but downgrade
        confidence so a live check is required.
        """
        if item.tier != 15:
            return False
        try:
            price = float(price_c)
        except (TypeError, ValueError):
            return False
        if not math.isfinite(price) or price <= 0.0:
            return False
        max_price = _config_float(
            self.config, "local_near_floor_max_chaos", 2.0, minimum=0.0
        )
        if price > max_price:
            return False
        getter = getattr(self.store, "get_exact_quote", None)
        if callable(getter):
            try:
                if getter(site_bucket, max_age_sec=self.quote_ttl_sec) is not None:
                    return False
            except Exception:
                pass
        currencies: set[str] = set()
        for _p, _d, listing in entries:
            cur = str(getattr(listing, "price_currency", "") or "").strip().lower()
            if cur:
                currencies.add(cur)
        return len(currencies) <= 1

    @staticmethod
    def _listing_price_chaos(
        listing: Any, divine_to_chaos: float, exalted_to_chaos: float
    ) -> float | None:
        """Convert a listing's raw price/currency into finite positive chaos.

        Deliberately ignores any cached ``listing.price_chaos`` (which may have
        been frozen with another rate/league) and re-converts every time.
        """
        currency = str(getattr(listing, "price_currency", "") or "").strip().lower()
        if currency not in ("chaos", "divine", "exalted"):
            return None
        try:
            amount = float(getattr(listing, "price_amount", None))
        except (TypeError, ValueError):
            return None
        if not math.isfinite(amount):
            return None
        try:
            converted = convert_to_chaos(
                amount, currency, divine_to_chaos, exalted_to_chaos
            )
            price_c = float(converted) if converted is not None else None
        except (TypeError, ValueError):
            return None
        if price_c is None or not math.isfinite(price_c) or price_c <= 0.0:
            return None
        return price_c

    def _comparable_prices(
        self,
        matches: list[tuple[ComparableListing, float]],
        league: str | None = None,
        rates: tuple[float, float] | None = None,
    ) -> list[tuple[float, float, ComparableListing]]:
        div, exa = rates if rates is not None else self.current_rates(league)
        entries: list[tuple[float, float, ComparableListing]] = []
        for listing, dist in matches:
            price_c = self._listing_price_chaos(listing, div, exa)
            if price_c is None:
                continue
            try:
                dist_val = float(dist)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(dist_val):
                continue
            entries.append((price_c, dist_val, listing))
        return entries

    def _best_effort_tier(self, price_c: float) -> PriceTier:
        """Numeric tier mapping that can never emit UNKNOWN or GOLD < 20c."""
        tier = tier_for_price_chaos(float(price_c), self.thresholds)
        if tier == PriceTier.GOLD and float(price_c) < 20.0:
            tier = PriceTier.GREEN
        return tier

    def _best_effort_weighted(
        self, entries: list[tuple[float, float, ComparableListing]]
    ) -> tuple[float, float, float]:
        """Best-effort (weighted median, quick sell, nearest dist) from entries.

        Distance decay is exponential with a floor weight so even extremely far
        listings keep a minimal influence (at least one seller always counts).
        """
        entries = _finite_entries(entries)
        if not entries:
            return 1e-6, 1e-6, 0.0
        prices = [p for p, _d, _l in entries]
        weights = [max(0.01, math.exp(-0.5 * d * d)) for _p, d, _l in entries]
        median_c = float(weighted_median(prices, weights))
        sorted_prices = sorted(prices)
        if len(sorted_prices) >= 3:
            quick_sell = float(sorted_prices[2])
        else:
            quick_sell = float(weighted_quantile(prices, weights, 0.25))
        nearest = min(float(d) for _p, d, _l in entries)
        quick_sell = min(quick_sell, median_c)
        return max(1e-6, median_c), max(1e-6, quick_sell), nearest

    def _has_far_cheap_conflict(
        self, entries: list[tuple[float, float, ComparableListing]]
    ) -> bool:
        """True if a far (> max distance) seller undercuts the close center by 50%."""
        close_entries = [
            e for e in entries if e[1] <= self.comparable_max_distance
        ]
        if not close_entries:
            return False
        close_weights = [
            max(0.01, math.exp(-0.5 * float(e[1]) ** 2)) for e in close_entries
        ]
        close_center, _qs, _disp, _ext = _weighted_price_center(
            close_entries, close_weights, min_cluster=self.min_sellers
        )
        return any(
            e[1] > self.comparable_max_distance and e[0] < 0.5 * close_center
            for e in entries
        )

    def _heuristic_baseline_c(self, item: WaystoneItem) -> float:
        """Positive fallback price when no listing and no bound price exists."""
        if item.tier >= 16:
            base = 4.0
        elif item.tier == 15:
            base = 1.0
        else:
            base = 0.5
        if not item.corrupted:
            base *= 0.7
        if item.revives == 0:
            pass
        elif item.revives is None:
            # Unknown revives must not be treated as certain rev0 value.
            base *= 0.95
        else:
            base *= 0.9
        score = max(0.0, float(stat_value_score(item, self.thresholds)))
        return max(0.1, base + 0.15 * score)

    def _should_log_calibration(self, est: PriceEstimate) -> bool:
        """Only calibrate against estimates backed by exploitable live listings."""
        if not getattr(est, "live_results", None):
            return False
        reason = str(getattr(est, "reason", "") or "")
        if "sans annonce exploitable" in reason:
            return False
        return True

    @property
    def model_max_age_sec(self) -> float:
        return (
            _config_float(
                self.config,
                "model_max_age_hours",
                comparables_model.MAX_AGE_HOURS,
                minimum=0.0,
            )
            * 3600.0
        )

    def _model_result(
        self, item: WaystoneItem, league: str
    ) -> comparables_model.ModelResult | None:
        getter = getattr(self.store, "get_model_samples", None)
        if not callable(getter) or not self.config.get("comparables_model_enabled", True):
            return None
        samples = getter(
            league, item.corrupted, item.revives_zero, self.model_max_age_sec
        )
        return comparables_model.estimate(
            item.tier,
            item.stats.as_tuple(),
            samples,
            self.clock(),
            min_listings=int(
                _config_float(
                    self.config,
                    "model_min_listings",
                    comparables_model.MIN_LISTINGS,
                    minimum=3.0,
                )
            ),
        )

    def _estimate_from_live_quote(
        self,
        item: WaystoneItem,
        bounds: MonotonicBounds,
        bucket: BucketKey,
        trade_url: str,
    ) -> PriceEstimate | None:
        """The stored result of a recent live search for these exact stats."""
        hours = _config_float(self.config, "live_quote_valid_hours", 6.0, minimum=0.0)
        quote = self.store.get_exact_quote(bucket, max_age_sec=hours * 3600.0)
        if quote is None or quote.n_sellers < 3:
            return None
        quick_sell, typical = quote.f3_price_c, quote.median_price_c
        if not quick_sell or not typical:
            return None
        minutes = max(0, int((self.clock() - quote.fetched_at) // 60))
        age = f"{minutes} min" if minutes < 90 else f"{round(minutes / 60)} h"
        detail = f"vérifié en ligne il y a {age} ({quote.n_sellers} vendeurs)"
        low_c, high_c = _safe_price_range(quick_sell, typical, typical)
        explanation = _build_explanation(
            CONFIDENCE_FIABLE,
            detail,
            _price_line_text(typical, quick_sell, low_c, high_c),
            "Comparables : annonces en cours au moment de la vérification",
            item,
            self.thresholds,
        )
        return PriceEstimate(
            item=item,
            price_tier=self._best_effort_tier(typical),
            currency="chaos",
            quick_sell=quick_sell,
            market_price=typical,
            distinct_sellers=quote.n_sellers,
            comparables=bounds.dominating_listings[:8],
            bucket_key=bucket,
            trade_url=quote.trade_url or trade_url,
            reason=f"{CONFIDENCE_FIABLE} — {detail}",
            from_cache=True,
            is_forced_gold_peak=is_obvious_big_peak(item, self.thresholds),
            unverified=False,
            lower_bound_c=bounds.lower_c,
            upper_bound_c=bounds.upper_c,
            price_bound="",
            confidence_level=CONFIDENCE_FIABLE,
            price_range_low_c=low_c,
            price_range_high_c=high_c,
            explanation=explanation,
        )

    def _estimate_from_model(
        self,
        item: WaystoneItem,
        model: comparables_model.ModelResult,
        bounds: MonotonicBounds,
        bucket: BucketKey,
        trade_url: str,
    ) -> PriceEstimate:
        confidence = {
            comparables_model.SURE: CONFIDENCE_FIABLE,
            comparables_model.FAIR: CONFIDENCE_A_CONFIRMER,
            comparables_model.WEAK: CONFIDENCE_PEU_FIABLE,
        }[model.level]
        age = (
            f"{model.age_hours:.0f} h"
            if model.age_hours >= 1.0
            else "moins d'une heure"
        )
        # Measured against an independent search, the local model often sits far
        # under the majority for valuable Waystones: only a live check settles it.
        check_online = model.price >= 5.0
        if check_online and confidence == CONFIDENCE_FIABLE:
            confidence = CONFIDENCE_A_CONFIRMER
        count = len(model.neighbours)
        detail = (
            f"{count} vendeurs aux stats les plus proches "
            f"(écart {model.distance:.2f}), annonces vues il y a {age}"
        )
        explanation = _build_explanation(
            confidence,
            detail,
            _price_line_text(model.price, model.quick_sell, model.low, model.high),
            "Comparables : modèle de proximité sur les annonces locales",
            item,
            self.thresholds,
        )
        return PriceEstimate(
            item=item,
            price_tier=self._best_effort_tier(model.price),
            currency="chaos",
            quick_sell=model.quick_sell,
            market_price=model.price,
            distinct_sellers=count,
            comparables=[self.store.listing_from_sample(n) for n in model.neighbours],
            bucket_key=bucket,
            trade_url=trade_url,
            reason=f"{confidence} — {detail}",
            from_cache=True,
            is_forced_gold_peak=is_obvious_big_peak(item, self.thresholds),
            unverified=check_online or model.level != comparables_model.SURE,
            lower_bound_c=bounds.lower_c,
            upper_bound_c=bounds.upper_c,
            price_bound="",
            confidence_level=confidence,
            price_range_low_c=model.low,
            price_range_high_c=model.high,
            explanation=explanation,
        )

    def _build_best_effort_estimate(
        self,
        item: WaystoneItem,
        entries: list[tuple[float, float, ComparableListing]],
        bounds: MonotonicBounds | None,
        bucket: BucketKey,
        trade_url: str,
        reason: str,
        *,
        confidence_level: str = CONFIDENCE_PEU_FIABLE,
        source_line: str = "",
    ) -> PriceEstimate:
        entries = _finite_entries(entries)
        _raw_median, _raw_qs, nearest = self._best_effort_weighted(entries)
        weights = [max(0.01, math.exp(-0.5 * float(d) * float(d))) for _p, d, _l in entries]
        median_c, quick_sell, dispersion, extreme = _weighted_price_center(
            entries, weights, min_cluster=self.min_sellers
        )
        if extreme and confidence_level == CONFIDENCE_FIABLE:
            confidence_level = CONFIDENCE_A_CONFIRMER
        wide_range = extreme or self._has_far_cheap_conflict(entries)
        low_c, high_c = _range_from_entries(
            entries,
            median_c,
            p_low=0.2,
            p_high=0.8,
            fallback_pct=0.35,
            flat_weights=wide_range,
        )
        tier = self._best_effort_tier(median_c)
        if not source_line:
            source_line = (
                f"Comparables : cache local ({len(entries)} annonces fraîches)"
            )
        detail = (
            f"{len(entries)} vendeurs, écart {nearest:.2f}, "
            f"dispersion {dispersion * 100:.0f} %"
        )
        explanation = _build_explanation(
            confidence_level,
            detail,
            _price_line_text(median_c, quick_sell, low_c, high_c),
            source_line,
            item,
            self.thresholds,
        )
        return PriceEstimate(
            item=item,
            price_tier=tier,
            currency="chaos",
            quick_sell=quick_sell,
            market_price=median_c,
            distinct_sellers=len(entries),
            comparables=[l for _p, _d, l in entries[:8]],
            bucket_key=bucket,
            trade_url=trade_url,
            reason=reason,
            from_cache=True,
            is_forced_gold_peak=is_obvious_big_peak(item, self.thresholds),
            unverified=(confidence_level != CONFIDENCE_FIABLE),
            lower_bound_c=bounds.lower_c if bounds is not None else None,
            upper_bound_c=bounds.upper_c if bounds is not None else None,
            price_bound="approx",
            confidence_level=confidence_level,
            price_range_low_c=low_c,
            price_range_high_c=high_c,
            explanation=explanation,
        )

    def _estimate_from_comparables(
        self,
        item: WaystoneItem,
        bounds: MonotonicBounds,
        bucket: BucketKey,
        trade_url: str = "",
        league: str = "",
    ) -> tuple[PriceEstimate | None, dict[str, Any] | None]:
        """kNN comparable estimate over fresh real listings in SQLite.

        Returns ``(verified_estimate, weak_info)``. A verified estimate needs
        not-inconsistent bounds, >= min_sellers distinct sellers, >= min_sellers
        comps within ``comparable_verified_distance`` and a nearest comp within
        ``comparable_nearest_distance``. Otherwise ``weak_info`` describes the
        nearest fresh listings (same partition, else relaxed same-tier) so the
        caller can always emit a numeric best-effort estimate.
        """
        lg = league or bucket.league or self._current_league()
        rates = self.current_rates(lg)
        site_bucket = build_site_bucket_key(
            item, self.thresholds, league=lg, config=self.config
        )
        min_stats = tuple(site_bucket.top_stats)
        if not trade_url:
            trade_url = self._default_trade_url(site_bucket, lg)
        # Fetch a wider candidate window so cheap far substitutes remain visible
        # to the anti-thin-cluster guard below (not just the nearest 8). Every
        # candidate must satisfy the site bucket key-stat minimums: listings
        # outside the bucket are not comparable and must never enter pricing.
        max_k = max(24, self.comparable_k * 3)
        matches = self.store.get_nearest_listings(
            item,
            lg,
            listing_ttl_sec=self.listing_ttl_sec,
            max_k=max_k,
            same_partition=True,
            worse_penalty=self.comparable_worse_penalty,
            better_factor=self.comparable_better_factor,
            min_stats=min_stats,
        )
        matches = [
            (lst, dist)
            for lst, dist in matches
            if _stats_satisfy_min_stats(getattr(lst, "stats", None), min_stats)
        ]
        entries = self._comparable_prices(matches, league=lg, rates=rates)
        partition = "same"
        if not entries:
            matches = self.store.get_nearest_listings(
                item,
                lg,
                listing_ttl_sec=self.listing_ttl_sec,
                max_k=max_k,
                same_partition=False,
                worse_penalty=self.comparable_worse_penalty,
                better_factor=self.comparable_better_factor,
                min_stats=min_stats,
            )
            matches = [
                (lst, dist)
                for lst, dist in matches
                if _stats_satisfy_min_stats(getattr(lst, "stats", None), min_stats)
            ]
            entries = self._comparable_prices(matches, league=lg, rates=rates)
            partition = "relaxed"
        if not entries:
            return None, None

        close_entries = [e for e in entries if e[1] <= self.comparable_max_distance]
        nearest = min(d for _p, d, _l in close_entries) if close_entries else min(
            d for _p, d, _l in entries
        )
        within = [e for e in close_entries if e[1] <= self.comparable_verified_distance]
        verified = (
            not bounds.inconsistent
            and partition == "same"
            and len(close_entries) >= self.min_sellers
            and len(within) >= self.min_sellers
            and nearest <= self.comparable_nearest_distance
        )
        if verified:
            # Refuse a thin expensive exact cluster when enough distinct sellers
            # offer far cheaper substitutes beyond comparable_max_distance.
            close_weights = [
                max(0.01, math.exp(-0.5 * float(e[1]) ** 2))
                for e in close_entries
            ]
            close_center, _cw_qs, _cw_disp, _cw_ext = _weighted_price_center(
                close_entries, close_weights, min_cluster=self.min_sellers
            )
            far_cheap_sellers = {
                _seller_key(e[2])
                for e in entries
                if e[1] > self.comparable_max_distance
                and e[0] < 0.5 * close_center
            }
            # Even a single distinct far cheaper seller disqualifies a thin
            # expensive exact cluster from the verified/Fiable branch.
            if far_cheap_sellers:
                verified = False
        prices = [p for p, _d, _l in entries]
        info: dict[str, Any] = {
            "n": len(entries),
            "nearest": min(d for _p, d, _l in entries),
            "within": len(within),
            "min_price": min(prices),
            "max_price": max(prices),
            "comps": [l for _p, _d, l in entries[:8]],
            "entries": entries,
            "partition": partition,
        }
        if not verified:
            return None, info

        # Verified path preserves the historical close-comparable behavior:
        # only listings within comparable_max_distance feed the estimate.
        verified_entries = close_entries or entries
        weights = [math.exp(-0.5 * d * d) for _p, d, _l in verified_entries]
        median_c, quick_sell, dispersion, extreme = _weighted_price_center(
            verified_entries, weights, min_cluster=self.min_sellers
        )
        if self._local_cache_suspected_biased_gold(median_c, bounds):
            info["biased_cache"] = True
            return None, info
        tier = self._best_effort_tier(median_c)
        n_sellers = len(verified_entries)
        max_dispersion = _config_float(
            self.config, "comparable_max_dispersion", 0.50, minimum=0.0
        )
        low_cache_suspect = self._local_low_cache_needs_live(
            item, median_c, verified_entries, site_bucket
        )
        if low_cache_suspect:
            confidence = CONFIDENCE_PEU_FIABLE
        else:
            confidence = (
                CONFIDENCE_FIABLE
                if (
                    n_sellers >= self.min_sellers
                    and dispersion <= max_dispersion
                    and not extreme
                )
                else CONFIDENCE_A_CONFIRMER
            )
        low_c, high_c = _range_from_entries(
            verified_entries, median_c, p_low=0.2, p_high=0.8, fallback_pct=0.35
        )
        detail = (
            f"{n_sellers} vendeurs proches (écart {nearest:.2f}, "
            f"dispersion {dispersion * 100:.0f} %)"
        )
        if low_cache_suspect:
            detail += " ? cache local mono-devise proche plancher, live requis"
        explanation = _build_explanation(
            confidence,
            detail,
            _price_line_text(median_c, quick_sell, low_c, high_c),
            f"Comparables : cache local ({n_sellers} annonces fraîches)",
            item,
            self.thresholds,
        )
        return (
            PriceEstimate(
                item=item,
                price_tier=tier,
                currency="chaos",
                quick_sell=quick_sell,
                market_price=median_c,
                distinct_sellers=n_sellers,
                comparables=[l for _p, _d, l in verified_entries[:8]],
                bucket_key=site_bucket,
                trade_url=trade_url,
                reason=(
                    f"Comparables proches ({n_sellers} vendeurs, "
                    f"écart {nearest:.2f}, méd={median_c:.1f}c)"
                ),
                from_cache=True,
                is_forced_gold_peak=is_obvious_big_peak(item, self.thresholds),
                unverified=(confidence != CONFIDENCE_FIABLE),
                lower_bound_c=bounds.lower_c,
                upper_bound_c=bounds.upper_c,
                price_bound="",
                confidence_level=confidence,
                price_range_low_c=low_c,
                price_range_high_c=high_c,
                explanation=explanation,
            ),
            info,
        )

    def _potential_value_chaos(
        self, est: PriceEstimate, bounds: MonotonicBounds | None = None
    ) -> float | None:
        """Lower-bound-only price signal in chaos for search-worthiness decisions.

        Deliberately ignores upper_bound_c / midpoints: a far-superior listing
        can create an inflated upper bound that must NEVER trigger exact searches.
        """
        vals: list[float] = []
        if est.lower_bound_c is not None:
            vals.append(float(est.lower_bound_c))
        if bounds is not None and bounds.lower_c is not None:
            vals.append(float(bounds.lower_c))
        if est.price_bound == "lower" and est.market_price is not None:
            if (est.currency or "chaos").strip().lower() == "chaos":
                vals.append(float(est.market_price))
            else:
                div, exa = self.current_rates()
                converted = convert_to_chaos(
                    float(est.market_price), est.currency, div, exa
                )
                if converted is not None:
                    vals.append(float(converted))
        if not vals:
            return None
        return max(vals)

    def _raw_item_stats_valuable(self, item: WaystoneItem) -> bool:
        """True if any high anchor stat is hit OR composite score is strong.

        Deliberately does NOT require 2 anchor hits: a single very high drop
        (D135-145) or very high effectiveness (E45-57) is enough to be worth a
        targeted band search.
        """
        if item.tier < 15:
            return False
        stats = item.stats.as_dict()
        anchor = self.thresholds.get("anchor_mono_stats") or DEFAULT_HIGH_ANCHOR_STATS
        for key in STAT_KEYS:
            threshold = int(anchor.get(key, 0))
            if threshold > 0 and int(stats.get(key, 0)) >= threshold:
                return True
        if is_obvious_big_peak(item, self.thresholds):
            return True
        return stat_value_score(item, self.thresholds) >= self.search_score_min

    def _item_worth_search(
        self,
        item: WaystoneItem,
        est: PriceEstimate | None = None,
        bounds: MonotonicBounds | None = None,
    ) -> bool:
        """Whether a targeted band search can pay off for this item."""
        if item.tier < 15:
            return False
        if self._raw_item_stats_valuable(item):
            return True
        if est is not None:
            # A proven GOLD lower bound already resolved the item locally; an
            # unverified item with a high *lower* bound may still deserve a
            # targeted check, but upper bounds NEVER trigger searches.
            lower = self._potential_value_chaos(est, bounds)
            blue_max = float(self.thresholds.get("tier_blue_max_chaos", 10.0))
            if lower is not None and lower > blue_max:
                return True
        return False

    # Backward-compatible alias (old tests/callers)
    def _item_worth_exact_search(
        self,
        item: WaystoneItem,
        est: PriceEstimate,
        bounds: MonotonicBounds | None = None,
    ) -> bool:
        return self._item_worth_search(item, est, bounds)

    def evaluate_local(
        self,
        item: WaystoneItem,
        league: str | None = None,
    ) -> tuple[PriceEstimate, bool]:
        """Evaluate an item 100% locally using kNN comparables + honest bounds.

        Returns (estimate, needs_live_check).
        - Verified local estimates come ONLY from nearest-neighbor comparables
          over fresh real listings (>= min_sellers sellers, >=3 within verified
          distance, nearest within nearest distance). No quote F3/median is ever
          used as an exact price.
        - Monotonic bounds can only (a) prove GOLD via L' >= gold_min, (b) prove
          GRAY via U' < gray_max, or (c) classify a bracket when BOTH widened
          bounds land in the same tier (shown as an approx range).
        - Everything else gets a numeric best-effort estimate (nearest fresh
          listings, relaxed partition, or L/U/heuristic floor) flagged
          unverified=True with a "Peu fiable" reason and needs_live=True.
          UNKNOWN is never emitted.
        """
        if item.tier <= 14:
            explanation = _build_explanation(
                CONFIDENCE_FIABLE,
                "palier ≤ 14 sans valeur marchande",
                _price_line_text(0.0, 0.0, 0.0, 0.0),
                "Comparables : aucun appel API nécessaire",
                item,
                self.thresholds,
            )
            return (
                PriceEstimate(
                    item=item,
                    price_tier=PriceTier.GRAY,
                    currency="chaos",
                    quick_sell=0.0,
                    market_price=0.0,
                    distinct_sellers=0,
                    comparables=[],
                    bucket_key=None,
                    trade_url="",
                    reason="Tier ≤ 14 (sans valeur, 0 appel API)",
                    from_cache=True,
                    unverified=False,
                    confidence_level=CONFIDENCE_FIABLE,
                    price_range_low_c=0.0,
                    price_range_high_c=0.0,
                    explanation=explanation,
                ),
                False,
            )

        lg = league or self._current_league()
        # The local kNN is filtered by the same key-stat bucket as the official
        # site query, so expose that exact bucket/URL to the UI as well.
        site_key = build_site_bucket_key(
            item, self.thresholds, league=lg, config=self.config
        )
        trade_url = self._default_trade_url(site_key, lg)

        bounds = self.store.compute_bounds(
            item=item,
            league=lg,
            quote_ttl_sec=self.quote_ttl_sec,
            listing_ttl_sec=self.listing_ttl_sec,
            min_sellers=self.min_sellers,
        )

        # What the site showed for these exact stats within the quote TTL wins
        # over any local estimate: a re-scan must not undo a live check.
        checked = self._estimate_from_live_quote(item, bounds, site_key, trade_url)
        if checked is not None:
            return checked, False

        model = self._model_result(item, lg)
        if model is not None:
            est = self._estimate_from_model(item, model, bounds, site_key, trade_url)
            return est, model.level != comparables_model.SURE

        comp_est, weak_info = self._estimate_from_comparables(
            item, bounds, site_key, trade_url, league=lg
        )
        if comp_est is not None:
            return comp_est, (comp_est.confidence_label != CONFIDENCE_FIABLE)

        gold_min = float(self.thresholds.get("tier_gold_min_chaos", 20.0))
        gold_floor = max(20.0, gold_min)
        gray_max = float(self.thresholds.get("tier_gray_max_chaos", 1.0))
        big_peak = is_obvious_big_peak(item, self.thresholds)
        L = bounds.lower_c
        U = bounds.upper_c
        Lw = bounds.lower_widened_c
        Uw = bounds.upper_widened_c

        # 1) Lower bound alone proves GOLD (>= max(gold_min, 20c)): display L'.
        if Lw is not None and Lw >= gold_floor and not bounds.inconsistent:
            price = float(Lw)
            upper_high = (
                float(U) if U is not None and float(U) >= price else price * 1.15
            )
            low_c, high_c = _safe_price_range(price, upper_high, price)
            confidence = CONFIDENCE_FIABLE
            explanation = _build_explanation(
                confidence,
                f"borne basse prouvée L'={Lw:.1f}c ≥ {gold_floor:g}c (GOLD certain)",
                _price_line_text(price, price, low_c, high_c, prefix="≥"),
                "Comparables : preuve locale (plancher F3 vérifié)",
                item,
                self.thresholds,
            )
            return (
                PriceEstimate(
                    item=item,
                    price_tier=PriceTier.GOLD,
                    currency="chaos",
                    quick_sell=price,
                    market_price=price,
                    distinct_sellers=bounds.upper_distinct_sellers,
                    comparables=bounds.dominating_listings[:8],
                    bucket_key=site_key,
                    trade_url=trade_url,
                    reason=(
                        f"Plancher L'={Lw:.1f}c ≥ {gold_floor:g}c → GOLD certain "
                        f"(prix ≥{price:.1f}c)"
                    ),
                    from_cache=True,
                    is_forced_gold_peak=big_peak,
                    unverified=False,
                    lower_bound_c=L,
                    upper_bound_c=U,
                    price_bound="lower",
                    confidence_level=confidence,
                    price_range_low_c=low_c,
                    price_range_high_c=high_c,
                    explanation=explanation,
                ),
                False,
            )

        # 2) Both widened bounds proven in the SAME tier -> valid bracket.
        #    Uses widened L'/U' consistently for display, confidence and range.
        if Lw is not None and Uw is not None and not bounds.inconsistent:
            t_low = self._best_effort_tier(Lw)
            t_high = self._best_effort_tier(Uw)
            if t_low == t_high:
                low_val = float(Lw)
                high_val = float(Uw)
                if low_val > high_val:
                    low_val, high_val = high_val, low_val
                mid = (low_val + high_val) / 2.0
                ratio = (high_val / low_val) if low_val > 0 else float("inf")
                narrow = low_val > 0 and ratio <= 1.5
                confidence = (
                    CONFIDENCE_FIABLE if narrow else CONFIDENCE_A_CONFIRMER
                )
                low_c, high_c = _safe_price_range(low_val, high_val, mid)
                quick_c = float(Lw) if Lw is not None else low_val
                explanation = _build_explanation(
                    confidence,
                    (
                        f"fourchette locale prouvée élargie "
                        f"[{low_val:.1f}–{high_val:.1f}c], ratio {ratio:.2f}"
                    ),
                    _price_line_text(mid, quick_c, low_c, high_c, prefix="≈"),
                    "Comparables : bornes locales (plancher + plafond élargis)",
                    item,
                    self.thresholds,
                )
                return (
                    PriceEstimate(
                        item=item,
                        price_tier=t_low,
                        currency="chaos",
                        quick_sell=quick_c,
                        market_price=mid,
                        distinct_sellers=bounds.upper_distinct_sellers,
                        comparables=bounds.dominating_listings[:8],
                        bucket_key=site_key,
                        trade_url=trade_url,
                        reason=(
                            f"Fourchette locale élargie [{low_val:.1f}c – {high_val:.1f}c] "
                            f"(L'={Lw:.1f}c, U'={Uw:.1f}c)"
                        ),
                        from_cache=True,
                        is_forced_gold_peak=big_peak,
                        unverified=(confidence != CONFIDENCE_FIABLE),
                        lower_bound_c=L,
                        upper_bound_c=U,
                        price_bound="approx",
                        confidence_level=confidence,
                        price_range_low_c=low_c,
                        price_range_high_c=high_c,
                        explanation=explanation,
                    ),
                    (confidence != CONFIDENCE_FIABLE),
                )

        # 3) Widened upper bound below gray_max proves GRAY (<1c) certain: display U'.
        if Uw is not None and Uw < gray_max and not bounds.inconsistent:
            upper = float(Uw)
            low_c, high_c = _safe_price_range(0.0, upper, upper)
            confidence = CONFIDENCE_FIABLE
            explanation = _build_explanation(
                confidence,
                f"borne haute prouvée U'={Uw:.2f}c < {gray_max:g}c (GRIS certain)",
                _price_line_text(upper, upper, low_c, high_c, prefix="≤"),
                "Comparables : preuve locale (plafond vérifié)",
                item,
                self.thresholds,
            )
            return (
                PriceEstimate(
                    item=item,
                    price_tier=PriceTier.GRAY,
                    currency="chaos",
                    quick_sell=upper,
                    market_price=upper,
                    distinct_sellers=bounds.upper_distinct_sellers,
                    comparables=bounds.dominating_listings[:8],
                    bucket_key=site_key,
                    trade_url=trade_url,
                    reason=f"Borne haute U'={Uw:.1f}c < {gray_max:g}c → GRIS certain (local)",
                    from_cache=True,
                    is_forced_gold_peak=big_peak,
                    unverified=False,
                    lower_bound_c=None,
                    upper_bound_c=U,
                    price_bound="upper",
                    confidence_level=confidence,
                    price_range_low_c=low_c,
                    price_range_high_c=high_c,
                    explanation=explanation,
                ),
                False,
            )

        # 4) Always return a numeric best-effort price (never UNKNOWN / None),
        #    with confidence-derived prefix ("À confirmer" vs "Peu fiable").
        entries = weak_info.get("entries") if weak_info is not None else None
        if entries:
            entries = _finite_entries(entries)
        rejected_biased = bool(weak_info and weak_info.get("biased_cache"))
        if rejected_biased:
            entries = None
        if entries:
            partition = str(weak_info.get("partition") or "same")
            _raw_median, _qs, nearest = self._best_effort_weighted(entries)
            weights = [
                max(0.01, math.exp(-0.5 * float(d) * float(d)))
                for _p, d, _l in entries
            ]
            median_c, _robust_qs, _disp, _extreme = _weighted_price_center(
                entries, weights, min_cluster=self.min_sellers
            )
            if self._local_cache_suspected_biased_gold(median_c, bounds):
                rejected_biased = True
                entries = None
        if entries:
            partition = str(weak_info.get("partition") or "same")
            _raw_median, _qs, nearest = self._best_effort_weighted(entries)
            weights = [
                max(0.01, math.exp(-0.5 * float(d) * float(d)))
                for _p, d, _l in entries
            ]
            median_c, _robust_qs, _disp, _extreme = _weighted_price_center(
                entries, weights, min_cluster=self.min_sellers
            )
            if partition == "relaxed":
                detail = (
                    f"comparables relâchés (même palier, {len(entries)} vendeurs, "
                    f"écart {nearest:.2f}, méd={median_c:.1f}c)"
                )
            else:
                detail = (
                    f"comparables éloignés/insuffisants ({len(entries)} vendeurs, "
                    f"écart {nearest:.2f}, {weak_info.get('within', 0)}/{self.min_sellers} proches, "
                    f"méd={median_c:.1f}c)"
                )
            if bounds.inconsistent:
                detail += " — bornes locales incohérentes"
            reasonable = (
                partition == "same"
                and len(entries) >= self.min_sellers
                and nearest <= self.comparable_verified_distance
            )
            weak_confidence = (
                CONFIDENCE_A_CONFIRMER if reasonable else CONFIDENCE_PEU_FIABLE
            )
            est = self._build_best_effort_estimate(
                item,
                entries,
                bounds,
                site_key,
                trade_url,
                f"{weak_confidence} — {detail}",
                confidence_level=weak_confidence,
                source_line=(
                    f"Comparables : cache local ({len(entries)} annonces fraîches)"
                ),
            )
            return est, True

        # No fresh listing at all (same partition nor relaxed): use widened
        # floor L' (fallback L) or widened ceiling U' (fallback U), else heuristic.
        price_prefix = ""
        price_bound = "approx"
        floor_price = Lw if Lw is not None and math.isfinite(float(Lw)) and float(Lw) > 0 else None
        if floor_price is None and L is not None and math.isfinite(float(L)) and float(L) > 0:
            floor_price = float(L)
        ceil_price = Uw if Uw is not None and math.isfinite(float(Uw)) and float(Uw) > 0 else None
        if ceil_price is None and U is not None and math.isfinite(float(U)) and float(U) > 0:
            ceil_price = float(U)
        if rejected_biased:
            heuristic_price = self._heuristic_baseline_c(item)
            price = max(float(heuristic_price), float(floor_price or 0.0))
            basis = (
                "estimation prudente locale (cache comparables biaisé) "
                f"{price:.1f}c"
            )
            confidence = CONFIDENCE_PEU_FIABLE
            low_c, high_c = _safe_price_range(
                price * 0.70, price * 1.30, price, fallback_pct=0.30
            )
            price_prefix = ""
            price_bound = "approx"
        elif floor_price is not None:
            price = float(floor_price)
            basis = f"plancher local {price:.1f}c"
            confidence = CONFIDENCE_A_CONFIRMER
            high_bound = (
                float(U) if U is not None and float(U) >= price else price * 1.15
            )
            low_c, high_c = _safe_price_range(price, high_bound, price)
            price_prefix = "≥"
            price_bound = "lower"
        elif ceil_price is not None:
            price = float(ceil_price)
            basis = f"plafond local {price:.1f}c"
            confidence = CONFIDENCE_A_CONFIRMER
            low_c, high_c = _safe_price_range(0.0, price, price)
            price_prefix = "≤"
            price_bound = "upper"
        else:
            price = self._heuristic_baseline_c(item)
            basis = f"base heuristique T{item.tier} {price:.1f}c"
            confidence = CONFIDENCE_PEU_FIABLE
            low_c, high_c = _safe_price_range(
                price * 0.70, price * 1.30, price, fallback_pct=0.30
            )
        if bounds.inconsistent:
            basis += " — bornes locales incohérentes"
        price = max(1e-6, float(price))
        tier_price = price
        if price_bound == "lower" and L is not None and math.isfinite(float(L)):
            # The age margin must not turn a proven ">= 1c" floor into GRAY "< 1c".
            tier_price = max(price, float(L))
        tier = self._best_effort_tier(tier_price)
        explanation = _build_explanation(
            confidence,
            f"aucune annonce exploitable ({basis})",
            _price_line_text(
                price, price, low_c, high_c, prefix=price_prefix
            ),
            "Comparables : aucun comparable local",
            item,
            self.thresholds,
        )
        return (
            PriceEstimate(
                item=item,
                price_tier=tier,
                currency="chaos",
                quick_sell=price,
                market_price=price,
                distinct_sellers=bounds.upper_distinct_sellers,
                comparables=bounds.dominating_listings[:8],
                bucket_key=site_key,
                trade_url=trade_url,
                reason=f"{confidence} — aucune annonce exploitable ({basis})",
                from_cache=True,
                is_forced_gold_peak=big_peak,
                unverified=(confidence != CONFIDENCE_FIABLE),
                lower_bound_c=L,
                upper_bound_c=U,
                price_bound=price_bound,
                confidence_level=confidence,
                price_range_low_c=low_c,
                price_range_high_c=high_c,
                explanation=explanation,
            ),
            True,
        )

    @staticmethod
    def _fn_supports_kwarg(fn: Any, name: str) -> bool:
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            return False
        return name in params or any(
            p.kind == p.VAR_KEYWORD for p in params.values()
        )

    def _search_bucket(
        self,
        bucket: BucketKey,
        pinned_route: str | None = None,
        allowed_route_ids: tuple[str, ...] | None = None,
        live_check: bool = False,
        max_wait_seconds: float | None = None,
    ) -> tuple[list[ComparableListing], str, int]:
        # Only pass kwargs when needed/supported so lightweight fake clients in tests work.
        fn = self.trade_client.search_price_comparables
        kwargs: dict[str, Any] = {}
        if pinned_route is not None:
            kwargs["pinned_route"] = pinned_route
        if allowed_route_ids is not None and self._fn_supports_kwarg(fn, "allowed_route_ids"):
            kwargs["allowed_route_ids"] = allowed_route_ids
        if live_check and self._fn_supports_kwarg(fn, "live_check"):
            kwargs["live_check"] = True
        if max_wait_seconds is not None and self._fn_supports_kwarg(fn, "max_wait_seconds"):
            kwargs["max_wait_seconds"] = float(max_wait_seconds)
        if not kwargs:
            return fn(bucket)
        return fn(bucket, **kwargs)

    def execute_live_query(
        self,
        bucket: BucketKey,
        allow_divine_fallback: bool = True,
        pinned_route: str | None = None,
        allowed_route_ids: tuple[str, ...] | None = None,
        max_wait_seconds: float | None = None,
        cached_rates_only: bool = False,
    ) -> int:
        """Run a live trade2 query (collapse=true), store quote + 10 listings in SQLite.

        Returns number of search calls consumed (1 or 2 if divine fallback triggered).
        """
        searches_used, _listings, _url, _total = self._execute_live_query_capture(
            bucket,
            allow_divine_fallback=allow_divine_fallback,
            pinned_route=pinned_route,
            allowed_route_ids=allowed_route_ids,
            max_wait_seconds=max_wait_seconds,
            cached_rates_only=cached_rates_only,
        )
        return searches_used

    def _execute_live_query_capture(
        self,
        bucket: BucketKey,
        allow_divine_fallback: bool = True,
        pinned_route: str | None = None,
        allowed_route_ids: tuple[str, ...] | None = None,
        live_check: bool = False,
        max_wait_seconds: float | None = None,
        cached_rates_only: bool = False,
    ) -> tuple[int, list[ComparableListing], str, int | None]:
        searches_used = 1
        listings, web_url, total = self._search_bucket(
            bucket,
            pinned_route=pinned_route,
            allowed_route_ids=allowed_route_ids,
            live_check=live_check,
            max_wait_seconds=max_wait_seconds,
        )
        captured: list[ComparableListing] = list(listings)
        own_acct = str(self.config.get("account_name") or "")
        site_any = bucket.currency == "any" or bucket.status == "site"

        # Forced live and route-restricted operations (warm cache, ISP-only)
        # must never trigger network currency-rate refresh outside allowed
        # routes: snapshot the best known memory/disk/config rates instead.
        effective_cached_rates_only = bool(
            cached_rates_only or live_check or allowed_route_ids is not None
        )
        if effective_cached_rates_only:
            div_rate, exa_rate = self.current_rates(bucket.league or None)
        else:
            self.ensure_currency_rates()
            div_rate, exa_rate = self.current_rates(bucket.league or None)

        # Ingest ALL fetched listings into SQLite (even if currency is divine or chaos)
        self.store.upsert_listings(
            league=bucket.league,
            corrupted=bucket.corrupted,
            listings=listings,
            divine_to_chaos=div_rate,
            exclude_account=own_acct,
            exalted_to_chaos=exa_rate,
        )

        # Compute F3 and median. Site/all-currency buckets mix currencies, so
        # normalize the convertible (chaos/divine/exalted) listings to chaos
        # first; unknown currencies are ignored here (still returned raw in
        # listings/live_results and skipped at SQLite ingest).
        bucket_currency = str(bucket.currency or "chaos").strip().lower()
        if site_any:
            normalized: list[ComparableListing] = []
            for x in listings:
                price_c = self._listing_price_chaos(x, div_rate, exa_rate)
                if price_c is None:
                    continue
                normalized.append(
                    ComparableListing(
                        listing_id=x.listing_id,
                        account_name=x.account_name,
                        price_amount=float(price_c),
                        price_currency="chaos",
                        indexed=x.indexed,
                        tier=x.tier,
                        revives=x.revives,
                        stats=x.stats,
                        has_major_brick=x.has_major_brick,
                        brick_mods=list(x.brick_mods),
                        price_chaos=float(price_c),
                    )
                )
            f3_c, med_c, deduped = compute_robust_prices(normalized)
            f3 = f3_c
            raw_f3 = f3_c
            raw_med = med_c
        else:
            # Compute F3 and median strictly in the requested currency
            in_cur = [
                x
                for x in listings
                if str(x.price_currency or "").strip().lower() == bucket_currency
            ]
            f3, med, deduped = compute_robust_prices(in_cur)
            f3_c = (
                convert_to_chaos(
                    f3, bucket_currency, div_rate, exa_rate
                )
                if f3 is not None
                else None
            )
            med_c = (
                convert_to_chaos(
                    med, bucket_currency, div_rate, exa_rate
                )
                if med is not None
                else None
            )
            if f3_c is not None and (not math.isfinite(float(f3_c)) or float(f3_c) <= 0):
                f3_c = None
            if med_c is not None and (not math.isfinite(float(med_c)) or float(med_c) <= 0):
                med_c = None
            raw_f3 = f3
            raw_med = med

        self.store.upsert_floor_quote(
            bucket=bucket,
            f3_price_c=f3_c,
            median_price_c=med_c,
            raw_currency="any" if site_any else bucket.currency,
            raw_f3_price=raw_f3,
            raw_median_price=raw_med,
            n_sellers=len(deduped),
            total=total,
            trade_url=web_url,
        )

        # Divine currency coverage: run the Divine query too when Chaos is empty,
        # thin (< min_sellers), lacks distinct sellers, or is already near 1 Divine.
        # For band queries this ensures divine-priced listings populate the kNN
        # (converted to chaos at ingest); the separate Divine quote itself is
        # NEVER used as an exact price. Site/all-currency queries already include
        # every currency and must never run a second search.
        if allow_divine_fallback and bucket.currency == "chaos" and not site_any:
            if bucket.status == "band":
                need_divine = (
                    total == 0
                    or total < self.min_sellers
                    or len(deduped) < self.min_sellers
                    or (f3 is not None and f3 >= div_rate * 0.85)
                )
            else:
                need_divine = (
                    total == 0
                    or (total < 5 and len(deduped) < self.min_sellers)
                    or (f3 is not None and f3 >= div_rate * 0.85)
                )
            if need_divine:
                div_bucket = BucketKey(
                    tier=bucket.tier,
                    corrupted=bucket.corrupted,
                    revives_zero=bucket.revives_zero,
                    top_stats=bucket.top_stats,
                    exclude_bricks=bucket.exclude_bricks,
                    currency="divine",
                    league=bucket.league,
                    status=bucket.status,
                    max_stats=bucket.max_stats,
                    rarity=bucket.rarity,
                    min_mod_count=bucket.min_mod_count,
                )
                used2, listings2, url2, _total2 = self._execute_live_query_capture(
                    div_bucket,
                    allow_divine_fallback=False,
                    pinned_route=pinned_route,
                    allowed_route_ids=allowed_route_ids,
                    live_check=live_check,
                    max_wait_seconds=max_wait_seconds,
                    cached_rates_only=cached_rates_only,
                )
                searches_used += used2
                captured.extend(listings2)
                if not web_url and url2:
                    web_url = url2

        return searches_used, captured, web_url, total

    def verify_single_item_live(self, item: WaystoneItem) -> PriceEstimate:
        """Manual 1-click live verification for a single item (or Ctrl+C when uncertain)."""
        if item.tier <= 14:
            est, _ = self.evaluate_local(item)
            return est
        self.ensure_currency_rates()
        lg = self._current_league()
        local_before: PriceEstimate | None = None
        try:
            local_before, _ = self.evaluate_local(item, league=lg)
        except Exception:
            local_before = None
        # Manual verification uses the exact site-default paste query (all
        # currencies already included, so no divine fallback search is needed).
        bucket = build_site_bucket_key(
            item, self.thresholds, league=lg, config=self.config
        )
        _searches, listings, web_url, total_matches = self._execute_live_query_capture(
            bucket, allow_divine_fallback=False
        )
        route_id = getattr(self.trade_client, "last_route_id", None)
        trade_url = web_url or self._default_trade_url(bucket, lg)
        total_ok = (
            total_matches
            if isinstance(total_matches, int) and not isinstance(total_matches, bool)
            else None
        )
        # Price ONLY from the captured fresh live listings (never mix old DB
        # exact-stat entries that could be a thin illiquid overpriced cluster).
        est = self._estimate_from_live_listings(
            item,
            listings,
            bucket,
            trade_url=trade_url,
            route_id=route_id,
            total_matches=total_ok,
        )
        est.from_cache = False
        try:
            setattr(est, "live_route_id", route_id)
        except Exception:
            pass
        if (
            local_before is not None
            and local_before.price_bound not in ("lower", "upper")
            and self._should_log_calibration(est)
        ):
            try:
                self._log_calibration_safe(
                    lg,
                    item.tier,
                    local_before.confidence_label,
                    local_before.market_price,
                    est.market_price,
                    str(route_id or ""),
                )
            except Exception:
                pass
        return est

    def _force_live_route_plan(self) -> tuple[str | None, tuple[str, ...] | None]:
        """Pick the preferred ISP proxy routes for a forced live check.

        Returns ``(pinned_route, allowed_routes)``:
        - ``allowed_routes is None`` for lightweight fake clients without a pool;
        - ``allowed_routes == ()`` when the real client has no ISP proxy route
          (the emergency `direct` retry is planned separately);
        - otherwise all ISP routes (non-direct proxies), preferred priority tier
          first, then failover order. `direct` is always excluded from the
          first (strict ISP) attempt.
        """
        if not hasattr(self.trade_client, "_egress_pool"):
            return None, None
        pool = getattr(self.trade_client, "_egress_pool", None)
        if pool is None:
            return None, ()
        routes = list(getattr(pool, "routes", []) or [])
        isp_ids = [
            str(getattr(route, "route_id", ""))
            for route in routes
            if getattr(route, "proxy", None)
        ]
        isp_ids = [rid for rid in isp_ids if rid]
        if not isp_ids:
            return None, ()
        isp_set = set(isp_ids)
        ordered: list[str] = []
        try:
            preferred = list(pool.preferred_routes("search"))
        except Exception:
            preferred = []
        try:
            attempt = list(pool.attempt_order("search"))
        except Exception:
            attempt = []
        for rid in [*preferred, *attempt, *isp_ids]:
            if rid in isp_set and rid not in ordered:
                ordered.append(rid)
        if not ordered:
            return None, ()
        return ordered[0], tuple(ordered)

    def _direct_egress_route_id(self) -> str | None:
        """The non-proxy emergency `direct` route id, if one is configured."""
        pool = getattr(self.trade_client, "_egress_pool", None)
        if pool is None:
            return None
        direct_ids = [
            str(getattr(route, "route_id", ""))
            for route in (getattr(pool, "routes", []) or [])
            if not getattr(route, "proxy", None)
        ]
        direct_ids = [rid for rid in direct_ids if rid]
        if not direct_ids:
            return None
        if "direct" in direct_ids:
            return "direct"
        return direct_ids[0]

    def _force_live_allow_direct_fallback(self) -> bool:
        raw = self.config.get("live_check_allow_direct_fallback", True)
        if isinstance(raw, str):
            return raw.strip().lower() not in ("", "0", "false", "no", "off")
        if isinstance(raw, (bool, int, float)):
            return bool(raw)
        return True

    def _restrict_live_routes(self, allowed_routes: tuple[str, ...] | None) -> Any:
        if allowed_routes is None:
            return nullcontext()
        restrictor = getattr(self.trade_client, "restrict_egress_routes", None)
        if callable(restrictor):
            return restrictor(allowed_routes)
        return nullcontext()

    def _estimate_from_live_listings(
        self,
        item: WaystoneItem,
        listings: list[ComparableListing],
        bucket: BucketKey,
        trade_url: str = "",
        route_id: str | None = None,
        direct_fallback: bool = False,
        total_matches: int | None = None,
    ) -> PriceEstimate:
        """Live estimate. What is on sale right now wins over the local model,
        which only steps in when fewer than 3 sellers are listed.
        """
        est = self._estimate_from_site_listings(
            item,
            listings,
            bucket,
            trade_url,
            route_id=route_id,
            direct_fallback=direct_fallback,
            total_matches=total_matches,
        )
        sellers = {_seller_key(x) for x in listings if x.tier == item.tier}
        if item.tier <= 14 or len(sellers) >= 3:
            return est
        model = self._model_result(item, bucket.league or self._current_league())
        if model is None or model.level != comparables_model.SURE:
            return est
        site_price = est.market_price
        note = (
            f"Recherche site (stats au moins égales) : {_fmt_c(site_price)}c"
            if site_price is not None
            else "Recherche site sans prix exploitable"
        )
        explanation = _build_explanation(
            CONFIDENCE_FIABLE,
            f"{len(model.neighbours)} vendeurs aux stats les plus proches",
            _price_line_text(model.price, model.quick_sell, model.low, model.high),
            note,
            item,
            self.thresholds,
        )
        return replace(
            est,
            price_tier=self._best_effort_tier(model.price),
            quick_sell=model.quick_sell,
            market_price=model.price,
            price_bound="",
            unverified=False,
            confidence_level=CONFIDENCE_FIABLE,
            price_range_low_c=model.low,
            price_range_high_c=model.high,
            explanation=explanation,
            reason=f"{CONFIDENCE_FIABLE} — {note}",
        )

    def _estimate_from_site_listings(
        self,
        item: WaystoneItem,
        listings: list[ComparableListing],
        bucket: BucketKey,
        trade_url: str = "",
        route_id: str | None = None,
        direct_fallback: bool = False,
        total_matches: int | None = None,
    ) -> PriceEstimate:
        """Build a numeric estimate from listings fetched by this live band query.

        Never emits UNKNOWN/None: reliable when live listings provide >=3 close
        comparable sellers, otherwise a best-effort weighted estimate flagged
        unverified ("Peu fiable"). When live listings are empty, falls back to
        the local best-effort evaluation, also flagged "Peu fiable".

        Every returned estimate carries ``live_results`` = the first up to 7 raw
        listings in exact API/fetch order (before dedup/sorting/filtering), plus
        ``total_matches`` from the primary live query when available.
        """
        raw_live = list(listings[:7])
        div, exa = self.current_rates(bucket.league or None)
        site_like = bucket.status == "site" or bucket.currency == "any"
        site_min_stats = (
            tuple(bucket.top_stats) if bucket.status == "site" else ()
        )
        scored_candidates: list[tuple[float, float, ComparableListing]] = []
        for listing in listings:
            if listing.tier != item.tier:
                continue
            # Client-side guard: a site bucket only trusts listings that meet
            # the bucket's key-stat minimums (protects against parser/API drift).
            if site_min_stats and not _stats_satisfy_min_stats(
                getattr(listing, "stats", None), site_min_stats
            ):
                continue
            if (
                not site_like
                and listing.revives is not None
                and ((listing.revives == 0) != item.revives_zero)
            ):
                continue
            price_c = self._listing_price_chaos(listing, div, exa)
            if price_c is None:
                continue
            dist = comparable_distance(
                item.stats,
                listing.stats,
                worse_penalty=self.comparable_worse_penalty,
                better_factor=self.comparable_better_factor,
            )
            try:
                dist_val = float(dist)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(dist_val):
                continue
            scored_candidates.append((dist_val, price_c, listing))

        # Sort BEFORE seller dedup: keep the nearest listing per seller (at
        # equal distance keep the cheapest). Keep all sellers until after the
        # anti-thin-cluster guard (no early comparable_k truncation).
        scored_candidates.sort(key=lambda entry: (entry[0], entry[1]))
        entries: list[tuple[float, float, ComparableListing]] = []
        seen_sellers: set[str] = set()
        for dist, price_c, listing in scored_candidates:
            seller_key = _seller_key(listing)
            if seller_key in seen_sellers:
                continue
            seen_sellers.add(seller_key)
            entries.append((price_c, dist, listing))

        if route_id:
            if direct_fallback or route_id == "direct":
                route_suffix = " · via direct (secours ISP)"
            else:
                route_suffix = f" · via {route_id}"
        else:
            route_suffix = ""
        route_expl = _route_explanation_suffix(route_id, direct_fallback)
        fresh_comps = [listing for _p, _d, listing in entries[:8]]
        if not entries:
            local_est, _needs = self.evaluate_local(
                item, league=bucket.league or None
            )
            local_price = local_est.market_price
            if local_price is None or not math.isfinite(float(local_price)) or float(local_price) < 0:
                local_price = self._heuristic_baseline_c(item)
            price = float(local_price)
            local_quick = local_est.quick_sell
            if local_quick is None or not math.isfinite(float(local_quick)) or float(local_quick) < 0:
                local_quick = price
            quick_sell = float(local_quick)
            if item.tier <= 14:
                price = max(0.0, price)
                quick_sell = max(0.0, quick_sell)
                tier = PriceTier.GRAY
            else:
                if price <= 0:
                    price = self._heuristic_baseline_c(item)
                if quick_sell <= 0:
                    quick_sell = price
                tier = self._best_effort_tier(price)
            confidence = CONFIDENCE_PEU_FIABLE
            low_c, high_c = _safe_price_range(
                price * 0.70, price * 1.30, price, fallback_pct=0.30
            )
            explanation = _build_explanation(
                confidence,
                f"vérification live sans annonce exploitable (fallback local {price:.1f}c)",
                _price_line_text(price, quick_sell, low_c, high_c),
                f"Comparables : aucune annonce live{route_expl}",
                item,
                self.thresholds,
            )
            return PriceEstimate(
                item=item,
                price_tier=tier,
                currency="chaos",
                quick_sell=quick_sell,
                market_price=price,
                distinct_sellers=local_est.distinct_sellers,
                comparables=local_est.comparables,
                bucket_key=bucket,
                trade_url=trade_url,
                reason=(
                    f"Peu fiable — vérif live sans annonce exploitable "
                    f"(fallback local {price:.1f}c){route_suffix}"
                ),
                from_cache=False,
                is_forced_gold_peak=is_obvious_big_peak(item, self.thresholds),
                unverified=True,
                lower_bound_c=local_est.lower_bound_c,
                upper_bound_c=local_est.upper_bound_c,
                total_matches=total_matches,
                price_bound="approx",
                live_results=list(raw_live),
                confidence_level=confidence,
                price_range_low_c=low_c,
                price_range_high_c=high_c,
                explanation=explanation,
            )

        close_entries = [e for e in entries if e[1] <= self.comparable_max_distance]
        nearest = min(dist for _price, dist, _listing in entries)
        within = [e for e in entries if e[1] <= self.comparable_verified_distance]
        verified_candidate = (
            len(close_entries) >= self.min_sellers
            and len(within) >= self.min_sellers
            and nearest <= self.comparable_nearest_distance
        )
        cluster_guard = False
        if verified_candidate and close_entries:
            close_weights = [
                max(0.01, math.exp(-0.5 * float(e[1]) ** 2))
                for e in close_entries
            ]
            close_center, _cc_qs, _cc_disp, _cc_ext = _weighted_price_center(
                close_entries, close_weights, min_cluster=self.min_sellers
            )
            far_cheap = {
                _seller_key(e[2])
                for e in entries
                if e[1] > self.comparable_max_distance
                and e[0] < 0.5 * close_center
            }
            # Any distinct far cheaper seller blocks the verified/Fiable branch.
            cluster_guard = bool(far_cheap)
        verified = verified_candidate and not cluster_guard
        if not verified:
            _raw_median, _raw_qs, _nearest = self._best_effort_weighted(entries)
            weights = [
                max(0.01, math.exp(-0.5 * dist * dist))
                for _p, dist, _l in entries
            ]
            median_c, quick_sell, dispersion, extreme = _weighted_price_center(
                entries, weights, min_cluster=self.min_sellers
            )
            lowballs = 0
            if len(entries) >= 3:
                quick_sell, median_c, lowballs = majority_price(
                    [e[0] for e in entries]
                )
            tier = self._best_effort_tier(median_c)
            reasonable = (
                len(entries) >= self.min_sellers
                and nearest <= self.comparable_verified_distance
            )
            confidence = (
                CONFIDENCE_A_CONFIRMER if reasonable else CONFIDENCE_PEU_FIABLE
            )
            if cluster_guard:
                confidence = (
                    CONFIDENCE_PEU_FIABLE
                    if not reasonable
                    else CONFIDENCE_A_CONFIRMER
                )
            if extreme and confidence == CONFIDENCE_FIABLE:
                confidence = CONFIDENCE_A_CONFIRMER
            low_c, high_c = _range_from_entries(
                entries,
                median_c,
                p_low=0.2,
                p_high=0.8,
                fallback_pct=0.35,
                flat_weights=extreme or cluster_guard,
            )
            detail = (
                f"annonces live insuffisantes/éloignées "
                f"({len(entries)} vendeurs live, {len(within)}/{self.min_sellers} "
                f"proches, écart {nearest:.2f}, dispersion {dispersion * 100:.0f} %)"
            )
            if cluster_guard:
                detail += " — grappe chère minoritaire écartée"
            if lowballs:
                detail += f" — {lowballs} annonce(s) bradée(s) ignorée(s)"
            explanation = _build_explanation(
                confidence,
                detail,
                _price_line_text(median_c, quick_sell, low_c, high_c),
                f"Comparables : {len(entries)} annonces live{route_expl}",
                item,
                self.thresholds,
            )
            return PriceEstimate(
                item=item,
                price_tier=tier,
                currency="chaos",
                quick_sell=quick_sell,
                market_price=median_c,
                distinct_sellers=len(entries),
                comparables=[l for _p, _d, l in entries[:8]],
                bucket_key=bucket,
                trade_url=trade_url,
                reason=(
                    f"{confidence} — annonces live insuffisantes/éloignées "
                    f"({len(entries)} vendeur(s) live, {len(within)}/{self.min_sellers} "
                    f"proches, écart {nearest:.2f}, méd={median_c:.1f}c){route_suffix}"
                ),
                from_cache=False,
                is_forced_gold_peak=is_obvious_big_peak(item, self.thresholds),
                unverified=True,
                lower_bound_c=None,
                upper_bound_c=None,
                total_matches=total_matches,
                price_bound="approx",
                live_results=list(raw_live),
                confidence_level=confidence,
                price_range_low_c=low_c,
                price_range_high_c=high_c,
                explanation=explanation,
            )

        verified_entries = close_entries or entries
        weights = [math.exp(-0.5 * dist * dist) for _p, dist, _l in verified_entries]
        median_c, quick_sell, dispersion, extreme = _weighted_price_center(
            verified_entries, weights, min_cluster=self.min_sellers
        )
        lowballs = 0
        if len(verified_entries) >= 3:
            quick_sell, median_c, lowballs = majority_price(
                [e[0] for e in verified_entries]
            )
        tier = self._best_effort_tier(median_c)
        n_sellers = len(verified_entries)
        max_dispersion = _config_float(
            self.config, "comparable_max_dispersion", 0.50, minimum=0.0
        )
        confidence = (
            CONFIDENCE_FIABLE
            if (
                n_sellers >= self.min_sellers
                and dispersion <= max_dispersion
                and not extreme
            )
            else CONFIDENCE_A_CONFIRMER
        )
        low_c, high_c = _range_from_entries(
            verified_entries, median_c, p_low=0.2, p_high=0.8, fallback_pct=0.35
        )
        detail = (
            f"{n_sellers} vendeurs proches (écart {nearest:.2f}, "
            f"dispersion {dispersion * 100:.0f} %)"
        )
        if lowballs:
            detail += f" — {lowballs} annonce(s) bradée(s) ignorée(s)"
        explanation = _build_explanation(
            confidence,
            detail,
            _price_line_text(median_c, quick_sell, low_c, high_c),
            f"Comparables : {n_sellers} annonces live{route_expl}",
            item,
            self.thresholds,
        )
        return PriceEstimate(
            item=item,
            price_tier=tier,
            currency="chaos",
            quick_sell=quick_sell,
            market_price=median_c,
            distinct_sellers=n_sellers,
            comparables=[l for _p, _d, l in verified_entries[:8]],
            bucket_key=bucket,
            trade_url=trade_url,
            reason=(
                f"Vérification live : comparables proches ({n_sellers} vendeurs, "
                f"écart {nearest:.2f}, méd={median_c:.1f}c){route_suffix}"
            ),
            from_cache=False,
            is_forced_gold_peak=is_obvious_big_peak(item, self.thresholds),
            unverified=(confidence != CONFIDENCE_FIABLE),
            lower_bound_c=None,
            upper_bound_c=None,
            total_matches=total_matches,
            price_bound="",
            live_results=list(raw_live),
            confidence_level=confidence,
            price_range_low_c=low_c,
            price_range_high_c=high_c,
            explanation=explanation,
        )

    def _live_check_max_wait_seconds(self) -> float:
        try:
            return max(0.0, float(self.config.get("live_check_max_wait_seconds", 2.0)))
        except (TypeError, ValueError):
            return 2.0

    def _attempt_forced_live_query(
        self,
        bucket: BucketKey,
        pinned: str | None,
        allowed: tuple[str, ...] | None,
        max_wait: float,
    ) -> tuple[list[ComparableListing], str, str | None, int | None]:
        with self._restrict_live_routes(allowed):
            _searches_used, listings, web_url, total_matches = self._execute_live_query_capture(
                bucket,
                allow_divine_fallback=False,
                pinned_route=pinned,
                allowed_route_ids=allowed,
                live_check=True,
                max_wait_seconds=max_wait,
                cached_rates_only=True,
            )
        route_id = getattr(self.trade_client, "last_route_id", None) or pinned
        if allowed:
            allowed_set = set(allowed)
            if route_id not in allowed_set:
                route_id = pinned if pinned in allowed_set else allowed[0]
        return listings, web_url, route_id, total_matches

    def price_waystone_live(self, item: WaystoneItem) -> PriceEstimate:
        """Forced live Ctrl+C price check through an ISP proxy route.

        ALWAYS runs a fresh live band query (min+max exact band, chaos with
        divine fallback) even for Tier <= 14 or locally certain/cached items.
        The first attempt is strictly restricted to the configured ISP proxy
        routes (failover among them, `direct` excluded). Only if every ISP
        route is blocked/unavailable/too slow does it retry the SAME band query
        ONCE on the `direct` emergency route (unless
        ``live_check_allow_direct_fallback`` is false), never returning a local
        estimate when all routes fail. Uses a fast 1-request fetch budget
        (live_check_fetch_ids, default 10), cached rates/metadata only, and
        fails/skips within ``live_check_max_wait_seconds`` (default 2s). The
        returned estimate is always numeric and never UNKNOWN.
        """
        pinned, allowed = self._force_live_route_plan()
        max_wait = self._live_check_max_wait_seconds()
        # Hot path: never trigger an extra metadata/league network call.
        lg = self._current_league(allow_metadata_network=False)
        bucket = build_site_bucket_key(
            item, self.thresholds, league=lg, config=self.config
        )
        # Local baseline for calibration logging (no network, best-effort).
        local_before: PriceEstimate | None = None
        try:
            local_before, _ = self.evaluate_local(item, league=lg)
        except Exception:
            local_before = None
        direct_fallback_used = False
        try:
            listings, web_url, route_id, total_matches = self._attempt_forced_live_query(
                bucket, pinned, allowed, max_wait
            )
        except Trade2ApiError as isp_error:
            direct_id = self._direct_egress_route_id()
            allow_fallback = (
                allowed is not None
                and bool(direct_id)
                and self._force_live_allow_direct_fallback()
            )
            if not allow_fallback:
                raise
            assert direct_id is not None
            try:
                listings, web_url, route_id, total_matches = self._attempt_forced_live_query(
                    bucket, direct_id, (direct_id,), max_wait
                )
            except Trade2ApiError as direct_error:
                isp_routes_txt = ", ".join(allowed) if allowed else "aucune"
                raise Trade2ApiError(
                    "Vérification live impossible : toutes les routes ISP "
                    f"({isp_routes_txt}) sont indisponibles ou en cooldown, et la "
                    "route direct (secours ISP) a aussi échoué "
                    f"[ISP: {isp_error} | direct: {direct_error}]."
                ) from direct_error
            direct_fallback_used = True

        trade_url = web_url or self._default_trade_url(bucket, lg)
        est = self._estimate_from_live_listings(
            item,
            listings,
            bucket,
            trade_url=trade_url,
            route_id=route_id,
            direct_fallback=direct_fallback_used,
            total_matches=total_matches if isinstance(total_matches, int) and not isinstance(total_matches, bool) else None,
        )
        try:
            setattr(est, "live_route_id", route_id)
        except Exception:
            pass
        if (
            local_before is not None
            and local_before.price_bound not in ("lower", "upper")
            and self._should_log_calibration(est)
        ):
            try:
                self._log_calibration_safe(
                    lg,
                    item.tier,
                    local_before.confidence_label,
                    local_before.market_price,
                    est.market_price,
                    str(route_id or ""),
                )
            except Exception:
                pass
        return est

    def price_waystone(
        self,
        item: WaystoneItem,
        allow_live: bool = True,
        force_live: bool = False,
    ) -> PriceEstimate:
        """Price a single Waystone (used by Ctrl+C watcher).

        With ``force_live=True`` (Ctrl+C), ALWAYS performs a real live trade2
        price check through ISP routes first (no local shortcut, no cached
        guess); `direct` is used only as an explicit last-resort retry when
        every ISP route is unavailable. Default behavior is unchanged: 0 API
        calls when the local estimate is certain.
        """
        if force_live:
            return self.price_waystone_live(item)
        lg = self._current_league()
        est, needs_live = self.evaluate_local(item, league=lg)
        if not needs_live or not allow_live:
            return est
        return self.verify_single_item_live(item)

    def _is_bucket_cached(self, bucket: BucketKey) -> bool:
        quote = self.store.get_exact_quote(bucket, max_age_sec=self.quote_ttl_sec)
        if quote is None:
            return False
        # A quote with matches but no usable sellers/F3/median is an empty/failed
        # capture and must not block a new scan for a full quote TTL.
        if quote.total > 0 and (
            quote.n_sellers <= 0
            or quote.f3_price_c is None
            or quote.median_price_c is None
        ):
            return False
        return True

    def _targeted_band_candidates(
        self,
        uncertain_items: list[WaystoneItem],
        league: str,
        tried_keys: set[str],
        estimates_by_item: dict[int, PriceEstimate] | None,
    ) -> list[BucketKey]:
        """Targeted comparable-box buckets for valuable unresolved/low-confidence items.

        Identical boxes share one query (cluster dedup). Buckets are ranked by
        the maximum composite stat score of their items so high-value maps are
        never starved by cheap bulk or base anchors.
        """
        groups: dict[BucketKey, list[float]] = {}  # bucket -> [count, max_score]
        for it in uncertain_items:
            band_bk = build_site_bucket_key(
                it, self.thresholds, league=league, config=self.config
            )
            if band_bk.to_str() in tried_keys:
                continue
            if self._is_bucket_cached(band_bk):
                continue
            est = None
            if estimates_by_item is not None:
                est = estimates_by_item.get(id(it))
            if est is None:
                est, _ = self.evaluate_local(it, league=league)
            if not self._item_worth_search(it, est):
                continue
            score = stat_value_score(it, self.thresholds)
            slot = groups.setdefault(band_bk, [0.0, 0.0])
            slot[0] += 1.0
            if score > slot[1]:
                slot[1] = score

        ordered = sorted(
            groups.items(),
            key=lambda kv: (
                kv[1][1],
                kv[1][0],
                kv[0].tier,
                -len(kv[0].top_stats),
                kv[0].to_str(),
            ),
            reverse=True,
        )
        return [bk for bk, _score in ordered]

    def _broad_rounded_candidates(
        self,
        uncertain_items: list[WaystoneItem],
        league: str,
        tried_keys: set[str],
    ) -> list[BucketKey]:
        """Rounded-down lower-bound coverage buckets (never treated as exact prices)."""
        counts: Counter[BucketKey] = Counter()
        for it in uncertain_items:
            rounded_bk = build_bucket_key(
                it, self.thresholds, currency="chaos", league=league
            )
            if rounded_bk.to_str() in tried_keys:
                continue
            if self._is_bucket_cached(rounded_bk):
                continue
            exact_bk = build_exact_bucket_key(
                it, self.thresholds, currency="chaos", league=league
            )
            if self._is_bucket_cached(exact_bk):
                continue
            counts[rounded_bk] += 1
        return [
            bk
            for bk, _cnt in sorted(
                counts.items(),
                key=lambda kv: (
                    kv[1],
                    kv[0].tier,
                    len(kv[0].top_stats),
                    kv[0].to_str(),
                ),
                reverse=True,
            )
        ]

    def _site_candidates(
        self,
        uncertain_items: list[WaystoneItem],
        league: str,
        tried_keys: set[str],
        estimates_by_item: dict[int, PriceEstimate] | None = None,
    ) -> list[BucketKey]:
        """Site-only scan candidates: exact official Waystone paste buckets.

        Every uncertain T15+ item is eligible (no value gate, so cheap items
        still get coverage). Identical site buckets share one query. Buckets
        are ranked by a value priority that favours T16 items and obvious peaks
        (``stat_value_score + bonus_t16 + bonus_peak`` plus current price only
        as a tie-breaker). The final order keeps a balanced representation
        (~2 T16 per T15 candidate) while both lists have candidates, so the
        limited scan budget covers high-value T16 buckets AND the best T15s
        instead of being consumed by low-value T15 buckets.
        """
        # bucket -> [count, max_priority, max_price_signal]
        groups: dict[BucketKey, list[float]] = {}
        for it in uncertain_items:
            if it.tier < 15:
                continue
            site_bk = build_site_bucket_key(
                it, self.thresholds, league=league, config=self.config
            )
            if site_bk.to_str() in tried_keys:
                continue
            if self._is_bucket_cached(site_bk):
                continue
            priority = stat_value_score(it, self.thresholds)
            if it.tier >= 16:
                priority += 2.0
            if is_obvious_big_peak(it, self.thresholds):
                priority += 0.2
            if int(it.stats.monster_effectiveness) >= 50:
                priority += 0.4
            priority = round(float(priority), 4)
            price_signal = 0.0
            if estimates_by_item is not None:
                est = estimates_by_item.get(id(it))
                if (
                    est is not None
                    and est.market_price is not None
                    and est.market_price > 0
                ):
                    price_signal = min(8.0, math.log1p(float(est.market_price)))
            slot = groups.setdefault(site_bk, [0.0, 0.0, 0.0])
            slot[0] += 1.0
            if priority > slot[1]:
                slot[1] = priority
            if price_signal > slot[2]:
                slot[2] = price_signal

        ordered = sorted(
            groups.items(),
            key=lambda kv: (
                kv[1][1],
                kv[1][2],
                kv[1][0],
                kv[0].tier,
                -len(kv[0].top_stats),
                kv[0].to_str(),
            ),
            reverse=True,
        )
        t16 = [bk for bk, _metrics in ordered if bk.tier >= 16]
        t15 = [bk for bk, _metrics in ordered if bk.tier < 16]
        merged: list[BucketKey] = []
        i = 0
        j = 0
        while i < len(t16) or j < len(t15):
            for _ in range(2):
                if i < len(t16):
                    merged.append(t16[i])
                    i += 1
            if j < len(t15):
                merged.append(t15[j])
                j += 1
        return merged

    def _pick_next_query(
        self,
        uncertain_items: list[WaystoneItem],
        league: str,
        tried_keys: set[str],
        live_specific_used: int,
        max_live_specific: int,
        estimates_by_item: dict[int, PriceEstimate] | None = None,
    ) -> tuple[BucketKey | None, bool]:
        """Choose the next site-only query for the remaining uncertain items.

        Returns (bucket_key, is_specific_live). Scans use ONLY official
        site-default buckets (status='site', all currencies): no legacy
        anchors, broad rounded buckets or band/comparable queries.
        """
        del live_specific_used, max_live_specific  # budget is max_auto_searches_per_scan
        site_candidates = self._site_candidates(
            uncertain_items, league, tried_keys, estimates_by_item
        )
        if site_candidates:
            return site_candidates[0], True
        return None, True

    def _parallel_route_count(self) -> int:
        if not bool(self.config.get("multi_ip_parallel", True)):
            return 1
        pool = getattr(self.trade_client, "_egress_pool", None)
        if pool is None:
            return 1
        try:
            return max(1, len(pool.preferred_routes("search")))
        except TypeError:
            return 1

    def _wave_route_ids(self, count: int) -> list[str | None]:
        pool = getattr(self.trade_client, "_egress_pool", None)
        if pool is None or count <= 1:
            return [None] * count
        ordered = pool.preferred_routes("search")
        if not ordered:
            return [None] * count
        return [ordered[i % len(ordered)] for i in range(count)]

    def _build_specific_wave(
        self,
        first_bucket: BucketKey,
        uncertain_items: list[WaystoneItem],
        league: str,
        tried_keys: set[str],
        live_specific_used: int,
        max_live_specific: int,
        max_queries: int,
        parallelism: int,
        estimates_by_item: dict[int, PriceEstimate] | None = None,
        include_t15_slot: bool = False,
    ) -> list[BucketKey]:
        """Pick up to `parallelism` distinct specific buckets to query in the same wave."""
        del live_specific_used, max_live_specific  # budget is max_auto_searches_per_scan
        wave = [first_bucket]
        cap = min(parallelism, max_queries)
        if cap <= 1:
            return wave
        blocked = set(tried_keys)
        blocked.add(first_bucket.to_str())
        if first_bucket.status == "site":
            candidates = self._site_candidates(
                uncertain_items, league, blocked, estimates_by_item
            )
            slots = cap - 1
            if (
                include_t15_slot
                and first_bucket.tier >= 16
                and slots >= 1
            ):
                # After the first wave, reserve one slot for the best T15
                # candidate whenever the remaining T16 volume would otherwise
                # fill the whole wave and starve T15 coverage.
                t15_idx = next(
                    (
                        idx
                        for idx, bk in enumerate(candidates)
                        if bk.tier < 16
                    ),
                    None,
                )
                if t15_idx is not None and t15_idx >= slots:
                    fill = candidates[: slots - 1] if slots > 1 else []
                    for bk in fill:
                        if len(wave) >= cap:
                            break
                        if bk.to_str() in blocked:
                            continue
                        wave.append(bk)
                    if len(wave) < cap:
                        wave.append(candidates[t15_idx])
                    return wave
        elif first_bucket.status in ("band", "comparable"):
            candidates = self._targeted_band_candidates(
                uncertain_items, league, blocked, estimates_by_item
            )
        else:
            candidates = self._broad_rounded_candidates(
                uncertain_items, league, blocked
            )
        for bk in candidates:
            if len(wave) >= cap:
                break
            if bk.to_str() in blocked:
                continue
            wave.append(bk)
        return wave

    def _run_query_wave(
        self,
        buckets: list[BucketKey],
        allow_divs: list[bool],
        route_ids: list[str | None],
    ) -> tuple[int, Exception | None]:
        consumed = 0
        first_error: Exception | None = None
        with ThreadPoolExecutor(
            max_workers=len(buckets), thread_name_prefix="PriceWave"
        ) as executor:
            futures = [
                executor.submit(
                    self.execute_live_query,
                    bucket,
                    allow_divine_fallback=allow_div,
                    pinned_route=route_id,
                )
                for bucket, allow_div, route_id in zip(buckets, allow_divs, route_ids)
            ]
            for future in futures:
                try:
                    consumed += int(future.result())
                except Exception as exc:  # noqa: BLE001
                    if first_error is None:
                        first_error = exc
        return consumed, first_error

    def _capture_scan_bucket(
        self,
        bucket: BucketKey,
        route_id: str | None,
        restrict_to_route: bool = False,
    ) -> tuple[int, list[ComparableListing], str, int | None, str | None]:
        """Run one scan site query and capture its raw fresh listings/route."""
        allowed = (route_id,) if restrict_to_route and route_id else None
        used, listings, url, total = self._execute_live_query_capture(
            bucket,
            allow_divine_fallback=False,
            pinned_route=route_id,
            allowed_route_ids=allowed,
        )
        # Always report the route actually used (failover included), never lie.
        actual_route = getattr(self.trade_client, "last_route_id", None) or route_id
        return used, list(listings), url, total, actual_route

    def _run_query_wave_capture(
        self,
        buckets: list[BucketKey],
        route_ids: list[str | None],
    ) -> tuple[
        int,
        dict[str, tuple[list[ComparableListing], int | None, str, str | None]],
        Exception | None,
    ]:
        """Run a parallel wave of site queries, capturing each bucket's results."""
        consumed = 0
        first_error: Exception | None = None
        results: dict[
            str, tuple[list[ComparableListing], int | None, str, str | None]
        ] = {}
        with ThreadPoolExecutor(
            max_workers=len(buckets), thread_name_prefix="PriceWave"
        ) as executor:
            futures = [
                (
                    bucket,
                    executor.submit(
                        self._capture_scan_bucket,
                        bucket,
                        route_id,
                        True,
                    ),
                )
                for bucket, route_id in zip(buckets, route_ids)
            ]
            for bucket, future in futures:
                try:
                    used, listings, url, total, actual_route = future.result()
                    consumed += int(used)
                    results[bucket.to_str()] = (
                        listings,
                        total,
                        url,
                        actual_route,
                    )
                except Exception as exc:  # noqa: BLE001
                    if first_error is None:
                        first_error = exc
        return consumed, results, first_error

    def price_batch(
        self,
        items: list[WaystoneItem],
        on_progress: Callable[[str], None] | None = None,
        on_update: Callable[[list[PriceEstimate]], None] | None = None,
        stop_on_api_error: bool = True,
        max_searches: int | None = None,
    ) -> list[PriceEstimate]:
        """Cascade pricing over a stash tab: instant local pass + site-only live refinement.

        Every live query is the same official site-default Waystone bucket used
        by Ctrl+C (status='site', all currencies, exact tier/rarity/corruption
        and all 5 header stats as exact minimums, no max bounds/collapse/mods).
        Directly queried items are estimated from their captured fresh listings
        with exactly the Ctrl+C estimation logic (live_results first 7 in API
        order + total_matches); other items use the local kNN model enriched by
        every freshly ingested site listing.

        With multiple egress IPs (`multi_ip_parallel=True`, default), independent
        site buckets are dispatched in parallel, one per route, so the scan
        speed scales with the number of IPs without spending extra searches.
        """
        self.ensure_currency_rates()
        lg = self._current_league()
        # Keep older listings for the model; bounds still apply their own TTL.
        self.store.prune_expired(
            self.quote_ttl_sec,
            max(self.listing_ttl_sec, self.model_max_age_sec),
        )

        if max_searches is None:
            search_cap = int(self.config.get("max_auto_searches_per_scan", 12))
        else:
            search_cap = int(max_searches)
        search_cap = max(0, search_cap)

        # Live results captured during this scan, keyed by site bucket.to_str():
        # (listings, total, url, route_id).
        live_results: dict[
            str, tuple[list[ComparableListing], int | None, str, str | None]
        ] = {}
        # Live-checked estimates stay stable across later reevaluations in this call.
        live_item_estimates: dict[int, PriceEstimate] = {}

        def evaluate_all() -> tuple[list[PriceEstimate], list[WaystoneItem]]:
            ests: list[PriceEstimate] = []
            uncertain: list[WaystoneItem] = []
            for it in items:
                cached_live = live_item_estimates.get(id(it))
                if cached_live is not None:
                    ests.append(cached_live)
                    continue
                bucket: BucketKey | None = None
                key: str | None = None
                if it.tier >= 15:
                    bucket = build_site_bucket_key(
                        it, self.thresholds, league=lg, config=self.config
                    )
                    key = bucket.to_str()
                captured = live_results.get(key) if key is not None else None
                if captured is not None and bucket is not None:
                    listings, total, url, route_id = captured
                    trade_url = url or self._default_trade_url(bucket, lg)
                    total_ok = (
                        total
                        if isinstance(total, int) and not isinstance(total, bool)
                        else None
                    )
                    est = self._estimate_from_live_listings(
                        it,
                        listings,
                        bucket,
                        trade_url=trade_url,
                        route_id=route_id,
                        total_matches=total_ok,
                    )
                    try:
                        setattr(est, "live_route_id", route_id)
                    except Exception:
                        pass
                    live_item_estimates[id(it)] = est
                    ests.append(est)
                    continue
                est, needs_live = self.evaluate_local(it, league=lg)
                ests.append(est)
                if needs_live:
                    uncertain.append(it)
            ests.sort(
                key=lambda e: (
                    e.price_tier.sort_rank,
                    -(e.market_price or e.upper_bound_c or e.lower_bound_c or 0.0),
                    e.item.y if e.item.y is not None else 999,
                    e.item.x if e.item.x is not None else 999,
                )
            )
            return ests, uncertain

        # Instant 0-ms local pass
        estimates, uncertain = evaluate_all()
        if on_update:
            on_update(estimates)

        searches_used = 0
        tried_keys: set[str] = set()
        wave_index = 0
        blocked = ""

        while uncertain and searches_used < search_cap:
            estimates_by_item = {id(est.item): est for est in estimates}
            next_key, _is_specific = self._pick_next_query(
                uncertain_items=uncertain,
                league=lg,
                tried_keys=tried_keys,
                live_specific_used=0,
                max_live_specific=0,
                estimates_by_item=estimates_by_item,
            )
            if next_key is None:
                break

            remaining_budget = search_cap - searches_used
            parallelism = self._parallel_route_count()
            wave_buckets = self._build_specific_wave(
                next_key,
                uncertain,
                lg,
                tried_keys,
                0,
                0,
                remaining_budget,
                parallelism,
                estimates_by_item=estimates_by_item,
                include_t15_slot=True,
            )
            wave_index += 1
            for bk in wave_buckets:
                tried_keys.add(bk.to_str())

            parallel_txt = f" ×{len(wave_buckets)} IP" if len(wave_buckets) > 1 else ""
            if on_progress:
                on_progress(
                    f"Affinage site ({searches_used + 1}/{search_cap}{parallel_txt}, "
                    f"{len(uncertain)} peu fiables) : {wave_buckets[0].to_str()}..."
                )

            route_ids = self._wave_route_ids(len(wave_buckets))
            deferred_wave_error: Exception | None = None
            try:
                if len(wave_buckets) == 1:
                    used, listings, url, total, route_id = self._capture_scan_bucket(
                        wave_buckets[0], route_ids[0]
                    )
                    searches_used += int(used)
                    live_results[wave_buckets[0].to_str()] = (
                        listings,
                        total,
                        url,
                        route_id,
                    )
                else:
                    consumed, wave_results, wave_error = self._run_query_wave_capture(
                        wave_buckets, route_ids
                    )
                    searches_used += int(consumed)
                    live_results.update(wave_results)
                    if wave_error is not None:
                        if wave_results:
                            # Partial wave success: apply the successful buckets
                            # first, then enforce the error policy below.
                            deferred_wave_error = wave_error
                        else:
                            raise wave_error
            except Exception as exc:
                if _is_global_rate_limit_error(exc):
                    blocked = _blocked_reason(exc)
                    if on_progress:
                        on_progress(
                            f"Mode local conservé (API indisponible : {exc})"
                        )
                    if not stop_on_api_error:
                        raise
                    break
                # Transient/non-429 failure of this bucket must not abort the
                # whole scan: the bucket is already marked tried, continue with
                # the next candidate while budget and routes remain.
                if on_progress:
                    on_progress(
                        f"Requête site ignorée (erreur transitoire : {exc}) — "
                        "poursuite du scan"
                    )
                continue

            # Cascade recalculation over ALL items immediately after the wave!
            estimates, uncertain = evaluate_all()
            if on_update:
                on_update(estimates)

            if deferred_wave_error is not None:
                blocked = _blocked_reason(deferred_wave_error)
                if on_progress:
                    on_progress(
                        "Mode local conservé (API indisponible : "
                        f"{deferred_wave_error})"
                    )
                if not stop_on_api_error:
                    raise deferred_wave_error
                break

        self.last_scan_stats = {
            "total": len(estimates),
            "verified": len(live_item_estimates),
            "uncertain": sum(1 for e in estimates if needs_online_check(e)),
            "searches": searches_used,
            "blocked": blocked,
        }
        return estimates

    def _warm_job_max_wait_seconds(self) -> float:
        """Short wait budget for background warm jobs (never sleeps for minutes)."""
        raw = self.config.get("warm_cache_max_wait_seconds", 8.0)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            value = 8.0
        if not math.isfinite(value) or value < 0.0:
            value = 8.0
        return min(10.0, value)

    def _warm_route_failed_remaining(self, pool: Any, route_id: str) -> float:
        """Read ``pool._failed_until`` defensively (lock + compatibility)."""
        failed = getattr(pool, "_failed_until", None)
        if not isinstance(failed, dict):
            return 0.0
        pool_clock = getattr(pool, "clock", self.clock)
        try:
            now = float(pool_clock()) if callable(pool_clock) else float(self.clock())
        except Exception:
            try:
                now = float(self.clock())
            except Exception:
                return 0.0

        def _read() -> float:
            try:
                until = float(failed.get(route_id, 0.0) or 0.0)
            except (TypeError, ValueError):
                return 0.0
            if not math.isfinite(until):
                return 0.0
            return max(0.0, until - now)

        lock = getattr(pool, "_lock", None)
        if lock is not None:
            try:
                with lock:
                    return _read()
            except Exception:
                pass
        return _read()

    def _warm_isp_route_state(self) -> tuple[list[str], list[str]]:
        """Return (proxy_route_ids, usable_proxy_route_ids) ordered by preference.

        Only routes with a real ``proxy`` are considered: ``direct`` and any
        other non-proxy route are NEVER used for background warming. A route is
        usable only if it is not in a transient failure cooldown and its search
        limiter has neither an active block nor a pending wait (we skip it for
        this pass instead of sleeping).
        """
        pool = getattr(self.trade_client, "_egress_pool", None)
        if pool is None:
            return [], []
        routes = list(getattr(pool, "routes", []) or [])
        proxy_ids: list[str] = []
        for route in routes:
            rid = str(getattr(route, "route_id", "") or "")
            if rid and getattr(route, "proxy", None):
                proxy_ids.append(rid)
        if not proxy_ids:
            return [], []
        proxy_set = set(proxy_ids)
        ordered: list[str] = []

        def _add(sequence: Any) -> None:
            try:
                items = list(sequence or [])
            except Exception:
                items = []
            for raw in items:
                rid = str(raw)
                if rid in proxy_set and rid not in ordered:
                    ordered.append(rid)

        try:
            _add(pool.preferred_routes("search"))
        except Exception:
            pass
        try:
            _add(pool.attempt_order("search"))
        except Exception:
            pass
        _add(proxy_ids)

        limiter_for = getattr(pool, "limiter_for", None)
        usable: list[str] = []
        for rid in ordered:
            if self._warm_route_failed_remaining(pool, rid) > 0.0:
                continue
            if callable(limiter_for):
                try:
                    limiter = limiter_for(rid)
                    if float(limiter.get_blocked_remaining("search")) > 0:
                        continue
                    if float(limiter.compute_wait_seconds("search")) > 0:
                        continue
                except Exception:
                    continue
            usable.append(rid)
        return ordered, usable

    def _warm_anchor_candidates(
        self, league: str, refresh_fraction: float
    ) -> list[BucketKey]:
        """Base anchors whose quote age reached ``TTL * refresh_fraction``, oldest first."""
        clock = getattr(self.store, "clock", self.clock)
        now = float(clock())
        cutoff = now - max(0.0, self.quote_ttl_sec * refresh_fraction)
        stale_rows: list[tuple[float, int, BucketKey]] = []
        for idx, anchor in enumerate(base_anchor_keys(league, self.thresholds)):
            row = self.store.get_quote_row(anchor)
            if row is None:
                age = float("inf")
                is_stale = True
            else:
                age = max(0.0, now - float(row.fetched_at))
                is_stale = float(row.fetched_at) <= cutoff
            if is_stale:
                stale_rows.append((age, idx, anchor))
        stale_rows.sort(key=lambda entry: (-entry[0], entry[1]))
        return [anchor for _age, _idx, anchor in stale_rows]

    def _warm_site_candidates(
        self, league: str, refresh_fraction: float, limit: int
    ) -> list[BucketKey]:
        """Oldest cached site buckets within the refresh age window."""
        if limit <= 0:
            return []
        max_age_hours = _config_float(
            self.config, "warmer_site_max_age_hours", 12.0, minimum=0.0
        )
        if max_age_hours <= 0:
            return []
        min_age = max(0.0, self.quote_ttl_sec * refresh_fraction)
        pairs = self.store.list_site_quote_candidates(
            league, min_age, max_age_hours * 3600.0
        )
        return [bucket for _row, bucket in pairs[:limit]]

    def warm_cache_pass(self, max_jobs: int | None = None) -> tuple[int, str]:
        """One proactive background cache-warming pass, ISP proxy routes only.

        Selects stale base anchors (proactive threshold
        ``quote_ttl * warmer_refresh_fraction``, oldest first) and cached
        site-faithful buckets (``status='site'`` within the refresh age window,
        oldest first), then runs AT MOST one search+fetch job per usable ISP
        proxy route in parallel. Never uses ``direct`` or sleeps on blocked
        routes; returns ``(jobs_done, status_message)``.
        """
        lock = getattr(self, "_cache_warm_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._cache_warm_lock = lock
        if not lock.acquire(blocking=False):
            return 0, "Veille cache déjà en cours"
        try:
            return self._warm_cache_pass_locked(max_jobs)
        finally:
            lock.release()

    def _warm_cache_pass_locked(self, max_jobs: int | None) -> tuple[int, str]:
        # Read but always enforce proxy-only background warming.
        _config_bool(self.config, "warmer_use_isp_only", True)
        refresh_fraction = _config_float(
            self.config, "warmer_refresh_fraction", 0.5, minimum=0.0, maximum=1.0
        )
        max_anchors = _config_int(
            self.config, "warmer_max_anchors_per_pass", 2, minimum=0
        )
        site_per_pass = _config_int(
            self.config, "warmer_site_refresh_per_pass", 2, minimum=0
        )
        lg = self._current_league(allow_metadata_network=False)

        anchor_candidates = self._warm_anchor_candidates(lg, refresh_fraction)[
            :max_anchors
        ]
        site_candidates = self._warm_site_candidates(
            lg, refresh_fraction, site_per_pass
        )
        candidates: list[tuple[str, BucketKey]] = [
            ("anchor", bucket) for bucket in anchor_candidates
        ] + [("site", bucket) for bucket in site_candidates]

        if not candidates:
            q_cnt, l_cnt = self.store.get_stats_counts(
                lg, self.quote_ttl_sec, self.listing_ttl_sec
            )
            return 0, f"Cache à jour ({q_cnt} quotes, {l_cnt} listings)"

        all_proxy_routes, usable_routes = self._warm_isp_route_state()
        if not all_proxy_routes:
            return 0, "Veille cache ISP en attente (aucune route ISP configurée)"
        if not usable_routes:
            return 0, "Veille cache ISP en attente (quotas IP occupés)"

        cap = len(usable_routes)
        if max_jobs is not None:
            try:
                cap = min(cap, max(0, int(max_jobs)))
            except (TypeError, ValueError):
                pass
        if cap <= 0:
            return 0, "Veille cache ISP : aucun job autorisé"
        selected = candidates[:cap]
        assignments = list(zip(selected, usable_routes))

        anchors_done = 0
        sites_done = 0
        errors: list[str] = []

        warm_wait = self._warm_job_max_wait_seconds()

        def _run_job(kind: str, bucket: BucketKey, route_id: str) -> str:
            with self._restrict_live_routes((route_id,)):
                self.execute_live_query(
                    bucket,
                    allow_divine_fallback=False,
                    pinned_route=route_id,
                    allowed_route_ids=(route_id,),
                    max_wait_seconds=warm_wait,
                    cached_rates_only=True,
                )
            return kind

        with ThreadPoolExecutor(
            max_workers=len(assignments), thread_name_prefix="CacheWarm"
        ) as executor:
            futures = [
                (
                    executor.submit(_run_job, kind, bucket, rid),
                    kind,
                    rid,
                )
                for (kind, bucket), rid in assignments
            ]
            for future, _kind, rid in futures:
                try:
                    kind = future.result()
                    if kind == "anchor":
                        anchors_done += 1
                    else:
                        sites_done += 1
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{rid}: {exc}")

        done = anchors_done + sites_done
        if done == 0:
            if errors:
                return 0, (
                    f"Veille cache ISP en pause : {len(errors)} erreur(s) — "
                    f"{errors[0]}"
                )
            return 0, "Veille cache ISP en attente (quotas IP occupés)"

        q_cnt, l_cnt = self.store.get_stats_counts(
            lg, self.quote_ttl_sec, self.listing_ttl_sec
        )
        anchor_label = f"{anchors_done} ancre{'s' if anchors_done != 1 else ''}"
        site_label = f"{sites_done} site{'s' if sites_done != 1 else ''}"
        suffix = (
            f" — {len(errors)} erreur(s) : {errors[0]}" if errors else ""
        )
        return done, (
            f"Veille cache ISP : {done} job(s) "
            f"({anchor_label}, {site_label}) — "
            f"{q_cnt} quotes, {l_cnt} listings{suffix}"
        )

    def warm_one_stale_anchor(self) -> tuple[bool, str]:
        """Ultra-gentle legacy idle warmer: refreshes AT MOST 1 stale (> TTL) anchor.

        Returns (did_refresh, status_message). With an egress pool it uses only
        an ISP proxy route (never ``direct``) and skips if all ISPs are busy.
        """
        pool = getattr(self.trade_client, "_egress_pool", None)
        pinned_route: str | None = None
        allowed_routes: tuple[str, ...] | None = None
        if pool is not None:
            proxied, usable = self._warm_isp_route_state()
            if not proxied:
                return False, "Veille ancres en attente (aucune route ISP configurée)"
            if not usable:
                return False, "Veille ancres : en attente (quota IP occupé)"
            pinned_route = usable[0]
            allowed_routes = (pinned_route,)
        else:
            rl = getattr(self.trade_client, "rate_limiter", None)
            if rl is not None:
                if (
                    rl.get_blocked_remaining("search") > 0
                    or rl.compute_wait_seconds("search") > 0
                ):
                    return False, "Veille ancres : en attente (quota IP occupé)"

        lg = self._current_league(allow_metadata_network=False)
        anchors = base_anchor_keys(lg, self.thresholds)

        # Find the oldest stale anchor
        stale_candidate: BucketKey | None = None
        for anc in anchors:
            if self.store.get_exact_quote(anc, max_age_sec=self.quote_ttl_sec) is None:
                stale_candidate = anc
                break

        if stale_candidate is None:
            q_cnt, l_cnt = self.store.get_stats_counts(
                lg, self.quote_ttl_sec, self.listing_ttl_sec
            )
            return False, f"Table locale à jour ({q_cnt} quotes, {l_cnt} listings < 1h)"

        try:
            with self._restrict_live_routes(allowed_routes):
                self.execute_live_query(
                    stale_candidate,
                    allow_divine_fallback=False,
                    pinned_route=pinned_route,
                    allowed_route_ids=allowed_routes,
                    max_wait_seconds=self._warm_job_max_wait_seconds(),
                    cached_rates_only=True,
                )
        except Exception as exc:  # noqa: BLE001
            return False, f"Veille ancres en attente : {exc}"
        q_cnt, l_cnt = self.store.get_stats_counts(
            lg, self.quote_ttl_sec, self.listing_ttl_sec
        )
        return True, f"Ancre préchauffée ({q_cnt} quotes, {l_cnt} listings en base)"

    def warm_stale_anchors(self, max_anchors: int = 7) -> tuple[int, str]:
        """Warm ALL stale base anchors in one pass, spread across ISP routes.

        With N ISP proxy routes, anchors are partitioned per route and each
        route warms its share sequentially. When an egress pool is configured,
        non-proxy routes (``direct``) are NEVER used.
        """
        # Warm passes are ISP-only background work: never refresh rates or
        # metadata outside the restricted proxy routes.
        lg = self._current_league(allow_metadata_network=False)
        anchors = base_anchor_keys(lg, self.thresholds)
        stale = [
            anc
            for anc in anchors
            if self.store.get_exact_quote(anc, max_age_sec=self.quote_ttl_sec) is None
        ][: max(1, int(max_anchors))]
        if not stale:
            q_cnt, l_cnt = self.store.get_stats_counts(
                lg, self.quote_ttl_sec, self.listing_ttl_sec
            )
            return 0, f"Table locale à jour ({q_cnt} quotes, {l_cnt} listings < 1h)"

        pool = getattr(self.trade_client, "_egress_pool", None)
        ordered_routes: list[str | None] | None = None
        if pool is not None:
            proxied, usable = self._warm_isp_route_state()
            if not proxied:
                return 0, "Veille ancres en attente (aucune route ISP configurée)"
            if not usable:
                return 0, "Veille ancres en attente (quota IP occupé)"
            ordered_routes = list(usable)

        done = 0
        errors: list[Exception] = []
        warm_wait = self._warm_job_max_wait_seconds()
        use_parallel = (
            pool is not None
            and ordered_routes is not None
            and len(stale) > 1
            and bool(self.config.get("multi_ip_parallel", True))
        )
        if use_parallel and ordered_routes:
            groups: dict[str, list[BucketKey]] = {rid: [] for rid in ordered_routes}
            for idx, anc in enumerate(stale):
                groups[ordered_routes[idx % len(ordered_routes)]].append(anc)

            def _warm_route(rid: str, group: list[BucketKey]) -> int:
                count = 0
                with self._restrict_live_routes((rid,)):
                    for anc in group:
                        self.execute_live_query(
                            anc,
                            allow_divine_fallback=False,
                            pinned_route=rid,
                            allowed_route_ids=(rid,),
                            max_wait_seconds=warm_wait,
                            cached_rates_only=True,
                        )
                        count += 1
                return count

            with ThreadPoolExecutor(
                max_workers=len(groups), thread_name_prefix="AnchorWarm"
            ) as executor:
                futures = [
                    executor.submit(_warm_route, rid, grp)
                    for rid, grp in groups.items()
                    if grp
                ]
                for future in futures:
                    try:
                        done += int(future.result())
                    except Exception as exc:  # noqa: BLE001
                        errors.append(exc)
        else:
            pinned = ordered_routes[0] if ordered_routes else None
            allowed = (pinned,) if pinned is not None else None
            with self._restrict_live_routes(allowed):
                for anc in stale:
                    try:
                        self.execute_live_query(
                            anc,
                            allow_divine_fallback=False,
                            pinned_route=pinned,
                            allowed_route_ids=allowed,
                            max_wait_seconds=warm_wait,
                            cached_rates_only=True,
                        )
                        done += 1
                    except Exception as exc:  # noqa: BLE001
                        errors.append(exc)
                        break

        q_cnt, l_cnt = self.store.get_stats_counts(
            lg, self.quote_ttl_sec, self.listing_ttl_sec
        )
        if errors and done == 0:
            return 0, f"Veille ancres en pause : {errors[0]}"
        suffix = f" ({len(errors)} erreur(s))" if errors else ""
        return done, (
            f"{done} ancre(s) préchauffée(s) ({q_cnt} quotes, {l_cnt} listings en base){suffix}"
        )
