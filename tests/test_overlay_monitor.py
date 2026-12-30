"""Multi-monitor placement tests for the stash overlay (no real Win32/X11 calls)."""

from __future__ import annotations

from typing import Any

import pytest

from waystone_oracle import overlay as overlay_mod
from waystone_oracle.overlay import (
    StashOverlayWindow,
    choose_monitor_for_point,
    choose_monitor_for_rect,
    detect_game_monitor,
    list_monitors,
    map_stash_geometry_to_monitor,
    monitor_metadata_for_rect,
    rect_intersection_area,
)

MONITOR_A = (0, 0, 1920, 1080)
MONITOR_B = (1920, 0, 1920, 1080)
MONITOR_LEFT = (-1920, 0, 1920, 1080)


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_rect_intersection_area_overlap_disjoint_and_invalid() -> None:
    assert rect_intersection_area((0, 0, 100, 100), (50, 50, 100, 100)) == 2500
    assert rect_intersection_area((0, 0, 100, 100), (100, 0, 100, 100)) == 0
    assert rect_intersection_area((0, 0, 100, 100), (200, 200, 50, 50)) == 0
    assert rect_intersection_area((0, 0, 100, 100), (0, 0, -10, 50)) == 0
    assert rect_intersection_area((0, 0, 100, 100), (1, 2)) == 0  # type: ignore[arg-type]
    assert rect_intersection_area((-1920, 0, 1920, 1080), (-1900, 0, 100, 100)) == 10000


def test_choose_monitor_for_point_and_rect_side_by_side_and_negative_origin() -> None:
    monitors = [MONITOR_A, MONITOR_B]
    assert choose_monitor_for_point(10, 10, monitors) == MONITOR_A
    assert choose_monitor_for_point(2000, 50, monitors) == MONITOR_B
    assert choose_monitor_for_point(-1, 10, monitors) is None
    assert choose_monitor_for_point(10, 10, []) is None
    assert choose_monitor_for_point(10, 10, None) is None
    assert choose_monitor_for_point(10, 10, [("bad",)]) is None  # type: ignore[list-item]

    # A rectangle crossing the boundary belongs to the monitor it overlaps most.
    assert choose_monitor_for_rect((1800, 100, 400, 300), monitors) == MONITOR_B
    assert choose_monitor_for_rect((1700, 100, 400, 300), monitors) == MONITOR_A
    # Completely outside but centred on the left monitor's area / nearest monitor.
    assert choose_monitor_for_rect((-1900, 100, 100, 100), [MONITOR_LEFT, MONITOR_A]) == MONITOR_LEFT
    assert choose_monitor_for_rect((10, 10, 50, 50), []) is None
    assert choose_monitor_for_rect((10, 10, 50, 50), None) is None

    left_monitors = [MONITOR_LEFT, MONITOR_A]
    assert choose_monitor_for_point(-100, 50, left_monitors) == MONITOR_LEFT
    assert choose_monitor_for_rect((-100, 50, 200, 200), left_monitors) == MONITOR_LEFT


def test_map_stash_geometry_same_monitor_and_translation() -> None:
    stash = {
        "x": 100,
        "y": 200,
        "width": 300,
        "height": 400,
        "monitor_x": 0,
        "monitor_y": 0,
        "monitor_width": 1920,
        "monitor_height": 1080,
    }
    assert map_stash_geometry_to_monitor(stash, MONITOR_A, [MONITOR_A, MONITOR_B]) == (
        100,
        200,
        300,
        400,
    )
    assert map_stash_geometry_to_monitor(
        {"x": 100, "y": 200, "width": 300, "height": 400},
        MONITOR_B,
        [MONITOR_A, MONITOR_B],
    ) == (2020, 200, 300, 400)

    # Same geometry from the negative left monitor to the right monitor.
    assert map_stash_geometry_to_monitor(
        {"x": -1820, "y": 200, "width": 300, "height": 400},
        MONITOR_B,
        [MONITOR_LEFT, MONITOR_A, MONITOR_B],
    ) == (2020, 200, 300, 400)


def test_map_stash_geometry_clamps_and_handles_different_resolutions() -> None:
    monitor_small = (1920, 0, 1000, 700)
    monitors = [MONITOR_A, monitor_small]

    # x translated past the right edge of the target monitor -> clamped.
    assert map_stash_geometry_to_monitor(
        {"x": 1750, "y": 200, "width": 300, "height": 400},
        monitor_small,
        monitors,
    ) == (1920 + 1000 - 300, 200, 300, 400)

    # x translated past the left edge -> clamped to the target monitor's left.
    assert map_stash_geometry_to_monitor(
        {"x": -200, "y": 200, "width": 300, "height": 400},
        monitor_small,
        monitors,
    ) == (1920, 200, 300, 400)

    # Larger size than the target monitor is bounded to the monitor size.
    assert map_stash_geometry_to_monitor(
        {"x": 10, "y": 20, "width": 1500, "height": 1200},
        monitor_small,
        monitors,
    ) == (1920, 0, 1000, 700)

    # Tiny target monitor still enforces the 120px minimum without crashing.
    tiny = (1920, 0, 100, 100)
    assert map_stash_geometry_to_monitor(
        {"x": 10, "y": 20, "width": 300, "height": 300},
        tiny,
        [MONITOR_A, tiny],
    ) == (1920, 0, 120, 120)


def test_map_stash_geometry_none_and_inference_and_metadata_priority() -> None:
    # Target None -> original (minimum size applied as usual).
    assert map_stash_geometry_to_monitor(
        {"x": 100, "y": 200, "width": 300, "height": 400},
        None,
        [MONITOR_A, MONITOR_B],
    ) == (100, 200, 300, 400)

    # Source cannot be inferred -> original coordinates preserved.
    assert map_stash_geometry_to_monitor(
        {"x": 100, "y": 200, "width": 300, "height": 400},
        MONITOR_B,
        [],
    ) == (100, 200, 300, 400)
    assert map_stash_geometry_to_monitor(
        {"x": 100, "y": 200, "width": 300, "height": 400},
        MONITOR_B,
        None,
    ) == (100, 200, 300, 400)

    # Invalid values fall back to defaults (16/160/632/632, min 120).
    assert map_stash_geometry_to_monitor(
        {"x": "oops", "y": None, "width": "bad", "height": 40},
        None,
        None,
    ) == (16, 160, 632, 120)

    # Source inferred via monitors: stash on B, target A.
    assert map_stash_geometry_to_monitor(
        {"x": 2000, "y": 100, "width": 200, "height": 200},
        MONITOR_A,
        [MONITOR_A, MONITOR_B],
    ) == (80, 100, 200, 200)

    # Explicit metadata wins over monitor inference: stash x=300 would be A by
    # inference (same as target -> unchanged 300), but metadata says B, so the
    # translation lands far left of target A and gets clamped to 0.
    stash_meta = {
        "x": 300,
        "y": 200,
        "width": 300,
        "height": 300,
        "monitor_x": 1920,
        "monitor_y": 0,
        "monitor_width": 1920,
        "monitor_height": 1080,
    }
    assert map_stash_geometry_to_monitor(
        stash_meta, MONITOR_A, [MONITOR_A, MONITOR_B]
    ) == (0, 200, 300, 300)

    # Invalid metadata (zero width) is ignored; monitors inference is used.
    invalid_meta = {
        "x": 2000,
        "y": 100,
        "width": 200,
        "height": 200,
        "monitor_x": 0,
        "monitor_y": 0,
        "monitor_width": 0,
        "monitor_height": 1080,
    }
    assert map_stash_geometry_to_monitor(
        invalid_meta, MONITOR_A, [MONITOR_A, MONITOR_B]
    ) == (80, 100, 200, 200)


def test_monitor_metadata_for_rect() -> None:
    assert monitor_metadata_for_rect((2000, 100, 400, 300), [MONITOR_A, MONITOR_B]) == {
        "monitor_x": 1920,
        "monitor_y": 0,
        "monitor_width": 1920,
        "monitor_height": 1080,
    }
    assert monitor_metadata_for_rect((10, 10, 100, 100), []) is None
    assert monitor_metadata_for_rect((10, 10, 100, 100), None) is None


# ---------------------------------------------------------------------------
# Monitor listing and game detection seams
# ---------------------------------------------------------------------------


def test_list_monitors_fallback_and_xrandr_parsing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(overlay_mod, "IS_WINDOWS", False)
    monkeypatch.setattr(overlay_mod, "IS_LINUX", False)

    class _Root:
        def winfo_screenwidth(self) -> int:
            return 1600

        def winfo_screenheight(self) -> int:
            return 900

    assert list_monitors(_Root()) == [(0, 0, 1600, 900)]
    assert list_monitors(None) == [(0, 0, 1280, 800)]

    class _BadRoot:
        def winfo_screenwidth(self) -> int:
            raise RuntimeError("no display")

        def winfo_screenheight(self) -> int:
            return 0

    assert list_monitors(_BadRoot()) == [(0, 0, 1280, 800)]

    output = (
        "Monitors: 2\n"
        " 0: +*DP-1 1920/527x1080/296+0+0  DP-1\n"
        " 1: +HDMI-1 1920/527x1080/296+-1920+0  HDMI-1\n"
    )
    assert overlay_mod._parse_xrandr_monitors(output) == [
        (0, 0, 1920, 1080),
        (-1920, 0, 1920, 1080),
    ]
    assert overlay_mod._parse_xrandr_monitors("garbage") == []


def test_detect_game_monitor_foreground_window_on_second_monitor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monitors = [MONITOR_A, MONITOR_B]
    monkeypatch.setattr(
        overlay_mod,
        "enumerate_game_windows",
        lambda: [((2020, 100, 800, 600), True)],
    )
    assert detect_game_monitor(None, monitors) == MONITOR_B

    # Background game window: choose the one with the best monitor intersection.
    monkeypatch.setattr(
        overlay_mod,
        "enumerate_game_windows",
        lambda: [
            ((100, 100, 200, 200), False),
            ((2000, 100, 500, 500), False),
        ],
    )
    assert detect_game_monitor(None, monitors) == MONITOR_B

    # No game window -> None, even if monitors are available.
    monkeypatch.setattr(overlay_mod, "enumerate_game_windows", lambda: [])
    assert detect_game_monitor(None, monitors) is None

    # Invalid window entries and errors never raise.
    monkeypatch.setattr(
        overlay_mod, "enumerate_game_windows", lambda: [("bad", True)]
    )
    assert detect_game_monitor(None, monitors) is None


def test_detect_game_monitor_uses_list_monitors_when_not_supplied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []

    def fake_list(root: Any = None) -> list[tuple[int, int, int, int]]:
        calls.append(root)
        return [MONITOR_A, MONITOR_B]

    monkeypatch.setattr(overlay_mod, "list_monitors", fake_list)
    monkeypatch.setattr(
        overlay_mod,
        "enumerate_game_windows",
        lambda: [((2020, 100, 800, 600), True)],
    )
    marker = object()
    assert detect_game_monitor(marker) == MONITOR_B
    assert calls == [marker]

    # monitors supplied skips list_monitors entirely.
    calls.clear()
    assert detect_game_monitor(marker, [MONITOR_A, MONITOR_B]) == MONITOR_B
    assert calls == []


# ---------------------------------------------------------------------------
# StashOverlayWindow._apply_geometry integration (fake window, no Tk display)
# ---------------------------------------------------------------------------


class _FakeWin:
    def __init__(self) -> None:
        self.geometries: list[str] = []

    def winfo_exists(self) -> bool:
        return True

    def geometry(self, value: str) -> None:
        self.geometries.append(value)


def _make_fake_overlay(stash_cfg: dict[str, Any]) -> StashOverlayWindow:
    overlay = object.__new__(StashOverlayWindow)
    overlay.root = object()
    overlay.stash_cfg = dict(stash_cfg)
    overlay.win = _FakeWin()  # type: ignore[assignment]
    overlay.canvas = None
    overlay.tabs = ["Waystones"]
    overlay._last_geometry = None
    overlay._target_monitor = None
    overlay._header_h = None
    overlay._monitor_after_id = None
    return overlay


def _patch_overlay_seams(
    monkeypatch: pytest.MonkeyPatch,
    monitors: list[tuple[int, int, int, int]],
    target: tuple[int, int, int, int] | None,
) -> Any:
    monkeypatch.setattr(overlay_mod, "IS_WINDOWS", False)
    monkeypatch.setattr(overlay_mod, "IS_LINUX", False)
    monkeypatch.setattr(overlay_mod, "list_monitors", lambda root=None: list(monitors))
    monkeypatch.setattr(
        overlay_mod,
        "detect_game_monitor",
        lambda root=None, monitors=None: target,
    )
    monkeypatch.setattr(overlay_mod, "apply_click_through", lambda window: None)
    return overlay_mod.detect_game_monitor


def test_apply_geometry_maps_to_game_monitor(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_overlay_seams(monkeypatch, [MONITOR_A, MONITOR_B], MONITOR_B)
    overlay = _make_fake_overlay(
        {"x": 100, "y": 200, "width": 300, "height": 300}
    )
    overlay._apply_geometry()
    # mapped x=2020, y=200, header 18 -> win_y=182
    assert overlay._last_geometry == "300x318+2020+182"
    assert overlay.win.geometries[-1] == "300x318+2020+182"
    assert overlay._target_monitor == MONITOR_B


def test_apply_geometry_negative_monitor_origin_header(monkeypatch: pytest.MonkeyPatch) -> None:
    monitors = [MONITOR_LEFT, MONITOR_A]
    _patch_overlay_seams(monkeypatch, monitors, MONITOR_LEFT)
    overlay = _make_fake_overlay(
        {"x": 100, "y": 200, "width": 300, "height": 300}
    )
    overlay._apply_geometry()
    # source A -> target left: x = -1920 + 100 = -1820, y = 200
    assert overlay._last_geometry == "300x318+-1820+182"

    # Monitor above the primary one: header decided from local y (200 >= 18).
    above = (0, -1080, 1920, 1080)
    _patch_overlay_seams(monkeypatch, [MONITOR_A, above], above)
    overlay2 = _make_fake_overlay(
        {"x": 100, "y": 200, "width": 300, "height": 300}
    )
    overlay2._apply_geometry()
    # mapped y = -1080 + 200 = -880; win_y = max(-1080, -880 - 18) = -898
    assert overlay2._last_geometry == "300x318+100+-898"
    assert overlay2._header_h == StashOverlayWindow.HEADER_H

    # Near the top edge of the target monitor: no room for the header.
    overlay3 = _make_fake_overlay(
        {"x": 100, "y": 5, "width": 300, "height": 300}
    )
    overlay3._apply_geometry()
    # mapped y = -1080 + 5 = -1075; local_y=5 < 18 -> header 0
    assert overlay3._last_geometry == "300x300+100+-1075"
    assert overlay3._header_h == 0


def test_apply_geometry_fallback_when_no_game_detected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_overlay_seams(monkeypatch, [MONITOR_A, MONITOR_B], None)
    overlay = _make_fake_overlay(
        {"x": 10, "y": 160, "width": 840, "height": 840}
    )
    overlay._apply_geometry()
    # Original mono-screen behavior: header grows upward, y clamps at 0.
    assert overlay._last_geometry == "840x858+10+142"
    assert overlay._target_monitor is None

    overlay_y5 = _make_fake_overlay(
        {"x": 10, "y": 5, "width": 240, "height": 240}
    )
    overlay_y5._apply_geometry()
    assert overlay_y5._last_geometry == "240x240+10+5"


def test_refresh_monitor_reapplies_geometry_only_on_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state: dict[str, Any] = {"target": MONITOR_A}
    _patch_overlay_seams(monkeypatch, [MONITOR_A, MONITOR_B], MONITOR_A)
    monkeypatch.setattr(
        overlay_mod,
        "detect_game_monitor",
        lambda root=None, monitors=None: state["target"],
    )
    overlay = _make_fake_overlay(
        {"x": 100, "y": 200, "width": 300, "height": 300}
    )
    overlay._apply_geometry()
    assert overlay._last_geometry == "300x318+100+182"

    # Same target -> unchanged.
    assert overlay.refresh_monitor() is False
    assert overlay._last_geometry == "300x318+100+182"

    # Game moves to second monitor -> geometry translated.
    state["target"] = MONITOR_B
    assert overlay.refresh_monitor() is True
    assert overlay._last_geometry == "300x318+2020+182"

    # Stable again after the move.
    assert overlay.refresh_monitor() is False
