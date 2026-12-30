"""Adaptive threshold-based pricing tests (no network).

Synthetic market: prices jump at buyer thresholds (e.g. Drop>=100 costs ~5x
Drop>=95, Drop>=105 is another step). Listings are generated on demand for a
query bucket; broad/rounded floor queries return listings exactly at their
threshold while targeted exact queries use the item's exact stats.
"""

from __future__ import annotations

import copy
import threading
from pathlib import Path
from typing import Callable

import pytest

from waystone_oracle.config import DEFAULT_CONFIG
from waystone_oracle.market_store import MarketStore, near_comparable_tolerance
from waystone_oracle.models import (
    CONFIDENCE_A_CONFIRMER,
    CONFIDENCE_FIABLE,
    CONFIDENCE_PEU_FIABLE,
    BucketKey,
    ComparableListing,
    MonotonicBounds,
    PriceEstimate,
    PriceTier,
    WaystoneItem,
    WaystoneStats,
)
from waystone_oracle.pricing import (
    WaystonePricer,
    build_band_bucket_key,
    build_bucket_key,
    build_exact_bucket_key,
    build_site_bucket_key,
    stat_value_score,
)
from waystone_oracle.rate_limiter import EgressPool, parse_egress_routes

LEAGUE = "Conquerors of Wraeclast"


def _item(
    name: str,
    stats: WaystoneStats,
    *,
    tier: int = 15,
    corrupted: bool = False,
    revives: int | None = 0,
    x: int = 0,
) -> WaystoneItem:
    return WaystoneItem(
        name=name,
        base_type=f"Waystone (Tier {tier})",
        tier=tier,
        corrupted=corrupted,
        revives=revives,
        stats=stats,
        x=x,
        y=0,
    )


def _listing(
    seller: str,
    price: float,
    *,
    eff: int = 0,
    iir: int = 0,
    mrar: int = 0,
    pack: int = 0,
    drop: int = 0,
    tier: int = 15,
) -> ComparableListing:
    return ComparableListing(
        listing_id=f"{seller}-{price}",
        account_name=seller,
        price_amount=float(price),
        price_currency="chaos",
        indexed="2026-12-28T12:00:00Z",
        tier=tier,
        revives=0,
        stats=WaystoneStats(
            monster_effectiveness=eff,
            item_rarity=iir,
            monster_rarity=mrar,
            pack_size=pack,
            waystone_drop_chance=drop,
        ),
        has_major_brick=False,
        price_chaos=float(price),
    )


class SynthTradeClient:
    """Deterministic fake trade client driven by a per-bucket listing plan.

    ``plan(bucket)`` returns a list of (drop_value, price_chaos) pairs repeated
    yields one listing per tuple; sellers are made distinct automatically.
    """

    metadata = None

    def __init__(
        self,
        plan: Callable[[BucketKey], list[tuple]],
    ) -> None:
        self.plan = plan
        self.calls: list[BucketKey] = []
        self._call_seq = 0

    def search_price_comparables(self, bucket: BucketKey, pinned_route: str | None = None):
        self.calls.append(bucket)
        self._call_seq += 1
        thresholds = dict(bucket.top_stats)
        min_drop = int(thresholds.get("waystone_drop_chance", 0))
        min_eff = int(thresholds.get("monster_effectiveness", 0))
        min_iir = int(thresholds.get("item_rarity", 0))
        min_mrar = int(thresholds.get("monster_rarity", 0))
        min_pack = int(thresholds.get("pack_size", 0))

        listings: list[ComparableListing] = []
        for idx, entry in enumerate(self.plan(bucket)):
            if len(entry) >= 3:
                drop, price, seller = entry[0], float(entry[1]), str(entry[2])
            else:
                drop, price = entry[0], float(entry[1])
                seller = f"SynthSeller-{int(drop)}-{idx}-{self._call_seq % 97}"
            listing_drop = max(int(drop), min_drop)
            listings.append(
                ComparableListing(
                    listing_id=f"{seller}-{idx}-{listing_drop}-{price}",
                    account_name=seller,
                    price_amount=float(price),
                    price_currency="chaos",
                    indexed="2026-12-28T12:00:00Z",
                    tier=bucket.tier,
                    revives=0 if bucket.revives_zero else 3,
                    stats=WaystoneStats(
                        monster_effectiveness=min_eff,
                        item_rarity=min_iir,
                        monster_rarity=min_mrar,
                        pack_size=min_pack,
                        waystone_drop_chance=listing_drop,
                    ),
                    has_major_brick=False,
                    price_chaos=float(price),
                )
            )
        total = len(listings)
        return listings, f"https://example.test/{bucket.to_str()}", total


class MapTradeClient:
    """Deterministic fake client returning explicit listings per bucket."""

    metadata = None

    def __init__(self, responder: Callable[[BucketKey], list[ComparableListing]]) -> None:
        self.responder = responder
        self.calls: list[BucketKey] = []

    def search_price_comparables(
        self, bucket: BucketKey, pinned_route: str | None = None
    ) -> tuple[list[ComparableListing], str, int]:
        self.calls.append(bucket)
        listings = self.responder(bucket)
        return (
            listings,
            f"https://example.test/{bucket.to_str()}",
            len(listings),
        )


def _listings_with_stats(
    prefix: str,
    price: float,
    stats: WaystoneStats,
    n: int = 5,
    *,
    tier: int = 15,
    revives: int | None = 0,
    currency: str = "chaos",
    price_amount: float | None = None,
) -> list[ComparableListing]:
    out: list[ComparableListing] = []
    for i in range(n):
        seller = f"{prefix}{i}"
        out.append(
            ComparableListing(
                listing_id=f"{seller}-{price}-{i}",
                account_name=seller,
                price_amount=float(price if price_amount is None else price_amount),
                price_currency=currency,
                indexed="2026-12-28T12:00:00Z",
                tier=tier,
                revives=revives,
                stats=stats,
                has_major_brick=False,
                price_chaos=float(price) if currency == "chaos" else None,
            )
        )
    return out


def _threshold_price(drop: int) -> float:
    """Synthetic market with jumps at Drop thresholds 100 and 107."""
    if drop >= 107:
        return 125.0
    if drop >= 100:
        return 15.0
    if drop >= 95:
        return 5.0
    return 2.0


def _plan_exact_threshold(sellers: int = 5) -> Callable[[BucketKey], list[tuple[int, float]]]:
    """Return listings exactly at the queried Drop threshold (rounded or exact)."""

    def plan(bucket: BucketKey) -> list[tuple[int, float]]:
        thresholds = dict(bucket.top_stats)
        drop = int(thresholds.get("waystone_drop_chance", 0))
        return [(drop, _threshold_price(drop)) for _ in range(sellers)]

    return plan


def _make_pricer(
    tmp_path: Path,
    client: SynthTradeClient,
    name: str = "market.db",
    **config_overrides,
):
    now = [10000.0]
    store = MarketStore(tmp_path / name, clock=lambda: now[0])
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["league"] = LEAGUE
    cfg.update(config_overrides)
    pricer = WaystonePricer(cfg, client, store, clock=lambda: now[0])
    return pricer, store, now


def test_exact_bucket_uses_actual_stats_and_comparable_status() -> None:
    item = _item(
        "Exact",
        WaystoneStats(
            monster_effectiveness=42,
            item_rarity=17,
            monster_rarity=23,
            pack_size=7,
            waystone_drop_chance=103,
        ),
    )
    broad = build_bucket_key(item, DEFAULT_CONFIG["thresholds"], "chaos", LEAGUE)
    exact = build_exact_bucket_key(item, DEFAULT_CONFIG["thresholds"], "chaos", LEAGUE)
    assert dict(broad.top_stats) == {
        "monster_effectiveness": 40,
        "item_rarity": 15,
        "monster_rarity": 20,
        "pack_size": 5,
        "waystone_drop_chance": 100,
    }
    assert broad.status == "securable"
    assert dict(exact.top_stats) == {
        "monster_effectiveness": 42,
        "item_rarity": 17,
        "monster_rarity": 23,
        "pack_size": 7,
        "waystone_drop_chance": 103,
    }
    assert exact.status == "comparable"


def test_comparable_quote_never_used_as_lower_bound(tmp_path: Path) -> None:
    store = MarketStore(tmp_path / "market.db", clock=lambda: 1000.0)
    item = _item("Drop103", WaystoneStats(waystone_drop_chance=103))
    exact = build_exact_bucket_key(item, DEFAULT_CONFIG["thresholds"], "chaos", LEAGUE)
    # A comparable quote with a huge F3 must NOT become a securable lower bound L.
    store.upsert_floor_quote(
        exact, 999.0, 999.0, "chaos", 999.0, 999.0,
        n_sellers=8, total=50, trade_url="u",
    )
    bounds = store.compute_bounds(item, LEAGUE)
    assert bounds.lower_c is None
    assert bounds.lower_widened_c is None
    store.close()


def test_cheap_distinct_items_get_exact_site_queries_never_broad_buckets(tmp_path: Path) -> None:
    client = SynthTradeClient(_plan_exact_threshold(sellers=5))
    pricer, store, _now = _make_pricer(tmp_path, client)

    # 4 cheap maps with distinct exact stats: each gets its own site bucket
    # (no broad rounded-down bucket, no legacy securable/comparable query).
    items = [
        _item(f"Cheap{i}", WaystoneStats(waystone_drop_chance=drop), x=i)
        for i, drop in enumerate((96, 97, 98, 99))
    ]
    ests = pricer.price_batch(items)

    # Highest-stat item (drop 99) gets its exact site query; one query is enough
    # because its fresh listings resolve the nearby cheap items via local kNN.
    assert len(client.calls) == 1
    call = client.calls[0]
    assert call.status == "site"
    assert call.currency == "any"
    assert call.max_stats == ()
    assert call.rarity == "rare"
    assert dict(call.top_stats)["waystone_drop_chance"] == 99
    assert set(dict(call.top_stats)) == {"waystone_drop_chance"}
    assert not any(c.status in ("securable", "comparable", "band") for c in client.calls)

    assert len(ests) == 4
    for est in ests:
        assert est.price_tier == PriceTier.BLUE
        assert est.market_price == pytest.approx(5.0)
        assert est.unverified is False
        assert est.price_bound == ""
        if est.item.name == "Cheap3":
            assert "Vérification live" in est.reason
            assert est.bucket_key is not None
            assert est.bucket_key.status == "site"
            assert len(est.live_results) == 5
        else:
            assert "Comparables proches" in est.reason
            assert est.live_results == []
    store.close()


def test_high_value_distinct_boxes_get_site_queries_and_correct_tiers(tmp_path: Path) -> None:
    stats_green = WaystoneStats(
        monster_effectiveness=45, item_rarity=20, waystone_drop_chance=102
    )
    stats_gold = WaystoneStats(
        monster_effectiveness=45, item_rarity=10, waystone_drop_chance=140
    )
    item_green = _item("Jump102", stats_green, x=0)
    item_gold = _item("Jump140", stats_gold, x=1)
    bk_green = build_site_bucket_key(item_green, DEFAULT_CONFIG["thresholds"], LEAGUE)
    bk_gold = build_site_bucket_key(item_gold, DEFAULT_CONFIG["thresholds"], LEAGUE)
    plans = {
        bk_green.to_str(): _listings_with_stats("GreenS", 15.0, stats_green),
        bk_gold.to_str(): _listings_with_stats("GoldS", 125.0, stats_gold),
    }
    client = MapTradeClient(lambda bucket: plans[bucket.to_str()])
    pricer, store, _now = _make_pricer(tmp_path, client, divine_to_chaos_ratio=10000.0)

    ests = {e.item.name: e for e in pricer.price_batch([item_green, item_gold])}

    assert len(client.calls) == 2
    assert all(c.status == "site" for c in client.calls)
    assert all(c.currency == "any" for c in client.calls)
    assert all(c.max_stats == () for c in client.calls)
    # Site bucket carries ALL positive header stats as exact minimums,
    # sorted alphabetically (no top-2 selection nor relaxed broad query).
    assert dict(bk_green.top_stats) == {
        "item_rarity": 20,
        "monster_effectiveness": 45,
        "waystone_drop_chance": 102,
    }
    assert list(dict(bk_green.top_stats)) == sorted(
        ["item_rarity", "monster_effectiveness", "waystone_drop_chance"]
    )
    assert dict(bk_gold.top_stats) == {
        "item_rarity": 10,
        "monster_effectiveness": 45,
        "waystone_drop_chance": 140,
    }
    assert list(dict(bk_gold.top_stats)) == sorted(
        ["item_rarity", "monster_effectiveness", "waystone_drop_chance"]
    )
    assert {c.to_str() for c in client.calls} == {bk_green.to_str(), bk_gold.to_str()}

    est_green = ests["Jump102"]
    assert est_green.price_tier == PriceTier.GREEN
    assert est_green.market_price == pytest.approx(15.0)
    assert est_green.unverified is False
    assert "Vérification live" in est_green.reason
    assert "comparables proches" in est_green.reason
    assert est_green.price_bound == ""

    est_gold = ests["Jump140"]
    assert est_gold.price_tier == PriceTier.GOLD
    assert est_gold.market_price == pytest.approx(125.0)
    assert est_gold.market_price >= 20.0
    assert est_gold.unverified is False
    assert "Vérification live" in est_gold.reason
    assert "comparables proches" in est_gold.reason
    assert est_gold.price_bound == ""

    # Targeted site quotes live in status='site', raw_currency='any', and NEVER
    # leak as a monotonic L.
    row = store.get_exact_quote(bk_green, max_age_sec=3600.0)
    assert row is not None and row.status == "site" and row.raw_currency == "any"
    bounds = store.compute_bounds(item_green, LEAGUE)
    assert bounds.lower_c is None
    assert bounds.lower_widened_c is None
    store.close()


def test_other_items_are_priced_locally_from_enriched_site_listings(tmp_path: Path) -> None:
    live_stats = WaystoneStats(
        monster_effectiveness=45,
        item_rarity=20,
        monster_rarity=10,
        pack_size=10,
        waystone_drop_chance=102,
    )
    local_stats = WaystoneStats(
        monster_effectiveness=45,
        item_rarity=20,
        monster_rarity=10,
        pack_size=10,
        waystone_drop_chance=101,
    )
    direct_item = _item("Direct", live_stats, x=0)
    other_item = _item("Other", local_stats, x=1)
    direct_bk = build_site_bucket_key(direct_item, DEFAULT_CONFIG["thresholds"], LEAGUE)
    other_bk = build_site_bucket_key(other_item, DEFAULT_CONFIG["thresholds"], LEAGUE)
    assert direct_bk.to_str() != other_bk.to_str()
    raw = _listings_with_stats("LiveS", 15.0, live_stats, n=5)
    client = MapTradeClient(lambda bucket: raw if bucket.to_str() == direct_bk.to_str() else [])
    pricer, store, _now = _make_pricer(tmp_path, client)

    est, needs = pricer.evaluate_local(other_item, LEAGUE)
    assert needs is True  # no local data yet

    # Budget 1: only the higher stat-score item is queried live; the other is
    # resolved locally from the freshly ingested site listings (zero extra API).
    ests = {e.item.name: e for e in pricer.price_batch([direct_item, other_item], max_searches=1)}
    assert len(client.calls) == 1
    call = client.calls[0]
    assert call.status == "site"
    assert call.currency == "any"
    assert call.to_str() == direct_bk.to_str()

    direct_est = ests["Direct"]
    assert "Vérification live" in direct_est.reason
    assert direct_est.unverified is False
    assert [l.listing_id for l in direct_est.live_results] == [l.listing_id for l in raw]
    assert direct_est.total_matches == 5
    assert direct_est.market_price == pytest.approx(15.0)

    other_est = ests["Other"]
    assert "Comparables proches" in other_est.reason
    assert other_est.unverified is False
    assert other_est.live_results == []
    assert other_est.total_matches is None
    assert other_est.market_price == pytest.approx(15.0)
    store.close()


def test_identical_boxes_share_one_site_query_and_cache_prevents_requery(tmp_path: Path) -> None:
    stats = WaystoneStats(
        monster_effectiveness=57,
        item_rarity=25,
        monster_rarity=0,
        pack_size=17,
        waystone_drop_chance=120,
    )
    item = _item("Twin", stats)
    site_bk = build_site_bucket_key(item, DEFAULT_CONFIG["thresholds"], LEAGUE)
    client = MapTradeClient(
        lambda bucket: _listings_with_stats("TwinS", 25.0, stats, n=5)
        if bucket.to_str() == site_bk.to_str()
        else (_ for _ in ()).throw(AssertionError(bucket.to_str()))
    )
    pricer, store, now = _make_pricer(tmp_path, client, divine_to_chaos_ratio=10000.0)
    items = [_item(f"Twin{i}", stats, x=i) for i in range(6)]

    first = pricer.price_batch(items)
    site_calls = [c for c in client.calls if c.status == "site"]
    # All 6 items share ONE targeted site bucket/search.
    assert len(site_calls) == 1
    assert site_calls[0].to_str() == site_bk.to_str()
    assert len(client.calls) == 1
    assert all(e.price_tier == PriceTier.GOLD for e in first)
    assert all(e.market_price == pytest.approx(25.0) for e in first)

    # Repeat scan within TTL: fresh site quote/listings are reused, no requery.
    calls_before = len(client.calls)
    ests_again = pricer.price_batch(items)
    assert len(client.calls) == calls_before
    assert len(ests_again) == 6

    # Once listings/quotes expire, a new site search is legitimate.
    now[0] += pricer.listing_ttl_sec + 1.0
    pricer.price_batch(items)
    assert len(client.calls) > calls_before
    store.close()


def test_site_search_budget_cap_respected_with_many_distinct_items(tmp_path: Path) -> None:
    specs = [
        WaystoneStats(monster_effectiveness=57, waystone_drop_chance=120),
        WaystoneStats(monster_effectiveness=46, waystone_drop_chance=120),
        WaystoneStats(monster_effectiveness=57, waystone_drop_chance=140),
        WaystoneStats(monster_effectiveness=16, waystone_drop_chance=145),
    ]
    items = [_item(f"M{i}", s, x=i) for i, s in enumerate(specs)]
    plans = {
        build_site_bucket_key(it, DEFAULT_CONFIG["thresholds"], LEAGUE).to_str():
        _listings_with_stats(f"P{i}", 15.0, specs[i])
        for i, it in enumerate(items)
    }
    client = MapTradeClient(lambda bucket: plans[bucket.to_str()])
    pricer, store, _now = _make_pricer(
        tmp_path,
        client,
        max_auto_searches_per_scan=2,
        max_auto_live_per_scan=6,
    )
    ests = pricer.price_batch(items)
    assert len(ests) == 4
    assert len(client.calls) == 2  # hard cap from max_auto_searches_per_scan
    assert all(c.status == "site" for c in client.calls)
    store.close()


def test_far_superior_dominating_listings_are_not_comparables_no_inflated_gold(tmp_path: Path) -> None:
    now = [10000.0]
    store = MarketStore(tmp_path / "market.db", clock=lambda: now[0])
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["league"] = LEAGUE

    class FakeClient:
        metadata = None

    pricer = WaystonePricer(cfg, FakeClient(), store, clock=lambda: now[0])
    item = _item(
        "RegressionRealItem",
        WaystoneStats(
            item_rarity=31,
            pack_size=18,
            monster_rarity=25,
            monster_effectiveness=16,
            waystone_drop_chance=110,
        ),
        corrupted=True,
    )
    assert near_comparable_tolerance(31) == 5
    assert near_comparable_tolerance(110) == 11

    q_floor = BucketKey(
        tier=15, corrupted=True, revives_zero=True, top_stats=(),
        exclude_bricks=False, currency="chaos", league=LEAGUE,
    )
    store.upsert_floor_quote(
        q_floor, 3.0, 3.0, "chaos", 3.0, 3.0,
        n_sellers=8, total=500, trade_url="u",
    )
    # Far-superior maps: dominate all stats but are way above item stats
    # (eff 29 vs 16, rarity 44 vs 31, drop 130-150 vs 110).
    store.upsert_listings(
        LEAGUE, True,
        [
            _listing("Far1", 14.0, eff=29, iir=44, mrar=25, pack=18, drop=130),
            _listing("Far2", 29.0, eff=29, iir=44, mrar=25, pack=18, drop=140),
            _listing("Far3", 30.0, eff=29, iir=44, mrar=25, pack=19, drop=145),
            _listing("Far4", 69.0, eff=29, iir=44, mrar=25, pack=19, drop=150),
        ],
        divine_to_chaos=120.0,
    )
    assert store.get_near_comparable_listings(item, LEAGUE) == []
    far_matches = store.get_nearest_comparable_listings(item, LEAGUE, max_distance=2.0)
    assert all(dist > 1.5 for _lst, dist in far_matches)  # never verified-radius comps
    est, needs = pricer.evaluate_local(item, LEAGUE)
    # No verified near comps: numeric best-effort from the far listings anyway,
    # flagged "Peu fiable" (never UNKNOWN / None), and GOLD only if >= 20c.
    assert est.price_tier != PriceTier.UNKNOWN
    assert est.market_price is not None and est.market_price > 0
    assert est.quick_sell is not None and est.quick_sell > 0
    if est.price_tier == PriceTier.GOLD:
        assert est.market_price >= 20.0
    assert "Comparables proches" not in est.reason
    assert est.reason.startswith("Peu fiable")
    assert "inconnu" not in est.reason.lower()
    assert est.lower_bound_c == pytest.approx(3.0)
    assert est.unverified is True
    assert needs is True
    assert est.display_price("auto") != "?"
    store.close()


def test_near_comparable_listings_use_full_median_and_no_search_inflation(tmp_path: Path) -> None:
    client = SynthTradeClient(lambda _bucket: [])
    pricer, store, _now = _make_pricer(tmp_path, client)
    item = _item(
        "NearComp",
        WaystoneStats(
            monster_effectiveness=30,
            item_rarity=20,
            monster_rarity=10,
            pack_size=10,
            waystone_drop_chance=60,
        ),
    )
    store.upsert_listings(
        LEAGUE, False,
        [
            _listing("N1", 5.0, eff=30, iir=20, mrar=10, pack=10, drop=60),
            _listing("N2", 6.0, eff=35, iir=20, mrar=10, pack=10, drop=60),
            _listing("N3", 7.0, eff=30, iir=25, mrar=12, pack=11, drop=62),
            _listing("N4", 8.0, eff=30, iir=20, mrar=15, pack=15, drop=66),
        ],
        divine_to_chaos=120.0,
    )
    assert len(store.get_near_comparable_listings(item, LEAGUE)) == 4
    ests = pricer.price_batch([item])
    est = ests[0]
    # Weighted median over all 4 kNN sellers (destination=6.0c), BLUE, never GOLD.
    assert est.market_price == pytest.approx(6.0)
    # A quick sale is never advertised above the market price.
    assert est.quick_sell == pytest.approx(6.0)
    assert est.price_tier == PriceTier.BLUE
    assert est.unverified is False
    assert est.price_bound == ""
    assert "Comparables proches (4 vendeurs" in est.reason
    assert client.calls == []  # local kNN estimate: zero searches
    store.close()


def test_wide_bounds_fallback_uses_lower_bound_not_midpoint(tmp_path: Path) -> None:
    client = SynthTradeClient(lambda _bucket: [])
    pricer, store, _now = _make_pricer(tmp_path, client)
    item = _item(
        "WideFallback", WaystoneStats(monster_effectiveness=20), corrupted=True
    )
    q_floor = BucketKey(
        tier=15, corrupted=True, revives_zero=True, top_stats=(),
        exclude_bricks=False, currency="chaos", league=LEAGUE,
    )
    store.upsert_floor_quote(
        q_floor, 1.0, 1.0, "chaos", 1.0, 1.0,
        n_sellers=8, total=500, trade_url="u",
    )
    # Far-superior dominating listings give U=30c (not near-comparable).
    store.upsert_listings(
        LEAGUE, True,
        [
            _listing(f"W{i}", 30.0, eff=40, iir=40, mrar=40, pack=40, drop=120)
            for i in range(3)
        ],
        divine_to_chaos=120.0,
    )
    est, needs = pricer.evaluate_local(item, LEAGUE)
    # The 30c local cluster sits >4x above the 1c floor: rejected as a
    # suspected biased cache and replaced by a prudent Peu fiable fallback
    # near the floor (never the 30c GOLD nor the 15.5c bounds midpoint).
    assert est.price_tier == PriceTier.BLUE
    assert est.price_tier != PriceTier.GOLD
    assert est.confidence_level == CONFIDENCE_PEU_FIABLE
    assert est.market_price == pytest.approx(1.03, abs=0.1)
    assert est.market_price < 2.0
    assert est.lower_bound_c == pytest.approx(1.0)
    assert est.upper_bound_c == pytest.approx(30.0)
    assert est.price_bound == "approx"
    assert est.unverified is True
    assert needs is True
    assert est.reason.startswith("Peu fiable")
    assert "cache comparables biaisé" in est.reason
    assert "inconnu" not in est.reason.lower()
    assert est.display_price("auto") != "?"
    assert est.display_price("auto") != "30c"
    store.close()


def test_far_superior_upper_bound_does_not_trigger_search_or_tier(tmp_path: Path) -> None:
    client = SynthTradeClient(lambda _bucket: [])
    pricer, store, _now = _make_pricer(tmp_path, client)
    item = _item(
        "CheapWithInflatedU",
        WaystoneStats(
            item_rarity=10,
            pack_size=5,
            monster_rarity=0,
            monster_effectiveness=5,
            waystone_drop_chance=10,
        ),
        corrupted=False,
    )
    broad_key = build_bucket_key(item, DEFAULT_CONFIG["thresholds"], "chaos", LEAGUE)
    store.upsert_floor_quote(
        broad_key, 3.0, 3.0, "chaos", 3.0, 3.0,
        n_sellers=8, total=500, trade_url="u",
    )
    store.upsert_listings(
        LEAGUE, False,
        [
            _listing("FarU1", 30.0, eff=29, iir=44, mrar=25, pack=18, drop=130),
            _listing("FarU2", 40.0, eff=29, iir=44, mrar=25, pack=18, drop=140),
            _listing("FarU3", 50.0, eff=29, iir=44, mrar=25, pack=19, drop=145),
        ],
        divine_to_chaos=120.0,
    )
    bounds = store.compute_bounds(item, LEAGUE)
    assert bounds.upper_c == pytest.approx(50.0)  # inflated far-superior U > 10
    ests = pricer.price_batch([item])
    # Scans have NO _item_worth_search gate: a cheap uncertain item still gets
    # site coverage when budget is available (never a legacy anchor/band query).
    assert len(client.calls) == 1
    assert client.calls[0].status == "site"
    assert client.calls[0].currency == "any"
    # Empty live result keeps a numeric Peu fiable estimate (never UNKNOWN).
    assert ests[0].price_tier != PriceTier.UNKNOWN
    assert ests[0].market_price is not None and ests[0].market_price > 0
    assert ests[0].quick_sell is not None and ests[0].quick_sell > 0
    if ests[0].price_tier == PriceTier.GOLD:
        assert ests[0].market_price >= 20.0
    assert ests[0].unverified is True
    assert ests[0].reason.startswith("Peu fiable")
    assert "inconnu" not in ests[0].reason.lower()
    assert ests[0].display_price("auto") != "?"
    assert ests[0].live_results == []
    assert ests[0].total_matches == 0
    store.close()


def test_verify_single_item_live_queries_site_bucket(tmp_path: Path) -> None:
    client = SynthTradeClient(lambda _bucket: [(102, 15.0) for _ in range(5)])
    pricer, store, _now = _make_pricer(tmp_path, client)
    item = _item("Manual", WaystoneStats(waystone_drop_chance=102))
    est = pricer.verify_single_item_live(item)
    assert len(client.calls) == 1
    call = client.calls[0]
    assert call.status == "site"
    assert call.currency == "any"
    assert call.max_stats == ()
    assert dict(call.top_stats) == {"waystone_drop_chance": 102}
    assert est.price_tier == PriceTier.GREEN
    assert est.market_price == pytest.approx(15.0)
    assert est.from_cache is False
    store.close()


def test_unknown_tier_semantics_never_counted_as_blue() -> None:
    assert PriceTier.UNKNOWN.value == "UNKNOWN"
    assert PriceTier.UNKNOWN.label == "Inconnu"
    assert PriceTier.UNKNOWN.color_hex != PriceTier.BLUE.color_hex
    order = sorted(
        [PriceTier.GOLD, PriceTier.GREEN, PriceTier.UNKNOWN, PriceTier.BLUE, PriceTier.GRAY],
        key=lambda t: t.sort_rank,
    )
    assert order == [PriceTier.GOLD, PriceTier.GREEN, PriceTier.UNKNOWN, PriceTier.BLUE, PriceTier.GRAY]
    item = _item("Unknown", WaystoneStats(monster_effectiveness=30))
    est = PriceEstimate(
        item=item,
        price_tier=PriceTier.UNKNOWN,
        currency="chaos",
        quick_sell=None,
        market_price=None,
        distinct_sellers=0,
        reason="Aucune donnée locale",
        unverified=True,
    )
    assert est.display_price("auto") == "?"
    assert est.display_price("divine") == "?"
    assert est.to_summary_dict()["price_tier"] == "UNKNOWN"
    verified_unknown = PriceEstimate(
        item=item, price_tier=PriceTier.UNKNOWN, currency="chaos",
        quick_sell=None, market_price=None, distinct_sellers=0, unverified=False,
    )
    assert verified_unknown.display_price() == "?"


def test_upper_and_lower_bounds_alone_never_invent_a_tier(tmp_path: Path) -> None:
    pricer, store, _now = _make_pricer(tmp_path, MapTradeClient(lambda _b: []))
    item = _item("FarItem", WaystoneStats(monster_effectiveness=20), corrupted=True)
    far_listings = [
        _listing(f"Far{i}", 6.0, eff=60, iir=60, mrar=60, pack=40, drop=120)
        for i in range(3)
    ]
    store.upsert_listings(LEAGUE, True, far_listings, divine_to_chaos=120.0)
    bounds = store.compute_bounds(item, LEAGUE)
    assert bounds.lower_c is None
    assert bounds.upper_c == pytest.approx(6.0)
    est, needs = pricer.evaluate_local(item, LEAGUE)
    # U alone with far listings => numeric best-effort (never UNKNOWN), Peu fiable.
    assert est.price_tier != PriceTier.UNKNOWN
    assert est.price_tier == PriceTier.BLUE
    assert est.market_price == pytest.approx(6.0)
    assert est.upper_bound_c == pytest.approx(6.0)
    assert est.unverified is True and needs is True
    assert est.reason.startswith("Peu fiable")
    assert "inconnu" not in est.reason.lower()
    assert est.display_price("auto") != "?"

    # L alone below gold_min (no listings) => numeric best-effort from widened
    # floor L' (3.0 * 0.95 = 2.85c), "À confirmer" since the basis is a bounded floor.
    store.clear_all()
    q_floor = BucketKey(
        tier=15, corrupted=True, revives_zero=True, top_stats=(),
        exclude_bricks=False, currency="chaos", league=LEAGUE,
    )
    store.upsert_floor_quote(q_floor, 3.0, 3.0, "chaos", 3.0, 3.0, n_sellers=8, total=100, trade_url="u")
    est_l, needs_l = pricer.evaluate_local(item, LEAGUE)
    assert est_l.price_tier != PriceTier.UNKNOWN
    assert est_l.price_tier == PriceTier.BLUE
    assert est_l.market_price == pytest.approx(2.85)
    assert est_l.quick_sell == pytest.approx(2.85)
    assert est_l.lower_bound_c == pytest.approx(3.0)
    assert est_l.price_bound == "lower"
    assert est_l.confidence_level == CONFIDENCE_A_CONFIRMER
    assert est_l.price_range_low_c == pytest.approx(2.85)
    assert est_l.price_range_high_c == pytest.approx(2.85 * 1.15)
    assert est_l.reason.startswith("À confirmer")
    assert "plancher local 2.8c" in est_l.reason
    assert "inconnu" not in est_l.reason.lower()
    assert needs_l is True

    # Same-tier bracket (both L' and U' in BLUE) may classify BLUE as approx range.
    store.upsert_listings(
        LEAGUE, True,
        [_listing(f"Bracket{i}", 5.0, eff=60, iir=60, mrar=60, pack=40, drop=120) for i in range(3)],
        divine_to_chaos=120.0,
    )
    est_b, needs_b = pricer.evaluate_local(item, LEAGUE)
    assert est_b.price_tier == PriceTier.BLUE
    assert est_b.price_bound == "approx"
    # [L'=2.85, U'=5.25] ratio ~1.84 > 1.5 => wide bracket => "À confirmer" (unverified True).
    assert est_b.confidence_level == "À confirmer"
    assert est_b.unverified is True and needs_b is True
    assert est_b.market_price == pytest.approx(4.05)
    assert est_b.price_range_low_c == pytest.approx(2.85)
    assert est_b.price_range_high_c == pytest.approx(5.25)

    # U' < gray_max proves GRAY certain even without a lower bound.
    store.clear_all()
    store.upsert_listings(
        LEAGUE, True,
        [_listing(f"Gray{i}", 0.5, eff=60, iir=60, mrar=60, pack=40, drop=120) for i in range(3)],
        divine_to_chaos=120.0,
    )
    est_g, needs_g = pricer.evaluate_local(item, LEAGUE)
    assert est_g.price_tier == PriceTier.GRAY
    assert est_g.unverified is False and needs_g is False
    assert "GRIS certain" in est_g.reason
    store.close()


def test_e57_high_map_prices_gold_from_divine_comparables_and_gold_never_below_20(tmp_path: Path) -> None:
    stats = WaystoneStats(
        monster_effectiveness=57, item_rarity=25, monster_rarity=23,
        pack_size=9, waystone_drop_chance=115,
    )
    item = _item("E57High", stats, corrupted=True)
    pricer, store, _now = _make_pricer(tmp_path, MapTradeClient(lambda _b: []))
    div_listings = _listings_with_stats(
        "DivS", 48.0, stats, n=4, currency="divine", price_amount=2.0
    )
    store.upsert_listings(LEAGUE, True, div_listings, divine_to_chaos=24.0)
    est, needs = pricer.evaluate_local(item, LEAGUE)
    # The stale stored price_chaos (2 div * 24 = 48c) is ignored: pricing
    # re-converts the raw 2 Divine with current_rates() (config 22.3) => 44.6c.
    assert est.price_tier == PriceTier.GOLD
    assert est.market_price == pytest.approx(44.6)
    assert est.market_price >= 20.0
    assert est.unverified is False and needs is False
    assert "Comparables proches" in est.reason

    # GOLD is only assigned at median >= 20c; 19.5c is GREEN.
    store.clear_all()
    store.upsert_listings(
        LEAGUE, True, _listings_with_stats("Under", 19.5, stats, n=4), divine_to_chaos=24.0
    )
    est_under, _ = pricer.evaluate_local(item, LEAGUE)
    assert est_under.price_tier == PriceTier.GREEN
    assert est_under.market_price == pytest.approx(19.5)
    store.clear_all()
    store.upsert_listings(
        LEAGUE, True, _listings_with_stats("At20", 20.0, stats, n=4), divine_to_chaos=24.0
    )
    est_at, _ = pricer.evaluate_local(item, LEAGUE)
    assert est_at.price_tier == PriceTier.GOLD
    assert est_at.market_price >= 20.0
    store.close()


def test_high_drop_map_is_searched_and_not_blue_1c(tmp_path: Path) -> None:
    stats = WaystoneStats(
        monster_effectiveness=16, item_rarity=42, monster_rarity=25,
        pack_size=19, waystone_drop_chance=145,
    )
    item = _item("D145", stats, corrupted=True)
    pricer, store, _now = _make_pricer(tmp_path, MapTradeClient(lambda _b: []))
    assert pricer._item_worth_search(item) is True
    d135 = _item(
        "D135", WaystoneStats(monster_effectiveness=10, item_rarity=10, waystone_drop_chance=135)
    )
    assert pricer._item_worth_search(d135) is True
    e57 = _item("E57", WaystoneStats(monster_effectiveness=57))
    assert pricer._item_worth_search(e57) is True
    low = _item("Low", WaystoneStats(monster_effectiveness=5, waystone_drop_chance=40))
    assert pricer._item_worth_search(low) is False
    assert stat_value_score(d135) > stat_value_score(low)

    store.upsert_listings(
        LEAGUE, True, _listings_with_stats("D145S", 15.0, stats, n=5), divine_to_chaos=24.0
    )
    est, needs = pricer.evaluate_local(item, LEAGUE)
    assert est.price_tier == PriceTier.GREEN
    assert est.market_price == pytest.approx(15.0)
    assert not (est.price_tier == PriceTier.BLUE and (est.market_price or 0) <= 1.0)
    assert needs is False
    store.close()


def test_site_query_merges_mixed_currencies_in_one_search_no_divine_fallback(
    tmp_path: Path,
) -> None:
    stats = WaystoneStats(
        monster_effectiveness=57, item_rarity=25, monster_rarity=23,
        pack_size=9, waystone_drop_chance=115,
    )
    item = _item("Merged", stats, corrupted=True)

    def responder(bucket: BucketKey) -> list[ComparableListing]:
        assert bucket.status == "site"
        assert bucket.currency == "any"
        # Mixed currencies returned by the single site query: 2 chaos + 3 divine.
        return _listings_with_stats("ChaosS", 15.0, stats, n=2) + _listings_with_stats(
            "DivS", 40.0, stats, n=3, currency="divine", price_amount=2.0
        )

    client = MapTradeClient(responder)
    pricer, store, _now = _make_pricer(
        tmp_path, client, divine_to_chaos_ratio=20.0
    )
    ests = pricer.price_batch([item])
    # One site search only: all currencies are already included, no divine fallback.
    assert len(client.calls) == 1
    assert client.calls[0].status == "site"
    assert client.calls[0].currency == "any"
    assert client.calls[0].max_stats == ()

    rows = store._conn.execute("SELECT COUNT(*) FROM listings").fetchone()[0]
    assert rows == 5  # both chaos + divine asks ingested and converted to chaos
    est = ests[0]
    assert est.price_tier == PriceTier.GOLD
    assert est.market_price == pytest.approx(40.0)
    assert est.distinct_sellers == 5
    store.close()


def test_budget_prioritizes_high_value_site_over_cheap_site(tmp_path: Path) -> None:
    high_stats = WaystoneStats(
        monster_effectiveness=57, item_rarity=25, monster_rarity=23,
        pack_size=9, waystone_drop_chance=115,
    )
    high = _item("High", high_stats, corrupted=True, x=0)
    low_stats = WaystoneStats(
        monster_effectiveness=10, item_rarity=10, monster_rarity=0,
        pack_size=0, waystone_drop_chance=90,
    )
    lows = [_item(f"Low{i}", low_stats, corrupted=True, x=i + 1) for i in range(4)]
    high_site = build_site_bucket_key(high, DEFAULT_CONFIG["thresholds"], LEAGUE)
    low_site = build_site_bucket_key(lows[0], DEFAULT_CONFIG["thresholds"], LEAGUE)

    def responder(bucket: BucketKey) -> list[ComparableListing]:
        assert bucket.status == "site"
        assert bucket.currency == "any"
        if bucket.to_str() == high_site.to_str():
            return _listings_with_stats("HiS", 15.0, high_stats, n=5)
        assert bucket.to_str() == low_site.to_str()
        return _listings_with_stats("LowS", 1.0, low_stats, n=5)

    client = MapTradeClient(responder)
    pricer, store, _now = _make_pricer(
        tmp_path, client, max_auto_searches_per_scan=2
    )
    ests = {e.item.name: e for e in pricer.price_batch([high] + lows)}
    assert len(client.calls) == 2
    assert client.calls[0].status == "site"
    assert client.calls[0].to_str() == high_site.to_str()
    assert client.calls[1].status == "site"
    assert client.calls[1].to_str() == low_site.to_str()  # duplicated lows share one query
    assert ests["High"].price_tier == PriceTier.GREEN
    assert ests["High"].market_price == pytest.approx(15.0)
    assert ests["Low0"].price_tier == PriceTier.BLUE
    assert ests["Low0"].unverified is False
    store.close()


def test_band_quote_never_pollutes_monotonic_lower_bound(tmp_path: Path) -> None:
    store = MarketStore(tmp_path / "market.db", clock=lambda: 1000.0)
    item = _item("BandL", WaystoneStats(waystone_drop_chance=120, monster_effectiveness=57))
    band = build_band_bucket_key(item, DEFAULT_CONFIG["thresholds"], "chaos", LEAGUE)
    store.upsert_floor_quote(
        band, 999.0, 999.0, "chaos", 999.0, 999.0,
        n_sellers=8, total=50, trade_url="u",
    )
    bounds = store.compute_bounds(item, LEAGUE)
    assert bounds.lower_c is None
    assert bounds.lower_widened_c is None
    assert store.get_exact_quote(band, max_age_sec=3600.0) is not None
    store.close()


def test_force_live_always_queries_site_even_tier14_and_local_certain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stats = WaystoneStats(
        monster_effectiveness=30,
        item_rarity=20,
        monster_rarity=10,
        pack_size=10,
        waystone_drop_chance=60,
    )
    item = _item("T14", stats, tier=14)
    client = MapTradeClient(
        lambda _bucket: _listings_with_stats("LiveT14", 15.0, stats, n=5, tier=14)
    )
    pricer, store, _now = _make_pricer(tmp_path, client)
    # Populate local verified comps + a fresh cached site quote: Tier<=14 local
    # shortcut must STILL perform a real live site query with force_live=True.
    store.upsert_listings(
        LEAGUE,
        False,
        _listings_with_stats("LocalT14", 2.0, stats, n=5, tier=14),
        divine_to_chaos=22.3,
    )
    site_bk = build_site_bucket_key(item, DEFAULT_CONFIG["thresholds"], LEAGUE)
    store.upsert_floor_quote(
        site_bk, 2.0, 2.0, "any", 2.0, 2.0,
        n_sellers=5, total=10, trade_url="https://example.test/cached",
    )
    local_est, needs_live = pricer.evaluate_local(item, league=LEAGUE)
    assert local_est.price_tier == PriceTier.GRAY
    assert needs_live is False

    def _forbidden_local(*_args, **_kwargs):
        raise AssertionError("evaluate_local must never be called on a force-live check")

    monkeypatch.setattr(pricer, "evaluate_local", _forbidden_local)
    est = pricer.price_waystone(item, allow_live=True, force_live=True)

    assert len(client.calls) == 1
    call = client.calls[0]
    assert call.status == "site"
    assert call.currency == "any"
    assert call.max_stats == ()
    assert dict(call.top_stats) == {
        "item_rarity": 20,
        "monster_effectiveness": 30,
        "monster_rarity": 10,
        "pack_size": 10,
        "waystone_drop_chance": 60,
    }
    assert list(dict(call.top_stats)) == sorted(dict(call.top_stats))
    assert est.price_tier == PriceTier.GREEN
    assert est.market_price == pytest.approx(15.0)
    assert est.from_cache is False
    assert est.unverified is False
    store.close()


def test_force_live_ignores_cached_verified_local_price_and_uses_fresh_listings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stats = WaystoneStats(
        monster_effectiveness=45,
        item_rarity=20,
        monster_rarity=10,
        pack_size=10,
        waystone_drop_chance=102,
    )
    item = _item("CachedVsLive", stats, corrupted=False)
    client = MapTradeClient(
        lambda _bucket: _listings_with_stats("FreshLive", 15.0, stats, n=5)
    )
    pricer, store, _now = _make_pricer(
        tmp_path, client, divine_to_chaos_ratio=10000.0
    )
    store.upsert_listings(
        LEAGUE,
        False,
        _listings_with_stats("StaleLocal", 5.0, stats, n=5),
        divine_to_chaos=10000.0,
    )
    site_bk = build_site_bucket_key(item, DEFAULT_CONFIG["thresholds"], LEAGUE)
    store.upsert_floor_quote(
        site_bk, 5.0, 5.0, "any", 5.0, 5.0,
        n_sellers=5, total=25, trade_url="https://example.test/cached",
    )
    local_est, _needs = pricer.evaluate_local(item, league=LEAGUE)
    assert local_est.price_tier == PriceTier.BLUE
    assert local_est.market_price == pytest.approx(5.0)
    # Default behavior remains local-first with 0 API calls when locally certain.
    default_est = pricer.price_waystone(item, allow_live=True)
    assert default_est.price_tier == PriceTier.BLUE
    assert client.calls == []

    monkeypatch.setattr(
        pricer,
        "evaluate_local",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("evaluate_local must never be called on force_live")
        ),
    )
    live_est = pricer.price_waystone(item, allow_live=True, force_live=True)
    assert len(client.calls) == 1
    assert client.calls[0].status == "site"
    assert client.calls[0].currency == "any"
    assert live_est.price_tier == PriceTier.GREEN
    assert live_est.market_price == pytest.approx(15.0)
    assert live_est.from_cache is False
    assert live_est.unverified is False
    # Fresh live listings are still ingested for other scanned items.
    l_cnt = store._conn.execute("SELECT COUNT(*) FROM listings").fetchone()[0]
    assert l_cnt >= 10
    store.close()


def test_force_live_insufficient_listings_returns_honest_unknown_not_local_guess(
    tmp_path: Path,
) -> None:
    stats = WaystoneStats(
        monster_effectiveness=45,
        item_rarity=20,
        monster_rarity=10,
        pack_size=10,
        waystone_drop_chance=102,
    )
    item = _item("InsufficientLive", stats, corrupted=False)
    client = MapTradeClient(lambda _bucket: [])
    pricer, store, _now = _make_pricer(tmp_path, client)
    # Strong verified local GOLD comps must NOT be reused to guess the live result.
    store.upsert_listings(
        LEAGUE,
        False,
        _listings_with_stats("LocalGold", 100.0, stats, n=5),
        divine_to_chaos=22.3,
    )
    local_est, _needs = pricer.evaluate_local(item, league=LEAGUE)
    assert local_est.price_tier == PriceTier.GOLD
    assert local_est.market_price == pytest.approx(100.0)

    est = pricer.price_waystone(item, allow_live=True, force_live=True)
    # Single site query already covers all currencies: no divine fallback search.
    # No live listing => numeric local best-effort fallback flagged "Peu fiable".
    assert len(client.calls) == 1
    assert [c.currency for c in client.calls] == ["any"]
    assert all(c.status == "site" for c in client.calls)
    assert est.price_tier != PriceTier.UNKNOWN
    assert est.market_price is not None and est.market_price > 0
    assert est.quick_sell is not None and est.quick_sell > 0
    assert est.market_price == pytest.approx(100.0)
    assert est.unverified is True
    assert est.from_cache is False
    assert est.reason.startswith("Peu fiable")
    assert "vérif live sans annonce" in est.reason
    assert "inconnu" not in est.reason.lower()
    assert est.display_price("auto") != "?"
    store.close()


def test_force_live_prices_from_fresh_comps_and_uses_isp_routes_only(
    tmp_path: Path,
) -> None:
    stats = WaystoneStats(
        monster_effectiveness=45,
        item_rarity=20,
        monster_rarity=10,
        pack_size=10,
        waystone_drop_chance=102,
    )
    item = _item("RouteLive", stats, corrupted=False)
    routes = parse_egress_routes(
        {
            "multi_ip_enabled": True,
            "egress_routes": [
                {"id": "isp-1", "proxy": "http://127.0.0.1:1", "priority": 1, "dedicated": True},
                {"id": "isp-2", "proxy": "http://127.0.0.1:2", "priority": 1, "dedicated": True},
                {"id": "isp-3", "proxy": "http://127.0.0.1:3", "priority": 1, "dedicated": True},
                {"id": "direct", "proxy": "", "priority": 10},
            ],
        }
    )
    pool = EgressPool(routes, tmp_path / "routes")

    class RouteAwareClient:
        metadata = None
        _egress_pool = pool

        def __init__(self) -> None:
            self.calls: list[BucketKey] = []
            self.pinned: list[str | None] = []
            self.allowed: list[tuple[str, ...] | None] = []
            self.last_route_id: str | None = None

        def search_price_comparables(
            self,
            bucket: BucketKey,
            pinned_route: str | None = None,
            allowed_route_ids: tuple[str, ...] | None = None,
        ):
            self.calls.append(bucket)
            self.pinned.append(pinned_route)
            self.allowed.append(allowed_route_ids)
            self.last_route_id = pinned_route or (
                allowed_route_ids[0] if allowed_route_ids else None
            )
            listings = _listings_with_stats("RouteS", 15.0, stats, n=5)
            return listings, f"https://example.test/{bucket.to_str()}", len(listings)

    client = RouteAwareClient()
    pricer, store, _now = _make_pricer(
        tmp_path,
        client,
        multi_ip_enabled=True,
        egress_routes=[
            {"id": "isp-1", "proxy": "http://127.0.0.1:1", "priority": 1, "dedicated": True},
            {"id": "isp-2", "proxy": "http://127.0.0.1:2", "priority": 1, "dedicated": True},
            {"id": "isp-3", "proxy": "http://127.0.0.1:3", "priority": 1, "dedicated": True},
            {"id": "direct", "proxy": "", "priority": 10},
        ],
        divine_to_chaos_ratio=10000.0,
    )
    est = pricer.price_waystone(item, allow_live=True, force_live=True)
    assert len(client.calls) == 1
    assert client.calls[0].status == "site"
    assert client.calls[0].currency == "any"
    allowed = client.allowed[0]
    assert allowed is not None
    assert set(allowed) == {"isp-1", "isp-2", "isp-3"}
    assert "direct" not in allowed
    assert client.pinned[0] in {"isp-1", "isp-2", "isp-3"}
    route = getattr(est, "live_route_id", None)
    assert route in {"isp-1", "isp-2", "isp-3"}
    assert f"via {route}" in est.reason
    assert est.price_tier == PriceTier.GREEN
    assert est.market_price == pytest.approx(15.0)
    assert est.trade_url.startswith("https://example.test/")
    store.close()


def test_site_bucket_cache_key_includes_rarity_and_status(tmp_path: Path) -> None:
    stats = WaystoneStats(
        monster_effectiveness=45, item_rarity=20, waystone_drop_chance=102
    )
    rare_item = _item("RareSite", stats)
    magic_item = _item("MagicSite", stats)
    magic_item.rarity = "magic"
    rare_key = build_site_bucket_key(rare_item, DEFAULT_CONFIG["thresholds"], LEAGUE)
    magic_key = build_site_bucket_key(magic_item, DEFAULT_CONFIG["thresholds"], LEAGUE)
    assert rare_key.status == "site" and rare_key.currency == "any"
    assert rare_key.rarity == "rare" and magic_key.rarity == "magic"
    assert rare_key != magic_key
    assert rare_key.to_str() != magic_key.to_str()
    assert "rarity=rare" in rare_key.to_str()
    assert "rarity=magic" in magic_key.to_str()
    assert "|site|" in rare_key.to_str()

    store = MarketStore(tmp_path / "site_cache.db", clock=lambda: 1000.0)
    store.upsert_floor_quote(
        rare_key, 15.0, 15.0, "any", 15.0, 15.0,
        n_sellers=5, total=50, trade_url="u",
    )
    assert store.get_exact_quote(rare_key, max_age_sec=3600.0) is not None
    assert store.get_exact_quote(magic_key, max_age_sec=3600.0) is None
    store.close()

    # Backward compatibility: legacy keys with empty rarity keep old key format.
    legacy = BucketKey(
        tier=15, corrupted=True, revives_zero=True,
        top_stats=(("waystone_drop_chance", 100),), exclude_bricks=False,
        currency="chaos", league=LEAGUE,
    )
    assert legacy.rarity == ""
    assert "rarity=" not in legacy.to_str()


def test_band_key_max_stats_backward_compatible_to_str() -> None:
    old = BucketKey(
        tier=15, corrupted=True, revives_zero=True,
        top_stats=(("waystone_drop_chance", 100),), exclude_bricks=False,
        currency="chaos", league=LEAGUE,
    )
    band = BucketKey(
        tier=15, corrupted=True, revives_zero=True,
        top_stats=(("waystone_drop_chance", 100),), exclude_bricks=False,
        currency="chaos", league=LEAGUE, status="band",
        max_stats=(("waystone_drop_chance", 130),),
    )
    assert "max:" not in old.to_str()
    assert "max:" in band.to_str()
    assert "waystone_drop_chance<=130" in band.to_str()
    assert band != old


def test_best_effort_relaxed_partition_and_heuristic_fallbacks_never_unknown(
    tmp_path: Path,
) -> None:
    stats = WaystoneStats(
        monster_effectiveness=40, item_rarity=20, waystone_drop_chance=90
    )
    item = _item("Relaxed", stats, corrupted=True, revives=0)
    pricer, store, _now = _make_pricer(tmp_path, MapTradeClient(lambda _b: []))

    # Only a relaxed-partition listing exists (same tier/league, other corrupted/revives).
    store.upsert_listings(
        LEAGUE,
        False,
        _listings_with_stats("Relax", 5.0, stats, n=3, revives=3),
        divine_to_chaos=120.0,
    )
    est, needs = pricer.evaluate_local(item, LEAGUE)
    assert est.price_tier != PriceTier.UNKNOWN
    assert est.price_tier == PriceTier.BLUE
    assert est.market_price == pytest.approx(5.0)
    assert est.quick_sell is not None and est.quick_sell > 0
    assert est.unverified is True and needs is True
    assert est.reason.startswith("Peu fiable — comparables relâchés")
    assert "inconnu" not in est.reason.lower()
    assert est.display_price("auto") != "?"

    # No listing at all => numeric heuristic fallback (never UNKNOWN / None).
    store.clear_all()
    t15 = _item("NoComp15", WaystoneStats(), tier=15, corrupted=True)
    est15, needs15 = pricer.evaluate_local(t15, LEAGUE)
    assert est15.price_tier != PriceTier.UNKNOWN
    assert est15.market_price is not None and est15.market_price > 0
    assert est15.quick_sell is not None and est15.quick_sell > 0
    assert est15.unverified is True and needs15 is True
    assert est15.reason.startswith("Peu fiable")
    assert "inconnu" not in est15.reason.lower()
    assert est15.display_price("auto") != "?"

    t16 = _item("NoComp16", WaystoneStats(), tier=16, corrupted=True)
    est16, _ = pricer.evaluate_local(t16, LEAGUE)
    assert est16.price_tier != PriceTier.UNKNOWN
    assert est16.market_price is not None and est16.market_price > 0
    assert est16.quick_sell is not None and est16.quick_sell > 0
    assert est16.market_price > est15.market_price
    assert est16.unverified is True
    assert est16.reason.startswith("Peu fiable")
    assert "inconnu" not in est16.reason.lower()

    # Verified near comparables keep the confident unverified=False path.
    store.clear_all()
    store.upsert_listings(
        LEAGUE,
        True,
        _listings_with_stats("Near", 6.0, stats, n=4),
        divine_to_chaos=120.0,
    )
    est_v, needs_v = pricer.evaluate_local(item, LEAGUE)
    assert est_v.price_tier == PriceTier.BLUE
    assert est_v.market_price == pytest.approx(6.0)
    assert est_v.unverified is False and needs_v is False
    store.close()


def test_best_effort_never_emits_gold_below_20_even_with_low_config_threshold(
    tmp_path: Path,
) -> None:
    stats = WaystoneStats(monster_effectiveness=40)
    item = _item("GoldGuard", stats, corrupted=True)
    thresholds = copy.deepcopy(DEFAULT_CONFIG["thresholds"])
    thresholds["tier_gold_min_chaos"] = 10.0
    pricer, store, _now = _make_pricer(
        tmp_path,
        MapTradeClient(lambda _b: []),
        thresholds=thresholds,
    )
    for price, expected_gold_ok in ((0.5, True), (1.0, True), (10.0, True), (15.0, False), (19.99, False), (20.0, True), (30.0, True)):
        tier = pricer._best_effort_tier(price)
        assert tier != PriceTier.UNKNOWN
        if tier == PriceTier.GOLD:
            assert price >= 20.0
            assert expected_gold_ok
    # 2 weak sellers at 15c => weighted price 15c, GREEN (not GOLD despite threshold 10c).
    store.upsert_listings(
        LEAGUE,
        True,
        _listings_with_stats("Weak", 15.0, stats, n=2),
        divine_to_chaos=120.0,
    )
    est, needs = pricer.evaluate_local(item, LEAGUE)
    assert est.price_tier != PriceTier.UNKNOWN
    assert est.price_tier == PriceTier.GREEN
    assert est.market_price == pytest.approx(15.0)
    assert est.market_price < 20.0
    assert est.unverified is True and needs is True
    assert est.reason.startswith("Peu fiable")
    store.close()


def test_force_live_weak_and_empty_listings_numeric_peu_fiable_via_isp(
    tmp_path: Path,
) -> None:
    stats = WaystoneStats(
        monster_effectiveness=45,
        item_rarity=20,
        monster_rarity=10,
        pack_size=10,
        waystone_drop_chance=102,
    )
    item = _item("LiveWeak", stats, corrupted=False)
    routes = parse_egress_routes(
        {
            "multi_ip_enabled": True,
            "egress_routes": [
                {"id": "isp-1", "proxy": "http://127.0.0.1:1", "priority": 1, "dedicated": True},
                {"id": "isp-2", "proxy": "http://127.0.0.1:2", "priority": 1, "dedicated": True},
                {"id": "isp-3", "proxy": "http://127.0.0.1:3", "priority": 1, "dedicated": True},
                {"id": "direct", "proxy": "", "priority": 10},
            ],
        }
    )
    pool = EgressPool(routes, tmp_path / "routes")

    class RouteClient:
        metadata = None
        _egress_pool = pool

        def __init__(self, responder, route_id: str) -> None:
            self.responder = responder
            self.route_id = route_id
            self.calls: list[BucketKey] = []
            self.allowed: list[tuple[str, ...] | None] = []
            self.pinned: list[str | None] = []
            self.last_route_id: str | None = None

        def search_price_comparables(
            self,
            bucket: BucketKey,
            pinned_route: str | None = None,
            allowed_route_ids: tuple[str, ...] | None = None,
        ):
            self.calls.append(bucket)
            self.allowed.append(allowed_route_ids)
            self.pinned.append(pinned_route)
            self.last_route_id = self.route_id
            listings = self.responder(bucket)
            return (
                listings,
                f"https://example.test/{bucket.to_str()}",
                len(listings),
            )

    cfg_routes = [
        {"id": "isp-1", "proxy": "http://127.0.0.1:1", "priority": 1, "dedicated": True},
        {"id": "isp-2", "proxy": "http://127.0.0.1:2", "priority": 1, "dedicated": True},
        {"id": "isp-3", "proxy": "http://127.0.0.1:3", "priority": 1, "dedicated": True},
        {"id": "direct", "proxy": "", "priority": 10},
    ]
    weak_client = RouteClient(
        lambda _bucket: _listings_with_stats("WeakLive", 15.0, stats, n=2),
        "isp-2",
    )
    pricer, store, _now = _make_pricer(
        tmp_path,
        weak_client,
        name="weak.db",
        multi_ip_enabled=True,
        egress_routes=cfg_routes,
        divine_to_chaos_ratio=10000.0,
    )
    est = pricer.price_waystone(item, allow_live=True, force_live=True)
    assert len(weak_client.calls) >= 1
    assert weak_client.allowed[0] is not None
    assert set(weak_client.allowed[0]) == {"isp-1", "isp-2", "isp-3"}
    assert "direct" not in weak_client.allowed[0]
    assert est.price_tier != PriceTier.UNKNOWN
    assert est.market_price == pytest.approx(15.0)
    assert est.quick_sell is not None and est.quick_sell > 0
    assert est.unverified is True
    assert est.reason.startswith("Peu fiable — annonces live insuffisantes/éloignées")
    assert "via isp-2" in est.reason
    assert "inconnu" not in est.reason.lower()
    assert getattr(est, "live_route_id", None) == "isp-2"
    assert est.display_price("auto") != "?"
    store.close()

    empty_client = RouteClient(lambda _bucket: [], "isp-1")
    pricer2, store2, _now2 = _make_pricer(
        tmp_path,
        empty_client,
        name="empty.db",
        multi_ip_enabled=True,
        egress_routes=cfg_routes,
        divine_to_chaos_ratio=10000.0,
    )
    est2 = pricer2.price_waystone(item, allow_live=True, force_live=True)
    # Still performs the real site request first, even with no live result.
    assert len(empty_client.calls) == 1
    assert [c.currency for c in empty_client.calls] == ["any"]
    assert [c.status for c in empty_client.calls] == ["site"]
    assert est2.price_tier != PriceTier.UNKNOWN
    assert est2.market_price is not None and est2.market_price > 0
    assert est2.quick_sell is not None and est2.quick_sell > 0
    assert est2.unverified is True
    assert est2.reason.startswith("Peu fiable — vérif live sans annonce")
    assert "via isp-1" in est2.reason
    assert "inconnu" not in est2.reason.lower()
    assert getattr(est2, "live_route_id", None) == "isp-1"
    assert est2.display_price("auto") != "?"
    store2.close()


def test_scan_budget_default_fallback_is_12_searches(tmp_path: Path) -> None:
    # 14 distinct site buckets with empty live results => every scan iteration
    # leaves items uncertain, so the budget cap itself is exercised.
    items = [
        _item(
            f"B{i}",
            WaystoneStats(
                monster_effectiveness=10 + (i % 4),
                item_rarity=10 + (i % 3),
                monster_rarity=5 + (i % 2),
                pack_size=5,
                waystone_drop_chance=60 + i * 5,
            ),
            tier=15,
            corrupted=False,
            revives=0,
            x=i,
        )
        for i in range(14)
    ]
    client = MapTradeClient(lambda _bucket: [])
    now = [10000.0]
    store = MarketStore(tmp_path / "market.db", clock=lambda: now[0])
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["league"] = LEAGUE
    cfg.pop("max_auto_searches_per_scan", None)  # test the pricing code fallback
    pricer = WaystonePricer(cfg, client, store, clock=lambda: now[0])

    ests = pricer.price_batch(items)
    assert len(ests) == len(items)
    assert len(client.calls) == 12  # default fallback hard cap (config also 12)
    assert all(c.status == "site" for c in client.calls)
    assert all(c.currency == "any" for c in client.calls)
    store.close()


def test_full_tab_scan_uses_only_site_buckets_parallel_waves_and_budget_cap(
    tmp_path: Path,
) -> None:
    high_stats = WaystoneStats(
        monster_effectiveness=57,
        item_rarity=25,
        monster_rarity=23,
        pack_size=9,
        waystone_drop_chance=145,
    )
    mid_stats = WaystoneStats(
        monster_effectiveness=45,
        item_rarity=20,
        monster_rarity=10,
        pack_size=10,
        waystone_drop_chance=102,
    )
    low_stats = WaystoneStats(
        monster_effectiveness=10,
        item_rarity=15,
        monster_rarity=5,
        pack_size=5,
        waystone_drop_chance=80,
    )
    specs: list[tuple[WaystoneStats, int, bool, int]] = [
        (high_stats, 16, True, 0),
        (high_stats, 16, True, 0),
        (high_stats, 16, True, 0),
        (mid_stats, 15, False, 0),
        (mid_stats, 15, False, 0),
        (low_stats, 15, False, 0),
        (low_stats, 15, False, 0),
        (low_stats, 15, False, 0),
        (low_stats, 15, False, 0),
    ]
    for i in range(7):
        specs.append(
            (
                WaystoneStats(
                    monster_effectiveness=12 + i * 3,
                    item_rarity=8 + i * 2,
                    monster_rarity=4 + i,
                    pack_size=6 + i * 2,
                    waystone_drop_chance=55 + i * 11,
                ),
                15,
                False,
                0,
            )
        )
    items = [
        _item(f"Tab{i}", stats, tier=tier, corrupted=corr, revives=rev, x=i)
        for i, (stats, tier, corr, rev) in enumerate(specs)
    ]
    assert len(items) == 16

    routes = parse_egress_routes(
        {
            "multi_ip_enabled": True,
            "egress_routes": [
                {"id": "isp-1", "proxy": "http://127.0.0.1:1", "priority": 1, "dedicated": True},
                {"id": "isp-2", "proxy": "http://127.0.0.1:2", "priority": 1, "dedicated": True},
                {"id": "isp-3", "proxy": "http://127.0.0.1:3", "priority": 1, "dedicated": True},
            ],
        }
    )
    pool = EgressPool(routes, tmp_path / "routes")

    class ParallelSiteClient:
        metadata = None
        _egress_pool = pool

        def __init__(self) -> None:
            self.calls: list[tuple[BucketKey, str | None]] = []
            self._lock = threading.Lock()
            self._barrier = threading.Barrier(3)

        def search_price_comparables(
            self, bucket: BucketKey, pinned_route: str | None = None
        ):
            with self._lock:
                self.calls.append((bucket, pinned_route))
                idx = len(self.calls)
            if idx <= 3:
                # First wave MUST dispatch 3 queries concurrently across 3 routes.
                self._barrier.wait(timeout=5.0)
            return [], f"https://example.test/{bucket.to_str()}", 0

    client = ParallelSiteClient()
    pricer, store, _now = _make_pricer(
        tmp_path, client, multi_ip_enabled=True, multi_ip_parallel=True
    )
    progress: list[str] = []
    updates: list[list[PriceEstimate]] = []
    ests = pricer.price_batch(
        items,
        on_progress=progress.append,
        on_update=updates.append,
        max_searches=5,
    )
    assert len(ests) == len(items)
    assert len(client.calls) == 5  # explicit max_searches budget cap respected
    # Identical stats groups never caused duplicate bucket searches.
    assert len({bucket.to_str() for bucket, _route in client.calls}) == 5
    for bucket, route in client.calls:
        assert bucket.status == "site"
        assert bucket.currency == "any"
        assert bucket.max_stats == ()
        assert bucket.rarity == "rare"
        selected_keys = set(dict(bucket.top_stats))
        assert 1 <= len(selected_keys) <= 5
        assert len(selected_keys) == 5  # every scanned item has all 5 stats positive
        assert selected_keys == {
            "monster_effectiveness",
            "item_rarity",
            "monster_rarity",
            "pack_size",
            "waystone_drop_chance",
        }
        assert list(dict(bucket.top_stats)) == sorted(selected_keys)
        assert all(int(v) > 0 for v in dict(bucket.top_stats).values())
        assert route in {"isp-1", "isp-2", "isp-3"}
    assert {route for _bucket, route in client.calls[:3]} == {"isp-1", "isp-2", "isp-3"}
    assert any("Affinage site" in msg and "×3 IP" in msg for msg in progress)
    assert len(updates) >= 3  # local pass + at least 2 waves
    store.close()


def test_scan_direct_items_use_live_estimates_live_results_and_totals(
    tmp_path: Path,
) -> None:
    high_stats = WaystoneStats(
        monster_effectiveness=57,
        item_rarity=25,
        monster_rarity=23,
        pack_size=9,
        waystone_drop_chance=145,
    )
    low_stats = WaystoneStats(
        monster_effectiveness=10,
        item_rarity=15,
        monster_rarity=5,
        pack_size=5,
        waystone_drop_chance=80,
    )
    high = _item("High", high_stats, x=0)
    low = _item("Low", low_stats, x=1)
    high_bk = build_site_bucket_key(high, DEFAULT_CONFIG["thresholds"], LEAGUE)
    low_bk = build_site_bucket_key(low, DEFAULT_CONFIG["thresholds"], LEAGUE)
    weak_listings = [
        _raw_live_listing(i, f"WeakSiteS{i}", 15.0 + i, high_stats)
        for i in range(2)
    ]
    plans: dict[str, tuple[list[ComparableListing], int]] = {
        high_bk.to_str(): (weak_listings, 54),
        low_bk.to_str(): ([], 0),
    }

    class PerBucketClient:
        metadata = None

        def __init__(self) -> None:
            self.calls: list[BucketKey] = []

        def search_price_comparables(
            self, bucket: BucketKey, pinned_route: str | None = None
        ):
            self.calls.append(bucket)
            listings, total = plans.get(bucket.to_str(), ([], 0))
            return list(listings), f"https://example.test/{bucket.to_str()}", total

    client = PerBucketClient()
    pricer, store, _now = _make_pricer(tmp_path, client)
    ests = {
        e.item.name: e
        for e in pricer.price_batch([high, low], max_searches=2)
    }
    assert [c.to_str() for c in client.calls] == [high_bk.to_str(), low_bk.to_str()]
    assert all(c.status == "site" and c.currency == "any" for c in client.calls)

    # Weak live listings => Peu fiable, with raw first-7 order + total_matches.
    est_high = ests["High"]
    assert est_high.unverified is True
    assert est_high.reason.startswith("Peu fiable — annonces live insuffisantes/éloignées")
    assert [l.listing_id for l in est_high.live_results] == [
        l.listing_id for l in weak_listings
    ]
    assert est_high.total_matches == 54
    assert est_high.from_cache is False
    assert est_high.market_price is not None and est_high.market_price > 0

    # Empty live capture still attaches live_results=[] + total=0 and stays
    # a numeric Peu fiable fallback (never UNKNOWN).
    est_low = ests["Low"]
    assert est_low.unverified is True
    assert est_low.reason.startswith("Peu fiable — vérif live sans annonce exploitable")
    assert est_low.live_results == []
    assert est_low.total_matches == 0
    assert est_low.market_price is not None and est_low.market_price > 0
    assert est_low.quick_sell is not None and est_low.quick_sell > 0
    assert est_low.price_tier != PriceTier.UNKNOWN
    store.close()


def test_scan_no_worth_gate_queries_moderate_cheap_item_after_high_value(
    tmp_path: Path,
) -> None:
    high_stats = WaystoneStats(
        monster_effectiveness=57,
        item_rarity=25,
        monster_rarity=23,
        pack_size=9,
        waystone_drop_chance=145,
    )
    cheap_stats = WaystoneStats(
        monster_effectiveness=20,
        item_rarity=15,
        monster_rarity=5,
        pack_size=5,
        waystone_drop_chance=85,
    )
    high = _item("High", high_stats, x=0)
    cheap = _item("Cheap", cheap_stats, x=1)
    high_bk = build_site_bucket_key(high, DEFAULT_CONFIG["thresholds"], LEAGUE)
    cheap_bk = build_site_bucket_key(cheap, DEFAULT_CONFIG["thresholds"], LEAGUE)
    plans: dict[str, tuple[list[ComparableListing], int]] = {
        high_bk.to_str(): (_listings_with_stats("HiS", 15.0, high_stats, n=5), 10),
        cheap_bk.to_str(): (_listings_with_stats("CheapS", 5.0, cheap_stats, n=5), 10),
    }

    class PerBucketClient:
        metadata = None

        def __init__(self) -> None:
            self.calls: list[BucketKey] = []

        def search_price_comparables(
            self, bucket: BucketKey, pinned_route: str | None = None
        ):
            self.calls.append(bucket)
            listings, total = plans.get(bucket.to_str(), ([], 0))
            return list(listings), f"https://example.test/{bucket.to_str()}", total

    client = PerBucketClient()
    pricer, store, _now = _make_pricer(tmp_path, client)
    assert pricer._item_worth_search(cheap) is False

    # Budget 1 => highest stat score queried first, even though cheap is also
    # eligible (no _item_worth_search gate).
    pricer.price_batch([cheap, high], max_searches=1)
    assert len(client.calls) == 1
    assert client.calls[0].status == "site"
    assert client.calls[0].to_str() == high_bk.to_str()

    # Budget 1 again: high is locally resolved from fresh DB listings, and the
    # cheap item gets its site query despite _item_worth_search() == False.
    ests2 = {e.item.name: e for e in pricer.price_batch([cheap, high], max_searches=1)}
    assert len(client.calls) == 2
    assert client.calls[1].status == "site"
    assert client.calls[1].to_str() == cheap_bk.to_str()
    assert ests2["Cheap"].price_tier == PriceTier.BLUE
    assert ests2["Cheap"].market_price == pytest.approx(5.0)
    assert ests2["Cheap"].unverified is False
    assert "Vérification live" in ests2["Cheap"].reason
    store.close()


def test_repeated_scan_skips_cached_site_buckets_and_picks_next_uncertain(
    tmp_path: Path,
) -> None:
    names = ["A", "A_dup", "B", "C", "D"]
    drops = [140, 140, 120, 100, 80]
    items = [
        _item(
            name,
            WaystoneStats(
                monster_effectiveness=40,
                item_rarity=20,
                monster_rarity=10,
                pack_size=8,
                waystone_drop_chance=drop,
            ),
            tier=15,
            corrupted=False,
            revives=0,
            x=i,
        )
        for i, (name, drop) in enumerate(zip(names, drops))
    ]
    client = MapTradeClient(lambda _bucket: [])
    pricer, store, _now = _make_pricer(tmp_path, client)

    first = pricer.price_batch(items, max_searches=2)
    assert len(first) == len(items)
    assert len(client.calls) == 2
    expected_keys = [
        build_site_bucket_key(it, DEFAULT_CONFIG["thresholds"], LEAGUE).to_str()
        for it in (items[0], items[2], items[3], items[4])
    ]
    assert [c.to_str() for c in client.calls] == expected_keys[:2]

    # Repeat scan: fresh cached site buckets are skipped; C/D get covered next.
    pricer.price_batch(items, max_searches=2)
    assert len(client.calls) == 4
    assert [c.to_str() for c in client.calls] == expected_keys

    # All site buckets cached => no extra query within quote TTL.
    pricer.price_batch(items, max_searches=2)
    assert len(client.calls) == 4
    assert all(c.status == "site" and c.currency == "any" for c in client.calls)
    store.close()


class _SequenceTradeClient:
    """Fake live client returning explicit listings in exact API/fetch order."""

    metadata = None

    def __init__(
        self,
        by_currency: dict[str, list[ComparableListing]],
        totals: dict[str, int] | None = None,
    ) -> None:
        self.by_currency = by_currency
        self.totals = totals or {}
        self.calls: list[BucketKey] = []

    def search_price_comparables(self, bucket: BucketKey, pinned_route: str | None = None):
        self.calls.append(bucket)
        listings = list(self.by_currency.get(bucket.currency, []))
        total = self.totals.get(bucket.currency, len(listings))
        return listings, f"https://example.test/{bucket.to_str()}", total


def _raw_live_listing(
    idx: int,
    seller: str,
    price_chaos: float,
    stats: WaystoneStats,
    *,
    currency: str = "chaos",
    revives: int | None = 0,
    tier: int = 15,
) -> ComparableListing:
    if currency == "divine":
        amount = round(price_chaos / 100.0, 4)
    else:
        amount = float(price_chaos)
    return ComparableListing(
        listing_id=f"raw-{idx}",
        account_name=seller,
        price_amount=float(amount),
        price_currency=currency,
        indexed="2026-12-28T12:00:00Z",
        tier=tier,
        revives=revives,
        stats=stats,
        has_major_brick=False,
        price_chaos=float(price_chaos),
    )


def test_force_live_live_results_keeps_first_seven_raw_order_verified(
    tmp_path: Path,
) -> None:
    stats = WaystoneStats(
        monster_effectiveness=45,
        item_rarity=20,
        monster_rarity=10,
        pack_size=10,
        waystone_drop_chance=102,
    )
    item = _item("LiveRawVerified", stats, corrupted=False)
    currencies = ["chaos", "divine", "exalted"]
    prices = [20.0, 12.0, 9.0, 30.0, 11.0, 25.0, 13.0, 15.0, 7.0, 18.0]
    sellers = ["S0", "S1", "S0", "S2", "S3", "S4", "S5", "S6", "S7", "S8"]
    far_stats = WaystoneStats(
        monster_effectiveness=90, item_rarity=90, monster_rarity=90,
        pack_size=90, waystone_drop_chance=250,
    )
    raw = [
        _raw_live_listing(
            i,
            sellers[i],
            prices[i],
            far_stats if i == 7 else stats,
            currency=currencies[i % 3],
        )
        for i in range(10)
    ]
    client = _SequenceTradeClient({"any": raw}, totals={"any": 137})
    pricer, store, _now = _make_pricer(tmp_path, client, divine_to_chaos_ratio=100.0)
    est = pricer.price_waystone(item, allow_live=True, force_live=True)
    assert [c.status for c in client.calls] == ["site"]
    assert [c.currency for c in client.calls] == ["any"]
    # Close live comps but very wide price dispersion => "À confirmer".
    assert est.confidence_level == "À confirmer"
    assert est.unverified is True
    assert est.from_cache is False
    assert [l.listing_id for l in est.live_results] == [f"raw-{i}" for i in range(7)]
    assert est.live_results[0] is raw[0]
    assert est.total_matches == 137
    # Raw order is independent of seller dedup and distance/price sorting.
    assert len(est.comparables) >= 1
    assert est.comparables[0].listing_id != "raw-0"
    assert est.price_tier != PriceTier.UNKNOWN
    store.close()


def test_force_live_live_results_keeps_raw_order_even_when_unverified(
    tmp_path: Path,
) -> None:
    stats = WaystoneStats(
        monster_effectiveness=45,
        item_rarity=20,
        monster_rarity=10,
        pack_size=10,
        waystone_drop_chance=102,
    )
    item = _item("LiveRawUnverified", stats, corrupted=False)
    raw = [
        _raw_live_listing(i, "SoloSeller", 5.0 + i, stats)
        for i in range(10)
    ]
    client = _SequenceTradeClient({"any": raw}, totals={"any": 54})
    pricer, store, _now = _make_pricer(tmp_path, client)
    est = pricer.price_waystone(item, allow_live=True, force_live=True)
    assert est.unverified is True
    assert est.reason.startswith("Peu fiable")
    assert [l.listing_id for l in est.live_results] == [f"raw-{i}" for i in range(7)]
    assert est.total_matches == 54
    store.close()


def test_force_live_live_results_empty_when_no_listing(tmp_path: Path) -> None:
    stats = WaystoneStats(waystone_drop_chance=102)
    item = _item("LiveRawEmpty", stats, corrupted=False)
    client = _SequenceTradeClient({})
    pricer, store, _now = _make_pricer(tmp_path, client)
    est = pricer.price_waystone(item, allow_live=True, force_live=True)
    assert [c.currency for c in client.calls] == ["any"]
    assert [c.status for c in client.calls] == ["site"]
    assert est.live_results == []
    assert est.total_matches == 0
    assert est.unverified is True
    store.close()


def test_force_live_site_mixed_and_unknown_currencies_first_seven_no_fallback(
    tmp_path: Path,
) -> None:
    stats = WaystoneStats(
        monster_effectiveness=45,
        item_rarity=20,
        monster_rarity=10,
        pack_size=10,
        waystone_drop_chance=102,
    )
    item = _item("LiveRawMixed", stats, corrupted=False, revives=3)
    mixed_raw = [
        _raw_live_listing(0, "S0", 10.0, stats, currency="chaos", revives=3),
        _raw_live_listing(1, "S1", 12.0, stats, currency="divine", revives=0),
        _raw_live_listing(2, "S2", 9.0, stats, currency="exalted", revives=None),
        _raw_live_listing(3, "S3", 4.0, stats, currency="alch", revives=3),
        _raw_live_listing(4, "S4", 8.0, stats, currency="regal", revives=0),
        _raw_live_listing(5, "S5", 11.0, stats, currency="chaos", revives=3),
        _raw_live_listing(6, "S6", 13.0, stats, currency="divine", revives=3),
        _raw_live_listing(7, "S7", 7.0, stats, currency="chaos", revives=3),
        _raw_live_listing(8, "S8", 6.0, stats, currency="chaos", revives=3),
        _raw_live_listing(9, "S9", 5.0, stats, currency="chaos", revives=3),
    ]
    # Unknown-currency listings must keep price_chaos=None.
    mixed_raw = [
        ComparableListing(
            listing_id=lst.listing_id,
            account_name=lst.account_name,
            price_amount=lst.price_amount,
            price_currency=lst.price_currency,
            indexed=lst.indexed,
            tier=lst.tier,
            revives=lst.revives,
            stats=lst.stats,
            has_major_brick=lst.has_major_brick,
            price_chaos=None
            if lst.price_currency in ("alch", "regal")
            else lst.price_chaos,
        )
        for lst in mixed_raw
    ]
    client = _SequenceTradeClient({"any": mixed_raw}, totals={"any": 10})
    pricer, store, _now = _make_pricer(tmp_path, client, divine_to_chaos_ratio=100.0)
    est = pricer.price_waystone(item, allow_live=True, force_live=True)
    # Exactly ONE site search; no divine/currency fallback second search even
    # though half the listings use non-chaos (or unsupported) currencies.
    assert len(client.calls) == 1
    assert client.calls[0].status == "site"
    assert client.calls[0].currency == "any"
    assert [l.listing_id for l in est.live_results] == [
        f"raw-{i}" for i in range(7)
    ]
    assert est.live_results[3].price_currency == "alch"
    assert est.live_results[4].price_currency == "regal"
    # Site queries keep same-tier listings regardless of revives differences.
    assert est.total_matches == 10
    assert est.market_price is not None and est.market_price > 0
    assert est.price_tier != PriceTier.UNKNOWN
    # Unsupported currencies were not inserted into SQLite.
    rows = store._conn.execute("SELECT COUNT(*) FROM listings").fetchone()[0]
    assert rows == 8
    store.close()


# ---------------------------------------------------------------------------
# Wave 1: confidence levels, ranges, explanations, calibration
# ---------------------------------------------------------------------------


def _assert_estimate_contract(est: PriceEstimate) -> None:
    assert est.confidence_level in {
        CONFIDENCE_FIABLE, CONFIDENCE_A_CONFIRMER, CONFIDENCE_PEU_FIABLE,
    }
    assert est.unverified is (est.confidence_level != CONFIDENCE_FIABLE)
    assert est.market_price is not None and est.market_price >= 0
    assert est.price_range_low_c is not None
    assert est.price_range_high_c is not None
    assert est.price_range_low_c >= 0
    assert est.price_range_low_c <= est.price_range_high_c
    assert est.price_range_low_c <= est.market_price + 1e-9
    assert est.price_range_high_c >= est.market_price - 1e-9
    assert 2 <= len(est.explanation) <= 5
    assert all(isinstance(line, str) and line for line in est.explanation)
    assert est.explanation[0].startswith("Confiance ")


def test_verified_close_estimate_fiable_range_and_explanation(tmp_path: Path) -> None:
    stats = WaystoneStats(
        monster_effectiveness=45,
        item_rarity=40,
        monster_rarity=36,
        pack_size=22,
        waystone_drop_chance=145,
    )
    item = _item("Trusted", stats, corrupted=False)
    item.modifier_count = 8
    prices = [14.0, 15.0, 15.0, 15.0, 16.0]
    listings = [
        _listing(f"Near{i}", p, eff=45, iir=40, mrar=36, pack=22, drop=145)
        for i, p in enumerate(prices)
    ]
    pricer, store, _now = _make_pricer(tmp_path, MapTradeClient(lambda _b: []))
    store.upsert_listings(LEAGUE, False, listings, divine_to_chaos=120.0)
    est, needs = pricer.evaluate_local(item, LEAGUE)
    _assert_estimate_contract(est)
    assert est.confidence_level == CONFIDENCE_FIABLE
    assert est.unverified is False and needs is False
    assert est.market_price == pytest.approx(15.0)
    assert est.price_range_low_c <= 15.0 <= est.price_range_high_c
    joined = "\n".join(est.explanation)
    assert "Confiance Fiable" in joined
    assert "Prix 15.0c" in joined
    assert "vente rapide" in joined and "fourchette" in joined
    assert "Comparables : cache local (5 annonces fraîches)" in joined
    assert "Seuils d'acheteur atteints" in joined
    assert "Drop≥140" in joined and "IIR≥30" in joined and "Pack≥20" in joined
    assert "Mods : 8" in joined
    store.close()


def test_verified_high_dispersion_downgrades_to_a_confirmer(tmp_path: Path) -> None:
    stats = WaystoneStats(waystone_drop_chance=100)
    item = _item("Dispersed", stats, corrupted=False)
    listings = [
        _listing(f"Disp{i}", p, drop=100)
        for i, p in enumerate((5.0, 10.0, 20.0, 30.0, 40.0))
    ]
    pricer, store, _now = _make_pricer(tmp_path, MapTradeClient(lambda _b: []))
    store.upsert_listings(LEAGUE, False, listings, divine_to_chaos=120.0)
    est, needs = pricer.evaluate_local(item, LEAGUE)
    _assert_estimate_contract(est)
    assert est.confidence_level == CONFIDENCE_A_CONFIRMER
    assert est.unverified is True and needs is True
    assert "Confiance À confirmer" in est.explanation[0]
    assert "dispersion" in est.explanation[0]
    store.close()


def test_weak_local_close_count_a_confirmer_and_far_peu_fiable(tmp_path: Path) -> None:
    item = _item("WeakLocal", WaystoneStats(waystone_drop_chance=100), corrupted=False)
    pricer, store, _now = _make_pricer(tmp_path, MapTradeClient(lambda _b: []))
    # Valid comparables must meet the site key minimum (drop >= 100).
    # drop 116 => diff +16 => distance ~1.07 (weak: > nearest 1.0, <= verified 1.5).
    close_weak = [
        _listing(f"CW{i}", 8.0, drop=116) for i in range(3)
    ]
    store.upsert_listings(LEAGUE, False, close_weak, divine_to_chaos=120.0)
    est, needs = pricer.evaluate_local(item, LEAGUE)
    _assert_estimate_contract(est)
    assert est.confidence_level == CONFIDENCE_A_CONFIRMER
    assert est.unverified is True and needs is True
    assert est.market_price == pytest.approx(8.0)
    assert "Confiance À confirmer" in est.explanation[0]
    store.clear_all()

    # Valid but far substitute (drop 250 vs 100 => distance ~10.1 > 2.0).
    far_weak = [_listing(f"FW{i}", 8.0, drop=250) for i in range(3)]
    store.upsert_listings(LEAGUE, False, far_weak, divine_to_chaos=120.0)
    est_far, needs_far = pricer.evaluate_local(item, LEAGUE)
    _assert_estimate_contract(est_far)
    assert est_far.confidence_level == CONFIDENCE_PEU_FIABLE
    assert est_far.unverified is True and needs_far is True
    assert "Confiance Peu fiable" in est_far.explanation[0]
    store.close()


def test_lower_bound_gold_proof_is_fiable_with_bounded_range(tmp_path: Path) -> None:
    pricer, store, _now = _make_pricer(tmp_path, MapTradeClient(lambda _b: []))
    q_floor = BucketKey(
        tier=15, corrupted=True, revives_zero=True, top_stats=(),
        exclude_bricks=False, currency="chaos", league=LEAGUE,
    )
    store.upsert_floor_quote(
        q_floor, 30.0, 30.0, "chaos", 30.0, 30.0,
        n_sellers=5, total=50, trade_url="u",
    )
    item = _item(
        "GoldProof", WaystoneStats(monster_effectiveness=10, waystone_drop_chance=60),
        corrupted=True,
    )
    est, needs = pricer.evaluate_local(item, LEAGUE)
    _assert_estimate_contract(est)
    assert est.price_tier == PriceTier.GOLD
    assert est.confidence_level == CONFIDENCE_FIABLE
    assert est.unverified is False and needs is False
    # GOLD lower-bound proof displays the widened floor L' = 30 * 0.95 = 28.5c.
    assert est.market_price == pytest.approx(28.5)
    assert est.price_bound == "lower"
    assert est.price_range_low_c == pytest.approx(28.5)
    assert est.price_range_high_c == pytest.approx(28.5 * 1.15)
    joined = "\n".join(est.explanation)
    assert "borne basse prouvée" in joined
    assert "Prix ≥28.5c" in joined
    store.close()


def test_bracket_narrow_fiable_and_gray_fiable_proofs(tmp_path: Path) -> None:
    pricer, store, _now = _make_pricer(tmp_path, MapTradeClient(lambda _b: []))
    item = _item("BracketNarrow", WaystoneStats(monster_effectiveness=20), corrupted=True)
    q_floor = BucketKey(
        tier=15, corrupted=True, revives_zero=True, top_stats=(),
        exclude_bricks=False, currency="chaos", league=LEAGUE,
    )
    store.upsert_floor_quote(
        q_floor, 4.0, 4.0, "chaos", 4.0, 4.0,
        n_sellers=5, total=50, trade_url="u",
    )
    store.upsert_listings(
        LEAGUE, True,
        [_listing(f"Br{i}", p, eff=60, iir=60, mrar=60, pack=40, drop=120)
         for i, p in enumerate((4.5, 4.8, 5.0))],
        divine_to_chaos=120.0,
    )
    est, needs = pricer.evaluate_local(item, LEAGUE)
    _assert_estimate_contract(est)
    assert est.price_tier == PriceTier.BLUE
    # Widened bracket [L'=3.8, U'=5.25], ratio ~1.38 <= 1.5 => Fiable.
    assert est.confidence_level == CONFIDENCE_FIABLE
    assert est.unverified is False and needs is False
    assert est.market_price == pytest.approx((3.8 + 5.25) / 2.0)
    assert est.price_range_low_c == pytest.approx(3.8)
    assert est.price_range_high_c == pytest.approx(5.25)
    assert "fourchette locale prouvée" in est.explanation[0]
    store.clear_all()

    store.upsert_listings(
        LEAGUE, True,
        [_listing(f"Gray{i}", 0.5, eff=60, iir=60, mrar=60, pack=40, drop=120)
         for i in range(3)],
        divine_to_chaos=120.0,
    )
    est_gray, needs_gray = pricer.evaluate_local(item, LEAGUE)
    _assert_estimate_contract(est_gray)
    assert est_gray.price_tier == PriceTier.GRAY
    assert est_gray.confidence_level == CONFIDENCE_FIABLE
    assert est_gray.unverified is False and needs_gray is False
    # Widened ceiling U' = 0.5 * 1.05 = 0.525c still proves GRAY (< 1c).
    assert est_gray.price_range_low_c == pytest.approx(0.0)
    assert est_gray.price_range_high_c == pytest.approx(0.525)
    assert "GRIS certain" in est_gray.explanation[0]
    store.close()


def test_heuristic_and_bounds_only_fallbacks_confidence_and_ranges(tmp_path: Path) -> None:
    pricer, store, _now = _make_pricer(tmp_path, MapTradeClient(lambda _b: []))
    item = _item("Fallback", WaystoneStats(waystone_drop_chance=60), corrupted=True)
    est_h, needs_h = pricer.evaluate_local(item, LEAGUE)
    _assert_estimate_contract(est_h)
    assert est_h.confidence_level == CONFIDENCE_PEU_FIABLE
    assert est_h.unverified is True and needs_h is True
    assert est_h.price_range_low_c == pytest.approx(est_h.market_price * 0.7)
    assert est_h.price_range_high_c == pytest.approx(est_h.market_price * 1.3)

    q_floor = BucketKey(
        tier=15, corrupted=True, revives_zero=True, top_stats=(),
        exclude_bricks=False, currency="chaos", league=LEAGUE,
    )
    store.upsert_floor_quote(
        q_floor, 3.0, 3.0, "chaos", 3.0, 3.0,
        n_sellers=5, total=50, trade_url="u",
    )
    est_l, needs_l = pricer.evaluate_local(item, LEAGUE)
    _assert_estimate_contract(est_l)
    # Fallback displays the widened floor L' = 3.0 * 0.95 = 2.85c.
    assert est_l.market_price == pytest.approx(2.85)
    assert est_l.price_bound == "lower"
    assert est_l.confidence_level == CONFIDENCE_A_CONFIRMER
    assert est_l.unverified is True and needs_l is True
    assert est_l.price_range_low_c == pytest.approx(2.85)
    assert est_l.price_range_high_c == pytest.approx(2.85 * 1.15)
    assert "Prix ≥2.8c" in est_l.explanation[1]
    store.close()

    # Legacy upper-bound-only fallback (synthetic bounds, no comparables).
    pricer2, store2, _now2 = _make_pricer(
        tmp_path, MapTradeClient(lambda _b: []), name="market2.db"
    )
    pricer2._estimate_from_comparables = (  # type: ignore[method-assign]
        lambda *_a, **_k: (None, None)
    )
    store2.compute_bounds = lambda **_kw: MonotonicBounds(  # type: ignore[method-assign]
        lower_c=None, upper_c=5.0, lower_widened_c=None, upper_widened_c=2.0,
        lower_age_sec=None, upper_age_sec=None,
    )
    est_u, needs_u = pricer2.evaluate_local(item, LEAGUE)
    _assert_estimate_contract(est_u)
    # Fallback displays the widened ceiling U'=2.0c, not the raw U=5.0c.
    assert est_u.market_price == pytest.approx(2.0)
    assert est_u.price_bound == "upper"
    assert est_u.confidence_level == CONFIDENCE_A_CONFIRMER
    assert est_u.unverified is True and needs_u is True
    assert est_u.price_range_low_c == pytest.approx(0.0)
    assert est_u.price_range_high_c == pytest.approx(2.0)
    assert "Prix ≤2.0c" in est_u.explanation[1]
    store2.close()


def test_live_estimates_confidence_ranges_and_route_explanation(tmp_path: Path) -> None:
    stats = WaystoneStats(waystone_drop_chance=100)
    item = _item("LiveConf", stats, corrupted=False)
    pricer, store, _now = _make_pricer(tmp_path, MapTradeClient(lambda _b: []))
    bucket = build_site_bucket_key(item, DEFAULT_CONFIG["thresholds"], LEAGUE)

    verified_raw = [_listing(f"L{i}", 15.0, drop=100) for i in range(5)]
    est = pricer._estimate_from_live_listings(
        item, verified_raw, bucket, route_id="isp-2"
    )
    _assert_estimate_contract(est)
    assert est.confidence_level == CONFIDENCE_FIABLE
    assert est.unverified is False
    assert est.price_range_low_c <= 15.0 <= est.price_range_high_c
    joined = "\n".join(est.explanation)
    assert "Comparables : 5 annonces live via isp-2" in joined
    assert "Confiance Fiable" in joined

    wide_raw = [
        _listing(f"W{i}", p, drop=100)
        for i, p in enumerate((5.0, 10.0, 20.0, 30.0, 40.0))
    ]
    est_wide = pricer._estimate_from_live_listings(
        item, wide_raw, bucket, route_id="isp-2"
    )
    _assert_estimate_contract(est_wide)
    assert est_wide.confidence_level == CONFIDENCE_A_CONFIRMER
    assert est_wide.unverified is True

    # Valid live comparables meet the site key minimum (drop >= 100).
    # drop 116 => distance ~1.07 (weak close count: >1.0, <=1.5).
    weak_raw = [_listing(f"WK{i}", 8.0, drop=116) for i in range(3)]
    est_weak = pricer._estimate_from_live_listings(
        item, weak_raw, bucket, route_id="isp-1"
    )
    _assert_estimate_contract(est_weak)
    assert est_weak.confidence_level == CONFIDENCE_A_CONFIRMER
    assert est_weak.unverified is True
    assert "Comparables : 3 annonces live via isp-1" in "\n".join(est_weak.explanation)

    # Valid but far live substitutes (drop 250 => distance ~10.1 > 2.0).
    far_raw = [_listing(f"FR{i}", 8.0, drop=250) for i in range(3)]
    est_far = pricer._estimate_from_live_listings(
        item, far_raw, bucket, route_id="isp-1"
    )
    _assert_estimate_contract(est_far)
    assert est_far.confidence_level == CONFIDENCE_PEU_FIABLE
    assert est_far.unverified is True
    assert "éloignées" in "\n".join(est_far.explanation)

    est_empty = pricer._estimate_from_live_listings(
        item, [], bucket, route_id="isp-2"
    )
    _assert_estimate_contract(est_empty)
    assert est_empty.confidence_level == CONFIDENCE_PEU_FIABLE
    assert est_empty.unverified is True
    assert est_empty.price_range_low_c == pytest.approx(est_empty.market_price * 0.7)
    assert est_empty.price_range_high_c == pytest.approx(est_empty.market_price * 1.3)
    assert "aucune annonce live" in "\n".join(est_empty.explanation)
    store.close()


def test_pricer_site_query_applies_mod_count_filter_only_when_enabled(
    tmp_path: Path,
) -> None:
    item = _item("ModsSite", WaystoneStats(waystone_drop_chance=102), corrupted=False)
    item.modifier_count = 8
    client_on = MapTradeClient(lambda _b: [])
    pricer_on, store_on, _now = _make_pricer(
        tmp_path, client_on, name="mods_on.db", waystone_mod_count_filter=True
    )
    pricer_on.price_waystone(item, allow_live=True)
    assert len(client_on.calls) == 1
    assert client_on.calls[0].status == "site"
    assert client_on.calls[0].min_mod_count == 8
    store_on.close()

    client_off = MapTradeClient(lambda _b: [])
    pricer_off, store_off, _now2 = _make_pricer(
        tmp_path, client_off, name="mods_off.db"
    )
    pricer_off.price_waystone(item, allow_live=True)
    assert len(client_off.calls) == 1
    assert client_off.calls[0].min_mod_count is None
    store_off.close()


def test_price_waystone_live_logs_calibration_without_changing_result(
    tmp_path: Path,
) -> None:
    stats = WaystoneStats(waystone_drop_chance=102)
    item = _item("CalibLive", stats, corrupted=False)
    client = SynthTradeClient(lambda _bucket: [(102, 15.0) for _ in range(5)])
    pricer, store, _now = _make_pricer(tmp_path, client)
    # Pre-existing local comps at 10c are the local baseline for calibration.
    store.upsert_listings(
        LEAGUE, False, _listings_with_stats("Local", 10.0, stats, n=5),
        divine_to_chaos=120.0,
    )
    est = pricer.price_waystone_live(item)
    _assert_estimate_contract(est)
    assert est.market_price == pytest.approx(15.0)
    assert est.confidence_level == CONFIDENCE_FIABLE
    summary = pricer.calibration_stats(LEAGUE)
    assert summary["count"] == 1
    assert summary["within_15pct"] == 0.0
    assert summary["median_abs_pct_error"] == pytest.approx(50.0)
    assert summary["by_confidence"]["Fiable"]["count"] == 1
    row = store._conn.execute(
        "SELECT local_price_c, live_price_c, relative_error, confidence, route "
        "FROM price_calibration"
    ).fetchone()
    assert row["local_price_c"] == pytest.approx(10.0)
    assert row["live_price_c"] == pytest.approx(15.0)
    assert row["relative_error"] == pytest.approx(0.5)
    assert row["confidence"] == "Fiable"
    store.close()


def test_verify_single_item_live_logs_calibration_and_log_failure_is_safe(
    tmp_path: Path,
) -> None:
    stats = WaystoneStats(waystone_drop_chance=102)
    item = _item("CalibVerify", stats, corrupted=False)
    client = SynthTradeClient(lambda _bucket: [(102, 15.0) for _ in range(5)])
    pricer, store, _now = _make_pricer(tmp_path, client)
    baseline, _ = pricer.evaluate_local(item, LEAGUE)
    est = pricer.verify_single_item_live(item)
    _assert_estimate_contract(est)
    assert est.market_price == pytest.approx(15.0)
    assert est.live_results and len(est.live_results) == 5
    summary = pricer.calibration_stats(LEAGUE)
    assert summary["count"] == 1
    row = store._conn.execute(
        "SELECT local_price_c, live_price_c FROM price_calibration"
    ).fetchone()
    assert row["local_price_c"] == pytest.approx(baseline.market_price)
    assert row["live_price_c"] == pytest.approx(15.0)
    store.close()

    # A broken calibration logger must never affect the returned live estimate.
    client2 = SynthTradeClient(lambda _bucket: [(102, 15.0) for _ in range(5)])
    pricer2, store2, _now2 = _make_pricer(
        tmp_path, client2, name="broken_cal.db"
    )

    def _boom(*_args, **_kwargs):
        raise RuntimeError("calibration db locked")

    store2.log_price_calibration = _boom  # type: ignore[method-assign]
    est2 = pricer2.price_waystone_live(item)
    assert est2.market_price == pytest.approx(15.0)
    assert est2.confidence_level == CONFIDENCE_FIABLE
    assert pricer2.calibration_stats(LEAGUE)["count"] == 0
    store2.close()

def _listing_with_stats(
    seller: str,
    price: float,
    stats: WaystoneStats,
    *,
    tier: int = 15,
    currency: str = "chaos",
    price_amount: float | None = None,
) -> ComparableListing:
    return ComparableListing(
        listing_id=f"{seller}-{price}",
        account_name=seller,
        price_amount=float(price if price_amount is None else price_amount),
        price_currency=currency,
        indexed="2026-12-28T12:00:00Z",
        tier=tier,
        revives=0,
        stats=stats,
        has_major_brick=False,
        price_chaos=float(price) if currency == "chaos" else None,
    )


def test_relaxed_site_bucket_prices_broader_substitutes_not_old_exact_cluster(
    tmp_path: Path,
) -> None:
    stats = WaystoneStats(
        monster_effectiveness=45,
        item_rarity=26,
        monster_rarity=48,
        pack_size=7,
        waystone_drop_chance=125,
    )
    item = _item("RegressionProbe", stats, tier=15, corrupted=True, revives=0)
    site_key = build_site_bucket_key(item, DEFAULT_CONFIG["thresholds"], LEAGUE)
    # The site bucket now carries ALL positive stats as exact minimums.
    assert dict(site_key.top_stats) == {
        "item_rarity": 26,
        "monster_effectiveness": 45,
        "monster_rarity": 48,
        "pack_size": 7,
        "waystone_drop_chance": 125,
    }
    assert list(dict(site_key.top_stats)) == sorted(dict(site_key.top_stats))
    # Valid cheap live substitutes (~17c): they satisfy ALL site key minima
    # (no non-comparable listings can enter the live estimate anymore).
    cheap_stats = WaystoneStats(
        monster_effectiveness=45,
        item_rarity=30,
        monster_rarity=50,
        pack_size=8,
        waystone_drop_chance=125,
    )
    cheap_listings = [
        _listing_with_stats(
            f"Cheap{i}", price, cheap_stats, tier=15
        )
        for i, price in enumerate((16.0, 17.0, 17.0, 16.5, 17.5, 17.0))
    ]
    # Old bad DB exact-stat cluster: 8 sellers at 7 divine (=140c at 20c/div).
    expensive_exact = [
        _listing_with_stats(
            f"Exact{i}", 140.0, stats, tier=15, currency="divine", price_amount=7.0
        )
        for i in range(8)
    ]
    client = MapTradeClient(
        lambda bucket: cheap_listings if bucket.to_str() == site_key.to_str() else []
    )
    pricer, store, _now = _make_pricer(
        tmp_path, client, divine_to_chaos_ratio=20.0
    )
    store.upsert_listings(LEAGUE, True, expensive_exact, divine_to_chaos=20.0)

    est = pricer.price_waystone(item, allow_live=True, force_live=True)
    assert len(client.calls) == 1
    assert client.calls[0].to_str() == site_key.to_str()
    assert est.market_price == pytest.approx(17.0, abs=1.0)
    assert 15.0 <= float(est.market_price) <= 20.0
    assert est.price_tier != PriceTier.GOLD
    assert est.price_tier == PriceTier.GREEN
    assert est.confidence_level == CONFIDENCE_FIABLE
    assert len(est.live_results) == 6
    assert est.bucket_key is not None
    assert dict(est.bucket_key.top_stats) == dict(site_key.top_stats)

    # Manual live verification must also price from the fresh live listings only,
    # not the pre-existing expensive exact cluster in SQLite.
    est2 = pricer.verify_single_item_live(item)
    assert est2.market_price == pytest.approx(17.0, abs=1.0)
    assert est2.price_tier != PriceTier.GOLD
    assert est2.confidence_level == CONFIDENCE_FIABLE
    assert len(est2.live_results) == 6
    store.close()


def test_local_knn_robust_guard_against_thin_overpriced_cluster(tmp_path: Path) -> None:
    stats = WaystoneStats(
        monster_effectiveness=45,
        item_rarity=26,
        monster_rarity=48,
        pack_size=7,
        waystone_drop_chance=125,
    )
    # Valid far cheaper substitutes: all site minimums met and drop 250 vs 125
    # gives distance ~8.39 (> comparable_max_distance=2.0).
    cheap_stats = WaystoneStats(
        monster_effectiveness=45,
        item_rarity=26,
        monster_rarity=48,
        pack_size=7,
        waystone_drop_chance=250,
    )
    item = _item("LocalGuard", stats, corrupted=True, revives=0)
    store = MarketStore(tmp_path / "guard.db", clock=lambda: 10000.0)
    listings = [
        _listing_with_stats(f"Thin{i}", 140.0, stats) for i in range(3)
    ] + [
        _listing_with_stats(f"Broad{i}", 17.0, cheap_stats) for i in range(4)
    ]
    store.upsert_listings(LEAGUE, True, listings, divine_to_chaos=20.0)
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["league"] = LEAGUE

    class NoClient:
        metadata = None

    pricer = WaystonePricer(cfg, NoClient(), store, clock=lambda: 10000.0)
    est, needs = pricer.evaluate_local(item, LEAGUE)
    assert est.market_price == pytest.approx(17.0)
    assert est.price_tier == PriceTier.GREEN
    assert est.price_tier != PriceTier.GOLD
    assert est.confidence_level == CONFIDENCE_A_CONFIRMER
    assert est.unverified is True
    assert needs is True
    store.close()


def test_scan_targets_high_value_t16_site_bucket_first(tmp_path: Path) -> None:
    t16_stats = WaystoneStats(
        monster_effectiveness=0,
        item_rarity=68,
        monster_rarity=0,
        pack_size=8,
        waystone_drop_chance=100,
    )
    t16 = _item("T16High", t16_stats, tier=16, corrupted=True, revives=0, x=0)
    low = _item(
        "LowT15",
        WaystoneStats(
            monster_effectiveness=45, item_rarity=10, waystone_drop_chance=80
        ),
        tier=15,
        corrupted=True,
        revives=0,
        x=1,
    )
    key16 = build_site_bucket_key(t16, DEFAULT_CONFIG["thresholds"], LEAGUE)
    assert dict(key16.top_stats) == {
        "item_rarity": 68,
        "pack_size": 8,
        "waystone_drop_chance": 100,
    }
    assert list(dict(key16.top_stats)) == sorted(dict(key16.top_stats))
    client = MapTradeClient(lambda _b: [])
    pricer, store, _now = _make_pricer(tmp_path, client)
    candidates = pricer._site_candidates([low, t16], LEAGUE, set(), None)
    assert candidates[0].to_str() == key16.to_str()
    ests = pricer.price_batch([low, t16], max_searches=1)
    assert len(client.calls) == 1
    assert client.calls[0].status == "site"
    assert client.calls[0].currency == "any"
    assert client.calls[0].to_str() == key16.to_str()
    assert len(ests) == 2
    store.close()
