"""Tests for the Linux X11 Ctrl+C polling path (no real libX11/keyboard)."""

from __future__ import annotations

import time
from typing import Any

import pytest

from waystone_oracle import hotkey
from waystone_oracle.hotkey import CtrlCGate, CtrlCHotkeyWatcher, _X11KeyboardApi


def _wait_for(predicate: Any, timeout: float = 1.5) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return bool(predicate())


def _collect_actions(
    watcher: CtrlCHotkeyWatcher, count: int, timeout: float = 1.5
) -> list[str]:
    actions: list[str] = []
    deadline = time.monotonic() + timeout
    while len(actions) < count and time.monotonic() < deadline:
        actions.extend(watcher.drain_actions())
        if len(actions) >= count:
            break
        time.sleep(0.005)
    return actions


class _FakeLinuxApi:
    """Headless fake of the libX11 polling layer."""

    def __init__(self) -> None:
        self.state: tuple[bool, bool, bool, bool, set[str]] = (
            False,
            False,
            False,
            False,
            set(),
        )
        self.closed = False
        self.polls = 0

    def set(
        self,
        *,
        ctrl: bool = False,
        alt: bool = False,
        shift: bool = False,
        win: bool = False,
        letters: set[str] | None = None,
    ) -> None:
        self.state = (ctrl, alt, shift, win, set(letters or set()))

    def poll_state(self) -> tuple[bool, bool, bool, bool, set[str]]:
        self.polls += 1
        ctrl, alt, shift, win, letters = self.state
        return ctrl, alt, shift, win, set(letters)

    def close(self) -> None:
        self.closed = True


def _install_linux(monkeypatch: pytest.MonkeyPatch, api: Any) -> None:
    monkeypatch.setattr(hotkey, "IS_WINDOWS", False)
    monkeypatch.setattr(hotkey, "IS_LINUX", True)
    monkeypatch.setattr(hotkey, "_load_linux_api", lambda: api)
    monkeypatch.setattr(hotkey, "_load_platform_api", lambda: api)


def test_linux_fallback_ctrl_c_arms_and_ctrl_e_cancels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeLinuxApi()
    _install_linux(monkeypatch, fake)
    gate = CtrlCGate(ttl_seconds=10.0)
    watcher = CtrlCHotkeyWatcher(gate=gate, fallback_poll_interval=0.005)
    watcher.start()
    try:
        assert watcher.state == "fallback"
        assert watcher._thread is not None

        fake.set(ctrl=True, letters={"C"})
        assert _wait_for(lambda: watcher.armed_for_ctrl_c())

        fake.set(ctrl=True, letters={"E"})
        assert _wait_for(lambda: gate.last_chord == "E")
        assert watcher.armed_for_ctrl_c() is False
        assert watcher.consume_ctrl_c() is False
    finally:
        watcher.stop()
    assert watcher.state == "stopped"
    assert watcher._thread is None
    assert fake.closed is True


def test_linux_ctrl_alt_c_never_arms(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeLinuxApi()
    _install_linux(monkeypatch, fake)
    gate = CtrlCGate(ttl_seconds=10.0)
    watcher = CtrlCHotkeyWatcher(gate=gate, fallback_poll_interval=0.005)
    watcher.start()
    try:
        assert watcher.state == "fallback"
        # Prime an armed Ctrl+C first to ensure Ctrl+Alt+C cancels it.
        fake.set(ctrl=True, letters={"C"})
        assert _wait_for(lambda: watcher.armed_for_ctrl_c())

        fake.set()
        time.sleep(0.02)
        fake.set(ctrl=True, alt=True, letters={"C"})
        assert _wait_for(lambda: gate.last_chord == "ALT+C")
        assert watcher.armed_for_ctrl_c() is False
        assert watcher.consume_ctrl_c() is False

        fake.set()
        time.sleep(0.02)
        fake.set(ctrl=True, shift=True, letters={"C"})
        assert _wait_for(lambda: gate.last_chord == "SHIFT+C")
        assert watcher.armed_for_ctrl_c() is False

        fake.set()
        time.sleep(0.02)
        fake.set(ctrl=True, win=True, letters={"C"})
        assert _wait_for(lambda: gate.last_chord == "WIN+C")
        assert watcher.armed_for_ctrl_c() is False
    finally:
        watcher.stop()


def test_linux_ctrl_alt_i_x_drain_actions(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeLinuxApi()
    _install_linux(monkeypatch, fake)
    gate = CtrlCGate(ttl_seconds=10.0)
    watcher = CtrlCHotkeyWatcher(gate=gate, fallback_poll_interval=0.005)
    watcher.start()
    try:
        assert watcher.state == "fallback"

        fake.set(ctrl=True, alt=True, letters={"I"})
        assert _collect_actions(watcher, 1) == ["inventory_toggle"]
        time.sleep(0.03)
        assert watcher.drain_actions() == []
        assert watcher.armed_for_ctrl_c() is False

        fake.set()
        time.sleep(0.02)
        fake.set(ctrl=True, alt=True, letters={"X"})
        assert _collect_actions(watcher, 1) == ["inventory_clear"]
        time.sleep(0.03)
        assert watcher.drain_actions() == []

        # Extra Shift rejects the action.
        fake.set()
        time.sleep(0.02)
        fake.set(ctrl=True, alt=True, shift=True, letters={"I"})
        time.sleep(0.05)
        assert watcher.drain_actions() == []

        # Extra held letter rejects the action.
        fake.set()
        time.sleep(0.02)
        fake.set(ctrl=True, alt=True, letters={"I", "E"})
        assert _wait_for(lambda: gate.last_chord == "ALT+I")
        assert watcher.drain_actions() == []
    finally:
        watcher.stop()
    assert fake.closed is True


def test_linux_release_then_new_ctrl_c_arms_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeLinuxApi()
    _install_linux(monkeypatch, fake)
    gate = CtrlCGate(ttl_seconds=10.0)
    watcher = CtrlCHotkeyWatcher(gate=gate, fallback_poll_interval=0.005)
    watcher.start()
    try:
        assert watcher.state == "fallback"
        fake.set(ctrl=True, letters={"C"})
        assert _wait_for(lambda: watcher.armed_for_ctrl_c())
        assert watcher.consume_ctrl_c() is True
        assert watcher.consume_ctrl_c() is False

        # Held C must not re-arm on subsequent polls.
        time.sleep(0.03)
        assert watcher.armed_for_ctrl_c() is False

        # Release, then a fresh Ctrl+C arms exactly once again.
        fake.set()
        assert _wait_for(lambda: gate.ctrl_held is False)
        time.sleep(0.02)
        fake.set(ctrl=True, letters={"C"})
        assert _wait_for(lambda: watcher.armed_for_ctrl_c())
        assert watcher.consume_ctrl_c() is True
        assert watcher.consume_ctrl_c() is False
    finally:
        watcher.stop()
    assert watcher.state == "stopped"
    assert fake.closed is True


def test_linux_backend_unavailable_has_no_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(hotkey, "IS_WINDOWS", False)
    monkeypatch.setattr(hotkey, "IS_LINUX", True)
    monkeypatch.setattr(hotkey, "_load_linux_api", lambda: None)
    watcher = CtrlCHotkeyWatcher()
    watcher.start()
    assert watcher.state == "unavailable"
    assert watcher._thread is None
    assert watcher.armed_for_ctrl_c() is False
    assert watcher.consume_ctrl_c() is False
    watcher.stop()
    assert watcher.state == "stopped"
    assert watcher._thread is None


class _FakeX11Lib:
    def __init__(self, data: bytes, query_result: int = 1) -> None:
        self.data = data
        self.query_result = query_result
        self.flushed = 0

    def XQueryKeymap(self, display: Any, buf: Any) -> int:
        if self.query_result:
            for i, value in enumerate(self.data):
                buf[i] = value
        return self.query_result

    def XFlush(self, display: Any) -> int:
        self.flushed += 1
        return 0


def _make_keymap(*keycodes: int) -> bytes:
    buf = bytearray(32)
    for code in keycodes:
        buf[code >> 3] |= 1 << (code & 7)
    return bytes(buf)


def _make_fake_x11_api(data: bytes, query_result: int = 1) -> _X11KeyboardApi:
    api = _X11KeyboardApi.__new__(_X11KeyboardApi)
    api._x11 = _FakeX11Lib(data, query_result)
    api._display = 1
    api._letter_keycodes = {54: "C", 26: "E", 31: "I", 53: "X"}
    api._modifier_keycodes = {
        "ctrl": {37},
        "alt": {64},
        "shift": {50},
        "win": {133},
    }
    return api


def test_x11_poll_state_decodes_keymap_bits() -> None:
    data = _make_keymap(37, 64, 50, 133, 54)
    api = _make_fake_x11_api(data)
    ctrl, alt, shift, win, letters = api.poll_state()
    assert (ctrl, alt, shift, win) == (True, True, True, True)
    assert letters == {"C"}
    assert api._x11.flushed == 1

    api2 = _make_fake_x11_api(_make_keymap(26, 31))
    assert api2.poll_state() == (False, False, False, False, {"E", "I"})


def test_x11_poll_state_error_returns_empty() -> None:
    api = _make_fake_x11_api(_make_keymap(37, 54), query_result=0)
    assert api.poll_state() == (False, False, False, False, set())

    # No display -> harmless empty state.
    api._display = None
    assert api.poll_state() == (False, False, False, False, set())
