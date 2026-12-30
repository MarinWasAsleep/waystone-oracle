"""Linux/X11 overlay transparency tests: shape targets wrapper + inner window.

Headless: no real X server, X11 library or Tk display is used.
"""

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
        self.deleted = False

    def find_all(self) -> list[Any]:
        return [item["id"] for item in self.items]

    def type(self, item: Any) -> str:
        return str(self._by_id[item].get("type", ""))

    def bbox(self, item: Any) -> tuple[Any, ...] | None:
        return self._by_id[item].get("bbox")

    def itemcget(self, item: Any, option: str) -> Any:
        return self._by_id[item].get(option, "")

    def winfo_width(self) -> int:
        return 200

    def winfo_height(self) -> int:
        return 100

    def winfo_reqwidth(self) -> int:
        return 200

    def winfo_reqheight(self) -> int:
        return 100

    def delete(self, _tag: str) -> None:
        self.deleted = True


class _FakeWindow:
    def __init__(self, xid: Any = 100) -> None:
        self.xid = xid
        self.idle_calls = 0
        self.attributes_calls: list[tuple[Any, ...]] = []

    def update_idletasks(self) -> None:
        self.idle_calls += 1

    def winfo_id(self) -> Any:
        return self.xid

    def winfo_width(self) -> int:
        return 200

    def winfo_height(self) -> int:
        return 100

    def winfo_reqwidth(self) -> int:
        return 200

    def winfo_reqheight(self) -> int:
        return 100

    def winfo_exists(self) -> bool:
        return True

    def attributes(self, *args: Any) -> None:
        self.attributes_calls.append(tuple(args))


class _FakeBackend:
    def __init__(
        self,
        targets: list[int] | None = None,
        *,
        with_targets: bool = True,
        fail: bool = False,
    ) -> None:
        self._targets = targets
        self.fail = fail
        self.bounding_calls: list[tuple[int, list[tuple[int, int, int, int]]]] = []
        self.empty_calls: list[int] = []
        if with_targets:
            self.window_targets = self._window_targets  # type: ignore[method-assign]

    def _window_targets(self, window_id: int) -> list[int]:
        if self._targets is not None:
            return list(self._targets)
        return [window_id]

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


class _FakeXExt:
    def __init__(self) -> None:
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
        self.calls.append(
            {"display": display, "xid": xid, "kind": kind, "n_rects": n_rects}
        )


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


class _FakeQueryX11(_FakeX11):
    def __init__(
        self,
        chain: dict[int, tuple[int, int, list[int]]],
        *,
        fail: bool = False,
    ) -> None:
        super().__init__()
        self.chain = chain
        self.fail = fail
        self.queried: list[int] = []
        self.freed: list[Any] = []
        self.syncs: list[tuple[Any, bool]] = []
        self._arrays: list[Any] = []

    def XQueryTree(
        self,
        display: Any,
        window: Any,
        root_ptr: Any,
        parent_ptr: Any,
        children_ptr: Any,
        nchildren_ptr: Any,
    ) -> int:
        cur = int(window.value if hasattr(window, "value") else window)
        self.queried.append(cur)
        if self.fail:
            return 0
        root, parent, children = self.chain.get(cur, (1, 0, []))
        ctypes.cast(root_ptr, ctypes.POINTER(ctypes.c_ulong))[0] = root
        ctypes.cast(parent_ptr, ctypes.POINTER(ctypes.c_ulong))[0] = parent
        ctypes.cast(nchildren_ptr, ctypes.POINTER(ctypes.c_uint))[0] = len(children)
        if children:
            array = (ctypes.c_ulong * len(children))(*children)
            self._arrays.append(array)
            ctypes.cast(
                children_ptr, ctypes.POINTER(ctypes.c_void_p)
            )[0] = ctypes.cast(array, ctypes.c_void_p)
        else:
            ctypes.cast(children_ptr, ctypes.POINTER(ctypes.c_void_p))[0] = None
        return 1

    def XFree(self, ptr: Any) -> int:
        self.freed.append(ptr)
        return 0

    def XSync(self, display: Any, discard: Any) -> int:
        self.syncs.append((display, bool(discard)))
        return 0


def _new_backend(
    x11: Any, xext: Any, display: Any = 1001
) -> overlay_mod._X11ShapeBackend:
    backend = overlay_mod._X11ShapeBackend.__new__(overlay_mod._X11ShapeBackend)
    backend._lock = threading.RLock()
    backend._display = display
    backend._x11 = x11
    backend._xext = xext
    return backend


def _rect_canvas() -> _FakeCanvas:
    return _FakeCanvas(
        [
            {
                "id": 1,
                "type": "rectangle",
                "bbox": (10, 10, 60, 40),
                "fill": "#0B1220",
                "width": "1",
            },
            {
                "id": 2,
                "type": "rectangle",
                "bbox": (70, 10, 90, 30),
                "fill": "",
                "width": "2",
            },
        ]
    )


# ---------------------------------------------------------------------------
# Wrapper + inner target application
# ---------------------------------------------------------------------------


def test_canvas_shape_applies_to_wrapper_and_inner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _FakeBackend([900, 100])
    monkeypatch.setattr(overlay_mod, "IS_LINUX", True)
    monkeypatch.setattr(overlay_mod, "IS_WINDOWS", False)
    monkeypatch.setattr(overlay_mod, "_load_x11_shape_backend", lambda: backend)
    win = _FakeWindow(xid=100)
    canvas = _rect_canvas()
    expected = overlay_mod._canvas_shape_rectangles(canvas, 200, 100)

    assert overlay_mod._apply_linux_canvas_shape(win, canvas) is True
    assert [xid for xid, _ in backend.bounding_calls] == [900, 100]
    assert all(rects == expected for _, rects in backend.bounding_calls)
    assert backend.empty_calls == [900, 100]
    assert win.attributes_calls == []


def test_canvas_shape_deduplicates_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _FakeBackend([900, 900, 100, 100])
    monkeypatch.setattr(overlay_mod, "IS_LINUX", True)
    monkeypatch.setattr(overlay_mod, "IS_WINDOWS", False)
    monkeypatch.setattr(overlay_mod, "_load_x11_shape_backend", lambda: backend)
    win = _FakeWindow(xid=100)
    assert overlay_mod._apply_linux_canvas_shape(win, _rect_canvas()) is True
    assert [xid for xid, _ in backend.bounding_calls] == [900, 100]
    assert backend.empty_calls == [900, 100]


def test_canvas_shape_same_wrapper_and_inner_single_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _FakeBackend([100, 100])
    monkeypatch.setattr(overlay_mod, "IS_LINUX", True)
    monkeypatch.setattr(overlay_mod, "IS_WINDOWS", False)
    monkeypatch.setattr(overlay_mod, "_load_x11_shape_backend", lambda: backend)
    win = _FakeWindow(xid=100)
    assert overlay_mod._apply_linux_canvas_shape(win, _rect_canvas()) is True
    assert [xid for xid, _ in backend.bounding_calls] == [100]
    assert backend.empty_calls == [100]


def test_canvas_shape_backend_without_window_targets_compat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _FakeBackend(with_targets=False)
    monkeypatch.setattr(overlay_mod, "IS_LINUX", True)
    monkeypatch.setattr(overlay_mod, "IS_WINDOWS", False)
    monkeypatch.setattr(overlay_mod, "_load_x11_shape_backend", lambda: backend)
    win = _FakeWindow(xid=100)
    assert overlay_mod._apply_linux_canvas_shape(win, _rect_canvas()) is True
    assert [xid for xid, _ in backend.bounding_calls] == [100]
    assert backend.empty_calls == [100]


def test_click_through_applies_input_shape_to_wrapper_and_inner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _FakeBackend([900, 100])
    monkeypatch.setattr(overlay_mod, "IS_LINUX", True)
    monkeypatch.setattr(overlay_mod, "IS_WINDOWS", False)
    monkeypatch.setattr(overlay_mod, "_load_x11_shape_backend", lambda: backend)
    win = _FakeWindow(xid=100)
    overlay_mod.apply_click_through(win)
    assert backend.empty_calls == [900, 100]
    assert backend.bounding_calls == []

    compat = _FakeBackend(with_targets=False)
    monkeypatch.setattr(overlay_mod, "_load_x11_shape_backend", lambda: compat)
    overlay_mod.apply_click_through(_FakeWindow(xid=101))
    assert compat.empty_calls == [101]


def test_canvas_shape_unavailable_uses_alpha_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(overlay_mod, "IS_LINUX", True)
    monkeypatch.setattr(overlay_mod, "IS_WINDOWS", False)
    monkeypatch.setattr(overlay_mod, "_load_x11_shape_backend", lambda: None)
    win = _FakeWindow(xid=100)
    assert overlay_mod._apply_linux_canvas_shape(win, _rect_canvas()) is False
    assert ("-alpha", 0.35) in win.attributes_calls


# ---------------------------------------------------------------------------
# _X11ShapeBackend toplevel resolution
# ---------------------------------------------------------------------------


def test_x11_window_targets_walks_chain_and_frees_children() -> None:
    x11 = _FakeQueryX11(
        {
            100: (1, 200, [300, 301]),
            200: (1, 1, []),
        }
    )
    backend = _new_backend(x11, _FakeXExt(), display=1001)
    assert backend.toplevel_window_id(100) == 200
    assert backend.window_targets(100) == [200, 100]
    assert x11.queried == [100, 200, 100, 200]
    assert len(x11.freed) == 2


def test_x11_window_targets_multiple_levels() -> None:
    x11 = _FakeQueryX11(
        {
            100: (1, 200, []),
            200: (1, 300, []),
            300: (1, 1, []),
        }
    )
    backend = _new_backend(x11, _FakeXExt(), display=1001)
    assert backend.window_targets(100) == [300, 100]


def test_x11_window_targets_failure_and_missing_symbol_fallback() -> None:
    x11 = _FakeQueryX11({}, fail=True)
    backend = _new_backend(x11, _FakeXExt(), display=1001)
    assert backend.toplevel_window_id(100) == 100
    assert backend.window_targets(100) == [100]

    # Fake X11 backend with no XQueryTree (legacy/compat) -> xid unique.
    class _LegacyX11(_FakeX11):
        pass

    legacy = _new_backend(_LegacyX11(), _FakeXExt(), display=1001)
    assert legacy.window_targets(100) == [100]
    assert legacy.toplevel_window_id(100) == 100

    # Parent == root on first query -> already a toplevel.
    root_child = _FakeQueryX11({100: (1, 1, [])})
    assert _new_backend(root_child, _FakeXExt()).window_targets(100) == [100]


def test_x11_window_targets_cycle_terminates() -> None:
    x11 = _FakeQueryX11(
        {
            100: (1, 200, []),
            200: (1, 100, []),
        }
    )
    backend = _new_backend(x11, _FakeXExt(), display=1001)
    # Must not loop forever; falls back to the original xid.
    assert backend.window_targets(100) == [100]
    assert len(x11.queried) <= 65


def test_x11_shape_flushes_syncs_and_sets_bounding_and_input() -> None:
    x11 = _FakeQueryX11({})
    xext = _FakeXExt()
    backend = _new_backend(x11, xext, display=1001)
    assert backend.set_bounding_shape(77, [(0, 0, 10, 10)]) is True
    assert backend.set_empty_input_shape(77) is True
    assert x11.flushes == [1001, 1001]
    assert x11.syncs == [(1001, False), (1001, False)]
    assert [call["kind"] for call in xext.calls] == [
        overlay_mod.SHAPE_BOUNDING,
        overlay_mod.SHAPE_INPUT,
    ]


def test_x11_ensure_display_configures_query_tree_symbols(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeFunc:
        def __init__(self, fn: Any = None) -> None:
            self._fn = fn
            self.argtypes: Any = None
            self.restype: Any = None

        def __call__(self, *args: Any) -> Any:
            return self._fn(*args) if self._fn is not None else 0

    class _DisplayX11:
        def __init__(self) -> None:
            self.XOpenDisplay = _FakeFunc(lambda _name: 1001)
            self.XFlush = _FakeFunc()
            self.XSync = _FakeFunc()
            self.XCloseDisplay = _FakeFunc()
            self.XQueryTree = _FakeFunc()
            self.XFree = _FakeFunc()

    class _DisplayXExt:
        def __init__(self) -> None:
            self.XShapeCombineRectangles = _FakeFunc()

    x11 = _DisplayX11()
    xext = _DisplayXExt()
    monkeypatch.setattr(
        overlay_mod._X11ShapeBackend,
        "_load_library",
        staticmethod(
            lambda names: x11 if names and "X11.so" in names[0] and "Xext" not in names[0] else xext
        ),
    )
    backend = overlay_mod._X11ShapeBackend.__new__(overlay_mod._X11ShapeBackend)
    backend._lock = threading.RLock()
    backend._display = None
    backend._x11 = None
    backend._xext = None
    assert backend._ensure_display() == 1001
    assert x11.XQueryTree.restype is ctypes.c_int
    assert x11.XFree.argtypes == [ctypes.c_void_p]
    assert x11.XFree.restype is ctypes.c_int
    assert x11.XSync.argtypes == [ctypes.c_void_p, ctypes.c_int]
    assert x11.XSync.restype is ctypes.c_int
    assert x11.XFlush.argtypes == [ctypes.c_void_p]


# ---------------------------------------------------------------------------
# Overlay redraw ordering
# ---------------------------------------------------------------------------


def test_stash_redraw_applies_shape_after_drawing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        overlay_mod,
        "_apply_linux_canvas_shape",
        lambda _win, canvas: seen.append(("shape", canvas.deleted)) or True,
    )
    overlay = overlay_mod.StashOverlayWindow.__new__(overlay_mod.StashOverlayWindow)
    overlay.visible = True
    overlay.win = _FakeWindow(xid=100)
    overlay.canvas = _FakeCanvas()
    overlay.stash_cfg = {
        "grid_type": "24x24",
        "width": 632,
        "height": 632,
        "y": 160,
    }
    overlay.tabs = []
    overlay.active_tab = None
    overlay.sell_threshold = 0.0
    overlay.estimates = []
    overlay._header_h = 0
    overlay._redraw_now()
    assert seen == [("shape", True)]


def test_inventory_redraw_applies_shape_after_drawing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        overlay_mod,
        "_apply_linux_canvas_shape",
        lambda _win, canvas: seen.append(("shape", canvas.deleted)) or True,
    )
    overlay = overlay_mod.InventoryOverlayWindow.__new__(
        overlay_mod.InventoryOverlayWindow
    )
    overlay.visible = True
    overlay.win = _FakeWindow(xid=100)
    overlay.canvas = _FakeCanvas()
    overlay.region = None
    overlay.markers = {}
    overlay._canvas_origin = lambda: (0, 0)
    overlay._draw_region_grid = lambda _x, _y: None
    overlay._draw_unvisited_cells = lambda _x, _y: None
    overlay._draw_header = lambda: None
    overlay._redraw_now()
    assert seen == [("shape", True)]
