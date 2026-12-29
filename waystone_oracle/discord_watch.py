"""Surveillance en lecture seule des offres T15 « WTS » sur un canal Discord.

Le module n'utilise que l'API REST Discord avec un **token de bot**
(``Authorization: Bot <token>``), jamais un token utilisateur / self-bot.
Les tests injectent ``http_get`` : aucune requête réseau n'est nécessaire.

Contenu principal :
- :func:`parse_channel_id` : extraction de l'ID de canal depuis une URL ou un ID brut.
- :func:`parse_discord_deals` : extraction des offres T15 (maps / divine) d'un message.
- :class:`DiscordFilter`, :func:`filter_deal`, :func:`filter_deals`, :func:`best_deal`.
- :class:`DiscordChannelWatcher` : polling REST, état persistant atomique, notifications.
"""

from __future__ import annotations

import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

DEFAULT_CHANNEL_URL = "https://discord.com/channels/645607528297922560/1491928227063529542"
DISCORD_API_BASE = "https://discord.com/api/v10"
MAX_RETRY_AFTER = 300.0
_PAGE_LIMIT = 50
_MAX_FETCH_PAGES = 10


# ---------------------------------------------------------------------------
# Erreurs / utilitaires canal
# ---------------------------------------------------------------------------


class DiscordWatchError(RuntimeError):
    """Erreur de surveillance Discord (message toujours expurgé du token)."""


class DiscordRateLimited(DiscordWatchError):
    """Réponse HTTP 429 avec délai ``retry_after`` en secondes."""

    def __init__(self, retry_after: float) -> None:
        self.retry_after = max(float(retry_after), 0.0)
        super().__init__(f"Limite de débit Discord (429), réessai dans {self.retry_after:g}s")


_CHANNEL_URL_RE = re.compile(
    r"^https?://(?:[A-Za-z0-9-]+\.)*discord(?:app)?\.com/channels/(\d+)/(\d+)/?(?:[?#].*)?$",
    re.IGNORECASE,
)
_DIGITS_RE = re.compile(r"^\d+$")


def parse_channel_id(url_or_id: str) -> str:
    """Renvoie l'ID du canal Discord depuis une URL ``/channels/<guild>/<channel>`` ou un ID brut.

    Lève :class:`ValueError` si l'entrée n'est ni une URL de canal Discord valide ni un ID numérique.
    """
    if url_or_id is None:
        raise ValueError("URL ou ID de canal Discord invalide.")
    text = str(url_or_id).strip()
    if not text:
        raise ValueError("URL ou ID de canal Discord invalide.")
    if _DIGITS_RE.match(text):
        if int(text) <= 0:
            raise ValueError("ID de canal Discord invalide.")
        return text
    match = _CHANNEL_URL_RE.match(text)
    if match:
        guild = match.group(1)
        channel = match.group(2)
        if int(guild) <= 0 or int(channel) <= 0:
            raise ValueError("URL de canal Discord invalide.")
        return channel
    raise ValueError(f"URL ou ID de canal Discord invalide : {text[:100]!r}")


# ---------------------------------------------------------------------------
# Modèles
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DiscordDeal:
    message_id: str
    channel_id: str
    author: str
    content: str
    maps: int | float
    divine: float
    maps_per_divine: float
    stock: int | None = None
    sold: bool = False
    non_corrupted: bool = False
    mirrored: bool = False
    tags: list[str] = field(default_factory=list)
    line: str = ""
    timestamp: str = ""


@dataclass(frozen=True)
class DiscordFilter:
    min_maps_per_divine: float = 15.0
    include_sold: bool = False
    require_non_corrupted: bool = False
    exclude_mirrored: bool = False


def filter_deal(
    deal: DiscordDeal,
    flt: DiscordFilter | None = None,
    **overrides: Any,
) -> bool:
    """Applique ``flt`` (et d'éventuelles surcharges de champs) à une offre."""
    base = flt if flt is not None else DiscordFilter()
    if overrides:
        base = replace(base, **overrides)
    if deal.maps_per_divine < base.min_maps_per_divine:
        return False
    if deal.sold and not base.include_sold:
        return False
    if base.require_non_corrupted and not deal.non_corrupted:
        return False
    if base.exclude_mirrored and deal.mirrored:
        return False
    return True


def filter_deals(
    deals: list[DiscordDeal],
    flt: DiscordFilter | None = None,
    **overrides: Any,
) -> list[DiscordDeal]:
    return [deal for deal in deals if filter_deal(deal, flt, **overrides)]


def best_deal(deals: list[DiscordDeal]) -> DiscordDeal | None:
    """Meilleure offre (plus grand nombre de maps par divine), ou ``None``."""
    if not deals:
        return None
    return max(deals, key=lambda deal: deal.maps_per_divine)


# ---------------------------------------------------------------------------
# Normalisation du contenu Discord
# ---------------------------------------------------------------------------

_CUSTOM_EMOJI_RE = re.compile(r"<(?P<animated>a)?:(?P<name>[A-Za-z0-9_~]+):(?P<id>\d+)>")
_COLON_EMOJI_RE = re.compile(
    r":(?P<name>[A-Za-z][A-Za-z0-9_+\-]{1,31}):(?P<id>\d{5,})?"
)
_MENTION_RE = re.compile(r"<[@#][!&]?\d+>|<t:\d+(?::[A-Za-z])?>")
_DIVINE_EMOJI_NAME_RE = re.compile(r"div|devine|d2", re.IGNORECASE)
_ZERO_WIDTH_CHARS = "\u200b\u200c\u200d\ufeff\ufe0e\ufe0f"
_SPACE_CHARS = "\u00a0\u202f\u2009\u2007"


def _is_divine_emoji_name(name: str) -> bool:
    return bool(_DIVINE_EMOJI_NAME_RE.search(name))


def _append_masked(out: list[str], mask: list[bool], text: str, struck: bool) -> None:
    for ch in text:
        for lowered in ch.lower():
            out.append(lowered)
            mask.append(struck)


def _normalize_commas_with_mask(text: str, mask: list[bool]) -> tuple[str, list[bool]]:
    out_chars: list[str] = []
    out_mask: list[bool] = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch == "," and i > 0 and text[i - 1].isdigit():
            j = i + 1
            while j < n and text[j].isdigit():
                j += 1
            digits = j - (i + 1)
            next_is_digit = j < n and text[j].isdigit()
            if digits == 1 or (digits == 2 and not next_is_digit):
                # Virgule décimale française : 1,5 -> 1.5
                out_chars.append(".")
                out_mask.append(mask[i])
                i += 1
                continue
            if digits == 3 and not next_is_digit:
                # Séparateur de milliers : 1,000 -> 1000
                i += 1
                continue
        out_chars.append(ch)
        out_mask.append(mask[i])
        i += 1
    return "".join(out_chars), out_mask


def _normalize_line(raw: str, *, struck: bool = False) -> tuple[str, list[bool], bool]:
    """Normalise une ligne et conserve un masque des caractères barrés (``~~``).

    ``struck`` permet de propager un barré ouvert sur une ligne précédente ; la
    valeur de retour indique si le barré est encore ouvert à la fin de la ligne.
    """
    out: list[str] = []
    mask: list[bool] = []
    i = 0
    n = len(raw)
    while i < n:
        if raw.startswith("~~", i):
            struck = not struck
            i += 2
            continue
        if raw.startswith("**", i) or raw.startswith("__", i) or raw.startswith("||", i):
            i += 2
            continue
        ch = raw[i]
        if ch in "*`":
            i += 1
            continue
        if ch == "<":
            mention = _MENTION_RE.match(raw, i)
            if mention:
                _append_masked(out, mask, " ", struck)
                i = mention.end()
                continue
            match = _CUSTOM_EMOJI_RE.match(raw, i)
            if match:
                replacement = " divine " if _is_divine_emoji_name(match.group("name")) else " "
                _append_masked(out, mask, replacement, struck)
                i = match.end()
                continue
        if ch == ":":
            match = _COLON_EMOJI_RE.match(raw, i)
            if match:
                name = match.group("name")
                replacement = " divine " if _is_divine_emoji_name(name) else f" {name} "
                _append_masked(out, mask, replacement, struck)
                i = match.end()
                continue
        if ch in _SPACE_CHARS:
            ch = " "
        if ch in _ZERO_WIDTH_CHARS:
            i += 1
            continue
        _append_masked(out, mask, ch, struck)
        i += 1
    text = "".join(out)
    normalized, normalized_mask = _normalize_commas_with_mask(text, mask)
    return normalized, normalized_mask, struck


# Pré-canonicalisation des formes de comptage (appliquée avant la normalisation
# markdown pour que le masque des barrés reste aligné avec le texte normalisé).
_CANON_NUM = r"\d+(?:[.,]\d+)?"
_LOT_RE = re.compile(
    rf"\blot\s+(?:de\s+)?({_CANON_NUM})(?:\s*(?:maps?|waystones?))?", re.IGNORECASE
)
_QTY_COUNT_RE = re.compile(
    rf"\b(?:qty|quantity)\s*[:=]?\s*({_CANON_NUM})(?:\s*(?:maps?|waystones?))?",
    re.IGNORECASE,
)
_PCS_RE = re.compile(rf"({_CANON_NUM})\s*(?:pcs|pieces?)\b", re.IGNORECASE)
_X_PREFIX_RE = re.compile(r"(?<![a-z0-9])x\s*(?=\d)", re.IGNORECASE)
_X_SUFFIX_RE = re.compile(rf"({_CANON_NUM})\s*x(?![a-z0-9])", re.IGNORECASE)


def _canonicalize_offer_line(raw_line: str) -> str:
    text = _X_PREFIX_RE.sub(" ", raw_line)
    text = _X_SUFFIX_RE.sub(r"\1", text)
    text = _LOT_RE.sub(r"\1 maps", text)
    text = _QTY_COUNT_RE.sub(r"\1 maps", text)
    text = _PCS_RE.sub(r"\1 maps", text)
    return text


# ---------------------------------------------------------------------------
# Détection WTS / palier T15 / drapeaux
# ---------------------------------------------------------------------------

_WTS_RE = re.compile(
    r"(?:\bwts\b|\bs\s*[>\[]|\bwant(?:s|ing)?\s+to\s+sell\b|\bselling\b|\bsell(?:s|ing)?\b"
    r"|\bfor\s+sale\b|\bvente\b|\bvends?\b|\bà\s+vendre\b|\bvendre\b)"
)
_STRONG_TIER_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?<![a-z0-9])t[\s\-]*(\d{1,2})(?!\d)"),
    re.compile(r"\b(?:tier|lvl|level)\s*[:\-]?\s*(\d{1,2})(?!\d)"),
    re.compile(r"\brandom\s*[:\-]?\s*(\d{1,2})(?!\d)"),
    re.compile(r"(?<![\d.])(\d{1,2})\s*random\b"),
)
_WEAK_TIER_RE = re.compile(
    r"(?<![\d.])(\d{1,2})\s+(?:non[\s\-]*(?:corrupt\w*|corrompu\w*)|waystones?\b|maps?\b)"
)
_SOLD_RE = re.compile(
    r"\b(?:sold(?:\s+out)?|all\s+sold|closed|done|trade\s+complete(?:d)?|out\s+of\s+stock"
    r"|plus\s+de\s+stock|vendu(?:e|s|es)?)\b"
)
_STOCK_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bstock\s*[:=]*\s*(\d+)\b"),
    re.compile(r"(?<![\d.a-z])(\d+)\s+(?:in\s+)?stock\b"),
    re.compile(r"\bhave\s+(\d+)\b(?!\s*(?:div|divines?|d\b))"),
    re.compile(r"\bremaining\s*[:=]*\s*(\d+)\b"),
    re.compile(r"(?<![\d.a-z])(\d+)\s+(?:available|left)\b"),
)
_IGN_RE = re.compile(
    r"\b(?:ign|whisper|pm|contact)\s*[:=]?\s*(@?[a-z0-9_][a-z0-9_.\-]{0,31})"
)
_NON_CORRUPTED_RE = re.compile(
    r"\b(?:non[\s\-_]*(?:corrupt(?:ed|s)?|corrompu(?:e|s|es)?|corr)\b"
    r"|uncorrupt(?:ed)?\b|not\s+corrupt(?:ed)?\b|nc\b|clean\b)"
)
_NON_MIRRORED_RE = re.compile(
    r"\b(?:non[\s\-_]*mirror(?:ed|s)?|not\s+mirror(?:ed|s)?|unmirrored"
    r"|non[\s\-_]*mirroir|non[\s\-_]*miroir)\b"
)
_MIRROR_WORD_RE = re.compile(r"\b(?:mirrored|mirroir|miroir)\b")
_NEG_PREFIX_RE = re.compile(r"(?:\bnon|\bnot|\bun)\s*[-]?\s*$")
_SOFTCORE_RE = re.compile(r"\bsoft[\s\-]?core\b")
_HARDCORE_RE = re.compile(r"\bhard[\s\-]?core\b")
_LEAGUE_RE = re.compile(r"\bleague\s*[:=]?\s*([a-z0-9][a-z0-9_\-]{1,24})")
_EIGHT_MOD_RE = re.compile(r"\b8\s*[-]?\s*mods?\b")
_DIVINE_CONTEXT_RE = re.compile(
    r"\b(?:divines?|divs?|divine\d+|div\d+|d2|d)\b|(?<![\d.a-z])\d+(?:\.\d+)?\s*d\b"
)
_OTHER_CURRENCY_RE = re.compile(
    r"\b(?:exalt(?:ed|s)?|ex|chaos(?:\s+orbs?)?|alch(?:emy|s)?|regals?|vaals?"
    r"|augments?|transmutes?|alterations?|scours?|chances?|annuls?|fracturing"
    r"|mirrors?\s+of\s+kalandra)\b"
)
_MAPS_CONTEXT_RE = re.compile(
    r"\b(?:maps?|waystones?|mps|ws)\b|(?<![\d.a-z])\d+(?:\.\d+)?\s*(?:m|w)\b"
)
_LINE_CONTINUATION_RE = re.compile(r"^(?:==|=>|->|=)\s*\S")
_LINE_TRAILING_SEP_RE = re.compile(r"(?:==|=>|->|=)\s*$")


def _strong_tier_markers(text: str) -> list[tuple[int, int, int]]:
    markers: set[tuple[int, int, int]] = set()
    for rx in _STRONG_TIER_RES:
        for match in rx.finditer(text):
            value = int(match.group(1))
            if 1 <= value <= 20:
                markers.add((match.start(), match.end(), value))
    return sorted(markers)


def _strong_tiers(text: str) -> set[int]:
    return {value for _start, _end, value in _strong_tier_markers(text)}


def _weak_tier_matches(text: str) -> list[tuple[int, int, int]]:
    matches: list[tuple[int, int, int]] = []
    for match in _WEAK_TIER_RE.finditer(text):
        value = int(match.group(1))
        if 1 <= value <= 16:
            matches.append((match.start(), match.end(), value))
    return matches


def _mentions_t15(text: str) -> bool:
    strong = _strong_tiers(text)
    if strong:
        return 15 in strong
    return 15 in {value for _start, _end, value in _weak_tier_matches(text)}


def _detect_mirrored(text: str) -> tuple[bool, bool]:
    """Renvoie ``(mirrored, non_mirrored_explicit)`` sans confondre ``non-mirrored``."""
    non_mirrored = bool(_NON_MIRRORED_RE.search(text))
    for match in _MIRROR_WORD_RE.finditer(text):
        prefix = text[max(0, match.start() - 14):match.start()]
        if _NEG_PREFIX_RE.search(prefix):
            non_mirrored = True
            continue
        return True, non_mirrored
    return False, non_mirrored


def _detect_stock(text: str) -> int | None:
    candidates: list[tuple[int, int]] = []
    for rx in _STOCK_PATTERNS:
        for match in rx.finditer(text):
            try:
                value = int(match.group(1))
            except (TypeError, ValueError):
                continue
            candidates.append((match.start(1), value))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    return candidates[0][1]


# ---------------------------------------------------------------------------
# Extraction des offres (quantité de maps / prix en divines)
# ---------------------------------------------------------------------------

_NUM = r"\d+(?:\.\d+)?"
_MAPS_UNIT = r"(?:maps?|waystones?|mps|ws|m|w)\b"
_DIV_UNIT = r"(?:(?:divines?|divs?)(?:\s+orbs?)?\b|d\b)"
_SEP = r"(?:==|=>|->|=|:|-|/|@|\bfor\b|\bpour\b|\bper\b|\bat\b|\bà\b|\bles\b|\bcontre\b)"
_SEP_BARE = r"(?:==|=>|->|=|\bfor\b|\bpour\b|\bat\b)"
_LB = r"(?<![\d.a-z])"
_NO_UNIT_AFTER = rf"(?![\d.a-z])(?!\s*(?:{_DIV_UNIT}|{_MAPS_UNIT}))"

# (priorité, regex, nécessite un contexte divin ailleurs dans le message/ligne)
_OFFER_PATTERNS: tuple[tuple[int, re.Pattern[str], bool], ...] = (
    # 3 divine = 60 maps  /  1d = 15 maps  /  1 div per 20 maps
    (
        0,
        re.compile(
            rf"{_LB}(?P<price>{_NUM})\s*{_DIV_UNIT}\s*{_SEP}\s*(?P<qty>{_NUM})\s*{_MAPS_UNIT}"
        ),
        False,
    ),
    # 20 maps = 1 divine  /  20 maps for 1 div  /  20 maps @ 1 div
    (
        0,
        re.compile(
            rf"{_LB}(?P<qty>{_NUM})\s*{_MAPS_UNIT}\s*{_SEP}\s*(?P<price>{_NUM})\s*{_DIV_UNIT}"
        ),
        False,
    ),
    # 1 divine = 15  (quantité implicite en maps)
    (
        1,
        re.compile(
            rf"{_LB}(?P<price>{_NUM})\s*{_DIV_UNIT}\s*{_SEP}\s*(?P<qty>{_NUM}){_NO_UNIT_AFTER}"
        ),
        False,
    ),
    # 20 maps = 1  (prix sans unité, divine indiqué ailleurs)
    (
        1,
        re.compile(
            rf"{_LB}(?P<qty>{_NUM})\s*{_MAPS_UNIT}\s*{_SEP}\s*(?P<price>{_NUM}){_NO_UNIT_AFTER}"
        ),
        True,
    ),
    # 60 = 4 divine  (les deux sans unité maps, divine après le prix)
    (
        2,
        re.compile(rf"{_LB}(?P<qty>{_NUM})\s*{_SEP_BARE}\s*(?P<price>{_NUM})\s*{_DIV_UNIT}"),
        False,
    ),
    # 3 = 60 maps  (prix avant, maps après)
    (
        2,
        re.compile(rf"{_LB}(?P<price>{_NUM})\s*{_SEP_BARE}\s*(?P<qty>{_NUM})\s*{_MAPS_UNIT}"),
        True,
    ),
    # 60 = 4  /  40 = 2  (aucune unité, divine indiqué ailleurs)
    (
        3,
        re.compile(rf"{_LB}(?P<qty>{_NUM})\s*{_SEP_BARE}\s*(?P<price>{_NUM}){_NO_UNIT_AFTER}"),
        True,
    ),
)

# 20 maps/div  /  20m/divine  /  20 maps per div
_IMPLIED_PER_DIV_RE = re.compile(
    rf"{_LB}(?P<qty>{_NUM})\s*{_MAPS_UNIT}\s*(?:/|@|\bper\b|\bpour\b|\bles\b)\s*{_DIV_UNIT}"
)
# ratio 1:20  /  ratio 20:1  /  ratio 20/1
_RATIO_RE = re.compile(
    rf"\bratio\s*[:=]?\s*(?P<a>{_NUM})\s*[:/]\s*(?P<b>{_NUM})"
)
# 1:20  /  20:1 (uniquement sur une ligne d'offre avec contexte divin/maps)
_BARE_COLON_RATIO_RE = re.compile(
    rf"(?<![\d:a-z])(?P<a>{_NUM})\s*:\s*(?P<b>{_NUM})(?![\d:a-z])"
)
_TIME_PREFIX_RE = re.compile(
    r"(?:\bat|\bposted|\btime|\bsince|\breset|\buntil|\bvers|\bà)\s*$"
)
_TIME_SUFFIX_RE = re.compile(r"\s*(?:am|pm|utc|cet|est|gmt)\b")


def _ratio_pair_to_offer(a: float, b: float) -> tuple[float, float]:
    """Convertit une paire de ratio (a:b) en ``(maps, divine)`` : le plus grand est les maps."""
    if a >= b:
        return a, b
    return b, a


def _extract_offers(
    line: str,
    *,
    divine_context: bool,
    allow_bare: bool,
    maps_context: bool,
) -> list[tuple[int, int, float, float]]:
    """Extrait les offres (start, end, maps, divine) d'une ligne normalisée."""
    candidates: list[tuple[int, int, int, int, float, float]] = []
    bare_ok = divine_context and allow_bare
    for priority, rx, needs_context in _OFFER_PATTERNS:
        if needs_context and not bare_ok:
            continue
        for match in rx.finditer(line):
            try:
                qty = float(match.group("qty"))
                price = float(match.group("price"))
            except (TypeError, ValueError):
                continue
            candidates.append((match.start(), priority, -match.end(), match.end(), qty, price))

    if allow_bare:
        for match in _IMPLIED_PER_DIV_RE.finditer(line):
            try:
                qty = float(match.group("qty"))
            except (TypeError, ValueError):
                continue
            candidates.append((match.start(), 1, -match.end(), match.end(), qty, 1.0))
        for match in _RATIO_RE.finditer(line):
            try:
                a = float(match.group("a"))
                b = float(match.group("b"))
            except (TypeError, ValueError):
                continue
            maps, divine = _ratio_pair_to_offer(a, b)
            candidates.append((match.start(), 2, -match.end(), match.end(), maps, divine))

    candidates.sort()
    selected: list[tuple[int, int, float, float]] = []
    last_end = -1
    for start, _priority, _neg_end, end, qty, price in candidates:
        if start < last_end:
            continue
        selected.append((start, end, qty, price))
        last_end = end

    if not selected and allow_bare and (divine_context or maps_context):
        colon_candidates: list[tuple[int, int, int, float, float]] = []
        for match in _BARE_COLON_RATIO_RE.finditer(line):
            prefix = line[max(0, match.start() - 16):match.start()]
            if _TIME_PREFIX_RE.search(prefix):
                continue
            if _TIME_SUFFIX_RE.match(line[match.end():]):
                continue
            try:
                a = float(match.group("a"))
                b = float(match.group("b"))
            except (TypeError, ValueError):
                continue
            maps, divine = _ratio_pair_to_offer(a, b)
            colon_candidates.append((match.start(), match.end(), -match.end(), maps, divine))
        colon_candidates.sort()
        colon_last_end = -1
        for start, end, _neg_end, maps, divine in colon_candidates:
            if start < colon_last_end:
                continue
            selected.append((start, end, maps, divine))
            colon_last_end = end
    return selected


def _clean_maps(value: float) -> int | float:
    if float(value).is_integer():
        return int(value)
    return round(float(value), 4)


def _author_from_message(message: dict[str, Any]) -> str:
    raw = message.get("author")
    if isinstance(raw, str):
        return raw
    if isinstance(raw, dict):
        for key in ("global_name", "username", "name"):
            value = raw.get(key)
            if value:
                return str(value)
    return ""


def _message_content(message: dict[str, Any]) -> str:
    parts: list[str] = []
    content = message.get("content")
    if content:
        parts.append(content if isinstance(content, str) else str(content))
    embeds = message.get("embeds")
    if isinstance(embeds, list):
        for embed in embeds:
            if not isinstance(embed, dict):
                continue
            for key in ("title", "description"):
                value = embed.get(key)
                if value:
                    parts.append(str(value))
            fields = embed.get("fields")
            if isinstance(fields, list):
                for item in fields:
                    if not isinstance(item, dict):
                        continue
                    name = item.get("name")
                    value = item.get("value")
                    if name or value:
                        parts.append(f"{name or ''} {value or ''}".strip())
            footer = embed.get("footer")
            if isinstance(footer, dict) and footer.get("text"):
                parts.append(str(footer["text"]))
            embed_author = embed.get("author")
            if isinstance(embed_author, dict) and embed_author.get("name"):
                parts.append(str(embed_author["name"]))
    return "\n".join(parts)


def _logical_lines(
    raw_lines: list[str], normalized_lines: list[str], masks: list[list[bool]]
) -> list[tuple[str, list[bool], str]]:
    """Fusionne les offres coupées sur deux lignes (``20 maps`` / ``= 1 div``)."""
    logical: list[tuple[str, list[bool], str]] = []
    count = len(normalized_lines)
    i = 0
    while i < count:
        norm = normalized_lines[i]
        mask = list(masks[i])
        raw = raw_lines[i]
        j = i
        while j + 1 < count:
            next_norm = normalized_lines[j + 1]
            next_stripped = next_norm.strip()
            if not next_stripped:
                break
            join = False
            if _LINE_CONTINUATION_RE.match(next_stripped) and re.search(r"\d", norm):
                join = True
            elif _LINE_TRAILING_SEP_RE.search(norm.rstrip()) and re.search(r"\d", next_stripped):
                join = True
            if not join:
                break
            norm = norm + " " + next_norm
            mask = mask + [False] + list(masks[j + 1])
            raw = raw.rstrip() + " " + raw_lines[j + 1].strip()
            j += 1
        logical.append((norm, mask, raw.strip()))
        i = j + 1
    return logical


def _position_in_spans(position: int, spans: list[tuple[int, int]]) -> bool:
    for start, end in spans:
        if start <= position < end:
            return True
    return False


_TIER_CLUSTER_SEPARATOR_RE = re.compile(
    r"^[\s/,&+\-]*(?:(?:et|and|ou|or)[\s/,&+\-]*)?$", re.IGNORECASE
)


def _tier_cluster_for_offer(
    text: str, markers: list[tuple[int, int, int]], offer_start: int
) -> set[int] | None:
    """Renvoie les paliers du groupe de mentions le plus proche d'une offre."""
    if not markers:
        return None
    preceding = [index for index, (start, _end, _value) in enumerate(markers) if start < offer_start]
    if preceding:
        index = preceding[-1]
        cluster = {markers[index][2]}
        while index > 0:
            prev_start, prev_end, prev_value = markers[index - 1]
            cur_start = markers[index][0]
            if not _TIER_CLUSTER_SEPARATOR_RE.match(text[prev_end:cur_start]):
                break
            cluster.add(prev_value)
            index -= 1
        return cluster
    following = [index for index, (start, _end, _value) in enumerate(markers) if start >= offer_start]
    if not following:
        return None
    index = following[0]
    cluster = {markers[index][2]}
    while index + 1 < len(markers):
        cur_end = markers[index][1]
        next_start, _next_end, next_value = markers[index + 1]
        if not _TIER_CLUSTER_SEPARATOR_RE.match(text[cur_end:next_start]):
            break
        cluster.add(next_value)
        index += 1
    return cluster


# ---------------------------------------------------------------------------
# Parsing d'un message Discord
# ---------------------------------------------------------------------------


def parse_discord_deals(
    message: dict[str, Any] | str,
    *,
    message_id: str = "",
    author: str = "",
    channel_id: str = "",
    timestamp: str = "",
) -> list[DiscordDeal]:
    """Analyse un message Discord (dict API ou texte brut) et renvoie ses offres T15 WTS.

    Les messages WTB-only, les paliers autres que T15 (ex. T16-only), les offres en
    autre monnaie (exalted/chaos/...) et les offres incohérentes (prix <= 0,
    quantité > 10000, prix > 1000) sont ignorés. Pour un message listant plusieurs
    paliers, chaque ligne d'offre est associée au palier de sa ligne ou du dernier
    en-tête de palier vu ; à défaut, le palier global du message s'applique.
    """
    if isinstance(message, str):
        raw_content = message
        msg_id = str(message_id or "")
        msg_author = str(author or "")
        msg_timestamp = str(timestamp or "")
    elif isinstance(message, dict):
        raw_content = _message_content(message)
        msg_id = str(message_id or message.get("id") or "")
        msg_author = str(author or _author_from_message(message) or "")
        msg_timestamp = str(timestamp or message.get("timestamp") or "")
    else:
        raise TypeError("message doit être un dict ou une str")

    if not raw_content.strip():
        return []

    raw_lines = raw_content.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    normalized_lines: list[str] = []
    masks: list[list[bool]] = []
    struck_state = False
    for raw_line in raw_lines:
        canonical_raw = _canonicalize_offer_line(raw_line)
        normalized, mask, struck_state = _normalize_line(canonical_raw, struck=struck_state)
        normalized_lines.append(normalized)
        masks.append(mask)

    full_text = "\n".join(normalized_lines)
    if not full_text.strip():
        return []
    if not _WTS_RE.search(full_text):
        return []
    if not _mentions_t15(full_text):
        return []

    message_has_divine = bool(_DIVINE_CONTEXT_RE.search(full_text))
    non_corrupted = bool(_NON_CORRUPTED_RE.search(full_text))
    mirrored, non_mirrored = _detect_mirrored(full_text)
    softcore = bool(_SOFTCORE_RE.search(full_text))
    hardcore = bool(_HARDCORE_RE.search(full_text))
    eight_mod = bool(_EIGHT_MOD_RE.search(full_text))
    league_match = _LEAGUE_RE.search(full_text)
    league = league_match.group(1).rstrip(".-") if league_match else ""
    message_sold = bool(_SOLD_RE.search(full_text))
    message_stock = _detect_stock(full_text)

    ign = ""
    ign_match = _IGN_RE.search(full_text)
    if ign_match:
        ign = ign_match.group(1).rstrip(".-")
        if ign == "@":
            ign = ""

    if msg_author:
        deal_author = msg_author
    elif ign:
        deal_author = ign
    else:
        deal_author = ""

    message_strong = _strong_tiers(full_text)
    if message_strong:
        fallback_tiers = message_strong
    else:
        fallback_tiers = {value for _start, _end, value in _weak_tier_matches(full_text)}

    deals: list[DiscordDeal] = []
    seen_offer_keys: set[tuple[float, float]] = set()
    context_tiers: set[int] = set()

    for norm, mask, display_line in _logical_lines(raw_lines, normalized_lines, masks):
        if not norm.strip():
            continue
        line_has_other_currency = bool(_OTHER_CURRENCY_RE.search(norm))
        allow_bare = not line_has_other_currency
        line_divine = message_has_divine or bool(_DIVINE_CONTEXT_RE.search(norm))
        maps_context = bool(_MAPS_CONTEXT_RE.search(norm))
        offers = _extract_offers(
            norm,
            divine_context=line_divine,
            allow_bare=allow_bare,
            maps_context=maps_context,
        )

        offer_spans = [(start, end) for start, end, _qty, _price in offers]
        line_strong_markers = _strong_tier_markers(norm)
        if line_strong_markers:
            tier_markers = line_strong_markers
            line_tiers = {value for _s, _e, value in tier_markers}
        else:
            tier_markers = [
                (start, end, value)
                for start, end, value in _weak_tier_matches(norm)
                if not _position_in_spans(start, offer_spans)
            ]
            line_tiers = {value for _s, _e, value in tier_markers}

        if line_tiers:
            context_tiers = set(line_tiers)
            default_qualifies = 15 in line_tiers
        elif context_tiers:
            default_qualifies = 15 in context_tiers
        else:
            default_qualifies = 15 in fallback_tiers

        if not offers:
            continue

        line_stock = _detect_stock(norm)
        if line_stock is None:
            line_stock = message_stock

        for start, end, qty, price in offers:
            if tier_markers:
                cluster = _tier_cluster_for_offer(norm, tier_markers, start)
                offer_qualifies = default_qualifies if cluster is None else (15 in cluster)
            else:
                offer_qualifies = default_qualifies
            if not offer_qualifies:
                continue
            if qty <= 0 or price <= 0:
                continue
            if qty > 10000 or price > 1000:
                continue
            offer_key = (round(qty, 4), round(price, 4))
            if offer_key in seen_offer_keys:
                continue
            seen_offer_keys.add(offer_key)

            struck_offer = any(mask[start:end]) if start < len(mask) else False
            sold = message_sold or struck_offer or line_stock == 0

            deal_tags: list[str] = []
            if softcore:
                deal_tags.append("softcore")
            if hardcore:
                deal_tags.append("hardcore")
            if league:
                deal_tags.append(f"league={league}")
            if non_corrupted:
                deal_tags.append("clean")
                deal_tags.append("non-corrompu")
            if mirrored:
                deal_tags.append("miroir")
            elif non_mirrored:
                deal_tags.append("non-miroir")
            if eight_mod:
                deal_tags.append("8mod")
                deal_tags.append("8mods")
            if line_stock is not None:
                deal_tags.append(f"stock={line_stock}")
            if sold:
                deal_tags.append("sold")
            if ign:
                deal_tags.append(f"ign={ign}")

            deals.append(
                DiscordDeal(
                    message_id=msg_id,
                    channel_id=str(channel_id or ""),
                    author=deal_author,
                    content=raw_content,
                    maps=_clean_maps(qty),
                    divine=float(price),
                    maps_per_divine=round(qty / price, 4),
                    stock=line_stock,
                    sold=sold,
                    non_corrupted=non_corrupted,
                    mirrored=mirrored,
                    tags=deal_tags,
                    line=display_line,
                    timestamp=msg_timestamp,
                )
            )
    return deals


# ---------------------------------------------------------------------------
# Mise en forme des notifications
# ---------------------------------------------------------------------------


def _trim_number(value: float | int, decimals: int = 2) -> str:
    rounded = round(float(value), decimals)
    if rounded.is_integer():
        return str(int(rounded))
    return f"{rounded:.{decimals}f}".rstrip("0").rstrip(".")


def format_maps_per_divine(value: float) -> str:
    """Formate un ratio, par ex. ``20`` -> ``"20 maps/div"``."""
    return f"{_trim_number(value, 2)} maps/div"


def _format_ratio(value: float) -> str:
    rounded = round(float(value), 2)
    if abs(rounded - round(rounded)) < 1e-9:
        return f"{rounded:.1f}"
    return f"{rounded:.2f}".rstrip("0").rstrip(".")


def _snippet(text: str, max_len: int = 160) -> str:
    compact = " ".join(str(text or "").split())
    if len(compact) <= max_len:
        return compact
    return compact[: max_len - 1].rstrip() + "…"


def format_deal_notification(deal: DiscordDeal) -> tuple[str, list[str]]:
    """Renvoie ``(titre, lignes)`` d'une notification française pour une offre."""
    ratio_title = _trim_number(deal.maps_per_divine, 2)
    title = f"Deal Discord T15 — {ratio_title} maps pour 1 divine"

    lines: list[str] = [
        f"Ratio : {_format_ratio(deal.maps_per_divine)} maps/div",
        f"Offre : {_trim_number(deal.maps)} maps pour {_trim_number(deal.divine)} divine",
        f"Stock : {deal.stock}" if deal.stock is not None else "Stock : non précisé",
    ]

    flags: list[str] = []
    if deal.non_corrupted:
        flags.append("non-corrompu")
    if deal.mirrored:
        flags.append("miroir")
    if deal.sold:
        flags.append("vendu")
    lines.append("Attributs : " + (" · ".join(flags) if flags else "standard"))

    if deal.author:
        lines.append(f"Auteur : {deal.author}")
    ign = ""
    for tag in deal.tags:
        if tag.startswith("ign="):
            ign = tag[4:]
            break
    if ign:
        lines.append(f"IGN : {ign}")
    elif not deal.author:
        lines.append("Auteur : inconnu")

    source = deal.line or deal.content
    lines.append(f"Message : {_snippet(source)}")
    return title, lines


# ---------------------------------------------------------------------------
# Client HTTP par défaut (urllib, lecture seule)
# ---------------------------------------------------------------------------


def _urllib_http_get(
    url: str, headers: dict[str, str], *, timeout: float = 20.0
) -> tuple[int, dict[str, str], bytes]:
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            status = int(getattr(response, "status", 200))
            response_headers = {str(k): str(v) for k, v in response.headers.items()}
            return status, response_headers, response.read()
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read()
        except Exception:
            body = b""
        exception_headers = (
            {str(k): str(v) for k, v in exc.headers.items()} if exc.headers else {}
        )
        return int(exc.code), exception_headers, body


def _snowflake_int(value: Any) -> int | None:
    text = str(value or "")
    if not text.isdigit():
        return None
    try:
        number = int(text)
    except ValueError:
        return None
    return number if number > 0 else None


def _extract_retry_after(body_text: str, headers: dict[str, str]) -> float:
    try:
        payload = json.loads(body_text) if body_text.strip() else None
        if isinstance(payload, dict) and "retry_after" in payload:
            value = float(payload["retry_after"])
            if math.isfinite(value):
                return max(value, 0.0)
    except Exception:
        pass
    for key in ("retry-after", "x-ratelimit-reset-after"):
        raw = headers.get(key)
        if raw is None:
            continue
        try:
            value = float(str(raw).strip())
        except (TypeError, ValueError):
            continue
        if math.isfinite(value):
            return max(value, 0.0)
    return 5.0


# ---------------------------------------------------------------------------
# Watcher
# ---------------------------------------------------------------------------


class DiscordChannelWatcher:
    """Polling REST en lecture seule d'un canal Discord avec état persistant.

    Le token n'apparaît jamais dans les statuts, erreurs ou représentations.
    """

    def __init__(
        self,
        channel_url: str = DEFAULT_CHANNEL_URL,
        token: str = "",
        state_path: Path | str | None = None,
        poll_interval_sec: float = 15.0,
        deal_filter: DiscordFilter | None = None,
        http_get: Callable[[str, dict[str, str]], tuple[int, dict[str, str], bytes]] | None = None,
        on_deals: Callable[[list[DiscordDeal]], None] | None = None,
        on_status: Callable[[str], None] | None = None,
        clock: Callable[[], float] = time.time,
        *,
        api_base: str = DISCORD_API_BASE,
        http_timeout: float = 20.0,
    ) -> None:
        self._channel_id = parse_channel_id(channel_url)

        raw_token = str(token or "").strip()
        if raw_token.lower().startswith("bot "):
            raw_token = raw_token[4:].strip()
        if not raw_token:
            raise ValueError("Token Discord manquant.")
        if any(ch.isspace() for ch in raw_token):
            raise ValueError("Token Discord invalide.")
        self._token = raw_token

        self._api_base = str(api_base).rstrip("/")
        self.poll_interval_sec = max(float(poll_interval_sec), 0.01)
        self._deal_filter = deal_filter if deal_filter is not None else DiscordFilter()
        self._state_path: Path | None = (
            Path(state_path).expanduser() if state_path is not None else None
        )
        self._http_get = http_get or (
            lambda url, headers: _urllib_http_get(url, headers, timeout=http_timeout)
        )
        self._on_deals = on_deals
        self._on_status = on_status
        self._clock = clock

        self._last_message_id: str | None = None
        self._seen_ids: set[str] = set()
        self.last_poll_at: float | None = None

        self._poll_lock = threading.RLock()
        self._thread_lock = threading.Lock()
        self._stop_event: threading.Event | None = None
        self._thread: threading.Thread | None = None
        self._join_timeout = 0.5

        self._load_state()

    # -- propriétés ---------------------------------------------------------

    @property
    def channel_id(self) -> str:
        return self._channel_id

    @property
    def last_message_id(self) -> str | None:
        return self._last_message_id

    @property
    def is_running(self) -> bool:
        with self._thread_lock:
            return self._thread is not None and self._thread.is_alive()

    def __repr__(self) -> str:
        return (
            f"DiscordChannelWatcher(channel_id={self._channel_id!r}, token='***', "
            f"running={self.is_running})"
        )

    # -- sécurité / callbacks ----------------------------------------------

    def _redact(self, text: str) -> str:
        value = str(text)
        token = getattr(self, "_token", "")
        if token:
            value = value.replace(token, "***")
        value = value.replace("\r", " ").replace("\n", " ")
        return value[:300]

    def _emit_status(self, message: str) -> None:
        callback = self._on_status
        if callback is None:
            return
        safe = self._redact(message)
        try:
            callback(safe)
        except Exception:
            pass

    def _emit_deals(self, deals: list[DiscordDeal]) -> None:
        callback = self._on_deals
        if callback is None:
            return
        try:
            callback(list(deals))
        except Exception as exc:
            self._emit_status(
                f"Erreur du callback deals : {self._redact(str(exc)) or type(exc).__name__}"
            )

    # -- état persistant ----------------------------------------------------

    def _load_state(self) -> None:
        path = self._state_path
        if path is None or not path.exists():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(data, dict):
            return
        if str(data.get("channel_id") or "") != self._channel_id:
            # Changement de canal : on repart d'une base vierge.
            return
        last = data.get("last_message_id")
        if last is not None and _snowflake_int(last) is not None:
            self._last_message_id = str(last)

    def _persist_state(self) -> None:
        path = self._state_path
        if path is None:
            return
        payload = {"channel_id": self._channel_id, "last_message_id": self._last_message_id}
        tmp_path = path.with_name(path.name + ".tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp_path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False)
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    pass
            os.replace(tmp_path, path)
        except Exception as exc:
            try:
                tmp_path.unlink(missing_ok=True)
            except Exception:
                pass
            self._emit_status(
                f"Erreur d'enregistrement de l'état Discord : {self._redact(str(exc))}"
            )

    # -- HTTP ---------------------------------------------------------------

    def _fetch_messages(self, *, limit: int, after: str | None = None) -> list[dict[str, Any]]:
        url = f"{self._api_base}/channels/{self._channel_id}/messages?limit={int(limit)}"
        if after:
            url += f"&after={after}"
        headers = {
            "Authorization": f"Bot {self._token}",
            "Accept": "application/json",
            "User-Agent": "WaystoneOracle/1.0 (DiscordWatcher)",
        }
        try:
            status, response_headers, body = self._http_get(url, headers)
        except Exception as exc:
            detail = self._redact(str(exc)) or type(exc).__name__
            raise DiscordWatchError(
                f"Erreur réseau Discord ({type(exc).__name__}) : {detail}"
            ) from None

        try:
            status_int = int(status)
        except (TypeError, ValueError):
            status_int = 0

        headers_map: dict[str, str] = {}
        if isinstance(response_headers, dict):
            headers_map = {str(k).lower(): str(v) for k, v in response_headers.items()}

        if isinstance(body, (bytes, bytearray)):
            body_text = bytes(body).decode("utf-8", errors="replace")
        elif isinstance(body, str):
            body_text = body
        else:
            body_text = ""

        if status_int == 429:
            raise DiscordRateLimited(_extract_retry_after(body_text, headers_map))
        if status_int != 200:
            if status_int in (401, 403):
                raise DiscordWatchError(
                    f"HTTP {status_int} : token Discord invalide ou accès refusé."
                )
            if status_int == 404:
                raise DiscordWatchError("HTTP 404 : canal Discord introuvable.")
            if status_int == 0:
                raise DiscordWatchError("Réponse HTTP Discord invalide.")
            raise DiscordWatchError(f"Erreur HTTP Discord ({status_int}).")

        try:
            payload = json.loads(body_text) if body_text.strip() else None
        except Exception:
            raise DiscordWatchError("Réponse Discord illisible (JSON invalide).") from None
        if not isinstance(payload, list):
            raise DiscordWatchError("Réponse Discord invalide.")
        return [item for item in payload if isinstance(item, dict)]

    # -- polling ------------------------------------------------------------

    def _fetch_new_messages(self, base_last: str | None) -> list[tuple[int, dict[str, Any]]]:
        collected: dict[str, tuple[int, dict[str, Any]]] = {}
        fetch_after = base_last
        for _ in range(_MAX_FETCH_PAGES):
            batch = self._fetch_messages(limit=_PAGE_LIMIT, after=fetch_after)
            if not batch:
                break
            newest_int: int | None = None
            newest_id: str | None = None
            for message in batch:
                mid = str(message.get("id") or "")
                snow = _snowflake_int(mid)
                if snow is None:
                    continue
                if mid not in collected:
                    collected[mid] = (snow, message)
                if newest_int is None or snow > newest_int:
                    newest_int = snow
                    newest_id = mid
            if len(batch) < _PAGE_LIMIT:
                break
            if newest_int is None or newest_id is None:
                break
            if fetch_after is not None:
                after_int = _snowflake_int(fetch_after)
                if after_int is not None and newest_int <= after_int:
                    break
            fetch_after = newest_id
        return sorted(collected.values(), key=lambda item: item[0])

    def _poll(self, *, initial: bool | None = None) -> list[DiscordDeal]:
        with self._poll_lock:
            if initial is True or (initial is None and self._last_message_id is None):
                messages = self._fetch_messages(limit=1)
                newest_int: int | None = None
                newest_id: str | None = None
                for message in messages:
                    mid = str(message.get("id") or "")
                    snow = _snowflake_int(mid)
                    if snow is None:
                        continue
                    if newest_int is None or snow > newest_int:
                        newest_int = snow
                        newest_id = mid
                self._last_message_id = newest_id
                self._persist_state()
                self.last_poll_at = float(self._clock())
                if newest_id is not None:
                    self._emit_status(
                        f"Surveillance Discord active — historique ignoré (dernier message {newest_id})."
                    )
                else:
                    self._emit_status("Surveillance Discord active — aucun message dans le canal.")
                return []

            base_last = self._last_message_id
            base_last_int = _snowflake_int(base_last) if base_last is not None else None
            ordered = self._fetch_new_messages(base_last)
            emitted: list[DiscordDeal] = []
            changed = False
            current_last_int = base_last_int
            for snow, message in ordered:
                mid = str(message.get("id") or "")
                if current_last_int is not None and snow <= current_last_int:
                    continue
                if mid in self._seen_ids:
                    continue
                self._seen_ids.add(mid)
                deals = parse_discord_deals(message, channel_id=self._channel_id)
                matched = filter_deals(deals, self._deal_filter)
                self._last_message_id = mid
                current_last_int = snow
                changed = True
                if matched:
                    emitted.extend(matched)
                    self._emit_deals(matched)
            if changed:
                self._persist_state()
            self.last_poll_at = float(self._clock())
            return emitted

    def check_once(self, initial: bool | None = None) -> list[DiscordDeal]:
        """Effectue un polling synchrone et renvoie les offres correspondantes émises."""
        try:
            return self._poll(initial=initial)
        except DiscordRateLimited as exc:
            delay = min(max(exc.retry_after, 0.0), MAX_RETRY_AFTER)
            self._emit_status(f"Limite de débit Discord (429) — réessai dans {delay:g}s.")
            return []
        except DiscordWatchError as exc:
            self._emit_status(f"Erreur Discord : {self._redact(str(exc))}")
            return []
        except Exception as exc:
            self._emit_status(
                f"Erreur Discord : {self._redact(str(exc)) or type(exc).__name__}"
            )
            return []

    def test_latest(self, limit: int = 10) -> tuple[str, list[DiscordDeal]]:
        """Teste les derniers messages sans modifier l'état ni le baseline."""
        try:
            count = max(1, min(100, int(limit)))
        except (TypeError, ValueError):
            count = 10
        try:
            messages = self._fetch_messages(limit=count)
        except DiscordRateLimited as exc:
            delay = min(max(exc.retry_after, 0.0), MAX_RETRY_AFTER)
            return (f"Limite de débit Discord (429) — réessayez dans {delay:g}s.", [])
        except DiscordWatchError as exc:
            return (f"Erreur Discord : {self._redact(str(exc))}", [])
        except Exception as exc:
            return (f"Erreur Discord : {self._redact(str(exc)) or type(exc).__name__}", [])

        deals: list[DiscordDeal] = []
        for message in messages:
            parsed = parse_discord_deals(message, channel_id=self._channel_id)
            deals.extend(filter_deals(parsed, self._deal_filter))
        deals.sort(key=lambda deal: deal.maps_per_divine, reverse=True)

        if deals:
            plural = "" if len(messages) == 1 else "s"
            return (f"{len(deals)} deal(s) trouvé(s) sur {len(messages)} message{plural}", deals)
        return ("Aucun deal T15 correspondant", [])

    # -- thread de fond -----------------------------------------------------

    def start(self) -> None:
        """Démarre le polling en arrière-plan (idempotent)."""
        with self._thread_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            stop_event = threading.Event()
            thread = threading.Thread(
                target=self._run_loop,
                args=(stop_event,),
                name="DiscordChannelWatcher",
                daemon=True,
            )
            self._stop_event = stop_event
            self._thread = thread
            thread.start()

    def stop(self) -> None:
        """Arrête le polling en arrière-plan et attend le thread brièvement."""
        with self._thread_lock:
            stop_event = self._stop_event
            thread = self._thread
        if stop_event is not None:
            stop_event.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=self._join_timeout)
        with self._thread_lock:
            if thread is not None and not thread.is_alive() and self._thread is thread:
                self._thread = None
                self._stop_event = None

    def _run_loop(self, stop_event: threading.Event) -> None:
        error_count = 0
        while not stop_event.is_set():
            delay = self.poll_interval_sec
            try:
                self._poll(initial=None)
                if error_count:
                    self._emit_status("Connexion Discord rétablie.")
                error_count = 0
            except DiscordRateLimited as exc:
                delay = min(max(exc.retry_after, 0.0), MAX_RETRY_AFTER)
                self._emit_status(
                    f"Limite de débit Discord (429) — pause de {delay:g}s avant réessai."
                )
            except Exception as exc:
                error_count += 1
                base = max(self.poll_interval_sec, 0.05)
                delay = min(60.0, base * (2 ** min(error_count - 1, 4)))
                detail = self._redact(str(exc)) or type(exc).__name__
                self._emit_status(
                    f"Erreur Discord : {detail} — nouvel essai dans {delay:g}s."
                )
            if stop_event.wait(max(delay, 0.0)):
                break
