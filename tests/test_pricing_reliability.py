"""Offline reliability tests for key-stat filtering, pricing guard and scan priority."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest

from waystone_oracle.config import DEFAULT_CONFIG
from waystone_oracle.market_store import MarketStore
from waystone_oracle.models import (
    CONFIDENCE_FIABLE,
    CONFIDENCE_PEU_FIABLE,
    BucketKey,
    ComparableListing,
    PriceTier,
    WaystoneItem,
    WaystoneStats,
)
from waystone_oracle.pricing import (
    WaystonePricer,
    build_site_bucket_key,
)

LEAGUE = "Conquerors of Wraeclast"


def _stats(
    *,
    eff: int = 0,
    iir: int = 0,
    mrar: int = 0,
    pack: int = 0,
    drop: int = 0,
) -> WaystoneStats:
    return WaystoneStats(
        monster_effectiveness=eff,
        item_rarity=iir,
        monster_rarity=mrar,
        pack_size=pack,
        waystone_drop_chance=drop,
    )


def _item(
    name: str,
    stats: WaystoneStats,
    *,
    tier: int = 16,
    corrupted: bool = True,
    revives: int | None = 0,
) -> WaystoneItem:
    return WaystoneItem(
        name=name,
        base_type=f"Waystone (Tier {tier})",
        tier=tier,
        corrupted=corrupted,
        revives=revives,
        stats=stats,
    )


def _listing(
    seller: str,
    price: float,
    stats: WaystoneStats,
    *,
    tier: int = 16,
    currency: str = "chaos",
    revives: int | None = 0,
) -> ComparableListing:
    return ComparableListing(
        listing_id=f"{seller}-{price}-{currency}",
        account_name=seller,
        price_amount=float(price),
        price_currency=currency,
        indexed="2026-12-28T12:00:00Z",
        tier=tier,
        revives=revives,
        stats=stats,
        has_major_brick=False,
        price_chaos=float(price) if currency == "chaos" else None,
    )


class _NoClient:
    metadata = None


class _MapClient:
    metadata = None

    def __init__(self, listings: list[ComparableListing]) -> None:
        self.listings = listings
        self.calls: list[BucketKey] = []

    def search_price_comparables(self, bucket, pinned_route=None):
        self.calls.append(bucket)
        listings = list(self.listings)
        return listings, f"https://example.test/{bucket.to_str()}", len(listings)


def _make_pricer(
    tmp_path: Path,
    *,
    client: Any | None = None,
    name: str = "reliability.db",
    **overrides: Any,
):
    store = MarketStore(tmp_path / name, clock=lambda: 10_000.0)
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["league"] = LEAGUE
    cfg["auto_currency_rates"] = False
    cfg.update(overrides)
    pricer = WaystonePricer(
        cfg,
        client if client is not None else _NoClient(),
        store,
        clock=lambda: 10_000.0,
    )
    return pricer, store


# ---------------------------------------------------------------------------
# Site bucket = ALL positive header stats, exact, alphabetical
# ---------------------------------------------------------------------------


def test_site_bucket_contains_all_positive_stats_exact() -> None:
    thresholds = DEFAULT_CONFIG["thresholds"]
    t16 = _item("I68", _stats(iir=68, pack=8, drop=100))
    bucket16 = build_site_bucket_key(t16, thresholds, LEAGUE)
    assert bucket16.status == "site"
    assert bucket16.currency == "any"
    assert bucket16.rarity == "rare"
    assert bucket16.top_stats == (
        ("item_rarity", 68),
        ("pack_size", 8),
        ("waystone_drop_chance", 100),
    )

    t15 = _item(
        "AllFive",
        _stats(eff=13, iir=23, mrar=59, pack=16, drop=115),
        tier=15,
    )
    bucket15 = build_site_bucket_key(t15, thresholds, LEAGUE)
    assert bucket15.top_stats == (
        ("item_rarity", 23),
        ("monster_effectiveness", 13),
        ("monster_rarity", 59),
        ("pack_size", 16),
        ("waystone_drop_chance", 115),
    )

    empty = build_site_bucket_key(_item("Empty", WaystoneStats()), thresholds, LEAGUE)
    assert empty.top_stats == ()


# ---------------------------------------------------------------------------
# MarketStore min_stats SQL filter
# ---------------------------------------------------------------------------


def test_get_nearest_listings_min_stats_filters_key_stats_sql(tmp_path: Path) -> None:
    store = MarketStore(tmp_path / "min_stats.db", clock=lambda: 10_000.0)
    item_stats = _stats(iir=68, pack=8, drop=100)
    cheap_stats = _stats(iir=36, pack=9, mrar=23, eff=13, drop=85)
    low_pack_stats = _stats(iir=68, pack=4, drop=100)
    store.upsert_listings(
        LEAGUE,
        True,
        [
            *[
                _listing(f"Exact{i}", 14.0, item_stats)
                for i in range(3)
            ],
            _listing("LowPack", 10.0, low_pack_stats),
            *[
                _listing(f"Cheap{i}", 3.0, cheap_stats)
                for i in range(3)
            ],
        ],
        divine_to_chaos=20.0,
    )

    item = _item("StoreI68", item_stats)
    default_matches = store.get_nearest_listings(item, LEAGUE, max_k=10)
    assert len(default_matches) == 7

    min_stats = (
        ("item_rarity", 68),
        ("pack_size", 8),
        ("waystone_drop_chance", 100),
    )
    filtered = store.get_nearest_listings(
        item, LEAGUE, max_k=10, min_stats=min_stats
    )
    assert len(filtered) == 3
    assert all(lst.stats.item_rarity >= 68 for lst, _d in filtered)
    assert all(lst.stats.pack_size >= 8 for lst, _d in filtered)
    assert all(lst.stats.waystone_drop_chance >= 100 for lst, _d in filtered)

    dict_filtered = store.get_nearest_listings(
        item,
        LEAGUE,
        max_k=10,
        same_partition=False,
        min_stats={
            "item_rarity": 68,
            "pack_size": 8,
            "waystone_drop_chance": 100,
        },
    )
    assert len(dict_filtered) == 3
    store.close()


# ---------------------------------------------------------------------------
# Key-stat filtering in local kNN / live listing estimation
# ---------------------------------------------------------------------------


def test_local_i68_ignores_cheap_out_of_bucket_listings(tmp_path: Path) -> None:
    item_stats = _stats(iir=68, pack=8, drop=100)
    cheap_stats = _stats(eff=13, iir=36, mrar=23, pack=9, drop=85)
    item = _item("T16 I68", item_stats)
    assert dict(
        build_site_bucket_key(item, DEFAULT_CONFIG["thresholds"], LEAGUE).top_stats
    ) == {
        "item_rarity": 68,
        "pack_size": 8,
        "waystone_drop_chance": 100,
    }

    pricer, store = _make_pricer(tmp_path)
    listings = [
        _listing(f"Exact{i}", 14.0, item_stats) for i in range(14)
    ] + [
        _listing(f"Cheap{i}", 2.0 + (i % 4), cheap_stats)
        for i in range(10)
    ]
    store.upsert_listings(LEAGUE, True, listings, divine_to_chaos=20.0)

    est, needs_live = pricer.evaluate_local(item, LEAGUE)
    assert est.market_price == pytest.approx(14.0, abs=0.5)
    assert est.market_price != pytest.approx(5.0, abs=1.5)
    assert est.price_tier == PriceTier.GREEN
    assert est.confidence_level == CONFIDENCE_FIABLE
    assert est.unverified is False
    assert needs_live is False
    assert est.bucket_key is not None
    assert est.bucket_key.status == "site"
    assert dict(est.bucket_key.top_stats) == {
        "item_rarity": 68,
        "pack_size": 8,
        "waystone_drop_chance": 100,
    }
    store.close()


def test_local_m78_without_comparable_listings_never_returns_5c_fiable(
    tmp_path: Path,
) -> None:
    item_stats = _stats(iir=15, pack=9, mrar=78, drop=80)
    junk_stats = _stats(iir=15, pack=9, mrar=40, eff=10, drop=70)
    item = _item("T16 M78", item_stats)
    pricer, store = _make_pricer(tmp_path)
    store.upsert_listings(
        LEAGUE,
        True,
        [_listing(f"Junk{i}", 5.0, junk_stats) for i in range(10)],
        divine_to_chaos=20.0,
    )

    est, needs_live = pricer.evaluate_local(item, LEAGUE)
    assert est.confidence_level != CONFIDENCE_FIABLE
    assert est.confidence_level in {CONFIDENCE_PEU_FIABLE, "À confirmer"}
    assert est.unverified is True
    assert needs_live is True
    assert not (est.market_price == pytest.approx(5.0) and not est.unverified)
    store.close()


def test_live_t16_m78_with_secondary_stats_prices_51c(tmp_path: Path) -> None:
    item_stats = _stats(iir=15, pack=9, mrar=78, drop=80)
    item = _item("T16 M78 live", item_stats)
    live = [
        _listing(f"M78Live{i}", 51.0, item_stats) for i in range(5)
    ]
    pricer, store = _make_pricer(
        tmp_path, client=_MapClient(live), name="m78_live.db"
    )
    est = pricer.price_batch([item], max_searches=1)[0]
    assert float(est.market_price) == pytest.approx(51.0)
    assert est.price_tier == PriceTier.GOLD
    assert est.confidence_level == CONFIDENCE_FIABLE
    assert est.from_cache is False
    store.close()


def test_local_e45_d125_keeps_cheap_valid_substitutes_not_140(
    tmp_path: Path,
) -> None:
    item_stats = _stats(eff=45, drop=125)
    valid_stats = _stats(eff=45, drop=125)
    item = _item("T15 E45/D125", item_stats, tier=15)
    pricer, store = _make_pricer(tmp_path)
    listings = [
        _listing(f"Exact{i}", 140.0, item_stats, tier=15) for i in range(5)
    ] + [
        _listing(f"Broad{i}", 17.0, valid_stats, tier=15)
        for i in range(5)
    ]
    store.upsert_listings(LEAGUE, True, listings, divine_to_chaos=20.0)

    est, needs_live = pricer.evaluate_local(item, LEAGUE)
    assert 15.0 <= float(est.market_price) <= 20.0
    assert est.price_tier == PriceTier.GREEN
    assert est.confidence_level != CONFIDENCE_FIABLE
    assert est.unverified is True
    assert needs_live is True
    store.close()


def test_live_site_bucket_client_filter_ignores_out_of_stats_listings(
    tmp_path: Path,
) -> None:
    item_stats = _stats(iir=68, pack=8, drop=100)
    cheap_stats = _stats(eff=13, iir=36, mrar=23, pack=4, drop=85)
    item = _item("LiveI68", item_stats)
    bucket = build_site_bucket_key(item, DEFAULT_CONFIG["thresholds"], LEAGUE)
    pricer, store = _make_pricer(tmp_path)
    raw = [
        _listing(f"Exact{i}", 14.0, item_stats) for i in range(5)
    ] + [
        _listing(f"Cheap{i}", 3.0, cheap_stats) for i in range(5)
    ]

    est = pricer._estimate_from_live_listings(item, raw, bucket, route_id="isp-1")
    assert est.market_price == pytest.approx(14.0)
    assert est.price_tier == PriceTier.GREEN
    assert est.confidence_level == CONFIDENCE_FIABLE
    assert est.unverified is False
    assert all(
        c.stats.item_rarity >= 68
        and c.stats.pack_size >= 8
        and c.stats.waystone_drop_chance >= 100
        for c in est.comparables
    )
    store.close()


def test_live_guard_still_rejects_expensive_cluster_vs_cheap_valid_substitutes(
    tmp_path: Path,
) -> None:
    item_stats = _stats(eff=45, drop=125)
    # Cheap substitutes satisfy the exact same key stat minima (E45/D125)
    # but have far superior secondary stats, so their distance is > 2.
    cheap_stats = _stats(eff=45, iir=60, mrar=60, pack=40, drop=125)
    item = _item("GuardE45", item_stats, tier=15)
    bucket = build_site_bucket_key(item, DEFAULT_CONFIG["thresholds"], LEAGUE)
    pricer, store = _make_pricer(tmp_path)
    raw = [
        _listing(f"Exact{i}", 140.0, item_stats, tier=15) for i in range(5)
    ] + [
        _listing(f"Cheap{i}", 17.0, cheap_stats, tier=15) for i in range(5)
    ]
    est = pricer._estimate_from_live_listings(item, raw, bucket, route_id="isp-1")
    assert 15.0 <= float(est.market_price) <= 20.0
    assert est.price_tier == PriceTier.GREEN
    assert est.confidence_level != CONFIDENCE_FIABLE
    assert est.unverified is True
    store.close()


# ---------------------------------------------------------------------------
# T15 biased-cache guards and real live samples
# ---------------------------------------------------------------------------


def test_local_biased_t15_m59_d115_no_false_gold_then_live_3c(
    tmp_path: Path,
) -> None:
    item_stats = _stats(iir=23, pack=16, mrar=59, eff=13, drop=115)
    # Stale strict-query cache: expensive listings that still satisfy the
    # relaxed all-stat bucket (I>=23, P>=16, M>=59, E>=13, D>=115).
    biased_stats = _stats(iir=36, pack=16, mrar=66, eff=13, drop=120)
    item = _item("T15 M59/D115", item_stats, tier=15)
    pricer, store = _make_pricer(tmp_path)
    q_floor = BucketKey(
        tier=15,
        corrupted=True,
        revives_zero=True,
        top_stats=(),
        exclude_bricks=False,
        currency="chaos",
        league=LEAGUE,
    )
    store.upsert_floor_quote(
        q_floor, 1.0, 1.0, "chaos", 1.0, 1.0,
        n_sellers=5, total=100, trade_url="u",
    )
    store.upsert_listings(
        LEAGUE,
        True,
        [
            _listing(f"Biased{i}", 32.0 + i * 1.5, biased_stats, tier=15)
            for i in range(8)
        ],
        divine_to_chaos=20.0,
    )

    est, needs_live = pricer.evaluate_local(item, LEAGUE)
    assert est.price_tier != PriceTier.GOLD
    assert est.market_price is not None and float(est.market_price) <= 3.0
    assert est.price_tier == PriceTier.BLUE
    assert est.confidence_level != CONFIDENCE_FIABLE
    assert est.unverified is True
    assert needs_live is True

    # Fresh live listings at 2.5-3.5c must price ~3c BLUE (not 33c GOLD).
    live = [
        _listing(f"Live{i}", 2.5 + (i % 3) * 0.5, item_stats, tier=15)
        for i in range(6)
    ]
    pricer_live, store_live = _make_pricer(
        tmp_path, client=_MapClient(live), name="m59_live.db"
    )
    est_live = pricer_live.price_batch([item], max_searches=1)[0]
    assert 2.0 <= float(est_live.market_price) <= 4.0
    assert est_live.price_tier == PriceTier.BLUE
    assert est_live.from_cache is False
    store.close()
    store_live.close()


def test_local_low_t15_chaos_cache_not_fiable_and_live_exalted_gray(
    tmp_path: Path,
) -> None:
    item_stats = _stats(mrar=41, drop=95)
    item = _item("T15 Low M41/D95", item_stats, tier=15)
    pricer, store = _make_pricer(tmp_path)
    store.upsert_listings(
        LEAGUE,
        True,
        [_listing(f"Chaos{i}", 1.0, item_stats, tier=15) for i in range(5)],
        divine_to_chaos=20.0,
    )

    est, needs_live = pricer.evaluate_local(item, LEAGUE)
    assert est.confidence_level != CONFIDENCE_FIABLE
    assert est.unverified is True
    assert needs_live is True
    assert est.market_price is not None and float(est.market_price) <= 2.0

    # A recent site quote for the exact bucket restores Fiable confidence.
    site_bucket = build_site_bucket_key(
        item, DEFAULT_CONFIG["thresholds"], LEAGUE
    )
    store.upsert_floor_quote(
        site_bucket, 1.0, 1.0, "any", 1.0, 1.0,
        n_sellers=5, total=10, trade_url="u",
    )
    est_cached, _needs_cached = pricer.evaluate_local(item, LEAGUE)
    assert est_cached.confidence_level == CONFIDENCE_FIABLE
    store.close()

    # Live site listings are in Exalted: 5-8 ex ~= 0.28-0.44c => GRAY <1c.
    live = [
        _listing(
            f"Exalted{i}",
            5.0 + (i % 4),
            item_stats,
            tier=15,
            currency="exalted",
        )
        for i in range(10)
    ]
    pricer_live, store_live = _make_pricer(
        tmp_path, client=_MapClient(live), name="low_live.db"
    )
    est_live = pricer_live.price_batch([item], max_searches=1)[0]
    assert est_live.price_tier == PriceTier.GRAY
    assert est_live.market_price is not None
    assert 0.25 <= float(est_live.market_price) <= 0.50
    assert est_live.from_cache is False
    store_live.close()


def test_live_e45_d125_16c_green_not_crushed_by_prudent_fallback(
    tmp_path: Path,
) -> None:
    item_stats = _stats(eff=45, drop=125)
    item = _item("T15 E45/D125", item_stats, tier=15)
    live = [
        _listing(f"LiveE45-{i}", 16.0, item_stats, tier=15) for i in range(5)
    ]
    pricer, store = _make_pricer(tmp_path, client=_MapClient(live))
    # A low local anchor/floor (7c) must not crush the live 16c estimate.
    q_mono = BucketKey(
        tier=15,
        corrupted=True,
        revives_zero=True,
        top_stats=(("monster_effectiveness", 45),),
        exclude_bricks=False,
        currency="chaos",
        league=LEAGUE,
    )
    store.upsert_floor_quote(
        q_mono, 7.0, 7.0, "chaos", 7.0, 7.0,
        n_sellers=5, total=50, trade_url="u",
    )
    est = pricer.price_batch([item], max_searches=1)[0]
    assert float(est.market_price) == pytest.approx(16.0)
    assert est.price_tier == PriceTier.GREEN
    assert est.confidence_level == CONFIDENCE_FIABLE
    assert est.from_cache is False
    assert est.live_results
    store.close()


@pytest.mark.parametrize(
    "name,tier,stats_kw,prices,tier_expected,lo,hi",
    [
        ("T15 I82/D120", 15, dict(iir=82, drop=120), [17, 18, 18, 19], PriceTier.GREEN, 17.0, 19.0),
        ("T15 E57/D100", 15, dict(eff=57, drop=100), [27, 28, 29], PriceTier.GOLD, 27.0, 29.0),
        ("T15 P51/D125", 15, dict(pack=51, drop=125), [26, 27, 27], PriceTier.GOLD, 26.0, 27.0),
        ("T15 M66/D125", 15, dict(mrar=66, drop=125), [6, 7, 8, 9, 10], PriceTier.BLUE, 6.0, 10.0),
        ("T15 E42/D125", 15, dict(eff=42, drop=125), [13, 14, 14], PriceTier.GREEN, 13.0, 14.0),
    ],
)
def test_live_t15_reference_cases_price_correctly(
    tmp_path: Path,
    name: str,
    tier: int,
    stats_kw: dict[str, int],
    prices: list[int],
    tier_expected: PriceTier,
    lo: float,
    hi: float,
) -> None:
    stats = _stats(**stats_kw)
    item = _item(name, stats, tier=tier)
    live: list[ComparableListing] = []
    idx = 0
    while len(live) < 10:
        price = float(prices[idx % len(prices)])
        live.append(_listing(f"{name}-S{idx}", price, stats, tier=tier))
        idx += 1
    pricer, store = _make_pricer(
        tmp_path, client=_MapClient(live), name=f"live_{tier}_{abs(hash(name)) % 9999}.db"
    )
    est = pricer.price_batch([item], max_searches=1)[0]
    assert lo <= float(est.market_price) <= hi
    assert est.price_tier == tier_expected
    assert est.from_cache is False
    store.close()


# ---------------------------------------------------------------------------
# Scan site-bucket prioritisation
# ---------------------------------------------------------------------------


def test_site_candidates_prioritise_valuable_t16_and_best_t15_within_budget(
    tmp_path: Path,
) -> None:
    t16_specs = [
        ("T16 I68 D100", dict(iir=68, pack=8, drop=100)),
        ("T16 M78 D80", dict(iir=15, pack=9, mrar=78, drop=80)),
        ("T16 E42 D90", dict(iir=15, mrar=43, eff=42, drop=90)),
        ("T16 I36 D85", dict(iir=36, pack=9, mrar=23, eff=13, drop=85)),
        ("T16 E57 D75", dict(iir=14, mrar=23, eff=57, drop=75)),
        ("T16 E55 D80", dict(iir=15, mrar=18, eff=55, drop=80)),
        ("T16 E31 D90", dict(iir=56, eff=31, drop=90)),
        ("T16 I56 D105", dict(iir=56, pack=16, drop=105)),
        ("T16 I39 D105", dict(iir=39, pack=9, eff=28, drop=105)),
        ("T16 E44 D95", dict(eff=44, pack=9, drop=95)),
        ("T16 I37 D80", dict(iir=37, pack=9, mrar=23, eff=16, drop=80)),
    ]
    t15_specs = [
        ("T15 I82 D120", dict(iir=82, drop=120)),
        ("T15 E45 D125", dict(eff=45, drop=125)),
        ("T15 I55 D125", dict(iir=55, drop=125)),
        ("T15 E57 D100", dict(eff=57, drop=100)),
        ("T15 P51 D125", dict(pack=51, drop=125)),
        ("T15 M66 D125", dict(mrar=66, drop=125)),
        ("T15 weak1", dict(eff=10, iir=10, drop=80)),
        ("T15 weak2", dict(eff=12, iir=12, drop=75)),
        ("T15 weak3", dict(eff=15, iir=15, drop=70)),
        ("T15 weak4", dict(eff=8, iir=8, drop=65)),
    ]
    items = [
        _item(name, _stats(**kw), tier=16)
        for name, kw in t16_specs
    ] + [
        _item(name, _stats(**kw), tier=15)
        for name, kw in t15_specs
    ]
    pricer, store = _make_pricer(tmp_path)
    candidates = pricer._site_candidates(items, LEAGUE, set(), None)
    first12 = candidates[:12]
    keys_first12 = {bk.to_str() for bk in first12}

    def _key(name: str) -> str:
        item = next(it for it in items if it.name == name)
        return build_site_bucket_key(
            item, DEFAULT_CONFIG["thresholds"], LEAGUE
        ).to_str()

    for name in (
        "T16 I68 D100",
        "T16 M78 D80",
        "T16 E42 D90",
        "T16 E57 D75",
        "T16 E55 D80",
    ):
        assert _key(name) in keys_first12, name
    for name in (
        "T15 I82 D120",
        "T15 E45 D125",
        "T15 E57 D100",
        "T15 P51 D125",
    ):
        assert _key(name) in keys_first12, name
    for name in ("T15 weak1", "T15 weak2", "T15 weak3", "T15 weak4"):
        assert _key(name) not in keys_first12, name

    t16_in_first12 = sum(1 for bk in first12 if bk.tier >= 16)
    t15_in_first12 = sum(1 for bk in first12 if bk.tier == 15)
    assert t16_in_first12 >= 8
    assert t15_in_first12 >= 2
    store.close()


# ---------------------------------------------------------------------------
# price_batch resilience
# ---------------------------------------------------------------------------


class _FlakyClient:
    metadata = None

    def __init__(self, fail_key: str, fail_message: str) -> None:
        self.fail_key = fail_key
        self.fail_message = fail_message
        self.calls: list[str] = []

    def search_price_comparables(self, bucket, pinned_route=None):
        key = bucket.to_str()
        self.calls.append(key)
        if key == self.fail_key:
            raise RuntimeError(self.fail_message)
        top = dict(bucket.top_stats)
        stats = _stats(
            eff=int(top.get("monster_effectiveness", 0)),
            iir=int(top.get("item_rarity", 0)),
            mrar=int(top.get("monster_rarity", 0)),
            pack=int(top.get("pack_size", 0)),
            drop=int(top.get("waystone_drop_chance", 0)),
        )
        tier = bucket.tier
        listings = [
            _listing(f"Ok{i}", 15.0, stats, tier=tier) for i in range(5)
        ]
        return (
            listings,
            f"https://example.test/{key}",
            len(listings),
        )


def test_price_batch_continues_after_transient_bucket_error(
    tmp_path: Path,
) -> None:
    high = _item("HighT15", _stats(eff=57, drop=140), tier=15)
    low = _item("LowT15", _stats(drop=100), tier=15)
    high_key = build_site_bucket_key(
        high, DEFAULT_CONFIG["thresholds"], LEAGUE
    ).to_str()
    client = _FlakyClient(high_key, "HTTP 500 temporary backend error")
    pricer, store = _make_pricer(tmp_path, client=client)
    progress: list[str] = []
    ests = pricer.price_batch(
        [high, low], on_progress=progress.append, max_searches=2
    )
    by_name = {est.item.name: est for est in ests}
    assert len(client.calls) >= 2
    assert client.calls[0] == high_key
    assert by_name["LowT15"].market_price == pytest.approx(15.0)
    assert by_name["LowT15"].confidence_level == CONFIDENCE_FIABLE
    assert by_name["LowT15"].from_cache is False
    assert any("transitoire" in msg or "poursuite" in msg for msg in progress)
    store.close()


def test_price_batch_stops_cleanly_on_global_rate_limit(tmp_path: Path) -> None:
    high = _item("HighT15", _stats(eff=57, drop=140), tier=15)
    low = _item("LowT15", _stats(drop=100), tier=15)
    high_key = build_site_bucket_key(
        high, DEFAULT_CONFIG["thresholds"], LEAGUE
    ).to_str()
    client = _FlakyClient(
        high_key, "HTTP 429 Rate limit exceeded — Retry-After: 60"
    )
    pricer, store = _make_pricer(tmp_path, client=client)
    progress: list[str] = []
    ests = pricer.price_batch(
        [high, low], on_progress=progress.append, max_searches=2
    )
    assert len(ests) == 2
    assert client.calls == [high_key]
    assert any("Mode local" in msg for msg in progress)
    store.close()
