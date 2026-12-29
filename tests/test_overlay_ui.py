"""Tests for overlay, clipboard toast, and calibration UI (pure helpers + Tk smoke)."""

from __future__ import annotations

import re
import tkinter as tk
from types import SimpleNamespace
from typing import Any

import pytest

from waystone_oracle import overlay as overlay_mod
from waystone_oracle.models import (
    BucketKey,
    ComparableListing,
    PriceEstimate,
    PriceTier,
    WaystoneItem,
    WaystoneStats,
)
from waystone_oracle.overlay import (
    TOAST_RESULT_LIMIT,
    CalibrationWindow,
    ClipboardToastWindow,
    StashOverlayWindow,
    calibration_save_payload,
    clamp_header_offset,
    compute_toast_geometry,
    fit_price_pill,
    format_converted_amount,
    format_listing_stats_compact,
    format_live_result_row,
    format_raw_listing_price,
    format_search_context,
    layout_tab_pills,
)


# ---------------------------------------------------------------------------
# Pure helper tests
# ---------------------------------------------------------------------------


def test_layout_tab_pills_active_first_overflow_and_widths() -> None:
    tabs = [
        "Onglet principal très long",
        "Cartes",
        "Waystones",
        "Gemmes",
        "Divines",
        "Fragments",
    ]

    def measure(text: str, is_active: bool) -> float:
        return float(len(text)) * (7.0 if is_active else 6.0)

    available = 150.0
    pills = layout_tab_pills(tabs, "Gemmes", available, measure, pad=6.0, gap=4.0)
    labels = [p[0] for p in pills]

    # Active tab is first and always present.
    assert labels[0] == "Gemmes"
    assert pills[0][1] is True
    assert pills[0][2] is False

    # Every pill fits within the available width (including gaps).
    total = sum(p[3] for p in pills) + max(0, len(pills) - 1) * 4.0
    assert total <= available + 1e-6

    # Lower-priority tabs are truncated with a '+N' overflow pill.
    assert labels[-1].startswith("+")
    assert int(labels[-1][1:]) >= 1
    assert pills[-1][2] is True


def test_layout_tab_pills_active_fallback_and_narrow_truncation() -> None:
    def measure(text: str, is_active: bool) -> float:
        return float(len(text)) * 8.0

    # Active tab missing -> first tab becomes active.
    pills = layout_tab_pills(["Alpha", "Beta"], "Missing", 500.0, measure)
    assert pills[0][0] == "Alpha" and pills[0][1] is True
    assert [p[0] for p in pills] == ["Alpha", "Beta"]

    # Very narrow width still keeps the active pill, truncated with an ellipsis.
    narrow = layout_tab_pills(["ActiveVeryLongTab"], "ActiveVeryLongTab", 50.0, measure, pad=5.0)
    assert len(narrow) == 1
    assert narrow[0][1] is True
    assert narrow[0][0].endswith("…")
    assert narrow[0][3] <= 50.0 + 1e-6

    assert layout_tab_pills([], None, 200.0, measure) == []


def test_fit_price_pill_requires_measured_fit() -> None:
    text = "≥27c?"

    def measure(px: int) -> float:
        return len(text) * px * 0.55

    # 30x20 inner: px=12 -> w=99? compute dynamically; just assert largest fitting chosen.
    fitted = fit_price_pill(text, measure, 40.0, 20.0)
    assert fitted is not None
    pill_w, pill_h, px = fitted
    assert pill_w <= 40.0
    assert pill_h <= 20.0
    assert measure(px) + 6.0 == pytest.approx(pill_w)
    assert px + 4.0 == pytest.approx(pill_h)

    # Tiny cell cannot fit anything.
    assert fit_price_pill(text, measure, 10.0, 20.0) is None
    assert fit_price_pill(text, measure, 40.0, 5.0) is None
    assert fit_price_pill("", measure, 40.0, 20.0) is None


def test_clamp_header_offset() -> None:
    assert clamp_header_offset([], 100, 18) == 0
    assert clamp_header_offset(["A"], 10, 18) == 0
    assert clamp_header_offset(["A"], 17, 18) == 0
    assert clamp_header_offset(["A"], 18, 18) == 18
    assert clamp_header_offset(["A"], 200, 18) == 18


def test_format_converted_amount_prefix_and_units() -> None:
    assert format_converted_amount(120, "chaos", "divine", 120.0, 1.0) == "1d"
    assert format_converted_amount(1, "divine", "exalted", 120.0, 1.0) == "120ex"
    assert format_converted_amount(50, "exalted", "chaos", 120.0, 0.5) == "25c"
    assert format_converted_amount(5, "chaos", "auto", 120.0, 1.0) == "5c"
    assert format_converted_amount(1, "divine", "auto", 120.0, 1.0) == "1d"
    assert format_converted_amount(
        120, "chaos", "divine", 120.0, 1.0, prefix="≥", suffix="?"
    ) == "≥1d?"
    assert format_converted_amount(None, "chaos", "auto", 120.0, 1.0) == "—"


def test_calibration_save_payload_keys_and_values() -> None:
    payload = calibration_save_payload("12x12", 10, 20, 300, 400)
    assert payload == {
        "grid_type": "12x12",
        "x": 10,
        "y": 20,
        "width": 300,
        "height": 400,
    }
    assert set(payload) == {"grid_type", "x", "y", "width", "height"}
    assert overlay_mod._grid_cells("24x24") == 24
    assert overlay_mod._grid_cells("12x12") == 12


# ---------------------------------------------------------------------------
# Tk smoke tests (skipped automatically when no display is available)
# ---------------------------------------------------------------------------


def _make_hidden_root() -> tk.Tk:
    try:
        root = tk.Tk()
    except tk.TclError as exc:  # pragma: no cover - depends on display availability
        pytest.skip(f"Tk display unavailable: {exc}")
    root.withdraw()
    return root


def _make_item(
    x: int,
    y: int,
    *,
    brick: bool = False,
    tier: int = 15,
) -> WaystoneItem:
    return WaystoneItem(
        name="Test Waystone",
        base_type=f"Waystone (Tier {tier})",
        tier=tier,
        corrupted=True,
        revives=0,
        stats=WaystoneStats(
            monster_effectiveness=45,
            item_rarity=30,
            monster_rarity=35,
            pack_size=20,
            waystone_drop_chance=80,
        ),
        brick_mods=["max_res"] if brick else [],
        x=x,
        y=y,
    )


def _make_est(
    tier: PriceTier,
    x: int,
    y: int,
    *,
    price: float | None = 5.0,
    currency: str = "chaos",
    unverified: bool = False,
    brick: bool = False,
    price_bound: str = "",
    comparables: list[ComparableListing] | None = None,
    trade_url: str = "",
    reason: str = "",
) -> PriceEstimate:
    return PriceEstimate(
        item=_make_item(x, y, brick=brick),
        price_tier=tier,
        currency=currency,
        quick_sell=price,
        market_price=price,
        distinct_sellers=5,
        comparables=comparables or [],
        trade_url=trade_url,
        reason=reason,
        unverified=unverified,
        price_bound=price_bound,
    )


def _canvas_items(canvas: tk.Canvas) -> list[tuple[str, dict[str, str]]]:
    result: list[tuple[str, dict[str, str]]] = []
    for item in canvas.find_all():
        kind = canvas.type(item)
        options: dict[str, str] = {}
        for key in ("fill", "outline", "text", "dash", "width"):
            try:
                options[key] = str(canvas.itemcget(item, key))
            except tk.TclError:
                pass
        result.append((kind, options))
    return result


def _widget_texts(widget: tk.Misc) -> list[str]:
    texts: list[str] = []
    for child in widget.winfo_children():
        if isinstance(child, (tk.Label, tk.Button)):
            try:
                texts.append(str(child.cget("text")))
            except tk.TclError:
                pass
        texts.extend(_widget_texts(child))
    return texts


def _all_widgets(widget: tk.Misc) -> list[tk.Misc]:
    result: list[tk.Misc] = []
    for child in widget.winfo_children():
        result.append(child)
        result.extend(_all_widgets(child))
    return result


def test_overlay_smoke_mixed_tiers_no_noise_and_fast_gray() -> None:
    root = _make_hidden_root()
    overlay = StashOverlayWindow(
        root,
        {"grid_type": "24x24", "x": 10, "y": 160, "width": 840, "height": 840},
    )
    try:
        overlay.set_tabs(
            [
                "Onglet principal très long",
                "Cartes",
                "Waystones",
                "Gemmes",
                "Divines",
                "Fragments",
            ],
            "Waystones",
        )
        estimates = [
            _make_est(PriceTier.GRAY, 0, 0, price=None),
            _make_est(PriceTier.BLUE, 1, 0, price=3.0),
            _make_est(PriceTier.BLUE, 2, 0, price=4.0, unverified=True),
            _make_est(PriceTier.GREEN, 3, 0, price=12.0, unverified=True, brick=True),
            _make_est(PriceTier.GOLD, 4, 0, price=25.0, unverified=True, brick=True),
            _make_est(
                PriceTier.GOLD, 5, 0, price=1.0, currency="divine", price_bound="lower"
            ),
        ]
        overlay.set_estimates(estimates)
        overlay.show()
        root.update()
        assert overlay.canvas is not None

        items = _canvas_items(overlay.canvas)
        kinds = [kind for kind, _ in items]

        # No smooth polygons (removed rounded cell polygons) and no GRAY cell drawn.
        assert not any(kind == "polygon" for kind in kinds)
        assert not any(kind == "oval" for kind in kinds)

        # No polygon/rect with Tk's default black fill.
        for kind, opts in items:
            if kind in ("rectangle", "polygon"):
                fill = opts.get("fill", "").strip().lower()
                assert fill not in ("#000000", "black")

        # No price text for BLUE / GREEN / GRAY; only GOLD pills + header tabs have text.
        texts = [opts.get("text", "") for kind, opts in items if kind == "text"]
        assert "<1c" not in texts
        assert "3c" not in texts
        assert "4c" not in texts
        assert "12c" not in texts
        assert "?" not in texts  # no detached question-mark badge
        assert all("!" not in text and "[BRICK]" not in text for text in texts)
        assert any("25c?" in text for text in texts)
        assert any("≥1d" in text for text in texts)
        # Legend says pointillés = peu fiable, never "inconnu".
        assert any("pointillés = peu fiable" in text for text in texts)
        assert not any("inconnu" in text.lower() for text in texts)

        # Unverified BLUE/GREEN/GOLD use dashed borders (peu fiable).
        dashed = [
            opts for kind, opts in items
            if kind == "rectangle" and opts.get("dash", "").strip() not in ("", "()")
        ]
        assert len(dashed) >= 3
        dashed_outlines = {opts.get("outline", "").upper() for opts in dashed}
        assert "#60A5FA" in dashed_outlines
        assert "#4ADE80" in dashed_outlines
        assert "#FBBF24" in dashed_outlines

        # No outer dashed cyan frame in normal mode.
        assert not any(opts.get("outline", "").upper() == "#38BDF8" for _, opts in items)

        # Header geometry: window grew upward by HEADER_H, grid starts below header.
        overlay.win.update_idletasks()
        assert overlay.win.winfo_height() >= 840 + StashOverlayWindow.HEADER_H
        header_h = clamp_header_offset(overlay.tabs, 160, StashOverlayWindow.HEADER_H)
        assert header_h == StashOverlayWindow.HEADER_H

        mixed_count = len(items)

        # Mostly-gray stash: far fewer canvas items (zero cells drawn, no tabs).
        overlay.set_tabs([], None)
        overlay.set_estimates(
            [_make_est(PriceTier.GRAY, i % 24, i // 24, price=None) for i in range(120)]
        )
        overlay.redraw()
        root.update()
        gray_items = _canvas_items(overlay.canvas)
        assert len(gray_items) == 0
        assert len(gray_items) < mixed_count

        # Header offscreen clamp: y too small for header -> header hidden, grid aligned at y.
        overlay.set_tabs(["Waystones"], "Waystones")
        overlay.update_config(
            {"grid_type": "24x24", "x": 10, "y": 5, "width": 240, "height": 240}
        )
        root.update()
        assert overlay.win.winfo_height() <= 240 + 2
        assert overlay.win.winfo_y() >= 0
        # Header has no room: no tab strip drawn at all.
        assert not any(
            kind == "text" for kind, _opts in _canvas_items(overlay.canvas)
        )
        # Restore room above the grid; active tab missing -> first tab used, no crash.
        overlay.update_config(
            {"grid_type": "24x24", "x": 10, "y": 160, "width": 240, "height": 240}
        )
        overlay.set_tabs(["Cartes", "Waystones"], "Missing")
        root.update()
        tab_texts = [
            opts.get("text", "")
            for kind, opts in _canvas_items(overlay.canvas)
            if kind == "text"
        ]
        assert any("Cartes" in text for text in tab_texts)
        overlay.set_tabs([], None)
        root.update()
    finally:
        overlay.destroy()
        root.destroy()


def test_overlay_hidden_redraw_is_skipped() -> None:
    root = _make_hidden_root()
    overlay = StashOverlayWindow(
        root,
        {"grid_type": "12x12", "x": 10, "y": 160, "width": 240, "height": 240},
    )
    try:
        # Not shown yet: set_estimates/redraw must not create a window or draw.
        overlay.set_estimates([_make_est(PriceTier.GOLD, 0, 0, price=25.0)])
        overlay.redraw()
        root.update()
        assert overlay.win is None
        assert overlay.canvas is None
        # Coalesced redraw when visible: schedule does not draw until idle flush.
        overlay.show()
        root.update()
        assert overlay.canvas is not None
        assert len(overlay.canvas.find_all()) > 0
    finally:
        overlay.destroy()
        root.destroy()


def test_overlay_sell_threshold_hides_low_value_cells_and_keeps_gold() -> None:
    root = _make_hidden_root()
    overlay = StashOverlayWindow(
        root,
        {"grid_type": "24x24", "x": 10, "y": 160, "width": 840, "height": 840},
    )
    try:
        overlay.set_tabs(["Waystones"], "Waystones")
        overlay.set_estimates(
            [
                _make_est(PriceTier.GRAY, 0, 0, price=None),
                _make_est(PriceTier.BLUE, 1, 0, price=1.0),
                _make_est(PriceTier.GREEN, 2, 0, price=5.0),
                _make_est(PriceTier.GOLD, 3, 0, price=25.0),
                _make_est(PriceTier.GOLD, 4, 0, price=1.0, currency="divine"),
            ]
        )
        overlay.set_sell_threshold(10.0)
        assert overlay.sell_threshold == 10.0
        overlay.show()
        root.update()
        assert overlay.canvas is not None

        items = _canvas_items(overlay.canvas)
        for kind, opts in items:
            if kind in ("rectangle", "polygon"):
                fill = opts.get("fill", "").strip().lower()
                assert fill not in ("#000000", "black")
        outlines = {
            opts.get("outline", "").upper()
            for kind, opts in items
            if kind == "rectangle"
        }
        assert "#60A5FA" not in outlines  # BLUE 1c hidden
        assert "#4ADE80" not in outlines  # GREEN 5c hidden
        assert "#FBBF24" in outlines      # GOLD 25c kept
        texts = [opts.get("text", "") for kind, opts in items if kind == "text"]
        assert any("25c" in text for text in texts)
        assert any("1d" in text for text in texts)
        assert any("≥10c" in text for text in texts)
        assert not any(text in ("<1c", "1c", "5c") for text in texts)

        # Threshold 0 disables filtering: every non-gray estimate is drawn again.
        overlay.set_sell_threshold(0.0)
        root.update()
        items0 = _canvas_items(overlay.canvas)
        outlines0 = {
            opts.get("outline", "").upper()
            for kind, opts in items0
            if kind == "rectangle"
        }
        assert "#60A5FA" in outlines0
        assert "#4ADE80" in outlines0
        assert "#FBBF24" in outlines0
        assert "#94A3B8" not in outlines0  # GRAY still never drawn
        for kind, opts in items0:
            if kind in ("rectangle", "polygon"):
                fill = opts.get("fill", "").strip().lower()
                assert fill not in ("#000000", "black")
    finally:
        overlay.destroy()
        root.destroy()


def test_overlay_legacy_unknown_neutral_dashed_numeric_no_inconnu() -> None:
    assert overlay_mod._OVERLAY_COLORS[PriceTier.UNKNOWN] == "#CBD5E1"
    assert overlay_mod._TIER_NAMES_FR[PriceTier.UNKNOWN] == "Peu fiable"
    assert overlay_mod._TIER_NAMES_FR[PriceTier.UNKNOWN] != "Inconnu"

    root = _make_hidden_root()
    overlay = StashOverlayWindow(
        root,
        {"grid_type": "24x24", "x": 10, "y": 160, "width": 840, "height": 840},
    )
    try:
        overlay.set_tabs([], None)
        unknown_hi = _make_est(PriceTier.UNKNOWN, 0, 0, price=None)
        unknown_hi.lower_bound_c = 2.0
        unknown_hi.upper_bound_c = 40.0
        unknown_hi.unverified = True
        unknown_hi.market_price = None
        unknown_hi.quick_sell = None
        blue_low = _make_est(PriceTier.BLUE, 1, 0, price=1.0)
        overlay.set_estimates([unknown_hi, blue_low])
        overlay.set_sell_threshold(20.0)
        overlay.show()
        root.update()
        assert overlay.canvas is not None

        # Both numeric estimates are below the 20c threshold (no UNKNOWN exemption).
        items = _canvas_items(overlay.canvas)
        rects = [(kind, opts) for kind, opts in items if kind == "rectangle"]
        assert rects == []

        # Visible at threshold 0: neutral dashed border + numeric fallback pill.
        overlay.set_sell_threshold(0.0)
        root.update()
        items0 = _canvas_items(overlay.canvas)
        rects0 = [(kind, opts) for kind, opts in items0 if kind == "rectangle"]
        outlines0 = {opts.get("outline", "").upper() for _, opts in rects0}
        assert "#CBD5E1" in outlines0
        assert "#60A5FA" in outlines0
        assert "#FBBF24" not in outlines0  # never rendered as GOLD
        neutral_dashed = [
            opts for _, opts in rects0
            if opts.get("outline", "").upper() == "#CBD5E1"
            and opts.get("dash", "").strip() not in ("", "()")
        ]
        assert len(neutral_dashed) == 1
        assert float(neutral_dashed[0].get("width", "99")) <= 2.0
        # Legacy UNKNOWN gets a numeric fallback pill (never dark GOLD halo).
        assert any(
            opts.get("fill", "").strip().upper() == "#0B1220" for _, opts in rects0
        )
        assert not any(
            opts.get("outline", "").strip().upper() == "#050912" for _, opts in rects0
        )
        texts0 = [opts.get("text", "") for kind, opts in items0 if kind == "text"]
        assert "≈2c?" in texts0
        assert "?" not in texts0
        assert not any("Inconnu" in t or "1–10c" in t for t in texts0)
    finally:
        overlay.destroy()
        root.destroy()


def test_overlay_sell_threshold_fallbacks_rates_and_invalid_values() -> None:
    root = _make_hidden_root()
    overlay = StashOverlayWindow(
        root,
        {"grid_type": "12x12", "x": 10, "y": 160, "width": 480, "height": 480},
    )
    try:
        # Setting the threshold while hidden schedules nothing and creates no window.
        overlay.set_sell_threshold(5.0)
        root.update()
        assert overlay.win is None and overlay.canvas is None

        overlay.set_tabs([], None)
        quick_only = _make_est(PriceTier.GREEN, 0, 0, price=15.0)
        quick_only.market_price = None  # falls back to quick_sell
        lower_only = _make_est(PriceTier.GOLD, 1, 0, price=None)
        lower_only.market_price = None
        lower_only.quick_sell = None
        lower_only.lower_bound_c = 30.0  # falls back to lower_bound_c
        unknown = _make_est(PriceTier.BLUE, 2, 0, price=None)  # value treated as 0
        converted = _make_est(
            PriceTier.GOLD, 3, 0, price=0.2, currency="divine"
        )  # 0.2d * 150 = 30c
        overlay.update_display_preferences("auto", 150.0, 1.0)
        overlay.set_estimates([quick_only, lower_only, unknown, converted])
        overlay.set_sell_threshold(10.0)
        overlay.show()
        root.update()
        assert overlay.canvas is not None

        outlines = {
            opts.get("outline", "").upper()
            for kind, opts in _canvas_items(overlay.canvas)
            if kind == "rectangle"
        }
        assert "#4ADE80" in outlines      # 15c kept
        assert "#FBBF24" in outlines      # 30c and 30c converted kept
        assert "#60A5FA" not in outlines  # unknown (0) hidden
        for kind, opts in _canvas_items(overlay.canvas):
            if kind in ("rectangle", "polygon"):
                fill = opts.get("fill", "").strip().lower()
                assert fill not in ("#000000", "black")

        # Invalid thresholds normalize to 0 (no filtering) and redraw safely.
        overlay.set_sell_threshold(-5)
        assert overlay.sell_threshold == 0.0
        root.update()
        outlines0 = {
            opts.get("outline", "").upper()
            for kind, opts in _canvas_items(overlay.canvas)
            if kind == "rectangle"
        }
        assert "#60A5FA" in outlines0  # unknown shown once threshold is 0
        overlay.set_sell_threshold(float("nan"))
        assert overlay.sell_threshold == 0.0
        overlay.set_sell_threshold("not-a-number")  # type: ignore[arg-type]
        assert overlay.sell_threshold == 0.0
        overlay.redraw()
        root.update()
    finally:
        overlay.destroy()
        root.destroy()


def test_clipboard_toast_gold_and_gray_compact_no_bricks() -> None:
    root = _make_hidden_root()
    toast = ClipboardToastWindow(root)
    try:
        toast.update_display_preferences("chaos", 100.0, 0.5)
        comparables = [
            ComparableListing(
                listing_id="a", account_name="SellerA", price_amount=10.0,
                price_currency="chaos", indexed="", tier=15, revives=0,
                stats=WaystoneStats(monster_effectiveness=40), has_major_brick=False,
            ),
            ComparableListing(
                listing_id="b", account_name="SellerB", price_amount=1.0,
                price_currency="divine", indexed="", tier=15, revives=0,
                stats=WaystoneStats(monster_effectiveness=45), has_major_brick=False,
            ),
            ComparableListing(
                listing_id="c", account_name="SellerC", price_amount=50.0,
                price_currency="exalted", indexed="", tier=15, revives=0,
                stats=WaystoneStats(monster_effectiveness=50), has_major_brick=False,
            ),
            ComparableListing(
                listing_id="d", account_name="SellerD", price_amount=99.0,
                price_currency="chaos", indexed="", tier=15, revives=0,
                stats=WaystoneStats(monster_effectiveness=55), has_major_brick=True,
            ),
        ]
        gold = _make_est(
            PriceTier.GOLD,
            0,
            0,
            price=25.0,
            unverified=True,
            brick=True,
            price_bound="lower",
            comparables=comparables,
            trade_url="https://example.invalid/trade",
            reason="Raison #3 cache vendeurs: 7",
        )
        toast.show_estimate(gold, duration_ms=10000, route_id="isp-2")
        root.update_idletasks()
        assert toast.win is not None
        first_win = toast.win
        assert first_win.winfo_exists()
        assert first_win.state() != "withdrawn"

        texts = _widget_texts(first_win)
        joined = "\n".join(texts)
        assert "≥25c?" in joined
        assert "Or" in joined and "20c+" in joined
        assert "T15" in joined and "Corrompu" in joined and "Revives 0" in joined
        assert "Peu fiable" in joined
        assert "Vérif live via isp-2" in joined
        assert "Inconnu" not in joined
        assert "Prix inconnu" not in joined
        assert "Vente rapide" in joined and "Marché" in joined
        # No brick markers, raw reason, cache/seller jargon or raw stat paragraph.
        assert "[BRICK]" not in joined
        assert "brick" not in joined.lower()
        assert "!" not in joined
        assert "Raison" not in joined
        assert "#3" not in joined
        assert "cache" not in joined.lower()
        assert "Vendeurs" not in joined
        # No live_results -> fallback to Comparables (up to 7), raw source currency.
        assert "Comparables (4 premiers)" in joined
        rows = [t for t in texts if re.match(r"^\d+\. ", t)]
        assert len(rows) == 4
        assert rows[0].startswith("1. 10c") and "E40" in rows[0] and "SellerA" in rows[0]
        assert rows[1].startswith("2. 1d") and "E45" in rows[1] and "SellerB" in rows[1]
        assert rows[2].startswith("3. 50ex") and "E50" in rows[2] and "SellerC" in rows[2]
        assert rows[3].startswith("4. 99c") and "E55" in rows[3] and "SellerD" in rows[3]

        buttons = [w for w in _all_widgets(first_win) if isinstance(w, tk.Button)]
        trade_buttons = [b for b in buttons if "trade2" in str(b.cget("text"))]
        assert len(trade_buttons) == 1
        assert bool(trade_buttons[0].cget("command"))
        assert any(str(b.cget("text")) == "✕" for b in buttons)

        # Gray unverified reuses the same Toplevel and stays compact without bricks.
        gray = _make_est(
            PriceTier.GRAY, 0, 0, price=None, unverified=True, brick=True,
            reason="Raison #3 cache vendeurs: 9",
        )
        toast.show_estimate(gray, duration_ms=10000)
        root.update_idletasks()
        assert toast.win is first_win
        gray_texts = _widget_texts(first_win)
        gray_joined = "\n".join(gray_texts)
        assert "Peu fiable" in gray_joined
        assert "Inconnu" not in gray_joined
        assert "Prix inconnu" not in gray_joined
        assert "Vérif live via" not in gray_joined  # route_id omitted -> no route line
        assert "[BRICK]" not in gray_joined
        assert "!" not in gray_joined
        assert "#3" not in gray_joined
        assert "cache" not in gray_joined.lower()
        assert not any(t.startswith("•") for t in gray_texts)

        # Legacy UNKNOWN never says Inconnu: Peu fiable + numeric fallback price.
        unknown = _make_est(PriceTier.UNKNOWN, 0, 0, price=None, unverified=True)
        unknown.lower_bound_c = 3.0
        unknown.upper_bound_c = 10.0
        unknown.market_price = None
        unknown.quick_sell = None
        toast.show_estimate(unknown, duration_ms=10000, route_id="isp-3")
        root.update_idletasks()
        unknown_texts = _widget_texts(first_win)
        unknown_joined = "\n".join(unknown_texts)
        assert "Peu fiable" in unknown_joined
        assert "≈3c?" in unknown_joined
        assert "Vérif live via isp-3" in unknown_joined
        assert "Inconnu" not in unknown_joined
        assert "Prix inconnu" not in unknown_joined
        assert "?" not in unknown_texts
        assert "3c?" in unknown_joined

        toast.hide()
        root.update_idletasks()
        assert first_win.winfo_exists()
        assert first_win.state() == "withdrawn"
    finally:
        toast.hide()
        if toast.win is not None and toast.win.winfo_exists():
            toast.win.destroy()
        root.destroy()


def test_clipboard_toast_loading_error_replace_with_estimate() -> None:
    root = _make_hidden_root()
    toast = ClipboardToastWindow(root)
    try:
        item = _make_item(2, 3, tier=16)
        toast.show_loading(item, duration_ms=20000)
        root.update_idletasks()
        assert toast.win is not None
        win = toast.win
        assert win.winfo_exists()
        assert win.state() != "withdrawn"
        assert toast.current_mode == "loading"
        assert toast._after_id is not None

        joined = "\n".join(_widget_texts(win))
        assert "Vérification live en cours…" in joined
        assert "T16" in joined
        assert "Corrompu" in joined
        assert "Revives 0" in joined
        assert item.stats.short_summary() in joined
        # Neutral loading styling, not the red error border.
        assert str(toast._outer.cget("highlightbackground")).upper() != "#EF4444"

        # Close button hides cleanly and cancels the pending auto-hide timer.
        buttons = [w for w in _all_widgets(win) if isinstance(w, tk.Button)]
        close_buttons = [b for b in buttons if str(b.cget("text")) == "✕"]
        assert close_buttons
        close_buttons[0].invoke()
        root.update_idletasks()
        assert win.state() == "withdrawn"
        assert toast._after_id is None

        # Showing again reuses the same Toplevel; error toast has red border and message.
        toast.show_loading(item)
        toast.show_error("Ctrl+C : échec (toutes les routes ISP en cooldown, HTTP 429)")
        root.update_idletasks()
        assert toast.win is win
        assert toast.current_mode == "error"
        assert win.state() != "withdrawn"
        assert str(toast._outer.cget("highlightbackground")).upper() == "#EF4444"
        err_joined = "\n".join(_widget_texts(win))
        assert "Échec de la vérification live" in err_joined
        assert "toutes les routes ISP en cooldown" in err_joined

        # A live estimate seamlessly replaces the loading/error content in the same window.
        est = _make_est(PriceTier.GREEN, 2, 3, price=15.0, unverified=True)
        toast.show_estimate(est, route_id="isp-2", elapsed_seconds=1.23)
        root.update_idletasks()
        assert toast.win is win
        assert toast.current_mode == "estimate"
        assert win.state() != "withdrawn"
        est_joined = "\n".join(_widget_texts(win))
        assert "Vérif live via isp-2 · 1.2s" in est_joined
        assert "Vérification live en cours…" not in est_joined
        assert "Échec de la vérification live" not in est_joined

        toast.hide()
        toast.hide()  # hiding twice must not crash
        root.update_idletasks()
        assert win.state() == "withdrawn"
    finally:
        toast.hide()
        if toast.win is not None and toast.win.winfo_exists():
            toast.win.destroy()
        root.destroy()


def test_clipboard_toast_show_notice_content_color_url_button_and_replace(
    monkeypatch: Any,
) -> None:
    root = _make_hidden_root()
    opened: list[str] = []
    monkeypatch.setattr(
        overlay_mod.webbrowser, "open", lambda url: opened.append(str(url)) or True
    )
    toast = ClipboardToastWindow(root)
    try:
        item = _make_item(1, 2, tier=15)
        toast.show_loading(item, duration_ms=20000)
        root.update_idletasks()
        win = toast.win
        assert win is not None
        assert toast.current_mode == "loading"

        url = "https://discord.com/channels/645607528297922560/1491928227063529542"
        toast.show_notice(
            "Deal Discord T15 — 20 maps / 1 divine",
            ["20 maps pour 1 divine (20 maps/div)", "Vendeur : Exile#1234"],
            duration_ms=30000,
            color="#F59E0B",
            url=url,
        )
        root.update_idletasks()
        # Reuses the same Toplevel and replaces the loading content.
        assert toast.win is win
        assert toast.current_mode == "notice"
        assert toast.last_message.startswith("Deal Discord T15")
        assert win.state() != "withdrawn"
        assert toast._after_id is not None
        assert str(toast._outer.cget("highlightbackground")).upper() == "#F59E0B"
        joined = "\n".join(_widget_texts(win))
        assert "Deal Discord T15 — 20 maps / 1 divine" in joined
        assert "20 maps pour 1 divine" in joined
        assert "Vendeur : Exile#1234" in joined
        assert "Vérification live en cours…" not in joined

        buttons = [w for w in _all_widgets(win) if isinstance(w, tk.Button)]
        close_buttons = [b for b in buttons if str(b.cget("text")) == "✕"]
        assert close_buttons
        url_buttons = [
            b for b in buttons if str(b.cget("text")) == "Ouvrir le salon Discord ↗"
        ]
        assert len(url_buttons) == 1
        url_buttons[0].invoke()
        assert opened == [url]

        # Close button hides and cancels auto-hide.
        close_buttons[0].invoke()
        root.update_idletasks()
        assert win.state() == "withdrawn"
        assert toast._after_id is None

        # Default title color, readable wrap, custom label and no button without URL.
        toast.show_notice("Sans lien", ["Ligne lisible"], duration_ms=5000)
        root.update_idletasks()
        assert toast.current_mode == "notice"
        assert str(toast._outer.cget("highlightbackground")).upper() == "#38BDF8"
        sans_buttons = [
            w for w in _all_widgets(win) if isinstance(w, tk.Button)
        ]
        assert not any("Ouvrir" in str(b.cget("text")) for b in sans_buttons)
        labels = [w for w in _all_widgets(win) if isinstance(w, tk.Label)]
        line_labels = [
            lbl for lbl in labels if str(lbl.cget("text")) == "Ligne lisible"
        ]
        assert line_labels
        assert int(line_labels[0].cget("wraplength")) > 0

        # Subsequent estimate still works after a notice and replaces it.
        est = _make_est(PriceTier.GREEN, 1, 2, price=12.0)
        toast.show_estimate(est, duration_ms=10000)
        root.update_idletasks()
        assert toast.current_mode == "estimate"
        assert toast.win is win
        est_joined = "\n".join(_widget_texts(win))
        assert "Sans lien" not in est_joined
        assert "Ligne lisible" not in est_joined
        toast.hide()
    finally:
        toast.destroy()
        root.destroy()


def test_calibration_window_canvas_and_save_coordinates() -> None:
    root = _make_hidden_root()
    saved: list[dict[str, Any]] = []
    cal: CalibrationWindow | None = None
    try:
        cal = CalibrationWindow(
            root,
            {"grid_type": "12x12", "x": 40, "y": 80, "width": 300, "height": 300},
            on_save=saved.append,
        )
        assert cal.grid_type == "12x12"
        assert int(cal.canvas.cget("highlightthickness")) == 0
        assert int(cal.canvas.cget("bd")) == 0
        cal.win.update()
        # Draw once at actual canvas size and verify the amber outline is inside the canvas.
        cal._draw_grid()
        border = [
            item for item in cal.canvas.find_all()
            if cal.canvas.type(item) == "rectangle"
        ]
        assert len(border) == 1
        assert str(cal.canvas.itemcget(border[0], "outline")).upper() == "#F59E0B"
        assert str(cal.canvas.itemcget(border[0], "fill")) == ""

        expected_x = cal.canvas.winfo_rootx()
        expected_y = cal.canvas.winfo_rooty()
        expected_w = cal.canvas.winfo_width()
        expected_h = cal.canvas.winfo_height()
        cal._save()
        cal = None  # destroyed by _save

        assert len(saved) == 1
        cfg = saved[0]
        assert set(cfg) == {"grid_type", "x", "y", "width", "height"}
        assert cfg["grid_type"] == "12x12"
        assert cfg["x"] == expected_x
        assert cfg["y"] == expected_y
        assert cfg["width"] == expected_w
        assert cfg["height"] == expected_h
        assert cfg["width"] >= CalibrationWindow.MIN_SIZE
        assert cfg["height"] >= CalibrationWindow.MIN_SIZE

        # 24x24 config is also honored (minimum size enforced for tiny configs).
        saved2: list[dict[str, Any]] = []
        cal2 = CalibrationWindow(
            root,
            {"grid_type": "24x24", "x": 0, "y": 0, "width": 50, "height": 50},
            on_save=saved2.append,
        )
        assert cal2.grid_type == "24x24"
        cal2.win.update()
        assert cal2.win.winfo_width() >= CalibrationWindow.MIN_SIZE
        assert cal2.win.winfo_height() >= CalibrationWindow.MIN_SIZE
        cal2._save()
        assert len(saved2) == 1
        assert saved2[0]["grid_type"] == "24x24"
        assert saved2[0]["width"] >= CalibrationWindow.MIN_SIZE
        assert saved2[0]["height"] >= CalibrationWindow.MIN_SIZE
    finally:
        if cal is not None and cal.win.winfo_exists():
            cal.win.destroy()
        root.destroy()


# ---------------------------------------------------------------------------
# Live search results in the clipboard toast
# ---------------------------------------------------------------------------


def _make_listing(
    idx: int,
    amount: float,
    currency: str,
    *,
    seller: str | None = None,
    stats: tuple[int, int, int, int, int] = (42, 25, 19, 16, 145),
) -> ComparableListing:
    iir, mrar, pack, eff, drop = stats
    return ComparableListing(
        listing_id=f"listing-{idx}",
        account_name=seller if seller is not None else f"Seller{idx}#{1000 + idx}",
        price_amount=amount,
        price_currency=currency,
        indexed="",
        tier=15,
        revives=0,
        stats=WaystoneStats(
            item_rarity=iir,
            monster_rarity=mrar,
            pack_size=pack,
            monster_effectiveness=eff,
            waystone_drop_chance=drop,
        ),
        has_major_brick=False,
    )


def _make_search_bucket() -> BucketKey:
    return BucketKey(
        tier=15,
        corrupted=True,
        revives_zero=True,
        top_stats=(
            ("item_rarity", 10),
            ("monster_rarity", 5),
            ("pack_size", 0),
            ("monster_effectiveness", 14),
            ("waystone_drop_chance", 80),
        ),
        exclude_bricks=False,
        currency="chaos",
        max_stats=(
            ("item_rarity", 50),
            ("monster_rarity", 35),
            ("pack_size", 20),
            ("monster_effectiveness", 64),
            ("waystone_drop_chance", 125),
        ),
    )


def _parse_geometry(win: tk.Toplevel) -> tuple[int, int, int, int]:
    match = re.match(r"(\d+)x(\d+)\+(-?\d+)\+(-?\d+)", win.geometry())
    assert match is not None, f"unexpected geometry: {win.geometry()!r}"
    return tuple(int(v) for v in match.groups())  # type: ignore[return-value]


def test_live_result_formatting_and_search_context_helpers() -> None:
    listing = _make_listing(
        1, 48.6, "chaos", seller="fjj456#1234", stats=(42, 25, 19, 16, 145)
    )
    assert format_raw_listing_price(listing) == "48.6c"
    assert format_raw_listing_price(_make_listing(2, 2.0, "divine")) == "2d"
    assert format_raw_listing_price(_make_listing(3, 3.0, "exalted")) == "3ex"
    assert format_listing_stats_compact(listing.stats) == "I42 R25 P19 E16 D145"
    row = format_live_result_row(1, listing)
    assert row.startswith("1. 48.6c")
    assert "I42 R25 P19 E16 D145" in row
    assert row.endswith("· fjj456")
    assert "#" not in row

    long_seller = _make_listing(4, 1.0, "chaos", seller="VeryLongSellerName#99")
    long_row = format_live_result_row(2, long_seller)
    assert "VeryLongSellerName" not in long_row
    assert "VeryLongS…" in long_row

    est = SimpleNamespace(bucket_key=_make_search_bucket(), total_matches=462)
    assert (
        format_search_context(est)
        == "Recherche: I10–50 R5–35 P0–20 E14–64 D80–125 · 462 annonces"
    )

    min_only = SimpleNamespace(
        bucket_key=BucketKey(
            tier=15,
            corrupted=True,
            revives_zero=True,
            top_stats=(("item_rarity", 10), ("waystone_drop_chance", 80)),
            exclude_bricks=False,
            currency="chaos",
        ),
        total_matches=1,
    )
    assert format_search_context(min_only) == "Recherche: I≥10 D≥80 · 1 annonce"

    assert format_search_context(SimpleNamespace()) == ""


def test_raw_listing_price_supports_arbitrary_site_currencies() -> None:
    cases = (
        (2.0, "alch", "2 alch"),
        (1.0, "exalted", "1ex"),
        (3.0, "regal", "3 regal"),
        (1.0, "divine", "1d"),
        (5.5, "chaos", "5.5c"),
        (1.0, "mirror", "1 mirror"),
        (2.0, "vaal", "2 vaal"),
        (4.0, "annul", "4 annul"),
        (7.0, "chance", "7 chance"),
        (9.0, "aug", "9 aug"),
        (11.0, "transmute", "11 transmute"),
        (13.0, "scour", "13 scour"),
        (15.0, "alchemy", "15 alchemy"),
        (2.0, "ALCH", "2 alch"),
        (1.0, "", "1c"),
    )
    for idx, (amount, currency, expected) in enumerate(cases, start=1):
        listing = _make_listing(
            idx, amount, currency, seller=f"Seller{idx}#1", stats=(42, 25, 19, 16, 145)
        )
        assert format_raw_listing_price(listing) == expected
        row = format_live_result_row(idx, listing)
        assert row.startswith(f"{idx}. {expected}  I42 R25 P19 E16 D145")
        assert row.endswith(f"· Seller{idx}")

    no_currency = SimpleNamespace(price_amount=2.0, price_currency=None)
    assert format_raw_listing_price(no_currency) == "2c"


def test_search_context_site_style_min_only_rarity_corruption_total() -> None:
    bucket = BucketKey(
        tier=15,
        corrupted=True,
        revives_zero=False,
        top_stats=(
            ("monster_effectiveness", 26),
            ("item_rarity", 24),
            ("waystone_drop_chance", 120),
            ("monster_rarity", 41),
            ("pack_size", 18),
        ),
        exclude_bricks=False,
        currency="any",
        status="site",
        rarity="rare",
    )
    est = SimpleNamespace(bucket_key=bucket, total_matches=462)
    assert (
        format_search_context(est)
        == "Recherche site: T15 · rare · corrompu · "
        "I≥24 R≥41 P≥18 E≥26 D≥120 · 462 annonces"
    )

    # Zero mins are omitted; singleton total and non-corrupted magic item.
    magic = BucketKey(
        tier=14,
        corrupted=False,
        revives_zero=False,
        top_stats=(
            ("item_rarity", 0),
            ("pack_size", 12),
            ("monster_effectiveness", 0),
            ("waystone_drop_chance", 0),
        ),
        exclude_bricks=False,
        currency="any",
        status="site",
        rarity="magic",
    )
    assert (
        format_search_context(SimpleNamespace(bucket_key=magic, total_matches=1))
        == "Recherche site: T14 · magic · non corrompu · P≥12 · 1 annonce"
    )
    assert (
        format_search_context(SimpleNamespace(bucket_key=magic))
        == "Recherche site: T14 · magic · non corrompu · P≥12"
    )

    # Rarity falls back to the item when the bucket does not carry one.
    legacy_bucket = SimpleNamespace(
        status="site",
        tier=15,
        corrupted=False,
        rarity=None,
        top_stats=(("item_rarity", 0), ("monster_effectiveness", 26)),
    )
    item_est = SimpleNamespace(
        bucket_key=legacy_bucket,
        item=SimpleNamespace(rarity="unique", tier=15, corrupted=False),
        total_matches=1,
    )
    assert (
        format_search_context(item_est)
        == "Recherche site: T15 · unique · non corrompu · E≥26 · 1 annonce"
    )

    # Missing optional attributes never crash the context formatter.
    bare = SimpleNamespace(bucket_key=SimpleNamespace(status="site"))
    assert format_search_context(bare) == "Recherche site: rare · non corrompu"


def test_toast_geometry_bottom_right_and_clamped_to_screen() -> None:
    ww, wh, x, y = compute_toast_geometry(430, 420, 1920, 1080)
    assert (ww, wh) == (430, 420)
    assert x + ww == 1920 - 24
    assert y + wh == 1080 - 64
    assert x >= 10 and y >= 10

    ww, wh, x, y = compute_toast_geometry(200, 120, 1920, 1080, min_width=430)
    assert ww == 430

    # Oversized request is clamped inside the screen margins in both axes.
    ww, wh, x, y = compute_toast_geometry(6000, 4000, 1024, 768, min_width=430)
    assert ww <= 1024 - 20
    assert wh <= 768 - 20
    assert x >= 10 and y >= 10
    assert x + ww <= 1024 - 10
    assert y + wh <= 768 - 10

    # Tall toast still anchored above the taskbar when it fits.
    ww, wh, x, y = compute_toast_geometry(440, 700, 1920, 1080)
    assert y + wh == 1080 - 64


def test_clipboard_toast_live_results_first_7_order_and_all_tiers() -> None:
    root = _make_hidden_root()
    toast = ClipboardToastWindow(root)
    try:
        listings = [
            _make_listing(1, 2.0, "divine", seller="fjj456#1234", stats=(42, 25, 19, 16, 145)),
            _make_listing(2, 48.6, "chaos", seller="Beta#22", stats=(10, 20, 30, 40, 50)),
            _make_listing(3, 10.0, "chaos", seller="Gamma#33", stats=(11, 21, 31, 41, 51)),
            _make_listing(4, 1.5, "divine", seller="Delta#44", stats=(12, 22, 32, 42, 52)),
            _make_listing(5, 3.0, "exalted", seller="Epsilon#55", stats=(13, 23, 33, 43, 53)),
            _make_listing(6, 20.0, "chaos", seller="Zeta#66", stats=(14, 24, 34, 44, 54)),
            _make_listing(7, 7.2, "chaos", seller="Eta#77", stats=(15, 25, 35, 45, 55)),
            _make_listing(8, 999.0, "chaos", seller="Hidden8#88", stats=(1, 2, 3, 4, 5)),
            _make_listing(9, 888.0, "chaos", seller="Hidden9#99", stats=(6, 7, 8, 9, 10)),
            _make_listing(10, 777.0, "divine", seller="Hidden10#11", stats=(2, 3, 4, 5, 6)),
        ]
        fallback = [_make_listing(99, 123.0, "chaos", seller="FallbackSeller#1")]
        for tier in (PriceTier.BLUE, PriceTier.GREEN, PriceTier.GOLD):
            est = _make_est(
                tier,
                0,
                0,
                price=15.0,
                unverified=True,
                comparables=fallback,
            )
            setattr(est, "live_results", listings)
            setattr(est, "bucket_key", _make_search_bucket())
            setattr(est, "total_matches", 462)

            toast.show_estimate(est, route_id="isp-2", elapsed_seconds=2.34)
            root.update_idletasks()
            assert toast.win is not None
            win = toast.win
            texts = _widget_texts(win)
            joined = "\n".join(texts)
            rows = [t for t in texts if re.match(r"^\d+\. ", t)]

            assert len(rows) == TOAST_RESULT_LIMIT == 7
            assert rows[0].startswith("1. 2d")
            assert "I42 R25 P19 E16 D145" in rows[0]
            assert rows[0].endswith("· fjj456")
            assert rows[1].startswith("2. 48.6c")
            assert "I10 R20 P30 E40 D50" in rows[1]
            assert rows[2].startswith("3. 10c")
            assert rows[3].startswith("4. 1.5d")
            assert rows[4].startswith("5. 3ex")
            assert rows[5].startswith("6. 20c")
            assert rows[6].startswith("7. 7.2c")
            assert "I15 R25 P35 E45 D55" in rows[6]

            assert "Résultats live (7 premiers)" in joined
            assert (
                "Recherche: I10–50 R5–35 P0–20 E14–64 D80–125 · 462 annonces"
                in joined
            )
            assert "FallbackSeller" not in joined
            assert "Comparables (" not in joined
            assert "Hidden8" not in joined and "999c" not in joined
            assert "Peu fiable" in joined
            assert "Vérif live via isp-2 · 2.3s" in joined
            assert "Vente rapide" in joined and "Marché" in joined

            ww, hh, x, y = _parse_geometry(win)
            sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
            assert 420 <= ww <= 460
            assert x >= 0 and y >= 0
            assert x + ww <= sw
            assert y + hh <= sh

            buttons = [w for w in _all_widgets(win) if isinstance(w, tk.Button)]
            assert any(str(b.cget("text")) == "✕" for b in buttons)
    finally:
        toast.hide()
        if toast.win is not None and toast.win.winfo_exists():
            toast.win.destroy()
        root.destroy()


def test_clipboard_toast_live_results_growth_fewer_empty_and_legacy() -> None:
    root = _make_hidden_root()
    toast = ClipboardToastWindow(root)
    try:
        listings = [
            _make_listing(i, float(i), "chaos", seller=f"Seller{i}#1")
            for i in range(1, 8)
        ]
        est = _make_est(PriceTier.GREEN, 0, 0, price=8.0)
        setattr(est, "live_results", listings[:1])
        toast.show_estimate(est, duration_ms=10000)
        root.update_idletasks()
        assert toast.win is not None
        win = toast.win
        _, hh1, _, _ = _parse_geometry(win)
        joined1 = "\n".join(_widget_texts(win))
        assert "Résultats live (1 premier)" in joined1
        assert len([t for t in _widget_texts(win) if re.match(r"^\d+\. ", t)]) == 1

        setattr(est, "live_results", listings)
        toast.show_estimate(est, duration_ms=10000)
        root.update_idletasks()
        _, hh7, _, _ = _parse_geometry(win)
        rows7 = [t for t in _widget_texts(win) if re.match(r"^\d+\. ", t)]
        assert len(rows7) == 7
        assert hh7 > hh1 + 20

        setattr(est, "live_results", listings[:3])
        toast.show_estimate(est, duration_ms=10000)
        root.update_idletasks()
        texts3 = _widget_texts(win)
        rows3 = [t for t in texts3 if re.match(r"^\d+\. ", t)]
        assert len(rows3) == 3
        assert "Résultats live (3 premiers)" in "\n".join(texts3)

        # Empty live results + no comparables -> explicit empty message.
        empty_est = _make_est(PriceTier.BLUE, 0, 0, price=3.0)
        setattr(empty_est, "live_results", [])
        setattr(empty_est, "comparables", [])
        toast.show_estimate(empty_est, duration_ms=10000)
        root.update_idletasks()
        empty_joined = "\n".join(_widget_texts(win))
        assert "Aucune annonce retournée par la recherche live" in empty_joined
        assert not [t for t in _widget_texts(win) if re.match(r"^\d+\. ", t)]

        # Legacy estimate object without live_results/comparables/bucket attrs.
        legacy = SimpleNamespace(
            item=_make_item(0, 0),
            price_tier=PriceTier.BLUE,
            currency="chaos",
            quick_sell=3.0,
            market_price=3.0,
            distinct_sellers=1,
            unverified=False,
            price_bound="",
            trade_url="",
            display_price=lambda *_a, **_k: "3c",
        )
        toast.show_estimate(legacy, duration_ms=10000, route_id="isp-1")
        root.update_idletasks()
        legacy_texts = _widget_texts(win)
        legacy_joined = "\n".join(legacy_texts)
        assert "Aucune annonce retournée par la recherche live" in legacy_joined
        assert "3c" in legacy_joined
        assert "Vérif live via isp-1" in legacy_joined
        assert not [t for t in legacy_texts if re.match(r"^\d+\. ", t)]

        # Empty live results still fall back to legacy comparables.
        fallback_est = _make_est(
            PriceTier.GOLD,
            0,
            0,
            price=25.0,
            comparables=listings[:2],
        )
        setattr(fallback_est, "live_results", [])
        toast.show_estimate(fallback_est, duration_ms=10000)
        root.update_idletasks()
        fallback_texts = _widget_texts(win)
        assert "Comparables (2 premiers)" in "\n".join(fallback_texts)
        assert len([t for t in fallback_texts if re.match(r"^\d+\. ", t)]) == 2
    finally:
        toast.hide()
        if toast.win is not None and toast.win.winfo_exists():
            toast.win.destroy()
        root.destroy()


# ---------------------------------------------------------------------------
# Inventory hover-scan overlay (pure helpers + fake canvas + Tk smoke)
# ---------------------------------------------------------------------------


def test_inventory_marker_geometry_and_header_text() -> None:
    from waystone_oracle.overlay import (
        InventoryOverlayWindow,
        inventory_header_text,
        inventory_marker_geometry,
    )

    assert InventoryOverlayWindow.MARKER_SIZE == 34
    assert inventory_marker_geometry(100, 200) == (83.0, 183.0, 117.0, 217.0)
    assert inventory_marker_geometry(100, 200, 40) == (80.0, 180.0, 120.0, 220.0)
    assert inventory_header_text(0) == "Inventaire — 0 scanné"
    assert inventory_header_text(1) == "Inventaire — 1 scanné"
    assert inventory_header_text(3) == "Inventaire — 3 scannés"
    assert inventory_header_text("bad") == "Inventaire — 0 scanné"  # type: ignore[arg-type]


def test_inventory_marker_style_colors_dashed_and_price_text() -> None:
    from waystone_oracle.overlay import (
        inventory_marker_price_text,
        inventory_marker_style,
    )

    gold = _make_est(PriceTier.GOLD, 0, 0, price=25.0)
    gold_style = inventory_marker_style(gold)
    assert gold_style["color"] == PriceTier.GOLD.color_hex
    assert gold_style["dashed"] is False
    assert gold_style["halo"] is True
    assert gold_style["width"] == 3.0
    assert gold_style["price_text"] == "25c"
    assert gold_style["show_pill"] is True

    blue_weak = _make_est(PriceTier.BLUE, 0, 0, price=4.0, unverified=True)
    weak_style = inventory_marker_style(blue_weak)
    assert weak_style["color"] == PriceTier.BLUE.color_hex
    assert weak_style["dashed"] is True
    assert weak_style["halo"] is False
    assert weak_style["price_text"] == "4c?"
    assert weak_style["low_confidence"] is True

    green = _make_est(PriceTier.GREEN, 0, 0, price=12.0)
    green_style = inventory_marker_style(green)
    assert green_style["color"] == PriceTier.GREEN.color_hex
    assert green_style["dashed"] is False
    assert green_style["width"] == 2.5

    unknown = _make_est(PriceTier.UNKNOWN, 0, 0, price=None)
    unknown_style = inventory_marker_style(unknown)
    assert unknown_style["color"] == PriceTier.UNKNOWN.color_hex
    assert unknown_style["dashed"] is True
    assert unknown_style["low_confidence"] is True
    price_txt = inventory_marker_price_text(unknown)
    assert price_txt.startswith("≈")
    assert price_txt.endswith("?")
    # Display currency conversion still works for the pill label.
    divine = _make_est(
        PriceTier.GOLD,
        0,
        0,
        price=1.0,
        currency="divine",
        price_bound="lower",
    )
    assert inventory_marker_style(divine, "chaos", 100.0, 1.0)["price_text"] == "≥100c"


class _FakeOverlayFont:
    def measure(self, text: str) -> int:
        return len(str(text)) * 6


class _FakeOverlayCanvas:
    def __init__(self) -> None:
        self.ops: list[tuple[str, dict[str, Any]]] = []

    def delete(self, _what: str) -> None:
        self.ops.clear()

    def create_rectangle(self, *args: Any, **kwargs: Any) -> int:
        self.ops.append(("rectangle", {"args": args, **kwargs}))
        return len(self.ops)

    def create_text(self, *args: Any, **kwargs: Any) -> int:
        self.ops.append(("text", {"args": args, **kwargs}))
        return len(self.ops)

    def create_line(self, *args: Any, **kwargs: Any) -> int:
        self.ops.append(("line", {"args": args, **kwargs}))
        return len(self.ops)

    def winfo_rootx(self) -> int:
        return 0

    def winfo_rooty(self) -> int:
        return 0


class _FakeOverlayWin:
    def __init__(self) -> None:
        self.withdrawn = 0

    def winfo_exists(self) -> bool:
        return True

    def winfo_rootx(self) -> int:
        return 0

    def winfo_rooty(self) -> int:
        return 0

    def withdraw(self) -> None:
        self.withdrawn += 1


class _FakeOverlayRoot:
    def __init__(self) -> None:
        self.scheduled: list[Any] = []

    def after_idle(self, callback: Any) -> str:
        self.scheduled.append(callback)
        return f"idle-{len(self.scheduled)}"

    def after_cancel(self, _aid: Any) -> None:
        pass


def _make_fake_inventory_overlay() -> Any:
    from waystone_oracle.overlay import InventoryOverlayWindow

    ov = InventoryOverlayWindow.__new__(InventoryOverlayWindow)
    ov.root = _FakeOverlayRoot()
    ov.marker_size = 34
    ov.markers = {}
    ov.region = None
    ov.show_grid = True
    ov.progress_visited = 0
    ov.progress_total = 0
    ov.unvisited_cells = set()
    ov.visible = True
    ov.win = _FakeOverlayWin()
    ov.canvas = _FakeOverlayCanvas()
    ov.display_currency = "auto"
    ov.divine_to_chaos = 120.0
    ov.exalted_to_chaos = 1.0
    ov._font_cache = {}
    ov._redraw_scheduled = False
    ov._redraw_after_id = None
    ov._idle_timeout_seconds = 0.0
    ov._idle_after_id = None
    ov._last_geometry = None
    ov._get_font = lambda px, weight="bold": _FakeOverlayFont()  # type: ignore[method-assign]
    return ov


def test_inventory_overlay_fake_canvas_update_redraw_clear() -> None:
    ov = _make_fake_inventory_overlay()
    gold = _make_est(PriceTier.GOLD, 0, 0, price=25.0)
    weak = _make_est(PriceTier.BLUE, 0, 0, price=4.0, unverified=True)

    ov.update_markers({"k-gold": (150, 120, gold), "k-weak": (250, 120, weak)})
    assert set(ov.markers) == {"k-gold", "k-weak"}
    # Coalesced: update schedules one after_idle, a second update does not stack.
    assert ov._redraw_scheduled is True
    assert len(ov.root.scheduled) == 1
    ov.upsert_marker("k-third", 350, 120, gold)
    assert len(ov.root.scheduled) == 1
    # Flush the scheduled redraw callback.
    ov.root.scheduled.pop(0)()
    assert ov._redraw_scheduled is False

    ops = ov.canvas.ops
    texts = [opts.get("text") for kind, opts in ops if kind == "text"]
    assert "Inventaire — 3 scannés" in texts
    assert "25c" in texts
    assert "4c?" in texts
    rects = [opts for kind, opts in ops if kind == "rectangle"]
    # Dashed unverified marker uses the tier colour; gold gets a dark halo.
    dashed = [r for r in rects if str(r.get("dash", "")).strip() not in ("", "()")]
    assert len(dashed) == 1
    assert dashed[0]["outline"] == PriceTier.BLUE.color_hex
    assert any(r.get("outline") == "#050912" for r in rects)
    # Marker centered on the captured screen coordinate (canvas origin 0,0).
    marker_rect = [r for r in rects if r.get("outline") == PriceTier.GOLD.color_hex]
    assert marker_rect and tuple(marker_rect[0]["args"]) == (133.0, 103.0, 167.0, 137.0)
    # No default black fill anywhere.
    for rect in rects:
        assert str(rect.get("fill", "")).lower() not in ("#000000", "black")

    # Live estimate update redraws the existing marker with the improved tier.
    ov._redraw_scheduled = False
    live_gold = _make_est(PriceTier.GOLD, 0, 0, price=30.0)
    ov.set_estimates({"k-weak": live_gold, "missing-key": live_gold})
    assert ov.markers["k-weak"]["est"] is live_gold
    assert "missing-key" not in ov.markers
    ov.root.scheduled.pop(0)()
    texts = [opts.get("text") for kind, opts in ov.canvas.ops if kind == "text"]
    assert "30c" in texts
    assert "4c?" not in texts

    # Clear removes all markers and redraws header with zero scanned.
    ov._redraw_scheduled = False
    ov.clear()
    assert ov.markers == {}
    ov.root.scheduled.pop(0)()
    texts = [opts.get("text") for kind, opts in ov.canvas.ops if kind == "text"]
    assert texts == ["Inventaire — 0 scanné"]

    # hide() withdraws without crashing and disables redraws.
    ov.hide()
    assert ov.visible is False
    assert ov.win.withdrawn == 1
    ov.redraw()
    assert ov._redraw_scheduled is False


def test_inventory_overlay_tk_smoke_show_update_clear_hide_destroy() -> None:
    from waystone_oracle.overlay import InventoryOverlayWindow

    root = _make_hidden_root()
    ov = InventoryOverlayWindow(
        root, screen_geometry_provider=lambda: (0, 0, 640, 480)
    )
    try:
        gold = _make_est(PriceTier.GOLD, 0, 0, price=25.0)
        weak = _make_est(PriceTier.GREEN, 0, 0, price=12.0, unverified=True)
        unknown = _make_est(PriceTier.UNKNOWN, 0, 0, price=None)
        ov.update_markers(
            {
                "a": (150, 140, gold),
                "b": (220, 140, weak),
                "c": (290, 140, unknown),
            }
        )
        ov.show()
        root.update()
        assert ov.visible is True
        assert ov.win is not None and ov.win.winfo_exists()
        assert ov.canvas is not None
        items = _canvas_items(ov.canvas)
        texts = [opts.get("text", "") for kind, opts in items if kind == "text"]
        assert "Inventaire — 3 scannés" in texts
        assert "25c" in texts
        assert "12c?" in texts
        assert any(t.startswith("≈") and t.endswith("?") for t in texts)
        # Dashed borders for both unverified/unknown markers.
        dashed = [
            opts
            for kind, opts in items
            if kind == "rectangle" and opts.get("dash", "").strip() not in ("", "()")
        ]
        assert len(dashed) >= 2

        # Updating markers reuses the same toplevel (no window recreation).
        first_win = ov.win
        ov.update_markers({"a": (160, 150, gold)})
        root.update()
        assert ov.win is first_win
        texts = [opts.get("text", "") for kind, opts in _canvas_items(ov.canvas) if kind == "text"]
        assert "Inventaire — 1 scanné" in texts

        # Live estimate refinement.
        ov.set_estimates({"a": _make_est(PriceTier.GOLD, 0, 0, price=40.0)})
        root.update()
        texts = [opts.get("text", "") for kind, opts in _canvas_items(ov.canvas) if kind == "text"]
        assert "40c" in texts

        # Clear keeps the overlay window alive with a zero-scanned header.
        ov.clear()
        root.update()
        texts = [opts.get("text", "") for kind, opts in _canvas_items(ov.canvas) if kind == "text"]
        assert texts == ["Inventaire — 0 scanné"]

        ov.hide()
        root.update()
        assert ov.visible is False
        ov.destroy()
        assert ov.win is None
    finally:
        try:
            ov.destroy()
        except Exception:
            pass
        root.destroy()


# ---------------------------------------------------------------------------
# Inventory region snapping, idle timeout and calibration window
# ---------------------------------------------------------------------------


def _flush_fake_redraw(ov: Any) -> None:
    while ov.root.scheduled:
        callback = ov.root.scheduled.pop(0)
        callback()


def _fake_rects(canvas: _FakeOverlayCanvas) -> list[dict[str, Any]]:
    return [opts for kind, opts in canvas.ops if kind == "rectangle"]


def _fake_texts(canvas: _FakeOverlayCanvas) -> list[str]:
    return [str(opts.get("text", "")) for kind, opts in canvas.ops if kind == "text"]


def _has_rect(
    rects: list[dict[str, Any]],
    expected: tuple[float, float, float, float],
    outline: str | None = None,
) -> dict[str, Any] | None:
    for rect in rects:
        args = rect.get("args", ())
        if len(args) != 4:
            continue
        if tuple(float(v) for v in args) != pytest.approx(expected):
            continue
        if outline is not None and str(rect.get("outline", "")).upper() != outline.upper():
            continue
        return rect
    return None


def test_inventory_region_cell_geometry_and_pill_candidates() -> None:
    from waystone_oracle.overlay import (
        INVENTORY_CELL_MARKER_INSET,
        inventory_cell_rect,
        inventory_marker_cell_geometry,
        inventory_pill_candidates,
        inventory_region_values,
        inventory_total_price_text,
        normalize_inventory_overlay_region,
        parse_inventory_cell_key,
    )

    region = {"x": 100, "y": 200, "width": 480, "height": 240, "cols": 12, "rows": 5}
    assert inventory_region_values(region) == (100, 200, 480, 240, 12, 5)
    assert inventory_cell_rect(region, 3, 2) == pytest.approx((220.0, 296.0, 260.0, 344.0))
    assert inventory_marker_cell_geometry(region, 3, 2) == pytest.approx(
        (
            220.0 + INVENTORY_CELL_MARKER_INSET,
            296.0 + INVENTORY_CELL_MARKER_INSET,
            260.0 - INVENTORY_CELL_MARKER_INSET,
            344.0 - INVENTORY_CELL_MARKER_INSET,
        )
    )
    assert inventory_cell_rect(region, 12, 0) is None
    assert inventory_cell_rect(region, 0, 5) is None
    assert inventory_cell_rect(region, -1, 0) is None
    assert inventory_cell_rect({"x": 0, "y": 0, "width": 0, "height": 10}, 0, 0) is None

    assert parse_inventory_cell_key("cell:3,2") == (3, 2)
    assert parse_inventory_cell_key(" cell: 3 , 2 ") == (3, 2)
    for bad in (
        "ws:abc",
        "cell:3",
        "cell:3,2,1",
        "cell:-1,2",
        "cell:a,b",
        "",
        None,
    ):
        assert parse_inventory_cell_key(bad) is None

    norm = normalize_inventory_overlay_region(region)
    assert inventory_region_values(norm) == (100, 200, 480, 240, 12, 5)
    custom = SimpleNamespace(x=10, y=20, width=120, height=50, cols=4, rows=2)
    assert inventory_cell_rect(custom, 1, 1) == pytest.approx((40.0, 45.0, 70.0, 70.0))
    assert inventory_region_values(normalize_inventory_overlay_region(custom)) == (
        10, 20, 120, 50, 4, 2
    )
    assert normalize_inventory_overlay_region({"x": 0, "y": 0, "width": 0, "height": 5}) is None
    assert normalize_inventory_overlay_region(None) is None
    assert normalize_inventory_overlay_region({}) is None

    assert inventory_pill_candidates(40.0) == (12, 11, 10, 9, 8, 7, 6)
    assert inventory_pill_candidates(9.0) == (6,)
    assert inventory_pill_candidates(5.0) == ()
    assert inventory_pill_candidates(float("nan")) == ()

    gold = _make_est(PriceTier.GOLD, 0, 0, price=25.0)
    blue = _make_est(PriceTier.BLUE, 0, 0, price=4.0)
    assert inventory_total_price_text([gold, blue]) == "≈29c"
    assert inventory_total_price_text([]) == ""
    assert inventory_total_price_text([_make_est(PriceTier.BLUE, 0, 0, price=None)]) == ""
    divine = _make_est(PriceTier.GOLD, 0, 0, price=1.0, currency="divine")
    assert inventory_total_price_text([divine], "chaos", 100.0, 1.0) == "≈100c"


def test_inventory_overlay_cell_aligned_markers_region_change_and_fallback() -> None:
    ov = _make_fake_inventory_overlay()
    region = {"x": 100, "y": 200, "width": 480, "height": 240, "cols": 12, "rows": 5}
    ov.set_region(region)
    assert ov.region is not None
    gold = _make_est(PriceTier.GOLD, 0, 0, price=25.0)
    weak_green = _make_est(PriceTier.GREEN, 0, 0, price=12.0, unverified=True)
    blue = _make_est(PriceTier.BLUE, 0, 0, price=4.0)
    gray = _make_est(PriceTier.GRAY, 0, 0, price=0.5)
    unknown = _make_est(PriceTier.UNKNOWN, 0, 0, price=None)
    legacy_gold = _make_est(PriceTier.GOLD, 0, 0, price=40.0)
    ov.update_markers(
        {
            # Cell keys ignore the captured cursor point when a region is set.
            "cell:3,2": (150, 150, gold),
            "cell:4,2": (0, 0, weak_green),
            "cell:5,2": (0, 0, blue),
            "cell:6,2": (0, 0, gray),
            "cell:7,2": (0, 0, unknown),
            # Non-cell key keeps the legacy screen-coordinate fallback.
            "legacy-key": (150, 130, legacy_gold),
        }
    )
    _flush_fake_redraw(ov)

    ops = ov.canvas.ops
    rects = _fake_rects(ov.canvas)
    # Faint calibrated grid (outline + 11 vertical + 4 horizontal lines).
    lines = [opts for kind, opts in ops if kind == "line"]
    assert len(lines) == (12 - 1) + (5 - 1)
    assert any(
        str(r.get("outline", "")).upper() == "#334155" for r in rects
    )

    expected_gold = (222.5, 298.5, 257.5, 341.5)
    gold_rect = _has_rect(rects, expected_gold, PriceTier.GOLD.color_hex)
    assert gold_rect is not None
    outlines = {str(r.get("outline", "")).upper() for r in rects}
    for tier in (
        PriceTier.GOLD,
        PriceTier.GREEN,
        PriceTier.BLUE,
        PriceTier.GRAY,
        PriceTier.UNKNOWN,
    ):
        assert tier.color_hex.upper() in outlines

    # Unverified / unknown borders are dashed; reliable borders are solid.
    weak_rect = _has_rect(rects, (262.5, 298.5, 297.5, 341.5), PriceTier.GREEN.color_hex)
    assert weak_rect is not None
    assert str(weak_rect.get("dash", "")).strip() not in ("", "()")
    unknown_rect = _has_rect(rects, (382.5, 298.5, 417.5, 341.5), PriceTier.UNKNOWN.color_hex)
    assert unknown_rect is not None
    assert str(unknown_rect.get("dash", "")).strip() not in ("", "()")
    blue_rect = _has_rect(rects, (302.5, 298.5, 337.5, 341.5), PriceTier.BLUE.color_hex)
    assert blue_rect is not None
    assert str(blue_rect.get("dash", "")).strip() in ("", "()")
    assert _has_rect(rects, (222.5, 298.5, 257.5, 341.5), PriceTier.BLUE.color_hex) is None

    # Gold price pill is strictly inside its cell rectangle.
    cell = (220.0, 296.0, 260.0, 344.0)
    pills = [
        r for r in rects if str(r.get("fill", "")).upper() == "#0B1220"
    ]
    assert pills
    gold_pills = [
        r
        for r in pills
        if str(r.get("outline", "")).upper() == PriceTier.GOLD.color_hex.upper()
    ]
    assert gold_pills
    gold_pills_in_cell = []
    for pill in gold_pills:
        x0, y0, x1, y1 = (float(v) for v in pill["args"])
        if x0 >= cell[0] and y0 >= cell[1] and x1 <= cell[2] and y1 <= cell[3]:
            gold_pills_in_cell.append(pill)
    assert len(gold_pills_in_cell) == 1

    texts = _fake_texts(ov.canvas)
    assert "Inventaire — 6 scannés" in texts
    assert "25c" in texts
    assert any(t.startswith("Total ") for t in texts)

    # Legacy key + region: centered on x,y with legacy marker size (34).
    legacy_rect = _has_rect(rects, (133.0, 113.0, 167.0, 147.0), PriceTier.GOLD.color_hex)
    assert legacy_rect is not None

    # Region change redraws cell-snapped markers on the new grid.
    new_region = {"x": 0, "y": 0, "width": 240, "height": 120, "cols": 12, "rows": 5}
    ov.set_region(new_region)
    _flush_fake_redraw(ov)
    new_rects = _fake_rects(ov.canvas)
    # Cell 3,2 is 20x24 px at (60,48); inset 2.5 -> (62.5,50.5,77.5,69.5).
    assert _has_rect(new_rects, (62.5, 50.5, 77.5, 69.5), PriceTier.GOLD.color_hex)
    assert _has_rect(new_rects, (133.0, 113.0, 167.0, 147.0), PriceTier.GOLD.color_hex)

    # Removing the region falls back to x,y even for cell keys.
    ov.set_region(None)
    assert ov.region is None
    _flush_fake_redraw(ov)
    fallback_rects = _fake_rects(ov.canvas)
    assert _has_rect(fallback_rects, (133.0, 133.0, 167.0, 167.0), PriceTier.GOLD.color_hex)
    assert not [opts for kind, opts in ov.canvas.ops if kind == "line"]

    # set_grid_visible(False) hides only the faint grid while keeping markers.
    ov.set_region(region)
    _flush_fake_redraw(ov)
    assert [opts for kind, opts in ov.canvas.ops if kind == "line"]
    ov.set_grid_visible(False)
    _flush_fake_redraw(ov)
    assert not [opts for kind, opts in ov.canvas.ops if kind == "line"]
    assert _has_rect(_fake_rects(ov.canvas), expected_gold, PriceTier.GOLD.color_hex)


def test_inventory_overlay_tiny_cell_hides_text_instead_of_overflowing() -> None:
    ov = _make_fake_inventory_overlay()
    # 10x12 px cells: the inset marker is 5x7, too small for any pill text.
    ov.set_region({"x": 0, "y": 0, "width": 120, "height": 60, "cols": 12, "rows": 5})
    gold = _make_est(PriceTier.GOLD, 0, 0, price=25.0)
    ov.update_markers({"cell:1,1": (0, 0, gold)})
    _flush_fake_redraw(ov)

    rects = _fake_rects(ov.canvas)
    assert _has_rect(rects, (12.5, 14.5, 17.5, 21.5), PriceTier.GOLD.color_hex)
    assert not [
        r
        for r in rects
        if str(r.get("fill", "")).upper() == "#0B1220"
        and str(r.get("outline", "")).upper() == PriceTier.GOLD.color_hex.upper()
    ]
    texts = _fake_texts(ov.canvas)
    assert "25c" not in texts
    assert "Inventaire — 1 scanné" in texts


class _IdleFakeRoot(_FakeOverlayRoot):
    def __init__(self) -> None:
        super().__init__()
        self.timers: dict[str, tuple[int, Any]] = {}
        self.cancelled: list[Any] = []
        self._timer_seq = 0

    def after(self, ms: int, callback: Any) -> str:
        self._timer_seq += 1
        aid = f"timer-{self._timer_seq}"
        self.timers[aid] = (int(ms), callback)
        return aid

    def after_cancel(self, aid: Any) -> None:
        self.cancelled.append(aid)
        self.timers.pop(str(aid), None)


def test_inventory_overlay_idle_timeout_and_header_total() -> None:
    ov = _make_fake_inventory_overlay()
    idle_root = _IdleFakeRoot()
    ov.root = idle_root  # type: ignore[assignment]
    gold = _make_est(PriceTier.GOLD, 0, 0, price=25.0)
    green = _make_est(PriceTier.GREEN, 0, 0, price=12.0)
    ov.update_markers({"k1": (150, 120, gold), "k2": (250, 120, green)})
    _flush_fake_redraw(ov)

    texts = _fake_texts(ov.canvas)
    assert "Inventaire — 2 scannés" in texts
    assert any(t.startswith("Total ") and "37" in t for t in texts)
    assert ov.is_visible() is True

    # Enabling idle timeout schedules one timer; scan activity resets it.
    ov.set_idle_timeout(1.5)
    assert ov._idle_timeout_seconds == 1.5
    assert len(idle_root.timers) == 1
    first_aid, (first_ms, _cb) = next(iter(idle_root.timers.items()))
    assert first_ms == 1500
    ov.upsert_marker("k3", 350, 120, gold)
    assert first_aid in idle_root.cancelled
    assert len(idle_root.timers) == 1
    assert first_aid not in idle_root.timers

    # Firing the timer hides the overlay idempotently.
    fired_aid, (_ms, callback) = next(iter(idle_root.timers.items()))
    idle_root.timers.pop(fired_aid)
    callback()
    assert ov.visible is False
    assert ov.is_visible() is False
    assert ov.win.withdrawn == 1
    assert ov._idle_after_id is None
    ov.hide()
    assert ov.win.withdrawn == 1

    # Disabled/invalid timeouts are safe and schedule nothing while hidden.
    ov.set_idle_timeout(0)
    assert ov._idle_timeout_seconds == 0.0
    ov.set_idle_timeout("bad")  # type: ignore[arg-type]
    assert ov._idle_timeout_seconds == 0.0
    ov.set_idle_timeout(float("nan"))
    assert ov._idle_timeout_seconds == 0.0
    ov.set_idle_timeout(-5)
    assert ov._idle_timeout_seconds == 0.0
    ov.upsert_marker("k4", 400, 120, gold)
    assert idle_root.timers == {}


def test_inventory_overlay_click_through_and_idempotent_show_hide_clear(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from waystone_oracle.overlay import InventoryOverlayWindow

    root = _make_hidden_root()
    click_calls: list[Any] = []
    monkeypatch.setattr(
        overlay_mod, "apply_click_through", lambda win: click_calls.append(win)
    )
    ov = InventoryOverlayWindow(
        root, screen_geometry_provider=lambda: (0, 0, 640, 480)
    )
    try:
        gold = _make_est(PriceTier.GOLD, 0, 0, price=25.0)
        ov.set_region(
            {"x": 20, "y": 30, "width": 240, "height": 120, "cols": 12, "rows": 5}
        )
        ov.update_markers({"cell:2,1": (100, 100, gold)})
        ov.show()
        root.update()
        assert ov.visible is True
        assert ov.is_visible() is True
        assert click_calls
        assert all(call is ov.win for call in click_calls)

        first_win = ov.win
        ov.show()  # idempotent
        root.update()
        assert ov.win is first_win
        assert ov.visible is True

        ov.hide()
        ov.hide()  # idempotent
        root.update()
        assert ov.visible is False
        assert ov.is_visible() is False
        ov.show()
        root.update()
        assert ov.win is first_win and ov.visible is True

        ov.clear()
        ov.clear()  # idempotent
        root.update()
        assert ov.markers == {}
        texts = [
            opts.get("text", "")
            for kind, opts in _canvas_items(ov.canvas)
            if kind == "text"
        ]
        assert texts == ["Inventaire — 0 scanné"]
    finally:
        ov.destroy()
        root.destroy()


def test_inventory_calibration_pure_helpers_clamp_and_keyboard() -> None:
    from waystone_oracle.overlay import (
        clamp_inventory_calibration_geometry,
        inventory_calibration_key_geometry,
        inventory_calibration_min_size,
        inventory_calibration_save_payload,
    )

    assert inventory_calibration_min_size(12, 5) == (12 * 16, 5 * 16)
    assert inventory_calibration_min_size(10, 4, 20) == (200, 80)
    payload = inventory_calibration_save_payload(10, 20, 300, 400, 12, 5)
    assert payload == {
        "x": 10,
        "y": 20,
        "width": 300,
        "height": 400,
        "cols": 12,
        "rows": 5,
    }
    assert set(payload) == {"x", "y", "width", "height", "cols", "rows"}

    assert clamp_inventory_calibration_geometry(0, 0, 10, 10, 12, 5) == (
        0, 0, 192, 80
    )
    assert clamp_inventory_calibration_geometry(
        990, 790, 10, 10, 12, 5, (0, 0, 1000, 800)
    ) == (808, 720, 192, 80)
    assert clamp_inventory_calibration_geometry(
        -50, -50, 300, 200, 12, 5, (0, 0, 1000, 800)
    ) == (0, 0, 300, 200)
    huge = clamp_inventory_calibration_geometry(
        0, 0, 5000, 5000, 12, 5, (0, 0, 1000, 800)
    )
    assert huge == (0, 0, 1000, 800)

    bounds = (0, 0, 1000, 800)
    assert inventory_calibration_key_geometry(
        100, 100, 300, 200, "Left", screen_bounds=bounds
    ) == (99, 100, 300, 200)
    assert inventory_calibration_key_geometry(
        100, 100, 300, 200, "Right", screen_bounds=bounds
    ) == (101, 100, 300, 200)
    assert inventory_calibration_key_geometry(
        100, 100, 300, 200, "Up", screen_bounds=bounds
    ) == (100, 99, 300, 200)
    assert inventory_calibration_key_geometry(
        100, 100, 300, 200, "Down", screen_bounds=bounds
    ) == (100, 101, 300, 200)
    assert inventory_calibration_key_geometry(
        100, 100, 300, 200, "Left", shift=True, screen_bounds=bounds
    ) == (90, 100, 300, 200)
    assert inventory_calibration_key_geometry(
        0, 0, 192, 80, "Left", screen_bounds=bounds
    ) == (0, 0, 192, 80)
    assert inventory_calibration_key_geometry(
        100, 100, 300, 200, "Escape", screen_bounds=bounds
    ) == (100, 100, 300, 200)


def test_inventory_calibration_window_canvas_save_and_payload() -> None:
    root = _make_hidden_root()
    saved: list[dict[str, Any]] = []
    from waystone_oracle.overlay import InventoryCalibrationWindow

    cal = InventoryCalibrationWindow(
        root,
        {"x": 40, "y": 80, "width": 300, "height": 300},
        on_save=saved.append,
        cols=12,
        rows=5,
    )
    win = cal.win
    try:
        assert cal.cols == 12 and cal.rows == 5
        assert int(cal.canvas.cget("highlightthickness")) == 0
        assert int(cal.canvas.cget("bd")) == 0
        win.update()
        cal._draw_grid()
        items = cal.canvas.find_all()
        rects = [item for item in items if cal.canvas.type(item) == "rectangle"]
        amber = [
            item
            for item in rects
            if str(cal.canvas.itemcget(item, "outline")).upper() == "#F59E0B"
            and str(cal.canvas.itemcget(item, "fill")) == ""
        ]
        assert len(amber) == 1
        lines = [item for item in items if cal.canvas.type(item) == "line"]
        assert len(lines) == (12 - 1) + (5 - 1)
        # Bottom-right resize handle is visible.
        assert len(rects) >= 2
        texts = _widget_texts(win)
        assert "Enregistrer" in texts and "Annuler" in texts

        cal._save()
        assert len(saved) == 1
        cfg = saved[0]
        assert set(cfg) == {"x", "y", "width", "height", "cols", "rows"}
        assert cfg == {
            "x": 40,
            "y": 80,
            "width": 300,
            "height": 300,
            "cols": 12,
            "rows": 5,
        }
        assert not win.winfo_exists()
        cal._save()  # already closed: no duplicate save
        assert len(saved) == 1
    finally:
        try:
            if win.winfo_exists():
                win.destroy()
        except Exception:
            pass
        root.destroy()


def test_inventory_calibration_window_clamp_drag_nudge_cancel_and_default() -> None:
    root = _make_hidden_root()
    from waystone_oracle.overlay import InventoryCalibrationWindow

    try:
        saved: list[dict[str, Any]] = []
        cal = InventoryCalibrationWindow(
            root,
            {"x": 0, "y": 0, "width": 20, "height": 10},
            on_save=saved.append,
            cols=10,
            rows=4,
        )
        win = cal.win
        try:
            assert cal.cols == 10 and cal.rows == 4
            # Tiny configured size clamps to cols*16 x rows*16.
            assert (cal.width, cal.height) == (160, 64)

            # Keyboard arrows nudge 1 px, Shift nudges 10 px.
            start_x, start_y = cal.x, cal.y
            cal._on_key_press(SimpleNamespace(keysym="Right", state=0))
            assert cal.x == start_x + 1
            cal._on_key_press(SimpleNamespace(keysym="Down", state=0x0001))
            assert cal.y == start_y + 10

            # Drag inside rectangle moves it.
            base_x, base_y = cal.x, cal.y
            local_x = base_x - cal._screen_x + 20
            local_y = base_y - cal._screen_y + 20
            cal._on_press(SimpleNamespace(x=local_x, y=local_y))
            cal._on_drag(SimpleNamespace(x=local_x + 5, y=local_y + 7))
            cal._on_release(SimpleNamespace())
            assert (cal.x, cal.y) == (base_x + 5, base_y + 7)

            # Drag bottom-right handle resizes.
            old_w, old_h = cal.width, cal.height
            right_local = cal.x - cal._screen_x + cal.width - 2
            bottom_local = cal.y - cal._screen_y + cal.height - 2
            cal._on_press(SimpleNamespace(x=right_local, y=bottom_local))
            cal._on_drag(SimpleNamespace(x=right_local + 22, y=bottom_local + 12))
            cal._on_release(SimpleNamespace())
            assert cal.width == old_w + 20
            assert cal.height == old_h + 10

            # Cancel destroys without invoking on_save.
            cal._cancel()
            assert saved == []
            assert not win.winfo_exists()
            cal._cancel()  # idempotent
        finally:
            if cal._window_alive():
                cal.destroy()

        # Default region is centered and sized 12*48 x 5*48.
        saved2: list[dict[str, Any]] = []
        cal2 = InventoryCalibrationWindow(root, None, on_save=saved2.append)
        try:
            assert (cal2.cols, cal2.rows) == (12, 5)
            sx, sy, sw, sh = cal2._screen_bounds()
            assert cal2.width == min(12 * 48, max(12 * 16, sw))
            assert cal2.height == min(5 * 48, max(5 * 16, sh))
            assert cal2.x >= sx and cal2.y >= sy
            assert cal2.x <= sx + max(0, sw - cal2.width)
            assert cal2.y <= sy + max(0, sh - cal2.height)
            cal2._on_key_press(SimpleNamespace(keysym="Return", state=0))
            assert len(saved2) == 1
            assert saved2[0]["cols"] == 12 and saved2[0]["rows"] == 5
            assert not cal2.win.winfo_exists()
        finally:
            if cal2._window_alive():
                cal2.destroy()
    finally:
        root.destroy()

# ---------------------------------------------------------------------------
# Draggable Ctrl+C toast position (helpers, drag handling, persistence)
# ---------------------------------------------------------------------------


def test_toast_position_helpers_clamp_drag_and_config_parsing() -> None:
    from waystone_oracle.overlay import (
        clamp_toast_position,
        compute_drag_position,
        toast_position_from_config,
    )

    # Fully visible positions are unchanged.
    assert clamp_toast_position(100, 200, 400, 300, 1920, 1080) == (100, 200)
    # Negative / off-screen positions are clamped inside the screen.
    assert clamp_toast_position(-50, -20, 400, 300, 1920, 1080) == (0, 0)
    assert clamp_toast_position(5000, 5000, 400, 300, 1920, 1080) == (1520, 780)
    # Oversized toast pins to the top-left without negative coordinates.
    assert clamp_toast_position(50, 50, 3000, 2000, 1920, 1080) == (0, 0)
    # Invalid coordinates never crash.
    assert clamp_toast_position("bad", None, 400, 300, 1920, 1080) == (0, 0)  # type: ignore[arg-type]

    # Drag delta applies to the window start position, then clamps.
    assert compute_drag_position(
        (100, 100), (500, 500), (600, 450), 300, 200, 1920, 1080
    ) == (200, 50)
    assert compute_drag_position(
        (100, 100), (500, 500), (5000, 5000), 300, 200, 1920, 1080
    ) == (1620, 880)
    assert compute_drag_position(
        (100, 100), (500, 500), (-100, -100), 300, 200, 1920, 1080
    ) == (0, 0)

    # Config parsing: only both ints (never bool/string/partial) are accepted.
    assert toast_position_from_config({"toast_position": {"x": 120, "y": 240}}) == (120, 240)
    assert toast_position_from_config({"toast_position": {"x": -10, "y": 0}}) == (-10, 0)
    assert toast_position_from_config({"toast_position": {"x": None, "y": None}}) is None
    assert toast_position_from_config({"toast_position": {"x": "10", "y": 20}}) is None
    assert toast_position_from_config({"toast_position": {"x": True, "y": 20}}) is None
    assert toast_position_from_config({"toast_position": {"x": 10}}) is None
    assert toast_position_from_config({"toast_position": "bad"}) is None
    assert toast_position_from_config({"toast_position": [10, 20]}) is None
    assert toast_position_from_config({}) is None
    assert toast_position_from_config(None) is None
    assert toast_position_from_config({"x": 5, "y": 6}) == (5, 6)


def _fake_event(widget: Any, x_root: int | None = None, y_root: int | None = None) -> Any:
    return SimpleNamespace(widget=widget, x_root=x_root, y_root=y_root)


def test_clipboard_toast_drag_clamp_callbacks_and_persistence() -> None:
    root = _make_hidden_root()
    moved: list[tuple[int, int]] = []
    resets: list[int] = []
    toast = ClipboardToastWindow(
        root,
        position=(50, 60),
        on_position_change=lambda x, y: moved.append((x, y)),
        on_position_reset=lambda: resets.append(1),
    )
    try:
        item = _make_item(1, 1, tier=15)
        toast.show_loading(item, duration_ms=20000)
        root.update_idletasks()
        win = toast.win
        assert win is not None
        ww, hh, x, y = _parse_geometry(win)
        assert (x, y) == (50, 60)
        sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()

        # Start drag on a non-button widget, move, and release once.
        toast._on_drag_start(_fake_event(toast._body, 500, 500))
        assert toast._drag_state is not None
        toast._on_drag_motion(_fake_event(toast._body, 560, 540))
        assert moved == []  # saved only on release
        _, _, nx, ny = _parse_geometry(win)
        assert (nx, ny) == (110, 100)
        toast._on_drag_end(_fake_event(toast._body, 560, 540))
        assert moved == [(110, 100)]
        assert toast.position == (110, 100)

        # New modes reuse the custom position (loading -> estimate -> error).
        est = _make_est(PriceTier.BLUE, 0, 0, price=5.0)
        toast.show_estimate(est, duration_ms=10000)
        root.update_idletasks()
        _, _, ex, ey = _parse_geometry(win)
        assert (ex, ey) == (110, 100)
        toast.show_error("boom")
        root.update_idletasks()
        _, _, erx, ery = _parse_geometry(win)
        assert (erx, ery) == (110, 100)

        # Notice mode (Discord deal) reuses the custom position as well.
        toast.show_notice(
            "Deal Discord T15",
            ["20 maps / 1 divine", "60 maps = 3 divine"],
            url="https://discord.com/channels/1/2",
        )
        root.update_idletasks()
        assert toast.current_mode == "notice"
        _, _, nrx, nry = _parse_geometry(win)
        assert (nrx, nry) == (110, 100)

        # A click without motion does nothing and fires no callback.
        before = list(moved)
        toast._on_drag_start(_fake_event(toast._body, 300, 300))
        toast._on_drag_end(_fake_event(toast._body, 300, 300))
        assert moved == before
        _, _, cx, cy = _parse_geometry(win)
        assert (cx, cy) == (110, 100)

        # Drag beyond the screen edge clamps the whole toast on-screen.
        toast._on_drag_start(_fake_event(toast._body, 300, 300))
        toast._on_drag_motion(_fake_event(toast._body, 99999, 99999))
        toast._on_drag_end(_fake_event(toast._body, 99999, 99999))
        _, _, tx, ty = _parse_geometry(win)
        ww, hh, _, _ = _parse_geometry(win)
        assert tx + ww <= sw and ty + hh <= sh
        assert (tx, ty) == (max(0, sw - ww), max(0, sh - hh))
        assert moved[-1] == (tx, ty)

        # Buttons (close / trade link) are never bound to drag handlers.
        buttons = [w for w in _all_widgets(win) if isinstance(w, tk.Button)]
        assert buttons
        for btn in buttons:
            assert btn.bind("<ButtonPress-1>") == ""
        toast._drag_state = None
        toast._on_drag_start(_fake_event(buttons[0], 300, 300))
        assert toast._drag_state is None

        # Double-click on non-button area resets to bottom-right and callbacks.
        toast._on_double_click(_fake_event(toast._body, 300, 300))
        assert toast.position is None
        assert len(resets) == 1
        ww2, hh2, dx, dy = _parse_geometry(win)
        assert dx + ww2 == sw - 24
        assert dy + hh2 == sh - 64

        # Subsequent toast stays bottom-right (recomputed for its own size) after reset.
        toast.show_loading(item)
        root.update_idletasks()
        bww, bhh, bx, by = _parse_geometry(win)
        assert bx + bww == sw - 24
        assert by + bhh == sh - 64

        # Oversized/off-screen initial position clamps on show.
        toast2 = ClipboardToastWindow(root, position=(sw + 500, sh + 500))
        try:
            toast2.show_loading(item)
            root.update_idletasks()
            assert toast2.win is not None
            tw, th, tx2, ty2 = _parse_geometry(toast2.win)
            assert tx2 + tw <= sw and ty2 + th <= sh
            assert (tx2, ty2) == (max(0, sw - tw), max(0, sh - th))
        finally:
            toast2.destroy()

        # Destroying/hiding mid-drag never raises.
        toast._on_drag_start(_fake_event(toast._body, 100, 100))
        toast.hide()
        assert toast._drag_state is None
        toast._on_drag_motion(_fake_event(toast._body, 200, 200))
        toast._on_drag_end(_fake_event(toast._body, 200, 200))
        assert toast._after_id is None
    finally:
        toast.destroy()
        root.destroy()


# ---------------------------------------------------------------------------
# Wave 1-2 presentation: confidence styles, sweep progress and toast details
# ---------------------------------------------------------------------------


def test_inventory_marker_style_three_confidence_levels_and_legacy_fallback() -> None:
    from waystone_oracle.overlay import (
        CONFIDENCE_CHECK,
        CONFIDENCE_LOW,
        CONFIDENCE_RELIABLE,
        inventory_marker_style,
    )

    def _with_level(level: str, *, tier: PriceTier = PriceTier.GREEN, price: float = 15.0,
                    unverified: bool = False) -> PriceEstimate:
        est = _make_est(tier, 0, 0, price=price, unverified=unverified)
        setattr(est, "confidence_level", level)
        return est

    reliable = inventory_marker_style(_with_level(CONFIDENCE_RELIABLE))
    assert reliable["confidence"] == "Fiable"
    assert reliable["line_style"] == "solid"
    assert reliable["dash"] is None
    assert reliable["dashed"] is False
    assert reliable["low_confidence"] is False
    assert reliable["price_text"] == "15c"

    check = inventory_marker_style(_with_level(CONFIDENCE_CHECK))
    assert check["confidence"] == "À confirmer"
    assert check["line_style"] == "short_dash"
    assert check["dash"] == (4, 2)
    assert check["dashed"] is True
    assert check["low_confidence"] is False
    assert check["price_text"].endswith("?")

    low = inventory_marker_style(
        _with_level(CONFIDENCE_LOW, tier=PriceTier.BLUE, price=4.0, unverified=True)
    )
    assert low["confidence"] == "Peu fiable"
    assert low["line_style"] == "long_dash"
    assert low["dash"] == (2, 3)
    assert low["dashed"] is True
    assert low["low_confidence"] is True
    assert low["dash"] != check["dash"]
    assert low["price_text"] == "4c?"

    # Legacy estimate objects without confidence fields keep the unverified
    # fallback, and a bare confidence_label is honored when present.
    def _legacy_obj(**extra: Any) -> Any:
        base = dict(
            price_tier=PriceTier.BLUE,
            currency="chaos",
            market_price=4.0,
            quick_sell=4.0,
            lower_bound_c=None,
            upper_bound_c=None,
            unverified=False,
            price_bound="",
            display_price=lambda *_a, **_k: "4c",
        )
        base.update(extra)
        return SimpleNamespace(**base)

    legacy_ok = inventory_marker_style(_legacy_obj())
    assert legacy_ok["confidence"] == "Fiable"
    assert legacy_ok["dashed"] is False
    legacy_low = inventory_marker_style(
        _legacy_obj(unverified=True, display_price=lambda *_a, **_k: "4c?")
    )
    assert legacy_low["confidence"] == "Peu fiable"
    assert legacy_low["dash"] == (2, 3)
    legacy_label = inventory_marker_style(
        _legacy_obj(confidence_label="À confirmer")
    )
    assert legacy_label["confidence"] == "À confirmer"
    assert legacy_label["dash"] == (4, 2)


def test_inventory_overlay_draws_confidence_dash_styles() -> None:
    ov = _make_fake_inventory_overlay()
    region = {"x": 100, "y": 200, "width": 480, "height": 240, "cols": 12, "rows": 5}
    ov.set_region(region)
    fiable = _make_est(PriceTier.GREEN, 0, 0, price=12.0)
    setattr(fiable, "confidence_level", "Fiable")
    check = _make_est(PriceTier.GREEN, 0, 0, price=12.0)
    setattr(check, "confidence_level", "À confirmer")
    low = _make_est(PriceTier.GREEN, 0, 0, price=12.0)
    setattr(low, "confidence_level", "Peu fiable")
    ov.update_markers(
        {
            "cell:0,0": (0, 0, fiable),
            "cell:1,0": (0, 0, check),
            "cell:2,0": (0, 0, low),
        }
    )
    _flush_fake_redraw(ov)

    rects = _fake_rects(ov.canvas)
    green = PriceTier.GREEN.color_hex
    r_fiable = _has_rect(rects, (102.5, 202.5, 137.5, 245.5), green)
    r_check = _has_rect(rects, (142.5, 202.5, 177.5, 245.5), green)
    r_low = _has_rect(rects, (182.5, 202.5, 217.5, 245.5), green)
    assert r_fiable is not None and r_check is not None and r_low is not None
    assert str(r_fiable.get("dash", "")).strip() in ("", "()")
    assert r_check.get("dash") == (4, 2)
    assert r_low.get("dash") == (2, 3)


def test_inventory_overlay_header_progress_and_clear_resets() -> None:
    from waystone_oracle.overlay import inventory_header_text

    assert inventory_header_text(0, 3, 60) == "Inventaire — 0 scanné · 3/60"
    assert inventory_header_text(2, 3, 0) == "Inventaire — 2 scannés"
    assert inventory_header_text(2, 3, -5) == "Inventaire — 2 scannés"

    ov = _make_fake_inventory_overlay()
    gold = _make_est(PriceTier.GOLD, 0, 0, price=25.0)
    ov.update_markers({"k": (150, 150, gold)})
    _flush_fake_redraw(ov)
    texts = _fake_texts(ov.canvas)
    assert "Inventaire — 1 scanné" in texts

    ov.set_progress(7, 60)
    assert (ov.progress_visited, ov.progress_total) == (7, 60)
    _flush_fake_redraw(ov)
    texts = _fake_texts(ov.canvas)
    assert "Inventaire — 1 scanné · 7/60" in texts
    assert "25c" in texts

    # total <= 0 hides the progress suffix entirely.
    ov.set_progress(7, 0)
    assert (ov.progress_visited, ov.progress_total) == (0, 0)
    _flush_fake_redraw(ov)
    texts = _fake_texts(ov.canvas)
    assert "Inventaire — 1 scanné" in texts
    assert not any("/" in text for text in texts)

    ov.set_progress("bad", "bad")  # type: ignore[arg-type]
    assert (ov.progress_visited, ov.progress_total) == (0, 0)

    # clear() resets progress along with markers.
    ov.set_progress(7, 60)
    ov.clear()
    assert (ov.progress_visited, ov.progress_total) == (0, 0)
    _flush_fake_redraw(ov)
    assert "Inventaire — 0 scanné" in _fake_texts(ov.canvas)
    assert not any("7/60" in text for text in _fake_texts(ov.canvas))


def test_inventory_overlay_unvisited_cells_draw_and_clear() -> None:
    from waystone_oracle.overlay import (
        INVENTORY_UNVISITED_COLOR,
        INVENTORY_UNVISITED_DASH,
    )

    ov = _make_fake_inventory_overlay()
    region = {"x": 100, "y": 200, "width": 480, "height": 240, "cols": 12, "rows": 5}
    ov.set_region(region)
    ov.set_unvisited_cells([(2, 1), (3, 4)])
    _flush_fake_redraw(ov)

    rects = _fake_rects(ov.canvas)
    unvisited = [
        r for r in rects
        if str(r.get("outline", "")).upper() == INVENTORY_UNVISITED_COLOR.upper()
    ]
    assert len(unvisited) == 2
    for rect in unvisited:
        assert rect.get("dash") == INVENTORY_UNVISITED_DASH
        assert str(rect.get("fill", "")) == ""
    # Cell (2,1) is at (180,248)-(220,296), inset 1.5 on each side.
    assert _has_rect(rects, (181.5, 249.5, 218.5, 294.5), INVENTORY_UNVISITED_COLOR)

    # Invalid cells are ignored; None clears the faint outlines.
    ov.set_unvisited_cells([(-1, 0), "nope", (1,), (0, 0)])  # type: ignore[list-item]
    _flush_fake_redraw(ov)
    assert ov.unvisited_cells == {(0, 0)}
    ov.set_unvisited_cells(None)
    _flush_fake_redraw(ov)
    assert ov.unvisited_cells == set()
    assert not [
        r for r in _fake_rects(ov.canvas)
        if str(r.get("outline", "")).upper() == INVENTORY_UNVISITED_COLOR.upper()
    ]

    # Without a calibrated region no cell outlines are drawn.
    ov.set_region(None)
    ov.set_unvisited_cells([(0, 0)])
    _flush_fake_redraw(ov)
    assert not [
        r for r in _fake_rects(ov.canvas)
        if str(r.get("outline", "")).upper() == INVENTORY_UNVISITED_COLOR.upper()
    ]

    # clear() resets unvisited outlines as well.
    ov.set_region(region)
    ov.update_markers({"k": (150, 150, _make_est(PriceTier.GOLD, 0, 0, price=25.0))})
    ov.set_unvisited_cells([(0, 0)])
    ov.set_progress(2, 60)
    _flush_fake_redraw(ov)
    assert any(
        r.get("dash") == INVENTORY_UNVISITED_DASH for r in _fake_rects(ov.canvas)
    )
    ov.clear()
    _flush_fake_redraw(ov)
    assert ov.unvisited_cells == set()
    assert not [
        r for r in _fake_rects(ov.canvas)
        if str(r.get("outline", "")).upper() == INVENTORY_UNVISITED_COLOR.upper()
    ]


def test_clipboard_toast_confidence_range_and_explanation_bullets() -> None:
    root = _make_hidden_root()
    toast = ClipboardToastWindow(root)
    try:
        # Fiable: green-ish confidence line, range, first 2 explanation bullets.
        reliable = _make_est(PriceTier.GOLD, 0, 0, price=15.0)
        setattr(reliable, "confidence_level", "Fiable")
        setattr(reliable, "price_range_low_c", 11.0)
        setattr(reliable, "price_range_high_c", 19.0)
        setattr(
            reliable,
            "explanation",
            [
                "8 vendeurs proches",
                "Prix 15c · fourchette 11–19c",
                "Troisième ligne ignorée",
            ],
        )
        toast.show_estimate(reliable, duration_ms=10000)
        root.update_idletasks()
        assert toast.win is not None
        win = toast.win
        texts = _widget_texts(win)
        joined = "\n".join(texts)
        assert "Confiance : Fiable" in joined
        assert "Peu fiable" not in joined
        assert "À confirmer" not in joined
        assert "Fourchette : 11–19c" in joined
        bullets = [t for t in texts if t.startswith("• ")]
        assert bullets == ["• 8 vendeurs proches", "• Prix 15c · fourchette 11–19c"]
        assert "Troisième ligne ignorée" not in joined
        assert "Vente rapide" in joined and "Marché" in joined
        conf_labels = [
            w for w in _all_widgets(win)
            if isinstance(w, tk.Label) and str(w.cget("text")) == "Confiance : Fiable"
        ]
        assert conf_labels
        assert str(conf_labels[0].cget("fg")).upper() in ("#4ADE80", "#38BDF8")

        # Range converts to the selected display currency.
        toast.update_display_preferences("divine", 100.0, 0.5)
        setattr(reliable, "price_range_low_c", 100.0)
        setattr(reliable, "price_range_high_c", 200.0)
        toast.show_estimate(reliable, duration_ms=10000)
        root.update_idletasks()
        assert "Fourchette : 1–2d" in "\n".join(_widget_texts(win))

        # À confirmer: amber line, distinct from Peu fiable.
        check = _make_est(PriceTier.GREEN, 0, 0, price=15.0)
        setattr(check, "confidence_level", "À confirmer")
        toast.update_display_preferences("auto", 100.0, 0.5)
        toast.show_estimate(check, duration_ms=10000)
        root.update_idletasks()
        check_joined = "\n".join(_widget_texts(win))
        assert "Confiance : À confirmer — estimation sur annonces réelles" in check_joined
        assert "Peu fiable" not in check_joined
        assert "Fourchette" not in check_joined

        # Peu fiable keeps the legacy literal warning.
        low = _make_est(PriceTier.BLUE, 0, 0, price=5.0, unverified=True)
        setattr(low, "confidence_level", "Peu fiable")
        toast.show_estimate(low, duration_ms=10000)
        root.update_idletasks()
        low_joined = "\n".join(_widget_texts(win))
        assert "Peu fiable — estimation sur annonces réelles" in low_joined
        assert "Confiance :" not in low_joined
        assert "Vente rapide" in low_joined and "Marché" in low_joined

        # Bare legacy estimate without new confidence/range/explanation fields.
        legacy = SimpleNamespace(
            item=_make_item(0, 0),
            price_tier=PriceTier.BLUE,
            currency="chaos",
            quick_sell=3.0,
            market_price=3.0,
            distinct_sellers=1,
            unverified=False,
            price_bound="",
            trade_url="",
            display_price=lambda *_a, **_k: "3c",
        )
        toast.show_estimate(legacy, duration_ms=10000)
        root.update_idletasks()
        legacy_texts = _widget_texts(win)
        legacy_joined = "\n".join(legacy_texts)
        assert "Confiance : Fiable" in legacy_joined
        assert "Fourchette" not in legacy_joined
        assert not [t for t in legacy_texts if t.startswith("• ")]

        legacy_weak = SimpleNamespace(**{**legacy.__dict__, "unverified": True})
        toast.show_estimate(legacy_weak, duration_ms=10000)
        root.update_idletasks()
        weak_joined = "\n".join(_widget_texts(win))
        assert "Peu fiable — estimation sur annonces réelles" in weak_joined
    finally:
        toast.destroy()
        root.destroy()
