"""Pure helper tests for the remaining UI features (no Tk mainloop / network)."""

from __future__ import annotations

import json
import queue
import re
from pathlib import Path
from typing import Any

import pytest

from waystone_oracle.config import (
    DEFAULT_CONFIG,
    load_config,
    normalize_config,
    save_config,
)
from waystone_oracle.gui import (
    CLIPBOARD_FIRST_POLL_MS,
    CLIPBOARD_POLL_INTERVAL_MS,
    ONBOARDING_DELAY_MS,
    UI_QUEUE_POLL_MS,
    ProxyManagerDialog,
    WaystoneOracleApp,
    append_clipboard_history,
    autosave_feedback_text,
    clipboard_result_is_current,
    configured_tabs_from_config,
    estimate_sell_value_chaos,
    filter_estimates_by_sell_threshold,
    filter_indices_by_sell_threshold,
    format_clipboard_history_entry,
    format_proxy_parse_errors,
    format_proxy_parse_feedback,
    format_totals_label,
    parse_float_setting,
    parse_int_setting,
    parse_warmer_interval_seconds,
    plan_proxy_add,
    proxy_route_rows,
    route_row_details,
    sell_threshold_label,
    sell_threshold_value,
    should_show_onboarding,
    sort_and_filter_indices,
    summarize_estimates,
    summarize_routes_health,
)
from waystone_oracle import proxy_setup
from waystone_oracle.hotkey import CtrlCGate
from waystone_oracle.models import (
    BucketKey,
    ComparableListing,
    PriceEstimate,
    PriceTier,
    WaystoneItem,
    WaystoneStats,
)
from waystone_oracle.tab_cache import (
    TAB_CACHE_VERSION,
    clear_tab_cache,
    get_cached_tab,
    load_tab_cache,
    parse_tab_cache,
    save_tab_cache,
    update_tab_cache,
)
from waystone_oracle.scan_snapshot import (
    SNAPSHOT_VERSION,
    load_scan_snapshot,
    save_scan_snapshot,
)
from waystone_oracle.trade_client import Trade2ApiError


def _make_est(
    *,
    tier: int = 15,
    price_tier: PriceTier = PriceTier.BLUE,
    currency: str = "chaos",
    quick: float | None = 5.0,
    market: float | None = 8.0,
    x: int | None = 0,
    y: int | None = 0,
    item_id: str | None = None,
    unverified: bool = False,
    lower: float | None = None,
    upper: float | None = None,
) -> PriceEstimate:
    item = WaystoneItem(
        name="Waystone",
        base_type=f"Waystone (Tier {tier})",
        tier=tier,
        corrupted=True,
        revives=0,
        stats=WaystoneStats(monster_effectiveness=40),
        x=x,
        y=y,
        item_id=item_id,
    )
    return PriceEstimate(
        item=item,
        price_tier=price_tier,
        currency=currency,
        quick_sell=quick,
        market_price=market,
        distinct_sellers=3,
        trade_url="",
        reason="test",
        unverified=unverified,
        lower_bound_c=lower,
        upper_bound_c=upper,
    )


def _make_comp(listing_id: str, amount: float) -> ComparableListing:
    return ComparableListing(
        listing_id=listing_id,
        account_name=f"Seller-{listing_id}",
        price_amount=amount,
        price_currency="chaos",
        indexed="2026-01-01T00:00:00Z",
        tier=15,
        revives=0,
        stats=WaystoneStats(monster_effectiveness=40),
        has_major_brick=False,
        brick_mods=["brick mod"],
        price_chaos=amount,
    )


_RUNTIME_CONFIG_BOOL_FLAGS = (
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
)


def _assert_runtime_config_file_is_compatible(path: Path) -> dict[str, Any]:
    """Validate the local runtime config without pinning user-mutable values."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    normalized = normalize_config(raw)
    assert isinstance(normalized, dict)

    stash = raw["stash"]
    assert isinstance(stash, dict)
    assert stash.get("grid_type") in ("12x12", "24x24")
    for key in ("x", "y", "width", "height"):
        assert type(stash.get(key)) is int
    assert isinstance(raw["thresholds"], dict)
    assert isinstance(raw["egress_routes"], list)
    assert isinstance(raw["inventory_overlay"], dict)
    assert "toast_position" in raw
    raw_toast = raw["toast_position"]
    assert raw_toast is None or isinstance(raw_toast, dict)
    for flag in _RUNTIME_CONFIG_BOOL_FLAGS:
        assert type(raw[flag]) is bool

    normalized_stash = normalized["stash"]
    assert isinstance(normalized_stash, dict)
    assert normalized_stash["grid_type"] in ("12x12", "24x24")
    for key in ("x", "y", "width", "height"):
        assert type(normalized_stash[key]) is int
    assert isinstance(normalized["thresholds"], dict)
    assert isinstance(normalized["egress_routes"], list)
    assert isinstance(normalized["inventory_overlay"], dict)
    normalized_toast = normalized["toast_position"]
    assert isinstance(normalized_toast, dict)
    for coord in ("x", "y"):
        assert (
            normalized_toast[coord] is None
            or type(normalized_toast[coord]) is int
        )
    for flag in _RUNTIME_CONFIG_BOOL_FLAGS:
        assert type(normalized[flag]) is bool
    assert normalized["display_currency"] in ("auto", "chaos", "divine", "exalted")
    assert isinstance(normalized["account_name"], str)

    # Normalization must preserve existing user data, not force defaults.
    assert normalized["egress_routes"] == raw["egress_routes"]
    assert normalized["thresholds"] == raw["thresholds"]
    assert normalized["inventory_overlay"] == raw["inventory_overlay"]
    assert normalized["stash"] == raw["stash"]
    if isinstance(raw.get("account_name"), str):
        assert normalized["account_name"] == raw["account_name"]
    if isinstance(raw.get("temp_tab_name"), str):
        assert normalized["temp_tab_name"] == raw["temp_tab_name"]
    return normalized


def test_config_defaults_align_thresholds_and_new_keys() -> None:
    assert DEFAULT_CONFIG["max_auto_searches_per_scan"] == 12
    assert DEFAULT_CONFIG["exact_search_min_chaos"] == 10.0
    assert DEFAULT_CONFIG["sell_threshold_chaos"] == 0.0
    assert DEFAULT_CONFIG["divine_to_chaos_ratio"] == 22.3
    assert DEFAULT_CONFIG["exalted_to_chaos_ratio"] == 0.0556
    assert DEFAULT_CONFIG["live_check_fetch_ids"] == 10
    assert DEFAULT_CONFIG["live_check_max_wait_seconds"] == 2.0
    assert DEFAULT_CONFIG["live_check_allow_direct_fallback"] is True
    assert DEFAULT_CONFIG["comparables_fetch_ids"] == 10
    assert DEFAULT_CONFIG["warmer_interval_seconds"] == 120
    assert DEFAULT_CONFIG["warmer_refresh_fraction"] == 0.5
    assert DEFAULT_CONFIG["warmer_max_anchors_per_pass"] == 3
    assert DEFAULT_CONFIG["warmer_site_refresh_per_pass"] == 2
    assert DEFAULT_CONFIG["warmer_site_max_age_hours"] == 12
    assert DEFAULT_CONFIG["warmer_use_isp_only"] is True
    thresholds = DEFAULT_CONFIG["thresholds"]
    assert thresholds["tier_gray_max_chaos"] == 1.0
    assert thresholds["tier_blue_max_chaos"] == 10.0
    assert thresholds["tier_gold_min_chaos"] == 20.0


def test_normalize_config_validates_invalid_values_and_keeps_unknown_keys() -> None:
    raw = {
        "account_name": 123,
        "temp_tab_name": None,
        "stash_tabs": [" Tab A ", "tab a", "", 5, "Tab B"],
        "league": "  ",
        "divine_to_chaos_ratio": -4,
        "exalted_to_chaos_ratio": "nan",
        "display_currency": "gold",
        "clipboard_watcher_enabled": "yes",
        "background_anchor_warmer_enabled": 1,
        "warmer_interval_seconds": 5,
        "max_auto_searches_per_scan": -2,
        "exact_search_min_chaos": "bad",
        "sell_threshold_chaos": -1,
        "user_agent": "",
        "egress_routes": "not-a-list",
        "stash": {"grid_type": "99x99", "x": -3, "y": "bad", "width": 10, "height": 500},
        "thresholds": {"tier_gray_max_chaos": -1, "min_distinct_sellers": 0},
        "live_check_fetch_ids": 0,
        "live_check_max_wait_seconds": "bad",
        "live_check_allow_direct_fallback": "yes",
        "comparables_fetch_ids": 0,
        "warmer_refresh_fraction": 2.0,
        "warmer_max_anchors_per_pass": 0,
        "warmer_site_refresh_per_pass": -3,
        "warmer_site_max_age_hours": "nan",
        "warmer_use_isp_only": "yes",
        "custom_future_key": {"keep": True},
    }
    cfg = normalize_config(raw)
    assert cfg["account_name"] == ""
    assert cfg["temp_tab_name"] == DEFAULT_CONFIG["temp_tab_name"]
    assert cfg["stash_tabs"] == ["Tab A", "Tab B"]
    assert cfg["league"] == "auto"
    assert cfg["divine_to_chaos_ratio"] == 22.3
    assert cfg["exalted_to_chaos_ratio"] == 0.0556
    assert cfg["display_currency"] == "auto"
    assert cfg["clipboard_watcher_enabled"] is True
    assert cfg["background_anchor_warmer_enabled"] is True
    assert cfg["warmer_interval_seconds"] == 120
    assert cfg["warmer_refresh_fraction"] == 0.5
    assert cfg["warmer_max_anchors_per_pass"] == 3
    assert cfg["warmer_site_refresh_per_pass"] == 2
    assert cfg["warmer_site_max_age_hours"] == 12.0
    assert cfg["warmer_use_isp_only"] is True
    assert cfg["max_auto_searches_per_scan"] == 12
    assert cfg["exact_search_min_chaos"] == 10.0
    assert cfg["sell_threshold_chaos"] == 0.0
    assert cfg["user_agent"] == DEFAULT_CONFIG["user_agent"]
    assert cfg["egress_routes"] == []
    assert cfg["stash"]["grid_type"] == "24x24"
    assert cfg["stash"]["x"] == -3  # monitor left of the primary one
    assert cfg["stash"]["y"] == 160
    assert cfg["stash"]["width"] == DEFAULT_CONFIG["stash"]["width"]
    assert cfg["stash"]["height"] == 500
    assert cfg["thresholds"]["tier_gray_max_chaos"] == 1.0
    assert cfg["thresholds"]["min_distinct_sellers"] == 3
    assert cfg["live_check_fetch_ids"] == 10
    assert cfg["live_check_max_wait_seconds"] == 2.0
    assert cfg["live_check_allow_direct_fallback"] is True
    assert cfg["comparables_fetch_ids"] == 10
    assert cfg["custom_future_key"] == {"keep": True}

    # Valid overrides are preserved.
    valid = normalize_config(
        {
            "account_name": "Test#1",
            "display_currency": "Chaos",
            "sell_threshold_chaos": 10,
            "exact_search_min_chaos": 2.5,
            "stash": {"grid_type": "12x12"},
            "thresholds": {"tier_gold_min_chaos": 25.0},
            "live_check_fetch_ids": 15,
            "live_check_max_wait_seconds": 2.5,
            "live_check_allow_direct_fallback": False,
            "comparables_fetch_ids": 25,
            "warmer_interval_seconds": 180,
            "warmer_refresh_fraction": 0.75,
            "warmer_max_anchors_per_pass": 5,
            "warmer_site_refresh_per_pass": 4,
            "warmer_site_max_age_hours": 24,
            "warmer_use_isp_only": False,
        }
    )
    assert valid["account_name"] == "Test#1"
    assert valid["display_currency"] == "chaos"
    assert valid["sell_threshold_chaos"] == 10.0
    assert valid["exact_search_min_chaos"] == 2.5
    assert valid["live_check_fetch_ids"] == 15
    assert valid["live_check_max_wait_seconds"] == 2.5
    assert valid["live_check_allow_direct_fallback"] is False
    assert valid["comparables_fetch_ids"] == 25
    assert valid["warmer_interval_seconds"] == 180
    assert valid["warmer_refresh_fraction"] == 0.75
    assert valid["warmer_max_anchors_per_pass"] == 5
    assert valid["warmer_site_refresh_per_pass"] == 4
    assert valid["warmer_site_max_age_hours"] == 24.0
    assert valid["warmer_use_isp_only"] is False
    assert valid["stash"]["grid_type"] == "12x12"
    # Deep merge keeps other stash/default threshold values.
    assert valid["stash"]["width"] == DEFAULT_CONFIG["stash"]["width"]
    assert valid["thresholds"]["tier_gold_min_chaos"] == 25.0
    assert valid["thresholds"]["tier_gray_max_chaos"] == 1.0


def test_load_config_handles_corrupt_and_roundtrips(tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text("{not valid json", encoding="utf-8")
    loaded = load_config(bad)
    assert loaded["exact_search_min_chaos"] == 10.0
    assert loaded["sell_threshold_chaos"] == 0.0

    not_object = tmp_path / "list.json"
    not_object.write_text("[1, 2, 3]", encoding="utf-8")
    assert load_config(not_object)["league"] == "auto"

    missing = tmp_path / "fresh.json"
    created = load_config(missing)
    assert missing.exists()
    assert created["divine_to_chaos_ratio"] == 22.3

    custom = tmp_path / "custom.json"
    cfg = normalize_config(DEFAULT_CONFIG)
    cfg["sell_threshold_chaos"] = 20.0
    cfg["exact_search_min_chaos"] = 7.5
    cfg["stash_tabs"] = ["Alpha"]
    save_config(custom, cfg)
    reloaded = load_config(custom)
    assert reloaded["sell_threshold_chaos"] == 20.0
    assert reloaded["exact_search_min_chaos"] == 7.5
    assert reloaded["stash_tabs"] == ["Alpha"]


def test_config_files_keep_existing_values_and_add_live_check_defaults() -> None:
    project = Path(__file__).resolve().parents[1]
    example_path = project / "config.example.json"
    assert example_path.exists()
    raw = json.loads(example_path.read_text(encoding="utf-8"))
    assert raw["live_check_fetch_ids"] == 10
    assert raw["live_check_max_wait_seconds"] == 2.0
    assert raw["live_check_allow_direct_fallback"] is True
    assert raw["max_auto_searches_per_scan"] == 12
    assert raw["comparables_fetch_ids"] == 10
    assert raw["warmer_interval_seconds"] == 120
    assert raw["warmer_refresh_fraction"] == 0.5
    assert raw["warmer_max_anchors_per_pass"] == 3
    assert raw["warmer_site_refresh_per_pass"] == 2
    assert raw["warmer_site_max_age_hours"] == 12
    assert raw["warmer_use_isp_only"] is True
    assert isinstance(raw["stash_tabs"], list)
    assert isinstance(raw["thresholds"], dict)
    live_path = project / "config.json"
    if live_path.exists():
        _assert_runtime_config_file_is_compatible(live_path)


def test_configured_tabs_do_not_resurrect_cleared_legacy_tab() -> None:
    assert configured_tabs_from_config(
        {"stash_tabs": [], "temp_tab_name": "~price 1 mirror"}
    ) == ["~price 1 mirror"]
    assert configured_tabs_from_config(
        {"stash_tabs": [], "temp_tab_name": ""}
    ) == []
    assert configured_tabs_from_config(
        {"stash_tabs": ["A", "a", " B "], "temp_tab_name": "Legacy"}
    ) == ["A", "B"]


def test_tab_cache_roundtrip_update_and_clear(tmp_path: Path) -> None:
    path = tmp_path / "cache" / "tabs_last_scan.json"
    est_a = _make_est(item_id="a1", market=12.0, x=1, y=2)
    est_b = _make_est(item_id="b1", market=25.0, price_tier=PriceTier.GOLD, x=3, y=4)
    cache: dict[str, dict[str, Any]] = {}
    cache = update_tab_cache(cache, "Tab A", [est_a], saved_at=1000.5)
    cache = update_tab_cache(cache, "Tab B", [est_b], saved_at=2000.0)
    assert save_tab_cache(path, cache) is True
    assert path.exists()

    loaded = load_tab_cache(path)
    assert set(loaded) == {"Tab A", "Tab B"}
    assert loaded["Tab A"]["saved_at"] == 1000.5
    assert len(loaded["Tab A"]["estimates"]) == 1
    restored = loaded["Tab A"]["estimates"][0]
    assert restored.item.item_id == "a1"
    assert restored.item.x == 1 and restored.item.y == 2
    assert restored.market_price == 12.0
    assert loaded["Tab B"]["estimates"][0].price_tier == PriceTier.GOLD

    # Case-insensitive lookup and replacement (no duplicate tab entry).
    assert get_cached_tab(loaded, "tab a") is not None
    replaced = update_tab_cache(loaded, "tab a", [est_b], saved_at=3000.0)
    assert set(replaced) == {"tab a", "Tab B"}
    assert replaced["tab a"]["estimates"][0].item.item_id == "b1"

    # Empty estimates remove the tab entry.
    removed = update_tab_cache(replaced, "TAB A", [])
    assert "tab a" not in {k.lower() for k in removed}
    assert save_tab_cache(path, removed) is True
    assert "Tab A" not in load_tab_cache(path)

    assert clear_tab_cache(path) is True
    assert not path.exists()
    assert load_tab_cache(path) == {}


def test_tab_cache_validation_rejects_malformed_data(tmp_path: Path) -> None:
    assert TAB_CACHE_VERSION == 5
    assert parse_tab_cache(None) == {}
    assert parse_tab_cache({"version": 999, "tabs": {}}) == {}
    assert parse_tab_cache({"version": 1, "tabs": {}}) == {}  # old v1 cache rejected
    assert parse_tab_cache({"version": 2, "tabs": {}}) == {}  # old v2 cache rejected
    assert parse_tab_cache({"version": 3, "tabs": {}}) == {}  # old v3 cache rejected
    assert parse_tab_cache({"version": 4, "tabs": {}}) == {}  # old v4 cache rejected
    assert parse_tab_cache({"version": True, "tabs": {}}) == {}
    assert parse_tab_cache({"version": TAB_CACHE_VERSION, "tabs": []}) == {}

    raw = {
        "version": TAB_CACHE_VERSION,
        "tabs": {
            "": {"saved_at": 1, "estimates": []},
            "BadList": "not-a-dict",
            "Empty": {"saved_at": 1, "estimates": []},
            "Mixed": {
                "saved_at": "bad",
                "estimates": [
                    "junk",
                    {"item": {}},
                    {
                        "item": {
                            "name": "W",
                            "base_type": "Waystone (Tier 15)",
                            "tier": 15,
                            "stats": {"monster_effectiveness": 40},
                            "x": 2,
                            "y": 3,
                        },
                        "price_tier": "BLUE",
                        "currency": "chaos",
                        "market_price": 8.0,
                        "quick_sell": 5.0,
                    },
                ],
            },
        },
    }
    parsed = parse_tab_cache(raw)
    assert list(parsed) == ["Mixed"]
    assert parsed["Mixed"]["saved_at"] == 0.0
    assert len(parsed["Mixed"]["estimates"]) == 1
    assert parsed["Mixed"]["estimates"][0].item.x == 2

    path = tmp_path / "tabs.json"
    path.write_text("{broken", encoding="utf-8")
    assert load_tab_cache(path) == {}
    path.write_text(json.dumps({"version": 0, "tabs": {}}), encoding="utf-8")
    assert load_tab_cache(path) == {}
    path.write_text(json.dumps({"version": 1, "tabs": {}}), encoding="utf-8")
    assert load_tab_cache(path) == {}
    path.write_text(json.dumps({"version": 2, "tabs": {}}), encoding="utf-8")
    assert load_tab_cache(path) == {}
    path.write_text(json.dumps({"version": 3, "tabs": {}}), encoding="utf-8")
    assert load_tab_cache(path) == {}
    path.write_text(json.dumps({"version": 4, "tabs": {}}), encoding="utf-8")
    assert load_tab_cache(path) == {}


def test_tab_cache_roundtrips_unknown_tier(tmp_path: Path) -> None:
    path = tmp_path / "tabs_last_scan.json"
    unknown = _make_est(
        price_tier=PriceTier.UNKNOWN,
        quick=None,
        market=None,
        lower=2.0,
        upper=30.0,
        unverified=True,
        item_id="unk1",
    )
    cache = update_tab_cache({}, "Tab U", [unknown], saved_at=1234.0)
    assert save_tab_cache(path, cache) is True
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["version"] == 5
    loaded = load_tab_cache(path)
    est = loaded["Tab U"]["estimates"][0]
    assert est.price_tier == PriceTier.UNKNOWN
    assert est.display_price("chaos") == "?"
    assert est.lower_bound_c == 2.0 and est.upper_bound_c == 30.0
    assert est.unverified is True


def test_scan_snapshot_v6_rejects_v5_and_roundtrips_unknown(tmp_path: Path) -> None:
    assert SNAPSHOT_VERSION == 6
    path = tmp_path / "last_scan.json"
    unknown = _make_est(
        price_tier=PriceTier.UNKNOWN,
        quick=None,
        market=None,
        lower=2.0,
        upper=30.0,
        unverified=True,
        item_id="unk1",
    )
    assert save_scan_snapshot(path, [unknown], tab="Tab U", account="Exile#1")
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["version"] == 6
    assert raw["estimates"][0]["price_tier"] == "UNKNOWN"
    loaded = load_scan_snapshot(path)
    assert loaded is not None
    est = loaded["estimates"][0]
    assert est.price_tier == PriceTier.UNKNOWN
    assert est.display_price("chaos") == "?"
    assert est.upper_bound_c == 30.0

    old_v5 = tmp_path / "v5.json"
    raw_v5 = json.loads(path.read_text(encoding="utf-8"))
    raw_v5["version"] = 5
    old_v5.write_text(json.dumps(raw_v5), encoding="utf-8")
    assert load_scan_snapshot(old_v5) is None

    old_v4 = tmp_path / "v4.json"
    raw_v4 = json.loads(path.read_text(encoding="utf-8"))
    raw_v4["version"] = 4
    old_v4.write_text(json.dumps(raw_v4), encoding="utf-8")
    assert load_scan_snapshot(old_v4) is None

    old_v3 = tmp_path / "v3.json"
    raw_v3 = json.loads(path.read_text(encoding="utf-8"))
    raw_v3["version"] = 3
    old_v3.write_text(json.dumps(raw_v3), encoding="utf-8")
    assert load_scan_snapshot(old_v3) is None

    old_v2 = tmp_path / "v2.json"
    raw_v2 = json.loads(path.read_text(encoding="utf-8"))
    raw_v2["version"] = 2
    old_v2.write_text(json.dumps(raw_v2), encoding="utf-8")
    assert load_scan_snapshot(old_v2) is None


def test_scan_snapshot_rarity_roundtrip_and_legacy_default(tmp_path: Path) -> None:
    path = tmp_path / "last_scan.json"
    est = _make_est(price_tier=PriceTier.BLUE, item_id="r1")
    est.item.rarity = "magic"
    site_bucket = BucketKey(
        tier=15,
        corrupted=True,
        revives_zero=False,
        top_stats=(("item_rarity", 24), ("monster_rarity", 41)),
        exclude_bricks=False,
        currency="any",
        league="Standard",
        status="site",
        rarity="rare",
    )
    est.bucket_key = site_bucket
    assert save_scan_snapshot(path, [est])
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["estimates"][0]["item"]["rarity"] == "magic"
    assert raw["estimates"][0]["bucket_key"]["rarity"] == "rare"
    loaded = load_scan_snapshot(path)
    assert loaded is not None
    assert loaded["estimates"][0].item.rarity == "magic"
    assert loaded["estimates"][0].bucket_key == site_bucket

    # Legacy snapshot without a rarity key loads as rare.
    entry = raw["estimates"][0]
    entry["item"].pop("rarity", None)
    legacy = tmp_path / "legacy.json"
    legacy.write_text(json.dumps(raw), encoding="utf-8")
    loaded_legacy = load_scan_snapshot(legacy)
    assert loaded_legacy is not None
    assert loaded_legacy["estimates"][0].item.rarity == "rare"

    # Unknown/garbage rarity falls back to rare.
    entry["item"]["rarity"] = "bogus"
    bogus = tmp_path / "bogus.json"
    bogus.write_text(json.dumps(raw), encoding="utf-8")
    loaded_bogus = load_scan_snapshot(bogus)
    assert loaded_bogus is not None
    assert loaded_bogus["estimates"][0].item.rarity == "rare"


def test_scan_snapshot_roundtrips_trust_fields_and_live_results(
    tmp_path: Path,
) -> None:
    path = tmp_path / "last_scan.json"
    est = _make_est(
        tier=15,
        price_tier=PriceTier.GREEN,
        market=12.0,
        quick=10.0,
        unverified=True,
        item_id="trust1",
    )
    est.confidence_level = "À confirmer"
    est.price_range_low_c = 6.0
    est.price_range_high_c = 12.5
    est.explanation = ["Annonce la moins chère : 6c", "3 vendeurs distincts"]
    est.item.modifier_count = 5
    est.live_results = [_make_comp(f"l{i}", float(i)) for i in range(1, 9)]

    assert save_scan_snapshot(path, [est], tab="Tab T", account="Exile#1")
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["version"] == 6
    raw_entry = raw["estimates"][0]
    assert raw_entry["confidence_level"] == "À confirmer"
    assert raw_entry["price_range_low_c"] == 6.0
    assert raw_entry["price_range_high_c"] == 12.5
    assert raw_entry["explanation"] == [
        "Annonce la moins chère : 6c",
        "3 vendeurs distincts",
    ]
    assert raw_entry["item"]["modifier_count"] == 5
    assert len(raw_entry["live_results"]) == 7
    assert raw_entry["live_results"][0]["listing_id"] == "l1"
    assert raw_entry["live_results"][0]["price_chaos"] == 1.0
    assert raw_entry["live_results"][-1]["listing_id"] == "l7"

    loaded = load_scan_snapshot(path)
    assert loaded is not None
    restored = loaded["estimates"][0]
    assert restored.confidence_level == "À confirmer"
    assert restored.confidence_label == "À confirmer"
    assert restored.price_range_low_c == 6.0
    assert restored.price_range_high_c == 12.5
    assert restored.explanation == [
        "Annonce la moins chère : 6c",
        "3 vendeurs distincts",
    ]
    assert restored.item.modifier_count == 5
    assert len(restored.live_results) == 7
    assert [c.listing_id for c in restored.live_results] == [
        f"l{i}" for i in range(1, 8)
    ]
    assert restored.live_results[0].account_name == "Seller-l1"
    assert restored.live_results[0].price_chaos == 1.0
    assert restored.live_results[0].brick_mods == ["brick mod"]
    assert restored.live_results[0].stats.monster_effectiveness == 40


def test_scan_snapshot_legacy_estimate_loads_trust_defaults(tmp_path: Path) -> None:
    path = tmp_path / "last_scan.json"
    est = _make_est(
        price_tier=PriceTier.UNKNOWN,
        quick=None,
        market=None,
        lower=2.0,
        upper=30.0,
        unverified=True,
        item_id="legacy1",
    )
    assert save_scan_snapshot(path, [est])
    raw = json.loads(path.read_text(encoding="utf-8"))
    entry = raw["estimates"][0]
    for key in (
        "confidence_level",
        "price_range_low_c",
        "price_range_high_c",
        "explanation",
        "live_results",
    ):
        entry.pop(key, None)
    entry["item"].pop("modifier_count", None)
    legacy = tmp_path / "legacy.json"
    legacy.write_text(json.dumps(raw), encoding="utf-8")

    loaded = load_scan_snapshot(legacy)
    assert loaded is not None
    restored = loaded["estimates"][0]
    assert restored.confidence_level == ""
    assert restored.confidence_label == "Peu fiable"
    assert restored.price_range_low_c is None
    assert restored.price_range_high_c is None
    assert restored.explanation == []
    assert restored.live_results == []
    assert restored.item.modifier_count is None


def test_scan_snapshot_tolerates_malformed_trust_fields(tmp_path: Path) -> None:
    path = tmp_path / "last_scan.json"
    est = _make_est(price_tier=PriceTier.BLUE, item_id="malformed1")
    est.confidence_level = "Fiable"
    est.price_range_low_c = 4.0
    est.price_range_high_c = 8.0
    est.explanation = ["ok"]
    est.item.modifier_count = 3
    est.live_results = [_make_comp("good", 5.0)]
    assert save_scan_snapshot(path, [est])
    raw = json.loads(path.read_text(encoding="utf-8"))
    entry = raw["estimates"][0]
    entry["confidence_level"] = 123
    entry["price_range_low_c"] = "6"
    entry["price_range_high_c"] = True
    entry["explanation"] = ["keep", 5, None, "also"]
    entry["live_results"] = [
        "junk",
        {"price_amount": "bad"},
        {
            "listing_id": "l1",
            "account_name": "A",
            "price_amount": 3.0,
            "price_currency": "chaos",
            "indexed": "",
            "tier": 15,
            "revives": 0,
            "stats": {"monster_effectiveness": 40},
            "has_major_brick": False,
            "brick_mods": [],
            "price_chaos": 3.0,
        },
        42,
    ]
    entry["item"]["modifier_count"] = True
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(raw), encoding="utf-8")
    loaded = load_scan_snapshot(bad)
    assert loaded is not None
    restored = loaded["estimates"][0]
    assert restored.confidence_level == ""
    assert restored.confidence_label == "Fiable"
    assert restored.price_range_low_c is None
    assert restored.price_range_high_c is None
    assert restored.explanation == ["keep", "also"]
    assert len(restored.live_results) == 1
    assert restored.live_results[0].listing_id == "l1"
    assert restored.live_results[0].price_amount == 3.0
    assert restored.item.modifier_count is None

    entry["explanation"] = "not-a-list"
    entry["live_results"] = {"bad": 1}
    for bad_mod_count in (True, -1, "5", 2.5, None):
        entry["item"]["modifier_count"] = bad_mod_count
        bad.write_text(json.dumps(raw), encoding="utf-8")
        loaded = load_scan_snapshot(bad)
        assert loaded is not None
        restored = loaded["estimates"][0]
        assert restored.explanation == []
        assert restored.live_results == []
        assert restored.item.modifier_count is None

    entry["item"]["modifier_count"] = 0
    bad.write_text(json.dumps(raw), encoding="utf-8")
    loaded = load_scan_snapshot(bad)
    assert loaded is not None
    assert loaded["estimates"][0].item.modifier_count == 0


def test_tab_cache_roundtrips_trust_fields_and_rejects_v4(tmp_path: Path) -> None:
    path = tmp_path / "tabs_last_scan.json"
    est = _make_est(
        tier=16,
        price_tier=PriceTier.GREEN,
        market=15.0,
        quick=12.0,
        unverified=True,
        item_id="tabtrust1",
    )
    est.confidence_level = "À confirmer"
    est.price_range_low_c = 10.0
    est.price_range_high_c = 18.0
    est.explanation = ["Annonce la moins chère : 10c", "3 vendeurs distincts"]
    est.item.modifier_count = 4
    est.live_results = [_make_comp(f"t{i}", float(i)) for i in range(1, 9)]

    cache = update_tab_cache({}, "Tab Trust", [est], saved_at=1234.0)
    assert save_tab_cache(path, cache) is True
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["version"] == 5
    raw_entry = raw["tabs"]["Tab Trust"]["estimates"][0]
    assert raw_entry["confidence_level"] == "À confirmer"
    assert raw_entry["price_range_low_c"] == 10.0
    assert raw_entry["price_range_high_c"] == 18.0
    assert raw_entry["explanation"] == [
        "Annonce la moins chère : 10c",
        "3 vendeurs distincts",
    ]
    assert raw_entry["item"]["modifier_count"] == 4
    assert len(raw_entry["live_results"]) == 7
    assert raw_entry["live_results"][0]["listing_id"] == "t1"

    loaded = load_tab_cache(path)
    restored = loaded["Tab Trust"]["estimates"][0]
    assert restored.confidence_level == "À confirmer"
    assert restored.price_range_low_c == 10.0
    assert restored.price_range_high_c == 18.0
    assert restored.explanation == [
        "Annonce la moins chère : 10c",
        "3 vendeurs distincts",
    ]
    assert restored.item.modifier_count == 4
    assert len(restored.live_results) == 7
    assert restored.live_results[0].listing_id == "t1"

    raw_v4 = dict(raw)
    raw_v4["version"] = 4
    assert parse_tab_cache(raw_v4) == {}
    old_v4 = tmp_path / "tabs_v4.json"
    old_v4.write_text(json.dumps(raw_v4), encoding="utf-8")
    assert load_tab_cache(old_v4) == {}


def test_sell_threshold_labels_values_and_filtering() -> None:
    for label, value in (("Tout", 0.0), ("≥1c", 1.0), ("≥10c", 10.0), ("≥20c", 20.0)):
        assert sell_threshold_value(label) == value
        assert sell_threshold_label(value) == label
    assert sell_threshold_value(">=10c") == 10.0
    assert sell_threshold_value("  5 ") == 5.0
    assert sell_threshold_value("bad") == 0.0
    assert sell_threshold_value(-3) == 0.0
    assert sell_threshold_label(5.0) == "≥5c"

    gray = _make_est(price_tier=PriceTier.GRAY, quick=0.0, market=0.0)
    blue_low = _make_est(price_tier=PriceTier.BLUE, quick=0.5, market=1.0)
    blue_mid = _make_est(price_tier=PriceTier.BLUE, quick=5.0, market=5.0)
    green = _make_est(price_tier=PriceTier.GREEN, quick=12.0, market=15.0)
    gold = _make_est(price_tier=PriceTier.GOLD, quick=25.0, market=30.0)
    divine_gold = _make_est(
        currency="divine", price_tier=PriceTier.GOLD, quick=1.0, market=1.0
    )
    estimates = [gray, blue_low, blue_mid, green, gold, divine_gold]

    assert filter_indices_by_sell_threshold(estimates, 0.0) == [0, 1, 2, 3, 4, 5]
    assert filter_indices_by_sell_threshold(estimates, 1.0, 20.0, 0.5) == [1, 2, 3, 4, 5]
    assert filter_indices_by_sell_threshold(estimates, 10.0, 20.0, 0.5) == [3, 4, 5]
    assert filter_indices_by_sell_threshold(estimates, 20.0, 20.0, 0.5) == [4, 5]
    assert [
        id(e) for e in filter_estimates_by_sell_threshold(estimates, 10.0, 20.0, 0.5)
    ] == [id(green), id(gold), id(divine_gold)]

    # Divine market price converts using the supplied rate (1d = 20c).
    assert estimate_sell_value_chaos(divine_gold, 20.0, 0.5) == 20.0

    assert sort_and_filter_indices(
        estimates, sort_column="price", min_sell_chaos=10.0, divine_to_chaos=20.0
    ) == [3, 5, 4]

    # Low-confidence/legacy UNKNOWN uses its numeric estimate normally (no exemption).
    unknown = _make_est(
        price_tier=PriceTier.UNKNOWN,
        quick=None,
        market=None,
        lower=2.0,
        upper=40.0,
        unverified=True,
    )
    with_unknown = estimates + [unknown]
    assert filter_indices_by_sell_threshold(with_unknown, 20.0, 20.0, 0.5) == [4, 5]
    assert filter_indices_by_sell_threshold(
        with_unknown, 0.0, 20.0, 0.5
    ) == [0, 1, 2, 3, 4, 5, 6]
    assert sort_and_filter_indices(
        estimates,
        filter_mode="GOLD",
        sort_column="price",
        descending=True,
        min_sell_chaos=20.0,
        divine_to_chaos=20.0,
    ) == [4, 5]

    summary_all = summarize_estimates(estimates, "chaos", 20.0, 0.5)
    summary_filtered = summarize_estimates(
        filter_estimates_by_sell_threshold(estimates, 10.0, 20.0, 0.5),
        "chaos",
        20.0,
        0.5,
    )
    assert summary_all["total"] == 6
    assert summary_filtered["total"] == 3
    label = format_totals_label(
        summary_filtered, threshold_chaos=10.0, total_unfiltered=len(estimates)
    )
    assert "seuil ≥10c" in label
    assert "3 Waystone(s)" in label
    assert "3/6 affichée(s)" in label
    assert "seuil" not in format_totals_label(summary_all, 0.0)


class _SyncThread:
    def __init__(self, target: Any = None, **_kwargs: Any) -> None:
        self._target = target

    def start(self) -> None:
        if self._target is not None:
            self._target()


class _StatusVar:
    def __init__(self) -> None:
        self.value = ""

    def set(self, value: str) -> None:
        self.value = str(value)


def _clipboard_app(pricer: Any) -> WaystoneOracleApp:
    app = object.__new__(WaystoneOracleApp)
    app._clipboard_gen = 0
    app.var_status = _StatusVar()
    app.ui_queue = queue.Queue()
    app.pricer = pricer
    app.trade_client = type("FakeTradeClient", (), {"last_route_id": None})()
    return app


def test_clipboard_poll_interval_is_fast_and_exception_safe(
    monkeypatch: Any,
) -> None:
    import waystone_oracle.gui as gui_module

    assert CLIPBOARD_POLL_INTERVAL_MS == 200
    assert CLIPBOARD_FIRST_POLL_MS == 150
    monkeypatch.setattr(gui_module, "get_clipboard_sequence_number", lambda: 7)

    scheduled: list[tuple[int, Any]] = []

    class FakeRoot:
        def clipboard_get(self) -> str:
            raise RuntimeError("clipboard busy")

        def after(self, ms: int, callback: Any) -> str:
            scheduled.append((ms, callback))
            return "after-id"

    app = object.__new__(WaystoneOracleApp)
    app._closing = False
    app._last_clipboard_text = ""
    app.var_clipboard = type("Var", (), {"get": staticmethod(lambda: True)})()
    app.root = FakeRoot()
    app._report_ui_error = lambda *_args, **_kwargs: None

    app._poll_clipboard()
    assert scheduled and scheduled[0][0] == CLIPBOARD_POLL_INTERVAL_MS
    assert scheduled[0][1] == app._poll_clipboard


def test_ctrl_c_shows_loading_toast_before_worker_then_error_toast(
    monkeypatch: Any,
) -> None:
    import waystone_oracle.gui as gui_module

    events: list[str] = []

    class FakeToast:
        def show_loading(self, item: Any, message: str = "") -> None:
            events.append(f"loading:{item.tier}")

        def show_error(self, message: str, duration_ms: int = 8000) -> None:
            events.append(f"error:{message}")

    class FailingPricer:
        def price_waystone(self, item: Any, allow_live: bool = True, force_live: bool = False):
            events.append("worker")
            raise Trade2ApiError("toutes les routes ISP sont en cooldown (HTTP 429)")

    monkeypatch.setattr(gui_module.threading, "Thread", _SyncThread)
    app = _clipboard_app(FailingPricer())
    app.toast = FakeToast()
    item = _make_est(tier=16).item

    app._price_clipboard_item(item)
    assert events[0] == "loading:16"
    assert events[1] == "worker"
    assert "Ctrl+C détecté — vérif live en cours" in app.var_status.value

    kind, payload = app.ui_queue.get_nowait()
    assert kind == "clipboard_status"
    app._handle_ui_message(kind, payload)
    assert "échec de la vérification live" in app.var_status.value
    assert any(e.startswith("error:") for e in events[1:])
    assert any("ISP" in e and "429" in e for e in events if e.startswith("error:"))


def test_ctrl_c_live_failure_emits_error_status_not_local_guess(
    monkeypatch: Any,
) -> None:
    import waystone_oracle.gui as gui_module

    class FailingPricer:
        def __init__(self) -> None:
            self.calls: list[tuple[Any, bool, bool]] = []

        def price_waystone(self, item: Any, allow_live: bool = True, force_live: bool = False):
            self.calls.append((item, allow_live, force_live))
            raise Trade2ApiError(
                "Vérification live impossible : toutes les routes ISP "
                "(isp-1, isp-2, isp-3) sont indisponibles ou en cooldown (HTTP 429)"
            )

        def evaluate_local(self, _item: Any):
            raise AssertionError("Ctrl+C must never fall back to a local guess")

    monkeypatch.setattr(gui_module.threading, "Thread", _SyncThread)
    pricer = FailingPricer()
    app = _clipboard_app(pricer)
    item = _make_est(tier=15).item

    app._price_clipboard_item(item)
    assert len(pricer.calls) == 1
    assert pricer.calls[0][2] is True  # force_live=True

    messages = []
    while not app.ui_queue.empty():
        messages.append(app.ui_queue.get_nowait())
    assert len(messages) == 1
    kind, payload = messages[0]
    assert kind == "clipboard_status"
    assert payload["generation"] == 1
    assert "échec de la vérification live" in payload["message"]
    assert "ISP" in payload["message"]
    assert "cooldown" in payload["message"]
    assert not any(k == "clipboard_est" for k, _p in messages)

    app._handle_ui_message(kind, payload)
    assert "échec de la vérification live" in app.var_status.value


def test_ctrl_c_live_success_emits_live_estimate_with_route_status(
    monkeypatch: Any,
) -> None:
    import waystone_oracle.gui as gui_module

    live_est = _make_est(
        tier=15,
        price_tier=PriceTier.GREEN,
        quick=15.0,
        market=15.0,
        unverified=True,
    )
    setattr(live_est, "live_route_id", "isp-2")

    class LivePricer:
        def price_waystone(self, item: Any, allow_live: bool = True, force_live: bool = False):
            assert item is live_est.item
            assert force_live is True
            return live_est

        def evaluate_local(self, _item: Any):
            raise AssertionError("Ctrl+C live success must not use local evaluation")

    monkeypatch.setattr(gui_module.threading, "Thread", _SyncThread)
    pricer = LivePricer()
    app = _clipboard_app(pricer)

    app._price_clipboard_item(live_est.item)
    messages = []
    while not app.ui_queue.empty():
        messages.append(app.ui_queue.get_nowait())
    assert len(messages) == 1
    kind, payload = messages[0]
    assert kind == "clipboard_est"
    assert payload["est"] is live_est
    assert payload["local"] is False
    assert payload["live"] is True
    assert payload["route_id"] == "isp-2"

    # Handler stores the live result in history and shows the live route in status/toast.
    app._clipboard_history = []
    app._refresh_clipboard_history_view = lambda: None
    toast_calls: list[dict[str, Any]] = []

    class Toast:
        def show_estimate(
            self,
            est: Any,
            duration_ms: int = 8000,
            route_id: str | None = None,
            elapsed_seconds: float | None = None,
        ) -> None:
            toast_calls.append(
                {
                    "est": est,
                    "duration_ms": duration_ms,
                    "route_id": route_id,
                    "elapsed_seconds": elapsed_seconds,
                }
            )

    app.toast = Toast()
    app._display_context = lambda: ("chaos", 20.0, 0.5)
    app.tree = type(
        "Tree",
        (),
        {"selection": staticmethod(lambda: ())},
    )()
    app._show_detail = lambda *args, **kwargs: None
    app._update_selection_summary = lambda *args, **kwargs: None
    app._refresh_table_stats = lambda: None
    app._handle_ui_message(kind, payload)
    assert "Vérif live via isp-2" in app.var_status.value
    assert "(peu fiable)" in app.var_status.value
    assert len(app._clipboard_history) == 1
    assert app._clipboard_history[0]["est"] is live_est
    assert app._clipboard_history[0]["route_id"] == "isp-2"
    assert len(toast_calls) == 1
    assert toast_calls[0]["est"] is live_est
    assert toast_calls[0]["route_id"] == "isp-2"
    assert toast_calls[0]["elapsed_seconds"] is not None


def test_clipboard_generation_ordering_and_history_cap() -> None:
    assert clipboard_result_is_current(5, 5) is True
    assert clipboard_result_is_current(6, 5) is True
    assert clipboard_result_is_current(4, 5) is False
    assert clipboard_result_is_current(0, 1) is False
    assert clipboard_result_is_current("bad", 1) is False

    history: list[dict[str, Any]] = []
    for idx in range(25):
        history = append_clipboard_history(
            history, {"generation": idx, "est": _make_est(item_id=str(idx))}
        )
    assert len(history) == 20
    assert history[0]["generation"] == 24
    assert history[-1]["generation"] == 5
    assert append_clipboard_history(history, {"generation": 99}, limit=0) == []

    est = _make_est(
        tier=16,
        price_tier=PriceTier.GOLD,
        currency="chaos",
        quick=25.0,
        market=30.0,
        unverified=True,
    )
    stamp, tier_txt, ws_txt, price_txt = format_clipboard_history_entry(
        est, 1_700_000_000.0, "chaos", 22.3, 0.0556
    )
    assert re.fullmatch(r"\d{2}:\d{2}:\d{2}", stamp)
    assert tier_txt == "Peu fiable"
    assert ws_txt == "T16"
    assert price_txt == "30c?"

    reliable = _make_est(
        tier=16,
        price_tier=PriceTier.GOLD,
        currency="chaos",
        quick=25.0,
        market=30.0,
        unverified=False,
    )
    _stamp, reliable_tier, _ws, reliable_price = format_clipboard_history_entry(
        reliable, 1_700_000_000.0, "chaos", 22.3, 0.0556
    )
    assert reliable_tier == "20c+"
    assert reliable_price == "30c"

    legacy_unknown = _make_est(
        price_tier=PriceTier.UNKNOWN,
        quick=None,
        market=None,
        lower=4.0,
        upper=30.0,
        unverified=True,
    )
    _stamp, unknown_tier, _ws, unknown_price = format_clipboard_history_entry(
        legacy_unknown, 1_700_000_000.0, "chaos", 22.3, 0.0556
    )
    assert unknown_tier == "Peu fiable"
    assert unknown_price == "≈4c?"
    assert "Inconnu" not in unknown_tier


def test_autosave_feedback_and_setting_parsers() -> None:
    assert "Enregistré" in autosave_feedback_text(True)
    assert "Échec" in autosave_feedback_text(False)

    assert parse_float_setting("22,5", 1.0) == 22.5
    assert parse_float_setting("x", 5.0) == 5.0
    assert parse_float_setting("nan", 5.0) == 5.0
    assert parse_float_setting(0, 22.3, minimum=0.0, exclusive_min=True) == 22.3
    assert parse_float_setting(-1, 10.0, minimum=0.0) == 10.0
    assert parse_float_setting(True, 7.0) == 7.0

    assert parse_int_setting("42", 6) == 42
    assert parse_int_setting("4.9", 6) == 4
    assert parse_int_setting("free", 6) == 6
    assert parse_int_setting(-1, 6, minimum=0) == 6
    assert parse_int_setting(999, 6, maximum=100) == 6
    assert parse_int_setting(True, 6) == 6

    assert parse_warmer_interval_seconds("30", 300) == 60
    assert parse_warmer_interval_seconds("999999", 300) == 86400
    assert parse_warmer_interval_seconds("bad", 300) == 300
    assert parse_warmer_interval_seconds("240", 300) == 240
    # Default interval is two minutes now.
    assert parse_warmer_interval_seconds("bad") == 120
    assert parse_warmer_interval_seconds("30") == 60
    assert parse_warmer_interval_seconds("240") == 240


def test_routes_health_and_row_details_pure_helpers() -> None:
    ready = {
        "id": "direct",
        "failed_seconds": 0.0,
        "policies": {
            "search": {"blocked_seconds": 0.0, "wait_seconds": 0.0, "rules": []},
            "fetch": {"blocked_seconds": 0.0, "wait_seconds": 0.0, "rules": []},
        },
    }
    assert summarize_routes_health([]) == {
        "state": "ready",
        "text": "API prête",
        "color": "#4ADE80",
    }
    assert summarize_routes_health([ready])["text"] == "API prête"

    waiting = dict(ready)
    waiting["policies"] = {
        "search": {"blocked_seconds": 0.0, "wait_seconds": 3.2, "rules": []},
        "fetch": {"blocked_seconds": 0.0, "wait_seconds": 0.0, "rules": []},
    }
    health_wait = summarize_routes_health([ready, waiting])
    assert health_wait["state"] == "waiting"
    assert "Pause" in health_wait["text"]

    blocked = dict(ready)
    blocked["policies"] = {
        "search": {"blocked_seconds": 65.0, "wait_seconds": 0.0, "rules": []},
        "fetch": {"blocked_seconds": 0.0, "wait_seconds": 0.0, "rules": []},
    }
    assert summarize_routes_health([blocked])["state"] == "blocked"
    assert "Bloquée" in summarize_routes_health([blocked])["text"]

    failed = dict(ready)
    failed["failed_seconds"] = 12.0
    assert summarize_routes_health([failed])["state"] == "proxy_error"

    detail_row = {
        "id": "isp-1",
        "failed_seconds": 0.0,
        "policies": {
            "search": {
                "blocked_seconds": 0.0,
                "wait_seconds": 0.4,
                "rules": [{"period": 300, "used": 2, "max_hits": 10}],
            },
            "fetch": {
                "blocked_seconds": 0.0,
                "wait_seconds": 0.0,
                "rules": [{"period": 60, "used": 1, "max_hits": 5}],
            },
        },
    }
    state_txt, color, budgets = route_row_details(detail_row)
    assert state_txt == "Prête"
    assert color == "#4ADE80"
    assert "search: 5m 2/10" in budgets
    assert "fetch: 1m 1/5" in budgets


# ---------------------------------------------------------------------------
# Ctrl+C-gated clipboard polling (Ctrl+E and other clipboard changes ignored)
# ---------------------------------------------------------------------------

WAYSTONE_CLIPBOARD_TEXT = """Item Class: Waystones
Rarity: Rare
Blighted Horizon
Waystone (Tier 16)
--------
Waystone Tier: 16
Monster Level: 80
Revives Available: 0
Item Rarity: +72% (augmented)
Pack Size: +38% (augmented)
Monster Rarity: +84% (augmented)
Monster Effectiveness: +54% (augmented)
Waystone Drop Chance: +165% (augmented)
--------
Item Level: 82
--------
Players have 30% less Cooldown Recovery Rate
Monster have 45% increased Elemental Ailment Application
+2% maximum Player Resistances
--------
Corrupted
"""


class _PollingRoot:
    def __init__(self, text: str = "") -> None:
        self.text = text
        self.scheduled: list[tuple[int, Any]] = []

    def clipboard_get(self) -> str:
        return self.text

    def after(self, ms: int, callback: Any) -> str:
        self.scheduled.append((ms, callback))
        return "after-id"


class _RecordingToast:
    def __init__(self) -> None:
        self.loading: list[Any] = []
        self.errors: list[str] = []
        self.estimates: list[Any] = []

    def show_loading(self, item: Any, message: str = "") -> None:
        self.loading.append(item)

    def show_error(self, message: str, duration_ms: int = 8000) -> None:
        self.errors.append(message)

    def show_estimate(
        self,
        est: Any,
        duration_ms: int = 8000,
        route_id: str | None = None,
        elapsed_seconds: float | None = None,
    ) -> None:
        self.estimates.append(est)


class _FakeChordWatcher:
    def __init__(self, armed: bool = False) -> None:
        self.armed = bool(armed)
        self.consume_calls = 0

    def consume_ctrl_c(self) -> bool:
        self.consume_calls += 1
        if self.armed:
            self.armed = False
            return True
        return False


def _polling_clipboard_app(
    pricer: Any,
    clipboard_text: str,
    watcher: Any,
) -> WaystoneOracleApp:
    app = _clipboard_app(pricer)
    app._closing = False
    app._last_clipboard_text = ""
    app._last_clipboard_seq = 0
    app._hotkey_watcher = watcher
    app.config = {"thresholds": {"max_res_brick_max": -6}}
    app.var_clipboard = type("Var", (), {"get": staticmethod(lambda: True)})()
    app.root = _PollingRoot(clipboard_text)
    app._report_ui_error = lambda *_args, **_kwargs: None
    app.toast = _RecordingToast()
    return app


def _patch_clipboard_sequence(monkeypatch: Any, initial: int = 0) -> list[int]:
    import waystone_oracle.gui as gui_module

    seq = [int(initial)]
    monkeypatch.setattr(
        gui_module, "get_clipboard_sequence_number", lambda: seq[0]
    )
    return seq


def test_clipboard_poll_rejects_ctrl_e_and_accepts_ctrl_c(
    monkeypatch: Any,
) -> None:
    import waystone_oracle.gui as gui_module

    clock = [100.0]
    seq = _patch_clipboard_sequence(monkeypatch, 10)
    gate = CtrlCGate(clock=lambda: clock[0])
    watcher = type(
        "GateWatcher",
        (),
        {"consume_ctrl_c": lambda _self: gate.consume_if_ctrl_c()},
    )()

    class LivePricer:
        def __init__(self) -> None:
            self.calls = 0

        def price_waystone(
            self, item: Any, allow_live: bool = True, force_live: bool = False
        ) -> PriceEstimate:
            self.calls += 1
            return _make_est(tier=item.tier, item_id="live")

    monkeypatch.setattr(gui_module.threading, "Thread", _SyncThread)
    pricer = LivePricer()
    app = _polling_clipboard_app(pricer, WAYSTONE_CLIPBOARD_TEXT, watcher)

    # Baseline poll without Ctrl+C: remembered, not priced.
    app._poll_clipboard()
    assert pricer.calls == 0
    assert app._last_clipboard_text == WAYSTONE_CLIPBOARD_TEXT
    assert app._last_clipboard_seq == 10

    # Ctrl+E copied valid Waystone-looking text: must be ignored silently.
    seq[0] = 11
    gate.note_ctrl_chord("E", now=100.0)
    app._poll_clipboard()
    assert pricer.calls == 0
    assert app.toast.loading == []
    assert app.toast.errors == []
    assert app.ui_queue.empty()
    assert app.var_status.value == ""
    assert app._last_clipboard_text == WAYSTONE_CLIPBOARD_TEXT
    assert app._last_clipboard_seq == 11
    assert app.root.scheduled[-1][0] == CLIPBOARD_POLL_INTERVAL_MS
    assert app.root.scheduled[-1][1] == app._poll_clipboard

    # Ctrl+C followed by a fresh clipboard write prices the Waystone.
    seq[0] = 12
    gate.note_ctrl_chord("C", now=100.0)
    app._poll_clipboard()
    assert pricer.calls == 1
    assert len(app.toast.loading) == 1
    assert app.toast.errors == []
    kind, payload = app.ui_queue.get_nowait()
    assert kind == "clipboard_est"
    assert payload["est"].item.item_id == "live"

    # Ctrl+E right after Ctrl+C cancels the pending chord before next poll.
    seq[0] = 13
    gate.note_ctrl_chord("C", now=100.0)
    gate.note_ctrl_chord("E", now=100.0)
    app._poll_clipboard()
    assert pricer.calls == 1
    assert app.ui_queue.empty()


def test_clipboard_poll_stale_content_keeps_chord_armed_until_new_copy(
    monkeypatch: Any,
) -> None:
    seq = _patch_clipboard_sequence(monkeypatch, 20)
    watcher = _FakeChordWatcher(armed=False)
    priced: list[Any] = []
    app = _polling_clipboard_app(None, WAYSTONE_CLIPBOARD_TEXT, watcher)
    app._price_clipboard_item = lambda item: priced.append(item)

    # Plain clipboard presence without Ctrl+C: ignored, text/seq remembered.
    app._poll_clipboard()
    assert priced == []
    assert app._last_clipboard_text == WAYSTONE_CLIPBOARD_TEXT
    assert app._last_clipboard_seq == 20
    consume_before = watcher.consume_calls

    # Gate armed but clipboard is stale (same text, same sequence): must NOT
    # consume the chord and must NOT trigger.
    watcher.armed = True
    app._poll_clipboard()
    assert priced == []
    assert watcher.armed is True
    assert watcher.consume_calls == consume_before

    # Still stale on another poll: chord stays armed.
    app._poll_clipboard()
    assert priced == []
    assert watcher.armed is True
    assert watcher.consume_calls == consume_before

    # Game finally writes the clipboard (new sequence, same text): triggers.
    seq[0] = 21
    app._poll_clipboard()
    assert len(priced) == 1
    assert watcher.armed is False
    assert watcher.consume_calls == consume_before + 1
    assert app._last_clipboard_seq == 21

    # Same clipboard content again without a new copy does not re-trigger.
    app._poll_clipboard()
    assert len(priced) == 1
    assert watcher.consume_calls == consume_before + 1


def test_clipboard_poll_ignores_ctrl_e_content_changes_forever(
    monkeypatch: Any,
) -> None:
    seq = _patch_clipboard_sequence(monkeypatch, 30)
    watcher = _FakeChordWatcher(armed=False)
    priced: list[Any] = []
    app = _polling_clipboard_app(None, "plain text", watcher)
    app._price_clipboard_item = lambda item: priced.append(item)

    app._poll_clipboard()
    assert priced == []
    assert app._last_clipboard_text == "plain text"

    # Several Ctrl+E-style clipboard updates with no Ctrl+C chord.
    for next_seq, text in (
        (31, WAYSTONE_CLIPBOARD_TEXT),
        (32, WAYSTONE_CLIPBOARD_TEXT + "\n"),
        (33, "other item"),
    ):
        seq[0] = next_seq
        app.root.text = text
        before = watcher.consume_calls
        app._poll_clipboard()
        assert priced == []
        # A content change is checked, but without an armed chord nothing fires.
        assert watcher.consume_calls == before + 1
        assert watcher.armed is False
        assert app._last_clipboard_text == text
        assert app._last_clipboard_seq == next_seq

    # An armed chord only applies to a fresh clipboard update; stale content
    # stays untouched until the next update arrives.
    watcher.armed = True
    app._poll_clipboard()
    assert priced == []
    assert watcher.armed is True

    seq[0] = 34
    app.root.text = WAYSTONE_CLIPBOARD_TEXT
    app._poll_clipboard()
    assert len(priced) == 1


def test_clipboard_poll_armed_chord_discarded_on_non_waystone_change(
    monkeypatch: Any,
) -> None:
    seq = _patch_clipboard_sequence(monkeypatch, 40)
    watcher = _FakeChordWatcher(armed=False)
    priced: list[Any] = []
    app = _polling_clipboard_app(None, "plain text", watcher)
    app._price_clipboard_item = lambda item: priced.append(item)

    app._poll_clipboard()
    assert priced == []
    consume_before = watcher.consume_calls

    # Armed chord + clipboard changed to non-Waystone: consumed and discarded.
    watcher.armed = True
    seq[0] = 41
    app.root.text = "not a waystone"
    app._poll_clipboard()
    assert priced == []
    assert watcher.armed is False
    assert watcher.consume_calls == consume_before + 1
    assert app._last_clipboard_text == "not a waystone"

    # Later Waystone content without a new chord never triggers.
    seq[0] = 42
    app.root.text = WAYSTONE_CLIPBOARD_TEXT
    app._poll_clipboard()
    assert priced == []


def test_clipboard_poll_repeated_same_text_rechecks_on_new_ctrl_c(
    monkeypatch: Any,
) -> None:
    seq = _patch_clipboard_sequence(monkeypatch, 1)
    watcher = _FakeChordWatcher(armed=False)
    priced: list[Any] = []
    app = _polling_clipboard_app(None, WAYSTONE_CLIPBOARD_TEXT, watcher)
    app._price_clipboard_item = lambda item: priced.append(item)

    # Plain clipboard presence without Ctrl+C: ignored, text remembered.
    app._poll_clipboard()
    assert priced == []
    assert watcher.consume_calls == 1
    assert app._last_clipboard_text == WAYSTONE_CLIPBOARD_TEXT

    # First Ctrl+C on this text triggers once when the clipboard updates.
    watcher.armed = True
    seq[0] = 2
    app._poll_clipboard()
    assert len(priced) == 1

    # Same clipboard text/sequence with no new chord does not re-trigger.
    app._poll_clipboard()
    assert len(priced) == 1

    # Pressing Ctrl+C again on the SAME text with a new sequence rechecks live.
    watcher.armed = True
    seq[0] = 3
    app._poll_clipboard()
    assert len(priced) == 2
    assert priced[0].tier == 16 and priced[1].tier == 16


def test_clipboard_poll_updates_last_text_and_tolerates_missing_watcher(
    monkeypatch: Any,
) -> None:
    seq = _patch_clipboard_sequence(monkeypatch, 50)
    watcher = _FakeChordWatcher(armed=False)
    priced: list[Any] = []
    app = _polling_clipboard_app(None, "plain text", watcher)
    app._price_clipboard_item = lambda item: priced.append(item)

    app._poll_clipboard()
    assert priced == []
    assert app._last_clipboard_text == "plain text"
    assert app._last_clipboard_seq == 50

    # New Waystone text arriving without Ctrl+C is ignored (e.g. Ctrl+E) ...
    seq[0] = 51
    app.root.text = WAYSTONE_CLIPBOARD_TEXT
    app._poll_clipboard()
    assert priced == []
    assert app._last_clipboard_text == WAYSTONE_CLIPBOARD_TEXT
    assert app._last_clipboard_seq == 51

    # ... and no watcher / unavailable gate silently does nothing.
    app._hotkey_watcher = None
    watcher.armed = True
    seq[0] = 52
    app._poll_clipboard()
    assert priced == []
    assert app.root.scheduled[-1][0] == CLIPBOARD_POLL_INTERVAL_MS


def test_show_detail_prefers_live_results_in_order_and_falls_back() -> None:
    class _Label:
        def __init__(self) -> None:
            self.options: dict[str, Any] = {}
            self.placed = False

        def configure(self, **kwargs: Any) -> None:
            self.options.update(kwargs)

        def place(self, **_kwargs: Any) -> None:
            self.placed = True

        def place_forget(self) -> None:
            self.placed = False

    class _Tree:
        def __init__(self) -> None:
            self._rows: dict[str, tuple[Any, ...]] = {}
            self._next = 0

        @property
        def rows(self) -> list[tuple[Any, ...]]:
            return list(self._rows.values())

        def get_children(self) -> tuple[str, ...]:
            return tuple(self._rows)

        def delete(self, iid: str) -> None:
            self._rows.pop(iid, None)

        def insert(self, _parent: str, _index: str, values: Any = ()) -> str:
            iid = f"row{self._next}"
            self._next += 1
            self._rows[iid] = tuple(values)
            return iid

    app = object.__new__(WaystoneOracleApp)
    app.lbl_detail_title = _Label()
    app.lbl_detail_meta = _Label()
    app.comp_tree = _Tree()
    app.lbl_comp_empty = _Label()
    app._update_action_buttons = lambda: None  # type: ignore[method-assign]

    def _listing(idx: int, amount: float, eff: int) -> ComparableListing:
        return ComparableListing(
            listing_id=f"l{idx}",
            account_name=f"S{idx}",
            price_amount=amount,
            price_currency="chaos",
            indexed="",
            tier=15,
            revives=0,
            stats=WaystoneStats(monster_effectiveness=eff),
            has_major_brick=False,
        )

    est = _make_est(price_tier=PriceTier.GOLD, quick=25.0, market=25.0)
    live = [_listing(i, float(i), 10 + i) for i in range(1, 8)]
    legacy = _listing(99, 77.0, 99)
    est.comparables = [legacy]
    setattr(est, "live_results", live)

    app._show_detail(est, ctx=("chaos", 100.0, 1.0))
    assert len(app.comp_tree.rows) == 7
    assert [row[0] for row in app.comp_tree.rows] == [f"{i}c" for i in range(1, 8)]
    assert [row[2] for row in app.comp_tree.rows] == [f"+{i}%" for i in range(11, 18)]
    assert app.comp_tree.rows[0][0] != "77c"
    assert app.lbl_comp_empty.placed is False

    # Legacy fallback when live_results is empty.
    setattr(est, "live_results", None)
    est.comparables = [legacy]
    app._show_detail(est, ctx=("chaos", 100.0, 1.0))
    assert len(app.comp_tree.rows) == 1
    assert app.comp_tree.rows[0][0] == "77c"
    assert app.comp_tree.rows[0][2] == "+99%"

    # No listings at all -> empty placeholder shown.
    est.comparables = []
    app._show_detail(est, ctx=("chaos", 100.0, 1.0))
    assert app.comp_tree.rows == []
    assert app.lbl_comp_empty.placed is True


# ---------------------------------------------------------------------------
# Inventory hover-scan mode (GUI integration, no real Tk / network / input)
# ---------------------------------------------------------------------------


class _InvVar:
    def __init__(self, value: Any = "") -> None:
        self.value = value

    def get(self) -> Any:
        return self.value

    def set(self, value: Any) -> None:
        self.value = value


class _InvWidget:
    def __init__(self) -> None:
        self.options: dict[str, Any] = {}

    def configure(self, **kwargs: Any) -> None:
        self.options.update(kwargs)


class _InvRoot:
    def __init__(self) -> None:
        self.scheduled: list[tuple[int, Any]] = []
        self.cancelled: list[Any] = []
        self.quit_called = False
        self.destroy_called = False
        self._next = 0

    def after(self, ms: int, callback: Any) -> str:
        self._next += 1
        aid = f"inv-after-{self._next}"
        self.scheduled.append((ms, callback))
        return aid

    def after_cancel(self, aid: Any) -> None:
        self.cancelled.append(aid)

    def quit(self) -> None:
        self.quit_called = True

    def destroy(self) -> None:
        self.destroy_called = True


class _FakeInventoryOverlay:
    def __init__(self) -> None:
        self.visible = False
        self.markers: dict[str, dict[str, Any]] = {}
        self.shown = 0
        self.hidden = 0
        self.cleared = 0
        self.destroyed = 0
        self.set_estimates_calls: list[dict[str, Any]] = []
        self.prefs_calls: list[tuple[Any, Any, Any]] = []
        self.region: Any = None
        self.set_region_calls: list[Any] = []
        self.progress_calls: list[tuple[int, int]] = []
        self.unvisited_calls: list[Any] = []

    def set_progress(self, visited_count: int, total_cells: int) -> None:
        self.progress_calls.append((visited_count, total_cells))

    def set_unvisited_cells(self, cells: Any) -> None:
        self.unvisited_calls.append(cells)

    def set_region(self, region: Any) -> None:
        self.region = region
        self.set_region_calls.append(region)

    def show(self) -> None:
        self.visible = True
        self.shown += 1

    def hide(self) -> None:
        self.visible = False
        self.hidden += 1

    def clear(self) -> None:
        self.markers.clear()
        self.cleared += 1

    def upsert_marker(self, key: str, x: int, y: int, est: Any) -> None:
        self.markers[key] = {"x": x, "y": y, "est": est}

    def set_estimates(self, mapping: dict[str, Any]) -> None:
        self.set_estimates_calls.append(dict(mapping))
        for key, est in mapping.items():
            if key in self.markers:
                self.markers[key]["est"] = est

    def update_display_preferences(self, cur: Any, div: Any, exa: Any) -> None:
        self.prefs_calls.append((cur, div, exa))

    def destroy(self) -> None:
        self.destroyed += 1
        self.visible = False


class _FakeInventoryScanner:
    def __init__(self) -> None:
        self.enabled = False
        self.events: list[tuple[Any, Any, Any, Any]] = []
        self.reset_calls = 0
        self.enable_calls = 0
        self.disable_calls = 0
        self.tick_calls = 0
        self.max_res: int | None = None
        self.recent = False
        self.raise_on_tick: Exception | None = None
        self.visited_cells: set[tuple[int, int]] = set()

    def set_max_res_brick_max(self, value: int) -> None:
        self.max_res = value

    def enable(self) -> None:
        self.enabled = True
        self.enable_calls += 1

    def disable(self) -> None:
        self.enabled = False
        self.disable_calls += 1

    def reset(self) -> None:
        self.reset_calls += 1
        self.enabled = False
        self.events.clear()
        self.visited_cells.clear()

    def tick(self) -> list[tuple[Any, Any, Any, Any]]:
        self.tick_calls += 1
        if self.raise_on_tick is not None:
            raise self.raise_on_tick
        out = list(self.events)
        self.events.clear()
        return out

    def copy_in_flight_or_recent(self) -> bool:
        return self.recent


class _FakeInventoryPricer:
    def __init__(
        self,
        *,
        local_fn: Any = None,
        batch_fn: Any = None,
    ) -> None:
        self.local_calls: list[Any] = []
        self.batch_calls: list[tuple[list[Any], Any, Any]] = []
        self.local_fn = local_fn
        self.batch_fn = batch_fn

    def current_rates(self) -> tuple[float, float]:
        return (100.0, 1.0)

    def evaluate_local(self, item: Any) -> Any:
        self.local_calls.append(item)
        if self.local_fn is not None:
            return self.local_fn(item)
        return (
            PriceEstimate(
                item=item,
                price_tier=PriceTier.BLUE,
                currency="chaos",
                quick_sell=5.0,
                market_price=5.0,
                distinct_sellers=3,
                unverified=False,
            ),
            True,
        )

    def price_batch(
        self,
        items: list[Any],
        *,
        max_searches: Any = None,
        stop_on_api_error: Any = None,
    ) -> list[Any]:
        self.batch_calls.append((list(items), max_searches, stop_on_api_error))
        if self.batch_fn is not None:
            return self.batch_fn(items)
        return []


def _est_for_item(
    item: Any,
    *,
    tier: PriceTier = PriceTier.GOLD,
    price: float = 30.0,
    unverified: bool = False,
) -> PriceEstimate:
    return PriceEstimate(
        item=item,
        price_tier=tier,
        currency="chaos",
        quick_sell=price,
        market_price=price,
        distinct_sellers=3,
        unverified=unverified,
        reason="test",
    )


def _inventory_app(
    pricer: Any,
    scanner: Any = None,
    *,
    config: dict[str, Any] | None = None,
) -> WaystoneOracleApp:
    app = object.__new__(WaystoneOracleApp)
    app._closing = False
    app._busy = False
    app._busy_action = None
    app._scanner_cancel = False
    app.var_status = _InvVar("Prêt.")
    app.ui_queue = queue.Queue()
    app.config = (
        dict(config)
        if config is not None
        else {
            "thresholds": {"max_res_brick_max": -6},
            "max_auto_searches_per_scan": 6,
            "league": "Standard",
            "inventory_overlay": {
                "x": 100,
                "y": 100,
                "width": 600,
                "height": 500,
                "cols": 12,
                "rows": 5,
            },
        }
    )
    app.pricer = pricer
    app.trade_client = type(
        "FakeInventoryTradeClient",
        (),
        {"metadata": None, "last_route_id": None},
    )()
    app.root = _InvRoot()
    app.inventory_items = {}
    app._inventory_hover_enabled = False
    app._inventory_scanner = scanner
    app._inventory_hover_after_id = None
    app._inventory_idle_after_id = None
    app._inventory_tick_error_reported = False
    app._inventory_cal_window = None
    app._inventory_last_capture_at = None
    app._inventory_overlay_shown_at = None
    app._inventory_timeout_warned = False
    app._inventory_region = None
    app._inventory_list_window = None
    app._inventory_list_tree = None
    app._inventory_list_summary_var = None
    app._inventory_list_selected_key = None
    app._inventory_list_updating = False
    app._hotkey_actions_after_id = None
    app._updating_tree = False
    app.tree = None
    app._inventory_live_pending = []
    app._inventory_live_queued = set()
    app._inventory_live_started = set()
    app._inventory_live_busy = False
    app._inventory_live_busy_gen = None
    app._inventory_live_generation = 0
    app._inventory_live_initial_done = False
    app._inventory_live_inflight = set()
    app._inventory_live_followup_after_id = None
    app._inventory_live_next_batch_at = None
    app._inventory_progress_visited = 0
    app._inventory_progress_total = 0
    app._inventory_list_filter_mode = "all"
    app._inventory_list_filter_var = None
    app.overlay = _FakeInventoryOverlay()
    app.inventory_overlay = _FakeInventoryOverlay()
    app.btn_inventory_hover = _InvWidget()
    app.btn_inventory_clear = _InvWidget()
    app.lbl_inventory_summary = _InvWidget()
    app.toast = _RecordingToast()
    app.estimates = []
    app._snapshot_dirty = False
    app._settings_window = None
    app._diagnostics_window = None
    app._cal_window = None
    app._hotkey_watcher = None
    app.market_store = type(
        "FakeStore",
        (),
        {"close": lambda self: setattr(self, "closed", True)},
    )()
    app.errors: list[str] = []
    app._report_ui_error = lambda context, exc: app.errors.append(f"{context}:{exc}")
    app._save_config_safe = lambda *a, **k: True
    return app


def _drain_inventory_queue(app: WaystoneOracleApp) -> list[tuple[str, Any]]:
    messages: list[tuple[str, Any]] = []
    while True:
        try:
            kind, payload = app.ui_queue.get_nowait()
        except queue.Empty:
            break
        messages.append((kind, payload))
        app._handle_ui_message(kind, payload)
    return messages


def test_inventory_toggle_creates_starts_and_stops_scanner(monkeypatch: Any) -> None:
    from waystone_oracle.gui import (
        INVENTORY_HOVER_TICK_MS,
        INVENTORY_MODE_OFF_STATUS_TEXT,
        INVENTORY_MODE_STATUS_TEXT,
    )
    from waystone_oracle.inventory_scan import InventoryHoverScanner

    pricer = _FakeInventoryPricer()
    app = _inventory_app(
        pricer,
        scanner=None,
        config={
            "thresholds": {"max_res_brick_max": -4},
            "max_auto_searches_per_scan": 6,
            "league": "Standard",
            "inventory_overlay": {
                "x": 100,
                "y": 100,
                "width": 600,
                "height": 500,
                "cols": 12,
                "rows": 5,
            },
        },
    )

    app._toggle_inventory_hover()
    assert isinstance(app._inventory_scanner, InventoryHoverScanner)
    scanner = app._inventory_scanner
    assert scanner.enabled is True
    assert scanner.max_res_brick_max == -4
    assert app._inventory_hover_enabled is True
    assert app.btn_inventory_hover.options["text"] == "Survol inventaire : ON"
    assert app.inventory_overlay.shown == 1
    assert app.inventory_overlay.visible is True
    assert app.var_status.value == INVENTORY_MODE_STATUS_TEXT
    assert "passe la souris sur les Waystones" in app.var_status.value
    assert app.root.scheduled and app.root.scheduled[0][0] == INVENTORY_HOVER_TICK_MS
    assert app.root.scheduled[0][1] == app._tick_inventory_hover
    aid = app._inventory_hover_after_id
    assert aid is not None
    assert app.inventory_overlay.region is not None
    assert app._inventory_grid_provider() is not None

    # Toggle off stops the scanner, hides overlay, and cancels scheduled ticks.
    app._toggle_inventory_hover()
    assert scanner.enabled is False
    assert app._inventory_hover_enabled is False
    assert app.btn_inventory_hover.options["text"] == "Survol inventaire : OFF"
    assert app.var_status.value == INVENTORY_MODE_OFF_STATUS_TEXT
    assert aid in app.root.cancelled
    assert app._inventory_hover_after_id is None
    assert app.inventory_overlay.visible is False


def test_inventory_capture_adds_local_marker_summary_and_live_refinement(
    monkeypatch: Any,
) -> None:
    import waystone_oracle.gui as gui_module

    monkeypatch.setattr(gui_module.threading, "Thread", _SyncThread)
    item = _make_est(tier=16).item
    live_est = _est_for_item(item, tier=PriceTier.GOLD, price=30.0)

    pricer = _FakeInventoryPricer(
        local_fn=lambda it: (
            PriceEstimate(
                item=it,
                price_tier=PriceTier.BLUE,
                currency="chaos",
                quick_sell=5.0,
                market_price=5.0,
                distinct_sellers=2,
                unverified=False,
            ),
            True,
        ),
        batch_fn=lambda items: [live_est] if items == [item] else [],
    )
    scanner = _FakeInventoryScanner()
    app = _inventory_app(pricer, scanner)
    app._toggle_inventory_hover()
    assert scanner.max_res == -6
    # Simulate one captured Waystone from the scanner tick.
    scanner.events.append(("ws:key1", item, 150, 120))
    app._tick_inventory_hover()

    # Local estimate is shown immediately, before live refinement lands.
    assert scanner.tick_calls >= 1
    entry = app.inventory_items["ws:key1"]
    assert entry["item"] is item
    assert (entry["x"], entry["y"]) == (150, 120)
    assert entry["est"].price_tier == PriceTier.BLUE
    assert entry["est"].market_price == 5.0
    marker = app.inventory_overlay.markers["ws:key1"]
    assert (marker["x"], marker["y"]) == (150, 120)
    assert marker["est"].price_tier == PriceTier.BLUE
    assert app.inventory_overlay.visible is True
    summary = app.lbl_inventory_summary.options.get("text", "")
    assert summary.startswith("Inventaire : 1 Waystone")
    assert "total ≈ 5c" in summary
    assert "cases 0/60" in summary
    assert "Fiable 1 · À vérifier 0" in summary
    assert "file live 1" in summary
    # Background batch launched with searches capped by batch size and quota.
    assert len(pricer.batch_calls) == 1
    batch_items, max_searches, stop_on_error = pricer.batch_calls[0]
    assert batch_items == [item]
    assert max_searches == 1
    assert stop_on_error is False
    # Stash scan state untouched; the inventory batch stays marked busy until
    # its queued result is consumed by the UI.
    assert app._busy is False
    assert app._inventory_live_busy is True

    # The worker posted inventory_estimates; applying it upgrades the marker.
    messages = _drain_inventory_queue(app)
    assert app._inventory_live_busy is False
    assert len(messages) == 1
    kind, payload = messages[0]
    assert kind == "inventory_estimates"
    assert payload["key_by_item_id"] == {id(item): "ws:key1"}
    assert payload["error"] is False
    assert app.inventory_items["ws:key1"]["est"] is live_est
    assert app.inventory_overlay.markers["ws:key1"]["est"] is live_est
    assert app.inventory_overlay.set_estimates_calls[-1] == {"ws:key1": live_est}
    summary = app.lbl_inventory_summary.options.get("text", "")
    assert "total ≈ 30c" in summary
    assert "Fiable 1 · À vérifier 0" in summary
    assert "file live 0" in summary


def test_inventory_summary_counts_unverified_and_converts_display() -> None:
    from waystone_oracle.gui import format_inventory_summary

    item = _make_est(tier=15).item
    ok = _est_for_item(item, tier=PriceTier.GREEN, price=12.0)
    weak = _est_for_item(item, tier=PriceTier.BLUE, price=4.0, unverified=True)
    unknown = _est_for_item(item, tier=PriceTier.UNKNOWN, price=0.0, unverified=True)
    items = {
        "a": {"item": item, "x": 0, "y": 0, "est": ok},
        "b": {"item": item, "x": 1, "y": 0, "est": weak},
        "c": {"item": item, "x": 2, "y": 0, "est": unknown},
    }
    text = format_inventory_summary(items)
    assert text.startswith("Inventaire : 3 Waystones")
    assert "total ≈ 16c" in text
    assert "Fiable 1 · À vérifier 2" in text
    assert "file live 0" in text
    assert format_inventory_summary({}) == ""
    progress = format_inventory_summary(
        items,
        visited_count=52,
        total_cells=60,
        pending_live=2,
        next_batch_seconds=60,
    )
    assert "cases 52/60" in progress
    assert "file live 2 (prochain lot ~60s)" in progress


def test_inventory_clear_resets_items_scanner_overlay_and_summary() -> None:
    item = _make_est(tier=15).item
    pricer = _FakeInventoryPricer()
    scanner = _FakeInventoryScanner()
    app = _inventory_app(pricer, scanner)
    app._toggle_inventory_hover()
    scanner.events.append(("ws:k", item, 10, 20))
    app._tick_inventory_hover()
    assert app.inventory_items
    assert app.inventory_overlay.markers
    assert app.lbl_inventory_summary.options.get("text")

    app._clear_inventory_scan()
    assert app.inventory_items == {}
    assert app.inventory_overlay.markers == {}
    assert app.inventory_overlay.cleared >= 1
    assert app.lbl_inventory_summary.options.get("text") == ""
    assert app._inventory_live_pending == []
    assert app._inventory_live_queued == set()
    assert app._inventory_live_started == set()
    assert app._inventory_live_generation == 1
    assert scanner.reset_calls == 1
    # Hover mode is still active: scanner is re-enabled and overlay stays shown.
    assert scanner.enabled is True
    assert app.inventory_overlay.hidden == 0
    assert "effacé" in app.var_status.value

    # Toggling off hides the overlay; clearing while off hides it again.
    app._toggle_inventory_hover()  # off
    assert app.inventory_overlay.hidden == 1
    app._clear_inventory_scan()
    assert app.inventory_overlay.hidden == 2


def test_inventory_background_refinement_is_deferred_while_busy_and_keeps_local_on_error(
    monkeypatch: Any,
) -> None:
    import waystone_oracle.gui as gui_module

    monkeypatch.setattr(gui_module.threading, "Thread", _SyncThread)
    item = _make_est(tier=16).item
    failing_pricer = _FakeInventoryPricer(
        batch_fn=lambda items: (_ for _ in ()).throw(
            Trade2ApiError("toutes les routes ISP sont en cooldown")
        )
    )
    scanner = _FakeInventoryScanner()
    app = _inventory_app(failing_pricer, scanner)
    app._toggle_inventory_hover()
    app._busy = True
    app._busy_action = "scan"
    scanner.events.append(("ws:k", item, 30, 40))
    app._tick_inventory_hover()
    # Captured & locally marked, but live refinement is deferred while scanning.
    assert app.inventory_items["ws:k"]["est"].price_tier == PriceTier.BLUE
    assert failing_pricer.batch_calls == []
    assert app._inventory_live_pending == ["ws:k"]
    assert app._busy is True
    assert app._busy_action == "scan"

    # Once the stash scan is idle, the next tick launches the queued batch.
    app._busy = False
    app._busy_action = None
    app._tick_inventory_hover()
    assert len(failing_pricer.batch_calls) == 1
    assert app._busy is False  # inventory refinement never touches _busy
    messages = _drain_inventory_queue(app)
    assert len(messages) == 1
    kind, payload = messages[0]
    assert kind == "inventory_estimates"
    assert payload["error"] is True
    assert payload["estimates"] == []
    # API error: local marker/summary kept intact, no crash, not busy anymore.
    assert app.inventory_items["ws:k"]["est"].price_tier == PriceTier.BLUE
    assert app.inventory_overlay.markers["ws:k"]["est"].price_tier == PriceTier.BLUE
    assert "total ≈ 5c" in app.lbl_inventory_summary.options.get("text", "")
    assert app._inventory_live_busy is False


def test_inventory_stale_live_results_after_clear_are_ignored(monkeypatch: Any) -> None:
    import waystone_oracle.gui as gui_module

    monkeypatch.setattr(gui_module.threading, "Thread", _SyncThread)
    item = _make_est(tier=16).item
    live_est = _est_for_item(item, tier=PriceTier.GOLD, price=50.0)
    pricer = _FakeInventoryPricer(batch_fn=lambda items: [live_est])
    scanner = _FakeInventoryScanner()
    app = _inventory_app(pricer, scanner)
    app._toggle_inventory_hover()
    scanner.events.append(("ws:k", item, 30, 40))
    app._tick_inventory_hover()
    # Clear before the queued live result is handled (same thread already posted).
    app._clear_inventory_scan()
    messages = _drain_inventory_queue(app)
    assert len(messages) == 1
    assert messages[0][1]["generation"] == 0
    # Stale payload must not resurrect the cleared item or marker.
    assert app.inventory_items == {}
    assert app.inventory_overlay.markers == {}
    assert app.inventory_overlay.set_estimates_calls == []
    assert app.lbl_inventory_summary.options.get("text") == ""
    assert app._inventory_live_busy is False


def test_inventory_missing_pricer_and_tick_errors_are_safe() -> None:
    scanner = _FakeInventoryScanner()
    app = _inventory_app(None, scanner)
    app.trade_client = None  # missing metadata / league source is fine
    app._toggle_inventory_hover()
    item = _make_est(tier=15).item
    scanner.events.append(("ws:fallback", item, 70, 80))
    app._tick_inventory_hover()
    # No pricer: fallback UNKNOWN local estimate still marks the item.
    entry = app.inventory_items["ws:fallback"]
    assert entry["est"].price_tier == PriceTier.UNKNOWN
    assert entry["est"].unverified is True
    assert "ws:fallback" in app.inventory_overlay.markers
    summary = app.lbl_inventory_summary.options.get("text", "")
    assert "1 Waystone" in summary
    assert "Fiable 0 · À vérifier 1" in summary
    # _pump with no price_batch is a harmless no-op.
    app._pump_inventory_live_refinement()
    assert app._inventory_live_busy is False

    # A scanner.tick exception is reported once and does not crash/reschedule spam.
    scanner.raise_on_tick = RuntimeError("boom")
    app._tick_inventory_hover()
    assert app.errors
    error_count = len(app.errors)
    app._tick_inventory_hover()
    assert len(app.errors) == error_count
    assert app.root.scheduled  # rescheduled normally


def test_hover_scanner_copy_never_triggers_ctrl_c_toast_or_history(
    monkeypatch: Any,
) -> None:
    import waystone_oracle.gui as gui_module

    monkeypatch.setattr(gui_module.threading, "Thread", _SyncThread)
    seq = _patch_clipboard_sequence(monkeypatch, 60)
    watcher = _FakeChordWatcher(armed=False)

    class _HoverPricer:
        def price_waystone(
            self, item: Any, allow_live: bool = True, force_live: bool = False
        ) -> PriceEstimate:
            return _make_est(tier=item.tier, item_id="live")

    app = _polling_clipboard_app(_HoverPricer(), "plain text", watcher)
    app._inventory_hover_enabled = True
    app._inventory_scanner = _FakeInventoryScanner()
    app._inventory_scanner.recent = True
    priced: list[Any] = []
    original_price = app._price_clipboard_item
    app._price_clipboard_item = lambda item: (priced.append(item), original_price(item))[1]

    # Baseline poll remembers clipboard state.
    app._poll_clipboard()
    assert app._last_clipboard_text == "plain text"
    assert app._last_clipboard_seq == 60
    priced.clear()
    app._clipboard_history = []
    app.ui_queue = queue.Queue()

    # Even with a physical Ctrl+C chord armed, the hover scanner's fresh
    # clipboard write is swallowed silently (no toast, no history, no status).
    watcher.armed = True
    seq[0] = 61
    app.root.text = WAYSTONE_CLIPBOARD_TEXT
    before_consume = watcher.consume_calls
    app._poll_clipboard()
    assert priced == []
    assert app.toast.loading == []
    assert app.toast.estimates == []
    assert app.toast.errors == []
    assert app._clipboard_history == []
    assert app.var_status.value == ""
    assert app.ui_queue.empty()
    assert app._last_clipboard_text == WAYSTONE_CLIPBOARD_TEXT
    assert app._last_clipboard_seq == 61
    # The armed physical chord was not consumed by the scanner copy.
    assert watcher.consume_calls == before_consume
    assert watcher.armed is True

    # A real physical Ctrl+C afterwards still works normally.
    app._inventory_scanner.recent = False
    seq[0] = 62
    app._poll_clipboard()
    assert len(priced) == 1
    assert len(app.toast.loading) == 1
    assert watcher.armed is False
    kind, _payload = app.ui_queue.get_nowait()
    assert kind == "clipboard_est"


def test_inventory_close_stops_scanner_and_destroys_overlay() -> None:
    scanner = _FakeInventoryScanner()
    app = _inventory_app(_FakeInventoryPricer(), scanner)
    app.toast = _RecordingToast()
    app.toast.hide = lambda: setattr(app.toast, "hidden", True)  # type: ignore[method-assign]
    app._toggle_inventory_hover()
    app._inventory_live_pending = []
    app._inventory_live_queued = set()
    app._inventory_live_started = set()
    app._inventory_live_busy = False
    aid = app._inventory_hover_after_id
    app._on_close(force_exit=False)
    assert app._closing is True
    assert scanner.enabled is False
    assert scanner.disable_calls >= 1
    assert app._inventory_hover_enabled is False
    assert app.inventory_overlay.destroyed == 1
    assert app.overlay.destroyed == 1
    assert getattr(app.toast, "hidden", False) is True
    assert getattr(app.market_store, "closed", False) is True
    assert app.root.quit_called is True
    assert app.root.destroy_called is True
    if aid is not None:
        assert aid in app.root.cancelled


# ---------------------------------------------------------------------------
# Inventory calibration, global hotkeys, idle auto-hide, warning, list window
# ---------------------------------------------------------------------------


def test_config_inventory_overlay_defaults_merge_and_validation() -> None:
    assert DEFAULT_CONFIG["inventory_overlay"] == {
        "x": 0,
        "y": 0,
        "width": 0,
        "height": 0,
        "cols": 12,
        "rows": 5,
    }
    cfg = normalize_config(DEFAULT_CONFIG)
    assert cfg["inventory_overlay"] == DEFAULT_CONFIG["inventory_overlay"]

    raw = {
        "inventory_overlay": {
            "x": -5,
            "y": "bad",
            "width": -1,
            "height": 0,
            "cols": 0,
            "rows": 99,
            "custom_future": True,
        },
        "custom_future_key": {"keep": True},
        "egress_routes": [
            {"id": "r1", "proxy": "http://user:secret@host:1234", "priority": 1}
        ],
    }
    normalized = normalize_config(raw)
    inv = normalized["inventory_overlay"]
    assert inv["x"] == -5  # monitor left of the primary one
    assert inv["y"] == 0
    assert inv["width"] == 0
    assert inv["height"] == 0
    assert inv["cols"] == 12
    assert inv["rows"] == 5
    assert inv["custom_future"] is True
    assert normalized["custom_future_key"] == {"keep": True}
    # Credentials/routes kept byte-for-byte (no normalization of proxy content).
    assert normalized["egress_routes"] == raw["egress_routes"]

    valid = normalize_config(
        {
            "inventory_overlay": {
                "x": 40,
                "y": 50,
                "width": 700,
                "height": 400,
                "cols": 12,
                "rows": 5,
                "extra": "keep",
            }
        }
    )
    assert valid["inventory_overlay"] == {
        "x": 40,
        "y": 50,
        "width": 700,
        "height": 400,
        "cols": 12,
        "rows": 5,
        "extra": "keep",
    }

    for bad in ("nope", 12, None):
        assert normalize_config({"inventory_overlay": bad})["inventory_overlay"] == (
            DEFAULT_CONFIG["inventory_overlay"]
        )

    project = Path(__file__).resolve().parents[1]
    example_path = project / "config.example.json"
    assert example_path.exists()
    payload = json.loads(example_path.read_text(encoding="utf-8"))
    inv_raw = payload["inventory_overlay"]
    assert inv_raw["cols"] == 12 and inv_raw["rows"] == 5
    assert inv_raw["x"] == 0 and inv_raw["y"] == 0
    assert inv_raw["width"] == 0 and inv_raw["height"] == 0
    live_path = project / "config.json"
    if live_path.exists():
        _assert_runtime_config_file_is_compatible(live_path)


class _FakeInventoryCalibrationWindow:
    instances: list["_FakeInventoryCalibrationWindow"] = []

    def __init__(
        self, root: Any, initial_cfg: dict[str, Any], on_save: Any, **_kwargs: Any
    ) -> None:
        self.root = root
        self.initial_cfg = initial_cfg
        self.on_save = on_save
        self.win = type(
            "FakeCalWin",
            (),
            {
                "winfo_exists": lambda _self: True,
                "destroy": lambda _self: None,
            },
        )()
        self.instances.append(self)


def _uncalibrated_inventory_app(scanner: Any = None) -> WaystoneOracleApp:
    return _inventory_app(
        _FakeInventoryPricer(),
        scanner,
        config={
            "thresholds": {"max_res_brick_max": -6},
            "max_auto_searches_per_scan": 6,
            "league": "Standard",
        },
    )


def test_inventory_calibration_required_save_auto_enable_and_cancel(
    monkeypatch: Any,
) -> None:
    import waystone_oracle.gui as gui_module

    _FakeInventoryCalibrationWindow.instances = []
    monkeypatch.setattr(
        gui_module, "InventoryCalibrationWindow", _FakeInventoryCalibrationWindow
    )

    app = _uncalibrated_inventory_app(scanner=None)
    saved_calls: list[bool] = []
    app._save_config_safe = lambda *a, **k: (saved_calls.append(True), True)[1]
    app._toggle_inventory_hover()
    # No calibration: do not create/start scanner, show message + calibration.
    assert app._inventory_hover_enabled is False
    assert app._inventory_scanner is None
    assert app.var_status.value == gui_module.INVENTORY_CALIBRATION_REQUIRED_TEXT
    assert len(_FakeInventoryCalibrationWindow.instances) == 1
    cal = _FakeInventoryCalibrationWindow.instances[0]
    assert cal.initial_cfg["cols"] == 12 and cal.initial_cfg["rows"] == 5

    # Saving a region persists it, updates overlay, and auto-starts hover mode.
    region_payload = {
        "x": 10,
        "y": 20,
        "width": 600,
        "height": 250,
        "cols": 12,
        "rows": 5,
    }
    cal.on_save(region_payload)
    assert app.config["inventory_overlay"] == region_payload
    assert saved_calls
    assert app.inventory_overlay.region is not None
    assert app.inventory_overlay.set_region_calls
    assert app._inventory_hover_enabled is True
    assert app._inventory_scanner is not None
    assert app._inventory_scanner.enabled is True
    assert app.inventory_overlay.visible is True
    assert app.var_status.value == gui_module.INVENTORY_MODE_STATUS_TEXT
    provider_region = app._inventory_grid_provider()
    assert provider_region is not None
    assert (provider_region.x, provider_region.y) == (10, 20)
    assert (provider_region.width, provider_region.height) == (600, 250)
    assert (provider_region.cols, provider_region.rows) == (12, 5)

    # Calibration cancelled: hover stays off and no scanner starts.
    _FakeInventoryCalibrationWindow.instances = []
    app2 = _uncalibrated_inventory_app(scanner=None)
    app2._toggle_inventory_hover()
    assert app2._inventory_hover_enabled is False
    assert app2._inventory_scanner is None
    assert app2.var_status.value == gui_module.INVENTORY_CALIBRATION_REQUIRED_TEXT
    assert len(_FakeInventoryCalibrationWindow.instances) == 1
    assert app2.btn_inventory_hover.options.get("text", "Survol inventaire : OFF") == (
        "Survol inventaire : OFF"
    )

    # Recalibrating while active updates region and keeps hover enabled.
    _FakeInventoryCalibrationWindow.instances = []
    scanner = _FakeInventoryScanner()
    app3 = _inventory_app(_FakeInventoryPricer(), scanner)
    app3._toggle_inventory_hover()
    assert app3._inventory_hover_enabled is True
    app3._open_inventory_calibration()
    assert len(_FakeInventoryCalibrationWindow.instances) == 1
    recal = _FakeInventoryCalibrationWindow.instances[0]
    recal.on_save(
        {"x": 5, "y": 6, "width": 800, "height": 300, "cols": 12, "rows": 5}
    )
    assert app3.config["inventory_overlay"]["width"] == 800
    assert app3._inventory_hover_enabled is True
    assert scanner.enabled is True
    provider3 = app3._inventory_grid_provider()
    assert provider3 is not None and provider3.width == 800
    assert "calibr" in app3.var_status.value.lower()


def test_inventory_cell_key_capture_update_clear_and_list_selection() -> None:
    item = _make_est(tier=15).item
    scanner = _FakeInventoryScanner()
    pricer = _FakeInventoryPricer()
    app = _inventory_app(pricer, scanner)
    app.var_status = _InvVar("")
    app._toggle_inventory_hover()
    scanner.events.append(("cell:2,1", item, 333, 222))
    app._tick_inventory_hover()
    entry = app.inventory_items["cell:2,1"]
    assert (entry["x"], entry["y"]) == (333, 222)
    assert app.inventory_overlay.markers["cell:2,1"]["x"] == 333
    assert app.inventory_overlay.markers["cell:2,1"]["y"] == 222

    # Second cell item for list ordering.
    item2 = _make_est(tier=16).item
    scanner.events.append(("cell:0,0", item2, 111, 100))
    app._tick_inventory_hover()
    assert set(app.inventory_items) == {"cell:2,1", "cell:0,0"}

    # Headless fake list window / tree / summary var.
    class _FakeListTree:
        def __init__(self) -> None:
            self.rows: list[tuple[str, Any, Any]] = []
            self._selection: tuple[str, ...] = ()

        def get_children(self) -> tuple[str, ...]:
            return tuple(iid for iid, _values, _tags in self.rows)

        def delete(self, iid: str) -> None:
            self.rows = [r for r in self.rows if r[0] != iid]

        def insert(
            self,
            _parent: str,
            _index: Any,
            iid: str | None = None,
            values: Any = (),
            tags: Any = (),
        ) -> str:
            self.rows.append((str(iid), tuple(values), tuple(tags)))
            return str(iid)

        def selection(self) -> tuple[str, ...]:
            return self._selection

        def selection_set(self, *items: str) -> None:
            self._selection = tuple(items)

        def selection_remove(self, *_items: str) -> None:
            self._selection = ()

    fake_win = type("FakeListWin", (), {"winfo_exists": lambda _self: True})()
    list_tree = _FakeListTree()
    summary_var = _InvVar("")
    app._inventory_list_window = fake_win
    app._inventory_list_tree = list_tree
    app._inventory_list_summary_var = summary_var
    app._inventory_list_selected_key = "cell:2,1"
    app._refresh_inventory_list()
    assert [row[0] for row in list_tree.rows] == ["cell:0,0", "cell:2,1"]
    assert list_tree._selection == ("cell:2,1",)
    assert summary_var.value.startswith("Liste inventaire : 2 Waystones")
    assert "total ≈" in summary_var.value

    # Selecting a row shows that item's estimate in the main detail panel.
    shown: list[Any] = []
    app._show_detail = lambda est, ctx=None: shown.append((est, ctx))
    app._update_selection_summary = lambda *_a, **_k: None

    class _MainTree:
        def selection(self) -> tuple[str, ...]:
            return ()

        def selection_remove(self, *_a: Any) -> None:
            pass

    app.tree = _MainTree()
    list_tree._selection = ("cell:0,0",)
    app._on_inventory_list_select()
    assert shown and shown[-1][0] is app.inventory_items["cell:0,0"]["est"]
    assert app._inventory_list_selected_key == "cell:0,0"

    # Clear empties items/markers and refreshes list to zero rows.
    app._clear_inventory_scan()
    assert app.inventory_items == {}
    assert app.inventory_overlay.markers == {}
    app._refresh_inventory_list()
    assert list_tree.rows == []
    assert summary_var.value == "Liste inventaire : 0 Waystone"


def test_hotkey_drain_actions_toggle_clear_and_closing() -> None:
    import waystone_oracle.gui as gui_module

    class _FakeActionWatcher:
        def __init__(self) -> None:
            self.actions: list[str] = []
            self.drain_calls = 0
            self.raise_on_drain = False

        def drain_actions(self) -> list[str]:
            self.drain_calls += 1
            if self.raise_on_drain:
                raise RuntimeError("drain boom")
            out = list(self.actions)
            self.actions = []
            return out

    watcher = _FakeActionWatcher()
    app = _inventory_app(_FakeInventoryPricer(), _FakeInventoryScanner())
    app._hotkey_watcher = watcher
    app._hotkey_actions_after_id = None

    watcher.actions = ["inventory_toggle"]
    app._poll_hotkey_actions()
    assert app._inventory_hover_enabled is True
    assert app._inventory_scanner.enabled is True
    assert watcher.drain_calls == 1
    scheduled = app.root.scheduled[-1]
    assert scheduled[0] == gui_module.HOTKEY_ACTION_POLL_MS
    assert scheduled[1] == app._poll_hotkey_actions

    # Capture an item then clear via hotkey.
    item = _make_est(tier=15).item
    app._inventory_scanner.events.append(("cell:0,0", item, 10, 10))
    app._tick_inventory_hover()
    assert app.inventory_items
    watcher.actions = ["inventory_clear"]
    app._poll_hotkey_actions()
    assert app.inventory_items == {}
    assert app.inventory_overlay.markers == {}
    assert app._inventory_hover_enabled is True

    # Unknown action is ignored; drain exception is harmless and reschedules.
    watcher.actions = ["bogus"]
    app._poll_hotkey_actions()
    assert app._inventory_hover_enabled is True
    watcher.raise_on_drain = True
    before = len(app.root.scheduled)
    app._poll_hotkey_actions()
    assert len(app.root.scheduled) == before + 1
    assert any("raccourcis globaux" in err for err in app.errors)

    # Closing ignores pending actions and does not reschedule.
    watcher.raise_on_drain = False
    app._inventory_hover_enabled = False
    watcher.actions = ["inventory_toggle"]
    app._closing = True
    before = len(app.root.scheduled)
    app._poll_hotkey_actions()
    assert app._inventory_hover_enabled is False
    assert len(app.root.scheduled) == before
    assert watcher.actions  # untouched when closing


def test_inventory_idle_auto_hide_and_reset_on_capture(monkeypatch: Any) -> None:
    import waystone_oracle.gui as gui_module

    monkeypatch.setattr(gui_module.threading, "Thread", _SyncThread)
    item = _make_est(tier=15).item
    live_est = _est_for_item(item, tier=PriceTier.GOLD, price=30.0)
    pricer = _FakeInventoryPricer(batch_fn=lambda items: [live_est])
    scanner = _FakeInventoryScanner()
    app = _inventory_app(pricer, scanner)
    clock = [1000.0]
    app._inventory_now = lambda: clock[0]
    app._toggle_inventory_hover()
    assert app.inventory_overlay.visible is True
    assert app.root.scheduled
    # Idle tick (~500ms) is scheduled while hover is enabled.
    assert any(
        ms == gui_module.INVENTORY_IDLE_TICK_MS and cb == app._tick_inventory_idle
        for ms, cb in app.root.scheduled
    )
    idle_aid = app._inventory_idle_after_id
    assert idle_aid is not None

    assert app._check_inventory_idle(now=1007.0) is False
    assert app.inventory_overlay.visible is True
    assert app._check_inventory_idle(now=1008.0) is True
    assert app.inventory_overlay.visible is False
    assert app.inventory_overlay.markers == {}

    # A new capture shows the overlay again and resets the idle timer.
    clock[0] = 1010.0
    scanner.events.append(("cell:1,0", item, 222, 111))
    app._tick_inventory_hover()
    assert app.inventory_overlay.visible is True
    assert app._inventory_last_capture_at == 1010.0
    assert "cell:1,0" in app.inventory_overlay.markers

    # Background live estimates do not reset the capture timer.
    app._handle_inventory_estimates(
        {
            "generation": 0,
            "estimates": [live_est],
            "key_by_item_id": {id(item): "cell:1,0"},
        }
    )
    assert app._inventory_last_capture_at == 1010.0
    assert app._check_inventory_idle(now=1017.0) is False
    assert app._check_inventory_idle(now=1018.0) is True
    assert app.inventory_overlay.visible is False
    # Markers are retained in memory while hidden and reappear on next capture.
    assert app.inventory_overlay.markers["cell:1,0"]["est"] is live_est
    clock[0] = 1020.0
    scanner.events.append(("cell:1,0", item, 222, 111))
    app._tick_inventory_hover()
    assert app.inventory_overlay.visible is True

    # Toggling off cancels the idle timer and hides the overlay.
    app._toggle_inventory_hover()
    assert app._inventory_idle_after_id is None
    assert idle_aid in app.root.cancelled or app._inventory_idle_after_id is None
    assert app.inventory_overlay.visible is False
    assert app.inventory_items  # data kept until clear


def test_inventory_timeout_warning_threshold_once_and_reset() -> None:
    import waystone_oracle.gui as gui_module

    item = _make_est(tier=15).item
    scanner = _FakeInventoryScanner()
    scanner.timeout_streak = 0
    app = _inventory_app(_FakeInventoryPricer(), scanner)
    clock = [100.0]
    app._inventory_now = lambda: clock[0]
    app._toggle_inventory_hover()
    assert app.var_status.value == gui_module.INVENTORY_MODE_STATUS_TEXT

    scanner.timeout_streak = 5
    app._tick_inventory_hover()
    assert app._inventory_timeout_warned is False
    assert app.var_status.value == gui_module.INVENTORY_MODE_STATUS_TEXT

    scanner.timeout_streak = 6
    app._tick_inventory_hover()
    assert app._inventory_timeout_warned is True
    assert app.var_status.value == gui_module.INVENTORY_TIMEOUT_WARNING_TEXT
    assert "Aucune copie reçue" in app.var_status.value

    # No spam: subsequent timeout ticks leave status untouched.
    app.var_status.value = "sentinel"
    app._tick_inventory_hover()
    assert app.var_status.value == "sentinel"

    # A capture resets the warning and sets the capture clock.
    clock[0] = 200.0
    scanner.events.append(("cell:0,0", item, 50, 50))
    app._tick_inventory_hover()
    assert app._inventory_timeout_warned is False
    assert app._inventory_last_capture_at == 200.0

    # Recent capture suppresses warning even with high streak.
    scanner.timeout_streak = 6
    clock[0] = 201.0
    app._tick_inventory_hover()
    assert app._inventory_timeout_warned is False

    # After 8s without capture the warning can fire once again.
    clock[0] = 210.0
    app._tick_inventory_hover()
    assert app._inventory_timeout_warned is True
    assert app.var_status.value == gui_module.INVENTORY_TIMEOUT_WARNING_TEXT

    # Toggling off resets warning state.
    app._toggle_inventory_hover()
    assert app._inventory_timeout_warned is False
    app._toggle_inventory_hover()
    scanner.timeout_streak = 0
    assert app._inventory_timeout_warned is False


# ---------------------------------------------------------------------------
# ISP-only background cache warmer (GUI tick + settings persistence)
# ---------------------------------------------------------------------------


class _FakeWarmCachePricer:
    def __init__(
        self,
        responses: list[tuple[int, str]] | None = None,
        *,
        error: Exception | None = None,
    ) -> None:
        self.responses = list(responses or [])
        self.error = error
        self.calls = 0

    def warm_cache_pass(self) -> tuple[int, str]:
        self.calls += 1
        if self.error is not None:
            raise self.error
        if self.responses:
            return self.responses.pop(0)
        return (0, "Veille cache ISP : cache à jour")


class _LegacyWarmerPricer:
    def __init__(
        self,
        *,
        batch_result: tuple[int, str] = (1, "Veille ancres : ancre rafraîchie"),
        one_result: tuple[bool, str] = (True, "Veille ancres : ancre rafraîchie"),
    ) -> None:
        self.batch_result = batch_result
        self.one_result = one_result
        self.batch_calls = 0
        self.one_calls = 0

    def warm_stale_anchors(self) -> tuple[int, str]:
        self.batch_calls += 1
        return self.batch_result

    def warm_one_stale_anchor(self) -> tuple[bool, str]:
        self.one_calls += 1
        return self.one_result


def _warmer_app(
    pricer: Any,
    *,
    config: dict[str, Any] | None = None,
    warmer_enabled: bool = True,
    busy: bool = False,
    warmer_busy: bool = False,
) -> WaystoneOracleApp:
    app = object.__new__(WaystoneOracleApp)
    app._closing = False
    app._busy = busy
    app._warmer_busy = warmer_busy
    app._warmer_batch_done = False
    app._warmer_status_notified = ""
    app.var_warmer = _InvVar(warmer_enabled)
    app.var_status = _InvVar("Prêt.")
    app.config = dict(config) if config is not None else {}
    app.root = _InvRoot()
    app.ui_queue = queue.Queue()
    app.pricer = pricer
    app.errors = []
    app._report_ui_error = lambda context, exc: app.errors.append(f"{context}:{exc}")
    # Keep these warmer unit tests deterministic even when the game is focused.
    app._game_is_foreground = lambda: False
    return app


def _warmer_messages(app: WaystoneOracleApp) -> list[tuple[str, Any]]:
    messages: list[tuple[str, Any]] = []
    while True:
        try:
            messages.append(app.ui_queue.get_nowait())
        except queue.Empty:
            return messages


def test_warmer_tick_calls_warm_cache_pass_and_reschedules_default_interval(
    monkeypatch: Any,
) -> None:
    import waystone_oracle.gui as gui_module

    monkeypatch.setattr(gui_module.threading, "Thread", _SyncThread)
    msg = "Veille cache ISP : 3 job(s) (2 ancres, 1 site)"
    pricer = _FakeWarmCachePricer([(3, msg)])
    app = _warmer_app(pricer)

    app._tick_anchor_warmer()

    assert pricer.calls == 1
    assert _warmer_messages(app) == [("warmer_done", msg)]
    assert app._warmer_busy is False
    assert app.root.scheduled[-1] == (120000, app._tick_anchor_warmer)


def test_warmer_tick_no_spam_up_to_date_and_pause_once(monkeypatch: Any) -> None:
    import waystone_oracle.gui as gui_module

    monkeypatch.setattr(gui_module.threading, "Thread", _SyncThread)
    pause_msg = "Veille cache ISP : en attente (quota routes)"
    pricer = _FakeWarmCachePricer(
        [
            (0, "Veille cache ISP : cache à jour"),
            (0, "Veille cache ISP : cache à jour"),
            (0, pause_msg),
            (0, pause_msg),
            (2, "Veille cache ISP : 2 job(s)"),
            (0, pause_msg),
        ]
    )
    app = _warmer_app(pricer)

    # Up-to-date cache: no UI notification, just reschedule.
    app._tick_anchor_warmer()
    assert _warmer_messages(app) == []
    app._tick_anchor_warmer()
    assert _warmer_messages(app) == []

    # Pause/attente message shown once, not repeated every tick.
    app._tick_anchor_warmer()
    assert _warmer_messages(app) == [("status", pause_msg)]
    app._tick_anchor_warmer()
    assert _warmer_messages(app) == []

    # Jobs done resets the pause notice and reports warmer_done.
    app._tick_anchor_warmer()
    assert _warmer_messages(app) == [("warmer_done", "Veille cache ISP : 2 job(s)")]
    assert pricer.calls == 5

    # A new pause after work gets notified again.
    app._tick_anchor_warmer()
    assert _warmer_messages(app) == [("status", pause_msg)]


def test_warmer_tick_guards_disabled_busy_and_closing(monkeypatch: Any) -> None:
    import waystone_oracle.gui as gui_module

    monkeypatch.setattr(gui_module.threading, "Thread", _SyncThread)

    disabled = _FakeWarmCachePricer([(1, "should not run")])
    app = _warmer_app(disabled, warmer_enabled=False)
    app._tick_anchor_warmer()
    assert disabled.calls == 0
    assert _warmer_messages(app) == []
    assert app.root.scheduled[-1] == (120000, app._tick_anchor_warmer)

    busy_pricer = _FakeWarmCachePricer([(1, "should not run")])
    app = _warmer_app(busy_pricer, busy=True)
    app._tick_anchor_warmer()
    assert busy_pricer.calls == 0
    assert app.root.scheduled[-1] == (120000, app._tick_anchor_warmer)

    busy_warmer = _FakeWarmCachePricer([(1, "should not run")])
    app = _warmer_app(busy_warmer, warmer_busy=True)
    app._tick_anchor_warmer()
    assert busy_warmer.calls == 0
    assert app.root.scheduled[-1] == (120000, app._tick_anchor_warmer)

    closing_pricer = _FakeWarmCachePricer([(1, "should not run")])
    app = _warmer_app(closing_pricer)
    app._closing = True
    app._tick_anchor_warmer()
    assert closing_pricer.calls == 0
    assert app.root.scheduled == []
    assert _warmer_messages(app) == []


def test_warmer_tick_falls_back_to_legacy_methods_when_new_absent(
    monkeypatch: Any,
) -> None:
    import waystone_oracle.gui as gui_module

    monkeypatch.setattr(gui_module.threading, "Thread", _SyncThread)
    legacy = _LegacyWarmerPricer()
    app = _warmer_app(legacy)

    app._tick_anchor_warmer()
    assert legacy.batch_calls == 1
    assert legacy.one_calls == 0
    assert _warmer_messages(app) == [
        ("warmer_done", "Veille ancres : ancre rafraîchie")
    ]

    app._tick_anchor_warmer()
    assert legacy.batch_calls == 1
    assert legacy.one_calls == 1
    assert _warmer_messages(app) == [
        ("warmer_done", "Veille ancres : ancre rafraîchie")
    ]
    assert app.root.scheduled[-1] == (120000, app._tick_anchor_warmer)

    # Legacy first pass reporting pause is shown as status.
    legacy_pause = _LegacyWarmerPricer(batch_result=(0, "Veille ancres en pause"))
    app_pause = _warmer_app(legacy_pause)
    app_pause._tick_anchor_warmer()
    assert _warmer_messages(app_pause) == [
        ("status", "Veille ancres en pause")
    ]


def test_warmer_tick_error_custom_interval_and_invalid_interval(
    monkeypatch: Any,
) -> None:
    import waystone_oracle.gui as gui_module

    monkeypatch.setattr(gui_module.threading, "Thread", _SyncThread)
    pricer = _FakeWarmCachePricer(error=RuntimeError("boom"))
    app = _warmer_app(pricer, config={"warmer_interval_seconds": 240})

    app._tick_anchor_warmer()
    assert _warmer_messages(app) == [
        ("status", "Veille cache ISP en pause : boom")
    ]
    assert app._warmer_busy is False
    assert app.root.scheduled[-1] == (240000, app._tick_anchor_warmer)

    bad = _warmer_app(
        _FakeWarmCachePricer([(0, "cache à jour")]),
        config={"warmer_interval_seconds": "bad"},
    )
    bad._tick_anchor_warmer()
    assert bad.root.scheduled[-1] == (120000, bad._tick_anchor_warmer)


def test_settings_save_persists_warmer_fields() -> None:
    app = object.__new__(WaystoneOracleApp)
    app._closing = False
    app._active_tab = "~price 1 mirror"
    app.config = normalize_config(
        {
            "stash_tabs": ["~price 1 mirror"],
            "league": "Standard",
            "display_currency": "chaos",
        }
    )
    app.var_account = _InvVar("Test#1")
    app.var_league = _InvVar("Standard")
    app.var_clipboard = _InvVar(True)
    app.var_warmer = _InvVar(True)
    app.var_warmer_interval = _InvVar("180")
    app.var_warmer_max_anchors = _InvVar("5")
    app.var_warmer_site_refresh = _InvVar("4")
    app.var_warmer_isp_only = _InvVar(False)
    app.var_auto_searches = _InvVar("12")
    app.var_exact_min = _InvVar("10")
    app.var_div_manual = _InvVar("22.3")
    app.var_grid = _InvVar("24x24")
    app.var_display_currency = _InvVar("chaos")
    app.var_status = _InvVar("")
    app.trade_client = type("FakeTradeClient", (), {"metadata": None})()
    app.overlay = type("FakeOverlay", (), {"update_config": lambda self, _cfg: None})()
    app._configured_tabs = lambda: ["~price 1 mirror"]
    app._save_config_safe = lambda: True
    app._sync_overlay_tabs = lambda: None
    app._rebuild_tab_buttons = lambda: None
    app._broadcast_display_preferences = lambda: None
    app._display_currency = lambda: "chaos"
    app._refresh_rendered_prices = lambda: None
    app._refresh_table_stats = lambda: None
    app._report_ui_error = lambda *_args, **_kwargs: None

    assert app._save_ui_config(silent=True) is True
    assert app.config["warmer_interval_seconds"] == 180
    assert app.config["warmer_max_anchors_per_pass"] == 5
    assert app.config["warmer_site_refresh_per_pass"] == 4
    assert app.config["warmer_use_isp_only"] is False

    # Invalid / out-of-range fields fall back to safe values.
    app.var_warmer_interval = _InvVar("5")
    app.var_warmer_max_anchors = _InvVar("0")
    app.var_warmer_site_refresh = _InvVar("-2")
    assert app._save_ui_config(silent=True) is True
    assert app.config["warmer_interval_seconds"] == 60
    assert app.config["warmer_max_anchors_per_pass"] == 5
    assert app.config["warmer_site_refresh_per_pass"] == 4


# ---------------------------------------------------------------------------
# External IP onboarding + proxy manager (headless-safe helpers and methods)
# ---------------------------------------------------------------------------


def test_onboarding_config_defaults_normalization_and_files() -> None:
    assert DEFAULT_CONFIG["onboarding_completed"] is False
    assert normalize_config({})["onboarding_completed"] is False
    assert normalize_config({"onboarding_completed": "yes"})["onboarding_completed"] is False
    assert normalize_config({"onboarding_completed": None})["onboarding_completed"] is False
    assert normalize_config({"onboarding_completed": True})["onboarding_completed"] is True
    assert normalize_config({"onboarding_completed": 1})["onboarding_completed"] is True
    assert normalize_config({"onboarding_completed": 0})["onboarding_completed"] is False

    routes = [
        {
            "id": "isp-1",
            "proxy": "http://alice:TopSecretPw123@203.0.113.10:50100",
            "priority": 1,
            "dedicated": True,
        },
        {"id": "direct", "proxy": "", "priority": 10},
    ]
    cfg = normalize_config(
        {
            "onboarding_completed": True,
            "egress_routes": routes,
            "multi_ip_enabled": True,
            "credential_keep": {"token": "abc"},
            "thresholds": {"tier_gray_max_chaos": 2.5},
            "warmer_interval_seconds": 180,
        }
    )
    assert cfg["onboarding_completed"] is True
    assert cfg["egress_routes"] == routes
    assert cfg["multi_ip_enabled"] is True
    assert cfg["credential_keep"] == {"token": "abc"}
    assert cfg["thresholds"]["tier_gray_max_chaos"] == 2.5
    assert cfg["thresholds"]["min_distinct_sellers"] == 3
    assert cfg["warmer_interval_seconds"] == 180

    project = Path(__file__).resolve().parents[1]
    example_path = project / "config.example.json"
    assert example_path.exists()
    example = json.loads(example_path.read_text(encoding="utf-8"))
    assert example["onboarding_completed"] is False
    live_path = project / "config.json"
    if live_path.exists():
        _assert_runtime_config_file_is_compatible(live_path)


def test_onboarding_decision_and_proxy_feedback_helpers() -> None:
    assert ONBOARDING_DELAY_MS == 400
    assert (
        should_show_onboarding(
            {"onboarding_completed": False, "egress_routes": []}, False, False
        )
        is True
    )
    assert (
        should_show_onboarding(
            {"onboarding_completed": True, "egress_routes": []}, False, False
        )
        is False
    )
    ext_route = {
        "id": "isp-1",
        "proxy": "http://alice:TopSecretPw123@203.0.113.10:50100",
        "priority": 1,
        "dedicated": True,
    }
    assert (
        should_show_onboarding(
            {"onboarding_completed": False, "egress_routes": [ext_route]}, False, False
        )
        is False
    )
    assert (
        should_show_onboarding(
            {"onboarding_completed": False, "egress_routes": []}, True, False
        )
        is False
    )
    assert (
        should_show_onboarding(
            {"onboarding_completed": False, "egress_routes": []}, False, True
        )
        is False
    )

    secret = "TopSecretPw123"
    parsed = proxy_setup.parse_proxy_lines(
        f"203.0.113.10:50100:alice:{secret}\n"
        "not-a-proxy\n"
        f"socks5://bob:{secret}@203.0.113.11:1080"
    )
    assert len(parsed.specs) == 1
    assert parsed.errors
    feedback = format_proxy_parse_feedback(parsed)
    errors = format_proxy_parse_errors(parsed)
    assert "1 IP(s) détectée(s)" in feedback
    assert "erreur" in feedback
    assert secret not in feedback
    assert secret not in errors

    class _FakeResult:
        specs = ["a", "b"]
        errors = ["Ligne 3 : proxy SOCKS non pris en charge"]
        duplicates = 1

    assert (
        format_proxy_parse_feedback(_FakeResult())
        == "2 IP(s) détectée(s), 1 erreur, 1 doublon"
    )
    assert "Ligne 3" in format_proxy_parse_errors(_FakeResult())
    assert format_proxy_parse_errors(_FakeResult()) == "Ligne 3 : proxy SOCKS non pris en charge"


def test_proxy_add_plan_and_masked_route_rows_never_leak_passwords() -> None:
    secret_a = "TopSecretPw123"
    secret_b = "AnotherSecretPw456"
    base_routes = [{"id": "direct", "proxy": "", "priority": 10}]
    parsed = proxy_setup.parse_proxy_lines(
        f"203.0.113.10:50100:alice:{secret_a}\n"
        f"http://bob:{secret_b}@203.0.113.11:50100"
    )
    assert len(parsed.specs) == 2
    new_routes, added, duplicates = plan_proxy_add(base_routes, parsed)
    assert added == 2
    assert duplicates == 0
    ids = [str(r.get("id")) for r in new_routes]
    assert "direct" in ids
    assert len([i for i in ids if i.startswith("isp-")]) == 2
    externals = [r for r in new_routes if proxy_setup.is_external_route(r)]
    assert len(externals) == 2
    assert all(r.get("priority") == 1 and r.get("dedicated") is True for r in externals)
    direct = next(r for r in new_routes if r.get("id") == "direct")
    assert direct["priority"] == 10

    rows = proxy_route_rows(new_routes)
    serialized = json.dumps(rows)
    assert secret_a not in serialized
    assert secret_b not in serialized
    assert len([r for r in rows if r["deletable"]]) == 2
    direct_rows = [r for r in rows if not r["deletable"]]
    assert len(direct_rows) == 1
    assert direct_rows[0]["proxy"] == "connexion locale de secours"
    assert direct_rows[0]["kind"] == "directe"

    again, added_again, duplicates_again = plan_proxy_add(new_routes, parsed)
    assert added_again == 0
    assert duplicates_again == 2
    assert again == new_routes


def test_apply_egress_routes_update_rebuilds_runtime_and_rolls_back(
    monkeypatch: Any, tmp_path: Path
) -> None:
    import copy

    import waystone_oracle.gui as gui_module

    app = object.__new__(WaystoneOracleApp)
    app.config = normalize_config(
        {
            "egress_routes": [{"id": "direct", "proxy": "", "priority": 10}],
            "multi_ip_enabled": False,
            "credential_keep": "yes",
            "thresholds": {"min_distinct_sellers": 5},
            "stash": {"grid_type": "12x12"},
        }
    )
    app.cache_dir = tmp_path
    app._busy = False
    app._closing = False
    app._on_rate_wait = lambda *args: None
    app._refresh_routes_status = lambda: None
    app._report_ui_error = lambda *args: None
    app.var_proxy_summary = _InvVar("")
    app.var_diag_proxy_summary = _InvVar("")
    saved_snapshots: list[dict[str, Any]] = []
    app._save_config_safe = (
        lambda: saved_snapshots.append(copy.deepcopy(app.config)) or True
    )
    old_limiter = object()
    old_client = object()
    old_store = object()
    app.rate_limiter = old_limiter
    app.trade_client = old_client
    app.pricer = type(
        "FakePricer", (), {"trade_client": old_client, "store": old_store}
    )()

    pools: list[Any] = []
    clients: list[Any] = []

    class FakeClient:
        def __init__(self, config: Any, cache_dir: Any, rate_limiter: Any = None) -> None:
            self.config = config
            self.cache_dir = cache_dir
            self.rate_limiter = rate_limiter
            clients.append(self)

    def fake_build(config: Any, cache_dir: Any, on_wait: Any = None) -> Any:
        pool = (
            "pool",
            tuple(r.get("id") for r in config.get("egress_routes", [])),
            bool(config.get("multi_ip_enabled")),
        )
        pools.append(pool)
        return pool

    monkeypatch.setattr(gui_module, "build_egress_pool", fake_build)
    monkeypatch.setattr(gui_module, "Trade2Client", FakeClient)

    routes = [
        {
            "id": "isp-1",
            "proxy": "http://alice:TopSecretPw123@203.0.113.10:50100",
            "priority": 1,
            "dedicated": True,
        },
        {"id": "direct", "proxy": "", "priority": 10},
    ]
    ok, msg = app._apply_egress_routes_update(routes)
    assert ok is True
    assert "1 IP externe" in msg
    assert app.config["egress_routes"] == routes
    assert app.config["multi_ip_enabled"] is True
    assert app.config["credential_keep"] == "yes"
    assert app.config["thresholds"]["min_distinct_sellers"] == 5
    assert app.config["stash"]["grid_type"] == "12x12"
    assert app.rate_limiter is pools[-1]
    assert app.trade_client is clients[-1]
    assert app.trade_client.rate_limiter is app.rate_limiter
    assert app.pricer.trade_client is clients[-1]
    assert app.pricer.store is old_store
    assert len(saved_snapshots) == 1
    assert saved_snapshots[-1]["egress_routes"] == routes
    assert "1 IP externe" in app.var_proxy_summary.value
    assert "TopSecretPw123" not in app.var_proxy_summary.value
    assert app.var_diag_proxy_summary.value == app.var_proxy_summary.value

    # Removing every external route switches multi-IP back off, direct preserved.
    ok_direct, msg_direct = app._apply_egress_routes_update(
        [{"id": "direct", "proxy": "", "priority": 10}]
    )
    assert ok_direct is True
    assert app.config["multi_ip_enabled"] is False
    assert [r["id"] for r in app.config["egress_routes"]] == ["direct"]
    assert len(saved_snapshots) == 2

    # Busy app refuses any route change before touching config/runtime.
    app._busy = True
    pool_count = len(pools)
    config_before_busy = copy.deepcopy(app.config)
    ok_busy, msg_busy = app._apply_egress_routes_update(routes)
    assert ok_busy is False
    assert "analyse" in msg_busy
    assert len(pools) == pool_count
    assert app.config == config_before_busy
    app._busy = False

    # Build failure rolls back config and leaves runtime untouched.
    config_before = copy.deepcopy(app.config)
    limiter_before = app.rate_limiter
    client_before = app.trade_client
    pricer_client_before = app.pricer.trade_client
    saves_before = len(saved_snapshots)

    def failing_build(config: Any, cache_dir: Any, on_wait: Any = None) -> Any:
        raise RuntimeError("pool boom")

    monkeypatch.setattr(gui_module, "build_egress_pool", failing_build)
    ok_fail, msg_fail = app._apply_egress_routes_update(routes)
    assert ok_fail is False
    assert "pool boom" in msg_fail
    assert app.config == config_before
    assert app.config["egress_routes"] == [{"id": "direct", "proxy": "", "priority": 10}]
    assert app.config["multi_ip_enabled"] is False
    assert app.rate_limiter is limiter_before
    assert app.trade_client is client_before
    assert app.pricer.trade_client is pricer_client_before
    assert len(saved_snapshots) == saves_before

    # Client constructor failure after pool build also rolls back.
    monkeypatch.setattr(gui_module, "build_egress_pool", fake_build)

    def failing_client(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("client boom")

    monkeypatch.setattr(gui_module, "Trade2Client", failing_client)
    ok_fail2, msg_fail2 = app._apply_egress_routes_update(routes)
    assert ok_fail2 is False
    assert "client boom" in msg_fail2
    assert app.config == config_before
    assert app.rate_limiter is limiter_before
    assert app.trade_client is client_before
    assert app.pricer.trade_client is pricer_client_before
    assert len(saved_snapshots) == saves_before


def _wizard_app_fixture() -> tuple[WaystoneOracleApp, list[dict[str, Any]], list[Any], list[tuple[str, bool]]]:
    import copy

    app = object.__new__(WaystoneOracleApp)
    app.config = normalize_config(
        {
            "onboarding_completed": False,
            "egress_routes": [{"id": "direct", "proxy": "", "priority": 10}],
            "multi_ip_enabled": False,
            "credential_keep": "yes",
        }
    )
    app.var_status = _InvVar("")
    app._closed = 0
    saved: list[dict[str, Any]] = []
    app._save_config_safe = (
        lambda: saved.append(copy.deepcopy(app.config)) or True
    )
    app._close_onboarding = lambda: setattr(app, "_closed", app._closed + 1)
    statuses: list[tuple[str, bool]] = []
    app._set_onboarding_status = lambda text, ok: statuses.append((text, ok))
    updates: list[Any] = []

    def fake_apply(routes: Any) -> tuple[bool, str]:
        updates.append(routes)
        proxy_setup.merge_routes_into_config(app.config, routes)
        return True, "ok"

    app._apply_egress_routes_update = fake_apply
    return app, saved, updates, statuses


def test_onboarding_wizard_apply_direct_later_and_errors() -> None:
    secret = "TopSecretPw123"
    app, saved, updates, statuses = _wizard_app_fixture()
    app._onboarding_apply_proxies("ceci n'est pas un proxy")
    assert statuses and statuses[-1][1] is False
    assert "Corrigez les erreurs" in statuses[-1][0]
    assert app._closed == 0
    assert updates == []
    assert saved == []
    assert app.config["onboarding_completed"] is False

    empty_app, empty_saved, empty_updates, empty_statuses = _wizard_app_fixture()
    empty_app._onboarding_apply_proxies("   ")
    assert empty_statuses and empty_statuses[-1][1] is False
    assert "Collez au moins une IP externe" in empty_statuses[-1][0]
    assert empty_app._closed == 0 and empty_saved == [] and empty_updates == []

    valid_text = (
        f"203.0.113.10:50100:alice:{secret}\n"
        f"http://bob:{secret}@203.0.113.11:50100"
    )
    app._onboarding_apply_proxies(valid_text)
    assert len(updates) == 1
    externals = [r for r in app.config["egress_routes"] if proxy_setup.is_external_route(r)]
    assert len(externals) == 2
    assert app.config["multi_ip_enabled"] is True
    assert app.config["credential_keep"] == "yes"
    assert app.config["onboarding_completed"] is True
    assert len(saved) == 1 and saved[-1]["onboarding_completed"] is True
    assert app._closed == 1
    assert "2 IP externe(s) ajoutée(s) — prêtes." in app.var_status.value
    assert secret not in app.var_status.value

    direct_app, direct_saved, direct_updates, direct_statuses = _wizard_app_fixture()
    direct_app._onboarding_continue_direct()
    assert direct_app.config["onboarding_completed"] is True
    assert direct_app.config["multi_ip_enabled"] is False
    assert direct_app.config["egress_routes"] == [
        {"id": "direct", "proxy": "", "priority": 10}
    ]
    assert len(direct_saved) == 1
    assert direct_app._closed == 1
    assert direct_updates == []
    assert "Mode direct" in direct_app.var_status.value

    later_app, later_saved, later_updates, later_statuses = _wizard_app_fixture()
    later_app._onboarding_later()
    assert later_app.config["onboarding_completed"] is False
    assert later_app._closed == 1
    assert later_saved == []
    assert later_updates == []
    assert "reportée" in later_app.var_status.value


class _ManagerFakeTree:
    def __init__(self, selection: tuple[str, ...] = ()) -> None:
        self._selection = tuple(selection)
        self.rows: dict[str, tuple[Any, ...]] = {}

    def selection(self) -> tuple[str, ...]:
        return self._selection

    def get_children(self) -> tuple[str, ...]:
        return tuple(self.rows)

    def delete(self, *args: Any) -> None:
        self.rows.clear()

    def insert(self, *args: Any, **kwargs: Any) -> str:
        iid = kwargs.get("iid") or str(len(self.rows))
        self.rows[iid] = tuple(kwargs.get("values") or ())
        return iid


class _ManagerFakeText:
    def __init__(self, value: str = "") -> None:
        self.value = value
        self.deleted = 0

    def get(self, *args: Any) -> str:
        return self.value

    def delete(self, *args: Any) -> None:
        self.deleted += 1
        self.value = ""


class _ManagerFakeApp:
    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        self.var_status = _InvVar("")
        self.updates: list[Any] = []

    def _apply_egress_routes_update(self, routes: Any) -> tuple[bool, str]:
        self.updates.append(routes)
        proxy_setup.merge_routes_into_config(self.config, routes)
        return True, f"{proxy_setup.external_route_count(routes)} IP externe(s) prête(s)."


def _manager_dialog_fixture(
    routes: list[dict[str, Any]], selection: tuple[str, ...] = (), text: str = ""
) -> tuple[ProxyManagerDialog, _ManagerFakeApp, list[int]]:
    import copy

    fake_app = _ManagerFakeApp(
        normalize_config(
            {
                "egress_routes": routes,
                "multi_ip_enabled": proxy_setup.external_route_count(routes) > 0,
            }
        )
    )
    dlg = object.__new__(ProxyManagerDialog)
    dlg.app = fake_app
    dlg.var_summary = _InvVar("")
    dlg.var_status = _InvVar("")
    dlg.lbl_status = _InvWidget()
    dlg.tree = _ManagerFakeTree(selection)
    dlg.text = _ManagerFakeText(text)
    rows = proxy_route_rows(copy.deepcopy(routes))
    dlg._row_by_iid = {f"route-{idx}": row for idx, row in enumerate(rows)}
    refreshed: list[int] = []
    dlg.refresh = lambda: refreshed.append(1)
    dlg._refreshed = refreshed
    return dlg, fake_app, refreshed


def test_proxy_manager_delete_refuses_direct_and_removes_external() -> None:
    routes = [
        {
            "id": "isp-1",
            "proxy": "http://alice:TopSecretPw123@203.0.113.10:50100",
            "priority": 1,
            "dedicated": True,
        },
        {"id": "direct", "proxy": "", "priority": 10},
    ]
    direct_dlg, direct_app, direct_refreshed = _manager_dialog_fixture(
        routes, selection=("route-1",)
    )
    direct_dlg._delete_selected()
    assert "ne peut pas être supprimée" in direct_dlg.var_status.value
    assert direct_dlg.lbl_status.options.get("fg") == "#F87171"
    assert direct_app.updates == []
    assert len(direct_app.config["egress_routes"]) == 2
    assert direct_refreshed == []

    empty_dlg, empty_app, _ = _manager_dialog_fixture(routes, selection=())
    empty_dlg._delete_selected()
    assert "Sélectionnez" in empty_dlg.var_status.value
    assert empty_app.updates == []

    ext_dlg, ext_app, ext_refreshed = _manager_dialog_fixture(
        routes, selection=("route-0",)
    )
    ext_dlg._delete_selected()
    assert len(ext_app.updates) == 1
    assert [r.get("id") for r in ext_app.config["egress_routes"]] == ["direct"]
    assert ext_app.config["multi_ip_enabled"] is False
    assert ext_refreshed == [1]
    assert ext_dlg.lbl_status.options.get("fg") == "#4ADE80"
    assert "TopSecretPw123" not in ext_dlg.var_status.value


def test_proxy_manager_add_from_text_validation_duplicates_and_masking() -> None:
    secret = "TopSecretPw123"
    base = [{"id": "direct", "proxy": "", "priority": 10}]

    bad_dlg, bad_app, bad_refreshed = _manager_dialog_fixture(
        base, text="ligne invalide"
    )
    bad_dlg._add_from_text()
    assert bad_dlg.lbl_status.options.get("fg") == "#F87171"
    assert "erreur" in bad_dlg.var_status.value
    assert bad_dlg.text.deleted == 0
    assert bad_app.updates == []
    assert bad_refreshed == []

    empty_dlg, empty_app, _ = _manager_dialog_fixture(base, text="   ")
    empty_dlg._add_from_text()
    assert "Collez au moins une IP externe" in empty_dlg.var_status.value
    assert empty_app.updates == []

    text = (
        f"203.0.113.10:50100:alice:{secret}\n"
        f"http://bob:{secret}@203.0.113.11:50100"
    )
    add_dlg, add_app, add_refreshed = _manager_dialog_fixture(base, text=text)
    add_dlg._add_from_text()
    assert len(add_app.updates) == 1
    externals = [
        r for r in add_app.config["egress_routes"] if proxy_setup.is_external_route(r)
    ]
    assert len(externals) == 2
    assert add_app.config["multi_ip_enabled"] is True
    assert add_dlg.text.deleted == 1
    assert add_dlg.lbl_status.options.get("fg") == "#4ADE80"
    assert "2 IP externe(s) ajoutée(s)" in add_dlg.var_status.value
    assert "2 IP externe(s) ajoutée(s)" in add_app.var_status.value
    assert secret not in add_dlg.var_status.value
    assert secret not in add_app.var_status.value
    assert add_refreshed == [1]

    # Adding the exact same text again is reported as duplicates and not applied.
    dup_dlg, dup_app, dup_refreshed = _manager_dialog_fixture(
        add_app.config["egress_routes"], text=text
    )
    dup_dlg._add_from_text()
    assert dup_app.updates == []
    assert dup_dlg.text.deleted == 0
    assert "Aucune IP ajoutée" in dup_dlg.var_status.value
    assert "doublon" in dup_dlg.var_status.value
    assert dup_dlg.lbl_status.options.get("fg") == "#F87171"
    assert dup_refreshed == []

# ---------------------------------------------------------------------------
# Ctrl+C toast position config + GUI callbacks
# ---------------------------------------------------------------------------


def test_toast_position_config_default_validation_and_preservation(tmp_path: Path) -> None:
    assert DEFAULT_CONFIG["toast_position"] == {"x": None, "y": None}

    assert normalize_config({})["toast_position"] == {"x": None, "y": None}
    assert normalize_config({"toast_position": {"x": 120, "y": 240}})["toast_position"] == {
        "x": 120,
        "y": 240,
    }
    assert normalize_config({"toast_position": {"x": -5, "y": 0}})["toast_position"] == {
        "x": -5,
        "y": 0,
    }
    # Invalid shapes/types fall back to the default (never bool/string/partial).
    for bad in (
        {"x": "10", "y": 20},
        {"x": 10, "y": None},
        {"x": None, "y": None},
        {"x": True, "y": 20},
        {"x": 10.5, "y": 20},
        "bad",
        [10, 20],
        None,
    ):
        assert normalize_config({"toast_position": bad})["toast_position"] == {
            "x": None,
            "y": None,
        }

    raw = {
        "account_name": "Keep#1",
        "toast_position": {"x": 321, "y": 123},
        "egress_routes": [{"id": "isp-1", "proxy": "http://secret@host:1"}],
        "stash": {"x": 19, "y": 163, "width": 849, "height": 850},
        "inventory_overlay": {"x": 1, "y": 2, "width": 3, "height": 4},
        "thresholds": {"tier_gold_min_chaos": 25.0},
        "custom_future_key": {"keep": True},
    }
    cfg = normalize_config(raw)
    assert cfg["toast_position"] == {"x": 321, "y": 123}
    assert cfg["egress_routes"] == raw["egress_routes"]
    assert cfg["stash"]["x"] == 19 and cfg["stash"]["width"] == 849
    for key, value in raw["inventory_overlay"].items():
        assert cfg["inventory_overlay"][key] == value
    assert cfg["thresholds"]["tier_gold_min_chaos"] == 25.0
    assert cfg["custom_future_key"] == {"keep": True}

    path = tmp_path / "cfg.json"
    save_config(path, cfg)
    assert load_config(path)["toast_position"] == {"x": 321, "y": 123}

    project = Path(__file__).resolve().parents[1]
    example = project / "config.example.json"
    assert example.exists()
    raw_example = json.loads(example.read_text(encoding="utf-8"))
    assert raw_example.get("toast_position") == {"x": None, "y": None}

    # The local runtime config.json is gitignored and may have been updated by
    # the app (e.g. after moving the toast). Only verify it remains valid.
    local = project / "config.json"
    if local.exists():
        normalized_local = normalize_config(
            json.loads(local.read_text(encoding="utf-8"))
        )
        position = normalized_local.get("toast_position")
        assert position == {"x": None, "y": None} or (
            isinstance(position, dict)
            and type(position.get("x")) is int
            and type(position.get("y")) is int
        )


def test_gui_toast_position_callbacks_update_and_save_config() -> None:
    app = object.__new__(WaystoneOracleApp)
    app.config = {
        "toast_position": {"x": None, "y": None},
        "account_name": "Keep#1",
    }
    app._closing = False
    saves: list[dict[str, Any]] = []

    def fake_save() -> bool:
        saves.append(dict(app.config["toast_position"]))
        return True

    app._save_config_safe = fake_save  # type: ignore[method-assign]

    app._on_toast_position_change(250, 180)
    assert app.config["toast_position"] == {"x": 250, "y": 180}
    assert saves == [{"x": 250, "y": 180}]
    assert app.config["account_name"] == "Keep#1"

    # Invalid values are ignored (no config change, no save).
    app._on_toast_position_change(True, 10)  # type: ignore[arg-type]
    app._on_toast_position_change("bad", 10)  # type: ignore[arg-type]
    assert app.config["toast_position"] == {"x": 250, "y": 180}
    assert len(saves) == 1

    app._on_toast_position_reset()
    assert app.config["toast_position"] == {"x": None, "y": None}
    assert saves[-1] == {"x": None, "y": None}

    # A failing save is swallowed silently (no exception, no status spam).
    app._save_config_safe = lambda: (_ for _ in ()).throw(RuntimeError("disk full"))  # type: ignore[method-assign]
    app._on_toast_position_change(10, 20)
    assert app.config["toast_position"] == {"x": 10, "y": 20}

    # Closing skips saving but still updates in-memory config.
    app._closing = True
    app._on_toast_position_reset()
    assert app.config["toast_position"] == {"x": None, "y": None}

    # Maintenance helper resets the toast (which invokes the reset callback).
    app._closing = False
    app.config["toast_position"] = {"x": 99, "y": 88}
    calls: list[str] = []

    class FakeToast:
        def reset_position(self) -> None:
            calls.append("reset")
            app.config["toast_position"] = {"x": None, "y": None}

    app.toast = FakeToast()
    app._settings_reset_toast_position()
    assert calls == ["reset"]
    assert app.config["toast_position"] == {"x": None, "y": None}

    # Without a toast, the helper still resets and persists config.
    app.toast = None
    app.config["toast_position"] = {"x": 7, "y": 8}
    app._settings_reset_toast_position()
    assert app.config["toast_position"] == {"x": None, "y": None}


# ---------------------------------------------------------------------------
# Wave 3: trust UI, inventory session queue/progress, diagnostics, settings
# ---------------------------------------------------------------------------


def test_config_wave3_defaults_validation_clamp_and_files() -> None:
    assert DEFAULT_CONFIG["waystone_mod_count_filter"] is False
    assert DEFAULT_CONFIG["inventory_live_initial_batch"] == 12
    assert DEFAULT_CONFIG["inventory_live_followup_batch"] == 3
    assert DEFAULT_CONFIG["inventory_live_followup_delay_seconds"] == 60

    raw = {
        "waystone_mod_count_filter": "yes",
        "inventory_live_initial_batch": "bad",
        "inventory_live_followup_batch": None,
        "inventory_live_followup_delay_seconds": float("nan"),
        "custom_keep": {"x": 1},
    }
    cfg = normalize_config(raw)
    assert cfg["waystone_mod_count_filter"] is False
    assert cfg["inventory_live_initial_batch"] == 12
    assert cfg["inventory_live_followup_batch"] == 3
    assert cfg["inventory_live_followup_delay_seconds"] == 60
    assert cfg["custom_keep"] == {"x": 1}

    # Out-of-range numeric values are clamped, not dropped.
    clamped = normalize_config(
        {
            "waystone_mod_count_filter": 1,
            "inventory_live_initial_batch": 999,
            "inventory_live_followup_batch": 99,
            "inventory_live_followup_delay_seconds": 5,
        }
    )
    assert clamped["waystone_mod_count_filter"] is True
    assert clamped["inventory_live_initial_batch"] == 50
    assert clamped["inventory_live_followup_batch"] == 20
    assert clamped["inventory_live_followup_delay_seconds"] == 15
    low = normalize_config(
        {
            "inventory_live_initial_batch": 0,
            "inventory_live_followup_batch": -3,
            "inventory_live_followup_delay_seconds": 99999,
        }
    )
    assert low["inventory_live_initial_batch"] == 1
    assert low["inventory_live_followup_batch"] == 1
    assert low["inventory_live_followup_delay_seconds"] == 3600
    valid = normalize_config(
        {
            "inventory_live_initial_batch": 20,
            "inventory_live_followup_batch": 6,
            "inventory_live_followup_delay_seconds": 180,
        }
    )
    assert valid["inventory_live_initial_batch"] == 20
    assert valid["inventory_live_followup_batch"] == 6
    assert valid["inventory_live_followup_delay_seconds"] == 180

    project = Path(__file__).resolve().parents[1]
    example_path = project / "config.example.json"
    assert example_path.exists()
    payload = json.loads(example_path.read_text(encoding="utf-8"))
    assert payload["waystone_mod_count_filter"] is False
    assert payload["inventory_live_initial_batch"] == 12
    assert payload["inventory_live_followup_batch"] == 3
    assert payload["inventory_live_followup_delay_seconds"] == 60
    live_path = project / "config.json"
    if live_path.exists():
        _assert_runtime_config_file_is_compatible(live_path)


def test_settings_save_persists_market_and_inventory_live_fields() -> None:
    app = object.__new__(WaystoneOracleApp)
    app._closing = False
    app._active_tab = "~price 1 mirror"
    app.config = normalize_config(
        {
            "stash_tabs": ["~price 1 mirror"],
            "league": "Standard",
            "display_currency": "chaos",
        }
    )
    app.var_account = _InvVar("Test#1")
    app.var_league = _InvVar("Standard")
    app.var_clipboard = _InvVar(True)
    app.var_warmer = _InvVar(True)
    app.var_warmer_interval = _InvVar("120")
    app.var_warmer_max_anchors = _InvVar("3")
    app.var_warmer_site_refresh = _InvVar("2")
    app.var_warmer_isp_only = _InvVar(True)
    app.var_auto_searches = _InvVar("12")
    app.var_exact_min = _InvVar("10")
    app.var_div_manual = _InvVar("22.3")
    app.var_grid = _InvVar("24x24")
    app.var_display_currency = _InvVar("chaos")
    app.var_status = _InvVar("")
    app.var_mod_count_filter = _InvVar(True)
    app.var_inventory_initial_batch = _InvVar("20")
    app.var_inventory_followup_batch = _InvVar("5")
    app.var_inventory_followup_delay = _InvVar("120")
    app.trade_client = type("FakeTradeClient", (), {"metadata": None})()
    app.overlay = type("FakeOverlay", (), {"update_config": lambda self, _cfg: None})()
    app._configured_tabs = lambda: ["~price 1 mirror"]
    app._save_config_safe = lambda: True
    app._sync_overlay_tabs = lambda: None
    app._rebuild_tab_buttons = lambda: None
    app._broadcast_display_preferences = lambda: None
    app._display_currency = lambda: "chaos"
    app._refresh_rendered_prices = lambda: None
    app._refresh_table_stats = lambda: None
    app._report_ui_error = lambda *_args, **_kwargs: None

    assert app._save_ui_config(silent=True) is True
    assert app.config["waystone_mod_count_filter"] is True
    assert app.config["inventory_live_initial_batch"] == 20
    assert app.config["inventory_live_followup_batch"] == 5
    assert app.config["inventory_live_followup_delay_seconds"] == 120

    # Invalid / out-of-range values are clamped into safe bounds.
    app.var_mod_count_filter = _InvVar(False)
    app.var_inventory_initial_batch = _InvVar("999")
    app.var_inventory_followup_batch = _InvVar("99")
    app.var_inventory_followup_delay = _InvVar("5")
    assert app._save_ui_config(silent=True) is True
    assert app.config["waystone_mod_count_filter"] is False
    assert app.config["inventory_live_initial_batch"] == 50
    assert app.config["inventory_live_followup_batch"] == 20
    assert app.config["inventory_live_followup_delay_seconds"] == 15

    app.var_inventory_initial_batch = _InvVar("0")
    app.var_inventory_followup_batch = _InvVar("-4")
    app.var_inventory_followup_delay = _InvVar("99999")
    assert app._save_ui_config(silent=True) is True
    assert app.config["inventory_live_initial_batch"] == 1
    assert app.config["inventory_live_followup_batch"] == 1
    assert app.config["inventory_live_followup_delay_seconds"] == 3600


def _live_batch_pricer(
    *,
    cached_items: set[int] | None = None,
    failing: bool = False,
) -> _FakeInventoryPricer:
    cached = set(cached_items or set())

    def batch_fn(items: list[Any]) -> list[Any]:
        if failing:
            raise Trade2ApiError("rate limit")
        out = []
        for it in items:
            was_cached = id(it) in cached
            if was_cached:
                cached.discard(id(it))
            out.append(
                PriceEstimate(
                    item=it,
                    price_tier=PriceTier.GOLD,
                    currency="chaos",
                    quick_sell=20.0,
                    market_price=25.0,
                    distinct_sellers=3,
                    from_cache=was_cached,
                    live_results=[],
                    confidence_level="Fiable",
                )
            )
        return out

    return _FakeInventoryPricer(batch_fn=batch_fn)


def _queue_test_config(*, initial: int = 3, followup: int = 1, delay: int = 15) -> dict[str, Any]:
    return {
        "thresholds": {"max_res_brick_max": -6},
        "max_auto_searches_per_scan": 6,
        "league": "Standard",
        "inventory_overlay": {
            "x": 100,
            "y": 100,
            "width": 600,
            "height": 500,
            "cols": 12,
            "rows": 5,
        },
        "inventory_live_initial_batch": initial,
        "inventory_live_followup_batch": followup,
        "inventory_live_followup_delay_seconds": delay,
    }


def test_inventory_progress_overlay_calls_and_summary(monkeypatch: Any) -> None:
    import waystone_oracle.gui as gui_module

    monkeypatch.setattr(gui_module.threading, "Thread", _SyncThread)
    item = _make_est(tier=15).item
    pricer = _live_batch_pricer()
    scanner = _FakeInventoryScanner()
    app = _inventory_app(pricer, scanner)
    app._toggle_inventory_hover()
    assert app.inventory_overlay.progress_calls[-1] == (0, 60)
    assert len(app.inventory_overlay.unvisited_calls[-1]) == 60

    scanner.visited_cells = {(0, 0), (1, 0), (2, 0), (99, 99)}
    scanner.events.append(("cell:0,0", item, 10, 10))
    app._tick_inventory_hover()
    assert app.inventory_overlay.progress_calls[-1] == (3, 60)
    unvisited = app.inventory_overlay.unvisited_calls[-1]
    assert len(unvisited) == 57
    assert (0, 0) not in unvisited and (11, 4) in unvisited
    summary = app.lbl_inventory_summary.options.get("text", "")
    assert "cases 3/60" in summary
    assert "Fiable 1 · À vérifier 0" in summary

    app._clear_inventory_scan()
    assert app.inventory_overlay.progress_calls[-1] == (0, 60)
    assert len(app.inventory_overlay.unvisited_calls[-1]) == 60
    assert app.lbl_inventory_summary.options.get("text", "") == ""


def test_inventory_live_initial_followup_manual_refine_and_cancel(monkeypatch: Any) -> None:
    import waystone_oracle.gui as gui_module

    monkeypatch.setattr(gui_module.threading, "Thread", _SyncThread)
    pricer = _live_batch_pricer()
    scanner = _FakeInventoryScanner()
    app = _inventory_app(pricer, scanner, config=_queue_test_config())
    app.var_status = _InvVar("Prêt.")
    app._toggle_inventory_hover()
    items = [_make_est(tier=15).item for _ in range(5)]
    for idx, item in enumerate(items):
        scanner.events.append((f"cell:{idx},0", item, 10 + idx, 10))

    app._tick_inventory_hover()
    assert app._inventory_live_initial_done is True
    assert len(pricer.batch_calls) == 1
    batch_items, max_searches, stop_on_error = pricer.batch_calls[0]
    assert len(batch_items) == 3
    assert max_searches == 3
    assert stop_on_error is False
    assert app._inventory_live_pending_count() == 5

    _drain_inventory_queue(app)
    assert app._inventory_live_busy is False
    assert app._inventory_live_pending_count() == 2
    assert len(app._inventory_live_started) == 3
    timer_aid = app._inventory_live_followup_after_id
    assert timer_aid is not None
    assert any(
        ms == 15_000 and cb == app._on_inventory_live_followup_timer
        for ms, cb in app.root.scheduled
    )
    summary = app.lbl_inventory_summary.options.get("text", "")
    assert "file live 2" in summary
    assert "prochain lot ~15s" in summary

    # Follow-up timer launches a smaller batch (1 item) after the delay.
    app._on_inventory_live_followup_timer()
    assert len(pricer.batch_calls) == 2
    batch_items, max_searches, _ = pricer.batch_calls[1]
    assert len(batch_items) == 1
    assert max_searches == 1
    _drain_inventory_queue(app)
    assert app._inventory_live_pending_count() == 1
    assert len(app._inventory_live_started) == 4
    assert app._inventory_live_followup_after_id is not None

    # Manual button launches immediately, cancels the pending timer.
    pending_timer = app._inventory_live_followup_after_id
    app._refine_inventory_uncertain()
    assert pending_timer in app.root.cancelled
    assert len(pricer.batch_calls) == 3
    assert "Affinage live" in app.var_status.value
    _drain_inventory_queue(app)
    assert app._inventory_live_pending_count() == 0
    assert app._inventory_live_followup_after_id is None
    assert "file live 0" in app.lbl_inventory_summary.options.get("text", "")

    # Empty queue: button just says there is nothing to verify.
    app._refine_inventory_uncertain()
    assert app.var_status.value == "Aucun item à vérifier"
    assert len(pricer.batch_calls) == 3

    # New item after initial session schedules a follow-up; toggle off cancels it.
    new_item = _make_est(tier=16).item
    scanner.events.append(("cell:5,0", new_item, 300, 10))
    app._tick_inventory_hover()
    scheduled_timer = app._inventory_live_followup_after_id
    assert scheduled_timer is not None
    gen_before = app._inventory_live_generation
    app._toggle_inventory_hover()  # OFF
    assert scheduled_timer in app.root.cancelled
    assert app._inventory_live_followup_after_id is None
    assert app._inventory_live_generation == gen_before + 1
    assert app._inventory_live_initial_done is False
    app._on_inventory_live_followup_timer()
    assert len(pricer.batch_calls) == 3


def test_inventory_live_cached_results_stay_pending_and_busy_scan_defers_timer(
    monkeypatch: Any,
) -> None:
    import waystone_oracle.gui as gui_module

    monkeypatch.setattr(gui_module.threading, "Thread", _SyncThread)
    item_a = _make_est(tier=15).item
    item_b = _make_est(tier=16).item
    pricer = _live_batch_pricer(cached_items={id(item_b)})
    scanner = _FakeInventoryScanner()
    app = _inventory_app(pricer, scanner, config=_queue_test_config(initial=2, followup=1, delay=30))
    app._toggle_inventory_hover()
    scanner.events.append(("cell:0,0", item_a, 10, 10))
    scanner.events.append(("cell:1,0", item_b, 20, 10))
    app._tick_inventory_hover()
    _drain_inventory_queue(app)
    # Any valid estimate returned by price_batch settles the item for good,
    # even a cached/local one with from_cache=True and no live_results.
    assert app._inventory_live_pending == []
    assert app._inventory_live_queued == set()
    assert app._inventory_live_inflight == set()
    assert app._inventory_live_started == {"cell:0,0", "cell:1,0"}
    assert app.inventory_items["cell:0,0"]["needs_live"] is False
    assert app.inventory_items["cell:1,0"]["needs_live"] is False
    assert app.inventory_items["cell:0,0"]["est"].from_cache is False
    assert app.inventory_items["cell:1,0"]["est"].from_cache is True
    assert app.inventory_items["cell:1,0"]["est"].market_price == pytest.approx(25.0)
    # No remaining pending item => no endless follow-up timer.
    assert app._inventory_live_followup_after_id is None
    calls_before = len(pricer.batch_calls)

    # A newly captured item genuinely keeps the queue non-empty and schedules
    # a follow-up timer.
    item_c = _make_est(tier=15).item
    scanner.events.append(("cell:2,0", item_c, 30, 10))
    app._tick_inventory_hover()
    assert app._inventory_live_pending == ["cell:2,0"]
    assert app._inventory_live_followup_after_id is not None
    deferred_timer = app._inventory_live_followup_after_id

    # Stash scan busy defers the follow-up timer without losing the queue.
    app._busy = True
    app._busy_action = "scan"
    app._on_inventory_live_followup_timer()
    assert len(pricer.batch_calls) == calls_before
    assert app._inventory_live_pending == ["cell:2,0"]
    assert app._inventory_live_followup_after_id is not None
    assert app._inventory_live_followup_after_id != deferred_timer

    # Once the scan is no longer busy, the deferred timer launches the batch.
    app._busy = False
    app._busy_action = None
    app._on_inventory_live_followup_timer()
    assert len(pricer.batch_calls) == calls_before + 1
    assert len(pricer.batch_calls[-1][0]) == 1
    _drain_inventory_queue(app)
    assert app._inventory_live_pending == []
    assert app._inventory_live_queued == set()
    assert app._inventory_live_inflight == set()
    assert app.inventory_items["cell:2,0"]["needs_live"] is False
    assert app._inventory_live_followup_after_id is None


def test_inventory_live_error_keeps_pending_and_schedules_retry(monkeypatch: Any) -> None:
    import waystone_oracle.gui as gui_module

    monkeypatch.setattr(gui_module.threading, "Thread", _SyncThread)
    item = _make_est(tier=15).item
    pricer = _live_batch_pricer(failing=True)
    scanner = _FakeInventoryScanner()
    app = _inventory_app(pricer, scanner, config=_queue_test_config())
    app._toggle_inventory_hover()
    scanner.events.append(("cell:2,1", item, 20, 20))
    app._tick_inventory_hover()
    _drain_inventory_queue(app)
    assert app._inventory_live_busy is False
    assert app._inventory_live_pending == ["cell:2,1"]
    assert "cell:2,1" not in app._inventory_live_started
    assert app.inventory_items["cell:2,1"]["needs_live"] is True
    assert app._inventory_live_followup_after_id is not None


def test_inventory_list_filter_change_refreshes_rows_and_summary() -> None:
    app = _inventory_app(_live_batch_pricer(), _FakeInventoryScanner())
    item = _make_est(tier=15).item

    def trust(market: float, confidence: str) -> PriceEstimate:
        return PriceEstimate(
            item=item,
            price_tier=PriceTier.BLUE,
            currency="chaos",
            quick_sell=market,
            market_price=market,
            distinct_sellers=3,
            unverified=confidence != "Fiable",
            confidence_level=confidence,
        )

    app.inventory_items = {
        "cell:0,0": {"item": item, "x": 0, "y": 0, "est": trust(4.0, "Peu fiable")},
        "cell:1,0": {"item": item, "x": 1, "y": 0, "est": trust(80.0, "À confirmer")},
        "cell:2,0": {"item": item, "x": 2, "y": 0, "est": trust(20.0, "Fiable")},
    }

    class _FakeListTree:
        def __init__(self) -> None:
            self.rows: list[tuple[str, tuple[Any, ...]]] = []
            self._selection: tuple[str, ...] = ()

        def get_children(self) -> tuple[str, ...]:
            return tuple(iid for iid, _values in self.rows)

        def delete(self, iid: str) -> None:
            self.rows = [r for r in self.rows if r[0] != iid]

        def insert(
            self,
            _parent: str,
            _index: Any,
            iid: str | None = None,
            values: Any = (),
            tags: Any = (),
        ) -> str:
            self.rows.append((str(iid), tuple(values)))
            return str(iid)

        def selection(self) -> tuple[str, ...]:
            return self._selection

        def selection_set(self, *items: str) -> None:
            self._selection = tuple(items)

        def selection_remove(self, *_items: str) -> None:
            self._selection = ()

    tree = _FakeListTree()
    summary_var = _InvVar("")
    filter_var = _InvVar("Tous")
    app._inventory_list_window = type(
        "FakeListWin", (), {"winfo_exists": lambda _self: True}
    )()
    app._inventory_list_tree = tree
    app._inventory_list_summary_var = summary_var
    app._inventory_list_filter_var = filter_var
    app._inventory_list_updating = False
    app._display_context = lambda: ("chaos", 20.0, 0.5)

    filter_var.set("À vérifier")
    app._on_inventory_list_filter_change()
    assert [row[0] for row in tree.rows] == ["cell:1,0", "cell:0,0"]
    assert tree.rows[0][1][4] == "À confirmer"
    assert tree.rows[1][1][4] == "Peu fiable"
    assert "Fiable 0 · À vérifier 2" in summary_var.value

    filter_var.set("Fiable")
    app._on_inventory_list_filter_change()
    assert [row[0] for row in tree.rows] == ["cell:2,0"]
    assert "Fiable 1 · À vérifier 0" in summary_var.value

    filter_var.set("Tous")
    app._on_inventory_list_filter_change()
    assert [row[0] for row in tree.rows] == ["cell:0,0", "cell:1,0", "cell:2,0"]


def test_diagnostics_calibration_and_selftest_refresh_guards() -> None:
    app = object.__new__(WaystoneOracleApp)
    app.config = normalize_config(
        {
            "inventory_overlay": {
                "x": 10,
                "y": 20,
                "width": 600,
                "height": 250,
                "cols": 12,
                "rows": 5,
            },
            "toast_position": {"x": 111, "y": 222},
            "egress_routes": [{"id": "direct", "proxy": "", "priority": 10}],
            "waystone_mod_count_filter": True,
        }
    )
    app.var_diag_calibration = _InvVar("")
    app.var_diag_selftest = _InvVar("")
    calls: list[bool] = []
    stats = {
        "count": 12,
        "within_15pct": 0.75,
        "median_abs_pct_error": 9.5,
        "by_confidence": {
            "Fiable": {"count": 6, "within_15pct": 0.83},
            "À confirmer": {"count": 4, "within_15pct": 0.5},
            "Peu fiable": {"count": 2, "within_15pct": 0.0},
        },
    }

    class FakePricer:
        def calibration_stats(self) -> dict[str, Any]:
            calls.append(True)
            return stats

    app.pricer = FakePricer()
    text = app._refresh_diagnostics_calibration()
    assert calls == [True]
    assert app.var_diag_calibration.value == text
    assert "12 comparaison(s)" in text
    assert "accord ±15% : 75%" in text
    assert "erreur médiane : 9.5%" in text
    assert "Fiable 6 (accord 83%)" in text
    assert "À confirmer 4 (accord 50%)" in text
    assert "Peu fiable 2 (accord 0%)" in text

    self_test = app._refresh_diagnostics_selftest()
    assert app.var_diag_selftest.value == self_test
    assert "Routes configurées : 1" in self_test
    assert "Inventaire calibré : oui" in self_test
    assert "Toast Ctrl+C : (111,222)" in self_test
    assert "Filtre nombre de mods : oui" in self_test
    assert "Version :" in self_test

    class FailingPricer:
        def calibration_stats(self) -> dict[str, Any]:
            raise RuntimeError("db down")

    app.pricer = FailingPricer()
    assert "indisponible" in app._refresh_diagnostics_calibration()
    app.pricer = None
    assert "indisponible" in app._refresh_diagnostics_calibration()
    app.config["inventory_overlay"] = {"x": 0, "y": 0, "width": 0, "height": 0}
    assert "Inventaire calibré : non" in app._refresh_diagnostics_selftest()


# ---------------------------------------------------------------------------
# Discord T15 deal watcher: config, toast integration and runtime lifecycle
# ---------------------------------------------------------------------------

DISCORD_CHANNEL_URL = (
    "https://discord.com/channels/645607528297922560/1491928227063529542"
)


def test_discord_config_defaults_normalization_validation_and_preservation(
    tmp_path: Path,
) -> None:
    assert DEFAULT_CONFIG["discord_watch_enabled"] is False
    assert DEFAULT_CONFIG["discord_channel_url"] == DISCORD_CHANNEL_URL
    assert DEFAULT_CONFIG["discord_bot_token"] == ""
    assert DEFAULT_CONFIG["discord_min_maps_per_divine"] == 15.0
    assert DEFAULT_CONFIG["discord_include_sold"] is False
    assert DEFAULT_CONFIG["discord_require_non_corrupted"] is False
    assert DEFAULT_CONFIG["discord_poll_interval_seconds"] == 15

    defaults = normalize_config({})
    assert defaults["discord_watch_enabled"] is False
    assert defaults["discord_channel_url"] == DISCORD_CHANNEL_URL
    assert defaults["discord_bot_token"] == ""
    assert defaults["discord_min_maps_per_divine"] == 15.0
    assert defaults["discord_include_sold"] is False
    assert defaults["discord_require_non_corrupted"] is False
    assert defaults["discord_poll_interval_seconds"] == 15

    # Invalid values fall back safely and interval clamps into [10, 300].
    invalid = normalize_config(
        {
            "discord_watch_enabled": "yes",
            "discord_channel_url": "   ",
            "discord_bot_token": 12345,
            "discord_min_maps_per_divine": "nan",
            "discord_include_sold": "nope",
            "discord_require_non_corrupted": 2,
            "discord_poll_interval_seconds": 2,
        }
    )
    assert invalid["discord_watch_enabled"] is False
    assert invalid["discord_channel_url"] == DISCORD_CHANNEL_URL
    assert invalid["discord_bot_token"] == ""
    assert invalid["discord_min_maps_per_divine"] == 15.0
    assert invalid["discord_include_sold"] is False
    assert invalid["discord_require_non_corrupted"] is False
    assert invalid["discord_poll_interval_seconds"] == 10

    assert normalize_config({"discord_min_maps_per_divine": -3})[
        "discord_min_maps_per_divine"
    ] == 15.0
    assert normalize_config({"discord_min_maps_per_divine": 0})[
        "discord_min_maps_per_divine"
    ] == 0.0
    assert normalize_config({"discord_poll_interval_seconds": 999})[
        "discord_poll_interval_seconds"
    ] == 300
    assert normalize_config({"discord_poll_interval_seconds": "bad"})[
        "discord_poll_interval_seconds"
    ] == 15
    assert normalize_config({"discord_bot_token": "  tok-abc  "})[
        "discord_bot_token"
    ] == "tok-abc"
    assert normalize_config({"discord_watch_enabled": 1})[
        "discord_watch_enabled"
    ] is True

    routes = [
        {"id": "isp-1", "proxy": "http://user:TopSecret@203.0.113.10:50100", "priority": 1},
        {"id": "direct", "proxy": "", "priority": 10},
    ]
    raw = {
        "account_name": "Test#1",
        "league": "Standard",
        "display_currency": "chaos",
        "egress_routes": routes,
        "stash": {"grid_type": "12x12", "x": 19, "y": 163, "width": 849, "height": 850},
        "inventory_overlay": {"x": 1, "y": 2, "width": 300, "height": 200, "cols": 12, "rows": 5},
        "toast_position": {"x": 120, "y": 240},
        "onboarding_completed": True,
        "thresholds": {"tier_gold_min_chaos": 25.0},
        "warmer_interval_seconds": 180,
        "sell_threshold_chaos": 1.0,
        "discord_watch_enabled": True,
        "discord_channel_url": "1491928227063529542",
        "discord_bot_token": "my-secret-bot-token",
        "discord_min_maps_per_divine": 7.5,
        "discord_include_sold": True,
        "discord_require_non_corrupted": True,
        "discord_poll_interval_seconds": 45,
        "custom_future_key": {"keep": True},
    }
    cfg = normalize_config(raw)
    assert cfg["discord_watch_enabled"] is True
    assert cfg["discord_channel_url"] == "1491928227063529542"
    assert cfg["discord_bot_token"] == "my-secret-bot-token"
    assert cfg["discord_min_maps_per_divine"] == 7.5
    assert cfg["discord_include_sold"] is True
    assert cfg["discord_require_non_corrupted"] is True
    assert cfg["discord_poll_interval_seconds"] == 45
    # Existing keys/routes/credentials/warmer/inventory/trust/toast/onboarding preserved.
    assert cfg["egress_routes"] == routes
    assert cfg["stash"]["x"] == 19 and cfg["stash"]["grid_type"] == "12x12"
    assert cfg["inventory_overlay"]["width"] == 300
    assert cfg["toast_position"] == {"x": 120, "y": 240}
    assert cfg["onboarding_completed"] is True
    assert cfg["thresholds"]["tier_gold_min_chaos"] == 25.0
    assert cfg["warmer_interval_seconds"] == 180
    assert cfg["sell_threshold_chaos"] == 1.0
    assert cfg["custom_future_key"] == {"keep": True}

    path = tmp_path / "config.json"
    save_config(path, cfg)
    reloaded = load_config(path)
    assert reloaded["discord_bot_token"] == "my-secret-bot-token"
    assert reloaded["discord_channel_url"] == "1491928227063529542"
    assert reloaded["egress_routes"] == routes

    project = Path(__file__).resolve().parents[1]
    example_path = project / "config.example.json"
    assert example_path.exists()
    payload = json.loads(example_path.read_text(encoding="utf-8"))
    assert payload["discord_watch_enabled"] is False
    assert payload["discord_channel_url"] == DISCORD_CHANNEL_URL
    assert payload["discord_bot_token"] == ""
    assert payload["discord_min_maps_per_divine"] == 15.0
    assert payload["discord_include_sold"] is False
    assert payload["discord_require_non_corrupted"] is False
    assert payload["discord_poll_interval_seconds"] == 15
    assert isinstance(payload["egress_routes"], list)
    assert isinstance(payload["thresholds"], dict)
    assert "toast_position" in payload
    assert "inventory_overlay" in payload
    live_path = project / "config.json"
    if live_path.exists():
        _assert_runtime_config_file_is_compatible(live_path)


def test_discord_token_sanitizer_and_history_helpers() -> None:
    from waystone_oracle.gui import (
        append_discord_history,
        format_discord_history_entry,
        pick_best_discord_deal,
        sanitize_discord_text,
    )

    assert sanitize_discord_text("erreur avec tok-secret", "tok-secret") == (
        "erreur avec ••••••"
    )
    assert "tok-secret" not in sanitize_discord_text("tok-secret", "tok-secret")
    real_like = "A" * 24 + "." + "B" * 10 + "." + "C" * 27
    masked = sanitize_discord_text(f"Authorization: Bot {real_like}")
    assert real_like not in masked
    assert "••••••" in masked
    assert sanitize_discord_text("") == ""

    from types import SimpleNamespace

    def deal(mid: int, maps: int, divine: int, ratio: float | None = None) -> Any:
        return SimpleNamespace(
            message_id=str(mid),
            maps=maps,
            divine=divine,
            maps_per_divine=(maps / divine) if ratio is None else ratio,
            author="Seller#1",
        )

    weak = deal(1, 20, 1, 10.0)
    strong = deal(2, 60, 3, 20.0)
    mid = deal(3, 30, 2, 15.0)
    assert pick_best_discord_deal([weak, strong, mid]) is strong
    assert pick_best_discord_deal([]) is None
    assert pick_best_discord_deal([None]) is None
    # Tie on ratio prefers the bigger bulk.
    tie_small = deal(4, 20, 1, 20.0)
    tie_big = deal(5, 80, 4, 20.0)
    assert pick_best_discord_deal([tie_small, tie_big]) is tie_big

    history: list[dict[str, Any]] = []
    for idx in range(25):
        history = append_discord_history(
            history, {"deal": deal(idx, 20, 1), "at": 1_700_000_000.0 + idx}
        )
    assert len(history) == 20
    assert history[0]["deal"].message_id == "24"
    assert history[-1]["deal"].message_id == "5"
    assert append_discord_history(history, {"deal": weak}, limit=0) == []
    entry_text = format_discord_history_entry(history[0])
    assert "20 maps / 1 divine" in entry_text
    assert "Seller#1" in entry_text


def test_discord_settings_sync_and_save_roundtrip_preserves_old_keys() -> None:
    app = object.__new__(WaystoneOracleApp)
    app._closing = False
    app._active_tab = "~price 1 mirror"
    routes = [{"id": "direct", "proxy": "", "priority": 10}]
    app.config = normalize_config(
        {
            "account_name": "Old#1",
            "stash_tabs": ["~price 1 mirror"],
            "league": "Standard",
            "display_currency": "chaos",
            "egress_routes": routes,
            "toast_position": {"x": 10, "y": 20},
            "onboarding_completed": True,
            "warmer_interval_seconds": 180,
            "discord_watch_enabled": True,
            "discord_watch_mode": "bot",
            "discord_bridge_port": 8900,
            "discord_channel_url": "1491928227063529542",
            "discord_bot_token": "saved-secret-token",
            "discord_min_maps_per_divine": 12.5,
            "discord_include_sold": True,
            "discord_require_non_corrupted": True,
            "discord_poll_interval_seconds": 42,
        }
    )
    app.var_account = _InvVar("Test#1")
    app.var_league = _InvVar("Standard")
    app.var_clipboard = _InvVar(True)
    app.var_warmer = _InvVar(True)
    app.var_warmer_interval = _InvVar("180")
    app.var_warmer_max_anchors = _InvVar("3")
    app.var_warmer_site_refresh = _InvVar("2")
    app.var_warmer_isp_only = _InvVar(True)
    app.var_auto_searches = _InvVar("12")
    app.var_exact_min = _InvVar("10")
    app.var_div_manual = _InvVar("22.3")
    app.var_grid = _InvVar("24x24")
    app.var_display_currency = _InvVar("chaos")
    app.var_status = _InvVar("")
    app.var_settings_feedback = _InvVar("")
    app.var_startup = _InvVar(False)
    app.var_discord_enabled = _InvVar(False)
    app.var_discord_mode = _InvVar("extension")
    app.var_discord_bridge_port = _InvVar("8766")
    app.var_discord_channel = _InvVar("")
    app.var_discord_token = _InvVar("")
    app.var_discord_min_ratio = _InvVar("15")
    app.var_discord_include_sold = _InvVar(False)
    app.var_discord_require_non_corrupted = _InvVar(False)
    app.var_discord_poll_interval = _InvVar("15")
    app.var_discord_status = _InvVar("")
    app.var_discord_test_result = _InvVar("")
    app.trade_client = type("FakeTradeClient", (), {"metadata": None})()
    app.overlay = type("FakeOverlay", (), {"update_config": lambda self, _cfg: None})()
    app._configured_tabs = lambda: ["~price 1 mirror"]
    app.cache_dir = Path(".")
    app._save_config_safe = lambda: True
    app._sync_overlay_tabs = lambda: None
    app._rebuild_tab_buttons = lambda: None
    app._broadcast_display_preferences = lambda: None
    app._display_currency = lambda: "chaos"
    app._refresh_rendered_prices = lambda: None
    app._refresh_table_stats = lambda: None
    app._report_ui_error = lambda *_args, **_kwargs: None
    app._stop_discord_watcher = lambda: None

    # Sync config -> settings vars (Discord controls included).
    app._sync_settings_vars_from_config()
    assert app.var_discord_enabled.get() is True
    assert app.var_discord_mode.get() == "bot"
    assert app.var_discord_bridge_port.get() == "8900"
    assert app.var_discord_channel.get() == "1491928227063529542"
    assert app.var_discord_token.get() == "saved-secret-token"
    assert app.var_discord_min_ratio.get() == "12.5"
    assert app.var_discord_include_sold.get() is True
    assert app.var_discord_require_non_corrupted.get() is True
    assert app.var_discord_poll_interval.get() == "42"

    # Edit vars -> save persists Discord keys and keeps every old key.
    app.var_discord_enabled = _InvVar(True)
    app.var_discord_mode = _InvVar("bot")
    app.var_discord_bridge_port = _InvVar("9001")
    app.var_discord_channel = _InvVar("1491928227063529542")
    app.var_discord_token = _InvVar("new-secret-token")
    app.var_discord_min_ratio = _InvVar("20")
    app.var_discord_include_sold = _InvVar(True)
    app.var_discord_require_non_corrupted = _InvVar(False)
    app.var_discord_poll_interval = _InvVar("60")
    apply_calls: list[bool] = []
    app._apply_discord_watch_config = lambda: apply_calls.append(True)
    assert app._save_ui_config(silent=True) is True
    assert apply_calls == [True]
    assert app.config["discord_watch_enabled"] is True
    assert app.config["discord_channel_url"] == "1491928227063529542"
    assert app.config["discord_bot_token"] == "new-secret-token"
    assert app.config["discord_min_maps_per_divine"] == 20.0
    assert app.config["discord_include_sold"] is True
    assert app.config["discord_require_non_corrupted"] is False
    assert app.config["discord_poll_interval_seconds"] == 60
    assert app.config["egress_routes"] == routes
    assert app.config["toast_position"] == {"x": 10, "y": 20}
    assert app.config["onboarding_completed"] is True
    assert app.config["warmer_interval_seconds"] == 180

    # Invalid values clamp/fallback; blank channel falls back to default URL.
    app.var_discord_channel = _InvVar("")
    app.var_discord_min_ratio = _InvVar("bad")
    app.var_discord_poll_interval = _InvVar("5")
    assert app._save_ui_config(silent=True) is True
    assert app.config["discord_channel_url"] == DISCORD_CHANNEL_URL
    assert app.config["discord_min_maps_per_divine"] == 20.0
    assert app.config["discord_poll_interval_seconds"] == 10
    app.var_discord_poll_interval = _InvVar("999")
    assert app._save_ui_config(silent=True) is True
    assert app.config["discord_poll_interval_seconds"] == 300
    assert app.config["discord_watch_mode"] == "bot"
    assert app.config["discord_bridge_port"] == 9001

    # Mode/port roundtrip: mode extension and clamped bridge port persist.
    app.var_discord_mode = _InvVar("  BOT  ")
    app.var_discord_bridge_port = _InvVar("99999")
    assert app._save_ui_config(silent=True) is True
    assert app.config["discord_watch_mode"] == "bot"
    assert app.config["discord_bridge_port"] == 65535
    app.var_discord_mode = _InvVar("extension")
    app.var_discord_bridge_port = _InvVar("9002")
    assert app._save_ui_config(silent=True) is True
    assert app.config["discord_watch_mode"] == "extension"
    assert app.config["discord_bridge_port"] == 9002
    app.var_discord_mode = _InvVar("nonsense")
    app.var_discord_bridge_port = _InvVar("not-a-port")
    assert app._save_ui_config(silent=True) is True
    assert app.config["discord_watch_mode"] == "extension"
    assert app.config["discord_bridge_port"] == 8766


class _DiscordToast:
    def __init__(self) -> None:
        self.current_mode = "idle"
        self.notices: list[dict[str, Any]] = []
        self.loading: list[Any] = []
        self.errors: list[str] = []
        self.estimates: list[Any] = []
        self.hidden = False

    def show_notice(
        self,
        title: str,
        lines: list[str],
        duration_ms: int = 12000,
        color: str = "#38BDF8",
        url: str | None = None,
        url_label: str = "Ouvrir le salon Discord ↗",
    ) -> None:
        self.notices.append(
            {
                "title": title,
                "lines": list(lines),
                "duration_ms": duration_ms,
                "color": color,
                "url": url,
                "url_label": url_label,
            }
        )
        self.current_mode = "notice"

    def show_loading(self, item: Any, message: str = "") -> None:
        self.loading.append(item)
        self.current_mode = "loading"

    def show_estimate(self, est: Any, **kwargs: Any) -> None:
        self.estimates.append(est)
        self.current_mode = "estimate"

    def show_error(self, message: str, duration_ms: int = 8000) -> None:
        self.errors.append(message)
        self.current_mode = "error"

    def hide(self) -> None:
        self.hidden = True
        self.current_mode = "idle"


class _DiscordListbox:
    def __init__(self) -> None:
        self.items: list[str] = []
        self.state = "normal"

    def configure(self, **kwargs: Any) -> None:
        if "state" in kwargs:
            self.state = kwargs["state"]

    def delete(self, *_args: Any) -> None:
        self.items = []

    def insert(self, _index: Any, text: str) -> None:
        self.items.append(text)


class _DiscordDrainRoot:
    def __init__(self) -> None:
        self.after_calls: list[tuple[int, Any]] = []

    def after(self, ms: int, callback: Any) -> str:
        self.after_calls.append((ms, callback))
        return "after-id"


class _FakeDiscordFilter:
    def __init__(
        self,
        min_maps_per_divine: float = 15.0,
        include_sold: bool = False,
        require_non_corrupted: bool = False,
    ) -> None:
        self.min_maps_per_divine = min_maps_per_divine
        self.include_sold = include_sold
        self.require_non_corrupted = require_non_corrupted


class _FakeDiscordChannelWatcher:
    instances: list["_FakeDiscordChannelWatcher"] = []
    test_result: tuple[str, list[Any]] = ("OK", [])
    test_error: Exception | None = None
    start_error: Exception | None = None

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.started = False
        self.stopped = False
        self.start_calls = 0
        self.stop_calls = 0
        self.test_limits: list[int] = []
        _FakeDiscordChannelWatcher.instances.append(self)

    def start(self) -> None:
        self.start_calls += 1
        if _FakeDiscordChannelWatcher.start_error is not None:
            raise _FakeDiscordChannelWatcher.start_error
        self.started = True

    def stop(self) -> None:
        self.stop_calls += 1
        self.stopped = True
        self.started = False

    def test_latest(self, limit: int = 10) -> tuple[str, list[Any]]:
        self.test_limits.append(limit)
        if _FakeDiscordChannelWatcher.test_error is not None:
            raise _FakeDiscordChannelWatcher.test_error
        status, deals = _FakeDiscordChannelWatcher.test_result
        return status, list(deals)


def _discord_deal(
    mid: Any,
    maps: int = 20,
    divine: int = 1,
    ratio: float | None = None,
    *,
    author: str = "Seller#1",
    **extra: Any,
) -> Any:
    from types import SimpleNamespace

    if ratio is None:
        ratio = (maps / divine) if divine else 0.0
    return SimpleNamespace(
        message_id=str(mid),
        channel_id="645607528297922560",
        author=author,
        content=f"WTS {maps} maps {divine}d",
        maps=maps,
        divine=divine,
        maps_per_divine=ratio,
        stock=None,
        sold=False,
        non_corrupted=True,
        mirrored=False,
        tags=[],
        line=f"{maps} maps = {divine}d",
        timestamp="2026-01-01T00:00:00Z",
        **extra,
    )


def _fake_discord_notice(deal: Any) -> tuple[str, list[str]]:
    return (
        f"Deal T15 — {deal.maps} maps / {deal.divine} divine",
        [
            f"{deal.maps} maps = {deal.divine} divine",
            f"Vendeur : {deal.author}",
            str(getattr(deal, "line", "")),
        ],
    )


def _install_fake_discord_module(monkeypatch: Any) -> Any:
    import waystone_oracle.gui as gui_module
    from types import SimpleNamespace

    _FakeDiscordChannelWatcher.instances = []
    _FakeDiscordChannelWatcher.test_result = ("OK", [])
    _FakeDiscordChannelWatcher.test_error = None
    _FakeDiscordChannelWatcher.start_error = None
    mod = SimpleNamespace(
        DEFAULT_CHANNEL_URL=DISCORD_CHANNEL_URL,
        parse_channel_id=lambda text: str(text).rstrip("/").split("/")[-1],
        DiscordDeal=SimpleNamespace,
        DiscordFilter=_FakeDiscordFilter,
        DiscordChannelWatcher=_FakeDiscordChannelWatcher,
        format_deal_notification=_fake_discord_notice,
    )
    monkeypatch.setattr(gui_module, "discord_watch", mod)
    return mod


def _discord_app(
    tmp_path: Path,
    *,
    config: dict[str, Any] | None = None,
) -> WaystoneOracleApp:
    app = object.__new__(WaystoneOracleApp)
    app._closing = False
    cfg = dict(config or {})
    cfg.setdefault("discord_watch_mode", "bot")
    app.config = normalize_config(cfg)
    app.cache_dir = tmp_path
    app.ui_queue = queue.Queue()
    app.var_status = _InvVar("")
    app.var_discord_status = _InvVar("")
    app.var_discord_test_result = _InvVar("")
    app.var_discord_enabled = _InvVar(bool(app.config["discord_watch_enabled"]))
    app.var_discord_mode = _InvVar(app.config["discord_watch_mode"])
    app.var_discord_bridge_port = _InvVar(str(app.config["discord_bridge_port"]))
    app.var_discord_channel = _InvVar(DISCORD_CHANNEL_URL)
    app.var_discord_token = _InvVar("")
    app.var_discord_min_ratio = _InvVar("15")
    app.var_discord_include_sold = _InvVar(False)
    app.var_discord_require_non_corrupted = _InvVar(False)
    app.var_discord_poll_interval = _InvVar("15")
    app._discord_watcher = None
    app._discord_watcher_sig = None
    app._discord_bridge = None
    app._discord_bridge_sig = None
    app._discord_history = []
    app._discord_pending_notices = []
    app._discord_beep_enabled = False
    app._settings_discord_history_list = None
    app._settings_discord_token_entry = None
    app._clipboard_gen = 1
    app.toast = _DiscordToast()
    app.root = _DiscordDrainRoot()
    app.errors = []
    app._report_ui_error = lambda context, exc: app.errors.append(f"{context}:{exc}")
    return app


def test_discord_watcher_lifecycle_start_stop_restart_and_token_warning(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import waystone_oracle.gui as gui_module

    _install_fake_discord_module(monkeypatch)
    app = _discord_app(
        tmp_path,
        config={
            "discord_watch_enabled": True,
            "discord_channel_url": DISCORD_CHANNEL_URL,
            "discord_bot_token": "tok-lifecycle",
            "discord_min_maps_per_divine": 15.0,
            "discord_include_sold": False,
            "discord_require_non_corrupted": False,
            "discord_poll_interval_seconds": 15,
        },
    )
    app._apply_discord_watch_config()
    assert len(_FakeDiscordChannelWatcher.instances) == 1
    watcher = _FakeDiscordChannelWatcher.instances[0]
    assert watcher.started is True
    assert watcher.start_calls == 1
    assert watcher.kwargs["channel_url"] == DISCORD_CHANNEL_URL
    assert watcher.kwargs["token"] == "tok-lifecycle"
    assert str(watcher.kwargs["state_path"]).endswith("discord_watch_state.json")
    assert watcher.kwargs["poll_interval_sec"] == 15.0
    filt = watcher.kwargs["deal_filter"]
    assert isinstance(filt, _FakeDiscordFilter)
    assert filt.min_maps_per_divine == 15.0
    assert filt.include_sold is False
    assert filt.require_non_corrupted is False
    assert callable(watcher.kwargs["on_deals"])
    assert callable(watcher.kwargs["on_status"])
    assert app._discord_watcher is watcher
    assert "Connexion" in app.var_discord_status.value
    assert "tok-lifecycle" not in app.var_discord_status.value

    # Same config applied again: no restart.
    app._apply_discord_watch_config()
    assert len(_FakeDiscordChannelWatcher.instances) == 1
    assert watcher.stop_calls == 0

    # Settings change (filter/interval/token) recreates with new params.
    app.config["discord_min_maps_per_divine"] = 25.0
    app.config["discord_include_sold"] = True
    app.config["discord_require_non_corrupted"] = True
    app.config["discord_poll_interval_seconds"] = 30
    app._apply_discord_watch_config()
    assert watcher.stopped is True and watcher.stop_calls == 1
    assert len(_FakeDiscordChannelWatcher.instances) == 2
    watcher2 = _FakeDiscordChannelWatcher.instances[1]
    assert watcher2.started is True
    assert watcher2.kwargs["poll_interval_sec"] == 30.0
    assert watcher2.kwargs["deal_filter"].min_maps_per_divine == 25.0
    assert watcher2.kwargs["deal_filter"].include_sold is True
    assert watcher2.kwargs["deal_filter"].require_non_corrupted is True
    assert app._discord_watcher is watcher2

    # Disabled via settings: stops safely, no new watcher.
    app.config["discord_watch_enabled"] = False
    app._apply_discord_watch_config()
    assert watcher2.stopped is True
    assert app._discord_watcher is None
    assert app.var_discord_status.value == "Veille Discord désactivée."

    # Disabled by default: never starts anything.
    fresh = _discord_app(tmp_path, config={"discord_bot_token": "tok-idle"})
    count_before = len(_FakeDiscordChannelWatcher.instances)
    fresh._apply_discord_watch_config()
    assert len(_FakeDiscordChannelWatcher.instances) == count_before
    assert fresh._discord_watcher is None

    # Enabled without token: no start + warning in Settings label and status bar.
    app.var_status = _InvVar("")
    app.config["discord_watch_enabled"] = True
    app.config["discord_bot_token"] = ""
    app._apply_discord_watch_config()
    assert len(_FakeDiscordChannelWatcher.instances) == count_before
    assert app._discord_watcher is None
    assert app.var_discord_status.value == gui_module.DISCORD_TOKEN_REQUIRED_TEXT
    assert app.var_status.value == gui_module.DISCORD_TOKEN_REQUIRED_TEXT

    # Enabled without channel: warning, no start.
    app.var_status = _InvVar("")
    app.config["discord_bot_token"] = "tok-ok"
    app.config["discord_channel_url"] = ""
    app._apply_discord_watch_config()
    assert app._discord_watcher is None
    assert "salon Discord requis" in app.var_discord_status.value

    # Start failure is reported with the token masked (never leaked).
    app.config["discord_channel_url"] = DISCORD_CHANNEL_URL
    _FakeDiscordChannelWatcher.start_error = RuntimeError(
        "HTTP 401 with token tok-leaky-secret"
    )
    app.config["discord_bot_token"] = "tok-leaky-secret"
    app._apply_discord_watch_config()
    assert app._discord_watcher is None
    assert "Erreur Discord" in app.var_discord_status.value
    assert "tok-leaky-secret" not in app.var_discord_status.value
    assert "tok-leaky-secret" not in app.var_status.value
    assert "••••••" in app.var_discord_status.value


def test_discord_deals_queue_toast_history_status_and_pending_when_loading(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _install_fake_discord_module(monkeypatch)
    app = _discord_app(
        tmp_path, config={"discord_channel_url": DISCORD_CHANNEL_URL}
    )
    app._settings_discord_history_list = _DiscordListbox()

    deal_a = _discord_deal(1, 20, 1, 15.0, author="Alpha#1")
    deal_b = _discord_deal(2, 60, 3, 25.0, author="Beta#2")
    deal_c = _discord_deal(3, 30, 2, 12.0, author="Gamma#3")
    app.ui_queue.put(("discord_deals", [deal_a, deal_b, deal_c]))
    app._drain_ui_queue()

    assert len(app.toast.notices) == 1
    notice = app.toast.notices[0]
    assert "Deal T15 — 60 maps / 3 divine" in notice["title"]
    assert any("60 maps = 3 divine" in line for line in notice["lines"])
    assert any("Vendeur : Beta#2" in line for line in notice["lines"])
    assert any("3 deals dans le message" in line for line in notice["lines"])
    assert notice["duration_ms"] == 12000
    assert notice["color"] == "#38BDF8"
    assert notice["url"] == DISCORD_CHANNEL_URL
    assert app.toast.current_mode == "notice"
    assert app.var_status.value == "Deal Discord T15 : 60 maps / 3 divine"
    assert len(app._discord_history) == 3
    assert app._settings_discord_history_list.items
    assert app._settings_discord_history_list.state == "disabled"
    assert "20 maps / 1 divine" in app._settings_discord_history_list.items[0]
    assert any(
        "60 maps / 3 divine" in item
        for item in app._settings_discord_history_list.items
    )
    # Drain reschedules itself.
    assert app.root.after_calls and app.root.after_calls[-1][0] == UI_QUEUE_POLL_MS

    # Single deal notice omits the multi-deal count line.
    single = _discord_deal(4, 80, 4, 20.0, author="Delta#4")
    app._handle_ui_message("discord_deals", [single])
    assert len(app.toast.notices) == 2
    single_notice = app.toast.notices[-1]
    assert not any("deals dans le message" in line for line in single_notice["lines"])
    assert "Deal Discord T15 : 80 maps / 4 divine" == app.var_status.value

    # History capped at 20, newest first, listbox refreshed.
    for idx in range(5, 30):
        app._handle_ui_message(
            "discord_deals", [_discord_deal(idx, 20, 1, 20.0, author=f"S{idx}")]
        )
    assert len(app._discord_history) == 20
    assert app._discord_history[0]["deal"].message_id == "29"
    assert app._discord_history[-1]["deal"].message_id == "10"
    assert len(app._settings_discord_history_list.items) == 20

    # While a loading toast is active, deal notices are queued (not shown yet)
    # and flushed right after an error/estimate dispatch replaces loading.
    app.toast.notices.clear()
    app.toast.current_mode = "loading"
    queued = _discord_deal(100, 40, 2, 20.0, author="Queued#1")
    app._handle_ui_message("discord_deals", [queued])
    assert app.toast.notices == []
    assert len(app._discord_pending_notices) == 1
    app._handle_ui_message(
        "clipboard_status", {"generation": 1, "message": "échec live test"}
    )
    assert len(app.toast.errors) == 1
    assert len(app.toast.notices) == 1
    assert "40 maps / 2 divine" in app.toast.notices[0]["title"]
    assert app._discord_pending_notices == []
    assert app.toast.current_mode == "notice"

    # While still loading, explicit flush keeps pending.
    app.toast.current_mode = "loading"
    app._handle_ui_message("discord_deals", [_discord_deal(101, 20, 1, 20.0)])
    app._flush_discord_pending_notices()
    assert len(app._discord_pending_notices) == 1
    app.toast.current_mode = "estimate"
    app._flush_discord_pending_notices()
    assert app._discord_pending_notices == []
    assert len(app.toast.notices) == 2

    # Status updates only touch the Discord settings label, token stays masked.
    app.config["discord_bot_token"] = "tok-status-secret"
    app.var_status.value = "unchanged"
    app._handle_ui_message(
        "discord_status", "Connecté (tok-status-secret) — dernière vérif 12:00"
    )
    assert "tok-status-secret" not in app.var_discord_status.value
    assert "••••••" in app.var_discord_status.value
    assert app.var_status.value == "unchanged"


def test_discord_worker_callbacks_only_enqueue_and_never_touch_tk(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _install_fake_discord_module(monkeypatch)
    app = _discord_app(
        tmp_path,
        config={"discord_bot_token": "tok-worker-secret"},
    )

    class _BoomVar:
        def get(self) -> Any:
            raise AssertionError("worker must not read Tk vars")

        def set(self, _value: Any) -> None:
            raise AssertionError("worker must not set Tk vars")

    app.var_status = _BoomVar()
    app.var_discord_status = _BoomVar()
    deal = _discord_deal(1, 20, 1, 20.0)
    app._on_discord_deals_from_worker([deal])
    kind, payload = app.ui_queue.get_nowait()
    assert kind == "discord_deals"
    assert payload == [deal]

    app._on_discord_status_from_worker("bot prêt tok-worker-secret")
    kind, payload = app.ui_queue.get_nowait()
    assert kind == "discord_status"
    assert "tok-worker-secret" not in payload
    assert "••••••" in payload


def test_discord_test_channel_now_missing_token_sync_and_result_label(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import waystone_oracle.gui as gui_module

    _install_fake_discord_module(monkeypatch)
    monkeypatch.setattr(gui_module.threading, "Thread", _SyncThread)
    app = _discord_app(tmp_path)
    app.var_status = _InvVar("")

    # Missing token: graceful warning, no watcher/test worker.
    app.var_discord_token = _InvVar("")
    app._test_discord_channel_now()
    assert app.var_discord_status.value == gui_module.DISCORD_TOKEN_REQUIRED_TEXT
    assert app.var_status.value == gui_module.DISCORD_TOKEN_REQUIRED_TEXT
    assert _FakeDiscordChannelWatcher.instances == []
    assert app.ui_queue.empty()

    # Configured current fields (even with watch disabled) run test_latest().
    deal1 = _discord_deal(1, 20, 1, 20.0, author="Alpha#1")
    deal2 = _discord_deal(2, 60, 3, 20.0, author="Beta#2")
    extra = [_discord_deal(i, 20, 1, 20.0) for i in range(3, 9)]
    _FakeDiscordChannelWatcher.test_result = ("7 message(s) analysé(s)", [deal1, deal2] + extra)
    app.var_discord_token = _InvVar("tok-test-secret")
    app.var_discord_channel = _InvVar("1491928227063529542")
    app.var_discord_min_ratio = _InvVar("18")
    app.var_discord_include_sold = _InvVar(True)
    app.var_discord_require_non_corrupted = _InvVar(True)
    app.var_discord_poll_interval = _InvVar("25")
    app._test_discord_channel_now()

    assert len(_FakeDiscordChannelWatcher.instances) == 1
    ephemeral = _FakeDiscordChannelWatcher.instances[0]
    assert ephemeral.started is False and ephemeral.start_calls == 0
    assert ephemeral.kwargs["state_path"] is None  # no baseline mutation
    assert ephemeral.kwargs["channel_url"] == "1491928227063529542"
    assert ephemeral.kwargs["token"] == "tok-test-secret"
    assert ephemeral.kwargs["poll_interval_sec"] == 25.0
    assert ephemeral.kwargs["deal_filter"].min_maps_per_divine == 18.0
    assert ephemeral.kwargs["deal_filter"].include_sold is True
    assert ephemeral.kwargs["deal_filter"].require_non_corrupted is True
    assert ephemeral.test_limits == [10]

    kind, payload = app.ui_queue.get_nowait()
    assert kind == "discord_test_result"
    assert payload["status"] == "7 message(s) analysé(s)"
    assert payload["error"] is False
    app._handle_ui_message(kind, payload)
    result = app.var_discord_test_result.value
    assert "7 message(s) analysé(s)" in result
    assert "5 deal(s) T15 détecté(s)" in result
    bullet_lines = [line for line in result.splitlines() if line.startswith("• ")]
    assert len(bullet_lines) == 5
    assert any("20 maps = 1 divine" in line for line in bullet_lines)
    assert app.var_discord_status.value == "7 message(s) analysé(s)"

    # Error path exposes a readable message with token masked, no crash.
    _FakeDiscordChannelWatcher.test_error = RuntimeError(
        "401 non autorisé pour tok-test-secret"
    )
    app._test_discord_channel_now()
    kind, payload = app.ui_queue.get_nowait()
    assert kind == "discord_test_result"
    assert payload["error"] is True
    assert "401" in payload["status"]
    assert "tok-test-secret" not in payload["status"]
    assert "••••••" in payload["status"]
    app._handle_ui_message(kind, payload)
    assert "401" in app.var_discord_test_result.value
    assert "tok-test-secret" not in app.var_discord_test_result.value
    assert "Aucun deal T15" not in app.var_discord_test_result.value


def test_discord_close_stops_watcher_and_clears_pending(tmp_path: Path) -> None:
    app = _inventory_app(_FakeInventoryPricer())
    app.toast = _DiscordToast()
    watcher = _FakeDiscordChannelWatcher()
    watcher.started = True
    app._discord_watcher = watcher
    app._discord_watcher_sig = ("sig",)
    bridge = _FakeDiscordBridgeServer(
        port=8766,
        channel_url=DISCORD_CHANNEL_URL,
        deal_filter=None,
        state_path=None,
        on_deals=None,
        on_status=None,
    )
    app._discord_bridge = bridge
    app._discord_bridge_sig = ("sig",)
    app._discord_pending_notices = [{"title": "Deal", "lines": ["20 maps"]}]
    app._on_close(force_exit=False)
    assert watcher.stopped is True
    assert watcher.stop_calls == 1
    assert bridge.stop_calls == 1
    assert app._discord_watcher is None
    assert app._discord_bridge is None
    assert app._discord_pending_notices == []
    assert app.errors == []
    # Safe when no watcher was ever created/started.
    app2 = _inventory_app(_FakeInventoryPricer())
    app2.toast = _DiscordToast()
    assert not hasattr(app2, "_discord_watcher")
    app2._on_close(force_exit=False)
    assert app2.errors == []


class _FakeDiscordBridgeServer:
    instances: list["_FakeDiscordBridgeServer"] = []
    start_result: tuple[bool, str] = (True, "")
    start_error: Exception | None = None

    def __init__(
        self,
        *,
        port: int = 8766,
        channel_url: str = "",
        deal_filter: Any = None,
        state_path: Any = None,
        on_deals: Any = None,
        on_status: Any = None,
        **_extra: Any,
    ) -> None:
        self.kwargs = {
            "port": port,
            "channel_url": channel_url,
            "deal_filter": deal_filter,
            "state_path": state_path,
            "on_deals": on_deals,
            "on_status": on_status,
        }
        self.port = port
        self.running = False
        self.start_calls = 0
        self.stop_calls = 0
        self.snapshot: dict[str, Any] = {
            "running": True,
            "port": port,
            "channel_id": "1491928227063529542",
            "extension_connected": False,
            "last_heartbeat_at": 0.0,
            "last_ingest_at": 0.0,
            "seen_count": 0,
            "message": f"Pont extension actif sur le port {port}.",
        }
        _FakeDiscordBridgeServer.instances.append(self)

    @property
    def is_running(self) -> bool:
        return self.running

    def start(self) -> tuple[bool, str]:
        self.start_calls += 1
        if _FakeDiscordBridgeServer.start_error is not None:
            raise _FakeDiscordBridgeServer.start_error
        ok, msg = _FakeDiscordBridgeServer.start_result
        self.running = bool(ok)
        return bool(ok), msg

    def stop(self) -> None:
        self.stop_calls += 1
        self.running = False

    def status_snapshot(self) -> dict[str, Any]:
        snap = dict(self.snapshot)
        snap["running"] = self.running
        return snap


class _TimerRoot:
    def __init__(self) -> None:
        self.after_calls: list[tuple[int, Any]] = []
        self.cancelled: list[Any] = []

    def after(self, ms: int, callback: Any) -> str:
        self.after_calls.append((ms, callback))
        return f"timer-{len(self.after_calls)}"

    def after_cancel(self, aid: Any) -> None:
        self.cancelled.append(aid)


class _FakeTkWindow:
    def grab_release(self) -> None:
        pass

    def destroy(self) -> None:
        pass


def _install_fake_bridge_module(monkeypatch: Any) -> Any:
    import waystone_oracle.gui as gui_module
    from types import SimpleNamespace

    _FakeDiscordBridgeServer.instances = []
    _FakeDiscordBridgeServer.start_result = (True, "")
    _FakeDiscordBridgeServer.start_error = None
    mod = SimpleNamespace(
        DEFAULT_BRIDGE_PORT=8766,
        DiscordBridgeServer=_FakeDiscordBridgeServer,
    )
    monkeypatch.setattr(gui_module, "discord_bridge", mod)
    return mod


def test_discord_extension_config_defaults_normalization_and_live_files() -> None:
    assert DEFAULT_CONFIG["discord_watch_mode"] == "extension"
    assert DEFAULT_CONFIG["discord_bridge_port"] == 8766
    assert DEFAULT_CONFIG["discord_watch_enabled"] is False
    defaults = normalize_config({})
    assert defaults["discord_watch_mode"] == "extension"
    assert defaults["discord_bridge_port"] == 8766
    assert defaults["discord_watch_enabled"] is False

    # Unknown/non-string modes normalize to extension; bot is preserved.
    for bad in ("Bot", " BOT ", "unknown", "", None, 123, True):
        normalized = normalize_config({"discord_watch_mode": bad})
        if bad == "Bot" or (isinstance(bad, str) and bad.strip().lower() == "bot"):
            assert normalized["discord_watch_mode"] == "bot"
        else:
            assert normalized["discord_watch_mode"] == "extension"
    assert normalize_config({"discord_watch_mode": "extension"})[
        "discord_watch_mode"
    ] == "extension"

    # Port clamps into 1024..65535; invalid values fall back to 8766.
    assert normalize_config({"discord_bridge_port": 9000})["discord_bridge_port"] == 9000
    assert normalize_config({"discord_bridge_port": 500})["discord_bridge_port"] == 1024
    assert normalize_config({"discord_bridge_port": 70000})["discord_bridge_port"] == 65535
    for bad in ("nope", None, True, "nan"):
        assert normalize_config({"discord_bridge_port": bad})[
            "discord_bridge_port"
        ] == 8766

    raw = {
        "discord_watch_enabled": False,
        "discord_watch_mode": "extension",
        "discord_bridge_port": 8766,
        "discord_bot_token": "",
        "discord_channel_url": DISCORD_CHANNEL_URL,
        "discord_min_maps_per_divine": 15.0,
        "discord_include_sold": False,
        "discord_require_non_corrupted": False,
        "discord_poll_interval_seconds": 15,
        "egress_routes": [{"id": "direct", "proxy": "", "priority": 10}],
        "toast_position": {"x": 1, "y": 2},
        "custom_future_key": {"keep": True},
    }
    cfg = normalize_config(raw)
    assert cfg["discord_watch_mode"] == "extension"
    assert cfg["discord_bridge_port"] == 8766
    assert cfg["discord_bot_token"] == ""
    assert cfg["egress_routes"] == raw["egress_routes"]
    assert cfg["toast_position"] == {"x": 1, "y": 2}
    assert cfg["custom_future_key"] == {"keep": True}

    project = Path(__file__).resolve().parents[1]
    example_path = project / "config.example.json"
    assert example_path.exists()
    payload = json.loads(example_path.read_text(encoding="utf-8"))
    assert payload["discord_watch_mode"] == "extension"
    assert payload["discord_bridge_port"] == 8766
    assert payload["discord_watch_enabled"] is False
    assert payload["discord_bot_token"] == ""
    assert payload["discord_channel_url"] == DISCORD_CHANNEL_URL
    assert "egress_routes" in payload
    assert "thresholds" in payload
    assert "toast_position" in payload
    assert "inventory_overlay" in payload
    live_path = project / "config.json"
    if live_path.exists():
        _assert_runtime_config_file_is_compatible(live_path)


def test_discord_extension_mode_lifecycle_starts_bridge_not_bot(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import waystone_oracle.gui as gui_module

    _install_fake_discord_module(monkeypatch)
    _install_fake_bridge_module(monkeypatch)
    app = _discord_app(
        tmp_path,
        config={
            "discord_watch_enabled": True,
            "discord_watch_mode": "extension",
            "discord_bridge_port": 8790,
            "discord_channel_url": DISCORD_CHANNEL_URL,
            "discord_bot_token": "",
        },
    )
    app._apply_discord_watch_config()

    assert _FakeDiscordChannelWatcher.instances == []
    assert len(_FakeDiscordBridgeServer.instances) == 1
    bridge = _FakeDiscordBridgeServer.instances[0]
    assert app._discord_bridge is bridge
    assert app._discord_watcher is None
    assert bridge.running is True
    assert bridge.start_calls == 1
    assert bridge.kwargs["port"] == 8790
    assert bridge.kwargs["channel_url"] == DISCORD_CHANNEL_URL
    assert isinstance(bridge.kwargs["deal_filter"], _FakeDiscordFilter)
    assert bridge.kwargs["deal_filter"].min_maps_per_divine == 15.0
    assert str(bridge.kwargs["state_path"]).replace("\\", "/").endswith(
        "discord_bridge_state.json"
    )
    assert callable(bridge.kwargs["on_deals"])
    assert callable(bridge.kwargs["on_status"])
    assert "Pont extension actif" in app.var_discord_status.value
    assert gui_module.DISCORD_EXTENSION_INSTALL_HINT in app.var_discord_status.value

    # Same config again: no restart.
    app._apply_discord_watch_config()
    assert len(_FakeDiscordBridgeServer.instances) == 1
    assert bridge.stop_calls == 0

    # Port change restarts the bridge with the new port.
    app.config["discord_bridge_port"] = 8791
    app._apply_discord_watch_config()
    assert bridge.stop_calls == 1
    assert len(_FakeDiscordBridgeServer.instances) == 2
    bridge2 = _FakeDiscordBridgeServer.instances[1]
    assert bridge2.kwargs["port"] == 8791
    assert app._discord_bridge is bridge2

    # Filter change restarts too.
    app.config["discord_min_maps_per_divine"] = 22.0
    app.config["discord_include_sold"] = True
    app.config["discord_require_non_corrupted"] = True
    app._apply_discord_watch_config()
    assert bridge2.stop_calls == 1
    bridge3 = _FakeDiscordBridgeServer.instances[2]
    assert bridge3.kwargs["deal_filter"].min_maps_per_divine == 22.0
    assert bridge3.kwargs["deal_filter"].include_sold is True
    assert bridge3.kwargs["deal_filter"].require_non_corrupted is True

    # Disabling stops the bridge and shows the disabled status.
    app.config["discord_watch_enabled"] = False
    app._apply_discord_watch_config()
    assert bridge3.stop_calls == 1
    assert app._discord_bridge is None
    assert app.var_discord_status.value == gui_module.DISCORD_DISABLED_TEXT


def test_discord_extension_bridge_start_failure_is_a_warning(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _install_fake_discord_module(monkeypatch)
    _install_fake_bridge_module(monkeypatch)
    app = _discord_app(
        tmp_path,
        config={
            "discord_watch_enabled": True,
            "discord_watch_mode": "extension",
            "discord_bridge_port": 8766,
            "discord_channel_url": DISCORD_CHANNEL_URL,
        },
    )
    _FakeDiscordBridgeServer.start_result = (False, "port 8766 déjà utilisé")
    app._apply_discord_watch_config()
    assert app._discord_bridge is None
    assert app._discord_watcher is None
    assert "indisponible" in app.var_discord_status.value.lower()
    assert "déjà utilisé" in app.var_discord_status.value
    assert "indisponible" in app.var_status.value.lower()

    # Exception during start is also handled without crashing.
    _FakeDiscordBridgeServer.start_error = RuntimeError("bind failed")
    app._apply_discord_watch_config()
    assert app._discord_bridge is None
    assert "indisponible" in app.var_discord_status.value.lower()
    assert "bind failed" in app.var_discord_status.value
    assert app.errors == []


def test_discord_extension_deals_and_status_callbacks_route_through_ui_queue(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import waystone_oracle.gui as gui_module

    _install_fake_discord_module(monkeypatch)
    _install_fake_bridge_module(monkeypatch)
    app = _discord_app(
        tmp_path,
        config={
            "discord_watch_enabled": True,
            "discord_watch_mode": "extension",
            "discord_bridge_port": 8766,
            "discord_channel_url": DISCORD_CHANNEL_URL,
        },
    )
    app._settings_discord_history_list = _DiscordListbox()
    app._apply_discord_watch_config()
    bridge = _FakeDiscordBridgeServer.instances[0]
    on_deals = bridge.kwargs["on_deals"]
    on_status = bridge.kwargs["on_status"]

    deal_a = _discord_deal(1, 20, 1, 15.0, author="Alpha#1")
    deal_b = _discord_deal(2, 60, 3, 25.0, author="Beta#2")
    on_deals([deal_a, deal_b])
    kind, payload = app.ui_queue.get_nowait()
    assert kind == "discord_deals"
    assert payload == [deal_a, deal_b]
    app.ui_queue.put((kind, payload))
    app._drain_ui_queue()
    assert len(app.toast.notices) == 1
    assert "60 maps / 3 divine" in app.toast.notices[0]["title"]
    assert app.var_status.value == "Deal Discord T15 : 60 maps / 3 divine"
    assert len(app._discord_history) == 2
    assert any("60 maps / 3 divine" in row for row in app._settings_discord_history_list.items)

    # Generic extension status updates the settings label with the hint and
    # never overwrites the app status bar or a toast.
    app.var_status.value = "unchanged"
    on_status("Extension connectée")
    kind, payload = app.ui_queue.get_nowait()
    assert kind == "discord_status"
    assert payload == "Extension connectée"
    app.ui_queue.put((kind, payload))
    app._drain_ui_queue()
    assert "Extension connectée" in app.var_discord_status.value
    assert gui_module.DISCORD_EXTENSION_INSTALL_HINT in app.var_discord_status.value
    assert app.var_status.value == "unchanged"
    assert len(app.toast.notices) == 1
    # Same status twice is deduped (no spam).
    app._handle_discord_status("Extension connectée")
    assert app.var_discord_status.value.count("Extension connectée") == 1


def test_discord_switch_between_extension_and_bot_stops_the_other(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _install_fake_discord_module(monkeypatch)
    _install_fake_bridge_module(monkeypatch)
    app = _discord_app(
        tmp_path,
        config={
            "discord_watch_enabled": True,
            "discord_watch_mode": "extension",
            "discord_bridge_port": 8766,
            "discord_channel_url": DISCORD_CHANNEL_URL,
            "discord_bot_token": "tok-switch",
        },
    )
    app._apply_discord_watch_config()
    assert len(_FakeDiscordBridgeServer.instances) == 1
    bridge = _FakeDiscordBridgeServer.instances[0]
    assert _FakeDiscordChannelWatcher.instances == []

    # Switch extension -> bot: bridge stops, bot watcher starts.
    app.config["discord_watch_mode"] = "bot"
    app._apply_discord_watch_config()
    assert bridge.stop_calls == 1
    assert app._discord_bridge is None
    assert len(_FakeDiscordChannelWatcher.instances) == 1
    watcher = _FakeDiscordChannelWatcher.instances[0]
    assert watcher.started is True
    assert app._discord_watcher is watcher

    # Bot mode still requires a token.
    app.config["discord_bot_token"] = ""
    app._apply_discord_watch_config()
    assert watcher.stop_calls == 1
    assert app._discord_watcher is None
    assert "Token bot Discord requis" in app.var_discord_status.value
    assert len(_FakeDiscordChannelWatcher.instances) == 1
    assert len(_FakeDiscordBridgeServer.instances) == 1

    # Switch bot -> extension: bot watcher stops, bridge starts.
    app.config["discord_bot_token"] = "tok-switch"
    app.config["discord_watch_mode"] = "bot"
    app._apply_discord_watch_config()
    watcher2 = _FakeDiscordChannelWatcher.instances[-1]
    assert watcher2.started is True
    app.config["discord_watch_mode"] = "extension"
    app._apply_discord_watch_config()
    assert watcher2.stop_calls == 1
    assert app._discord_watcher is None
    assert len(_FakeDiscordBridgeServer.instances) == 2
    assert app._discord_bridge is _FakeDiscordBridgeServer.instances[1]


def test_discord_extension_test_button_displays_connected_waiting_and_disabled(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import waystone_oracle.gui as gui_module

    _install_fake_discord_module(monkeypatch)
    _install_fake_bridge_module(monkeypatch)
    monkeypatch.setattr(gui_module.time, "time", lambda: 1000.0)

    # Watch disabled: no bridge started, clear message.
    app = _discord_app(
        tmp_path,
        config={
            "discord_watch_enabled": False,
            "discord_watch_mode": "extension",
            "discord_channel_url": DISCORD_CHANNEL_URL,
        },
    )
    app._test_discord_channel_now()
    assert _FakeDiscordBridgeServer.instances == []
    assert _FakeDiscordChannelWatcher.instances == []
    assert app.var_discord_status.value == gui_module.DISCORD_EXTENSION_TEST_DISABLED_TEXT
    assert app.var_discord_test_result.value == gui_module.DISCORD_EXTENSION_TEST_DISABLED_TEXT

    # Watch enabled: save/apply runs first and starts the bridge.
    app.config["discord_watch_enabled"] = True
    app.var_discord_enabled = _InvVar(True)
    save_calls: list[bool] = []

    def _fake_save(*, silent: bool = False) -> bool:
        save_calls.append(bool(silent))
        app._apply_discord_watch_config()
        return True

    app._save_ui_config = _fake_save  # type: ignore[method-assign]
    app._test_discord_channel_now()
    assert save_calls == [True]
    assert len(_FakeDiscordBridgeServer.instances) == 1
    bridge = _FakeDiscordBridgeServer.instances[0]
    bridge.snapshot.update(
        {
            "extension_connected": False,
            "last_heartbeat_at": 0.0,
            "last_ingest_at": 0.0,
        }
    )
    # First call above had no connection: waiting message is shown.
    assert app.var_discord_test_result.value == gui_module.DISCORD_EXTENSION_WAITING_TEXT
    assert gui_module.DISCORD_EXTENSION_WAITING_TEXT in app.var_discord_status.value
    assert gui_module.DISCORD_EXTENSION_INSTALL_HINT in app.var_discord_status.value

    # Connected: last activity age from heartbeat/ingest is displayed.
    bridge.snapshot.update(
        {
            "extension_connected": True,
            "last_heartbeat_at": 995.0,
            "last_ingest_at": 990.0,
        }
    )
    app._test_discord_channel_now()
    expected = "Extension connectée — dernière activité il y a 5s"
    assert app.var_discord_test_result.value == expected
    assert expected in app.var_discord_status.value
    assert gui_module.DISCORD_EXTENSION_INSTALL_HINT in app.var_discord_status.value
    # Test does not restart an already running bridge with identical config.
    assert len(_FakeDiscordBridgeServer.instances) == 1
    assert bridge.start_calls == 1

    # Enabled but bridge failed to start: test reports the warning instead of crashing.
    _FakeDiscordBridgeServer.start_result = (False, "port occupé")
    app2 = _discord_app(
        tmp_path,
        config={
            "discord_watch_enabled": True,
            "discord_watch_mode": "extension",
            "discord_channel_url": DISCORD_CHANNEL_URL,
        },
    )
    app2._save_ui_config = lambda **_kwargs: True  # type: ignore[method-assign]
    app2._test_discord_channel_now()
    assert "indisponible" in app2.var_discord_test_result.value.lower()
    assert "port occupé" in app2.var_discord_test_result.value


def test_discord_extension_folder_open_guard_and_help(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import waystone_oracle.gui as gui_module

    messages: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gui_module.messagebox,
        "showinfo",
        lambda title, text, **_kw: messages.append((str(title), str(text))),
    )
    app = _discord_app(tmp_path, config={"discord_watch_mode": "extension"})
    app.app_dir = tmp_path
    folder = tmp_path / "discord_bridge_extension"

    # Missing folder: guarded, shows a message, no crash.
    assert app._open_discord_extension_folder() is False
    assert "introuvable" in app.var_discord_status.value
    assert messages and "introuvable" in messages[-1][1]

    # Existing folder: calls os.startfile with the folder path.
    folder.mkdir()
    opened: list[str] = []
    monkeypatch.setattr(gui_module.os, "startfile", lambda p: opened.append(str(p)))
    assert app._open_discord_extension_folder() is True
    assert opened == [str(folder)]

    # startfile error is guarded.
    def _boom(_path: str) -> None:
        raise OSError("shell unavailable")

    monkeypatch.setattr(gui_module.os, "startfile", _boom)
    assert app._open_discord_extension_folder() is False
    assert "Impossible d'ouvrir" in app.var_discord_status.value
    assert "Impossible d'ouvrir" in messages[-1][1]

    # Help text contains concise install steps.
    text = app._show_discord_extension_help()
    assert "Charger l'extension non empaquetée" in text
    assert "Discord Web" in text
    assert "discord_bridge_extension" in text
    assert messages[-1][0] == "Installer l'extension Discord"


def test_discord_extension_status_timer_updates_label_and_stops_on_close_settings(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import waystone_oracle.gui as gui_module

    _install_fake_discord_module(monkeypatch)
    _install_fake_bridge_module(monkeypatch)
    monkeypatch.setattr(gui_module.time, "time", lambda: 2000.0)
    app = _discord_app(
        tmp_path,
        config={
            "discord_watch_enabled": True,
            "discord_watch_mode": "extension",
            "discord_channel_url": DISCORD_CHANNEL_URL,
        },
    )
    root = _TimerRoot()
    app.root = root
    app._settings_window = _FakeTkWindow()
    app._apply_discord_watch_config()
    bridge = _FakeDiscordBridgeServer.instances[0]
    app.var_discord_test_result.value = "keep me"

    # Connected snapshot: label shows activity age + install hint, schedules next tick.
    bridge.snapshot.update(
        {"extension_connected": True, "last_heartbeat_at": 1998.0, "last_ingest_at": 0.0}
    )
    app._tick_discord_bridge_status()
    assert "Extension connectée — dernière activité il y a 2s" in app.var_discord_status.value
    assert gui_module.DISCORD_EXTENSION_INSTALL_HINT in app.var_discord_status.value
    assert app.var_discord_test_result.value == "keep me"
    assert root.after_calls and root.after_calls[-1] == (
        2000,
        app._tick_discord_bridge_status,
    )
    assert app._settings_discord_bridge_after_id == "timer-1"

    # Waiting snapshot updates the label to waiting text (+hint).
    bridge.snapshot.update({"extension_connected": False})
    app._tick_discord_bridge_status()
    assert gui_module.DISCORD_EXTENSION_WAITING_TEXT in app.var_discord_status.value
    assert gui_module.DISCORD_EXTENSION_INSTALL_HINT in app.var_discord_status.value
    assert len(root.after_calls) == 2

    # Closing settings cancels the pending after callback and clears state.
    pending_id = app._settings_discord_bridge_after_id
    app._close_settings()
    assert pending_id in root.cancelled
    assert app._settings_discord_bridge_after_id is None
    assert app._settings_window is None

    # Tick with no settings window does nothing and does not reschedule.
    count_before = len(root.after_calls)
    app._tick_discord_bridge_status()
    assert len(root.after_calls) == count_before

    # Bot mode never schedules the extension polling timer.
    app._settings_window = _FakeTkWindow()
    app.config["discord_watch_mode"] = "bot"
    app.var_discord_mode = _InvVar("bot")
    app._schedule_discord_status_tick()
    assert app._settings_discord_bridge_after_id is None
    assert len(root.after_calls) == count_before
