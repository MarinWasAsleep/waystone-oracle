"""Main desktop control panel, comparables inspector, idle anchor warmer, and Ctrl+C listener."""

from __future__ import annotations

import datetime
import os
import queue
import threading
import tkinter as tk
from tkinter import messagebox, ttk
import webbrowser
from pathlib import Path
from typing import Any

from waystone_oracle.config import (
    is_windows_startup_enabled,
    load_config,
    save_config,
    set_windows_startup,
)
from waystone_oracle.market_store import MarketStore
from waystone_oracle.models import PriceEstimate, PriceTier
from waystone_oracle.overlay import CalibrationWindow, ClipboardToastWindow, StashOverlayWindow
from waystone_oracle.parser import is_waystone_clipboard_text, parse_waystone_clipboard
from waystone_oracle.pricing import WaystonePricer
from waystone_oracle.rate_limiter import TradeRateLimiter
from waystone_oracle.trade_client import Trade2ApiError, Trade2Client


def _format_age(indexed_iso: str) -> str:
    if not indexed_iso:
        return "—"
    try:
        dt = datetime.datetime.fromisoformat(indexed_iso.replace("Z", "+00:00"))
        now = datetime.datetime.now(datetime.timezone.utc)
        delta = max(0, int((now - dt).total_seconds()))
        if delta < 60:
            return f"{delta}s"
        if delta < 3600:
            return f"{delta // 60}m"
        if delta < 86400:
            return f"{delta // 3600}h"
        return f"{delta // 86400}j"
    except ValueError:
        return indexed_iso[:10]


class WaystoneOracleApp:
    def __init__(self, app_dir: Path, start_minimized: bool = False) -> None:
        self.app_dir = app_dir
        self.config_path = app_dir / "config.json"
        self.cache_dir = app_dir / "cache"
        self.config = load_config(self.config_path)

        # Sync startup checkbox with actual Windows Registry state
        self.config["start_with_windows"] = is_windows_startup_enabled()

        self.ui_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.rate_limiter = TradeRateLimiter(
            on_wait=self._on_rate_wait,
            state_path=self.cache_dir / "rate_limit_state.json",
        )
        self.trade_client = Trade2Client(self.config, self.cache_dir, rate_limiter=self.rate_limiter)
        self.market_store = MarketStore(self.cache_dir / "market.db")
        self.pricer = WaystonePricer(self.config, self.trade_client, self.market_store)

        self.estimates: list[PriceEstimate] = []
        self.scanned_items: list[Any] = []
        self.selected_estimate: PriceEstimate | None = None
        self._busy = False
        self._warmer_busy = False
        self._closing = False
        self._last_clipboard_text = ""

        self.root = tk.Tk()
        self.root.title("WaystoneOracle V2 — Table Locale & Bornes Monotones (PoE 2 v1.0)")
        self.root.geometry("1160x700")
        self.root.minsize(980, 600)
        self.root.configure(bg="#0F172A")

        self.overlay = StashOverlayWindow(self.root, self.config.get("stash", {}))
        self.toast = ClipboardToastWindow(self.root)
        self._cal_window: CalibrationWindow | None = None

        self._build_ui()
        self._refresh_table_stats()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        if start_minimized:
            self.root.iconify()

        self._queue_after_id = self.root.after(100, self._drain_ui_queue)
        self._clip_after_id = self.root.after(350, self._poll_clipboard)
        # First idle anchor check 15s after boot, then every `warmer_interval_seconds` (default 300s)
        self._warmer_after_id = self.root.after(15000, self._tick_anchor_warmer)

    def _on_rate_wait(self, seconds: float, policy: str) -> None:
        self.ui_queue.put(("status", f"Pause rate-limit ({policy}) : {seconds:.1f}s pour protéger votre IP..."))

    def _build_ui(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure(
            "Treeview",
            background="#111827",
            foreground="#F8FAFC",
            fieldbackground="#111827",
            rowheight=24,
            font=("Segoe UI", 9),
        )
        style.configure(
            "Treeview.Heading",
            background="#1E293B",
            foreground="#E2E8F0",
            font=("Segoe UI", 9, "bold"),
        )
        style.map("Treeview", background=[("selected", "#1D4ED8")])

        # --- Configuration Bar ---
        cfg_frame = tk.Frame(self.root, bg="#1E293B", padx=12, pady=10)
        cfg_frame.pack(fill=tk.X)

        self.var_account = tk.StringVar(value=str(self.config.get("account_name", "")))
        self.var_tab = tk.StringVar(value=str(self.config.get("temp_tab_name", "~price 1 mirror")))
        self.var_league = tk.StringVar(value=str(self.config.get("league", "auto")))
        self.var_grid = tk.StringVar(value=str(self.config.get("stash", {}).get("grid_type", "24x24")))
        self.var_div_ratio = tk.StringVar(value=str(self.config.get("divine_to_chaos_ratio", 120.0)))
        self.var_clipboard = tk.BooleanVar(value=bool(self.config.get("clipboard_watcher_enabled", True)))
        self.var_startup = tk.BooleanVar(value=bool(self.config.get("start_with_windows", False)))
        self.var_warmer = tk.BooleanVar(value=bool(self.config.get("background_anchor_warmer_enabled", True)))

        def add_field(parent: tk.Frame, label: str, var: tk.StringVar, width: int) -> None:
            tk.Label(parent, text=label, bg="#1E293B", fg="#CBD5E1", font=("Segoe UI", 9)).pack(side=tk.LEFT, padx=(6, 3))
            tk.Entry(
                parent,
                textvariable=var,
                width=width,
                bg="#0F172A",
                fg="#F8FAFC",
                insertbackground="#F8FAFC",
                relief=tk.FLAT,
                font=("Segoe UI", 9),
            ).pack(side=tk.LEFT, padx=(0, 6))

        add_field(cfg_frame, "Compte PoE 2 :", self.var_account, 16)
        add_field(cfg_frame, "Onglet temp :", self.var_tab, 16)
        add_field(cfg_frame, "Ligue :", self.var_league, 12)
        add_field(cfg_frame, "1 Div ≈ (c) :", self.var_div_ratio, 6)

        tk.Label(cfg_frame, text="Grille :", bg="#1E293B", fg="#CBD5E1", font=("Segoe UI", 9)).pack(side=tk.LEFT, padx=(6, 3))
        grid_cb = ttk.Combobox(cfg_frame, textvariable=self.var_grid, values=["12x12", "24x24"], width=6, state="readonly")
        grid_cb.pack(side=tk.LEFT, padx=(0, 8))

        tk.Button(
            cfg_frame,
            text="Enregistrer config",
            bg="#334155",
            fg="#F8FAFC",
            relief=tk.FLAT,
            padx=10,
            pady=3,
            font=("Segoe UI", 9),
            cursor="hand2",
            command=self._save_ui_config,
        ).pack(side=tk.RIGHT)

        # --- Action Bar ---
        act_frame = tk.Frame(self.root, bg="#0F172A", padx=12, pady=8)
        act_frame.pack(fill=tk.X)

        self.btn_scan = tk.Button(
            act_frame,
            text="Analyser l'onglet",
            bg="#F59E0B",
            fg="#111827",
            relief=tk.FLAT,
            padx=16,
            pady=6,
            font=("Segoe UI", 10, "bold"),
            cursor="hand2",
            command=self._start_tab_scan,
        )
        self.btn_scan.pack(side=tk.LEFT, padx=(0, 8))

        self.btn_overlay = tk.Button(
            act_frame,
            text="Afficher l'overlay",
            bg="#2563EB",
            fg="#FFFFFF",
            relief=tk.FLAT,
            padx=12,
            pady=6,
            font=("Segoe UI", 9, "bold"),
            cursor="hand2",
            command=self._toggle_overlay,
        )
        self.btn_overlay.pack(side=tk.LEFT, padx=(0, 8))

        tk.Button(
            act_frame,
            text="Calibrer le stash",
            bg="#334155",
            fg="#F8FAFC",
            relief=tk.FLAT,
            padx=12,
            pady=6,
            font=("Segoe UI", 9),
            cursor="hand2",
            command=self._open_calibration,
        ).pack(side=tk.LEFT, padx=(0, 8))

        tk.Button(
            act_frame,
            text="Vider table locale",
            bg="#334155",
            fg="#CBD5E1",
            relief=tk.FLAT,
            padx=10,
            pady=6,
            font=("Segoe UI", 9),
            cursor="hand2",
            command=self._clear_cache,
        ).pack(side=tk.LEFT, padx=(0, 10))

        # --- Options Row (Ctrl+C, Warmup, Windows Startup) ---
        opt_frame = tk.Frame(self.root, bg="#0F172A", padx=12, pady=2)
        opt_frame.pack(fill=tk.X)

        tk.Checkbutton(
            opt_frame,
            text="Écoute Ctrl+C (Toast)",
            variable=self.var_clipboard,
            bg="#0F172A",
            fg="#E2E8F0",
            selectcolor="#1E293B",
            activebackground="#0F172A",
            activeforeground="#F8FAFC",
            font=("Segoe UI", 9),
            command=self._save_ui_config,
        ).pack(side=tk.LEFT, padx=(0, 14))

        tk.Checkbutton(
            opt_frame,
            text="Préchauffer les 7 ancres (1 ancre / 5 min si > 1h)",
            variable=self.var_warmer,
            bg="#0F172A",
            fg="#E2E8F0",
            selectcolor="#1E293B",
            activebackground="#0F172A",
            activeforeground="#F8FAFC",
            font=("Segoe UI", 9),
            command=self._save_ui_config,
        ).pack(side=tk.LEFT, padx=(0, 14))

        tk.Checkbutton(
            opt_frame,
            text="Lancer au démarrage de Windows (réduit)",
            variable=self.var_startup,
            bg="#0F172A",
            fg="#38BDF8",
            selectcolor="#1E293B",
            activebackground="#0F172A",
            activeforeground="#7DD3FC",
            font=("Segoe UI", 9, "bold"),
            command=self._on_toggle_startup,
        ).pack(side=tk.LEFT)

        # --- Tier & Table Summary Strip ---
        sum_frame = tk.Frame(self.root, bg="#111827", padx=12, pady=6)
        sum_frame.pack(fill=tk.X, padx=12, pady=(6, 0))

        self.lbl_gold = tk.Label(sum_frame, text="Or (20c+) : 0", bg="#111827", fg="#F59E0B", font=("Segoe UI", 9, "bold"))
        self.lbl_gold.pack(side=tk.LEFT, padx=(0, 14))
        self.lbl_green = tk.Label(sum_frame, text="Vert (10–20c) : 0", bg="#111827", fg="#22C55E", font=("Segoe UI", 9, "bold"))
        self.lbl_green.pack(side=tk.LEFT, padx=(0, 14))
        self.lbl_blue = tk.Label(sum_frame, text="Bleu (1–10c) : 0", bg="#111827", fg="#3B82F6", font=("Segoe UI", 9, "bold"))
        self.lbl_blue.pack(side=tk.LEFT, padx=(0, 14))
        self.lbl_gray = tk.Label(sum_frame, text="Gris (< 1c) : 0", bg="#111827", fg="#94A3B8", font=("Segoe UI", 9, "bold"))
        self.lbl_gray.pack(side=tk.LEFT, padx=(0, 14))
        self.lbl_bricks = tk.Label(sum_frame, text="Bricks : 0", bg="#111827", fg="#F87171", font=("Segoe UI", 9, "bold"))
        self.lbl_bricks.pack(side=tk.LEFT, padx=(0, 14))
        self.lbl_unverified = tk.Label(sum_frame, text="Incertains (?) : 0", bg="#111827", fg="#FDE68A", font=("Segoe UI", 9, "bold"))
        self.lbl_unverified.pack(side=tk.LEFT)

        self.lbl_db_stats = tk.Label(
            sum_frame,
            text="Table locale : 0 quotes · 0 listings",
            bg="#111827",
            fg="#38BDF8",
            font=("Segoe UI", 9),
        )
        self.lbl_db_stats.pack(side=tk.RIGHT)

        # --- Split Main Area (Left: Waystones list, Right: Comparables Panel) ---
        paned = tk.PanedWindow(self.root, orient=tk.HORIZONTAL, bg="#0F172A", sashwidth=6, sashrelief=tk.FLAT)
        paned.pack(fill=tk.BOTH, expand=True, padx=12, pady=10)

        left_frame = tk.Frame(paned, bg="#111827")
        paned.add(left_frame, minsize=540)

        cols = ("tier_badge", "pos", "ws_tier", "price", "bounds", "brick", "stats")
        self.tree = ttk.Treeview(left_frame, columns=cols, show="headings", selectmode="browse")
        self.tree.heading("tier_badge", text="Tranche")
        self.tree.heading("pos", text="(x, y)")
        self.tree.heading("ws_tier", text="Tier")
        self.tree.heading("price", text="Prix")
        self.tree.heading("bounds", text="[L – U]")
        self.tree.heading("brick", text="Brick")
        self.tree.heading("stats", text="Stats d'en-tête")

        self.tree.column("tier_badge", width=72, anchor=tk.CENTER)
        self.tree.column("pos", width=52, anchor=tk.CENTER)
        self.tree.column("ws_tier", width=42, anchor=tk.CENTER)
        self.tree.column("price", width=62, anchor=tk.CENTER)
        self.tree.column("bounds", width=78, anchor=tk.CENTER)
        self.tree.column("brick", width=58, anchor=tk.CENTER)
        self.tree.column("stats", width=230, anchor=tk.W)

        self.tree.tag_configure("GOLD", foreground="#FBBF24")
        self.tree.tag_configure("GREEN", foreground="#4ADE80")
        self.tree.tag_configure("BLUE", foreground="#60A5FA")
        self.tree.tag_configure("GRAY", foreground="#9CA3AF")

        ysb = ttk.Scrollbar(left_frame, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=ysb.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        ysb.pack(side=tk.RIGHT, fill=tk.Y)
        self.tree.bind("<<TreeviewSelect>>", self._on_select_row)

        # --- Right: Side Comparables Panel ---
        right_frame = tk.Frame(paned, bg="#111827", padx=10, pady=10)
        paned.add(right_frame, minsize=400)

        self.lbl_detail_title = tk.Label(
            right_frame,
            text="Sélectionnez une Waystone ou faites Ctrl+C en jeu",
            bg="#111827",
            fg="#F8FAFC",
            font=("Segoe UI", 10, "bold"),
            anchor="w",
        )
        self.lbl_detail_title.pack(fill=tk.X)

        self.lbl_detail_meta = tk.Label(
            right_frame,
            text="",
            bg="#111827",
            fg="#94A3B8",
            font=("Segoe UI", 9),
            anchor="w",
            justify=tk.LEFT,
            wraplength=440,
        )
        self.lbl_detail_meta.pack(fill=tk.X, pady=(4, 6))

        detail_btns = tk.Frame(right_frame, bg="#111827")
        detail_btns.pack(fill=tk.X, pady=(0, 8))

        self.btn_verify_live = tk.Button(
            detail_btns,
            text="Vérifier cette map en live",
            bg="#22C55E",
            fg="#052E16",
            relief=tk.FLAT,
            padx=10,
            pady=4,
            font=("Segoe UI", 9, "bold"),
            cursor="hand2",
            state=tk.DISABLED,
            command=self._verify_selected_live,
        )
        self.btn_verify_live.pack(side=tk.LEFT, padx=(0, 8))

        self.btn_open_trade = tk.Button(
            detail_btns,
            text="Ouvrir sur trade2 ↗",
            bg="#0284C7",
            fg="#FFFFFF",
            relief=tk.FLAT,
            padx=10,
            pady=4,
            font=("Segoe UI", 9, "bold"),
            cursor="hand2",
            state=tk.DISABLED,
            command=self._open_selected_trade_url,
        )
        self.btn_open_trade.pack(side=tk.LEFT)

        tk.Label(
            right_frame,
            text="Offres dominantes en base locale (Instant Buyout, vendeurs distincts)",
            bg="#111827",
            fg="#CBD5E1",
            font=("Segoe UI", 9, "bold"),
            anchor="w",
        ).pack(fill=tk.X, pady=(0, 4))

        c_cols = ("price", "age", "eff", "iir", "mrar", "pack", "drop", "rev")
        self.comp_tree = ttk.Treeview(right_frame, columns=c_cols, show="headings", height=10)
        for cid, heading, width in (
            ("price", "Prix", 60),
            ("age", "Âge", 46),
            ("eff", "Eff%", 48),
            ("iir", "IIR%", 48),
            ("mrar", "MRar%", 54),
            ("pack", "Pack%", 52),
            ("drop", "Drop%", 54),
            ("rev", "Rev", 36),
        ):
            self.comp_tree.heading(cid, text=heading)
            self.comp_tree.column(cid, width=width, anchor=tk.CENTER)
        self.comp_tree.pack(fill=tk.BOTH, expand=True)

        # --- Bottom Status Bar ---
        self.var_status = tk.StringVar(
            value="Prêt (V2 : table locale SQLite + bornes [L, U] • max 6 requêtes auto / scan)"
        )
        status_bar = tk.Label(
            self.root,
            textvariable=self.var_status,
            bg="#1E293B",
            fg="#CBD5E1",
            font=("Segoe UI", 9),
            anchor="w",
            padx=12,
            pady=5,
        )
        status_bar.pack(fill=tk.X)

    def _refresh_table_stats(self) -> None:
        try:
            lg = self.pricer._current_league()
            q_cnt, l_cnt = self.market_store.get_stats_counts(
                lg,
                self.pricer.quote_ttl_sec,
                self.pricer.listing_ttl_sec,
            )
            self.lbl_db_stats.configure(text=f"Table locale : {q_cnt} quotes · {l_cnt} listings")
        except Exception:
            pass

    def _on_toggle_startup(self) -> None:
        enabled = bool(self.var_startup.get())
        ok, msg = set_windows_startup(enabled, self.app_dir)
        if not ok:
            self.var_startup.set(is_windows_startup_enabled())
            messagebox.showerror("Démarrage Windows", msg)
            return
        self.config["start_with_windows"] = enabled
        save_config(self.config_path, self.config)
        self.var_status.set(msg)

    def _save_ui_config(self) -> None:
        self.config["account_name"] = self.var_account.get().strip()
        self.config["temp_tab_name"] = self.var_tab.get().strip()
        self.config["league"] = self.var_league.get().strip() or "auto"
        self.config["clipboard_watcher_enabled"] = bool(self.var_clipboard.get())
        self.config["background_anchor_warmer_enabled"] = bool(self.var_warmer.get())
        try:
            self.config["divine_to_chaos_ratio"] = max(1.0, float(self.var_div_ratio.get().strip()))
        except ValueError:
            self.config["divine_to_chaos_ratio"] = 120.0
        self.config.setdefault("stash", {})["grid_type"] = self.var_grid.get()

        save_config(self.config_path, self.config)
        self.overlay.update_config(self.config["stash"])
        self.trade_client.metadata = None
        self.var_status.set("Configuration enregistrée dans config.json.")

    def _clear_cache(self) -> None:
        self.pricer.clear_cache()
        self._refresh_table_stats()
        self.var_status.set("Table locale SQLite (quotes + listings) vidée.")

    def _toggle_overlay(self) -> None:
        visible = self.overlay.toggle()
        self.btn_overlay.configure(text="Masquer l'overlay" if visible else "Afficher l'overlay")

    def _open_calibration(self) -> None:
        self._save_ui_config()
        was_visible = self.overlay.visible
        if was_visible:
            self.overlay.hide()

        def on_saved(new_stash: dict[str, Any]) -> None:
            self.config["stash"] = new_stash
            save_config(self.config_path, self.config)
            self.overlay.update_config(new_stash)
            if was_visible:
                self.overlay.show()
            self.var_status.set(
                f"Stash calibré ({new_stash['grid_type']} : "
                f"x={new_stash['x']}, y={new_stash['y']}, {new_stash['width']}x{new_stash['height']})."
            )

        self._cal_window = CalibrationWindow(self.root, self.config.get("stash", {}), on_save=on_saved)

    def _tick_anchor_warmer(self) -> None:
        if self._closing:
            return
        interval_ms = max(60, int(self.config.get("warmer_interval_seconds", 300))) * 1000

        if self.var_warmer.get() and not self._busy and not self._warmer_busy:
            self._warmer_busy = True

            def worker() -> None:
                try:
                    did, msg = self.pricer.warm_one_stale_anchor()
                    if did:
                        self.ui_queue.put(("warmer_done", msg))
                except Exception as exc:
                    self.ui_queue.put(("status", f"Veille ancres en pause : {exc}"))
                finally:
                    self._warmer_busy = False

            threading.Thread(target=worker, daemon=True, name="AnchorWarmerWorker").start()

        if not self._closing:
            self._warmer_after_id = self.root.after(interval_ms, self._tick_anchor_warmer)

    def _start_tab_scan(self) -> None:
        if self._busy:
            return
        self._save_ui_config()
        account = self.config.get("account_name", "").strip()
        tab = self.config.get("temp_tab_name", "").strip()
        if not account:
            messagebox.showwarning(
                "Nom de compte requis",
                "Indiquez votre nom de compte PoE 2 (ex. MonCompte#1234) avant d'analyser l'onglet.",
            )
            return
        if not tab:
            messagebox.showwarning(
                "Nom d'onglet temporaire requis",
                "Indiquez le nom exact de l'onglet public temporaire dans PoE 2 (ex. ~price 1 mirror).",
            )
            return

        self._busy = True
        self.btn_scan.configure(state=tk.DISABLED, text="Analyse en cours...")
        self.var_status.set("Lecture de votre onglet sur pathofexile.com/api/trade2...")

        def worker() -> None:
            try:
                items, detected_tabs = self.trade_client.fetch_stash_waystones(
                    account_name=account,
                    temp_tab_name=tab,
                    on_progress=lambda msg: self.ui_queue.put(("status", msg)),
                )
                self.scanned_items = items
                if not items:
                    self.ui_queue.put(("scan_done", []))
                    extra = (
                        f" Onglets détectés : {', '.join(detected_tabs)}"
                        if detected_tabs
                        else " (aucun onglet public avec Waystones corrompues détecté)."
                    )
                    self.ui_queue.put(("status", f"0 Waystone dans « {tab} ».{extra}"))
                    return

                estimates = self.pricer.price_batch(
                    items,
                    on_progress=lambda msg: self.ui_queue.put(("status", msg)),
                    on_update=lambda ests: self.ui_queue.put(("scan_update", ests)),
                    stop_on_api_error=True,
                )
                unv = sum(1 for e in estimates if e.unverified)
                self.ui_queue.put(("scan_done", estimates))
                self.ui_queue.put(
                    (
                        "status",
                        f"Analyse terminée : {len(estimates)} Waystones classées ({unv} incertaines « ? »).",
                    )
                )
            except Trade2ApiError as exc:
                self.ui_queue.put(("error", str(exc)))
            except Exception as exc:
                self.ui_queue.put(("error", f"Erreur inattendue : {exc}"))
            finally:
                self.ui_queue.put(("idle", None))

        threading.Thread(target=worker, daemon=True, name="StashScanWorker").start()

    def _verify_selected_live(self) -> None:
        if self._busy or self.selected_estimate is None:
            return
        target_item = self.selected_estimate.item
        self._busy = True
        self.btn_verify_live.configure(state=tk.DISABLED, text="Vérification...")
        self.var_status.set(f"Vérification live ciblée : T{target_item.tier} ({target_item.stats.short_summary()})...")

        def worker() -> None:
            try:
                est = self.pricer.verify_single_item_live(target_item)
                # Cascade recalculate all scanned items from the newly enriched SQLite table!
                if self.scanned_items:
                    refreshed = []
                    for it in self.scanned_items:
                        e_loc, _ = self.pricer.evaluate_local(it)
                        refreshed.append(e_loc)
                    refreshed.sort(
                        key=lambda e: (
                            e.price_tier.sort_rank,
                            -(e.market_price or e.upper_bound_c or e.lower_bound_c or 0.0),
                            e.item.y if e.item.y is not None else 999,
                            e.item.x if e.item.x is not None else 999,
                        )
                    )
                    self.ui_queue.put(("scan_done", refreshed))
                self.ui_queue.put(("detail_update", est))
                self.ui_queue.put(("status", f"Vérifié en live : {est.price_tier.label} ({est.display_price()})"))
            except Trade2ApiError as exc:
                self.ui_queue.put(("error", str(exc)))
            except Exception as exc:
                self.ui_queue.put(("error", f"Erreur vérification live : {exc}"))
            finally:
                self.ui_queue.put(("idle", None))

        threading.Thread(target=worker, daemon=True, name="ManualVerifyWorker").start()

    def _poll_clipboard(self) -> None:
        if self._closing:
            return
        if self.var_clipboard.get() and not self._busy:
            try:
                text = self.root.clipboard_get()
            except tk.TclError:
                text = ""
            if text and text != self._last_clipboard_text:
                self._last_clipboard_text = text
                if is_waystone_clipboard_text(text):
                    max_res = int(self.config.get("thresholds", {}).get("max_res_brick_max", -6))
                    ws = parse_waystone_clipboard(text, max_res_brick_max=max_res)
                    if ws is not None:
                        self._price_clipboard_item(ws)
        if not self._closing:
            self._clip_after_id = self.root.after(250, self._poll_clipboard)

    def _price_clipboard_item(self, item: Any) -> None:
        self.var_status.set(f"Ctrl+C détecté : T{item.tier} ({item.stats.short_summary()})...")

        def worker() -> None:
            try:
                est = self.pricer.price_waystone(item, allow_live=True)
                self.ui_queue.put(("clipboard_est", est))
                self.ui_queue.put(("status", f"Ctrl+C estimé : {est.price_tier.label} ({est.display_price()})"))
            except Exception as exc:
                # Fallback cleanly to local bounds if API is on cooldown
                est_local, _ = self.pricer.evaluate_local(item)
                self.ui_queue.put(("clipboard_est", est_local))
                self.ui_queue.put(("status", f"Ctrl+C en mode local (API indisponible : {exc})"))

        threading.Thread(target=worker, daemon=True, name="ClipboardPriceWorker").start()

    def _drain_ui_queue(self) -> None:
        if self._closing:
            return
        try:
            while True:
                kind, payload = self.ui_queue.get_nowait()
                if kind == "status":
                    self.var_status.set(str(payload))
                elif kind in ("scan_update", "scan_done"):
                    self._apply_scan_results(payload)
                    self._refresh_table_stats()
                elif kind == "detail_update":
                    self._show_detail(payload)
                    self._refresh_table_stats()
                elif kind == "warmer_done":
                    self.var_status.set(str(payload))
                    self._refresh_table_stats()
                elif kind == "clipboard_est":
                    est: PriceEstimate = payload
                    self.toast.show_estimate(est)
                    self._show_detail(est)
                    self._refresh_table_stats()
                elif kind == "error":
                    self.var_status.set(f"Erreur : {payload}")
                    messagebox.showerror("WaystoneOracle", str(payload))
                elif kind == "idle":
                    self._busy = False
                    self.btn_scan.configure(state=tk.NORMAL, text="Analyser l'onglet")
                    if self.selected_estimate is not None:
                        self.btn_verify_live.configure(state=tk.NORMAL, text="Vérifier cette map en live")
                    else:
                        self.btn_verify_live.configure(state=tk.DISABLED, text="Vérifier cette map en live")
        except queue.Empty:
            pass
        if not self._closing:
            self._queue_after_id = self.root.after(100, self._drain_ui_queue)

    def _apply_scan_results(self, estimates: list[PriceEstimate]) -> None:
        self.estimates = estimates
        for iid in self.tree.get_children():
            self.tree.delete(iid)

        counts = {PriceTier.GOLD: 0, PriceTier.GREEN: 0, PriceTier.BLUE: 0, PriceTier.GRAY: 0}
        bricks = 0
        unverified = 0

        for idx, est in enumerate(estimates):
            counts[est.price_tier] += 1
            if est.item.has_major_brick:
                bricks += 1
            if est.unverified:
                unverified += 1
            pos = f"({est.item.x},{est.item.y})" if est.item.x is not None and est.item.y is not None else "—"
            brick_txt = "[BRICK]" if est.item.has_major_brick else ""
            l_txt = f"{est.lower_bound_c:.0f}" if est.lower_bound_c is not None else "—"
            u_txt = f"{est.upper_bound_c:.0f}" if est.upper_bound_c is not None else "∞"
            bounds_txt = f"[{l_txt}–{u_txt}c]"
            self.tree.insert(
                "",
                tk.END,
                iid=str(idx),
                values=(
                    est.price_tier.label,
                    pos,
                    f"T{est.item.tier}",
                    est.display_price(),
                    bounds_txt,
                    brick_txt,
                    est.item.stats.short_summary(),
                ),
                tags=(est.price_tier.value,),
            )

        self.lbl_gold.configure(text=f"Or (20c+) : {counts[PriceTier.GOLD]}")
        self.lbl_green.configure(text=f"Vert (10–20c) : {counts[PriceTier.GREEN]}")
        self.lbl_blue.configure(text=f"Bleu (1–10c) : {counts[PriceTier.BLUE]}")
        self.lbl_gray.configure(text=f"Gris (< 1c) : {counts[PriceTier.GRAY]}")
        self.lbl_bricks.configure(text=f"Bricks : {bricks}")
        self.lbl_unverified.configure(text=f"Incertains (?) : {unverified}")

        self.overlay.set_estimates(estimates)
        if estimates and not self.overlay.visible:
            self.overlay.show()
            self.btn_overlay.configure(text="Masquer l'overlay")
        elif not estimates:
            self.overlay.redraw()
            self.lbl_detail_title.configure(text="Aucune Waystone dans cet onglet", fg="#94A3B8")
            self.lbl_detail_meta.configure(text="")
            self.btn_open_trade.configure(state=tk.DISABLED)
            self.btn_verify_live.configure(state=tk.DISABLED)
            for iid in self.comp_tree.get_children():
                self.comp_tree.delete(iid)
        if estimates:
            self.tree.selection_set("0")
            self._show_detail(estimates[0])

    def _on_select_row(self, _event: Any) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        idx = int(sel[0])
        if 0 <= idx < len(self.estimates):
            self._show_detail(self.estimates[idx])

    def _show_detail(self, est: PriceEstimate) -> None:
        self.selected_estimate = est
        unit = "d" if est.currency == "divine" else "c"
        qs = f"{est.quick_sell:g}{unit}" if est.quick_sell is not None else "—"
        mp = f"{est.market_price:g}{unit}" if est.market_price is not None else "—"
        l_txt = f"{est.lower_bound_c:.1f}c" if est.lower_bound_c is not None else "—"
        u_txt = f"{est.upper_bound_c:.1f}c" if est.upper_bound_c is not None else "∞"
        brick_info = f"  |  BRICKS : {', '.join(est.item.brick_mods)}" if est.item.has_major_brick else "  |  Propre"
        pos_info = f" @ ({est.item.x},{est.item.y})" if est.item.x is not None else ""
        unv_tag = "  [? NON VÉRIFIÉ]" if est.unverified else ""

        self.lbl_detail_title.configure(
            text=f"[{est.price_tier.label}] T{est.item.tier}{pos_info} — {est.display_price()}{unv_tag}",
            fg=est.price_tier.color_hex,
        )
        self.lbl_detail_meta.configure(
            text=(
                f"{est.item.stats.short_summary()}\n"
                f"Revives: {est.item.revives if est.item.revives is not None else '?'}  |  "
                f"Bornes locales : [{l_txt} – {u_txt}]  |  #3: {qs}  |  Marché: {mp}\n"
                f"Raison : {est.reason}{brick_info}"
            )
        )

        self.btn_open_trade.configure(state=tk.NORMAL if est.trade_url else tk.DISABLED)
        if not self._busy and est.item.tier >= 15:
            self.btn_verify_live.configure(state=tk.NORMAL)
        else:
            self.btn_verify_live.configure(state=tk.DISABLED)

        for iid in self.comp_tree.get_children():
            self.comp_tree.delete(iid)

        for comp in est.comparables[:8]:
            c_unit = "d" if comp.price_currency == "divine" else "c"
            self.comp_tree.insert(
                "",
                tk.END,
                values=(
                    f"{comp.price_amount:g}{c_unit}",
                    _format_age(comp.indexed),
                    f"+{comp.stats.monster_effectiveness}%",
                    f"+{comp.stats.item_rarity}%",
                    f"+{comp.stats.monster_rarity}%",
                    f"+{comp.stats.pack_size}%",
                    f"+{comp.stats.waystone_drop_chance}%",
                    str(comp.revives) if comp.revives is not None else "?",
                ),
            )

    def _open_selected_trade_url(self) -> None:
        if self.selected_estimate and self.selected_estimate.trade_url:
            webbrowser.open(self.selected_estimate.trade_url)

    def _on_close(self, force_exit: bool = True) -> None:
        self._closing = True
        for aid in (
            getattr(self, "_queue_after_id", None),
            getattr(self, "_clip_after_id", None),
            getattr(self, "_warmer_after_id", None),
        ):
            if aid:
                try:
                    self.root.after_cancel(aid)
                except Exception:
                    pass
        try:
            if self._cal_window is not None and self._cal_window.win.winfo_exists():
                self._cal_window.win.destroy()
        except Exception:
            pass
        self.overlay.destroy()
        self.toast.hide()
        self.market_store.close()
        try:
            self.root.quit()
            self.root.destroy()
        except Exception:
            pass
        if force_exit:
            os._exit(0)

    def run(self) -> None:
        self.root.mainloop()
