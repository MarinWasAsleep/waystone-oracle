from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from waystone_oracle import gui
from waystone_oracle.gui import (
    WaystoneOracleApp,
    format_price_note,
    threshold_filter_labels,
)
from waystone_oracle.models import PriceTier


def _est(**kw: Any) -> SimpleNamespace:
    base = dict(
        price_tier=PriceTier.BLUE,
        quick_sell=12.4,
        market_price=15.0,
        currency="chaos",
        price_bound="",
        unverified=False,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def test_price_note_uses_quick_sell_and_display_currency() -> None:
    assert format_price_note(_est()) == ("~b/o 12 chaos", "")
    assert format_price_note(_est(quick_sell=None)) == ("~b/o 15 chaos", "")
    note = format_price_note(_est(quick_sell=30.0), "divine", 20.0, 0.05)
    assert note == ("~b/o 1.5 divine", "")


def test_price_note_warns_on_bounds_and_refuses_unknown() -> None:
    upper = format_price_note(_est(price_bound="upper"))
    assert upper is not None and "plafond" in upper[1]
    assert format_price_note(_est(price_tier=PriceTier.UNKNOWN)) is None
    assert format_price_note(_est(quick_sell=None, market_price=None)) is None
    assert format_price_note(None) is None


def test_filter_labels_follow_configured_thresholds() -> None:
    assert threshold_filter_labels({})["GREEN"] == "Vert (10–20c)"
    labels = threshold_filter_labels(
        {"thresholds": {"tier_gold_min_chaos": 40, "tier_gray_max_chaos": 2}}
    )
    assert labels["GOLD"] == "Or (40c+)"
    assert labels["BLUE"] == "Bleu (2–10c)"


def test_price_columns_sort_descending_first() -> None:
    app = object.__new__(WaystoneOracleApp)
    app._sort_column, app._sort_desc = None, False
    app._update_sort_heading_indicators = lambda: None
    app._refresh_table_view = lambda **_k: None
    app._on_sort_column("price")
    assert app._sort_desc is True
    app._on_sort_column("pos")
    assert app._sort_desc is False


def test_locked_clipboard_does_not_consume_sequence(monkeypatch: Any) -> None:
    class _Root:
        def clipboard_get(self) -> str:
            raise gui.tk.TclError("locked")

        def after(self, *_a: Any) -> str:
            return "id"

    monkeypatch.setattr(gui, "get_clipboard_sequence_number", lambda: 7)
    app = object.__new__(WaystoneOracleApp)
    app._closing = False
    app.var_clipboard = SimpleNamespace(get=lambda: True)
    app.root = _Root()
    app._last_clipboard_text, app._last_clipboard_seq = "old", 6
    for _ in range(4):
        app._poll_clipboard()
        assert app._last_clipboard_seq == 6
    app._poll_clipboard()
    assert app._last_clipboard_seq == 7
