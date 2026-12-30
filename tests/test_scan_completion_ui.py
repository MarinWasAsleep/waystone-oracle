"""Headless tests for the unmistakable scan-completion UI state."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from waystone_oracle.gui import (
    WaystoneOracleApp,
    format_scan_all_completion_summary,
    format_scan_banner,
    format_scan_completion_summary,
)


class _Var:
    def __init__(self, value: str = "") -> None:
        self.value = value

    def set(self, value: Any) -> None:
        self.value = str(value)

    def get(self) -> str:
        return self.value


class _Widget:
    def __init__(self) -> None:
        self.options: dict[str, Any] = {}

    def configure(self, **kwargs: Any) -> None:
        self.options.update(kwargs)


class _Root:
    def __init__(self, title: str = "WaystoneOracle") -> None:
        self._title = title

    def title(self, value: str | None = None) -> str:
        if value is not None:
            self._title = str(value)
        return self._title


class _Toast:
    def __init__(self, exc: Exception | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.exc = exc

    def show_notice(
        self,
        title: str,
        lines: list[str],
        duration_ms: int = 12000,
        color: str = "#38BDF8",
        **_kwargs: Any,
    ) -> None:
        if self.exc is not None:
            raise self.exc
        self.calls.append(
            {
                "title": title,
                "lines": list(lines),
                "duration_ms": duration_ms,
                "color": color,
            }
        )


def _make_app(
    *,
    estimates: list[Any] | None = None,
    last_scan_at: float | None = None,
    restored: bool = False,
    toast: Any = "default",
) -> Any:
    import time

    app = object.__new__(WaystoneOracleApp)
    app.root = _Root()
    app._base_window_title = "WaystoneOracle Test"
    app.var_status = _Var()
    app.var_scan_banner = _Var()
    app._lbl_scan_banner = _Widget()
    app._banner_frame = _Widget()
    app._last_banner_text = None
    app._busy = False
    app._busy_action = None
    app._last_scan_restored = restored
    app._last_scan_at = (
        time.time() - 30.0 if last_scan_at is None and not restored else last_scan_at
    )
    app._last_scan_tab = "~price 1"
    app._active_tab = "~price 1"
    app.estimates = list(estimates or [])
    app._scan_completion_at = None
    app._scan_all_failures = []
    app.config = {}
    if toast == "default":
        app.toast = _Toast()
    elif toast == "absent":
        if hasattr(app, "toast"):
            delattr(app, "toast")
    else:
        app.toast = toast
    return app


def _est(unverified: bool) -> Any:
    return SimpleNamespace(unverified=unverified)


def test_format_scan_banner_finished_is_prominent() -> None:
    now = 1000.0
    banner = format_scan_banner(
        in_progress=False,
        restored=False,
        last_scan_at=now - 900.0,
        now=now,
        tab="~price 1",
        count=3,
        unverified=2,
        finished=True,
    )
    assert banner.startswith("✅ ANALYSE TERMINÉE")
    assert "3 Waystone(s)" in banner
    assert "onglet « ~price 1 »" in banner
    assert "il y a 15 min" in banner
    assert "2 peu fiable(s)" in banner

    reliable = format_scan_banner(
        in_progress=False,
        restored=False,
        last_scan_at=now - 45.0,
        now=now,
        tab="~price 1",
        count=4,
        unverified=0,
        finished=True,
    )
    assert reliable.startswith("✅ ANALYSE TERMINÉE")
    assert "0 peu fiable" in reliable
    assert "il y a 45s" in reliable

    empty = format_scan_banner(
        in_progress=False,
        restored=False,
        last_scan_at=now - 10.0,
        now=now,
        tab="~price 2",
        count=0,
        unverified=0,
        finished=True,
    )
    assert empty.startswith("✅ ANALYSE TERMINÉE")
    assert "aucun Waystone" in empty
    assert "onglet « ~price 2 »" in empty
    assert "il y a 10s" in empty


def test_format_scan_banner_default_keeps_legacy_strings() -> None:
    now = 1000.0
    kwargs = dict(
        in_progress=False,
        restored=False,
        last_scan_at=now - 30.0,
        now=now,
        tab="~price 1",
        count=4,
        unverified=0,
    )
    legacy = format_scan_banner(**kwargs)
    explicit_false = format_scan_banner(**kwargs, finished=False)
    assert legacy == explicit_false
    assert legacy.startswith("Dernière analyse")
    assert "4 Waystone(s)" in legacy
    assert "il y a 30s" in legacy
    assert "0 peu fiable" in legacy

    progressed = format_scan_banner(
        in_progress=True,
        restored=False,
        last_scan_at=now - 30.0,
        now=now,
        tab="~price 1",
        count=4,
        unverified=0,
        finished=True,
    )
    assert progressed == "Analyse en cours — onglet « ~price 1 »..."

    restored = format_scan_banner(
        in_progress=False,
        restored=True,
        last_scan_at=now - 30.0,
        now=now,
        tab="~price 1",
        count=4,
        unverified=0,
        finished=True,
    )
    assert restored.startswith("Analyse restaurée")
    assert "✅" not in restored

    no_scan = format_scan_banner(
        in_progress=False,
        restored=False,
        last_scan_at=None,
        now=now,
        tab="",
        count=0,
        unverified=0,
        finished=True,
    )
    assert no_scan.startswith("Aucune analyse en mémoire")


def test_completion_summary_helpers() -> None:
    assert (
        format_scan_completion_summary("~price 1", 5, 2)
        == "Onglet « ~price 1 » : 5 Waystone(s) classée(s) (2 peu fiable(s))."
    )
    zero = format_scan_completion_summary("~price 1", 0, 0)
    assert "~price 1" in zero
    assert "0 Waystone(s)" in zero
    assert "(0 peu fiable(s))" in zero
    no_tab = format_scan_completion_summary("", 0, 0)
    assert "«  »" not in no_tab
    assert "0 Waystone(s)" in no_tab

    assert format_scan_all_completion_summary(3, 3, 0, False) == (
        "✅ Analyse terminée",
        "3/3 onglet(s) analysé(s)",
    )
    title, text = format_scan_all_completion_summary(2, 3, 1, False)
    assert title == "⚠ Analyse terminée avec erreurs"
    assert "2/3 onglet(s) analysé(s)" in text
    assert "1 erreur(s)" in text
    title, text = format_scan_all_completion_summary(2, 4, 0, True)
    assert title == "Analyse annulée"
    assert "2/4 onglet(s) analysé(s)" in text
    title_c, text_c = format_scan_all_completion_summary(1, 4, 2, True)
    assert title_c == "Analyse annulée"
    assert "1/4" in text_c and "2 erreur(s)" in text_c


def test_single_tab_notification_sets_banner_title_status_and_toast() -> None:
    app = _make_app()
    app._notify_scan_finished(
        tab="~price 1",
        estimates=[_est(False), _est(True), _est(True)],
        all_tabs=False,
    )

    assert app._scan_completion_at is not None
    assert app.root.title().startswith("✅ ")
    assert "WaystoneOracle Test" in app.root.title()
    assert app.var_scan_banner.value.startswith("✅ ANALYSE TERMINÉE")
    assert "3 Waystone(s)" in app.var_scan_banner.value
    assert "2 peu fiable(s)" in app.var_scan_banner.value
    assert app._banner_frame.options["bg"] == "#14532D"
    assert app._lbl_scan_banner.options["bg"] == "#14532D"
    assert app._lbl_scan_banner.options["fg"] == "#DCFCE7"
    assert app.var_status.value.startswith("✅ Analyse terminée")
    assert "~price 1" in app.var_status.value

    assert len(app.toast.calls) == 1
    call = app.toast.calls[0]
    assert call["title"] == "✅ Analyse terminée"
    assert call["duration_ms"] == 6000
    assert call["color"] == "#22C55E"
    assert call["lines"]
    joined = " ".join(call["lines"])
    assert "~price 1" in joined
    assert "3 Waystone(s)" in joined
    assert "consulter" in joined


def test_single_tab_zero_waystones_and_all_tabs_variants() -> None:
    app = _make_app()
    app._notify_scan_finished(tab="~price 1", estimates=[], all_tabs=False)
    assert "✅ ANALYSE TERMINÉE" in app.var_scan_banner.value
    assert "aucun Waystone" in app.var_scan_banner.value
    assert app.var_status.value.startswith("✅ Analyse terminée")
    assert app.toast.calls[-1]["color"] == "#22C55E"
    assert "0 Waystone(s)" in " ".join(app.toast.calls[-1]["lines"])

    app._notify_scan_finished(all_tabs=True, completed=3, total=3, failed=0, cancelled=False)
    assert app.toast.calls[-1]["title"] == "✅ Analyse terminée"
    assert app.toast.calls[-1]["color"] == "#22C55E"
    assert "3/3 onglet(s) analysé(s)" in " ".join(app.toast.calls[-1]["lines"])
    assert app.var_status.value.startswith("✅ Analyse terminée")
    assert "✅ ANALYSE TERMINÉE" in app.var_scan_banner.value

    app._notify_scan_finished(all_tabs=True, completed=2, total=3, failed=1, cancelled=False)
    assert app.toast.calls[-1]["title"] == "⚠ Analyse terminée avec erreurs"
    assert app.toast.calls[-1]["color"] == "#F59E0B"
    assert app.var_status.value.startswith("⚠ Analyse terminée")
    assert "1 erreur(s)" in app.var_status.value
    assert app.root.title().startswith("✅ ")

    app._notify_scan_finished(all_tabs=True, completed=1, total=3, failed=0, cancelled=True)
    assert app.toast.calls[-1]["title"] == "Analyse annulée"
    assert app.toast.calls[-1]["color"] == "#F59E0B"
    assert app.var_status.value.startswith("Analyse annulée")
    assert "1/3" in app.var_status.value


def test_clear_scan_completion_state_restores_title_and_normal_banner() -> None:
    app = _make_app()
    app._notify_scan_finished(tab="~price 1", estimates=[_est(False)], all_tabs=False)
    assert app._scan_completion_at is not None

    app._clear_scan_completion_state()
    assert app._scan_completion_at is None
    assert app.root.title() == "WaystoneOracle Test"
    assert app._banner_frame.options["bg"] == "#1E293B"
    assert app._lbl_scan_banner.options["bg"] == "#1E293B"
    assert app._lbl_scan_banner.options["fg"] == "#FDE68A"
    assert app.var_scan_banner.value.startswith("Dernière analyse")
    assert "✅ ANALYSE TERMINÉE" not in app.var_scan_banner.value


def test_update_scan_banner_direct_green_and_in_progress_styles() -> None:
    app = _make_app(estimates=[_est(True)])
    app._last_scan_at = 1.0
    app._scan_completion_at = 2.0
    app._update_scan_banner()
    assert app.var_scan_banner.value.startswith("✅ ANALYSE TERMINÉE")
    assert "1 peu fiable(s)" in app.var_scan_banner.value
    assert app._lbl_scan_banner.options["fg"] == "#DCFCE7"
    assert app._banner_frame.options["bg"] == "#14532D"

    app._busy = True
    app._busy_action = "scan"
    app._last_banner_text = None
    app._update_scan_banner()
    assert app.var_scan_banner.value.startswith("Analyse en cours")
    assert app._lbl_scan_banner.options["fg"] == "#FDE68A"
    assert app._banner_frame.options["bg"] == "#78350F"
    assert app._lbl_scan_banner.options["bg"] == "#78350F"


def test_notify_tolerates_missing_or_failing_toast() -> None:
    app = _make_app(toast="absent")
    app._notify_scan_finished(tab="~price 1", estimates=[_est(False)], all_tabs=False)
    assert app._scan_completion_at is not None
    assert app.var_status.value.startswith("✅ Analyse terminée")

    failing = _Toast(exc=RuntimeError("toast boom"))
    app2 = _make_app(toast=failing)
    app2._notify_scan_finished(tab="~price 1", estimates=[_est(False)], all_tabs=False)
    assert app2._scan_completion_at is not None
    assert app2.root.title().startswith("✅ ")
    assert app2.var_status.value.startswith("✅ Analyse terminée")
    assert failing.calls == []

    app3 = _make_app(toast=_Widget())  # no show_notice attribute
    app3._notify_scan_finished(all_tabs=True, completed=1, total=1, failed=0, cancelled=False)
    assert app3._scan_completion_at is not None
