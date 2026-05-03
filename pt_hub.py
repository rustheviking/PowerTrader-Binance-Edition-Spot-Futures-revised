"""
pt_hub.py — PowerTrader Binance Edition
Institutional Dashboard — complete redesign.

Layout (fixed chrome):
  ┌─────────────────────────────────────────────────────┐
  │  TOPBAR   brand · status beacon · clock · controls  │
  ├─────────────────────────────────────────────────────┤
  │  KPI STRIP   4 live metric tiles across full width  │
  ├──────────┬──────────────────────────┬───────────────┤
  │  PROCESS │   COIN MATRIX (grid)     │  SIGNAL PANEL │
  │  PANEL   │   each card: price,      │  per-coin     │
  │  (left)  │   sparkline, L/S bars,   │  detail view  │
  │          │   DCA progress, badge    │  (right)      │
  ├──────────┴──────────────────────────┴───────────────┤
  │  LOG TERMINAL                                       │
  └─────────────────────────────────────────────────────┘

Design principles:
  • Color = data meaning, not decoration
  • Cyan   → live / system data
  • Green  → bullish / running / profit
  • Yellow → caution / DCA / in-trade
  • Red    → bearish / stopped / error
  • Purple → AI / neural signals
  • Muted  → inactive / labels
  • Sub-1px borders everywhere via Canvas
  • Monospaced font throughout (terminal discipline)
  • No gradients on functional elements — only structural accents
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import threading
import time
import tkinter as tk
from collections import deque
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Dict, List, Optional, Deque

# ─────────────────────────────────────────────────────────────────────────────
# Paths
# ─────────────────────────────────────────────────────────────────────────────
BASE_DIR          = Path(__file__).parent
HUB_DIR           = BASE_DIR / "hub_data"
GUI_SETTINGS_PATH = BASE_DIR / "gui_settings.json"
RUNNER_READY_PATH = HUB_DIR / "runner_ready.json"
SIGNALS_PATH      = HUB_DIR / "signals.json"
TRADE_STATE_PATH  = HUB_DIR / "trade_state.json"

HUB_DIR.mkdir(parents=True, exist_ok=True)
os.environ["POWERTRADER_BASE_DIR"] = str(BASE_DIR)
os.environ["POWERTRADER_HUB_DIR"]  = str(HUB_DIR)

# ─────────────────────────────────────────────────────────────────────────────
# Design tokens
# ─────────────────────────────────────────────────────────────────────────────
C = {
    # Backgrounds — layered depth
    "bg":       "#07080f",   # deepest layer
    "surface":  "#0b0d1c",   # card / panel surface
    "surface2": "#0f1122",   # elevated surface (hover, active)
    "chrome":   "#090b18",   # topbar / sidebar chrome

    # Borders
    "border":   "#16192e",   # subtle divider
    "border2":  "#1e2240",   # stronger divider

    # Semantic colors (data meaning)
    "cyan":     "#00d4ff",   # system / live data
    "purple":   "#7b2fff",   # AI / neural
    "green":    "#00ffaa",   # bullish / profit / online
    "yellow":   "#ffd600",   # caution / in-trade / DCA
    "red":      "#ff3a5c",   # bearish / error / stopped
    "orange":   "#ff7a1a",   # warning / partial

    # Text hierarchy
    "text":     "#c8d0e8",   # primary
    "text2":    "#8892b0",   # secondary
    "muted":    "#3d4466",   # tertiary / disabled
    "label":    "#5a6285",   # field labels

    # Coin accent palette (assigned by index)
    "coin0":    "#00d4ff",
    "coin1":    "#7b2fff",
    "coin2":    "#00ffaa",
    "coin3":    "#ffd600",
    "coin4":    "#ff7a1a",
    "coin5":    "#ff3a5c",
    "coin6":    "#e040fb",
    "coin7":    "#64ffda",
}

def _blend(hex_color: str, alpha: float, bg: str = "#07080f") -> str:
    """Blend hex_color onto bg at given alpha (0.0-1.0). Returns 6-digit hex.
    Tkinter on Windows does not support 8-digit hex colors."""
    def parse(h):
        h = h.lstrip("#")
        return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    fr, fg2, fb = parse(hex_color)
    br, bg2, bb = parse(bg)
    r = int(fr * alpha + br * (1 - alpha))
    g = int(fg2 * alpha + bg2 * (1 - alpha))
    b = int(fb * alpha + bb * (1 - alpha))
    return f"#{r:02x}{g:02x}{b:02x}"


COIN_COLORS = [C[f"coin{i}"] for i in range(8)]

# Typography — single font family, deliberate sizing
F = {
    "xs":   ("Courier New",  8),
    "sm":   ("Courier New",  9),
    "sm_b": ("Courier New",  9, "bold"),
    "md":   ("Courier New", 10),
    "md_b": ("Courier New", 10, "bold"),
    "lg":   ("Courier New", 12, "bold"),
    "xl":   ("Courier New", 15, "bold"),
    "xxl":  ("Courier New", 19, "bold"),
    "hdr":  ("Courier New", 11, "bold"),
}

# ─────────────────────────────────────────────────────────────────────────────
# Defaults / settings helpers
# ─────────────────────────────────────────────────────────────────────────────
DEFAULT_SETTINGS = {
    "coins":                ["BTC", "ETH"],
    "neural_folder":        str(BASE_DIR),
    "trade_start_level":    3,
    "start_allocation_pct": 0.005,
    "dca_levels":           [-2.5, -5.0, -10.0, -20.0, -30.0, -40.0, -50.0],
    "max_dca_buys_per_24h": 2,
    "testnet":              False,
    "spot_mode":            "live",       # "live" or "demo"
    "futures_mode":         "demo",       # "live" or "demo"
    "active_mode":          "SPOT  DEMO", # active combobox mode
}

def _load_settings() -> dict:
    try:
        with open(GUI_SETTINGS_PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
            for k, v in DEFAULT_SETTINGS.items():
                d.setdefault(k, v)
            return d
    except Exception:
        return dict(DEFAULT_SETTINGS)

def _save_settings(s: dict) -> None:
    tmp = Path(str(GUI_SETTINGS_PATH) + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f, indent=2)
    tmp.replace(GUI_SETTINGS_PATH)

def _coin_list(settings: dict) -> List[str]:
    coins = settings.get("coins", ["BTC"])
    if isinstance(coins, str):
        coins = [c.strip() for c in coins.split(",") if c.strip()]
    return [c.upper() for c in coins if c.strip()]

# ─────────────────────────────────────────────────────────────────────────────
# Low-level drawing primitives
# ─────────────────────────────────────────────────────────────────────────────

def _hairline(parent: tk.Widget, color: str = None, orient: str = "h",
              thickness: int = 1) -> tk.Canvas:
    """1-pixel divider line, horizontal or vertical."""
    color = color or C["border"]
    if orient == "h":
        c = tk.Canvas(parent, height=thickness, bg=C["bg"], highlightthickness=0)
        def _draw(_=None):
            w = c.winfo_width() or 1200
            c.delete("all")
            c.create_line(0, 0, w, 0, fill=color, width=thickness)
        c.bind("<Configure>", _draw)
        c.after(30, _draw)
    else:
        c = tk.Canvas(parent, width=thickness, bg=C["bg"], highlightthickness=0)
        def _draw(_=None):
            h = c.winfo_height() or 800
            c.delete("all")
            c.create_line(0, 0, 0, h, fill=color, width=thickness)
        c.bind("<Configure>", _draw)
        c.after(30, _draw)
    return c


def _section_label(parent: tk.Widget, text: str) -> tk.Frame:
    """Compact section header: colored tick + uppercase label."""
    f = tk.Frame(parent, bg=C["bg"])
    tk.Frame(f, bg=C["cyan"], width=2, height=12).pack(side="left", padx=(0, 6))
    tk.Label(f, text=text, bg=C["bg"], fg=C["label"],
             font=F["xs"]).pack(side="left")
    return f


# ─────────────────────────────────────────────────────────────────────────────
# NeonButton — institutional flat style
# ─────────────────────────────────────────────────────────────────────────────
class NeonButton(tk.Canvas):
    def __init__(self, parent, text: str, color: str, command=None,
                 btn_w: int = 130, btn_h: int = 28, **kw):
        super().__init__(parent, width=btn_w, height=btn_h,
                         bg=C["chrome"], highlightthickness=0, **kw)
        self._text = text
        self._color = color
        self._cmd = command
        self._hover = False
        self._enabled = True
        self._btn_w, self._btn_h = btn_w, btn_h
        # Defer draw until widget is fully registered by Tkinter
        self.after(0, self._draw)
        self.bind("<Enter>",    self._enter)
        self.bind("<Leave>",    self._leave)
        self.bind("<Button-1>", self._click)

    def _draw(self):
        self.delete("all")
        bw, bh = self._btn_w, self._btn_h
        col = self._color if self._enabled else C["muted"]
        bg  = C["surface2"] if (self._hover and self._enabled) else C["surface"]
        # Full border rectangle
        self.create_rectangle(0, 0, bw-1, bh-1, outline=col if self._enabled else C["border"],
                               fill=bg, width=1)
        # Bottom accent line (institutional underline)
        if self._enabled:
            self.create_line(0, bh-1, bw, bh-1, fill=col, width=2)
        # Text
        self.create_text(bw//2, bh//2 - 1, text=self._text,
                         fill=col, font=F["sm_b"], anchor="center")

    def _enter(self, _=None): self._hover = True;  self._draw()
    def _leave(self, _=None): self._hover = False; self._draw()
    def _click(self, _=None):
        if self._enabled and self._cmd:
            self._cmd()

    def config_state(self, enabled: bool):
        self._enabled = enabled; self._draw()


# ─────────────────────────────────────────────────────────────────────────────
# KPI Tile  (top strip — 4 metrics)
# ─────────────────────────────────────────────────────────────────────────────
class KPITile(tk.Frame):
    def __init__(self, parent, label: str, color: str, **kw):
        super().__init__(parent, bg=C["surface"], **kw)
        self._color = color

        # Left color bar
        tk.Frame(self, bg=color, width=3).pack(side="left", fill="y")

        inner = tk.Frame(self, bg=C["surface"])
        inner.pack(side="left", fill="both", expand=True, padx=12, pady=10)

        self._label_w = tk.Label(inner, text=label.upper(), bg=C["surface"],
                                  fg=C["label"], font=F["xs"])
        self._label_w.pack(anchor="w")

        self._value_w = tk.Label(inner, text="—", bg=C["surface"],
                                  fg=C["text"], font=F["xxl"])
        self._value_w.pack(anchor="w", pady=(2, 0))

        self._sub_w = tk.Label(inner, text="", bg=C["surface"],
                                fg=C["text2"], font=F["xs"])
        self._sub_w.pack(anchor="w")

    def update(self, value: str, sub: str = "", color: str = None):
        self._value_w.config(text=value,
                              fg=color or C["text"])
        self._sub_w.config(text=sub)


# ─────────────────────────────────────────────────────────────────────────────
# Sparkline canvas
# ─────────────────────────────────────────────────────────────────────────────
class Sparkline(tk.Canvas):
    """Compact price history line chart — 60 data points max."""

    MAX_PTS = 60

    def __init__(self, parent, color: str, **kw):
        super().__init__(parent, bg=C["surface"], highlightthickness=0, **kw)
        self._color = color
        self._data: Deque[float] = deque(maxlen=self.MAX_PTS)
        self.bind("<Configure>", lambda _: self._draw())

    def push(self, value: float):
        self._data.append(value)
        self._draw()

    def _draw(self):
        self.delete("all")
        w = self.winfo_width() or 180
        h = self.winfo_height() or 32
        pts = list(self._data)
        if len(pts) < 2:
            return
        lo, hi = min(pts), max(pts)
        spread = hi - lo or 1.0

        # Baseline
        self.create_line(0, h-1, w, h-1, fill=C["border"], width=1)

        # Area fill (subtle)
        coords = []
        for i, v in enumerate(pts):
            x = int(i / (len(pts) - 1) * (w - 2)) + 1
            y = int((1 - (v - lo) / spread) * (h - 6)) + 3
            coords.append((x, y))

        # Filled polygon
        poly = [coords[0][0], h-2]
        for x, y in coords:
            poly += [x, y]
        poly += [coords[-1][0], h-2]
        self.create_polygon(poly, fill=_blend(self._color, 0.12), outline="")

        # Line
        flat = []
        for x, y in coords:
            flat += [x, y]
        self.create_line(flat, fill=self._color, width=1, smooth=True)

        # Last point dot
        lx, ly = coords[-1]
        self.create_oval(lx-2, ly-2, lx+2, ly+2,
                         fill=self._color, outline="")


# ─────────────────────────────────────────────────────────────────────────────
# Signal Level Meter (5-segment bar)
# ─────────────────────────────────────────────────────────────────────────────
class LevelMeter(tk.Canvas):
    SEGS = 5

    def __init__(self, parent, color: str, btn_w: int = 52, btn_h: int = 8, **kw):
        super().__init__(parent, width=btn_w, height=btn_h,
                         bg=C["surface"], highlightthickness=0, **kw)
        self._color = color
        self._btn_w, self._btn_h = btn_w, btn_h
        self._level = 0
        self.after(0, self._draw)

    def set_level(self, level: int):
        level = max(0, min(self.SEGS, level))
        if level != self._level:
            self._level = level
            self._draw()

    def _draw(self):
        self.delete("all")
        bw, bh = self._btn_w, self._btn_h
        seg_w = (bw - (self.SEGS - 1)) // self.SEGS
        for i in range(self.SEGS):
            x = i * (seg_w + 1)
            fill = self._color if i < self._level else C["border"]
            self.create_rectangle(x, 0, x + seg_w - 1, bh-1,
                                   fill=fill, outline="")


# ─────────────────────────────────────────────────────────────────────────────
# Coin Matrix Card
# ─────────────────────────────────────────────────────────────────────────────
class CoinCard(tk.Frame):
    """
    Institutional coin card layout:

    ┌─[color bar]──────────────────────────────┐
    │  BTC                              ● LONG  │
    │  $ 67,234.1200                            │
    │  [sparkline                            ]  │
    │  LONG  ████░░  SHORT  ░░░░░░             │
    │  avg $—  ·  DCA #—  ·  [████░░░░░░░]    │
    └──────────────────────────────────────────┘
    """

    def __init__(self, parent, coin: str, color: str, hub=None, **kw):
        super().__init__(parent, bg=C["surface"],
                         highlightbackground=C["border2"],
                         highlightthickness=1, **kw)
        self._coin  = coin
        self._color = color
        self._hub   = hub
        self._in_trade = False
        self._build()
        self._bind_click()

    def _bind_click(self):
        """Bind click on card and all children to open the chart."""
        def _open(_=None):
            if self._hub is None:
                return
            # Use spot client first, fall back to futures client
            client = self._hub._client or self._hub._futures_client
            if client is None:
                self._hub._log(
                    f"Start any engine first to view {self._coin} chart.", "warn")
                self._hub._syslog(
                    f"Chart blocked — no active client for {self._coin}", "warn")
                return
            active_mode = self._hub._settings.get("active_mode", "SPOT  LIVE")
            is_futures  = MODES.get(active_mode, {}).get("type", "spot") == "futures"
            CandlestickChart(self._hub, self._coin, self._color,
                             client, self._hub._settings,
                             is_futures=is_futures)
        # Bind to the card frame and every child widget
        self.bind("<Button-1>", _open)
        self.bind("<Enter>", lambda _: self.config(
            highlightbackground=self._color))
        self.bind("<Leave>", lambda _: self.config(
            highlightbackground=C["border2"]))
        for child in self.winfo_children():
            self._bind_recursive(child, _open)

    def _bind_recursive(self, widget, cmd):
        widget.bind("<Button-1>", cmd)
        widget.bind("<Enter>", lambda _: self.config(
            highlightbackground=self._color))
        widget.bind("<Leave>", lambda _: self.config(
            highlightbackground=C["border2"]))
        for child in widget.winfo_children():
            self._bind_recursive(child, cmd)

    def _build(self):
        # ── Top color bar ──────────────────────────────────────────
        self._top_bar = tk.Frame(self, bg=self._color, height=2)
        self._top_bar.pack(fill="x")

        body = tk.Frame(self, bg=C["surface"])
        body.pack(fill="both", expand=True, padx=11, pady=8)

        # ── Row 1: name + trade badge ──────────────────────────────
        r1 = tk.Frame(body, bg=C["surface"])
        r1.pack(fill="x")

        self._name_lbl = tk.Label(r1, text=self._coin,
                                   bg=C["surface"], fg=self._color,
                                   font=F["lg"])
        self._name_lbl.pack(side="left")

        self._badge = tk.Label(r1, text="", bg=C["surface"],
                                fg=C["muted"], font=F["xs"])
        self._badge.pack(side="right", padx=2)

        # ── Row 2: price ──────────────────────────────────────────
        self._price_lbl = tk.Label(body, text="$ —",
                                    bg=C["surface"], fg=C["text"],
                                    font=F["xl"])
        self._price_lbl.pack(anchor="w", pady=(3, 0))

        # ── Sparkline ──────────────────────────────────────────────
        self.sparkline = Sparkline(body, self._color, height=30)
        self.sparkline.pack(fill="x", pady=(5, 5))

        # ── Signal meters ─────────────────────────────────────────
        sig = tk.Frame(body, bg=C["surface"])
        sig.pack(fill="x", pady=(2, 0))

        tk.Label(sig, text="L", bg=C["surface"], fg=C["label"],
                 font=F["xs"], width=1).pack(side="left")
        self._long_meter = LevelMeter(sig, C["green"], btn_w=54, btn_h=7)
        self._long_meter.pack(side="left", padx=(3, 8))

        tk.Label(sig, text="S", bg=C["surface"], fg=C["label"],
                 font=F["xs"], width=1).pack(side="left")
        self._short_meter = LevelMeter(sig, C["red"], btn_w=54, btn_h=7)
        self._short_meter.pack(side="left", padx=(3, 0))

        # Signal numeric label (right)
        self._sig_lbl = tk.Label(sig, text="", bg=C["surface"],
                                  fg=C["muted"], font=F["xs"])
        self._sig_lbl.pack(side="right")

        # ── Trade row ─────────────────────────────────────────────
        trade_row = tk.Frame(body, bg=C["surface"])
        trade_row.pack(fill="x", pady=(6, 0))

        self._trade_lbl = tk.Label(trade_row, text="NO POSITION",
                                    bg=C["surface"], fg=C["muted"],
                                    font=F["xs"])
        self._trade_lbl.pack(side="left")

        # DCA progress bar (canvas)
        self._dca_bar = tk.Canvas(body, height=4, bg=C["border"],
                                   highlightthickness=0)
        self._dca_bar.pack(fill="x", pady=(4, 1))
        self._dca_bar.bind("<Configure>", lambda _: self._draw_dca_bar())
        self._dca_level = 0

        # Fibonacci zone label
        self._fib_lbl = tk.Label(body, text="",
                                  bg=C["surface"], fg=C["muted"],
                                  font=("Courier New", 7))
        self._fib_lbl.pack(anchor="w", padx=6, pady=(2, 4))

    def _draw_dca_bar(self):
        self._dca_bar.delete("all")
        w = self._dca_bar.winfo_width() or 180
        total = 7
        filled = self._dca_level
        if filled > 0:
            fw = max(1, int(w * filled / total))
            self._dca_bar.create_rectangle(0, 0, fw, 3,
                                            fill=C["yellow"], outline="")

    # ── Public update API ─────────────────────────────────────────────────

    def update_price(self, price: float):
        self._price_lbl.config(text=f"$ {price:>12,.4f}")
        self.sparkline.push(price)

    def update_signals(self, long_lvl: int, short_lvl: int):
        self._long_meter.set_level(long_lvl)
        self._short_meter.set_level(short_lvl)
        self._sig_lbl.config(text=f"L{long_lvl} S{short_lvl}")

        if long_lvl >= 3 and short_lvl == 0:
            self._badge.config(text="◆ LONG", fg=C["green"])
        elif short_lvl >= 3 and long_lvl == 0:
            self._badge.config(text="◆ SHORT", fg=C["red"])
        else:
            self._badge.config(text="", fg=C["muted"])

    def update_trade(self, in_trade: bool, avg_cost: float = 0.0,
                     dca_index: int = 0, current_price: float = 0.0,
                     rsi: float = 0.0, above_ema: bool = True):
        self._in_trade   = in_trade
        self._dca_level  = dca_index

        if in_trade:
            # Use entry_price for P&L — shows true position vs zero-loss anchor
            _base   = avg_cost  # fallback to avg if entry not available
            pnl_pct = ((current_price - _base) / _base * 100
                        if _base > 0 and current_price > 0 else 0.0)
            pnl_col  = C["green"] if pnl_pct >= 0 else C["red"]
            pnl_str  = f"  {pnl_pct:+.2f}%" if current_price > 0 else ""
            rsi_str  = f"  RSI {rsi:.0f}" if rsi > 0 else ""
            ema_str  = "  ↑EMA" if above_ema else "  ↓EMA"
            self._trade_lbl.config(
                text=f"▲ avg ${avg_cost:,.4f}  DCA#{dca_index}{pnl_str}",
                fg=pnl_col if pnl_pct != 0 else C["yellow"]
            )
            self._top_bar.config(bg=C["yellow"])
            self._sig_lbl.config(text=f"{rsi_str}{ema_str}",
                                  fg=C["cyan"] if above_ema else C["muted"])
        else:
            self._trade_lbl.config(text="NO POSITION", fg=C["muted"])
            self._top_bar.config(bg=self._color)
            self._dca_level = 0

        self._draw_dca_bar()




# ─────────────────────────────────────────────────────────────────────────────
# Trade History Window
# ─────────────────────────────────────────────────────────────────────────────
class TradeHistoryWindow(tk.Toplevel):
    """
    Trade History & Portfolio window.
    Tabs: OPEN POSITIONS | TRADE HISTORY | SUMMARY
    """
    HISTORY_PATH = HUB_DIR / "trade_history.jsonl"

    def __init__(self, parent, hub: "PowerTraderHub"):
        super().__init__(parent)
        self._hub      = hub
        self._after_id = None
        self.title("Trade History — PowerTrader")
        self.configure(bg=C["bg"])
        self.geometry("1300x640")
        self.minsize(900, 500)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._build()
        self._refresh()

    # ── Build UI ──────────────────────────────────────────────────────────
    def _build(self):
        # Header
        hdr = tk.Frame(self, bg=C["chrome"], height=40)
        hdr.pack(fill="x"); hdr.pack_propagate(False)
        tk.Frame(hdr, bg=C["yellow"], width=4).pack(side="left", fill="y")
        tk.Label(hdr, text="  TRADE HISTORY  //  PORTFOLIO",
                 bg=C["chrome"], fg=C["yellow"],
                 font=("Courier New",  8, "bold")).pack(side="left", padx=6)
        self._last_lbl = tk.Label(hdr, text="", bg=C["chrome"], fg=C["muted"], font=F["xs"])
        self._last_lbl.pack(side="right", padx=12)
        NeonButton(hdr, "REFRESH", C["cyan"], command=self._refresh,
                   btn_w=90, btn_h=26).pack(side="right", padx=6, pady=6)
        _hairline(self, C["border2"]).pack(fill="x")

        # KPI strip
        kpi_bar = tk.Frame(self, bg=C["surface"])
        kpi_bar.pack(fill="x")
        self._kpi_total_trades  = self._kpi_tile(kpi_bar, "TOTAL TRADES",   "0",   C["cyan"])
        self._kpi_win_rate      = self._kpi_tile(kpi_bar, "WIN RATE",        "—",   C["green"])
        self._kpi_total_pnl     = self._kpi_tile(kpi_bar, "TOTAL P&L",       "—",   C["yellow"])
        self._kpi_open_pos      = self._kpi_tile(kpi_bar, "OPEN POSITIONS",  "0",   C["orange"])
        self._kpi_best_trade    = self._kpi_tile(kpi_bar, "BEST TRADE",      "—",   C["green"])
        self._kpi_worst_trade   = self._kpi_tile(kpi_bar, "WORST TRADE",     "—",   C["red"])
        _hairline(self, C["border2"]).pack(fill="x")

        # Tab bar
        tab_bar = tk.Frame(self, bg=C["bg"])
        tab_bar.pack(fill="x")
        self._tab_btns  = {}
        self._active_tab = tk.StringVar(value="OPEN")
        for key, label, color in [
            ("OPEN",    "OPEN POSITIONS", C["yellow"]),
            ("TRADE",   "TRADE HISTORY",  C["cyan"]),
            ("SUMMARY", "SUMMARY",        C["purple"]),
            ("CALC",    "PORTFOLIO CALC", C["orange"]),
        ]:
            b = NeonButton(tab_bar, label,
                           color if key == "OPEN" else C["muted"],
                           command=lambda k=key, c=color: self._switch_tab(k, c),
                           btn_w=150, btn_h=28)
            b.pack(side="left", padx=(0,2), pady=4)
            self._tab_btns[key] = (b, color)
        _hairline(self, C["border"]).pack(fill="x")

        # Content area
        self._content = tk.Frame(self, bg=C["bg"])
        self._content.pack(fill="both", expand=True)

        # Status bar
        sb = tk.Frame(self, bg=C["chrome"], height=22)
        sb.pack(fill="x", side="bottom")
        self._status_lbl = tk.Label(sb, text="", bg=C["chrome"], fg=C["muted"], font=F["xs"])
        self._status_lbl.pack(side="left", padx=10)
        self._switch_tab("OPEN", C["yellow"])

    def _kpi_tile(self, parent, label, value, color):
        f = tk.Frame(parent, bg=C["surface"])
        f.pack(side="left", fill="x", expand=True, padx=(0,1), pady=0)
        tk.Label(f, text=label, bg=C["surface"], fg=C["muted"], font=F["xs"]).pack(anchor="w", padx=8, pady=(4,0))
        v = tk.Label(f, text=value, bg=C["surface"], fg=color, font=("Courier New",  8, "bold"))
        v.pack(anchor="w", padx=8, pady=(0,4))
        return v

    # ── Tab switching ──────────────────────────────────────────────────────
    def _switch_tab(self, key: str, color=C["yellow"]):
        self._active_tab.set(key)
        for k, (b, c) in self._tab_btns.items():
            b._color = c if k == key else C["muted"]
            b._draw()
        for w in self._content.winfo_children():
            w.destroy()
        {"OPEN":    self._build_open,
         "TRADE":   self._build_history,
         "SUMMARY": self._build_summary,
         "CALC":    self._build_calculator}[key]()

    # ── Helpers ────────────────────────────────────────────────────────────
    def _read_history(self):
        records = []
        try:
            if self.HISTORY_PATH.exists():
                with open(self.HISTORY_PATH, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line:
                            try: records.append(json.loads(line))
                            except: pass
        except: pass
        return records

    def _read_trade_state(self):
        try:
            with open(TRADE_STATE_PATH, "r", encoding="utf-8") as f:
                raw = json.load(f)
            # Only return entries that are actual coin trade states
            return {k: v for k, v in raw.items()
                    if isinstance(v, dict) and "in_trade" in v}
        except: return {}

    def _scrollable(self, parent):
        outer = tk.Frame(parent, bg=C["bg"])
        outer.pack(fill="both", expand=True)
        canvas = tk.Canvas(outer, bg=C["bg"], highlightthickness=0)
        scrollbar = DarkScrollbar(outer, command=canvas.yview)
        canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        inner = tk.Frame(canvas, bg=C["bg"])
        win = canvas.create_window((0,0), window=inner, anchor="nw")
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfig(win, width=e.width))
        return inner

    def _header_row(self, parent, cols, widths):
        hdr = tk.Frame(parent, bg=C["surface2"])
        hdr.pack(fill="x", padx=6, pady=(6,0))
        for col, w in zip(cols, widths):
            # w is now pixel width — use a fixed-size frame to enforce it
            cell = tk.Frame(hdr, bg=C["surface2"], width=w, height=20)
            cell.pack(side="left", padx=1)
            cell.pack_propagate(False)
            tk.Label(cell, text=col, bg=C["surface2"], fg=C["label"],
                     font=("Courier New",  8, "bold"), anchor="w").pack(fill="both", expand=True)
        _hairline(parent, C["border"]).pack(fill="x", padx=6)

    def _data_row(self, parent, vals, widths, color=C["text"], bg=C["bg"], tag=None):
        bg2 = C["surface"] if tag == "alt" else bg
        row = tk.Frame(parent, bg=bg2)
        row.pack(fill="x", padx=6, pady=0)
        labels = []
        for val, w in zip(vals, widths):
            cell = tk.Frame(row, bg=bg2, width=w, height=20)
            cell.pack(side="left", padx=1)
            cell.pack_propagate(False)
            lbl = tk.Label(cell, text=str(val), bg=bg2, fg=color,
                           font=("Courier New",  8), anchor="w")
            lbl.pack(fill="both", expand=True)
            labels.append(lbl)
        _hairline(parent, C["border"]).pack(fill="x", padx=6)
        return row, labels

    # ── OPEN POSITIONS tab ────────────────────────────────────────────────
    def _build_open(self):
        state  = self._read_trade_state()
        active = {c: v for c, v in state.items() if v.get("in_trade")}
        inner  = self._scrollable(self._content)

        # Section title
        count = len(active)
        title_col = C["yellow"] if count else C["muted"]
        tk.Label(inner, text=f"  {count} OPEN POSITION{'S' if count != 1 else ''}",
                 bg=C["bg"], fg=title_col, font=F["hdr"]).pack(anchor="w", padx=6, pady=(10,4))

        if not active:
            tk.Frame(inner, bg=C["surface"], height=80).pack(fill="x", padx=6, pady=4)
            tk.Label(inner, text="  No open positions — bot is waiting for entry signal.",
                     bg=C["bg"], fg=C["muted"], font=F["sm"]).pack(anchor="w", padx=14, pady=6)
            # Debug: show raw state keys so we can diagnose
            if state:
                tk.Label(inner, text=f"  Debug — state keys: {list(state.keys())}",
                         bg=C["bg"], fg=C["muted"], font=F["xs"]).pack(anchor="w", padx=14)
            return

        # Column char widths for reliable rendering
        COL_DEFS = [
            ("COIN",         7),
            ("ENTRY PRICE", 13),
            ("AVG COST",    13),
            ("CUR PRICE",   13),
            ("vs ENTRY",    10),
            ("vs AVG (P&L)",16),
            ("DCA LVL",     10),
            ("TP PRICE",    13),
            ("TP PROFIT",   20),
            ("SPENT",        9),
        ]
        hdr = tk.Frame(inner, bg=C["surface2"]); hdr.pack(fill="x", padx=6, pady=(0,1))
        for col, cw in COL_DEFS:
            tk.Label(hdr, text=col, bg=C["surface2"], fg=C["label"],
                     font=("Courier New", 8, "bold"),
                     width=cw, anchor="w").pack(side="left", padx=3, pady=3)

        for i, (coin, ts) in enumerate(active.items()):
            try:
                color  = COIN_COLORS[i % len(COIN_COLORS)]
                entry  = ts.get("entry_price", 0.0)
                avg    = ts.get("avg_cost",    0.0)
                dca_i  = ts.get("dca_index",   0)
                pm     = ts.get("profit_margin", 0.04)
                spent  = ts.get("total_usdt_spent", 0.0)
                cur    = 0.0
                try:
                    if self._hub._client:
                        cur = self._hub._client.get_price(coin)
                except Exception:
                    pass

                pnl_entry = ((cur - entry) / entry * 100) if entry > 0 and cur > 0 else 0.0
                pnl_avg   = ((cur - avg)   / avg   * 100) if avg   > 0 and cur > 0 else 0.0

                limit_tp = ts.get("limit_order_price", 0.0)
                tp_price = limit_tp if limit_tp > 0 else (entry * (1 + pm) if entry > 0 else 0.0)

                if avg > 0 and spent > 0 and tp_price > 0:
                    coins_held = spent / avg
                    sell_value = coins_held * tp_price
                    tp_profit  = sell_value - spent
                    tp_pct_avg = (tp_price / avg - 1) * 100
                else:
                    tp_profit  = 0.0
                    tp_pct_avg = pm * 100

                dca_bar = "".join(["█" if d < dca_i else "░" for d in range(7)])

                cur_profit = 0.0
                if avg > 0 and spent > 0 and cur > 0:
                    cur_profit = (spent / avg) * cur - spent

                bg2 = C["surface"] if i % 2 == 0 else C["surface2"]
                row = tk.Frame(inner, bg=bg2)
                row.pack(fill="x", padx=6)
                tk.Frame(row, bg=color, width=3).pack(side="left", fill="y")

                pnl_e_col = C["green"] if pnl_entry >= 0 else C["red"]
                pnl_a_col = C["green"] if pnl_avg   >= 0 else C["red"]

                # Get live TP orders from Binance for this coin
                live_tp_orders = []
                try:
                    if self._hub._client:
                        open_ords = self._hub._client.get_all_open_orders(coin)
                        live_tp_orders = sorted(
                            [o for o in open_ords
                             if o.get("side")=="SELL" and o.get("type")=="LIMIT"],
                            key=lambda o: float(o.get("price", 0)))
                except Exception:
                    pass

                # If multi-TP exists, show first TP; else show single TP
                if live_tp_orders:
                    disp_tp  = float(live_tp_orders[0].get("price", tp_price))
                    tp_label = f"${disp_tp:,.2f} (+{len(live_tp_orders)} TPs)"
                    # Total profit across all TPs
                    total_tp_profit = 0.0
                    for lo in live_tp_orders:
                        lo_p   = float(lo.get("price", 0))
                        lo_qty = float(lo.get("origQty", 0))
                        total_tp_profit += lo_qty * lo_p - lo_qty * avg
                    tp_profit_lbl = f"+${total_tp_profit:.4f}"
                else:
                    tp_label      = f"${tp_price:,.2f}" if tp_price else "—"
                    tp_profit_lbl = f"+${tp_profit:.4f} (+{tp_pct_avg:.1f}%)" if tp_profit else "—"

                for val, cw, fg in [
                    (coin,                                        7,  color),
                    (f"${entry:,.2f}",                          13,  C["text"]),
                    (f"${avg:,.2f}",                            13,  C["text"]),
                    (f"${cur:,.2f}" if cur else "—",            13,  C["text"]),
                    (f"{pnl_entry:+.2f}%",                     10,  pnl_e_col),
                    (f"{pnl_avg:+.2f}%  (${cur_profit:+.2f})", 16,  pnl_a_col),
                    (f"#{dca_i}  {dca_bar}",                   10,  C["yellow"]),
                    (tp_label,                                  16,  C["cyan"]),
                    (tp_profit_lbl,                             22,  C["green"]),
                    (f"${spent:,.2f}",                           9,  C["muted"]),
                ]:
                    tk.Label(row, text=val, bg=bg2, fg=fg,
                             font=("Courier New", 8),
                             width=cw, anchor="w").pack(side="left", padx=3, pady=4)

                # ── Multi-TP breakdown sub-row ─────────────────────────
                if live_tp_orders and avg > 0:
                    tp_bar_frame = tk.Frame(inner, bg=C["chrome"])
                    tp_bar_frame.pack(fill="x", padx=6)
                    tk.Frame(tp_bar_frame, bg=C["cyan"], width=3).pack(side="left", fill="y")
                    free_c, locked_c = 0.0, 0.0
                    try:
                        if self._hub._client:
                            free_c, locked_c = self._hub._client.get_coin_balance(coin)
                    except Exception:
                        pass
                    # Use total position coins (sum of all TP qtys) as denominator
                    total_tp_qty = sum(float(o.get("origQty",0)) for o in live_tp_orders)
                    total_c      = (free_c + locked_c) or total_tp_qty or 1.0
                    for li, lo in enumerate(live_tp_orders):
                        lo_p    = float(lo.get("price", 0))
                        lo_qty  = float(lo.get("origQty", 0))
                        # Pct of TOTAL position (free+locked)
                        lo_pct_total = lo_qty / total_c * 100
                        lo_pnl       = lo_qty * lo_p - lo_qty * avg
                        lo_pct_avg   = (lo_p / avg - 1) * 100
                        tp_col  = ["#00CC66","#00AA88","#44DDAA","#66FFCC","#88FFDD"][li%5]
                        tk.Label(tp_bar_frame,
                                 text=(f"  TP{li+1}: ${lo_p:,.2f}  "
                                       f"{lo_pct_total:.0f}% of pos  "
                                       f"+{lo_pct_avg:.1f}%  +${lo_pnl:.4f}"),
                                 bg=C["chrome"], fg=tp_col,
                                 font=("Courier New", 8, "bold")).pack(side="left", padx=6, pady=2)

                # ── Fibonacci DCA alignment panel ─────────────────────
                _hub_settings = getattr(self._hub, "_settings", {})
                raw_dca = _hub_settings.get("dca_levels", [-2.5,-5,-10,-20,-30,-40,-50])
                FIB_RATIOS = [
                    (0.000, "0.000",  C["muted"]),
                    (0.236, "0.236",  "#A0A0FF"),
                    (0.382, "0.382 ★","#FFD700"),
                    (0.500, "0.500 ★","#FF88AA"),
                    (0.618, "0.618 ★★","#FF4444"),
                    (0.786, "0.786",  "#FFA500"),
                    (1.000, "1.000",  C["muted"]),
                ]
                def _nearest_fib(price, shi, slo):
                    if shi <= slo or price <= 0: return "—", C["muted"], 99.0
                    span = shi - slo
                    best_d, best_l, best_c = 99.0, "—", C["muted"]
                    for ratio, lbl, col in FIB_RATIOS:
                        fp = shi - span * ratio
                        d  = abs(price - fp) / fp * 100 if fp > 0 else 99.0
                        if d < best_d:
                            best_d, best_l, best_c = d, lbl, col
                    return best_l, best_c, best_d

                fib_hi = fib_lo = 0.0
                try:
                    if self._hub._client:
                        klines = self._hub._client.get_klines(coin, "1d", limit=60)
                        if klines:
                            fib_hi = max(float(k[2]) for k in klines)
                            fib_lo = min(float(k[3]) for k in klines)
                except Exception:
                    pass

                dca_fib_rows = []
                if avg > 0 and fib_hi > 0:
                    for di, pct in enumerate(raw_dca):
                        dca_trig = avg * (1 + pct/100)
                        fl, fc, fd = _nearest_fib(dca_trig, fib_hi, fib_lo)
                        dca_fib_rows.append((di+1, pct, dca_trig, fl, fc, fd, di < dca_i))

                if dca_fib_rows:
                    fp = tk.Frame(inner, bg=C["surface2"])
                    fp.pack(fill="x", padx=6, pady=(0,4))
                    ph = tk.Frame(fp, bg=C["chrome"]); ph.pack(fill="x")
                    tk.Frame(ph, bg="#FFD700", width=3).pack(side="left", fill="y")
                    tk.Label(ph, text=f"  FIB DCA ALIGNMENT — {coin}",
                             bg=C["chrome"], fg="#FFD700",
                             font=("Courier New", 8, "bold")).pack(side="left", pady=3)
                    tk.Label(ph, text="  ★★=golden  ★=key  % = distance from fib level",
                             bg=C["chrome"], fg=C["muted"],
                             font=("Courier New", 7)).pack(side="left", padx=8)

                    ch_f = tk.Frame(fp, bg=C["surface2"]); ch_f.pack(fill="x")
                    for ht, hw in [("DCA#",4),("PCT",7),("PRICE",12),
                                   ("NEAREST FIB",14),("DISTANCE",10),("STRENGTH",18),("STATUS",10)]:
                        tk.Label(ch_f, text=ht, bg=C["surface2"], fg=C["label"],
                                 font=("Courier New", 7, "bold"),
                                 width=hw, anchor="w").pack(side="left", padx=3, pady=2)

                    _hairline(fp, C["border"]).pack(fill="x")

                    for di, pct, dca_trig, fl, fc, fd, triggered in dca_fib_rows:
                        rb2 = C["surface"] if di%2==0 else C["surface2"]
                        rr  = tk.Frame(fp, bg=rb2); rr.pack(fill="x")
                        if fd < 0.5:  st, sc = "████████ EXACT",  "#00FF88"
                        elif fd < 1.0: st, sc = "██████   STRONG", C["green"]
                        elif fd < 2.0: st, sc = "████     GOOD",   C["yellow"]
                        elif fd < 4.0: st, sc = "██       WEAK",   C["orange"]
                        else:          st, sc = "░░       NONE",   C["muted"]
                        status = "✓ DONE" if triggered else ("▶ NEXT" if di==dca_i+1 else "PENDING")
                        tc = C["muted"] if triggered else (fc or C["text"])
                        for v, cw, col in [
                            (f"#{di}",      4,  C["muted"] if triggered else color),
                            (f"{pct:.1f}%", 7,  C["muted"] if triggered else C["text"]),
                            (f"${dca_trig:,.2f}", 12, C["muted"] if triggered else C["text"]),
                            (fl,            14, C["muted"] if triggered else (fc or C["muted"])),
                            (f"{fd:.2f}%",  10, C["muted"] if triggered else C["text"]),
                            (st,            18, C["muted"] if triggered else sc),
                            (status,        10, C["muted"] if triggered else
                                               (C["cyan"] if di==dca_i+1 else C["muted"])),
                        ]:
                            tk.Label(rr, text=v, bg=rb2, fg=col,
                                     font=("Courier New", 7),
                                     width=cw, anchor="w").pack(side="left", padx=3, pady=2)

                    _hairline(fp, C["border"]).pack(fill="x")
                    if tp_price > 0 and fib_hi > 0:
                        tl, tc, td = _nearest_fib(tp_price, fib_hi, fib_lo)
                        tp_r = tk.Frame(fp, bg=C["chrome"]); tp_r.pack(fill="x")
                        tk.Frame(tp_r, bg=C["green"], width=3).pack(side="left", fill="y")
                        tk.Label(tp_r, text=f"  TP ${tp_price:,.2f}  →  Nearest Fib: {tl}",
                                 bg=C["chrome"], fg=C["green"],
                                 font=("Courier New", 8, "bold")).pack(side="left", pady=3)
                        conf = ("✓ Strong Fib resistance — good TP" if td < 1.0
                                else "~ Near Fib level" if td < 3.0
                                else "! No Fib support at TP")
                        cc = C["green"] if td < 1.0 else C["yellow"] if td < 3.0 else C["orange"]
                        tk.Label(tp_r, text=f"  {conf}",
                                 bg=C["chrome"], fg=cc,
                                 font=("Courier New", 8)).pack(side="left", padx=8)

            except Exception as _open_err:
                tk.Label(inner, text=f"  ⚠ Error rendering {coin}: {_open_err}",
                         bg=C["bg"], fg=C["red"],
                         font=F["xs"]).pack(anchor="w", padx=14, pady=2)

        # Totals footer
        total_spent = sum(v.get("total_usdt_spent", 0) for v in active.values())
        _hairline(inner, C["border2"]).pack(fill="x", padx=6, pady=(8,2))
        tk.Label(inner, text=f"  Total deployed: ${total_spent:,.2f} USDT",
                 bg=C["bg"], fg=C["yellow"], font=F["xs"]).pack(anchor="w", padx=6, pady=4)

    # ── TRADE HISTORY tab ─────────────────────────────────────────────────
    def _build_history(self):
        all_records = list(reversed(self._read_history()))
        BG = C["bg"]; SF = C["surface"]; S2 = C["surface2"]; CR = C["chrome"]

        # Build available months/years from records
        import datetime as _dt
        months_set = set()
        years_set  = set()
        coins_set  = set()
        for r in all_records:
            ts = r.get("ts", 0)
            if ts:
                d = _dt.datetime.fromtimestamp(ts)
                months_set.add(f"{d.year}-{d.month:02d}")
                years_set.add(str(d.year))
            if r.get("coin"): coins_set.add(r["coin"])

        sorted_months = sorted(months_set, reverse=True)
        sorted_years  = sorted(years_set,  reverse=True)
        sorted_coins  = sorted(coins_set)

        # Filter state vars
        filter_month = tk.StringVar(value="ALL")
        filter_year  = tk.StringVar(value="ALL")
        filter_coin  = tk.StringVar(value="ALL")
        filter_type  = tk.StringVar(value="ALL")

        # ── Outer frame (non-scrollable filter bar + scrollable table) ────
        outer = tk.Frame(self._content, bg=BG)
        outer.pack(fill="both", expand=True)

        # ── Filter bar ────────────────────────────────────────────────────
        fbar = tk.Frame(outer, bg=CR); fbar.pack(fill="x")
        tk.Frame(fbar, bg=C["cyan"], width=4).pack(side="left", fill="y")

        def _dd(parent, var, opts, label, w=110):
            f = tk.Frame(parent, bg=CR); f.pack(side="left", padx=(8,0), pady=6)
            tk.Label(f, text=label, bg=CR, fg=C["muted"],
                     font=("Courier New",7)).pack(anchor="w")
            mn = tk.OptionMenu(f, var, *opts)
            mn.config(bg=S2, fg=C["text"], font=("Courier New",9),
                      relief="flat", activebackground=S2,
                      highlightthickness=0, width=w//9)
            mn["menu"].config(bg=S2, fg=C["text"], font=("Courier New",9))
            mn.pack(anchor="w")
            return mn

        month_opts = ["ALL"] + [_dt.datetime(int(m[:4]),int(m[5:]),1).strftime("%b %Y")
                                for m in sorted_months]
        year_opts  = ["ALL"] + sorted_years
        coin_opts  = ["ALL"] + sorted_coins
        type_opts  = ["ALL", "ENTRY", "DCA", "SELLS ONLY"]

        _dd(fbar, filter_month, month_opts, "MONTH", 110)
        _dd(fbar, filter_year,  year_opts,  "YEAR",  80)
        _dd(fbar, filter_coin,  coin_opts,  "COIN",  80)
        _dd(fbar, filter_type,  type_opts,  "TYPE",  100)

        apply_btn_frame = tk.Frame(fbar, bg=CR)
        apply_btn_frame.pack(side="left", padx=12, pady=6)
        tk.Label(apply_btn_frame, text=" ", bg=CR, font=("Courier New",7)).pack(anchor="w")
        NeonButton(apply_btn_frame, "APPLY", C["cyan"],
                   command=lambda: _rebuild(),
                   btn_w=70, btn_h=24).pack(anchor="w")

        # Summary strip (updates with filter)
        sum_frame = tk.Frame(fbar, bg=CR)
        sum_frame.pack(side="right", padx=16, pady=6)
        sum_trades_lbl = tk.Label(sum_frame, text="", bg=CR, fg=C["muted"],
                                   font=("Courier New",7))
        sum_trades_lbl.pack(anchor="e")
        sum_profit_lbl = tk.Label(sum_frame, text="", bg=CR, fg=C["cyan"],
                                   font=("Courier New",11,"bold"))
        sum_profit_lbl.pack(anchor="e")

        tk.Frame(outer, bg=C["border2"], height=1).pack(fill="x")

        # ── Scrollable table area ─────────────────────────────────────────
        tbl_outer = tk.Frame(outer, bg=BG)
        tbl_outer.pack(fill="both", expand=True)
        canvas = tk.Canvas(tbl_outer, bg=BG, highlightthickness=0)
        vsb    = DarkScrollbar(tbl_outer, command=canvas.yview)
        canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        table_inner = tk.Frame(canvas, bg=BG)
        cwin = canvas.create_window((0,0), window=table_inner, anchor="nw")
        table_inner.bind("<Configure>",
                         lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>",
                    lambda e: canvas.itemconfig(cwin, width=e.width))

        cols   = ["DATE/TIME", "COIN", "TYPE",   "EXEC PRICE",
                  "USDT",      "P&L",  "PROFIT", "DCA"]
        widths = [120,          48,     120,       110,
                  75,           85,     90,         48]

        def _apply_filters(recs):
            sel_month = filter_month.get()
            sel_year  = filter_year.get()
            sel_coin  = filter_coin.get()
            sel_type  = filter_type.get()
            out = []
            for r in recs:
                ts = r.get("ts", 0)
                d  = _dt.datetime.fromtimestamp(ts) if ts else None
                # Month filter
                if sel_month != "ALL" and d:
                    lbl = d.strftime("%b %Y")
                    if lbl != sel_month: continue
                # Year filter
                if sel_year != "ALL" and d:
                    if str(d.year) != sel_year: continue
                # Coin filter
                if sel_coin != "ALL":
                    if r.get("coin","") != sel_coin: continue
                # Type filter
                action = r.get("action",""); tag = r.get("tag","")
                if sel_type == "ENTRY" and not (action=="BUY" and tag=="ENTRY"): continue
                if sel_type == "DCA"   and not (action=="BUY" and tag=="DCA"):   continue
                if sel_type == "SELLS ONLY" and action != "SELL":                continue
                out.append(r)
            return out

        def _rebuild():
            for w in table_inner.winfo_children(): w.destroy()
            filtered = _apply_filters(all_records)
            sells_f  = [r for r in filtered if r.get("action")=="SELL"]
            buys_f   = [r for r in filtered if r.get("action")=="BUY"]
            tot_prof = sum(r.get("profit_usdt",0) for r in sells_f)
            wins_f   = sum(1 for r in sells_f if r.get("pnl_pct",0)>=0)
            wr_f     = wins_f/max(len(sells_f),1)*100

            # Update summary strip
            sel = filter_month.get()
            if sel == "ALL": sel = filter_year.get()
            if sel == "ALL": sel = "ALL TIME"
            sum_trades_lbl.config(
                text=f"{sel}  ·  {len(filtered)} events  ·  {len(sells_f)} closes  ·  WR {wr_f:.0f}%")
            pc = C["green"] if tot_prof >= 0 else C["red"]
            sum_profit_lbl.config(text=f"${tot_prof:+.4f} USDT", fg=pc)

            if not filtered:
                tk.Label(table_inner, text="  No records match the selected filters.",
                         bg=BG, fg=C["muted"], font=F["sm"]).pack(anchor="w", padx=14, pady=20)
                return

            # Table header
            hdr = tk.Frame(table_inner, bg=S2); hdr.pack(fill="x", pady=(4,0))
            for col, w in zip(cols, widths):
                cell = tk.Frame(hdr, bg=S2, width=w, height=22)
                cell.pack(side="left", padx=1); cell.pack_propagate(False)
                tk.Label(cell, text=col, bg=S2, fg=C["label"],
                         font=("Courier New",8,"bold"), anchor="w").pack(
                         fill="both", expand=True, padx=3)

            # Group by month for visual separation
            cur_month = None
            for i, rec in enumerate(filtered):
                ts  = rec.get("ts", 0)
                d   = _dt.datetime.fromtimestamp(ts) if ts else None
                mo  = d.strftime("%B %Y") if d else ""

                # Month separator
                if mo != cur_month:
                    cur_month = mo
                    sep = tk.Frame(table_inner, bg=C["chrome"]); sep.pack(fill="x", pady=(6,0))
                    tk.Frame(sep, bg=C["cyan"], width=3).pack(side="left", fill="y")
                    # Month stats
                    mo_recs  = [r for r in filtered
                                if _dt.datetime.fromtimestamp(r.get("ts",1)).strftime("%B %Y")==mo
                                if r.get("action")=="SELL"]
                    mo_prof  = sum(r.get("profit_usdt",0) for r in mo_recs)
                    mo_pc    = C["green"] if mo_prof >= 0 else C["red"]
                    mo_frame = tk.Frame(sep, bg=C["chrome"]); mo_frame.pack(side="left", padx=8, pady=4)
                    tk.Label(mo_frame, text=mo, bg=C["chrome"], fg=C["cyan"],
                             font=("Courier New",9,"bold")).pack(side="left")
                    tk.Label(mo_frame, text=f"   {len(mo_recs)} trades",
                             bg=C["chrome"], fg=C["muted"],
                             font=("Courier New",8)).pack(side="left", padx=6)
                    if mo_recs:
                        tk.Label(mo_frame, text=f"P&L: ${mo_prof:+.4f}",
                                 bg=C["chrome"], fg=mo_pc,
                                 font=("Courier New",9,"bold")).pack(side="left")

                action = rec.get("action","?")
                tag    = rec.get("tag","?")
                pnl    = rec.get("pnl_pct",0.0)
                profit = rec.get("profit_usdt",0.0)
                ts_str = time.strftime("%m-%d  %H:%M:%S", time.localtime(ts))

                if action == "BUY" and tag == "ENTRY":
                    type_str = "● ENTRY"; color = C["green"]
                elif action == "BUY" and tag == "DCA":
                    type_str = "↓ DCA"; color = C["yellow"]
                elif action == "SELL" and tag == "LIMIT":
                    type_str = "✓ LIMIT SELL"
                    color = C["green"] if pnl >= 0 else C["red"]
                elif action == "SELL" and tag == "TRAIL":
                    type_str = "↑ TRAIL SELL"
                    color = C["green"] if pnl >= 0 else C["red"]
                else:
                    type_str = f"{action} {tag}"; color = C["text"]

                vals = [
                    ts_str, rec.get("coin","?"), type_str,
                    f"${rec.get('price',0):,.2f}",
                    f"${rec.get('usdt',0):,.2f}" if rec.get("usdt") else "—",
                    f"{pnl:+.2f}%" if action=="SELL" else "—",
                    f"${profit:+.2f}" if action=="SELL" else "—",
                    f"#{rec.get('dca_index',0)}",
                ]
                bg2 = SF if i % 2 == 0 else BG
                row = tk.Frame(table_inner, bg=bg2); row.pack(fill="x")
                lbl_refs = []
                for val, w in zip(vals, widths):
                    cell = tk.Frame(row, bg=bg2, width=w, height=20)
                    cell.pack(side="left", padx=1); cell.pack_propagate(False)
                    lbl = tk.Label(cell, text=val, bg=bg2, fg=color,
                                   font=("Courier New",8), anchor="w")
                    lbl.pack(fill="both", expand=True, padx=3)
                    lbl_refs.append(lbl)
                if action == "SELL":
                    lbl_refs[5].config(fg=C["green"] if pnl>=0    else C["red"])
                    lbl_refs[6].config(fg=C["green"] if profit>=0 else C["red"])

            # Totals footer
            if sells_f:
                foot = tk.Frame(table_inner, bg=C["chrome"]); foot.pack(fill="x", pady=(6,0))
                tk.Frame(foot, bg=C["orange"], width=3).pack(side="left", fill="y")
                fp = C["green"] if tot_prof>=0 else C["red"]
                tk.Label(foot, text=f"  PERIOD TOTAL", bg=C["chrome"],
                         fg=C["label"], font=("Courier New",8,"bold")).pack(side="left", padx=8, pady=5)
                tk.Label(foot, text=f"{len(sells_f)} trades",
                         bg=C["chrome"], fg=C["muted"],
                         font=("Courier New",8)).pack(side="left", padx=6)
                tk.Label(foot, text=f"WR {wr_f:.0f}%",
                         bg=C["chrome"], fg=C["green"] if wr_f>=50 else C["red"],
                         font=("Courier New",9,"bold")).pack(side="left", padx=6)
                tk.Label(foot, text=f"NET P&L:  ${tot_prof:+.4f} USDT",
                         bg=C["chrome"], fg=fp,
                         font=("Courier New",11,"bold")).pack(side="right", padx=16, pady=5)

        # Initial render + auto-apply on dropdown change
        for v in (filter_month, filter_year, filter_coin, filter_type):
            v.trace_add("write", lambda *a: _rebuild())

        _rebuild()

    # ── SUMMARY tab ───────────────────────────────────────────────────────
    def _build_summary(self):
        records = self._read_history()
        state   = self._read_trade_state()
        inner   = self._scrollable(self._content)

        # Build stats
        stats = {}
        total_profit = 0.0
        for rec in records:
            coin = rec.get("coin", "?")
            if coin not in stats:
                stats[coin] = {"entries": 0, "dcas": 0, "sells": 0,
                               "wins": 0, "losses": 0, "total_pnl": 0.0,
                               "total_profit": 0.0, "best": None, "worst": None}
            s = stats[coin]
            if rec.get("action") == "BUY":
                if rec.get("tag") == "ENTRY": s["entries"] += 1
                else: s["dcas"] += 1
            elif rec.get("action") == "SELL":
                s["sells"] += 1
                pnl    = rec.get("pnl_pct", 0.0)
                profit = rec.get("profit_usdt", 0.0)
                s["total_pnl"]    += pnl
                s["total_profit"] += profit
                total_profit      += profit
                if pnl >= 0: s["wins"] += 1
                else:        s["losses"] += 1
                if s["best"]  is None or pnl > s["best"]:  s["best"]  = pnl
                if s["worst"] is None or pnl < s["worst"]: s["worst"] = pnl

        total_sells = sum(s["sells"] for s in stats.values()) if stats else 0
        total_wins  = sum(s["wins"]  for s in stats.values()) if stats else 0
        overall_wr  = (total_wins / total_sells * 100) if total_sells else 0.0
        open_count  = sum(1 for v in state.values() if v.get("in_trade"))
        open_profit = 0.0
        if self._hub._client:
            for coin, ts in state.items():
                if ts.get("in_trade"):
                    try:
                        cur = self._hub._client.get_price(coin)
                        avg = ts.get("avg_cost", 0)
                        spent = ts.get("total_usdt_spent", 0)
                        if avg > 0: open_profit += spent * ((cur - avg) / avg)
                    except: pass

        # ── Top KPI cards ─────────────────────────────────────────────────
        tk.Label(inner, text="  PERFORMANCE SUMMARY",
                 bg=C["bg"], fg=C["purple"], font=F["hdr"]).pack(anchor="w", padx=6, pady=(10,6))

        kpi_frame = tk.Frame(inner, bg=C["bg"])
        kpi_frame.pack(fill="x", padx=6, pady=(0,10))

        def _kpi_card(parent, label, value, sub, color):
            card = tk.Frame(parent, bg=C["surface"], padx=14, pady=8)
            card.pack(side="left", fill="x", expand=True, padx=(0,4))
            tk.Label(card, text=label, bg=C["surface"],
                     fg=C["muted"], font=F["xs"]).pack(anchor="w")
            tk.Label(card, text=value, bg=C["surface"],
                     fg=color, font=("Courier New",  8, "bold")).pack(anchor="w", pady=(2,0))
            if sub:
                tk.Label(card, text=sub, bg=C["surface"],
                         fg=C["muted"], font=("Courier New",  8)).pack(anchor="w")

        p_col = C["green"] if total_profit >= 0 else C["red"]
        o_col = C["green"] if open_profit  >= 0 else C["red"]
        w_col = C["green"] if overall_wr   >= 50 else C["red"]

        _kpi_card(kpi_frame, "CLOSED TRADES",   str(total_sells),                   f"{total_wins} wins / {total_sells-total_wins} losses", C["cyan"])
        _kpi_card(kpi_frame, "WIN RATE",         f"{overall_wr:.1f}%",              f"{total_wins}/{total_sells} trades",                   w_col)
        _kpi_card(kpi_frame, "REALISED P&L",     f"${total_profit:+.4f}",           "USDT net closed",                                      p_col)
        _kpi_card(kpi_frame, "UNREALISED P&L",   f"${open_profit:+.4f}",            f"{open_count} open position{'s' if open_count!=1 else ''}",  o_col)

        if not stats:
            tk.Label(inner, text="  No completed trades yet — open positions shown above.",
                     bg=C["bg"], fg=C["muted"], font=F["sm"]).pack(anchor="w", padx=14, pady=10)
            return

        # ── Per-coin breakdown table ───────────────────────────────────────
        _hairline(inner, C["border2"]).pack(fill="x", padx=6, pady=(4,6))
        tk.Label(inner, text="  PER-COIN BREAKDOWN",
                 bg=C["bg"], fg=C["label"], font=F["xs"]).pack(anchor="w", padx=6, pady=(0,4))

        cols   = ["COIN", "TRADES",  "WIN %",  "AVG P&L",
                  "REALISED",  "BEST TRADE", "WORST TRADE", "DCA EVENTS"]
        widths = [48,      95,        80,       90,
                  110,      95,         95,        90]
        self._header_row(inner, cols, widths)

        for i, (coin, s) in enumerate(stats.items()):
            color    = COIN_COLORS[i % len(COIN_COLORS)]
            win_rate = (s["wins"] / s["sells"] * 100) if s["sells"] else 0.0
            avg_pnl  = (s["total_pnl"] / s["sells"]) if s["sells"] else 0.0
            w_r_col  = C["green"] if win_rate >= 50 else C["red"]
            p_c      = C["green"] if s["total_profit"] >= 0 else C["red"]
            vals = [
                coin,
                f"{s['sells']} trades",
                f"{win_rate:.1f}%",
                f"{avg_pnl:+.2f}%",
                f"${s['total_profit']:+.4f}",
                f"{s['best']:+.2f}%"  if s["best"]  is not None else "—",
                f"{s['worst']:+.2f}%" if s["worst"] is not None else "—",
                f"{s['dcas']} DCA{'s' if s['dcas']!=1 else ''}",
            ]
            row, labels = self._data_row(inner, vals, widths, color=color,
                                         tag="alt" if i % 2 else None)
            labels[2].config(fg=w_r_col)
            labels[4].config(fg=p_c)
            if s["best"]  is not None: labels[5].config(fg=C["green"])
            if s["worst"] is not None: labels[6].config(fg=C["red"] if s["worst"] < 0 else C["green"])

    # ── PORTFOLIO CALCULATOR tab ─────────────────────────────────────────
    def _build_calculator(self):
        import json, time as _time
        CALC_FILE = HUB_DIR / "portfolio_calc.json"

        def _load():
            try:
                if CALC_FILE.exists():
                    with open(CALC_FILE) as f: return json.load(f)
            except: pass
            return {"investors":[{"name":"Me","capital":1000.0,"joined_ts":0.0}],
                    "trades":[],"withdrawals":[]}

        def _save(d):
            try:
                with open(CALC_FILE,"w") as f: json.dump(d,f,indent=2)
            except: pass

        data = _load()
        for inv in data.get("investors",[]):
            if "joined_ts" not in inv: inv["joined_ts"] = 0.0

        BG=C["bg"]; SF=C["surface"]; S2=C["surface2"]; CR=C["chrome"]
        IC=[C["cyan"],C["green"],C["yellow"],C["purple"],C["orange"]]
        MF=("Courier New",9); BF=("Courier New",9,"bold")
        HF=("Courier New",8); HBF=("Courier New",8,"bold")

        records   = self._read_history()
        sells     = [r for r in records if r.get("action")=="SELL"]
        bot_prof  = sum(r.get("profit_usdt",0.0) for r in sells)
        bot_n     = len(sells)
        wr        = sum(1 for r in sells if r.get("pnl_pct",0)>=0)/max(bot_n,1)*100

        # ── scrollable canvas ─────────────────────────────────────────────
        outer = tk.Frame(self._content, bg=BG)
        outer.pack(fill="both", expand=True)
        canvas = tk.Canvas(outer, bg=BG, highlightthickness=0)
        vsb = DarkScrollbar(outer, command=canvas.yview)
        canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        inner = tk.Frame(canvas, bg=BG)
        cwin  = canvas.create_window((0,0), window=inner, anchor="nw")
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfig(cwin, width=e.width))

        def _sep():
            tk.Frame(inner, bg=C["border2"], height=1).pack(fill="x", padx=12, pady=(10,4))

        def _sec_hdr(title, sub, color):
            _sep()
            row = tk.Frame(inner, bg=BG); row.pack(fill="x", padx=12, pady=(0,6))
            tk.Label(row, text=title, bg=BG, fg=color,
                     font=BF).pack(side="left")
            tk.Label(row, text=f"  {sub}", bg=BG, fg=C["muted"],
                     font=HF).pack(side="left")

        # ═══════════════════════════════════════
        # HEADER BAR
        # ═══════════════════════════════════════
        hb = tk.Frame(inner, bg=CR); hb.pack(fill="x")
        tk.Frame(hb, bg=C["orange"], width=4).pack(side="left", fill="y")
        lc = tk.Frame(hb, bg=CR); lc.pack(side="left", padx=12, pady=8)
        tk.Label(lc, text="PORTFOLIO CALCULATOR", bg=CR, fg=C["orange"],
                 font=("Courier New",12,"bold")).pack(anchor="w")
        tk.Label(lc, text="Profit split by capital & join date", bg=CR,
                 fg=C["muted"], font=HF).pack(anchor="w")
        rc = tk.Frame(hb, bg=CR); rc.pack(side="right", padx=12, pady=8)
        for lbl,val,col in [
            ("BOT PROFIT", f"${bot_prof:+.4f}", C["green"] if bot_prof>=0 else C["red"]),
            ("TRADES",     str(bot_n),           C["cyan"]),
            ("WIN RATE",   f"{wr:.1f}%",         C["green"]),
        ]:
            f=tk.Frame(rc,bg=CR); f.pack(side="left",padx=10)
            tk.Label(f,text=lbl,bg=CR,fg=C["muted"],font=("Courier New",7)).pack(anchor="w")
            tk.Label(f,text=val,bg=CR,fg=col,font=("Courier New",11,"bold")).pack(anchor="w")

        # ═══════════════════════════════════════
        # INVESTORS
        # ═══════════════════════════════════════
        _sec_hdr("INVESTORS","Capital & join date determine each investor's share",C["cyan"])

        inv_frame    = tk.Frame(inner, bg=BG); inv_frame.pack(fill="x", padx=12)
        investor_rows = []

        def _render_investors():
            for w in inv_frame.winfo_children(): w.destroy()
            investor_rows.clear()
            investors = data["investors"]
            total_cap = sum(max(i.get("capital",0),0) for i in investors) or 1.0

            # Header
            hdr = tk.Frame(inv_frame, bg=S2); hdr.pack(fill="x", pady=(0,1))
            for t,w in [("#",3),("NAME",20),("CAPITAL $",14),("JOINED (YYYY-MM-DD)",22),("SHARE",8),(" ",4)]:
                tk.Label(hdr,text=t,bg=S2,fg=C["label"],font=HBF,
                         width=w,anchor="w").pack(side="left",padx=4,pady=3)

            for idx,inv in enumerate(investors):
                inv_col = IC[idx % len(IC)]
                bg2     = SF if idx%2==0 else S2
                row     = tk.Frame(inv_frame, bg=bg2)
                row.pack(fill="x", pady=1)

                # colour stripe
                tk.Frame(row, bg=inv_col, width=3).pack(side="left", fill="y")

                nv = tk.StringVar(value=inv.get("name",f"Investor {idx+1}"))
                cv = tk.StringVar(value=str(inv.get("capital",1000.0)))
                jv = tk.StringVar(value=_time.strftime("%Y-%m-%d",
                     _time.localtime(inv.get("joined_ts",0) or _time.time())))
                investor_rows.append((nv,cv,jv))

                share = inv.get("capital",0)/total_cap*100
                tk.Label(row,text=str(idx+1),bg=bg2,fg=C["muted"],
                         font=MF,width=3,anchor="w").pack(side="left",padx=4,pady=3)
                tk.Entry(row,textvariable=nv,bg=S2,fg=inv_col,font=BF,
                         relief="flat",width=20,insertbackground=C["cyan"],
                         bd=1,highlightthickness=1,highlightbackground=inv_col,
                         highlightcolor=inv_col).pack(side="left",padx=4,pady=3)
                tk.Entry(row,textvariable=cv,bg=S2,fg=C["text"],font=MF,
                         relief="flat",width=14,insertbackground=C["cyan"],
                         bd=1,highlightthickness=1,highlightbackground=C["border"],
                         highlightcolor=C["cyan"]).pack(side="left",padx=4,pady=3)
                tk.Entry(row,textvariable=jv,bg=S2,fg=C["text"],font=MF,
                         relief="flat",width=22,insertbackground=C["cyan"],
                         bd=1,highlightthickness=1,highlightbackground=C["border"],
                         highlightcolor=C["cyan"]).pack(side="left",padx=4,pady=3)
                tk.Label(row,text=f"{share:.1f}%",bg=bg2,fg=inv_col,
                         font=BF,width=8,anchor="w").pack(side="left",padx=4)
                def _del(i=idx):
                    if len(data["investors"])>1:
                        data["investors"].pop(i); _save(data); _recalc()
                NeonButton(row,"✕",C["red"],command=_del,
                           btn_w=26,btn_h=20).pack(side="left",padx=4,pady=3)

        def _add_investor():
            data["investors"].append({"name":f"Investor {len(data['investors'])+1}",
                                       "capital":1000.0,"joined_ts":_time.time()})
            _save(data); _recalc()

        def _save_investors():
            import datetime
            for idx,(nv,cv,jv) in enumerate(investor_rows):
                try:
                    data["investors"][idx]["name"]    = nv.get().strip() or f"Investor {idx+1}"
                    data["investors"][idx]["capital"] = float(cv.get())
                    try:
                        dt = datetime.datetime.strptime(jv.get().strip(),"%Y-%m-%d")
                        data["investors"][idx]["joined_ts"] = dt.timestamp()
                    except: pass
                except: pass
            _save(data); _recalc()
            sl.config(text="✓ Saved",fg=C["green"])
            inner.after(2000,lambda: sl.config(text=""))

        _render_investors()
        ab = tk.Frame(inner,bg=BG); ab.pack(anchor="w",padx=12,pady=(6,0))
        NeonButton(ab,"+ ADD INVESTOR",C["cyan"],command=_add_investor,
                   btn_w=130,btn_h=24).pack(side="left",padx=(0,6))
        NeonButton(ab,"SAVE",C["green"],command=_save_investors,
                   btn_w=60,btn_h=24).pack(side="left")
        sl = tk.Label(ab,text="",bg=BG,fg=C["green"],font=HF)
        sl.pack(side="left",padx=8)
        tk.Label(ab,text="JOINED format: YYYY-MM-DD",bg=BG,fg=C["muted"],
                 font=HF).pack(side="right",padx=12)

        # ═══════════════════════════════════════
        # TRADE LOG
        # ═══════════════════════════════════════
        _sec_hdr("TRADE LOG","Each trade credited only to investors active at trade time",C["green"])

        imp_lbl = tk.Label(inner,text="",bg=BG,fg=C["muted"],font=HF)

        def _auto_import():
            existing={t.get("ts") for t in data.get("trades",[])}
            added=0
            for rec in records:
                if rec.get("action")=="SELL":
                    ts=rec.get("ts",0)
                    if ts not in existing:
                        active=[i.get("name") for i in data["investors"]
                                if i.get("joined_ts",0)<=ts]
                        data.setdefault("trades",[]).append({
                            "ts":ts,
                            "label":f"{rec.get('coin','BTC')} {rec.get('tag','SELL')}",
                            "profit":rec.get("profit_usdt",0.0),
                            "active_investors":active})
                        existing.add(ts); added+=1
            if added:
                _save(data); _recalc()
                imp_lbl.config(text=f"✓ {added} trade(s) imported",fg=C["green"])
            else:
                imp_lbl.config(text="Already up to date",fg=C["muted"])

        tl_box = tk.Frame(inner,bg=SF); tl_box.pack(fill="x",padx=12,pady=4)
        # Left: import
        il=tk.Frame(tl_box,bg=SF); il.pack(side="left",padx=12,pady=8)
        tk.Label(il,text="FROM BOT",bg=SF,fg=C["muted"],font=("Courier New",7)).pack(anchor="w")
        NeonButton(il,"IMPORT FROM BOT",C["green"],command=_auto_import,
                   btn_w=145,btn_h=26).pack(anchor="w",pady=(4,0))
        imp_lbl.pack(in_=il,anchor="w")

        tk.Frame(tl_box,bg=C["border2"],width=1).pack(side="left",fill="y",padx=8)

        # Right: manual
        ml=tk.Frame(tl_box,bg=SF); ml.pack(side="left",padx=4,pady=8)
        tk.Label(ml,text="ADD MANUALLY",bg=SF,fg=C["muted"],font=("Courier New",7)).pack(anchor="w")
        mf=tk.Frame(ml,bg=SF); mf.pack(anchor="w",pady=(4,0))
        mlv=tk.StringVar(value="Trade"); mpv=tk.StringVar(value="0.00")
        tk.Label(mf,text="Label:",bg=SF,fg=C["label"],font=HF).pack(side="left")
        tk.Entry(mf,textvariable=mlv,width=14,bg=S2,fg=C["text"],font=MF,
                 relief="flat",insertbackground=C["cyan"]).pack(side="left",padx=4)
        tk.Label(mf,text="Profit $:",bg=SF,fg=C["label"],font=HF).pack(side="left")
        tk.Entry(mf,textvariable=mpv,width=10,bg=S2,fg=C["text"],font=MF,
                 relief="flat",insertbackground=C["cyan"]).pack(side="left",padx=4)
        def _add_manual():
            try:
                profit=float(mpv.get()); label=mlv.get().strip() or "Trade"
                now=_time.time()
                active=[i.get("name") for i in data["investors"] if i.get("joined_ts",0)<=now]
                data.setdefault("trades",[]).append({"ts":now,"label":label,
                    "profit":profit,"active_investors":active})
                _save(data); _recalc()
                imp_lbl.config(text="✓ Added",fg=C["green"])
            except Exception as e:
                imp_lbl.config(text=f"Error: {e}",fg=C["red"])
        NeonButton(mf,"+ ADD",C["yellow"],command=_add_manual,
                   btn_w=70,btn_h=24).pack(side="left",padx=6)

        # ═══════════════════════════════════════
        # WITHDRAWALS
        # ═══════════════════════════════════════
        _sec_hdr("WITHDRAWALS","Record profit taken out — capital remains in pool",C["yellow"])

        wb=tk.Frame(inner,bg=SF); wb.pack(fill="x",padx=12,pady=4)
        wf=tk.Frame(wb,bg=SF); wf.pack(side="left",padx=12,pady=8)
        wiv=tk.StringVar(); wav=tk.StringVar(value="0.00"); wnv=tk.StringVar(value="Monthly withdrawal")
        names=[i.get("name","?") for i in data["investors"]]
        wiv.set(names[0] if names else "")
        tk.Label(wf,text="INVESTOR",bg=SF,fg=C["muted"],font=("Courier New",7)).pack(anchor="w")
        wm=tk.OptionMenu(wf,wiv,*(names if names else ["—"]))
        wm.config(bg=S2,fg=C["text"],font=MF,relief="flat",
                  activebackground=S2,highlightthickness=0,width=14)
        wm["menu"].config(bg=S2,fg=C["text"],font=MF)
        wm.pack(anchor="w",pady=(4,0))
        tk.Frame(wb,bg=C["border2"],width=1).pack(side="left",fill="y",padx=8)
        af=tk.Frame(wb,bg=SF); af.pack(side="left",padx=4,pady=8)
        tk.Label(af,text="AMOUNT & NOTE",bg=SF,fg=C["muted"],font=("Courier New",7)).pack(anchor="w")
        ar=tk.Frame(af,bg=SF); ar.pack(anchor="w",pady=(4,0))
        tk.Label(ar,text="$",bg=SF,fg=C["label"],font=HF).pack(side="left")
        tk.Entry(ar,textvariable=wav,width=10,bg=S2,fg=C["text"],font=MF,
                 relief="flat",insertbackground=C["cyan"]).pack(side="left",padx=4)
        tk.Label(ar,text="Note:",bg=SF,fg=C["label"],font=HF).pack(side="left",padx=(8,0))
        tk.Entry(ar,textvariable=wnv,width=22,bg=S2,fg=C["text"],font=MF,
                 relief="flat",insertbackground=C["cyan"]).pack(side="left",padx=4)
        wl=tk.Label(wb,text="",bg=SF,fg=C["green"],font=HF)
        def _add_wd():
            try:
                amt=float(wav.get())
                data.setdefault("withdrawals",[]).append({"ts":_time.time(),
                    "investor":wiv.get(),"amount":amt,"note":wnv.get()})
                _save(data); _recalc()
                wl.config(text=f"✓ ${amt:.2f} recorded",fg=C["green"])
            except Exception as e:
                wl.config(text=f"Error: {e}",fg=C["red"])
        NeonButton(af,"RECORD",C["yellow"],command=_add_wd,
                   btn_w=90,btn_h=26).pack(anchor="w",pady=(6,0))
        wl.pack(in_=af,anchor="w")

        # ═══════════════════════════════════════
        # RESULTS (rebuilt on every change)
        # ═══════════════════════════════════════
        rf = tk.Frame(inner,bg=BG); rf.pack(fill="x",padx=12,pady=(8,12))

        def _recalc():
            for w in rf.winfo_children(): w.destroy()
            _render_investors()

            investors   = data.get("investors",[])
            trades      = data.get("trades",[])
            withdrawals = data.get("withdrawals",[])
            total_cap   = sum(max(i.get("capital",0),0) for i in investors) or 1.0
            total_prof  = sum(t.get("profit",0) for t in trades)

            # Per-investor gross profit (only from trades after join)
            inv_gross = {i.get("name","?"): 0.0 for i in investors}
            for trade in trades:
                p   = trade.get("profit",0.0)
                ts  = trade.get("ts",0)
                act = [i for i in investors if i.get("joined_ts",0)<=ts]
                if not act: continue
                ac  = sum(max(i.get("capital",0),0) for i in act) or 1.0
                for i in act:
                    n = i.get("name","?")
                    inv_gross[n] = inv_gross.get(n,0.0) + p*(i.get("capital",0)/ac)

            inv_data=[]
            for idx,inv in enumerate(investors):
                name  = inv.get("name","?")
                cap   = inv.get("capital",0.0)
                gross = inv_gross.get(name,0.0)
                wd    = sum(w.get("amount",0) for w in withdrawals if w.get("investor")==name)
                net   = gross-wd
                joined= _time.strftime("%Y-%m-%d",_time.localtime(inv.get("joined_ts",0) or 0))
                inv_data.append({"name":name,"capital":cap,"gross":gross,
                                  "wd":wd,"net":net,"bal":cap+net,
                                  "joined":joined,"col":IC[idx%len(IC)]})

            # ── Investor cards ─────────────────────────────────────────────
            tk.Frame(rf,bg=C["border2"],height=1).pack(fill="x",pady=(0,8))
            tk.Label(rf,text="INVESTOR BREAKDOWN",bg=BG,fg=C["orange"],
                     font=("Courier New",9,"bold")).pack(anchor="w",pady=(0,8))

            cards=tk.Frame(rf,bg=BG); cards.pack(fill="x",pady=(0,10))
            for inv in inv_data:
                col=inv["col"]
                card=tk.Frame(cards,bg=SF); card.pack(side="left",fill="x",
                              expand=True,padx=(0,6),ipadx=10,ipady=8)
                tk.Frame(card,bg=col,height=3).pack(fill="x")
                tk.Label(card,text=inv["name"],bg=SF,fg=col,
                         font=BF).pack(anchor="w",padx=10,pady=(8,0))
                tk.Label(card,text=f"Joined {inv['joined']}",bg=SF,fg=C["muted"],
                         font=("Courier New",7)).pack(anchor="w",padx=10,pady=(0,4))
                tk.Frame(card,bg=C["border"],height=1).pack(fill="x",padx=10)
                for lbl,val,vc in [
                    ("Capital",       f"${inv['capital']:,.2f}",     C["text"]),
                    ("Gross Profit",  f"${inv['gross']:+.4f}",       C["green"] if inv["gross"]>=0 else C["red"]),
                    ("Withdrawn",     f"-${inv['wd']:,.4f}",         C["yellow"] if inv["wd"]>0 else C["muted"]),
                    ("Net Remaining", f"${inv['net']:+.4f}",         C["green"] if inv["net"]>=0 else C["red"]),
                    ("Total Balance", f"${inv['bal']:,.4f}",         col),
                ]:
                    r=tk.Frame(card,bg=SF); r.pack(fill="x",padx=10,pady=1)
                    tk.Label(r,text=lbl,bg=SF,fg=C["muted"],font=HF,
                             width=14,anchor="w").pack(side="left")
                    tk.Label(r,text=val,bg=SF,fg=vc,
                             font=("Courier New",10,"bold"),anchor="w").pack(side="left")

            # ── Totals bar ─────────────────────────────────────────────────
            tot_wd  = sum(i["wd"]  for i in inv_data)
            tot_net = sum(i["net"] for i in inv_data)
            tot_bal = sum(i["bal"] for i in inv_data)

            tb=tk.Frame(rf,bg=CR); tb.pack(fill="x",pady=(0,10))
            tk.Frame(tb,bg=C["orange"],width=4).pack(side="left",fill="y")
            for lbl,val,col in [
                ("TOTAL CAPITAL",   f"${total_cap:,.2f}",    C["text"]),
                ("TOTAL PROFIT",    f"${total_prof:+.4f}",   C["green"] if total_prof>=0 else C["red"]),
                ("TOTAL WITHDRAWN", f"${tot_wd:,.4f}",       C["yellow"]),
                ("NET IN ACCOUNT",  f"${tot_net:+.4f}",      C["green"] if tot_net>=0 else C["red"]),
                ("TOTAL BALANCE",   f"${tot_bal:,.4f}",      C["cyan"]),
            ]:
                f=tk.Frame(tb,bg=CR); f.pack(side="left",fill="x",expand=True,padx=1)
                tk.Label(f,text=lbl,bg=CR,fg=C["muted"],font=("Courier New",7)).pack(anchor="w",padx=10,pady=(6,0))
                tk.Label(f,text=val,bg=CR,fg=col,font=("Courier New",11,"bold")).pack(anchor="w",padx=10,pady=(0,6))

            # ── Trade log table ────────────────────────────────────────────
            if trades:
                tk.Label(rf,text="TRADE LOG",bg=BG,fg=C["label"],
                         font=("Courier New",9,"bold")).pack(anchor="w",pady=(4,4))

                # Header
                thdr=tk.Frame(rf,bg=S2); thdr.pack(fill="x")
                inv_names=[i["name"] for i in inv_data]
                for t,w in ([("DATE",16),("LABEL",20),("TOTAL $",14)]+
                             [(n[:12],14) for n in inv_names]+[("",4)]):
                    tk.Label(thdr,text=t,bg=S2,fg=C["label"],font=HBF,
                             width=w,anchor="w").pack(side="left",padx=3,pady=3)

                for ti,trade in enumerate(sorted(trades,key=lambda x:x.get("ts",0))):
                    bg2=SF if ti%2==0 else S2
                    trow=tk.Frame(rf,bg=bg2); trow.pack(fill="x")
                    profit=trade.get("profit",0.0)
                    ts2=trade.get("ts",0)
                    ts_s=_time.strftime("%m-%d %H:%M",_time.localtime(ts2))
                    act=[i for i in investors if i.get("joined_ts",0)<=ts2]
                    ac=sum(max(i.get("capital",0),0) for i in act) or 1.0
                    pc=C["green"] if profit>=0 else C["red"]
                    for val,w,col in ([
                        (ts_s,16,C["muted"]),
                        (trade.get("label","?"),20,C["text"]),
                        (f"${profit:+.4f}",14,pc),
                    ]+[(
                        f"${profit*(next((i.get('capital',0) for i in investors if i.get('name')==inv['name']),0)/ac):+.4f}"
                        if any(i.get("name")==inv["name"] and i.get("joined_ts",0)<=ts2 for i in investors)
                        else "—",
                        14,
                        pc if any(i.get("name")==inv["name"] and i.get("joined_ts",0)<=ts2 for i in investors)
                        else C["muted"]
                    ) for inv in inv_data]+[("",4,BG)]):
                        tk.Label(trow,text=val,bg=bg2,fg=col,font=HF,
                                 width=w,anchor="w").pack(side="left",padx=3,pady=2)
                    def _dt(i=ti):
                        st=sorted(data["trades"],key=lambda x:x.get("ts",0))
                        if i<len(st): data["trades"].remove(st[i])
                        _save(data); _recalc()
                    NeonButton(trow,"✕",C["red"],command=_dt,
                               btn_w=24,btn_h=18).pack(side="left",padx=2,pady=2)

                # Totals row
                tft=tk.Frame(rf,bg=CR); tft.pack(fill="x",pady=(1,8))
                tk.Frame(tft,bg=C["orange"],width=4).pack(side="left",fill="y")
                fc=C["green"] if total_prof>=0 else C["red"]
                for val,w,col in ([
                    ("TOTAL",16,C["label"]),("",20,C["label"]),(f"${total_prof:+.4f}",14,fc),
                ]+[(f"${inv_gross.get(i['name'],0):+.4f}",14,fc) for i in inv_data]+[("",4,CR)]):
                    tk.Label(tft,text=val,bg=CR,fg=col,font=HBF,
                             width=w,anchor="w").pack(side="left",padx=3,pady=4)

            # ── Withdrawal log ─────────────────────────────────────────────
            if withdrawals:
                tk.Label(rf,text="WITHDRAWAL LOG",bg=BG,fg=C["yellow"],
                         font=("Courier New",9,"bold")).pack(anchor="w",pady=(8,4))
                whdr=tk.Frame(rf,bg=S2); whdr.pack(fill="x")
                for t,w in [("DATE",16),("INVESTOR",20),("AMOUNT",14),("NOTE",30)]:
                    tk.Label(whdr,text=t,bg=S2,fg=C["label"],font=HBF,
                             width=w,anchor="w").pack(side="left",padx=3,pady=3)
                for wi,wd in enumerate(withdrawals):
                    bg2=SF if wi%2==0 else S2
                    wrow=tk.Frame(rf,bg=bg2); wrow.pack(fill="x")
                    ts_s=_time.strftime("%m-%d %H:%M",_time.localtime(wd.get("ts",0)))
                    inv_n=wd.get("investor","?")
                    inv_c=IC[next((i for i,x in enumerate(investors) if x.get("name")==inv_n),0)%len(IC)]
                    for val,w,col in [
                        (ts_s,16,C["muted"]),
                        (inv_n,20,inv_c),
                        (f"-${wd.get('amount',0):,.4f}",14,C["yellow"]),
                        (wd.get("note",""),30,C["muted"]),
                    ]:
                        tk.Label(wrow,text=val,bg=bg2,fg=col,font=HF,
                                 width=w,anchor="w").pack(side="left",padx=3,pady=2)

        _recalc()

    def _refresh(self):
        # Update KPI strip
        records   = self._read_history()
        state     = self._read_trade_state()
        sells     = [r for r in records if r.get("action") == "SELL"]
        wins      = [r for r in sells if r.get("pnl_pct", 0) >= 0]
        open_pos  = sum(1 for v in state.values() if v.get("in_trade"))
        net_profit= sum(r.get("profit_usdt", 0) for r in sells)
        win_rate  = (len(wins) / len(sells) * 100) if sells else 0.0
        best      = max((r.get("pnl_pct", 0) for r in sells), default=None)
        worst     = min((r.get("pnl_pct", 0) for r in sells), default=None)

        self._kpi_total_trades.config(text=str(len(sells)))
        self._kpi_win_rate.config(
            text=f"{win_rate:.1f}%" if sells else "—",
            fg=C["green"] if win_rate >= 50 else C["red"])
        self._kpi_total_pnl.config(
            text=f"${net_profit:+.2f}" if sells else "—",
            fg=C["green"] if net_profit >= 0 else C["red"])
        self._kpi_open_pos.config(text=str(open_pos),
            fg=C["yellow"] if open_pos else C["muted"])
        self._kpi_best_trade.config(
            text=f"{best:+.2f}%" if best is not None else "—")
        self._kpi_worst_trade.config(
            text=f"{worst:+.2f}%" if worst is not None else "—",
            fg=C["red"] if worst is not None and worst < 0 else C["muted"])

        self._switch_tab(self._active_tab.get())
        self._last_lbl.config(text=f"Refreshed {time.strftime('%H:%M:%S')}")
        self._status_lbl.config(text=f"File: {self.HISTORY_PATH}  ·  auto-refresh 15s")
        if self._after_id:
            self.after_cancel(self._after_id)
        self._after_id = self.after(15000, self._refresh)

    def _on_close(self):
        if self._after_id:
            try: self.after_cancel(self._after_id)
            except: pass
        self.destroy()



# ─────────────────────────────────────────────────────────────────────────────
# Candlestick Chart Window  — with integrated Trade Panel
# ─────────────────────────────────────────────────────────────────────────────
class CandlestickChart(tk.Toplevel):
    """
    Institutional-grade chart + right-side trade execution panel.

    Chart features:
      • OHLC candlesticks + volume bars
      • AI HIGH / LOW boundary overlays (from boundaries.json)
      • Avg cost line when in trade
      • Take-profit line (draggable via panel)
      • Crosshair hover with OHLCV tooltip
      • Timeframe switcher: 1H / 4H / 1D / 3D / 1W
      • Auto-refresh every 30 seconds

    Trade Panel (right side):
      • Live price + P&L display
      • Market BUY with USDT amount
      • Market SELL ALL button
      • Manual DCA (add to position)
      • Take Profit price input → draws TP line on chart
      • Limit order at specific price
      • Current position summary
    """

    TF_MAP = {
        "1H":  "1h",    # 80 x 1h  = ~3 days
        "4H":  "4h",    # 80 x 4h  = ~13 days
        "1D":  "1d",    # 80 x 1d  = ~2.5 months
        "3D":  "3d",    # 80 x 3d  = ~8 months
        "1W":  "1w",    # 80 x 1w  = ~18 months
        "1M":  "1M",    # 80 x 1M  = ~6.5 years  (Binance monthly candle)
        "1Y":  "1M",    # 500 x 1M = all available monthly history
    }
    TF_LIMIT = {
        "1H":  80,
        "4H":  80,
        "1D":  80,
        "3D":  80,
        "1W":  80,
        "1M":  80,    # 80 monthly candles ≈ 6.5 years
        "1Y":  500,   # max monthly candles Binance allows ≈ all history
    }
    CANDLE_LIMIT = 80
    PANEL_W      = 280   # right trade panel width

    def __init__(self, parent, coin: str, color: str, client, settings: dict,
                 is_futures: bool = False):
        super().__init__(parent)
        self._coin       = coin
        self._color      = color
        self._client     = client
        self._settings   = settings
        # Create a dedicated chart client so kline fetches don't compete
        # with the trainer or thinker using the shared hub client.
        # Falls back to the shared client if a new one can't be created.
        self._chart_client = client   # use the hub's client directly
        self._is_futures = is_futures   # True = futures chart, show SHORT panel
        self._tf         = "1D"
        self._candles    = []
        self._avg_cost   = 0.0
        self._in_trade   = False
        self._total_spent = 0.0
        self._boundaries = {}
        self._crosshair_x  = None
        self._after_id     = None   # 30s candle refresh timer
        self._price_after  = None   # 5s live price ticker
        self._live_price   = 0.0    # latest fetched price
        self._tp_price     = 0.0    # primary TP line (for chart display)
        self._limit_price    = 0.0  # armed limit buy price
        self._limit_order_id = 0    # Binance order ID for limit buy
        self._entry_price  = 0.0    # entry price anchor
        self._dca_index    = 0      # current DCA count
        self._dca_prices   = []     # DCA trigger levels
        self._profit_margin= 0.04   # TP profit margin
        self._tp_orders    = []     # multi-TP: list of {price, pct, label, placed}
        self._tp_stage_price = 0.0  # price staged via right-click for new TP
        self._lsell_price_var = None
        self._lsell_status    = None
        self._buy_preview     = None
        self._dca_preview     = None
        self._fib_enabled     = True
        self._fib_btn         = None
        self._ms_enabled      = False  # master SMC toggle
        self._ms_btn          = None
        self._smc_structure   = True   # BOS / CHoCH
        self._smc_liquidity   = True   # Equal Highs / Lows
        self._smc_ob          = True   # Order Blocks
        self._smc_sweeps      = True   # Liquidity Sweeps (stop hunts)
        self._smc_fvg         = True   # Fair Value Gaps (imbalances)
        self._smc_btns        = {}     # sub-toggle buttons
        self._tp_panel_frame  = None  # reference to TP orders panel for refresh

        self.title(f"{coin}  —  PowerTrader Chart")
        self.configure(bg=C["bg"])
        self.geometry("1240x660")
        self.minsize(860, 500)

        self._build()
        self._load_trade_state()
        self._load_boundaries()
        self._fetch_and_draw()
        self._start_price_ticker()

    def _make_chart_client(self, client, settings: dict, is_futures: bool):
        """
        Spin up a dedicated API client for chart kline fetches.
        This prevents the chart from competing with the trainer/thinker
        for the shared hub client connection.
        """
        try:
            from pt_credentials import load_credentials
            if is_futures:
                from pt_binance_futures import BinanceFuturesClient
                mode = settings.get("futures_mode", "demo")
                slot = "futures_demo" if mode == "demo" else "futures_live"
                ak, sk = load_credentials(
                    Path(os.environ.get("POWERTRADER_BASE_DIR", ".")),
                    slot=slot)
                c = BinanceFuturesClient(ak, sk, testnet=(mode == "demo"))
                del ak, sk
                return c
            else:
                from pt_binance import BinanceClient
                mode = settings.get("spot_mode", "live")
                slot = "spot_demo" if mode == "demo" else "spot_live"
                ak, sk = load_credentials(
                    Path(os.environ.get("POWERTRADER_BASE_DIR", ".")),
                    slot=slot)
                c = BinanceClient(ak, sk, testnet=(mode == "demo"))
                del ak, sk
                return c
        except Exception:
            return client   # fall back to shared client

    # ── UI Build ──────────────────────────────────────────────────────────
    def _build(self):
        # ── Top bar ───────────────────────────────────────────────────────
        topbar = tk.Frame(self, bg=C["chrome"], height=38)
        topbar.pack(fill="x")
        topbar.pack_propagate(False)

        tk.Frame(topbar, bg=self._color, width=4).pack(side="left", fill="y")
        tk.Label(topbar, text=f"  {self._coin}",
                 bg=C["chrome"], fg=self._color,
                 font=("Courier New",  8, "bold")).pack(side="left", padx=(6,16))

        self._tf_btns = {}
        for tf in self.TF_MAP:
            active = tf == self._tf
            btn = NeonButton(topbar, tf,
                             C["cyan"] if active else C["muted"],
                             command=lambda t=tf: self._switch_tf(t),
                             btn_w=46, btn_h=26)
            btn.pack(side="left", padx=2, pady=5)
            self._tf_btns[tf] = btn

        # Right side: FIB toggle + refresh button + status dot + OHLCV label
        NeonButton(topbar, "REFRESH", C["muted"],
                   command=self._fetch_and_draw,
                   btn_w=70, btn_h=24).pack(side="right", padx=6, pady=6)

        def _toggle_fib():
            self._fib_enabled = not self._fib_enabled
            col = C["orange"] if self._fib_enabled else C["muted"]
            self._fib_btn._color = col
            self._fib_btn._draw()
            self._draw()

        self._fib_btn = NeonButton(topbar, "FIB", C["orange"],
                                   command=_toggle_fib,
                                   btn_w=46, btn_h=26)
        self._fib_btn.pack(side="right", padx=2, pady=5)

        def _toggle_ms():
            self._ms_enabled = not self._ms_enabled
            col = "#00AAFF" if self._ms_enabled else C["muted"]
            self._ms_btn._color = col
            self._ms_btn._draw()
            # Show/hide sub-toggle frame
            if self._ms_enabled:
                smc_bar.pack(side="right", padx=0)
            else:
                smc_bar.pack_forget()
            self._draw()

        self._ms_btn = NeonButton(topbar, "SMC", C["muted"], command=_toggle_ms,
                                  btn_w=46, btn_h=26)
        self._ms_btn.pack(side="right", padx=2, pady=5)

        # Sub-toggles (shown when SMC is ON)
        smc_bar = tk.Frame(topbar, bg=C["chrome"])
        for sub_key, sub_lbl, sub_col, attr in [
            ("STR", "STR", "#00FF88",  "_smc_structure"),
            ("LIQ", "LIQ", "#CC88FF",  "_smc_liquidity"),
            ("OB",  "OB",  "#FF8844",  "_smc_ob"),
            ("SW",  "SW",  "#FF4488",  "_smc_sweeps"),
            ("FVG", "FVG", "#44DDFF",  "_smc_fvg"),
        ]:
            def _make_sub(a=attr, lbl=sub_lbl, col=sub_col):
                def _toggle():
                    setattr(self, a, not getattr(self, a))
                    active = getattr(self, a)
                    b._color = col if active else C["muted"]
                    b._draw()
                    self._draw()
                return _toggle
            b = NeonButton(smc_bar, sub_lbl, sub_col, command=_make_sub(),
                           btn_w=38, btn_h=22)
            b.pack(side="right", padx=1, pady=7)
            self._smc_btns[sub_key] = b
        # Don't pack smc_bar yet — shown on SMC toggle
        self._refresh_lbl = tk.Label(topbar, text="●", bg=C["chrome"],
                                      fg=C["muted"], font=F["xs"])
        self._refresh_lbl.pack(side="right", padx=(0,2))
        self._ohlcv_lbl = tk.Label(topbar, text="", bg=C["chrome"],
                                    fg=C["text2"], font=F["xs"])
        self._ohlcv_lbl.pack(side="right", padx=8)
        _hairline(self, C["border2"]).pack(fill="x")

        # ── Body: chart area + right panel ────────────────────────────────
        body = tk.Frame(self, bg=C["bg"])
        body.pack(fill="both", expand=True)

        # Chart column
        chart_col = tk.Frame(body, bg=C["bg"])
        chart_col.pack(side="left", fill="both", expand=True)

        self._chart = tk.Canvas(chart_col, bg=C["bg"], highlightthickness=0)
        self._chart.pack(fill="both", expand=True)
        _hairline(chart_col, C["border"]).pack(fill="x")
        self._vol_canvas = tk.Canvas(chart_col, bg=C["bg"],
                                      height=70, highlightthickness=0)
        self._vol_canvas.pack(fill="x")

        # Right trade panel
        _hairline(body, C["border2"], orient="v").pack(side="left", fill="y")
        self._panel = tk.Frame(body, bg=C["surface"],
                                width=self.PANEL_W)
        self._panel.pack(side="left", fill="y")
        self._panel.pack_propagate(False)
        self._build_trade_panel()

        # ── Status bar ────────────────────────────────────────────────────
        sb = tk.Frame(self, bg=C["chrome"], height=20)
        sb.pack(fill="x")
        sb.pack_propagate(False)
        self._status_lbl = tk.Label(sb, text="Loading…",
                                     bg=C["chrome"], fg=C["muted"], font=F["xs"])
        self._status_lbl.pack(side="left", padx=10)
        self._last_update_lbl = tk.Label(sb, text="",
                                          bg=C["chrome"], fg=C["muted"], font=F["xs"])
        self._last_update_lbl.pack(side="right", padx=10)

        # Bind events
        self._chart.bind("<Configure>",  lambda _: self._draw())
        self._chart.bind("<Motion>",     self._on_mouse_move)
        self._chart.bind("<Leave>",      self._on_mouse_leave)
        self._chart.bind("<Button-3>",   self._on_right_click)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_trade_panel(self):
        """Right-side trade panel — compact, scrollable."""
        p   = self._panel
        fut = self._is_futures
        PW  = self.PANEL_W - 16

        # Scrollable inner frame
        canvas = tk.Canvas(p, bg=C["surface"], highlightthickness=0)
        vsb    = DarkScrollbar(p, command=canvas.yview)
        canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        sp = tk.Frame(canvas, bg=C["surface"])
        sp_win = canvas.create_window((0,0), window=sp, anchor="nw")
        sp.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfig(sp_win, width=e.width))

        # Mousewheel scroll on panel (canvas.bind not bind_all to avoid TclError)
        def _on_mwheel(event):
            try:
                canvas.yview_scroll(int(-1*(event.delta/120)), "units")
            except Exception:
                pass
        canvas.bind("<MouseWheel>", _on_mwheel)
        # Also bind on the inner frame
        sp.bind("<MouseWheel>", _on_mwheel)

        def _lbl(text, color=C["label"]):
            tk.Label(sp, text=text, bg=C["surface"], fg=color,
                     font=("Courier New", 8, "bold")).pack(anchor="w", padx=8, pady=(5,1))

        def _sep():
            _hairline(sp, C["border"]).pack(fill="x", pady=3)

        def _row(label, var, unit=""):
            row = tk.Frame(sp, bg=C["surface"]); row.pack(fill="x", padx=8, pady=1)
            tk.Label(row, text=label, bg=C["surface"], fg=C["label"],
                     font=("Courier New", 8), width=6, anchor="w").pack(side="left")
            tk.Entry(row, textvariable=var, bg=C["surface2"], fg=C["text"],
                     insertbackground=C["cyan"], relief="flat",
                     width=9, font=("Courier New", 8)).pack(side="left", padx=2)
            if unit:
                tk.Label(row, text=unit, bg=C["surface"], fg=C["muted"],
                         font=("Courier New", 8)).pack(side="left")

        def _btn(text, color, cmd, h=26):
            b = NeonButton(sp, text, color, command=cmd, btn_w=PW, btn_h=h)
            b.pack(fill="x", padx=8, pady=2)

        def _btn2(t1, c1, cmd1, t2, c2, cmd2):
            row = tk.Frame(sp, bg=C["surface"]); row.pack(fill="x", padx=8, pady=2)
            NeonButton(row, t1, c1, command=cmd1,
                       btn_w=PW//2-4, btn_h=24).pack(side="left", padx=(0,2), fill="x", expand=True)
            NeonButton(row, t2, c2, command=cmd2,
                       btn_w=PW//2-4, btn_h=24).pack(side="left", fill="x", expand=True)

        # ── Header ────────────────────────────────────────────────────
        accent = C["orange"] if fut else self._color
        tk.Frame(sp, bg=accent, height=2).pack(fill="x")
        tk.Label(sp, text=f"  {'FUTURES' if fut else 'SPOT'}  {self._coin}",
                 bg=C["surface"], fg=accent,
                 font=("Courier New", 10, "bold")).pack(anchor="w", padx=8, pady=(6,0))

        # ── Live price ────────────────────────────────────────────────
        self._panel_price = tk.Label(sp, text="$ —", bg=C["surface"],
                                      fg=C["text"], font=("Courier New", 14, "bold"))
        self._panel_price.pack(anchor="w", padx=8, pady=(2,0))
        self._panel_pnl = tk.Label(sp, text="", bg=C["surface"],
                                    fg=C["muted"], font=("Courier New", 8))
        self._panel_pnl.pack(anchor="w", padx=8)
        _sep()

        # ── Position ──────────────────────────────────────────────────
        _lbl("POSITION", C["cyan"] if not fut else C["orange"])
        self._pos_frame = tk.Frame(sp, bg=C["surface"])
        self._pos_frame.pack(fill="x", padx=8, pady=(0,2))
        self._pos_lbl = tk.Label(self._pos_frame, text="No open position",
                                  bg=C["surface"], fg=C["muted"],
                                  font=("Courier New", 8), justify="left",
                                  wraplength=PW)
        self._pos_lbl.pack(anchor="w")
        _sep()

        # ── BUY / SHORT ───────────────────────────────────────────────
        _lbl("MARKET BUY" if not fut else "OPEN SHORT",
             C["green"] if not fut else C["orange"])
        self._buy_usdt = tk.StringVar(value="10")
        _row("USDT:", self._buy_usdt, "USDT")
        if fut:
            lev_row = tk.Frame(sp, bg=C["surface"]); lev_row.pack(fill="x", padx=8, pady=1)
            tk.Label(lev_row, text="Lev:", bg=C["surface"], fg=C["label"],
                     font=("Courier New", 8)).pack(side="left")
            self._leverage_var = tk.StringVar(value="1")
            for lv in ["1","2","3"]:
                tk.Radiobutton(lev_row, text=f"{lv}×", variable=self._leverage_var,
                               value=lv, bg=C["surface"], fg=C["orange"],
                               activebackground=C["surface"],
                               selectcolor=C["surface2"],
                               font=("Courier New", 8)).pack(side="left", padx=2)
        self._buy_preview = tk.Label(sp, text="", bg=C["surface"],
                                      fg=C["green"], font=("Courier New", 7),
                                      wraplength=PW)
        self._buy_preview.pack(anchor="w", padx=8)
        if not fut:
            self._buy_usdt.trace_add("write", lambda *a: self._update_buy_preview())
        _btn(f"BUY  {self._coin}" if not fut else f"SHORT  {self._coin}",
             C["green"] if not fut else C["orange"], self._do_market_buy, h=28)

        # ── DCA / ADD ─────────────────────────────────────────────────
        _lbl("MANUAL DCA" if not fut else "ADD SHORT",
             C["yellow"] if not fut else C["orange"])
        if not fut:
            tk.Label(sp,
                     text="Buys more at current price → lowers avg cost",
                     bg=C["surface"], fg=C["muted"],
                     font=("Courier New", 7), wraplength=PW-16
                     ).pack(anchor="w", padx=8, pady=(0,2))
        self._dca_usdt = tk.StringVar(value="20")
        _row("USDT:", self._dca_usdt, "USDT")
        self._dca_preview = tk.Label(sp, text="", bg=C["surface"],
                                      fg=C["yellow"], font=("Courier New", 7),
                                      wraplength=PW)
        self._dca_preview.pack(anchor="w", padx=8)
        if not fut:
            self._dca_usdt.trace_add("write", lambda *a: self._update_dca_preview())

        def _confirm_dca():
            from tkinter import messagebox
            try:
                usdt = float(self._dca_usdt.get())
            except Exception:
                usdt = 0.0
            cur = self._live_price or 0.0
            avg = self._avg_cost or 0.0
            if avg > 0 and cur > 0 and usdt > 0:
                spent_new  = self._total_spent + usdt
                coins_now  = self._total_spent / avg if avg > 0 else 0
                coins_new  = coins_now + usdt / cur
                new_avg    = spent_new / coins_new if coins_new > 0 else 0
                arrow = "down" if new_avg < avg else "up"
                diff  = abs(new_avg - avg)
                lines = [
                    "Manual DCA — ADD TO POSITION?",
                    "",
                    f"  Spend:       ${usdt:.2f} USDT",
                    f"  Buy price:   ${cur:,.2f}",
                    f"  Current avg: ${avg:,.2f}",
                    f"  New avg:     ${new_avg:,.2f}  ({arrow} ${diff:,.2f})",
                    "",
                    "Market buy executes immediately.",
                ]
                msg = chr(10).join(lines)
            else:
                msg = f"Spend ${usdt:.2f} USDT to add to {self._coin} position?"
            if messagebox.askyesno("Confirm DCA", msg):
                self._do_manual_dca()

        _btn("ADD TO POSITION" if not fut else "ADD TO SHORT",
             C["yellow"] if not fut else C["orange"],
             _confirm_dca if not fut else self._do_manual_dca, h=26)
        _sep()

        # ── SELL ──────────────────────────────────────────────────────
        _lbl("SELL" if not fut else "COVER SHORT", C["red"])

        def _confirm_sell_all():
            from tkinter import messagebox
            coin_bal = 0.0
            cur_price = self._live_price or 0.0
            try:
                if self._client:
                    coin_bal, _ = self._client.get_coin_balance(self._coin)
            except Exception:
                pass
            est_usdt = coin_bal * cur_price
            msg = chr(10).join([
                f"SELL ALL {self._coin}?",
                "",
                f"  Balance:     {coin_bal:.6f} {self._coin}",
                f"  Price:       ${cur_price:,.2f}",
                f"  Est. Value:  ~${est_usdt:,.2f} USDT",
                "",
                "This is a MARKET SELL — executes immediately.",
                "Are you sure?",
            ])
            if messagebox.askyesno("Confirm SELL ALL", msg, icon="warning"):
                self._do_sell_all()

        def _confirm_sell_partial():
            from tkinter import messagebox
            try:
                pct = float(self._sell_pct_var.get())
            except Exception:
                pct = 50.0
            coin_bal = 0.0
            cur_price = self._live_price or 0.0
            try:
                if self._client:
                    coin_bal, _ = self._client.get_coin_balance(self._coin)
            except Exception:
                pass
            sell_qty  = coin_bal * pct / 100.0
            est_usdt  = sell_qty * cur_price
            msg = chr(10).join([
                f"SELL {pct:.0f}% of {self._coin}?",
                "",
                f"  Sell qty:    ~{sell_qty:.6f} {self._coin}",
                f"  Price:       ${cur_price:,.2f}",
                f"  Est. Value:  ~${est_usdt:,.2f} USDT",
                "",
                "This is a MARKET SELL — executes immediately.",
                "Are you sure?",
            ])
            if messagebox.askyesno("Confirm SELL PARTIAL", msg, icon="warning"):
                self._do_sell_partial()

        _btn(f"SELL ALL  {self._coin}" if not fut else f"COVER ALL  {self._coin}",
             C["red"], _confirm_sell_all if not fut else self._do_sell_all, h=28)
        self._sell_pct_var = tk.StringVar(value="50")
        _row("Sell %:", self._sell_pct_var, "%")
        _btn("SELL PARTIAL" if not fut else "COVER PARTIAL",
             C["red"], _confirm_sell_partial if not fut else self._do_sell_partial, h=24)
        _sep()

        # ── TAKE PROFIT (Multi-TP with real Binance orders) ──────────
        _lbl("TAKE PROFIT" if not fut else "TAKE PROFIT  ▼", C["purple"])
        tk.Label(sp, text="Right-click chart → set price → choose % → PLACE",
                 bg=C["surface"], fg=C["muted"],
                 font=("Courier New", 7), wraplength=PW).pack(anchor="w", padx=8)

        # Staged TP row (price set by right-click or field)
        stage_frame = tk.Frame(sp, bg=C["surface"]); stage_frame.pack(fill="x", padx=8, pady=(4,2))
        tk.Label(stage_frame, text="Price:", bg=C["surface"], fg=C["label"],
                 font=("Courier New", 8), width=6, anchor="w").pack(side="left")
        self._tp_var = tk.StringVar(value="")
        tk.Entry(stage_frame, textvariable=self._tp_var, bg=C["surface2"], fg=C["purple"],
                 insertbackground=C["cyan"], relief="flat",
                 width=9, font=("Courier New", 8)).pack(side="left", padx=2)

        pct_frame = tk.Frame(sp, bg=C["surface"]); pct_frame.pack(fill="x", padx=8, pady=(0,2))
        tk.Label(pct_frame, text="Sell %:", bg=C["surface"], fg=C["label"],
                 font=("Courier New", 8), width=6, anchor="w").pack(side="left")
        self._tp_pct_var = tk.StringVar(value="50")
        tk.Entry(pct_frame, textvariable=self._tp_pct_var, bg=C["surface2"], fg=C["purple"],
                 insertbackground=C["cyan"], relief="flat",
                 width=5, font=("Courier New", 8)).pack(side="left", padx=2)
        tk.Label(pct_frame, text="% of TOTAL position", bg=C["surface"], fg=C["muted"],
                 font=("Courier New", 7)).pack(side="left", padx=2)

        # Quick % preset buttons
        pct_btns = tk.Frame(sp, bg=C["surface"]); pct_btns.pack(fill="x", padx=8, pady=(0,3))
        for preset in ["25", "33", "50", "100"]:
            NeonButton(pct_btns, f"{preset}%", C["muted"],
                       command=lambda p=preset: self._tp_pct_var.set(p),
                       btn_w=PW//4-3, btn_h=18).pack(side="left", padx=1)

        # Label field
        lbl_frame = tk.Frame(sp, bg=C["surface"]); lbl_frame.pack(fill="x", padx=8, pady=(0,3))
        tk.Label(lbl_frame, text="Label:", bg=C["surface"], fg=C["label"],
                 font=("Courier New", 8), width=6, anchor="w").pack(side="left")
        self._tp_lbl_var = tk.StringVar(value="TP1")
        tk.Entry(lbl_frame, textvariable=self._tp_lbl_var, bg=C["surface2"], fg=C["text"],
                 insertbackground=C["cyan"], relief="flat",
                 width=8, font=("Courier New", 8)).pack(side="left", padx=2)

        self._tp_status = tk.Label(sp, text="", bg=C["surface"],
                                    fg=C["purple"], font=("Courier New", 7),
                                    wraplength=PW)
        self._tp_status.pack(anchor="w", padx=8)

        place_row = tk.Frame(sp, bg=C["surface"]); place_row.pack(fill="x", padx=8, pady=2)
        NeonButton(place_row, "PLACE TP ORDER", C["purple"],
                   command=self._place_tp_order,
                   btn_w=PW-2, btn_h=26).pack(fill="x")

        # Active TP orders panel
        tk.Label(sp, text="ACTIVE TP ORDERS", bg=C["surface"], fg=C["muted"],
                 font=("Courier New", 7, "bold")).pack(anchor="w", padx=8, pady=(6,1))
        self._tp_panel_frame = tk.Frame(sp, bg=C["surface"])
        self._tp_panel_frame.pack(fill="x", padx=8)
        self._rebuild_tp_panel()

        _sep()

        # ── LIMIT BUY ─────────────────────────────────────────────────
        lim_color = C["cyan"] if not fut else C["orange"]
        _lbl("LIMIT BUY" if not fut else "LIMIT SHORT", lim_color)
        tk.Label(sp, text="Real GTC order on Binance — works 24/7",
                 bg=C["surface"], fg=C["muted"],
                 font=("Courier New", 7)).pack(anchor="w", padx=8)
        tk.Label(sp, text="Fills even if app or bot is offline",
                 bg=C["surface"], fg=C["muted"],
                 font=("Courier New", 7)).pack(anchor="w", padx=8)

        # Active order indicator frame (shown when order is armed)
        self._limit_active_frame = tk.Frame(sp, bg=C["surface2"])
        self._limit_active_frame.pack(fill="x", padx=8, pady=(4,2))
        tk.Frame(self._limit_active_frame, bg=lim_color, width=3
                 ).pack(side="left", fill="y")
        self._limit_active_lbl = tk.Label(
            self._limit_active_frame,
            text="No active limit buy",
            bg=C["surface2"], fg=C["muted"],
            font=("Courier New", 8), wraplength=PW-20, justify="left")
        self._limit_active_lbl.pack(side="left", padx=6, pady=4)

        # Cancel button — prominent red, always visible
        def _confirm_cancel():
            oid   = getattr(self, "_limit_order_id", 0)
            price = getattr(self, "_limit_price", 0.0)
            if not oid:
                self._limit_status.config(
                    text="No active limit buy to cancel", fg=C["muted"])
                return
            from tkinter import messagebox
            msg = chr(10).join([
                f"Cancel LIMIT BUY?",
                f"",
                f"  Price:    ${price:,.2f}",
                f"  Order ID: {oid}",
                f"",
                f"This will remove the order from Binance.",
                f"Are you sure?",
            ])
            if messagebox.askyesno("Cancel Limit Buy", msg, icon="warning"):
                self._cancel_limit()

        NeonButton(sp, "✕  CANCEL LIMIT BUY", C["red"],
                   command=_confirm_cancel,
                   btn_w=PW, btn_h=26).pack(fill="x", padx=8, pady=(0,4))

        _hairline(sp, C["border"]).pack(fill="x", pady=4)

        # Place new order section
        tk.Label(sp, text="PLACE NEW ORDER",
                 bg=C["surface"], fg=C["muted"],
                 font=("Courier New", 7, "bold")).pack(anchor="w", padx=8)
        self._limit_price_var = tk.StringVar(value="")
        self._limit_usdt_var  = tk.StringVar(value="10")
        _row("Price:", self._limit_price_var, "USDT")
        _row("USDT:", self._limit_usdt_var, "USDT")
        NeonButton(sp, "ARM LIMIT" if not fut else "ARM SHORT",
                   lim_color, command=self._arm_limit_order,
                   btn_w=PW, btn_h=26).pack(fill="x", padx=8, pady=2)

        self._limit_status = tk.Label(sp, text="", bg=C["surface"],
                                       fg=lim_color, font=("Courier New", 7),
                                       wraplength=PW)
        self._limit_status.pack(anchor="w", padx=8)
        tk.Label(sp, text="", bg=C["surface"]).pack(pady=4)

        # ── Trade panel actions ───────────────────────────────────────────────
    def _update_buy_preview(self):
        """Show estimated limit sell price when BUY amount changes."""
        try:
            usdt  = float(self._buy_usdt.get())
            price = self._live_price or 0.0
            if price <= 0 or usdt <= 0:
                self._buy_preview.config(text="")
                return
            tp_pct   = 0.04  # default 4% profit margin
            tp_price = price * (1 + tp_pct)
            tp_gain  = usdt * tp_pct
            self._buy_preview.config(
                text=f"TP @ ${tp_price:,.2f}  (+${tp_gain:.4f} / +{tp_pct*100:.1f}%)",
                fg=C["green"])
        except Exception:
            self._buy_preview.config(text="")

    def _update_dca_preview(self):
        """Show estimated new avg cost and limit sell when DCA amount changes."""
        try:
            usdt  = float(self._dca_usdt.get())
            price = self._live_price or 0.0
            if price <= 0 or usdt <= 0:
                self._dca_preview.config(text="")
                return
            # Load current trade state for avg cost
            from core.ipc import load_trade_state
            state = load_trade_state()
            ts = state.get(self._coin, {})
            if ts.get("in_trade"):
                old_spent = ts.get("total_usdt_spent", 0.0)
                entry     = ts.get("entry_price", price)
                pm        = ts.get("profit_margin", 0.04)
                new_total = old_spent + usdt
                tp_price  = entry * (1 + pm)
                tp_gain   = new_total * pm
                self._dca_preview.config(
                    text=f"New total: ${new_total:.2f}  TP @ ${tp_price:,.2f}  (+${tp_gain:.4f})",
                    fg=C["yellow"])
            else:
                tp_price = price * 1.04
                self._dca_preview.config(
                    text=f"TP @ ${tp_price:,.2f}  (+4.0%)", fg=C["yellow"])
        except Exception:
            self._dca_preview.config(text="")

    def _do_market_buy(self):
        try:
            usdt = float(self._buy_usdt.get())
            if usdt < 1.0:
                raise ValueError("Min $1 USDT")
            if self._is_futures:
                leverage = int(getattr(self, "_leverage_var",
                                        type("x", (), {"get": lambda s: "1"})()).get())
                # Check minimum notional before submitting
                try:
                    price = self._client.get_mark_price(self._coin)
                    min_usdt = price * 0.001  # min qty 0.001 BTC
                    if usdt * leverage < min_usdt:
                        self._log_action(
                            f"Too small — need at least ${min_usdt/leverage:.0f} USDT "
                            f"for {self._coin} @ ${price:,.0f}", error=True)
                        return
                except Exception:
                    pass
                self._client.open_short(self._coin, usdt, leverage)
                self._log_action(f"Manual SHORT {self._coin} ${usdt:.2f} {leverage}×")
            else:
                self._client.market_buy_usdt(self._coin, usdt)
                self._log_action(f"Manual BUY {self._coin} ${usdt:.2f}")
                # Auto-place limit sell at +4%
                self._auto_place_limit_sell("BUY", usdt)
            self._fetch_and_draw()
        except Exception as exc:
            self._log_action(f"{'SHORT' if self._is_futures else 'BUY'} failed: {exc}",
                              error=True)

    def _do_manual_dca(self):
        try:
            usdt = float(self._dca_usdt.get())
            if usdt < 1.0:
                raise ValueError("Min $1 USDT")
            if self._is_futures:
                lev = int(getattr(self, "_leverage_var",
                                   type("x", (), {"get": lambda s: "1"})()).get())
                self._client.add_short(self._coin, usdt, lev)
                self._log_action(f"Added to SHORT {self._coin} ${usdt:.2f}")
            else:
                self._client.market_buy_usdt(self._coin, usdt)
                self._log_action(f"Manual DCA {self._coin} ${usdt:.2f}")
                # Auto-place limit sell at +4%
                self._auto_place_limit_sell("DCA", usdt)
            self._fetch_and_draw()
        except Exception as exc:
            self._log_action(f"DCA/Add failed: {exc}", error=True)

    def _do_sell_all(self):
        try:
            if self._is_futures:
                self._client.close_short(self._coin)
                self._log_action(f"COVER ALL short {self._coin}")
                # ── Reset futures trade state + deployed amount ────────────
                try:
                    from core.ipc import (load_futures_state, save_futures_state,
                                          load_futures_portfolio, save_futures_portfolio)
                    # Reset trade state for this coin
                    fstate = load_futures_state()
                    if self._coin in fstate:
                        fstate[self._coin].update({
                            "in_trade":       False,
                            "entry_price":    0.0,
                            "avg_entry":      0.0,
                            "total_margin":   0.0,
                            "dca_index":      0,
                            "dca_add_times":  [],
                            "has_dca":        False,
                            "trail_low":      0.0,
                            "leverage":       1,
                        })
                        save_futures_state(fstate)
                    # Reset deployed amount for this coin
                    fport = load_futures_portfolio()
                    fport.setdefault("deployed", {})[self._coin] = 0.0
                    save_futures_portfolio(fport)
                    self._log_action(
                        f"Trade state reset: {self._coin} deployed = $0.00")
                    # Force immediate KPI tile update
                    try:
                        self._kpi_tiles["fut_deployed"].update(
                            "$0.00", sub="0.0% of margin",
                            color=C["muted"])
                    except Exception:
                        pass
                except Exception as _fe:
                    self._log_action(
                        f"State reset error: {_fe}", error=True)
            else:
                self._client.market_sell_all(self._coin)
                self._log_action(f"Manual SELL ALL {self._coin}")
                # Reset spot trade state
                try:
                    from core.ipc import (load_trade_state, save_trade_state,
                                          load_portfolio, save_portfolio)
                    tstate = load_trade_state()
                    if self._coin in tstate:
                        tstate[self._coin].update({
                            "in_trade":           False,
                            "entry_price":        0.0,
                            "avg_cost":           0.0,
                            "total_usdt_spent":   0.0,
                            "dca_index":          0,
                            "limit_order_id":     0,
                            "limit_order_price":  0.0,
                        })
                        save_trade_state(tstate)
                    port = load_portfolio()
                    port.setdefault("deployed", {})[self._coin] = 0.0
                    save_portfolio(port)
                    # Force immediate KPI tile update
                    try:
                        total_dep = sum(v for v in port.get("deployed",{}).values() if v > 0)
                        self._kpi_tiles["deployed"].update(
                            f"${total_dep:,.2f}", sub="0.0% of balance",
                            color=C["muted"] if total_dep == 0 else C["red"])
                    except Exception:
                        pass
                except Exception as _se:
                    self._log_action(f"Spot state reset error: {_se}", error=True)
            # Clear chart overlays
            self._tp_price = 0.0
            self._tp_orders.clear()
            self._in_trade = False
            self._tp_var.set("")
            self._rebuild_tp_panel()
            self._fetch_and_draw()
        except Exception as exc:
            self._log_action(
                f"{'COVER' if self._is_futures else 'SELL'} failed: {exc}", error=True)

    def _do_sell_partial(self):
        try:
            pct = float(self._sell_pct_var.get()) / 100.0
            pct = max(0.01, min(1.0, pct))
            if self._is_futures:
                self._client.close_short_partial(self._coin, pct)
                self._log_action(f"Covered {pct*100:.0f}% of short {self._coin}")
            else:
                free, _ = self._client.get_coin_balance(self._coin)
                qty = free * pct
                if qty <= 0:
                    raise ValueError("No balance to sell")
                # Use place_market_sell_qty which floors qty to LOT_SIZE
                from pt_binance import symbol_for, _floor_qty, _get_step_decimals
                sym      = symbol_for(self._coin)
                decimals = _get_step_decimals(self._client._client, sym)
                qty_str  = _floor_qty(qty, decimals)
                if float(qty_str) <= 0:
                    raise ValueError(f"Qty too small after rounding ({qty:.8f})")
                self._client._client.order_market_sell(symbol=sym, quantity=qty_str)
                self._log_action(f"Sold {pct*100:.0f}% of {self._coin} ({qty_str} BTC)")
            self._fetch_and_draw()
        except Exception as exc:
            self._log_action(f"Partial close failed: {exc}", error=True)

    def _auto_place_limit_sell(self, action: str, usdt: float):
        """After a manual BUY or DCA, automatically cancel old limit sell
        and place a new one at entry_price × (1 + profit_margin)."""
        if self._is_futures:
            return
        try:
            import time as _time; _time.sleep(0.5)  # brief wait for fill
            # Get current trade state to find entry price
            from core.ipc import load_trade_state
            state    = load_trade_state()
            ts       = state.get(self._coin, {})
            entry    = ts.get("entry_price", 0.0) or self._live_price
            pm       = ts.get("profit_margin", 0.04)
            if entry <= 0:
                entry = self._live_price
            tp_price = entry * (1 + pm)
            # Cancel existing limit orders first
            existing = self._client.get_all_open_orders(self._coin)
            for o in existing:
                if o.get("side") == "SELL" and o.get("type") == "LIMIT":
                    self._client.cancel_order(self._coin, int(o["orderId"]))
            # Place new limit sell for all free balance
            free, _ = self._client.get_coin_balance(self._coin)
            if free > 0:
                order = self._client.place_limit_sell(self._coin, free, tp_price)
                oid = order.get("orderId", "?")
                self._log_action(
                    f"Auto limit sell @ ${tp_price:,.2f} (+{pm*100:.1f}%)  ID:{oid}")
                # Update lsell price field
                if self._lsell_price_var:
                    self._lsell_price_var.set(f"{tp_price:.2f}")
        except Exception as exc:
            self._log_action(f"Auto limit sell failed: {exc} — place manually", error=True)

    def _rebuild_tp_panel(self):
        """Rebuild the active TP orders list in the panel."""
        if not self._tp_panel_frame:
            return
        for w in self._tp_panel_frame.winfo_children():
            w.destroy()

        if not self._tp_orders:
            tk.Label(self._tp_panel_frame, text="No TP orders placed yet",
                     bg=C["surface"], fg=C["muted"],
                     font=("Courier New", 7)).pack(anchor="w")
            return

        total_pct = sum(t["pct"] for t in self._tp_orders)
        for idx, tp in enumerate(self._tp_orders):
            row = tk.Frame(self._tp_panel_frame, bg=C["surface2"])
            row.pack(fill="x", pady=1)
            st_col = C["green"] if tp.get("placed") else C["yellow"]
            st_txt = "✓" if tp.get("placed") else "●"
            tk.Label(row, text=st_txt, bg=C["surface2"], fg=st_col,
                     font=("Courier New", 8)).pack(side="left", padx=3)
            tk.Label(row, text=f"{tp['label']}",
                     bg=C["surface2"], fg=C["purple"],
                     font=("Courier New", 8, "bold")).pack(side="left")
            tk.Label(row, text=f"  ${tp['price']:,.2f}  {tp['pct']:.0f}%",
                     bg=C["surface2"], fg=C["text"],
                     font=("Courier New", 8)).pack(side="left")

            def _cancel_tp(i=idx):
                tp_item = self._tp_orders[i]
                # Cancel on Binance if it was placed
                if tp_item.get("order_id") and self._client:
                    try:
                        from pt_binance import symbol_for
                        sym = symbol_for(self._coin)
                        self._client._client.cancel_order(
                            symbol=sym, orderId=tp_item["order_id"])
                        self._log_action(f"Cancelled TP {tp_item['label']}")
                    except Exception as e:
                        self._log_action(f"Cancel failed: {e}", error=True)
                self._tp_orders.pop(i)
                # Update primary TP line to first remaining TP
                self._tp_price = self._tp_orders[0]["price"] if self._tp_orders else 0.0
                self._rebuild_tp_panel()
                self._draw()

            NeonButton(row, "✕", C["red"], command=_cancel_tp,
                       btn_w=22, btn_h=18).pack(side="right", padx=3)

        # Show total allocation
        alloc_col = C["green"] if total_pct <= 100 else C["red"]
        tk.Label(self._tp_panel_frame,
                 text=f"Total allocated: {total_pct:.0f}% of position",
                 bg=C["surface"], fg=alloc_col,
                 font=("Courier New", 7)).pack(anchor="w", pady=(3,0))

    def _place_tp_order(self):
        """Place a real partial limit sell on Binance for the staged TP."""
        if self._is_futures:
            self._log_action("Multi-TP not supported for futures yet", error=True)
            return
        try:
            price_str = self._tp_var.get().strip()
            if not price_str:
                self._tp_status.config(text="Right-click chart or enter price", fg=C["red"])
                return
            price = float(price_str)
            pct   = float(self._tp_pct_var.get())
            label = self._tp_lbl_var.get().strip() or f"TP{len(self._tp_orders)+1}"

            if price <= 0:
                raise ValueError("Price must be > 0")
            if not (1 <= pct <= 100):
                raise ValueError("% must be 1–100")

            # Check total allocation won't exceed 100%
            total_used = sum(t["pct"] for t in self._tp_orders)
            if total_used + pct > 100:
                raise ValueError(
                    f"Total would be {total_used+pct:.0f}% — exceeds 100%")

            if not self._client:
                raise ValueError("No client connected")

            from pt_binance import symbol_for, _floor_qty, _get_step_decimals
            sym      = symbol_for(self._coin)
            decimals = _get_step_decimals(self._client._client, sym)

            # Get TOTAL balance (free + locked in open orders)
            # Locked = ETH sitting in existing bot limit sell GTC order
            free, locked = self._client.get_coin_balance(self._coin)
            total_coins  = free + locked

            if total_coins <= 0:
                raise ValueError(f"No {self._coin} balance (free={free:.6f} locked={locked:.6f})")

            # pct = % of TOTAL position (consistent with display)
            # Already-placed TPs have locked their qty, subtract from total
            already_qty = sum(t.get("qty", 0) for t in self._tp_orders)
            avail_coins = total_coins - already_qty
            qty         = total_coins * (pct / 100.0)

            if qty > avail_coins + 0.000001:
                raise ValueError(
                    f"Only {avail_coins/total_coins*100:.0f}% of position remaining "
                    f"({avail_coins:.6f} {self._coin}). Reduce % or cancel a TP.")

            qty_str = _floor_qty(qty, decimals)

            if float(qty_str) <= 0:
                raise ValueError(
                    f"Qty too small ({qty:.8f} {self._coin}). "
                    f"Total: {total_coins:.6f}, free: {free:.6f}, locked: {locked:.6f}")

            # Check total allocated won't exceed 100%
            already_pct = sum(t["pct"] for t in self._tp_orders)
            if already_pct + pct > 100.5:  # 0.5 tolerance for rounding
                raise ValueError(
                    f"Would allocate {already_pct+pct:.0f}% total — max 100%. "
                    f"Remaining: {100-already_pct:.0f}%")

            # If this is first TP order, cancel existing bot limit sell first
            # so we can replace it with our split TP orders
            if not self._tp_orders:
                try:
                    existing_orders = self._client.get_all_open_orders(self._coin)
                    cancelled = 0
                    for o in existing_orders:
                        if o.get("side") == "SELL" and o.get("type") == "LIMIT":
                            self._client.cancel_order(self._coin, int(o["orderId"]))
                            cancelled += 1
                    if cancelled:
                        self._log_action(f"Cancelled {cancelled} existing limit sell(s) — replacing with multi-TP")
                    import time as _t; _t.sleep(0.3)  # brief wait after cancel
                    # Refresh free balance now that order is cancelled
                    free, locked = self._client.get_coin_balance(self._coin)
                    total_coins  = free + locked
                    qty          = total_coins * (pct / 100.0)
                    qty_str      = _floor_qty(qty, decimals)
                except Exception as _ce:
                    self._log_action(f"Note: could not cancel existing orders: {_ce}", error=False)

            # Place GTC limit sell
            order    = self._client.place_limit_sell(self._coin, float(qty_str), price)
            order_id = order.get("orderId", 0)

            tp_entry = {
                "label":    label,
                "price":    price,
                "pct":      pct,
                "qty":      float(qty_str),
                "order_id": order_id,
                "placed":   True,
            }
            self._tp_orders.append(tp_entry)

            # Primary TP line = first (lowest) TP price
            self._tp_price = min(t["price"] for t in self._tp_orders)

            # Auto-increment label and suggest remaining %
            next_n    = len(self._tp_orders) + 1
            used_pct  = sum(t["pct"] for t in self._tp_orders)
            remaining = max(0, 100 - used_pct)
            self._tp_lbl_var.set(f"TP{next_n}")
            self._tp_pct_var.set(str(int(remaining)))
            self._tp_var.set("")
            self._tp_status.config(
                text=f"✓ {label}: {pct:.0f}% @ ${price:,.2f}  ID:{order_id}",
                fg=C["green"])
            self._rebuild_tp_panel()
            self._draw()
            self._log_action(f"TP order: {label} {pct:.0f}% @ ${price:,.2f}  #{order_id}")

        except Exception as exc:
            self._tp_status.config(text=f"✗ {exc}", fg=C["red"])
            self._log_action(f"TP failed: {exc}", error=True)

    def _set_tp_from_field(self):
        """Legacy: set TP line only (no order placed)."""
        try:
            price = float(self._tp_var.get())
            if price > 0:
                self._tp_price = price
                self._draw()
        except ValueError:
            pass

    def _clear_tp(self):
        """Clear all TP orders and lines."""
        self._tp_orders.clear()
        self._tp_price = 0.0
        self._tp_var.set("")
        self._rebuild_tp_panel()
        self._draw()

    def _arm_limit_order(self):
        """Place a real GTC limit buy order on Binance — survives chart close and bot stop."""
        if self._is_futures:
            self._log_action("Limit SHORT not yet supported", error=True)
            return
        try:
            price = float(self._limit_price_var.get())
            usdt  = float(self._limit_usdt_var.get())
            if price <= 0:
                raise ValueError("Enter a price first")
            if usdt < 5.0:
                raise ValueError("Minimum $5 USDT")
            if not self._client:
                raise ValueError("No client connected")

            order    = self._client.place_limit_buy(self._coin, usdt, price)
            order_id = order.get("orderId", 0)
            qty      = float(order.get("origQty", 0))

            # Store for chart line and cancel
            self._limit_price    = price
            self._limit_order_id = order_id
            # Update active order indicator
            if hasattr(self, "_limit_active_lbl"):
                self._limit_active_lbl.config(
                    text=f"● ACTIVE ORDER" + chr(10) +
                         f"  {qty:.6f} {self._coin} @ ${price:,.2f}" + chr(10) +
                         f"  Order ID: {order_id}",
                    fg=C["cyan"])
            self._limit_status.config(
                text=f"✓ Placed on Binance — ID:{order_id}",
                fg=C["cyan"])
            self._draw()
            self._log_action(f"Limit BUY placed: {qty:.6f} {self._coin} @ ${price:,.2f}  #{order_id}")

        except Exception as exc:
            self._limit_status.config(text=f"✗ {exc}", fg=C["red"])
            self._log_action(f"Limit buy failed: {exc}", error=True)

    def _cancel_limit(self):
        """Cancel the limit buy order on Binance and remove chart line."""
        try:
            oid = getattr(self, "_limit_order_id", 0)
            if oid and self._client:
                cancelled = self._client.cancel_order(self._coin, oid)
                if cancelled:
                    msg = "✓ Limit buy cancelled on Binance"
                    col = C["muted"]
                else:
                    msg = "Order already filled or gone"
                    col = C["yellow"]
            else:
                msg = "No active order to cancel"
                col = C["muted"]
            self._limit_status.config(text=msg, fg=col)
            self._log_action(msg)
        except Exception as exc:
            self._limit_status.config(text=f"Cancel error: {exc}", fg=C["red"])
        # Clear active indicator
        if hasattr(self, "_limit_active_lbl"):
            self._limit_active_lbl.config(
                text="No active limit buy", fg=C["muted"])
        self._limit_price    = 0.0
        self._limit_order_id = 0
        self._draw()

    def _do_place_limit_sell(self):
        """Place a real GTC limit sell order on Binance for all free coin balance."""
        try:
            price_str = self._lsell_price_var.get().strip()
            if not price_str:
                self._lsell_status.config(text="Enter a price first.", fg=C["red"])
                return
            price = float(price_str)
            if price <= 0:
                raise ValueError("Price must be positive")
            # Get free balance
            free, _ = self._client.get_coin_balance(self._coin)
            if free <= 0:
                self._lsell_status.config(
                    text=f"No {self._coin} balance to sell.", fg=C["red"])
                return
            order = self._client.place_limit_sell(self._coin, free, price)
            order_id = order.get("orderId", "?")
            self._lsell_status.config(
                text=f"✓ Limit sell placed @ ${price:,.2f}  ID:{order_id}",
                fg=C["green"])
            self._log_action(f"Limit sell @ ${price:,.2f}  orderId={order_id}")
            self._fetch_and_draw()
        except Exception as exc:
            self._lsell_status.config(text=f"✗ {exc}", fg=C["red"])
            self._log_action(f"Limit sell failed: {exc}", error=True)

    def _log_action(self, msg: str, error: bool = False):
        col = C["red"] if error else C["green"]
        self._status_lbl.config(text=msg, fg=col)
        print(f"[Chart/{self._coin}] {msg}")

    # ═══════════════════════════════════════════════════════════════════
    # Smart Money Concepts Engine
    # ═══════════════════════════════════════════════════════════════════

    def _smc_detect_sweeps(self, candles):
        """
        Liquidity Sweep (Stop Hunt) Detection.
        A sweep occurs when price spikes past a recent high/low to grab stops,
        then immediately reverses and closes back inside the range.

        Bearish sweep: wick above prev high, but closes BELOW it → hunters got bears
        Bullish sweep: wick below prev low,  but closes ABOVE it → hunters got bulls

        Returns list of (type, bar_idx, sweep_price)
        """
        sweeps = []
        n = len(candles)

        for i in range(3, n):
            hi  = candles[i][2]   # high
            lo  = candles[i][3]   # low
            cls = candles[i][4]   # close
            phi = candles[i-1][2] # prev high
            plo = candles[i-1][3] # prev low

            # Bearish sweep: wicked above prev high, closed back below it
            if hi > phi and cls < phi:
                wick_size = (hi - phi) / phi
                if wick_size >= 0.001:   # at least 0.1% wick above
                    sweeps.append(("SW_HIGH", i, hi))

            # Bullish sweep: wicked below prev low, closed back above it
            if lo < plo and cls > plo:
                wick_size = (plo - lo) / plo
                if wick_size >= 0.001:
                    sweeps.append(("SW_LOW", i, lo))

        return sweeps[-12:]   # last 12 sweeps

    def _smc_detect_fvg(self, candles, min_gap_pct=0.001):
        """
        Fair Value Gap (FVG / Imbalance) Detection.
        A FVG is a 3-candle pattern where price moved so fast it left a gap.

        Bullish FVG: candle[i-2].high < candle[i].low   (gap above = bullish imbalance)
        Bearish FVG: candle[i-2].low  > candle[i].high  (gap below = bearish imbalance)

        Price often returns to fill these gaps — they act as magnets.
        min_gap_pct: minimum gap size as % of price (filter tiny gaps).

        Returns list of (type, start_idx, gap_low, gap_high, filled)
        """
        fvgs = []
        n    = len(candles)

        for i in range(2, n):
            c1_hi = candles[i-2][2]   # candle 1 high
            c1_lo = candles[i-2][3]   # candle 1 low
            c3_hi = candles[i][2]     # candle 3 high
            c3_lo = candles[i][3]     # candle 3 low
            c3_cl = candles[i][4]     # candle 3 close
            mid_price = (c3_cl + c1_lo) / 2

            # Bullish FVG: gap between c1 high and c3 low
            if c1_hi < c3_lo:
                gap_size = (c3_lo - c1_hi) / mid_price
                if gap_size >= min_gap_pct:
                    # Check if already filled by a later candle
                    filled = False
                    for j in range(i+1, n):
                        if candles[j][3] <= c1_hi:   # price came back down into gap
                            filled = True
                            break
                    fvgs.append(("BULL_FVG", i-2, c1_hi, c3_lo, filled))

            # Bearish FVG: gap between c3 high and c1 low
            if c1_lo > c3_hi:
                gap_size = (c1_lo - c3_hi) / mid_price
                if gap_size >= min_gap_pct:
                    filled = False
                    for j in range(i+1, n):
                        if candles[j][2] >= c1_lo:   # price came back up into gap
                            filled = True
                            break
                    fvgs.append(("BEAR_FVG", i-2, c3_hi, c1_lo, filled))

        # Return only recent unfilled FVGs (last 8) + all filled (last 4 for context)
        unfilled = [f for f in fvgs if not f[4]][-8:]
        filled   = [f for f in fvgs if     f[4]][-4:]
        return unfilled + filled

    def _smc_detect_major_swings(self, highs, lows, lookback=5, min_move_pct=0.003):
        """
        Detect MAJOR swing highs and lows only.
        Filters out micro noise by requiring:
          1. Point must be highest/lowest over ±lookback bars
          2. Move from previous swing must exceed min_move_pct (0.3%)
        """
        n = len(highs)
        swings = []  # (type, bar_idx, price)
        last_price = highs[0]

        for i in range(lookback, n - lookback):
            h = highs[i]; lo = lows[i]

            is_sh = (h == max(highs[max(0,i-lookback):i+lookback+1]))
            is_sl = (lo == min(lows[max(0,i-lookback):i+lookback+1]))

            if is_sh:
                move = abs(h - last_price) / max(last_price, 0.001)
                if move >= min_move_pct:
                    swings.append(("SH", i, h))
                    last_price = h
            elif is_sl:
                move = abs(lo - last_price) / max(last_price, 0.001)
                if move >= min_move_pct:
                    swings.append(("SL", i, lo))
                    last_price = lo

        return swings

    def _smc_detect_structure(self, swings):
        """
        Detect BOS (Strong/Weak) and CHoCH from major swings.
        Strong BOS: break > 0.3% of price AND breaks a swing in trend direction
        Weak BOS:   break < 0.3% — internal structure, label dimmer
        CHoCH:      first break AGAINST the current trend — reversal signal
        """
        events = []
        trend  = "bearish"
        last_sh = last_sl = None

        for t, idx, price in swings:
            if t == "SH":
                if last_sh is not None:
                    if price > last_sh[1]:          # breaks above prev swing high
                        strength = (price - last_sh[1]) / last_sh[1]
                        if trend == "bearish":
                            events.append(("CHOCH_BULL", idx, last_sh[1]))
                            trend = "bullish"
                        elif strength >= 0.003:
                            events.append(("BOS_STRONG_BULL", idx, last_sh[1]))
                        else:
                            events.append(("BOS_WEAK_BULL", idx, last_sh[1]))
                last_sh = (idx, price)

            elif t == "SL":
                if last_sl is not None:
                    if price < last_sl[1]:          # breaks below prev swing low
                        strength = (last_sl[1] - price) / last_sl[1]
                        if trend == "bullish":
                            events.append(("CHOCH_BEAR", idx, last_sl[1]))
                            trend = "bearish"
                        elif strength >= 0.003:
                            events.append(("BOS_STRONG_BEAR", idx, last_sl[1]))
                        else:
                            events.append(("BOS_WEAK_BEAR", idx, last_sl[1]))
                last_sl = (idx, price)

        return events, trend

    def _smc_detect_liquidity(self, highs, lows, tolerance=0.0025):
        """
        Detect Equal Highs (EQH) and Equal Lows (EQL) — liquidity pools.
        Two levels within 0.25% of each other = equal = stop cluster.
        Only keep the most significant clusters.
        """
        eqh = []  # (bar_idx, price)
        eql = []

        seen_h = {}
        seen_l = {}

        for i in range(len(highs)):
            h = highs[i]; lo = lows[i]
            matched_h = False
            for ph, (pi, cnt) in list(seen_h.items()):
                if abs(h - ph) / ph < tolerance:
                    seen_h[ph] = (i, cnt + 1)
                    if cnt + 1 == 2:   # exactly two = clean equal high
                        eqh.append((i, ph))
                    matched_h = True
                    break
            if not matched_h:
                seen_h[h] = (i, 1)

            matched_l = False
            for pl, (pi, cnt) in list(seen_l.items()):
                if abs(lo - pl) / pl < tolerance:
                    seen_l[pl] = (i, cnt + 1)
                    if cnt + 1 == 2:
                        eql.append((i, pl))
                    matched_l = True
                    break
            if not matched_l:
                seen_l[lo] = (i, 1)

        return eqh[-6:], eql[-6:]  # return last 6 clusters

    def _smc_detect_order_blocks(self, candles):
        """
        Order Block = last opposing candle before a strong impulsive move.
        Bullish OB:  last red candle before strong green push (institutional buy)
        Bearish OB:  last green candle before strong red dump (institutional sell)
        Returns list of (type, bar_idx, low, high)
        """
        obs = []
        n   = len(candles)

        for i in range(1, n - 1):
            o, c = candles[i][1], candles[i][4]    # open, close
            po, pc = candles[i-1][1], candles[i-1][4]
            no, nc = candles[i+1][1], candles[i+1][4]

            # Bullish OB: red candle followed by strong green (close > prev high)
            if pc < po:   # previous candle was red
                if nc > no:  # next is green
                    impulse = (nc - no) / no
                    if impulse >= 0.003:   # 0.3% move = significant
                        obs.append(("BULL_OB", i-1,
                                    candles[i-1][3],    # low
                                    candles[i-1][2]))   # high

            # Bearish OB: green candle followed by strong red (close < prev low)
            if pc > po:   # prev was green
                if nc < no:  # next is red
                    impulse = (no - nc) / no
                    if impulse >= 0.003:
                        obs.append(("BEAR_OB", i-1,
                                    candles[i-1][3],
                                    candles[i-1][2]))

        # Deduplicate — keep only most recent of same type within 0.5% range
        seen  = []
        clean = []
        for ob in reversed(obs):
            p = (ob[2] + ob[3]) / 2
            dup = any(abs(p - s) / s < 0.005 for s in seen)
            if not dup:
                seen.append(p)
                clean.append(ob)

        return list(reversed(clean))[-8:]  # last 8 OBs

    def _draw_market_structure(self, candles, px, py, PAD_L, PAD_R, bot_y, cw):
        """
        Draw full Smart Money Concepts overlay:
          STR toggle: Major swings + BOS (strong/weak) + CHoCH + trend label
          LIQ toggle: Equal Highs/Lows (liquidity pools)
          OB  toggle: Bullish/Bearish Order Blocks
        """
        n = len(candles)
        highs  = [c[2] for c in candles]
        lows   = [c[3] for c in candles]

        swings          = self._smc_detect_major_swings(highs, lows)
        struct_events, current_trend = self._smc_detect_structure(swings)

        # ── ORDER BLOCKS (draw first — background) ────────────────────
        if self._smc_ob:
            obs = self._smc_detect_order_blocks(candles)
            for ob_type, ob_idx, ob_lo, ob_hi in obs:
                if ob_idx >= n: continue
                x0 = px(ob_idx) - max(2, (cw - PAD_L - PAD_R) / n / 2)
                x1 = cw - PAD_R
                y0 = py(ob_hi); y1 = py(ob_lo)
                if ob_type == "BULL_OB":
                    self._chart.create_rectangle(
                        x0, y0, x1, y1,
                        fill="#003311", outline="#00CC44",
                        stipple="gray25")
                    self._chart.create_text(
                        x0 + 4, y0 + 8, text="BULL OB",
                        fill="#00CC44", font=("Courier New", 6, "bold"), anchor="w")
                else:
                    self._chart.create_rectangle(
                        x0, y0, x1, y1,
                        fill="#330011", outline="#CC2244",
                        stipple="gray25")
                    self._chart.create_text(
                        x0 + 4, y0 + 8, text="BEAR OB",
                        fill="#CC2244", font=("Courier New", 6, "bold"), anchor="w")

        # ── SWING POINTS (SH / SL markers) ────────────────────────────
        if self._smc_structure:
            for sw_type, sw_idx, sw_price in swings:
                x = px(sw_idx); y = py(sw_price)
                if sw_type == "SH":
                    self._chart.create_polygon(
                        x-5, y-6, x+5, y-6, x, y+2,
                        fill="#FF6B9D", outline="")
                    self._chart.create_text(
                        x, y-14, text="SH",
                        fill="#FF6B9D", font=("Courier New", 6), anchor="center")
                else:
                    self._chart.create_polygon(
                        x-5, y+6, x+5, y+6, x, y-2,
                        fill="#00E5FF", outline="")
                    self._chart.create_text(
                        x, y+14, text="SL",
                        fill="#00E5FF", font=("Courier New", 6), anchor="center")

            # ── BOS / CHoCH lines ──────────────────────────────────────
            COLORS = {
                "BOS_STRONG_BULL": ("#00FF88", "BOS+▲", 2, (10,3)),
                "BOS_WEAK_BULL":   ("#88FFAA", "bos ▲", 1, (5,4)),
                "BOS_STRONG_BEAR": ("#FF4444", "BOS+▼", 2, (10,3)),
                "BOS_WEAK_BEAR":   ("#FF9999", "bos ▼", 1, (5,4)),
                "CHOCH_BULL":      ("#FFD700", "CHoCH▲", 2, (6,3)),
                "CHOCH_BEAR":      ("#FFD700", "CHoCH▼", 2, (6,3)),
            }
            for ev_type, ev_idx, ev_price in struct_events[-10:]:
                if ev_type not in COLORS: continue
                col, lbl, lw, dash = COLORS[ev_type]
                y  = py(ev_price)
                x0 = px(ev_idx)
                self._chart.create_line(
                    x0, y, cw - PAD_R, y,
                    fill=col, width=lw, dash=dash)
                lbl_w = max(50, len(lbl) * 7 + 10)
                self._chart.create_rectangle(
                    x0, y - 9, x0 + lbl_w, y + 9,
                    fill=col, outline="")
                self._chart.create_text(
                    x0 + lbl_w//2, y, text=lbl,
                    fill="#000000", font=("Courier New", 7, "bold"),
                    anchor="center")

            # ── Trend label (top-left) ─────────────────────────────────
            if current_trend == "bullish":
                t_txt = "▲ BULLISH  HH+HL"
                t_col = "#00FF88"
            else:
                t_txt = "▼ BEARISH  LH+LL"
                t_col = "#FF4444"
            self._chart.create_rectangle(
                PAD_L + 4, 28, PAD_L + 170, 45,
                fill=C["chrome"], outline="")
            self._chart.create_text(
                PAD_L + 8, 36, text=t_txt,
                fill=t_col, font=("Courier New", 8, "bold"), anchor="w")

        # ── LIQUIDITY SWEEPS ─────────────────────────────────────────
        if self._smc_sweeps:
            sweeps = self._smc_detect_sweeps(candles)
            for sw_type, sw_idx, sw_price in sweeps:
                x  = px(sw_idx)
                y  = py(sw_price)
                if sw_type == "SW_HIGH":
                    # Bearish sweep — wick above, rejected
                    col = "#FF4488"
                    self._chart.create_line(x, y, x, y+14,
                        fill=col, width=2)
                    self._chart.create_polygon(
                        x-5, y+14, x+5, y+14, x, y+22,
                        fill=col, outline="")
                    self._chart.create_text(x, y-8, text="SW↑",
                        fill=col, font=("Courier New", 7, "bold"),
                        anchor="center")
                else:
                    # Bullish sweep — wick below, rejected
                    col = "#44FF88"
                    self._chart.create_line(x, y, x, y-14,
                        fill=col, width=2)
                    self._chart.create_polygon(
                        x-5, y-14, x+5, y-14, x, y-22,
                        fill=col, outline="")
                    self._chart.create_text(x, y+8, text="SW↓",
                        fill=col, font=("Courier New", 7, "bold"),
                        anchor="center")

        # ── FAIR VALUE GAPS ───────────────────────────────────────────
        if self._smc_fvg:
            fvgs = self._smc_detect_fvg(candles)
            for fvg_type, fvg_idx, gap_lo, gap_hi, filled in fvgs:
                if fvg_idx >= n - 1: continue
                x0 = px(fvg_idx)
                x1 = cw - PAD_R      # extend to right edge
                y0 = py(gap_hi)
                y1 = py(gap_lo)
                if fvg_type == "BULL_FVG":
                    fill_col   = "#001122" if not filled else "#001108"
                    border_col = "#44DDFF" if not filled else "#224433"
                    lbl_col    = "#44DDFF" if not filled else "#224433"
                    lbl_txt    = "FVG↑" if not filled else "FVG↑✓"
                else:
                    fill_col   = "#220011" if not filled else "#110000"
                    border_col = "#FF6644" if not filled else "#442222"
                    lbl_col    = "#FF6644" if not filled else "#442222"
                    lbl_txt    = "FVG↓" if not filled else "FVG↓✓"

                self._chart.create_rectangle(x0, y0, x1, y1,
                    fill=fill_col, outline=border_col,
                    stipple="gray25" if not filled else "gray12")
                # Label on left edge of gap
                mid_y = (y0 + y1) // 2
                self._chart.create_text(x0 + 4, mid_y, text=lbl_txt,
                    fill=lbl_col,
                    font=("Courier New", 6, "bold"), anchor="w")

        # ── LIQUIDITY — Equal Highs / Lows ────────────────────────────
        if self._smc_liquidity:
            eqh, eql = self._smc_detect_liquidity(highs, lows)
            LIQ_COL = "#CC88FF"

            for eq_idx, eq_price in eqh:
                y = py(eq_price)
                self._chart.create_line(
                    PAD_L, y, cw - PAD_R, y,
                    fill=LIQ_COL, width=1, dash=(3, 5))
                self._chart.create_rectangle(
                    cw - PAD_R, y - 8, cw - PAD_R + 50, y + 8,
                    fill=LIQ_COL, outline="")
                self._chart.create_text(
                    cw - PAD_R + 25, y, text="EQH 🎯",
                    fill="#000000", font=("Courier New", 6, "bold"),
                    anchor="center")

            for eq_idx, eq_price in eql:
                y = py(eq_price)
                self._chart.create_line(
                    PAD_L, y, cw - PAD_R, y,
                    fill=LIQ_COL, width=1, dash=(3, 5))
                self._chart.create_rectangle(
                    cw - PAD_R, y - 8, cw - PAD_R + 50, y + 8,
                    fill=LIQ_COL, outline="")
                self._chart.create_text(
                    cw - PAD_R + 25, y, text="EQL 🎯",
                    fill="#000000", font=("Courier New", 6, "bold"),
                    anchor="center")


    def _on_right_click(self, event):
        """Right-click stages a price into the TP price field ready to place."""
        geo = getattr(self, "_geo", None)
        if geo is None or not self._candles:
            return
        PAD_L, PAD_R, PAD_T, PAD_B, plot_w, plot_h, *_ = geo
        price_lo    = geo[8]
        price_range = geo[9]
        ch = self._chart.winfo_height() or 480
        y  = event.y
        if PAD_T <= y <= ch - PAD_B:
            price = price_lo + (1 - (y - PAD_T) / plot_h) * price_range
            self._tp_stage_price = price
            self._tp_var.set(f"{price:.2f}")
            # Show staged line (dotted purple) until placed
            self._tp_price = price
            self._draw()
            if hasattr(self, "_tp_status") and self._tp_status:
                self._tp_status.config(
                    text=f"Staged: ${price:,.2f} — set % and PLACE",
                    fg=C["purple"])

    # ── Data loading ──────────────────────────────────────────────────────
    def _load_trade_state(self):
        try:
            with open(TRADE_STATE_PATH, "r") as f:
                ts = json.load(f).get(self._coin, {})
            self._in_trade      = ts.get("in_trade",         False)
            self._avg_cost      = ts.get("avg_cost",         0.0)
            self._entry_price   = ts.get("entry_price",      0.0)
            self._total_spent   = ts.get("total_usdt_spent", 0.0)
            self._dca_index     = ts.get("dca_index",        0)
            self._profit_margin = ts.get("profit_margin",    0.04)
            # DCA trigger prices (based on avg_cost)
            raw_dca = self._settings.get("dca_levels", [-2.5,-5,-10,-20,-30,-40,-50])
            if self._avg_cost > 0:
                self._dca_prices = [self._avg_cost * (1 + lvl/100) for lvl in raw_dca]
            else:
                self._dca_prices = []
            # TP price: use actual limit order price if set (most accurate)
            # falls back to entry × (1 + current profit_margin)
            limit_order_price = ts.get("limit_order_price", 0.0)
            if self._in_trade:
                if limit_order_price > 0:
                    self._tp_price = limit_order_price
                elif self._entry_price > 0:
                    self._tp_price = self._entry_price * (1 + self._profit_margin)
            dca_index = self._dca_index

            # ── Load existing Binance limit BUY orders ────────────────────
            # Restore limit buy line when chart re-opened
            if self._client:
                try:
                    all_open = self._client.get_all_open_orders(self._coin)
                    buy_orders = [o for o in all_open
                                  if o.get("side") == "BUY" and o.get("type") == "LIMIT"]
                    if buy_orders:
                        best_buy = buy_orders[0]  # take first open buy
                        self._limit_price    = float(best_buy.get("price", 0))
                        self._limit_order_id = int(best_buy.get("orderId", 0))
                        if hasattr(self, "_limit_status") and self._limit_status:
                            qty = float(best_buy.get("origQty", 0))
                            self._limit_status.config(
                                text=f"Restored from Binance  ID:{self._limit_order_id}",
                                fg=C["cyan"])
                    if hasattr(self, "_limit_active_lbl"):
                            qty = float(buy_orders[0].get("origQty", 0)) if buy_orders else 0
                            self._limit_active_lbl.config(
                                text=f"● ACTIVE ORDER (restored)" + chr(10) +
                                     f"  {qty:.6f} {self._coin} @ ${self._limit_price:,.2f}" + chr(10) +
                                     f"  Order ID: {self._limit_order_id}",
                                fg=C["cyan"])
                except Exception:
                    pass

            # ── Load existing Binance limit sell orders into _tp_orders ──────
            # This restores TP lines when chart is re-opened after closing
            if self._in_trade and self._client and not self._tp_orders:
                try:
                    open_orders = self._client.get_all_open_orders(self._coin)
                    sell_orders = sorted(
                        [o for o in open_orders
                         if o.get("side") == "SELL" and o.get("type") == "LIMIT"],
                        key=lambda o: float(o.get("price", 0))
                    )
                    if sell_orders:
                        # Get total coin balance to estimate pct per order
                        free, locked = self._client.get_coin_balance(self._coin)
                        total_coins  = free + locked or 1.0
                        for si, o in enumerate(sell_orders):
                            op    = float(o.get("price", 0))
                            oqty  = float(o.get("origQty", 0))
                            opct  = round(oqty / total_coins * 100, 1)
                            oid   = int(o.get("orderId", 0))
                            self._tp_orders.append({
                                "label":    f"TP{si+1}",
                                "price":    op,
                                "pct":      opct,
                                "qty":      oqty,
                                "order_id": oid,
                                "placed":   True,
                            })
                        # Set primary TP to lowest TP price
                        self._tp_price = min(t["price"] for t in self._tp_orders)
                        # Refresh the TP panel in panel
                        self.after(100, self._rebuild_tp_panel)
                        self._log_action(
                            f"Loaded {len(self._tp_orders)} existing TP order(s) from Binance")
                except Exception as _le:
                    pass  # non-fatal — just won't show existing TPs

            if self._in_trade and self._avg_cost > 0:
                try:
                    price = self._client.get_price(self._coin)
                    pnl   = (price - self._avg_cost) / self._avg_cost * 100
                    pnl_col = C["green"] if pnl >= 0 else C["red"]
                    self._panel_price.config(
                        text=f"$ {price:,.4f}", fg=C["text"])
                    self._panel_pnl.config(
                        text=f"{pnl:+.2f}%  (avg ${self._avg_cost:,.4f})",
                        fg=pnl_col)
                    # Build TP summary for position label
                    if self._tp_orders:
                        tp_lines = []
                        for tp in self._tp_orders:
                            tp_pct_from_avg = (tp["price"] / max(self._avg_cost, 0.001) - 1) * 100
                            tp_profit = (self._total_spent * tp["pct"] / 100) * (tp["price"] / max(self._avg_cost, 0.001) - 1)
                            tp_lines.append(
                                f"  {tp['label']}: ${tp['price']:,.2f} "
                                f"+{tp_pct_from_avg:.1f}% "
                                f"(+${tp_profit:.2f})")
                        tp_summary = chr(10).join(tp_lines)
                        _nl = chr(10)
                        self._pos_lbl.config(
                            text=(f"IN TRADE  DCA#{dca_index}" + _nl +
                                  f"Avg: ${self._avg_cost:,.4f}" + _nl +
                                  f"Spent: ${self._total_spent:,.2f}" + _nl +
                                  f"P&L: {pnl:+.2f}%" + _nl +
                                  f"── TPs ──" + _nl + tp_summary),
                            fg=C["yellow"])
                    else:
                        self._pos_lbl.config(
                            text=(f"IN TRADE  DCA#{dca_index}" + chr(10) +
                                  f"Avg: ${self._avg_cost:,.4f}" + chr(10) +
                                  f"Spent: ${self._total_spent:,.2f}" + chr(10) +
                                  f"P&L: {pnl:+.2f}%"),
                            fg=C["yellow"])
                except Exception:
                    pass
            else:
                self._pos_lbl.config(text="No open position", fg=C["muted"])
                try:
                    price = self._client.get_price(self._coin)
                    self._panel_price.config(text=f"$ {price:,.4f}", fg=C["text"])
                    self._panel_pnl.config(text="", fg=C["muted"])
                except Exception:
                    pass
        except Exception:
            pass

    def _load_boundaries(self):
        tf_key_map = {"1H": "1hr", "4H": "4hr", "1D": "1day", "3D": "3day", "1W": "1wk", "1M": "1wk", "1Y": "1wk"}
        tf_key = tf_key_map.get(self._tf, "1hr")
        try:
            nd = BASE_DIR if self._coin == "BTC" else BASE_DIR / self._coin
            bp = nd / "boundaries.json"
            if bp.exists():
                with open(bp, "r") as f:
                    bd = json.load(f)
                self._boundaries = bd.get(tf_key, {})
                # Sanity check: boundaries must be near current price
                # If they are >80% off, mark them as invalid
                try:
                    price = self._client.get_price(self._coin)
                    lo = self._boundaries.get("low",  0.0)
                    hi = self._boundaries.get("high", 0.0)
                    if lo > 0 and hi > 0:
                        # Check if boundaries are within 60% of current price
                        if abs(lo - price) / price > 0.60:
                            self._boundaries = {}   # stale — hide them
                        elif abs(hi - price) / price > 0.60:
                            self._boundaries = {}
                except Exception:
                    pass
        except Exception:
            self._boundaries = {}

    def _start_price_ticker(self):
        """Start the 5-second live price ticker — keeps panel and chart in sync."""
        self._tick_price()

    def _tick_price(self):
        """
        Fetch live price every 5 seconds and update:
          - Trade panel price label
          - Last-price tag line on chart
          - P&L display when in trade
        Much faster than candle refresh (30s) so price always feels live.
        """
        try:
            if not self.winfo_exists():
                return
        except Exception:
            return

        def _fetch_price():
            try:
                _cc = getattr(self, "_chart_client", None) or self._client
                price = _cc.get_price(self._coin)
                self._live_price = price

                # ── Check if armed limit buy was filled ───────────────────
                limit_oid = getattr(self, "_limit_order_id", 0)
                if limit_oid and self._client and not self._is_futures:
                    try:
                        status = self._client.get_order_status(self._coin, limit_oid)
                        if status == "FILLED":
                            self.after(0, lambda: self._on_limit_buy_filled(limit_oid))
                    except Exception:
                        pass

                def _update():
                    try:
                        if not self.winfo_exists():
                            return
                        self._panel_price.config(
                            text=f"$ {price:,.4f}", fg=C["text"])
                        if self._in_trade and self._avg_cost > 0:
                            pnl = (price - self._avg_cost) / self._avg_cost * 100
                            col = C["green"] if pnl >= 0 else C["red"]
                            self._panel_pnl.config(
                                text=f"{pnl:+.2f}%  (avg ${self._avg_cost:,.4f})",
                                fg=col)
                        if self._candles:
                            self._draw_live_price_tag(price)
                    except Exception:
                        pass

                self.after(0, _update)

            except Exception:
                pass
            finally:
                def _resched():
                    try:
                        if self.winfo_exists():
                            self._price_after = self.after(5000, self._tick_price)
                    except Exception:
                        pass
                self.after(0, _resched)

        threading.Thread(target=_fetch_price, daemon=True).start()

    def _on_limit_buy_filled(self, order_id: int):
        """
        Called when the armed limit buy order has been filled on Binance.
        Actions:
          1. Show notification
          2. Reload trade state (position info)
          3. Automatically compute and place SMC TP order
          4. Clear the limit buy arm line from chart
          5. Log to activity
        """
        if not self.winfo_exists():
            return

        self._log_action(f"✓ LIMIT BUY FILLED  orderId={order_id} — computing SMC TP…")

        # Clear the limit buy arm
        self._limit_price    = 0.0
        self._limit_order_id = 0
        if hasattr(self, "_limit_status") and self._limit_status:
            self._limit_status.config(
                text=f"✓ Filled! Computing SMC TP…", fg=C["green"])

        # Brief wait for Binance to settle fills
        import time as _t; _t.sleep(0.8)

        try:
            # Get fill details from Binance
            recent_fills = self._client.get_recent_fills(self._coin, limit=5)
            buy_fills    = [f for f in recent_fills if f.get("side") == "BUY"]

            if buy_fills:
                # Weighted average fill price
                total_val = sum(f["price"] * f["qty"] for f in buy_fills)
                total_qty = sum(f["qty"] for f in buy_fills)
                fill_price = total_val / total_qty if total_qty > 0 else self._live_price
                fill_usdt  = total_val
            else:
                fill_price = self._live_price
                fill_qty   = 0.0
                fill_usdt  = 0.0

            self._log_action(
                f"  Fill: {total_qty:.6f} {self._coin} @ ${fill_price:,.2f}"
                f"  (~${fill_usdt:.2f} USDT)")

            # ── Compute SMC TP ────────────────────────────────────────────
            try:
                from pt_trader import SpotTrader
                _tmp = SpotTrader(self._coin, self._client)
                _tmp.entry_price      = fill_price
                _tmp.avg_cost         = fill_price
                _tmp.total_usdt_spent = fill_usdt
                _tmp.in_trade         = True
                _tmp.dca_index        = 0

                smc_tp, smc_reason = _tmp._compute_smc_tp()
            except Exception as _te:
                # Fallback: use Fib 0.382 above fill price
                fib = getattr(self, "_boundaries", {})
                bhi = fib.get("high", fill_price * 1.05)
                smc_tp     = fill_price + (bhi - fill_price) * 0.382
                smc_reason = "fallback_fib_382"
                print(f"[Chart/LimitBuy] SMC TP fallback: {_te}")

            # Ensure TP is above fill price
            min_tp = fill_price * 1.02   # at least 2%
            smc_tp = max(smc_tp, min_tp)

            self._log_action(
                f"  SMC TP: ${smc_tp:,.2f}  reason={smc_reason}")

            # ── Ask user if they want to auto-place TP ───────────────────
            from tkinter import messagebox
            msg = chr(10).join([
                f"LIMIT BUY FILLED!",
                f"",
                f"  Filled:    {total_qty:.6f} {self._coin}",
                f"  Fill price: ${fill_price:,.2f}",
                f"  Value:     ~${fill_usdt:.2f} USDT",
                f"",
                f"SMC Auto-TP detected:",
                f"  Price:  ${smc_tp:,.2f}",
                f"  Reason: {smc_reason}",
                f"  Gain:   +{(smc_tp/fill_price-1)*100:.2f}%",
                f"",
                f"Place this TP order on Binance now?",
            ])

            if messagebox.askyesno("Limit Buy Filled — Place TP?", msg):
                # Place GTC limit sell for the entire filled qty
                from pt_binance import symbol_for, _floor_qty, _get_step_decimals
                sym      = symbol_for(self._coin)
                decimals = _get_step_decimals(self._client._client, sym)
                qty_str  = _floor_qty(total_qty, decimals)

                if float(qty_str) > 0:
                    order    = self._client.place_limit_sell(
                        self._coin, float(qty_str), smc_tp)
                    order_id = order.get("orderId", 0)

                    # Add to TP orders panel
                    self._tp_orders.append({
                        "label":    "TP1",
                        "price":    smc_tp,
                        "pct":      100,
                        "qty":      float(qty_str),
                        "order_id": order_id,
                        "placed":   True,
                    })
                    self._tp_price = smc_tp
                    self._rebuild_tp_panel()

                    self._log_action(
                        f"✓ SMC TP placed: ${smc_tp:,.2f}  "
                        f"qty={qty_str}  orderId={order_id}")

                    if hasattr(self, "_limit_status") and self._limit_status:
                        self._limit_status.config(
                            text=f"✓ TP placed @ ${smc_tp:,.2f}  #{order_id}",
                            fg=C["green"])
                else:
                    self._log_action("TP qty too small after rounding", error=True)
            else:
                self._log_action("TP skipped by user — set manually via TAKE PROFIT panel")

        except Exception as exc:
            self._log_action(f"Auto-TP failed: {exc}", error=True)

        # Refresh chart to show new state
        self._load_trade_state()
        self._draw()

    def _draw_live_price_tag(self, price: float):
        """
        Update only the last-price dashed line and tag on the chart
        without redrawing the entire chart (much faster).
        """
        try:
            geo = getattr(self, "_geo", None)
            if geo is None:
                return
            PAD_L, PAD_R, PAD_T, PAD_B = geo[0], geo[1], geo[2], geo[3]
            price_lo    = geo[8]
            price_range = geo[9]
            py          = geo[11]
            cw = self._chart.winfo_width() or 900

            # Remove old live price elements
            self._chart.delete("live_price")

            ylp = py(price)
            # Dashed price line
            self._chart.create_line(
                PAD_L, ylp, cw - PAD_R, ylp,
                fill=self._color, width=1, dash=(2, 4),
                tags="live_price")
            # Price tag box
            self._chart.create_rectangle(
                cw - PAD_R, ylp - 8, cw - 2, ylp + 8,
                fill=self._color, outline="",
                tags="live_price")
            self._chart.create_text(
                cw - PAD_R + 38, ylp,
                text=f"{price:,.2f}",
                fill=C["bg"], font=F["xs"], anchor="center",
                tags="live_price")
        except Exception:
            pass

    def _fetch_and_draw(self):
        """
        Fetch latest candles in a background thread and redraw the chart.
        Always reschedules itself — chart updates every 30 seconds automatically.
        """
        # Cancel any existing scheduled refresh first
        if self._after_id:
            try:
                self.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None

        # Don't fetch if window is being destroyed
        try:
            if not self.winfo_exists():
                return
        except Exception:
            return

        self._refresh_lbl.config(fg=C["yellow"])
        self._status_lbl.config(text="Fetching data…")

        # Limit buy is now a real Binance GTC order — no polling needed

        def _fetch():
            try:
                from pt_binance import to_binance_interval
                interval = to_binance_interval(self.TF_MAP[self._tf])
                _cc      = getattr(self, "_chart_client", None) or self._client
                limit    = self.TF_LIMIT.get(self._tf, self.CANDLE_LIMIT)
                raw = _cc.get_klines(
                    self._coin, interval, limit=limit)
                candles = [(int(k[0]), float(k[1]), float(k[2]),
                            float(k[3]), float(k[4]), float(k[5]))
                           for k in raw]
                self._candles = candles
                print(f"[Chart/{self._coin}] Fetched {len(candles)} candles "
                      f"({self._tf}, interval={interval})")
                self._load_trade_state()
                self._load_boundaries()

                def _on_done():
                    try:
                        if not self.winfo_exists():
                            return
                        self._draw()
                        self._refresh_lbl.config(fg=C["green"])
                        self._status_lbl.config(
                            text=f"{len(candles)} candles  ·  {self._tf}")
                        self._last_update_lbl.config(
                            text=f"Updated {time.strftime('%H:%M:%S')}")
                    except Exception as _draw_exc:
                        import traceback
                        print(f"[Chart/{self._coin}] _draw error: {_draw_exc}")
                        traceback.print_exc()

                self.after(0, _on_done)

            except Exception as exc:
                import traceback
                err_detail = str(exc) or type(exc).__name__
                print(f"[Chart/{self._coin}] Fetch error: {err_detail}")
                traceback.print_exc()
                def _on_err(e=err_detail):
                    try:
                        if not self.winfo_exists():
                            return
                        self._status_lbl.config(text=f"Error: {e}",
                                                fg=C["red"])
                        self._refresh_lbl.config(fg=C["red"])
                    except Exception:
                        pass
                self.after(0, _on_err)

            finally:
                # Retry sooner on error (5s), normal refresh after success (30s)
                def _reschedule():
                    try:
                        if self.winfo_exists():
                            delay = 5000 if not self._candles else 30000
                            self._after_id = self.after(delay, self._fetch_and_draw)
                    except Exception:
                        pass
                self.after(0, _reschedule)

        threading.Thread(target=_fetch, daemon=True).start()

    # _check_limit_order removed — limit buys are now real Binance GTC orders

    # ── Timeframe switch ──────────────────────────────────────────────────
    def _switch_tf(self, tf: str):
        self._tf = tf
        for t, btn in self._tf_btns.items():
            btn._color = C["cyan"] if t == tf else C["muted"]
            btn._draw()
        self._fetch_and_draw()

    # ── Drawing ───────────────────────────────────────────────────────────
    def _draw(self):
        self._chart.delete("all")
        self._vol_canvas.delete("all")

        candles = self._candles
        if not candles:
            self._chart.create_text(
                self._chart.winfo_width() // 2,
                self._chart.winfo_height() // 2,
                text="No data — waiting for fetch…",
                fill=C["muted"], font=F["md"])
            return

        cw = self._chart.winfo_width()  or 900
        ch = self._chart.winfo_height() or 480
        vw = self._vol_canvas.winfo_width()  or 900
        vh = self._vol_canvas.winfo_height() or 70

        PAD_L = 90; PAD_R = 72; PAD_T = 24; PAD_B = 28
        plot_w = cw - PAD_L - PAD_R
        plot_h = ch - PAD_T - PAD_B

        n      = len(candles)
        slot_w = plot_w / n
        candle_w = max(2, slot_w * 0.6)

        # ── Price range ───────────────────────────────────────────────
        all_highs = [c[2] for c in candles]
        all_lows  = [c[3] for c in candles]
        price_hi  = max(all_highs)
        price_lo  = min(all_lows)

        # Include TP, limit, avg_cost lines in range
        extras = []
        bhi = self._boundaries.get("high", 0.0)
        blo = self._boundaries.get("low",  0.0)
        if bhi > 0: extras.append(bhi)
        if blo > 0: extras.append(blo)
        if self._in_trade and self._avg_cost:      extras.append(self._avg_cost)
        if self._in_trade and self._entry_price:   extras.append(self._entry_price)
        for dp in self._dca_prices[:2]:
            if dp > 0: extras.append(dp)
        if self._tp_price > 0:                     extras.append(self._tp_price)
        if getattr(self,"_limit_price",0) > 0:     extras.append(self._limit_price)
        if extras:
            price_hi = max(price_hi, max(extras))
            price_lo = min(price_lo, min(extras))

        price_range = price_hi - price_lo or 1.0
        price_hi   += price_range * 0.06
        price_lo   -= price_range * 0.06
        price_range = price_hi - price_lo

        def py(price):
            return PAD_T + (1 - (price - price_lo) / price_range) * plot_h
        def px(i):
            return PAD_L + (i + 0.5) * slot_w

        # ── Grid ──────────────────────────────────────────────────────
        for g in range(7):
            y = PAD_T + g * (plot_h / 6)
            p_at_y = price_hi - g * (price_range / 6)
            self._chart.create_line(PAD_L, y, cw - PAD_R, y,
                                     fill=C["border"], width=1)
            self._chart.create_text(PAD_L - 4, y,
                                     text=f"{p_at_y:,.2f}",
                                     fill=C["label"], font=F["xs"], anchor="e")
        self._chart.create_line(PAD_L, PAD_T, PAD_L, ch-PAD_B,
                                 fill=C["border2"], width=1)
        self._chart.create_line(PAD_L, ch-PAD_B, cw-PAD_R, ch-PAD_B,
                                 fill=C["border2"], width=1)

        # ── AI Boundary overlays ──────────────────────────────────────
        if bhi > 0:
            yh = py(bhi)
            self._chart.create_line(PAD_L, yh, cw-PAD_R, yh,
                                     fill=C["purple"], width=1, dash=(6,4))
            self._chart.create_rectangle(cw-PAD_R, yh-9, cw-2, yh+9,
                                          fill=C["purple"], outline="")
            self._chart.create_text(cw-PAD_R+38, yh,
                                     text=f"AI HI  {bhi:,.2f}",
                                     fill="#ffffff", font=F["xs"], anchor="center")

        if blo > 0:
            yl = py(blo)
            self._chart.create_line(PAD_L, yl, cw-PAD_R, yl,
                                     fill=C["cyan"], width=1, dash=(6,4))
            self._chart.create_rectangle(cw-PAD_R, yl-9, cw-2, yl+9,
                                          fill=C["cyan"], outline="")
            self._chart.create_text(cw-PAD_R+38, yl,
                                     text=f"AI LO  {blo:,.2f}",
                                     fill=C["bg"], font=F["xs"], anchor="center")

        # ── Fibonacci Retracement Overlay ────────────────────────────
        if self._fib_enabled and len(candles) >= 10:
            # Calculate swing high and swing low from visible candles
            fib_high = max(c[2] for c in candles)  # highest wick
            fib_low  = min(c[3] for c in candles)  # lowest wick
            fib_range = fib_high - fib_low

            # Standard Fibonacci levels + extensions
            FIB_LEVELS = [
                (0.000, "#888888", "0.000",   False),  # swing low
                (0.236, "#A0A0FF", "0.236",   True),
                (0.382, "#FFD700", "0.382  ★", True),  # key level
                (0.500, "#FF88AA", "0.500  ★", True),  # key level
                (0.618, "#FF4444", "0.618  ★", True),  # golden ratio ★
                (0.786, "#FFA500", "0.786",   True),
                (1.000, "#888888", "1.000",   False),  # swing high
                # Extensions above swing high
                (1.272, "#88FFCC", "1.272",   True),
                (1.618, "#00FFCC", "1.618  ★", True),  # golden ext
            ]

            for ratio, color, label, is_key in FIB_LEVELS:
                # Price at this Fib level (retracement from high down to low)
                fib_price = fib_high - fib_range * ratio
                # For extensions above 1.0, measure above the swing high
                if ratio > 1.0:
                    fib_price = fib_high + fib_range * (ratio - 1.0)

                # Only draw if within visible price range
                if fib_price < price_lo or fib_price > price_hi:
                    continue

                yf = py(fib_price)
                lw  = 2 if is_key else 1
                dsh = (1, 3) if not is_key else None

                # Draw the line
                kw = {"fill": color, "width": lw}
                if dsh: kw["dash"] = dsh
                self._chart.create_line(PAD_L, yf, cw-PAD_R, yf, **kw)

                # Left label: ratio + price
                self._chart.create_text(
                    PAD_L + 6, yf - 7,
                    text=f"Fib {label}  ${fib_price:,.2f}",
                    fill=color, font=F["xs"], anchor="w")

                # Right pill with ratio
                pill_w = 72
                self._chart.create_rectangle(
                    cw-PAD_R, yf-8, cw-PAD_R+pill_w, yf+8,
                    fill=color, outline="", stipple="gray50")
                self._chart.create_text(
                    cw-PAD_R+pill_w//2, yf,
                    text=f"{ratio:.3f}",
                    fill="white", font=F["xs"], anchor="center")

            # Shaded zones between key levels (0.382-0.618 = golden zone)
            y382 = py(fib_high - fib_range * 0.382)
            y618 = py(fib_high - fib_range * 0.618)
            if price_lo < (fib_high - fib_range*0.382) < price_hi and                price_lo < (fib_high - fib_range*0.618) < price_hi:
                self._chart.create_rectangle(
                    PAD_L, min(y382,y618), cw-PAD_R, max(y382,y618),
                    fill="#FF4444", outline="", stipple="gray12")

        def _pos_line(y, color, dash, lbl_left, lbl_right, width=1):
            """Draw a position line with left text label and right price pill."""
            self._chart.create_line(PAD_L, y, cw-PAD_R, y,
                                     fill=color, width=width, dash=dash)
            # Left label (inline text above line)
            self._chart.create_text(PAD_L+6, y-7, text=lbl_left,
                                     fill=color, font=F["xs"], anchor="w")
            # Right price pill
            self._chart.create_rectangle(cw-PAD_R, y-9, cw-PAD_R+72, y+9,
                                          fill=color, outline="")
            self._chart.create_text(cw-PAD_R+36, y, text=lbl_right,
                                     fill=C["bg"], font=F["xs"], anchor="center")

        # ── TP orders (all placed TPs as lines) ──────────────────────
        tp_colors = ["#00CC66","#00AA88","#00CCAA","#44DDAA","#66FFCC"]
        if self._tp_orders:
            for ti, tp in enumerate(self._tp_orders):
                tp_p   = tp["price"]
                if tp_p <= 0: continue
                yt     = py(tp_p)
                tc     = tp_colors[ti % len(tp_colors)]
                if self._in_trade and self._entry_price > 0:
                    tp_pct_e = (tp_p / self._entry_price - 1) * 100
                    lbl_l    = (f"{tp['label']}  ${tp_p:,.2f}  "
                                f"+{tp_pct_e:.2f}%  {tp['pct']:.0f}% pos")
                else:
                    lbl_l = f"{tp['label']}  ${tp_p:,.2f}  {tp['pct']:.0f}% pos"
                _pos_line(yt, tc, (10,3), lbl_l,
                          f"{tp['label']} {tp_p:,.2f}", width=2)
        elif self._tp_price > 0:
            # Fallback: single staged TP (not yet placed)
            yt = py(self._tp_price)
            if self._in_trade and self._entry_price > 0:
                tp_pct    = (self._tp_price / self._entry_price - 1) * 100
                tp_profit = self._total_spent * (self._tp_price / max(self._avg_cost,0.001) - 1)
                lbl_l = f"TP  ${self._tp_price:,.2f}  +{tp_pct:.2f}%  (+${tp_profit:.4f})"
            else:
                lbl_l = f"TP  ${self._tp_price:,.2f}  (staged)"
            _pos_line(yt, C["purple"], (6,3), lbl_l,
                      f"TP {self._tp_price:,.2f}", width=1)

        # ── ENTRY line (bright cyan-green) ─────────────────────────────
        if self._in_trade and self._entry_price > 0:
            ye = py(self._entry_price)
            _pos_line(ye, "#00FF88", (6,3),
                      f"ENTRY  ${self._entry_price:,.2f}",
                      f"EN {self._entry_price:,.2f}")

        # ── AVG COST line (yellow, only when different from entry) ─────
        if self._in_trade and self._avg_cost > 0 and abs(self._avg_cost - self._entry_price) > 0.50:
            ya = py(self._avg_cost)
            _pos_line(ya, C["yellow"], (5,3),
                      f"AVG  ${self._avg_cost:,.2f}",
                      f"AV {self._avg_cost:,.2f}")

        # ── DCA trigger lines (orange, max 4 untriggered) ──────────────
        if self._in_trade and self._dca_prices:
            raw_dca = self._settings.get("dca_levels", [-2.5,-5,-10,-20,-30,-40,-50])
            shown = 0
            for di, dp in enumerate(self._dca_prices):
                if di < self._dca_index: continue
                if dp <= 0: continue
                if shown >= 4: break
                yd  = py(dp)
                pct = raw_dca[di] if di < len(raw_dca) else 0
                _pos_line(yd, "#FF6B35", (3,5),
                          f"DCA#{di+1}  {pct:.1f}%",
                          f"#{di+1} {dp:,.2f}")
                shown += 1

        # ── Limit buy arm line (cyan) ──────────────────────────────────
        if getattr(self, "_limit_price", 0) > 0:
            ylim = py(self._limit_price)
            _pos_line(ylim, C["cyan"], (3,3),
                      f"LIMIT  ${self._limit_price:,.2f}",
                      f"LI {self._limit_price:,.2f}")

        # ── Candlesticks + Volume ─────────────────────────────────────
        vol_max = max(c[5] for c in candles) or 1.0
        half_cw = candle_w / 2

        for i, (ts, o, h, l, c, vol) in enumerate(candles):
            x        = px(i)
            is_up    = c >= o
            body_col = C["green"] if is_up else C["red"]
            self._chart.create_line(x, py(h), x, py(l),
                                     fill=body_col, width=1)
            y_top = py(max(o, c))
            y_bot = py(min(o, c))
            self._chart.create_rectangle(
                x - half_cw, y_top, x + half_cw,
                max(y_top + 1, y_bot),
                fill=body_col, outline=body_col)
            bar_h = max(1, int((vol / vol_max) * (vh - 10)))
            self._vol_canvas.create_rectangle(
                x - half_cw, vh - bar_h, x + half_cw, vh,
                fill=_blend(body_col, 0.45), outline="")

        # ── Market Structure overlay (after candles so labels are on top) ──
        if self._ms_enabled and len(candles) >= 10:
            self._draw_market_structure(candles, px, py, PAD_L, PAD_R, ch-PAD_B, cw)

        # ── Time labels ───────────────────────────────────────────────
        step = max(1, n // 8)
        for i in range(0, n, step):
            ts_ms = candles[i][0]
            # For 1M/1Y show date only, for shorter TFs show date+time
            if self._tf in ("1M", "1Y", "1W", "3D"):
                dt = time.strftime("%Y-%m", time.localtime(ts_ms / 1000)) if self._tf == "1Y"                      else time.strftime("%m/%d", time.localtime(ts_ms / 1000))
            else:
                dt = time.strftime("%m/%d %H:%M", time.localtime(ts_ms / 1000))
            self._chart.create_text(px(i), ch - PAD_B + 10,
                                     text=dt, fill=C["muted"], font=F["xs"])

        # ── Last price tag ────────────────────────────────────────────
        last_close = candles[-1][4]
        ylp = py(last_close)
        self._chart.create_line(PAD_L, ylp, cw-PAD_R, ylp,
                                 fill=self._color, width=1, dash=(2,4))
        self._chart.create_rectangle(cw-PAD_R, ylp-8, cw-2, ylp+8,
                                      fill=self._color, outline="")
        self._chart.create_text(cw-PAD_R+38, ylp,
                                 text=f"{last_close:,.2f}",
                                 fill=C["bg"], font=F["xs"], anchor="center")

        # ── Crosshair ─────────────────────────────────────────────────
        if self._crosshair_x is not None:
            self._draw_crosshair(self._crosshair_x, candles, px, py,
                                  PAD_L, cw-PAD_R, PAD_T, ch-PAD_B, slot_w, n)

        self._geo = (PAD_L, PAD_R, PAD_T, PAD_B, plot_w, plot_h,
                     slot_w, n, price_lo, price_range, px, py)

    def _draw_crosshair(self, mouse_x, candles, px, py,
                         x0, x1, y0, y1, slot_w, n):
        ch_h = self._chart.winfo_height() or 480
        self._chart.create_line(mouse_x, y0, mouse_x, y1,
                                 fill=C["muted"], width=1, dash=(3,3))
        idx = max(0, min(n-1, int((mouse_x - x0) / slot_w)))
        ts, o, h, l, c, vol = candles[idx]
        dt  = time.strftime("%Y-%m-%d  %H:%M", time.localtime(ts / 1000))
        col = C["green"] if c >= o else C["red"]
        self._ohlcv_lbl.config(
            text=f"{dt}   O:{o:,.4f}  H:{h:,.4f}  L:{l:,.4f}  C:{c:,.4f}   Vol:{vol:,.2f}",
            fg=col)
        yc = py(c)
        self._chart.create_line(x0, yc, x1, yc,
                                 fill=C["muted"], width=1, dash=(3,3))

    def _on_mouse_move(self, event):
        geo = getattr(self, "_geo", None)
        if geo is None or not self._candles:
            return
        PAD_L, PAD_R = geo[0], geo[1]
        if PAD_L <= event.x <= self._chart.winfo_width() - PAD_R:
            self._crosshair_x = event.x
            self._draw()

    def _on_mouse_leave(self, _=None):
        self._crosshair_x = None
        self._ohlcv_lbl.config(text="")
        self._draw()

    def _on_close(self):
        if self._after_id:
            self.after_cancel(self._after_id)
        self.destroy()


# ─────────────────────────────────────────────────────────────────────────────
# Process Status Row  (left panel)
# ─────────────────────────────────────────────────────────────────────────────
class ProcessRow(tk.Frame):
    """One process row: colored indicator dot + name + status text."""

    def __init__(self, parent, name: str, **kw):
        super().__init__(parent, bg=C["surface"], **kw)
        self._dot = tk.Label(self, text="●", bg=C["surface"],
                              fg=C["muted"], font=F["xs"])
        self._dot.pack(side="left", padx=(8, 4))
        tk.Label(self, text=name, bg=C["surface"], fg=C["text2"],
                 font=F["xs"], width=13, anchor="w").pack(side="left")
        self._status = tk.Label(self, text="OFFLINE", bg=C["surface"],
                                 fg=C["muted"], font=F["xs"])
        self._status.pack(side="right", padx=(0, 6))

    def set(self, status: str, color: str):
        self._dot.config(fg=color)
        self._status.config(text=status, fg=color)


# ─────────────────────────────────────────────────────────────────────────────
# API Setup Dialog
# ─────────────────────────────────────────────────────────────────────────────
class APISetupDialog(tk.Toplevel):
    """
    API credentials dialog supporting 4 separate credential slots:
      • Spot LIVE     — real Binance Spot API
      • Spot DEMO     — Binance Spot Testnet (testnet.binance.vision)
      • Futures LIVE  — real Binance USDT-M Futures API
      • Futures DEMO  — Binance Futures Testnet (testnet.binancefuture.com)

    Each slot stores its own key/secret independently in the OS keychain.
    """

    SLOTS = [
        ("spot_live",    "SPOT  LIVE",    C["green"],  "Real Binance Spot — api.binance.com"),
        ("spot_demo",    "SPOT  DEMO",    C["yellow"], "Spot Demo — demo-api.binance.com (real Binance keys)"),
        ("futures_live", "FUTURES  LIVE", C["orange"], "Real Futures — fapi.binance.com"),
        ("futures_demo", "FUTURES  DEMO", C["cyan"],   "Futures Testnet — testnet.binancefuture.com"),
    ]

    def __init__(self, parent, base_dir: Path):
        super().__init__(parent)
        self.base_dir   = base_dir
        self._active_slot = tk.StringVar(value="spot_live")
        self.title("API Credentials — PowerTrader")
        self.configure(bg=C["bg"])
        self.resizable(False, True)
        self.geometry("680x560")
        self.grab_set()
        self._build()

    def _build(self):
        tk.Frame(self, bg=C["purple"], height=3).pack(fill="x")
        wrap = tk.Frame(self, bg=C["bg"])
        wrap.pack(fill="both", expand=True, padx=24, pady=16)

        tk.Label(wrap, text="BINANCE API CREDENTIALS",
                 bg=C["bg"], fg=C["cyan"], font=F["hdr"]).pack(anchor="w")
        tk.Label(wrap,
                 text="Configure up to 4 separate API key slots. "
                      "Keys stored in OS keychain or AES-256 vault. Never plain text.",
                 bg=C["bg"], fg=C["label"], font=F["xs"],
                 justify="left").pack(anchor="w", pady=(4,12))

        # Slot selector tabs
        tab_row = tk.Frame(wrap, bg=C["bg"])
        tab_row.pack(fill="x", pady=(0,12))
        self._slot_btns = {}
        for slot, label, color, _ in self.SLOTS:
            b = NeonButton(tab_row, label, color if slot == "spot_live" else C["muted"],
                           command=lambda s=slot: self._switch_slot(s),
                           btn_w=138, btn_h=26)
            b.pack(side="left", padx=(0,2))
            self._slot_btns[slot] = b

        _hairline(wrap, C["border2"]).pack(fill="x", pady=(0,12))

        # Slot description
        self._slot_desc = tk.Label(wrap, text=self.SLOTS[0][3],
                                    bg=C["bg"], fg=C["muted"], font=F["xs"])
        self._slot_desc.pack(anchor="w", pady=(0,10))

        # Entry fields
        entry_kw = dict(bg=C["surface2"], fg=C["text"],
                        insertbackground=C["cyan"],
                        relief="flat", width=52, font=F["sm"])

        self._key_var = tk.StringVar()
        self._sec_var = tk.StringVar()
        self._pw_var  = tk.StringVar()
        self._pw2_var = tk.StringVar()

        for label, var, masked in [
            ("API KEY",          self._key_var, True),
            ("API SECRET",       self._sec_var, True),
            ("VAULT PASSWORD",   self._pw_var,  True),
            ("CONFIRM PASSWORD", self._pw2_var, True),
        ]:
            row = tk.Frame(wrap, bg=C["bg"])
            row.pack(fill="x", pady=4)
            tk.Label(row, text=label, bg=C["bg"], fg=C["label"],
                     font=F["xs"], width=18, anchor="w").pack(side="left")
            tk.Entry(row, textvariable=var, show="●" if masked else "",
                     **entry_kw).pack(side="left", padx=(6,0))

        tk.Label(wrap,
                 text="Vault password only needed if OS keychain is unavailable.",
                 bg=C["bg"], fg=C["muted"], font=F["xs"]).pack(anchor="w", pady=(2,0))

        _hairline(wrap, C["border2"]).pack(fill="x", pady=12)

        btn_row = tk.Frame(wrap, bg=C["bg"])
        btn_row.pack(anchor="w")
        NeonButton(btn_row, "SAVE KEYS", C["green"],
                   command=self._save, btn_w=120, btn_h=28).pack(side="left", padx=(0,8))
        NeonButton(btn_row, "CANCEL", C["muted"],
                   command=self.destroy, btn_w=90, btn_h=28).pack(side="left")

        self._status = tk.Label(wrap, text="", bg=C["bg"],
                                 fg=C["yellow"], font=F["xs"])
        self._status.pack(anchor="w", pady=(10,0))

    def _switch_slot(self, slot: str):
        self._active_slot.set(slot)
        for s, _, color, desc in self.SLOTS:
            self._slot_btns[s]._color = color if s == slot else C["muted"]
            self._slot_btns[s]._draw()
            if s == slot:
                self._slot_desc.config(text=desc)
        # Clear fields for new slot
        self._key_var.set("")
        self._sec_var.set("")
        self._pw_var.set("")
        self._pw2_var.set("")
        self._status.config(text="")

    def _save(self):
        from pt_credentials import save_credentials
        slot = self._active_slot.get()
        key  = self._key_var.get().strip()
        sec  = self._sec_var.get().strip()
        pw   = self._pw_var.get()
        pw2  = self._pw2_var.get()
        if not key or not sec:
            self._status.config(text="✗  Key and Secret are required.", fg=C["red"])
            return
        try:
            import keyring; _kr = True
        except ImportError:
            _kr = False
        if not _kr:
            if not pw:
                self._status.config(
                    text="✗  Vault password required (keyring unavailable).", fg=C["red"])
                return
            if pw != pw2:
                self._status.config(text="✗  Passwords do not match.", fg=C["red"])
                return
        try:
            backend = save_credentials(key, sec, self.base_dir,
                                        master_password=pw or None, slot=slot)
            slot_label = next(l for s,l,_,_ in self.SLOTS if s == slot)
            self._status.config(
                text=f"✓  {slot_label} saved via {backend}.", fg=C["green"])
        except Exception as exc:
            self._status.config(text=f"✗  {exc}", fg=C["red"])


# ─────────────────────────────────────────────────────────────────────────────
# Settings Panel
# ─────────────────────────────────────────────────────────────────────────────
class SettingsPanel(tk.Toplevel):

    PROFILES = [
        ("spot_live",    "SPOT LIVE",    C["green"]),
        ("spot_demo",    "SPOT DEMO",    C["yellow"]),
        ("futures_live", "FUTURES LIVE", C["orange"]),
        ("futures_demo", "FUTURES DEMO", C["cyan"]),
        ("global",       "GLOBAL",       C["purple"]),
    ]

    def __init__(self, parent, settings: dict, on_save):
        super().__init__(parent)
        self.title("Settings — PowerTrader")
        self.configure(bg=C["bg"])
        self.resizable(False, False)
        self.grab_set()
        self._on_save        = on_save
        self._settings_ref   = settings
        self._active_profile = tk.StringVar(value="spot_live")
        self._profile_btns   = {}
        self._vars: dict     = {}
        self._spot_mode_var    = tk.StringVar(value=settings.get("spot_mode", "live"))
        self._futures_mode_var = tk.StringVar(value=settings.get("futures_mode", "demo"))
        self._testnet_var      = tk.BooleanVar(value=settings.get("spot_mode","live")=="demo")
        self._tg_status        = None

        # ── Cyan accent line ──────────────────────────────────────────
        tk.Frame(self, bg=C["cyan"], height=3).pack(fill="x")

        # ── Profile tab row ───────────────────────────────────────────
        tab_row = tk.Frame(self, bg=C["surface"])
        tab_row.pack(fill="x")
        for slot, label, color in self.PROFILES:
            is_active = (slot == "spot_live")
            btn = NeonButton(tab_row, label,
                             color if is_active else C["muted"],
                             command=lambda s=slot: self._switch_profile(s),
                             btn_w=105, btn_h=24)
            btn.pack(side="left", padx=(4,0), pady=4)
            self._profile_btns[slot] = btn
        tk.Label(tab_row, text="  Each engine has its own settings.",
                 bg=C["surface"], fg=C["muted"], font=F["xs"]).pack(side="left", padx=8)

        # ── Fixed bottom bar (always visible) ─────────────────────────
        _hairline(self, C["border2"]).pack(fill="x", side="bottom")
        bottom = tk.Frame(self, bg=C["bg"])
        bottom.pack(fill="x", side="bottom", padx=16, pady=8)
        NeonButton(bottom, "APPLY",     C["green"],  command=self._save,   btn_w=100, btn_h=28).pack(side="left", padx=(0,6))
        NeonButton(bottom, "API SETUP", C["purple"], command=self._api,    btn_w=110, btn_h=28).pack(side="left", padx=(0,6))
        NeonButton(bottom, "CLOSE",     C["muted"],  command=self.destroy, btn_w=90,  btn_h=28).pack(side="left")

        # ── Body frame (rebuilt when tab switches) ────────────────────
        self._wrap = tk.Frame(self, bg=C["bg"])
        self._wrap.pack(fill="both", expand=True, padx=16, pady=(8,0))
        self._build_body(settings)

    def _switch_profile(self, slot: str):
        self._active_profile.set(slot)
        for s, _, color in self.PROFILES:
            self._profile_btns[s]._color = color if s == slot else C["muted"]
            self._profile_btns[s]._draw()
        for w in self._wrap.winfo_children():
            w.destroy()
        self._build_body(self._settings_ref)

    def _build_body(self, settings: dict):
        wrap = self._wrap
        slot = self._active_profile.get()

        # Profile colours
        clr = {"spot_live": C["green"], "spot_demo": C["yellow"],
                "futures_live": C["orange"], "futures_demo": C["cyan"],
                "global": C["purple"]}
        lbl = {"spot_live": "SPOT LIVE", "spot_demo": "SPOT DEMO",
                "futures_live": "FUTURES LIVE", "futures_demo": "FUTURES DEMO",
                "global": "GLOBAL"}
        pcolor = clr.get(slot, C["cyan"])
        plabel = lbl.get(slot, "SETTINGS")

        tk.Label(wrap, text=f"  {plabel} — Configuration",
                 bg=C["bg"], fg=pcolor, font=F["hdr"]).pack(anchor="w", pady=(0,4))

        # Scrollable canvas
        canvas  = tk.Canvas(wrap, bg=C["bg"], highlightthickness=0, height=390)
        scrollb = DarkScrollbar(wrap, command=canvas.yview)
        canvas.configure(yscrollcommand=scrollb.set)
        scrollb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        inner = tk.Frame(canvas, bg=C["bg"])
        _cwin = canvas.create_window((0,0), window=inner, anchor="nw")
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>",  lambda e: canvas.itemconfig(_cwin, width=e.width))

        entry_kw = dict(bg=C["surface2"], fg=C["text"], insertbackground=C["cyan"],
                        relief="flat", width=36, font=F["sm"])

        def _section(text, color=C["cyan"]):
            _hairline(inner, C["border2"]).pack(fill="x", pady=(10,4))
            tk.Label(inner, text=f"  {text}", bg=C["bg"], fg=color,
                     font=F["xs_b"] if "xs_b" in F else F["xs"]).pack(anchor="w")

        def _field(label, key, val):
            row = tk.Frame(inner, bg=C["bg"])
            row.pack(fill="x", pady=3)
            tk.Label(row, text=label, bg=C["bg"], fg=C["label"],
                     font=F["xs"], width=24, anchor="w").pack(side="left")
            v = tk.StringVar(value=val)
            self._vars[key] = v
            tk.Entry(row, textvariable=v, **entry_kw).pack(side="left", padx=(6,0))

        # ── GLOBAL TAB ────────────────────────────────────────────────
        if slot == "global":
            _section("NEURAL NETWORK", C["cyan"])
            _field("NEURAL FOLDER", "neural_folder", settings.get("neural_folder", str(BASE_DIR)))

            _section("TELEGRAM NOTIFICATIONS", C["green"])
            _field("TELEGRAM TOKEN",   "telegram_token",   settings.get("telegram_token", ""))
            _field("TELEGRAM CHAT ID", "telegram_chat_id", settings.get("telegram_chat_id", ""))
            tg_row = tk.Frame(inner, bg=C["bg"])
            tg_row.pack(fill="x", pady=(6,0))
            self._tg_status = tk.Label(tg_row, text="", bg=C["bg"], fg=C["muted"], font=F["xs"])
            self._tg_status.pack(side="right", padx=8)
            NeonButton(tg_row, "TEST TELEGRAM", C["green"],
                       command=self._test_telegram, btn_w=130, btn_h=24).pack(side="left", padx=8)

            _section("BINANCE MODES", C["purple"])
            spot_row = tk.Frame(inner, bg=C["bg"])
            spot_row.pack(fill="x", padx=8, pady=4)
            tk.Label(spot_row, text="SPOT MODE", bg=C["bg"], fg=C["label"],
                     font=F["xs"], width=18, anchor="w").pack(side="left")
            for mode, color in [("live", C["green"]), ("demo", C["yellow"])]:
                tk.Radiobutton(spot_row, text=f"  {mode.upper()}",
                               variable=self._spot_mode_var, value=mode,
                               bg=C["bg"], fg=color, activebackground=C["bg"],
                               activeforeground=color, selectcolor=C["surface2"],
                               font=F["xs"]).pack(side="left", padx=6)

            fut_row = tk.Frame(inner, bg=C["bg"])
            fut_row.pack(fill="x", padx=8, pady=4)
            tk.Label(fut_row, text="FUTURES MODE", bg=C["bg"], fg=C["label"],
                     font=F["xs"], width=18, anchor="w").pack(side="left")
            for mode, color in [("live", C["orange"]), ("demo", C["yellow"])]:
                tk.Radiobutton(fut_row, text=f"  {mode.upper()}",
                               variable=self._futures_mode_var, value=mode,
                               bg=C["bg"], fg=color, activebackground=C["bg"],
                               activeforeground=color, selectcolor=C["surface2"],
                               font=F["xs"]).pack(side="left", padx=6)
            return

        # ── ENGINE TABS ───────────────────────────────────────────────
        profiles = settings.get("profiles", {})
        prof     = profiles.get(slot, {})
        def _ps(key, default):
            return prof.get(key, settings.get(key, default))

        coins_raw = _ps("coins", ["BTC"])
        coins_str = ", ".join(coins_raw) if isinstance(coins_raw, list) else str(coins_raw)

        _section("TRADING CONFIGURATION", C["cyan"])
        _field("COINS",             "coins_str",            coins_str)
        _field("TRADE START LEVEL", "trade_start_level",    str(_ps("trade_start_level", 3)))
        _field("ALLOCATION %",      "start_allocation_pct", str(_ps("start_allocation_pct", 0.005)))
        _field("DCA LEVELS (%)",    "dca_levels",
               ", ".join(str(x) for x in _ps("dca_levels", [-2.5,-5,-10,-20,-30,-40,-50])))
        _field("MAX DCA / 24H",     "max_dca_buys_per_24h", str(_ps("max_dca_buys_per_24h", 2)))

        _section("RISK MANAGEMENT", C["yellow"])
        _field("USDT RESERVE FLOOR %",  "usdt_reserve_pct",      str(_ps("usdt_reserve_pct", 0.40)))
        _field("MAX COIN EXPOSURE %",   "max_coin_exposure_pct", str(_ps("max_coin_exposure_pct", 0.40)))
        _field("MAX CONCURRENT TRADES", "max_concurrent_trades", str(_ps("max_concurrent_trades", 5)))

        if "futures" in slot:
            _section("FUTURES SETTINGS", C["orange"])
            _field("FUTURES LEVERAGE",   "futures_leverage",   str(_ps("futures_leverage", 1)))
            _field("FUTURES DCA LEVELS", "futures_dca_levels",
                   ", ".join(str(x) for x in _ps("futures_dca_levels", [2.5,5,10,20,30,40,50])))

    def _api(self):
        APISetupDialog(self, BASE_DIR)

    def _test_telegram(self):
        import threading
        token   = self._vars.get("telegram_token", tk.StringVar()).get().strip()
        chat_id = self._vars.get("telegram_chat_id", tk.StringVar()).get().strip()
        if self._tg_status:
            if not token or not chat_id:
                self._tg_status.config(text="Enter token and chat ID first.", fg=C["red"])
                return
            self._tg_status.config(text="Testing …", fg=C["yellow"])
        def _do_test():
            try:
                import pt_telegram as tg, json
                _tmp = BASE_DIR / "gui_settings.json"
                try:
                    with open(_tmp) as _f: _cur = json.load(_f)
                except Exception: _cur = {}
                _cur["telegram_token"]   = token
                _cur["telegram_chat_id"] = chat_id
                with open(_tmp, "w") as _f: json.dump(_cur, _f, indent=2)
                ok  = tg.test_connection()
                msg = "✅ Connected!" if ok else "❌ Failed — check token/chat ID"
                col = C["green"] if ok else C["red"]
            except Exception as exc:
                msg = f"❌ Error: {exc}"
                col = C["red"]
            if self._tg_status:
                self._tg_status.config(text=msg, fg=col)
        threading.Thread(target=_do_test, daemon=True).start()

    def _save(self):
        def parse_coins(s):
            return [c.strip().upper() for c in s.split(",") if c.strip()]
        def parse_dca(s):
            try:    return [float(x.strip()) for x in s.split(",") if x.strip()]
            except: return [-2.5,-5.0,-10.0,-20.0,-30.0,-40.0,-50.0]
        def _pf(key, default):
            try:    return float(self._vars[key].get())
            except: return default
        def _pi(key, default):
            try:    return int(self._vars[key].get())
            except: return default

        slot = self._active_profile.get()

        if slot == "global":
            # Save global settings
            existing = dict(self._settings_ref)
            existing["neural_folder"]    = self._vars.get("neural_folder", tk.StringVar(value=str(BASE_DIR))).get().strip()
            existing["telegram_token"]   = self._vars.get("telegram_token", tk.StringVar()).get().strip()
            existing["telegram_chat_id"] = self._vars.get("telegram_chat_id", tk.StringVar()).get().strip()
            existing["testnet"]          = self._spot_mode_var.get() == "demo"
            existing["spot_mode"]        = self._spot_mode_var.get()
            existing["futures_mode"]     = self._futures_mode_var.get()
            existing["futures_testnet"]  = self._futures_mode_var.get() == "demo"
            self._on_save(existing)
        else:
            # Save engine profile
            profile_data = {
                "coins":                 parse_coins(self._vars.get("coins_str", tk.StringVar(value="BTC")).get()),
                "trade_start_level":     _pi("trade_start_level", 3),
                "start_allocation_pct":  _pf("start_allocation_pct", 0.005),
                "dca_levels":            parse_dca(self._vars.get("dca_levels", tk.StringVar()).get()),
                "max_dca_buys_per_24h":  _pi("max_dca_buys_per_24h", 2),
                "usdt_reserve_pct":      _pf("usdt_reserve_pct", 0.40),
                "max_coin_exposure_pct": _pf("max_coin_exposure_pct", 0.40),
                "max_concurrent_trades": _pi("max_concurrent_trades", 5),
                "futures_leverage":      _pi("futures_leverage", 1),
                "futures_dca_levels":    parse_dca(self._vars.get("futures_dca_levels", tk.StringVar(value="2.5,5,10,20,30,40,50")).get()),
            }
            existing = dict(self._settings_ref)
            profiles = existing.get("profiles", {})
            profiles[slot] = profile_data
            existing["profiles"] = profiles
            existing.update(profile_data)
            self._on_save(existing)
        self.destroy()


class DarkScrollbar(tk.Canvas):
    """
    Custom vertical scrollbar painted in the dashboard dark theme.
    Drop-in replacement for ttk.Scrollbar — same command/set interface.
    Track: dark surface  Thumb: cyan accent with hover state
    """

    TRACK_COLOR = C["surface"]
    THUMB_COLOR = C["border2"]
    THUMB_HOVER = C["cyan"]
    WIDTH       = 8

    def __init__(self, parent, command=None, **kw):
        super().__init__(parent,
                         width=self.WIDTH,
                         bg=self.TRACK_COLOR,
                         highlightthickness=0,
                         bd=0, **kw)
        self._command  = command
        self._thumb_y0 = 0.0
        self._thumb_y1 = 1.0
        self._drag_start_y   = 0
        self._drag_start_pos = 0.0
        self._hover = False

        self.bind("<Configure>",    self._draw)
        self.bind("<ButtonPress-1>",self._on_press)
        self.bind("<B1-Motion>",    self._on_drag)
        self.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<Enter>", lambda _: self._set_hover(True))
        self.bind("<Leave>", lambda _: self._set_hover(False))
        self.bind("<MouseWheel>",   self._on_wheel)

    def set(self, lo: str, hi: str):
        """Called by the scrolled widget to update thumb position."""
        self._thumb_y0 = float(lo)
        self._thumb_y1 = float(hi)
        self._draw()

    def _draw(self, _=None):
        self.delete("all")
        h = self.winfo_height() or 200
        w = self.winfo_width()  or self.WIDTH

        # Track
        self.create_rectangle(0, 0, w, h,
                               fill=self.TRACK_COLOR, outline="")

        # Thumb
        ty0 = int(self._thumb_y0 * h)
        ty1 = int(self._thumb_y1 * h)
        ty1 = max(ty1, ty0 + 20)   # minimum thumb height
        color = self.THUMB_HOVER if self._hover else self.THUMB_COLOR
        r = 3   # rounded corners radius
        self._round_rect(0, ty0, w, ty1, r, color)

    def _round_rect(self, x1, y1, x2, y2, r, color):
        """Draw a rounded rectangle on the canvas."""
        self.create_arc(x1, y1, x1+r*2, y1+r*2,
                         start=90, extent=90, fill=color, outline="")
        self.create_arc(x2-r*2, y1, x2, y1+r*2,
                         start=0, extent=90, fill=color, outline="")
        self.create_arc(x1, y2-r*2, x1+r*2, y2,
                         start=180, extent=90, fill=color, outline="")
        self.create_arc(x2-r*2, y2-r*2, x2, y2,
                         start=270, extent=90, fill=color, outline="")
        self.create_rectangle(x1+r, y1, x2-r, y2, fill=color, outline="")
        self.create_rectangle(x1, y1+r, x2, y2-r, fill=color, outline="")

    def _set_hover(self, state: bool):
        self._hover = state
        self._draw()

    def _on_press(self, event):
        h = self.winfo_height() or 200
        ty0 = self._thumb_y0 * h
        ty1 = self._thumb_y1 * h
        if ty0 <= event.y <= ty1:
            # Click on thumb — start drag
            self._drag_start_y   = event.y
            self._drag_start_pos = self._thumb_y0
        else:
            # Click on track — page up/down
            if event.y < ty0:
                self._command("scroll", -1, "pages")
            else:
                self._command("scroll",  1, "pages")

    def _on_drag(self, event):
        if self._command is None:
            return
        h = self.winfo_height() or 200
        delta    = (event.y - self._drag_start_y) / h
        new_pos  = self._drag_start_pos + delta
        new_pos  = max(0.0, min(1.0 - (self._thumb_y1 - self._thumb_y0), new_pos))
        self._command("moveto", new_pos)

    def _on_release(self, _=None):
        pass

    def _on_wheel(self, event):
        if self._command:
            direction = -1 if event.delta > 0 else 1
            self._command("scroll", direction, "units")

# ─────────────────────────────────────────────────────────────────────────────
# NeonDropdown  — custom styled dropdown replacing ttk.Combobox
# ─────────────────────────────────────────────────────────────────────────────
class NeonDropdown(tk.Frame):
    """
    Custom dropdown that shows only the current value as a clean text label.
    Click it → a floating popup menu appears with all choices.
    No ttk styling headaches — pure Tkinter canvas + Toplevel popup.
    """

    def __init__(self, parent, options: list, initial: str,
                 on_change=None, width=160):
        super().__init__(parent, bg=C["chrome"])
        self._choices   = options
        self._value     = tk.StringVar(value=initial)
        self._on_change = on_change
        self._popup     = None
        self._width     = width

        # Main button-like frame
        self._btn_frame = tk.Frame(self, bg=C["surface"],
                                    highlightbackground=C["border2"],
                                    highlightthickness=1,
                                    cursor="hand2")
        self._btn_frame.pack(fill="both", expand=True)

        # Left color accent bar (changes with mode)
        self._accent = tk.Frame(self._btn_frame, width=3, bg=C["green"])
        self._accent.pack(side="left", fill="y")

        # Value label
        self._lbl = tk.Label(self._btn_frame,
                              textvariable=self._value,
                              bg=C["surface"], fg=C["text"],
                              font=("Courier New",  8, "bold"),
                              width=16, anchor="w",
                              padx=8, pady=4)
        self._lbl.pack(side="left", fill="both", expand=True)

        # Arrow indicator
        self._arrow = tk.Label(self._btn_frame, text="▾",
                                bg=C["surface"], fg=C["muted"],
                                font=("Courier New",  8), padx=6)
        self._arrow.pack(side="right")

        # Hover effects
        for w in [self._btn_frame, self._lbl, self._arrow, self._accent]:
            w.bind("<Enter>",  self._on_enter)
            w.bind("<Leave>",  self._on_leave)
            w.bind("<Button-1>", self._toggle_popup)

    def _on_enter(self, _=None):
        self._btn_frame.config(highlightbackground=C["cyan"])
        self._lbl.config(bg=C["surface2"])
        self._arrow.config(bg=C["surface2"], fg=C["cyan"])

    def _on_leave(self, _=None):
        if self._popup and self._popup.winfo_exists():
            return
        self._btn_frame.config(highlightbackground=C["border2"])
        self._lbl.config(bg=C["surface"])
        self._arrow.config(bg=C["surface"], fg=C["muted"])

    def _toggle_popup(self, _=None):
        if self._popup and self._popup.winfo_exists():
            self._close_popup()
        else:
            self._open_popup()

    def _open_popup(self):
        self._popup = tk.Toplevel(self)
        self._popup.overrideredirect(True)
        self._popup.configure(bg=C["border"])

        # Position below the dropdown button
        self.update_idletasks()
        x = self.winfo_rootx()
        y = self.winfo_rooty() + self.winfo_height()
        self._popup.geometry(f"+{x}+{y}")

        # Mode config for colors
        for i, opt in enumerate(self._choices):
            cfg   = MODES.get(opt, {})
            color = cfg.get("color", C["text"])
            is_selected = (opt == self._value.get())

            row = tk.Frame(self._popup,
                            bg=C["surface2"] if is_selected else C["surface"],
                            cursor="hand2")
            row.pack(fill="x")

            # Left accent
            tk.Frame(row, width=3, bg=color).pack(side="left", fill="y")

            # Label
            lbl = tk.Label(row, text=f"  {opt}  ",
                           bg=C["surface2"] if is_selected else C["surface"],
                           fg=color if is_selected else C["text2"],
                           font=("Courier New", 10,
                                 "bold" if is_selected else "normal"),
                           anchor="w", padx=4, pady=6,
                           width=18)
            lbl.pack(side="left", fill="both", expand=True)

            # Checkmark for selected
            if is_selected:
                tk.Label(row, text="✓", bg=C["surface2"],
                         fg=color, font=("Courier New",  8),
                         padx=8).pack(side="right")

            # Hover + click bindings
            def _hover_in(e, r=row, l=lbl, s=is_selected):
                r.config(bg=C["surface2"])
                l.config(bg=C["surface2"])
            def _hover_out(e, r=row, l=lbl, s=is_selected):
                bg = C["surface2"] if s else C["surface"]
                r.config(bg=bg); l.config(bg=bg)
            def _click(e, o=opt):
                self._select(o)

            for w in [row, lbl]:
                w.bind("<Enter>",   _hover_in)
                w.bind("<Leave>",   _hover_out)
                w.bind("<Button-1>", _click)

        # Hairline border around popup
        self._popup.config(highlightbackground=C["border2"],
                            highlightthickness=1)

        # Close on click outside
        self._popup.bind("<FocusOut>", lambda _: self._close_popup())
        self._popup.focus_set()

    def _select(self, option: str):
        self._value.set(option)
        self._close_popup()
        # Update accent color
        cfg   = MODES.get(option, {})
        color = cfg.get("color", C["green"])
        self._accent.config(bg=color)
        self._on_leave()
        if self._on_change:
            self._on_change(option)

    def _close_popup(self):
        if self._popup and self._popup.winfo_exists():
            self._popup.destroy()
        self._popup = None
        self._on_leave()

    def get(self) -> str:
        return self._value.get()

    def set(self, value: str):
        self._value.set(value)
        cfg   = MODES.get(value, {})
        color = cfg.get("color", C["green"])
        self._accent.config(bg=color)

# ─────────────────────────────────────────────────────────────────────────────
# Mode configuration — drives combobox, colors, KPI themes, button labels
# ─────────────────────────────────────────────────────────────────────────────
MODES = {
    "SPOT  LIVE":     {"type": "spot",    "live": True,  "color": C["green"],  "beacon": "● LIVE",    "slot": "spot_live"},
    "SPOT  DEMO":     {"type": "spot",    "live": False, "color": C["yellow"], "beacon": "● DEMO",    "slot": "spot_demo"},
    "FUTURES  LIVE":  {"type": "futures", "live": True,  "color": C["orange"], "beacon": "● LIVE",    "slot": "futures_live"},
    "FUTURES  DEMO":  {"type": "futures", "live": False, "color": C["yellow"], "beacon": "● DEMO",    "slot": "futures_demo"},
}
MODE_NAMES = list(MODES.keys())

# ─────────────────────────────────────────────────────────────────────────────
# Top Bar (animated clock + branding)
# ─────────────────────────────────────────────────────────────────────────────
class TopBar(tk.Frame):
    """
    Fixed chrome top bar.
    Layout: [brand] [MODE COMBOBOX] [beacon+status] [progress] [clock] ... [buttons]
    """

    def __init__(self, parent, hub: "PowerTraderHub", **kw):
        super().__init__(parent, bg=C["chrome"], height=44, **kw)
        self.pack_propagate(False)
        self._hub = hub

        # ── LEFT: brand ───────────────────────────────────────────────
        brand = tk.Frame(self, bg=C["chrome"])
        brand.pack(side="left", padx=(14, 0))
        tk.Frame(brand, bg=C["cyan"], width=4, height=22).pack(
            side="left", padx=(0, 8))
        tk.Label(brand, text="POWERTRADER", bg=C["chrome"],
                 fg=C["text"], font=("Courier New",  8, "bold")).pack(side="left")
        tk.Label(brand, text=" BINANCE", bg=C["chrome"],
                 fg=C["cyan"], font=("Courier New",  8, "bold")).pack(side="left")

        # ── MODE DROPDOWN (NeonDropdown — clean, styled) ─────────────
        initial_mode = hub._settings.get("active_mode", "SPOT  DEMO")
        self._mode_dropdown = NeonDropdown(
            self,
            options=MODE_NAMES,
            initial=initial_mode,
            on_change=self._on_mode_select,
        )
        self._mode_dropdown.pack(side="left", padx=(14, 0), pady=4)

        # ── ENGINE INDICATORS — 4 colored dots always visible ────────
        ind_wrap = tk.Frame(self, bg=C["chrome"])
        ind_wrap.pack(side="left", padx=(16, 0))

        # Labels above dots
        lbl_row = tk.Frame(ind_wrap, bg=C["chrome"])
        lbl_row.pack()
        dot_row = tk.Frame(ind_wrap, bg=C["chrome"])
        dot_row.pack()

        self._engine_dots  = {}   # key → dot Label
        self._engine_lbls  = {}   # key → text Label
        _ind_defs = [
            ("spot_live",    "SL",  C["green"]),
            ("spot_demo",    "SD",  C["yellow"]),
            ("fut_live",     "FL",  C["orange"]),
            ("fut_demo",     "FD",  C["cyan"]),
        ]
        for key, abbr, color in _ind_defs:
            # Text label
            lbl = tk.Label(lbl_row, text=abbr, bg=C["chrome"],
                           fg=C["muted"], font=("Courier New",  8))
            lbl.pack(side="left", padx=4)
            self._engine_lbls[key] = lbl
            # Dot indicator
            dot = tk.Label(dot_row, text="●", bg=C["chrome"],
                           fg=C["border"], font=("Courier New",  8))
            dot.pack(side="left", padx=4)
            self._engine_dots[key] = (dot, color)

        # ── RIGHT: control buttons ────────────────────────────────────
        ctrl = tk.Frame(self, bg=C["chrome"])
        ctrl.pack(side="right", padx=12)

        self._btn_sett   = NeonButton(ctrl, "SETTINGS", C["purple"],
                                       hub._open_settings, btn_w=90, btn_h=26)
        self._btn_trades = NeonButton(ctrl, "TRADES",   C["yellow"],
                                       hub._open_trades,   btn_w=80, btn_h=26)
        self._btn_train  = NeonButton(ctrl, "TRAIN",    C["cyan"],
                                       hub._train_all,     btn_w=70, btn_h=26)
        self._btn_stop   = NeonButton(ctrl, "STOP",     C["red"],
                                       hub._stop_active,   btn_w=70, btn_h=26)
        self._btn_start  = NeonButton(ctrl, "START",    C["green"],
                                       hub._start_active,  btn_w=80, btn_h=26)

        for b in [self._btn_sett, self._btn_trades, self._btn_train,
                  self._btn_stop, self._btn_start]:
            b.pack(side="right", padx=2)

        self._btn_stop.config_state(False)

        # ── CENTRE: status beacon + progress + clock ──────────────────
        mid = tk.Frame(self, bg=C["chrome"])
        mid.pack(side="left", padx=20)

        self._beacon = tk.Label(mid, text="●", bg=C["chrome"],
                                 fg=C["muted"], font=("Courier New",  8))
        self._beacon.pack(side="left")
        self._status_text = tk.Label(mid, text="OFFLINE", bg=C["chrome"],
                                      fg=C["muted"], font=F["md_b"],
                                      width=12, anchor="w")
        self._status_text.pack(side="left", padx=(4, 10))

        self._prog_label = tk.Label(mid, text="", bg=C["chrome"],
                                     fg=C["yellow"], font=F["xs"])
        self._prog_label.pack(side="left")
        self._progress = ttk.Progressbar(mid, length=140, mode="determinate")
        self._progress.pack(side="left", padx=(4, 0))

        self._clock = tk.Label(self, text="", bg=C["chrome"],
                                fg=C["muted"], font=F["sm"])
        self._clock.pack(side="left", padx=16)

        self._tick_clock()
        self._apply_mode_theme(initial_mode)

    # ── Mode switching ────────────────────────────────────────────────
    def _on_mode_select(self, new_mode: str):
        """Called by NeonDropdown when user picks a mode."""
        cfg     = MODES.get(new_mode, {})
        is_live = cfg.get("live", False)

        # Safety confirmation for LIVE modes
        if is_live:
            msg = (f"You are switching to:  {new_mode}\n\n"
                    "This will use REAL MONEY on a REAL Binance account.\n\n"
                    "Are you sure?")
            ok = messagebox.askyesno("Switch to LIVE mode", msg, icon="warning")
            if not ok:
                # Revert dropdown to previous mode
                prev = self._hub._settings.get("active_mode", "SPOT  DEMO")
                self._mode_dropdown.set(prev)
                return

        self._apply_mode_theme(new_mode)
        self._hub._on_mode_changed(new_mode)

    def _apply_mode_theme(self, mode: str):
        cfg   = MODES.get(mode, {})
        color = cfg.get("color", C["muted"])
        # Update start button color to match mode
        if hasattr(self, "_btn_start"):
            self._btn_start._color = color
            self._btn_start._draw()
        # Sync dropdown accent color
        if hasattr(self, "_mode_dropdown"):
            self._mode_dropdown.set(mode)

    # ── Status ────────────────────────────────────────────────────────
    def set_status(self, text: str, color: str):
        self._beacon.config(fg=color)
        self._status_text.config(text=text, fg=color)

    def update_engine_indicators(
        self,
        spot_live: bool = False,
        spot_demo: bool = False,
        fut_live:  bool = False,
        fut_demo:  bool = False,
    ):
        """
        Update the 4 engine dot indicators.
        Lit (bright color) = running.  Dark (border color) = stopped.
        Also updates the text labels to show active state.
        """
        states = {
            "spot_live": spot_live,
            "spot_demo": spot_demo,
            "fut_live":  fut_live,
            "fut_demo":  fut_demo,
        }
        for key, running in states.items():
            if key not in self._engine_dots:
                continue
            dot, on_color = self._engine_dots[key]
            dot.config(fg=on_color if running else C["border"])
            # Pulse the label brighter when running
            if key in self._engine_lbls:
                self._engine_lbls[key].config(
                    fg=on_color if running else C["muted"])

    def _tick_clock(self):
        self._clock.config(text=time.strftime("%Y-%m-%d  %H:%M:%S"))
        self.after(1000, self._tick_clock)


# ─────────────────────────────────────────────────────────────────────────────
# Main Hub
# ─────────────────────────────────────────────────────────────────────────────
class PowerTraderHub(tk.Tk):

    def __init__(self):
        super().__init__()
        self.title("PowerTrader — Binance Institutional")
        self.configure(bg=C["bg"])
        self.geometry("1280x800")
        self.minsize(1000, 640)

        self._apply_styles()

        self._settings     = _load_settings()
        self._client       = None
        # Shared thinker (1 instance serves all 4 engines)
        self._thinker_proc:      Optional[subprocess.Popen] = None
        self._thinker_running:   bool = False

        # 4 independent engine slots
        self._spot_live_proc:    Optional[subprocess.Popen] = None
        self._spot_demo_proc:    Optional[subprocess.Popen] = None
        self._fut_live_proc:     Optional[subprocess.Popen] = None
        self._fut_demo_proc:     Optional[subprocess.Popen] = None

        # Legacy aliases used by KPI/refresh code
        self._trader_proc:       Optional[subprocess.Popen] = None
        self._futures_proc:      Optional[subprocess.Popen] = None

        # Running state per slot
        self._running_slots: dict = {
            "spot_live": False,
            "spot_demo": False,
            "fut_live":  False,
            "fut_demo":  False,
        }

        # Client per slot (for balance/price fetching)
        self._clients: dict = {
            "spot_live": None,
            "spot_demo": None,
            "fut_live":  None,
            "fut_demo":  None,
        }

        # Legacy aliases (kept for existing refresh/chart code)
        self._running         = False
        self._futures_running = False
        self._futures_client  = None
        self._coin_cards:  Dict[str, CoinCard] = {}
        self._proc_rows:   Dict[str, ProcessRow] = {}
        self._kpi_tiles:   Dict[str, KPITile] = {}
        self._price_history: Dict[str, Deque[float]] = {}
        self._session_start = time.time()
        self._trade_count  = 0

        self._build_ui()
        self._check_credentials_on_start()
        self._start_refresh_loop()

    # ── TTK Styles ────────────────────────────────────────────────────────
    def _apply_styles(self):
        s = ttk.Style(self)
        s.theme_use("default")
        for name, bg in [("Yellow", C["yellow"]), ("Cyan", C["cyan"]),
                         ("Green", C["green"]), ("Purple", C["purple"])]:
            s.configure(f"{name}.Horizontal.TProgressbar",
                        troughcolor=C["border2"], background=bg,
                        bordercolor=C["border2"],
                        lightcolor=bg, darkcolor=bg)

    # ── Full UI build ─────────────────────────────────────────────────────
    def _build_ui(self):

        # ── TOP BAR ───────────────────────────────────────────────────────
        self._topbar = TopBar(self, self)
        self._topbar.pack(fill="x", side="top")
        _hairline(self, C["cyan"]).pack(fill="x", side="top")

        # ── KPI CONTAINER — fixed position, always packed here ──────────
        # A single outer container that stays in place.
        # Inner spot/futures rows show/hide inside it using pack/pack_forget.
        # This avoids re-packing mid-layout which breaks ordering on Windows.

        self._kpi_container = tk.Frame(self, bg=C["bg"])
        self._kpi_container.pack(fill="x", side="top")

        # Spot KPI row (inside container)
        self._kpi_frame_spot = tk.Frame(self._kpi_container, bg=C["bg"])
        kpi_spot_defs = [
            ("USDT BALANCE",  "bal",      C["cyan"]),
            ("SPOT TRADES",   "trades",   C["yellow"]),
            ("SPOT DEPLOYED", "deployed", C["red"]),
            ("SPOT ENGINE",   "engine",   C["purple"]),
        ]
        for i, (label, key, color) in enumerate(kpi_spot_defs):
            tile = KPITile(self._kpi_frame_spot, label, color)
            tile.pack(side="left", fill="x", expand=True,
                      padx=(0 if i == 0 else 1, 0))
            self._kpi_tiles[key] = tile

        self._kpi_hairline_spot = _hairline(self._kpi_container, C["border2"])

        # Futures KPI row (inside container)
        self._kpi_frame_futures = tk.Frame(self._kpi_container, bg=C["bg"])
        kpi_fut_defs = [
            ("FUTURES BALANCE",  "fut_bal",      C["orange"]),
            ("SHORT POSITIONS",  "fut_trades",   C["red"]),
            ("MARGIN DEPLOYED",  "fut_deployed", C["red"]),
            ("FUTURES ENGINE",   "fut_engine",   C["orange"]),
        ]
        for i, (label, key, color) in enumerate(kpi_fut_defs):
            tile = KPITile(self._kpi_frame_futures, label, color)
            tile.pack(side="left", fill="x", expand=True,
                      padx=(0 if i == 0 else 1, 0))
            self._kpi_tiles[key] = tile

        self._kpi_hairline_fut = _hairline(self._kpi_container, C["border2"])

        # Separator after the whole KPI container
        _hairline(self, C["border2"]).pack(fill="x", side="top")

        # ── BODY: LEFT + CENTRE + RIGHT ───────────────────────────────────
        body = tk.Frame(self, bg=C["bg"])
        body.pack(fill="both", expand=True, side="top")

        # LEFT process panel
        left = tk.Frame(body, bg=C["surface"], width=220)
        left.pack(side="left", fill="y")
        left.pack_propagate(False)
        self._build_left_panel(left)

        _hairline(body, C["border2"], orient="v").pack(side="left", fill="y")

        # RIGHT signal detail panel
        right = tk.Frame(body, bg=C["surface"], width=220)
        right.pack(side="right", fill="y")
        right.pack_propagate(False)
        self._build_right_panel(right)

        _hairline(body, C["border2"], orient="v").pack(side="right", fill="y")

        # CENTRE coin matrix
        centre = tk.Frame(body, bg=C["bg"])
        centre.pack(side="left", fill="both", expand=True)
        self._build_centre(centre)

        _hairline(self, C["border2"]).pack(fill="x", side="top")

        # ── LOG TERMINAL ──────────────────────────────────────────────────
        self._build_log_terminal(self)

        # Apply initial KPI strip visibility (after all widgets are built)
        self.after(0, self._update_kpi_strip)

    # ── Left Panel ────────────────────────────────────────────────────────
    def _build_left_panel(self, parent):
        _section_label(parent, "PROCESSES").pack(anchor="w", padx=8, pady=(12, 6))
        _hairline(parent, C["border"]).pack(fill="x")

        proc_defs = [
            ("HUB",          "hub"),
            ("THINKER",      "thinker"),
            ("SPOT LIVE",    "spot_live"),
            ("SPOT DEMO",    "spot_demo"),
            ("FUTURES LIVE", "fut_live"),
            ("FUTURES DEMO", "fut_demo"),
            ("TRAINER",      "trainer"),
        ]
        for name, key in proc_defs:
            row = ProcessRow(parent, name)
            row.pack(fill="x", pady=1)
            self._proc_rows[key] = row

        # Hub is always "running" since we're here
        self._proc_rows["hub"].set("RUNNING", C["green"])

        _hairline(parent, C["border"]).pack(fill="x", pady=(8, 0))
        _section_label(parent, "SYSTEM").pack(anchor="w", padx=8, pady=(10, 6))
        _hairline(parent, C["border"]).pack(fill="x")

        self._sys_rows: Dict[str, tk.Label] = {}
        sys_fields = [
            ("NETWORK", "LIVE"),
            ("EXCHANGE", "BINANCE"),
            ("POLL",    "5s"),
            ("SIGNAL",  "30s"),
        ]
        for label, default in sys_fields:
            row = tk.Frame(parent, bg=C["surface"])
            row.pack(fill="x", padx=8, pady=2)
            tk.Label(row, text=label, bg=C["surface"], fg=C["label"],
                     font=F["xs"], width=10, anchor="w").pack(side="left")
            val = tk.Label(row, text=default, bg=C["surface"],
                           fg=C["text2"], font=F["xs"])
            val.pack(side="right")
            self._sys_rows[label] = val

        _hairline(parent, C["border"]).pack(fill="x", pady=(8, 0))
        _section_label(parent, "SECURITY").pack(anchor="w", padx=8, pady=(10, 6))
        _hairline(parent, C["border"]).pack(fill="x")

        sec_rows = [("STORAGE", "KEYCHAIN"), ("ENCRYPTION", "AES-256"),
                    ("KDF", "PBKDF2")]
        for label, val in sec_rows:
            row = tk.Frame(parent, bg=C["surface"])
            row.pack(fill="x", padx=8, pady=2)
            tk.Label(row, text=label, bg=C["surface"], fg=C["label"],
                     font=F["xs"], width=12, anchor="w").pack(side="left")
            tk.Label(row, text=val, bg=C["surface"], fg=C["green"],
                     font=F["xs"]).pack(side="right")

    # ── Right Signal Panel ────────────────────────────────────────────────
    def _build_right_panel(self, parent):
        _section_label(parent, "SIGNAL DETAIL").pack(anchor="w", padx=8, pady=(12, 6))
        _hairline(parent, C["border"]).pack(fill="x")

        self._sig_detail_frame = tk.Frame(parent, bg=C["surface"])
        self._sig_detail_frame.pack(fill="both", expand=True, padx=8, pady=6)
        self._sig_detail_widgets: Dict[str, dict] = {}

    def _rebuild_signal_detail(self, coins: List[str]):
        for w in self._sig_detail_frame.winfo_children():
            w.destroy()
        self._sig_detail_widgets = {}

        for i, coin in enumerate(coins):
            color = COIN_COLORS[i % len(COIN_COLORS)]
            sect = tk.Frame(self._sig_detail_frame, bg=C["surface"])
            sect.pack(fill="x", pady=(0, 8))

            # Coin label + color pip
            hdr = tk.Frame(sect, bg=C["surface"])
            hdr.pack(fill="x")
            tk.Frame(hdr, bg=color, width=3, height=12).pack(side="left", padx=(0, 5))
            tk.Label(hdr, text=coin, bg=C["surface"], fg=color,
                     font=F["sm_b"]).pack(side="left")

            # Per-timeframe rows
            tf_frame = tk.Frame(sect, bg=C["surface"])
            tf_frame.pack(fill="x", padx=4, pady=(3, 0))
            tf_widgets = {}
            for tf in ["1hr", "4hr", "1day", "1wk"]:
                row = tk.Frame(tf_frame, bg=C["surface"])
                row.pack(fill="x")
                tk.Label(row, text=tf, bg=C["surface"], fg=C["label"],
                         font=F["xs"], width=5, anchor="w").pack(side="left")
                lm = LevelMeter(row, C["green"], btn_w=28, btn_h=5)
                lm.pack(side="left", padx=(2, 2))
                sm = LevelMeter(row, C["red"], btn_w=28, btn_h=5)
                sm.pack(side="left")
                tf_widgets[tf] = (lm, sm)

            self._sig_detail_widgets[coin] = tf_widgets

            if i < len(coins) - 1:
                _hairline(self._sig_detail_frame, C["border"]).pack(fill="x", pady=(0, 6))

    def _update_signal_detail(self, coin: str, signals: dict):
        if coin not in self._sig_detail_widgets:
            return
        cs = signals.get(coin, {})
        for tf, (lm, sm) in self._sig_detail_widgets[coin].items():
            vals = cs.get(tf, [0, 0])
            if isinstance(vals, list) and len(vals) >= 2:
                lm.set_level(int(vals[0]))
                sm.set_level(int(vals[1]))

    # ── Centre Coin Matrix ────────────────────────────────────────────────
    def _build_centre(self, parent):
        header = tk.Frame(parent, bg=C["bg"])
        header.pack(fill="x", padx=12, pady=(8, 0))
        _section_label(header, "COIN MATRIX").pack(side="left")
        self._coin_count_lbl = tk.Label(header, text="", bg=C["bg"],
                                         fg=C["muted"], font=F["xs"])
        self._coin_count_lbl.pack(side="right")

        # Scrollable canvas for coin tiles
        outer = tk.Frame(parent, bg=C["bg"])
        outer.pack(fill="both", expand=True, padx=10, pady=6)

        self._tiles_canvas = tk.Canvas(outer, bg=C["bg"],
                                        highlightthickness=0)
        scrollbar = DarkScrollbar(outer, command=self._tiles_canvas.yview)
        self._tiles_canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self._tiles_canvas.pack(side="left", fill="both", expand=True)

        self._tiles_frame = tk.Frame(self._tiles_canvas, bg=C["bg"])
        self._tiles_window = self._tiles_canvas.create_window(
            (0, 0), window=self._tiles_frame, anchor="nw")

        self._tiles_frame.bind("<Configure>", self._on_tiles_configure)
        self._tiles_canvas.bind("<Configure>", self._on_canvas_configure)

        self._rebuild_coin_cards()

    def _on_tiles_configure(self, _=None):
        self._tiles_canvas.configure(
            scrollregion=self._tiles_canvas.bbox("all"))

    def _on_canvas_configure(self, event):
        self._tiles_canvas.itemconfig(
            self._tiles_window, width=event.width)

    def _rebuild_coin_cards(self):
        for w in self._tiles_frame.winfo_children():
            w.destroy()
        self._coin_cards = {}
        coins = _coin_list(self._settings)

        COLS = 3
        for c in range(COLS):
            self._tiles_frame.columnconfigure(c, weight=1)

        for i, coin in enumerate(coins):
            color = COIN_COLORS[i % len(COIN_COLORS)]
            card  = CoinCard(self._tiles_frame, coin, color, hub=self)
            card.grid(row=i // COLS, column=i % COLS,
                      padx=5, pady=5, sticky="nsew")
            self._coin_cards[coin] = card
            self._price_history.setdefault(coin, deque(maxlen=60))

        self._coin_count_lbl.config(
            text=f"{len(coins)} INSTRUMENT{'S' if len(coins) != 1 else ''}")

        self._rebuild_signal_detail(coins)

    # ── Credential check ──────────────────────────────────────────────────
    def _check_credentials_on_start(self):
        self._syslog("── PowerTrader starting ──", "sys")
        self._syslog(f"Base dir: {BASE_DIR}", "info")
        from pt_credentials import credentials_exist
        if not credentials_exist(BASE_DIR):
            self._log("No API credentials found — open Settings › API Setup.", "warn")
            self.after(700, lambda: APISetupDialog(self, BASE_DIR))
        else:
            self._log("Credentials verified. System ready.", "ok")

    def _get_client(self, mode: str = None):
        """
        Load spot client.
        mode: "live" or "demo" — defaults to settings spot_mode.
        Demo uses Binance Spot Testnet (testnet.binance.vision).
        Live uses real Binance Spot API.
        """
        from pt_credentials import load_credentials, credentials_exist
        from pt_binance import BinanceClient
        if mode is None:
            mode = self._settings.get("spot_mode", "live")
        is_demo = (mode == "demo")

        # Choose the right credential slot — NO silent fallback for DEMO
        # Demo MUST use testnet keys, never live keys (different server/balance)
        cred_key = "spot_demo" if is_demo else "spot_live"

        slot_label = "SPOT DEMO" if is_demo else "SPOT LIVE"
        server     = "testnet.binance.vision" if is_demo else "api.binance.com"
        self._syslog(f"Checking {slot_label} credentials  slot={cred_key}", "check")

        if is_demo and not credentials_exist(BASE_DIR, slot=cred_key):
            self._syslog(f"✗ No {slot_label} keys found in slot [{cred_key}]", "error")
            self._syslog("  → Go to Settings → API Setup → SPOT DEMO tab", "warn")
            messagebox.showerror(
                "Spot Demo Keys Not Found",
                "No SPOT DEMO API keys configured.\n\n"
                "Use your real Binance API keys — same ones\n"
                "as Futures Demo (demo-api.binance.com).\n\n"
                "Settings → API Setup → SPOT DEMO tab\n"
                "Paste your Binance API Key and Secret."
            )
            return None

        if not is_demo and not credentials_exist(BASE_DIR, slot=cred_key):
            self._syslog(f"✗ No SPOT LIVE keys in slot [{cred_key}] — trying default", "warn")
            if not credentials_exist(BASE_DIR):
                self._syslog("✗ No credentials found in any slot", "error")
                messagebox.showerror("No Credentials",
                    "No SPOT LIVE API keys found. "
                    "Go to Settings → API Setup → SPOT LIVE tab.")
                return None

        try:
            self._syslog(f"Loading credentials from slot [{cred_key}]", "cred")
            ak, sk = load_credentials(BASE_DIR, slot=cred_key)
            self._syslog(f"Connecting to {server} …", "check")
            c = BinanceClient(ak, sk, testnet=is_demo)
            del ak, sk
            mode_str = "DEMO — testnet.binance.vision" if is_demo else "LIVE — api.binance.com"
            self._syslog(f"✓ Connected [{mode_str}]", "ok")
            # Verify by fetching balance
            try:
                bal = c.get_usdt_balance()
                pass  # Balance shown in KPI tile
            except Exception as be:
                self._syslog(f"⚠ Balance check failed: {be}", "warn")
            self._log(f"Spot client connected  [{mode_str}]", "sys")
            return c
        except Exception as exc:
            self._syslog(f"✗ Connection failed: {exc}", "error")
            if not is_demo:
                try:
                    self._syslog("Trying default credential slot as fallback", "warn")
                    ak, sk = load_credentials(BASE_DIR)
                    c = BinanceClient(ak, sk, testnet=False)
                    del ak, sk
                    self._syslog("✓ Connected via default slot (LIVE)", "ok")
                    self._log("Spot LIVE using default credentials slot", "warn")
                    return c
                except Exception:
                    pass
            messagebox.showerror("Credential Error", str(exc))
            return None

    def _get_futures_client(self, mode: str = None):
        """
        Load futures client.
        mode: "live" or "demo" — defaults to settings futures_mode.
        Demo uses Binance Futures Testnet (testnet.binancefuture.com).
        Live uses real Binance USDT-M Futures API.
        """
        from pt_binance_futures import BinanceFuturesClient
        from pt_credentials import load_credentials, credentials_exist
        if mode is None:
            mode = self._settings.get("futures_mode", "demo")
        is_demo = (mode == "demo")

        cred_key   = "futures_demo" if is_demo else "futures_live"
        slot_label = "FUTURES DEMO" if is_demo else "FUTURES LIVE"
        server     = "testnet.binancefuture.com" if is_demo else "fapi.binance.com"
        self._syslog(f"Checking {slot_label} credentials  slot={cred_key}", "check")

        if is_demo and not credentials_exist(BASE_DIR, slot=cred_key):
            self._syslog(f"✗ No {slot_label} keys found in slot [{cred_key}]", "error")
            self._syslog("  → Go to Settings → API Setup → FUTURES DEMO tab", "warn")
            messagebox.showerror(
                "Futures Demo Keys Not Found",
                "No FUTURES DEMO API keys configured.\n\n"
                "To get testnet keys:\n"
                "1. Go to testnet.binancefuture.com\n"
                "2. Login and generate API keys\n"
                "3. Come back → Settings → API Setup → FUTURES DEMO tab\n\n"
                "Demo mode requires separate testnet keys."
            )
            return None

        if not is_demo and not credentials_exist(BASE_DIR, slot=cred_key):
            self._syslog(f"✗ No FUTURES LIVE keys in [{cred_key}] — trying default", "warn")
            if not credentials_exist(BASE_DIR):
                self._syslog("✗ No credentials found in any slot", "error")
                messagebox.showerror("No Credentials",
                    "No FUTURES LIVE API keys found. "
                    "Go to Settings → API Setup → FUTURES LIVE tab.")
                return None

        try:
            if credentials_exist(BASE_DIR, slot=cred_key):
                self._syslog(f"Loading credentials from slot [{cred_key}]", "cred")
                ak, sk = load_credentials(BASE_DIR, slot=cred_key)
            else:
                self._syslog("Loading credentials from default slot", "cred")
                ak, sk = load_credentials(BASE_DIR)
            self._syslog(f"Connecting to {server} …", "check")
            c = BinanceFuturesClient(ak, sk, testnet=is_demo)
            del ak, sk
            mode_str = ("DEMO — testnet.binancefuture.com"
                        if is_demo else "LIVE — fapi.binance.com")
            self._syslog(f"✓ Connected [{mode_str}]", "ok")
            try:
                bal = c.get_usdt_balance()
                self._syslog(f"✓ Futures balance: ${bal:,.2f} USDT", "balance")
            except Exception as be:
                self._syslog(f"⚠ Futures balance check failed: {be}", "warn")
            self._log(f"Futures client connected  [{mode_str}]", "sys")
            return c
        except Exception as exc:
            self._syslog(f"✗ Futures connection failed: {exc}", "error")
            messagebox.showerror("Futures Credential Error", str(exc))
            return None

    # ── Footer: split left (activity) + right (system process log) ──────
    def _build_log_terminal(self, parent):
        footer = tk.Frame(parent, bg=C["chrome"], height=160)
        footer.pack(fill="x", side="bottom")
        footer.pack_propagate(False)

        _hairline(footer, C["border2"]).pack(fill="x")

        # ── shared tag setup helper ───────────────────────────────────
        def _setup_tags(widget):
            widget.tag_config("ts",        foreground=C["muted"])
            widget.tag_config("ok",        foreground=C["green"])
            widget.tag_config("warn",      foreground=C["yellow"])
            widget.tag_config("error",     foreground=C["red"])
            widget.tag_config("info",      foreground=C["text2"])
            widget.tag_config("sys",       foreground=C["cyan"])
            widget.tag_config("check",     foreground=C["purple"])
            widget.tag_config("cred",      foreground=C["orange"])
            widget.tag_config("balance",   foreground=C["cyan"])
            widget.tag_config("trade",     foreground=C["yellow"])
            # ── Institutional log tags ───────────────────────────────────
            widget.tag_config("smc_hi",    foreground="#00FF88")   # SMC score ≥7
            widget.tag_config("smc_mid",   foreground="#FFD700")   # SMC score 4-6
            widget.tag_config("smc_lo",    foreground="#FF6644")   # SMC score <4
            widget.tag_config("entry_ok",  foreground="#00FF88", font=("Courier New", 8, "bold"))
            widget.tag_config("blocked",   foreground="#FF4444")
            widget.tag_config("blocker",   foreground="#FF8844")
            widget.tag_config("regime_bull",foreground="#00CC66")
            widget.tag_config("regime_rng", foreground="#88AAFF")
            widget.tag_config("regime_vol", foreground="#FF8844")
            widget.tag_config("regime_bear",foreground="#FF4444")
            widget.tag_config("fib_ok",    foreground="#FFD700")
            widget.tag_config("fib_bad",   foreground="#666666")
            widget.tag_config("quality_a", foreground="#00FF88")
            widget.tag_config("quality_b", foreground="#FFD700")
            widget.tag_config("quality_c", foreground="#FF8844")
            widget.tag_config("coin_btc",  foreground="#F7931A")   # BTC orange
            widget.tag_config("coin_eth",  foreground="#627EEA")   # ETH blue
            widget.tag_config("coin_bnb",  foreground="#F3BA2F")   # BNB yellow
            widget.tag_config("coin_def",  foreground="#AAAAAA")   # other
            widget.tag_config("label",     foreground="#888888")   # dim labels
            widget.tag_config("value",     foreground="#CCCCCC")   # values
            widget.tag_config("sep",       foreground="#333333")   # separators
            widget.tag_config("header",    foreground="#00AAFF", font=("Courier New", 8, "bold"))

        # ── LEFT: Activity Log ────────────────────────────────────────
        left = tk.Frame(footer, bg=C["chrome"])
        left.pack(side="left", fill="both", expand=True)

        left_hdr = tk.Frame(left, bg=C["chrome"])
        left_hdr.pack(fill="x", padx=10, pady=(4, 0))
        tk.Frame(left_hdr, bg=C["cyan"], width=2,
                  height=10).pack(side="left", padx=(0, 6))
        _section_label(left_hdr, "ACTIVITY LOG").pack(side="left")
        self._log_count = tk.Label(left_hdr, text="0 events",
                                    bg=C["chrome"], fg=C["muted"],
                                    font=F["xs"])
        self._log_count.pack(side="right")

        left_body = tk.Frame(left, bg=C["chrome"])
        left_body.pack(fill="both", expand=True, padx=0, pady=(2, 4))

        self._log_text = tk.Text(
            left_body, bg=C["chrome"], fg=C["text"],
            font=("Courier New",  8), relief="flat", state="disabled",
            insertbackground=C["cyan"], selectbackground=C["purple"],
            padx=10, pady=4,
        )
        log_sb = DarkScrollbar(left_body, command=self._log_text.yview)
        self._log_text.configure(yscrollcommand=log_sb.set)
        log_sb.pack(side="right", fill="y")
        self._log_text.pack(side="left", fill="both", expand=True)
        _setup_tags(self._log_text)
        self._log_event_count = 0

        # ── Divider ───────────────────────────────────────────────────
        _hairline(footer, C["border2"], orient="v").pack(
            side="left", fill="y", padx=0)

        # ── RIGHT: System Process Log ─────────────────────────────────
        right = tk.Frame(footer, bg="#0A0E1A", width=600)
        right.pack(side="left", fill="both")
        right.pack_propagate(False)

        right_hdr = tk.Frame(right, bg="#0A0E1A")
        right_hdr.pack(fill="x", padx=10, pady=(4, 0))
        tk.Frame(right_hdr, bg="#00FF88", width=2,
                  height=10).pack(side="left", padx=(0, 6))
        tk.Label(right_hdr, text="ACTIVITY LOG",
                 bg="#0A0E1A", fg="#00FF88",
                 font=("Courier New", 8, "bold")).pack(side="left")
        tk.Label(right_hdr, text="engine output → PowerShell",
                 bg="#0A0E1A", fg="#2A6A3A",
                 font=("Courier New", 7)).pack(side="left", padx=8)
        self._syslog_count = tk.Label(right_hdr, text="0 events",
                                       bg="#0A0E1A", fg="#2A6A3A",
                                       font=("Courier New", 7))
        self._syslog_count.pack(side="right", padx=4)

        # Clear button
        NeonButton(right_hdr, "CLR", C["muted"],
                   command=self._syslog_clear,
                   btn_w=36, btn_h=16).pack(side="right", padx=4)

        right_body = tk.Frame(right, bg="#0A0E1A")
        right_body.pack(fill="both", expand=True, padx=0, pady=(2, 4))

        # CLI-style terminal: dark background, monospace, green-on-black
        self._syslog_text = tk.Text(
            right_body,
            bg="#0A0E1A",          # deep navy-black terminal bg
            fg="#00CC66",          # default green terminal text
            font=("Courier New", 8),
            relief="flat",
            state="disabled",
            insertbackground="#00FF88",
            selectbackground="#1A3A2A",
            padx=10, pady=6,
            spacing1=1,            # tighter line spacing for dense log feel
            spacing3=1,
        )
        sys_sb = DarkScrollbar(right_body, command=self._syslog_text.yview)
        self._syslog_text.configure(yscrollcommand=sys_sb.set)
        sys_sb.pack(side="right", fill="y")
        self._syslog_text.pack(side="left", fill="both", expand=True)
        _setup_tags(self._syslog_text)
        # Override tags for CLI terminal color scheme
        self._syslog_text.tag_config("ts",          foreground="#2A5A3A")   # dim green timestamp
        self._syslog_text.tag_config("header",      foreground="#00FFAA", font=("Courier New", 8, "bold"))
        self._syslog_text.tag_config("label",       foreground="#3A6A4A")   # dim green labels
        self._syslog_text.tag_config("value",       foreground="#88CCAA")   # mid green values
        self._syslog_text.tag_config("smc_hi",      foreground="#00FF88", font=("Courier New", 8, "bold"))
        self._syslog_text.tag_config("smc_mid",     foreground="#CCDD00")
        self._syslog_text.tag_config("smc_lo",      foreground="#FF6644")
        self._syslog_text.tag_config("entry_ok",    foreground="#00FF00", font=("Courier New", 8, "bold"))
        self._syslog_text.tag_config("blocked",     foreground="#FF4444", font=("Courier New", 8, "bold"))
        self._syslog_text.tag_config("blocker",     foreground="#FF8844")
        self._syslog_text.tag_config("regime_bull", foreground="#00FF88")
        self._syslog_text.tag_config("regime_rng",  foreground="#44AAFF")
        self._syslog_text.tag_config("regime_vol",  foreground="#FFAA00")
        self._syslog_text.tag_config("regime_bear", foreground="#FF4444")
        self._syslog_text.tag_config("fib_ok",      foreground="#FFDD00")
        self._syslog_text.tag_config("fib_bad",     foreground="#334433")
        self._syslog_text.tag_config("quality_a",   foreground="#00FF44", font=("Courier New", 8, "bold"))
        self._syslog_text.tag_config("quality_b",   foreground="#CCDD00")
        self._syslog_text.tag_config("quality_c",   foreground="#FF8844")
        self._syslog_text.tag_config("coin_btc",    foreground="#F7931A", font=("Courier New", 8, "bold"))
        self._syslog_text.tag_config("coin_eth",    foreground="#8899FF", font=("Courier New", 8, "bold"))
        self._syslog_text.tag_config("coin_bnb",    foreground="#F3BA2F", font=("Courier New", 8, "bold"))
        self._syslog_text.tag_config("coin_def",    foreground="#AACCAA", font=("Courier New", 8, "bold"))
        self._syslog_text.tag_config("ok",          foreground="#00FF44")
        self._syslog_text.tag_config("warn",        foreground="#FFAA00")
        self._syslog_text.tag_config("error",       foreground="#FF2222", font=("Courier New", 8, "bold"))
        self._syslog_text.tag_config("sys",         foreground="#00AAFF")
        self._syslog_text.tag_config("trade",       foreground="#FFDD00", font=("Courier New", 8, "bold"))
        self._syslog_text.tag_config("info",        foreground="#44AA66")
        self._syslog_text.tag_config("sep",         foreground="#1A3A2A")
        self._syslog_event_count = 0

    def _log(self, msg: str, level: str = "info"):
        """Write to the left activity log."""
        self._log_event_count += 1
        ts = time.strftime("%H:%M:%S")
        self._log_text.config(state="normal")
        self._log_text.insert("end", f"[{ts}]  ", "ts")
        self._log_text.insert("end", msg + "\n", level)
        self._log_text.see("end")
        self._log_text.config(state="disabled")
        self._log_count.config(text=f"{self._log_event_count} events")

    def _syslog(self, msg: str, level: str = "info"):
        """Write to the right system process log."""
        if not hasattr(self, "_syslog_text"):
            return
        self._syslog_event_count += 1
        ts = time.strftime("%H:%M:%S")
        self._syslog_text.config(state="normal")
        self._syslog_text.insert("end", f"[{ts}] ", "ts")
        self._syslog_text.insert("end", msg + "\n", level)
        self._syslog_text.see("end")
        self._syslog_text.config(state="disabled")
        self._syslog_count.config(
            text=f"{self._syslog_event_count} checks")

    def _syslog_clear(self):
        """Clear the signal engine log panel."""
        if hasattr(self, "_syslog_text"):
            self._syslog_text.config(state="normal")
            self._syslog_text.delete("1.0", "end")
            self._syslog_text.insert("end",
                "  Signal log — see PowerShell for live engine output" + chr(10), "label")
            self._syslog_text.config(state="disabled")
            self._syslog_event_count = 0
            self._syslog_count.config(text="0 checks")

    def _coin_tag(self, coin: str) -> str:
        """Return the color tag for a coin ticker."""
        return {"BTC": "coin_btc", "ETH": "coin_eth", "BNB": "coin_bnb"}.get(coin, "coin_def")

    @staticmethod
    def _regime_col_tag(regime: str) -> str:
        """Return color tag for a regime string."""
        r = regime.upper()
        if "TREND_BULL" in r or "BULL" in r: return "regime_bull"
        if "TREND_BEAR" in r or "BEAR" in r: return "regime_bear"
        if "VOLAT" in r:                      return "regime_vol"
        if "RANGE" in r:                      return "regime_rng"
        return "label"

    def _thinker_syslog(self, raw_line: str):
        """
        Parse a raw thinker print() line and write it to syslog
        with institutional color coding.

        Handles these formats:
          [Thinker] COIN L=N S=N RSI=N Fib=X SMC=N/9[bar]Q=G AW=[bar]N% ...
          [SMC/COIN] score=N/9 [bar] trend=X factors: ... blockers: ...
          [MarketAnalyzer/COIN] bias=X 1D=X 4H=X allow_long=X ...
          [Thinker/Fib] COIN zone=X trend=X ...
          [Risk/COIN] ... | [Perf/COIN] ...
          [Trader/COIN] ...
        """
        if not hasattr(self, "_syslog_text") or not raw_line.strip():
            return

        import re
        w = self._syslog_text
        w.config(state="normal")
        ts = time.strftime("%H:%M:%S")

        def _ins(text, tag="info"):
            w.insert("end", text, tag)

        _ins(f"[{ts}] ", "ts")

        line = raw_line.strip()

        # ── SMC analysis line ─────────────────────────────────────────────
        if line.startswith("[SMC/"):
            coin = re.search(r"\[SMC/(\w+)\]", line)
            coin = coin.group(1) if coin else "?"
            score_m = re.search(r"score=(\d+)/(\d+)", line)
            score   = int(score_m.group(1)) if score_m else 0
            bar_tag = "smc_hi" if score >= 7 else "smc_mid" if score >= 4 else "smc_lo"

            _ins(f"[SMC] SMC  ", "header")
            _ins(f"{coin:<4}", self._coin_tag(coin))
            _ins(f"  score=", "label")
            bar = "█" * min(score, 9) + "░" * max(0, 9 - score)
            _ins(f"{score}/9 [{bar}]", bar_tag)

            trend_m = re.search(r"trend=(\w+)", line)
            if trend_m:
                _ins(f"  trend=", "label")
                t = trend_m.group(1)
                _ins(t, "regime_bull" if t == "bullish" else "regime_bear")

            # Factors (green, compact)
            fac_m = re.search(r"factors: (.+?)(?:\s+blockers:|$)", line)
            if fac_m:
                _ins(chr(10) + "         factors: ", "label")
                for fac in fac_m.group(1).split(", "):
                    _ins(f"{fac}  ", "smc_hi")

            # Blockers (red)
            blk_m = re.search(r"blockers: (.+)$", line)
            if blk_m:
                _ins(chr(10) + "         blockers: ", "label")
                for blk in blk_m.group(1).split(", "):
                    _ins(f"{blk}  ", "blocker")

        # ── Market Analyzer line ──────────────────────────────────────────
        elif line.startswith("[MarketAnalyzer/"):
            coin = re.search(r"\[MarketAnalyzer/(\w+)\]", line)
            coin = coin.group(1) if coin else "?"

            _ins(f"[MKT] REGIME", "header")
            _ins(f"  {coin:<4}", self._coin_tag(coin))

            bias_m = re.search(r"bias=(\w+)", line)
            if bias_m:
                b = bias_m.group(1)
                _ins(f"  bias=", "label")
                _ins(b, "regime_bull" if b == "bullish" else "regime_bear" if b == "bearish" else "value")

            for tf in ["1D", "4H"]:
                tfm = re.search(tf + r"=(\w+)\((\d+)%\)", line)
                if tfm:
                    regime, conf = tfm.group(1), tfm.group(2)
                    tag = ("regime_bull" if "TREND_BULL" in regime
                           else "regime_bear" if "TREND_BEAR" in regime
                           else "regime_vol"  if "VOLATILE"  in regime
                           else "regime_rng")
                    _ins(f"  {tf}=", "label")
                    _ins(f"{regime}", tag)
                    _ins(f"({conf}%)", "muted" if int(conf) < 60 else "value")

            al_m = re.search(r"allow_long=(\w+)", line)
            if al_m:
                al = al_m.group(1)
                _ins(f"  long=", "label")
                _ins(al, "ok" if al == "True" else "blocked")

            stab_m = re.search(r"regime=(\w+)", line)
            if stab_m:
                s = stab_m.group(1)
                _ins(f"  {s}", "ok" if s == "STABLE" else "warn")

        # ── Main Thinker signal line ──────────────────────────────────────
        elif line.startswith("[Thinker]") and ("L=" in line and "SMC=" in line):
            coin_m = re.search(r"\[Thinker\]\s+(\w+)\s+L=", line)
            coin   = coin_m.group(1) if coin_m else "?"

            entry_ok = "OK ENTRY OK" in line
            _ins(f"{'>> SIGNAL' if entry_ok else '[CHK] CHECK '}", "entry_ok" if entry_ok else "label")
            _ins(f"  {coin:<4}", self._coin_tag(coin))

            # L/S
            ls_m = re.search(r"L=(\d+)\s+S=(\d+)", line)
            if ls_m:
                _ins(f"  L=", "label")
                lv = int(ls_m.group(1))
                _ins(f"{lv}", "ok" if lv >= 3 else "blocked")
                _ins(f" S=", "label")
                sv = int(ls_m.group(2))
                _ins(f"{sv}", "blocked" if sv > 0 else "ok")

            # RSI
            rsi_m = re.search(r"RSI=([\d.]+)", line)
            if rsi_m:
                rv = float(rsi_m.group(1))
                _ins(f"  RSI=", "label")
                _ins(f"{rv:.1f}", "ok" if rv < 55 else "warn" if rv < 65 else "blocked")

            # Fib
            fib_m = re.search(r"Fib=(\w+)", line)
            if fib_m:
                fib = fib_m.group(1)
                _ins(f"  Fib=", "label")
                _ins(fib, "fib_ok" if fib in ("GOLDEN","PULLBACK") else "fib_bad")

            # SMC score
            smc_m = re.search(r"SMC=(\d+)/9\[([█░]+)\]Q=([ABC?])", line)
            if smc_m:
                s, bar, q = int(smc_m.group(1)), smc_m.group(2), smc_m.group(3)
                bar_tag = "smc_hi" if s >= 7 else "smc_mid" if s >= 4 else "smc_lo"
                q_tag   = {"A":"quality_a","B":"quality_b","C":"quality_c"}.get(q,"label")
                _ins(f"  SMC=", "label")
                _ins(f"{s}/9[{bar}]", bar_tag)
                _ins(f"Q=", "label")
                _ins(q, q_tag)

            # AW
            aw_m = re.search(r"AW=\[([█░ ]+)\](\d+)%", line)
            if aw_m:
                aw_bar, aw_pct = aw_m.group(1), int(aw_m.group(2))
                _ins(f"  AW=", "label")
                _ins(f"[{aw_bar}]{aw_pct}%",
                     "smc_hi" if aw_pct >= 70 else "smc_mid" if aw_pct >= 40 else "smc_lo")

            # Regime
            for tag_str, tag in [("TREND_BULL","regime_bull"),("RANGE","regime_rng"),
                                   ("VOLATILE","regime_vol"),("TREND_BEAR","regime_bear")]:
                if tag_str in line:
                    _ins(f"  1D=", "label")
                    r1d = re.search(r"1D=(\w+)", line)
                    r4h = re.search(r"4H=(\w+)", line)
                    if r1d: _ins(r1d.group(1), tag)
                    if r4h: _ins(f" 4H={r4h.group(1)}", tag)
                    break

            # Stability
            stab_m = re.search(r"stab×([\d.]+)", line)
            if stab_m:
                sv = float(stab_m.group(1))
                _ins(f"  stab×", "label")
                _ins(f"{sv:.2f}", "ok" if sv >= 1.0 else "warn" if sv >= 0.8 else "blocked")

            # SMC tags (CHoCH, SW, FVG, OB)
            for tag_txt, tag_col in [("CHoCH","smc_hi"),("SWv","smc_hi"),("FVG^","smc_hi"),("OB","smc_hi")]:
                if tag_txt in line:
                    _ins(f" {tag_txt}", tag_col)

            # Gates / blockers
            gate_m = re.search(r"(blocked|OK ENTRY OK)\[gates=(\d+)/5\]", line)
            if gate_m:
                _ins(chr(10) + "         ", "info")
                gates = int(gate_m.group(2))
                _ins(f"gates={gates}/5 ", "ok" if gates >= 4 else "warn")
                # Individual blockers
                blk_m = re.search(r"blocked\[.*?\]: (.+)$", line)
                if blk_m:
                    _ins("-> ", "label")
                    for b in blk_m.group(1).split(", ")[:4]:  # max 4
                        _ins(f"{b}  ", "blocker")
            elif "OK ENTRY OK" in line:
                _ins(chr(10) + "         ", "info")
                _ins("OK ALL CONDITIONS MET — TRADE EXECUTING", "entry_ok")

        # ── Futures engine lines ─────────────────────────────────────────
        elif line.startswith("[Futures/") or line.startswith("[Futures]"):
            import re as _re2
            coin_m = _re2.search(r"\[Futures/(\w+)\]", line)
            coin   = coin_m.group(1) if coin_m else ""

            # In-trade diagnostic: S= L= RSI= SMC= 1D= 4H=
            if "S=" in line and "RSI=" in line and "SMC=" in line:
                # Signal row — same layout as thinker check line
                in_short  = "IN SHORT" in line
                s_m  = _re2.search(r"S=(\d+)", line)
                l_m  = _re2.search(r"L=(\d+)", line)
                rsi_m = _re2.search(r"RSI=([\d.]+)", line)
                smc_m = _re2.search(r"SMC=(\d+)/9\[([X.]+)\]Q=([A-C?])", line)
                r1d_m = _re2.search(r"1D=(\w+)", line)
                r4h_m = _re2.search(r"4H=(\w+)", line)
                bias_m = _re2.search(r"bias=(\w+)", line)
                px_m  = _re2.search(r"\$([\d,]+\.[\d]+)$", line)

                sv = int(s_m.group(1)) if s_m else 0
                lv = int(l_m.group(1)) if l_m else 0
                rv = float(rsi_m.group(1)) if rsi_m else 50.0
                ss = int(smc_m.group(1)) if smc_m else 0
                sb = smc_m.group(2) if smc_m else "........."
                sq = smc_m.group(3) if smc_m else "?"
                r1d = r1d_m.group(1) if r1d_m else "?"
                r4h = r4h_m.group(1) if r4h_m else "?"
                bias = bias_m.group(1) if bias_m else "?"
                px  = px_m.group(0) if px_m else ""

                smc_col   = "smc_hi" if ss >= 7 else "smc_mid" if ss >= 4 else "smc_lo"
                rsi_col   = "ok" if rv > 65 else "warn" if rv > 55 else "fib_bad"
                q_col     = {"A":"quality_a","B":"quality_b","C":"quality_c"}.get(sq,"label")
                bias_col  = "regime_bull" if bias=="bullish" else "regime_bear" if bias=="bearish" else "label"
                r4h_col   = self._regime_col_tag(r4h)
                pos_str   = "IN SHORT" if in_short else "idle"
                pos_tag   = "entry_ok" if in_short else "label"

                _ins(f"[FUT] ", "header")
                if coin: _ins(f"{coin:<4}", self._coin_tag(coin))
                _ins(f"  S:", "label"); _ins(str(sv), "entry_ok" if sv>=3 else "label")
                _ins(f" L:", "label"); _ins(str(lv), "blocked" if lv>0 else "label")
                _ins(f"  RSI:", "label"); _ins(f"{rv:.0f}", rsi_col)
                _ins(f"  SMC:", "label"); _ins(f"{ss}/9[{sb}]", smc_col)
                _ins(f"Q=", "label"); _ins(sq, q_col)
                _ins(f"  1D=", "label"); _ins(r1d, self._regime_col_tag(r1d))
                _ins(f" 4H=", "label"); _ins(r4h, r4h_col)
                _ins(f" bias=", "label"); _ins(bias, bias_col)
                _ins(f"  {px}", "value")
                _ins(f"  {pos_str}", pos_tag)

            elif "SHORT ENTRY" in line:
                _ins(f"[FUT] ", "header")
                if coin: _ins(f"{coin:<4}", self._coin_tag(coin))
                _ins(f"  SHORT ENTRY", "entry_ok")
                _ins(f"  {line.split('SHORT ENTRY',1)[1].strip()[:60]}", "value")

            elif "COVER" in line and ("pnl=" in line or "COVER TIGHTEN" in line):
                col = "trade" if "pnl=" in line else "warn"
                _ins(f"[FUT] ", "header")
                if coin: _ins(f"{coin:<4}", self._coin_tag(coin))
                _ins(f"  {line.split(']',1)[-1].strip()[:70]}", col)

            elif "blocked:" in line or "Reserve floor" in line or "skipping" in line.lower():
                _ins(f"[FUT] ", "header")
                if coin: _ins(f"{coin:<4}", self._coin_tag(coin))
                _ins(f"  ", "label")
                _ins(line.split("]",1)[-1].strip()[:70], "blocker")

            elif "Monitoring:" in line or "Thinker ready" in line or "starting" in line.lower():
                _ins(f"[FUT] ", "header")
                _ins(line.split("]",1)[-1].strip(), "ok")

            else:
                _ins(f"[FUT] ", "header")
                if coin: _ins(f"{coin:<4} ", self._coin_tag(coin))
                _ins(line.split("]",1)[-1].strip()[:80], "info")

        # ── Fib line ─────────────────────────────────────────────────────
        elif "[Thinker/Fib]" in line:
            coin_m = re.search(r"\[Thinker/Fib\]\s+(\w+)", line)
            coin   = coin_m.group(1) if coin_m else "?"
            zone_m = re.search(r"zone=(\w+)", line)
            trend_m= re.search(r"trend=(\w+)", line)
            zone   = zone_m.group(1)  if zone_m  else "?"
            trend  = trend_m.group(1) if trend_m else "?"
            _ins(f"[FIB] FIB   ", "header")
            _ins(f"{coin:<4}", self._coin_tag(coin))
            _ins(f"  zone=", "label")
            _ins(zone, "fib_ok" if zone in ("GOLDEN","PULLBACK","DEEP") else "fib_bad")
            _ins(f"  trend=", "label")
            _ins(trend, "regime_bull" if trend == "bullish" else "regime_bear")

        # ── Risk / Perf / Trader lines ────────────────────────────────────
        elif "[Risk/" in line or "[Perf/" in line:
            _ins(f"[CFG] RISK  {line}", "warn")

        elif "[Trader/" in line and ("ENTRY" in line or "CLOSED" in line or "LIMIT" in line):
            _ins(f"[TRD] TRADE  {line}", "trade")

        # ── Futures signal line ──────────────────────────────────────────
        elif line.startswith("[Futures/") and ("S=" in line or "IN SHORT" in line):
            coin_m = re.search(r"\[Futures/(\w+)\]", line)
            coin   = coin_m.group(1) if coin_m else "?"
            in_short = "IN SHORT" in line

            if in_short:
                _ins(f"[F] SHT ", "header")
                _ins(f"{coin:<4}", self._coin_tag(coin))
                _ins(f" IN SHORT", "blocked")
                pnl_m = re.search(r"pnl=([+-][\d.]+)%", line)
                avg_m = re.search(r"avg=\$([0-9,.]+)", line)
                if avg_m: _ins(f"  avg=${avg_m.group(1)}", "value")
                if pnl_m:
                    pv = float(pnl_m.group(1))
                    _ins(f"  pnl={pv:+.2f}%", "smc_hi" if pv > 0 else "blocker")
                dca_m  = re.search(r"DCA#(\d+)", line)
                cov_m  = re.search(r"cover=\$([0-9,.]+)", line)
                if dca_m: _ins(f"  DCA#{dca_m.group(1)}", "warn")
                if cov_m: _ins(f"  cov=${cov_m.group(1)}", "fib_ok")
            else:
                _ins(f"[F] CHK ", "header")
                _ins(f"{coin:<4}", self._coin_tag(coin))
                s_m = re.search(r"S=(\d+)", line)
                l_m = re.search(r"L=(\d+)", line)
                if s_m and l_m:
                    sv, lv = int(s_m.group(1)), int(l_m.group(1))
                    _ins(f"  S=", "label")
                    _ins(str(sv), "smc_hi" if sv >= 3 else "dim")
                    _ins(f"/L=", "label")
                    _ins(str(lv), "blocked" if lv > 0 else "dim")
                rsi_m = re.search(r"RSI=([\d.]+)", line)
                if rsi_m:
                    rv = float(rsi_m.group(1))
                    _ins(f"  RSI=", "label")
                    _ins(f"{rv:.0f}", "blocked" if rv > 65 else "warn" if rv > 55 else "dim")
                smc_m = re.search(r"SMC=(\d+)/9\[([X.]+)\]Q=([ABC?])", line)
                if smc_m:
                    s, bar, q = int(smc_m.group(1)), smc_m.group(2), smc_m.group(3)
                    bar    = bar.replace("X", "█").replace(".", "░")
                    bt     = "smc_hi" if s >= 7 else "smc_mid" if s >= 4 else "smc_lo"
                    qt     = {"A":"quality_a","B":"quality_b","C":"quality_c"}.get(q,"label")
                    _ins(f"  SMC=", "label")
                    _ins(f"{s}/9[{bar}]", bt)
                    _ins(f"Q=", "label")
                    _ins(q, qt)
                r1d = re.search(r"1D=(\w+)", line)
                r4h = re.search(r"4H=(\w+)", line)
                bm  = re.search(r"bias=(\w+)", line)
                if r1d:
                    rc = "regime_bull" if "BULL" in r1d.group(1) else "regime_bear" if "BEAR" in r1d.group(1) else "regime_vol" if "VOL" in r1d.group(1) else "regime_rng"
                    _ins(f"  {r1d.group(1)}", rc)
                if r4h: _ins(f"/{r4h.group(1)}", "regime_rng")
                if bm:
                    b = bm.group(1)
                    _ins(f" {b}", "regime_bull" if b == "bullish" else "regime_bear" if b == "bearish" else "dim")
                pm = re.search(r"(PERSIST|wait)", line)
                if pm: _ins(f"  {pm.group(1)}", "ok" if pm.group(1) == "PERSIST" else "dim")

        # ── Futures event lines ───────────────────────────────────────────
        elif line.startswith("[Futures/") or line.startswith("[Futures]"):
            if "Reserve floor" in line or "skipping" in line.lower():
                pass   # suppress repetitive noise
            elif "SHORT ENTRY" in line:
                coin_m = re.search(r"\[Futures/(\w+)\]", line)
                coin   = coin_m.group(1) if coin_m else "?"
                _ins(f"[SHORT] ", "blocked")
                _ins(f"{coin:<4}", self._coin_tag(coin))
                px_m = re.search(r"\$\d[\d,.]+", line)
                if px_m: _ins(f"  {px_m.group(0)}", "trade")
                _ins(f"  {line[line.find('SMC'):line.find('SMC')+12]}", "smc_hi")
            elif "COVER" in line:
                _ins(f"[COVER] {line}", "entry_ok")
            elif "COVER TIGHTEN" in line:
                _ins(f"[TIGHTEN] {line}", "warn")
            elif "blocked:" in line:
                coin_m = re.search(r"\[Futures/(\w+)\]", line)
                coin   = coin_m.group(1) if coin_m else "?"
                _ins(f"[F] CHK ", "header")
                _ins(f"{coin:<4}", self._coin_tag(coin))
                blk_m = re.search(r"blocked: (.+?)  optional", line)
                if blk_m:
                    _ins(f"  blocked: ", "label")
                    for b in blk_m.group(1).split(",")[:4]:
                        _ins(f"{b.strip()}  ", "blocker")
                gm = re.search(r"optional=(\d+)/5", line)
                if gm: _ins(f"  gates={gm.group(1)}/5", "warn")
            elif "Resumed" in line or "Live" in line or "started" in line.lower():
                _ins(f"[FUT] {line}", "ok")
            else:
                _ins(f"[FUT] {line}", "info")

        # ── Generic fallback ──────────────────────────────────────────────
        else:
            _ins(line, "info")

        _ins(chr(10), ", ")
        w.see("end")
        w.config(state="disabled")
        self._syslog_event_count += 1
        if hasattr(self, "_syslog_count"):
            self._syslog_count.config(text=f"{self._syslog_event_count} checks")

    # ── Engine controls ──────────────────────────────────────────────────

    def _on_mode_changed(self, new_mode: str):
        """Dropdown changed — update settings/colors only. Does not touch engine."""
        cfg     = MODES.get(new_mode, {})
        color   = cfg.get("color", C["muted"])
        self._settings["active_mode"] = new_mode
        _save_settings(self._settings)
        self._syslog(f"Mode → {new_mode}", "sys")
        self._topbar._apply_mode_theme(new_mode)
        any_running = any(self._running_slots.values())
        self._topbar._btn_start.config_state(not any_running)
        self._topbar._btn_stop.config_state(any_running)
        self._topbar.set_status("RUNNING" if any_running else "OFFLINE",
                                color if any_running else C["muted"])
        self._update_kpi_strip()

    def _update_kpi_strip(self):
        """Show spot KPI strip for SPOT modes, futures strip for FUTURES modes."""
        try:
            active  = self._settings.get("active_mode", "SPOT  DEMO")
            is_spot = MODES.get(active, {}).get("type", "spot") == "spot"
            for w in [self._kpi_frame_spot, self._kpi_hairline_spot,
                      self._kpi_frame_futures, self._kpi_hairline_fut]:
                w.pack_forget()
            if is_spot:
                self._kpi_frame_spot.pack(fill="x", side="top")
                self._kpi_hairline_spot.pack(fill="x", side="top")
            else:
                self._kpi_frame_futures.pack(fill="x", side="top")
                self._kpi_hairline_fut.pack(fill="x", side="top")
        except Exception:
            pass

    def _update_indicator_dots(self):
        """Light up the dot for whichever slot is running."""
        try:
            if not hasattr(self._topbar, "update_engine_indicators"):
                return
            self._topbar.update_engine_indicators(
                spot_live=self._running_slots.get("spot_live", False),
                spot_demo=self._running_slots.get("spot_demo", False),
                fut_live =self._running_slots.get("fut_live",  False),
                fut_demo =self._running_slots.get("fut_demo",  False),
            )
        except Exception:
            pass

    def _start_thinker(self, cred_slot: str = None, api_key: str = "",
                       api_secret: str = "", testnet: bool = False):
        if self._thinker_running: return
        self._syslog("Starting thinker …", "sys")
        env = {**os.environ,
               "POWERTRADER_BASE_DIR": str(BASE_DIR),
               "POWERTRADER_HUB_DIR":  str(HUB_DIR)}
        if api_key and api_secret:
            env["PT_BINANCE_API_KEY"]    = api_key
            env["PT_BINANCE_API_SECRET"] = api_secret
        if cred_slot:
            env["PT_CRED_SLOT"] = cred_slot
        env["PT_TESTNET"] = "1" if testnet else "0"
        self._thinker_proc    = subprocess.Popen(
            [sys.executable, "-u", str(BASE_DIR / "pt_thinker.py")],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,             # unbuffered binary — works in binary mode
        )
        self._thinker_running = True
        self._proc_rows["thinker"].set("RUNNING", C["purple"])
        self._log("Thinker started.", "sys")
        self._syslog("✓ Thinker running — signals active", "ok")

        # Thinker stdout is now handled by pt_console dashboard in PowerShell
        # No routing to hub syslog — prevents UI slowdown from high-frequency prints
        def _drain_thinker_output():
            """Drain thinker stdout silently to prevent pipe buffer blocking."""
            proc = self._thinker_proc
            if proc is None or proc.stdout is None:
                return
            try:
                for _ in iter(proc.stdout.readline, b""):
                    pass   # discard — console dashboard handles display
            except Exception:
                pass

        import threading as _th
        _th.Thread(target=_drain_thinker_output, daemon=True,
                   name="thinker-drain").start()

    def _stop_thinker(self):
        if self._thinker_proc and self._thinker_proc.poll() is None:
            self._thinker_proc.terminate()
        self._thinker_proc    = None
        self._thinker_running = False
        self._proc_rows["thinker"].set("OFFLINE", C["muted"])
        self._log("Thinker stopped.", "warn")
        self._syslog("Thinker stopped.", "warn")

    def _start_active(self):
        """
        START — one engine at a time.
        Stops any running engine → starts thinker if needed → starts selected engine.
        """
        mode_name = self._topbar._mode_dropdown.get()
        cfg     = MODES.get(mode_name, {})
        is_live = cfg.get("live", False)
        is_fut  = cfg.get("type") == "futures"
        color   = cfg.get("color", C["green"])
        slot    = ("fut_live"  if (is_fut and is_live)  else
                   "fut_demo"  if (is_fut and not is_live) else
                   "spot_live" if is_live else "spot_demo")
        cred_slot = {"spot_live": "spot_live",
                     "spot_demo": "spot_demo",
                     "fut_live":  "futures_live",
                     "fut_demo":  "futures_demo"}[slot]

        self._syslog(f"── START: {mode_name} ──", "sys")

        # Stop any running engine first
        for s, running in list(self._running_slots.items()):
            if running:
                self._syslog(f"Stopping [{s}] first …", "warn")
                self._do_stop_engine(s)

        # Connect FIRST so we have credentials ready to pass to the thinker
        self._syslog(f"Connecting [{cred_slot}] …", "check")
        client = (self._get_futures_client("live" if is_live else "demo")
                  if is_fut else
                  self._get_client("live" if is_live else "demo"))

        if client is None:
            self._syslog("✗ Connection failed — engine not started", "error")
            return

        # Auto-start thinker — pass credentials directly so it never needs to
        # re-load from keychain or fail with "DEFAULT slot not found"
        if not self._thinker_running:
            from pt_credentials import load_credentials
            try:
                _tk, _ts = load_credentials(BASE_DIR, slot=cred_slot)
                self._start_thinker(cred_slot=cred_slot, api_key=_tk,
                                     api_secret=_ts, testnet=not is_live)
                del _tk, _ts
            except Exception:
                self._start_thinker(cred_slot=cred_slot, testnet=not is_live)

        # Store state
        self._running_slots[slot] = True
        self._clients[slot]       = client
        if is_fut:
            self._futures_client  = client
            self._futures_running = True
            self._client          = None
            self._running         = False
        else:
            self._client          = client
            self._running         = True
            self._futures_client  = None
            self._futures_running = False
        self._session_start = time.time()

        # Clear stale KPI values from previous session before new engine starts
        if is_fut:
            self._kpi_tiles["bal"].update("—", sub="futures mode active", color=C["muted"])
        else:
            self._kpi_tiles["fut_bal"].update("—", sub="spot mode active", color=C["muted"])
            self._kpi_tiles["fut_trades"].update("—", sub="", color=C["muted"])
            self._kpi_tiles["fut_deployed"].update("—", sub="", color=C["muted"])

        # Update process rows — active = STARTING, others = OFFLINE
        for key in ["spot_live","spot_demo","fut_live","fut_demo"]:
            if key in self._proc_rows:
                self._proc_rows[key].set(
                    "STARTING" if key == slot else "OFFLINE",
                    C["yellow"] if key == slot else C["muted"])

        # Update KPI tiles
        status = "DEMO" if not is_live else "LIVE"
        self._kpi_tiles["engine"].update(
            status if not is_fut else "OFFLINE",
            color=color if not is_fut else C["muted"])
        self._kpi_tiles["fut_engine"].update(
            status if is_fut else "OFFLINE",
            color=color if is_fut else C["muted"])

        # Update topbar
        self._topbar.set_status(status, color)
        self._topbar._btn_start.config_state(False)
        self._topbar._btn_stop.config_state(True)
        self._topbar._apply_mode_theme(mode_name)

        # Launch subprocess
        env = {**os.environ,
               "POWERTRADER_BASE_DIR": str(BASE_DIR),
               "POWERTRADER_HUB_DIR":  str(HUB_DIR),
               "PT_CRED_SLOT":         cred_slot,
               "PT_TESTNET":           "1" if not is_live else "0"}
        self._syslog(f"slot={cred_slot}  testnet={'1' if not is_live else '0'}", "cred")
        script = "pt_futures.py" if is_fut else "pt_trader.py"
        proc   = subprocess.Popen(
            [sys.executable, "-u", str(BASE_DIR / script)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
        )

        # Engine stdout drained silently — pt_console handles PowerShell display
        def _drain_engine_output(p=proc):
            try:
                for _ in iter(p.stdout.readline, b""):
                    pass   # discard — prevents pipe buffer blocking
            except Exception:
                pass

        import threading as _thr
        _thr.Thread(target=_drain_engine_output, daemon=True,
                    name=f"engine-drain-{slot}").start()

        if   slot == "spot_live": self._spot_live_proc = proc
        elif slot == "spot_demo": self._spot_demo_proc = proc
        elif slot == "fut_live":  self._fut_live_proc  = proc
        elif slot == "fut_demo":  self._fut_demo_proc  = proc
        self._trader_proc  = proc if not is_fut else self._trader_proc
        self._futures_proc = proc if is_fut     else self._futures_proc

        self._log(f"Engine started [{mode_name}]", "ok")
        self._syslog(f"OK {slot} running", "ok")
        try:
            import pt_console as _c
            from core.settings import coin_list as _cl
            _c.update_coins(_cl(self._settings))
            _c.set_engine_status("RUNNING")
            _c.log(f"Engine [{mode_name}] started", "ok")
        except Exception:
            pass
        # Ensure active_mode is in sync so _update_kpi_strip shows the correct strip
        self._settings["active_mode"] = mode_name
        # Load profile settings for this engine slot
        profiles = self._settings.get("profiles", {})
        prof_key = {"SPOT  LIVE": "spot_live", "SPOT  DEMO": "spot_demo",
                    "FUTURES  LIVE": "futures_live", "FUTURES  DEMO": "futures_demo"}.get(mode_name, "")
        if prof_key and prof_key in profiles:
            self._settings.update(profiles[prof_key])
            self._syslog(f"Loaded [{prof_key}] profile settings", "sys")
        _save_settings(self._settings)
        self._update_indicator_dots()
        self._update_kpi_strip()

    def _stop_active(self):
        """STOP — stops the running engine. Thinker stays running."""
        stopped = False
        for slot, running in list(self._running_slots.items()):
            if running:
                self._syslog(f"── STOP: {slot} ──", "warn")
                self._do_stop_engine(slot)
                stopped = True
        if not stopped:
            self._syslog("Nothing running to stop.", "info")

    def _do_stop_engine(self, slot: str):
        """Terminate subprocess and clear all state for a slot."""
        proc_map = {"spot_live": "_spot_live_proc",
                    "spot_demo": "_spot_demo_proc",
                    "fut_live":  "_fut_live_proc",
                    "fut_demo":  "_fut_demo_proc"}
        attr = proc_map.get(slot)
        if attr:
            proc = getattr(self, attr, None)
            if proc and proc.poll() is None:
                proc.terminate()
            setattr(self, attr, None)

        self._running_slots[slot] = False
        self._clients[slot]       = None
        is_fut = slot.startswith("fut")

        if is_fut:
            self._futures_running = False
            self._futures_client  = None
            self._kpi_tiles["fut_engine"].update("OFFLINE", color=C["muted"])
        else:
            self._running = False
            self._client  = None
            self._kpi_tiles["engine"].update("OFFLINE", color=C["muted"])

        if slot in self._proc_rows:
            self._proc_rows[slot].set("OFFLINE", C["muted"])

        self._topbar.set_status("OFFLINE", C["muted"])
        self._topbar._btn_start.config_state(True)
        self._topbar._btn_stop.config_state(False)
        self._log(f"Engine stopped [{slot}]", "warn")
        # Only stop thinker when ALL engines are actually off (not mid-switch)
        if not any(self._running_slots.values()):
            self._stop_thinker()
        self._update_indicator_dots()
        self._update_kpi_strip()

    # Legacy aliases — all route to the unified methods above
    def _start_bot(self):            self._start_active()
    def _stop_bot(self):             self._stop_active()
    def _start_futures(self):        self._start_active()
    def _stop_futures(self):         self._stop_active()
    def _start_spot_engine(self):    self._start_active()
    def _stop_spot_engine(self):     self._stop_active()
    def _start_futures_engine(self): self._start_active()
    def _stop_futures_engine(self):  self._stop_active()
    def _slot_key(self, mode_name=None):
        if mode_name is None:
            mode_name = self._settings.get("active_mode","SPOT  DEMO")
        cfg  = MODES.get(mode_name, {})
        return ("fut_live"  if cfg.get("type")=="futures" and cfg.get("live")  else
                "fut_demo"  if cfg.get("type")=="futures"                       else
                "spot_live" if cfg.get("live")                                  else
                "spot_demo")

    def _train_all(self):
        # Guard: prevent multiple simultaneous training runs
        if getattr(self, "_is_training", False):
            self._syslog("Training already in progress — please wait.", "warn")
            self._log("Training already running — wait for it to complete.", "warn")
            return
        self._is_training = True

        def _run():
            client = self._client or self._futures_client
            if client is None:
                client = self._get_client()
            if not client:
                self._is_training = False
                return
            from pt_trainer import train_all

            coins = self._settings.get("coins", ["BTC"])
            if isinstance(coins, str):
                coins = [c.strip() for c in coins.split(",") if c.strip()]
            coin_str = ", ".join(coins)

            self._proc_rows["trainer"].set("TRAINING", C["yellow"])
            self._log(f"Training started — coins: {coin_str}", "sys")
            self._syslog(f"Training [{coin_str}] — fetching Binance klines …", "sys")
            self._topbar._btn_train.config_state(False)

            def cb(coin, tf, pct):
                self._topbar._progress["value"] = pct
                self._topbar._prog_label.config(text=f"{coin} · {tf}")
                self._proc_rows["trainer"].set(f"{pct:3d}%", C["yellow"])
                self._syslog(f"Training {coin} [{tf}] {pct}%", "balance")

            try:
                train_all(client, progress_cb=cb)
                self._log("Training complete. Boundaries updated.", "ok")
                self._syslog("✓ Training complete — boundaries updated", "ok")
                self._proc_rows["trainer"].set("COMPLETE", C["green"])
            except Exception as exc:
                self._log(f"Training error: {exc}", "error")
                self._syslog(f"✗ Training error: {exc}", "error")
                self._proc_rows["trainer"].set("ERROR", C["red"])
            finally:
                self._is_training = False
                self._topbar._btn_train.config_state(True)
                self._topbar._progress["value"] = 0
                self._topbar._prog_label.config(text="")

        threading.Thread(target=_run, daemon=True).start()



    def _open_trades(self):
        TradeHistoryWindow(self, self)

    def _open_settings(self):
        SettingsPanel(self, self._settings, on_save=self._apply_settings)

    def _apply_settings(self, new: dict):
        self._settings = new
        _save_settings(new)
        self._rebuild_coin_cards()
        self._log("Configuration updated and saved.", "sys")

    # ── Refresh loop ──────────────────────────────────────────────────────
    def _start_refresh_loop(self):
        self._refresh_ui()

    def _refresh_ui(self):
        signals     = {}
        trade_state = {}
        try:
            with open(SIGNALS_PATH,     "r") as f: signals     = json.load(f)
        except Exception: pass
        try:
            with open(TRADE_STATE_PATH, "r") as f: trade_state = json.load(f)
        except Exception: pass

        active_trades = 0

        for coin, card in self._coin_cards.items():
            # Price — use whichever client is available
            _pc = self._client or self._futures_client
            if _pc:
                try:
                    price = _pc.get_price(coin)
                    card.update_price(price)
                except Exception:
                    pass

            # Aggregate signals (skip _indicators key)
            cs = signals.get(coin, {})
            long_max  = max((v[0] for k, v in cs.items()
                             if not k.startswith("_") and isinstance(v, list)), default=0)
            short_max = max((v[1] for k, v in cs.items()
                             if not k.startswith("_") and isinstance(v, list)), default=0)
            ind = cs.get("_indicators", {})
            card.update_signals(long_max, short_max)
            self._update_signal_detail(coin, signals)
            # Log Fib zone change to syslog when it changes
            fib_zone_now  = ind.get("fib_zone", "")
            fib_trend_now = ind.get("fib_trend", "")
            fib_ok_now    = ind.get("fib_ok", True)
            last_fib_key  = f"_last_fib_{coin}"

            # Always update fib label on coin card
            if hasattr(card, "_fib_lbl"):
                _FZ_COL = {
                    "GOLDEN":     "#FFD700",
                    "DEEP":       "#FF4444",
                    "PULLBACK":   "#FFA500",
                    "OVERBOUGHT": C["muted"],
                    "NEUTRAL":    C["border2"],
                }
                _FZ_ICO = {
                    "GOLDEN":     "★★",
                    "DEEP":       "↓↓",
                    "PULLBACK":   "↓ ",
                    "OVERBOUGHT": "▲ ",
                    "NEUTRAL":    "─ ",
                }
                # SMC data from indicators
                smc_score  = ind.get("smc_score", 0)
                smc_choch  = ind.get("smc_choch",  False)
                smc_sweep  = ind.get("smc_sweep",  False)
                smc_fvg_i  = ind.get("smc_fvg",    False)
                smc_ob_i   = ind.get("smc_ob",     False)

                if fib_zone_now:
                    _z_col = _FZ_COL.get(fib_zone_now, C["muted"])
                    _z_ico = _FZ_ICO.get(fib_zone_now, "")
                    _t_sym = "↑" if fib_trend_now == "bullish" else "↓"
                    fib_txt = f"Fib {_z_ico}{fib_zone_now}  {_t_sym} {fib_trend_now}"
                else:
                    fib_txt = "Fib: loading…"
                    _z_col  = C["muted"]

                if smc_score > 0:
                    _bar = "█" * min(smc_score, 9) + "░" * max(0, 9 - smc_score)
                    _sc  = ("#00FF88" if smc_score >= 6
                            else "#FFD700" if smc_score >= 4
                            else C["muted"])
                    _tags = " ".join(filter(None, [
                        "CHoCH" if smc_choch else "",
                        "SW↓"   if smc_sweep  else "",
                        "FVG↑"  if smc_fvg_i  else "",
                        "OB"    if smc_ob_i   else "",
                    ]))
                    smc_txt = f"SMC {smc_score}/9[{_bar}] {_tags}"
                    card._fib_lbl.config(
                        text=fib_txt + chr(10) + smc_txt,
                        fg=_z_col if fib_ok_now else C["muted"])
                else:
                    card._fib_lbl.config(
                        text=fib_txt,
                        fg=_z_col if fib_ok_now else C["muted"])

            # Log zone change to syslog
            if fib_zone_now and getattr(self, last_fib_key, "") != fib_zone_now:
                setattr(self, last_fib_key, fib_zone_now)
                self._syslog(
                    f"[Fib/{coin}] Zone={fib_zone_now}  "
                    f"trend={fib_trend_now}  "
                    f"{'✓ entry allowed' if fib_ok_now else '✗ entry BLOCKED'}",
                    "ok" if fib_ok_now else "warn")

            # Trade state
            ts = trade_state.get(coin, {})
            in_trade = ts.get("in_trade", False)
            if in_trade:
                active_trades += 1
            _price = 0.0
            try:
                _tc = self._client or self._futures_client
                if _tc and in_trade:
                    _price = _tc.get_price(coin)
            except Exception:
                pass
            card.update_trade(
                in_trade,
                avg_cost=ts.get("avg_cost", 0.0),
                dca_index=ts.get("dca_index", 0),
                current_price=_price,
                rsi=ind.get("rsi", 0.0),
                above_ema=ind.get("above_ema", True),
            )

        # KPI strip
        self._kpi_tiles["trades"].update(
            str(active_trades),
            sub=f"DCA strategy active",
            color=C["yellow"] if active_trades else C["text"])

        # USDT Deployed KPI (from portfolio.json)
        try:
            port_path = HUB_DIR / "portfolio.json"
            if port_path.exists():
                with open(port_path) as _pf:
                    _port = json.load(_pf)
                _deployed = sum(_port.get("deployed", {}).values())
                _total    = self._client.get_usdt_balance() + _deployed if self._client else _deployed
                _dep_pct  = (_deployed / _total * 100) if _total > 0 else 0
                self._kpi_tiles["deployed"].update(
                    f"${_deployed:,.2f}",
                    sub=f"{_dep_pct:.1f}% of balance",
                    color=C["red"] if _dep_pct > 60 else C["yellow"] if _dep_pct > 30 else C["text"])
        except Exception:
            pass

        # USDT balance — use whichever client matches active mode
        _active_type = MODES.get(
            self._settings.get("active_mode",""), {}).get("type","spot")
        _bal_client  = (self._client if _active_type == "spot"
                        else self._futures_client or self._client)
        if _bal_client:
            try:
                bal = _bal_client.get_usdt_balance()
                self._kpi_tiles["bal"].update(
                    f"${bal:,.2f}",
                    sub="available USDT",
                    color=C["cyan"])
                mode_name = self._settings.get("active_mode", "")
                pass  # Balance shown in KPI tile — not duplicated in signal log
            except Exception as _be:
                self._syslog(f"Balance fetch failed: {_be}", "error")
                # Clear stale balance so it doesn't show previous mode's value
                self._kpi_tiles["bal"].update("—", sub="connection error",
                                               color=C["muted"])

        # Engine KPI
        if not any(self._running_slots.get(s) for s in ["spot_live","spot_demo"]):
            self._kpi_tiles["engine"].update("OFFLINE", color=C["muted"])
        if not any(self._running_slots.get(s) for s in ["fut_live","fut_demo"]):
            self._kpi_tiles["fut_engine"].update("OFFLINE", color=C["muted"])

        # Futures KPI refresh
        if self._futures_client and self._futures_running:
            try:
                fut_bal = self._futures_client.get_usdt_balance()
                self._kpi_tiles["fut_bal"].update(
                    f"${fut_bal:,.2f}", sub="futures wallet", color=C["orange"])
                positions = self._futures_client.get_all_positions()
                short_count = len([p for p in positions if p["side"] == "SHORT"])
                total_pnl   = sum(p["unrealized_pnl"] for p in positions)
                pnl_col = C["green"] if total_pnl >= 0 else C["red"]
                self._kpi_tiles["fut_trades"].update(
                    str(short_count),
                    sub=f"unrealized {total_pnl:+.2f} USDT",
                    color=pnl_col if short_count else C["text"])
            except Exception:
                pass
        elif not self._futures_running:
            self._kpi_tiles["fut_engine"].update("OFFLINE", color=C["muted"])

        # Futures deployed KPI
        try:
            fp = HUB_DIR / "futures_portfolio.json"
            if fp.exists():
                with open(fp) as _ff: _fp = json.load(_ff)
                _fdep = sum(_fp.get("deployed", {}).values())
                _fbal = self._futures_client.get_usdt_balance() if self._futures_client else 0
                _ftot = _fbal + _fdep
                _fpct = (_fdep / _ftot * 100) if _ftot > 0 else 0
                self._kpi_tiles["fut_deployed"].update(
                    f"${_fdep:,.2f}",
                    sub=f"{_fpct:.1f}% of margin",
                    color=C["red"] if _fpct > 60 else C["orange"])
        except Exception:
            pass

        # Feed live signal data to console dashboard from indicators.json
        try:
            import pt_console as _c
            from core.ipc import INDICATORS_PATH
            if INDICATORS_PATH.exists():
                with open(INDICATORS_PATH) as _if:
                    _inds = json.load(_if)
                for _coin, _ind in _inds.items():
                    if not isinstance(_ind, dict): continue
                    _c.update_signal(
                        _coin,
                        long_lvl    = int(_ind.get("last_long",   0)),
                        short_lvl   = int(_ind.get("last_short",  0)),
                        rsi         = float(_ind.get("rsi", 50.0)),
                        smc_score   = int(_ind.get("smc_score",   0)),
                        smc_quality = str(_ind.get("smc_quality", "?")),
                        smc_trend   = str(_ind.get("smc_trend",   "?")),
                    )
                    _c.update_regime(
                        _coin,
                        regime_4h = str(_ind.get("regime_4h", "?")),
                        bias      = str(_ind.get("htf_bias",  "?")),
                    )
        except Exception:
            pass

        # Thinker readiness
        try:
            with open(RUNNER_READY_PATH, "r") as f:
                rd = json.load(f)
            if rd.get("ready") and self._thinker_running:
                self._proc_rows["thinker"].set("READY", C["green"])
                try:
                    import pt_console as _c; _c.set_thinker_ready(True)
                except Exception:
                    pass
                # Mark the active engine slot as RUNNING
                for slot, running in self._running_slots.items():
                    if running and slot in self._proc_rows:
                        self._proc_rows[slot].set("RUNNING", C["cyan"])
        except Exception:
            pass

        # Sync indicator dots every refresh cycle
        self._update_indicator_dots()
        self.after(5000, self._refresh_ui)


# ─────────────────────────────────────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    app = PowerTraderHub()
    app.mainloop()
