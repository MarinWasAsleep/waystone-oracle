"""Tests headless de l'assistant de démarrage interactif de WaystoneOracle."""

from __future__ import annotations

import copy
import json
import queue
import time
from pathlib import Path
from typing import Any

from waystone_oracle import proxy_setup
from waystone_oracle.config import DEFAULT_CONFIG, normalize_config
from waystone_oracle.gui import (
    ONBOARDING_DELAY_MS,
    SETUP_WIZARD_STEP_COUNT,
    WaystoneOracleApp,
    apply_setup_config,
    format_setup_connection_label,
    format_setup_summary_lines,
    parse_setup_connection_choice,
    should_show_guide_onboarding,
    should_show_onboarding,
    should_show_setup_onboarding,
    validate_setup_account_and_tab,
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
        self.packed = True

    def configure(self, **kwargs: Any) -> None:
        self.options.update(kwargs)

    def pack(self, **_kwargs: Any) -> None:
        self.packed = True

    def pack_forget(self) -> None:
        self.packed = False


class _Text:
    def __init__(self, text: str = "") -> None:
        self.text = text

    def get(self, _start: str, _end: str | None = None) -> str:
        return self.text


class _Combo(_Widget):
    def __init__(self) -> None:
        super().__init__()
        self.value = ""

    def set(self, value: str) -> None:
        self.value = str(value)

    def get(self) -> str:
        return self.value


class _Root:
    def __init__(self) -> None:
        self.scheduled: list[tuple[int, Any]] = []
        self._next_id = 1

    def after(self, ms: int, fn: Any) -> str:
        self.scheduled.append((int(ms), fn))
        aid = f"after-{self._next_id}"
        self._next_id += 1
        return aid

    def after_cancel(self, _aid: Any) -> None:
        pass


class _FakeWindow:
    def __init__(self, *, destroyed: bool = False) -> None:
        self.destroyed = destroyed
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


class _Overlay:
    def __init__(self) -> None:
        self.updates: list[dict[str, Any]] = []

    def update_config(self, stash: dict[str, Any]) -> None:
        self.updates.append(copy.deepcopy(stash))


class _Toast:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def show_notice(
        self,
        title: str,
        lines: list[str],
        duration_ms: int = 12000,
        color: str = "#38BDF8",
        **_kwargs: Any,
    ) -> None:
        self.calls.append(
            {
                "title": title,
                "lines": list(lines),
                "duration_ms": duration_ms,
                "color": color,
            }
        )


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_setup_wizard_config_defaults_normalization_and_example() -> None:
    assert DEFAULT_CONFIG["setup_wizard_completed"] is False
    assert DEFAULT_CONFIG["guide_onboarding_completed"] is False
    assert DEFAULT_CONFIG["onboarding_completed"] is False
    assert normalize_config({})["setup_wizard_completed"] is False
    assert normalize_config({"setup_wizard_completed": "yes"})[
        "setup_wizard_completed"
    ] is False
    assert normalize_config({"setup_wizard_completed": None})[
        "setup_wizard_completed"
    ] is False
    assert normalize_config({"setup_wizard_completed": True})[
        "setup_wizard_completed"
    ] is True
    assert normalize_config({"setup_wizard_completed": 1})[
        "setup_wizard_completed"
    ] is True
    assert normalize_config({"setup_wizard_completed": 0})[
        "setup_wizard_completed"
    ] is False

    # The three flags stay independent during normalization.
    only_onboarding = normalize_config({"onboarding_completed": True})
    assert only_onboarding["onboarding_completed"] is True
    assert only_onboarding["guide_onboarding_completed"] is False
    assert only_onboarding["setup_wizard_completed"] is False
    only_guide = normalize_config({"guide_onboarding_completed": True})
    assert only_guide["guide_onboarding_completed"] is True
    assert only_guide["onboarding_completed"] is False
    assert only_guide["setup_wizard_completed"] is False
    only_setup = normalize_config({"setup_wizard_completed": True})
    assert only_setup["setup_wizard_completed"] is True
    assert only_setup["guide_onboarding_completed"] is False
    assert only_setup["onboarding_completed"] is False

    project = Path(__file__).resolve().parents[1]
    example = json.loads((project / "config.example.json").read_text(encoding="utf-8"))
    assert example["setup_wizard_completed"] is False
    assert example["guide_onboarding_completed"] is False
    assert example["onboarding_completed"] is False


def test_should_show_setup_onboarding() -> None:
    assert should_show_setup_onboarding({}, False, False) is True
    assert should_show_setup_onboarding({"setup_wizard_completed": False}, False, False) is True
    assert should_show_setup_onboarding({"setup_wizard_completed": True}, False, False) is False
    assert should_show_setup_onboarding({"setup_wizard_completed": False}, True, False) is False
    assert should_show_setup_onboarding({"setup_wizard_completed": False}, False, True) is False
    assert should_show_setup_onboarding({"setup_wizard_completed": True}, True, True) is False
    # Alias rétrocompatible.
    assert should_show_guide_onboarding({}, False, False) is True
    assert should_show_guide_onboarding({"setup_wizard_completed": True}, False, False) is False
    # Robust against invalid / non-dict configs.
    assert should_show_setup_onboarding(None, False, False) is True  # type: ignore[arg-type]
    assert should_show_setup_onboarding([], False, False) is True  # type: ignore[arg-type]
    assert should_show_setup_onboarding("bad", False, False) is True  # type: ignore[arg-type]
    assert should_show_setup_onboarding({"setup_wizard_completed": None}, False, False) is True
    assert should_show_setup_onboarding({"setup_wizard_completed": 0}, False, False) is True
    assert should_show_setup_onboarding({"setup_wizard_completed": 1}, False, False) is False
    # Legacy external-IP helper is untouched.
    assert should_show_onboarding(
        {"onboarding_completed": False, "egress_routes": []}, False, False
    ) is True
    assert should_show_onboarding(
        {"onboarding_completed": True, "egress_routes": []}, False, False
    ) is False


def test_validate_setup_account_and_tab() -> None:
    ok, msg = validate_setup_account_and_tab("", "~price 1 mirror")
    assert ok is False
    assert msg == "Indiquez votre nom de compte PoE 2 (ex. Pseudo#1234)."
    ok, msg = validate_setup_account_and_tab("Pseudo#1234", "   ")
    assert ok is False
    assert msg == (
        "Choisissez un onglet de stash (ex. ~price 1 mirror) ou cliquez sur "
        "« Détecter mes onglets »."
    )
    assert validate_setup_account_and_tab("  Pseudo#1234  ", " ~price 1 mirror ") == (
        True,
        "",
    )
    # Le # n'est pas obligatoire dans le compte.
    assert validate_setup_account_and_tab("Pseudo", "mon onglet") == (True, "")
    assert validate_setup_account_and_tab(None, "tab")[0] is False  # type: ignore[arg-type]
    assert validate_setup_account_and_tab("acc", None)[0] is False  # type: ignore[arg-type]


def test_parse_setup_connection_choice_direct_preserves_existing() -> None:
    ok, msg, routes = parse_setup_connection_choice("direct", "", [])
    assert (ok, msg) == (True, "")
    assert routes == [{"id": "direct", "proxy": "", "priority": 10}]
    ok, msg, routes = parse_setup_connection_choice("", "", None)
    assert (ok, msg) == (True, "")
    assert routes[0]["id"] == "direct"

    external = [
        {
            "id": "isp-1",
            "proxy": "http://alice:TopSecretPw123@203.0.113.10:50100",
            "priority": 1,
            "dedicated": True,
        },
        {"id": "direct", "proxy": "", "priority": 10},
    ]
    snapshot = copy.deepcopy(external)
    ok, msg, routes = parse_setup_connection_choice("direct", "", external)
    assert (ok, msg) == (True, "")
    assert [r["id"] for r in routes] == ["isp-1", "direct"]
    assert routes[0]["proxy"] == external[0]["proxy"]
    assert external == snapshot  # input not mutated

    # Existing external routes without direct fallback gain one, not lose proxies.
    no_direct = [external[0]]
    ok, _msg, routes = parse_setup_connection_choice("direct", "", no_direct)
    assert ok is True
    assert [r["id"] for r in routes] == ["isp-1", "direct"]

    # Mode "existing" / "external" also preserves configured external IPs.
    ok, _msg, routes = parse_setup_connection_choice("existing", "", external)
    assert ok is True and [r["id"] for r in routes] == ["isp-1", "direct"]
    ok, _msg, routes = parse_setup_connection_choice("external", "", external)
    assert ok is True and [r["id"] for r in routes] == ["isp-1", "direct"]


def test_parse_setup_connection_choice_proxies_and_errors() -> None:
    secret = "TopSecretPw123"
    text = (
        f"203.0.113.10:50100:alice:{secret}\n"
        "http://bob:pw2@203.0.113.11:50101\n"
    )
    ok, msg, routes = parse_setup_connection_choice("proxies", text, [])
    assert (ok, msg) == (True, "")
    assert [r["id"] for r in routes] == ["isp-1", "isp-2", "direct"]
    assert routes[0]["proxy"] == f"http://alice:{secret}@203.0.113.10:50100"
    assert routes[0]["dedicated"] is True
    assert routes[-1] == {"id": "direct", "proxy": "", "priority": 10}

    # Adding proxies to an existing direct route keeps one direct fallback only.
    existing_direct = [{"id": "direct", "proxy": "", "priority": 10}]
    ok, _msg, routes = parse_setup_connection_choice(
        "proxies", "203.0.113.20:50100", existing_direct
    )
    assert ok is True
    assert [r["id"] for r in routes] == ["direct", "isp-1"]
    assert sum(1 for r in routes if r["id"] == "direct") == 1

    # Adding proxies preserves already configured external routes.
    existing_ext = [
        {
            "id": "isp-7",
            "proxy": "http://old:pw@203.0.113.30:50100",
            "priority": 1,
            "dedicated": True,
        }
    ]
    ok, _msg, routes = parse_setup_connection_choice(
        "proxies", "203.0.113.31:50101", existing_ext
    )
    assert ok is True
    assert [r["id"] for r in routes] == ["isp-7", "isp-1", "direct"]

    ok, msg, routes = parse_setup_connection_choice("proxies", "   \n# comment", [])
    assert ok is False
    assert routes == []
    assert msg == "Collez au moins une IP externe, ou choisissez le mode direct."

    ok, msg, routes = parse_setup_connection_choice(
        "proxies", f"203.0.113.10:50100:alice:{secret}\nnot-a-proxy", []
    )
    assert ok is False
    assert routes == []
    assert "Corrigez les erreurs avant de continuer" in msg
    assert "Ligne 2" in msg
    assert secret not in msg

    # Never raises on malformed inputs.
    for mode, proxy_text, existing in (
        (None, None, None),
        ("proxies", None, None),
        ("direct", "x", {"bad": True}),
        ("proxies", 123, [None, 42, {"proxy": 5}]),
    ):
        result = parse_setup_connection_choice(mode, proxy_text, existing)  # type: ignore[arg-type]
        assert isinstance(result, tuple) and len(result) == 3
        assert isinstance(result[0], bool)
        assert isinstance(result[1], str)
        assert isinstance(result[2], list)


def test_apply_setup_config_new_and_existing_users() -> None:
    config = normalize_config(
        {
            "thresholds": {"tier_gold_min_chaos": 25.0},
            "credential_keep": {"token": "abc"},
            "stash": {"x": 33, "y": 44, "screen_width": 1920, "custom": "keep"},
        }
    )
    assert config["stash"]["grid_type"] == "24x24"
    ok, msg = apply_setup_config(
        config,
        account="  New#1  ",
        tab=" ~price 1 mirror ",
        grid_type="12x12",
        routes=[{"id": "direct", "proxy": "", "priority": 10}],
    )
    assert (ok, msg) == (True, "")
    assert config["account_name"] == "New#1"
    assert config["temp_tab_name"] == "~price 1 mirror"
    assert config["stash_tabs"] == ["~price 1 mirror"]
    assert config["stash"]["grid_type"] == "12x12"
    assert config["stash"]["x"] == 33 and config["stash"]["y"] == 44
    assert config["stash"]["screen_width"] == 1920
    assert config["stash"]["custom"] == "keep"
    assert [r["id"] for r in config["egress_routes"]] == ["direct"]
    assert config["multi_ip_enabled"] is False
    assert config["setup_wizard_completed"] is True
    assert config["guide_onboarding_completed"] is True
    assert config["onboarding_completed"] is True
    assert config["thresholds"]["tier_gold_min_chaos"] == 25.0
    assert config["credential_keep"] == {"token": "abc"}

    # Existing tabs are preserved, target added without case-insensitive duplicate.
    existing = normalize_config(
        {
            "stash_tabs": ["Main Tab", "Other"],
            "stash": {"grid_type": "12x12", "x": 10, "y": 20},
            "onboarding_completed": False,
            "guide_onboarding_completed": True,
        }
    )
    ok, _msg = apply_setup_config(
        existing,
        account="Player",
        tab="  main tab ",
        grid_type="weird",
        routes=[
            {
                "id": "isp-1",
                "proxy": "http://alice:secret@203.0.113.10:50100",
                "priority": 1,
                "dedicated": True,
            }
        ],
    )
    assert ok is True
    assert existing["stash_tabs"] == ["Main Tab", "Other"]
    assert existing["stash"]["grid_type"] == "12x12"  # existing valid grid kept
    assert existing["stash"]["x"] == 10 and existing["stash"]["y"] == 20
    assert [r["id"] for r in existing["egress_routes"]] == ["isp-1", "direct"]
    assert existing["multi_ip_enabled"] is True
    assert existing["egress_routes"][0]["proxy"] == (
        "http://alice:secret@203.0.113.10:50100"
    )
    assert existing["setup_wizard_completed"] is True
    assert existing["guide_onboarding_completed"] is True
    assert existing["onboarding_completed"] is True

    # New tab is appended while preserving existing tabs/order.
    ok, _msg = apply_setup_config(
        existing, account="Player", tab="Third", grid_type="invalid", routes=None
    )
    assert ok is True
    assert existing["stash_tabs"] == ["Main Tab", "Other", "Third"]
    assert existing["stash"]["grid_type"] == "12x12"
    assert existing["multi_ip_enabled"] is False

    # Invalid grid with invalid existing grid falls back to 24x24.
    fallback = normalize_config({"stash": {"grid_type": "bad"}})
    fallback["stash"]["grid_type"] = "bad"
    ok, _msg = apply_setup_config(
        fallback, account="A", tab="T", grid_type="nope", routes=[]
    )
    assert ok is True
    assert fallback["stash"]["grid_type"] == "24x24"


def test_apply_setup_config_validation_never_mutates() -> None:
    config = normalize_config(
        {
            "account_name": "Old#1",
            "temp_tab_name": "old tab",
            "stash_tabs": ["old tab"],
            "stash": {"grid_type": "12x12", "x": 5},
            "onboarding_completed": False,
            "guide_onboarding_completed": False,
            "setup_wizard_completed": False,
        }
    )
    before = copy.deepcopy(config)
    ok, msg = apply_setup_config(
        config, account="", tab="tab", grid_type="12x12", routes=[]
    )
    assert ok is False
    assert msg == "Indiquez votre nom de compte PoE 2 (ex. Pseudo#1234)."
    assert config == before
    ok, msg = apply_setup_config(
        config, account="New#1", tab="  ", grid_type="12x12", routes=[]
    )
    assert ok is False
    assert "Choisissez un onglet de stash" in msg
    assert config == before
    ok, msg = apply_setup_config(None, account="A", tab="T", grid_type="12x12", routes=[])  # type: ignore[arg-type]
    assert ok is False and msg


def test_format_setup_connection_label_and_summary_lines() -> None:
    assert format_setup_connection_label("direct", []) == "Mode direct (simple)"
    assert format_setup_connection_label("proxies", []) == "Mode direct (simple)"
    external = [
        {"id": "isp-1", "proxy": "http://u:p@203.0.113.10:50100", "priority": 1},
        {"id": "direct", "proxy": "", "priority": 10},
    ]
    label = format_setup_connection_label("proxies", external)
    assert label == proxy_setup.external_route_summary(external)
    assert "isp-1" in label
    assert "p@" not in label

    lines = format_setup_summary_lines(
        "Pseudo#1234", "~price 1 mirror", "Mode direct (simple)", "12x12", True
    )
    text = "\n".join(lines)
    for needle in (
        "Pseudo#1234",
        "~price 1 mirror",
        "Mode direct (simple)",
        "12x12",
        "calibrateur",
        "ouvert à la fin",
        "Analyser",
    ):
        assert needle in text, f"Notion manquante dans le récapitulatif : {needle}"

    later = "\n".join(
        format_setup_summary_lines(
            "Pseudo#1234", "tab", "Mode direct (simple)", "24x24", False
        )
    )
    assert "Recalibrer l'overlay" in later
    assert "ouvert à la fin" not in later


# ---------------------------------------------------------------------------
# Headless wizard methods (no real Tk)
# ---------------------------------------------------------------------------


def _wizard_app(
    *,
    config_overrides: dict[str, Any] | None = None,
    account: str = "Pseudo#1234",
    tab: str = "~price 1 mirror",
    connection: str = "direct",
    proxy_text: str = "",
    grid: str = "24x24",
    calibrate: bool = True,
    apply_ok: bool = True,
    apply_msg: str = "",
    save_ok: bool = True,
) -> WaystoneOracleApp:
    app = object.__new__(WaystoneOracleApp)
    raw: dict[str, Any] = {
        "account_name": "",
        "temp_tab_name": "~price 1 mirror",
        "stash_tabs": [],
        "stash": {"grid_type": "24x24", "x": 16, "y": 160},
        "egress_routes": [],
        "onboarding_completed": False,
        "guide_onboarding_completed": False,
        "setup_wizard_completed": False,
    }
    if config_overrides:
        raw.update(config_overrides)
    app.config = normalize_config(raw)
    app._closing = False
    app._active_tab = None
    app.root = _Root()
    app.var_account = _Var(str(app.config.get("account_name", "")))
    app.var_tab = _Var(str(app.config.get("temp_tab_name", "")))
    app.var_grid = _Var(
        str((app.config.get("stash") or {}).get("grid_type", "24x24"))
    )
    app.var_status = _Var("")

    app._setup_window = _FakeWindow()
    app._setup_open = True
    app._setup_step_index = 0
    app._setup_step_var = _Var("")
    app._setup_status_var = _Var("")
    app._setup_status_label = _Widget()
    app._setup_step_frames = [_Widget() for _ in range(SETUP_WIZARD_STEP_COUNT)]
    for idx, frame in enumerate(app._setup_step_frames):
        frame.packed = idx == 0
    app._setup_prev_btn = _Widget()
    app._setup_next_btn = _Widget()
    app._setup_skip_btn = _Widget()
    app._setup_account_var = _Var(account)
    app._setup_tab_var = _Var(tab)
    app._setup_detect_status_var = _Var("")
    app._setup_detect_status_label = _Widget()
    app._setup_detect_btn = _Widget()
    app._setup_detected_combo = _Combo()
    app._setup_detected_choice_var = _Var("")
    app._setup_detected_tabs = []
    app._setup_detect_in_progress = False
    app._setup_connection_var = _Var(connection)
    app._setup_proxy_text = (
        _Text(proxy_text) if connection == "proxies" else None
    )
    app._setup_grid_var = _Var(grid)
    app._setup_calibrate_var = _Var(calibrate)
    app._setup_summary_var = _Var("")
    app._setup_existing_routes = copy.deepcopy(
        list(app.config.get("egress_routes", []) or [])
    )
    app._setup_has_existing_external = (
        proxy_setup.external_route_count(app._setup_existing_routes) > 0
    )
    app._setup_routes = None
    app._setup_cal_after_id = None

    app.overlay = _Overlay()
    app.toast = _Toast()
    app._closed = []
    app._saved = []
    app._applied = []
    app._active_calls = []
    app._rebuild_calls = []
    app._sync_calls = []
    app._cal_opened = []

    def fake_close() -> None:
        app._closed.append(1)
        app._setup_window = None
        app._setup_open = False

    def fake_save() -> bool:
        app._saved.append(copy.deepcopy(app.config))
        return save_ok

    def fake_apply(routes: list[Any]) -> tuple[bool, str]:
        app._applied.append(copy.deepcopy(list(routes)))
        return apply_ok, apply_msg

    def fake_set_active(tab_name: str, *, refresh_view: bool = True) -> None:
        app._active_calls.append((tab_name, refresh_view))
        app._active_tab = tab_name

    app._close_setup_onboarding = fake_close  # type: ignore[method-assign]
    app._save_config_safe = fake_save  # type: ignore[method-assign]
    app._apply_egress_routes_update = fake_apply  # type: ignore[method-assign]
    app._set_active_tab = fake_set_active  # type: ignore[method-assign]
    app._rebuild_tab_buttons = lambda: app._rebuild_calls.append(1)  # type: ignore[method-assign]
    app._sync_overlay_tabs = lambda: app._sync_calls.append(1)  # type: ignore[method-assign]
    app._open_calibration = lambda: app._cal_opened.append(1)  # type: ignore[method-assign]
    return app


def test_setup_wizard_navigation_validation_and_summary() -> None:
    app = _wizard_app(account="", tab="~price 1 mirror")
    app._setup_show_step(0)
    assert app._setup_step_index == 0
    assert app._setup_step_var.get() == "Étape 1/5 — Bienvenue"
    assert app._setup_step_frames[0].packed
    assert not app._setup_step_frames[1].packed
    assert app._setup_prev_btn.options.get("state") == "disabled"
    assert app._setup_next_btn.options.get("text") == "Suivant"

    # Clamp out-of-range indices.
    app._setup_show_step(-10)
    assert app._setup_step_index == 0
    app._setup_show_step(999)
    assert app._setup_step_index == SETUP_WIZARD_STEP_COUNT - 1
    assert app._setup_step_var.get() == "Étape 5/5 — Récapitulatif"
    assert app._setup_next_btn.options.get("text") == "Terminer"
    assert app._setup_prev_btn.options.get("state") == "normal"

    app._setup_show_step(0)
    app._setup_previous()
    assert app._setup_step_index == 0
    app._setup_next()
    assert app._setup_step_index == 1  # step 2, no validation on step 1

    # Step 2 validation: empty account stays on step and displays error.
    app._setup_next()
    assert app._setup_step_index == 1
    assert app._setup_status_var.get() == (
        "Indiquez votre nom de compte PoE 2 (ex. Pseudo#1234)."
    )
    assert app._closed == []

    app._setup_account_var.set("Pseudo#1234")
    app._setup_tab_var.set("~price 1 mirror")
    app._setup_next()
    assert app._setup_step_index == 2
    assert app._setup_status_var.get() == ""

    # Step 3 validation: invalid proxies stay on step with inline error.
    app._setup_connection_var.set("proxies")
    app._setup_proxy_text = _Text("ceci n'est pas un proxy")
    app._setup_next()
    assert app._setup_step_index == 2
    assert "Corrigez les erreurs avant de continuer" in app._setup_status_var.get()
    assert app._setup_routes is None

    app._setup_proxy_text = _Text("203.0.113.10:50100:alice:TopSecretPw123")
    app._setup_next()
    assert app._setup_step_index == 3
    assert app._setup_routes is not None
    assert [r["id"] for r in app._setup_routes] == ["isp-1", "direct"]

    app._setup_grid_var.set("12x12")
    app._setup_next()
    assert app._setup_step_index == 4
    assert app._setup_next_btn.options.get("text") == "Terminer"
    summary = app._setup_summary_var.get()
    for needle in (
        "Pseudo#1234",
        "~price 1 mirror",
        "isp-1",
        "12x12",
        "calibrateur",
        "Analyser",
    ):
        assert needle in summary
    assert app._closed == []

    app._setup_previous()
    assert app._setup_step_index == 3
    assert app._setup_next_btn.options.get("text") == "Suivant"
    app._setup_next()
    assert app._setup_step_index == 4


def test_finish_setup_success_applies_config_and_schedules_calibration() -> None:
    app = _wizard_app(
        config_overrides={
            "stash": {"grid_type": "24x24", "x": 33, "y": 44, "custom": "keep"},
            "thresholds": {"tier_gold_min_chaos": 25.0},
            "credential_keep": {"token": "abc"},
        },
        account="Pseudo#1234",
        tab="~price 1 mirror",
        grid="12x12",
        calibrate=True,
    )
    app._setup_show_step(4)
    app._finish_setup()

    assert app.config["account_name"] == "Pseudo#1234"
    assert app.config["temp_tab_name"] == "~price 1 mirror"
    assert app.config["stash_tabs"] == ["~price 1 mirror"]
    assert app.config["stash"]["grid_type"] == "12x12"
    assert app.config["stash"]["x"] == 33 and app.config["stash"]["y"] == 44
    assert app.config["stash"]["custom"] == "keep"
    assert app.config["thresholds"]["tier_gold_min_chaos"] == 25.0
    assert app.config["credential_keep"] == {"token": "abc"}
    assert app.config["setup_wizard_completed"] is True
    assert app.config["guide_onboarding_completed"] is True
    assert app.config["onboarding_completed"] is True
    assert [r["id"] for r in app.config["egress_routes"]] == ["direct"]
    assert app._applied and [r["id"] for r in app._applied[-1]] == ["direct"]
    assert app._closed == [1]
    assert app.var_account.get() == "Pseudo#1234"
    assert app.var_tab.get() == "~price 1 mirror"
    assert app.var_grid.get() == "12x12"
    assert ("~price 1 mirror", True) in app._active_calls
    assert app._rebuild_calls and app._sync_calls
    assert app.overlay.updates and app.overlay.updates[-1]["grid_type"] == "12x12"
    assert "✅ Configuration terminée" in app.var_status.get()
    assert "Pseudo#1234" in app.var_status.get()
    assert "~price 1 mirror" in app.var_status.get()
    assert "Analyser" in app.var_status.get()
    assert len(app.toast.calls) == 1
    toast_call = app.toast.calls[0]
    assert toast_call["title"] == "✅ Configuration prête"
    assert toast_call["duration_ms"] == 5000
    assert toast_call["color"] == "#22C55E"
    assert len(app.root.scheduled) == 1
    assert app.root.scheduled[0][0] == 350
    assert app.root.scheduled[0][1] is app._open_calibration
    app.root.scheduled[0][1]()
    assert app._cal_opened == [1]


def test_finish_setup_with_proxies_and_without_calibration() -> None:
    app = _wizard_app(
        connection="proxies",
        proxy_text="203.0.113.10:50100:alice:TopSecretPw123",
        grid="24x24",
        calibrate=False,
    )
    app._setup_show_step(4)
    app._finish_setup()
    assert app.config["multi_ip_enabled"] is True
    assert [r["id"] for r in app.config["egress_routes"]] == ["isp-1", "direct"]
    assert app._applied and [r["id"] for r in app._applied[-1]] == ["isp-1", "direct"]
    assert app.config["onboarding_completed"] is True
    assert app.root.scheduled == []
    assert app._cal_opened == []


def test_finish_setup_invalid_steps_jump_back_with_message() -> None:
    app = _wizard_app(account="", tab="tab")
    app._setup_show_step(4)
    app._finish_setup()
    assert app._setup_step_index == 1
    assert app._setup_status_var.get() == (
        "Indiquez votre nom de compte PoE 2 (ex. Pseudo#1234)."
    )
    assert app._closed == [] and app._applied == []
    assert app.config["setup_wizard_completed"] is False

    app2 = _wizard_app(account="Pseudo#1234", tab="tab", connection="proxies")
    app2._setup_proxy_text = _Text("pas un proxy")
    app2._setup_show_step(4)
    app2._finish_setup()
    assert app2._setup_step_index == 2
    assert "Corrigez les erreurs avant de continuer" in app2._setup_status_var.get()
    assert app2._closed == [] and app2._applied == []
    assert app2.config["setup_wizard_completed"] is False


def test_finish_setup_runtime_failure_rolls_back_and_stays_open() -> None:
    app = _wizard_app(
        config_overrides={
            "account_name": "Old#1",
            "temp_tab_name": "old tab",
            "stash_tabs": ["old tab", "other"],
            "stash": {"grid_type": "12x12", "x": 5, "y": 6},
            "thresholds": {"tier_gold_min_chaos": 25.0},
        },
        account="New#2",
        tab="new tab",
        grid="24x24",
        apply_ok=False,
        apply_msg="Impossible d'appliquer les IP externes : boom",
    )
    before = copy.deepcopy(app.config)
    app._setup_show_step(4)
    app._finish_setup()
    assert app._closed == []
    assert app.config == before
    assert app.config["account_name"] == "Old#1"
    assert app.config["temp_tab_name"] == "old tab"
    assert app.config["setup_wizard_completed"] is False
    assert app.var_account.get() == "Old#1"
    assert app.var_tab.get() == "old tab"
    assert app.var_grid.get() == "12x12"
    assert app._active_tab == "old tab"
    assert "Impossible d'appliquer les IP externes : boom" in app._setup_status_var.get()
    assert app.toast.calls == []
    assert app.root.scheduled == []
    assert app.overlay.updates[-1]["grid_type"] == "12x12"


def test_setup_skip_flags_status_and_save_failure() -> None:
    app = _wizard_app()
    app._setup_skip()
    assert app.config["setup_wizard_completed"] is True
    assert app.config["guide_onboarding_completed"] is True
    assert app.config["onboarding_completed"] is False
    assert len(app._saved) == 1
    assert app._saved[-1]["setup_wizard_completed"] is True
    assert app._saved[-1]["guide_onboarding_completed"] is True
    assert app._closed == [1]
    assert "Assistant de démarrage passé" in app.var_status.get()
    assert "Revoir le guide" in app.var_status.get()
    assert "enregistrement config échoué" not in app.var_status.get()
    assert app.root.scheduled == []

    fail = _wizard_app(save_ok=False)
    fail._setup_skip()
    assert fail.config["setup_wizard_completed"] is True
    assert fail.config["guide_onboarding_completed"] is True
    assert fail.config["onboarding_completed"] is False
    assert "enregistrement config échoué" in fail.var_status.get()


def test_on_setup_tabs_detected_updates_combo_and_guard_states() -> None:
    app = _wizard_app(tab="~price 1 mirror")
    app._setup_detect_btn.configure(state="disabled")
    app._on_setup_tabs_detected(
        {"tabs": ["b", "A", "a", " b ", "", 123], "error": ""}
    )
    assert app._setup_detect_btn.options.get("state") == "normal"
    assert app._setup_detected_combo.options.get("state") == "readonly"
    assert list(app._setup_detected_combo.options.get("values", ())) == ["A", "b"]
    assert app._setup_tab_var.get() == "A"
    assert app._setup_detected_choice_var.get() == "A"
    assert app._setup_detected_combo.get() == "A"
    status = app._setup_detect_status_var.get()
    assert "2 onglet(s) détecté(s)" in status
    assert "choisissez votre onglet cible" in status
    assert app._setup_detect_status_label.options.get("fg") == "#4ADE80"

    # Existing matching tab (case-insensitive) is preserved.
    app._setup_tab_var.set("b")
    app._on_setup_tabs_detected({"tabs": ["other", "B", "A"], "error": ""})
    assert app._setup_tab_var.get() == "b"
    assert app._setup_detected_choice_var.get() == "B"
    assert list(app._setup_detected_combo.options.get("values", ())) == ["A", "B", "other"]

    # Error payload -> inline error, button re-enabled.
    app._setup_detect_btn.configure(state="disabled")
    app._on_setup_tabs_detected({"tabs": [], "error": "réseau indisponible"})
    assert app._setup_detect_btn.options.get("state") == "normal"
    assert "réseau indisponible" in app._setup_detect_status_var.get()
    assert app._setup_detect_status_label.options.get("fg") == "#F87171"

    # Zero tabs -> clear message, combo disabled.
    app._on_setup_tabs_detected({"tabs": [], "error": ""})
    assert "Aucun onglet" in app._setup_detect_status_var.get()
    assert app._setup_detected_combo.options.get("state") == "disabled"
    assert app._setup_detect_status_label.options.get("fg") == "#F87171"

    # Guard when wizard is closed (flag or destroyed window): status untouched.
    app._setup_detect_status_var.set("inchangé")
    app._setup_open = False
    app._on_setup_tabs_detected({"tabs": ["A"], "error": ""})
    assert app._setup_detect_status_var.get() == "inchangé"

    app2 = _wizard_app()
    app2._setup_window = _FakeWindow(destroyed=True)
    app2._setup_detect_status_var.set("inchangé")
    app2._on_setup_tabs_detected({"tabs": ["A"], "error": ""})
    assert app2._setup_detect_status_var.get() == "inchangé"


def test_on_setup_detected_tab_selected_updates_tab_var() -> None:
    app = _wizard_app(tab="~price 1 mirror")
    app._setup_detected_combo.set("Detected Tab")
    app._on_setup_detected_tab_selected()
    assert app._setup_tab_var.get() == "Detected Tab"
    app._setup_detected_combo.set("")
    app._setup_detected_choice_var.set("Other Tab")
    app._on_setup_detected_tab_selected()
    assert app._setup_tab_var.get() == "Other Tab"


def test_setup_detect_tabs_validation_and_worker_messages() -> None:
    app = _wizard_app(account="")
    app._setup_detect_tabs()
    assert "Indiquez votre nom de compte PoE 2" in app._setup_detect_status_var.get()
    assert app._setup_detect_in_progress is False

    # Worker success + progress routed through _handle_ui_message.
    app2 = _wizard_app(account="Pseudo#1234", tab="old")
    app2.ui_queue = queue.Queue()

    class _FakeTradeClient:
        def list_stash_tabs(
            self, *, account_name: str, on_progress: Any = None
        ) -> list[str]:
            assert account_name == "Pseudo#1234"
            if on_progress:
                on_progress("Recherche des onglets…")
            return ["beta", "Alpha", "alpha"]

    app2.trade_client = _FakeTradeClient()
    app2._setup_detected_combo.configure(state="disabled")
    app2._setup_detect_tabs()
    assert app2._setup_detect_btn.options.get("state") == "disabled"
    messages: list[tuple[str, Any]] = []
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        try:
            item = app2.ui_queue.get(timeout=0.05)
        except queue.Empty:
            continue
        messages.append(item)
        if item[0] == "setup_tabs_detected":
            break
    assert any(kind == "setup_detect_progress" for kind, _ in messages)
    assert messages[-1][0] == "setup_tabs_detected"
    for kind, payload in messages:
        app2._handle_ui_message(kind, payload)
    assert app2._setup_tab_var.get() == "Alpha"
    assert list(app2._setup_detected_combo.options.get("values", ())) == ["Alpha", "beta"]
    assert app2._setup_detected_combo.options.get("state") == "readonly"
    assert "2 onglet(s) détecté(s)" in app2._setup_detect_status_var.get()
    assert app2._setup_detect_in_progress is False
    assert app2._setup_detect_btn.options.get("state") == "normal"

    # Worker error -> inline error (never global error branch).
    app3 = _wizard_app(account="Pseudo#1234")
    app3.ui_queue = queue.Queue()

    class _FailingTradeClient:
        def list_stash_tabs(
            self, *, account_name: str, on_progress: Any = None
        ) -> list[str]:
            raise RuntimeError("API indisponible")

    app3.trade_client = _FailingTradeClient()
    app3._setup_detect_tabs()
    deadline = time.monotonic() + 3.0
    detail: Any = None
    while time.monotonic() < deadline:
        try:
            kind, payload = app3.ui_queue.get(timeout=0.05)
        except queue.Empty:
            continue
        if kind == "setup_tabs_detected":
            detail = payload
            app3._handle_ui_message(kind, payload)
            break
    assert detail == {"tabs": [], "error": "API indisponible"}
    assert "API indisponible" in app3._setup_detect_status_var.get()
    assert app3._setup_detect_btn.options.get("state") == "normal"


def test_maybe_show_setup_and_close_cleanup() -> None:
    app = object.__new__(WaystoneOracleApp)
    app.config = normalize_config({})
    app._closing = False
    app._setup_after_id = "after-1"
    app._setup_window = _FakeWindow()
    app._open_setup_onboarding = lambda start_index=0: (_ for _ in ()).throw(  # type: ignore[method-assign]
        AssertionError("should reuse existing window")
    )
    app._maybe_show_setup_onboarding()
    assert app._setup_after_id is None

    # Completed -> no window opened.
    done = object.__new__(WaystoneOracleApp)
    done.config = normalize_config({"setup_wizard_completed": True})
    done._closing = False
    done._setup_window = None
    opened: list[int] = []
    done._open_setup_onboarding = lambda start_index=0: opened.append(1)  # type: ignore[method-assign]
    done._maybe_show_setup_onboarding()
    assert opened == []

    # Not completed and no window -> opens the setup wizard.
    fresh = object.__new__(WaystoneOracleApp)
    fresh.config = normalize_config({"setup_wizard_completed": False})
    fresh._closing = False
    fresh._setup_window = None
    fresh_opened: list[int] = []
    fresh._open_setup_onboarding = lambda start_index=0: fresh_opened.append(1)  # type: ignore[method-assign]
    fresh._maybe_show_setup_onboarding()
    assert fresh_opened == [1]

    # Closing releases grab, destroys window, resets attributes.
    closing = object.__new__(WaystoneOracleApp)
    win = _FakeWindow()
    closing._setup_window = win
    closing._setup_open = True
    closing._setup_step_var = _Var("x")
    closing._setup_status_var = _Var("x")
    closing._setup_status_label = _Widget()
    closing._setup_account_var = _Var("x")
    closing._setup_tab_var = _Var("x")
    closing._setup_detect_btn = _Widget()
    closing._setup_detected_combo = _Widget()
    closing._setup_prev_btn = _Widget()
    closing._setup_next_btn = _Widget()
    closing._setup_step_frames = [_Widget()]
    closing._close_setup_onboarding()
    assert win.grab_released is True
    assert win.destroyed is True
    assert closing._setup_window is None
    assert closing._setup_open is False
    assert closing._setup_step_var is None
    assert closing._setup_status_var is None
    assert closing._setup_detect_btn is None
    assert closing._setup_prev_btn is None
    assert closing._setup_next_btn is None
    assert closing._setup_step_frames == []


def test_settings_open_setup_autosaves_closes_then_opens() -> None:
    app = object.__new__(WaystoneOracleApp)
    app.config = normalize_config({"setup_wizard_completed": True})
    calls: list[str] = []
    scheduled: list[tuple[int, Any]] = []

    class _SettingsRoot:
        def after(self, ms: int, fn: Any) -> str:
            scheduled.append((int(ms), fn))
            return "after-setup"

    app.root = _SettingsRoot()
    app._settings_autosave = lambda: calls.append("autosave")  # type: ignore[method-assign]
    app._close_settings = lambda: calls.append("close")  # type: ignore[method-assign]
    app._open_setup_onboarding = lambda start_index=0: calls.append("open")  # type: ignore[method-assign]

    app._settings_open_setup()
    assert calls == ["autosave", "close"]
    assert len(scheduled) == 1
    assert scheduled[0][0] == 50
    assert scheduled[0][1] is app._open_setup_onboarding
    scheduled[0][1]()
    assert calls == ["autosave", "close", "open"]

    # Historical method name remains a working alias.
    calls.clear()
    scheduled.clear()
    app._settings_open_guide()
    assert calls == ["autosave", "close"]
    assert len(scheduled) == 1 and scheduled[0][0] == 50


def test_onboarding_delay_constant_unchanged() -> None:
    assert ONBOARDING_DELAY_MS == 400
