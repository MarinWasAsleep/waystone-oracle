"""SQLite local market price table (floor_quotes + listings) and monotonic bounds engine.

Architecture (reviewed with Claude Opus):
- Two lean SQLite tables:
    1. `floor_quotes`: cached query floors F3(q) (3rd cheapest distinct seller for
       minimum thresholds q1..q5, within a (league, status, tier, corrupted, rev0, brick_mode) partition).
    2. `listings`: real Instant Buyout listings ingested from every /fetch (anchors + live checks).
- Monotonicity rules (zero ML, zero sampling bias):
    - Lower bound `L`: max F3(q) over all fresh `floor_quotes` that X satisfies (`q <= X` on all 5 stats).
      * A `brick_mode='any'` quote bounds BOTH clean and bricked items.
      * A `brick_mode='clean'` (`NOT brick`) quote bounds ONLY clean items.
      * An isolated listing NEVER gives a lower bound (a single seller can overprice).
    - Upper bound `U`: 3rd cheapest price (distinct sellers) among fresh `listings` that
      strictly dominate X (`listing >= X` on all 5 stats, same league/tier/corrupted/rev0).
      * Clean dominates bricked: clean listings can upper-bound bricked items, NEVER vice versa.
- Age widening:
    - `m(age)` grows smoothly from 5% (fresh) to 20% (at TTL=60 min).
    - `L' = L * (1 - m(age_L))`, `U' = U * (1 + m(age_U))`.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from waystone_oracle.models import (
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


def age_margin(age_seconds: float, ttl_seconds: float = 3600.0) -> float:
    """Linearly widen bounds from 5% (fresh) to 20% (at ttl_seconds), capped at 30%."""
    if age_seconds <= 0:
        return 0.05
    ratio = min(1.5, age_seconds / max(1.0, ttl_seconds))
    return min(0.30, 0.05 + 0.15 * ratio)


def convert_to_chaos(amount: float, currency: str, divine_to_chaos: float) -> float | None:
    cur = currency.strip().lower()
    if cur == "chaos":
        return float(amount)
    if cur == "divine":
        return float(amount) * float(divine_to_chaos)
    return None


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
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.executescript(
                """
                PRAGMA journal_mode=WAL;
                PRAGMA synchronous=NORMAL;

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
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    def clear_all(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM floor_quotes")
            self._conn.execute("DELETE FROM listings")
            self._conn.commit()

    def prune_expired(self, quote_ttl_sec: float, listing_ttl_sec: float) -> None:
        now = self.clock()
        with self._lock:
            self._conn.execute("DELETE FROM floor_quotes WHERE fetched_at < ?", (now - quote_ttl_sec * 2.0,))
            self._conn.execute("DELETE FROM listings WHERE fetched_at < ?", (now - listing_ttl_sec,))
            self._conn.commit()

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
        q1, q2, q3, q4, q5 = bucket.stat_vector()
        brick_mode = "clean" if bucket.exclude_bricks else "any"
        ts = self.clock() if fetched_at is None else fetched_at
        with self._lock:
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
                    f3_price_c,
                    median_price_c,
                    raw_currency,
                    raw_f3_price,
                    raw_median_price,
                    n_sellers,
                    total,
                    trade_url,
                    ts,
                ),
            )
            self._conn.commit()

    def upsert_listings(
        self,
        league: str,
        corrupted: bool,
        listings: list[ComparableListing],
        divine_to_chaos: float,
        exclude_account: str = "",
        fetched_at: float | None = None,
    ) -> int:
        ts = self.clock() if fetched_at is None else fetched_at
        excl = exclude_account.strip().lower()
        rows: list[tuple] = []
        for lst in listings:
            seller_low = lst.account_name.strip().lower()
            if excl and (seller_low == excl or (not "#" in excl and seller_low.startswith(excl + "#"))):
                continue
            price_c = (
                lst.price_chaos
                if lst.price_chaos is not None
                else convert_to_chaos(lst.price_amount, lst.price_currency, divine_to_chaos)
            )
            if price_c is None or price_c <= 0:
                continue
            s1, s2, s3, s4, s5 = lst.stats.as_tuple()
            lid = lst.listing_id or f"{seller_low}:{lst.tier}:{s1}:{s2}:{s3}:{s4}:{s5}:{price_c}"
            rows.append(
                (
                    lid,
                    league,
                    lst.account_name,
                    price_c,
                    lst.price_amount,
                    lst.price_currency,
                    lst.indexed,
                    lst.tier,
                    int(corrupted),
                    int(lst.revives == 0),
                    int(lst.has_major_brick),
                    s1, s2, s3, s4, s5,
                    ts,
                )
            )
        if not rows:
            return 0
        with self._lock:
            self._conn.executemany(
                """
                INSERT INTO listings (
                    listing_id, league, seller, price_c, raw_price, raw_currency, indexed,
                    tier, corrupted, rev0, has_brick, s1, s2, s3, s4, s5, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(listing_id) DO UPDATE SET
                    price_c=excluded.price_c,
                    raw_price=excluded.raw_price,
                    raw_currency=excluded.raw_currency,
                    fetched_at=excluded.fetched_at
                """,
                rows,
            )
            self._conn.commit()
        return len(rows)

    def get_exact_quote(self, bucket: BucketKey, max_age_sec: float) -> FloorQuoteRow | None:
        cutoff = self.clock() - max_age_sec
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM floor_quotes WHERE query_key = ? AND fetched_at >= ?",
                (bucket.to_str(), cutoff),
            ).fetchone()
        return self._row_to_quote(row) if row is not None else None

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
        """Compute exact monotonic bounds [L, U] and age-widened [L', U'] from SQLite."""
        now = self.clock()
        s1, s2, s3, s4, s5 = item.stats.as_tuple()
        rev0 = int(item.revives_zero)
        corr = int(item.corrupted)

        # 1. LOWER BOUND L = max F3(q) over fresh floor_quotes satisfied by item (q <= item)
        #    Brick rule: clean items can use brick_mode IN ('any', 'clean');
        #                bricked items can ONLY use brick_mode = 'any'.
        allowed_modes = ("any",) if item.has_major_brick else ("any", "clean")
        placeholders = ",".join("?" for _ in allowed_modes)

        with self._lock:
            q_rows = self._conn.execute(
                f"""
                SELECT * FROM floor_quotes
                WHERE league = ? AND status = ? AND tier = ? AND corrupted = ? AND rev0 = ?
                  AND brick_mode IN ({placeholders})
                  AND fetched_at >= ?
                  AND f3_price_c IS NOT NULL AND n_sellers >= ?
                  AND q1 <= ? AND q2 <= ? AND q3 <= ? AND q4 <= ? AND q5 <= ?
                """,
                (
                    league, status, item.tier, corr, rev0,
                    *allowed_modes,
                    now - quote_ttl_sec,
                    min_sellers,
                    s1, s2, s3, s4, s5,
                ),
            ).fetchall()

            # 2. UPPER BOUND U = 3rd cheapest distinct seller among listings dominating item (s >= item)
            #    Brick rule: clean dominates bricked!
            #    - If item is bricked: BOTH clean (has_brick=0) and bricked (has_brick=1) listings dominate it.
            #    - If item is clean: ONLY clean (has_brick=0) listings dominate it.
            brick_clause = "" if item.has_major_brick else "AND has_brick = 0"
            l_rows = self._conn.execute(
                f"""
                SELECT * FROM listings
                WHERE league = ? AND tier = ? AND corrupted = ? AND rev0 = ?
                  {brick_clause}
                  AND fetched_at >= ?
                  AND s1 >= ? AND s2 >= ? AND s3 >= ? AND s4 >= ? AND s5 >= ?
                ORDER BY price_c ASC
                """,
                (
                    league, item.tier, corr, rev0,
                    now - listing_ttl_sec,
                    s1, s2, s3, s4, s5,
                ),
            ).fetchall()

        # Select highest L (break ties by freshest quote)
        lower_c: float | None = None
        lower_age: float | None = None
        lower_key = ""
        for r in q_rows:
            val = float(r["f3_price_c"])
            age = max(0.0, now - float(r["fetched_at"]))
            if lower_c is None or val > lower_c or (val == lower_c and (lower_age is None or age < lower_age)):
                lower_c = val
                lower_age = age
                lower_key = str(r["query_key"])

        # Deduplicate dominating listings by seller (cheapest per seller)
        best_by_seller: dict[str, sqlite3.Row] = {}
        for r in l_rows:
            seller_key = str(r["seller"]).strip().lower()
            prev = best_by_seller.get(seller_key)
            if prev is None or float(r["price_c"]) < float(prev["price_c"]):
                best_by_seller[seller_key] = r

        dedup_rows = sorted(best_by_seller.values(), key=lambda r: float(r["price_c"]))
        upper_c: float | None = None
        upper_age: float | None = None
        if len(dedup_rows) >= min_sellers:
            ref = dedup_rows[min_sellers - 1]  # 3rd cheapest distinct seller
            upper_c = float(ref["price_c"])
            upper_age = max(0.0, now - float(ref["fetched_at"]))

        dominating_comps = [
            ComparableListing(
                listing_id=str(r["listing_id"]),
                account_name=str(r["seller"]),
                price_amount=float(r["raw_price"]),
                price_currency=str(r["raw_currency"]),
                indexed=str(r["indexed"]),
                tier=int(r["tier"]),
                revives=0 if bool(r["rev0"]) else None,
                stats=WaystoneStats(
                    monster_effectiveness=int(r["s1"]),
                    item_rarity=int(r["s2"]),
                    monster_rarity=int(r["s3"]),
                    pack_size=int(r["s4"]),
                    waystone_drop_chance=int(r["s5"]),
                ),
                has_major_brick=bool(r["has_brick"]),
                price_chaos=float(r["price_c"]),
            )
            for r in dedup_rows[:8]
        ]

        inconsistent = False
        if lower_c is not None and upper_c is not None and lower_c > upper_c:
            inconsistent = True
            # Fresher source wins
            if (lower_age or 0.0) <= (upper_age or 0.0):
                upper_c = None
                upper_age = None
            else:
                lower_c = None
                lower_age = None

        lower_widened = (
            lower_c * (1.0 - age_margin(lower_age or 0.0, quote_ttl_sec))
            if lower_c is not None
            else None
        )
        upper_widened = (
            upper_c * (1.0 + age_margin(upper_age or 0.0, listing_ttl_sec))
            if upper_c is not None
            else None
        )

        return MonotonicBounds(
            lower_c=lower_c,
            upper_c=upper_c,
            lower_widened_c=lower_widened,
            upper_widened_c=upper_widened,
            lower_age_sec=lower_age,
            upper_age_sec=upper_age,
            lower_source_key=lower_key,
            upper_distinct_sellers=len(dedup_rows),
            inconsistent=inconsistent,
            dominating_listings=dominating_comps,
        )
