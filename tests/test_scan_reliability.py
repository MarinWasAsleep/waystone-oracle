"""Reliability tests for stash scanning (persistent cache, route spreading,
server-side tier filter, partition search reduction).

Every test uses an in-memory fake HTTP transport: no live API/network calls.
"""

from __future__ import annotations

import copy
import json
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

import pytest

from waystone_oracle.config import DEFAULT_CONFIG
from waystone_oracle.models import PriceEstimate, PriceTier, WaystoneItem, WaystoneStats
from waystone_oracle.rate_limiter import EgressPool, parse_egress_routes
from waystone_oracle.scan_snapshot import _item_to_dict, save_scan_snapshot
from waystone_oracle.tab_cache import save_tab_cache
from waystone_oracle.trade_client import Trade2Client, Trade2Metadata

LEAGUE = "Conquerors of Wraeclast"

_FIELD_ATTR = {
    "map_tier": "tier",
    "map_bonus": "drop",
    "map_iir": "iir",
    "map_packsize": "pack",
    "map_magic_monsters": "eff",
    "map_rare_monsters": "mrar",
    "map_revives": "rev",
}


class NoLimitLimiter:
    def acquire(self, policy: str, max_wait_seconds: float | None = None) -> float:
        return 0.0

    def update_from_response(
        self, policy: str, status_code: int, headers: dict[str, str]
    ) -> float:
        return 0.0


def _sample_metadata_payloads() -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    leagues = [{"id": LEAGUE}, {"id": "Standard"}]
    filters = [
        {
            "id": "map_filters",
            "title": "Endgame Filters",
            "filters": [
                {"id": "map_tier", "text": "Waystone Tier"},
                {"id": "map_packsize", "text": "Waystone Packsize"},
                {"id": "map_magic_monsters", "text": "Monster Effectiveness"},
                {"id": "map_iir", "text": "Waystone IIR"},
                {"id": "map_rare_monsters", "text": "Monster Rarity"},
                {"id": "map_revives", "text": "Waystone Revives"},
                {"id": "map_bonus", "text": "Waystone Drop Chance"},
            ],
        }
    ]
    stats = [
        {
            "id": "explicit",
            "entries": [
                {
                    "id": "explicit.stat_4181072906",
                    "text": "Players have #% less Recovery Rate of Life and Energy Shield",
                },
                {"id": "explicit.stat_3376488707", "text": "#% maximum Player Resistances"},
            ],
        }
    ]
    return leagues, filters, stats


def _make_dataset(
    count: int,
    *,
    tiers: tuple[int, ...] = (15,),
    tab: str = "~price 1 mirror",
    id_prefix: str = "w",
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for i in range(count):
        items.append(
            {
                "id": f"{id_prefix}{i:04d}",
                "tier": tiers[i % len(tiers)],
                "drop": 70 + (i * 7) % 70,
                "iir": 20 + (i * 5) % 40,
                "pack": 10 + (i * 3) % 20,
                "eff": 20 + (i * 11) % 30,
                "mrar": 20 + (i * 13) % 25,
                "rev": i % 3,
                "tab": tab,
                "x": i % 12,
                "y": i // 12,
                "account": "Exile#1",
            }
        )
    return items


def _entry_for(item: dict[str, Any]) -> dict[str, Any]:
    props: list[dict[str, Any]] = [
        {"name": "Waystone Drop Chance", "values": [[f"+{item['drop']}%", 1]]},
        {"name": "Waystone IIR", "values": [[f"+{item['iir']}%", 1]]},
        {"name": "Waystone Packsize", "values": [[f"+{item['pack']}%", 1]]},
        {"name": "Monster Effectiveness", "values": [[f"+{item['eff']}%", 1]]},
        {"name": "Monster Rarity", "values": [[f"+{item['mrar']}%", 1]]},
        {"name": "Revives Available", "values": [[str(item["rev"]), 1]]},
    ]
    return {
        "id": item["id"],
        "listing": {
            "account": {"name": item.get("account", "Exile#1")},
            "stash": {
                "name": item.get("tab", "~price 1 mirror"),
                "x": item.get("x", 0),
                "y": item.get("y", 0),
            },
            "price": {"amount": 1, "currency": "mirror"},
        },
        "item": {
            "id": item["id"],
            "baseType": f"Waystone (Tier {item['tier']})",
            "corrupted": True,
            "properties": props,
        },
    }


def _make_transport(
    dataset: list[dict[str, Any]],
    *,
    forbid_fetch: bool = False,
    on_request: Any = None,
) -> tuple[Any, dict[str, Any]]:
    leagues, filters, stats = _sample_metadata_payloads()
    by_id = {it["id"]: it for it in dataset}
    state: dict[str, Any] = {
        "search_payloads": [],
        "fetch_batches": [],
        "search_qids": {},
    }

    def fake_http(
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
    ) -> tuple[int, dict[str, str], bytes]:
        if url.endswith("/data/leagues"):
            return 200, {}, json.dumps({"result": leagues}).encode("utf-8")
        if url.endswith("/data/filters"):
            return 200, {}, json.dumps({"result": filters}).encode("utf-8")
        if url.endswith("/data/stats"):
            return 200, {}, json.dumps({"result": stats}).encode("utf-8")
        if "/search/poe2/" in url:
            payload = json.loads((body or b"{}").decode("utf-8"))
            state["search_payloads"].append(payload)
            if on_request is not None:
                on_request("search", payload)
            conds = (
                payload.get("query", {})
                .get("filters", {})
                .get("map_filters", {})
                .get("filters", {})
            )
            matched: list[str] = []
            for it in dataset:
                ok = True
                for fid, cond in conds.items():
                    attr = _FIELD_ATTR.get(fid)
                    if attr is None or not isinstance(cond, dict):
                        continue
                    val = int(it[attr])
                    if "min" in cond and val < int(cond["min"]):
                        ok = False
                        break
                    if "max" in cond and val > int(cond["max"]):
                        ok = False
                        break
                if ok:
                    matched.append(it["id"])
            qid = f"q{len(state['search_payloads'])}"
            state["search_qids"][qid] = set(matched)
            return (
                200,
                {},
                json.dumps(
                    {"id": qid, "total": len(matched), "result": matched[:50]}
                ).encode("utf-8"),
            )
        if "/fetch/" in url:
            if forbid_fetch:
                raise AssertionError("unexpected /fetch request")
            parsed = urllib.parse.urlparse(url)
            qid = urllib.parse.parse_qs(parsed.query).get("query", [""])[0]
            ids_csv = parsed.path.rsplit("/", 1)[-1]
            batch = [iid for iid in ids_csv.split(",") if iid]
            state["fetch_batches"].append(batch)
            if on_request is not None:
                on_request("fetch", batch)
            result = []
            for iid in batch:
                it = by_id.get(iid)
                if it is not None:
                    result.append(_entry_for(it))
            return 200, {}, json.dumps({"result": result}).encode("utf-8")
        raise AssertionError(url)

    return fake_http, state


def _make_cfg(**overrides: Any) -> dict[str, Any]:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["auto_currency_rates"] = False
    cfg["global_min_spacing_seconds"] = 0
    cfg["league"] = LEAGUE
    cfg.update(overrides)
    return cfg


def _estimate_for_item(
    item_id: str,
    *,
    stash_name: str,
    tier: int = 15,
    name: str = "Waystone",
) -> PriceEstimate:
    item = WaystoneItem(
        name=name,
        base_type=f"Waystone (Tier {tier})",
        tier=tier,
        corrupted=True,
        revives=1,
        stats=WaystoneStats(
            item_rarity=30,
            pack_size=15,
            monster_rarity=25,
            monster_effectiveness=35,
            waystone_drop_chance=90,
        ),
        explicit_mods=[],
        brick_mods=[],
        x=1,
        y=2,
        stash_name=stash_name,
        item_id=item_id,
    )
    return PriceEstimate(
        item=item,
        price_tier=PriceTier.BLUE,
        currency="chaos",
        quick_sell=1.0,
        market_price=2.0,
        distinct_sellers=3,
        reason="test",
    )


def test_stash_cache_hit_skips_fetch_and_preserves_cached_items(tmp_path: Path) -> None:
    dataset = _make_dataset(6)
    dataset[5]["tab"] = "Autre onglet"
    transport, state = _make_transport(dataset)
    cfg = _make_cfg()
    client = Trade2Client(cfg, tmp_path, rate_limiter=NoLimitLimiter(), http_transport=transport)
    messages: list[str] = []

    matched, tabs = client.fetch_stash_waystones(
        "Exile#1", "~price 1 mirror", on_progress=messages.append
    )
    assert len(matched) == 5
    assert tabs == ["Autre onglet", "~price 1 mirror"]
    assert state["fetch_batches"]
    assert client.stash_items_cache_path.exists()

    # Same scan with a transport that forbids /fetch entirely: every active id
    # must be served from the persistent listing cache (other tab preserved too).
    fetch_batches_before = len(state["fetch_batches"])
    transport2, state2 = _make_transport(dataset, forbid_fetch=True)
    client2 = Trade2Client(cfg, tmp_path, rate_limiter=NoLimitLimiter(), http_transport=transport2)
    messages2: list[str] = []
    matched2, tabs2 = client2.fetch_stash_waystones(
        "Exile#1", "~price 1 mirror", on_progress=messages2.append
    )
    assert len(matched2) == 5
    assert {it.item_id for it in matched2} == {it.item_id for it in matched}
    assert all((it.stash_name or "") == "~price 1 mirror" for it in matched2)
    assert tabs2 == ["Autre onglet", "~price 1 mirror"]
    assert len(state["fetch_batches"]) == fetch_batches_before
    assert state2["fetch_batches"] == []
    assert any(
        "Cache stash" in msg and "en cache" in msg and "à récupérer" in msg
        for msg in messages2
    )


def test_stash_cache_is_seeded_from_last_scan_and_tab_snapshots(tmp_path: Path) -> None:
    dataset = _make_dataset(2)
    est0 = _estimate_for_item("w0000", stash_name="~price 1 mirror", name="FromLastScan")
    est1 = _estimate_for_item("w0001", stash_name="Autre onglet", name="FromTabCache")
    assert save_scan_snapshot(
        tmp_path / "last_scan.json", [est0], tab="~price 1 mirror", account="Exile#1"
    )
    assert save_tab_cache(
        tmp_path / "tabs_last_scan.json",
        {"Autre onglet": {"saved_at": time.time(), "estimates": [est1]}},
    )

    transport, state = _make_transport(dataset, forbid_fetch=True)
    client = Trade2Client(
        _make_cfg(), tmp_path, rate_limiter=NoLimitLimiter(), http_transport=transport
    )
    matched, tabs = client.fetch_stash_waystones("Exile#1", "~price 1 mirror")
    assert state["fetch_batches"] == []
    assert [it.name for it in matched] == ["FromLastScan"]
    assert tabs == ["Autre onglet", "~price 1 mirror"]
    raw = json.loads(client.stash_items_cache_path.read_text(encoding="utf-8"))
    assert raw["version"] >= 1
    assert "w0000" in raw["entries"] and "w0001" in raw["entries"]


def test_stash_cache_seed_does_not_overwrite_newer_cache_entry(tmp_path: Path) -> None:
    cached_item = _estimate_for_item("w0000", stash_name="~price 1 mirror", name="Kept").item
    cache_payload = {
        "version": 1,
        "saved_at": time.time(),
        "entries": {
            "w0000": {"updated_at": 9_000_000_000.0, "item": _item_to_dict(cached_item)}
        },
    }
    (tmp_path / "stash_items_cache.json").write_text(
        json.dumps(cache_payload), encoding="utf-8"
    )
    old_snapshot = {
        "version": 6,
        "saved_at": 10.0,
        "estimates": [
            {
                "item": _item_to_dict(
                    _estimate_for_item(
                        "w0000", stash_name="~price 1 mirror", name="OldSnapshot"
                    ).item
                ),
                "price_tier": "BLUE",
            }
        ],
    }
    (tmp_path / "last_scan.json").write_text(
        json.dumps(old_snapshot), encoding="utf-8"
    )
    dataset = _make_dataset(1)
    transport, _state = _make_transport(dataset, forbid_fetch=True)
    client = Trade2Client(
        _make_cfg(), tmp_path, rate_limiter=NoLimitLimiter(), http_transport=transport
    )
    matched, _tabs = client.fetch_stash_waystones("Exile#1", "~price 1 mirror")
    assert len(matched) == 1
    assert matched[0].name == "Kept"


def test_stash_scan_spreads_search_and_fetch_across_all_routes(tmp_path: Path) -> None:
    dataset = _make_dataset(180)
    client_ref: list[Trade2Client] = []
    seen_routes: list[tuple[str, str | None]] = []
    lock = threading.Lock()

    def on_request(kind: str, _payload: Any) -> None:
        route = client_ref[0].last_route_id
        with lock:
            seen_routes.append((kind, route))

    transport, state = _make_transport(dataset, on_request=on_request)
    now = [1000.0]
    clock_lock = threading.Lock()

    def fake_clock() -> float:
        with clock_lock:
            return now[0]

    def fake_sleep(dt: float) -> None:
        with clock_lock:
            now[0] += max(0.0, float(dt))

    cfg = _make_cfg(multi_ip_enabled=True)
    routes = parse_egress_routes(
        {
            "multi_ip_enabled": True,
            "egress_routes": [
                {"id": "isp-1", "proxy": "http://127.0.0.1:1", "priority": 1, "dedicated": True},
                {"id": "isp-2", "proxy": "http://127.0.0.1:2", "priority": 1, "dedicated": True},
                {"id": "isp-3", "proxy": "http://127.0.0.1:3", "priority": 1, "dedicated": True},
                {"id": "direct", "proxy": "", "priority": 10},
            ],
        }
    )
    pool = EgressPool(routes, tmp_path / "pool", clock=fake_clock, sleeper=fake_sleep)
    assert isinstance(pool, EgressPool)
    client = Trade2Client(cfg, tmp_path, rate_limiter=pool, http_transport=transport)
    client_ref.append(client)

    matched, _tabs = client.fetch_stash_waystones("Exile#1", "~price 1 mirror")
    assert len(matched) == 180
    used_search = {route for kind, route in seen_routes if kind == "search"}
    used_fetch = {route for kind, route in seen_routes if kind == "fetch"}
    all_routes = {"isp-1", "isp-2", "isp-3", "direct"}
    assert used_search == all_routes
    assert used_fetch == all_routes
    assert state["fetch_batches"]


def test_stash_scan_applies_server_map_tier_min_filter(tmp_path: Path) -> None:
    dataset = _make_dataset(3, tiers=(15, 16, 15))
    transport, state = _make_transport(dataset)
    client = Trade2Client(
        _make_cfg(), tmp_path, rate_limiter=NoLimitLimiter(), http_transport=transport
    )
    matched, _tabs = client.fetch_stash_waystones("Exile#1", "~price 1 mirror")
    assert len(matched) == 3
    assert state["search_payloads"]
    for payload in state["search_payloads"]:
        filters = payload["query"]["filters"]
        tier_cond = filters["map_filters"]["filters"]["map_tier"]
        assert tier_cond == {"min": 15}
        assert "price" not in filters["trade_filters"]["filters"]

    # list_stash_tabs gets the same coherent server-side tier filter.
    transport_tabs, state_tabs = _make_transport(dataset)
    client_tabs = Trade2Client(
        _make_cfg(), tmp_path / "tabs", rate_limiter=NoLimitLimiter(), http_transport=transport_tabs
    )
    tabs = client_tabs.list_stash_tabs("Exile#1")
    assert tabs == ["~price 1 mirror"]
    assert (
        state_tabs["search_payloads"][0]["query"]["filters"]["map_filters"]["filters"][
            "map_tier"
        ]
        == {"min": 15}
    )

    # stash_scan_min_tier <= 0 disables the server tier filter (small set keeps
    # the root leaf unsplit, so no partition tier condition is added either).
    transport_off, state_off = _make_transport(dataset[:2])
    client_off = Trade2Client(
        _make_cfg(stash_scan_min_tier=0),
        tmp_path / "off",
        rate_limiter=NoLimitLimiter(),
        http_transport=transport_off,
    )
    client_off.fetch_stash_waystones("Exile#1", "~price 1 mirror")
    root_filters = state_off["search_payloads"][0]["query"]["filters"]
    assert "map_tier" not in root_filters.get("map_filters", {}).get("filters", {})


def test_partition_search_count_is_reduced_compared_to_legacy_tier_splits(
    tmp_path: Path,
) -> None:
    dataset = _make_dataset(240, tiers=(15,))

    transport_old, state_old = _make_transport(dataset)
    client_old = Trade2Client(
        _make_cfg(stash_scan_min_tier=0),
        tmp_path / "old",
        rate_limiter=NoLimitLimiter(),
        http_transport=transport_old,
    )
    matched_old, _tabs_old = client_old.fetch_stash_waystones("Exile#1", "~price 1 mirror")

    transport_new, state_new = _make_transport(dataset)
    client_new = Trade2Client(
        _make_cfg(), tmp_path / "new", rate_limiter=NoLimitLimiter(), http_transport=transport_new
    )
    matched_new, _tabs_new = client_new.fetch_stash_waystones("Exile#1", "~price 1 mirror")

    old_searches = len(state_old["search_payloads"])
    new_searches = len(state_new["search_payloads"])
    assert new_searches < old_searches
    # Both scans remain complete: no item is lost by dropping tier partitions.
    expected_ids = {it["id"] for it in dataset}
    assert {it.item_id for it in matched_old} == expected_ids
    assert {it.item_id for it in matched_new} == expected_ids


def test_stash_scan_mixed_cache_and_fetch_has_no_item_loss(tmp_path: Path) -> None:
    dataset = _make_dataset(120)
    cached_items = {}
    for it in dataset[:40]:
        cached = _estimate_for_item(
            it["id"], stash_name="~price 1 mirror", name=f"Cached {it['id']}"
        ).item
        cached.tier = it["tier"]
        cached.x = it["x"]
        cached.y = it["y"]
        cached_items[it["id"]] = {
            "updated_at": time.time(),
            "item": _item_to_dict(cached),
        }
    (tmp_path / "stash_items_cache.json").write_text(
        json.dumps({"version": 1, "saved_at": time.time(), "entries": cached_items}),
        encoding="utf-8",
    )

    transport, state = _make_transport(dataset)
    client = Trade2Client(
        _make_cfg(), tmp_path, rate_limiter=NoLimitLimiter(), http_transport=transport
    )
    messages: list[str] = []
    matched, _tabs = client.fetch_stash_waystones(
        "Exile#1", "~price 1 mirror", on_progress=messages.append
    )
    fetched_ids = {iid for batch in state["fetch_batches"] for iid in batch}
    expected_fetched = {it["id"] for it in dataset[40:]}
    assert fetched_ids == expected_fetched
    assert {it.item_id for it in matched} == {it["id"] for it in dataset}
    assert len(matched) == 120
    assert any("40 item(s) déjà en cache" in msg and "80 à récupérer" in msg for msg in messages)


def test_partition_pivot_hints_use_cached_median_and_cover_all_items(
    tmp_path: Path,
) -> None:
    dataset = _make_dataset(120, tiers=(15,))
    # Cache medians around drop~105 / iir~40 etc. instead of default range midpoint 150.
    cache_entries = {}
    for it in dataset[:60]:
        cached = _estimate_for_item(
            it["id"], stash_name="~price 1 mirror", name=f"Cached {it['id']}"
        ).item
        cached.tier = it["tier"]
        cached.stats = WaystoneStats(
            item_rarity=it["iir"],
            pack_size=it["pack"],
            monster_rarity=it["mrar"],
            monster_effectiveness=it["eff"],
            waystone_drop_chance=it["drop"],
        )
        cache_entries[it["id"]] = {
            "updated_at": time.time(),
            "item": _item_to_dict(cached),
        }
    (tmp_path / "stash_items_cache.json").write_text(
        json.dumps({"version": 1, "saved_at": time.time(), "entries": cache_entries}),
        encoding="utf-8",
    )
    transport, state = _make_transport(dataset)
    client = Trade2Client(
        _make_cfg(), tmp_path, rate_limiter=NoLimitLimiter(), http_transport=transport
    )
    matched, _tabs = client.fetch_stash_waystones("Exile#1", "~price 1 mirror")
    assert {it.item_id for it in matched} == {it["id"] for it in dataset}
    drop_bounds = [
        payload["query"]["filters"]["map_filters"]["filters"]["map_bonus"]
        for payload in state["search_payloads"]
        if "map_bonus" in payload["query"]["filters"].get("map_filters", {}).get("filters", {})
    ]
    assert drop_bounds
    # A pivot based on the observed median splits the real 70..139 range near 105,
    # not the legacy default midpoint 150 (which would yield an empty high branch).
    assert any(cond.get("max", 999) < 130 for cond in drop_bounds)
