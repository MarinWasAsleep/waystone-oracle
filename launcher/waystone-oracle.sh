#!/usr/bin/env bash
# Lanceur Linux (CachyOS/Arch) pour WaystoneOracle.
# Résout le dossier du dépôt à partir de l'emplacement du script, vérifie
# Python et Tkinter, puis démarre l'application en transmettant les arguments
# (par exemple --minimized).

set -euo pipefail

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)"
cd "$APP_DIR"

if command -v python3 >/dev/null 2>&1; then
    PY="python3"
elif command -v python >/dev/null 2>&1; then
    PY="python"
else
    echo "Erreur : Python 3.11+ introuvable (ni 'python3' ni 'python' dans le PATH)." >&2
    echo "Sous CachyOS/Arch, installez-le avec :" >&2
    echo "  sudo pacman -S --needed python tk libx11 libxext xdg-utils" >&2
    exit 1
fi

if ! "$PY" -c "import tkinter" >/dev/null 2>&1; then
    echo "Erreur : Tkinter n'est pas disponible pour '$PY'." >&2
    echo "Sous CachyOS/Arch, Tkinter est fourni par le paquet 'tk'. Installez les dépendances avec :" >&2
    echo "  sudo pacman -S --needed python tk libx11 libxext xdg-utils" >&2
    exit 1
fi

exec "$PY" -m waystone_oracle.main "$@"
