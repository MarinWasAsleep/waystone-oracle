"""Short release notes, shown once at the first start after an update.

Every release adds its entry at the top of ``WHATS_NEW``, written for someone
who has never opened the source: what they can now do, and where to click.
A test fails when the current version has no entry.
"""

from __future__ import annotations

from pathlib import Path

SEEN_FILE = "whats_new_seen.txt"

# (version, ((title, explanation), ...)), newest first.
WHATS_NEW: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    (
        "1.8.0",
        (
            (
                "Choisissez plusieurs Waystones",
                "Ctrl+clic sur les lignes, ou glissez la souris sur la liste "
                "(Ctrl+glisser pour en ajouter).",
            ),
            (
                "Vérifiez seulement celles-là",
                "Le bouton « Vérifier en ligne (N) », ou le clic droit, ne contrôle "
                "que les lignes choisies.",
            ),
            (
                "Vérification lente des incertains",
                "Un bouton contrôle tous les « Peu fiable » et « À confirmer », les "
                "plus chers d'abord, environ une toutes les 20 secondes. Vous pouvez "
                "continuer à utiliser l'application, et l'arrêter à tout moment.",
            ),
            (
                "Notes à la chaîne",
                "Copie la première note de prix ; après chaque Ctrl+V dans le jeu, la "
                "suivante est prête et sa case est entourée en blanc sur l'overlay.",
            ),
            (
                "Les prix vérifiés restent 6 heures",
                "Un nouveau scan ne les remplace plus par une estimation.",
            ),
        ),
    ),
)


def _parts(version: str) -> tuple[int, ...]:
    try:
        return tuple(int(part) for part in str(version).strip().split("."))
    except ValueError:
        return ()


def pending_notes(
    last_seen: str | None, current: str
) -> list[tuple[str, tuple[tuple[str, str], ...]]]:
    """Entries to show: those newer than ``last_seen``, up to ``current``.

    With nothing recorded yet, only the current version is shown.
    """
    seen, now = _parts(last_seen or ""), _parts(current)
    return [
        (version, items)
        for version, items in WHATS_NEW
        if (seen < _parts(version) <= now if seen else _parts(version) == now)
    ]


def read_seen(cache_dir: Path) -> str | None:
    try:
        return (Path(cache_dir) / SEEN_FILE).read_text(encoding="utf-8").strip() or None
    except (OSError, UnicodeError):
        return None


def write_seen(cache_dir: Path, version: str) -> None:
    try:
        Path(cache_dir).mkdir(parents=True, exist_ok=True)
        (Path(cache_dir) / SEEN_FILE).write_text(version, encoding="utf-8")
    except OSError:
        pass
