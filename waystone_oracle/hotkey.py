"""Global Ctrl+C keyboard gate for clipboard pricing.

The clipboard watcher in ``gui.py`` polls the Windows clipboard every 100 ms.
Polling alone cannot tell whether a clipboard change came from the user's
Ctrl+C or from another shortcut (notably Ctrl+E in PoE2) that happens to put
Waystone text on the clipboard.  This module installs a low-level Windows
keyboard hook (``WH_KEYBOARD_LL``) on a dedicated daemon thread and feeds key
events into a small, pure, testable :class:`CtrlCGate`.

Only a real Ctrl+C chord arms the gate, and only once (key repeats are
ignored).  Any later Ctrl+letter chord (Ctrl+E included) cancels the arming.
If the hook cannot be installed we fall back to polling ``GetAsyncKeyState``
on a daemon thread; on non-Windows platforms the watcher is a harmless no-op.
"""

from __future__ import annotations

import ctypes
import sys
import threading
import time
from typing import Any, Callable

VK_CONTROL = 0x11
VK_LCONTROL = 0xA2
VK_RCONTROL = 0xA3
VK_MENU = 0x12
VK_LMENU = 0xA4
VK_RMENU = 0xA5
VK_SHIFT = 0x10
VK_LSHIFT = 0xA0
VK_RSHIFT = 0xA1
VK_LWIN = 0x5B
VK_RWIN = 0x5C
VK_C = 0x43
VK_E = 0x45
VK_I = 0x49
VK_X = 0x58
VK_A = 0x41
VK_Z = 0x5A
ACTION_INVENTORY_TOGGLE = "inventory_toggle"
ACTION_INVENTORY_CLEAR = "inventory_clear"
ACTION_PASTE = "paste"  # a real Ctrl+V: the next chained price note is due
CTRL_KEY_VKS = frozenset({VK_CONTROL, VK_LCONTROL, VK_RCONTROL})
ALT_KEY_VKS = frozenset({VK_MENU, VK_LMENU, VK_RMENU})
SHIFT_KEY_VKS = frozenset({VK_SHIFT, VK_LSHIFT, VK_RSHIFT})
WIN_KEY_VKS = frozenset({VK_LWIN, VK_RWIN})
CTRL_C_GATE_TTL_SECONDS = 1.25
LLKHF_INJECTED = 0x10
LLKHF_LOWER_IL_INJECTED = 0x02
IS_WINDOWS = sys.platform == "win32"
IS_LINUX = sys.platform.startswith("linux")


class CtrlCGate:
    """Pure, thread-safe state machine that approves only Ctrl+C chords.

    ``record_key_event`` consumes raw virtual-key down/up events (as delivered
    by the hook).  ``note_ctrl_chord`` lets callers/tests record a completed
    Ctrl+<letter> chord directly (e.g. ``"C"`` or ``"E"``).
    """

    def __init__(
        self,
        *,
        ttl_seconds: float = CTRL_C_GATE_TTL_SECONDS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        try:
            ttl = float(ttl_seconds)
        except (TypeError, ValueError):
            ttl = CTRL_C_GATE_TTL_SECONDS
        self.ttl_seconds = max(0.0, ttl)
        self._clock = clock or time.monotonic
        self._lock = threading.RLock()
        self._ctrl_down = False
        self._alt_down = False
        self._shift_down = False
        self._win_down = False
        self._keys_down: set[int] = set()
        self._chord_seq = 0
        self._ctrl_c_seq = 0
        self._other_chord_seq = 0
        self._consumed_seq = 0
        self._last_ctrl_c_at: float | None = None
        self._last_other_chord_at: float | None = None
        self._last_chord: str = ""
        self._actions: list[str] = []

    def _now(self, now: float | None) -> float:
        if now is None:
            return float(self._clock())
        return float(now)

    @property
    def ctrl_held(self) -> bool:
        with self._lock:
            return self._ctrl_down

    @property
    def alt_held(self) -> bool:
        with self._lock:
            return self._alt_down

    @property
    def shift_held(self) -> bool:
        with self._lock:
            return self._shift_down

    @property
    def win_held(self) -> bool:
        with self._lock:
            return self._win_down

    @property
    def last_ctrl_c_at(self) -> float | None:
        with self._lock:
            return self._last_ctrl_c_at

    @property
    def last_other_chord_at(self) -> float | None:
        with self._lock:
            return self._last_other_chord_at

    @property
    def last_chord(self) -> str:
        with self._lock:
            return self._last_chord

    def note_ctrl_chord(
        self,
        letter: str,
        now: float | None = None,
        *,
        alt_down: bool = False,
        shift_down: bool = False,
        win_down: bool = False,
        allow_action: bool = True,
    ) -> None:
        """Record a Ctrl+<letter> chord.

        Only a plain Ctrl+C (no Alt/Shift/Win) arms the gate. Any other chord,
        including Ctrl+Alt+C / Ctrl+Shift+C / Ctrl+Win+C, cancels arming.
        Exact Ctrl+Alt+I / Ctrl+Alt+X (no Shift/Win, no other key held)
        enqueue the inventory toggle / clear actions.
        """
        ch = str(letter or "").strip().upper()
        if not ch:
            return
        t = self._now(now)
        with self._lock:
            self._chord_seq += 1
            if ch == "C" and not (alt_down or shift_down or win_down):
                self._ctrl_c_seq = self._chord_seq
                self._last_ctrl_c_at = t
                self._last_chord = "C"
            else:
                self._other_chord_seq = self._chord_seq
                self._last_other_chord_at = t
                if ch == "C":
                    mods = []
                    if alt_down:
                        mods.append("ALT")
                    if shift_down:
                        mods.append("SHIFT")
                    if win_down:
                        mods.append("WIN")
                    self._last_chord = "+".join(mods + ["C"])
                else:
                    self._last_chord = ch
                if ch == "V" and allow_action and not (alt_down or shift_down or win_down):
                    self._actions.append(ACTION_PASTE)
                if allow_action and alt_down and not (shift_down or win_down):
                    if ch == "I":
                        self._actions.append(ACTION_INVENTORY_TOGGLE)
                    elif ch == "X":
                        self._actions.append(ACTION_INVENTORY_CLEAR)

    def drain_actions(self) -> list[str]:
        """Return and clear queued hotkey actions in chronological order."""
        with self._lock:
            actions = self._actions
            self._actions = []
            return actions

    def note_other_chord(self, label: str, now: float | None = None) -> None:
        """Record a non-Ctrl+C chord/rejection; always cancels pending arming."""
        txt = str(label or "OTHER").strip().upper() or "OTHER"
        if txt == "C":
            txt = "CTRL+C"
        t = self._now(now)
        with self._lock:
            self._chord_seq += 1
            self._other_chord_seq = self._chord_seq
            self._last_other_chord_at = t
            self._last_chord = txt

    def record_key_event(
        self,
        vk: int,
        is_down: bool,
        *,
        ctrl_down: bool | None = None,
        alt_down: bool | None = None,
        shift_down: bool | None = None,
        win_down: bool | None = None,
        injected: bool = False,
        now: float | None = None,
    ) -> None:
        """Feed one virtual-key event.

        Injected/synthetic events are ignored completely: they never arm the
        gate, never cancel a physical chord, and never update modifier state.
        Key repeats are ignored as well.
        """
        if injected:
            return
        try:
            vk_code = int(vk)
        except (TypeError, ValueError):
            return
        down = bool(is_down)
        t = self._now(now)
        with self._lock:
            if vk_code in CTRL_KEY_VKS:
                self._ctrl_down = down
                if not down:
                    self._keys_down.discard(vk_code)
                return
            if vk_code in ALT_KEY_VKS:
                self._alt_down = down
                if not down:
                    self._keys_down.discard(vk_code)
                return
            if vk_code in SHIFT_KEY_VKS:
                self._shift_down = down
                if not down:
                    self._keys_down.discard(vk_code)
                return
            if vk_code in WIN_KEY_VKS:
                self._win_down = down
                if not down:
                    self._keys_down.discard(vk_code)
                return
            if not down:
                self._keys_down.discard(vk_code)
                return
            if vk_code in self._keys_down:
                # Auto-repeat while the key is held: never a new chord.
                return
            other_keys_down = bool(self._keys_down)
            self._keys_down.add(vk_code)
            ctrl_held = self._ctrl_down if ctrl_down is None else bool(ctrl_down)
            alt_held = self._alt_down if alt_down is None else bool(alt_down)
            shift_held = self._shift_down if shift_down is None else bool(shift_down)
            win_held = self._win_down if win_down is None else bool(win_down)
            if ctrl_held and VK_A <= vk_code <= VK_Z:
                letter = chr(vk_code)
                self.note_ctrl_chord(
                    letter,
                    now=t,
                    alt_down=alt_held,
                    shift_down=shift_held,
                    win_down=win_held,
                    allow_action=not other_keys_down,
                )

    def _is_armed_locked(self, now: float) -> bool:
        if self._ctrl_c_seq <= 0:
            return False
        if self._ctrl_c_seq <= self._other_chord_seq:
            return False
        if self._ctrl_c_seq <= self._consumed_seq:
            return False
        if self._last_ctrl_c_at is None:
            return False
        age = now - self._last_ctrl_c_at
        return 0.0 <= age <= self.ttl_seconds

    def is_armed(self, now: float | None = None) -> bool:
        t = self._now(now)
        with self._lock:
            return self._is_armed_locked(t)

    def consume_if_ctrl_c(self, now: float | None = None) -> bool:
        """Return True exactly once per valid Ctrl+C chord."""
        t = self._now(now)
        with self._lock:
            if not self._is_armed_locked(t):
                return False
            self._consumed_seq = self._ctrl_c_seq
            return True


# ---------------------------------------------------------------------------
# Windows low-level keyboard hook (ctypes only, stdlib)
# ---------------------------------------------------------------------------

_WH_KEYBOARD_LL = 13
_WM_KEYDOWN = 0x0100
_WM_KEYUP = 0x0101
_WM_SYSKEYDOWN = 0x0104
_WM_SYSKEYUP = 0x0105
_WM_QUIT = 0x0012


class _KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", ctypes.c_ulong),
        ("scanCode", ctypes.c_ulong),
        ("flags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _Win32KeyboardApi:
    """Thin ctypes wrapper around the Win32 calls used by the hook thread."""

    def __init__(self) -> None:
        from ctypes import wintypes

        self._wintypes = wintypes
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.HOOKPROC = ctypes.WINFUNCTYPE(
            ctypes.c_ssize_t,
            ctypes.c_int,
            ctypes.c_size_t,
            ctypes.c_ssize_t,
        )

        self.user32.SetWindowsHookExW.argtypes = [
            ctypes.c_int,
            self.HOOKPROC,
            ctypes.c_void_p,
            ctypes.c_ulong,
        ]
        self.user32.SetWindowsHookExW.restype = ctypes.c_void_p
        self.user32.CallNextHookEx.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_size_t,
            ctypes.c_ssize_t,
        ]
        self.user32.CallNextHookEx.restype = ctypes.c_ssize_t
        self.user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
        self.user32.UnhookWindowsHookEx.restype = ctypes.c_int
        self.user32.GetMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG),
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_uint,
        ]
        self.user32.GetMessageW.restype = ctypes.c_int
        self.user32.PostThreadMessageW.argtypes = [
            ctypes.c_ulong,
            ctypes.c_uint,
            ctypes.c_size_t,
            ctypes.c_ssize_t,
        ]
        self.user32.PostThreadMessageW.restype = ctypes.c_int
        self.user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        self.user32.GetAsyncKeyState.restype = ctypes.c_short
        self.kernel32.GetCurrentThreadId.argtypes = []
        self.kernel32.GetCurrentThreadId.restype = ctypes.c_ulong
        self.kernel32.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
        self.kernel32.GetModuleHandleW.restype = ctypes.c_void_p

    def get_current_thread_id(self) -> int:
        return int(self.kernel32.GetCurrentThreadId())

    def make_hook_proc(self, callback: Callable[[int, int, int], int]) -> Any:
        def _dispatch(n_code: int, w_param: int, l_param: int) -> int:
            return int(callback(n_code, w_param, l_param))

        return self.HOOKPROC(_dispatch)

    def set_hook(self, proc: Any) -> Any:
        module = self.kernel32.GetModuleHandleW(None)
        return self.user32.SetWindowsHookExW(_WH_KEYBOARD_LL, proc, module, 0)

    def unhook(self, hook: Any) -> bool:
        if not hook:
            return False
        return bool(self.user32.UnhookWindowsHookEx(hook))

    def call_next_hook(self, n_code: int, w_param: int, l_param: int) -> int:
        return int(self.user32.CallNextHookEx(None, n_code, w_param, l_param))

    def post_quit(self, thread_id: int) -> bool:
        return bool(
            self.user32.PostThreadMessageW(int(thread_id), _WM_QUIT, 0, 0)
        )

    def run_message_loop(self) -> None:
        msg = self._wintypes.MSG()
        while True:
            result = self.user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if result <= 0:
                break

    def get_async_key_state(self, vk: int) -> int:
        return int(self.user32.GetAsyncKeyState(int(vk)))


# ---------------------------------------------------------------------------
# Linux X11/XWayland keyboard state polling (ctypes only, stdlib)
# ---------------------------------------------------------------------------

_X11_SHIFT_MASK = 0xFFE1
_X11_CONTROL_MASK = 0xFFE3
_X11_ALT_MASK = 0xFFE9
_X11_SUPER_MASK = 0xFFEB


class _X11KeyboardApi:
    """Thin ctypes wrapper around libX11 used to poll the global keymap.

    Only constructed on Linux.  Raises (caught by ``_load_linux_api``) when
    libX11 or the X display is unavailable so callers degrade gracefully.
    """

    def __init__(self) -> None:
        if not IS_LINUX:
            raise OSError("X11 backend is only available on Linux")
        self._x11 = ctypes.CDLL("libX11.so.6")
        self._x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        self._x11.XOpenDisplay.restype = ctypes.c_void_p
        self._x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        self._x11.XCloseDisplay.restype = ctypes.c_int
        self._x11.XStringToKeysym.argtypes = [ctypes.c_char_p]
        self._x11.XStringToKeysym.restype = ctypes.c_ulong
        self._x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        self._x11.XKeysymToKeycode.restype = ctypes.c_ubyte
        self._x11.XQueryKeymap.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        self._x11.XQueryKeymap.restype = ctypes.c_int
        self._x11.XFlush.argtypes = [ctypes.c_void_p]
        self._x11.XFlush.restype = ctypes.c_int

        display = self._x11.XOpenDisplay(None)
        if not display:
            raise OSError("XOpenDisplay failed")
        self._display: Any = display
        self._letter_keycodes: dict[int, str] = {}
        self._modifier_keycodes: dict[str, set[int]] = {
            "ctrl": set(),
            "alt": set(),
            "shift": set(),
            "win": set(),
        }
        self._refresh_keycodes()
        try:
            self._x11.XFlush(self._display)
        except Exception:
            pass

    def _keycode_for_keysym(self, keysym: int) -> int:
        try:
            code = int(self._x11.XKeysymToKeycode(self._display, keysym))
        except Exception:
            return 0
        return code if 0 < code < 256 else 0

    def _refresh_keycodes(self) -> None:
        if not self._display:
            return
        letters: dict[int, str] = {}
        for index in range(26):
            letter = chr(ord("A") + index)
            try:
                keysym = int(
                    self._x11.XStringToKeysym(letter.lower().encode("ascii"))
                )
            except Exception:
                keysym = 0
            code = self._keycode_for_keysym(keysym) if keysym else 0
            if code:
                letters[code] = letter
        self._letter_keycodes = letters

        modifiers: dict[str, set[int]] = {
            "ctrl": set(),
            "alt": set(),
            "shift": set(),
            "win": set(),
        }
        modifier_keysyms = {
            "ctrl": (_X11_CONTROL_MASK, 0xFFE4),  # Control_L / Control_R
            "alt": (_X11_ALT_MASK, 0xFFEA),  # Alt_L / Alt_R
            "shift": (_X11_SHIFT_MASK, 0xFFE2),  # Shift_L / Shift_R
            "win": (_X11_SUPER_MASK, 0xFFEC),  # Super_L / Super_R
        }
        for name, keysyms in modifier_keysyms.items():
            for keysym in keysyms:
                code = self._keycode_for_keysym(keysym)
                if code:
                    modifiers[name].add(code)
        self._modifier_keycodes = modifiers

    @staticmethod
    def _bit_set(buf: bytes | bytearray | memoryview, keycode: int) -> bool:
        if keycode <= 0 or keycode >= 256:
            return False
        if len(buf) < 32:
            return False
        return bool(buf[keycode >> 3] & (1 << (keycode & 7)))

    def _decode_keymap(
        self, buf: bytes | bytearray | memoryview
    ) -> tuple[bool, bool, bool, bool, set[str]]:
        ctrl_down = any(
            self._bit_set(buf, code) for code in self._modifier_keycodes["ctrl"]
        )
        alt_down = any(
            self._bit_set(buf, code) for code in self._modifier_keycodes["alt"]
        )
        shift_down = any(
            self._bit_set(buf, code) for code in self._modifier_keycodes["shift"]
        )
        win_down = any(
            self._bit_set(buf, code) for code in self._modifier_keycodes["win"]
        )
        pressed: set[str] = set()
        for code, letter in self._letter_keycodes.items():
            if self._bit_set(buf, code):
                pressed.add(letter)
        return ctrl_down, alt_down, shift_down, win_down, pressed

    def poll_state(self) -> tuple[bool, bool, bool, bool, set[str]]:
        empty: tuple[bool, bool, bool, bool, set[str]] = (
            False,
            False,
            False,
            False,
            set(),
        )
        if not self._display:
            return empty
        try:
            if not self._letter_keycodes or not any(
                self._modifier_keycodes.values()
            ):
                self._refresh_keycodes()
            buf = ctypes.create_string_buffer(32)
            if not self._x11.XQueryKeymap(self._display, buf):
                return (False, False, False, False, set())
            try:
                self._x11.XFlush(self._display)
            except Exception:
                pass
            return self._decode_keymap(buf.raw)
        except Exception:
            return (False, False, False, False, set())

    def close(self) -> None:
        with getattr(self, "_close_lock", _X11_CLOSE_LOCK):
            display = getattr(self, "_display", None)
            self._display = None
            if display:
                try:
                    self._x11.XCloseDisplay(display)
                except Exception:
                    pass


_X11_CLOSE_LOCK = threading.Lock()


_WINDOWS_API: Any = None
_WINDOWS_API_TRIED = False
_WINDOWS_API_LOCK = threading.Lock()

_LINUX_API: Any = None
_LINUX_API_TRIED = False
_LINUX_API_LOCK = threading.Lock()


def _load_windows_api() -> Any:
    global _WINDOWS_API, _WINDOWS_API_TRIED
    if not IS_WINDOWS:
        return None
    with _WINDOWS_API_LOCK:
        if not _WINDOWS_API_TRIED:
            _WINDOWS_API_TRIED = True
            try:
                _WINDOWS_API = _Win32KeyboardApi()
            except Exception:
                _WINDOWS_API = None
        return _WINDOWS_API


def _load_linux_api() -> Any:
    global _LINUX_API, _LINUX_API_TRIED
    if not IS_LINUX:
        return None
    with _LINUX_API_LOCK:
        if not _LINUX_API_TRIED:
            _LINUX_API_TRIED = True
            try:
                _LINUX_API = _X11KeyboardApi()
            except Exception:
                _LINUX_API = None
        return _LINUX_API


def _load_platform_api() -> Any:
    if IS_WINDOWS:
        return _load_windows_api()
    if IS_LINUX:
        return _load_linux_api()
    return None


def _async_key_down(api: Any, *vks: int) -> bool:
    """Best-effort OR of GetAsyncKeyState high bits; False on any failure."""
    if api is None:
        return False
    try:
        for vk in vks:
            if int(api.get_async_key_state(int(vk))) & 0x8000:
                return True
    except Exception:
        return False
    return False


def get_clipboard_sequence_number() -> int:
    """Return the Win32 clipboard sequence number, or 0 when unavailable."""
    if not IS_WINDOWS:
        return 0
    try:
        func = ctypes.windll.user32.GetClipboardSequenceNumber  # type: ignore[attr-defined]
        func.restype = ctypes.c_uint
        return int(func())
    except Exception:
        return 0


class CtrlCHotkeyWatcher:
    """Global Ctrl+C listener usable from the GUI clipboard poller.

    ``consume_ctrl_c()`` returns True once for a genuine Ctrl+C chord and
    False for Ctrl+E / other clipboard changes.  The watcher never blocks the
    Tk main thread and degrades gracefully when a keyboard hook is unavailable.
    """

    def __init__(
        self,
        gate: CtrlCGate | None = None,
        *,
        ttl_seconds: float = CTRL_C_GATE_TTL_SECONDS,
        fallback_poll_interval: float = 0.025,
    ) -> None:
        self.gate = gate if gate is not None else CtrlCGate(ttl_seconds=ttl_seconds)
        self._fallback_poll_interval = max(0.005, float(fallback_poll_interval))
        self._lock = threading.RLock()
        self._ready_event = threading.Event()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._started = False
        self._state = "stopped"
        self._api: Any = None
        self._hook: Any = None
        self._hook_proc: Any = None
        self._thread_id: int | None = None

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    def start(self) -> "CtrlCHotkeyWatcher":
        with self._lock:
            if self._started:
                return self
            self._started = True
            self._stop_event.clear()
            self._ready_event.clear()
            self._api = _load_platform_api()
            if self._api is None:
                self._state = "unavailable"
                self._ready_event.set()
                return self
            self._state = "starting"
            thread = threading.Thread(
                target=self._thread_main,
                daemon=True,
                name="CtrlCHotkeyListener",
            )
            self._thread = thread
        try:
            thread.start()
        except Exception:
            with self._lock:
                self._started = False
                self._state = "unavailable"
                self._thread = None
            self._ready_event.set()
            return self
        # Wait briefly for hook installation / fallback startup, never hang.
        self._ready_event.wait(timeout=1.0)
        return self

    def armed_for_ctrl_c(self, now: float | None = None) -> bool:
        return self.gate.is_armed(now)

    def consume_ctrl_c(self, now: float | None = None) -> bool:
        return self.gate.consume_if_ctrl_c(now)

    def drain_actions(self) -> list[str]:
        """Return and clear queued global hotkey actions (thread-safe)."""
        return self.gate.drain_actions()

    def stop(self) -> None:
        with self._lock:
            was_active = self._started or self._thread is not None
            self._started = False
            self._stop_event.set()
            thread = self._thread
            api = self._api
        if not was_active:
            with self._lock:
                self._state = "stopped"
            return
        if (
            IS_WINDOWS
            and api is not None
            and thread is not None
            and thread is not threading.current_thread()
            and thread.is_alive()
        ):
            deadline = time.monotonic() + 2.0
            while thread.is_alive() and time.monotonic() < deadline:
                thread_id = self._thread_id
                if thread_id:
                    try:
                        api.post_quit(thread_id)
                    except Exception:
                        pass
                thread.join(timeout=0.05)
        if (
            thread is not None
            and thread is not threading.current_thread()
            and thread.is_alive()
        ):
            thread.join(timeout=0.5)
        with self._lock:
            hook = self._hook
            if hook is not None and api is not None:
                try:
                    api.unhook(hook)
                except Exception:
                    pass
            self._hook = None
            self._thread_id = None
            if thread is None or not thread.is_alive():
                self._thread = None
                self._hook_proc = None
            self._state = "stopped"
        if (
            not IS_WINDOWS
            and api is not None
            and hasattr(api, "close")
        ):
            try:
                api.close()
            except Exception:
                pass

    def _thread_main(self) -> None:
        api = self._api
        hook: Any = None
        hook_proc: Any = None
        hook_installed = False
        try:
            if api is None or self._stop_event.is_set():
                with self._lock:
                    self._state = "unavailable"
                return
            if not IS_WINDOWS and hasattr(api, "poll_state"):
                with self._lock:
                    self._state = "fallback"
                    self._hook = None
                    self._hook_proc = None
                self._ready_event.set()
                if not self._stop_event.is_set():
                    self._run_linux_fallback_loop()
                return
            try:
                with self._lock:
                    self._thread_id = api.get_current_thread_id()
                if self._stop_event.is_set():
                    return
                hook_proc = api.make_hook_proc(self._hook_callback)
                with self._lock:
                    self._hook_proc = hook_proc
                hook = api.set_hook(hook_proc)
                if hook:
                    with self._lock:
                        self._hook = hook
                    hook_installed = True
            except Exception:
                hook = None
                hook_installed = False

            if hook_installed:
                with self._lock:
                    self._state = "hook"
                self._ready_event.set()
                try:
                    api.run_message_loop()
                except Exception:
                    pass
            else:
                with self._lock:
                    self._state = "fallback"
                    self._hook = None
                    self._hook_proc = None
                hook_proc = None
                self._ready_event.set()
                if not self._stop_event.is_set():
                    self._run_fallback_loop()
        finally:
            if hook_installed and api is not None and hook is not None:
                try:
                    api.unhook(hook)
                except Exception:
                    pass
            with self._lock:
                self._hook = None
                self._thread_id = None
                self._hook_proc = None
                if self._stop_event.is_set():
                    self._state = "stopped"
                elif self._state == "hook":
                    # Hook message loop ended unexpectedly without stop().
                    self._state = "unavailable"
            self._ready_event.set()

    def _hook_callback(self, n_code: int, w_param: int, l_param: int) -> int:
        try:
            if n_code == 0 and not self._stop_event.is_set():
                try:
                    kbd_ptr = ctypes.cast(
                        ctypes.c_void_p(int(l_param)),
                        ctypes.POINTER(_KBDLLHOOKSTRUCT),
                    )
                    kbd = kbd_ptr.contents
                    vk = int(kbd.vkCode)
                    flags = int(kbd.flags)
                    injected = bool(
                        flags & (LLKHF_INJECTED | LLKHF_LOWER_IL_INJECTED)
                    )
                    is_down = w_param in (_WM_KEYDOWN, _WM_SYSKEYDOWN)
                    is_up = w_param in (_WM_KEYUP, _WM_SYSKEYUP)
                    if is_down or is_up:
                        if is_down and not injected and VK_A <= vk <= VK_Z:
                            api = self._api
                            ctrl_down = bool(self.gate.ctrl_held) or _async_key_down(
                                api, VK_CONTROL, VK_LCONTROL, VK_RCONTROL
                            )
                            alt_down = bool(self.gate.alt_held) or _async_key_down(
                                api, VK_MENU, VK_LMENU, VK_RMENU
                            )
                            shift_down = bool(self.gate.shift_held) or _async_key_down(
                                api, VK_SHIFT, VK_LSHIFT, VK_RSHIFT
                            )
                            win_down = bool(self.gate.win_held) or _async_key_down(
                                api, VK_LWIN, VK_RWIN
                            )
                            self.gate.record_key_event(
                                vk,
                                True,
                                ctrl_down=ctrl_down,
                                alt_down=alt_down,
                                shift_down=shift_down,
                                win_down=win_down,
                                injected=injected,
                            )
                        else:
                            # Modifier tracking (and rejected injected events).
                            self.gate.record_key_event(
                                vk, is_down, injected=injected
                            )
                except Exception:
                    pass
            api = self._api
            if api is not None:
                return int(api.call_next_hook(n_code, w_param, l_param))
        except Exception:
            pass
        return 0

    def _run_fallback_loop(self) -> None:
        api = self._api
        if api is None:
            return
        previous: set[int] = set()
        while not self._stop_event.is_set():
            try:
                ctrl_down = _async_key_down(
                    api, VK_CONTROL, VK_LCONTROL, VK_RCONTROL
                )
                pressed: set[int] = set()
                if ctrl_down:
                    alt_down = _async_key_down(api, VK_MENU, VK_LMENU, VK_RMENU)
                    shift_down = _async_key_down(
                        api, VK_SHIFT, VK_LSHIFT, VK_RSHIFT
                    )
                    win_down = _async_key_down(api, VK_LWIN, VK_RWIN)
                    for vk in range(VK_A, VK_Z + 1):
                        if api.get_async_key_state(vk) & 0x8000:
                            pressed.add(vk)
                    modifiers_held = alt_down or shift_down or win_down
                    for vk in sorted(pressed - previous):
                        letter = chr(vk)
                        if vk == VK_C:
                            if modifiers_held or len(pressed) != 1:
                                label = "CTRL+C"
                                if alt_down:
                                    label = "ALT+C"
                                elif shift_down:
                                    label = "SHIFT+C"
                                elif win_down:
                                    label = "WIN+C"
                                self.gate.note_other_chord(label)
                            else:
                                self.gate.note_ctrl_chord("C")
                        elif (
                            vk in (VK_I, VK_X)
                            and alt_down
                            and not (shift_down or win_down)
                        ):
                            if len(pressed) == 1:
                                self.gate.note_ctrl_chord(
                                    letter,
                                    alt_down=True,
                                    shift_down=False,
                                    win_down=False,
                                )
                            else:
                                self.gate.note_other_chord("ALT+" + letter)
                        else:
                            self.gate.note_ctrl_chord(
                                letter,
                                alt_down=alt_down,
                                shift_down=shift_down,
                                win_down=win_down,
                            )
                previous = pressed
            except Exception:
                pass
            self._stop_event.wait(self._fallback_poll_interval)

    def _run_linux_fallback_loop(self) -> None:
        api = self._api
        if api is None or not hasattr(api, "poll_state"):
            return
        previous: set[str] = set()
        while not self._stop_event.is_set():
            try:
                (
                    ctrl_down,
                    alt_down,
                    shift_down,
                    win_down,
                    pressed,
                ) = api.poll_state()
                pressed = {str(letter).upper() for letter in (pressed or set())}
                if ctrl_down:
                    modifiers_held = alt_down or shift_down or win_down
                    for letter in sorted(pressed - previous):
                        if letter == "C":
                            if modifiers_held or len(pressed) != 1:
                                label = "CTRL+C"
                                if alt_down:
                                    label = "ALT+C"
                                elif shift_down:
                                    label = "SHIFT+C"
                                elif win_down:
                                    label = "WIN+C"
                                self.gate.note_other_chord(label)
                            else:
                                self.gate.note_ctrl_chord("C")
                        elif (
                            letter in ("I", "X")
                            and alt_down
                            and not (shift_down or win_down)
                        ):
                            if len(pressed) == 1:
                                self.gate.note_ctrl_chord(
                                    letter,
                                    alt_down=True,
                                    shift_down=False,
                                    win_down=False,
                                )
                            else:
                                self.gate.note_other_chord("ALT+" + letter)
                        else:
                            self.gate.note_ctrl_chord(
                                letter,
                                alt_down=alt_down,
                                shift_down=shift_down,
                                win_down=win_down,
                            )
                previous = pressed
            except Exception:
                pass
            self._stop_event.wait(self._fallback_poll_interval)
