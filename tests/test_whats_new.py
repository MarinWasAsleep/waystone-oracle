from __future__ import annotations

import tkinter as tk
from pathlib import Path
from types import SimpleNamespace

import pytest

from waystone_oracle import __version__, whats_new
from waystone_oracle.gui import WaystoneOracleApp


def test_every_release_has_its_notes() -> None:
    """Publishing a version without telling the user what changed is a bug."""
    assert whats_new.WHATS_NEW[0][0] == __version__
    assert whats_new.WHATS_NEW[0][1]


def test_notes_show_once_and_cover_skipped_versions(tmp_path: Path) -> None:
    assert whats_new.read_seen(tmp_path) is None
    assert [v for v, _ in whats_new.pending_notes(None, "1.8.0")] == ["1.8.0"]
    whats_new.write_seen(tmp_path, "1.8.0")
    assert whats_new.pending_notes(whats_new.read_seen(tmp_path), "1.8.0") == []
    assert [v for v, _ in whats_new.pending_notes("1.7.1", "1.8.0")] == ["1.8.0"]


def test_the_panel_opens_once(tmp_path: Path) -> None:
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("no display")
    try:
        root.withdraw()
        app = SimpleNamespace(root=root, cache_dir=tmp_path, _closing=False)
        WaystoneOracleApp._show_whats_new(app)
        assert app._whats_new_window.winfo_exists()
        assert whats_new.read_seen(tmp_path) == __version__
        app._whats_new_window.destroy()

        del app._whats_new_window
        WaystoneOracleApp._show_whats_new(app)
        assert not hasattr(app, "_whats_new_window")
    finally:
        root.destroy()
