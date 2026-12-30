"""Configuration management and Windows Startup toggle for WaystoneOracle V2."""

from __future__ import annotations

import copy
import json
import time
import logging
import math
import os
import sys
import threading
from pathlib import Path
from typing import Any

RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_REG_VALUE = "WaystoneOracle"
LINUX_AUTOSTART_FILENAME = "waystone-oracle.desktop"

DEFAULT_CONFIG: dict[str, Any] = {
    "account_name": "",
    "temp_tab_name": "~price 1 mirror",
    "stash_tabs": [],
    "league": "auto",
    "divine_to_chaos_ratio": 22.3,
    "exalted_to_chaos_ratio": 0.0556,
    "auto_currency_rates": True,
    "currency_rates_ttl_minutes": 30,
    "currency_rates_retry_minutes": 7,
    "display_currency": "auto",
    "user_agent": "WaystoneOracle/2.0.0 (contact: local-desktop-tool)",
    "clipboard_watcher_enabled": True,
    "start_with_windows": False,
    "background_anchor_warmer_enabled": True,
    "anchor_ttl_minutes": 60,
    "listing_ttl_minutes": 120,
    "warmer_interval_seconds": 120,  # ISP-only cache warm pass every 2 minutes
    "warmer_refresh_fraction": 0.5,
    "warmer_max_anchors_per_pass": 3,
    "warmer_site_refresh_per_pass": 2,
    "warmer_site_max_age_hours": 12,
    "warmer_use_isp_only": True,
    "max_auto_searches_per_scan": 12,
    "waystone_mod_count_filter": False,
    "inventory_live_initial_batch": 12,
    "inventory_live_followup_batch": 3,
    "inventory_live_followup_delay_seconds": 60,
    "live_quote_valid_hours": 6,
    "slow_verify_delay_seconds": 20,
    "exact_search_min_chaos": 10.0,
    "sell_threshold_chaos": 0.0,
    "max_auto_live_per_scan": 3,
    "live_check_fetch_ids": 10,
    "live_check_max_wait_seconds": 2.0,
    "live_check_allow_direct_fallback": True,
    "metadata_cache_hours": 24,
    "comparables_fetch_ids": 10,
    "onboarding_completed": False,
    "guide_onboarding_completed": False,
    "setup_wizard_completed": False,
    "check_updates_on_startup": True,
    "update_repo": "MarinWasAsleep/waystone-oracle",
    "stash_scan_min_tier": 15,
    "stash_scan_use_all_routes": True,
    "local_gold_max_lower_ratio": 4.0,
    "local_near_floor_max_chaos": 2.0,
    "discord_watch_enabled": False,
    "discord_watch_mode": "extension",
    "discord_bridge_port": 8766,
    "discord_channel_url": "https://discord.com/channels/645607528297922560/1491928227063529542",
    "discord_bot_token": "",
    "discord_min_maps_per_divine": 15.0,
    "discord_include_sold": False,
    "discord_require_non_corrupted": False,
    "discord_poll_interval_seconds": 15,
    "multi_ip_enabled": False,
    "multi_ip_sticky": True,
    "multi_ip_parallel": True,
    "max_route_rotations_per_request": 2,
    "sticky_max_wait_seconds": 1.5,
    "fallback_max_wait_seconds": 10.0,
    "global_min_spacing_seconds": 0.5,
    "stash_max_partition_searches": 150,
    "egress_routes": [],
    "stash": {
        "grid_type": "24x24",
        "x": 16,
        "y": 160,
        "width": 632,
        "height": 632,
    },
    "inventory_overlay": {
        "x": 0,
        "y": 0,
        "width": 0,
        "height": 0,
        "cols": 12,
        "rows": 5,
    },
    "toast_position": {"x": None, "y": None},
    "thresholds": {
        "max_res_brick_max": -6,
        "tier_gray_max_chaos": 1.0,
        "tier_blue_max_chaos": 10.0,
        "tier_gold_min_chaos": 20.0,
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


def _safe_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    return default


def _safe_float(
    value: Any,
    default: float,
    *,
    minimum: float | None = None,
    exclusive_min: bool = False,
) -> float:
    if isinstance(value, bool):
        return float(default)
    try:
        num = float(value)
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


def _safe_int(
    value: Any,
    default: int,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    if isinstance(value, bool):
        return int(default)
    try:
        num = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return int(default)
    if minimum is not None and num < minimum:
        return int(default)
    if maximum is not None and num > maximum:
        return int(default)
    return num


def _clamp_int(
    value: Any,
    default: int,
    *,
    minimum: int,
    maximum: int,
) -> int:
    """Coerce to int and clamp into [minimum, maximum]; invalid falls back to default."""
    if isinstance(value, bool):
        return int(default)
    try:
        num = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return int(default)
    return max(int(minimum), min(int(maximum), num))


def _clean_tab_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    tabs: list[str] = []
    seen: set[str] = set()
    for raw in value:
        if not isinstance(raw, str):
            continue
        name = raw.strip()
        if name and name.lower() not in seen:
            tabs.append(name)
            seen.add(name.lower())
    return tabs


def normalize_config(raw: Any) -> dict[str, Any]:
    """Deep-merge user config with defaults and coerce invalid values safely.

    Unknown keys are preserved (forward compatibility), while malformed values
    for known keys fall back to defaults instead of crashing the app.
    """
    if not isinstance(raw, dict):
        return copy.deepcopy(DEFAULT_CONFIG)
    merged = _deep_merge(DEFAULT_CONFIG, raw)
    cfg = merged

    cfg["account_name"] = raw.get("account_name") if isinstance(raw.get("account_name"), str) else ""
    cfg["temp_tab_name"] = (
        raw.get("temp_tab_name")
        if isinstance(raw.get("temp_tab_name"), str)
        else DEFAULT_CONFIG["temp_tab_name"]
    )
    cfg["stash_tabs"] = _clean_tab_list(cfg.get("stash_tabs"))
    league = cfg.get("league")
    cfg["league"] = league.strip() if isinstance(league, str) and league.strip() else "auto"

    cfg["divine_to_chaos_ratio"] = _safe_float(
        cfg.get("divine_to_chaos_ratio"),
        float(DEFAULT_CONFIG["divine_to_chaos_ratio"]),
        minimum=0.0,
        exclusive_min=True,
    )
    cfg["exalted_to_chaos_ratio"] = _safe_float(
        cfg.get("exalted_to_chaos_ratio"),
        float(DEFAULT_CONFIG["exalted_to_chaos_ratio"]),
        minimum=0.0,
        exclusive_min=True,
    )
    for key in (
        "auto_currency_rates",
        "clipboard_watcher_enabled",
        "start_with_windows",
        "background_anchor_warmer_enabled",
        "onboarding_completed",
        "guide_onboarding_completed",
        "setup_wizard_completed",
        "multi_ip_enabled",
        "multi_ip_sticky",
        "multi_ip_parallel",
        "live_check_allow_direct_fallback",
        "warmer_use_isp_only",
        "waystone_mod_count_filter",
        "discord_watch_enabled",
        "discord_include_sold",
        "discord_require_non_corrupted",
        "check_updates_on_startup",
        "stash_scan_use_all_routes",
    ):
        cfg[key] = _safe_bool(cfg.get(key), bool(DEFAULT_CONFIG[key]))
    raw_repo = cfg.get("update_repo")
    candidate_repo = raw_repo.strip() if isinstance(raw_repo, str) else ""
    valid_repo = False
    if candidate_repo and candidate_repo.count("/") == 1:
        owner, name = candidate_repo.split("/", 1)
        allowed_chars = set(
            "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-"
        )
        valid_repo = (
            bool(owner)
            and bool(name)
            and owner not in (".", "..")
            and name not in (".", "..")
            and ".." not in owner
            and ".." not in name
            and all(ch in allowed_chars for ch in owner + name)
        )
    cfg["update_repo"] = (
        candidate_repo if valid_repo else DEFAULT_CONFIG["update_repo"]
    )
    cfg["stash_scan_min_tier"] = _clamp_int(
        cfg.get("stash_scan_min_tier"),
        int(DEFAULT_CONFIG["stash_scan_min_tier"]),
        minimum=0,
        maximum=16,
    )
    cfg["local_gold_max_lower_ratio"] = _safe_float(
        cfg.get("local_gold_max_lower_ratio"),
        float(DEFAULT_CONFIG["local_gold_max_lower_ratio"]),
        minimum=1.0,
    )
    cfg["local_near_floor_max_chaos"] = _safe_float(
        cfg.get("local_near_floor_max_chaos"),
        float(DEFAULT_CONFIG["local_near_floor_max_chaos"]),
        minimum=0.0,
    )
    raw_discord_mode = cfg.get("discord_watch_mode")
    discord_mode = (
        raw_discord_mode.strip().lower()
        if isinstance(raw_discord_mode, str)
        else ""
    )
    cfg["discord_watch_mode"] = (
        discord_mode if discord_mode in ("extension", "bot") else "extension"
    )
    cfg["discord_bridge_port"] = _clamp_int(
        cfg.get("discord_bridge_port"),
        int(DEFAULT_CONFIG["discord_bridge_port"]),
        minimum=1024,
        maximum=65535,
    )
    raw_discord_channel = cfg.get("discord_channel_url")
    if isinstance(raw_discord_channel, str) and raw_discord_channel.strip():
        cfg["discord_channel_url"] = raw_discord_channel.strip()
    else:
        cfg["discord_channel_url"] = DEFAULT_CONFIG["discord_channel_url"]
    raw_discord_token = cfg.get("discord_bot_token")
    cfg["discord_bot_token"] = (
        raw_discord_token.strip() if isinstance(raw_discord_token, str) else ""
    )
    cfg["discord_min_maps_per_divine"] = _safe_float(
        cfg.get("discord_min_maps_per_divine"),
        float(DEFAULT_CONFIG["discord_min_maps_per_divine"]),
        minimum=0.0,
    )
    cfg["discord_poll_interval_seconds"] = _clamp_int(
        cfg.get("discord_poll_interval_seconds"),
        int(DEFAULT_CONFIG["discord_poll_interval_seconds"]),
        minimum=10,
        maximum=300,
    )

    display = str(cfg.get("display_currency", "auto")).strip().lower()
    cfg["display_currency"] = (
        display if display in ("auto", "chaos", "divine", "exalted") else "auto"
    )
    cfg["warmer_interval_seconds"] = _safe_int(
        cfg.get("warmer_interval_seconds"),
        int(DEFAULT_CONFIG["warmer_interval_seconds"]),
        minimum=60,
        maximum=86400,
    )
    refresh_fraction = _safe_float(
        cfg.get("warmer_refresh_fraction"),
        float(DEFAULT_CONFIG["warmer_refresh_fraction"]),
        minimum=0.0,
        exclusive_min=True,
    )
    if refresh_fraction > 1.0:
        refresh_fraction = float(DEFAULT_CONFIG["warmer_refresh_fraction"])
    cfg["warmer_refresh_fraction"] = refresh_fraction
    cfg["warmer_max_anchors_per_pass"] = _safe_int(
        cfg.get("warmer_max_anchors_per_pass"),
        int(DEFAULT_CONFIG["warmer_max_anchors_per_pass"]),
        minimum=1,
        maximum=50,
    )
    cfg["warmer_site_refresh_per_pass"] = _safe_int(
        cfg.get("warmer_site_refresh_per_pass"),
        int(DEFAULT_CONFIG["warmer_site_refresh_per_pass"]),
        minimum=0,
        maximum=50,
    )
    site_max_age = _safe_float(
        cfg.get("warmer_site_max_age_hours"),
        float(DEFAULT_CONFIG["warmer_site_max_age_hours"]),
        minimum=0.0,
        exclusive_min=True,
    )
    if site_max_age > 720.0:
        site_max_age = float(DEFAULT_CONFIG["warmer_site_max_age_hours"])
    cfg["warmer_site_max_age_hours"] = site_max_age
    cfg["max_auto_searches_per_scan"] = _safe_int(
        cfg.get("max_auto_searches_per_scan"),
        int(DEFAULT_CONFIG["max_auto_searches_per_scan"]),
        minimum=0,
        maximum=100,
    )
    cfg["inventory_live_initial_batch"] = _clamp_int(
        cfg.get("inventory_live_initial_batch"),
        int(DEFAULT_CONFIG["inventory_live_initial_batch"]),
        minimum=1,
        maximum=50,
    )
    cfg["inventory_live_followup_batch"] = _clamp_int(
        cfg.get("inventory_live_followup_batch"),
        int(DEFAULT_CONFIG["inventory_live_followup_batch"]),
        minimum=1,
        maximum=20,
    )
    cfg["inventory_live_followup_delay_seconds"] = _clamp_int(
        cfg.get("inventory_live_followup_delay_seconds"),
        int(DEFAULT_CONFIG["inventory_live_followup_delay_seconds"]),
        minimum=15,
        maximum=3600,
    )
    cfg["exact_search_min_chaos"] = _safe_float(
        cfg.get("exact_search_min_chaos"),
        float(DEFAULT_CONFIG["exact_search_min_chaos"]),
        minimum=0.0,
    )
    cfg["sell_threshold_chaos"] = _safe_float(
        cfg.get("sell_threshold_chaos"),
        float(DEFAULT_CONFIG["sell_threshold_chaos"]),
        minimum=0.0,
    )
    cfg["live_check_fetch_ids"] = _safe_int(
        cfg.get("live_check_fetch_ids"),
        int(DEFAULT_CONFIG["live_check_fetch_ids"]),
        minimum=1,
        maximum=100,
    )
    cfg["live_check_max_wait_seconds"] = _safe_float(
        cfg.get("live_check_max_wait_seconds"),
        float(DEFAULT_CONFIG["live_check_max_wait_seconds"]),
        minimum=0.0,
    )
    cfg["comparables_fetch_ids"] = _safe_int(
        cfg.get("comparables_fetch_ids"),
        int(DEFAULT_CONFIG["comparables_fetch_ids"]),
        minimum=1,
        maximum=100,
    )
    if not isinstance(cfg.get("user_agent"), str) or not cfg["user_agent"].strip():
        cfg["user_agent"] = DEFAULT_CONFIG["user_agent"]
    raw_routes = cfg.get("egress_routes")
    if isinstance(raw_routes, list):
        # Preserve existing route dicts (including proxy credentials) untouched.
        cfg["egress_routes"] = [
            copy.deepcopy(route) if isinstance(route, dict) else copy.deepcopy(route)
            for route in raw_routes
            if isinstance(route, (dict, str))
        ]
    else:
        cfg["egress_routes"] = []

    stash = cfg.get("stash") if isinstance(cfg.get("stash"), dict) else {}
    default_stash = DEFAULT_CONFIG["stash"]
    grid = str(stash.get("grid_type", default_stash["grid_type"])).strip()
    stash["grid_type"] = grid if grid in ("12x12", "24x24") else default_stash["grid_type"]
    # Negative coordinates are valid on monitors left of / above the primary.
    for key in ("x", "y"):
        stash[key] = _safe_int(stash.get(key), int(default_stash[key]))
    for key in ("width", "height"):
        stash[key] = _safe_int(stash.get(key), int(default_stash[key]), minimum=80)
    cfg["stash"] = stash

    inventory_overlay = (
        cfg.get("inventory_overlay")
        if isinstance(cfg.get("inventory_overlay"), dict)
        else {}
    )
    default_inv = DEFAULT_CONFIG["inventory_overlay"]
    for key in ("x", "y"):
        inventory_overlay[key] = _safe_int(
            inventory_overlay.get(key), int(default_inv[key])
        )
    for key in ("width", "height"):
        inventory_overlay[key] = _safe_int(
            inventory_overlay.get(key), int(default_inv[key]), minimum=0
        )
    inventory_overlay["cols"] = _safe_int(
        inventory_overlay.get("cols"), int(default_inv["cols"]), minimum=1, maximum=24
    )
    inventory_overlay["rows"] = _safe_int(
        inventory_overlay.get("rows"), int(default_inv["rows"]), minimum=1, maximum=24
    )
    cfg["inventory_overlay"] = inventory_overlay

    raw_toast_pos = cfg.get("toast_position")
    toast_pos: dict[str, int | None] = {"x": None, "y": None}
    if isinstance(raw_toast_pos, dict):
        pos_x = raw_toast_pos.get("x")
        pos_y = raw_toast_pos.get("y")
        if (
            not isinstance(pos_x, bool)
            and not isinstance(pos_y, bool)
            and isinstance(pos_x, int)
            and isinstance(pos_y, int)
        ):
            toast_pos = {"x": int(pos_x), "y": int(pos_y)}
    cfg["toast_position"] = toast_pos

    thresholds = cfg.get("thresholds") if isinstance(cfg.get("thresholds"), dict) else None
    if thresholds is None:
        cfg["thresholds"] = copy.deepcopy(DEFAULT_CONFIG["thresholds"])
    else:
        default_th = DEFAULT_CONFIG["thresholds"]
        for stat_key in ("anchor_mono_stats", "floor_stats", "peak_stats", "t16_high_stats"):
            if not isinstance(thresholds.get(stat_key), dict):
                thresholds[stat_key] = copy.deepcopy(default_th[stat_key])
        thresholds["max_res_brick_max"] = _safe_int(
            thresholds.get("max_res_brick_max"),
            int(default_th["max_res_brick_max"]),
            maximum=0,
        )
        thresholds["tier_gray_max_chaos"] = _safe_float(
            thresholds.get("tier_gray_max_chaos"),
            float(default_th["tier_gray_max_chaos"]),
            minimum=0.0,
        )
        thresholds["tier_blue_max_chaos"] = _safe_float(
            thresholds.get("tier_blue_max_chaos"),
            float(default_th["tier_blue_max_chaos"]),
            minimum=0.0,
        )
        thresholds["tier_gold_min_chaos"] = _safe_float(
            thresholds.get("tier_gold_min_chaos"),
            float(default_th["tier_gold_min_chaos"]),
            minimum=0.0,
        )
        thresholds["min_distinct_sellers"] = _safe_int(
            thresholds.get("min_distinct_sellers"),
            int(default_th["min_distinct_sellers"]),
            minimum=1,
        )
    return cfg


def load_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        save_config(path, DEFAULT_CONFIG)
        return copy.deepcopy(DEFAULT_CONFIG)
    try:
        # utf-8-sig: Notepad / PowerShell 5.1 prepend a BOM.
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        return normalize_config(raw)
    except OSError:
        return copy.deepcopy(DEFAULT_CONFIG)
    except ValueError as exc:
        # Keep a copy before any later save_config overwrites the user's file.
        backup = path.with_name(f"{path.name}.broken-{int(time.time())}")
        try:
            backup.write_bytes(path.read_bytes())
        except OSError:
            backup = None
        logging.getLogger(__name__).warning(
            "Configuration illisible (%s) : valeurs par défaut utilisées, copie : %s",
            type(exc).__name__,
            backup,
        )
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


def linux_autostart_dir() -> Path:
    """Retourne le répertoire XDG autostart de l'utilisateur courant."""
    xdg_config_home = os.environ.get("XDG_CONFIG_HOME", "")
    if isinstance(xdg_config_home, str) and xdg_config_home.strip():
        return Path(xdg_config_home.strip()) / "autostart"
    return Path.home() / ".config" / "autostart"


def linux_autostart_path() -> Path:
    """Chemin du fichier .desktop de démarrage automatique sous Linux."""
    return linux_autostart_dir() / LINUX_AUTOSTART_FILENAME


def _escape_desktop_exec_arg(arg: str) -> str:
    """Échappe un argument Exec selon la spécification freedesktop Desktop Entry.

    Chaque argument est entouré de guillemets doubles ; les caractères
    ``\\``, ``"``, `` ` `` et ``$`` sont échappés par un antislash.
    """
    escaped = (
        str(arg)
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("`", "\\`")
        .replace("$", "\\$")
    )
    return f'"{escaped}"'


def build_linux_autostart_entry(app_dir: Path) -> str:
    """Construit le contenu du fichier .desktop de démarrage automatique Linux."""
    python_exe = sys.executable or "python3"
    exec_line = " ".join(
        _escape_desktop_exec_arg(arg)
        for arg in (python_exe, "-m", "waystone_oracle.main", "--minimized")
    )
    path_value = str(Path(app_dir))
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=WaystoneOracle\n"
        "Comment=Assistant de pricing et tri des Waystones (PoE 2)\n"
        f"Exec={exec_line}\n"
        f"Path={path_value}\n"
        "Terminal=false\n"
        "X-GNOME-Autostart-enabled=true\n"
    )


def is_windows_startup_enabled() -> bool:
    """Return True if WaystoneOracle is currently registered for autostart.

    Windows: HKCU Run registry value. Linux: XDG autostart .desktop entry.
    """
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_READ) as key:
                val, _ = winreg.QueryValueEx(key, RUN_REG_VALUE)
                return bool(val)
        except OSError:
            return False
    if sys.platform.startswith("linux"):
        path = linux_autostart_path()
        try:
            if not path.is_file():
                return False
            content = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return False
        return "waystone_oracle.main" in content
    return False


def set_windows_startup(enabled: bool, app_dir: Path) -> tuple[bool, str]:
    """Enable or disable automatic minimized launch at Windows logon or Linux session start."""
    if sys.platform == "win32":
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

    if not sys.platform.startswith("linux"):
        return False, "Option réservée à Windows ou Linux."

    path = linux_autostart_path()
    try:
        if enabled:
            path.parent.mkdir(parents=True, exist_ok=True)
            content = build_linux_autostart_entry(app_dir)
            tmp = path.with_name(
                f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
            )
            try:
                tmp.write_text(content, encoding="utf-8")
                try:
                    os.chmod(tmp, 0o644)
                except OSError:
                    pass
                os.replace(tmp, path)
            except BaseException:
                try:
                    tmp.unlink()
                except OSError:
                    pass
                raise
            try:
                os.chmod(path, 0o644)
            except OSError:
                pass
            return True, "Démarrage automatique activé (lancement réduit)."
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return True, "Démarrage automatique désactivé."
    except OSError as exc:
        return False, f"Impossible de modifier le démarrage automatique Linux : {exc}"
