"""SQLite local market price table (floor_quotes + listings) and monotonic bounds engine.

Architecture (reviewed with Claude Opus):
- Two lean SQLite tables:
    1. `floor_quotes`: cached query floors F3(q) (3rd cheapest distinct seller for
       minimum thresholds q1..q5, within a (league, status, tier, corrupted, rev0, brick_mode) partition).
    2. `listings`: real Instant Buyout listings ingested from every /fetch (anchors + live checks).
- Monotonicity rules (zero ML, zero sampling bias):
    - Lower bound `L`: max widened F3(q) * (1 - m(age)) over fresh raw-chaos
      `floor_quotes` that X satisfies (`q <= X` on all 5 stats).
      * Only neutral `brick_mode='any'` quotes are used (danger mods are not bricks).
      * Divine quotes are fallback display evidence, never monotone lower bounds.
      * An isolated listing NEVER gives a lower bound (a single seller can overprice).
    - Upper bound `U`: for each distinct seller keep the cheapest dominating listing,
      widen each by `1 + m(age)`, sort widened and pick the `min_sellers`-th cheapest.
      Listings must dominate X (`listing >= X` on all 5 stats, same league/tier/corrupted/rev0).
      * Neutral: danger mods (bricks) are ignored on both sides.
- Age widening:
    - `m(age)` grows smoothly from 5% (fresh) to 20% (at TTL=60 min).
    - `L' = L * (1 - m(age_L))`, `U' = U * (1 + m(age_U))`, selected per candidate
      BEFORE picking the aggregate bound.
    - If raw L > U, both bounds are cleared and `inconsistent=True`.
"""

from __future__ import annotations

import hashlib
import math
import sqlite3
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from waystone_oracle.comparables_model import Sample
from waystone_oracle.models import (
    CONFIDENCE_A_CONFIRMER,
    CONFIDENCE_FIABLE,
    CONFIDENCE_PEU_FIABLE,
    BucketKey,
    ComparableListing,
    MonotonicBounds,
    WaystoneItem,
    WaystoneStats,
)

STAT_ORDER = (
    "monster_effectiveness",
    "item_rarity",
    "monster_rarity",
    "pack_size",
    "waystone_drop_chance",
)

_STAT_COLUMNS: dict[str, str] = {
    "monster_effectiveness": "s1",
    "item_rarity": "s2",
    "monster_rarity": "s3",
    "pack_size": "s4",
    "waystone_drop_chance": "s5",
}

# Asymmetric weighted distance for the nearest-neighbor comparable model.
# Drop chance is the dominant pricing stat; each stat is normalized by a scale.
COMPARABLE_WEIGHTS: dict[str, float] = {
    "waystone_drop_chance": 2.0,
    "monster_effectiveness": 1.5,
    "item_rarity": 1.0,
    "pack_size": 1.0,
    "monster_rarity": 0.7,
}
COMPARABLE_SCALES: dict[str, float] = {
    "waystone_drop_chance": 20.0,
    "monster_effectiveness": 15.0,
    "item_rarity": 15.0,
    "pack_size": 10.0,
    "monster_rarity": 20.0,
}


def comparable_distance(
    item_stats: WaystoneStats,
    listing_stats: WaystoneStats,
    worse_penalty: float = 1.2,
    better_factor: float = 0.9,
) -> float:
    """Weighted asymmetric kNN distance between an item and a listing.

    A listing that is WORSE than the item on a stat is a weaker/lower
    comparable and gets a slight penalty (default *1.2). A listing that is
    BETTER gets a mild *0.9 tightening, while far-superior values still grow
    large through the normalized scales and are filtered by ``max_distance``.
    """
    i_d = item_stats.as_dict()
    l_d = listing_stats.as_dict()
    total = 0.0
    for key in STAT_ORDER:
        diff = float(l_d.get(key, 0)) - float(i_d.get(key, 0))
        if diff == 0.0:
            continue
        w = COMPARABLE_WEIGHTS[key]
        scale = COMPARABLE_SCALES[key]
        factor = worse_penalty if diff < 0 else better_factor
        total += w * (diff / scale) ** 2 * factor
    return math.sqrt(max(0.0, total))


@dataclass
class FloorQuoteRow:
    query_key: str
    league: str
    status: str
    tier: int
    corrupted: bool
    rev0: bool
    brick_mode: str  # "clean" (NOT bricks) or "any" (bricks allowed)
    q1: int  # monster_effectiveness
    q2: int  # item_rarity
    q3: int  # monster_rarity
    q4: int  # pack_size
    q5: int  # waystone_drop_chance
    f3_price_c: float | None
    median_price_c: float | None
    raw_currency: str
    raw_f3_price: float | None
    raw_median_price: float | None
    n_sellers: int
    total: int
    trade_url: str
    fetched_at: float


def bucket_key_from_quote_row(row: FloorQuoteRow) -> BucketKey:
    """Reconstruct the exact ``BucketKey`` that produced a stored floor quote.

    Site-faithful buckets (``status='site'``) always carry all five exact stats
    (including zeros), ``currency='any'``, the stored rarity, no max bounds and
    no brick exclusion. The rarity/currency/max bounds are recovered from the
    canonical ``query_key`` stored alongside the row.
    """
    stats_by_key = {
        "monster_effectiveness": int(row.q1),
        "item_rarity": int(row.q2),
        "monster_rarity": int(row.q3),
        "pack_size": int(row.q4),
        "waystone_drop_chance": int(row.q5),
    }
    if row.status == "site":
        top_stats = tuple(
            sorted((key, value) for key, value in stats_by_key.items() if value > 0)
        )
        currency = "any"
    else:
        top_stats = tuple(
            sorted((key, value) for key, value in stats_by_key.items() if value > 0)
        )
        currency = (row.raw_currency or "chaos").strip() or "chaos"

    rarity = ""
    min_mod_count: int | None = None
    max_stats: tuple[tuple[str, int], ...] = ()
    qk = str(row.query_key)
    marker = "|nobrick="
    if marker in qk:
        tail = qk.split(marker, 1)[1]
        parts = tail.split("|")
        if row.status != "site" and len(parts) >= 2 and parts[1]:
            currency = parts[1]
        for part in parts[1:]:
            if part.startswith("rarity="):
                rarity = part.split("=", 1)[1]
            elif part.startswith("mods>="):
                try:
                    parsed_mods = int(part.split(">=", 1)[1])
                except ValueError:
                    parsed_mods = None
                if parsed_mods is not None and parsed_mods >= 0:
                    min_mod_count = parsed_mods
    if row.status != "site":
        max_marker = "|max:"
        if max_marker in qk:
            chunk = qk.split(max_marker, 1)[1].split("|", 1)[0]
            parsed: list[tuple[str, int]] = []
            for spec in chunk.split(","):
                if "<=" not in spec:
                    continue
                key, raw_value = spec.split("<=", 1)
                try:
                    parsed.append((key, int(raw_value)))
                except ValueError:
                    continue
            max_stats = tuple(sorted(parsed))

    return BucketKey(
        tier=int(row.tier),
        corrupted=bool(row.corrupted),
        revives_zero=bool(row.rev0),
        top_stats=top_stats,
        exclude_bricks=(str(row.brick_mode) == "clean"),
        currency=currency,
        league=str(row.league),
        status=str(row.status),
        max_stats=max_stats,
        rarity=rarity,
        min_mod_count=min_mod_count,
    )


def age_margin(age_seconds: float, ttl_seconds: float = 3600.0) -> float:
    """Linearly widen bounds from 5% (fresh) to 20% (at ttl_seconds), capped at 30%."""
    if age_seconds <= 0:
        return 0.05
    ratio = min(1.5, age_seconds / max(1.0, ttl_seconds))
    return min(0.30, 0.05 + 0.15 * ratio)


def near_comparable_tolerance(item_stat: int) -> int:
    """Max allowed excess for one stat of a near-comparable listing.

    ``max(5, ceil(10% of item stat))`` — e.g. item stat 31 allows up to +5,
    stat 110 allows up to +11. Listings far above the item are NOT comparables.
    """
    base = max(0, int(item_stat))
    return max(5, math.ceil(0.10 * base))


def _finite_real(value: object) -> float | None:
    """Return ``value`` as a finite float, rejecting bool/None/text/NaN/Inf."""
    if value is None or isinstance(value, (bool, str, bytes, bytearray)):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(num):
        return None
    return num


def _positive_rate(value: object) -> float | None:
    num = _finite_real(value)
    if num is None or num <= 0.0:
        return None
    return num


def _nonnegative_int(value: object) -> int | None:
    """Coerce a non-negative integer, rejecting bool/text/non-finite floats."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(num) or num != math.floor(num):
        return None
    ivalue = int(num)
    if ivalue < 0:
        return None
    return ivalue


def _min_stats_filter(
    min_stats: Any,
) -> tuple[list[str], list[int]]:
    """Build SQL clauses ``sN >= ?`` for key-stat minimums (mapping STAT_ORDER).

    Accepts a ``dict[str, int]`` or an iterable of ``(stat_key, min_value)``
    pairs. Unknown stat keys and non-positive/malformed values are ignored so
    legacy callers passing the default empty value keep their exact behavior.
    """
    if not min_stats:
        return [], []
    if isinstance(min_stats, Mapping):
        raw_items: list[Any] = list(min_stats.items())
    else:
        try:
            raw_items = list(min_stats)
        except TypeError:
            return [], []
    clauses: list[str] = []
    params: list[int] = []
    seen: set[str] = set()
    for entry in raw_items:
        try:
            key, raw_value = entry
        except (TypeError, ValueError):
            continue
        stat_key = str(key)
        column = _STAT_COLUMNS.get(stat_key)
        if column is None or column in seen:
            continue
        value = _nonnegative_int(raw_value)
        if value is None or value <= 0:
            continue
        seen.add(column)
        clauses.append(f"{column} >= ?")
        params.append(value)
    return clauses, params


def _optional_positive_price(value: object) -> tuple[float | None, bool]:
    if value is None:
        return None, True
    num = _finite_real(value)
    if num is None or num <= 0.0:
        return None, False
    return num, True


def _seller_key(row: sqlite3.Row) -> str:
    """Normalized seller key; never merges blank sellers together."""
    return str(row["seller"] or "").strip().lower() or str(row["listing_id"])


def _listing_from_row(
    row: sqlite3.Row,
    price_c: float | None = None,
) -> ComparableListing:
    return ComparableListing(
        listing_id=str(row["listing_id"]),
        account_name=str(row["seller"]),
        price_amount=float(row["raw_price"]),
        price_currency=str(row["raw_currency"]),
        indexed=str(row["indexed"]),
        tier=int(row["tier"]),
        revives=0 if bool(row["rev0"]) else None,
        stats=WaystoneStats(
            monster_effectiveness=int(row["s1"]),
            item_rarity=int(row["s2"]),
            monster_rarity=int(row["s3"]),
            pack_size=int(row["s4"]),
            waystone_drop_chance=int(row["s5"]),
        ),
        has_major_brick=bool(row["has_brick"]),
        price_chaos=float(row["price_c"] if price_c is None else price_c),
    )


def convert_to_chaos(
    amount: float,
    currency: str,
    divine_to_chaos: float,
    exalted_to_chaos: float = 1.0,
) -> float | None:
    amount_f = _finite_real(amount)
    if amount_f is None:
        return None
    if not isinstance(currency, str):
        return None
    cur = currency.strip().lower()
    if cur == "chaos":
        result = amount_f
    elif cur == "divine":
        rate = _positive_rate(divine_to_chaos)
        if rate is None:
            return None
        result = amount_f * rate
    elif cur == "exalted":
        rate = _positive_rate(exalted_to_chaos)
        if rate is None:
            return None
        result = amount_f * rate
    else:
        return None
    if not math.isfinite(result):
        return None
    return result


class MarketStore:
    """Thread-safe SQLite store for floor_quotes and listings."""

    def __init__(
        self,
        db_path: Path,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self._lock = threading.Lock()
        self._closed = False
        self._conn = sqlite3.connect(
            str(db_path), check_same_thread=False, timeout=30
        )
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            try:
                cur.executescript(
                    """
                PRAGMA journal_mode=WAL;
                PRAGMA synchronous=NORMAL;
                PRAGMA busy_timeout=30000;

                CREATE TABLE IF NOT EXISTS floor_quotes (
                    query_key TEXT PRIMARY KEY,
                    league TEXT NOT NULL,
                    status TEXT NOT NULL,
                    tier INTEGER NOT NULL,
                    corrupted INTEGER NOT NULL,
                    rev0 INTEGER NOT NULL,
                    brick_mode TEXT NOT NULL,
                    q1 INTEGER NOT NULL,
                    q2 INTEGER NOT NULL,
                    q3 INTEGER NOT NULL,
                    q4 INTEGER NOT NULL,
                    q5 INTEGER NOT NULL,
                    f3_price_c REAL,
                    median_price_c REAL,
                    raw_currency TEXT NOT NULL,
                    raw_f3_price REAL,
                    raw_median_price REAL,
                    n_sellers INTEGER NOT NULL,
                    total INTEGER NOT NULL,
                    trade_url TEXT NOT NULL,
                    fetched_at REAL NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_fq_partition
                ON floor_quotes(league, status, tier, corrupted, rev0, fetched_at);

                CREATE TABLE IF NOT EXISTS listings (
                    listing_id TEXT PRIMARY KEY,
                    league TEXT NOT NULL,
                    seller TEXT NOT NULL,
                    price_c REAL NOT NULL,
                    raw_price REAL NOT NULL,
                    raw_currency TEXT NOT NULL,
                    indexed TEXT NOT NULL,
                    tier INTEGER NOT NULL,
                    corrupted INTEGER NOT NULL,
                    rev0 INTEGER NOT NULL,
                    has_brick INTEGER NOT NULL,
                    s1 INTEGER NOT NULL,
                    s2 INTEGER NOT NULL,
                    s3 INTEGER NOT NULL,
                    s4 INTEGER NOT NULL,
                    s5 INTEGER NOT NULL,
                    fetched_at REAL NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_list_partition
                ON listings(league, tier, corrupted, rev0, fetched_at);

                CREATE TABLE IF NOT EXISTS price_calibration (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    at REAL NOT NULL,
                    league TEXT NOT NULL,
                    item_tier INTEGER NOT NULL,
                    confidence TEXT NOT NULL,
                    local_price_c REAL NOT NULL,
                    live_price_c REAL NOT NULL,
                    relative_error REAL NOT NULL,
                    route TEXT NOT NULL DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_cal_league_at
                ON price_calibration(league, at);
                """
                )
            except sqlite3.Error:
                # executescript auto-commits before/after; still clear any
                # transaction state so the connection is not left dirty.
                try:
                    self._conn.rollback()
                except sqlite3.Error:
                    pass
                raise
            try:
                version = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
                if version < 2:
                    # Schema/data v2: neutral danger mods (no brick exclusion), tighter
                    # 5-stat buckets and corrected Divine/Exalted rates. Purge pre-v2
                    # quotes/listings once so stale asymmetric/inflated data cannot
                    # distort the new pricing tiers.
                    self._conn.execute("DELETE FROM floor_quotes")
                    self._conn.execute("DELETE FROM listings")
                    self._conn.execute("PRAGMA user_version = 2")
                    version = 2
                if version < 3:
                    # Schema/data v3: comparable kNN pricing over real listings + targeted
                    # band buckets. Purge stale floor_quotes (old exact/comparable bogus
                    # quotes) but PRESERVE real listings: their schema is unchanged and
                    # they are the genuine ask data used by the comparables model.
                    self._conn.execute("DELETE FROM floor_quotes")
                    self._conn.execute("PRAGMA user_version = 3")
                    version = 3
                if version < 4:
                    # Schema/data v4: relaxed top-2 key-stat site queries. Purge once the
                    # thin illiquid all-5-stats exact clusters that overpriced items:
                    #  - site floor_quotes with fewer than 20 total matches (tiny illiquid
                    #    exact-stat buckets);
                    #  - expensive divine listings (>= 80c) captured from those bad exact
                    #    queries. Cheap anchor listings/quotes are preserved.
                    self._conn.execute(
                        "DELETE FROM floor_quotes WHERE status = 'site' AND total < 20"
                    )
                    self._conn.execute(
                        "DELETE FROM listings "
                        "WHERE LOWER(raw_currency) = 'divine' AND price_c >= 80"
                    )
                    self._conn.execute("PRAGMA user_version = 4")
                    version = 4
                self._conn.commit()
            except sqlite3.Error:
                try:
                    self._conn.rollback()
                except sqlite3.Error:
                    pass
                raise

    def close(self) -> None:
        with self._lock:
            if getattr(self, "_closed", False):
                return
            self._closed = True
            try:
                if self._conn.in_transaction:
                    self._conn.rollback()
            except Exception:
                pass
            try:
                self._conn.close()
            except Exception:
                pass

    def clear_all(self) -> None:
        with self._lock:
            try:
                self._conn.execute("DELETE FROM floor_quotes")
                self._conn.execute("DELETE FROM listings")
                self._conn.commit()
            except sqlite3.Error:
                try:
                    self._conn.rollback()
                except sqlite3.Error:
                    pass
                raise

    def prune_expired(self, quote_ttl_sec: float, listing_ttl_sec: float) -> None:
        now = self.clock()
        with self._lock:
            try:
                self._conn.execute("DELETE FROM floor_quotes WHERE fetched_at < ?", (now - quote_ttl_sec * 2.0,))
                self._conn.execute("DELETE FROM listings WHERE fetched_at < ?", (now - listing_ttl_sec,))
                self._conn.commit()
            except sqlite3.Error:
                try:
                    self._conn.rollback()
                except sqlite3.Error:
                    pass
                raise

    def upsert_floor_quote(
        self,
        bucket: BucketKey,
        f3_price_c: float | None,
        median_price_c: float | None,
        raw_currency: str,
        raw_f3_price: float | None,
        raw_median_price: float | None,
        n_sellers: int,
        total: int,
        trade_url: str,
        fetched_at: float | None = None,
    ) -> None:
        f3, ok_f3 = _optional_positive_price(f3_price_c)
        median, ok_median = _optional_positive_price(median_price_c)
        raw_f3, ok_raw_f3 = _optional_positive_price(raw_f3_price)
        raw_median, ok_raw_median = _optional_positive_price(raw_median_price)
        sellers_n = _nonnegative_int(n_sellers)
        total_n = _nonnegative_int(total)
        raw_cur = raw_currency.strip() if isinstance(raw_currency, str) else ""
        ts_candidate = self.clock() if fetched_at is None else fetched_at
        ts = _finite_real(ts_candidate)
        if (
            not ok_f3
            or not ok_median
            or not ok_raw_f3
            or not ok_raw_median
            or not raw_cur
            or sellers_n is None
            or total_n is None
            or ts is None
        ):
            # Refuse malformed quotes without touching the database.
            # NOTE: finite negative timestamps are preserved for compatibility
            # with synthetic clocks/tests that subtract long ages from small epochs.
            return
        q1, q2, q3, q4, q5 = bucket.stat_vector()
        brick_mode = "clean" if bucket.exclude_bricks else "any"
        with self._lock:
            try:
                self._conn.execute(
                    """
                    INSERT INTO floor_quotes (
                        query_key, league, status, tier, corrupted, rev0, brick_mode,
                        q1, q2, q3, q4, q5,
                        f3_price_c, median_price_c, raw_currency, raw_f3_price, raw_median_price,
                        n_sellers, total, trade_url, fetched_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(query_key) DO UPDATE SET
                        f3_price_c=excluded.f3_price_c,
                        median_price_c=excluded.median_price_c,
                        raw_currency=excluded.raw_currency,
                        raw_f3_price=excluded.raw_f3_price,
                        raw_median_price=excluded.raw_median_price,
                        n_sellers=excluded.n_sellers,
                        total=excluded.total,
                        trade_url=excluded.trade_url,
                        fetched_at=excluded.fetched_at
                    """,
                    (
                        bucket.to_str(),
                        bucket.league,
                        bucket.status,
                        bucket.tier,
                        int(bucket.corrupted),
                        int(bucket.revives_zero),
                        brick_mode,
                        q1, q2, q3, q4, q5,
                        f3,
                        median,
                        raw_cur,
                        raw_f3,
                        raw_median,
                        sellers_n,
                        total_n,
                        str(trade_url or ""),
                        ts,
                    ),
                )
                self._conn.commit()
            except sqlite3.Error:
                try:
                    self._conn.rollback()
                except sqlite3.Error:
                    pass
                raise

    def upsert_listings(
        self,
        league: str,
        corrupted: bool,
        listings: list[ComparableListing],
        divine_to_chaos: float,
        exclude_account: str = "",
        fetched_at: float | None = None,
        exalted_to_chaos: float = 1.0,
    ) -> int:
        div_rate = _positive_rate(divine_to_chaos)
        exa_rate = _positive_rate(exalted_to_chaos)
        if div_rate is None or exa_rate is None:
            return 0
        ts_candidate = self.clock() if fetched_at is None else fetched_at
        ts = _finite_real(ts_candidate)
        if ts is None:
            return 0
        excl = str(exclude_account or "").strip().lower()
        rows: list[tuple] = []
        for lst in listings:
            try:
                seller = str(lst.account_name or "").strip()
                seller_low = seller.lower()
                if not seller_low:
                    continue
                if excl and (seller_low == excl or (not "#" in excl and seller_low.startswith(excl + "#"))):
                    continue
                raw_currency = (
                    str(lst.price_currency).strip()
                    if isinstance(lst.price_currency, str)
                    else ""
                )
                # Always convert from the raw price/currency with the current rates.
                # Never trust a stale `price_chaos` snapshot (it may be frozen at an
                # old Divine/Exalted rate).
                price_c = convert_to_chaos(
                    lst.price_amount,
                    raw_currency,
                    div_rate,
                    exa_rate,
                )
                if price_c is None or price_c <= 0:
                    continue
                raw_price = _finite_real(lst.price_amount)
                if raw_price is None or not raw_currency:
                    continue
                s1, s2, s3, s4, s5 = (int(v) for v in lst.stats.as_tuple())
                tier = int(lst.tier)
                corrupted_flag = int(bool(corrupted))
                # Ambiguity note: revives=None (unknown) is stored as rev0=0 for
                # schema/query compatibility; only an explicit revives=0 is rev0=1.
                rev0 = int(lst.revives == 0)
                has_brick = int(bool(lst.has_major_brick))
                raw_lid = (
                    str(lst.listing_id)
                    if lst.listing_id is not None
                    else ""
                )
                if raw_lid.strip():
                    lid = raw_lid
                else:
                    # Stable synthetic ID WITHOUT price: a seller price change maps
                    # to the same row and refreshes its price instead of leaving a
                    # stale-priced duplicate marked fresh.
                    id_material = "|".join(
                        (
                            "v1",
                            str(league or "").strip(),
                            str(tier),
                            str(corrupted_flag),
                            str(rev0),
                            seller_low,
                            f"{s1},{s2},{s3},{s4},{s5}",
                            raw_currency.lower(),
                        )
                    )
                    lid = "auto:" + hashlib.sha1(
                        id_material.encode("utf-8")
                    ).hexdigest()[:24]
                rows.append(
                    (
                        lid,
                        league,
                        seller,
                        price_c,
                        raw_price,
                        raw_currency,
                        str(lst.indexed or ""),
                        tier,
                        corrupted_flag,
                        rev0,
                        has_brick,
                        s1, s2, s3, s4, s5,
                        ts,
                    )
                )
            except (AttributeError, TypeError, ValueError, OverflowError):
                # Skip malformed caller rows rather than failing the whole batch.
                continue
        if not rows:
            return 0
        with self._lock:
            try:
                self._conn.executemany(
                    """
                    INSERT INTO listings (
                        listing_id, league, seller, price_c, raw_price, raw_currency, indexed,
                        tier, corrupted, rev0, has_brick, s1, s2, s3, s4, s5, fetched_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(listing_id) DO UPDATE SET
                        league=excluded.league,
                        seller=excluded.seller,
                        price_c=excluded.price_c,
                        raw_price=excluded.raw_price,
                        raw_currency=excluded.raw_currency,
                        indexed=excluded.indexed,
                        tier=excluded.tier,
                        corrupted=excluded.corrupted,
                        rev0=excluded.rev0,
                        has_brick=excluded.has_brick,
                        s1=excluded.s1,
                        s2=excluded.s2,
                        s3=excluded.s3,
                        s4=excluded.s4,
                        s5=excluded.s5,
                        fetched_at=excluded.fetched_at
                    """,
                    rows,
                )
                self._conn.commit()
            except sqlite3.Error:
                try:
                    self._conn.rollback()
                except sqlite3.Error:
                    pass
                raise
        return len(rows)

    def get_exact_quote(self, bucket: BucketKey, max_age_sec: float) -> FloorQuoteRow | None:
        cutoff = self.clock() - max_age_sec
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM floor_quotes WHERE query_key = ? AND fetched_at >= ?",
                (bucket.to_str(), cutoff),
            ).fetchone()
        return self._row_to_quote(row) if row is not None else None

    def get_quote_row(self, bucket: BucketKey | str) -> FloorQuoteRow | None:
        """Return the stored quote row for a bucket (or raw query_key), regardless of age."""
        key = bucket.to_str() if isinstance(bucket, BucketKey) else str(bucket)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM floor_quotes WHERE query_key = ?", (key,)
            ).fetchone()
        return self._row_to_quote(row) if row is not None else None

    def list_quote_rows(
        self, league: str, status: str | None = None
    ) -> list[FloorQuoteRow]:
        """List stored quote rows for a league, oldest first (optional status filter)."""
        with self._lock:
            if status is None:
                rows = self._conn.execute(
                    "SELECT * FROM floor_quotes WHERE league = ? "
                    "ORDER BY fetched_at ASC, query_key ASC",
                    (league,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM floor_quotes WHERE league = ? AND status = ? "
                    "ORDER BY fetched_at ASC, query_key ASC",
                    (league, status),
                ).fetchall()
        return [self._row_to_quote(row) for row in rows]

    def list_site_quote_candidates(
        self,
        league: str,
        min_age_sec: float,
        max_age_sec: float,
    ) -> list[tuple[FloorQuoteRow, BucketKey]]:
        """Oldest-first site buckets whose age is within [min_age, max_age]."""
        min_age = max(0.0, float(min_age_sec))
        max_age = max(0.0, float(max_age_sec))
        if max_age < min_age:
            return []
        now = self.clock()
        newest_ok = now - min_age
        oldest_ok = now - max_age
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM floor_quotes "
                "WHERE league = ? AND status = 'site' "
                "AND fetched_at <= ? AND fetched_at >= ? "
                "ORDER BY fetched_at ASC, query_key ASC",
                (league, newest_ok, oldest_ok),
            ).fetchall()
        result: list[tuple[FloorQuoteRow, BucketKey]] = []
        for row in rows:
            quote = self._row_to_quote(row)
            result.append((quote, bucket_key_from_quote_row(quote)))
        return result

    def get_stats_counts(self, league: str, quote_ttl_sec: float, listing_ttl_sec: float) -> tuple[int, int]:
        now = self.clock()
        with self._lock:
            q_cnt = self._conn.execute(
                "SELECT COUNT(*) FROM floor_quotes WHERE league = ? AND fetched_at >= ?",
                (league, now - quote_ttl_sec),
            ).fetchone()[0]
            l_cnt = self._conn.execute(
                "SELECT COUNT(*) FROM listings WHERE league = ? AND fetched_at >= ?",
                (league, now - listing_ttl_sec),
            ).fetchone()[0]
        return int(q_cnt), int(l_cnt)

    def log_price_calibration(
        self,
        league: str,
        item_tier: int,
        confidence: str,
        local_price_c: float,
        live_price_c: float,
        route: str = "",
    ) -> bool:
        """Record one local-vs-live price comparison (no sales tracking).

        ``relative_error`` is stored as an absolute fraction ``abs(live-local)/local``
        (e.g. 0.15 = 15 % error). Invalid, non-positive, NaN or infinite inputs are
        skipped and return False. Never raises for malformed caller data.
        """
        try:
            local = _finite_real(local_price_c)
            live = _finite_real(live_price_c)
            if local is None or live is None:
                return False
            if local <= 0.0 or live <= 0.0:
                return False
            if isinstance(item_tier, bool):
                return False
            tier = int(item_tier)
            rel_err = abs(live - local) / local
            if not math.isfinite(rel_err):
                return False
            ts = _finite_real(self.clock())
            if ts is None:
                return False
            raw_conf = str(confidence or "").strip()
            valid_confidences = {
                CONFIDENCE_FIABLE,
                CONFIDENCE_A_CONFIRMER,
                CONFIDENCE_PEU_FIABLE,
            }
            if raw_conf in valid_confidences:
                conf = raw_conf
            else:
                match = next(
                    (
                        label
                        for label in valid_confidences
                        if raw_conf.casefold() == label.casefold()
                    ),
                    None,
                )
                if match is None:
                    return False
                conf = match
            lg = str(league or "").strip()
            rt = str(route or "").strip()
            with self._lock:
                try:
                    self._conn.execute(
                        """
                        INSERT INTO price_calibration (
                            at, league, item_tier, confidence,
                            local_price_c, live_price_c, relative_error, route
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (ts, lg, tier, conf, local, live, rel_err, rt),
                    )
                    self._conn.commit()
                except sqlite3.Error:
                    try:
                        self._conn.rollback()
                    except sqlite3.Error:
                        pass
                    return False
            return True
        except (TypeError, ValueError, OverflowError):
            return False

    @staticmethod
    def _empty_calibration_summary() -> dict:
        return {
            "count": 0,
            "within_15pct": 0.0,
            "median_abs_pct_error": None,
            "by_confidence": {
                CONFIDENCE_FIABLE: {"count": 0, "within_15pct": 0.0},
                CONFIDENCE_A_CONFIRMER: {"count": 0, "within_15pct": 0.0},
                CONFIDENCE_PEU_FIABLE: {"count": 0, "within_15pct": 0.0},
            },
        }

    def calibration_summary(
        self,
        league: str | None = None,
        since_seconds: float | None = None,
    ) -> dict:
        """Aggregate local-vs-live calibration errors (safe when table is empty)."""
        empty = self._empty_calibration_summary()
        try:
            clauses: list[str] = []
            params: list[object] = []
            if league is not None and str(league).strip() != "":
                clauses.append("league = ?")
                params.append(str(league))
            if since_seconds is not None and not isinstance(since_seconds, bool):
                try:
                    since = float(since_seconds)
                except (TypeError, ValueError):
                    since = None
                if since is not None and math.isfinite(since):
                    since = max(0.0, since)
                    clauses.append("at >= ?")
                    params.append(float(self.clock()) - since)
            where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
            with self._lock:
                rows = self._conn.execute(
                    "SELECT confidence, relative_error FROM price_calibration" + where,
                    tuple(params),
                ).fetchall()
        except sqlite3.Error:
            return empty

        if not rows:
            return empty

        by_confidence = empty["by_confidence"]
        abs_errors_pct: list[float] = []
        within_hits = 0
        for row in rows:
            conf = str(row["confidence"] or "")
            try:
                rel = float(row["relative_error"])
            except (TypeError, ValueError):
                continue
            if not math.isfinite(rel):
                continue
            rel = abs(rel)
            err_pct = rel * 100.0
            abs_errors_pct.append(err_pct)
            hit = rel <= 0.15 + 1e-9
            if hit:
                within_hits += 1
            bucket = by_confidence.setdefault(
                conf, {"count": 0, "within_15pct": 0.0}
            )
            bucket["count"] = int(bucket["count"]) + 1
            if hit:
                bucket["_hits"] = int(bucket.get("_hits", 0)) + 1

        count = len(abs_errors_pct)
        if count == 0:
            return empty
        for conf, bucket in by_confidence.items():
            hits = int(bucket.pop("_hits", 0))
            bucket["within_15pct"] = (
                float(hits) / float(bucket["count"]) if bucket["count"] else 0.0
            )
        abs_errors_pct.sort()
        mid = count // 2
        if count % 2 == 1:
            median = abs_errors_pct[mid]
        else:
            median = (abs_errors_pct[mid - 1] + abs_errors_pct[mid]) / 2.0
        return {
            "count": count,
            "within_15pct": float(within_hits) / float(count),
            "median_abs_pct_error": float(median),
            "by_confidence": by_confidence,
        }

    def reprice_listings(
        self, league: str, divine_to_chaos: float, exalted_to_chaos: float
    ) -> int:
        """Re-convert stored Divine/Exalted asks at the current rates."""
        changed = 0
        with self._lock:
            for currency, rate in (
                ("divine", _positive_rate(divine_to_chaos)),
                ("exalted", _positive_rate(exalted_to_chaos)),
            ):
                if rate is None:
                    continue
                changed += self._conn.execute(
                    "UPDATE listings SET price_c = raw_price * ? "
                    "WHERE league = ? AND lower(raw_currency) = ?",
                    (rate, league, currency),
                ).rowcount
            self._conn.commit()
        return changed

    def get_model_samples(
        self, league: str, corrupted: bool, rev0: bool, max_age_sec: float
    ) -> list[Sample]:
        """Every priced listing of the partition, for the comparables model."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM listings WHERE league = ? AND corrupted = ? "
                "AND rev0 = ? AND fetched_at >= ? AND price_c > 0",
                (league, int(corrupted), int(rev0), self.clock() - max_age_sec),
            ).fetchall()
        samples: list[Sample] = []
        for r in rows:
            price = _finite_real(r["price_c"])
            fetched_at = _finite_real(r["fetched_at"])
            if price is None or price <= 0 or fetched_at is None:
                continue
            samples.append(
                Sample(
                    seller=str(r["seller"]),
                    price=price,
                    tier=int(r["tier"]),
                    stats=(r["s1"], r["s2"], r["s3"], r["s4"], r["s5"]),
                    fetched_at=fetched_at,
                    payload=r,
                )
            )
        return samples

    def listing_from_sample(self, sample: Sample) -> ComparableListing:
        return _listing_from_row(sample.payload)

    def get_near_comparable_listings(
        self,
        item: WaystoneItem,
        league: str,
        listing_ttl_sec: float = 7200.0,
        min_stats: tuple[tuple[str, int], ...] | dict[str, int] = (),
    ) -> list[ComparableListing]:
        """Fresh listings that dominate the item AND stay within near tolerance.

        All 5 stats must satisfy ``item_stat <= listing_stat <= item_stat + tol``
        where ``tol = max(5, ceil(10% * item_stat))``. Far-superior listings are
        deliberately excluded: dominating does not mean comparable. Within TTL,
        cheapest listing per seller is kept, sorted ascending by chaos price.
        """
        now = self.clock()
        s1, s2, s3, s4, s5 = item.stats.as_tuple()
        t1, t2, t3, t4, t5 = (near_comparable_tolerance(s) for s in (s1, s2, s3, s4, s5))
        min_clauses, min_params = _min_stats_filter(min_stats)
        extra_sql = "".join(f" AND {clause}" for clause in min_clauses)
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM listings
                WHERE league = ? AND tier = ? AND corrupted = ? AND rev0 = ?
                  AND fetched_at >= ?
                  AND s1 >= ? AND s1 <= ?
                  AND s2 >= ? AND s2 <= ?
                  AND s3 >= ? AND s3 <= ?
                  AND s4 >= ? AND s4 <= ?
                  AND s5 >= ? AND s5 <= ?
                """ + extra_sql + " ORDER BY price_c ASC",
                (
                    league, item.tier, int(item.corrupted), int(item.revives_zero),
                    now - listing_ttl_sec,
                    s1, s1 + t1, s2, s2 + t2, s3, s3 + t3, s4, s4 + t4, s5, s5 + t5,
                    *min_params,
                ),
            ).fetchall()

        best_by_seller: dict[str, sqlite3.Row] = {}
        for r in rows:
            price_c = _finite_real(r["price_c"])
            if price_c is None or price_c <= 0:
                continue
            seller_key = _seller_key(r)
            if seller_key not in best_by_seller:
                best_by_seller[seller_key] = r
        dedup_rows = sorted(
            best_by_seller.values(), key=lambda r: float(r["price_c"])
        )
        return [_listing_from_row(r) for r in dedup_rows]

    def get_nearest_comparable_listings(
        self,
        item: WaystoneItem,
        league: str,
        listing_ttl_sec: float = 7200.0,
        max_distance: float = 2.0,
        max_k: int = 8,
        worse_penalty: float = 1.2,
        better_factor: float = 0.9,
        min_stats: tuple[tuple[str, int], ...] | dict[str, int] = (),
    ) -> list[tuple[ComparableListing, float]]:
        """Fresh real listings nearest to ``item`` under the asymmetric kNN distance.

        Same league/tier/corrupted/rev0 only (own account was excluded at
        ingest). Listings beyond ``max_distance`` are ignored, then deduplicated
        per seller keeping the nearest listing (lowest price as tie-break), and
        up to ``max_k`` nearest distinct sellers are returned as
        ``(listing, distance)`` sorted by distance then price. Prices are the
        chaos values stored at ingest (any quote currency is normalized to
        chaos at ingest time).
        """
        now = self.clock()
        min_clauses, min_params = _min_stats_filter(min_stats)
        extra_sql = "".join(f" AND {clause}" for clause in min_clauses)
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM listings
                WHERE league = ? AND tier = ? AND corrupted = ? AND rev0 = ?
                  AND fetched_at >= ?
                """ + extra_sql,
                (
                    league,
                    item.tier,
                    int(item.corrupted),
                    int(item.revives_zero),
                    now - listing_ttl_sec,
                    *min_params,
                ),
            ).fetchall()

        max_distance_f = _finite_real(max_distance)
        if max_distance_f is None:
            return []
        scored: list[tuple[float, float, sqlite3.Row]] = []
        for r in rows:
            fetched_at = _finite_real(r["fetched_at"])
            price_c = _finite_real(r["price_c"])
            if fetched_at is None or price_c is None or price_c <= 0:
                continue
            stats = WaystoneStats(
                monster_effectiveness=int(r["s1"]),
                item_rarity=int(r["s2"]),
                monster_rarity=int(r["s3"]),
                pack_size=int(r["s4"]),
                waystone_drop_chance=int(r["s5"]),
            )
            dist = comparable_distance(
                item.stats, stats, worse_penalty=worse_penalty, better_factor=better_factor
            )
            if math.isfinite(dist) and dist <= max_distance_f:
                scored.append((dist, price_c, r))

        # Deduplicate by seller AFTER distance scoring, keeping the nearest
        # listing (lowest price as tie-break) so a seller's cheap-but-far lot
        # can never hide their genuinely near listing.
        scored.sort(key=lambda entry: (entry[0], entry[1]))
        selected: list[tuple[float, float, sqlite3.Row]] = []
        seen_sellers: set[str] = set()
        try:
            k_limit = max(0, int(max_k))
        except (TypeError, ValueError, OverflowError):
            k_limit = 0
        for entry in scored:
            if len(selected) >= k_limit:
                break
            seller_key = _seller_key(entry[2])
            if seller_key in seen_sellers:
                continue
            seen_sellers.add(seller_key)
            selected.append(entry)

        result: list[tuple[ComparableListing, float]] = []
        for dist, price_c, r in selected:
            listing = _listing_from_row(r, price_c=price_c)
            result.append((listing, float(dist)))
        return result

    def get_nearest_listings(
        self,
        item: WaystoneItem,
        league: str,
        listing_ttl_sec: float = 7200.0,
        max_k: int = 8,
        same_partition: bool = True,
        worse_penalty: float = 1.2,
        better_factor: float = 0.9,
        min_stats: tuple[tuple[str, int], ...] | dict[str, int] = (),
    ) -> list[tuple[ComparableListing, float]]:
        """Nearest fresh listings under the asymmetric kNN distance, no max distance.

        ``same_partition=True`` restricts to the item's exact league/tier/
        corrupted/revives partition. ``same_partition=False`` relaxes corrupted/
        revives while keeping league + tier, used as a best-effort fallback when
        the exact partition has no fresh listings. Listings are scored first,
        then deduplicated per seller keeping the nearest listing (lowest price
        as tie-break); up to ``max_k`` nearest distinct sellers are returned as
        ``(listing, distance)`` sorted by distance then price.
        """
        now = self.clock()
        min_clauses, min_params = _min_stats_filter(min_stats)
        extra_sql = "".join(f" AND {clause}" for clause in min_clauses)
        with self._lock:
            if same_partition:
                rows = self._conn.execute(
                    """
                    SELECT * FROM listings
                    WHERE league = ? AND tier = ? AND corrupted = ? AND rev0 = ?
                      AND fetched_at >= ?
                    """ + extra_sql,
                    (
                        league,
                        item.tier,
                        int(item.corrupted),
                        int(item.revives_zero),
                        now - listing_ttl_sec,
                        *min_params,
                    ),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM listings
                    WHERE league = ? AND tier = ? AND fetched_at >= ?
                    """ + extra_sql,
                    (league, item.tier, now - listing_ttl_sec, *min_params),
                ).fetchall()

        scored: list[tuple[float, float, sqlite3.Row]] = []
        for r in rows:
            fetched_at = _finite_real(r["fetched_at"])
            price_c = _finite_real(r["price_c"])
            if fetched_at is None or price_c is None or price_c <= 0:
                continue
            stats = WaystoneStats(
                monster_effectiveness=int(r["s1"]),
                item_rarity=int(r["s2"]),
                monster_rarity=int(r["s3"]),
                pack_size=int(r["s4"]),
                waystone_drop_chance=int(r["s5"]),
            )
            dist = comparable_distance(
                item.stats, stats, worse_penalty=worse_penalty, better_factor=better_factor
            )
            if math.isfinite(dist):
                scored.append((dist, price_c, r))

        # Deduplicate by seller AFTER distance scoring, keeping the nearest
        # listing (lowest price as tie-break).
        scored.sort(key=lambda entry: (entry[0], entry[1]))
        selected: list[tuple[float, float, sqlite3.Row]] = []
        seen_sellers: set[str] = set()
        try:
            k_limit = max(0, int(max_k))
        except (TypeError, ValueError, OverflowError):
            k_limit = 0
        for entry in scored:
            if len(selected) >= k_limit:
                break
            seller_key = _seller_key(entry[2])
            if seller_key in seen_sellers:
                continue
            seen_sellers.add(seller_key)
            selected.append(entry)

        result: list[tuple[ComparableListing, float]] = []
        for dist, price_c, r in selected:
            listing = _listing_from_row(r, price_c=price_c)
            result.append((listing, float(dist)))
        return result

    def count_near_comparable_sellers(
        self,
        item: WaystoneItem,
        league: str,
        listing_ttl_sec: float = 7200.0,
    ) -> int:
        """Distinct sellers with a fresh near-comparable (dominating + within tol) listing."""
        now = self.clock()
        s1, s2, s3, s4, s5 = item.stats.as_tuple()
        t1, t2, t3, t4, t5 = (near_comparable_tolerance(s) for s in (s1, s2, s3, s4, s5))
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COUNT(DISTINCT LOWER(TRIM(seller))) FROM listings
                WHERE league = ? AND tier = ? AND corrupted = ? AND rev0 = ?
                  AND fetched_at >= ?
                  AND s1 >= ? AND s1 <= ?
                  AND s2 >= ? AND s2 <= ?
                  AND s3 >= ? AND s3 <= ?
                  AND s4 >= ? AND s4 <= ?
                  AND s5 >= ? AND s5 <= ?
                """,
                (
                    league, item.tier, int(item.corrupted), int(item.revives_zero),
                    now - listing_ttl_sec,
                    s1, s1 + t1, s2, s2 + t2, s3, s3 + t3, s4, s4 + t4, s5, s5 + t5,
                ),
            ).fetchone()
        return int(row[0] or 0) if row is not None else 0

    def count_dominating_sellers(
        self,
        item: WaystoneItem,
        league: str,
        listing_ttl_sec: float = 7200.0,
    ) -> int:
        """Number of distinct sellers with a fresh listing dominating `item` on all 5 stats.

        Own-account listings are already excluded at ingest time. Sellers are
        normalized the same way as in `compute_bounds` (strip + lower).
        """
        now = self.clock()
        s1, s2, s3, s4, s5 = item.stats.as_tuple()
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COUNT(DISTINCT LOWER(TRIM(seller))) FROM listings
                WHERE league = ? AND tier = ? AND corrupted = ? AND rev0 = ?
                  AND fetched_at >= ?
                  AND s1 >= ? AND s2 >= ? AND s3 >= ? AND s4 >= ? AND s5 >= ?
                """,
                (
                    league,
                    item.tier,
                    int(item.corrupted),
                    int(item.revives_zero),
                    now - listing_ttl_sec,
                    s1, s2, s3, s4, s5,
                ),
            ).fetchone()
        return int(row[0] or 0) if row is not None else 0

    def _row_to_quote(self, row: sqlite3.Row) -> FloorQuoteRow:
        return FloorQuoteRow(
            query_key=str(row["query_key"]),
            league=str(row["league"]),
            status=str(row["status"]),
            tier=int(row["tier"]),
            corrupted=bool(row["corrupted"]),
            rev0=bool(row["rev0"]),
            brick_mode=str(row["brick_mode"]),
            q1=int(row["q1"]),
            q2=int(row["q2"]),
            q3=int(row["q3"]),
            q4=int(row["q4"]),
            q5=int(row["q5"]),
            f3_price_c=row["f3_price_c"],
            median_price_c=row["median_price_c"],
            raw_currency=str(row["raw_currency"]),
            raw_f3_price=row["raw_f3_price"],
            raw_median_price=row["raw_median_price"],
            n_sellers=int(row["n_sellers"]),
            total=int(row["total"]),
            trade_url=str(row["trade_url"]),
            fetched_at=float(row["fetched_at"]),
        )

    def compute_bounds(
        self,
        item: WaystoneItem,
        league: str,
        quote_ttl_sec: float = 3600.0,
        listing_ttl_sec: float = 7200.0,
        min_sellers: int = 3,
        status: str = "securable",
    ) -> MonotonicBounds:
        """Compute monotonic bounds [L, U] and age-widened [L', U'] from SQLite.

        Widened candidates are evaluated per quote/seller BEFORE selecting the
        aggregate lower/upper bound. Contradictory raw bounds (L > U) clear both
        bounds and set inconsistent=True (no freshness tie-break).
        """
        now = self.clock()
        try:
            now_f = float(now)
        except (TypeError, ValueError, OverflowError):
            now_f = 0.0
        if not math.isfinite(now_f):
            now_f = 0.0
        if isinstance(min_sellers, bool):
            ms = 1
        elif isinstance(min_sellers, str):
            try:
                ms = max(1, int(min_sellers.strip()))
            except (TypeError, ValueError, OverflowError):
                ms = 3
        else:
            ms_num = _finite_real(min_sellers)
            ms = max(1, int(ms_num)) if ms_num is not None else 3
        s1, s2, s3, s4, s5 = item.stats.as_tuple()
        rev0 = int(item.revives_zero)
        corr = int(item.corrupted)

        # 1. LOWER BOUND L = max F3(q) over fresh chaos floor_quotes satisfied by item (q <= item)
        #    Waystone danger mods are not bricks (they bundle extra rewards and sell
        #    normally), so only neutral 'any' quotes are used for every item.
        #    Only raw_currency='chaos' quotes are monotone lower-bound evidence:
        #    Divine quotes are fallback display evidence only (a divine floor is not
        #    a comparable chaos lower bound).
        with self._lock:
            q_rows = self._conn.execute(
                """
                SELECT * FROM floor_quotes
                WHERE league = ? AND status = ? AND tier = ? AND corrupted = ? AND rev0 = ?
                  AND brick_mode = 'any'
                  AND LOWER(raw_currency) = 'chaos'
                  AND fetched_at >= ?
                  AND f3_price_c IS NOT NULL AND n_sellers >= ?
                  AND q1 <= ? AND q2 <= ? AND q3 <= ? AND q4 <= ? AND q5 <= ?
                """,
                (
                    league, status, item.tier, corr, rev0,
                    now_f - quote_ttl_sec,
                    ms,
                    s1, s2, s3, s4, s5,
                ),
            ).fetchall()

            # 2. UPPER BOUND U = min_sellers-th cheapest (widened) distinct seller among
            #    listings dominating item (s >= item). Danger mods are neutral.
            l_rows = self._conn.execute(
                """
                SELECT * FROM listings
                WHERE league = ? AND tier = ? AND corrupted = ? AND rev0 = ?
                  AND fetched_at >= ?
                  AND s1 >= ? AND s2 >= ? AND s3 >= ? AND s4 >= ? AND s5 >= ?
                ORDER BY price_c ASC
                """,
                (
                    league, item.tier, corr, rev0,
                    now_f - listing_ttl_sec,
                    s1, s2, s3, s4, s5,
                ),
            ).fetchall()

        # Select the quote maximizing the WIDENED lower bound candidate
        # f3 * (1 - age_margin(age)) before comparing ages. Store its raw F3 as
        # lower_c and that winning widened value as lower_widened_c.
        lower_c: float | None = None
        lower_widened: float | None = None
        lower_age: float | None = None
        lower_key = ""
        for r in q_rows:
            val = _finite_real(r["f3_price_c"])
            fetched_at = _finite_real(r["fetched_at"])
            if val is None or val <= 0 or fetched_at is None:
                continue
            age = max(0.0, now_f - fetched_at)
            candidate = val * (1.0 - age_margin(age, quote_ttl_sec))
            if not math.isfinite(candidate):
                continue
            if (
                lower_widened is None
                or candidate > lower_widened
                or (
                    candidate == lower_widened
                    and (lower_age is None or age < lower_age)
                )
            ):
                lower_c = val
                lower_widened = candidate
                lower_age = age
                lower_key = str(r["query_key"])

        # Deduplicate dominating listings by seller (cheapest valid raw listing
        # per seller), ignoring non-finite/non-positive prices or timestamps.
        best_for_seller: dict[str, tuple[sqlite3.Row, float, float]] = {}
        for r in l_rows:
            raw_price = _finite_real(r["price_c"])
            fetched_at = _finite_real(r["fetched_at"])
            if raw_price is None or raw_price <= 0 or fetched_at is None:
                continue
            seller_key = _seller_key(r)
            prev = best_for_seller.get(seller_key)
            if prev is None or raw_price < prev[1]:
                best_for_seller[seller_key] = (r, raw_price, fetched_at)

        dedup_rows = sorted(best_for_seller.values(), key=lambda entry: entry[1])

        # Compute each seller's widened upper candidate price * (1 + age_margin)
        # BEFORE selecting, then pick the (min_sellers)-th cheapest widened seller.
        widened_sellers: list[tuple[float, float, float, sqlite3.Row]] = []
        for r, raw_price, fetched_at in dedup_rows:
            age = max(0.0, now_f - fetched_at)
            widened = raw_price * (1.0 + age_margin(age, listing_ttl_sec))
            if not math.isfinite(widened):
                continue
            widened_sellers.append((widened, raw_price, age, r))
        widened_sellers.sort(key=lambda item: (item[0], item[1]))

        upper_c: float | None = None
        upper_widened: float | None = None
        upper_age: float | None = None
        if len(widened_sellers) >= ms:
            ref_widened, ref_raw, ref_age, _ref_row = widened_sellers[ms - 1]
            upper_c = ref_raw
            upper_widened = ref_widened
            upper_age = ref_age

        dominating_comps = [
            _listing_from_row(r, price_c=raw_price)
            for r, raw_price, _fetched_at in dedup_rows[:8]
        ]
        upper_distinct_sellers = len(dedup_rows)

        inconsistent = False
        if lower_c is not None and upper_c is not None and lower_c > upper_c:
            # Do NOT discard one side by freshness: contradictory bounds mean the
            # local evidence is unusable, so clear BOTH bounds and flag inconsistency.
            inconsistent = True
            lower_c = None
            lower_widened = None
            lower_age = None
            lower_key = ""
            upper_c = None
            upper_widened = None
            upper_age = None
            dominating_comps = []
            upper_distinct_sellers = 0

        return MonotonicBounds(
            lower_c=lower_c,
            upper_c=upper_c,
            lower_widened_c=lower_widened,
            upper_widened_c=upper_widened,
            lower_age_sec=lower_age,
            upper_age_sec=upper_age,
            lower_source_key=lower_key,
            upper_distinct_sellers=upper_distinct_sellers,
            inconsistent=inconsistent,
            dominating_listings=dominating_comps,
        )
