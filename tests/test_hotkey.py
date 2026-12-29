"""Tests for the Windows Ctrl+C global keyboard gate (no real keyboard input)."""

from __future__ import annotations

import ctypes
import time
from typing import Any

import pytest

from waystone_oracle import hotkey
from waystone_oracle.hotkey import (
    CTRL_C_GATE_TTL_SECONDS,
    LLKHF_INJECTED,
    LLKHF_LOWER_IL_INJECTED,
    VK_C,
    VK_CONTROL,
    VK_E,
    VK_I,
    VK_LCONTROL,
    VK_LMENU,
    VK_LSHIFT,
    VK_LWIN,
    VK_MENU,
    VK_RMENU,
    VK_RSHIFT,
    VK_RWIN,
    VK_SHIFT,
    VK_X,
    CtrlCGate,
    CtrlCHotkeyWatcher,
)


def _chord(gate: CtrlCGate, letter: str, now: float) -> None:
    vk = ord(letter.upper())
    gate.record_key_event(VK_LCONTROL, True, now=now)
    gate.record_key_event(vk, True, now=now)
    gate.record_key_event(vk, False, now=now)
    gate.record_key_event(VK_LCONTROL, False, now=now)


def _chord_with_modifier(
    gate: CtrlCGate, mod_vk: int, now: float, *, letter: str = "C"
) -> None:
    vk = ord(letter.upper())
    gate.record_key_event(VK_LCONTROL, True, now=now)
    gate.record_key_event(mod_vk, True, now=now)
    gate.record_key_event(vk, True, now=now)
    gate.record_key_event(vk, False, now=now)
    gate.record_key_event(mod_vk, False, now=now)
    gate.record_key_event(VK_LCONTROL, False, now=now)


def _wait_for(predicate: Any, timeout: float = 1.5) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return bool(predicate())


def test_ctrl_c_arms_then_consumes_exactly_once() -> None:
    gate = CtrlCGate()
    _chord(gate, "C", 10.0)
    assert gate.is_armed(10.0) is True
    assert gate.is_armed(11.0) is True
    assert gate.consume_if_ctrl_c(11.0) is True
    assert gate.consume_if_ctrl_c(11.1) is False
    assert gate.is_armed(11.1) is False


def test_ctrl_e_never_arms_and_cancels_prior_ctrl_c() -> None:
    gate = CtrlCGate()
    _chord(gate, "E", 10.0)
    assert gate.is_armed(10.0) is False
    assert gate.consume_if_ctrl_c(10.0) is False

    _chord(gate, "C", 11.0)
    assert gate.is_armed(11.0) is True
    _chord(gate, "E", 11.1)
    assert gate.is_armed(11.2) is False
    assert gate.consume_if_ctrl_c(11.2) is False
    assert gate.last_chord == "E"


def test_other_ctrl_letters_rejected_and_cancel_ctrl_c() -> None:
    for letter in ("A", "E", "F", "V", "X", "Z"):
        gate = CtrlCGate()
        _chord(gate, letter, 5.0)
        assert gate.is_armed(5.0) is False
        assert gate.consume_if_ctrl_c(5.0) is False

    gate = CtrlCGate()
    _chord(gate, "C", 5.0)
    assert gate.is_armed(5.0) is True
    _chord(gate, "V", 5.1)
    assert gate.is_armed(5.2) is False
    assert gate.consume_if_ctrl_c(5.2) is False

    # A non-C chord followed by Ctrl+C still arms on Ctrl+C.
    gate2 = CtrlCGate()
    _chord(gate2, "E", 5.0)
    _chord(gate2, "C", 5.1)
    assert gate2.is_armed(5.2) is True


def test_stale_ctrl_c_expires_after_ttl() -> None:
    assert 1.0 <= CTRL_C_GATE_TTL_SECONDS <= 1.5
    gate = CtrlCGate()
    _chord(gate, "C", 20.0)
    assert gate.is_armed(20.0 + CTRL_C_GATE_TTL_SECONDS) is True
    assert gate.is_armed(21.5) is False
    assert gate.consume_if_ctrl_c(21.5) is False

    custom = CtrlCGate(ttl_seconds=0.25)
    _chord(custom, "C", 1.0)
    assert custom.is_armed(1.24) is True
    assert custom.is_armed(1.26) is False


def test_key_repeat_is_ignored_and_release_allows_new_chord() -> None:
    gate = CtrlCGate()
    gate.record_key_event(VK_LCONTROL, True, now=1.0)
    gate.record_key_event(VK_C, True, now=1.0)
    assert gate.is_armed(1.0) is True
    assert gate.consume_if_ctrl_c(1.0) is True

    # Holding C generates repeat keydowns: must not re-arm.
    gate.record_key_event(VK_C, True, now=1.1)
    gate.record_key_event(VK_C, True, now=1.2)
    assert gate.is_armed(1.2) is False
    assert gate.consume_if_ctrl_c(1.2) is False

    gate.record_key_event(VK_C, False, now=1.3)
    gate.record_key_event(VK_C, True, now=1.4)
    assert gate.is_armed(1.4) is True
    assert gate.consume_if_ctrl_c(1.4) is True

    # Ctrl repeat while held is harmless too.
    gate.record_key_event(VK_CONTROL, True, now=1.5)
    gate.record_key_event(VK_C, False, now=1.5)
    gate.record_key_event(VK_C, True, now=1.6)
    assert gate.is_armed(1.6) is True


def test_repeated_ctrl_c_rearms_even_at_same_timestamp() -> None:
    gate = CtrlCGate()
    _chord(gate, "C", 30.0)
    assert gate.consume_if_ctrl_c(30.0) is True
    assert gate.consume_if_ctrl_c(30.0) is False
    # New physical Ctrl+C (same clock time in a fast test) arms a new sequence.
    _chord(gate, "C", 30.0)
    assert gate.is_armed(30.0) is True
    assert gate.consume_if_ctrl_c(30.0) is True
    assert gate.consume_if_ctrl_c(30.0) is False


def test_note_ctrl_chord_direct_and_explicit_ctrl_down() -> None:
    gate = CtrlCGate()
    gate.note_ctrl_chord("c", now=2.0)
    assert gate.is_armed(2.0) is True
    gate.note_ctrl_chord("e", now=2.1)
    assert gate.is_armed(2.2) is False

    gate2 = CtrlCGate()
    gate2.record_key_event(VK_C, True, ctrl_down=True, now=3.0)
    assert gate2.is_armed(3.0) is True
    gate2.record_key_event(VK_E, True, ctrl_down=True, now=3.1)
    assert gate2.is_armed(3.2) is False

    # Ctrl+C without Ctrl held is not a chord.
    gate3 = CtrlCGate()
    gate3.record_key_event(VK_C, True, now=4.0)
    gate3.record_key_event(VK_C, False, now=4.1)
    assert gate3.is_armed(4.2) is False

    # Empty chord labels are ignored.
    gate3.note_ctrl_chord("", now=4.3)
    assert gate3.last_chord == ""


def test_injected_key_events_are_ignored_completely() -> None:
    gate = CtrlCGate(clock=lambda: 10.0)
    gate.record_key_event(VK_LCONTROL, True)
    # Synthetic Ctrl+Alt+C-style C keydown (from another overlay) is ignored.
    gate.record_key_event(VK_C, True, injected=True)
    assert gate.is_armed() is False
    # Even with explicit modifiers, injected never arms or cancels.
    gate.record_key_event(VK_C, True, ctrl_down=True, injected=True)
    assert gate.is_armed() is False
    assert gate.last_chord == ""
    # Injected modifier events do not change tracked modifier state.
    gate.record_key_event(VK_MENU, True, injected=True)
    assert gate.alt_held is False
    # A real physical C still arms using the physical Ctrl state.
    gate.record_key_event(VK_C, True)
    assert gate.is_armed() is True
    assert gate.consume_if_ctrl_c() is True


def test_injected_chord_does_not_cancel_physical_ctrl_c() -> None:
    gate = CtrlCGate(clock=lambda: 10.0)
    _chord(gate, "C", 10.0)
    assert gate.is_armed() is True
    gate.record_key_event(VK_LCONTROL, True, injected=True)
    gate.record_key_event(VK_MENU, True, injected=True)
    gate.record_key_event(VK_C, True, injected=True)
    assert gate.is_armed() is True
    assert gate.consume_if_ctrl_c() is True


@pytest.mark.parametrize(
    "mod_vk",
    [
        VK_MENU,
        VK_LMENU,
        VK_RMENU,  # AltGr = Ctrl + Right Alt must never look like Ctrl+C
        VK_SHIFT,
        VK_LSHIFT,
        VK_RSHIFT,
        VK_LWIN,
        VK_RWIN,
    ],
)
def test_ctrl_plus_modifier_plus_c_never_arms_or_cancels(mod_vk: int) -> None:
    gate = CtrlCGate(clock=lambda: 10.0)
    _chord_with_modifier(gate, mod_vk, 10.0)
    assert gate.is_armed(10.0) is False
    assert gate.consume_if_ctrl_c(10.0) is False

    # It also cancels an already-armed plain Ctrl+C.
    gate2 = CtrlCGate(clock=lambda: 10.0)
    _chord(gate2, "C", 10.0)
    assert gate2.is_armed(10.0) is True
    _chord_with_modifier(gate2, mod_vk, 10.1)
    assert gate2.is_armed(10.2) is False

    # Releasing the modifier restores plain Ctrl+C arming.
    _chord(gate2, "C", 10.3)
    assert gate2.is_armed(10.3) is True
    assert gate2.consume_if_ctrl_c(10.3) is True


def test_explicit_modifier_flags_and_note_ctrl_chord_modifiers() -> None:
    for kwargs in (
        {"alt_down": True},
        {"shift_down": True},
        {"win_down": True},
        {"alt_down": True, "shift_down": True},
    ):
        gate = CtrlCGate(clock=lambda: 5.0)
        gate.record_key_event(VK_C, True, ctrl_down=True, now=5.0, **kwargs)
        assert gate.is_armed(5.0) is False
        gate2 = CtrlCGate(clock=lambda: 5.0)
        gate2.note_ctrl_chord("C", now=5.0, **kwargs)
        assert gate2.is_armed(5.0) is False

    # Modified explicit chord cancels a previously armed plain Ctrl+C.
    gate3 = CtrlCGate(clock=lambda: 5.0)
    gate3.note_ctrl_chord("C", now=5.0)
    assert gate3.is_armed(5.0) is True
    gate3.note_ctrl_chord("C", now=5.1, shift_down=True)
    assert gate3.is_armed(5.2) is False


def test_modifier_keyup_restores_plain_ctrl_c_arming() -> None:
    for mod_vk in (VK_MENU, VK_LMENU, VK_RMENU, VK_SHIFT, VK_LSHIFT, VK_RSHIFT, VK_LWIN, VK_RWIN):
        gate = CtrlCGate(clock=lambda: 10.0)
        gate.record_key_event(VK_LCONTROL, True)
        gate.record_key_event(mod_vk, True)
        gate.record_key_event(VK_C, True)
        assert gate.is_armed() is False
        gate.record_key_event(VK_C, False)
        gate.record_key_event(mod_vk, False)
        gate.record_key_event(VK_C, True)
        assert gate.is_armed() is True
        assert gate.consume_if_ctrl_c() is True


def test_modifier_release_alone_does_not_arm_held_c() -> None:
    gate = CtrlCGate(clock=lambda: 10.0)
    gate.record_key_event(VK_LCONTROL, True)
    gate.record_key_event(VK_MENU, True)
    gate.record_key_event(VK_C, True)
    assert gate.is_armed() is False
    # AltGr released while C is still held: repeat keydown must not arm.
    gate.record_key_event(VK_MENU, False)
    gate.record_key_event(VK_C, True)
    assert gate.is_armed() is False


def _send_hook_event(
    watcher: CtrlCHotkeyWatcher,
    vk: int,
    *,
    down: bool,
    flags: int = 0,
) -> None:
    kbd = hotkey._KBDLLHOOKSTRUCT(
        vkCode=vk, scanCode=0, flags=flags, time=0, dwExtraInfo=0
    )
    w_param = hotkey._WM_KEYDOWN if down else hotkey._WM_KEYUP
    watcher._hook_callback(0, w_param, ctypes.addressof(kbd))


def test_hook_callback_rejects_injected_events() -> None:
    for flags in (LLKHF_INJECTED, LLKHF_LOWER_IL_INJECTED, LLKHF_INJECTED | LLKHF_LOWER_IL_INJECTED):
        clock = [10.0]
        gate = CtrlCGate(clock=lambda: clock[0])
        watcher = CtrlCHotkeyWatcher(gate=gate)
        watcher._api = _FakeWindowsApi()
        _send_hook_event(watcher, VK_LCONTROL, down=True)
        _send_hook_event(watcher, VK_C, down=True, flags=flags)
        assert gate.is_armed() is False
        # Real physical C still arms after the ignored injected event.
        _send_hook_event(watcher, VK_C, down=True)
        assert gate.is_armed() is True


def test_hook_callback_tracks_modifiers_and_rejects_ctrl_alt_c() -> None:
    clock = [10.0]
    gate = CtrlCGate(clock=lambda: clock[0])
    watcher = CtrlCHotkeyWatcher(gate=gate)
    watcher._api = _FakeWindowsApi()
    _send_hook_event(watcher, VK_LCONTROL, down=True)
    _send_hook_event(watcher, VK_MENU, down=True)
    _send_hook_event(watcher, VK_C, down=True)
    _send_hook_event(watcher, VK_C, down=False)
    assert gate.is_armed() is False
    _send_hook_event(watcher, VK_MENU, down=False)
    _send_hook_event(watcher, VK_C, down=True)
    assert gate.is_armed() is True
    assert gate.consume_if_ctrl_c() is True


def test_get_clipboard_sequence_number_non_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hotkey, "IS_WINDOWS", False)
    assert hotkey.get_clipboard_sequence_number() == 0


def test_watcher_noop_when_not_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hotkey, "IS_WINDOWS", False)
    monkeypatch.setattr(hotkey, "_load_windows_api", lambda: None)
    watcher = CtrlCHotkeyWatcher()
    watcher.start()
    assert watcher.state == "unavailable"
    assert watcher.armed_for_ctrl_c() is False
    assert watcher.consume_ctrl_c() is False
    # Idempotent start and safe repeated stop.
    watcher.start()
    watcher.stop()
    watcher.stop()
    assert watcher.state == "stopped"
    assert watcher._thread is None


def test_watcher_forwards_gate_api() -> None:
    clock = [100.0]
    gate = CtrlCGate(clock=lambda: clock[0])
    watcher = CtrlCHotkeyWatcher(gate=gate)
    gate.note_ctrl_chord("C", now=clock[0])
    assert watcher.armed_for_ctrl_c() is True
    assert watcher.consume_ctrl_c() is True
    assert watcher.armed_for_ctrl_c() is False
    assert watcher.consume_ctrl_c() is False


class _FakeWindowsApi:
    """Headless fake of the Win32 layer: hook install fails -> fallback poll."""

    def __init__(self) -> None:
        self.pressed: set[int] = set()
        self.unhooked = False
        self.quit_posted = False

    def get_current_thread_id(self) -> int:
        return 4242

    def make_hook_proc(self, callback: Any) -> Any:
        return callback

    def set_hook(self, proc: Any) -> Any:
        return None  # force fallback mode

    def unhook(self, hook: Any) -> bool:
        self.unhooked = True
        return True

    def call_next_hook(self, n_code: int, w_param: int, l_param: int) -> int:
        return 0

    def post_quit(self, thread_id: int) -> bool:
        self.quit_posted = True
        return True

    def run_message_loop(self) -> None:
        return

    def get_async_key_state(self, vk: int) -> int:
        return 0x8000 if vk in self.pressed else 0


def test_watcher_fallback_polls_key_state_and_filters_ctrl_e(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_api = _FakeWindowsApi()
    monkeypatch.setattr(hotkey, "IS_WINDOWS", True)
    monkeypatch.setattr(hotkey, "_load_windows_api", lambda: fake_api)
    gate = CtrlCGate(ttl_seconds=10.0)
    watcher = CtrlCHotkeyWatcher(
        gate=gate, fallback_poll_interval=0.005
    )
    watcher.start()
    try:
        assert watcher.state == "fallback"

        fake_api.pressed = {VK_CONTROL, VK_C}
        assert _wait_for(lambda: watcher.armed_for_ctrl_c())

        # Ctrl+E cancels the pending Ctrl+C latch.
        fake_api.pressed = {VK_CONTROL, VK_E}
        assert _wait_for(lambda: gate.last_chord == "E")
        assert watcher.armed_for_ctrl_c() is False
        assert watcher.consume_ctrl_c() is False

        # Release, then a fresh Ctrl+C works.
        fake_api.pressed = set()
        time.sleep(0.02)
        fake_api.pressed = {VK_CONTROL, VK_C}
        assert _wait_for(lambda: watcher.armed_for_ctrl_c())
        assert watcher.consume_ctrl_c() is True
        assert watcher.consume_ctrl_c() is False
    finally:
        watcher.stop()
    assert watcher.state == "stopped"
    assert watcher._hook is None
    assert watcher._thread is None


def test_watcher_fallback_rejects_alt_shift_win_modifiers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_api = _FakeWindowsApi()
    monkeypatch.setattr(hotkey, "IS_WINDOWS", True)
    monkeypatch.setattr(hotkey, "_load_windows_api", lambda: fake_api)
    gate = CtrlCGate(ttl_seconds=10.0)
    watcher = CtrlCHotkeyWatcher(gate=gate, fallback_poll_interval=0.005)
    watcher.start()
    try:
        assert watcher.state == "fallback"
        for mod_vk in (VK_MENU, VK_SHIFT, VK_LWIN):
            fake_api.pressed = set()
            time.sleep(0.03)
            before = gate.last_other_chord_at
            fake_api.pressed = {VK_CONTROL, mod_vk, VK_C}
            assert _wait_for(lambda: gate.last_other_chord_at != before)
            assert watcher.armed_for_ctrl_c() is False
            assert watcher.consume_ctrl_c() is False

        # Release everything, then a physical plain Ctrl+C arms once.
        fake_api.pressed = set()
        time.sleep(0.03)
        fake_api.pressed = {VK_CONTROL, VK_C}
        assert _wait_for(lambda: watcher.armed_for_ctrl_c())
        assert watcher.consume_ctrl_c() is True
        assert watcher.consume_ctrl_c() is False
    finally:
        watcher.stop()
    assert watcher.state == "stopped"


# ---------------------------------------------------------------------------
# Inventory hotkey actions (Ctrl+Alt+I / Ctrl+Alt+X)
# ---------------------------------------------------------------------------


def _chord_ctrl_alt(
    gate: CtrlCGate, letter: str, now: float, *, mod_vks: tuple[int, ...] = ()
) -> None:
    vk = ord(letter.upper())
    gate.record_key_event(VK_LCONTROL, True, now=now)
    gate.record_key_event(VK_LMENU, True, now=now)
    for mod_vk in mod_vks:
        gate.record_key_event(mod_vk, True, now=now)
    gate.record_key_event(vk, True, now=now)
    gate.record_key_event(vk, False, now=now)
    for mod_vk in reversed(mod_vks):
        gate.record_key_event(mod_vk, False, now=now)
    gate.record_key_event(VK_LMENU, False, now=now)
    gate.record_key_event(VK_LCONTROL, False, now=now)


def test_gate_ctrl_alt_i_x_enqueue_actions_in_order_and_drain_clears() -> None:
    gate = CtrlCGate(clock=lambda: 10.0)
    _chord_ctrl_alt(gate, "I", 10.0)
    _chord_ctrl_alt(gate, "X", 10.1)
    _chord_ctrl_alt(gate, "I", 10.2)
    assert gate.drain_actions() == [
        "inventory_toggle",
        "inventory_clear",
        "inventory_toggle",
    ]
    assert gate.drain_actions() == []
    assert gate.drain_actions() == []

    # Direct chord notes with exact modifiers enqueue as well.
    gate.note_ctrl_chord("i", now=11.0, alt_down=True)
    gate.note_ctrl_chord("x", now=11.1, alt_down=True)
    assert gate.drain_actions() == ["inventory_toggle", "inventory_clear"]


def test_gate_plain_ctrl_i_x_and_ctrl_alt_c_never_act_or_arm() -> None:
    gate = CtrlCGate(clock=lambda: 10.0)
    _chord(gate, "I", 10.0)
    _chord(gate, "X", 10.1)
    assert gate.drain_actions() == []
    assert gate.is_armed(10.1) is False

    _chord_ctrl_alt(gate, "C", 10.2)
    assert gate.is_armed(10.2) is False
    assert gate.drain_actions() == []

    _chord_ctrl_alt(gate, "I", 10.3)
    assert gate.is_armed(10.3) is False
    assert gate.consume_if_ctrl_c(10.3) is False
    assert gate.drain_actions() == ["inventory_toggle"]

    # Plain physical Ctrl+C still arms and never queues actions.
    _chord(gate, "C", 10.4)
    assert gate.is_armed(10.4) is True
    assert gate.consume_if_ctrl_c(10.4) is True
    assert gate.drain_actions() == []


def test_gate_action_hotkey_requires_exact_modifiers() -> None:
    for mod_vk in (
        VK_LSHIFT,
        VK_RSHIFT,
        VK_LWIN,
        VK_RWIN,
    ):
        for letter in ("I", "X"):
            gate = CtrlCGate(clock=lambda: 10.0)
            _chord_ctrl_alt(gate, letter, 10.0, mod_vks=(mod_vk,))
            assert gate.drain_actions() == []
            assert gate.is_armed(10.0) is False

    # Plain Alt+I without Ctrl and plain Ctrl+I without Alt never act.
    gate = CtrlCGate(clock=lambda: 10.0)
    gate.record_key_event(VK_LMENU, True, now=10.0)
    gate.record_key_event(VK_I, True, now=10.0)
    gate.record_key_event(VK_I, False, now=10.0)
    gate.record_key_event(VK_LMENU, False, now=10.0)
    assert gate.drain_actions() == []
    assert gate.is_armed(10.0) is False


def test_gate_action_hotkey_repeats_and_other_held_letter() -> None:
    gate = CtrlCGate(clock=lambda: 10.0)
    gate.record_key_event(VK_LCONTROL, True, now=10.0)
    gate.record_key_event(VK_LMENU, True, now=10.0)
    gate.record_key_event(VK_I, True, now=10.0)
    # Auto-repeat while held: no duplicate action.
    gate.record_key_event(VK_I, True, now=10.1)
    gate.record_key_event(VK_I, True, now=10.2)
    assert gate.drain_actions() == ["inventory_toggle"]
    assert gate.is_armed(10.2) is False
    # Release + new press is a fresh action.
    gate.record_key_event(VK_I, False, now=10.3)
    gate.record_key_event(VK_I, True, now=10.4)
    assert gate.drain_actions() == ["inventory_toggle"]
    gate.record_key_event(VK_I, False, now=10.5)
    gate.record_key_event(VK_LMENU, False, now=10.5)
    gate.record_key_event(VK_LCONTROL, False, now=10.5)

    # Another non-modifier letter already held blocks the action chord.
    gate2 = CtrlCGate(clock=lambda: 10.0)
    gate2.record_key_event(VK_LCONTROL, True, now=10.0)
    gate2.record_key_event(VK_LMENU, True, now=10.0)
    gate2.record_key_event(VK_X, True, now=10.0)
    gate2.record_key_event(VK_I, True, now=10.1)
    assert gate2.drain_actions() == ["inventory_clear"]
    gate2.record_key_event(VK_I, False, now=10.2)
    gate2.record_key_event(VK_X, False, now=10.2)
    gate2.record_key_event(VK_I, True, now=10.3)
    assert gate2.drain_actions() == ["inventory_toggle"]


def test_gate_injected_action_hotkey_is_ignored() -> None:
    gate = CtrlCGate(clock=lambda: 10.0)
    gate.record_key_event(VK_LCONTROL, True)
    gate.record_key_event(VK_MENU, True)
    gate.record_key_event(VK_I, True, injected=True)
    gate.record_key_event(VK_X, True, injected=True)
    assert gate.drain_actions() == []
    assert gate.is_armed() is False
    # Explicit modifiers cannot make an injected event act either.
    gate.record_key_event(
        VK_I, True, ctrl_down=True, alt_down=True, injected=True
    )
    assert gate.drain_actions() == []
    # Injected modifier events don't change physical modifier tracking.
    gate.record_key_event(VK_LSHIFT, True, injected=True)
    assert gate.shift_held is False
    # Physical I still triggers normally.
    gate.record_key_event(VK_I, True)
    assert gate.drain_actions() == ["inventory_toggle"]


def test_gate_explicit_action_flags() -> None:
    gate = CtrlCGate(clock=lambda: 10.0)
    gate.record_key_event(VK_I, True, ctrl_down=True, alt_down=True, now=10.0)
    assert gate.drain_actions() == ["inventory_toggle"]
    gate.record_key_event(VK_I, False, now=10.1)
    gate.record_key_event(VK_X, True, ctrl_down=True, alt_down=True, now=10.2)
    assert gate.drain_actions() == ["inventory_clear"]
    gate.record_key_event(VK_X, False, now=10.3)
    # Missing Alt or extra Shift suppresses the action.
    gate.record_key_event(VK_I, True, ctrl_down=True, now=10.4)
    gate.record_key_event(VK_I, False, now=10.5)
    gate.record_key_event(
        VK_X, True, ctrl_down=True, alt_down=True, shift_down=True, now=10.6
    )
    gate.record_key_event(VK_X, False, now=10.7)
    assert gate.drain_actions() == []


def test_hook_callback_action_hotkeys_and_ctrl_c_isolation() -> None:
    clock = [10.0]
    gate = CtrlCGate(clock=lambda: clock[0])
    watcher = CtrlCHotkeyWatcher(gate=gate)
    watcher._api = _FakeWindowsApi()
    _send_hook_event(watcher, VK_LCONTROL, down=True)
    _send_hook_event(watcher, VK_MENU, down=True)
    _send_hook_event(watcher, VK_I, down=True)
    _send_hook_event(watcher, VK_I, down=True)  # repeat ignored
    assert watcher.drain_actions() == ["inventory_toggle"]
    assert watcher.drain_actions() == []
    assert gate.is_armed(clock[0]) is False
    _send_hook_event(watcher, VK_I, down=False)

    _send_hook_event(watcher, VK_X, down=True)
    assert watcher.drain_actions() == ["inventory_clear"]
    _send_hook_event(watcher, VK_X, down=False)

    # Ctrl+Alt+C must still never arm Ctrl+C or queue actions.
    _send_hook_event(watcher, VK_C, down=True)
    _send_hook_event(watcher, VK_C, down=False)
    assert gate.is_armed(clock[0]) is False
    assert watcher.drain_actions() == []

    # Modifier shift suppresses the action until released.
    _send_hook_event(watcher, VK_LSHIFT, down=True)
    _send_hook_event(watcher, VK_I, down=True)
    _send_hook_event(watcher, VK_I, down=False)
    assert watcher.drain_actions() == []
    _send_hook_event(watcher, VK_LSHIFT, down=False)

    # Release Alt: plain physical Ctrl+C arms and never queues actions.
    _send_hook_event(watcher, VK_MENU, down=False)
    _send_hook_event(watcher, VK_C, down=True)
    assert gate.is_armed(clock[0]) is True
    assert watcher.drain_actions() == []
    assert watcher.consume_ctrl_c(clock[0]) is True


def test_hook_callback_injected_action_hotkeys_are_ignored() -> None:
    clock = [10.0]
    gate = CtrlCGate(clock=lambda: clock[0])
    watcher = CtrlCHotkeyWatcher(gate=gate)
    watcher._api = _FakeWindowsApi()
    _send_hook_event(watcher, VK_LCONTROL, down=True)
    _send_hook_event(watcher, VK_MENU, down=True)
    _send_hook_event(watcher, VK_I, down=True, flags=LLKHF_INJECTED)
    _send_hook_event(watcher, VK_I, down=False, flags=LLKHF_INJECTED)
    _send_hook_event(watcher, VK_X, down=True, flags=LLKHF_LOWER_IL_INJECTED)
    _send_hook_event(watcher, VK_X, down=False, flags=LLKHF_LOWER_IL_INJECTED)
    assert watcher.drain_actions() == []
    assert gate.is_armed(clock[0]) is False
    # Real physical hotkey still works afterwards.
    _send_hook_event(watcher, VK_I, down=True)
    assert watcher.drain_actions() == ["inventory_toggle"]
    _send_hook_event(watcher, VK_I, down=False)


def test_watcher_forwards_drain_actions() -> None:
    clock = [100.0]
    gate = CtrlCGate(clock=lambda: clock[0])
    watcher = CtrlCHotkeyWatcher(gate=gate)
    _chord_ctrl_alt(gate, "X", 100.0)
    _chord_ctrl_alt(gate, "I", 100.1)
    assert watcher.drain_actions() == ["inventory_clear", "inventory_toggle"]
    assert watcher.drain_actions() == []
    assert watcher.armed_for_ctrl_c(100.1) is False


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


def test_watcher_fallback_detects_action_hotkeys_with_exact_modifiers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_api = _FakeWindowsApi()
    monkeypatch.setattr(hotkey, "IS_WINDOWS", True)
    monkeypatch.setattr(hotkey, "_load_windows_api", lambda: fake_api)
    gate = CtrlCGate(ttl_seconds=10.0)
    watcher = CtrlCHotkeyWatcher(gate=gate, fallback_poll_interval=0.005)
    watcher.start()
    try:
        assert watcher.state == "fallback"

        # Ctrl+Alt+I enqueues toggle once while held, and doesn't arm Ctrl+C.
        fake_api.pressed = {VK_CONTROL, VK_MENU, VK_I}
        assert _collect_actions(watcher, 1) == ["inventory_toggle"]
        time.sleep(0.04)
        assert watcher.drain_actions() == []
        assert watcher.armed_for_ctrl_c() is False

        # Release, then Ctrl+Alt+X enqueues clear.
        fake_api.pressed = set()
        time.sleep(0.03)
        fake_api.pressed = {VK_CONTROL, VK_MENU, VK_X}
        assert _collect_actions(watcher, 1) == ["inventory_clear"]
        time.sleep(0.04)
        assert watcher.drain_actions() == []
        assert watcher.armed_for_ctrl_c() is False

        # Release and re-press gives a fresh toggle.
        fake_api.pressed = set()
        time.sleep(0.03)
        fake_api.pressed = {VK_CONTROL, VK_MENU, VK_I}
        assert _collect_actions(watcher, 1) == ["inventory_toggle"]

        # Shift/Win modifiers reject the action.
        for mod_vk in (VK_SHIFT, VK_LWIN):
            fake_api.pressed = set()
            time.sleep(0.03)
            fake_api.pressed = {VK_CONTROL, VK_MENU, mod_vk, VK_I}
            time.sleep(0.05)
            assert watcher.drain_actions() == []
            assert watcher.armed_for_ctrl_c() is False

        # Extra letter held simultaneously rejects the action.
        fake_api.pressed = set()
        time.sleep(0.03)
        fake_api.pressed = {VK_CONTROL, VK_MENU, VK_I, VK_X}
        time.sleep(0.05)
        assert watcher.drain_actions() == []

        # Ctrl+Alt+C must never arm Ctrl+C.
        fake_api.pressed = set()
        time.sleep(0.03)
        fake_api.pressed = {VK_CONTROL, VK_MENU, VK_C}
        time.sleep(0.06)
        assert watcher.drain_actions() == []
        assert watcher.armed_for_ctrl_c() is False
        assert watcher.consume_ctrl_c() is False

        # Plain Ctrl+C arms once and never queues actions.
        fake_api.pressed = set()
        time.sleep(0.03)
        fake_api.pressed = {VK_CONTROL, VK_C}
        assert _wait_for(lambda: watcher.armed_for_ctrl_c())
        assert watcher.consume_ctrl_c() is True
        assert watcher.consume_ctrl_c() is False
        assert watcher.drain_actions() == []
    finally:
        watcher.stop()
    assert watcher.state == "stopped"


@pytest.mark.skipif(not hotkey.IS_WINDOWS, reason="Windows hook test")
def test_windows_hook_start_stop_leaves_no_hook_running() -> None:
    watcher = CtrlCHotkeyWatcher()
    try:
        watcher.start()
        assert watcher.state in ("hook", "fallback", "unavailable")
    finally:
        watcher.stop()
    assert watcher.state == "stopped"
    assert watcher._hook is None
    assert watcher._thread is None
    assert watcher.consume_ctrl_c() is False
