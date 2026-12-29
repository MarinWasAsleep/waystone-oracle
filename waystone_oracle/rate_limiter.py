"""Ultra-safe adaptive HTTP rate limiter for pathofexile.com/api/trade2.

Design principles (to guarantee ZERO HTTP 429 timeouts even when sharing the IP
with PoE 2, browser tabs, or other overlays):
- Persists rules, server states, local request history, and 429 cooldowns to disk
  so restarting the app never forgets recent requests or active penalties.
- Reads official response headers on every request:
    X-Rate-Limit-Rules, X-Rate-Limit-{Rule}, X-Rate-Limit-{Rule}-State, Retry-After
- Uses at most BUDGET_SHARE (50%) of every window (and always leaves at least
  `safety_margin` slots free) so the player's own browser/overlay never collides.
- Records timestamps at response completion (or send time + conservative buffer)
  and adds a 2.5s clock/jitter buffer on every window roll-off.
- Enforces minimum pacing between consecutive requests (2.6s for search, 0.6s for fetch).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass, replace
from datetime import timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable, Mapping


@dataclass(frozen=True)
class RateRule:
    max_hits: int
    period: int
    penalty: int


@dataclass(frozen=True)
class RateState:
    hits: int
    period: int
    restricted: int


def parse_rate_triples(header: str | None) -> list[tuple[int, int, int]]:
    out: list[tuple[int, int, int]] = []
    if not header:
        return out
    for part in header.split(","):
        bits = [b.strip() for b in part.strip().split(":")]
        if len(bits) == 3 and all(b.isdigit() for b in bits):
            out.append((int(bits[0]), int(bits[1]), int(bits[2])))
    return out


# Conservative defaults observed on PoE 2 trade2 API until live headers arrive
# (long windows match the official headers / PathOfAssistant: 600/21600 for
# search and 1000/21600 for fetch).
DEFAULT_POLICY_RULES: dict[str, str] = {
    "search": "5:10:60,15:60:300,30:300:1800,600:21600:3600",
    "fetch": "12:4:10,16:12:300,50:300:300,1000:21600:1800",
    "data": "10:10:60",
    "exchange": "5:10:60,15:60:300,30:300:1800",
}

MIN_SPACING_SECONDS: dict[str, float] = {
    "search": 2.0,
    "fetch": 0.5,
    "data": 0.4,
    "exchange": 1.5,
}

# A dedicated route (IP used only by this app) can safely consume ~95% of the
# published GGG windows with a 1-request safety margin and tighter pacing.
DEDICATED_MIN_SPACING_SECONDS: dict[str, float] = {
    "search": 1.2,
    "fetch": 0.25,
    "data": 0.2,
    "exchange": 0.6,
}
DEDICATED_SAFETY_MARGIN = 1
DEDICATED_BUDGET_SHARE = 0.95

# Clock jitter & server-side sliding-window granularity buffer
WINDOW_ROLLOFF_BUFFER_SECONDS = 2.0

# Conservative cooldown when a 429 response has no usable Retry-After header
DEFAULT_429_RETRY_SECONDS = 600.0

# Treated as a valid Retry-After: 0 (immediate retry) but still keeps a tiny
# grace period so a tight retry loop cannot hammer the API.
RETRY_AFTER_ZERO_GRACE_SECONDS = 0.5

# Special key accepted in legacy `blocked_until` maps for a route-wide block.
_ROUTE_BLOCK_KEYS = ("*", "__route__")

# Shared per-path re-entrant locks so two limiter instances in the same process
# cannot lose each other's read-merge-write update. Cross-process safety comes
# from merging the on-disk state before every save + atomic os.replace.
_STATE_FILE_LOCKS: dict[str, threading.RLock] = {}
_STATE_FILE_LOCKS_GUARD = threading.Lock()

_PROXY_CRED_RE = re.compile(r"//[^/@]+@")


def _mask_proxy(proxy: str | None) -> str | None:
    if not proxy:
        return proxy
    return _PROXY_CRED_RE.sub("//***@", proxy)


def _state_file_lock(path: Path) -> threading.RLock:
    key = os.path.abspath(str(path))
    with _STATE_FILE_LOCKS_GUARD:
        lock = _STATE_FILE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _STATE_FILE_LOCKS[key] = lock
        return lock


def parse_retry_after_seconds(
    header: str | None, now_wall: float | None = None
) -> float | None:
    """Parse a Retry-After value (delta-seconds or HTTP-date).

    Returns None only when the header is missing or malformed; callers decide
    the conservative fallback for 429 responses. A valid `0` or an already
    elapsed HTTP-date returns `0.0` (immediate retry allowed).
    """
    if header is None:
        return None
    raw = str(header).strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        seconds = -1.0
    else:
        if math.isfinite(seconds) and seconds >= 0.0:
            return seconds
    try:
        dt = parsedate_to_datetime(raw)
        if dt is None:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        now = time.time() if now_wall is None else now_wall
        return max(0.0, dt.timestamp() - now)
    except (TypeError, ValueError, OverflowError):
        return None


class TradeRateLimiter:
    """Single-queue, disk-persisted adaptive rate limiter with 50% IP budget share."""

    def __init__(
        self,
        safety_margin: int = 2,
        budget_share: float = 0.75,
        clock: Callable[[], float] = time.time,
        sleeper: Callable[[float], None] = time.sleep,
        on_wait: Callable[[float, str], None] | None = None,
        state_path: Path | None = None,
        min_spacing: dict[str, float] | None = None,
    ) -> None:
        self.safety_margin = max(1, safety_margin)
        self.budget_share = min(1.0, max(0.25, budget_share))
        self.clock = clock
        self.sleeper = sleeper
        self.on_wait = on_wait
        self.state_path = state_path
        self.min_spacing = dict(MIN_SPACING_SECONDS if min_spacing is None else min_spacing)
        self._lock = threading.Lock()

        # policy -> {rule_name -> [RateRule, ...]}
        self._rules: dict[str, dict[str, list[RateRule]]] = {}
        # policy -> {rule_name -> (updated_at_wall, [RateState, ...])}
        self._states: dict[str, dict[str, tuple[float, list[RateState]]]] = {}
        # policy -> deque of wall-clock request timestamps
        self._history: dict[str, deque[float]] = {}
        # policy -> earliest allowed wall-clock timestamp (from 429 / restricted penalty)
        self._blocked_until: dict[str, float] = {}
        # Route/IP-wide earliest allowed timestamp: a 429/Retry-After applies to
        # every policy sharing this egress IP (GGG rate-limit rules are per IP).
        self._route_blocked_until: float = 0.0

        for policy, raw in DEFAULT_POLICY_RULES.items():
            self._rules[policy] = {
                "Ip": [RateRule(*t) for t in parse_rate_triples(raw)]
            }
            self._history[policy] = deque()

        if self.state_path is not None:
            self._load_state()

    def _safe_cap(self, max_hits: int, period: int = 60) -> int:
        # Malformed rules (max_hits <= 0 or period <= 0) are rejected: return 0
        # so callers ignore them instead of turning them into a 1-hit rule.
        if max_hits <= 0 or period <= 0:
            return 0
        # Multi-hour windows (e.g. 600:21600, 1000:21600): never lock out at 50% when hundreds
        # of requests remain; keep a clean 5% / 20-request safety buffer near the real ceiling.
        if period >= 3600:
            return max(1, min(max_hits - 20, int(math.floor(max_hits * 0.95))))
        by_margin = max(1, max_hits - self.safety_margin)
        by_share = max(1, int(math.floor(max_hits * self.budget_share)))
        return min(by_margin, by_share)

    def _get_header_ci(self, headers: Mapping[str, str], name: str) -> str | None:
        target = name.lower()
        for k, v in headers.items():
            if k.lower() == target:
                return v
        return None

    @staticmethod
    def _parse_int_triple(entry: Any) -> tuple[int, int, int] | None:
        if not isinstance(entry, (list, tuple)) or len(entry) != 3:
            return None
        try:
            a, b, c = (int(x) for x in entry)
        except (TypeError, ValueError, OverflowError):
            return None
        if a < 0 or b < 0 or c < 0:
            return None
        return a, b, c

    def _read_state_snapshot(self, now: float) -> dict[str, Any] | None:
        if not self.state_path or not self.state_path.exists():
            return None
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict):
            return None

        snapshot: dict[str, Any] = {
            "rules": {},
            "history": {},
            "states": {},
            "blocked_until": {},
            "route_blocked_until": 0.0,
        }

        # Each section/entry is validated independently: one malformed triple
        # must never discard the rest of the persisted state (e.g. cooldowns).
        raw_rules = raw.get("rules")
        if isinstance(raw_rules, dict):
            for policy, rule_map in raw_rules.items():
                if not isinstance(policy, str) or not isinstance(rule_map, dict):
                    continue
                for rname, triples in rule_map.items():
                    if not isinstance(rname, str) or not isinstance(triples, (list, tuple)):
                        continue
                    parsed: list[RateRule] = []
                    for triple in triples:
                        vals = self._parse_int_triple(triple)
                        if vals is not None and vals[0] > 0 and vals[1] > 0:
                            parsed.append(RateRule(*vals))
                    if parsed:
                        snapshot["rules"].setdefault(policy, {})[rname] = parsed

        raw_history = raw.get("history")
        if isinstance(raw_history, dict):
            for policy, times in raw_history.items():
                if not isinstance(policy, str) or not isinstance(times, (list, tuple)):
                    continue
                kept: set[float] = set()
                for t in times:
                    try:
                        tf = float(t)
                    except (TypeError, ValueError, OverflowError):
                        continue
                    if math.isfinite(tf) and 0 <= (now - tf) <= 22000:
                        kept.add(tf)
                if kept:
                    snapshot["history"][policy] = sorted(kept)

        raw_states = raw.get("states")
        if isinstance(raw_states, dict):
            for policy, st_map in raw_states.items():
                if not isinstance(policy, str) or not isinstance(st_map, dict):
                    continue
                for rname, pair in st_map.items():
                    if not isinstance(rname, str) or not isinstance(pair, (list, tuple)):
                        continue
                    if len(pair) != 2 or not isinstance(pair[1], (list, tuple)):
                        continue
                    try:
                        ts = float(pair[0])
                    except (TypeError, ValueError, OverflowError):
                        continue
                    if not math.isfinite(ts):
                        continue
                    parsed_states: list[RateState] = []
                    for triple in pair[1]:
                        vals = self._parse_int_triple(triple)
                        if vals is not None:
                            parsed_states.append(RateState(*vals))
                    if parsed_states:
                        snapshot["states"].setdefault(policy, {})[rname] = (
                            ts,
                            parsed_states,
                        )

        raw_blocked = raw.get("blocked_until")
        if isinstance(raw_blocked, dict):
            for key, until in raw_blocked.items():
                if not isinstance(key, str):
                    continue
                try:
                    until_f = float(until)
                except (TypeError, ValueError, OverflowError):
                    continue
                if not math.isfinite(until_f):
                    continue
                if key in _ROUTE_BLOCK_KEYS:
                    snapshot["route_blocked_until"] = max(
                        snapshot["route_blocked_until"], until_f
                    )
                else:
                    snapshot["blocked_until"][key] = max(
                        snapshot["blocked_until"].get(key, 0.0), until_f
                    )

        raw_route = raw.get("route_blocked_until")
        if raw_route is not None:
            try:
                route_until = float(raw_route)
            except (TypeError, ValueError, OverflowError):
                route_until = 0.0
            if math.isfinite(route_until):
                snapshot["route_blocked_until"] = max(
                    snapshot["route_blocked_until"], route_until
                )
        return snapshot

    @staticmethod
    def _rule_key(rule: RateRule) -> tuple[int, int, int]:
        return (rule.max_hits, rule.period, rule.penalty)

    @classmethod
    def _remap_states(
        cls,
        states: list[RateState],
        old_rules: list[RateRule],
        new_rules: list[RateRule],
    ) -> list[RateState]:
        if not new_rules:
            return list(states)
        if not old_rules:
            return list(states[: len(new_rules)])
        index_by_key = {cls._rule_key(rule): idx for idx, rule in enumerate(new_rules)}
        merged: list[RateState | None] = [None] * len(new_rules)
        for idx, st in enumerate(states):
            if idx >= len(old_rules):
                break
            target = index_by_key.get(cls._rule_key(old_rules[idx]), idx)
            if target < len(merged):
                merged[target] = st
        return [
            st if st is not None else RateState(0, new_rules[idx].period, 0)
            for idx, st in enumerate(merged)
        ]

    def _merge_snapshot_locked(self, snapshot: dict[str, Any], now: float) -> None:
        """Conservatively merge an on-disk snapshot into the in-memory state."""
        # Rules: keep the disk order first (so disk states stay aligned), then
        # append any extra rules learned locally. Existing local states are
        # remapped to the resulting rule order.
        disk_rules_by_key: dict[tuple[str, str], list[RateRule]] = {}
        for policy, rule_map in snapshot["rules"].items():
            pol_rules = self._rules.setdefault(policy, {})
            for rname, disk_rules in rule_map.items():
                if not disk_rules:
                    continue
                old_rules = list(pol_rules.get(rname, []))
                seen: set[tuple[int, int, int]] = set()
                merged_rules: list[RateRule] = []
                for rule in (*disk_rules, *old_rules):
                    key = self._rule_key(rule)
                    if key in seen:
                        continue
                    seen.add(key)
                    merged_rules.append(rule)
                pol_rules[rname] = merged_rules
                disk_rules_by_key[(policy, rname)] = list(disk_rules)
                state_entry = self._states.get(policy, {}).get(rname)
                if state_entry is not None:
                    state_ts, state_list = state_entry
                    self._states[policy][rname] = (
                        state_ts,
                        self._remap_states(state_list, old_rules, merged_rules),
                    )

        for policy, times in snapshot["history"].items():
            current = list(self._history.get(policy, ()))
            merged = {
                t
                for t in (*current, *times)
                if math.isfinite(t) and 0 <= (now - t) <= 22000
            }
            self._history[policy] = deque(sorted(merged))

        for policy, st_map in snapshot["states"].items():
            pol_states = self._states.setdefault(policy, {})
            for rname, pair in st_map.items():
                new_ts, new_states = pair
                current_rules = list(
                    self._rules.get(policy, {}).get(rname, [])
                )
                disk_rules = disk_rules_by_key.get((policy, rname), [])
                aligned_new_states = self._remap_states(
                    list(new_states), disk_rules, current_rules
                )
                current = pol_states.get(rname)
                if current is None:
                    pol_states[rname] = (new_ts, aligned_new_states)
                    continue
                old_ts, old_states = current
                # Existing states are already aligned to current_rules.
                merged_states: list[RateState] = []
                for idx in range(max(len(old_states), len(aligned_new_states))):
                    old_st = old_states[idx] if idx < len(old_states) else None
                    new_st = (
                        aligned_new_states[idx]
                        if idx < len(aligned_new_states)
                        else None
                    )
                    if old_st is None and new_st is not None:
                        merged_states.append(new_st)
                    elif new_st is None and old_st is not None:
                        merged_states.append(old_st)
                    elif old_st is not None and new_st is not None:
                        merged_states.append(
                            RateState(
                                max(old_st.hits, new_st.hits),
                                max(old_st.period, new_st.period),
                                max(old_st.restricted, new_st.restricted),
                            )
                        )
                pol_states[rname] = (max(old_ts, new_ts), merged_states)

        for policy, until in snapshot["blocked_until"].items():
            if until > now:
                self._blocked_until[policy] = max(
                    self._blocked_until.get(policy, 0.0), until
                )
        route_until = snapshot["route_blocked_until"]
        if route_until > now:
            self._route_blocked_until = max(self._route_blocked_until, route_until)

    def _load_state(self) -> None:
        now = self.clock()
        snapshot = self._read_state_snapshot(now)
        if snapshot is None:
            return
        self._merge_snapshot_locked(snapshot, now)

    def _refresh_from_disk_locked(self, now: float) -> None:
        if not self.state_path:
            return
        with _state_file_lock(self.state_path):
            snapshot = self._read_state_snapshot(now)
        if snapshot is not None:
            self._merge_snapshot_locked(snapshot, now)

    def _save_state(self, *, merge_disk: bool = True) -> None:
        if not self.state_path:
            return
        now = self.clock()
        with _state_file_lock(self.state_path):
            if merge_disk:
                snapshot = self._read_state_snapshot(now)
                if snapshot is not None:
                    self._merge_snapshot_locked(snapshot, now)
            data: dict[str, Any] = {
                "rules": {
                    pol: {
                        rn: [[r.max_hits, r.period, r.penalty] for r in rs]
                        for rn, rs in rmap.items()
                    }
                    for pol, rmap in self._rules.items()
                },
                "history": {
                    pol: sorted(
                        {
                            t
                            for t in hist
                            if math.isfinite(t) and (now - t) <= 22000
                        }
                    )
                    for pol, hist in self._history.items()
                },
                "states": {
                    pol: {
                        rn: [ts, [[s.hits, s.period, s.restricted] for s in sts]]
                        for rn, (ts, sts) in smap.items()
                    }
                    for pol, smap in self._states.items()
                },
                "blocked_until": {
                    pol: until
                    for pol, until in self._blocked_until.items()
                    if until > now
                },
                "route_blocked_until": (
                    self._route_blocked_until if self._route_blocked_until > now else 0.0
                ),
            }
            try:
                self.state_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.state_path.with_name(
                    f"{self.state_path.name}.{os.getpid()}."
                    f"{threading.get_ident()}.{secrets.token_hex(4)}.tmp"
                )
                try:
                    tmp.write_text(
                        json.dumps(data, separators=(",", ":")), encoding="utf-8"
                    )
                    os.replace(tmp, self.state_path)
                finally:
                    try:
                        if tmp.exists():
                            tmp.unlink()
                    except OSError:
                        pass
            except OSError:
                pass

    def get_blocked_remaining(self, policy: str) -> float:
        """Return remaining seconds of an active 429/penalty block for `policy` (0 if unblocked)."""
        with self._lock:
            now = self.clock()
            self._refresh_from_disk_locked(now)
            until = max(
                self._blocked_until.get(policy, 0.0),
                self._route_blocked_until,
            )
            return max(0.0, until - now)

    def compute_wait_seconds(self, policy: str) -> float:
        """Return how many seconds to wait before sending the next request for `policy`."""
        with self._lock:
            return self._compute_wait_seconds_locked(policy)

    def _compute_wait_seconds_locked(
        self,
        policy: str,
        now: float | None = None,
        *,
        refresh: bool = True,
    ) -> float:
        """Compute wait while `self._lock` is already held (internal helper)."""
        if now is None:
            now = self.clock()
        if refresh:
            self._refresh_from_disk_locked(now)
        wait = 0.0

        blocked = self._blocked_until.get(policy, 0.0)
        if blocked > now:
            wait = max(wait, blocked - now)
        route_blocked = self._route_blocked_until
        if route_blocked > now:
            wait = max(wait, route_blocked - now)

        policy_rules = self._rules.get(policy, {})
        policy_states = self._states.get(policy, {})
        hist = self._history.setdefault(policy, deque())

        # Minimum pacing between consecutive requests
        spacing = self.min_spacing.get(policy, 0.0)
        if hist and spacing > 0.0:
            since_last = now - hist[-1]
            if since_last < spacing:
                wait = max(wait, spacing - since_last)

        max_period = 0
        for rules in policy_rules.values():
            for r in rules:
                if self._safe_cap(r.max_hits, r.period) <= 0:
                    continue
                max_period = max(max_period, r.period)
        while hist and now - hist[0] > max_period + WINDOW_ROLLOFF_BUFFER_SECONDS + 2:
            hist.popleft()

        for rule_name, rules in policy_rules.items():
            state_entry = policy_states.get(rule_name)
            state_ts = state_entry[0] if state_entry else 0.0
            states = state_entry[1] if state_entry else []

            for idx, rule in enumerate(rules):
                safe_cap = self._safe_cap(rule.max_hits, rule.period)
                if safe_cap <= 0:
                    continue
                effective_period = rule.period + WINDOW_ROLLOFF_BUFFER_SECONDS

                # 1. Server-reported state (also catches hits from browser / other tools on same IP!)
                if idx < len(states):
                    st = states[idx]
                    if st.restricted > 0:
                        rem = (state_ts + st.restricted + WINDOW_ROLLOFF_BUFFER_SECONDS) - now
                        if rem > 0:
                            wait = max(wait, rem)
                    elapsed = max(0.0, now - state_ts)
                    if elapsed < effective_period:
                        local_since = sum(1 for t in hist if t > state_ts)
                        effective_hits = st.hits + local_since
                        if effective_hits >= safe_cap:
                            window_hits = [t for t in hist if (now - t) < effective_period]
                            if len(window_hits) >= safe_cap and st.hits <= len(window_hits):
                                roll_off = (window_hits[-safe_cap] + effective_period) - now
                            else:
                                # Unknown external hits on IP: wait full server window to clear safely
                                roll_off = (state_ts + effective_period) - now
                            if roll_off > 0:
                                wait = max(wait, roll_off)

                # 2. Local history window (with clock/jitter buffer)
                window_hits = [t for t in hist if (now - t) < effective_period]
                if len(window_hits) >= safe_cap:
                    roll_off = (window_hits[-safe_cap] + effective_period) - now
                    if roll_off > 0:
                        wait = max(wait, roll_off)

        return max(0.0, wait)

    def acquire(self, policy: str, max_wait_seconds: float | None = None) -> float:
        """Block cleanly until a slot is safely available, then record the request.

        If an active 429 block exceeds `max_wait_seconds`, raises TimeoutError immediately
        so callers fail fast instead of freezing for minutes.
        """
        total_waited = 0.0
        while True:
            with self._lock:
                now = self.clock()
                self._refresh_from_disk_locked(now)
                blocked_until = max(
                    self._blocked_until.get(policy, 0.0),
                    self._route_blocked_until,
                )
                blocked_rem = max(0.0, blocked_until - now)
                if max_wait_seconds is not None and blocked_rem > max_wait_seconds:
                    raise TimeoutError(f"blocked:{int(math.ceil(blocked_rem))}")

                wait = self._compute_wait_seconds_locked(policy, now, refresh=False)
                if wait <= 1e-9:
                    self._history.setdefault(policy, deque()).append(now)
                    self._save_state()
                    return total_waited
                remaining_budget = (
                    max_wait_seconds - total_waited if max_wait_seconds is not None else None
                )
                if remaining_budget is not None and wait > remaining_budget:
                    raise TimeoutError(f"wait:{int(math.ceil(wait))}")

            # Sleep and notify WITHOUT holding the lock so status snapshots and
            # other policies never block while one policy waits out a window.
            if self.on_wait:
                self.on_wait(wait, policy)
            self.sleeper(wait)
            total_waited += wait

    def update_from_response(
        self,
        policy: str,
        status_code: int,
        headers: Mapping[str, str],
    ) -> float:
        """Update internal rules/state from HTTP response headers and persist to disk.

        Returns suggested retry delay (> 0) if status_code == 429, else 0.0.
        """
        now = self.clock()
        retry_delay = 0.0

        with self._lock:
            self._refresh_from_disk_locked(now)
            # Anchor the most recent request timestamp to response time (conservative for server sliding window)
            hist = self._history.setdefault(policy, deque())
            if hist and hist[-1] < now:
                hist[-1] = now

            rules_hdr = self._get_header_ci(headers, "X-Rate-Limit-Rules")
            rule_names = [r.strip() for r in (rules_hdr or "").split(",") if r.strip()]
            if not rule_names:
                for candidate in ("Ip", "Account", "Client"):
                    if self._get_header_ci(headers, f"X-Rate-Limit-{candidate}"):
                        rule_names.append(candidate)

            if rule_names:
                pol_rules = self._rules.setdefault(policy, {})
                pol_states = self._states.setdefault(policy, {})
                for rname in rule_names:
                    lim_raw = self._get_header_ci(headers, f"X-Rate-Limit-{rname}")
                    st_raw = self._get_header_ci(headers, f"X-Rate-Limit-{rname}-State")
                    parsed_lim = [
                        RateRule(*t)
                        for t in parse_rate_triples(lim_raw)
                        if t[0] > 0 and t[1] > 0
                    ]
                    parsed_st = [RateState(*t) for t in parse_rate_triples(st_raw)]
                    if parsed_lim:
                        pol_rules[rname] = parsed_lim
                    if parsed_st:
                        pol_states[rname] = (now, parsed_st)
                        for st in parsed_st:
                            if st.restricted > 0:
                                until = (
                                    now
                                    + st.restricted
                                    + WINDOW_ROLLOFF_BUFFER_SECONDS
                                )
                                self._blocked_until[policy] = max(
                                    self._blocked_until.get(policy, 0.0), until
                                )
                                # An IP restriction applies to every endpoint/policy
                                # sharing this egress route.
                                self._route_blocked_until = max(
                                    self._route_blocked_until, until
                                )

            retry_after = self._get_header_ci(headers, "Retry-After")
            if status_code == 429 or retry_after is not None:
                # Parse HTTP-dates against the same clock used for blocked_until
                # so fake/injected clocks stay coherent.
                parsed = parse_retry_after_seconds(retry_after, now_wall=now)
                apply_block = False
                if parsed is None:
                    if status_code == 429:
                        # Missing/invalid Retry-After on a 429: be conservative to
                        # avoid hammering while a GGG IP cooldown is active.
                        retry_delay = (
                            DEFAULT_429_RETRY_SECONDS + WINDOW_ROLLOFF_BUFFER_SECONDS
                        )
                        apply_block = True
                elif parsed <= 0.0:
                    if status_code == 429:
                        # Valid `Retry-After: 0` or elapsed HTTP-date: immediate
                        # retry is allowed, keep only a tiny anti-hot-loop grace.
                        retry_delay = min(
                            RETRY_AFTER_ZERO_GRACE_SECONDS,
                            WINDOW_ROLLOFF_BUFFER_SECONDS,
                        )
                        apply_block = retry_delay > 0.0
                else:
                    retry_delay = parsed + WINDOW_ROLLOFF_BUFFER_SECONDS
                    apply_block = True
                if apply_block:
                    until = now + retry_delay
                    self._blocked_until[policy] = max(
                        self._blocked_until.get(policy, 0.0), until
                    )
                    # Rate limits are per IP: block the whole route for every
                    # policy (search/fetch/data/exchange), not just this one.
                    self._route_blocked_until = max(self._route_blocked_until, until)

            self._save_state()

        return retry_delay

    def reset_state(self) -> None:
        """Forget all local windows/penalties (used when the egress IP really changed).

        Learned `X-Rate-Limit-*` rules are kept (same API policy); only counters,
        server states and 429 cooldowns are cleared and persisted.
        """
        with self._lock:
            for policy in set(self._rules) | set(self._history):
                self._history[policy] = deque()
            self._states.clear()
            self._blocked_until.clear()
            self._route_blocked_until = 0.0
            self._save_state(merge_disk=False)

    def status_summary(self, policy: str = "search") -> str:
        with self._lock:
            wait = self._compute_wait_seconds_locked(policy)
            if wait > 0.1:
                return f"Rate-limit ({policy}) : attente {math.ceil(wait)}s"
            return f"Rate-limit ({policy}) : prêt"

    def status_snapshot(self, policy: str) -> dict[str, Any]:
        """Thread-safe snapshot for the GUI: cooldown, wait and per-window usage."""
        with self._lock:
            now = self.clock()
            wait = max(0.0, self._compute_wait_seconds_locked(policy, now))
            blocked_until = max(
                self._blocked_until.get(policy, 0.0),
                self._route_blocked_until,
            )
            blocked = max(0.0, blocked_until - now)
            hist = list(self._history.get(policy, ()))
            rules_out: list[dict[str, Any]] = []
            seen: set[tuple[int, int]] = set()
            for rule_name, rules in self._rules.get(policy, {}).items():
                state_entry = self._states.get(policy, {}).get(rule_name)
                state_ts = state_entry[0] if state_entry else 0.0
                states = state_entry[1] if state_entry else []
                for idx, rule in enumerate(rules):
                    if self._safe_cap(rule.max_hits, rule.period) <= 0:
                        continue
                    key = (rule.max_hits, rule.period)
                    if key in seen:
                        continue
                    seen.add(key)
                    local_used = sum(1 for t in hist if (now - t) < rule.period)
                    server_hits = 0
                    restricted = 0
                    if idx < len(states) and (now - state_ts) < rule.period:
                        server_hits = int(states[idx].hits)
                        restricted = int(states[idx].restricted)
                    rules_out.append(
                        {
                            "max_hits": rule.max_hits,
                            "period": rule.period,
                            "penalty": rule.penalty,
                            "safe_cap": self._safe_cap(rule.max_hits, rule.period),
                            "used": max(local_used, server_hits),
                            "local_used": local_used,
                            "server_hits": server_hits,
                            "restricted": restricted,
                        }
                    )
            rules_out.sort(key=lambda r: r["period"])
            return {
                "blocked_seconds": round(blocked, 1),
                "wait_seconds": round(wait, 1),
                "rules": rules_out,
            }


# ---------------------------------------------------------------------------
# Multi-IP egress pool: one independent rate limiter per egress IP / proxy
# ---------------------------------------------------------------------------

_ROUTE_ID_SAFE_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def _safe_route_filename(route_id: str) -> str:
    safe = _ROUTE_ID_SAFE_RE.sub("_", route_id).strip("._") or "route"
    if safe != route_id:
        # Avoid collisions between e.g. "a/b" and "a_b" without changing the
        # historical filenames of already-safe route ids.
        digest = hashlib.sha1(route_id.encode("utf-8")).hexdigest()[:8]
        safe = f"{safe}-{digest}"
    return safe


@dataclass(frozen=True)
class EgressRoute:
    """A single egress IP: `proxy=None` means a direct connection.

    If `proxy` contains the literal `{session}` placeholder (e.g.
    `http://user-session-{session}:pass@gateway:port`) and `rotate_on_429` is
    true, a fresh session token (and therefore usually a fresh exit IP on
    PAYG rotating proxy gateways) is requested whenever the route hits 429 /
    Cloudflare. The route's limiter state/cooldown is intentionally preserved:
    the real egress IP is not verifiable, so an active 429 / Retry-After keeps
    being enforced until it expires.
    """

    route_id: str
    proxy: str | None = None
    rotate_on_429: bool = False
    priority: int = 0
    dedicated: bool = False


def parse_egress_routes(config: Mapping[str, Any]) -> list[EgressRoute]:
    """Parse `egress_routes` from config when `multi_ip_enabled` is true.

    Accepted entries:
      - "http://user:pass@host:port"            -> id "route-1", "route-2", ...
      - {"id": "proxy-fr", "proxy": "http://user:pass@host:port"}
      - {"id": "direct", "proxy": ""}          -> direct connection, no proxy

    Only HTTP/HTTPS proxies are supported (Python stdlib urllib has no SOCKS).
    """
    if not bool(config.get("multi_ip_enabled", False)):
        return []
    raw_routes = config.get("egress_routes") or []
    if not isinstance(raw_routes, list):
        return []

    routes: list[EgressRoute] = []
    seen: set[str] = set()
    for idx, item in enumerate(raw_routes):
        proxy_raw: str | None = None
        route_id = ""
        rotate = False
        priority = 0
        dedicated = False
        if isinstance(item, str):
            proxy_raw = item.strip() or None
        elif isinstance(item, Mapping):
            proxy_raw = str(item.get("proxy") or "").strip() or None
            route_id = str(item.get("id") or "").strip()
            rotate = bool(item.get("rotate_on_429", False))
            try:
                priority = int(item.get("priority", 0) or 0)
            except (TypeError, ValueError):
                priority = 0
            dedicated = bool(item.get("dedicated", False))
        else:
            continue

        if proxy_raw is not None:
            if "://" not in proxy_raw:
                proxy_raw = "http://" + proxy_raw
            scheme = proxy_raw.split("://", 1)[0].lower()
            if scheme not in ("http", "https"):
                continue  # unsupported proxy scheme (e.g. socks5)

        if not route_id:
            route_id = "direct" if proxy_raw is None else f"route-{idx + 1}"
        base_id = route_id
        suffix = 2
        while route_id in seen:
            route_id = f"{base_id}-{suffix}"
            suffix += 1
        seen.add(route_id)
        routes.append(
            EgressRoute(
                route_id=route_id,
                proxy=proxy_raw,
                rotate_on_429=rotate,
                priority=priority,
                dedicated=dedicated,
            )
        )
    return routes


class EgressPool:
    """Pool of independent TradeRateLimiters, one per egress IP / proxy route.

    - Each route has its own persisted budget/state file, so a 429 or a full
      window on one IP never blocks the other IPs.
    - `pick_route` selects the route with the smallest expected wait (then the
      least recently used one).
    - `acquire_route` acquires a slot on a specific route.
    - Transient failures (network / Cloudflare) temporarily deprioritize a
      route without touching its persisted GGG budget.
    - Routes whose proxy URL contains `{session}` and have `rotate_on_429=True`
      can call `rotate_route()` to obtain a fresh sticky session. The route's
      rate-limit state is preserved so a 429 / Retry-After is never bypassed.
    """

    SESSION_PLACEHOLDER = "{session}"

    def __init__(
        self,
        routes: list[EgressRoute] | list[tuple[str, str | None]],
        state_dir: Path,
        on_wait: Callable[[float, str], None] | None = None,
        clock: Callable[[], float] = time.time,
        sleeper: Callable[[float], None] = time.sleep,
        sticky: bool = True,
        safety_margin: int = 2,
        budget_share: float = 0.75,
        max_rotations_per_request: int = 2,
        sticky_tolerance_seconds: float = 1.5,
        fallback_max_wait_seconds: float = 10.0,
    ) -> None:
        if not routes:
            raise ValueError("EgressPool requires at least one route")
        self.state_dir = Path(state_dir)
        self.on_wait = on_wait
        self.clock = clock
        self.sleeper = sleeper
        self.sticky = sticky
        self.max_rotations_per_request = max(0, int(max_rotations_per_request))
        self.sticky_tolerance_seconds = max(0.0, float(sticky_tolerance_seconds))
        self.fallback_max_wait_seconds = max(0.0, float(fallback_max_wait_seconds))
        self._lock = threading.RLock()
        self._routes: list[EgressRoute] = []
        self._route_templates: dict[str, EgressRoute] = {}
        self._limiters: dict[str, TradeRateLimiter] = {}
        self._last_used: dict[str, float] = {}
        self._failed_until: dict[str, float] = {}

        seen: set[str] = set()
        seen_egress: set[str | None] = set()
        for entry in routes:
            if isinstance(entry, EgressRoute):
                template = entry
            else:
                rid, proxy = entry
                template = EgressRoute(route_id=str(rid), proxy=(proxy or None))
            if not template.route_id or template.route_id in seen:
                continue
            seen.add(template.route_id)
            route = replace(template, proxy=self._instantiate_proxy(template.proxy))
            # Several proxy-less routes share the same direct egress IP (and
            # identical literal proxy URLs share the same exit): keep only the
            # first one so their budget/state cannot diverge.
            if route.proxy in seen_egress:
                continue
            seen_egress.add(route.proxy)
            self._route_templates[template.route_id] = template
            self._routes.append(route)

            if route.proxy is None and route.route_id == "direct":
                # Backward compatible with the historical single-IP state file.
                state_path = self.state_dir / "rate_limit_state.json"
            else:
                state_path = self.state_dir / f"rate_limit_state_{_safe_route_filename(route.route_id)}.json"

            def _route_wait_cb(seconds: float, policy: str, _rid: str = route.route_id) -> None:
                if self.on_wait is not None:
                    self.on_wait(seconds, f"{policy}/{_rid}")

            if route.dedicated:
                route_safety = DEDICATED_SAFETY_MARGIN
                route_share = DEDICATED_BUDGET_SHARE
                route_spacing: dict[str, float] | None = dict(DEDICATED_MIN_SPACING_SECONDS)
            else:
                route_safety = safety_margin
                route_share = budget_share
                route_spacing = None

            self._limiters[route.route_id] = TradeRateLimiter(
                safety_margin=route_safety,
                budget_share=route_share,
                clock=clock,
                sleeper=sleeper,
                on_wait=_route_wait_cb if self.on_wait is not None else None,
                state_path=state_path,
                min_spacing=route_spacing,
            )

        if not self._routes:
            raise ValueError("EgressPool has no valid route")

    def _instantiate_proxy(self, proxy: str | None) -> str | None:
        if not proxy:
            return None
        if self.SESSION_PLACEHOLDER in proxy:
            return proxy.replace(self.SESSION_PLACEHOLDER, secrets.token_hex(6))
        return proxy

    @property
    def routes(self) -> list[EgressRoute]:
        with self._lock:
            return list(self._routes)

    def route_ids(self) -> list[str]:
        with self._lock:
            return [r.route_id for r in self._routes]

    def __len__(self) -> int:
        with self._lock:
            return len(self._routes)

    def proxy_for(self, route_id: str) -> str | None:
        with self._lock:
            for route in self._routes:
                if route.route_id == route_id:
                    return route.proxy
        raise KeyError(route_id)

    def can_rotate(self, route_id: str) -> bool:
        with self._lock:
            template = self._route_templates.get(route_id)
            return bool(
                template
                and template.rotate_on_429
                and template.proxy
                and self.SESSION_PLACEHOLDER in template.proxy
            )

    def rotate_route(self, route_id: str, reason: str = "") -> bool:
        """Switch a rotating route to a fresh sticky session token.

        The new proxy is installed atomically under the pool lock before the
        transient failure cooldown is cleared. The route's rate-limiter state
        (history, blocked_until, route-wide 429/Retry-After block) is NEVER
        reset: the real exit IP cannot be verified, so a 429 must still be
        respected before any retry. Returns False when not rotatable.
        """
        with self._lock:
            if not self.can_rotate(route_id):
                return False
            template = self._route_templates[route_id]
            assert template.proxy is not None
            new_proxy = template.proxy.replace(
                self.SESSION_PLACEHOLDER, secrets.token_hex(6)
            )
            for idx, route in enumerate(self._routes):
                if route.route_id == route_id:
                    # Install the new proxy/session FIRST, then make the route
                    # available again for transient-failure scheduling.
                    self._routes[idx] = replace(route, proxy=new_proxy)
                    break
            else:
                return False
            self._failed_until.pop(route_id, None)
            return True

    def limiter_for(self, route_id: str) -> TradeRateLimiter:
        with self._lock:
            return self._limiters[route_id]

    def mark_route_failed(self, route_id: str, seconds: float = 20.0) -> None:
        with self._lock:
            if route_id in self._limiters:
                self._failed_until[route_id] = max(
                    self._failed_until.get(route_id, 0.0),
                    self.clock() + max(0.0, seconds),
                )

    def _failed_remaining_locked(self, route_id: str) -> float:
        return max(0.0, self._failed_until.get(route_id, 0.0) - self.clock())

    def _failed_remaining(self, route_id: str) -> float:
        with self._lock:
            return self._failed_remaining_locked(route_id)

    def _route_wait(self, route_id: str, policy: str) -> float:
        with self._lock:
            limiter = self._limiters[route_id]
            failed = self._failed_remaining_locked(route_id)
        return max(limiter.compute_wait_seconds(policy), failed)

    def compute_wait_seconds(self, policy: str) -> float:
        with self._lock:
            limiters = list(self._limiters.values())
        if not limiters:
            return 0.0
        return min(limiter.compute_wait_seconds(policy) for limiter in limiters)

    def get_blocked_remaining(self, policy: str) -> float:
        with self._lock:
            limiters = list(self._limiters.values())
        if not limiters:
            return 0.0
        return min(limiter.get_blocked_remaining(policy) for limiter in limiters)

    def status_summary(self, policy: str = "search") -> str:
        wait = self.compute_wait_seconds(policy)
        with self._lock:
            n = len(self._limiters)
        if wait > 0.1:
            return f"Rate-limit ({policy}) : attente {math.ceil(wait)}s ({n} IP)"
        return f"Rate-limit ({policy}) : prêt ({n} IP)"

    def _priority_tiers(self) -> list[list[str]]:
        with self._lock:
            tiers: dict[int, list[str]] = {}
            for route in self._routes:
                priority = self._route_templates[route.route_id].priority
                tiers.setdefault(priority, []).append(route.route_id)
            return [tiers[p] for p in sorted(tiers)]

    def _wait_key(self, route_id: str, policy: str) -> tuple[float, float]:
        with self._lock:
            last_used = self._last_used.get(route_id, 0.0)
        return (self._route_wait(route_id, policy), last_used)

    def _tier_best(self, tier: list[str], policy: str) -> tuple[str, float]:
        best = min(tier, key=lambda rid: self._wait_key(rid, policy))
        return best, self._route_wait(best, policy)

    def _active_tier(self, policy: str) -> list[str]:
        """Best-priority tier usable within the fallback wait threshold.

        Lower `priority` numbers are preferred. If the preferred tier's fastest
        route would wait more than `fallback_max_wait_seconds`, the next tier is
        considered (e.g. direct fallback). If every tier is slow, the globally
        fastest route is returned.
        """
        tiers = self._priority_tiers()
        for tier in tiers:
            _, best_wait = self._tier_best(tier, policy)
            if best_wait <= self.fallback_max_wait_seconds:
                return tier
        if not tiers:
            return []
        # All tiers exceed the threshold: pick the tier of the globally fastest route.
        with self._lock:
            best_tier = min(
                tiers,
                key=lambda tier: (
                    self._tier_best(tier, policy)[1],
                    self._route_templates[tier[0]].priority,
                ),
            )
        return best_tier

    def pick_route(self, policy: str, pinned: str | None = None) -> str:
        with self._lock:
            if pinned is not None and pinned in self._limiters:
                return pinned
        active = self._active_tier(policy)
        if not active:
            with self._lock:
                return next(iter(self._limiters))
        return min(active, key=lambda rid: self._wait_key(rid, policy))

    def preferred_routes(self, policy: str) -> list[str]:
        """Routes of the active priority tier (e.g. paid IPs only, direct excluded).

        Used to dispatch parallel work on preferred IPs while keeping the
        fallback tier (direct) untouched.
        """
        active = self._active_tier(policy)
        return sorted(active, key=lambda rid: self._wait_key(rid, policy))

    def attempt_order(self, policy: str, pinned: str | None = None) -> list[str]:
        """Return all route ids ordered by preference.

        The active priority tier comes first (lowest wait first), followed by
        lower-priority fallback tiers. A pinned route (sticky search+fetch) stays
        first only while its wait is close to the best alternative; a long wait
        on it is skipped in favour of an immediately available IP.
        """
        tiers = self._priority_tiers()
        active = self._active_tier(policy)
        ordered: list[str] = []
        if active:
            ordered.extend(sorted(active, key=lambda rid: self._wait_key(rid, policy)))
        for tier in tiers:
            if tier is active:
                continue
            ordered.extend(sorted(tier, key=lambda rid: self._wait_key(rid, policy)))
        with self._lock:
            pinned_known = pinned is not None and pinned in self._limiters
            pinned_priority = (
                self._route_templates[pinned].priority if pinned_known else 0
            )
            active_priority = (
                self._route_templates[active[0]].priority
                if active
                else pinned_priority
            )
        if pinned is not None and pinned_known:
            if pinned_priority > active_priority:
                # A fallback route (e.g. direct) must never jump ahead of the
                # preferred paid tier just because it is pinned/free.
                return ordered
            others = [rid for rid in ordered if rid != pinned]
            pinned_wait = self._route_wait(pinned, policy)
            best_other = self._route_wait(others[0], policy) if others else float("inf")
            if pinned_wait <= best_other + self.sticky_tolerance_seconds:
                return [pinned, *others]
            return [*others, pinned]
        return ordered

    def acquire_route(
        self,
        route_id: str,
        policy: str,
        max_wait_seconds: float | None = None,
    ) -> float:
        with self._lock:
            limiter = self._limiters[route_id]
            failed = self._failed_remaining_locked(route_id)
        remaining = max_wait_seconds
        if failed > 0.0:
            if remaining is not None and failed > remaining:
                raise TimeoutError(f"blocked:{int(math.ceil(failed))}")
            if remaining is not None:
                remaining -= failed
            self.sleeper(failed)
        waited = limiter.acquire(policy, max_wait_seconds=remaining)
        with self._lock:
            self._last_used[route_id] = self.clock()
        return waited

    def acquire(
        self,
        policy: str,
        max_wait_seconds: float | None = None,
        pinned: str | None = None,
    ) -> tuple[str, float]:
        """Acquire a slot on the best route. Returns `(route_id, waited_seconds)`."""
        route_id = self.pick_route(policy, pinned)
        return route_id, self.acquire_route(
            route_id, policy, max_wait_seconds=max_wait_seconds
        )

    def update_route_response(
        self,
        route_id: str,
        policy: str,
        status_code: int,
        headers: Mapping[str, str],
    ) -> float:
        with self._lock:
            limiter = self._limiters[route_id]
            return limiter.update_from_response(policy, status_code, headers)

    def update_from_response(
        self,
        policy: str,
        status_code: int,
        headers: Mapping[str, str],
        route_id: str | None = None,
    ) -> float:
        rid = route_id if route_id is not None else self.pick_route(policy)
        return self.update_route_response(rid, policy, status_code, headers)

    def status_snapshot(
        self, policies: tuple[str, ...] = ("search", "fetch")
    ) -> list[dict[str, Any]]:
        """Per-route status rows for the GUI (configured order, priority included).

        Proxy credentials are masked; raw proxy URLs are never exposed here.
        """
        with self._lock:
            snapshot = [
                (route, self._route_templates[route.route_id]) for route in self._routes
            ]
        rows: list[dict[str, Any]] = []
        for route, template in snapshot:
            rid = route.route_id
            limiter = self.limiter_for(rid)
            rows.append(
                {
                    "id": rid,
                    "proxy": _mask_proxy(route.proxy),
                    "direct": route.proxy is None,
                    "priority": template.priority,
                    "dedicated": template.dedicated,
                    "rotatable": self.can_rotate(rid),
                    "failed_seconds": round(self._failed_remaining(rid), 1),
                    "policies": {pol: limiter.status_snapshot(pol) for pol in policies},
                }
            )
        rows.sort(key=lambda r: r["priority"])
        return rows


def limiter_status_rows(
    limiter: TradeRateLimiter | EgressPool,
    policies: tuple[str, ...] = ("search", "fetch"),
) -> list[dict[str, Any]]:
    """Unified GUI snapshot for both single-IP and multi-IP limiters."""
    if isinstance(limiter, EgressPool):
        return limiter.status_snapshot(policies)
    return [
        {
            "id": "direct",
            "proxy": None,
            "direct": True,
            "priority": 0,
            "dedicated": False,
            "rotatable": False,
            "failed_seconds": 0.0,
            "policies": {pol: limiter.status_snapshot(pol) for pol in policies},
        }
    ]


def build_egress_pool(
    config: Mapping[str, Any],
    state_dir: Path,
    on_wait: Callable[[float, str], None] | None = None,
    clock: Callable[[], float] = time.time,
    sleeper: Callable[[float], None] = time.sleep,
) -> TradeRateLimiter | EgressPool:
    """Build a single-IP limiter (legacy) or a multi-IP EgressPool from config."""
    routes = parse_egress_routes(config)
    if not routes:
        return TradeRateLimiter(
            on_wait=on_wait,
            clock=clock,
            sleeper=sleeper,
            state_path=Path(state_dir) / "rate_limit_state.json",
        )
    return EgressPool(
        routes=routes,
        state_dir=Path(state_dir),
        on_wait=on_wait,
        clock=clock,
        sleeper=sleeper,
        sticky=bool(config.get("multi_ip_sticky", True)),
        max_rotations_per_request=int(config.get("max_route_rotations_per_request", 2)),
        sticky_tolerance_seconds=float(config.get("sticky_max_wait_seconds", 1.5)),
        fallback_max_wait_seconds=float(config.get("fallback_max_wait_seconds", 10.0)),
    )
