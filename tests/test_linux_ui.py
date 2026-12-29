"""Tests des adaptations Linux (autostart XDG, fallback xdg-open, garde hover)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from waystone_oracle import config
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


def _linux_config_env(monkeypatch: Any, tmp_path: Path) -> Path:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr(config.sys, "platform", "linux")
    return tmp_path / "autostart" / "waystone-oracle.desktop"


def test_linux_autostart_paths_and_entry_content(
    monkeypatch: Any, tmp_path: Path
) -> None:
    expected = _linux_config_env(monkeypatch, tmp_path)
    assert config.linux_autostart_dir() == tmp_path / "autostart"
    assert config.linux_autostart_path() == expected

    entry = config.build_linux_autostart_entry(tmp_path)
    assert entry.startswith("[Desktop Entry]\n")
    assert "Type=Application\n" in entry
    assert "Name=WaystoneOracle\n" in entry
    assert "Comment=Assistant de pricing et tri des Waystones (PoE 2)\n" in entry
    assert "waystone_oracle.main" in entry
    assert "--minimized" in entry
    assert f"Path={tmp_path}\n" in entry
    assert "Terminal=false\n" in entry
    assert "X-GNOME-Autostart-enabled=true\n" in entry
    exec_lines = [line for line in entry.splitlines() if line.startswith("Exec=")]
    assert len(exec_lines) == 1
    assert '"waystone_oracle.main"' in exec_lines[0]
    assert '"--minimized"' in exec_lines[0]


def test_linux_autostart_fallback_without_xdg_config_home(monkeypatch: Any) -> None:
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    assert config.linux_autostart_dir() == (
        Path.home() / ".config" / "autostart"
    )
    assert config.linux_autostart_path() == (
        Path.home() / ".config" / "autostart" / "waystone-oracle.desktop"
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", "   ")
    assert config.linux_autostart_dir() == (
        Path.home() / ".config" / "autostart"
    )


def test_linux_autostart_exec_escaping(monkeypatch: Any, tmp_path: Path) -> None:
    _linux_config_env(monkeypatch, tmp_path)
    fake_python = '/opt/my "py"/python$3`x`\\bin'
    monkeypatch.setattr(config.sys, "executable", fake_python)
    entry = config.build_linux_autostart_entry(tmp_path)
    exec_line = next(
        line for line in entry.splitlines() if line.startswith("Exec=")
    )
    assert '\\"' in exec_line
    assert "\\$" in exec_line
    assert "\\`" in exec_line
    assert "\\\\" in exec_line
    # The first argument is double-quoted and always closed on the same line.
    first_arg = exec_line[len("Exec=") :].split('" "')[0] + '"'
    assert first_arg.startswith('"') and first_arg.endswith('"')


def test_linux_startup_enable_disable_and_status(monkeypatch: Any, tmp_path: Path) -> None:
    expected = _linux_config_env(monkeypatch, tmp_path)
    assert config.is_windows_startup_enabled() is False

    ok, msg = config.set_windows_startup(True, tmp_path)
    assert ok is True
    assert "activé" in msg
    assert expected.is_file()
    assert config.is_windows_startup_enabled() is True
    # No stray temp file left next to the desktop entry.
    assert sorted(p.name for p in expected.parent.iterdir()) == [
        "waystone-oracle.desktop"
    ]
    content = expected.read_text(encoding="utf-8")
    assert "waystone_oracle.main" in content
    assert "--minimized" in content
    assert f"Path={tmp_path}" in content

    ok, msg = config.set_windows_startup(False, tmp_path)
    assert ok is True
    assert "désactivé" in msg
    assert not expected.exists()
    assert config.is_windows_startup_enabled() is False

    # Disabling twice is idempotent.
    ok, _msg = config.set_windows_startup(False, tmp_path)
    assert ok is True
    # Nothing was written outside tmp_path.
    assert list(tmp_path.rglob("*.desktop")) == []


def test_linux_startup_oserror_returns_false(monkeypatch: Any, tmp_path: Path) -> None:
    _linux_config_env(monkeypatch, tmp_path)
    # A regular file where the autostart directory should be forces mkdir to fail.
    (tmp_path / "autostart").write_text("not a dir", encoding="utf-8")
    ok, msg = config.set_windows_startup(True, tmp_path)
    assert ok is False
    assert msg.startswith("Impossible de modifier le démarrage automatique Linux")


def test_non_linux_non_windows_startup_message(monkeypatch: Any, tmp_path: Path) -> None:
    monkeypatch.setattr(config.sys, "platform", "darwin")
    ok, msg = config.set_windows_startup(True, tmp_path)
    assert ok is False
    assert msg == "Option réservée à Windows ou Linux."
    assert config.is_windows_startup_enabled() is False


def test_build_startup_command_windows_unchanged(tmp_path: Path) -> None:
    exe = tmp_path / "WaystoneOracle.exe"
    exe.write_bytes(b"MZ")
    cmd = config.build_startup_command(tmp_path)
    assert str(exe) in cmd
    assert "--minimized" in cmd
    assert cmd == f'"{exe}" --minimized'

    empty = tmp_path / "empty"
    empty.mkdir()
    cmd_py = config.build_startup_command(empty)
    assert "waystone_oracle.main" in cmd_py
    assert "--minimized" in cmd_py


def _discord_app(tmp_path: Path) -> WaystoneOracleApp:
    app = object.__new__(WaystoneOracleApp)
    app.app_dir = tmp_path
    app.config = {}
    app.var_discord_status = _Var("")
    app.var_status = _Var("")
    return app


def test_open_discord_extension_folder_uses_startfile_when_present(
    monkeypatch: Any, tmp_path: Path
) -> None:
    import waystone_oracle.gui as gui_module

    folder = tmp_path / "discord_bridge_extension"
    folder.mkdir()
    app = _discord_app(tmp_path)
    opened: list[str] = []
    monkeypatch.setattr(
        gui_module.os, "startfile", lambda p: opened.append(str(p)), raising=False
    )
    assert app._open_discord_extension_folder() is True
    assert opened == [str(folder)]


def test_open_discord_extension_folder_linux_xdg_open_fallback(
    monkeypatch: Any, tmp_path: Path
) -> None:
    import waystone_oracle.gui as gui_module

    folder = tmp_path / "discord_bridge_extension"
    folder.mkdir()
    app = _discord_app(tmp_path)
    monkeypatch.delattr(gui_module.os, "startfile", raising=False)
    popen_calls: list[tuple[list[str], dict[str, Any]]] = []

    class FakePopen:
        def __init__(self, args: list[str], **kwargs: Any) -> None:
            popen_calls.append((args, kwargs))

    monkeypatch.setattr(gui_module.subprocess, "Popen", FakePopen)
    assert app._open_discord_extension_folder() is True
    assert popen_calls[0][0] == ["xdg-open", str(folder)]
    assert popen_calls[0][1]["stdout"] is gui_module.subprocess.DEVNULL
    assert popen_calls[0][1]["stderr"] is gui_module.subprocess.DEVNULL


def test_open_discord_extension_folder_webbrowser_fallback_and_error(
    monkeypatch: Any, tmp_path: Path
) -> None:
    import waystone_oracle.gui as gui_module

    folder = tmp_path / "discord_bridge_extension"
    folder.mkdir()
    app = _discord_app(tmp_path)
    monkeypatch.delattr(gui_module.os, "startfile", raising=False)
    opened_uris: list[str] = []

    def failing_popen(*_args: Any, **_kwargs: Any) -> Any:
        raise FileNotFoundError("xdg-open introuvable")

    def fake_webbrowser_open(uri: str, **_kw: Any) -> bool:
        opened_uris.append(uri)
        return True

    monkeypatch.setattr(gui_module.subprocess, "Popen", failing_popen)
    monkeypatch.setattr(gui_module.webbrowser, "open", fake_webbrowser_open)
    assert app._open_discord_extension_folder() is True
    assert opened_uris == [folder.as_uri()]

    # Both launchers fail -> guarded error message, no crash.
    messages: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gui_module.messagebox,
        "showinfo",
        lambda title, text, **_kw: messages.append((str(title), str(text))),
    )

    def failing_webbrowser_open(*_args: Any, **_kw: Any) -> bool:
        raise RuntimeError("pas de navigateur")

    monkeypatch.setattr(gui_module.webbrowser, "open", failing_webbrowser_open)
    assert app._open_discord_extension_folder() is False
    assert "Impossible d'ouvrir" in app.var_discord_status.value
    assert messages and "Impossible d'ouvrir" in messages[-1][1]


def test_linux_inventory_hover_toggle_is_guarded(monkeypatch: Any) -> None:
    import waystone_oracle.gui as gui_module

    monkeypatch.setattr(gui_module.sys, "platform", "linux")
    app = object.__new__(WaystoneOracleApp)
    app._closing = False
    app._inventory_hover_enabled = False
    app.var_status = _Var("Prêt.")
    app.btn_inventory_hover = _Widget()
    app.btn_inventory_hover.options["text"] = "Survol inventaire : OFF"

    app._toggle_inventory_hover()
    assert app._inventory_hover_enabled is False
    assert app.var_status.value == (
        "Survol inventaire automatique indisponible sous Linux "
        "(Windows uniquement)."
    )
    assert app.btn_inventory_hover.options["text"] == "Survol inventaire : OFF"

    # Direct start attempt is guarded too.
    app.var_status.value = "Prêt."
    app._start_inventory_hover()
    assert app._inventory_hover_enabled is False
    assert "indisponible sous Linux" in app.var_status.value
