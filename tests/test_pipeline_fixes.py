"""Focused regression tests for the data-pipeline audit fixes."""

from __future__ import annotations

import copy
import http.client
import json
import threading
import time
import urllib.request
from email.utils import formatdate
from pathlib import Path
from typing import Any

import pytest

from waystone_oracle.config import DEFAULT_CONFIG
from waystone_oracle.models import (
    BucketKey,
    ComparableListing,
    PriceEstimate,
    PriceTier,
    WaystoneItem,
    WaystoneStats,
)
from waystone_oracle.rate_limiter import (
    TradeRateLimiter,
    build_egress_pool,
    limiter_status_rows,
    parse_retry_after_seconds,
)
from waystone_oracle.market_store import MarketStore, bucket_key_from_quote_row
from waystone_oracle.pricing import (
    WaystonePricer,
    base_anchor_keys,
    build_site_bucket_key,
)
from waystone_oracle.rate_limiter import EgressPool
from waystone_oracle.scan_snapshot import load_scan_snapshot, save_scan_snapshot
from waystone_oracle.trade_client import (
    TRADE2_API_BASE,
    CurrencyRates,
    Trade2ApiError,
    Trade2Client,
    Trade2Metadata,
    resolve_map_filters,
)

LEAGUE = "Conquerors of Wraeclast"


class NoLimitLimiter:
    def acquire(self, policy: str, max_wait_seconds: float | None = None) -> float:
        return 0.0

    def update_from_response(
        self, policy: str, status_code: int, headers: dict[str, str]
    ) -> float:
        return 0.0


def _metadata_payloads() -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    leagues = [{"id": LEAGUE}, {"id": "Standard"}]
    filters = [
        {
            "id": "map_filters",
            "title": "Endgame Filters",
            "filters": [
                {"id": "map_tier", "text": "Waystone Tier"},
                {"id": "map_revives", "text": "Waystone Revives"},
                {"id": "map_ir", "text": "Waystone IIR"},
                {"id": "map_pack", "text": "Waystone Packsize"},
                {"id": "map_eff", "text": "Monster Effectiveness"},
                {"id": "map_mrar", "text": "Monster Rarity"},
                {"id": "map_drop", "text": "Waystone Drop Chance"},
            ],
        }
    ]
    stats: list[dict[str, Any]] = [{"id": "explicit", "entries": []}]
    return leagues, filters, stats


def _json_response(payload: Any, status: int = 200) -> tuple[int, dict[str, str], bytes]:
    return status, {}, json.dumps(payload).encode("utf-8")


# ---------------------------------------------------------------------------
# 1. Rate limiter: sleep outside lock + 429 fallback + state load robustness
# ---------------------------------------------------------------------------


def test_acquire_sleeps_without_holding_lock_and_status_snapshot_is_not_blocked() -> None:
    clock = [1000.0]
    started = threading.Event()
    release = threading.Event()

    def sleeper(dt: float) -> None:
        started.set()
        assert release.wait(3.0)
        clock[0] += dt + 1.0

    limiter = TradeRateLimiter(
        clock=lambda: clock[0],
        sleeper=sleeper,
        min_spacing={"search": 30.0},
    )
    limiter.acquire("search")  # records first timestamp

    result: dict[str, Any] = {}

    def acquire_worker() -> None:
        result["waited"] = limiter.acquire("search")

    worker = threading.Thread(target=acquire_worker)
    worker.start()
    assert started.wait(1.0), "worker should enter sleeper"

    # While the worker sleeps, status/compute must complete without waiting for it.
    snapshot: dict[str, Any] = {}

    def status_worker() -> None:
        snapshot["snapshot"] = limiter.status_snapshot("search")
        snapshot["wait"] = limiter.compute_wait_seconds("search")
        snapshot["summary"] = limiter.status_summary("search")

    st = threading.Thread(target=status_worker)
    st.start()
    st.join(timeout=1.0)
    assert not st.is_alive(), "status snapshot deadlocked behind sleeping acquire()"
    assert snapshot["wait"] > 0
    assert snapshot["snapshot"]["wait_seconds"] > 0

    release.set()
    worker.join(timeout=3.0)
    assert not worker.is_alive()
    assert result["waited"] >= 30.0


def test_429_missing_or_invalid_retry_after_falls_back_to_600_seconds() -> None:
    now = [1000.0]
    limiter = TradeRateLimiter(clock=lambda: now[0], sleeper=lambda _dt: None)
    delay = limiter.update_from_response("search", 429, {})
    assert delay >= 600.0
    assert limiter.get_blocked_remaining("search") >= 600.0

    now2 = [1000.0]
    limiter2 = TradeRateLimiter(clock=lambda: now2[0], sleeper=lambda _dt: None)
    delay2 = limiter2.update_from_response("search", 429, {"Retry-After": "not-a-date"})
    assert delay2 >= 600.0
    assert limiter2.get_blocked_remaining("search") >= 600.0

    # HTTP-date Retry-After is parsed relative to wall clock.
    future = formatdate(time.time() + 120.0, usegmt=True)
    parsed = parse_retry_after_seconds(future)
    assert parsed is not None and 100.0 <= parsed <= 125.0


def test_rate_limiter_state_load_survives_malformed_triples(tmp_path: Path) -> None:
    state_path = tmp_path / "rate_limit_state.json"
    state_path.write_text(
        json.dumps(
            {
                "rules": {"search": {"Ip": [[5, 10, 60], ["bad"], [1, "x", 3]]}},
                "history": {"search": [1000.0, "bad", None]},
                "states": {"search": {"Ip": [1000.0, [[3, 10, 0], ["x", 1, 2]]]}},
                "blocked_until": {"search": 1600.0, "fetch": "oops"},
            }
        ),
        encoding="utf-8",
    )
    limiter = TradeRateLimiter(clock=lambda: 1000.0, state_path=state_path)
    assert limiter.get_blocked_remaining("search") == pytest.approx(600.0)
    assert limiter.compute_wait_seconds("search") >= 600.0


# ---------------------------------------------------------------------------
# 2. Transport failover / wrapping
# ---------------------------------------------------------------------------


def test_request_json_fails_over_when_transport_raises_timeout(tmp_path: Path) -> None:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["multi_ip_enabled"] = True
    cfg["egress_routes"] = [
        {"id": "isp-1", "proxy": "http://127.0.0.1:1", "priority": 1},
        {"id": "isp-2", "proxy": "http://127.0.0.1:2", "priority": 1},
    ]
    cfg["global_min_spacing_seconds"] = 0
    pool = build_egress_pool(cfg, tmp_path)
    client_ref: list[Trade2Client] = []
    trace: list[str | None] = []

    def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None):
        route = client_ref[0].last_route_id
        trace.append(route)
        if route == "isp-1":
            raise TimeoutError("timed out")
        return _json_response({"ok": True})

    client = Trade2Client(cfg, tmp_path, rate_limiter=pool, http_transport=fake_http)
    client_ref.append(client)
    data = client._request_json("GET", f"{TRADE2_API_BASE}/data/leagues", policy="data")
    assert data == {"ok": True}
    assert trace[0] == "isp-1" and trace[-1] == "isp-2"
    rows = {r["id"]: r for r in limiter_status_rows(pool)}
    assert rows["isp-1"]["failed_seconds"] > 0


def test_default_transport_wraps_socket_and_http_exceptions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["global_min_spacing_seconds"] = 0
    client = Trade2Client(cfg, tmp_path, rate_limiter=NoLimitLimiter())

    def raise_timeout(*_args: Any, **_kwargs: Any) -> Any:
        raise TimeoutError("timed out")

    monkeypatch.setattr(urllib.request, "urlopen", raise_timeout)
    with pytest.raises(Trade2ApiError):
        client._default_http_transport("GET", "https://example.invalid", {}, None)

    def raise_incomplete(*_args: Any, **_kwargs: Any) -> Any:
        raise http.client.IncompleteRead(b"partial")

    monkeypatch.setattr(urllib.request, "urlopen", raise_incomplete)
    with pytest.raises(Trade2ApiError):
        client._default_http_transport("GET", "https://example.invalid", {}, None)


# ---------------------------------------------------------------------------
# 3. Revives filter & map filter group selection
# ---------------------------------------------------------------------------


def test_build_price_query_filters_revives_min_or_max(tmp_path: Path) -> None:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    client = Trade2Client(cfg, tmp_path, rate_limiter=NoLimitLimiter())
    meta = Trade2Metadata(
        league=LEAGUE,
        map_filters={"tier": "map_tier", "revives": "map_revives"},
    )
    rev0 = BucketKey(
        tier=15,
        corrupted=True,
        revives_zero=True,
        top_stats=(),
        exclude_bricks=False,
        currency="chaos",
        league=LEAGUE,
    )
    rev1 = BucketKey(
        tier=15,
        corrupted=True,
        revives_zero=False,
        top_stats=(),
        exclude_bricks=False,
        currency="chaos",
        league=LEAGUE,
    )
    payload0 = client.build_price_query(rev0, meta)
    payload1 = client.build_price_query(rev1, meta)
    assert payload0["query"]["filters"]["map_filters"]["filters"]["map_revives"] == {"max": 0}
    assert payload1["query"]["filters"]["map_filters"]["filters"]["map_revives"] == {"min": 1}


def test_resolve_map_filters_uses_exactly_one_group() -> None:
    payload = [
        {
            "id": "other_group",
            "title": "Waystone Misc",
            "filters": [
                {"id": "wrong_tier", "text": "Waystone Tier"},
                {"id": "wrong_revives", "text": "Waystone Revives"},
            ],
        },
        {
            "id": "map_filters",
            "title": "Endgame Filters",
            "filters": [{"id": "right_tier", "text": "Waystone Tier"}],
        },
    ]
    gid, filters = resolve_map_filters(payload)
    assert gid == "map_filters"
    assert filters == {"tier": "right_tier"}

    only_other = [
        {
            "id": "custom_endgame",
            "title": "Endgame Filters",
            "filters": [{"id": "custom_tier", "text": "Waystone Tier"}],
        }
    ]
    gid2, filters2 = resolve_map_filters(only_other)
    assert gid2 == "custom_endgame"
    assert filters2 == {"tier": "custom_tier"}


# ---------------------------------------------------------------------------
# 4. Stash partition / fetch dedupe / dropout / missing-total behavior
# ---------------------------------------------------------------------------


def test_collect_leaves_missing_total_splits_and_dedupes(tmp_path: Path) -> None:
    leagues, filters, stats = _metadata_payloads()
    search_calls: list[dict[str, Any]] = []

    def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None):
        if url.endswith("/data/leagues"):
            return _json_response({"result": leagues})
        if url.endswith("/data/filters"):
            return _json_response({"result": filters})
        if url.endswith("/data/stats"):
            return _json_response({"result": stats})
        if "/search/poe2/" in url:
            payload = json.loads((body or b"{}").decode("utf-8"))
            conds = payload["query"]["filters"].get("map_filters", {}).get("filters", {})
            search_calls.append(conds)
            if not conds:
                # No `total` and exactly the 50-result API cap: must not be accepted as complete.
                return _json_response({"id": "qroot", "result": [f"id{i}" for i in range(50)]})
            tier = conds.get("map_tier", {})
            if tier.get("max") == 10:
                return _json_response({"id": "qlo", "result": [f"id{i}" for i in range(30)]})
            if tier.get("min") == 11:
                return _json_response({"id": "qhi", "result": [f"id{i}" for i in range(20, 50)]})
            return _json_response({"id": "qempty", "result": []})
        raise AssertionError(url)

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    client = Trade2Client(cfg, tmp_path, rate_limiter=NoLimitLimiter(), http_transport=fake_http)
    meta = client.ensure_metadata()
    base_payload = {
        "query": {
            "filters": {
                "type_filters": {"filters": {"category": {"option": "map.waystone"}}}
            }
        }
    }
    leaves, total, truncated = client._collect_stash_search_leaves(
        base_payload, meta, LEAGUE, max_items=1000
    )
    assert len(search_calls) == 3  # root + 2 split children
    all_ids = [iid for _qid, ids in leaves for iid in ids]
    assert len(all_ids) == 50
    assert len(set(all_ids)) == 50
    assert truncated is False
    assert total == 50


def test_collect_leaves_missing_total_unsplittable_is_flagged_truncated(tmp_path: Path) -> None:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    search_calls = 0

    def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None):
        nonlocal search_calls
        if "/search/poe2/" in url:
            search_calls += 1
            return _json_response({"id": "qonly", "result": [f"w{i}" for i in range(50)]})
        raise AssertionError(url)

    client = Trade2Client(cfg, tmp_path, rate_limiter=NoLimitLimiter(), http_transport=fake_http)
    meta = Trade2Metadata(league=LEAGUE, map_filters={})
    leaves, _total, truncated = client._collect_stash_search_leaves(
        {"query": {"filters": {}}}, meta, LEAGUE, max_items=1000
    )
    assert search_calls == 1
    assert truncated is True
    assert len(leaves) == 1 and len(leaves[0][1]) == 50


def test_stash_fetch_dedupes_entries_and_reports_dropped_ids(tmp_path: Path) -> None:
    leagues, filters, stats = _metadata_payloads()

    def entry(iid: str, x: int) -> dict[str, Any]:
        return {
            "id": iid,
            "listing": {
                "account": {"name": "Exile#1"},
                "stash": {"name": "~price 1 mirror", "x": x, "y": 0},
                "price": {"amount": 1, "currency": "mirror"},
            },
            "item": {
                "id": iid,
                "baseType": "Waystone (Tier 15)",
                "corrupted": True,
                "properties": [],
            },
        }

    fetch_batches: list[list[str]] = []

    def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None):
        if url.endswith("/data/leagues"):
            return _json_response({"result": leagues})
        if url.endswith("/data/filters"):
            return _json_response({"result": filters})
        if url.endswith("/data/stats"):
            return _json_response({"result": stats})
        if "/search/poe2/" in url:
            return _json_response({"id": "q1", "total": 3, "result": ["a", "b", "c"]})
        if "/fetch/" in url:
            ids_csv = url.split("/fetch/", 1)[1].split("?", 1)[0]
            batch = ids_csv.split(",")
            fetch_batches.append(batch)
            # Duplicate entry for "a" (same item id) and "c" is dropped by the API.
            return _json_response({"result": [entry("a", 0), entry("a", 1), entry("b", 2)]})
        raise AssertionError(url)

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    client = Trade2Client(cfg, tmp_path, rate_limiter=NoLimitLimiter(), http_transport=fake_http)
    messages: list[str] = []
    matched, tabs = client.fetch_stash_waystones(
        "Exile#1", "~price 1 mirror", on_progress=messages.append
    )
    assert [it.item_id for it in matched] == ["a", "b"]
    assert tabs == ["~price 1 mirror"]
    assert fetch_batches == [["a", "b", "c"]]
    assert any("1 item" in msg and "renvoyés" in msg for msg in messages)


# ---------------------------------------------------------------------------
# 5. Currency rates: failure backoff + per-leg freshness
# ---------------------------------------------------------------------------


def test_currency_rates_failure_backoff_avoids_repeated_network_calls(tmp_path: Path) -> None:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["divine_to_chaos_ratio"] = 22.3
    cfg["exalted_to_chaos_ratio"] = 0.0556
    calls: list[str] = []

    def failing_http(method: str, url: str, headers: dict[str, str], body: bytes | None):
        if "/exchange/poe2/" in url:
            calls.append(url)
            raise Trade2ApiError("network down")
        raise AssertionError(url)

    client = Trade2Client(cfg, tmp_path, rate_limiter=NoLimitLimiter(), http_transport=failing_http)
    rates = client.get_currency_rates(LEAGUE)
    assert rates.source == "fallback"
    assert rates.stale is True
    assert rates.divine_to_chaos == pytest.approx(22.3)
    assert rates.exalted_to_chaos == pytest.approx(0.0556)
    assert len(calls) == 2  # one divine leg attempt + one exalted leg attempt

    again = client.get_currency_rates(LEAGUE)
    assert again.source == "fallback"
    assert len(calls) == 2  # backoff: no new network call

    peeked = client.peek_currency_rates(LEAGUE)
    assert peeked is not None and peeked.source == "fallback"
    assert client.peek_currency_rates("Another League") is None
    # Non-fetch accessors never hit the network either.
    client.current_currency_rates(LEAGUE)
    assert len(calls) == 2


def test_currency_rates_partial_success_keeps_previous_leg_and_backs_off_only_failed_leg(
    tmp_path: Path,
) -> None:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["divine_to_chaos_ratio"] = 22.3
    cfg["exalted_to_chaos_ratio"] = 0.0556
    calls: list[tuple[str, str]] = []

    def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None):
        if "/exchange/poe2/" in url:
            payload = json.loads((body or b"{}").decode("utf-8"))
            have = payload["query"]["have"][0]
            want = payload["query"]["want"][0]
            calls.append((have, want))
            if want == "divine":
                offers = [
                    {
                        "item": {"currency": "divine", "amount": 1, "stock": 100},
                        "exchange": {"currency": "chaos", "amount": 24},
                    }
                ]
            elif have == "divine" and want == "chaos":
                offers = [
                    {
                        "item": {"currency": "chaos", "amount": 200, "stock": 100},
                        "exchange": {"currency": "divine", "amount": 10},
                    }
                ]
            elif have == "exalted" and want == "chaos":
                raise Trade2ApiError("exalted exchange unavailable")
            else:
                offers = []
            result = {f"k{i}": {"listing": {"offers": [offer]}} for i, offer in enumerate(offers)}
            return _json_response({"result": result})
        raise AssertionError(url)

    client = Trade2Client(cfg, tmp_path, rate_limiter=NoLimitLimiter(), http_transport=fake_http)
    rates = client.get_currency_rates(LEAGUE)
    assert rates.source == "auto"
    assert rates.stale is True
    assert rates.divine_to_chaos == pytest.approx(22.0)
    assert rates.exalted_to_chaos == pytest.approx(0.0556)
    assert len(calls) == 3

    # Failed leg is in backoff; the fresh leg must not be re-fetched either.
    again = client.get_currency_rates(LEAGUE)
    assert again.source == "auto"
    assert len(calls) == 3
    assert client._rates_backoff_until.get((LEAGUE, "exalted"), 0.0) > time.time()
    assert (LEAGUE, "divine") not in client._rates_backoff_until


# ---------------------------------------------------------------------------
# 6. Metadata TTL
# ---------------------------------------------------------------------------


def test_ensure_metadata_respects_memory_ttl(tmp_path: Path) -> None:
    leagues, filters, stats = _metadata_payloads()
    calls = {"leagues": 0, "filters": 0, "stats": 0}

    def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None):
        if url.endswith("/data/leagues"):
            calls["leagues"] += 1
            return _json_response({"result": leagues})
        if url.endswith("/data/filters"):
            calls["filters"] += 1
            return _json_response({"result": filters})
        if url.endswith("/data/stats"):
            calls["stats"] += 1
            return _json_response({"result": stats})
        raise AssertionError(url)

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    client = Trade2Client(cfg, tmp_path, rate_limiter=NoLimitLimiter(), http_transport=fake_http)
    meta = client.ensure_metadata()
    assert meta.league == LEAGUE
    client.ensure_metadata()
    assert calls == {"leagues": 1, "filters": 1, "stats": 1}

    # Force the in-memory metadata to look expired, while disk cache is still fresh:
    # no network call should be needed (disk cache is within TTL).
    meta.fetched_at = time.time() - 25 * 3600
    client.ensure_metadata()
    assert calls == {"leagues": 1, "filters": 1, "stats": 1}

    # Force refresh bypasses caches.
    client.ensure_metadata(force_refresh=True)
    assert calls == {"leagues": 2, "filters": 2, "stats": 2}


# ---------------------------------------------------------------------------
# 7. Scan snapshot v2 + malformed data hardening
# ---------------------------------------------------------------------------


def _sample_estimate() -> PriceEstimate:
    item = WaystoneItem(
        name="Cursed Resolve",
        base_type="Waystone (Tier 15)",
        tier=15,
        corrupted=True,
        revives=0,
        stats=WaystoneStats(
            item_rarity=15,
            pack_size=7,
            monster_rarity=25,
            monster_effectiveness=42,
            waystone_drop_chance=85,
        ),
        explicit_mods=["17% increased Monster Damage"],
        brick_mods=["max_res"],
        parsed_mod_values={"monster_damage": 17.0},
        x=7,
        y=12,
        stash_name="~price 1 mirror",
        item_id="abc123",
    )
    comp = ComparableListing(
        listing_id="l1",
        account_name="Seller#1",
        price_amount=2.5,
        price_currency="chaos",
        indexed="now",
        tier=15,
        revives=0,
        stats=WaystoneStats(monster_effectiveness=45, item_rarity=20),
        has_major_brick=False,
        price_chaos=2.5,
    )
    bucket = BucketKey(
        tier=15,
        corrupted=True,
        revives_zero=True,
        top_stats=(("monster_effectiveness", 40), ("waystone_drop_chance", 85)),
        exclude_bricks=False,
        currency="chaos",
        league=LEAGUE,
    )
    return PriceEstimate(
        item=item,
        price_tier=PriceTier.BLUE,
        currency="chaos",
        quick_sell=1.0,
        market_price=2.5,
        distinct_sellers=4,
        comparables=[comp],
        bucket_key=bucket,
        trade_url="https://example.com",
        reason="test",
        from_cache=True,
        is_forced_gold_peak=True,
        unverified=True,
        lower_bound_c=1.0,
        upper_bound_c=2.5,
        total_matches=120,
        price_bound="approx",
    )


def test_scan_snapshot_v2_roundtrip_and_version_rejection(tmp_path: Path) -> None:
    snap = tmp_path / "last_scan.json"
    est = _sample_estimate()
    assert save_scan_snapshot(snap, [est], tab="~price 1 mirror", account="Exile#1")
    raw = json.loads(snap.read_text(encoding="utf-8"))
    assert raw["version"] == 6

    loaded = load_scan_snapshot(snap)
    assert loaded is not None
    assert loaded["tab"] == "~price 1 mirror"
    assert loaded["account"] == "Exile#1"
    assert loaded["saved_at"] > 0
    assert len(loaded["estimates"]) == 1
    got = loaded["estimates"][0]
    assert got.item == est.item
    assert got.price_tier == PriceTier.BLUE
    assert got.market_price == pytest.approx(2.5)
    assert got.bucket_key == est.bucket_key
    assert len(got.comparables) == 1

    old = tmp_path / "v1.json"
    raw_v1 = copy.deepcopy(raw)
    raw_v1["version"] = 1
    old.write_text(json.dumps(raw_v1), encoding="utf-8")
    assert load_scan_snapshot(old) is None

    assert load_scan_snapshot(tmp_path / "missing.json") is None
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert load_scan_snapshot(bad) is None


def test_scan_snapshot_malformed_fields_are_skipped_or_coerced(tmp_path: Path) -> None:
    snap = tmp_path / "last_scan.json"
    est = _sample_estimate()
    assert save_scan_snapshot(snap, [est], tab="tab", account="Exile#1")
    raw = json.loads(snap.read_text(encoding="utf-8"))
    good = raw["estimates"][0]

    mutated = copy.deepcopy(good)
    mutated["quick_sell"] = "oops"
    mutated["market_price"] = True
    mutated["distinct_sellers"] = "many"
    mutated["from_cache"] = "false"
    mutated["unverified"] = "true"
    mutated["lower_bound_c"] = "bad"
    mutated["total_matches"] = "many"
    mutated["comparables"] = [
        "not-a-dict",
        {"price_amount": "bad"},
        good["comparables"][0],
    ]
    mutated["bucket_key"] = {
        "tier": "bad",
        "corrupted": "yes",
        "top_stats": [["monster_effectiveness", 40], ["bad", 1], "oops"],
    }
    mutated["item"]["x"] = "bad"
    mutated["item"]["tier"] = "15"
    mutated["item"]["parsed_mod_values"] = {"ok": 2.5, "bad": "nope"}
    mutated["item"]["explicit_mods"] = ["kept", 123, None]

    payload = {
        "version": 6,
        "saved_at": "not-a-number",
        "tab": 123,
        "account": None,
        "estimates": [
            "not-a-dict",
            {"price_tier": "BLUE"},  # missing item -> skipped
            mutated,
            {"item": {}, "price_tier": "NOT_A_TIER"},  # invalid tier -> skipped
        ],
    }
    bad_mix = tmp_path / "mixed.json"
    bad_mix.write_text(json.dumps(payload), encoding="utf-8")
    loaded = load_scan_snapshot(bad_mix)
    assert loaded is not None
    assert loaded["saved_at"] == 0.0
    assert loaded["tab"] == ""
    assert loaded["account"] == ""
    assert len(loaded["estimates"]) == 1
    got = loaded["estimates"][0]
    assert got.quick_sell is None
    assert got.market_price is None
    assert got.distinct_sellers == 0
    assert got.from_cache is False
    assert got.unverified is False
    assert got.lower_bound_c is None
    assert got.total_matches is None
    assert len(got.comparables) == 1
    assert got.comparables[0].account_name == "Seller#1"
    assert got.bucket_key is not None
    assert got.bucket_key.tier == 0
    assert got.bucket_key.corrupted is False
    assert got.bucket_key.top_stats == (("monster_effectiveness", 40),)
    assert got.item.x is None
    assert got.item.tier == 0
    assert got.item.parsed_mod_values == {"ok": 2.5}
    assert got.item.explicit_mods == ["kept"]

    only_invalid = tmp_path / "invalid.json"
    only_invalid.write_text(
        json.dumps({"version": 6, "estimates": [{"price_tier": "BLUE"}, "x"]}),
        encoding="utf-8",
    )
    assert load_scan_snapshot(only_invalid) is None
    list_root = tmp_path / "list.json"
    list_root.write_text("[]", encoding="utf-8")
    assert load_scan_snapshot(list_root) is None


# ---------------------------------------------------------------------------
# 8. Band query max bounds + MarketStore schema v3 migration
# ---------------------------------------------------------------------------


def test_build_price_query_site_bucket_matches_official_paste_payload(tmp_path: Path) -> None:
    from waystone_oracle.pricing import build_site_bucket_key

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    client = Trade2Client(cfg, tmp_path, rate_limiter=NoLimitLimiter())
    meta = Trade2Metadata(
        league=LEAGUE,
        map_filters={
            "tier": "map_tier",
            "revives": "map_revives",
            "item_rarity": "map_iir",
            "pack_size": "map_packsize",
            "monster_rarity": "map_rare_monsters",
            "monster_effectiveness": "map_magic_monsters",
            "waystone_drop_chance": "map_bonus",
        },
    )
    item = WaystoneItem(
        name="SitePayload",
        base_type="Waystone (Tier 16)",
        tier=16,
        corrupted=True,
        revives=0,
        stats=WaystoneStats(
            monster_effectiveness=37,
            item_rarity=52,
            monster_rarity=18,
            pack_size=0,
            waystone_drop_chance=121,
        ),
        rarity="rare",
    )
    bucket = build_site_bucket_key(item, DEFAULT_CONFIG["thresholds"], LEAGUE)
    assert bucket.status == "site"
    assert bucket.currency == "any"
    assert bucket.rarity == "rare"
    assert bucket.max_stats == ()
    payload = client.build_price_query(bucket, meta)
    assert payload == {
        "query": {
            "status": {"option": "securable"},
            "stats": [],
            "filters": {
                "type_filters": {
                    "filters": {
                        "category": {"option": "map.waystone"},
                        "rarity": {"option": "rare"},
                    }
                },
                "misc_filters": {
                    "filters": {"corrupted": {"option": "true"}}
                },
                "map_filters": {
                    "filters": {
                        "map_tier": {"min": 16, "max": 16},
                        "map_revives": {"max": 0},
                        # All positive header stats are queried exactly; zero
                        # stats (Pack 0 here) are omitted.
                        "map_iir": {"min": 52},
                        "map_magic_monsters": {"min": 37},
                        "map_rare_monsters": {"min": 18},
                        "map_bonus": {"min": 121},
                    }
                },
            },
        },
        "sort": {"price": "asc"},
    }
    # Explicitly no price/collapse/mod-stat filters or max stat bounds.
    filters = payload["query"]["filters"]
    assert "trade_filters" not in filters
    assert filters["map_filters"]["filters"]["map_revives"] == {"max": 0}
    assert payload["query"]["stats"] == []
    stat_filters = {
        k: v
        for k, v in filters["map_filters"]["filters"].items()
        if k not in {"map_tier", "map_revives"}
    }
    assert all("max" not in flt and set(flt) == {"min"} for flt in stat_filters.values())

    # Rarity mapping + corrupted false + zero stats omitted (revives kept).
    for rarity, expected in (
        ("normal", "normal"),
        ("magic", "magic"),
        ("rare", "rare"),
        ("unique", "unique"),
        ("", "rare"),
    ):
        it = WaystoneItem(
            name="R", base_type="Waystone (Tier 15)", tier=15,
            corrupted=False, revives=3, stats=WaystoneStats(), rarity=rarity,
        )
        p = client.build_price_query(build_site_bucket_key(it, None, LEAGUE), meta)
        f = p["query"]["filters"]
        assert f["type_filters"]["filters"]["rarity"] == {"option": expected}
        assert f["misc_filters"]["filters"]["corrupted"] == {"option": "false"}
        assert f["map_filters"]["filters"] == {
            "map_tier": {"min": 15, "max": 15},
            "map_revives": {"min": 1},
        }


def test_build_price_query_applies_band_min_and_max_bounds(tmp_path: Path) -> None:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    client = Trade2Client(cfg, tmp_path, rate_limiter=NoLimitLimiter())
    meta = Trade2Metadata(
        league=LEAGUE,
        map_filters={
            "tier": "map_tier",
            "revives": "map_revives",
            "monster_effectiveness": "map_eff",
            "item_rarity": "map_iir",
            "monster_rarity": "map_mrar",
            "pack_size": "map_pack",
            "waystone_drop_chance": "map_drop",
        },
    )
    bucket = BucketKey(
        tier=15,
        corrupted=True,
        revives_zero=True,
        top_stats=(
            ("monster_effectiveness", 50),
            ("item_rarity", 20),
            ("waystone_drop_chance", 115),
        ),
        exclude_bricks=False,
        currency="chaos",
        league=LEAGUE,
        status="band",
        max_stats=(
            ("item_rarity", 50),
            ("monster_effectiveness", 80),
            ("monster_rarity", 10),
            ("pack_size", 40),
            ("waystone_drop_chance", 145),
        ),
    )
    payload = client.build_price_query(bucket, meta)
    flt = payload["query"]["filters"]["map_filters"]["filters"]
    assert flt["map_eff"] == {"min": 50, "max": 80}
    assert flt["map_iir"] == {"min": 20, "max": 50}
    assert flt["map_drop"] == {"min": 115, "max": 145}
    # Stats with zero/small minimum only get an upper bound (all 5 stats bounded).
    assert flt["map_mrar"] == {"max": 10}
    assert flt["map_pack"] == {"max": 40}
    assert len(flt) == 7  # tier + revives + 5 stat boxes


def test_market_store_migration_v3_purges_quotes_but_preserves_listings(tmp_path: Path) -> None:
    import sqlite3

    from waystone_oracle.market_store import MarketStore

    db = tmp_path / "market.db"
    store = MarketStore(db, clock=lambda: 1000.0)
    bucket = BucketKey(
        tier=15, corrupted=True, revives_zero=True, top_stats=(),
        exclude_bricks=False, currency="chaos", league=LEAGUE,
    )
    store.upsert_floor_quote(
        bucket, 3.0, 3.0, "chaos", 3.0, 3.0,
        n_sellers=5, total=100, trade_url="u",
    )
    listing = ComparableListing(
        listing_id="keep-me",
        account_name="Seller#1",
        price_amount=2.0,
        price_currency="divine",
        indexed="now",
        tier=15,
        revives=0,
        stats=WaystoneStats(monster_effectiveness=57, waystone_drop_chance=120),
        has_major_brick=False,
    )
    store.upsert_listings(
        LEAGUE, True, [listing], divine_to_chaos=24.0,
    )
    store.close()

    conn = sqlite3.connect(db)
    conn.execute("PRAGMA user_version = 2")
    conn.commit()
    conn.close()

    store2 = MarketStore(db, clock=lambda: 1000.0)
    version = int(store2._conn.execute("PRAGMA user_version").fetchone()[0])
    quotes = int(store2._conn.execute("SELECT COUNT(*) FROM floor_quotes").fetchone()[0])
    listings = int(store2._conn.execute("SELECT COUNT(*) FROM listings").fetchone()[0])
    price = float(store2._conn.execute("SELECT price_c FROM listings WHERE listing_id='keep-me'").fetchone()[0])
    assert version == 4
    assert quotes == 0  # old bogus exact/comparable quotes purged
    assert listings == 1  # real asks preserved for kNN
    assert price == pytest.approx(48.0)
    store2.close()


def test_forced_live_search_restricted_to_isp_routes_never_direct(tmp_path: Path) -> None:
    leagues, filters, stats = _metadata_payloads()
    seen_routes: list[str | None] = []
    search_routes: list[str | None] = []
    client_ref: list[Trade2Client] = []

    def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None):
        route = client_ref[0].last_route_id
        seen_routes.append(route)
        if url.endswith("/data/leagues"):
            return _json_response({"result": leagues})
        if url.endswith("/data/filters"):
            return _json_response({"result": filters})
        if url.endswith("/data/stats"):
            return _json_response({"result": stats})
        if "/search/poe2/" in url:
            search_routes.append(route)
            if route == "isp-1":
                return 429, {"Retry-After": "60"}, b"{}"
            return _json_response({"id": "qisp", "total": 0, "result": []})
        if "/fetch/" in url:
            raise AssertionError("no fetch expected when search result is empty")
        raise AssertionError(url)

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["multi_ip_enabled"] = True
    cfg["egress_routes"] = [
        {"id": "isp-1", "proxy": "http://127.0.0.1:1", "priority": 1, "dedicated": True},
        {"id": "isp-2", "proxy": "http://127.0.0.1:2", "priority": 1, "dedicated": True},
        {"id": "isp-3", "proxy": "http://127.0.0.1:3", "priority": 1, "dedicated": True},
        {"id": "direct", "proxy": "", "priority": 10},
    ]
    cfg["global_min_spacing_seconds"] = 0
    cfg["auto_currency_rates"] = False
    pool = build_egress_pool(cfg, tmp_path)
    client = Trade2Client(cfg, tmp_path, rate_limiter=pool, http_transport=fake_http)
    client_ref.append(client)
    bucket = BucketKey(
        tier=15, corrupted=True, revives_zero=True,
        top_stats=(("monster_effectiveness", 45),), exclude_bricks=False,
        currency="chaos", league=LEAGUE,
    )
    _comps, _url, total = client.search_price_comparables(
        bucket, allowed_route_ids=("isp-1", "isp-2", "isp-3")
    )
    assert total == 0
    # isp-1 hit 429 and failed over to isp-2; direct was never attempted.
    assert search_routes == ["isp-1", "isp-2"]
    assert "direct" not in seen_routes
    assert all(r in {"isp-1", "isp-2", "isp-3"} for r in seen_routes)
    assert client.last_route_id == "isp-2"


def test_forced_live_all_isp_routes_blocked_raises_without_direct_or_local_guess(
    tmp_path: Path,
) -> None:
    from waystone_oracle.market_store import MarketStore
    from waystone_oracle.pricing import WaystonePricer

    leagues, filters, stats = _metadata_payloads()
    seen_routes: list[str | None] = []
    client_ref: list[Trade2Client] = []

    def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None):
        route = client_ref[0].last_route_id
        seen_routes.append(route)
        if url.endswith("/data/leagues"):
            return _json_response({"result": leagues})
        if url.endswith("/data/filters"):
            return _json_response({"result": filters})
        if url.endswith("/data/stats"):
            return _json_response({"result": stats})
        if "/search/poe2/" in url:
            raise AssertionError("blocked ISP routes must not send a search request")
        raise AssertionError(url)

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["league"] = LEAGUE
    cfg["multi_ip_enabled"] = True
    cfg["egress_routes"] = [
        {"id": "isp-1", "proxy": "http://127.0.0.1:1", "priority": 1, "dedicated": True},
        {"id": "isp-2", "proxy": "http://127.0.0.1:2", "priority": 1, "dedicated": True},
        {"id": "isp-3", "proxy": "http://127.0.0.1:3", "priority": 1, "dedicated": True},
        {"id": "direct", "proxy": "", "priority": 10},
    ]
    cfg["global_min_spacing_seconds"] = 0
    cfg["auto_currency_rates"] = False
    cfg["live_check_allow_direct_fallback"] = False
    pool = build_egress_pool(cfg, tmp_path)
    for rid in ("isp-1", "isp-2", "isp-3"):
        pool.update_route_response(rid, "search", 429, {"Retry-After": "600"})
    client = Trade2Client(cfg, tmp_path, rate_limiter=pool, http_transport=fake_http)
    client_ref.append(client)
    store = MarketStore(tmp_path / "market.db", clock=lambda: 1000.0)
    pricer = WaystonePricer(cfg, client, store, clock=lambda: 1000.0)
    item = WaystoneItem(
        name="Waystone",
        base_type="Waystone (Tier 15)",
        tier=15,
        corrupted=True,
        revives=0,
        stats=WaystoneStats(monster_effectiveness=45),
    )
    with pytest.raises(Trade2ApiError) as excinfo:
        pricer.price_waystone(item, allow_live=True, force_live=True)
    message = str(excinfo.value)
    assert "ISP" in message
    assert "indisponible" in message.lower()
    assert "cooldown" in message.lower()
    assert "direct" not in seen_routes
    assert all(r in {"isp-1", "isp-2", "isp-3"} for r in seen_routes)
    store.close()


def test_forced_live_fetches_only_10_ids_without_rates_or_metadata_network(
    tmp_path: Path,
) -> None:
    from waystone_oracle.market_store import MarketStore
    from waystone_oracle.pricing import WaystonePricer

    leagues, filters, stats = _metadata_payloads()
    events: list[tuple[str, str | None, str]] = []
    client_ref: list[Trade2Client] = []
    fetch_batches: list[list[str]] = []
    item_stats = WaystoneStats(
        monster_effectiveness=45,
        item_rarity=20,
        monster_rarity=10,
        pack_size=10,
        waystone_drop_chance=102,
    )

    def live_entry(iid: str, idx: int) -> dict[str, Any]:
        return {
            "id": iid,
            "listing": {
                "account": {"name": f"LiveSeller#10{idx}"},
                "indexed": "now",
                "price": {"amount": 3.0 + 0.5 * idx, "currency": "chaos"},
            },
            "item": {
                "id": iid,
                "baseType": "Waystone (Tier 15)",
                "corrupted": True,
                "properties": [
                    {"name": "Revives Available", "values": [["0", 1]]},
                    {"name": "Monster Effectiveness", "values": [["+45%", 1]]},
                    {"name": "Item Rarity", "values": [["+20%", 1]]},
                    {"name": "Monster Rarity", "values": [["+10%", 1]]},
                    {"name": "Pack Size", "values": [["+10%", 1]]},
                    {"name": "Waystone Drop Chance", "values": [["+102%", 1]]},
                ],
                "explicitMods": [],
            },
        }

    def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None):
        route = client_ref[0].last_route_id if client_ref else None
        if url.endswith("/data/leagues"):
            events.append(("data", route, url))
            return _json_response({"result": leagues})
        if url.endswith("/data/filters"):
            events.append(("data", route, url))
            return _json_response({"result": filters})
        if url.endswith("/data/stats"):
            events.append(("data", route, url))
            return _json_response({"result": stats})
        if "/exchange/poe2/" in url:
            events.append(("exchange", route, url))
            raise AssertionError("forced live must not refresh currency rates over the network")
        if "/search/poe2/" in url:
            events.append(("search", route, url))
            ids = [f"id{i}" for i in range(40)]
            return _json_response({"id": "qlive", "total": 40, "result": ids})
        if "/fetch/" in url:
            events.append(("fetch", route, url))
            ids_csv = url.split("/fetch/", 1)[1].split("?", 1)[0]
            batch = ids_csv.split(",")
            fetch_batches.append(batch)
            return _json_response(
                {"result": [live_entry(iid, idx) for idx, iid in enumerate(batch)]}
            )
        raise AssertionError(url)

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["league"] = LEAGUE
    cfg["multi_ip_enabled"] = True
    cfg["egress_routes"] = [
        {"id": "isp-1", "proxy": "http://127.0.0.1:1", "priority": 1, "dedicated": True},
        {"id": "isp-2", "proxy": "http://127.0.0.1:2", "priority": 1, "dedicated": True},
        {"id": "isp-3", "proxy": "http://127.0.0.1:3", "priority": 1, "dedicated": True},
        {"id": "direct", "proxy": "", "priority": 10},
    ]
    cfg["global_min_spacing_seconds"] = 0
    cfg["auto_currency_rates"] = True
    pool = build_egress_pool(cfg, tmp_path)
    client = Trade2Client(cfg, tmp_path, rate_limiter=pool, http_transport=fake_http)
    client_ref.append(client)
    client.ensure_metadata()  # warm the metadata cache before the hot path
    events.clear()

    store = MarketStore(tmp_path / "market.db", clock=lambda: 1000.0)
    pricer = WaystonePricer(cfg, client, store, clock=lambda: 1000.0)
    item = WaystoneItem(
        name="LiveFast",
        base_type="Waystone (Tier 15)",
        tier=15,
        corrupted=True,
        revives=0,
        stats=item_stats,
    )
    est = pricer.price_waystone(item, allow_live=True, force_live=True)

    search_events = [e for e in events if e[0] == "search"]
    assert len(search_events) == 1
    assert len(fetch_batches) == 1  # 1 fetch request, not 3
    assert len(fetch_batches[0]) == 10  # live_check_fetch_ids default = 10
    assert not any(e[0] in ("exchange", "data") for e in events)
    used_routes = {e[1] for e in events}
    assert used_routes <= {"isp-1", "isp-2", "isp-3"}
    assert "direct" not in used_routes
    assert est.price_tier != PriceTier.UNKNOWN
    assert est.market_price is not None and est.market_price > 0
    assert est.quick_sell is not None and est.quick_sell > 0
    route = getattr(est, "live_route_id", None)
    assert route in {"isp-1", "isp-2", "isp-3"}
    assert f"via {route}" in est.reason
    store.close()


def test_forced_live_uses_live_max_wait_config_and_fails_fast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from waystone_oracle.market_store import MarketStore
    from waystone_oracle.pricing import WaystonePricer

    captures: list[float] = []

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["league"] = LEAGUE
    cfg["live_check_max_wait_seconds"] = 0.25
    cfg["global_min_spacing_seconds"] = 0
    cfg["auto_currency_rates"] = False
    client = Trade2Client(cfg, tmp_path, rate_limiter=NoLimitLimiter())
    client.metadata = Trade2Metadata(
        league=LEAGUE,
        map_filters={
            "tier": "map_tier",
            "revives": "map_revives",
            "item_rarity": "map_iir",
            "pack_size": "map_packsize",
            "monster_rarity": "map_rare_monsters",
            "monster_effectiveness": "map_magic_monsters",
            "waystone_drop_chance": "map_bonus",
        },
    )

    def fake_request_json(
        method: str,
        url: str,
        policy: str,
        payload: dict[str, Any] | None = None,
        pinned_route: str | None = None,
        max_wait_seconds: float = 45.0,
    ) -> dict[str, Any]:
        captures.append(float(max_wait_seconds))
        if "/search/poe2/" in url:
            return {"id": "qfast", "total": 0, "result": []}
        return {"result": []}

    monkeypatch.setattr(client, "_request_json", fake_request_json)
    bucket = BucketKey(
        tier=15,
        corrupted=True,
        revives_zero=True,
        top_stats=(("waystone_drop_chance", 100),),
        exclude_bricks=False,
        currency="chaos",
        league=LEAGUE,
        status="band",
    )
    client.search_price_comparables(bucket, live_check=True)
    assert captures == [pytest.approx(0.25)]
    captures.clear()
    # Normal path keeps the conservative 45s default.
    client.search_price_comparables(bucket)
    assert captures == [pytest.approx(45.0)]

    # All ISP routes busy longer than live_check_max_wait_seconds => fail fast,
    # never sleeping and never falling back to direct.
    cfg2 = copy.deepcopy(DEFAULT_CONFIG)
    cfg2["league"] = LEAGUE
    cfg2["multi_ip_enabled"] = True
    cfg2["egress_routes"] = [
        {"id": "isp-1", "proxy": "http://127.0.0.1:1", "priority": 1},
        {"id": "isp-2", "proxy": "http://127.0.0.1:2", "priority": 1},
        {"id": "isp-3", "proxy": "http://127.0.0.1:3", "priority": 1},
        {"id": "direct", "proxy": "", "priority": 10},
    ]
    cfg2["global_min_spacing_seconds"] = 0
    cfg2["auto_currency_rates"] = False
    cfg2["live_check_max_wait_seconds"] = 0.05
    cfg2["live_check_allow_direct_fallback"] = False
    pool2 = build_egress_pool(cfg2, tmp_path / "routes")
    client2 = Trade2Client(
        cfg2,
        tmp_path / "client2",
        rate_limiter=pool2,
        http_transport=lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("no HTTP request should be sent while all ISP routes are busy")
        ),
    )
    client2.metadata = Trade2Metadata(
        league=LEAGUE,
        map_filters={
            "tier": "map_tier",
            "revives": "map_revives",
            "item_rarity": "map_iir",
            "pack_size": "map_packsize",
            "monster_rarity": "map_rare_monsters",
            "monster_effectiveness": "map_magic_monsters",
            "waystone_drop_chance": "map_bonus",
        },
    )
    for rid in ("isp-1", "isp-2", "isp-3"):
        pool2.acquire_route(rid, "search")  # creates ~2s pacing wait on each route
    store2 = MarketStore(tmp_path / "market2.db", clock=lambda: 1000.0)
    pricer2 = WaystonePricer(cfg2, client2, store2, clock=lambda: 1000.0)
    item2 = WaystoneItem(
        name="Busy",
        base_type="Waystone (Tier 15)",
        tier=15,
        corrupted=True,
        revives=0,
        stats=WaystoneStats(monster_effectiveness=45),
    )
    started = time.monotonic()
    with pytest.raises(Trade2ApiError) as excinfo:
        pricer2.price_waystone(item2, allow_live=True, force_live=True)
    elapsed = time.monotonic() - started
    assert elapsed < 1.0
    message = str(excinfo.value)
    assert "ISP" in message
    assert "direct" not in message.lower().replace("bascule direct interdite", "")
    store2.close()

def _forced_live_routes() -> list[dict[str, Any]]:
    return [
        {"id": "isp-1", "proxy": "http://127.0.0.1:1", "priority": 1, "dedicated": True},
        {"id": "isp-2", "proxy": "http://127.0.0.1:2", "priority": 1, "dedicated": True},
        {"id": "isp-3", "proxy": "http://127.0.0.1:3", "priority": 1, "dedicated": True},
        {"id": "direct", "proxy": "", "priority": 10},
    ]


def _forced_live_item() -> WaystoneItem:
    return WaystoneItem(
        name="LiveFast",
        base_type="Waystone (Tier 15)",
        tier=15,
        corrupted=True,
        revives=0,
        stats=WaystoneStats(
            monster_effectiveness=45,
            item_rarity=20,
            monster_rarity=10,
            pack_size=10,
            waystone_drop_chance=102,
        ),
    )


def _forced_live_entries(batch: list[str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for idx, iid in enumerate(batch):
        out.append(
            {
                "id": iid,
                "listing": {
                    "account": {"name": f"LiveSeller#20{idx}"},
                    "indexed": "now",
                    "price": {"amount": 15.0 + idx, "currency": "chaos"},
                },
                "item": {
                    "id": iid,
                    "baseType": "Waystone (Tier 15)",
                    "corrupted": True,
                    "properties": [
                        {"name": "Revives Available", "values": [["0", 1]]},
                        {"name": "Monster Effectiveness", "values": [["+45%", 1]]},
                        {"name": "Item Rarity", "values": [["+20%", 1]]},
                        {"name": "Monster Rarity", "values": [["+10%", 1]]},
                        {"name": "Pack Size", "values": [["+10%", 1]]},
                        {"name": "Waystone Drop Chance", "values": [["+102%", 1]]},
                    ],
                    "explicitMods": [],
                },
            }
        )
    return out


def test_forced_live_all_isp_blocked_uses_direct_emergency_once(tmp_path: Path) -> None:
    from waystone_oracle.market_store import MarketStore
    from waystone_oracle.pricing import WaystonePricer

    leagues, filters, stats = _metadata_payloads()
    events: list[tuple[str, str | None, str]] = []
    client_ref: list[Trade2Client] = []

    def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None):
        route = client_ref[0].last_route_id if client_ref else None
        if url.endswith("/data/leagues"):
            events.append(("data", route, url))
            return _json_response({"result": leagues})
        if url.endswith("/data/filters"):
            events.append(("data", route, url))
            return _json_response({"result": filters})
        if url.endswith("/data/stats"):
            events.append(("data", route, url))
            return _json_response({"result": stats})
        if "/exchange/poe2/" in url:
            events.append(("exchange", route, url))
            raise AssertionError("forced live must not fetch exchange rates")
        if "/search/poe2/" in url:
            events.append(("search", route, url))
            assert route == "direct"
            return _json_response({"id": "qdir", "total": 3, "result": ["d0", "d1", "d2"]})
        if "/fetch/" in url:
            events.append(("fetch", route, url))
            assert route == "direct"
            batch = url.split("/fetch/", 1)[1].split("?", 1)[0].split(",")
            return _json_response({"result": _forced_live_entries(batch)})
        raise AssertionError(url)

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["league"] = "auto"  # cached metadata league must be used, no data refetch
    cfg["multi_ip_enabled"] = True
    cfg["egress_routes"] = _forced_live_routes()
    cfg["global_min_spacing_seconds"] = 0
    cfg["auto_currency_rates"] = False
    cfg.pop("live_check_max_wait_seconds", None)
    cfg.pop("live_check_allow_direct_fallback", None)
    cfg.pop("live_check_fetch_ids", None)
    pool = build_egress_pool(cfg, tmp_path / "routes")
    for rid in ("isp-1", "isp-2", "isp-3"):
        pool.update_route_response(rid, "search", 429, {"Retry-After": "600"})
    client = Trade2Client(
        cfg, tmp_path / "client", rate_limiter=pool, http_transport=fake_http
    )
    client_ref.append(client)
    client.ensure_metadata()
    events.clear()

    store = MarketStore(tmp_path / "market.db", clock=lambda: 1000.0)
    pricer = WaystonePricer(cfg, client, store, clock=lambda: 1000.0)
    started = time.monotonic()
    est = pricer.price_waystone(_forced_live_item(), allow_live=True, force_live=True)
    elapsed = time.monotonic() - started

    assert elapsed < 1.5  # blocked ISP routes are skipped without sleeping
    search_events = [e for e in events if e[0] == "search"]
    fetch_events = [e for e in events if e[0] == "fetch"]
    assert len(search_events) == 1 and search_events[0][1] == "direct"
    assert len(fetch_events) == 1 and fetch_events[0][1] == "direct"
    assert not any(e[0] in ("data", "exchange") for e in events)
    assert getattr(est, "live_route_id", None) == "direct"
    assert "via direct (secours ISP)" in est.reason
    assert est.price_tier == PriceTier.GREEN
    assert est.market_price == pytest.approx(16.0)
    assert est.unverified is False
    store.close()


def test_forced_live_runtime_429_on_isp_skips_to_direct_without_rotation_wait(
    tmp_path: Path,
) -> None:
    from waystone_oracle.market_store import MarketStore
    from waystone_oracle.pricing import WaystonePricer

    leagues, filters, stats = _metadata_payloads()
    events: list[tuple[str, str | None]] = []
    isp_searches: list[str] = []
    client_ref: list[Trade2Client] = []

    rotating_routes = [
        {
            "id": "isp-1",
            "proxy": "http://u-session-{session}:p@127.0.0.1:1",
            "priority": 1,
            "dedicated": True,
            "rotate_on_429": True,
        },
        {
            "id": "isp-2",
            "proxy": "http://u-session-{session}:p@127.0.0.1:2",
            "priority": 1,
            "dedicated": True,
            "rotate_on_429": True,
        },
        {
            "id": "isp-3",
            "proxy": "http://u-session-{session}:p@127.0.0.1:3",
            "priority": 1,
            "dedicated": True,
            "rotate_on_429": True,
        },
        {"id": "direct", "proxy": "", "priority": 10},
    ]

    def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None):
        route = client_ref[0].last_route_id if client_ref else None
        if url.endswith("/data/leagues"):
            return _json_response({"result": leagues})
        if url.endswith("/data/filters"):
            return _json_response({"result": filters})
        if url.endswith("/data/stats"):
            return _json_response({"result": stats})
        if "/search/poe2/" in url:
            events.append(("search", route))
            if route != "direct":
                assert route is not None
                isp_searches.append(route)
                return 429, {"Retry-After": "600"}, b"{}"
            return _json_response({"id": "qdir2", "total": 3, "result": ["d0", "d1", "d2"]})
        if "/fetch/" in url:
            events.append(("fetch", route))
            assert route == "direct"
            batch = url.split("/fetch/", 1)[1].split("?", 1)[0].split(",")
            return _json_response({"result": _forced_live_entries(batch)})
        raise AssertionError(url)

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["league"] = LEAGUE
    cfg["multi_ip_enabled"] = True
    cfg["egress_routes"] = rotating_routes
    cfg["global_min_spacing_seconds"] = 0
    cfg["auto_currency_rates"] = False
    cfg.pop("live_check_max_wait_seconds", None)
    cfg.pop("live_check_allow_direct_fallback", None)
    pool = build_egress_pool(cfg, tmp_path / "routes")
    client = Trade2Client(
        cfg, tmp_path / "client", rate_limiter=pool, http_transport=fake_http
    )
    client_ref.append(client)
    client.ensure_metadata()
    events.clear()

    store = MarketStore(tmp_path / "market.db", clock=lambda: 1000.0)
    pricer = WaystonePricer(cfg, client, store, clock=lambda: 1000.0)
    started = time.monotonic()
    est = pricer.price_waystone(_forced_live_item(), allow_live=True, force_live=True)
    elapsed = time.monotonic() - started

    assert elapsed < 1.5  # 429 routes are never slept on or rotated in place
    assert sorted(isp_searches) == ["isp-1", "isp-2", "isp-3"]  # each tried once only
    assert events[-2:] == [("search", "direct"), ("fetch", "direct")]
    assert getattr(est, "live_route_id", None) == "direct"
    assert "via direct (secours ISP)" in est.reason
    assert est.price_tier == PriceTier.GREEN
    assert est.market_price == pytest.approx(16.0)
    assert est.unverified is False
    for rid in ("isp-1", "isp-2", "isp-3"):
        assert pool.limiter_for(rid).get_blocked_remaining("search") > 0
    store.close()


def test_forced_live_all_routes_blocked_raises_clear_error_without_local_guess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from waystone_oracle.market_store import MarketStore
    from waystone_oracle.pricing import WaystonePricer

    leagues, filters, stats = _metadata_payloads()
    seen_routes: list[str | None] = []
    client_ref: list[Trade2Client] = []

    def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None):
        route = client_ref[0].last_route_id if client_ref else None
        if url.endswith("/data/leagues"):
            return _json_response({"result": leagues})
        if url.endswith("/data/filters"):
            return _json_response({"result": filters})
        if url.endswith("/data/stats"):
            return _json_response({"result": stats})
        seen_routes.append(route)
        raise AssertionError("all blocked routes must fail before any HTTP request")

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["league"] = LEAGUE
    cfg["multi_ip_enabled"] = True
    cfg["egress_routes"] = _forced_live_routes()
    cfg["global_min_spacing_seconds"] = 0
    cfg["auto_currency_rates"] = False
    cfg.pop("live_check_max_wait_seconds", None)
    cfg.pop("live_check_allow_direct_fallback", None)
    pool = build_egress_pool(cfg, tmp_path / "routes")
    client = Trade2Client(
        cfg, tmp_path / "client", rate_limiter=pool, http_transport=fake_http
    )
    client_ref.append(client)
    # Load metadata before the 429 blocks: a 429 on one policy now blocks
    # every policy (search/fetch/data/exchange) sharing that egress route.
    client.ensure_metadata()
    for rid in ("isp-1", "isp-2", "isp-3", "direct"):
        pool.update_route_response(rid, "search", 429, {"Retry-After": "600"})

    store = MarketStore(tmp_path / "market.db", clock=lambda: 1000.0)
    pricer = WaystonePricer(cfg, client, store, clock=lambda: 1000.0)
    monkeypatch.setattr(
        pricer,
        "evaluate_local",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("forced live failure must never fall back to local guess")
        ),
    )
    started = time.monotonic()
    with pytest.raises(Trade2ApiError) as excinfo:
        pricer.price_waystone(_forced_live_item(), allow_live=True, force_live=True)
    elapsed = time.monotonic() - started

    message = str(excinfo.value)
    assert elapsed < 1.0
    assert "ISP" in message
    assert "indisponible" in message.lower()
    assert "cooldown" in message.lower()
    assert "direct" in message.lower()
    assert "secours" in message.lower()
    assert seen_routes == []
    store.close()


def test_forced_live_site_mixed_currencies_one_search_one_fetch_isp_route(
    tmp_path: Path,
) -> None:
    from waystone_oracle.market_store import MarketStore
    from waystone_oracle.pricing import WaystonePricer

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["league"] = LEAGUE
    cfg["multi_ip_enabled"] = True
    cfg["egress_routes"] = _forced_live_routes()
    cfg["global_min_spacing_seconds"] = 0
    cfg["auto_currency_rates"] = False
    cfg.pop("live_check_max_wait_seconds", None)
    cfg.pop("live_check_fetch_ids", None)
    pool = build_egress_pool(cfg, tmp_path / "routes")
    client_ref: list[Trade2Client] = []
    searches: list[dict[str, Any]] = []
    fetches: list[list[str]] = []
    routes_seen: list[str | None] = []

    currencies = ["chaos", "divine", "exalted", "alch", "regal", "chaos", "divine", "exalted", "chaos", "divine"]
    amounts = [15.0, 0.15, 20.0, 3.0, 4.0, 16.0, 0.17, 22.0, 18.0, 0.2]

    def make_entries(batch: list[str]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for idx, iid in enumerate(batch):
            pos = int(iid.replace("sitemix", ""))
            cur = currencies[pos % len(currencies)]
            out.append(
                {
                    "id": iid,
                    "listing": {
                        "account": {"name": f"SiteMixSeller#{pos}"},
                        "indexed": "now",
                        "price": {"amount": float(amounts[pos % len(amounts)]), "currency": cur},
                    },
                    "item": {
                        "id": iid,
                        "baseType": "Waystone (Tier 15)",
                        "rarity": "Rare",
                        "corrupted": True,
                        "properties": [
                            {"name": "Revives Available", "values": [["0", 1]]},
                            {"name": "Monster Effectiveness", "values": [["+45%", 1]]},
                            {"name": "Item Rarity", "values": [["+20%", 1]]},
                            {"name": "Monster Rarity", "values": [["+10%", 1]]},
                            {"name": "Pack Size", "values": [["+10%", 1]]},
                            {"name": "Waystone Drop Chance", "values": [["+102%", 1]]},
                        ],
                        "explicitMods": [],
                    },
                }
            )
        return out

    def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None):
        route = client_ref[0].last_route_id if client_ref else None
        routes_seen.append(route)
        if "/search/poe2/" in url:
            searches.append(json.loads((body or b"{}").decode("utf-8")))
            ids = [f"sitemix{i}" for i in range(12)]
            return _json_response({"id": "qsite", "total": 25, "result": ids})
        if "/fetch/" in url:
            batch = url.split("/fetch/", 1)[1].split("?", 1)[0].split(",")
            fetches.append(batch)
            return _json_response({"result": make_entries(batch)})
        raise AssertionError(url)

    client = Trade2Client(cfg, tmp_path / "client", rate_limiter=pool, http_transport=fake_http)
    client_ref.append(client)
    client.metadata = Trade2Metadata(
        league=LEAGUE,
        map_filters={
            "tier": "map_tier",
            "revives": "map_revives",
            "item_rarity": "map_iir",
            "pack_size": "map_packsize",
            "monster_rarity": "map_rare_monsters",
            "monster_effectiveness": "map_magic_monsters",
            "waystone_drop_chance": "map_bonus",
        },
    )
    store = MarketStore(tmp_path / "market.db", clock=lambda: 1000.0)
    pricer = WaystonePricer(cfg, client, store, clock=lambda: 1000.0)
    est = pricer.price_waystone(_forced_live_item(), allow_live=True, force_live=True)

    # Exactly one search + one fetch of the first 10 IDs, no divine fallback.
    assert len(searches) == 1
    assert len(fetches) == 1 and fetches[0] == [f"sitemix{i}" for i in range(10)]
    sent = searches[0]
    assert sent["query"]["status"] == {"option": "securable"}
    assert sent["query"]["stats"] == []
    assert "trade_filters" not in sent["query"]["filters"]
    assert sent["query"]["filters"]["type_filters"]["filters"] == {
        "category": {"option": "map.waystone"},
        "rarity": {"option": "rare"},
    }
    assert sent["query"]["filters"]["misc_filters"]["filters"] == {
        "corrupted": {"option": "true"}
    }
    assert sent["query"]["filters"]["map_filters"]["filters"] == {
        "map_tier": {"min": 15, "max": 15},
        "map_revives": {"max": 0},
        "map_magic_monsters": {"min": 45},
        "map_iir": {"min": 20},
        "map_rare_monsters": {"min": 10},
        "map_packsize": {"min": 10},
        "map_bonus": {"min": 102},
    }
    assert sent["sort"] == {"price": "asc"}
    assert routes_seen and all(r in {"isp-1", "isp-2", "isp-3"} for r in routes_seen)

    assert [l.listing_id for l in est.live_results] == [f"sitemix{i}" for i in range(7)]
    assert [l.price_currency for l in est.live_results] == [
        "chaos", "divine", "exalted", "alch", "regal", "chaos", "divine"
    ]
    assert est.live_results[3].price_chaos is None
    assert est.live_results[4].price_chaos is None
    assert est.live_results[1].price_chaos is not None
    assert est.market_price is not None and est.market_price > 0
    assert est.price_tier != PriceTier.UNKNOWN
    assert est.total_matches == 25
    rows = store._conn.execute("SELECT COUNT(*) FROM listings").fetchone()[0]
    assert rows == 8  # alch + regal skipped at ingest, other 8 supported currencies stored
    store.close()


def test_live_check_defaults_to_2s_wait_and_10_id_single_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from waystone_oracle.market_store import MarketStore
    from waystone_oracle.pricing import WaystonePricer

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["league"] = LEAGUE
    cfg["global_min_spacing_seconds"] = 0
    cfg["auto_currency_rates"] = False
    cfg.pop("live_check_max_wait_seconds", None)
    cfg.pop("live_check_fetch_ids", None)
    client = Trade2Client(cfg, tmp_path, rate_limiter=NoLimitLimiter())
    client.metadata = Trade2Metadata(
        league=LEAGUE,
        map_filters={
            "tier": "map_tier",
            "revives": "map_revives",
            "item_rarity": "map_iir",
            "pack_size": "map_packsize",
            "monster_rarity": "map_rare_monsters",
            "monster_effectiveness": "map_magic_monsters",
            "waystone_drop_chance": "map_bonus",
        },
    )

    captured_waits: list[float] = []
    fetch_batches: list[list[str]] = []

    def fake_request_json(
        method: str,
        url: str,
        policy: str,
        payload: dict[str, Any] | None = None,
        pinned_route: str | None = None,
        max_wait_seconds: float = 45.0,
    ) -> dict[str, Any]:
        captured_waits.append(float(max_wait_seconds))
        if "/search/poe2/" in url:
            return {"id": "qlive", "total": 40, "result": [f"id{i}" for i in range(40)]}
        if "/fetch/" in url:
            ids_csv = url.split("/fetch/", 1)[1].split("?", 1)[0]
            fetch_batches.append(ids_csv.split(","))
            return {"result": []}
        return {"result": []}

    monkeypatch.setattr(client, "_request_json", fake_request_json)
    bucket = BucketKey(
        tier=15,
        corrupted=True,
        revives_zero=True,
        top_stats=(("waystone_drop_chance", 100),),
        exclude_bricks=False,
        currency="chaos",
        league=LEAGUE,
        status="band",
    )
    client.search_price_comparables(bucket, live_check=True)
    assert captured_waits == [pytest.approx(2.0), pytest.approx(2.0)]
    assert len(fetch_batches) == 1 and len(fetch_batches[0]) == 10

    store = MarketStore(tmp_path / "market.db", clock=lambda: 1000.0)
    pricer = WaystonePricer(cfg, client, store, clock=lambda: 1000.0)
    assert pricer._live_check_max_wait_seconds() == pytest.approx(2.0)
    store.close()


# ---------------------------------------------------------------------------
# 6. Proactive ISP-only background cache warmer (warm_cache_pass)
# ---------------------------------------------------------------------------


def _warm_test_cfg(**overrides: Any) -> dict[str, Any]:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["league"] = LEAGUE
    cfg["auto_currency_rates"] = False
    for key in (
        "warmer_interval_seconds",
        "warmer_refresh_fraction",
        "warmer_max_anchors_per_pass",
        "warmer_site_refresh_per_pass",
        "warmer_site_max_age_hours",
        "warmer_use_isp_only",
    ):
        cfg.pop(key, None)
    cfg.update(overrides)
    return cfg


def _warm_route_pool(
    tmp_path: Path,
    *,
    isps: tuple[str, ...] = ("isp-1", "isp-2", "isp-3"),
    include_direct: bool = True,
    clock: Any = None,
    sleeps: list[float] | None = None,
) -> EgressPool:
    routes: list[tuple[str, str | None]] = []
    if include_direct:
        routes.append(("direct", None))
    for idx, rid in enumerate(isps):
        routes.append((rid, f"http://127.0.0.1:{idx + 1}"))
    kwargs: dict[str, Any] = {}
    if clock is not None:
        kwargs["clock"] = clock
    if sleeps is not None:
        kwargs["sleeper"] = lambda dt: sleeps.append(float(dt))
    return EgressPool(routes, tmp_path / "routes", **kwargs)


class _WarmFakeClient:
    metadata = None

    def __init__(
        self,
        pool: EgressPool | None,
        responder: Any = None,
        *,
        barrier: threading.Barrier | None = None,
        barrier_first: int = 0,
    ) -> None:
        self._egress_pool = pool
        self.responder = responder or (
            lambda bucket: ([], f"https://example.test/{bucket.to_str()}", 0)
        )
        self.barrier = barrier
        self.barrier_first = barrier_first
        self.calls: list[tuple[BucketKey, str | None, tuple[str, ...] | None]] = []
        self._lock = threading.Lock()

    def search_price_comparables(
        self,
        bucket: BucketKey,
        pinned_route: str | None = None,
        allowed_route_ids: Any = None,
    ):
        with self._lock:
            self.calls.append(
                (
                    bucket,
                    pinned_route,
                    tuple(allowed_route_ids) if allowed_route_ids is not None else None,
                )
            )
            index = len(self.calls)
        if self.barrier is not None and index <= self.barrier_first:
            self.barrier.wait(timeout=3.0)
        return self.responder(bucket)


def _warm_listings(bucket: BucketKey, n: int = 5) -> tuple[list[ComparableListing], str, int]:
    thresholds = dict(bucket.top_stats)
    stats = WaystoneStats(
        monster_effectiveness=int(thresholds.get("monster_effectiveness", 0)),
        item_rarity=int(thresholds.get("item_rarity", 0)),
        monster_rarity=int(thresholds.get("monster_rarity", 0)),
        pack_size=int(thresholds.get("pack_size", 0)),
        waystone_drop_chance=int(thresholds.get("waystone_drop_chance", 0)),
    )
    listings = [
        ComparableListing(
            listing_id=f"{bucket.to_str()}-listing-{i}",
            account_name=f"Seller{i}",
            price_amount=float(10 + i),
            price_currency="chaos",
            indexed="2026-12-28T12:00:00Z",
            tier=bucket.tier,
            revives=0 if bucket.revives_zero else None,
            stats=stats,
            has_major_brick=False,
            price_chaos=float(10 + i),
        )
        for i in range(n)
    ]
    return listings, f"https://example.test/{bucket.to_str()}", n


def _seed_anchor_quotes(
    store: MarketStore,
    anchors: list[BucketKey],
    now: float,
    ages: dict[int, float],
    *,
    default_age: float = 300.0,
) -> None:
    for idx, anchor in enumerate(anchors):
        age = float(ages.get(idx, default_age))
        store.upsert_floor_quote(
            anchor,
            5.0,
            5.5,
            "chaos",
            5.0,
            5.5,
            5,
            50,
            "https://example.test/anchor",
            fetched_at=now - age,
        )


def _site_item(
    name: str,
    *,
    eff: int = 40,
    iir: int = 20,
    mrar: int = 10,
    pack: int = 8,
    drop: int = 90,
    tier: int = 15,
    corrupted: bool = True,
    rarity: str = "rare",
) -> WaystoneItem:
    return WaystoneItem(
        name=name,
        base_type=f"Waystone (Tier {tier})",
        tier=tier,
        corrupted=corrupted,
        revives=0,
        stats=WaystoneStats(
            monster_effectiveness=eff,
            item_rarity=iir,
            monster_rarity=mrar,
            pack_size=pack,
            waystone_drop_chance=drop,
        ),
        rarity=rarity,
    )


def test_market_store_site_quote_bucket_key_roundtrip(tmp_path: Path) -> None:
    store = MarketStore(tmp_path / "market.db", clock=lambda: 1000.0)
    item = _site_item(
        "Roundtrip",
        eff=47,
        iir=0,
        mrar=21,
        pack=0,
        drop=123,
        tier=16,
        corrupted=False,
        rarity="magic",
    )
    key = build_site_bucket_key(item, DEFAULT_CONFIG["thresholds"], LEAGUE)
    store.upsert_floor_quote(
        key, 3.0, 4.0, "any", 3.0, 4.0, 4, 20, "url", fetched_at=1000.0
    )

    row = store.get_quote_row(key)
    assert row is not None
    reconstructed = bucket_key_from_quote_row(row)
    assert reconstructed == key
    assert reconstructed.to_str() == row.query_key
    assert reconstructed.status == "site"
    assert reconstructed.currency == "any"
    assert reconstructed.rarity == "magic"
    assert reconstructed.max_stats == ()
    assert reconstructed.exclude_bricks is False
    # All positive header stats exact; zero stats omitted.
    assert reconstructed.top_stats == (
        ("monster_effectiveness", 47),
        ("monster_rarity", 21),
        ("waystone_drop_chance", 123),
    )
    assert "item_rarity" not in dict(reconstructed.top_stats)
    assert "pack_size" not in dict(reconstructed.top_stats)
    store.close()


def test_warm_cache_pass_proactively_refreshes_oldest_anchors_before_ttl(
    tmp_path: Path,
) -> None:
    now = [10000.0]
    cfg = _warm_test_cfg(warmer_site_refresh_per_pass=0)
    store = MarketStore(tmp_path / "market.db", clock=lambda: now[0])
    anchors = base_anchor_keys(LEAGUE, cfg["thresholds"])
    assert len(anchors) == 7
    # Anchors 2 (3000s) and 4 (1900s) are past 50% of the 3600s quote TTL
    # but BELOW full TTL: proactive refresh. Others (300s) are fresh.
    _seed_anchor_quotes(
        store,
        anchors,
        now[0],
        {2: 3000.0, 4: 1900.0},
        default_age=300.0,
    )
    pool = _warm_route_pool(tmp_path)
    client = _WarmFakeClient(pool)
    pricer = WaystonePricer(cfg, client, store, clock=lambda: now[0])

    done, msg = pricer.warm_cache_pass(max_jobs=1)
    assert done == 1
    assert len(client.calls) == 1
    assert client.calls[0][0] == anchors[2]  # oldest stale anchor first
    assert client.calls[0][1] in {"isp-1", "isp-2", "isp-3"}
    assert "1 job(s)" in msg and "1 ancre" in msg

    done2, _msg2 = pricer.warm_cache_pass(max_jobs=1)
    assert done2 == 1
    assert len(client.calls) == 2
    assert client.calls[1][0] == anchors[4]  # next stale anchor
    assert store.get_quote_row(anchors[2]).fetched_at == pytest.approx(now[0])
    assert store.get_quote_row(anchors[4]).fetched_at == pytest.approx(now[0])
    # Fresh anchors were never refreshed.
    assert store.get_quote_row(anchors[0]).fetched_at == pytest.approx(now[0] - 300.0)

    before = len(client.calls)
    done3, msg3 = pricer.warm_cache_pass()
    assert done3 == 0
    assert len(client.calls) == before
    assert msg3.startswith("Cache à jour (")
    store.close()


def test_warm_cache_pass_refreshes_site_buckets_oldest_first_and_updates_in_place(
    tmp_path: Path,
) -> None:
    now = [20000.0]
    cfg = _warm_test_cfg(
        warmer_max_anchors_per_pass=0,
        warmer_site_refresh_per_pass=2,
    )
    store = MarketStore(tmp_path / "market.db", clock=lambda: now[0])
    item_old = _site_item(
        "OldSite", eff=47, iir=0, mrar=21, pack=17, drop=123, tier=16, rarity="rare"
    )
    item_mid = _site_item(
        "MidSite", eff=33, iir=14, mrar=8, pack=6, drop=77, tier=15, rarity="magic"
    )
    item_fresh = _site_item("FreshSite", eff=20, iir=10, mrar=5, pack=4, drop=60)
    item_ancient = _site_item("AncientSite", eff=60, iir=40, mrar=30, pack=20, drop=150)
    key_old = build_site_bucket_key(item_old, cfg["thresholds"], LEAGUE)
    key_mid = build_site_bucket_key(item_mid, cfg["thresholds"], LEAGUE)
    key_fresh = build_site_bucket_key(item_fresh, cfg["thresholds"], LEAGUE)
    key_ancient = build_site_bucket_key(item_ancient, cfg["thresholds"], LEAGUE)

    site_ages = {
        key_old: 2500.0,
        key_mid: 2000.0,
        key_fresh: 900.0,
        key_ancient: 13.0 * 3600.0,
    }
    for key, age in site_ages.items():
        store.upsert_floor_quote(
            key,
            10.0,
            11.0,
            "any",
            10.0,
            11.0,
            5,
            50,
            "https://example.test/site",
            fetched_at=now[0] - age,
        )
    non_site = base_anchor_keys(LEAGUE, cfg["thresholds"])[0]
    store.upsert_floor_quote(
        non_site,
        2.0,
        2.5,
        "chaos",
        2.0,
        2.5,
        5,
        50,
        "https://example.test/other",
        fetched_at=now[0] - 5000.0,
    )
    total_rows = len(store.list_quote_rows(LEAGUE))

    candidates = store.list_site_quote_candidates(
        LEAGUE, cfg["anchor_ttl_minutes"] * 60 * 0.5, 12 * 3600
    )
    assert [key for _row, key in candidates] == [key_old, key_mid]
    expected_site_stats = {
        key_old: (
            ("monster_effectiveness", 47),
            ("monster_rarity", 21),
            ("pack_size", 17),
            ("waystone_drop_chance", 123),
        ),
        key_mid: (
            ("item_rarity", 14),
            ("monster_effectiveness", 33),
            ("monster_rarity", 8),
            ("pack_size", 6),
            ("waystone_drop_chance", 77),
        ),
    }
    for row, key in candidates:
        assert key.status == "site" and key.currency == "any"
        assert key.rarity in ("rare", "magic")
        assert key.max_stats == ()
        assert key.top_stats == expected_site_stats[key]
        assert bucket_key_from_quote_row(row) == key

    pool = _warm_route_pool(tmp_path)
    client = _WarmFakeClient(pool, responder=_warm_listings)
    pricer = WaystonePricer(cfg, client, store, clock=lambda: now[0])

    done, msg = pricer.warm_cache_pass(max_jobs=1)
    assert done == 1
    assert len(client.calls) == 1
    assert client.calls[0][0] == key_old
    assert client.calls[0][0].to_str() == key_old.to_str()
    assert "1 site" in msg
    # Same query_key updated in place + listings ingested (no duplicate quote row).
    old_row = store.get_quote_row(key_old)
    assert old_row is not None
    assert old_row.fetched_at == pytest.approx(now[0])
    assert old_row.total == 5
    assert old_row.n_sellers == 5
    assert len(store.list_quote_rows(LEAGUE)) == total_rows
    _q_cnt, listing_cnt = store.get_stats_counts(
        LEAGUE, cfg["anchor_ttl_minutes"] * 60, cfg["listing_ttl_minutes"] * 60
    )
    assert listing_cnt == 5
    assert store.get_quote_row(key_mid).fetched_at == pytest.approx(now[0] - 2000.0)
    assert store.get_quote_row(key_fresh).fetched_at == pytest.approx(now[0] - 900.0)
    assert store.get_quote_row(key_ancient).fetched_at == pytest.approx(
        now[0] - 13.0 * 3600.0
    )
    assert store.get_quote_row(non_site).fetched_at == pytest.approx(now[0] - 5000.0)

    done2, _msg2 = pricer.warm_cache_pass(max_jobs=1)
    assert done2 == 1
    assert len(client.calls) == 2
    assert client.calls[1][0] == key_mid
    assert store.get_quote_row(key_mid).fetched_at == pytest.approx(now[0])

    before = len(client.calls)
    done3, msg3 = pricer.warm_cache_pass()
    assert done3 == 0
    assert len(client.calls) == before
    assert msg3.startswith("Cache à jour (")
    store.close()


def test_warm_cache_pass_one_job_per_isp_route_parallel_never_direct_and_next_pass(
    tmp_path: Path,
) -> None:
    now = [30000.0]
    cfg = _warm_test_cfg(
        warmer_max_anchors_per_pass=2,
        warmer_site_refresh_per_pass=2,
    )
    store = MarketStore(tmp_path / "market.db", clock=lambda: now[0])
    anchors = base_anchor_keys(LEAGUE, cfg["thresholds"])
    # 2 stale anchors (oldest first) -> indices 3 (3000s) then 5 (2500s).
    _seed_anchor_quotes(
        store, anchors, now[0], {3: 3000.0, 5: 2500.0}, default_age=200.0
    )
    site_a = build_site_bucket_key(
        _site_item("SiteA", eff=41, iir=11, mrar=7, pack=5, drop=91),
        cfg["thresholds"],
        LEAGUE,
    )
    site_b = build_site_bucket_key(
        _site_item("SiteB", eff=32, iir=12, mrar=6, pack=4, drop=82),
        cfg["thresholds"],
        LEAGUE,
    )
    store.upsert_floor_quote(
        site_a, 9.0, 10.0, "any", 9.0, 10.0, 4, 40, "url", fetched_at=now[0] - 2200.0
    )
    store.upsert_floor_quote(
        site_b, 8.0, 9.0, "any", 8.0, 9.0, 4, 40, "url", fetched_at=now[0] - 1900.0
    )

    pool = _warm_route_pool(tmp_path)
    barrier = threading.Barrier(3)
    client = _WarmFakeClient(pool, barrier=barrier, barrier_first=3)
    pricer = WaystonePricer(cfg, client, store, clock=lambda: now[0])

    done, msg = pricer.warm_cache_pass()
    assert done == 3
    assert "3 job(s)" in msg and "(2 ancres, 1 site)" in msg
    first_calls = list(client.calls)
    assert len(first_calls) == 3
    routes = [route for _bucket, route, _allowed in first_calls]
    assert set(routes) == {"isp-1", "isp-2", "isp-3"}
    assert "direct" not in routes
    assert all(
        pinned in {"isp-1", "isp-2", "isp-3"} and allowed == (pinned,)
        for _bucket, pinned, allowed in first_calls
    )
    assert {bucket for bucket, _route, _allowed in first_calls} == {
        anchors[3],
        anchors[5],
        site_a,
    }
    assert site_b not in {bucket for bucket, _route, _allowed in first_calls}

    # Next pass picks the remaining candidate (site_b), still one job max.
    done2, _msg2 = pricer.warm_cache_pass()
    assert done2 == 1
    assert len(client.calls) == 4
    assert client.calls[-1][0] == site_b
    assert client.calls[-1][1] in {"isp-1", "isp-2", "isp-3"}
    assert client.calls[-1][1] != "direct"

    done3, msg3 = pricer.warm_cache_pass()
    assert done3 == 0
    assert len(client.calls) == 4
    assert msg3.startswith("Cache à jour (")
    store.close()


def test_warm_cache_pass_skips_waiting_and_blocked_isp_routes_without_sleeping(
    tmp_path: Path,
) -> None:
    now = [40000.0]
    cfg = _warm_test_cfg(warmer_max_anchors_per_pass=2)
    store = MarketStore(tmp_path / "market.db", clock=lambda: now[0])
    anchors = base_anchor_keys(LEAGUE, cfg["thresholds"])
    _seed_anchor_quotes(
        store, anchors, now[0], {0: 3200.0, 1: 2600.0}, default_age=100.0
    )
    clock = [1000.0]
    sleeps: list[float] = []
    pool = _warm_route_pool(
        tmp_path,
        isps=("isp-1", "isp-2", "isp-3"),
        include_direct=True,
        clock=lambda: clock[0],
        sleeps=sleeps,
    )
    # isp-1 has a pending pacing wait (not blocked); isp-2 is 429-blocked.
    pool.acquire_route("isp-1", "search")
    pool.update_route_response("isp-2", "search", 429, {"Retry-After": "600"})
    client = _WarmFakeClient(pool)
    pricer = WaystonePricer(cfg, client, store, clock=lambda: now[0])

    done, msg = pricer.warm_cache_pass()
    assert done == 1
    assert len(client.calls) == 1
    assert client.calls[0][1] == "isp-3"
    assert client.calls[0][2] == ("isp-3",)
    assert "1 job(s)" in msg
    assert sleeps == []  # blocked/waiting routes are skipped, never slept on

    # Block the last usable ISP too: direct is still free but MUST NOT be used.
    pool.update_route_response("isp-3", "search", 429, {"Retry-After": "600"})
    before = len(client.calls)
    done2, msg2 = pricer.warm_cache_pass()
    assert done2 == 0
    assert msg2 == "Veille cache ISP en attente (quotas IP occupés)"
    assert len(client.calls) == before
    assert sleeps == []
    assert all(route != "direct" for _b, route, _a in client.calls)
    store.close()


def test_warm_cache_pass_without_isp_routes_skips_and_never_uses_direct(
    tmp_path: Path,
) -> None:
    now = [45000.0]
    cfg = _warm_test_cfg(warmer_max_anchors_per_pass=2)
    store = MarketStore(tmp_path / "market.db", clock=lambda: now[0])
    anchors = base_anchor_keys(LEAGUE, cfg["thresholds"])
    _seed_anchor_quotes(store, anchors, now[0], {0: 3000.0}, default_age=100.0)

    # Pool with only `direct`: no ISP route at all.
    direct_only = _warm_route_pool(
        tmp_path / "direct", isps=(), include_direct=True
    )
    client_direct = _WarmFakeClient(direct_only)
    pricer_direct = WaystonePricer(
        cfg, client_direct, store, clock=lambda: now[0]
    )
    done, msg = pricer_direct.warm_cache_pass()
    assert done == 0
    assert "aucune route ISP" in msg
    assert client_direct.calls == []

    # No egress pool at all (single legacy client): still skip, never direct.
    client_no_pool = _WarmFakeClient(None)
    pricer_no_pool = WaystonePricer(
        cfg, client_no_pool, store, clock=lambda: now[0]
    )
    done2, msg2 = pricer_no_pool.warm_cache_pass()
    assert done2 == 0
    assert "aucune route ISP" in msg2
    assert client_no_pool.calls == []
    store.close()


def test_warm_cache_pass_concurrency_guard_and_partial_route_errors(
    tmp_path: Path,
) -> None:
    # --- Concurrency guard: a second pass returns immediately while one runs ---
    now = [50000.0]
    cfg = _warm_test_cfg(warmer_max_anchors_per_pass=1, warmer_site_refresh_per_pass=0)
    store = MarketStore(tmp_path / "market.db", clock=lambda: now[0])
    anchors = base_anchor_keys(LEAGUE, cfg["thresholds"])
    _seed_anchor_quotes(store, anchors, now[0], {0: 3000.0}, default_age=100.0)
    pool = _warm_route_pool(tmp_path)
    entered = threading.Event()
    release = threading.Event()

    class BlockingClient:
        metadata = None
        _egress_pool = pool

        def search_price_comparables(
            self,
            bucket: BucketKey,
            pinned_route: str | None = None,
            allowed_route_ids: Any = None,
        ):
            entered.set()
            assert release.wait(3.0)
            return [], f"https://example.test/{bucket.to_str()}", 0

    pricer = WaystonePricer(cfg, BlockingClient(), store, clock=lambda: now[0])
    first_result: dict[str, tuple[int, str]] = {}
    worker = threading.Thread(
        target=lambda: first_result.setdefault("value", pricer.warm_cache_pass())
    )
    worker.start()
    assert entered.wait(2.0)
    assert pricer.warm_cache_pass() == (0, "Veille cache déjà en cours")
    release.set()
    worker.join(timeout=3.0)
    assert not worker.is_alive()
    assert first_result["value"][0] == 1
    store.close()

    # --- Partial route errors: failed route collected, others still refreshed ---
    now2 = [60000.0]
    cfg2 = _warm_test_cfg(warmer_max_anchors_per_pass=3, warmer_site_refresh_per_pass=0)
    store2 = MarketStore(tmp_path / "market2.db", clock=lambda: now2[0])
    anchors2 = base_anchor_keys(LEAGUE, cfg2["thresholds"])
    _seed_anchor_quotes(
        store2,
        anchors2,
        now2[0],
        {1: 4000.0, 2: 3000.0, 3: 2000.0},
        default_age=100.0,
    )
    pool2 = _warm_route_pool(tmp_path / "routes2")
    context: dict[str, Any] = {}

    class FlakyClient(_WarmFakeClient):
        def search_price_comparables(
            self,
            bucket: BucketKey,
            pinned_route: str | None = None,
            allowed_route_ids: Any = None,
        ):
            if pinned_route == "isp-2":
                with self._lock:
                    self.calls.append(
                        (
                            bucket,
                            pinned_route,
                            tuple(allowed_route_ids) if allowed_route_ids is not None else None,
                        )
                    )
                raise RuntimeError("boom-isp2")
            return super().search_price_comparables(
                bucket, pinned_route=pinned_route, allowed_route_ids=allowed_route_ids
            )

    flaky = FlakyClient(pool2)
    context["client"] = flaky
    pricer2 = WaystonePricer(cfg2, flaky, store2, clock=lambda: now2[0])
    done, msg = pricer2.warm_cache_pass()
    assert done == 2
    assert len(flaky.calls) == 3
    assert "2 job(s)" in msg
    assert "1 erreur(s)" in msg and "isp-2" in msg
    # Succeeded anchors were refreshed; the failed one is still stale for retry.
    assert store2.get_quote_row(anchors2[1]).fetched_at == pytest.approx(now2[0])
    assert store2.get_quote_row(anchors2[2]).fetched_at == pytest.approx(now2[0] - 3000.0)
    assert store2.get_quote_row(anchors2[3]).fetched_at == pytest.approx(now2[0])
    store2.close()


# ---------------------------------------------------------------------------
# Wave 1: modifier-count site filter payload + calibration log
# ---------------------------------------------------------------------------


def test_build_price_query_site_min_mod_count_adds_pseudo_affix_stat(tmp_path: Path) -> None:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    client = Trade2Client(cfg, tmp_path, rate_limiter=NoLimitLimiter())
    meta = Trade2Metadata(
        league=LEAGUE,
        map_filters={
            "tier": "map_tier",
            "revives": "map_revives",
            "item_rarity": "map_iir",
            "pack_size": "map_packsize",
            "monster_rarity": "map_rare_monsters",
            "monster_effectiveness": "map_magic_monsters",
            "waystone_drop_chance": "map_bonus",
        },
    )
    base_bucket = build_site_bucket_key(
        WaystoneItem(
            name="ModsPayload", base_type="Waystone (Tier 15)", tier=15,
            corrupted=False, revives=0, stats=WaystoneStats(waystone_drop_chance=100),
            rarity="rare",
        ),
        DEFAULT_CONFIG["thresholds"], LEAGUE,
    )
    base_payload = client.build_price_query(base_bucket, meta)
    assert base_payload["query"]["stats"] == []
    assert (
        base_payload["query"]["filters"]["map_filters"]["filters"]["map_revives"]
        == {"max": 0}
    )

    mod_bucket = build_site_bucket_key(
        WaystoneItem(
            name="ModsPayload", base_type="Waystone (Tier 15)", tier=15,
            corrupted=False, revives=0, stats=WaystoneStats(waystone_drop_chance=100),
            rarity="rare", modifier_count=8,
        ),
        DEFAULT_CONFIG["thresholds"], LEAGUE,
        config={"waystone_mod_count_filter": True},
    )
    assert mod_bucket.min_mod_count == 8
    payload = client.build_price_query(mod_bucket, meta)
    assert payload["query"]["stats"] == [
        {
            "type": "and",
            "filters": [
                {
                    "id": "pseudo.pseudo_number_of_affix_mods",
                    "value": {"min": 8},
                }
            ],
        }
    ]
    # Rest of the site payload shape stays identical.
    assert payload["query"]["status"] == {"option": "securable"}
    assert payload["query"]["filters"]["type_filters"]["filters"]["rarity"] == {"option": "rare"}
    assert "trade_filters" not in payload["query"]["filters"]
    assert (
        payload["query"]["filters"]["map_filters"]["filters"]["map_revives"]
        == {"max": 0}
    )


def test_market_store_calibration_log_summary_and_filters(tmp_path: Path) -> None:
    now = [1000.0]
    store = MarketStore(tmp_path / "market.db", clock=lambda: now[0])
    # Safe empty summary + table exists without bumping schema version.
    empty = store.calibration_summary()
    assert empty["count"] == 0
    assert empty["within_15pct"] == 0.0
    assert empty["median_abs_pct_error"] is None
    assert set(empty["by_confidence"]) >= {"Fiable", "À confirmer", "Peu fiable"}
    assert int(store._conn.execute("PRAGMA user_version").fetchone()[0]) == 4

    # Invalid entries are skipped safely.
    assert store.log_price_calibration(LEAGUE, 15, "Fiable", 0.0, 10.0) is False
    assert store.log_price_calibration(LEAGUE, 15, "Fiable", 10.0, -1.0) is False
    assert store.log_price_calibration(LEAGUE, 15, "Fiable", float("nan"), 10.0) is False
    assert store.log_price_calibration(LEAGUE, 15, "Fiable", 10.0, float("inf")) is False
    assert store.log_price_calibration(LEAGUE, 15, "Fiable", True, 10.0) is False

    assert store.log_price_calibration(LEAGUE, 15, "Fiable", 10.0, 11.0, "isp-1") is True  # 10 %
    now[0] = 1200.0
    assert store.log_price_calibration(LEAGUE, 16, "À confirmer", 10.0, 8.0, "isp-2") is True  # 20 %
    assert store.log_price_calibration(LEAGUE, 15, "Peu fiable", 10.0, 20.0) is True  # 100 %
    assert store.log_price_calibration("Standard", 15, "Fiable", 100.0, 101.0) is True  # 1 %

    summary = store.calibration_summary(league=LEAGUE)
    assert summary["count"] == 3
    assert summary["within_15pct"] == pytest.approx(1.0 / 3.0)
    assert summary["median_abs_pct_error"] == pytest.approx(20.0)
    assert summary["by_confidence"]["Fiable"] == {
        "count": 1, "within_15pct": 1.0,
    }
    assert summary["by_confidence"]["À confirmer"] == {
        "count": 1, "within_15pct": 0.0,
    }
    assert summary["by_confidence"]["Peu fiable"] == {
        "count": 1, "within_15pct": 0.0,
    }
    # Relative error is stored as an absolute fraction.
    row = store._conn.execute(
        "SELECT local_price_c, live_price_c, relative_error, route FROM price_calibration "
        "WHERE league = ? ORDER BY id ASC LIMIT 1",
        (LEAGUE,),
    ).fetchone()
    assert row["relative_error"] == pytest.approx(0.10)
    assert row["route"] == "isp-1"

    # League filter + since_seconds window (clock now = 1200; first log at 1000).
    all_summary = store.calibration_summary()
    assert all_summary["count"] == 4
    assert all_summary["within_15pct"] == pytest.approx(0.5)
    recent = store.calibration_summary(league=LEAGUE, since_seconds=100.0)
    assert recent["count"] == 2
    assert recent["median_abs_pct_error"] == pytest.approx(60.0)
    store.close()


def test_site_bucket_all_positive_stats_examples_and_payload_includes_all(tmp_path: Path) -> None:
    thresholds = DEFAULT_CONFIG["thresholds"]
    cases = [
        (
            WaystoneStats(
                item_rarity=26,
                pack_size=7,
                monster_rarity=48,
                monster_effectiveness=45,
                waystone_drop_chance=125,
            ),
            {
                "item_rarity": 26,
                "monster_effectiveness": 45,
                "monster_rarity": 48,
                "pack_size": 7,
                "waystone_drop_chance": 125,
            },
        ),
        (
            WaystoneStats(
                item_rarity=68,
                pack_size=8,
                monster_rarity=0,
                monster_effectiveness=0,
                waystone_drop_chance=100,
            ),
            {"item_rarity": 68, "pack_size": 8, "waystone_drop_chance": 100},
        ),
        (
            WaystoneStats(item_rarity=27, waystone_drop_chance=85),
            {"item_rarity": 27, "waystone_drop_chance": 85},
        ),
        (
            WaystoneStats(monster_effectiveness=20),
            {"monster_effectiveness": 20},
        ),
        (WaystoneStats(), {}),
    ]
    for idx, (stats, expected) in enumerate(cases):
        item = WaystoneItem(
            name=f"Sel{idx}",
            base_type="Waystone (Tier 16)" if idx == 1 else "Waystone (Tier 15)",
            tier=16 if idx == 1 else 15,
            corrupted=True,
            revives=0,
            stats=stats,
        )
        bucket = build_site_bucket_key(item, thresholds, LEAGUE)
        assert dict(bucket.top_stats) == expected
        assert bucket.top_stats == tuple(sorted(bucket.top_stats))
        assert bucket.status == "site" and bucket.currency == "any"
        assert bucket.max_stats == ()

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    client = Trade2Client(cfg, tmp_path, rate_limiter=NoLimitLimiter())
    meta = Trade2Metadata(
        league=LEAGUE,
        map_filters={
            "tier": "map_tier",
            "revives": "map_revives",
            "item_rarity": "map_iir",
            "pack_size": "map_packsize",
            "monster_rarity": "map_rare_monsters",
            "monster_effectiveness": "map_magic_monsters",
            "waystone_drop_chance": "map_bonus",
        },
    )
    item = WaystoneItem(
        name="PayloadAllStats",
        base_type="Waystone (Tier 15)",
        tier=15,
        corrupted=True,
        revives=0,
        stats=WaystoneStats(
            item_rarity=26,
            pack_size=7,
            monster_rarity=48,
            monster_effectiveness=45,
            waystone_drop_chance=125,
        ),
    )
    bucket = build_site_bucket_key(item, thresholds, LEAGUE)
    payload = client.build_price_query(bucket, meta)
    filters = payload["query"]["filters"]
    assert "trade_filters" not in filters
    map_filters = filters["map_filters"]["filters"]
    assert map_filters == {
        "map_tier": {"min": 15, "max": 15},
        "map_revives": {"max": 0},
        "map_iir": {"min": 26},
        "map_packsize": {"min": 7},
        "map_rare_monsters": {"min": 48},
        "map_magic_monsters": {"min": 45},
        "map_bonus": {"min": 125},
    }
    # All positive stats present, exact min only (no max). Revives is max 0.
    for key, flt in map_filters.items():
        if key in {"map_tier", "map_revives"}:
            continue
        assert set(flt) == {"min"}
    # All-zero item degrades safely to a floor query (tier + revives only).
    empty_item = WaystoneItem(
        name="Zero", base_type="Waystone (Tier 15)", tier=15,
        corrupted=False, revives=3, stats=WaystoneStats(),
    )
    empty_payload = client.build_price_query(
        build_site_bucket_key(empty_item, thresholds, LEAGUE), meta
    )
    assert empty_payload["query"]["filters"]["map_filters"]["filters"] == {
        "map_tier": {"min": 15, "max": 15},
        "map_revives": {"min": 1},
    }


def test_market_store_migration_v4_purges_thin_site_quotes_and_expensive_divine(
    tmp_path: Path,
) -> None:
    import sqlite3

    db = tmp_path / "market_v4.db"
    store = MarketStore(db, clock=lambda: 1000.0)
    thresholds = DEFAULT_CONFIG["thresholds"]
    thin_site = BucketKey(
        tier=15,
        corrupted=True,
        revives_zero=True,
        top_stats=(("monster_effectiveness", 45),),
        exclude_bricks=False,
        currency="any",
        league=LEAGUE,
        status="site",
        rarity="rare",
    )
    dense_site = build_site_bucket_key(
        WaystoneItem(
            name="Dense",
            base_type="Waystone (Tier 15)",
            tier=15,
            corrupted=True,
            revives=0,
            stats=WaystoneStats(monster_effectiveness=50, waystone_drop_chance=130),
        ),
        thresholds,
        LEAGUE,
    )
    anchor = base_anchor_keys(LEAGUE, thresholds)[0]
    store.upsert_floor_quote(
        thin_site, 140.0, 140.0, "any", 140.0, 140.0, 2, 9, "u", fetched_at=1000.0
    )
    store.upsert_floor_quote(
        dense_site, 17.0, 17.0, "any", 17.0, 17.0, 5, 50, "u", fetched_at=1000.0
    )
    store.upsert_floor_quote(
        anchor, 3.0, 3.0, "chaos", 3.0, 3.0, 5, 100, "u", fetched_at=1000.0
    )

    def mk(lid: str, seller: str, amount: float, currency: str) -> ComparableListing:
        return ComparableListing(
            listing_id=lid,
            account_name=seller,
            price_amount=amount,
            price_currency=currency,
            indexed="now",
            tier=15,
            revives=0,
            stats=WaystoneStats(
                monster_effectiveness=45, waystone_drop_chance=125
            ),
            has_major_brick=False,
        )

    store.upsert_listings(
        LEAGUE,
        True,
        [
            mk("div-bad", "S1", 7.0, "divine"),   # 168c >= 80 -> purged
            mk("div-cheap", "S2", 2.0, "divine"),  # 48c -> kept
            mk("chaos-big", "S3", 140.0, "chaos"),  # kept
        ],
        divine_to_chaos=24.0,
    )
    store.close()

    conn = sqlite3.connect(db)
    conn.execute("PRAGMA user_version = 3")
    conn.commit()
    conn.close()

    store2 = MarketStore(db, clock=lambda: 1000.0)
    version = int(store2._conn.execute("PRAGMA user_version").fetchone()[0])
    quote_keys = {
        str(r["query_key"])
        for r in store2._conn.execute("SELECT query_key FROM floor_quotes").fetchall()
    }
    listing_ids = {
        str(r["listing_id"])
        for r in store2._conn.execute("SELECT listing_id FROM listings").fetchall()
    }
    assert version == 4
    assert thin_site.to_str() not in quote_keys
    assert dense_site.to_str() in quote_keys
    assert anchor.to_str() in quote_keys
    assert listing_ids == {"div-cheap", "chaos-big"}
    store2.close()
