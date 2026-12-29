"""Persist the last analysed stash tab (items + price estimates) between runs."""

from __future__ import annotations

import json
import math
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from waystone_oracle.models import (
    BucketKey,
    ComparableListing,
    PriceEstimate,
    PriceTier,
    WaystoneItem,
    WaystoneStats,
)

SNAPSHOT_VERSION = 6
_KNOWN_STAT_KEYS = frozenset(
    {
        "monster_effectiveness",
        "item_rarity",
        "monster_rarity",
        "pack_size",
        "waystone_drop_chance",
    }
)
_KNOWN_RARITIES = frozenset({"normal", "magic", "rare", "unique"})
_KNOWN_CONFIDENCE_LEVELS = frozenset({"", "Fiable", "À confirmer", "Peu fiable"})
_KNOWN_PRICE_BOUNDS = frozenset({"", "lower", "upper", "approx"})
_KNOWN_ESTIMATE_CURRENCIES = frozenset({"chaos", "divine", "exalted"})


def _normalize_rarity(value: Any, default: str = "rare") -> str:
    if isinstance(value, str):
        text = value.strip().lower()
        if text in _KNOWN_RARITIES:
            return text
    return default


def _bucket_rarity(value: Any) -> str:
    """Bucket rarity keeps "" for legacy queries; non-empty values normalize."""
    if not isinstance(value, str) or not value.strip():
        return ""
    return _normalize_rarity(value)


def _has_field(cls: Any, name: str) -> bool:
    return name in getattr(cls, "__dataclass_fields__", {})


# ---------------------------------------------------------------------------
# Safe coercion helpers (malformed snapshot fields must never crash load)
# ---------------------------------------------------------------------------


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_str(value: Any, default: str = "") -> str:
    return value if isinstance(value, str) else default


def _opt_str(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    return default


def _opt_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    out = float(value)
    if not math.isfinite(out):
        return None
    return out


def _opt_nonneg_float(value: Any) -> float | None:
    out = _opt_float(value)
    if out is None or out < 0.0:
        return None
    return out


def _normalize_confidence_level(value: Any) -> str:
    if isinstance(value, str) and value in _KNOWN_CONFIDENCE_LEVELS:
        return value
    return ""


def _normalize_price_bound(value: Any) -> str:
    if isinstance(value, str) and value in _KNOWN_PRICE_BOUNDS:
        return value
    return ""


def _normalize_estimate_currency(value: Any) -> str:
    if isinstance(value, str):
        text = value.strip().lower()
        if text in _KNOWN_ESTIMATE_CURRENCIES:
            return text
    return "chaos"


def _as_float(value: Any, default: float = 0.0) -> float:
    out = _opt_float(value)
    return default if out is None else out


def _opt_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return int(value)
    return int(value)


def _as_int(value: Any, default: int = 0) -> int:
    out = _opt_int(value)
    return default if out is None else out


def _str_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def _str_float_map(value: Any) -> dict[str, float]:
    if not isinstance(value, dict):
        return {}
    out: dict[str, float] = {}
    for key, raw_val in value.items():
        if not isinstance(key, str):
            continue
        num = _opt_float(raw_val)
        if num is not None:
            out[key] = num
    return out


def _stats_to_dict(stats: WaystoneStats) -> dict[str, int]:
    return stats.as_dict()


def _stats_from_dict(data: Any) -> WaystoneStats:
    d = _as_dict(data)
    return WaystoneStats(
        item_rarity=_as_int(d.get("item_rarity"), 0),
        pack_size=_as_int(d.get("pack_size"), 0),
        monster_rarity=_as_int(d.get("monster_rarity"), 0),
        monster_effectiveness=_as_int(d.get("monster_effectiveness"), 0),
        waystone_drop_chance=_as_int(d.get("waystone_drop_chance"), 0),
    )


def _item_to_dict(item: WaystoneItem) -> dict[str, Any]:
    return {
        "name": item.name,
        "base_type": item.base_type,
        "tier": item.tier,
        "rarity": _normalize_rarity(getattr(item, "rarity", None)),
        "corrupted": bool(item.corrupted),
        "revives": item.revives,
        "stats": _stats_to_dict(item.stats),
        "explicit_mods": list(item.explicit_mods),
        "brick_mods": list(item.brick_mods),
        "parsed_mod_values": {str(k): float(v) for k, v in item.parsed_mod_values.items()},
        "x": item.x,
        "y": item.y,
        "stash_name": item.stash_name,
        "item_id": item.item_id,
        "modifier_count": getattr(item, "modifier_count", None),
    }


def _item_from_dict(data: Any) -> WaystoneItem:
    d = _as_dict(data)
    raw_modifier_count = d.get("modifier_count")
    modifier_count = (
        raw_modifier_count
        if isinstance(raw_modifier_count, int)
        and not isinstance(raw_modifier_count, bool)
        and raw_modifier_count >= 0
        else None
    )
    kwargs: dict[str, Any] = {
        "name": _as_str(d.get("name")),
        "base_type": _as_str(d.get("base_type")),
        "tier": _as_int(d.get("tier"), 0),
        "corrupted": _as_bool(d.get("corrupted"), False),
        "revives": _opt_int(d.get("revives")),
        "stats": _stats_from_dict(d.get("stats")),
        "explicit_mods": _str_list(d.get("explicit_mods")),
        "brick_mods": _str_list(d.get("brick_mods")),
        "parsed_mod_values": _str_float_map(d.get("parsed_mod_values")),
        "x": _opt_int(d.get("x")),
        "y": _opt_int(d.get("y")),
        "stash_name": _opt_str(d.get("stash_name")),
        "item_id": _opt_str(d.get("item_id")),
    }
    if _has_field(WaystoneItem, "rarity"):
        kwargs["rarity"] = _normalize_rarity(d.get("rarity"))
    if _has_field(WaystoneItem, "modifier_count"):
        kwargs["modifier_count"] = modifier_count
    return WaystoneItem(**kwargs)


def _comp_to_dict(comp: ComparableListing) -> dict[str, Any]:
    return {
        "listing_id": comp.listing_id,
        "account_name": comp.account_name,
        "price_amount": comp.price_amount,
        "price_currency": comp.price_currency,
        "indexed": comp.indexed,
        "tier": comp.tier,
        "revives": comp.revives,
        "stats": _stats_to_dict(comp.stats),
        "has_major_brick": bool(comp.has_major_brick),
        "brick_mods": list(comp.brick_mods),
        "price_chaos": comp.price_chaos,
    }


def _comp_from_dict(data: Any) -> ComparableListing | None:
    if not isinstance(data, dict):
        return None
    price_amount = _opt_nonneg_float(data.get("price_amount"))
    if price_amount is None:
        return None
    return ComparableListing(
        listing_id=_as_str(data.get("listing_id")),
        account_name=_as_str(data.get("account_name")) or "unknown",
        price_amount=price_amount,
        price_currency=_as_str(data.get("price_currency")) or "chaos",
        indexed=_as_str(data.get("indexed")),
        tier=_as_int(data.get("tier"), 0),
        revives=_opt_int(data.get("revives")),
        stats=_stats_from_dict(data.get("stats")),
        has_major_brick=_as_bool(data.get("has_major_brick"), False),
        brick_mods=_str_list(data.get("brick_mods")),
        price_chaos=_opt_nonneg_float(data.get("price_chaos")),
    )


def _stat_pairs(raw: Any) -> list[tuple[str, int]]:
    pairs: list[tuple[str, int]] = []
    if not isinstance(raw, (list, tuple)):
        return pairs
    for pair in raw:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            continue
        key = pair[0]
        val = _opt_int(pair[1])
        if not isinstance(key, str) or key not in _KNOWN_STAT_KEYS or val is None:
            continue
        pairs.append((key, val))
    return pairs


def _bucket_to_dict(bucket: BucketKey) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "tier": bucket.tier,
        "corrupted": bool(bucket.corrupted),
        "revives_zero": bool(bucket.revives_zero),
        "top_stats": [[str(k), int(v)] for k, v in bucket.top_stats],
        "max_stats": [[str(k), int(v)] for k, v in getattr(bucket, "max_stats", ())],
        "exclude_bricks": bool(bucket.exclude_bricks),
        "currency": bucket.currency,
        "league": bucket.league,
        "status": bucket.status,
    }
    if _has_field(BucketKey, "rarity"):
        payload["rarity"] = _bucket_rarity(getattr(bucket, "rarity", ""))
    if _has_field(BucketKey, "min_mod_count"):
        raw_min_mods = getattr(bucket, "min_mod_count", None)
        if (
            isinstance(raw_min_mods, int)
            and not isinstance(raw_min_mods, bool)
            and raw_min_mods >= 0
        ):
            payload["min_mod_count"] = int(raw_min_mods)
        else:
            payload["min_mod_count"] = None
    return payload


def _bucket_from_dict(data: Any) -> BucketKey | None:
    if not isinstance(data, dict):
        return None
    top_stats = _stat_pairs(data.get("top_stats"))
    max_stats = _stat_pairs(data.get("max_stats"))
    kwargs: dict[str, Any] = {
        "tier": _as_int(data.get("tier"), 0),
        "corrupted": _as_bool(data.get("corrupted"), False),
        "revives_zero": _as_bool(data.get("revives_zero"), False),
        "top_stats": tuple(top_stats),
        "max_stats": tuple(max_stats),
        "exclude_bricks": _as_bool(data.get("exclude_bricks"), False),
        "currency": _as_str(data.get("currency")) or "chaos",
        "league": _as_str(data.get("league")),
        "status": _as_str(data.get("status")) or "securable",
    }
    if _has_field(BucketKey, "rarity"):
        kwargs["rarity"] = _bucket_rarity(data.get("rarity"))
    if _has_field(BucketKey, "min_mod_count"):
        raw_min_mods = data.get("min_mod_count")
        if (
            isinstance(raw_min_mods, int)
            and not isinstance(raw_min_mods, bool)
            and raw_min_mods >= 0
        ):
            kwargs["min_mod_count"] = int(raw_min_mods)
        else:
            kwargs["min_mod_count"] = None
    try:
        return BucketKey(**kwargs)
    except (TypeError, ValueError):
        return None


def _estimate_to_dict(est: PriceEstimate) -> dict[str, Any]:
    raw_live_results = getattr(est, "live_results", None)
    if isinstance(raw_live_results, (list, tuple)):
        live_results = [
            _comp_to_dict(comp)
            for comp in raw_live_results[:7]
            if isinstance(comp, ComparableListing)
        ]
    else:
        live_results = []
    raw_confidence = getattr(est, "confidence_level", "")
    confidence_level = raw_confidence if isinstance(raw_confidence, str) else ""
    raw_explanation = getattr(est, "explanation", None)
    explanation = (
        [line for line in raw_explanation if isinstance(line, str)]
        if isinstance(raw_explanation, (list, tuple))
        else []
    )
    return {
        "item": _item_to_dict(est.item),
        "price_tier": est.price_tier.value,
        "currency": est.currency,
        "quick_sell": est.quick_sell,
        "market_price": est.market_price,
        "distinct_sellers": est.distinct_sellers,
        "comparables": [_comp_to_dict(c) for c in est.comparables],
        "bucket_key": _bucket_to_dict(est.bucket_key) if est.bucket_key is not None else None,
        "trade_url": est.trade_url,
        "reason": est.reason,
        "from_cache": bool(est.from_cache),
        "is_forced_gold_peak": bool(est.is_forced_gold_peak),
        "unverified": bool(est.unverified),
        "lower_bound_c": est.lower_bound_c,
        "upper_bound_c": est.upper_bound_c,
        "total_matches": est.total_matches,
        "price_bound": est.price_bound,
        "live_results": live_results,
        "confidence_level": confidence_level,
        "price_range_low_c": _opt_float(getattr(est, "price_range_low_c", None)),
        "price_range_high_c": _opt_float(getattr(est, "price_range_high_c", None)),
        "explanation": explanation,
    }


def _estimate_from_dict(data: Any) -> PriceEstimate:
    if not isinstance(data, dict):
        raise ValueError("estimate entry is not an object")
    item_raw = data.get("item")
    if not isinstance(item_raw, dict):
        raise ValueError("estimate is missing its item object")
    tier_raw = data.get("price_tier")
    if not isinstance(tier_raw, str):
        raise ValueError("estimate price_tier is not a string")
    try:
        price_tier = PriceTier(tier_raw)
    except ValueError as exc:
        raise ValueError(f"unknown price_tier: {tier_raw}") from exc

    comparables: list[ComparableListing] = []
    raw_comparables = data.get("comparables")
    if isinstance(raw_comparables, list):
        for raw_comp in raw_comparables:
            comp = _comp_from_dict(raw_comp)
            if comp is not None:
                comparables.append(comp)

    live_results: list[ComparableListing] = []
    raw_live_results = data.get("live_results")
    if isinstance(raw_live_results, list):
        for raw_comp in raw_live_results:
            comp = _comp_from_dict(raw_comp)
            if comp is not None:
                live_results.append(comp)

    market_price = _opt_nonneg_float(data.get("market_price"))
    total_matches = _opt_int(data.get("total_matches"))

    return PriceEstimate(
        item=_item_from_dict(item_raw),
        price_tier=price_tier,
        currency=_normalize_estimate_currency(data.get("currency")),
        quick_sell=_opt_nonneg_float(data.get("quick_sell")),
        market_price=market_price,
        distinct_sellers=max(0, _as_int(data.get("distinct_sellers"), 0)),
        comparables=comparables,
        bucket_key=_bucket_from_dict(data.get("bucket_key")),
        trade_url=_as_str(data.get("trade_url")),
        reason=_as_str(data.get("reason")),
        from_cache=_as_bool(data.get("from_cache"), False),
        is_forced_gold_peak=_as_bool(data.get("is_forced_gold_peak"), False),
        unverified=_as_bool(data.get("unverified"), False),
        lower_bound_c=_opt_nonneg_float(data.get("lower_bound_c")),
        upper_bound_c=_opt_nonneg_float(data.get("upper_bound_c")),
        total_matches=total_matches,
        price_bound=_normalize_price_bound(data.get("price_bound")),
        live_results=live_results,
        confidence_level=_normalize_confidence_level(data.get("confidence_level")),
        price_range_low_c=_opt_nonneg_float(data.get("price_range_low_c")),
        price_range_high_c=_opt_nonneg_float(data.get("price_range_high_c")),
        explanation=_str_list(data.get("explanation")),
    )


def save_scan_snapshot(
    path: Path,
    estimates: list[PriceEstimate],
    tab: str | None = None,
    account: str | None = None,
) -> bool:
    """Atomically write the latest scan (items + estimates) to JSON."""
    if not estimates:
        return False
    tmp: Path | None = None
    try:
        payload = {
            "version": SNAPSHOT_VERSION,
            "saved_at": time.time(),
            "tab": tab or "",
            "account": account or "",
            "estimates": [_estimate_to_dict(e) for e in estimates],
        }
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(
            f".{path.name}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp"
        )
        tmp.write_text(
            json.dumps(payload, separators=(",", ":"), ensure_ascii=False),
            encoding="utf-8",
        )
        tmp.replace(path)
        return True
    except (OSError, TypeError, ValueError, AttributeError):
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        return False


def load_scan_snapshot(path: Path) -> dict[str, Any] | None:
    """Read the latest scan snapshot; returns None if missing/corrupt/empty/old version."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(raw, dict):
        return None
    version = raw.get("version")
    if (
        isinstance(version, bool)
        or not isinstance(version, int)
        or version != SNAPSHOT_VERSION
    ):
        return None
    estimates: list[PriceEstimate] = []
    raw_estimates = raw.get("estimates")
    if not isinstance(raw_estimates, list):
        return None
    for entry in raw_estimates:
        if not isinstance(entry, dict):
            continue
        try:
            estimates.append(_estimate_from_dict(entry))
        except (KeyError, TypeError, ValueError):
            continue
    if not estimates:
        return None
    saved_at = _opt_float(raw.get("saved_at"))
    return {
        "saved_at": max(0.0, saved_at) if saved_at is not None else 0.0,
        "tab": _as_str(raw.get("tab")),
        "account": _as_str(raw.get("account")),
        "estimates": estimates,
    }
