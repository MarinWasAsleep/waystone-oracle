"""Deterministic Waystone parser for Path of Exile 2 (v1.0.0 — Conquerors of Wraeclast).

Supports both:
1. /api/trade2/fetch JSON entries (listing + item payload)
2. Raw Ctrl+C clipboard item text from the PoE 2 game client

Strictly excludes obsolete Early Access mechanics (no Delirium instilling, no old
prefix=loot/suffix=danger heuristic, no removed chaotic omens).
"""

from __future__ import annotations

import re
from typing import Any

from waystone_oracle.models import WaystoneItem, WaystoneStats

# Exact trade2 stat texts for the 4 major brick mods (used for dynamic stat resolution too)
MAJOR_BRICK_TEXTS: dict[str, str] = {
    "less_recovery": "Players have #% less Recovery Rate of Life and Energy Shield",
    "max_res": "#% maximum Player Resistances",
    "ele_pen": "Monster Damage Penetrates #% Elemental Resistances",
    "temp_chains": "Players are periodically Cursed with Temporal Chains",
}

# Known special mod texts (parsing traps documented in PoE 2 v1.0)
COOLDOWN_TRADE_TEXT = "Players have #% more Cooldown Recovery Rate"
AILMENT_TYPO_TRADE_TEXT = "Monster have #% increased Elemental Ailment Application"

_FIRST_INT_RE = re.compile(r"([+-]?\d+)")
_FIRST_FLOAT_RE = re.compile(r"([+-]?\d+(?:\.\d+)?)")
_BASE_TIER_RE = re.compile(r"Waystone\s*\(Tier\s*(\d+)\)", re.IGNORECASE)
_HEADER_TIER_RE = re.compile(r"^\s*Waystone Tier:\s*(\d+)", re.IGNORECASE)
_REVIVES_RE = re.compile(r"^\s*Revives Available:\s*(\d+)", re.IGNORECASE)

# Header (augmented) stat lines in Ctrl+C text
_HEADER_STAT_PATTERNS: dict[str, re.Pattern[str]] = {
    "item_rarity": re.compile(r"^\s*(?:Item Rarity|Waystone IIR):\s*([+-]?\d+)%", re.IGNORECASE),
    "pack_size": re.compile(r"^\s*(?:Pack Size|Waystone Packsize):\s*([+-]?\d+)%", re.IGNORECASE),
    "monster_rarity": re.compile(r"^\s*(?:Monster Rarity):\s*([+-]?\d+)%", re.IGNORECASE),
    "monster_effectiveness": re.compile(r"^\s*(?:Monster Effectiveness):\s*([+-]?\d+)%", re.IGNORECASE),
    "waystone_drop_chance": re.compile(r"^\s*Waystone Drop Chance:\s*([+-]?\d+)%", re.IGNORECASE),
}

# Property names seen in /api/trade2/fetch item["properties"]
_JSON_PROP_MAP: dict[str, str] = {
    "item rarity": "item_rarity",
    "waystone iir": "item_rarity",
    "pack size": "pack_size",
    "waystone packsize": "pack_size",
    "monster rarity": "monster_rarity",
    "monster effectiveness": "monster_effectiveness",
    "waystone drop chance": "waystone_drop_chance",
}

# Regexes for the 4 major brick mods on Waystone explicit mod lines
_BRICK_LESS_RECOVERY_RE = re.compile(
    r"Players have\s+(\d+(?:\.\d+)?)%\s+less Recovery Rate of Life and Energy Shield",
    re.IGNORECASE,
)
_BRICK_MAX_RES_RE = re.compile(
    r"([+-]?\d+(?:\.\d+)?)%\s+maximum Player Resistances",
    re.IGNORECASE,
)
_BRICK_ELE_PEN_RE = re.compile(
    r"Monster Damage Penetrates\s+(\d+(?:\.\d+)?)%\s+Elemental Resistances",
    re.IGNORECASE,
)
_BRICK_TEMP_CHAINS_RE = re.compile(
    r"Players are (?:periodically )?Cursed with Temporal Chains",
    re.IGNORECASE,
)

# Extra documented parsing traps
_COOLDOWN_LESS_RE = re.compile(
    r"Players have\s+(\d+(?:\.\d+)?)%\s+less Cooldown Recovery Rate",
    re.IGNORECASE,
)
_COOLDOWN_MORE_RE = re.compile(
    r"Players have\s+([+-]?\d+(?:\.\d+)?)%\s+more Cooldown Recovery Rate",
    re.IGNORECASE,
)
_AILMENT_APP_RE = re.compile(
    r"Monsters?\s+have\s+(\d+(?:\.\d+)?)%\s+increased Elemental Ailment Application",
    re.IGNORECASE,
)

# Clean advanced Ctrl+C range annotations like "40(30-50)" and PoE 2 markup like "[Key|Label]" or "[Attack]"
_ROLLED_RANGE_RE = re.compile(r"(?<=\d)\(\s*[+-]?\d+(?:\.\d+)?\s*[-–—]\s*[+-]?\d+(?:\.\d+)?\s*\)")
_POE2_MARKUP_PIPE_RE = re.compile(r"\[[^\[\]|]+\|([^\[\]]+)\]")
_POE2_MARKUP_SIMPLE_RE = re.compile(r"\[([^\[\]|]+)\]")


def strip_poe2_markup(text: str) -> str:
    """Convert PoE 2 tooltip markup '[Key|Display Label]' -> 'Display Label' and '[Word]' -> 'Word'."""
    s = _POE2_MARKUP_PIPE_RE.sub(r"\1", text or "")
    s = _POE2_MARKUP_SIMPLE_RE.sub(r"\1", s)
    return re.sub(r"\s+", " ", s).strip()


def _clean_mod_line(line: str) -> str:
    cleaned = _ROLLED_RANGE_RE.sub("", strip_poe2_markup(line))
    return re.sub(r"\s+", " ", cleaned).strip()


def detect_mods_and_bricks(
    mod_lines: list[str],
    max_res_brick_max: int = -6,
) -> tuple[list[str], dict[str, float]]:
    """Detect the 4 major brick mods and normalize known special mod traps.

    Returns:
        (brick_keys, parsed_mod_values)
        where brick_keys contains any subset of:
        "less_recovery", "max_res", "ele_pen", "temp_chains"
    """
    bricks: list[str] = []
    parsed: dict[str, float] = {}

    for raw_line in mod_lines:
        line = _clean_mod_line(raw_line)
        if not line:
            continue

        m = _BRICK_LESS_RECOVERY_RE.search(line)
        if m:
            val = float(m.group(1))
            parsed["less_recovery"] = val
            if "less_recovery" not in bricks:
                bricks.append("less_recovery")
            continue

        m = _BRICK_MAX_RES_RE.search(line)
        if m:
            val = float(m.group(1))
            parsed["max_res"] = val
            # API trap: negative values like -8% are bricks; positive values are NOT bricks.
            if val <= max_res_brick_max and "max_res" not in bricks:
                bricks.append("max_res")
            continue

        m = _BRICK_ELE_PEN_RE.search(line)
        if m:
            val = float(m.group(1))
            parsed["ele_pen"] = val
            if "ele_pen" not in bricks:
                bricks.append("ele_pen")
            continue

        if _BRICK_TEMP_CHAINS_RE.search(line):
            parsed["temp_chains"] = 1.0
            if "temp_chains" not in bricks:
                bricks.append("temp_chains")
            continue

        # Known trap #1: "less Cooldown Recovery Rate" is stored as NEGATIVE on "more Cooldown Recovery Rate"
        m = _COOLDOWN_LESS_RE.search(line)
        if m:
            parsed["cooldown_recovery_more"] = -abs(float(m.group(1)))
            continue
        m = _COOLDOWN_MORE_RE.search(line)
        if m:
            parsed["cooldown_recovery_more"] = float(m.group(1))
            continue

        # Known trap #2: Official singular typo "Monster have #% increased Elemental Ailment Application"
        m = _AILMENT_APP_RE.search(line)
        if m:
            parsed["elemental_ailment_application"] = float(m.group(1))
            continue

    return bricks, parsed


def is_waystone_clipboard_text(text: str) -> bool:
    """Return True if raw clipboard text looks like a PoE 2 Waystone item."""
    if not text or "--------" not in text:
        return False
    lower = text.lower()
    return (
        "item class: waystones" in lower
        or "waystone tier:" in lower
        or ("waystone (tier" in lower and "rarity:" in lower)
    )


def parse_waystone_clipboard(text: str, max_res_brick_max: int = -6) -> WaystoneItem | None:
    """Parse raw Ctrl+C PoE 2 Waystone item text into a WaystoneItem."""
    if not is_waystone_clipboard_text(text):
        return None

    sections = [
        [ln.strip() for ln in sec.splitlines() if ln.strip()]
        for sec in text.replace("\r\n", "\n").split("--------")
    ]
    sections = [s for s in sections if s]
    if not sections:
        return None

    # Section 0: Item Class, Rarity, Name, Base Type
    header = sections[0]
    name = ""
    base_type = ""
    non_meta = [ln for ln in header if not ln.startswith("Item Class:") and not ln.startswith("Rarity:")]
    if len(non_meta) >= 2:
        name = non_meta[0]
        base_type = non_meta[1]
    elif len(non_meta) == 1:
        name = non_meta[0]
        base_type = non_meta[0]

    tier = 0
    m_base = _BASE_TIER_RE.search(base_type or name)
    if m_base:
        tier = int(m_base.group(1))

    revives: int | None = None
    corrupted = False
    stats_dict: dict[str, int] = {
        "item_rarity": 0,
        "pack_size": 0,
        "monster_rarity": 0,
        "monster_effectiveness": 0,
        "waystone_drop_chance": 0,
    }
    explicit_mods: list[str] = []

    for sec_idx, lines in enumerate(sections[1:], start=1):
        # Skip flavor/help text or item level / requirements-only sections
        if len(lines) == 1 and lines[0].lower() == "corrupted":
            corrupted = True
            continue
        if all(ln.lower().startswith(("item level:", "can be used in a map device")) for ln in lines):
            continue

        is_prop_section = False
        for ln in lines:
            mt = _HEADER_TIER_RE.match(ln)
            if mt:
                tier = int(mt.group(1))
                is_prop_section = True
                continue
            mr = _REVIVES_RE.match(ln)
            if mr:
                revives = int(mr.group(1))
                is_prop_section = True
                continue
            matched_stat = False
            for key, pat in _HEADER_STAT_PATTERNS.items():
                ms = pat.match(ln)
                if ms:
                    stats_dict[key] = int(ms.group(1))
                    is_prop_section = True
                    matched_stat = True
                    break
            if matched_stat:
                continue
            if ln.lower().startswith(("monster level:", "waystone tier:", "revives available:")):
                is_prop_section = True
                continue

        if is_prop_section:
            continue

        # Otherwise collect mod lines (excluding descriptive tooltips & tags)
        for ln in lines:
            low = ln.lower()
            if low == "corrupted":
                corrupted = True
                continue
            if low.startswith((
                "item level:",
                "can be used in",
                "note:",
                "mirrored",
                "unidentified",
                "fractured item",
                "place this waystone",
            )):
                continue
            if low.endswith("(implicit)") or low.endswith("(enchant)"):
                continue
            explicit_mods.append(_clean_mod_line(ln))

    bricks, parsed_vals = detect_mods_and_bricks(explicit_mods, max_res_brick_max=max_res_brick_max)

    return WaystoneItem(
        name=name or base_type or f"Waystone (Tier {tier})",
        base_type=base_type or f"Waystone (Tier {tier})",
        tier=tier,
        corrupted=corrupted,
        revives=revives,
        stats=WaystoneStats(**stats_dict),
        explicit_mods=explicit_mods,
        brick_mods=bricks,
        parsed_mod_values=parsed_vals,
    )


def _extract_first_int(text: str) -> int | None:
    m = _FIRST_INT_RE.search(text or "")
    return int(m.group(1)) if m else None


def parse_trade_fetch_entry(
    entry: dict[str, Any],
    max_res_brick_max: int = -6,
) -> WaystoneItem | None:
    """Parse a single result entry from /api/trade2/fetch into a WaystoneItem."""
    if not isinstance(entry, dict):
        return None
    item = entry.get("item")
    if not isinstance(item, dict):
        return None

    listing = entry.get("listing") if isinstance(entry.get("listing"), dict) else {}
    stash = listing.get("stash") if isinstance(listing.get("stash"), dict) else {}

    base_type = str(item.get("baseType") or item.get("typeLine") or "").strip()
    name = str(item.get("name") or "").strip()
    full_name = f"{name} {base_type}".strip() if name and base_type and name != base_type else (name or base_type)

    tier = 0
    m_base = _BASE_TIER_RE.search(base_type or full_name)
    if m_base:
        tier = int(m_base.group(1))

    revives: int | None = None
    stats_dict: dict[str, int] = {
        "item_rarity": 0,
        "pack_size": 0,
        "monster_rarity": 0,
        "monster_effectiveness": 0,
        "waystone_drop_chance": 0,
    }

    for prop in item.get("properties") or []:
        if not isinstance(prop, dict):
            continue
        pname = strip_poe2_markup(str(prop.get("name") or "")).lower()
        values = prop.get("values") or []
        raw_val = ""
        if values and isinstance(values[0], (list, tuple)) and values[0]:
            raw_val = str(values[0][0])
        elif isinstance(values, str):
            raw_val = values

        if pname in ("waystone tier", "map tier"):
            val = _extract_first_int(raw_val)
            if val is not None:
                tier = val
        elif pname in ("revives available", "waystone revives"):
            val = _extract_first_int(raw_val)
            if val is not None:
                revives = val
        elif pname in _JSON_PROP_MAP:
            val = _extract_first_int(raw_val)
            if val is not None:
                stats_dict[_JSON_PROP_MAP[pname]] = val

    mod_lines: list[str] = []
    for key in ("explicitMods", "fracturedMods", "desecratedMods"):
        for mod in item.get(key) or []:
            if isinstance(mod, str) and mod.strip():
                mod_lines.append(_clean_mod_line(mod))
            elif isinstance(mod, dict):
                desc = mod.get("description") or mod.get("text")
                if isinstance(desc, str) and desc.strip():
                    mod_lines.append(_clean_mod_line(desc))

    bricks, parsed_vals = detect_mods_and_bricks(mod_lines, max_res_brick_max=max_res_brick_max)

    x_val = stash.get("x")
    y_val = stash.get("y")
    x = int(x_val) if isinstance(x_val, int) and not isinstance(x_val, bool) else None
    y = int(y_val) if isinstance(y_val, int) and not isinstance(y_val, bool) else None
    stash_name = str(stash.get("name")) if stash.get("name") is not None else None

    return WaystoneItem(
        name=full_name or f"Waystone (Tier {tier})",
        base_type=base_type or f"Waystone (Tier {tier})",
        tier=tier,
        corrupted=bool(item.get("corrupted", False)),
        revives=revives,
        stats=WaystoneStats(**stats_dict),
        explicit_mods=mod_lines,
        brick_mods=bricks,
        parsed_mod_values=parsed_vals,
        x=x,
        y=y,
        stash_name=stash_name,
        item_id=str(entry.get("id") or item.get("id") or "") or None,
    )
