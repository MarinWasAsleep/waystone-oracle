"""Tests for site default queries applying ALL Waystone header modifiers.

No network: fake transports only.
"""

from __future__ import annotations

import copy
import json
import urllib.parse
from pathlib import Path
from typing import Any

import pytest

from waystone_oracle.config import DEFAULT_CONFIG
from waystone_oracle.models import BucketKey
from waystone_oracle.trade_client import (
    Trade2ApiError,
    Trade2Client,
    Trade2Metadata,
)

LEAGUE = "Conquerors of Wraeclast"

ALL_STATS: tuple[tuple[str, int], ...] = (
    ("item_rarity", 20),
    ("monster_effectiveness", 45),
    ("monster_rarity", 30),
    ("pack_size", 25),
    ("waystone_drop_chance", 100),
)

STAT_FILTER_IDS: dict[str, str] = {
    "item_rarity": "map_iir",
    "pack_size": "map_packsize",
    "monster_rarity": "map_rare_monsters",
    "monster_effectiveness": "map_magic_monsters",
    "waystone_drop_chance": "map_bonus",
}


class NoLimitLimiter:
    def acquire(self, policy: str, max_wait_seconds: float | None = None) -> float:
        return 0.0

    def update_from_response(
        self, policy: str, status_code: int, headers: dict[str, str]
    ) -> float:
        return 0.0


def _full_meta() -> Trade2Metadata:
    return Trade2Metadata(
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


def _site_bucket(
    top_stats: tuple[tuple[str, int], ...] = ALL_STATS,
    *,
    revives_zero: bool = False,
    corrupted: bool = True,
    min_mod_count: int | None = None,
) -> BucketKey:
    return BucketKey(
        tier=15,
        corrupted=corrupted,
        revives_zero=revives_zero,
        top_stats=top_stats,
        exclude_bricks=False,
        currency="any",
        league=LEAGUE,
        status="site",
        rarity="rare",
        min_mod_count=min_mod_count,
    )


def _metadata_payloads() -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    leagues = [{"id": LEAGUE}, {"id": "Standard"}]
    filters = [
        {
            "id": "map_filters",
            "title": "Endgame Filters",
            "filters": [
                {"id": "map_tier", "text": "Waystone Tier"},
                {"id": "map_revives", "text": "Waystone Revives"},
                {"id": "map_iir", "text": "Waystone IIR"},
                {"id": "map_packsize", "text": "Waystone Packsize"},
                {"id": "map_rare_monsters", "text": "Monster Rarity"},
                {"id": "map_magic_monsters", "text": "Monster Effectiveness"},
                {"id": "map_bonus", "text": "Waystone Drop Chance"},
            ],
        }
    ]
    stats = [
        {
            "id": "explicit",
            "entries": [
                {"id": "explicit.stat_1", "text": "#% increased Item Rarity"},
            ],
        }
    ]
    return leagues, filters, stats


def _json_response(payload: Any, status: int = 200) -> tuple[int, dict[str, str], bytes]:
    return status, {}, json.dumps(payload).encode("utf-8")


def _make_client(tmp_path: Path) -> Trade2Client:
    return Trade2Client(
        copy.deepcopy(DEFAULT_CONFIG),
        tmp_path,
        rate_limiter=NoLimitLimiter(),
    )


def _map_filters(payload: dict[str, Any]) -> dict[str, Any]:
    return payload["query"]["filters"]["map_filters"]["filters"]


def test_site_payload_applies_all_five_header_stats(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    payload = client.build_price_query(_site_bucket(min_mod_count=6), _full_meta())

    query = payload["query"]
    assert query["status"] == {"option": "securable"}
    assert payload["sort"] == {"price": "asc"}
    filters = query["filters"]
    # Site branch must not add trade filters / price / collapse.
    assert "trade_filters" not in filters

    assert filters["type_filters"]["filters"]["category"] == {"option": "map.waystone"}
    assert filters["type_filters"]["filters"]["rarity"] == {"option": "rare"}
    assert filters["misc_filters"]["filters"]["corrupted"] == {"option": "true"}

    mf = _map_filters(payload)
    assert mf["map_tier"] == {"min": 15, "max": 15}
    assert mf["map_revives"] == {"min": 1}
    for stat_key, min_val in ALL_STATS:
        assert mf[STAT_FILTER_IDS[stat_key]] == {"min": min_val}
    assert set(mf) == {
        "map_tier",
        "map_revives",
        *STAT_FILTER_IDS.values(),
    }

    # Pseudo affix-count filter is still preserved.
    assert query["stats"] == [
        {
            "type": "and",
            "filters": [
                {
                    "id": "pseudo.pseudo_number_of_affix_mods",
                    "value": {"min": 6},
                }
            ],
        }
    ]


def test_site_payload_revives_zero_uses_max_zero(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    payload = client.build_price_query(
        _site_bucket(revives_zero=True, corrupted=False), _full_meta()
    )
    filters = payload["query"]["filters"]
    assert filters["misc_filters"]["filters"]["corrupted"] == {"option": "false"}
    assert _map_filters(payload)["map_revives"] == {"max": 0}


def test_site_payload_with_two_stats_does_not_emit_zero_or_omitted_filters(
    tmp_path: Path,
) -> None:
    client = _make_client(tmp_path)
    bucket = _site_bucket(
        top_stats=(("item_rarity", 20), ("pack_size", 30)),
    )
    payload = client.build_price_query(bucket, _full_meta())
    mf = _map_filters(payload)

    assert mf["map_iir"] == {"min": 20}
    assert mf["map_packsize"] == {"min": 30}
    for stat_id in (
        "map_rare_monsters",
        "map_magic_monsters",
        "map_bonus",
    ):
        assert stat_id not in mf
    for cond in mf.values():
        assert cond.get("min") != 0


def test_site_payload_skips_zero_valued_stat_without_dropping_others(
    tmp_path: Path,
) -> None:
    client = _make_client(tmp_path)
    bucket = _site_bucket(
        top_stats=(
            ("item_rarity", 20),
            ("monster_rarity", 0),
            ("pack_size", 30),
        )
    )
    payload = client.build_price_query(bucket, _full_meta())
    mf = _map_filters(payload)
    assert mf["map_iir"] == {"min": 20}
    assert mf["map_packsize"] == {"min": 30}
    assert "map_rare_monsters" not in mf
    assert mf["map_tier"] == {"min": 15, "max": 15}
    assert mf["map_revives"] == {"min": 1}


def test_site_payload_fails_closed_when_a_stat_filter_is_missing(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    meta = _full_meta()
    meta.map_filters.pop("monster_rarity")
    with pytest.raises(Trade2ApiError, match="Métadonnées trade2 incomplètes"):
        client.build_price_query(_site_bucket(), meta)


def test_site_payload_fails_closed_when_revives_filter_is_missing(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    meta = _full_meta()
    meta.map_filters.pop("revives")
    with pytest.raises(Trade2ApiError, match="Métadonnées trade2 incomplètes"):
        client.build_price_query(_site_bucket(), meta)


def test_web_url_contains_all_mod_filters(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    payload = client.build_price_query(_site_bucket(), _full_meta())
    url = client.build_trade_web_url(payload, LEAGUE)

    parsed = urllib.parse.urlparse(url)
    assert parsed.path.startswith("/trade2/search/poe2/")
    q_values = urllib.parse.parse_qs(parsed.query)["q"]
    assert len(q_values) == 1
    decoded = json.loads(q_values[0])
    assert decoded == payload
    mf = decoded["query"]["filters"]["map_filters"]["filters"]
    for stat_key, min_val in ALL_STATS:
        assert mf[STAT_FILTER_IDS[stat_key]] == {"min": min_val}
    assert mf["map_tier"] == {"min": 15, "max": 15}
    assert mf["map_revives"] == {"min": 1}


def test_search_price_comparables_posts_all_mods(tmp_path: Path) -> None:
    leagues, filters, stats = _metadata_payloads()
    captured: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_http(
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
    ) -> tuple[int, dict[str, str], bytes]:
        if url.endswith("/data/leagues"):
            return _json_response({"result": leagues})
        if url.endswith("/data/filters"):
            return _json_response({"result": filters})
        if url.endswith("/data/stats"):
            return _json_response({"result": stats})
        if "/search/poe2/" in url and method == "POST":
            captured.append((method, url, json.loads(body.decode("utf-8")) if body else None))
            return _json_response({"id": "query-1", "result": [], "total": 0})
        raise AssertionError(f"Requête inattendue : {method} {url}")

    client = Trade2Client(
        copy.deepcopy(DEFAULT_CONFIG),
        tmp_path,
        rate_limiter=NoLimitLimiter(),
        http_transport=fake_http,
    )
    comps, web_url, total = client.search_price_comparables(_site_bucket())

    assert comps == []
    assert total == 0
    assert len(captured) == 1
    method, url, payload = captured[0]
    assert method == "POST"
    assert "/api/trade2/search/poe2/" in url
    assert payload is not None
    mf = payload["query"]["filters"]["map_filters"]["filters"]
    for stat_key, min_val in ALL_STATS:
        assert mf[STAT_FILTER_IDS[stat_key]] == {"min": min_val}
    assert mf["map_tier"] == {"min": 15, "max": 15}
    assert mf["map_revives"] == {"min": 1}
    assert "trade_filters" not in payload["query"]["filters"]

    # The returned web URL must encode the same complete payload.
    q_values = urllib.parse.parse_qs(urllib.parse.urlparse(web_url).query)["q"]
    assert json.loads(q_values[0]) == payload
