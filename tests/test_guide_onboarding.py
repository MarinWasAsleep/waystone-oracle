"""Tests headless du guide de démarrage (onboarding) de WaystoneOracle."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from waystone_oracle.config import DEFAULT_CONFIG, normalize_config
from waystone_oracle.gui import (
    ONBOARDING_GUIDE_STEPS,
    WaystoneOracleApp,
    should_show_guide_onboarding,
    should_show_onboarding,
)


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
        self._next_id = 1

    def after(self, ms: int, fn: Any) -> str:
        self.scheduled.append((int(ms), fn))
        aid = f"after-{self._next_id}"
        self._next_id += 1
        return aid


class _FakeWindow:
    def __init__(self) -> None:
        self.destroyed = False
        self.grab_released = False

    def winfo_exists(self) -> bool:
        return not self.destroyed

    def deiconify(self) -> None:
        pass

    def lift(self) -> None:
        pass

    def focus_set(self) -> None:
        pass

    def focus_force(self) -> None:
        pass

    def grab_set(self) -> None:
        pass

    def grab_release(self) -> None:
        self.grab_released = True

    def destroy(self) -> None:
        self.destroyed = True


def _guide_app_fixture(
    *,
    onboarding_completed: bool = False,
    guide_completed: bool = False,
    egress_routes: list[dict[str, Any]] | None = None,
    save_ok: bool = True,
) -> tuple[WaystoneOracleApp, list[dict[str, Any]], list[int], _Root]:
    app = object.__new__(WaystoneOracleApp)
    app.config = normalize_config(
        {
            "onboarding_completed": onboarding_completed,
            "guide_onboarding_completed": guide_completed,
            "egress_routes": (
                egress_routes
                if egress_routes is not None
                else [{"id": "direct", "proxy": "", "priority": 10}]
            ),
            "multi_ip_enabled": False,
        }
    )
    app.var_status = _Var("")
    app._closing = False
    app._onboarding_after_id = None
    app.root = _Root()
    saved: list[dict[str, Any]] = []
    closed: list[int] = []

    def fake_save() -> bool:
        saved.append(copy.deepcopy(app.config))
        return save_ok

    app._save_config_safe = fake_save
    app._close_guide_onboarding = lambda: closed.append(1)
    return app, saved, closed, app.root


def test_guide_config_defaults_normalization_and_example() -> None:
    assert DEFAULT_CONFIG["guide_onboarding_completed"] is False
    assert DEFAULT_CONFIG["onboarding_completed"] is False
    assert normalize_config({})["guide_onboarding_completed"] is False
    assert normalize_config({"guide_onboarding_completed": "yes"})[
        "guide_onboarding_completed"
    ] is False
    assert normalize_config({"guide_onboarding_completed": None})[
        "guide_onboarding_completed"
    ] is False
    assert normalize_config({"guide_onboarding_completed": True})[
        "guide_onboarding_completed"
    ] is True
    assert normalize_config({"guide_onboarding_completed": 1})[
        "guide_onboarding_completed"
    ] is True
    assert normalize_config({"guide_onboarding_completed": 0})[
        "guide_onboarding_completed"
    ] is False
    # The external IP onboarding flag keeps its own independent semantics.
    cfg = normalize_config({"onboarding_completed": True})
    assert cfg["onboarding_completed"] is True
    assert cfg["guide_onboarding_completed"] is False

    project = Path(__file__).resolve().parents[1]
    example = json.loads((project / "config.example.json").read_text(encoding="utf-8"))
    assert example["guide_onboarding_completed"] is False
    assert example["onboarding_completed"] is False


def test_guide_steps_content() -> None:
    assert len(ONBOARDING_GUIDE_STEPS) >= 5
    titles: list[str] = []
    bodies: list[str] = []
    for step in ONBOARDING_GUIDE_STEPS:
        title, body = step
        assert isinstance(title, str) and title.strip()
        assert isinstance(body, str) and body.strip()
        titles.append(title)
        bodies.append(body)
    full = "\n".join(titles + bodies)
    for needle in (
        "Gris",
        "Bleu",
        "Vert",
        "Or",
        "Fiable",
        "Peu fiable",
        "Ctrl+C",
        "~price 1 mirror",
        "Paramètres",
        "Détecter mes onglets",
        "＋ IP externes",
        "toutes les stats",
        "Item Rarity",
        "Pack Size",
        "Monster Rarity",
        "Monster Effectiveness",
        "Waystone Drop Chance",
        "Vérifier ce waystone en live",
        "Ouvrir sur trade2",
        "12x12",
        "24x24",
        "↻ MAJ",
        "Revoir le guide",
        "Ange",
        "lecture seule",
        "ToS",
        "fourchette",
        "confiance",
    ):
        assert needle in full, f"Notion manquante dans le guide : {needle}"


def test_should_show_guide_onboarding() -> None:
    assert should_show_guide_onboarding({}, False, False) is True
    assert should_show_guide_onboarding(
        {"guide_onboarding_completed": False}, False, False
    ) is True
    assert should_show_guide_onboarding(
        {"guide_onboarding_completed": True}, False, False
    ) is False
    assert should_show_guide_onboarding(
        {"guide_onboarding_completed": False}, True, False
    ) is False
    assert should_show_guide_onboarding(
        {"guide_onboarding_completed": False}, False, True
    ) is False
    assert should_show_guide_onboarding(
        {"guide_onboarding_completed": True}, True, True
    ) is False
    # Robust against invalid / non-dict configs.
    assert should_show_guide_onboarding(None, False, False) is True  # type: ignore[arg-type]
    assert should_show_guide_onboarding([], False, False) is True  # type: ignore[arg-type]
    assert should_show_guide_onboarding(
        {"guide_onboarding_completed": None}, False, False
    ) is True
    assert should_show_guide_onboarding(
        {"guide_onboarding_completed": 0}, False, False
    ) is True
    assert should_show_guide_onboarding(
        {"guide_onboarding_completed": 1}, False, False
    ) is False


def test_guide_does_not_change_external_ip_onboarding_helper() -> None:
    assert should_show_onboarding(
        {"onboarding_completed": False, "egress_routes": []}, False, False
    ) is True
    assert should_show_onboarding(
        {"onboarding_completed": True, "egress_routes": []}, False, False
    ) is False
    assert should_show_onboarding(
        {"onboarding_completed": False, "egress_routes": []}, True, False
    ) is False
    assert should_show_onboarding(
        {"onboarding_completed": False, "egress_routes": []}, False, True
    ) is False


def test_complete_guide_schedules_external_ip_onboarding_only_when_needed() -> None:
    # Fresh user, direct-only routes, external IP onboarding not done -> scheduled.
    app, saved, closed, root = _guide_app_fixture()
    app._complete_guide_onboarding(skipped=False)
    assert app.config["guide_onboarding_completed"] is True
    assert len(saved) == 1 and saved[-1]["guide_onboarding_completed"] is True
    assert closed == [1]
    assert "Guide de démarrage terminé" in app.var_status.value
    assert "enregistrement config échoué" not in app.var_status.value
    assert len(root.scheduled) == 1
    assert root.scheduled[0][0] == 300
    assert root.scheduled[0][1].__name__ == "_maybe_show_onboarding"
    assert app._onboarding_after_id is not None

    # External IP onboarding already completed -> nothing scheduled.
    app_done, saved_done, closed_done, root_done = _guide_app_fixture(
        onboarding_completed=True
    )
    app_done._complete_guide_onboarding(skipped=False)
    assert app_done.config["guide_onboarding_completed"] is True
    assert len(saved_done) == 1
    assert closed_done == [1]
    assert root_done.scheduled == []
    assert app_done._onboarding_after_id is None

    # External route already configured -> external IP onboarding not needed.
    app_ext, _saved_ext, _closed_ext, root_ext = _guide_app_fixture(
        egress_routes=[
            {
                "id": "isp-1",
                "proxy": "http://alice:secret@203.0.113.10:50100",
                "priority": 1,
                "dedicated": True,
            },
            {"id": "direct", "proxy": "", "priority": 10},
        ]
    )
    app_ext._complete_guide_onboarding(skipped=False)
    assert app_ext.config["guide_onboarding_completed"] is True
    assert root_ext.scheduled == []
    assert app_ext._onboarding_after_id is None


def test_guide_skip_and_save_failure_status() -> None:
    app, saved, closed, root = _guide_app_fixture()
    app._complete_guide_onboarding(skipped=True)
    assert app.config["guide_onboarding_completed"] is True
    assert len(saved) == 1 and saved[-1]["guide_onboarding_completed"] is True
    assert closed == [1]
    assert "passé" in app.var_status.value
    assert "Revoir le guide" in app.var_status.value
    assert "enregistrement config échoué" not in app.var_status.value
    assert len(root.scheduled) == 1

    app_fail, _saved_fail, closed_fail, _root_fail = _guide_app_fixture(
        save_ok=False, onboarding_completed=True
    )
    app_fail._complete_guide_onboarding(skipped=False)
    assert app_fail.config["guide_onboarding_completed"] is True
    assert closed_fail == [1]
    assert "Guide de démarrage terminé" in app_fail.var_status.value
    assert "enregistrement config échoué" in app_fail.var_status.value

    app_fail_skip, _saved_skip, _closed_skip, _root_skip = _guide_app_fixture(
        save_ok=False, onboarding_completed=True
    )
    app_fail_skip._complete_guide_onboarding(skipped=True)
    assert "passé" in app_fail_skip.var_status.value
    assert "Revoir le guide" in app_fail_skip.var_status.value
    assert "enregistrement config échoué" in app_fail_skip.var_status.value


def _guide_nav_app() -> tuple[WaystoneOracleApp, list[bool]]:
    app = object.__new__(WaystoneOracleApp)
    app._guide_step_index = 0
    app._guide_step_var = _Var("")
    app._guide_title_var = _Var("")
    app._guide_body_var = _Var("")
    app._guide_prev_btn = _Widget()
    app._guide_next_btn = _Widget()
    completed: list[bool] = []
    app._complete_guide_onboarding = (
        lambda *, skipped=False: completed.append(bool(skipped))
    )
    return app, completed


def test_guide_navigation_and_completion_without_tk() -> None:
    app, completed = _guide_nav_app()
    total = len(ONBOARDING_GUIDE_STEPS)

    app._guide_show_step(0)
    assert app._guide_step_index == 0
    assert app._guide_step_var.get() == f"Étape 1/{total}"
    assert app._guide_title_var.get() == ONBOARDING_GUIDE_STEPS[0][0]
    assert app._guide_body_var.get() == ONBOARDING_GUIDE_STEPS[0][1]
    assert app._guide_prev_btn.options.get("state") == "disabled"
    assert app._guide_next_btn.options.get("text") == "Suivant"

    # Clamp out-of-range indices.
    app._guide_show_step(-10)
    assert app._guide_step_index == 0
    app._guide_show_step(999)
    assert app._guide_step_index == total - 1
    assert app._guide_step_var.get() == f"Étape {total}/{total}"
    assert app._guide_next_btn.options.get("text") == "Commencer"
    assert app._guide_prev_btn.options.get("state") == "normal"

    # Previous at first step stays put; next advances; previous goes back.
    app._guide_show_step(0)
    app._guide_previous()
    assert app._guide_step_index == 0
    app._guide_next()
    assert app._guide_step_index == 1
    assert app._guide_prev_btn.options.get("state") == "normal"
    assert app._guide_next_btn.options.get("text") == "Suivant"
    app._guide_previous()
    assert app._guide_step_index == 0
    assert completed == []

    # Walk to the last step, then "Commencer" completes (not skipped).
    for _ in range(total - 1):
        app._guide_next()
    assert app._guide_step_index == total - 1
    assert app._guide_next_btn.options.get("text") == "Commencer"
    app._guide_next()
    assert completed == [False]

    # "Passer" completes as skipped.
    app._guide_skip()
    assert completed == [False, True]

    # Missing widgets / vars are tolerated (headless, partial init).
    bare = object.__new__(WaystoneOracleApp)
    bare._guide_step_index = 0
    bare._guide_show_step(total - 1)
    assert bare._guide_step_index == total - 1
    bare._guide_previous()
    assert bare._guide_step_index == total - 2
    bare._guide_next()
    assert bare._guide_step_index == total - 1


def test_maybe_show_guide_and_close_helpers() -> None:
    app = object.__new__(WaystoneOracleApp)
    app.config = normalize_config({})
    app._closing = False
    app._guide_after_id = "after-1"
    app._guide_window = _FakeWindow()
    app._open_guide_onboarding = lambda start_index=0: (_ for _ in ()).throw(
        AssertionError("should reuse existing window")
    )
    app._maybe_show_guide_onboarding()
    assert app._guide_after_id is None

    # Already completed -> no window opened.
    app_done = object.__new__(WaystoneOracleApp)
    app_done.config = normalize_config({"guide_onboarding_completed": True})
    app_done._closing = False
    opened: list[int] = []
    app_done._open_guide_onboarding = lambda start_index=0: opened.append(1)
    app_done._maybe_show_guide_onboarding()
    assert opened == []

    # Not completed and no window -> opens the guide.
    app_new = object.__new__(WaystoneOracleApp)
    app_new.config = normalize_config({"guide_onboarding_completed": False})
    app_new._closing = False
    opened_new: list[int] = []
    app_new._open_guide_onboarding = lambda start_index=0: opened_new.append(1)
    app_new._maybe_show_guide_onboarding()
    assert opened_new == [1]

    # Closing the guide releases grab, destroys window, resets attributes.
    app_close = object.__new__(WaystoneOracleApp)
    win = _FakeWindow()
    app_close._guide_window = win
    app_close._guide_step_var = _Var("x")
    app_close._guide_title_var = _Var("x")
    app_close._guide_body_var = _Var("x")
    app_close._guide_prev_btn = _Widget()
    app_close._guide_next_btn = _Widget()
    app_close._close_guide_onboarding()
    assert win.grab_released is True
    assert win.destroyed is True
    assert app_close._guide_window is None
    assert app_close._guide_step_var is None
    assert app_close._guide_title_var is None
    assert app_close._guide_body_var is None
    assert app_close._guide_prev_btn is None
    assert app_close._guide_next_btn is None


def test_settings_open_guide_autosaves_closes_then_opens() -> None:
    app = object.__new__(WaystoneOracleApp)
    app.config = normalize_config({"guide_onboarding_completed": True})
    calls: list[str] = []
    scheduled: list[tuple[int, Any]] = []

    class _SettingsRoot:
        def after(self, ms: int, fn: Any) -> str:
            scheduled.append((int(ms), fn))
            return "after-guide"

    app.root = _SettingsRoot()
    app._settings_autosave = lambda: calls.append("autosave")
    app._close_settings = lambda: calls.append("close")
    app._open_guide_onboarding = lambda start_index=0: calls.append("open")

    app._settings_open_guide()
    assert calls == ["autosave", "close"]
    assert len(scheduled) == 1
    assert scheduled[0][0] == 50
    assert scheduled[0][1] is app._open_guide_onboarding
    # Manual reopening is not blocked by guide_onboarding_completed=True.
    scheduled[0][1]()
    assert calls == ["autosave", "close", "open"]
