from __future__ import annotations

import json
from pathlib import Path

from waystone_oracle.config import DEFAULT_CONFIG
from waystone_oracle.market_store import MarketStore
from waystone_oracle.models import ComparableListing, WaystoneStats
from waystone_oracle.trade_client import Trade2Client, parse_feed_rates

LEAGUE = "Conquerors of Wraeclast"
CHAOS = "Metadata/Items/Currency/CurrencyRerollRare"
DIVINE = "Metadata/Items/Currency/CurrencyModValues"
EXALTED = "Metadata/Items/Currency/CurrencyAddModToRare"


def _feed() -> dict:
    return {
        "markets": [
            {"league": LEAGUE, "volume_traded": {CHAOS: 1340, DIVINE: 100}},
            {"league": LEAGUE, "volume_traded": {CHAOS: 1000, EXALTED: 32000}},
            {"league": "Standard", "volume_traded": {CHAOS: 9000, DIVINE: 1}},
        ]
    }


def test_rates_come_from_chaos_actually_traded() -> None:
    assert parse_feed_rates(_feed(), LEAGUE) == {"divine": 13.4, "exalted": 0.03125}
    assert parse_feed_rates({"markets": []}, LEAGUE) == {}


def test_client_uses_the_feed_without_touching_trade2(tmp_path: Path) -> None:
    seen: list[str] = []

    def transport(method, url, headers, body):
        seen.append(url)
        return 200, {}, json.dumps(_feed()).encode()

    client = Trade2Client(DEFAULT_CONFIG, tmp_path, http_transport=transport)
    rates = client.get_currency_rates(LEAGUE)

    assert (rates.divine_to_chaos, rates.exalted_to_chaos) == (13.4, 0.03125)
    assert rates.source == "auto"
    assert len(seen) == 1 and "currency-exchange/poe2/" in seen[0]


def test_stored_divine_asks_follow_the_rate(tmp_path: Path) -> None:
    store = MarketStore(tmp_path / "market.db", clock=lambda: 1000.0)
    listing = ComparableListing(
        listing_id="a",
        account_name="Seller#1",
        price_amount=2.0,
        price_currency="divine",
        indexed="now",
        tier=15,
        revives=0,
        stats=WaystoneStats(10, 10, 10, 10, 100),
        has_major_brick=False,
        brick_mods=[],
        price_chaos=None,
    )
    store.upsert_listings(LEAGUE, True, [listing], divine_to_chaos=20.0)

    assert store.reprice_listings(LEAGUE, 13.4, 0.03) == 1
    (sample,) = store.get_model_samples(LEAGUE, True, True, 3600.0)
    assert sample.price == 26.8
