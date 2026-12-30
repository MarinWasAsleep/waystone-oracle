"""Shared colours, widget styling and plain-language help of the desktop window."""

from __future__ import annotations

import sys
import tkinter as tk
from tkinter import ttk
from typing import Any

BG = "#0E1320"  # window
SURFACE = "#151B2B"  # header, panels
RAISED = "#1F2739"  # buttons, inputs, headings
HOVER = "#2A344A"
LINE = "#263048"
TEXT = "#E6EAF2"
MUTED = "#8A94A8"
ACCENT = "#E9A23B"
ACCENT_HOVER = "#F4B65A"
SELECT = "#2B4C8C"

_KINDS = {
    "primary": (ACCENT, "#1A1204", ACCENT_HOVER),
    "secondary": (RAISED, TEXT, HOVER),
    "ghost": (SURFACE, MUTED, RAISED),
}

HELP_SECTIONS: tuple[tuple[str, str], ...] = (
    (
        "Choisir plusieurs Waystones",
        "Ctrl+clic ajoute ou retire une ligne. Glisser la souris sur la liste en "
        "prend plusieurs d'un coup (Ctrl+glisser pour ajouter).\n"
        "« Vérifier en ligne (N) » contrôle seulement les lignes choisies.\n"
        "« Vérifier lentement les incertains » les contrôle toutes, les plus chères "
        "d'abord, une toutes les 20 secondes environ. Un prix vérifié reste 6 heures.\n"
        "« Notes à la chaîne » copie une note ; après chaque Ctrl+V dans le jeu, "
        "la suivante est prête et sa case est entourée en blanc sur l'overlay.",
    ),
    (
        "Pour commencer",
        "1. Mettez les Waystones à vendre dans un onglet de stash public.\n"
        "2. Indiquez votre compte dans Paramètres, puis choisissez l'onglet en haut.\n"
        "3. Cliquez « Analyser ». Les prix s'affichent dans la liste.\n"
        "4. Cliquez une ligne pour voir le détail, « Copier la note de prix » pour "
        "la mettre en vente.",
    ),
    (
        "Lire un prix",
        "9c        prix estimé à partir d'annonces proches\n"
        "≈ 9c      approximation\n"
        "≥ 9c      au moins 9c (on ne connaît que le plancher)\n"
        "≤ 9c      au plus 9c (on ne connaît que le plafond)\n"
        "9c ?      à vérifier avant de vendre\n"
        "c = Chaos Orb",
    ),
    (
        "Confiance",
        "Fiable : des vendeurs aux stats très proches sont d'accord.\n"
        "À confirmer : ordre de grandeur correct, à vérifier s'il est élevé.\n"
        "Peu fiable : trop peu d'annonces comparables. Ne vendez pas sans vérifier.",
    ),
    (
        "Ce que fait « Analyser »",
        "L'application lit l'onglet, estime chaque Waystone avec les annonces déjà "
        "collectées, puis vérifie en ligne les plus incertaines. Le site limite le "
        "nombre de recherches : relancez « Vérifier les incertains » un peu plus tard "
        "pour les suivantes. Les prix sont des prix demandés, pas des ventes.",
    ),
    (
        "Colonne Stats",
        "Eff : efficacité des monstres · IIR : rareté des objets · MRar : rareté des "
        "monstres · Pack : taille des groupes · Drop : chance de Waystone.",
    ),
    (
        "Raccourcis",
        "Ctrl+C en jeu : estimer la Waystone survolée (si « Estimer au Ctrl+C en jeu » "
        "est cochée)\nCtrl+Maj+C : copier la note de prix\nDouble-clic : ouvrir sur "
        "trade2 · Entrée : vérifier en ligne",
    ),
)


def first_steps(account: str) -> str:
    """Empty-table instructions, naming the account step only when needed."""
    steps = [
        "Choisissez l'onglet de stash en haut",
        "Cliquez « Analyser »",
    ]
    if not account:
        steps.insert(0, "Indiquez votre compte dans « Paramètres »")
    numbered = "\n".join(f"{i}.  {step}" for i, step in enumerate(steps, 1))
    return f"Pour voir vos prix :\n\n{numbered}\n\nPremière fois ? Bouton « ? Aide »."


def scan_summary(stats: Any) -> str:
    """One plain sentence about what a scan really checked online."""
    if not isinstance(stats, dict):
        return ""
    total = int(stats.get("total") or 0)
    if total <= 0:
        return ""
    verified = int(stats.get("verified") or 0)
    text = (
        f"{verified} vérifiée(s) en ligne · "
        f"{max(0, total - verified)} estimée(s) depuis les annonces déjà collectées"
    )
    uncertain = int(stats.get("uncertain") or 0)
    blocked = str(stats.get("blocked") or "")
    if blocked:
        text += f"\n⚠ Vérification en ligne interrompue : {blocked}"
    if uncertain:
        text += (
            f"\n{uncertain} restent à vérifier : bouton « Vérifier les incertains »"
            + (" un peu plus tard." if blocked else ".")
        )
    return text


def apply(root: Any) -> None:
    """Flat dark style for every ttk widget of the application."""
    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass
    style.configure(
        "Treeview",
        background=SURFACE,
        fieldbackground=SURFACE,
        foreground=TEXT,
        rowheight=28,
        borderwidth=0,
        font=("Segoe UI", 10),
    )
    style.configure(
        "Treeview.Heading",
        background=RAISED,
        foreground=MUTED,
        relief="flat",
        borderwidth=0,
        padding=(6, 7),
        font=("Segoe UI", 9, "bold"),
    )
    style.map(
        "Treeview",
        background=[("selected", SELECT)],
        foreground=[("selected", "#FFFFFF")],
    )
    style.map("Treeview.Heading", background=[("active", HOVER)])
    try:
        style.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        for orient, sticky in (("Vertical", "ns"), ("Horizontal", "we")):
            thumb = (f"{orient}.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})
            trough = (
                f"{orient}.Scrollbar.trough",
                {"sticky": sticky, "children": [thumb]},
            )
            style.layout(f"{orient}.TScrollbar", [trough])
    except tk.TclError:
        pass
    style.configure(
        "TScrollbar",
        troughcolor=SURFACE,
        background=HOVER,
        bordercolor=SURFACE,
        lightcolor=HOVER,
        darkcolor=HOVER,
        gripcount=0,
        width=10,
    )
    style.map("TScrollbar", background=[("active", "#3A4764")])
    style.configure(
        "TCombobox",
        fieldbackground=RAISED,
        background=RAISED,
        foreground=TEXT,
        arrowcolor=MUTED,
        bordercolor=LINE,
        lightcolor=RAISED,
        darkcolor=RAISED,
        padding=5,
    )
    style.map(
        "TCombobox",
        fieldbackground=[("readonly", RAISED)],
        foreground=[("readonly", TEXT)],
        selectbackground=[("readonly", RAISED)],
        selectforeground=[("readonly", TEXT)],
    )
    try:
        root.option_add("*TCombobox*Listbox.background", RAISED)
        root.option_add("*TCombobox*Listbox.foreground", TEXT)
        root.option_add("*TCombobox*Listbox.selectBackground", SELECT)
    except tk.TclError:
        pass


def style_button(button: Any, kind: str = "secondary") -> None:
    """Flat button with hover feedback that never overrides a state change."""
    background, foreground, hover = _KINDS[kind]
    button.configure(
        bg=background,
        fg=foreground,
        activebackground=hover,
        activeforeground=foreground,
        relief=tk.FLAT,
        bd=0,
        highlightthickness=0,
        padx=14,
        pady=7,
        font=("Segoe UI", 10 if kind == "primary" else 9, "bold"),
        cursor="hand2",
    )
    add_hover(button, hover)


def add_hover(button: Any, hover: str = HOVER) -> None:
    before: list[str] = []

    def enter(_event: Any) -> None:
        if str(button.cget("state")) == str(tk.DISABLED):
            return
        before[:] = [str(button.cget("bg"))]
        button.configure(bg=hover)

    def leave(_event: Any) -> None:
        # A click may have recoloured the button meanwhile: keep that colour.
        if before and str(button.cget("bg")).lower() == hover.lower():
            button.configure(bg=before[0])
        before.clear()

    button.bind("<Enter>", enter, add="+")
    button.bind("<Leave>", leave, add="+")


def autohide_scrollbar(scrollbar: Any) -> Any:
    """``xscrollcommand`` that hides the bar while everything fits."""

    def update(first: str, last: str) -> None:
        if float(first) <= 0.0 and float(last) >= 1.0:
            scrollbar.grid_remove()
        else:
            scrollbar.grid()
        scrollbar.set(first, last)

    return update


def dark_title_bar(window: Any) -> None:
    """Match the Windows title bar to the dark window (no-op elsewhere)."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        window.update_idletasks()
        handle = ctypes.windll.user32.GetAncestor(window.winfo_id(), 2)
        enabled = ctypes.c_int(1)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            handle, 20, ctypes.byref(enabled), ctypes.sizeof(enabled)
        )
    except Exception:
        pass
