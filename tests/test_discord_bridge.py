"""Tests du pont HTTP local Discord (aucun accès réseau externe)."""

from __future__ import annotations

import http.client
import json
import re
import socket
from pathlib import Path
from typing import Any

import pytest

from waystone_oracle.discord_bridge import (
    ALLOWED_ORIGINS,
    BRIDGE_HEADER_NAME,
    BRIDGE_HEADER_VALUE,
    DEFAULT_BRIDGE_PORT,
    HEARTBEAT_TIMEOUT_SECONDS,
    MAX_BODY_BYTES,
    MAX_MESSAGES_PER_INGEST,
    MAX_SEEN_IDS,
    DiscordBridgeServer,
    format_bridge_status,
    validate_ingest_payload,
)
from waystone_oracle.discord_watch import DEFAULT_CHANNEL_URL, DiscordDeal, DiscordFilter

CHANNEL_ID = "1491928227063529542"
GUILD_ID = "645607528297922560"
ROOT = Path(__file__).resolve().parent.parent
EXT_DIR = ROOT / "discord_bridge_extension"
DEAL_TEXT = "WTS T15 20 maps = 1 div"
WAITING_MESSAGE = (
    "En attente de l'extension — ouvre le salon Discord Web et rafraîchis la page"
)
CONNECTED_MESSAGE = "Extension connectée sur le salon"


# ---------------------------------------------------------------------------
# Aides
# ---------------------------------------------------------------------------


def _msg(
    mid: str,
    content: str = DEAL_TEXT,
    *,
    author: str = "Alice",
    timestamp: str = "2026-12-29T10:00:00Z",
) -> dict[str, str]:
    return {
        "id": str(mid),
        "content": content,
        "author": author,
        "timestamp": timestamp,
    }


def _payload(
    messages: list[dict[str, Any]],
    *,
    initial: bool = False,
    channel_id: str = CHANNEL_ID,
) -> dict[str, Any]:
    return {"channel_id": channel_id, "initial": initial, "messages": messages}


def _make_bridge(
    tmp_path: Path, **kwargs: Any
) -> tuple[DiscordBridgeServer, list[list[DiscordDeal]], list[str]]:
    batches: list[list[DiscordDeal]] = []
    statuses: list[str] = []
    kwargs.setdefault("channel_url", DEFAULT_CHANNEL_URL)
    kwargs.setdefault("state_path", tmp_path / "discord_bridge_state.json")
    kwargs.setdefault("on_deals", batches.append)
    kwargs.setdefault("on_status", statuses.append)
    bridge = DiscordBridgeServer(**kwargs)
    return bridge, batches, statuses


class _Client:
    def __init__(self, port: int, timeout: float = 5.0) -> None:
        self.port = port
        self.timeout = timeout

    def request(
        self,
        method: str,
        path: str,
        *,
        body: bytes | str | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=self.timeout)
        try:
            payload = body.encode("utf-8") if isinstance(body, str) else body
            conn.request(method, path, body=payload, headers=dict(headers or {}))
            response = conn.getresponse()
            raw = response.read()
            resp_headers = {key.lower(): value for key, value in response.getheaders()}
            return response.status, resp_headers, raw
        finally:
            conn.close()


def _post_json(
    client: _Client,
    path: str,
    payload: Any,
    *,
    headers: dict[str, str] | None = None,
    origin: str | None = None,
    bridge_header: bool = True,
) -> tuple[int, dict[str, str], Any]:
    request_headers = {"Content-Type": "application/json"}
    if bridge_header:
        request_headers[BRIDGE_HEADER_NAME] = BRIDGE_HEADER_VALUE
    if origin is not None:
        request_headers["Origin"] = origin
    if headers:
        request_headers.update(headers)
    status, resp_headers, raw = client.request(
        "POST",
        path,
        body=json.dumps(payload),
        headers=request_headers,
    )
    data = json.loads(raw.decode("utf-8")) if raw else None
    return status, resp_headers, data


def _post_declared_length(
    port: int, path: str, length: int, *, origin: str | None = None
) -> tuple[int, dict[str, str], Any]:
    """Envoie les en-têtes avec un Content-Length donné, sans transmettre le corps."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
    try:
        conn.putrequest("POST", path)
        conn.putheader("Content-Type", "application/json")
        conn.putheader(BRIDGE_HEADER_NAME, BRIDGE_HEADER_VALUE)
        if origin is not None:
            conn.putheader("Origin", origin)
        conn.putheader("Content-Length", str(length))
        conn.endheaders()
        response = conn.getresponse()
        raw = response.read()
        resp_headers = {key.lower(): value for key, value in response.getheaders()}
        data = json.loads(raw.decode("utf-8")) if raw else None
        return response.status, resp_headers, data
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 1. Constantes, helpers purs, propriétés
# ---------------------------------------------------------------------------


def test_constants_helpers_and_properties(tmp_path: Path) -> None:
    assert DEFAULT_BRIDGE_PORT == 8766
    assert BRIDGE_HEADER_NAME == "X-Waystone-Bridge"
    assert BRIDGE_HEADER_VALUE == "1"
    assert ALLOWED_ORIGINS == {
        "https://discord.com",
        "https://ptb.discord.com",
        "https://canary.discord.com",
    }
    assert format_bridge_status(False, True) == "Arrêté"
    assert format_bridge_status(False, False) == "Arrêté"
    assert format_bridge_status(True, False) == WAITING_MESSAGE
    assert format_bridge_status(True, True) == CONNECTED_MESSAGE

    bridge, batches, statuses = _make_bridge(tmp_path, port=0)
    assert bridge.channel_id == CHANNEL_ID
    assert bridge.port == 0
    assert bridge.is_running is False
    snapshot = bridge.status_snapshot()
    assert snapshot == {
        "running": False,
        "port": 0,
        "channel_id": CHANNEL_ID,
        "extension_connected": False,
        "last_heartbeat_at": None,
        "last_ingest_at": None,
        "seen_count": 0,
        "message": "Arrêté",
    }
    assert "DiscordBridgeServer" in repr(bridge)

    with pytest.raises(ValueError):
        DiscordBridgeServer(channel_url="https://example.com/nope")
    with pytest.raises(ValueError):
        DiscordBridgeServer(port=-1)
    with pytest.raises(ValueError):
        DiscordBridgeServer(port=70000)


def test_validate_ingest_payload_normalizes_and_skips_empty() -> None:
    normalized, error = validate_ingest_payload(
        {
            "channel_id": f"  {CHANNEL_ID}  ",
            "initial": True,
            "messages": [
                {"id": " 1 ", "content": " hi ", "author": "A", "timestamp": "t"},
                {"id": "", "content": "vide id"},
                {"id": "2", "content": "   "},
                {"id": "3", "content": "ok", "author": None, "timestamp": None},
                {"id": None, "content": "sans id"},
            ],
        }
    )
    assert error is None
    assert normalized == {
        "channel_id": CHANNEL_ID,
        "initial": True,
        "messages": [
            {"id": "1", "content": " hi ", "author": "A", "timestamp": "t"},
            {"id": "3", "content": "ok", "author": "", "timestamp": ""},
        ],
    }


# ---------------------------------------------------------------------------
# 2. Ingestion : baseline, déduplication, parsing/filtrage, callbacks
# ---------------------------------------------------------------------------


def test_ingest_baseline_then_new_message_and_duplicates(tmp_path: Path) -> None:
    state_path = tmp_path / "bridge_state.json"
    bridge, batches, _statuses = _make_bridge(
        tmp_path, state_path=state_path, clock=lambda: 100.0
    )

    status, data = bridge.ingest_payload(
        _payload([_msg("1001"), _msg("1002", "bonjour")], initial=True)
    )
    assert status == 200
    assert data == {
        "ok": True,
        "accepted": 2,
        "matched": 0,
        "new": 2,
        "baseline": True,
    }
    assert batches == []
    assert bridge.status_snapshot()["seen_count"] == 2
    assert json.loads(state_path.read_text(encoding="utf-8")) == {
        "channel_id": CHANNEL_ID,
        "seen_ids": ["1001", "1002"],
    }
    assert not list(tmp_path.glob("*.tmp"))

    # Les messages de la baseline ne notifient jamais, même renvoyés en initial=False.
    status, data = bridge.ingest_payload(_payload([_msg("1001")]))
    assert status == 200
    assert data == {
        "ok": True,
        "accepted": 1,
        "matched": 0,
        "new": 0,
        "baseline": False,
    }
    assert batches == []

    # Nouveau message avec offre T15 -> notification unique.
    status, data = bridge.ingest_payload(
        _payload(
            [
                _msg(
                    "1003",
                    "WTS T15 60 maps = 3 div",
                    author="Bob",
                    timestamp="2026-01-02T00:00:00Z",
                )
            ]
        )
    )
    assert status == 200
    assert data == {
        "ok": True,
        "accepted": 1,
        "matched": 1,
        "new": 1,
        "baseline": False,
    }
    assert len(batches) == 1
    assert len(batches[0]) == 1
    deal = batches[0][0]
    assert isinstance(deal, DiscordDeal)
    assert (deal.message_id, deal.channel_id, deal.author, deal.timestamp) == (
        "1003",
        CHANNEL_ID,
        "Bob",
        "2026-01-02T00:00:00Z",
    )
    assert (deal.maps, deal.divine, deal.maps_per_divine) == (60, 3.0, 20.0)
    assert bridge.status_snapshot()["seen_count"] == 3
    assert json.loads(state_path.read_text(encoding="utf-8"))["seen_ids"] == [
        "1001",
        "1002",
        "1003",
    ]

    # Doublon -> ignoré.
    status, data = bridge.ingest_payload(
        _payload([_msg("1003", "WTS T15 60 maps = 3 div")])
    )
    assert status == 200
    assert data == {
        "ok": True,
        "accepted": 1,
        "matched": 0,
        "new": 0,
        "baseline": False,
    }
    assert len(batches) == 1


def test_ingest_messages_without_deals_are_recorded_but_not_notified(
    tmp_path: Path,
) -> None:
    bridge, batches, _statuses = _make_bridge(tmp_path)
    status, data = bridge.ingest_payload(
        _payload([_msg("1101", "salut tout le monde"), _msg("1102", "WTB T15 20 maps = 1 div")])
    )
    assert status == 200
    assert data == {
        "ok": True,
        "accepted": 2,
        "matched": 0,
        "new": 2,
        "baseline": False,
    }
    assert batches == []
    assert bridge.status_snapshot()["seen_count"] == 2
    assert bridge.status_snapshot()["last_ingest_at"] is not None


def test_ingest_multiple_deals_one_callback_per_message(tmp_path: Path) -> None:
    bridge, batches, _statuses = _make_bridge(tmp_path)
    status, data = bridge.ingest_payload(
        _payload([_msg("3001", "WTS T15 20 maps = 1 div 100 maps = 5 div")])
    )
    assert status == 200
    assert data["matched"] == 2
    assert data["new"] == 1
    assert len(batches) == 1
    assert [(deal.maps, deal.divine) for deal in batches[0]] == [
        (20, 1.0),
        (100, 5.0),
    ]

    # Deux messages à offre dans le même lot -> un callback par message.
    status, data = bridge.ingest_payload(
        _payload([_msg("3002"), _msg("3003", "WTS T15 40 maps = 2 div")])
    )
    assert status == 200
    assert data["matched"] == 2
    assert data["new"] == 2
    assert len(batches) == 3
    assert [[deal.message_id for deal in batch] for batch in batches[1:]] == [
        ["3002"],
        ["3003"],
    ]


def test_ingest_filters_sold_ratio_and_non_corrupted(tmp_path: Path) -> None:
    bridge, batches, _statuses = _make_bridge(
        tmp_path,
        deal_filter=DiscordFilter(min_maps_per_divine=16.0, require_non_corrupted=True),
    )
    messages = [
        _msg("2001", "WTS T15 Non-Corrupted 25 maps = 1 div"),
        _msg("2002", "WTS T15 Non-Corrupted 15 maps = 1 div"),  # ratio < 16
        _msg("2003", "WTS T15 Non-Corrupted 20 maps = 1 div SOLD"),  # vendu
        _msg("2004", "WTS T15 Non-Corrupted 20 maps = 30 chaos"),  # autre monnaie
        _msg("2005", "WTS T15 25 maps = 1 div"),  # corrompu (pas de mention NC)
        _msg("2006", "WTB T15 Non-Corrupted 30 maps = 1 div"),  # achat
    ]

    status, data = bridge.ingest_payload(_payload(messages))
    assert status == 200
    assert data == {
        "ok": True,
        "accepted": 6,
        "matched": 1,
        "new": 6,
        "baseline": False,
    }
    assert len(batches) == 1
    deal = batches[0][0]
    assert (deal.message_id, deal.maps, deal.non_corrupted) == ("2001", 25, True)

    # Filtre par défaut : ratio mini 15 inclus, vendu exclu.
    default_bridge, default_batches, _ = _make_bridge(
        tmp_path / "default", deal_filter=DiscordFilter()
    )
    status, data = default_bridge.ingest_payload(
        _payload(
            [
                _msg("2101", "WTS T15 15 maps = 1 div"),
                _msg("2102", "WTS T15 14 maps = 1 div"),
                _msg("2103", "WTS T15 20 maps = 1 div SOLD"),
                _msg("2104", "WTS T15 20 maps = 1 div"),
            ]
        )
    )
    assert status == 200
    assert data["matched"] == 2
    assert [deal.message_id for batch in default_batches for deal in batch] == [
        "2101",
        "2104",
    ]

    # include_sold=True accepte les offres vendues.
    sold_bridge, sold_batches, _ = _make_bridge(
        tmp_path / "sold", deal_filter=DiscordFilter(include_sold=True)
    )
    status, data = sold_bridge.ingest_payload(
        _payload([_msg("2201", "WTS T15 20 maps = 1 div SOLD")])
    )
    assert status == 200 and data["matched"] == 1
    assert sold_batches[0][0].sold is True


def test_ingest_channel_mismatch_ignored(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    bridge, batches, _statuses = _make_bridge(tmp_path, state_path=state_path)

    status, data = bridge.ingest_payload(
        _payload([_msg("4001")], channel_id="999999999999999999")
    )
    assert status == 200
    assert data == {
        "ok": True,
        "accepted": 0,
        "matched": 0,
        "new": 0,
        "baseline": False,
    }
    assert batches == []
    assert bridge.status_snapshot()["seen_count"] == 0
    assert bridge.status_snapshot()["last_ingest_at"] is None
    assert not state_path.exists()

    # Le même message sur le bon salon est bien traité.
    status, data = bridge.ingest_payload(_payload([_msg("4001")]))
    assert data["new"] == 1 and data["matched"] == 1
    assert len(batches) == 1

    # Heartbeat d'un autre salon ignoré.
    status, data = bridge.record_heartbeat({"channel_id": "123"})
    assert status == 200
    assert data["ok"] is True and data["channel_match"] is False
    assert bridge.status_snapshot()["last_heartbeat_at"] is None

    status, data = bridge.record_heartbeat({"channel_id": CHANNEL_ID})
    assert status == 200
    assert data == {"ok": True, "channel_match": True}
    assert bridge.status_snapshot()["last_heartbeat_at"] is not None


@pytest.mark.parametrize(
    "payload",
    [
        None,
        123,
        "text",
        [],
        {},
        {"channel_id": CHANNEL_ID, "messages": []},
        {"channel_id": CHANNEL_ID, "initial": "true", "messages": []},
        {"channel_id": CHANNEL_ID, "initial": 1, "messages": []},
        {"channel_id": 123, "initial": False, "messages": []},
        {"channel_id": "", "initial": False, "messages": []},
        {"channel_id": "   ", "initial": False, "messages": []},
        {"channel_id": "x" * 65, "initial": False, "messages": []},
        {"channel_id": CHANNEL_ID, "initial": False},
        {"channel_id": CHANNEL_ID, "initial": False, "messages": "nope"},
        {"channel_id": CHANNEL_ID, "initial": False, "messages": ["nope"]},
        {
            "channel_id": CHANNEL_ID,
            "initial": False,
            "messages": [{"id": 123, "content": "x"}],
        },
        {
            "channel_id": CHANNEL_ID,
            "initial": False,
            "messages": [{"id": "1", "content": 123}],
        },
        {
            "channel_id": CHANNEL_ID,
            "initial": False,
            "messages": [{"id": "1", "content": "x", "author": 5}],
        },
        {
            "channel_id": CHANNEL_ID,
            "initial": False,
            "messages": [{"id": "1", "content": "x", "timestamp": []}],
        },
        {
            "channel_id": CHANNEL_ID,
            "initial": False,
            "messages": [{"id": "x" * 129, "content": "x"}],
        },
    ],
)
def test_ingest_invalid_payload_returns_400(tmp_path: Path, payload: Any) -> None:
    bridge, batches, _statuses = _make_bridge(tmp_path)
    status, data = bridge.ingest_payload(payload)
    assert status == 400
    assert set(data) == {"ok", "error"}
    assert data["ok"] is False
    assert isinstance(data["error"], str) and data["error"]
    assert batches == []
    assert bridge.status_snapshot()["seen_count"] == 0
    assert bridge.status_snapshot()["last_ingest_at"] is None


def test_ingest_messages_cap_boundary_and_empty_baseline(tmp_path: Path) -> None:
    bridge, batches, _statuses = _make_bridge(tmp_path)

    status, data = bridge.ingest_payload(_payload([], initial=True))
    assert status == 200
    assert data == {
        "ok": True,
        "accepted": 0,
        "matched": 0,
        "new": 0,
        "baseline": True,
    }

    messages = [_msg(f"cap-{index}", "bonjour") for index in range(MAX_MESSAGES_PER_INGEST)]
    status, data = bridge.ingest_payload(_payload(messages))
    assert status == 200
    assert data["accepted"] == MAX_MESSAGES_PER_INGEST
    assert data["new"] == MAX_MESSAGES_PER_INGEST
    assert batches == []

    too_many = [
        _msg(f"over-{index}", "bonjour") for index in range(MAX_MESSAGES_PER_INGEST + 1)
    ]
    status, data = bridge.ingest_payload(_payload(too_many))
    assert status == 400
    assert data["ok"] is False
    assert "500" in data["error"]


def test_seen_ids_capped_to_last_max_seen_ids_and_persisted(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    bridge, batches, _statuses = _make_bridge(tmp_path, state_path=state_path)
    total = MAX_SEEN_IDS + 150
    all_ids = [f"m-{index:04d}" for index in range(1, total + 1)]
    new_total = 0
    for start in range(0, total, MAX_MESSAGES_PER_INGEST):
        chunk = [{"id": mid, "content": "hello", "author": "", "timestamp": ""} for mid in all_ids[start : start + MAX_MESSAGES_PER_INGEST]]
        status, data = bridge.ingest_payload(_payload(chunk))
        assert status == 200
        new_total += data["new"]
    assert new_total == total
    assert batches == []
    assert bridge.status_snapshot()["seen_count"] == MAX_SEEN_IDS
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["channel_id"] == CHANNEL_ID
    assert len(state["seen_ids"]) == MAX_SEEN_IDS
    assert state["seen_ids"] == all_ids[-MAX_SEEN_IDS:]
    assert state["seen_ids"][0] == all_ids[total - MAX_SEEN_IDS]


def test_callback_exceptions_are_safe(tmp_path: Path) -> None:
    received: list[list[DiscordDeal]] = []
    statuses: list[str] = []

    def bad_deals(deals: list[DiscordDeal]) -> None:
        received.append(deals)
        raise RuntimeError("boom deals")

    def bad_status(message: str) -> None:
        statuses.append(message)
        raise RuntimeError("boom status")

    bridge = DiscordBridgeServer(
        state_path=tmp_path / "state.json",
        on_deals=bad_deals,
        on_status=bad_status,
    )
    status, data = bridge.ingest_payload(_payload([_msg("5001")]))
    assert status == 200
    assert data["matched"] == 1 and data["new"] == 1
    assert len(received) == 1
    assert any("Erreur du callback deals" in message for message in statuses)
    assert bridge.status_snapshot()["seen_count"] == 1

    status, data = bridge.ingest_payload(_payload([_msg("5002")]))
    assert status == 200
    assert data["matched"] == 1 and len(received) == 2

    ok, _message = bridge.start()
    assert ok is True
    bridge.stop()
    bridge.stop()


# ---------------------------------------------------------------------------
# 3. Persistance de l'état
# ---------------------------------------------------------------------------


def test_state_persists_and_reloads_across_instances(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    bridge1, batches1, _ = _make_bridge(tmp_path, state_path=state_path)
    bridge1.ingest_payload(_payload([_msg("6001")], initial=True))
    bridge1.ingest_payload(_payload([_msg("6002")]))
    assert len(batches1) == 1

    bridge2, batches2, _ = _make_bridge(tmp_path, state_path=state_path)
    assert bridge2.status_snapshot()["seen_count"] == 2
    status, data = bridge2.ingest_payload(_payload([_msg("6001"), _msg("6002")]))
    assert status == 200
    assert data["new"] == 0 and data["matched"] == 0
    assert batches2 == []

    status, data = bridge2.ingest_payload(_payload([_msg("6003")]))
    assert status == 200
    assert data["new"] == 1 and data["matched"] == 1
    assert len(batches2) == 1
    assert json.loads(state_path.read_text(encoding="utf-8")) == {
        "channel_id": CHANNEL_ID,
        "seen_ids": ["6001", "6002", "6003"],
    }
    assert not list(tmp_path.glob("*.tmp"))


def test_state_corrupt_wrong_channel_or_invalid_entries_ignored(tmp_path: Path) -> None:
    for name, raw in (
        ("corrupt", "{bad json"),
        ("list", "[]"),
        ("wrong_shape", json.dumps({"channel_id": CHANNEL_ID, "seen_ids": "nope"})),
        ("wrong_channel", json.dumps({"channel_id": "111", "seen_ids": ["1", "2"]})),
    ):
        folder = tmp_path / name
        folder.mkdir()
        state_path = folder / "state.json"
        state_path.write_text(raw, encoding="utf-8")
        bridge, batches, _ = _make_bridge(folder, state_path=state_path)
        assert bridge.status_snapshot()["seen_count"] == 0
        status, data = bridge.ingest_payload(_payload([_msg("1")]))
        assert status == 200 and data["new"] == 1, name
        assert len(batches) == 1, name

    folder = tmp_path / "filtered"
    folder.mkdir()
    state_path = folder / "state.json"
    state_path.write_text(
        json.dumps(
            {
                "channel_id": CHANNEL_ID,
                "seen_ids": ["1", 2, None, "", "  ", "3", "1", "x" * 129],
            }
        ),
        encoding="utf-8",
    )
    bridge, batches, _ = _make_bridge(folder, state_path=state_path)
    assert bridge.status_snapshot()["seen_count"] == 2
    status, data = bridge.ingest_payload(_payload([_msg("1"), _msg("3"), _msg("4")]))
    assert status == 200
    assert data["new"] == 1 and data["matched"] == 1
    assert [deal.message_id for deal in batches[0]] == ["4"]

    # État surchargé : seuls les 2000 derniers IDs sont conservés.
    folder = tmp_path / "trimmed"
    folder.mkdir()
    state_path = folder / "state.json"
    ids = [f"id-{index}" for index in range(MAX_SEEN_IDS + 50)]
    state_path.write_text(
        json.dumps({"channel_id": CHANNEL_ID, "seen_ids": ids}),
        encoding="utf-8",
    )
    bridge, _batches, _ = _make_bridge(folder, state_path=state_path)
    assert bridge.status_snapshot()["seen_count"] == MAX_SEEN_IDS
    status, data = bridge.ingest_payload(
        _payload([_msg(ids[0], "hello"), _msg(ids[-1], "hello")])
    )
    assert status == 200
    assert data["new"] == 1  # le plus ancien a été oublié, le plus récent est connu


def test_state_write_failure_does_not_crash_ingest(tmp_path: Path) -> None:
    state_dir = tmp_path / "state_dir"
    state_dir.mkdir()
    bridge, batches, statuses = _make_bridge(tmp_path, state_path=state_dir)
    status, data = bridge.ingest_payload(_payload([_msg("6101")]))
    assert status == 200
    assert data["matched"] == 1 and data["new"] == 1
    assert len(batches) == 1
    assert any("Erreur d'enregistrement de l'état" in message for message in statuses)
    assert bridge.status_snapshot()["seen_count"] == 1
    assert not list(tmp_path.glob("*.tmp"))


# ---------------------------------------------------------------------------
# 4. Heartbeat / statut / horloge
# ---------------------------------------------------------------------------


def test_heartbeat_status_snapshot_with_fake_clock(tmp_path: Path) -> None:
    now = [1000.0]
    bridge, _batches, statuses = _make_bridge(
        tmp_path, port=0, clock=lambda: now[0]
    )

    snapshot = bridge.status_snapshot()
    assert snapshot["running"] is False
    assert snapshot["extension_connected"] is False
    assert snapshot["message"] == "Arrêté"

    ok, message = bridge.start()
    assert ok is True
    assert isinstance(message, str) and "démarré" in message and str(bridge.port) in message
    snapshot = bridge.status_snapshot()
    assert snapshot["running"] is True
    assert snapshot["port"] == bridge.port and bridge.port > 0
    assert snapshot["extension_connected"] is False
    assert snapshot["message"] == WAITING_MESSAGE

    try:
        status, data = bridge.record_heartbeat({"channel_id": CHANNEL_ID})
        assert status == 200 and data == {"ok": True, "channel_match": True}
        snapshot = bridge.status_snapshot()
        assert snapshot["last_heartbeat_at"] == 1000.0
        assert snapshot["extension_connected"] is True
        assert snapshot["message"] == CONNECTED_MESSAGE
        connect_events = [item for item in statuses if "Extension connectée" in item]
        assert connect_events == ["Extension connectée sur le salon."]

        # Heartbeats répétés : pas de spam de statut.
        now[0] = 1010.0
        bridge.record_heartbeat({"channel_id": CHANNEL_ID})
        assert bridge.status_snapshot()["last_heartbeat_at"] == 1010.0
        assert len([item for item in statuses if "Extension connectée" in item]) == 1

        now[0] = 1010.0 + HEARTBEAT_TIMEOUT_SECONDS - 0.1
        assert bridge.status_snapshot()["extension_connected"] is True

        now[0] = 1010.0 + HEARTBEAT_TIMEOUT_SECONDS + 0.1
        snapshot = bridge.status_snapshot()
        assert snapshot["extension_connected"] is False
        assert snapshot["message"] == WAITING_MESSAGE

        # Reconnexion -> nouvel événement de statut.
        now[0] = 1100.0
        bridge.record_heartbeat({"channel_id": CHANNEL_ID})
        assert len([item for item in statuses if "Extension connectée" in item]) == 2

        # Un ingest seul compte aussi comme activité.
        now[0] = 1160.0
        status, data = bridge.ingest_payload(_payload([_msg("7001")]))
        assert status == 200 and data["matched"] == 1
        snapshot = bridge.status_snapshot()
        assert snapshot["last_ingest_at"] == 1160.0
        assert snapshot["extension_connected"] is True
        assert len([item for item in statuses if "Extension connectée" in item]) == 3

        now[0] = 1160.0 + HEARTBEAT_TIMEOUT_SECONDS + 1.0
        assert bridge.status_snapshot()["extension_connected"] is False

        for bad in (None, [], "x", {}, {"channel_id": ""}, {"channel_id": 123}):
            status, data = bridge.record_heartbeat(bad)
            assert status == 400 and data["ok"] is False
        assert bridge.status_snapshot()["last_heartbeat_at"] == 1100.0
    finally:
        bridge.stop()

    snapshot = bridge.status_snapshot()
    assert snapshot["running"] is False
    assert snapshot["extension_connected"] is False
    assert snapshot["message"] == "Arrêté"
    assert any("arrêté" in item for item in statuses)
    bridge.stop()  # idempotent


# ---------------------------------------------------------------------------
# 5. Démarrage / arrêt / port
# ---------------------------------------------------------------------------


def test_start_port_in_use_returns_french_failure_and_start_idempotent(
    tmp_path: Path,
) -> None:
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    port = blocker.getsockname()[1]
    try:
        bridge = DiscordBridgeServer(port=port, state_path=tmp_path / "s.json")
        ok, message = bridge.start()
        assert ok is False
        assert isinstance(message, str) and message
        lower = message.lower()
        assert "impossible" in lower and "port" in lower and str(port) in message
        assert bridge.is_running is False
        assert bridge.status_snapshot()["running"] is False
        assert bridge.status_snapshot()["message"] == "Arrêté"
    finally:
        blocker.close()

    bridge = DiscordBridgeServer(port=port, state_path=tmp_path / "s.json")
    ok, message = bridge.start()
    assert ok is True, message
    try:
        assert bridge.is_running is True
        assert bridge.port == port
        ok2, message2 = bridge.start()
        assert ok2 is True
        assert isinstance(message2, str) and message2
        assert bridge.port == port
        assert bridge.is_running is True
        status, _headers, raw = _Client(port).request("GET", "/status")
        assert status == 200 and json.loads(raw)["port"] == port
    finally:
        bridge.stop()
    assert bridge.is_running is False


# ---------------------------------------------------------------------------
# 6. Aller-retour HTTP réel sur localhost (port éphémère)
# ---------------------------------------------------------------------------


def test_http_roundtrip_cors_ingest_heartbeat_stop_and_port_reuse(
    tmp_path: Path,
) -> None:
    bridge, batches, _statuses = _make_bridge(tmp_path, port=0)
    ok, message = bridge.start()
    assert ok is True, message
    assert bridge.is_running is True
    port = bridge.port
    assert port > 0
    client = _Client(port)

    try:
        # GET /status sans Origin (autorisé).
        status, headers, raw = client.request("GET", "/status")
        assert status == 200
        assert headers["content-type"].startswith("application/json")
        assert "access-control-allow-origin" not in headers
        snapshot = json.loads(raw.decode("utf-8"))
        assert snapshot["running"] is True
        assert snapshot["port"] == port
        assert snapshot["channel_id"] == CHANNEL_ID
        assert snapshot["extension_connected"] is False
        assert snapshot["last_heartbeat_at"] is None
        assert snapshot["last_ingest_at"] is None
        assert snapshot["seen_count"] == 0
        assert snapshot["message"] == WAITING_MESSAGE
        assert set(snapshot) == {
            "running",
            "port",
            "channel_id",
            "extension_connected",
            "last_heartbeat_at",
            "last_ingest_at",
            "seen_count",
            "message",
        }

        # OPTIONS : origines Discord autorisées sur les 3 routes.
        for origin in sorted(ALLOWED_ORIGINS):
            for route in ("/ingest", "/heartbeat", "/status"):
                status, headers, raw = client.request(
                    "OPTIONS",
                    route,
                    headers={
                        "Origin": origin,
                        "Access-Control-Request-Method": "POST",
                        "Access-Control-Request-Headers": "content-type, x-waystone-bridge",
                    },
                )
                assert status == 204, (origin, route)
                assert raw == b""
                assert headers["access-control-allow-origin"] == origin
                assert "origin" in headers.get("vary", "").lower()
                allowed_headers = headers["access-control-allow-headers"].lower()
                assert "content-type" in allowed_headers
                assert "x-waystone-bridge" in allowed_headers
                methods = headers["access-control-allow-methods"]
                assert all(method in methods for method in ("POST", "GET", "OPTIONS"))

        # OPTIONS sans Origin accepté (tests / clients locaux).
        status, headers, raw = client.request("OPTIONS", "/ingest")
        assert status == 204
        assert "access-control-allow-origin" not in headers

        # OPTIONS origine refusée -> 403, pas d'en-tête CORS.
        status, headers, raw = client.request(
            "OPTIONS", "/ingest", headers={"Origin": "https://evil.example"}
        )
        assert status == 403
        assert "access-control-allow-origin" not in headers
        assert json.loads(raw.decode("utf-8"))["ok"] is False

        # GET /status origine refusée -> 403.
        status, headers, raw = client.request(
            "GET", "/status", headers={"Origin": "https://evil.example"}
        )
        assert status == 403
        assert "access-control-allow-origin" not in headers

        # GET route inconnue -> 404 JSON.
        status, _headers, raw = client.request("GET", "/nope")
        assert status == 404
        assert json.loads(raw.decode("utf-8"))["ok"] is False

        # POST /ingest sans X-Waystone-Bridge -> 403.
        status, headers, data = _post_json(
            client,
            "/ingest",
            _payload([_msg("8001")]),
            origin="https://discord.com",
            bridge_header=False,
        )
        assert status == 403
        assert data["ok"] is False
        assert headers["access-control-allow-origin"] == "https://discord.com"

        # POST /ingest avec mauvaise valeur d'en-tête -> 403.
        status, _headers, data = _post_json(
            client,
            "/ingest",
            _payload([_msg("8001")]),
            headers={BRIDGE_HEADER_NAME: "0"},
        )
        assert status == 403 and data["ok"] is False

        # POST /ingest origine refusée -> 403, pas de CORS, rien d'ingéré.
        status, headers, data = _post_json(
            client,
            "/ingest",
            _payload([_msg("8001")]),
            origin="https://evil.example",
        )
        assert status == 403
        assert "access-control-allow-origin" not in headers
        assert data["ok"] is False
        assert batches == []
        assert bridge.status_snapshot()["seen_count"] == 0

        # Content-Type invalide -> 415.
        status, _headers, raw = client.request(
            "POST",
            "/ingest",
            body=json.dumps(_payload([_msg("8001")])),
            headers={BRIDGE_HEADER_NAME: "1", "Content-Type": "text/plain"},
        )
        assert status == 415
        assert json.loads(raw.decode("utf-8"))["ok"] is False

        # JSON invalide -> 400.
        status, _headers, raw = client.request(
            "POST",
            "/ingest",
            body="{not json",
            headers={BRIDGE_HEADER_NAME: "1", "Content-Type": "application/json"},
        )
        assert status == 400
        assert json.loads(raw.decode("utf-8"))["ok"] is False

        # Payload invalide -> 400.
        status, _headers, data = _post_json(
            client,
            "/ingest",
            {
                "channel_id": CHANNEL_ID,
                "initial": False,
                "messages": [{"id": 5, "content": "x"}],
            },
        )
        assert status == 400 and data["ok"] is False

        # Baseline via HTTP avec origine Discord autorisée.
        status, headers, data = _post_json(
            client,
            "/ingest",
            _payload([_msg("8001")], initial=True),
            origin="https://discord.com",
        )
        assert status == 200
        assert headers["access-control-allow-origin"] == "https://discord.com"
        assert data == {
            "ok": True,
            "accepted": 1,
            "matched": 0,
            "new": 1,
            "baseline": True,
        }
        assert batches == []

        # Nouveau message sans Origin -> accepté et notifié une fois.
        status, headers, data = _post_json(
            client,
            "/ingest",
            _payload([_msg("8002", "WTS T15 60 maps = 3 div")]),
        )
        assert status == 200
        assert "access-control-allow-origin" not in headers
        assert data == {
            "ok": True,
            "accepted": 1,
            "matched": 1,
            "new": 1,
            "baseline": False,
        }
        assert len(batches) == 1 and batches[0][0].message_id == "8002"

        # Doublon via HTTP -> ignoré.
        status, _headers, data = _post_json(
            client,
            "/ingest",
            _payload([_msg("8002", "WTS T15 60 maps = 3 div")]),
        )
        assert status == 200
        assert data["new"] == 0 and data["matched"] == 0
        assert len(batches) == 1

        # Corps trop volumineux déclaré -> 413 JSON.
        status, headers, data = _post_declared_length(port, "/ingest", MAX_BODY_BYTES + 1)
        assert status == 413
        assert data["ok"] is False
        assert "access-control-allow-origin" not in headers
        assert bridge.status_snapshot()["seen_count"] == 2

        # Heartbeat sans en-tête -> 403, aucun heartbeat enregistré.
        status, _headers, data = _post_json(
            client,
            "/heartbeat",
            {"channel_id": CHANNEL_ID},
            origin="https://discord.com",
            bridge_header=False,
        )
        assert status == 403 and data["ok"] is False
        assert bridge.status_snapshot()["last_heartbeat_at"] is None

        # Heartbeat payload invalide -> 400.
        status, _headers, data = _post_json(
            client, "/heartbeat", {"channel_id": 123}
        )
        assert status == 400 and data["ok"] is False

        # Heartbeat valide avec origine autorisée.
        status, headers, data = _post_json(
            client,
            "/heartbeat",
            {"channel_id": CHANNEL_ID},
            origin="https://discord.com",
        )
        assert status == 200
        assert data == {"ok": True, "channel_match": True}
        assert headers["access-control-allow-origin"] == "https://discord.com"

        status, _headers, raw = client.request("GET", "/status")
        snapshot = json.loads(raw.decode("utf-8"))
        assert snapshot["extension_connected"] is True
        assert snapshot["last_heartbeat_at"] is not None
        assert snapshot["last_ingest_at"] is not None
        assert snapshot["seen_count"] == 2
        assert snapshot["message"] == CONNECTED_MESSAGE
    finally:
        bridge.stop()

    assert bridge.is_running is False
    bridge.stop()  # idempotent
    stopped = bridge.status_snapshot()
    assert stopped["running"] is False
    assert stopped["extension_connected"] is False
    assert stopped["message"] == "Arrêté"

    # Le port est libéré après stop.
    with pytest.raises(OSError):
        _Client(port, timeout=1.0).request("GET", "/status")

    # Le même port peut être réutilisé immédiatement par une nouvelle instance.
    bridge2 = DiscordBridgeServer(port=port, state_path=tmp_path / "state2.json")
    ok2, message2 = bridge2.start()
    assert ok2 is True, message2
    try:
        assert bridge2.port == port
        status, _headers, raw = _Client(port).request("GET", "/status")
        assert status == 200
        assert json.loads(raw.decode("utf-8"))["port"] == port
    finally:
        bridge2.stop()


def test_http_post_heartbeat_and_status_channel_url_custom_port_zero(
    tmp_path: Path,
) -> None:
    # Un salon différent dans l'URL est correctement extrait.
    other_url = f"https://discord.com/channels/{GUILD_ID}/123456789012345678"
    bridge = DiscordBridgeServer(
        channel_url=other_url,
        port=0,
        state_path=tmp_path / "state.json",
    )
    assert bridge.channel_id == "123456789012345678"
    ok, message = bridge.start()
    assert ok is True, message
    try:
        client = _Client(bridge.port)
        # Le heartbeat du salon configuré par défaut est ignoré.
        status, _headers, data = _post_json(
            client, "/heartbeat", {"channel_id": CHANNEL_ID}
        )
        assert status == 200
        assert data["ok"] is True and data["channel_match"] is False
        assert bridge.status_snapshot()["extension_connected"] is False

        status, _headers, data = _post_json(
            client, "/heartbeat", {"channel_id": "123456789012345678"}
        )
        assert status == 200 and data["channel_match"] is True
        assert bridge.status_snapshot()["extension_connected"] is True
    finally:
        bridge.stop()


# ---------------------------------------------------------------------------
# 7. Extension : manifeste, content.js, README (analyse statique)
# ---------------------------------------------------------------------------


def _strip_line_comments(source: str) -> str:
    return "\n".join(
        line for line in source.splitlines() if not line.lstrip().startswith("//")
    )


def _read_extension_file(name: str) -> str:
    path = EXT_DIR / name
    assert path.is_file(), f"fichier d'extension manquant : {path}"
    return path.read_text(encoding="utf-8")


def test_extension_manifest_is_valid_mv3() -> None:
    manifest = json.loads(_read_extension_file("manifest.json"))
    assert manifest["manifest_version"] == 3
    assert manifest["name"] == "WaystoneOracle Discord Bridge"
    assert manifest["version"] == "1.0.0"
    assert isinstance(manifest["description"], str) and manifest["description"].strip()

    scripts = manifest["content_scripts"]
    assert isinstance(scripts, list) and len(scripts) == 1
    content_script = scripts[0]
    assert content_script["js"] == ["content.js"]
    assert content_script["run_at"] == "document_idle"
    assert set(content_script["matches"]) == {
        "https://discord.com/channels/645607528297922560/*",
        "https://ptb.discord.com/channels/645607528297922560/*",
        "https://canary.discord.com/channels/645607528297922560/*",
    }
    assert set(manifest["host_permissions"]) >= {
        "http://127.0.0.1/*",
        "http://localhost/*",
    }
    # Pas de script de fond, pas de scripts externes ni de permissions sensibles.
    assert "background" not in manifest
    assert "externally_connectable" not in manifest
    assert not manifest.get("permissions")
    assert "content_security_policy" not in manifest

    # Tous les fichiers attendus sont présents.
    for filename in ("manifest.json", "content.js", "README.md"):
        assert (EXT_DIR / filename).is_file()
    assert {path.name for path in EXT_DIR.iterdir()} == {
        "manifest.json",
        "content.js",
        "README.md",
    }


def test_extension_content_script_static_sanity() -> None:
    source = _read_extension_file("content.js")
    code = _strip_line_comments(source)

    for needle in (
        CHANNEL_ID,
        GUILD_ID,
        "http://127.0.0.1:8766",
        "/ingest",
        "/heartbeat",
        "X-Waystone-Bridge",
        "application/json",
        "channel_id",
        "initial",
        "messages",
        "MutationObserver",
        "setInterval",
        "chat-messages",
        "data-list-item-id",
        "message-content-",
        "messageContent",
        "message-username-",
        "username",
        "time[datetime]",
        "innerText",
        'credentials: "omit"',
        "initialSent",
        "pending",
        "MAX_QUEUE",
        "JSON.stringify",
    ):
        assert needle in code, f"content.js doit contenir {needle!r}"
    assert '"Content-Type": "application/json"' in code
    assert '"X-Waystone-Bridge": "1"' in code
    assert '"/ingest"' in code and '"/heartbeat"' in code
    assert re.search(r"initial:\s*Boolean\(initial\)", code)
    assert re.search(r"METHOD|method:\s*\"POST\"", code)

    # Aucun accès aux cookies / stockage / token ni à l'API Discord.
    lower = code.lower()
    for forbidden in (
        "document.cookie",
        "localstorage",
        "sessionstorage",
        "authorization",
        "webhook",
        "discord.com/api",
        "token",
    ):
        assert forbidden not in lower, f"content.js ne doit pas référencer {forbidden!r}"

    # Seule URL réseau du code : le pont local 127.0.0.1:8766.
    urls = set(re.findall(r"https?://[^\s\"'`)]+", code))
    assert urls == {"http://127.0.0.1:8766"}


def test_extension_readme_documents_install_usage_limits_and_security() -> None:
    readme = _read_extension_file("README.md")
    lower = readme.lower()
    for needle in (
        "chrome://extensions",
        "edge://extensions",
        "mode développeur",
        "charger l'extension non empaquetée",
        "127.0.0.1:8766",
        "1491928227063529542",
        "onglet",
        "arrière-plan",
        "rafraîchis",
        "aucun bot",
        "aucun token",
        "cookie",
        "perdus",
        "fermé",
        "x-waystone-bridge",
    ):
        assert needle in lower, f"README.md doit mentionner {needle!r}"
