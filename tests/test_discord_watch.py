"""Tests exhaustifs du module Discord watch (aucun accès réseau)."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any

import pytest

from waystone_oracle.discord_watch import (
    DEFAULT_CHANNEL_URL,
    DiscordChannelWatcher,
    DiscordDeal,
    DiscordFilter,
    best_deal,
    filter_deal,
    filter_deals,
    format_deal_notification,
    format_maps_per_divine,
    parse_channel_id,
    parse_discord_deals,
)

CHANNEL_ID = "1491928227063529542"
TOKEN = "super-secret-bot-token-xyz-123"


# ---------------------------------------------------------------------------
# Aides générales
# ---------------------------------------------------------------------------


def _one(text: str, **kwargs: Any) -> DiscordDeal:
    deals = parse_discord_deals(text, **kwargs)
    assert len(deals) == 1, f"attendu 1 deal pour {text!r}, obtenu {deals!r}"
    return deals[0]


def _pairs(text: str, **kwargs: Any) -> list[tuple[int | float, float]]:
    return [(deal.maps, deal.divine) for deal in parse_discord_deals(text, **kwargs)]


def _wait_for(predicate: Any, timeout: float = 2.5) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return bool(predicate())


def _resp(
    payload: Any = None,
    *,
    status: int = 200,
    headers: dict[str, str] | None = None,
    raw: bytes | str | None = None,
) -> tuple[int, dict[str, str], bytes]:
    if raw is not None:
        body = raw.encode("utf-8") if isinstance(raw, str) else raw
    else:
        body = json.dumps([] if payload is None else payload).encode("utf-8")
    return status, dict(headers or {}), body


def _msg(
    mid: int | str,
    content: str,
    *,
    username: str = "alice",
    global_name: str | None = "Alice",
    timestamp: str = "2026-01-01T00:00:00Z",
) -> dict[str, Any]:
    author: dict[str, Any] = {"username": username}
    if global_name is not None:
        author["global_name"] = global_name
    return {"id": str(mid), "content": content, "author": author, "timestamp": timestamp}


class FakeDiscord:
    def __init__(self, handler: Any) -> None:
        self.handler = handler
        self.calls: list[dict[str, Any]] = []
        self.lock = threading.Lock()

    def __call__(self, url: str, headers: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
        with self.lock:
            index = len(self.calls)
            self.calls.append({"url": url, "headers": dict(headers)})
        return self.handler(index, url, dict(headers))

    @property
    def urls(self) -> list[str]:
        with self.lock:
            return [call["url"] for call in self.calls]


def _build_watcher(
    tmp_path: Path,
    handler: Any,
    **kwargs: Any,
) -> tuple[DiscordChannelWatcher, FakeDiscord, list[list[DiscordDeal]], list[str]]:
    fake = FakeDiscord(handler)
    statuses: list[str] = []
    batches: list[list[DiscordDeal]] = []
    channel_url = kwargs.pop("channel_url", DEFAULT_CHANNEL_URL)
    token = kwargs.pop("token", TOKEN)
    state_path = kwargs.pop("state_path", tmp_path / "discord_state.json")
    poll_interval = kwargs.pop("poll_interval_sec", 0.01)
    on_deals = kwargs.pop("on_deals", batches.append)
    on_status = kwargs.pop("on_status", statuses.append)
    watcher = DiscordChannelWatcher(
        channel_url=channel_url,
        token=token,
        state_path=state_path,
        poll_interval_sec=poll_interval,
        http_get=fake,
        on_deals=on_deals,
        on_status=on_status,
        **kwargs,
    )
    return watcher, fake, batches, statuses


# ---------------------------------------------------------------------------
# 1. parse_channel_id & constantes
# ---------------------------------------------------------------------------


def test_default_channel_url_and_constant() -> None:
    assert (
        DEFAULT_CHANNEL_URL
        == "https://discord.com/channels/645607528297922560/1491928227063529542"
    )
    assert parse_channel_id(DEFAULT_CHANNEL_URL) == CHANNEL_ID


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (DEFAULT_CHANNEL_URL, CHANNEL_ID),
        (f"{DEFAULT_CHANNEL_URL}/", CHANNEL_ID),
        (f"{DEFAULT_CHANNEL_URL}?foo=bar", CHANNEL_ID),
        ("https://discordapp.com/channels/111/222", "222"),
        ("https://canary.discord.com/channels/111/222", "222"),
        ("https://ptb.discord.com/channels/111/222/", "222"),
        ("  https://discord.com/channels/645607528297922560/1491928227063529542  ", CHANNEL_ID),
        (CHANNEL_ID, CHANNEL_ID),
        ("  123456789012345678  ", "123456789012345678"),
    ],
)
def test_parse_channel_id_accepts_urls_and_raw_ids(value: str, expected: str) -> None:
    assert parse_channel_id(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "",
        "   ",
        "abc",
        "0",
        "-1",
        "12.5",
        "https://discord.com/channels/645607528297922560",
        "https://discord.com/channels/645607528297922560/abc",
        "https://discord.com/channels/abc/1491928227063529542",
        "https://discord.com/channels/0/1491928227063529542",
        "https://discord.com/channels/111/0",
        "https://example.com/channels/111/222",
        "discord.com/channels/111/222",
    ],
)
def test_parse_channel_id_rejects_invalid(value: str) -> None:
    with pytest.raises(ValueError):
        parse_channel_id(value)


# ---------------------------------------------------------------------------
# 2. Modèles, filtres et helpers
# ---------------------------------------------------------------------------


def test_discord_deal_defaults_and_frozen() -> None:
    deal = DiscordDeal("m1", "c1", "alice", "content", 20, 1.0, 20.0)
    assert deal.stock is None
    assert deal.sold is False
    assert deal.non_corrupted is False
    assert deal.mirrored is False
    assert deal.tags == []
    assert deal.line == ""
    assert deal.timestamp == ""
    other = DiscordDeal("m2", "c1", "bob", "content", 30, 1.0, 30.0)
    deal.tags.append("x")
    assert other.tags == []
    with pytest.raises(FrozenInstanceError):
        deal.maps = 5  # type: ignore[misc]


def _filter_deal(**overrides: Any) -> DiscordDeal:
    base: dict[str, Any] = dict(
        message_id="m",
        channel_id="c",
        author="a",
        content="x",
        maps=20,
        divine=1.0,
        maps_per_divine=20.0,
    )
    base.update(overrides)
    return DiscordDeal(**base)


def test_filter_default_min_ratio_is_inclusive() -> None:
    assert filter_deal(_filter_deal(maps_per_divine=15.0)) is True
    assert filter_deal(_filter_deal(maps_per_divine=15.0001)) is True
    assert filter_deal(_filter_deal(maps_per_divine=14.9999)) is False


def test_filter_sold_default_excluded_and_include_sold() -> None:
    sold = _filter_deal(sold=True)
    assert filter_deal(sold) is False
    assert filter_deal(sold, include_sold=True) is True
    assert filter_deal(sold, DiscordFilter(include_sold=True)) is True
    assert filter_deal(sold, DiscordFilter(min_maps_per_divine=10, include_sold=True)) is True


def test_filter_require_non_corrupted() -> None:
    plain = _filter_deal(non_corrupted=False)
    clean = _filter_deal(non_corrupted=True)
    assert filter_deal(plain) is True
    assert filter_deal(clean) is True
    assert filter_deal(plain, require_non_corrupted=True) is False
    assert filter_deal(clean, require_non_corrupted=True) is True
    assert filter_deal(clean, DiscordFilter(require_non_corrupted=True)) is True


def test_filter_exclude_mirrored() -> None:
    mirrored = _filter_deal(mirrored=True)
    assert filter_deal(mirrored) is True
    assert filter_deal(mirrored, exclude_mirrored=True) is False
    assert filter_deal(mirrored, DiscordFilter(exclude_mirrored=True)) is False
    assert filter_deal(_filter_deal(mirrored=False), exclude_mirrored=True) is True


def test_filter_overrides_unknown_field_raises() -> None:
    with pytest.raises(TypeError):
        filter_deal(_filter_deal(), unknown_field=True)


def test_filter_deals_preserves_order_and_best_deal() -> None:
    a = _filter_deal(message_id="a", maps_per_divine=20.0)
    b = _filter_deal(message_id="b", maps_per_divine=25.0)
    c = _filter_deal(message_id="c", maps_per_divine=15.0)
    assert [d.message_id for d in filter_deals([a, b, c])] == ["a", "b", "c"]
    assert [d.message_id for d in filter_deals([a, b, c], min_maps_per_divine=20)] == ["a", "b"]
    assert best_deal([a, b, c]) is b
    assert best_deal([]) is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (20.0, "20 maps/div"),
        (15.0, "15 maps/div"),
        (20.5, "20.5 maps/div"),
        (13.3333, "13.33 maps/div"),
        (16.0, "16 maps/div"),
    ],
)
def test_format_maps_per_divine(value: float, expected: str) -> None:
    assert format_maps_per_divine(value) == expected


# ---------------------------------------------------------------------------
# 3. Les 4 exemples utilisateur
# ---------------------------------------------------------------------------


def test_user_example_1_price_first_custom_emoji_stock_ign() -> None:
    message = {
        "id": "9001",
        "content": (
            "WTS Softcore ... Random T15 map - "
            "3<:divine2:1502073318461931670> = 60 maps (Stock 400) ... IGN @Exile"
        ),
        "author": {"username": "seller_one", "global_name": "SellerOne"},
        "timestamp": "2026-12-29T10:00:00Z",
    }
    deals = parse_discord_deals(message, channel_id=CHANNEL_ID)
    assert len(deals) == 1
    deal = deals[0]
    assert deal.message_id == "9001"
    assert deal.channel_id == CHANNEL_ID
    assert deal.author == "SellerOne"
    assert deal.timestamp == "2026-12-29T10:00:00Z"
    assert deal.maps == 60
    assert deal.divine == 3.0
    assert deal.maps_per_divine == 20.0
    assert deal.stock == 400
    assert deal.sold is False
    assert deal.non_corrupted is False
    assert deal.mirrored is False
    assert {"softcore", "stock=400", "ign=@exile"} <= set(deal.tags)
    assert "Random T15" in deal.line
    assert "<:divine2:1502073318461931670>" in deal.content


def test_user_example_2_price_first_divine_colon_emoji() -> None:
    deal = _one("WTS Softcore ... T15 map - 1 :divine2: = 15 maps (Stock 360)")
    assert deal.maps == 15
    assert deal.divine == 1.0
    assert deal.maps_per_divine == 15.0
    assert deal.stock == 360
    assert deal.sold is False
    assert "softcore" in deal.tags


def test_user_example_3_multiple_offers_sold_non_corrupted() -> None:
    text = (
        "WTS Softcore Random T15 Non-Corrupted Waystones "
        "20 maps = 1 :divine2: 100 maps = 5 :divine2: Stock: 300 SOLD"
    )
    deals = parse_discord_deals(text)
    assert [(d.maps, d.divine, d.maps_per_divine) for d in deals] == [
        (20, 1.0, 20.0),
        (100, 5.0, 20.0),
    ]
    for deal in deals:
        assert deal.stock == 300
        assert deal.sold is True
        assert deal.non_corrupted is True
        assert {"softcore", "clean", "non-corrompu", "stock=300", "sold"} <= set(deal.tags)


def test_user_example_4_no_space_emoji_ign_sold() -> None:
    deal = _one(
        "WTS softcore random 15 non-corrupted 60maps = 3 :divine2: IGN: @fcu SOLD"
    )
    assert deal.maps == 60
    assert deal.divine == 3.0
    assert deal.maps_per_divine == 20.0
    assert deal.sold is True
    assert deal.non_corrupted is True
    assert deal.author == "@fcu"
    assert deal.stock is None
    assert {"softcore", "clean", "non-corrompu", "sold", "ign=@fcu"} <= set(deal.tags)


def test_plain_string_with_explicit_metadata_and_dict_username_fallback() -> None:
    deal = _one(
        "WTS T15 20 maps = 1 div",
        message_id="55",
        author="Bob",
        channel_id="99",
        timestamp="2026-01-01T00:00:00+00:00",
    )
    assert (deal.message_id, deal.author, deal.channel_id, deal.timestamp) == (
        "55",
        "Bob",
        "99",
        "2026-01-01T00:00:00+00:00",
    )
    from_username = parse_discord_deals(_msg(77, "WTS T15 20 maps = 1 div", username="bob", global_name=None))
    assert from_username[0].author == "bob"
    from_global = parse_discord_deals(_msg(78, "WTS T15 20 maps = 1 div", username="bob", global_name="Bobby"))
    assert from_global[0].author == "Bobby"
    explicit = parse_discord_deals(
        _msg(79, "WTS T15 20 maps = 1 div", username="bob", global_name="Bobby"),
        author="Override",
    )
    assert explicit[0].author == "Override"


@pytest.mark.parametrize("payload", [None, 123, [], b"bytes"])
def test_parse_rejects_invalid_message_type(payload: Any) -> None:
    with pytest.raises(TypeError):
        parse_discord_deals(payload)


def test_parse_empty_or_blank_returns_empty() -> None:
    assert parse_discord_deals("") == []
    assert parse_discord_deals("   \n\t ") == []
    assert parse_discord_deals({"id": "1", "content": ""}) == []


# ---------------------------------------------------------------------------
# 4. Formulations WTS / WTB / WTT
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "prefix",
    [
        "WTS",
        "[WTS]",
        "WTS!",
        "Selling",
        "sell",
        "Want to sell",
        "wants to sell",
        "S>",
        "S[",
        "For sale",
        "Vends",
        "Vend",
        "Vente",
        "à vendre",
    ],
)
def test_wts_wordings_accepted(prefix: str) -> None:
    deals = parse_discord_deals(f"{prefix} T15 20 maps = 1 div")
    assert len(deals) == 1
    assert (deals[0].maps, deals[0].divine, deals[0].maps_per_divine) == (20, 1.0, 20.0)


@pytest.mark.parametrize(
    "text",
    [
        "WTB T15 20 maps = 1 div",
        "Want to buy T15 20 maps = 1 div",
        "Buying T15 20 maps = 1 div",
        "Looking for T15 20 maps = 1 div",
        "Achète T15 20 maps = 1 div",
        "Cherche T15 20 maps = 1 div",
        "WTT T15 20 maps = 1 div",
        "WTT T16 20 maps = 1 div",
        "looking for T15 maps, paying 1 div per 20",
    ],
)
def test_wtb_or_wtt_only_rejected(text: str) -> None:
    assert parse_discord_deals(text) == []


def test_wtb_in_ign_or_signature_does_not_override_wts() -> None:
    text = "WTS T15 20 maps = 1 div | IGN: @WTBmaps | also WTB T16 maps sometimes"
    deals = parse_discord_deals(text)
    assert len(deals) == 1
    assert deals[0].maps == 20
    assert "ign=@wtbmaps" in deals[0].tags

    # Signature WTB avant la ligne WTS : le message reste accepté pour la ligne T15.
    text2 = "WTB T16 maps\nWTS T15 20 maps = 1 div"
    deals2 = parse_discord_deals(text2)
    assert [(d.maps, d.divine) for d in deals2] == [(20, 1.0)]


def test_wtt_with_sell_wording_accepted() -> None:
    deals = parse_discord_deals("WTT T15 selling 20 maps = 1 div")
    assert len(deals) == 1
    assert deals[0].maps == 20


def test_wts_with_wtb_same_line_wts_wins() -> None:
    deals = parse_discord_deals("WTS T15 20 maps = 1 div WTB T16 maps")
    assert len(deals) == 1


# ---------------------------------------------------------------------------
# 5. Paliers T15 / multi-paliers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tier_text",
    [
        "T15",
        "t 15",
        "T-15",
        "Tier 15",
        "Tier15",
        "lvl 15",
        "level 15",
        "random 15",
        "15 maps/waystones",
        "15 waystones",
        "Waystone(s) T15",
        "Waystones T15",
        "T15 map(s)",
        "T15 maps",
        "T15 waystone(s)",
        "T15 waystones",
        "T15 NC",
        "NC T15",
        "random 15 non-corrupted",
    ],
)
def test_tier_t15_forms_accepted(tier_text: str) -> None:
    deals = parse_discord_deals(f"WTS {tier_text} 20 maps = 1 div")
    assert len(deals) == 1
    assert deals[0].maps == 20
    assert deals[0].maps_per_divine == 20.0


@pytest.mark.parametrize(
    "text",
    [
        "WTS T16 20 maps = 1 div",
        "WTS T14 20 maps = 1 div",
        "WTS Tier 16 20 maps = 1 div",
        "WTS Tier14 20 maps = 1 div",
        "WTS lvl 16 20 maps = 1 div",
        "WTS T16 15 maps = 1 div",
        "WTS T16\n15 maps = 1 div",
        "WTS random 16 20 maps = 1 div",
    ],
)
def test_other_tiers_only_rejected(text: str) -> None:
    assert parse_discord_deals(text) == []


def test_multitier_message_only_emits_t15_offer_lines() -> None:
    text = (
        "WTS\n"
        "T16: 30 maps = 1.5 div\n"
        "T15: 20 maps = 1 div\n"
        "T14: 10 maps = 0.5 div\n"
        "T15: 60 maps = 3 div\n"
    )
    assert _pairs(text) == [(20, 1.0), (60, 3.0)]


def test_multitier_header_blocks_t16_and_unlabeled_under_t15() -> None:
    text = (
        "WTS\n"
        "T16\n"
        "30 maps = 1.5 div\n"
        "T15\n"
        "20 maps = 1 div\n"
        "40 maps = 2 div\n"
    )
    assert _pairs(text) == [(20, 1.0), (40, 2.0)]


def test_multitier_inline_offers_associate_nearest_tier() -> None:
    assert _pairs("WTS T16 30 maps = 1.5 div / WTS T15 20 maps = 1 div") == [(20, 1.0)]
    assert _pairs("WTS T15 20 maps = 1 div / T16 30 maps = 1.5 div") == [(20, 1.0)]
    assert _pairs("WTS T15 20 maps = 1 div T16 30 maps = 1.5 div") == [(20, 1.0)]


def test_multitier_cluster_t15_t16_accepts_offer() -> None:
    assert _pairs("WTS T15/T16 20 maps = 1 div") == [(20, 1.0)]
    assert _pairs("WTS T15 and T16 20 maps = 1 div") == [(20, 1.0)]
    assert _pairs("WTS T15/T16\n20 maps = 1 div") == [(20, 1.0)]


def test_multitier_t16_header_with_t15_item_and_t15_header_with_t16_item() -> None:
    assert _pairs("WTS T16\nT15 20 maps = 1 div") == [(20, 1.0)]
    text = "WTS T15\nT16 30 maps = 1.5 div"
    assert parse_discord_deals(text) == []


# ---------------------------------------------------------------------------
# 6. Drapeaux clean / corrompu / miroir / tags
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "flag_text",
    [
        "Non Corrupted",
        "non-corrupted",
        "non corrupted",
        "uncorrupted",
        "not corrupted",
        "non-corr",
        "non corr",
        "NC",
        "clean",
        "non corrompues",
        "non-corrompu",
        "Non Corrupted / Non Mirrored",
    ],
)
def test_non_corrupted_variants(flag_text: str) -> None:
    deal = _one(f"WTS T15 {flag_text} 20 maps = 1 div")
    assert deal.non_corrupted is True
    assert {"clean", "non-corrompu"} <= set(deal.tags)


@pytest.mark.parametrize(
    "flag_text",
    ["", "corrupted", "corrupted maps", "mirrored", "corrupted / mirrored"],
)
def test_corrupted_or_mirrored_alone_not_non_corrupted(flag_text: str) -> None:
    deal = _one(f"WTS T15 {flag_text} 20 maps = 1 div")
    assert deal.non_corrupted is False
    assert "clean" not in deal.tags


@pytest.mark.parametrize("flag_text", ["mirrored", "mirroir", "miroir"])
def test_mirrored_variants(flag_text: str) -> None:
    deal = _one(f"WTS T15 {flag_text} 20 maps = 1 div")
    assert deal.mirrored is True
    assert "miroir" in deal.tags


@pytest.mark.parametrize(
    "flag_text",
    ["non-mirrored", "non mirrored", "not mirrored", "unmirrored", "non miroir", "non miroir 20 maps = 1 div"],
)
def test_non_mirrored_variants_not_flagged_mirrored(flag_text: str) -> None:
    text = f"WTS T15 {flag_text}" if "maps" not in flag_text else f"WTS T15 {flag_text}"
    if "maps" not in text:
        text += " 20 maps = 1 div"
    deal = _one(text)
    assert deal.mirrored is False
    assert "miroir" not in deal.tags
    assert "non-miroir" in deal.tags


def test_non_corrupted_and_non_mirrored_combined() -> None:
    deal = _one("WTS Softcore Non Corrupted / Non Mirrored T15 20 maps = 1 div")
    assert deal.non_corrupted is True
    assert deal.mirrored is False
    assert {"softcore", "clean", "non-miroir"} <= set(deal.tags)


@pytest.mark.parametrize("suffix", ["8 mods", "8mod", "8-mod", "8 mod"])
def test_eight_mod_tag(suffix: str) -> None:
    deal = _one(f"WTS T15 20 maps = 1 div {suffix}")
    assert "8mod" in deal.tags
    assert "8mods" in deal.tags


def test_league_softcore_hardcore_and_explicit_league_tags() -> None:
    soft = _one("WTS Softcore T15 20 maps = 1 div")
    hard = _one("WTS hardcore T15 20 maps = 1 div")
    explicit = _one("WTS T15 league: Standard 20 maps = 1 div")
    assert "softcore" in soft.tags and "hardcore" not in soft.tags
    assert "hardcore" in hard.tags and "softcore" not in hard.tags
    assert "league=standard" in explicit.tags


# ---------------------------------------------------------------------------
# 7. Formats quantité / prix
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("WTS T15 20 maps = 1 div", (20, 1.0, 20.0)),
        ("WTS T15 1 div = 20 maps", (20, 1.0, 20.0)),
        ("WTS T15 60 maps = 3 div", (60, 3.0, 20.0)),
        ("WTS T15 3 div = 60 maps", (60, 3.0, 20.0)),
        ("WTS T15 60maps = 3:divine2:", (60, 3.0, 20.0)),
        ("WTS T15 60maps = 3:divine2:1502073318461931670", (60, 3.0, 20.0)),
        ("WTS T15 20 maps for 1 div", (20, 1.0, 20.0)),
        ("WTS T15 20 maps pour 1 divine", (20, 1.0, 20.0)),
        ("WTS T15 20 maps per div", (20, 1.0, 20.0)),
        ("WTS T15 20 maps per 1 div", (20, 1.0, 20.0)),
        ("WTS T15 1 div per 20 maps", (20, 1.0, 20.0)),
        ("WTS T15 20 maps - 1 div", (20, 1.0, 20.0)),
        ("WTS T15 20 maps : 1 div", (20, 1.0, 20.0)),
        ("WTS T15 20 maps @ 1 div", (20, 1.0, 20.0)),
        ("WTS T15 20 maps -> 1d", (20, 1.0, 20.0)),
        ("WTS T15 20 maps => 1div", (20, 1.0, 20.0)),
        ("WTS T15 20 maps / 1 div", (20, 1.0, 20.0)),
        ("WTS T15 20 maps = 1 divine", (20, 1.0, 20.0)),
        ("WTS T15 20 maps = 1 divs", (20, 1.0, 20.0)),
        ("WTS T15 20 maps = 1 D", (20, 1.0, 20.0)),
        ("WTS T15 20 maps = 1 d", (20, 1.0, 20.0)),
        ("WTS T15 20 maps = 1 divine orb", (20, 1.0, 20.0)),
        ("WTS T15 20 maps = 1 divine orbs", (20, 1.0, 20.0)),
        ("WTS T15 60 maps = 3 divine orbs", (60, 3.0, 20.0)),
        ("WTS T15 3 divine orbs = 60 maps", (60, 3.0, 20.0)),
        ("WTS T15 20 maps/div", (20, 1.0, 20.0)),
        ("WTS T15 20 maps/divine", (20, 1.0, 20.0)),
        ("WTS T15 20m/div", (20, 1.0, 20.0)),
        ("WTS T15 ratio 1:20", (20, 1.0, 20.0)),
        ("WTS T15 ratio 20:1", (20, 1.0, 20.0)),
        ("WTS T15 ratio: 1:20", (20, 1.0, 20.0)),
        ("WTS T15 1:20 div", (20, 1.0, 20.0)),
        ("WTS T15 1:20 maps", (20, 1.0, 20.0)),
        ("WTS T15 20 maps 1:20", (20, 1.0, 20.0)),
        ("WTS T15 1:20 m", (20, 1.0, 20.0)),
        ("Vends T15 1 divine les 20 maps", (20, 1.0, 20.0)),
        ("Vends T15 le lot de 60 = 3d", (60, 3.0, 20.0)),
        ("WTS T15 20\u00a0maps\u00a0=\u00a01\u00a0div", (20, 1.0, 20.0)),
        ("WTS T15 20 maps = 1 <:divine2:123456789>", (20, 1.0, 20.0)),
        ("WTS T15 20 maps = 1 <a:divine:123456789>", (20, 1.0, 20.0)),
        ("WTS T15 20 maps = 1 <:div:123456789>", (20, 1.0, 20.0)),
        ("WTS T15 20 maps = 1 <:d2:123456789>", (20, 1.0, 20.0)),
        ("WTS T15 20 maps = 1 :divine2:", (20, 1.0, 20.0)),
        ("WTS T15 20 maps = 1 :div:", (20, 1.0, 20.0)),
        ("WTS T15 20 maps = 1 :divine2:1502073318461931670", (20, 1.0, 20.0)),
        ("WTS T15 3D = 60 maps", (60, 3.0, 20.0)),
        ("WTS T15 3 divs = 60 maps", (60, 3.0, 20.0)),
    ],
)
def test_quantity_price_formats(text: str, expected: tuple[int | float, float, float]) -> None:
    deal = _one(text)
    assert deal.maps == expected[0]
    assert deal.divine == expected[1]
    assert deal.maps_per_divine == expected[2]


@pytest.mark.parametrize(
    "text",
    [
        "WTS T15 20 map = 1 div",
        "WTS T15 20 m = 1 div",
        "WTS T15 20 mps = 1 div",
        "WTS T15 20 waystone = 1 div",
        "WTS T15 20 waystones = 1 div",
        "WTS T15 20 ws = 1 div",
        "WTS T15 20 w = 1 div",
        "WTS T15 x20 = 1d",
        "WTS T15 20x = 1d",
        "WTS T15 20 x = 1d",
        "WTS T15 20 x maps = 1d",
        "WTS T15 20x maps = 1d",
        "WTS T15 qty 20 = 1d",
        "WTS T15 quantity: 20 = 1d",
        "WTS T15 20 pcs = 1d",
        "WTS T15 20 pieces = 1d",
        "WTS T15 20m = 1d",
        "WTS T15 20m/div",
    ],
)
def test_abbreviated_units_and_count_forms(text: str) -> None:
    assert _pairs(text) == [(20, 1.0)]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("WTS T15 1d = 15", (15, 1.0, 15.0)),
        ("WTS T15 1 div = 15m", (15, 1.0, 15.0)),
        ("WTS T15 3<:divine:123> = 60", (60, 3.0, 20.0)),
        ("WTS T15 20m = 1d", (20, 1.0, 20.0)),
        ("WTS T15 20 = 1d", (20, 1.0, 20.0)),
        ("WTS T15 60 = 3d", (60, 3.0, 20.0)),
        ("WTS T15 20 = 1 div", (20, 1.0, 20.0)),
        ("WTS T15 40 = 2 div", (40, 2.0, 20.0)),
        ("WTS T15 div prices 60 = 4", (60, 4.0, 15.0)),
        ("WTS T15 :divine2:1502073318461931670 60 = 4", (60, 4.0, 15.0)),
        ("WTS T15 60 = 4 :divine2:1502073318461931670", (60, 4.0, 15.0)),
        ("WTS T15 60 = 4 (div)", (60, 4.0, 15.0)),
    ],
)
def test_reverse_and_short_forms(text: str, expected: tuple[int | float, float, float]) -> None:
    deal = _one(text)
    assert (deal.maps, deal.divine, deal.maps_per_divine) == expected


@pytest.mark.parametrize(
    "text",
    [
        "WTS T15 60 = 4",
        "WTS T15 40 = 2",
        "WTS T15 20 = 1",
        "WTS T15 Stock = 400",
        "WTS T15 stock = 400",
        "WTS T15 IGN = 123456789",
        "WTS T15 60 = 4 Stock = 400",
    ],
)
def test_bare_numbers_without_divine_context_not_parsed(text: str) -> None:
    assert parse_discord_deals(text) == []


def test_bare_number_with_divine_elsewhere_in_message_is_parsed() -> None:
    text = "WTS T15 :divine2: prices\n60 = 4"
    assert _pairs(text) == [(60, 4.0)]
    text2 = "WTS T15 20 maps = 1 div, 60 = 3, 100 = 5"
    assert _pairs(text2) == [(20, 1.0), (60, 3.0), (100, 5.0)]
    assert _pairs("WTS T15 D prices\n60 = 4") == [(60, 4.0)]
    assert _pairs("WTS T15 60 = 4 D") == [(60, 4.0)]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("WTS T15 1.5 div = 30 maps", (30, 1.5, 20.0)),
        ("WTS T15 0,5d = 10 maps", (10, 0.5, 20.0)),
        ("WTS T15 2.5d=50maps", (50, 2.5, 20.0)),
        ("WTS T15 0.5 div for 10", (10, 0.5, 20.0)),
        ("WTS T15 20 maps = 1.25d", (20, 1.25, 16.0)),
        ("WTS T15 20 maps = 1,5 :divine2:", (20, 1.5, 13.3333)),
    ],
)
def test_decimal_prices(text: str, expected: tuple[int | float, float, float]) -> None:
    deal = _one(text)
    assert deal.maps == expected[0]
    assert deal.divine == expected[1]
    assert deal.maps_per_divine == pytest.approx(expected[2], abs=1e-4)


def test_multi_line_split_offers_are_joined() -> None:
    assert _pairs("WTS T15 20 maps\n= 1 div") == [(20, 1.0)]
    assert _pairs("WTS T15 3 div\n= 60 maps") == [(60, 3.0)]
    assert _pairs("WTS T15 20 maps =\n1 div") == [(20, 1.0)]
    assert _pairs("WTS T15 1d\n= 15 maps") == [(15, 1.0)]
    assert _pairs("WTS T15\n20 maps\n= 1 div") == [(20, 1.0)]


def test_inline_multiple_offers_all_syntaxes() -> None:
    assert _pairs("WTS T15 20 = 1d, 60 = 3d, 100 = 5d") == [
        (20, 1.0),
        (60, 3.0),
        (100, 5.0),
    ]
    assert _pairs("WTS T15 20 maps = 1 div / 60 maps = 3 div") == [(20, 1.0), (60, 3.0)]
    assert _pairs("WTS T15 20 maps = 1 div; 100 maps = 5 div") == [(20, 1.0), (100, 5.0)]
    assert _pairs("WTS T15\n- 20 maps = 1 div\n• 60 maps = 3 div\n1) 100 maps = 5d") == [
        (20, 1.0),
        (60, 3.0),
        (100, 5.0),
    ]
    assert _pairs("WTS T15:\n- 60 maps = 3 div\n- 20 maps = 1 div") == [(60, 3.0), (20, 1.0)]


@pytest.mark.parametrize(
    "text",
    [
        "WTS T15 20 maps = 1d (20/div)",
        "WTS T15 20 maps = 1d (20 maps/div)",
        "WTS T15 20 maps = 1 div\n20 maps = 1 div",
        "WTS T15 20 maps = 1 div (20 maps = 1 div)",
    ],
)
def test_duplicate_restatements_deduped_per_message(text: str) -> None:
    assert _pairs(text) == [(20, 1.0)]


def test_parentheses_notes_do_not_create_extra_deals() -> None:
    text = "WTS T15 20 maps = 1 div (Stock 400) (0.05 div/map) (20 each) [SOLD]"
    deals = parse_discord_deals(text)
    assert [(d.maps, d.divine) for d in deals] == [(20, 1.0)]
    assert deals[0].stock == 400
    assert deals[0].sold is True
    pure_notes = "WTS T15 20 maps = 1 div (0.05 div/map) (20 each) (Stock 50)"
    assert _pairs(pure_notes) == [(20, 1.0)]


@pytest.mark.parametrize(
    "currency_part",
    ["30 exalted", "5 chaos", "2 ex", "5 alch", "3 exalted orbs", "1 chaos orb"],
)
def test_other_currencies_are_not_parsed_as_divine(currency_part: str) -> None:
    assert parse_discord_deals(f"WTS T15 20 maps = {currency_part}") == []


def test_other_currency_line_not_overridden_by_divine_elsewhere() -> None:
    text = "WTS T15 div prices\n20 maps = 30 exalted"
    assert parse_discord_deals(text) == []
    text2 = "WTS T15 :divine2: rates\n20 maps = 5 chaos"
    assert parse_discord_deals(text2) == []


def test_explicit_separate_divine_offer_same_message_still_parsed() -> None:
    text = "WTS T15 20 maps = 30 exalted\nWTS T15 60 maps = 3 div"
    assert _pairs(text) == [(60, 3.0)]
    text2 = "WTS T15 20 maps = 30 exalted, 60 maps = 3 div"
    assert _pairs(text2) == [(60, 3.0)]
    text3 = "WTS T15 20 maps = 30 exalted / 20 maps = 1 div"
    assert _pairs(text3) == [(20, 1.0)]


@pytest.mark.parametrize(
    "text",
    [
        "WTS T15 20 maps = 1 <:fire:123456>",
        "WTS T15 20 maps = 1 :money:",
        "WTS T15 20 maps = 1 <@123456789012345678>",
        "WTS T15 20 maps = 1 <#123456789012345678>",
        "WTS T15 20 maps = 1 <@&123456789012345678>",
        "WTS T15 20 maps = 1 <:fire:123456> 60 = 3",
    ],
)
def test_non_divine_emojis_mentions_and_ids_not_parsed(text: str) -> None:
    assert parse_discord_deals(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "WTS T15 20000 maps = 1 div",
        "WTS T15 20 maps = 2000 div",
        "WTS T15 0 maps = 1 div",
        "WTS T15 20 maps = 0 div",
        "WTS T15 0 maps = 0 div",
    ],
)
def test_absurd_or_zero_values_rejected(text: str) -> None:
    assert parse_discord_deals(text) == []


def test_large_but_allowed_values_are_kept() -> None:
    deal = _one("WTS T15 10000 maps = 1 div")
    assert (deal.maps, deal.divine) == (10000, 1.0)
    deal2 = _one("WTS T15 10000 maps = 1000 div")
    assert (deal2.maps, deal2.divine, deal2.maps_per_divine) == (10000, 1000.0, 10.0)


def test_timestamps_and_ids_not_parsed_as_offers() -> None:
    assert _pairs("WTS T15 20 maps = 1 div 12:30") == [(20, 1.0)]
    assert _pairs("WTS T15 at 12:30 1:20 div") == [(20, 1.0)]
    assert parse_discord_deals("WTS T15 12:30") == []
    assert parse_discord_deals("WTS T15 1:20") == []
    assert _pairs("WTS T15 20 maps = 1 div 1502073318461931670 = 3") == [(20, 1.0)]
    assert _pairs("WTS T15 20 maps = 1 div 2026-01-01 12:30") == [(20, 1.0)]


def test_bare_colon_ratio_requires_map_or_divine_context() -> None:
    assert _pairs("WTS T15 1:20 div") == [(20, 1.0)]
    assert _pairs("WTS T15 1:20 maps") == [(20, 1.0)]
    assert parse_discord_deals("WTS T15 1:20") == []


# ---------------------------------------------------------------------------
# 8. Stock & statut sold
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected_stock"),
    [
        ("WTS T15 20 maps = 1 div Stock 400", 400),
        ("WTS T15 20 maps = 1 div Stock: 300", 300),
        ("WTS T15 20 maps = 1 div stock=50", 50),
        ("WTS T15 20 maps = 1 div stock = 50", 50),
        ("WTS T15 20 maps = 1 div 400 in stock", 400),
        ("WTS T15 20 maps = 1 div have 400", 400),
        ("WTS T15 20 maps = 1 div x400 stock", 400),
        ("WTS T15 20 maps = 1 div remaining 300", 300),
        ("WTS T15 20 maps = 1 div 300 available", 300),
        ("WTS T15 Stock: 300 20 maps = 1 div", 300),
        ("WTS T15 stock=50 20 maps = 1 div", 50),
        ("WTS T15 stock = 400 20 maps = 1 div", 400),
        ("WTS T15 400 in stock 20 maps = 1 div", 400),
        ("WTS T15 20 maps = 1 div (Stock 400)", 400),
        ("WTS T15 20 maps = 1 div stock: 1,000", 1000),
        ("WTS T15 20 maps = 1 div Stock: 0", 0),
    ],
)
def test_stock_variants(text: str, expected_stock: int) -> None:
    deal = _one(text)
    assert deal.stock == expected_stock
    assert f"stock={expected_stock}" in deal.tags


def test_stock_absent_is_none() -> None:
    deal = _one("WTS T15 20 maps = 1 div")
    assert deal.stock is None
    assert not any(tag.startswith("stock=") for tag in deal.tags)


@pytest.mark.parametrize(
    ("text", "expected_stock"),
    [
        ("WTS T15 20 maps = 1 div SOLD", None),
        ("WTS T15 20 maps = 1 div Stock: 300 SOLD", 300),
        ("WTS T15 20 maps = 1 div sold out", None),
        ("WTS T15 20 maps = 1 div all sold", None),
        ("WTS T15 20 maps = 1 div closed", None),
        ("WTS T15 20 maps = 1 div done", None),
        ("WTS T15 20 maps = 1 div trade complete", None),
        ("WTS T15 20 maps = 1 div trade completed", None),
        ("WTS T15 20 maps = 1 div out of stock", None),
        ("WTS T15 20 maps = 1 div 0 stock", 0),
        ("WTS T15 20 maps = 1 div plus de stock", None),
        ("WTS T15 20 maps = 1 div [SOLD]", None),
        ("WTS T15 20 maps = 1 div VENDU", None),
    ],
)
def test_sold_variants(text: str, expected_stock: int | None) -> None:
    deal = _one(text)
    assert deal.sold is True
    assert deal.stock == expected_stock
    assert "sold" in deal.tags


@pytest.mark.parametrize(
    "text",
    [
        "WTS T15 20 maps = 1 div soldier",
        "WTS T15 20 maps = 1 div stock 50",
        "WTS T15 20 maps = 1 div unsold?",  # "unsold" contient sold sans frontière avant
        "WTS T15 20 maps = 1 div (closed?)",  # sera testé à part si besoin
    ],
)
def test_sold_word_needs_word_boundary(text: str) -> None:
    deals = parse_discord_deals(text)
    if "closed?" in text:
        # "closed" est bien un mot ici : le comportement attendu est sold=True.
        assert deals and deals[0].sold is True
    else:
        assert deals and deals[0].sold is False


def test_strikethrough_on_offer_line_marks_only_that_offer_sold() -> None:
    deal = _one("WTS T15 ~~20 maps = 1 div~~")
    assert deal.sold is True
    assert "sold" in deal.tags

    deal = _one("~~WTS T15 20 maps = 1 div~~")
    assert deal.sold is True

    deals = parse_discord_deals("WTS T15 ~~20 maps = 1 div~~ 60 maps = 3 div")
    assert [(d.maps, d.sold) for d in deals] == [(20, True), (60, False)]

    deals2 = parse_discord_deals("WTS T15\n~~20 maps = 1 div~~\n60 maps = 3 div")
    assert [(d.maps, d.sold) for d in deals2] == [(20, True), (60, False)]


def test_strikethrough_around_whole_multiline_message() -> None:
    deals = parse_discord_deals("~~WTS T15\n20 maps = 1 div~~")
    assert len(deals) == 1
    assert deals[0].sold is True
    assert "sold" in deals[0].tags


def test_strikethrough_on_other_part_does_not_mark_offer_sold() -> None:
    deal = _one("WTS T15 20 maps = 1 div ~~Stock 300~~")
    assert deal.sold is False
    assert deal.stock == 300
    deals = parse_discord_deals("~~WTS T15~~\n20 maps = 1 div")
    assert deals and deals[0].sold is False


def test_message_wide_sold_marks_all_offers_sold() -> None:
    deals = parse_discord_deals("WTS T15\n20 maps = 1 div\n60 maps = 3 div\nSOLD")
    assert len(deals) == 2
    assert all(d.sold for d in deals)


def test_line_specific_stock_values() -> None:
    deals = parse_discord_deals(
        "WTS T15\n20 maps = 1 div Stock 100\n60 maps = 3 div Stock 200\n100 maps = 5 div"
    )
    # Les lignes sans stock propre héritent du stock du message (premier trouvé : 100).
    assert [d.stock for d in deals] == [100, 200, 100]


# ---------------------------------------------------------------------------
# 9. Formats de message (embeds, markdown, mentions, IGN)
# ---------------------------------------------------------------------------


def test_embed_title_description_fields_parsed() -> None:
    message = {
        "id": "42",
        "content": "",
        "timestamp": "2026-01-01T00:00:00Z",
        "author": {"username": "bob"},
        "embeds": [
            {
                "title": "WTS T15",
                "description": "20 maps = 1 div",
                "fields": [
                    {"name": "Stock", "value": "300"},
                    {"name": "IGN", "value": "@bobby"},
                ],
            }
        ],
    }
    deals = parse_discord_deals(message, channel_id="999")
    assert len(deals) == 1
    deal = deals[0]
    assert (deal.message_id, deal.channel_id, deal.author) == ("42", "999", "bob")
    assert deal.timestamp == "2026-01-01T00:00:00Z"
    assert (deal.maps, deal.divine, deal.stock) == (20, 1.0, 300)
    assert "ign=@bobby" in deal.tags
    assert "20 maps = 1 div" in deal.line or "20 maps = 1 div" in deal.content


def test_embed_with_only_fields_name_valued_offer() -> None:
    message = {
        "id": "43",
        "content": "",
        "author": {"username": "bob"},
        "embeds": [
            {
                "fields": [
                    {"name": "WTS T15", "value": "60 maps = 3 div"},
                ]
            }
        ],
    }
    deals = parse_discord_deals(message)
    assert [(d.maps, d.divine) for d in deals] == [(60, 3.0)]


def test_blockquote_code_block_and_markdown_formats() -> None:
    assert _pairs("> WTS T15 20 maps = 1 div") == [(20, 1.0)]
    assert _pairs("```\nWTS T15 20 maps = 1 div\n```") == [(20, 1.0)]
    assert _pairs("```diff\nWTS T15 20 maps = 1 div\n```") == [(20, 1.0)]
    assert _pairs("**WTS** __T15__ *20 maps = 1 div* ~~x~~ ||spoiler||") == [(20, 1.0)]
    assert _pairs("> **WTS** `T15`\n> 20 maps = 1 div") == [(20, 1.0)]


def test_mentions_and_custom_emojis_stripped_or_replaced() -> None:
    text = (
        "<@123456789012345678> <#456789012345678901> <@&789012345678901234> "
        "WTS T15 <:fire:123456> 20 maps = 1 <:divine2:1502073318461931670> <:fire:999>"
    )
    assert _pairs(text) == [(20, 1.0)]
    text2 = "WTS T15 20 maps = 1 <:divine2:1502073318461931670> <a:div:42>"
    assert _pairs(text2) == [(20, 1.0)]


def test_crlf_line_endings_and_ign_on_next_line() -> None:
    deals = parse_discord_deals("WTS T15\r\n20 maps = 1 div\r\nIGN: @crlf")
    assert [(d.maps, d.divine) for d in deals] == [(20, 1.0)]
    assert "ign=@crlf" in deals[0].tags


@pytest.mark.parametrize(
    ("contact", "expected_ign"),
    [
        ("IGN: @x", "@x"),
        ("IGN @x", "@x"),
        ("Whisper @x", "@x"),
        ("Whisper: @x", "@x"),
        ("PM @x", "@x"),
        ("PM: @x", "@x"),
        ("Contact @x", "@x"),
        ("Contact: @x", "@x"),
    ],
)
def test_ign_contact_patterns(contact: str, expected_ign: str) -> None:
    deal = _one(f"WTS T15 20 maps = 1 div {contact}")
    assert f"ign={expected_ign}" in deal.tags
    assert deal.author == expected_ign


def test_ign_tag_kept_when_author_param_present() -> None:
    deal = _one("WTS T15 20 maps = 1 div IGN: @seller", author="Alice")
    assert deal.author == "Alice"
    assert "ign=@seller" in deal.tags


def test_author_param_extraction_values() -> None:
    assert parse_discord_deals({"id": "1", "content": "WTS T15 20 maps = 1 div", "author": "plain"})[0].author == "plain"
    assert (
        parse_discord_deals({"id": "1", "content": "WTS T15 20 maps = 1 div", "author": {"username": "u"}})[0].author
        == "u"
    )
    assert (
        parse_discord_deals(
            {"id": "1", "content": "WTS T15 20 maps = 1 div", "author": {"username": "u", "global_name": "G"}}
        )[0].author
        == "G"
    )


def test_arbitrary_texts_do_not_crash() -> None:
    assert parse_discord_deals("random 日本語 🎉 test") == []
    assert parse_discord_deals("WTS T15 日本語 🎉 20 maps = 1 div") != []
    assert parse_discord_deals("WTS 20 maps = 1 div") == []
    assert parse_discord_deals("") == []
    assert parse_discord_deals("\n\n\n") == []


# ---------------------------------------------------------------------------
# 10. Variantes françaises
# ---------------------------------------------------------------------------


def test_french_variants() -> None:
    assert _pairs("Vends T15 20 maps pour 1 divine") == [(20, 1.0)]
    assert _pairs("Vends T15 1 divine les 20 maps") == [(20, 1.0)]
    assert _pairs("Vends T15 le lot de 60 = 3d") == [(60, 3.0)]
    deal = _one("Vends T15 non corrompues non miroir 20 maps pour 1 divine")
    assert deal.non_corrupted is True
    assert deal.mirrored is False
    assert "non-miroir" in deal.tags
    assert _pairs("Vends T15 20 maps à 1 divine") == [(20, 1.0)]


# ---------------------------------------------------------------------------
# 11. Notifications & formatage
# ---------------------------------------------------------------------------


def test_format_deal_notification_complete() -> None:
    deal = _one(
        "WTS Softcore T15 Non-Corrupted 20 maps = 1 div Stock: 300 IGN: @fcu [SOLD]",
        author="Alice",
    )
    title, lines = format_deal_notification(deal)
    assert title == "Deal Discord T15 — 20 maps pour 1 divine"
    assert isinstance(lines, list)
    joined = "\n".join(lines)
    assert "Ratio : 20.0 maps/div" in joined
    assert "Offre : 20 maps pour 1 divine" in joined
    assert "Stock : 300" in joined
    assert "non-corrompu" in joined
    assert "vendu" in joined
    assert "Auteur : Alice" in joined
    assert "IGN : @fcu" in joined
    assert "Message :" in joined


def test_format_deal_notification_minimal_and_non_integer_ratio() -> None:
    deal = _filter_deal(
        author="",
        tags=[],
        maps=20,
        divine=1.5,
        maps_per_divine=13.3333,
        line="WTS T15 20 maps = 1.5 div",
    )
    title, lines = format_deal_notification(deal)
    assert title == "Deal Discord T15 — 13.33 maps pour 1 divine"
    joined = "\n".join(lines)
    assert "Ratio : 13.33 maps/div" in joined
    assert "Offre : 20 maps pour 1.5 divine" in joined
    assert "Stock : non précisé" in joined
    assert "Attributs : standard" in joined
    assert "Auteur : inconnu" in joined
    assert "Message : WTS T15 20 maps = 1.5 div" in joined


def test_format_deal_notification_ign_only_and_truncation() -> None:
    long_line = "WTS T15 20 maps = 1 div IGN: @x " + ("blah " * 80)
    deal = _one(long_line)
    title, lines = format_deal_notification(deal)
    assert title == "Deal Discord T15 — 20 maps pour 1 divine"
    assert any(line.startswith("IGN : @") for line in lines)
    msg_line = next(line for line in lines if line.startswith("Message : "))
    assert msg_line.endswith("…")
    assert len(msg_line) < 220


def test_format_deal_notification_sold_and_mirrored_flags() -> None:
    deal = _one("WTS T15 mirrored ~~20 maps = 1 div~~")
    _, lines = format_deal_notification(deal)
    joined = "\n".join(lines)
    assert "miroir" in joined
    assert "vendu" in joined


# ---------------------------------------------------------------------------
# 12. Watcher : validation, baseline, polling, état
# ---------------------------------------------------------------------------


def test_watcher_validates_token_and_channel(tmp_path: Path) -> None:
    fake = FakeDiscord(lambda _i, _u, _h: _resp([]))
    with pytest.raises(ValueError):
        DiscordChannelWatcher(channel_url=DEFAULT_CHANNEL_URL, token="", http_get=fake)
    with pytest.raises(ValueError):
        DiscordChannelWatcher(channel_url=DEFAULT_CHANNEL_URL, token="   ", http_get=fake)
    with pytest.raises(ValueError):
        DiscordChannelWatcher(channel_url=DEFAULT_CHANNEL_URL, token="bad token\n", http_get=fake)
    with pytest.raises(ValueError):
        DiscordChannelWatcher(channel_url="https://example.com/nope", token=TOKEN, http_get=fake)
    watcher = DiscordChannelWatcher(channel_url=DEFAULT_CHANNEL_URL, token=TOKEN, http_get=fake)
    assert watcher.channel_id == CHANNEL_ID
    assert watcher.is_running is False


def test_baseline_fetches_latest_one_ignores_history_and_persists(tmp_path: Path) -> None:
    def handler(_i: int, url: str, _h: dict[str, str]) -> Any:
        assert "limit=1" in url
        assert "after=" not in url
        return _resp([_msg(100, "WTS T15 20 maps = 1 div")])

    watcher, fake, batches, statuses = _build_watcher(tmp_path, handler)
    emitted = watcher.check_once()
    assert emitted == []
    assert batches == []
    assert watcher.last_message_id == "100"
    assert statuses

    state_path = tmp_path / "discord_state.json"
    assert state_path.exists()
    assert json.loads(state_path.read_text(encoding="utf-8")) == {
        "channel_id": CHANNEL_ID,
        "last_message_id": "100",
    }
    assert not list(tmp_path.glob("*.tmp"))

    call = fake.calls[0]
    assert call["url"] == (
        f"https://discord.com/api/v10/channels/{CHANNEL_ID}/messages?limit=1"
    )
    assert call["headers"]["Authorization"] == f"Bot {TOKEN}"
    assert TOKEN not in call["url"]
    assert "Bot Bot" not in call["headers"]["Authorization"]


def test_token_with_bot_prefix_not_doubled(tmp_path: Path) -> None:
    watcher, fake, _b, _s = _build_watcher(
        tmp_path,
        lambda _i, _u, _h: _resp([]),
        token=f"Bot {TOKEN}",
    )
    watcher.check_once()
    assert fake.calls[0]["headers"]["Authorization"] == f"Bot {TOKEN}"


def test_baseline_empty_channel_persists_null(tmp_path: Path) -> None:
    watcher, _fake, batches, statuses = _build_watcher(
        tmp_path, lambda _i, _u, _h: _resp([])
    )
    assert watcher.check_once() == []
    assert watcher.last_message_id is None
    assert batches == []
    data = json.loads((tmp_path / "discord_state.json").read_text(encoding="utf-8"))
    assert data == {"channel_id": CHANNEL_ID, "last_message_id": None}
    assert any("aucun message" in status.lower() for status in statuses)


def test_second_poll_emits_only_new_message_and_updates_state(tmp_path: Path) -> None:
    def handler(index: int, url: str, _h: dict[str, str]) -> Any:
        if "limit=1" in url:
            return _resp([_msg(100, "WTS T15 20 maps = 1 div")])
        assert "after=100" in url
        return _resp([_msg(101, "WTS T15 60 maps = 3 div", username="bob", global_name="Bobby")])

    watcher, fake, batches, _statuses = _build_watcher(tmp_path, handler)
    assert watcher.check_once() == []
    deals = watcher.check_once()
    assert len(deals) == 1
    deal = deals[0]
    assert (deal.message_id, deal.channel_id, deal.author) == ("101", CHANNEL_ID, "Bobby")
    assert (deal.maps, deal.divine, deal.maps_per_divine) == (60, 3.0, 20.0)
    assert "timestamp" in deal.timestamp or deal.timestamp == "2026-01-01T00:00:00Z"
    assert batches == [[deal]]
    assert watcher.last_message_id == "101"
    state = json.loads((tmp_path / "discord_state.json").read_text(encoding="utf-8"))
    assert state["last_message_id"] == "101"
    assert "limit=50&after=100" in fake.urls[-1]

    assert watcher.check_once() == []
    assert len(batches) == 1


def test_incremental_sorts_by_snowflake_and_calls_on_deals_per_message(tmp_path: Path) -> None:
    def handler(index: int, url: str, _h: dict[str, str]) -> Any:
        if index == 0:
            return _resp([_msg(100, "WTS T15 20 maps = 1 div")])
        return _resp(
            [
                _msg(103, "WTS T15 60 maps = 3 div"),
                _msg(101, "WTB T15 20 maps = 1 div"),
                _msg(102, "WTS T15 20 maps = 1 div"),
            ]
        )

    watcher, _fake, batches, _statuses = _build_watcher(tmp_path, handler)
    watcher.check_once()
    deals = watcher.check_once()
    assert [d.message_id for d in deals] == ["102", "103"]
    assert [[d.message_id for d in batch] for batch in batches] == [["102"], ["103"]]
    assert watcher.last_message_id == "103"


def test_incremental_message_without_deals_still_advances_last_id(tmp_path: Path) -> None:
    def handler(index: int, url: str, _h: dict[str, str]) -> Any:
        if index == 0:
            return _resp([_msg(100, "WTS T15 20 maps = 1 div")])
        if index == 1:
            return _resp([_msg(101, "WTB T15 20 maps = 1 div")])
        return _resp([])

    watcher, _fake, batches, _statuses = _build_watcher(tmp_path, handler)
    watcher.check_once()
    assert watcher.check_once() == []
    assert batches == []
    assert watcher.last_message_id == "101"
    assert watcher.check_once() == []
    assert watcher.last_message_id == "101"


def test_multiple_offers_in_one_message_calls_on_deals_once(tmp_path: Path) -> None:
    def handler(index: int, _url: str, _h: dict[str, str]) -> Any:
        if index == 0:
            return _resp([_msg(100, "WTS T15 20 maps = 1 div")])
        return _resp([_msg(101, "WTS T15 20 maps = 1 div 100 maps = 5 div")])

    watcher, _fake, batches, _statuses = _build_watcher(tmp_path, handler)
    watcher.check_once()
    deals = watcher.check_once()
    assert [(d.maps, d.divine) for d in deals] == [(20, 1.0), (100, 5.0)]
    assert len(batches) == 1
    assert len(batches[0]) == 2


def test_same_message_never_emitted_twice_even_if_api_repeats_it(tmp_path: Path) -> None:
    repeated = [_msg(101, "WTS T15 20 maps = 1 div")]

    def handler(index: int, _url: str, _h: dict[str, str]) -> Any:
        if index == 0:
            return _resp([_msg(100, "WTS T15 20 maps = 1 div")])
        return _resp(repeated)

    watcher, _fake, batches, _statuses = _build_watcher(tmp_path, handler)
    watcher.check_once()
    assert [d.message_id for d in watcher.check_once()] == ["101"]
    assert watcher.check_once() == []
    assert watcher.check_once() == []
    assert len(batches) == 1


def test_watcher_filters_min_ratio_and_sold(tmp_path: Path) -> None:
    def handler(index: int, _url: str, _h: dict[str, str]) -> Any:
        if index == 0:
            return _resp([_msg(100, "WTS T15 20 maps = 1 div")])
        if index == 1:
            return _resp(
                [
                    _msg(101, "WTS T15 15 maps = 1 div"),
                    _msg(102, "WTS T15 25 maps = 1 div"),
                ]
            )
        return _resp([])

    watcher, _fake, batches, _statuses = _build_watcher(
        tmp_path, handler, deal_filter=DiscordFilter(min_maps_per_divine=16)
    )
    watcher.check_once()
    deals = watcher.check_once()
    assert [(d.message_id, d.maps_per_divine) for d in deals] == [("102", 25.0)]
    assert watcher.last_message_id == "102"
    assert len(batches) == 1

    # Sold exclu par défaut, inclus avec include_sold.
    def handler_sold(index: int, _url: str, _h: dict[str, str]) -> Any:
        if index == 0:
            return _resp([_msg(100, "WTS T15 20 maps = 1 div")])
        return _resp([_msg(101, "WTS T15 20 maps = 1 div SOLD")])

    w2, _f2, b2, _s2 = _build_watcher(
        tmp_path / "sold_default", handler_sold
    )
    w2.check_once()
    assert w2.check_once() == []
    assert b2 == []

    w3, _f3, b3, _s3 = _build_watcher(
        tmp_path / "sold_included",
        handler_sold,
        deal_filter=DiscordFilter(include_sold=True),
    )
    w3.check_once()
    deals3 = w3.check_once()
    assert len(deals3) == 1 and deals3[0].sold is True
    assert len(b3) == 1


def test_state_persistence_reload_skips_baseline(tmp_path: Path) -> None:
    state_path = tmp_path / "discord_state.json"

    def handler1(index: int, _url: str, _h: dict[str, str]) -> Any:
        if index == 0:
            return _resp([_msg(100, "WTS T15 20 maps = 1 div")])
        if index == 1:
            return _resp([_msg(101, "WTS T15 20 maps = 1 div")])
        return _resp([])

    watcher1, _f1, _b1, _s1 = _build_watcher(tmp_path, handler1, state_path=state_path)
    watcher1.check_once()
    watcher1.check_once()
    assert watcher1.last_message_id == "101"

    def handler2(index: int, url: str, _h: dict[str, str]) -> Any:
        assert index == 0
        assert "limit=50&after=101" in url
        return _resp([_msg(102, "WTS T15 30 maps = 1.5 div")])

    watcher2, fake2, batches2, _s2 = _build_watcher(tmp_path, handler2, state_path=state_path)
    assert watcher2.last_message_id == "101"
    deals = watcher2.check_once()
    assert [(d.message_id, d.maps) for d in deals] == [("102", 30)]
    assert len(batches2) == 1
    assert "after=101" in fake2.urls[0]


def test_state_channel_change_resets_baseline_and_overwrites_state(tmp_path: Path) -> None:
    state_path = tmp_path / "discord_state.json"
    state_path.write_text(
        json.dumps({"channel_id": "111111111111111111", "last_message_id": "500"}),
        encoding="utf-8",
    )

    def handler(_i: int, url: str, _h: dict[str, str]) -> Any:
        assert "limit=1" in url
        assert "after=" not in url
        return _resp([_msg(100, "WTS T15 20 maps = 1 div")])

    watcher, _fake, batches, _statuses = _build_watcher(tmp_path, handler, state_path=state_path)
    assert watcher.last_message_id is None
    assert watcher.check_once() == []
    assert batches == []
    assert watcher.last_message_id == "100"
    data = json.loads(state_path.read_text(encoding="utf-8"))
    assert data == {"channel_id": CHANNEL_ID, "last_message_id": "100"}


def test_state_corrupt_or_wrong_shape_ignored(tmp_path: Path) -> None:
    for index, raw in enumerate(["{bad json", "[]", '{"channel_id": "%s", "last_message_id": "abc"}']):
        folder = tmp_path / str(index)
        folder.mkdir()
        state_path = folder / "state.json"
        state_path.write_text(raw % CHANNEL_ID if "%s" in raw else raw, encoding="utf-8")
        watcher, _fake, _batches, _statuses = _build_watcher(folder, lambda _i, _u, _h: _resp([]), state_path=state_path)
        assert watcher.last_message_id is None
        assert watcher.check_once() == []
        assert watcher.last_message_id is None


def test_state_write_failure_does_not_crash(tmp_path: Path) -> None:
    # state_path pointe vers un dossier : l'écriture échoue mais le watcher continue.
    directory = tmp_path / "state_dir"
    directory.mkdir()
    watcher, _fake, _batches, statuses = _build_watcher(
        tmp_path,
        lambda _i, _u, _h: _resp([]),
        state_path=directory,
    )
    assert watcher.check_once() == []
    assert any("état" in status or "Erreur" in status for status in statuses)


def test_initial_true_forces_baseline_even_with_existing_state(tmp_path: Path) -> None:
    state_path = tmp_path / "discord_state.json"
    state_path.write_text(
        json.dumps({"channel_id": CHANNEL_ID, "last_message_id": "100"}),
        encoding="utf-8",
    )

    def handler(_i: int, url: str, _h: dict[str, str]) -> Any:
        assert "limit=1" in url
        assert "after=" not in url
        return _resp([_msg(200, "WTS T15 20 maps = 1 div")])

    watcher, _fake, batches, _statuses = _build_watcher(tmp_path, handler, state_path=state_path)
    assert watcher.check_once(initial=True) == []
    assert batches == []
    assert watcher.last_message_id == "200"


def test_initial_false_without_state_notifies_latest_messages(tmp_path: Path) -> None:
    def handler(_i: int, url: str, _h: dict[str, str]) -> Any:
        assert "limit=50" in url
        assert "after=" not in url
        return _resp(
            [
                _msg(101, "WTS T15 20 maps = 1 div"),
                _msg(100, "WTS T15 60 maps = 3 div"),
            ]
        )

    watcher, _fake, batches, _statuses = _build_watcher(tmp_path, handler)
    deals = watcher.check_once(initial=False)
    assert [d.message_id for d in deals] == ["100", "101"]
    assert [[d.message_id for d in batch] for batch in batches] == [["100"], ["101"]]
    assert watcher.last_message_id == "101"
    assert (tmp_path / "discord_state.json").exists()


def test_incremental_pagination_fetches_more_than_50_messages(tmp_path: Path) -> None:
    batch1 = [_msg(100 + offset, "WTB T15 10 maps = 1 div") for offset in range(1, 51)]

    def handler(index: int, url: str, _h: dict[str, str]) -> Any:
        if index == 0:
            return _resp([_msg(100, "WTB T15 10 maps = 1 div")])
        if index == 1:
            assert "after=100" in url
            return _resp(batch1)
        assert "after=150" in url
        return _resp([_msg(151, "WTS T15 20 maps = 1 div")])

    watcher, fake, batches, _statuses = _build_watcher(tmp_path, handler)
    watcher.check_once()
    deals = watcher.check_once()
    assert [(d.message_id, d.maps) for d in deals] == [("151", 20)]
    assert len(fake.calls) == 3
    assert watcher.last_message_id == "151"
    assert "limit=50&after=150" in fake.urls[-1]


# ---------------------------------------------------------------------------
# 13. test_latest
# ---------------------------------------------------------------------------


def test_test_latest_no_state_mutation_and_sorted_status(tmp_path: Path) -> None:
    state_path = tmp_path / "discord_state.json"
    payload = [
        _msg(1, "WTB T15 20 maps = 1 div"),
        _msg(2, "WTS T16 20 maps = 1 div"),
        _msg(3, "WTS T15 15 maps = 1 div"),
        _msg(4, "WTS T15 20 maps = 1 div"),
        _msg(5, "WTS T15 30 maps = 1 div SOLD"),
    ]

    def handler(_i: int, url: str, _h: dict[str, str]) -> Any:
        assert "limit=10" in url
        assert "after=" not in url
        return _resp(payload)

    watcher, fake, batches, statuses = _build_watcher(tmp_path, handler, state_path=state_path)
    status, deals = watcher.test_latest()
    assert status == "2 deal(s) trouvé(s) sur 5 messages"
    assert [(d.maps, d.maps_per_divine) for d in deals] == [(20, 20.0), (15, 15.0)]
    assert watcher.last_message_id is None
    assert not state_path.exists()
    assert batches == []
    assert statuses == []
    assert len(fake.calls) == 1

    # Deuxième appel : toujours aucune mutation d'état.
    status2, deals2 = watcher.test_latest()
    assert status2 == status
    assert [d.maps for d in deals2] == [20, 15]
    assert watcher.last_message_id is None
    assert not state_path.exists()


def test_test_latest_no_deals_exact_status(tmp_path: Path) -> None:
    payload = [_msg(1, "WTB T15 20 maps = 1 div"), _msg(2, "WTS T16 20 maps = 1 div")]
    watcher, _fake, _b, _s = _build_watcher(
        tmp_path, lambda _i, _url, _h: _resp(payload)
    )
    status, deals = watcher.test_latest()
    assert status == "Aucun deal T15 correspondant"
    assert deals == []


def test_test_latest_respects_filter_and_preserves_existing_state(tmp_path: Path) -> None:
    state_path = tmp_path / "discord_state.json"
    state_path.write_text(
        json.dumps({"channel_id": CHANNEL_ID, "last_message_id": "100"}),
        encoding="utf-8",
    )
    before = state_path.read_bytes()
    payload = [
        _msg(1, "WTS T15 20 maps = 1 div SOLD"),
        _msg(2, "WTS T15 non-corrupted 25 maps = 1 div"),
    ]
    watcher, _fake, _b, _s = _build_watcher(
        tmp_path,
        lambda _i, _url, _h: _resp(payload),
        state_path=state_path,
        deal_filter=DiscordFilter(include_sold=True, require_non_corrupted=True),
    )
    status, deals = watcher.test_latest()
    assert status == "1 deal(s) trouvé(s) sur 2 messages"
    assert [(d.maps, d.non_corrupted) for d in deals] == [(25, True)]
    assert watcher.last_message_id == "100"
    assert state_path.read_bytes() == before


def test_test_latest_limit_clamped_and_singular(tmp_path: Path) -> None:
    seen: list[str] = []

    def handler(_i: int, url: str, _h: dict[str, str]) -> Any:
        seen.append(url)
        return _resp([_msg(1, "WTS T15 20 maps = 1 div")])

    watcher, _fake, _b, _s = _build_watcher(tmp_path, handler)
    assert watcher.test_latest(limit=0)[0] == "1 deal(s) trouvé(s) sur 1 message"
    assert "limit=1" in seen[-1]
    watcher.test_latest(limit=999)
    assert "limit=100" in seen[-1]


def test_test_latest_errors_sanitized(tmp_path: Path) -> None:
    for status_code, body, expected in [
        (500, f"boom {TOKEN}", "500"),
        (401, f"token {TOKEN}", "401"),
        (429, json.dumps({"retry_after": 12.5}).encode(), "429"),
    ]:
        folder = tmp_path / str(status_code)
        folder.mkdir()
        watcher, _fake, _b, _s = _build_watcher(
            folder,
            lambda _i, _url, _h, sc=status_code, b=body: (sc, {}, b if isinstance(b, bytes) else b.encode()),
        )
        status, deals = watcher.test_latest()
        assert deals == []
        assert TOKEN not in status
        assert expected in status
        assert watcher.last_message_id is None


# ---------------------------------------------------------------------------
# 14. Gestion 429, erreurs réseau, backoff, thread
# ---------------------------------------------------------------------------


def test_check_once_429_json_retry_after_sets_status_without_crash(tmp_path: Path) -> None:
    call_count = {"n": 0}

    def handler(_i: int, _url: str, _h: dict[str, str]) -> Any:
        call_count["n"] += 1
        if call_count["n"] == 1:
            return _resp({"retry_after": 12.5, "global": False}, status=429)
        return _resp([_msg(100, "WTS T15 20 maps = 1 div")])

    watcher, _fake, _b, statuses = _build_watcher(tmp_path, handler)
    assert watcher.check_once() == []
    assert watcher.last_message_id is None
    assert any("429" in s and "12.5" in s for s in statuses)
    assert all(TOKEN not in s for s in statuses)
    # Le prochain check fonctionne normalement (baseline).
    assert watcher.check_once() == []
    assert watcher.last_message_id == "100"


def test_check_once_429_header_fallback_and_token_not_leaked(tmp_path: Path) -> None:
    body = f"rate limited {TOKEN}".encode()

    def handler(_i: int, _url: str, _h: dict[str, str]) -> Any:
        return (429, {"Retry-After": "7"}, body)

    watcher, _fake, _b, statuses = _build_watcher(tmp_path, handler)
    assert watcher.check_once() == []
    assert any("429" in s and "7" in s for s in statuses)
    assert all(TOKEN not in s for s in statuses)


def test_check_once_http_errors_and_network_errors_do_not_crash(tmp_path: Path) -> None:
    cases = [
        ("http500", lambda: (500, {}, f"token={TOKEN}".encode()), "500"),
        ("http404", lambda: (404, {}, b"{}"), "404"),
        ("http401", lambda: (401, {}, f"{TOKEN}".encode()), "401"),
        ("network", lambda: (_ for _ in ()).throw(OSError(f"network down {TOKEN}")), "Erreur"),
        ("badjson", lambda: (200, {}, b"not json"), "illisible"),
        ("notlist", lambda: (200, {}, b'{"message": "nope"}'), "invalide"),
    ]
    for name, make_response, expected in cases:
        folder = tmp_path / name
        folder.mkdir()

        def handler(_i: int, _url: str, _h: dict[str, str], fn: Any = make_response) -> Any:
            return fn()

        watcher, _fake, _b, statuses = _build_watcher(folder, handler)
        assert watcher.check_once() == []
        assert watcher.last_message_id is None
        assert not (folder / "discord_state.json").exists()
        assert any(expected in s for s in statuses), (name, statuses)
        assert all(TOKEN not in s for s in statuses)
        assert "***" not in str(watcher) or TOKEN not in repr(watcher)


def test_no_token_in_repr_or_default_callback(tmp_path: Path) -> None:
    watcher = DiscordChannelWatcher(
        channel_url=DEFAULT_CHANNEL_URL,
        token=TOKEN,
        state_path=None,
        http_get=FakeDiscord(lambda _i, _u, _h: _resp([])),
    )
    assert TOKEN not in repr(watcher)
    assert "***" in repr(watcher)


def test_background_429_waits_and_recovers(tmp_path: Path) -> None:
    def handler(index: int, url: str, _h: dict[str, str]) -> Any:
        if index == 0:
            return _resp([_msg(100, "WTS T15 20 maps = 1 div")])
        if index == 1:
            return _resp({"retry_after": 0.02}, status=429)
        if index == 2:
            return _resp([_msg(101, "WTS T15 60 maps = 3 div")])
        return _resp([])

    watcher, fake, batches, statuses = _build_watcher(
        tmp_path, handler, poll_interval_sec=0.01
    )
    watcher.start()
    try:
        assert _wait_for(lambda: len(batches) >= 1)
        assert _wait_for(lambda: any("429" in s for s in statuses))
    finally:
        watcher.stop()
    assert not watcher.is_running
    assert [d.message_id for batch in batches for d in batch] == ["101"]
    assert any("429" in s for s in statuses)
    assert all(TOKEN not in s for s in statuses)
    assert len(fake.calls) >= 3


def test_background_429_retry_capped_and_stop_is_quick(tmp_path: Path) -> None:
    def handler(index: int, url: str, _h: dict[str, str]) -> Any:
        if index == 0:
            return _resp([_msg(100, "WTS T15 20 maps = 1 div")])
        return _resp({"retry_after": 999}, status=429)

    watcher, _fake, _batches, statuses = _build_watcher(
        tmp_path, handler, poll_interval_sec=0.01
    )
    watcher.start()
    try:
        assert _wait_for(lambda: any("429" in s for s in statuses))
        assert any("300" in s for s in statuses)
        started = time.monotonic()
        watcher.stop()
        elapsed = time.monotonic() - started
        assert elapsed < 0.5
    finally:
        watcher.stop()
    assert not watcher.is_running


def test_background_network_error_backoff_then_recovery(tmp_path: Path) -> None:
    def handler(index: int, url: str, _h: dict[str, str]) -> Any:
        if index == 0:
            return _resp([_msg(100, "WTS T15 20 maps = 1 div")])
        if index == 1:
            raise OSError(f"network down {TOKEN}")
        if index == 2:
            return _resp([_msg(101, "WTS T15 60 maps = 3 div")])
        return _resp([])

    watcher, fake, batches, statuses = _build_watcher(
        tmp_path, handler, poll_interval_sec=0.01
    )
    watcher.start()
    try:
        assert _wait_for(lambda: len(batches) >= 1)
        assert any("Erreur Discord" in s or "Erreur" in s for s in statuses)
    finally:
        watcher.stop()
    assert not watcher.is_running
    assert [d.message_id for batch in batches for d in batch] == ["101"]
    assert any("Erreur" in s for s in statuses)
    assert all(TOKEN not in s for s in statuses)
    assert len(fake.calls) >= 3


def test_background_persistent_errors_do_not_crash_thread(tmp_path: Path) -> None:
    def handler(_index: int, _url: str, _h: dict[str, str]) -> Any:
        raise OSError(f"offline {TOKEN}")

    watcher, fake, _batches, statuses = _build_watcher(
        tmp_path, handler, poll_interval_sec=0.01
    )
    watcher.start()
    try:
        assert _wait_for(lambda: len(fake.calls) >= 2)
        assert watcher.is_running
        assert any("Erreur" in s for s in statuses)
    finally:
        watcher.stop()
    assert not watcher.is_running
    assert all(TOKEN not in s for s in statuses)


def test_start_idempotent_daemon_and_stop(tmp_path: Path) -> None:
    watcher, fake, _b, _s = _build_watcher(
        tmp_path,
        lambda _i, _u, _h: _resp([]),
        poll_interval_sec=0.02,
    )
    watcher.start()
    try:
        assert _wait_for(lambda: len(fake.calls) >= 1)
        assert watcher.is_running
        threads = [t for t in threading.enumerate() if t.name == "DiscordChannelWatcher"]
        assert len(threads) == 1
        first_ident = threads[0].ident
        assert threads[0].daemon is True
        watcher.start()
        threads2 = [t for t in threading.enumerate() if t.name == "DiscordChannelWatcher"]
        assert len(threads2) == 1
        assert threads2[0].ident == first_ident
        assert watcher._thread is not None  # type: ignore[attr-defined]
    finally:
        watcher.stop()
    assert not watcher.is_running
    watcher.stop()  # idempotent


def test_stop_wakes_long_interval_quickly(tmp_path: Path) -> None:
    watcher, fake, _b, _s = _build_watcher(
        tmp_path,
        lambda _i, _u, _h: _resp([]),
        poll_interval_sec=60.0,
    )
    watcher.start()
    assert _wait_for(lambda: len(fake.calls) >= 1)
    try:
        started = time.monotonic()
        watcher.stop()
        elapsed = time.monotonic() - started
        assert elapsed < 0.5
    finally:
        watcher.stop()
    assert not watcher.is_running
    assert len(fake.calls) == 1


def test_restart_after_stop(tmp_path: Path) -> None:
    watcher, fake, _b, _s = _build_watcher(
        tmp_path,
        lambda _i, _u, _h: _resp([]),
        poll_interval_sec=0.01,
    )
    watcher.start()
    try:
        assert _wait_for(lambda: len(fake.calls) >= 1)
    finally:
        watcher.stop()
    assert not watcher.is_running
    calls_after_first = len(fake.calls)
    watcher.start()
    try:
        assert _wait_for(lambda: len(fake.calls) > calls_after_first)
        assert watcher.is_running
    finally:
        watcher.stop()
    assert not watcher.is_running


def test_on_deals_callback_error_is_contained_and_token_redacted(tmp_path: Path) -> None:
    def handler(index: int, _url: str, _h: dict[str, str]) -> Any:
        if index == 0:
            return _resp([_msg(100, "WTS T15 20 maps = 1 div")])
        return _resp([_msg(101, "WTS T15 20 maps = 1 div")])

    def bad_callback(deals: list[DiscordDeal]) -> None:
        raise RuntimeError(f"callback boom {TOKEN}")

    watcher, _fake, _b, statuses = _build_watcher(
        tmp_path, handler, on_deals=bad_callback
    )
    watcher.check_once()
    deals = watcher.check_once()
    assert len(deals) == 1
    assert watcher.last_message_id == "101"
    assert all(TOKEN not in s for s in statuses)
    assert any("callback" in s for s in statuses)
