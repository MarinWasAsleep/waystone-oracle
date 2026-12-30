from __future__ import annotations

from waystone_oracle.hotkey import CtrlCGate

VK_V = 0x56


def test_a_real_ctrl_v_asks_for_the_next_note() -> None:
    gate = CtrlCGate()
    gate.record_key_event(VK_V, True, ctrl_down=True)
    assert gate.drain_actions() == ["paste"]


def test_injected_or_modified_paste_does_not() -> None:
    gate = CtrlCGate()
    gate.record_key_event(VK_V, True, ctrl_down=True, injected=True)
    gate.record_key_event(VK_V, True, ctrl_down=True, shift_down=True)
    assert gate.drain_actions() == []
