"""Configuration management and Windows Startup toggle for WaystoneOracle V2."""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from typing import Any

RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_REG_VALUE = "WaystoneOracle"

DEFAULT_CONFIG: dict[str, Any] = {
    "account_name": "",
    "temp_tab_name": "~price 1 mirror",
    "league": "auto",
    "divine_to_chaos_ratio": 120.0,
    "user_agent": "WaystoneOracle/2.0.0 (contact: local-desktop-tool)",
    "clipboard_watcher_enabled": True,
    "start_with_windows": False,
    "background_anchor_warmer_enabled": True,
    "anchor_ttl_minutes": 60,
    "listing_ttl_minutes": 120,
    "warmer_interval_seconds": 300,  # 1 stale base anchor every 5 minutes max
    "max_auto_searches_per_scan": 6,
    "max_auto_live_per_scan": 3,
    "metadata_cache_hours": 24,
    "stash": {
        "grid_type": "24x24",
        "x": 16,
        "y": 160,
        "width": 632,
        "height": 632,
    },
    "thresholds": {
        "max_res_brick_max": -6,
        "tier_gray_max_chaos": 1.0,
        "tier_blue_max_chaos": 8.0,
        "tier_gold_min_chaos": 18.0,
        "min_distinct_sellers": 3,
        "anchor_mono_stats": {
            "monster_effectiveness": 45,
            "item_rarity": 55,
            "monster_rarity": 65,
            "pack_size": 35,
            "waystone_drop_chance": 140,
        },
        "floor_stats": {
            "item_rarity": 30,
            "pack_size": 20,
            "monster_rarity": 35,
            "monster_effectiveness": 25,
            "waystone_drop_chance": 80,
        },
        "peak_stats": {
            "monster_effectiveness": 50,
            "item_rarity": 60,
            "monster_rarity": 75,
            "pack_size": 40,
            "waystone_drop_chance": 150,
        },
        "t16_high_stats": {
            "monster_effectiveness": 35,
            "item_rarity": 45,
            "monster_rarity": 55,
            "pack_size": 30,
            "waystone_drop_chance": 120,
        },
    },
}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = copy.deepcopy(v)
    return merged


def load_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        save_config(path, DEFAULT_CONFIG)
        return copy.deepcopy(DEFAULT_CONFIG)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return copy.deepcopy(DEFAULT_CONFIG)
        return _deep_merge(DEFAULT_CONFIG, raw)
    except (OSError, ValueError):
        return copy.deepcopy(DEFAULT_CONFIG)


def save_config(path: Path, config: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(config, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def build_startup_command(app_dir: Path) -> str:
    """Build the command registered under HKCU Run for automatic minimized startup."""
    exe = app_dir / "WaystoneOracle.exe"
    if exe.exists():
        return f'"{exe}" --minimized'
    return f'"{sys.executable}" -m waystone_oracle.main --minimized'


def is_windows_startup_enabled() -> bool:
    """Return True if WaystoneOracle is currently registered in HKCU Run."""
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, RUN_REG_VALUE)
            return bool(val)
    except OSError:
        return False


def set_windows_startup(enabled: bool, app_dir: Path) -> tuple[bool, str]:
    """Enable or disable automatic minimized launch at Windows logon (HKCU Run, no admin needed)."""
    if sys.platform != "win32":
        return False, "Option réservée à Windows."
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                cmd = build_startup_command(app_dir)
                winreg.SetValueEx(key, RUN_REG_VALUE, 0, winreg.REG_SZ, cmd)
                return True, "Démarrage automatique activé (lancement réduit)."
            try:
                winreg.DeleteValue(key, RUN_REG_VALUE)
            except FileNotFoundError:
                pass
            return True, "Démarrage automatique désactivé."
    except OSError as exc:
        return False, f"Impossible de modifier le démarrage Windows : {exc}"
