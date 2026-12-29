"""Data models for WaystoneOracle V2 (PoE 2 v1.0.0)."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


CURRENCY_UNITS: dict[str, str] = {
    "chaos": "c",
    "divine": "d",
    "exalted": "ex",
}

# Canonical confidence labels emitted by the pricing engine (French UI contract).
CONFIDENCE_FIABLE = "Fiable"
CONFIDENCE_A_CONFIRMER = "À confirmer"
CONFIDENCE_PEU_FIABLE = "Peu fiable"


def format_amount(value: float) -> str:
    """Compact human-readable amount: integers without decimals, small values with 2 decimals.

    Never let compact rounding jump across a price-tier boundary (1/10/20):
    e.g. 0.96 must stay "0.96" instead of becoming "1", 10.04 must stay
    "10.04" instead of "10", and 19.96 must stay "19.96" instead of "20".
    """
    try:
        val = float(value)
    except (TypeError, ValueError):
        return str(value)
    if not math.isfinite(val):
        return str(val)
    rounded = int(round(val))
    if abs(val - round(val)) < 0.05:
        av = abs(val)
        ar = abs(rounded)
        crossed_boundary = False
        for boundary in (1, 10, 20):
            if (av < boundary <= ar) or (av > boundary >= ar):
                crossed_boundary = True
                break
        if crossed_boundary:
            return f"{val:.2f}"
        return str(rounded)
    if abs(val) >= 0.095:
        return f"{val:.1f}"
    return f"{val:.2f}"


def convert_currency_amount(
    amount: float | None,
    from_currency: str,
    to_currency: str,
    divine_to_chaos: float = 22.3,
    exalted_to_chaos: float = 0.0556,
) -> float | None:
    """Convert between chaos / divine / exalted using chaos as the pivot.

    Returns None when the amount/rate is non-finite, when a required rate is
    <= 0, or when either currency is unknown.
    """
    if amount is None:
        return None
    try:
        val = float(amount)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val):
        return None
    src = (from_currency or "chaos").strip().lower()
    dst = (to_currency or "chaos").strip().lower()
    if src not in ("chaos", "divine", "exalted") or dst not in ("chaos", "divine", "exalted"):
        return None
    try:
        div = float(divine_to_chaos)
        exa = float(exalted_to_chaos)
    except (TypeError, ValueError):
        return None
    if src == "chaos":
        chaos = val
    elif src == "divine":
        if not (math.isfinite(div) and div > 0):
            return None
        chaos = val * div
    else:  # exalted
        if not (math.isfinite(exa) and exa > 0):
            return None
        chaos = val * exa
    if dst == "chaos":
        return chaos
    if dst == "divine":
        if not (math.isfinite(div) and div > 0):
            return None
        return chaos / div
    if not (math.isfinite(exa) and exa > 0):
        return None
    return chaos / exa


class PriceTier(str, Enum):
    GRAY = "GRAY"        # < 1c (or Tier <= 14)
    BLUE = "BLUE"        # 1c .. <= 10c
    GREEN = "GREEN"      # > 10c .. < 20c
    GOLD = "GOLD"        # >= 20c (only when proven/verified; never forced)
    UNKNOWN = "UNKNOWN"  # No reliable local price; never counted/displayed as BLUE

    @property
    def label(self) -> str:
        return {
            PriceTier.GRAY: "< 1c",
            PriceTier.BLUE: "1–10c",
            PriceTier.GREEN: "10–20c",
            PriceTier.GOLD: "20c+",
            PriceTier.UNKNOWN: "Inconnu",
        }[self]

    @property
    def color_hex(self) -> str:
        return {
            PriceTier.GRAY: "#8E9297",
            PriceTier.BLUE: "#3B82F6",
            PriceTier.GREEN: "#22C55E",
            PriceTier.GOLD: "#F59E0B",
            PriceTier.UNKNOWN: "#94A3B8",
        }[self]

    @property
    def sort_rank(self) -> int:
        # UNKNOWN sits between GREEN and BLUE so valuable unknown maps are never
        # buried under cheap known BLUE maps.
        return {
            PriceTier.GOLD: 0,
            PriceTier.GREEN: 1,
            PriceTier.UNKNOWN: 2,
            PriceTier.BLUE: 3,
            PriceTier.GRAY: 4,
        }[self]


@dataclass(frozen=True)
class WaystoneStats:
    """The 5 header (augmented) yield stats of a PoE 2 v1.0 Waystone."""

    item_rarity: int = 0
    pack_size: int = 0
    monster_rarity: int = 0
    monster_effectiveness: int = 0
    waystone_drop_chance: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "item_rarity": self.item_rarity,
            "pack_size": self.pack_size,
            "monster_rarity": self.monster_rarity,
            "monster_effectiveness": self.monster_effectiveness,
            "waystone_drop_chance": self.waystone_drop_chance,
        }

    def as_tuple(self) -> tuple[int, int, int, int, int]:
        """Fixed 5-stat ordering: (eff, iir, mrar, pack, drop)."""
        return (
            self.monster_effectiveness,
            self.item_rarity,
            self.monster_rarity,
            self.pack_size,
            self.waystone_drop_chance,
        )

    def short_summary(self) -> str:
        def _fmt(value: int) -> str:
            return f"+{value}%" if value > 0 else f"{value}%"

        parts: list[str] = []
        if self.monster_effectiveness:
            parts.append(f"Eff {_fmt(self.monster_effectiveness)}")
        if self.item_rarity:
            parts.append(f"IIR {_fmt(self.item_rarity)}")
        if self.monster_rarity:
            parts.append(f"MRar {_fmt(self.monster_rarity)}")
        if self.pack_size:
            parts.append(f"Pack {_fmt(self.pack_size)}")
        if self.waystone_drop_chance:
            parts.append(f"Drop {_fmt(self.waystone_drop_chance)}")
        return " | ".join(parts) if parts else "Aucune stat d'en-tête"


@dataclass
class WaystoneItem:
    """Normalized Waystone parsed from either trade2 /fetch JSON or Ctrl+C text."""

    name: str
    base_type: str
    tier: int
    corrupted: bool
    revives: int | None  # 0 means 6+ mods (3 Precursor Tablet slots)
    stats: WaystoneStats
    explicit_mods: list[str] = field(default_factory=list)
    brick_mods: list[str] = field(default_factory=list)
    parsed_mod_values: dict[str, float] = field(default_factory=dict)
    x: int | None = None
    y: int | None = None
    stash_name: str | None = None
    item_id: str | None = None
    rarity: str = "rare"
    # Number of explicit affix modifiers when known (PoE2 advanced Ctrl+C copy);
    # None for legacy snapshots / trade fetch entries without that information.
    modifier_count: int | None = None

    @property
    def has_major_brick(self) -> bool:
        return len(self.brick_mods) > 0

    @property
    def revives_zero(self) -> bool:
        return self.revives == 0


@dataclass(frozen=True)
class BucketKey:
    """Canonical query key for trade2 floor quotes (includes league & status)."""

    tier: int
    corrupted: bool
    revives_zero: bool
    top_stats: tuple[tuple[str, int], ...]  # sorted (stat_key, min_value)
    exclude_bricks: bool
    currency: str  # "chaos" or "divine"
    league: str = ""
    status: str = "securable"
    # Optional upper bounds for targeted comparable-box ("band") queries.
    # Empty for legacy floor/exact buckets -> to_str stays backward compatible.
    max_stats: tuple[tuple[str, int], ...] = ()
    # Optional rarity for site-default waystone queries ("" keeps old keys/API).
    rarity: str = ""
    # Optional explicit-affix filter (opt-in; omitted from legacy keys when None).
    min_mod_count: int | None = None

    def stat_vector(self) -> tuple[int, int, int, int, int]:
        d = dict(self.top_stats)
        return (
            int(d.get("monster_effectiveness", 0)),
            int(d.get("item_rarity", 0)),
            int(d.get("monster_rarity", 0)),
            int(d.get("pack_size", 0)),
            int(d.get("waystone_drop_chance", 0)),
        )

    def max_stat_vector(self) -> tuple[int, int, int, int, int]:
        d = dict(self.max_stats)
        return (
            int(d.get("monster_effectiveness", 0)),
            int(d.get("item_rarity", 0)),
            int(d.get("monster_rarity", 0)),
            int(d.get("pack_size", 0)),
            int(d.get("waystone_drop_chance", 0)),
        )

    def to_str(self) -> str:
        stats_s = ",".join(f"{k}>={v}" for k, v in self.top_stats) or "floor"
        max_s = ""
        if self.max_stats:
            max_s = "|max:" + ",".join(f"{k}<={v}" for k, v in self.max_stats)
        lg = self.league or "*"
        rarity_s = f"|rarity={self.rarity}" if self.rarity else ""
        mods_s = (
            f"|mods>={int(self.min_mod_count)}"
            if self.min_mod_count is not None
            else ""
        )
        return (
            f"{lg}|{self.status}|T{self.tier}|corr={int(self.corrupted)}|rev0={int(self.revives_zero)}|"
            f"{stats_s}{max_s}|nobrick={int(self.exclude_bricks)}|{self.currency}{rarity_s}{mods_s}"
        )


@dataclass
class ComparableListing:
    """Single seller listing from /api/trade2/fetch (or SQLite listings table)."""

    listing_id: str
    account_name: str
    price_amount: float
    price_currency: str
    indexed: str
    tier: int
    revives: int | None
    stats: WaystoneStats
    has_major_brick: bool
    brick_mods: list[str] = field(default_factory=list)
    price_chaos: float | None = None


@dataclass
class MonotonicBounds:
    """Local monotonic bounds [L, U] computed from SQLite floor_quotes and listings."""

    lower_c: float | None         # raw max F3(q) over q <= X
    upper_c: float | None         # raw 3rd distinct seller price over listings >= X
    lower_widened_c: float | None  # L * (1 - m(age))
    upper_widened_c: float | None  # U * (1 + m(age))
    lower_age_sec: float | None
    upper_age_sec: float | None
    lower_source_key: str = ""
    upper_distinct_sellers: int = 0
    inconsistent: bool = False    # True when L > U due to market drift
    dominating_listings: list[ComparableListing] = field(default_factory=list)


@dataclass
class PriceEstimate:
    """Result of pricing and classifying a Waystone (local bounds or live quote)."""

    item: WaystoneItem
    price_tier: PriceTier
    currency: str  # "chaos" or "divine"
    quick_sell: float | None  # offer #3 (or lower bound)
    market_price: float | None  # display price in `currency`
    distinct_sellers: int
    comparables: list[ComparableListing] = field(default_factory=list)
    bucket_key: BucketKey | None = None
    trade_url: str = ""
    reason: str = ""
    from_cache: bool = False
    is_forced_gold_peak: bool = False
    unverified: bool = False  # True -> displays "?" badge (needs manual/next live check)
    lower_bound_c: float | None = None
    upper_bound_c: float | None = None
    total_matches: int | None = None
    price_bound: str = ""  # "" | "lower" (≥) | "upper" (≤) when market_price is a bound
    # First raw live-query listings in exact API/fetch order (before any dedup,
    # distance sort or filtering), so the UI can show the actual sources used.
    live_results: list[ComparableListing] = field(default_factory=list)
    # Trust tier: one of CONFIDENCE_FIABLE / CONFIDENCE_A_CONFIRMER /
    # CONFIDENCE_PEU_FIABLE. Empty on legacy objects -> derived by confidence_label.
    confidence_level: str = ""
    # Numeric chaos price range (low <= high, always >= 0).
    price_range_low_c: float | None = None
    price_range_high_c: float | None = None
    # Concise French bullet lines for the "Pourquoi ce prix" UI panel.
    explanation: list[str] = field(default_factory=list)

    @property
    def confidence_label(self) -> str:
        if self.confidence_level:
            return self.confidence_level
        return CONFIDENCE_PEU_FIABLE if self.unverified else CONFIDENCE_FIABLE

    def display_price(
        self,
        display_currency: str = "auto",
        divine_to_chaos: float = 22.3,
        exalted_to_chaos: float = 0.0556,
    ) -> str:
        """Format the price in the requested currency (auto / chaos / divine / exalted)."""
        suffix = "?" if self.unverified else ""
        target = (display_currency or "auto").strip().lower()
        if target not in ("auto", "chaos", "divine", "exalted"):
            target = "auto"
        if self.price_tier == PriceTier.UNKNOWN:
            # Unknown has no market price at all; never masquerade as BLUE/1c.
            return "?"
        if self.market_price is None:
            if self.price_tier == PriceTier.GRAY:
                return "<1c"
            if self.price_tier == PriceTier.GOLD:
                has_lower = self.lower_bound_c is not None and self.lower_bound_c >= 20.0
                base = float(self.lower_bound_c) if has_lower else 20.0
                if target in ("auto", "chaos"):
                    if has_lower:
                        return f"≥{int(round(base))}c{suffix}"
                    return f"20c+{suffix}"
                converted = convert_currency_amount(
                    base, "chaos", target, divine_to_chaos, exalted_to_chaos
                )
                if converted is None:
                    if has_lower:
                        return f"≥{int(round(base))}c{suffix}"
                    return f"20c+{suffix}"
                return f"≥{format_amount(converted)}{CURRENCY_UNITS[target]}{suffix}"
            return "?"
        src_currency = (self.currency or "chaos").strip().lower()
        prefix = {
            "lower": "≥",
            "upper": "≤",
            "approx": "≈",
        }.get(self.price_bound, "")
        if target == "auto":
            unit = CURRENCY_UNITS.get(src_currency, "c")
            return f"{prefix}{format_amount(float(self.market_price))}{unit}{suffix}"
        converted = convert_currency_amount(
            float(self.market_price),
            src_currency,
            target,
            divine_to_chaos,
            exalted_to_chaos,
        )
        if converted is None:
            unit = CURRENCY_UNITS.get(src_currency, "c")
            return f"{prefix}{format_amount(float(self.market_price))}{unit}{suffix}"
        return f"{prefix}{format_amount(converted)}{CURRENCY_UNITS.get(target, 'c')}{suffix}"

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "name": self.item.name,
            "tier": self.item.tier,
            "x": self.item.x,
            "y": self.item.y,
            "price_tier": self.price_tier.value,
            "currency": self.currency,
            "quick_sell": self.quick_sell,
            "market_price": self.market_price,
            "distinct_sellers": self.distinct_sellers,
            "has_major_brick": self.item.has_major_brick,
            "unverified": self.unverified,
            "lower_bound_c": self.lower_bound_c,
            "upper_bound_c": self.upper_bound_c,
            "reason": self.reason,
            "confidence_level": self.confidence_label,
            "price_range_low_c": self.price_range_low_c,
            "price_range_high_c": self.price_range_high_c,
            "explanation": list(self.explanation),
            "total_matches": self.total_matches,
            "price_bound": self.price_bound,
            "live_results_count": len(self.live_results),
            "live_results_preview": [
                {
                    "listing_id": lst.listing_id,
                    "account_name": lst.account_name,
                    "price_amount": lst.price_amount,
                    "price_currency": lst.price_currency,
                }
                for lst in self.live_results[:10]
            ],
        }
