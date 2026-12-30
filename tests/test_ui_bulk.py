"""Pure helper tests for the bulk-selling main window (no Tk mainloop)."""

from __future__ import annotations

from typing import Any

from waystone_oracle.gui import (
    CONFIDENCE_CHECK,
    CONFIDENCE_FIABLE,
    CONFIDENCE_LOW,
    FILTER_MODES,
    PRODUCT_NOTE_TEXT,
    coalesce_ui_messages,
    compute_inventory_progress,
    estimate_confidence_level,
    estimate_explanation_lines,
    estimate_needs_review,
    estimate_row_values,
    filter_estimates,
    filter_indices_by_sell_threshold,
    format_calibration_stats,
    format_chaos_in_display,
    format_detail_fields,
    format_display_amount,
    format_inventory_list_summary,
    format_price_range,
    format_restored_status,
    format_scan_age,
    format_scan_banner,
    format_selftest_summary,
    inventory_rows,
    item_identity,
    normalize_inventory_filter_mode,
    prioritize_inventory_live_keys,
    rescale_stash_for_screen,
    resolve_display_target,
    resolve_local_league,
    selection_summary_text,
    should_save_snapshot_on_close,
    sort_and_filter_indices,
    summarize_estimates,
)
from waystone_oracle.models import (
    PriceEstimate,
    PriceTier,
    WaystoneItem,
    WaystoneStats,
)


def _make_est(
    *,
    tier: int = 15,
    price_tier: PriceTier = PriceTier.BLUE,
    currency: str = "chaos",
    quick: float | None = 5.0,
    market: float | None = 8.0,
    x: int | None = 0,
    y: int | None = 0,
    item_id: str | None = None,
    unverified: bool = False,
    price_bound: str = "",
    lower: float | None = None,
    upper: float | None = None,
    stats: WaystoneStats | None = None,
    trade_url: str = "",
) -> PriceEstimate:
    item = WaystoneItem(
        name="Waystone",
        base_type=f"Waystone (Tier {tier})",
        tier=tier,
        corrupted=True,
        revives=0,
        stats=stats or WaystoneStats(monster_effectiveness=40),
        x=x,
        y=y,
        item_id=item_id,
    )
    return PriceEstimate(
        item=item,
        price_tier=price_tier,
        currency=currency,
        quick_sell=quick,
        market_price=market,
        distinct_sellers=3,
        trade_url=trade_url,
        reason="raison test",
        unverified=unverified,
        lower_bound_c=lower,
        upper_bound_c=upper,
        price_bound=price_bound,
    )


def test_resolve_local_league_never_uses_network_fallback() -> None:
    assert resolve_local_league("Standard", "auto") == "Standard"
    assert resolve_local_league(None, "Hardcore") == "Hardcore"
    assert resolve_local_league(None, "auto") is None
    assert resolve_local_league("", " AuTo ") is None
    assert resolve_local_league("  ", "") is None


def test_item_identity_prefers_item_id_then_grid_position() -> None:
    with_id = _make_est(item_id="abc123", x=1, y=2)
    assert item_identity(with_id) == ("id", "abc123")
    same_pos = _make_est(x=3, y=4)
    other_pos = _make_est(x=5, y=4)
    assert item_identity(same_pos) == ("pos", 3, 4)
    assert item_identity(same_pos) != item_identity(other_pos)


def test_format_display_amount_currencies_and_prefixes() -> None:
    assert resolve_display_target("auto", "divine") == "divine"
    assert resolve_display_target("chaos", "divine") == "chaos"
    assert format_display_amount(1.0, "divine", "auto", 20.0, 0.5) == "1d"
    assert format_display_amount(1.0, "divine", "chaos", 20.0, 0.5) == "20c"
    assert format_display_amount(4.0, "chaos", "exalted", 20.0, 0.5) == "8ex"
    assert format_display_amount(2.0, "exalted", "auto", 20.0, 0.5) == "2ex"
    assert format_display_amount(None, "chaos") == "—"
    assert format_display_amount(2.5, "divine", "chaos", 20.0, 0.5) == "50c"
    assert format_chaos_in_display(40.0, "divine", 20.0, 0.5) == "2d"
    assert format_chaos_in_display(40.0, "exalted", 20.0, 0.5) == "80ex"


def test_estimate_row_values_keep_display_price_prefix_and_suffix() -> None:
    est = _make_est(
        price_tier=PriceTier.GOLD,
        currency="chaos",
        quick=100.0,
        market=150.0,
        price_bound="lower",
        unverified=True,
        x=1,
        y=2,
    )
    values_chaos = estimate_row_values(est, "chaos", 20.0, 0.5)
    assert values_chaos == (
        "20c+ · Peu fiable",
        "(1,2)",
        "T15",
        "≥150c?",
        "100c",
        "Eff +40%",
    )
    values_div = estimate_row_values(est, "divine", 20.0, 0.5)
    assert values_div[3] == "≥7.5d?"
    assert values_div[4] == "5d"


def test_format_detail_fields_align_currency_and_keep_labels() -> None:
    est = _make_est(
        currency="divine",
        quick=1.5,
        market=2.5,
        price_bound="upper",
        unverified=True,
        lower=30.0,
        upper=60.0,
    )
    fields = format_detail_fields(est, "chaos", 20.0, 0.5)
    assert fields["price"] == "≤50c?"
    assert fields["market_price"] == "≤50c?"
    assert fields["quick_sell"] == "30c"
    assert fields["bounds"] == "[30c – 60c]"
    meta = fields["meta"]
    for label in (
        "Vente rapide",
        "Prix marché",
        "Fourchette : —",
        "Vendeurs",
        "raison test",
        "Pourquoi ce prix :",
    ):
        assert label in meta
    assert "≤50c?" in meta
    assert "30c" in meta
    assert "Confiance : Peu fiable" in meta
    assert "Prix inconnu" not in meta

    # Reliable estimates keep a plain tier badge and fiable detail.
    reliable = _make_est(price_tier=PriceTier.GOLD, currency="chaos", quick=25.0, market=30.0)
    row = estimate_row_values(reliable, "chaos", 20.0, 0.5)
    assert row[0] == "20c+"
    assert row[3] == "30c"
    reliable_fields = format_detail_fields(reliable, "chaos", 20.0, 0.5)
    assert "Confiance : Fiable" in reliable_fields["meta"]


def test_filter_estimates_modes() -> None:
    gold = _make_est(price_tier=PriceTier.GOLD)
    green = _make_est(price_tier=PriceTier.GREEN, unverified=True)
    unknown = _make_est(
        price_tier=PriceTier.UNKNOWN,
        quick=None,
        market=None,
        lower=2.0,
        upper=40.0,
        unverified=True,
    )
    blue = _make_est(price_tier=PriceTier.BLUE)
    gray = _make_est(price_tier=PriceTier.GRAY)
    estimates = [gold, green, unknown, blue, gray]
    assert "UNKNOWN" not in FILTER_MODES  # no visible "Inconnu" filter mode
    assert filter_estimates(estimates, "all") == [0, 1, 2, 3, 4]
    assert filter_estimates(estimates, "GOLD") == [0]
    assert filter_estimates(estimates, "GREEN") == [1]
    assert filter_estimates(estimates, "BLUE") == [3]  # UNKNOWN never counted as BLUE
    assert filter_estimates(estimates, "GRAY") == [4]
    assert filter_estimates(estimates, "unverified") == [1, 2]
    # "Masquer <1c" hides only proven GRAY.
    assert filter_estimates(estimates, "hide_gray") == [0, 1, 2, 3]


def test_legacy_unknown_badge_row_and_detail_show_peu_fiable_numeric() -> None:
    unknown = _make_est(
        price_tier=PriceTier.UNKNOWN,
        quick=None,
        market=None,
        lower=2.0,
        upper=40.0,
        unverified=True,
        x=4,
        y=5,
    )
    row = estimate_row_values(unknown, "chaos", 20.0, 0.5)
    assert row[0] == "Peu fiable"
    assert row[3] == "≈2c?"  # numeric fallback price, never bare "?"
    assert "Inconnu" not in row[0]
    assert "1–10c" not in row[0]
    fields = format_detail_fields(unknown, "chaos", 20.0, 0.5)
    assert fields["price"] == "≈2c?"
    assert "Confiance : Peu fiable" in fields["meta"]
    assert "Prix inconnu" not in fields["meta"]
    assert "[2c – 40c]" in fields["meta"]
    assert "raison test" in fields["meta"]

    # Unverified/low-confidence known-tier estimate also says Peu fiable.
    weak_blue = _make_est(
        price_tier=PriceTier.BLUE,
        quick=4.0,
        market=6.0,
        unverified=True,
    )
    weak_row = estimate_row_values(weak_blue, "chaos", 20.0, 0.5)
    assert weak_row[0] == "1–10c · Peu fiable"
    assert weak_row[3] == "6c?"
    weak_detail = format_detail_fields(weak_blue, "chaos", 20.0, 0.5)
    assert weak_detail["price"] == "6c?"
    assert "Confiance : Peu fiable" in weak_detail["meta"]
    assert "Prix inconnu" not in weak_detail["meta"]

    # Legacy pricing reason wording is sanitized in the UI detail panel.
    legacy_reason = _make_est(
        price_tier=PriceTier.UNKNOWN,
        quick=None,
        market=None,
        lower=2.0,
        upper=30.0,
        unverified=True,
    )
    legacy_reason.reason = "Dérive marché locale — prix réel inconnu"
    reason_fields = format_detail_fields(legacy_reason, "chaos", 20.0, 0.5)
    assert "inconnu" not in reason_fields["meta"].lower()
    assert "peu fiable" in reason_fields["meta"].lower()


def test_low_confidence_included_in_totals_and_sell_threshold() -> None:
    blue = _make_est(
        price_tier=PriceTier.BLUE, currency="chaos", quick=8.0, market=10.0
    )
    unknown = _make_est(
        price_tier=PriceTier.UNKNOWN,
        currency="chaos",
        quick=None,
        market=None,
        lower=2.0,
        upper=40.0,
        unverified=True,
    )
    gray = _make_est(
        price_tier=PriceTier.GRAY, currency="chaos", quick=0.0, market=0.0
    )
    estimates = [blue, unknown, gray]
    summary = summarize_estimates(estimates, "chaos", 20.0, 0.5)
    assert summary["total"] == 3
    assert summary["counts"][PriceTier.UNKNOWN] == 1
    assert summary["counts"][PriceTier.BLUE] == 1
    assert summary["counts"].get(PriceTier.BLUE) == 1
    # Best-effort numeric price is included for every estimate (2c hint).
    assert summary["quick_total_text"] == "10c"
    assert summary["market_total_text"] == "12c"
    assert summary["unknown_unpriced"] == 0

    only_unknown = summarize_estimates([unknown], "chaos", 20.0, 0.5)
    assert only_unknown["counts"][PriceTier.UNKNOWN] == 1
    assert only_unknown["has_market"] is True
    assert only_unknown["has_quick"] is True
    assert only_unknown["quick_total_text"] == "2c"
    assert only_unknown["market_total_text"] == "2c"
    assert (
        selection_summary_text([unknown], "chaos", 20.0, 0.5)
        == "Sélection : 1 · total ≈ 2c"
    )
    assert (
        selection_summary_text([blue, unknown], "chaos", 20.0, 0.5)
        == "Sélection : 2 · total ≈ 12c"
    )

    # Sell threshold uses the numeric estimate normally (no UNKNOWN exemption).
    assert filter_indices_by_sell_threshold(estimates, 20.0, 20.0, 0.5) == []
    assert filter_indices_by_sell_threshold(estimates, 10.0, 20.0, 0.5) == [0]
    assert filter_indices_by_sell_threshold(estimates, 1.0, 20.0, 0.5) == [0, 1]


def test_sort_and_filter_indices_by_price_quick_tier_and_position() -> None:
    a = _make_est(price_tier=PriceTier.BLUE, market=5.0, quick=4.0, x=2, y=1)
    b = _make_est(price_tier=PriceTier.GOLD, market=25.0, quick=20.0, x=1, y=5)
    c = _make_est(price_tier=PriceTier.GRAY, market=0.0, quick=0.0, x=3, y=0)
    estimates = [a, b, c]
    assert sort_and_filter_indices(estimates, sort_column="price") == [2, 0, 1]
    assert sort_and_filter_indices(
        estimates, sort_column="price", descending=True
    ) == [1, 0, 2]
    assert sort_and_filter_indices(estimates, sort_column="quick", descending=True) == [1, 0, 2]
    assert sort_and_filter_indices(estimates, sort_column="tier_badge") == [1, 0, 2]
    assert sort_and_filter_indices(estimates, sort_column="pos") == [2, 0, 1]
    assert sort_and_filter_indices(
        estimates, filter_mode="hide_gray", sort_column="price", descending=True
    ) == [1, 0]
    assert sort_and_filter_indices(
        estimates, filter_mode="GOLD", sort_column="price", descending=True
    ) == [1]


def test_summarize_estimates_and_selection_totals_converted() -> None:
    chaos_est = _make_est(
        price_tier=PriceTier.BLUE,
        currency="chaos",
        quick=8.0,
        market=10.0,
    )
    div_est = _make_est(
        price_tier=PriceTier.GOLD,
        currency="divine",
        quick=1.5,
        market=2.0,
        unverified=True,
    )
    gray_est = _make_est(
        price_tier=PriceTier.GRAY,
        currency="chaos",
        quick=0.0,
        market=0.0,
    )
    estimates = [chaos_est, div_est, gray_est]
    summary = summarize_estimates(estimates, "divine", 20.0, 0.5)
    assert summary["total"] == 3
    assert summary["unverified"] == 1
    assert summary["counts"][PriceTier.GOLD] == 1
    assert summary["counts"][PriceTier.BLUE] == 1
    assert summary["counts"][PriceTier.GRAY] == 1
    # market: (10 + 40 + 0) / 20 = 2.5d ; quick: (8 + 30 + 0) / 20 = 1.9d
    assert summary["market_total_text"] == "2.5d"
    assert summary["quick_total_text"] == "1.9d"

    summary_chaos = summarize_estimates(estimates, "chaos", 20.0, 0.5)
    assert summary_chaos["market_total_text"] == "50c"
    assert summary_chaos["quick_total_text"] == "38c"

    summary_ex = summarize_estimates(estimates, "exalted", 20.0, 0.5)
    assert summary_ex["market_total_text"] == "100ex"
    assert summary_ex["quick_total_text"] == "76ex"

    assert selection_summary_text([], "chaos", 20.0, 0.5) == "Sélection : 0 · total ≈ 0c"
    assert (
        selection_summary_text(estimates[:2], "chaos", 20.0, 0.5)
        == "Sélection : 2 · total ≈ 50c"
    )
    assert (
        selection_summary_text(estimates[:2], "divine", 20.0, 0.5)
        == "Sélection : 2 · total ≈ 2.5d"
    )


def test_scan_age_banner_and_restored_status() -> None:
    assert format_scan_age(0) == "0s"
    assert format_scan_age(45) == "45s"
    assert format_scan_age(125) == "2 min"
    assert format_scan_age(3660) == "1 h 01"
    assert format_scan_age(90000) == "1 j 01"

    now = 10_000.0
    progress = format_scan_banner(
        in_progress=True,
        restored=False,
        last_scan_at=None,
        now=now,
        tab="~price 1",
        count=0,
        unverified=0,
    )
    assert "Analyse en cours" in progress and "~price 1" in progress

    empty = format_scan_banner(
        in_progress=False,
        restored=False,
        last_scan_at=None,
        now=now,
        tab="",
        count=0,
        unverified=0,
    )
    assert "Aucune analyse en mémoire" in empty

    restored = format_scan_banner(
        in_progress=False,
        restored=True,
        last_scan_at=now - 120.0,
        now=now,
        tab="~price 1",
        count=3,
        unverified=1,
    )
    assert "Analyse restaurée" in restored
    assert "il y a 2 min" in restored
    assert "onglet « ~price 1 »" in restored
    assert "1 à vérifier" in restored
    assert "non revérifié en ligne" in restored

    fresh = format_scan_banner(
        in_progress=False,
        restored=False,
        last_scan_at=now - 30.0,
        now=now,
        tab="~price 1",
        count=4,
        unverified=0,
    )
    assert "Dernière analyse" in fresh
    assert "il y a 30s" in fresh
    assert "0 à vérifier" in fresh

    status = format_restored_status(3, "~price 1", now - 120.0, now, 1)
    assert "Dernière analyse restaurée" in status
    assert "il y a 2 min" in status
    assert "non revérifié en ligne" in status


def test_rescale_stash_for_screen_is_uniform_and_clamped() -> None:
    original = {
        "grid_type": "24x24",
        "x": 100,
        "y": 100,
        "width": 600,
        "height": 600,
        "screen_width": 1920,
        "screen_height": 1080,
    }
    # Wider screen: uniform factor min(2560/1920, 1080/1080) = 1 -> square preserved.
    wider, changed = rescale_stash_for_screen(original, 2560, 1080)
    assert changed is True
    assert wider["width"] == wider["height"] == 600
    assert wider["x"] == 100 and wider["y"] == 100
    assert wider["screen_width"] == 2560 and wider["screen_height"] == 1080
    assert wider["grid_type"] == "24x24"

    # Smaller screen: uniform factor -> width == height still.
    small, changed_small = rescale_stash_for_screen(original, 800, 600)
    assert changed_small is True
    assert small["width"] == small["height"]
    assert small["width"] <= 800 and small["height"] <= 600

    # Out-of-bounds position is clamped into the screen while keeping square cells.
    edge = dict(original)
    edge["x"] = 1900
    edge["y"] = 1000
    clamped, changed_edge = rescale_stash_for_screen(edge, 1920, 1080)
    assert changed_edge is True
    assert clamped["x"] == 1920 - 600
    assert clamped["y"] == 1080 - 600
    assert clamped["width"] == clamped["height"] == 600

    # Missing screen marker: fill it in (config schema unchanged otherwise).
    no_marker = {"grid_type": "12x12", "x": 16, "y": 160, "width": 400, "height": 400}
    filled, changed_filled = rescale_stash_for_screen(no_marker, 1920, 1080)
    assert changed_filled is True
    assert filled["screen_width"] == 1920
    assert filled["screen_height"] == 1080


def test_coalesce_ui_messages_drops_superseded_scan_updates() -> None:
    messages: list[tuple[str, Any]] = [
        ("status", "a"),
        ("scan_update", ["v1"]),
        ("status", "b"),
        ("scan_update", ["v2"]),
    ]
    coalesced = coalesce_ui_messages(messages)
    assert coalesced == [
        ("status", "a"),
        ("status", "b"),
        ("scan_update", ["v2"]),
    ]

    with_done = coalesce_ui_messages(
        [
            ("scan_update", ["v1"]),
            ("status", "x"),
            ("scan_done", ["final"]),
        ]
    )
    assert with_done == [("status", "x"), ("scan_done", ["final"])]

    only_update = coalesce_ui_messages([("scan_update", ["v1"]), ("status", "x")])
    assert only_update == [("scan_update", ["v1"]), ("status", "x")]


def test_snapshot_close_save_decision_only_when_dirty_and_non_empty() -> None:
    assert should_save_snapshot_on_close(0, True) is False
    assert should_save_snapshot_on_close(3, False) is False
    assert should_save_snapshot_on_close(3, True) is True


def test_inventory_rows_sorted_by_cell_row_col_and_columns() -> None:
    item = _make_est(tier=15).item
    ok = _make_est(tier=15, price_tier=PriceTier.GOLD, quick=30.0, market=35.0)
    weak = _make_est(
        tier=16,
        price_tier=PriceTier.BLUE,
        quick=5.0,
        market=6.0,
        unverified=True,
    )
    legacy = _make_est(tier=14, price_tier=PriceTier.GREEN, quick=12.0, market=12.0)
    items = {
        "cell:5,0": {"item": item, "x": 500, "y": 100, "est": ok},
        "cell:1,1": {"item": item, "x": 100, "y": 300, "est": weak},
        "cell:0,0": {"item": item, "x": 50, "y": 50, "est": legacy},
        "ws:legacy": {"item": item, "x": 9, "y": 2, "est": legacy},
    }
    rows = inventory_rows(items, "chaos", 20.0, 0.5)
    assert [r["key"] for r in rows] == [
        "cell:0,0",
        "cell:5,0",
        "cell:1,1",
        "ws:legacy",
    ]
    # Columns: Case, Waystone, Palier, Prix, Confiance, Fourchette, Vendeurs, Stats.
    first = rows[0]
    assert first["values"][0] == "(0,0)"
    assert first["values"][1].startswith("T15")
    assert first["values"][2] == "10–20c"
    assert first["values"][3] == "12c"
    assert first["values"][4] == "Fiable"
    assert first["values"][5] == "—"
    assert first["values"][6] == "3"
    assert "Eff +40%" in first["values"][7]
    weak_row = rows[2]
    assert weak_row["values"][0] == "(1,1)"
    assert weak_row["values"][4] == "Peu fiable"
    assert weak_row["values"][5] == "—"
    assert weak_row["values"][3].endswith("?")
    # Legacy key falls back to pixel coordinates.
    assert rows[3]["values"][0] == "(9,2)"
    assert inventory_rows({}) == []

    summary = format_inventory_list_summary(items, "chaos", 20.0, 0.5)
    assert summary.startswith("Liste inventaire : 4 Waystones")
    assert "total ≈" in summary
    assert "Fiable 3 · À vérifier 1" in summary
    assert format_inventory_list_summary({}) == "Liste inventaire : 0 Waystone"


def _make_trust_est(
    *,
    tier: int = 15,
    price_tier: PriceTier = PriceTier.BLUE,
    market: float | None = 8.0,
    quick: float | None = 6.0,
    confidence: str = CONFIDENCE_FIABLE,
    low: float | None = None,
    high: float | None = None,
    explanation: list[str] | None = None,
    x: int | None = 0,
    y: int | None = 0,
    modifier_count: int | None = None,
) -> PriceEstimate:
    est = _make_est(
        tier=tier,
        price_tier=price_tier,
        market=market,
        quick=quick,
        x=x,
        y=y,
        unverified=confidence != CONFIDENCE_FIABLE,
    )
    est.confidence_level = confidence
    est.price_range_low_c = low
    est.price_range_high_c = high
    est.explanation = list(explanation or [])
    if modifier_count is not None:
        est.item.modifier_count = modifier_count
    return est


def test_confidence_levels_drive_badge_filter_detail_range_explanation_and_mods() -> None:
    check = _make_trust_est(
        confidence=CONFIDENCE_CHECK,
        market=8.0,
        low=6.0,
        high=12.0,
        explanation=["Annonce la moins chère : 6c", "3 vendeurs distincts"],
        modifier_count=5,
    )
    assert estimate_confidence_level(check) == CONFIDENCE_CHECK
    assert estimate_needs_review(check) is True
    row = estimate_row_values(check, "chaos", 20.0, 0.5)
    assert row[0] == "1–10c · À confirmer"
    fields = format_detail_fields(check, "divine", 20.0, 0.5)
    meta = fields["meta"]
    assert "Confiance : À confirmer" in meta
    assert "Fourchette : 0.3d–0.6d" in meta
    assert "Pourquoi ce prix :" in meta
    assert "• Annonce la moins chère : 6c" in meta
    assert "• 3 vendeurs distincts" in meta
    assert "Mods : 5" in meta
    assert fields["range"] == "0.3d–0.6d"

    low = _make_trust_est(confidence=CONFIDENCE_LOW, market=4.0, x=1, y=0)
    assert estimate_row_values(low, "chaos", 20.0, 0.5)[0] == "1–10c · Peu fiable"
    assert format_price_range(low, "chaos", 20.0, 0.5) == "—"

    reliable = _make_trust_est(
        price_tier=PriceTier.GOLD,
        confidence=CONFIDENCE_FIABLE,
        market=30.0,
        quick=25.0,
        x=2,
        y=0,
    )
    assert estimate_needs_review(reliable) is False
    assert estimate_row_values(reliable, "chaos", 20.0, 0.5)[0] == "20c+"
    assert "Confiance : Fiable" in format_detail_fields(reliable, "chaos", 20.0, 0.5)["meta"]
    assert "Mods :" not in format_detail_fields(reliable, "chaos", 20.0, 0.5)["meta"]
    # Legacy estimates without explicit explanation get synthesized bullets.
    lines = estimate_explanation_lines(low)
    assert lines and "raison test" in lines[0]
    assert any("Comparables" in line for line in lines)
    bounded = _make_est(lower=2.0, upper=40.0, unverified=True)
    assert any(
        "Bornes locales" in line for line in estimate_explanation_lines(bounded)
    )

    # "À vérifier" filter counts any non-Fiable estimate (À confirmer + Peu fiable).
    estimates = [reliable, check, low]
    assert filter_estimates(estimates, "unverified") == [1, 2]
    summary = summarize_estimates(estimates, "chaos", 20.0, 0.5)
    assert summary["unverified"] == 2
    assert summary["confidence_counts"][CONFIDENCE_FIABLE] == 1
    assert summary["confidence_counts"][CONFIDENCE_CHECK] == 1
    assert summary["confidence_counts"][CONFIDENCE_LOW] == 1


def test_inventory_rows_confidence_columns_and_review_filter_sorted_by_value() -> None:
    poor = _make_trust_est(
        tier=15, price_tier=PriceTier.BLUE, market=4.0, confidence=CONFIDENCE_LOW, x=0, y=0
    )
    rich = _make_trust_est(
        tier=16,
        price_tier=PriceTier.GOLD,
        market=80.0,
        quick=70.0,
        confidence=CONFIDENCE_CHECK,
        low=70.0,
        high=90.0,
        x=1,
        y=0,
    )
    good = _make_trust_est(
        tier=15, price_tier=PriceTier.GREEN, market=20.0, confidence=CONFIDENCE_FIABLE, x=2, y=0
    )
    items = {
        "cell:0,0": {"item": poor.item, "x": 0, "y": 0, "est": poor},
        "cell:2,0": {"item": good.item, "x": 2, "y": 0, "est": good},
        "cell:1,0": {"item": rich.item, "x": 1, "y": 0, "est": rich},
    }
    assert normalize_inventory_filter_mode("À vérifier") == "unverified"
    assert normalize_inventory_filter_mode("Fiable") == "fiable"
    assert normalize_inventory_filter_mode("bogus") == "all"

    all_rows = inventory_rows(items, "chaos", 20.0, 0.5)
    assert [r["key"] for r in all_rows] == ["cell:0,0", "cell:1,0", "cell:2,0"]
    rich_values = all_rows[1]["values"]
    assert rich_values[4] == "À confirmer"
    assert rich_values[5] == "70c–90c"
    assert len(rich_values) == 8

    review = inventory_rows(items, "chaos", 20.0, 0.5, filter_mode="unverified")
    assert [r["key"] for r in review] == ["cell:1,0", "cell:0,0"]  # high stakes first
    assert [r["confidence"] for r in review] == [CONFIDENCE_CHECK, CONFIDENCE_LOW]
    reliable = inventory_rows(items, "chaos", 20.0, 0.5, filter_mode="fiable")
    assert [r["key"] for r in reliable] == ["cell:2,0"]
    filtered_summary = format_inventory_list_summary(
        items, "chaos", 20.0, 0.5, filter_mode="unverified"
    )
    assert filtered_summary.startswith("Liste inventaire : 2 Waystones")
    assert "Fiable 0 · À vérifier 2" in filtered_summary


def test_prioritize_inventory_live_keys_non_fiable_value_tier_and_limit() -> None:
    def entry(
        key: str,
        *,
        confidence: str,
        market: float,
        tier: int,
        x: int,
    ) -> tuple[str, dict[str, Any]]:
        est = _make_trust_est(
            tier=tier, market=market, confidence=confidence, x=x, y=0
        )
        return key, {"item": est.item, "x": x, "y": 0, "est": est}

    items = dict(
        [
            entry("fiable-rich", confidence=CONFIDENCE_FIABLE, market=100.0, tier=16, x=0),
            entry("check-50-lowtier", confidence=CONFIDENCE_CHECK, market=50.0, tier=15, x=1),
            entry("check-50-hightier", confidence=CONFIDENCE_CHECK, market=50.0, tier=16, x=2),
            entry("check-10", confidence=CONFIDENCE_CHECK, market=10.0, tier=16, x=3),
            entry("low-10", confidence=CONFIDENCE_LOW, market=10.0, tier=16, x=4),
        ]
    )
    pending = [
        "fiable-rich",
        "check-10",
        "check-50-lowtier",
        "missing",
        "check-50-hightier",
        "low-10",
        "check-10",
    ]
    ordered = prioritize_inventory_live_keys(items, pending, 4)
    assert ordered == ["check-50-hightier", "check-50-lowtier", "check-10", "low-10"]
    assert prioritize_inventory_live_keys(items, pending, 0) == []
    assert prioritize_inventory_live_keys(items, pending, 99)[-1] == "fiable-rich"
    assert "missing" not in prioritize_inventory_live_keys(items, pending, 99)


def test_compute_inventory_progress_and_calibration_diagnostics_formatting() -> None:
    region = {
        "x": 0,
        "y": 0,
        "width": 300,
        "height": 100,
        "cols": 3,
        "rows": 2,
    }
    visited = {(0, 0), (1, 0), (5, 4), "bad"}
    count, total, unvisited = compute_inventory_progress(visited, region)
    assert count == 2 and total == 6
    assert set(unvisited) == {(2, 0), (0, 1), (1, 1), (2, 1)}
    assert compute_inventory_progress(set(), None) == (0, 0, [])

    stats = {
        "count": 20,
        "within_15pct": 0.8,
        "median_abs_pct_error": 12.5,
        "by_confidence": {
            CONFIDENCE_FIABLE: {"count": 10, "within_15pct": 0.9},
            CONFIDENCE_CHECK: {"count": 6, "within_15pct": 0.5},
            CONFIDENCE_LOW: {"count": 4, "within_15pct": 0.25},
        },
    }
    text = format_calibration_stats(stats)
    assert text.startswith("Calibration local ↔ live : ")
    assert "20 comparaison(s)" in text
    assert "accord ±15% : 80%" in text
    assert "erreur médiane : 12.5%" in text
    assert "Fiable 10 (accord 90%)" in text
    assert "À confirmer 6 (accord 50%)" in text
    assert "Peu fiable 4 (accord 25%)" in text
    assert "aucune comparaison" in format_calibration_stats(
        {"count": 0, "within_15pct": 0.0}
    )
    assert "indisponible" in format_calibration_stats(None)
    assert "Fiable 0" in format_calibration_stats({"count": 3, "within_15pct": 0.0})

    self_test = format_selftest_summary(
        routes_count=4,
        inventory_calibrated=True,
        toast_position={"x": 120, "y": 240},
        version="9.9.9",
        mod_count_filter=True,
    )
    assert "Routes configurées : 4" in self_test
    assert "Inventaire calibré : oui" in self_test
    assert "Toast Ctrl+C : (120,240)" in self_test
    assert "Filtre nombre de mods : oui" in self_test
    assert "Version : 9.9.9" in self_test
    uncal = format_selftest_summary(
        routes_count=0,
        inventory_calibrated=False,
        toast_position=None,
    )
    assert "Inventaire calibré : non" in uncal
    assert "Toast Ctrl+C : auto" in uncal
    assert "Ange (Merchant's Tab)" in PRODUCT_NOTE_TEXT
    assert "Aucun suivi de ventes" in PRODUCT_NOTE_TEXT
