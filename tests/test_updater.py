"""Tests unitaires du module de mise à jour (aucun accès réseau réel)."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import zipfile
from pathlib import Path

import pytest

from waystone_oracle import __version__ as package_version
from waystone_oracle import updater
from waystone_oracle.config import DEFAULT_CONFIG, normalize_config
from waystone_oracle.updater import (
    DEFAULT_UPDATE_REPO,
    VERSION_FILE,
    WHITELISTED_UPDATE_PATHS,
    UpdateInfo,
    apply_update_archive,
    check_for_update,
    download_and_apply_update,
    get_local_version,
    is_newer_version,
    parse_version,
    restart_after_exit,
)

ROOT = Path(__file__).resolve().parent.parent


def _make_zip(
    entries: dict[str, bytes | str],
    root: str | None = "waystone-oracle-main",
) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel, content in entries.items():
            name = f"{root}/{rel}" if root else rel
            data = content.encode("utf-8") if isinstance(content, str) else content
            zf.writestr(name, data)
    return buffer.getvalue()


def _valid_archive_entries() -> dict[str, bytes | str]:
    return {
        "VERSION": "1.2.0\n",
        "waystone_oracle/main.py": "NEW MAIN\n",
        "waystone_oracle/__init__.py": '__version__ = "1.2.0"\n',
        "waystone_oracle/new_module.py": "NEW MODULE\n",
        "README.md": "NEW README\n",
        "config.example.json": '{"new": true}\n',
    }


def _create_local_app(app_dir: Path) -> None:
    (app_dir / "waystone_oracle").mkdir(parents=True, exist_ok=True)
    (app_dir / "waystone_oracle" / "main.py").write_text("OLD MAIN\n", encoding="utf-8")
    (app_dir / "waystone_oracle" / "__init__.py").write_text(
        '__version__ = "1.1.0"\n', encoding="utf-8"
    )
    (app_dir / "README.md").write_text("OLD README\n", encoding="utf-8")
    (app_dir / "config.json").write_text(
        json.dumps({"account_name": "local-secret"}), encoding="utf-8"
    )
    (app_dir / "cache").mkdir(parents=True, exist_ok=True)
    (app_dir / "cache" / "last_scan.json").write_text(
        json.dumps({"cached": True}), encoding="utf-8"
    )
    (app_dir / "WaystoneOracle.exe").write_bytes(b"LOCAL-EXE")
    (app_dir / "notes.txt").write_text("local notes", encoding="utf-8")
    (app_dir / "VERSION").write_text("1.1.0\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# Versions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1.1.0", (1, 1, 0)),
        ("v1.2.3", (1, 2, 3)),
        ("V1.2.3", (1, 2, 3)),
        ("1.2.3-beta", (1, 2, 3)),
        (" 1.2.3 ", (1, 2, 3)),
        ("1.2.3 beta", (1, 2, 3)),
        ("1", (1,)),
        ("1.2", (1, 2)),
        ("1.2.3.4", (1, 2, 3, 4)),
        ("1.2.3+build.5", (1, 2, 3)),
    ],
)
def test_parse_version_valid(text: str, expected: tuple[int, ...]) -> None:
    assert parse_version(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "abc",
        "v",
        "1..2",
        "-1.0",
        "1.2.3.4.5",
        "1.2.3.",
        "1.2.x",
        "1,2,3",
    ],
)
def test_parse_version_invalid(text: str) -> None:
    assert parse_version(text) is None


def test_is_newer_version() -> None:
    assert is_newer_version("1.2.0", "1.1.0") is True
    assert is_newer_version("1.1", "1.0.9") is True
    assert is_newer_version("2.0.0", "1.9.9") is True
    assert is_newer_version("1.1.0", "1.1") is False
    assert is_newer_version("1.1", "1.1.0") is False
    assert is_newer_version("1.1.0", "1.1.0") is False
    assert is_newer_version("1.0.9", "1.1") is False
    assert is_newer_version("invalid", "1.0.0") is False
    assert is_newer_version("1.2.0", "invalid") is False
    assert is_newer_version("", "") is False


def test_version_files_and_local_version(tmp_path: Path) -> None:
    assert (ROOT / VERSION_FILE).read_bytes() == b"1.1.0\n"
    assert package_version == "1.1.0"
    assert get_local_version() == "1.1.0"
    assert get_local_version(ROOT) == "1.1.0"

    (tmp_path / "VERSION").write_text("v1.3.0-beta\n", encoding="utf-8")
    assert get_local_version(tmp_path) == "v1.3.0-beta"

    (tmp_path / "VERSION").write_text("pas une version\n", encoding="utf-8")
    assert get_local_version(tmp_path) == package_version

    (tmp_path / "VERSION").unlink()
    assert get_local_version(tmp_path) == package_version


# ---------------------------------------------------------------------------
# Vérification des mises à jour
# ---------------------------------------------------------------------------


def test_check_for_update_available() -> None:
    calls: list[tuple[str, float]] = []

    def fetcher(url: str, timeout: float) -> bytes:
        calls.append((url, timeout))
        return b"1.2.0\n"

    info = check_for_update(
        DEFAULT_UPDATE_REPO,
        "1.1.0",
        timeout=3.5,
        fetcher=fetcher,
    )
    assert info.available is True
    assert info.current_version == "1.1.0"
    assert info.latest_version == "1.2.0"
    assert info.error == ""
    assert info.download_url == (
        "https://github.com/MarinWasAsleep/waystone-oracle/"
        "archive/refs/heads/main.zip"
    )
    assert info.release_url == (
        "https://github.com/MarinWasAsleep/waystone-oracle/releases"
    )
    assert calls == [
        (
            "https://raw.githubusercontent.com/MarinWasAsleep/"
            "waystone-oracle/main/VERSION",
            3.5,
        )
    ]


def test_check_for_update_up_to_date() -> None:
    info = check_for_update(
        " MarinWasAsleep/waystone-oracle ",
        "1.2.0",
        fetcher=lambda _url, _timeout: b"1.2.0",
    )
    assert info.available is False
    assert info.latest_version == "1.2.0"
    assert info.error == ""


def test_check_for_update_network_error_returns_info() -> None:
    def boom(_url: str, _timeout: float) -> bytes:
        raise OSError("réseau indisponible")

    info = check_for_update("owner/repo", "1.1.0", fetcher=boom)
    assert info.available is False
    assert info.current_version == "1.1.0"
    assert info.error
    assert "réseau indisponible" in info.error


def test_check_for_update_invalid_remote_content() -> None:
    info = check_for_update(
        "owner/repo", "1.1.0", fetcher=lambda _url, _timeout: b"n'importe quoi"
    )
    assert info.available is False
    assert info.error


@pytest.mark.parametrize(
    "bad_repo",
    ["", "   ", "badrepo", "a/b/c", "../owner/repo", "owner/..", "own er/repo"],
)
def test_check_for_update_invalid_repo(bad_repo: str) -> None:
    def should_not_be_called(_url: str, _timeout: float) -> bytes:
        raise AssertionError("le fetcher ne doit pas être appelé")

    info = check_for_update(bad_repo, "1.1.0", fetcher=should_not_be_called)
    assert info.available is False
    assert info.error


# ---------------------------------------------------------------------------
# Installation d'archive
# ---------------------------------------------------------------------------


def test_whitelisted_paths_constant() -> None:
    assert isinstance(WHITELISTED_UPDATE_PATHS, tuple)
    assert set(WHITELISTED_UPDATE_PATHS) == {
        "waystone_oracle",
        "discord_bridge_extension",
        "launcher",
        "README.md",
        "config.example.json",
        "VERSION",
    }


def test_apply_update_archive_success_backup_and_preservation(tmp_path: Path) -> None:
    app_dir = tmp_path / "app"
    _create_local_app(app_dir)
    archive = _make_zip(
        {
            **_valid_archive_entries(),
            "waystone_oracle/__pycache__/main.cpython-311.pyc": b"JUNK",
            "waystone_oracle/old.pyc": b"JUNK",
            "tests/test_evil.py": "EVIL TEST\n",
            "config.json": '{"evil": true}\n',
            "cache/last_scan.json": '{"evil": true}\n',
            "WaystoneOracle.exe": b"EVIL-EXE",
        }
    )

    result = apply_update_archive(archive, app_dir, expected_version="1.2.0")

    assert result.applied is True
    assert result.version == "1.2.0"
    assert result.message
    assert result.updated_files == sorted(
        [
            "VERSION",
            "README.md",
            "config.example.json",
            "waystone_oracle/__init__.py",
            "waystone_oracle/main.py",
            "waystone_oracle/new_module.py",
        ]
    )
    assert result.backup_dir is not None
    backup_dir = Path(result.backup_dir)
    assert backup_dir.is_dir()
    assert backup_dir.parent.parent == app_dir / "cache"
    assert "_v1.2.0" in backup_dir.name

    # Fichiers whitelist installés.
    assert (app_dir / "VERSION").read_text(encoding="utf-8").strip() == "1.2.0"
    assert (app_dir / "waystone_oracle" / "main.py").read_text(encoding="utf-8") == (
        "NEW MAIN\n"
    )
    assert (app_dir / "waystone_oracle" / "new_module.py").read_text(
        encoding="utf-8"
    ) == "NEW MODULE\n"
    assert (app_dir / "README.md").read_text(encoding="utf-8") == "NEW README\n"

    # Fichiers locaux / exclus intacts.
    assert json.loads((app_dir / "config.json").read_text(encoding="utf-8")) == {
        "account_name": "local-secret"
    }
    assert json.loads((app_dir / "cache" / "last_scan.json").read_text(encoding="utf-8")) == {
        "cached": True
    }
    assert (app_dir / "WaystoneOracle.exe").read_bytes() == b"LOCAL-EXE"
    assert (app_dir / "notes.txt").read_text(encoding="utf-8") == "local notes"
    assert not (app_dir / "waystone_oracle" / "__pycache__").exists()
    assert not (app_dir / "waystone_oracle" / "old.pyc").exists()
    assert not (app_dir / "tests").exists()

    # Sauvegarde des anciens fichiers remplacés.
    assert (backup_dir / "waystone_oracle" / "main.py").read_text(
        encoding="utf-8"
    ) == "OLD MAIN\n"
    assert (backup_dir / "waystone_oracle" / "__init__.py").read_text(
        encoding="utf-8"
    ) == '__version__ = "1.1.0"\n'
    assert (backup_dir / "README.md").read_text(encoding="utf-8") == "OLD README\n"
    assert (backup_dir / "VERSION").read_text(encoding="utf-8") == "1.1.0\n"
    assert not (backup_dir / "waystone_oracle" / "new_module.py").exists()


def test_apply_update_archive_without_root_and_no_existing_files(tmp_path: Path) -> None:
    app_dir = tmp_path / "fresh"
    archive = _make_zip(_valid_archive_entries(), root=None)
    result = apply_update_archive(archive, app_dir)
    assert result.applied is True
    assert result.version == "1.2.0"
    assert result.backup_dir is None
    assert (app_dir / "VERSION").read_text(encoding="utf-8").strip() == "1.2.0"
    assert (app_dir / "waystone_oracle" / "main.py").exists()


def test_apply_rejects_path_traversal_without_changes(tmp_path: Path) -> None:
    app_dir = tmp_path / "app"
    _create_local_app(app_dir)
    archive = _make_zip(
        {**_valid_archive_entries(), "../evil.txt": "EVIL\n"},
        root=None,
    )
    result = apply_update_archive(archive, app_dir, expected_version="1.2.0")
    assert result.applied is False
    assert result.message
    assert (app_dir / "waystone_oracle" / "main.py").read_text(encoding="utf-8") == (
        "OLD MAIN\n"
    )
    assert (app_dir / "VERSION").read_text(encoding="utf-8") == "1.1.0\n"
    assert not (app_dir / "waystone_oracle" / "new_module.py").exists()
    assert not (tmp_path / "evil.txt").exists()
    assert not (app_dir / "cache" / "update_backup").exists()


@pytest.mark.parametrize(
    "bad_name",
    [
        "/absolute.txt",
        "C:/evil.txt",
        "waystone-oracle-main//waystone_oracle/main.py",
        "waystone-oracle-main/./VERSION",
    ],
)
def test_apply_rejects_suspicious_paths(tmp_path: Path, bad_name: str) -> None:
    app_dir = tmp_path / "app"
    _create_local_app(app_dir)
    archive = _make_zip({**_valid_archive_entries(), bad_name: b"EVIL"})
    result = apply_update_archive(archive, app_dir)
    assert result.applied is False
    assert (app_dir / "waystone_oracle" / "main.py").read_text(encoding="utf-8") == (
        "OLD MAIN\n"
    )


def test_apply_rejects_backslash_entry(tmp_path: Path) -> None:
    app_dir = tmp_path / "app"
    _create_local_app(app_dir)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for rel, content in _valid_archive_entries().items():
            zf.writestr(f"waystone-oracle-main/{rel}", content)
        # ZipInfo normalise os.sep à la construction : on force un backslash
        # après coup pour vérifier le rejet explicite.
        info = zipfile.ZipInfo("placeholder.txt")
        info.filename = "waystone-oracle-main/waystone_oracle\\main.py"
        zf.writestr(info, "EVIL")
    result = apply_update_archive(buffer.getvalue(), app_dir)
    assert result.applied is False
    assert (app_dir / "waystone_oracle" / "main.py").read_text(encoding="utf-8") == (
        "OLD MAIN\n"
    )


def test_apply_rejects_symlink_entry(tmp_path: Path) -> None:
    app_dir = tmp_path / "app"
    _create_local_app(app_dir)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for rel, content in _valid_archive_entries().items():
            zf.writestr(f"waystone-oracle-main/{rel}", content)
        info = zipfile.ZipInfo("waystone-oracle-main/waystone_oracle/link.py")
        info.create_system = 3
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(info, "waystone_oracle/main.py")
    result = apply_update_archive(buffer.getvalue(), app_dir)
    assert result.applied is False
    assert not (app_dir / "waystone_oracle" / "link.py").exists()


def test_apply_rejects_duplicate_entries(tmp_path: Path) -> None:
    app_dir = tmp_path / "app"
    _create_local_app(app_dir)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for rel, content in _valid_archive_entries().items():
            zf.writestr(f"waystone-oracle-main/{rel}", content)
        zf.writestr("waystone-oracle-main/waystone_oracle/main.py", "DUP")
    result = apply_update_archive(buffer.getvalue(), app_dir)
    assert result.applied is False
    assert (app_dir / "waystone_oracle" / "main.py").read_text(encoding="utf-8") == (
        "OLD MAIN\n"
    )


def test_apply_rejects_invalid_zip(tmp_path: Path) -> None:
    app_dir = tmp_path / "app"
    _create_local_app(app_dir)
    result = apply_update_archive(b"not a zip file", app_dir)
    assert result.applied is False
    assert result.message
    assert (app_dir / "waystone_oracle" / "main.py").read_text(encoding="utf-8") == (
        "OLD MAIN\n"
    )


def test_apply_rejects_version_mismatch_without_changes(tmp_path: Path) -> None:
    app_dir = tmp_path / "app"
    _create_local_app(app_dir)
    archive = _make_zip(_valid_archive_entries())
    result = apply_update_archive(archive, app_dir, expected_version="1.3.0")
    assert result.applied is False
    assert result.message
    assert (app_dir / "VERSION").read_text(encoding="utf-8") == "1.1.0\n"
    assert (app_dir / "waystone_oracle" / "main.py").read_text(encoding="utf-8") == (
        "OLD MAIN\n"
    )
    assert not (app_dir / "waystone_oracle" / "new_module.py").exists()
    assert not (app_dir / "cache" / "update_backup").exists()


def test_apply_rejects_missing_required_files(tmp_path: Path) -> None:
    app_dir = tmp_path / "app"
    _create_local_app(app_dir)
    entries = _valid_archive_entries()
    del entries["waystone_oracle/main.py"]
    result = apply_update_archive(_make_zip(entries), app_dir)
    assert result.applied is False
    assert "waystone_oracle/main.py" in result.message
    assert (app_dir / "waystone_oracle" / "main.py").read_text(encoding="utf-8") == (
        "OLD MAIN\n"
    )


def test_apply_rolls_back_on_replace_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_dir = tmp_path / "app"
    _create_local_app(app_dir)
    archive = _make_zip(
        {
            **_valid_archive_entries(),
            "waystone_oracle/new_module.py": "NEW MODULE\n",
        }
    )
    real_replace = updater.os.replace

    def flaky_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        dst_str = str(dst).replace("\\", "/")
        if dst_str.endswith("/VERSION"):
            raise OSError("fichier verrouillé (simulation)")
        real_replace(src, dst)

    monkeypatch.setattr(updater.os, "replace", flaky_replace)

    result = apply_update_archive(archive, app_dir, expected_version="1.2.0")

    assert result.applied is False
    assert "verrouillé" in result.message
    # Anciens fichiers restaurés.
    assert (app_dir / "waystone_oracle" / "main.py").read_text(encoding="utf-8") == (
        "OLD MAIN\n"
    )
    assert (app_dir / "waystone_oracle" / "__init__.py").read_text(
        encoding="utf-8"
    ) == '__version__ = "1.1.0"\n'
    assert (app_dir / "README.md").read_text(encoding="utf-8") == "OLD README\n"
    assert (app_dir / "VERSION").read_text(encoding="utf-8") == "1.1.0\n"
    # Nouveau fichier supprimé.
    assert not (app_dir / "waystone_oracle" / "new_module.py").exists()
    # Fichiers locaux intacts.
    assert json.loads((app_dir / "config.json").read_text(encoding="utf-8")) == {
        "account_name": "local-secret"
    }
    assert (app_dir / "WaystoneOracle.exe").read_bytes() == b"LOCAL-EXE"
    # Pas de fichier temporaire résiduel.
    assert not list(app_dir.rglob("*.tmp"))


# ---------------------------------------------------------------------------
# Téléchargement + application
# ---------------------------------------------------------------------------


def test_download_and_apply_update_success(tmp_path: Path) -> None:
    app_dir = tmp_path / "app"
    _create_local_app(app_dir)
    archive = _make_zip(_valid_archive_entries())
    info = UpdateInfo(
        available=True,
        current_version="1.1.0",
        latest_version="1.2.0",
        download_url="https://example.invalid/main.zip",
        release_url="https://example.invalid/releases",
    )
    fetched: list[tuple[str, float]] = []
    messages: list[str] = []

    def fetcher(url: str, timeout: float) -> bytes:
        fetched.append((url, timeout))
        return archive

    result = download_and_apply_update(
        info,
        app_dir,
        timeout=12.0,
        fetcher=fetcher,
        progress=messages.append,
    )

    assert result.applied is True
    assert result.version == "1.2.0"
    assert messages == ["Téléchargement...", "Installation..."]
    assert fetched == [("https://example.invalid/main.zip", 12.0)]
    assert (app_dir / "VERSION").read_text(encoding="utf-8").strip() == "1.2.0"
    assert json.loads((app_dir / "config.json").read_text(encoding="utf-8")) == {
        "account_name": "local-secret"
    }


def test_download_and_apply_update_not_available(tmp_path: Path) -> None:
    info = UpdateInfo(available=False, current_version="1.1.0")

    def fetcher(_url: str, _timeout: float) -> bytes:
        raise AssertionError("aucun téléchargement ne doit être tenté")

    result = download_and_apply_update(info, tmp_path, fetcher=fetcher)
    assert result.applied is False
    assert result.message == "Aucune mise à jour disponible."


def test_download_and_apply_update_network_error(tmp_path: Path) -> None:
    info = UpdateInfo(
        available=True,
        current_version="1.1.0",
        latest_version="1.2.0",
        download_url="https://example.invalid/main.zip",
    )
    messages: list[str] = []

    def fetcher(_url: str, _timeout: float) -> bytes:
        raise OSError("connexion coupée")

    result = download_and_apply_update(
        info, tmp_path, fetcher=fetcher, progress=messages.append
    )
    assert result.applied is False
    assert "connexion coupée" in result.message
    assert messages == ["Téléchargement..."]


# ---------------------------------------------------------------------------
# Redémarrage
# ---------------------------------------------------------------------------


def test_restart_after_exit_spawns_detached_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[list[str], dict[str, object]]] = []

    class DummyPopen:
        def __init__(self, args: list[str], **kwargs: object) -> None:
            calls.append((args, kwargs))

    monkeypatch.setattr(updater.subprocess, "Popen", DummyPopen)

    exe = "C:/Python/pythonw.exe"
    restart_after_exit(tmp_path, delay_seconds=0.5, python_exe=exe)

    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args[0] == exe
    assert args[1] == "-c"
    helper_code = args[2]
    assert "0.5" in helper_code
    assert "waystone_oracle.main" in helper_code
    assert json.dumps(str(tmp_path.resolve())) in helper_code
    assert kwargs["cwd"] == str(tmp_path.resolve())
    assert kwargs["stdin"] == subprocess.DEVNULL
    assert kwargs["stdout"] == subprocess.DEVNULL
    assert kwargs["stderr"] == subprocess.DEVNULL
    if updater.sys.platform == "win32":
        expected_flags = int(
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        assert int(kwargs["creationflags"]) == expected_flags
    else:
        assert kwargs["start_new_session"] is True


def test_restart_after_exit_rejects_negative_delay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    called = False

    def fake_popen(*_args: object, **_kwargs: object) -> object:
        nonlocal called
        called = True
        return object()

    monkeypatch.setattr(updater.subprocess, "Popen", fake_popen)
    with pytest.raises(ValueError):
        restart_after_exit(tmp_path, delay_seconds=-1)
    assert called is False


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def test_config_defaults_and_example_include_new_settings() -> None:
    expected = {
        "check_updates_on_startup": True,
        "update_repo": "MarinWasAsleep/waystone-oracle",
        "stash_scan_min_tier": 15,
        "stash_scan_use_all_routes": True,
        "local_gold_max_lower_ratio": 4.0,
        "local_near_floor_max_chaos": 2.0,
    }
    for key, value in expected.items():
        assert DEFAULT_CONFIG[key] == value
    example = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))
    for key, value in expected.items():
        assert example[key] == value
    assert "discord_bot_token" in example and example["discord_bot_token"] == ""


def test_normalize_config_new_settings_coercions() -> None:
    defaults = normalize_config({})
    assert defaults["check_updates_on_startup"] is True
    assert defaults["update_repo"] == "MarinWasAsleep/waystone-oracle"
    assert defaults["stash_scan_min_tier"] == 15
    assert defaults["stash_scan_use_all_routes"] is True
    assert defaults["local_gold_max_lower_ratio"] == 4.0
    assert defaults["local_near_floor_max_chaos"] == 2.0

    cfg = normalize_config(
        {
            "check_updates_on_startup": 0,
            "update_repo": "  OtherOwner/other-repo_2.git  ",
            "stash_scan_min_tier": "12",
            "stash_scan_use_all_routes": 0,
            "local_gold_max_lower_ratio": "2.5",
            "local_near_floor_max_chaos": 0,
        }
    )
    assert cfg["check_updates_on_startup"] is False
    assert cfg["update_repo"] == "OtherOwner/other-repo_2.git"
    assert cfg["stash_scan_min_tier"] == 12
    assert cfg["stash_scan_use_all_routes"] is False
    assert cfg["local_gold_max_lower_ratio"] == 2.5
    assert cfg["local_near_floor_max_chaos"] == 0.0

    # Clamp / validation.
    assert normalize_config({"stash_scan_min_tier": 99})["stash_scan_min_tier"] == 16
    assert normalize_config({"stash_scan_min_tier": -4})["stash_scan_min_tier"] == 0
    assert normalize_config({"stash_scan_min_tier": "bad"})["stash_scan_min_tier"] == 15
    assert normalize_config({"stash_scan_min_tier": True})["stash_scan_min_tier"] == 15
    assert (
        normalize_config({"local_gold_max_lower_ratio": 0.5})[
            "local_gold_max_lower_ratio"
        ]
        == 4.0
    )
    assert (
        normalize_config({"local_gold_max_lower_ratio": "bad"})[
            "local_gold_max_lower_ratio"
        ]
        == 4.0
    )
    assert (
        normalize_config({"local_near_floor_max_chaos": -1})[
            "local_near_floor_max_chaos"
        ]
        == 2.0
    )
    assert (
        normalize_config({"local_near_floor_max_chaos": "bad"})[
            "local_near_floor_max_chaos"
        ]
        == 2.0
    )
    for bad_repo in ("", "bad", "a/b/c", "a b/c", "a/b,c", "../owner/repo", "owner/.."):
        assert (
            normalize_config({"update_repo": bad_repo})["update_repo"]
            == "MarinWasAsleep/waystone-oracle"
        )
    assert normalize_config({"check_updates_on_startup": "yes"})[
        "check_updates_on_startup"
    ] is True
    assert normalize_config({"stash_scan_use_all_routes": "non"})[
        "stash_scan_use_all_routes"
    ] is True
