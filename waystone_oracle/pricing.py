"""WaystoneOracle V2 Pricing Engine: Monotonic Bounds [L, U] + Cascade Live Budget.

Design (validated with Claude Opus):
- Zero k-NN, zero regression, zero arbitrary brick multipliers.
- Computes mathematically valid monotonic bounds [L, U] from SQLite `floor_quotes`
  and `listings`, widened by age m(age) (5% fresh -> 20% at 60 min).
- Gapless 4-tier classification:
    GRAY  : Tier <= 14 or price < 1c
    BLUE  : 1c <= price <= 8c
    GREEN : 8c < price < 18c
    GOLD  : price >= 18c (or Divine, or unverified without upper bound, or obvious big peak)
- Cascade live verification:
    1. Instant 0-ms local pass over the entire tab from SQLite.
    2. Iteratively picks the single query (stale relevant anchor or highest-coverage
       rounded-down bucket) that resolves the MOST uncertain items, ingests its
       quote + 10 listings into SQLite, and recalculates ALL items before picking
       the next query.
    3. Hard cap per scan (default max 6 auto searches, of which max 3 specific lives).
       Any remaining uncertain item safely takes its upper bound's tier (or GOLD)
       with `unverified=True` ("?" badge + 1-click manual "Vérifier en live").
- Optional ultra-gentle idle warmer refreshes at most 1 stale base anchor (> 60 min)
  every 5 minutes when idle, stopping completely once all 7 anchors are fresh.
"""

from __future__ import annotations

import statistics
import time
from collections import Counter
from typing import Any, Callable

from waystone_oracle.market_store import FloorQuoteRow, MarketStore, convert_to_chaos
from waystone_oracle.models import (
    BucketKey,
    ComparableListing,
    MonotonicBounds,
    PriceEstimate,
    PriceTier,
    WaystoneItem,
)

STAT_KEYS = (
    "monster_effectiveness",
    "item_rarity",
    "monster_rarity",
    "pack_size",
    "waystone_drop_chance",
)


def round_down_step(value: int, step: int) -> int:
    if value <= 0 or step <= 1:
        return max(0, value)
    return (value // step) * step


def tier_for_price_chaos(price_c: float, thresholds: dict[str, Any]) -> PriceTier:
    """Gapless 4-tier mapping with upward safety margins."""
    gray_max = float(thresholds.get("tier_gray_max_chaos", 1.0))
    blue_max = float(thresholds.get("tier_blue_max_chaos", 8.0))
    gold_min = float(thresholds.get("tier_gold_min_chaos", 18.0))

    if price_c < gray_max:
        return PriceTier.GRAY
    if price_c <= blue_max:
        return PriceTier.BLUE
    if price_c < gold_min:
        return PriceTier.GREEN
    return PriceTier.GOLD


def is_obvious_big_peak(item: WaystoneItem, thresholds: dict[str, Any]) -> bool:
    """Check if a T15/T16 Waystone hits an obvious high-value peak threshold."""
    if item.tier < 15:
        return False

    peak = thresholds.get("peak_stats", {})
    t16_high = thresholds.get("t16_high_stats", {})
    stats = item.stats.as_dict()

    for key in STAT_KEYS:
        if stats.get(key, 0) >= int(peak.get(key, 9999)):
            return True

    if item.tier >= 16:
        high_count = sum(
            1 for key in STAT_KEYS if stats.get(key, 0) >= int(t16_high.get(key, 9999))
        )
        if high_count >= 2:
            return True

    return False


def build_bucket_key(
    item: WaystoneItem,
    thresholds: dict[str, Any],
    currency: str = "chaos",
    league: str = "",
) -> BucketKey:
    """Build a rounded-down query key so its floor F(q) stays a valid lower bound for `item`."""
    floor = thresholds.get("floor_stats", {})
    peak = thresholds.get("peak_stats", {})
    stats = item.stats.as_dict()
    big_peak = is_obvious_big_peak(item, thresholds)

    above_floor: list[tuple[float, str, int]] = []
    for key in STAT_KEYS:
        val = stats.get(key, 0)
        fl = int(floor.get(key, 9999))
        pk = max(1, int(peak.get(key, 100)))
        if val >= fl:
            above_floor.append((val / float(pk), key, val))

    above_floor.sort(key=lambda t: (-t[0], t[1]))
    selected: list[tuple[str, int]] = []
    for _score, key, val in above_floor[:2]:
        pk = int(peak.get(key, 100))
        step = 5 if (big_peak or val >= pk) else 10
        rounded = round_down_step(val, step)
        if rounded > 0:
            selected.append((key, rounded))

    selected.sort(key=lambda pair: pair[0])

    is_mid_or_high = bool(selected) or item.tier >= 16 or big_peak
    exclude_bricks = is_mid_or_high and (not item.has_major_brick)

    return BucketKey(
        tier=item.tier,
        corrupted=item.corrupted,
        revives_zero=item.revives_zero,
        top_stats=tuple(selected),
        exclude_bricks=exclude_bricks,
        currency=currency,
        league=league,
        status="securable",
    )


def deduplicate_by_seller(listings: list[ComparableListing]) -> list[ComparableListing]:
    """Keep only the cheapest listing per seller account, sorted ascending by price."""
    best_by_seller: dict[str, ComparableListing] = {}
    for lst in listings:
        acct = lst.account_name.strip().lower() or lst.listing_id
        prev = best_by_seller.get(acct)
        if prev is None or lst.price_amount < prev.price_amount:
            best_by_seller[acct] = lst

    return sorted(best_by_seller.values(), key=lambda x: (x.price_amount, x.account_name.lower()))


def compute_robust_prices(
    listings: list[ComparableListing],
) -> tuple[float | None, float | None, list[ComparableListing]]:
    """Deduplicate by seller, skip #1 and #2, return (f3=#3, median=#3..#8, deduped)."""
    deduped = deduplicate_by_seller(listings)
    if not deduped:
        return None, None, []

    if len(deduped) >= 3:
        window = deduped[2:8]
        quick_sell = window[0].price_amount
        market_price = float(statistics.median(x.price_amount for x in window))
        return quick_sell, market_price, deduped

    # Fewer than 3 distinct sellers: F3 is undefined (None)
    return None, None, deduped


def base_anchor_keys(league: str, thresholds: dict[str, Any]) -> list[BucketKey]:
    """The 7 lean base anchors: 2 floors (T15/T16) + 5 mono-stat T15 clean anchors."""
    anchors: list[BucketKey] = [
        BucketKey(
            tier=15, corrupted=True, revives_zero=True,
            top_stats=(), exclude_bricks=False, currency="chaos", league=league,
        ),
        BucketKey(
            tier=16, corrupted=True, revives_zero=True,
            top_stats=(), exclude_bricks=False, currency="chaos", league=league,
        ),
    ]
    mono = thresholds.get("anchor_mono_stats", {})
    for stat_key in STAT_KEYS:
        val = int(mono.get(stat_key, 0))
        if val > 0:
            anchors.append(
                BucketKey(
                    tier=15, corrupted=True, revives_zero=True,
                    top_stats=((stat_key, val),), exclude_bricks=True, currency="chaos", league=league,
                )
            )
    return anchors


def item_satisfies_anchor(item: WaystoneItem, anchor: BucketKey) -> bool:
    """True if `anchor` is a valid lower-bound query for `item`."""
    if item.tier != anchor.tier or item.corrupted != anchor.corrupted or item.revives_zero != anchor.revives_zero:
        return False
    if anchor.exclude_bricks and item.has_major_brick:
        return False
    i_vec = item.stats.as_tuple()
    q_vec = anchor.stat_vector()
    return all(q_vec[i] <= i_vec[i] for i in range(5))


class WaystonePricer:
    """V2 Pricer backed by SQLite MarketStore, monotonic bounds [L, U], and cascade budget."""

    def __init__(
        self,
        config: dict[str, Any],
        trade_client: Any,
        market_store: MarketStore,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self.trade_client = trade_client
        self.store = market_store
        self.clock = clock

    @property
    def thresholds(self) -> dict[str, Any]:
        return self.config.get("thresholds", {})

    @property
    def divine_to_chaos(self) -> float:
        return float(self.config.get("divine_to_chaos_ratio", 120.0))

    @property
    def quote_ttl_sec(self) -> float:
        return float(self.config.get("anchor_ttl_minutes", 60)) * 60.0

    @property
    def listing_ttl_sec(self) -> float:
        return float(self.config.get("listing_ttl_minutes", 120)) * 60.0

    @property
    def min_sellers(self) -> int:
        return int(self.thresholds.get("min_distinct_sellers", 3))

    def _current_league(self) -> str:
        if getattr(self.trade_client, "metadata", None) is not None:
            return str(self.trade_client.metadata.league)
        cfg_league = str(self.config.get("league", "auto")).strip()
        if cfg_league and cfg_league.lower() != "auto":
            return cfg_league
        try:
            return str(self.trade_client.ensure_metadata().league)
        except Exception:
            return "Conquerors of Wraeclast"

    def clear_cache(self) -> None:
        self.store.clear_all()

    def _estimate_from_exact_quote(
        self,
        item: WaystoneItem,
        quote: FloorQuoteRow,
        bounds: MonotonicBounds,
        bucket: BucketKey,
    ) -> PriceEstimate:
        """Build a PriceEstimate from a fresh exact live quote (prevents boundary re-query loops)."""
        big_peak = is_obvious_big_peak(item, self.thresholds)
        gold_min = float(self.thresholds.get("tier_gold_min_chaos", 18.0))

        # Fewer than 3 distinct sellers: rare / manual pricing -> GOLD safely
        if quote.n_sellers < self.min_sellers or quote.f3_price_c is None:
            return PriceEstimate(
                item=item,
                price_tier=PriceTier.GOLD,
                currency=quote.raw_currency,
                quick_sell=quote.raw_f3_price,
                market_price=quote.raw_median_price,
                distinct_sellers=quote.n_sellers,
                comparables=bounds.dominating_listings[:8],
                bucket_key=bucket,
                trade_url=quote.trade_url,
                reason=f"Rare ({quote.n_sellers} vendeurs distincts, total={quote.total}) — prix manuel",
                from_cache=True,
                is_forced_gold_peak=big_peak,
                unverified=False,
                lower_bound_c=bounds.lower_c,
                upper_bound_c=bounds.upper_c,
                total_matches=quote.total,
            )

        ref_price_c = quote.median_price_c if quote.median_price_c is not None else quote.f3_price_c
        tier = tier_for_price_chaos(ref_price_c, self.thresholds)
        reason = f"Quote live exacte ({quote.raw_currency}, #3={quote.raw_f3_price:g}, total={quote.total})"
        if quote.raw_currency == "divine":
            tier = PriceTier.GOLD
            reason = f"Prix en Divine ({quote.raw_median_price:g}d, total={quote.total})"
        elif big_peak and tier != PriceTier.GOLD:
            tier = PriceTier.GOLD
            reason = f"Gros pic de stats (plancher {ref_price_c:.1f}c)"
        elif ref_price_c >= gold_min:
            tier = PriceTier.GOLD

        return PriceEstimate(
            item=item,
            price_tier=tier,
            currency=quote.raw_currency,
            quick_sell=quote.raw_f3_price,
            market_price=quote.raw_median_price if quote.raw_median_price is not None else quote.raw_f3_price,
            distinct_sellers=quote.n_sellers,
            comparables=bounds.dominating_listings[:8],
            bucket_key=bucket,
            trade_url=quote.trade_url,
            reason=reason,
            from_cache=True,
            is_forced_gold_peak=big_peak,
            unverified=False,
            lower_bound_c=bounds.lower_c,
            upper_bound_c=bounds.upper_c,
            total_matches=quote.total,
        )

    def evaluate_local(
        self,
        item: WaystoneItem,
        league: str | None = None,
    ) -> tuple[PriceEstimate, bool]:
        """Evaluate an item 100% locally in <1ms using SQLite monotonic bounds [L, U].

        Returns (estimate, needs_live_check).
        """
        if item.tier <= 14:
            return (
                PriceEstimate(
                    item=item,
                    price_tier=PriceTier.GRAY,
                    currency="chaos",
                    quick_sell=0.0,
                    market_price=0.0,
                    distinct_sellers=0,
                    comparables=[],
                    bucket_key=None,
                    trade_url="",
                    reason="Tier ≤ 14 (sans valeur, 0 appel API)",
                    from_cache=True,
                    unverified=False,
                ),
                False,
            )

        lg = league or self._current_league()
        chaos_key = build_bucket_key(item, self.thresholds, currency="chaos", league=lg)
        div_key = build_bucket_key(item, self.thresholds, currency="divine", league=lg)

        bounds = self.store.compute_bounds(
            item=item,
            league=lg,
            quote_ttl_sec=self.quote_ttl_sec,
            listing_ttl_sec=self.listing_ttl_sec,
            min_sellers=self.min_sellers,
        )

        # Anti-loop rule: if we already have a fresh exact live quote for this bucket, trust it!
        exact_div = self.store.get_exact_quote(div_key, max_age_sec=self.quote_ttl_sec)
        if exact_div is not None and exact_div.n_sellers >= self.min_sellers:
            return self._estimate_from_exact_quote(item, exact_div, bounds, div_key), False

        exact_chaos = self.store.get_exact_quote(chaos_key, max_age_sec=self.quote_ttl_sec)
        if exact_chaos is not None:
            return self._estimate_from_exact_quote(item, exact_chaos, bounds, chaos_key), False

        # Pure monotonic bounds gate [L', U']
        gold_min = float(self.thresholds.get("tier_gold_min_chaos", 18.0))
        big_peak = is_obvious_big_peak(item, self.thresholds)
        L = bounds.lower_c
        U = bounds.upper_c
        Lw = bounds.lower_widened_c
        Uw = bounds.upper_widened_c

        # Helper to build a default web link if metadata is loaded
        trade_url = ""
        if getattr(self.trade_client, "metadata", None) is not None and hasattr(self.trade_client, "build_price_query"):
            try:
                q_payload = self.trade_client.build_price_query(chaos_key, self.trade_client.metadata)
                trade_url = self.trade_client.build_trade_web_url(q_payload, lg)
            except Exception:
                trade_url = ""

        # Case 1: Lower bound alone already proves GOLD (>= 18c) — 0 API calls even if U = inf!
        if Lw is not None and Lw >= gold_min and not bounds.inconsistent:
            mid = (L + U) / 2.0 if (L is not None and U is not None) else L
            return (
                PriceEstimate(
                    item=item,
                    price_tier=PriceTier.GOLD,
                    currency="chaos",
                    quick_sell=L,
                    market_price=mid,
                    distinct_sellers=bounds.upper_distinct_sellers,
                    comparables=bounds.dominating_listings[:8],
                    bucket_key=chaos_key,
                    trade_url=trade_url,
                    reason=f"Borne basse L'={Lw:.1f}c ≥ {gold_min:g}c → GOLD certain (local)",
                    from_cache=True,
                    is_forced_gold_peak=big_peak,
                    unverified=False,
                    lower_bound_c=L,
                    upper_bound_c=U,
                ),
                False,
            )

        # Case 2: Both L' and U' available and consistent
        if Lw is not None and Uw is not None and not bounds.inconsistent:
            t_low = tier_for_price_chaos(Lw, self.thresholds)
            t_high = tier_for_price_chaos(Uw, self.thresholds)
            mid = (L + U) / 2.0 if (L is not None and U is not None) else Uw

            if t_low == t_high:
                final_tier = PriceTier.GOLD if big_peak else t_low
                return (
                    PriceEstimate(
                        item=item,
                        price_tier=final_tier,
                        currency="chaos",
                        quick_sell=L,
                        market_price=mid,
                        distinct_sellers=bounds.upper_distinct_sellers,
                        comparables=bounds.dominating_listings[:8],
                        bucket_key=chaos_key,
                        trade_url=trade_url,
                        reason=f"Certain localement : [{L:.1f}c – {U:.1f}c] (élargi [{Lw:.1f}–{Uw:.1f}c])",
                        from_cache=True,
                        is_forced_gold_peak=big_peak,
                        unverified=False,
                        lower_bound_c=L,
                        upper_bound_c=U,
                    ),
                    False,
                )

            if L is not None and U is not None and L > 0 and (U / L) <= 1.25:
                final_tier = PriceTier.GOLD if big_peak else t_high
                return (
                    PriceEstimate(
                        item=item,
                        price_tier=final_tier,
                        currency="chaos",
                        quick_sell=L,
                        market_price=mid,
                        distinct_sellers=bounds.upper_distinct_sellers,
                        comparables=bounds.dominating_listings[:8],
                        bucket_key=chaos_key,
                        trade_url=trade_url,
                        reason=f"Fourchette serrée [{L:.1f}c – {U:.1f}c] (ratio {U/L:.2f} ≤ 1.25)",
                        from_cache=True,
                        is_forced_gold_peak=big_peak,
                        unverified=False,
                        lower_bound_c=L,
                        upper_bound_c=U,
                    ),
                    False,
                )

            # Straddles 2 tiers -> upward-safe upper tier + needs live verification
            final_tier = PriceTier.GOLD if big_peak else t_high
            return (
                PriceEstimate(
                    item=item,
                    price_tier=final_tier,
                    currency="chaos",
                    quick_sell=L,
                    market_price=U,
                    distinct_sellers=bounds.upper_distinct_sellers,
                    comparables=bounds.dominating_listings[:8],
                    bucket_key=chaos_key,
                    trade_url=trade_url,
                    reason=f"Chevauche {t_low.label} / {t_high.label} ([{L:.1f}c – {U:.1f}c])",
                    from_cache=True,
                    is_forced_gold_peak=big_peak,
                    unverified=True,
                    lower_bound_c=L,
                    upper_bound_c=U,
                ),
                True,
            )

        # Case 3: Only upper bound U' exists
        if Uw is not None and not bounds.inconsistent:
            t_high = tier_for_price_chaos(Uw, self.thresholds)
            if t_high == PriceTier.GRAY and not big_peak:
                return (
                    PriceEstimate(
                        item=item,
                        price_tier=PriceTier.GRAY,
                        currency="chaos",
                        quick_sell=U,
                        market_price=U,
                        distinct_sellers=bounds.upper_distinct_sellers,
                        comparables=bounds.dominating_listings[:8],
                        bucket_key=chaos_key,
                        trade_url=trade_url,
                        reason=f"Borne haute U'={Uw:.1f}c < 1c → GRIS certain (local)",
                        from_cache=True,
                        unverified=False,
                        lower_bound_c=None,
                        upper_bound_c=U,
                    ),
                    False,
                )
            final_tier = PriceTier.GOLD if big_peak else t_high
            return (
                PriceEstimate(
                    item=item,
                    price_tier=final_tier,
                    currency="chaos",
                    quick_sell=None,
                    market_price=U,
                    distinct_sellers=bounds.upper_distinct_sellers,
                    comparables=bounds.dominating_listings[:8],
                    bucket_key=chaos_key,
                    trade_url=trade_url,
                    reason=f"Borne haute seule U={U:.1f}c (pas de plancher local)",
                    from_cache=True,
                    is_forced_gold_peak=big_peak,
                    unverified=True,
                    lower_bound_c=None,
                    upper_bound_c=U,
                ),
                True,
            )

        # Case 4: Inconsistent (L > U) or no upper bound -> safe GOLD + needs live check
        if bounds.inconsistent:
            fallback_tier = tier_for_price_chaos(Uw, self.thresholds) if Uw is not None else PriceTier.GOLD
            if big_peak:
                fallback_tier = PriceTier.GOLD
            reason = "Dérive marché locale (L > U) — vérification recommandée"
        else:
            fallback_tier = PriceTier.GOLD
            reason = (
                f"Plancher L={L:.1f}c sans borne haute locale"
                if L is not None
                else "Aucune donnée locale — vérification requise"
            )

        return (
            PriceEstimate(
                item=item,
                price_tier=fallback_tier,
                currency="chaos",
                quick_sell=L,
                market_price=U if U is not None else L,
                distinct_sellers=bounds.upper_distinct_sellers,
                comparables=bounds.dominating_listings[:8],
                bucket_key=chaos_key,
                trade_url=trade_url,
                reason=reason,
                from_cache=True,
                is_forced_gold_peak=big_peak,
                unverified=True,
                lower_bound_c=L,
                upper_bound_c=U,
            ),
            True,
        )

    def execute_live_query(self, bucket: BucketKey, allow_divine_fallback: bool = True) -> int:
        """Run a live trade2 query (collapse=true), store quote + 10 listings in SQLite.

        Returns number of search calls consumed (1 or 2 if divine fallback triggered).
        """
        searches_used = 1
        listings, web_url, total = self.trade_client.search_price_comparables(bucket)
        own_acct = str(self.config.get("account_name") or "")

        # Ingest ALL fetched listings into SQLite (even if currency is divine or chaos)
        self.store.upsert_listings(
            league=bucket.league,
            corrupted=bucket.corrupted,
            listings=listings,
            divine_to_chaos=self.divine_to_chaos,
            exclude_account=own_acct,
        )

        # Compute F3 and median strictly in the requested currency
        in_cur = [x for x in listings if x.price_currency == bucket.currency]
        f3, med, deduped = compute_robust_prices(in_cur)
        f3_c = convert_to_chaos(f3, bucket.currency, self.divine_to_chaos) if f3 is not None else None
        med_c = convert_to_chaos(med, bucket.currency, self.divine_to_chaos) if med is not None else None

        self.store.upsert_floor_quote(
            bucket=bucket,
            f3_price_c=f3_c,
            median_price_c=med_c,
            raw_currency=bucket.currency,
            raw_f3_price=f3,
            raw_median_price=med,
            n_sellers=len(deduped),
            total=total,
            trade_url=web_url,
        )

        # Improved Divine fallback: check Divine when Chaos is empty, very thin (total < 5 & n_sellers < 3),
        # or already near the Divine exchange rate (>= 85% of 1 Divine).
        if allow_divine_fallback and bucket.currency == "chaos":
            need_divine = (
                total == 0
                or (total < 5 and len(deduped) < self.min_sellers)
                or (f3 is not None and f3 >= self.divine_to_chaos * 0.85)
            )
            if need_divine:
                div_bucket = BucketKey(
                    tier=bucket.tier,
                    corrupted=bucket.corrupted,
                    revives_zero=bucket.revives_zero,
                    top_stats=bucket.top_stats,
                    exclude_bricks=bucket.exclude_bricks,
                    currency="divine",
                    league=bucket.league,
                    status=bucket.status,
                )
                searches_used += self.execute_live_query(div_bucket, allow_divine_fallback=False)

        return searches_used

    def verify_single_item_live(self, item: WaystoneItem) -> PriceEstimate:
        """Manual 1-click live verification for a single item (or Ctrl+C when uncertain)."""
        if item.tier <= 14:
            est, _ = self.evaluate_local(item)
            return est
        lg = self._current_league()
        bucket = build_bucket_key(item, self.thresholds, currency="chaos", league=lg)
        self.execute_live_query(bucket, allow_divine_fallback=True)
        est, _ = self.evaluate_local(item, league=lg)
        est.from_cache = False
        return est

    def price_waystone(self, item: WaystoneItem, allow_live: bool = True) -> PriceEstimate:
        """Price a single Waystone (used by Ctrl+C watcher): 0 API calls if locally certain!"""
        lg = self._current_league()
        est, needs_live = self.evaluate_local(item, league=lg)
        if not needs_live or not allow_live:
            return est
        return self.verify_single_item_live(item)

    def _pick_next_query(
        self,
        uncertain_items: list[WaystoneItem],
        league: str,
        tried_keys: set[str],
        live_specific_used: int,
        max_live_specific: int,
    ) -> tuple[BucketKey | None, bool]:
        """Choose the single highest-information-gain query for the remaining uncertain items.

        Returns (bucket_key, is_specific_live).
        1. Prefer a stale (> TTL) base anchor that applies to the MOST uncertain items.
        2. Otherwise pick the rounded-down specific bucket covering the MOST uncertain items.
        """
        # Phase 1: Stale base anchors that actually help resolve items in THIS scan
        anchors = base_anchor_keys(league, self.thresholds)
        best_anchor: BucketKey | None = None
        best_anchor_hits = 0
        for anc in anchors:
            if anc.to_str() in tried_keys:
                continue
            if self.store.get_exact_quote(anc, max_age_sec=self.quote_ttl_sec) is not None:
                continue
            hits = sum(1 for it in uncertain_items if item_satisfies_anchor(it, anc))
            if hits > best_anchor_hits:
                best_anchor_hits = hits
                best_anchor = anc

        if best_anchor is not None and best_anchor_hits > 0:
            return best_anchor, False

        # Phase 2: Specific live bucket covering the most uncertain items
        if live_specific_used >= max_live_specific:
            return None, True

        counts: Counter[BucketKey] = Counter()
        for it in uncertain_items:
            bk = build_bucket_key(it, self.thresholds, currency="chaos", league=league)
            if bk.to_str() in tried_keys:
                continue
            counts[bk] += 1

        if not counts:
            return None, True

        best_bucket, _ = max(
            counts.items(),
            key=lambda kv: (kv[1], kv[0].tier, len(kv[0].top_stats)),
        )
        return best_bucket, True

    def price_batch(
        self,
        items: list[WaystoneItem],
        on_progress: Callable[[str], None] | None = None,
        on_update: Callable[[list[PriceEstimate]], None] | None = None,
        stop_on_api_error: bool = True,
    ) -> list[PriceEstimate]:
        """Cascade pricing over a stash tab: instant local pass + capped live refinement."""
        lg = self._current_league()
        self.store.prune_expired(self.quote_ttl_sec, self.listing_ttl_sec)

        max_searches = int(self.config.get("max_auto_searches_per_scan", 6))
        max_live_specific = int(self.config.get("max_auto_live_per_scan", 3))

        def evaluate_all() -> tuple[list[PriceEstimate], list[WaystoneItem]]:
            ests: list[PriceEstimate] = []
            uncertain: list[WaystoneItem] = []
            for it in items:
                est, needs_live = self.evaluate_local(it, league=lg)
                ests.append(est)
                if needs_live:
                    uncertain.append(it)
            ests.sort(
                key=lambda e: (
                    e.price_tier.sort_rank,
                    -(e.market_price or e.upper_bound_c or e.lower_bound_c or 0.0),
                    e.item.y if e.item.y is not None else 999,
                    e.item.x if e.item.x is not None else 999,
                )
            )
            return ests, uncertain

        # Instant 0-ms local pass
        estimates, uncertain = evaluate_all()
        if on_update:
            on_update(estimates)

        searches_used = 0
        live_specific_used = 0
        tried_keys: set[str] = set()

        while uncertain and searches_used < max_searches:
            next_key, is_specific = self._pick_next_query(
                uncertain_items=uncertain,
                league=lg,
                tried_keys=tried_keys,
                live_specific_used=live_specific_used,
                max_live_specific=max_live_specific,
            )
            if next_key is None:
                break

            tried_keys.add(next_key.to_str())
            kind_label = "live ciblé" if is_specific else "ancre"
            if on_progress:
                on_progress(
                    f"Affinage ({kind_label} {searches_used + 1}/{max_searches}, "
                    f"{len(uncertain)} incertaines) : {next_key.to_str()}..."
                )

            try:
                allow_div = (searches_used + 2) <= max_searches
                consumed = self.execute_live_query(next_key, allow_divine_fallback=allow_div)
                searches_used += consumed
                if is_specific:
                    live_specific_used += 1
            except Exception as exc:
                if on_progress:
                    on_progress(f"Mode local conservé (API indisponible : {exc})")
                if not stop_on_api_error:
                    raise
                break

            # Cascade recalculation over ALL items immediately after every single live query!
            estimates, uncertain = evaluate_all()
            if on_update:
                on_update(estimates)

        return estimates

    def warm_one_stale_anchor(self) -> tuple[bool, str]:
        """Ultra-gentle idle warmer: refreshes AT MOST 1 stale (> TTL) base anchor.

        Returns (did_refresh, status_message). Does nothing if all 7 anchors are fresh
        or if the rate limiter has any pending wait/block.
        """
        rl = getattr(self.trade_client, "rate_limiter", None)
        if rl is not None:
            if rl.get_blocked_remaining("search") > 0 or rl.compute_wait_seconds("search") > 0:
                return False, "Veille ancres : en attente (quota IP occupé)"

        lg = self._current_league()
        anchors = base_anchor_keys(lg, self.thresholds)

        # Find the oldest stale anchor
        stale_candidate: BucketKey | None = None
        for anc in anchors:
            if self.store.get_exact_quote(anc, max_age_sec=self.quote_ttl_sec) is None:
                stale_candidate = anc
                break

        if stale_candidate is None:
            q_cnt, l_cnt = self.store.get_stats_counts(lg, self.quote_ttl_sec, self.listing_ttl_sec)
            return False, f"Table locale à jour ({q_cnt} quotes, {l_cnt} listings < 1h)"

        self.execute_live_query(stale_candidate, allow_divine_fallback=False)
        q_cnt, l_cnt = self.store.get_stats_counts(lg, self.quote_ttl_sec, self.listing_ttl_sec)
        return True, f"Ancre préchauffée ({q_cnt} quotes, {l_cnt} listings en base)"
