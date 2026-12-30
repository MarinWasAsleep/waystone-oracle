from __future__ import annotations

from pathlib import Path

from waystone_oracle.config import DEFAULT_CONFIG
from waystone_oracle.market_store import MarketStore
from waystone_oracle.models import WaystoneItem, WaystoneStats
from waystone_oracle.pricing import (
    WaystonePricer,
    build_site_bucket_key,
    just_under,
    majority_floor,
    majority_price,
)
from waystone_oracle.trade_client import Trade2Client


def test_a_few_price_fixers_are_skipped() -> None:
    assert majority_floor([1, 1, 10, 10, 10, 11, 11, 12, 12, 13]) == (10.0, 2)
    assert majority_floor([5, 5, 5, 10, 10, 10, 11, 11, 12, 12]) == (10.0, 3)
    assert majority_floor([1, 10, 10]) == (10.0, 1)


def test_a_large_cheap_group_is_the_market_not_a_lowball() -> None:
    assert majority_floor([17] * 5 + [140] * 5) == (17.0, 0)


def test_list_price_sits_just_under_the_majority() -> None:
    quick, typical, skipped = majority_price([3, 30, 30, 31, 32, 33, 60])
    assert (quick, typical, skipped) == (29.0, 31.0, 1)
    assert just_under(3.0) == 2.5
    assert just_under(1.0) == 1.0


def test_a_recent_live_check_wins_over_the_local_estimate(tmp_path: Path) -> None:
    now = [1_000_000.0]
    store = MarketStore(tmp_path / "market.db", clock=lambda: now[0])
    client = Trade2Client(DEFAULT_CONFIG, tmp_path / "client")
    pricer = WaystonePricer(DEFAULT_CONFIG, client, store, clock=lambda: now[0])
    item = WaystoneItem(
        name="Test",
        base_type="Waystone (Tier 15)",
        tier=15,
        rarity="rare",
        corrupted=True,
        revives=0,
        stats=WaystoneStats(29, 10, 48, 23, 125),
        explicit_mods=[],
        brick_mods=[],
        parsed_mod_values={},
    )
    bucket = build_site_bucket_key(item, DEFAULT_CONFIG["thresholds"], league="L")
    store.upsert_floor_quote(bucket, 54.0, 62.0, "any", 54.0, 62.0, 10, 310, "")

    estimate, needs_live = pricer.evaluate_local(item, league="L")

    assert (estimate.quick_sell, estimate.market_price) == (54.0, 62.0)
    assert not needs_live and not estimate.unverified

    now[0] += 7 * 3600
    later, _ = pricer.evaluate_local(item, league="L")
    assert later.market_price != 62.0
