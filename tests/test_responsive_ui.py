"""Tests headless de l'interface responsive (aucun Tk réel requis)."""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

import pytest

from waystone_oracle import gui as gui_module
from waystone_oracle.gui import (
    FlowFrame,
    center_window_on_screen,
    compute_fitted_window_size,
    wrap_flow_rows,
)


def test_compute_fitted_window_size_common_screens() -> None:
    # Grand écran : on garde la taille désirée (pas plein écran).
    assert compute_fitted_window_size(
        1920, 1080, 1320, 880, min_w=780, min_h=520, margin_w=60, margin_h=120
    ) == (1320, 880)

    # 1366x768 : borné à l'écran avec marges.
    w, h = compute_fitted_window_size(
        1366, 768, 1320, 880, min_w=780, min_h=520, margin_w=60, margin_h=120
    )
    assert (w, h) == (1306, 648)
    assert w <= 1366 and h <= 768

    # 1280x720 : borné à l'écran avec marges.
    w, h = compute_fitted_window_size(
        1280, 720, 1320, 880, min_w=780, min_h=520, margin_w=60, margin_h=120
    )
    assert (w, h) == (1220, 600)

    # 800x600 : borné aux marges par défaut, jamais sous le minimum ici.
    w, h = compute_fitted_window_size(800, 600, 1320, 880)
    assert (w, h) == (720, 480)
    assert w >= 640 and h >= 480

    # Écran 1024x768 avec une fenêtre désirée raisonnable.
    w, h = compute_fitted_window_size(1024, 768, 700, 800, margin_w=80, margin_h=120)
    assert (w, h) == (700, 648)


def test_compute_fitted_window_size_tiny_and_invalid_inputs() -> None:
    # Écran plus petit que le minimum : fallback sûr, positif et <= écran.
    w, h = compute_fitted_window_size(400, 300, 900, 900, min_w=640, min_h=480)
    assert w == 380 and h == 300
    assert 0 < w <= 400 and 0 < h <= 300

    # Écran très petit (<320) : jamais négatif, jamais > écran.
    w, h = compute_fitted_window_size(200, 150, 800, 600)
    assert w == 200 and h == 150

    # Valeurs invalides / non finies -> résultat fini, positif, borné.
    for screen_w, screen_h, desired_w, desired_h in (
        (float("nan"), -1, float("inf"), None),
        (None, "bad", -50, 0),
        (-10, 0, 1320, 880),
        (math.inf, math.inf, math.nan, math.inf),
        (1920, 1080, None, None),
    ):
        w, h = compute_fitted_window_size(
            screen_w, screen_h, desired_w, desired_h  # type: ignore[arg-type]
        )
        assert isinstance(w, int) and isinstance(h, int)
        assert 0 < w <= 1920 and 0 < h <= 1080
        assert w >= 1 and h >= 1

    # Marge négative ou invalide : traitée comme 0 sans dépasser l'écran.
    w, h = compute_fitted_window_size(
        1280, 720, 5000, 5000, margin_w=-100, margin_h="bad"  # type: ignore[arg-type]
    )
    assert w <= 1280 and h <= 720


def test_wrap_flow_rows_basic_and_edge_cases() -> None:
    assert wrap_flow_rows([], 500) == []

    # Tout tient sur une ligne avec hgap.
    assert wrap_flow_rows([50, 50, 50], 200, hgap=10) == [[0, 1, 2]]

    # Retour à la ligne en respectant largeur + hgap.
    rows = wrap_flow_rows([120, 50, 50], 200, hgap=10)
    assert rows == [[0, 1], [2]]

    # Largeur exactement suffisante.
    assert wrap_flow_rows([100, 100], 200, hgap=0) == [[0, 1]]
    assert wrap_flow_rows([100, 100], 199, hgap=0) == [[0], [1]]

    # Élément plus large que la ligne : seul sur sa ligne.
    rows = wrap_flow_rows([300, 40, 40], 100, hgap=5)
    assert rows == [[0], [1, 2]]

    # Un élément plus large au milieu ne partage jamais sa ligne.
    rows = wrap_flow_rows([40, 500, 40], 100, hgap=5)
    assert rows == [[0], [1], [2]]

    # Largeur nulle / négative : une seule ligne, aucun élément perdu.
    assert wrap_flow_rows([10, 20, 30], 0) == [[0, 1, 2]]
    assert wrap_flow_rows([10, 20, 30], -50) == [[0, 1, 2]]


def test_wrap_flow_rows_preserves_every_index_once() -> None:
    widths = [30, 70, 120, 45, 200, 60, 60, 10, 90]
    for avail in (1, 50, 100, 180, 250, 500, 1000):
        for gap in (0, 6, 12):
            rows = wrap_flow_rows(widths, avail, hgap=gap)
            flat = [idx for row in rows for idx in row]
            assert flat == list(range(len(widths)))
            assert all(row for row in rows)
            for row in rows:
                total = sum(widths[i] for i in row) + gap * (len(row) - 1)
                if len(row) == 1:
                    continue
                assert total <= avail


def test_center_window_on_screen_clamps_and_reports_position() -> None:
    class _FakeScreen:
        def __init__(self, w: int, h: int) -> None:
            self._w = w
            self._h = h

        def winfo_screenwidth(self) -> int:
            return self._w

        def winfo_screenheight(self) -> int:
            return self._h

    class _FakeWindow(_FakeScreen):
        def __init__(self, w: int, h: int) -> None:
            super().__init__(w, h)
            self.geometry_spec = ""

        def geometry(self, spec: str) -> None:
            self.geometry_spec = spec

    root = _FakeScreen(1920, 1080)
    win = _FakeWindow(1920, 1080)
    x, y = center_window_on_screen(root, win, 1200, 800)
    assert (x, y) == (360, 140)
    assert win.geometry_spec == "1200x800+360+140"

    # Fenêtre plus grande que l'écran : position jamais négative.
    tiny_root = _FakeScreen(800, 600)
    tiny_win = _FakeWindow(800, 600)
    x, y = center_window_on_screen(tiny_root, tiny_win, 1200, 900)
    assert x == 0 and y == 0
    assert tiny_win.geometry_spec == "1200x900+0+0"


class _FakeFlowChild:
    def __init__(self, req_width: int) -> None:
        self.req_width = req_width
        self.grid_calls: list[dict[str, Any]] = []
        self.gridinfo: dict[str, Any] | None = None
        self.forgotten = 0

    def winfo_reqwidth(self) -> int:
        return self.req_width

    def grid_forget(self) -> None:
        self.forgotten += 1
        self.gridinfo = None

    def grid(self, **kwargs: Any) -> None:
        self.grid_calls.append(dict(kwargs))
        self.gridinfo = dict(kwargs)


def _fake_flow(width_of_parent: int, children: list[_FakeFlowChild], hgap: int = 4, vgap: int = 2) -> Any:
    flow = object.__new__(FlowFrame)
    flow.flow_hgap = hgap
    flow.flow_vgap = vgap
    flow._flow_children = list(children)
    flow._flow_pending = True
    flow._flow_last_width = -1
    flow.winfo_width = lambda: width_of_parent  # type: ignore[method-assign]
    return flow


def test_flowframe_reflow_with_fake_widgets() -> None:
    children = [_FakeFlowChild(w) for w in (60, 60, 60, 120)]
    flow = _fake_flow(150, children, hgap=4, vgap=2)
    FlowFrame._flow_reflow(flow)

    rows: dict[int, list[int]] = {}
    for idx, child in enumerate(children):
        assert child.gridinfo is not None
        assert child.gridinfo["sticky"] == "w"
        assert child.gridinfo["padx"] == (0, 4)
        assert child.gridinfo["pady"] == (0, 2)
        rows.setdefault(int(child.gridinfo["row"]), []).append(idx)
    assert rows == {0: [0, 1], 1: [2], 2: [3]}
    assert flow._flow_pending is False
    assert flow._flow_last_width == 150

    # Reflow plus étroit : chaque enfant est retiré puis replacé, rien de perdu.
    flow.winfo_width = lambda: 70  # type: ignore[method-assign]
    FlowFrame._flow_reflow(flow)
    placed = [idx for child in children for idx in [child.gridinfo is not None]]
    assert all(placed)
    assert len({child.gridinfo["row"] for child in children}) == 4  # 120 et 60 seuls
    # Le plus large (120) reste seul sur sa ligne.
    wide_info = children[3].gridinfo
    same_row = [
        c for c in children if c.gridinfo["row"] == wide_info["row"] and c is not children[3]
    ]
    assert same_row == []


def test_flowframe_add_schedules_reflow_and_returns_widget() -> None:
    flow = object.__new__(FlowFrame)
    flow._flow_children = []
    flow._flow_pending = False
    scheduled: list[Any] = []
    flow.after_idle = lambda cb: scheduled.append(cb) or "after-id"  # type: ignore[method-assign]
    child = _FakeFlowChild(40)
    result = flow.add(child)
    assert result is child
    assert flow._flow_children == [child]
    assert flow._flow_pending is True
    assert scheduled
    # Un second add pendant que le reflow est déjà planifié ne replanifie pas.
    flow.add(_FakeFlowChild(40))
    assert len(scheduled) == 1


def test_gui_source_has_no_fixed_large_geometry_and_uses_responsive_helpers() -> None:
    project = Path(__file__).resolve().parents[1]
    source = (project / "waystone_oracle" / "gui.py").read_text(encoding="utf-8")

    # Aucun appel geometry("NNNxNNN") littéral ne doit subsister.
    assert not re.search(r'\.geometry\(\s*["\']\d+x\d+', source)

    # Anciennes tailles fixes / minsizes trop grands retirés.
    for stale in (
        '"1160x700"',
        '"640x760"',
        '"760x500"',
        '"1040x460"',
        "minsize(980, 600)",
        "minsize(560, 620)",
        "minsize(640, 560)",
    ):
        assert stale not in source

    # Les helpers et le conteneur FlowFrame sont bien présents.
    assert "def compute_fitted_window_size(" in source
    assert "def wrap_flow_rows(" in source
    assert "def center_window_on_screen(" in source
    assert "class FlowFrame(tk.Frame)" in source
    assert "FlowFrame(header" in source
    assert "FlowFrame(self.root" in source
    assert "wraplength=max(" in source
    assert "orient=tk.HORIZONTAL" in source
