"""Inventory hover-scan mode: sweep the mouse over Waystones to price them all.

Uses only ctypes Win32 calls (no game memory reading, no external packages):

* ``GetCursorPos`` to follow the cursor,
* ``GetForegroundWindow`` (+ title / process image name) so scanning only
  happens while Path of Exile 2 is the foreground window,
* ``SendInput`` to trigger the game's own advanced item copy shortcut
  (Ctrl+Alt+C) — exactly like other PoE overlays do,
* ``GetClipboardSequenceNumber`` + the Unicode clipboard text to collect the
  copied item description *only* when a fresh copy actually landed.

The scanner is deliberately dependency-injected and clock-driven (``tick()``)
so it can be tested without Windows APIs, real input or real clipboard access.
Importing this module on a non-Windows platform is harmless: the Win32
helpers degrade to no-ops.
"""

from __future__ import annotations

import ctypes
import hashlib
import math
import sys
import time
from dataclasses import dataclass
from typing import Any, Callable

from waystone_oracle.parser import parse_waystone_clipboard

IS_WINDOWS = sys.platform == "win32"

# ---------------------------------------------------------------------------
# Tunables (also exposed as constructor defaults for tests/GUI)
# ---------------------------------------------------------------------------

DEFAULT_INTERVAL_SEC = 0.09
DEFAULT_MOVE_THRESHOLD_PX = 6.0
DEFAULT_COPY_SETTLE_SEC = 0.06
DEFAULT_COPY_TIMEOUT_SEC = 0.20
DEFAULT_IDLE_RETRY_SEC = 0.30
DEFAULT_TICK_MS = 30

DEFAULT_GRID_COLS = 12
DEFAULT_GRID_ROWS = 5
_MAX_GRID_COORD = 1_000_000
_MAX_GRID_SIZE = 100_000
_MAX_GRID_DIM = 1_000

# Win32 constants
CF_UNICODETEXT = 13
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002

VK_CONTROL = 0x11
VK_MENU = 0x12  # Alt
VK_C = 0x43

GAME_TITLE_SUBSTRINGS: tuple[str, ...] = ("path of exile",)
GAME_PROCESS_NAMES: tuple[str, ...] = (
    "pathofexile2.exe",
    "pathofexilesteam.exe",
    "pathofexile.exe",
    "pathofexile2steam.exe",
)


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def derive_marker_key(text: str | None, item: Any = None) -> str:
    """Stable dedupe key for a scanned Waystone.

    Prefers a hash of the normalized clipboard text (identical copy => same
    key), then the item id, then a deterministic hash of the item's fields.
    """
    normalized = " ".join(str(text or "").replace("\r\n", "\n").split())
    if normalized:
        digest = hashlib.sha1(normalized.encode("utf-8", "replace")).hexdigest()[:16]
        return f"ws:{digest}"
    item_id = getattr(item, "item_id", None)
    if item_id:
        return f"id:{item_id}"
    parts = [
        str(getattr(item, "tier", "")),
        str(getattr(item, "corrupted", "")),
        str(getattr(item, "revives", "")),
        str(getattr(item, "name", "")),
        str(getattr(item, "base_type", "")),
    ]
    digest = hashlib.sha1("|".join(parts).encode("utf-8", "replace")).hexdigest()[:16]
    return f"item:{digest}"


def _safe_clamped_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        try:
            as_float = float(value)
            if not math.isfinite(as_float):
                raise ValueError("non-finite")
            number = int(as_float)
        except (TypeError, ValueError, OverflowError):
            number = default
    if number < minimum:
        return minimum
    if number > maximum:
        return maximum
    return number


@dataclass(frozen=True)
class InventoryGridRegion:
    """Calibrated inventory grid rectangle in screen coordinates.

    The region covers ``cols`` x ``rows`` cells (12 x 5 for the standard
    stash/inventory grid).  Invalid dimensions are clamped/defaulted so the
    object is always safe to hold; :func:`normalize_inventory_region` treats
    zero width/height as uncalibrated.
    """

    x: int
    y: int
    width: int
    height: int
    cols: int = DEFAULT_GRID_COLS
    rows: int = DEFAULT_GRID_ROWS

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "x",
            _safe_clamped_int(self.x, 0, -_MAX_GRID_COORD, _MAX_GRID_COORD),
        )
        object.__setattr__(
            self,
            "y",
            _safe_clamped_int(self.y, 0, -_MAX_GRID_COORD, _MAX_GRID_COORD),
        )
        object.__setattr__(
            self,
            "width",
            _safe_clamped_int(self.width, 0, 0, _MAX_GRID_SIZE),
        )
        object.__setattr__(
            self,
            "height",
            _safe_clamped_int(self.height, 0, 0, _MAX_GRID_SIZE),
        )
        cols = _safe_clamped_int(self.cols, DEFAULT_GRID_COLS, 0, _MAX_GRID_DIM)
        if cols <= 0:
            cols = DEFAULT_GRID_COLS
        rows = _safe_clamped_int(self.rows, DEFAULT_GRID_ROWS, 0, _MAX_GRID_DIM)
        if rows <= 0:
            rows = DEFAULT_GRID_ROWS
        object.__setattr__(self, "cols", cols)
        object.__setattr__(self, "rows", rows)


def normalize_inventory_region(data: Any) -> InventoryGridRegion | None:
    """Normalize a persisted/config grid region, or None if uncalibrated.

    Accepts an :class:`InventoryGridRegion` or a dict with
    ``x/y/width/height/cols/rows``.  Zero/negative width or height (or an
    explicitly non-positive cols/rows in a dict) means "no calibrated grid".
    """
    if data is None:
        return None
    if isinstance(data, InventoryGridRegion):
        if data.width <= 0 or data.height <= 0:
            return None
        if data.cols <= 0 or data.rows <= 0:
            return None
        return data
    if not isinstance(data, dict):
        return None

    width_raw = data.get("width", 0)
    height_raw = data.get("height", 0)
    width = _safe_clamped_int(width_raw, 0, 0, _MAX_GRID_SIZE)
    height = _safe_clamped_int(height_raw, 0, 0, _MAX_GRID_SIZE)
    if width <= 0 or height <= 0:
        return None

    cols_raw = data.get("cols", DEFAULT_GRID_COLS)
    rows_raw = data.get("rows", DEFAULT_GRID_ROWS)
    if cols_raw is None:
        cols_raw = DEFAULT_GRID_COLS
    if rows_raw is None:
        rows_raw = DEFAULT_GRID_ROWS
    cols = _safe_clamped_int(cols_raw, 0, 0, _MAX_GRID_DIM)
    rows = _safe_clamped_int(rows_raw, 0, 0, _MAX_GRID_DIM)
    if cols <= 0 or rows <= 0:
        return None

    x = _safe_clamped_int(data.get("x", 0), 0, -_MAX_GRID_COORD, _MAX_GRID_COORD)
    y = _safe_clamped_int(data.get("y", 0), 0, -_MAX_GRID_COORD, _MAX_GRID_COORD)
    return InventoryGridRegion(
        x=x,
        y=y,
        width=width,
        height=height,
        cols=cols,
        rows=rows,
    )


def cell_at_point(
    region: InventoryGridRegion | None, x: Any, y: Any
) -> tuple[int, int] | None:
    """Return the 0-based ``(col, row)`` under a screen point, or None."""
    normalized = normalize_inventory_region(region)
    if normalized is None:
        return None
    try:
        px = float(x)
        py = float(y)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(px) and math.isfinite(py)):
        return None
    left = float(normalized.x)
    top = float(normalized.y)
    right = left + normalized.width
    bottom = top + normalized.height
    if px < left or px >= right or py < top or py >= bottom:
        return None
    col = int((px - left) * normalized.cols / normalized.width)
    row = int((py - top) * normalized.rows / normalized.height)
    col = max(0, min(normalized.cols - 1, col))
    row = max(0, min(normalized.rows - 1, row))
    return col, row


def cell_center(region: InventoryGridRegion, col: int, row: int) -> tuple[int, int]:
    """Return integer screen coordinates for the center of a grid cell."""
    normalized = normalize_inventory_region(region)
    if normalized is None:
        return 0, 0
    c = _safe_clamped_int(col, 0, 0, normalized.cols - 1)
    r = _safe_clamped_int(row, 0, 0, normalized.rows - 1)
    cx = normalized.x + int(
        round((c + 0.5) * normalized.width / normalized.cols)
    )
    cy = normalized.y + int(
        round((r + 0.5) * normalized.height / normalized.rows)
    )
    return cx, cy


def cell_key(col: int, row: int) -> str:
    """Stable inventory-cell key used to identify captured Waystones."""
    return f"cell:{int(col)},{int(row)}"


def waystone_short_label(item: Any) -> str:
    """Compact human label used in summaries/status text, e.g. ``T15 · corrompu``."""
    tier = getattr(item, "tier", None)
    tier_txt = f"T{tier}" if tier is not None else "T?"
    parts = [tier_txt]
    if bool(getattr(item, "corrupted", False)):
        parts.append("corrompu")
    revives = getattr(item, "revives", None)
    if revives is not None:
        parts.append(f"R{revives}")
    return " · ".join(parts)


def window_matches_game(
    title: str | None,
    process_name: str | None = None,
    *,
    title_substrings: tuple[str, ...] = GAME_TITLE_SUBSTRINGS,
    process_names: tuple[str, ...] = GAME_PROCESS_NAMES,
) -> bool:
    """True when a window title / executable name belongs to Path of Exile."""
    low_title = str(title or "").lower()
    for needle in title_substrings:
        if needle and needle.lower() in low_title:
            return True
    exe = str(process_name or "").replace("\\", "/").rsplit("/", 1)[-1].lower()
    if exe and exe in {name.lower() for name in process_names}:
        return True
    return False


def make_game_foreground_checker(
    *,
    title_substrings: tuple[str, ...] = GAME_TITLE_SUBSTRINGS,
    process_names: tuple[str, ...] = GAME_PROCESS_NAMES,
) -> Callable[[], bool]:
    """Build a foreground predicate matching the PoE2 window title or process."""

    def checker() -> bool:
        return is_game_foreground(
            title_substrings=title_substrings,
            process_names=process_names,
        )

    return checker


# ---------------------------------------------------------------------------
# Win32 helpers (ctypes only; safe no-ops off Windows / when API unavailable)
# ---------------------------------------------------------------------------


def get_cursor_pos() -> tuple[int, int] | None:
    """Current cursor screen position, or None when unavailable."""
    if not IS_WINDOWS:
        return None
    try:
        from ctypes import wintypes

        point = wintypes.POINT()
        if not ctypes.windll.user32.GetCursorPos(ctypes.byref(point)):
            return None
        return int(point.x), int(point.y)
    except Exception:
        return None


def get_clipboard_sequence() -> int:
    """Win32 clipboard sequence number (0 when unavailable)."""
    if not IS_WINDOWS:
        return 0
    try:
        func = ctypes.windll.user32.GetClipboardSequenceNumber
        func.restype = ctypes.c_uint
        return int(func() or 0)
    except Exception:
        return 0


def read_clipboard_text() -> str:
    """Read Unicode text from the Windows clipboard without Tk or pywin32."""
    if not IS_WINDOWS:
        return ""
    try:
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        user32.OpenClipboard.argtypes = [wintypes.HWND]
        user32.OpenClipboard.restype = wintypes.BOOL
        user32.GetClipboardData.argtypes = [wintypes.UINT]
        user32.GetClipboardData.restype = wintypes.HANDLE
        user32.CloseClipboard.argtypes = []
        user32.CloseClipboard.restype = wintypes.BOOL
        kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
        kernel32.GlobalLock.restype = wintypes.LPVOID
        kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
        kernel32.GlobalUnlock.restype = wintypes.BOOL
    except Exception:
        return ""

    opened = False
    for _ in range(6):
        try:
            if user32.OpenClipboard(None):
                opened = True
                break
        except Exception:
            break
        time.sleep(0.01)
    if not opened:
        return ""
    try:
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return ""
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return ""
        try:
            return str(ctypes.wstring_at(ptr))
        finally:
            kernel32.GlobalUnlock(handle)
    except Exception:
        return ""
    finally:
        try:
            user32.CloseClipboard()
        except Exception:
            pass


def _foreground_window_info() -> tuple[int, str, str]:
    """Return (hwnd, title, exe basename) for the foreground window."""
    if not IS_WINDOWS:
        return 0, "", ""
    try:
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        hwnd = int(user32.GetForegroundWindow() or 0)
        if not hwnd:
            return 0, "", ""

        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        length = int(user32.GetWindowTextLengthW(hwnd) or 0)
        title_buf = ctypes.create_unicode_buffer(max(1, length + 2))
        user32.GetWindowTextW(hwnd, title_buf, len(title_buf))
        title = str(title_buf.value)

        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        exe_name = ""
        if pid.value:
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.QueryFullProcessImageNameW.argtypes = [
                wintypes.HANDLE,
                wintypes.DWORD,
                wintypes.LPWSTR,
                ctypes.POINTER(wintypes.DWORD),
            ]
            kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            proc = kernel32.OpenProcess(
                PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid.value)
            )
            if proc:
                try:
                    size = wintypes.DWORD(1024)
                    buf = ctypes.create_unicode_buffer(size.value)
                    if kernel32.QueryFullProcessImageNameW(
                        proc, 0, buf, ctypes.byref(size)
                    ):
                        exe_name = str(buf.value)
                finally:
                    kernel32.CloseHandle(proc)
        return hwnd, title, exe_name
    except Exception:
        return 0, "", ""


def is_game_foreground(
    *,
    title_substrings: tuple[str, ...] = GAME_TITLE_SUBSTRINGS,
    process_names: tuple[str, ...] = GAME_PROCESS_NAMES,
) -> bool:
    """True when the current foreground window belongs to Path of Exile 2."""
    if not IS_WINDOWS:
        return False
    _hwnd, title, exe_name = _foreground_window_info()
    if not title and not exe_name:
        return False
    return window_matches_game(
        title,
        exe_name,
        title_substrings=title_substrings,
        process_names=process_names,
    )


def send_ctrl_alt_c() -> bool:
    """Inject Ctrl+Alt+C with SendInput (the game's advanced item copy).

    The events carry no special flags beyond real keyboard input; PoE2 accepts
    them like any other overlay's price-check shortcut. Our own global Ctrl+C
    watcher ignores injected events (LLKHF_INJECTED), so no toast fires and no
    clipboard history entry is created.
    """
    if not IS_WINDOWS:
        return False
    try:
        ULONG_PTR = ctypes.c_size_t

        class KEYBDINPUT(ctypes.Structure):
            _fields_ = [
                ("wVk", ctypes.c_ushort),
                ("wScan", ctypes.c_ushort),
                ("dwFlags", ctypes.c_ulong),
                ("time", ctypes.c_ulong),
                ("dwExtraInfo", ULONG_PTR),
            ]

        class MOUSEINPUT(ctypes.Structure):
            _fields_ = [
                ("dx", ctypes.c_long),
                ("dy", ctypes.c_long),
                ("mouseData", ctypes.c_ulong),
                ("dwFlags", ctypes.c_ulong),
                ("time", ctypes.c_ulong),
                ("dwExtraInfo", ULONG_PTR),
            ]

        class HARDWAREINPUT(ctypes.Structure):
            _fields_ = [
                ("uMsg", ctypes.c_ulong),
                ("wParamL", ctypes.c_ushort),
                ("wParamH", ctypes.c_ushort),
            ]

        class _INPUTUNION(ctypes.Union):
            _fields_ = [
                ("ki", KEYBDINPUT),
                ("mi", MOUSEINPUT),
                ("hi", HARDWAREINPUT),
            ]

        class INPUT(ctypes.Structure):
            _anonymous_ = ("u",)
            _fields_ = [("type", ctypes.c_ulong), ("u", _INPUTUNION)]

        def _key(vk: int, up: bool = False) -> Any:
            event = INPUT()
            event.type = INPUT_KEYBOARD
            event.ki.wVk = vk
            event.ki.wScan = 0
            event.ki.dwFlags = KEYEVENTF_KEYUP if up else 0
            event.ki.time = 0
            event.ki.dwExtraInfo = 0
            return event

        user32 = ctypes.windll.user32
        user32.SendInput.argtypes = [
            ctypes.c_uint,
            ctypes.POINTER(INPUT),
            ctypes.c_int,
        ]
        user32.SendInput.restype = ctypes.c_uint

        def _send(events: tuple[Any, ...]) -> int:
            arr = (INPUT * len(events))(*events)
            return int(
                user32.SendInput(len(events), arr, ctypes.sizeof(INPUT)) or 0
            )

        # Hold Ctrl+Alt while pressing C, then release everything in reverse
        # order. A short gap between press and release is more reliable with
        # games that poll the keyboard state (DirectInput / Raw Input).
        down = (_key(VK_CONTROL), _key(VK_MENU), _key(VK_C))
        up = (_key(VK_C, up=True), _key(VK_MENU, up=True), _key(VK_CONTROL, up=True))
        try:
            sent_down = _send(down)
            time.sleep(0.012)
        finally:
            sent_up = _send(up)
        return sent_down == 3 and sent_up == 3
    except Exception:
        return False


def modifiers_or_buttons_held() -> bool:
    """True while the user physically holds Ctrl/Alt/Shift or a mouse button.

    Injecting then would release keys under the player's fingers (Ctrl+click
    item moves) or turn a click into a modified click.
    """
    if not IS_WINDOWS:
        return False
    try:
        user32 = ctypes.windll.user32
        # LBUTTON, RBUTTON, MBUTTON, SHIFT, CONTROL, MENU
        return any(
            user32.GetAsyncKeyState(vk) & 0x8000
            for vk in (0x01, 0x02, 0x04, 0x10, VK_CONTROL, VK_MENU)
        )
    except Exception:
        return False


# Extra quiet time after a timed-out copy before another slot is copied, so a
# late clipboard write cannot be attributed to the wrong cell.
LATE_COPY_GUARD_SEC = 0.25


# ---------------------------------------------------------------------------
# Controller
# ---------------------------------------------------------------------------


@dataclass
class InventoryHoverStats:
    copies_sent: int = 0
    waystones_captured: int = 0
    unique_items: int = 0
    ignored: int = 0
    timeouts: int = 0
    errors: int = 0


@dataclass
class _PendingCopy:
    pos: tuple[int, int]
    sent_at: float
    seq_before: int
    key: str | None = None
    grid: bool = False


class InventoryHoverScanner:
    """Clock-driven hover scanner with injected Win32/clipboard dependencies.

    Call :meth:`tick` regularly (~50 ms from the Tk after-loop). Each tick:

    1. Bails out silently unless enabled and the game is foreground.
    2. Resolves a pending copy once the clipboard sequence advanced *after*
       our send and the settle delay elapsed; parses the text and emits
       ``(key, item, x, y)`` for new items (or moved positions).
    3. Sends a fresh Ctrl+Alt+C when the cursor moved more than
       ``move_threshold_px`` and the throttle interval elapsed.
    4. Retries on idle every ``idle_retry_sec`` if a copy timed out.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        cursor_provider: Callable[[], tuple[int, int] | None] = get_cursor_pos,
        foreground_checker: Callable[[], bool] | None = None,
        send_copy: Callable[[], Any] = send_ctrl_alt_c,
        clipboard_sequence: Callable[[], int] = get_clipboard_sequence,
        clipboard_text: Callable[[], str] = read_clipboard_text,
        parser: Callable[..., Any] = parse_waystone_clipboard,
        on_item: Callable[[str, Any, int, int], None] | None = None,
        grid_provider: Callable[[], InventoryGridRegion | None] | None = None,
        interval_sec: float = DEFAULT_INTERVAL_SEC,
        move_threshold_px: float = DEFAULT_MOVE_THRESHOLD_PX,
        copy_settle_sec: float = DEFAULT_COPY_SETTLE_SEC,
        copy_timeout_sec: float = DEFAULT_COPY_TIMEOUT_SEC,
        idle_retry_sec: float = DEFAULT_IDLE_RETRY_SEC,
        max_res_brick_max: int = -6,
        input_busy: Callable[[], bool] | None = None,
    ) -> None:
        if input_busy is None:
            # Only poll the real keyboard when we really inject into it.
            input_busy = (
                modifiers_or_buttons_held
                if send_copy is send_ctrl_alt_c
                else (lambda: False)
            )
        self._input_busy = input_busy
        self._retry_used = False
        self._copy_confirmed = False
        self._late_guard: tuple[float, int, tuple[int, int]] | None = None
        self._clock = clock
        self._cursor_provider = cursor_provider
        self._foreground_checker = (
            foreground_checker if foreground_checker is not None else is_game_foreground
        )
        self._send_copy = send_copy
        self._clipboard_sequence = clipboard_sequence
        self._clipboard_text = clipboard_text
        self._parser = parser
        self._on_item = on_item
        self._grid_provider = grid_provider

        self.interval_sec = max(0.0, float(interval_sec))
        self.move_threshold_px = max(0.0, float(move_threshold_px))
        self.copy_settle_sec = max(0.0, float(copy_settle_sec))
        self.copy_timeout_sec = max(self.copy_settle_sec, float(copy_timeout_sec))
        self.idle_retry_sec = max(0.0, float(idle_retry_sec))
        self.max_res_brick_max = int(max_res_brick_max)

        self.enabled = False
        self.stats = InventoryHoverStats()

        self._seen: dict[str, tuple[int, int]] = {}
        self._seen_text: dict[str, str] = {}
        self._pending: _PendingCopy | None = None
        self._desired_pos: tuple[int, int] | None = None
        self._desired_key: str | None = None
        self._last_pos: tuple[int, int] | None = None
        self._retry_at: float | None = None
        self._retry_pos: tuple[int, int] | None = None
        self._retry_key: str | None = None
        self._last_attempt_at = float("-inf")
        self._last_copy_sent_at = float("-inf")
        self._last_capture_at: float | None = None
        self._timeout_streak = 0
        self._last_observed_seq = 0
        self._last_observed_text = ""
        self._outbox: list[tuple[str, Any, int, int]] = []
        self._errors_reported = 0
        # Grid mode transient state (only used when a calibrated region exists).
        self._grid_cell: tuple[int, int] | None = None
        self._grid_last_pos: tuple[int, int] | None = None
        self._grid_region: InventoryGridRegion | None = None
        # Every grid cell the cursor entered since enable/reset (including
        # non-Waystone cells), exposed to the overlay progress/sweep UI.
        self._visited_cells: set[tuple[int, int]] = set()

    # -- lifecycle ---------------------------------------------------------

    def enable(self) -> None:
        self.enabled = True
        self._reset_transient(soft=True)

    def disable(self) -> None:
        self.enabled = False
        self._reset_transient(soft=True)
        self._last_attempt_at = float("-inf")

    def start(self) -> None:
        self.enable()

    def stop(self) -> None:
        self.disable()

    def reset(self) -> None:
        """Clear seen items, stats, pending state and queued output."""
        self.enabled = False
        self._reset_transient(soft=False)
        self._seen.clear()
        self._seen_text.clear()
        self._outbox.clear()
        self.stats = InventoryHoverStats()
        self._last_attempt_at = float("-inf")
        self._last_copy_sent_at = float("-inf")
        self._last_capture_at = None
        self._last_observed_seq = 0
        self._last_observed_text = ""
        self._errors_reported = 0

    def _reset_transient(self, *, soft: bool) -> None:
        self._pending = None
        self._desired_pos = None
        self._desired_key = None
        self._last_pos = None
        self._retry_at = None
        self._retry_pos = None
        self._retry_key = None
        self._grid_cell = None
        self._grid_last_pos = None
        self._grid_region = None
        self._visited_cells.clear()
        self._timeout_streak = 0
        self._retry_used = False
        self._copy_confirmed = False
        self._late_guard = None
        if soft:
            self._last_attempt_at = float("-inf")
            self._outbox.clear()

    def set_max_res_brick_max(self, value: int) -> None:
        try:
            self.max_res_brick_max = int(value)
        except (TypeError, ValueError):
            pass

    # -- introspection -----------------------------------------------------

    @property
    def seen(self) -> dict[str, tuple[int, int]]:
        return dict(self._seen)

    @property
    def visited_cells(self) -> set[tuple[int, int]]:
        """Grid cells entered since enable/reset (0-based ``(col, row)``)."""
        return set(self._visited_cells)

    @property
    def pending(self) -> bool:
        return self._pending is not None

    @property
    def last_observed_text(self) -> str:
        return self._last_observed_text

    @property
    def last_observed_seq(self) -> int:
        return self._last_observed_seq

    @property
    def timeout_streak(self) -> int:
        """Number of consecutive copy timeouts (reset on any returned text)."""
        return self._timeout_streak

    @property
    def last_capture_at(self) -> float | None:
        """Clock timestamp of the latest successfully parsed capture."""
        return self._last_capture_at

    def copy_in_flight_or_recent(self, max_age_sec: float = 0.4) -> bool:
        """True while a scanner copy is pending or landed very recently.

        Used by the GUI clipboard poller to make sure the scanner's own
        Ctrl+Alt+C writes can never be mistaken for a user Ctrl+C.
        """
        if self._pending is not None:
            return True
        try:
            now = float(self._clock())
        except Exception:
            return False
        return (now - self._last_copy_sent_at) <= max(0.0, float(max_age_sec))

    def drain_results(self) -> list[tuple[str, Any, int, int]]:
        out = self._outbox
        self._outbox = []
        return out

    # -- internals ---------------------------------------------------------

    def _now(self) -> float:
        try:
            return float(self._clock())
        except Exception:
            return time.monotonic()

    def _note_error(self) -> None:
        self.stats.errors += 1

    def _safe_foreground(self) -> bool:
        try:
            return bool(self._foreground_checker())
        except Exception:
            self._note_error()
            return False

    def _read_sequence(self) -> int:
        try:
            return int(self._clipboard_sequence() or 0)
        except Exception:
            self._note_error()
            return 0

    def _read_text(self) -> str:
        try:
            text = self._clipboard_text()
            return "" if text is None else str(text)
        except Exception:
            self._note_error()
            return ""

    def _parse(self, text: str) -> Any:
        try:
            return self._parser(text, max_res_brick_max=self.max_res_brick_max)
        except TypeError:
            try:
                return self._parser(text)
            except Exception:
                self._note_error()
                return None
        except Exception:
            self._note_error()
            return None

    def _emit(self, key: str, item: Any, x: int, y: int) -> None:
        event = (key, item, int(x), int(y))
        self._outbox.append(event)
        if self._on_item is not None:
            try:
                self._on_item(*event)
            except Exception:
                self._note_error()

    def _may_send(self, target: tuple[int, int], now: float) -> bool:
        """False while the user holds keys/buttons or a late copy may still land."""
        try:
            if self._input_busy():
                return False
        except Exception:
            self._note_error()
        if self._late_guard is not None:
            until, seq, pos = self._late_guard
            if now >= until or self._read_sequence() != seq:
                self._late_guard = None
            elif (int(target[0]), int(target[1])) != pos:
                return False
        return True

    def _send_attempt(
        self,
        pos: tuple[int, int],
        now: float,
        *,
        key: str | None = None,
        grid: bool = False,
    ) -> None:
        seq_before = self._read_sequence()
        self._last_attempt_at = now
        self._last_copy_sent_at = now
        self._pending = _PendingCopy(
            pos=(int(pos[0]), int(pos[1])),
            sent_at=now,
            seq_before=seq_before,
            key=key,
            grid=grid,
        )
        self.stats.copies_sent += 1
        try:
            self._send_copy()
        except Exception:
            self._note_error()

    def _poll_pending(self, now: float) -> None:
        pending = self._pending
        if pending is None:
            return
        seq = self._read_sequence()
        # Stale clipboard content must never be emitted: require a strictly
        # newer non-zero sequence number observed *after* our copy was sent.
        if seq and pending.seq_before and seq != pending.seq_before:
            if now - pending.sent_at + 1e-9 < self.copy_settle_sec:
                return
            self._pending = None
            self._last_observed_seq = seq
            text = self._read_text()
            self._last_observed_text = text
            self._handle_copied_text(
                text,
                pending.pos,
                key=pending.key,
                grid=pending.grid,
                now=now,
            )
            return
        if now - pending.sent_at + 1e-9 >= self.copy_timeout_sec:
            self._pending = None
            self.stats.timeouts += 1
            self._late_guard = (
                now + LATE_COPY_GUARD_SEC,
                pending.seq_before,
                pending.pos,
            )
            # One retry per cell entry: an empty slot never answers. Once a copy
            # has worked, silence means "empty", not "copying is broken".
            if self._retry_used:
                return
            self._retry_used = True
            if not self._copy_confirmed:
                self._timeout_streak += 1
            # Idle retry: ~idle_retry_sec after the attempt that timed out.
            if pending.grid:
                # In grid mode only retry cells that have never been captured.
                if pending.key is not None and pending.key in self._seen:
                    return
                self._retry_at = max(now, pending.sent_at + self.idle_retry_sec)
                self._retry_pos = pending.pos
                self._retry_key = pending.key
            else:
                self._retry_at = max(now, pending.sent_at + self.idle_retry_sec)
                self._retry_pos = self._last_pos or pending.pos
                self._retry_key = None

    def _handle_copied_text(
        self,
        text: str,
        pos: tuple[int, int],
        *,
        key: str | None = None,
        grid: bool = False,
        now: float | None = None,
    ) -> None:
        if not text or not text.strip():
            self.stats.ignored += 1
            return
        # Any returned non-empty clipboard content proves copying works again.
        self._timeout_streak = 0
        self._copy_confirmed = True
        item = self._parse(text)
        if item is None:
            # "Nothing to copy", currency, other items: ignore silently.
            self.stats.ignored += 1
            return
        x, y = int(pos[0]), int(pos[1])
        if grid and key:
            normalized = " ".join(str(text).replace("\r\n", "\n").split())
            previous_text = self._seen_text.get(key)
            if key in self._seen and previous_text == normalized:
                # Same cell, same item text: no duplicate emission.
                self._seen[key] = (x, y)
                self._last_capture_at = now
                return
            self._seen_text[key] = normalized
            self._seen[key] = (x, y)
            self._last_capture_at = now
            self.stats.unique_items = len(self._seen)
            self.stats.waystones_captured += 1
            self._emit(key, item, x, y)
            return

        key = derive_marker_key(text, item)
        previous = self._seen.get(key)
        if previous is not None:
            moved = math.hypot(x - previous[0], y - previous[1])
            if moved <= self.move_threshold_px:
                return
            self._seen[key] = (x, y)
            self._last_capture_at = now
            self.stats.waystones_captured += 1
            self._emit(key, item, x, y)
            return
        self._seen[key] = (x, y)
        self._last_capture_at = now
        self.stats.unique_items = len(self._seen)
        self.stats.waystones_captured += 1
        self._emit(key, item, x, y)

    # -- main tick ---------------------------------------------------------

    def tick(self, now: float | None = None) -> list[tuple[str, Any, int, int]]:
        """Advance the state machine; returns events emitted during this tick."""
        if not self.enabled:
            return []
        current = self._now() if now is None else float(now)
        try:
            return self._tick(current)
        except Exception:
            self._note_error()
            self._pending = None
            return self.drain_results()

    def _tick(self, now: float) -> list[tuple[str, Any, int, int]]:
        if not self._safe_foreground():
            self._pending = None
            self._desired_pos = None
            self._desired_key = None
            self._last_pos = None
            self._retry_at = None
            self._retry_pos = None
            self._retry_key = None
            self._grid_cell = None
            self._grid_last_pos = None
            return []

        try:
            raw_pos = self._cursor_provider()
        except Exception:
            self._note_error()
            raw_pos = None
        if raw_pos is None:
            return []
        try:
            pos = (int(raw_pos[0]), int(raw_pos[1]))
        except (TypeError, ValueError, IndexError):
            self._note_error()
            return []

        # Resolve the in-flight copy first so a rapid sweep can immediately
        # launch the next position in the same tick.
        self._poll_pending(now)

        region: InventoryGridRegion | None = None
        if self._grid_provider is not None:
            try:
                raw_region = self._grid_provider()
            except Exception:
                self._note_error()
                return self.drain_results()
            region = normalize_inventory_region(raw_region)

        if region is not None:
            return self._tick_grid(now, region, pos)
        return self._tick_legacy(now, pos)

    def _tick_legacy(
        self, now: float, pos: tuple[int, int]
    ) -> list[tuple[str, Any, int, int]]:
        if self._last_pos is None:
            self._last_pos = pos
        else:
            dist = math.hypot(pos[0] - self._last_pos[0], pos[1] - self._last_pos[1])
            if dist > self.move_threshold_px:
                self._last_pos = pos
                self._desired_pos = pos
                self._retry_used = False
                self._retry_at = None
                self._retry_pos = None
                self._retry_key = None

        if self._pending is None:
            target: tuple[int, int] | None = None
            throttle_ok = (now - self._last_attempt_at + 1e-9) >= self.interval_sec
            if self._desired_pos is not None:
                if throttle_ok and self._may_send(self._desired_pos, now):
                    target = self._desired_pos
            elif (
                self._retry_at is not None
                and now + 1e-9 >= self._retry_at
                and throttle_ok
                and self._may_send(self._retry_pos or self._last_pos or pos, now)
            ):
                target = self._retry_pos or self._last_pos
                self._retry_at = None
                self._retry_pos = None
                self._retry_key = None
            if target is not None:
                self._desired_pos = None
                self._desired_key = None
                self._send_attempt(target, now)

        return self.drain_results()

    def _tick_grid(
        self,
        now: float,
        region: InventoryGridRegion,
        pos: tuple[int, int],
    ) -> list[tuple[str, Any, int, int]]:
        if self._grid_region != region:
            # Calibration changed (or first grid tick): restart cell tracking.
            self._grid_region = region
            self._grid_cell = None
            self._grid_last_pos = None
            self._visited_cells.clear()
            self._desired_pos = None
            self._desired_key = None
            self._retry_at = None
            self._retry_pos = None
            self._retry_key = None

        cell = cell_at_point(region, pos[0], pos[1])
        if cell is None:
            # Cursor outside the calibrated inventory grid: never copy.
            self._grid_cell = None
            self._grid_last_pos = None
            self._desired_pos = None
            self._desired_key = None
            self._retry_at = None
            self._retry_pos = None
            self._retry_key = None
            return self.drain_results()

        col, row = cell
        self._visited_cells.add(cell)
        key = cell_key(col, row)
        center = cell_center(region, col, row)

        if self._grid_cell != cell:
            # Entering a new cell: try once (even for a previously captured
            # cell, so an item swapped in place can refresh it).
            self._grid_cell = cell
            self._retry_used = False
            self._grid_last_pos = pos
            self._desired_pos = center
            self._desired_key = key
            self._retry_at = None
            self._retry_pos = None
            self._retry_key = None
        elif key not in self._seen:
            # Same uncaptured cell: allow a retry only after meaningful motion.
            last = self._grid_last_pos or pos
            if math.hypot(pos[0] - last[0], pos[1] - last[1]) > self.move_threshold_px:
                self._grid_last_pos = pos
                self._retry_used = False
                self._desired_pos = center
                self._desired_key = key
                self._retry_at = None
                self._retry_pos = None
                self._retry_key = None

        if self._pending is None:
            target: tuple[int, int] | None = None
            target_key: str | None = None
            throttle_ok = (now - self._last_attempt_at + 1e-9) >= self.interval_sec
            if self._desired_pos is not None:
                if throttle_ok and self._may_send(self._desired_pos, now):
                    target = self._desired_pos
                    target_key = self._desired_key
                    self._desired_pos = None
                    self._desired_key = None
            elif (
                self._retry_at is not None
                and now + 1e-9 >= self._retry_at
                and throttle_ok
                and self._may_send(self._retry_pos or center, now)
            ):
                target = self._retry_pos or center
                target_key = self._retry_key or key
                self._retry_at = None
                self._retry_pos = None
                self._retry_key = None
            if target is not None:
                self._send_attempt(target, now, key=target_key, grid=True)

        return self.drain_results()
