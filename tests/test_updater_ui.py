"""Tests de l'intégration GUI de l'updater (sans Tk réel ni réseau)."""

from __future__ import annotations

import queue
from pathlib import Path
from typing import Any

from waystone_oracle import __version__ as APP_VERSION
from waystone_oracle import updater
from waystone_oracle.gui import WaystoneOracleApp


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


class _SyncThread:
    def __init__(self, target: Any = None, **_kwargs: Any) -> None:
        self._target = target

    def start(self) -> None:
        if self._target is not None:
            self._target()


class _Messages:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []
        self.answers: dict[str, list[bool]] = {"askyesno": []}

    def showwarning(self, title: str, message: str, **_kw: Any) -> str:
        self.calls.append(("showwarning", str(title), str(message)))
        return "ok"

    def showinfo(self, title: str, message: str, **_kw: Any) -> str:
        self.calls.append(("showinfo", str(title), str(message)))
        return "ok"

    def showerror(self, title: str, message: str, **_kw: Any) -> str:
        self.calls.append(("showerror", str(title), str(message)))
        return "ok"

    def askyesno(self, title: str, message: str, **_kw: Any) -> bool:
        self.calls.append(("askyesno", str(title), str(message)))
        answers = self.answers.get("askyesno") or []
        if answers:
            return bool(answers.pop(0))
        return False


def _app(
    tmp_path: Path,
    *,
    config: dict[str, Any] | None = None,
) -> WaystoneOracleApp:
    app = object.__new__(WaystoneOracleApp)
    app.app_dir = tmp_path
    app.config = dict(config if config is not None else {})
    app.ui_queue = queue.Queue()
    app.var_status = _Var("")
    app.btn_update = _Widget()
    app._update_check_in_progress = False
    app._update_install_in_progress = False
    app._available_update = None
    app._closing = False
    app.closed = 0

    def _close() -> None:
        app.closed += 1

    app._on_close = _close  # type: ignore[method-assign]
    return app


def _install_messagebox(monkeypatch: Any) -> _Messages:
    import waystone_oracle.gui as gui_module

    fake = _Messages()
    monkeypatch.setattr(gui_module.messagebox, "showwarning", fake.showwarning)
    monkeypatch.setattr(gui_module.messagebox, "showinfo", fake.showinfo)
    monkeypatch.setattr(gui_module.messagebox, "showerror", fake.showerror)
    monkeypatch.setattr(gui_module.messagebox, "askyesno", fake.askyesno)
    return fake


def _drain(app: WaystoneOracleApp) -> list[tuple[str, Any]]:
    messages: list[tuple[str, Any]] = []
    while True:
        try:
            kind, payload = app.ui_queue.get_nowait()
        except queue.Empty:
            break
        messages.append((kind, payload))
        app._handle_ui_message(kind, payload)
    return messages


def test_update_repo_uses_config_or_default() -> None:
    app = object.__new__(WaystoneOracleApp)
    app.config = {}
    assert app._update_repo() == updater.DEFAULT_UPDATE_REPO
    app.config = {"update_repo": "Owner/Custom-Repo"}
    assert app._update_repo() == "Owner/Custom-Repo"


def test_auto_check_available_sets_state_button_and_status_silently(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import waystone_oracle.gui as gui_module

    messages = _install_messagebox(monkeypatch)
    monkeypatch.setattr(gui_module.threading, "Thread", _SyncThread)
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def fake_check(*args: Any, **kwargs: Any) -> updater.UpdateInfo:
        calls.append((args, kwargs))
        return updater.UpdateInfo(
            available=True,
            current_version=APP_VERSION,
            latest_version="1.2.0",
            download_url="https://example.invalid/main.zip",
            release_url="https://example.invalid/releases",
        )

    monkeypatch.setattr(updater, "check_for_update", fake_check)
    app = _app(tmp_path)
    app._auto_check_updates()
    assert len(calls) == 1
    assert calls[0][1]["repo"] == updater.DEFAULT_UPDATE_REPO
    assert calls[0][1]["current_version"] == APP_VERSION
    assert app._update_check_in_progress is True
    assert app.btn_update.options.get("state") == "disabled"

    drained = _drain(app)
    assert [kind for kind, _ in drained] == ["update_checked"]
    assert app._update_check_in_progress is False
    assert app._available_update is not None
    assert app._available_update.latest_version == "1.2.0"
    assert app.btn_update.options["text"] == "↻ MAJ 1.2.0"
    assert app.btn_update.options["bg"] == "#2563EB"
    assert app.btn_update.options["state"] == "normal"
    assert "1.2.0" in app.var_status.value
    assert "cliquez sur ↻ MAJ" in app.var_status.value
    assert not any(call[0] == "askyesno" for call in messages.calls)
    assert not any(call[0] == "showinfo" for call in messages.calls)


def test_manual_check_available_prompts_and_installs_then_restarts(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import waystone_oracle.gui as gui_module

    messages = _install_messagebox(monkeypatch)
    messages.answers["askyesno"] = [True, True]
    monkeypatch.setattr(gui_module.threading, "Thread", _SyncThread)
    info = updater.UpdateInfo(
        available=True,
        current_version=APP_VERSION,
        latest_version="1.2.0",
        download_url="https://example.invalid/main.zip",
    )
    monkeypatch.setattr(
        updater, "check_for_update", lambda **_kw: info
    )
    progress_messages: list[str] = []
    download_calls: list[tuple[Any, Any]] = []

    def fake_download(info_arg: Any, app_dir: Any, *, progress: Any = None, **_kw: Any) -> updater.UpdateResult:
        download_calls.append((info_arg, app_dir))
        if progress is not None:
            progress("Téléchargement...")
            progress_messages.append("Téléchargement...")
        return updater.UpdateResult(
            applied=True,
            message="Mise à jour 1.2.0 installée (3 fichiers).",
            version="1.2.0",
        )

    monkeypatch.setattr(updater, "download_and_apply_update", fake_download)
    restarts: list[Any] = []
    monkeypatch.setattr(
        updater, "restart_after_exit", lambda app_dir, **_kw: restarts.append(app_dir)
    )
    app = _app(tmp_path)
    app._manual_check_updates()
    assert app.var_status.value == "Vérification des mises à jour…"

    _drain(app)
    assert download_calls == [(info, tmp_path)]
    assert progress_messages == ["Téléchargement..."]
    ask_calls = [call for call in messages.calls if call[0] == "askyesno"]
    assert len(ask_calls) == 2
    assert ask_calls[0][1] == "Mise à jour disponible"
    assert "Installer maintenant ?" in ask_calls[0][2]
    assert "1.2.0" in ask_calls[0][2]
    assert ask_calls[1][1] == "Mise à jour installée"
    assert "redémarrer" in ask_calls[1][2].lower()
    assert "cache/update_backup" in ask_calls[1][2]
    assert restarts == [tmp_path]
    assert app.closed == 1
    assert app._update_install_in_progress is False
    assert app._update_check_in_progress is False
    assert app.btn_update.options["state"] == "normal"


def test_manual_check_up_to_date_shows_info_and_resets_button(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import waystone_oracle.gui as gui_module

    messages = _install_messagebox(monkeypatch)
    monkeypatch.setattr(gui_module.threading, "Thread", _SyncThread)
    info = updater.UpdateInfo(available=False, current_version=APP_VERSION)
    monkeypatch.setattr(updater, "check_for_update", lambda **_kw: info)
    app = _app(tmp_path)
    app.btn_update.options["bg"] = "#2563EB"
    app._manual_check_updates()
    _drain(app)
    assert app._available_update is None
    assert app.btn_update.options["text"] == "↻ MAJ"
    assert app.btn_update.options["bg"] == "#334155"
    assert app.var_status.value == (
        f"WaystoneOracle est à jour (v{APP_VERSION})."
    )
    infos = [call for call in messages.calls if call[0] == "showinfo"]
    assert len(infos) == 1
    assert infos[0][1] == "Mise à jour"
    assert APP_VERSION in infos[0][2]
    assert not any(call[0] == "askyesno" for call in messages.calls)


def test_manual_check_error_warns_when_interactive(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import waystone_oracle.gui as gui_module

    messages = _install_messagebox(monkeypatch)
    monkeypatch.setattr(gui_module.threading, "Thread", _SyncThread)

    def boom(**_kw: Any) -> updater.UpdateInfo:
        raise RuntimeError("réseau coupé")

    monkeypatch.setattr(updater, "check_for_update", boom)
    app = _app(tmp_path)
    app._manual_check_updates()
    _drain(app)
    assert app._update_check_in_progress is False
    assert app.btn_update.options["state"] == "normal"
    assert "réseau coupé" in app.var_status.value
    warnings = [call for call in messages.calls if call[0] == "showwarning"]
    assert len(warnings) == 1
    assert warnings[0][1] == "Mise à jour"
    assert "Vérification impossible" in warnings[0][2]
    assert "réseau coupé" in warnings[0][2]


def test_auto_check_error_is_silent(tmp_path: Path, monkeypatch: Any) -> None:
    import waystone_oracle.gui as gui_module

    messages = _install_messagebox(monkeypatch)
    monkeypatch.setattr(gui_module.threading, "Thread", _SyncThread)
    info = updater.UpdateInfo(
        available=False, current_version=APP_VERSION, error="HTTP 503"
    )
    monkeypatch.setattr(updater, "check_for_update", lambda **_kw: info)
    app = _app(tmp_path)
    app.var_status.value = "Prêt."
    app._auto_check_updates()
    _drain(app)
    assert app.var_status.value == "Prêt."
    assert app._available_update is None
    assert app._update_check_in_progress is False
    assert app.btn_update.options["state"] == "normal"
    assert messages.calls == []


def test_startup_check_can_be_disabled_in_config(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import waystone_oracle.gui as gui_module

    _install_messagebox(monkeypatch)
    monkeypatch.setattr(gui_module.threading, "Thread", _SyncThread)
    called: list[bool] = []
    monkeypatch.setattr(
        updater,
        "check_for_update",
        lambda **_kw: called.append(True) or updater.UpdateInfo(False, APP_VERSION),
    )
    app = _app(tmp_path, config={"check_updates_on_startup": False})
    app._auto_check_updates()
    assert called == []
    assert app.ui_queue.empty()


def test_install_failure_shows_error_and_keeps_available_update(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import waystone_oracle.gui as gui_module

    messages = _install_messagebox(monkeypatch)
    messages.answers["askyesno"] = [True]
    monkeypatch.setattr(gui_module.threading, "Thread", _SyncThread)
    info = updater.UpdateInfo(
        available=True,
        current_version=APP_VERSION,
        latest_version="1.2.0",
        download_url="https://example.invalid/main.zip",
    )
    monkeypatch.setattr(
        updater,
        "download_and_apply_update",
        lambda *_a, **_kw: updater.UpdateResult(
            applied=False, message="Échec du téléchargement : timeout"
        ),
    )
    app = _app(tmp_path)
    app._available_update = info
    app._manual_check_updates()
    _drain(app)
    assert app._update_install_in_progress is False
    assert app._update_check_in_progress is False
    assert app.btn_update.options["state"] == "normal"
    assert app.var_status.value == "Échec du téléchargement : timeout"
    errors = [call for call in messages.calls if call[0] == "showerror"]
    assert len(errors) == 1
    assert errors[0][1] == "Mise à jour"
    assert errors[0][2] == "Échec du téléchargement : timeout"


def test_install_download_raises_is_reported_via_queue(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import waystone_oracle.gui as gui_module

    messages = _install_messagebox(monkeypatch)
    monkeypatch.setattr(gui_module.threading, "Thread", _SyncThread)
    info = updater.UpdateInfo(
        available=True,
        current_version=APP_VERSION,
        latest_version="1.2.0",
        download_url="https://example.invalid/main.zip",
    )

    def boom(*_args: Any, **_kwargs: Any) -> updater.UpdateResult:
        raise OSError("disque plein")

    monkeypatch.setattr(updater, "download_and_apply_update", boom)
    app = _app(tmp_path)
    app._available_update = info
    app._start_update_install(info)
    assert app._update_install_in_progress is True
    drained = _drain(app)
    assert [kind for kind, _ in drained] == ["update_installed"]
    assert app._update_install_in_progress is False
    assert app.var_status.value == "disque plein"
    errors = [call for call in messages.calls if call[0] == "showerror"]
    assert len(errors) == 1
    assert errors[0][2] == "disque plein"


def test_install_success_declined_restart_resets_update_state(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import waystone_oracle.gui as gui_module

    messages = _install_messagebox(monkeypatch)
    messages.answers["askyesno"] = [False]
    monkeypatch.setattr(gui_module.threading, "Thread", _SyncThread)
    info = updater.UpdateInfo(
        available=True,
        current_version=APP_VERSION,
        latest_version="1.2.0",
        download_url="https://example.invalid/main.zip",
    )
    monkeypatch.setattr(
        updater,
        "download_and_apply_update",
        lambda *_a, **_kw: updater.UpdateResult(
            applied=True,
            message="Mise à jour 1.2.0 installée (3 fichiers).",
            version="1.2.0",
        ),
    )
    restarts: list[Any] = []
    monkeypatch.setattr(
        updater, "restart_after_exit", lambda *a, **kw: restarts.append((a, kw))
    )
    app = _app(tmp_path)
    app._available_update = info
    app._start_update_install(info)
    _drain(app)
    assert restarts == []
    assert app.closed == 0
    assert app._available_update is None
    assert app.btn_update.options["text"] == "↻ MAJ"
    assert app.btn_update.options["bg"] == "#334155"
    assert app.btn_update.options["state"] == "normal"
    assert "redémarrez WaystoneOracle" in app.var_status.value


def test_check_and_install_guards_prevent_double_launch(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import waystone_oracle.gui as gui_module

    _install_messagebox(monkeypatch)
    monkeypatch.setattr(gui_module.threading, "Thread", _SyncThread)
    check_calls: list[bool] = []
    monkeypatch.setattr(
        updater,
        "check_for_update",
        lambda **_kw: check_calls.append(True) or updater.UpdateInfo(False, APP_VERSION),
    )
    app = _app(tmp_path)
    app._update_check_in_progress = True
    app._manual_check_updates()
    app._start_update_check(interactive=True)
    app._auto_check_updates()
    assert check_calls == []
    assert app.ui_queue.empty()

    monkeypatch.setattr(gui_module.messagebox, "showerror", lambda *_a, **_k: "ok")
    app2 = _app(tmp_path)
    info = updater.UpdateInfo(
        available=True,
        current_version=APP_VERSION,
        latest_version="1.2.0",
        download_url="https://example.invalid/main.zip",
    )
    download_calls: list[bool] = []
    monkeypatch.setattr(
        updater,
        "download_and_apply_update",
        lambda *_a, **_kw: download_calls.append(True)
        or updater.UpdateResult(applied=False, message="nope"),
    )
    app2._update_install_in_progress = True
    app2._manual_check_updates()
    app2._start_update_install(info)
    app2._prompt_install_update(info)
    assert download_calls == []
    assert app2.ui_queue.empty()


def test_update_ui_messages_are_routed_by_handle_ui_message(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _install_messagebox(monkeypatch)
    app = _app(tmp_path)
    seen_checked: list[Any] = []
    seen_installed: list[Any] = []
    app._on_update_checked = lambda payload: seen_checked.append(payload)  # type: ignore[method-assign]
    app._on_update_installed = lambda result: seen_installed.append(result)  # type: ignore[method-assign]
    info = updater.UpdateInfo(available=False, current_version=APP_VERSION)
    result = updater.UpdateResult(applied=False, message="nope")
    app._handle_ui_message("update_checked", {"info": info, "interactive": True})
    app._handle_ui_message("update_installed", result)
    assert seen_checked and seen_checked[0]["info"] is info
    assert seen_checked[0]["interactive"] is True
    assert seen_installed == [result]
