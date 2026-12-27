"""Official pathofexile.com/api/trade2 client with dynamic metadata resolution.

Guarantees:
- Uses ONLY https://www.pathofexile.com/api/trade2/... (NEVER PoE 1 /api/trade/)
- Zero hardcoded filter IDs or stat IDs: resolves dynamically from /data/leagues,
  /data/filters, and /data/stats with a 24h disk cache.
- Distinguishes Waystone header properties in data/filters from Precursor Tablet
  stats in data/stats.
- Routes every HTTP request through a single TradeRateLimiter instance.
"""

from __future__ import annotations

import gzip
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from waystone_oracle.models import BucketKey, ComparableListing, WaystoneItem
from waystone_oracle.parser import MAJOR_BRICK_TEXTS, parse_trade_fetch_entry
from waystone_oracle.rate_limiter import TradeRateLimiter

TRADE2_BASE = "https://www.pathofexile.com"
TRADE2_API_BASE = f"{TRADE2_BASE}/api/trade2"

_TAB_PRICE_RE = re.compile(r"^\s*~(?:price|b/o)\s+(\d+(?:\.\d+)?)\s+([a-z]+)\s*$", re.IGNORECASE)
_TAB_PRICE_CURRENCIES = {
    "aug": "aug",
    "transmute": "transmute",
    "ex": "exalted",
    "exalt": "exalted",
    "exalted": "exalted",
    "regal": "regal",
    "c": "chaos",
    "chaos": "chaos",
    "vaal": "vaal",
    "alch": "alch",
    "div": "divine",
    "divine": "divine",
    "annul": "annul",
    "mirror": "mirror",
}

# Label candidates inside data/filters -> map_filters (Endgame Filters)
_MAP_FILTER_LABEL_CANDIDATES: dict[str, tuple[str, ...]] = {
    "tier": ("waystone tier", "map tier"),
    "revives": ("waystone revives", "revives available"),
    "item_rarity": ("waystone iir", "item rarity"),
    "pack_size": ("waystone packsize", "pack size"),
    "monster_rarity": ("monster rarity",),
    "monster_effectiveness": ("monster effectiveness",),
    "waystone_drop_chance": ("waystone drop chance",),
}


@dataclass
class Trade2Metadata:
    """Dynamically resolved league, filter IDs, and brick stat IDs."""

    league: str
    map_filter_group_id: str = "map_filters"
    map_filters: dict[str, str] = field(default_factory=dict)
    brick_stat_ids: dict[str, str] = field(default_factory=dict)
    available_leagues: list[str] = field(default_factory=list)


class Trade2ApiError(RuntimeError):
    """Raised when pathofexile.com/api/trade2 returns an unrecoverable error."""


def resolve_softcore_league(leagues_payload: list[dict[str, Any]], configured: str = "auto") -> str:
    """Pick the active softcore challenge league unless explicitly configured."""
    ids = [str(x.get("id")) for x in leagues_payload if isinstance(x, dict) and x.get("id")]
    if configured and configured.lower() != "auto":
        for lid in ids:
            if lid.lower() == configured.lower():
                return lid
        return configured

    for lid in ids:
        low = lid.lower()
        if low in ("standard", "hardcore"):
            continue
        if low.startswith("hc ") or "hardcore" in low or "ssf" in low or "ruthless" in low:
            continue
        return lid

    return ids[0] if ids else "Standard"


def resolve_map_filters(filters_payload: list[dict[str, Any]]) -> tuple[str, dict[str, str]]:
    """Resolve Waystone header property filter IDs strictly from data/filters.

    Never confuses Waystone header filters with Precursor Tablet explicit stats.
    """
    target_group_id = "map_filters"
    resolved: dict[str, str] = {}

    for grp in filters_payload:
        if not isinstance(grp, dict):
            continue
        gid = str(grp.get("id") or "")
        title = str(grp.get("title") or "").lower()
        if gid != "map_filters" and "waystone" not in title and "endgame" not in title and "map" not in title:
            continue
        target_group_id = gid or "map_filters"
        for flt in grp.get("filters") or []:
            if not isinstance(flt, dict):
                continue
            fid = str(flt.get("id") or "")
            ftext = str(flt.get("text") or "").strip().lower()
            if not fid or not ftext:
                continue
            for logical_key, labels in _MAP_FILTER_LABEL_CANDIDATES.items():
                if logical_key not in resolved and ftext in labels:
                    resolved[logical_key] = fid

    return target_group_id, resolved


def resolve_brick_stat_ids(stats_payload: list[dict[str, Any]]) -> dict[str, str]:
    """Resolve the 4 major brick explicit stat IDs by exact text match in `explicit`."""
    wanted_by_text = {txt.lower(): key for key, txt in MAJOR_BRICK_TEXTS.items()}
    resolved: dict[str, str] = {}

    # Pass 1: exact match inside the `explicit` group only
    for grp in stats_payload:
        if not isinstance(grp, dict):
            continue
        if str(grp.get("id") or "").lower() != "explicit":
            continue
        for entry in grp.get("entries") or []:
            if not isinstance(entry, dict):
                continue
            eid = str(entry.get("id") or "")
            etxt = str(entry.get("text") or "").strip().lower()
            if eid and etxt in wanted_by_text:
                key = wanted_by_text[etxt]
                if key not in resolved:
                    resolved[key] = eid

    return resolved


class Trade2Client:
    """HTTP client for https://www.pathofexile.com/api/trade2."""

    def __init__(
        self,
        config: dict[str, Any],
        cache_dir: Path,
        rate_limiter: TradeRateLimiter | None = None,
        http_transport: Callable[[str, str, dict[str, str], bytes | None], tuple[int, dict[str, str], bytes]] | None = None,
    ) -> None:
        self.config = config
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.metadata_cache_path = self.cache_dir / "trade2_metadata_cache.json"
        self.api_log_path = self.cache_dir / "api_debug.log"
        self.rate_limiter = rate_limiter or TradeRateLimiter(
            state_path=self.cache_dir / "rate_limit_state.json"
        )
        self._http_transport = http_transport or self._default_http_transport
        self.metadata: Trade2Metadata | None = None

    def _log_api(self, line: str) -> None:
        try:
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            with self.api_log_path.open("a", encoding="utf-8") as fh:
                fh.write(f"[{stamp}] {line}\n")
        except OSError:
            pass

    @property
    def user_agent(self) -> str:
        return str(self.config.get("user_agent") or "WaystoneOracle/1.0.0 (contact: local-desktop-tool)")

    def _default_http_transport(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
    ) -> tuple[int, dict[str, str], bytes]:
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read()
                hdrs = {k: v for k, v in resp.headers.items()}
                if hdrs.get("Content-Encoding", "").lower() == "gzip":
                    raw = gzip.decompress(raw)
                return resp.status, hdrs, raw
        except urllib.error.HTTPError as exc:
            raw = exc.read() if exc.fp else b""
            hdrs = {k: v for k, v in exc.headers.items()} if exc.headers else {}
            if hdrs.get("Content-Encoding", "").lower() == "gzip" and raw:
                try:
                    raw = gzip.decompress(raw)
                except OSError:
                    pass
            return exc.code, hdrs, raw
        except urllib.error.URLError as exc:
            raise Trade2ApiError(f"Erreur réseau vers pathofexile.com : {exc.reason}") from exc

    def _request_json(
        self,
        method: str,
        url: str,
        policy: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not url.startswith(TRADE2_API_BASE):
            raise Trade2ApiError(f"Endpoint interdit (seul /api/trade2 est autorisé) : {url}")

        body = json.dumps(payload, separators=(",", ":")).encode("utf-8") if payload is not None else None
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
        }
        if body is not None:
            headers["Content-Type"] = "application/json"

        try:
            self.rate_limiter.acquire(policy, max_wait_seconds=45.0)
        except TimeoutError as exc:
            msg = str(exc)
            kind = msg.split(":")[0] if ":" in msg else "wait"
            secs = int(msg.split(":")[1]) if ":" in msg and msg.split(":")[1].isdigit() else 60
            mins, rem = divmod(secs, 60)
            wait_txt = f"{mins} min {rem}s" if mins > 0 else f"{rem}s"
            if kind == "blocked":
                raise Trade2ApiError(
                    f"Cooldown GGG (HTTP 429) actif sur votre IP ({policy}) — attendez encore {wait_txt}."
                ) from exc
            raise Trade2ApiError(
                f"Plafond de sécurité atteint sur la fenêtre ({policy}) — attente estimée {wait_txt}."
            ) from exc

        status, resp_headers, raw = self._http_transport(method, url, headers, body)
        retry_delay = self.rate_limiter.update_from_response(policy, status, resp_headers)

        rl_info = {
            k: v for k, v in resp_headers.items() if "rate-limit" in k.lower() or k.lower() == "retry-after"
        }
        self._log_api(f"{method} {policy} status={status} rl={rl_info}")

        if status == 429:
            wait_sec = max(1, int(retry_delay))
            mins, secs = divmod(wait_sec, 60)
            wait_txt = f"{mins} min {secs}s" if mins > 0 else f"{secs}s"
            raise Trade2ApiError(
                f"Rate limit GGG (HTTP 429) actif sur votre IP — attendez {wait_txt}. "
                f"(Le verrou a été sauvegardé, aucune requête supplémentaire ne sera envoyée.)"
            )
        if status in (403, 503):
            raise Trade2ApiError(
                f"HTTP {status} depuis pathofexile.com (protection Cloudflare ou maintenance)."
            )
        if status >= 400:
            snippet = raw.decode("utf-8", errors="replace")[:250]
            raise Trade2ApiError(f"Erreur HTTP {status} sur {url} : {snippet}")

        try:
            return json.loads(raw.decode("utf-8"))
        except ValueError as exc:
            raise Trade2ApiError("Réponse non-JSON reçue de pathofexile.com (page Cloudflare ?).") from exc

    def ensure_metadata(self, force_refresh: bool = False) -> Trade2Metadata:
        """Load and cache (24h) leagues, filters, and stats from /api/trade2/data/*."""
        if self.metadata is not None and not force_refresh:
            return self.metadata

        ttl_seconds = float(self.config.get("metadata_cache_hours", 24)) * 3600.0
        now = time.time()
        raw_data: dict[str, Any] | None = None

        if not force_refresh and self.metadata_cache_path.exists():
            try:
                cached = json.loads(self.metadata_cache_path.read_text(encoding="utf-8"))
                fetched_at = float(cached.get("fetched_at", 0.0))
                if (now - fetched_at) < ttl_seconds and all(
                    k in cached for k in ("leagues", "filters", "stats")
                ):
                    raw_data = cached
            except (OSError, ValueError):
                raw_data = None

        if raw_data is None:
            leagues_resp = self._request_json("GET", f"{TRADE2_API_BASE}/data/leagues", policy="data")
            filters_resp = self._request_json("GET", f"{TRADE2_API_BASE}/data/filters", policy="data")
            stats_resp = self._request_json("GET", f"{TRADE2_API_BASE}/data/stats", policy="data")
            raw_data = {
                "fetched_at": now,
                "leagues": leagues_resp.get("result", []),
                "filters": filters_resp.get("result", []),
                "stats": stats_resp.get("result", []),
            }
            try:
                tmp = self.metadata_cache_path.with_suffix(".tmp")
                tmp.write_text(json.dumps(raw_data, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
                tmp.replace(self.metadata_cache_path)
            except OSError:
                pass

        leagues_list = raw_data.get("leagues") or []
        league = resolve_softcore_league(leagues_list, str(self.config.get("league", "auto")))
        group_id, map_filters = resolve_map_filters(raw_data.get("filters") or [])
        brick_ids = resolve_brick_stat_ids(raw_data.get("stats") or [])

        self.metadata = Trade2Metadata(
            league=league,
            map_filter_group_id=group_id,
            map_filters=map_filters,
            brick_stat_ids=brick_ids,
            available_leagues=[str(x.get("id")) for x in leagues_list if isinstance(x, dict) and x.get("id")],
        )
        return self.metadata

    def build_price_query(self, bucket: BucketKey, metadata: Trade2Metadata) -> dict[str, Any]:
        """Build an official trade2 search payload for a Waystone bucket."""
        mf = metadata.map_filters
        map_section: dict[str, Any] = {}

        tier_id = mf.get("tier")
        if tier_id:
            map_section[tier_id] = {"min": bucket.tier, "max": bucket.tier}

        revives_id = mf.get("revives")
        if bucket.revives_zero and revives_id:
            map_section[revives_id] = {"max": 0}

        for stat_key, min_val in bucket.top_stats:
            fid = mf.get(stat_key)
            if fid and min_val > 0:
                map_section[fid] = {"min": min_val}

        filters_obj: dict[str, Any] = {
            "type_filters": {
                "filters": {
                    "category": {"option": "map.waystone"},
                }
            },
            "misc_filters": {
                "filters": {
                    "corrupted": {"option": "true" if bucket.corrupted else "false"},
                }
            },
            "trade_filters": {
                "filters": {
                    "price": {"option": bucket.currency},
                    "collapse": {"option": "true"},
                }
            },
        }
        if map_section:
            filters_obj[metadata.map_filter_group_id] = {"filters": map_section}

        stats_groups: list[dict[str, Any]] = []
        if bucket.exclude_bricks and metadata.brick_stat_ids:
            max_res_max = int(self.config.get("thresholds", {}).get("max_res_brick_max", -6))
            not_filters: list[dict[str, Any]] = []
            for bkey in ("less_recovery", "max_res", "ele_pen", "temp_chains"):
                sid = metadata.brick_stat_ids.get(bkey)
                if not sid:
                    continue
                if bkey == "max_res":
                    # API trap: negative values represent -X% maximum Player Resistances
                    not_filters.append({"id": sid, "value": {"max": max_res_max}})
                else:
                    not_filters.append({"id": sid})
            if not_filters:
                stats_groups.append({"type": "not", "filters": not_filters})

        return {
            "query": {
                "status": {"option": "securable"},  # Instant Buyout ONLY (anti price-fixer)
                "stats": stats_groups,
                "filters": filters_obj,
            },
            "sort": {"price": "asc"},
        }

    def build_trade_web_url(self, query_payload: dict[str, Any], league: str) -> str:
        encoded_league = urllib.parse.quote(league, safe="")
        encoded_q = urllib.parse.quote(json.dumps(query_payload, separators=(",", ":")), safe="")
        return f"{TRADE2_BASE}/trade2/search/poe2/{encoded_league}?q={encoded_q}"

    def search_price_comparables(
        self,
        bucket: BucketKey,
    ) -> tuple[list[ComparableListing], str, int]:
        """Run 1 /search (collapse=true) + at most 1 /fetch (max 10 IDs) for Instant Buyout comparables.

        Returns (comparables, web_url, total_matches). Own account listings are excluded.
        """
        meta = self.ensure_metadata()
        payload = self.build_price_query(bucket, meta)
        web_url = self.build_trade_web_url(payload, meta.league)
        encoded_league = urllib.parse.quote(meta.league, safe="")

        search_resp = self._request_json(
            "POST",
            f"{TRADE2_API_BASE}/search/poe2/{encoded_league}",
            policy="search",
            payload=payload,
        )
        query_id = str(search_resp.get("id") or "")
        total_matches = int(search_resp.get("total") or 0)
        result_ids = [str(i) for i in (search_resp.get("result") or [])[:10]]
        if not query_id or not result_ids:
            return [], web_url, total_matches

        ids_csv = ",".join(result_ids)
        fetch_resp = self._request_json(
            "GET",
            f"{TRADE2_API_BASE}/fetch/{ids_csv}?query={urllib.parse.quote(query_id, safe='')}",
            policy="fetch",
        )

        max_res_max = int(self.config.get("thresholds", {}).get("max_res_brick_max", -6))
        div_ratio = float(self.config.get("divine_to_chaos_ratio", 120.0))
        own_acct = str(self.config.get("account_name") or "").strip().lower()

        comparables: list[ComparableListing] = []
        for entry in fetch_resp.get("result") or []:
            parsed = parse_trade_fetch_entry(entry, max_res_brick_max=max_res_max)
            if parsed is None:
                continue
            listing = entry.get("listing") if isinstance(entry.get("listing"), dict) else {}
            account = listing.get("account") if isinstance(listing.get("account"), dict) else {}
            seller_name = str(account.get("name") or "unknown")
            seller_low = seller_name.strip().lower()
            # Never self-price from the user's own listings
            if own_acct and (
                seller_low == own_acct
                or ("#" not in own_acct and seller_low.startswith(own_acct + "#"))
            ):
                continue

            price = listing.get("price") if isinstance(listing.get("price"), dict) else {}
            amount = price.get("amount")
            currency = str(price.get("currency") or "").lower()
            if not isinstance(amount, (int, float)) or isinstance(amount, bool):
                continue
            price_c = float(amount) * div_ratio if currency == "divine" else (float(amount) if currency == "chaos" else None)
            comparables.append(
                ComparableListing(
                    listing_id=str(entry.get("id") or ""),
                    account_name=seller_name,
                    price_amount=float(amount),
                    price_currency=currency,
                    indexed=str(listing.get("indexed") or ""),
                    tier=parsed.tier,
                    revives=parsed.revives,
                    stats=parsed.stats,
                    has_major_brick=parsed.has_major_brick,
                    brick_mods=list(parsed.brick_mods),
                    price_chaos=price_c,
                )
            )

        return comparables, web_url, total_matches

    def fetch_stash_waystones(
        self,
        account_name: str,
        temp_tab_name: str,
        max_items: int = 100,
        on_progress: Callable[[str], None] | None = None,
    ) -> tuple[list[WaystoneItem], list[str]]:
        """Scan corrupted Waystones listed in the player's temporary public stash tab.

        Returns (matched_items, detected_tab_names).
        """
        account_name = account_name.strip()
        temp_tab_name = temp_tab_name.strip()
        if not account_name:
            raise Trade2ApiError("Nom de compte PoE 2 manquant dans la configuration.")
        if not temp_tab_name:
            raise Trade2ApiError(
                "Le champ « Onglet temp » ne peut pas être vide : indiquez le nom exact de "
                "l'onglet public temporaire dans PoE 2 où vous placez vos Waystones à trier."
            )

        meta = self.ensure_metadata()
        encoded_league = urllib.parse.quote(meta.league, safe="")

        trade_filters: dict[str, Any] = {
            "account": {"input": account_name},
        }
        # Optimization: when the tab uses a tab-wide price name like "~price 1 mirror"
        # or "~b/o 99 divine", filter by that exact price server-side so other sell tabs
        # on the account do not waste /fetch calls or hit result limits.
        m_price = _TAB_PRICE_RE.match(temp_tab_name)
        if m_price:
            amt = float(m_price.group(1))
            cur = _TAB_PRICE_CURRENCIES.get(m_price.group(2).lower())
            if cur:
                amt_val: int | float = int(amt) if amt.is_integer() else amt
                trade_filters["price"] = {"option": cur, "min": amt_val, "max": amt_val}

        payload = {
            "query": {
                "status": {"option": "any"},
                "filters": {
                    "type_filters": {
                        "filters": {
                            "category": {"option": "map.waystone"},
                        }
                    },
                    "misc_filters": {
                        "filters": {
                            "corrupted": {"option": "true"},
                        }
                    },
                    "trade_filters": {
                        "filters": trade_filters,
                    },
                },
            },
            "sort": {"indexed": "desc"},
        }

        if on_progress:
            on_progress(f"Recherche des Waystones corrompues de {account_name} ({meta.league})...")

        search_resp = self._request_json(
            "POST",
            f"{TRADE2_API_BASE}/search/poe2/{encoded_league}",
            policy="search",
            payload=payload,
        )
        query_id = str(search_resp.get("id") or "")
        all_ids = [str(i) for i in (search_resp.get("result") or [])[:max_items]]
        if not query_id or not all_ids:
            return [], []

        max_res_max = int(self.config.get("thresholds", {}).get("max_res_brick_max", -6))
        matched_items: list[WaystoneItem] = []
        detected_tabs: set[str] = set()
        acct_lower = account_name.lower()

        for offset in range(0, len(all_ids), 10):
            batch = all_ids[offset : offset + 10]
            if on_progress:
                on_progress(f"Lecture du stash : {min(offset + 10, len(all_ids))}/{len(all_ids)} items...")
            fetch_resp = self._request_json(
                "GET",
                f"{TRADE2_API_BASE}/fetch/{','.join(batch)}?query={urllib.parse.quote(query_id, safe='')}",
                policy="fetch",
            )
            for entry in fetch_resp.get("result") or []:
                listing = entry.get("listing") if isinstance(entry.get("listing"), dict) else {}
                account = listing.get("account") if isinstance(listing.get("account"), dict) else {}
                listing_acct = str(account.get("name") or "").strip().lower()
                # Strict account guard: never display another player's items
                if listing_acct:
                    if "#" in acct_lower:
                        if listing_acct != acct_lower:
                            continue
                    else:
                        if listing_acct != acct_lower and not listing_acct.startswith(acct_lower + "#"):
                            continue

                ws = parse_trade_fetch_entry(entry, max_res_brick_max=max_res_max)
                if ws is None:
                    continue
                if ws.stash_name:
                    detected_tabs.add(ws.stash_name.strip())
                if (ws.stash_name or "").strip().lower() != temp_tab_name.lower():
                    continue
                matched_items.append(ws)

        return matched_items, sorted(detected_tabs)
