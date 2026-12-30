"""Main desktop control panel, comparables inspector, idle anchor warmer, and Ctrl+C listener."""

from __future__ import annotations

import copy
import datetime
import math
import os
import queue
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, scrolledtext, ttk
import traceback
import webbrowser
from dataclasses import replace
from pathlib import Path
from typing import Any

from waystone_oracle import __version__ as APP_VERSION
from waystone_oracle import proxy_setup
from waystone_oracle import updater
from waystone_oracle import ui_theme, whats_new
from waystone_oracle.config import (
    is_windows_startup_enabled,
    load_config,
    save_config,
    set_windows_startup,
)
from waystone_oracle.market_store import MarketStore
from waystone_oracle.models import (
    CURRENCY_UNITS,
    PriceEstimate,
    PriceTier,
    convert_currency_amount,
    format_amount,
)
from waystone_oracle import hotkey as _hotkey
from waystone_oracle.hotkey import CtrlCHotkeyWatcher
from waystone_oracle.inventory_scan import (
    DEFAULT_TICK_MS as INVENTORY_HOVER_TICK_MS,
    InventoryHoverScanner,
    waystone_short_label,
)
try:  # Provided by the scanner grid module; fallback keeps older builds usable.
    from waystone_oracle.inventory_scan import (
        InventoryGridRegion,
        normalize_inventory_region,
    )
except ImportError:  # pragma: no cover - only before scanner grid lands
    from dataclasses import dataclass as _dataclass

    @_dataclass
    class InventoryGridRegion:  # type: ignore[no-redef]
        x: int = 0
        y: int = 0
        width: int = 0
        height: int = 0
        cols: int = 12
        rows: int = 5

    def normalize_inventory_region(data: Any) -> InventoryGridRegion | None:  # type: ignore[misc]
        if not isinstance(data, dict):
            return None
        try:
            x = int(data.get("x", 0))
            y = int(data.get("y", 0))
            width = int(data.get("width", 0))
            height = int(data.get("height", 0))
            cols = int(data.get("cols", 12))
            rows = int(data.get("rows", 5))
        except (TypeError, ValueError):
            return None
        if not (1 <= cols <= 24 and 1 <= rows <= 24):
            return None
        if width <= 0 or height <= 0:
            return None
        if x < 0 or y < 0:
            return None
        return InventoryGridRegion(x=x, y=y, width=width, height=height, cols=cols, rows=rows)

from waystone_oracle.overlay import (
    CalibrationWindow,
    ClipboardToastWindow,
    InventoryOverlayWindow,
    StashOverlayWindow,
    display_price_or_fallback,
    estimate_confidence_level,
    estimate_is_low_confidence,
    toast_position_from_config,
)
try:
    from waystone_oracle.overlay import InventoryCalibrationWindow
except ImportError:  # pragma: no cover - only before overlay calibration lands
    InventoryCalibrationWindow = None  # type: ignore[assignment,misc]
from waystone_oracle.parser import is_waystone_clipboard_text, parse_waystone_clipboard
from waystone_oracle.pricing import WaystonePricer, needs_online_check
from waystone_oracle.rate_limiter import build_egress_pool, limiter_status_rows
from waystone_oracle.scan_snapshot import load_scan_snapshot, save_scan_snapshot
from waystone_oracle.tab_cache import (
    clear_tab_cache,
    get_cached_tab,
    load_tab_cache,
    save_tab_cache,
    update_tab_cache,
)
from waystone_oracle.trade_client import Trade2ApiError, Trade2Client
try:  # Provided by the Discord watcher module; lazy fallback keeps older builds usable.
    from waystone_oracle import discord_watch
except Exception:  # pragma: no cover - only before discord_watch lands
    discord_watch = None
try:  # Local HTTP bridge used by the browser-extension Discord mode (no bot).
    from waystone_oracle import discord_bridge
except Exception:  # pragma: no cover - only before discord_bridge lands
    discord_bridge = None


# ---------------------------------------------------------------------------
# Pure helpers (no Tk / network): formatting, filtering, sorting, totals,
# snapshot and scaling decisions. Kept module-level so they are easy to test.
# ---------------------------------------------------------------------------

FILTER_MODES = (
    "all",
    "GOLD",
    "GREEN",
    "BLUE",
    "GRAY",
    "unverified",
    "hide_gray",
)
SORTABLE_COLUMNS = ("tier_badge", "pos", "ws_tier", "price", "quick", "market", "stats")
SELL_THRESHOLD_OPTIONS: tuple[tuple[str, float], ...] = (
    ("Tout", 0.0),
    ("≥1c", 1.0),
    ("≥10c", 10.0),
    ("≥20c", 20.0),
)
CLIPBOARD_HISTORY_LIMIT = 20
DEFAULT_DISCORD_CHANNEL_URL = (
    "https://discord.com/channels/645607528297922560/1491928227063529542"
)
DISCORD_HISTORY_LIMIT = 20
DISCORD_TEST_DEALS_LIMIT = 5
DISCORD_TOKEN_REQUIRED_TEXT = "Token bot Discord requis pour surveiller le salon"
DISCORD_CHANNEL_REQUIRED_TEXT = "URL / ID du salon Discord requis"
DISCORD_DISABLED_TEXT = "Veille Discord désactivée."
DISCORD_MODE_EXTENSION = "extension"
DISCORD_MODE_BOT = "bot"
DEFAULT_DISCORD_BRIDGE_PORT = 8766
DISCORD_BRIDGE_STATUS_POLL_MS = 2000
DISCORD_EXTENSION_INSTALL_HINT = (
    "Installe l'extension depuis le dossier discord_bridge_extension/, ouvre le "
    "salon dans Discord Web et rafraîchis la page."
)
DISCORD_EXTENSION_WAITING_TEXT = (
    "En attente de l'extension — installe-la, ouvre le salon Discord Web et "
    "rafraîchis la page."
)
DISCORD_EXTENSION_TEST_DISABLED_TEXT = (
    "Active la surveillance Discord pour écouter l'extension."
)
DISCORD_BRIDGE_MODULE_MISSING_TEXT = "Module discord_bridge indisponible."
DISCORD_EXTENSION_RECOMMENDED_LABEL = "Extension navigateur (sans bot — recommandé)"
DISCORD_BOT_MODE_LABEL = "Bot Discord (token)"
MASKED_DISCORD_TOKEN = "••••••"
_DISCORD_TOKEN_PATTERN = re.compile(
    r"(?:Bot\s+)?[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{20,}"
)
CLIPBOARD_FIRST_POLL_MS = 150
CLIPBOARD_POLL_INTERVAL_MS = 200
UI_QUEUE_POLL_MS = 200
AUTOSAVE_OK_TEXT = "Enregistré automatiquement ✓"
AUTOSAVE_ERROR_TEXT = "Échec de l'enregistrement — voir cache/ui_errors.log"
ONBOARDING_DELAY_MS = 400
PRODUCT_NOTE_TEXT = (
    "WaystoneOracle price les Waystones de ton onglet dump avant la vente via Ange "
    "(Merchant's Tab). Aucun suivi de ventes n'est effectué."
)


# ---------------------------------------------------------------------------
# Pure helpers for responsive sizing / wrapping layout (no Tk required)
# ---------------------------------------------------------------------------


def _coerce_finite_int(value: Any, fallback: int) -> int:
    """Best-effort conversion to a finite int; invalid/non-finite -> fallback."""
    if isinstance(value, bool):
        return fallback
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return fallback
    if not math.isfinite(num):
        return fallback
    return int(round(num))


def compute_fitted_window_size(
    screen_w: int,
    screen_h: int,
    desired_w: int,
    desired_h: int,
    *,
    min_w: int = 640,
    min_h: int = 480,
    margin_w: int = 80,
    margin_h: int = 120,
) -> tuple[int, int]:
    """Fit a window size inside the usable screen area.

    The desired size is clamped to ``screen - margin`` (title bar / taskbar
    headroom). It never goes below ``min_w``/``min_h`` unless the screen is
    smaller than that minimum, in which case a safe fallback
    ``max(320, screen - 20/80)`` is used. The result is always positive and
    never exceeds the screen dimensions. Invalid or non-finite inputs fall
    back to a sensible default screen (1280x720) or the minimum size.
    """
    sw = _coerce_finite_int(screen_w, 1280)
    sh = _coerce_finite_int(screen_h, 720)
    if sw <= 0:
        sw = 1280
    if sh <= 0:
        sh = 720
    minw = max(1, _coerce_finite_int(min_w, 640))
    minh = max(1, _coerce_finite_int(min_h, 480))
    mw = max(0, _coerce_finite_int(margin_w, 80))
    mh = max(0, _coerce_finite_int(margin_h, 120))
    dw = _coerce_finite_int(desired_w, 0)
    dh = _coerce_finite_int(desired_h, 0)
    if dw <= 0:
        dw = minw
    if dh <= 0:
        dh = minh

    def _fit(screen: int, desired: int, minimum: int, margin: int, safe_margin: int) -> int:
        avail = screen - margin
        if avail < minimum:
            size = max(320, screen - safe_margin)
        else:
            size = max(minimum, min(desired, avail))
        return max(1, min(int(size), int(screen)))

    width = _fit(sw, dw, minw, mw, 20)
    height = _fit(sh, dh, minh, mh, 80)
    return width, height


def wrap_flow_rows(
    item_widths: list[int], available_width: int, hgap: int = 0
) -> list[list[int]]:
    """Distribute item indices into rows fitting ``available_width``.

    Each index in ``range(len(item_widths))`` appears exactly once, in order.
    An item wider than the available width is kept alone on its row. With an
    empty list, returns ``[]``. With a non-positive available width, all
    indices are returned on a single row (the real FlowFrame reflows once its
    actual width is known).
    """
    if not item_widths:
        return []
    count = len(item_widths)
    gap = max(0, _coerce_finite_int(hgap, 0))
    avail = _coerce_finite_int(available_width, 0)
    if avail <= 0:
        return [list(range(count))]
    rows: list[list[int]] = []
    current: list[int] = []
    current_width = 0
    for idx, raw_width in enumerate(item_widths):
        width = max(0, _coerce_finite_int(raw_width, 0))
        if not current:
            current = [idx]
            current_width = width
            continue
        candidate = current_width + gap + width
        if candidate <= avail:
            current.append(idx)
            current_width = candidate
        else:
            rows.append(current)
            current = [idx]
            current_width = width
    if current:
        rows.append(current)
    return rows


def center_window_on_screen(
    root: Any, win: Any, width: int, height: int
) -> tuple[int, int]:
    """Center ``win`` on the screen and clamp its position to >= 0.

    Returns the computed ``(x, y)``. Also applies ``win.geometry()`` when
    possible. ``root`` (or ``win`` if root is None) is used to query the
    screen size. Safe to call with fake objects in headless tests.
    """
    w = max(1, _coerce_finite_int(width, 640))
    h = max(1, _coerce_finite_int(height, 480))
    probe = root if root is not None else win
    sw = 0
    sh = 0
    try:
        sw = int(probe.winfo_screenwidth())
        sh = int(probe.winfo_screenheight())
    except Exception:
        sw, sh = 0, 0
    if sw <= 0:
        sw = 1280
    if sh <= 0:
        sh = 720
    x = max(0, (sw - w) // 2)
    y = max(0, (sh - h) // 2)
    if win is not None:
        try:
            win.geometry(f"{w}x{h}+{x}+{y}")
        except Exception:
            pass
    return x, y


def _query_screen_size(widget: Any) -> tuple[int, int]:
    """Return ``(screen_w, screen_h)`` with a safe fallback for fake widgets."""
    try:
        sw = int(widget.winfo_screenwidth())
        sh = int(widget.winfo_screenheight())
        if sw > 0 and sh > 0:
            return sw, sh
    except Exception:
        pass
    return 1280, 720


def get_clipboard_sequence_number() -> int:
    """Win32 clipboard sequence number (0 when unavailable/non-Windows)."""
    return _hotkey.get_clipboard_sequence_number()


# ---------------------------------------------------------------------------
# Pure helpers for settings, sell threshold, clipboard history, health
# ---------------------------------------------------------------------------


def sell_threshold_value(label_or_value: Any) -> float:
    """Map a selector label (or numeric text/value) to a chaos threshold."""
    if isinstance(label_or_value, bool):
        return 0.0
    if isinstance(label_or_value, (int, float)):
        num = float(label_or_value)
        return num if math.isfinite(num) and num >= 0.0 else 0.0
    text = str(label_or_value or "").strip()
    for label, value in SELL_THRESHOLD_OPTIONS:
        if text == label or text.lower() == label.lower():
            return value
    cleaned = text.replace("≥", "").replace(">=", "").replace("c", "").strip()
    try:
        num = float(cleaned.replace(",", "."))
    except ValueError:
        return 0.0
    return num if math.isfinite(num) and num >= 0.0 else 0.0


def sell_threshold_label(value: Any) -> str:
    num = sell_threshold_value(value)
    for label, threshold in SELL_THRESHOLD_OPTIONS:
        if abs(num - threshold) < 1e-9:
            return label
    return f"≥{format_amount(num)}c"


def estimate_sell_value_chaos(
    est: PriceEstimate,
    divine_to_chaos: float = 120.0,
    exalted_to_chaos: float = 1.0,
) -> float:
    """Best-effort chaos value used by the sell threshold (mirrors overlay logic)."""
    for amount in (est.market_price, est.quick_sell):
        if amount is None:
            continue
        converted = convert_currency_amount(
            float(amount),
            est.currency,
            "chaos",
            divine_to_chaos,
            exalted_to_chaos,
        )
        if converted is not None:
            return max(0.0, float(converted))
    if est.lower_bound_c is not None:
        try:
            return max(0.0, float(est.lower_bound_c))
        except (TypeError, ValueError):
            pass
    return 0.0


def filter_indices_by_sell_threshold(
    estimates: list[PriceEstimate],
    threshold_chaos: float,
    divine_to_chaos: float = 120.0,
    exalted_to_chaos: float = 1.0,
    indices: list[int] | None = None,
) -> list[int]:
    threshold = sell_threshold_value(threshold_chaos)
    if indices is None:
        indices = list(range(len(estimates)))
    if threshold <= 0.0:
        return list(indices)
    out: list[int] = []
    for idx in indices:
        if not (0 <= idx < len(estimates)):
            continue
        est = estimates[idx]
        # Low-confidence estimates now carry a best-effort numeric price and
        # follow the threshold like every other estimate.
        val = estimate_sell_value_chaos(est, divine_to_chaos, exalted_to_chaos)
        if val + 1e-9 >= threshold:
            out.append(idx)
    return out


def filter_estimates_by_sell_threshold(
    estimates: list[PriceEstimate],
    threshold_chaos: float,
    divine_to_chaos: float = 120.0,
    exalted_to_chaos: float = 1.0,
) -> list[PriceEstimate]:
    return [
        estimates[idx]
        for idx in filter_indices_by_sell_threshold(
            estimates, threshold_chaos, divine_to_chaos, exalted_to_chaos
        )
    ]


def format_totals_label(
    summary: dict[str, Any],
    threshold_chaos: float = 0.0,
    total_unfiltered: int | None = None,
) -> str:
    threshold = sell_threshold_value(threshold_chaos)
    prefix = "Total"
    if threshold > 0.0:
        prefix = f"Total (seuil {sell_threshold_label(threshold)})"
    text = (
        f"{prefix} : {summary['total']} Waystone(s) · "
        f"À afficher ≈ {summary['quick_total_text']} · "
        f"Marché ≈ {summary['market_total_text']}"
    )
    if (
        threshold > 0.0
        and total_unfiltered is not None
        and int(total_unfiltered) != int(summary["total"])
    ):
        text += f" · {summary['total']}/{int(total_unfiltered)} affichée(s)"
    return text


def clipboard_result_is_current(result_generation: int, current_generation: int) -> bool:
    try:
        result_gen = int(result_generation)
        current_gen = int(current_generation)
    except (TypeError, ValueError):
        return False
    return result_gen >= current_gen


def append_clipboard_history(
    history: list[dict[str, Any]],
    entry: dict[str, Any],
    limit: int = CLIPBOARD_HISTORY_LIMIT,
) -> list[dict[str, Any]]:
    """Return a new newest-first clipboard history capped at `limit` entries."""
    cap = max(0, int(limit))
    if cap == 0:
        return []
    previous = list(history) if isinstance(history, list) else []
    return [entry] + previous[: cap - 1]


# ---------------------------------------------------------------------------
# Discord T15 deal watcher helpers (pure / headless-safe)
# ---------------------------------------------------------------------------


def _get_discord_watch() -> Any:
    """Return the discord_watch module, importing it lazily if needed."""
    mod = globals().get("discord_watch")
    if mod is not None:
        return mod
    try:
        from waystone_oracle import discord_watch as mod  # type: ignore[no-redef]
    except Exception:
        return None
    globals()["discord_watch"] = mod
    return mod


def _get_discord_bridge() -> Any:
    """Return the discord_bridge module, importing it lazily if needed."""
    mod = globals().get("discord_bridge")
    if mod is not None:
        return mod
    try:
        from waystone_oracle import discord_bridge as mod  # type: ignore[no-redef]
    except Exception:
        return None
    globals()["discord_bridge"] = mod
    return mod


def normalize_discord_watch_mode(value: Any) -> str:
    """Return 'extension' or 'bot'; unknown values fall back to 'extension'."""
    if isinstance(value, str):
        text = value.strip().lower()
        if text in (DISCORD_MODE_EXTENSION, DISCORD_MODE_BOT):
            return text
    return DISCORD_MODE_EXTENSION


def clamp_discord_bridge_port(value: Any) -> int:
    """Clamp the local bridge port into 1024..65535 (invalid -> 8766)."""
    if isinstance(value, bool):
        return DEFAULT_DISCORD_BRIDGE_PORT
    try:
        num = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_DISCORD_BRIDGE_PORT
    return max(1024, min(65535, num))


def compose_discord_extension_status(message: Any) -> str:
    """Append the install/use hint to an extension-mode status message."""
    text = str(message or "").strip()
    if not text:
        text = "Pont extension prêt."
    if DISCORD_EXTENSION_INSTALL_HINT in text:
        return text
    return f"{text} — {DISCORD_EXTENSION_INSTALL_HINT}"


def format_discord_extension_activity(
    snapshot: Any, *, now: float | None = None
) -> str:
    """Human status for the browser extension from a bridge status snapshot."""
    snap = snapshot if isinstance(snapshot, dict) else {}
    connected = bool(snap.get("extension_connected"))
    if not connected:
        return DISCORD_EXTENSION_WAITING_TEXT
    current = time.time() if now is None else float(now)
    last_activity = 0.0
    for key in ("last_heartbeat_at", "last_ingest_at"):
        raw = snap.get(key)
        if isinstance(raw, bool) or raw is None:
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(value) and value > last_activity:
            last_activity = value
    if last_activity <= 0.0:
        return "Extension connectée — dernière activité à l'instant"
    age = max(0, int(current - last_activity))
    return f"Extension connectée — dernière activité il y a {age}s"


def sanitize_discord_text(text: Any, token: str | None = None) -> str:
    """Never leak a Discord bot token in labels, statuses or logs."""
    out = str(text or "")
    secret = str(token or "").strip()
    if secret:
        out = out.replace(secret, MASKED_DISCORD_TOKEN)
    out = _DISCORD_TOKEN_PATTERN.sub(MASKED_DISCORD_TOKEN, out)
    return out


def format_discord_number(value: Any) -> str:
    if isinstance(value, bool) or value is None:
        return "?"
    try:
        num = float(value)
    except (TypeError, ValueError):
        return "?"
    if not math.isfinite(num):
        return "?"
    if abs(num - round(num)) < 1e-9:
        return str(int(round(num)))
    return f"{num:.2f}".rstrip("0").rstrip(".")


def _discord_deal_ratio(deal: Any) -> float:
    raw = getattr(deal, "maps_per_divine", None)
    if isinstance(raw, bool) or raw is None:
        raw = None
    try:
        if raw is not None:
            num = float(raw)
            if math.isfinite(num):
                return num
    except (TypeError, ValueError):
        pass
    try:
        maps = float(getattr(deal, "maps", 0) or 0)
        divine = float(getattr(deal, "divine", 0) or 0)
        if divine > 0.0 and math.isfinite(maps) and math.isfinite(divine):
            return maps / divine
    except (TypeError, ValueError):
        pass
    return 0.0


def pick_best_discord_deal(deals: Any) -> Any:
    """Pick the deal with the best maps/divine ratio from a message payload."""
    try:
        candidates = [d for d in list(deals or []) if d is not None]
    except TypeError:
        return None
    best: Any = None
    best_key: tuple[float, float, float, int] | None = None
    for idx, deal in enumerate(candidates):
        ratio = _discord_deal_ratio(deal)
        try:
            maps = float(getattr(deal, "maps", 0) or 0)
        except (TypeError, ValueError):
            maps = 0.0
        try:
            divine = float(getattr(deal, "divine", 0) or 0)
        except (TypeError, ValueError):
            divine = 0.0
        if not math.isfinite(maps):
            maps = 0.0
        if not math.isfinite(divine):
            divine = 0.0
        key = (ratio, maps, -divine, -idx)
        if best_key is None or key > best_key:
            best = deal
            best_key = key
    return best


def append_discord_history(
    history: list[dict[str, Any]],
    entry: dict[str, Any],
    limit: int = DISCORD_HISTORY_LIMIT,
) -> list[dict[str, Any]]:
    """Return a new newest-first Discord deal history capped at `limit`."""
    cap = max(0, int(limit))
    if cap == 0:
        return []
    previous = list(history) if isinstance(history, list) else []
    return [entry] + previous[: cap - 1]


def format_discord_history_entry(entry: Any) -> str:
    if isinstance(entry, dict) and "deal" in entry:
        deal = entry.get("deal")
        at = entry.get("at")
    else:
        deal = entry
        at = None
    stamp = ""
    if at is not None:
        try:
            stamp = datetime.datetime.fromtimestamp(float(at)).strftime("%H:%M:%S")
        except (OSError, ValueError, OverflowError, TypeError):
            stamp = ""
    maps = format_discord_number(getattr(deal, "maps", None))
    divine = format_discord_number(getattr(deal, "divine", None))
    ratio = _discord_deal_ratio(deal)
    parts = []
    if stamp:
        parts.append(stamp)
    parts.append(f"{maps} maps / {divine} divine")
    if ratio > 0.0:
        parts.append(f"{format_discord_number(ratio)} maps/div")
    author = str(getattr(deal, "author", "") or "").strip()
    if author:
        parts.append(author)
    line = " · ".join(parts)
    return sanitize_discord_text(line)


def format_discord_deal_test_line(deal: Any) -> str:
    """Compact one-line summary used in the Discord test result label."""
    mod = _get_discord_watch()
    if mod is not None:
        formatter = getattr(mod, "format_deal_notification", None)
        if callable(formatter):
            try:
                title, lines = formatter(deal)
                line_list = [str(line).strip() for line in list(lines or []) if str(line).strip()]
                text = str(title or "").strip()
                if line_list:
                    text = f"{text} — {line_list[0]}" if text else line_list[0]
                if text:
                    return sanitize_discord_text(text)
            except Exception:
                pass
    raw = getattr(deal, "line", None) or getattr(deal, "content", None) or ""
    text = str(raw).strip().splitlines()[0] if str(raw).strip() else "deal"
    return sanitize_discord_text(text)


def format_clipboard_history_entry(
    est: PriceEstimate,
    at_epoch: float,
    display_currency: str = "auto",
    divine_to_chaos: float = 120.0,
    exalted_to_chaos: float = 1.0,
) -> tuple[str, str, str, str]:
    try:
        stamp = datetime.datetime.fromtimestamp(float(at_epoch)).strftime("%H:%M:%S")
    except (OSError, ValueError, OverflowError, TypeError):
        stamp = "--:--:--"
    if estimate_is_low_confidence(est):
        tier_txt = "Peu fiable"
    else:
        tier_txt = est.price_tier.label
    price_txt = display_price_or_fallback(
        est, display_currency, divine_to_chaos, exalted_to_chaos
    )
    return (stamp, tier_txt, f"T{est.item.tier}", price_txt)


def parse_float_setting(
    value: Any,
    default: float,
    *,
    minimum: float | None = None,
    exclusive_min: bool = False,
) -> float:
    if isinstance(value, bool):
        return float(default)
    try:
        num = float(str(value).strip().replace(",", "."))
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(num):
        return float(default)
    if minimum is not None:
        if exclusive_min:
            if num <= minimum:
                return float(default)
        elif num < minimum:
            return float(default)
    return num


def parse_int_setting(
    value: Any,
    default: int,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    if isinstance(value, bool):
        return int(default)
    try:
        num = int(float(str(value).strip().replace(",", ".")))
    except (TypeError, ValueError, OverflowError):
        return int(default)
    if minimum is not None and num < minimum:
        return int(default)
    if maximum is not None and num > maximum:
        return int(default)
    return num


def parse_warmer_interval_seconds(value: Any, default: int = 120) -> int:
    num = parse_int_setting(value, int(default))
    return max(60, min(86400, num))


def autosave_feedback_text(ok: bool) -> str:
    return AUTOSAVE_OK_TEXT if ok else AUTOSAVE_ERROR_TEXT


# ---------------------------------------------------------------------------
# Pure helpers for external IP setup (onboarding wizard + proxy manager)
# ---------------------------------------------------------------------------


def should_show_onboarding(
    config: dict[str, Any], start_minimized: bool, closing: bool
) -> bool:
    """True when a first-run user should see the external IP onboarding wizard."""
    if start_minimized or closing:
        return False
    try:
        return bool(proxy_setup.needs_onboarding(config))
    except Exception:
        return False


SETUP_WIZARD_STEP_COUNT = 5
SETUP_WIZARD_STEP_TITLES: tuple[str, ...] = (
    "Bienvenue",
    "Compte & onglet",
    "Connexion",
    "Overlay",
    "Récapitulatif",
)


def should_show_setup_onboarding(
    config: Any, start_minimized: bool, closing: bool
) -> bool:
    """True when a first-run user should see the interactive setup wizard."""
    if start_minimized or closing:
        return False
    try:
        if not isinstance(config, dict):
            return True
        return not bool(config.get("setup_wizard_completed", False))
    except Exception:
        return True


def should_show_guide_onboarding(
    config: Any, start_minimized: bool, closing: bool
) -> bool:
    """Backward-compatible alias of :func:`should_show_setup_onboarding`."""
    return should_show_setup_onboarding(config, start_minimized, closing)


def validate_setup_account_and_tab(account: str, tab: str) -> tuple[bool, str]:
    """Validate the account name and target stash tab entered in the wizard."""
    account_clean = account.strip() if isinstance(account, str) else ""
    tab_clean = tab.strip() if isinstance(tab, str) else ""
    if not account_clean:
        return False, "Indiquez votre nom de compte PoE 2 (ex. Pseudo#1234)."
    if not tab_clean:
        return (
            False,
            "Choisissez un onglet de stash (ex. ~price 1 mirror) ou cliquez sur "
            "« Détecter mes onglets ».",
        )
    return True, ""


def _clean_setup_routes(routes: Any) -> list[dict[str, Any]]:
    """Return a cleaned, deep-copied route list without adding any route."""
    raw = list(routes) if isinstance(routes, (list, tuple)) else []
    result: list[dict[str, Any]] = []
    for item in raw:
        if isinstance(item, dict):
            result.append(copy.deepcopy(item))
        elif isinstance(item, str):
            text = item.strip()
            if not text:
                result.append({"id": "direct", "proxy": "", "priority": 10})
            else:
                result.append(
                    {
                        "id": f"route-{len(result) + 1}",
                        "proxy": text,
                        "priority": 1,
                    }
                )
    return result


def parse_setup_connection_choice(
    mode: str, proxy_text: str, existing_routes: list[Any] | None
) -> tuple[bool, str, list[dict[str, Any]]]:
    """Resolve the wizard connection step without mutating config.

    Existing external IP routes are always preserved unless the user explicitly
    chooses to add more proxies.
    """
    try:
        existing = _clean_setup_routes(existing_routes)
        ext_count = proxy_setup.external_route_count(existing)
    except Exception:
        existing = []
        ext_count = 0
    mode_clean = mode.strip().lower() if isinstance(mode, str) else ""
    if ext_count > 0 and mode_clean != "proxies":
        try:
            preserved, _added = proxy_setup.add_proxies_to_routes(existing, [])
            return True, "", list(preserved)
        except Exception:
            return True, "", existing
    if mode_clean == "proxies":
        text = proxy_text if isinstance(proxy_text, str) else ""
        try:
            parsed = proxy_setup.parse_proxy_lines(text)
        except Exception as exc:
            return False, f"Impossible d'analyser les IP externes : {exc}", []
        errors = list(getattr(parsed, "errors", None) or [])
        if errors:
            try:
                feedback = format_proxy_parse_feedback(parsed)
                details = format_proxy_parse_errors(parsed)
            except Exception:
                feedback = f"{len(errors)} erreur(s)"
                details = "\n".join(str(err) for err in errors)
            return (
                False,
                f"{feedback}\nCorrigez les erreurs avant de continuer :\n{details}",
                [],
            )
        specs = list(getattr(parsed, "specs", None) or [])
        if not specs:
            return (
                False,
                "Collez au moins une IP externe, ou choisissez le mode direct.",
                [],
            )
        try:
            routes, _added = proxy_setup.add_proxies_to_routes(existing, specs)
        except Exception as exc:
            return False, f"Impossible de préparer les IP externes : {exc}", []
        return True, "", list(routes)
    if ext_count > 0:
        return True, "", existing
    return True, "", [{"id": "direct", "proxy": "", "priority": 10}]


def apply_setup_config(
    config: dict[str, Any],
    *,
    account: str,
    tab: str,
    grid_type: str,
    routes: list[Any] | None,
) -> tuple[bool, str]:
    """Validate and apply the wizard choices to ``config`` (in place)."""
    if not isinstance(config, dict):
        return False, "Configuration invalide."
    ok, message = validate_setup_account_and_tab(account, tab)
    if not ok:
        return False, message
    account_clean = account.strip()
    tab_clean = tab.strip()

    grid_clean = grid_type.strip() if isinstance(grid_type, str) else ""
    stash_raw = config.get("stash")
    stash = copy.deepcopy(stash_raw) if isinstance(stash_raw, dict) else {}
    if grid_clean not in ("12x12", "24x24"):
        existing_grid = stash.get("grid_type")
        grid_clean = (
            existing_grid if existing_grid in ("12x12", "24x24") else "24x24"
        )

    tabs: list[str] = []
    seen: set[str] = set()
    raw_tabs = config.get("stash_tabs")
    if isinstance(raw_tabs, list):
        for item in raw_tabs:
            if not isinstance(item, str):
                continue
            name = item.strip()
            if name and name.lower() not in seen:
                tabs.append(name)
                seen.add(name.lower())
    if tab_clean.lower() not in seen:
        tabs.append(tab_clean)
        seen.add(tab_clean.lower())

    route_source: list[Any]
    if isinstance(routes, (list, tuple)) and len(routes) > 0:
        route_source = list(routes)
    else:
        route_source = [{"id": "direct", "proxy": "", "priority": 10}]

    config["account_name"] = account_clean
    config["temp_tab_name"] = tab_clean
    config["stash_tabs"] = tabs
    stash["grid_type"] = grid_clean
    config["stash"] = stash
    try:
        proxy_setup.merge_routes_into_config(config, route_source)
    except Exception as exc:
        return False, f"Impossible d'appliquer les IP externes : {exc}"
    config["setup_wizard_completed"] = True
    config["guide_onboarding_completed"] = True
    config["onboarding_completed"] = True
    return True, ""


def format_setup_connection_label(
    mode: str, routes: list[Any] | None
) -> str:
    """Human-readable connection summary for the wizard recap."""
    try:
        count = proxy_setup.external_route_count(routes)
    except Exception:
        count = 0
    if count > 0:
        try:
            summary = proxy_setup.external_route_summary(routes)
            if summary:
                return summary
        except Exception:
            pass
        return f"{count} IP externe(s) configurée(s)"
    return "Mode direct (simple)"


def format_setup_summary_lines(
    account: str,
    tab: str,
    connection_text: str,
    grid_type: str,
    open_calibrator: bool,
) -> list[str]:
    """Build the recap lines shown on the wizard's final step."""
    account_clean = account.strip() if isinstance(account, str) else ""
    tab_clean = tab.strip() if isinstance(tab, str) else ""
    connection_clean = (
        connection_text.strip()
        if isinstance(connection_text, str) and connection_text.strip()
        else "Mode direct (simple)"
    )
    grid_clean = grid_type.strip() if isinstance(grid_type, str) else ""
    if grid_clean not in ("12x12", "24x24"):
        grid_clean = "24x24"
    calibration = (
        "calibrateur d'overlay ouvert à la fin"
        if open_calibrator
        else "calibrateur à ouvrir plus tard via Paramètres → Maintenance → "
        "« Recalibrer l'overlay »"
    )
    return [
        f"Compte : {account_clean or '—'}",
        f"Onglet cible : {tab_clean or '—'}",
        f"Connexion : {connection_clean}",
        f"Overlay : grille {grid_clean} — {calibration}",
        "Ensuite : cliquez sur « Analyser » pour lancer votre première analyse.",
    ]


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    return singular if count == 1 else (plural or f"{singular}s")


def format_proxy_parse_feedback(result: Any) -> str:
    """Short, password-free summary of a ProxyParseResult."""
    specs = list(getattr(result, "specs", None) or [])
    errors = list(getattr(result, "errors", None) or [])
    duplicates = int(getattr(result, "duplicates", 0) or 0)
    parts = [f"{len(specs)} IP(s) détectée(s)"]
    if errors:
        n = len(errors)
        parts.append(f"{n} {_plural(n, 'erreur')}")
    if duplicates:
        parts.append(f"{duplicates} {_plural(duplicates, 'doublon')}")
    return ", ".join(parts)


def format_proxy_parse_errors(result: Any, limit: int = 8) -> str:
    """Join French per-line errors from a ProxyParseResult (never secrets)."""
    errors = [str(err) for err in (getattr(result, "errors", None) or []) if str(err).strip()]
    shown = errors[: max(1, int(limit))]
    text = "\n".join(shown)
    if len(errors) > len(shown):
        text += f"\n… et {len(errors) - len(shown)} autre(s) erreur(s)."
    return text


def plan_proxy_add(routes: list[dict[str, Any]], parsed: Any) -> tuple[list[dict[str, Any]], int, int]:
    """Apply parsed proxies to existing routes; return (routes, added, duplicates).

    Pure wrapper around proxy_setup.add_proxies_to_routes, so both the wizard
    and the manager share exact duplicate handling without touching config.
    """
    current = copy.deepcopy(list(routes or []))
    specs = list(getattr(parsed, "specs", None) or [])
    if not specs:
        return current, 0, int(getattr(parsed, "duplicates", 0) or 0)
    new_routes, added = proxy_setup.add_proxies_to_routes(current, specs)
    added_int = int(added or 0)
    dup = max(int(getattr(parsed, "duplicates", 0) or 0), len(specs) - added_int)
    return list(new_routes), added_int, dup


def proxy_route_rows(routes: Any) -> list[dict[str, Any]]:
    """Safe display rows for the proxy manager (passwords always masked)."""
    rows: list[dict[str, Any]] = []
    if not isinstance(routes, list):
        return rows
    for route in routes:
        if not isinstance(route, dict):
            continue
        rid = str(route.get("id") or "")
        priority = str(route.get("priority", ""))
        if proxy_setup.is_external_route(route):
            proxy = str(route.get("proxy") or "")
            rows.append(
                {
                    "id": rid,
                    "proxy": proxy_setup.mask_proxy(proxy),
                    "priority": priority,
                    "kind": "dédiée" if route.get("dedicated") else "externe",
                    "deletable": True,
                }
            )
        else:
            rows.append(
                {
                    "id": rid or "direct",
                    "proxy": "connexion locale de secours",
                    "priority": priority,
                    "kind": "directe",
                    "deletable": False,
                }
            )
    return rows


def configured_tabs_from_config(config: dict[str, Any]) -> list[str]:
    tabs: list[str] = []
    seen: set[str] = set()
    raw = config.get("stash_tabs") or []
    if isinstance(raw, list):
        for item in raw:
            name = str(item).strip()
            if name and name.lower() not in seen:
                tabs.append(name)
                seen.add(name.lower())
    legacy = str(config.get("temp_tab_name") or "").strip()
    if legacy and legacy.lower() not in seen and not tabs:
        tabs.append(legacy)
    return tabs


def _short_duration(seconds: float) -> str:
    sec = max(0, int(round(seconds)))
    if sec < 60:
        return f"{sec}s"
    m, s = divmod(sec, 60)
    if m < 60:
        return f"{m}m{s:02d}" if s else f"{m}m"
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}" if m else f"{h}h"


def route_row_details(row: dict[str, Any]) -> tuple[str, str, str]:
    """Return (state_label, color, budgets_text) for one egress route row."""
    policies = row.get("policies") or {}
    blocked = max(
        [float(p.get("blocked_seconds") or 0.0) for p in policies.values()] + [0.0]
    )
    wait = max(
        [float(p.get("wait_seconds") or 0.0) for p in policies.values()] + [0.0]
    )
    failed = float(row.get("failed_seconds") or 0.0)
    if failed > 0.5:
        state_txt = f"Proxy en erreur ({_short_duration(failed)})"
        state_color = "#F87171"
    elif blocked > 0.5:
        state_txt = f"Bloquée 429 — cooldown {_short_duration(blocked)}"
        state_color = "#F87171"
    elif wait > 0.5:
        state_txt = f"Attente {_short_duration(wait)}"
        state_color = "#FBBF24"
    else:
        state_txt = "Prête"
        state_color = "#4ADE80"
    budget_parts: list[str] = []
    for pol in ("search", "fetch"):
        rules = (policies.get(pol) or {}).get("rules") or []
        txt = " · ".join(
            f"{_short_duration_clock(int(r['period']))} {r['used']}/{r['max_hits']}"
            for r in rules
            if r.get("max_hits")
        )
        budget_parts.append(f"{pol}: {txt}" if txt else f"{pol}: —")
    return state_txt, state_color, "   |   ".join(budget_parts)


def _short_duration_clock(period: int) -> str:
    if period % 3600 == 0:
        return f"{period // 3600}h"
    if period % 60 == 0:
        return f"{period // 60}m"
    return f"{period}s"


def summarize_routes_health(rows: list[dict[str, Any]]) -> dict[str, str]:
    """Aggregate per-IP rate limit state for the compact status-bar indicator."""
    if not rows:
        return {"state": "ready", "text": "API prête", "color": "#4ADE80"}
    max_failed = 0.0
    max_blocked = 0.0
    max_wait = 0.0
    for row in rows:
        policies = row.get("policies") or {}
        max_failed = max(max_failed, float(row.get("failed_seconds") or 0.0))
        for policy in policies.values():
            max_blocked = max(
                max_blocked, float(policy.get("blocked_seconds") or 0.0)
            )
            max_wait = max(max_wait, float(policy.get("wait_seconds") or 0.0))
    if max_failed > 0.5:
        return {
            "state": "proxy_error",
            "text": f"Proxy en erreur ({_short_duration(max_failed)})",
            "color": "#F87171",
        }
    if max_blocked > 0.5:
        return {
            "state": "blocked",
            "text": f"Bloquée {_short_duration(max_blocked)}",
            "color": "#F87171",
        }
    if max_wait > 0.5:
        return {
            "state": "waiting",
            "text": f"Pause {_short_duration(max_wait)}",
            "color": "#FBBF24",
        }
    return {"state": "ready", "text": "API prête", "color": "#4ADE80"}


def _format_age(indexed_iso: str) -> str:
    if not indexed_iso:
        return "—"
    try:
        dt = datetime.datetime.fromisoformat(indexed_iso.replace("Z", "+00:00"))
        now = datetime.datetime.now(datetime.timezone.utc)
        delta = max(0, int((now - dt).total_seconds()))
        if delta < 60:
            return f"{delta}s"
        if delta < 3600:
            return f"{delta // 60}m"
        if delta < 86400:
            return f"{delta // 3600}h"
        return f"{delta // 86400}j"
    except ValueError:
        return indexed_iso[:10]


def item_identity(est_or_item: Any) -> tuple[Any, ...]:
    """Stable identity for selection/detail preservation across refreshes."""
    item = getattr(est_or_item, "item", est_or_item)
    item_id = getattr(item, "item_id", None)
    if item_id:
        return ("id", str(item_id))
    x = getattr(item, "x", None)
    y = getattr(item, "y", None)
    if x is not None or y is not None:
        return ("pos", x, y)
    stats = getattr(item, "stats", None)
    stats_tuple = ()
    if stats is not None and hasattr(stats, "as_tuple"):
        try:
            stats_tuple = tuple(stats.as_tuple())
        except Exception:
            stats_tuple = ()
    return ("stats", getattr(item, "tier", 0), stats_tuple)


def _estimate_has_live_evidence(est: Any) -> bool:
    """True when an estimate carries non-cached/live evidence worth preserving."""
    if est is None:
        return False
    return bool(getattr(est, "live_results", None)) or (
        getattr(est, "from_cache", True) is False
    )


CONFIDENCE_FIABLE = "Fiable"
CONFIDENCE_CHECK = "À confirmer"
CONFIDENCE_LOW = "Peu fiable"
CONFIDENCE_LEVELS = (CONFIDENCE_FIABLE, CONFIDENCE_CHECK, CONFIDENCE_LOW)


def estimate_needs_review(est: Any) -> bool:
    """True for any non-Fiable estimate (``À confirmer`` or ``Peu fiable``)."""
    return estimate_confidence_level(est) != CONFIDENCE_FIABLE


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def format_price_range(
    est: Any,
    display_currency: str = "auto",
    divine_to_chaos: float = 120.0,
    exalted_to_chaos: float = 1.0,
) -> str:
    """Format the estimated price range in the active display currency."""
    low = _finite_float(getattr(est, "price_range_low_c", None))
    high = _finite_float(getattr(est, "price_range_high_c", None))
    if low is None and high is None:
        return "—"
    low_txt = (
        format_chaos_in_display(low, display_currency, divine_to_chaos, exalted_to_chaos)
        if low is not None
        else "—"
    )
    high_txt = (
        format_chaos_in_display(high, display_currency, divine_to_chaos, exalted_to_chaos)
        if high is not None
        else "—"
    )
    if low is not None and high is not None:
        return f"{low_txt}–{high_txt}"
    if high is not None:
        return f"≤{high_txt}"
    return f"≥{low_txt}"


def estimate_explanation_lines(est: Any) -> list[str]:
    """Bullet lines explaining the price (explicit explanation or legacy fallback)."""
    raw = getattr(est, "explanation", None)
    lines: list[str] = []
    if isinstance(raw, str):
        raw = [raw]
    if isinstance(raw, (list, tuple)):
        for item in raw:
            text = str(item).strip() if item is not None else ""
            if text:
                lines.append(text)
    if lines:
        return lines

    reason = re.sub(
        r"inconnu(?:e)?s?",
        "peu fiable",
        str(getattr(est, "reason", "") or ""),
        flags=re.IGNORECASE,
    ).strip()
    if reason:
        lines.append(reason)
    lower = _finite_float(getattr(est, "lower_bound_c", None))
    upper = _finite_float(getattr(est, "upper_bound_c", None))
    if lower is not None or upper is not None:
        low_txt = f"{format_amount(lower)}c" if lower is not None else "—"
        high_txt = f"{format_amount(upper)}c" if upper is not None else "∞"
        lines.append(f"Bornes locales : [{low_txt} – {high_txt}]")
    live = getattr(est, "live_results", None) or []
    comps = getattr(est, "comparables", None) or []
    count = max(len(live), len(comps))
    if count > 0 or int(getattr(est, "distinct_sellers", 0) or 0) > 0:
        sellers = int(getattr(est, "distinct_sellers", 0) or 0)
        lines.append(f"Comparables : {count} annonce(s), {sellers} vendeur(s)")
    if not lines:
        lines.append("Estimation basée sur la table locale.")
    return lines


def clamp_int_setting(
    value: Any,
    default: int,
    *,
    minimum: int,
    maximum: int,
) -> int:
    """Parse an int setting and clamp it into range (invalid -> default)."""
    if isinstance(value, bool):
        return int(default)
    try:
        num = int(float(str(value).strip().replace(",", ".")))
    except (TypeError, ValueError, OverflowError):
        return int(default)
    return max(int(minimum), min(int(maximum), num))


def compute_inventory_progress(
    visited_cells: Any,
    region: Any,
) -> tuple[int, int, list[tuple[int, int]]]:
    """Return ``(visited_count, total_cells, unvisited_cells)`` for a grid region."""
    data = inventory_region_to_dict(region) if region is not None else None
    if not data:
        return 0, 0, []
    cols = int(data.get("cols", 0) or 0)
    rows = int(data.get("rows", 0) or 0)
    if cols <= 0 or rows <= 0:
        return 0, 0, []
    valid: set[tuple[int, int]] = set()
    if visited_cells is not None:
        try:
            iterator = list(visited_cells)
        except TypeError:
            iterator = []
        for cell in iterator:
            try:
                col = int(cell[0])
                row = int(cell[1])
            except (TypeError, ValueError, IndexError):
                continue
            if 0 <= col < cols and 0 <= row < rows:
                valid.add((col, row))
    unvisited = [
        (col, row)
        for row in range(rows)
        for col in range(cols)
        if (col, row) not in valid
    ]
    return len(valid), cols * rows, unvisited


def prioritize_inventory_live_keys(
    items_map: dict[str, dict[str, Any]],
    pending_keys: list[str] | Any,
    limit: int = 12,
    *,
    divine_to_chaos: float = 120.0,
    exalted_to_chaos: float = 1.0,
) -> list[str]:
    """Pick the next live-refinement batch: non-Fiable first, then highest stakes."""
    if not isinstance(items_map, dict):
        return []
    try:
        max_items = max(0, int(limit))
    except (TypeError, ValueError):
        max_items = 12
    if max_items <= 0:
        return []
    try:
        raw_keys = list(pending_keys or [])
    except TypeError:
        raw_keys = []
    ranked: list[tuple[tuple[Any, ...], str]] = []
    seen: set[str] = set()
    for order, raw_key in enumerate(raw_keys):
        key = str(raw_key)
        if key in seen:
            continue
        seen.add(key)
        entry = items_map.get(key)
        if not isinstance(entry, dict):
            continue
        item = entry.get("item")
        est = entry.get("est")
        if item is None and est is None:
            continue
        needs_review = estimate_needs_review(est) if est is not None else True
        value = (
            estimate_market_value_chaos(est, divine_to_chaos, exalted_to_chaos)
            if est is not None
            else None
        )
        if value is None or not math.isfinite(value):
            value = -1.0
        tier = getattr(item, "tier", None)
        if tier is None:
            tier = getattr(getattr(est, "item", None), "tier", 0)
        try:
            tier_num = int(tier or 0)
        except (TypeError, ValueError):
            tier_num = 0
        stats = getattr(item, "stats", None)
        score = 0
        if stats is not None and hasattr(stats, "as_tuple"):
            try:
                score = sum(int(v) for v in stats.as_tuple())
            except Exception:
                score = 0
        rank = (
            0 if needs_review else 1,
            -float(value),
            -tier_num,
            -score,
            order,
        )
        ranked.append((rank, key))
    ranked.sort(key=lambda pair: pair[0])
    return [key for _rank, key in ranked[:max_items]]


def resolve_local_league(
    metadata_league: str | None,
    configured_league: str | None,
) -> str | None:
    """Resolve league from loaded metadata or explicit config without network I/O.

    Returns None when league is 'auto' and metadata is not loaded yet: callers
    should skip league-scoped stats instead of triggering ensure_metadata().
    """
    meta = str(metadata_league or "").strip()
    if meta:
        return meta
    cfg = str(configured_league or "auto").strip()
    if cfg and cfg.lower() != "auto":
        return cfg
    return None


def resolve_display_target(display_currency: str, source_currency: str) -> str:
    cur = (display_currency or "auto").strip().lower()
    if cur in ("chaos", "divine", "exalted"):
        return cur
    src = (source_currency or "chaos").strip().lower()
    return src if src in ("chaos", "divine", "exalted") else "chaos"


def format_display_amount(
    amount: float | None,
    source_currency: str,
    display_currency: str = "auto",
    divine_to_chaos: float = 120.0,
    exalted_to_chaos: float = 1.0,
    *,
    prefix: str = "",
    suffix: str = "",
) -> str:
    """Format an amount converted into the current display currency."""
    if amount is None:
        return "—"
    target = resolve_display_target(display_currency, source_currency)
    converted = convert_currency_amount(
        float(amount),
        source_currency,
        target,
        divine_to_chaos,
        exalted_to_chaos,
    )
    if converted is None:
        src = (source_currency or "chaos").strip().lower()
        target = src if src in ("chaos", "divine", "exalted") else "chaos"
        converted = float(amount)
    return f"{prefix}{format_amount(converted)}{CURRENCY_UNITS.get(target, 'c')}{suffix}"


def format_chaos_in_display(
    chaos_amount: float | None,
    display_currency: str,
    divine_to_chaos: float = 120.0,
    exalted_to_chaos: float = 1.0,
) -> str:
    if chaos_amount is None:
        return "—"
    target = resolve_display_target(display_currency, "chaos")
    converted = convert_currency_amount(
        float(chaos_amount),
        "chaos",
        target,
        divine_to_chaos,
        exalted_to_chaos,
    )
    if converted is None:
        target = "chaos"
        converted = float(chaos_amount)
    return f"{format_amount(converted)}{CURRENCY_UNITS.get(target, 'c')}"


def _amount_to_chaos(
    amount: float | None,
    currency: str,
    divine_to_chaos: float,
    exalted_to_chaos: float,
) -> float | None:
    if amount is None:
        return None
    return convert_currency_amount(
        float(amount),
        currency or "chaos",
        "chaos",
        divine_to_chaos,
        exalted_to_chaos,
    )


def estimate_market_value_chaos(
    est: PriceEstimate,
    divine_to_chaos: float = 120.0,
    exalted_to_chaos: float = 1.0,
) -> float | None:
    val = _amount_to_chaos(est.market_price, est.currency, divine_to_chaos, exalted_to_chaos)
    if val is not None:
        return val
    if est.price_tier == PriceTier.GRAY:
        return 0.0
    if est.price_tier == PriceTier.GOLD:
        if est.lower_bound_c is not None and est.lower_bound_c >= 20.0:
            return float(est.lower_bound_c)
        return 20.0
    fallback = _amount_to_chaos(est.quick_sell, est.currency, divine_to_chaos, exalted_to_chaos)
    if fallback is not None:
        return fallback
    if est.lower_bound_c is not None:
        return float(est.lower_bound_c)
    return None


def estimate_quick_value_chaos(
    est: PriceEstimate,
    divine_to_chaos: float = 120.0,
    exalted_to_chaos: float = 1.0,
) -> float | None:
    val = _amount_to_chaos(est.quick_sell, est.currency, divine_to_chaos, exalted_to_chaos)
    if val is not None:
        return val
    market = _amount_to_chaos(est.market_price, est.currency, divine_to_chaos, exalted_to_chaos)
    if market is not None:
        return market
    if est.price_tier == PriceTier.GRAY:
        return 0.0
    if est.price_tier == PriceTier.GOLD:
        if est.lower_bound_c is not None and est.lower_bound_c >= 20.0:
            return float(est.lower_bound_c)
        return 20.0
    if est.lower_bound_c is not None:
        try:
            return max(0.0, float(est.lower_bound_c))
        except (TypeError, ValueError):
            pass
    if est.upper_bound_c is not None:
        try:
            return max(0.0, float(est.upper_bound_c))
        except (TypeError, ValueError):
            pass
    return None


def estimate_row_values(
    est: PriceEstimate,
    display_currency: str = "auto",
    divine_to_chaos: float = 120.0,
    exalted_to_chaos: float = 1.0,
) -> tuple[str, str, str, str, str, str]:
    """Columns: Palier, Case, Waystone, Prix, À afficher, Stats."""
    pos = (
        f"({est.item.x},{est.item.y})"
        if est.item.x is not None and est.item.y is not None
        else "—"
    )
    confidence = estimate_confidence_level(est)
    if est.price_tier == PriceTier.UNKNOWN:
        tier_badge = (
            confidence if confidence in (CONFIDENCE_CHECK, CONFIDENCE_LOW) else CONFIDENCE_LOW
        )
    elif confidence != CONFIDENCE_FIABLE:
        tier_badge = f"{est.price_tier.label} · {confidence}"
    else:
        tier_badge = est.price_tier.label
    if est.quick_sell is not None:
        quick = format_display_amount(
            est.quick_sell,
            est.currency,
            display_currency,
            divine_to_chaos,
            exalted_to_chaos,
        )
    else:
        quick_val = estimate_quick_value_chaos(est, divine_to_chaos, exalted_to_chaos)
        quick = format_chaos_in_display(
            quick_val if quick_val is not None else 0.0,
            display_currency,
            divine_to_chaos,
            exalted_to_chaos,
        )
    return (
        tier_badge,
        pos,
        f"T{est.item.tier}",
        display_price_or_fallback(est, display_currency, divine_to_chaos, exalted_to_chaos),
        quick,
        est.item.stats.short_summary(),
    )


def compact_stats(summary: str) -> str:
    """Shorten "Eff +13% | IIR +23%" so all five stats fit in the table."""
    return summary.replace(" | ", " · ").replace("+", "").replace("%", "")


def format_detail_fields(
    est: PriceEstimate,
    display_currency: str = "auto",
    divine_to_chaos: float = 120.0,
    exalted_to_chaos: float = 1.0,
) -> dict[str, str]:
    """All detail prices aligned on display currency; prefixes ≥/≤/≈/? kept."""
    price_txt = display_price_or_fallback(
        est, display_currency, divine_to_chaos, exalted_to_chaos
    )
    if est.quick_sell is not None:
        quick_txt = format_display_amount(
            est.quick_sell,
            est.currency,
            display_currency,
            divine_to_chaos,
            exalted_to_chaos,
        )
    else:
        quick_val = estimate_quick_value_chaos(est, divine_to_chaos, exalted_to_chaos)
        quick_txt = format_chaos_in_display(
            quick_val if quick_val is not None else 0.0,
            display_currency,
            divine_to_chaos,
            exalted_to_chaos,
        )
    lower_txt = (
        format_display_amount(
            est.lower_bound_c,
            "chaos",
            display_currency,
            divine_to_chaos,
            exalted_to_chaos,
        )
        if est.lower_bound_c is not None
        else "—"
    )
    upper_txt = (
        format_display_amount(
            est.upper_bound_c,
            "chaos",
            display_currency,
            divine_to_chaos,
            exalted_to_chaos,
        )
        if est.upper_bound_c is not None
        else "∞"
    )
    bounds_txt = f"[{lower_txt} – {upper_txt}]"
    range_txt = format_price_range(
        est, display_currency, divine_to_chaos, exalted_to_chaos
    )
    confidence_txt = estimate_confidence_level(est)
    explanation_lines = estimate_explanation_lines(est)
    explanation_txt = "\n".join(f"• {line}" for line in explanation_lines)
    revives = str(est.item.revives) if est.item.revives is not None else "?"
    source_tag = "  |  cache local" if est.from_cache else ""
    modifier_count = getattr(est.item, "modifier_count", None)
    mods_line = ""
    if isinstance(modifier_count, int) and not isinstance(modifier_count, bool):
        if modifier_count > 0:
            mods_line = f"Mods : {modifier_count}\n"
    meta = (
        f"Confiance : {confidence_txt}\n"
        f"{est.item.stats.short_summary()}\n"
        f"Revives : {revives}  |  Vendeurs : {est.distinct_sellers}{source_tag}\n"
        f"{mods_line}"
        f"\nÀ afficher : {quick_txt}  |  Prix marché : {price_txt}\n"
        f"Fourchette : {range_txt}\n"
        f"Plancher – plafond connus : {bounds_txt}\n"
        f"\nPourquoi ce prix :\n{explanation_txt}"
    )
    return {
        "price": price_txt,
        "quick_sell": quick_txt,
        "market_price": price_txt,
        "bounds": bounds_txt,
        "range": range_txt,
        "confidence": confidence_txt,
        "explanation": explanation_txt,
        "meta": meta,
        "revives": revives,
        "vendeurs": str(est.distinct_sellers),
    }


def summarize_estimates(
    estimates: list[PriceEstimate],
    display_currency: str = "auto",
    divine_to_chaos: float = 120.0,
    exalted_to_chaos: float = 1.0,
) -> dict[str, Any]:
    counts = {
        PriceTier.GOLD: 0,
        PriceTier.GREEN: 0,
        PriceTier.UNKNOWN: 0,
        PriceTier.BLUE: 0,
        PriceTier.GRAY: 0,
    }
    unverified = 0
    confidence_counts = {level: 0 for level in CONFIDENCE_LEVELS}
    quick_total = 0.0
    market_total = 0.0
    quick_seen = False
    market_seen = False
    unpriced_unknown = 0
    for est in estimates:
        counts[est.price_tier] = counts.get(est.price_tier, 0) + 1
        confidence = estimate_confidence_level(est)
        confidence_counts[confidence] = confidence_counts.get(confidence, 0) + 1
        if confidence != CONFIDENCE_FIABLE:
            unverified += 1
        q = estimate_quick_value_chaos(est, divine_to_chaos, exalted_to_chaos)
        if q is not None:
            quick_total += q
            quick_seen = True
        m = estimate_market_value_chaos(est, divine_to_chaos, exalted_to_chaos)
        if m is not None:
            market_total += m
            market_seen = True
        if (
            est.price_tier == PriceTier.UNKNOWN
            and q is None
            and m is None
        ):
            unpriced_unknown += 1
    return {
        "total": len(estimates),
        "counts": counts,
        "unverified": unverified,
        "confidence_counts": confidence_counts,
        "unknown_unpriced": unpriced_unknown,
        "quick_total_chaos": quick_total,
        "market_total_chaos": market_total,
        "has_quick": quick_seen,
        "has_market": market_seen,
        "quick_total_text": format_chaos_in_display(
            quick_total, display_currency, divine_to_chaos, exalted_to_chaos
        ),
        "market_total_text": format_chaos_in_display(
            market_total, display_currency, divine_to_chaos, exalted_to_chaos
        ),
    }


def selection_summary_text(
    selected_estimates: list[PriceEstimate],
    display_currency: str = "auto",
    divine_to_chaos: float = 120.0,
    exalted_to_chaos: float = 1.0,
) -> str:
    count = len(selected_estimates)
    if count == 0:
        return (
            "Sélection : 0 · total ≈ "
            + format_chaos_in_display(0.0, display_currency, divine_to_chaos, exalted_to_chaos)
        )
    summary = summarize_estimates(
        selected_estimates, display_currency, divine_to_chaos, exalted_to_chaos
    )
    if summary["has_market"]:
        total_txt = summary["market_total_text"]
    else:
        total_txt = summary["quick_total_text"]
    return f"Sélection : {count} · total ≈ {total_txt}"


def filter_estimates(estimates: list[PriceEstimate], mode: str = "all") -> list[int]:
    """Return indices of estimates matching the requested filter mode."""
    m = (mode or "all").strip()
    indices: list[int] = []
    for idx, est in enumerate(estimates):
        if m == "all":
            keep = True
        elif m == "unverified":
            keep = estimate_needs_review(est)
        elif m == "hide_gray":
            # Hides only proven GRAY (<1c).
            keep = est.price_tier != PriceTier.GRAY
        elif m in ("GOLD", "GREEN", "BLUE", "GRAY"):
            keep = est.price_tier.value == m
        elif m == "UNKNOWN":
            # Hidden legacy fallback only (no visible UNKNOWN filter mode).
            keep = est.price_tier == PriceTier.UNKNOWN
        else:
            keep = True
        if keep:
            indices.append(idx)
    return indices


def _sort_key_for_estimate(
    est: PriceEstimate,
    column: str,
    divine_to_chaos: float,
    exalted_to_chaos: float,
) -> Any:
    if column == "tier_badge":
        return (
            est.price_tier.sort_rank,
            -(estimate_market_value_chaos(est, divine_to_chaos, exalted_to_chaos) or 0.0),
        )
    if column in ("price", "market"):
        val = estimate_market_value_chaos(est, divine_to_chaos, exalted_to_chaos)
        return val if val is not None else -1.0
    if column == "quick":
        val = estimate_quick_value_chaos(est, divine_to_chaos, exalted_to_chaos)
        return val if val is not None else -1.0
    if column == "pos":
        y = est.item.y if est.item.y is not None else 999
        x = est.item.x if est.item.x is not None else 999
        return (y, x)
    if column == "ws_tier":
        return est.item.tier
    if column == "stats":
        stats = est.item.stats
        try:
            vals = stats.as_tuple()
        except Exception:
            vals = ()
        try:
            summary = stats.short_summary()
        except Exception:
            summary = ""
        return (sum(vals), summary)
    return 0


def threshold_filter_labels(config: Any) -> dict[str, str]:
    """Price-band captions built from the configured thresholds (chaos)."""
    raw = config.get("thresholds") if isinstance(config, dict) else None
    raw = raw if isinstance(raw, dict) else {}

    def _num(key: str, default: float) -> str:
        try:
            value = float(raw.get(key, default))
        except (TypeError, ValueError):
            value = default
        if not math.isfinite(value) or value < 0:
            value = default
        return f"{value:g}"

    gray = _num("tier_gray_max_chaos", 1.0)
    blue = _num("tier_blue_max_chaos", 10.0)
    gold = _num("tier_gold_min_chaos", 20.0)
    return {
        "GOLD": f"Or ({gold}c+)",
        "GREEN": f"Vert ({blue}–{gold}c)",
        "BLUE": f"Bleu ({gray}–{blue}c)",
        "GRAY": f"Gris (<{gray}c)",
        "hide_gray": f"Masquer <{gray}c",
    }


def format_price_note(
    est: Any,
    display_currency: str = "auto",
    divine_to_chaos: float = 22.3,
    exalted_to_chaos: float = 0.0556,
) -> tuple[str, str] | None:
    """(in-game price note, warning) from the quick-sell/market price, or None."""
    if est is None or getattr(est, "price_tier", None) == PriceTier.UNKNOWN:
        return None
    amount = _finite_float(getattr(est, "quick_sell", None))
    if amount is None or amount <= 0:
        amount = _finite_float(getattr(est, "market_price", None))
    if amount is None or amount <= 0:
        return None
    source = str(getattr(est, "currency", "") or "chaos").strip().lower()
    target = str(display_currency or "auto").strip().lower()
    if target not in ("chaos", "divine", "exalted"):
        target = source
    if target != source:
        converted = convert_currency_amount(
            amount, source, target, divine_to_chaos, exalted_to_chaos
        )
        if converted is None or converted <= 0:
            target = source
        else:
            amount = converted
    if target == "chaos" and amount < 1.0 and exalted_to_chaos > 0:
        amount, target = amount / exalted_to_chaos, "exalted"
    if amount >= 10:
        text = str(int(round(amount)))
    else:
        digits = 2 if target == "divine" else 1
        text = f"{amount:.{digits}f}".rstrip("0").rstrip(".")
    if not text or float(text) <= 0:
        return None
    bound = str(getattr(est, "price_bound", "") or "")
    warning = ""
    if bound == "upper":
        warning = "plafond seulement (≤) : prix non prouvé, vérifie en live"
    elif bound == "lower":
        warning = "plancher (≥) : l'objet peut valoir plus"
    elif getattr(est, "unverified", False):
        warning = "estimation à vérifier"
    return f"~b/o {text} {target}", warning


def sort_and_filter_indices(
    estimates: list[PriceEstimate],
    *,
    filter_mode: str = "all",
    sort_column: str | None = None,
    descending: bool = False,
    display_currency: str = "auto",
    divine_to_chaos: float = 120.0,
    exalted_to_chaos: float = 1.0,
    min_sell_chaos: float = 0.0,
) -> list[int]:
    """Filtered/sorted indices into `estimates` (iids map back to original rows)."""
    _ = display_currency  # sorting values are compared in chaos; kept for API symmetry
    indices = filter_estimates(estimates, filter_mode)
    threshold = sell_threshold_value(min_sell_chaos)
    if threshold > 0.0:
        indices = filter_indices_by_sell_threshold(
            estimates,
            threshold,
            divine_to_chaos,
            exalted_to_chaos,
            indices=indices,
        )
    if not sort_column:
        return indices
    try:
        return sorted(
            indices,
            key=lambda idx: _sort_key_for_estimate(
                estimates[idx], sort_column, divine_to_chaos, exalted_to_chaos
            ),
            reverse=bool(descending),
        )
    except Exception:
        return indices


def coalesce_ui_messages(
    messages: list[tuple[str, Any]],
) -> list[tuple[str, Any]]:
    """Drop scan_update snapshots superseded later in the same UI queue batch."""
    last_scan_event = -1
    for idx, (kind, _payload) in enumerate(messages):
        if kind in ("scan_update", "scan_done"):
            last_scan_event = idx
    result: list[tuple[str, Any]] = []
    for idx, (kind, payload) in enumerate(messages):
        if kind == "scan_update" and idx < last_scan_event:
            continue
        result.append((kind, payload))
    return result


def should_save_snapshot_on_close(estimates_count: int, dirty: bool) -> bool:
    return bool(estimates_count > 0 and dirty)


INVENTORY_MODE_STATUS_TEXT = (
    "Mode survol actif : passe la souris sur les Waystones de l'inventaire "
    "(jeu au premier plan)."
)
INVENTORY_MODE_OFF_STATUS_TEXT = "Mode survol inventaire désactivé."
INVENTORY_CALIBRATION_REQUIRED_TEXT = (
    "Calibre d'abord la zone d'inventaire (12×5)."
)
INVENTORY_CALIBRATION_SAVED_TEXT = "Zone d'inventaire calibrée (12×5)."
INVENTORY_TIMEOUT_WARNING_TEXT = (
    "Aucune copie reçue — vérifie : jeu au 1er plan, mêmes droits admin, "
    "fenêtré sans bordure, Ctrl+Alt+C non remappé."
)
INVENTORY_IDLE_HIDE_SEC = 8.0
INVENTORY_IDLE_TICK_MS = 500
INVENTORY_TIMEOUT_WARNING_STREAK = 6
HOTKEY_ACTION_POLL_MS = 200
INVENTORY_DEFAULT_REGION: dict[str, Any] = {
    "x": 0,
    "y": 0,
    "width": 0,
    "height": 0,
    "cols": 12,
    "rows": 5,
}


def inventory_region_to_dict(region: Any) -> dict[str, Any] | None:
    """Convert a grid region (dataclass/object/dict) to a plain config dict."""
    if region is None:
        return None
    if isinstance(region, dict):
        data = region
    else:
        data = {
            key: getattr(region, key, None)
            for key in ("x", "y", "width", "height", "cols", "rows")
        }
    try:
        x = int(data.get("x", 0))
        y = int(data.get("y", 0))
        width = int(data.get("width", 0))
        height = int(data.get("height", 0))
        cols = int(data.get("cols", 12))
        rows = int(data.get("rows", 5))
    except (TypeError, ValueError):
        return None
    return {
        "x": x,
        "y": y,
        "width": width,
        "height": height,
        "cols": cols,
        "rows": rows,
    }


def _cell_sort_coords(key: str) -> tuple[int, int] | None:
    match = re.match(r"^cell:(\d+),(\d+)$", str(key or "").strip())
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


INVENTORY_LIST_FILTERS = ("all", "unverified", "fiable")


def normalize_inventory_filter_mode(mode: Any) -> str:
    raw = str(mode or "all").strip().lower()
    if raw in ("unverified", "à vérifier", "a verifier", "non_fiable", "non fiable", "à verifier"):
        return "unverified"
    if raw in ("fiable", "reliable", "fiables"):
        return "fiable"
    return "all"


def inventory_rows(
    inventory_items: dict[str, dict[str, Any]],
    display_currency: str = "auto",
    divine_to_chaos: float = 120.0,
    exalted_to_chaos: float = 1.0,
    filter_mode: str = "all",
) -> list[dict[str, Any]]:
    """Pure rows for the inventory list window.

    Columns: Case, Waystone, Palier, Prix, Confiance, Fourchette, Vendeurs, Stats.
    ``filter_mode='unverified'`` keeps non-Fiable rows sorted by market value desc.
    """
    rows: list[dict[str, Any]] = []
    if not isinstance(inventory_items, dict):
        return rows
    mode = normalize_inventory_filter_mode(filter_mode)
    for raw_key, entry in inventory_items.items():
        if not isinstance(entry, dict):
            continue
        est = entry.get("est")
        item = entry.get("item") or getattr(est, "item", None)
        if est is None or item is None:
            continue
        key = str(raw_key)
        try:
            px, py = int(entry.get("x", 0)), int(entry.get("y", 0))
        except (TypeError, ValueError):
            px, py = 0, 0
        coords = _cell_sort_coords(key)
        if coords is not None:
            col, row = coords
            case_txt = f"({col},{row})"
            sort_key: tuple[Any, ...] = (0, row, col, key)
        else:
            case_txt = f"({px},{py})"
            sort_key = (1, py, px, key)
        tier_txt = (
            "Peu fiable" if est.price_tier == PriceTier.UNKNOWN else est.price_tier.label
        )
        confidence = estimate_confidence_level(est)
        needs_review = confidence != CONFIDENCE_FIABLE
        price_txt = display_price_or_fallback(
            est, display_currency, divine_to_chaos, exalted_to_chaos
        )
        range_txt = format_price_range(
            est, display_currency, divine_to_chaos, exalted_to_chaos
        )
        values = (
            case_txt,
            waystone_short_label(item),
            tier_txt,
            price_txt,
            confidence,
            range_txt,
            str(est.distinct_sellers),
            item.stats.short_summary(),
        )
        rows.append(
            {
                "key": key,
                "values": values,
                "case": case_txt,
                "waystone": values[1],
                "tier": tier_txt,
                "price": price_txt,
                "confidence": confidence,
                "range": range_txt,
                "sellers": values[6],
                "reliability": confidence,
                "stats": values[7],
                "est": est,
                "item": item,
                "x": px,
                "y": py,
                "low_confidence": needs_review,
                "needs_review": needs_review,
                "sort_key": sort_key,
            }
        )
    if mode == "unverified":
        rows = [row for row in rows if row["needs_review"]]

        def _market_desc_key(row: dict[str, Any]) -> tuple[Any, ...]:
            value = estimate_market_value_chaos(
                row["est"], divine_to_chaos, exalted_to_chaos
            )
            if value is None or not math.isfinite(value):
                value = -1.0
            return (-float(value), row["sort_key"])

        rows.sort(key=_market_desc_key)
    elif mode == "fiable":
        rows = [row for row in rows if not row["needs_review"]]
        rows.sort(key=lambda row: row["sort_key"])
    else:
        rows.sort(key=lambda row: row["sort_key"])
    return rows


def format_inventory_list_summary(
    inventory_items: dict[str, dict[str, Any]],
    display_currency: str = "auto",
    divine_to_chaos: float = 120.0,
    exalted_to_chaos: float = 1.0,
    filter_mode: str = "all",
) -> str:
    rows = inventory_rows(
        inventory_items,
        display_currency,
        divine_to_chaos,
        exalted_to_chaos,
        filter_mode=filter_mode,
    )
    if not rows:
        return "Liste inventaire : 0 Waystone"
    summary = summarize_estimates(
        [row["est"] for row in rows],
        display_currency,
        divine_to_chaos,
        exalted_to_chaos,
    )
    total_txt = (
        summary["market_total_text"]
        if summary["has_market"]
        else summary["quick_total_text"]
    )
    plural = "s" if len(rows) > 1 else ""
    review = sum(1 for row in rows if row["needs_review"])
    reliable = len(rows) - review
    return (
        f"Liste inventaire : {len(rows)} Waystone{plural} · total ≈ {total_txt} · "
        f"Fiable {reliable} · À vérifier {review}"
    )


def format_inventory_summary(
    inventory_items: dict[str, dict[str, Any]],
    display_currency: str = "auto",
    divine_to_chaos: float = 120.0,
    exalted_to_chaos: float = 1.0,
    *,
    visited_count: int | None = None,
    total_cells: int | None = None,
    pending_live: int = 0,
    next_batch_seconds: int | float | None = None,
) -> str:
    """Compact summary for hover-scanned inventory Waystones.

    Example: ``Inventaire : 4 Waystones · total ≈ 42c · cases 3/60 ·
    Fiable 2 · À vérifier 2 · file live 1 (prochain lot ~60s)``.
    """
    entries = list((inventory_items or {}).values())
    count = len(entries)
    if count == 0:
        return ""
    total = 0.0
    review = 0
    for entry in entries:
        est = entry.get("est") if isinstance(entry, dict) else None
        if est is None:
            continue
        if estimate_needs_review(est):
            review += 1
        try:
            value = estimate_sell_value_chaos(est, divine_to_chaos, exalted_to_chaos)
        except Exception:
            value = 0.0
        if value > 0.0 and math.isfinite(value):
            total += value
    reliable = count - review
    plural = "s" if count > 1 else ""
    parts = [
        f"Inventaire : {count} Waystone{plural}",
        f"total ≈ {format_amount(total)}c",
    ]
    if (
        visited_count is not None
        and total_cells is not None
        and int(total_cells) > 0
    ):
        visited_clamped = max(0, min(int(visited_count), int(total_cells)))
        parts.append(f"cases {visited_clamped}/{int(total_cells)}")
    parts.append(f"Fiable {reliable}")
    parts.append(f"À vérifier {review}")
    try:
        pending = max(0, int(pending_live))
    except (TypeError, ValueError):
        pending = 0
    live_txt = f"file live {pending}"
    if pending > 0 and next_batch_seconds is not None:
        try:
            delay = max(0, int(round(float(next_batch_seconds))))
        except (TypeError, ValueError):
            delay = None
        if delay is not None:
            live_txt += f" (prochain lot ~{delay}s)"
    parts.append(live_txt)
    return " · ".join(parts)


def _format_percent_value(value: Any, *, fraction: bool = False) -> str:
    if isinstance(value, bool) or value is None:
        return "—"
    try:
        num = float(value)
    except (TypeError, ValueError):
        return "—"
    if not math.isfinite(num):
        return "—"
    if fraction and num <= 1.0:
        num *= 100.0
    num = max(0.0, num)
    if abs(num - round(num)) < 0.05:
        return f"{int(round(num))}%"
    return f"{num:.1f}%"


def format_calibration_stats(stats: Any) -> str:
    """Human-readable local-vs-live calibration summary (graceful when empty)."""
    prefix = "Calibration local ↔ live : "
    if not isinstance(stats, dict):
        return prefix + "indisponible."
    try:
        count = int(stats.get("count") or 0)
    except (TypeError, ValueError):
        count = 0
    if count <= 0:
        return prefix + "aucune comparaison pour l'instant."
    within_txt = _format_percent_value(stats.get("within_15pct"), fraction=True)
    median_txt = _format_percent_value(stats.get("median_abs_pct_error"))
    parts = [
        f"{count} comparaison(s)",
        f"accord ±15% : {within_txt}",
        f"erreur médiane : {median_txt}",
    ]
    by_conf = stats.get("by_confidence")
    if not isinstance(by_conf, dict):
        by_conf = {}
    for level in CONFIDENCE_LEVELS:
        bucket = by_conf.get(level)
        if not isinstance(bucket, dict):
            parts.append(f"{level} 0")
            continue
        try:
            bucket_count = int(bucket.get("count") or 0)
        except (TypeError, ValueError):
            bucket_count = 0
        if bucket_count <= 0:
            parts.append(f"{level} 0")
            continue
        bucket_within = _format_percent_value(
            bucket.get("within_15pct"), fraction=True
        )
        parts.append(f"{level} {bucket_count} (accord {bucket_within})")
    return prefix + " · ".join(parts)


def format_selftest_summary(
    *,
    routes_count: int,
    inventory_calibrated: bool,
    toast_position: dict[str, Any] | None,
    version: str = APP_VERSION,
    mod_count_filter: bool = False,
) -> str:
    """Modest local self-test lines for the diagnostics dialog."""
    pos_txt = "auto"
    if isinstance(toast_position, dict):
        x = toast_position.get("x")
        y = toast_position.get("y")
        if (
            not isinstance(x, bool)
            and not isinstance(y, bool)
            and isinstance(x, int)
            and isinstance(y, int)
        ):
            pos_txt = f"({x},{y})"
    return "\n".join(
        (
            f"Routes configurées : {int(routes_count)}",
            f"Inventaire calibré : {'oui' if inventory_calibrated else 'non'}",
            f"Toast Ctrl+C : {pos_txt}",
            f"Filtre nombre de mods : {'oui' if mod_count_filter else 'non'}",
            f"Version : {version}",
        )
    )


def format_scan_age(seconds: float) -> str:
    sec = max(0, int(seconds))
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60} min"
    if sec < 86400:
        hours, rem = divmod(sec, 3600)
        minutes = rem // 60
        return f"{hours} h {minutes:02d}" if minutes else f"{hours} h"
    days, rem = divmod(sec, 86400)
    hours = rem // 3600
    return f"{days} j {hours:02d}" if hours else f"{days} j"


def format_scan_banner(
    *,
    in_progress: bool,
    restored: bool,
    last_scan_at: float | None,
    now: float,
    tab: str,
    count: int,
    unverified: int,
    finished: bool = False,
) -> str:
    tab_txt = f" — onglet « {tab} »" if tab else ""
    if in_progress:
        return f"Analyse en cours{tab_txt}..."
    if finished and not restored and last_scan_at is not None:
        age_txt = format_scan_age(max(0.0, now - last_scan_at))
        if count > 0:
            unv_txt = f"{unverified} à vérifier" if unverified else "0 à vérifier"
            return (
                f"✅ ANALYSE TERMINÉE — {count} Waystone(s){tab_txt} · "
                f"il y a {age_txt} · {unv_txt}"
            )
        return f"✅ ANALYSE TERMINÉE — aucun Waystone{tab_txt} · il y a {age_txt}"
    if last_scan_at is None:
        if count > 0 and restored:
            unv_txt = (
                f" · {unverified} à vérifier"
                if unverified
                else " · rien à vérifier"
            )
            return (
                f"Analyse restaurée : {count} Waystone(s){tab_txt} · âge non daté"
                f"{unv_txt} · non revérifié en ligne"
            )
        if tab:
            return (
                f"Onglet « {tab} » non analysé — lancez « Analyser » "
                "ou « Tout analyser »."
            )
        return "Aucune analyse en mémoire — analysez un onglet ou faites Ctrl+C sur une Waystone."
    age_txt = format_scan_age(max(0.0, now - last_scan_at))
    unv_txt = f"{unverified} à vérifier" if unverified else "0 à vérifier"
    prefix = "Analyse restaurée" if restored else "Dernière analyse"
    restored_note = " · non revérifié en ligne" if restored else ""
    return (
        f"{prefix} : {count} Waystone(s){tab_txt} · il y a {age_txt} · "
        f"{unv_txt}{restored_note}"
    )


def format_scan_completion_summary(tab: str, count: int, unverified: int) -> str:
    """Human-readable completion summary for a single-tab scan."""
    try:
        count_i = int(count)
    except (TypeError, ValueError):
        count_i = 0
    try:
        unverified_i = int(unverified)
    except (TypeError, ValueError):
        unverified_i = 0
    clean_tab = str(tab or "").strip()
    prefix = f"Onglet « {clean_tab} »" if clean_tab else "Onglet"
    return (
        f"{prefix} : {count_i} Waystone(s) classée(s) "
        f"({unverified_i} à vérifier)."
    )


def format_scan_all_completion_summary(
    completed: int,
    total: int,
    failed: int,
    cancelled: bool,
) -> tuple[str, str]:
    """Return ``(toast_title, status_text)`` for a scan-all completion."""
    try:
        completed_i = max(0, int(completed))
    except (TypeError, ValueError):
        completed_i = 0
    try:
        total_i = max(0, int(total))
    except (TypeError, ValueError):
        total_i = 0
    try:
        failed_i = max(0, int(failed))
    except (TypeError, ValueError):
        failed_i = 0
    summary = f"{completed_i}/{total_i} onglet(s) analysé(s)"
    if failed_i > 0:
        summary += f" · {failed_i} erreur(s)"
    if cancelled:
        return ("Analyse annulée", summary)
    if failed_i > 0:
        return ("⚠ Analyse terminée avec erreurs", summary)
    return ("✅ Analyse terminée", summary)


def format_restored_status(
    count: int,
    tab: str,
    saved_at: float,
    now: float,
    unverified: int = 0,
) -> str:
    age_txt = format_scan_age(max(0.0, now - saved_at)) if saved_at > 0 else "âge non daté"
    tab_txt = f" — onglet « {tab} »" if tab else ""
    unv_txt = f" · {unverified} à vérifier" if unverified else ""
    return (
        f"Dernière analyse restaurée : {count} Waystones{tab_txt} · il y a {age_txt}"
        f"{unv_txt} (non revérifié en ligne)."
    )


def rescale_stash_for_screen(
    stash: dict[str, Any],
    screen_w: int,
    screen_h: int,
) -> tuple[dict[str, Any], bool]:
    """Uniformly rescale a calibrated stash for a new screen and clamp to its bounds.

    A single factor min(rx, ry) is used for x/y/width/height so square stash cells
    remain square. Returns (new_stash, changed).
    """
    new_stash = dict(stash)
    changed = False
    try:
        saved_w = int(stash.get("screen_width") or 0)
        saved_h = int(stash.get("screen_height") or 0)
    except (TypeError, ValueError):
        saved_w = saved_h = 0

    if saved_w > 0 and saved_h > 0 and (saved_w != screen_w or saved_h != screen_h):
        rx = screen_w / float(saved_w)
        ry = screen_h / float(saved_h)
        factor = min(rx, ry) if min(rx, ry) > 0 else 1.0
        for key, default in (("x", 16), ("y", 160), ("width", 632), ("height", 632)):
            try:
                val = float(stash.get(key, default)) * factor
            except (TypeError, ValueError):
                val = float(default)
            new_stash[key] = int(round(val))
        new_stash["screen_width"] = screen_w
        new_stash["screen_height"] = screen_h
        changed = True
    elif saved_w <= 0 or saved_h <= 0:
        new_stash["screen_width"] = screen_w
        new_stash["screen_height"] = screen_h
        changed = True

    if screen_w > 0 and screen_h > 0:
        try:
            x = int(new_stash.get("x", 16))
            y = int(new_stash.get("y", 160))
            w = max(120, int(new_stash.get("width", 632)))
            h = max(120, int(new_stash.get("height", 632)))
        except (TypeError, ValueError):
            x, y, w, h = 16, 160, 632, 632
        if w > screen_w or h > screen_h:
            shrink = min(screen_w / float(w), screen_h / float(h))
            if shrink > 0:
                w = max(120, int(round(w * shrink)))
                h = max(120, int(round(h * shrink)))
        x = max(0, min(x, max(0, screen_w - w)))
        y = max(0, min(y, max(0, screen_h - h)))
        if (
            x != int(new_stash.get("x", 16))
            or y != int(new_stash.get("y", 160))
            or w != int(new_stash.get("width", 632))
            or h != int(new_stash.get("height", 632))
        ):
            new_stash["x"] = x
            new_stash["y"] = y
            new_stash["width"] = w
            new_stash["height"] = h
            changed = True
    return new_stash, changed


def center_toplevel_over_root(win: tk.Toplevel, root: tk.Misc, width: int, height: int) -> None:
    """Center a dialog over the main window, clamped to the visible screen."""
    try:
        root.update_idletasks()
        rx = int(root.winfo_rootx())
        ry = int(root.winfo_rooty())
        rw = int(root.winfo_width())
        rh = int(root.winfo_height())
        if rw <= 1:
            rw = int(root.winfo_screenwidth())
        if rh <= 1:
            rh = int(root.winfo_screenheight())
        sw = int(win.winfo_screenwidth())
        sh = int(win.winfo_screenheight())
        x = rx + (rw - width) // 2
        y = ry + (rh - height) // 2
        x = max(0, min(x, max(0, sw - width)))
        y = max(0, min(y, max(0, sh - height)))
        win.geometry(f"{width}x{height}+{x}+{y}")
    except Exception:
        try:
            win.geometry(f"{width}x{height}")
        except Exception:
            pass


class FlowFrame(tk.Frame):
    """Container that lays children left-to-right and wraps them onto rows.

    Children are created with ``FlowFrame`` as parent and registered via
    :meth:`add`. On every width change the frame reflows its children using
    :func:`wrap_flow_rows`, so every control stays visible and clickable
    regardless of the available width.
    """

    def __init__(self, master: Any = None, *, hgap: int = 6, vgap: int = 6, **kwargs: Any) -> None:
        super().__init__(master, **kwargs)
        self.flow_hgap = max(0, _coerce_finite_int(hgap, 6))
        self.flow_vgap = max(0, _coerce_finite_int(vgap, 6))
        self._flow_children: list[tk.Widget] = []
        self._flow_pending = False
        self._flow_last_width = -1
        self.bind("<Configure>", self._on_flow_configure, add="+")

    def add(self, widget: tk.Widget) -> tk.Widget:
        """Register a child widget (created with this frame as parent)."""
        if widget not in self._flow_children:
            self._flow_children.append(widget)
        self._schedule_flow_reflow()
        return widget

    def remove(self, widget: tk.Widget) -> None:
        """Unregister a child widget (does not destroy it)."""
        if widget in self._flow_children:
            self._flow_children.remove(widget)
            try:
                widget.grid_forget()
            except Exception:
                pass
            self._schedule_flow_reflow()

    def _schedule_flow_reflow(self) -> None:
        if self._flow_pending:
            return
        self._flow_pending = True
        try:
            self.after_idle(self._flow_reflow)
        except Exception:
            self._flow_pending = False
            self._flow_reflow()

    def _on_flow_configure(self, event: Any) -> None:
        width = int(getattr(event, "width", 0) or 0)
        if width == self._flow_last_width:
            return
        self._schedule_flow_reflow()

    def _flow_reflow(self) -> None:
        self._flow_pending = False
        if not self._flow_children:
            return
        try:
            width = int(self.winfo_width())
        except Exception:
            width = 0
        if width <= 1:
            try:
                width = int(self.winfo_reqwidth())
            except Exception:
                width = 0
        if width <= 0:
            width = 640
        self._flow_last_width = width
        widths: list[int] = []
        for widget in self._flow_children:
            try:
                req = int(widget.winfo_reqwidth())
            except Exception:
                req = 0
            widths.append(max(0, req))
        rows = wrap_flow_rows(widths, width, self.flow_hgap)
        for widget in self._flow_children:
            try:
                widget.grid_forget()
            except Exception:
                pass
        for row_idx, row in enumerate(rows):
            for col_idx, child_idx in enumerate(row):
                try:
                    widget = self._flow_children[child_idx]
                except IndexError:
                    continue
                try:
                    widget.grid(
                        row=row_idx,
                        column=col_idx,
                        sticky="w",
                        padx=(0, self.flow_hgap),
                        pady=(0, self.flow_vgap),
                    )
                except Exception:
                    pass


class ProxyManagerDialog:
    """Manage external IP routes: masked list, add via paste, delete external."""

    WIDTH = 780
    HEIGHT = 680

    def __init__(self, app: WaystoneOracleApp) -> None:
        self.app = app
        self._closing = False
        self._row_by_iid: dict[str, dict[str, Any]] = {}
        self.win = tk.Toplevel(app.root)
        self.win.title("IP externes (proxies) — WaystoneOracle")
        self.win.configure(bg="#111827")
        sw, sh = _query_screen_size(app.root)
        self._fitted_w, self._fitted_h = compute_fitted_window_size(
            sw, sh, self.WIDTH, self.HEIGHT, min_w=560, min_h=460, margin_w=80, margin_h=100
        )
        self.win.geometry(f"{self._fitted_w}x{self._fitted_h}")
        self.win.minsize(min(560, self._fitted_w), min(420, self._fitted_h))
        self.win.transient(app.root)
        self.win.protocol("WM_DELETE_WINDOW", self.close)
        self.win.bind("<Escape>", lambda _e: self.close())
        self.var_summary = tk.StringVar(value="")
        self.var_status = tk.StringVar(value="")
        self._build()
        self.refresh()
        center_toplevel_over_root(self.win, app.root, self._fitted_w, self._fitted_h)
        try:
            self.win.grab_set()
        except tk.TclError:
            pass
        try:
            self.win.lift()
            self.win.focus_force()
        except tk.TclError:
            pass

    def _build(self) -> None:
        body = tk.Frame(self.win, bg="#111827", padx=16, pady=12)
        body.pack(fill=tk.BOTH, expand=True)

        tk.Label(
            body,
            text="IP externes (proxies HTTP/HTTPS)",
            bg="#111827",
            fg="#F8FAFC",
            font=("Segoe UI", 12, "bold"),
        ).pack(anchor="w")
        tk.Label(
            body,
            text=(
                "Les IP externes (proxies) permettent de répartir les recherches de prix, "
                "de scanner plus vite et d'éviter de partager les limites de votre propre "
                "connexion. La connexion directe reste toujours disponible en secours."
            ),
            bg="#111827",
            fg="#CBD5E1",
            font=("Segoe UI", 9),
            wraplength=720,
            justify=tk.LEFT,
            anchor="w",
        ).pack(fill=tk.X, pady=(4, 8))

        summary_row = tk.Frame(body, bg="#111827")
        summary_row.pack(fill=tk.X, pady=(0, 6))
        tk.Label(
            summary_row,
            text="Routes actuelles :",
            bg="#111827",
            fg="#94A3B8",
            font=("Segoe UI", 9, "bold"),
        ).pack(side=tk.LEFT)
        tk.Label(
            summary_row,
            textvariable=self.var_summary,
            bg="#111827",
            fg="#38BDF8",
            font=("Segoe UI", 9),
            anchor="w",
        ).pack(side=tk.LEFT, padx=(8, 0))

        tree_holder = tk.Frame(body, bg="#111827")
        tree_holder.pack(fill=tk.BOTH, expand=True, pady=(0, 4))
        self.tree = ttk.Treeview(
            tree_holder,
            columns=("proxy", "priority", "kind"),
            show="tree headings",
            height=7,
            selectmode="browse",
        )
        self.tree.heading("#0", text="Route")
        self.tree.heading("proxy", text="Proxy (mot de passe masqué)")
        self.tree.heading("priority", text="Priorité")
        self.tree.heading("kind", text="Type")
        self.tree.column("#0", width=110, anchor="w")
        self.tree.column("proxy", width=340, anchor="w")
        self.tree.column("priority", width=70, anchor="center")
        self.tree.column("kind", width=90, anchor="center")
        tree_scroll = ttk.Scrollbar(tree_holder, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=tree_scroll.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        tree_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        del_row = tk.Frame(body, bg="#111827")
        del_row.pack(fill=tk.X, pady=(0, 10))
        tk.Button(
            del_row,
            text="Supprimer la route sélectionnée",
            bg="#7F1D1D",
            fg="#FEE2E2",
            relief=tk.FLAT,
            padx=10,
            pady=4,
            font=("Segoe UI", 9),
            cursor="hand2",
            command=self._delete_selected,
        ).pack(side=tk.LEFT)
        tk.Label(
            del_row,
            text="La connexion directe ne peut pas être supprimée.",
            bg="#111827",
            fg="#64748B",
            font=("Segoe UI", 8),
        ).pack(side=tk.LEFT, padx=(10, 0))

        tk.Label(
            body,
            text="Ajouter des IP externes (collez-en une ou plusieurs, une par ligne) :",
            bg="#111827",
            fg="#F8FAFC",
            font=("Segoe UI", 10, "bold"),
        ).pack(anchor="w", pady=(0, 2))
        examples = str(getattr(proxy_setup, "PROXY_FORMAT_EXAMPLES", ""))
        tk.Label(
            body,
            text=(
                f"{examples}\n"
                "Exemples : host:port:user:pass · host:port · user:pass@host:port · "
                "http://user:pass@host:port\n"
                "SOCKS (socks4/socks5) non pris en charge — utilisez uniquement HTTP/HTTPS."
            ),
            bg="#111827",
            fg="#94A3B8",
            font=("Segoe UI", 8),
            wraplength=720,
            justify=tk.LEFT,
            anchor="w",
        ).pack(fill=tk.X, pady=(0, 4))
        self.text = scrolledtext.ScrolledText(
            body,
            height=7,
            bg="#0F172A",
            fg="#F8FAFC",
            insertbackground="#F8FAFC",
            relief=tk.FLAT,
            wrap=tk.WORD,
            font=("Consolas", 9),
        )
        self.text.pack(fill=tk.BOTH, expand=True, pady=(0, 6))

        add_row = tk.Frame(body, bg="#111827")
        add_row.pack(fill=tk.X, pady=(0, 4))
        tk.Button(
            add_row,
            text="Ajouter les IP",
            bg="#F59E0B",
            fg="#111827",
            relief=tk.FLAT,
            padx=14,
            pady=5,
            font=("Segoe UI", 9, "bold"),
            cursor="hand2",
            command=self._add_from_text,
        ).pack(side=tk.LEFT)
        tk.Label(
            add_row,
            text="Les mots de passe ne sont jamais affichés ensuite.",
            bg="#111827",
            fg="#64748B",
            font=("Segoe UI", 8),
        ).pack(side=tk.LEFT, padx=(10, 0))

        self.lbl_status = tk.Label(
            body,
            textvariable=self.var_status,
            bg="#111827",
            fg="#CBD5E1",
            font=("Segoe UI", 9),
            wraplength=720,
            justify=tk.LEFT,
            anchor="w",
        )
        self.lbl_status.pack(fill=tk.X, pady=(2, 8))

        footer = tk.Frame(self.win, bg="#111827", padx=16, pady=8)
        footer.pack(fill=tk.X, side=tk.BOTTOM)
        tk.Button(
            footer,
            text="Fermer",
            bg="#334155",
            fg="#F8FAFC",
            relief=tk.FLAT,
            padx=14,
            pady=4,
            font=("Segoe UI", 9, "bold"),
            cursor="hand2",
            command=self.close,
        ).pack(side=tk.RIGHT)

    def _set_status(self, text: str, ok: bool) -> None:
        self.var_status.set(text)
        try:
            self.lbl_status.configure(fg="#4ADE80" if ok else "#F87171")
        except tk.TclError:
            pass

    def refresh(self) -> None:
        routes = self.app.config.get("egress_routes", [])
        try:
            self.var_summary.set(proxy_setup.external_route_summary(routes))
        except Exception:
            self.var_summary.set("")
        rows = proxy_route_rows(routes)
        self._row_by_iid = {}
        try:
            for iid in self.tree.get_children():
                self.tree.delete(iid)
            for idx, row in enumerate(rows):
                iid = f"route-{idx}"
                self._row_by_iid[iid] = row
                self.tree.insert(
                    "",
                    tk.END,
                    iid=iid,
                    text=row["id"],
                    values=(row["proxy"], row["priority"], row["kind"]),
                )
        except tk.TclError:
            pass

    def _delete_selected(self) -> None:
        try:
            selection = self.tree.selection()
        except tk.TclError:
            selection = ()
        if not selection:
            self._set_status("Sélectionnez d'abord une route externe à supprimer.", False)
            return
        row = self._row_by_iid.get(selection[0])
        if row is None:
            return
        if not row.get("deletable"):
            self._set_status(
                "La connexion directe (secours) ne peut pas être supprimée.", False
            )
            return
        routes = list(self.app.config.get("egress_routes", []) or [])
        new_routes, removed = proxy_setup.remove_external_route(routes, row["id"])
        if not removed:
            self._set_status("Impossible de supprimer cette route.", False)
            return
        ok, message = self.app._apply_egress_routes_update(new_routes)
        if not ok:
            self._set_status(message, False)
            return
        self.refresh()
        self._set_status(message or f"Route {row['id']} supprimée.", True)

    def _add_from_text(self) -> None:
        text = self.text.get("1.0", tk.END).strip()
        if not text:
            self._set_status("Collez au moins une IP externe (une par ligne).", False)
            return
        parsed = proxy_setup.parse_proxy_lines(text)
        feedback = format_proxy_parse_feedback(parsed)
        if parsed.errors:
            errors = format_proxy_parse_errors(parsed)
            self._set_status(f"{feedback}\n{errors}", False)
            return
        if not parsed.specs:
            self._set_status(
                f"{feedback} — aucune IP valide reconnue. Vérifiez le format.", False
            )
            return
        routes = list(self.app.config.get("egress_routes", []) or [])
        new_routes, added, duplicates = plan_proxy_add(routes, parsed)
        if added <= 0:
            dup_txt = (
                f"{duplicates} {_plural(duplicates, 'doublon')} déjà présent(s)."
                if duplicates
                else "Aucune nouvelle IP."
            )
            self._set_status(f"Aucune IP ajoutée — {dup_txt}", False)
            return
        ok, message = self.app._apply_egress_routes_update(new_routes)
        if not ok:
            self._set_status(message, False)
            return
        try:
            self.text.delete("1.0", tk.END)
        except tk.TclError:
            pass
        self.refresh()
        parts = [f"{added} IP externe(s) ajoutée(s) — prêtes."]
        if duplicates:
            parts.append(f"{duplicates} {_plural(duplicates, 'doublon')} ignoré(s).")
        self._set_status(" ".join(parts), True)
        try:
            self.app.var_status.set(parts[0])
        except Exception:
            pass

    def close(self) -> None:
        if self._closing:
            return
        self._closing = True
        try:
            self.win.grab_release()
        except tk.TclError:
            pass
        try:
            self.win.destroy()
        except tk.TclError:
            pass
        try:
            self.app._on_proxy_manager_closed(self)
        except Exception:
            pass


class WaystoneOracleApp:
    def __init__(self, app_dir: Path, start_minimized: bool = False) -> None:
        self.app_dir = app_dir
        self.config_path = app_dir / "config.json"
        self.cache_dir = app_dir / "cache"
        self.scan_snapshot_path = self.cache_dir / "last_scan.json"
        self.tab_cache_path = self.cache_dir / "tabs_last_scan.json"
        self.config = load_config(self.config_path)

        # Sync startup checkbox with actual Windows Registry state
        self.config["start_with_windows"] = is_windows_startup_enabled()

        self.ui_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.rate_limiter = build_egress_pool(
            self.config,
            self.cache_dir,
            on_wait=self._on_rate_wait,
        )
        self.trade_client = Trade2Client(self.config, self.cache_dir, rate_limiter=self.rate_limiter)
        self.market_store = MarketStore(self.cache_dir / "market.db")
        self.pricer = WaystonePricer(self.config, self.trade_client, self.market_store)

        self.estimates: list[PriceEstimate] = []
        self.scanned_items: list[Any] = []
        self.selected_estimate: PriceEstimate | None = None
        self._busy = False
        self._busy_action: str | None = None
        self._warmer_busy = False
        self._warmer_batch_done = False
        self._warmer_status_notified = ""
        self._closing = False
        self._last_clipboard_text = ""
        self._last_clipboard_seq = 0
        self._route_status_cache: dict[str, Any] = {}
        self._hotkey_watcher: Any = None
        self._clipboard_gen = 0
        self._clipboard_history: list[dict[str, Any]] = []
        configured = configured_tabs_from_config(self.config)
        legacy_tab = str(self.config.get("temp_tab_name") or "").strip()
        self._active_tab: str | None = (
            legacy_tab if legacy_tab in configured else (configured[0] if configured else None)
        )

        # Per-tab result cache (separate from global last_scan snapshot)
        self._tab_cache: dict[str, dict[str, Any]] = load_tab_cache(self.tab_cache_path)

        # Bulk-selling view state
        self._filter_mode = "all"
        self._sort_column: str | None = None
        self._sort_desc = False
        self._updating_tree = False
        self._tree_row_cache: dict[str, tuple[Any, ...]] = {}
        self._last_banner_text = ""
        self._last_banner_style: tuple[str, str] | None = None
        try:
            self._sell_threshold = sell_threshold_value(
                float(self.config.get("sell_threshold_chaos", 0.0))
            )
        except (TypeError, ValueError):
            self._sell_threshold = 0.0

        # Snapshot / scan age state
        self._snapshot_dirty = False
        self._last_scan_at: float | None = None
        self._last_scan_restored = False
        self._last_scan_tab = ""
        self._scan_completion_at: float | None = None
        self._base_window_title: str = "WaystoneOracle"
        self._auto_show_overlay_on_scan_done = False
        self._overlay_user_hidden = False
        self._overlay_tabs_sig: tuple[Any, ...] | None = None
        self._overlay_prefs_sig: tuple[Any, ...] | None = None
        self._scanner_cancel = False
        self._settings_window: tk.Toplevel | None = None
        self._diagnostics_window: tk.Toplevel | None = None
        self._onboarding_window: tk.Toplevel | None = None
        self._onboarding_after_id: Any = None
        self._setup_window: tk.Toplevel | None = None
        self._setup_after_id: Any = None
        self._setup_cal_after_id: Any = None
        self._setup_step_index = 0
        self._setup_open = False
        self._setup_step_frames: list[Any] = []
        self._setup_detect_in_progress = False
        self._setup_detected_tabs: list[str] = []
        self._setup_existing_routes: list[Any] = []
        self._setup_has_existing_external = False
        self._setup_routes: list[Any] | None = None
        self._setup_status_label: Any = None
        self._setup_detect_status_label: Any = None
        self._setup_prev_btn: tk.Button | None = None
        self._setup_next_btn: tk.Button | None = None
        self._setup_skip_btn: tk.Button | None = None
        self._setup_detect_btn: tk.Button | None = None
        self._setup_detected_combo: Any = None
        self._setup_proxy_frame: tk.Frame | None = None
        self._setup_proxy_text: Any = None
        self._setup_step_var: tk.StringVar | None = None
        self._setup_status_var: tk.StringVar | None = None
        self._setup_account_var: tk.StringVar | None = None
        self._setup_tab_var: tk.StringVar | None = None
        self._setup_detect_status_var: tk.StringVar | None = None
        self._setup_detected_choice_var: tk.StringVar | None = None
        self._setup_connection_var: tk.StringVar | None = None
        self._setup_grid_var: tk.StringVar | None = None
        self._setup_calibrate_var: tk.BooleanVar | None = None
        self._setup_summary_var: tk.StringVar | None = None
        self._setup_wrap_labels: list[Any] = []
        self._proxy_manager_window: tk.Toplevel | None = None
        self._proxy_manager_dialog: ProxyManagerDialog | None = None
        self._settings_tabs_list: tk.Listbox | None = None
        self._settings_feedback_token = 0
        self._scan_all_current_tab = ""
        self._scan_all_failures: list[str] = []

        self._discord_watcher: Any = None
        self._discord_watcher_sig: tuple[Any, ...] | None = None
        self._discord_bridge: Any = None
        self._discord_bridge_sig: tuple[Any, ...] | None = None
        self._discord_history: list[dict[str, Any]] = []
        self._discord_pending_notices: list[dict[str, Any]] = []
        self._discord_beep_enabled = True
        self._settings_discord_history_list: tk.Listbox | None = None
        self._settings_discord_token_entry: tk.Entry | None = None
        self._settings_discord_token_label: tk.Label | None = None
        self._settings_discord_interval_entry: tk.Entry | None = None
        self._settings_discord_extension_frame: tk.Frame | None = None
        self._settings_discord_mode_row: tk.Frame | None = None
        self._settings_discord_bridge_after_id: Any = None

        # Inventory hover-scan mode state (scanner driven by Tk after-loop).
        self._inventory_hover_enabled = False
        self._inventory_scanner: Any = None
        self._inventory_hover_after_id: Any = None
        self._inventory_tick_error_reported = False
        self._inventory_cal_window: Any = None
        self._inventory_list_window: tk.Toplevel | None = None
        self._inventory_list_tree: Any = None
        self._inventory_list_summary_var: tk.StringVar | None = None
        self._inventory_list_updating = False
        self._inventory_last_capture_at: float | None = None
        self._inventory_overlay_shown_at: float | None = None
        self._inventory_idle_after_id: Any = None
        self._inventory_timeout_warned = False
        self._hotkey_actions_after_id: Any = None
        self._inventory_region: Any = normalize_inventory_region(
            self.config.get("inventory_overlay")
        )
        self.inventory_items: dict[str, dict[str, Any]] = {}
        self._inventory_live_pending: list[str] = []
        self._inventory_live_queued: set[str] = set()
        self._inventory_live_started: set[str] = set()
        self._inventory_live_busy = False
        self._inventory_live_busy_gen: int | None = None
        self._inventory_live_generation = 0
        self._inventory_live_initial_done = False
        self._inventory_live_inflight: set[str] = set()
        self._inventory_live_followup_after_id: Any = None
        self._inventory_live_next_batch_at: float | None = None
        self._inventory_progress_visited = 0
        self._inventory_progress_total = 0
        self._inventory_list_filter_mode = "all"
        self._inventory_list_filter_var: tk.StringVar | None = None

        # Updater state (background check/install; UI only via ui_queue).
        self._update_check_in_progress = False
        self._update_install_in_progress = False
        self._available_update: Any = None
        self._auto_update_after_id: Any = None

        self.root = tk.Tk()
        self.root.title("WaystoneOracle V2 — Table Locale & Bornes Monotones (PoE 2 v1.0)")
        try:
            self._base_window_title = str(
                self.root.title() or "WaystoneOracle V2 — Table Locale & Bornes Monotones (PoE 2 v1.0)"
            )
        except Exception:
            self._base_window_title = "WaystoneOracle V2 — Table Locale & Bornes Monotones (PoE 2 v1.0)"
        _sw, _sh = _query_screen_size(self.root)
        _win_w, _win_h = compute_fitted_window_size(
            _sw,
            _sh,
            1320,
            880,
            min_w=780,
            min_h=520,
            margin_w=60,
            margin_h=120,
        )
        self.root.minsize(min(780, _win_w), min(520, _win_h))
        self.root.resizable(True, True)
        center_window_on_screen(self.root, self.root, _win_w, _win_h)
        self.root.configure(bg="#0F172A")
        self.root.report_callback_exception = self._on_tk_exception
        self._auto_scale_stash_for_screen()

        self.overlay = StashOverlayWindow(self.root, self.config.get("stash", {}))
        self.inventory_overlay = InventoryOverlayWindow(self.root)
        if self._inventory_region is not None:
            self._inventory_overlay_set_region(self._inventory_region)
        self.toast = ClipboardToastWindow(
            self.root,
            position=toast_position_from_config(self.config),
            on_position_change=self._on_toast_position_change,
            on_position_reset=self._on_toast_position_reset,
        )
        self._cal_window: CalibrationWindow | None = None

        self._build_ui()
        ui_theme.dark_title_bar(self.root)
        self._update_empty_state()
        self._apply_discord_watch_config()
        self._start_hotkey_watcher()
        if self._active_tab is None:
            tabs = self._configured_tabs()
            if tabs:
                self._active_tab = tabs[0]
        self._refresh_table_stats()
        self._broadcast_display_preferences()
        self._apply_sell_threshold_to_overlay()
        self._rebuild_tab_buttons()
        self._sync_overlay_tabs(force=True)
        self._update_scan_banner()
        self._refresh_routes_status()
        restored = self._restore_last_scan()
        if not restored and self._active_tab:
            self._show_tab_view(self._active_tab)
        self._refresh_clipboard_history_view()
        # Recalibration remains available discreetly (no visible toolbar button).
        self.root.bind_all("<Control-Alt-c>", lambda _e: self._open_calibration())
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        if start_minimized:
            self.root.iconify()

        self._queue_after_id = self.root.after(
            UI_QUEUE_POLL_MS, self._drain_ui_queue
        )
        self._clip_after_id = self.root.after(CLIPBOARD_FIRST_POLL_MS, self._poll_clipboard)
        # First idle cache check 15s after boot, then every `warmer_interval_seconds` (default 120s)
        self._warmer_after_id = self.root.after(15000, self._tick_anchor_warmer)
        # Auto-refresh Divine/Exalted -> Chaos rates shortly after boot (background thread)
        self._rates_after_id = self.root.after(1500, self._start_rates_refresh)
        # Live per-IP rate-limit status panel refresh
        self._routes_after_id = self.root.after(1000, self._tick_routes_status)
        # First-run interactive setup wizard (only when not minimized and not closing).
        # The old external-IP onboarding wizard is no longer auto-scheduled: the
        # setup wizard configures the connection and sets onboarding_completed.
        if should_show_setup_onboarding(self.config, start_minimized, self._closing):
            self._setup_after_id = self.root.after(
                ONBOARDING_DELAY_MS, self._maybe_show_setup_onboarding
            )
        # "What's new" panel, once after each update. A first-time user gets the
        # setup wizard instead: nothing is new to them.
        self._whats_new_after_id = None
        if should_show_setup_onboarding(self.config, False, self._closing):
            whats_new.write_seen(self.cache_dir, APP_VERSION)
        elif not start_minimized:
            self._whats_new_after_id = self.root.after(900, self._show_whats_new)
        # Silent startup update check (opt-out via check_updates_on_startup).
        self._auto_update_after_id = self.root.after(4000, self._auto_check_updates)

    # ------------------------------------------------------------------
    # Error handling / logging
    # ------------------------------------------------------------------

    def _log_ui_error(
        self,
        context: str,
        exc_type: type[BaseException],
        exc_value: BaseException,
        exc_tb: Any,
    ) -> None:
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            log_path = self.cache_dir / "ui_errors.log"
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(
                    f"[{datetime.datetime.now().isoformat(timespec='seconds')}] "
                    f"{context}: {exc_type.__name__}: {exc_value}\n"
                )
                traceback.print_exception(exc_type, exc_value, exc_tb, file=fh)
        except Exception:
            pass

    def _report_ui_error(self, context: str, exc: BaseException) -> None:
        self._log_ui_error(context, type(exc), exc, exc.__traceback__)
        try:
            if hasattr(self, "var_status"):
                self.var_status.set(
                    f"Erreur interface ({context}) : {exc} — détails dans cache/ui_errors.log."
                )
        except Exception:
            pass

    def _on_tk_exception(
        self,
        exc_type: type[BaseException],
        exc_value: BaseException,
        exc_tb: Any,
    ) -> None:
        self._log_ui_error("callback Tk", exc_type, exc_value, exc_tb)
        try:
            traceback.print_exception(exc_type, exc_value, exc_tb)
        except Exception:
            pass
        try:
            if hasattr(self, "var_status"):
                self.var_status.set(
                    f"Erreur interface : {exc_value} — détails dans cache/ui_errors.log."
                )
        except Exception:
            pass

    def _save_config_safe(self) -> bool:
        try:
            save_config(self.config_path, self.config)
            return True
        except Exception as exc:
            self._report_ui_error("sauvegarde config", exc)
            return False

    def _set_toast_position_config(self, x: int | None, y: int | None) -> bool:
        """Persist the Ctrl+C toast position silently (never noisy on failure)."""
        cfg = getattr(self, "config", None)
        if not isinstance(cfg, dict):
            cfg = {}
            self.config = cfg
        cfg["toast_position"] = {"x": x, "y": y}
        if getattr(self, "_closing", False):
            return False
        save = getattr(self, "_save_config_safe", None)
        if not callable(save):
            return False
        try:
            return bool(save())
        except Exception:
            return False

    def _on_toast_position_change(self, x: int, y: int) -> None:
        if isinstance(x, bool) or isinstance(y, bool):
            return
        try:
            px = int(x)
            py = int(y)
        except (TypeError, ValueError, OverflowError):
            return
        self._set_toast_position_config(px, py)

    def _on_toast_position_reset(self) -> None:
        self._set_toast_position_config(None, None)

    def _auto_scale_stash_for_screen(self) -> None:
        """Auto-place the overlay: uniformly rescale calibrated stash and clamp to screen."""
        try:
            screen_w = int(self.root.winfo_screenwidth())
            screen_h = int(self.root.winfo_screenheight())
        except Exception:
            return
        stash = self.config.get("stash")
        if not isinstance(stash, dict):
            stash = {}
        new_stash, changed = rescale_stash_for_screen(stash, screen_w, screen_h)
        self.config["stash"] = new_stash
        if changed:
            try:
                save_config(self.config_path, self.config)
            except Exception:
                pass

    def _on_rate_wait(self, seconds: float, policy: str) -> None:
        self.ui_queue.put(("status", f"Pause rate-limit ({policy}) : {seconds:.1f}s pour protéger votre IP..."))

    # ------------------------------------------------------------------
    # External IP (proxy) setup: onboarding wizard + manager + runtime rebuild
    # ------------------------------------------------------------------

    def _proxy_summary_text(self) -> str:
        try:
            return proxy_setup.external_route_summary(self.config.get("egress_routes", []))
        except Exception:
            return "Aucune IP externe (mode direct)"

    def _refresh_proxy_summary_labels(self) -> None:
        summary = self._proxy_summary_text()
        for attr in ("var_proxy_summary", "var_diag_proxy_summary"):
            var = getattr(self, attr, None)
            if var is not None:
                try:
                    var.set(summary)
                except Exception:
                    pass

    @staticmethod
    def _restore_routes_config(
        config: dict[str, Any], old_routes: Any, old_multi: Any
    ) -> None:
        config["egress_routes"] = old_routes
        config["multi_ip_enabled"] = old_multi

    def _apply_egress_routes_update(self, routes: list[dict[str, Any]]) -> tuple[bool, str]:
        """Persist new egress routes and safely rebuild the runtime networking.

        On any build failure the previous config/routes are restored so the app
        never stays in a half-configured state. Used by onboarding and manager.
        """
        if getattr(self, "_busy", False):
            return (
                False,
                "Impossible de modifier les IP externes pendant une analyse ou une vérification en cours.",
            )
        config = self.config
        old_routes = copy.deepcopy(config.get("egress_routes", []))
        old_multi = config.get("multi_ip_enabled", False)
        try:
            proxy_setup.merge_routes_into_config(config, copy.deepcopy(list(routes or [])))
        except Exception as exc:
            self._restore_routes_config(config, old_routes, old_multi)
            return False, f"Impossible de préparer les IP externes : {exc}"
        try:
            new_pool = build_egress_pool(
                config, self.cache_dir, on_wait=self._on_rate_wait
            )
            new_client = Trade2Client(
                config, self.cache_dir, rate_limiter=new_pool
            )
        except Exception as exc:
            self._restore_routes_config(config, old_routes, old_multi)
            return False, f"Impossible d'appliquer les IP externes : {exc}"
        self.rate_limiter = new_pool
        self.trade_client = new_client
        pricer = getattr(self, "pricer", None)
        if pricer is not None:
            try:
                pricer.trade_client = new_client
            except Exception:
                pass
        saved = True
        try:
            saved = bool(self._save_config_safe())
        except Exception:
            saved = False
        self._refresh_proxy_summary_labels()
        try:
            self._refresh_routes_status()
        except Exception as exc:
            self._report_ui_error("statut routes", exc)
        try:
            count = proxy_setup.external_route_count(config.get("egress_routes", []))
        except Exception:
            count = 0
        if not saved:
            return (
                False,
                f"{count} IP externe(s) active(s) pour cette session, mais l'enregistrement a échoué.",
            )
        if count:
            return True, f"{count} IP externe(s) prête(s) — routage multi-IP activé."
        return True, "Aucune IP externe — retour en mode direct."

    def _maybe_show_onboarding(self) -> None:
        self._onboarding_after_id = None
        if not should_show_onboarding(
            self.config, False, bool(getattr(self, "_closing", False))
        ):
            return
        win = getattr(self, "_onboarding_window", None)
        if win is not None:
            try:
                if win.winfo_exists():
                    win.deiconify()
                    win.lift()
                    win.focus_force()
                    return
            except tk.TclError:
                pass
            self._onboarding_window = None
        self._open_onboarding_wizard()

    def _open_onboarding_wizard(self) -> None:
        win = tk.Toplevel(self.root)
        self._onboarding_window = win
        _sw, _sh = _query_screen_size(self.root)
        width, height = compute_fitted_window_size(
            _sw, _sh, 760, 660, min_w=560, min_h=420, margin_w=80, margin_h=100
        )
        win.title("Bienvenue dans WaystoneOracle — IP externes (proxies)")
        win.configure(bg="#111827")
        win.geometry(f"{width}x{height}")
        win.minsize(min(560, width), min(420, height))
        win.transient(self.root)
        win.protocol("WM_DELETE_WINDOW", self._onboarding_later)
        win.bind("<Escape>", lambda _e: self._onboarding_later())

        self._onboarding_status_var = tk.StringVar(value="")
        footer = tk.Frame(win, bg="#111827", padx=18, pady=10)
        footer.pack(fill=tk.X, side=tk.BOTTOM)
        body = tk.Frame(win, bg="#111827", padx=18, pady=14)
        body.pack(fill=tk.BOTH, expand=True)
        wrap_labels: list[tk.Label] = []

        def _wrap_label(parent: tk.Misc, **kwargs: Any) -> tk.Label:
            label = tk.Label(
                parent,
                wraplength=max(200, width - 48),
                justify=tk.LEFT,
                anchor="w",
                **kwargs,
            )
            wrap_labels.append(label)
            return label

        _wrap_label(
            body,
            text="Bienvenue dans WaystoneOracle — IP externes (proxies)",
            bg="#111827",
            fg="#F8FAFC",
            font=("Segoe UI", 13, "bold"),
        ).pack(fill=tk.X, pady=(0, 8))
        _wrap_label(
            body,
            text=(
                "Les IP externes (proxies HTTP/HTTPS) permettent à l'application de répartir "
                "les recherches de prix, de scanner plus vite et plus fiablement, et d'éviter "
                "de partager les limites de votre propre connexion. C'est entièrement optionnel : "
                "l'application fonctionne aussi sans elles, en mode direct."
            ),
            bg="#111827",
            fg="#CBD5E1",
            font=("Segoe UI", 9),
        ).pack(fill=tk.X, pady=(0, 6))
        _wrap_label(
            body,
            text=PRODUCT_NOTE_TEXT,
            bg="#111827",
            fg="#FBBF24",
            font=("Segoe UI", 9, "bold"),
        ).pack(fill=tk.X, pady=(0, 10))

        tk.Label(
            body,
            text="Collez vos IP externes ci-dessous (une par ligne) :",
            bg="#111827",
            fg="#F8FAFC",
            font=("Segoe UI", 10, "bold"),
            anchor="w",
            justify=tk.LEFT,
        ).pack(fill=tk.X, pady=(0, 4))
        examples = str(getattr(proxy_setup, "PROXY_FORMAT_EXAMPLES", ""))
        _wrap_label(
            body,
            text=(
                f"Formats acceptés :\n{examples}\n"
                "Exemples : host:port:user:pass · host:port · user:pass@host:port · "
                "http://user:pass@host:port\n"
                "SOCKS (socks4/socks5) non pris en charge — utilisez uniquement HTTP/HTTPS."
            ),
            bg="#111827",
            fg="#94A3B8",
            font=("Segoe UI", 8),
        ).pack(fill=tk.X, pady=(0, 6))

        def _on_onboarding_body_configure(event: Any) -> None:
            try:
                wrap = max(200, int(event.width) - 40)
            except Exception:
                return
            for label in wrap_labels:
                try:
                    label.configure(wraplength=wrap)
                except Exception:
                    pass

        body.bind("<Configure>", _on_onboarding_body_configure)

        placeholder = (
            "Collez ici une ou plusieurs IP externes (une par ligne).\n"
            "Exemple : 203.0.113.10:50100:utilisateur:motdepasse\n"
            "          203.0.113.11:50100"
        )
        self._onboarding_text = scrolledtext.ScrolledText(
            body,
            height=9,
            bg="#0F172A",
            fg="#64748B",
            insertbackground="#F8FAFC",
            relief=tk.FLAT,
            wrap=tk.WORD,
            font=("Consolas", 9),
        )
        self._onboarding_text.pack(fill=tk.BOTH, expand=True, pady=(0, 8))
        self._onboarding_text.insert("1.0", placeholder)

        def _clear_placeholder(_event: Any = None) -> None:
            if self._onboarding_text.get("1.0", "end-1c") == placeholder:
                self._onboarding_text.delete("1.0", tk.END)
                self._onboarding_text.configure(fg="#F8FAFC")

        def _restore_placeholder(_event: Any = None) -> None:
            if not self._onboarding_text.get("1.0", "end-1c").strip():
                self._onboarding_text.insert("1.0", placeholder)
                self._onboarding_text.configure(fg="#64748B")

        self._onboarding_text.bind("<FocusIn>", _clear_placeholder)
        self._onboarding_text.bind("<FocusOut>", _restore_placeholder)
        self._onboarding_placeholder = placeholder

        self._onboarding_status_label = _wrap_label(
            body,
            textvariable=self._onboarding_status_var,
            bg="#111827",
            fg="#CBD5E1",
            font=("Segoe UI", 9),
        )
        self._onboarding_status_label.pack(fill=tk.X, pady=(0, 8))

        buttons = FlowFrame(footer, bg="#111827", hgap=8, vgap=6)
        buttons.pack(fill=tk.X)
        buttons.add(
            tk.Button(
                buttons,
                text="Ajouter ces IP et continuer",
                bg="#F59E0B",
                fg="#111827",
                relief=tk.FLAT,
                padx=14,
                pady=6,
                font=("Segoe UI", 10, "bold"),
                cursor="hand2",
                command=lambda: self._onboarding_apply_proxies(
                    self._onboarding_text_value()
                ),
            )
        )
        buttons.add(
            tk.Button(
                buttons,
                text="Continuer sans IP externe",
                bg="#334155",
                fg="#F8FAFC",
                relief=tk.FLAT,
                padx=12,
                pady=6,
                font=("Segoe UI", 9),
                cursor="hand2",
                command=self._onboarding_continue_direct,
            )
        )
        buttons.add(
            tk.Button(
                buttons,
                text="Plus tard",
                bg="#1E293B",
                fg="#CBD5E1",
                relief=tk.FLAT,
                padx=12,
                pady=6,
                font=("Segoe UI", 9),
                cursor="hand2",
                command=self._onboarding_later,
            )
        )

        center_toplevel_over_root(win, self.root, width, height)
        try:
            win.grab_set()
        except tk.TclError:
            pass
        try:
            win.lift()
            win.focus_force()
        except tk.TclError:
            pass

    def _onboarding_text_value(self) -> str:
        widget = getattr(self, "_onboarding_text", None)
        if widget is None:
            return ""
        try:
            content = widget.get("1.0", "end-1c")
        except tk.TclError:
            return ""
        if content == getattr(self, "_onboarding_placeholder", None):
            return ""
        return content.strip()

    def _set_onboarding_status(self, text: str, ok: bool) -> None:
        var = getattr(self, "_onboarding_status_var", None)
        if var is not None:
            try:
                var.set(text)
            except tk.TclError:
                pass
        label = getattr(self, "_onboarding_status_label", None)
        if label is not None:
            try:
                label.configure(fg="#4ADE80" if ok else "#F87171")
            except tk.TclError:
                pass

    def _onboarding_apply_proxies(self, text: str) -> None:
        parsed = proxy_setup.parse_proxy_lines(text)
        feedback = format_proxy_parse_feedback(parsed)
        if parsed.errors:
            errors = format_proxy_parse_errors(parsed)
            self._set_onboarding_status(
                f"{feedback}\nCorrigez les erreurs avant d'ajouter :\n{errors}", False
            )
            return
        if not parsed.specs:
            self._set_onboarding_status(
                "Collez au moins une IP externe, ou cliquez sur « Continuer sans IP externe ».",
                False,
            )
            return
        routes = list(self.config.get("egress_routes", []) or [])
        new_routes, added, duplicates = plan_proxy_add(routes, parsed)
        ok, message = self._apply_egress_routes_update(new_routes)
        if not ok:
            self._set_onboarding_status(message, False)
            return
        self.config["onboarding_completed"] = True
        saved = self._save_config_safe()
        self._close_onboarding()
        if added > 0:
            status = f"{added} IP externe(s) ajoutée(s) — prêtes."
            if duplicates:
                status += f" {duplicates} {_plural(duplicates, 'doublon')} ignoré(s)."
        else:
            status = "IP externes déjà configurées — prêtes."
        if not saved:
            status += " (enregistrement config échoué)"
        try:
            self.var_status.set(status)
        except Exception:
            pass

    def _onboarding_continue_direct(self) -> None:
        self.config["onboarding_completed"] = True
        saved = self._save_config_safe()
        self._close_onboarding()
        status = (
            "Mode direct sans IP externe — vous pourrez en ajouter plus tard via "
            "« Inventaire et outils › ＋ IP externes » ou Paramètres."
        )
        if not saved:
            status += " (enregistrement config échoué)"
        try:
            self.var_status.set(status)
        except Exception:
            pass

    def _onboarding_later(self) -> None:
        self._close_onboarding()
        try:
            self.var_status.set(
                "Configuration des IP externes reportée — utilisez « Inventaire et outils › ＋ IP externes » "
                "ou Paramètres pour en ajouter plus tard."
            )
        except Exception:
            pass

    def _close_onboarding(self) -> None:
        win = getattr(self, "_onboarding_window", None)
        self._onboarding_window = None
        self._onboarding_text = None
        self._onboarding_status_label = None
        self._onboarding_status_var = None
        if win is not None:
            try:
                win.grab_release()
            except tk.TclError:
                pass
            try:
                win.destroy()
            except tk.TclError:
                pass

    def _setup_is_open(self) -> bool:
        flag = getattr(self, "_setup_open", None)
        if flag is False:
            return False
        win = getattr(self, "_setup_window", None)
        if win is not None:
            try:
                if not win.winfo_exists():
                    return False
            except Exception:
                return False
            return True
        if flag is True:
            return True
        if hasattr(self, "_setup_detect_btn"):
            return getattr(self, "_setup_detect_btn", None) is not None or bool(
                getattr(self, "_setup_step_frames", None)
            )
        return False

    def _setup_get_var_text(self, attr: str, default: str = "") -> str:
        var = getattr(self, attr, None)
        if var is None:
            return default
        try:
            value = var.get()
        except Exception:
            return default
        if value is None:
            return default
        try:
            return str(value).strip()
        except Exception:
            return default

    def _set_setup_status(self, text: str, ok: bool = True) -> None:
        var = getattr(self, "_setup_status_var", None)
        if var is not None:
            try:
                var.set(str(text or ""))
            except Exception:
                pass
        label = getattr(self, "_setup_status_label", None)
        if label is not None:
            if not text:
                color = "#94A3B8"
            else:
                color = "#4ADE80" if ok else "#F87171"
            try:
                label.configure(fg=color)
            except Exception:
                pass

    def _set_setup_detect_status(self, text: str, ok: bool = True) -> None:
        var = getattr(self, "_setup_detect_status_var", None)
        if var is not None:
            try:
                var.set(str(text or ""))
            except Exception:
                pass
        label = getattr(self, "_setup_detect_status_label", None)
        if label is not None:
            try:
                label.configure(fg="#4ADE80" if ok else "#F87171")
            except Exception:
                pass

    def _maybe_show_setup_onboarding(self) -> None:
        self._setup_after_id = None
        if not should_show_setup_onboarding(
            self.config, False, bool(getattr(self, "_closing", False))
        ):
            return
        win = getattr(self, "_setup_window", None)
        if win is not None:
            try:
                if win.winfo_exists():
                    win.deiconify()
                    win.lift()
                    try:
                        win.focus_set()
                    except tk.TclError:
                        pass
                    return
            except tk.TclError:
                pass
            self._setup_window = None
        self._open_setup_onboarding()

    def _open_setup_onboarding(self, start_index: int = 0) -> None:
        existing = getattr(self, "_setup_window", None)
        if existing is not None:
            try:
                if existing.winfo_exists():
                    existing.deiconify()
                    existing.lift()
                    try:
                        existing.grab_set()
                    except tk.TclError:
                        pass
                    self._setup_show_step(start_index)
                    return
            except tk.TclError:
                pass
            self._setup_window = None

        config = getattr(self, "config", None)
        if not isinstance(config, dict):
            config = {}
            self.config = config
        raw_account = config.get("account_name")
        account = raw_account.strip() if isinstance(raw_account, str) else ""
        raw_tabs = config.get("stash_tabs")
        stash_tabs: list[str] = []
        if isinstance(raw_tabs, list):
            for item in raw_tabs:
                if isinstance(item, str) and item.strip():
                    stash_tabs.append(item.strip())
        raw_temp_tab = config.get("temp_tab_name")
        temp_tab = raw_temp_tab.strip() if isinstance(raw_temp_tab, str) else ""
        initial_tab = stash_tabs[0] if stash_tabs else (temp_tab or "~price 1 mirror")
        raw_stash = config.get("stash")
        stash = raw_stash if isinstance(raw_stash, dict) else {}
        initial_grid = stash.get("grid_type")
        if initial_grid not in ("12x12", "24x24"):
            initial_grid = "24x24"
        raw_routes = config.get("egress_routes")
        existing_routes = (
            copy.deepcopy(raw_routes) if isinstance(raw_routes, list) else []
        )
        try:
            ext_count = proxy_setup.external_route_count(existing_routes)
        except Exception:
            ext_count = 0
        self._setup_existing_routes = existing_routes
        self._setup_has_existing_external = ext_count > 0
        self._setup_routes = None
        self._setup_step_index = 0
        self._setup_open = True
        self._setup_detect_in_progress = False
        self._setup_detected_tabs = []

        _sw, _sh = _query_screen_size(self.root)
        width, height = compute_fitted_window_size(
            _sw, _sh, 760, 620, min_w=560, min_h=440, margin_w=80, margin_h=100
        )
        win = tk.Toplevel(self.root)
        self._setup_window = win
        win.title("Assistant de démarrage — WaystoneOracle")
        win.configure(bg="#111827")
        win.geometry(f"{width}x{height}")
        win.minsize(min(560, width), min(440, height))
        win.transient(self.root)
        win.protocol("WM_DELETE_WINDOW", self._setup_skip)
        win.bind("<Escape>", lambda _e: self._setup_skip())

        self._setup_step_var = tk.StringVar(value="")
        self._setup_status_var = tk.StringVar(value="")
        self._setup_status_label = None
        self._setup_wrap_labels: list[Any] = []
        self._setup_account_var = tk.StringVar(value=account)
        self._setup_tab_var = tk.StringVar(value=initial_tab)
        self._setup_detect_status_var = tk.StringVar(value="")
        self._setup_detect_status_label = None
        self._setup_detect_btn = None
        self._setup_detected_combo = None
        self._setup_detected_choice_var = tk.StringVar(value="")
        self._setup_connection_var = tk.StringVar(
            value=("existing" if ext_count > 0 else "direct")
        )
        self._setup_proxy_frame = None
        self._setup_proxy_text = None
        self._setup_grid_var = tk.StringVar(value=initial_grid)
        self._setup_calibrate_var = tk.BooleanVar(value=True)
        self._setup_summary_var = tk.StringVar(value="")

        header = tk.Frame(win, bg="#111827", padx=20, pady=10)
        header.pack(fill=tk.X, side=tk.TOP)
        tk.Label(
            header,
            text="Assistant de démarrage — WaystoneOracle",
            bg="#111827",
            fg="#F59E0B",
            font=("Segoe UI", 11, "bold"),
            anchor="w",
        ).pack(side=tk.LEFT)
        tk.Label(
            header,
            textvariable=self._setup_step_var,
            bg="#111827",
            fg="#94A3B8",
            font=("Segoe UI", 9),
            anchor="e",
        ).pack(side=tk.RIGHT)

        footer = tk.Frame(win, bg="#111827", padx=20, pady=10)
        footer.pack(fill=tk.X, side=tk.BOTTOM)
        self._setup_status_label = tk.Label(
            footer,
            textvariable=self._setup_status_var,
            bg="#111827",
            fg="#94A3B8",
            font=("Segoe UI", 9),
            wraplength=max(200, width - 64),
            justify=tk.LEFT,
            anchor="w",
        )
        self._setup_status_label.pack(fill=tk.X, pady=(0, 6))
        button_row = tk.Frame(footer, bg="#111827")
        button_row.pack(fill=tk.X)
        self._setup_skip_btn = tk.Button(
            button_row,
            text="Passer",
            bg="#1E293B",
            fg="#CBD5E1",
            relief=tk.FLAT,
            padx=12,
            pady=6,
            font=("Segoe UI", 9),
            cursor="hand2",
            command=self._setup_skip,
        )
        self._setup_skip_btn.pack(side=tk.LEFT)
        self._setup_next_btn = tk.Button(
            button_row,
            text="Suivant",
            bg="#F59E0B",
            fg="#111827",
            relief=tk.FLAT,
            padx=14,
            pady=6,
            font=("Segoe UI", 10, "bold"),
            cursor="hand2",
            command=self._setup_next,
        )
        self._setup_next_btn.pack(side=tk.RIGHT, padx=(8, 0))
        self._setup_prev_btn = tk.Button(
            button_row,
            text="Précédent",
            bg="#334155",
            fg="#F8FAFC",
            relief=tk.FLAT,
            padx=12,
            pady=6,
            font=("Segoe UI", 9),
            cursor="hand2",
            command=self._setup_previous,
        )
        self._setup_prev_btn.pack(side=tk.RIGHT)

        body_holder = tk.Frame(win, bg="#111827")
        body_holder.pack(fill=tk.BOTH, expand=True)
        canvas = tk.Canvas(body_holder, bg="#111827", highlightthickness=0, bd=0)
        scrollbar = ttk.Scrollbar(
            body_holder, orient=tk.VERTICAL, command=canvas.yview
        )
        canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        inner = tk.Frame(canvas, bg="#111827", padx=22, pady=16)
        window_id = canvas.create_window((0, 0), window=inner, anchor="nw")
        initial_wrap = max(180, width - 96)

        def _apply_setup_wrap(wrap_width: int) -> None:
            wrap = max(180, int(wrap_width))
            for widget in list(getattr(self, "_setup_wrap_labels", [])):
                try:
                    widget.configure(wraplength=wrap)
                except Exception:
                    pass
            try:
                if self._setup_status_label is not None:
                    self._setup_status_label.configure(wraplength=wrap + 12)
            except Exception:
                pass

        def _fit_width(event: Any) -> None:
            try:
                canvas_width = int(event.width)
            except Exception:
                return
            inner_width = max(200, canvas_width - 8)
            try:
                canvas.itemconfigure(window_id, width=inner_width)
            except Exception:
                pass
            _apply_setup_wrap(inner_width - 44)

        def _sync_scroll(_event: Any = None) -> None:
            try:
                canvas.configure(scrollregion=canvas.bbox("all"))
            except Exception:
                pass

        inner.bind("<Configure>", _sync_scroll)
        canvas.bind("<Configure>", _fit_width)

        def _make_label(parent: Any, **kwargs: Any) -> tk.Label:
            kwargs.setdefault("bg", "#111827")
            kwargs.setdefault("fg", "#CBD5E1")
            kwargs.setdefault("font", ("Segoe UI", 10))
            kwargs.setdefault("justify", tk.LEFT)
            kwargs.setdefault("anchor", "w")
            kwargs["wraplength"] = initial_wrap
            label = tk.Label(parent, **kwargs)
            self._setup_wrap_labels.append(label)
            return label

        self._setup_step_frames = []

        def _add_step() -> tk.Frame:
            frame = tk.Frame(inner, bg="#111827")
            self._setup_step_frames.append(frame)
            return frame

        # Step 1 — Bienvenue
        s1 = _add_step()
        _make_label(
            s1,
            text="Bienvenue dans WaystoneOracle",
            fg="#F8FAFC",
            font=("Segoe UI", 15, "bold"),
        ).pack(fill=tk.X, pady=(0, 10))
        _make_label(
            s1,
            text=(
                "WaystoneOracle trie et estime les Waystones T15/T16 Corrupted avant "
                "leur vente via Ange (Merchant's Tab). Aucun suivi de ventes n'est "
                "effectué."
            ),
        ).pack(fill=tk.X, pady=(0, 8))
        _make_label(
            s1,
            text=(
                "L'application ne clique jamais et n'agit pas dans le jeu. Seule "
                "exception : le survol d'inventaire (Windows, optionnel) envoie "
                "Ctrl+Alt+C, le raccourci de copie du jeu. Chaque prix combine un "
                "palier, une fourchette et un niveau de confiance."
            ),
        ).pack(fill=tk.X, pady=(0, 8))
        _make_label(
            s1,
            text=(
                "Cet assistant configure en environ 1 minute votre compte, votre "
                "onglet cible, votre connexion (directe ou IP externes) et l'overlay. "
                "Cliquez sur « Suivant » pour commencer."
            ),
        ).pack(fill=tk.X, pady=(0, 8))

        # Step 2 — Compte & onglet
        s2 = _add_step()
        _make_label(
            s2,
            text="Compte & onglet",
            fg="#F8FAFC",
            font=("Segoe UI", 15, "bold"),
        ).pack(fill=tk.X, pady=(0, 10))
        _make_label(
            s2,
            text=(
                "Indiquez votre nom de compte PoE 2 et l'onglet de stash cible à "
                "analyser. Vous pourrez modifier ces valeurs plus tard dans Paramètres."
            ),
        ).pack(fill=tk.X, pady=(0, 10))
        _make_label(
            s2,
            text="Nom de compte PoE 2 (ex. Pseudo#1234)",
            fg="#E2E8F0",
            font=("Segoe UI", 9, "bold"),
        ).pack(fill=tk.X)
        tk.Entry(
            s2,
            textvariable=self._setup_account_var,
            bg="#0F172A",
            fg="#F8FAFC",
            insertbackground="#F8FAFC",
            relief=tk.FLAT,
            font=("Segoe UI", 10),
        ).pack(fill=tk.X, ipady=5, pady=(2, 10))
        _make_label(
            s2,
            text="Onglet cible (ex. ~price 1 mirror)",
            fg="#E2E8F0",
            font=("Segoe UI", 9, "bold"),
        ).pack(fill=tk.X)
        tk.Entry(
            s2,
            textvariable=self._setup_tab_var,
            bg="#0F172A",
            fg="#F8FAFC",
            insertbackground="#F8FAFC",
            relief=tk.FLAT,
            font=("Segoe UI", 10),
        ).pack(fill=tk.X, ipady=5, pady=(2, 10))
        detect_row = tk.Frame(s2, bg="#111827")
        detect_row.pack(fill=tk.X, pady=(0, 6))
        self._setup_detect_btn = tk.Button(
            detect_row,
            text="Détecter mes onglets",
            bg="#334155",
            fg="#F8FAFC",
            relief=tk.FLAT,
            padx=12,
            pady=5,
            font=("Segoe UI", 9),
            cursor="hand2",
            command=self._setup_detect_tabs,
        )
        self._setup_detect_btn.pack(side=tk.LEFT)
        self._setup_detect_status_label = _make_label(
            s2,
            textvariable=self._setup_detect_status_var,
            fg="#94A3B8",
            font=("Segoe UI", 9),
        )
        self._setup_detect_status_label.pack(fill=tk.X, pady=(0, 6))
        _make_label(
            s2,
            text=(
                "Onglets détectés : choisissez-en un ci-dessous (ou saisissez-le "
                "manuellement ci-dessus)."
            ),
            fg="#94A3B8",
            font=("Segoe UI", 8),
        ).pack(fill=tk.X, pady=(0, 2))
        self._setup_detected_combo = ttk.Combobox(
            s2,
            textvariable=self._setup_detected_choice_var,
            values=(),
            state="disabled",
            font=("Segoe UI", 9),
        )
        self._setup_detected_combo.pack(fill=tk.X, pady=(0, 4))
        self._setup_detected_combo.bind(
            "<<ComboboxSelected>>", self._on_setup_detected_tab_selected
        )

        # Step 3 — Connexion
        s3 = _add_step()
        _make_label(
            s3,
            text="Connexion",
            fg="#F8FAFC",
            font=("Segoe UI", 15, "bold"),
        ).pack(fill=tk.X, pady=(0, 10))
        if ext_count > 0:
            _make_label(
                s3,
                text=(
                    f"{ext_count} IP externe(s) déjà configurée(s) — elles seront "
                    "conservées."
                ),
            ).pack(fill=tk.X, pady=(0, 8))
            try:
                route_summary = proxy_setup.external_route_summary(existing_routes)
            except Exception:
                route_summary = ""
            if route_summary:
                _make_label(
                    s3,
                    text=(
                        f"Détail : {route_summary}. Vous pourrez les modifier plus tard "
                        "via « Inventaire et outils › ＋ IP externes » ou Paramètres."
                    ),
                    fg="#94A3B8",
                    font=("Segoe UI", 9),
                ).pack(fill=tk.X, pady=(0, 8))
            self._setup_proxy_frame = None
            self._setup_proxy_text = None
        else:
            _make_label(
                s3,
                text=(
                    "Choisissez comment vous connecter à l'hôtel des ventes. Le mode "
                    "direct fonctionne sans configuration ; les IP externes sont "
                    "optionnelles et pourront être ajoutées plus tard."
                ),
            ).pack(fill=tk.X, pady=(0, 8))
            choices = tk.Frame(s3, bg="#111827")
            choices.pack(fill=tk.X, pady=(0, 4))
            tk.Radiobutton(
                choices,
                text="Mode direct (simple et recommandé pour commencer)",
                variable=self._setup_connection_var,
                value="direct",
                command=self._setup_on_connection_mode_change,
                bg="#111827",
                fg="#E2E8F0",
                selectcolor="#1E293B",
                activebackground="#111827",
                activeforeground="#F8FAFC",
                font=("Segoe UI", 9),
                anchor="w",
            ).pack(fill=tk.X, pady=2)
            tk.Radiobutton(
                choices,
                text="Ajouter des IP externes maintenant (optionnel)",
                variable=self._setup_connection_var,
                value="proxies",
                command=self._setup_on_connection_mode_change,
                bg="#111827",
                fg="#E2E8F0",
                selectcolor="#1E293B",
                activebackground="#111827",
                activeforeground="#F8FAFC",
                font=("Segoe UI", 9),
                anchor="w",
            ).pack(fill=tk.X, pady=2)
            proxy_frame = tk.Frame(s3, bg="#111827")
            self._setup_proxy_frame = proxy_frame
            _make_label(
                proxy_frame,
                text=(
                    "Collez une IP externe par ligne. Formats acceptés : "
                    "IP:port:utilisateur:motdepasse, utilisateur:motdepasse@IP:port "
                    "ou http://utilisateur:motdepasse@IP:port. Lignes vides et # ignorés."
                ),
                fg="#94A3B8",
                font=("Segoe UI", 8),
            ).pack(fill=tk.X, pady=(0, 4))
            self._setup_proxy_text = scrolledtext.ScrolledText(
                proxy_frame,
                height=5,
                bg="#0F172A",
                fg="#F8FAFC",
                insertbackground="#F8FAFC",
                relief=tk.FLAT,
                wrap=tk.WORD,
                font=("Consolas", 9),
            )
            self._setup_proxy_text.pack(fill=tk.BOTH, expand=True)

        # Step 4 — Overlay
        s4 = _add_step()
        _make_label(
            s4,
            text="Overlay",
            fg="#F8FAFC",
            font=("Segoe UI", 15, "bold"),
        ).pack(fill=tk.X, pady=(0, 10))
        _make_label(
            s4,
            text=(
                "Choisissez la taille de la grille de votre onglet de stash. "
                "L'overlay s'affiche sur l'écran du jeu et reste click-through "
                "(aucun clic envoyé au jeu)."
            ),
        ).pack(fill=tk.X, pady=(0, 10))
        grid_row = tk.Frame(s4, bg="#111827")
        grid_row.pack(fill=tk.X, pady=(0, 10))
        tk.Label(
            grid_row,
            text="Grille de l'onglet :",
            bg="#111827",
            fg="#E2E8F0",
            font=("Segoe UI", 9),
        ).pack(side=tk.LEFT, padx=(0, 10))
        for grid_value in ("12x12", "24x24"):
            tk.Radiobutton(
                grid_row,
                text=grid_value,
                variable=self._setup_grid_var,
                value=grid_value,
                bg="#111827",
                fg="#E2E8F0",
                selectcolor="#1E293B",
                activebackground="#111827",
                activeforeground="#F8FAFC",
                font=("Segoe UI", 9),
            ).pack(side=tk.LEFT, padx=(0, 10))
        tk.Checkbutton(
            s4,
            text="Ouvrir le calibrateur d'overlay à la fin (recommandé)",
            variable=self._setup_calibrate_var,
            bg="#111827",
            fg="#E2E8F0",
            selectcolor="#1E293B",
            activebackground="#111827",
            activeforeground="#F8FAFC",
            font=("Segoe UI", 9),
            anchor="w",
        ).pack(fill=tk.X, pady=(0, 8))
        _make_label(
            s4,
            text=(
                "Le calibrateur permet de positionner précisément l'overlay sur votre "
                "écran de jeu. Vous pourrez le recalibrer à tout moment via Paramètres "
                "→ Maintenance → « Recalibrer l'overlay » (raccourci Ctrl+Alt+C)."
            ),
            fg="#94A3B8",
            font=("Segoe UI", 9),
        ).pack(fill=tk.X)

        # Step 5 — Récapitulatif
        s5 = _add_step()
        _make_label(
            s5,
            text="Récapitulatif",
            fg="#F8FAFC",
            font=("Segoe UI", 15, "bold"),
        ).pack(fill=tk.X, pady=(0, 10))
        _make_label(
            s5,
            text=(
                "Vérifiez les informations ci-dessous. Cliquez sur « Terminer » pour "
                "appliquer la configuration et enregistrer l'application."
            ),
        ).pack(fill=tk.X, pady=(0, 10))
        self._setup_summary_var.set("")
        _make_label(
            s5,
            textvariable=self._setup_summary_var,
            fg="#E2E8F0",
            font=("Segoe UI", 10),
        ).pack(fill=tk.X, pady=(4, 0))

        self._setup_on_connection_mode_change()
        center_toplevel_over_root(win, self.root, width, height)
        try:
            win.grab_set()
        except tk.TclError:
            pass
        try:
            win.lift()
            win.focus_force()
        except tk.TclError:
            pass
        self._setup_show_step(start_index)

    def _setup_on_connection_mode_change(self) -> None:
        mode = self._setup_get_var_text("_setup_connection_var", "")
        frame = getattr(self, "_setup_proxy_frame", None)
        if frame is None:
            return
        try:
            if mode == "proxies":
                frame.pack(fill=tk.BOTH, expand=True, pady=(4, 0))
            else:
                frame.pack_forget()
        except Exception:
            pass

    def _on_setup_detected_tab_selected(self, _event: Any = None) -> None:
        combo = getattr(self, "_setup_detected_combo", None)
        value = ""
        if combo is not None:
            try:
                value = str(combo.get() or "").strip()
            except Exception:
                value = ""
        if not value:
            value = self._setup_get_var_text("_setup_detected_choice_var", "")
        if value:
            tab_var = getattr(self, "_setup_tab_var", None)
            if tab_var is not None:
                try:
                    tab_var.set(value)
                except Exception:
                    pass

    def _setup_detect_tabs(self) -> None:
        if getattr(self, "_setup_detect_in_progress", False):
            return
        account = self._setup_get_var_text("_setup_account_var", "")
        if not account:
            self._set_setup_detect_status(
                "Indiquez votre nom de compte PoE 2 avant de détecter vos onglets.",
                False,
            )
            return
        self._setup_detect_in_progress = True
        btn = getattr(self, "_setup_detect_btn", None)
        if btn is not None:
            try:
                btn.configure(state=tk.DISABLED)
            except Exception:
                pass
        self._set_setup_detect_status("Détection des onglets publics…", True)

        def worker() -> None:
            try:
                tabs = self.trade_client.list_stash_tabs(
                    account_name=account,
                    on_progress=lambda msg: self.ui_queue.put(
                        ("setup_detect_progress", msg)
                    ),
                )
                self.ui_queue.put(
                    (
                        "setup_tabs_detected",
                        {"tabs": list(tabs or []), "error": ""},
                    )
                )
            except Exception as exc:
                self.ui_queue.put(
                    ("setup_tabs_detected", {"tabs": [], "error": str(exc)})
                )

        threading.Thread(
            target=worker, daemon=True, name="SetupTabsDetectWorker"
        ).start()

    def _on_setup_tabs_detected(self, payload: Any) -> None:
        self._setup_detect_in_progress = False
        btn = getattr(self, "_setup_detect_btn", None)
        if btn is not None:
            try:
                btn.configure(state=tk.NORMAL)
            except Exception:
                pass
        if not self._setup_is_open():
            return
        data = payload if isinstance(payload, dict) else {}
        if not isinstance(payload, dict) and isinstance(payload, list):
            data = {"tabs": payload, "error": ""}
        error = str(data.get("error") or "").strip()
        if error:
            self._set_setup_detect_status(
                f"Échec de la détection des onglets : {error}", False
            )
            return
        raw_tabs = data.get("tabs")
        if not isinstance(raw_tabs, (list, tuple)):
            raw_tabs = []
        unique: dict[str, str] = {}
        for item in raw_tabs:
            if not isinstance(item, str):
                continue
            name = item.strip()
            if name and name.lower() not in unique:
                unique[name.lower()] = name
        clean = sorted(unique.values(), key=str.lower)
        combo = getattr(self, "_setup_detected_combo", None)
        if not clean:
            if combo is not None:
                try:
                    combo.configure(values=(), state="disabled")
                except Exception:
                    pass
            self._set_setup_detect_status(
                "Aucun onglet public avec Waystones corrompues détecté pour ce "
                "compte. Vérifiez que l'onglet est public, ou saisissez son nom "
                "manuellement ci-dessus.",
                False,
            )
            return
        self._setup_detected_tabs = clean
        current = self._setup_get_var_text("_setup_tab_var", "")
        match = next(
            (tab for tab in clean if tab.lower() == current.lower()),
            None,
        )
        chosen = match if match is not None else clean[0]
        if match is None:
            tab_var = getattr(self, "_setup_tab_var", None)
            if tab_var is not None:
                try:
                    tab_var.set(clean[0])
                except Exception:
                    pass
        choice_var = getattr(self, "_setup_detected_choice_var", None)
        if choice_var is not None:
            try:
                choice_var.set(chosen)
            except Exception:
                pass
        if combo is not None:
            try:
                combo.configure(values=clean, state="readonly")
            except Exception:
                pass
            setter = getattr(combo, "set", None)
            if callable(setter):
                try:
                    setter(chosen)
                except Exception:
                    pass
        self._set_setup_detect_status(
            f"{len(clean)} onglet(s) détecté(s) — choisissez votre onglet cible "
            "ci-dessus ou saisissez-le.",
            True,
        )

    def _setup_connection_routes(self) -> tuple[bool, str, list[dict[str, Any]]]:
        mode = self._setup_get_var_text("_setup_connection_var", "")
        if not mode:
            mode = (
                "existing"
                if getattr(self, "_setup_has_existing_external", False)
                else "direct"
            )
        existing = getattr(self, "_setup_existing_routes", None)
        if existing is None:
            cfg = getattr(self, "config", None)
            existing = cfg.get("egress_routes", []) if isinstance(cfg, dict) else []
        proxy_text = ""
        if mode == "proxies":
            widget = getattr(self, "_setup_proxy_text", None)
            if widget is not None:
                try:
                    proxy_text = str(widget.get("1.0", "end-1c") or "")
                except Exception:
                    try:
                        proxy_text = str(widget.get("1.0", "end") or "")
                    except Exception:
                        proxy_text = ""
        try:
            return parse_setup_connection_choice(mode, proxy_text, existing)
        except Exception as exc:
            return False, f"Connexion invalide : {exc}", []

    def _setup_connection_summary_text(self) -> str:
        mode = self._setup_get_var_text("_setup_connection_var", "")
        if not mode:
            mode = (
                "existing"
                if getattr(self, "_setup_has_existing_external", False)
                else "direct"
            )
        pending = getattr(self, "_setup_routes", None)
        if pending is not None:
            return format_setup_connection_label(mode, pending)
        if mode == "proxies":
            ok, _msg, routes = self._setup_connection_routes()
            if ok:
                return format_setup_connection_label("proxies", routes)
            return "IP externes (à compléter)"
        existing = getattr(self, "_setup_existing_routes", None)
        if existing is None:
            cfg = getattr(self, "config", None)
            existing = (
                cfg.get("egress_routes", []) if isinstance(cfg, dict) else []
            )
        return format_setup_connection_label(mode, existing)

    def _update_setup_summary(self) -> None:
        var = getattr(self, "_setup_summary_var", None)
        if var is None:
            return
        account = self._setup_get_var_text("_setup_account_var", "")
        tab = self._setup_get_var_text("_setup_tab_var", "")
        grid = self._setup_get_var_text("_setup_grid_var", "24x24")
        cal_var = getattr(self, "_setup_calibrate_var", None)
        try:
            calibrate = bool(cal_var.get()) if cal_var is not None else False
        except Exception:
            calibrate = False
        lines = format_setup_summary_lines(
            account,
            tab,
            self._setup_connection_summary_text(),
            grid,
            calibrate,
        )
        try:
            var.set("\n".join(lines))
        except Exception:
            pass

    def _setup_show_step(self, index: int) -> None:
        total = SETUP_WIZARD_STEP_COUNT
        try:
            idx = int(index)
        except (TypeError, ValueError, OverflowError):
            idx = 0
        idx = max(0, min(total - 1, idx))
        self._setup_step_index = idx
        step_var = getattr(self, "_setup_step_var", None)
        if step_var is not None:
            try:
                step_var.set(
                    f"Étape {idx + 1}/{total} — {SETUP_WIZARD_STEP_TITLES[idx]}"
                )
            except Exception:
                pass
        frames = getattr(self, "_setup_step_frames", None) or []
        for frame_idx, frame in enumerate(frames):
            try:
                if frame_idx == idx:
                    frame.pack(fill=tk.BOTH, expand=True)
                else:
                    frame.pack_forget()
            except Exception:
                pass
        prev_btn = getattr(self, "_setup_prev_btn", None)
        if prev_btn is not None:
            try:
                prev_btn.configure(
                    state=(tk.NORMAL if idx > 0 else tk.DISABLED),
                    text="Précédent",
                )
            except Exception:
                pass
        next_btn = getattr(self, "_setup_next_btn", None)
        if next_btn is not None:
            try:
                next_btn.configure(
                    state=tk.NORMAL,
                    text=("Terminer" if idx == total - 1 else "Suivant"),
                )
            except Exception:
                pass
        self._set_setup_status("", True)
        if idx == total - 1:
            self._update_setup_summary()

    def _setup_next(self) -> None:
        total = SETUP_WIZARD_STEP_COUNT
        try:
            idx = int(getattr(self, "_setup_step_index", 0) or 0)
        except (TypeError, ValueError, OverflowError):
            idx = 0
        idx = max(0, min(total - 1, idx))
        if idx == 1:
            account = self._setup_get_var_text("_setup_account_var", "")
            tab = self._setup_get_var_text("_setup_tab_var", "")
            ok, message = validate_setup_account_and_tab(account, tab)
            if not ok:
                self._set_setup_status(message, False)
                return
            self._set_setup_status("", True)
        elif idx == 2:
            ok, message, routes = self._setup_connection_routes()
            if not ok:
                self._set_setup_status(message, False)
                return
            self._setup_routes = routes
            self._set_setup_status("", True)
        elif idx == 3:
            grid = self._setup_get_var_text("_setup_grid_var", "")
            if grid not in ("12x12", "24x24"):
                cfg = getattr(self, "config", None)
                stash = cfg.get("stash") if isinstance(cfg, dict) else {}
                existing_grid = (
                    stash.get("grid_type") if isinstance(stash, dict) else None
                )
                grid = (
                    existing_grid
                    if existing_grid in ("12x12", "24x24")
                    else "24x24"
                )
                grid_var = getattr(self, "_setup_grid_var", None)
                if grid_var is not None:
                    try:
                        grid_var.set(grid)
                    except Exception:
                        pass
            self._set_setup_status("", True)
        if idx >= total - 1:
            self._finish_setup()
        else:
            self._setup_show_step(idx + 1)

    def _setup_previous(self) -> None:
        try:
            idx = int(getattr(self, "_setup_step_index", 0) or 0)
        except (TypeError, ValueError, OverflowError):
            idx = 0
        if idx > 0:
            self._setup_show_step(idx - 1)

    def _setup_skip(self) -> None:
        config = getattr(self, "config", None)
        if not isinstance(config, dict):
            config = {}
            self.config = config
        config["setup_wizard_completed"] = True
        config["guide_onboarding_completed"] = True
        save = getattr(self, "_save_config_safe", None)
        saved = False
        if callable(save):
            try:
                saved = bool(save())
            except Exception:
                saved = False
        close = getattr(self, "_close_setup_onboarding", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass
        status = (
            "Assistant de démarrage passé — vous pourrez le rouvrir via "
            "Paramètres → Maintenance → « Revoir le guide »."
        )
        if not saved:
            status += " (enregistrement config échoué)"
        try:
            self.var_status.set(status)
        except Exception:
            pass

    def _finish_setup(self) -> None:
        account = self._setup_get_var_text("_setup_account_var", "")
        tab = self._setup_get_var_text("_setup_tab_var", "")
        ok, message = validate_setup_account_and_tab(account, tab)
        if not ok:
            self._setup_show_step(1)
            self._set_setup_status(message, False)
            return
        ok_conn, msg_conn, routes = self._setup_connection_routes()
        if not ok_conn:
            self._setup_show_step(2)
            self._set_setup_status(msg_conn, False)
            return
        self._setup_routes = routes

        grid = self._setup_get_var_text("_setup_grid_var", "")
        config = getattr(self, "config", None)
        if not isinstance(config, dict):
            config = {}
            self.config = config
        if grid not in ("12x12", "24x24"):
            stash = config.get("stash") if isinstance(config.get("stash"), dict) else {}
            existing_grid = stash.get("grid_type")
            grid = (
                existing_grid
                if existing_grid in ("12x12", "24x24")
                else "24x24"
            )
        cal_var = getattr(self, "_setup_calibrate_var", None)
        try:
            calibrate = bool(cal_var.get()) if cal_var is not None else False
        except Exception:
            calibrate = False

        old_config = copy.deepcopy(config)
        ok_apply, message_apply = apply_setup_config(
            config,
            account=account,
            tab=tab,
            grid_type=grid,
            routes=routes,
        )
        if not ok_apply:
            self._set_setup_status(message_apply, False)
            return
        final_grid = str(
            (config.get("stash") or {}).get("grid_type") or grid
        )
        for attr, value in (
            ("var_account", account),
            ("var_tab", tab),
            ("var_grid", final_grid),
        ):
            var = getattr(self, attr, None)
            if var is not None:
                try:
                    var.set(value)
                except Exception:
                    pass
        self._active_tab = tab
        setter = getattr(self, "_set_active_tab", None)
        if callable(setter):
            try:
                setter(tab, refresh_view=True)
            except Exception:
                pass
        for method_name in ("_rebuild_tab_buttons", "_sync_overlay_tabs"):
            method = getattr(self, method_name, None)
            if callable(method):
                try:
                    method()
                except Exception:
                    pass
        overlay = getattr(self, "overlay", None)
        if overlay is not None:
            updater = getattr(overlay, "update_config", None)
            if callable(updater):
                try:
                    updater(config.get("stash", {}))
                except Exception:
                    pass
        apply_routes = getattr(self, "_apply_egress_routes_update", None)
        ok_runtime = True
        msg_runtime = ""
        if callable(apply_routes):
            try:
                ok_runtime, msg_runtime = apply_routes(routes)
            except Exception as exc:
                ok_runtime, msg_runtime = (
                    False,
                    f"Impossible d'appliquer les IP externes : {exc}",
                )
        if not ok_runtime:
            self.config = old_config
            old_account = (
                old_config.get("account_name", "")
                if isinstance(old_config, dict)
                else ""
            )
            old_tab = (
                old_config.get("temp_tab_name", "")
                if isinstance(old_config, dict)
                else ""
            )
            old_stash = (
                old_config.get("stash")
                if isinstance(old_config, dict)
                else {}
            )
            old_grid = (
                old_stash.get("grid_type")
                if isinstance(old_stash, dict)
                else ""
            )
            for attr, value in (
                ("var_account", str(old_account or "")),
                ("var_tab", str(old_tab or "")),
                ("var_grid", str(old_grid or "")),
            ):
                var = getattr(self, attr, None)
                if var is not None:
                    try:
                        var.set(value)
                    except Exception:
                        pass
            self._active_tab = str(old_tab or "").strip() or None
            if overlay is not None:
                updater = getattr(overlay, "update_config", None)
                if callable(updater):
                    try:
                        updater(old_stash if isinstance(old_stash, dict) else {})
                    except Exception:
                        pass
            self._set_setup_status(
                str(msg_runtime or "Échec de l'application de la configuration."),
                False,
            )
            return

        close = getattr(self, "_close_setup_onboarding", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass
        status = (
            f"✅ Configuration terminée — compte « {account} », onglet « {tab} » "
            "prêt. Cliquez sur « Analyser »."
        )
        try:
            self.var_status.set(status)
        except Exception:
            pass
        toast = getattr(self, "toast", None)
        if toast is not None:
            show_notice = getattr(toast, "show_notice", None)
            if callable(show_notice):
                try:
                    show_notice(
                        "✅ Configuration prête",
                        [
                            f"Compte : {account}",
                            f"Onglet cible : {tab}",
                            f"Grille overlay : {final_grid}",
                            "Cliquez sur « Analyser » pour commencer.",
                        ],
                        duration_ms=5000,
                        color="#22C55E",
                    )
                except Exception:
                    pass
        if calibrate:
            root = getattr(self, "root", None)
            if root is not None:
                try:
                    self._setup_cal_after_id = root.after(
                        350, self._open_calibration
                    )
                except Exception:
                    pass

    def _close_setup_onboarding(self) -> None:
        win = getattr(self, "_setup_window", None)
        self._setup_window = None
        self._setup_open = False
        self._setup_detect_in_progress = False
        self._setup_step_frames = []
        self._setup_wrap_labels = []
        for attr in (
            "_setup_step_var",
            "_setup_status_var",
            "_setup_status_label",
            "_setup_account_var",
            "_setup_tab_var",
            "_setup_detect_status_var",
            "_setup_detect_status_label",
            "_setup_detect_btn",
            "_setup_detected_combo",
            "_setup_detected_choice_var",
            "_setup_connection_var",
            "_setup_proxy_frame",
            "_setup_proxy_text",
            "_setup_grid_var",
            "_setup_calibrate_var",
            "_setup_summary_var",
            "_setup_prev_btn",
            "_setup_next_btn",
            "_setup_skip_btn",
        ):
            setattr(self, attr, None)
        if win is not None:
            try:
                win.grab_release()
            except tk.TclError:
                pass
            try:
                win.destroy()
            except tk.TclError:
                pass

    def _open_proxy_manager(self) -> None:
        win = getattr(self, "_proxy_manager_window", None)
        if win is not None:
            try:
                if win.winfo_exists():
                    win.deiconify()
                    win.lift()
                    win.focus_set()
                    return
            except tk.TclError:
                pass
            self._proxy_manager_window = None
        settings = getattr(self, "_settings_window", None)
        if settings is not None:
            try:
                if settings.winfo_exists():
                    settings.grab_release()
            except tk.TclError:
                pass
        try:
            dialog = ProxyManagerDialog(self)
        except Exception as exc:
            self._report_ui_error("gestionnaire IP externes", exc)
            if settings is not None:
                try:
                    if settings.winfo_exists():
                        settings.grab_set()
                except tk.TclError:
                    pass
            return
        self._proxy_manager_dialog = dialog
        self._proxy_manager_window = dialog.win

    def _on_proxy_manager_closed(self, dialog: Any) -> None:
        if getattr(self, "_proxy_manager_dialog", None) is dialog:
            self._proxy_manager_dialog = None
            self._proxy_manager_window = None
        settings = getattr(self, "_settings_window", None)
        if settings is not None:
            try:
                if settings.winfo_exists():
                    settings.grab_set()
            except tk.TclError:
                pass

    def _display_currency(self) -> str:
        cur = str(self.config.get("display_currency", "auto")).strip().lower()
        return cur if cur in ("auto", "chaos", "divine", "exalted") else "auto"

    def _display_currency_label(self) -> str:
        return self._display_currency().capitalize()

    def _display_rates(self) -> tuple[float, float]:
        try:
            return self.pricer.current_rates()
        except Exception:
            return (
                float(self.config.get("divine_to_chaos_ratio", 120.0)),
                float(self.config.get("exalted_to_chaos_ratio", 1.0)),
            )

    def _display_context(self) -> tuple[str, float, float]:
        div, exa = self._display_rates()
        return self._display_currency(), div, exa

    def _display_price(self, est: PriceEstimate) -> str:
        div, exa = self._display_rates()
        return display_price_or_fallback(est, self._display_currency(), div, exa)

    def _format_est_amount(self, amount: float | None, source_currency: str) -> str:
        currency, div, exa = self._display_context()
        return format_display_amount(amount, source_currency, currency, div, exa)

    def _broadcast_display_preferences(self) -> None:
        currency, div, exa = self._display_context()
        try:
            self.toast.update_display_preferences(currency, div, exa)
        except Exception:
            pass
        sig = (currency, round(div, 6), round(exa, 6))
        if sig != self._overlay_prefs_sig:
            try:
                self.overlay.update_display_preferences(currency, div, exa)
            except Exception as exc:
                self._report_ui_error("overlay préférences", exc)
            self._overlay_prefs_sig = sig
        inventory_overlay = getattr(self, "inventory_overlay", None)
        if inventory_overlay is not None:
            try:
                inventory_overlay.update_display_preferences(currency, div, exa)
            except Exception:
                pass
        if getattr(self, "inventory_items", None):
            try:
                self._refresh_inventory_summary()
            except Exception:
                pass
        try:
            self._refresh_inventory_list()
        except Exception:
            pass

    def _refresh_rendered_prices(self) -> None:
        ctx = self._display_context()
        currency, div, exa = ctx
        if self.estimates:
            preserve_ids: set[tuple[Any, ...]] = set()
            for iid in self.tree.selection():
                try:
                    idx = int(iid)
                except ValueError:
                    continue
                if 0 <= idx < len(self.estimates):
                    preserve_ids.add(item_identity(self.estimates[idx]))
            primary_id = (
                item_identity(self.selected_estimate)
                if self.selected_estimate is not None
                else None
            )
            primary_in = bool(
                primary_id
                and any(item_identity(e) == primary_id for e in self.estimates)
            )
            keep_external = bool(
                self.selected_estimate is not None
                and primary_id is not None
                and not primary_in
                and not preserve_ids
            )
            self._refresh_table_view(
                preserve_ids=preserve_ids,
                primary_id=primary_id if primary_in else None,
                fallback_select_first=False,
                ctx=ctx,
                keep_external_detail=keep_external,
            )
        elif self.selected_estimate is not None:
            self._show_detail(self.selected_estimate, ctx=ctx)
        self._refresh_clipboard_history_view()
        _ = currency, div, exa

    def _on_display_currency_change(self, _event: Any = None) -> None:
        self.config["display_currency"] = self.var_display_currency.get().strip().lower()
        ok = self._save_config_safe()
        self._broadcast_display_preferences()
        self._refresh_rendered_prices()
        if ok:
            self.var_status.set(f"Affichage des prix : {self.var_display_currency.get()}.")

    def _set_rates_labels(self, rates: Any) -> None:
        if rates is None:
            self.var_rates_text.set("Taux Divine/Exalted : valeurs par défaut (site indisponible)")
            return
        div = float(getattr(rates, "divine_to_chaos", 0.0) or 0.0)
        exa = float(getattr(rates, "exalted_to_chaos", 0.0) or 0.0)
        source = str(getattr(rates, "source", "") or "")
        source_fr = {"auto": "live", "cache": "cache", "fallback": "secours"}.get(source, source)
        if div > 0 and exa > 0:
            self.var_rates_text.set(
                f"Taux ({source_fr}) : 1 divine ≈ {format_amount(div)}c · "
                f"1 exalted ≈ {format_amount(exa)}c"
            )
        if div > 0:
            try:
                self.var_div_ratio.set(format_amount(div))
            except tk.TclError:
                pass

    def _start_rates_refresh(self) -> None:
        if self._closing:
            return

        def worker() -> None:
            try:
                rates = self.pricer.ensure_currency_rates()
                self.ui_queue.put(("rates_updated", rates))
            except Exception:
                pass

        threading.Thread(target=worker, daemon=True, name="RatesRefreshWorker").start()
        # Check again once the cached rates have expired (30 minutes by default).
        try:
            minutes = max(1.0, float(self.config.get("currency_rates_ttl_minutes", 30)))
        except (TypeError, ValueError):
            minutes = 30.0
        self._rates_after_id = self.root.after(
            int(minutes * 60_000) + 10_000, self._start_rates_refresh
        )

    # ------------------------------------------------------------------
    # Multi-tab management: configured tabs, per-tab buttons, auto-detect
    # ------------------------------------------------------------------

    def _configured_tabs(self) -> list[str]:
        return configured_tabs_from_config(self.config)

    def _rebuild_tab_buttons(self) -> None:
        """Refresh the compact active-tab selector and the Settings tab list."""
        tabs = self._configured_tabs()
        if self._active_tab is None and tabs:
            self._active_tab = tabs[0]
        if hasattr(self, "_tab_selector_cb"):
            try:
                self._tab_selector_cb.configure(
                    values=tabs,
                    state="readonly" if tabs else "normal",
                )
                if self._active_tab is not None:
                    self.var_tab.set(self._active_tab)
                elif not tabs:
                    self.var_tab.set("")
            except tk.TclError:
                pass
        self._rebuild_settings_tabs_list()

    def _rebuild_settings_tabs_list(self) -> None:
        listbox = getattr(self, "_settings_tabs_list", None)
        if listbox is None:
            return
        try:
            if not listbox.winfo_exists():
                return
            listbox.delete(0, tk.END)
            for tab in self._configured_tabs():
                marker = "▶ " if tab == self._active_tab else "   "
                listbox.insert(tk.END, marker + tab)
        except tk.TclError:
            pass

    def _on_active_tab_selected(self, _event: Any = None) -> None:
        tab = self.var_tab.get().strip()
        if not tab:
            self._rebuild_tab_buttons()
            return
        if tab != self._active_tab:
            self._set_active_tab(tab)

    def _persist_tab_cache(self) -> None:
        try:
            save_tab_cache(self.tab_cache_path, self._tab_cache)
        except Exception:
            pass

    def _show_tab_view(self, tab: str | None) -> None:
        """Display cached estimates/age for `tab`, or a clear empty state."""
        if not hasattr(self, "tree"):
            return
        self._clear_scan_completion_state(update_banner=False)
        entry = get_cached_tab(self._tab_cache, tab) if tab else None
        if entry and entry.get("estimates"):
            estimates: list[PriceEstimate] = list(entry["estimates"])
            saved_at = float(entry.get("saved_at") or 0.0)
            self.scanned_items = [e.item for e in estimates]
            self._last_scan_at = saved_at if saved_at > 0 else None
            self._last_scan_restored = True
            self._last_scan_tab = tab or ""
            self._snapshot_dirty = False
            self._apply_scan_results(
                estimates, show_overlay=False, ctx=self._display_context()
            )
        else:
            self.scanned_items = []
            self._last_scan_at = None
            self._last_scan_restored = False
            self._last_scan_tab = tab or ""
            self._snapshot_dirty = False
            self._apply_scan_results([], show_overlay=False)
        self._update_scan_banner()

    def _sync_overlay_tabs(self, force: bool = False) -> None:
        tabs = self._configured_tabs()
        sig = (tuple(tabs), self._active_tab)
        if not force and sig == self._overlay_tabs_sig:
            return
        try:
            self.overlay.set_tabs(tabs, self._active_tab)
        except Exception as exc:
            self._report_ui_error("overlay onglets", exc)
            return
        self._overlay_tabs_sig = sig

    def _set_active_tab(self, tab: str, *, refresh_view: bool = True) -> None:
        clean = tab.strip() or None
        self._active_tab = clean
        if hasattr(self, "var_tab"):
            try:
                self.var_tab.set(clean or "")
            except tk.TclError:
                pass
        if refresh_view:
            self._show_tab_view(clean)
        self._rebuild_tab_buttons()
        self._sync_overlay_tabs()

    def _start_detect_tabs(self) -> None:
        if self._busy:
            return
        account = self.var_account.get().strip()
        if not account:
            messagebox.showwarning(
                "Nom de compte requis",
                "Indiquez votre nom de compte PoE 2 dans Paramètres avant de détecter vos onglets.",
            )
            return
        self.config["account_name"] = account
        self._busy = True
        self._busy_action = "detect"
        self._update_action_buttons()
        self.var_status.set("Détection des onglets publics contenant des Waystones corrompues...")

        def worker() -> None:
            try:
                tabs = self.trade_client.list_stash_tabs(
                    account_name=account,
                    on_progress=lambda msg: self.ui_queue.put(("status", msg)),
                )
                self.ui_queue.put(("tabs_detected", tabs))
            except Trade2ApiError as exc:
                self.ui_queue.put(("error", str(exc)))
            except Exception as exc:
                self.ui_queue.put(("error", f"Erreur détection onglets : {exc}"))
            finally:
                self.ui_queue.put(("idle", None))

        threading.Thread(target=worker, daemon=True, name="TabsDetectWorker").start()

    def _on_tabs_detected(self, tabs: list[str]) -> None:
        clean = [str(t).strip() for t in (tabs or []) if str(t).strip()]
        if not clean:
            messagebox.showinfo(
                "Onglets détectés",
                "Aucun onglet public avec Waystones corrompues détecté pour ce compte.",
            )
            self.var_status.set("Aucun onglet public détecté.")
            return
        current = {t.lower() for t in self._configured_tabs()}
        dialog = tk.Toplevel(self.root)
        dialog.title("Onglets détectés")
        dialog.configure(bg="#111827")
        dialog.transient(self.root)
        dialog.grab_set()
        tk.Label(
            dialog,
            text=f"{len(clean)} onglet(s) détecté(s) — coche ceux que tu veux analyser :",
            bg="#111827",
            fg="#F8FAFC",
            font=("Segoe UI", 10, "bold"),
        ).pack(anchor="w", padx=14, pady=(12, 8))

        list_holder = tk.Frame(dialog, bg="#111827")
        list_holder.pack(fill=tk.BOTH, expand=True, padx=8)
        canvas = tk.Canvas(
            list_holder,
            bg="#111827",
            highlightthickness=0,
            height=min(360, max(72, len(clean) * 26)),
        )
        scroll = ttk.Scrollbar(list_holder, orient=tk.VERTICAL, command=canvas.yview)
        canvas.configure(yscrollcommand=scroll.set)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        inner = tk.Frame(canvas, bg="#111827")
        window_id = canvas.create_window((0, 0), window=inner, anchor="nw")

        def _sync_scroll(_event: Any = None) -> None:
            try:
                canvas.configure(scrollregion=canvas.bbox("all"))
            except tk.TclError:
                pass

        def _fit_width(event: Any) -> None:
            try:
                canvas.itemconfigure(window_id, width=event.width)
            except tk.TclError:
                pass

        inner.bind("<Configure>", _sync_scroll)
        canvas.bind("<Configure>", _fit_width)

        vars_map: dict[str, tk.BooleanVar] = {}
        for tab in clean:
            var = tk.BooleanVar(value=(tab.lower() in current) if current else True)
            vars_map[tab] = var
            tk.Checkbutton(
                inner,
                text=tab,
                variable=var,
                bg="#111827",
                fg="#E2E8F0",
                selectcolor="#1E293B",
                activebackground="#111827",
                activeforeground="#F8FAFC",
                font=("Segoe UI", 9),
                anchor="w",
            ).pack(fill=tk.X, padx=12, pady=1)
        row = tk.Frame(dialog, bg="#111827")
        row.pack(fill=tk.X, padx=14, pady=12)

        def select_all() -> None:
            for var in vars_map.values():
                var.set(True)

        def select_none() -> None:
            for var in vars_map.values():
                var.set(False)

        def validate() -> None:
            selected = [tab for tab in clean if vars_map[tab].get()]
            try:
                dialog.grab_release()
            except tk.TclError:
                pass
            dialog.destroy()
            self._apply_selected_tabs(selected)

        def cancel() -> None:
            try:
                dialog.grab_release()
            except tk.TclError:
                pass
            dialog.destroy()

        dialog.bind("<Escape>", lambda _e: cancel())
        dialog.bind("<Return>", lambda _e: validate())

        tk.Button(
            row, text="Tout cocher", command=select_all, bg="#334155", fg="#F8FAFC",
            relief=tk.FLAT, padx=10, pady=4, font=("Segoe UI", 9), cursor="hand2",
        ).pack(side=tk.LEFT)
        tk.Button(
            row, text="Tout décocher", command=select_none, bg="#334155", fg="#F8FAFC",
            relief=tk.FLAT, padx=10, pady=4, font=("Segoe UI", 9), cursor="hand2",
        ).pack(side=tk.LEFT, padx=(6, 0))
        tk.Button(
            row, text="Valider", command=validate, bg="#F59E0B", fg="#111827",
            relief=tk.FLAT, padx=12, pady=4, font=("Segoe UI", 9, "bold"), cursor="hand2",
        ).pack(side=tk.RIGHT)
        tk.Button(
            row, text="Annuler", command=cancel, bg="#334155", fg="#CBD5E1",
            relief=tk.FLAT, padx=10, pady=4, font=("Segoe UI", 9), cursor="hand2",
        ).pack(side=tk.RIGHT, padx=(0, 8))

    def _apply_selected_tabs(self, selected: list[str]) -> None:
        clean: list[str] = []
        seen: set[str] = set()
        for raw in selected or []:
            tab = str(raw).strip()
            if tab and tab.lower() not in seen:
                clean.append(tab)
                seen.add(tab.lower())
        self.config["stash_tabs"] = clean
        # Clearing all tabs must also clear the legacy temp_tab_name so it is
        # never resurrected as a ghost tab by _configured_tabs().
        self.config["temp_tab_name"] = clean[0] if clean else ""
        if clean:
            if self._active_tab in clean:
                if hasattr(self, "var_tab"):
                    try:
                        self.var_tab.set(self._active_tab)
                    except tk.TclError:
                        pass
                self._show_tab_view(self._active_tab)
            else:
                self._set_active_tab(clean[0])
        else:
            self._active_tab = None
            if hasattr(self, "var_tab"):
                try:
                    self.var_tab.set("")
                except tk.TclError:
                    pass
            self._show_tab_view(None)
        ok = self._save_config_safe()
        self._rebuild_tab_buttons()
        self._sync_overlay_tabs()
        if clean:
            if ok:
                self.var_status.set(f"{len(clean)} onglet(s) enregistré(s) : {', '.join(clean)}")
        else:
            if ok:
                self.var_status.set("Aucun onglet sélectionné.")
        if self._settings_window is not None:
            try:
                if self._settings_window.winfo_exists():
                    self._settings_window.grab_set()
            except tk.TclError:
                pass

    def _build_ui(self) -> None:
        ui_theme.apply(self.root)

        # --- Shared Tk state (technical fields live in the Settings dialog) ---
        raw_ratio = self.config.get("divine_to_chaos_ratio", 22.3)
        ratio_cfg = parse_float_setting(raw_ratio, 22.3, minimum=0.0, exclusive_min=True)
        tabs = self._configured_tabs()
        self.var_account = tk.StringVar(value=str(self.config.get("account_name", "")))
        self.var_tab = tk.StringVar(
            value=self._active_tab or (tabs[0] if tabs else "")
        )
        self.var_league = tk.StringVar(value=str(self.config.get("league", "auto")))
        self.var_grid = tk.StringVar(
            value=str(self.config.get("stash", {}).get("grid_type", "24x24"))
        )
        self.var_div_ratio = tk.StringVar(value=format_amount(ratio_cfg))
        self.var_div_manual = tk.StringVar(value=format_amount(ratio_cfg))
        self.var_clipboard = tk.BooleanVar(
            value=bool(self.config.get("clipboard_watcher_enabled", True))
        )
        self.var_startup = tk.BooleanVar(
            value=bool(self.config.get("start_with_windows", False))
        )
        self.var_warmer = tk.BooleanVar(
            value=bool(self.config.get("background_anchor_warmer_enabled", True))
        )
        self.var_warmer_interval = tk.StringVar(
            value=str(
                parse_int_setting(
                    self.config.get("warmer_interval_seconds", 120),
                    120,
                    minimum=60,
                    maximum=86400,
                )
            )
        )
        self.var_warmer_max_anchors = tk.StringVar(
            value=str(
                parse_int_setting(
                    self.config.get("warmer_max_anchors_per_pass", 3),
                    3,
                    minimum=1,
                    maximum=50,
                )
            )
        )
        self.var_warmer_site_refresh = tk.StringVar(
            value=str(
                parse_int_setting(
                    self.config.get("warmer_site_refresh_per_pass", 2),
                    2,
                    minimum=0,
                    maximum=50,
                )
            )
        )
        self.var_warmer_isp_only = tk.BooleanVar(
            value=bool(self.config.get("warmer_use_isp_only", True))
        )
        self.var_auto_searches = tk.StringVar(
            value=str(
                parse_int_setting(
                    self.config.get("max_auto_searches_per_scan", 6),
                    6,
                    minimum=0,
                    maximum=100,
                )
            )
        )
        self.var_exact_min = tk.StringVar(
            value=format_amount(
                parse_float_setting(
                    self.config.get("exact_search_min_chaos", 10.0),
                    10.0,
                    minimum=0.0,
                )
            )
        )
        self.var_mod_count_filter = tk.BooleanVar(
            value=bool(self.config.get("waystone_mod_count_filter", False))
        )
        self.var_inventory_initial_batch = tk.StringVar(
            value=str(
                clamp_int_setting(
                    self.config.get("inventory_live_initial_batch", 12),
                    12,
                    minimum=1,
                    maximum=50,
                )
            )
        )
        self.var_inventory_followup_batch = tk.StringVar(
            value=str(
                clamp_int_setting(
                    self.config.get("inventory_live_followup_batch", 3),
                    3,
                    minimum=1,
                    maximum=20,
                )
            )
        )
        self.var_inventory_followup_delay = tk.StringVar(
            value=str(
                clamp_int_setting(
                    self.config.get("inventory_live_followup_delay_seconds", 60),
                    60,
                    minimum=15,
                    maximum=3600,
                )
            )
        )
        self.var_sell_threshold = tk.StringVar(
            value=sell_threshold_label(self._sell_threshold)
        )
        self.var_rates_text = tk.StringVar(value="Taux auto : chargement...")
        self.var_display_currency = tk.StringVar(value=self._display_currency_label())
        self.var_settings_feedback = tk.StringVar(value="")
        self.var_proxy_summary = tk.StringVar(
            value=self._proxy_summary_text()
        )
        self.var_discord_enabled = tk.BooleanVar(
            value=bool(self.config.get("discord_watch_enabled", False))
        )
        self.var_discord_mode = tk.StringVar(
            value=normalize_discord_watch_mode(
                self.config.get("discord_watch_mode", DISCORD_MODE_EXTENSION)
            )
        )
        self.var_discord_bridge_port = tk.StringVar(
            value=str(
                clamp_discord_bridge_port(
                    self.config.get(
                        "discord_bridge_port", DEFAULT_DISCORD_BRIDGE_PORT
                    )
                )
            )
        )
        self.var_discord_channel = tk.StringVar(
            value=str(
                self.config.get("discord_channel_url", DEFAULT_DISCORD_CHANNEL_URL)
                or DEFAULT_DISCORD_CHANNEL_URL
            )
        )
        self.var_discord_token = tk.StringVar(
            value=str(self.config.get("discord_bot_token", "") or "")
        )
        self.var_discord_min_ratio = tk.StringVar(
            value=format_discord_number(
                parse_float_setting(
                    self.config.get("discord_min_maps_per_divine", 15.0),
                    15.0,
                    minimum=0.0,
                )
            )
        )
        self.var_discord_include_sold = tk.BooleanVar(
            value=bool(self.config.get("discord_include_sold", False))
        )
        self.var_discord_require_non_corrupted = tk.BooleanVar(
            value=bool(self.config.get("discord_require_non_corrupted", False))
        )
        self.var_discord_poll_interval = tk.StringVar(
            value=str(
                clamp_int_setting(
                    self.config.get("discord_poll_interval_seconds", 15),
                    15,
                    minimum=10,
                    maximum=300,
                )
            )
        )
        self.var_discord_status = tk.StringVar(value=DISCORD_DISABLED_TEXT)
        self.var_discord_test_result = tk.StringVar(value="")

        # --- Compact Header (primary action bar) ---
        header = tk.Frame(self.root, bg="#1E293B", padx=12, pady=8)
        header.pack(fill=tk.X)

        row1 = FlowFrame(header, bg="#1E293B", hgap=6, vgap=6)
        row1.pack(fill=tk.X)

        row1.add(
            tk.Label(
                row1,
                text="Onglet :",
                bg="#1E293B",
                fg="#CBD5E1",
                font=("Segoe UI", 9),
            )
        )
        self._tab_selector_cb = row1.add(
            ttk.Combobox(
                row1,
                textvariable=self.var_tab,
                values=tabs,
                width=24,
                state="readonly" if tabs else "normal",
            )
        )
        self._tab_selector_cb.bind("<<ComboboxSelected>>", self._on_active_tab_selected)
        self._tab_selector_cb.bind("<Return>", self._on_active_tab_selected)

        self.btn_scan = row1.add(
            tk.Button(
                row1,
                text="Analyser",
                bg="#F59E0B",
                fg="#111827",
                relief=tk.FLAT,
                padx=14,
                pady=5,
                font=("Segoe UI", 10, "bold"),
                cursor="hand2",
                command=self._start_tab_scan,
            )
        )

        self.btn_scan_all = row1.add(
            tk.Button(
                row1,
                text="Tout analyser",
                bg="#334155",
                fg="#F8FAFC",
                relief=tk.FLAT,
                padx=12,
                pady=5,
                font=("Segoe UI", 9, "bold"),
                cursor="hand2",
                command=self._start_scan_all,
            )
        )

        self.btn_overlay = row1.add(
            tk.Button(
                row1,
                text="Afficher l'overlay",
                bg="#2563EB",
                fg="#FFFFFF",
                relief=tk.FLAT,
                padx=12,
                pady=5,
                font=("Segoe UI", 9, "bold"),
                cursor="hand2",
                command=self._toggle_overlay,
            )
        )

        row_tools = FlowFrame(header, bg="#1E293B", hgap=6, vgap=6)
        self.btn_tools = row1.add(
            tk.Button(row1, text="Inventaire et outils ▾", command=self._toggle_tools)
        )
        self._row_tools = row_tools

        self.btn_proxy_manager = row_tools.add(
            tk.Button(
                row_tools,
                text="＋ IP externes",
                bg="#0F766E",
                fg="#F0FDFA",
                relief=tk.FLAT,
                padx=10,
                pady=5,
                font=("Segoe UI", 9, "bold"),
                cursor="hand2",
                command=self._open_proxy_manager,
            )
        )

        self.btn_update = row1.add(
            tk.Button(
                row1,
                text="↻ MAJ",
                bg="#334155",
                fg="#F8FAFC",
                relief=tk.FLAT,
                padx=10,
                pady=5,
                font=("Segoe UI", 9, "bold"),
                cursor="hand2",
                command=self._manual_check_updates,
            )
        )

        self.btn_settings = row1.add(
            tk.Button(
                row1,
                text="⚙ Paramètres",
                bg="#334155",
                fg="#F8FAFC",
                relief=tk.FLAT,
                padx=12,
                pady=5,
                font=("Segoe UI", 9),
                cursor="hand2",
                command=self._open_settings,
            )
        )

        self.btn_inventory_hover = row_tools.add(
            tk.Button(
                row_tools,
                text="Survol inventaire : OFF",
                bg="#334155",
                fg="#CBD5E1",
                relief=tk.FLAT,
                padx=10,
                pady=5,
                font=("Segoe UI", 9, "bold"),
                cursor="hand2",
                command=self._toggle_inventory_hover,
            )
        )

        self.btn_inventory_clear = row_tools.add(
            tk.Button(
                row_tools,
                text="Effacer inventaire",
                bg="#1E293B",
                fg="#94A3B8",
                relief=tk.FLAT,
                padx=8,
                pady=5,
                font=("Segoe UI", 8),
                cursor="hand2",
                command=self._clear_inventory_scan,
            )
        )

        self.btn_inventory_calibrate = row_tools.add(
            tk.Button(
                row_tools,
                text="Calibrer inventaire",
                bg="#334155",
                fg="#F8FAFC",
                relief=tk.FLAT,
                padx=8,
                pady=5,
                font=("Segoe UI", 8),
                cursor="hand2",
                command=self._open_inventory_calibration,
            )
        )

        self.btn_inventory_list = row_tools.add(
            tk.Button(
                row_tools,
                text="Liste inventaire",
                bg="#334155",
                fg="#F8FAFC",
                relief=tk.FLAT,
                padx=8,
                pady=5,
                font=("Segoe UI", 8),
                cursor="hand2",
                command=self._open_inventory_list,
            )
        )

        self.btn_inventory_refine = row_tools.add(
            tk.Button(
                row_tools,
                text="Affiner l'inventaire",
                bg="#B45309",
                fg="#FEF3C7",
                relief=tk.FLAT,
                padx=8,
                pady=5,
                font=("Segoe UI", 8, "bold"),
                cursor="hand2",
                command=self._refine_inventory_uncertain,
            )
        )

        self.btn_help = row1.add(
            tk.Button(row1, text="? Aide", command=self._open_help)
        )
        ui_theme.style_button(self.btn_scan, "primary")
        for button in (
            self.btn_scan_all,
            self.btn_overlay,
            self.btn_tools,
            self.btn_settings,
            self.btn_help,
            self.btn_update,
            self.btn_proxy_manager,
            self.btn_inventory_hover,
            self.btn_inventory_clear,
            self.btn_inventory_calibrate,
            self.btn_inventory_list,
            self.btn_inventory_refine,
        ):
            ui_theme.style_button(button)

        row2 = FlowFrame(header, bg="#1E293B", hgap=8, vgap=4)
        row2.pack(fill=tk.X, pady=(8, 0))
        self._row_options = row2

        row2.add(
            tk.Checkbutton(
                row2,
                text="Estimer au Ctrl+C en jeu",
                variable=self.var_clipboard,
                bg="#1E293B",
                fg="#E2E8F0",
                selectcolor="#0F172A",
                activebackground="#1E293B",
                activeforeground="#F8FAFC",
                font=("Segoe UI", 9),
                command=self._on_toggle_clipboard,
            )
        )
        self.lbl_clipboard_status = row2.add(
            tk.Label(
                row2,
                text="",
                bg="#1E293B",
                fg="#4ADE80",
                font=("Segoe UI", 8),
            )
        )

        row2.add(
            tk.Label(
                row2,
                text="Affichage prix :",
                bg="#1E293B",
                fg="#CBD5E1",
                font=("Segoe UI", 9),
            )
        )
        self._display_cb = row2.add(
            ttk.Combobox(
                row2,
                textvariable=self.var_display_currency,
                values=["Auto", "Chaos", "Divine", "Exalted"],
                width=8,
                state="readonly",
            )
        )
        self._display_cb.bind("<<ComboboxSelected>>", self._on_display_currency_change)

        self.lbl_rates_chip = row2.add(
            tk.Label(
                row2,
                textvariable=self.var_rates_text,
                bg="#0F172A",
                fg="#38BDF8",
                padx=8,
                pady=2,
                font=("Segoe UI", 8),
            )
        )

        self.lbl_inventory_summary = row2.add(
            tk.Label(
                row2,
                text="",
                bg="#1E293B",
                fg="#FBBF24",
                font=("Segoe UI", 8, "bold"),
                anchor="w",
            )
        )

        # --- Tier & Table Summary Strip (clickable filters + sell threshold) ---
        sum_frame = FlowFrame(self.root, bg="#111827", padx=12, pady=6, hgap=10, vgap=4)
        sum_frame.pack(fill=tk.X, padx=12, pady=(6, 0))

        def make_filter_btn(
            text: str, fg: str, command: Any
        ) -> tk.Button:
            btn = tk.Button(
                sum_frame,
                text=text,
                bg="#111827",
                fg=fg,
                activebackground="#1E293B",
                activeforeground=fg,
                relief=tk.FLAT,
                bd=0,
                highlightthickness=0,
                padx=10,
                pady=4,
                font=("Segoe UI", 9, "bold"),
                cursor="hand2",
                command=command,
            )
            sum_frame.add(btn)
            return btn

        bands = threshold_filter_labels(getattr(self, "config", None))
        self.btn_filter_all = make_filter_btn(
            "Tout : 0", "#F8FAFC", lambda: self._set_filter_mode("all")
        )
        self.lbl_gold = make_filter_btn(
            f"{bands['GOLD']} : 0", "#F59E0B", lambda: self._set_filter_mode("GOLD")
        )
        self.lbl_green = make_filter_btn(
            f"{bands['GREEN']} : 0", "#22C55E", lambda: self._set_filter_mode("GREEN")
        )
        self.lbl_blue = make_filter_btn(
            f"{bands['BLUE']} : 0", "#3B82F6", lambda: self._set_filter_mode("BLUE")
        )
        self.lbl_gray = make_filter_btn(
            f"{bands['GRAY']} : 0", "#94A3B8", lambda: self._set_filter_mode("GRAY")
        )
        self.lbl_unverified = make_filter_btn(
            "À vérifier : 0", "#FBBF24", lambda: self._set_filter_mode("unverified")
        )
        self.btn_hide_gray = make_filter_btn(
            bands["hide_gray"], "#94A3B8", lambda: self._set_filter_mode("hide_gray")
        )

        sum_frame.add(
            tk.Label(
                sum_frame,
                text="Prix minimum :",
                bg="#111827",
                fg="#CBD5E1",
                font=("Segoe UI", 9),
            )
        )
        self._sell_cb = sum_frame.add(
            ttk.Combobox(
                sum_frame,
                textvariable=self.var_sell_threshold,
                values=[label for label, _val in SELL_THRESHOLD_OPTIONS],
                width=6,
                state="readonly",
            )
        )
        self._sell_cb.bind("<<ComboboxSelected>>", self._on_sell_threshold_change)

        self.lbl_db_stats = sum_frame.add(
            tk.Label(
                sum_frame,
                text="Annonces collectées : 0",
                bg="#111827",
                fg=ui_theme.MUTED,
                font=("Segoe UI", 9),
            )
        )

        # --- Totals / Bulk selection strip ---
        bulk_frame = FlowFrame(self.root, bg="#0F172A", padx=12, pady=2, hgap=8, vgap=2)
        bulk_frame.pack(fill=tk.X, padx=12, pady=(4, 0))
        self.lbl_totals = bulk_frame.add(
            tk.Label(
                bulk_frame,
                text="Total : 0 Waystone(s) · À afficher ≈ 0c · Marché ≈ 0c",
                bg="#0F172A",
                fg="#E2E8F0",
                font=("Segoe UI", 9, "bold"),
                anchor="w",
            )
        )
        self.lbl_selection_summary = bulk_frame.add(
            tk.Label(
                bulk_frame,
                text="Sélection : 0 · total ≈ 0c",
                bg="#0F172A",
                fg="#FCD34D",
                font=("Segoe UI", 9, "bold"),
            )
        )
        self.btn_clear_selection = bulk_frame.add(
            tk.Button(
                bulk_frame,
                text="Effacer sélection",
                bg="#334155",
                fg="#CBD5E1",
                relief=tk.FLAT,
                padx=8,
                pady=1,
                font=("Segoe UI", 8),
                cursor="hand2",
                state=tk.DISABLED,
                command=self._clear_selection,
            )
        )
        self.btn_select_all = bulk_frame.add(
            tk.Button(
                bulk_frame,
                text="Tout sélectionner",
                bg="#334155",
                fg="#CBD5E1",
                relief=tk.FLAT,
                padx=8,
                pady=1,
                font=("Segoe UI", 8),
                cursor="hand2",
                command=self._select_all_visible,
            )
        )

        self.btn_verify_uncertain = bulk_frame.add(
            tk.Button(
                bulk_frame,
                text="Vérifier lentement les incertains",
                state=tk.DISABLED,
                command=self._toggle_slow_verify,
            )
        )
        self.btn_note_chain = bulk_frame.add(
            tk.Button(
                bulk_frame,
                text="Notes à la chaîne",
                state=tk.DISABLED,
                command=self._toggle_note_chain,
            )
        )
        ui_theme.style_button(self.btn_clear_selection)
        ui_theme.style_button(self.btn_select_all)
        ui_theme.style_button(self.btn_verify_uncertain)
        ui_theme.style_button(self.btn_note_chain)
        for small in (
            self.btn_clear_selection,
            self.btn_select_all,
            self.btn_verify_uncertain,
            self.btn_note_chain,
        ):
            small.configure(pady=3, padx=10)

        # --- Persistent scan/restored age banner ---
        banner_frame = tk.Frame(self.root, bg="#1E293B", padx=12, pady=4)
        banner_frame.pack(fill=tk.X, padx=12, pady=(4, 0))
        self._banner_frame = banner_frame
        self.var_scan_banner = tk.StringVar(
            value="Aucune analyse en mémoire — analysez un onglet ou faites Ctrl+C sur une Waystone."
        )
        self._lbl_scan_banner = tk.Label(
            banner_frame,
            textvariable=self.var_scan_banner,
            bg="#1E293B",
            fg="#FDE68A",
            font=("Segoe UI", 9, "bold"),
            anchor="w",
            justify=tk.LEFT,
            wraplength=760,
        )
        self._lbl_scan_banner.pack(fill=tk.X)

        def _on_banner_configure(event: Any) -> None:
            try:
                self._lbl_scan_banner.configure(
                    wraplength=max(200, int(event.width) - 24)
                )
            except Exception:
                pass

        banner_frame.bind("<Configure>", _on_banner_configure)

        # --- Bottom Status Bar frame (packed before expanding area so always visible) ---
        status_bar = tk.Frame(self.root, bg="#1E293B")
        status_bar.pack(fill=tk.X, side=tk.BOTTOM)

        # --- Split Main Area (Left: Waystones list, Right: Detail + comparables) ---
        paned = tk.PanedWindow(
            self.root, orient=tk.HORIZONTAL, bg="#0F172A", sashwidth=6, sashrelief=tk.FLAT
        )
        paned.pack(fill=tk.BOTH, expand=True, padx=12, pady=10)

        left_frame = tk.Frame(paned, bg="#111827")
        paned.add(left_frame, minsize=320, width=730)
        left_frame.rowconfigure(0, weight=1)
        left_frame.columnconfigure(0, weight=1)

        cols = ("tier_badge", "pos", "ws_tier", "price", "quick", "stats")
        self._heading_labels: dict[str, str] = {
            "tier_badge": "Valeur",
            "pos": "Case",
            "ws_tier": "Tier",
            "price": "Prix",
            "quick": "À afficher",
            "stats": "Stats",
        }
        self.tree = ttk.Treeview(
            left_frame, columns=cols, show="headings", selectmode="extended"
        )
        for cid, heading, width, anchor, minwidth in (
            ("tier_badge", "Valeur", 150, tk.W, 110),
            ("pos", "Case", 52, tk.CENTER, 44),
            ("ws_tier", "Tier", 44, tk.CENTER, 36),
            ("price", "Prix", 66, tk.CENTER, 52),
            ("quick", "À afficher", 92, tk.CENTER, 62),
            ("stats", "Stats", 300, tk.W, 140),
        ):
            self.tree.heading(cid, text=heading, command=lambda c=cid: self._on_sort_column(c))
            self.tree.column(
                cid, width=width, minwidth=minwidth, anchor=anchor,
                stretch=cid == "stats",
            )

        self.tree.tag_configure("GOLD", foreground="#FBBF24")
        self.tree.tag_configure("GREEN", foreground="#4ADE80")
        self.tree.tag_configure("UNKNOWN", foreground="#CBD5E1")
        self.tree.tag_configure("BLUE", foreground="#D5DCEA")
        self.tree.tag_configure("GRAY", foreground="#7C879C")
        self.tree.tag_configure("UNVERIFIED", background="#1A2133")

        ysb = ttk.Scrollbar(left_frame, orient=tk.VERTICAL, command=self.tree.yview)
        xsb = ttk.Scrollbar(left_frame, orient=tk.HORIZONTAL, command=self.tree.xview)
        self.tree.configure(
            yscrollcommand=ysb.set, xscrollcommand=ui_theme.autohide_scrollbar(xsb)
        )
        self.tree.grid(row=0, column=0, sticky="nsew")
        ysb.grid(row=0, column=1, sticky="ns")
        xsb.grid(row=1, column=0, sticky="ew")
        tk.Label(
            left_frame,
            text="Ctrl+clic ou glisser : choisir plusieurs lignes  ·  ? = à vérifier  ·  ≈ approximation  ·  ≥ au moins  ·  c = Chaos",
            bg="#111827",
            fg=ui_theme.MUTED,
            font=("Segoe UI", 8),
            anchor="w",
        ).grid(row=2, column=0, columnspan=2, sticky="ew", padx=8, pady=4)
        self.lbl_table_empty = tk.Label(
            left_frame,
            text=ui_theme.first_steps("x"),
            bg=ui_theme.SURFACE,
            fg=ui_theme.TEXT,
            font=("Segoe UI", 11),
            justify=tk.LEFT,
        )
        self.tree.bind("<<TreeviewSelect>>", self._on_select_row)
        self.tree.bind("<Double-1>", self._on_tree_double_click)
        self.tree.bind("<Return>", lambda _e: self._verify_selected_live())
        self.tree.bind("<Button-3>", self._on_tree_context_menu)
        self.tree.bind("<ButtonPress-1>", self._on_swipe_start, add="+")
        self.tree.bind("<B1-Motion>", self._on_swipe_motion, add="+")
        self.tree.bind("<ButtonRelease-1>", self._on_swipe_end, add="+")
        self.tree.bind("<Control-Shift-C>", lambda _e: self._copy_price_note())

        # --- Right: Side Comparables Panel (vertically scrollable) ---
        right_holder = tk.Frame(paned, bg="#111827")
        paned.add(right_holder, minsize=280)
        right_holder.rowconfigure(0, weight=1)
        right_holder.columnconfigure(0, weight=1)
        right_canvas = tk.Canvas(
            right_holder, bg="#111827", highlightthickness=0, bd=0
        )
        right_scroll = ttk.Scrollbar(
            right_holder, orient=tk.VERTICAL, command=right_canvas.yview
        )
        right_canvas.configure(yscrollcommand=right_scroll.set)
        right_scroll.grid(row=0, column=1, sticky="ns")
        right_canvas.grid(row=0, column=0, sticky="nsew")
        right_frame = tk.Frame(right_canvas, bg="#111827", padx=10, pady=10)
        right_window = right_canvas.create_window(
            (0, 0), window=right_frame, anchor="nw"
        )

        self.lbl_detail_title = tk.Label(
            right_frame,
            text="Sélectionnez une Waystone ou faites Ctrl+C en jeu",
            bg="#111827",
            fg="#F8FAFC",
            font=("Segoe UI", 14, "bold"),
            anchor="w",
            justify=tk.LEFT,
            wraplength=420,
        )
        self.lbl_detail_title.pack(fill=tk.X)

        self.lbl_detail_meta = tk.Label(
            right_frame,
            text="",
            bg="#111827",
            fg="#94A3B8",
            font=("Segoe UI", 9),
            anchor="w",
            justify=tk.LEFT,
            wraplength=420,
        )
        self.lbl_detail_meta.pack(fill=tk.X, pady=(4, 6))

        detail_btns = FlowFrame(right_frame, bg="#111827", hgap=8, vgap=4)
        detail_btns.pack(fill=tk.X, pady=(0, 8))

        self.btn_verify_live = detail_btns.add(
            tk.Button(
                detail_btns,
                text="Vérifier en ligne",
                bg="#22C55E",
                fg="#052E16",
                relief=tk.FLAT,
                padx=10,
                pady=4,
                font=("Segoe UI", 9, "bold"),
                cursor="hand2",
                state=tk.DISABLED,
                command=self._verify_selected_live,
            )
        )

        self.btn_open_trade = detail_btns.add(
            tk.Button(
                detail_btns,
                text="Ouvrir sur trade2 ↗",
                bg="#0284C7",
                fg="#FFFFFF",
                relief=tk.FLAT,
                padx=10,
                pady=4,
                font=("Segoe UI", 9, "bold"),
                cursor="hand2",
                state=tk.DISABLED,
                command=self._open_selected_trade_url,
            )
        )

        self.btn_copy_note = detail_btns.add(
            tk.Button(
                detail_btns,
                text="Copier la note de prix",
                bg="#334155",
                fg="#F8FAFC",
                relief=tk.FLAT,
                padx=10,
                pady=4,
                font=("Segoe UI", 9, "bold"),
                cursor="hand2",
                state=tk.DISABLED,
                command=self._copy_price_note,
            )
        )

        ui_theme.style_button(self.btn_copy_note)
        ui_theme.style_button(self.btn_verify_live)
        ui_theme.style_button(self.btn_open_trade)
        for button in (self.btn_verify_live, self.btn_open_trade, self.btn_copy_note):
            button.configure(font=("Segoe UI", 9, "bold"), padx=12, pady=6)
        self.btn_copy_note.configure(fg=ui_theme.ACCENT, activeforeground=ui_theme.ACCENT)

        tk.Label(
            right_frame,
            text="Annonces comparables",
            bg="#111827",
            fg="#CBD5E1",
            font=("Segoe UI", 9, "bold"),
            anchor="w",
            justify=tk.LEFT,
            wraplength=420,
        ).pack(fill=tk.X, pady=(0, 4))

        comp_wrap = tk.Frame(right_frame, bg="#111827")
        comp_wrap.pack(fill=tk.BOTH, expand=True)
        comp_wrap.rowconfigure(0, weight=1)
        comp_wrap.columnconfigure(0, weight=1)
        c_cols = ("price", "age", "eff", "iir", "mrar", "pack", "drop", "rev")
        self.comp_tree = ttk.Treeview(comp_wrap, columns=c_cols, show="headings", height=9)
        for cid, heading, width, minwidth in (
            ("price", "Prix", 64, 48),
            ("age", "Âge", 46, 34),
            ("eff", "Eff", 48, 36),
            ("iir", "IIR", 48, 36),
            ("mrar", "MRar", 54, 40),
            ("pack", "Pack", 52, 40),
            ("drop", "Drop", 54, 40),
            ("rev", "Revives", 58, 30),
        ):
            self.comp_tree.heading(cid, text=heading)
            self.comp_tree.column(
                cid, width=width, minwidth=minwidth, anchor=tk.CENTER, stretch=True
            )
        comp_ysb = ttk.Scrollbar(comp_wrap, orient=tk.VERTICAL, command=self.comp_tree.yview)
        comp_xsb = ttk.Scrollbar(comp_wrap, orient=tk.HORIZONTAL, command=self.comp_tree.xview)
        self.comp_tree.configure(
            yscrollcommand=comp_ysb.set,
            xscrollcommand=ui_theme.autohide_scrollbar(comp_xsb),
        )
        self.comp_tree.grid(row=0, column=0, sticky="nsew")
        comp_ysb.grid(row=0, column=1, sticky="ns")
        comp_xsb.grid(row=1, column=0, sticky="ew")
        self.lbl_comp_empty = tk.Label(
            comp_wrap,
            text="Aucun comparable en base locale.",
            bg="#111827",
            fg="#64748B",
            font=("Segoe UI", 9),
        )
        self.lbl_comp_empty.place(relx=0.5, rely=0.5, anchor="center")

        # --- Compact "Derniers Ctrl+C" history ---
        hist_frame = tk.Frame(right_frame, bg="#111827")
        hist_frame.pack(fill=tk.X, pady=(8, 0))
        tk.Label(
            hist_frame,
            text="Derniers Ctrl+C (cliquer pour revoir)",
            bg="#111827",
            fg="#CBD5E1",
            font=("Segoe UI", 8, "bold"),
            anchor="w",
        ).pack(fill=tk.X)
        hist_holder = tk.Frame(hist_frame, bg="#111827")
        hist_holder.pack(fill=tk.X)
        hist_holder.rowconfigure(0, weight=1)
        hist_holder.columnconfigure(0, weight=1)
        self.history_tree = ttk.Treeview(
            hist_holder,
            columns=("time", "tier", "ws_tier", "price"),
            show="headings",
            height=4,
            selectmode="browse",
        )
        for cid, heading, width, anchor, minwidth in (
            ("time", "Heure", 58, tk.CENTER, 46),
            ("tier", "Valeur", 96, tk.CENTER, 72),
            ("ws_tier", "Tier", 38, tk.CENTER, 32),
            ("price", "Prix", 90, tk.E, 64),
        ):
            self.history_tree.heading(cid, text=heading)
            self.history_tree.column(
                cid, width=width, minwidth=minwidth, anchor=anchor, stretch=True
            )
        hist_ysb = ttk.Scrollbar(
            hist_holder, orient=tk.VERTICAL, command=self.history_tree.yview
        )
        hist_xsb = ttk.Scrollbar(
            hist_holder, orient=tk.HORIZONTAL, command=self.history_tree.xview
        )
        self.history_tree.configure(
            yscrollcommand=hist_ysb.set,
            xscrollcommand=ui_theme.autohide_scrollbar(hist_xsb),
        )
        self.history_tree.grid(row=0, column=0, sticky="nsew")
        hist_ysb.grid(row=0, column=1, sticky="ns")
        hist_xsb.grid(row=1, column=0, sticky="ew")
        self.history_tree.bind("<<TreeviewSelect>>", self._on_history_select)

        def _sync_right_scrollregion(_event: Any = None) -> None:
            try:
                right_canvas.configure(scrollregion=right_canvas.bbox("all"))
            except Exception:
                pass

        def _sync_right_canvas_width(event: Any) -> None:
            try:
                width = max(1, int(event.width))
            except Exception:
                return
            try:
                right_canvas.itemconfigure(right_window, width=width)
                wrap = max(180, width - 28)
                self.lbl_detail_title.configure(wraplength=wrap)
                self.lbl_detail_meta.configure(wraplength=wrap)
            except Exception:
                pass

        right_frame.bind("<Configure>", _sync_right_scrollregion)
        right_canvas.bind("<Configure>", _sync_right_canvas_width)

        def _on_right_mousewheel(event: Any) -> Any:
            try:
                num = getattr(event, "num", None)
                if num == 4:
                    units = -1
                elif num == 5:
                    units = 1
                else:
                    delta = getattr(event, "delta", 0) or 0
                    if not delta:
                        return None
                    units = -1 if delta > 0 else 1
                right_canvas.yview_scroll(units, "units")
                return "break"
            except Exception:
                return None

        def _bind_right_mousewheel(widget: tk.Misc) -> None:
            if isinstance(widget, ttk.Treeview):
                return
            for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                try:
                    widget.bind(seq, _on_right_mousewheel, add="+")
                except Exception:
                    pass
            try:
                children = widget.winfo_children()
            except Exception:
                children = []
            for child in children:
                _bind_right_mousewheel(child)

        _bind_right_mousewheel(right_holder)
        _bind_right_mousewheel(right_frame)

        # --- Bottom Status Bar with clickable API health indicator ---
        status_bar.columnconfigure(0, weight=1)
        status_bar.rowconfigure(0, weight=1)
        self.var_status = tk.StringVar(value="Prêt.")
        self._lbl_status = tk.Label(
            status_bar,
            textvariable=self.var_status,
            bg="#1E293B",
            fg="#CBD5E1",
            font=("Segoe UI", 9),
            anchor="w",
            justify=tk.LEFT,
            padx=12,
            pady=5,
            wraplength=600,
        )
        self._lbl_status.grid(row=0, column=0, sticky="ew")
        self.lbl_health = tk.Label(
            status_bar,
            text="● API prête ▸",
            bg="#1E293B",
            fg="#4ADE80",
            font=("Segoe UI", 9, "bold"),
            cursor="hand2",
            padx=12,
            pady=5,
        )
        self.lbl_health.grid(row=0, column=1, sticky="ne")
        self.lbl_health.bind("<Button-1>", lambda _e: self._open_diagnostics())

        def _on_status_bar_configure(event: Any) -> None:
            try:
                health_w = int(self.lbl_health.winfo_reqwidth())
                self._lbl_status.configure(
                    wraplength=max(200, int(event.width) - health_w - 24)
                )
            except Exception:
                pass

        status_bar.bind("<Configure>", _on_status_bar_configure)
        self._update_clipboard_status_label()

    # ------------------------------------------------------------------
    # Header controls, Settings dialog, Diagnostics dialog, Ctrl+C history
    # ------------------------------------------------------------------

    def _apply_sell_threshold_to_overlay(self) -> None:
        setter = getattr(self.overlay, "set_sell_threshold", None)
        if callable(setter):
            try:
                setter(float(self._sell_threshold))
            except Exception as exc:
                self._report_ui_error("overlay seuil de vente", exc)

    def _on_sell_threshold_change(self, _event: Any = None) -> None:
        new_value = sell_threshold_value(self.var_sell_threshold.get())
        self._sell_threshold = new_value
        self.config["sell_threshold_chaos"] = float(new_value)
        ok = self._save_config_safe()
        self._apply_sell_threshold_to_overlay()
        try:
            self._refresh_table_view(preserve_selection=True)
        except Exception as exc:
            self._report_ui_error("filtre seuil de vente", exc)
        if ok:
            self.var_status.set(f"Seuil de vente : {sell_threshold_label(new_value)}.")

    def _update_clipboard_status_label(self) -> None:
        label = getattr(self, "lbl_clipboard_status", None)
        if label is None:
            return
        enabled = bool(self.var_clipboard.get())
        try:
            label.configure(
                text="actif" if enabled else "désactivé",
                fg="#4ADE80" if enabled else "#94A3B8",
            )
        except tk.TclError:
            pass

    def _on_toggle_clipboard(self) -> None:
        self.config["clipboard_watcher_enabled"] = bool(self.var_clipboard.get())
        ok = self._save_config_safe()
        self._update_clipboard_status_label()
        if ok:
            if self.var_clipboard.get():
                self.var_status.set("Écoute Ctrl+C activée (toast + historique).")
            else:
                self.var_status.set("Écoute Ctrl+C désactivée.")

    def _refresh_clipboard_history_view(self) -> None:
        tree = getattr(self, "history_tree", None)
        if tree is None:
            return
        currency, div, exa = self._display_context()
        try:
            for iid in tree.get_children():
                tree.delete(iid)
            for idx, entry in enumerate(self._clipboard_history):
                est = entry.get("est")
                if est is None:
                    continue
                at = float(entry.get("at") or 0.0)
                values = format_clipboard_history_entry(est, at, currency, div, exa)
                tree.insert("", tk.END, iid=str(idx), values=values)
        except (tk.TclError, AttributeError):
            pass

    def _on_history_select(self, _event: Any = None) -> None:
        tree = getattr(self, "history_tree", None)
        if tree is None:
            return
        selection = tree.selection()
        if not selection:
            return
        try:
            idx = int(selection[0])
        except ValueError:
            return
        if not (0 <= idx < len(self._clipboard_history)):
            return
        entry = self._clipboard_history[idx]
        est = entry.get("est")
        if est is None:
            return
        # Keep external Ctrl+C detail alive across scan refreshes by deselecting rows.
        self._updating_tree = True
        try:
            existing = self.tree.selection()
            if existing:
                self.tree.selection_remove(*existing)
        finally:
            self._updating_tree = False
        ctx = self._display_context()
        self._show_detail(est, ctx=ctx)
        self._update_selection_summary([], ctx=ctx)
        stamp = format_clipboard_history_entry(
            est, float(entry.get("at") or 0.0), ctx[0], ctx[1], ctx[2]
        )[0]
        route = str(entry.get("route_id") or "").strip()
        route_txt = f" via {route}" if route else ""
        tier_txt = (
            "Peu fiable"
            if est.price_tier == PriceTier.UNKNOWN
            else est.price_tier.label
        )
        weak_txt = " (peu fiable)" if estimate_is_low_confidence(est) else ""
        price_txt = display_price_or_fallback(est, ctx[0], ctx[1], ctx[2])
        self.var_status.set(
            f"Historique Ctrl+C {stamp}{route_txt} — {tier_txt} ({price_txt}){weak_txt}"
        )

    # ------------------------------------------------------------------
    # Discord T15 deal watcher runtime (worker -> ui_queue -> Tk thread)
    # ------------------------------------------------------------------

    def _scrub_discord_secret(self, text: Any, token: str | None = None) -> str:
        cfg = getattr(self, "config", None)
        cfg_token = ""
        if isinstance(cfg, dict):
            raw = cfg.get("discord_bot_token")
            if isinstance(raw, str):
                cfg_token = raw
        out = sanitize_discord_text(text, cfg_token)
        if token:
            out = sanitize_discord_text(out, token)
        return out

    def _set_discord_status(self, text: Any, *, status_bar: bool = False) -> None:
        cleaned = self._scrub_discord_secret(text)
        var = getattr(self, "var_discord_status", None)
        if var is not None:
            try:
                var.set(cleaned)
            except Exception:
                pass
        if status_bar:
            sb = getattr(self, "var_status", None)
            if sb is not None:
                try:
                    sb.set(cleaned)
                except Exception:
                    pass

    def _discord_runtime_settings_from_config(self) -> dict[str, Any]:
        cfg = getattr(self, "config", None)
        if not isinstance(cfg, dict):
            cfg = {}
        channel_raw = cfg.get("discord_channel_url", DEFAULT_DISCORD_CHANNEL_URL)
        if isinstance(channel_raw, str):
            channel = channel_raw.strip()
        else:
            channel = DEFAULT_DISCORD_CHANNEL_URL
        token_raw = cfg.get("discord_bot_token", "")
        token = token_raw.strip() if isinstance(token_raw, str) else ""
        return {
            "enabled": bool(cfg.get("discord_watch_enabled", False)),
            "mode": normalize_discord_watch_mode(
                cfg.get("discord_watch_mode", DISCORD_MODE_EXTENSION)
            ),
            "bridge_port": clamp_discord_bridge_port(
                cfg.get("discord_bridge_port", DEFAULT_DISCORD_BRIDGE_PORT)
            ),
            "channel": channel,
            "token": token,
            "min_ratio": parse_float_setting(
                cfg.get("discord_min_maps_per_divine", 15.0),
                15.0,
                minimum=0.0,
            ),
            "include_sold": bool(cfg.get("discord_include_sold", False)),
            "require_non_corrupted": bool(
                cfg.get("discord_require_non_corrupted", False)
            ),
            "interval": clamp_int_setting(
                cfg.get("discord_poll_interval_seconds", 15),
                15,
                minimum=10,
                maximum=300,
            ),
        }

    def _discord_runtime_settings_from_vars(self) -> dict[str, Any]:
        base = self._discord_runtime_settings_from_config()

        def _read(name: str) -> Any:
            var = getattr(self, name, None)
            if var is None:
                return None
            try:
                return var.get()
            except Exception:
                return None

        enabled_raw = _read("var_discord_enabled")
        mode_raw = _read("var_discord_mode")
        port_raw = _read("var_discord_bridge_port")
        channel_raw = _read("var_discord_channel")
        token_raw = _read("var_discord_token")
        min_raw = _read("var_discord_min_ratio")
        sold_raw = _read("var_discord_include_sold")
        nc_raw = _read("var_discord_require_non_corrupted")
        poll_raw = _read("var_discord_poll_interval")
        return {
            "enabled": bool(enabled_raw) if enabled_raw is not None else base["enabled"],
            "mode": (
                normalize_discord_watch_mode(mode_raw)
                if mode_raw is not None
                else base["mode"]
            ),
            "bridge_port": (
                clamp_discord_bridge_port(port_raw)
                if port_raw is not None
                else base["bridge_port"]
            ),
            "channel": (
                str(channel_raw).strip()
                if channel_raw is not None
                else base["channel"]
            ),
            "token": (
                str(token_raw).strip() if token_raw is not None else base["token"]
            ),
            "min_ratio": (
                parse_float_setting(min_raw, base["min_ratio"], minimum=0.0)
                if min_raw is not None
                else base["min_ratio"]
            ),
            "include_sold": (
                bool(sold_raw) if sold_raw is not None else base["include_sold"]
            ),
            "require_non_corrupted": (
                bool(nc_raw) if nc_raw is not None else base["require_non_corrupted"]
            ),
            "interval": (
                clamp_int_setting(
                    poll_raw, base["interval"], minimum=10, maximum=300
                )
                if poll_raw is not None
                else base["interval"]
            ),
        }

    def _stop_discord_watcher(self) -> None:
        watcher = getattr(self, "_discord_watcher", None)
        self._discord_watcher = None
        self._discord_watcher_sig = None
        if watcher is None:
            return
        stop = getattr(watcher, "stop", None)
        if callable(stop):
            try:
                stop()
            except Exception:
                pass
        for attr in ("thread", "_thread", "_worker_thread"):
            thread = getattr(watcher, attr, None)
            if thread is None:
                continue
            join = getattr(thread, "join", None)
            if callable(join):
                try:
                    if thread is not threading.current_thread():
                        join(timeout=1.0)
                except Exception:
                    pass
            break

    def _stop_discord_bridge(self) -> None:
        bridge = getattr(self, "_discord_bridge", None)
        self._discord_bridge = None
        self._discord_bridge_sig = None
        if bridge is None:
            return
        stop = getattr(bridge, "stop", None)
        if callable(stop):
            try:
                stop()
            except Exception:
                pass

    def _stop_discord_services(self) -> None:
        self._stop_discord_watcher()
        self._stop_discord_bridge()

    def _discord_bridge_snapshot(self) -> dict[str, Any] | None:
        bridge = getattr(self, "_discord_bridge", None)
        if bridge is None:
            return None
        snapshot_fn = getattr(bridge, "status_snapshot", None)
        if not callable(snapshot_fn):
            return None
        try:
            snapshot = snapshot_fn()
        except Exception:
            return None
        return snapshot if isinstance(snapshot, dict) else None

    def _extension_snapshot_status(self) -> str:
        snapshot = self._discord_bridge_snapshot()
        if snapshot is None:
            current = getattr(self, "var_discord_status", None)
            if current is not None:
                try:
                    return str(current.get() or "")
                except Exception:
                    pass
            return ""
        return compose_discord_extension_status(
            format_discord_extension_activity(snapshot)
        )

    def _apply_discord_watch_config(self, force: bool = False) -> None:
        settings = self._discord_runtime_settings_from_config()
        enabled = settings["enabled"]
        mode = normalize_discord_watch_mode(settings["mode"])
        token = settings["token"]
        channel = settings["channel"]
        if not enabled:
            self._stop_discord_services()
            self._set_discord_status(DISCORD_DISABLED_TEXT)
            return
        if mode == DISCORD_MODE_BOT:
            self._apply_discord_bot_watch(settings, force=force)
            return
        self._apply_discord_extension_bridge(settings, force=force)

    def _apply_discord_bot_watch(
        self, settings: dict[str, Any], *, force: bool = False
    ) -> None:
        token = settings["token"]
        channel = settings["channel"]
        sig = (
            DISCORD_MODE_BOT,
            channel,
            token,
            round(float(settings["min_ratio"]), 6),
            bool(settings["include_sold"]),
            bool(settings["require_non_corrupted"]),
            int(settings["interval"]),
        )
        existing_watcher = getattr(self, "_discord_watcher", None)
        existing_bridge = getattr(self, "_discord_bridge", None)
        if (
            not force
            and existing_watcher is not None
            and existing_bridge is None
            and getattr(self, "_discord_watcher_sig", None) == sig
        ):
            return
        self._stop_discord_services()
        if not token:
            self._set_discord_status(DISCORD_TOKEN_REQUIRED_TEXT, status_bar=True)
            return
        if not channel:
            self._set_discord_status(DISCORD_CHANNEL_REQUIRED_TEXT, status_bar=True)
            return
        mod = _get_discord_watch()
        if mod is None:
            self._set_discord_status("Module discord_watch indisponible.", status_bar=True)
            return
        try:
            watcher_cls = getattr(mod, "DiscordChannelWatcher")
            filter_cls = getattr(mod, "DiscordFilter")
            deal_filter = filter_cls(
                min_maps_per_divine=float(settings["min_ratio"]),
                include_sold=bool(settings["include_sold"]),
                require_non_corrupted=bool(settings["require_non_corrupted"]),
            )
            cache_dir = getattr(self, "cache_dir", None)
            state_path = (
                str(Path(cache_dir) / "discord_watch_state.json")
                if cache_dir is not None
                else None
            )
            watcher = watcher_cls(
                channel_url=channel,
                token=token,
                state_path=state_path,
                poll_interval_sec=float(settings["interval"]),
                deal_filter=deal_filter,
                on_deals=self._on_discord_deals_from_worker,
                on_status=self._on_discord_status_from_worker,
            )
            self._discord_watcher = watcher
            self._discord_watcher_sig = sig
            self._set_discord_status("Connexion au salon Discord…")
            watcher.start()
        except Exception as exc:
            self._stop_discord_watcher()
            msg = self._scrub_discord_secret(str(exc), token)
            self._set_discord_status(f"Erreur Discord : {msg}", status_bar=True)

    def _apply_discord_extension_bridge(
        self, settings: dict[str, Any], *, force: bool = False
    ) -> None:
        channel = settings["channel"]
        port = clamp_discord_bridge_port(settings["bridge_port"])
        sig = (
            DISCORD_MODE_EXTENSION,
            channel,
            port,
            round(float(settings["min_ratio"]), 6),
            bool(settings["include_sold"]),
            bool(settings["require_non_corrupted"]),
        )
        existing_bridge = getattr(self, "_discord_bridge", None)
        existing_watcher = getattr(self, "_discord_watcher", None)
        if (
            not force
            and existing_bridge is not None
            and existing_watcher is None
            and getattr(self, "_discord_bridge_sig", None) == sig
        ):
            return
        self._stop_discord_services()
        if not channel:
            self._set_discord_status(DISCORD_CHANNEL_REQUIRED_TEXT, status_bar=True)
            return
        bridge_mod = _get_discord_bridge()
        if bridge_mod is None:
            self._set_discord_status(DISCORD_BRIDGE_MODULE_MISSING_TEXT, status_bar=True)
            return
        watch_mod = _get_discord_watch()
        if watch_mod is None:
            self._set_discord_status("Module discord_watch indisponible.", status_bar=True)
            return
        try:
            bridge_cls = getattr(bridge_mod, "DiscordBridgeServer")
            filter_cls = getattr(watch_mod, "DiscordFilter")
            deal_filter = filter_cls(
                min_maps_per_divine=float(settings["min_ratio"]),
                include_sold=bool(settings["include_sold"]),
                require_non_corrupted=bool(settings["require_non_corrupted"]),
            )
            cache_dir = getattr(self, "cache_dir", None)
            state_path = (
                Path(cache_dir) / "discord_bridge_state.json"
                if cache_dir is not None
                else None
            )
            bridge = bridge_cls(
                port=port,
                channel_url=channel,
                deal_filter=deal_filter,
                state_path=state_path,
                on_deals=self._on_discord_deals_from_worker,
                on_status=self._on_discord_status_from_worker,
            )
            self._discord_bridge = bridge
            self._discord_bridge_sig = sig
            result = bridge.start()
            ok = True
            message = ""
            if isinstance(result, tuple) and len(result) >= 2:
                ok = bool(result[0])
                message = str(result[1] or "")
            elif result is False:
                ok = False
            if not ok:
                self._stop_discord_bridge()
                detail = self._scrub_discord_secret(message) or (
                    f"port {port} indisponible"
                )
                self._set_discord_status(
                    f"Pont extension indisponible : {detail}", status_bar=True
                )
                return
            snapshot = self._discord_bridge_snapshot()
            base = ""
            if snapshot is not None:
                base = self._scrub_discord_secret(str(snapshot.get("message") or ""))
            if not base:
                base = self._scrub_discord_secret(message) or "Pont extension démarré."
            self._set_discord_status(compose_discord_extension_status(base))
        except Exception as exc:
            self._stop_discord_bridge()
            msg = self._scrub_discord_secret(str(exc))
            self._set_discord_status(
                compose_discord_extension_status(f"Pont extension indisponible : {msg}"),
                status_bar=True,
            )

    def _on_discord_deals_from_worker(self, deals: Any) -> None:
        """Called from the watcher thread: only enqueue onto ui_queue (no Tk)."""
        q = getattr(self, "ui_queue", None)
        if q is None:
            return
        try:
            if isinstance(deals, dict):
                payload: Any = deals
            else:
                payload = list(deals or [])
            q.put(("discord_deals", payload))
        except Exception:
            pass

    def _on_discord_status_from_worker(self, status: Any) -> None:
        """Called from the watcher thread: only enqueue onto ui_queue (no Tk)."""
        q = getattr(self, "ui_queue", None)
        if q is None:
            return
        try:
            q.put(("discord_status", self._scrub_discord_secret(str(status or ""))))
        except Exception:
            pass

    def _beep_discord_notice(self) -> None:
        if not getattr(self, "_discord_beep_enabled", True):
            return
        if sys.platform != "win32":
            return
        try:
            import winsound

            winsound.MessageBeep()
        except Exception:
            pass

    def _fallback_deal_lines(self, deal: Any) -> list[str]:
        maps = format_discord_number(getattr(deal, "maps", None))
        divine = format_discord_number(getattr(deal, "divine", None))
        ratio = format_discord_number(_discord_deal_ratio(deal))
        lines = [f"{maps} maps pour {divine} divine ({ratio} maps/div)"]
        author = str(getattr(deal, "author", "") or "").strip()
        if author:
            lines.append(f"Vendeur : {author}")
        content = str(getattr(deal, "content", "") or "").strip()
        if content:
            lines.append(content.splitlines()[0][:200])
        return lines

    def _show_discord_notice(self, notice: dict[str, Any]) -> None:
        toast = getattr(self, "toast", None)
        if toast is None:
            return
        fn = getattr(toast, "show_notice", None)
        if not callable(fn):
            return
        title = str(notice.get("title") or "Deal Discord T15")
        lines = list(notice.get("lines") or [])
        url = notice.get("url")
        try:
            fn(
                title,
                lines,
                duration_ms=12000,
                color="#38BDF8",
                url=url,
            )
        except TypeError:
            try:
                fn(title, lines)
            except Exception:
                pass
        except Exception:
            pass

    def _flush_discord_pending_notices(self) -> None:
        pending = list(getattr(self, "_discord_pending_notices", []) or [])
        if not pending:
            return
        toast = getattr(self, "toast", None)
        if toast is None:
            self._discord_pending_notices = []
            return
        if getattr(toast, "current_mode", "idle") == "loading":
            return
        self._discord_pending_notices = []
        for notice in pending:
            self._show_discord_notice(notice)
        self._beep_discord_notice()

    def _discord_channel_url_for_toast(self) -> str:
        settings = self._discord_runtime_settings_from_config()
        url = settings["channel"] or DEFAULT_DISCORD_CHANNEL_URL
        if url.startswith(("http://", "https://")):
            return url
        if url.isdigit():
            return f"https://discord.com/channels/{url}"
        return DEFAULT_DISCORD_CHANNEL_URL

    def _handle_discord_deals(self, payload: Any) -> None:
        raw = payload.get("deals") if isinstance(payload, dict) else payload
        try:
            deals = [d for d in list(raw or []) if d is not None]
        except TypeError:
            deals = []
        if not deals:
            return
        best = pick_best_discord_deal(deals)
        if best is None:
            return
        title = "Deal Discord T15 — Waystone"
        lines: list[str] | None = None
        mod = _get_discord_watch()
        if mod is not None:
            formatter = getattr(mod, "format_deal_notification", None)
            if callable(formatter):
                try:
                    result = formatter(best)
                    if isinstance(result, (tuple, list)) and len(result) >= 2:
                        title = str(result[0] or title)
                        lines = [str(line) for line in list(result[1] or [])]
                except Exception:
                    lines = None
        if lines is None:
            lines = self._fallback_deal_lines(best)
        if len(deals) > 1:
            lines = list(lines) + [f"{len(deals)} deals dans le message"]
        title = self._scrub_discord_secret(title)
        lines = [self._scrub_discord_secret(line) for line in lines]

        now = time.time()
        history = list(getattr(self, "_discord_history", []) or [])
        for deal in reversed(deals):
            history = append_discord_history(
                history,
                {"deal": deal, "at": now},
                limit=DISCORD_HISTORY_LIMIT,
            )
        self._discord_history = history
        self._refresh_discord_history_view()

        maps = format_discord_number(getattr(best, "maps", None))
        divine = format_discord_number(getattr(best, "divine", None))
        status_line = f"Deal Discord T15 : {maps} maps / {divine} divine"
        sb = getattr(self, "var_status", None)
        if sb is not None:
            try:
                sb.set(self._scrub_discord_secret(status_line))
            except Exception:
                pass

        notice = {
            "title": title,
            "lines": lines,
            "url": self._discord_channel_url_for_toast(),
        }
        toast = getattr(self, "toast", None)
        mode = getattr(toast, "current_mode", "idle") if toast is not None else "idle"
        if mode == "loading":
            pending = list(getattr(self, "_discord_pending_notices", []) or [])
            pending.append(notice)
            self._discord_pending_notices = pending[-DISCORD_HISTORY_LIMIT:]
        else:
            self._show_discord_notice(notice)
            self._beep_discord_notice()

    def _handle_discord_status(self, payload: Any) -> None:
        text = self._scrub_discord_secret(str(payload or ""))
        if not text:
            return
        mode = normalize_discord_watch_mode(
            self._discord_runtime_settings_from_config().get("mode")
        )
        if mode == DISCORD_MODE_EXTENSION or getattr(self, "_discord_bridge", None) is not None:
            text = compose_discord_extension_status(text)
        var = getattr(self, "var_discord_status", None)
        if var is not None:
            try:
                if var.get() == text:
                    return
            except Exception:
                pass
        self._set_discord_status(text)

    def _handle_discord_test_result(self, payload: Any) -> None:
        status = ""
        deals: list[Any] = []
        is_error = False
        if isinstance(payload, dict):
            status = str(payload.get("status") or "")
            try:
                deals = list(payload.get("deals") or [])
            except TypeError:
                deals = []
            is_error = bool(payload.get("error"))
        elif isinstance(payload, (tuple, list)) and len(payload) == 2:
            status = str(payload[0] or "")
            try:
                deals = list(payload[1] or [])
            except TypeError:
                deals = []
        else:
            status = str(payload or "")
        status = self._scrub_discord_secret(status) or "Test Discord terminé."
        self._set_discord_status(status)
        lines = [status]
        if not is_error:
            shown = deals[:DISCORD_TEST_DEALS_LIMIT]
            if shown:
                lines.append(f"{len(shown)} deal(s) T15 détecté(s) :")
                for deal in shown:
                    lines.append(f"• {format_discord_deal_test_line(deal)}")
            else:
                lines.append("Aucun deal T15 détecté dans les derniers messages.")
        text = self._scrub_discord_secret("\n".join(lines))
        var = getattr(self, "var_discord_test_result", None)
        if var is not None:
            try:
                var.set(text)
            except Exception:
                pass

    def _set_discord_test_result(self, text: Any) -> None:
        var = getattr(self, "var_discord_test_result", None)
        if var is None:
            return
        try:
            var.set(self._scrub_discord_secret(text))
        except Exception:
            pass

    def _sync_discord_config_from_settings(self, settings: dict[str, Any]) -> None:
        cfg = getattr(self, "config", None)
        if not isinstance(cfg, dict):
            return
        cfg["discord_watch_enabled"] = bool(settings.get("enabled", False))
        cfg["discord_watch_mode"] = normalize_discord_watch_mode(
            settings.get("mode", DISCORD_MODE_EXTENSION)
        )
        cfg["discord_bridge_port"] = clamp_discord_bridge_port(
            settings.get("bridge_port", DEFAULT_DISCORD_BRIDGE_PORT)
        )
        cfg["discord_channel_url"] = (
            str(settings.get("channel") or "").strip() or DEFAULT_DISCORD_CHANNEL_URL
        )
        cfg["discord_bot_token"] = str(settings.get("token") or "").strip()
        cfg["discord_min_maps_per_divine"] = parse_float_setting(
            settings.get("min_ratio", 15.0), 15.0, minimum=0.0
        )
        cfg["discord_include_sold"] = bool(settings.get("include_sold", False))
        cfg["discord_require_non_corrupted"] = bool(
            settings.get("require_non_corrupted", False)
        )
        cfg["discord_poll_interval_seconds"] = clamp_int_setting(
            settings.get("interval", 15), 15, minimum=10, maximum=300
        )

    def _test_discord_extension_now(
        self,
        settings: dict[str, Any] | None = None,
        result_var: Any = None,
    ) -> str:
        if settings is None:
            settings = self._discord_runtime_settings_from_vars()
        if result_var is None:
            result_var = getattr(self, "var_discord_test_result", None)

        def _set_result(text: Any) -> None:
            cleaned = self._scrub_discord_secret(text)
            if result_var is not None:
                try:
                    result_var.set(cleaned)
                except Exception:
                    pass

        _set_result("")
        # Save/apply the current settings first so the bridge starts if enabled.
        saved = False
        save_fn = getattr(self, "_save_ui_config", None)
        if callable(save_fn):
            try:
                saved = bool(save_fn(silent=True))
            except Exception:
                saved = False
        # Keep runtime keys in sync even if the save hook returned without applying.
        self._sync_discord_config_from_settings(settings)
        try:
            self._apply_discord_watch_config()
        except Exception:
            pass

        if not bool(settings.get("enabled", False)):
            text = DISCORD_EXTENSION_TEST_DISABLED_TEXT
            self._set_discord_status(text)
            _set_result(text)
            return text
        bridge = getattr(self, "_discord_bridge", None)
        if bridge is None:
            current = ""
            var = getattr(self, "var_discord_status", None)
            if var is not None:
                try:
                    current = str(var.get() or "")
                except Exception:
                    current = ""
            text = self._scrub_discord_secret(
                current or "Pont extension indisponible — vérifie le port."
            )
            _set_result(text)
            return text
        snapshot = self._discord_bridge_snapshot()
        activity = self._scrub_discord_secret(
            format_discord_extension_activity(snapshot)
        )
        self._set_discord_status(compose_discord_extension_status(activity))
        _set_result(activity)
        return activity

    def _test_discord_channel_now(self) -> None:
        settings = self._discord_runtime_settings_from_vars()
        token = settings["token"]
        channel = settings["channel"]
        result_var = getattr(self, "var_discord_test_result", None)
        if normalize_discord_watch_mode(settings.get("mode")) == DISCORD_MODE_EXTENSION:
            self._test_discord_extension_now(settings, result_var)
            return
        if result_var is not None:
            try:
                result_var.set("")
            except Exception:
                pass
        if not token:
            self._set_discord_status(DISCORD_TOKEN_REQUIRED_TEXT, status_bar=True)
            if result_var is not None:
                try:
                    result_var.set(DISCORD_TOKEN_REQUIRED_TEXT)
                except Exception:
                    pass
            return
        if not channel:
            self._set_discord_status(DISCORD_CHANNEL_REQUIRED_TEXT, status_bar=True)
            if result_var is not None:
                try:
                    result_var.set(DISCORD_CHANNEL_REQUIRED_TEXT)
                except Exception:
                    pass
            return
        mod = _get_discord_watch()
        if mod is None:
            msg = "Module discord_watch indisponible."
            self._set_discord_status(msg, status_bar=True)
            if result_var is not None:
                try:
                    result_var.set(msg)
                except Exception:
                    pass
            return
        self._set_discord_status("Test du salon Discord en cours…")
        min_ratio = float(settings["min_ratio"])
        include_sold = bool(settings["include_sold"])
        require_nc = bool(settings["require_non_corrupted"])
        interval = int(settings["interval"])
        ui_queue = getattr(self, "ui_queue", None)

        def worker() -> None:
            try:
                deal_filter = mod.DiscordFilter(
                    min_maps_per_divine=min_ratio,
                    include_sold=include_sold,
                    require_non_corrupted=require_nc,
                )
                watcher = mod.DiscordChannelWatcher(
                    channel_url=channel,
                    token=token,
                    state_path=None,
                    poll_interval_sec=float(interval),
                    deal_filter=deal_filter,
                )
                status_text, deals = watcher.test_latest(limit=10)
                payload: dict[str, Any] = {
                    "status": sanitize_discord_text(str(status_text or ""), token),
                    "deals": list(deals or []),
                    "error": False,
                }
            except Exception as exc:
                payload = {
                    "status": "Erreur Discord : "
                    + sanitize_discord_text(str(exc), token),
                    "deals": [],
                    "error": True,
                }
            if ui_queue is not None:
                try:
                    ui_queue.put(("discord_test_result", payload))
                except Exception:
                    pass

        try:
            threading.Thread(
                target=worker, daemon=True, name="DiscordTestWorker"
            ).start()
        except Exception as exc:
            msg = "Erreur Discord : " + self._scrub_discord_secret(str(exc), token)
            self._set_discord_status(msg, status_bar=True)

    def _refresh_discord_history_view(self) -> None:
        listbox = getattr(self, "_settings_discord_history_list", None)
        if listbox is None:
            return
        try:
            listbox.configure(state="normal")
            listbox.delete(0, "end")
            history = list(getattr(self, "_discord_history", []) or [])
            for entry in history[:DISCORD_HISTORY_LIMIT]:
                listbox.insert("end", format_discord_history_entry(entry))
            listbox.configure(state="disabled")
        except Exception:
            pass

    def _open_discord_channel_url(self, _event: Any = None) -> None:
        url = self._discord_channel_url_for_toast()
        try:
            webbrowser.open(url)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Browser-extension mode helpers (folder, help, lightweight polling)
    # ------------------------------------------------------------------

    def _discord_extension_folder(self) -> Path:
        base = getattr(self, "app_dir", None)
        if base is None:
            base = Path(__file__).resolve().parents[1]
        return Path(base) / "discord_bridge_extension"

    def _open_discord_extension_folder(self) -> bool:
        folder = self._discord_extension_folder()
        if not folder.is_dir():
            msg = f"Dossier de l'extension introuvable : {folder}"
            self._set_discord_status(msg)
            try:
                messagebox.showinfo(
                    "Extension Discord",
                    msg
                    + "\n\nLe dossier discord_bridge_extension/ doit se trouver "
                    "à côté de l'application.",
                )
            except Exception:
                pass
            return False
        startfile = getattr(os, "startfile", None)
        if startfile is not None:
            try:
                startfile(str(folder))
            except Exception as exc:
                msg = (
                    "Impossible d'ouvrir le dossier de l'extension : "
                    f"{exc}\n\nDossier : {folder}"
                )
                self._set_discord_status(msg)
                try:
                    messagebox.showinfo("Extension Discord", msg)
                except Exception:
                    pass
                return False
            return True

        # Linux / macOS: xdg-open first, then webbrowser URI fallback.
        opened = False
        last_exc: Exception | None = None
        try:
            subprocess.Popen(
                ["xdg-open", str(folder)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            opened = True
        except Exception as exc:
            last_exc = exc
        if not opened:
            try:
                webbrowser.open(folder.as_uri())
                opened = True
            except Exception as exc:
                last_exc = exc
        if not opened:
            msg = (
                "Impossible d'ouvrir le dossier de l'extension : "
                f"{last_exc}\n\nDossier : {folder}"
            )
            self._set_discord_status(msg)
            try:
                messagebox.showinfo("Extension Discord", msg)
            except Exception:
                pass
            return False
        return True

    def _discord_extension_help_text(self) -> str:
        return (
            "Installer l'extension Discord (sans bot) :\n\n"
            "1) Ouvre le dossier discord_bridge_extension/ (bouton "
            "« Ouvrir le dossier de l'extension »).\n"
            "2) Dans Chrome ou Edge : Extensions → mode développeur → "
            "Charger l'extension non empaquetée → choisis ce dossier.\n"
            "3) Ouvre le salon Discord dans Discord Web et garde l'onglet "
            "ouvert (même en arrière-plan).\n"
            "4) Rafraîchis la page du salon après le démarrage de "
            "WaystoneOracle.\n"
            "5) Coche « Surveiller le salon Discord » dans les paramètres.\n\n"
            "Aucun bot ni token Discord n'est nécessaire ; aucun suivi de "
            "ventes n'est effectué."
        )

    def _show_discord_extension_help(self) -> str:
        text = self._discord_extension_help_text()
        try:
            messagebox.showinfo("Installer l'extension Discord", text)
        except Exception:
            pass
        return text

    def _update_discord_mode_widgets(self) -> None:
        mode = normalize_discord_watch_mode(
            self._discord_runtime_settings_from_vars().get("mode")
        )
        is_extension = mode == DISCORD_MODE_EXTENSION
        token_entry = getattr(self, "_settings_discord_token_entry", None)
        if token_entry is not None:
            try:
                token_entry.configure(
                    state="disabled" if is_extension else "normal",
                    disabledbackground="#1E293B",
                    disabledforeground="#64748B",
                )
            except Exception:
                pass
        token_label = getattr(self, "_settings_discord_token_label", None)
        if token_label is not None:
            try:
                token_label.configure(
                    text=(
                        "Token bot Discord (mode bot uniquement) :"
                        if is_extension
                        else "Token bot Discord :"
                    )
                )
            except Exception:
                pass
        interval_entry = getattr(self, "_settings_discord_interval_entry", None)
        if interval_entry is not None:
            try:
                interval_entry.configure(
                    state="disabled" if is_extension else "normal",
                    disabledbackground="#1E293B",
                    disabledforeground="#64748B",
                )
            except Exception:
                pass
        ext_frame = getattr(self, "_settings_discord_extension_frame", None)
        if ext_frame is not None:
            try:
                if is_extension:
                    mode_row = getattr(self, "_settings_discord_mode_row", None)
                    if mode_row is not None:
                        try:
                            ext_frame.pack(
                                fill=tk.X, pady=(2, 4), after=mode_row
                            )
                        except Exception:
                            ext_frame.pack(fill=tk.X, pady=(2, 4))
                    else:
                        ext_frame.pack(fill=tk.X, pady=(2, 4))
                else:
                    ext_frame.pack_forget()
            except Exception:
                pass

    def _on_discord_mode_changed(self) -> None:
        self._update_discord_mode_widgets()
        self._settings_autosave()
        mode = normalize_discord_watch_mode(
            self._discord_runtime_settings_from_vars().get("mode")
        )
        if mode == DISCORD_MODE_EXTENSION:
            self._tick_discord_bridge_status()
        else:
            self._cancel_discord_status_tick()

    def _cancel_discord_status_tick(self) -> None:
        aid = getattr(self, "_settings_discord_bridge_after_id", None)
        self._settings_discord_bridge_after_id = None
        if not aid:
            return
        root = getattr(self, "root", None)
        after_cancel = getattr(root, "after_cancel", None)
        if callable(after_cancel):
            try:
                after_cancel(aid)
            except Exception:
                pass

    def _schedule_discord_status_tick(self) -> None:
        self._cancel_discord_status_tick()
        if getattr(self, "_closing", False):
            return
        if getattr(self, "_settings_window", None) is None:
            return
        mode = normalize_discord_watch_mode(
            self._discord_runtime_settings_from_vars().get("mode")
        )
        if mode != DISCORD_MODE_EXTENSION:
            return
        root = getattr(self, "root", None)
        after = getattr(root, "after", None)
        if not callable(after):
            return
        try:
            self._settings_discord_bridge_after_id = after(
                DISCORD_BRIDGE_STATUS_POLL_MS, self._tick_discord_bridge_status
            )
        except Exception:
            self._settings_discord_bridge_after_id = None

    def _tick_discord_bridge_status(self) -> None:
        self._settings_discord_bridge_after_id = None
        win = getattr(self, "_settings_window", None)
        if win is None or getattr(self, "_closing", False):
            return
        mode = normalize_discord_watch_mode(
            self._discord_runtime_settings_from_vars().get("mode")
        )
        if mode != DISCORD_MODE_EXTENSION:
            return
        bridge = getattr(self, "_discord_bridge", None)
        if bridge is not None:
            snapshot = self._discord_bridge_snapshot()
            if snapshot is not None:
                activity = self._scrub_discord_secret(
                    format_discord_extension_activity(snapshot)
                )
                self._set_discord_status(
                    compose_discord_extension_status(activity)
                )
        self._schedule_discord_status_tick()

    def _sync_settings_vars_from_config(self) -> None:
        self.var_account.set(str(self.config.get("account_name", "")))
        self.var_league.set(str(self.config.get("league", "auto")))
        self.var_grid.set(str(self.config.get("stash", {}).get("grid_type", "24x24")))
        ratio = parse_float_setting(
            self.config.get("divine_to_chaos_ratio", 22.3),
            22.3,
            minimum=0.0,
            exclusive_min=True,
        )
        self.var_div_manual.set(format_amount(ratio))
        self.var_warmer.set(
            bool(self.config.get("background_anchor_warmer_enabled", True))
        )
        self.var_warmer_interval.set(
            str(
                parse_int_setting(
                    self.config.get("warmer_interval_seconds", 120),
                    120,
                    minimum=60,
                    maximum=86400,
                )
            )
        )
        if hasattr(self, "var_warmer_max_anchors"):
            self.var_warmer_max_anchors.set(
                str(
                    parse_int_setting(
                        self.config.get("warmer_max_anchors_per_pass", 3),
                        3,
                        minimum=1,
                        maximum=50,
                    )
                )
            )
        if hasattr(self, "var_warmer_site_refresh"):
            self.var_warmer_site_refresh.set(
                str(
                    parse_int_setting(
                        self.config.get("warmer_site_refresh_per_pass", 2),
                        2,
                        minimum=0,
                        maximum=50,
                    )
                )
            )
        if hasattr(self, "var_warmer_isp_only"):
            self.var_warmer_isp_only.set(
                bool(self.config.get("warmer_use_isp_only", True))
            )
        self.var_auto_searches.set(
            str(
                parse_int_setting(
                    self.config.get("max_auto_searches_per_scan", 6),
                    6,
                    minimum=0,
                    maximum=100,
                )
            )
        )
        self.var_exact_min.set(
            format_amount(
                parse_float_setting(
                    self.config.get("exact_search_min_chaos", 10.0),
                    10.0,
                    minimum=0.0,
                )
            )
        )
        self.var_startup.set(is_windows_startup_enabled())
        self.var_clipboard.set(
            bool(self.config.get("clipboard_watcher_enabled", True))
        )
        if hasattr(self, "var_mod_count_filter"):
            self.var_mod_count_filter.set(
                bool(self.config.get("waystone_mod_count_filter", False))
            )
        if hasattr(self, "var_inventory_initial_batch"):
            self.var_inventory_initial_batch.set(
                str(
                    clamp_int_setting(
                        self.config.get("inventory_live_initial_batch", 12),
                        12,
                        minimum=1,
                        maximum=50,
                    )
                )
            )
        if hasattr(self, "var_inventory_followup_batch"):
            self.var_inventory_followup_batch.set(
                str(
                    clamp_int_setting(
                        self.config.get("inventory_live_followup_batch", 3),
                        3,
                        minimum=1,
                        maximum=20,
                    )
                )
            )
        if hasattr(self, "var_inventory_followup_delay"):
            self.var_inventory_followup_delay.set(
                str(
                    clamp_int_setting(
                        self.config.get("inventory_live_followup_delay_seconds", 60),
                        60,
                        minimum=15,
                        maximum=3600,
                    )
                )
            )
        discord = self._discord_runtime_settings_from_config()
        if hasattr(self, "var_discord_enabled"):
            self.var_discord_enabled.set(bool(discord["enabled"]))
        if hasattr(self, "var_discord_mode"):
            self.var_discord_mode.set(str(discord["mode"]))
        if hasattr(self, "var_discord_bridge_port"):
            self.var_discord_bridge_port.set(str(int(discord["bridge_port"])))
        if hasattr(self, "var_discord_channel"):
            self.var_discord_channel.set(str(discord["channel"]))
        if hasattr(self, "var_discord_token"):
            self.var_discord_token.set(str(discord["token"]))
        if hasattr(self, "var_discord_min_ratio"):
            self.var_discord_min_ratio.set(
                format_discord_number(discord["min_ratio"])
            )
        if hasattr(self, "var_discord_include_sold"):
            self.var_discord_include_sold.set(bool(discord["include_sold"]))
        if hasattr(self, "var_discord_require_non_corrupted"):
            self.var_discord_require_non_corrupted.set(
                bool(discord["require_non_corrupted"])
            )
        if hasattr(self, "var_discord_poll_interval"):
            self.var_discord_poll_interval.set(str(int(discord["interval"])))
        if hasattr(self, "var_discord_status"):
            current_status = ""
            try:
                current_status = str(self.var_discord_status.get() or "")
            except Exception:
                current_status = ""
            if not current_status:
                if not discord["enabled"]:
                    self.var_discord_status.set(DISCORD_DISABLED_TEXT)
                elif discord["mode"] == DISCORD_MODE_EXTENSION:
                    self.var_discord_status.set(
                        compose_discord_extension_status(
                            "Extension navigateur (sans bot) active."
                        )
                    )
                elif not discord["token"]:
                    self.var_discord_status.set(DISCORD_TOKEN_REQUIRED_TEXT)
                else:
                    self.var_discord_status.set("Prêt")
        if hasattr(self, "var_discord_test_result"):
            self.var_discord_test_result.set("")
        try:
            self._update_discord_mode_widgets()
        except Exception:
            pass
        self.var_settings_feedback.set("")

    def _open_settings(self) -> None:
        win = self._settings_window
        if win is not None:
            try:
                if win.winfo_exists():
                    win.deiconify()
                    win.lift()
                    win.focus_set()
                    return
            except tk.TclError:
                pass
        self._sync_settings_vars_from_config()
        win = tk.Toplevel(self.root)
        self._settings_window = win
        win.title("Paramètres — WaystoneOracle")
        win.configure(bg="#111827")
        _sw, _sh = _query_screen_size(self.root)
        width, height = compute_fitted_window_size(
            _sw, _sh, 700, 800, min_w=560, min_h=440, margin_w=80, margin_h=120
        )
        win.geometry(f"{width}x{height}")
        win.minsize(min(560, width), min(420, height))
        win.transient(self.root)
        try:
            win.grab_set()
        except tk.TclError:
            pass
        win.protocol("WM_DELETE_WINDOW", self._close_settings)

        # Footer is packed before the scrollable body so it always stays visible.
        footer = FlowFrame(win, bg="#111827", padx=14, pady=8, hgap=8, vgap=4)
        footer.pack(fill=tk.X, side=tk.BOTTOM)

        # Scrollable body so all sections fit on any screen height.
        scroll_holder = tk.Frame(win, bg="#111827")
        scroll_holder.pack(fill=tk.BOTH, expand=True)
        settings_canvas = tk.Canvas(
            scroll_holder, bg="#111827", highlightthickness=0, bd=0
        )
        settings_scroll = ttk.Scrollbar(
            scroll_holder, orient=tk.VERTICAL, command=settings_canvas.yview
        )
        settings_canvas.configure(yscrollcommand=settings_scroll.set)
        settings_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        settings_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        content = tk.Frame(settings_canvas, bg="#111827")
        content_window = settings_canvas.create_window(
            (0, 0), window=content, anchor="nw"
        )

        def _sync_settings_scrollregion(_event: Any = None) -> None:
            try:
                settings_canvas.configure(scrollregion=settings_canvas.bbox("all"))
            except tk.TclError:
                pass

        def _sync_settings_canvas_width(event: Any) -> None:
            try:
                settings_canvas.itemconfigure(content_window, width=event.width)
            except tk.TclError:
                pass

        def _settings_mousewheel(event: Any) -> None:
            try:
                delta = getattr(event, "delta", 0)
                num = getattr(event, "num", None)
                if num == 4:
                    settings_canvas.yview_scroll(-1, "units")
                elif num == 5:
                    settings_canvas.yview_scroll(1, "units")
                elif delta:
                    settings_canvas.yview_scroll(int(-delta / 120), "units")
            except Exception:
                pass

        content.bind("<Configure>", _sync_settings_scrollregion)
        settings_canvas.bind("<Configure>", _sync_settings_canvas_width)
        win.bind("<MouseWheel>", _settings_mousewheel)
        win.bind("<Button-4>", _settings_mousewheel)
        win.bind("<Button-5>", _settings_mousewheel)

        def section(title: str) -> tk.Frame:
            frame = tk.Frame(content, bg="#111827", padx=14, pady=7)
            frame.pack(fill=tk.X)
            tk.Label(
                frame,
                text=title,
                bg="#111827",
                fg="#F59E0B",
                font=("Segoe UI", 10, "bold"),
            ).pack(anchor="w", pady=(0, 4))
            return frame

        def bind_autosave(widget: tk.Misc) -> None:
            widget.bind("<FocusOut>", self._settings_autosave)
            widget.bind("<Return>", self._settings_autosave)

        def make_entry(
            parent: tk.Frame, label: str, var: tk.StringVar, width: int = 24
        ) -> tk.Entry:
            row = tk.Frame(parent, bg="#111827")
            row.pack(fill=tk.X, pady=2)
            tk.Label(
                row,
                text=label,
                bg="#111827",
                fg="#CBD5E1",
                font=("Segoe UI", 9),
                width=30,
                anchor="w",
            ).pack(side=tk.LEFT)
            entry = tk.Entry(
                row,
                textvariable=var,
                width=width,
                bg="#0F172A",
                fg="#F8FAFC",
                insertbackground="#F8FAFC",
                relief=tk.FLAT,
                font=("Segoe UI", 9),
            )
            entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
            bind_autosave(entry)
            return entry

        sec_account = section("Compte & onglets")
        tk.Label(
            sec_account,
            text=PRODUCT_NOTE_TEXT,
            bg="#111827",
            fg="#94A3B8",
            font=("Segoe UI", 8),
            wraplength=560,
            justify=tk.LEFT,
            anchor="w",
        ).pack(fill=tk.X, pady=(0, 4))
        make_entry(sec_account, "Compte PoE 2 :", self.var_account)
        make_entry(sec_account, "Ligue :", self.var_league)
        grid_row = tk.Frame(sec_account, bg="#111827")
        grid_row.pack(fill=tk.X, pady=2)
        tk.Label(
            grid_row,
            text="Grille de l'overlay :",
            bg="#111827",
            fg="#CBD5E1",
            font=("Segoe UI", 9),
            width=30,
            anchor="w",
        ).pack(side=tk.LEFT)
        grid_cb = ttk.Combobox(
            grid_row,
            textvariable=self.var_grid,
            values=["12x12", "24x24"],
            width=8,
            state="readonly",
        )
        grid_cb.pack(side=tk.LEFT)
        grid_cb.bind("<<ComboboxSelected>>", self._settings_autosave)

        tk.Label(
            sec_account,
            text="Onglets configurés (analysés par « Tout analyser ») :",
            bg="#111827",
            fg="#CBD5E1",
            font=("Segoe UI", 9),
            anchor="w",
        ).pack(anchor="w", pady=(6, 2))
        tabs_holder = tk.Frame(sec_account, bg="#111827")
        tabs_holder.pack(fill=tk.X)
        self._settings_tabs_list = tk.Listbox(
            tabs_holder,
            height=4,
            bg="#0F172A",
            fg="#F8FAFC",
            selectbackground="#1D4ED8",
            relief=tk.FLAT,
            font=("Segoe UI", 9),
        )
        tabs_scroll = ttk.Scrollbar(
            tabs_holder, orient=tk.VERTICAL, command=self._settings_tabs_list.yview
        )
        self._settings_tabs_list.configure(yscrollcommand=tabs_scroll.set)
        self._settings_tabs_list.pack(side=tk.LEFT, fill=tk.X, expand=True)
        tabs_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self._rebuild_settings_tabs_list()

        add_row = tk.Frame(sec_account, bg="#111827")
        add_row.pack(fill=tk.X, pady=(4, 2))
        self.var_settings_add_tab = tk.StringVar(value="")
        add_entry = tk.Entry(
            add_row,
            textvariable=self.var_settings_add_tab,
            bg="#0F172A",
            fg="#F8FAFC",
            insertbackground="#F8FAFC",
            relief=tk.FLAT,
            font=("Segoe UI", 9),
        )
        add_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))
        add_entry.bind("<Return>", lambda _e: self._settings_add_tab())
        tk.Button(
            add_row,
            text="Ajouter l'onglet",
            bg="#334155",
            fg="#F8FAFC",
            relief=tk.FLAT,
            padx=8,
            pady=2,
            font=("Segoe UI", 8),
            cursor="hand2",
            command=self._settings_add_tab,
        ).pack(side=tk.LEFT, padx=(0, 6))
        tk.Button(
            add_row,
            text="Retirer",
            bg="#334155",
            fg="#F8FAFC",
            relief=tk.FLAT,
            padx=8,
            pady=2,
            font=("Segoe UI", 8),
            cursor="hand2",
            command=self._settings_remove_tab,
        ).pack(side=tk.LEFT)

        detect_row = tk.Frame(sec_account, bg="#111827")
        detect_row.pack(fill=tk.X, pady=(4, 0))
        self.btn_detect_tabs = tk.Button(
            detect_row,
            text="Détecter mes onglets",
            bg="#2563EB",
            fg="#FFFFFF",
            relief=tk.FLAT,
            padx=10,
            pady=3,
            font=("Segoe UI", 9, "bold"),
            cursor="hand2",
            command=self._start_detect_tabs,
        )
        self.btn_detect_tabs.pack(side=tk.LEFT)

        sec_rates = section("Tarifs & analyse")
        make_entry(sec_rates, "Ratio Divine manuel (secours) :", self.var_div_manual, 10)
        auto_rates = bool(self.config.get("auto_currency_rates", True))
        if auto_rates:
            rate_hint = (
                "Taux auto actifs : ce ratio manuel n'est utilisé qu'en secours "
                "et n'est jamais écrasé par les taux live."
            )
        else:
            rate_hint = "Taux auto désactivés : ce ratio manuel est utilisé pour les conversions."
        tk.Label(
            sec_rates,
            text=rate_hint,
            bg="#111827",
            fg="#94A3B8",
            font=("Segoe UI", 8),
            wraplength=560,
            justify=tk.LEFT,
            anchor="w",
        ).pack(fill=tk.X, pady=(0, 4))
        make_entry(sec_rates, "Recherches auto max / analyse :", self.var_auto_searches, 8)
        make_entry(sec_rates, "Recherche exacte min (chaos) :", self.var_exact_min, 8)

        sec_market = section("Marché & inventaire")
        tk.Checkbutton(
            sec_market,
            text="Filtrer le marché par nombre de mods quand connu (expérimental)",
            variable=self.var_mod_count_filter,
            bg="#111827",
            fg="#E2E8F0",
            selectcolor="#0F172A",
            activebackground="#111827",
            activeforeground="#F8FAFC",
            font=("Segoe UI", 9),
            command=self._settings_autosave,
        ).pack(anchor="w")
        make_entry(
            sec_market,
            "Lot live initial inventaire :",
            self.var_inventory_initial_batch,
            8,
        )
        make_entry(
            sec_market,
            "Lot live suivi inventaire :",
            self.var_inventory_followup_batch,
            8,
        )
        make_entry(
            sec_market,
            "Délai entre lots live (s) :",
            self.var_inventory_followup_delay,
            8,
        )

        sec_warmer = section("Veille & démarrage")
        tk.Checkbutton(
            sec_warmer,
            text="Veille cache ISP en arrière-plan (ancres + sites)",
            variable=self.var_warmer,
            bg="#111827",
            fg="#E2E8F0",
            selectcolor="#0F172A",
            activebackground="#111827",
            activeforeground="#F8FAFC",
            font=("Segoe UI", 9),
            command=self._settings_autosave,
        ).pack(anchor="w")
        make_entry(sec_warmer, "Intervalle veille cache (secondes) :", self.var_warmer_interval, 8)
        make_entry(sec_warmer, "Ancres max / passe :", self.var_warmer_max_anchors, 8)
        make_entry(sec_warmer, "Sites max / passe :", self.var_warmer_site_refresh, 8)
        tk.Checkbutton(
            sec_warmer,
            text="Veille via routes ISP uniquement (jamais en direct)",
            variable=self.var_warmer_isp_only,
            bg="#111827",
            fg="#E2E8F0",
            selectcolor="#0F172A",
            activebackground="#111827",
            activeforeground="#F8FAFC",
            font=("Segoe UI", 9),
            command=self._settings_autosave,
        ).pack(anchor="w")
        tk.Checkbutton(
            sec_warmer,
            text=(
                "Lancer au démarrage de Windows (réduit)"
                if sys.platform == "win32"
                else "Lancer au démarrage de la session (réduit)"
            ),
            variable=self.var_startup,
            bg="#111827",
            fg="#38BDF8",
            selectcolor="#0F172A",
            activebackground="#111827",
            activeforeground="#7DD3FC",
            font=("Segoe UI", 9, "bold"),
            command=self._settings_toggle_startup,
        ).pack(anchor="w", pady=(4, 0))

        sec_network = section("Réseau & IP externes")
        tk.Label(
            sec_network,
            textvariable=self.var_proxy_summary,
            bg="#111827",
            fg="#38BDF8",
            font=("Segoe UI", 9),
            wraplength=560,
            justify=tk.LEFT,
            anchor="w",
        ).pack(fill=tk.X, pady=(0, 4))
        tk.Label(
            sec_network,
            text=(
                "Les IP externes (proxies HTTP/HTTPS) répartissent les recherches et évitent "
                "de partager les limites de votre connexion. La connexion directe reste "
                "toujours disponible en secours."
            ),
            bg="#111827",
            fg="#94A3B8",
            font=("Segoe UI", 8),
            wraplength=560,
            justify=tk.LEFT,
            anchor="w",
        ).pack(fill=tk.X, pady=(0, 4))
        tk.Button(
            sec_network,
            text="Ajouter / gérer des IP externes…",
            bg="#0F766E",
            fg="#F0FDFA",
            relief=tk.FLAT,
            padx=10,
            pady=4,
            font=("Segoe UI", 9, "bold"),
            cursor="hand2",
            command=self._settings_open_proxy_manager,
        ).pack(anchor="w", pady=(0, 2))
        self._refresh_proxy_summary_labels()

        sec_maint = section("Maintenance")
        maint_row = tk.Frame(sec_maint, bg="#111827")
        maint_row.pack(fill=tk.X, pady=(0, 4))
        tk.Button(
            maint_row,
            text="Recalibrer l'overlay",
            bg="#334155",
            fg="#F8FAFC",
            relief=tk.FLAT,
            padx=10,
            pady=3,
            font=("Segoe UI", 9),
            cursor="hand2",
            command=self._settings_recalibrate,
        ).pack(side=tk.LEFT, padx=(0, 6))
        tk.Button(
            maint_row,
            text="Calibrer l'inventaire",
            bg="#334155",
            fg="#F8FAFC",
            relief=tk.FLAT,
            padx=10,
            pady=3,
            font=("Segoe UI", 9),
            cursor="hand2",
            command=self._open_inventory_calibration,
        ).pack(side=tk.LEFT, padx=(0, 6))
        tk.Button(
            maint_row,
            text="Recentrer le toast Ctrl+C",
            bg="#334155",
            fg="#F8FAFC",
            relief=tk.FLAT,
            padx=10,
            pady=3,
            font=("Segoe UI", 9),
            cursor="hand2",
            command=self._settings_reset_toast_position,
        ).pack(side=tk.LEFT, padx=(0, 6))
        tk.Button(
            maint_row,
            text="Diagnostics routes",
            bg="#334155",
            fg="#F8FAFC",
            relief=tk.FLAT,
            padx=10,
            pady=3,
            font=("Segoe UI", 9),
            cursor="hand2",
            command=self._settings_open_diagnostics,
        ).pack(side=tk.LEFT, padx=(0, 6))
        tk.Button(
            maint_row,
            text="Vider le cache local…",
            bg="#7F1D1D",
            fg="#FEE2E2",
            relief=tk.FLAT,
            padx=10,
            pady=3,
            font=("Segoe UI", 9),
            cursor="hand2",
            command=self._settings_clear_cache,
        ).pack(side=tk.LEFT)

        maint_row2 = tk.Frame(sec_maint, bg="#111827")
        maint_row2.pack(fill=tk.X, pady=(0, 4))
        tk.Button(
            maint_row2,
            text="Revoir le guide",
            bg="#334155",
            fg="#F8FAFC",
            relief=tk.FLAT,
            padx=10,
            pady=3,
            font=("Segoe UI", 9),
            cursor="hand2",
            command=self._settings_open_setup,
        ).pack(side=tk.LEFT)

        sec_discord = section("Veille Discord — deals T15")
        tk.Label(
            sec_discord,
            text=(
                "Deux méthodes : extension navigateur (sans bot, recommandée) ou "
                "bot Discord (token). Aucun suivi de ventes n'est effectué."
            ),
            bg="#111827",
            fg="#94A3B8",
            font=("Segoe UI", 8),
            wraplength=560,
            justify=tk.LEFT,
            anchor="w",
        ).pack(fill=tk.X, pady=(0, 4))
        mode_row = tk.Frame(sec_discord, bg="#111827")
        mode_row.pack(fill=tk.X, pady=(0, 2))
        self._settings_discord_mode_row = mode_row
        tk.Label(
            mode_row,
            text="Méthode de lecture :",
            bg="#111827",
            fg="#CBD5E1",
            font=("Segoe UI", 9),
            anchor="w",
        ).pack(anchor="w")
        tk.Radiobutton(
            mode_row,
            text=DISCORD_EXTENSION_RECOMMENDED_LABEL,
            variable=self.var_discord_mode,
            value=DISCORD_MODE_EXTENSION,
            bg="#111827",
            fg="#E2E8F0",
            selectcolor="#0F172A",
            activebackground="#111827",
            activeforeground="#F8FAFC",
            font=("Segoe UI", 9),
            command=self._on_discord_mode_changed,
        ).pack(anchor="w")
        tk.Radiobutton(
            mode_row,
            text=DISCORD_BOT_MODE_LABEL,
            variable=self.var_discord_mode,
            value=DISCORD_MODE_BOT,
            bg="#111827",
            fg="#E2E8F0",
            selectcolor="#0F172A",
            activebackground="#111827",
            activeforeground="#F8FAFC",
            font=("Segoe UI", 9),
            command=self._on_discord_mode_changed,
        ).pack(anchor="w")
        ext_frame = tk.Frame(sec_discord, bg="#111827")
        self._settings_discord_extension_frame = ext_frame
        tk.Label(
            ext_frame,
            text=(
                "Extension navigateur (sans bot) :\n"
                "1) Installe l'extension locale depuis le dossier "
                "discord_bridge_extension/ (Chrome/Edge → extensions → mode "
                "développeur → Charger l'extension non empaquetée).\n"
                "2) Ouvre le salon dans Discord Web et garde l'onglet ouvert "
                "(même en arrière-plan).\n"
                "3) Rafraîchis la page après le démarrage de l'app.\n"
                "4) Coche la surveillance Discord ci-dessous."
            ),
            bg="#111827",
            fg="#CBD5E1",
            font=("Segoe UI", 8),
            wraplength=560,
            justify=tk.LEFT,
            anchor="w",
        ).pack(fill=tk.X, pady=(2, 2))
        ext_buttons = tk.Frame(ext_frame, bg="#111827")
        ext_buttons.pack(fill=tk.X, pady=(2, 2))
        tk.Button(
            ext_buttons,
            text="Ouvrir le dossier de l'extension",
            bg="#1D4ED8",
            fg="#EFF6FF",
            relief=tk.FLAT,
            padx=10,
            pady=3,
            font=("Segoe UI", 9, "bold"),
            cursor="hand2",
            command=self._open_discord_extension_folder,
        ).pack(side=tk.LEFT)
        tk.Button(
            ext_buttons,
            text="Comment installer ?",
            bg="#334155",
            fg="#E2E8F0",
            relief=tk.FLAT,
            padx=10,
            pady=3,
            font=("Segoe UI", 9),
            cursor="hand2",
            command=self._show_discord_extension_help,
        ).pack(side=tk.LEFT, padx=(8, 0))
        tk.Checkbutton(
            sec_discord,
            text="Surveiller le salon Discord (notifications deals T15)",
            variable=self.var_discord_enabled,
            bg="#111827",
            fg="#E2E8F0",
            selectcolor="#0F172A",
            activebackground="#111827",
            activeforeground="#F8FAFC",
            font=("Segoe UI", 9),
            command=self._settings_autosave,
        ).pack(anchor="w")
        make_entry(sec_discord, "URL / ID salon Discord :", self.var_discord_channel, 36)
        tk.Label(
            sec_discord,
            text=(
                "Mode bot : crée un bot Discord, invite-le au salon avec Lecture "
                "des messages + Message Content Intent, colle son token ; le token "
                "reste local dans config.json."
            ),
            bg="#111827",
            fg="#64748B",
            font=("Segoe UI", 8),
            wraplength=560,
            justify=tk.LEFT,
            anchor="w",
        ).pack(fill=tk.X, pady=(0, 2))
        token_row = tk.Frame(sec_discord, bg="#111827")
        token_row.pack(fill=tk.X, pady=2)
        token_label = tk.Label(
            token_row,
            text="Token bot Discord (mode bot uniquement) :",
            bg="#111827",
            fg="#CBD5E1",
            font=("Segoe UI", 9),
            width=30,
            anchor="w",
        )
        token_label.pack(side=tk.LEFT)
        self._settings_discord_token_label = token_label
        token_entry = tk.Entry(
            token_row,
            textvariable=self.var_discord_token,
            width=24,
            show="•",
            bg="#0F172A",
            fg="#F8FAFC",
            insertbackground="#F8FAFC",
            relief=tk.FLAT,
            font=("Segoe UI", 9),
        )
        token_entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
        bind_autosave(token_entry)
        self._settings_discord_token_entry = token_entry
        tk.Label(
            sec_discord,
            text="Token bot (Authorization: Bot …) — masqué, reste local dans config.json.",
            bg="#111827",
            fg="#64748B",
            font=("Segoe UI", 8),
            anchor="w",
        ).pack(fill=tk.X, pady=(0, 2))
        make_entry(
            sec_discord, "Ratio min maps / divine :", self.var_discord_min_ratio, 8
        )
        tk.Label(
            sec_discord,
            text=(
                "Alerte si ratio ≥ X maps par divine (ex. 20 maps=1d, 60=3d, 60=4d...). "
                "Mets 1 pour tout voir."
            ),
            bg="#111827",
            fg="#94A3B8",
            font=("Segoe UI", 8),
            wraplength=560,
            justify=tk.LEFT,
            anchor="w",
        ).pack(fill=tk.X, pady=(0, 4))
        tk.Checkbutton(
            sec_discord,
            text="Inclure les annonces SOLD/CLOSED",
            variable=self.var_discord_include_sold,
            bg="#111827",
            fg="#E2E8F0",
            selectcolor="#0F172A",
            activebackground="#111827",
            activeforeground="#F8FAFC",
            font=("Segoe UI", 9),
            command=self._settings_autosave,
        ).pack(anchor="w")
        tk.Checkbutton(
            sec_discord,
            text="Waystones non-corrompues uniquement",
            variable=self.var_discord_require_non_corrupted,
            bg="#111827",
            fg="#E2E8F0",
            selectcolor="#0F172A",
            activebackground="#111827",
            activeforeground="#F8FAFC",
            font=("Segoe UI", 9),
            command=self._settings_autosave,
        ).pack(anchor="w")
        make_entry(
            sec_discord,
            "Port local du pont extension :",
            self.var_discord_bridge_port,
            8,
        )
        self._settings_discord_interval_entry = make_entry(
            sec_discord,
            "Intervalle de vérification bot (s) :",
            self.var_discord_poll_interval,
            8,
        )
        discord_test_row = tk.Frame(sec_discord, bg="#111827")
        discord_test_row.pack(fill=tk.X, pady=(4, 2))
        tk.Button(
            discord_test_row,
            text="Tester le salon maintenant",
            bg="#0F766E",
            fg="#F0FDFA",
            relief=tk.FLAT,
            padx=10,
            pady=3,
            font=("Segoe UI", 9, "bold"),
            cursor="hand2",
            command=self._test_discord_channel_now,
        ).pack(side=tk.LEFT)
        tk.Label(
            sec_discord,
            textvariable=self.var_discord_status,
            bg="#111827",
            fg="#38BDF8",
            font=("Segoe UI", 9, "bold"),
            wraplength=560,
            justify=tk.LEFT,
            anchor="w",
        ).pack(fill=tk.X, pady=(2, 0))
        tk.Label(
            sec_discord,
            textvariable=self.var_discord_test_result,
            bg="#111827",
            fg="#E2E8F0",
            font=("Segoe UI", 8),
            wraplength=560,
            justify=tk.LEFT,
            anchor="w",
        ).pack(fill=tk.X, pady=(2, 0))
        tk.Label(
            sec_discord,
            text="Historique des deals :",
            bg="#111827",
            fg="#CBD5E1",
            font=("Segoe UI", 9),
            anchor="w",
        ).pack(anchor="w", pady=(4, 2))
        discord_hist_holder = tk.Frame(sec_discord, bg="#111827")
        discord_hist_holder.pack(fill=tk.X)
        self._settings_discord_history_list = tk.Listbox(
            discord_hist_holder,
            height=5,
            bg="#0F172A",
            fg="#F8FAFC",
            selectbackground="#1D4ED8",
            relief=tk.FLAT,
            font=("Segoe UI", 8),
            state=tk.DISABLED,
            exportselection=False,
        )
        discord_hist_scroll = ttk.Scrollbar(
            discord_hist_holder,
            orient=tk.VERTICAL,
            command=self._settings_discord_history_list.yview,
        )
        self._settings_discord_history_list.configure(
            yscrollcommand=discord_hist_scroll.set
        )
        self._settings_discord_history_list.pack(
            side=tk.LEFT, fill=tk.X, expand=True
        )
        discord_hist_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self._settings_discord_history_list.bind(
            "<Double-Button-1>", self._open_discord_channel_url
        )
        self._refresh_discord_history_view()
        try:
            self._update_discord_mode_widgets()
        except Exception:
            pass

        footer.add(
            tk.Label(
                footer,
                text="Enregistrement automatique à la modification / sortie de champ.",
                bg="#111827",
                fg="#64748B",
                font=("Segoe UI", 8),
            )
        )
        self._settings_feedback_label = footer.add(
            tk.Label(
                footer,
                textvariable=self.var_settings_feedback,
                bg="#111827",
                fg="#4ADE80",
                font=("Segoe UI", 8),
            )
        )
        footer.add(
            tk.Button(
                footer,
                text="Fermer",
                bg="#F59E0B",
                fg="#111827",
                relief=tk.FLAT,
                padx=12,
                pady=3,
                font=("Segoe UI", 9, "bold"),
                cursor="hand2",
                command=self._close_settings,
            )
        )
        center_toplevel_over_root(win, self.root, width, height)
        self._update_action_buttons()
        self._schedule_discord_status_tick()

    def _close_settings(self) -> None:
        self._cancel_discord_status_tick()
        win = self._settings_window
        self._settings_window = None
        self._settings_tabs_list = None
        self._settings_feedback_label = None
        self._settings_discord_history_list = None
        self._settings_discord_token_entry = None
        self._settings_discord_token_label = None
        self._settings_discord_interval_entry = None
        self._settings_discord_extension_frame = None
        self._settings_discord_mode_row = None
        self.btn_detect_tabs = None
        if win is not None:
            try:
                win.grab_release()
            except tk.TclError:
                pass
            try:
                win.destroy()
            except tk.TclError:
                pass

    def _settings_autosave(self, _event: Any = None) -> None:
        if self._closing:
            return
        ok = self._save_ui_config(silent=True)
        self.var_settings_feedback.set(autosave_feedback_text(ok))
        label = getattr(self, "_settings_feedback_label", None)
        if label is not None:
            try:
                label.configure(fg="#4ADE80" if ok else "#F87171")
            except tk.TclError:
                pass
        self._settings_feedback_token += 1
        token = self._settings_feedback_token

        def clear_feedback() -> None:
            if token == self._settings_feedback_token and not self._closing:
                try:
                    self.var_settings_feedback.set("")
                except tk.TclError:
                    pass

        try:
            self.root.after(1800, clear_feedback)
        except tk.TclError:
            pass

    def _settings_add_tab(self) -> None:
        name = self.var_settings_add_tab.get().strip()
        if not name:
            return
        tabs = self._configured_tabs()
        if name.lower() in {t.lower() for t in tabs}:
            self.var_status.set(f"L'onglet « {name} » est déjà configuré.")
            return
        self._apply_selected_tabs(tabs + [name])
        try:
            self.var_settings_add_tab.set("")
        except tk.TclError:
            pass
        self._rebuild_settings_tabs_list()

    def _settings_remove_tab(self) -> None:
        listbox = self._settings_tabs_list
        if listbox is None:
            return
        try:
            selection = listbox.curselection()
        except tk.TclError:
            return
        if not selection:
            return
        text = listbox.get(selection[0])
        tab = text.replace("▶", "", 1).strip()
        tabs = self._configured_tabs()
        self._apply_selected_tabs([t for t in tabs if t.lower() != tab.lower()])
        self._rebuild_settings_tabs_list()

    def _settings_toggle_startup(self) -> None:
        self._on_toggle_startup()
        self._settings_autosave()

    def _settings_recalibrate(self) -> None:
        self._close_settings()
        self._open_calibration()

    def _settings_open_setup(self) -> None:
        self._settings_autosave()
        self._close_settings()
        self.root.after(50, self._open_setup_onboarding)

    def _settings_open_guide(self) -> None:
        self._settings_open_setup()

    def _settings_reset_toast_position(self) -> None:
        toast = getattr(self, "toast", None)
        reset = getattr(toast, "reset_position", None)
        if callable(reset):
            try:
                reset()
                return
            except Exception:
                pass
        self._on_toast_position_reset()

    def _settings_open_diagnostics(self) -> None:
        self._close_settings()
        self._open_diagnostics()

    def _settings_open_proxy_manager(self) -> None:
        self._open_proxy_manager()

    def _settings_clear_cache(self) -> None:
        self._clear_cache()
        self._rebuild_settings_tabs_list()

    def _open_diagnostics(self) -> None:
        win = self._diagnostics_window
        if win is not None:
            try:
                if win.winfo_exists():
                    self._refresh_diagnostics_all()
                    win.deiconify()
                    win.lift()
                    win.focus_set()
                    return
            except tk.TclError:
                pass
        self._close_diagnostics()
        win = tk.Toplevel(self.root)
        self._diagnostics_window = win
        win.title("Diagnostics — routes, calibration & rate-limit")
        win.configure(bg="#111827")
        _sw, _sh = _query_screen_size(self.root)
        width, height = compute_fitted_window_size(
            _sw, _sh, 760, 500, min_w=560, min_h=320, margin_w=60, margin_h=100
        )
        win.geometry(f"{width}x{height}")
        win.minsize(min(520, width), min(300, height))
        win.transient(self.root)
        win.protocol("WM_DELETE_WINDOW", self._close_diagnostics)

        diag_row = FlowFrame(win, bg="#111827", padx=12, pady=8, hgap=8, vgap=4)
        diag_row.pack(fill=tk.X, side=tk.BOTTOM)

        content_holder = tk.Frame(win, bg="#111827")
        content_holder.pack(fill=tk.BOTH, expand=True)
        content_holder.rowconfigure(0, weight=1)
        content_holder.columnconfigure(0, weight=1)
        diag_canvas = tk.Canvas(
            content_holder, bg="#111827", highlightthickness=0, bd=0
        )
        diag_scroll = ttk.Scrollbar(
            content_holder, orient=tk.VERTICAL, command=diag_canvas.yview
        )
        diag_canvas.configure(yscrollcommand=diag_scroll.set)
        diag_scroll.grid(row=0, column=1, sticky="ns")
        diag_canvas.grid(row=0, column=0, sticky="nsew")
        content = tk.Frame(diag_canvas, bg="#111827")
        content_window = diag_canvas.create_window(
            (0, 0), window=content, anchor="nw"
        )

        diag_cal_label: list[tk.Label] = []

        def _sync_diag_scrollregion(_event: Any = None) -> None:
            try:
                diag_canvas.configure(scrollregion=diag_canvas.bbox("all"))
            except Exception:
                pass

        def _sync_diag_width(event: Any) -> None:
            try:
                width_px = max(1, int(event.width))
                diag_canvas.itemconfigure(content_window, width=width_px)
                wrap = max(200, width_px - 28)
                for label in diag_cal_label:
                    label.configure(wraplength=wrap)
            except Exception:
                pass

        content.bind("<Configure>", _sync_diag_scrollregion)
        diag_canvas.bind("<Configure>", _sync_diag_width)

        def _diag_mousewheel(event: Any) -> Any:
            try:
                num = getattr(event, "num", None)
                if num == 4:
                    units = -1
                elif num == 5:
                    units = 1
                else:
                    delta = getattr(event, "delta", 0) or 0
                    if not delta:
                        return None
                    units = -1 if delta > 0 else 1
                diag_canvas.yview_scroll(units, "units")
                return "break"
            except Exception:
                return None

        for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            diag_canvas.bind(seq, _diag_mousewheel)
            content.bind(seq, _diag_mousewheel)

        tk.Label(
            content,
            text="Santé API par IP / route (rafraîchie chaque seconde)",
            bg="#111827",
            fg="#F8FAFC",
            font=("Segoe UI", 10, "bold"),
        ).pack(anchor="w", padx=12, pady=(10, 4))
        holder = tk.Frame(content, bg="#111827", padx=12, pady=6)
        holder.pack(fill=tk.BOTH, expand=True)
        self.routes_status_frame = tk.Frame(holder, bg="#111827")
        self.routes_status_frame.pack(fill=tk.X)
        self._route_status_widgets = {}
        self._init_routes_status_ui()
        tk.Label(
            content,
            text="Calibration local ↔ live",
            bg="#111827",
            fg="#F8FAFC",
            font=("Segoe UI", 10, "bold"),
        ).pack(anchor="w", padx=12, pady=(6, 2))
        self.var_diag_calibration = tk.StringVar(value="")
        cal_label = tk.Label(
            content,
            textvariable=self.var_diag_calibration,
            bg="#111827",
            fg="#CBD5E1",
            font=("Segoe UI", 8),
            justify=tk.LEFT,
            anchor="w",
            wraplength=max(200, width - 48),
        )
        cal_label.pack(fill=tk.X, padx=12)
        diag_cal_label.append(cal_label)
        tk.Label(
            content,
            text="Auto-contrôle local",
            bg="#111827",
            fg="#F8FAFC",
            font=("Segoe UI", 10, "bold"),
        ).pack(anchor="w", padx=12, pady=(8, 2))
        self.var_diag_selftest = tk.StringVar(value="")
        tk.Label(
            content,
            textvariable=self.var_diag_selftest,
            bg="#111827",
            fg="#94A3B8",
            font=("Segoe UI", 8),
            justify=tk.LEFT,
            anchor="w",
            wraplength=max(200, width - 48),
        ).pack(fill=tk.X, padx=12, pady=(0, 8))

        diag_row.add(
            tk.Button(
                diag_row,
                text="Rafraîchir",
                bg="#334155",
                fg="#F8FAFC",
                relief=tk.FLAT,
                padx=10,
                pady=3,
                font=("Segoe UI", 9),
                cursor="hand2",
                command=self._refresh_diagnostics_all,
            )
        )
        diag_row.add(
            tk.Button(
                diag_row,
                text="Ajouter / gérer les IP externes…",
                bg="#0F766E",
                fg="#F0FDFA",
                relief=tk.FLAT,
                padx=10,
                pady=3,
                font=("Segoe UI", 9),
                cursor="hand2",
                command=self._open_proxy_manager,
            )
        )
        self.var_diag_summary = tk.StringVar(value="")
        diag_row.add(
            tk.Label(
                diag_row,
                textvariable=self.var_diag_summary,
                bg="#111827",
                fg="#CBD5E1",
                font=("Segoe UI", 8),
            )
        )
        self.var_diag_proxy_summary = tk.StringVar(value=self._proxy_summary_text())
        diag_row.add(
            tk.Label(
                diag_row,
                textvariable=self.var_diag_proxy_summary,
                bg="#111827",
                fg="#38BDF8",
                font=("Segoe UI", 8),
            )
        )
        diag_row.add(
            tk.Button(
                diag_row,
                text="Fermer",
                bg="#F59E0B",
                fg="#111827",
                relief=tk.FLAT,
                padx=12,
                pady=3,
                font=("Segoe UI", 9, "bold"),
                cursor="hand2",
                command=self._close_diagnostics,
            )
        )
        center_toplevel_over_root(win, self.root, width, height)
        self._refresh_diagnostics_all()

    def _refresh_diagnostics_all(self) -> None:
        self._refresh_routes_status()
        self._refresh_diagnostics_calibration()
        self._refresh_diagnostics_selftest()

    def _refresh_diagnostics_calibration(self) -> str:
        var = getattr(self, "var_diag_calibration", None)
        stats: Any = None
        pricer = getattr(self, "pricer", None)
        getter = getattr(pricer, "calibration_stats", None)
        if callable(getter):
            try:
                stats = getter()
            except Exception:
                stats = None
        text = format_calibration_stats(stats)
        if var is not None:
            try:
                var.set(text)
            except Exception:
                pass
        return text

    def _refresh_diagnostics_selftest(self) -> str:
        var = getattr(self, "var_diag_selftest", None)
        cfg = getattr(self, "config", None)
        if not isinstance(cfg, dict):
            cfg = {}
        raw_routes = cfg.get("egress_routes")
        routes_count = len(raw_routes) if isinstance(raw_routes, list) else 0
        try:
            calibrated = normalize_inventory_region(cfg.get("inventory_overlay")) is not None
        except Exception:
            calibrated = False
        try:
            toast_pos = cfg.get("toast_position") if isinstance(cfg.get("toast_position"), dict) else None
        except Exception:
            toast_pos = None
        text = format_selftest_summary(
            routes_count=routes_count,
            inventory_calibrated=calibrated,
            toast_position=toast_pos,
            version=APP_VERSION,
            mod_count_filter=bool(cfg.get("waystone_mod_count_filter", False)),
        )
        if var is not None:
            try:
                var.set(text)
            except Exception:
                pass
        return text

    def _close_diagnostics(self) -> None:
        win = self._diagnostics_window
        self._diagnostics_window = None
        self.routes_status_frame = None
        self._route_status_widgets = {}
        self.var_diag_proxy_summary = None
        self.var_diag_calibration = None
        self.var_diag_selftest = None
        if win is not None:
            try:
                win.destroy()
            except tk.TclError:
                pass

    # ------------------------------------------------------------------
    # Table / filters / sorting / selection / detail
    # ------------------------------------------------------------------

    def _refresh_table_stats(self) -> None:
        meta = getattr(self.trade_client, "metadata", None)
        league = resolve_local_league(
            getattr(meta, "league", None) if meta is not None else None,
            self.config.get("league"),
        )
        if not league:
            try:
                self.lbl_db_stats.configure(text="Annonces collectées : — (ligue non chargée)")
            except Exception:
                pass
            return
        try:
            q_cnt, l_cnt = self.market_store.get_stats_counts(
                league,
                self.pricer.quote_ttl_sec,
                self.pricer.listing_ttl_sec,
            )
            self.lbl_db_stats.configure(text=f"Annonces collectées : {l_cnt}")
        except Exception:
            pass

    def _on_toggle_startup(self) -> None:
        enabled = bool(self.var_startup.get())
        ok, msg = set_windows_startup(enabled, self.app_dir)
        if not ok:
            self.var_startup.set(is_windows_startup_enabled())
            try:
                messagebox.showerror("Démarrage automatique", msg)
            except Exception:
                pass
            return
        self.config["start_with_windows"] = enabled
        if self._save_config_safe():
            self.var_status.set(msg)
            if self._settings_window is not None:
                self.var_settings_feedback.set(autosave_feedback_text(True))

    def _save_ui_config(self, silent: bool = False) -> bool:
        old_league = str(self.config.get("league", "auto"))
        old_display = str(self.config.get("display_currency", "auto"))
        old_ratio = self.config.get("divine_to_chaos_ratio", 22.3)
        self.config["account_name"] = self.var_account.get().strip()
        new_league = self.var_league.get().strip() or "auto"
        self.config["league"] = new_league
        self.config["clipboard_watcher_enabled"] = bool(self.var_clipboard.get())
        self.config["background_anchor_warmer_enabled"] = bool(self.var_warmer.get())
        self.config["warmer_interval_seconds"] = parse_warmer_interval_seconds(
            self.var_warmer_interval.get()
            if hasattr(self, "var_warmer_interval")
            else self.config.get("warmer_interval_seconds", 120),
            int(self.config.get("warmer_interval_seconds", 120) or 120),
        )
        self.config["warmer_max_anchors_per_pass"] = parse_int_setting(
            self.var_warmer_max_anchors.get()
            if hasattr(self, "var_warmer_max_anchors")
            else self.config.get("warmer_max_anchors_per_pass", 3),
            parse_int_setting(
                self.config.get("warmer_max_anchors_per_pass", 3),
                3,
                minimum=1,
                maximum=50,
            ),
            minimum=1,
            maximum=50,
        )
        self.config["warmer_site_refresh_per_pass"] = parse_int_setting(
            self.var_warmer_site_refresh.get()
            if hasattr(self, "var_warmer_site_refresh")
            else self.config.get("warmer_site_refresh_per_pass", 2),
            parse_int_setting(
                self.config.get("warmer_site_refresh_per_pass", 2),
                2,
                minimum=0,
                maximum=50,
            ),
            minimum=0,
            maximum=50,
        )
        self.config["warmer_use_isp_only"] = (
            bool(self.var_warmer_isp_only.get())
            if hasattr(self, "var_warmer_isp_only")
            else bool(self.config.get("warmer_use_isp_only", True))
        )
        self.config["max_auto_searches_per_scan"] = parse_int_setting(
            self.var_auto_searches.get()
            if hasattr(self, "var_auto_searches")
            else self.config.get("max_auto_searches_per_scan", 6),
            parse_int_setting(
                self.config.get("max_auto_searches_per_scan", 6), 6, minimum=0, maximum=100
            ),
            minimum=0,
            maximum=100,
        )
        self.config["waystone_mod_count_filter"] = (
            bool(self.var_mod_count_filter.get())
            if hasattr(self, "var_mod_count_filter")
            else bool(self.config.get("waystone_mod_count_filter", False))
        )
        self.config["inventory_live_initial_batch"] = clamp_int_setting(
            self.var_inventory_initial_batch.get()
            if hasattr(self, "var_inventory_initial_batch")
            else self.config.get("inventory_live_initial_batch", 12),
            clamp_int_setting(
                self.config.get("inventory_live_initial_batch", 12),
                12,
                minimum=1,
                maximum=50,
            ),
            minimum=1,
            maximum=50,
        )
        self.config["inventory_live_followup_batch"] = clamp_int_setting(
            self.var_inventory_followup_batch.get()
            if hasattr(self, "var_inventory_followup_batch")
            else self.config.get("inventory_live_followup_batch", 3),
            clamp_int_setting(
                self.config.get("inventory_live_followup_batch", 3),
                3,
                minimum=1,
                maximum=20,
            ),
            minimum=1,
            maximum=20,
        )
        self.config["inventory_live_followup_delay_seconds"] = clamp_int_setting(
            self.var_inventory_followup_delay.get()
            if hasattr(self, "var_inventory_followup_delay")
            else self.config.get("inventory_live_followup_delay_seconds", 60),
            clamp_int_setting(
                self.config.get("inventory_live_followup_delay_seconds", 60),
                60,
                minimum=15,
                maximum=3600,
            ),
            minimum=15,
            maximum=3600,
        )
        self.config["exact_search_min_chaos"] = parse_float_setting(
            self.var_exact_min.get()
            if hasattr(self, "var_exact_min")
            else self.config.get("exact_search_min_chaos", 10.0),
            parse_float_setting(
                self.config.get("exact_search_min_chaos", 10.0),
                10.0,
                minimum=0.0,
            ),
            minimum=0.0,
        )
        # Manual Divine fallback ratio: only the explicit Settings field drives it;
        # live rates displayed elsewhere never overwrite this saved value.
        manual_ratio_text = (
            self.var_div_manual.get()
            if hasattr(self, "var_div_manual")
            else self.config.get("divine_to_chaos_ratio", 22.3)
        )
        self.config["divine_to_chaos_ratio"] = parse_float_setting(
            manual_ratio_text,
            parse_float_setting(old_ratio, 22.3, minimum=0.0, exclusive_min=True),
            minimum=0.0,
            exclusive_min=True,
        )
        grid = (
            self.var_grid.get().strip()
            if hasattr(self, "var_grid")
            else self.config.get("stash", {}).get("grid_type", "24x24")
        )
        if grid not in ("12x12", "24x24"):
            grid = str(self.config.get("stash", {}).get("grid_type", "24x24"))
            if grid not in ("12x12", "24x24"):
                grid = "24x24"
        self.config.setdefault("stash", {})["grid_type"] = grid
        self.config["display_currency"] = (
            self.var_display_currency.get().strip().lower()
            if hasattr(self, "var_display_currency")
            else self._display_currency()
        )
        # Keep temp_tab_name compatible without ever resurrecting a cleared legacy tab.
        tabs = self._configured_tabs()
        if tabs:
            if self._active_tab and self._active_tab.lower() in {
                t.lower() for t in tabs
            }:
                self.config["temp_tab_name"] = self._active_tab
            elif not str(self.config.get("temp_tab_name") or "").strip():
                self.config["temp_tab_name"] = tabs[0]
        elif not self._active_tab:
            self.config["temp_tab_name"] = str(self.config.get("temp_tab_name") or "")
        else:
            self.config["temp_tab_name"] = self._active_tab

        # Discord T15 watcher settings (token stays local in config.json).
        if hasattr(self, "var_discord_enabled"):
            self.config["discord_watch_enabled"] = bool(
                self.var_discord_enabled.get()
            )
        if hasattr(self, "var_discord_mode"):
            self.config["discord_watch_mode"] = normalize_discord_watch_mode(
                self.var_discord_mode.get()
            )
        if hasattr(self, "var_discord_bridge_port"):
            self.config["discord_bridge_port"] = clamp_discord_bridge_port(
                self.var_discord_bridge_port.get()
            )
        if hasattr(self, "var_discord_channel"):
            channel = str(self.var_discord_channel.get() or "").strip()
            self.config["discord_channel_url"] = channel or DEFAULT_DISCORD_CHANNEL_URL
        if hasattr(self, "var_discord_token"):
            self.config["discord_bot_token"] = str(
                self.var_discord_token.get() or ""
            ).strip()
        if hasattr(self, "var_discord_min_ratio"):
            self.config["discord_min_maps_per_divine"] = parse_float_setting(
                self.var_discord_min_ratio.get(),
                parse_float_setting(
                    self.config.get("discord_min_maps_per_divine", 15.0),
                    15.0,
                    minimum=0.0,
                ),
                minimum=0.0,
            )
        if hasattr(self, "var_discord_include_sold"):
            self.config["discord_include_sold"] = bool(
                self.var_discord_include_sold.get()
            )
        if hasattr(self, "var_discord_require_non_corrupted"):
            self.config["discord_require_non_corrupted"] = bool(
                self.var_discord_require_non_corrupted.get()
            )
        if hasattr(self, "var_discord_poll_interval"):
            self.config["discord_poll_interval_seconds"] = clamp_int_setting(
                self.var_discord_poll_interval.get(),
                clamp_int_setting(
                    self.config.get("discord_poll_interval_seconds", 15),
                    15,
                    minimum=10,
                    maximum=300,
                ),
                minimum=10,
                maximum=300,
            )

        # Only drop cached metadata when the league setting actually changed.
        if new_league != old_league:
            try:
                self.trade_client.metadata = None
            except Exception:
                pass

        ok = self._save_config_safe()
        try:
            self.overlay.update_config(self.config["stash"])
        except Exception as exc:
            self._report_ui_error("overlay config", exc)
        self._sync_overlay_tabs()
        self._rebuild_tab_buttons()
        self._broadcast_display_preferences()
        if self._display_currency() != old_display or new_league != old_league:
            self._refresh_rendered_prices()
        self._refresh_table_stats()
        try:
            self._apply_discord_watch_config()
        except Exception as exc:
            self._report_ui_error("veille Discord", exc)
        if ok and not silent:
            discord_warning = (
                bool(self.config.get("discord_watch_enabled", False))
                and normalize_discord_watch_mode(
                    self.config.get("discord_watch_mode", DISCORD_MODE_EXTENSION)
                )
                == DISCORD_MODE_BOT
                and not str(self.config.get("discord_bot_token", "") or "").strip()
            )
            if not discord_warning:
                self.var_status.set("Configuration enregistrée dans config.json.")
        return ok

    def _delete_snapshot(self) -> None:
        try:
            self.scan_snapshot_path.unlink(missing_ok=True)
        except OSError:
            pass

    def _clear_cache(self) -> None:
        if self._busy:
            messagebox.showinfo(
                "Analyse en cours",
                "Attendez la fin de l'analyse en cours avant de vider le cache local.",
            )
            return
        if not messagebox.askyesno(
            "Vider la table locale",
            "Vider la table locale SQLite (quotes + listings), l'analyse affichée "
            "et le cache par onglet ?",
        ):
            return
        try:
            self.pricer.clear_cache()
        except Exception as exc:
            self.var_status.set(f"Erreur vidage table locale : {exc}")
            return
        self._delete_snapshot()
        clear_tab_cache(self.tab_cache_path)
        self._tab_cache = {}
        self._snapshot_dirty = False
        self.scanned_items = []
        self._last_scan_at = None
        self._last_scan_restored = False
        self._last_scan_tab = ""
        self._apply_scan_results([], show_overlay=False)
        self._update_scan_banner()
        self._refresh_table_stats()
        self.var_status.set(
            "Table locale SQLite (quotes + listings), analyse et cache par onglet vidés."
        )

    def _toggle_overlay(self) -> None:
        visible = self.overlay.toggle()
        self._overlay_user_hidden = not visible
        self.btn_overlay.configure(text="Masquer l'overlay" if visible else "Afficher l'overlay")

    # ------------------------------------------------------------------
    # Inventory hover-scan mode (Ctrl+Alt+C sweep + live inventory overlay)
    # ------------------------------------------------------------------

    def _inventory_max_res_brick_max(self) -> int:
        try:
            cfg = getattr(self, "config", {}) or {}
            thresholds = cfg.get("thresholds", {}) or {}
            return int(thresholds.get("max_res_brick_max", -6))
        except (TypeError, ValueError, AttributeError):
            return -6

    def _inventory_now(self) -> float:
        """Injectable monotonic clock used by idle auto-hide / timeout warnings."""
        return time.monotonic()

    def _inventory_grid_provider(self) -> Any:
        """Current calibrated inventory grid region, or None when uncalibrated."""
        cfg = getattr(self, "config", None)
        if not isinstance(cfg, dict):
            cfg = {}
        try:
            region = normalize_inventory_region(cfg.get("inventory_overlay"))
        except Exception:
            region = None
        self._inventory_region = region
        return region

    def _inventory_current_region(self) -> Any:
        try:
            return self._inventory_grid_provider()
        except Exception:
            return getattr(self, "_inventory_region", None)

    def _inventory_overlay_set_region(self, region: Any) -> None:
        overlay = self._inventory_overlay_window()
        setter = getattr(overlay, "set_region", None)
        if callable(setter):
            try:
                setter(region)
            except Exception:
                try:
                    setter(inventory_region_to_dict(region))
                except Exception:
                    pass

    def _create_inventory_scanner(self) -> InventoryHoverScanner:
        kwargs: dict[str, Any] = {
            "parser": parse_waystone_clipboard,
            "max_res_brick_max": self._inventory_max_res_brick_max(),
        }
        try:
            import inspect

            params = inspect.signature(InventoryHoverScanner).parameters
            accepts_grid = "grid_provider" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        except (TypeError, ValueError):
            accepts_grid = True
        if accepts_grid:
            kwargs["grid_provider"] = self._inventory_grid_provider
        try:
            return InventoryHoverScanner(**kwargs)
        except TypeError:
            kwargs.pop("grid_provider", None)
            return InventoryHoverScanner(**kwargs)

    def _inventory_overlay_window(self) -> Any:
        return getattr(self, "inventory_overlay", None)

    def _inventory_overlay_show(self) -> None:
        overlay = self._inventory_overlay_window()
        if overlay is None:
            return
        try:
            show = getattr(overlay, "show", None)
            if callable(show):
                show()
        except Exception:
            pass

    def _update_inventory_hover_button(self) -> None:
        btn = getattr(self, "btn_inventory_hover", None)
        if btn is None:
            return
        enabled = bool(getattr(self, "_inventory_hover_enabled", False))
        try:
            btn.configure(
                text="Survol inventaire : ON" if enabled else "Survol inventaire : OFF",
                bg="#0F766E" if enabled else "#334155",
                fg="#F0FDFA" if enabled else "#CBD5E1",
            )
        except Exception:
            pass

    def _schedule_inventory_tick(self) -> None:
        if getattr(self, "_inventory_hover_after_id", None) is not None:
            return
        root = getattr(self, "root", None)
        if root is None:
            return
        try:
            self._inventory_hover_after_id = root.after(
                INVENTORY_HOVER_TICK_MS, self._tick_inventory_hover
            )
        except Exception:
            self._inventory_hover_after_id = None

    def _schedule_inventory_idle_tick(self) -> None:
        if getattr(self, "_inventory_idle_after_id", None) is not None:
            return
        root = getattr(self, "root", None)
        if root is None:
            return
        try:
            self._inventory_idle_after_id = root.after(
                INVENTORY_IDLE_TICK_MS, self._tick_inventory_idle
            )
        except Exception:
            self._inventory_idle_after_id = None

    def _cancel_inventory_idle_tick(self) -> None:
        aid = getattr(self, "_inventory_idle_after_id", None)
        self._inventory_idle_after_id = None
        if aid is not None:
            root = getattr(self, "root", None)
            try:
                if root is not None:
                    root.after_cancel(aid)
            except Exception:
                pass

    def _inventory_overlay_hide(self) -> None:
        overlay = self._inventory_overlay_window()
        if overlay is None:
            return
        try:
            hide = getattr(overlay, "hide", None)
            if callable(hide):
                hide()
        except Exception:
            pass

    def _check_inventory_idle(self, now: float | None = None) -> bool:
        """Hide the inventory overlay after 8s without a new capture.

        Background live estimates do not reset this timer. Markers stay in
        memory and reappear on the next capture.
        """
        if not getattr(self, "_inventory_hover_enabled", False):
            return False
        try:
            current = self._inventory_now() if now is None else float(now)
        except Exception:
            return False
        last = getattr(self, "_inventory_last_capture_at", None)
        if last is None:
            last = getattr(self, "_inventory_overlay_shown_at", None)
        if last is None:
            return False
        if current - float(last) < INVENTORY_IDLE_HIDE_SEC:
            return False
        overlay = self._inventory_overlay_window()
        if overlay is None or not getattr(overlay, "visible", False):
            return False
        self._inventory_overlay_hide()
        return True

    def _tick_inventory_idle(self) -> None:
        self._inventory_idle_after_id = None
        if getattr(self, "_closing", False) or not getattr(
            self, "_inventory_hover_enabled", False
        ):
            return
        try:
            self._check_inventory_idle()
        except Exception:
            pass
        if not getattr(self, "_closing", False) and getattr(
            self, "_inventory_hover_enabled", False
        ):
            self._schedule_inventory_idle_tick()

    def _toggle_inventory_hover(self) -> None:
        if getattr(self, "_inventory_hover_enabled", False):
            self._stop_inventory_hover()
        else:
            self._start_inventory_hover()

    def _inventory_region_status_text(self, region: Any) -> str:
        data = inventory_region_to_dict(region)
        if not data:
            return INVENTORY_CALIBRATION_REQUIRED_TEXT
        return (
            f"Zone d'inventaire : x={data['x']}, y={data['y']}, "
            f"{data['width']}x{data['height']} ({data['cols']}×{data['rows']})."
        )

    def _save_inventory_overlay_region(self, data: Any) -> bool:
        """Normalize, persist, and apply a calibrated inventory grid region."""
        try:
            region = normalize_inventory_region(data)
        except Exception:
            region = None
        if region is None:
            region_dict = inventory_region_to_dict(data)
            if (
                region_dict is not None
                and region_dict["width"] > 0
                and region_dict["height"] > 0
                and region_dict["x"] >= 0
                and region_dict["y"] >= 0
                and 1 <= region_dict["cols"] <= 24
                and 1 <= region_dict["rows"] <= 24
            ):
                region = normalize_inventory_region(region_dict)
        if region is None:
            status = getattr(self, "var_status", None)
            if status is not None:
                try:
                    status.set("Calibration inventaire invalide — zone non enregistrée.")
                except Exception:
                    pass
            return False
        new_dict = inventory_region_to_dict(region)
        if new_dict is None:
            return False
        cfg = getattr(self, "config", None)
        if not isinstance(cfg, dict):
            cfg = {}
            self.config = cfg
        existing = cfg.get("inventory_overlay")
        merged = dict(existing) if isinstance(existing, dict) else {}
        merged.update(new_dict)
        cfg["inventory_overlay"] = merged
        save = getattr(self, "_save_config_safe", None)
        ok = True
        if callable(save):
            try:
                ok = bool(save())
            except Exception:
                ok = False
        self._inventory_region = region
        self._inventory_overlay_set_region(region)
        try:
            self._refresh_inventory_summary()
            self._refresh_inventory_list()
        except Exception:
            pass
        return ok

    def _open_inventory_calibration(
        self, *, auto_start: bool = False
    ) -> None:
        if getattr(self, "_closing", False):
            return
        existing = getattr(self, "_inventory_cal_window", None)
        if existing is not None:
            win = getattr(existing, "win", None)
            try:
                if win is not None and win.winfo_exists():
                    try:
                        win.deiconify()
                        win.lift()
                    except Exception:
                        pass
                    return
            except Exception:
                pass
            self._inventory_cal_window = None
        root = getattr(self, "root", None)
        if root is None:
            return
        cfg = getattr(self, "config", None)
        raw_region = (
            cfg.get("inventory_overlay") if isinstance(cfg, dict) else None
        )
        calibrated = False
        try:
            calibrated = normalize_inventory_region(raw_region) is not None
        except Exception:
            calibrated = False
        initial: dict[str, Any] = {
            "cols": int(INVENTORY_DEFAULT_REGION["cols"]),
            "rows": int(INVENTORY_DEFAULT_REGION["rows"]),
        }
        if isinstance(raw_region, dict):
            if calibrated:
                initial.update(raw_region)
            else:
                initial["cols"] = int(raw_region.get("cols", initial["cols"]) or initial["cols"])
                initial["rows"] = int(raw_region.get("rows", initial["rows"]) or initial["rows"])
        cls = InventoryCalibrationWindow
        if cls is None:
            status = getattr(self, "var_status", None)
            if status is not None:
                try:
                    status.set("Fenêtre de calibration inventaire indisponible.")
                except Exception:
                    pass
            return

        def on_save(new_region: Any) -> None:
            self._inventory_cal_window = None
            ok = self._save_inventory_overlay_region(new_region)
            if self._inventory_current_region() is not None:
                try:
                    self.var_status.set(
                        f"{INVENTORY_CALIBRATION_SAVED_TEXT} · {autosave_feedback_text(ok)}"
                    )
                except Exception:
                    pass
            if auto_start and not getattr(self, "_closing", False):
                if not getattr(self, "_inventory_hover_enabled", False):
                    self._start_inventory_hover()

        try:
            try:
                window = cls(
                    root,
                    initial,
                    on_save,
                    cols=int(initial.get("cols", 12) or 12),
                    rows=int(initial.get("rows", 5) or 5),
                )
            except TypeError:
                window = cls(root, initial, on_save)
            self._inventory_cal_window = window
        except Exception as exc:
            self._inventory_cal_window = None
            try:
                self._report_ui_error("calibration inventaire", exc)
            except Exception:
                pass
            status = getattr(self, "var_status", None)
            if status is not None:
                try:
                    status.set(f"Calibration inventaire indisponible : {exc}")
                except Exception:
                    pass

    def _start_inventory_hover(self) -> None:
        if getattr(self, "_closing", False):
            return
        if sys.platform.startswith("linux"):
            self._inventory_hover_enabled = False
            try:
                self._update_inventory_hover_button()
            except Exception:
                pass
            status = getattr(self, "var_status", None)
            if status is not None:
                try:
                    status.set(
                        "Survol inventaire automatique indisponible sous Linux "
                        "(Windows uniquement)."
                    )
                except Exception:
                    pass
            return
        region = self._inventory_current_region()
        if region is None:
            status = getattr(self, "var_status", None)
            if status is not None:
                try:
                    status.set(INVENTORY_CALIBRATION_REQUIRED_TEXT)
                except Exception:
                    pass
            self._open_inventory_calibration(auto_start=True)
            return
        scanner = getattr(self, "_inventory_scanner", None)
        if scanner is None:
            try:
                scanner = self._create_inventory_scanner()
            except Exception as exc:
                try:
                    self._report_ui_error("survol inventaire", exc)
                except Exception:
                    pass
                status = getattr(self, "var_status", None)
                if status is not None:
                    try:
                        status.set(f"Survol inventaire indisponible : {exc}")
                    except Exception:
                        pass
                return
            self._inventory_scanner = scanner
        try:
            setter = getattr(scanner, "set_max_res_brick_max", None)
            if callable(setter):
                setter(self._inventory_max_res_brick_max())
            scanner.enable()
        except Exception as exc:
            try:
                self._report_ui_error("survol inventaire", exc)
            except Exception:
                pass
            return
        self._inventory_hover_enabled = True
        self._inventory_tick_error_reported = False
        self._inventory_timeout_warned = False
        now = self._inventory_now()
        self._inventory_last_capture_at = None
        self._inventory_overlay_shown_at = now
        self._update_inventory_hover_button()
        self._inventory_overlay_set_region(region)
        try:
            self._inventory_update_progress(scanner)
        except Exception:
            pass
        self._inventory_overlay_show()
        self._refresh_inventory_summary()
        status = getattr(self, "var_status", None)
        if status is not None:
            try:
                status.set(INVENTORY_MODE_STATUS_TEXT)
            except Exception:
                pass
        self._schedule_inventory_tick()
        self._schedule_inventory_idle_tick()
        try:
            self._refresh_inventory_list()
        except Exception:
            pass

    def _stop_inventory_hover(self, announce: bool = True) -> None:
        self._inventory_hover_enabled = False
        aid = getattr(self, "_inventory_hover_after_id", None)
        self._inventory_hover_after_id = None
        if aid is not None:
            root = getattr(self, "root", None)
            try:
                if root is not None:
                    root.after_cancel(aid)
            except Exception:
                pass
        self._cancel_inventory_live_followup_timer()
        self._inventory_live_generation = (
            int(getattr(self, "_inventory_live_generation", 0) or 0) + 1
        )
        self._inventory_live_initial_done = False
        inflight = getattr(self, "_inventory_live_inflight", None)
        if isinstance(inflight, set):
            inflight.clear()
        self._cancel_inventory_idle_tick()
        self._inventory_timeout_warned = False
        self._inventory_last_capture_at = None
        self._inventory_overlay_shown_at = None
        scanner = getattr(self, "_inventory_scanner", None)
        if scanner is not None:
            try:
                scanner.disable()
            except Exception:
                pass
        self._inventory_overlay_hide()
        self._update_inventory_hover_button()
        try:
            self._refresh_inventory_summary()
        except Exception:
            pass
        if announce:
            status = getattr(self, "var_status", None)
            if status is not None:
                try:
                    status.set(INVENTORY_MODE_OFF_STATUS_TEXT)
                except Exception:
                    pass

    def _clear_inventory_scan(self) -> None:
        items = getattr(self, "inventory_items", None)
        if isinstance(items, dict):
            items.clear()
        else:
            self.inventory_items = {}
        self._cancel_inventory_live_followup_timer()
        self._inventory_live_generation = (
            int(getattr(self, "_inventory_live_generation", 0) or 0) + 1
        )
        self._inventory_live_pending = []
        self._inventory_live_queued = set()
        self._inventory_live_started = set()
        self._inventory_live_initial_done = False
        self._inventory_live_inflight = set()
        scanner = getattr(self, "_inventory_scanner", None)
        if scanner is not None:
            reset = getattr(scanner, "reset", None)
            if callable(reset):
                try:
                    reset()
                except Exception:
                    pass
                if getattr(self, "_inventory_hover_enabled", False):
                    try:
                        scanner.enable()
                    except Exception:
                        pass
        self._inventory_timeout_warned = False
        self._inventory_last_capture_at = None
        overlay = self._inventory_overlay_window()
        if overlay is not None:
            try:
                clear = getattr(overlay, "clear", None)
                if callable(clear):
                    clear()
            except Exception:
                pass
            if not getattr(self, "_inventory_hover_enabled", False):
                try:
                    hide = getattr(overlay, "hide", None)
                    if callable(hide):
                        hide()
                except Exception:
                    pass
        self._inventory_progress_visited = 0
        try:
            region = self._inventory_current_region()
            data = inventory_region_to_dict(region) if region is not None else None
            self._inventory_progress_total = (
                int(data.get("cols", 0)) * int(data.get("rows", 0)) if data else 0
            )
        except Exception:
            self._inventory_progress_total = 0
        try:
            self._inventory_update_progress(scanner)
        except Exception:
            pass
        self._refresh_inventory_summary()
        try:
            self._refresh_inventory_list()
        except Exception:
            pass
        self._inventory_tick_error_reported = False
        status = getattr(self, "var_status", None)
        if status is not None:
            try:
                status.set("Inventaire survol effacé.")
            except Exception:
                pass

    def _inventory_local_league(self) -> str | None:
        try:
            trade_client = getattr(self, "trade_client", None)
            meta = getattr(trade_client, "metadata", None)
            if meta is None:
                peek = getattr(trade_client, "peek_metadata", None)
                if callable(peek):
                    meta = peek()
            cfg = getattr(self, "config", {}) or {}
            league = resolve_local_league(
                getattr(meta, "league", None) if meta is not None else None,
                cfg.get("league"),
            )
            if league:
                return league
            pricer = getattr(self, "pricer", None)
            current = getattr(pricer, "_current_league", None)
            if callable(current):
                try:
                    return str(current(allow_metadata_network=False))
                except TypeError:
                    pass
        except Exception:
            pass
        return None

    def _evaluate_inventory_local(self, item: Any) -> tuple[Any, bool]:
        """Fast local estimate for one hover-captured item (no network wait)."""
        pricer = getattr(self, "pricer", None)
        fn = getattr(pricer, "evaluate_local", None)
        if not callable(fn):
            return None, False
        league = self._inventory_local_league()
        try:
            if league:
                try:
                    result = fn(item, league=league)
                except TypeError:
                    result = fn(item)
            else:
                result = fn(item)
        except Exception:
            return None, False
        if isinstance(result, tuple) and len(result) >= 2:
            return result[0], bool(result[1])
        return result, False

    @staticmethod
    def _inventory_fallback_estimate(item: Any) -> PriceEstimate:
        return PriceEstimate(
            item=item,
            price_tier=PriceTier.UNKNOWN,
            currency="chaos",
            quick_sell=None,
            market_price=None,
            distinct_sellers=0,
            reason="Estimation locale indisponible",
            unverified=True,
        )

    def _inventory_live_config_int(
        self, key: str, default: int, minimum: int, maximum: int
    ) -> int:
        cfg = getattr(self, "config", None)
        raw = cfg.get(key, default) if isinstance(cfg, dict) else default
        return clamp_int_setting(raw, default, minimum=minimum, maximum=maximum)

    def _inventory_live_initial_batch_size(self) -> int:
        return self._inventory_live_config_int("inventory_live_initial_batch", 12, 1, 50)

    def _inventory_live_followup_batch_size(self) -> int:
        return self._inventory_live_config_int("inventory_live_followup_batch", 3, 1, 20)

    def _inventory_live_followup_delay_seconds(self) -> int:
        return self._inventory_live_config_int(
            "inventory_live_followup_delay_seconds", 60, 15, 3600
        )

    def _inventory_display_rates(self) -> tuple[float, float]:
        try:
            _currency, div, exa = self._display_context()
            return float(div), float(exa)
        except Exception:
            return 120.0, 1.0

    def _inventory_live_valid_pending(self) -> list[str]:
        items_map = getattr(self, "inventory_items", None)
        if not isinstance(items_map, dict):
            items_map = {}
        pending = getattr(self, "_inventory_live_pending", None)
        if not isinstance(pending, list):
            pending = []
            self._inventory_live_pending = pending
        valid: list[str] = []
        seen: set[str] = set()
        for raw_key in list(pending):
            key = str(raw_key)
            if key in seen:
                continue
            entry = items_map.get(key)
            if not isinstance(entry, dict):
                continue
            if entry.get("item") is None and entry.get("est") is None:
                continue
            if entry.get("needs_live") is False:
                continue
            seen.add(key)
            valid.append(key)
        pending[:] = valid
        queued = getattr(self, "_inventory_live_queued", None)
        if not isinstance(queued, set):
            queued = set()
            self._inventory_live_queued = queued
        queued.clear()
        queued.update(valid)
        for key in list(valid):
            if key in getattr(self, "_inventory_live_started", set()):
                pending.remove(key)
                queued.discard(key)
        return list(pending)

    def _inventory_live_pending_count(self) -> int:
        pending = getattr(self, "_inventory_live_pending", None)
        if not isinstance(pending, list):
            return 0
        items_map = getattr(self, "inventory_items", None)
        if not isinstance(items_map, dict):
            return 0
        seen: set[str] = set()
        for raw_key in pending:
            key = str(raw_key)
            entry = items_map.get(key)
            if (
                isinstance(entry, dict)
                and (entry.get("item") is not None or entry.get("est") is not None)
                and entry.get("needs_live") is not False
            ):
                seen.add(key)
        return len(seen)

    def _inventory_update_progress(self, scanner: Any = None) -> tuple[int, int]:
        if scanner is None:
            scanner = getattr(self, "_inventory_scanner", None)
        region = self._inventory_current_region()
        visited = getattr(scanner, "visited_cells", None) if scanner is not None else None
        try:
            visited_count, total, unvisited = compute_inventory_progress(visited, region)
        except Exception:
            visited_count, total, unvisited = 0, 0, []
        self._inventory_progress_visited = visited_count
        self._inventory_progress_total = total
        overlay = self._inventory_overlay_window()
        if overlay is not None:
            try:
                setter = getattr(overlay, "set_progress", None)
                if callable(setter):
                    setter(visited_count, total)
            except Exception:
                pass
            try:
                setter = getattr(overlay, "set_unvisited_cells", None)
                if callable(setter):
                    setter(unvisited)
            except Exception:
                pass
        return visited_count, total

    def _cancel_inventory_live_followup_timer(self) -> None:
        aid = getattr(self, "_inventory_live_followup_after_id", None)
        self._inventory_live_followup_after_id = None
        self._inventory_live_next_batch_at = None
        if aid is not None:
            root = getattr(self, "root", None)
            try:
                if root is not None:
                    root.after_cancel(aid)
            except Exception:
                pass

    def _schedule_inventory_live_followup(self) -> bool:
        if getattr(self, "_closing", False) or not getattr(
            self, "_inventory_hover_enabled", False
        ):
            return False
        if getattr(self, "_inventory_live_busy", False):
            return False
        if not self._inventory_live_pending_count():
            return False
        if getattr(self, "_inventory_live_followup_after_id", None) is not None:
            return True
        root = getattr(self, "root", None)
        if root is None:
            return False
        delay = self._inventory_live_followup_delay_seconds()
        try:
            aid = root.after(int(delay * 1000), self._on_inventory_live_followup_timer)
        except Exception:
            self._inventory_live_followup_after_id = None
            self._inventory_live_next_batch_at = None
            return False
        self._inventory_live_followup_after_id = aid
        try:
            now = self._inventory_now()
        except Exception:
            now = time.monotonic()
        self._inventory_live_next_batch_at = float(now) + float(delay)
        return True

    def _on_inventory_live_followup_timer(self) -> None:
        self._inventory_live_followup_after_id = None
        self._inventory_live_next_batch_at = None
        if getattr(self, "_closing", False) or not getattr(
            self, "_inventory_hover_enabled", False
        ):
            return
        if not self._inventory_live_pending_count():
            self._refresh_inventory_summary()
            return
        if getattr(self, "_inventory_live_busy", False):
            return
        if getattr(self, "_busy", False):
            # Stash scan / live verification busy: defer without losing the queue.
            self._schedule_inventory_live_followup()
            self._refresh_inventory_summary()
            return
        self._pump_inventory_live_refinement(force_followup=True)
        if getattr(self, "_inventory_live_busy", False):
            try:
                self.var_status.set(
                    "Affinage live inventaire : lot suivant lancé "
                    f"({self._inventory_live_pending_count()} en file)."
                )
            except Exception:
                pass
        self._refresh_inventory_summary()

    def _refresh_inventory_summary(self) -> str:
        items = getattr(self, "inventory_items", None)
        if not isinstance(items, dict):
            items = {}
        try:
            currency, div, exa = self._display_context()
        except Exception:
            currency, div, exa = "auto", 120.0, 1.0
        total_cells = int(getattr(self, "_inventory_progress_total", 0) or 0)
        visited_count = int(getattr(self, "_inventory_progress_visited", 0) or 0)
        pending_count = self._inventory_live_pending_count()
        next_seconds: int | None = None
        if (
            pending_count > 0
            and getattr(self, "_inventory_live_followup_after_id", None) is not None
        ):
            next_at = getattr(self, "_inventory_live_next_batch_at", None)
            if next_at is not None:
                try:
                    now = self._inventory_now()
                except Exception:
                    now = time.monotonic()
                next_seconds = max(0, int(round(float(next_at) - float(now))))
        text = format_inventory_summary(
            items,
            currency,
            div,
            exa,
            visited_count=visited_count if total_cells > 0 else None,
            total_cells=total_cells if total_cells > 0 else None,
            pending_live=pending_count,
            next_batch_seconds=next_seconds,
        )
        label = getattr(self, "lbl_inventory_summary", None)
        if label is not None:
            try:
                label.configure(text=text)
            except Exception:
                pass
        return text

    def _reset_inventory_live_key(self, key: str) -> None:
        """Forget all live-refinement state for a cell key being replaced."""
        pending = getattr(self, "_inventory_live_pending", None)
        if isinstance(pending, list):
            pending[:] = [str(k) for k in pending if str(k) != key]
        for attr in (
            "_inventory_live_queued",
            "_inventory_live_started",
            "_inventory_live_inflight",
        ):
            bucket = getattr(self, attr, None)
            if isinstance(bucket, set):
                bucket.discard(key)

    def _queue_inventory_live_refinement(self, key: str, item: Any) -> None:
        pending = getattr(self, "_inventory_live_pending", None)
        if not isinstance(pending, list):
            pending = []
            self._inventory_live_pending = pending
        queued = getattr(self, "_inventory_live_queued", None)
        if not isinstance(queued, set):
            queued = set()
            self._inventory_live_queued = queued
        started = getattr(self, "_inventory_live_started", None)
        if not isinstance(started, set):
            started = set()
            self._inventory_live_started = started
        if key in queued or key in started:
            return
        pending.append(key)
        queued.add(key)

    def _on_inventory_item_captured(
        self, key: str, item: Any, x: int, y: int
    ) -> None:
        key = str(key)
        try:
            px, py = int(x), int(y)
        except (TypeError, ValueError):
            px, py = 0, 0
        items = getattr(self, "inventory_items", None)
        if not isinstance(items, dict):
            items = {}
            self.inventory_items = items
        existed = key in items
        previous = items.get(key)
        replaced = existed and (
            not isinstance(previous, dict) or previous.get("item") is not item
        )
        if replaced:
            # A new item occupies the same cell: discard all live state for the
            # previous item (including in-flight results keyed by cell).
            self._reset_inventory_live_key(key)
        try:
            est, needs_live = self._evaluate_inventory_local(item)
        except Exception:
            est, needs_live = None, False
        if est is None:
            est = self._inventory_fallback_estimate(item)
        items[key] = {
            "item": item,
            "x": px,
            "y": py,
            "est": est,
            "needs_live": bool(needs_live),
        }
        try:
            self._inventory_last_capture_at = self._inventory_now()
        except Exception:
            self._inventory_last_capture_at = time.monotonic()
        self._inventory_timeout_warned = False
        overlay = self._inventory_overlay_window()
        if overlay is not None:
            try:
                upsert = getattr(overlay, "upsert_marker", None)
                if callable(upsert):
                    upsert(key, px, py, est)
                else:
                    update = getattr(overlay, "update_markers", None)
                    if callable(update):
                        update(
                            {
                                k: (v["x"], v["y"], v["est"])
                                for k, v in items.items()
                            }
                        )
            except Exception:
                pass
            self._inventory_overlay_show()
        if (not existed or replaced) and needs_live:
            self._queue_inventory_live_refinement(key, item)
        if not self._inventory_live_pending_count():
            self._cancel_inventory_live_followup_timer()
        self._refresh_inventory_summary()
        try:
            self._refresh_inventory_list()
        except Exception:
            pass

    def _pump_inventory_live_refinement(self, *, force_followup: bool = False) -> None:
        if getattr(self, "_closing", False):
            return
        if getattr(self, "_inventory_live_busy", False):
            return
        if getattr(self, "_busy", False):
            # Defer while a stash scan/verification is running.
            return
        pending = self._inventory_live_valid_pending()
        if not pending:
            if force_followup:
                self._refresh_inventory_summary()
            return
        items_map = getattr(self, "inventory_items", None)
        if not isinstance(items_map, dict):
            items_map = {}
        div, exa = self._inventory_display_rates()
        initial_done = bool(getattr(self, "_inventory_live_initial_done", False))
        if not initial_done:
            limit = self._inventory_live_initial_batch_size()
            keys = prioritize_inventory_live_keys(
                items_map,
                pending,
                limit,
                divine_to_chaos=div,
                exalted_to_chaos=exa,
            )
            if not keys:
                return
            self._cancel_inventory_live_followup_timer()
            if self._start_inventory_live_batch(keys, mode="initial"):
                self._inventory_live_initial_done = True
            return
        if force_followup:
            self._cancel_inventory_live_followup_timer()
            limit = self._inventory_live_followup_batch_size()
            keys = prioritize_inventory_live_keys(
                items_map,
                pending,
                limit,
                divine_to_chaos=div,
                exalted_to_chaos=exa,
            )
            if not keys:
                self._refresh_inventory_summary()
                return
            self._start_inventory_live_batch(keys, mode="followup")
            return
        # Automatic calls after the initial batch only schedule the follow-up timer.
        if self._schedule_inventory_live_followup():
            self._refresh_inventory_summary()

    def _start_inventory_live_batch(self, keys: list[str], *, mode: str = "initial") -> bool:
        items_map = getattr(self, "inventory_items", None)
        if not isinstance(items_map, dict):
            return False
        batch_keys: list[str] = []
        items: list[Any] = []
        for raw_key in keys:
            key = str(raw_key)
            entry = items_map.get(key)
            if not isinstance(entry, dict):
                continue
            item = entry.get("item")
            if item is None:
                continue
            batch_keys.append(key)
            items.append(item)
        if not items:
            return False
        pricer = getattr(self, "pricer", None)
        price_batch = getattr(pricer, "price_batch", None)
        if not callable(price_batch):
            return False
        max_auto = clamp_int_setting(
            (getattr(self, "config", {}) or {}).get("max_auto_searches_per_scan", 12),
            12,
            minimum=0,
            maximum=100,
        )
        max_searches = min(len(items), max_auto)
        generation = int(getattr(self, "_inventory_live_generation", 0) or 0)
        inflight = getattr(self, "_inventory_live_inflight", None)
        if not isinstance(inflight, set):
            inflight = set()
            self._inventory_live_inflight = inflight
        inflight.update(batch_keys)
        key_by_item_id = {id(item): key for key, item in zip(batch_keys, items)}
        self._inventory_live_busy = True
        self._inventory_live_busy_gen = generation
        ui_queue = getattr(self, "ui_queue", None)

        def worker() -> None:
            estimates: list[Any] = []
            error = False
            try:
                estimates = list(
                    price_batch(
                        items,
                        max_searches=max_searches,
                        stop_on_api_error=False,
                    )
                    or []
                )
            except Exception:
                error = True
                estimates = []
            if ui_queue is None:
                return
            try:
                ui_queue.put(
                    (
                        "inventory_estimates",
                        {
                            "generation": generation,
                            "estimates": estimates,
                            "key_by_item_id": key_by_item_id,
                            "batch_keys": list(batch_keys),
                            "batch_kind": mode,
                            "error": error,
                        },
                    )
                )
            except Exception:
                pass

        try:
            threading.Thread(
                target=worker, daemon=True, name="InventoryHoverRefine"
            ).start()
        except Exception:
            self._inventory_live_busy = False
            self._inventory_live_busy_gen = None
            inflight.difference_update(batch_keys)
            return False
        return True

    def _refine_inventory_uncertain(self) -> None:
        if getattr(self, "_closing", False):
            return
        status = getattr(self, "var_status", None)
        if getattr(self, "_busy", False) or getattr(self, "_inventory_live_busy", False):
            if status is not None:
                try:
                    status.set("Affinage live déjà occupé — réessayez dans un instant.")
                except Exception:
                    pass
            return
        pending = self._inventory_live_valid_pending()
        if not pending:
            self._refresh_inventory_summary()
            if status is not None:
                try:
                    status.set("Aucun item à vérifier")
                except Exception:
                    pass
            return
        self._pump_inventory_live_refinement(force_followup=True)
        if getattr(self, "_inventory_live_busy", False):
            if status is not None:
                try:
                    status.set(
                        "Affinage live inventaire lancé : "
                        f"{len(pending)} item(s) en file."
                    )
                except Exception:
                    pass
        self._refresh_inventory_summary()

    def _handle_inventory_estimates(self, payload: Any) -> None:
        data = payload if isinstance(payload, dict) else {}
        try:
            generation = int(data.get("generation") or 0)
        except (TypeError, ValueError):
            generation = 0
        if getattr(self, "_inventory_live_busy", False):
            busy_gen = getattr(self, "_inventory_live_busy_gen", None)
            if busy_gen is None or int(busy_gen) == generation:
                self._inventory_live_busy = False
                self._inventory_live_busy_gen = None
        raw_batch_keys = data.get("batch_keys")
        batch_keys: list[str] = []
        if isinstance(raw_batch_keys, (list, tuple, set)):
            batch_keys = [str(key) for key in raw_batch_keys]
        elif isinstance(data.get("key_by_item_id"), dict):
            batch_keys = [str(key) for key in data["key_by_item_id"].values()]
        inflight = getattr(self, "_inventory_live_inflight", None)
        if isinstance(inflight, set) and batch_keys:
            inflight.difference_update(batch_keys)
        current_gen = int(getattr(self, "_inventory_live_generation", 0) or 0)
        if generation != current_gen:
            # Results from before "Effacer inventaire"/toggle off: ignore stale markers.
            self._pump_inventory_live_refinement()
            return
        items_map = getattr(self, "inventory_items", None)
        if not isinstance(items_map, dict):
            items_map = {}
            self.inventory_items = items_map
        key_by_item_id = data.get("key_by_item_id")
        if not isinstance(key_by_item_id, dict):
            key_by_item_id = {}
        if not batch_keys:
            batch_keys = [str(key) for key in key_by_item_id.values()]
        batch_error = bool(data.get("error", False))
        raw_estimates = data.get("estimates")
        if batch_error or not isinstance(raw_estimates, (list, tuple)):
            estimates: list[Any] = []
        else:
            estimates = list(raw_estimates)
        updated: dict[str, Any] = {}
        processed: set[str] = set()
        stale_keys: set[str] = set()
        for est in estimates:
            item = getattr(est, "item", None)
            key = key_by_item_id.get(id(item)) if item is not None else None
            if key is None:
                continue
            key = str(key)
            entry = items_map.get(key)
            if not isinstance(entry, dict):
                continue
            if entry.get("item") is not item:
                # The cell now holds a different item (captured while this
                # batch was in flight): ignore the stale estimate entirely and
                # leave the new item's queue state untouched.
                stale_keys.add(key)
                continue
            entry["est"] = est
            entry["needs_live"] = False
            processed.add(key)
            updated[key] = est
        pending = getattr(self, "_inventory_live_pending", None)
        if not isinstance(pending, list):
            pending = []
            self._inventory_live_pending = pending
        queued = getattr(self, "_inventory_live_queued", None)
        if not isinstance(queued, set):
            queued = set()
            self._inventory_live_queued = queued
        started = getattr(self, "_inventory_live_started", None)
        if not isinstance(started, set):
            started = set()
            self._inventory_live_started = started
        # Any valid estimate returned for the current item settles it for good,
        # including local/cached estimates without live evidence (they will not
        # be retried forever). Missing/error results stay queued for retry.
        for key in processed:
            started.add(key)
            queued.discard(key)
            while key in pending:
                pending.remove(key)
        for key in batch_keys:
            if key in processed or key in stale_keys:
                continue
            if key in items_map:
                queued.add(key)
        overlay = self._inventory_overlay_window()
        if updated and overlay is not None:
            try:
                set_estimates = getattr(overlay, "set_estimates", None)
                if callable(set_estimates):
                    set_estimates(updated)
                else:
                    upsert = getattr(overlay, "upsert_marker", None)
                    if callable(upsert):
                        for key, est in updated.items():
                            entry = items_map.get(key) or {}
                            upsert(key, entry.get("x", 0), entry.get("y", 0), est)
            except Exception:
                pass
        if updated:
            try:
                self._refresh_inventory_list()
            except Exception:
                pass
            selected_key = getattr(self, "_inventory_list_selected_key", None)
            if selected_key in updated and self._inventory_list_window_open():
                self._show_inventory_item_detail(selected_key)
        if updated or batch_keys:
            self._refresh_inventory_summary()
        # Remaining items: schedule the next rate-limited follow-up batch.
        if (
            not getattr(self, "_closing", False)
            and getattr(self, "_inventory_hover_enabled", False)
            and self._inventory_live_pending_count()
        ):
            if self._schedule_inventory_live_followup():
                self._refresh_inventory_summary()
        else:
            self._cancel_inventory_live_followup_timer()
            self._refresh_inventory_summary()

    def _tick_inventory_hover(self) -> None:
        self._inventory_hover_after_id = None
        if getattr(self, "_closing", False) or not getattr(
            self, "_inventory_hover_enabled", False
        ):
            return
        scanner = getattr(self, "_inventory_scanner", None)
        results: list[Any] = []
        if scanner is not None:
            try:
                results = list(scanner.tick() or [])
            except Exception as exc:
                if not getattr(self, "_inventory_tick_error_reported", False):
                    self._inventory_tick_error_reported = True
                    try:
                        self._report_ui_error("survol inventaire", exc)
                    except Exception:
                        pass
                results = []
        try:
            self._inventory_update_progress(scanner)
        except Exception:
            pass
        for event in results:
            try:
                key, item, x, y = event
            except (TypeError, ValueError):
                continue
            try:
                self._on_inventory_item_captured(key, item, x, y)
            except Exception as exc:
                if not getattr(self, "_inventory_tick_error_reported", False):
                    self._inventory_tick_error_reported = True
                    try:
                        self._report_ui_error("capture survol inventaire", exc)
                    except Exception:
                        pass
        try:
            self._maybe_warn_inventory_timeout(scanner)
        except Exception:
            pass
        try:
            self._pump_inventory_live_refinement()
        except Exception as exc:
            if not getattr(self, "_inventory_tick_error_reported", False):
                self._inventory_tick_error_reported = True
                try:
                    self._report_ui_error("prix live inventaire", exc)
                except Exception:
                    pass
        try:
            self._refresh_inventory_summary()
        except Exception:
            pass
        if not getattr(self, "_closing", False) and getattr(
            self, "_inventory_hover_enabled", False
        ):
            self._schedule_inventory_tick()

    def _maybe_warn_inventory_timeout(self, scanner: Any = None) -> bool:
        """Warn once when repeated copy timeouts happen with no recent capture."""
        if getattr(self, "_closing", False) or not getattr(
            self, "_inventory_hover_enabled", False
        ):
            return False
        if getattr(self, "_inventory_timeout_warned", False):
            return False
        if scanner is None:
            scanner = getattr(self, "_inventory_scanner", None)
        try:
            streak = int(getattr(scanner, "timeout_streak", 0) or 0)
        except (TypeError, ValueError):
            streak = 0
        if streak < INVENTORY_TIMEOUT_WARNING_STREAK:
            return False
        try:
            now = self._inventory_now()
        except Exception:
            now = time.monotonic()
        last = getattr(self, "_inventory_last_capture_at", None)
        if last is not None and (now - float(last)) < INVENTORY_IDLE_HIDE_SEC:
            return False
        self._inventory_timeout_warned = True
        status = getattr(self, "var_status", None)
        if status is not None:
            try:
                status.set(INVENTORY_TIMEOUT_WARNING_TEXT)
            except Exception:
                pass
        return True

    def _inventory_copy_suppresses_clipboard(self) -> bool:
        """True when a scanner Ctrl+Alt+C write is in flight/recent.

        The injected shortcut is already rejected by our global hook, but the
        clipboard poller also skips consuming a physical Ctrl+C gate for the
        scanner's own fresh clipboard writes (they still update
        ``_last_clipboard_text``/``_last_clipboard_seq`` silently).
        """
        if not getattr(self, "_inventory_hover_enabled", False):
            return False
        scanner = getattr(self, "_inventory_scanner", None)
        if scanner is None:
            return False
        check = getattr(scanner, "copy_in_flight_or_recent", None)
        if not callable(check):
            return False
        try:
            return bool(check())
        except Exception:
            return False

    # ------------------------------------------------------------------
    # Inventory list window (non-modal, sorted by cell row/column)
    # ------------------------------------------------------------------

    def _inventory_list_window_open(self) -> bool:
        win = getattr(self, "_inventory_list_window", None)
        if win is None:
            return False
        try:
            return bool(win.winfo_exists())
        except Exception:
            return False

    def _open_inventory_list(self) -> None:
        win = getattr(self, "_inventory_list_window", None)
        if win is not None:
            try:
                if win.winfo_exists():
                    try:
                        win.deiconify()
                        win.lift()
                        win.focus_set()
                    except Exception:
                        pass
                    self._refresh_inventory_list()
                    return
            except Exception:
                pass
            self._inventory_list_window = None
            self._inventory_list_tree = None
        root = getattr(self, "root", None)
        if root is None:
            return
        try:
            win = tk.Toplevel(root)
            win.title("Inventaire survolé — Waystones")
            _sw, _sh = _query_screen_size(root)
            inv_w, inv_h = compute_fitted_window_size(
                _sw, _sh, 1040, 460, min_w=640, min_h=300, margin_w=60, margin_h=100
            )
            win.geometry(f"{inv_w}x{inv_h}")
            win.minsize(min(640, inv_w), min(300, inv_h))
            win.configure(bg="#0F172A")
            win.protocol("WM_DELETE_WINDOW", self._close_inventory_list)
            header = FlowFrame(win, bg="#1E293B", padx=10, pady=6, hgap=8, vgap=4)
            header.pack(fill=tk.X)
            summary_var = tk.StringVar(value="Liste inventaire : 0 Waystone")
            header.add(
                tk.Label(
                    header,
                    textvariable=summary_var,
                    bg="#1E293B",
                    fg="#FBBF24",
                    font=("Segoe UI", 9, "bold"),
                    anchor="w",
                )
            )
            header.add(
                tk.Label(
                    header,
                    text="Filtre :",
                    bg="#1E293B",
                    fg="#CBD5E1",
                    font=("Segoe UI", 8),
                )
            )
            filter_var = tk.StringVar(value="Tous")
            filter_cb = header.add(
                ttk.Combobox(
                    header,
                    textvariable=filter_var,
                    values=["Tous", "À vérifier", "Fiable"],
                    width=10,
                    state="readonly",
                )
            )
            filter_cb.bind("<<ComboboxSelected>>", self._on_inventory_list_filter_change)
            header.add(
                tk.Label(
                    header,
                    text="Clique une ligne pour voir le détail et les comparables.",
                    bg="#1E293B",
                    fg="#94A3B8",
                    font=("Segoe UI", 8),
                    justify=tk.LEFT,
                    anchor="w",
                    wraplength=max(200, inv_w - 40),
                )
            )
            holder = tk.Frame(win, bg="#111827", padx=8, pady=8)
            holder.pack(fill=tk.BOTH, expand=True)
            holder.rowconfigure(0, weight=1)
            holder.columnconfigure(0, weight=1)
            columns = (
                "case",
                "waystone",
                "tier",
                "price",
                "confidence",
                "range",
                "sellers",
                "stats",
            )
            tree = ttk.Treeview(
                holder, columns=columns, show="headings", selectmode="browse"
            )
            for cid, heading, width, anchor, minwidth in (
                ("case", "Case", 58, tk.CENTER, 46),
                ("waystone", "Waystone", 104, tk.CENTER, 76),
                ("tier", "Palier", 88, tk.CENTER, 64),
                ("price", "Prix", 72, tk.CENTER, 52),
                ("confidence", "Confiance", 88, tk.CENTER, 68),
                ("range", "Fourchette", 104, tk.CENTER, 76),
                ("sellers", "Vendeurs", 62, tk.CENTER, 48),
                ("stats", "Stats", 260, tk.W, 150),
            ):
                tree.heading(cid, text=heading)
                tree.column(
                    cid, width=width, minwidth=minwidth, anchor=anchor, stretch=True
                )
            tree.tag_configure("low", foreground="#FBBF24")
            tree.tag_configure("GOLD", foreground="#FBBF24")
            tree.tag_configure("GREEN", foreground="#4ADE80")
            tree.tag_configure("BLUE", foreground="#60A5FA")
            tree.tag_configure("GRAY", foreground="#9CA3AF")
            ysb = ttk.Scrollbar(holder, orient=tk.VERTICAL, command=tree.yview)
            xsb = ttk.Scrollbar(holder, orient=tk.HORIZONTAL, command=tree.xview)
            tree.configure(yscrollcommand=ysb.set, xscrollcommand=xsb.set)
            tree.grid(row=0, column=0, sticky="nsew")
            ysb.grid(row=0, column=1, sticky="ns")
            xsb.grid(row=1, column=0, sticky="ew")
            tree.bind("<<TreeviewSelect>>", self._on_inventory_list_select)
            center_toplevel_over_root(win, root, inv_w, inv_h)
            self._inventory_list_window = win
            self._inventory_list_tree = tree
            self._inventory_list_summary_var = summary_var
            self._inventory_list_filter_var = filter_var
            self._inventory_list_selected_key = None
            self._inventory_list_filter_mode = normalize_inventory_filter_mode(
                getattr(self, "_inventory_list_filter_mode", "all")
            )
        except Exception as exc:
            self._inventory_list_window = None
            self._inventory_list_tree = None
            self._inventory_list_summary_var = None
            self._inventory_list_filter_var = None
            try:
                self._report_ui_error("liste inventaire", exc)
            except Exception:
                pass
            return
        self._refresh_inventory_list()

    def _on_inventory_list_filter_change(self, _event: Any = None) -> None:
        var = getattr(self, "_inventory_list_filter_var", None)
        label = ""
        if var is not None:
            try:
                label = str(var.get())
            except Exception:
                label = ""
        self._inventory_list_filter_mode = normalize_inventory_filter_mode(label)
        self._inventory_list_selected_key = None
        self._refresh_inventory_list()

    def _close_inventory_list(self) -> None:
        win = getattr(self, "_inventory_list_window", None)
        self._inventory_list_window = None
        self._inventory_list_tree = None
        self._inventory_list_summary_var = None
        self._inventory_list_filter_var = None
        self._inventory_list_selected_key = None
        self._inventory_list_filter_mode = "all"
        if win is not None:
            try:
                win.destroy()
            except Exception:
                pass

    def _refresh_inventory_list(self) -> None:
        if not self._inventory_list_window_open():
            return
        tree = getattr(self, "_inventory_list_tree", None)
        if tree is None:
            return
        items = getattr(self, "inventory_items", None)
        if not isinstance(items, dict):
            items = {}
        try:
            currency, div, exa = self._display_context()
        except Exception:
            currency, div, exa = "auto", 120.0, 1.0
        filter_mode = normalize_inventory_filter_mode(
            getattr(self, "_inventory_list_filter_mode", "all")
        )
        rows = inventory_rows(
            items, currency, div, exa, filter_mode=filter_mode
        )
        selected_key = getattr(self, "_inventory_list_selected_key", None)
        if not selected_key:
            try:
                sel = tree.selection()
                if sel:
                    selected_key = str(sel[0])
            except Exception:
                selected_key = None
        self._inventory_list_updating = True
        try:
            for iid in tree.get_children():
                tree.delete(iid)
            existing_keys: set[str] = set()
            for row in rows:
                key = row["key"]
                existing_keys.add(key)
                tags: list[str] = []
                tier = getattr(row["est"], "price_tier", None)
                if tier is not None and getattr(tier, "value", None):
                    tags.append(str(tier.value))
                if row["needs_review"]:
                    tags.append("low")
                    if row.get("confidence") == CONFIDENCE_CHECK:
                        tags.append("check")
                tree.insert(
                    "", tk.END, iid=key, values=row["values"], tags=tuple(tags)
                )
            if selected_key in existing_keys:
                self._inventory_list_selected_key = selected_key
                try:
                    tree.selection_set(selected_key)
                except Exception:
                    pass
            else:
                self._inventory_list_selected_key = None
        except Exception:
            pass
        finally:
            self._inventory_list_updating = False
        summary_var = getattr(self, "_inventory_list_summary_var", None)
        if summary_var is not None:
            try:
                summary_var.set(
                    format_inventory_list_summary(
                        items, currency, div, exa, filter_mode=filter_mode
                    )
                )
            except Exception:
                pass

    def _show_inventory_item_detail(self, key: str) -> bool:
        items = getattr(self, "inventory_items", None)
        if not isinstance(items, dict):
            return False
        entry = items.get(str(key))
        if not isinstance(entry, dict):
            return False
        est = entry.get("est")
        if est is None:
            return False
        try:
            ctx = self._display_context()
        except Exception:
            ctx = ("auto", 120.0, 1.0)
        tree = getattr(self, "tree", None)
        if tree is not None:
            was_updating = getattr(self, "_updating_tree", False)
            self._updating_tree = True
            try:
                existing = tree.selection()
                if existing:
                    tree.selection_remove(*existing)
            except Exception:
                pass
            finally:
                self._updating_tree = was_updating
        try:
            self._show_detail(est, ctx=ctx)
        except Exception as exc:
            try:
                self._report_ui_error("détail inventaire", exc)
            except Exception:
                pass
            return False
        try:
            updater = getattr(self, "_update_selection_summary", None)
            if callable(updater):
                updater([], ctx=ctx)
        except Exception:
            pass
        status = getattr(self, "var_status", None)
        if status is not None:
            try:
                coords = _cell_sort_coords(str(key))
                pos_txt = f"case ({coords[0]},{coords[1]})" if coords else "inventaire"
                price_txt = display_price_or_fallback(est, ctx[0], ctx[1], ctx[2])
                status.set(
                    f"Inventaire — {pos_txt} : T{est.item.tier} ({price_txt})"
                )
            except Exception:
                pass
        return True

    def _on_inventory_list_select(self, _event: Any = None) -> None:
        if getattr(self, "_inventory_list_updating", False):
            return
        tree = getattr(self, "_inventory_list_tree", None)
        if tree is None:
            return
        try:
            selection = tree.selection()
        except Exception:
            return
        if not selection:
            self._inventory_list_selected_key = None
            return
        key = str(selection[0])
        self._inventory_list_selected_key = key
        self._show_inventory_item_detail(key)

    # ------------------------------------------------------------------
    # Global hotkey action polling (Ctrl+Alt+I toggle, Ctrl+Alt+X clear)
    # ------------------------------------------------------------------

    def _start_hotkey_actions_loop(self) -> None:
        if getattr(self, "_hotkey_actions_after_id", None) is not None:
            return
        if getattr(self, "_closing", False):
            return
        root = getattr(self, "root", None)
        if root is None:
            return
        try:
            self._hotkey_actions_after_id = root.after(
                HOTKEY_ACTION_POLL_MS, self._poll_hotkey_actions
            )
        except Exception:
            self._hotkey_actions_after_id = None

    def _poll_hotkey_actions(self) -> None:
        self._hotkey_actions_after_id = None
        if getattr(self, "_closing", False):
            return
        watcher = getattr(self, "_hotkey_watcher", None)
        if watcher is not None:
            drain = getattr(watcher, "drain_actions", None)
            if callable(drain):
                try:
                    actions = list(drain() or [])
                except Exception as exc:
                    actions = []
                    try:
                        self._report_ui_error("raccourcis globaux", exc)
                    except Exception:
                        pass
                for action in actions:
                    if getattr(self, "_closing", False):
                        return
                    try:
                        self._handle_hotkey_action(str(action))
                    except Exception as exc:
                        try:
                            self._report_ui_error("raccourci global", exc)
                        except Exception:
                            pass
        if not getattr(self, "_closing", False):
            self._start_hotkey_actions_loop()

    def _handle_hotkey_action(self, action: str) -> None:
        if getattr(self, "_closing", False):
            return
        if action == "paste":
            self._advance_note_chain()
            return
        if action == "inventory_toggle":
            self._toggle_inventory_hover()
        elif action == "inventory_clear":
            self._clear_inventory_scan()

    def _open_calibration(self) -> None:
        self._save_ui_config()
        was_visible = self.overlay.visible
        if was_visible:
            self.overlay.hide()

        def on_saved(new_stash: dict[str, Any]) -> None:
            try:
                new_stash["screen_width"] = int(self.root.winfo_screenwidth())
                new_stash["screen_height"] = int(self.root.winfo_screenheight())
            except Exception:
                pass
            self.config["stash"] = new_stash
            ok = self._save_config_safe()
            try:
                self.overlay.update_config(new_stash)
            except Exception as exc:
                self._report_ui_error("overlay config", exc)
            if was_visible:
                self.overlay.show()
            if ok:
                self.var_status.set(
                    f"Stash calibré ({new_stash['grid_type']} : "
                    f"x={new_stash['x']}, y={new_stash['y']}, {new_stash['width']}x{new_stash['height']})."
                )

        self._cal_window = CalibrationWindow(self.root, self.config.get("stash", {}), on_save=on_saved)

    def _game_is_foreground(self) -> bool:
        """Best-effort foreground check; any failure keeps the warmer active."""
        try:
            from waystone_oracle import inventory_scan

            check = getattr(inventory_scan, "is_game_foreground", None)
            if not callable(check):
                return False
            return bool(check())
        except Exception:
            return False

    def _tick_anchor_warmer(self) -> None:
        if self._closing:
            return
        try:
            interval_ms = (
                parse_warmer_interval_seconds(
                    self.config.get("warmer_interval_seconds", 120),
                    120,
                )
                * 1000
            )
        except Exception:
            interval_ms = 120000
        try:
            should_warm = (
                self.var_warmer.get() and not self._busy and not self._warmer_busy
            )
            if should_warm and self._game_is_foreground():
                # Never spend background network/TLS while the game is focused:
                # skip this tick silently and retry on the next scheduled one.
                should_warm = False
            if should_warm:
                self._warmer_busy = True

                def worker() -> None:
                    try:
                        warm_pass = getattr(self.pricer, "warm_cache_pass", None)
                        if callable(warm_pass):
                            raw_count, msg = warm_pass()
                            try:
                                job_count = int(raw_count)
                            except (TypeError, ValueError):
                                job_count = 0
                            text = str(msg or "")
                            if job_count > 0:
                                self._warmer_status_notified = ""
                                self.ui_queue.put(("warmer_done", text))
                            elif any(
                                token in text.lower()
                                for token in ("attente", "pause", "erreur", "error")
                            ):
                                if getattr(self, "_warmer_status_notified", "") != text:
                                    self._warmer_status_notified = text
                                    self.ui_queue.put(("status", text))
                        elif not getattr(self, "_warmer_batch_done", False):
                            count, msg = self.pricer.warm_stale_anchors()
                            self._warmer_batch_done = True
                            if count > 0:
                                self.ui_queue.put(("warmer_done", msg))
                            elif any(
                                token in str(msg).lower() for token in ("pause", "attente")
                            ):
                                self.ui_queue.put(("status", msg))
                        else:
                            did, msg = self.pricer.warm_one_stale_anchor()
                            if did:
                                self.ui_queue.put(("warmer_done", msg))
                    except Exception as exc:
                        self.ui_queue.put(("status", f"Veille cache ISP en pause : {exc}"))
                    finally:
                        self._warmer_busy = False

                threading.Thread(target=worker, daemon=True, name="AnchorWarmerWorker").start()
        except Exception as exc:
            self._report_ui_error("veille ancres", exc)
        finally:
            if not self._closing:
                try:
                    self._warmer_after_id = self.root.after(interval_ms, self._tick_anchor_warmer)
                except tk.TclError:
                    pass

    def _start_tab_scan(self, tab_name: str | None = None) -> None:
        if self._busy:
            if self._busy_action == "scan_all":
                self.var_status.set(
                    "Analyse de tous les onglets en cours — cliquez sur « Annuler » pour l'arrêter."
                )
            return
        requested_tab = (tab_name or "").strip()
        self._save_ui_config(silent=True)
        account = self.config.get("account_name", "").strip()
        tab = (
            requested_tab
            or (self._active_tab or "").strip()
            or self.config.get("temp_tab_name", "").strip()
        )
        if not account:
            messagebox.showwarning(
                "Nom de compte requis",
                "Indiquez votre nom de compte PoE 2 (ex. MonCompte#1234) dans Paramètres avant d'analyser l'onglet.",
            )
            return
        if not tab:
            messagebox.showwarning(
                "Nom d'onglet requis",
                "Sélectionnez ou configurez un onglet dans Paramètres (ex. ~price 1 mirror) avant de l'analyser.",
            )
            return

        self._busy = True
        self._busy_action = "scan"
        self._scanner_cancel = False
        self._clear_scan_completion_state(update_banner=False)
        self._set_active_tab(tab)
        self._auto_show_overlay_on_scan_done = True
        self._last_scan_tab = tab
        self._update_action_buttons()
        self._update_scan_banner()
        self.var_status.set(f"Lecture de l'onglet « {tab} » sur pathofexile.com/api/trade2...")

        def worker() -> None:
            try:
                items, detected_tabs = self.trade_client.fetch_stash_waystones(
                    account_name=account,
                    temp_tab_name=tab,
                    on_progress=lambda msg: self.ui_queue.put(("status", msg)),
                )
                if not items:
                    self.ui_queue.put(
                        ("scan_done", {"tab": tab, "estimates": [], "items": []})
                    )
                    extra = (
                        f" Onglets détectés : {', '.join(detected_tabs)}"
                        if detected_tabs
                        else " (aucun onglet public avec Waystones corrompues détecté)."
                    )
                    self.ui_queue.put(
                        ("status", f"✅ Analyse terminée : 0 Waystone dans « {tab} ».{extra}")
                    )
                    return

                estimates = self.pricer.price_batch(
                    items,
                    on_progress=lambda msg: self.ui_queue.put(("status", msg)),
                    on_update=lambda ests, t=tab: self.ui_queue.put(
                        ("scan_update", {"tab": t, "estimates": ests})
                    ),
                    stop_on_api_error=True,
                )
                unv = sum(1 for e in estimates if e.unverified)
                summary = ui_theme.scan_summary(
                    getattr(self.pricer, "last_scan_stats", None)
                )
                self.ui_queue.put(
                    (
                        "scan_done",
                        {
                            "tab": tab,
                            "estimates": estimates,
                            "items": items,
                            "summary": summary,
                        },
                    )
                )
                self.ui_queue.put(
                    (
                        "status",
                        f"✅ Analyse terminée : {len(estimates)} Waystones classées ({unv} peu fiables).",
                    )
                )
            except Trade2ApiError as exc:
                self.ui_queue.put(("error", str(exc)))
            except Exception as exc:
                self.ui_queue.put(("error", f"Erreur inattendue : {exc}"))
            finally:
                self.ui_queue.put(("idle", None))

        threading.Thread(target=worker, daemon=True, name="StashScanWorker").start()

    def _cancel_scan_all(self) -> None:
        if self._busy and self._busy_action == "scan_all":
            self._scanner_cancel = True
            self.var_status.set("Annulation demandée — arrêt après l'étape en cours...")

    def _start_scan_all(self) -> None:
        """Sequentially scan every configured tab into the per-tab cache."""
        if self._busy:
            return
        self._save_ui_config(silent=True)
        account = self.config.get("account_name", "").strip()
        tabs = self._configured_tabs()
        if not account:
            messagebox.showwarning(
                "Nom de compte requis",
                "Indiquez votre nom de compte PoE 2 dans Paramètres avant de lancer « Tout analyser ».",
            )
            return
        if not tabs:
            messagebox.showwarning(
                "Aucun onglet configuré",
                "Ajoutez ou détectez au moins un onglet dans Paramètres avant « Tout analyser ».",
            )
            return
        self._busy = True
        self._busy_action = "scan_all"
        self._scanner_cancel = False
        self._scan_all_current_tab = ""
        self._scan_all_failures = []
        self._clear_scan_completion_state(update_banner=False)
        self._update_action_buttons()
        self._update_scan_banner()
        self.var_status.set(f"Analyse de {len(tabs)} onglet(s) en séquence...")
        total = len(tabs)

        def worker() -> None:
            completed = 0
            failed = 0
            cancelled = False
            try:
                for index, tab in enumerate(tabs, start=1):
                    if self._scanner_cancel or self._closing:
                        cancelled = True
                        break
                    self.ui_queue.put(
                        ("scan_all_progress", {"tab": tab, "index": index, "total": total})
                    )
                    try:
                        items, _detected = self.trade_client.fetch_stash_waystones(
                            account_name=account,
                            temp_tab_name=tab,
                            on_progress=lambda msg, i=index: self.ui_queue.put(
                                (
                                    "scan_all_progress_status",
                                    {"index": i, "total": total, "message": msg},
                                )
                            ),
                        )
                        if self._scanner_cancel or self._closing:
                            cancelled = True
                            break
                        if not items:
                            self.ui_queue.put(
                                (
                                    "scan_all_tab_done",
                                    {
                                        "tab": tab,
                                        "estimates": [],
                                        "items": [],
                                        "index": index,
                                        "total": total,
                                    },
                                )
                            )
                            completed += 1
                            continue
                        estimates = self.pricer.price_batch(
                            items,
                            on_progress=lambda msg, i=index: self.ui_queue.put(
                                (
                                    "scan_all_progress_status",
                                    {"index": i, "total": total, "message": msg},
                                )
                            ),
                            on_update=lambda ests, t=tab: self.ui_queue.put(
                                ("scan_all_tab_update", {"tab": t, "estimates": ests})
                            ),
                            stop_on_api_error=True,
                        )
                        self.ui_queue.put(
                            (
                                "scan_all_tab_done",
                                {
                                    "tab": tab,
                                    "estimates": estimates,
                                    "items": items,
                                    "index": index,
                                    "total": total,
                                },
                            )
                        )
                        completed += 1
                    except Trade2ApiError as exc:
                        failed += 1
                        self.ui_queue.put(
                            ("scan_all_tab_error", {"tab": tab, "error": str(exc)})
                        )
                    except Exception as exc:
                        failed += 1
                        self.ui_queue.put(
                            (
                                "scan_all_tab_error",
                                {"tab": tab, "error": f"Erreur inattendue : {exc}"},
                            )
                        )
                self.ui_queue.put(
                    (
                        "scan_all_done",
                        {
                            "tabs": list(tabs),
                            "completed": completed,
                            "failed": failed,
                            "cancelled": bool(cancelled or self._scanner_cancel),
                        },
                    )
                )
            finally:
                self.ui_queue.put(("idle", None))

        threading.Thread(target=worker, daemon=True, name="AllTabsScanWorker").start()

    def _verify_selected_live(self) -> None:
        chosen = self._selected_checkable()
        if len(chosen) > 1:
            self._start_verify_queue([est.item for est in chosen])
            return
        if self._busy or self.selected_estimate is None:
            return
        target_item = self.selected_estimate.item
        if target_item.tier < 15:
            self._update_action_buttons()
            return
        self._busy = True
        self._busy_action = "verify"
        self._update_action_buttons()
        self.var_status.set(f"Vérification live ciblée : T{target_item.tier} ({target_item.stats.short_summary()})...")
        target_identity = item_identity(target_item)
        scanned_snapshot = list(getattr(self, "scanned_items", None) or [])
        # The tab selector stays usable while verifying: results belong to the
        # tab shown when verification started, not to the one shown at the end.
        verify_tab = str(
            getattr(self, "_active_tab", None)
            or getattr(self, "_last_scan_tab", None)
            or ""
        ).strip()
        estimates_snapshot: dict[tuple[Any, ...], PriceEstimate] = {}
        for snapshot_est in list(getattr(self, "estimates", None) or []):
            try:
                estimates_snapshot[item_identity(snapshot_est)] = snapshot_est
            except Exception:
                continue

        def worker() -> None:
            try:
                est = self.pricer.verify_single_item_live(target_item)
                # Refresh the scanned table without discarding prior live results
                # of the other items; only recompute genuinely non-live ones.
                if scanned_snapshot:
                    refreshed = []
                    for it in scanned_snapshot:
                        try:
                            it_id = item_identity(it)
                        except Exception:
                            it_id = None
                        if it_id == target_identity:
                            refreshed.append(est)
                            continue
                        existing = estimates_snapshot.get(it_id) if it_id is not None else None
                        if existing is not None and _estimate_has_live_evidence(existing):
                            refreshed.append(existing)
                            continue
                        e_loc = None
                        try:
                            result = self.pricer.evaluate_local(it)
                            if isinstance(result, tuple) and result:
                                e_loc = result[0]
                            else:
                                e_loc = result
                        except Exception:
                            e_loc = None
                        if e_loc is not None:
                            refreshed.append(e_loc)
                        elif existing is not None:
                            refreshed.append(existing)
                    refreshed.sort(
                        key=lambda e: (
                            e.price_tier.sort_rank,
                            -(e.market_price or e.upper_bound_c or e.lower_bound_c or 0.0),
                            e.item.y if e.item.y is not None else 999,
                            e.item.x if e.item.x is not None else 999,
                        )
                    )
                    self.ui_queue.put(
                        (
                            "scan_done",
                            {
                                "tab": verify_tab,
                                "estimates": refreshed,
                                "items": scanned_snapshot,
                            }
                            if verify_tab
                            else refreshed,
                        )
                    )
                self.ui_queue.put(("detail_update", est))
                try:
                    price_txt = self._display_price(est)
                except Exception:
                    price_txt = "—"
                tier_txt = (
                    "Peu fiable"
                    if est.price_tier == PriceTier.UNKNOWN
                    else est.price_tier.label
                )
                weak_txt = (
                    " (peu fiable)"
                    if estimate_is_low_confidence(est)
                    else ""
                )
                self.ui_queue.put(
                    (
                        "status",
                        f"Vérifié en live : {tier_txt} ({price_txt}){weak_txt}",
                    )
                )
            except Trade2ApiError as exc:
                self.ui_queue.put(("error", str(exc)))
            except Exception as exc:
                self.ui_queue.put(("error", f"Erreur vérification live : {exc}"))
            finally:
                self.ui_queue.put(("idle", None))

        threading.Thread(target=worker, daemon=True, name="ManualVerifyWorker").start()

    def _start_hotkey_watcher(self) -> None:
        if getattr(self, "_hotkey_watcher", None) is not None:
            return
        try:
            watcher = CtrlCHotkeyWatcher()
            watcher.start()
            self._hotkey_watcher = watcher
        except Exception as exc:
            self._hotkey_watcher = None
            self._report_ui_error("surveillance clavier Ctrl+C", exc)
            return
        self._start_hotkey_actions_loop()

    def _stop_hotkey_watcher(self) -> None:
        after_id = getattr(self, "_hotkey_actions_after_id", None)
        self._hotkey_actions_after_id = None
        if after_id is not None:
            root = getattr(self, "root", None)
            try:
                if root is not None:
                    root.after_cancel(after_id)
            except Exception:
                pass
        watcher = getattr(self, "_hotkey_watcher", None)
        self._hotkey_watcher = None
        if watcher is None:
            return
        try:
            watcher.stop()
        except Exception:
            pass

    def _consume_ctrl_c_chord(self) -> bool:
        """True only when a fresh global Ctrl+C chord armed the gate."""
        watcher = getattr(self, "_hotkey_watcher", None)
        if watcher is None:
            return False
        consume = getattr(watcher, "consume_ctrl_c", None)
        if consume is None:
            return False
        try:
            return bool(consume())
        except Exception as exc:
            self._report_ui_error("surveillance Ctrl+C", exc)
            return False

    def _poll_clipboard(self) -> None:
        if self._closing:
            return
        try:
            if self.var_clipboard.get():
                last_text = getattr(self, "_last_clipboard_text", "")
                last_seq = int(getattr(self, "_last_clipboard_seq", 0) or 0)
                try:
                    seq = int(get_clipboard_sequence_number() or 0)
                except Exception:
                    seq = 0
                # On Windows the clipboard sequence number changes on every
                # write: while it is unchanged and we already know the last
                # text, skip the expensive Tk clipboard_get() round-trip.
                retry_read = False
                if seq and seq == last_seq and last_text:
                    text = last_text
                else:
                    try:
                        text = self.root.clipboard_get()
                        self._clip_read_failures = 0
                    except tk.TclError:
                        text = ""
                        # Another process may hold the clipboard lock: retry a
                        # few polls before giving up on this sequence number.
                        failures = getattr(self, "_clip_read_failures", 0) + 1
                        self._clip_read_failures = failures
                        retry_read = failures < 5
                # A poll only counts as a fresh copy when the clipboard text
                # changed or the Win32 clipboard sequence number advanced.
                changed = bool(text) and (
                    text != last_text or (bool(seq) and seq != last_seq)
                )
                # Always remember clipboard content/sequence, even when it was
                # not copied with Ctrl+C (e.g. Ctrl+E or another price-check
                # tool's synthetic Ctrl+Alt+C), so it can never trigger
                # retroactively on a later poll.
                if text and text != last_text:
                    self._last_clipboard_text = text
                if seq and seq != last_seq and not retry_read:
                    self._last_clipboard_seq = seq
                # Never consume an armed Ctrl+C against unchanged clipboard
                # content: leave it armed so the next poll after the game has
                # actually written the clipboard can consume it (TTL applies).
                suppress_hover = (
                    changed and self._inventory_copy_suppresses_clipboard()
                )
                if changed and not suppress_hover and self._consume_ctrl_c_chord():
                    if is_waystone_clipboard_text(text):
                        try:
                            max_res = int(
                                self.config.get("thresholds", {}).get(
                                    "max_res_brick_max", -6
                                )
                            )
                        except (TypeError, ValueError):
                            max_res = -6
                        ws = parse_waystone_clipboard(text, max_res_brick_max=max_res)
                        if ws is not None:
                            self._price_clipboard_item(ws)
        except Exception as exc:
            self._report_ui_error("presse-papiers", exc)
        finally:
            if not self._closing:
                try:
                    self._clip_after_id = self.root.after(
                        CLIPBOARD_POLL_INTERVAL_MS, self._poll_clipboard
                    )
                except tk.TclError:
                    pass

    def _price_clipboard_item(self, item: Any) -> None:
        # Clipboard pricing runs concurrently with scans/verification; generation
        # ordering guarantees a slower older answer never overwrites a newer one.
        self._clipboard_gen += 1
        generation = self._clipboard_gen
        at = time.time()
        self.var_status.set(
            f"Ctrl+C détecté — vérif live en cours… T{item.tier} "
            f"({item.stats.short_summary()})"
        )
        toast = getattr(self, "toast", None)
        if toast is not None:
            try:
                toast.show_loading(item)
            except Exception:
                pass

        def worker() -> None:
            try:
                est = self.pricer.price_waystone(item, allow_live=True, force_live=True)
            except Exception as exc:
                # Never fall back to a locally guessed price for Ctrl+C: the
                # user explicitly asked for a real live check via ISP routes.
                self.ui_queue.put(
                    (
                        "clipboard_status",
                        {
                            "generation": generation,
                            "message": f"Ctrl+C : échec de la vérification live ({exc})",
                        },
                    )
                )
                return
            route_id = getattr(est, "live_route_id", None)
            if not route_id:
                trade_client = getattr(self, "trade_client", None)
                route_id = getattr(trade_client, "last_route_id", None)
            self.ui_queue.put(
                (
                    "clipboard_est",
                    {
                        "est": est,
                        "generation": generation,
                        "at": at,
                        "local": False,
                        "note": "",
                        "route_id": str(route_id or ""),
                        "elapsed": max(0.0, time.time() - at),
                        "live": True,
                    },
                )
            )

        threading.Thread(target=worker, daemon=True, name="ClipboardPriceWorker").start()

    # ------------------------------------------------------------------
    # Updater integration (background threads -> ui_queue -> Tk thread)
    # ------------------------------------------------------------------

    def _update_repo(self) -> str:
        cfg = getattr(self, "config", None)
        value = cfg.get("update_repo") if isinstance(cfg, dict) else None
        return str(value or updater.DEFAULT_UPDATE_REPO)

    def _set_update_status(self, text: str) -> None:
        status = getattr(self, "var_status", None)
        if status is None:
            return
        try:
            status.set(text)
        except Exception:
            pass

    def _configure_update_button(self, **options: Any) -> None:
        btn = getattr(self, "btn_update", None)
        if btn is None:
            return
        try:
            btn.configure(**options)
        except Exception:
            pass

    def _show_update_message(self, method: str, title: str, message: str) -> Any:
        try:
            fn = getattr(messagebox, method)
            return fn(title, message)
        except Exception:
            return None

    def _start_update_check(self, *, interactive: bool) -> None:
        if getattr(self, "_update_check_in_progress", False) or getattr(
            self, "_update_install_in_progress", False
        ):
            return
        self._update_check_in_progress = True
        self._configure_update_button(state=tk.DISABLED)
        if interactive:
            self._set_update_status("Vérification des mises à jour…")
        repo = self._update_repo()

        def worker() -> None:
            try:
                info = updater.check_for_update(
                    repo=repo, current_version=APP_VERSION
                )
            except Exception as exc:
                info = updater.UpdateInfo(
                    available=False,
                    current_version=APP_VERSION,
                    error=str(exc),
                )
            self.ui_queue.put(
                ("update_checked", {"info": info, "interactive": interactive})
            )

        try:
            threading.Thread(
                target=worker, daemon=True, name="UpdateCheckWorker"
            ).start()
        except Exception as exc:
            self._update_check_in_progress = False
            self._configure_update_button(state=tk.NORMAL)
            if interactive:
                self._set_update_status(f"Vérification impossible : {exc}")
                self._show_update_message(
                    "showwarning",
                    "Mise à jour",
                    f"Vérification impossible : {exc}",
                )

    def _manual_check_updates(self) -> None:
        if getattr(self, "_update_install_in_progress", False):
            return
        if getattr(self, "_update_check_in_progress", False):
            return
        available = getattr(self, "_available_update", None)
        if available is not None:
            self._prompt_install_update(available)
            return
        self._start_update_check(interactive=True)

    def _auto_check_updates(self) -> None:
        if getattr(self, "_closing", False):
            return
        cfg = getattr(self, "config", None)
        if isinstance(cfg, dict) and not bool(cfg.get("check_updates_on_startup", True)):
            return
        if getattr(self, "_update_check_in_progress", False) or getattr(
            self, "_update_install_in_progress", False
        ):
            return
        self._start_update_check(interactive=False)

    def _on_update_checked(self, payload: Any) -> None:
        if isinstance(payload, dict):
            info = payload.get("info")
            interactive = bool(payload.get("interactive", False))
        else:
            info = payload
            interactive = False
        self._update_check_in_progress = False
        self._configure_update_button(state=tk.NORMAL)
        if info is None:
            return
        error = str(getattr(info, "error", "") or "")
        if error:
            if interactive:
                self._set_update_status(f"Vérification impossible : {error}")
                self._show_update_message(
                    "showwarning",
                    "Mise à jour",
                    f"Vérification impossible : {error}",
                )
            return
        current_version = str(
            getattr(info, "current_version", "") or APP_VERSION
        )
        if bool(getattr(info, "available", False)):
            latest_version = str(getattr(info, "latest_version", "") or "")
            self._available_update = info
            self._configure_update_button(
                text=f"↻ MAJ {latest_version}",
                bg="#2563EB",
                fg="#F8FAFC",
            )
            self._set_update_status(
                f"Mise à jour {latest_version} disponible — cliquez sur ↻ MAJ."
            )
            if interactive:
                self._prompt_install_update(info)
            return
        self._available_update = None
        self._configure_update_button(text="↻ MAJ", bg="#334155", fg="#F8FAFC")
        self._set_update_status(
            f"WaystoneOracle est à jour (v{current_version})."
        )
        if interactive:
            self._show_update_message(
                "showinfo",
                "Mise à jour",
                f"Vous utilisez déjà la dernière version ({current_version}).",
            )

    def _prompt_install_update(self, info: Any) -> None:
        if getattr(self, "_update_install_in_progress", False):
            return
        latest_version = str(getattr(info, "latest_version", "") or "")
        current_version = str(
            getattr(info, "current_version", "") or APP_VERSION
        )
        confirmed = self._show_update_message(
            "askyesno",
            "Mise à jour disponible",
            (
                f"WaystoneOracle {latest_version} est disponible "
                f"(actuelle {current_version}).\n\nInstaller maintenant ?"
            ),
        )
        if confirmed:
            self._start_update_install(info)

    def _start_update_install(self, info: Any) -> None:
        if getattr(self, "_update_install_in_progress", False):
            return
        self._update_install_in_progress = True
        self._configure_update_button(state=tk.DISABLED)
        self._set_update_status(
            "Téléchargement et installation de la mise à jour…"
        )
        app_dir = getattr(self, "app_dir", None)
        if app_dir is None:
            app_dir = Path(__file__).resolve().parents[1]

        def worker() -> None:
            try:
                result = updater.download_and_apply_update(
                    info,
                    app_dir,
                    progress=lambda msg: self.ui_queue.put(("status", msg)),
                )
            except Exception as exc:
                result = updater.UpdateResult(applied=False, message=str(exc))
            self.ui_queue.put(("update_installed", result))

        try:
            threading.Thread(
                target=worker, daemon=True, name="UpdateInstallWorker"
            ).start()
        except Exception as exc:
            result = updater.UpdateResult(applied=False, message=str(exc))
            self._on_update_installed(result)

    def _on_update_installed(self, result: Any) -> None:
        self._update_install_in_progress = False
        self._configure_update_button(state=tk.NORMAL)
        applied = bool(getattr(result, "applied", False))
        message = str(getattr(result, "message", "") or "")
        if not applied:
            self._set_update_status(message)
            self._show_update_message("showerror", "Mise à jour", message)
            return
        version = str(getattr(result, "version", "") or "")
        self._set_update_status(message)
        restart = self._show_update_message(
            "askyesno",
            "Mise à jour installée",
            (
                f"Mise à jour {version} installée.\n"
                "Sauvegarde : cache/update_backup.\n\n"
                "Redémarrer WaystoneOracle maintenant ?"
            ),
        )
        if restart:
            try:
                updater.restart_after_exit(self.app_dir)
            except Exception as exc:
                self._show_update_message(
                    "showerror",
                    "Mise à jour",
                    f"Redémarrage impossible : {exc}",
                )
                self._set_update_status(
                    "Mise à jour installée — redémarrez WaystoneOracle pour l'utiliser."
                )
                self._available_update = None
                self._configure_update_button(
                    text="↻ MAJ", bg="#334155", fg="#F8FAFC"
                )
                return
            try:
                self._on_close()
            except Exception:
                pass
            return
        self._set_update_status(
            "Mise à jour installée — redémarrez WaystoneOracle pour l'utiliser."
        )
        self._available_update = None
        self._configure_update_button(text="↻ MAJ", bg="#334155", fg="#F8FAFC")

    def _drain_ui_queue(self) -> None:
        if self._closing:
            return
        try:
            messages: list[tuple[str, Any]] = []
            while True:
                try:
                    messages.append(self.ui_queue.get_nowait())
                except queue.Empty:
                    break
            for kind, payload in coalesce_ui_messages(messages):
                try:
                    self._handle_ui_message(kind, payload)
                except Exception as exc:
                    self._report_ui_error(f"message UI « {kind} »", exc)
            try:
                self._flush_discord_pending_notices()
            except Exception:
                pass
        except Exception as exc:
            self._report_ui_error("file UI", exc)
        finally:
            if not self._closing:
                try:
                    self._queue_after_id = self.root.after(
                        UI_QUEUE_POLL_MS, self._drain_ui_queue
                    )
                except tk.TclError:
                    pass

    def _is_active_tab_name(self, tab: str) -> bool:
        if not tab:
            return True
        if not self._active_tab:
            return True
        return tab.strip().lower() == self._active_tab.strip().lower()

    def _apply_scan_payload_for_active_tab(
        self,
        *,
        tab: str,
        estimates: list[PriceEstimate],
        items: list[Any] | None,
        auto_show: bool,
    ) -> None:
        self._sync_rates_without_network()
        self._apply_scan_results(estimates, show_overlay=auto_show)
        self._refresh_table_stats()
        self.scanned_items = (
            list(items) if isinstance(items, list) else [e.item for e in estimates]
        )
        if estimates:
            saved = self._save_last_scan(estimates, tab=tab)
            self._snapshot_dirty = not saved
        else:
            self._delete_snapshot()
            self._snapshot_dirty = False
        self._last_scan_at = time.time()
        self._last_scan_restored = False
        self._last_scan_tab = tab or (self._active_tab or "")
        self._update_scan_banner()

    def _handle_ui_message(self, kind: str, payload: Any) -> None:
        if kind == "setup_detect_progress":
            if self._setup_is_open():
                var = getattr(self, "_setup_detect_status_var", None)
                if var is not None:
                    try:
                        var.set(str(payload or ""))
                    except Exception:
                        pass
            return
        if kind == "setup_tabs_detected":
            self._on_setup_tabs_detected(payload)
            return
        if kind == "status":
            self.var_status.set(str(payload))
        elif kind == "scan_update":
            self._sync_rates_without_network()
            if isinstance(payload, dict):
                tab = str(payload.get("tab") or "")
                estimates = payload.get("estimates") or []
            else:
                tab = ""
                estimates = payload if isinstance(payload, list) else []
            if tab and not self._is_active_tab_name(tab):
                return
            # Progressive updates never auto-show the overlay or save a snapshot.
            self._apply_scan_results(estimates, show_overlay=False)
        elif kind == "verify_step":
            self._on_verify_step(*payload)
        elif kind == "scan_done":
            if isinstance(payload, dict):
                tab = str(
                    payload.get("tab")
                    or self._last_scan_tab
                    or self._active_tab
                    or ""
                ).strip()
                estimates = list(payload.get("estimates") or [])
                items = payload.get("items")
            else:
                tab = str(
                    self._last_scan_tab
                    or self._active_tab
                    or self.config.get("temp_tab_name")
                    or ""
                ).strip()
                estimates = list(payload or [])
                items = None
            self._scan_summary = (
                str(payload.get("summary") or "") if isinstance(payload, dict) else ""
            )
            self._last_banner_text = None
            auto_flag = self._auto_show_overlay_on_scan_done
            self._auto_show_overlay_on_scan_done = False
            was_explicit_scan = getattr(self, "_busy_action", None) == "scan"
            if tab:
                self._tab_cache = update_tab_cache(self._tab_cache, tab, estimates)
                self._persist_tab_cache()
            if not self._is_active_tab_name(tab):
                if tab and getattr(self, "_scan_completion_at", None) is None:
                    unv = sum(1 for e in estimates if getattr(e, "unverified", False))
                    self.var_status.set(
                        f"✅ Onglet « {tab} » analysé en arrière-plan : "
                        f"{len(estimates)} Waystone(s) ({unv} peu fiables) — en cache."
                    )
                return
            self._apply_scan_payload_for_active_tab(
                tab=tab,
                estimates=estimates,
                items=items,
                auto_show=bool(auto_flag and estimates and not self._overlay_user_hidden),
            )
            if was_explicit_scan:
                self._notify_scan_finished(tab=tab, estimates=estimates, all_tabs=False)
        elif kind == "scan_all_progress":
            if isinstance(payload, dict):
                tab = str(payload.get("tab") or "")
                index = int(payload.get("index") or 0)
                total = int(payload.get("total") or 0)
                self._scan_all_current_tab = tab
                self.var_status.set(
                    f"Analyse {index}/{total} : onglet « {tab} »..."
                )
        elif kind == "scan_all_progress_status":
            if isinstance(payload, dict):
                index = int(payload.get("index") or 0)
                total = int(payload.get("total") or 0)
                message = str(payload.get("message") or "")
                tab = self._scan_all_current_tab
                self.var_status.set(
                    f"Analyse {index}/{total}"
                    + (f" — « {tab} »" if tab else "")
                    + f" : {message}"
                )
        elif kind == "scan_all_tab_update":
            if isinstance(payload, dict):
                tab = str(payload.get("tab") or "")
                estimates = payload.get("estimates") or []
                if tab and self._is_active_tab_name(tab):
                    self._sync_rates_without_network()
                    self._apply_scan_results(estimates, show_overlay=False)
        elif kind == "scan_all_tab_done":
            data = payload if isinstance(payload, dict) else {}
            tab = str(data.get("tab") or "").strip()
            estimates = list(data.get("estimates") or [])
            items = data.get("items")
            if tab:
                self._tab_cache = update_tab_cache(self._tab_cache, tab, estimates)
                self._persist_tab_cache()
            if tab and self._is_active_tab_name(tab):
                self._apply_scan_payload_for_active_tab(
                    tab=tab,
                    estimates=estimates,
                    items=items,
                    auto_show=False,
                )
                unv = sum(1 for e in estimates if getattr(e, "unverified", False))
                self.var_status.set(
                    f"✅ Onglet « {tab} » analysé : {len(estimates)} Waystone(s) "
                    f"({unv} peu fiables)."
                )
            elif tab:
                self.var_status.set(
                    f"✅ Onglet « {tab} » analysé : {len(estimates)} Waystone(s) — en cache."
                )
        elif kind == "scan_all_tab_error":
            data = payload if isinstance(payload, dict) else {}
            tab = str(data.get("tab") or "")
            error = str(data.get("error") or "erreur non spécifiée")
            if tab:
                self._scan_all_failures.append(f"{tab} : {error}")
            self.var_status.set(f"Onglet « {tab} » en erreur : {error}")
        elif kind == "scan_all_done":
            data = payload if isinstance(payload, dict) else {}
            tabs = list(data.get("tabs") or [])
            total = len(tabs) if tabs else len(self._configured_tabs())
            completed = int(data.get("completed") or 0)
            failed = int(data.get("failed") or 0)
            cancelled = bool(data.get("cancelled"))
            self._scan_all_current_tab = ""
            if self._active_tab and (
                (self._last_scan_tab or "").strip().lower()
                != self._active_tab.strip().lower()
            ):
                self._show_tab_view(self._active_tab)
            if (
                self.estimates
                and not self._overlay_user_hidden
                and not self.overlay.visible
            ):
                try:
                    self.overlay.show()
                    self.btn_overlay.configure(text="Masquer l'overlay")
                except Exception:
                    pass
            active_tab = (self._active_tab or self._last_scan_tab or "").strip()
            self._notify_scan_finished(
                tab=active_tab,
                all_tabs=True,
                completed=completed,
                total=total,
                failed=failed,
                cancelled=cancelled,
            )
            if self._scan_all_failures:
                try:
                    status_var = getattr(self, "var_status", None)
                    if status_var is not None:
                        current = status_var.get() if hasattr(status_var, "get") else ""
                        status_var.set(f"{current} ({self._scan_all_failures[-1]})")
                except Exception:
                    pass
        elif kind == "rates_updated":
            self._set_rates_labels(payload)
            self._broadcast_display_preferences()
            self._refresh_rendered_prices()
        elif kind == "update_checked":
            if isinstance(payload, dict):
                self._on_update_checked(payload)
            else:
                self._on_update_checked({"info": payload, "interactive": False})
        elif kind == "update_installed":
            self._on_update_installed(payload)
        elif kind == "detail_update":
            self._handle_detail_update(payload)
            self._refresh_table_stats()
        elif kind == "warmer_done":
            self.var_status.set(str(payload))
            self._refresh_table_stats()
        elif kind == "clipboard_est":
            if isinstance(payload, dict):
                est = payload.get("est")
                try:
                    generation = int(payload.get("generation") or 0)
                except (TypeError, ValueError):
                    generation = 0
                try:
                    at = float(payload.get("at") or time.time())
                except (TypeError, ValueError):
                    at = time.time()
                is_local = bool(payload.get("local"))
                note = str(payload.get("note") or "")
                live_route = str(payload.get("route_id") or "")
                elapsed_raw = payload.get("elapsed")
            else:
                est = payload
                generation = self._clipboard_gen
                at = time.time()
                is_local = False
                note = ""
                live_route = ""
                elapsed_raw = None
            if not isinstance(est, PriceEstimate):
                return
            try:
                elapsed_val: float | None = (
                    float(elapsed_raw) if elapsed_raw is not None else None
                )
            except (TypeError, ValueError):
                elapsed_val = None
            self._clipboard_history = append_clipboard_history(
                self._clipboard_history,
                {
                    "est": est,
                    "at": at,
                    "generation": generation,
                    "route_id": live_route,
                },
            )
            self._refresh_clipboard_history_view()
            if not clipboard_result_is_current(generation, self._clipboard_gen):
                # Older result still recorded in history, but never overwrites newer detail/toast.
                return
            try:
                self.toast.show_estimate(
                    est,
                    route_id=live_route or None,
                    elapsed_seconds=elapsed_val,
                )
            except Exception:
                pass
            ctx = self._display_context()
            self._updating_tree = True
            try:
                existing_sel = self.tree.selection()
                if existing_sel:
                    self.tree.selection_remove(*existing_sel)
            finally:
                self._updating_tree = False
            self._show_detail(est, ctx=ctx)
            self._update_selection_summary([], ctx=ctx)
            self._refresh_table_stats()
            try:
                price_txt = display_price_or_fallback(est, ctx[0], ctx[1], ctx[2])
            except Exception:
                price_txt = "—"
            tier_txt = (
                "Peu fiable"
                if est.price_tier == PriceTier.UNKNOWN
                else est.price_tier.label
            )
            weak_txt = " (peu fiable)" if estimate_is_low_confidence(est) else ""
            if is_local:
                # Legacy payloads only; new Ctrl+C checks never emit local guesses.
                suffix = f" : {note}" if note else ""
                self.var_status.set(
                    f"Ctrl+C en mode local (API indisponible{suffix}) — "
                    f"{tier_txt} ({price_txt}){weak_txt}"
                )
            else:
                route_txt = f" via {live_route}" if live_route else ""
                self.var_status.set(
                    f"Ctrl+C — Vérif live{route_txt} : {tier_txt} ({price_txt}){weak_txt}"
                )
            try:
                self._flush_discord_pending_notices()
            except Exception:
                pass
        elif kind == "clipboard_status":
            if isinstance(payload, dict):
                try:
                    generation = int(payload.get("generation") or 0)
                except (TypeError, ValueError):
                    generation = 0
                if clipboard_result_is_current(generation, self._clipboard_gen):
                    message = str(payload.get("message") or "")
                    self.var_status.set(message)
                    toast = getattr(self, "toast", None)
                    if toast is not None and message:
                        try:
                            toast.show_error(message)
                        except Exception:
                            pass
            else:
                message = str(payload)
                self.var_status.set(message)
                toast = getattr(self, "toast", None)
                if toast is not None and message:
                    try:
                        toast.show_error(message)
                    except Exception:
                        pass
            try:
                self._flush_discord_pending_notices()
            except Exception:
                pass
        elif kind == "discord_deals":
            self._handle_discord_deals(payload)
        elif kind == "discord_status":
            self._handle_discord_status(payload)
        elif kind == "discord_test_result":
            self._handle_discord_test_result(payload)
        elif kind == "inventory_estimates":
            self._handle_inventory_estimates(payload)
        elif kind == "tabs_detected":
            self._on_tabs_detected(payload)
        elif kind == "error":
            self.var_status.set(f"Erreur : {payload}")
            try:
                messagebox.showerror("WaystoneOracle", str(payload))
            except tk.TclError:
                pass
            try:
                self._flush_discord_pending_notices()
            except Exception:
                pass
        elif kind == "idle":
            self._busy = False
            self._busy_action = None
            self._scanner_cancel = False
            self._update_action_buttons()
            self._update_scan_banner()
            try:
                self._pump_inventory_live_refinement()
            except Exception:
                pass

    def _handle_detail_update(self, est: PriceEstimate) -> None:
        ctx = self._display_context()
        candidate = est
        target_id = item_identity(est)
        for idx, existing in enumerate(self.estimates):
            if item_identity(existing) == target_id:
                # Keep the table/reference in sync with the fresh live estimate.
                self.estimates[idx] = est
                candidate = est
                break
        self._show_detail(candidate, ctx=ctx)
        # Refresh the table and the stash overlay stash so rows, detail panel
        # and overlay cells all show the same freshly verified estimate.
        try:
            self._apply_scan_results(
                list(self.estimates), show_overlay=False, ctx=ctx
            )
        except Exception:
            try:
                self._refresh_rendered_prices()
            except Exception:
                try:
                    self._refresh_table_view(preserve_selection=True)
                except Exception:
                    pass
            try:
                overlay = getattr(self, "overlay", None)
                if overlay is not None:
                    set_estimates = getattr(overlay, "set_estimates", None)
                    if callable(set_estimates):
                        set_estimates(self.estimates)
            except Exception:
                pass
        try:
            self._show_detail(candidate, ctx=ctx)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Live per-IP status panel (direct + each configured route)
    # ------------------------------------------------------------------

    @staticmethod
    def _fmt_duration(seconds: float) -> str:
        sec = max(0, int(round(seconds)))
        if sec < 60:
            return f"{sec}s"
        m, s = divmod(sec, 60)
        if m < 60:
            return f"{m}m{s:02d}" if s else f"{m}m"
        h, m = divmod(m, 60)
        return f"{h}h{m:02d}" if m else f"{h}h"

    @staticmethod
    def _fmt_window(period: int) -> str:
        if period % 3600 == 0:
            return f"{period // 3600}h"
        if period % 60 == 0:
            return f"{period // 60}m"
        return f"{period}s"

    @staticmethod
    def _format_route_name(row: dict[str, Any]) -> str:
        rid = str(row.get("id") or "?")
        flags: list[str] = []
        if row.get("direct"):
            flags.append("directe")
        if row.get("dedicated"):
            flags.append("dédiée")
        flags.append(f"P{row.get('priority', 0)}")
        proxy = str(row.get("proxy") or "")
        host = ""
        if proxy:
            host = re.sub(r"^[a-zA-Z]+://", "", proxy.rsplit("@", 1)[-1])
            host = host.split("/", 1)[0]
        label = f"{rid} · {host}" if host else f"{rid} · connexion directe (mon IP)"
        return f"{label} [{' · '.join(flags)}]"

    def _init_routes_status_ui(self) -> None:
        frame = getattr(self, "routes_status_frame", None)
        if frame is None:
            return
        try:
            if not frame.winfo_exists():
                self.routes_status_frame = None
                return
            for child in frame.winfo_children():
                child.destroy()
        except tk.TclError:
            self.routes_status_frame = None
            return
        self._route_status_widgets = {}
        cache = getattr(self, "_route_status_cache", None)
        if isinstance(cache, dict):
            cache["rows"] = {}
        headers = ("IP / Route", "État", "Budgets rate-limit (utilisés / max)")
        for col, txt in enumerate(headers):
            tk.Label(
                frame,
                text=txt,
                bg="#111827",
                fg="#94A3B8",
                font=("Segoe UI", 8, "bold"),
                anchor="w",
            ).grid(row=0, column=col, sticky="w", padx=(0, 16))
        try:
            rows = limiter_status_rows(self.rate_limiter)
        except Exception:
            rows = []
        for idx, row in enumerate(rows, start=1):
            rid = str(row.get("id") or f"route-{idx}")
            l_name = tk.Label(
                frame,
                text=self._format_route_name(row),
                bg="#111827",
                fg="#E2E8F0",
                font=("Segoe UI", 8),
                anchor="w",
            )
            l_state = tk.Label(
                frame,
                text="...",
                bg="#111827",
                fg="#4ADE80",
                font=("Segoe UI", 8, "bold"),
                anchor="w",
            )
            l_budget = tk.Label(
                frame,
                text="...",
                bg="#111827",
                fg="#CBD5E1",
                font=("Segoe UI", 8),
                anchor="w",
            )
            l_name.grid(row=idx, column=0, sticky="w", padx=(0, 16))
            l_state.grid(row=idx, column=1, sticky="w", padx=(0, 16))
            l_budget.grid(row=idx, column=2, sticky="w")
            self._route_status_widgets[rid] = (l_state, l_budget)

    def _refresh_routes_status(self) -> None:
        try:
            rows = limiter_status_rows(self.rate_limiter)
        except Exception:
            return
        cache = getattr(self, "_route_status_cache", None)
        if not isinstance(cache, dict):
            cache = {}
            self._route_status_cache = cache
        rows_cache = cache.get("rows")
        if not isinstance(rows_cache, dict):
            rows_cache = {}
            cache["rows"] = rows_cache
        health = summarize_routes_health(rows)
        health_label = getattr(self, "lbl_health", None)
        if health_label is not None:
            health_sig = (f"● {health['text']} ▸", health["color"])
            if cache.get("health") != health_sig:
                try:
                    health_label.configure(text=health_sig[0], fg=health_sig[1])
                    cache["health"] = health_sig
                except tk.TclError:
                    pass
        diag_summary = getattr(self, "var_diag_summary", None)
        if diag_summary is not None:
            diag_text = f"{health['text']} · {len(rows)} route(s)"
            if cache.get("diag") != diag_text:
                try:
                    diag_summary.set(diag_text)
                    cache["diag"] = diag_text
                except tk.TclError:
                    pass
        frame = getattr(self, "routes_status_frame", None)
        if frame is None:
            return
        try:
            if not frame.winfo_exists():
                self.routes_status_frame = None
                return
        except tk.TclError:
            self.routes_status_frame = None
            return
        expected_ids = {str(r.get("id")) for r in rows}
        if set(self._route_status_widgets) != expected_ids:
            self._init_routes_status_ui()
            if getattr(self, "routes_status_frame", None) is None:
                return
            rows_cache = cache.get("rows")
            if not isinstance(rows_cache, dict):
                rows_cache = {}
                cache["rows"] = rows_cache
        for row in rows:
            rid = str(row.get("id"))
            widgets = self._route_status_widgets.get(rid)
            if widgets is None:
                continue
            state_lbl, budget_lbl = widgets
            state_txt, state_color, budget_txt = route_row_details(row)
            details = (state_txt, state_color, budget_txt)
            previous = rows_cache.get(rid)
            if previous == details:
                continue
            try:
                if previous is None or previous[:2] != details[:2]:
                    state_lbl.configure(text=state_txt, fg=state_color)
                if previous is None or previous[2] != budget_txt:
                    budget_lbl.configure(text=budget_txt)
                rows_cache[rid] = details
            except tk.TclError:
                pass

    def _tick_routes_status(self) -> None:
        if self._closing:
            return
        try:
            self._refresh_routes_status()
            self._update_scan_banner()
        except Exception as exc:
            self._report_ui_error("statut routes", exc)
        finally:
            if not self._closing:
                try:
                    self._routes_after_id = self.root.after(1000, self._tick_routes_status)
                except tk.TclError:
                    pass

    def _sync_rates_without_network(self) -> None:
        peek = getattr(self.trade_client, "peek_currency_rates", None)
        if not callable(peek):
            return
        try:
            rates = peek()
        except Exception:
            return
        if rates is not None:
            self._set_rates_labels(rates)
            self._broadcast_display_preferences()

    def _save_last_scan(
        self, estimates: list[PriceEstimate], tab: str | None = None
    ) -> bool:
        if not estimates:
            return False
        try:
            return bool(
                save_scan_snapshot(
                    self.scan_snapshot_path,
                    estimates,
                    tab=tab or self._active_tab or self.config.get("temp_tab_name"),
                    account=str(self.config.get("account_name") or ""),
                )
            )
        except Exception:
            return False

    def _restore_last_scan(self) -> bool:
        try:
            snapshot = load_scan_snapshot(self.scan_snapshot_path)
        except Exception:
            snapshot = None
        if not snapshot:
            return False
        estimates: list[PriceEstimate] = snapshot["estimates"]
        saved_tab = str(snapshot.get("tab") or "").strip()
        saved_at = float(snapshot.get("saved_at") or 0.0)
        if saved_tab:
            self._set_active_tab(saved_tab, refresh_view=False)
        self.scanned_items = [e.item for e in estimates]
        self._last_scan_at = saved_at if saved_at > 0 else None
        self._last_scan_restored = True
        self._last_scan_tab = saved_tab or self._active_tab or ""
        ctx = self._display_context()
        self._apply_scan_results(estimates, show_overlay=False, ctx=ctx)
        cache_tab = saved_tab or self._active_tab or ""
        if cache_tab:
            self._tab_cache = update_tab_cache(
                self._tab_cache,
                cache_tab,
                estimates,
                saved_at=saved_at if saved_at > 0 else None,
            )
            self._persist_tab_cache()
        self._snapshot_dirty = False
        self._clear_scan_completion_state(update_banner=False)
        self._refresh_table_stats()
        self._update_scan_banner()
        unv = sum(1 for e in estimates if e.unverified)
        self.var_status.set(
            format_restored_status(len(estimates), saved_tab, saved_at, time.time(), unv)
        )
        return True

    def _set_window_title_completed(self, completed: bool, title_override: str = "") -> None:
        root = getattr(self, "root", None)
        if root is None:
            return
        base = str(getattr(self, "_base_window_title", "") or "WaystoneOracle")
        try:
            if completed:
                override = str(title_override or "").strip()
                if override:
                    if override.startswith("✅ "):
                        root.title(override)
                    else:
                        root.title(f"✅ {override}")
                else:
                    root.title(f"✅ Analyse terminée — {base}")
            else:
                root.title(base)
        except Exception:
            pass

    def _clear_scan_completion_state(self, *, update_banner: bool = True) -> None:
        self._scan_completion_at = None
        self._set_window_title_completed(False)
        if update_banner:
            self._update_scan_banner()

    def _notify_scan_finished(
        self,
        *,
        tab: str = "",
        estimates: list[Any] | None = None,
        all_tabs: bool = False,
        completed: int = 0,
        total: int = 0,
        failed: int = 0,
        cancelled: bool = False,
    ) -> None:
        """Make scan completion unmistakable (banner, title, status, toast)."""
        self._scan_completion_at = time.time()
        self._last_scan_restored = False
        est_list = list(estimates or [])
        if estimates is not None and not all_tabs:
            self.estimates = est_list
        count = len(est_list)
        unverified = sum(1 for e in est_list if getattr(e, "unverified", False))
        base = str(getattr(self, "_base_window_title", "") or "WaystoneOracle")
        if all_tabs:
            toast_title, summary = format_scan_all_completion_summary(
                completed, total, failed, cancelled
            )
            status_text = f"{toast_title} — {summary}"
            toast_lines = [summary]
            if failed and not cancelled:
                failures = getattr(self, "_scan_all_failures", None) or []
                if failures:
                    toast_lines.append(f"Dernière erreur : {failures[-1]}")
            toast_lines.append("Vous pouvez consulter les résultats dans le tableau.")
            if cancelled:
                title_override = f"Analyse annulée — {base}"
            elif failed:
                title_override = f"Analyse terminée avec erreurs — {base}"
            else:
                title_override = f"Analyse terminée — {base}"
            toast_color = "#F59E0B" if (failed or cancelled) else "#22C55E"
        else:
            summary = format_scan_completion_summary(tab, count, unverified)
            toast_title = "✅ Analyse terminée"
            status_text = f"✅ Analyse terminée : {summary}"
            toast_lines = [
                summary,
                "Vous pouvez consulter les résultats dans le tableau.",
            ]
            title_override = f"Analyse terminée — {base}"
            toast_color = "#22C55E"

        status_var = getattr(self, "var_status", None)
        if status_var is not None:
            try:
                status_var.set(status_text)
            except Exception:
                pass

        self._set_window_title_completed(True, title_override)
        self._update_scan_banner()

        toast = getattr(self, "toast", None)
        show_notice = getattr(toast, "show_notice", None) if toast is not None else None
        if callable(show_notice):
            try:
                show_notice(
                    toast_title,
                    toast_lines,
                    duration_ms=6000,
                    color=toast_color,
                )
            except Exception:
                pass

    def _update_scan_banner(self) -> None:
        if not hasattr(self, "var_scan_banner"):
            return
        in_progress = bool(
            getattr(self, "_busy", False)
            and getattr(self, "_busy_action", None) in ("scan", "scan_all")
        )
        restored = bool(getattr(self, "_last_scan_restored", False))
        finished = bool(
            getattr(self, "_scan_completion_at", None) is not None
            and not restored
            and not in_progress
        )
        unv = sum(
            1 for e in getattr(self, "estimates", []) if getattr(e, "unverified", False)
        )
        text = format_scan_banner(
            in_progress=in_progress,
            restored=restored,
            last_scan_at=getattr(self, "_last_scan_at", None),
            now=time.time(),
            tab=getattr(self, "_last_scan_tab", "") or (getattr(self, "_active_tab", "") or ""),
            count=len(getattr(self, "estimates", [])),
            unverified=unv,
            finished=finished,
        )
        summary = getattr(self, "_scan_summary", "")
        if summary and not in_progress and not restored:
            text = f"{text}\n{summary}"
        if text != getattr(self, "_last_banner_text", None):
            self._last_banner_text = text
            try:
                self.var_scan_banner.set(text)
            except Exception:
                pass
        if finished:
            bg, fg = "#14532D", "#DCFCE7"
        elif in_progress:
            bg, fg = "#78350F", "#FDE68A"
        else:
            bg, fg = "#1E293B", "#FDE68A"
        style = (bg, fg)
        if style == getattr(self, "_last_banner_style", None):
            return
        banner_frame = getattr(self, "_banner_frame", None)
        if banner_frame is not None:
            try:
                banner_frame.configure(bg=bg)
            except Exception:
                pass
        banner_label = getattr(self, "_lbl_scan_banner", None)
        if banner_label is not None:
            try:
                banner_label.configure(bg=bg, fg=fg)
            except Exception:
                pass
        self._last_banner_style = style

    def _update_action_buttons(self) -> None:
        if not hasattr(self, "btn_scan"):
            return
        busy = self._busy
        action = self._busy_action
        self._update_uncertain_button()
        try:
            self.btn_scan.configure(
                state=tk.DISABLED if busy else tk.NORMAL,
                text=(
                    "Analyse en cours..."
                    if action in ("scan", "scan_all")
                    else "Analyser"
                ),
            )
            if hasattr(self, "btn_scan_all"):
                if action == "scan_all":
                    self.btn_scan_all.configure(
                        state=tk.NORMAL,
                        text="Annuler",
                        command=self._cancel_scan_all,
                        bg="#B91C1C",
                        fg="#FEE2E2",
                    )
                else:
                    self.btn_scan_all.configure(
                        state=tk.DISABLED if busy else tk.NORMAL,
                        text="Tout analyser",
                        command=self._start_scan_all,
                        bg="#334155",
                        fg="#F8FAFC",
                    )
        except tk.TclError:
            pass
        detect_btn = getattr(self, "btn_detect_tabs", None)
        if detect_btn is not None:
            try:
                detect_btn.configure(
                    state=tk.DISABLED if busy else tk.NORMAL,
                    text="Détection..." if action == "detect" else "Détecter mes onglets",
                )
            except tk.TclError:
                pass
        try:
            verify_label = self._verify_button_label()
            if busy and action == "verify":
                self.btn_verify_live.configure(state=tk.DISABLED, text="Vérification...")
            else:
                can_verify = bool(
                    not busy
                    and self.selected_estimate is not None
                    and self.selected_estimate.item.tier >= 15
                )
                self.btn_verify_live.configure(
                    state=tk.NORMAL if can_verify else tk.DISABLED,
                    text=verify_label,
                )
            trade_ok = bool(
                not busy
                and self.selected_estimate is not None
                and bool(self.selected_estimate.trade_url)
            )
            self.btn_open_trade.configure(state=tk.NORMAL if trade_ok else tk.DISABLED)
            copy_btn = getattr(self, "btn_copy_note", None)
            if copy_btn is not None:
                copy_btn.configure(
                    state=tk.NORMAL
                    if self.selected_estimate is not None
                    else tk.DISABLED
                )
        except tk.TclError:
            pass

    def _update_summary_labels(
        self,
        summary: dict[str, Any],
        *,
        all_summary: dict[str, Any] | None = None,
        threshold: float = 0.0,
        total_unfiltered: int | None = None,
    ) -> None:
        counts_source = all_summary if all_summary is not None else summary
        counts = counts_source["counts"]
        self.btn_filter_all.configure(text=f"Tout : {counts_source['total']}")
        bands = threshold_filter_labels(getattr(self, "config", None))
        self.lbl_gold.configure(text=f"{bands['GOLD']} : {counts[PriceTier.GOLD]}")
        self.lbl_green.configure(text=f"{bands['GREEN']} : {counts[PriceTier.GREEN]}")
        self.lbl_blue.configure(text=f"{bands['BLUE']} : {counts[PriceTier.BLUE]}")
        self.lbl_gray.configure(text=f"{bands['GRAY']} : {counts[PriceTier.GRAY]}")
        self.lbl_unverified.configure(
            text=f"À vérifier : {counts_source['unverified']}"
        )
        self.lbl_totals.configure(
            text=format_totals_label(summary, threshold, total_unfiltered)
        )
        self._refresh_filter_button_styles()

    def _refresh_filter_button_styles(self) -> None:
        mapping = {
            "all": self.btn_filter_all,
            "GOLD": self.lbl_gold,
            "GREEN": self.lbl_green,
            "BLUE": self.lbl_blue,
            "GRAY": self.lbl_gray,
            "unverified": self.lbl_unverified,
            "hide_gray": self.btn_hide_gray,
        }
        for mode, btn in mapping.items():
            try:
                btn.configure(bg=ui_theme.SELECT if self._filter_mode == mode else "#111827")
            except tk.TclError:
                pass

    def _set_filter_mode(self, mode: str) -> None:
        if mode not in FILTER_MODES:
            mode = "all"
        if self._filter_mode == mode and mode != "all":
            # Clicking the active tier again returns to the full list.
            mode = "all"
        self._filter_mode = mode
        self._refresh_table_view(preserve_selection=True)

    def _update_sort_heading_indicators(self) -> None:
        for cid, base in self._heading_labels.items():
            text = base
            if self._sort_column == cid:
                text = f"{base} {'▼' if self._sort_desc else '▲'}"
            try:
                self.tree.heading(cid, text=text)
            except tk.TclError:
                pass

    def _on_sort_column(self, column: str) -> None:
        if self._sort_column == column:
            self._sort_desc = not self._sort_desc
        else:
            self._sort_column = column
            self._sort_desc = column in ("price", "quick", "market")
        self._update_sort_heading_indicators()
        self._refresh_table_view(preserve_selection=True)

    def _empty_detail_title(self) -> str:
        if not self.estimates:
            if self._active_tab:
                return (
                    f"Onglet « {self._active_tab} » non analysé — lancez « Analyser » "
                    "ou « Tout analyser »."
                )
            return "Aucune Waystone dans cet onglet"
        if self._filter_mode != "all" or float(getattr(self, "_sell_threshold", 0.0) or 0.0) > 0:
            return "Aucune Waystone ne correspond au filtre"
        return "Sélectionnez une Waystone ou faites Ctrl+C en jeu"

    def _refresh_table_view(
        self,
        *,
        preserve_ids: set[tuple[Any, ...]] | None = None,
        primary_id: tuple[Any, ...] | None = None,
        fallback_select_first: bool = True,
        ctx: tuple[str, float, float] | None = None,
        keep_external_detail: bool = False,
        preserve_selection: bool = False,
    ) -> None:
        currency, div, exa = ctx if ctx is not None else self._display_context()
        if preserve_selection:
            if preserve_ids is None:
                preserve_ids = set()
                for iid in self.tree.selection():
                    try:
                        idx = int(iid)
                    except ValueError:
                        continue
                    if 0 <= idx < len(self.estimates):
                        preserve_ids.add(item_identity(self.estimates[idx]))
            if primary_id is None and self.selected_estimate is not None:
                primary_id = item_identity(self.selected_estimate)
        if preserve_ids is None:
            preserve_ids = set()

        threshold = float(getattr(self, "_sell_threshold", 0.0) or 0.0)
        all_summary = summarize_estimates(self.estimates, currency, div, exa)
        if threshold > 0.0:
            eligible_indices = filter_indices_by_sell_threshold(
                self.estimates, threshold, div, exa
            )
            display_summary = summarize_estimates(
                [self.estimates[i] for i in eligible_indices], currency, div, exa
            )
        else:
            display_summary = all_summary
        self._update_empty_state()
        self._update_uncertain_button()
        self._update_summary_labels(
            display_summary,
            all_summary=all_summary,
            threshold=threshold,
            total_unfiltered=len(self.estimates),
        )

        ordered = sort_and_filter_indices(
            self.estimates,
            filter_mode=self._filter_mode,
            sort_column=self._sort_column,
            descending=self._sort_desc,
            display_currency=currency,
            divine_to_chaos=div,
            exalted_to_chaos=exa,
            min_sell_chaos=threshold,
        )
        desired_iids = [str(idx) for idx in ordered]
        row_values: dict[str, tuple[str, ...]] = {}
        row_tags: dict[str, tuple[str, ...]] = {}
        for idx in ordered:
            est = self.estimates[idx]
            iid = str(idx)
            values = estimate_row_values(est, currency, div, exa)
            row_values[iid] = (*values[:-1], compact_stats(values[-1]))
            tags: tuple[str, ...] = (est.price_tier.value,)
            if estimate_needs_review(est):
                tags = tags + ("UNVERIFIED",)
            row_tags[iid] = tags

        selected_iids: list[str] = []
        primary_iid: str | None = None
        self._updating_tree = True
        try:
            current = list(self.tree.get_children())
            desired_set = set(desired_iids)
            for iid in current:
                if iid not in desired_set:
                    self.tree.delete(iid)
                    self._tree_row_cache.pop(iid, None)
            for pos, iid in enumerate(desired_iids):
                sig = (row_values[iid], row_tags[iid])
                if not self.tree.exists(iid):
                    self.tree.insert(
                        "",
                        pos,
                        iid=iid,
                        values=row_values[iid],
                        tags=row_tags[iid],
                    )
                    self._tree_row_cache[iid] = sig
                elif self._tree_row_cache.get(iid) != sig:
                    self.tree.item(iid, values=row_values[iid], tags=row_tags[iid])
                    self._tree_row_cache[iid] = sig
            if list(self.tree.get_children()) != desired_iids:
                for pos, iid in enumerate(desired_iids):
                    self.tree.move(iid, "", pos)

            visible_ids = {
                iid: item_identity(self.estimates[int(iid)]) for iid in desired_iids
            }
            selected_iids = [
                iid for iid in desired_iids if visible_ids[iid] in preserve_ids
            ]
            if primary_id is not None:
                for iid in selected_iids:
                    if visible_ids[iid] == primary_id:
                        primary_iid = iid
                        break
            if not selected_iids and fallback_select_first and desired_iids:
                selected_iids = [desired_iids[0]]
                primary_iid = desired_iids[0]
            if selected_iids:
                if primary_iid is None:
                    primary_iid = selected_iids[0]
                self.tree.selection_set(*selected_iids)
                try:
                    self.tree.see(primary_iid)
                except Exception:
                    pass
            else:
                existing_sel = self.tree.selection()
                if existing_sel:
                    self.tree.selection_remove(*existing_sel)
        finally:
            self._updating_tree = False

        if selected_iids and primary_iid is not None:
            try:
                primary_idx = int(primary_iid)
            except ValueError:
                primary_idx = -1
            if 0 <= primary_idx < len(self.estimates):
                self._show_detail(
                    self.estimates[primary_idx], ctx=(currency, div, exa)
                )
                self._update_selection_summary(selected_iids, ctx=(currency, div, exa))
                return
        self._update_selection_summary([], ctx=(currency, div, exa))
        if (
            keep_external_detail
            and self.estimates
            and self.selected_estimate is not None
        ):
            self._show_detail(self.selected_estimate, ctx=(currency, div, exa))
        else:
            self._clear_detail(self._empty_detail_title())

    def _apply_scan_results(
        self,
        estimates: list[PriceEstimate],
        show_overlay: bool = True,
        ctx: tuple[str, float, float] | None = None,
    ) -> None:
        old_estimates = self.estimates
        old_selected_ids: set[tuple[Any, ...]] = set()
        for iid in self.tree.selection():
            try:
                idx = int(iid)
            except ValueError:
                continue
            if 0 <= idx < len(old_estimates):
                old_selected_ids.add(item_identity(old_estimates[idx]))
        old_primary = self.selected_estimate
        old_primary_id = item_identity(old_primary) if old_primary is not None else None
        old_primary_in_old_tree = bool(
            old_primary_id
            and any(item_identity(e) == old_primary_id for e in old_estimates)
        )
        old_primary_in_new = bool(
            old_primary_id
            and any(item_identity(e) == old_primary_id for e in estimates)
        )
        # Keep a clipboard/external detail when no table row was selected, but
        # an explicit empty result always clears the detail panel.
        keep_external = bool(
            estimates
            and old_primary is not None
            and not old_primary_in_old_tree
            and not old_primary_in_new
            and not old_selected_ids
        )
        preserve_ids = set(old_selected_ids)
        if old_primary_in_new and old_primary_id is not None:
            preserve_ids.add(old_primary_id)
        if ctx is None:
            ctx = self._display_context()
        self.estimates = list(estimates)
        self._refresh_table_view(
            preserve_ids=preserve_ids,
            primary_id=old_primary_id if old_primary_in_new else None,
            fallback_select_first=not keep_external,
            ctx=ctx,
            keep_external_detail=keep_external,
        )
        # Single overlay update per apply (set_estimates redraws once if visible).
        self.overlay.set_estimates(self.estimates)
        if (
            show_overlay
            and self.estimates
            and not self.overlay.visible
            and not self._overlay_user_hidden
        ):
            self.overlay.show()
            try:
                self.btn_overlay.configure(text="Masquer l'overlay")
            except tk.TclError:
                pass

    def _on_select_row(self, _event: Any) -> None:
        if self._updating_tree:
            return
        sel = list(self.tree.selection())
        ctx = self._display_context()
        valid_ests: list[PriceEstimate] = []
        first_est: PriceEstimate | None = None
        for iid in sel:
            try:
                idx = int(iid)
            except ValueError:
                continue
            if 0 <= idx < len(self.estimates):
                est = self.estimates[idx]
                valid_ests.append(est)
                if first_est is None:
                    first_est = est
        if first_est is None:
            self._update_selection_summary([], ctx=ctx)
            self._clear_detail(self._empty_detail_title())
            return
        self._show_detail(first_est, ctx=ctx)
        self._update_selection_summary(sel, ctx=ctx)

    def _update_selection_summary(
        self,
        selected_iids: list[str] | None = None,
        ctx: tuple[str, float, float] | None = None,
    ) -> None:
        if selected_iids is None:
            selected_iids = list(self.tree.selection())
        currency, div, exa = ctx if ctx is not None else self._display_context()
        selected_ests: list[PriceEstimate] = []
        for iid in selected_iids:
            try:
                idx = int(iid)
            except ValueError:
                continue
            if 0 <= idx < len(self.estimates):
                selected_ests.append(self.estimates[idx])
        text = selection_summary_text(selected_ests, currency, div, exa)
        try:
            self.lbl_selection_summary.configure(text=text)
            self.btn_clear_selection.configure(
                state=tk.NORMAL if selected_ests else tk.DISABLED
            )
        except tk.TclError:
            pass

    def _clear_selection(self) -> None:
        existing = self.tree.selection()
        self._updating_tree = True
        try:
            if existing:
                self.tree.selection_remove(*existing)
        finally:
            self._updating_tree = False
        self._update_selection_summary([])
        self._clear_detail(self._empty_detail_title())

    def _select_all_visible(self) -> None:
        iids = list(self.tree.get_children())
        if not iids:
            return
        self._updating_tree = True
        try:
            self.tree.selection_set(*iids)
        finally:
            self._updating_tree = False
        self._on_select_row(None)

    def _clear_detail(
        self,
        title: str = "Sélectionnez une Waystone ou faites Ctrl+C en jeu",
    ) -> None:
        self.selected_estimate = None
        try:
            self.lbl_detail_title.configure(
                text=title, fg="#94A3B8", font=("Segoe UI", 10)
            )
            self.lbl_detail_meta.configure(text="")
        except tk.TclError:
            pass
        try:
            for iid in self.comp_tree.get_children():
                self.comp_tree.delete(iid)
            self.lbl_comp_empty.place(relx=0.5, rely=0.5, anchor="center")
        except tk.TclError:
            pass
        self._update_action_buttons()

    def _show_detail(
        self,
        est: PriceEstimate,
        ctx: tuple[str, float, float] | None = None,
    ) -> None:
        self.selected_estimate = est
        currency, div, exa = ctx if ctx is not None else self._display_context()
        fields = format_detail_fields(est, currency, div, exa)
        pos_info = (
            f" @ ({est.item.x},{est.item.y})"
            if est.item.x is not None and est.item.y is not None
            else ""
        )
        confidence = estimate_confidence_level(est)
        unv_tag = f"  [{confidence}]" if confidence != CONFIDENCE_FIABLE else ""
        price_part = f"{fields['price']}{unv_tag}"
        tier_txt = (
            confidence
            if est.price_tier == PriceTier.UNKNOWN
            else est.price_tier.label
        )
        self.lbl_detail_title.configure(
            text=(
                f"[{tier_txt}] T{est.item.tier}{pos_info} — "
                f"{price_part}"
            ),
            fg=est.price_tier.color_hex,
            font=("Segoe UI", 14, "bold"),
        )
        self.lbl_detail_meta.configure(text=fields["meta"])

        for iid in self.comp_tree.get_children():
            self.comp_tree.delete(iid)

        # Prefer the actual live search results (in API order) when attached;
        # fall back to legacy comparables for older/snapshot estimates.
        live_results = getattr(est, "live_results", None) or []
        source_listings = live_results if live_results else est.comparables
        comparables = list(source_listings[:30])
        for comp in comparables:
            price_txt = format_display_amount(
                comp.price_amount,
                comp.price_currency,
                currency,
                div,
                exa,
            )
            self.comp_tree.insert(
                "",
                tk.END,
                values=(
                    price_txt,
                    _format_age(comp.indexed),
                    f"+{comp.stats.monster_effectiveness}%",
                    f"+{comp.stats.item_rarity}%",
                    f"+{comp.stats.monster_rarity}%",
                    f"+{comp.stats.pack_size}%",
                    f"+{comp.stats.waystone_drop_chance}%",
                    str(comp.revives) if comp.revives is not None else "?",
                ),
            )
        if comparables:
            try:
                self.lbl_comp_empty.place_forget()
            except tk.TclError:
                pass
        else:
            try:
                self.lbl_comp_empty.place(relx=0.5, rely=0.5, anchor="center")
            except tk.TclError:
                pass
        self._update_action_buttons()

    def _toggle_tools(self) -> None:
        if self._row_tools.winfo_ismapped():
            self._row_tools.pack_forget()
            self.btn_tools.configure(text="Inventaire et outils ▾")
        else:
            self._row_tools.pack(fill=tk.X, pady=(8, 0), before=self._row_options)
            self.btn_tools.configure(text="Inventaire et outils ▴")

    def _open_help(self) -> None:
        existing = getattr(self, "_help_window", None)
        if existing is not None and existing.winfo_exists():
            existing.lift()
            return
        window = tk.Toplevel(self.root, bg=ui_theme.SURFACE)
        self._help_window = window
        window.title("Aide — WaystoneOracle")
        height = min(720, window.winfo_screenheight() - 120)
        window.geometry(f"640x{height}")
        ui_theme.dark_title_bar(window)
        text = tk.Text(
            window,
            wrap=tk.WORD,
            bg=ui_theme.SURFACE,
            fg=ui_theme.TEXT,
            relief=tk.FLAT,
            highlightthickness=0,
            padx=22,
            pady=16,
            font=("Segoe UI", 10),
        )
        scroll = ttk.Scrollbar(window, command=text.yview)
        text.configure(yscrollcommand=scroll.set)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        text.pack(fill=tk.BOTH, expand=True)
        text.tag_configure(
            "title", font=("Segoe UI", 12, "bold"), foreground=ui_theme.ACCENT, spacing3=4
        )
        latest = tuple(
            (f"Nouveautés {version} : {title}", text)
            for version, items in whats_new.WHATS_NEW[:1]
            for title, text in items
        )
        for title, body in ui_theme.HELP_SECTIONS + latest:
            text.insert(tk.END, f"{title}\n", "title")
            text.insert(tk.END, f"{body}\n\n")
        text.configure(state=tk.DISABLED)

    # ------------------------------------------------------------------
    # Selection, slow online checks and chained price notes
    # ------------------------------------------------------------------

    def _selected_estimates(self) -> list[PriceEstimate]:
        tree = getattr(self, "tree", None)
        if tree is None:
            return []
        chosen: list[PriceEstimate] = []
        for iid in tree.selection():
            try:
                index = int(iid)
            except ValueError:
                continue
            if 0 <= index < len(self.estimates):
                chosen.append(self.estimates[index])
        return chosen

    def _selected_checkable(self) -> list[PriceEstimate]:
        return [e for e in self._selected_estimates() if e.item.tier >= 15]

    def _verify_button_label(self) -> str:
        count = len(self._selected_checkable())
        return f"Vérifier en ligne ({count})" if count > 1 else "Vérifier en ligne"

    def _on_swipe_start(self, event: Any) -> None:
        self._swipe = None
        if self.tree.identify_region(event.x, event.y) not in ("cell", "tree"):
            return
        row = self.tree.identify_row(event.y)
        if not row:
            return
        # Runs before Treeview's own click handling: the selection is still the old one.
        base = set(self.tree.selection())
        ctrl = bool(event.state & 0x0004)
        self._swipe = (row, base, ctrl, ctrl and row in base)

    def _on_swipe_motion(self, event: Any) -> None:
        if getattr(self, "_swipe", None) is None:
            return
        anchor, base, ctrl, removing = self._swipe
        height = self.tree.winfo_height()
        if event.y < 30:
            self.tree.yview_scroll(-1, "units")
        elif event.y > height - 10:
            self.tree.yview_scroll(1, "units")
        row = self.tree.identify_row(min(max(event.y, 30), height - 10))
        rows = list(self.tree.get_children())
        if not row or anchor not in rows:
            return
        first, last = sorted((rows.index(anchor), rows.index(row)))
        span = set(rows[first : last + 1])
        if ctrl:
            wanted = base - span if removing else base | span
        else:
            wanted = span
        ordered = [iid for iid in rows if iid in wanted]
        if ordered:
            self.tree.selection_set(*ordered)
        else:
            self.tree.selection_remove(*self.tree.selection())

    def _on_swipe_end(self, _event: Any) -> None:
        self._swipe = None

    def _slow_verify_delay_ms(self) -> int:
        try:
            seconds = float(self.config.get("slow_verify_delay_seconds", 20))
        except (TypeError, ValueError):
            seconds = 20.0
        return int(max(5.0, seconds) * 1000)

    def _verify_running(self) -> bool:
        return bool(
            getattr(self, "_verify_queue", None)
            or getattr(self, "_verify_in_flight", False)
        )

    def _toggle_slow_verify(self) -> None:
        if self._verify_running():
            self._stop_verify_queue("Vérification arrêtée.")
            return
        targets = sorted(
            (e for e in self.estimates if needs_online_check(e) and e.item.tier >= 15),
            key=lambda e: -(e.market_price or 0.0),
        )
        self._start_verify_queue([e.item for e in targets])

    def _start_verify_queue(self, items: list[Any]) -> None:
        """Check Waystones online one by one, slowly, while the app stays usable."""
        if not items:
            return
        if self._verify_running():
            known = {item_identity(i) for i in self._verify_queue}
            extra = [i for i in items if item_identity(i) not in known]
            # Waystones picked by hand jump the queue.
            self._verify_queue[:0] = extra
            self._verify_total += len(extra)
            self.var_status.set(f"{len(extra)} Waystone(s) ajoutée(s) en tête de file.")
        else:
            self._verify_queue = list(items)
            self._verify_total = len(items)
            self._verify_done = 0
            self._verify_failures = 0
            self._verify_seen: dict[tuple[Any, ...], PriceEstimate] = {}
            self._verify_token = getattr(self, "_verify_token", 0) + 1
            self._verify_tab = str(
                self._last_scan_tab or self._active_tab or ""
            ).strip()
            minutes = max(1, round(len(items) * self._slow_verify_delay_ms() / 60_000))
            self.var_status.set(
                f"Vérification de {len(items)} Waystone(s), environ {minutes} min. "
                "L'application reste utilisable."
            )
            self._schedule_verify_step(0)
        self._update_action_buttons()

    def _schedule_verify_step(self, delay_ms: int) -> None:
        self._cancel_verify_timer()
        if not self._closing:
            self._verify_after_id = self.root.after(delay_ms, self._verify_step)

    def _cancel_verify_timer(self) -> None:
        after_id = getattr(self, "_verify_after_id", None)
        self._verify_after_id = None
        if after_id:
            try:
                self.root.after_cancel(after_id)
            except tk.TclError:
                pass

    def _stop_verify_queue(self, message: str) -> None:
        self._cancel_verify_timer()
        self._verify_queue = []
        self._verify_in_flight = False
        # A request still on its way answers to an old token and is dropped.
        self._verify_token = getattr(self, "_verify_token", 0) + 1
        self.var_status.set(message)
        self._update_action_buttons()

    def _verify_step(self) -> None:
        self._verify_after_id = None
        if self._closing or not self._verify_queue:
            return
        if self._busy or getattr(self, "_verify_in_flight", False):
            self._schedule_verify_step(2000)
            return
        item = self._verify_queue.pop(0)
        key = (
            item.tier,
            item.corrupted,
            item.revives_zero,
            item.rarity,
            item.stats.as_tuple(),
        )
        token = self._verify_token
        if key in self._verify_seen:
            # Same stats as one just checked: same market, no second request.
            self._on_verify_step(
                token, item, key, replace(self._verify_seen[key], item=item), None, False
            )
            return
        self._verify_in_flight = True

        def worker() -> None:
            try:
                est = self.pricer.verify_single_item_live(item)
                self.ui_queue.put(("verify_step", (token, item, key, est, None, True)))
            except Exception as exc:
                self.ui_queue.put(
                    ("verify_step", (token, item, key, None, str(exc), True))
                )

        threading.Thread(target=worker, daemon=True, name="SlowVerify").start()

    def _on_verify_step(
        self,
        token: int,
        item: Any,
        key: tuple[Any, ...],
        est: PriceEstimate | None,
        error: str | None,
        requested: bool,
    ) -> None:
        if token != getattr(self, "_verify_token", 0):
            return
        self._verify_in_flight = False
        delay = self._slow_verify_delay_ms() if requested else 10
        if est is None:
            text = str(error or "")
            if "429" in text or "blocked" in text.lower() or "limit" in text.lower():
                self._verify_queue.insert(0, item)
                self.var_status.set(
                    "Le site limite les requêtes : vérification en pause 10 min, "
                    "puis elle reprend seule."
                )
                self._schedule_verify_step(600_000)
                self._update_action_buttons()
                return
            self._verify_failures += 1
            if self._verify_failures >= 3:
                self._stop_verify_queue(f"Vérification interrompue : {text}")
                return
        else:
            self._verify_failures = 0
            self._verify_seen[key] = est
            self._apply_checked_estimate(est)
        self._verify_done += 1
        if self._verify_queue:
            left = len(self._verify_queue)
            self.var_status.set(
                f"Vérifié {self._verify_done}/{self._verify_total} — "
                f"il reste {left} Waystone(s)."
            )
            self._schedule_verify_step(delay)
        else:
            self.var_status.set(
                f"✅ Vérification terminée : {self._verify_done} Waystone(s)."
            )
        self._update_action_buttons()

    def _apply_checked_estimate(self, est: PriceEstimate) -> None:
        identity = item_identity(est)

        def swapped(estimates: list[PriceEstimate]) -> list[PriceEstimate]:
            return [est if item_identity(e) == identity else e for e in estimates]

        tab = self._verify_tab
        if not tab or self._is_active_tab_name(tab):
            self.estimates = swapped(self.estimates)
            self._snapshot_dirty = True
            self._refresh_table_view(
                preserve_selection=True,
                fallback_select_first=False,
                keep_external_detail=True,
            )
            self.overlay.set_estimates(self.estimates)
            current = self.estimates
        else:
            entry = self._tab_cache.get(tab) or {}
            current = swapped(list(entry.get("estimates") or []))
        if tab and current:
            self._tab_cache = update_tab_cache(self._tab_cache, tab, current)
            self._persist_tab_cache()

    def _note_chain_targets(self) -> list[PriceEstimate]:
        chosen = self._selected_estimates()
        if len(chosen) < 2:
            chosen = [
                self.estimates[int(iid)]
                for iid in self.tree.get_children()
                if int(iid) < len(self.estimates)
            ]
        currency, div, exa = self._display_context()
        priced = [e for e in chosen if format_price_note(e, currency, div, exa)]
        # Stash order, so the player walks the tab once.
        return sorted(
            priced,
            key=lambda e: (
                e.item.x if e.item.x is not None else 999,
                e.item.y if e.item.y is not None else 999,
            ),
        )

    def _toggle_note_chain(self) -> None:
        if getattr(self, "_chain", None):
            self._stop_note_chain("Notes à la chaîne arrêtées.")
            return
        targets = self._note_chain_targets()
        if not targets:
            self.var_status.set("Aucune Waystone avec un prix à copier.")
            return
        self._chain = targets
        self._chain_index = 0
        self._chain_pending = False
        self._load_chain_note()

    def _stop_note_chain(self, message: str) -> None:
        self._chain = []
        self._chain_pending = False
        self.overlay.set_highlight(None)
        self.var_status.set(message)
        self._update_action_buttons()

    def _load_chain_note(self) -> None:
        self._chain_pending = False
        if not getattr(self, "_chain", None) or self._closing:
            return
        if self._chain_index >= len(self._chain):
            self._stop_note_chain("✅ Toutes les notes ont été copiées.")
            return
        est = self._chain[self._chain_index]
        currency, div, exa = self._display_context()
        note, warning = format_price_note(est, currency, div, exa) or ("", "")
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(note)
        except tk.TclError:
            self._stop_note_chain("Copie impossible : presse-papiers occupé.")
            return
        self.overlay.set_highlight((est.item.x, est.item.y))
        try:
            self.toast.show_estimate(est)
        except Exception:
            pass
        suffix = f" — attention, {warning}" if warning else ""
        self.var_status.set(
            f"{self._chain_index + 1}/{len(self._chain)} · case "
            f"({est.item.x},{est.item.y}) : {note} — collez avec Ctrl+V, "
            f"la suivante se prépare seule{suffix}"
        )
        self._update_action_buttons()

    def _advance_note_chain(self) -> None:
        if not getattr(self, "_chain", None) or self._chain_pending:
            return
        self._chain_pending = True
        self._chain_index += 1
        # Let the game read the clipboard before it is replaced.
        self.root.after(400, self._load_chain_note)

    def _update_uncertain_button(self) -> None:
        button = getattr(self, "btn_verify_uncertain", None)
        if button is None:
            return
        if self._verify_running():
            text = f"Arrêter la vérification ({self._verify_done}/{self._verify_total})"
            state = tk.NORMAL
        else:
            count = sum(1 for e in self.estimates if needs_online_check(e))
            text = "Vérifier lentement les incertains"
            if count:
                text = f"{text} ({count})"
            state = tk.NORMAL if count else tk.DISABLED
        chain = getattr(self, "_chain", None)
        try:
            button.configure(text=text, state=state)
            self.btn_note_chain.configure(
                text=(
                    f"Arrêter les notes ({self._chain_index + 1}/{len(chain)})"
                    if chain
                    else "Notes à la chaîne"
                ),
                state=tk.NORMAL if self.estimates else tk.DISABLED,
            )
        except (tk.TclError, AttributeError):
            pass

    def _show_whats_new(self) -> None:
        self._whats_new_after_id = None
        notes = whats_new.pending_notes(
            whats_new.read_seen(self.cache_dir), APP_VERSION
        )
        if not notes or self._closing:
            return
        window = tk.Toplevel(self.root, bg=ui_theme.SURFACE)
        self._whats_new_window = window
        window.title("Quoi de neuf — WaystoneOracle")
        window.resizable(False, False)
        window.transient(self.root)
        ui_theme.dark_title_bar(window)
        body = tk.Frame(window, bg=ui_theme.SURFACE, padx=26, pady=20)
        body.pack(fill=tk.BOTH, expand=True)

        def line(text: str, font: tuple[Any, ...], color: str, top: int) -> None:
            tk.Label(
                body,
                text=text,
                font=font,
                fg=color,
                bg=ui_theme.SURFACE,
                wraplength=500,
                justify=tk.LEFT,
                anchor="w",
            ).pack(fill=tk.X, pady=(top, 0))

        line(f"Quoi de neuf dans la {APP_VERSION}", ("Segoe UI", 15, "bold"), ui_theme.TEXT, 0)
        for _version, items in notes:
            for title, text in items:
                line(title, ("Segoe UI", 10, "bold"), ui_theme.ACCENT, 14)
                line(text, ("Segoe UI", 10), ui_theme.TEXT, 2)
        close = tk.Button(body, text="C'est compris", command=window.destroy)
        ui_theme.style_button(close, "primary")
        close.configure(font=("Segoe UI", 10, "bold"), padx=18, pady=6)
        close.pack(anchor="e", pady=(18, 0))
        window.bind("<Escape>", lambda _e: window.destroy())
        window.bind("<Return>", lambda _e: window.destroy())
        window.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - window.winfo_reqwidth()) // 2
        y = self.root.winfo_rooty() + 80
        window.geometry(f"+{max(0, x)}+{max(0, y)}")
        window.lift()
        close.focus_set()
        whats_new.write_seen(self.cache_dir, APP_VERSION)

    def _update_empty_state(self) -> None:
        label = getattr(self, "lbl_table_empty", None)
        if label is None:
            return
        try:
            if self.estimates:
                label.place_forget()
            else:
                label.configure(
                    text=ui_theme.first_steps(
                        str(self.config.get("account_name", "")).strip()
                    )
                )
                label.place(relx=0.5, rely=0.45, anchor="center")
        except tk.TclError:
            pass

    def _copy_price_note(self) -> None:
        currency, div, exa = self._display_context()
        result = format_price_note(self.selected_estimate, currency, div, exa)
        if result is None:
            self.var_status.set("Aucun prix à copier pour cette Waystone.")
            return
        note, warning = result
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(note)
        except tk.TclError:
            self.var_status.set("Copie impossible : presse-papiers occupé, réessaie.")
            return
        suffix = f" — attention, {warning}" if warning else ""
        self.var_status.set(f"Note copiée : {note}{suffix}")

    def _on_tree_double_click(self, event: Any) -> None:
        # Headings keep their sort behaviour; only rows open trade2.
        if self.tree.identify_row(event.y):
            self._open_selected_trade_url()

    def _on_tree_context_menu(self, event: Any) -> None:
        row = self.tree.identify_row(event.y)
        if not row:
            return
        if row not in self.tree.selection():
            self.tree.selection_set(row)
            self._on_select_row(None)
        menu = tk.Menu(self.tree, tearoff=0)
        menu.add_command(
            label="Copier la note de prix",
            accelerator="Ctrl+Maj+C",
            command=self._copy_price_note,
        )
        menu.add_command(
            label="Ouvrir sur trade2",
            accelerator="Double-clic",
            command=self._open_selected_trade_url,
        )
        menu.add_command(
            label=self._verify_button_label(),
            accelerator="Entrée",
            command=self._verify_selected_live,
        )
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _open_selected_trade_url(self) -> None:
        if self.selected_estimate and self.selected_estimate.trade_url:
            webbrowser.open(self.selected_estimate.trade_url)

    def _on_close(self, force_exit: bool = True) -> None:
        self._closing = True
        self._scanner_cancel = True
        try:
            self._stop_inventory_hover(announce=False)
        except Exception:
            pass
        self._stop_hotkey_watcher()
        try:
            self._stop_discord_services()
        except Exception:
            pass
        self._discord_pending_notices = []
        try:
            if should_save_snapshot_on_close(
                len(getattr(self, "estimates", []) or []),
                bool(getattr(self, "_snapshot_dirty", False)),
            ):
                self._save_last_scan(self.estimates, tab=self._active_tab)
                self._snapshot_dirty = False
        except Exception:
            pass
        for window_attr in (
            "_settings_window",
            "_diagnostics_window",
            "_onboarding_window",
            "_setup_window",
            "_proxy_manager_window",
        ):
            win = getattr(self, window_attr, None)
            if win is not None:
                try:
                    win.destroy()
                except Exception:
                    pass
                setattr(self, window_attr, None)
        self._proxy_manager_dialog = None
        for aid in (
            getattr(self, "_queue_after_id", None),
            getattr(self, "_onboarding_after_id", None),
            getattr(self, "_setup_after_id", None),
            getattr(self, "_setup_cal_after_id", None),
            getattr(self, "_clip_after_id", None),
            getattr(self, "_warmer_after_id", None),
            getattr(self, "_rates_after_id", None),
            getattr(self, "_verify_after_id", None),
            getattr(self, "_whats_new_after_id", None),
            getattr(self, "_routes_after_id", None),
            getattr(self, "_auto_update_after_id", None),
            getattr(self, "_inventory_hover_after_id", None),
            getattr(self, "_inventory_idle_after_id", None),
            getattr(self, "_hotkey_actions_after_id", None),
            getattr(self, "_settings_discord_bridge_after_id", None),
        ):
            if aid:
                try:
                    self.root.after_cancel(aid)
                except Exception:
                    pass
        try:
            self._close_inventory_list()
        except Exception:
            pass
        try:
            inv_cal = getattr(self, "_inventory_cal_window", None)
            inv_cal_win = getattr(inv_cal, "win", None)
            if inv_cal_win is not None and inv_cal_win.winfo_exists():
                inv_cal_win.destroy()
        except Exception:
            pass
        try:
            if self._cal_window is not None and self._cal_window.win.winfo_exists():
                self._cal_window.win.destroy()
        except Exception:
            pass
        try:
            self.overlay.destroy()
        except Exception:
            pass
        try:
            inv_overlay = getattr(self, "inventory_overlay", None)
            if inv_overlay is not None:
                inv_overlay.destroy()
        except Exception:
            pass
        try:
            self.toast.hide()
        except Exception:
            pass
        try:
            self.market_store.close()
        except Exception:
            pass
        try:
            self.root.quit()
            self.root.destroy()
        except Exception:
            pass
        if force_exit:
            os._exit(0)

    def run(self) -> None:
        self.root.mainloop()
