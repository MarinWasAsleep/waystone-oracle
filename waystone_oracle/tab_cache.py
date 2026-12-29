"""Per-tab scan cache persisted separately from the global last_scan snapshot.

The cache keeps the latest estimates for every configured stash tab in
``cache/tabs_last_scan.json`` so switching tabs in the GUI immediately shows
that tab's last results (and age) without re-scanning.
"""

from __future__ import annotations

import json
import math
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from waystone_oracle.models import PriceEstimate
from waystone_oracle.scan_snapshot import _estimate_from_dict, _estimate_to_dict

TAB_CACHE_VERSION = 5


def _opt_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    num = float(value)
    if not math.isfinite(num):
        return None
    return num


def _clean_tab(tab: Any) -> str:
    return tab.strip() if isinstance(tab, str) else ""


def parse_tab_cache(raw: Any) -> dict[str, dict[str, Any]]:
    """Validate/deserialize a raw tabs cache payload into tab -> entry mapping."""
    if not isinstance(raw, dict):
        return {}
    version = raw.get("version")
    if isinstance(version, bool) or not isinstance(version, int):
        return {}
    if version != TAB_CACHE_VERSION:
        return {}
    tabs_raw = raw.get("tabs")
    if not isinstance(tabs_raw, dict):
        return {}

    out: dict[str, dict[str, Any]] = {}
    for raw_tab, raw_entry in tabs_raw.items():
        tab = _clean_tab(raw_tab)
        if not tab or not isinstance(raw_entry, dict):
            continue
        saved_at = _opt_float(raw_entry.get("saved_at"))
        if saved_at is None or saved_at < 0:
            saved_at = 0.0
        raw_estimates = raw_entry.get("estimates")
        if not isinstance(raw_estimates, list):
            continue
        estimates: list[PriceEstimate] = []
        for item in raw_estimates:
            if not isinstance(item, dict):
                continue
            try:
                estimates.append(_estimate_from_dict(item))
            except (KeyError, TypeError, ValueError):
                continue
        if not estimates:
            continue
        out[tab] = {"saved_at": saved_at, "estimates": estimates}
    return out


def load_tab_cache(path: Path) -> dict[str, dict[str, Any]]:
    """Read the per-tab cache; returns {} if missing, corrupt or wrong version."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    return parse_tab_cache(raw)


def _serialize_tab_cache(cache: Any) -> dict[str, Any] | None:
    if not isinstance(cache, dict):
        return None
    tabs_out: dict[str, dict[str, Any]] = {}
    for raw_tab, entry in cache.items():
        tab = _clean_tab(raw_tab)
        if not tab or not isinstance(entry, dict):
            continue
        estimates = entry.get("estimates")
        if not isinstance(estimates, list) or not estimates:
            continue
        saved_at = _opt_float(entry.get("saved_at"))
        if saved_at is None or saved_at < 0:
            saved_at = 0.0
        tabs_out[tab] = {
            "saved_at": float(saved_at),
            "estimates": [_estimate_to_dict(est) for est in estimates],
        }
    return {"version": TAB_CACHE_VERSION, "tabs": tabs_out}


def save_tab_cache(path: Path, cache: dict[str, dict[str, Any]]) -> bool:
    """Atomically persist the per-tab cache; returns True on success."""
    payload = _serialize_tab_cache(cache)
    if payload is None:
        return False
    tmp: Path | None = None
    try:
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


def get_cached_tab(
    cache: dict[str, dict[str, Any]], tab: str | None
) -> dict[str, Any] | None:
    """Look up a tab entry (exact name, then case-insensitive fallback)."""
    name = _clean_tab(tab)
    if not name or not isinstance(cache, dict):
        return None
    entry = cache.get(name)
    if isinstance(entry, dict):
        return entry
    lowered = name.lower()
    for key, value in cache.items():
        if isinstance(key, str) and key.strip().lower() == lowered and isinstance(value, dict):
            return value
    return None


def update_tab_cache(
    cache: dict[str, dict[str, Any]],
    tab: str,
    estimates: list[PriceEstimate],
    saved_at: float | None = None,
) -> dict[str, dict[str, Any]]:
    """Return a new cache with `tab` replaced (or removed when empty/no estimates)."""
    new_cache: dict[str, dict[str, Any]] = {}
    clean = _clean_tab(tab)
    if isinstance(cache, dict):
        for key, value in cache.items():
            if not isinstance(key, str) or not isinstance(value, dict):
                continue
            if clean and key.strip().lower() == clean.lower():
                continue
            new_cache[key] = value
    if not clean or not estimates:
        return new_cache
    ts = time.time() if saved_at is None else _opt_float(saved_at)
    if ts is None or ts < 0:
        ts = 0.0
    new_cache[clean] = {"saved_at": float(ts), "estimates": list(estimates)}
    return new_cache


def clear_tab_cache(path: Path) -> bool:
    """Delete the per-tab cache file; returns True if absent or removed."""
    try:
        Path(path).unlink(missing_ok=True)
        return True
    except OSError:
        return False
