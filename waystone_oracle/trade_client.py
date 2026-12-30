"""Official pathofexile.com/api/trade2 client with dynamic metadata resolution.

Guarantees:
- Uses ONLY https://www.pathofexile.com/api/trade2/... (NEVER PoE 1 /api/trade/)
- Zero hardcoded filter IDs or stat IDs: resolves dynamically from /data/leagues,
  /data/filters, and /data/stats with a 24h disk cache.
- Distinguishes Waystone header properties in data/filters from Precursor Tablet
  stats in data/stats.
- Routes every HTTP request through a TradeRateLimiter (single IP) or an
  EgressPool (multi-IP: one independent limiter per proxy route).
- In multi-IP mode, each operation (search + its fetches) is pinned to one
  route, and requests fail over to other routes on 429 / network / Cloudflare.
"""

from __future__ import annotations

import contextvars
import copy
import gzip
import http.client
import json
import math
import os
import secrets
import statistics
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator

from waystone_oracle import __version__
from waystone_oracle.models import BucketKey, ComparableListing, WaystoneItem
from waystone_oracle.parser import MAJOR_BRICK_TEXTS, parse_trade_fetch_entry
from waystone_oracle.rate_limiter import EgressPool, TradeRateLimiter, build_egress_pool

TRADE2_BASE = "https://www.pathofexile.com"
TRADE2_API_BASE = f"{TRADE2_BASE}/api/trade2"
# GGG's documented public feed of completed in-game currency trades, one file
# per hour. No account and no trade2 rate limit.
CURRENCY_FEED_URL = "https://web.poecdn.com/api/currency-exchange/poe2"
_CURRENCY_IDS = {
    "chaos": "Metadata/Items/Currency/CurrencyRerollRare",
    "divine": "Metadata/Items/Currency/CurrencyModValues",
    "exalted": "Metadata/Items/Currency/CurrencyAddModToRare",
}
# Fewer Chaos than this traded in an hour is not a market.
FEED_MIN_CHAOS_VOLUME = 100.0


def parse_feed_rates(data: Any, league: str) -> dict[str, float]:
    """Chaos value of 1 Divine / 1 Exalted: Chaos traded over currency traded."""
    markets = data.get("markets") if isinstance(data, dict) else None
    if not isinstance(markets, list):
        return {}
    chaos = _CURRENCY_IDS["chaos"]
    rates: dict[str, float] = {}
    for market in markets:
        if not isinstance(market, dict) or market.get("league") != league:
            continue
        volume = market.get("volume_traded")
        if not isinstance(volume, dict) or chaos not in volume:
            continue
        for name in ("divine", "exalted"):
            other = _CURRENCY_IDS[name]
            if set(volume) != {chaos, other}:
                continue
            try:
                chaos_volume = float(volume[chaos])
                other_volume = float(volume[other])
            except (TypeError, ValueError):
                continue
            if chaos_volume >= FEED_MIN_CHAOS_VOLUME and other_volume > 0:
                rates[name] = chaos_volume / other_volume
    return rates

# Network / pool handling constants
ROUTE_FAILURE_COOLDOWN_SECONDS = 300.0
RATES_FAILURE_BACKOFF_SECONDS = 7 * 60.0
# 401/403 on the exchange endpoint does not heal in a few minutes.
RATES_AUTH_BACKOFF_SECONDS = 6 * 3600.0
# A listing keeps its id when moved or repriced: cached stash positions expire.
STASH_CACHE_TTL_MINUTES = 10.0
RATES_CACHE_VERSION = 3
STASH_ITEMS_CACHE_VERSION = 1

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
    fetched_at: float = field(default_factory=time.time)


class Trade2ApiError(RuntimeError):
    """Raised when pathofexile.com/api/trade2 returns an unrecoverable error."""


@dataclass(frozen=True)
class CurrencyRates:
    """Chaos-pivot exchange rates auto-fetched from the official trade2 exchange API."""

    league: str
    divine_to_chaos: float
    exalted_to_chaos: float
    fetched_at: float = 0.0
    source: str = "auto"  # "auto" (live API), "cache" (disk), "fallback" (config)
    divine_fetched_at: float = 0.0
    exalted_fetched_at: float = 0.0
    stale: bool = False


def _timeout_seconds(exc: TimeoutError) -> int:
    msg = str(exc)
    tail = msg.split(":", 1)[1] if ":" in msg else ""
    return int(tail) if tail.isdigit() else 10**9


def _format_rate_timeout(
    exc: TimeoutError, policy: str, route_id: str | None = None
) -> Trade2ApiError:
    msg = str(exc)
    kind = msg.split(":")[0] if ":" in msg else "wait"
    secs = int(msg.split(":")[1]) if ":" in msg and msg.split(":")[1].isdigit() else 60
    mins, rem = divmod(secs, 60)
    wait_txt = f"{mins} min {rem}s" if mins > 0 else f"{rem}s"
    via = f" / {route_id}" if route_id else ""
    if kind == "blocked":
        return Trade2ApiError(
            f"Cooldown GGG (HTTP 429) actif sur votre IP ({policy}{via}) — attendez encore {wait_txt}."
        )
    return Trade2ApiError(
        f"Plafond de sécurité atteint sur la fenêtre ({policy}{via}) — attente estimée {wait_txt}."
    )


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


def _normalize_query_rarity(raw: str) -> str:
    rarity = str(raw or "rare").strip().lower()
    return rarity if rarity in ("normal", "magic", "rare", "unique") else "rare"


def _get_header_ci(headers: dict[str, str] | None, name: str) -> str:
    """Case-insensitive HTTP header lookup."""
    if not headers:
        return ""
    target = name.lower()
    for key, value in headers.items():
        if str(key).lower() == target:
            return str(value)
    return ""


def resolve_map_filters(filters_payload: list[dict[str, Any]]) -> tuple[str, dict[str, str]]:
    """Resolve Waystone header property filter IDs strictly from data/filters.

    Never confuses Waystone header filters with Precursor Tablet explicit stats.
    """
    target_group_id = "map_filters"
    resolved: dict[str, str] = {}

    # Pick exactly ONE group (prefer the exact id "map_filters") so filter IDs
    # from unrelated groups are never mixed into the same query.
    selected: dict[str, Any] | None = None
    fallback: dict[str, Any] | None = None
    for grp in filters_payload:
        if not isinstance(grp, dict):
            continue
        gid = str(grp.get("id") or "")
        title = str(grp.get("title") or "").lower()
        if gid == "map_filters":
            selected = grp
            break
        if fallback is None and (
            "waystone" in title or "endgame" in title or "map" in title or "map" in gid.lower()
        ):
            fallback = grp
    if selected is None:
        selected = fallback

    if selected is None:
        return target_group_id, resolved

    target_group_id = str(selected.get("id") or "map_filters")
    raw_filters = selected.get("filters")
    if not isinstance(raw_filters, list):
        return target_group_id, resolved
    for flt in raw_filters:
        if not isinstance(flt, dict):
            continue
        fid = str(flt.get("id") or "")
        ftext = " ".join(str(flt.get("text") or "").strip().lower().split())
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
        self.rate_limiter = rate_limiter or build_egress_pool(config, self.cache_dir)
        self._egress_pool: EgressPool | None = (
            self.rate_limiter if isinstance(self.rate_limiter, EgressPool) else None
        )
        self._http_transport = http_transport or self._default_http_transport
        self._custom_http_transport = http_transport is not None
        self._proxy_openers: dict[str, urllib.request.OpenerDirector] = {}
        self._pace_lock = threading.Lock()
        self._last_request_at = 0.0
        self._op_route: contextvars.ContextVar[str | None] = contextvars.ContextVar(
            f"waystone_op_route_{id(self)}", default=None
        )
        self._last_route_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
            f"waystone_last_route_{id(self)}", default=None
        )
        self._allowed_routes_var: contextvars.ContextVar[frozenset[str] | None] = (
            contextvars.ContextVar(f"waystone_allowed_routes_{id(self)}", default=None)
        )
        self.rates_cache_path = self.cache_dir / "currency_rates.json"
        self.stash_items_cache_path = self.cache_dir / "stash_items_cache.json"
        self._stash_cache_lock = threading.Lock()
        self._stash_route_priority_var: contextvars.ContextVar[str | None] = (
            contextvars.ContextVar(f"waystone_stash_route_{id(self)}", default=None)
        )
        self._rates_lock = threading.Lock()
        self._rates_fetch_lock = threading.Lock()
        self._rates: CurrencyRates | None = None
        self._rates_by_league: dict[str, CurrencyRates] = {}
        self._rates_backoff_until: dict[tuple[str, str], float] = {}
        # The trade2 exchange is only a spare for the feed; a 401/403 rests it alone.
        self._exchange_refused_until = 0.0
        self._metadata_lock = threading.Lock()
        self._metadata_fetch_lock = threading.Lock()
        self.metadata: Trade2Metadata | None = None

    @property
    def last_route_id(self) -> str | None:
        """Route used by the last request in the current thread/context (debug/tests)."""
        return self._last_route_var.get()

    @last_route_id.setter
    def last_route_id(self, value: str | None) -> None:
        self._last_route_var.set(value)

    def _log_api(self, line: str) -> None:
        try:
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            with self.api_log_path.open("a", encoding="utf-8") as fh:
                fh.write(f"[{stamp}] {line}\n")
        except OSError:
            pass

    @property
    def user_agent(self) -> str:
        configured = str(self.config.get("user_agent") or "")
        # Old shipped defaults carried a hard-coded, wrong version number.
        if not configured or (
            configured.startswith("WaystoneOracle/")
            and configured.endswith("(contact: local-desktop-tool)")
        ):
            return f"WaystoneOracle/{__version__} (contact: local-desktop-tool)"
        return configured

    def _opener_for_proxy(self, proxy: str | None) -> urllib.request.OpenerDirector | None:
        if not proxy:
            return None
        opener = self._proxy_openers.get(proxy)
        if opener is None:
            handler = urllib.request.ProxyHandler({"http": proxy, "https": proxy})
            opener = urllib.request.build_opener(handler)
            self._proxy_openers[proxy] = opener
        return opener

    def _default_http_transport(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        proxy: str | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        # Global request pacing across ALL routes/threads: prevents Cloudflare
        # 10-minute 429 blocks caused by parallel bursts (even across several IPs).
        spacing = float(self.config.get("global_min_spacing_seconds", 0.5))
        if spacing > 0:
            with self._pace_lock:
                wait = self._last_request_at + spacing - time.monotonic()
                if wait > 0:
                    time.sleep(wait)
                self._last_request_at = time.monotonic()
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        opener = self._opener_for_proxy(proxy)
        open_fn = opener.open if opener is not None else urllib.request.urlopen
        try:
            with open_fn(req, timeout=20) as resp:
                raw = resp.read()
                hdrs = {k: v for k, v in resp.headers.items()}
                if "gzip" in _get_header_ci(hdrs, "content-encoding").lower():
                    raw = gzip.decompress(raw)
                return resp.status, hdrs, raw
        except urllib.error.HTTPError as exc:
            try:
                raw = exc.read() if exc.fp else b""
            except (OSError, TimeoutError, http.client.HTTPException):
                raw = b""
            hdrs = {k: v for k, v in exc.headers.items()} if exc.headers else {}
            if "gzip" in _get_header_ci(hdrs, "content-encoding").lower() and raw:
                try:
                    raw = gzip.decompress(raw)
                except OSError:
                    pass
            return exc.code, hdrs, raw
        except urllib.error.URLError as exc:
            raise Trade2ApiError(f"Erreur réseau vers pathofexile.com : {exc.reason}") from exc
        except (OSError, TimeoutError, http.client.HTTPException) as exc:
            # Socket/SSL/IncompleteRead/timeout errors must become Trade2ApiError
            # so _request_json can fail over to another route or mark the route
            # failed instead of aborting the whole scan.
            raise Trade2ApiError(f"Erreur réseau vers pathofexile.com : {exc}") from exc

    @contextmanager
    def restrict_egress_routes(self, allowed_route_ids: Any) -> Iterator[None]:
        """Restrict every request in this context to the given egress routes.

        Used by the forced live Ctrl+C check: it must go through one of the
        configured ISP proxy routes and must NEVER silently fall back to direct.
        """
        ids = frozenset(str(rid) for rid in (allowed_route_ids or ()) if str(rid))
        pool = self._egress_pool
        if pool is None:
            raise Trade2ApiError(
                "Vérification live impossible : aucune route ISP configurée "
                "(multi-IP avec proxys ISP requis, bascule direct interdite)."
            )
        if not ids:
            raise Trade2ApiError(
                "Vérification live impossible : aucune route ISP (proxy) configurée "
                "— bascule direct interdite."
            )
        known = set(pool.route_ids())
        if not (ids & known):
            routes_txt = ", ".join(sorted(ids))
            raise Trade2ApiError(
                f"Vérification live impossible : aucune route ISP correspondante "
                f"({routes_txt}) dans le pool egress."
            )
        token = self._allowed_routes_var.set(ids)
        try:
            yield
        finally:
            self._allowed_routes_var.reset(token)

    @contextmanager
    def _egress_operation(
        self,
        policy: str = "search",
        pinned_route: str | None = None,
        allowed_route_ids: Any = None,
    ) -> Iterator[None]:
        """Pin all requests of one logical operation (search + fetches) to one route."""
        pool = self._egress_pool
        allowed_token: contextvars.Token[frozenset[str] | None] | None = None
        restriction = self._allowed_routes_var.get()
        if allowed_route_ids is not None:
            ids = frozenset(str(rid) for rid in allowed_route_ids if str(rid))
            if pool is None:
                raise Trade2ApiError(
                    "Vérification live impossible : aucune route ISP configurée "
                    "(multi-IP avec proxys ISP requis, bascule direct interdite)."
                )
            if not ids:
                raise Trade2ApiError(
                    "Vérification live impossible : aucune route ISP (proxy) configurée "
                    "— bascule direct interdite."
                )
            if not (ids & set(pool.route_ids())):
                routes_txt = ", ".join(sorted(ids))
                raise Trade2ApiError(
                    f"Vérification live impossible : aucune route ISP correspondante "
                    f"({routes_txt}) dans le pool egress."
                )
            allowed_token = self._allowed_routes_var.set(ids)
            restriction = ids
        op_token: contextvars.Token[str | None] | None = None
        try:
            if pool is None or (pinned_route is None and not pool.sticky):
                yield
                return
            effective_pinned = (
                pinned_route if pinned_route in pool.route_ids() else None
            )
            if restriction is not None:
                if effective_pinned is not None and effective_pinned not in restriction:
                    effective_pinned = None
                if effective_pinned is None:
                    candidates = [
                        rid
                        for rid in pool.attempt_order(policy, None)
                        if rid in restriction
                    ]
                    if not candidates:
                        routes_txt = ", ".join(sorted(restriction))
                        raise Trade2ApiError(
                            f"Vérification live impossible : aucune route ISP disponible "
                            f"parmi {routes_txt}."
                        )
                    effective_pinned = candidates[0]
            route_id = effective_pinned
            if route_id is None:
                route_id = pool.pick_route(policy)
            op_token = self._op_route.set(route_id)
            yield
        finally:
            if op_token is not None:
                self._op_route.reset(op_token)
            if allowed_token is not None:
                self._allowed_routes_var.reset(allowed_token)

    def _request_json(
        self,
        method: str,
        url: str,
        policy: str,
        payload: dict[str, Any] | None = None,
        pinned_route: str | None = None,
        max_wait_seconds: float = 45.0,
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

        pool = self._egress_pool
        restricted = self._allowed_routes_var.get()
        if restricted is not None and pool is None:
            raise Trade2ApiError(
                "Vérification live impossible : aucune route ISP configurée "
                "(multi-IP avec proxys ISP requis, bascule direct interdite)."
            )
        deadline = time.monotonic() + max(0.0, max_wait_seconds)
        preferred = pinned_route if pinned_route is not None else self._op_route.get()
        if pool is None:
            pending: deque[str | None] = deque([None])
            max_rotations = 0
        else:
            order = list(pool.attempt_order(policy, preferred))
            # Stash scans explicitly dispatch across ALL configured routes
            # (including the lower-priority direct fallback). The pool normally
            # protects direct from being picked while ISP routes are healthy,
            # so honor the explicit stash route assignment here first, while
            # still failing over to the other routes on 429/network errors.
            forced_first = self._stash_route_priority_var.get()
            if forced_first is not None:
                order = [rid for rid in order if rid == forced_first] + [
                    rid for rid in order if rid != forced_first
                ]
            if restricted is not None:
                order = [rid for rid in order if rid in restricted]
                if not order:
                    routes_txt = ", ".join(sorted(restricted))
                    raise Trade2ApiError(
                        "Vérification live impossible : aucune route ISP disponible "
                        f"parmi {routes_txt} (bascule direct interdite)."
                    )
            pending = deque(order)
            max_rotations = pool.max_rotations_per_request
        rotations = 0

        last_error: Trade2ApiError | None = None
        best_timeout: TimeoutError | None = None
        best_timeout_route: str | None = None

        while pending:
            route_id = pending.popleft()
            remaining = max(0.0, deadline - time.monotonic())
            try:
                if pool is None:
                    self.rate_limiter.acquire(policy, max_wait_seconds=remaining)
                else:
                    pool.acquire_route(route_id, policy, max_wait_seconds=remaining)
            except TimeoutError as exc:
                if best_timeout is None or _timeout_seconds(exc) < _timeout_seconds(best_timeout):
                    best_timeout, best_timeout_route = exc, route_id
                continue

            proxy = pool.proxy_for(route_id) if (pool is not None and route_id is not None) else None
            self.last_route_id = route_id
            transport_error: Trade2ApiError | None = None
            try:
                if self._custom_http_transport:
                    status, resp_headers, raw = self._http_transport(method, url, headers, body)
                else:
                    status, resp_headers, raw = self._default_http_transport(
                        method, url, headers, body, proxy=proxy
                    )
            except Trade2ApiError as exc:
                transport_error = exc
            except (OSError, TimeoutError, http.client.HTTPException) as exc:
                # Custom transports may leak raw socket/timeout errors: convert
                # them to Trade2ApiError so failover still happens. Limiter
                # TimeoutError was already caught above, in its own try block.
                transport_error = Trade2ApiError(f"Erreur réseau vers pathofexile.com : {exc}")
            if transport_error is not None:
                if pool is not None and route_id is not None:
                    # Restricted (forced live) operations fail over to another
                    # allowed route instead of rotating/retrying the same route
                    # in place, so a blocked route can never add latency.
                    if (
                        restricted is None
                        and rotations < max_rotations
                        and pool.rotate_route(route_id, "network")
                    ):
                        rotations += 1
                        pending.appendleft(route_id)
                    else:
                        pool.mark_route_failed(route_id)
                last_error = transport_error
                continue

            if pool is None:
                retry_delay = self.rate_limiter.update_from_response(policy, status, resp_headers)
            else:
                retry_delay = pool.update_route_response(route_id, policy, status, resp_headers)

            rl_info = {
                k: v for k, v in resp_headers.items() if "rate-limit" in k.lower() or k.lower() == "retry-after"
            }
            route_tag = f" route={route_id}" if route_id is not None else ""
            self._log_api(f"{method} {policy} status={status}{route_tag} rl={rl_info}")

            if status == 429:
                wait_sec = max(1, int(retry_delay))
                mins, secs = divmod(wait_sec, 60)
                wait_txt = f"{mins} min {secs}s" if mins > 0 else f"{secs}s"
                last_error = Trade2ApiError(
                    f"Rate limit GGG (HTTP 429) actif sur votre IP — attendez {wait_txt}. "
                    f"(Le verrou a été sauvegardé, aucune requête supplémentaire ne sera envoyée.)"
                )
                if pool is not None and route_id is not None:
                    if (
                        restricted is None
                        and rotations < max_rotations
                        and pool.rotate_route(route_id, "429")
                    ):
                        rotations += 1
                        # La route reste bloquée par Retry-After : on ne la
                        # remet jamais en tête pour un retry immédiat. On
                        # bascule vers une autre route déjà en attente.
                    # Restricted/forced-live mode never retries the same blocked
                    # route in place: go straight to the next allowed route.
                    continue  # otherwise this route is blocked; try another IP
                raise last_error
            if status in (403, 503):
                err = Trade2ApiError(
                    f"HTTP {status} depuis pathofexile.com (protection Cloudflare ou maintenance)."
                )
                if pool is not None and route_id is not None:
                    if (
                        restricted is None
                        and rotations < max_rotations
                        and pool.rotate_route(route_id, str(status))
                    ):
                        rotations += 1
                        pending.appendleft(route_id)
                        continue
                    pool.mark_route_failed(route_id, ROUTE_FAILURE_COOLDOWN_SECONDS)
                    last_error = err
                    continue
                raise err
            if status >= 400:
                if (
                    pool is not None
                    and route_id is not None
                    and status in (407, 502, 504)
                ):
                    if (
                        restricted is None
                        and rotations < max_rotations
                        and pool.rotate_route(route_id, str(status))
                    ):
                        rotations += 1
                        pending.appendleft(route_id)
                        continue
                    pool.mark_route_failed(route_id, ROUTE_FAILURE_COOLDOWN_SECONDS)
                    snippet = raw.decode("utf-8", errors="replace")[:250]
                    last_error = Trade2ApiError(f"Erreur HTTP {status} sur {url} : {snippet}")
                    continue
                snippet = raw.decode("utf-8", errors="replace")[:250]
                raise Trade2ApiError(f"Erreur HTTP {status} sur {url} : {snippet}")

            try:
                data = json.loads(raw.decode("utf-8"))
            except ValueError as exc:
                err = Trade2ApiError("Réponse non-JSON reçue de pathofexile.com (page Cloudflare ?).")
                if pool is not None and route_id is not None:
                    if (
                        restricted is None
                        and rotations < max_rotations
                        and pool.rotate_route(route_id, "non-json")
                    ):
                        rotations += 1
                        pending.appendleft(route_id)
                        continue
                    pool.mark_route_failed(route_id, ROUTE_FAILURE_COOLDOWN_SECONDS)
                    last_error = err
                    continue
                raise err from exc

            if pool is not None and route_id is not None and self._op_route.get() is not None:
                # Keep the rest of this operation (e.g. fetch after search) on this route.
                self._op_route.set(route_id)
            return data

        if restricted is not None:
            routes_txt = ", ".join(sorted(restricted))
            details: list[str] = []
            if last_error is not None:
                details.append(str(last_error))
            if best_timeout is not None:
                details.append(
                    str(_format_rate_timeout(best_timeout, policy, best_timeout_route))
                )
            detail_txt = f" : {' ; '.join(details)}" if details else ""
            raise Trade2ApiError(
                f"Vérification live impossible : toutes les routes ISP ({routes_txt}) "
                f"sont indisponibles ou en cooldown (HTTP 429){detail_txt}"
            )
        if last_error is not None:
            raise last_error
        if best_timeout is not None:
            raise _format_rate_timeout(best_timeout, policy, best_timeout_route)
        raise Trade2ApiError("Aucune route de sortie disponible.")

    # ------------------------------------------------------------------
    # Currency exchange rates (Chaos <-> Divine <-> Exalted) — automatic
    # ------------------------------------------------------------------

    def _rates_ttl_seconds(self) -> float:
        try:
            minutes = float(self.config.get("currency_rates_ttl_minutes", 30))
        except (TypeError, ValueError):
            minutes = 30.0
        return max(0.0, minutes * 60.0)

    def _rates_backoff_seconds(self) -> float:
        try:
            minutes = float(self.config.get("currency_rates_retry_minutes", 7))
        except (TypeError, ValueError):
            minutes = 7.0
        return max(60.0, minutes * 60.0) if minutes > 0 else RATES_FAILURE_BACKOFF_SECONDS

    def _fallback_rates(self, league: str) -> CurrencyRates:
        try:
            div = float(self.config.get("divine_to_chaos_ratio", 22.3))
        except (TypeError, ValueError):
            div = 22.3
        try:
            exa = float(self.config.get("exalted_to_chaos_ratio", 0.0556))
        except (TypeError, ValueError):
            exa = 0.0556
        if not (div > 0 and div < 1e12):
            div = 22.3
        if not (exa > 0 and exa < 1e12):
            exa = 0.0556
        return CurrencyRates(
            league=league,
            divine_to_chaos=div,
            exalted_to_chaos=exa,
            fetched_at=0.0,
            source="fallback",
            divine_fetched_at=0.0,
            exalted_fetched_at=0.0,
            stale=True,
        )

    @staticmethod
    def _leg_timestamp(rates: CurrencyRates, leg: str) -> float:
        if rates.divine_fetched_at > 0 or rates.exalted_fetched_at > 0:
            return rates.divine_fetched_at if leg == "divine" else rates.exalted_fetched_at
        return rates.fetched_at

    @classmethod
    def _both_legs_fresh(cls, rates: CurrencyRates, now: float, ttl: float) -> bool:
        if rates.source == "fallback":
            return False
        div_ts = cls._leg_timestamp(rates, "divine")
        exa_ts = cls._leg_timestamp(rates, "exalted")
        if not (div_ts > 0 and exa_ts > 0):
            return False
        if not (rates.divine_to_chaos > 0 and rates.exalted_to_chaos > 0):
            return False
        return (now - div_ts) < ttl and (now - exa_ts) < ttl

    @classmethod
    def _rates_stale(
        cls,
        rates: CurrencyRates,
        now: float,
        ttl: float,
        failed_legs: set[str] | None = None,
    ) -> bool:
        if rates.source == "fallback":
            return True
        failed = failed_legs or set()
        if "divine" in failed or "exalted" in failed:
            return True
        if not (rates.divine_to_chaos > 0 and rates.exalted_to_chaos > 0):
            return True
        div_ts = cls._leg_timestamp(rates, "divine")
        exa_ts = cls._leg_timestamp(rates, "exalted")
        if div_ts <= 0 or exa_ts <= 0:
            return True
        return (now - div_ts) >= ttl or (now - exa_ts) >= ttl

    @staticmethod
    def _with_stale(rates: CurrencyRates, now: float, ttl: float) -> CurrencyRates:
        stale = Trade2Client._rates_stale(rates, now, ttl)
        if stale == rates.stale:
            return rates
        return CurrencyRates(
            rates.league,
            rates.divine_to_chaos,
            rates.exalted_to_chaos,
            rates.fetched_at,
            rates.source,
            rates.divine_fetched_at,
            rates.exalted_fetched_at,
            stale,
        )

    def _read_rates_cache(self, league: str | None = None) -> CurrencyRates | None:
        try:
            raw = json.loads(self.rates_cache_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return None
        if not isinstance(raw, dict):
            return None
        try:
            version = int(raw.get("version") or 0)
        except (TypeError, ValueError):
            return None
        if version != RATES_CACHE_VERSION:
            return None
        raw_league = str(raw.get("league") or "")
        if league is not None and raw_league != league:
            return None
        try:
            div = float(raw["divine_to_chaos"])
            exa = float(raw["exalted_to_chaos"])
            ts = float(raw.get("fetched_at", 0.0) or 0.0)
            has_leg_ts = "divine_fetched_at" in raw or "exalted_fetched_at" in raw
            if has_leg_ts:
                div_ts = float(raw.get("divine_fetched_at") or 0.0)
                exa_ts = float(raw.get("exalted_fetched_at") or 0.0)
            else:
                div_ts = ts
                exa_ts = ts
        except (KeyError, TypeError, ValueError, OverflowError):
            return None
        if not (0 < div < 1e12 and 0 < exa < 1e12):
            return None
        if ts < 0 or div_ts < 0 or exa_ts < 0:
            return None
        return CurrencyRates(
            raw_league,
            div,
            exa,
            ts,
            "cache",
            div_ts,
            exa_ts,
            True,
        )

    def _load_rates_cache(self, league: str) -> CurrencyRates | None:
        rates = self._read_rates_cache(league)
        if rates is None:
            return None
        return self._with_stale(rates, time.time(), self._rates_ttl_seconds())

    def _save_rates_cache(self, rates: CurrencyRates) -> None:
        tmp: Path | None = None
        try:
            name = self.rates_cache_path.name
            tmp = self.rates_cache_path.with_name(
                f".{name}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp"
            )
            tmp.write_text(
                json.dumps(
                    {
                        "version": RATES_CACHE_VERSION,
                        "league": rates.league,
                        "divine_to_chaos": rates.divine_to_chaos,
                        "exalted_to_chaos": rates.exalted_to_chaos,
                        "fetched_at": rates.fetched_at,
                        "divine_fetched_at": rates.divine_fetched_at,
                        "exalted_fetched_at": rates.exalted_fetched_at,
                        "source": rates.source,
                    },
                    separators=(",", ":"),
                ),
                encoding="utf-8",
            )
            tmp.replace(self.rates_cache_path)
        except OSError:
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass

    def _fetch_exchange_offers(
        self, have: str, want: str, league: str
    ) -> list[tuple[float, float, float, float]]:
        """Offers from POST /api/trade2/exchange/poe2/{league} as (exchange/item ratio, item_amt, exchange_amt, stock)."""
        encoded_league = urllib.parse.quote(league, safe="")
        payload = {
            "query": {
                "status": {"option": "online"},
                "have": [have],
                "want": [want],
            },
            "sort": {"have": "asc"},
            "engine": "new",
        }
        resp = self._request_json(
            "POST",
            f"{TRADE2_API_BASE}/exchange/poe2/{encoded_league}",
            policy="exchange",
            payload=payload,
        )
        offers: list[tuple[float, float, float, float]] = []
        raw_result = resp.get("result") if isinstance(resp, dict) else None
        if not isinstance(raw_result, dict):
            return offers
        for entry in raw_result.values():
            if not isinstance(entry, dict):
                continue
            listing = entry.get("listing") if isinstance(entry.get("listing"), dict) else {}
            for offer in listing.get("offers") or []:
                if not isinstance(offer, dict):
                    continue
                item = offer.get("item") if isinstance(offer.get("item"), dict) else {}
                exch = offer.get("exchange") if isinstance(offer.get("exchange"), dict) else {}
                if str(item.get("currency") or "").strip().lower() != want:
                    continue
                if str(exch.get("currency") or "").strip().lower() != have:
                    continue
                try:
                    item_amt = float(item.get("amount"))
                    exch_amt = float(exch.get("amount"))
                    stock = float(item.get("stock"))
                except (TypeError, ValueError):
                    continue
                if not (
                    math.isfinite(item_amt)
                    and math.isfinite(exch_amt)
                    and math.isfinite(stock)
                ):
                    continue
                if item_amt <= 0 or exch_amt <= 0 or stock <= 0:
                    continue
                ratio = exch_amt / item_amt
                if not math.isfinite(ratio) or ratio <= 0:
                    continue
                offers.append((ratio, item_amt, exch_amt, stock))
        return offers

    def _fetch_divine_chaos_rate(self, league: str) -> float:
        """Chaos value of 1 Divine Orb = mid-price of the liquid order book.

        Ask side: `have=chaos, want=divine` (sellers give Divine, ask Chaos).
        Bid side: `have=divine, want=chaos` (sellers give Chaos, ask Divine).
        Median of asks alone is inflated by stale 30c+ listings (was 30c while
        the real market was ~22.6c). We take the best liquid ask (unit, stock
        >= 50) and the best liquid bid within +/-50% of that ask, then average
        them (current market: bid 20.6c / ask 24.0c -> 22.3c).
        """
        asks = self._fetch_exchange_offers("chaos", "divine", league)
        ask_samples = [
            ratio
            for ratio, _item_amt, _exch_amt, stock in asks
            if stock > 0 and math.isfinite(ratio) and ratio > 0
        ]
        if not ask_samples:
            raise Trade2ApiError("Taux divine/chaos indisponible (aucune offre valide).")
        liquid_asks = [
            ratio
            for ratio, _item_amt, _exch_amt, stock in asks
            if stock >= 50.0 and math.isfinite(ratio) and ratio > 0
        ]
        reference_asks = liquid_asks if liquid_asks else ask_samples
        med = float(statistics.median(reference_asks))
        if not (math.isfinite(med) and med > 0):
            raise Trade2ApiError("Taux divine/chaos indisponible (médiane invalide).")
        low_bound = med * 0.5
        high_bound = med * 2.0
        sane_asks = [
            ratio for ratio in reference_asks if low_bound <= ratio <= high_bound
        ]
        if not sane_asks:
            raise Trade2ApiError("Taux divine/chaos indisponible (aucune offre saine).")
        best_ask = min(sane_asks)

        bids = self._fetch_exchange_offers("divine", "chaos", league)
        bid_values: list[float] = []
        for ratio, item_amt, exch_amt, stock in bids:
            if ratio <= 0 or item_amt <= 0 or exch_amt <= 0 or stock <= 0:
                continue
            if not (
                math.isfinite(ratio)
                and math.isfinite(item_amt)
                and math.isfinite(exch_amt)
                and math.isfinite(stock)
            ):
                continue
            chaos_per_divine = item_amt / exch_amt
            if not math.isfinite(chaos_per_divine) or chaos_per_divine <= 0:
                continue
            if best_ask * 0.5 <= chaos_per_divine <= best_ask * 1.5:
                bid_values.append(chaos_per_divine)
        if bid_values:
            best_bid = max(bid_values)
            rate = (best_bid + best_ask) / 2.0
        else:
            rate = best_ask
        if not (math.isfinite(rate) and 0 < rate < 1e9):
            raise Trade2ApiError(f"Taux divine/chaos invalide : {rate}")
        return float(rate)

    def _fetch_exalted_chaos_rate(self, league: str) -> float:
        """Chaos value of 1 Exalted Orb (exalted_to_chaos).

        For Exalted, the `have=chaos, want=exalted` direction is dominated by
        1:1 small orders (median -> 1 chaos per exalt, wrong) and bid/ask are
        very wide. We instead read `have=exalted, want=chaos` (sellers give
        Chaos and ask Exalted) = "how many exalted for 1 chaos", keep liquid
        unit trades (1 chaos, stock >= 50, not a troll below 50% of median)
        and take the best (lowest) ask. Current market: 1 chaos = 17 exalted
        -> 1 exalted = 1/17 chaos.
        """
        offers = self._fetch_exchange_offers("exalted", "chaos", league)
        valid_offers = [
            o
            for o in offers
            if o[3] > 0
            and math.isfinite(o[0])
            and o[0] > 0
            and math.isfinite(o[3])
        ]
        if not valid_offers:
            raise Trade2ApiError("Taux exalted/chaos indisponible (aucune offre valide).")
        ratios = [o[0] for o in valid_offers]  # exalted per 1 chaos
        median = float(statistics.median(ratios))
        if not (math.isfinite(median) and 0 < median < 1e9):
            raise Trade2ApiError(f"Taux exalted/chaos invalide : {median}")
        sane_floor = median * 0.5
        sane_ceiling = median * 2.0
        sane_offers = [
            o
            for o in valid_offers
            if sane_floor <= o[0] <= sane_ceiling
        ]
        if not sane_offers:
            raise Trade2ApiError("Taux exalted/chaos indisponible (aucune offre saine).")
        liquid = [
            ratio
            for ratio, item_amt, _exch_amt, stock in sane_offers
            if item_amt == 1.0 and stock >= 50.0
        ]
        if not liquid:
            liquid = [o[0] for o in sane_offers]
        best_ex_per_chaos = min(liquid)
        if not (math.isfinite(best_ex_per_chaos) and best_ex_per_chaos > 0):
            raise Trade2ApiError("Taux exalted/chaos invalide.")
        return 1.0 / best_ex_per_chaos

    def _fetch_feed_rates(self, league: str) -> dict[str, float]:
        """Rates of the last published hour, or {} when the feed has none."""
        hour = int(time.time()) // 3600 * 3600
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
        }
        for back in (1, 2):
            try:
                status, _headers, raw = self._http_transport(
                    "GET", f"{CURRENCY_FEED_URL}/{hour - back * 3600}", headers, None
                )
                if status != 200:
                    continue
                if raw[:2] == b"\x1f\x8b":
                    raw = gzip.decompress(raw)
                rates = parse_feed_rates(json.loads(raw.decode("utf-8")), league)
            except Exception as exc:
                self._log_api(f"currency feed failed: {type(exc).__name__}")
                continue
            if rates:
                return rates
        return {}

    def _legs_to_fetch_locked(
        self,
        league: str,
        baseline: CurrencyRates,
        now: float,
        ttl: float,
        force_refresh: bool,
    ) -> list[str]:
        """Return the legs needing a network refresh. Caller must hold _rates_lock."""
        legs: list[str] = []
        for leg in ("divine", "exalted"):
            value = baseline.divine_to_chaos if leg == "divine" else baseline.exalted_to_chaos
            ts = self._leg_timestamp(baseline, leg)
            fresh = (
                baseline.source != "fallback"
                and ts > 0
                and value > 0
                and (now - ts) < ttl
            )
            if not force_refresh and fresh:
                continue
            if not force_refresh and self._rates_backoff_until.get((league, leg), 0.0) > now:
                continue
            legs.append(leg)
        return legs

    def _compose_rates(
        self,
        league: str,
        baseline: CurrencyRates,
        now: float,
        ttl: float,
        *,
        div: float | None = None,
        exa: float | None = None,
        div_ts: float | None = None,
        exa_ts: float | None = None,
        source: str | None = None,
        failed_legs: set[str] | None = None,
    ) -> CurrencyRates:
        div_v = baseline.divine_to_chaos if div is None else div
        exa_v = baseline.exalted_to_chaos if exa is None else exa
        div_t = self._leg_timestamp(baseline, "divine") if div_ts is None else div_ts
        exa_t = self._leg_timestamp(baseline, "exalted") if exa_ts is None else exa_ts
        failed = failed_legs or set()
        any_ts = div_t > 0 or exa_t > 0
        if source is None:
            if baseline.source in ("auto", "cache") and any_ts:
                source = baseline.source
            else:
                source = "cache" if any_ts else "fallback"
        rates = CurrencyRates(
            league,
            div_v,
            exa_v,
            max(div_t, exa_t),
            source,
            div_t,
            exa_t,
            False,
        )
        stale = self._rates_stale(rates, now, ttl, failed_legs)
        if stale:
            rates = CurrencyRates(
                rates.league,
                rates.divine_to_chaos,
                rates.exalted_to_chaos,
                rates.fetched_at,
                rates.source,
                rates.divine_fetched_at,
                rates.exalted_fetched_at,
                True,
            )
        return rates

    def _store_rates_memory(self, league: str, rates: CurrencyRates) -> CurrencyRates:
        with self._rates_lock:
            self._rates = rates
            self._rates_by_league[league] = rates
        return rates

    def get_currency_rates(self, league: str, force_refresh: bool = False) -> CurrencyRates:
        """Return league rates (divine->chaos, exalted->chaos), refreshing from the API if stale.

        Network I/O never holds `_rates_lock`; `_rates_fetch_lock` serializes
        refreshes so concurrent callers do not duplicate exchange requests.
        Each leg (Divine / Exalted) has independent freshness and failure backoff.
        """
        ttl = self._rates_ttl_seconds()
        now = time.time()

        with self._rates_lock:
            current = self._rates_by_league.get(league)
            if current is None and self._rates is not None and self._rates.league == league:
                current = self._rates
            if current is not None and not force_refresh and self._both_legs_fresh(current, now, ttl):
                return current

        baseline = current
        if baseline is None:
            cached = self._load_rates_cache(league)
            if cached is not None:
                baseline = cached
                if not force_refresh and self._both_legs_fresh(cached, now, ttl):
                    return self._store_rates_memory(league, cached)

        with self._rates_lock:
            current = self._rates_by_league.get(league)
            if current is not None and not force_refresh and self._both_legs_fresh(current, now, ttl):
                return current
            if current is not None:
                baseline = current

        if baseline is None:
            baseline = self._fallback_rates(league)

        auto_enabled = bool(self.config.get("auto_currency_rates", True))
        with self._rates_lock:
            legs = (
                self._legs_to_fetch_locked(league, baseline, now, ttl, bool(force_refresh))
                if auto_enabled
                else []
            )
        if not legs:
            rates = self._compose_rates(league, baseline, now, ttl)
            return self._store_rates_memory(league, rates)

        # Single-flight refresh. The fetch lock may be held across network I/O;
        # _rates_lock is only taken for short state snapshots/updates.
        with self._rates_fetch_lock:
            now = time.time()
            with self._rates_lock:
                current = self._rates_by_league.get(league)
                if current is not None and not force_refresh and self._both_legs_fresh(current, now, ttl):
                    return current
                if current is not None:
                    baseline = current
                legs = self._legs_to_fetch_locked(
                    league, baseline, now, ttl, bool(force_refresh)
                )
            if not legs:
                rates = self._compose_rates(league, baseline, now, ttl)
                return self._store_rates_memory(league, rates)

            baseline_div = baseline.divine_to_chaos
            baseline_exa = baseline.exalted_to_chaos
            div_ts = self._leg_timestamp(baseline, "divine")
            exa_ts = self._leg_timestamp(baseline, "exalted")
            div = baseline_div
            exa = baseline_exa
            successes: set[str] = set()
            failures: set[str] = set()
            feed = self._fetch_feed_rates(league)
            for leg in legs:
                try:
                    if leg in feed:
                        new_val = feed[leg]
                    elif time.time() < self._exchange_refused_until:
                        raise Trade2ApiError("Taux indisponible (exchange refusé).")
                    elif leg == "divine":
                        new_val = float(self._fetch_divine_chaos_rate(league))
                    else:
                        new_val = float(self._fetch_exalted_chaos_rate(league))
                    if not (0 < new_val < 1e12):
                        raise Trade2ApiError(f"Taux {leg}/chaos invalide : {new_val}")
                except Exception as exc:
                    failures.add(leg)
                    if str(exc).startswith(("Erreur HTTP 401 ", "Erreur HTTP 403 ")):
                        self._exchange_refused_until = (
                            time.time() + RATES_AUTH_BACKOFF_SECONDS
                        )
                    continue
                successes.add(leg)
                if leg == "divine":
                    div = new_val
                    div_ts = now
                else:
                    exa = new_val
                    exa_ts = now

            now_after = time.time()
            backoff = self._rates_backoff_seconds()
            with self._rates_lock:
                for leg in successes:
                    self._rates_backoff_until.pop((league, leg), None)
                for leg in failures:
                    self._rates_backoff_until[(league, leg)] = now_after + backoff

            if successes:
                source = "auto"
            elif baseline.source == "auto" and (div_ts > 0 or exa_ts > 0):
                source = "auto"
            elif div_ts > 0 or exa_ts > 0:
                source = "cache"
            else:
                source = "fallback"
            rates = self._compose_rates(
                league,
                baseline,
                now_after,
                ttl,
                div=div,
                exa=exa,
                div_ts=div_ts,
                exa_ts=exa_ts,
                source=source,
                failed_legs=failures,
            )
            self._store_rates_memory(league, rates)
            if successes:
                self._save_rates_cache(rates)
            return rates

    def current_currency_rates(self, league: str) -> CurrencyRates:
        """Best known rates without any network request."""
        ttl = self._rates_ttl_seconds()
        now = time.time()
        with self._rates_lock:
            current = self._rates_by_league.get(league)
            if current is None and self._rates is not None and self._rates.league == league:
                current = self._rates
        if current is not None:
            return self._with_stale(current, now, ttl)
        cached = self._load_rates_cache(league)
        if cached is not None:
            return cached
        return self._fallback_rates(league)

    def peek_currency_rates(self, league: str | None = None) -> CurrencyRates | None:
        """In-memory or on-disk rates without network I/O.

        When `league` is provided, only rates for that league are returned.
        """
        ttl = self._rates_ttl_seconds()
        now = time.time()
        with self._rates_lock:
            current = None
            if league is not None:
                current = self._rates_by_league.get(league)
                if current is None and self._rates is not None and self._rates.league == league:
                    current = self._rates
            elif self._rates is not None:
                current = self._rates
            elif self._rates_by_league:
                current = next(reversed(self._rates_by_league.values()))
        if current is not None:
            return self._with_stale(current, now, ttl)
        raw_cached = self._read_rates_cache(league)
        if raw_cached is None:
            return None
        return self._with_stale(raw_cached, now, ttl)

    def _metadata_from_raw_data(
        self, raw_data: dict[str, Any], fetched_at: float
    ) -> Trade2Metadata:
        raw_leagues = raw_data.get("leagues")
        leagues_list = raw_leagues if isinstance(raw_leagues, list) else []
        raw_filters = raw_data.get("filters")
        filters_list = raw_filters if isinstance(raw_filters, list) else []
        raw_stats = raw_data.get("stats")
        stats_list = raw_stats if isinstance(raw_stats, list) else []
        league = resolve_softcore_league(leagues_list, str(self.config.get("league", "auto")))
        group_id, map_filters = resolve_map_filters(filters_list)
        brick_ids = resolve_brick_stat_ids(stats_list)
        return Trade2Metadata(
            league=league,
            map_filter_group_id=group_id,
            map_filters=map_filters,
            brick_stat_ids=brick_ids,
            available_leagues=[
                str(x.get("id")) for x in leagues_list if isinstance(x, dict) and x.get("id")
            ],
            fetched_at=fetched_at,
        )

    def _metadata_result_list(self, resp: Any, label: str) -> list[Any]:
        if not isinstance(resp, dict):
            raise Trade2ApiError(
                f"Métadonnées trade2 incomplètes : réponse {label} invalide."
            )
        if resp.get("error"):
            raise Trade2ApiError(
                f"Métadonnées trade2 incomplètes : erreur API {label} : {resp.get('error')}"
            )
        if "result" not in resp:
            raise Trade2ApiError(
                f"Métadonnées trade2 incomplètes : réponse {label} sans champ 'result'."
            )
        result = resp.get("result")
        if not isinstance(result, list) or not result:
            raise Trade2ApiError(
                f"Métadonnées trade2 incomplètes : 'result' {label} vide ou invalide."
            )
        return result

    def _validate_metadata_raw(
        self, raw_data: Any, fetched_at: float
    ) -> Trade2Metadata:
        if not isinstance(raw_data, dict):
            raise Trade2ApiError("Métadonnées trade2 incomplètes : objet JSON invalide.")
        leagues = raw_data.get("leagues")
        filters = raw_data.get("filters")
        stats = raw_data.get("stats")
        for key, label in (("leagues", "leagues"), ("filters", "filters"), ("stats", "stats")):
            value = raw_data.get(key)
            if not isinstance(value, list) or not value:
                raise Trade2ApiError(
                    f"Métadonnées trade2 incomplètes : liste '{label}' vide ou invalide."
                )
        if not any(
            isinstance(grp, dict)
            and str(grp.get("id") or "").strip()
            and isinstance(grp.get("entries"), list)
            for grp in stats
        ):
            raise Trade2ApiError(
                "Métadonnées trade2 incomplètes : aucune liste de stats exploitable."
            )
        meta = self._metadata_from_raw_data(raw_data, fetched_at)
        if not str(meta.league or "").strip():
            raise Trade2ApiError(
                "Métadonnées trade2 incomplètes : aucune ligue résolue."
            )
        if not str(meta.map_filter_group_id or "").strip():
            raise Trade2ApiError(
                "Métadonnées trade2 incomplètes : groupe de filtres map_filters absent."
            )
        if not meta.map_filters.get("tier"):
            raise Trade2ApiError(
                "Métadonnées trade2 incomplètes : filtre 'tier' introuvable dans map_filters."
            )
        return meta

    def _read_metadata_cache_file(self) -> tuple[Trade2Metadata | None, float]:
        if not self.metadata_cache_path.exists():
            return None, 0.0
        try:
            cached = json.loads(self.metadata_cache_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return None, 0.0
        if not isinstance(cached, dict):
            return None, 0.0
        try:
            cache_ts = float(cached.get("fetched_at", 0.0) or 0.0)
        except (TypeError, ValueError):
            cache_ts = 0.0
        if cache_ts <= 0:
            return None, 0.0
        try:
            meta = self._validate_metadata_raw(cached, cache_ts)
        except Trade2ApiError:
            return None, cache_ts
        return meta, cache_ts

    def _write_metadata_cache(self, raw_data: dict[str, Any]) -> None:
        tmp: Path | None = None
        try:
            name = self.metadata_cache_path.name
            tmp = self.metadata_cache_path.with_name(
                f".{name}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp"
            )
            tmp.write_text(
                json.dumps(raw_data, separators=(",", ":"), ensure_ascii=False),
                encoding="utf-8",
            )
            tmp.replace(self.metadata_cache_path)
        except OSError:
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass

    def peek_metadata(self) -> Trade2Metadata | None:
        """Best known metadata from memory or disk cache, with zero network I/O."""
        with self._metadata_lock:
            current = self.metadata
        if current is not None:
            return current
        meta, _cache_ts = self._read_metadata_cache_file()
        return meta

    def ensure_metadata(
        self, force_refresh: bool = False, max_wait_seconds: float = 45.0
    ) -> Trade2Metadata:
        """Load and cache (24h) leagues, filters, and stats from /api/trade2/data/*."""
        try:
            ttl_seconds = float(self.config.get("metadata_cache_hours", 24)) * 3600.0
        except (TypeError, ValueError):
            ttl_seconds = 24 * 3600.0

        def _is_fresh(meta: Trade2Metadata | None, now: float) -> bool:
            if meta is None:
                return False
            if meta.fetched_at <= 0:
                return False
            return (now - meta.fetched_at) < ttl_seconds

        now = time.time()
        with self._metadata_lock:
            current = self.metadata
        if not force_refresh and _is_fresh(current, now):
            return current  # type: ignore[return-value]

        # Single-flight refresh: concurrent callers wait, then reuse the result.
        with self._metadata_fetch_lock:
            now = time.time()
            with self._metadata_lock:
                current = self.metadata
            if not force_refresh and _is_fresh(current, now):
                return current  # type: ignore[return-value]

            disk_meta, disk_ts = self._read_metadata_cache_file()
            if (
                not force_refresh
                and disk_meta is not None
                and disk_ts > 0
                and (now - disk_ts) < ttl_seconds
            ):
                with self._metadata_lock:
                    self.metadata = disk_meta
                return disk_meta

            try:
                leagues_resp = self._request_json(
                    "GET",
                    f"{TRADE2_API_BASE}/data/leagues",
                    policy="data",
                    max_wait_seconds=max_wait_seconds,
                )
                leagues_list = self._metadata_result_list(leagues_resp, "leagues")
                filters_resp = self._request_json(
                    "GET",
                    f"{TRADE2_API_BASE}/data/filters",
                    policy="data",
                    max_wait_seconds=max_wait_seconds,
                )
                filters_list = self._metadata_result_list(filters_resp, "filters")
                stats_resp = self._request_json(
                    "GET",
                    f"{TRADE2_API_BASE}/data/stats",
                    policy="data",
                    max_wait_seconds=max_wait_seconds,
                )
                stats_list = self._metadata_result_list(stats_resp, "stats")
                fetched_at = time.time()
                raw_data = {
                    "fetched_at": fetched_at,
                    "leagues": leagues_list,
                    "filters": filters_list,
                    "stats": stats_list,
                }
                meta = self._validate_metadata_raw(raw_data, fetched_at)
            except Exception as exc:
                fallback = current if current is not None else disk_meta
                if fallback is not None:
                    with self._metadata_lock:
                        self.metadata = fallback
                    return fallback
                if isinstance(exc, Trade2ApiError):
                    raise
                raise Trade2ApiError(
                    f"Métadonnées trade2 indisponibles : {exc}"
                ) from exc

            # Cache is written only after the full response has been validated.
            self._write_metadata_cache(raw_data)
            with self._metadata_lock:
                self.metadata = meta
            return meta

    def build_price_query(self, bucket: BucketKey, metadata: Trade2Metadata) -> dict[str, Any]:
        """Build an official trade2 search payload for a Waystone bucket."""
        mf = metadata.map_filters if isinstance(metadata.map_filters, dict) else {}
        group_id = str(metadata.map_filter_group_id or "").strip()
        missing: list[str] = []
        if not group_id:
            missing.append("map_filter_group_id")
        if not str(mf.get("tier") or "").strip():
            missing.append("tier")

        required_stat_keys: list[str] = []
        for stat_key, _val in tuple(bucket.top_stats) + tuple(bucket.max_stats):
            key = str(stat_key)
            if key not in required_stat_keys:
                required_stat_keys.append(key)
        for key in required_stat_keys:
            if not str(mf.get(key) or "").strip():
                missing.append(key)
        if not str(mf.get("revives") or "").strip():
            missing.append("revives")
        if missing:
            raise Trade2ApiError(
                "Métadonnées trade2 incomplètes : filtres manquants pour la requête "
                f"({', '.join(dict.fromkeys(missing))})."
            )

        # Site-default waystone paste query: matches what the official trade site
        # produces when pasting a Waystone (no explicit mods, no price currency,
        # no collapse, exact tier, exact minimum header stats, item rarity).
        if bucket.status == "site":
            rarity = _normalize_query_rarity(bucket.rarity or "rare")
            site_map: dict[str, Any] = {}
            tier_id = str(mf.get("tier") or "").strip()
            site_map[tier_id] = {"min": int(bucket.tier), "max": int(bucket.tier)}
            revives_id = str(mf.get("revives") or "").strip()
            if bucket.revives_zero:
                site_map[revives_id] = {"max": 0}
            else:
                site_map[revives_id] = {"min": 1}
            for stat_key, min_val in sorted(
                bucket.top_stats, key=lambda pair: str(pair[0])
            ):
                key = str(stat_key)
                fid = str(mf.get(key) or "").strip()
                if not fid:
                    raise Trade2ApiError(
                        "Métadonnées trade2 incomplètes : filtres manquants pour la requête "
                        f"({key})."
                    )
                if int(min_val) > 0:
                    site_map[fid] = {"min": int(min_val)}
            site_filters: dict[str, Any] = {
                "type_filters": {
                    "filters": {
                        "category": {"option": "map.waystone"},
                        "rarity": {"option": rarity},
                    }
                },
                "misc_filters": {
                    "filters": {
                        "corrupted": {"option": "true" if bucket.corrupted else "false"},
                    }
                },
            }
            site_filters[str(metadata.map_filter_group_id)] = {"filters": site_map}
            site_stats: list[dict[str, Any]] = []
            if bucket.min_mod_count is not None:
                site_stats = [
                    {
                        "type": "and",
                        "filters": [
                            {
                                "id": "pseudo.pseudo_number_of_affix_mods",
                                "value": {"min": int(bucket.min_mod_count)},
                            }
                        ],
                    }
                ]
            return {
                "query": {
                    "status": {"option": "securable"},
                    "stats": site_stats,
                    "filters": site_filters,
                },
                "sort": {"price": "asc"},
            }

        map_section: dict[str, Any] = {}

        tier_id = mf.get("tier")
        if tier_id:
            map_section[tier_id] = {"min": bucket.tier, "max": bucket.tier}

        revives_id = mf.get("revives")
        if revives_id:
            if bucket.revives_zero:
                map_section[revives_id] = {"max": 0}
            else:
                # Non-rev0 Waystones must not be priced from 0-revive listings.
                map_section[revives_id] = {"min": 1}

        for stat_key, min_val in bucket.top_stats:
            fid = mf.get(stat_key)
            if fid and min_val > 0:
                map_section.setdefault(fid, {})["min"] = int(min_val)

        # Targeted comparable-box ("band") upper bounds: exclude far-superior
        # cheap listings from the response so fetched asks stay comparable.
        for stat_key, max_val in bucket.max_stats:
            fid = mf.get(stat_key)
            if fid and max_val is not None and int(max_val) >= 0:
                map_section.setdefault(fid, {})["max"] = int(max_val)

        currency = str(bucket.currency or "").strip().lower()
        trade_filters: dict[str, Any] = {"collapse": {"option": "true"}}
        if currency in ("chaos", "divine", "exalted"):
            trade_filters["price"] = {"option": currency}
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
                "filters": trade_filters,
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
        pinned_route: str | None = None,
        allowed_route_ids: Any = None,
        live_check: bool = False,
        max_wait_seconds: float | None = None,
    ) -> tuple[list[ComparableListing], str, int]:
        """Run 1 /search (collapse=true) + at most 1 /fetch (max 10 IDs) for Instant Buyout comparables.

        Returns (comparables, web_url, total_matches). Own account listings are excluded.
        When `allowed_route_ids` is provided, every request of the operation is
        restricted to those routes (no silent fallback to `direct`).
        ``live_check=True`` is the forced Ctrl+C fast path: 1 fetch request
        (``live_check_fetch_ids``, default 10), cached metadata/rates only when
        possible, and a fast ``live_check_max_wait_seconds`` (default 2s) cap.
        """
        with self._egress_operation(
            "search", pinned_route=pinned_route, allowed_route_ids=allowed_route_ids
        ):
            return self._search_price_comparables_impl(
                bucket, live_check=live_check, max_wait_seconds=max_wait_seconds
            )

    def _search_price_comparables_impl(
        self,
        bucket: BucketKey,
        live_check: bool = False,
        max_wait_seconds: float | None = None,
    ) -> tuple[list[ComparableListing], str, int]:
        live_wait: float | None = None
        if max_wait_seconds is not None:
            try:
                live_wait = max(0.0, float(max_wait_seconds))
            except (TypeError, ValueError):
                live_wait = 2.0 if live_check else None
        elif live_check:
            try:
                live_wait = max(0.0, float(self.config.get("live_check_max_wait_seconds", 2.0)))
            except (TypeError, ValueError):
                live_wait = 2.0
        req_kwargs: dict[str, Any] = (
            {} if live_wait is None else {"max_wait_seconds": live_wait}
        )

        meta = self.peek_metadata() if live_check else None
        if meta is None:
            meta = self.ensure_metadata(
                max_wait_seconds=live_wait if live_wait is not None else 45.0
            )
        payload = self.build_price_query(bucket, meta)
        web_url = self.build_trade_web_url(payload, meta.league)
        encoded_league = urllib.parse.quote(meta.league, safe="")

        search_resp = self._request_json(
            "POST",
            f"{TRADE2_API_BASE}/search/poe2/{encoded_league}",
            policy="search",
            payload=payload,
            **req_kwargs,
        )
        if not isinstance(search_resp, dict):
            raise Trade2ApiError("Réponse search trade2 invalide (objet JSON attendu).")
        if search_resp.get("error"):
            raise Trade2ApiError(
                f"Erreur API trade2 search : {search_resp.get('error')}"
            )
        raw_result = search_resp.get("result")
        if not isinstance(raw_result, list):
            raise Trade2ApiError(
                "Réponse search trade2 invalide : champ 'result' absent ou non liste."
            )
        query_id = str(search_resp.get("id") or "")
        all_result_ids: list[str] = []
        for raw_id in raw_result:
            if isinstance(raw_id, bool):
                continue
            if isinstance(raw_id, (str, int)):
                rid = str(raw_id).strip()
                if rid:
                    all_result_ids.append(rid)
            elif isinstance(raw_id, (list, tuple, dict)):
                continue
            elif raw_id is not None:
                rid = str(raw_id).strip()
                if rid:
                    all_result_ids.append(rid)
        total_raw = search_resp.get("total")
        total_matches: int | None = None
        if not isinstance(total_raw, bool) and total_raw is not None:
            try:
                total_matches = int(total_raw)
            except (TypeError, ValueError):
                total_matches = None
        if total_matches is None or total_matches < 0:
            total_matches = len(all_result_ids)
        if live_check:
            try:
                fetch_limit = int(self.config.get("live_check_fetch_ids", 10))
            except (TypeError, ValueError):
                fetch_limit = 10
        else:
            try:
                fetch_limit = int(self.config.get("comparables_fetch_ids", 10))
            except (TypeError, ValueError):
                fetch_limit = 10
        fetch_limit = max(1, fetch_limit)
        result_ids = all_result_ids[:fetch_limit]
        if not query_id or not result_ids:
            return [], web_url, total_matches

        fetch_resps: list[dict[str, Any]] = []
        for start in range(0, len(result_ids), 10):
            ids_csv = ",".join(result_ids[start : start + 10])
            fetch_resps.append(
                self._request_json(
                    "GET",
                    f"{TRADE2_API_BASE}/fetch/{ids_csv}?query={urllib.parse.quote(query_id, safe='')}",
                    policy="fetch",
                    **req_kwargs,
                )
            )

        max_res_max = int(self.config.get("thresholds", {}).get("max_res_brick_max", -6))
        rates = self.current_currency_rates(meta.league)
        div_ratio = rates.divine_to_chaos
        exalt_ratio = rates.exalted_to_chaos
        own_acct = str(self.config.get("account_name") or "").strip().lower()

        comparables: list[ComparableListing] = []
        unknown_counter = 0
        for fetch_resp in fetch_resps:
            if not isinstance(fetch_resp, dict):
                continue
            raw_entries = fetch_resp.get("result")
            if not isinstance(raw_entries, list):
                continue
            for entry in raw_entries:
                if not isinstance(entry, dict):
                    continue
                parsed = parse_trade_fetch_entry(entry, max_res_brick_max=max_res_max)
                if parsed is None:
                    continue
                listing = entry.get("listing") if isinstance(entry.get("listing"), dict) else {}
                account = listing.get("account") if isinstance(listing.get("account"), dict) else {}
                listing_id = str(entry.get("id") or "")
                raw_seller = account.get("name")
                seller_name = str(raw_seller).strip() if raw_seller is not None else ""
                if not seller_name:
                    unknown_counter += 1
                    seller_name = (
                        f"unknown-{listing_id}" if listing_id else f"unknown-{unknown_counter}"
                    )
                seller_low = seller_name.strip().lower()
                # Never self-price from the user's own listings
                if own_acct and (
                    seller_low == own_acct
                    or ("#" not in own_acct and seller_low.startswith(own_acct + "#"))
                ):
                    continue

                price = listing.get("price") if isinstance(listing.get("price"), dict) else {}
                amount = price.get("amount")
                currency = str(price.get("currency") or "").strip().lower()
                if not isinstance(amount, (int, float)) or isinstance(amount, bool):
                    continue
                if not math.isfinite(float(amount)):
                    continue
                if currency == "divine":
                    price_c = float(amount) * div_ratio
                elif currency == "exalted":
                    price_c = float(amount) * exalt_ratio
                elif currency == "chaos":
                    price_c = float(amount)
                else:
                    price_c = None
                comparables.append(
                    ComparableListing(
                        listing_id=listing_id,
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

    # ------------------------------------------------------------------
    # Stash scan reliability helpers (persistent listing cache + routes)
    # ------------------------------------------------------------------

    def _config_bool(self, key: str, default: bool) -> bool:
        value = self.config.get(key, default)
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        if isinstance(value, str):
            low = value.strip().lower()
            if low in ("1", "true", "yes", "on", "oui"):
                return True
            if low in ("0", "false", "no", "off", "non"):
                return False
        return default

    def _stash_scan_min_tier(self) -> int:
        raw = self.config.get("stash_scan_min_tier", 15)
        if isinstance(raw, bool):
            return 15
        try:
            return int(raw)
        except (TypeError, ValueError, OverflowError):
            return 15

    def _apply_stash_tier_filter(
        self, payload: dict[str, Any], meta: Trade2Metadata
    ) -> None:
        """Add a server-side map_tier min filter when configured (T15/T16 only)."""
        min_tier = self._stash_scan_min_tier()
        if min_tier <= 0:
            return
        mf = meta.map_filters if isinstance(meta.map_filters, dict) else {}
        tier_fid = str(mf.get("tier") or "").strip()
        if not tier_fid:
            return
        group_id = str(meta.map_filter_group_id or "map_filters").strip() or "map_filters"
        query = payload.setdefault("query", {})
        filters = query.setdefault("filters", {})
        group = filters.setdefault(group_id, {"filters": {}})
        if not isinstance(group, dict):
            group = {"filters": {}}
            filters[group_id] = group
        group_filters = group.setdefault("filters", {})
        if not isinstance(group_filters, dict):
            group_filters = {}
            group["filters"] = group_filters
        cond = group_filters.setdefault(tier_fid, {})
        if not isinstance(cond, dict):
            cond = {}
            group_filters[tier_fid] = cond
        cond["min"] = int(min_tier)

    def _active_server_tier_min(
        self, base_payload: dict[str, Any], meta: Trade2Metadata
    ) -> int | None:
        """Return the base payload's server-side min tier filter, if any."""
        try:
            mf = meta.map_filters if isinstance(meta.map_filters, dict) else {}
            tier_fid = str(mf.get("tier") or "").strip()
            if not tier_fid:
                return None
            group_id = (
                str(meta.map_filter_group_id or "map_filters").strip() or "map_filters"
            )
            query = base_payload.get("query")
            if not isinstance(query, dict):
                return None
            filters = query.get("filters")
            if not isinstance(filters, dict):
                return None
            group = filters.get(group_id)
            if not isinstance(group, dict):
                return None
            group_filters = group.get("filters")
            if not isinstance(group_filters, dict):
                return None
            cond = group_filters.get(tier_fid)
            if not isinstance(cond, dict):
                return None
            raw = cond.get("min")
            if raw is None or isinstance(raw, bool):
                return None
            value = int(raw)
            return value if value > 0 else None
        except (TypeError, ValueError, AttributeError):
            return None

    def _all_egress_route_ids(self, policy: str) -> list[str]:
        """Defensively list every configured pool route, ordered by priority."""
        pool = self._egress_pool
        if pool is None:
            return []
        entries: list[tuple[int, int, int, str]] = []
        seen: set[str] = set()
        order = 0

        def add(rid: Any, prio: Any) -> None:
            nonlocal order
            if rid is None:
                return
            rid_s = str(rid).strip()
            if not rid_s or rid_s in seen:
                return
            try:
                prio_i = int(prio)
            except (TypeError, ValueError, OverflowError):
                prio_i = 0
            seen.add(rid_s)
            # At equal priority always keep direct as the last route.
            direct_rank = 1 if rid_s.lower() == "direct" else 0
            entries.append((prio_i, direct_rank, order, rid_s))
            order += 1

        raw_routes_attr = getattr(pool, "routes", None)
        try:
            raw_routes = (
                raw_routes_attr() if callable(raw_routes_attr) else raw_routes_attr
            )
        except Exception:
            raw_routes = None
        if isinstance(raw_routes, (list, tuple)):
            for item in raw_routes:
                if isinstance(item, str):
                    add(item, 0)
                elif isinstance(item, dict):
                    add(item.get("route_id") or item.get("id"), item.get("priority", 0))
                else:
                    add(
                        getattr(item, "route_id", None) or getattr(item, "id", None),
                        getattr(item, "priority", 0),
                    )
        if not entries:
            raw_ids_attr = getattr(pool, "route_ids", None)
            try:
                raw_ids = raw_ids_attr() if callable(raw_ids_attr) else raw_ids_attr
            except Exception:
                raw_ids = None
            if isinstance(raw_ids, (list, tuple)):
                for rid in raw_ids:
                    add(rid, 0)
        if not entries:
            pref_attr = getattr(pool, "preferred_routes", None)
            if callable(pref_attr):
                try:
                    raw_pref = pref_attr(policy)
                except Exception:
                    raw_pref = None
                if isinstance(raw_pref, (list, tuple)):
                    for rid in raw_pref:
                        add(rid, 0)
        entries.sort(key=lambda t: (t[0], t[1], t[2]))
        return [rid for _prio, _direct, _order, rid in entries]

    def _stash_scan_route_ids(self, policy: str) -> list[str]:
        """Routes used by the stash scan (all routes incl. direct when enabled)."""
        pool = self._egress_pool
        if pool is None:
            return []
        if self._config_bool("stash_scan_use_all_routes", True):
            ids = self._all_egress_route_ids(policy)
            if ids:
                return ids
        else:
            pref_attr = getattr(pool, "preferred_routes", None)
            if callable(pref_attr):
                try:
                    raw_pref = pref_attr(policy)
                except Exception:
                    raw_pref = None
                if isinstance(raw_pref, (list, tuple)):
                    ids = [str(rid) for rid in raw_pref if rid is not None and str(rid)]
                    if ids:
                        return ids
            ids = self._all_egress_route_ids(policy)
            if ids:
                return ids
        pick_attr = getattr(pool, "pick_route", None)
        if callable(pick_attr):
            try:
                picked = pick_attr(policy)
            except Exception:
                picked = None
            if picked:
                return [str(picked)]
        return []

    @contextmanager
    def _prefer_stash_route(self, route_id: str | None) -> Iterator[None]:
        if route_id is None or self._egress_pool is None:
            yield
            return
        token = self._stash_route_priority_var.set(str(route_id))
        try:
            yield
        finally:
            self._stash_route_priority_var.reset(token)

    def _read_stash_items_cache_file(self) -> dict[str, dict[str, Any]]:
        try:
            raw = json.loads(self.stash_items_cache_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return {}
        if not isinstance(raw, dict):
            return {}
        version = raw.get("version")
        if (
            isinstance(version, bool)
            or not isinstance(version, int)
            or version != STASH_ITEMS_CACHE_VERSION
        ):
            return {}
        raw_entries: Any = None
        for key in ("entries", "items", "listings", "stash_items"):
            candidate = raw.get(key)
            if isinstance(candidate, dict):
                raw_entries = candidate
                break
        if not isinstance(raw_entries, dict):
            return {}
        try:
            from waystone_oracle.scan_snapshot import _item_from_dict
        except Exception:
            return {}
        entries: dict[str, dict[str, Any]] = {}
        for raw_key, raw_entry in raw_entries.items():
            if not isinstance(raw_key, str) or not raw_key.strip():
                continue
            item_raw = (
                raw_entry.get("item")
                if isinstance(raw_entry, dict) and "item" in raw_entry
                else raw_entry
            )
            if not isinstance(item_raw, dict):
                continue
            try:
                item = _item_from_dict(item_raw)
            except Exception:
                continue
            updated_at = 0.0
            if isinstance(raw_entry, dict):
                cand = raw_entry.get("updated_at", raw_entry.get("saved_at", 0.0))
                if not isinstance(cand, bool) and isinstance(cand, (int, float)):
                    try:
                        val = float(cand)
                        if math.isfinite(val) and val >= 0:
                            updated_at = val
                    except (TypeError, ValueError, OverflowError):
                        updated_at = 0.0
            entries[raw_key.strip()] = {"item": item, "updated_at": updated_at}
        return entries

    def _seed_stash_items_cache_from_snapshots(
        self, entries: dict[str, dict[str, Any]]
    ) -> None:
        def add_item(item: Any, ts: Any) -> None:
            if item is None:
                return
            raw_id = getattr(item, "item_id", None)
            stash_name = getattr(item, "stash_name", None)
            if raw_id is None:
                return
            key = str(raw_id).strip()
            if not key:
                return
            if not isinstance(stash_name, str) or not stash_name.strip():
                return
            try:
                ts_f = float(ts)
            except (TypeError, ValueError, OverflowError):
                ts_f = 0.0
            if not math.isfinite(ts_f) or ts_f < 0:
                ts_f = 0.0
            current = entries.get(key)
            if current is None:
                entries[key] = {"item": item, "updated_at": ts_f}
                return
            cur_ts = current.get("updated_at", 0.0)
            try:
                cur_ts_f = float(cur_ts)
            except (TypeError, ValueError, OverflowError):
                cur_ts_f = 0.0
            if ts_f > cur_ts_f:
                entries[key] = {"item": item, "updated_at": ts_f}

        try:
            from waystone_oracle.scan_snapshot import (
                _item_from_dict,
                load_scan_snapshot,
            )
        except Exception:
            _item_from_dict = None  # type: ignore[assignment]
            load_scan_snapshot = None  # type: ignore[assignment]

        def add_raw_estimates(raw_estimates: Any, ts: Any) -> None:
            if _item_from_dict is None or not isinstance(raw_estimates, list):
                return
            for est in raw_estimates:
                if not isinstance(est, dict):
                    continue
                item_raw = est.get("item")
                if not isinstance(item_raw, dict):
                    continue
                try:
                    item = _item_from_dict(item_raw)
                except Exception:
                    continue
                add_item(item, ts)

        last_scan_path = self.cache_dir / "last_scan.json"
        try:
            raw_last = json.loads(last_scan_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            raw_last = None
        snapshot = None
        if load_scan_snapshot is not None:
            try:
                snapshot = load_scan_snapshot(last_scan_path)
            except Exception:
                snapshot = None
        if isinstance(snapshot, dict):
            saved_at = snapshot.get("saved_at", 0.0)
            for est in snapshot.get("estimates") or []:
                add_item(getattr(est, "item", None), saved_at)
        if isinstance(raw_last, dict):
            add_raw_estimates(raw_last.get("estimates"), raw_last.get("saved_at", 0.0))

        tabs_path = self.cache_dir / "tabs_last_scan.json"
        try:
            raw_tabs = json.loads(tabs_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            raw_tabs = None
        if raw_tabs is not None:
            try:
                from waystone_oracle.tab_cache import parse_tab_cache

                tabs = parse_tab_cache(raw_tabs)
            except Exception:
                tabs = {}
            for tab_entry in tabs.values():
                if not isinstance(tab_entry, dict):
                    continue
                saved_at = tab_entry.get("saved_at", 0.0)
                for est in tab_entry.get("estimates") or []:
                    add_item(getattr(est, "item", None), saved_at)
            raw_tabs_map = raw_tabs.get("tabs") if isinstance(raw_tabs, dict) else None
            if isinstance(raw_tabs_map, dict):
                for tab_entry in raw_tabs_map.values():
                    if not isinstance(tab_entry, dict):
                        continue
                    add_raw_estimates(
                        tab_entry.get("estimates"), tab_entry.get("saved_at", 0.0)
                    )

    def _stash_entry_fresh(self, entry: dict[str, Any]) -> bool:
        try:
            ttl = float(
                self.config.get("stash_cache_ttl_minutes", STASH_CACHE_TTL_MINUTES)
            ) * 60.0
            updated = float(entry.get("updated_at", 0.0))
        except (TypeError, ValueError, OverflowError):
            return False
        return updated > 0 and time.time() - updated < ttl

    def _load_stash_items_cache(
        self, *, seed: bool = True
    ) -> dict[str, dict[str, Any]]:
        with self._stash_cache_lock:
            entries = self._read_stash_items_cache_file()
        if seed:
            try:
                self._seed_stash_items_cache_from_snapshots(entries)
            except Exception:
                pass
        return entries

    def _save_stash_items_cache(
        self, entries: dict[str, dict[str, Any]]
    ) -> bool:
        try:
            from waystone_oracle.scan_snapshot import _item_to_dict
        except Exception:
            return False
        raw_entries: dict[str, dict[str, Any]] = {}
        for key, entry in entries.items():
            if not isinstance(key, str) or not key.strip():
                continue
            item = entry.get("item") if isinstance(entry, dict) else None
            if item is None:
                continue
            try:
                item_dict = _item_to_dict(item)
            except Exception:
                continue
            ts_raw = entry.get("updated_at", 0.0) if isinstance(entry, dict) else 0.0
            try:
                ts = float(ts_raw)
            except (TypeError, ValueError, OverflowError):
                ts = 0.0
            if not math.isfinite(ts) or ts < 0:
                ts = 0.0
            raw_entries[key.strip()] = {"updated_at": ts, "item": item_dict}
        payload = {
            "version": STASH_ITEMS_CACHE_VERSION,
            "saved_at": time.time(),
            "entries": raw_entries,
        }
        tmp: Path | None = None
        with self._stash_cache_lock:
            try:
                self.cache_dir.mkdir(parents=True, exist_ok=True)
                tmp = self.stash_items_cache_path.with_name(
                    f".{self.stash_items_cache_path.name}.{os.getpid()}."
                    f"{threading.get_ident()}.{secrets.token_hex(4)}.tmp"
                )
                tmp.write_text(
                    json.dumps(payload, separators=(",", ":"), ensure_ascii=False),
                    encoding="utf-8",
                )
                os.replace(tmp, self.stash_items_cache_path)
                return True
            except (OSError, TypeError, ValueError, AttributeError):
                if tmp is not None:
                    try:
                        tmp.unlink(missing_ok=True)
                    except OSError:
                        pass
                return False

    def _stash_pivot_hints_from_cache(
        self, entries: dict[str, dict[str, Any]] | None = None
    ) -> dict[str, int]:
        if entries is None:
            entries = self._load_stash_items_cache(seed=True)
        values: dict[str, list[float]] = {}
        for entry in entries.values():
            item = entry.get("item") if isinstance(entry, dict) else None
            if item is None:
                continue
            tier = getattr(item, "tier", None)
            if isinstance(tier, (int, float)) and not isinstance(tier, bool):
                values.setdefault("tier", []).append(float(tier))
            revives = getattr(item, "revives", None)
            if isinstance(revives, (int, float)) and not isinstance(revives, bool):
                values.setdefault("revives", []).append(float(revives))
            stats = getattr(item, "stats", None)
            if stats is not None:
                for key in (
                    "waystone_drop_chance",
                    "item_rarity",
                    "pack_size",
                    "monster_effectiveness",
                    "monster_rarity",
                ):
                    val = getattr(stats, key, None)
                    if isinstance(val, (int, float)) and not isinstance(val, bool):
                        values.setdefault(key, []).append(float(val))
        hints: dict[str, int] = {}
        for key, vals in values.items():
            if not vals:
                continue
            try:
                med = float(statistics.median(vals))
            except (statistics.StatisticsError, TypeError, ValueError):
                continue
            if math.isfinite(med):
                hints[key] = int(round(med))
        return hints

    def _stash_partition_fields(self, meta: Trade2Metadata) -> list[tuple[str, str, int, int]]:
        """Partitionable numeric map filters: (stat_key, filter_id, default_lo, default_hi)."""
        mf = meta.map_filters
        specs = (
            ("tier", 1, 20),
            ("waystone_drop_chance", 0, 300),
            ("item_rarity", 0, 120),
            ("pack_size", 0, 80),
            ("monster_effectiveness", 0, 100),
            ("monster_rarity", 0, 100),
            ("revives", 0, 6),
        )
        fields: list[tuple[str, str, int, int]] = []
        for key, lo, hi in specs:
            fid = mf.get(key)
            if fid:
                fields.append((key, fid, lo, hi))
        return fields

    def _bounds_to_map_filters(
        self,
        bounds: dict[int, tuple[int | None, int | None]],
        fields: list[tuple[str, str, int, int]],
    ) -> dict[str, dict[str, int]]:
        out: dict[str, dict[str, int]] = {}
        for idx, (lo, hi) in bounds.items():
            fid = fields[idx][1]
            flt: dict[str, int] = {}
            if lo is not None:
                flt["min"] = int(lo)
            if hi is not None:
                flt["max"] = int(hi)
            if flt:
                out[fid] = flt
        return out

    def _split_partition_node(
        self,
        bounds: dict[int, tuple[int | None, int | None]],
        fields: list[tuple[str, str, int, int]],
        start_field: int,
        pivot_hints: dict[str, int] | None = None,
    ) -> tuple[int, list[dict[int, tuple[int | None, int | None]]], int] | None:
        n = len(fields)
        if n == 0:
            return None
        for offset in range(n):
            idx = (start_field + offset) % n
            key, _fid, dlo, dhi = fields[idx]
            lo, hi = bounds.get(idx, (None, None))
            if lo is not None and hi is not None and lo >= hi:
                continue
            if lo is None and hi is None:
                hint = pivot_hints.get(key) if pivot_hints else None
                if hint is not None:
                    try:
                        pivot = int(hint)
                    except (TypeError, ValueError, OverflowError):
                        pivot = (dlo + dhi) // 2
                    # Never let an observed median leave the field's declared range.
                    pivot = max(min(dlo, dhi), min(max(dlo, dhi), pivot))
                else:
                    pivot = (dlo + dhi) // 2
                low_b: tuple[int | None, int | None] = (None, pivot)
                high_b: tuple[int | None, int | None] = (pivot + 1, None)
            elif hi is None:
                assert lo is not None
                if lo < dhi:
                    pivot = lo + max(1, (dhi - lo) // 2)
                else:
                    pivot = lo + max(1, (lo - dlo) // 2)
                low_b = (lo, pivot)
                high_b = (pivot + 1, None)
            elif lo is None:
                if hi > dlo:
                    pivot = hi - max(1, (hi - dlo) // 2)
                else:
                    pivot = hi - max(1, (dhi - hi) // 2 if dhi > hi else 1)
                low_b = (None, pivot)
                high_b = (pivot + 1, hi)
            else:
                pivot = (lo + hi) // 2
                low_b = (lo, pivot)
                high_b = (pivot + 1, hi)
            low = dict(bounds)
            low[idx] = low_b
            high = dict(bounds)
            high[idx] = high_b
            return idx, [low, high], (idx + 1) % n
        return None

    def _collect_stash_search_leaves(
        self,
        base_payload: dict[str, Any],
        meta: Trade2Metadata,
        encoded_league: str,
        max_items: int,
        on_progress: Callable[[str], None] | None = None,
    ) -> tuple[list[tuple[str, list[str]]], int, bool]:
        """Fetch ALL stash IDs despite the trade2 search cap (50 ids per query).

        The search endpoint returns `total` (e.g. 507) but only the first 50 ids.
        We therefore partition the query with numeric map filters (tier, drop
        chance, IIR, ...) until every leaf has <= its own result count, then keep
        each leaf's (query_id, ids) pair so /fetch can batch them with the right
        query id. Partition searches run in parallel across preferred IP routes.
        """
        fields = self._stash_partition_fields(meta)
        server_tier_min = self._active_server_tier_min(base_payload, meta)
        if server_tier_min is not None and server_tier_min >= 15:
            # The server already restricts the query to T15/T16+: splitting on
            # tier would only create empty low-tier branches.
            fields = [f for f in fields if f[0] != "tier"]
        try:
            pivot_hints: dict[str, int] = self._stash_pivot_hints_from_cache()
        except Exception:
            pivot_hints = {}
        map_group = meta.map_filter_group_id
        search_url = f"{TRADE2_API_BASE}/search/poe2/{encoded_league}"
        pool = self._egress_pool
        if pool is not None and bool(self.config.get("multi_ip_parallel", True)):
            routes: list[str | None] = list(self._stash_scan_route_ids("search"))
        elif pool is not None:
            routes = [pool.pick_route("search")]
        else:
            routes = []
        if not routes:
            routes = [None]
        max_searches = max(1, int(self.config.get("stash_max_partition_searches", 80)))
        max_items = max(0, int(max_items))
        if max_items <= 0:
            return [], 0, False

        # node = (bounds, next_field) — bounds alone converge toward the actual values;
        # a field is exhausted only once its [min, max] range is pinned to a single value.
        Node = tuple[dict[int, tuple[int | None, int | None]], int]
        pending: deque[Node] = deque()
        pending.append(({}, 0))
        leaves: list[tuple[str, list[str]]] = []
        seen_ids: set[str] = set()
        collected = 0
        searches_done = 0
        root_total: int | None = None
        truncated = False
        search_errors: list[Exception] = []
        search_successes = 0
        search_route_cursor = 0

        def add_leaf(qid: str, raw_ids: list[Any]) -> None:
            nonlocal collected, truncated
            unique: list[str] = []
            for raw in raw_ids:
                iid = str(raw) if raw not in (None, "") else ""
                if not iid or iid in seen_ids:
                    continue
                if max_items > 0 and collected >= max_items:
                    break
                seen_ids.add(iid)
                unique.append(iid)
                collected += 1
            if unique and qid:
                leaves.append((qid, unique))
            elif unique:
                truncated = True

        def build_payload(
            bounds: dict[int, tuple[int | None, int | None]]
        ) -> dict[str, Any]:
            payload = copy.deepcopy(base_payload)
            extra = self._bounds_to_map_filters(bounds, fields)
            if extra:
                filters = payload["query"].setdefault("filters", {})
                group = filters.setdefault(map_group, {"filters": {}})
                group.setdefault("filters", {}).update(extra)
            return payload

        def run_node(item: tuple[Node, str | None]) -> tuple[Node, Any, Exception | None]:
            node, route_id = item
            try:
                with self._prefer_stash_route(route_id):
                    resp = self._request_json(
                        "POST",
                        search_url,
                        policy="search",
                        payload=build_payload(node[0]),
                        pinned_route=route_id,
                    )
                return node, resp, None
            except Exception as exc:  # captured per task to keep other segments
                return node, None, exc

        while (
            pending
            and searches_done < max_searches
            and not (max_items > 0 and collected >= max_items)
        ):
            wave: list[tuple[Node, str | None]] = []
            while (
                pending
                and len(wave) < len(routes)
                and searches_done + len(wave) < max_searches
            ):
                wave.append(
                    (pending.popleft(), routes[search_route_cursor % len(routes)])
                )
                search_route_cursor += 1

            results: list[tuple[Node, Any, Exception | None]] = []
            if len(wave) == 1:
                results = [run_node(wave[0])]
            else:
                with ThreadPoolExecutor(
                    max_workers=len(wave), thread_name_prefix="StashPartition"
                ) as executor:
                    future_items: list[tuple[tuple[Node, str | None], Any]] = []
                    for task in wave:
                        ctx = contextvars.copy_context()
                        future = executor.submit(ctx.run, run_node, task)
                        future_items.append((task, future))
                    for task, future in future_items:
                        try:
                            results.append(future.result())
                        except Exception as exc:
                            results.append((task[0], None, exc))
            searches_done += len(wave)

            for node, resp, node_error in results:
                if node_error is not None:
                    search_errors.append(node_error)
                    continue
                search_successes += 1
                bounds, next_field = node
                resp_dict = resp if isinstance(resp, dict) else {}
                qid = str(resp_dict.get("id") or "")
                raw_result = resp_dict.get("result")
                raw_ids = raw_result if isinstance(raw_result, list) else []
                ids = [str(x) for x in raw_ids if x not in (None, "")]
                total_raw = resp_dict.get("total")
                total: int | None
                if total_raw is None:
                    total = None
                else:
                    try:
                        total = int(total_raw)
                    except (TypeError, ValueError):
                        total = None
                missing_total = total is None
                if total is None:
                    if len(ids) >= 50:
                        # Search cap hit without a `total`: cannot assume complete.
                        total_est = len(ids) + 1
                    else:
                        total_est = len(ids)
                else:
                    total_est = total
                    if root_total is None and total >= 0:
                        root_total = total
                if total_est <= 0 and ids:
                    total_est = len(ids)
                if total_est <= 0 or not ids:
                    continue
                if total_est <= len(ids) and not missing_total:
                    add_leaf(qid, ids)
                    continue
                if missing_total and len(ids) < 50:
                    add_leaf(qid, ids)
                    continue

                split = self._split_partition_node(
                    bounds, fields, next_field, pivot_hints
                )
                if split is None or not qid:
                    if qid:
                        add_leaf(qid, ids)
                    else:
                        truncated = True
                    # Even if we keep these ids, the segment is known truncated.
                    truncated = True
                    continue
                _idx, children, new_next = split
                for child_bounds in children:
                    pending.append((child_bounds, new_next))

            if on_progress:
                target = min(root_total, max_items) if root_total else max_items
                if target > 0:
                    shown = min(collected, target)
                    on_progress(
                        f"Lecture du stash : {shown}/{target} items "
                        f"({searches_done} recherches, {len(pending)} segments restants)..."
                    )

        if pending and not (max_items > 0 and collected >= max_items):
            truncated = True
        if search_errors:
            # Missing search segments make the result incomplete, but keep all
            # valid leaves already gathered. Raise only on a total failure.
            if search_successes == 0 and collected == 0 and not leaves:
                exc = search_errors[-1]
                if isinstance(exc, Trade2ApiError):
                    raise exc
                raise Trade2ApiError(
                    f"Recherche stash impossible : {exc}"
                ) from exc
            truncated = True
            if on_progress:
                on_progress(
                    f"Attention : {len(search_errors)} segment(s) de recherche du stash "
                    "ont échoué — résultats partiels conservés."
                )
        total_out = root_total if root_total is not None else collected
        if total_out < collected:
            total_out = collected
        return leaves, max(0, total_out), truncated

    def fetch_stash_waystones(
        self,
        account_name: str,
        temp_tab_name: str,
        max_items: int = 1000,
        on_progress: Callable[[str], None] | None = None,
    ) -> tuple[list[WaystoneItem], list[str]]:
        """Scan corrupted Waystones listed in the player's temporary public stash tab.

        Returns (matched_items, detected_tab_names).
        """
        with self._egress_operation("search"):
            return self._fetch_stash_waystones_impl(
                account_name, temp_tab_name, max_items, on_progress
            )

    def _fetch_stash_waystones_impl(
        self,
        account_name: str,
        temp_tab_name: str,
        max_items: int = 1000,
        on_progress: Callable[[str], None] | None = None,
    ) -> tuple[list[WaystoneItem], list[str]]:
        account_name = str(account_name or "").strip()
        temp_tab_name = str(temp_tab_name or "").strip()
        if not account_name:
            raise Trade2ApiError("Nom de compte PoE 2 manquant dans la configuration.")
        if not temp_tab_name:
            raise Trade2ApiError(
                "Le champ « Onglet temp » ne peut pas être vide : indiquez le nom exact de "
                "l'onglet public temporaire dans PoE 2 où vous placez vos Waystones à trier."
            )

        meta = self.ensure_metadata()
        encoded_league = urllib.parse.quote(meta.league, safe="")

        # The stash post-filter by stash_name below is the source of truth:
        # filtering server-side by the tab-wide price name would exclude
        # individually priced items in the same public tab (e.g. expensive T16).
        trade_filters: dict[str, Any] = {
            "account": {"input": account_name},
        }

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

        self._apply_stash_tier_filter(payload, meta)
        if on_progress:
            on_progress(f"Recherche des Waystones corrompues de {account_name} ({meta.league})...")
        return self._scan_stash_payload(
            payload,
            meta,
            encoded_league,
            account_name,
            temp_tab_name,
            max_items,
            on_progress,
        )

    def list_stash_tabs(
        self,
        account_name: str,
        max_items: int = 1000,
        on_progress: Callable[[str], None] | None = None,
    ) -> list[str]:
        """Auto-discover public stash tabs of the account that contain corrupted Waystones."""
        account_name = str(account_name or "").strip()
        if not account_name:
            raise Trade2ApiError("Nom de compte PoE 2 manquant dans la configuration.")
        meta = self.ensure_metadata()
        encoded_league = urllib.parse.quote(meta.league, safe="")
        payload = {
            "query": {
                "status": {"option": "any"},
                "filters": {
                    "type_filters": {"filters": {"category": {"option": "map.waystone"}}},
                    "misc_filters": {"filters": {"corrupted": {"option": "true"}}},
                    "trade_filters": {"filters": {"account": {"input": account_name}}},
                },
            },
            "sort": {"indexed": "desc"},
        }
        self._apply_stash_tier_filter(payload, meta)
        if on_progress:
            on_progress(f"Détection des onglets publics de {account_name} ({meta.league})...")
        with self._egress_operation("search"):
            _items, tabs = self._scan_stash_payload(
                payload, meta, encoded_league, account_name, None, max_items, on_progress
            )
        return tabs

    def _scan_stash_payload(
        self,
        payload: dict[str, Any],
        meta: Trade2Metadata,
        encoded_league: str,
        account_name: str,
        tab_filter: str | None,
        max_items: int = 1000,
        on_progress: Callable[[str], None] | None = None,
    ) -> tuple[list[WaystoneItem], list[str]]:
        leaves, _root_total, truncated = self._collect_stash_search_leaves(
            payload, meta, encoded_league, max_items, on_progress
        )
        if not leaves:
            return [], []
        cache_entries = self._load_stash_items_cache(seed=True)

        # Build /fetch batches grouped by the query id of their partition leaf.
        # Listing ids already present in the persistent cache are served locally
        # (zero /fetch); only unknown active ids are fetched. Dedupe globally so
        # the same listing id is never fetched twice, and honour max_items across
        # both cached hits and fetched items.
        fetch_tasks: list[tuple[str, list[str]]] = []
        scheduled_ids: set[str] = set()
        processed_ids: set[str] = set()
        cached_hits: list[tuple[str, WaystoneItem]] = []
        remaining = max(0, int(max_items))
        for qid, ids in leaves:
            if remaining <= 0:
                break
            chunk: list[str] = []
            for iid in ids:
                if remaining <= 0:
                    break
                if not iid or iid in processed_ids:
                    continue
                processed_ids.add(iid)
                remaining -= 1
                cached_entry = cache_entries.get(iid)
                cached_item = (
                    cached_entry.get("item")
                    if isinstance(cached_entry, dict)
                    and self._stash_entry_fresh(cached_entry)
                    else None
                )
                if isinstance(cached_item, WaystoneItem):
                    cached_hits.append((iid, cached_item))
                    continue
                scheduled_ids.add(iid)
                chunk.append(iid)
                if len(chunk) >= 10:
                    fetch_tasks.append((qid, chunk))
                    chunk = []
            if chunk:
                fetch_tasks.append((qid, chunk))

        cached_count = len(cached_hits)
        total_ids = len(processed_ids)
        fetch_total = len(scheduled_ids)
        if on_progress:
            on_progress(
                f"Cache stash : {cached_count} item(s) déjà en cache, "
                f"{fetch_total} à récupérer via /fetch."
            )
        if total_ids <= 0:
            self._save_stash_items_cache(cache_entries)
            return [], []

        if truncated and on_progress:
            root_note = f" (total annoncé ~{_root_total})" if _root_total and _root_total > total_ids else ""
            on_progress(
                "Attention : des segments du stash ont été tronqués par l'API search "
                f"(plafond de 50 résultats ou champ 'total' absent){root_note} : "
                f"seuls {total_ids} items seront récupérés."
            )
        has_remainder = truncated or (
            _root_total is not None and _root_total > total_ids
        )
        if max_items > 0 and total_ids >= int(max_items) and has_remainder and on_progress:
            on_progress(
                f"Limite de {int(max_items)} items atteinte : seuls {total_ids} Waystones "
                "du stash sont analysés (le reste du stash n'est pas inclus dans ce scan)."
            )

        limit_reached = max_items > 0 and total_ids >= int(max_items)
        if (
            not truncated
            and not limit_reached
            and _root_total is not None
            and _root_total > total_ids
            and on_progress
        ):
            on_progress(
                f"Attention : scan incomplet, {total_ids} item(s) trouvés sur "
                f"~{_root_total} annoncés par trade2."
            )

        max_res_max = int(self.config.get("thresholds", {}).get("max_res_brick_max", -6))
        matched_items: list[WaystoneItem] = []
        detected_tabs: set[str] = set()
        matched_keys: set[tuple[Any, ...]] = set()
        returned_ids: set[str] = set()
        acct_lower = str(account_name or "").strip().lower()
        tab_filter_lower = tab_filter.strip().lower() if tab_filter is not None else None

        def accept_item(ws: WaystoneItem, entry_id: str) -> None:
            if ws.stash_name:
                detected_tabs.add(ws.stash_name.strip())
            if tab_filter_lower is not None and (ws.stash_name or "").strip().lower() != tab_filter_lower:
                return
            dedupe_key: tuple[Any, ...] | None = None
            if ws.item_id:
                dedupe_key = ("item_id", ws.item_id)
            elif ws.x is not None and ws.y is not None:
                dedupe_key = ("pos", ws.stash_name or "", ws.x, ws.y)
            elif entry_id:
                dedupe_key = ("listing", entry_id)
            if dedupe_key is not None:
                if dedupe_key in matched_keys:
                    return
                matched_keys.add(dedupe_key)
            matched_items.append(ws)

        for cached_id, cached_item in cached_hits:
            accept_item(cached_item, cached_id)

        fetch_resps: list[dict[str, Any]] = []
        pool = self._egress_pool
        parallel_routes: list[str] = []
        if (
            pool is not None
            and len(fetch_tasks) > 1
            and bool(self.config.get("multi_ip_parallel", True))
        ):
            parallel_routes = self._stash_scan_route_ids("fetch")[: len(fetch_tasks)]

        fetch_errors: list[Exception] = []
        if len(parallel_routes) >= 2:
            if on_progress:
                on_progress(
                    f"Lecture du stash en parallèle : {fetch_total} items sur "
                    f"{min(len(parallel_routes), len(fetch_tasks))} IP..."
                )

            def _fetch_batch(
                idx: int, qid: str, batch: list[str]
            ) -> tuple[int, dict[str, Any]]:
                route_id = parallel_routes[idx % len(parallel_routes)]
                with self._prefer_stash_route(route_id):
                    resp = self._request_json(
                        "GET",
                        f"{TRADE2_API_BASE}/fetch/{','.join(batch)}?query={urllib.parse.quote(qid, safe='')}",
                        policy="fetch",
                        pinned_route=route_id,
                    )
                return idx, resp

            ordered: list[dict[str, Any] | None] = [None] * len(fetch_tasks)
            with ThreadPoolExecutor(
                max_workers=min(len(parallel_routes), len(fetch_tasks)),
                thread_name_prefix="StashFetch",
            ) as executor:
                future_items: list[tuple[int, Any]] = []
                for i, (qid, batch) in enumerate(fetch_tasks):
                    ctx = contextvars.copy_context()
                    future = executor.submit(ctx.run, _fetch_batch, i, qid, batch)
                    future_items.append((i, future))
                for i, future in future_items:
                    try:
                        idx, resp = future.result()
                    except Exception as exc:
                        fetch_errors.append(exc)
                        continue
                    if isinstance(resp, dict):
                        ordered[idx] = resp
                    else:
                        fetch_errors.append(
                            Trade2ApiError("Réponse /fetch stash invalide (objet JSON attendu).")
                        )
            fetch_resps = [r for r in ordered if isinstance(r, dict)]
        else:
            fetched = 0
            for qid, batch in fetch_tasks:
                fetched += len(batch)
                if on_progress:
                    on_progress(f"Lecture du stash : {fetched}/{fetch_total} items...")
                try:
                    resp = self._request_json(
                        "GET",
                        f"{TRADE2_API_BASE}/fetch/{','.join(batch)}?query={urllib.parse.quote(qid, safe='')}",
                        policy="fetch",
                    )
                except Exception as exc:
                    fetch_errors.append(exc)
                    continue
                if isinstance(resp, dict):
                    fetch_resps.append(resp)
                else:
                    fetch_errors.append(
                        Trade2ApiError("Réponse /fetch stash invalide (objet JSON attendu).")
                    )

        if fetch_errors:
            if not fetch_resps:
                self._save_stash_items_cache(cache_entries)
                exc = fetch_errors[-1]
                if isinstance(exc, Trade2ApiError):
                    raise exc
                raise Trade2ApiError(f"Lecture du stash impossible : {exc}") from exc
            if on_progress:
                on_progress(
                    f"Attention : {len(fetch_errors)} lot(s) /fetch du stash ont échoué — "
                    "les réponses valides ont été conservées."
                )

        for fetch_resp in fetch_resps:
            resp_dict = fetch_resp if isinstance(fetch_resp, dict) else {}
            raw_entries = resp_dict.get("result")
            entries = raw_entries if isinstance(raw_entries, list) else []
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                item_obj = entry.get("item")
                entry_id = str(entry.get("id") or "")
                if not entry_id and isinstance(item_obj, dict):
                    entry_id = str(item_obj.get("id") or "")
                if entry_id:
                    returned_ids.add(entry_id)
                listing = entry.get("listing") if isinstance(entry.get("listing"), dict) else {}
                account = listing.get("account") if isinstance(listing.get("account"), dict) else {}
                listing_acct = str(account.get("name") or "").strip().lower()
                # Strict account guard: never display another player's items.
                # An entry without an account is rejected too (never skip the guard).
                if not listing_acct:
                    continue
                if "#" in acct_lower:
                    if listing_acct != acct_lower:
                        continue
                else:
                    if listing_acct != acct_lower and not listing_acct.startswith(acct_lower + "#"):
                        continue

                ws = parse_trade_fetch_entry(entry, max_res_brick_max=max_res_max)
                if ws is None:
                    continue
                # Cache every valid own-account entry, including other tabs, so
                # later scans (of any tab) do not refetch unchanged listings.
                cache_key = entry_id or (ws.item_id or "")
                if cache_key:
                    cache_entries[cache_key] = {
                        "item": ws,
                        "updated_at": time.time(),
                    }
                accept_item(ws, entry_id)

        missing_ids = scheduled_ids - returned_ids
        if missing_ids and on_progress:
            on_progress(
                f"Attention : {len(missing_ids)} item(s) demandé(s) au /fetch "
                f"n'ont pas été renvoyés par l'API (sur {fetch_total} demandés) — "
                "le stash a peut-être été modifié pendant le scan."
            )

        self._save_stash_items_cache(cache_entries)
        return matched_items, sorted(detected_tabs)
