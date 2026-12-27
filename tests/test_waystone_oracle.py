"""Unit tests for WaystoneOracle V2 (Monotonic Bounds [L, U] + SQLite + Cascade Budget)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from waystone_oracle.config import DEFAULT_CONFIG, build_startup_command
from waystone_oracle.market_store import MarketStore, age_margin
from waystone_oracle.models import BucketKey, ComparableListing, PriceTier, WaystoneItem, WaystoneStats
from waystone_oracle.parser import (
    detect_mods_and_bricks,
    parse_trade_fetch_entry,
    parse_waystone_clipboard,
)
from waystone_oracle.pricing import (
    WaystonePricer,
    base_anchor_keys,
    build_bucket_key,
    compute_robust_prices,
    deduplicate_by_seller,
    is_obvious_big_peak,
    tier_for_price_chaos,
)
from waystone_oracle.rate_limiter import TradeRateLimiter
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


def test_stash_scan_never_uses_collapse_and_adds_mirror_price_filter(tmp_path: Path) -> None:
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
            return 200, {}, json.dumps({"id": "qs", "total": 1, "result": ["m1"]}).encode("utf-8")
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
                        "item": {"baseType": "Waystone (Tier 15)", "corrupted": True, "properties": []},
                    }
                ]
            }).encode("utf-8")
        raise AssertionError(url)

    client = Trade2Client(copy.deepcopy(DEFAULT_CONFIG), tmp_path, http_transport=fake_http)
    with pytest.raises(Exception, match="Onglet temp"):
        client.fetch_stash_waystones("ExilePlayer#1234", "")

    matched, tabs = client.fetch_stash_waystones("ExilePlayer#1234", "~price 1 mirror")
    tf = seen_payloads[0]["query"]["filters"]["trade_filters"]["filters"]
    assert "collapse" not in tf
    assert tf["price"] == {"option": "mirror", "min": 1, "max": 1}
    assert len(matched) == 1 and tabs == ["~price 1 mirror"]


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

    # Clean item (Eff=35, IIR=25):
    # - L = max(3c, 12c) = 12c (uses q_clean)
    # - U = 3rd clean dominating seller = 16c (ignores bricked B1..B3!)
    clean_ws = WaystoneItem(
        name="Clean", base_type="Waystone (Tier 15)", tier=15, corrupted=True, revives=0,
        stats=WaystoneStats(monster_effectiveness=35, item_rarity=25),
    )
    b_clean = store.compute_bounds(clean_ws, LEAGUE)
    assert b_clean.lower_c == 12.0
    assert b_clean.upper_c == 16.0
    assert b_clean.inconsistent is False

    # Bricked item with same stats (Eff=35, IIR=25, brick=max_res):
    # - L = 3c ONLY (q_clean MUST NOT lower-bound a bricked item!)
    # - U = 3rd cheapest dominating listing across clean+bricked = 6c (B1=4, B2=5, B3=6)
    bricked_ws = WaystoneItem(
        name="Bricked", base_type="Waystone (Tier 15)", tier=15, corrupted=True, revives=0,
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
    assert b_reloaded.lower_c == 12.0 and b_reloaded.upper_c == 16.0
    store2.close()


# ---------------------------------------------------------------------------
# 4. V2 Pricing Engine: Gapless Tiers, Cascade Recalc, 6-Search Cap, Idle Warmer
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("price_c", "expected"),
    [
        (0.5, PriceTier.GRAY),
        (1.0, PriceTier.BLUE),
        (8.0, PriceTier.BLUE),
        (8.5, PriceTier.GREEN),
        (9.0, PriceTier.GREEN),
        (17.9, PriceTier.GREEN),
        (18.0, PriceTier.GOLD),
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
        top_stats=(("monster_effectiveness", 45),), exclude_bricks=True, currency="chaos", league=LEAGUE,
    )
    store.upsert_floor_quote(q_gold, 22.0, 25.0, "chaos", 22.0, 25.0, n_sellers=8, total=60, trade_url="ug")

    ws_blue = WaystoneItem(
        name="Plain", base_type="Waystone (Tier 15)", tier=15, corrupted=True, revives=0,
        stats=WaystoneStats(monster_effectiveness=10, item_rarity=10),
    )
    est_blue, needs_blue = pricer.evaluate_local(ws_blue, LEAGUE)
    assert est_blue.price_tier == PriceTier.BLUE
    assert est_blue.unverified is False
    assert needs_blue is False

    ws_gold = WaystoneItem(
        name="Hot Eff", base_type="Waystone (Tier 15)", tier=15, corrupted=True, revives=0,
        stats=WaystoneStats(monster_effectiveness=48, item_rarity=10),
    )
    est_gold, needs_gold = pricer.evaluate_local(ws_gold, LEAGUE)
    assert est_gold.price_tier == PriceTier.GOLD
    assert est_gold.unverified is False
    assert needs_gold is False
    assert len(calls) == 0
    store.close()


def test_cascade_recalc_resolves_multiple_items_in_one_call_and_respects_budget_cap(tmp_path: Path) -> None:
    now = [5000.0]
    store = MarketStore(tmp_path / "market.db", clock=lambda: now[0])
    calls: list[BucketKey] = []

    class FakeClient:
        metadata = None

        def search_price_comparables(self, bucket: BucketKey):
            calls.append(bucket)
            # First anchor query (T15 floor) returns dominating listings at 4c..6c with Eff=20..30
            if bucket.top_stats == ():
                return [
                    _mk_comp(f"S{i}", 3.0 + i * 0.5, eff=25, iir=25, mrar=25, pack=20, drop=75)
                    for i in range(6)
                ], "https://example.com/floor", 900
            # Any other bucket returns thin/ambiguous results
            return [_mk_comp(f"R{i}", 15.0 + i, eff=50, iir=50) for i in range(4)], "https://example.com/other", 10

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["league"] = LEAGUE
    cfg["max_auto_searches_per_scan"] = 2
    cfg["max_auto_live_per_scan"] = 1
    pricer = WaystonePricer(cfg, FakeClient(), store, clock=lambda: now[0])

    # 5 low-stat T15 items (all resolved by the SINGLE T15 floor anchor!) + 1 T14 (0 calls)
    items = [
        WaystoneItem(
            name=f"Map{i}", base_type="Waystone (Tier 15)", tier=15, corrupted=True, revives=0,
            stats=WaystoneStats(monster_effectiveness=10 + i, item_rarity=10 + i), x=i, y=0,
        )
        for i in range(5)
    ] + [
        WaystoneItem(
            name="TrashT14", base_type="Waystone (Tier 14)", tier=14, corrupted=True, revives=0,
            stats=WaystoneStats(monster_effectiveness=60), x=5, y=0,
        )
    ]

    ests = pricer.price_batch(items)
    # 1 SINGLE anchor query resolved ALL 5 T15 maps via cascade recalculation!
    assert len(calls) == 1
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


def test_startup_command_includes_minimized_flag(tmp_path: Path) -> None:
    exe = tmp_path / "WaystoneOracle.exe"
    exe.write_bytes(b"MZ")
    cmd = build_startup_command(tmp_path)
    assert str(exe) in cmd
    assert "--minimized" in cmd
