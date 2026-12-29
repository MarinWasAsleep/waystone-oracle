"""Entry point for WaystoneOracle V2 desktop application."""

from __future__ import annotations

import atexit
import ctypes
import os
import sys
import tempfile
from pathlib import Path
import tkinter as tk
from tkinter import messagebox

from waystone_oracle.gui import WaystoneOracleApp

ERROR_ALREADY_EXISTS = 183
_POSIX_LOCK_HANDLE: object | None = None


def _enable_dpi_awareness() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def _posix_lock_path() -> Path:
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir:
        candidate = Path(runtime_dir)
        try:
            if candidate.is_dir() and os.access(candidate, os.W_OK):
                return candidate / "waystone-oracle.lock"
        except OSError:
            pass
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return Path(tempfile.gettempdir()) / f"waystone-oracle-{uid}.lock"


def _release_posix_lock() -> None:
    global _POSIX_LOCK_HANDLE
    handle = _POSIX_LOCK_HANDLE
    _POSIX_LOCK_HANDLE = None
    if handle is not None:
        try:
            handle.close()
        except Exception:
            pass


def _acquire_single_instance_mutex() -> int | None:
    global _POSIX_LOCK_HANDLE
    if sys.platform == "win32":
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, "Local\\WaystoneOracle_SingleInstance_v1")
        if not handle:
            return None
        if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            return None
        return int(handle)
    try:
        import fcntl
    except ImportError:
        return 1
    path = _posix_lock_path()
    try:
        handle = open(path, "a+")
    except OSError:
        return None
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        try:
            handle.close()
        except OSError:
            pass
        return None
    _POSIX_LOCK_HANDLE = handle
    atexit.register(_release_posix_lock)
    return int(handle.fileno())


def main() -> None:
    _enable_dpi_awareness()
    start_minimized = "--minimized" in sys.argv
    mutex = _acquire_single_instance_mutex()
    if mutex is None:
        if not start_minimized:
            try:
                root = tk.Tk()
                root.withdraw()
                messagebox.showinfo("WaystoneOracle", "WaystoneOracle est déjà ouvert.")
                root.destroy()
            except Exception:
                pass
        return

    app_dir = Path(__file__).resolve().parent.parent
    app = WaystoneOracleApp(app_dir, start_minimized=start_minimized)
    app.run()


if __name__ == "__main__":
    main()
