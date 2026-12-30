"""Mise à jour GitHub légère (stdlib uniquement) pour WaystoneOracle.

Le module télécharge l'archive de la branche ``main`` du dépôt configuré et
n'installe que les fichiers d'exécution autorisés (whitelist), sans jamais
toucher à ``config.json``, ``cache/`` ni aux exécutables locaux.
"""

from __future__ import annotations

import argparse
import io
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

try:  # Repli de version si le fichier VERSION est absent/invalide.
    from waystone_oracle import __version__ as _PACKAGE_VERSION
except Exception:  # pragma: no cover - cas dégradé uniquement
    _PACKAGE_VERSION = "1.1.0"

DEFAULT_UPDATE_REPO = "MarinWasAsleep/waystone-oracle"
VERSION_FILE = "VERSION"
WHITELISTED_UPDATE_PATHS: tuple[str, ...] = (
    "waystone_oracle",
    "discord_bridge_extension",
    "launcher",
    "README.md",
    "config.example.json",
    "VERSION",
)

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_VERSION_RE = re.compile(
    r"^(\d+(?:\.\d+){0,3})(?:$|[\s\-+][A-Za-z0-9._+\- ]*$)"
)
_EXCLUDED_PARTS = {
    "__pycache__",
    ".git",
    ".pytest_cache",
    "cache",
    "tests",
    "test",
}
_EXCLUDED_SUFFIXES = (".pyc", ".pyo", ".exe")
_REQUIRED_ARCHIVE_FILES = (
    "waystone_oracle/main.py",
    "waystone_oracle/__init__.py",
    VERSION_FILE,
)


@dataclass(frozen=True)
class UpdateInfo:
    available: bool
    current_version: str
    latest_version: str = ""
    download_url: str = ""
    release_url: str = ""
    error: str = ""


@dataclass
class UpdateResult:
    applied: bool
    message: str
    version: str = ""
    updated_files: list[str] = field(default_factory=list)
    backup_dir: str | None = None


def parse_version(text: str) -> tuple[int, ...] | None:
    """Parse une version de type ``1.2.3`` / ``v1.2.3-beta``.

    Accepte 1 à 4 composants numériques, un préfixe ``v`` et un suffixe
    (``-beta``, espace, etc.). Retourne ``None`` si la chaîne est invalide.
    """
    if not isinstance(text, str):
        return None
    value = text.strip()
    if not value:
        return None
    if value[0] in ("v", "V"):
        value = value[1:].lstrip()
    if not value:
        return None
    match = _VERSION_RE.fullmatch(value)
    if match is None:
        return None
    parts = match.group(1).split(".")
    try:
        return tuple(int(part) for part in parts)
    except ValueError:  # pragma: no cover - le regex garantit des chiffres
        return None


def is_newer_version(remote: str, local: str) -> bool:
    """Indique si ``remote`` est strictement plus récent que ``local``."""
    remote_tuple = parse_version(remote)
    local_tuple = parse_version(local)
    if remote_tuple is None or local_tuple is None:
        return False
    length = max(len(remote_tuple), len(local_tuple))
    remote_padded = remote_tuple + (0,) * (length - len(remote_tuple))
    local_padded = local_tuple + (0,) * (length - len(local_tuple))
    return remote_padded > local_padded


def _default_app_dir() -> Path:
    return Path(__file__).resolve().parent.parent


def get_local_version(app_dir: Path | str | None = None) -> str:
    """Lit VERSION à la racine de l'application, sinon repli sur __version__."""
    root = Path(app_dir) if app_dir is not None else _default_app_dir()
    version_path = root / VERSION_FILE
    try:
        text = version_path.read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeDecodeError):
        text = ""
    if text and parse_version(text) is not None:
        return text
    return str(_PACKAGE_VERSION)


def _normalize_repo(repo: str) -> str | None:
    if not isinstance(repo, str):
        return None
    cleaned = repo.strip()
    if not cleaned or _REPO_RE.fullmatch(cleaned) is None:
        return None
    owner, name = cleaned.split("/", 1)
    if owner in (".", "..") or name in (".", ".."):
        return None
    if ".." in owner or ".." in name:
        return None
    return f"{owner}/{name}"


def _default_fetcher(user_agent: str) -> Callable[[str, float], bytes]:
    def fetch(url: str, timeout: float) -> bytes:
        request = urllib.request.Request(
            url, headers={"User-Agent": user_agent, "Accept": "*/*"}
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read()

    return fetch


def check_for_update(
    repo: str = DEFAULT_UPDATE_REPO,
    current_version: str | None = None,
    *,
    timeout: float = 10.0,
    fetcher: Callable[[str, float], bytes] | None = None,
    user_agent: str | None = None,
) -> UpdateInfo:
    """Vérifie la dernière version publiée sur la branche ``main`` du dépôt."""
    current = (
        current_version
        if isinstance(current_version, str) and current_version.strip()
        else get_local_version()
    )
    current = current.strip()
    normalized_repo = _normalize_repo(repo)
    if normalized_repo is None:
        return UpdateInfo(
            available=False,
            current_version=current,
            error=f"Dépôt GitHub invalide : {repo!r} (format attendu owner/name).",
        )

    version_url = (
        f"https://raw.githubusercontent.com/{normalized_repo}/main/{VERSION_FILE}"
    )
    download_url = (
        f"https://github.com/{normalized_repo}/archive/refs/heads/main.zip"
    )
    release_url = f"https://github.com/{normalized_repo}/releases"
    agent = user_agent or f"WaystoneOracle-Updater/{current or _PACKAGE_VERSION}"
    fetch = fetcher or _default_fetcher(agent)

    try:
        raw = fetch(version_url, timeout)
    except Exception as exc:
        return UpdateInfo(
            available=False,
            current_version=current,
            download_url=download_url,
            release_url=release_url,
            error=f"Impossible de vérifier les mises à jour : {exc}",
        )

    if not isinstance(raw, (bytes, bytearray)):
        return UpdateInfo(
            available=False,
            current_version=current,
            download_url=download_url,
            release_url=release_url,
            error="Réponse de version distante invalide.",
        )
    try:
        latest = bytes(raw).decode("utf-8-sig").strip()
    except UnicodeDecodeError:
        return UpdateInfo(
            available=False,
            current_version=current,
            download_url=download_url,
            release_url=release_url,
            error="Version distante illisible (encodage UTF-8 attendu).",
        )
    if not latest or parse_version(latest) is None:
        return UpdateInfo(
            available=False,
            current_version=current,
            download_url=download_url,
            release_url=release_url,
            error=f"Version distante invalide : {latest!r}.",
        )

    available = is_newer_version(latest, current)
    return UpdateInfo(
        available=available,
        current_version=current,
        latest_version=latest,
        download_url=download_url,
        release_url=release_url,
    )


def _validate_zip_parts(name: str) -> tuple[str, ...] | None:
    """Valide un nom d'entrée zip et retourne ses composantes, ou None."""
    if not isinstance(name, str) or not name:
        return None
    if "\x00" in name or "\\" in name:
        return None
    if ":" in name:
        return None
    if name.startswith("/"):
        return None
    is_dir = name.endswith("/")
    trimmed = name[:-1] if is_dir else name
    if not trimmed:
        return None
    parts = tuple(trimmed.split("/"))
    if any(part in ("", ".", "..") for part in parts):
        return None
    return parts


def _is_whitelisted_path(rel_path: str) -> bool:
    parts = rel_path.split("/")
    if not parts or parts[0] not in WHITELISTED_UPDATE_PATHS:
        return False
    for part in parts:
        lowered = part.lower()
        if lowered in _EXCLUDED_PARTS:
            return False
        if lowered == "config.json":
            return False
        if lowered.endswith(_EXCLUDED_SUFFIXES):
            return False
    return True


def _prepare_archive_entries(
    archive_bytes: bytes,
    expected_version: str | None,
    modes: dict[str, int] | None = None,
) -> tuple[dict[str, bytes], str]:
    """Valide complètement l'archive et retourne (fichiers whitelist, version)."""
    if not isinstance(archive_bytes, (bytes, bytearray)) or not archive_bytes:
        raise ValueError("Archive de mise à jour vide ou invalide.")

    try:
        zf = zipfile.ZipFile(io.BytesIO(bytes(archive_bytes)))
    except (zipfile.BadZipFile, OSError) as exc:
        raise ValueError(f"Archive de mise à jour invalide : {exc}") from exc

    with zf:
        raw_entries: list[tuple[zipfile.ZipInfo, tuple[str, ...], bool]] = []
        seen_names: set[str] = set()
        for info in zf.infolist():
            parts = _validate_zip_parts(info.filename)
            if parts is None:
                raise ValueError(
                    f"Chemin d'archive refusé : {info.filename!r}"
                )
            is_dir_name = info.filename.endswith("/")
            normalized_key = "/".join(parts).casefold()
            if normalized_key in seen_names:
                raise ValueError(
                    f"Entrée en double dans l'archive : {info.filename!r}"
                )
            seen_names.add(normalized_key)

            unix_mode = (info.external_attr >> 16) & 0xFFFF
            file_type = unix_mode & 0o170000
            if file_type:
                if file_type == stat.S_IFLNK:
                    raise ValueError(
                        f"Lien symbolique refusé dans l'archive : {info.filename!r}"
                    )
                if is_dir_name:
                    if file_type != stat.S_IFDIR:
                        raise ValueError(
                            f"Entrée non régulière refusée : {info.filename!r}"
                        )
                elif file_type != stat.S_IFREG:
                    raise ValueError(
                        f"Entrée non régulière refusée : {info.filename!r}"
                    )
            raw_entries.append((info, parts, is_dir_name))

        file_entries = [
            (info, parts) for info, parts, is_dir in raw_entries if not is_dir
        ]
        if not file_entries:
            raise ValueError("Archive de mise à jour vide (aucun fichier).")

        # Archive GitHub : racine unique « waystone-oracle-main/ » à retirer.
        first_parts = {parts[0] for _info, parts in file_entries}
        strip_root = (
            len(first_parts) == 1
            and all(len(parts) >= 2 for _info, parts in file_entries)
        )

        selected: dict[str, bytes] = {}
        for info, parts in file_entries:
            if strip_root:
                parts = parts[1:]
            rel_path = "/".join(parts)
            if not _is_whitelisted_path(rel_path):
                continue
            try:
                data = zf.read(info)
            except (zipfile.BadZipFile, OSError, RuntimeError) as exc:
                raise ValueError(
                    f"Impossible de lire l'entrée {info.filename!r} : {exc}"
                ) from exc
            selected[rel_path] = data
            if modes is not None:
                modes[rel_path] = (info.external_attr >> 16) & 0o777

    missing = [p for p in _REQUIRED_ARCHIVE_FILES if p not in selected]
    if missing:
        raise ValueError(
            "Archive incomplète, fichiers requis manquants : " + ", ".join(missing)
        )

    try:
        version_text = selected[VERSION_FILE].decode("utf-8-sig").strip()
    except UnicodeDecodeError as exc:
        raise ValueError("Fichier VERSION illisible (UTF-8 attendu).") from exc
    if not version_text or parse_version(version_text) is None:
        raise ValueError(f"Version invalide dans l'archive : {version_text!r}.")

    if expected_version is not None and str(expected_version).strip():
        expected_parsed = parse_version(str(expected_version))
        if expected_parsed is None or parse_version(version_text) != expected_parsed:
            raise ValueError(
                "La version de l'archive "
                f"({version_text}) ne correspond pas à la version attendue "
                f"({expected_version})."
            )

    return selected, version_text


_BACKUP_NAME_RE = re.compile(r"^\d{8}T\d{12}Z_v")
_KEPT_BACKUPS = 3


def _target_mode(rel_path: str, target: Path, archive_mode: int) -> int:
    """Permissions POSIX du fichier installé (``mkstemp`` crée en 0600)."""
    try:
        existing = stat.S_IMODE(target.stat().st_mode)
    except OSError:
        existing = 0
    mode = existing | (archive_mode or 0o644)
    if rel_path.endswith(".sh"):
        mode |= 0o755
    return mode


def _prune_backups(backup_parent: Path) -> None:
    """Ne conserve que les dernières sauvegardes créées par l'updater."""
    try:
        backups = sorted(
            entry
            for entry in backup_parent.iterdir()
            if _BACKUP_NAME_RE.match(entry.name)
            and entry.is_dir()
            and not entry.is_symlink()
        )
    except OSError:
        return
    for old in backups[:-_KEPT_BACKUPS]:
        shutil.rmtree(old, ignore_errors=True)


def apply_update_archive(
    archive_bytes: bytes,
    app_dir: Path | str,
    *,
    expected_version: str | None = None,
) -> UpdateResult:
    """Installe une archive de mise à jour dans ``app_dir`` (hors ligne)."""
    modes: dict[str, int] = {}
    try:
        selected, version_text = _prepare_archive_entries(
            archive_bytes, expected_version, modes
        )
    except ValueError as exc:
        return UpdateResult(applied=False, message=str(exc))
    except Exception as exc:  # pragma: no cover - garde-fou défensif
        return UpdateResult(
            applied=False, message=f"Archive de mise à jour invalide : {exc}"
        )

    root = Path(app_dir)
    ordered_paths = sorted(selected)
    # Installer VERSION en dernier pour ne l'annoncer qu'après le reste.
    if VERSION_FILE in ordered_paths:
        ordered_paths = [p for p in ordered_paths if p != VERSION_FILE] + [
            VERSION_FILE
        ]

    backup_root: Path | None = None
    backups: dict[str, Path] = {}
    created_dirs: list[Path] = []
    applied: list[tuple[str, Path, Path | None]] = []

    try:
        # 1. Vérifier les cibles et sauvegarder les fichiers existants.
        for rel_path in ordered_paths:
            target = root / Path(*rel_path.split("/"))
            if target.exists() and not target.is_file():
                raise OSError(
                    f"La cible n'est pas un fichier : {rel_path}"
                )
            if target.is_file():
                if backup_root is None:
                    stamp = datetime.now(timezone.utc).strftime(
                        "%Y%m%dT%H%M%S%fZ"
                    )
                    safe_version = re.sub(
                        r"[^A-Za-z0-9._-]", "_", version_text
                    )
                    backup_root = (
                        root
                        / "cache"
                        / "update_backup"
                        / f"{stamp}_v{safe_version}"
                    )
                    backup_root.mkdir(parents=True, exist_ok=True)
                backup_file = backup_root / Path(*rel_path.split("/"))
                backup_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, backup_file)
                backups[rel_path] = backup_file

        # 2. Remplacer fichier par fichier via temporaire + os.replace.
        for rel_path in ordered_paths:
            target = root / Path(*rel_path.split("/"))
            # Créer les dossiers parents en mémorisant ceux créés.
            missing_parents: list[Path] = []
            parent = target.parent
            cursor = parent
            while not cursor.exists():
                missing_parents.append(cursor)
                if cursor.parent == cursor:
                    break
                cursor = cursor.parent
            parent.mkdir(parents=True, exist_ok=True)
            created_dirs.extend(reversed(missing_parents))

            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{target.name}.",
                suffix=".tmp",
                dir=str(parent),
            )
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(selected[rel_path])
                if os.name != "nt":
                    os.chmod(
                        tmp_name,
                        _target_mode(rel_path, target, modes.get(rel_path, 0)),
                    )
                os.replace(tmp_name, target)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
            applied.append((rel_path, target, backups.get(rel_path)))

    except Exception as exc:
        # Rollback best-effort : restaurer les sauvegardes, supprimer les nouveaux.
        for rel_path, target, backup_file in reversed(applied):
            try:
                if backup_file is not None and backup_file.is_file():
                    shutil.copy2(backup_file, target)
                else:
                    if target.exists():
                        target.unlink()
            except OSError:
                pass
        for directory in reversed(created_dirs):
            try:
                directory.rmdir()
            except OSError:
                pass
        return UpdateResult(
            applied=False,
            message=f"Échec de l'installation de la mise à jour : {exc}. "
            "Les fichiers existants ont été restaurés.",
            backup_dir=str(backup_root) if backup_root is not None else None,
        )

    if backup_root is not None:
        _prune_backups(backup_root.parent)

    return UpdateResult(
        applied=True,
        message=(
            f"Mise à jour {version_text} installée "
            f"({len(ordered_paths)} fichiers)."
        ),
        version=version_text,
        updated_files=sorted(ordered_paths),
        backup_dir=str(backup_root) if backup_root is not None else None,
    )


def download_and_apply_update(
    info: UpdateInfo,
    app_dir: Path | str,
    *,
    timeout: float = 30.0,
    fetcher: Callable[[str, float], bytes] | None = None,
    progress: Callable[[str], None] | None = None,
) -> UpdateResult:
    """Télécharge puis installe la mise à jour décrite par ``info``."""
    if not info.available:
        return UpdateResult(applied=False, message="Aucune mise à jour disponible.")
    if not info.download_url:
        return UpdateResult(
            applied=False,
            message="URL de téléchargement de la mise à jour manquante.",
        )

    def notify(message: str) -> None:
        if progress is not None:
            try:
                progress(message)
            except Exception:
                pass

    notify("Téléchargement...")
    agent = f"WaystoneOracle-Updater/{info.current_version or _PACKAGE_VERSION}"
    fetch = fetcher or _default_fetcher(agent)
    try:
        archive_bytes = fetch(info.download_url, timeout)
    except Exception as exc:
        return UpdateResult(
            applied=False,
            message=f"Échec du téléchargement de la mise à jour : {exc}",
        )
    if not isinstance(archive_bytes, (bytes, bytearray)) or not archive_bytes:
        return UpdateResult(
            applied=False,
            message="Archive téléchargée vide ou invalide.",
        )

    notify("Installation...")
    return apply_update_archive(
        bytes(archive_bytes),
        app_dir,
        expected_version=info.latest_version or None,
    )


def _build_restart_helper(delay_seconds: float, python_exe: str, app_dir: str) -> str:
    return (
        "import subprocess, time\n"
        f"time.sleep({float(delay_seconds)!r})\n"
        f"subprocess.Popen([{json.dumps(python_exe)}, '-m', "
        f"'waystone_oracle.main'], cwd={json.dumps(app_dir)}, close_fds=True)\n"
    )


def restart_after_exit(
    app_dir: Path | str,
    *,
    delay_seconds: float = 2.0,
    python_exe: str | None = None,
) -> None:
    """Lance un helper détaché qui relance l'application après ``delay_seconds``."""
    try:
        delay = float(delay_seconds)
    except (TypeError, ValueError) as exc:
        raise ValueError("delay_seconds doit être un nombre positif ou nul.") from exc
    if not math.isfinite(delay) or delay < 0:
        raise ValueError("delay_seconds doit être un nombre positif ou nul.")

    directory = Path(app_dir).resolve()
    executable = str(python_exe or sys.executable)
    helper_code = _build_restart_helper(delay, executable, str(directory))

    kwargs: dict[str, object] = {
        "cwd": str(directory),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = int(
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen([executable, "-c", helper_code], **kwargs)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m waystone_oracle.updater",
        description="Vérifie et installe les mises à jour de WaystoneOracle.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--check",
        action="store_true",
        help="Vérifie si une mise à jour est disponible (défaut).",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="Vérifie puis installe la mise à jour si disponible.",
    )
    parser.add_argument(
        "--app-dir",
        default=None,
        help="Répertoire de l'application (défaut : racine du dépôt).",
    )
    parser.add_argument(
        "--repo",
        default=DEFAULT_UPDATE_REPO,
        help="Dépôt GitHub owner/name à interroger.",
    )
    args = parser.parse_args(argv)
    app_dir = Path(args.app_dir) if args.app_dir else _default_app_dir()

    current = get_local_version(app_dir)
    info = check_for_update(args.repo, current)

    if args.apply:
        if info.error:
            print(f"Erreur : {info.error}")
            return 1
        if not info.available:
            print(f"WaystoneOracle {current} est déjà à jour.")
            return 0
        result = download_and_apply_update(
            info, app_dir, progress=lambda message: print(message)
        )
        print(result.message)
        return 0 if result.applied else 1

    print(f"Version actuelle : {info.current_version}")
    print(f"Version distante : {info.latest_version or 'inconnue'}")
    if info.error:
        print(f"Erreur : {info.error}")
        return 1
    if info.available:
        print(f"Mise à jour disponible : {info.latest_version}")
    else:
        print("Aucune mise à jour disponible.")
    return 0


if __name__ == "__main__":  # pragma: no cover - exécution CLI
    raise SystemExit(main())
