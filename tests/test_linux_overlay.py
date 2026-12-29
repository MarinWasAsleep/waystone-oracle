"""Linux/X11 SHAPE overlay tests (no real X server, X11 library or Tk required)."""

from __future__ import annotations

import ctypes
import threading
from typing import Any

import pytest

from waystone_oracle import overlay as overlay_mod


class _FakeCanvas:
    def __init__(self, items: list[dict[str, Any]] | None = None) -> None:
        self.items = list(items or [])
        self._by_id = {item["id"]: item for item in self.items}

    def find_all(self) -> list[Any]:
        return [item["id"] for item in self.items]

    def type(self, item: Any) -> str:
        spec = self._by_id[item]
        if spec.get("type_error"):
            raise RuntimeError("type error")
        return str(spec.get("type", ""))

    def bbox(self, item: Any) -> tuple[Any, ...] | None:
        if item == "all":
            boxes = [
                spec.get("bbox")
                for spec in self.items
                if isinstance(spec.get("bbox"), (tuple, list))
                and len(spec["bbox"]) >= 4
                and all(isinstance(v, (int, float)) for v in spec["bbox"][:4])
            ]
            if not boxes:
                return None
            return (
                min(float(box[0]) for box in boxes),
                min(float(box[1]) for box in boxes),
                max(float(box[2]) for box in boxes),
                max(float(box[3]) for box in boxes),
            )
        spec = self._by_id[item]
        if spec.get("bbox_error"):
            raise RuntimeError("bbox error")
        return spec.get("bbox")

    def itemcget(self, item: Any, option: str) -> Any:
        spec = self._by_id[item]
        if spec.get("cget_error"):
            raise RuntimeError("cget error")
        return spec.get(option, "")


class _FakeWindow:
    def __init__(
        self,
        xid: Any = 123,
        width: int = 200,
        height: int = 100,
        *,
        idle_error: bool = False,
        attributes_error: bool = False,
    ) -> None:
        self.xid = xid
        self.width = width
        self.height = height
        self.idle_error = idle_error
        self.attributes_error = attributes_error
        self.idle_calls = 0
        self.attributes_calls: list[tuple[Any, ...]] = []

    def update_idletasks(self) -> None:
        self.idle_calls += 1
        if self.idle_error:
            raise RuntimeError("idle failed")

    def winfo_id(self) -> Any:
        return self.xid

    def winfo_width(self) -> int:
        return self.width

    def winfo_height(self) -> int:
        return self.height

    def attributes(self, *args: Any) -> None:
        self.attributes_calls.append(tuple(args))
        if self.attributes_error:
            raise RuntimeError("WM refused")


class _FakeBackend:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.bounding_calls: list[tuple[int, list[tuple[int, int, int, int]]]] = []
        self.empty_calls: list[int] = []

    def set_bounding_shape(
        self, window_id: int, rects: list[tuple[int, int, int, int]]
    ) -> bool:
        if self.fail:
            raise RuntimeError("bounding failed")
        self.bounding_calls.append((int(window_id), list(rects)))
        return True

    def set_empty_input_shape(self, window_id: int) -> bool:
        if self.fail:
            raise RuntimeError("input failed")
        self.empty_calls.append(int(window_id))
        return True


class _FakeX11:
    def __init__(self) -> None:
        self.flushes: list[Any] = []
        self.closed: list[Any] = []

    def XFlush(self, display: Any) -> int:
        self.flushes.append(display)
        return 0

    def XCloseDisplay(self, display: Any) -> int:
        self.closed.append(display)
        return 0


class _FakeXExt:
    def __init__(self, *, error: bool = False) -> None:
        self.error = error
        self.calls: list[dict[str, Any]] = []

    def XShapeCombineRectangles(
        self,
        display: Any,
        xid: Any,
        kind: int,
        x_off: int,
        y_off: int,
        rects: Any,
        n_rects: int,
        op: int,
        ordering: int,
    ) -> None:
        if self.error:
            raise RuntimeError("XShapeCombineRectangles failed")
        values: list[tuple[int, int, int, int]] = []
        if rects:
            for i in range(n_rects):
                rect = rects[i]
                values.append((rect.x, rect.y, rect.width, rect.height))
        self.calls.append(
            {
                "display": display,
                "xid": xid,
                "kind": kind,
                "x_off": x_off,
                "y_off": y_off,
                "rects": values,
                "n_rects": n_rects,
                "op": op,
                "ordering": ordering,
            }
        )


def _new_fake_backend(
    fake_x11: _FakeX11, fake_xext: _FakeXExt, display: Any = 1001
) -> overlay_mod._X11ShapeBackend:
    backend = overlay_mod._X11ShapeBackend.__new__(overlay_mod._X11ShapeBackend)
    backend._lock = threading.RLock()
    backend._display = display
    backend._x11 = fake_x11
    backend._xext = fake_xext
    return backend


# ---------------------------------------------------------------------------
# _canvas_shape_rectangles
# ---------------------------------------------------------------------------


def test_canvas_shape_outline_rectangle_returns_four_border_strips() -> None:
    canvas = _FakeCanvas(
        [
            {
                "id": 1,
                "type": "rectangle",
                "bbox": (10, 20, 110, 120),
                "fill": "",
                "width": "2",
            }
        ]
    )
    rects = overlay_mod._canvas_shape_rectangles(canvas, 200, 200)
    assert rects == [
        (10, 20, 100, 2),    # top
        (10, 118, 100, 2),   # bottom
        (10, 22, 2, 96),     # left
        (108, 22, 2, 96),    # right
    ]
    assert (10, 20, 100, 100) not in rects


def test_canvas_shape_outline_width_thickness_fallback_and_small_bbox() -> None:
    # "2.4" -> ceil(2.4)=3, max(2, 3)=3.
    canvas = _FakeCanvas(
        [
            {
                "id": 1,
                "type": "rectangle",
                "bbox": (0, 0, 20, 20),
                "fill": "",
                "width": "2.4",
            }
        ]
    )
    assert overlay_mod._canvas_shape_rectangles(canvas, 200, 200) == [
        (0, 0, 20, 3),
        (0, 17, 20, 3),
        (0, 3, 3, 14),
        (17, 3, 3, 14),
    ]

    # Empty/absent width falls back to 1 -> thickness max(2, 1) = 2.
    canvas = _FakeCanvas(
        [
            {
                "id": 1,
                "type": "rectangle",
                "bbox": (5, 5, 25, 25),
                "fill": "",
                "width": "",
            }
        ]
    )
    assert overlay_mod._canvas_shape_rectangles(canvas, 200, 200) == [
        (5, 5, 20, 2),
        (5, 23, 20, 2),
        (5, 7, 2, 16),
        (23, 7, 2, 16),
    ]

    # Bbox smaller than 2*thickness -> whole bbox instead of four strips.
    canvas = _FakeCanvas(
        [
            {
                "id": 1,
                "type": "rectangle",
                "bbox": (0, 0, 5, 5),
                "fill": "",
                "width": "3",
            }
        ]
    )
    assert overlay_mod._canvas_shape_rectangles(canvas, 200, 200) == [(0, 0, 5, 5)]

    # Polygons and ovals with fill="" behave like outline rectangles.
    for kind in ("polygon", "oval"):
        canvas = _FakeCanvas(
            [
                {
                    "id": 1,
                    "type": kind,
                    "bbox": (10, 10, 30, 26),
                    "fill": "",
                    "width": "1.5",
                }
            ]
        )
        assert overlay_mod._canvas_shape_rectangles(canvas, 200, 200) == [
            (10, 10, 20, 2),
            (10, 24, 20, 2),
            (10, 12, 2, 12),
            (28, 12, 2, 12),
        ]


def test_canvas_shape_filled_text_line_clipping_dedup_and_empty() -> None:
    canvas = _FakeCanvas(
        [
            {
                "id": 1,
                "type": "rectangle",
                "bbox": (10, 10, 50, 30),
                "fill": "#0B1220",
                "width": "1",
            },
            # Exact duplicate must be deduplicated.
            {
                "id": 2,
                "type": "rectangle",
                "bbox": (10, 10, 50, 30),
                "fill": "#0B1220",
                "width": "1",
            },
            {"id": 3, "type": "text", "bbox": (20, 20, 60, 40)},
            # Zero-width line gets expanded by at least 1px on each side.
            {"id": 4, "type": "line", "bbox": (100, 50, 100, 100)},
            # Clipped to the canvas bounds.
            {
                "id": 5,
                "type": "rectangle",
                "bbox": (-10, -5, 50, 40),
                "fill": "#ffffff",
                "width": "1",
            },
            # Completely outside -> ignored.
            {
                "id": 6,
                "type": "rectangle",
                "bbox": (300, 300, 320, 320),
                "fill": "#ffffff",
                "width": "1",
            },
            # Null-size bbox -> ignored.
            {
                "id": 7,
                "type": "rectangle",
                "bbox": (0, 0, 0, 0),
                "fill": "#ffffff",
                "width": "1",
            },
            {"id": 8, "type": "text", "bbox": None},
            {"id": 9, "type": "text", "bbox": (1, 2)},
            {"id": 10, "type": "text", "bbox": (0, 0, 10, 10), "bbox_error": True},
            {"id": 11, "type": "text", "bbox": (0, 0, 10, 10), "type_error": True},
        ]
    )
    rects = overlay_mod._canvas_shape_rectangles(canvas, 200, 200)
    assert rects == [
        (10, 10, 40, 20),
        (20, 20, 40, 20),
        (99, 49, 2, 52),
        (0, 0, 50, 40),
    ]
    assert rects.count((10, 10, 40, 20)) == 1

    # Outline clipped on the left/top edges: off-canvas strips are dropped.
    clipped_outline = _FakeCanvas(
        [
            {
                "id": 1,
                "type": "rectangle",
                "bbox": (-10, 0, 20, 20),
                "fill": "",
                "width": "2",
            }
        ]
    )
    assert overlay_mod._canvas_shape_rectangles(clipped_outline, 200, 200) == [
        (0, 0, 20, 2),
        (0, 18, 20, 2),
        (18, 2, 2, 16),
    ]

    assert overlay_mod._canvas_shape_rectangles(_FakeCanvas(), 200, 200) == []
    assert overlay_mod._canvas_shape_rectangles(_FakeCanvas(), 0, 200) == []
    assert overlay_mod._canvas_shape_rectangles(_FakeCanvas(), 200, 0) == []


def test_canvas_shape_bbox_all_clipping_and_rounding() -> None:
    canvas = _FakeCanvas(
        [
            {
                "id": 1,
                "type": "rectangle",
                "bbox": (10.2, 10.8, 50.1, 40.2),
                "fill": "#0B1220",
            }
        ]
    )
    # floor(x0/y0), ceil(x1/y1) keeps all visible pixels inside the shape.
    assert overlay_mod._canvas_shape_rectangles(canvas, 100, 100) == [
        (10, 10, 41, 31)
    ]


# ---------------------------------------------------------------------------
# Linux apply_click_through / apply_no_activate / _apply_linux_canvas_shape
# ---------------------------------------------------------------------------


def test_apply_click_through_linux_uses_x11_input_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _FakeBackend()
    monkeypatch.setattr(overlay_mod, "IS_LINUX", True)
    monkeypatch.setattr(overlay_mod, "IS_WINDOWS", False)
    monkeypatch.setattr(
        overlay_mod, "_load_x11_shape_backend", lambda: backend
    )
    win = _FakeWindow(xid=321)
    overlay_mod.apply_click_through(win)
    assert win.idle_calls >= 1
    assert backend.empty_calls == [321]
    assert backend.bounding_calls == []

    # Unavailable backend -> silent no-op.
    monkeypatch.setattr(overlay_mod, "_load_x11_shape_backend", lambda: None)
    overlay_mod.apply_click_through(_FakeWindow(xid=322, idle_error=True))


def test_apply_no_activate_linux_sets_tooltip_and_swallow_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(overlay_mod, "IS_LINUX", True)
    monkeypatch.setattr(overlay_mod, "IS_WINDOWS", False)
    win = _FakeWindow()
    overlay_mod.apply_no_activate(win)
    assert win.attributes_calls == [("-type", "tooltip")]

    refused = _FakeWindow(attributes_error=True)
    overlay_mod.apply_no_activate(refused)  # must not raise


def test_apply_linux_canvas_shape_sets_bounding_and_empty_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _FakeBackend()
    monkeypatch.setattr(overlay_mod, "IS_LINUX", True)
    monkeypatch.setattr(overlay_mod, "IS_WINDOWS", False)
    monkeypatch.setattr(
        overlay_mod, "_load_x11_shape_backend", lambda: backend
    )
    win = _FakeWindow(xid=456, width=200, height=100)
    canvas = _FakeCanvas(
        [
            {
                "id": 1,
                "type": "rectangle",
                "bbox": (10, 10, 60, 40),
                "fill": "#0B1220",
                "width": "1",
            },
            {"id": 2, "type": "text", "bbox": (20, 20, 40, 30)},
            {
                "id": 3,
                "type": "rectangle",
                "bbox": (70, 10, 90, 30),
                "fill": "",
                "width": "2",
            },
        ]
    )
    expected = overlay_mod._canvas_shape_rectangles(canvas, 200, 100)
    assert overlay_mod._apply_linux_canvas_shape(win, canvas) is True
    assert win.idle_calls >= 1
    assert backend.bounding_calls == [(456, expected)]
    assert backend.empty_calls == [456]

    # Empty canvas -> empty bounding shape and still click-through.
    backend2 = _FakeBackend()
    monkeypatch.setattr(
        overlay_mod, "_load_x11_shape_backend", lambda: backend2
    )
    assert overlay_mod._apply_linux_canvas_shape(win, _FakeCanvas()) is True
    assert backend2.bounding_calls == [(456, [])]
    assert backend2.empty_calls == [456]


def test_apply_linux_canvas_shape_fallbacks_and_error_swallowing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(overlay_mod, "IS_LINUX", True)
    monkeypatch.setattr(overlay_mod, "IS_WINDOWS", False)

    # Backend unavailable -> silent no-op.
    monkeypatch.setattr(overlay_mod, "_load_x11_shape_backend", lambda: None)
    win = _FakeWindow(xid=10)
    assert overlay_mod._apply_linux_canvas_shape(win, _FakeCanvas()) is False

    # Backend methods raising -> swallowed.
    monkeypatch.setattr(
        overlay_mod, "_load_x11_shape_backend", lambda: _FakeBackend(fail=True)
    )
    canvas = _FakeCanvas(
        [
            {
                "id": 1,
                "type": "rectangle",
                "bbox": (0, 0, 20, 20),
                "fill": "#0B1220",
            }
        ]
    )
    assert overlay_mod._apply_linux_canvas_shape(win, canvas) is True

    # Invalid XID / winfo_id error -> no crash.
    bad_win = _FakeWindow(xid="not-an-int")
    assert overlay_mod._apply_linux_canvas_shape(bad_win, canvas) is False

    # Window dimensions unavailable -> fallback to canvas bbox("all").
    backend = _FakeBackend()
    monkeypatch.setattr(
        overlay_mod, "_load_x11_shape_backend", lambda: backend
    )
    tiny_win = _FakeWindow(xid=789, width=1, height=1)
    assert overlay_mod._apply_linux_canvas_shape(tiny_win, canvas) is True
    assert backend.bounding_calls == [(789, [(0, 0, 20, 20)])]
    assert backend.empty_calls == [789]


def test_x11_shape_available_and_non_linux_paths_do_not_touch_x11(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(overlay_mod, "IS_LINUX", False)
    monkeypatch.setattr(overlay_mod, "IS_WINDOWS", True)
    loader_calls: list[int] = []

    def fail_loader() -> Any:
        loader_calls.append(1)
        raise AssertionError("X11 backend must not be loaded")

    monkeypatch.setattr(overlay_mod, "_load_x11_shape_backend", fail_loader)

    win = _FakeWindow(xid=100)
    canvas = _FakeCanvas(
        [
            {
                "id": 1,
                "type": "rectangle",
                "bbox": (0, 0, 20, 20),
                "fill": "#0B1220",
            }
        ]
    )
    assert overlay_mod._apply_linux_canvas_shape(win, canvas) is False
    assert overlay_mod.x11_shape_available() is False
    assert win.idle_calls == 0

    def raise_win32_hwnd(_widget: Any) -> int:
        raise RuntimeError("no win32 helper in test")

    monkeypatch.setattr(overlay_mod, "_get_win32_hwnd", raise_win32_hwnd)
    overlay_mod.apply_click_through(win)
    overlay_mod.apply_no_activate(win)
    assert loader_calls == []
    assert win.attributes_calls == []

    # IS_LINUX=False and IS_WINDOWS=False -> entirely inert.
    monkeypatch.setattr(overlay_mod, "IS_WINDOWS", False)
    overlay_mod.apply_click_through(win)
    overlay_mod.apply_no_activate(win)
    assert loader_calls == []
    assert win.attributes_calls == []


def test_x11_loader_and_availability_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Real loader returns None without loading libraries when not on Linux.
    monkeypatch.setattr(overlay_mod, "IS_LINUX", False)
    assert overlay_mod._load_x11_shape_backend() is None
    assert overlay_mod.x11_shape_available() is False

    # Availability tracks the loader result when Linux is active.
    monkeypatch.setattr(overlay_mod, "IS_LINUX", True)
    monkeypatch.setattr(overlay_mod, "_load_x11_shape_backend", lambda: object())
    assert overlay_mod.x11_shape_available() is True
    monkeypatch.setattr(overlay_mod, "_load_x11_shape_backend", lambda: None)
    assert overlay_mod.x11_shape_available() is False


# ---------------------------------------------------------------------------
# _X11ShapeBackend behavior with fake ctypes libraries (no real libX11)
# ---------------------------------------------------------------------------


def test_x11_rectangle_struct_layout_and_shape_calls() -> None:
    fields = dict(overlay_mod._XRectangle._fields_)
    assert fields["x"] is ctypes.c_short
    assert fields["y"] is ctypes.c_short
    assert fields["width"] is ctypes.c_ushort
    assert fields["height"] is ctypes.c_ushort
    rect = overlay_mod._XRectangle(1, -2, 30, 40)
    assert (rect.x, rect.y, rect.width, rect.height) == (1, -2, 30, 40)

    fake_x11 = _FakeX11()
    fake_xext = _FakeXExt()
    backend = _new_fake_backend(fake_x11, fake_xext, display=1001)

    assert backend.set_bounding_shape(
        77,
        [
            (10, 20, 30, 40),
            (0, 0, 0, 5),      # zero width -> skipped
            (0, 0, 5, -1),     # negative height -> skipped
            ("bad",),         # malformed -> skipped
        ],
    ) is True
    call = fake_xext.calls[-1]
    assert call["display"] == 1001
    assert call["xid"] == 77
    assert call["kind"] == overlay_mod.SHAPE_BOUNDING
    assert call["x_off"] == 0 and call["y_off"] == 0
    assert call["n_rects"] == 1
    assert call["rects"] == [(10, 20, 30, 40)]
    assert call["op"] == overlay_mod.SHAPE_SET
    assert call["ordering"] == overlay_mod.UNSORTED
    assert fake_x11.flushes == [1001]

    # Empty rectangle list -> explicit empty bounding shape (invisible window).
    assert backend.set_bounding_shape(77, []) is True
    call = fake_xext.calls[-1]
    assert call["kind"] == overlay_mod.SHAPE_BOUNDING
    assert call["n_rects"] == 0
    assert call["rects"] == []

    # Empty input shape -> click-through.
    assert backend.set_empty_input_shape(77) is True
    call = fake_xext.calls[-1]
    assert call["kind"] == overlay_mod.SHAPE_INPUT
    assert call["n_rects"] == 0
    assert call["rects"] == []
    assert call["op"] == overlay_mod.SHAPE_SET
    assert call["ordering"] == overlay_mod.UNSORTED
    assert fake_x11.flushes[-1] == 1001

    # Invalid window ids -> False without calling X11.
    calls_before = len(fake_xext.calls)
    assert backend.set_bounding_shape(0, [(0, 0, 1, 1)]) is False
    assert backend.set_empty_input_shape(-1) is False
    assert backend.set_bounding_shape("not-an-xid", []) is False
    assert len(fake_xext.calls) == calls_before

    # Clamp to XRectangle c_short/c_ushort ranges.
    assert backend.set_bounding_shape(77, [(-40000, 40000, 70000, 5)]) is True
    call = fake_xext.calls[-1]
    assert call["rects"] == [(-32768, 32767, 65535, 5)]


def test_x11_backend_swallows_x11_errors_and_closes_display(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_x11 = _FakeX11()
    fake_xext = _FakeXExt(error=True)
    backend = _new_fake_backend(fake_x11, fake_xext, display=2002)

    assert backend.set_bounding_shape(12, [(0, 0, 10, 10)]) is False
    assert backend.set_empty_input_shape(12) is False
    assert fake_x11.flushes == []

    # Missing display / bad state -> False, never raises.
    backend._display = None
    backend._x11 = None
    backend._xext = None

    def fail_ensure() -> Any:
        raise OSError("no DISPLAY")

    monkeypatch.setattr(backend, "_ensure_display", fail_ensure)
    assert backend.set_bounding_shape(12, [(0, 0, 1, 1)]) is False
    assert backend.set_empty_input_shape(12) is False

    fake_x11_ok = _FakeX11()
    fake_xext_ok = _FakeXExt()
    backend_ok = _new_fake_backend(fake_x11_ok, fake_xext_ok, display=3003)
    backend_ok.close()
    assert fake_x11_ok.closed == [3003]
    assert backend_ok._display is None
    backend_ok.close()  # idempotent
