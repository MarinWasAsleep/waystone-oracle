"""Data models for WaystoneOracle V2 (PoE 2 v1.0.0)."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class PriceTier(str, Enum):
    GRAY = "GRAY"    # < 1c (or Tier <= 14)
    BLUE = "BLUE"    # 1c .. <= 8c (1-10c safe bucket)
    GREEN = "GREEN"  # > 8c .. < 18c (10-20c safe bucket)
    GOLD = "GOLD"    # >= 18c (20c+, Divine, rare/unverified without upper bound, or big peak)

    @property
    def label(self) -> str:
        return {
            PriceTier.GRAY: "< 1c",
            PriceTier.BLUE: "1–10c",
            PriceTier.GREEN: "10–20c",
            PriceTier.GOLD: "20c+",
        }[self]

    @property
    def color_hex(self) -> str:
        return {
            PriceTier.GRAY: "#8E9297",
            PriceTier.BLUE: "#3B82F6",
            PriceTier.GREEN: "#22C55E",
            PriceTier.GOLD: "#F59E0B",
        }[self]

    @property
    def sort_rank(self) -> int:
        return {
            PriceTier.GOLD: 0,
            PriceTier.GREEN: 1,
            PriceTier.BLUE: 2,
            PriceTier.GRAY: 3,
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
        parts: list[str] = []
        if self.monster_effectiveness:
            parts.append(f"Eff +{self.monster_effectiveness}%")
        if self.item_rarity:
            parts.append(f"IIR +{self.item_rarity}%")
        if self.monster_rarity:
            parts.append(f"MRar +{self.monster_rarity}%")
        if self.pack_size:
            parts.append(f"Pack +{self.pack_size}%")
        if self.waystone_drop_chance:
            parts.append(f"Drop +{self.waystone_drop_chance}%")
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

    def stat_vector(self) -> tuple[int, int, int, int, int]:
        d = dict(self.top_stats)
        return (
            int(d.get("monster_effectiveness", 0)),
            int(d.get("item_rarity", 0)),
            int(d.get("monster_rarity", 0)),
            int(d.get("pack_size", 0)),
            int(d.get("waystone_drop_chance", 0)),
        )

    def to_str(self) -> str:
        stats_s = ",".join(f"{k}>={v}" for k, v in self.top_stats) or "floor"
        lg = self.league or "*"
        return (
            f"{lg}|{self.status}|T{self.tier}|corr={int(self.corrupted)}|rev0={int(self.revives_zero)}|"
            f"{stats_s}|nobrick={int(self.exclude_bricks)}|{self.currency}"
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

    def display_price(self) -> str:
        suffix = "?" if self.unverified else ""
        if self.market_price is None:
            if self.price_tier == PriceTier.GRAY:
                return "<1c"
            if self.price_tier == PriceTier.GOLD:
                if self.lower_bound_c is not None and self.lower_bound_c >= 18.0:
                    return f"≥{int(round(self.lower_bound_c))}c{suffix}"
                return f"20c+{suffix}"
            return "?"
        unit = "d" if self.currency == "divine" else "c"
        val = self.market_price
        if abs(val - round(val)) < 0.05:
            return f"{int(round(val))}{unit}{suffix}"
        return f"{val:.1f}{unit}{suffix}"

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
        }
