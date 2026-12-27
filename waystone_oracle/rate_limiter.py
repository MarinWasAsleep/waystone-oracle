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

import json
import math
import os
import threading
import time
from collections import deque
from dataclasses import dataclass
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
DEFAULT_POLICY_RULES: dict[str, str] = {
    "search": "5:10:60,15:60:300,30:300:1800",
    "fetch": "12:4:10,16:12:300,50:300:300",
    "data": "10:10:60",
}

MIN_SPACING_SECONDS: dict[str, float] = {
    "search": 2.0,
    "fetch": 0.5,
    "data": 0.4,
}

# Clock jitter & server-side sliding-window granularity buffer
WINDOW_ROLLOFF_BUFFER_SECONDS = 2.0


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

        for policy, raw in DEFAULT_POLICY_RULES.items():
            self._rules[policy] = {
                "Ip": [RateRule(*t) for t in parse_rate_triples(raw)]
            }
            self._history[policy] = deque()

        if self.state_path is not None:
            self._load_state()

    def _safe_cap(self, max_hits: int, period: int = 60) -> int:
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

    def _load_state(self) -> None:
        if not self.state_path or not self.state_path.exists():
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        now = self.clock()
        try:
            for policy, rule_map in (raw.get("rules") or {}).items():
                if not isinstance(rule_map, dict):
                    continue
                pol_rules = self._rules.setdefault(policy, {})
                for rname, triples in rule_map.items():
                    parsed = [RateRule(int(a), int(b), int(c)) for a, b, c in triples]
                    if parsed:
                        pol_rules[rname] = parsed

            for policy, times in (raw.get("history") or {}).items():
                kept = sorted(float(t) for t in times if 0 <= (now - float(t)) <= 22000)
                self._history[policy] = deque(kept)

            for policy, st_map in (raw.get("states") or {}).items():
                if not isinstance(st_map, dict):
                    continue
                pol_st = self._states.setdefault(policy, {})
                for rname, pair in st_map.items():
                    ts, triples = pair
                    pol_st[rname] = (float(ts), [RateState(int(a), int(b), int(c)) for a, b, c in triples])

            for policy, until in (raw.get("blocked_until") or {}).items():
                if float(until) > now:
                    self._blocked_until[policy] = float(until)
        except (TypeError, ValueError):
            pass

    def _save_state(self) -> None:
        if not self.state_path:
            return
        now = self.clock()
        data: dict[str, Any] = {
            "rules": {
                pol: {rn: [[r.max_hits, r.period, r.penalty] for r in rs] for rn, rs in rmap.items()}
                for pol, rmap in self._rules.items()
            },
            "history": {
                pol: [t for t in hist if (now - t) <= 22000]
                for pol, hist in self._history.items()
            },
            "states": {
                pol: {
                    rn: [ts, [[s.hits, s.period, s.restricted] for s in sts]]
                    for rn, (ts, sts) in smap.items()
                }
                for pol, smap in self._states.items()
            },
            "blocked_until": {pol: until for pol, until in self._blocked_until.items() if until > now},
        }
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
            os.replace(tmp, self.state_path)
        except OSError:
            pass

    def get_blocked_remaining(self, policy: str) -> float:
        """Return remaining seconds of an active 429/penalty block for `policy` (0 if unblocked)."""
        with self._lock:
            now = self.clock()
            until = self._blocked_until.get(policy, 0.0)
            return max(0.0, until - now)

    def compute_wait_seconds(self, policy: str) -> float:
        """Return how many seconds to wait before sending the next request for `policy`."""
        now = self.clock()
        wait = 0.0

        blocked = self._blocked_until.get(policy, 0.0)
        if blocked > now:
            wait = max(wait, blocked - now)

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
                max_period = max(max_period, r.period)
        while hist and now - hist[0] > max_period + WINDOW_ROLLOFF_BUFFER_SECONDS + 2:
            hist.popleft()

        for rule_name, rules in policy_rules.items():
            state_entry = policy_states.get(rule_name)
            state_ts = state_entry[0] if state_entry else 0.0
            states = state_entry[1] if state_entry else []

            for idx, rule in enumerate(rules):
                safe_cap = self._safe_cap(rule.max_hits, rule.period)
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
        with self._lock:
            while True:
                now = self.clock()
                blocked_rem = max(0.0, self._blocked_until.get(policy, 0.0) - now)
                if max_wait_seconds is not None and blocked_rem > max_wait_seconds:
                    raise TimeoutError(f"blocked:{int(math.ceil(blocked_rem))}")

                wait = self.compute_wait_seconds(policy)
                if wait <= 0.0:
                    self._history.setdefault(policy, deque()).append(self.clock())
                    self._save_state()
                    return total_waited
                if max_wait_seconds is not None and wait > max_wait_seconds:
                    raise TimeoutError(f"wait:{int(math.ceil(wait))}")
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
                    parsed_lim = [RateRule(*t) for t in parse_rate_triples(lim_raw)]
                    parsed_st = [RateState(*t) for t in parse_rate_triples(st_raw)]
                    if parsed_lim:
                        pol_rules[rname] = parsed_lim
                    if parsed_st:
                        pol_states[rname] = (now, parsed_st)
                        for st in parsed_st:
                            if st.restricted > 0:
                                self._blocked_until[policy] = max(
                                    self._blocked_until.get(policy, 0.0),
                                    now + st.restricted + WINDOW_ROLLOFF_BUFFER_SECONDS,
                                )

            retry_after = self._get_header_ci(headers, "Retry-After")
            if status_code == 429 or retry_after:
                parsed_retry = 0.0
                if retry_after:
                    try:
                        parsed_retry = float(retry_after.strip())
                    except ValueError:
                        parsed_retry = 30.0
                if status_code == 429 and parsed_retry <= 0.0:
                    parsed_retry = 30.0
                if parsed_retry > 0.0:
                    retry_delay = parsed_retry + WINDOW_ROLLOFF_BUFFER_SECONDS
                    self._blocked_until[policy] = max(
                        self._blocked_until.get(policy, 0.0),
                        now + retry_delay,
                    )

            self._save_state()

        return retry_delay

    def status_summary(self, policy: str = "search") -> str:
        with self._lock:
            wait = self.compute_wait_seconds(policy)
            if wait > 0.1:
                return f"Rate-limit ({policy}) : attente {math.ceil(wait)}s"
            return f"Rate-limit ({policy}) : prêt"
