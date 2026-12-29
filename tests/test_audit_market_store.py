"""Non-regression tests for market_store reliability audit fixes."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from waystone_oracle.market_store import (
    MarketStore,
    convert_to_chaos,
)
from waystone_oracle.models import (
    BucketKey,
    ComparableListing,
    WaystoneItem,
    WaystoneStats,
)

LEAGUE = "Standard"


def _item(
    stats: WaystoneStats,
    *,
    tier: int = 15,
    corrupted: bool = False,
    revives: int | None = 0,
) -> WaystoneItem:
    return WaystoneItem(
        name="AuditItem",
        base_type=f"Waystone (Tier {tier})",
        tier=tier,
        corrupted=corrupted,
        revives=revives,
        stats=stats,
    )


def _listing(
    listing_id: str,
    seller: str,
    price_amount: float,
    stats: WaystoneStats,
    *,
    currency: str = "chaos",
    indexed: str = "now",
    tier: int = 15,
    revives: int | None = 0,
    has_brick: bool = False,
) -> ComparableListing:
    return ComparableListing(
        listing_id=listing_id,
        account_name=seller,
        price_amount=price_amount,
        price_currency=currency,
        indexed=indexed,
        tier=tier,
        revives=revives,
        stats=stats,
        has_major_brick=has_brick,
    )


def _floor_bucket() -> BucketKey:
    return BucketKey(
        tier=15,
        corrupted=False,
        revives_zero=True,
        top_stats=(),
        exclude_bricks=False,
        currency="chaos",
        league=LEAGUE,
    )


# ---------------------------------------------------------------------------
# 1) kNN seller dedup happens AFTER distance (not after cheapest price)
# ---------------------------------------------------------------------------


def test_get_nearest_listings_dedups_seller_after_distance(tmp_path: Path) -> None:
    stats_near = WaystoneStats(waystone_drop_chance=100)
    stats_far = WaystoneStats(waystone_drop_chance=0)
    item = _item(stats_near)
    store = MarketStore(tmp_path / "market.db", clock=lambda: 1000.0)
    store.upsert_listings(
        LEAGUE,
        False,
        [
            _listing("A-near", "SellerA", 18.0, stats_near),
            _listing("A-far", "SellerA", 5.0, stats_far),
            _listing("B-near", "SellerB", 17.0, stats_near),
            _listing("C-near", "SellerC", 19.0, stats_near),
        ],
        divine_to_chaos=100.0,
        fetched_at=1000.0,
    )
    results = store.get_nearest_listings(item, LEAGUE, max_k=8)
    ids = [lst.listing_id for lst, _dist in results]
    prices = {lst.price_chaos for lst, _dist in results}
    # SellerA must keep the near 18c listing, never be replaced by their 5c lot.
    assert "A-near" in ids
    assert "A-far" not in ids
    assert prices == {17.0, 18.0, 19.0}
    store.close()


def test_get_nearest_comparable_listings_keeps_seller_after_max_distance(
    tmp_path: Path,
) -> None:
    stats_near = WaystoneStats(waystone_drop_chance=100)
    stats_far = WaystoneStats(waystone_drop_chance=0)
    item = _item(stats_near)
    store = MarketStore(tmp_path / "market.db", clock=lambda: 1000.0)
    store.upsert_listings(
        LEAGUE,
        False,
        [
            _listing("A-near", "SellerA", 18.0, stats_near),
            _listing("A-far", "SellerA", 5.0, stats_far),
            _listing("B-near", "SellerB", 17.0, stats_near),
            _listing("C-near", "SellerC", 19.0, stats_near),
        ],
        divine_to_chaos=100.0,
        fetched_at=1000.0,
    )
    results = store.get_nearest_comparable_listings(
        item, LEAGUE, max_distance=0.5, max_k=8
    )
    ids = [lst.listing_id for lst, _dist in results]
    assert ids == ["B-near", "A-near", "C-near"]
    assert all(dist <= 0.5 for _lst, dist in results)
    store.close()


def test_empty_sellers_are_not_merged_by_knn_dedup(tmp_path: Path) -> None:
    stats = WaystoneStats(waystone_drop_chance=100)
    item = _item(stats)
    store = MarketStore(tmp_path / "market.db", clock=lambda: 1000.0)
    insert = (
        "INSERT INTO listings ("
        "listing_id, league, seller, price_c, raw_price, raw_currency, indexed, "
        "tier, corrupted, rev0, has_brick, s1, s2, s3, s4, s5, fetched_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
    )
    for lid, price in (("blank-1", 10.0), ("blank-2", 12.0)):
        store._conn.execute(
            insert,
            (
                lid, LEAGUE, "", price, price, "chaos", "now",
                15, 0, 1, 0, 0, 0, 0, 0, 100, 1000.0,
            ),
        )
    store._conn.commit()
    results = store.get_nearest_listings(item, LEAGUE, max_k=8)
    assert {lst.listing_id for lst, _dist in results} == {"blank-1", "blank-2"}
    store.close()


# ---------------------------------------------------------------------------
# 2) Validation NaN/Inf, transactions, floor quotes, calibration, bounds
# ---------------------------------------------------------------------------


def test_convert_to_chaos_rejects_non_finite_and_bad_rates() -> None:
    assert convert_to_chaos(3.0, "exalted", 100.0, 0.0526) == pytest.approx(
        3.0 * 0.0526
    )
    assert convert_to_chaos(2.0, "  DIVINE ", 30.0, 0.5) == pytest.approx(60.0)
    assert convert_to_chaos(5.0, " Chaos ", float("nan"), 0.0) == pytest.approx(5.0)

    for bad in (None, "3.0", True, float("nan"), float("inf"), float("-inf")):
        assert convert_to_chaos(bad, "chaos", 30.0, 0.5) is None

    assert convert_to_chaos(1.0, "divine", float("nan"), 0.5) is None
    assert convert_to_chaos(1.0, "divine", 0.0, 0.5) is None
    assert convert_to_chaos(1.0, "divine", -5.0, 0.5) is None
    assert convert_to_chaos(1.0, "divine", float("inf"), 0.5) is None
    assert convert_to_chaos(1.0, "exalted", 30.0, 0.0) is None
    assert convert_to_chaos(1.0, "exalted", 30.0, float("inf")) is None
    assert convert_to_chaos(1.0, "mirror", 30.0, 0.5) is None
    assert convert_to_chaos(1.0, None, 30.0, 0.5) is None  # type: ignore[arg-type]


def test_upsert_listings_skips_invalid_rows_and_bad_batch_inputs(
    tmp_path: Path,
) -> None:
    stats = WaystoneStats(waystone_drop_chance=100)
    store = MarketStore(tmp_path / "market.db", clock=lambda: 1000.0)
    valid = _listing("valid", "SellerV", 10.0, stats)
    invalid = [
        _listing("bad-nan", "SellerN", float("nan"), stats),
        _listing("bad-inf", "SellerI", float("inf"), stats),
        _listing("bad-zero", "SellerZ", 0.0, stats),
        _listing("bad-neg", "SellerG", -3.0, stats),
        _listing("bad-cur", "SellerC", 10.0, stats, currency="alch"),
        _listing("bad-seller", "   ", 10.0, stats),
        _listing("", "   ", 10.0, stats),
    ]
    inserted = store.upsert_listings(
        LEAGUE, False, [valid, *invalid], divine_to_chaos=100.0, fetched_at=1000.0
    )
    assert inserted == 1
    rows = store._conn.execute("SELECT listing_id, price_c FROM listings").fetchall()
    assert [str(r["listing_id"]) for r in rows] == ["valid"]
    assert float(rows[0]["price_c"]) == pytest.approx(10.0)

    # Invalid rates or timestamps must not insert or leave open transactions.
    assert store.upsert_listings(
        LEAGUE,
        False,
        [_listing("rate-bad", "SellerR", 10.0, stats)],
        divine_to_chaos=float("nan"),
        fetched_at=1000.0,
    ) == 0
    assert store.upsert_listings(
        LEAGUE,
        False,
        [_listing("ts-bad", "SellerT", 10.0, stats)],
        divine_to_chaos=100.0,
        exalted_to_chaos=0.0,
        fetched_at=1000.0,
    ) == 0
    assert store.upsert_listings(
        LEAGUE,
        False,
        [_listing("ts-nan", "SellerT", 10.0, stats)],
        divine_to_chaos=100.0,
        fetched_at=float("nan"),
    ) == 0
    assert (
        store._conn.execute("SELECT COUNT(*) FROM listings").fetchone()[0] == 1
    )
    assert not store._conn.in_transaction
    store.close()


def test_upsert_listings_rolls_back_on_sqlite_error(tmp_path: Path) -> None:
    stats = WaystoneStats(waystone_drop_chance=100)
    store = MarketStore(tmp_path / "market.db", clock=lambda: 1000.0)
    store._conn.execute(
        "CREATE TRIGGER boom_listings BEFORE INSERT ON listings "
        "BEGIN SELECT RAISE(ABORT, 'boom'); END"
    )
    store._conn.commit()
    with pytest.raises(sqlite3.Error):
        store.upsert_listings(
            LEAGUE,
            False,
            [_listing("boom", "SellerB", 10.0, stats)],
            divine_to_chaos=100.0,
            fetched_at=1000.0,
        )
    assert not store._conn.in_transaction
    store.close()


def test_upsert_floor_quote_refuses_invalid_values(tmp_path: Path) -> None:
    store = MarketStore(tmp_path / "market.db", clock=lambda: 1000.0)
    bucket = _floor_bucket()
    invalid_calls = [
        (float("nan"), 1.0, 5, 50, "chaos", 1000.0),
        (float("inf"), 1.0, 5, 50, "chaos", 1000.0),
        (-1.0, 1.0, 5, 50, "chaos", 1000.0),
        (0.0, 1.0, 5, 50, "chaos", 1000.0),
        (3.0, float("nan"), 5, 50, "chaos", 1000.0),
        (3.0, -2.0, 5, 50, "chaos", 1000.0),
        (3.0, 3.5, -1, 50, "chaos", 1000.0),
        (3.0, 3.5, 5, -4, "chaos", 1000.0),
        (3.0, 3.5, 5, 50, "   ", 1000.0),
        (3.0, 3.5, 5, 50, "chaos", float("nan")),
        (3.0, 3.5, 5, 50, "chaos", float("inf")),
    ]
    for f3, median, n_sellers, total, currency, fetched_at in invalid_calls:
        store.upsert_floor_quote(
            bucket,
            f3,
            median,
            currency,
            f3,
            median,
            n_sellers,
            total,
            "u",
            fetched_at=fetched_at,
        )
    assert store.get_quote_row(bucket) is None
    assert not store._conn.in_transaction

    store.upsert_floor_quote(
        bucket, 3.0, 3.5, "chaos", 3.0, 3.5, 5, 50, "u", fetched_at=1000.0
    )
    row = store.get_quote_row(bucket)
    assert row is not None
    assert row.f3_price_c == pytest.approx(3.0)
    assert row.median_price_c == pytest.approx(3.5)
    store.close()


def test_upsert_floor_quote_rolls_back_on_sqlite_error(tmp_path: Path) -> None:
    store = MarketStore(tmp_path / "market.db", clock=lambda: 1000.0)
    store._conn.execute(
        "CREATE TRIGGER boom_quotes BEFORE INSERT ON floor_quotes "
        "BEGIN SELECT RAISE(ABORT, 'boom'); END"
    )
    store._conn.commit()
    with pytest.raises(sqlite3.Error):
        store.upsert_floor_quote(
            _floor_bucket(),
            3.0,
            3.5,
            "chaos",
            3.0,
            3.5,
            5,
            50,
            "u",
            fetched_at=1000.0,
        )
    assert not store._conn.in_transaction
    store.close()


def test_log_price_calibration_validates_confidence_trims_and_rolls_back(
    tmp_path: Path,
) -> None:
    store = MarketStore(tmp_path / "market.db", clock=lambda: 1000.0)
    assert store.log_price_calibration(LEAGUE, 15, "Inconnue", 10.0, 11.0) is False
    assert store.log_price_calibration(LEAGUE, 15, "", 10.0, 11.0) is False
    assert (
        store._conn.execute("SELECT COUNT(*) FROM price_calibration").fetchone()[0]
        == 0
    )

    assert store.log_price_calibration(
        "  Standard  ", 15, " Fiable ", 10.0, 11.0, "  isp-1  "
    ) is True
    assert store.log_price_calibration(
        LEAGUE, 16, "à confirmer", 10.0, 8.0, "isp-2"
    ) is True
    rows = store._conn.execute(
        "SELECT league, confidence, route FROM price_calibration ORDER BY id"
    ).fetchall()
    assert [(r["league"], r["confidence"], r["route"]) for r in rows] == [
        ("Standard", "Fiable", "isp-1"),
        (LEAGUE, "À confirmer", "isp-2"),
    ]

    store._conn.execute(
        "CREATE TRIGGER boom_cal BEFORE INSERT ON price_calibration "
        "BEGIN SELECT RAISE(ABORT, 'boom'); END"
    )
    store._conn.commit()
    assert store.log_price_calibration(LEAGUE, 15, "Fiable", 10.0, 11.0) is False
    assert not store._conn.in_transaction
    store.close()


def test_compute_bounds_min_sellers_and_inconsistent_clears_comparables(
    tmp_path: Path,
) -> None:
    bucket = _floor_bucket()
    item = _item(WaystoneStats(waystone_drop_chance=100))
    stats = WaystoneStats(waystone_drop_chance=100)

    store = MarketStore(tmp_path / "bounds.db", clock=lambda: 1000.0)
    store.upsert_floor_quote(
        bucket, 1.0, 1.0, "chaos", 1.0, 1.0, 5, 50, "u", fetched_at=1000.0
    )
    store.upsert_listings(
        LEAGUE,
        False,
        [
            _listing("L1", "S1", 10.0, stats),
            _listing("L2", "S2", 11.0, stats),
            _listing("L3", "S3", 12.0, stats),
        ],
        divine_to_chaos=100.0,
        fetched_at=1000.0,
    )
    for min_sellers in (0, -5, "2", "abc", True, None):
        bounds = store.compute_bounds(
            item, LEAGUE, min_sellers=min_sellers  # type: ignore[arg-type]
        )
        assert bounds.lower_c == pytest.approx(1.0)
        assert bounds.upper_c is not None
    store.close()

    # Inconsistency: quote L=50 > listing U=12 => clear bounds AND comparables.
    store2 = MarketStore(tmp_path / "inconsistent.db", clock=lambda: 1000.0)
    store2.upsert_floor_quote(
        bucket, 50.0, 50.0, "chaos", 50.0, 50.0, 5, 50, "u", fetched_at=1000.0
    )
    store2.upsert_listings(
        LEAGUE,
        False,
        [
            _listing("L1", "S1", 10.0, stats),
            _listing("L2", "S2", 11.0, stats),
            _listing("L3", "S3", 12.0, stats),
        ],
        divine_to_chaos=100.0,
        fetched_at=1000.0,
    )
    bounds = store2.compute_bounds(item, LEAGUE, min_sellers=3)
    assert bounds.inconsistent is True
    assert bounds.lower_c is None and bounds.upper_c is None
    assert bounds.dominating_listings == []
    assert bounds.upper_distinct_sellers == 0
    store2.close()


def test_compute_bounds_ignores_non_finite_or_non_positive_sql_rows(
    tmp_path: Path,
) -> None:
    bucket = _floor_bucket()
    stats = WaystoneStats(waystone_drop_chance=100)
    item = _item(stats)
    store = MarketStore(tmp_path / "invalid_sql.db", clock=lambda: 1000.0)
    store.upsert_floor_quote(
        bucket, 5.0, 5.0, "chaos", 5.0, 5.0, 5, 50, "u", fetched_at=1000.0
    )
    store._conn.execute(
        "UPDATE floor_quotes SET f3_price_c = ? WHERE query_key = ?",
        (-10.0, bucket.to_str()),
    )
    store.upsert_listings(
        LEAGUE,
        False,
        [
            _listing("L1", "S1", 10.0, stats),
            _listing("L2", "S2", 11.0, stats),
            _listing("L3", "S3", 12.0, stats),
        ],
        divine_to_chaos=100.0,
        fetched_at=1000.0,
    )
    store._conn.execute(
        "UPDATE listings SET price_c = ? WHERE listing_id = 'L1'", (-3.0,)
    )
    store._conn.commit()
    bounds = store.compute_bounds(item, LEAGUE, min_sellers=3)
    assert bounds.lower_c is None
    # Only 2 valid sellers remain: no upper bound for min_sellers=3.
    assert bounds.upper_c is None
    assert bounds.upper_distinct_sellers == 2
    store.close()


# ---------------------------------------------------------------------------
# 3) Stable synthetic listing IDs + metadata refresh on conflict
# ---------------------------------------------------------------------------


def test_upsert_listings_stable_id_without_price_and_refreshes_metadata(
    tmp_path: Path,
) -> None:
    stats = WaystoneStats(
        monster_effectiveness=10,
        item_rarity=20,
        monster_rarity=30,
        pack_size=40,
        waystone_drop_chance=100,
    )
    store = MarketStore(tmp_path / "market.db", clock=lambda: 1000.0)
    assert store.upsert_listings(
        LEAGUE,
        False,
        [_listing("", "SellerAuto", 10.0, stats, currency="chaos")],
        divine_to_chaos=100.0,
        fetched_at=1000.0,
    ) == 1
    row1 = store._conn.execute("SELECT * FROM listings").fetchone()
    lid = str(row1["listing_id"])
    assert lid
    assert "10.0" not in lid

    assert store.upsert_listings(
        LEAGUE,
        False,
        [_listing("", "SellerAuto", 25.0, stats, currency="chaos")],
        divine_to_chaos=100.0,
        fetched_at=1100.0,
    ) == 1
    rows = store._conn.execute("SELECT * FROM listings").fetchall()
    assert len(rows) == 1
    assert str(rows[0]["listing_id"]) == lid
    assert float(rows[0]["price_c"]) == pytest.approx(25.0)
    assert float(rows[0]["raw_price"]) == pytest.approx(25.0)
    assert float(rows[0]["fetched_at"]) == pytest.approx(1100.0)

    # Same explicit listing_id with changed metadata/stats updates in place.
    updated_stats = WaystoneStats(
        monster_effectiveness=99,
        item_rarity=88,
        monster_rarity=77,
        pack_size=66,
        waystone_drop_chance=155,
    )
    assert store.upsert_listings(
        LEAGUE,
        True,
        [
            _listing(
                "explicit-1",
                "SellerOne",
                0.12,
                updated_stats,
                currency="divine",
                indexed="later",
                tier=16,
                revives=3,
                has_brick=True,
            )
        ],
        divine_to_chaos=100.0,
        fetched_at=2000.0,
    ) == 1
    assert store.upsert_listings(
        LEAGUE,
        False,
        [
            _listing(
                "explicit-1",
                "SellerTwo",
                0.10,
                updated_stats,
                currency="divine",
                indexed="latest",
                tier=16,
                revives=3,
                has_brick=True,
            )
        ],
        divine_to_chaos=100.0,
        fetched_at=2200.0,
    ) == 1
    row = store._conn.execute(
        "SELECT * FROM listings WHERE listing_id = 'explicit-1'"
    ).fetchone()
    assert row is not None
    assert str(row["seller"]) == "SellerTwo"
    assert str(row["indexed"]) == "latest"
    assert str(row["raw_currency"]) == "divine"
    assert int(row["tier"]) == 16
    assert int(row["corrupted"]) == 0
    assert int(row["rev0"]) == 0
    assert int(row["has_brick"]) == 1
    assert tuple(int(row[f"s{i}"]) for i in range(1, 6)) == (99, 88, 77, 66, 155)
    assert float(row["price_c"]) == pytest.approx(10.0)
    assert float(row["raw_price"]) == pytest.approx(0.10)
    assert float(row["fetched_at"]) == pytest.approx(2200.0)
    store.close()


# ---------------------------------------------------------------------------
# 4) Schema/pragmas and idempotent close
# ---------------------------------------------------------------------------


def test_store_pragmas_and_close_idempotent(tmp_path: Path) -> None:
    store = MarketStore(tmp_path / "market.db", clock=lambda: 1000.0)
    timeout = int(store._conn.execute("PRAGMA busy_timeout").fetchone()[0])
    assert timeout == 30000
    version = int(store._conn.execute("PRAGMA user_version").fetchone()[0])
    assert version == 4
    store.close()
    store.close()
