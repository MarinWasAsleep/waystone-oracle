"""Tests for single-instance mutex/lock handling in main.py."""

from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

from waystone_oracle import main


def test_posix_lock_path_uses_writable_xdg_runtime_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    assert main._posix_lock_path() == tmp_path / "waystone-oracle.lock"


def test_posix_lock_path_falls_back_to_temp(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    uid = main.os.getuid() if hasattr(main.os, "getuid") else 0
    expected = Path(main.tempfile.gettempdir()) / f"waystone-oracle-{uid}.lock"
    missing = tmp_path / "does-not-exist"
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(missing))
    assert main._posix_lock_path() == expected

    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    assert main._posix_lock_path() == expected


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX flock test")
def test_posix_single_instance_lock_is_exclusive(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    main._release_posix_lock()
    try:
        first = main._acquire_single_instance_mutex()
        assert first is not None
        assert first != 1
        assert (tmp_path / "waystone-oracle.lock").exists()

        second = main._acquire_single_instance_mutex()
        assert second is None

        main._release_posix_lock()
        third = main._acquire_single_instance_mutex()
        assert third is not None
        assert third != 1
    finally:
        main._release_posix_lock()


def test_windows_mutex_path_still_uses_create_mutex(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: dict[str, object] = {"closed": []}

    class FakeKernel32:
        def __init__(self, last_error: int) -> None:
            self.last_error = last_error

        def CreateMutexW(self, attrs: object, owner: bool, name: str) -> int:
            calls["name"] = name
            calls["owner"] = owner
            return 1234

        def GetLastError(self) -> int:
            return self.last_error

        def CloseHandle(self, handle: int) -> None:
            calls["closed"].append(handle)

    monkeypatch.setattr(main.sys, "platform", "win32")
    monkeypatch.setattr(
        main.ctypes,
        "windll",
        types.SimpleNamespace(kernel32=FakeKernel32(0)),
        raising=False,
    )
    assert main._acquire_single_instance_mutex() == 1234
    assert calls["name"] == "Local\\WaystoneOracle_SingleInstance_v1"
    assert calls["closed"] == []

    monkeypatch.setattr(
        main.ctypes,
        "windll",
        types.SimpleNamespace(kernel32=FakeKernel32(main.ERROR_ALREADY_EXISTS)),
        raising=False,
    )
    assert main._acquire_single_instance_mutex() is None
    assert calls["closed"] == [1234]
