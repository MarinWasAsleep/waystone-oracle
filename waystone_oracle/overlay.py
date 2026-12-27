"""Windows transparent click-through stash overlay (WS_EX_TRANSPARENT), calibrator, and Ctrl+C toast.

100% ToS-safe: read-only visual overlay, never sends inputs or interacts with PoE 2.
"""

from __future__ import annotations

import ctypes
import sys
import tkinter as tk
import webbrowser
from typing import Any, Callable

from waystone_oracle.models import PriceEstimate, PriceTier

IS_WINDOWS = sys.platform == "win32"

GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x00000020
WS_EX_LAYERED = 0x00080000
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000

TRANSPARENT_KEY = "#010203"


def _get_win32_hwnd(widget: tk.Misc) -> int:
    widget.update_idletasks()
    # For overrideredirect Toplevel in Tk on Windows, winfo_id() is the top-level HWND;
    # GetParent fallback handles decorated windows cleanly.
    hwnd = int(widget.winfo_id())
    if IS_WINDOWS:
        parent = ctypes.windll.user32.GetParent(hwnd)
        if parent:
            return int(parent)
    return hwnd


def apply_click_through(window: tk.Toplevel) -> None:
    """Make a Tk Toplevel window transparent to mouse events (WS_EX_TRANSPARENT)."""
    if not IS_WINDOWS:
        return
    try:
        hwnd = _get_win32_hwnd(window)
        user32 = ctypes.windll.user32
        ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        new_style = ex_style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, new_style)
        # SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED
        user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0002 | 0x0001 | 0x0010 | 0x0020)
    except Exception:
        pass


def apply_no_activate(window: tk.Toplevel) -> None:
    """Prevent a floating toast from stealing focus from Path of Exile 2."""
    if not IS_WINDOWS:
        return
    try:
        hwnd = _get_win32_hwnd(window)
        user32 = ctypes.windll.user32
        ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex_style | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE)
    except Exception:
        pass


class StashOverlayWindow:
    """Click-through transparent grid overlay aligned over the PoE 2 stash tab."""

    def __init__(self, root: tk.Tk, stash_cfg: dict[str, Any]) -> None:
        self.root = root
        self.stash_cfg = dict(stash_cfg)
        self.estimates: list[PriceEstimate] = []
        self.visible = False
        self.win: tk.Toplevel | None = None
        self.canvas: tk.Canvas | None = None

    def _ensure_window(self) -> None:
        if self.win is not None and self.win.winfo_exists():
            return
        win = tk.Toplevel(self.root)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        if IS_WINDOWS:
            win.attributes("-transparentcolor", TRANSPARENT_KEY)
        win.configure(bg=TRANSPARENT_KEY)

        canvas = tk.Canvas(
            win,
            bg=TRANSPARENT_KEY,
            highlightthickness=0,
            bd=0,
        )
        canvas.pack(fill=tk.BOTH, expand=True)

        self.win = win
        self.canvas = canvas
        self._apply_geometry()
        apply_click_through(win)

    def _apply_geometry(self) -> None:
        if self.win is None or not self.win.winfo_exists():
            return
        x = int(self.stash_cfg.get("x", 16))
        y = int(self.stash_cfg.get("y", 160))
        w = max(120, int(self.stash_cfg.get("width", 632)))
        h = max(120, int(self.stash_cfg.get("height", 632)))
        self.win.geometry(f"{w}x{h}+{x}+{y}")

    def update_config(self, stash_cfg: dict[str, Any]) -> None:
        self.stash_cfg = dict(stash_cfg)
        if self.win is not None and self.win.winfo_exists():
            self._apply_geometry()
            if self.visible:
                self.redraw()

    def set_estimates(self, estimates: list[PriceEstimate]) -> None:
        self.estimates = list(estimates)
        if self.visible:
            self.redraw()

    def show(self) -> None:
        self._ensure_window()
        self.visible = True
        if self.win is not None:
            self.win.deiconify()
            self._apply_geometry()
            apply_click_through(self.win)
            self.redraw()

    def hide(self) -> None:
        self.visible = False
        if self.win is not None and self.win.winfo_exists():
            self.win.withdraw()

    def toggle(self) -> bool:
        if self.visible:
            self.hide()
        else:
            self.show()
        return self.visible

    def redraw(self) -> None:
        if self.canvas is None or self.win is None or not self.win.winfo_exists():
            return
        self.canvas.delete("all")

        grid_type = str(self.stash_cfg.get("grid_type", "24x24"))
        cells = 24 if grid_type == "24x24" else 12
        w = max(120, int(self.stash_cfg.get("width", 632)))
        h = max(120, int(self.stash_cfg.get("height", 632)))
        cell_w = w / float(cells)
        cell_h = h / float(cells)

        # Subtle outer boundary so the user sees calibration alignment
        self.canvas.create_rectangle(1, 1, w - 2, h - 2, outline="#38BDF8", width=1, dash=(4, 4))

        for est in self.estimates:
            gx = est.item.x
            gy = est.item.y
            if gx is None or gy is None or gx < 0 or gy < 0 or gx >= cells or gy >= cells:
                continue

            x0 = gx * cell_w + 1
            y0 = gy * cell_h + 1
            x1 = (gx + 1) * cell_w - 1
            y1 = (gy + 1) * cell_h - 1

            color = est.price_tier.color_hex
            border_w = 3 if est.price_tier == PriceTier.GOLD else 2
            self.canvas.create_rectangle(x0, y0, x1, y1, outline=color, width=border_w)

            # Write price directly on Gold (20c+) cells
            if est.price_tier == PriceTier.GOLD:
                price_txt = est.display_price()
                cx = (x0 + x1) / 2.0
                cy = (y0 + y1) / 2.0
                font_sz = 7 if cells == 24 else 9
                self.canvas.create_rectangle(
                    x0 + 1,
                    cy - 7,
                    x1 - 1,
                    cy + 7,
                    fill="#111827",
                    outline=color,
                    width=1,
                )
                self.canvas.create_text(
                    cx,
                    cy,
                    text=price_txt,
                    fill="#FDE68A",
                    font=("Segoe UI", font_sz, "bold"),
                )

            # Visual [!] badge on bricked maps
            if est.item.has_major_brick:
                bx0 = max(x0 + 1, x1 - 11)
                by0 = y0 + 1
                self.canvas.create_rectangle(bx0, by0, x1 - 1, by0 + 11, fill="#DC2626", outline="#FCA5A5", width=1)
                self.canvas.create_text(
                    (bx0 + x1 - 1) / 2.0,
                    by0 + 5.5,
                    text="!",
                    fill="#FFFFFF",
                    font=("Segoe UI", 7, "bold"),
                )

            # Visual [?] badge on unverified non-Gold cells (Gold already shows "?" in price text)
            if est.unverified and est.price_tier != PriceTier.GOLD:
                qx0 = max(x0 + 1, x1 - 11)
                qy0 = max(y0 + 1, y1 - 11)
                self.canvas.create_rectangle(qx0, qy0, x1 - 1, y1 - 1, fill="#1E293B", outline="#FBBF24", width=1)
                self.canvas.create_text(
                    (qx0 + x1 - 1) / 2.0,
                    (qy0 + y1 - 1) / 2.0,
                    text="?",
                    fill="#FBBF24",
                    font=("Segoe UI", 7, "bold"),
                )

        apply_click_through(self.win)

    def destroy(self) -> None:
        if self.win is not None and self.win.winfo_exists():
            self.win.destroy()
        self.win = None
        self.canvas = None


class CalibrationWindow:
    """Interactive draggable/resizable grid calibrator (12x12 or 24x24) over the PoE 2 stash."""

    def __init__(
        self,
        root: tk.Tk,
        stash_cfg: dict[str, Any],
        on_save: Callable[[dict[str, Any]], None],
    ) -> None:
        self.on_save = on_save
        self.grid_type = str(stash_cfg.get("grid_type", "24x24"))

        self.win = tk.Toplevel(root)
        self.win.title("Calibration du Stash — Placez sur la grille puis validez")
        self.win.attributes("-topmost", True)
        self.win.attributes("-alpha", 0.58)
        self.win.configure(bg="#0F172A")

        x = int(stash_cfg.get("x", 16))
        y = int(stash_cfg.get("y", 160))
        w = max(200, int(stash_cfg.get("width", 632)))
        h = max(200, int(stash_cfg.get("height", 632)))
        self.win.geometry(f"{w}x{h}+{x}+{y}")

        self.canvas = tk.Canvas(self.win, bg="#0F172A", highlightthickness=2, highlightbackground="#F59E0B")
        self.canvas.pack(fill=tk.BOTH, expand=True)

        bar = tk.Frame(self.win, bg="#1E293B", pady=4)
        bar.place(relx=0.5, rely=0.5, anchor=tk.CENTER)

        tk.Label(
            bar,
            text=f"Grille {self.grid_type}\nAlignez les bords sur l'intérieur du stash",
            bg="#1E293B",
            fg="#F8FAFC",
            font=("Segoe UI", 9, "bold"),
            padx=10,
            pady=4,
        ).pack()

        btns = tk.Frame(bar, bg="#1E293B")
        btns.pack(pady=(2, 6))
        tk.Button(
            btns,
            text="Enregistrer",
            bg="#22C55E",
            fg="#052E16",
            font=("Segoe UI", 9, "bold"),
            relief=tk.FLAT,
            padx=10,
            command=self._save,
        ).pack(side=tk.LEFT, padx=4)
        tk.Button(
            btns,
            text="Annuler",
            bg="#475569",
            fg="#FFFFFF",
            font=("Segoe UI", 9),
            relief=tk.FLAT,
            padx=10,
            command=self.win.destroy,
        ).pack(side=tk.LEFT, padx=4)

        self.canvas.bind("<Configure>", lambda _e: self._draw_grid())
        self._draw_grid()

    def _draw_grid(self) -> None:
        self.canvas.delete("all")
        w = self.canvas.winfo_width()
        h = self.canvas.winfo_height()
        if w < 20 or h < 20:
            return
        cells = 24 if self.grid_type == "24x24" else 12
        for i in range(1, cells):
            gx = i * w / float(cells)
            gy = i * h / float(cells)
            self.canvas.create_line(gx, 0, gx, h, fill="#38BDF8", width=1)
            self.canvas.create_line(0, gy, w, gy, fill="#38BDF8", width=1)

    def _save(self) -> None:
        self.win.update_idletasks()
        cfg = {
            "grid_type": self.grid_type,
            "x": self.canvas.winfo_rootx(),
            "y": self.canvas.winfo_rooty(),
            "width": self.canvas.winfo_width(),
            "height": self.canvas.winfo_height(),
        }
        self.on_save(cfg)
        self.win.destroy()


class ClipboardToastWindow:
    """Discreet floating toast shown when a Waystone is copied via Ctrl+C."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.win: tk.Toplevel | None = None
        self._after_id: str | None = None

    def show_estimate(self, est: PriceEstimate, duration_ms: int = 9000) -> None:
        if self.win is not None and self.win.winfo_exists():
            if self._after_id:
                try:
                    self.win.after_cancel(self._after_id)
                except Exception:
                    pass
            self.win.destroy()

        win = tk.Toplevel(self.root)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.configure(bg="#111827")
        self.win = win

        color = est.price_tier.color_hex
        outer = tk.Frame(win, bg="#111827", highlightbackground=color, highlightthickness=2, padx=10, pady=8)
        outer.pack(fill=tk.BOTH, expand=True)

        # Top header row
        top = tk.Frame(outer, bg="#111827")
        top.pack(fill=tk.X)

        badge_text = f" {est.price_tier.label}  •  {est.display_price()} "
        tk.Label(
            top,
            text=badge_text,
            bg=color,
            fg="#090D16",
            font=("Segoe UI", 10, "bold"),
            padx=6,
            pady=2,
        ).pack(side=tk.LEFT)

        if est.item.has_major_brick:
            tk.Label(
                top,
                text=" [BRICK] ",
                bg="#DC2626",
                fg="#FFFFFF",
                font=("Segoe UI", 9, "bold"),
                padx=4,
                pady=2,
            ).pack(side=tk.LEFT, padx=(6, 0))

        tk.Button(
            top,
            text="✕",
            bg="#1F2937",
            fg="#CBD5E1",
            relief=tk.FLAT,
            font=("Segoe UI", 8, "bold"),
            command=self.hide,
        ).pack(side=tk.RIGHT)

        # Item title & stats
        rev_str = f"Revives: {est.item.revives}" if est.item.revives is not None else "Revives: ?"
        corr_str = "Corrupted" if est.item.corrupted else "Non-corrupted"
        tk.Label(
            outer,
            text=f"T{est.item.tier} • {corr_str} • {rev_str}",
            bg="#111827",
            fg="#E2E8F0",
            font=("Segoe UI", 9, "bold"),
            anchor="w",
        ).pack(fill=tk.X, pady=(6, 1))

        tk.Label(
            outer,
            text=est.item.stats.short_summary(),
            bg="#111827",
            fg="#94A3B8",
            font=("Segoe UI", 9),
            anchor="w",
            wraplength=340,
            justify=tk.LEFT,
        ).pack(fill=tk.X)

        unit = "d" if est.currency == "divine" else "c"
        qs = f"{est.quick_sell:.1f}{unit}" if est.quick_sell is not None else "—"
        mp = f"{est.market_price:.1f}{unit}" if est.market_price is not None else "—"
        cache_tag = " (cache)" if est.from_cache else ""
        tk.Label(
            outer,
            text=f"Vente rapide (#3): {qs}  |  Marché (#3–#8): {mp}  |  Vendeurs: {est.distinct_sellers}{cache_tag}",
            bg="#111827",
            fg="#F8FAFC",
            font=("Segoe UI", 9),
            anchor="w",
        ).pack(fill=tk.X, pady=(4, 2))

        tk.Label(
            outer,
            text=est.reason,
            bg="#111827",
            fg="#94A3B8",
            font=("Segoe UI", 8),
            anchor="w",
        ).pack(fill=tk.X)

        # Show compact comparables when Gold (20c+)
        if est.price_tier == PriceTier.GOLD and est.comparables:
            comp_frame = tk.Frame(outer, bg="#0B1220", padx=6, pady=4)
            comp_frame.pack(fill=tk.X, pady=(6, 2))
            tk.Label(
                comp_frame,
                text="Comparables Instant Buyout :",
                bg="#0B1220",
                fg="#FCD34D",
                font=("Segoe UI", 8, "bold"),
                anchor="w",
            ).pack(fill=tk.X)
            for comp in est.comparables[:5]:
                c_unit = "d" if comp.price_currency == "divine" else "c"
                b_tag = " [!]" if comp.has_major_brick else ""
                line = f"• {comp.price_amount:g}{c_unit} — {comp.stats.short_summary()}{b_tag}"
                tk.Label(
                    comp_frame,
                    text=line,
                    bg="#0B1220",
                    fg="#CBD5E1",
                    font=("Consolas", 8),
                    anchor="w",
                ).pack(fill=tk.X)

        if est.trade_url:
            link = tk.Label(
                outer,
                text="Ouvrir la recherche sur trade2 ↗",
                bg="#111827",
                fg="#38BDF8",
                cursor="hand2",
                font=("Segoe UI", 9, "underline"),
                anchor="w",
            )
            link.pack(fill=tk.X, pady=(4, 0))
            link.bind("<Button-1>", lambda _e, u=est.trade_url: webbrowser.open(u))

        win.update_idletasks()
        sw = win.winfo_screenwidth()
        sh = win.winfo_screenheight()
        ww = win.winfo_reqwidth()
        wh = win.winfo_reqheight()
        win.geometry(f"+{max(10, sw - ww - 24)}+{max(10, sh - wh - 64)}")
        apply_no_activate(win)

        self._after_id = win.after(duration_ms, self.hide)

    def hide(self) -> None:
        if self.win is not None and self.win.winfo_exists():
            self.win.destroy()
        self.win = None
        self._after_id = None
