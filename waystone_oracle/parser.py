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

_SIGNED_NUM_SRC = r"[+\-\u2212]?\s*\d+(?:[.,]\d+)?"
_UNSIGNED_NUM_SRC = r"\d+(?:[.,]\d+)?"
_FIRST_INT_RE = re.compile(rf"({_SIGNED_NUM_SRC})")
_FIRST_FLOAT_RE = re.compile(rf"({_SIGNED_NUM_SRC})")
_BASE_TIER_RE = re.compile(r"(?:Waystone|Map)\s*\(\s*Tier\s*:?\s*(\d+)\s*\)", re.IGNORECASE)
_TIER_IN_TEXT_RE = re.compile(
    r"\b(?:waystone|map)\s*(?:\(\s*)?tier\s*[:=]?\s*(\d+)", re.IGNORECASE
)
_HEADER_TIER_RE = re.compile(r"^\s*(?:Waystone|Map)\s*Tier\s*[:=]?\s*(\d+)", re.IGNORECASE)
_REVIVES_RE = re.compile(
    r"^\s*(?:Revives Available|Waystone Revives)\s*[:=]?\s*(\d+)", re.IGNORECASE
)
_RARITY_RE = re.compile(r"^\s*Rarity:\s*([A-Za-z]+)", re.IGNORECASE)
_KNOWN_RARITIES = ("normal", "magic", "rare", "unique")
_CORRUPTED_LINES = ("corrupted", "twice corrupted")


def _parse_number(raw: object) -> float | None:
    """Parse a signed number tolerating Unicode minus, spaces and decimal commas."""
    if raw is None:
        return None
    s = str(raw).strip()
    s = s.replace("\u2212", "-").replace("\u2013", "-").replace("\u2014", "-")
    s = re.sub(r"\s+", "", s)
    if not s:
        return None
    if "," in s and "." in s:
        s = s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    m = re.search(r"[+\-]?\d+(?:\.\d+)?", s)
    if not m:
        return None
    try:
        value = float(m.group(0))
    except ValueError:
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return value


def _parse_int(raw: object) -> int | None:
    value = _parse_number(raw)
    if value is None:
        return None
    return int(value)


def _coerce_bool(raw: object) -> bool:
    """Explicit boolean coercion: 'false'/'0' MUST be False (never bool('false'))."""
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return raw != 0
    if isinstance(raw, str):
        value = raw.strip().lower()
        if value in ("true", "1", "yes", "y", "oui", "corrupted"):
            return True
        if value in ("false", "0", "no", "n", "non", "", "none", "null", "uncorrupted"):
            return False
        return False
    return False


def _extract_tier_from_texts(texts: list[str]) -> int:
    for text in texts:
        if not text:
            continue
        m = _BASE_TIER_RE.search(text) or _TIER_IN_TEXT_RE.search(text)
        if m:
            value = _parse_int(m.group(1))
            if value is not None and value > 0:
                return value
    return 0

# PoE 2 advanced Ctrl+C copy mod headers, e.g.
# { Prefix Modifier "Rapid" (Tier: 1) — Attack Speed }
# { Fractured Suffix Modifier ... } / { Desecrated Prefix Modifier ... }
_ADVANCED_MOD_HEADER_RE = re.compile(
    r"^\s*\{\s*(?:[A-Za-z]+\s+)*(Prefix|Suffix|Unique)\s+Modifier\b",
    re.IGNORECASE,
)
_ADVANCED_ANY_MOD_HEADER_RE = re.compile(
    r"^\s*\{\s*[^{}]*\bModifier\b",
    re.IGNORECASE,
)


def _normalize_rarity(raw: object) -> str:
    """Normalize known rarities; missing/unknown values fall back to 'rare'.

    The fallback is documented to preserve legacy payload compatibility. Unknown
    rarity strings are intentionally NOT trusted as distinct site filter values.
    """
    value = str(raw or "").strip().lower()
    return value if value in _KNOWN_RARITIES else "rare"

# Header (augmented) stat lines in Ctrl+C text
_HEADER_STAT_PATTERNS: dict[str, re.Pattern[str]] = {
    "item_rarity": re.compile(rf"^\s*(?:Item Rarity|Waystone IIR):\s*({_SIGNED_NUM_SRC})%", re.IGNORECASE),
    "pack_size": re.compile(rf"^\s*(?:Pack Size|Waystone Packsize):\s*({_SIGNED_NUM_SRC})%", re.IGNORECASE),
    "monster_rarity": re.compile(rf"^\s*(?:Monster Rarity):\s*({_SIGNED_NUM_SRC})%", re.IGNORECASE),
    "monster_effectiveness": re.compile(rf"^\s*(?:Monster Effectiveness):\s*({_SIGNED_NUM_SRC})%", re.IGNORECASE),
    "waystone_drop_chance": re.compile(rf"^\s*(?:Waystone Drop Chance):\s*({_SIGNED_NUM_SRC})%", re.IGNORECASE),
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
    rf"Players have\s+({_SIGNED_NUM_SRC})%\s+less Recovery Rate of Life and Energy Shield",
    re.IGNORECASE,
)
_BRICK_MAX_RES_RE = re.compile(
    rf"({_SIGNED_NUM_SRC})%\s+maximum Player Resistances",
    re.IGNORECASE,
)
_BRICK_ELE_PEN_RE = re.compile(
    rf"Monster Damage Penetrates\s+({_SIGNED_NUM_SRC})%\s+Elemental Resistances",
    re.IGNORECASE,
)
_BRICK_TEMP_CHAINS_RE = re.compile(
    r"Players are (?:periodically )?Cursed with Temporal Chains",
    re.IGNORECASE,
)

# Extra documented parsing traps
_COOLDOWN_LESS_RE = re.compile(
    rf"Players have\s+({_SIGNED_NUM_SRC})%\s+less Cooldown Recovery Rate",
    re.IGNORECASE,
)
_COOLDOWN_MORE_RE = re.compile(
    rf"Players have\s+({_SIGNED_NUM_SRC})%\s+more Cooldown Recovery Rate",
    re.IGNORECASE,
)
_AILMENT_APP_RE = re.compile(
    rf"Monsters?\s+have\s+({_SIGNED_NUM_SRC})%\s+increased Elemental Ailment Application",
    re.IGNORECASE,
)

# Clean advanced Ctrl+C range annotations like "40(30-50)" and PoE 2 markup like "[Key|Label]" or "[Attack]"
_ROLLED_RANGE_RE = re.compile(
    rf"(?<=\d)\s*\(\s*[+\-\u2212]?\s*\d+(?:[.,]\d+)?\s*[-–—]\s*[+\-\u2212]?\s*\d+(?:[.,]\d+)?\s*\)"
)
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
            val = _parse_number(m.group(1))
            if val is None:
                continue
            parsed["less_recovery"] = val
            if "less_recovery" not in bricks:
                bricks.append("less_recovery")
            continue

        m = _BRICK_MAX_RES_RE.search(line)
        if m:
            val = _parse_number(m.group(1))
            if val is None:
                continue
            parsed["max_res"] = val
            # API trap: negative values like -8% are bricks; positive values are NOT bricks.
            if val <= max_res_brick_max and "max_res" not in bricks:
                bricks.append("max_res")
            continue

        m = _BRICK_ELE_PEN_RE.search(line)
        if m:
            val = _parse_number(m.group(1))
            if val is None:
                continue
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
            val = _parse_number(m.group(1))
            if val is not None:
                parsed["cooldown_recovery_more"] = -abs(val)
            continue
        m = _COOLDOWN_MORE_RE.search(line)
        if m:
            val = _parse_number(m.group(1))
            if val is not None:
                parsed["cooldown_recovery_more"] = val
            continue

        # Known trap #2: Official singular typo "Monster have #% increased Elemental Ailment Application"
        m = _AILMENT_APP_RE.search(line)
        if m:
            val = _parse_number(m.group(1))
            if val is not None:
                parsed["elemental_ailment_application"] = val
            continue

    return bricks, parsed


def is_waystone_clipboard_text(text: str) -> bool:
    """Return True if raw clipboard text looks like a PoE 2 Waystone item."""
    if not text or "--------" not in text:
        return False
    lower = text.lower()
    return bool(
        "item class: waystones" in lower
        # "Map Tier" alone also matches PoE 1 maps: require the word "waystone".
        or (re.search(r"\b(?:waystone|map)\s*tier\s*[:=]", lower) and "waystone" in lower)
        or re.search(r"waystone\s*\(\s*tier\b", lower) and "rarity:" in lower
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
    rarity = "rare"
    for ln in header:
        m_rarity = _RARITY_RE.match(ln)
        if m_rarity:
            rarity = _normalize_rarity(m_rarity.group(1))
            break
    non_meta = [ln for ln in header if not ln.startswith("Item Class:") and not ln.startswith("Rarity:")]
    if len(non_meta) >= 2:
        name = non_meta[0]
        base_type = non_meta[1]
    elif len(non_meta) == 1:
        name = non_meta[0]
        base_type = non_meta[0]

    tier = _extract_tier_from_texts([base_type, name, " ".join(header)])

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
    # Count explicit affix headers globally so advanced copies stay detectable
    # even if a header line lands in an unusual section.
    advanced_affix_headers = sum(
        1
        for raw_line in (text or "").replace("\r\n", "\n").splitlines()
        if _ADVANCED_MOD_HEADER_RE.match(raw_line.strip())
    )

    for sec_idx, lines in enumerate(sections[1:], start=1):
        # Skip flavor/help text or item level / requirements-only sections
        if len(lines) == 1 and lines[0].lower() in _CORRUPTED_LINES:
            corrupted = True
            continue
        if all(ln.lower().startswith(("item level:", "can be used in a map device")) for ln in lines):
            continue

        is_prop_section = False
        for ln in lines:
            mt = _HEADER_TIER_RE.match(ln)
            if mt:
                parsed_tier = _parse_int(mt.group(1))
                if parsed_tier is not None and parsed_tier > 0:
                    tier = parsed_tier
                is_prop_section = True
                continue
            mr = _REVIVES_RE.match(ln)
            if mr:
                parsed_rev = _parse_int(mr.group(1))
                if parsed_rev is not None:
                    revives = parsed_rev
                is_prop_section = True
                continue
            matched_stat = False
            for key, pat in _HEADER_STAT_PATTERNS.items():
                ms = pat.match(ln)
                if ms:
                    parsed_stat = _parse_int(ms.group(1))
                    if parsed_stat is not None:
                        stats_dict[key] = parsed_stat
                    is_prop_section = True
                    matched_stat = True
                    break
            if matched_stat:
                continue
            if ln.lower().startswith(("monster level:", "waystone tier:", "map tier:", "revives available:")):
                is_prop_section = True
                continue

        if is_prop_section:
            continue

        # Otherwise collect mod lines (excluding descriptive tooltips & tags)
        for ln in lines:
            low = ln.lower()
            if low in _CORRUPTED_LINES:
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
            # PoE 2 advanced copy headers ({ Prefix Modifier ... }): never treat
            # the header itself as a mod line. If the line carries trailing mod
            # text after '}', keep that text.
            if _ADVANCED_ANY_MOD_HEADER_RE.match(ln):
                if "}" in ln:
                    tail = _clean_mod_line(ln.rsplit("}", 1)[1])
                    if tail and tail not in explicit_mods:
                        explicit_mods.append(tail)
                continue
            cleaned = _clean_mod_line(ln)
            if cleaned and cleaned not in explicit_mods:
                explicit_mods.append(cleaned)

    if tier <= 0:
        return None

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
        rarity=rarity,
        modifier_count=advanced_affix_headers if advanced_affix_headers > 0 else None,
    )


def _extract_first_int(text: str) -> int | None:
    m = _FIRST_INT_RE.search(str(text or ""))
    if not m:
        return None
    return _parse_int(m.group(1))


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

    type_line = str(item.get("typeLine") or "").strip()
    base_type = str(item.get("baseType") or type_line or "").strip()
    name = str(item.get("name") or "").strip()
    full_name = f"{name} {base_type}".strip() if name and base_type and name != base_type else (name or base_type)
    is_waystone = any(
        "waystone" in candidate.lower()
        for candidate in (base_type, type_line, name, full_name)
    )

    tier = _extract_tier_from_texts([base_type, type_line, name, full_name])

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
        pname = re.sub(r"\s+", " ", strip_poe2_markup(str(prop.get("name") or "")).lower()).strip()
        values = prop.get("values") or []
        raw_val = ""
        if values and isinstance(values[0], (list, tuple)) and values[0]:
            raw_val = str(values[0][0])
        elif isinstance(values, str):
            raw_val = values
        elif isinstance(values, (int, float)) and not isinstance(values, bool):
            raw_val = str(values)

        if pname in ("waystone tier", "map tier"):
            val = _extract_first_int(raw_val)
            if val is not None and val > 0:
                tier = val
        elif pname in ("revives available", "waystone revives"):
            val = _extract_first_int(raw_val)
            if val is not None and val >= 0:
                revives = val
        elif pname in _JSON_PROP_MAP:
            val = _extract_first_int(raw_val)
            if val is not None:
                stats_dict[_JSON_PROP_MAP[pname]] = val

    mod_lines: list[str] = []
    seen_mod_lines: set[str] = set()
    for key in (
        "explicitMods",
        "fracturedMods",
        "desecratedMods",
        "implicitMods",
        "craftedMods",
        "enchantMods",
        "runeMods",
        "augmentMods",
    ):
        raw_mods = item.get(key)
        if not isinstance(raw_mods, list):
            continue
        for mod in raw_mods:
            cleaned = ""
            if isinstance(mod, str) and mod.strip():
                cleaned = _clean_mod_line(mod)
            elif isinstance(mod, dict):
                desc = mod.get("description") or mod.get("text")
                if isinstance(desc, str) and desc.strip():
                    cleaned = _clean_mod_line(desc)
            if cleaned and cleaned not in seen_mod_lines:
                seen_mod_lines.add(cleaned)
                mod_lines.append(cleaned)

    if is_waystone and tier <= 0:
        return None

    bricks, parsed_vals = detect_mods_and_bricks(mod_lines, max_res_brick_max=max_res_brick_max)

    x_val = stash.get("x")
    y_val = stash.get("y")
    x = int(x_val) if isinstance(x_val, int) and not isinstance(x_val, bool) else None
    y = int(y_val) if isinstance(y_val, int) and not isinstance(y_val, bool) else None
    stash_name = str(stash.get("name")) if stash.get("name") is not None else None
    raw_mod_count = item.get("modifier_count")
    modifier_count: int | None = None
    if (
        isinstance(raw_mod_count, int)
        and not isinstance(raw_mod_count, bool)
        and raw_mod_count >= 0
    ):
        modifier_count = raw_mod_count
    elif isinstance(raw_mod_count, float) and raw_mod_count.is_integer() and raw_mod_count >= 0:
        modifier_count = int(raw_mod_count)
    elif isinstance(raw_mod_count, str) and raw_mod_count.strip().isdigit():
        modifier_count = int(raw_mod_count.strip())

    return WaystoneItem(
        name=full_name or f"Waystone (Tier {tier})",
        base_type=base_type or f"Waystone (Tier {tier})",
        tier=tier,
        corrupted=_coerce_bool(item.get("corrupted", False)),
        revives=revives,
        stats=WaystoneStats(**stats_dict),
        explicit_mods=mod_lines,
        brick_mods=bricks,
        parsed_mod_values=parsed_vals,
        x=x,
        y=y,
        stash_name=stash_name,
        item_id=str(item.get("id") or entry.get("id") or "") or None,
        rarity=_normalize_rarity(item.get("rarity")) if item.get("rarity") is not None else "rare",
        modifier_count=modifier_count,
    )
