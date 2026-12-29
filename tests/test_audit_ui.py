"""Regression tests for the UI/persistence audit (no live network/API calls)."""

from __future__ import annotations

import copy
import json
import queue
import tkinter as tk
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from waystone_oracle import gui as gui_module
from waystone_oracle.gui import WaystoneOracleApp, item_identity
from waystone_oracle.models import (
    BucketKey,
    ComparableListing,
    PriceEstimate,
    PriceTier,
    WaystoneItem,
    WaystoneStats,
)
from waystone_oracle.overlay import (
    ClipboardToastWindow,
    format_price_range,
    format_search_context,
)
from waystone_oracle.scan_snapshot import (
    SNAPSHOT_VERSION,
    load_scan_snapshot,
    save_scan_snapshot,
)
from waystone_oracle.tab_cache import (
    TAB_CACHE_VERSION,
    load_tab_cache,
    parse_tab_cache,
    save_tab_cache,
    update_tab_cache,
)
from waystone_oracle.trade_client import Trade2ApiError


def _make_item(
    *,
    tier: int = 15,
    item_id: str | None = None,
    x: int | None = 0,
    y: int | None = 0,
) -> WaystoneItem:
    return WaystoneItem(
        name="Waystone",
        base_type=f"Waystone (Tier {tier})",
        tier=tier,
        corrupted=True,
        revives=0,
        stats=WaystoneStats(monster_effectiveness=40),
        x=x,
        y=y,
        item_id=item_id,
    )


def _make_est(
    *,
    item: WaystoneItem | None = None,
    tier: PriceTier = PriceTier.BLUE,
    price: float | None = 5.0,
    market: float | None = None,
    currency: str = "chaos",
    from_cache: bool = False,
    live_results: list[ComparableListing] | None = None,
    price_bound: str = "",
    confidence_level: str = "",
) -> PriceEstimate:
    if item is None:
        item = _make_item()
    return PriceEstimate(
        item=item,
        price_tier=tier,
        currency=currency,
        quick_sell=price,
        market_price=price if market is None else market,
        distinct_sellers=3,
        from_cache=from_cache,
        live_results=list(live_results or []),
        price_bound=price_bound,
        confidence_level=confidence_level,
    )


def _make_comp(listing_id: str, amount: float) -> ComparableListing:
    return ComparableListing(
        listing_id=listing_id,
        account_name=f"Seller-{listing_id}",
        price_amount=amount,
        price_currency="chaos",
        indexed="2026-01-01T00:00:00Z",
        tier=15,
        revives=0,
        stats=WaystoneStats(monster_effectiveness=40),
        has_major_brick=False,
        brick_mods=[],
        price_chaos=amount,
    )


class _SyncThread:
    def __init__(self, target: Any = None, **_kwargs: Any) -> None:
        self._target = target

    def start(self) -> None:
        if self._target is not None:
            self._target()


class _Var:
    def __init__(self, value: Any = "") -> None:
        self.value = value

    def get(self) -> Any:
        return self.value

    def set(self, value: Any) -> None:
        self.value = value


class _Widget:
    def __init__(self) -> None:
        self.options: dict[str, Any] = {}

    def configure(self, **kwargs: Any) -> None:
        self.options.update(kwargs)


class _Root:
    def __init__(self) -> None:
        self.scheduled: list[tuple[int, Any]] = []
        self.cancelled: list[Any] = []
        self._next = 0

    def after(self, ms: int, callback: Any) -> str:
        self._next += 1
        aid = f"after-{self._next}"
        self.scheduled.append((ms, callback))
        return aid

    def after_cancel(self, aid: Any) -> None:
        self.cancelled.append(aid)


class _FakeOverlay:
    def __init__(self) -> None:
        self.visible = False
        self.markers: dict[str, dict[str, Any]] = {}
        self.set_estimates_calls: list[dict[str, Any]] = []
        self.shown = 0
        self.hidden = 0
        self.cleared = 0

    def show(self) -> None:
        self.visible = True
        self.shown += 1

    def hide(self) -> None:
        self.visible = False
        self.hidden += 1

    def clear(self) -> None:
        self.markers.clear()
        self.cleared += 1

    def upsert_marker(self, key: str, x: int, y: int, est: Any) -> None:
        self.markers[key] = {"x": x, "y": y, "est": est}

    def set_estimates(self, mapping: Any) -> None:
        if isinstance(mapping, dict):
            self.set_estimates_calls.append(dict(mapping))
            for key, est in mapping.items():
                if key in self.markers:
                    self.markers[key]["est"] = est
        else:
            mutated = list(mapping)
            self.set_estimates_calls.append(mutated)
            by_item = {id(getattr(est, "item", None)): est for est in mutated}
            for marker in self.markers.values():
                replacement = by_item.get(id(getattr(marker.get("est"), "item", None)))
                if replacement is not None:
                    marker["est"] = replacement


class _FakePricer:
    def __init__(
        self,
        *,
        local_fn: Any = None,
        batch_fn: Any = None,
        verify_fn: Any = None,
    ) -> None:
        self.local_fn = local_fn
        self.batch_fn = batch_fn
        self.verify_fn = verify_fn
        self.local_calls: list[Any] = []
        self.batch_calls: list[tuple[list[Any], Any, Any]] = []
        self.verify_calls: list[Any] = []

    def current_rates(self) -> tuple[float, float]:
        return (100.0, 1.0)

    def evaluate_local(self, item: Any) -> Any:
        self.local_calls.append(item)
        if self.local_fn is not None:
            return self.local_fn(item)
        return (
            _make_est(item=item, tier=PriceTier.BLUE, price=5.0, from_cache=True),
            True,
        )

    def price_batch(
        self,
        items: list[Any],
        *,
        max_searches: Any = None,
        stop_on_api_error: Any = None,
    ) -> list[Any]:
        self.batch_calls.append((list(items), max_searches, stop_on_api_error))
        if self.batch_fn is None:
            return []
        return self.batch_fn(list(items))

    def verify_single_item_live(self, item: Any) -> PriceEstimate:
        self.verify_calls.append(item)
        if self.verify_fn is None:
            raise AssertionError("verify_fn not configured")
        return self.verify_fn(item)


def _inventory_app(
    pricer: Any,
    *,
    config: dict[str, Any] | None = None,
) -> WaystoneOracleApp:
    app = object.__new__(WaystoneOracleApp)
    app._closing = False
    app._busy = False
    app._busy_action = None
    app._scanner_cancel = False
    app.var_status = _Var("Prêt.")
    app.ui_queue = queue.Queue()
    base_config: dict[str, Any] = {
        "thresholds": {"max_res_brick_max": -6},
        "max_auto_searches_per_scan": 6,
        "league": "Standard",
        "display_currency": "auto",
        "inventory_overlay": {
            "x": 100,
            "y": 100,
            "width": 600,
            "height": 500,
            "cols": 12,
            "rows": 5,
        },
        "inventory_live_initial_batch": 3,
        "inventory_live_followup_batch": 1,
        "inventory_live_followup_delay_seconds": 60,
    }
    if config:
        base_config.update(config)
    app.config = base_config
    app.pricer = pricer
    app.trade_client = SimpleNamespace(metadata=None, last_route_id=None)
    app.root = _Root()
    app.inventory_items = {}
    app._inventory_hover_enabled = True
    app._inventory_scanner = None
    app._inventory_hover_after_id = None
    app._inventory_idle_after_id = None
    app._inventory_tick_error_reported = False
    app._inventory_cal_window = None
    app._inventory_last_capture_at = None
    app._inventory_overlay_shown_at = None
    app._inventory_timeout_warned = False
    app._inventory_region = None
    app._inventory_list_window = None
    app._inventory_list_tree = None
    app._inventory_list_summary_var = None
    app._inventory_list_selected_key = None
    app._inventory_list_filter_var = None
    app._inventory_list_filter_mode = "all"
    app._inventory_list_updating = False
    app._updating_tree = False
    app.tree = None
    app._inventory_live_pending = []
    app._inventory_live_queued = set()
    app._inventory_live_started = set()
    app._inventory_live_busy = False
    app._inventory_live_busy_gen = None
    app._inventory_live_generation = 0
    app._inventory_live_initial_done = False
    app._inventory_live_inflight = set()
    app._inventory_live_followup_after_id = None
    app._inventory_live_next_batch_at = None
    app._inventory_progress_visited = 0
    app._inventory_progress_total = 0
    app.overlay = _FakeOverlay()
    app.inventory_overlay = _FakeOverlay()
    app.btn_inventory_hover = _Widget()
    app.btn_inventory_clear = _Widget()
    app.lbl_inventory_summary = _Widget()
    app.estimates = []
    app._snapshot_dirty = False
    app.errors = []
    app._report_ui_error = lambda ctx, exc: app.errors.append(f"{ctx}:{exc}")
    app._save_config_safe = lambda *_a, **_k: True
    return app


def _drain_messages(app: WaystoneOracleApp) -> list[tuple[str, Any]]:
    messages: list[tuple[str, Any]] = []
    while True:
        try:
            kind, payload = app.ui_queue.get_nowait()
        except queue.Empty:
            break
        messages.append((kind, payload))
        app._handle_ui_message(kind, payload)
    return messages


def test_inventory_cached_batch_result_leaves_queue_without_infinite_timer(
    monkeypatch: Any,
) -> None:
    monkeypatch.setattr(gui_module.threading, "Thread", _SyncThread)
    item = _make_item(item_id="cached-1")
    local_est = _make_est(item=item, price=5.0, from_cache=True)
    cached_est = _make_est(
        item=item,
        tier=PriceTier.GOLD,
        price=25.0,
        from_cache=True,
        live_results=[],
    )
    pricer = _FakePricer(
        local_fn=lambda it: (local_est, True),
        batch_fn=lambda items: [cached_est],
    )
    app = _inventory_app(pricer)
    key = "cell:0,0"
    app._on_inventory_item_captured(key, item, 10, 10)
    assert app.inventory_items[key]["needs_live"] is True
    assert key in app._inventory_live_pending
    assert key in app._inventory_live_queued

    app._pump_inventory_live_refinement()
    assert app._inventory_live_busy is True
    assert pricer.batch_calls and pricer.batch_calls[0][0] == [item]
    _drain_messages(app)

    entry = app.inventory_items[key]
    assert entry["est"] is cached_est
    assert entry["needs_live"] is False
    assert app._inventory_live_pending == []
    assert app._inventory_live_queued == set()
    assert key not in app._inventory_live_inflight
    assert key in app._inventory_live_started
    assert app._inventory_live_busy is False
    assert app._inventory_live_followup_after_id is None
    assert not any(
        cb == app._on_inventory_live_followup_timer
        for _ms, cb in app.root.scheduled
    )
    assert "file live 0" in app.lbl_inventory_summary.options.get("text", "")


def test_inventory_local_fiable_item_is_not_enqueued(monkeypatch: Any) -> None:
    monkeypatch.setattr(gui_module.threading, "Thread", _SyncThread)
    item = _make_item(item_id="local-fiable")
    local_est = _make_est(item=item, price=5.0, from_cache=False)
    pricer = _FakePricer(local_fn=lambda it: (local_est, False))
    app = _inventory_app(pricer)
    key = "cell:1,1"
    app._on_inventory_item_captured(key, item, 20, 20)
    app._pump_inventory_live_refinement()

    assert app.inventory_items[key]["needs_live"] is False
    assert app._inventory_live_pending == []
    assert app._inventory_live_queued == set()
    assert pricer.batch_calls == []
    assert app._inventory_live_followup_after_id is None


def test_inventory_error_batch_keeps_pending_and_schedules_retry(
    monkeypatch: Any,
) -> None:
    monkeypatch.setattr(gui_module.threading, "Thread", _SyncThread)
    item = _make_item(item_id="error-1")
    local_est = _make_est(item=item, price=5.0, from_cache=True)

    def failing_batch(_items: list[Any]) -> list[Any]:
        raise Trade2ApiError("rate limit")

    pricer = _FakePricer(
        local_fn=lambda it: (local_est, True),
        batch_fn=failing_batch,
    )
    app = _inventory_app(pricer)
    key = "cell:2,1"
    app._on_inventory_item_captured(key, item, 20, 20)
    app._pump_inventory_live_refinement()
    _drain_messages(app)

    assert app._inventory_live_busy is False
    assert app._inventory_live_pending == [key]
    assert key not in app._inventory_live_started
    assert app.inventory_items[key]["est"] is local_est
    assert app.inventory_items[key]["needs_live"] is True
    assert app._inventory_live_followup_after_id is not None
    assert any(
        ms == 60_000 and cb == app._on_inventory_live_followup_timer
        for ms, cb in app.root.scheduled
    )


def test_inventory_stale_batch_result_does_not_overwrite_replaced_item(
    monkeypatch: Any,
) -> None:
    monkeypatch.setattr(gui_module.threading, "Thread", _SyncThread)
    item_a = _make_item(item_id="item-a")
    item_b = _make_item(item_id="item-b")
    local_a = _make_est(item=item_a, price=5.0, from_cache=True)
    local_b = _make_est(item=item_b, price=6.0, from_cache=True)
    live_a = _make_est(
        item=item_a,
        tier=PriceTier.GOLD,
        price=40.0,
        from_cache=False,
        live_results=[_make_comp("a1", 40.0)],
    )
    live_b = _make_est(
        item=item_b,
        tier=PriceTier.GOLD,
        price=50.0,
        from_cache=False,
        live_results=[_make_comp("b1", 50.0)],
    )

    def batch_fn(items: list[Any]) -> list[Any]:
        return [live_a if it is item_a else live_b for it in items]

    pricer = _FakePricer(
        local_fn=lambda it: (local_a if it is item_a else local_b, True),
        batch_fn=batch_fn,
    )
    app = _inventory_app(
        pricer,
        config={
            "inventory_live_initial_batch": 2,
            "inventory_live_followup_batch": 1,
            "inventory_live_followup_delay_seconds": 30,
        },
    )
    key = "cell:0,0"
    app._on_inventory_item_captured(key, item_a, 10, 10)
    app._pump_inventory_live_refinement()
    assert app._inventory_live_busy is True

    # B replaces A in the same cell before A's live batch result is consumed.
    app._on_inventory_item_captured(key, item_b, 10, 10)
    assert app.inventory_items[key]["item"] is item_b
    assert app.inventory_items[key]["est"] is local_b
    assert key in app._inventory_live_pending
    assert key in app._inventory_live_queued
    assert key not in app._inventory_live_started
    assert key not in app._inventory_live_inflight

    # Stale A result must not overwrite B nor touch B's queue state.
    _drain_messages(app)
    entry = app.inventory_items[key]
    assert entry["item"] is item_b
    assert entry["est"] is local_b
    assert entry["needs_live"] is True
    assert key in app._inventory_live_pending
    assert key in app._inventory_live_queued
    assert key not in app._inventory_live_started
    assert app.inventory_overlay.markers[key]["est"] is local_b
    assert app._inventory_live_busy is False
    assert app._inventory_live_followup_after_id is not None

    # The later follow-up batch targets B and applies B's live estimate.
    app._on_inventory_live_followup_timer()
    assert len(pricer.batch_calls) == 2
    assert pricer.batch_calls[1][0] == [item_b]
    _drain_messages(app)
    entry = app.inventory_items[key]
    assert entry["item"] is item_b
    assert entry["est"] is live_b
    assert entry["needs_live"] is False
    assert app._inventory_live_pending == []
    assert key in app._inventory_live_started
    assert app._inventory_live_followup_after_id is None


def test_verify_selected_live_preserves_other_live_estimates_and_refreshes(
    monkeypatch: Any,
) -> None:
    monkeypatch.setattr(gui_module.threading, "Thread", _SyncThread)
    target_item = _make_item(item_id="target", x=0, y=0)
    live_item = _make_item(item_id="live-other", x=1, y=0)
    local_item = _make_item(item_id="local-other", x=2, y=0)

    target_local = _make_est(item=target_item, price=5.0, from_cache=True)
    other_live = _make_est(
        item=live_item,
        tier=PriceTier.GOLD,
        price=25.0,
        from_cache=True,
        live_results=[_make_comp("live1", 25.0)],
    )
    other_local_old = _make_est(item=local_item, price=4.0, from_cache=True)
    live_target = _make_est(
        item=target_item,
        tier=PriceTier.GOLD,
        price=40.0,
        from_cache=False,
        live_results=[_make_comp("target1", 40.0)],
    )
    refreshed_local = _make_est(item=local_item, price=9.0, from_cache=True)

    def local_fn(item: Any) -> tuple[PriceEstimate, bool]:
        if item is local_item:
            return refreshed_local, False
        raise AssertionError("evaluate_local should only run for non-live items")

    pricer = _FakePricer(
        local_fn=local_fn,
        verify_fn=lambda _item: live_target,
    )

    app = object.__new__(WaystoneOracleApp)
    app._busy = False
    app._busy_action = None
    app._update_action_buttons = lambda: None
    app.selected_estimate = target_local
    app.scanned_items = [target_item, live_item, local_item]
    app.estimates = [target_local, other_live, other_local_old]
    app.ui_queue = queue.Queue()
    app.var_status = _Var()
    app.pricer = pricer
    app._display_price = lambda _est: "40c"
    app._display_context = lambda: ("chaos", 100.0, 1.0)
    app._show_detail = lambda est, ctx=None: setattr(app, "selected_estimate", est)
    app.table_refreshes = []
    app._refresh_table_view = lambda **kwargs: app.table_refreshes.append(kwargs)
    app.tree = SimpleNamespace(selection=lambda: ())
    app.overlay = _FakeOverlay()
    app._overlay_user_hidden = False

    app._verify_selected_live()

    messages: list[tuple[str, Any]] = []
    while True:
        try:
            messages.append(app.ui_queue.get_nowait())
        except queue.Empty:
            break
    kinds = [kind for kind, _payload in messages]
    assert kinds == ["scan_done", "detail_update", "status", "idle"]
    refreshed = messages[0][1]
    by_identity = {item_identity(est): est for est in refreshed}
    assert by_identity[item_identity(target_item)] is live_target
    assert by_identity[item_identity(live_item)] is other_live
    assert by_identity[item_identity(local_item)] is refreshed_local
    assert pricer.local_calls == [local_item]
    assert pricer.verify_calls == [target_item]
    assert messages[1][1] is live_target

    # detail_update must refresh both the table and the stash overlay.
    app.estimates = list(refreshed)
    app.selected_estimate = None
    app._handle_detail_update(live_target)
    assert app.estimates[0] is live_target
    assert app.selected_estimate is live_target
    assert app.table_refreshes
    assert app.overlay.set_estimates_calls
    last_overlay_payload = app.overlay.set_estimates_calls[-1]
    overlay_estimates = (
        list(last_overlay_payload.values())
        if isinstance(last_overlay_payload, dict)
        else list(last_overlay_payload)
    )
    assert any(est is live_target for est in overlay_estimates)


def _hidden_root() -> tk.Tk:
    try:
        root = tk.Tk()
    except tk.TclError as exc:  # pragma: no cover - depends on display availability
        pytest.skip(f"Tk display unavailable: {exc}")
    root.withdraw()
    return root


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


def test_toast_quick_sell_approx_has_no_lower_bound_prefix() -> None:
    root = _hidden_root()
    toast = ClipboardToastWindow(root)
    try:
        toast.update_display_preferences("chaos", 100.0, 1.0)
        approx_est = _make_est(
            item=_make_item(),
            tier=PriceTier.GREEN,
            price=12.0,
            price_bound="approx",
        )
        toast.show_estimate(approx_est, duration_ms=1000)
        root.update_idletasks()
        assert toast.win is not None
        texts = _widget_texts(toast.win)
        quick_line = next(t for t in texts if t.startswith("Vente rapide"))
        assert "Vente rapide : 12c" in quick_line
        assert "Vente rapide : ≥" not in quick_line
        assert "Vente rapide : ≈" not in quick_line

        lower_est = _make_est(
            item=_make_item(),
            tier=PriceTier.GREEN,
            price=12.0,
            price_bound="lower",
        )
        toast.show_estimate(lower_est, duration_ms=1000)
        root.update_idletasks()
        texts = _widget_texts(toast.win)
        quick_line = next(t for t in texts if t.startswith("Vente rapide"))
        assert "Vente rapide : ≥12c" in quick_line
    finally:
        root.destroy()


def test_format_search_context_includes_min_mod_count() -> None:
    bucket = BucketKey(
        tier=15,
        corrupted=True,
        revives_zero=False,
        top_stats=(("item_rarity", 20),),
        exclude_bricks=False,
        currency="any",
        status="site",
        rarity="rare",
        min_mod_count=8,
    )
    est = SimpleNamespace(bucket_key=bucket, total_matches=3)
    assert (
        format_search_context(est)
        == "Recherche site: T15 · rare · corrompu · I≥20 · mods≥8 · 3 annonces"
    )

    no_mods = BucketKey(
        tier=15,
        corrupted=True,
        revives_zero=False,
        top_stats=(("item_rarity", 20),),
        exclude_bricks=False,
        currency="any",
        status="site",
        rarity="rare",
        min_mod_count=None,
    )
    assert (
        format_search_context(SimpleNamespace(bucket_key=no_mods, total_matches=3))
        == "Recherche site: T15 · rare · corrompu · I≥20 · 3 annonces"
    )


def test_overlay_format_price_range_handles_single_bounds() -> None:
    def est(low: Any, high: Any) -> SimpleNamespace:
        return SimpleNamespace(price_range_low_c=low, price_range_high_c=high)

    assert format_price_range(est(None, 5.0), "chaos", 100.0, 1.0) == "≤5c"
    assert format_price_range(est(3.0, None), "chaos", 100.0, 1.0) == "≥3c"
    assert format_price_range(est(2.0, 5.0), "chaos", 100.0, 1.0) == "2–5c"
    assert format_price_range(est(None, None), "chaos", 100.0, 1.0) == ""
    assert (
        format_price_range(est(float("nan"), 5.0), "chaos", 100.0, 1.0) == "≤5c"
    )


def test_snapshot_bucket_min_mod_count_roundtrip_and_legacy_default(
    tmp_path: Path,
) -> None:
    item = _make_item(item_id="mods1")
    est = _make_est(item=item)
    est.bucket_key = BucketKey(
        tier=15,
        corrupted=True,
        revives_zero=False,
        top_stats=(("item_rarity", 20),),
        exclude_bricks=False,
        currency="any",
        league="Standard",
        status="site",
        rarity="rare",
        min_mod_count=8,
    )
    path = tmp_path / "last_scan.json"
    assert save_scan_snapshot(path, [est])
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["estimates"][0]["bucket_key"]["min_mod_count"] == 8
    loaded = load_scan_snapshot(path)
    assert loaded is not None
    restored = loaded["estimates"][0]
    assert restored.bucket_key is not None
    assert restored.bucket_key.min_mod_count == 8

    # Legacy v6 snapshot without the field still loads with None.
    raw["estimates"][0]["bucket_key"].pop("min_mod_count", None)
    legacy = tmp_path / "legacy_min_mods.json"
    legacy.write_text(json.dumps(raw), encoding="utf-8")
    loaded_legacy = load_scan_snapshot(legacy)
    assert loaded_legacy is not None
    legacy_bucket = loaded_legacy["estimates"][0].bucket_key
    assert legacy_bucket is not None
    assert legacy_bucket.min_mod_count is None


def test_snapshot_and_tab_cache_versions_require_strict_int(
    tmp_path: Path,
) -> None:
    est = _make_est(item=_make_item(item_id="version-1"))
    snap = tmp_path / "last_scan.json"
    assert save_scan_snapshot(snap, [est])
    base_snap = json.loads(snap.read_text(encoding="utf-8"))
    bad_versions: tuple[Any, ...] = (
        True,
        False,
        float(SNAPSHOT_VERSION),
        SNAPSHOT_VERSION + 0.9,
        str(SNAPSHOT_VERSION),
        None,
    )
    for bad in bad_versions:
        raw = copy.deepcopy(base_snap)
        raw["version"] = bad
        path = tmp_path / "bad_snap.json"
        path.write_text(json.dumps(raw), encoding="utf-8")
        assert load_scan_snapshot(path) is None

    cache = update_tab_cache({}, "Tab V", [est], saved_at=1.0)
    tab_path = tmp_path / "tabs.json"
    assert save_tab_cache(tab_path, cache)
    base_tab = json.loads(tab_path.read_text(encoding="utf-8"))
    bad_tab_versions: tuple[Any, ...] = (
        True,
        False,
        float(TAB_CACHE_VERSION),
        TAB_CACHE_VERSION + 0.9,
        str(TAB_CACHE_VERSION),
        None,
    )
    for bad in bad_tab_versions:
        raw = copy.deepcopy(base_tab)
        raw["version"] = bad
        assert parse_tab_cache(raw) == {}
        path = tmp_path / "bad_tabs.json"
        path.write_text(json.dumps(raw), encoding="utf-8")
        assert load_tab_cache(path) == {}


def test_snapshot_reading_validates_sensitive_fields(tmp_path: Path) -> None:
    est = _make_est(
        item=_make_item(item_id="validate-1"),
        price=5.0,
        market=8.0,
        price_bound="lower",
        confidence_level="Fiable",
    )
    est.lower_bound_c = 2.0
    est.upper_bound_c = 12.0
    est.price_range_low_c = 3.0
    est.price_range_high_c = 9.0
    snap = tmp_path / "last_scan.json"
    assert save_scan_snapshot(snap, [est])
    raw = json.loads(snap.read_text(encoding="utf-8"))
    entry = raw["estimates"][0]
    entry["confidence_level"] = "Bogus"
    entry["price_bound"] = "sideways"
    entry["currency"] = "gold"
    entry["quick_sell"] = -1.0
    entry["market_price"] = float("nan")
    entry["lower_bound_c"] = float("inf")
    entry["upper_bound_c"] = -0.5
    entry["price_range_low_c"] = -2.0
    entry["price_range_high_c"] = float("nan")
    bad = tmp_path / "bad_fields.json"
    bad.write_text(json.dumps(raw), encoding="utf-8")

    loaded = load_scan_snapshot(bad)
    assert loaded is not None
    restored = loaded["estimates"][0]
    assert restored.confidence_level == ""
    assert restored.price_bound == ""
    assert restored.currency == "chaos"
    assert restored.quick_sell is None
    assert restored.market_price is None
    assert restored.lower_bound_c is None
    assert restored.upper_bound_c is None
    assert restored.price_range_low_c is None
    assert restored.price_range_high_c is None

    # Tab cache uses the same estimate validator.
    parsed = parse_tab_cache(
        {
            "version": TAB_CACHE_VERSION,
            "tabs": {"Tab V": {"saved_at": 1.0, "estimates": [entry]}},
        }
    )
    restored_tab = parsed["Tab V"]["estimates"][0]
    assert restored_tab.confidence_level == ""
    assert restored_tab.price_bound == ""
    assert restored_tab.currency == "chaos"
    assert restored_tab.market_price is None
    assert restored_tab.price_range_low_c is None

    # Valid known values are preserved; only unknown/out-of-domain ones normalize.
    entry["confidence_level"] = "Peu fiable"
    entry["price_bound"] = "approx"
    entry["currency"] = "divine"
    entry["quick_sell"] = 0.0
    entry["market_price"] = 2.5
    entry["lower_bound_c"] = 0.0
    entry["upper_bound_c"] = 10.0
    entry["price_range_low_c"] = 1.0
    entry["price_range_high_c"] = 4.0
    good = tmp_path / "good_fields.json"
    good.write_text(json.dumps(raw), encoding="utf-8")
    loaded_good = load_scan_snapshot(good)
    assert loaded_good is not None
    restored_good = loaded_good["estimates"][0]
    assert restored_good.confidence_level == "Peu fiable"
    assert restored_good.price_bound == "approx"
    assert restored_good.currency == "divine"
    assert restored_good.quick_sell == 0.0
    assert restored_good.market_price == 2.5
    assert restored_good.lower_bound_c == 0.0
    assert restored_good.upper_bound_c == 10.0
    assert restored_good.price_range_low_c == 1.0
    assert restored_good.price_range_high_c == 4.0
