"""Audit regression tests for rate_limiter.py (no live network/API calls)."""

from __future__ import annotations

import json
import threading
from email.utils import formatdate
from pathlib import Path

import pytest

from waystone_oracle.rate_limiter import (
    EgressPool,
    RateRule,
    TradeRateLimiter,
    limiter_status_rows,
    parse_egress_routes,
    parse_retry_after_seconds,
)


def test_parse_retry_after_zero_and_past_date_are_valid_zero() -> None:
    assert parse_retry_after_seconds("0") == 0.0
    assert parse_retry_after_seconds("0.0") == 0.0
    assert parse_retry_after_seconds("2.5") == 2.5
    assert parse_retry_after_seconds(None) is None
    assert parse_retry_after_seconds("") is None
    assert parse_retry_after_seconds("not-a-date") is None

    past = formatdate(900.0, usegmt=True)
    assert parse_retry_after_seconds(past, now_wall=10_000.0) == 0.0

    future = formatdate(1_000_120.0, usegmt=True)
    parsed = parse_retry_after_seconds(future, now_wall=1_000_000.0)
    assert parsed == pytest.approx(120.0, abs=1.0)


def test_429_retry_after_zero_is_valid_while_missing_or_invalid_falls_back_600() -> None:
    now = [1000.0]
    limiter = TradeRateLimiter(clock=lambda: now[0], sleeper=lambda _dt: None)
    delay = limiter.update_from_response("search", 429, {"Retry-After": "0"})
    assert 0.0 <= delay <= 1.0
    assert limiter.get_blocked_remaining("search") <= 1.0
    assert limiter.get_blocked_remaining("fetch") <= 1.0

    for headers in ({}, {"Retry-After": "garbage"}, {"Retry-After": "-5"}):
        lim2 = TradeRateLimiter(clock=lambda: now[0], sleeper=lambda _dt: None)
        delay2 = lim2.update_from_response("search", 429, headers)
        assert delay2 >= 600.0
        assert lim2.get_blocked_remaining("search") >= 600.0
        assert lim2.get_blocked_remaining("fetch") >= 600.0
        with pytest.raises(TimeoutError):
            lim2.acquire("fetch", max_wait_seconds=1.0)


def test_retry_after_http_date_uses_same_clock_as_blocked_until() -> None:
    now = [1_000_000.0]
    limiter = TradeRateLimiter(clock=lambda: now[0], sleeper=lambda _dt: None)
    header = formatdate(now[0] + 120.0, usegmt=True)
    delay = limiter.update_from_response("search", 429, {"Retry-After": header})
    assert 121.0 <= delay <= 123.0
    assert delay < 600.0
    assert limiter.get_blocked_remaining("data") == pytest.approx(delay, abs=0.5)


def test_429_blocks_all_policies_on_route_and_persists(tmp_path: Path) -> None:
    now = [1000.0]
    state_file = tmp_path / "rate_limit_state.json"
    limiter = TradeRateLimiter(
        clock=lambda: now[0], sleeper=lambda _dt: None, state_path=state_file
    )
    limiter.update_from_response("search", 429, {"Retry-After": "60"})

    for policy in ("search", "fetch", "data", "exchange"):
        assert limiter.get_blocked_remaining(policy) >= 60.0
        assert limiter.compute_wait_seconds(policy) >= 60.0
        with pytest.raises(TimeoutError):
            limiter.acquire(policy, max_wait_seconds=1.0)

    raw = json.loads(state_file.read_text(encoding="utf-8"))
    assert raw["route_blocked_until"] >= 1060.0
    assert raw["blocked_until"]["search"] >= 1060.0

    reloaded = TradeRateLimiter(
        clock=lambda: now[0], sleeper=lambda _dt: None, state_path=state_file
    )
    assert reloaded.get_blocked_remaining("exchange") >= 60.0
    with pytest.raises(TimeoutError):
        reloaded.acquire("fetch", max_wait_seconds=1.0)

    # Any Retry-After header (even on a 200) blocks the whole route for all policies.
    now[0] += 1000.0
    limiter.update_from_response("data", 200, {"Retry-After": "30"})
    assert limiter.get_blocked_remaining("search") >= 30.0
    assert limiter.get_blocked_remaining("exchange") >= 30.0


def test_rotation_preserves_block_and_history(tmp_path: Path) -> None:
    now = [1000.0]
    routes = parse_egress_routes(
        {
            "multi_ip_enabled": True,
            "egress_routes": [
                {
                    "id": "rot",
                    "proxy": "http://u-session-{session}:p@gw:8080",
                    "rotate_on_429": True,
                }
            ],
        }
    )
    pool = EgressPool(
        routes,
        tmp_path,
        clock=lambda: now[0],
        sleeper=lambda _dt: None,
    )
    first_proxy = pool.proxy_for("rot")
    pool.acquire_route("rot", "search")
    history_before = list(pool.limiter_for("rot")._history["search"])
    pool.update_route_response("rot", "search", 429, {"Retry-After": "60"})

    assert pool.rotate_route("rot", "429") is True
    second_proxy = pool.proxy_for("rot")
    assert second_proxy is not None
    assert second_proxy != first_proxy
    assert "{session}" not in second_proxy

    limiter = pool.limiter_for("rot")
    assert limiter._history["search"] == pytest.approx(history_before)
    for policy in ("search", "fetch", "data", "exchange"):
        assert limiter.get_blocked_remaining(policy) >= 60.0
    with pytest.raises(TimeoutError):
        pool.acquire_route("rot", "fetch", max_wait_seconds=1.0)

    raw = json.loads(
        (tmp_path / "rate_limit_state_rot.json").read_text(encoding="utf-8")
    )
    assert raw["route_blocked_until"] >= 1060.0


def test_rotate_route_is_atomic_under_concurrent_readers(tmp_path: Path) -> None:
    routes = parse_egress_routes(
        {
            "multi_ip_enabled": True,
            "egress_routes": [
                {
                    "id": "rot",
                    "proxy": "http://u-session-{session}:p@gw:8080",
                    "rotate_on_429": True,
                }
            ],
        }
    )
    pool = EgressPool(routes, tmp_path)
    errors: list[BaseException] = []
    observed: list[list[str | None]] = []
    barrier = threading.Barrier(5)

    def rotator() -> None:
        try:
            barrier.wait(timeout=3.0)
            for _ in range(10):
                assert pool.rotate_route("rot", "test") is True
        except BaseException as exc:  # pragma: no cover - failure path
            errors.append(exc)

    def reader() -> None:
        local: list[str | None] = []
        try:
            barrier.wait(timeout=3.0)
            for _ in range(50):
                proxy = pool.proxy_for("rot")
                assert proxy and "{session}" not in proxy
                local.append(proxy)
        except BaseException as exc:  # pragma: no cover - failure path
            errors.append(exc)
        finally:
            observed.append(local)

    threads = [threading.Thread(target=rotator) for _ in range(2)] + [
        threading.Thread(target=reader) for _ in range(3)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5.0)
    assert not errors
    assert len(observed) == 3
    assert len(pool.proxy_for("rot") or "") > 0


def test_shared_state_file_stale_save_preserves_other_instance_block(
    tmp_path: Path,
) -> None:
    state_file = tmp_path / "rate_limit_state.json"
    now = [999.0]
    limiter_a = TradeRateLimiter(
        clock=lambda: now[0], sleeper=lambda _dt: None, state_path=state_file
    )
    limiter_b = TradeRateLimiter(
        clock=lambda: now[0], sleeper=lambda _dt: None, state_path=state_file
    )

    limiter_b.acquire("fetch")
    now[0] = 1000.0
    limiter_a.acquire("exchange")
    limiter_a.update_from_response("search", 429, {"Retry-After": "600"})
    assert limiter_b._route_blocked_until == 0.0

    # Simulate a stale worker writing its own state after A's 429: the save
    # must re-read/merge the disk state instead of erasing A's 600s block.
    with limiter_b._lock:
        limiter_b._save_state()

    raw = json.loads(state_file.read_text(encoding="utf-8"))
    assert raw["blocked_until"]["search"] >= 1600.0
    assert raw["route_blocked_until"] >= 1600.0
    assert 999.0 in raw["history"]["fetch"]
    assert 1000.0 in raw["history"]["exchange"]

    # B now respects A's block on every policy, as does a freshly loaded instance.
    assert limiter_b.get_blocked_remaining("fetch") >= 600.0
    with pytest.raises(TimeoutError):
        limiter_b.acquire("fetch", max_wait_seconds=1.0)
    limiter_c = TradeRateLimiter(
        clock=lambda: now[0], sleeper=lambda _dt: None, state_path=state_file
    )
    assert limiter_c.get_blocked_remaining("exchange") >= 600.0
    with pytest.raises(TimeoutError):
        limiter_c.acquire("data", max_wait_seconds=1.0)


def test_state_file_merge_keeps_newest_states_and_history_union(
    tmp_path: Path,
) -> None:
    state_file = tmp_path / "rate_limit_state.json"
    state_file.write_text(
        json.dumps(
            {
                "history": {"fetch": [999.0, 1000.0]},
                "states": {"search": {"Ip": [995.0, [[3, 10, 0], [2, 60, 0]]]}},
                "blocked_until": {"search": 1100.0},
                "route_blocked_until": 1200.0,
            }
        ),
        encoding="utf-8",
    )
    now = [1000.0]
    limiter = TradeRateLimiter(
        clock=lambda: now[0], sleeper=lambda _dt: None, state_path=state_file
    )
    limiter.update_from_response(
        "search",
        200,
        {
            "X-Rate-Limit-Rules": "Ip",
            "X-Rate-Limit-Ip": "5:10:60,15:60:300",
            "X-Rate-Limit-Ip-State": "1:10:0,1:60:0",
        },
    )
    raw = json.loads(state_file.read_text(encoding="utf-8"))
    states = raw["states"]["search"]["Ip"][1]
    # The newer server response wins: stale higher counts must not stick.
    assert states[0][0] == 1
    assert states[1][0] == 1
    assert raw["blocked_until"]["search"] >= 1100.0
    assert raw["route_blocked_until"] >= 1200.0
    assert 999.0 in raw["history"]["fetch"]
    assert 1000.0 in raw["history"]["fetch"]


def test_concurrent_shared_state_saves_use_unique_tmp_files(tmp_path: Path) -> None:
    state_file = tmp_path / "rate_limit_state.json"
    limiters = [TradeRateLimiter(state_path=state_file) for _ in range(4)]
    barrier = threading.Barrier(len(limiters))
    errors: list[BaseException] = []

    def worker(limiter: TradeRateLimiter) -> None:
        try:
            barrier.wait(timeout=3.0)
            for _ in range(15):
                limiter.update_from_response("fetch", 200, {})
        except BaseException as exc:  # pragma: no cover - failure path
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(lim,)) for lim in limiters]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5.0)
    assert not errors
    assert isinstance(json.loads(state_file.read_text(encoding="utf-8")), dict)
    assert list(tmp_path.glob("*.tmp")) == []


def test_default_rules_include_long_windows_and_reject_malformed_rules() -> None:
    limiter = TradeRateLimiter()
    search_rules = [
        (r.max_hits, r.period, r.penalty)
        for r in limiter._rules["search"]["Ip"]
    ]
    fetch_rules = [
        (r.max_hits, r.period, r.penalty)
        for r in limiter._rules["fetch"]["Ip"]
    ]
    assert (600, 21600, 3600) in search_rules
    assert (1000, 21600, 1800) in fetch_rules

    assert limiter._safe_cap(0, 60) <= 0
    assert limiter._safe_cap(-5, 21600) <= 0
    assert limiter._safe_cap(10, 0) <= 0

    limiter._rules["data"]["Ip"] = [RateRule(0, 10, 60), RateRule(-1, 60, 300)]
    assert limiter.compute_wait_seconds("data") == 0.0

    limiter.update_from_response(
        "data",
        200,
        {
            "X-Rate-Limit-Rules": "Ip",
            "X-Rate-Limit-Ip": "0:10:60,-1:60:300,5:10:60",
        },
    )
    assert limiter._rules["data"]["Ip"]
    assert all(
        r.max_hits > 0 and r.period > 0
        for r in limiter._rules["data"]["Ip"]
    )
    assert limiter.compute_wait_seconds("data") == 0.0


def test_status_snapshot_masks_proxy_and_dedups_duplicate_egress(
    tmp_path: Path,
) -> None:
    routes = parse_egress_routes(
        {
            "multi_ip_enabled": True,
            "egress_routes": [
                {"id": "direct", "proxy": "", "priority": 10},
                {"id": "direct-2", "proxy": "", "priority": 10},
                {
                    "id": "isp-1",
                    "proxy": "http://alice:TopSecret@203.0.113.10:50100",
                    "priority": 1,
                },
                {
                    "id": "isp-dup",
                    "proxy": "http://alice:TopSecret@203.0.113.10:50100",
                    "priority": 1,
                },
            ],
        }
    )
    pool = EgressPool(routes, tmp_path)
    assert pool.route_ids() == ["direct", "isp-1"]

    rows = limiter_status_rows(pool)
    dumped = json.dumps(rows)
    assert "TopSecret" not in dumped
    assert "alice" not in dumped
    assert any(
        row["id"] == "isp-1"
        and "203.0.113.10:50100" in str(row["proxy"])
        for row in rows
    )
