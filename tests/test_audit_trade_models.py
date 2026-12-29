"""Regression tests for the trade/models/parser reliability audit fixes.

No live network/API calls: every test uses fake transports or monkeypatched
request methods.
"""

from __future__ import annotations

import contextvars
import copy
import gzip
import io
import json
import math
from pathlib import Path
from typing import Any

import pytest

from waystone_oracle.config import DEFAULT_CONFIG
from waystone_oracle.models import (
    BucketKey,
    ComparableListing,
    PriceEstimate,
    PriceTier,
    WaystoneItem,
    WaystoneStats,
    convert_currency_amount,
    format_amount,
)
from waystone_oracle.parser import (
    detect_mods_and_bricks,
    parse_trade_fetch_entry,
    parse_waystone_clipboard,
)
from waystone_oracle.rate_limiter import build_egress_pool
from waystone_oracle.trade_client import (
    TRADE2_API_BASE,
    CurrencyRates,
    Trade2ApiError,
    Trade2Client,
    Trade2Metadata,
    resolve_map_filters,
)

LEAGUE = "Conquerors of Wraeclast"


class NoLimitLimiter:
    def acquire(self, policy: str, max_wait_seconds: float | None = None) -> float:
        return 0.0

    def update_from_response(
        self, policy: str, status_code: int, headers: dict[str, str]
    ) -> float:
        return 0.0


def _full_metadata_payloads() -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    leagues = [{"id": LEAGUE}, {"id": "Standard"}]
    filters = [
        {
            "id": "map_filters",
            "title": "Endgame Filters",
            "filters": [
                {"id": "map_tier", "text": "Waystone Tier"},
                {"id": "map_revives", "text": "Waystone Revives"},
                {"id": "map_iir", "text": "Waystone IIR"},
                {"id": "map_packsize", "text": "Waystone Packsize"},
                {"id": "map_rare_monsters", "text": "Monster Rarity"},
                {"id": "map_magic_monsters", "text": "Monster Effectiveness"},
                {"id": "map_bonus", "text": "Waystone Drop Chance"},
            ],
        }
    ]
    stats = [
        {
            "id": "explicit",
            "entries": [
                {
                    "id": "explicit.stat_1",
                    "text": "Players have #% less Recovery Rate of Life and Energy Shield",
                },
                {"id": "explicit.stat_2", "text": "#% maximum Player Resistances"},
            ],
        }
    ]
    return leagues, filters, stats


def _full_meta() -> Trade2Metadata:
    return Trade2Metadata(
        league=LEAGUE,
        map_filters={
            "tier": "map_tier",
            "revives": "map_revives",
            "item_rarity": "map_iir",
            "pack_size": "map_packsize",
            "monster_rarity": "map_rare_monsters",
            "monster_effectiveness": "map_magic_monsters",
            "waystone_drop_chance": "map_bonus",
        },
    )


def _json_response(payload: Any, status: int = 200) -> tuple[int, dict[str, str], bytes]:
    return status, {}, json.dumps(payload).encode("utf-8")


def _make_metadata_http(
    leagues: list[dict[str, Any]] | None = None,
    filters: list[dict[str, Any]] | None = None,
    stats: list[dict[str, Any]] | None = None,
):
    if leagues is None or filters is None or stats is None:
        l2, f2, s2 = _full_metadata_payloads()
        leagues = l2 if leagues is None else leagues
        filters = f2 if filters is None else filters
        stats = s2 if stats is None else stats

    def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None):
        if url.endswith("/data/leagues"):
            return _json_response({"result": leagues})
        if url.endswith("/data/filters"):
            return _json_response({"result": filters})
        if url.endswith("/data/stats"):
            return _json_response({"result": stats})
        raise AssertionError(url)

    return fake_http


def _entry(
    listing_id: str,
    *,
    account: str | None = "Seller#1",
    tier: int = 15,
    price_amount: float = 10.0,
    price_currency: str = "chaos",
    stash_name: str = "~price 1 mirror",
    x: int = 0,
    y: int = 0,
) -> dict[str, Any]:
    listing: dict[str, Any] = {
        "stash": {"name": stash_name, "x": x, "y": y},
        "price": {"amount": price_amount, "currency": price_currency},
        "indexed": "now",
    }
    if account is not None:
        listing["account"] = {"name": account}
    return {
        "id": listing_id,
        "listing": listing,
        "item": {
            "id": f"item-{listing_id}",
            "baseType": f"Waystone (Tier {tier})",
            "corrupted": True,
            "properties": [],
        },
    }


# ---------------------------------------------------------------------------
# 1. build_price_query metadata fail-closed validation
# ---------------------------------------------------------------------------


def test_build_price_query_refuses_incomplete_metadata(tmp_path: Path) -> None:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    client = Trade2Client(cfg, tmp_path, rate_limiter=NoLimitLimiter())
    bucket = BucketKey(
        tier=15,
        corrupted=True,
        revives_zero=False,
        top_stats=(("monster_effectiveness", 45),),
        exclude_bricks=False,
        currency="chaos",
        league=LEAGUE,
    )
    # Missing filter for a top stat must not silently build a broader query.
    meta_no_eff = _full_meta()
    meta_no_eff.map_filters.pop("monster_effectiveness")
    with pytest.raises(Trade2ApiError, match="Métadonnées trade2 incomplètes"):
        client.build_price_query(bucket, meta_no_eff)

    # Non-site buckets require revives.
    meta_no_rev = _full_meta()
    meta_no_rev.map_filters.pop("revives")
    with pytest.raises(Trade2ApiError, match="Métadonnées trade2 incomplètes"):
        client.build_price_query(bucket, meta_no_rev)

    # Missing tier / group always fails.
    with pytest.raises(Trade2ApiError, match="Métadonnées trade2 incomplètes"):
        client.build_price_query(bucket, Trade2Metadata(league=LEAGUE, map_filters={"revives": "map_revives"}))
    meta_no_group = _full_meta()
    meta_no_group.map_filter_group_id = ""
    with pytest.raises(Trade2ApiError, match="Métadonnées trade2 incomplètes"):
        client.build_price_query(bucket, meta_no_group)

    # Max bounds keys are validated too.
    band = BucketKey(
        tier=15,
        corrupted=True,
        revives_zero=False,
        top_stats=(),
        max_stats=(("pack_size", 40),),
        exclude_bricks=False,
        currency="chaos",
        league=LEAGUE,
        status="band",
    )
    meta_no_pack = _full_meta()
    meta_no_pack.map_filters.pop("pack_size")
    with pytest.raises(Trade2ApiError, match="Métadonnées trade2 incomplètes"):
        client.build_price_query(band, meta_no_pack)

    # Complete metadata still works.
    assert client.build_price_query(bucket, _full_meta())["query"]["filters"]["map_filters"]["filters"]
    site_bucket = BucketKey(
        tier=15,
        corrupted=True,
        revives_zero=False,
        top_stats=(("waystone_drop_chance", 100),),
        exclude_bricks=False,
        currency="any",
        league=LEAGUE,
        status="site",
        rarity="rare",
    )
    # Site branch also fails closed when revives metadata is missing.
    meta_site_no_rev = _full_meta()
    meta_site_no_rev.map_filters.pop("revives")
    with pytest.raises(Trade2ApiError, match="Métadonnées trade2 incomplètes"):
        client.build_price_query(site_bucket, meta_site_no_rev)
    # Complete site metadata produces map_revives and no trade_filters.
    site_payload = client.build_price_query(site_bucket, _full_meta())
    site_filters = site_payload["query"]["filters"]
    assert "trade_filters" not in site_filters
    assert site_filters["map_filters"]["filters"]["map_revives"] == {"min": 1}


def test_build_price_query_legacy_currency_only_for_supported_values(tmp_path: Path) -> None:
    client = Trade2Client(copy.deepcopy(DEFAULT_CONFIG), tmp_path, rate_limiter=NoLimitLimiter())
    for currency in ("any", "", "mirror", "CHAOS "):
        bucket = BucketKey(
            tier=15,
            corrupted=True,
            revives_zero=False,
            top_stats=(),
            exclude_bricks=False,
            currency=currency,
            league=LEAGUE,
        )
        tf = client.build_price_query(bucket, _full_meta())["query"]["filters"]["trade_filters"]["filters"]
        if currency.strip().lower() == "chaos":
            assert tf["price"] == {"option": "chaos"}
        else:
            assert "price" not in tf
        assert tf["collapse"] == {"option": "true"}


# ---------------------------------------------------------------------------
# 2. Metadata cache validation / no poisoning
# ---------------------------------------------------------------------------


def test_ensure_metadata_rejects_invalid_payload_without_poisoning_cache(tmp_path: Path) -> None:
    state = {"mode": "valid"}

    def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None):
        if state["mode"] == "valid":
            return _make_metadata_http()(method, url, headers, body)
        if url.endswith("/data/leagues"):
            return _json_response({"result": [{"id": LEAGUE}]})
        if url.endswith("/data/filters"):
            return _json_response({"result": []})
        if url.endswith("/data/stats"):
            return _json_response({"error": "boom"})
        raise AssertionError(url)

    client = Trade2Client(
        copy.deepcopy(DEFAULT_CONFIG),
        tmp_path,
        rate_limiter=NoLimitLimiter(),
        http_transport=fake_http,
    )
    meta = client.ensure_metadata()
    assert meta.league == LEAGUE
    cache_path = tmp_path / "trade2_metadata_cache.json"
    assert cache_path.exists()
    good_cache = cache_path.read_text(encoding="utf-8")

    # Invalid API payload during forced refresh must keep the previous valid
    # in-memory metadata and must not overwrite the disk cache.
    state["mode"] = "invalid"
    refreshed = client.ensure_metadata(force_refresh=True)
    assert refreshed.map_filters["tier"] == "map_tier"
    assert cache_path.read_text(encoding="utf-8") == good_cache

    # A fresh client with no valid memory cache falls back to the valid disk
    # cache (even on invalid refresh/error) instead of poisoning it.
    client2 = Trade2Client(
        copy.deepcopy(DEFAULT_CONFIG),
        tmp_path,
        rate_limiter=NoLimitLimiter(),
        http_transport=fake_http,
    )
    fallback = client2.ensure_metadata(force_refresh=True)
    assert fallback.map_filters["tier"] == "map_tier"
    assert client2.peek_metadata() is not None

    # With no valid cache at all, invalid payload raises a clear error.
    empty_dir = tmp_path / "empty"
    client3 = Trade2Client(
        copy.deepcopy(DEFAULT_CONFIG),
        empty_dir,
        rate_limiter=NoLimitLimiter(),
        http_transport=fake_http,
    )
    with pytest.raises(Trade2ApiError, match="Métadonnées trade2 incomplètes"):
        client3.ensure_metadata()
    assert not (empty_dir / "trade2_metadata_cache.json").exists()

    # A poisoned disk cache is ignored by peek_metadata and not trusted.
    poisoned = tmp_path / "poisoned"
    poisoned.mkdir()
    (poisoned / "trade2_metadata_cache.json").write_text(
        json.dumps({"fetched_at": 1.0, "leagues": [], "filters": [], "stats": []}),
        encoding="utf-8",
    )
    client4 = Trade2Client(copy.deepcopy(DEFAULT_CONFIG), poisoned, rate_limiter=NoLimitLimiter())
    assert client4.peek_metadata() is None


# ---------------------------------------------------------------------------
# 3. Exchange rate robustness
# ---------------------------------------------------------------------------


def test_fetch_exchange_offers_filters_bad_values_and_keeps_stock(tmp_path: Path) -> None:
    result = {
        "a": {
            "listing": {
                "offers": [
                    {
                        "item": {"currency": "divine", "amount": 1, "stock": 100},
                        "exchange": {"currency": "chaos", "amount": 24},
                    },
                    {
                        "item": {"currency": "divine", "amount": 1, "stock": 0},
                        "exchange": {"currency": "chaos", "amount": 999},
                    },
                    {
                        "item": {"currency": "divine", "amount": 1, "stock": -5},
                        "exchange": {"currency": "chaos", "amount": 1},
                    },
                    {
                        "item": {"currency": "divine", "amount": 1, "stock": 50},
                        "exchange": {"currency": "chaos", "amount": float("nan")},
                    },
                    {
                        "item": {"currency": "exalted", "amount": 1, "stock": 50},
                        "exchange": {"currency": "chaos", "amount": 5},
                    },
                    {
                        "item": {"currency": "divine", "amount": 1, "stock": 75},
                        "exchange": {"currency": "chaos", "amount": 25},
                    },
                ]
            }
        }
    }

    def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None):
        assert "/exchange/poe2/" in url
        return _json_response({"result": result})

    client = Trade2Client(
        copy.deepcopy(DEFAULT_CONFIG),
        tmp_path,
        rate_limiter=NoLimitLimiter(),
        http_transport=fake_http,
    )
    offers = client._fetch_exchange_offers("chaos", "divine", LEAGUE)
    assert len(offers) == 2
    assert offers[0][0] == pytest.approx(24.0)
    assert offers[0][3] == pytest.approx(100.0)
    assert offers[1][0] == pytest.approx(25.0)
    assert offers[1][3] == pytest.approx(75.0)


def _exchange_transport(offers_by_pair: dict[tuple[str, str], list[dict[str, Any]]]):
    def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None):
        payload = json.loads((body or b"{}").decode("utf-8"))
        have = payload["query"]["have"][0]
        want = payload["query"]["want"][0]
        offers = offers_by_pair.get((have, want), [])
        result = {
            f"k{i}": {"listing": {"offers": [offer]}} for i, offer in enumerate(offers)
        }
        return _json_response({"result": result})

    return fake_http


def test_divine_rate_ignores_troll_extremes_and_zero_stock(tmp_path: Path) -> None:
    asks = [
        # troll very low with huge stock
        {
            "item": {"currency": "divine", "amount": 1, "stock": 100},
            "exchange": {"currency": "chaos", "amount": 0.01},
        },
        # zero stock extreme must be ignored
        {
            "item": {"currency": "divine", "amount": 1, "stock": 0},
            "exchange": {"currency": "chaos", "amount": 10000},
        },
        {
            "item": {"currency": "divine", "amount": 1, "stock": 100},
            "exchange": {"currency": "chaos", "amount": 24},
        },
        {
            "item": {"currency": "divine", "amount": 1, "stock": 100},
            "exchange": {"currency": "chaos", "amount": 25},
        },
    ]
    bids = [
        {
            "item": {"currency": "chaos", "amount": 200, "stock": 100},
            "exchange": {"currency": "divine", "amount": 10},
        },
        {
            "item": {"currency": "chaos", "amount": 1, "stock": 0},
            "exchange": {"currency": "divine", "amount": 1},
        },
    ]
    client = Trade2Client(
        copy.deepcopy(DEFAULT_CONFIG),
        tmp_path,
        rate_limiter=NoLimitLimiter(),
        http_transport=_exchange_transport({("chaos", "divine"): asks, ("divine", "chaos"): bids}),
    )
    rate = client._fetch_divine_chaos_rate(LEAGUE)
    assert rate == pytest.approx(22.0)
    assert rate != pytest.approx(0.01)


def test_divine_rate_raises_when_no_valid_offers(tmp_path: Path) -> None:
    client = Trade2Client(
        copy.deepcopy(DEFAULT_CONFIG),
        tmp_path,
        rate_limiter=NoLimitLimiter(),
        http_transport=_exchange_transport({}),
    )
    with pytest.raises(Trade2ApiError):
        client._fetch_divine_chaos_rate(LEAGUE)


def test_exalted_rate_ignores_troll_high_and_low_and_zero_stock(tmp_path: Path) -> None:
    offers = [
        # 1 exalted per chaos troll low, huge stock
        {
            "item": {"currency": "chaos", "amount": 1, "stock": 1000},
            "exchange": {"currency": "exalted", "amount": 0.01},
        },
        # troll high
        {
            "item": {"currency": "chaos", "amount": 1, "stock": 1000},
            "exchange": {"currency": "exalted", "amount": 1000},
        },
        # zero stock ignored
        {
            "item": {"currency": "chaos", "amount": 1, "stock": 0},
            "exchange": {"currency": "exalted", "amount": 1},
        },
        {
            "item": {"currency": "chaos", "amount": 1, "stock": 200},
            "exchange": {"currency": "exalted", "amount": 17},
        },
        {
            "item": {"currency": "chaos", "amount": 1, "stock": 200},
            "exchange": {"currency": "exalted", "amount": 18},
        },
        {
            "item": {"currency": "chaos", "amount": 1, "stock": 200},
            "exchange": {"currency": "exalted", "amount": 19},
        },
    ]
    client = Trade2Client(
        copy.deepcopy(DEFAULT_CONFIG),
        tmp_path,
        rate_limiter=NoLimitLimiter(),
        http_transport=_exchange_transport({("exalted", "chaos"): offers}),
    )
    rate = client._fetch_exalted_chaos_rate(LEAGUE)
    assert rate == pytest.approx(1.0 / 17.0)


# ---------------------------------------------------------------------------
# 4. Stale flag stable after partial refresh failure
# ---------------------------------------------------------------------------


def test_partial_refresh_stale_is_stable_across_accessors(tmp_path: Path) -> None:
    def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None):
        if "/exchange/poe2/" in url:
            payload = json.loads((body or b"{}").decode("utf-8"))
            have = payload["query"]["have"][0]
            want = payload["query"]["want"][0]
            if (have, want) == ("chaos", "divine"):
                return _json_response(
                    {
                        "result": {
                            "k": {
                                "listing": {
                                    "offers": [
                                        {
                                            "item": {"currency": "divine", "amount": 1, "stock": 100},
                                            "exchange": {"currency": "chaos", "amount": 24},
                                        }
                                    ]
                                }
                            }
                        }
                    }
                )
            if (have, want) == ("divine", "chaos"):
                return _json_response(
                    {
                        "result": {
                            "k": {
                                "listing": {
                                    "offers": [
                                        {
                                            "item": {"currency": "chaos", "amount": 200, "stock": 100},
                                            "exchange": {"currency": "divine", "amount": 10},
                                        }
                                    ]
                                }
                            }
                        }
                    }
                )
            raise Trade2ApiError("exalted exchange unavailable")
        raise AssertionError(url)

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["divine_to_chaos_ratio"] = 22.3
    cfg["exalted_to_chaos_ratio"] = 0.0556
    client = Trade2Client(cfg, tmp_path, rate_limiter=NoLimitLimiter(), http_transport=fake_http)
    rates = client.get_currency_rates(LEAGUE)
    assert rates.stale is True
    assert rates.divine_to_chaos == pytest.approx(22.0)
    assert rates.exalted_to_chaos == pytest.approx(0.0556)
    assert rates.divine_fetched_at > 0
    assert rates.exalted_fetched_at == 0.0

    current = client.current_currency_rates(LEAGUE)
    assert current.stale is True
    assert client.peek_currency_rates(LEAGUE).stale is True
    assert client.get_currency_rates(LEAGUE).stale is True
    assert client._rates_backoff_until[(LEAGUE, "exalted")] > 0


# ---------------------------------------------------------------------------
# 5. Models / conversions / formatting
# ---------------------------------------------------------------------------


def test_format_amount_never_crosses_tier_boundaries() -> None:
    expected = {
        0.95: "0.9",
        0.96: "0.96",
        1.0: "1",
        10.0: "10",
        10.04: "10.04",
        19.96: "19.96",
        20.0: "20",
    }
    for value, text in expected.items():
        assert format_amount(value) == text
    assert format_amount(0.96) != "1"
    assert format_amount(10.04) != "10"
    assert format_amount(19.96) != "20"


def test_convert_currency_amount_defaults_and_non_finite_validation() -> None:
    assert convert_currency_amount(1.0, "divine", "chaos") == pytest.approx(22.3)
    assert convert_currency_amount(1.0, "exalted", "chaos") == pytest.approx(0.0556)
    assert convert_currency_amount(float("nan"), "chaos", "divine") is None
    assert convert_currency_amount(float("inf"), "chaos", "divine") is None
    assert convert_currency_amount(1.0, "divine", "chaos", divine_to_chaos=float("nan")) is None
    assert convert_currency_amount(1.0, "divine", "chaos", divine_to_chaos=0.0) is None
    assert convert_currency_amount(1.0, "chaos", "exalted", exalted_to_chaos=-1.0) is None
    assert convert_currency_amount(1.0, "unknown", "chaos") is None


def test_display_price_uses_config_consistent_fallback_rates() -> None:
    item = WaystoneItem(
        name="X",
        base_type="Waystone (Tier 15)",
        tier=15,
        corrupted=True,
        revives=0,
        stats=WaystoneStats(),
    )
    est = PriceEstimate(
        item=item,
        price_tier=PriceTier.GOLD,
        currency="divine",
        quick_sell=None,
        market_price=1.0,
        distinct_sellers=3,
    )
    assert est.display_price("chaos") == "22.3c"
    chaos_est = PriceEstimate(
        item=item,
        price_tier=PriceTier.BLUE,
        currency="chaos",
        quick_sell=None,
        market_price=22.3,
        distinct_sellers=3,
    )
    assert chaos_est.display_price("divine") == "1d"


def test_short_summary_handles_negative_stats() -> None:
    stats = WaystoneStats(
        monster_effectiveness=-5,
        item_rarity=10,
        monster_rarity=-2,
        pack_size=0,
        waystone_drop_chance=25,
    )
    summary = stats.short_summary()
    assert "Eff -5%" in summary
    assert "+-5%" not in summary
    assert "IIR +10%" in summary
    assert "MRar -2%" in summary
    assert "Drop +25%" in summary


def test_to_summary_dict_includes_live_metadata_fields() -> None:
    item = WaystoneItem(
        name="X",
        base_type="Waystone (Tier 15)",
        tier=15,
        corrupted=True,
        revives=0,
        stats=WaystoneStats(),
    )
    live = ComparableListing(
        listing_id="l1",
        account_name="Seller#1",
        price_amount=2.0,
        price_currency="chaos",
        indexed="now",
        tier=15,
        revives=0,
        stats=WaystoneStats(),
        has_major_brick=False,
    )
    est = PriceEstimate(
        item=item,
        price_tier=PriceTier.BLUE,
        currency="chaos",
        quick_sell=None,
        market_price=2.0,
        distinct_sellers=2,
        total_matches=42,
        price_bound="lower",
        live_results=[live],
    )
    summary = est.to_summary_dict()
    assert summary["total_matches"] == 42
    assert summary["price_bound"] == "lower"
    assert summary["live_results_count"] == 1
    assert summary["live_results_preview"][0]["listing_id"] == "l1"


# ---------------------------------------------------------------------------
# 6. Parser tier extraction / refusal of tier 0
# ---------------------------------------------------------------------------


def test_parser_extracts_tier_tolerantly_and_refuses_zero_tier() -> None:
    clipboard = """Item Class: Waystones
Rarity: Rare
Mystery
Waystone ( Tier : 15 )
--------
Map Tier: 15
Revives Available: 0
Item Rarity: + 45% (augmented)
--------
"""
    ws = parse_waystone_clipboard(clipboard)
    assert ws is not None
    assert ws.tier == 15
    assert ws.stats.item_rarity == 45

    no_tier_clipboard = """Item Class: Waystones
Rarity: Rare
Mystery
Waystone
--------
Revives Available: 0
Item Rarity: +45% (augmented)
--------
"""
    assert parse_waystone_clipboard(no_tier_clipboard) is None

    entry = {
        "id": "l1",
        "item": {
            "baseType": "Waystone",
            "properties": [{"name": "mAp   TiEr", "values": [["16", 0]]}],
        },
    }
    parsed = parse_trade_fetch_entry(entry)
    assert parsed is not None and parsed.tier == 16

    type_line_entry = {
        "id": "l2",
        "item": {"baseType": "Waystone", "typeLine": "Waystone (Tier: 14)"},
    }
    parsed2 = parse_trade_fetch_entry(type_line_entry)
    assert parsed2 is not None and parsed2.tier == 14

    missing_tier = {"id": "l3", "item": {"baseType": "Waystone", "properties": []}}
    assert parse_trade_fetch_entry(missing_tier) is None


# ---------------------------------------------------------------------------
# 7. Parser robustness: numbers, corrupted, groups, item id, filters
# ---------------------------------------------------------------------------


def test_parser_numeric_robustness_and_mod_groups() -> None:
    bricks, values = detect_mods_and_bricks(
        [
            "\u2212 8% maximum Player Resistances",
            "Players have 40% less Recovery Rate of Life and Energy Shield",
            "Monster have +45% increased Elemental Ailment Application",
        ]
    )
    assert "max_res" in bricks and "less_recovery" in bricks
    assert values["max_res"] == pytest.approx(-8.0)
    assert values["elemental_ailment_application"] == pytest.approx(45.0)

    entry = {
        "id": "listing-1",
        "item": {
            "id": "item-1",
            "baseType": "Waystone (Tier 15)",
            "corrupted": "false",
            "rarity": "Rare",
            "properties": [
                {"name": "Waystone Drop Chance", "values": [["40(30-50)", 1]]},
                {"name": "Item Rarity", "values": [["\u2212 12%", 1]]},
            ],
            "explicitMods": ["+10% Pack Size"],
            "fracturedMods": ["+10% Pack Size"],  # duplicate must be deduped
            "implicitMods": ["Players are periodically Cursed with Temporal Chains"],
            "craftedMods": ["\u2212 8% maximum Player Resistances"],
            "runeMods": ["Monster Damage Penetrates 25% Elemental Resistances"],
        },
    }
    ws = parse_trade_fetch_entry(entry)
    assert ws is not None
    assert ws.corrupted is False
    assert ws.item_id == "item-1"
    assert ws.stats.waystone_drop_chance == 40
    assert ws.stats.item_rarity == -12
    assert len(ws.explicit_mods) == len(set(ws.explicit_mods))
    assert set(ws.brick_mods) >= {"temp_chains", "max_res", "ele_pen"}

    for truthy in ("true", "1", True, 1):
        parsed = parse_trade_fetch_entry(
            {
                "id": "c",
                "item": {
                    "baseType": "Waystone (Tier 15)",
                    "corrupted": truthy,
                },
            }
        )
        assert parsed is not None and parsed.corrupted is True
    for falsy in ("false", "0", False, 0):
        parsed = parse_trade_fetch_entry(
            {
                "id": "c",
                "item": {
                    "baseType": "Waystone (Tier 15)",
                    "corrupted": falsy,
                },
            }
        )
        assert parsed is not None and parsed.corrupted is False


def test_resolve_map_filters_keeps_official_ids_and_ignores_bad_labels() -> None:
    payload = [
        {
            "id": "map_filters",
            "title": "Endgame Filters",
            "filters": [
                {"id": "map_tier", "text": "Waystone Tier"},
                {"id": "map_revives", "text": "  Waystone   Revives "},
                {"id": "map_iir", "text": "Waystone IIR"},
                {"id": "map_packsize", "text": "Waystone Packsize"},
                {"id": "map_rare_monsters", "text": "Monster Rarity"},
                {"id": "map_magic_monsters", "text": "Monster Effectiveness"},
                {"id": "map_bonus", "text": "Waystone Drop Chance"},
                {"id": "bad", "text": "Totally Wrong Label"},
            ],
        }
    ]
    gid, filters = resolve_map_filters(payload)
    assert gid == "map_filters"
    assert filters == {
        "tier": "map_tier",
        "revives": "map_revives",
        "item_rarity": "map_iir",
        "pack_size": "map_packsize",
        "monster_rarity": "map_rare_monsters",
        "monster_effectiveness": "map_magic_monsters",
        "waystone_drop_chance": "map_bonus",
    }


# ---------------------------------------------------------------------------
# 8. Network / HTTP / stash scan robustness
# ---------------------------------------------------------------------------


def test_request_json_502_marks_route_failed_and_tries_other_route(tmp_path: Path) -> None:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["multi_ip_enabled"] = True
    cfg["egress_routes"] = [
        {"id": "bad", "proxy": "http://127.0.0.1:1", "priority": 1},
        {"id": "good", "proxy": "http://127.0.0.1:2", "priority": 2},
    ]
    cfg["global_min_spacing_seconds"] = 0
    pool = build_egress_pool(cfg, tmp_path)
    seen: list[str | None] = []
    client_ref: list[Trade2Client] = []

    def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None):
        route = client_ref[0].last_route_id
        seen.append(route)
        if route == "bad":
            return 502, {}, b"bad gateway"
        return _json_response({"result": [{"id": LEAGUE}]})

    client = Trade2Client(cfg, tmp_path, rate_limiter=pool, http_transport=fake_http)
    client_ref.append(client)
    data = client._request_json(
        "GET", f"{TRADE2_API_BASE}/data/leagues", policy="data"
    )
    assert data == {"result": [{"id": LEAGUE}]}
    assert seen[0] == "bad" and "good" in seen


def test_request_json_429_does_not_retry_blocked_rotating_route_immediately(
    tmp_path: Path,
) -> None:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["multi_ip_enabled"] = True
    cfg["egress_routes"] = [
        {
            "id": "rot",
            "proxy": "http://u-session-{session}:p@127.0.0.1:1",
            "priority": 1,
            "rotate_on_429": True,
        },
        {"id": "other", "proxy": "http://127.0.0.1:2", "priority": 2},
    ]
    cfg["global_min_spacing_seconds"] = 0
    pool = build_egress_pool(cfg, tmp_path)
    seen: list[str | None] = []
    client_ref: list[Trade2Client] = []

    def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None):
        route = client_ref[0].last_route_id
        seen.append(route)
        if route == "rot":
            return 429, {"Retry-After": "60"}, b"{}"
        return _json_response({"ok": True})

    client = Trade2Client(cfg, tmp_path, rate_limiter=pool, http_transport=fake_http)
    client_ref.append(client)
    data = client._request_json("GET", f"{TRADE2_API_BASE}/data/leagues", policy="data")
    assert data == {"ok": True}
    # The rotating route must not be retried immediately while Retry-After is active.
    assert seen == ["rot", "other"]
    assert pool.limiter_for("rot").get_blocked_remaining("data") > 0


def test_request_json_429_single_rotating_route_raises_without_immediate_retry(
    tmp_path: Path,
) -> None:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["multi_ip_enabled"] = True
    cfg["egress_routes"] = [
        {
            "id": "rot",
            "proxy": "http://u-session-{session}:p@127.0.0.1:1",
            "priority": 1,
            "rotate_on_429": True,
        }
    ]
    cfg["global_min_spacing_seconds"] = 0
    pool = build_egress_pool(cfg, tmp_path)
    calls: list[str | None] = []
    client_ref: list[Trade2Client] = []

    def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None):
        calls.append(client_ref[0].last_route_id)
        return 429, {"Retry-After": "60"}, b"{}"

    client = Trade2Client(cfg, tmp_path, rate_limiter=pool, http_transport=fake_http)
    client_ref.append(client)
    with pytest.raises(Trade2ApiError):
        client._request_json("GET", f"{TRADE2_API_BASE}/data/leagues", policy="data")
    assert calls == ["rot"]


def test_default_transport_handles_gzip_header_case_insensitively(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import urllib.request

    raw = json.dumps({"result": []}).encode("utf-8")
    compressed = gzip.compress(raw)

    class FakeResponse:
        status = 200
        headers = {"CONTENT-ENCODING": "GZip"}

        def read(self) -> bytes:
            return compressed

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=20: FakeResponse())
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["global_min_spacing_seconds"] = 0
    client = Trade2Client(cfg, tmp_path, rate_limiter=NoLimitLimiter())
    status, headers, body = client._default_http_transport(
        "GET", "https://example.invalid", {}, None
    )
    assert status == 200
    assert body == raw


def test_live_search_response_validation_and_seller_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["auto_currency_rates"] = False
    cfg["account_name"] = "Me#1"
    client = Trade2Client(cfg, tmp_path, rate_limiter=NoLimitLimiter())
    client.metadata = _full_meta()
    bucket = BucketKey(
        tier=15,
        corrupted=True,
        revives_zero=False,
        top_stats=(),
        exclude_bricks=False,
        currency="chaos",
        league=LEAGUE,
    )

    def fake_request(method: str, url: str, policy: str, payload=None, pinned_route=None, max_wait_seconds=45.0):
        if "/search/poe2/" in url:
            return {"id": "q1", "total": "not-int", "result": ["l1", "l2"]}
        if "/fetch/" in url:
            return {
                "result": [
                    _entry("l1", account=None),
                    _entry("l2", account=None),
                    _entry("l3", account="Me#1"),
                ]
            }
        return {"result": []}

    monkeypatch.setattr(client, "_request_json", fake_request)
    comps, _url, total = client.search_price_comparables(bucket)
    assert total == 2  # fallback len(result) when total not convertible
    assert len(comps) == 2  # own listing excluded
    names = {c.account_name for c in comps}
    assert names == {"unknown-l1", "unknown-l2"}

    # Error payload and string result are rejected clearly.
    for bad_search in (
        {"error": "invalid query"},
        {"id": "q1", "result": "abc"},
        "not-a-dict",
    ):
        def bad_request(method: str, url: str, policy: str, payload=None, pinned_route=None, max_wait_seconds=45.0, _resp=bad_search):
            if "/search/poe2/" in url:
                return _resp
            return {"result": []}

        monkeypatch.setattr(client, "_request_json", bad_request)
        with pytest.raises(Trade2ApiError):
            client.search_price_comparables(bucket)


def _cfg_multi_ip(tmp_path: Path) -> tuple[dict[str, Any], Any]:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["multi_ip_enabled"] = True
    cfg["egress_routes"] = [
        {"id": "r1", "proxy": "http://127.0.0.1:1", "priority": 1, "dedicated": True},
        {"id": "r2", "proxy": "http://127.0.0.1:2", "priority": 1, "dedicated": True},
    ]
    cfg["global_min_spacing_seconds"] = 0
    cfg["auto_currency_rates"] = False
    pool = build_egress_pool(cfg, tmp_path / "routes")
    return cfg, pool


def test_collect_stash_leaves_keeps_partial_results_and_propagates_context(
    tmp_path: Path,
) -> None:
    cfg, pool = _cfg_multi_ip(tmp_path)
    client = Trade2Client(cfg, tmp_path / "client", rate_limiter=pool, http_transport=_make_metadata_http())
    observed_restricted: list[Any] = []

    def fake_request(
        method: str,
        url: str,
        policy: str,
        payload=None,
        pinned_route=None,
        max_wait_seconds=45.0,
    ):
        observed_restricted.append(client._allowed_routes_var.get())
        conds = (payload or {}).get("query", {}).get("filters", {}).get("map_filters", {}).get("filters", {})
        tier = conds.get("map_tier", {})
        if not tier:
            return {"id": "qroot", "total": 60, "result": [f"id{i}" for i in range(50)]}
        if tier.get("max") == 10:
            return {"id": "qgood", "total": 2, "result": ["a", "b"]}
        raise Trade2ApiError("segment failed")

    client._request_json = fake_request  # type: ignore[method-assign]
    messages: list[str] = []
    with client.restrict_egress_routes(["r1"]):
        leaves, _total, truncated = client._collect_stash_search_leaves(
            {"query": {"filters": {}}},
            _full_meta(),
            LEAGUE,
            max_items=1000,
            on_progress=messages.append,
        )
    assert leaves and leaves[0][1] == ["a", "b"]
    assert truncated is True
    assert any("segment" in msg for msg in messages)
    assert observed_restricted and all(
        value == frozenset({"r1"}) for value in observed_restricted
    )


def test_collect_stash_leaves_max_items_pending_has_no_api_truncation(
    tmp_path: Path,
) -> None:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["auto_currency_rates"] = False
    client = Trade2Client(cfg, tmp_path / "client", rate_limiter=NoLimitLimiter(), http_transport=_make_metadata_http())

    def fake_request(
        method: str,
        url: str,
        policy: str,
        payload=None,
        pinned_route=None,
        max_wait_seconds=45.0,
    ):
        conds = (payload or {}).get("query", {}).get("filters", {}).get("map_filters", {}).get("filters", {})
        tier = conds.get("map_tier", {})
        if not tier:
            return {"id": "qroot", "total": 60, "result": [f"id{i}" for i in range(50)]}
        if tier.get("max") == 10:
            return {"id": "qchild", "total": 10, "result": [f"c{i}" for i in range(10)]}
        return {"id": "qother", "total": 20, "result": [f"o{i}" for i in range(20)]}

    client._request_json = fake_request  # type: ignore[method-assign]
    messages: list[str] = []
    leaves, total, truncated = client._collect_stash_search_leaves(
        {"query": {"filters": {}}},
        _full_meta(),
        LEAGUE,
        max_items=10,
        on_progress=messages.append,
    )
    collected = [iid for _qid, ids in leaves for iid in ids]
    assert len(collected) == 10
    assert truncated is False
    assert total == 60
    assert not any("tronqués par l'API search" in msg for msg in messages)


def test_stash_scan_parallel_fetch_failure_keeps_valid_batches(
    tmp_path: Path,
) -> None:
    cfg, pool = _cfg_multi_ip(tmp_path)
    preferred = pool.preferred_routes("fetch")
    fail_route = preferred[0]
    client_ref: list[Trade2Client] = []
    fetch_routes: list[str | None] = []

    def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None):
        if url.endswith("/data/leagues"):
            return _json_response({"result": _full_metadata_payloads()[0]})
        if url.endswith("/data/filters"):
            return _json_response({"result": _full_metadata_payloads()[1]})
        if url.endswith("/data/stats"):
            return _json_response({"result": _full_metadata_payloads()[2]})
        if "/search/poe2/" in url:
            return _json_response({"id": "qs", "total": 12, "result": [f"s{i}" for i in range(12)]})
        if "/fetch/" in url:
            route = client_ref[0].last_route_id
            fetch_routes.append(route)
            batch = url.split("/fetch/", 1)[1].split("?", 1)[0].split(",")
            if route == fail_route:
                raise Trade2ApiError("fetch route down")
            return _json_response(
                {"result": [_entry(iid, account="Exile#1", x=idx) for idx, iid in enumerate(batch)]}
            )
        raise AssertionError(url)

    client = Trade2Client(cfg, tmp_path / "client", rate_limiter=pool, http_transport=fake_http)
    client_ref.append(client)
    messages: list[str] = []
    matched, tabs = client.fetch_stash_waystones(
        "Exile#1", "~price 1 mirror", on_progress=messages.append
    )
    assert matched  # valid batch kept despite the other batch failure
    assert any("échoué" in msg or "segment" in msg for msg in messages)
    assert fetch_routes and fail_route in fetch_routes


def test_scan_stash_rejects_missing_account_and_no_false_limit_warning(
    tmp_path: Path,
) -> None:
    client_ref: list[Trade2Client] = []

    def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None):
        if url.endswith("/data/leagues"):
            return _json_response({"result": _full_metadata_payloads()[0]})
        if url.endswith("/data/filters"):
            return _json_response({"result": _full_metadata_payloads()[1]})
        if url.endswith("/data/stats"):
            return _json_response({"result": _full_metadata_payloads()[2]})
        if "/search/poe2/" in url:
            ids = [f"s{i}" for i in range(20)]
            return _json_response({"id": "qs", "total": 20, "result": ids})
        if "/fetch/" in url:
            batch = url.split("/fetch/", 1)[1].split("?", 1)[0].split(",")
            entries = [_entry(iid, account="Exile#1", x=idx) for idx, iid in enumerate(batch)]
            # Entry without account must be rejected even for the right tab.
            no_acct = _entry("noacct", account=None, x=99)
            entries.append(no_acct)
            return _json_response({"result": entries})
        raise AssertionError(url)

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["global_min_spacing_seconds"] = 0
    cfg["auto_currency_rates"] = False
    client = Trade2Client(cfg, tmp_path, rate_limiter=NoLimitLimiter(), http_transport=fake_http)
    messages: list[str] = []
    matched, _tabs = client.fetch_stash_waystones(
        "Exile#1", "~price 1 mirror", max_items=20, on_progress=messages.append
    )
    assert len(matched) == 20
    assert all(ws.item_id != "item-noacct" for ws in matched)
    assert not any("Limite de 20 items atteinte" in msg for msg in messages)
