"""Unit tests for WaystoneOracle V2 (Monotonic Bounds [L, U] + SQLite + Cascade Budget)."""

from __future__ import annotations

import copy
import json
import threading
import urllib.parse
from pathlib import Path
from typing import Any

import pytest

from waystone_oracle.config import DEFAULT_CONFIG, build_startup_command
from waystone_oracle.market_store import MarketStore, age_margin
from waystone_oracle.models import (
    CONFIDENCE_A_CONFIRMER,
    CONFIDENCE_FIABLE,
    CONFIDENCE_PEU_FIABLE,
    BucketKey,
    ComparableListing,
    PriceEstimate,
    PriceTier,
    WaystoneItem,
    WaystoneStats,
)
from waystone_oracle.parser import (
    detect_mods_and_bricks,
    parse_trade_fetch_entry,
    parse_waystone_clipboard,
)
from waystone_oracle.pricing import (
    WaystonePricer,
    base_anchor_keys,
    build_bucket_key,
    build_site_bucket_key,
    compute_robust_prices,
    deduplicate_by_seller,
    is_obvious_big_peak,
    tier_for_price_chaos,
)
from waystone_oracle.rate_limiter import (
    EgressPool,
    TradeRateLimiter,
    build_egress_pool,
    limiter_status_rows,
    parse_egress_routes,
)
from waystone_oracle.scan_snapshot import load_scan_snapshot, save_scan_snapshot
from waystone_oracle.trade_client import (
    Trade2Client,
    resolve_brick_stat_ids,
    resolve_map_filters,
    resolve_softcore_league,
)

LEAGUE = "Conquerors of Wraeclast"


# ---------------------------------------------------------------------------
# 1. Waystone Parser Tests (JSON + PoE 2 v1.0 markup + Ctrl+C + Bricks/Traps)
# ---------------------------------------------------------------------------


def test_parse_clipboard_t16_clean_with_traps() -> None:
    clipboard_text = """Item Class: Waystones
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
    ws = parse_waystone_clipboard(clipboard_text)
    assert ws is not None
    assert ws.tier == 16
    assert ws.corrupted is True
    assert ws.revives_zero is True
    assert ws.stats == WaystoneStats(
        item_rarity=72,
        pack_size=38,
        monster_rarity=84,
        monster_effectiveness=54,
        waystone_drop_chance=165,
    )
    assert ws.has_major_brick is False
    assert ws.parsed_mod_values["cooldown_recovery_more"] == -30.0
    assert ws.parsed_mod_values["elemental_ailment_application"] == 45.0


def test_parse_clipboard_all_four_major_bricks_and_threshold() -> None:
    clipboard_text = """Item Class: Waystones
Rarity: Rare
Doomed Vault
Waystone (Tier 15)
--------
Waystone Tier: 15
Revives Available: 0
Item Rarity: +45% (augmented)
--------
Players have 40% less Recovery Rate of Life and Energy Shield
-8% maximum Player Resistances
Monster Damage Penetrates 25% Elemental Resistances
Players are periodically Cursed with Temporal Chains
--------
Corrupted
"""
    ws = parse_waystone_clipboard(clipboard_text)
    assert ws is not None
    assert set(ws.brick_mods) == {"less_recovery", "max_res", "ele_pen", "temp_chains"}

    bricks_minor, _ = detect_mods_and_bricks(["-4% maximum Player Resistances"], max_res_brick_max=-6)
    assert bricks_minor == []
    bricks_major, _ = detect_mods_and_bricks(["-6% maximum Player Resistances"], max_res_brick_max=-6)
    assert bricks_major == ["max_res"]


def test_parse_trade_fetch_poe2_v1_markup_properties_and_dict_mods() -> None:
    entry: dict[str, Any] = {
        "id": "live1",
        "listing": {
            "account": {"name": "ExilePlayer#1234"},
            "stash": {"name": "~price 1 mirror", "x": 0, "y": 4},
            "price": {"type": "~price", "amount": 1, "currency": "mirror"},
        },
        "item": {
            "name": "Bleak Solitude",
            "baseType": "Waystone (Tier 15)",
            "corrupted": True,
            "properties": [
                {"name": "Monster Level", "values": [["79", 0]]},
                {"name": "[LimitedRespawn|Revives Available]", "values": [["0", 1]]},
                {"name": "[ItemRarity|Item Rarity]", "values": [["+21%", 1]]},
                {"name": "[Pack|Pack Size]", "values": [["+24%", 1]]},
                {"name": "[MonsterRarity|Monster Rarity]", "values": [["+18%", 1]]},
                {"name": "[MonsterEffectiveness|Monster Effectiveness]", "values": [["+44%", 1]]},
                {"name": "Waystone Drop Chance", "values": [["+90%", 1]]},
            ],
            "explicitMods": [
                {"description": "-7% maximum Player Resistances", "hash": "stat.explicit.stat_3376488707"},
                {
                    "description": "Monster have 108% increased [ElementalAilments|Elemental] [AilmentApplication|Ailment Application]",
                    "hash": "stat.explicit.stat_3877264671",
                },
            ],
        },
    }
    ws = parse_trade_fetch_entry(entry)
    assert ws is not None
    assert ws.x == 0 and ws.y == 4  # exact stash cell for the overlay
    assert ws.revives == 0
    assert ws.stats == WaystoneStats(
        item_rarity=21,
        pack_size=24,
        monster_rarity=18,
        monster_effectiveness=44,
        waystone_drop_chance=90,
    )
    assert ws.brick_mods == ["max_res"]
    assert ws.parsed_mod_values["elemental_ailment_application"] == 108.0
    # No rarity field in this fixture -> backward-compatible default "rare".
    assert ws.rarity == "rare"


@pytest.mark.parametrize(
    ("label", "expected"),
    [("Rare", "rare"), ("Magic", "magic"), ("Normal", "normal"), ("Unique", "unique")],
)
def test_parse_clipboard_rarity_header(label: str, expected: str) -> None:
    clipboard_text = f"""Item Class: Waystones
Rarity: {label}
Test Waystone
Waystone (Tier 15)
--------
Waystone Tier: 15
Revives Available: 0
Item Rarity: +10% (augmented)
--------
"""
    ws = parse_waystone_clipboard(clipboard_text)
    assert ws is not None
    assert ws.rarity == expected


def test_parse_trade_fetch_rarity_present_and_default() -> None:
    entry: dict[str, Any] = {
        "id": "r1",
        "listing": {"account": {"name": "Seller#1"}, "price": {"amount": 1, "currency": "chaos"}},
        "item": {
            "baseType": "Waystone (Tier 15)",
            "rarity": "Magic",
            "corrupted": False,
            "properties": [],
        },
    }
    parsed = parse_trade_fetch_entry(entry)
    assert parsed is not None
    assert parsed.rarity == "magic"

    entry["item"].pop("rarity")
    defaulted = parse_trade_fetch_entry(entry)
    assert defaulted is not None
    assert defaulted.rarity == "rare"


# ---------------------------------------------------------------------------
# 2. Trade2Client: Dynamic Metadata, collapse=true, Own-Account Exclusion
# ---------------------------------------------------------------------------


def _sample_metadata_payloads() -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    leagues = [
        {"id": LEAGUE},
        {"id": f"HC {LEAGUE}"},
        {"id": "Standard"},
    ]
    filters = [
        {
            "id": "map_filters",
            "title": "Endgame Filters",
            "filters": [
                {"id": "map_tier", "text": "Waystone Tier"},
                {"id": "map_packsize", "text": "Waystone Packsize"},
                {"id": "map_magic_monsters", "text": "Monster Effectiveness"},
                {"id": "map_iir", "text": "Waystone IIR"},
                {"id": "map_rare_monsters", "text": "Monster Rarity"},
                {"id": "map_revives", "text": "Waystone Revives"},
                {"id": "map_bonus", "text": "Waystone Drop Chance"},
            ],
        }
    ]
    stats = [
        {
            "id": "explicit",
            "entries": [
                {"id": "explicit.stat_4181072906", "text": "Players have #% less Recovery Rate of Life and Energy Shield"},
                {"id": "explicit.stat_3376488707", "text": "#% maximum Player Resistances"},
                {"id": "explicit.stat_1898978455", "text": "Monster Damage Penetrates #% Elemental Resistances"},
                {"id": "explicit.stat_1629357380", "text": "Players are periodically Cursed with Temporal Chains"},
            ],
        }
    ]
    return leagues, filters, stats


def test_price_query_uses_collapse_and_excludes_own_listings(tmp_path: Path) -> None:
    leagues, filters, stats = _sample_metadata_payloads()
    seen_payloads: list[dict[str, Any]] = []

    def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None):
        if url.endswith("/data/leagues"):
            return 200, {}, json.dumps({"result": leagues}).encode("utf-8")
        if url.endswith("/data/filters"):
            return 200, {}, json.dumps({"result": filters}).encode("utf-8")
        if url.endswith("/data/stats"):
            return 200, {}, json.dumps({"result": stats}).encode("utf-8")
        if "/search/poe2/" in url:
            seen_payloads.append(json.loads(body.decode("utf-8")))
            return 200, {}, json.dumps({"id": "q1", "total": 420, "result": ["a1", "a2"]}).encode("utf-8")
        if "/fetch/" in url:
            return 200, {}, json.dumps({
                "result": [
                    {
                        "id": "a1",
                        "listing": {"account": {"name": "ExilePlayer#1234"}, "price": {"amount": 5, "currency": "chaos"}},
                        "item": {"baseType": "Waystone (Tier 15)", "corrupted": True, "properties": []},
                    },
                    {
                        "id": "a2",
                        "listing": {"account": {"name": "OtherSeller#1111"}, "price": {"amount": 12, "currency": "chaos"}},
                        "item": {"baseType": "Waystone (Tier 15)", "corrupted": True, "properties": []},
                    },
                ]
            }).encode("utf-8")
        raise AssertionError(url)

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["account_name"] = "ExilePlayer#1234"
    client = Trade2Client(cfg, tmp_path, http_transport=fake_http)

    bucket = BucketKey(
        tier=15, corrupted=True, revives_zero=True,
        top_stats=(("monster_effectiveness", 45),), exclude_bricks=True, currency="chaos", league=LEAGUE,
    )
    comps, _url, total = client.search_price_comparables(bucket)
    assert total == 420
    assert seen_payloads[0]["query"]["filters"]["trade_filters"]["filters"]["collapse"] == {"option": "true"}
    assert seen_payloads[0]["query"]["status"] == {"option": "securable"}
    # Own account listing MUST be excluded
    assert len(comps) == 1
    assert comps[0].account_name == "OtherSeller#1111"


def test_stash_scan_never_uses_collapse_and_has_no_price_filter(tmp_path: Path) -> None:
    leagues, filters, stats = _sample_metadata_payloads()
    seen_payloads: list[dict[str, Any]] = []

    def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None):
        if url.endswith("/data/leagues"):
            return 200, {}, json.dumps({"result": leagues}).encode("utf-8")
        if url.endswith("/data/filters"):
            return 200, {}, json.dumps({"result": filters}).encode("utf-8")
        if url.endswith("/data/stats"):
            return 200, {}, json.dumps({"result": stats}).encode("utf-8")
        if "/search/poe2/" in url:
            seen_payloads.append(json.loads(body.decode("utf-8")))
            return 200, {}, json.dumps({"id": "qs", "total": 3, "result": ["m1", "t16", "other"]}).encode("utf-8")
        if "/fetch/" in url:
            return 200, {}, json.dumps({
                "result": [
                    {
                        "id": "m1",
                        "listing": {
                            "account": {"name": "ExilePlayer#1234"},
                            "stash": {"name": "~price 1 mirror", "x": 0, "y": 4},
                            "price": {"amount": 1, "currency": "mirror"},
                        },
                        "item": {
                            "baseType": "Waystone (Tier 15)",
                            "corrupted": True,
                            "properties": [{"name": "Waystone Drop Chance", "values": [["+90%", 1]]}],
                        },
                    },
                    {
                        # Expensive T16 priced manually inside the same dump tab:
                        # must be included (no server-side tab-price filter).
                        "id": "t16",
                        "listing": {
                            "account": {"name": "ExilePlayer#1234"},
                            "stash": {"name": "~price 1 mirror", "x": 1, "y": 4},
                            "price": {"amount": 7, "currency": "divine"},
                        },
                        "item": {
                            "baseType": "Waystone (Tier 16)",
                            "corrupted": True,
                            "properties": [
                                {"name": "Waystone Drop Chance", "values": [["+145%", 1]]},
                                {"name": "Monster Effectiveness", "values": [["+50%", 1]]},
                            ],
                        },
                    },
                    {
                        # Different tab: post-filter by stash_name must drop it.
                        "id": "other",
                        "listing": {
                            "account": {"name": "ExilePlayer#1234"},
                            "stash": {"name": "Ventes T15", "x": 2, "y": 4},
                            "price": {"amount": 5, "currency": "chaos"},
                        },
                        "item": {"baseType": "Waystone (Tier 15)", "corrupted": True, "properties": []},
                    },
                ]
            }).encode("utf-8")
        raise AssertionError(url)

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    # Even if the legacy config flag is enabled, no server-side price filter
    # may be sent: it would exclude expensive individually priced T16s.
    cfg["stash_price_filter"] = True
    client = Trade2Client(cfg, tmp_path, http_transport=fake_http)
    with pytest.raises(Exception, match="Onglet temp"):
        client.fetch_stash_waystones("ExilePlayer#1234", "")

    matched, tabs = client.fetch_stash_waystones("ExilePlayer#1234", "~price 1 mirror")
    tf = seen_payloads[0]["query"]["filters"]["trade_filters"]["filters"]
    assert "collapse" not in tf
    assert "price" not in tf
    assert "revives" not in tf
    assert tf == {"account": {"input": "ExilePlayer#1234"}}
    # Expensive T16 in the same tab must be included; other tab excluded.
    assert len(matched) == 2
    ids = {ws.item_id for ws in matched}
    assert ids == {"m1", "t16"}
    assert any(ws.tier == 16 for ws in matched)
    assert all((ws.stash_name or "") == "~price 1 mirror" for ws in matched)
    assert all(ws.item_id != "other" for ws in matched)
    assert tabs == ["Ventes T15", "~price 1 mirror"]


# ---------------------------------------------------------------------------
# 3. SQLite MarketStore & Monotonic Bounds [L, U] Tests
# ---------------------------------------------------------------------------


def _mk_comp(
    seller: str,
    price_c: float,
    eff: int = 0,
    iir: int = 0,
    mrar: int = 0,
    pack: int = 0,
    drop: int = 0,
    tier: int = 15,
    has_brick: bool = False,
) -> ComparableListing:
    return ComparableListing(
        listing_id=f"{seller}_{price_c}_{eff}_{iir}_{has_brick}",
        account_name=seller,
        price_amount=price_c,
        price_currency="chaos",
        indexed="2026-12-27T21:00:00Z",
        tier=tier,
        revives=0,
        stats=WaystoneStats(
            monster_effectiveness=eff,
            item_rarity=iir,
            monster_rarity=mrar,
            pack_size=pack,
            waystone_drop_chance=drop,
        ),
        has_major_brick=has_brick,
        price_chaos=price_c,
    )


def test_monotonic_bounds_asymmetry_and_brick_rules(tmp_path: Path) -> None:
    now = [10000.0]
    store = MarketStore(tmp_path / "market.db", clock=lambda: now[0])

    # Floor quote (brick_mode='any'): T15 floor = 3c
    q_floor = BucketKey(tier=15, corrupted=True, revives_zero=True, top_stats=(), exclude_bricks=False, currency="chaos", league=LEAGUE)
    store.upsert_floor_quote(q_floor, 3.0, 3.5, "chaos", 3.0, 3.5, n_sellers=8, total=500, trade_url="u1")

    # Clean quote (brick_mode='clean'): T15 Eff>=30 clean = 12c
    q_clean = BucketKey(
        tier=15, corrupted=True, revives_zero=True,
        top_stats=(("monster_effectiveness", 30),), exclude_bricks=True, currency="chaos", league=LEAGUE,
    )
    store.upsert_floor_quote(q_clean, 12.0, 13.0, "chaos", 12.0, 13.0, n_sellers=7, total=120, trade_url="u2")

    # Dominating clean listings (Eff>=35, IIR>=25) at 14c, 15c, 16c (3 distinct sellers)
    # Plus a cheap bricked listing at 4c (must NOT upper-bound a clean item!)
    store.upsert_listings(
        LEAGUE, True,
        [
            _mk_comp("S1", 14.0, eff=40, iir=30, has_brick=False),
            _mk_comp("S2", 15.0, eff=42, iir=30, has_brick=False),
            _mk_comp("S3", 16.0, eff=45, iir=35, has_brick=False),
            _mk_comp("B1", 4.0, eff=45, iir=35, has_brick=True),
            _mk_comp("B2", 5.0, eff=45, iir=35, has_brick=True),
            _mk_comp("B3", 6.0, eff=45, iir=35, has_brick=True),
        ],
        divine_to_chaos=120.0,
    )

    # Danger mods are NOT bricks (they bundle extra rewards and sell normally):
    # clean and "bricked" items with identical stats get identical neutral bounds.
    # - L uses neutral 'any' quotes only: 3c (old 'clean'-mode quote ignored)
    # - U = 3rd cheapest dominating seller across ALL listings: B1=4, B2=5, B3=6 -> 6c
    clean_ws = WaystoneItem(
        name="Clean", base_type="Waystone (Tier 15)", tier=15, corrupted=True, revives=0,
        stats=WaystoneStats(monster_effectiveness=35, item_rarity=25),
    )
    b_clean = store.compute_bounds(clean_ws, LEAGUE)
    assert b_clean.lower_c == 3.0
    assert b_clean.upper_c == 6.0
    assert b_clean.inconsistent is False

    bricked_ws = WaystoneItem(
        name="DangerMods", base_type="Waystone (Tier 15)", tier=15, corrupted=True, revives=0,
        stats=WaystoneStats(monster_effectiveness=35, item_rarity=25),
        brick_mods=["max_res"],
    )
    b_brick = store.compute_bounds(bricked_ws, LEAGUE)
    assert b_brick.lower_c == 3.0
    assert b_brick.upper_c == 6.0

    # Verify age widening grows from 5% (fresh) to 20% (at 60 min)
    assert pytest.approx(age_margin(0.0, 3600.0)) == 0.05
    assert pytest.approx(age_margin(3600.0, 3600.0)) == 0.20

    # Re-open SQLite from disk to verify persistence
    store.close()
    store2 = MarketStore(tmp_path / "market.db", clock=lambda: now[0])
    b_reloaded = store2.compute_bounds(clean_ws, LEAGUE)
    assert b_reloaded.lower_c == 3.0 and b_reloaded.upper_c == 6.0
    store2.close()


# ---------------------------------------------------------------------------
# 4. V2 Pricing Engine: Gapless Tiers, Cascade Recalc, 6-Search Cap, Idle Warmer
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("price_c", "expected"),
    [
        (0.5, PriceTier.GRAY),
        (0.99, PriceTier.GRAY),
        (1.0, PriceTier.BLUE),
        (8.0, PriceTier.BLUE),
        (10.0, PriceTier.BLUE),
        (10.01, PriceTier.GREEN),
        (15.0, PriceTier.GREEN),
        (19.99, PriceTier.GREEN),
        (20.0, PriceTier.GOLD),
        (25.0, PriceTier.GOLD),
    ],
)
def test_gapless_four_tier_thresholds(price_c: float, expected: PriceTier) -> None:
    assert tier_for_price_chaos(price_c, DEFAULT_CONFIG["thresholds"]) == expected


def test_local_bounds_zero_api_for_certain_tiers_and_gold_lower_bound(tmp_path: Path) -> None:
    now = [1000.0]
    store = MarketStore(tmp_path / "market.db", clock=lambda: now[0])
    calls: list[BucketKey] = []

    class FakeClient:
        metadata = None

        def search_price_comparables(self, bucket: BucketKey):
            calls.append(bucket)
            return [], "https://example.com", 0

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["league"] = LEAGUE
    pricer = WaystonePricer(cfg, FakeClient(), store, clock=lambda: now[0])

    # Seed T15 floor=3c and dominating listings at 5c, 5.5c, 6c (all BLUE even after +/-5% widening!)
    q_floor = BucketKey(tier=15, corrupted=True, revives_zero=True, top_stats=(), exclude_bricks=False, currency="chaos", league=LEAGUE)
    store.upsert_floor_quote(q_floor, 3.0, 3.0, "chaos", 3.0, 3.0, n_sellers=10, total=1000, trade_url="u")
    store.upsert_listings(
        LEAGUE, True,
        [
            _mk_comp("S1", 5.0, eff=20, iir=20, mrar=20, pack=15, drop=60),
            _mk_comp("S2", 5.5, eff=20, iir=20, mrar=20, pack=15, drop=60),
            _mk_comp("S3", 6.0, eff=20, iir=20, mrar=20, pack=15, drop=60),
        ],
        divine_to_chaos=120.0,
    )

    # Seed T15 Eff>=45 clean floor = 22c (L' = 22 * 0.95 = 20.9c >= 18c -> GOLD certain with U=None!)
    q_gold = BucketKey(
        tier=15, corrupted=True, revives_zero=True,
        top_stats=(("monster_effectiveness", 45),), exclude_bricks=False, currency="chaos", league=LEAGUE,
    )
    store.upsert_floor_quote(q_gold, 22.0, 25.0, "chaos", 22.0, 25.0, n_sellers=8, total=60, trade_url="ug")

    ws_blue = WaystoneItem(
        name="Plain", base_type="Waystone (Tier 15)", tier=15, corrupted=True, revives=0,
        stats=WaystoneStats(monster_effectiveness=10, item_rarity=10),
    )
    est_blue, needs_blue = pricer.evaluate_local(ws_blue, LEAGUE)
    assert est_blue.price_tier == PriceTier.BLUE
    # Widened bracket [L'=2.85, U'=6.3] has ratio ~2.21 > 1.5 => "À confirmer".
    assert est_blue.confidence_level == "À confirmer"
    assert est_blue.unverified is True
    assert needs_blue is True
    assert est_blue.market_price == pytest.approx((2.85 + 6.3) / 2.0)
    assert est_blue.price_range_low_c == pytest.approx(2.85)
    assert est_blue.price_range_high_c == pytest.approx(6.3)
    assert len(calls) == 0

    ws_gold = WaystoneItem(
        name="Hot Eff", base_type="Waystone (Tier 15)", tier=15, corrupted=True, revives=0,
        stats=WaystoneStats(monster_effectiveness=48, item_rarity=10),
    )
    est_gold, needs_gold = pricer.evaluate_local(ws_gold, LEAGUE)
    assert est_gold.price_tier == PriceTier.GOLD
    assert est_gold.confidence_level == "Fiable"
    assert est_gold.unverified is False
    assert needs_gold is False
    # Widened GOLD floor L' = 22 * 0.95 = 20.9c (not raw L=22c).
    assert est_gold.market_price == pytest.approx(20.9)
    assert est_gold.price_range_low_c == pytest.approx(20.9)
    assert est_gold.price_range_high_c == pytest.approx(20.9 * 1.15)
    assert len(calls) == 0
    store.close()


def test_cascade_recalc_site_queries_capture_and_respects_budget_cap(tmp_path: Path) -> None:
    now = [5000.0]
    store = MarketStore(tmp_path / "market.db", clock=lambda: now[0])
    calls: list[BucketKey] = []

    class FakeClient:
        metadata = None

        def search_price_comparables(self, bucket: BucketKey):
            calls.append(bucket)
            thresholds = dict(bucket.top_stats)
            eff = int(thresholds.get("monster_effectiveness", 0))
            iir = int(thresholds.get("item_rarity", 0))
            return [
                _mk_comp(f"S{eff}_{iir}_{i}", 4.5 + i * 0.5, eff=eff, iir=iir)
                for i in range(5)
            ], "https://example.com/site", 50

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["league"] = LEAGUE
    cfg["max_auto_searches_per_scan"] = 2
    cfg["max_auto_live_per_scan"] = 1
    pricer = WaystonePricer(cfg, FakeClient(), store, clock=lambda: now[0])

    # Two distant stat clusters of T15 items (highest-score item in each is
    # queried, its fresh listings cascade to the cluster) + 1 T14 (0 calls).
    specs = [
        ("HighA", WaystoneStats(monster_effectiveness=50, item_rarity=40)),
        ("HighB", WaystoneStats(monster_effectiveness=51, item_rarity=41)),
        ("LowA", WaystoneStats(monster_effectiveness=10, item_rarity=10)),
        ("LowB", WaystoneStats(monster_effectiveness=11, item_rarity=11)),
        ("LowC", WaystoneStats(monster_effectiveness=12, item_rarity=12)),
    ]
    items = [
        WaystoneItem(
            name=name, base_type="Waystone (Tier 15)", tier=15, corrupted=True, revives=0,
            stats=stats, x=i, y=0,
        )
        for i, (name, stats) in enumerate(specs)
    ] + [
        WaystoneItem(
            name="TrashT14", base_type="Waystone (Tier 14)", tier=14, corrupted=True, revives=0,
            stats=WaystoneStats(monster_effectiveness=60), x=5, y=0,
        )
    ]

    ests = pricer.price_batch(items)
    # Site-only scan: 2 queries max; each bucket resolves its close neighbours.
    assert len(calls) == 2
    assert all(b.status == "site" and b.currency == "any" for b in calls)
    assert all(b.max_stats == () for b in calls)
    assert all(e.unverified is False for e in ests)
    assert sum(1 for e in ests if e.price_tier == PriceTier.BLUE) == 5
    assert sum(1 for e in ests if e.price_tier == PriceTier.GRAY) == 1
    store.close()


def test_idle_anchor_warmer_refreshes_one_per_tick_and_stops_when_fresh(tmp_path: Path) -> None:
    now = [8000.0]
    store = MarketStore(tmp_path / "market.db", clock=lambda: now[0])
    calls: list[BucketKey] = []

    class FakeClient:
        metadata = None
        rate_limiter = TradeRateLimiter(clock=lambda: now[0], sleeper=lambda _s: None)

        def search_price_comparables(self, bucket: BucketKey):
            calls.append(bucket)
            return [_mk_comp(f"W{i}", 10.0 + i, eff=50, iir=60) for i in range(5)], "https://example.com", 50

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["league"] = LEAGUE
    pricer = WaystonePricer(cfg, FakeClient(), store, clock=lambda: now[0])

    expected_count = len(base_anchor_keys(LEAGUE, cfg["thresholds"]))
    assert expected_count == 7

    for idx in range(expected_count):
        did, _msg = pricer.warm_one_stale_anchor()
        assert did is True
        assert len(calls) == idx + 1

    # Once all 7 anchors are fresh (< 60 min), warmer MUST do 0 calls!
    did_again, _msg = pricer.warm_one_stale_anchor()
    assert did_again is False
    assert len(calls) == expected_count
    store.close()


# ---------------------------------------------------------------------------
# 5. Rate Limiter Persistence + Startup Command Helper
# ---------------------------------------------------------------------------


def test_rate_limiter_persists_429_and_enforces_smart_window_caps(tmp_path: Path) -> None:
    fake_now = [1000.0]
    sleeps: list[float] = []

    def fake_sleep(dt: float) -> None:
        sleeps.append(dt)
        fake_now[0] += dt

    state_file = tmp_path / "rate_limit_state.json"
    limiter = TradeRateLimiter(
        safety_margin=2,
        budget_share=0.75,
        clock=lambda: fake_now[0],
        sleeper=fake_sleep,
        state_path=state_file,
    )

    # 6-hour window at 500/1000 MUST NOT block! (95% cap = 950)
    limiter.acquire("fetch")
    limiter.update_from_response(
        "fetch", 200,
        {
            "X-Rate-Limit-Rules": "Ip",
            "X-Rate-Limit-Ip": "12:4:10,16:12:300,50:300:300,1000:21600:1800",
            "X-Rate-Limit-Ip-State": "4:4:0,4:12:0,8:300:0,500:21600:0",
        },
    )
    assert limiter.compute_wait_seconds("fetch") <= 0.6

    # Short burst window 5:10:60 at 3/5 (cap=3) MUST wait for 10s + 2.0s buffer
    limiter.acquire("search")
    limiter.update_from_response(
        "search", 200,
        {
            "X-Rate-Limit-Rules": "Ip",
            "X-Rate-Limit-Ip": "5:10:60,15:60:300,600:21600:3600",
            "X-Rate-Limit-Ip-State": "3:10:0,3:60:0,310:21600:0",
        },
    )
    waited = limiter.acquire("search")
    assert waited >= 12.0

    retry_delay = limiter.update_from_response("search", 429, {"Retry-After": "12"})
    assert retry_delay >= 14.0

    reloaded = TradeRateLimiter(
        safety_margin=2, budget_share=0.75, clock=lambda: fake_now[0], sleeper=fake_sleep, state_path=state_file
    )
    assert reloaded.get_blocked_remaining("search") >= 13.5
    with pytest.raises(TimeoutError):
        reloaded.acquire("search", max_wait_seconds=5.0)


def test_multi_ip_pool_has_independent_budgets_per_route(tmp_path: Path) -> None:
    fake_now = [1000.0]
    sleeps: list[float] = []

    def fake_sleep(dt: float) -> None:
        sleeps.append(dt)
        fake_now[0] += dt

    routes = parse_egress_routes({
        "multi_ip_enabled": True,
        "egress_routes": [
            {"id": "direct", "proxy": ""},
            {"id": "proxy-1", "proxy": "127.0.0.1:8080"},
            "http://user:pass@proxy2:3128",
        ],
    })
    assert [(r.route_id, r.proxy) for r in routes] == [
        ("direct", None),
        ("proxy-1", "http://127.0.0.1:8080"),
        ("route-3", "http://user:pass@proxy2:3128"),
    ]

    pool = EgressPool(routes, tmp_path, clock=lambda: fake_now[0], sleeper=fake_sleep)
    assert pool.route_ids() == ["direct", "proxy-1", "route-3"]
    assert pool.proxy_for("direct") is None
    assert pool.proxy_for("proxy-1") == "http://127.0.0.1:8080"

    # A 429 on one route blocks only that route; other IPs stay immediately usable.
    pool.update_route_response("direct", "search", 429, {"Retry-After": "60"})
    assert pool.limiter_for("direct").get_blocked_remaining("search") >= 59.0
    assert pool.get_blocked_remaining("search") == 0.0
    route, waited = pool.acquire("search", max_wait_seconds=1.0)
    assert route == "proxy-1" and waited == 0.0
    assert (tmp_path / "rate_limit_state.json").exists()
    assert (tmp_path / "rate_limit_state_proxy-1.json").exists()

    # Saturating one route's short window spills over to another route.
    fake_now[0] += 5.0
    for _ in range(3):
        pool.acquire_route("route-3", "search")
    with pytest.raises(TimeoutError):
        pool.acquire_route("route-3", "search", max_wait_seconds=0.1)
    assert pool.pick_route("search") == "proxy-1"
    route2, waited2 = pool.acquire("search", max_wait_seconds=1.0)
    assert route2 == "proxy-1" and waited2 == 0.0


def test_build_egress_pool_respects_multi_ip_flag(tmp_path: Path) -> None:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    assert isinstance(build_egress_pool(cfg, tmp_path), TradeRateLimiter)

    cfg["multi_ip_enabled"] = True
    cfg["egress_routes"] = [
        {"id": "direct", "proxy": ""},
        {"id": "proxy-1", "proxy": "http://127.0.0.1:8080"},
    ]
    pool = build_egress_pool(cfg, tmp_path)
    assert isinstance(pool, EgressPool)
    assert pool.route_ids() == ["direct", "proxy-1"]


def test_trade_client_multi_ip_fails_over_on_429_and_pins_search_fetch(tmp_path: Path) -> None:
    leagues, filters, stats = _sample_metadata_payloads()
    route_trace: list[tuple[str, str | None]] = []
    client_ref: list[Trade2Client] = []

    def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None):
        if url.endswith("/data/leagues"):
            return 200, {}, json.dumps({"result": leagues}).encode("utf-8")
        if url.endswith("/data/filters"):
            return 200, {}, json.dumps({"result": filters}).encode("utf-8")
        if url.endswith("/data/stats"):
            return 200, {}, json.dumps({"result": stats}).encode("utf-8")
        route = client_ref[0].last_route_id
        if "/search/poe2/" in url:
            route_trace.append(("search", route))
            if route == "direct":
                return 429, {"Retry-After": "60"}, b"{}"
            return 200, {}, json.dumps({"id": "q2", "total": 10, "result": ["a1"]}).encode("utf-8")
        if "/fetch/" in url:
            route_trace.append(("fetch", route))
            return 200, {}, json.dumps({"result": []}).encode("utf-8")
        raise AssertionError(url)

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["multi_ip_enabled"] = True
    cfg["egress_routes"] = [
        {"id": "direct", "proxy": ""},
        {"id": "proxy-1", "proxy": "http://127.0.0.1:9"},
    ]
    pool = build_egress_pool(cfg, tmp_path)
    assert isinstance(pool, EgressPool)
    client = Trade2Client(cfg, tmp_path, rate_limiter=pool, http_transport=fake_http)
    client_ref.append(client)

    bucket = BucketKey(
        tier=15, corrupted=True, revives_zero=True,
        top_stats=(("monster_effectiveness", 45),), exclude_bricks=True, currency="chaos", league=LEAGUE,
    )
    _comps, _url, total = client.search_price_comparables(bucket)
    assert total == 10
    assert route_trace == [
        ("search", "direct"),
        ("search", "proxy-1"),
        ("fetch", "proxy-1"),
    ]
    assert client._op_route.get() is None
    assert pool.limiter_for("direct").get_blocked_remaining("search") > 0


def test_route_rotation_swaps_session_token_and_preserves_rate_limit_block(tmp_path: Path) -> None:
    routes = parse_egress_routes({
        "multi_ip_enabled": True,
        "egress_routes": [
            {
                "id": "rot",
                "proxy": "http://u-session-{session}:p@gw:8080",
                "rotate_on_429": True,
            },
            {"id": "static", "proxy": "http://u:p@gw2:8080"},
        ],
    })
    assert routes[0].rotate_on_429 is True
    assert routes[1].rotate_on_429 is False

    pool = EgressPool(routes, tmp_path)
    first_proxy = pool.proxy_for("rot")
    assert first_proxy is not None
    assert "{session}" not in first_proxy
    assert pool.can_rotate("rot") is True
    assert pool.can_rotate("static") is False

    pool.acquire_route("rot", "search")
    pool.update_route_response("rot", "search", 429, {"Retry-After": "60"})
    blocked_before = pool.limiter_for("rot").get_blocked_remaining("search")
    assert blocked_before > 0

    assert pool.rotate_route("rot", "429") is True
    second_proxy = pool.proxy_for("rot")
    assert second_proxy is not None and second_proxy != first_proxy
    assert "{session}" not in second_proxy
    # The new session token does NOT bypass the active Retry-After block:
    # the route's limiter state is intentionally preserved (~62s remaining:
    # Retry-After 60 + 2s window-rolloff buffer).
    blocked_after = pool.limiter_for("rot").get_blocked_remaining("search")
    assert blocked_after > 0
    assert 55.0 <= blocked_after <= 65.0
    assert blocked_after <= blocked_before
    assert pool.limiter_for("rot").compute_wait_seconds("search") > 0
    assert pool.rotate_route("static") is False


def test_attempt_order_skips_slow_pinned_route_for_free_ip(tmp_path: Path) -> None:
    fake_now = [1000.0]
    routes = parse_egress_routes({
        "multi_ip_enabled": True,
        "egress_routes": [
            {"id": "direct", "proxy": ""},
            {"id": "proxy-1", "proxy": "http://127.0.0.1:9"},
        ],
    })
    pool = EgressPool(
        routes, tmp_path, clock=lambda: fake_now[0], sleeper=lambda dt: None, sticky=True
    )
    pool.update_route_response("direct", "search", 429, {"Retry-After": "60"})
    # Pinned "direct" is blocked ~62s while proxy-1 is free: proxy-1 must come first.
    assert pool.attempt_order("search", "direct")[0] == "proxy-1"
    # A tiny wait (e.g. 0.5s fetch spacing) on the pinned route keeps stickiness.
    pool2 = EgressPool(routes, tmp_path / "b", clock=lambda: fake_now[0], sleeper=lambda dt: None)
    pool2.acquire_route("direct", "fetch")
    order = pool2.attempt_order("fetch", "direct")
    assert order[0] == "direct"


def test_trade_client_rotating_route_on_429_rotates_and_fails_over_without_retry(
    tmp_path: Path,
) -> None:
    leagues, filters, stats = _sample_metadata_payloads()
    search_calls: list[str] = []
    search_routes: list[str | None] = []
    client_ref: list[Trade2Client] = []

    def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None):
        if url.endswith("/data/leagues"):
            return 200, {}, json.dumps({"result": leagues}).encode("utf-8")
        if url.endswith("/data/filters"):
            return 200, {}, json.dumps({"result": filters}).encode("utf-8")
        if url.endswith("/data/stats"):
            return 200, {}, json.dumps({"result": stats}).encode("utf-8")
        if "/search/poe2/" in url:
            search_calls.append(url)
            client = client_ref[0]
            search_routes.append(client.last_route_id)
            if client.last_route_id == "rot":
                # Blocked route answers 429 with Retry-After ~60s.
                return 429, {"Retry-After": "60"}, b"{}"
            return 200, {}, json.dumps({"id": "q1", "total": 3, "result": []}).encode("utf-8")
        raise AssertionError(url)

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["multi_ip_enabled"] = True
    cfg["egress_routes"] = [
        {
            "id": "rot",
            "proxy": "http://u-session-{session}:p@127.0.0.1:9",
            "rotate_on_429": True,
        },
        {
            "id": "backup",
            "proxy": "http://u:p@127.0.0.1:10",
        },
    ]
    pool = build_egress_pool(cfg, tmp_path)
    assert isinstance(pool, EgressPool)
    initial_rot_proxy = pool.proxy_for("rot")
    client = Trade2Client(cfg, tmp_path, rate_limiter=pool, http_transport=fake_http)
    client_ref.append(client)

    bucket = BucketKey(
        tier=15, corrupted=True, revives_zero=True,
        top_stats=(("monster_effectiveness", 45),), exclude_bricks=True, currency="chaos", league=LEAGUE,
    )
    _comps, _url, total = client.search_price_comparables(bucket, pinned_route="rot")
    assert total == 3
    # 429 on "rot" rotates its sticky session but is NEVER retried in place:
    # the client fails over to the healthy "backup" route (2 requests total).
    assert len(search_calls) == 2
    assert search_routes == ["rot", "backup"]
    rotated_proxy = pool.proxy_for("rot")
    assert rotated_proxy is not None and rotated_proxy != initial_rot_proxy
    assert "{session}" not in rotated_proxy
    assert pool.limiter_for("rot").get_blocked_remaining("search") > 0
    assert pool.limiter_for("backup").get_blocked_remaining("search") == 0.0


def test_stash_fetch_batches_run_in_parallel_across_routes(tmp_path: Path) -> None:
    leagues, filters, stats = _sample_metadata_payloads()
    fetch_routes: list[str | None] = []
    barrier = threading.Barrier(2)
    client_ref: list[Trade2Client] = []

    def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None):
        if url.endswith("/data/leagues"):
            return 200, {}, json.dumps({"result": leagues}).encode("utf-8")
        if url.endswith("/data/filters"):
            return 200, {}, json.dumps({"result": filters}).encode("utf-8")
        if url.endswith("/data/stats"):
            return 200, {}, json.dumps({"result": stats}).encode("utf-8")
        if "/search/poe2/" in url:
            ids = [f"m{i}" for i in range(20)]
            return 200, {}, json.dumps({"id": "qmulti", "result": ids}).encode("utf-8")
        if "/fetch/" in url:
            fetch_routes.append(client_ref[0].last_route_id)
            barrier.wait(timeout=3.0)
            return 200, {}, json.dumps({"result": []}).encode("utf-8")
        raise AssertionError(url)

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["multi_ip_enabled"] = True
    cfg["egress_routes"] = [
        {"id": "direct", "proxy": ""},
        {"id": "proxy-1", "proxy": "http://127.0.0.1:9"},
    ]
    pool = build_egress_pool(cfg, tmp_path)
    assert isinstance(pool, EgressPool)
    client = Trade2Client(cfg, tmp_path, rate_limiter=pool, http_transport=fake_http)
    client_ref.append(client)

    matched, tabs = client.fetch_stash_waystones(
        "ExilePlayer#1234", "~price 1 mirror", max_items=20
    )
    assert matched == [] and tabs == []
    assert len(fetch_routes) == 2
    assert set(fetch_routes) == {"direct", "proxy-1"}


def test_specific_wave_queries_run_in_parallel_across_routes(tmp_path: Path) -> None:
    store = MarketStore(tmp_path / "market.db", clock=lambda: 1000.0)
    pool = EgressPool(
        [("direct", None), ("proxy-1", "http://127.0.0.1:9")],
        tmp_path,
    )
    seen: list[tuple[str, str | None]] = []
    barrier = threading.Barrier(2)

    class FakeClient:
        metadata = None
        _egress_pool = pool
        rate_limiter = pool

        def search_price_comparables(self, bucket: BucketKey, pinned_route: str | None = None):
            seen.append((bucket.to_str(), pinned_route))
            barrier.wait(timeout=3.0)
            return [], "https://example.com", 0

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["league"] = LEAGUE
    pricer = WaystonePricer(cfg, FakeClient(), store, clock=lambda: 1000.0)
    b1 = BucketKey(
        tier=15, corrupted=True, revives_zero=True,
        top_stats=(("monster_effectiveness", 45),), exclude_bricks=True, currency="chaos", league=LEAGUE,
    )
    b2 = BucketKey(
        tier=15, corrupted=True, revives_zero=True,
        top_stats=(("pack_size", 35),), exclude_bricks=True, currency="chaos", league=LEAGUE,
    )
    consumed, err = pricer._run_query_wave([b1, b2], [False, False], ["direct", "proxy-1"])
    assert err is None
    assert consumed == 2
    assert {route for _, route in seen} == {"direct", "proxy-1"}
    store.close()


def test_warm_stale_anchors_uses_all_routes(tmp_path: Path) -> None:
    store = MarketStore(tmp_path / "market.db", clock=lambda: 1000.0)
    pool = EgressPool(
        [("direct", None), ("proxy-1", "http://127.0.0.1:9")],
        tmp_path,
    )
    seen_routes: set[str | None] = set()

    class FakeClient:
        metadata = None
        _egress_pool = pool

        def search_price_comparables(self, bucket: BucketKey, pinned_route: str | None = None):
            seen_routes.add(pinned_route)
            return [
                _mk_comp(f"W{i}", 10.0 + i, eff=50, iir=60) for i in range(5)
            ], "https://example.com", 50

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["league"] = LEAGUE
    pricer = WaystonePricer(cfg, FakeClient(), store, clock=lambda: 1000.0)
    count, _msg = pricer.warm_stale_anchors()
    assert count == 7
    # Background warming must never use the non-proxy direct route.
    assert seen_routes == {"proxy-1"}
    count_again, _msg = pricer.warm_stale_anchors()
    assert count_again == 0
    store.close()


def test_pool_prefers_priority_tier_and_falls_back_when_blocked(tmp_path: Path) -> None:
    routes = parse_egress_routes({
        "multi_ip_enabled": True,
        "egress_routes": [
            {"id": "isp-1", "proxy": "http://127.0.0.1:1", "priority": 1, "dedicated": True},
            {"id": "isp-2", "proxy": "http://127.0.0.1:2", "priority": 1, "dedicated": True},
            {"id": "direct", "proxy": "", "priority": 10},
        ],
    })
    assert routes[0].priority == 1 and routes[0].dedicated is True
    assert routes[2].priority == 10 and routes[2].dedicated is False

    pool = EgressPool(routes, tmp_path)
    # Paid IPs are preferred; direct is only the fallback tier.
    assert pool.preferred_routes("search") == ["isp-1", "isp-2"]
    assert pool.pick_route("search") in ("isp-1", "isp-2")
    assert pool.attempt_order("search", None)[-1] == "direct"

    # When all paid IPs are blocked beyond the fallback threshold, direct kicks in.
    pool.update_route_response("isp-1", "search", 429, {"Retry-After": "60"})
    pool.update_route_response("isp-2", "search", 429, {"Retry-After": "60"})
    assert pool.preferred_routes("search") == ["direct"]
    assert pool.pick_route("search") == "direct"


def test_dedicated_route_uses_faster_dedicated_profile(tmp_path: Path) -> None:
    fake_now = [1000.0]

    def fake_sleep(dt: float) -> None:
        fake_now[0] += dt

    routes = parse_egress_routes({
        "multi_ip_enabled": True,
        "egress_routes": [
            {"id": "isp-1", "proxy": "http://127.0.0.1:1", "dedicated": True},
            {"id": "direct", "proxy": ""},
        ],
    })
    pool = EgressPool(routes, tmp_path, clock=lambda: fake_now[0], sleeper=fake_sleep)

    # Dedicated route: 4 searches accepted in the fast window (cap 4/12s, spacing 1.2s).
    for _ in range(4):
        pool.acquire_route("isp-1", "search")
    with pytest.raises(TimeoutError):
        pool.acquire_route("isp-1", "search", max_wait_seconds=0.1)

    # Shared/direct route: conservative profile still caps at 3 searches/12s.
    for _ in range(3):
        pool.acquire_route("direct", "search")
    with pytest.raises(TimeoutError):
        pool.acquire_route("direct", "search", max_wait_seconds=0.1)


def test_trade_client_uses_paid_route_before_direct(tmp_path: Path) -> None:
    leagues, filters, stats = _sample_metadata_payloads()
    route_trace: list[tuple[str, str | None]] = []
    client_ref: list[Trade2Client] = []

    def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None):
        if url.endswith("/data/leagues"):
            return 200, {}, json.dumps({"result": leagues}).encode("utf-8")
        if url.endswith("/data/filters"):
            return 200, {}, json.dumps({"result": filters}).encode("utf-8")
        if url.endswith("/data/stats"):
            return 200, {}, json.dumps({"result": stats}).encode("utf-8")
        route = client_ref[0].last_route_id
        if "/search/poe2/" in url:
            route_trace.append(("search", route))
            return 200, {}, json.dumps({"id": "qp", "total": 5, "result": ["a1"]}).encode("utf-8")
        if "/fetch/" in url:
            route_trace.append(("fetch", route))
            return 200, {}, json.dumps({"result": []}).encode("utf-8")
        raise AssertionError(url)

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["multi_ip_enabled"] = True
    cfg["egress_routes"] = [
        {"id": "isp-1", "proxy": "http://127.0.0.1:1", "priority": 1, "dedicated": True},
        {"id": "isp-2", "proxy": "http://127.0.0.1:2", "priority": 1, "dedicated": True},
        {"id": "direct", "proxy": "", "priority": 10},
    ]
    pool = build_egress_pool(cfg, tmp_path)
    assert isinstance(pool, EgressPool)
    client = Trade2Client(cfg, tmp_path, rate_limiter=pool, http_transport=fake_http)
    client_ref.append(client)

    bucket = BucketKey(
        tier=15, corrupted=True, revives_zero=True,
        top_stats=(("monster_effectiveness", 45),), exclude_bricks=True, currency="chaos", league=LEAGUE,
    )
    _comps, _url, total = client.search_price_comparables(bucket)
    assert total == 5
    assert route_trace == [("search", "isp-1"), ("fetch", "isp-1")]


def test_exchange_rates_auto_fetch_median_and_disk_cache(tmp_path: Path) -> None:
    fake_now = [1000.0]
    sleeps: list[float] = []

    def fake_sleep(dt: float) -> None:
        sleeps.append(dt)
        fake_now[0] += dt

    exchange_calls: list[tuple[str, str]] = []

    def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None):
        if "/exchange/poe2/" in url:
            payload = json.loads((body or b"{}").decode("utf-8"))
            have = payload["query"]["have"][0]
            want = payload["query"]["want"][0]
            exchange_calls.append((have, want))
            if want == "divine":
                offers = [
                    {"item": {"currency": "divine", "amount": 1, "stock": 102}, "exchange": {"currency": "chaos", "amount": 24}},
                    {"item": {"currency": "divine", "amount": 1, "stock": 52}, "exchange": {"currency": "chaos", "amount": 30}},
                    {"item": {"currency": "divine", "amount": 1, "stock": 85}, "exchange": {"currency": "chaos", "amount": 40}},
                ]
            elif have == "divine" and want == "chaos":
                offers = [
                    {"item": {"currency": "chaos", "amount": 206, "stock": 247}, "exchange": {"currency": "divine", "amount": 10}},
                    {"item": {"currency": "chaos", "amount": 41, "stock": 397}, "exchange": {"currency": "divine", "amount": 2}},
                    {"item": {"currency": "chaos", "amount": 20, "stock": 246}, "exchange": {"currency": "divine", "amount": 1}},
                ]
            elif want == "chaos" and have == "exalted":
                # Sellers give Chaos and ask Exalted: 1 chaos = 17 exalted (retail liquid best).
                offers = [
                    {"item": {"currency": "chaos", "amount": 1, "stock": 3}, "exchange": {"currency": "exalted", "amount": 1}},
                    {"item": {"currency": "chaos", "amount": 1, "stock": 200}, "exchange": {"currency": "exalted", "amount": 17}},
                    {"item": {"currency": "chaos", "amount": 1, "stock": 205}, "exchange": {"currency": "exalted", "amount": 24}},
                    {"item": {"currency": "chaos", "amount": 1, "stock": 2069}, "exchange": {"currency": "exalted", "amount": 19}},
                ]
            else:
                offers = []
            result = {
                f"k{i}": {"listing": {"offers": [offer]}} for i, offer in enumerate(offers)
            }
            return 200, {}, json.dumps({"result": result}).encode("utf-8")
        raise AssertionError(url)

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["auto_currency_rates"] = True
    limiter = TradeRateLimiter(clock=lambda: fake_now[0], sleeper=fake_sleep)
    client = Trade2Client(cfg, tmp_path, rate_limiter=limiter, http_transport=fake_http)
    rates = client.get_currency_rates(LEAGUE)
    assert rates.source == "auto"
    assert rates.divine_to_chaos == pytest.approx(22.3)
    assert rates.exalted_to_chaos == pytest.approx(1.0 / 17.0)
    assert exchange_calls == [("chaos", "divine"), ("divine", "chaos"), ("exalted", "chaos")]
    assert (tmp_path / "currency_rates.json").exists()

    # Fresh call must not hit the network again (TTL + memory cache).
    again = client.get_currency_rates(LEAGUE)
    assert again.divine_to_chaos == pytest.approx(22.3)
    assert len(exchange_calls) == 3

    # New client process: disk cache is reused without any HTTP call.
    def no_http(*_args, **_kwargs):
        raise AssertionError("should use disk cache")

    client2 = Trade2Client(cfg, tmp_path, rate_limiter=TradeRateLimiter(), http_transport=no_http)
    cached = client2.get_currency_rates(LEAGUE)
    assert cached.source == "cache"
    assert cached.divine_to_chaos == pytest.approx(22.3)
    assert cached.exalted_to_chaos == pytest.approx(1.0 / 17.0)


def test_display_price_in_chaos_divine_and_exalted() -> None:
    item = WaystoneItem(
        name="Test", base_type="Waystone (Tier 15)", tier=15, corrupted=True, revives=0,
        stats=WaystoneStats(monster_effectiveness=45, item_rarity=10),
    )

    def mk(price: float | None, currency: str, tier: PriceTier, **kw) -> PriceEstimate:
        return PriceEstimate(
            item=item, price_tier=tier, currency=currency,
            quick_sell=price, market_price=price, distinct_sellers=5, reason="", **kw,
        )

    div_est = mk(1.0, "divine", PriceTier.GOLD)
    assert div_est.display_price() == "1d"
    assert div_est.display_price("chaos", 30.0, 0.5) == "30c"
    assert div_est.display_price("divine", 30.0, 0.5) == "1d"
    assert div_est.display_price("exalted", 30.0, 0.5) == "60ex"

    chaos_est = mk(15.0, "chaos", PriceTier.GREEN)
    assert chaos_est.display_price("auto", 30.0, 0.5) == "15c"
    assert chaos_est.display_price("divine", 30.0, 0.5) == "0.5d"
    assert chaos_est.display_price("exalted", 30.0, 0.5) == "30ex"

    unv = mk(1.0, "divine", PriceTier.GOLD, unverified=True)
    assert unv.display_price("chaos", 30.0, 0.5) == "30c?"

    lower_bound = mk(1.0, "chaos", PriceTier.BLUE, unverified=True, price_bound="lower")
    assert lower_bound.display_price("auto", 30.0, 0.5) == "≥1c?"
    upper_bound = mk(5.0, "chaos", PriceTier.BLUE, unverified=True, price_bound="upper")
    assert upper_bound.display_price("auto", 30.0, 0.5) == "≤5c?"
    approx_bound = mk(16.5, "chaos", PriceTier.GREEN, unverified=True, price_bound="approx")
    assert approx_bound.display_price("auto", 30.0, 0.5) == "≈16.5c?"
    approx_unverified_div = mk(0.5, "divine", PriceTier.GREEN, unverified=True, price_bound="approx")
    assert approx_unverified_div.display_price("auto", 30.0, 0.5) == "≈0.5d?"
    assert approx_unverified_div.display_price("chaos", 30.0, 0.5) == "≈15c?"

    lower_only = mk(None, "chaos", PriceTier.GOLD, lower_bound_c=27.0)
    assert lower_only.display_price("auto", 30.0, 0.5) == "≥27c"
    assert lower_only.display_price("divine", 30.0, 0.5) == "≥0.9d"

    gold_no_price = mk(None, "chaos", PriceTier.GOLD, unverified=True)
    assert gold_no_price.display_price("auto", 30.0, 0.5) == "20c+?"
    gold_no_price_verified = mk(None, "chaos", PriceTier.GOLD)
    assert gold_no_price_verified.display_price("auto", 30.0, 0.5) == "20c+"

    gray = mk(None, "chaos", PriceTier.GRAY)
    assert gray.display_price("auto", 30.0, 0.5) == "<1c"

    from waystone_oracle.market_store import convert_to_chaos

    assert convert_to_chaos(10.0, "exalted", 30.0, 0.5) == pytest.approx(5.0)


def test_pricer_exposes_auto_currency_rates(tmp_path: Path) -> None:
    from waystone_oracle.trade_client import CurrencyRates

    store = MarketStore(tmp_path / "market.db", clock=lambda: 1000.0)

    class FakeClient:
        metadata = None

        def get_currency_rates(self, league: str, force_refresh: bool = False):
            return CurrencyRates(league, 30.0, 0.5, 1000.0, "auto")

        def peek_currency_rates(self):
            return CurrencyRates(LEAGUE, 30.0, 0.5, 1000.0, "auto")

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["league"] = LEAGUE
    pricer = WaystonePricer(cfg, FakeClient(), store, clock=lambda: 1000.0)
    assert pricer.divine_to_chaos == pytest.approx(30.0)
    assert pricer.exalted_to_chaos == pytest.approx(0.5)
    assert pricer.current_rates() == (pytest.approx(30.0), pytest.approx(0.5))
    store.close()


def test_stash_fetch_retrieves_more_than_search_result_cap(tmp_path: Path) -> None:
    leagues, filters, stats = _sample_metadata_payloads()
    items = []
    for i in range(70):
        # Realistic stash: values clustered in the lower half of the filter
        # ranges (where the old "skip a field after one empty half" logic got
        # stuck and returned only ~50 ids per unsplittable node).
        items.append({
            "id": f"w{i}",
            "tier": 15 if i < 70 else 14,
            "drop": 60 + (i % 5) * 6,
            "iir": 20 + (i % 3) * 5,
            "pack": 10 + (i % 4) * 3,
            "eff": 20 + (i % 4) * 4,
            "mrar": 20 + (i % 3) * 4,
            "rev": i % 3,
        })
    field_attr = {
        "map_tier": "tier",
        "map_bonus": "drop",
        "map_iir": "iir",
        "map_packsize": "pack",
        "map_magic_monsters": "eff",
        "map_rare_monsters": "mrar",
        "map_revives": "rev",
    }
    qid_results: dict[str, set[str]] = {}
    search_payloads: list[dict[str, Any]] = []
    fetch_calls = 0

    def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None):
        nonlocal fetch_calls
        if url.endswith("/data/leagues"):
            return 200, {}, json.dumps({"result": leagues}).encode("utf-8")
        if url.endswith("/data/filters"):
            return 200, {}, json.dumps({"result": filters}).encode("utf-8")
        if url.endswith("/data/stats"):
            return 200, {}, json.dumps({"result": stats}).encode("utf-8")
        if "/search/poe2/" in url:
            payload = json.loads((body or b"{}").decode("utf-8"))
            search_payloads.append(payload)
            conds = (
                payload["query"]["filters"].get("map_filters", {}).get("filters", {})
            )
            matched: list[str] = []
            for it in items:
                ok = True
                for fid, cond in conds.items():
                    val = it[field_attr[fid]]
                    if "min" in cond and val < cond["min"]:
                        ok = False
                        break
                    if "max" in cond and val > cond["max"]:
                        ok = False
                        break
                if ok:
                    matched.append(it["id"])
            qid = f"q{len(search_payloads)}"
            qid_results[qid] = set(matched)
            # Official trade2 API caps the result array at 50 ids.
            return 200, {}, json.dumps(
                {"id": qid, "total": len(matched), "result": matched[:50]}
            ).encode("utf-8")
        if "/fetch/" in url:
            fetch_calls += 1
            parsed = urllib.parse.urlparse(url)
            qid = urllib.parse.parse_qs(parsed.query)["query"][0]
            ids = parsed.path.rsplit("/", 1)[-1].split(",")
            assert qid in qid_results and set(ids) <= qid_results[qid]
            result = []
            for iid in ids:
                result.append({
                    "id": iid,
                    "listing": {
                        "account": {"name": "ExilePlayer#1234"},
                        "stash": {"name": "~price 1 mirror", "x": 0, "y": 0},
                        "price": {"amount": 1, "currency": "mirror"},
                    },
                    "item": {
                        "id": iid,
                        "baseType": "Waystone (Tier 15)",
                        "corrupted": True,
                        "properties": [],
                    },
                })
            return 200, {}, json.dumps({"result": result}).encode("utf-8")
        raise AssertionError(url)

    class NoLimitLimiter:
        def acquire(self, policy: str, max_wait_seconds: float | None = None) -> float:
            return 0.0

        def update_from_response(self, policy: str, status_code: int, headers: dict[str, str]) -> float:
            return 0.0

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    client = Trade2Client(
        cfg, tmp_path, rate_limiter=NoLimitLimiter(), http_transport=fake_http
    )

    matched, tabs = client.fetch_stash_waystones(
        "ExilePlayer#1234", "~price 1 mirror"
    )
    assert len(matched) == 70
    assert len({it.item_id for it in matched}) == 70
    assert tabs == ["~price 1 mirror"]
    assert len(search_payloads) > 1
    assert fetch_calls >= 7


def test_list_stash_tabs_discovers_all_public_tabs(tmp_path: Path) -> None:
    leagues, filters, stats = _sample_metadata_payloads()
    seen_trade_filters: list[dict[str, Any]] = []

    def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None):
        if url.endswith("/data/leagues"):
            return 200, {}, json.dumps({"result": leagues}).encode("utf-8")
        if url.endswith("/data/filters"):
            return 200, {}, json.dumps({"result": filters}).encode("utf-8")
        if url.endswith("/data/stats"):
            return 200, {}, json.dumps({"result": stats}).encode("utf-8")
        if "/search/poe2/" in url:
            payload = json.loads((body or b"{}").decode("utf-8"))
            seen_trade_filters.append(
                payload["query"]["filters"]["trade_filters"]["filters"]
            )
            return 200, {}, json.dumps(
                {"id": "qtabs", "total": 2, "result": ["t1", "t2"]}
            ).encode("utf-8")
        if "/fetch/" in url:
            result = []
            for iid, tab in (("t1", "~price 1 mirror"), ("t2", "Ventes T15")):
                result.append({
                    "id": iid,
                    "listing": {
                        "account": {"name": "ExilePlayer#1234"},
                        "stash": {"name": tab, "x": 0, "y": 0},
                        "price": {"amount": 1, "currency": "mirror"},
                    },
                    "item": {
                        "id": iid,
                        "baseType": "Waystone (Tier 15)",
                        "corrupted": True,
                        "properties": [],
                    },
                })
            return 200, {}, json.dumps({"result": result}).encode("utf-8")
        raise AssertionError(url)

    fake_now = [1000.0]

    def fake_sleep(dt: float) -> None:
        fake_now[0] += dt

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    limiter = TradeRateLimiter(clock=lambda: fake_now[0], sleeper=fake_sleep)
    client = Trade2Client(cfg, tmp_path, rate_limiter=limiter, http_transport=fake_http)
    tabs = client.list_stash_tabs("ExilePlayer#1234")
    assert tabs == ["Ventes T15", "~price 1 mirror"]
    # Discovery must NOT filter on a tab-wide price (it lists all tabs).
    assert seen_trade_filters and "price" not in seen_trade_filters[0]


def test_429_on_preferred_route_switches_to_next_paid_route_not_direct(tmp_path: Path) -> None:
    leagues, filters, stats = _sample_metadata_payloads()
    trace: list[str | None] = []
    client_ref: list[Trade2Client] = []

    def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None):
        if url.endswith("/data/leagues"):
            return 200, {}, json.dumps({"result": leagues}).encode("utf-8")
        if url.endswith("/data/filters"):
            return 200, {}, json.dumps({"result": filters}).encode("utf-8")
        if url.endswith("/data/stats"):
            return 200, {}, json.dumps({"result": stats}).encode("utf-8")
        if "/search/poe2/" in url:
            route = client_ref[0].last_route_id
            trace.append(route)
            if route == "isp-1":
                return 429, {"Retry-After": "600"}, b"{}"
            return 200, {}, json.dumps({"id": "q1", "total": 0, "result": []}).encode("utf-8")
        raise AssertionError(url)

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["multi_ip_enabled"] = True
    cfg["egress_routes"] = [
        {"id": "isp-1", "proxy": "http://127.0.0.1:1", "priority": 1, "dedicated": True},
        {"id": "isp-2", "proxy": "http://127.0.0.1:2", "priority": 1, "dedicated": True},
        {"id": "direct", "proxy": "", "priority": 10},
    ]
    pool = build_egress_pool(cfg, tmp_path)
    assert isinstance(pool, EgressPool)
    client = Trade2Client(cfg, tmp_path, rate_limiter=pool, http_transport=fake_http)
    client_ref.append(client)

    bucket = BucketKey(
        tier=15, corrupted=True, revives_zero=True,
        top_stats=(("monster_effectiveness", 45),), exclude_bricks=True, currency="chaos", league=LEAGUE,
    )
    client.search_price_comparables(bucket)
    # 429 on isp-1 -> automatic switch to the other paid IP, NOT to direct.
    assert trace == ["isp-1", "isp-2"]
    assert pool.limiter_for("isp-1").get_blocked_remaining("search") > 0

    # Next operation stays on the healthy paid route (blocked isp-1 is avoided).
    client.search_price_comparables(bucket)
    assert trace[-1] == "isp-2"
    assert "direct" not in trace


def test_route_status_snapshot_exposes_usage_and_cooldowns(tmp_path: Path) -> None:
    fake_now = [1000.0]

    def fake_sleep(dt: float) -> None:
        fake_now[0] += dt

    routes = parse_egress_routes({
        "multi_ip_enabled": True,
        "egress_routes": [
            {"id": "isp-1", "proxy": "http://u:p@1.2.3.4:8080", "priority": 1, "dedicated": True},
            {"id": "direct", "proxy": "", "priority": 10},
        ],
    })
    pool = EgressPool(routes, tmp_path, clock=lambda: fake_now[0], sleeper=fake_sleep)
    pool.acquire_route("isp-1", "search")
    pool.update_route_response(
        "isp-1",
        "search",
        200,
        {
            "X-Rate-Limit-Rules": "Ip",
            "X-Rate-Limit-Ip": "5:10:60,15:60:300,30:300:1800,600:21600:3600",
            "X-Rate-Limit-Ip-State": "1:10:0,1:60:0,1:300:0,10:21600:0",
        },
    )
    pool.update_route_response("direct", "search", 429, {"Retry-After": "60"})

    rows = limiter_status_rows(pool)
    assert [r["id"] for r in rows] == ["isp-1", "direct"]
    isp = rows[0]
    direct = rows[1]
    assert isp["priority"] == 1 and isp["dedicated"] is True
    assert isp["policies"]["search"]["blocked_seconds"] == 0.0
    rules = {r["period"]: r for r in isp["policies"]["search"]["rules"]}
    assert rules[21600]["used"] >= 10
    assert rules[21600]["max_hits"] == 600
    assert rules[10]["used"] >= 1
    assert isp["policies"]["fetch"]["rules"]
    assert direct["direct"] is True
    assert direct["policies"]["search"]["blocked_seconds"] == pytest.approx(62.0, abs=3.0)

    # Single-IP limiter (multi-IP disabled) still renders one "direct" row.
    single = build_egress_pool(copy.deepcopy(DEFAULT_CONFIG), tmp_path / "single")
    legacy_rows = limiter_status_rows(single)
    assert len(legacy_rows) == 1
    assert legacy_rows[0]["id"] == "direct" and legacy_rows[0]["direct"] is True


def test_bucket_key_uses_all_five_stats_rounded_down_to_5() -> None:
    item = WaystoneItem(
        name="Cursed Resolve", base_type="Waystone (Tier 15)", tier=15,
        corrupted=True, revives=0,
        stats=WaystoneStats(
            item_rarity=15, pack_size=7, monster_rarity=25,
            monster_effectiveness=42, waystone_drop_chance=85,
        ),
    )
    bucket = build_bucket_key(item, DEFAULT_CONFIG["thresholds"], "chaos", LEAGUE)
    assert dict(bucket.top_stats) == {
        "monster_effectiveness": 40,
        "waystone_drop_chance": 85,
        "item_rarity": 15,
        "pack_size": 5,
        "monster_rarity": 25,
    }
    # Default step is 5 regardless of config's legacy similar_bucket_step=10;
    # exact thresholds like >=90/95/100/105 must remain queryable.
    assert bucket.currency == "chaos" and bucket.exclude_bricks is False
    item_95 = WaystoneItem(
        name="Exact95", base_type="Waystone (Tier 15)", tier=15,
        corrupted=True, revives=0,
        stats=WaystoneStats(monster_effectiveness=95),
    )
    bucket_95 = build_bucket_key(item_95, DEFAULT_CONFIG["thresholds"], "chaos", LEAGUE)
    assert dict(bucket_95.top_stats) == {"monster_effectiveness": 95}

    # Danger mods are neutral: identical bucket for clean and "bricked" items.
    bricked = WaystoneItem(
        name="Cursed Resolve", base_type="Waystone (Tier 15)", tier=15,
        corrupted=True, revives=0, stats=item.stats, brick_mods=["max_res"],
    )
    assert build_bucket_key(bricked, DEFAULT_CONFIG["thresholds"], "chaos", LEAGUE) == bucket


def test_search_comparables_default_fetches_10_ids_single_request(tmp_path: Path) -> None:
    leagues, filters, stats = _sample_metadata_payloads()
    fetch_urls: list[str] = []

    def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None):
        if url.endswith("/data/leagues"):
            return 200, {}, json.dumps({"result": leagues}).encode("utf-8")
        if url.endswith("/data/filters"):
            return 200, {}, json.dumps({"result": filters}).encode("utf-8")
        if url.endswith("/data/stats"):
            return 200, {}, json.dumps({"result": stats}).encode("utf-8")
        if "/search/poe2/" in url:
            ids = [f"id{i}" for i in range(40)]
            return 200, {}, json.dumps({"id": "q1", "total": 40, "result": ids}).encode("utf-8")
        if "/fetch/" in url:
            fetch_urls.append(url)
            return 200, {}, json.dumps({"result": []}).encode("utf-8")
        raise AssertionError(url)

    class NoLimitLimiter:
        def acquire(self, policy: str, max_wait_seconds: float | None = None) -> float:
            return 0.0

        def update_from_response(self, policy: str, status_code: int, headers: dict[str, str]) -> float:
            return 0.0

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg.pop("comparables_fetch_ids", None)  # test the code fallback default
    client = Trade2Client(cfg, tmp_path, rate_limiter=NoLimitLimiter(), http_transport=fake_http)
    bucket = BucketKey(
        tier=15, corrupted=True, revives_zero=True,
        top_stats=(("monster_effectiveness", 40),), exclude_bricks=True, currency="chaos", league=LEAGUE,
    )
    comps, _url, total = client.search_price_comparables(bucket)
    assert total == 40 and comps == []
    assert len(fetch_urls) == 1  # default 10 ids => single /fetch, not 3
    ids_csv = fetch_urls[0].split("/fetch/", 1)[1].split("?", 1)[0]
    assert len(ids_csv.split(",")) == 10

    # Explicit override still batches 10 ids per /fetch (3 requests for 30 ids).
    fetch_urls.clear()
    cfg30 = copy.deepcopy(DEFAULT_CONFIG)
    cfg30["comparables_fetch_ids"] = 30
    client30 = Trade2Client(
        cfg30, tmp_path / "cfg30", rate_limiter=NoLimitLimiter(), http_transport=fake_http
    )
    comps30, _url30, total30 = client30.search_price_comparables(bucket)
    assert total30 == 40 and comps30 == []
    assert len(fetch_urls) == 3


def test_gold_is_never_forced_for_uncertain_or_rare_items(tmp_path: Path) -> None:
    now = [1000.0]
    store = MarketStore(tmp_path / "market.db", clock=lambda: now[0])
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["league"] = LEAGUE

    class FakeClient:
        metadata = None

    pricer = WaystonePricer(cfg, FakeClient(), store, clock=lambda: now[0])
    item = WaystoneItem(
        name="Plain", base_type="Waystone (Tier 15)", tier=15,
        corrupted=True, revives=0, stats=WaystoneStats(monster_effectiveness=35),
    )

    # 3 dominating sellers at 30-32c sit >4x above the 1c floor: the biased
    # local-cache GOLD guard rejects this cluster and returns a prudent
    # Peu fiable estimate near the floor (never a forced GOLD).
    q_any = BucketKey(
        tier=15, corrupted=True, revives_zero=True, top_stats=(),
        exclude_bricks=False, currency="chaos", league=LEAGUE,
    )
    store.upsert_floor_quote(q_any, 1.0, 1.0, "chaos", 1.0, 1.0, n_sellers=5, total=100, trade_url="u")
    store.upsert_listings(
        LEAGUE, True,
        [
            _mk_comp("S1", 30.0, eff=40),
            _mk_comp("S2", 31.0, eff=40),
            _mk_comp("S3", 32.0, eff=40),
        ],
        divine_to_chaos=120.0,
    )
    est, needs = pricer.evaluate_local(item, LEAGUE)
    assert est.price_tier == PriceTier.BLUE
    assert est.price_tier != PriceTier.GOLD
    assert est.confidence_level == CONFIDENCE_PEU_FIABLE
    assert est.unverified is True and needs is True
    assert est.market_price == pytest.approx(1.13, abs=0.1)
    assert est.market_price < 2.0
    assert est.lower_bound_c == pytest.approx(1.0)
    assert est.upper_bound_c == pytest.approx(32.0)
    assert est.price_bound == "approx"
    assert est.reason.startswith("Peu fiable")
    assert "cache comparables biaisé" in est.reason
    assert "Comparables proches" not in est.reason
    assert est.display_price("auto") != "31c"
    assert est.display_price("auto") != "?"

    # Rare exact quote with <3 sellers: no automatic GOLD either.
    store.close()
    store2 = MarketStore(tmp_path / "rare.db", clock=lambda: now[0])
    cfg2 = copy.deepcopy(cfg)
    pricer2 = WaystonePricer(cfg2, FakeClient(), store2, clock=lambda: now[0])
    rare_item = WaystoneItem(
        name="Rare", base_type="Waystone (Tier 15)", tier=15,
        corrupted=True, revives=0, stats=WaystoneStats(monster_effectiveness=40),
    )
    q_rare = BucketKey(
        tier=15, corrupted=True, revives_zero=True,
        top_stats=(("monster_effectiveness", 40),), exclude_bricks=False,
        currency="chaos", league=LEAGUE,
    )
    store2.upsert_floor_quote(q_rare, None, None, "chaos", None, None, n_sellers=2, total=2, trade_url="u")
    est2, needs2 = pricer2.evaluate_local(rare_item, LEAGUE)
    assert est2.price_tier != PriceTier.GOLD
    assert est2.unverified is True
    assert needs2 is True
    store2.close()


def _make_pricer(tmp_path: Path, now: list[float], name: str = "market.db"):
    store = MarketStore(tmp_path / name, clock=lambda: now[0])
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["league"] = LEAGUE

    class FakeClient:
        metadata = None

    return WaystonePricer(cfg, FakeClient(), store, clock=lambda: now[0]), store


def test_thin_or_empty_exact_quote_requires_live_and_is_not_confident(tmp_path: Path) -> None:
    now = [1000.0]
    pricer, store = _make_pricer(tmp_path, now)
    item = WaystoneItem(
        name="Thin", base_type="Waystone (Tier 15)", tier=15,
        corrupted=True, revives=0, stats=WaystoneStats(monster_effectiveness=40, item_rarity=20),
    )
    chaos_key = build_bucket_key(item, DEFAULT_CONFIG["thresholds"], "chaos", LEAGUE)
    # Thin quote (< min_sellers) with prices present must NOT be trusted as exact.
    store.upsert_floor_quote(
        chaos_key, 25.0, 25.0, "chaos", 25.0, 25.0,
        n_sellers=2, total=2, trade_url="u",
    )
    est, needs = pricer.evaluate_local(item, LEAGUE)
    assert needs is True
    assert est.unverified is True
    assert est.price_tier != PriceTier.GOLD

    # Thin Divine quote likewise: needs live and never forced GOLD.
    div_key = build_bucket_key(item, DEFAULT_CONFIG["thresholds"], "divine", LEAGUE)
    store.upsert_floor_quote(
        div_key, 60.0, 60.0, "divine", 0.5, 0.5,
        n_sellers=2, total=2, trade_url="ud",
    )
    est_div, needs_div = pricer.evaluate_local(item, LEAGUE)
    assert needs_div is True
    assert est_div.unverified is True
    assert est_div.price_tier != PriceTier.GOLD

    # Empty quote (enough sellers but no F3/median) is also unverified -> needs live.
    now[0] = 2000.0
    store.clear_all()
    store.clock = lambda: now[0]
    empty_item = WaystoneItem(
        name="Empty", base_type="Waystone (Tier 15)", tier=15,
        corrupted=True, revives=0, stats=WaystoneStats(monster_effectiveness=60),
    )
    empty_key = build_bucket_key(empty_item, DEFAULT_CONFIG["thresholds"], "chaos", LEAGUE)
    store.upsert_floor_quote(
        empty_key, None, None, "chaos", None, None,
        n_sellers=5, total=5, trade_url="ue",
    )
    est_empty, needs_empty = pricer.evaluate_local(empty_item, LEAGUE)
    assert needs_empty is True
    assert est_empty.unverified is True
    # No quote/listing price => numeric best-effort heuristic flagged "Peu fiable".
    assert est_empty.price_tier != PriceTier.UNKNOWN
    assert est_empty.market_price is not None and est_empty.market_price > 0
    assert est_empty.quick_sell is not None and est_empty.quick_sell > 0
    assert est_empty.reason.startswith("Peu fiable")
    assert "inconnu" not in est_empty.reason.lower()
    assert est_empty.display_price("auto") != "?"
    store.close()


def test_quotes_never_price_items_but_divine_listings_convert_to_chaos(tmp_path: Path) -> None:
    now = [1000.0]
    pricer, store = _make_pricer(tmp_path, now)
    item = WaystoneItem(
        name="HalfDiv", base_type="Waystone (Tier 15)", tier=15,
        corrupted=True, revives=0, stats=WaystoneStats(monster_effectiveness=40, item_rarity=20),
    )
    div_key = build_bucket_key(item, DEFAULT_CONFIG["thresholds"], "divine", LEAGUE)
    # A verified-looking Divine quote must NOT be used as an exact price anymore.
    store.upsert_floor_quote(
        div_key, 11.15, 11.15, "divine", 0.5, 0.5,
        n_sellers=5, total=20, trade_url="ud",
    )
    est, needs = pricer.evaluate_local(item, LEAGUE)
    assert needs is True
    assert est.price_tier != PriceTier.UNKNOWN
    assert est.market_price is not None and est.market_price > 0
    assert est.quick_sell is not None and est.quick_sell > 0
    assert est.unverified is True
    assert est.reason.startswith("Peu fiable")
    assert "inconnu" not in est.reason.lower()

    # Real Divine listings (converted to chaos at ingest) feed the kNN model:
    # 0.5 Divine ~= 11.15c -> GREEN (raw currency kept for display).
    div_listings = []
    for idx, amount in enumerate((0.5, 0.5, 0.5)):
        lst = _mk_comp(f"DivSeller{idx}", amount, eff=40, iir=20)
        lst.price_currency = "divine"
        lst.price_amount = amount
        lst.price_chaos = None
        div_listings.append(lst)
    store.upsert_listings(
        LEAGUE, True, div_listings, divine_to_chaos=22.3, exalted_to_chaos=0.05
    )
    est2, needs2 = pricer.evaluate_local(item, LEAGUE)
    assert needs2 is False
    assert est2.price_tier == PriceTier.GREEN
    assert est2.currency == "chaos"
    assert est2.market_price == pytest.approx(11.15)
    assert est2.unverified is False

    # Isolate the GOLD-scenario from the previous Divine listings: those are
    # far cheaper substitutes (< 50% of the 22-25c cluster) and would rightly
    # trip the anti-thin-cluster kNN guard.
    store.clear_all()
    # Chaos quote >= 20c alone is still not a price; real listings are.
    chaos_item = WaystoneItem(
        name="GoldQuote", base_type="Waystone (Tier 15)", tier=15,
        corrupted=True, revives=0, stats=WaystoneStats(monster_effectiveness=70),
    )
    chaos_key = build_bucket_key(chaos_item, DEFAULT_CONFIG["thresholds"], "chaos", LEAGUE)
    # A below-GOLD chaos quote only gives L (~15c): it must not classify the
    # item as BLUE/GREEN (no price), so it stays UNKNOWN until real listings.
    store.upsert_floor_quote(
        chaos_key, 15.0, 15.0, "chaos", 15.0, 15.0,
        n_sellers=4, total=15, trade_url="uc",
    )
    est_q, needs_q = pricer.evaluate_local(chaos_item, LEAGUE)
    assert needs_q is True
    assert est_q.price_tier != PriceTier.UNKNOWN
    assert est_q.price_tier != PriceTier.GOLD
    assert est_q.market_price is not None and est_q.market_price > 0
    assert est_q.unverified is True
    # Floor fallback displays widened L' = 15 * 0.95 = 14.25c and reports
    # the real confidence prefix ("À confirmer").
    assert est_q.confidence_level == CONFIDENCE_A_CONFIRMER
    assert est_q.reason.startswith("À confirmer")
    assert "plancher local 14.2c" in est_q.reason
    store.upsert_listings(
        LEAGUE, True,
        [_mk_comp(f"GoldS{i}", p, eff=70) for i, p in enumerate((22.0, 24.0, 25.0))],
        divine_to_chaos=120.0,
    )
    est_gold, needs_gold = pricer.evaluate_local(chaos_item, LEAGUE)
    assert needs_gold is False
    assert est_gold.price_tier == PriceTier.GOLD
    assert est_gold.market_price == pytest.approx(24.0)
    assert est_gold.market_price >= 20.0
    store.close()


def test_wide_bounds_use_midpoint_and_do_not_promote_to_gold(tmp_path: Path) -> None:
    now = [1000.0]
    pricer, store = _make_pricer(tmp_path, now)
    item = WaystoneItem(
        name="Wide", base_type="Waystone (Tier 15)", tier=15,
        corrupted=True, revives=0, stats=WaystoneStats(monster_effectiveness=35),
    )
    q_floor = BucketKey(
        tier=15, corrupted=True, revives_zero=True, top_stats=(),
        exclude_bricks=False, currency="chaos", league=LEAGUE,
    )
    store.upsert_floor_quote(q_floor, 1.0, 1.0, "chaos", 1.0, 1.0, n_sellers=5, total=100, trade_url="u")
    store.upsert_listings(
        LEAGUE, True,
        [
            _mk_comp("S1", 100.0, eff=40),
            _mk_comp("S2", 101.0, eff=40),
            _mk_comp("S3", 102.0, eff=40),
        ],
        divine_to_chaos=120.0,
    )
    est, needs = pricer.evaluate_local(item, LEAGUE)
    # The 100-102c cluster sits >4x above the 1c floor: the biased local-cache
    # GOLD guard rejects it and returns a prudent Peu fiable fallback near the
    # floor (neither GOLD 101c nor the 51.5c wide-bounds midpoint).
    assert est.price_tier == PriceTier.BLUE
    assert est.price_tier != PriceTier.GOLD
    assert est.confidence_level == CONFIDENCE_PEU_FIABLE
    assert est.unverified is True and needs is True
    assert est.market_price == pytest.approx(1.13, abs=0.1)
    assert est.market_price < 2.0
    assert est.lower_bound_c == pytest.approx(1.0)
    assert est.upper_bound_c == pytest.approx(102.0)
    assert est.price_bound == "approx"
    assert est.reason.startswith("Peu fiable")
    assert "cache comparables biaisé" in est.reason
    assert "Comparables proches" not in est.reason
    assert est.display_price("auto") != "101c"
    assert est.display_price("auto") != "?"
    store.close()


def test_upper_bound_only_never_promotes_to_gold(tmp_path: Path) -> None:
    now = [1000.0]
    pricer, store = _make_pricer(tmp_path, now)
    item = WaystoneItem(
        name="UpperOnly", base_type="Waystone (Tier 15)", tier=15,
        corrupted=True, revives=0, stats=WaystoneStats(monster_effectiveness=40),
    )
    store.upsert_listings(
        LEAGUE, True,
        [
            _mk_comp("S1", 30.0, eff=45),
            _mk_comp("S2", 31.0, eff=45),
            _mk_comp("S3", 32.0, eff=45),
        ],
        divine_to_chaos=120.0,
    )
    est, needs = pricer.evaluate_local(item, LEAGUE)
    # With no lower floor, 3 nearby dominating distinct sellers still form a
    # verified comparable estimate (median 31c => GOLD); no longer an uncertain
    # upper-only cap.
    assert est.price_tier == PriceTier.GOLD
    assert est.unverified is False and needs is False
    assert est.price_bound == ""
    assert est.market_price == pytest.approx(31.0)
    assert "Comparables proches (3 vendeurs" in est.reason
    assert est.display_price("auto") == "31c"
    store.close()


def test_inconsistent_bounds_clear_both_and_need_live(tmp_path: Path) -> None:
    now = [1000.0]
    pricer, store = _make_pricer(tmp_path, now)
    item = WaystoneItem(
        name="Drift", base_type="Waystone (Tier 15)", tier=15,
        corrupted=True, revives=0, stats=WaystoneStats(monster_effectiveness=40),
    )
    q_floor = BucketKey(
        tier=15, corrupted=True, revives_zero=True, top_stats=(),
        exclude_bricks=False, currency="chaos", league=LEAGUE,
    )
    store.upsert_floor_quote(q_floor, 10.0, 10.0, "chaos", 10.0, 10.0, n_sellers=5, total=50, trade_url="u")
    store.upsert_listings(
        LEAGUE, True,
        [
            _mk_comp("S1", 5.0, eff=45),
            _mk_comp("S2", 6.0, eff=45),
            _mk_comp("S3", 7.0, eff=45),
        ],
        divine_to_chaos=120.0,
    )
    bounds = store.compute_bounds(item, LEAGUE)
    assert bounds.inconsistent is True
    assert bounds.lower_c is None and bounds.upper_c is None
    assert bounds.lower_widened_c is None and bounds.upper_widened_c is None
    est, needs = pricer.evaluate_local(item, LEAGUE)
    assert needs is True
    assert est.unverified is True
    assert est.price_tier != PriceTier.UNKNOWN
    assert est.price_tier != PriceTier.GOLD
    assert est.market_price == pytest.approx(6.0)
    assert est.confidence_level == CONFIDENCE_A_CONFIRMER
    assert est.reason.startswith(CONFIDENCE_A_CONFIRMER)
    assert "bornes locales incohérentes" in est.reason
    assert "inconnu" not in est.reason.lower()
    assert est.display_price("auto") != "?"
    store.close()


def test_compute_bounds_selects_max_widened_candidates(tmp_path: Path) -> None:
    now = [10000.0]
    store = MarketStore(tmp_path / "market.db", clock=lambda: now[0])
    item = WaystoneItem(
        name="Widened", base_type="Waystone (Tier 15)", tier=15,
        corrupted=True, revives=0, stats=WaystoneStats(monster_effectiveness=20),
    )
    q_floor = BucketKey(
        tier=15, corrupted=True, revives_zero=True, top_stats=(),
        exclude_bricks=False, currency="chaos", league=LEAGUE,
    )
    q_eff = BucketKey(
        tier=15, corrupted=True, revives_zero=True,
        top_stats=(("monster_effectiveness", 10),),
        exclude_bricks=False, currency="chaos", league=LEAGUE,
    )
    # Old higher raw quote (10.5, age=TTL => margin 20% => 8.4) loses to the
    # fresher slightly lower raw quote (9.0, age=0 => 8.55).
    store.upsert_floor_quote(
        q_floor, 10.5, 10.5, "chaos", 10.5, 10.5,
        n_sellers=5, total=50, trade_url="u1", fetched_at=now[0] - 3600.0,
    )
    store.upsert_floor_quote(
        q_eff, 9.0, 9.0, "chaos", 9.0, 9.0,
        n_sellers=5, total=50, trade_url="u2", fetched_at=now[0],
    )
    # Upper selection: raw 3rd would be S3=17 (old, widened ~19.125), but after
    # widening S4=17.2 (fresh, widened 18.06) is the 3rd cheapest.
    store.upsert_listings(
        LEAGUE, True,
        [
            _mk_comp("S1", 15.0, eff=40),
            _mk_comp("S2", 16.0, eff=40),
            _mk_comp("S4", 17.2, eff=40),
        ],
        divine_to_chaos=120.0,
        fetched_at=now[0],
    )
    store.upsert_listings(
        LEAGUE, True,
        [_mk_comp("S3", 17.0, eff=40)],
        divine_to_chaos=120.0,
        fetched_at=now[0] - 3600.0,
    )
    bounds = store.compute_bounds(item, LEAGUE)
    assert bounds.lower_c == pytest.approx(9.0)
    assert bounds.lower_widened_c == pytest.approx(9.0 * 0.95)
    assert bounds.lower_source_key == q_eff.to_str()
    assert bounds.upper_c == pytest.approx(17.2)
    assert bounds.upper_widened_c == pytest.approx(17.2 * 1.05)
    assert bounds.inconsistent is False
    store.close()


def test_mixed_currency_divine_quote_never_gives_lower_bound(tmp_path: Path) -> None:
    now = [10000.0]
    store = MarketStore(tmp_path / "market.db", clock=lambda: now[0])
    item = WaystoneItem(
        name="Mixed", base_type="Waystone (Tier 15)", tier=15,
        corrupted=True, revives=0, stats=WaystoneStats(monster_effectiveness=20),
    )
    q_chaos = BucketKey(
        tier=15, corrupted=True, revives_zero=True, top_stats=(),
        exclude_bricks=False, currency="chaos", league=LEAGUE,
    )
    q_div = BucketKey(
        tier=15, corrupted=True, revives_zero=True, top_stats=(),
        exclude_bricks=False, currency="divine", league=LEAGUE,
    )
    store.upsert_floor_quote(
        q_chaos, 3.0, 3.5, "chaos", 3.0, 3.5, n_sellers=8, total=100, trade_url="uc"
    )
    store.upsert_floor_quote(
        q_div, 22.0, 25.0, "divine", 1.0, 1.1, n_sellers=8, total=10, trade_url="ud"
    )
    bounds = store.compute_bounds(item, LEAGUE)
    assert bounds.lower_c == pytest.approx(3.0)
    assert bounds.lower_widened_c == pytest.approx(3.0 * 0.95)
    assert bounds.lower_source_key == q_chaos.to_str()

    # A Divine-only quote cannot supply a chaos lower bound at all.
    store.clear_all()
    store.upsert_floor_quote(
        q_div, 22.0, 25.0, "divine", 1.0, 1.1, n_sellers=8, total=10, trade_url="ud"
    )
    bounds_div_only = store.compute_bounds(item, LEAGUE)
    assert bounds_div_only.lower_c is None
    assert bounds_div_only.lower_widened_c is None
    store.close()


def test_ingestion_recomputes_listing_chaos_from_raw_currency(tmp_path: Path) -> None:
    now = [1000.0]
    store = MarketStore(tmp_path / "market.db", clock=lambda: now[0])
    stale = _mk_comp("SellerA", 1.0, eff=40)
    stale.price_currency = "divine"
    stale.price_amount = 1.0
    stale.price_chaos = 999.0  # stale snapshot must be ignored
    exa = _mk_comp("SellerB", 100.0, eff=40)
    exa.price_currency = "exalted"
    exa.price_amount = 100.0
    exa.price_chaos = 1.0  # stale snapshot must be ignored
    store.upsert_listings(
        LEAGUE, True, [stale, exa],
        divine_to_chaos=22.3, exalted_to_chaos=0.05,
    )
    rows = store._conn.execute(
        "SELECT seller, price_c FROM listings ORDER BY seller"
    ).fetchall()
    prices = {str(r["seller"]): float(r["price_c"]) for r in rows}
    assert prices["SellerA"] == pytest.approx(22.3)
    assert prices["SellerB"] == pytest.approx(5.0)
    store.close()


def test_last_scan_snapshot_roundtrip_restores_full_estimates(tmp_path: Path) -> None:
    item = WaystoneItem(
        name="Cursed Resolve", base_type="Waystone (Tier 15)", tier=15,
        corrupted=True, revives=0,
        stats=WaystoneStats(
            item_rarity=15, pack_size=7, monster_rarity=25,
            monster_effectiveness=42, waystone_drop_chance=85,
        ),
        explicit_mods=["17% increased Monster Damage"],
        brick_mods=["max_res"],
        parsed_mod_values={"monster_damage": 17.0},
        x=7, y=12, stash_name="~price 1 mirror", item_id="abc123",
    )
    comp = _mk_comp("Seller#1", 2.5, eff=45, iir=20)
    bucket = BucketKey(
        tier=15, corrupted=True, revives_zero=True,
        top_stats=(("monster_effectiveness", 40), ("waystone_drop_chance", 85)),
        exclude_bricks=False, currency="chaos", league=LEAGUE,
    )
    est = PriceEstimate(
        item=item, price_tier=PriceTier.BLUE, currency="chaos",
        quick_sell=1.0, market_price=2.5, distinct_sellers=4,
        comparables=[comp], bucket_key=bucket,
        trade_url="https://example.com", reason="test",
        from_cache=True, is_forced_gold_peak=True, unverified=True,
        lower_bound_c=1.0, upper_bound_c=2.5, total_matches=120,
        price_bound="approx",
    )
    snap_path = tmp_path / "last_scan.json"
    assert save_scan_snapshot(snap_path, [est], tab="~price 1 mirror", account="Exile#1")
    loaded = load_scan_snapshot(snap_path)
    assert loaded is not None
    assert loaded["tab"] == "~price 1 mirror"
    assert loaded["account"] == "Exile#1"
    assert len(loaded["estimates"]) == 1
    got = loaded["estimates"][0]
    assert got.item.name == "Cursed Resolve"
    assert got.item.x == 7 and got.item.y == 12
    assert got.item.stats == item.stats
    assert got.item.explicit_mods == ["17% increased Monster Damage"]
    assert got.item.brick_mods == ["max_res"]
    assert got.price_tier == PriceTier.BLUE
    assert got.market_price == pytest.approx(2.5)
    assert got.unverified is True and got.price_bound == "approx"
    assert got.lower_bound_c == 1.0 and got.upper_bound_c == 2.5
    assert got.total_matches == 120
    assert got.bucket_key == bucket
    assert len(got.comparables) == 1
    assert got.comparables[0].account_name == "Seller#1"
    assert got.comparables[0].price_chaos == pytest.approx(2.5)

    # Empty list is not saved; corrupt/missing file loads as None.
    assert save_scan_snapshot(tmp_path / "empty.json", []) is False
    assert load_scan_snapshot(tmp_path / "missing.json") is None
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert load_scan_snapshot(bad) is None


def test_startup_command_includes_minimized_flag(tmp_path: Path) -> None:
    exe = tmp_path / "WaystoneOracle.exe"
    exe.write_bytes(b"MZ")
    cmd = build_startup_command(tmp_path)
    assert str(exe) in cmd
    assert "--minimized" in cmd


# ---------------------------------------------------------------------------
# Wave 1: advanced mod headers, confidence contract, opt-in mod filter
# ---------------------------------------------------------------------------


def test_parse_clipboard_advanced_headers_counts_8_affixes() -> None:
    mod_lines = [
        '{ Prefix Modifier "Alpha" (Tier: 1) — Life }',
        "+10 to maximum Life",
        '{ Prefix Modifier "Beta" (Tier: 2) — Attributes }',
        "+5 to all Attributes",
        '{ Fractured Prefix Modifier "Gamma" (Tier: 1) — Rarity }',
        "+12% Item Rarity",
        '{ Desecrated Prefix Modifier "Delta" (Tier: 3) — Pack }',
        "+7% Pack Size",
        '{ Suffix Modifier "Epsilon" (Tier: 1) — Resistances }',
        "+8% to all Elemental Resistances",
        '{ Suffix Modifier "Zeta" (Tier: 2) — Movement }',
        "3% increased Movement Speed",
        '{ Suffix Modifier "Eta" (Tier: 1) — Drop }',
        "+10% Waystone Drop Chance",
        '{ Fractured Suffix Modifier "Theta" (Tier: 2) — Quantity }',
        "+5% increased Quantity",
        '{ Implicit Modifier "Implicit" (Tier: 1) — Ignore }',
    ]
    clipboard_text = "\n".join(
        [
            "Item Class: Waystones",
            "Rarity: Rare",
            "Advanced Vault",
            "Waystone (Tier: 15)",
            "--------",
            "Waystone Tier: 15",
            "Revives Available: 0",
            "Item Rarity: +45% (augmented)",
            "--------",
            *mod_lines,
            "--------",
            "Corrupted",
        ]
    )
    ws = parse_waystone_clipboard(clipboard_text)
    assert ws is not None
    assert ws.modifier_count == 8
    assert ws.tier == 15 and ws.corrupted is True
    # Advanced header lines are not mistaken for actual explicit mods.
    assert len(ws.explicit_mods) == 8
    assert all("Modifier" not in mod for mod in ws.explicit_mods)


def test_parse_clipboard_without_advanced_headers_keeps_modifier_count_none() -> None:
    clipboard_text = """Item Class: Waystones
Rarity: Rare
Legacy Vault
Waystone (Tier: 15)
--------
Waystone Tier: 15
Revives Available: 0
Item Rarity: +20% (augmented)
--------
+10% Pack Size
-5% maximum Player Resistances
--------
"""
    ws = parse_waystone_clipboard(clipboard_text)
    assert ws is not None
    assert ws.modifier_count is None
    assert len(ws.explicit_mods) == 2


def test_parse_trade_fetch_modifier_count_optional_and_safe() -> None:
    base_entry: dict[str, Any] = {
        "id": "mc1",
        "listing": {"account": {"name": "Seller#1"}, "price": {"amount": 1, "currency": "chaos"}},
        "item": {
            "baseType": "Waystone (Tier: 15)",
            "explicitMods": ["+10% Pack Size"],
        },
    }
    assert parse_trade_fetch_entry(base_entry).modifier_count is None
    base_entry["item"]["modifier_count"] = 6
    assert parse_trade_fetch_entry(base_entry).modifier_count == 6
    base_entry["item"]["modifier_count"] = -2
    assert parse_trade_fetch_entry(base_entry).modifier_count is None
    base_entry["item"]["modifier_count"] = "bad"
    assert parse_trade_fetch_entry(base_entry).modifier_count is None


def test_price_estimate_legacy_confidence_label_fallback_and_constants() -> None:
    assert CONFIDENCE_FIABLE == "Fiable"
    assert CONFIDENCE_A_CONFIRMER == "À confirmer"
    assert CONFIDENCE_PEU_FIABLE == "Peu fiable"
    item = WaystoneItem(
        name="X", base_type="Waystone (Tier 15)", tier=15,
        corrupted=True, revives=0, stats=WaystoneStats(),
    )
    trusted = PriceEstimate(
        item=item, price_tier=PriceTier.BLUE, currency="chaos",
        quick_sell=5.0, market_price=5.0, distinct_sellers=3,
    )
    assert trusted.confidence_label == CONFIDENCE_FIABLE
    legacy_unverified = PriceEstimate(
        item=item, price_tier=PriceTier.BLUE, currency="chaos",
        quick_sell=5.0, market_price=5.0, distinct_sellers=3,
        unverified=True,
    )
    assert legacy_unverified.confidence_label == CONFIDENCE_PEU_FIABLE
    explicit = PriceEstimate(
        item=item, price_tier=PriceTier.BLUE, currency="chaos",
        quick_sell=5.0, market_price=5.0, distinct_sellers=3,
        unverified=True, confidence_level=CONFIDENCE_A_CONFIRMER,
        price_range_low_c=3.0, price_range_high_c=7.0,
        explanation=["Confiance À confirmer : test"],
    )
    assert explicit.confidence_label == CONFIDENCE_A_CONFIRMER
    summary = explicit.to_summary_dict()
    assert summary["confidence_level"] == CONFIDENCE_A_CONFIRMER
    assert summary["price_range_low_c"] == 3.0
    assert summary["price_range_high_c"] == 7.0
    assert summary["explanation"] == ["Confiance À confirmer : test"]


def test_build_site_bucket_key_mod_count_filter_opt_in_and_key_string() -> None:
    item = WaystoneItem(
        name="Mods", base_type="Waystone (Tier: 15)", tier=15,
        corrupted=False, revives=0, stats=WaystoneStats(waystone_drop_chance=100),
        modifier_count=8,
    )
    default_key = build_site_bucket_key(item, DEFAULT_CONFIG["thresholds"], LEAGUE)
    assert default_key.min_mod_count is None
    assert "mods>=" not in default_key.to_str()

    cfg_off = {"thresholds": DEFAULT_CONFIG["thresholds"], "waystone_mod_count_filter": False}
    off_key = build_site_bucket_key(
        item, DEFAULT_CONFIG["thresholds"], LEAGUE, config=cfg_off
    )
    assert off_key.min_mod_count is None

    cfg_on = {"thresholds": DEFAULT_CONFIG["thresholds"], "waystone_mod_count_filter": True}
    on_key = build_site_bucket_key(
        item, DEFAULT_CONFIG["thresholds"], LEAGUE, config=cfg_on
    )
    assert on_key.min_mod_count == 8
    assert "|mods>=8" in on_key.to_str()
    assert on_key.to_str() != default_key.to_str()

    item_no_mods = WaystoneItem(
        name="NoMods", base_type="Waystone (Tier: 15)", tier=15,
        corrupted=False, revives=0, stats=WaystoneStats(),
        modifier_count=None,
    )
    assert build_site_bucket_key(
        item_no_mods, DEFAULT_CONFIG["thresholds"], LEAGUE, config=cfg_on
    ).min_mod_count is None
    # Full config passed as thresholds also enables the flag.
    assert build_site_bucket_key(item, cfg_on, LEAGUE).min_mod_count == 8
