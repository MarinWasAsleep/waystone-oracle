"""Tests for the inventory hover-scan controller (pure fakes, no real Win32)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from waystone_oracle.inventory_scan import (
    DEFAULT_COPY_SETTLE_SEC,
    DEFAULT_COPY_TIMEOUT_SEC,
    DEFAULT_IDLE_RETRY_SEC,
    DEFAULT_INTERVAL_SEC,
    DEFAULT_MOVE_THRESHOLD_PX,
    DEFAULT_TICK_MS,
    InventoryGridRegion,
    InventoryHoverScanner,
    cell_at_point,
    cell_center,
    cell_key,
    derive_marker_key,
    normalize_inventory_region,
    window_matches_game,
)


def _parser(text: str, max_res_brick_max: int = -6) -> Any:
    """Fake Waystone clipboard parser: ``WS:<name>:<tier>`` succeeds."""
    if not text.startswith("WS:"):
        return None
    _prefix, name, tier = text.split(":")
    return SimpleNamespace(
        name=name,
        base_type=f"Waystone (Tier {tier})",
        tier=int(tier),
        corrupted=False,
        revives=0,
        stats=None,
        item_id=None,
    )


class FakeWorld:
    """Deterministic clock + cursor + clipboard + game-copy simulator."""

    def __init__(self, *, foreground: bool = True) -> None:
        self.time = 0.0
        self.cursor: tuple[int, int] | None = (50, 50)
        self.foreground = foreground
        self.seq = 1
        self.text = "stale clipboard content"
        self.writes: list[tuple[float, str]] = []
        self.sent: list[tuple[float, tuple[int, int]]] = []
        self.cell_text: dict[tuple[int, int], str] = {}
        self.grid_region: InventoryGridRegion | None = None
        self.grid_cell_text: dict[tuple[int, int], str] = {}
        self.copy_delay = 0.03

    def add_cell(self, x: int, y: int, text: str) -> None:
        self.cell_text[(int(x), int(y))] = text

    def add_grid_cell(self, col: int, row: int, text: str) -> None:
        self.grid_cell_text[(int(col), int(row))] = text

    def send_copy(self) -> bool:
        assert self.cursor is not None
        self.sent.append((self.time, self.cursor))
        if self.grid_region is not None:
            cell = cell_at_point(self.grid_region, self.cursor[0], self.cursor[1])
            text = self.grid_cell_text.get(cell) if cell is not None else None
        else:
            text = self.cell_text.get(self.cursor)
        if text is not None:
            self.writes.append((self.time + self.copy_delay, text))
        return True

    def advance(self, dt: float) -> None:
        self.time += dt
        due = [w for w in self.writes if w[0] <= self.time + 1e-9]
        self.writes = [w for w in self.writes if w[0] > self.time + 1e-9]
        for _at, text in due:
            self.text = text
            self.seq += 1

    def make_scanner(self, **kwargs: Any) -> tuple[InventoryHoverScanner, list[tuple[Any, ...]]]:
        events: list[tuple[Any, ...]] = []
        options: dict[str, Any] = dict(
            clock=lambda: self.time,
            cursor_provider=lambda: self.cursor,
            foreground_checker=lambda: self.foreground,
            send_copy=self.send_copy,
            clipboard_sequence=lambda: self.seq,
            clipboard_text=lambda: self.text,
            parser=_parser,
            on_item=lambda *args: events.append(args),
        )
        options.update(kwargs)
        scanner = InventoryHoverScanner(**options)
        return scanner, events

    def step(self, scanner: InventoryHoverScanner, dt: float = 0.04) -> list[Any]:
        self.advance(dt)
        return scanner.tick()


def _hold(world: FakeWorld, scanner: InventoryHoverScanner, seconds: float) -> list[Any]:
    events: list[Any] = []
    elapsed = 0.0
    while elapsed < seconds - 1e-9:
        dt = min(0.04, seconds - elapsed)
        events.extend(world.step(scanner, dt))
        elapsed += dt
    return events


def test_rapid_mouse_sweep_captures_each_waystone_once_in_order() -> None:
    world = FakeWorld()
    positions = [(150, 100), (230, 100), (310, 100), (390, 100)]
    texts = ["WS:Alpha:15", "WS:Beta:16", "WS:Gamma:17", "WS:Delta:16"]
    for pos, text in zip(positions, texts):
        world.add_cell(pos[0], pos[1], text)

    scanner, events = world.make_scanner()
    scanner.enable()
    # Baseline tick records the starting cursor position (no copy while resting).
    world.step(scanner)
    assert world.sent == []

    captured: list[tuple[str, Any, int, int]] = []
    for pos in positions:
        world.cursor = pos
        captured.extend(_hold(world, scanner, 0.12))
    # Flush the last in-flight copy.
    captured.extend(_hold(world, scanner, 0.20))

    assert [event[1].name for event in captured] == ["Alpha", "Beta", "Gamma", "Delta"]
    assert [event[1].name for event in events] == ["Alpha", "Beta", "Gamma", "Delta"]
    assert [(event[2], event[3]) for event in captured] == positions
    # Every item has a stable distinct key derived from clipboard text.
    keys = [event[0] for event in captured]
    assert len(set(keys)) == 4
    assert all(key.startswith("ws:") for key in keys)
    assert len(world.sent) == 4
    assert scanner.stats.copies_sent == 4
    assert scanner.stats.unique_items == 4
    assert scanner.stats.waystones_captured == 4
    # No duplicate emission on the trailing idle ticks.
    assert len(captured) == 4


def test_duplicate_item_emits_only_when_position_changes() -> None:
    world = FakeWorld()
    world.add_cell(150, 100, "WS:Same:16")
    world.add_cell(220, 100, "Nothing to copy")
    world.add_cell(300, 100, "WS:Same:16")
    world.add_cell(150, 220, "WS:Other:15")

    scanner, events = world.make_scanner()
    scanner.enable()
    world.step(scanner)

    # First capture at (150, 100).
    world.cursor = (150, 100)
    first = _hold(world, scanner, 0.20)
    assert len(first) == 1
    key = first[0][0]
    assert (first[0][2], first[0][3]) == (150, 100)

    # Move away to a non-waystone cell, then back to the exact same position:
    # the same Waystone at the same spot must not be re-emitted.
    world.cursor = (220, 100)
    ignored = _hold(world, scanner, 0.20)
    assert ignored == []
    world.cursor = (150, 100)
    revisited = _hold(world, scanner, 0.20)
    assert revisited == []

    # Another identical Waystone at a different inventory cell: updated position.
    world.cursor = (300, 100)
    moved = _hold(world, scanner, 0.20)
    assert len(moved) == 1
    assert moved[0][0] == key
    assert (moved[0][2], moved[0][3]) == (300, 100)
    assert scanner.stats.unique_items == 1
    assert scanner.stats.waystones_captured == 2

    # Distinct item still captures normally.
    world.cursor = (150, 220)
    other = _hold(world, scanner, 0.20)
    assert len(other) == 1
    assert other[0][1].name == "Other"
    assert other[0][0] != key


def test_resting_cursor_does_not_spam_copies_or_events() -> None:
    world = FakeWorld()
    world.add_cell(150, 100, "WS:Rest:16")
    scanner, events = world.make_scanner()
    scanner.enable()
    world.step(scanner)
    world.cursor = (150, 100)
    _hold(world, scanner, 0.30)
    assert len(events) == 1
    assert len(world.sent) == 1

    # Many idle ticks over 2 seconds: no new copy, no duplicate emit.
    for _ in range(50):
        world.step(scanner, 0.04)
    assert len(events) == 1
    assert len(world.sent) == 1


def test_non_waystone_and_non_game_foreground_are_ignored() -> None:
    world = FakeWorld()
    world.add_cell(160, 110, "Nothing to copy")
    world.add_cell(250, 100, "WS:Valid:16")
    scanner, events = world.make_scanner()
    scanner.enable()
    world.step(scanner)

    # Foreground window is not the game: movement never sends Ctrl+Alt+C.
    world.foreground = False
    world.cursor = (150, 100)
    assert _hold(world, scanner, 0.30) == []
    assert world.sent == []
    assert events == []

    # Back in game: non-waystone copy ("Nothing to copy") is ignored silently.
    world.foreground = True
    world.step(scanner)  # baseline at (150, 100)
    world.cursor = (160, 110)
    _hold(world, scanner, 0.25)
    assert len(world.sent) == 1
    assert events == []
    assert scanner.stats.ignored >= 1

    # Resting on the ignored cell does not retry forever.
    _hold(world, scanner, 0.60)
    assert len(world.sent) == 1
    assert events == []

    # Moving to a real Waystone captures it.
    world.cursor = (250, 100)
    captured = _hold(world, scanner, 0.20)
    assert len(captured) == 1
    assert captured[0][1].name == "Valid"
    assert (captured[0][2], captured[0][3]) == (250, 100)


def test_stale_clipboard_sequence_is_never_emitted_and_times_out() -> None:
    world = FakeWorld()
    # Clipboard already contains valid-looking Waystone text from before.
    world.text = "WS:Stale:16"
    world.seq = 5
    world.add_cell(150, 100, "WS:Fresh:16")
    # Simulate the game not updating the clipboard on the first copy only.
    real_send = world.send_copy
    calls = {"n": 0}

    def flaky_send() -> bool:
        calls["n"] += 1
        if calls["n"] == 1:
            world.sent.append((world.time, world.cursor))  # type: ignore[arg-type]
            return True
        return real_send()

    scanner, events = world.make_scanner(send_copy=flaky_send)
    scanner.enable()
    world.step(scanner)  # t=0.04 baseline at (50, 50)
    world.cursor = (150, 100)
    world.advance(0.01)
    scanner.tick()  # t=0.05: first copy sent (stale clipboard untouched)
    assert len(world.sent) == 1
    # 0.19s later: still under the 0.20s timeout, stale text must NOT emit.
    world.advance(DEFAULT_COPY_TIMEOUT_SEC - 0.01)
    scanner.tick()
    assert events == []
    assert scanner.stats.timeouts == 0
    assert scanner.timeout_streak == 0
    # Just past the timeout: no sequence change => timeout, still no emit.
    world.advance(0.02)
    scanner.tick()
    assert events == []
    assert scanner.stats.timeouts == 1
    assert scanner.timeout_streak == 1
    assert scanner.stats.waystones_captured == 0
    # Before ~idle_retry_sec after the attempt: no idle retry yet.
    world.advance(0.05)
    scanner.tick()
    assert scanner.stats.copies_sent == 1
    # Idle retry ~0.30s after the timed-out attempt: second copy succeeds.
    world.advance(0.05)
    scanner.tick()
    assert scanner.stats.copies_sent == 2
    retried = _hold(world, scanner, 0.15)
    assert scanner.stats.copies_sent == 2
    assert scanner.timeout_streak == 0
    assert [event[1].name for event in events] == ["Fresh"]
    assert len(retried) == 1


def test_movement_during_pending_copy_retries_at_latest_position() -> None:
    world = FakeWorld()
    world.add_cell(150, 100, "WS:First:15")
    world.add_cell(260, 100, "WS:Second:16")
    scanner, events = world.make_scanner()
    scanner.enable()
    world.step(scanner)

    world.cursor = (150, 100)
    world.step(scanner)  # movement > threshold -> send at First
    assert len(world.sent) == 1
    # While First's copy is still settling, cursor moves to Second.
    world.cursor = (260, 100)
    _hold(world, scanner, 0.20)
    # Both captured in order; Second's copy used the latest cursor position.
    assert [event[1].name for event in events] == ["First", "Second"]
    assert world.sent[0][1] == (150, 100)
    assert world.sent[1][1] == (260, 100)
    assert (events[1][2], events[1][3]) == (260, 100)


def test_throttle_interval_and_timeout_retry_on_movement() -> None:
    world = FakeWorld()
    world.add_cell(150, 100, "WS:A:15")
    world.add_cell(260, 100, "WS:B:16")
    scanner, events = world.make_scanner()
    scanner.enable()
    world.step(scanner)  # t=0.04 baseline

    # t=0.05: send for A.
    world.cursor = (150, 100)
    world.advance(0.01)
    scanner.tick()
    assert len(world.sent) == 1
    # t=0.07: move to B while A is still pending (copy lands ~t=0.08).
    world.cursor = (260, 100)
    world.advance(0.02)
    scanner.tick()
    assert len(world.sent) == 1
    # t=0.10: clipboard landed at 0.08 but settle (0.06s after send at 0.05)
    # is not reached yet, so A is not resolved and nothing else is sent.
    world.advance(0.03)  # t=0.10
    scanner.tick()
    assert events == []
    assert len(world.sent) == 1
    # t=0.14: A resolves; throttle (0.09s since t=0.05) now allows B's copy.
    world.advance(0.04)  # t=0.14
    scanner.tick()
    assert [event[1].name for event in events] == ["A"]
    assert len(world.sent) == 2
    assert world.sent[1][1] == (260, 100)
    # Let B's copy settle and capture.
    _hold(world, scanner, 0.12)
    assert [event[1].name for event in events] == ["A", "B"]
    assert scanner.stats.timeouts == 0

    # Now the game stops answering: every copy times out.
    world.send_copy = lambda: (world.sent.append((world.time, world.cursor)), True)[1]  # type: ignore[method-assign]
    world.cursor = (360, 100)
    world.advance(0.03)
    scanner.tick()  # send attempt at (360, 100)
    assert len(world.sent) == 3
    sent_at = world.time
    # Cursor moves while pending; no new copy until the timeout fires.
    world.cursor = (460, 100)
    world.advance(0.10)
    scanner.tick()
    assert len(world.sent) == 3
    world.advance(sent_at + DEFAULT_COPY_TIMEOUT_SEC + 0.01 - world.time)
    scanner.tick()  # timeout here
    assert scanner.stats.timeouts == 1
    # The cursor moved during the pending copy: wait out the late-copy guard so
    # a slow answer cannot be attributed to the new position, then send there.
    assert len(world.sent) == 3
    world.advance(0.26)
    scanner.tick()
    assert len(world.sent) == 4
    assert world.sent[3][1] == (460, 100)
    assert scanner.stats.waystones_captured == 2


def test_disable_stop_reset_and_copy_suppression() -> None:
    world = FakeWorld()
    world.add_cell(150, 100, "WS:One:16")
    scanner, events = world.make_scanner()
    # Disabled scanner ignores everything.
    world.cursor = (50, 50)
    assert scanner.tick() == []
    assert world.sent == []

    scanner.start()
    assert scanner.enabled is True
    world.step(scanner)  # baseline at (50, 50)
    world.cursor = (150, 100)
    world.step(scanner)  # send copy pending
    assert scanner.pending is True
    assert scanner.copy_in_flight_or_recent() is True

    # Disabling cancels pending state cleanly; re-enable keeps seen items.
    scanner.stop()
    assert scanner.enabled is False
    assert scanner.pending is False
    assert scanner.tick() == []
    world.advance(0.1)
    scanner.tick()
    assert events == []

    scanner.enable()
    world.cursor = (50, 50)
    world.step(scanner)  # baseline new cursor position
    world.cursor = (150, 100)
    captured = _hold(world, scanner, 0.20)
    assert len(captured) == 1
    assert scanner.stats.unique_items == 1
    # Recent scanner copy is flagged so the GUI clipboard poller can skip it.
    assert scanner.copy_in_flight_or_recent() is True

    scanner.reset()
    assert scanner.enabled is False
    assert scanner.seen == {}
    assert scanner.stats.copies_sent == 0
    assert scanner.last_observed_text == ""
    # Long after reset, nothing is "recent" anymore.
    world.advance(5.0)
    assert scanner.copy_in_flight_or_recent() is False


def test_dependencies_returning_none_or_raising_do_not_crash() -> None:
    scanner = InventoryHoverScanner(
        clock=lambda: 1.0,
        cursor_provider=lambda: (_ for _ in ()).throw(RuntimeError("cursor")),
        foreground_checker=lambda: True,
        send_copy=lambda: (_ for _ in ()).throw(RuntimeError("send")),
        clipboard_sequence=lambda: 1,
        clipboard_text=lambda: "",
        parser=_parser,
    )
    scanner.enable()
    assert scanner.tick() == []
    assert scanner.stats.errors >= 1

    # No cursor available: harmless no-op.
    scanner2 = InventoryHoverScanner(
        clock=lambda: 1.0,
        cursor_provider=lambda: None,
        foreground_checker=lambda: True,
        send_copy=lambda: None,
        clipboard_sequence=lambda: 1,
        clipboard_text=lambda: "",
        parser=_parser,
    )
    scanner2.enable()
    assert scanner2.tick() == []


def test_derive_marker_key_and_window_matching_helpers() -> None:
    assert derive_marker_key("WS:A:15") == derive_marker_key("  WS:A:15 \r\n")
    assert derive_marker_key("WS:A:15") != derive_marker_key("WS:B:15")
    assert derive_marker_key("", SimpleNamespace(item_id="abc")).startswith("id:abc")
    assert derive_marker_key("", SimpleNamespace(item_id=None, tier=15)).startswith("item:")
    assert window_matches_game("Path of Exile 2", "") is True
    assert window_matches_game("Some window", r"C:\Games\PathOfExile2.exe") is True
    assert window_matches_game("Path of Exile 2", "PathOfExileSteam.exe") is True
    assert window_matches_game("Notepad", r"C:\Windows\notepad.exe") is False
    assert window_matches_game("", "") is False


# ---------------------------------------------------------------------------
# Grid calibration helpers
# ---------------------------------------------------------------------------


def test_default_tunables_are_fast() -> None:
    assert DEFAULT_TICK_MS == 30
    assert DEFAULT_INTERVAL_SEC == pytest.approx(0.09)
    assert DEFAULT_COPY_SETTLE_SEC == pytest.approx(0.06)
    assert DEFAULT_COPY_TIMEOUT_SEC == pytest.approx(0.20)
    assert DEFAULT_IDLE_RETRY_SEC == pytest.approx(0.30)
    assert DEFAULT_MOVE_THRESHOLD_PX == pytest.approx(6.0)


def test_inventory_grid_region_validation_and_defaults() -> None:
    region = InventoryGridRegion(x=100, y=50, width=600, height=300)
    assert (region.cols, region.rows) == (12, 5)
    # Frozen dataclass.
    with pytest.raises(Exception):
        region.x = 5  # type: ignore[misc]

    coerced = InventoryGridRegion(
        x="12.9",  # type: ignore[arg-type]
        y=None,  # type: ignore[arg-type]
        width=-5,
        height=10.7,
        cols=0,
        rows=-4,
    )
    assert (coerced.x, coerced.y) == (12, 0)
    assert (coerced.width, coerced.height) == (0, 10)
    assert (coerced.cols, coerced.rows) == (12, 5)

    custom = InventoryGridRegion(0, 0, 600, 300, cols=6, rows=3)
    assert (custom.cols, custom.rows) == (6, 3)


def test_normalize_inventory_region_accepts_dicts_and_rejects_uncalibrated() -> None:
    assert normalize_inventory_region(None) is None
    assert normalize_inventory_region({}) is None
    assert normalize_inventory_region({"x": 1, "y": 2, "width": 0, "height": 300}) is None
    assert normalize_inventory_region({"x": 1, "y": 2, "width": -600, "height": 300}) is None
    assert normalize_inventory_region({"x": 1, "y": 2, "width": 600, "height": 0}) is None
    assert (
        normalize_inventory_region(
            {"x": 1, "y": 2, "width": 600, "height": 300, "cols": 0, "rows": 5}
        )
        is None
    )
    assert (
        normalize_inventory_region(
            {"x": 1, "y": 2, "width": 600, "height": 300, "cols": 12, "rows": -1}
        )
        is None
    )

    parsed = normalize_inventory_region(
        {"x": "100", "y": "-5", "width": "600", "height": 300}
    )
    assert parsed == InventoryGridRegion(100, -5, 600, 300, 12, 5)

    custom = normalize_inventory_region(
        {"x": 10, "y": 20, "width": 300, "height": 200, "cols": 6, "rows": 4}
    )
    assert custom == InventoryGridRegion(10, 20, 300, 200, 6, 4)

    direct = InventoryGridRegion(0, 0, 600, 300)
    assert normalize_inventory_region(direct) is direct
    assert normalize_inventory_region(InventoryGridRegion(0, 0, 0, 300)) is None
    assert normalize_inventory_region("not-a-region") is None


def test_cell_at_point_and_center_map_exact_cells() -> None:
    region = InventoryGridRegion(x=100, y=100, width=600, height=300)
    # Cell width 50, height 60.
    assert cell_at_point(region, 100, 100) == (0, 0)
    assert cell_at_point(region, 149, 159) == (0, 0)
    assert cell_at_point(region, 150, 160) == (1, 1)
    assert cell_at_point(region, 699, 399) == (11, 4)
    # Right/bottom edges are exclusive.
    assert cell_at_point(region, 700, 100) is None
    assert cell_at_point(region, 100, 400) is None
    assert cell_at_point(region, 99, 100) is None
    assert cell_at_point(region, 100, 99) is None
    assert cell_at_point(None, 100, 100) is None
    assert cell_at_point(region, float("nan"), 100) is None

    assert cell_center(region, 0, 0) == (125, 130)
    assert cell_center(region, 1, 0) == (175, 130)
    assert cell_center(region, 11, 4) == (675, 370)
    # Every cell center maps back to its own cell.
    for col in range(12):
        for row in range(5):
            cx, cy = cell_center(region, col, row)
            assert cell_at_point(region, cx, cy) == (col, row)


def test_cell_key_format() -> None:
    assert cell_key(0, 0) == "cell:0,0"
    assert cell_key(11, 4) == "cell:11,4"
    assert cell_key(3, 2) != cell_key(2, 3)


# ---------------------------------------------------------------------------
# Grid-mode scanner behavior
# ---------------------------------------------------------------------------

GRID = InventoryGridRegion(x=100, y=100, width=600, height=300)


def _grid_world() -> FakeWorld:
    world = FakeWorld()
    world.grid_region = GRID
    return world


def test_grid_scanner_ignores_cursor_outside_and_emits_cell_center_keys() -> None:
    world = _grid_world()
    world.add_grid_cell(0, 0, "WS:One:15")
    scanner, events = world.make_scanner(grid_provider=lambda: GRID)
    scanner.enable()

    world.cursor = (10, 10)  # outside grid
    assert _hold(world, scanner, 0.25) == []
    assert world.sent == []
    assert events == []
    assert scanner.stats.copies_sent == 0

    world.cursor = (110, 110)  # inside cell (0, 0)
    captured = _hold(world, scanner, 0.25)
    assert len(captured) == 1
    key, item, x, y = captured[0]
    assert key == "cell:0,0"
    assert item.name == "One"
    assert (x, y) == cell_center(GRID, 0, 0) == (125, 130)
    assert scanner.stats.copies_sent == 1
    assert scanner.timeout_streak == 0
    assert scanner.last_capture_at is not None
    assert scanner.seen == {"cell:0,0": (125, 130)}

    # Moving within the same, already-captured cell never sends a new copy.
    world.cursor = (140, 140)
    assert _hold(world, scanner, 0.30) == []
    assert len(world.sent) == 1
    assert scanner.stats.copies_sent == 1
    assert scanner.timeout_streak == 0

    # Leaving the grid cancels any pending copy and never copies outside.
    world.cursor = (50, 50)
    assert _hold(world, scanner, 0.25) == []
    assert scanner.stats.copies_sent == 1


def test_grid_identical_items_in_distinct_cells_are_distinct_and_cell_updates() -> None:
    world = _grid_world()
    world.add_grid_cell(0, 0, "WS:Same:16")
    world.add_grid_cell(1, 0, "WS:Same:16")
    scanner, events = world.make_scanner(grid_provider=lambda: GRID)
    scanner.enable()

    world.cursor = (110, 110)  # cell (0, 0)
    first = _hold(world, scanner, 0.25)
    assert len(first) == 1
    assert first[0][0] == "cell:0,0"
    assert (first[0][2], first[0][3]) == cell_center(GRID, 0, 0)

    world.cursor = (170, 110)  # cell (1, 0), identical text
    second = _hold(world, scanner, 0.25)
    assert len(second) == 1
    assert second[0][0] == "cell:1,0"
    assert second[0][1].name == "Same"
    assert (second[0][2], second[0][3]) == cell_center(GRID, 1, 0)
    assert scanner.stats.unique_items == 2
    assert scanner.stats.waystones_captured == 2

    # Re-entering cell (0, 0) with the same text re-checks but does not emit.
    copies_before = scanner.stats.copies_sent
    world.cursor = (110, 110)
    assert _hold(world, scanner, 0.25) == []
    assert scanner.stats.copies_sent == copies_before + 1
    assert scanner.stats.waystones_captured == 2
    assert scanner.stats.unique_items == 2

    # The item in cell (0, 0) changes: same cell key updates and re-emits.
    world.add_grid_cell(0, 0, "WS:Changed:16")
    world.cursor = (10, 10)  # leave grid
    _hold(world, scanner, 0.15)
    world.cursor = (110, 110)  # re-enter cell (0, 0)
    updated = _hold(world, scanner, 0.25)
    assert len(updated) == 1
    key, item, x, y = updated[0]
    assert key == "cell:0,0"
    assert item.name == "Changed"
    assert (x, y) == cell_center(GRID, 0, 0)
    assert scanner.seen["cell:0,0"] == cell_center(GRID, 0, 0)
    assert scanner.stats.unique_items == 2
    assert scanner.stats.waystones_captured == 3


def test_grid_uncaptured_cell_retries_after_movement_within_cell() -> None:
    world = _grid_world()
    world.add_grid_cell(0, 0, "Nothing to copy")
    scanner, events = world.make_scanner(grid_provider=lambda: GRID)
    scanner.enable()

    world.cursor = (110, 110)
    _hold(world, scanner, 0.25)
    assert scanner.stats.copies_sent == 1
    assert events == []
    assert scanner.stats.ignored >= 1

    # Small movement inside the same uncaptured cell (below threshold) does
    # not resend even after the throttle interval.
    world.cursor = (113, 110)
    _hold(world, scanner, 0.25)
    assert scanner.stats.copies_sent == 1

    # Meaningful movement inside the same uncaptured cell allows a retry.
    world.cursor = (122, 110)
    _hold(world, scanner, 0.25)
    assert scanner.stats.copies_sent == 2
    assert events == []


def test_grid_timeout_retry_center_streak_and_last_capture() -> None:
    world = _grid_world()
    world.add_grid_cell(0, 0, "WS:Slow:16")
    real_send = world.send_copy
    state = {"fail": True}

    def flaky_send() -> bool:
        if state["fail"]:
            assert world.cursor is not None
            world.sent.append((world.time, world.cursor))
            return True
        return real_send()

    scanner, events = world.make_scanner(
        grid_provider=lambda: GRID, send_copy=flaky_send
    )
    scanner.enable()
    world.cursor = (110, 110)

    world.advance(0.01)
    scanner.tick()  # send attempt at cell center
    assert scanner.stats.copies_sent == 1
    sent_at = world.time

    world.advance(DEFAULT_COPY_TIMEOUT_SEC + 0.01)
    scanner.tick()  # timeout
    assert scanner.stats.timeouts == 1
    assert scanner.timeout_streak == 1
    assert scanner.stats.waystones_captured == 0
    assert scanner.last_capture_at is None
    assert events == []

    # No retry before the idle retry delay.
    world.advance(DEFAULT_IDLE_RETRY_SEC - (world.time - sent_at) - 0.05)
    scanner.tick()
    assert scanner.stats.copies_sent == 1

    # Idle retry fires; this time the game answers.
    state["fail"] = False
    world.advance(0.10)
    scanner.tick()
    assert scanner.stats.copies_sent == 2
    captured = _hold(world, scanner, 0.15)
    assert len(captured) == 1
    key, item, x, y = captured[0]
    assert key == "cell:0,0"
    assert item.name == "Slow"
    assert (x, y) == cell_center(GRID, 0, 0)
    assert scanner.timeout_streak == 0
    assert scanner.last_capture_at is not None

    # Enable/disable/reset clear the streak as well.  Cell (1, 0) has no
    # clipboard response configured, so its copy times out.
    world.cursor = (170, 110)
    world.advance(0.01)
    scanner.tick()  # send that will time out
    world.advance(DEFAULT_COPY_TIMEOUT_SEC + 0.01)
    scanner.tick()
    assert scanner.stats.timeouts >= 2
    # A copy already worked: a silent slot is just empty, no warning streak.
    assert scanner.timeout_streak == 0
    scanner.disable()
    assert scanner.timeout_streak == 0
    scanner.enable()
    assert scanner.timeout_streak == 0
    scanner.reset()
    assert scanner.timeout_streak == 0
    assert scanner.last_capture_at is None
    assert scanner.seen == {}


def test_grid_provider_none_or_error_behavior() -> None:
    # Explicit grid_provider returning None keeps legacy hash behavior.
    world = FakeWorld()
    world.add_cell(150, 100, "WS:Legacy:15")
    scanner, events = world.make_scanner(grid_provider=lambda: None)
    scanner.enable()
    world.cursor = (50, 50)
    _hold(world, scanner, 0.05)
    world.cursor = (150, 100)
    captured = _hold(world, scanner, 0.25)
    assert len(captured) == 1
    assert captured[0][0].startswith("ws:")
    assert (captured[0][2], captured[0][3]) == (150, 100)

    # A raising grid provider is reported and does not trigger copies.
    broken, broken_events = FakeWorld().make_scanner(
        grid_provider=lambda: (_ for _ in ()).throw(RuntimeError("grid"))
    )
    broken.enable()
    assert broken.tick() == []
    assert broken.stats.errors >= 1
    assert broken_events == []


def test_grid_scanner_visited_cells_tracks_non_waystones_and_resets() -> None:
    world = _grid_world()
    world.add_grid_cell(0, 0, "Nothing to copy")
    world.add_grid_cell(1, 0, "WS:Way:16")
    scanner, events = world.make_scanner(grid_provider=lambda: GRID)
    scanner.enable()
    assert scanner.visited_cells == set()

    # Cursor outside the calibrated region is ignored.
    world.cursor = (50, 50)
    _hold(world, scanner, 0.10)
    assert scanner.visited_cells == set()

    # Entering a non-Waystone cell still marks it visited.
    world.cursor = (110, 110)  # cell (0, 0)
    _hold(world, scanner, 0.15)
    assert scanner.visited_cells == {(0, 0)}
    assert events == []

    # Entering a Waystone cell adds it and captures normally.
    world.cursor = (170, 110)  # cell (1, 0)
    captured = _hold(world, scanner, 0.25)
    assert scanner.visited_cells == {(0, 0), (1, 0)}
    assert len(captured) == 1
    assert captured[0][0] == "cell:1,0"

    # Property returns a defensive copy.
    snapshot = scanner.visited_cells
    snapshot.add((11, 4))
    assert (11, 4) not in scanner.visited_cells

    # Disable and re-enable reset the visited set.
    scanner.disable()
    assert scanner.visited_cells == set()
    scanner.enable()
    world.cursor = (110, 110)
    _hold(world, scanner, 0.10)
    assert scanner.visited_cells == {(0, 0)}

    # Hard reset clears visited cells and seen state.
    scanner.reset()
    assert scanner.visited_cells == set()
    assert scanner.seen == {}
