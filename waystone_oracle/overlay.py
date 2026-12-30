"""Windows transparent click-through stash overlay (WS_EX_TRANSPARENT), calibrator, and Ctrl+C toast.

Read-only visual overlay, never sends inputs or interacts with PoE 2.
"""

from __future__ import annotations

import ctypes
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import tkinter as tk
import tkinter.font as tkfont
import webbrowser
from typing import Any, Callable

from waystone_oracle.models import (
    CURRENCY_UNITS,
    PriceEstimate,
    PriceTier,
    convert_currency_amount,
    format_amount,
)

_OVERLAY_COLORS: dict[PriceTier, str] = {
    PriceTier.GRAY: "#94A3B8",
    PriceTier.BLUE: "#60A5FA",
    PriceTier.GREEN: "#4ADE80",
    PriceTier.GOLD: "#FBBF24",
    PriceTier.UNKNOWN: "#CBD5E1",
}

_PRICE_BOUND_PREFIX: dict[str, str] = {
    "lower": "≥",
    "upper": "≤",
    "approx": "≈",
}

_TIER_NAMES_FR: dict[PriceTier, str] = {
    PriceTier.GRAY: "Gris",
    PriceTier.BLUE: "Bleu",
    PriceTier.GREEN: "Vert",
    PriceTier.GOLD: "Or",
    PriceTier.UNKNOWN: "Peu fiable",
}

LOW_CONFIDENCE_NOTE = "Peu fiable — estimation sur annonces réelles"
CONFIDENCE_RELIABLE = "Fiable"
CONFIDENCE_CHECK = "À confirmer"
CONFIDENCE_LOW = "Peu fiable"
RELIABLE_CONFIDENCE_NOTE = "Confiance : Fiable"
CHECK_CONFIDENCE_NOTE = "Confiance : À confirmer — estimation sur annonces réelles"

# Compact live-result section shown on the Ctrl+C toast.
TOAST_RESULT_LIMIT = 7
_TOAST_ESTIMATE_MIN_WIDTH = 430
_TOAST_TEXT_WRAP = 408
_TOAST_ESTIMATE_AUTO_HIDE_MS = 15000
_TOAST_DEFAULT_AUTO_HIDE_MS = 8000

# (WaystoneStats attribute, compact row letter) in the display order requested
# by the UI: item rarity, monster rarity, pack size, effectiveness, drop chance.
_STAT_ROW_LABELS: tuple[tuple[str, str], ...] = (
    ("item_rarity", "I"),
    ("monster_rarity", "R"),
    ("pack_size", "P"),
    ("monster_effectiveness", "E"),
    ("waystone_drop_chance", "D"),
)


def _listing_float(value: Any, default: float = 0.0) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(result):
        return default
    return result


def _listing_stat_value(stats: Any, attr: str) -> int:
    if stats is None:
        return 0
    if isinstance(stats, dict):
        raw = stats.get(attr, 0)
    else:
        raw = getattr(stats, attr, 0)
    try:
        return int(raw or 0)
    except (TypeError, ValueError):
        return 0


def format_raw_listing_price(listing: Any) -> str:
    """Raw source listing price with its original currency label (no conversion).

    Chaos/divine/exalted keep their compact suffixes (``c``/``d``/``ex``);
    any other raw currency returned by the trade site (alch, regal, vaal,
    mirror, ...) is shown with its plain lowercase name, e.g. ``2 alch``.
    """
    raw_currency = getattr(listing, "price_currency", "") or "chaos"
    currency = str(raw_currency).strip().lower() or "chaos"
    amount = _listing_float(getattr(listing, "price_amount", 0.0))
    unit = CURRENCY_UNITS.get(currency)
    if unit is not None:
        return f"{format_amount(amount)}{unit}"
    return f"{format_amount(amount)} {currency}"


def format_listing_stats_compact(stats: Any) -> str:
    """Single-line compact stats, e.g. ``I42 R25 P19 E16 D145``."""
    return " ".join(
        f"{letter}{_listing_stat_value(stats, attr)}"
        for attr, letter in _STAT_ROW_LABELS
    )


def _compact_seller_name(account_name: Any, max_len: int = 10) -> str:
    raw = str(account_name or "").split("#", 1)[0].strip()
    if not raw:
        return ""
    if len(raw) > max_len:
        return raw[: max(1, max_len - 1)].rstrip() + "…"
    return raw


def format_live_result_row(rank: int, listing: Any) -> str:
    """Format one source listing row for the toast, preserving source order."""
    price = format_raw_listing_price(listing)
    stats = format_listing_stats_compact(getattr(listing, "stats", None))
    line = f"{int(rank)}. {price}  {stats}"
    seller = _compact_seller_name(getattr(listing, "account_name", ""))
    if seller:
        line += f" · {seller}"
    return line


def _match_count_label(est: Any) -> str:
    total = getattr(est, "total_matches", None)
    if total is None:
        return ""
    try:
        count = int(total)
    except (TypeError, ValueError):
        return ""
    if count < 0:
        return ""
    return f"{count} annonce" if count == 1 else f"{count} annonces"


def _context_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _format_site_search_context(est: Any, bucket: Any) -> str:
    """Exact trade-site style query summary: tier, rarity, corruption, mins."""
    item = getattr(est, "item", None)
    segments: list[str] = []

    tier_val = getattr(bucket, "tier", None)
    if tier_val is None and item is not None:
        tier_val = getattr(item, "tier", None)
    tier = _context_int(tier_val)
    if tier is not None and tier > 0:
        segments.append(f"T{tier}")

    rarity_raw = getattr(bucket, "rarity", None)
    if not rarity_raw and item is not None:
        rarity_raw = getattr(item, "rarity", None)
    rarity = str(rarity_raw or "rare").strip().lower() or "rare"
    segments.append(rarity)

    corrupted = getattr(bucket, "corrupted", None)
    if corrupted is None and item is not None:
        corrupted = getattr(item, "corrupted", False)
    segments.append("corrompu" if bool(corrupted) else "non corrompu")

    try:
        mins = dict(getattr(bucket, "top_stats", ()) or ())
    except (TypeError, ValueError):
        mins = {}
    stat_parts: list[str] = []
    for attr, letter in _STAT_ROW_LABELS:
        if attr not in mins:
            continue
        val = _context_int(mins.get(attr))
        if val is None or val <= 0:
            continue
        stat_parts.append(f"{letter}≥{val}")
    if stat_parts:
        segments.append(" ".join(stat_parts))

    min_mod_count = getattr(bucket, "min_mod_count", None)
    if min_mod_count is not None and not isinstance(min_mod_count, bool):
        mods_val = _context_int(min_mod_count)
        if mods_val is not None and mods_val >= 0:
            segments.append(f"mods≥{mods_val}")

    line = "Recherche site: " + " · ".join(segments)
    label = _match_count_label(est)
    if label:
        line = f"{line} · {label}"
    return line


def format_search_context(est: Any) -> str:
    """Compact description of the trade query bounds and match count."""
    bucket = getattr(est, "bucket_key", None)
    status = ""
    if bucket is not None:
        try:
            status = str(getattr(bucket, "status", "") or "").strip().lower()
        except Exception:
            status = ""
    if status == "site":
        return _format_site_search_context(est, bucket)
    mins: dict[str, Any] = {}
    maxs: dict[str, Any] = {}
    if bucket is not None:
        try:
            mins = dict(getattr(bucket, "top_stats", ()) or ())
        except (TypeError, ValueError):
            mins = {}
        try:
            maxs = dict(getattr(bucket, "max_stats", ()) or ())
        except (TypeError, ValueError):
            maxs = {}
    parts: list[str] = []
    for attr, letter in _STAT_ROW_LABELS:
        has_lo = attr in mins
        has_hi = attr in maxs
        if not has_lo and not has_hi:
            continue
        try:
            lo = int(mins.get(attr, 0))
        except (TypeError, ValueError):
            has_lo = False
            lo = 0
        try:
            hi = int(maxs.get(attr, 0))
        except (TypeError, ValueError):
            has_hi = False
            hi = 0
        if has_lo and has_hi:
            parts.append(f"{letter}{lo}–{hi}")
        elif has_lo:
            parts.append(f"{letter}≥{lo}")
        elif has_hi:
            parts.append(f"{letter}≤{hi}")
    line = ("Recherche: " + " ".join(parts)) if parts else ""
    label = _match_count_label(est)
    if label:
        line = f"{line} · {label}" if line else f"Recherche: {label}"
    return line


def compute_toast_geometry(
    req_width: float,
    req_height: float,
    screen_width: float,
    screen_height: float,
    *,
    min_width: int = 0,
    margin: int = 10,
    margin_right: int = 24,
    margin_bottom: int = 64,
) -> tuple[int, int, int, int]:
    """Bottom-right toast geometry clamped fully inside the screen bounds."""
    try:
        sw = max(1, int(screen_width))
        sh = max(1, int(screen_height))
    except (TypeError, ValueError):
        sw, sh = 800, 600
    margin = max(0, int(margin))
    max_w = max(200, sw - 2 * margin)
    max_h = max(60, sh - 2 * margin)
    ww = max(200, int(req_width), int(min_width))
    wh = max(60, int(req_height))
    ww = min(ww, max_w)
    wh = min(wh, max_h)
    x = sw - ww - int(margin_right)
    x = max(margin, min(x, max(margin, sw - ww - margin)))
    y = sh - wh - int(margin_bottom)
    y = max(margin, min(y, max(margin, sh - wh - margin)))
    return ww, wh, x, y


def clamp_toast_position(
    x: float,
    y: float,
    width: float,
    height: float,
    screen_w: float,
    screen_h: float,
) -> tuple[int, int]:
    """Clamp a toast top-left position so the whole toast stays on-screen.

    Oversized toasts are pinned to (0, 0) in the overflowing axis instead of
    producing negative coordinates.
    """
    try:
        sw = max(1, int(screen_w))
        sh = max(1, int(screen_h))
    except (TypeError, ValueError):
        sw, sh = 800, 600
    try:
        ww = max(0, int(width))
        wh = max(0, int(height))
    except (TypeError, ValueError):
        ww, wh = 0, 0
    try:
        raw_x = int(x)
        raw_y = int(y)
    except (TypeError, ValueError, OverflowError):
        raw_x, raw_y = 0, 0
    max_x = max(0, sw - ww)
    max_y = max(0, sh - wh)
    return max(0, min(raw_x, max_x)), max(0, min(raw_y, max_y))


def compute_drag_position(
    start_pos: tuple[int, int],
    start_pointer: tuple[int, int],
    current_pointer: tuple[int, int],
    width: float,
    height: float,
    screen_w: float,
    screen_h: float,
) -> tuple[int, int]:
    """New clamped window top-left for a pointer drag from ``start_pointer``."""
    try:
        dx = int(current_pointer[0]) - int(start_pointer[0])
        dy = int(current_pointer[1]) - int(start_pointer[1])
    except (TypeError, ValueError, IndexError):
        dx, dy = 0, 0
    try:
        base_x = int(start_pos[0]) + dx
        base_y = int(start_pos[1]) + dy
    except (TypeError, ValueError, IndexError):
        base_x, base_y = 0, 0
    return clamp_toast_position(base_x, base_y, width, height, screen_w, screen_h)


def _safe_toast_position(value: Any) -> tuple[int, int] | None:
    if not isinstance(value, dict):
        return None
    x = value.get("x")
    y = value.get("y")
    if isinstance(x, bool) or isinstance(y, bool):
        return None
    if not isinstance(x, int) or not isinstance(y, int):
        return None
    return int(x), int(y)


def toast_position_from_config(config: Any) -> tuple[int, int] | None:
    """Extract a saved ``(x, y)`` toast position from config (or a raw mapping)."""
    if not isinstance(config, dict):
        return None
    raw = config.get("toast_position") if "toast_position" in config else config
    return _safe_toast_position(raw)


def _normalize_confidence_level(raw: Any) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    low = text.lower()
    if low in ("fiable", "reliable", "high", "élevée", "elevee"):
        return CONFIDENCE_RELIABLE
    if low in (
        "à confirmer",
        "a confirmer",
        "aconfirmer",
        "confirmer",
        "medium",
        "moyen",
        "moyenne",
    ):
        return CONFIDENCE_CHECK
    if low in ("peu fiable", "peufiable", "low", "unknown", "inconnu", "faible"):
        return CONFIDENCE_LOW
    return None


def estimate_confidence_level(est: Any) -> str:
    """Normalized confidence label for new and legacy estimate objects.

    Prefers the explicit ``confidence_level`` field, then the core
    ``confidence_label`` property, then the legacy ``unverified`` /
    ``PriceTier.UNKNOWN`` fallback.
    """
    if est is None:
        return CONFIDENCE_LOW
    tier = getattr(est, "price_tier", None)
    if tier == PriceTier.UNKNOWN:
        return CONFIDENCE_LOW
    explicit = _normalize_confidence_level(getattr(est, "confidence_level", None))
    if explicit is not None:
        return explicit
    label = _normalize_confidence_level(getattr(est, "confidence_label", None))
    if label is not None:
        return label
    if bool(getattr(est, "unverified", False)):
        return CONFIDENCE_LOW
    return CONFIDENCE_RELIABLE


def estimate_is_low_confidence(est: PriceEstimate) -> bool:
    """True for weak/unverified estimates (legacy UNKNOWN included)."""
    return estimate_confidence_level(est) == CONFIDENCE_LOW


def display_price_or_fallback(
    est: PriceEstimate,
    display_currency: str = "auto",
    divine_to_chaos: float = 120.0,
    exalted_to_chaos: float = 1.0,
) -> str:
    """Always return a numeric price string (never bare ``?``/unknown).

    Verified/priced estimates keep the exact ``PriceEstimate.display_price``
    formatting. Legacy UNKNOWN or missing-price estimates fall back to the
    best available numeric hint (market -> quick sell -> bounds -> 0) prefixed
    with ``≈`` so the UI still shows a price instead of an unknown label.
    """
    text = ""
    if est.price_tier != PriceTier.UNKNOWN:
        try:
            text = est.display_price(
                display_currency, divine_to_chaos, exalted_to_chaos
            )
        except Exception:
            text = ""
    if text and text != "?":
        return text
    currency = est.currency or "chaos"
    amount = est.market_price
    if amount is None:
        amount = est.quick_sell
    if amount is None and est.lower_bound_c is not None:
        amount = est.lower_bound_c
        currency = "chaos"
    if amount is None and est.upper_bound_c is not None:
        amount = est.upper_bound_c
        currency = "chaos"
    if amount is None:
        amount = 0.0
        currency = "chaos"
    suffix = "?" if estimate_is_low_confidence(est) else ""
    return format_converted_amount(
        float(amount),
        currency,
        display_currency,
        divine_to_chaos,
        exalted_to_chaos,
        prefix="≈",
        suffix=suffix,
    )


def _rounded_rect_points(x0: float, y0: float, x1: float, y1: float, r: float) -> list[float]:
    r = max(0.0, min(r, (x1 - x0) / 2.0, (y1 - y0) / 2.0))
    if r <= 0.0:
        return [x0, y0, x1, y0, x1, y1, x0, y1]
    return [
        x0 + r, y0,
        x1 - r, y0,
        x1, y0,
        x1, y0 + r,
        x1, y1 - r,
        x1, y1,
        x1 - r, y1,
        x0 + r, y1,
        x0, y1,
        x0, y1 - r,
        x0, y0 + r,
        x0, y0,
    ]


def _grid_cells(grid_type: str) -> int:
    """Return the stash grid side length (24 or 12) for a configured grid type."""
    return 24 if str(grid_type or "24x24").strip() == "24x24" else 12


def clamp_header_offset(tabs: list[str], stash_y: int, header_h: int) -> int:
    """Reserve header height only when tabs exist and there is room above the stash."""
    if not tabs:
        return 0
    try:
        y = int(stash_y)
    except (TypeError, ValueError):
        y = 0
    hh = max(0, int(header_h))
    return hh if y >= hh else 0


# ---------------------------------------------------------------------------
# Pure monitor / rectangle helpers
# ---------------------------------------------------------------------------


def _coerce_rect(value: Any) -> tuple[int, int, int, int] | None:
    """Coerce a rectangle-like value into an int ``(x, y, w, h)`` with positive size."""
    try:
        if value is None:
            return None
        items = list(value)
        if len(items) < 4:
            return None
        x, y, w, h = (int(items[i]) for i in range(4))
        if w <= 0 or h <= 0:
            return None
        return (x, y, w, h)
    except Exception:
        return None


def _valid_monitors(
    monitors: list[tuple[int, int, int, int]] | None,
) -> list[tuple[int, int, int, int]]:
    result: list[tuple[int, int, int, int]] = []
    try:
        for monitor in monitors or []:
            rect = _coerce_rect(monitor)
            if rect is not None:
                result.append(rect)
    except Exception:
        return []
    return result


def _parse_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def rect_intersection_area(
    a: tuple[int, int, int, int], b: tuple[int, int, int, int]
) -> int:
    """Area of the intersection between two ``(x, y, w, h)`` rectangles."""
    ra = _coerce_rect(a)
    rb = _coerce_rect(b)
    if ra is None or rb is None:
        return 0
    ax, ay, aw, ah = ra
    bx, by, bw, bh = rb
    x1 = max(ax, bx)
    y1 = max(ay, by)
    x2 = min(ax + aw, bx + bw)
    y2 = min(ay + ah, by + bh)
    if x2 <= x1 or y2 <= y1:
        return 0
    return int((x2 - x1) * (y2 - y1))


def choose_monitor_for_point(
    x: int, y: int, monitors: list[tuple[int, int, int, int]] | None
) -> tuple[int, int, int, int] | None:
    """Return the monitor containing the point, or None if there is none."""
    px = _parse_int(x)
    py = _parse_int(y)
    if px is None or py is None:
        return None
    for monitor in _valid_monitors(monitors):
        mx, my, mw, mh = monitor
        if mx <= px < mx + mw and my <= py < my + mh:
            return monitor
    return None


def choose_monitor_for_rect(
    rect: tuple[int, int, int, int],
    monitors: list[tuple[int, int, int, int]] | None,
) -> tuple[int, int, int, int] | None:
    """Return the monitor with the largest intersection, else the one nearest the centre."""
    r = _coerce_rect(rect)
    mons = _valid_monitors(monitors)
    if r is None or not mons:
        return None
    best: tuple[int, int, int, int] | None = None
    best_area = 0
    for monitor in mons:
        area = rect_intersection_area(r, monitor)
        if area > best_area:
            best_area = area
            best = monitor
    if best is not None:
        return best
    cx = r[0] + r[2] // 2
    cy = r[1] + r[3] // 2
    point_monitor = choose_monitor_for_point(cx, cy, mons)
    if point_monitor is not None:
        return point_monitor

    def _distance_key(monitor: tuple[int, int, int, int]) -> tuple[int, int, int]:
        mx, my, mw, mh = monitor
        dx = max(mx - cx, 0, cx - (mx + mw - 1))
        dy = max(my - cy, 0, cy - (my + mh - 1))
        return (dx * dx + dy * dy, mx, my)

    return min(mons, key=_distance_key)


def map_stash_geometry_to_monitor(
    stash_cfg: dict[str, Any],
    target_monitor: tuple[int, int, int, int] | None,
    monitors: list[tuple[int, int, int, int]] | None = None,
) -> tuple[int, int, int, int]:
    """Translate stash geometry from its calibration monitor to ``target_monitor``.

    When the target monitor is unknown, the source monitor cannot be inferred, or
    both monitors are the same, the original geometry is returned untouched.
    """
    cfg = stash_cfg if isinstance(stash_cfg, dict) else {}
    x = _parse_int(cfg.get("x", 16))
    if x is None:
        x = 16
    y = _parse_int(cfg.get("y", 160))
    if y is None:
        y = 160
    w = _parse_int(cfg.get("width", 632))
    if w is None:
        w = 632
    h = _parse_int(cfg.get("height", 632))
    if h is None:
        h = 632
    w = max(120, w)
    h = max(120, h)

    source: tuple[int, int, int, int] | None = None
    try:
        raw_meta = [
            cfg.get("monitor_x"),
            cfg.get("monitor_y"),
            cfg.get("monitor_width"),
            cfg.get("monitor_height"),
        ]
        parsed_meta = [_parse_int(value) for value in raw_meta]
        if all(value is not None for value in parsed_meta):
            source = _coerce_rect(parsed_meta)
    except Exception:
        source = None
    if source is None and monitors is not None:
        try:
            source = choose_monitor_for_rect((x, y, w, h), monitors)
        except Exception:
            source = None

    target = _coerce_rect(target_monitor)
    if target is None or source is None or source == target:
        return (int(x), int(y), int(w), int(h))

    tx, ty, tw, th = target
    sx, sy, _sw, _sh = source
    nx = tx + (x - sx)
    ny = ty + (y - sy)
    w = max(120, min(w, tw))
    h = max(120, min(h, th))
    max_x = tx + tw - w
    if max_x < tx:
        nx = tx
    else:
        nx = min(max(nx, tx), max_x)
    max_y = ty + th - h
    if max_y < ty:
        ny = ty
    else:
        ny = min(max(ny, ty), max_y)
    return (int(nx), int(ny), int(w), int(h))


def monitor_metadata_for_rect(
    rect: tuple[int, int, int, int],
    monitors: list[tuple[int, int, int, int]] | None,
) -> dict[str, int] | None:
    """Return serializable metadata for the monitor associated with ``rect``."""
    monitor = choose_monitor_for_rect(rect, monitors)
    if monitor is None:
        return None
    mx, my, mw, mh = monitor
    return {
        "monitor_x": int(mx),
        "monitor_y": int(my),
        "monitor_width": int(mw),
        "monitor_height": int(mh),
    }


def _truncate_to_width(text: str, max_width: float, measure: Callable[[str], float]) -> str:
    if max_width <= 0.0:
        return ""
    if measure(text) <= max_width:
        return text
    ellipsis = "…"
    if measure(ellipsis) > max_width:
        return ""
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        candidate = text[:mid].rstrip() + ellipsis
        if measure(candidate) <= max_width:
            lo = mid
        else:
            hi = mid - 1
    return (text[:lo].rstrip() + ellipsis) if lo > 0 else ellipsis


def layout_tab_pills(
    tabs: list[str],
    active_tab: str | None,
    available_width: float,
    measure: Callable[[str, bool], float],
    pad: float = 7.0,
    gap: float = 4.0,
) -> list[tuple[str, bool, bool, float]]:
    """Lay out the compact tab strip: active first, then inactive, overflow as '+N'.

    ``measure(text, is_active)`` returns the text width in pixels. Returns tuples of
    ``(label, is_active, is_overflow, pill_width)``. The active pill is always kept
    (truncated with an ellipsis if needed) and falls back to the first tab when the
    configured active tab is not present.
    """
    clean: list[str] = []
    seen: set[str] = set()
    for raw in tabs or []:
        tab = str(raw).strip()
        if tab and tab not in seen:
            seen.add(tab)
            clean.append(tab)
    if not clean:
        return []

    avail = max(0.0, float(available_width))
    active = str(active_tab).strip() if active_tab is not None else ""
    if active not in clean:
        active = clean[0]
    ordered = [active] + [tab for tab in clean if tab != active]

    def pill_width(label: str, is_active: bool) -> float:
        return float(measure(label, is_active)) + 2.0 * float(pad)

    active_label = active
    active_w = pill_width(active_label, True)
    if active_w > avail and avail > 0.0:
        max_text_w = max(0.0, avail - 2.0 * float(pad))
        active_label = _truncate_to_width(
            active_label, max_text_w, lambda s: float(measure(s, True))
        )
        active_w = min(avail, pill_width(active_label, True))

    out: list[tuple[str, bool, bool, float]] = [(active_label, True, False, active_w)]

    def total_used(items: list[tuple[str, bool, bool, float]]) -> float:
        return active_w + sum(float(gap) + item[3] for item in items)

    remaining = ordered[1:]
    included: list[tuple[str, bool, bool, float]] = []
    idx = 0
    while idx < len(remaining):
        label = remaining[idx]
        width = pill_width(label, False)
        if total_used(included) + float(gap) + width <= avail:
            included.append((label, False, False, width))
            idx += 1
        else:
            break

    hidden = len(remaining) - idx
    if hidden > 0:
        while True:
            overflow_label = f"+{hidden}"
            overflow_w = pill_width(overflow_label, False)
            if total_used(included) + float(gap) + overflow_w <= avail:
                included.append((overflow_label, False, True, overflow_w))
                break
            if not included:
                break
            included.pop()
            hidden += 1

    out.extend(included)
    return out


def fit_price_pill(
    text: str,
    measure: Callable[[int], float],
    inner_w: float,
    inner_h: float,
    candidates: tuple[int, ...] = (12, 11, 10, 9, 8, 7),
    pad_x: float = 6.0,
    pad_y: float = 4.0,
) -> tuple[float, float, int] | None:
    """Pick the largest pixel font size whose measured price pill fits in a cell.

    ``measure(font_px)`` returns the text width in pixels for that pixel size.
    Returns ``(pill_w, pill_h, font_px)`` or ``None`` when the text cannot fit
    without overflowing the cell.
    """
    if not text:
        return None
    for px in candidates:
        pill_h = float(px) + float(pad_y)
        if pill_h > inner_h:
            continue
        text_w = float(measure(int(px)))
        pill_w = text_w + float(pad_x)
        if pill_w <= inner_w:
            return pill_w, pill_h, int(px)
    return None


def format_converted_amount(
    amount: float | None,
    from_currency: str,
    display_currency: str,
    divine_to_chaos: float,
    exalted_to_chaos: float,
    prefix: str = "",
    suffix: str = "",
) -> str:
    """Format an amount in the chosen display currency, preserving bound prefix/suffix."""
    if amount is None:
        return "—"
    src = (from_currency or "chaos").strip().lower()
    target = (display_currency or "auto").strip().lower()
    if target not in ("auto", "chaos", "divine", "exalted"):
        target = "auto"
    if target == "auto" or target == src:
        dst = src if src in CURRENCY_UNITS else "chaos"
        converted = float(amount)
    else:
        dst = target
        conv = convert_currency_amount(
            float(amount), src, dst, divine_to_chaos, exalted_to_chaos
        )
        if conv is None:
            dst = src if src in CURRENCY_UNITS else "chaos"
            converted = float(amount)
        else:
            converted = conv
    unit = CURRENCY_UNITS.get(dst, "c")
    return f"{prefix}{format_amount(converted)}{unit}{suffix}"


def _finite_bound(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(num):
        return None
    return num


def format_price_range(
    est: Any,
    display_currency: str = "auto",
    divine_to_chaos: float = 120.0,
    exalted_to_chaos: float = 1.0,
) -> str:
    """Format ``price_range_low_c``/``price_range_high_c`` compactly, or ``""``.

    When only one bound is available, display it with its bound sign (``≤``/``≥``)
    to stay consistent with the main GUI's price range formatting.
    """
    raw_low = getattr(est, "price_range_low_c", None)
    raw_high = getattr(est, "price_range_high_c", None)
    low = _finite_bound(raw_low)
    high = _finite_bound(raw_high)
    if low is None and high is None:
        return ""
    if low is not None and high is not None:
        if low > high:
            low, high = high, low
        low_txt = format_converted_amount(
            low, "chaos", display_currency, divine_to_chaos, exalted_to_chaos
        )
        high_txt = format_converted_amount(
            high, "chaos", display_currency, divine_to_chaos, exalted_to_chaos
        )
        if low_txt == "—" or high_txt == "—":
            return ""
        low_head, low_unit = _split_amount_unit(low_txt)
        _high_head, high_unit = _split_amount_unit(high_txt)
        if low_unit and low_unit == high_unit:
            return f"{low_head}–{high_txt}"
        return f"{low_txt}–{high_txt}"
    if high is not None:
        high_txt = format_converted_amount(
            high, "chaos", display_currency, divine_to_chaos, exalted_to_chaos
        )
        return "" if high_txt == "—" else f"≤{high_txt}"
    low_txt = format_converted_amount(
        low, "chaos", display_currency, divine_to_chaos, exalted_to_chaos
    )
    return "" if low_txt == "—" else f"≥{low_txt}"


def _split_amount_unit(text: str) -> tuple[str, str]:
    raw = str(text or "")
    idx = len(raw)
    while idx > 0 and raw[idx - 1] not in "0123456789.":
        idx -= 1
    return raw[:idx], raw[idx:]


def calibration_save_payload(
    grid_type: str, x: int, y: int, width: int, height: int
) -> dict[str, Any]:
    """Build the saved stash config payload from calibrated canvas coordinates."""
    return {
        "grid_type": str(grid_type),
        "x": int(x),
        "y": int(y),
        "width": int(width),
        "height": int(height),
    }


IS_WINDOWS = sys.platform == "win32"
IS_LINUX = sys.platform.startswith("linux")

GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x00000020
WS_EX_LAYERED = 0x00080000
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000

TRANSPARENT_KEY = "#010203"

# X11 SHAPE extension constants (X11/extensions/shape.h).
SHAPE_BOUNDING = 0
SHAPE_INPUT = 2
SHAPE_SET = 0
UNSORTED = 0


class _XRectangle(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_short),
        ("y", ctypes.c_short),
        ("width", ctypes.c_ushort),
        ("height", ctypes.c_ushort),
    ]


class _X11ShapeBackend:
    """Lazy ctypes wrapper around libX11/libXext SHAPE for Tk on X11/XWayland.

    The display connection and libraries are only opened on Linux when this
    backend is instantiated. Every failure (missing library, no DISPLAY,
    invalid XID, ...) is swallowed and reported through ``False``/``None``.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._display: Any = None
        self._x11: Any = None
        self._xext: Any = None
        try:
            self._ensure_display()
        except Exception:
            self._display = None

    @staticmethod
    def _load_library(names: tuple[str, ...]) -> Any:
        last_error: Exception | None = None
        for name in names:
            try:
                return ctypes.CDLL(name)
            except OSError as exc:
                last_error = exc
        if last_error is not None:
            raise last_error
        raise OSError("X11 library unavailable")

    def _ensure_display(self) -> Any:
        with self._lock:
            if self._display:
                return self._display
            x11 = self._load_library(("libX11.so.6", "libX11.so"))
            xext = self._load_library(("libXext.so.6", "libXext.so"))
            x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
            x11.XOpenDisplay.restype = ctypes.c_void_p
            x11.XFlush.argtypes = [ctypes.c_void_p]
            x11.XFlush.restype = ctypes.c_int
            x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
            x11.XSync.restype = ctypes.c_int
            x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
            x11.XCloseDisplay.restype = ctypes.c_int
            # Used to climb from Tk's inner window to its mapped toplevel wrapper.
            x11.XQueryTree.argtypes = [
                ctypes.c_void_p,                  # Display*
                ctypes.c_ulong,                   # Window
                ctypes.POINTER(ctypes.c_ulong),   # Window* root_return
                ctypes.POINTER(ctypes.c_ulong),   # Window* parent_return
                ctypes.POINTER(ctypes.POINTER(ctypes.c_ulong)),  # Window** children
                ctypes.POINTER(ctypes.c_uint),    # unsigned int* nchildren
            ]
            x11.XQueryTree.restype = ctypes.c_int
            x11.XFree.argtypes = [ctypes.c_void_p]
            x11.XFree.restype = ctypes.c_int
            xext.XShapeCombineRectangles.argtypes = [
                ctypes.c_void_p,
                ctypes.c_ulong,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.POINTER(_XRectangle),
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
            ]
            xext.XShapeCombineRectangles.restype = None
            display = x11.XOpenDisplay(None)
            if not display:
                return None
            self._x11 = x11
            self._xext = xext
            self._display = display
            return display

    @property
    def available(self) -> bool:
        try:
            return bool(self._ensure_display())
        except Exception:
            return False

    def toplevel_window_id(self, window_id: int) -> int:
        """Return the X11 toplevel ancestor (Tk wrapper) of ``window_id``.

        On X11, Tk creates an inner window (returned by ``winfo_id``) inside a
        toplevel wrapper that is a direct child of the root window. The wrapper
        is the window actually mapped on screen and the one that must receive
        the SHAPE mask; otherwise its opaque black background remains visible.
        """
        try:
            xid = int(window_id)
        except (TypeError, ValueError, OverflowError):
            return 0
        if xid <= 0:
            return xid
        try:
            with self._lock:
                display = self._ensure_display()
                if not display:
                    return xid
                x11 = self._x11
                if x11 is None:
                    return xid
                query_tree = getattr(x11, "XQueryTree", None)
                if query_tree is None:
                    return xid
                free_fn = getattr(x11, "XFree", None)
                current = xid
                visited: set[int] = {xid}
                for _ in range(64):
                    root = ctypes.c_ulong(0)
                    parent = ctypes.c_ulong(0)
                    children = ctypes.POINTER(ctypes.c_ulong)()
                    nchildren = ctypes.c_uint(0)
                    try:
                        ok = query_tree(
                            display,
                            ctypes.c_ulong(current),
                            ctypes.byref(root),
                            ctypes.byref(parent),
                            ctypes.byref(children),
                            ctypes.byref(nchildren),
                        )
                    except Exception:
                        return xid
                    try:
                        if children:
                            if free_fn is not None:
                                try:
                                    free_fn(children)
                                except Exception:
                                    pass
                    finally:
                        # Drop our reference; XFree releases the Xlib allocation.
                        children = ctypes.POINTER(ctypes.c_ulong)()
                    if not ok:
                        return xid
                    try:
                        parent_xid = int(parent.value)
                        root_xid = int(root.value)
                    except Exception:
                        return xid
                    if parent_xid == 0 or parent_xid == root_xid:
                        return current if current > 0 else xid
                    if parent_xid == current or parent_xid in visited:
                        return xid
                    visited.add(parent_xid)
                    current = parent_xid
                return xid
        except Exception:
            return xid

    def window_targets(self, window_id: int) -> list[int]:
        """Unique X11 windows to shape: mapped toplevel wrapper, then inner window."""
        try:
            xid = int(window_id)
        except (TypeError, ValueError, OverflowError):
            return []
        if xid <= 0:
            return []
        try:
            top = int(self.toplevel_window_id(xid))
        except Exception:
            top = xid
        if top <= 0:
            top = xid
        targets = [top]
        if xid != top:
            targets.append(xid)
        return targets

    @staticmethod
    def _sync_display(x11: Any, display: Any) -> None:
        sync = getattr(x11, "XSync", None)
        if sync is None:
            return
        try:
            sync(display, False)
        except Exception:
            pass

    def set_bounding_shape(self, window_id: int, rects: Any) -> bool:
        try:
            with self._lock:
                display = self._ensure_display()
                if not display:
                    return False
                xid = int(window_id)
                if xid <= 0:
                    return False
                structs: list[_XRectangle] = []
                for rect in rects or ():
                    try:
                        x, y, w, h = (int(v) for v in rect)
                    except (TypeError, ValueError):
                        continue
                    if w <= 0 or h <= 0:
                        continue
                    x = max(-32768, min(32767, x))
                    y = max(-32768, min(32767, y))
                    w = min(65535, w)
                    h = min(65535, h)
                    structs.append(_XRectangle(x, y, w, h))
                n = len(structs)
                if n > 0:
                    array = (_XRectangle * n)(*structs)
                    ptr: Any = ctypes.cast(array, ctypes.POINTER(_XRectangle))
                else:
                    array = None
                    ptr = None
                self._xext.XShapeCombineRectangles(
                    display,
                    xid,
                    SHAPE_BOUNDING,
                    0,
                    0,
                    ptr,
                    n,
                    SHAPE_SET,
                    UNSORTED,
                )
                self._x11.XFlush(display)
                self._sync_display(self._x11, display)
                return True
        except Exception:
            return False

    def set_empty_input_shape(self, window_id: int) -> bool:
        try:
            with self._lock:
                display = self._ensure_display()
                if not display:
                    return False
                xid = int(window_id)
                if xid <= 0:
                    return False
                self._xext.XShapeCombineRectangles(
                    display,
                    xid,
                    SHAPE_INPUT,
                    0,
                    0,
                    None,
                    0,
                    SHAPE_SET,
                    UNSORTED,
                )
                self._x11.XFlush(display)
                self._sync_display(self._x11, display)
                return True
        except Exception:
            return False

    def close(self) -> None:
        try:
            with self._lock:
                display = self._display
                x11 = self._x11
                self._display = None
                self._x11 = None
                self._xext = None
                if display and x11 is not None:
                    try:
                        x11.XCloseDisplay(display)
                    except Exception:
                        pass
        except Exception:
            pass


_X11_SHAPE_BACKEND: _X11ShapeBackend | None = None
_X11_SHAPE_BACKEND_LOADED = False
_X11_SHAPE_BACKEND_LOCK = threading.Lock()


def _load_x11_shape_backend() -> _X11ShapeBackend | None:
    """Return the cached X11 SHAPE backend, or ``None`` when unavailable."""
    global _X11_SHAPE_BACKEND, _X11_SHAPE_BACKEND_LOADED
    if not IS_LINUX:
        return None
    with _X11_SHAPE_BACKEND_LOCK:
        if _X11_SHAPE_BACKEND_LOADED:
            return _X11_SHAPE_BACKEND
        _X11_SHAPE_BACKEND_LOADED = True
        backend: _X11ShapeBackend | None = None
        try:
            candidate = _X11ShapeBackend()
            if candidate.available:
                backend = candidate
            else:
                candidate.close()
        except Exception:
            backend = None
        _X11_SHAPE_BACKEND = backend
        return backend


def x11_shape_available() -> bool:
    if not IS_LINUX:
        return False
    try:
        return _load_x11_shape_backend() is not None
    except Exception:
        return False


def _clamp_canvas_rect(
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    width: int,
    height: int,
) -> tuple[int, int, int, int] | None:
    cx0 = max(0, min(width, int(x0)))
    cx1 = max(0, min(width, int(x1)))
    cy0 = max(0, min(height, int(y0)))
    cy1 = max(0, min(height, int(y1)))
    if cx1 <= cx0 or cy1 <= cy0:
        return None
    return cx0, cy0, cx1 - cx0, cy1 - cy0


def _parse_canvas_bbox(raw: Any) -> tuple[int, int, int, int] | None:
    if raw is None:
        return None
    try:
        if len(raw) < 4:
            return None
        x0 = float(raw[0])
        y0 = float(raw[1])
        x1 = float(raw[2])
        y1 = float(raw[3])
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in (x0, y0, x1, y1)):
        return None
    if x1 < x0:
        x0, x1 = x1, x0
    if y1 < y0:
        y0, y1 = y1, y0
    return int(math.floor(x0)), int(math.floor(y0)), int(math.ceil(x1)), int(math.ceil(y1))


def _canvas_item_fill(canvas: Any, item: Any) -> str | None:
    try:
        raw = canvas.itemcget(item, "fill")
    except Exception:
        return None
    if raw is None:
        return ""
    return str(raw).strip()


def _canvas_outline_thickness(canvas: Any, item: Any) -> int:
    try:
        raw = canvas.itemcget(item, "width")
    except Exception:
        raw = ""
    try:
        text = str(raw).strip()
        value = float(text) if text else 1.0
    except (TypeError, ValueError, OverflowError):
        value = 1.0
    if not math.isfinite(value):
        value = 1.0
    try:
        return max(2, int(math.ceil(value)))
    except (ValueError, OverflowError):
        return 2


def _canvas_shape_rectangles(
    canvas: Any, width: int, height: int
) -> list[tuple[int, int, int, int]]:
    """Build X11 bounding-shape rectangles for the visible canvas items.

    Outline-only shapes (``fill == ""``) become four border strips instead of
    their full interior, so the game remains visible through cell frames.
    """
    try:
        canvas_w = int(width)
        canvas_h = int(height)
    except (TypeError, ValueError, OverflowError):
        return []
    if canvas_w <= 0 or canvas_h <= 0:
        return []
    try:
        items = list(canvas.find_all())
    except Exception:
        return []

    rects: list[tuple[int, int, int, int]] = []
    seen: set[tuple[int, int, int, int]] = set()

    def add(x0: int, y0: int, x1: int, y1: int) -> None:
        clipped = _clamp_canvas_rect(x0, y0, x1, y1, canvas_w, canvas_h)
        if clipped is not None and clipped not in seen:
            seen.add(clipped)
            rects.append(clipped)

    for item in items:
        try:
            kind = str(canvas.type(item))
        except Exception:
            continue
        try:
            bbox = canvas.bbox(item)
        except Exception:
            continue
        parsed = _parse_canvas_bbox(bbox)
        if parsed is None:
            continue
        x0, y0, x1, y1 = parsed
        if kind == "line":
            add(x0 - 1, y0 - 1, x1 + 1, y1 + 1)
            continue
        bw = x1 - x0
        bh = y1 - y0
        if bw <= 0 or bh <= 0:
            continue
        outline_only = False
        if kind in ("rectangle", "polygon", "oval"):
            fill = _canvas_item_fill(canvas, item)
            outline_only = fill is not None and fill == ""
        if outline_only:
            t = _canvas_outline_thickness(canvas, item)
            if bw <= 2 * t or bh <= 2 * t:
                add(x0, y0, x1, y1)
            else:
                add(x0, y0, x1, y0 + t)
                add(x0, y1 - t, x1, y1)
                add(x0, y0 + t, x0 + t, y1 - t)
                add(x1 - t, y0 + t, x1, y1 - t)
        else:
            add(x0, y0, x1, y1)
    return rects


def _widget_dimension(widget: Any, attr: str) -> int:
    try:
        value = int(getattr(widget, attr)())
    except Exception:
        return 0
    return max(0, value)


def _resolve_canvas_shape_size(window: Any, canvas: Any) -> tuple[int, int]:
    width = _widget_dimension(window, "winfo_width")
    height = _widget_dimension(window, "winfo_height")
    if width <= 1:
        width = _widget_dimension(canvas, "winfo_width")
    if height <= 1:
        height = _widget_dimension(canvas, "winfo_height")
    if width <= 1:
        width = _widget_dimension(window, "winfo_reqwidth")
    if height <= 1:
        height = _widget_dimension(window, "winfo_reqheight")
    if width <= 1:
        width = _widget_dimension(canvas, "winfo_reqwidth")
    if height <= 1:
        height = _widget_dimension(canvas, "winfo_reqheight")
    if width <= 1 or height <= 1:
        try:
            geom = str(window.winfo_geometry())
            head = geom.split("+", 1)[0].split("-", 1)[0]
            parts = head.split("x", 1)
            if len(parts) == 2:
                if width <= 1:
                    width = max(0, int(parts[0]))
                if height <= 1:
                    height = max(0, int(parts[1]))
        except Exception:
            pass
    if width <= 1 or height <= 1:
        try:
            bbox = canvas.bbox("all")
            if bbox is not None and len(bbox) >= 4:
                if width <= 1:
                    width = max(0, int(math.ceil(float(bbox[2]))))
                if height <= 1:
                    height = max(0, int(math.ceil(float(bbox[3]))))
        except Exception:
            pass
    return max(0, width), max(0, height)


def _resolve_linux_x11_targets(backend: Any, xid: int) -> list[int]:
    """Resolve unique X11 shape targets (toplevel wrapper + inner Tk window)."""
    targets: list[int] = []
    try:
        resolver = getattr(backend, "window_targets", None)
        raw_targets = resolver(xid) if callable(resolver) else [xid]
    except Exception:
        raw_targets = [xid]
    try:
        for raw in raw_targets or ():
            try:
                value = int(raw)
            except (TypeError, ValueError, OverflowError):
                continue
            if value > 0 and value not in targets:
                targets.append(value)
    except Exception:
        targets = []
    if not targets and xid > 0:
        targets = [xid]
    return targets


def _apply_linux_alpha_fallback(window: Any) -> None:
    """Translucent fallback when X11 SHAPE is unavailable/fails.

    Without a bounding shape the Tk canvas key color (near-black) would cover
    the game as an opaque full-screen rectangle. A global alpha keeps overlays
    usable (click-through may be degraded) instead of blocking the screen.
    Only used on Linux click-through overlays, never on the toast/calibrator.
    """
    try:
        window.attributes("-alpha", 0.35)
    except Exception:
        pass


def _apply_linux_canvas_shape(window: Any, canvas: Any) -> bool:
    """Apply X11 bounding + empty input shapes to match the drawn items.

    Tk on X11 nests the window returned by ``winfo_id`` inside a mapped
    toplevel wrapper. The SHAPE mask must be applied to both, otherwise the
    wrapper keeps its opaque black background and intercepts clicks.
    """
    if not IS_LINUX:
        return False
    if window is None or canvas is None:
        return False
    try:
        window.update_idletasks()
    except Exception:
        pass
    try:
        backend = _load_x11_shape_backend()
        if backend is None:
            _apply_linux_alpha_fallback(window)
            return False
        xid = int(window.winfo_id())
        if xid <= 0:
            return False
        width, height = _resolve_canvas_shape_size(window, canvas)
        rects = _canvas_shape_rectangles(canvas, width, height)
    except Exception:
        return False
    targets = _resolve_linux_x11_targets(backend, xid)
    if not targets:
        return False
    bounding_ok = False
    for target in targets:
        try:
            if backend.set_bounding_shape(target, rects):
                bounding_ok = True
        except Exception:
            pass
        try:
            backend.set_empty_input_shape(target)
        except Exception:
            pass
    if not bounding_ok:
        _apply_linux_alpha_fallback(window)
    return True


def _get_win32_hwnd(widget: tk.Misc) -> int:
    widget.update_idletasks()
    # For overrideredirect Toplevel in Tk on Windows, winfo_id() is the top-level HWND;
    # GetParent fallback handles decorated windows cleanly.
    hwnd = int(widget.winfo_id())
    if IS_WINDOWS:
        parent = ctypes.windll.user32.GetParent(hwnd)
        if parent:
            return int(parent)
    return hwnd


def apply_click_through(window: tk.Toplevel) -> None:
    """Make a Tk Toplevel window transparent to mouse events."""
    if IS_WINDOWS:
        try:
            hwnd = _get_win32_hwnd(window)
            user32 = ctypes.windll.user32
            ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            new_style = ex_style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, new_style)
            # SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED
            user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0002 | 0x0001 | 0x0010 | 0x0020)
        except Exception:
            pass
        return
    if not IS_LINUX:
        return
    try:
        window.update_idletasks()
    except Exception:
        pass
    try:
        backend = _load_x11_shape_backend()
        if backend is None:
            _apply_linux_alpha_fallback(window)
            return
        xid = int(window.winfo_id())
        if xid <= 0:
            return
        for target in _resolve_linux_x11_targets(backend, xid):
            try:
                backend.set_empty_input_shape(target)
            except Exception:
                pass
    except Exception:
        pass


def apply_no_activate(window: tk.Toplevel) -> None:
    """Prevent a floating toast from stealing focus from Path of Exile 2."""
    if IS_WINDOWS:
        try:
            hwnd = _get_win32_hwnd(window)
            user32 = ctypes.windll.user32
            ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex_style | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE)
        except Exception:
            pass
        return
    if not IS_LINUX:
        return
    try:
        window.attributes("-type", "tooltip")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Monitor detection and Path of Exile 2 window tracking
# ---------------------------------------------------------------------------

_GAME_EXECUTABLES = (
    "pathofexile2.exe",
    "pathofexilesteam.exe",
    "pathofexile.exe",
    "pathofexile2steam.exe",
)
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def _parse_xrandr_monitors(output: str) -> list[tuple[int, int, int, int]]:
    """Parse ``xrandr --listmonitors`` output into ``(x, y, w, h)`` rectangles."""
    monitors: list[tuple[int, int, int, int]] = []
    try:
        pattern = re.compile(
            r"(\d+)/\d+x(\d+)/\d+([+-]+\d+)([+-]+\d+)"
        )
        for line in str(output or "").splitlines():
            if ":" not in line:
                continue
            match = pattern.search(line)
            if match is None:
                continue
            try:
                w = int(match.group(1))
                h = int(match.group(2))
                x = int(match.group(3).replace("+", ""))
                y = int(match.group(4).replace("+", ""))
            except (TypeError, ValueError):
                continue
            if w > 0 and h > 0:
                monitors.append((x, y, w, h))
    except Exception:
        return []
    return monitors


def _list_monitors_xrandr() -> list[tuple[int, int, int, int]]:
    if not IS_LINUX:
        return []
    try:
        xrandr = shutil.which("xrandr")
        if not xrandr:
            return []
        proc = subprocess.run(
            [xrandr, "--listmonitors"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        if proc.returncode != 0:
            return []
        return _parse_xrandr_monitors(proc.stdout or "")
    except Exception:
        return []


def _list_monitors_windows() -> list[tuple[int, int, int, int]]:
    if not IS_WINDOWS:
        return []
    monitors: list[tuple[int, int, int, int]] = []
    try:
        import ctypes.wintypes as wt

        class _RECT(ctypes.Structure):
            _fields_ = [
                ("left", wt.LONG),
                ("top", wt.LONG),
                ("right", wt.LONG),
                ("bottom", wt.LONG),
            ]

        class _MONITORINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", wt.DWORD),
                ("rcMonitor", _RECT),
                ("rcWork", _RECT),
                ("dwFlags", wt.DWORD),
            ]

        user32 = ctypes.windll.user32
        monitor_enum_proc = ctypes.WINFUNCTYPE(
            wt.BOOL,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(_RECT),
            ctypes.c_ssize_t,
        )
        user32.EnumDisplayMonitors.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            monitor_enum_proc,
            ctypes.c_ssize_t,
        ]
        user32.EnumDisplayMonitors.restype = wt.BOOL
        user32.GetMonitorInfoW.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_MONITORINFO),
        ]
        user32.GetMonitorInfoW.restype = wt.BOOL

        def _callback(hmonitor: Any, _hdc: Any, _lprect: Any, _lparam: Any) -> int:
            try:
                info = _MONITORINFO()
                info.cbSize = ctypes.sizeof(_MONITORINFO)
                if user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
                    rect = info.rcMonitor
                    width = int(rect.right - rect.left)
                    height = int(rect.bottom - rect.top)
                    if width > 0 and height > 0:
                        monitors.append(
                            (int(rect.left), int(rect.top), width, height)
                        )
            except Exception:
                pass
            return 1

        callback = monitor_enum_proc(_callback)
        user32.EnumDisplayMonitors(None, None, callback, 0)
        _keepalive = callback  # noqa: F841 - keep callback alive during the call
    except Exception:
        return []
    return monitors


def _process_executable_name(kernel32: Any, pid: int) -> str:
    handle: Any = None
    try:
        handle = kernel32.OpenProcess(
            _PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
        )
        if not handle:
            return ""
        buffer = ctypes.create_unicode_buffer(1024)
        size = ctypes.c_ulong(1024)
        if kernel32.QueryFullProcessImageNameW(
            handle, 0, buffer, ctypes.byref(size)
        ):
            return os.path.basename(str(buffer.value)).strip().lower()
    except Exception:
        return ""
    finally:
        if handle:
            try:
                kernel32.CloseHandle(handle)
            except Exception:
                pass
    return ""


def _windows_handle_int(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, int):
        return value
    raw = getattr(value, "value", None)
    try:
        return int(raw) if raw is not None else 0
    except (TypeError, ValueError):
        return 0


def _classify_game_window_title(title: str, is_foreground: bool) -> tuple[bool, bool]:
    """Return (title_matches_game, should_inspect_window).

    WaystoneOracle windows are always ignored. Only windows whose title
    contains "path of exile" are inspected, plus the foreground window (to
    catch a game process using an exotic title). Everything else is skipped
    before any GetWindowRect / OpenProcess call.
    """
    title_lower = str(title or "").strip().lower()
    compact_title = title_lower.replace(" ", "")
    if "waystoneoracle" in compact_title:
        return False, False
    title_match = "path of exile" in title_lower
    return title_match, bool(title_match or is_foreground)


class _CtypesWindowsWindowApi:
    """One-time Win32 ctypes setup reused across monitor polls."""

    def __init__(self) -> None:
        import ctypes.wintypes as wt

        class _RECT(ctypes.Structure):
            _fields_ = [
                ("left", wt.LONG),
                ("top", wt.LONG),
                ("right", wt.LONG),
                ("bottom", wt.LONG),
            ]

        self._wt = wt
        self._RECT = _RECT
        self._user32 = ctypes.windll.user32
        self._kernel32 = ctypes.windll.kernel32
        self._enum_proc = ctypes.WINFUNCTYPE(
            wt.BOOL, ctypes.c_void_p, ctypes.c_ssize_t
        )
        user32 = self._user32
        kernel32 = self._kernel32
        user32.EnumWindows.argtypes = [self._enum_proc, ctypes.c_ssize_t]
        user32.EnumWindows.restype = wt.BOOL
        user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
        user32.IsWindowVisible.restype = wt.BOOL
        user32.IsIconic.argtypes = [ctypes.c_void_p]
        user32.IsIconic.restype = wt.BOOL
        user32.GetWindowTextLengthW.argtypes = [ctypes.c_void_p]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [
            ctypes.c_void_p,
            wt.LPWSTR,
            ctypes.c_int,
        ]
        user32.GetWindowTextW.restype = ctypes.c_int
        user32.GetWindowRect.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_RECT),
        ]
        user32.GetWindowRect.restype = wt.BOOL
        user32.GetWindowThreadProcessId.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(wt.DWORD),
        ]
        user32.GetWindowThreadProcessId.restype = wt.DWORD
        user32.GetForegroundWindow.argtypes = []
        user32.GetForegroundWindow.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.QueryFullProcessImageNameW.argtypes = [
            ctypes.c_void_p,
            wt.DWORD,
            wt.LPWSTR,
            ctypes.POINTER(wt.DWORD),
        ]
        kernel32.QueryFullProcessImageNameW.restype = wt.BOOL
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = wt.BOOL

    def get_foreground_window(self) -> int:
        return _windows_handle_int(self._user32.GetForegroundWindow())

    def enumerate_windows(self, callback: Any) -> None:
        proc = self._enum_proc(callback)
        self._user32.EnumWindows(proc, 0)
        _keepalive = proc  # noqa: F841 - keep callback alive during the call

    def is_window_visible(self, hwnd: Any) -> bool:
        return bool(self._user32.IsWindowVisible(hwnd))

    def is_window_iconic(self, hwnd: Any) -> bool:
        return bool(self._user32.IsIconic(hwnd))

    def get_window_text(self, hwnd: Any) -> str:
        length = int(self._user32.GetWindowTextLengthW(hwnd))
        if length <= 0:
            return ""
        buffer = ctypes.create_unicode_buffer(length + 1)
        if self._user32.GetWindowTextW(hwnd, buffer, length + 1) > 0:
            return str(buffer.value)
        return ""

    def get_window_rect(
        self, hwnd: Any
    ) -> tuple[int, int, int, int] | None:
        rect = self._RECT()
        if not self._user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return None
        width = int(rect.right - rect.left)
        height = int(rect.bottom - rect.top)
        if width <= 0 or height <= 0:
            return None
        return (int(rect.left), int(rect.top), width, height)

    def get_window_pid(self, hwnd: Any) -> int:
        pid = self._wt.DWORD(0)
        self._user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value)

    def process_executable_name(self, pid: int) -> str:
        if int(pid) <= 0:
            return ""
        return _process_executable_name(self._kernel32, int(pid))


_WINDOWS_WINDOW_API: Any = None


def _get_windows_window_api() -> Any:
    global _WINDOWS_WINDOW_API
    if _WINDOWS_WINDOW_API is None:
        _WINDOWS_WINDOW_API = _CtypesWindowsWindowApi()
    return _WINDOWS_WINDOW_API


def _enumerate_game_windows_with_api(
    api: Any,
) -> list[tuple[tuple[int, int, int, int], bool]]:
    strong: list[tuple[tuple[int, int, int, int], bool]] = []
    weak: list[tuple[tuple[int, int, int, int], bool]] = []
    try:
        foreground = _windows_handle_int(api.get_foreground_window())

        def _callback(hwnd: Any, _lparam: Any) -> int:
            try:
                if not hwnd:
                    return 1
                if not api.is_window_visible(hwnd) or api.is_window_iconic(hwnd):
                    return 1
                title = api.get_window_text(hwnd)
                hwnd_int = _windows_handle_int(hwnd)
                is_foreground = hwnd_int != 0 and hwnd_int == foreground
                title_match, should_inspect = _classify_game_window_title(
                    title, is_foreground
                )
                if not should_inspect:
                    return 1
                window_rect = api.get_window_rect(hwnd)
                if window_rect is None:
                    return 1
                exe = api.process_executable_name(api.get_window_pid(hwnd))
                process_match = exe in _GAME_EXECUTABLES
                if not (process_match or title_match):
                    return 1
                if process_match:
                    strong.append((window_rect, is_foreground))
                else:
                    weak.append((window_rect, is_foreground))
            except Exception:
                pass
            return 1

        api.enumerate_windows(_callback)
    except Exception:
        return []
    return strong if strong else weak


def _enumerate_game_windows_windows() -> (
    list[tuple[tuple[int, int, int, int], bool]]
):
    if not IS_WINDOWS:
        return []
    try:
        api = _get_windows_window_api()
        return _enumerate_game_windows_with_api(api)
    except Exception:
        return []


def enumerate_game_windows() -> list[tuple[tuple[int, int, int, int], bool]]:
    """List visible Path of Exile 2 windows as ``(rect, is_foreground)``."""
    if IS_WINDOWS:
        try:
            return _enumerate_game_windows_windows()
        except Exception:
            return []
    return []


def list_monitors(root: Any = None) -> list[tuple[int, int, int, int]]:
    """Best-effort list of monitor rectangles in physical screen coordinates."""
    result: list[tuple[int, int, int, int]] = []
    try:
        if IS_WINDOWS:
            result = _list_monitors_windows()
        elif IS_LINUX:
            result = _list_monitors_xrandr()
    except Exception:
        result = []
    if result:
        return result
    try:
        if root is not None:
            width = int(root.winfo_screenwidth())
            height = int(root.winfo_screenheight())
            if width > 0 and height > 0:
                return [(0, 0, width, height)]
    except Exception:
        pass
    return [(0, 0, 1280, 800)]


def detect_game_monitor(
    root: Any = None,
    monitors: list[tuple[int, int, int, int]] | None = None,
) -> tuple[int, int, int, int] | None:
    """Return the monitor currently showing Path of Exile 2, if any."""
    try:
        active_monitors = _valid_monitors(
            monitors if monitors is not None else list_monitors(root)
        )
        if not active_monitors:
            return None
        windows = enumerate_game_windows()
        candidates: list[tuple[tuple[int, int, int, int], bool]] = []
        for entry in windows or []:
            try:
                raw_rect, is_foreground = entry
            except Exception:
                continue
            rect = _coerce_rect(raw_rect)
            if rect is None:
                continue
            candidates.append((rect, bool(is_foreground)))
        if not candidates:
            return None
        foreground_rects = [rect for rect, is_fg in candidates if is_fg]
        if foreground_rects:
            return choose_monitor_for_rect(foreground_rects[0], active_monitors)
        best_rect: tuple[int, int, int, int] | None = None
        best_score = (-1, -1)
        for rect, _is_fg in candidates:
            intersection = max(
                (rect_intersection_area(rect, monitor) for monitor in active_monitors),
                default=0,
            )
            score = (intersection, rect[2] * rect[3])
            if score > best_score:
                best_score = score
                best_rect = rect
        if best_rect is None:
            return None
        return choose_monitor_for_rect(best_rect, active_monitors)
    except Exception:
        return None


class StashOverlayWindow:
    """Click-through transparent grid overlay aligned over the PoE 2 stash tab."""

    HEADER_H = 18  # compact tab strip above the grid (never covers stash cells)
    MONITOR_POLL_MS = 3000
    highlight_cell: tuple[int, int] | None = None

    def __init__(self, root: tk.Tk, stash_cfg: dict[str, Any]) -> None:
        self.root = root
        self.stash_cfg = dict(stash_cfg)
        self.estimates: list[PriceEstimate] = []
        # Stash cell to point at (chained price notes).
        self.highlight_cell: tuple[int, int] | None = None
        self.visible = False
        self.win: tk.Toplevel | None = None
        self.canvas: tk.Canvas | None = None
        self.display_currency = "auto"
        self.divine_to_chaos = 120.0
        self.exalted_to_chaos = 1.0
        self.tabs: list[str] = []
        self.active_tab: str | None = None
        self.sell_threshold = 0.0
        self._font_cache: dict[tuple[int, str], tkfont.Font] = {}
        self._redraw_scheduled = False
        self._redraw_after_id: str | None = None
        self._last_geometry: str | None = None
        self._target_monitor: tuple[int, int, int, int] | None = None
        self._header_h: int | None = None
        self._monitor_after_id: str | None = None

    def _get_font(self, px: int, weight: str = "normal") -> tkfont.Font:
        key = (max(1, abs(int(px))), str(weight))
        font = self._font_cache.get(key)
        if font is None:
            font = tkfont.Font(
                root=self.root, family="Segoe UI", size=-key[0], weight=key[1]
            )
            self._font_cache[key] = font
        return font

    def set_tabs(self, tabs: list[str], active_tab: str | None = None) -> None:
        self.tabs = [str(t).strip() for t in tabs if str(t).strip()]
        self.active_tab = active_tab
        if self.win is not None and self.win.winfo_exists():
            self._apply_geometry()
        if self.visible:
            self.redraw()

    def update_display_preferences(
        self, display_currency: str, divine_to_chaos: float, exalted_to_chaos: float
    ) -> None:
        self.display_currency = display_currency or "auto"
        self.divine_to_chaos = float(divine_to_chaos)
        self.exalted_to_chaos = float(exalted_to_chaos)
        if self.visible:
            self.redraw()

    def set_sell_threshold(self, threshold_chaos: float) -> None:
        """Hide overlay cells whose estimated chaos value is below the threshold.

        A value of 0 (the default) disables filtering and shows every non-gray cell.
        Negative, non-finite, or invalid values fall back to 0.
        """
        try:
            value = float(threshold_chaos)
        except (TypeError, ValueError):
            value = 0.0
        if value != value or value < 0.0:  # NaN or negative
            value = 0.0
        self.sell_threshold = value
        if self.visible:
            self.redraw()

    def _estimate_chaos_value(self, est: PriceEstimate) -> float:
        """Best-effort chaos value for an estimate, evaluated at current rates."""
        currency = est.currency or "chaos"
        for amount in (est.market_price, est.quick_sell):
            if amount is None:
                continue
            converted = convert_currency_amount(
                float(amount),
                currency,
                "chaos",
                self.divine_to_chaos,
                self.exalted_to_chaos,
            )
            if converted is not None:
                return max(0.0, float(converted))
        if est.lower_bound_c is not None:
            try:
                return max(0.0, float(est.lower_bound_c))
            except (TypeError, ValueError):
                pass
        return 0.0

    def _ensure_window(self) -> None:
        if self.win is not None and self.win.winfo_exists():
            return
        win = tk.Toplevel(self.root)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        if IS_WINDOWS:
            win.attributes("-transparentcolor", TRANSPARENT_KEY)
        win.configure(bg=TRANSPARENT_KEY)

        canvas = tk.Canvas(
            win,
            bg=TRANSPARENT_KEY,
            highlightthickness=0,
            bd=0,
        )
        canvas.pack(fill=tk.BOTH, expand=True)

        self.win = win
        self.canvas = canvas
        self._last_geometry = None
        self._apply_geometry()

    def _apply_geometry(self, force: bool = False) -> None:
        if self.win is None or not self.win.winfo_exists():
            return
        try:
            x = int(self.stash_cfg.get("x", 16))
        except (TypeError, ValueError):
            x = 16
        try:
            y = int(self.stash_cfg.get("y", 160))
        except (TypeError, ValueError):
            y = 160
        try:
            w = max(120, int(self.stash_cfg.get("width", 632)))
        except (TypeError, ValueError):
            w = 632
        try:
            h = max(120, int(self.stash_cfg.get("height", 632)))
        except (TypeError, ValueError):
            h = 632
        monitors = list_monitors(getattr(self, "root", None))
        target = detect_game_monitor(getattr(self, "root", None), monitors=monitors)
        target = _coerce_rect(target)
        self._target_monitor = target
        if target is not None:
            x, y, w, h = map_stash_geometry_to_monitor(
                self.stash_cfg, target, monitors=monitors
            )
            local_y = y - int(target[1])
            header_h = clamp_header_offset(self.tabs, max(0, local_y), self.HEADER_H)
            win_y = max(int(target[1]), y - header_h)
        else:
            header_h = clamp_header_offset(self.tabs, y, self.HEADER_H)
            win_y = max(0, y - header_h)
        self._header_h = header_h
        # Grow upward when possible: the grid area stays pixel-aligned with the stash.
        geom = f"{w}x{h + header_h}+{x}+{win_y}"
        if not force and geom == self._last_geometry:
            return
        self.win.geometry(geom)
        self._last_geometry = geom
        # Style flags / topmost only need reapplying on creation and geometry changes.
        apply_click_through(self.win)
        if IS_LINUX and self.canvas is not None:
            _apply_linux_canvas_shape(self.win, self.canvas)

    def refresh_monitor(self) -> bool:
        """Re-resolve the game monitor and reapply geometry if anything changed."""
        win = getattr(self, "win", None)
        if win is None:
            return False
        try:
            if not win.winfo_exists():
                return False
        except Exception:
            return False
        previous_geometry = getattr(self, "_last_geometry", None)
        previous_target = getattr(self, "_target_monitor", None)
        self._apply_geometry()
        current_geometry = getattr(self, "_last_geometry", None)
        current_target = getattr(self, "_target_monitor", None)
        return (
            current_geometry != previous_geometry
            or current_target != previous_target
        )

    def _cancel_monitor_poll(self) -> None:
        after_id = getattr(self, "_monitor_after_id", None)
        self._monitor_after_id = None
        if after_id is None:
            return
        root = getattr(self, "root", None)
        if root is None:
            return
        try:
            root.after_cancel(after_id)
        except Exception:
            pass

    def _schedule_monitor_poll(self) -> None:
        if not getattr(self, "visible", False):
            return
        root = getattr(self, "root", None)
        if root is None:
            return
        try:
            self._monitor_after_id = root.after(
                self.MONITOR_POLL_MS, self._poll_monitor_change
            )
        except Exception:
            self._monitor_after_id = None

    def _poll_monitor_change(self) -> None:
        self._monitor_after_id = None
        if not getattr(self, "visible", False):
            return
        try:
            self.refresh_monitor()
        except Exception:
            pass
        win = getattr(self, "win", None)
        if win is None:
            return
        try:
            exists = bool(win.winfo_exists())
        except Exception:
            exists = False
        if exists and getattr(self, "visible", False):
            self._schedule_monitor_poll()

    def update_config(self, stash_cfg: dict[str, Any]) -> None:
        self.stash_cfg = dict(stash_cfg)
        if self.win is not None and self.win.winfo_exists():
            self._apply_geometry()
            if self.visible:
                self.redraw()

    def set_highlight(self, cell: tuple[int, int] | None) -> None:
        self.highlight_cell = cell
        if self.visible:
            self.redraw()

    def set_estimates(self, estimates: list[PriceEstimate]) -> None:
        self.estimates = list(estimates)
        if self.visible:
            self.redraw()

    def show(self) -> None:
        self._ensure_window()
        self.visible = True
        if self.win is not None:
            self.win.deiconify()
            try:
                self.win.update_idletasks()
            except Exception:
                pass
            self._apply_geometry(force=True)
            apply_click_through(self.win)
            self._cancel_scheduled_redraw()
            self._redraw_now()
            if IS_LINUX and self.canvas is not None:
                # The toplevel wrapper is mapped now: reapply to its real XID.
                apply_click_through(self.win)
                _apply_linux_canvas_shape(self.win, self.canvas)
            self._cancel_monitor_poll()
            self._schedule_monitor_poll()

    def hide(self) -> None:
        self.visible = False
        self._cancel_scheduled_redraw()
        self._cancel_monitor_poll()
        if self.win is not None and self.win.winfo_exists():
            self.win.withdraw()

    def toggle(self) -> bool:
        if self.visible:
            self.hide()
        else:
            self.show()
        return self.visible

    def _rounded_rect(
        self,
        x0: float,
        y0: float,
        x1: float,
        y1: float,
        r: float,
        **kwargs: Any,
    ) -> int:
        # Tk polygons default to a BLACK fill when fill is omitted; outline-only
        # shapes (cell frames, halo, outer boundary) must explicitly fill="".
        kwargs.setdefault("fill", "")
        return self.canvas.create_polygon(
            _rounded_rect_points(x0, y0, x1, y1, r),
            smooth=True,
            splinesteps=12,
            **kwargs,
        )

    def _draw_header(self, w: int, header_h: int) -> None:
        c = self.canvas
        c.create_rectangle(0, 0, w - 1, header_h - 1, fill="#0B1220", outline="#1E293B", width=1)
        font_active = self._get_font(10, "bold")
        font_idle = self._get_font(10, "normal")

        def measure(text: str, is_active: bool) -> float:
            return float((font_active if is_active else font_idle).measure(text))

        font_legend = self._get_font(9, "normal")
        legend_pad = 6.0
        threshold_suffix = (
            f"≥{format_amount(self.sell_threshold)}c"
            if self.sell_threshold > 0.0
            else ""
        )
        base_legend = "Or ≥20c · pointillés = peu fiable"
        legend_candidates = (
            [f"{threshold_suffix} · {base_legend}", threshold_suffix]
            if threshold_suffix
            else [base_legend]
        )
        legend_text = ""
        legend_w = 0.0
        for candidate in legend_candidates:
            cand_w = float(font_legend.measure(candidate)) + 2.0 * legend_pad
            # Reserve space for the legend only when a usable tab strip still fits.
            if float(w - 8) - cand_w - 6.0 >= 48.0:
                legend_text = candidate
                legend_w = cand_w
                break

        pills_avail = float(w - 8) - (legend_w + 6.0 if legend_text else 0.0)
        pills = layout_tab_pills(
            self.tabs,
            self.active_tab,
            max(0.0, pills_avail),
            measure,
            pad=7.0,
            gap=4.0,
        )
        x = 4.0
        y0 = 2.0
        y1 = float(header_h) - 2.0
        for label, is_active, _is_overflow, pill_w in pills:
            x1 = x + pill_w
            if is_active:
                c.create_rectangle(x, y0, x1, y1, fill="#F59E0B", outline="")
                c.create_text(
                    (x + x1) / 2.0,
                    (y0 + y1) / 2.0,
                    text=label,
                    fill="#111827",
                    font=font_active,
                )
            else:
                c.create_rectangle(x, y0, x1, y1, fill="#1E293B", outline="#334155", width=1)
                c.create_text(
                    (x + x1) / 2.0,
                    (y0 + y1) / 2.0,
                    text=label,
                    fill="#CBD5E1",
                    font=font_idle,
                )
            x = x1 + 4.0

        if legend_text:
            lx0 = float(w) - 4.0 - legend_w
            c.create_rectangle(
                lx0, y0, float(w) - 4.0, y1,
                fill="#1E293B", outline="#334155", width=1,
            )
            c.create_text(
                lx0 + legend_w / 2.0,
                (y0 + y1) / 2.0,
                text=legend_text,
                fill="#94A3B8",
                font=font_legend,
            )

    def redraw(self) -> None:
        """Request a coalesced redraw (no-op while hidden or already scheduled)."""
        if not self.visible:
            return
        if self.canvas is None or self.win is None or not self.win.winfo_exists():
            return
        if self._redraw_scheduled:
            return
        self._redraw_scheduled = True
        try:
            self._redraw_after_id = self.root.after_idle(self._flush_redraw)
        except Exception:
            self._redraw_scheduled = False
            self._redraw_after_id = None

    def _cancel_scheduled_redraw(self) -> None:
        if self._redraw_after_id is not None:
            try:
                self.root.after_cancel(self._redraw_after_id)
            except Exception:
                pass
        self._redraw_after_id = None
        self._redraw_scheduled = False

    def _flush_redraw(self) -> None:
        self._redraw_after_id = None
        self._redraw_scheduled = False
        if not self.visible:
            return
        self._redraw_now()

    def _redraw_now(self) -> None:
        if not self.visible:
            return
        if self.canvas is None or self.win is None or not self.win.winfo_exists():
            return
        c = self.canvas
        c.delete("all")

        grid_type = str(self.stash_cfg.get("grid_type", "24x24"))
        cells = _grid_cells(grid_type)
        w = max(120, int(self.stash_cfg.get("width", 632)))
        h = max(120, int(self.stash_cfg.get("height", 632)))
        cell_w = w / float(cells)
        cell_h = h / float(cells)
        header_h = getattr(self, "_header_h", None)
        if header_h is None:
            header_h = clamp_header_offset(
                self.tabs, int(self.stash_cfg.get("y", 160)), self.HEADER_H
            )
        oy = header_h

        if self.tabs and header_h > 0:
            self._draw_header(w, header_h)

        inset = 1.5 if cells == 24 else 2.0

        if self.highlight_cell is not None:
            hx, hy = self.highlight_cell
            if hx is not None and hy is not None and 0 <= hx < cells and 0 <= hy < cells:
                c.create_rectangle(
                    hx * cell_w, oy + hy * cell_h,
                    (hx + 1) * cell_w, oy + (hy + 1) * cell_h,
                    fill="", outline="#FFFFFF", width=3,
                )

        for est in self.estimates:
            tier = est.price_tier
            if tier == PriceTier.GRAY:
                continue
            if (
                self.sell_threshold > 0.0
                and self._estimate_chaos_value(est) < self.sell_threshold
            ):
                continue
            gx = est.item.x
            gy = est.item.y
            if gx is None or gy is None or gx < 0 or gy < 0 or gx >= cells or gy >= cells:
                continue

            x0 = gx * cell_w + inset
            y0 = oy + gy * cell_h + inset
            x1 = (gx + 1) * cell_w - inset
            y1 = oy + (gy + 1) * cell_h - inset
            color = _OVERLAY_COLORS.get(tier, tier.color_hex)
            draw_price_pill = tier in (PriceTier.GOLD, PriceTier.UNKNOWN)

            if tier == PriceTier.UNKNOWN:
                # Legacy fallback: neutral thin dashed outline, still numeric price.
                c.create_rectangle(
                    x0, y0, x1, y1,
                    fill="", outline=color, width=1.5, dash=(3, 2),
                )
            elif tier == PriceTier.BLUE:
                kwargs: dict[str, Any] = {"fill": "", "outline": color, "width": 1.5}
                if est.unverified:
                    kwargs["dash"] = (3, 2)
                c.create_rectangle(x0, y0, x1, y1, **kwargs)
            elif tier == PriceTier.GREEN:
                kwargs = {"fill": "", "outline": color, "width": 2.0}
                if est.unverified:
                    kwargs["dash"] = (3, 2)
                c.create_rectangle(x0, y0, x1, y1, **kwargs)
            else:
                # GOLD: dark halo + stronger border + measured price pill if it fits.
                c.create_rectangle(
                    x0 - 1.0, y0 - 1.0, x1 + 1.0, y1 + 1.0,
                    fill="", outline="#050912", width=3.5,
                )
                border: dict[str, Any] = {
                    "fill": "", "outline": color, "width": 2.5,
                }
                if est.unverified:
                    border["dash"] = (4, 2)
                c.create_rectangle(x0, y0, x1, y1, **border)

            if draw_price_pill:
                price_txt = display_price_or_fallback(
                    est, self.display_currency, self.divine_to_chaos, self.exalted_to_chaos
                )
                if (
                    estimate_is_low_confidence(est)
                    and price_txt
                    and not price_txt.endswith("?")
                ):
                    price_txt += "?"
                if price_txt and price_txt != "?":
                    inner_w = max(1.0, cell_w - 2.0 * inset - 2.0)
                    inner_h = max(1.0, cell_h - 2.0 * inset - 2.0)
                    fitted = fit_price_pill(
                        price_txt,
                        lambda px, txt=price_txt: float(self._get_font(px, "bold").measure(txt)),
                        inner_w,
                        inner_h,
                    )
                    if fitted is not None:
                        pill_w, pill_h, px = fitted
                        font = self._get_font(px, "bold")
                        cx = (x0 + x1) / 2.0
                        cy = (y0 + y1) / 2.0
                        c.create_rectangle(
                            cx - pill_w / 2.0,
                            cy - pill_h / 2.0,
                            cx + pill_w / 2.0,
                            cy + pill_h / 2.0,
                            fill="#0B1220",
                            outline=color,
                            width=1,
                        )
                        c.create_text(
                            cx,
                            cy,
                            text=price_txt,
                            fill="#FDE68A",
                            font=font,
                        )
        _apply_linux_canvas_shape(self.win, self.canvas)

    def destroy(self) -> None:
        self._cancel_scheduled_redraw()
        self._cancel_monitor_poll()
        if self.win is not None and self.win.winfo_exists():
            self.win.destroy()
        self.win = None
        self.canvas = None
        self._last_geometry = None
        self._target_monitor = None
        self._header_h = None
        self._font_cache.clear()


class CalibrationWindow:
    """Interactive draggable/resizable grid calibrator (12x12 or 24x24) over the PoE 2 stash."""

    MIN_SIZE = 200

    def __init__(
        self,
        root: tk.Tk,
        stash_cfg: dict[str, Any],
        on_save: Callable[[dict[str, Any]], None],
    ) -> None:
        self.on_save = on_save
        raw_grid = str(stash_cfg.get("grid_type", "24x24")).strip()
        self.grid_type = "24x24" if raw_grid == "24x24" else "12x12"

        self.win = tk.Toplevel(root)
        self.win.title("Calibrer le stash — alignez les bords sur l'intérieur du coffre")
        self.win.attributes("-topmost", True)
        self.win.attributes("-alpha", 0.58)
        self.win.configure(bg="#0F172A")

        x = int(stash_cfg.get("x", 16))
        y = int(stash_cfg.get("y", 160))
        w = max(self.MIN_SIZE, int(stash_cfg.get("width", 632)))
        h = max(self.MIN_SIZE, int(stash_cfg.get("height", 632)))
        try:
            monitors = list_monitors(root)
            target = detect_game_monitor(root, monitors=monitors)
            if target is not None:
                mapped_x, mapped_y, _mw, _mh = map_stash_geometry_to_monitor(
                    stash_cfg, target, monitors=monitors
                )
                x, y = mapped_x, mapped_y
        except Exception:
            pass
        self.win.minsize(self.MIN_SIZE, self.MIN_SIZE)
        self.win.geometry(f"{w}x{h}+{x}+{y}")

        # No border/highlight on the canvas: its root coordinates and drawing origin
        # must match exactly so saved stash coordinates align with the overlay grid.
        self.canvas = tk.Canvas(self.win, bg="#0F172A", highlightthickness=0, bd=0)
        self.canvas.pack(fill=tk.BOTH, expand=True)

        # Compact controls anchored to the bottom edge so the grid center stays visible.
        bar = tk.Frame(
            self.win, bg="#1E293B", padx=8, pady=4,
            highlightthickness=1, highlightbackground="#334155",
        )
        bar.place(relx=0.5, rely=1.0, anchor=tk.S, y=-8)

        tk.Label(
            bar,
            text=f"Grille {self.grid_type} — alignez sur le coffre",
            bg="#1E293B",
            fg="#F8FAFC",
            font=("Segoe UI", -10, "bold"),
        ).pack()

        btns = tk.Frame(bar, bg="#1E293B")
        btns.pack(pady=(2, 0))
        tk.Button(
            btns,
            text="Enregistrer",
            bg="#22C55E",
            fg="#052E16",
            font=("Segoe UI", -10, "bold"),
            relief=tk.FLAT,
            padx=8,
            pady=1,
            command=self._save,
        ).pack(side=tk.LEFT, padx=3)
        tk.Button(
            btns,
            text="Annuler",
            bg="#475569",
            fg="#FFFFFF",
            font=("Segoe UI", -10),
            relief=tk.FLAT,
            padx=8,
            pady=1,
            command=self.win.destroy,
        ).pack(side=tk.LEFT, padx=3)

        self.canvas.bind("<Configure>", lambda _e: self._draw_grid())
        self._draw_grid()

    def _draw_grid(self) -> None:
        self.canvas.delete("all")
        w = self.canvas.winfo_width()
        h = self.canvas.winfo_height()
        if w < 20 or h < 20:
            return
        # Amber outline drawn inside the canvas and excluded from saved geometry.
        self.canvas.create_rectangle(1, 1, w - 2, h - 2, fill="", outline="#F59E0B", width=2)
        cells = _grid_cells(self.grid_type)
        for i in range(1, cells):
            gx = i * w / float(cells)
            gy = i * h / float(cells)
            self.canvas.create_line(gx, 0, gx, h, fill="#38BDF8", width=1)
            self.canvas.create_line(0, gy, w, gy, fill="#38BDF8", width=1)

    def _save(self) -> None:
        self.win.update_idletasks()
        cfg = calibration_save_payload(
            self.grid_type,
            self.canvas.winfo_rootx(),
            self.canvas.winfo_rooty(),
            self.canvas.winfo_width(),
            self.canvas.winfo_height(),
        )
        self.on_save(cfg)
        self.win.destroy()


class ClipboardToastWindow:
    """Discreet floating toast shown when a Waystone is copied via Ctrl+C."""

    def __init__(
        self,
        root: tk.Tk,
        position: tuple[int, int] | None = None,
        on_position_change: Callable[[int, int], None] | None = None,
        on_position_reset: Callable[[], None] | None = None,
    ) -> None:
        self.root = root
        self.win: tk.Toplevel | None = None
        self._outer: tk.Frame | None = None
        self._body: tk.Frame | None = None
        self._after_id: str | None = None
        self.current_mode = "idle"
        self.last_message = ""
        self.display_currency = "auto"
        self.divine_to_chaos = 120.0
        self.exalted_to_chaos = 1.0
        self.position: tuple[int, int] | None = None
        self.on_position_change = on_position_change
        self.on_position_reset = on_position_reset
        self._current_xy: tuple[int, int] | None = None
        self._drag_state: dict[str, Any] | None = None
        self._last_min_width = 0
        if position is not None:
            try:
                px, py = position
                if not isinstance(px, bool) and not isinstance(py, bool):
                    self.position = (int(px), int(py))
            except (TypeError, ValueError, OverflowError):
                self.position = None

    def update_display_preferences(
        self, display_currency: str, divine_to_chaos: float, exalted_to_chaos: float
    ) -> None:
        self.display_currency = display_currency or "auto"
        self.divine_to_chaos = float(divine_to_chaos)
        self.exalted_to_chaos = float(exalted_to_chaos)

    def _ensure_window(self) -> None:
        if self.win is not None and self.win.winfo_exists():
            return
        win = tk.Toplevel(self.root)
        win.withdraw()
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.configure(bg="#111827")
        outer = tk.Frame(
            win, bg="#111827", highlightthickness=2, padx=10, pady=8,
            highlightbackground="#334155",
        )
        outer.pack(fill=tk.BOTH, expand=True)
        body = tk.Frame(outer, bg="#111827")
        body.pack(fill=tk.BOTH, expand=True)
        self.win = win
        self._outer = outer
        self._body = body
        apply_no_activate(win)
        for widget in (win, outer, body):
            self._bind_drag_events(widget)

    # ------------------------------------------------------------------
    # Toast dragging / position persistence
    # ------------------------------------------------------------------

    @staticmethod
    def _is_button_widget(widget: Any) -> bool:
        try:
            return isinstance(widget, tk.Button)
        except Exception:
            return False

    def _bind_drag_events(self, widget: tk.Misc) -> None:
        if self._is_button_widget(widget):
            return
        try:
            widget.bind("<ButtonPress-1>", self._on_drag_start, add="+")
            widget.bind("<B1-Motion>", self._on_drag_motion, add="+")
            widget.bind("<ButtonRelease-1>", self._on_drag_end, add="+")
            widget.bind("<Double-Button-1>", self._on_double_click, add="+")
        except Exception:
            pass

    def _bind_drag_descendants(self, widget: tk.Misc) -> None:
        for child in widget.winfo_children():
            if self._is_button_widget(child):
                continue
            self._bind_drag_events(child)
            self._bind_drag_descendants(child)

    def _event_pointer(self, event: Any) -> tuple[int, int] | None:
        x_root = getattr(event, "x_root", None)
        y_root = getattr(event, "y_root", None)
        if isinstance(x_root, int) and isinstance(y_root, int):
            return x_root, y_root
        win = self.win
        if win is None:
            return None
        try:
            return int(win.winfo_pointerx()), int(win.winfo_pointery())
        except Exception:
            return None

    def _on_drag_start(self, event: Any) -> None:
        if self._is_button_widget(getattr(event, "widget", None)):
            return
        win = self.win
        if win is None or not win.winfo_exists():
            return
        pointer = self._event_pointer(event)
        if pointer is None:
            return
        if self._current_xy is not None:
            start_pos = self._current_xy
        else:
            try:
                start_pos = (int(win.winfo_rootx()), int(win.winfo_rooty()))
            except Exception:
                return
        self._drag_state = {
            "start_pos": start_pos,
            "start_pointer": pointer,
            "moved": False,
        }

    def _on_drag_motion(self, event: Any) -> None:
        state = self._drag_state
        win = self.win
        if state is None or win is None or not win.winfo_exists():
            return
        pointer = self._event_pointer(event)
        if pointer is None:
            return
        try:
            sw = win.winfo_screenwidth()
            sh = win.winfo_screenheight()
            ww = win.winfo_width()
            wh = win.winfo_height()
        except Exception:
            return
        if ww <= 1 or wh <= 1:
            try:
                ww, wh = win.winfo_reqwidth(), win.winfo_reqheight()
            except Exception:
                return
        new_x, new_y = compute_drag_position(
            state["start_pos"], state["start_pointer"], pointer,
            ww, wh, sw, sh,
        )
        state["moved"] = (new_x, new_y) != tuple(state["start_pos"])
        if self._current_xy == (new_x, new_y):
            return
        try:
            win.geometry(f"+{new_x}+{new_y}")
            self._current_xy = (new_x, new_y)
        except Exception:
            pass

    def _on_drag_end(self, event: Any = None) -> None:
        state = self._drag_state
        self._drag_state = None
        if state is None or not state.get("moved"):
            return
        pos = self._current_xy
        if pos is None:
            return
        self.position = (int(pos[0]), int(pos[1]))
        callback = self.on_position_change
        if callback is not None:
            try:
                callback(int(pos[0]), int(pos[1]))
            except Exception:
                pass

    def _on_double_click(self, event: Any = None) -> str:
        if self._is_button_widget(getattr(event, "widget", None)):
            return "break"
        self.reset_position()
        return "break"

    def _reposition_window(self) -> None:
        win = self.win
        if win is None or not win.winfo_exists():
            return
        try:
            win.update_idletasks()
            sw = win.winfo_screenwidth()
            sh = win.winfo_screenheight()
            ww, wh, x, y = compute_toast_geometry(
                win.winfo_reqwidth(),
                win.winfo_reqheight(),
                sw,
                sh,
                min_width=self._last_min_width,
            )
            if self.position is not None:
                x, y = clamp_toast_position(
                    self.position[0], self.position[1], ww, wh, sw, sh
                )
            win.geometry(f"{ww}x{wh}+{x}+{y}")
            self._current_xy = (x, y)
        except Exception:
            pass

    def reset_position(self) -> None:
        """Return the toast to its default bottom-right position."""
        self.position = None
        self._drag_state = None
        self._reposition_window()
        callback = self.on_position_reset
        if callback is not None:
            try:
                callback()
            except Exception:
                pass

    def set_position(self, x: int, y: int) -> None:
        """Programmatically set a custom toast position (clamped when shown)."""
        if isinstance(x, bool) or isinstance(y, bool):
            return
        try:
            self.position = (int(x), int(y))
        except (TypeError, ValueError, OverflowError):
            return
        self._drag_state = None
        self._reposition_window()

    def _cancel_hide_timer(self) -> None:
        if self._after_id is not None:
            try:
                if self.win is not None and self.win.winfo_exists():
                    self.win.after_cancel(self._after_id)
            except Exception:
                pass
        self._after_id = None

    def _clear_body(self) -> None:
        if self._body is None:
            return
        for child in self._body.winfo_children():
            child.destroy()

    def _finalize_show(self, duration_ms: int, min_width: int = 0) -> None:
        """Position the toast (saved or bottom-right), show without focus, auto-hide."""
        win = self.win
        if win is None:
            return
        self._last_min_width = min_width
        self._drag_state = None
        self._reposition_window()
        if self._body is not None:
            self._bind_drag_descendants(self._body)
        apply_no_activate(win)
        win.deiconify()
        try:
            self._after_id = win.after(max(1000, int(duration_ms)), self.hide)
        except Exception:
            self._after_id = None

    def _make_close_button(self, parent: tk.Misc) -> tk.Button:
        return tk.Button(
            parent,
            text="✕",
            bg="#1F2937",
            fg="#CBD5E1",
            activebackground="#374151",
            activeforeground="#F8FAFC",
            relief=tk.FLAT,
            bd=0,
            font=("Segoe UI", -10, "bold"),
            padx=6,
            pady=1,
            command=self.hide,
        )

    def show_loading(
        self,
        item: Any,
        message: str = "Vérification live en cours…",
        duration_ms: int = 20000,
    ) -> None:
        """Show immediate neutral feedback while the live Ctrl+C check runs."""
        if not hasattr(item, "tier") and hasattr(item, "item"):
            item = item.item
        self._ensure_window()
        win = self.win
        if win is None or self._outer is None or self._body is None:
            return
        self._cancel_hide_timer()
        self._clear_body()
        self.current_mode = "loading"
        self.last_message = str(message)

        card_bg = "#111827"
        accent = "#38BDF8"
        outer = self._outer
        body = self._body
        outer.configure(highlightbackground="#475569", highlightcolor=accent)

        top = tk.Frame(body, bg=card_bg)
        top.pack(fill=tk.X)
        tk.Label(
            top,
            text="Vérification live…",
            bg=card_bg,
            fg=accent,
            font=("Segoe UI", -14, "bold"),
        ).pack(side=tk.LEFT)
        self._make_close_button(top).pack(side=tk.RIGHT, anchor=tk.N)

        tier = getattr(item, "tier", "?")
        stats = getattr(item, "stats", None)
        try:
            stats_txt = stats.short_summary() if stats is not None else ""
        except Exception:
            stats_txt = ""
        corr_txt = "Corrompu" if getattr(item, "corrupted", False) else "Non corrompu"
        revives = getattr(item, "revives", None)
        rev_txt = f"Revives {revives}" if revives is not None else "Revives ?"
        item_line = f"T{tier} · {corr_txt} · {rev_txt}"
        if stats_txt:
            item_line += f" · {stats_txt}"
        tk.Label(
            body,
            text=item_line,
            bg=card_bg,
            fg="#E2E8F0",
            font=("Segoe UI", -10, "bold"),
            anchor="w",
            justify=tk.LEFT,
            wraplength=340,
        ).pack(fill=tk.X, pady=(3, 0))
        tk.Label(
            body,
            text=str(message),
            bg=card_bg,
            fg="#F8FAFC",
            font=("Segoe UI", -10),
            anchor="w",
            justify=tk.LEFT,
            wraplength=340,
        ).pack(fill=tk.X, pady=(4, 0))
        self._finalize_show(duration_ms)

    def show_error(
        self,
        message: str,
        duration_ms: int = 8000,
        title: str = "Échec de la vérification live",
    ) -> None:
        """Show a readable red/amber error toast (e.g. all ISP routes unavailable)."""
        self._ensure_window()
        win = self.win
        if win is None or self._outer is None or self._body is None:
            return
        self._cancel_hide_timer()
        self._clear_body()
        self.current_mode = "error"
        self.last_message = str(message)

        card_bg = "#111827"
        border = "#EF4444"
        outer = self._outer
        body = self._body
        outer.configure(highlightbackground=border, highlightcolor=border)

        top = tk.Frame(body, bg=card_bg)
        top.pack(fill=tk.X)
        tk.Label(
            top,
            text=title,
            bg=card_bg,
            fg="#F87171",
            font=("Segoe UI", -12, "bold"),
        ).pack(side=tk.LEFT)
        self._make_close_button(top).pack(side=tk.RIGHT, anchor=tk.N)

        tk.Label(
            body,
            text=str(message),
            bg=card_bg,
            fg="#FEE2E2",
            font=("Segoe UI", -10),
            anchor="w",
            justify=tk.LEFT,
            wraplength=360,
        ).pack(fill=tk.X, pady=(4, 0))
        self._finalize_show(duration_ms)

    def show_notice(
        self,
        title: str,
        lines: list[str],
        duration_ms: int = 12000,
        color: str = "#38BDF8",
        url: str | None = None,
        url_label: str = "Ouvrir le salon Discord ↗",
    ) -> None:
        """Show a neutral notification toast (e.g. Discord T15 deal alert)."""
        self._ensure_window()
        win = self.win
        if win is None or self._outer is None or self._body is None:
            return
        self._cancel_hide_timer()
        self._clear_body()
        self.current_mode = "notice"
        title_text = str(title)
        self.last_message = title_text

        card_bg = "#111827"
        accent = str(color).strip() if isinstance(color, str) and color.strip() else "#38BDF8"
        outer = self._outer
        body = self._body
        outer.configure(highlightbackground=accent, highlightcolor=accent)

        top = tk.Frame(body, bg=card_bg)
        top.pack(fill=tk.X)
        tk.Label(
            top,
            text=title_text,
            bg=card_bg,
            fg=accent,
            font=("Segoe UI", -13, "bold"),
            anchor="w",
            justify=tk.LEFT,
            wraplength=360,
        ).pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._make_close_button(top).pack(side=tk.RIGHT, anchor=tk.N)

        raw_lines = lines if isinstance(lines, (list, tuple)) else [lines]
        for raw_line in raw_lines:
            if raw_line is None:
                continue
            line_text = str(raw_line)
            if not line_text.strip():
                continue
            tk.Label(
                body,
                text=line_text,
                bg=card_bg,
                fg="#E2E8F0",
                font=("Segoe UI", -10),
                anchor="w",
                justify=tk.LEFT,
                wraplength=360,
            ).pack(fill=tk.X, pady=(3, 0))

        url_text = str(url or "").strip()
        if url_text:
            tk.Button(
                body,
                text=str(url_label or "Ouvrir ↗"),
                bg="#1E293B",
                fg="#38BDF8",
                activebackground="#334155",
                activeforeground="#E0F2FE",
                relief=tk.FLAT,
                bd=0,
                cursor="hand2",
                padx=8,
                pady=3,
                font=("Segoe UI", -10, "bold"),
                command=lambda u=url_text: webbrowser.open(u),
            ).pack(anchor="w", pady=(6, 0))

        self._finalize_show(duration_ms, min_width=360)

    def show_estimate(
        self,
        est: PriceEstimate,
        duration_ms: int | None = None,
        route_id: str | None = None,
        elapsed_seconds: float | None = None,
    ) -> None:
        self._ensure_window()
        win = self.win
        if win is None or self._outer is None or self._body is None:
            return
        self._cancel_hide_timer()
        self._clear_body()
        self.current_mode = "estimate"
        self.last_message = ""

        card_bg = "#111827"
        color = est.price_tier.color_hex
        outer = self._outer
        body = self._body
        outer.configure(highlightbackground=color, highlightcolor=color)

        price_txt = display_price_or_fallback(
            est, self.display_currency, self.divine_to_chaos, self.exalted_to_chaos
        )
        if est.price_tier == PriceTier.UNKNOWN:
            tier_txt = _TIER_NAMES_FR.get(PriceTier.UNKNOWN, "Peu fiable")
        else:
            tier_txt = (
                f"{_TIER_NAMES_FR.get(est.price_tier, est.price_tier.value)}"
                f" · {est.price_tier.label}"
            )

        # Top row: hero price, tier chip, close button.
        top = tk.Frame(body, bg=card_bg)
        top.pack(fill=tk.X)
        tk.Label(
            top,
            text=price_txt,
            bg=card_bg,
            fg=color,
            font=("Segoe UI", -20, "bold"),
        ).pack(side=tk.LEFT)
        tk.Label(
            top,
            text=f" {tier_txt} ",
            bg=color,
            fg="#090D16",
            font=("Segoe UI", -10, "bold"),
            padx=5,
            pady=1,
        ).pack(side=tk.LEFT, padx=(8, 0), pady=(8, 0))
        self._make_close_button(top).pack(side=tk.RIGHT, anchor=tk.N)

        # Compact item line: tier, corrupted, revives.
        rev_txt = (
            f"Revives {est.item.revives}"
            if est.item.revives is not None
            else "Revives ?"
        )
        corr_txt = "Corrompu" if est.item.corrupted else "Non corrompu"
        tk.Label(
            body,
            text=f"T{est.item.tier} · {corr_txt} · {rev_txt}",
            bg=card_bg,
            fg="#E2E8F0",
            font=("Segoe UI", -10, "bold"),
            anchor="w",
        ).pack(fill=tk.X, pady=(3, 0))

        route_txt = str(route_id or "").strip()
        if route_txt:
            route_line = f"Vérif live via {route_txt}"
            if elapsed_seconds is not None:
                try:
                    elapsed_val = float(elapsed_seconds)
                except (TypeError, ValueError):
                    elapsed_val = -1.0
                if math.isfinite(elapsed_val) and elapsed_val >= 0.0:
                    route_line += f" · {elapsed_val:.1f}s"
            tk.Label(
                body,
                text=route_line,
                bg=card_bg,
                fg="#38BDF8",
                font=("Segoe UI", -9, "bold"),
                anchor="w",
            ).pack(fill=tk.X, pady=(2, 0))

        confidence = estimate_confidence_level(est)
        low_confidence = confidence == CONFIDENCE_LOW
        if confidence == CONFIDENCE_RELIABLE:
            confidence_note = RELIABLE_CONFIDENCE_NOTE
            confidence_color = "#4ADE80"
        elif confidence == CONFIDENCE_CHECK:
            confidence_note = CHECK_CONFIDENCE_NOTE
            confidence_color = "#FBBF24"
        else:
            confidence_note = LOW_CONFIDENCE_NOTE
            confidence_color = "#FBBF24"
        tk.Label(
            body,
            text=confidence_note,
            bg=card_bg,
            fg=confidence_color,
            font=("Segoe UI", -10, "bold"),
            anchor="w",
            justify=tk.LEFT,
            wraplength=_TOAST_TEXT_WRAP,
        ).pack(fill=tk.X, pady=(2, 0))

        price_range_txt = format_price_range(
            est, self.display_currency, self.divine_to_chaos, self.exalted_to_chaos
        )
        if price_range_txt:
            tk.Label(
                body,
                text=f"Fourchette : {price_range_txt}",
                bg=card_bg,
                fg="#CBD5E1",
                font=("Segoe UI", -9, "bold"),
                anchor="w",
                justify=tk.LEFT,
                wraplength=_TOAST_TEXT_WRAP,
            ).pack(fill=tk.X, pady=(1, 0))

        raw_explanation = getattr(est, "explanation", None)
        try:
            if isinstance(raw_explanation, str):
                explanation_lines = [raw_explanation] if raw_explanation.strip() else []
            elif raw_explanation is None:
                explanation_lines = []
            else:
                explanation_lines = []
                for raw_line in list(raw_explanation):
                    if raw_line is None:
                        continue
                    line = str(raw_line).strip()
                    if line:
                        explanation_lines.append(line)
        except Exception:
            explanation_lines = []
        for line in explanation_lines[:2]:
            tk.Label(
                body,
                text=f"• {line}",
                bg=card_bg,
                fg="#94A3B8",
                font=("Segoe UI", -8),
                anchor="w",
                justify=tk.LEFT,
                wraplength=_TOAST_TEXT_WRAP,
            ).pack(fill=tk.X, pady=(1, 0))

        prefix = _PRICE_BOUND_PREFIX.get(est.price_bound, "")
        suffix = "?" if low_confidence else ""
        if est.price_bound == "upper":
            quick_prefix = "≤"
        elif est.price_bound == "lower":
            quick_prefix = "≥"
        else:
            # "approx" (best-effort estimate) is not a lower bound; keep it
            # prefix-free like the main GUI's quick-sell display.
            quick_prefix = ""
        if est.quick_sell is not None:
            qs = format_converted_amount(
                est.quick_sell,
                est.currency,
                self.display_currency,
                self.divine_to_chaos,
                self.exalted_to_chaos,
                prefix=quick_prefix,
                suffix=suffix,
            )
        else:
            qs = display_price_or_fallback(
                est, self.display_currency, self.divine_to_chaos, self.exalted_to_chaos
            )
        if est.market_price is not None and est.price_tier != PriceTier.UNKNOWN:
            mp = format_converted_amount(
                est.market_price,
                est.currency,
                self.display_currency,
                self.divine_to_chaos,
                self.exalted_to_chaos,
                prefix=prefix,
                suffix=suffix,
            )
        else:
            mp = display_price_or_fallback(
                est, self.display_currency, self.divine_to_chaos, self.exalted_to_chaos
            )
        tk.Label(
            body,
            text=f"À afficher : {qs}   ·   Marché : {mp}",
            bg=card_bg,
            fg="#F8FAFC",
            font=("Segoe UI", -10),
            anchor="w",
        ).pack(fill=tk.X, pady=(3, 0))

        # Always show the first live search results in source order so the user
        # can see where the estimate comes from (and why it may be off).
        raw_live = getattr(est, "live_results", None) or []
        try:
            live_results = list(raw_live)
        except TypeError:
            live_results = []
        raw_comparables = getattr(est, "comparables", None) or []
        try:
            comparables = list(raw_comparables)
        except TypeError:
            comparables = []

        if live_results:
            shown = live_results[:TOAST_RESULT_LIMIT]
            plural = "s" if len(shown) > 1 else ""
            section_title = f"Résultats live ({len(shown)} premier{plural})"
            section_color = "#38BDF8"
            rows = [
                format_live_result_row(rank, listing)
                for rank, listing in enumerate(shown, start=1)
            ]
            empty_message = ""
        elif comparables:
            shown = comparables[:TOAST_RESULT_LIMIT]
            plural = "s" if len(shown) > 1 else ""
            section_title = f"Comparables ({len(shown)} premier{plural})"
            section_color = "#FCD34D"
            rows = [
                format_live_result_row(rank, listing)
                for rank, listing in enumerate(shown, start=1)
            ]
            empty_message = ""
        else:
            section_title = "Résultats live"
            section_color = "#38BDF8"
            rows = []
            empty_message = "Aucune annonce retournée par la recherche live"

        context_line = format_search_context(est)
        results_frame = tk.Frame(body, bg="#0B1220", padx=6, pady=4)
        results_frame.pack(fill=tk.X, pady=(6, 0))
        tk.Label(
            results_frame,
            text=section_title,
            bg="#0B1220",
            fg=section_color,
            font=("Segoe UI", -9, "bold"),
            anchor="w",
            justify=tk.LEFT,
            wraplength=_TOAST_TEXT_WRAP,
        ).pack(fill=tk.X)
        if context_line:
            tk.Label(
                results_frame,
                text=context_line,
                bg="#0B1220",
                fg="#94A3B8",
                font=("Segoe UI", -8),
                anchor="w",
                justify=tk.LEFT,
                wraplength=_TOAST_TEXT_WRAP,
            ).pack(fill=tk.X, pady=(1, 0))
        if rows:
            for line in rows:
                tk.Label(
                    results_frame,
                    text=line,
                    bg="#0B1220",
                    fg="#CBD5E1",
                    font=("Consolas", -9),
                    anchor="w",
                    justify=tk.LEFT,
                    wraplength=_TOAST_TEXT_WRAP,
                ).pack(fill=tk.X)
        elif empty_message:
            tk.Label(
                results_frame,
                text=empty_message,
                bg="#0B1220",
                fg="#94A3B8",
                font=("Segoe UI", -9),
                anchor="w",
                justify=tk.LEFT,
                wraplength=_TOAST_TEXT_WRAP,
            ).pack(fill=tk.X, pady=(2, 0))

        # Real button opening the trade search.
        if est.trade_url:
            url = est.trade_url
            tk.Button(
                body,
                text="Ouvrir la recherche sur trade2 ↗",
                bg="#1E293B",
                fg="#38BDF8",
                activebackground="#334155",
                activeforeground="#E0F2FE",
                relief=tk.FLAT,
                bd=0,
                cursor="hand2",
                padx=8,
                pady=3,
                font=("Segoe UI", -10, "bold"),
                command=lambda u=url: webbrowser.open(u),
            ).pack(anchor="w", pady=(6, 0))

        if duration_ms is None:
            effective_duration = (
                _TOAST_ESTIMATE_AUTO_HIDE_MS
                if live_results
                else _TOAST_DEFAULT_AUTO_HIDE_MS
            )
        else:
            effective_duration = duration_ms
        self._finalize_show(
            effective_duration, min_width=_TOAST_ESTIMATE_MIN_WIDTH
        )

    def hide(self) -> None:
        self._cancel_hide_timer()
        self._drag_state = None
        if self.win is not None and self.win.winfo_exists():
            try:
                self.win.withdraw()
            except Exception:
                pass

    def destroy(self) -> None:
        self._cancel_hide_timer()
        self._drag_state = None
        if self.win is not None and self.win.winfo_exists():
            try:
                self.win.destroy()
            except Exception:
                pass
        self.win = None
        self._outer = None
        self._body = None
        self._current_xy = None


# ---------------------------------------------------------------------------
# Inventory hover-scan overlay: click-through markers drawn at screen coords
# ---------------------------------------------------------------------------

INVENTORY_MARKER_SIZE = 34
INVENTORY_HEADER_H = 20
INVENTORY_CELL_MARKER_INSET = 2.5
INVENTORY_GRID_OUTLINE_COLOR = "#334155"
INVENTORY_GRID_LINE_COLOR = "#1E293B"
INVENTORY_UNVISITED_COLOR = "#475569"
INVENTORY_UNVISITED_DASH = (2, 2)
INVENTORY_UNVISITED_INSET = 1.5
INVENTORY_CELL_DEFAULT_SIZE = 48
INVENTORY_CALIBRATION_MIN_CELL = 16
INVENTORY_CALIBRATION_KEY_STEP = 1
INVENTORY_CALIBRATION_KEY_STEP_LARGE = 10


def inventory_marker_geometry(
    x: float, y: float, size: float = INVENTORY_MARKER_SIZE
) -> tuple[float, float, float, float]:
    """Square marker bounds (x0, y0, x1, y1) centered on a captured cursor pos."""
    half = max(4.0, float(size)) / 2.0
    cx = float(x)
    cy = float(y)
    return cx - half, cy - half, cx + half, cy + half


INVENTORY_CONFIDENCE_STYLES: dict[str, dict[str, Any]] = {
    CONFIDENCE_RELIABLE: {
        "line_style": "solid",
        "dash": None,
        "accent": None,
    },
    CONFIDENCE_CHECK: {
        "line_style": "short_dash",
        "dash": (4, 2),
        "accent": "#FBBF24",
    },
    CONFIDENCE_LOW: {
        "line_style": "long_dash",
        "dash": (2, 3),
        "accent": "#F59E0B",
    },
}


def inventory_marker_price_text(
    est: PriceEstimate,
    display_currency: str = "auto",
    divine_to_chaos: float = 120.0,
    exalted_to_chaos: float = 1.0,
) -> str:
    """Compact price label for an inventory marker, with ``?`` for weak data."""
    text = display_price_or_fallback(
        est, display_currency, divine_to_chaos, exalted_to_chaos
    )
    confidence = estimate_confidence_level(est)
    if (
        confidence != CONFIDENCE_RELIABLE
        and text
        and text != "?"
        and not text.endswith("?")
    ):
        text += "?"
    return text


def inventory_marker_style(
    est: PriceEstimate,
    display_currency: str = "auto",
    divine_to_chaos: float = 120.0,
    exalted_to_chaos: float = 1.0,
) -> dict[str, Any]:
    """Pure visual style description for one scanned-Waystone marker."""
    tier = est.price_tier
    confidence = estimate_confidence_level(est)
    low_confidence = confidence == CONFIDENCE_LOW
    conf_style = INVENTORY_CONFIDENCE_STYLES.get(
        confidence, INVENTORY_CONFIDENCE_STYLES[CONFIDENCE_LOW]
    )
    price_text = inventory_marker_price_text(
        est, display_currency, divine_to_chaos, exalted_to_chaos
    )
    if tier == PriceTier.GOLD:
        width = 3.0
    elif tier == PriceTier.GREEN:
        width = 2.5
    else:
        width = 2.0
    return {
        "tier": tier.value,
        "color": tier.color_hex,
        "confidence": confidence,
        "confidence_level": confidence,
        "line_style": conf_style["line_style"],
        "dash": conf_style["dash"],
        "accent": conf_style["accent"] or tier.color_hex,
        "dashed": conf_style["dash"] is not None,
        "width": width,
        "halo": tier == PriceTier.GOLD,
        "price_text": price_text,
        "show_pill": bool(price_text) and price_text != "?",
        "low_confidence": bool(low_confidence),
    }


def inventory_header_text(
    count: int,
    visited_count: int | None = None,
    total_cells: int = 0,
) -> str:
    """Small header label drawn top-left, e.g. ``Inventaire — 3 scannés``.

    When ``total_cells`` is positive the sweep progress is appended as
    ``· visited/total`` (kept hidden for ``total_cells <= 0``).
    """
    try:
        n = max(0, int(count))
    except (TypeError, ValueError):
        n = 0
    suffix = "scanné" if n <= 1 else "scannés"
    text = f"Inventaire — {n} {suffix}"
    try:
        total = int(total_cells)
    except (TypeError, ValueError):
        total = 0
    if total > 0:
        try:
            visited = max(0, int(visited_count or 0))
        except (TypeError, ValueError):
            visited = 0
        visited = min(visited, total)
        text += f" · {visited}/{total}"
    return text


def parse_inventory_cell_key(key: Any) -> tuple[int, int] | None:
    """Parse a scanner cell key ``cell:col,row`` into ``(col, row)``."""
    raw = str(key or "").strip()
    if not raw.startswith("cell:"):
        return None
    body = raw[5:].strip()
    parts = body.split(",")
    if len(parts) != 2:
        return None
    try:
        col = int(parts[0].strip())
        row = int(parts[1].strip())
    except (TypeError, ValueError):
        return None
    if col < 0 or row < 0:
        return None
    return col, row


class _FallbackInventoryRegion:
    """Minimal region value used only if inventory_scan is unavailable."""

    __slots__ = ("x", "y", "width", "height", "cols", "rows")

    def __init__(
        self, x: int, y: int, width: int, height: int, cols: int = 12, rows: int = 5
    ) -> None:
        self.x = int(x)
        self.y = int(y)
        self.width = int(width)
        self.height = int(height)
        self.cols = int(cols)
        self.rows = int(rows)

    def __repr__(self) -> str:
        return (
            f"InventoryGridRegion(x={self.x}, y={self.y}, width={self.width}, "
            f"height={self.height}, cols={self.cols}, rows={self.rows})"
        )


def _region_field(region: Any, name: str, default: Any = None) -> Any:
    if region is None:
        return default
    if isinstance(region, dict):
        return region.get(name, default)
    return getattr(region, name, default)


def _inventory_int(value: Any, default: int | None = None) -> int | None:
    if value is None:
        return default
    try:
        if isinstance(value, str):
            value = value.strip()
            if not value:
                return default
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return default


def _fallback_normalize_inventory_region(data: Any) -> Any:
    if data is None:
        return None
    if isinstance(data, dict):
        if not data:
            return None
    elif isinstance(data, (tuple, list)):
        if len(data) < 4:
            return None
        values = list(data)
        data = {
            "x": values[0],
            "y": values[1],
            "width": values[2],
            "height": values[3],
            **({"cols": values[4]} if len(values) > 4 else {}),
            **({"rows": values[5]} if len(values) > 5 else {}),
        }
    elif not any(
        hasattr(data, attr) for attr in ("x", "y", "width", "height")
    ):
        return None

    x = _inventory_int(_region_field(data, "x"), None)
    y = _inventory_int(_region_field(data, "y"), None)
    width = _inventory_int(_region_field(data, "width"), None)
    height = _inventory_int(_region_field(data, "height"), None)
    if x is None or y is None or width is None or height is None:
        return None
    if width <= 0 or height <= 0:
        return None
    cols = _inventory_int(_region_field(data, "cols", 12), 12)
    rows = _inventory_int(_region_field(data, "rows", 5), 5)
    cols = max(1, min(64, int(cols if cols is not None else 12)))
    rows = max(1, min(64, int(rows if rows is not None else 5)))

    try:
        from waystone_oracle.inventory_scan import InventoryGridRegion

        return InventoryGridRegion(x, y, width, height, cols, rows)
    except Exception:
        return _FallbackInventoryRegion(x, y, width, height, cols, rows)


def normalize_inventory_overlay_region(data: Any) -> Any:
    """Normalize a region-like value using inventory_scan when available."""
    if data is None:
        return None
    if isinstance(data, dict) and not data:
        return None
    external_result: Any = None
    try:
        from waystone_oracle.inventory_scan import normalize_inventory_region

        if callable(normalize_inventory_region):
            external_result = normalize_inventory_region(data)
    except Exception:
        external_result = None
    if external_result is not None:
        return external_result
    fallback = _fallback_normalize_inventory_region(data)
    if fallback is not None:
        return fallback
    return external_result


def inventory_region_values(region: Any) -> tuple[int, int, int, int, int, int] | None:
    """Return ``(x, y, width, height, cols, rows)`` for a region-like value."""
    if region is None:
        return None
    x = _inventory_int(_region_field(region, "x"), None)
    y = _inventory_int(_region_field(region, "y"), None)
    width = _inventory_int(_region_field(region, "width"), None)
    height = _inventory_int(_region_field(region, "height"), None)
    if x is None or y is None or width is None or height is None:
        return None
    if width <= 0 or height <= 0:
        return None
    cols = _inventory_int(_region_field(region, "cols", 12), 12)
    rows = _inventory_int(_region_field(region, "rows", 5), 5)
    cols = max(1, min(64, int(cols if cols is not None else 12)))
    rows = max(1, min(64, int(rows if rows is not None else 5)))
    return int(x), int(y), int(width), int(height), cols, rows


def inventory_cell_rect(
    region: Any, col: int, row: int, inset: float = 0.0
) -> tuple[float, float, float, float] | None:
    """Exact screen rectangle ``(x0, y0, x1, y1)`` for one inventory cell."""
    values = inventory_region_values(region)
    if values is None:
        return None
    x, y, width, height, cols, rows = values
    c = _inventory_int(col, None)
    r = _inventory_int(row, None)
    if c is None or r is None or c < 0 or r < 0 or c >= cols or r >= rows:
        return None
    try:
        ins = max(0.0, float(inset))
    except (TypeError, ValueError):
        ins = 0.0
    cell_w = float(width) / float(cols)
    cell_h = float(height) / float(rows)
    x0 = float(x) + c * cell_w
    y0 = float(y) + r * cell_h
    x1 = x0 + cell_w
    y1 = y0 + cell_h
    max_ins = max(0.0, (min(cell_w, cell_h) - 2.0) / 2.0)
    ins = min(ins, max_ins)
    return x0 + ins, y0 + ins, x1 - ins, y1 - ins


def inventory_marker_cell_geometry(
    region: Any,
    col: int,
    row: int,
    inset: float = INVENTORY_CELL_MARKER_INSET,
) -> tuple[float, float, float, float] | None:
    """Marker bounds aligned to a calibrated inventory cell."""
    return inventory_cell_rect(region, col, row, inset=inset)


def inventory_pill_candidates(
    inner_h: float,
    *,
    max_px: int = 12,
    min_px: int = 6,
    pad_y: float = 3.0,
) -> tuple[int, ...]:
    """Font pixel candidates derived from the available cell height."""
    try:
        ih = float(inner_h)
        pad = float(pad_y)
        hi = int(max_px)
        lo = int(min_px)
    except (TypeError, ValueError):
        return ()
    if not math.isfinite(ih) or ih <= 0.0:
        return ()
    top = min(hi, int(math.floor(ih - pad)))
    if top < lo:
        return ()
    return tuple(range(top, lo - 1, -1))


def _inventory_estimate_chaos_value(
    est: Any, divine_to_chaos: float, exalted_to_chaos: float
) -> float | None:
    currency = str(getattr(est, "currency", None) or "chaos")
    for attr in ("market_price", "quick_sell"):
        raw = getattr(est, attr, None)
        if raw is None:
            continue
        try:
            amount = float(raw)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(amount):
            continue
        try:
            converted = convert_currency_amount(
                amount, currency, "chaos", divine_to_chaos, exalted_to_chaos
            )
        except Exception:
            converted = None
        if converted is None:
            continue
        try:
            val = float(converted)
        except (TypeError, ValueError):
            continue
        if math.isfinite(val):
            return max(0.0, val)
    return None


def inventory_total_price_text(
    estimates: Any,
    display_currency: str = "auto",
    divine_to_chaos: float = 120.0,
    exalted_to_chaos: float = 1.0,
) -> str:
    """Compact total of all priced inventory markers, or ``""`` when empty."""
    try:
        items = list(estimates or ())
    except TypeError:
        items = []
    total_chaos = 0.0
    seen_price = False
    for est in items:
        if est is None:
            continue
        value = _inventory_estimate_chaos_value(
            est, divine_to_chaos, exalted_to_chaos
        )
        if value is None:
            continue
        total_chaos += value
        seen_price = True
    if not seen_price or total_chaos <= 0.0:
        return ""
    return format_converted_amount(
        total_chaos,
        "chaos",
        display_currency,
        divine_to_chaos,
        exalted_to_chaos,
        prefix="≈",
    )


def _inventory_screen_geometry(root: Any = None) -> tuple[int, int, int, int]:
    """Virtual screen bounds (x, y, width, height), falling back to Tk primary."""
    if IS_WINDOWS:
        try:
            user32 = ctypes.windll.user32
            x = int(user32.GetSystemMetrics(76))  # SM_XVIRTUALSCREEN
            y = int(user32.GetSystemMetrics(77))
            w = int(user32.GetSystemMetrics(78))
            h = int(user32.GetSystemMetrics(79))
            if w > 0 and h > 0:
                return x, y, w, h
        except Exception:
            pass
    try:
        w = int(root.winfo_screenwidth())
        h = int(root.winfo_screenheight())
        if w > 0 and h > 0:
            return 0, 0, w, h
    except Exception:
        pass
    return 0, 0, 1280, 800


class InventoryOverlayWindow:
    """Click-through full-screen overlay marking every hover-scanned Waystone.

    Markers are positioned at the captured screen cursor coordinates and stay
    visible on top of the game inventory without stealing focus or clicks
    (``WS_EX_TRANSPARENT``). All drawing uses the transparent key colour so
    only marker outlines, price pills and the small header are visible.
    """

    HEADER_H = INVENTORY_HEADER_H
    MARKER_SIZE = INVENTORY_MARKER_SIZE

    def __init__(
        self,
        root: tk.Tk,
        *,
        marker_size: int = INVENTORY_MARKER_SIZE,
        screen_geometry_provider: Callable[[], tuple[int, int, int, int]] | None = None,
    ) -> None:
        self.root = root
        self.marker_size = max(16, int(marker_size))
        self.markers: dict[str, dict[str, Any]] = {}
        self.region: Any = None
        self.show_grid = True
        self.progress_visited = 0
        self.progress_total = 0
        self.unvisited_cells: set[tuple[int, int]] = set()
        self.visible = False
        self.win: Any = None
        self.canvas: Any = None
        self.display_currency = "auto"
        self.divine_to_chaos = 120.0
        self.exalted_to_chaos = 1.0
        self._font_cache: dict[tuple[int, str], Any] = {}
        self._redraw_scheduled = False
        self._redraw_after_id: Any = None
        self._idle_timeout_seconds = 0.0
        self._idle_after_id: Any = None
        self._last_geometry: str | None = None
        self._screen_geometry_provider = (
            screen_geometry_provider
            if screen_geometry_provider is not None
            else (lambda: _inventory_screen_geometry(self.root))
        )

    # -- display preferences ----------------------------------------------

    def update_display_preferences(
        self, display_currency: str, divine_to_chaos: float, exalted_to_chaos: float
    ) -> None:
        self.display_currency = display_currency or "auto"
        self.divine_to_chaos = float(divine_to_chaos)
        self.exalted_to_chaos = float(exalted_to_chaos)
        if self.visible:
            self.redraw()

    # -- calibration region / idle auto-hide -------------------------------

    def set_region(self, region_or_dict: Any) -> None:
        """Store a calibrated inventory region for cell-snapped markers/grid."""
        self.region = normalize_inventory_overlay_region(region_or_dict)
        if self.visible:
            self.redraw()

    def set_grid_visible(self, visible: bool) -> None:
        self.show_grid = bool(visible)
        if self.visible:
            self.redraw()

    def set_idle_timeout(self, seconds: float | None) -> None:
        """Auto-hide after ``seconds`` without scan activity (0 disables)."""
        try:
            value = float(seconds) if seconds is not None else 0.0
        except (TypeError, ValueError):
            value = 0.0
        if not math.isfinite(value) or value <= 0.0:
            value = 0.0
        self._idle_timeout_seconds = value
        if value > 0.0 and self.visible:
            self._schedule_idle_hide()
        else:
            self._cancel_idle_hide()

    def is_visible(self) -> bool:
        return bool(self.visible)

    def _cancel_idle_hide(self) -> None:
        aid = getattr(self, "_idle_after_id", None)
        self._idle_after_id = None
        if aid is None:
            return
        cancel = getattr(self.root, "after_cancel", None)
        if not callable(cancel):
            return
        try:
            cancel(aid)
        except Exception:
            pass

    def _schedule_idle_hide(self) -> None:
        self._cancel_idle_hide()
        if not self.visible:
            return
        timeout = float(getattr(self, "_idle_timeout_seconds", 0.0) or 0.0)
        if timeout <= 0.0:
            return
        after = getattr(self.root, "after", None)
        if not callable(after):
            return
        try:
            self._idle_after_id = after(
                max(1, int(round(timeout * 1000.0))), self._on_idle_timeout
            )
        except Exception:
            self._idle_after_id = None

    def _on_idle_timeout(self) -> None:
        self._idle_after_id = None
        if self.visible:
            self.hide()

    def _note_activity(self) -> None:
        if self.visible and float(getattr(self, "_idle_timeout_seconds", 0.0) or 0.0) > 0.0:
            self._schedule_idle_hide()

    # -- marker data -------------------------------------------------------

    @staticmethod
    def _coerce_marker(value: Any) -> dict[str, Any] | None:
        if isinstance(value, dict):
            try:
                x = int(value["x"])
                y = int(value["y"])
                est = value["est"]
            except (KeyError, TypeError, ValueError):
                return None
            return {"x": x, "y": y, "est": est}
        try:
            x, y, est = value[0], value[1], value[2]
            return {"x": int(x), "y": int(y), "est": est}
        except (TypeError, ValueError, IndexError, KeyError):
            return None

    def update_markers(self, mapping: dict[str, Any]) -> None:
        """Replace all markers from ``key -> (x, y, PriceEstimate)``."""
        cleaned: dict[str, dict[str, Any]] = {}
        for key, value in dict(mapping or {}).items():
            marker = self._coerce_marker(value)
            if marker is not None:
                cleaned[str(key)] = marker
        self.markers = cleaned
        if self.visible:
            self.redraw()
            self._note_activity()

    def upsert_marker(self, key: str, x: int, y: int, est: PriceEstimate) -> None:
        """Add or update one marker without touching the others."""
        try:
            px = int(x)
            py = int(y)
        except (TypeError, ValueError):
            px, py = 0, 0
        self.markers[str(key)] = {"x": px, "y": py, "est": est}
        if self.visible:
            self.redraw()
            self._note_activity()

    def set_estimates(self, estimates_by_key: dict[str, PriceEstimate]) -> None:
        """Update marker estimates in place (keys without a marker are ignored)."""
        changed = False
        for key, est in dict(estimates_by_key or {}).items():
            marker = self.markers.get(str(key))
            if marker is None:
                continue
            marker["est"] = est
            changed = True
        if changed and self.visible:
            self.redraw()
            self._note_activity()

    def set_estimate(self, key: str, est: PriceEstimate) -> bool:
        """Update one existing marker estimate; return whether it existed."""
        marker = self.markers.get(str(key))
        if marker is None:
            return False
        marker["est"] = est
        if self.visible:
            self.redraw()
            self._note_activity()
        return True

    def set_progress(self, visited_count: int, total_cells: int) -> None:
        """Show sweep progress ``visited/total`` in the header (0 hides it)."""
        try:
            total = int(total_cells)
        except (TypeError, ValueError):
            total = 0
        try:
            visited = int(visited_count)
        except (TypeError, ValueError):
            visited = 0
        if total <= 0:
            self.progress_visited = 0
            self.progress_total = 0
        else:
            self.progress_total = total
            self.progress_visited = max(0, min(visited, total))
        if self.visible:
            self.redraw()

    def set_unvisited_cells(
        self, cells: Any | None
    ) -> None:
        """Draw subtle faint dashed outlines for cells still to sweep."""
        cleaned: set[tuple[int, int]] = set()
        if cells is not None:
            try:
                iterator = list(cells)
            except TypeError:
                iterator = []
            for cell in iterator:
                try:
                    col = int(cell[0])
                    row = int(cell[1])
                except (TypeError, ValueError, IndexError):
                    continue
                if col < 0 or row < 0:
                    continue
                cleaned.add((col, row))
        self.unvisited_cells = cleaned
        if self.visible:
            self.redraw()

    def clear(self) -> None:
        self.markers.clear()
        self.progress_visited = 0
        self.progress_total = 0
        self.unvisited_cells = set()
        if self.visible:
            self.redraw()

    # -- window lifecycle --------------------------------------------------

    def _get_font(self, px: int, weight: str = "bold") -> Any:
        key = (max(1, abs(int(px))), str(weight))
        font = self._font_cache.get(key)
        if font is None:
            font = tkfont.Font(
                root=self.root, family="Segoe UI", size=-key[0], weight=key[1]
            )
            self._font_cache[key] = font
        return font

    def _ensure_window(self) -> None:
        if self.win is not None and self.win.winfo_exists():
            return
        win = tk.Toplevel(self.root)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        if IS_WINDOWS:
            try:
                win.attributes("-transparentcolor", TRANSPARENT_KEY)
            except tk.TclError:
                pass
        win.configure(bg=TRANSPARENT_KEY)
        try:
            win.attributes("-alpha", 1.0)
        except tk.TclError:
            pass
        canvas = tk.Canvas(
            win,
            bg=TRANSPARENT_KEY,
            highlightthickness=0,
            bd=0,
        )
        canvas.pack(fill=tk.BOTH, expand=True)
        self.win = win
        self.canvas = canvas
        self._last_geometry = None
        self._apply_geometry()

    def _apply_geometry(self) -> None:
        if self.win is None or not self.win.winfo_exists():
            return
        try:
            sx, sy, sw, sh = self._screen_geometry_provider()
            sx, sy = int(sx), int(sy)
            sw, sh = max(200, int(sw)), max(200, int(sh))
        except Exception:
            sx, sy, sw, sh = 0, 0, 1280, 800
        geom = f"{sw}x{sh}{sx:+d}{sy:+d}"
        if geom == self._last_geometry:
            return
        self.win.geometry(geom)
        self._last_geometry = geom
        apply_click_through(self.win)
        if IS_LINUX and self.canvas is not None:
            _apply_linux_canvas_shape(self.win, self.canvas)

    def show(self) -> None:
        self._ensure_window()
        self.visible = True
        if self.win is not None:
            try:
                self.win.deiconify()
                self.win.update_idletasks()
            except Exception:
                pass
            self._apply_geometry()
            apply_click_through(self.win)
            self._cancel_scheduled_redraw()
            self._redraw_now()
            if IS_LINUX and self.canvas is not None:
                # The toplevel wrapper is mapped now: reapply to its real XID.
                apply_click_through(self.win)
                _apply_linux_canvas_shape(self.win, self.canvas)
        self._schedule_idle_hide()

    def hide(self) -> None:
        was_visible = bool(self.visible)
        self.visible = False
        self._cancel_scheduled_redraw()
        self._cancel_idle_hide()
        if was_visible and self.win is not None and self.win.winfo_exists():
            try:
                self.win.withdraw()
            except Exception:
                pass

    # -- coalesced redraw --------------------------------------------------

    def redraw(self) -> None:
        if not self.visible:
            return
        if self.canvas is None or self.win is None or not self.win.winfo_exists():
            return
        if self._redraw_scheduled:
            return
        self._redraw_scheduled = True
        try:
            self._redraw_after_id = self.root.after_idle(self._flush_redraw)
        except Exception:
            self._redraw_scheduled = False
            self._redraw_after_id = None

    def _cancel_scheduled_redraw(self) -> None:
        if self._redraw_after_id is not None:
            try:
                self.root.after_cancel(self._redraw_after_id)
            except Exception:
                pass
        self._redraw_after_id = None
        self._redraw_scheduled = False

    def _flush_redraw(self) -> None:
        self._redraw_after_id = None
        self._redraw_scheduled = False
        if not self.visible:
            return
        self._redraw_now()

    def _canvas_origin(self) -> tuple[int, int]:
        for widget in (self.canvas, self.win):
            if widget is None:
                continue
            try:
                return int(widget.winfo_rootx()), int(widget.winfo_rooty())
            except Exception:
                continue
        return 0, 0

    def _draw_header(self) -> None:
        c = self.canvas
        progress_total = int(getattr(self, "progress_total", 0) or 0)
        progress_visited = int(getattr(self, "progress_visited", 0) or 0)
        text = inventory_header_text(
            len(self.markers),
            progress_visited if progress_total > 0 else None,
            progress_total,
        )
        estimates = [
            marker.get("est")
            for marker in self.markers.values()
            if isinstance(marker, dict) and marker.get("est") is not None
        ]
        total = inventory_total_price_text(
            estimates,
            self.display_currency,
            self.divine_to_chaos,
            self.exalted_to_chaos,
        )
        total_text = f"Total {total}" if total else ""
        font = self._get_font(10, "bold")
        font_total = self._get_font(9, "bold")
        try:
            text_w = float(font.measure(text))
        except Exception:
            text_w = float(len(text)) * 6.0
        total_w = 0.0
        if total_text:
            try:
                total_w = float(font_total.measure(total_text)) + 12.0
            except Exception:
                total_w = float(len(total_text)) * 6.0 + 12.0
        x0, y0 = 8.0, 8.0
        x1 = x0 + max(80.0, text_w + total_w + 16.0)
        y1 = y0 + float(self.HEADER_H)
        c.create_rectangle(
            x0, y0, x1, y1, fill="#0B1220", outline="#334155", width=1
        )
        c.create_text(
            x0 + 8.0,
            (y0 + y1) / 2.0,
            text=text,
            fill="#E2E8F0",
            font=font,
            anchor="w",
        )
        if total_text:
            c.create_text(
                x1 - 8.0,
                (y0 + y1) / 2.0,
                text=total_text,
                fill="#FBBF24",
                font=font_total,
                anchor="e",
            )

    def _draw_region_grid(self, origin_x: int, origin_y: int) -> None:
        if not bool(getattr(self, "show_grid", True)):
            return
        values = inventory_region_values(getattr(self, "region", None))
        if values is None:
            return
        x, y, width, height, cols, rows = values
        x0 = float(x) - origin_x
        y0 = float(y) - origin_y
        x1 = x0 + float(width)
        y1 = y0 + float(height)
        c = self.canvas
        try:
            c.create_rectangle(
                x0, y0, x1, y1,
                fill="",
                outline=INVENTORY_GRID_OUTLINE_COLOR,
                width=1,
            )
            for i in range(1, cols):
                gx = x0 + float(width) * i / float(cols)
                c.create_line(
                    gx, y0, gx, y1, fill=INVENTORY_GRID_LINE_COLOR, width=1
                )
            for j in range(1, rows):
                gy = y0 + float(height) * j / float(rows)
                c.create_line(
                    x0, gy, x1, gy, fill=INVENTORY_GRID_LINE_COLOR, width=1
                )
        except Exception:
            pass

    def _draw_unvisited_cells(self, origin_x: int, origin_y: int) -> None:
        cells = getattr(self, "unvisited_cells", None)
        if not cells:
            return
        region = getattr(self, "region", None)
        if region is None:
            return
        c = self.canvas
        for cell in cells:
            try:
                col, row = int(cell[0]), int(cell[1])
            except (TypeError, ValueError, IndexError):
                continue
            rect = inventory_cell_rect(
                region, col, row, inset=INVENTORY_UNVISITED_INSET
            )
            if rect is None:
                continue
            x0, y0, x1, y1 = rect
            try:
                c.create_rectangle(
                    x0 - origin_x,
                    y0 - origin_y,
                    x1 - origin_x,
                    y1 - origin_y,
                    fill="",
                    outline=INVENTORY_UNVISITED_COLOR,
                    width=1,
                    dash=INVENTORY_UNVISITED_DASH,
                )
            except Exception:
                continue

    def _draw_marker(
        self,
        lx: float,
        ly: float,
        est: PriceEstimate,
        *,
        rect: tuple[float, float, float, float] | None = None,
    ) -> None:
        c = self.canvas
        style = inventory_marker_style(
            est, self.display_currency, self.divine_to_chaos, self.exalted_to_chaos
        )
        color = style["color"]
        if rect is None:
            x0, y0, x1, y1 = inventory_marker_geometry(lx, ly, self.marker_size)
        else:
            x0, y0, x1, y1 = (float(v) for v in rect)
        rect_w = max(1.0, x1 - x0)
        rect_h = max(1.0, y1 - y0)
        if style["halo"]:
            halo_pad = 1.5 if min(rect_w, rect_h) > 8.0 else 0.0
            c.create_rectangle(
                x0 - halo_pad,
                y0 - halo_pad,
                x1 + halo_pad,
                y1 + halo_pad,
                fill="",
                outline="#050912",
                width=4.0 if halo_pad > 0.0 else max(2.0, style["width"]),
            )
        rect_kwargs: dict[str, Any] = {
            "fill": "",
            "outline": color,
            "width": style["width"],
        }
        dash = style.get("dash")
        if dash:
            rect_kwargs["dash"] = tuple(dash)
        c.create_rectangle(x0, y0, x1, y1, **rect_kwargs)

        price_txt = style["price_text"]
        if style["show_pill"] and price_txt:
            # Keep the pill strictly inside the marker/cell rectangle; hide the
            # text entirely when the cell is too small rather than overflow.
            inner_w = max(1.0, rect_w - 4.0)
            inner_h = max(1.0, rect_h - 4.0)
            candidates = inventory_pill_candidates(
                inner_h, max_px=12, min_px=6, pad_y=3.0
            )
            if candidates:
                fitted = fit_price_pill(
                    price_txt,
                    lambda px, txt=price_txt: float(
                        self._get_font(px, "bold").measure(txt)
                    ),
                    inner_w,
                    inner_h,
                    candidates=candidates,
                    pad_x=5.0,
                    pad_y=3.0,
                )
                if fitted is not None:
                    pill_w, pill_h, px = fitted
                    font = self._get_font(px, "bold")
                    cx = (x0 + x1) / 2.0
                    cy = (y0 + y1) / 2.0
                    c.create_rectangle(
                        cx - pill_w / 2.0,
                        cy - pill_h / 2.0,
                        cx + pill_w / 2.0,
                        cy + pill_h / 2.0,
                        fill="#0B1220",
                        outline=color,
                        width=1,
                    )
                    c.create_text(
                        cx,
                        cy,
                        text=price_txt,
                        fill="#FDE68A",
                        font=font,
                    )

    def _redraw_now(self) -> None:
        if not self.visible:
            return
        if self.canvas is None or self.win is None or not self.win.winfo_exists():
            return
        c = self.canvas
        c.delete("all")
        origin_x, origin_y = self._canvas_origin()
        self._draw_region_grid(origin_x, origin_y)
        self._draw_unvisited_cells(origin_x, origin_y)
        self._draw_header()
        region = getattr(self, "region", None)
        for key, marker in self.markers.items():
            est = marker.get("est")
            if est is None:
                continue
            lx = float(marker["x"]) - origin_x
            ly = float(marker["y"]) - origin_y
            rect: tuple[float, float, float, float] | None = None
            if region is not None:
                cell = parse_inventory_cell_key(key)
                if cell is not None:
                    cell_rect = inventory_marker_cell_geometry(
                        region, cell[0], cell[1]
                    )
                    if cell_rect is not None:
                        rx0, ry0, rx1, ry1 = cell_rect
                        rect = (
                            rx0 - origin_x,
                            ry0 - origin_y,
                            rx1 - origin_x,
                            ry1 - origin_y,
                        )
            try:
                self._draw_marker(lx, ly, est, rect=rect)
            except Exception:
                # A single malformed estimate must never break the overlay.
                continue
        _apply_linux_canvas_shape(self.win, self.canvas)

    def destroy(self) -> None:
        self._cancel_scheduled_redraw()
        self._cancel_idle_hide()
        if self.win is not None and self.win.winfo_exists():
            try:
                self.win.destroy()
            except Exception:
                pass
        self.win = None
        self.canvas = None
        self.visible = False
        self._last_geometry = None
        self._font_cache.clear()


# ---------------------------------------------------------------------------
# Inventory grid calibration window (12x5 by default, screen coordinates)
# ---------------------------------------------------------------------------


def inventory_calibration_min_size(
    cols: int = 12,
    rows: int = 5,
    min_cell: int = INVENTORY_CALIBRATION_MIN_CELL,
) -> tuple[int, int]:
    try:
        c = max(1, min(64, int(cols)))
    except (TypeError, ValueError):
        c = 12
    try:
        r = max(1, min(64, int(rows)))
    except (TypeError, ValueError):
        r = 5
    try:
        cell = max(1, int(min_cell))
    except (TypeError, ValueError):
        cell = INVENTORY_CALIBRATION_MIN_CELL
    return c * cell, r * cell


def inventory_calibration_save_payload(
    x: int,
    y: int,
    width: int,
    height: int,
    cols: int = 12,
    rows: int = 5,
) -> dict[str, int]:
    """Saved ``config["inventory_overlay"]`` payload in screen coordinates."""
    def _i(value: Any, default: int) -> int:
        parsed = _inventory_int(value, default)
        return int(default if parsed is None else parsed)

    return {
        "x": _i(x, 0),
        "y": _i(y, 0),
        "width": _i(width, 0),
        "height": _i(height, 0),
        "cols": max(1, min(64, _i(cols, 12))),
        "rows": max(1, min(64, _i(rows, 5))),
    }


def _parse_screen_bounds(
    screen_bounds: Any,
) -> tuple[int, int, int, int] | None:
    if screen_bounds is None:
        return None
    try:
        values = [int(v) for v in screen_bounds]
    except (TypeError, ValueError):
        return None
    if len(values) == 2:
        return 0, 0, max(1, values[0]), max(1, values[1])
    if len(values) >= 4:
        return values[0], values[1], max(1, values[2]), max(1, values[3])
    return None


def clamp_inventory_calibration_geometry(
    x: Any,
    y: Any,
    width: Any,
    height: Any,
    cols: int = 12,
    rows: int = 5,
    screen_bounds: tuple[int, int, int, int] | None = None,
) -> tuple[int, int, int, int]:
    """Clamp inventory calibration rect to its minimum size (and screen)."""
    min_w, min_h = inventory_calibration_min_size(cols, rows)
    xi = _inventory_int(x, 0)
    yi = _inventory_int(y, 0)
    wi = _inventory_int(width, min_w)
    hi = _inventory_int(height, min_h)
    xi = 0 if xi is None else int(xi)
    yi = 0 if yi is None else int(yi)
    wi = min_w if wi is None else max(min_w, int(wi))
    hi = min_h if hi is None else max(min_h, int(hi))
    bounds = _parse_screen_bounds(screen_bounds)
    if bounds is not None:
        sx, sy, sw, sh = bounds
        max_w = max(min_w, sw)
        max_h = max(min_h, sh)
        wi = min(wi, max_w)
        hi = min(hi, max_h)
        xi = max(sx, min(xi, sx + sw - wi))
        yi = max(sy, min(yi, sy + sh - hi))
    return xi, yi, wi, hi


def inventory_calibration_key_geometry(
    x: Any,
    y: Any,
    width: Any,
    height: Any,
    key: Any,
    *,
    shift: bool = False,
    cols: int = 12,
    rows: int = 5,
    screen_bounds: tuple[int, int, int, int] | None = None,
) -> tuple[int, int, int, int]:
    """Apply one arrow-key nudge (Shift = larger step) to a calibration rect."""
    xi = _inventory_int(x, 0)
    yi = _inventory_int(y, 0)
    wi = _inventory_int(width, 0)
    hi = _inventory_int(height, 0)
    xi = 0 if xi is None else int(xi)
    yi = 0 if yi is None else int(yi)
    wi = 0 if wi is None else int(wi)
    hi = 0 if hi is None else int(hi)
    step = (
        INVENTORY_CALIBRATION_KEY_STEP_LARGE
        if bool(shift)
        else INVENTORY_CALIBRATION_KEY_STEP
    )
    name = str(key or "").strip()
    dx = dy = 0
    if name in ("Left", "ArrowLeft"):
        dx = -step
    elif name in ("Right", "ArrowRight"):
        dx = step
    elif name in ("Up", "ArrowUp"):
        dy = -step
    elif name in ("Down", "ArrowDown"):
        dy = step
    else:
        return clamp_inventory_calibration_geometry(
            xi, yi, wi, hi, cols, rows, screen_bounds
        )
    return clamp_inventory_calibration_geometry(
        xi + dx, yi + dy, wi, hi, cols, rows, screen_bounds
    )


class InventoryCalibrationWindow:
    """Full-screen transparent calibrator for the 12x5 inventory grid region."""

    MIN_CELL = INVENTORY_CALIBRATION_MIN_CELL
    DEFAULT_CELL = INVENTORY_CELL_DEFAULT_SIZE
    HANDLE_SIZE = 14
    HANDLE_HIT = 18

    def __init__(
        self,
        root: tk.Tk,
        initial_cfg: dict[str, Any] | None = None,
        on_save: Callable[[dict[str, Any]], None] | None = None,
        cols: int = 12,
        rows: int = 5,
        parent_cfg: dict[str, Any] | None = None,
    ) -> None:
        self.root = root
        self.on_save = on_save
        self._closed = False
        self._drag_mode = ""
        self._drag_offset = (0, 0)

        sx, sy, sw, sh = _inventory_screen_geometry(root)
        try:
            sx, sy = int(sx), int(sy)
            sw, sh = max(1, int(sw)), max(1, int(sh))
        except Exception:
            sx, sy, sw, sh = 0, 0, 1280, 800
        self._screen_x = sx
        self._screen_y = sy
        self._screen_w = sw
        self._screen_h = sh

        cfg: dict[str, Any] = {}
        if isinstance(initial_cfg, dict):
            nested = initial_cfg.get("inventory_overlay")
            if isinstance(nested, dict) and not any(
                k in initial_cfg for k in ("x", "y", "width", "height")
            ):
                cfg = dict(nested)
            else:
                cfg = dict(initial_cfg)
        elif isinstance(parent_cfg, dict):
            nested = parent_cfg.get("inventory_overlay")
            if isinstance(nested, dict):
                cfg = dict(nested)
            elif not any(
                k in parent_cfg for k in ("cols", "rows")
            ) and any(k in parent_cfg for k in ("x", "y", "width", "height")):
                cfg = dict(parent_cfg)

        cfg_cols = _inventory_int(cfg.get("cols"), None)
        cfg_rows = _inventory_int(cfg.get("rows"), None)
        req_cols = _inventory_int(cols, 12)
        req_rows = _inventory_int(rows, 5)
        req_cols = 12 if req_cols is None else int(req_cols)
        req_rows = 5 if req_rows is None else int(req_rows)
        if req_cols == 12 and cfg_cols is not None and cfg_cols > 0:
            req_cols = int(cfg_cols)
        if req_rows == 5 and cfg_rows is not None and cfg_rows > 0:
            req_rows = int(cfg_rows)
        self.cols = max(1, min(64, req_cols))
        self.rows = max(1, min(64, req_rows))

        default_w = self.cols * self.DEFAULT_CELL
        default_h = self.rows * self.DEFAULT_CELL
        w = _inventory_int(cfg.get("width"), default_w)
        h = _inventory_int(cfg.get("height"), default_h)
        w = default_w if (w is None or int(w) <= 0) else int(w)
        h = default_h if (h is None or int(h) <= 0) else int(h)
        bounds = (self._screen_x, self._screen_y, self._screen_w, self._screen_h)
        _cx, _cy, w, h = clamp_inventory_calibration_geometry(
            0, 0, w, h, self.cols, self.rows, bounds
        )

        raw_x = _inventory_int(cfg.get("x"), None)
        raw_y = _inventory_int(cfg.get("y"), None)
        if raw_x is None:
            x = self._screen_x + max(0, (self._screen_w - w) // 2)
        else:
            x = int(raw_x)
        if raw_y is None:
            y = self._screen_y + max(0, (self._screen_h - h) // 2)
        else:
            y = int(raw_y)
        self.x, self.y, self.width, self.height = clamp_inventory_calibration_geometry(
            x, y, w, h, self.cols, self.rows, bounds
        )

        self.win = tk.Toplevel(root)
        try:
            self.win.overrideredirect(True)
        except tk.TclError:
            pass
        self.win.title("Calibrer l'inventaire — alignez la grille sur les cases")
        try:
            self.win.attributes("-topmost", True)
        except tk.TclError:
            pass

        transparent_ok = False
        if IS_WINDOWS:
            try:
                self.win.attributes("-transparentcolor", TRANSPARENT_KEY)
                transparent_ok = True
            except tk.TclError:
                transparent_ok = False
        if transparent_ok:
            self._bg = TRANSPARENT_KEY
            self.win.configure(bg=TRANSPARENT_KEY)
            try:
                self.win.attributes("-alpha", 1.0)
            except tk.TclError:
                pass
        else:
            self._bg = "#0F172A"
            self.win.configure(bg="#0F172A")
            try:
                self.win.attributes("-alpha", 0.45)
            except tk.TclError:
                pass
        self.win.geometry(
            f"{self._screen_w}x{self._screen_h}"
            f"{self._screen_x:+d}{self._screen_y:+d}"
        )

        self.canvas = tk.Canvas(
            self.win, bg=self._bg, highlightthickness=0, bd=0
        )
        self.canvas.pack(fill=tk.BOTH, expand=True)

        self._controls = tk.Frame(
            self.win,
            bg="#1E293B",
            padx=8,
            pady=4,
            highlightthickness=1,
            highlightbackground="#334155",
        )
        tk.Label(
            self._controls,
            text=(
                f"Inventaire {self.cols}x{self.rows} — glissez pour déplacer, "
                "coin bas-droit pour redimensionner"
            ),
            bg="#1E293B",
            fg="#F8FAFC",
            font=("Segoe UI", -10, "bold"),
        ).pack(side=tk.LEFT, padx=(0, 8))
        tk.Button(
            self._controls,
            text="Enregistrer",
            bg="#22C55E",
            fg="#052E16",
            font=("Segoe UI", -10, "bold"),
            relief=tk.FLAT,
            padx=8,
            pady=1,
            command=self._save,
        ).pack(side=tk.LEFT, padx=3)
        tk.Button(
            self._controls,
            text="Annuler",
            bg="#475569",
            fg="#FFFFFF",
            font=("Segoe UI", -10),
            relief=tk.FLAT,
            padx=8,
            pady=1,
            command=self._cancel,
        ).pack(side=tk.LEFT, padx=3)

        self.canvas.bind("<ButtonPress-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.canvas.bind("<Double-Button-1>", self._on_double_click)
        for widget in (self.win, self.canvas):
            widget.bind("<KeyPress>", self._on_key_press)
        try:
            self.win.protocol("WM_DELETE_WINDOW", self._cancel)
        except tk.TclError:
            pass

        self._draw_grid()
        try:
            self.win.update_idletasks()
            self.win.lift()
            self.win.focus_force()
        except Exception:
            pass

    # -- geometry helpers --------------------------------------------------

    def _screen_bounds(self) -> tuple[int, int, int, int]:
        return (self._screen_x, self._screen_y, self._screen_w, self._screen_h)

    def _window_alive(self) -> bool:
        if self._closed or self.win is None:
            return False
        try:
            return bool(self.win.winfo_exists())
        except Exception:
            return False

    def _apply_rect(self, rect: tuple[int, int, int, int]) -> None:
        self.x, self.y, self.width, self.height = (int(v) for v in rect)

    def _position_controls(self) -> None:
        if not hasattr(self, "_controls") or self._controls is None:
            return
        try:
            ctrl_w = max(120, int(self._controls.winfo_reqwidth()))
            ctrl_h = max(26, int(self._controls.winfo_reqheight()))
        except Exception:
            ctrl_w, ctrl_h = 260, 30
        lx = self.x - self._screen_x
        ly = self.y - self._screen_y
        cx = min(max(4, lx), max(4, self._screen_w - ctrl_w - 4))
        cy = ly - ctrl_h - 6
        if cy < 4:
            cy = ly + self.height + 6
        cy = max(4, min(cy, max(4, self._screen_h - ctrl_h - 4)))
        try:
            self._controls.place(x=cx, y=cy)
        except Exception:
            pass

    def _draw_grid(self) -> None:
        if not self._window_alive():
            return
        c = self.canvas
        c.delete("all")
        lx = float(self.x - self._screen_x)
        ly = float(self.y - self._screen_y)
        x1 = lx + float(self.width)
        y1 = ly + float(self.height)
        c.create_rectangle(
            lx, ly, x1, y1,
            fill="",
            outline="#F59E0B",
            width=2,
            tags=("inventory_outline",),
        )
        for i in range(1, self.cols):
            gx = lx + float(self.width) * i / float(self.cols)
            c.create_line(
                gx, ly, gx, y1,
                fill="#38BDF8",
                width=1,
                tags=("inventory_grid",),
            )
        for j in range(1, self.rows):
            gy = ly + float(self.height) * j / float(self.rows)
            c.create_line(
                lx, gy, x1, gy,
                fill="#38BDF8",
                width=1,
                tags=("inventory_grid",),
            )
        hsize = float(self.HANDLE_SIZE)
        c.create_rectangle(
            x1 - hsize, y1 - hsize, x1 - 1.0, y1 - 1.0,
            fill="#F59E0B",
            outline="#FDE68A",
            width=1,
            tags=("inventory_handle",),
        )
        self._position_controls()

    _draw = _draw_grid

    # -- mouse / keyboard interaction -------------------------------------

    def _event_screen_point(self, event: Any) -> tuple[int, int]:
        try:
            ex = int(getattr(event, "x", 0))
            ey = int(getattr(event, "y", 0))
        except (TypeError, ValueError):
            ex, ey = 0, 0
        return self._screen_x + ex, self._screen_y + ey

    def _on_press(self, event: Any) -> str:
        if not self._window_alive():
            return "break"
        sx, sy = self._event_screen_point(event)
        right = self.x + self.width
        bottom = self.y + self.height
        if (
            right - self.HANDLE_HIT <= sx <= right + 4
            and bottom - self.HANDLE_HIT <= sy <= bottom + 4
        ):
            self._drag_mode = "resize"
            self._drag_offset = (0, 0)
        elif self.x <= sx <= right and self.y <= sy <= bottom:
            self._drag_mode = "move"
            self._drag_offset = (sx - self.x, sy - self.y)
        else:
            self._drag_mode = ""
        return "break"

    def _on_drag(self, event: Any) -> str:
        if not self._window_alive() or not self._drag_mode:
            return "break"
        sx, sy = self._event_screen_point(event)
        bounds = self._screen_bounds()
        if self._drag_mode == "move":
            ox, oy = self._drag_offset
            rect = clamp_inventory_calibration_geometry(
                sx - ox, sy - oy, self.width, self.height,
                self.cols, self.rows, bounds,
            )
        elif self._drag_mode == "resize":
            min_w, min_h = inventory_calibration_min_size(self.cols, self.rows)
            max_w = max(min_w, self._screen_x + self._screen_w - self.x)
            max_h = max(min_h, self._screen_y + self._screen_h - self.y)
            nw = max(min_w, min(max_w, sx - self.x))
            nh = max(min_h, min(max_h, sy - self.y))
            rect = clamp_inventory_calibration_geometry(
                self.x, self.y, nw, nh, self.cols, self.rows, bounds
            )
        else:
            return "break"
        if rect != (self.x, self.y, self.width, self.height):
            self._apply_rect(rect)
            self._draw_grid()
        return "break"

    def _on_release(self, _event: Any) -> str:
        self._drag_mode = ""
        return "break"

    def _on_double_click(self, _event: Any) -> str:
        self._save()
        return "break"

    def _on_key_press(self, event: Any) -> str:
        if not self._window_alive():
            return "break"
        keysym = str(getattr(event, "keysym", "") or "")
        if keysym in ("Return", "KP_Enter"):
            self._save()
            return "break"
        if keysym == "Escape":
            self._cancel()
            return "break"
        try:
            state = int(getattr(event, "state", 0) or 0)
        except (TypeError, ValueError):
            state = 0
        shift = bool(state & 0x0001)
        rect = inventory_calibration_key_geometry(
            self.x, self.y, self.width, self.height, keysym,
            shift=shift, cols=self.cols, rows=self.rows,
            screen_bounds=self._screen_bounds(),
        )
        if rect != (self.x, self.y, self.width, self.height):
            self._apply_rect(rect)
            self._draw_grid()
        return "break"

    # -- save / cancel -----------------------------------------------------

    def _close_window(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.win is not None:
            try:
                if self.win.winfo_exists():
                    self.win.destroy()
            except Exception:
                pass

    def _save(self) -> None:
        if not self._window_alive():
            return
        try:
            self.win.update_idletasks()
        except Exception:
            pass
        cfg = inventory_calibration_save_payload(
            self.x, self.y, self.width, self.height, self.cols, self.rows
        )
        callback = self.on_save
        self._close_window()
        if callable(callback):
            callback(cfg)

    def save(self) -> None:
        self._save()

    def _cancel(self) -> None:
        self._close_window()

    def cancel(self) -> None:
        self._cancel()

    def destroy(self) -> None:
        self._close_window()
