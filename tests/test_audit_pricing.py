"""Non-regression tests for the pricing reliability audit fixes (no network)."""

from __future__ import annotations

import copy
import math
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from waystone_oracle.config import DEFAULT_CONFIG
from waystone_oracle.market_store import (
    MarketStore,
    comparable_distance,
)
from waystone_oracle.models import (
    CONFIDENCE_A_CONFIRMER,
    CONFIDENCE_FIABLE,
    CONFIDENCE_PEU_FIABLE,
    BucketKey,
    ComparableListing,
    MonotonicBounds,
    PriceTier,
    WaystoneItem,
    WaystoneStats,
)
from waystone_oracle.pricing import (
    STAT_KEYS,
    WaystonePricer,
    _safe_price_range,
    _weighted_price_center,
    build_site_bucket_key,
    deduplicate_by_seller,
    is_obvious_big_peak,
    tier_for_price_chaos,
    weighted_median,
    weighted_quantile,
)
from waystone_oracle.rate_limiter import EgressPool
from waystone_oracle.trade_client import CurrencyRates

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
    stats: WaystoneStats,
    *,
    name: str = "AuditItem",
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
    price_amount: float,
    stats: WaystoneStats,
    *,
    currency: str = "chaos",
    price_chaos: float | None = None,
    tier: int = 15,
    revives: int | None = 0,
    listing_id: str | None = None,
) -> ComparableListing:
    return ComparableListing(
        listing_id=listing_id or f"{seller}-{price_amount}-{currency}",
        account_name=seller,
        price_amount=float(price_amount),
        price_currency=currency,
        indexed="2026-12-28T12:00:00Z",
        tier=tier,
        revives=revives,
        stats=stats,
        has_major_brick=False,
        price_chaos=price_chaos,
    )


class _NoClient:
    metadata = None


def _make_pricer(
    tmp_path: Path,
    client: Any | None = None,
    *,
    store: Any | None = None,
    now: list[float] | None = None,
    name: str = "audit.db",
    **overrides: Any,
):
    clock_now = now if now is not None else [10_000.0]
    if store is None:
        store = MarketStore(tmp_path / name, clock=lambda: clock_now[0])
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["league"] = LEAGUE
    cfg.update(overrides)
    pricer = WaystonePricer(
        cfg,
        client if client is not None else _NoClient(),
        store,
        clock=lambda: clock_now[0],
    )
    return pricer, store, clock_now


# ---------------------------------------------------------------------------
# 1. Thin expensive cluster vs far cheap substitutes
# ---------------------------------------------------------------------------


def _far_cluster_stats() -> tuple[WaystoneStats, WaystoneStats]:
    item_stats = _stats(eff=45, iir=26, mrar=48, pack=7, drop=125)
    # Satisfies every positive site-bucket minimum (so the cheap listings stay
    # comparable) while remaining far: distance > 2.0 due to drop 250 vs 125.
    cheap_stats = _stats(eff=45, iir=26, mrar=48, pack=7, drop=250)
    return item_stats, cheap_stats


def test_live_guard_rejects_thin_expensive_cluster(tmp_path: Path) -> None:
    item_stats, cheap_stats = _far_cluster_stats()
    item = _item(item_stats, corrupted=True)
    bucket = build_site_bucket_key(item, DEFAULT_CONFIG["thresholds"], LEAGUE)
    exact = [
        _listing(f"Exact{i}", 140.0, item_stats, price_chaos=140.0)
        for i in range(5)
    ]
    cheap = [
        # Deliberately stale price_chaos: must be re-converted from raw price.
        _listing(f"Cheap{i}", 17.0, cheap_stats, price_chaos=140.0)
        for i in range(5)
    ]
    assert all(
        comparable_distance(item.stats, cheap[0].stats) > 2.0 for _ in range(1)
    )
    pricer, _store, _now = _make_pricer(tmp_path)
    raw = exact + cheap
    est = pricer._estimate_from_live_listings(
        item, raw, bucket, route_id="isp-1", total_matches=10
    )
    assert 15.0 <= float(est.market_price) <= 19.0
    assert est.price_tier == PriceTier.GREEN
    assert est.confidence_level in {CONFIDENCE_A_CONFIRMER, CONFIDENCE_PEU_FIABLE}
    assert est.confidence_level != CONFIDENCE_FIABLE
    assert est.unverified is True
    assert est.distinct_sellers == 10
    assert len(est.comparables) <= 8
    assert [l.listing_id for l in est.live_results] == [
        l.listing_id for l in raw[:7]
    ]


def test_guard_rejects_4x140_with_only_2_far_cheap_substitutes(
    tmp_path: Path,
) -> None:
    item_stats, cheap_stats = _far_cluster_stats()
    item = _item(item_stats, corrupted=True)
    bucket = build_site_bucket_key(item, DEFAULT_CONFIG["thresholds"], LEAGUE)
    raw = [
        _listing(f"Exact{i}", 140.0, item_stats)
        for i in range(4)
    ] + [
        _listing(f"Cheap{i}", 17.0, cheap_stats)
        for i in range(2)
    ]
    pricer, _store, _now = _make_pricer(tmp_path)
    est = pricer._estimate_from_live_listings(
        item, raw, bucket, route_id="isp-1", total_matches=6
    )
    assert est.confidence_level != CONFIDENCE_FIABLE
    assert est.confidence_level == CONFIDENCE_A_CONFIRMER
    assert est.unverified is True
    # Either the median stays at 140 (A_CONFIRMER) or drops toward 17; never
    # Fiable, and the range must include the far cheap substitutes.
    assert est.market_price == pytest.approx(140.0) or est.market_price <= 25.0
    assert est.price_range_low_c <= 17.5
    assert est.price_range_high_c >= 139.0

    # Same guard in the local SQLite kNN path.
    store2 = MarketStore(tmp_path / "local_4x140.db", clock=lambda: 10_000.0)
    local_raw = [
        _listing(f"LExact{i}", 140.0, item_stats, revives=0)
        for i in range(4)
    ] + [
        _listing(f"LCheap{i}", 17.0, cheap_stats, revives=0)
        for i in range(2)
    ]
    store2.upsert_listings(LEAGUE, True, local_raw, divine_to_chaos=20.0)
    pricer2, _store2, _now2 = _make_pricer(
        tmp_path, store=store2, name="local_4x140_pricer.db"
    )
    est_local, needs_local = pricer2.evaluate_local(item, LEAGUE)
    assert est_local.confidence_level == CONFIDENCE_A_CONFIRMER
    assert est_local.unverified is True
    assert needs_local is True
    assert est_local.market_price == pytest.approx(140.0) or (
        est_local.market_price <= 25.0
    )
    assert est_local.price_range_low_c <= 17.5
    assert est_local.price_range_high_c >= 139.0


def test_comparable_prices_reconvert_raw_currency_and_ignore_price_chaos(
    tmp_path: Path,
) -> None:
    stats = _stats(drop=100)
    item = _item(stats)
    bucket = build_site_bucket_key(item, DEFAULT_CONFIG["thresholds"], LEAGUE)
    pricer, _store, _now = _make_pricer(tmp_path, divine_to_chaos_ratio=20.0)
    listings = [
        _listing(
            f"Div{i}",
            0.75,
            stats,
            currency=" DIVINE ",
            price_chaos=999.0,
        )
        for i in range(5)
    ]
    entries = pricer._comparable_prices(
        [(lst, 0.0) for lst in listings], league=LEAGUE
    )
    assert entries and all(price == pytest.approx(15.0) for price, _d, _l in entries)

    est = pricer._estimate_from_live_listings(item, listings, bucket)
    assert est.market_price == pytest.approx(15.0)
    assert est.price_tier == PriceTier.GREEN
    assert est.price_tier != PriceTier.GOLD


def test_local_knn_guard_rejects_exact_cluster_with_far_cheap_substitutes(
    tmp_path: Path,
) -> None:
    item_stats, cheap_stats = _far_cluster_stats()
    item = _item(item_stats, corrupted=True, revives=0)
    store = MarketStore(tmp_path / "local_guard.db", clock=lambda: 10_000.0)
    listings = [
        _listing(f"Exact{i}", 140.0, item_stats, revives=0) for i in range(8)
    ] + [
        _listing(f"Cheap{i}", 17.0, cheap_stats, revives=0) for i in range(5)
    ]
    store.upsert_listings(LEAGUE, True, listings, divine_to_chaos=20.0)
    assert comparable_distance(item.stats, cheap_stats) > 2.0
    pricer, _store, _now = _make_pricer(tmp_path, store=store)

    bounds = store.compute_bounds(item, LEAGUE)
    bucket = BucketKey(
        tier=15,
        corrupted=True,
        revives_zero=True,
        top_stats=(),
        exclude_bricks=False,
        currency="chaos",
        league=LEAGUE,
    )
    verified, info = pricer._estimate_from_comparables(
        item, bounds, bucket, league=LEAGUE
    )
    assert verified is None
    assert info is not None
    assert info["n"] == 13

    est, needs = pricer.evaluate_local(item, LEAGUE)
    assert est.market_price == pytest.approx(17.0, abs=1.0)
    assert est.price_tier == PriceTier.GREEN
    assert est.price_tier != PriceTier.GOLD
    assert est.confidence_level != CONFIDENCE_FIABLE
    assert est.unverified is True
    assert needs is True


# ---------------------------------------------------------------------------
# 2. _weighted_price_center minimum cluster
# ---------------------------------------------------------------------------


def test_weighted_price_center_min_cluster_guards_two_lowballs() -> None:
    def entry(price: float) -> tuple[float, float, ComparableListing]:
        return (
            price,
            0.0,
            _listing(f"S{price}", price, _stats(drop=100)),
        )

    lowball_entries = [entry(p) for p in (0.5, 0.5, 20.0, 20.0, 20.0)]
    center, quick, _disp, extreme = _weighted_price_center(
        lowball_entries, [1.0] * 5, min_cluster=3
    )
    assert extreme is True
    assert center == pytest.approx(20.0)
    assert quick == pytest.approx(20.0)
    assert center > 1.0  # never GRAY

    cluster_entries = [entry(17.0) for _ in range(5)] + [
        entry(140.0) for _ in range(5)
    ]
    center2, quick2, _disp2, extreme2 = _weighted_price_center(
        cluster_entries, [1.0] * 10, min_cluster=3
    )
    assert extreme2 is True
    assert center2 == pytest.approx(17.0)
    assert quick2 == pytest.approx(17.0)
    assert center2 < 30.0


# ---------------------------------------------------------------------------
# 3. Currency rates reliability
# ---------------------------------------------------------------------------


class _ArgPeekClient:
    metadata = None

    def __init__(self, rates: Any) -> None:
        self.rates = rates
        self.leagues: list[str | None] = []

    def peek_currency_rates(self, league: str | None = None):
        self.leagues.append(league)
        return self.rates


class _NoArgPeekClient:
    metadata = None

    def __init__(self, rates: Any) -> None:
        self.rates = rates
        self.calls = 0

    def peek_currency_rates(self):
        self.calls += 1
        return self.rates


def test_current_rates_accepts_league_and_validates_each_leg(tmp_path: Path) -> None:
    now = [100_000.0]
    # One leg invalid (0) must only fall back that leg, not both.
    rates = CurrencyRates(
        league=LEAGUE,
        divine_to_chaos=0.0,
        exalted_to_chaos=0.07,
        fetched_at=now[0],
        source="auto",
    )
    client = _ArgPeekClient(rates)
    pricer, _store, _now = _make_pricer(tmp_path, client, now=now)
    assert pricer.current_rates(LEAGUE) == (
        pytest.approx(22.3),
        pytest.approx(0.07),
    )
    assert client.leagues == [LEAGUE]

    # NaN leg also falls back independently.
    rates_nan = CurrencyRates(
        league=LEAGUE,
        divine_to_chaos=float("nan"),
        exalted_to_chaos=0.08,
        fetched_at=now[0],
        source="auto",
    )
    pricer2, _store2, _now2 = _make_pricer(
        tmp_path, _ArgPeekClient(rates_nan), now=now, name="nan.db"
    )
    assert pricer2.current_rates(LEAGUE) == (
        pytest.approx(22.3),
        pytest.approx(0.08),
    )


def test_current_rates_supports_no_arg_fake_peek(tmp_path: Path) -> None:
    now = [100_000.0]
    rates = CurrencyRates(
        league=LEAGUE,
        divine_to_chaos=30.0,
        exalted_to_chaos=0.5,
        fetched_at=now[0],
        source="auto",
    )
    client = _NoArgPeekClient(rates)
    pricer, _store, _now = _make_pricer(tmp_path, client, now=now)
    assert pricer.current_rates(LEAGUE) == (pytest.approx(30.0), pytest.approx(0.5))
    assert client.calls == 1


def test_stale_old_disk_rates_fall_back_to_manual_config(tmp_path: Path) -> None:
    now = [100_000.0]
    yesterday = now[0] - 8 * 86400.0  # beyond the 7-day grace period
    stale = CurrencyRates(
        league=LEAGUE,
        divine_to_chaos=20.0,
        exalted_to_chaos=0.0526,
        fetched_at=yesterday,
        source="cache",
        divine_fetched_at=yesterday,
        exalted_fetched_at=yesterday,
        stale=True,
    )
    pricer, _store, _now = _make_pricer(
        tmp_path,
        _NoArgPeekClient(stale),
        now=now,
        divine_to_chaos_ratio=22.3,
        exalted_to_chaos_ratio=0.0556,
    )
    assert pricer.current_rates(LEAGUE) == (
        pytest.approx(22.3),
        pytest.approx(0.0556),
    )

    # Stale without timestamp also uses config; a non-stale legacy fake with no
    # timestamps keeps its own values.
    stale_no_ts = CurrencyRates(
        league=LEAGUE,
        divine_to_chaos=20.0,
        exalted_to_chaos=0.0526,
        fetched_at=0.0,
        source="cache",
        stale=True,
    )
    pricer2, _store2, _now2 = _make_pricer(
        tmp_path, _NoArgPeekClient(stale_no_ts), now=now, name="stale2.db"
    )
    assert pricer2.current_rates(LEAGUE) == (
        pytest.approx(22.3),
        pytest.approx(0.0556),
    )

    legacy = CurrencyRates(
        league=LEAGUE,
        divine_to_chaos=33.0,
        exalted_to_chaos=0.1,
        fetched_at=0.0,
        source="auto",
        stale=False,
    )
    pricer3, _store3, _now3 = _make_pricer(
        tmp_path, _NoArgPeekClient(legacy), now=now, name="legacy.db"
    )
    assert pricer3.current_rates(LEAGUE) == (
        pytest.approx(33.0),
        pytest.approx(0.1),
    )


def test_currency_properties_reject_stale_rates(tmp_path: Path) -> None:
    now = [1_000_000.0]
    old = now[0] - 8 * 86400.0
    stale = CurrencyRates(
        league=LEAGUE,
        divine_to_chaos=20.0,
        exalted_to_chaos=0.0526,
        fetched_at=old,
        source="cache",
        divine_fetched_at=old,
        exalted_fetched_at=old,
        stale=True,
    )

    class Client:
        metadata = None

        def get_currency_rates(self, league: str, force_refresh: bool = False):
            return stale

        def peek_currency_rates(self, league: str | None = None):
            return stale

    pricer, _store, _now = _make_pricer(tmp_path, Client(), now=now)
    assert pricer.divine_to_chaos == pytest.approx(22.3)
    assert pricer.exalted_to_chaos == pytest.approx(0.0556)


def test_recent_real_rate_beats_manual_default(tmp_path: Path) -> None:
    now = [1_000_000.0]
    old = now[0] - 24 * 3600.0
    rates = CurrencyRates(
        league=LEAGUE,
        divine_to_chaos=20.0,
        exalted_to_chaos=0.0526,
        fetched_at=old,
        source="cache",
        divine_fetched_at=old,
        exalted_fetched_at=old,
        stale=True,
    )
    pricer, _store, _now = _make_pricer(tmp_path, _NoArgPeekClient(rates), now=now)
    assert pricer.current_rates(LEAGUE) == (
        pytest.approx(20.0),
        pytest.approx(0.0526),
    )


def test_tier_and_weighted_helpers_tolerate_non_finite_values() -> None:
    thresholds = DEFAULT_CONFIG["thresholds"]
    assert tier_for_price_chaos(float("nan"), thresholds) != PriceTier.GOLD
    assert tier_for_price_chaos(float("inf"), thresholds) != PriceTier.GOLD
    assert tier_for_price_chaos(float("-inf"), thresholds) != PriceTier.GOLD
    assert math.isfinite(
        weighted_median([1.0, float("nan"), 3.0], [1.0, 1.0, 1.0])
    )
    assert math.isfinite(
        weighted_quantile([1.0, float("inf"), 3.0], [1.0, 1.0, 1.0], 0.5)
    )


# ---------------------------------------------------------------------------
# 4. Bounds display / safe range / fallback reasons
# ---------------------------------------------------------------------------


def test_safe_price_range_swaps_reversed_bounds_before_anchor_clamp() -> None:
    low, high = _safe_price_range(10.0, 5.0, 7.0)
    assert (low, high) == (pytest.approx(5.0), pytest.approx(10.0))


def test_local_gold_proof_displays_widened_lower_bound(tmp_path: Path) -> None:
    pricer, store, _now = _make_pricer(tmp_path)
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
        q_floor, 30.0, 30.0, "chaos", 30.0, 30.0,
        n_sellers=5, total=50, trade_url="u",
    )
    item = _item(
        _stats(eff=10, drop=60), corrupted=True, revives=0
    )
    est, needs = pricer.evaluate_local(item, LEAGUE)
    assert est.price_tier == PriceTier.GOLD
    assert est.confidence_level == CONFIDENCE_FIABLE
    assert est.market_price == pytest.approx(28.5)
    assert est.quick_sell == pytest.approx(28.5)
    assert est.price_range_low_c == pytest.approx(28.5)
    assert est.price_range_high_c == pytest.approx(28.5 * 1.15)
    assert est.lower_bound_c == pytest.approx(30.0)
    assert est.price_bound == "lower"
    assert needs is False


def test_local_bracket_uses_widened_bounds_for_display_and_confidence(
    tmp_path: Path,
) -> None:
    pricer, store, _now = _make_pricer(tmp_path)
    item = _item(_stats(eff=20), corrupted=True, revives=0)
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
        q_floor, 4.0, 4.0, "chaos", 4.0, 4.0,
        n_sellers=5, total=50, trade_url="u",
    )
    store.upsert_listings(
        LEAGUE,
        True,
        [
            _listing(f"Br{i}", p, _stats(eff=60, iir=60, mrar=60, pack=40, drop=120))
            for i, p in enumerate((4.5, 5.0, 5.5))
        ],
        divine_to_chaos=120.0,
    )
    bounds = store.compute_bounds(item, LEAGUE)
    assert bounds.lower_widened_c is not None and bounds.upper_widened_c is not None
    lw = float(bounds.lower_widened_c)
    uw = float(bounds.upper_widened_c)
    est, _needs = pricer.evaluate_local(item, LEAGUE)
    assert est.price_bound == "approx"
    assert est.price_range_low_c == pytest.approx(min(lw, uw))
    assert est.price_range_high_c == pytest.approx(max(lw, uw))
    assert est.market_price == pytest.approx((lw + uw) / 2.0)
    assert est.quick_sell == pytest.approx(lw)
    assert "élargie" in est.reason
    assert "élargie" in est.explanation[0]


def test_local_gray_proof_displays_widened_upper_bound(tmp_path: Path) -> None:
    pricer, store, _now = _make_pricer(tmp_path)
    item = _item(_stats(eff=20), corrupted=True, revives=0)
    store.upsert_listings(
        LEAGUE,
        True,
        [
            _listing(f"Gray{i}", 0.5, _stats(eff=60, iir=60, mrar=60, pack=40, drop=120))
            for i in range(3)
        ],
        divine_to_chaos=120.0,
    )
    est, needs = pricer.evaluate_local(item, LEAGUE)
    assert est.price_tier == PriceTier.GRAY
    assert est.market_price == pytest.approx(0.5 * 1.05)
    assert est.quick_sell == pytest.approx(0.5 * 1.05)
    assert est.price_range_low_c == pytest.approx(0.0)
    assert est.price_range_high_c == pytest.approx(0.5 * 1.05)
    assert est.price_bound == "upper"
    assert needs is False


def test_local_bounds_only_fallbacks_use_widened_bounds_and_honest_confidence(
    tmp_path: Path,
) -> None:
    pricer, store, _now = _make_pricer(tmp_path)
    item = _item(_stats(drop=60), corrupted=True, revives=0)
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
        q_floor, 3.0, 3.0, "chaos", 3.0, 3.0,
        n_sellers=5, total=50, trade_url="u",
    )
    est_l, needs_l = pricer.evaluate_local(item, LEAGUE)
    assert est_l.market_price == pytest.approx(3.0 * 0.95)
    assert est_l.quick_sell == pytest.approx(3.0 * 0.95)
    assert est_l.price_bound == "lower"
    assert est_l.confidence_level == CONFIDENCE_A_CONFIRMER
    assert est_l.reason.startswith(CONFIDENCE_A_CONFIRMER)
    assert est_l.lower_bound_c == pytest.approx(3.0)
    assert needs_l is True

    # Upper-only bound fallback (synthetic bounds, no comparables).
    pricer2, store2, _now2 = _make_pricer(tmp_path, name="upper.db")
    pricer2._estimate_from_comparables = (  # type: ignore[method-assign]
        lambda *_a, **_k: (None, None)
    )
    store2.compute_bounds = lambda **_kw: MonotonicBounds(  # type: ignore[method-assign]
        lower_c=None,
        upper_c=5.0,
        lower_widened_c=None,
        upper_widened_c=5.25,
        lower_age_sec=None,
        upper_age_sec=None,
    )
    est_u, needs_u = pricer2.evaluate_local(item, LEAGUE)
    assert est_u.market_price == pytest.approx(5.25)
    assert est_u.quick_sell == pytest.approx(5.25)
    assert est_u.price_bound == "upper"
    assert est_u.confidence_level == CONFIDENCE_A_CONFIRMER
    assert est_u.reason.startswith(CONFIDENCE_A_CONFIRMER)
    assert est_u.unverified is True
    assert needs_u is True


def test_local_weak_fallback_reason_matches_confidence(tmp_path: Path) -> None:
    pricer, store, _now = _make_pricer(tmp_path)
    item = _item(_stats(drop=100), corrupted=False, revives=0)
    # Every listing satisfies the site bucket minimum (drop >= 100) so it is a
    # valid comparable. Only one sits within the verified distance; the two
    # others are beyond it (but still close), forcing the weak-but-reasonable
    # local fallback path ("À confirmer") instead of a verified "Fiable" one.
    store.upsert_listings(
        LEAGUE,
        False,
        [
            _listing("CW0", 8.0, _stats(drop=100)),
            _listing("CW1", 8.0, _stats(drop=125)),
            _listing("CW2", 8.0, _stats(drop=125)),
        ],
        divine_to_chaos=120.0,
    )
    est, needs = pricer.evaluate_local(item, LEAGUE)
    assert est.confidence_level == CONFIDENCE_A_CONFIRMER
    assert est.unverified is True
    assert est.reason.startswith(f"{CONFIDENCE_A_CONFIRMER} — ")
    assert needs is True


# ---------------------------------------------------------------------------
# 5. Site bucket exact positive stats (no top-2 selection)
# ---------------------------------------------------------------------------


def test_site_bucket_includes_all_positive_stats_exactly() -> None:
    thresholds = DEFAULT_CONFIG["thresholds"]

    drop_iir = _item(_stats(drop=80, iir=40))
    bucket = build_site_bucket_key(drop_iir, thresholds, LEAGUE)
    assert dict(bucket.top_stats) == {
        "item_rarity": 40,
        "waystone_drop_chance": 80,
    }
    assert bucket.top_stats == tuple(sorted(bucket.top_stats))
    assert len(bucket.top_stats) == 2

    # All positive header stats are kept exactly (no top-2, no ratio threshold).
    full = build_site_bucket_key(
        _item(WaystoneStats(
            monster_effectiveness=45, item_rarity=26, monster_rarity=48,
            pack_size=7, waystone_drop_chance=125,
        )),
        thresholds,
        LEAGUE,
    )
    assert full.top_stats == (
        ("item_rarity", 26),
        ("monster_effectiveness", 45),
        ("monster_rarity", 48),
        ("pack_size", 7),
        ("waystone_drop_chance", 125),
    )
    assert dict(
        build_site_bucket_key(_item(_stats(eff=45, drop=102)), thresholds, LEAGUE).top_stats
    ) == {"monster_effectiveness": 45, "waystone_drop_chance": 102}
    assert dict(
        build_site_bucket_key(_item(_stats(eff=45, drop=140)), thresholds, LEAGUE).top_stats
    ) == {"monster_effectiveness": 45, "waystone_drop_chance": 140}
    assert dict(
        build_site_bucket_key(_item(_stats(drop=102)), thresholds, LEAGUE).top_stats
    ) == {"waystone_drop_chance": 102}
    assert dict(
        build_site_bucket_key(_item(_stats(eff=30)), thresholds, LEAGUE).top_stats
    ) == {"monster_effectiveness": 30}
    t16 = _item(_stats(iir=68, pack=8, drop=100), tier=16)
    assert dict(build_site_bucket_key(t16, thresholds, LEAGUE).top_stats) == {
        "item_rarity": 68,
        "pack_size": 8,
        "waystone_drop_chance": 100,
    }
    empty = _item(WaystoneStats())
    assert build_site_bucket_key(empty, thresholds, LEAGUE).top_stats == ()


# ---------------------------------------------------------------------------
# 6. Calibration logging only with real live listings
# ---------------------------------------------------------------------------


class _EmptyLiveClient:
    metadata = None

    def __init__(self) -> None:
        self.calls: list[BucketKey] = []
        self.last_route_id: str | None = None

    def search_price_comparables(self, bucket: BucketKey, pinned_route: str | None = None):
        self.calls.append(bucket)
        return [], f"https://example.test/{bucket.to_str()}", 0


def test_calibration_not_logged_when_live_is_empty(tmp_path: Path) -> None:
    client = _EmptyLiveClient()
    pricer, _store, _now = _make_pricer(tmp_path, client)
    item = _item(_stats(drop=102))
    est1 = pricer.verify_single_item_live(item)
    assert est1.live_results == []
    assert "sans annonce exploitable" in est1.reason
    assert pricer.calibration_stats(LEAGUE)["count"] == 0

    est2 = pricer.price_waystone_live(item)
    assert est2.live_results == []
    assert pricer.calibration_stats(LEAGUE)["count"] == 0


# ---------------------------------------------------------------------------
# 7. Route truthfulness and parallel wave restriction
# ---------------------------------------------------------------------------


class _RouteClient:
    metadata = None

    def __init__(
        self,
        listings: list[ComparableListing],
        actual_route: str | None,
        *,
        fail: bool = False,
    ) -> None:
        self.listings = listings
        self.actual_route = actual_route
        self.fail = fail
        self.last_route_id: str | None = None
        self.calls: list[tuple[BucketKey, str | None, tuple[str, ...] | None]] = []

    def search_price_comparables(
        self,
        bucket: BucketKey,
        pinned_route: str | None = None,
        allowed_route_ids: tuple[str, ...] | None = None,
    ):
        self.calls.append((bucket, pinned_route, allowed_route_ids))
        if self.fail:
            raise RuntimeError("route failure")
        self.last_route_id = self.actual_route
        return (
            list(self.listings),
            f"https://example.test/{bucket.to_str()}",
            len(self.listings),
        )


def test_verify_single_item_live_sets_real_route_and_reason(tmp_path: Path) -> None:
    stats = _stats(drop=102)
    item = _item(stats)
    listings = [_listing(f"S{i}", 15.0, stats) for i in range(5)]
    client = _RouteClient(listings, "isp-2")
    pricer, _store, _now = _make_pricer(tmp_path, client)
    est = pricer.verify_single_item_live(item)
    assert est.market_price == pytest.approx(15.0)
    assert getattr(est, "live_route_id", None) == "isp-2"
    assert "via isp-2" in est.reason


def test_capture_scan_bucket_reports_actual_failover_route(tmp_path: Path) -> None:
    stats = _stats(drop=100)
    item = _item(stats)
    bucket = build_site_bucket_key(item, DEFAULT_CONFIG["thresholds"], LEAGUE)
    client = _RouteClient([_listing("S0", 15.0, stats)], "isp-2")
    pricer, _store, _now = _make_pricer(tmp_path, client)
    _used, _listings, _url, _total, actual_route = pricer._capture_scan_bucket(
        bucket, "isp-1"
    )
    assert actual_route == "isp-2"
    assert client.calls[-1][2] is None  # single sequential bucket keeps failover


def test_parallel_wave_capture_restricts_each_bucket_to_its_route(tmp_path: Path) -> None:
    stats_high = _stats(eff=50, drop=140)
    stats_low = _stats(eff=20, drop=80)
    b1 = build_site_bucket_key(_item(stats_high), DEFAULT_CONFIG["thresholds"], LEAGUE)
    b2 = build_site_bucket_key(_item(stats_low), DEFAULT_CONFIG["thresholds"], LEAGUE)
    client = _RouteClient([], None)
    pricer, _store, _now = _make_pricer(tmp_path, client)
    consumed, results, err = pricer._run_query_wave_capture(
        [b1, b2], ["isp-1", "isp-2"]
    )
    assert err is None
    assert consumed == 2
    assert set(results) == {b1.to_str(), b2.to_str()}
    allowed_by_bucket = {
        bucket.to_str(): allowed for bucket, _pinned, allowed in client.calls
    }
    assert allowed_by_bucket[b1.to_str()] == ("isp-1",)
    assert allowed_by_bucket[b2.to_str()] == ("isp-2",)


# ---------------------------------------------------------------------------
# 8. Partial parallel wave application before error policy
# ---------------------------------------------------------------------------


def test_partial_parallel_wave_applies_successes_before_error_policy(
    tmp_path: Path,
) -> None:
    high_stats = _stats(eff=57, iir=25, mrar=23, pack=9, drop=145)
    low_stats = _stats(eff=10, iir=15, mrar=5, pack=5, drop=80)
    high = _item(high_stats, name="High", x=0)
    low = _item(low_stats, name="Low", x=1)
    good_key = build_site_bucket_key(
        high, DEFAULT_CONFIG["thresholds"], LEAGUE
    ).to_str()
    good_listings = [_listing(f"Good{i}", 15.0, high_stats) for i in range(5)]

    class PartialClient:
        metadata = None

        def __init__(self, pool: EgressPool) -> None:
            self._egress_pool = pool
            self.last_route_id: str | None = None
            self.calls: list[BucketKey] = []

        def search_price_comparables(
            self,
            bucket: BucketKey,
            pinned_route: str | None = None,
            allowed_route_ids: tuple[str, ...] | None = None,
        ):
            self.calls.append(bucket)
            self.last_route_id = pinned_route or (
                allowed_route_ids[0] if allowed_route_ids else None
            )
            if bucket.to_str() == good_key:
                return (
                    list(good_listings),
                    f"https://example.test/{bucket.to_str()}",
                    len(good_listings),
                )
            raise RuntimeError("one bucket failed")

    pool = EgressPool(
        [
            ("isp-1", "http://127.0.0.1:1"),
            ("isp-2", "http://127.0.0.1:2"),
        ],
        tmp_path / "routes",
    )
    client = PartialClient(pool)
    pricer, _store, _now = _make_pricer(
        tmp_path,
        client,
        multi_ip_enabled=True,
        multi_ip_parallel=True,
        max_auto_searches_per_scan=2,
    )
    updates: list[list[Any]] = []
    ests = pricer.price_batch(
        [high, low],
        max_searches=2,
        on_update=updates.append,
        stop_on_api_error=True,
    )
    by_name = {est.item.name: est for est in ests}
    assert by_name["High"].market_price == pytest.approx(15.0)
    assert by_name["High"].live_results
    assert by_name["High"].from_cache is False
    assert len(updates) >= 2
    last_by_name = {est.item.name: est for est in updates[-1]}
    assert last_by_name["High"].market_price == pytest.approx(15.0)
    assert last_by_name["High"].live_results

    # With stop_on_api_error=False the error is still raised AFTER applying
    # the successful bucket's live estimate.
    client2 = PartialClient(
        EgressPool(
            [
                ("isp-1", "http://127.0.0.1:1"),
                ("isp-2", "http://127.0.0.1:2"),
            ],
            tmp_path / "routes2",
        )
    )
    pricer2, _store2, _now2 = _make_pricer(
        tmp_path,
        client2,
        name="audit2.db",
        multi_ip_enabled=True,
        multi_ip_parallel=True,
        max_auto_searches_per_scan=2,
    )
    updates2: list[list[Any]] = []
    with pytest.raises(RuntimeError, match="one bucket failed"):
        pricer2.price_batch(
            [high, low],
            max_searches=2,
            on_update=updates2.append,
            stop_on_api_error=False,
        )
    last_by_name2 = {est.item.name: est for est in updates2[-1]}
    assert last_by_name2["High"].market_price == pytest.approx(15.0)
    assert last_by_name2["High"].live_results


# ---------------------------------------------------------------------------
# 9. Small safe fixes
# ---------------------------------------------------------------------------


class _QuoteStore:
    def __init__(self, quote: Any) -> None:
        self.quote = quote

    def get_exact_quote(self, bucket: BucketKey, max_age_sec: float):
        return self.quote


def _quote_row(
    *, total: int, n_sellers: int, f3: float | None, median: float | None
) -> SimpleNamespace:
    return SimpleNamespace(
        total=total,
        n_sellers=n_sellers,
        f3_price_c=f3,
        median_price_c=median,
    )


def test_is_bucket_cached_rejects_incomplete_positive_total_quotes() -> None:
    bucket = BucketKey(
        tier=15,
        corrupted=True,
        revives_zero=True,
        top_stats=(),
        exclude_bricks=False,
        currency="chaos",
        league=LEAGUE,
    )
    cases = [
        (None, False),
        (_quote_row(total=20, n_sellers=0, f3=None, median=None), False),
        (_quote_row(total=20, n_sellers=3, f3=None, median=15.0), False),
        (_quote_row(total=20, n_sellers=3, f3=15.0, median=None), False),
        (_quote_row(total=0, n_sellers=0, f3=None, median=None), True),
        (_quote_row(total=20, n_sellers=3, f3=15.0, median=15.0), True),
    ]
    for quote, expected in cases:
        client = _NoClient()
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["league"] = LEAGUE
        pricer = WaystonePricer(cfg, client, _QuoteStore(quote), clock=lambda: 1.0)
        assert pricer._is_bucket_cached(bucket) is expected


def test_is_obvious_big_peak_ignores_non_positive_thresholds() -> None:
    thresholds = copy.deepcopy(DEFAULT_CONFIG["thresholds"])
    thresholds["peak_stats"] = {key: 0 for key in STAT_KEYS}
    thresholds["t16_high_stats"] = {key: 0 for key in STAT_KEYS}
    assert is_obvious_big_peak(_item(WaystoneStats(), tier=15), thresholds) is False
    assert is_obvious_big_peak(_item(WaystoneStats(), tier=16), thresholds) is False

    thresholds["peak_stats"]["monster_effectiveness"] = 45
    assert is_obvious_big_peak(
        _item(_stats(eff=45), tier=15), thresholds
    ) is True
    assert is_obvious_big_peak(
        _item(_stats(eff=44), tier=15), thresholds
    ) is False


def test_deduplicate_by_seller_handles_missing_or_none_account_name() -> None:
    listings = [
        SimpleNamespace(
            listing_id="L1", account_name=None, price_amount=5.0, price_currency="chaos"
        ),
        SimpleNamespace(
            listing_id="L2", price_amount=3.0, price_currency="chaos"
        ),
        SimpleNamespace(
            listing_id="L3", account_name="Seller#1", price_amount=10.0,
            price_currency="chaos",
        ),
        SimpleNamespace(
            listing_id="L4", account_name=" seller#1 ", price_amount=8.0,
            price_currency="chaos",
        ),
        SimpleNamespace(
            listing_id="L5", account_name="NaN", price_amount=float("nan"),
            price_currency="chaos",
        ),
    ]
    deduped = deduplicate_by_seller(listings)  # type: ignore[arg-type]
    assert [lst.listing_id for lst in deduped] == ["L2", "L1", "L4"]
    assert [float(lst.price_amount) for lst in deduped] == [3.0, 5.0, 8.0]


def test_heuristic_baseline_handles_unknown_revives_prudently(tmp_path: Path) -> None:
    stats = _stats(eff=20, drop=80)
    pricer, _store, _now = _make_pricer(tmp_path)
    base_rev0 = pricer._heuristic_baseline_c(
        _item(stats, corrupted=True, revives=0)
    )
    base_none = pricer._heuristic_baseline_c(
        _item(stats, corrupted=True, revives=None)
    )
    base_rev3 = pricer._heuristic_baseline_c(
        _item(stats, corrupted=True, revives=3)
    )
    assert 0.0 < base_rev3 < base_none < base_rev0


# ---------------------------------------------------------------------------
# 10. Warm cache: ISP-only rate/metadata restrictions and failed routes
# ---------------------------------------------------------------------------


def _warm_listings_for_bucket(
    bucket: BucketKey, n: int = 5
) -> tuple[list[ComparableListing], str, int]:
    thresholds = dict(bucket.top_stats)
    stats = _stats(
        eff=int(thresholds.get("monster_effectiveness", 0)),
        iir=int(thresholds.get("item_rarity", 0)),
        mrar=int(thresholds.get("monster_rarity", 0)),
        pack=int(thresholds.get("pack_size", 0)),
        drop=int(thresholds.get("waystone_drop_chance", 0)),
    )
    listings = [
        _listing(
            f"WarmSeller{i}",
            float(10 + i),
            stats,
            tier=bucket.tier,
            revives=0 if bucket.revives_zero else None,
            listing_id=f"{bucket.to_str()}-warm-{i}",
        )
        for i in range(n)
    ]
    return listings, f"https://example.test/{bucket.to_str()}", n


class _WarmGuardClient:
    metadata = None

    def __init__(self, pool: EgressPool) -> None:
        self._egress_pool = pool
        self.calls: list[dict[str, Any]] = []
        self.restrictions: list[tuple[str, ...]] = []
        self.exchange_calls = 0
        self.metadata_calls = 0

    def get_currency_rates(self, league: str, force_refresh: bool = False):
        self.exchange_calls += 1
        raise AssertionError("warm cache must not refresh exchange rates")

    def ensure_metadata(self, *args: Any, **kwargs: Any):
        self.metadata_calls += 1
        raise AssertionError("warm cache must not fetch metadata")

    @contextmanager
    def restrict_egress_routes(self, allowed: Any):
        self.restrictions.append(tuple(allowed))
        yield

    def search_price_comparables(
        self,
        bucket: BucketKey,
        pinned_route: str | None = None,
        allowed_route_ids: Any = None,
        max_wait_seconds: float | None = None,
    ):
        self.calls.append(
            {
                "bucket": bucket,
                "pinned": pinned_route,
                "allowed": tuple(allowed_route_ids)
                if allowed_route_ids is not None
                else None,
                "max_wait": max_wait_seconds,
            }
        )
        return _warm_listings_for_bucket(bucket)


def test_warm_cache_jobs_never_refresh_rates_or_metadata_outside_isp(
    tmp_path: Path,
) -> None:
    now = [10_000.0]
    config = copy.deepcopy(DEFAULT_CONFIG)
    config["league"] = LEAGUE
    config["auto_currency_rates"] = True
    pool = EgressPool(
        [
            ("direct", None),
            ("isp-1", "http://127.0.0.1:1"),
            ("isp-2", "http://127.0.0.1:2"),
        ],
        tmp_path / "routes",
        clock=lambda: now[0],
    )
    store = MarketStore(tmp_path / "warm_guard.db", clock=lambda: now[0])
    client = _WarmGuardClient(pool)
    pricer = WaystonePricer(config, client, store, clock=lambda: now[0])

    done, _msg = pricer.warm_cache_pass(max_jobs=2)
    assert done == 2
    assert client.exchange_calls == 0
    assert client.metadata_calls == 0
    assert len(client.calls) == 2
    for call in client.calls:
        assert call["pinned"] in {"isp-1", "isp-2"}
        assert call["allowed"] == (call["pinned"],)
        assert call["max_wait"] is not None and 0.0 < call["max_wait"] <= 10.0
    assert client.restrictions
    assert all(set(r) <= {"isp-1", "isp-2"} for r in client.restrictions)

    calls_before = len(client.calls)
    done_anchors, _msg2 = pricer.warm_stale_anchors(max_anchors=2)
    assert done_anchors >= 1
    assert client.exchange_calls == 0
    assert client.metadata_calls == 0
    assert len(client.calls) > calls_before
    for call in client.calls:
        assert call["pinned"] in {"isp-1", "isp-2"}
        assert call["allowed"] == (call["pinned"],)
    assert all(set(r) <= {"isp-1", "isp-2"} for r in client.restrictions)
    store.close()


def test_warm_route_state_excludes_pool_failed_until_routes(
    tmp_path: Path,
) -> None:
    pool_clock = [1000.0]
    sleeps: list[float] = []
    pool = EgressPool(
        [
            ("direct", None),
            ("isp-1", "http://127.0.0.1:1"),
            ("isp-2", "http://127.0.0.1:2"),
        ],
        tmp_path / "routes_failed",
        clock=lambda: pool_clock[0],
        sleeper=lambda dt: sleeps.append(float(dt)),
    )
    # Transient failure cooldown (e.g. 502/network) does not block the route's
    # search limiter; warm must still exclude it without sleeping.
    pool.mark_route_failed("isp-1", 300.0)
    assert pool._failed_until["isp-1"] > pool_clock[0]

    now = [20_000.0]
    config = copy.deepcopy(DEFAULT_CONFIG)
    config["league"] = LEAGUE
    config["auto_currency_rates"] = False
    store = MarketStore(tmp_path / "warm_failed.db", clock=lambda: now[0])
    client = _WarmGuardClient(pool)
    pricer = WaystonePricer(config, client, store, clock=lambda: now[0])

    proxied, usable = pricer._warm_isp_route_state()
    assert set(proxied) == {"isp-1", "isp-2"}
    assert usable == ["isp-2"]

    done, _msg = pricer.warm_cache_pass(max_jobs=1)
    assert done == 1
    assert len(client.calls) == 1
    assert client.calls[0]["pinned"] == "isp-2"
    assert client.calls[0]["allowed"] == ("isp-2",)
    assert sleeps == []
    assert all(call["pinned"] != "direct" for call in client.calls)

    # Defensive compatibility: a fake pool without _failed_until is supported.
    assert pricer._warm_route_failed_remaining(SimpleNamespace(), "isp-1") == 0.0
    store.close()
