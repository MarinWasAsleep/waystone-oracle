"""Entry point for WaystoneOracle V2 desktop application."""

from __future__ import annotations

import ctypes
import sys
from pathlib import Path
import tkinter as tk
from tkinter import messagebox

from waystone_oracle.gui import WaystoneOracleApp

ERROR_ALREADY_EXISTS = 183


def _enable_dpi_awareness() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def _acquire_single_instance_mutex() -> int | None:
    if sys.platform != "win32":
        return 1
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateMutexW(None, False, "Local\\WaystoneOracle_SingleInstance_v1")
    if not handle:
        return None
    if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return None
    return int(handle)


def main() -> None:
    _enable_dpi_awareness()
    start_minimized = "--minimized" in sys.argv
    mutex = _acquire_single_instance_mutex()
    if mutex is None:
        if not start_minimized:
            root = tk.Tk()
            root.withdraw()
            messagebox.showinfo("WaystoneOracle", "WaystoneOracle est déjà ouvert.")
            root.destroy()
        return

    app_dir = Path(__file__).resolve().parent.parent
    app = WaystoneOracleApp(app_dir, start_minimized=start_minimized)
    app.run()


if __name__ == "__main__":
    main()
