"""Headless regression tests for low-idle-cost polling (1.3.0)."""

from __future__ import annotations

import queue
import time
from typing import Any

import pytest

from waystone_oracle import gui as gui_module
from waystone_oracle import hotkey
from waystone_oracle import inventory_scan
from waystone_oracle import overlay as overlay_mod
from waystone_oracle.gui import WaystoneOracleApp


# ---------------------------------------------------------------------------
# Constants / polling cadence
# ---------------------------------------------------------------------------


def test_polling_constants_are_relaxed_for_idle_cpu() -> None:
    assert gui_module.CLIPBOARD_POLL_INTERVAL_MS >= 200
    assert gui_module.HOTKEY_ACTION_POLL_MS >= 200
    assert gui_module.UI_QUEUE_POLL_MS >= 150
    assert gui_module.UI_QUEUE_POLL_MS <= 250
    assert overlay_mod.StashOverlayWindow.MONITOR_POLL_MS >= 2500
    watcher = hotkey.CtrlCHotkeyWatcher()
    assert watcher._fallback_poll_interval >= 0.025


# ---------------------------------------------------------------------------
# Clipboard polling: skip clipboard_get() when sequence is unchanged
# ---------------------------------------------------------------------------


class _ValueVar:
    def __init__(self, value: Any = "") -> None:
        self.value = value

    def get(self) -> Any:
        return self.value

    def set(self, value: Any) -> None:
        self.value = str(value)


class _ClipboardRoot:
    def __init__(self, text: str = "") -> None:
        self.text = text
        self.clipboard_get_calls = 0
        self.scheduled: list[tuple[int, Any]] = []

    def clipboard_get(self) -> str:
        self.clipboard_get_calls += 1
        return self.text

    def after(self, ms: int, callback: Any) -> str:
        self.scheduled.append((int(ms), callback))
        return "after-id"


def _make_clipboard_app(
    root: _ClipboardRoot, *, last_text: str = "", last_seq: int = 0
) -> Any:
    app = object.__new__(WaystoneOracleApp)
    app._closing = False
    app._last_clipboard_text = last_text
    app._last_clipboard_seq = last_seq
    app.var_clipboard = _ValueVar(True)
    app.root = root
    app.errors: list[str] = []
    app._report_ui_error = lambda context, exc: app.errors.append(f"{context}:{exc}")
    app._inventory_copy_suppresses_clipboard = lambda: False
    app.consume_calls = 0

    def _consume() -> bool:
        app.consume_calls += 1
        return False

    app._consume_ctrl_c_chord = _consume
    app.priced: list[Any] = []
    app._price_clipboard_item = lambda item: app.priced.append(item)
    return app


def test_poll_clipboard_skips_get_when_sequence_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seq = [42]
    monkeypatch.setattr(gui_module, "get_clipboard_sequence_number", lambda: seq[0])
    root = _ClipboardRoot("fresh text")
    app = _make_clipboard_app(root, last_text="known text", last_seq=42)

    app._poll_clipboard()
    assert root.clipboard_get_calls == 0
    assert app._last_clipboard_text == "known text"
    assert app.consume_calls == 0
    assert app.root.scheduled[-1][0] == gui_module.CLIPBOARD_POLL_INTERVAL_MS

    # A new sequence number reads the clipboard and processes the change.
    seq[0] = 43
    app._poll_clipboard()
    assert root.clipboard_get_calls == 1
    assert app._last_clipboard_text == "fresh text"
    assert app._last_clipboard_seq == 43
    assert app.consume_calls == 1


def test_poll_clipboard_still_detects_changes_when_sequence_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seq = [0]
    monkeypatch.setattr(gui_module, "get_clipboard_sequence_number", lambda: seq[0])
    root = _ClipboardRoot("old text")
    app = _make_clipboard_app(root, last_text="old text", last_seq=0)

    app._poll_clipboard()
    assert root.clipboard_get_calls == 1
    assert app.consume_calls == 0

    # seq == 0 (Linux/fallback): text-only changes are still detected.
    root.text = "new text"
    app._poll_clipboard()
    assert root.clipboard_get_calls == 2
    assert app._last_clipboard_text == "new text"
    assert app._last_clipboard_seq == 0
    assert app.consume_calls == 1


def test_poll_clipboard_new_sequence_same_text_counts_as_fresh_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seq = [7]
    monkeypatch.setattr(gui_module, "get_clipboard_sequence_number", lambda: seq[0])
    root = _ClipboardRoot("same text")
    app = _make_clipboard_app(root, last_text="same text", last_seq=6)

    app._poll_clipboard()
    assert root.clipboard_get_calls == 1
    assert app._last_clipboard_seq == 7
    assert app.consume_calls == 1


# ---------------------------------------------------------------------------
# Route status refresh caching
# ---------------------------------------------------------------------------


class _CountingWidget:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.options: dict[str, Any] = {}

    def configure(self, **kwargs: Any) -> None:
        self.calls.append(dict(kwargs))
        self.options.update(kwargs)


class _CountingVar:
    def __init__(self, value: str = "") -> None:
        self.value = value
        self.set_calls: list[str] = []

    def set(self, value: Any) -> None:
        self.value = str(value)
        self.set_calls.append(str(value))


class _FakeFrame:
    def winfo_exists(self) -> bool:
        return True


def _route_row(*, wait: float = 0.0, used: int = 1) -> dict[str, Any]:
    return {
        "id": "direct",
        "direct": True,
        "priority": 10,
        "failed_seconds": 0.0,
        "policies": {
            "search": {
                "blocked_seconds": 0.0,
                "wait_seconds": wait,
                "rules": [{"period": 60, "used": used, "max_hits": 10}],
            },
            "fetch": {
                "blocked_seconds": 0.0,
                "wait_seconds": 0.0,
                "rules": [],
            },
        },
    }


def test_refresh_routes_status_caches_widget_updates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [_route_row()]
    monkeypatch.setattr(
        gui_module, "limiter_status_rows", lambda _limiter: rows
    )
    app = object.__new__(WaystoneOracleApp)
    app.rate_limiter = object()
    app.lbl_health = _CountingWidget()
    app.var_diag_summary = _CountingVar()
    app.routes_status_frame = _FakeFrame()
    state_lbl = _CountingWidget()
    budget_lbl = _CountingWidget()
    app._route_status_widgets = {"direct": (state_lbl, budget_lbl)}

    app._refresh_routes_status()
    assert len(app.lbl_health.calls) == 1
    assert len(app.var_diag_summary.set_calls) == 1
    assert len(state_lbl.calls) == 1
    assert len(budget_lbl.calls) == 1
    assert state_lbl.options["text"] == "Prête"
    assert state_lbl.options["fg"] == "#4ADE80"

    # Nothing changed: no configure()/set() calls at all.
    app._refresh_routes_status()
    assert len(app.lbl_health.calls) == 1
    assert len(app.var_diag_summary.set_calls) == 1
    assert len(state_lbl.calls) == 1
    assert len(budget_lbl.calls) == 1

    # State text/color change updates only the state label + health/diag.
    rows[0]["policies"]["search"]["wait_seconds"] = 3.0
    app._refresh_routes_status()
    assert len(state_lbl.calls) == 2
    assert state_lbl.options["text"] == "Attente 3s"
    assert state_lbl.options["fg"] == "#FBBF24"
    assert len(budget_lbl.calls) == 1
    assert len(app.lbl_health.calls) == 2
    assert len(app.var_diag_summary.set_calls) == 2

    # Budget text change updates only the budget label.
    rows[0]["policies"]["search"]["rules"][0]["used"] = 2
    app._refresh_routes_status()
    assert len(budget_lbl.calls) == 2
    assert "2/10" in budget_lbl.options["text"]
    assert len(state_lbl.calls) == 2
    assert len(app.lbl_health.calls) == 2
    assert len(app.var_diag_summary.set_calls) == 2


# ---------------------------------------------------------------------------
# Background cache warmer pauses while the game is foreground
# ---------------------------------------------------------------------------


class _SyncThread:
    def __init__(self, target: Any = None, daemon: Any = None, name: Any = None) -> None:
        self.target = target

    def start(self) -> None:
        if self.target is not None:
            self.target()


class _WarmPricer:
    def __init__(self, result: tuple[int, str] = (1, "Veille cache ISP : 1 job(s)")) -> None:
        self.result = result
        self.calls = 0

    def warm_cache_pass(self) -> tuple[int, str]:
        self.calls += 1
        return self.result


class _WarmerRoot:
    def __init__(self) -> None:
        self.scheduled: list[tuple[int, Any]] = []

    def after(self, ms: int, callback: Any) -> str:
        self.scheduled.append((int(ms), callback))
        return "after-id"


def _make_warmer_app(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, _WarmPricer]:
    monkeypatch.setattr(gui_module.threading, "Thread", _SyncThread)
    pricer = _WarmPricer()
    app = object.__new__(WaystoneOracleApp)
    app._closing = False
    app._busy = False
    app._warmer_busy = False
    app._warmer_batch_done = False
    app._warmer_status_notified = ""
    app.var_warmer = _ValueVar(True)
    app.var_status = _ValueVar("Prêt.")
    app.config = {}
    app.root = _WarmerRoot()
    app.ui_queue = queue.Queue()
    app.pricer = pricer
    app.errors: list[str] = []
    app._report_ui_error = lambda context, exc: app.errors.append(f"{context}:{exc}")
    return app, pricer


def _drain_queue(q: queue.Queue) -> list[tuple[str, Any]]:
    out: list[tuple[str, Any]] = []
    while True:
        try:
            out.append(q.get_nowait())
        except queue.Empty:
            return out


def test_anchor_warmer_skips_while_game_foreground(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, pricer = _make_warmer_app(monkeypatch)
    monkeypatch.setattr(inventory_scan, "is_game_foreground", lambda: True)

    app._tick_anchor_warmer()
    assert pricer.calls == 0
    assert app._warmer_busy is False
    assert _drain_queue(app.ui_queue) == []
    assert app.errors == []
    assert app.root.scheduled[-1][0] == 120000
    assert app.root.scheduled[-1][1] == app._tick_anchor_warmer

    # Not foreground: warm pass runs as before.
    monkeypatch.setattr(inventory_scan, "is_game_foreground", lambda: False)
    app._tick_anchor_warmer()
    assert pricer.calls == 1
    assert _drain_queue(app.ui_queue) == [
        ("warmer_done", "Veille cache ISP : 1 job(s)")
    ]
    assert app.errors == []

    # A failing foreground check keeps the previous behavior (launch warmer).
    def _boom() -> bool:
        raise RuntimeError("check unavailable")

    monkeypatch.setattr(inventory_scan, "is_game_foreground", _boom)
    app._tick_anchor_warmer()
    assert pricer.calls == 2
    assert app.errors == []


# ---------------------------------------------------------------------------
# Windows hotkey fallback: letters polled only while Ctrl is held
# ---------------------------------------------------------------------------


class _RecordingWindowsApi:
    def __init__(self) -> None:
        self.pressed: set[int] = set()
        self.vk_calls: list[int] = []

    def get_current_thread_id(self) -> int:
        return 4242

    def make_hook_proc(self, callback: Any) -> Any:
        return callback

    def set_hook(self, proc: Any) -> Any:
        return None  # force the polling fallback

    def unhook(self, hook: Any) -> bool:
        return True

    def call_next_hook(self, n_code: int, w_param: int, l_param: int) -> int:
        return 0

    def post_quit(self, thread_id: int) -> bool:
        return True

    def run_message_loop(self) -> None:
        return

    def get_async_key_state(self, vk: int) -> int:
        self.vk_calls.append(int(vk))
        return 0x8000 if int(vk) in self.pressed else 0


def _wait_for(predicate: Any, timeout: float = 1.5) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return bool(predicate())


def test_windows_fallback_polls_letters_only_when_ctrl_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_api = _RecordingWindowsApi()
    monkeypatch.setattr(hotkey, "IS_WINDOWS", True)
    monkeypatch.setattr(hotkey, "_load_windows_api", lambda: fake_api)
    gate = hotkey.CtrlCGate(ttl_seconds=10.0)
    watcher = hotkey.CtrlCHotkeyWatcher(gate=gate, fallback_poll_interval=0.005)
    watcher.start()
    try:
        assert watcher.state == "fallback"
        assert _wait_for(lambda: len(fake_api.vk_calls) >= 12)
        letter_calls = [
            vk for vk in fake_api.vk_calls if hotkey.VK_A <= vk <= hotkey.VK_Z
        ]
        assert letter_calls == []

        # Ctrl+C still arms through the fallback when Ctrl is pressed.
        fake_api.vk_calls.clear()
        fake_api.pressed = {hotkey.VK_CONTROL, hotkey.VK_C}
        assert _wait_for(lambda: watcher.armed_for_ctrl_c())
        assert watcher.consume_ctrl_c() is True
        assert watcher.consume_ctrl_c() is False
        assert any(
            hotkey.VK_A <= vk <= hotkey.VK_Z for vk in fake_api.vk_calls
        )
    finally:
        watcher.stop()
    assert watcher.state == "stopped"


# ---------------------------------------------------------------------------
# Overlay game-window enumeration filters titles before Win32 process calls
# ---------------------------------------------------------------------------


class _FakeWindowApi:
    def __init__(
        self,
        windows: dict[int, dict[str, Any]],
        foreground: int,
    ) -> None:
        self.windows = windows
        self.foreground = foreground
        self.exe_by_pid = {
            int(info.get("pid", 0)): str(info.get("exe", ""))
            for info in windows.values()
        }
        self.rect_hwnds: list[int] = []
        self.pid_hwnds: list[int] = []
        self.process_pids: list[int] = []

    def get_foreground_window(self) -> int:
        return self.foreground

    def enumerate_windows(self, callback: Any) -> None:
        for hwnd in list(self.windows):
            callback(hwnd, 0)

    def is_window_visible(self, hwnd: int) -> bool:
        return bool(self.windows[hwnd].get("visible", True))

    def is_window_iconic(self, hwnd: int) -> bool:
        return bool(self.windows[hwnd].get("iconic", False))

    def get_window_text(self, hwnd: int) -> str:
        return str(self.windows[hwnd].get("title", ""))

    def get_window_rect(self, hwnd: int) -> tuple[int, int, int, int]:
        self.rect_hwnds.append(int(hwnd))
        return tuple(self.windows[hwnd]["rect"])  # type: ignore[return-value]

    def get_window_pid(self, hwnd: int) -> int:
        self.pid_hwnds.append(int(hwnd))
        return int(self.windows[hwnd].get("pid", 0))

    def process_executable_name(self, pid: int) -> str:
        self.process_pids.append(int(pid))
        return self.exe_by_pid.get(int(pid), "")


def _win(
    title: str,
    rect: tuple[int, int, int, int],
    pid: int,
    exe: str,
) -> dict[str, Any]:
    return {"title": title, "rect": rect, "pid": pid, "exe": exe}


def test_classify_game_window_title_filters_cheaply() -> None:
    classify = overlay_mod._classify_game_window_title
    assert classify("WaystoneOracle", True) == (False, False)
    assert classify("Waystone Oracle — settings", False) == (False, False)
    assert classify("Path of Exile 2", False) == (True, True)
    assert classify("Path of Exile 2", True) == (True, True)
    assert classify("Notepad", False) == (False, False)
    assert classify("Notepad", True) == (False, True)


def test_enumerate_game_windows_windows_skips_process_for_non_game_titles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = _FakeWindowApi(
        {
            10: _win("Path of Exile 2", (0, 0, 100, 100), 110, "pathofexile2.exe"),
            20: _win("WaystoneOracle", (0, 0, 50, 50), 120, "pathofexile2.exe"),
            30: _win("Bloc-notes", (1, 1, 40, 40), 130, "notepad.exe"),
            40: _win("Path of Exile 2", (10, 10, 50, 50), 140, "other.exe"),
        },
        foreground=20,  # WaystoneOracle focused: never inspected as a game.
    )
    monkeypatch.setattr(overlay_mod, "IS_WINDOWS", True)
    monkeypatch.setattr(overlay_mod, "_get_windows_window_api", lambda: api)

    result = overlay_mod._enumerate_game_windows_windows()
    assert result == [((0, 0, 100, 100), False)]
    # Only title-matching windows reached rect/pid/process lookups.
    assert api.rect_hwnds == [10, 40]
    assert api.pid_hwnds == [10, 40]
    assert api.process_pids == [110, 140]


def test_enumerate_game_windows_foreground_exotic_title_and_weak_fallback() -> None:
    api = _FakeWindowApi(
        {
            50: _win("Exotic PoE Title", (200, 100, 80, 80), 150, "pathofexile.exe"),
            60: _win("Path of Exile 2", (0, 0, 40, 40), 160, "other.exe"),
        },
        foreground=50,
    )
    result = overlay_mod._enumerate_game_windows_with_api(api)
    # Strong process match wins over the weak title-only window.
    assert result == [((200, 100, 80, 80), True)]
    assert api.rect_hwnds == [50, 60]
    assert api.process_pids == [150, 160]

    weak_only = _FakeWindowApi(
        {
            40: _win("Path of Exile 2", (10, 10, 50, 50), 140, "other.exe"),
            70: _win("Notepad", (0, 0, 300, 300), 170, "notepad.exe"),
            80: _win("Terminal", (0, 0, 200, 200), 180, "windowsterminal.exe"),
        },
        foreground=70,
    )
    result = overlay_mod._enumerate_game_windows_with_api(weak_only)
    assert result == [((10, 10, 50, 50), False)]
    # Foreground is inspected (process check) but rejected; other non-game
    # windows never reached rect/process calls.
    assert weak_only.rect_hwnds == [40, 70]
    assert weak_only.process_pids == [140, 170]
    assert 80 not in weak_only.rect_hwnds
    assert 180 not in weak_only.process_pids
