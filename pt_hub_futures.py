"""
pt_hub_futures.py — PowerTrader Binance Edition
Futures Engine — Independent Dashboard

Standalone hub for the SHORT accumulation futures engine.
Completely independent from pt_hub.py (spot engine).

Shared infrastructure (read-only from here):
  - pt_thinker.py      → signal engine (one shared thinker)
  - pt_market_analyzer → regime detection
  - pt_risk_engine     → circuit breakers
  - pt_performance_engine → adaptive weights
  - pt_telegram        → notifications

Futures-only state files:
  hub_data/futures_state.json
  hub_data/futures_portfolio.json
  hub_data/futures_history.jsonl
  hub_data/futures_portfolio_calc.json
  hub_data/futures_risk_log.json

Futures engine process:
  pt_futures.py  →  BinanceFuturesClient  →  SHORT positions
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
# Paths  (futures-specific — never collide with spot hub)
# ─────────────────────────────────────────────────────────────────────────────
BASE_DIR          = Path(__file__).parent
HUB_DIR           = BASE_DIR / "hub_data"
GUI_SETTINGS_PATH = BASE_DIR / "gui_settings.json"
RUNNER_READY_PATH = HUB_DIR / "runner_ready.json"
SIGNALS_PATH      = HUB_DIR / "signals.json"
INDICATORS_PATH   = HUB_DIR / "indicators.json"

# Futures-only files
FUT_STATE_PATH    = HUB_DIR / "futures_state.json"       # legacy (kept for compat)
FUT_POSITIONS_PATH= HUB_DIR / "futures_positions.json"   # new unified engine
FUT_PORTFOLIO_PATH= HUB_DIR / "futures_portfolio.json"
FUT_HISTORY_PATH  = HUB_DIR / "futures_history.jsonl"
FUT_PCALC_PATH    = HUB_DIR / "futures_portfolio_calc.json"

HUB_DIR.mkdir(parents=True, exist_ok=True)
os.environ["POWERTRADER_BASE_DIR"] = str(BASE_DIR)
os.environ["POWERTRADER_HUB_DIR"]  = str(HUB_DIR)

# ─────────────────────────────────────────────────────────────────────────────
# Design Tokens  (orange/red accent for futures — distinct from spot's cyan)
# ─────────────────────────────────────────────────────────────────────────────
C = {
    "bg":       "#07080f",
    "surface":  "#0b0d1c",
    "surface2": "#0f1122",
    "chrome":   "#090b18",
    "border":   "#16192e",
    "border2":  "#1e2240",

    # Futures accent = orange/red (SHORT = bearish)
    "accent":   "#ff6b35",   # primary futures orange
    "accent2":  "#ff3a5c",   # danger red
    "cyan":     "#00d4ff",   # system / neutral
    "purple":   "#7b2fff",   # AI / neural
    "green":    "#00ffaa",   # profit
    "yellow":   "#ffd600",   # caution / DCA
    "red":      "#ff3a5c",   # loss / bearish
    "orange":   "#ff6b35",   # futures primary
    "muted":    "#3d4466",

    "text":     "#c8d0e8",
    "text2":    "#8892b0",
    "label":    "#5a6285",

    # Coin colors
    "coin0":    "#ff6b35",
    "coin1":    "#ff3a5c",
    "coin2":    "#ffd600",
    "coin3":    "#7b2fff",
    "coin4":    "#00d4ff",
    "coin5":    "#00ffaa",
    "coin6":    "#e040fb",
    "coin7":    "#64ffda",
}

def _blend(hex_color: str, alpha: float, bg: str = "#07080f") -> str:
    def parse(h):
        h = h.lstrip("#")
        return int(h[0:2],16), int(h[2:4],16), int(h[4:6],16)
    fr,fg2,fb = parse(hex_color)
    br,bg2,bb = parse(bg)
    r = int(fr*alpha + br*(1-alpha))
    g = int(fg2*alpha + bg2*(1-alpha))
    b = int(fb*alpha + bb*(1-alpha))
    return f"#{r:02x}{g:02x}{b:02x}"

COIN_COLORS = [C[f"coin{i}"] for i in range(8)]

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
# Settings helpers
# ─────────────────────────────────────────────────────────────────────────────
DEFAULT_SETTINGS = {
    "coins":                    ["BTC","ETH"],
    "neural_folder":            str(BASE_DIR),
    "trade_start_level":        3,
    "futures_leverage":         1,
    "futures_mode":             "demo",
    "futures_strategy":         "both",
    "futures_short_rsi_gate":   55.0,
    "futures_long_rsi_gate":    45.0,
    "futures_dca_levels":       [2.5,5.0,10.0,20.0,30.0,40.0,50.0],
    "futures_long_dca_levels":  [-2.5,-5.0,-10.0,-20.0,-30.0,-40.0,-50.0],
    "start_allocation_pct":     0.005,
    "max_dca_buys_per_24h":     2,
    "usdt_reserve_pct":         0.40,
    "max_coin_exposure_pct":    0.40,
    "max_concurrent_trades":    5,
    "telegram_token":           "",
    "telegram_chat_id":         "",
}

def _load_settings() -> dict:
    try:
        with open(GUI_SETTINGS_PATH,"r",encoding="utf-8") as f:
            d = json.load(f)
        for k,v in DEFAULT_SETTINGS.items():
            d.setdefault(k,v)
        # Load futures_demo profile if present
        profiles = d.get("profiles",{})
        if "futures_demo" in profiles:
            d.update(profiles["futures_demo"])
        return d
    except Exception:
        return dict(DEFAULT_SETTINGS)

def _save_settings(s: dict) -> None:
    try:
        with open(GUI_SETTINGS_PATH,"r") as f: existing = json.load(f)
    except Exception:
        existing = {}
    # Merge futures-specific keys
    fut_keys = ["futures_mode","futures_leverage","futures_dca_levels",
                "max_concurrent_trades","start_allocation_pct",
                "usdt_reserve_pct","max_coin_exposure_pct",
                "telegram_token","telegram_chat_id","coins","neural_folder"]
    for k in fut_keys:
        if k in s:
            existing[k] = s[k]
    profiles = existing.setdefault("profiles",{})
    fut_prof = {}
    for k in ["futures_leverage","futures_dca_levels","start_allocation_pct",
              "max_dca_buys_per_24h","usdt_reserve_pct","max_coin_exposure_pct",
              "max_concurrent_trades","coins"]:
        if k in s: fut_prof[k] = s[k]
    profiles["futures_demo"] = fut_prof
    existing["profiles"] = profiles
    tmp = Path(str(GUI_SETTINGS_PATH)+".tmp")
    with open(tmp,"w",encoding="utf-8") as f: json.dump(existing,f,indent=2)
    tmp.replace(GUI_SETTINGS_PATH)

def _coin_list(settings: dict) -> List[str]:
    coins = settings.get("coins",["BTC"])
    if isinstance(coins,str):
        coins = [c.strip() for c in coins.split(",") if c.strip()]
    return [c.upper() for c in coins if c.strip()]

# ─────────────────────────────────────────────────────────────────────────────
# Low-level UI primitives
# ─────────────────────────────────────────────────────────────────────────────
def _hairline(parent, color=None, orient="h", thickness=1) -> tk.Canvas:
    color = color or C["border"]
    if orient == "h":
        c = tk.Canvas(parent, height=thickness, bg=C["bg"], highlightthickness=0)
        def _draw(_=None):
            w = c.winfo_width() or 1200
            c.delete("all")
            c.create_line(0,0,w,0,fill=color,width=thickness)
        c.bind("<Configure>",_draw); c.after(30,_draw)
    else:
        c = tk.Canvas(parent, width=thickness, bg=C["bg"], highlightthickness=0)
        def _draw(_=None):
            h = c.winfo_height() or 800
            c.delete("all")
            c.create_line(0,0,0,h,fill=color,width=thickness)
        c.bind("<Configure>",_draw); c.after(30,_draw)
    return c

# ─────────────────────────────────────────────────────────────────────────────
# NeonButton
# ─────────────────────────────────────────────────────────────────────────────
class NeonButton(tk.Canvas):
    def __init__(self, parent, text, color, command=None, btn_w=130, btn_h=28, **kw):
        super().__init__(parent, width=btn_w, height=btn_h,
                         bg=C["chrome"], highlightthickness=0, **kw)
        self._text=text; self._color=color; self._cmd=command
        self._hover=False; self._enabled=True
        self._btn_w=btn_w; self._btn_h=btn_h
        self.after(0,self._draw)
        self.bind("<Enter>",self._enter)
        self.bind("<Leave>",self._leave)
        self.bind("<Button-1>",self._click)

    def _draw(self):
        self.delete("all")
        bw,bh=self._btn_w,self._btn_h
        col = self._color if self._enabled else C["muted"]
        bg  = C["surface2"] if (self._hover and self._enabled) else C["surface"]
        self.create_rectangle(0,0,bw-1,bh-1,outline=col if self._enabled else C["border"],fill=bg,width=1)
        if self._enabled:
            self.create_line(0,bh-1,bw,bh-1,fill=col,width=2)
        self.create_text(bw//2,bh//2-1,text=self._text,fill=col,font=F["sm_b"],anchor="center")

    def _enter(self,_=None): self._hover=True;  self._draw()
    def _leave(self,_=None): self._hover=False; self._draw()
    def _click(self,_=None):
        if self._enabled and self._cmd: self._cmd()
    def config_state(self,enabled):
        self._enabled=enabled; self._draw()

# ─────────────────────────────────────────────────────────────────────────────
# DarkScrollbar
# ─────────────────────────────────────────────────────────────────────────────
class DarkScrollbar(tk.Canvas):
    WIDTH = 8
    def __init__(self,parent,command=None,**kw):
        super().__init__(parent,width=self.WIDTH,bg=C["surface"],
                         highlightthickness=0,bd=0,**kw)
        self._command=command; self._thumb_y0=0.0; self._thumb_y1=1.0
        self._drag_start_y=0; self._drag_start_pos=0.0; self._hover=False
        self.bind("<Configure>",self._draw)
        self.bind("<ButtonPress-1>",self._on_press)
        self.bind("<B1-Motion>",self._on_drag)
        self.bind("<Enter>",lambda _: self._set_hover(True))
        self.bind("<Leave>",lambda _: self._set_hover(False))
        self.bind("<MouseWheel>",self._on_wheel)

    def set(self,lo,hi):
        self._thumb_y0=float(lo); self._thumb_y1=float(hi); self._draw()

    def _draw(self,_=None):
        self.delete("all")
        h=self.winfo_height() or 200; w=self.winfo_width() or self.WIDTH
        self.create_rectangle(0,0,w,h,fill=C["surface"],outline="")
        ty0=int(self._thumb_y0*h); ty1=max(int(self._thumb_y1*h),ty0+20)
        color = C["orange"] if self._hover else C["border2"]
        r=3
        self.create_arc(0,ty0,r*2,ty0+r*2,start=90,extent=90,fill=color,outline="")
        self.create_arc(w-r*2,ty0,w,ty0+r*2,start=0,extent=90,fill=color,outline="")
        self.create_arc(0,ty1-r*2,r*2,ty1,start=180,extent=90,fill=color,outline="")
        self.create_arc(w-r*2,ty1-r*2,w,ty1,start=270,extent=90,fill=color,outline="")
        self.create_rectangle(r,ty0,w-r,ty1,fill=color,outline="")
        self.create_rectangle(0,ty0+r,w,ty1-r,fill=color,outline="")

    def _set_hover(self,state): self._hover=state; self._draw()
    def _on_press(self,event):
        h=self.winfo_height() or 200
        ty0=self._thumb_y0*h; ty1=self._thumb_y1*h
        if ty0<=event.y<=ty1:
            self._drag_start_y=event.y; self._drag_start_pos=self._thumb_y0
        else:
            self._command("scroll",-1 if event.y<ty0 else 1,"pages")
    def _on_drag(self,event):
        if not self._command: return
        h=self.winfo_height() or 200
        delta=(event.y-self._drag_start_y)/h
        new_pos=max(0.0,min(1.0-(self._thumb_y1-self._thumb_y0),self._drag_start_pos+delta))
        self._command("moveto",new_pos)
    def _on_wheel(self,event):
        if self._command:
            self._command("scroll",-1 if event.delta>0 else 1,"units")

# ─────────────────────────────────────────────────────────────────────────────
# KPI Tile
# ─────────────────────────────────────────────────────────────────────────────
class KPITile(tk.Frame):
    def __init__(self,parent,label,color,**kw):
        super().__init__(parent,bg=C["surface"],**kw)
        self._color=color
        tk.Frame(self,bg=color,width=3).pack(side="left",fill="y")
        inner=tk.Frame(self,bg=C["surface"])
        inner.pack(side="left",fill="both",expand=True,padx=12,pady=10)
        tk.Label(inner,text=label.upper(),bg=C["surface"],fg=C["label"],font=F["xs"]).pack(anchor="w")
        self._value=tk.Label(inner,text="—",bg=C["surface"],fg=C["text"],font=F["xxl"])
        self._value.pack(anchor="w",pady=(2,0))
        self._sub=tk.Label(inner,text="",bg=C["surface"],fg=C["text2"],font=F["xs"])
        self._sub.pack(anchor="w")

    def update(self,value,sub="",color=None):
        self._value.config(text=value,fg=color or C["text"])
        self._sub.config(text=sub)

# ─────────────────────────────────────────────────────────────────────────────
# Level Meter
# ─────────────────────────────────────────────────────────────────────────────
class LevelMeter(tk.Canvas):
    SEGS=5
    def __init__(self,parent,color,btn_w=52,btn_h=8,**kw):
        super().__init__(parent,width=btn_w,height=btn_h,
                         bg=C["surface"],highlightthickness=0,**kw)
        self._color=color; self._btn_w=btn_w; self._btn_h=btn_h; self._level=0
        self.after(0,self._draw)

    def set_level(self,level):
        level=max(0,min(self.SEGS,level))
        if level!=self._level: self._level=level; self._draw()

    def _draw(self):
        self.delete("all")
        bw,bh=self._btn_w,self._btn_h
        sw=(bw-(self.SEGS-1))//self.SEGS
        for i in range(self.SEGS):
            x=i*(sw+1)
            fill=self._color if i<self._level else C["border"]
            self.create_rectangle(x,0,x+sw-1,bh-1,fill=fill,outline="")

# ─────────────────────────────────────────────────────────────────────────────
# Sparkline
# ─────────────────────────────────────────────────────────────────────────────
class Sparkline(tk.Canvas):
    MAX_PTS=60
    def __init__(self,parent,color,**kw):
        super().__init__(parent,bg=C["surface"],highlightthickness=0,**kw)
        self._color=color; self._data: Deque[float]=deque(maxlen=self.MAX_PTS)
        self.bind("<Configure>",lambda _: self._draw())

    def push(self,value):
        self._data.append(value); self._draw()

    def _draw(self):
        self.delete("all")
        w=self.winfo_width() or 180; h=self.winfo_height() or 32
        pts=list(self._data)
        if len(pts)<2: return
        lo,hi=min(pts),max(pts); spread=hi-lo or 1.0
        coords=[]
        for i,v in enumerate(pts):
            x=int(i/(len(pts)-1)*(w-2))+1
            y=int((1-(v-lo)/spread)*(h-6))+3
            coords.append((x,y))
        poly=[coords[0][0],h-2]
        for x,y in coords: poly+=[x,y]
        poly+=[coords[-1][0],h-2]
        self.create_polygon(poly,fill=_blend(self._color,0.12),outline="")
        flat=[]
        for x,y in coords: flat+=[x,y]
        self.create_line(flat,fill=self._color,width=1,smooth=True)
        lx,ly=coords[-1]
        self.create_oval(lx-2,ly-2,lx+2,ly+2,fill=self._color,outline="")

# ─────────────────────────────────────────────────────────────────────────────
# Futures Coin Card  (shows SHORT positions)
# ─────────────────────────────────────────────────────────────────────────────
class FuturesCoinCard(tk.Frame):
    def __init__(self,parent,coin,color,hub=None,**kw):
        super().__init__(parent,bg=C["surface"],
                         highlightbackground=C["border2"],highlightthickness=1,**kw)
        self._coin=coin; self._color=color; self._hub=hub
        self._in_short=False
        self._build()
        self._bind_hover()

    def _bind_hover(self):
        def _open_chart(_=None):
            if self._hub is None: return
            client = self._hub._client
            if client is None:
                if hasattr(self._hub,"_log"):
                    self._hub._log(
                        f"Start the engine first to view {self._coin} chart.","warn")
                return
            FuturesCandlestickChart(self._hub, self._coin, self._color,
                                    client, self._hub._settings)

        def _enter(_=None): self.config(highlightbackground=self._color)
        def _leave(_=None): self.config(highlightbackground=C["border2"])
        self.bind("<Enter>",_enter)
        self.bind("<Leave>",_leave)
        self.bind("<Button-1>", _open_chart)
        for c in self.winfo_children():
            self._recurse_bind(c, _enter, _leave, _open_chart)

    def _recurse_bind(self, w, e, l, click=None):
        w.bind("<Enter>", e)
        w.bind("<Leave>", l)
        if click:
            w.bind("<Button-1>", click)
        for c in w.winfo_children():
            self._recurse_bind(c, e, l, click)

    def _build(self):
        # Top color bar
        self._top_bar=tk.Frame(self,bg=self._color,height=2)
        self._top_bar.pack(fill="x")

        body=tk.Frame(self,bg=C["surface"])
        body.pack(fill="both",expand=True,padx=11,pady=8)

        # Row 1: name + badge
        r1=tk.Frame(body,bg=C["surface"]); r1.pack(fill="x")
        self._name_lbl=tk.Label(r1,text=self._coin,bg=C["surface"],fg=self._color,font=F["lg"])
        self._name_lbl.pack(side="left")
        self._badge=tk.Label(r1,text="",bg=C["surface"],fg=C["muted"],font=F["xs"])
        self._badge.pack(side="right",padx=2)

        # Price
        self._price_lbl=tk.Label(body,text="$ —",bg=C["surface"],fg=C["text"],font=F["xl"])
        self._price_lbl.pack(anchor="w",pady=(3,0))

        # Sparkline
        self.sparkline=Sparkline(body,self._color,height=30)
        self.sparkline.pack(fill="x",pady=(5,5))

        # Signal meters (SHORT signal in red, LONG in green)
        sig=tk.Frame(body,bg=C["surface"]); sig.pack(fill="x",pady=(2,0))
        tk.Label(sig,text="S",bg=C["surface"],fg=C["label"],font=F["xs"],width=1).pack(side="left")
        self._short_meter=LevelMeter(sig,C["red"],btn_w=54,btn_h=7)
        self._short_meter.pack(side="left",padx=(3,8))
        tk.Label(sig,text="L",bg=C["surface"],fg=C["label"],font=F["xs"],width=1).pack(side="left")
        self._long_meter=LevelMeter(sig,C["green"],btn_w=54,btn_h=7)
        self._long_meter.pack(side="left",padx=(3,0))
        self._sig_lbl=tk.Label(sig,text="",bg=C["surface"],fg=C["muted"],font=F["xs"])
        self._sig_lbl.pack(side="right")

        # Position row
        trade_row=tk.Frame(body,bg=C["surface"]); trade_row.pack(fill="x",pady=(6,0))
        self._trade_lbl=tk.Label(trade_row,text="NO POSITION",bg=C["surface"],fg=C["muted"],font=F["xs"])
        self._trade_lbl.pack(side="left")

        # DCA progress bar
        self._dca_bar=tk.Canvas(body,height=4,bg=C["border"],highlightthickness=0)
        self._dca_bar.pack(fill="x",pady=(4,1))
        self._dca_bar.bind("<Configure>",lambda _: self._draw_dca_bar())
        self._dca_level=0

        # Funding + lev label
        self._funding_lbl=tk.Label(body,text="",bg=C["surface"],fg=C["muted"],font=("Courier New",7))
        self._funding_lbl.pack(anchor="w",pady=(2,4))

    def _draw_dca_bar(self):
        self._dca_bar.delete("all")
        w=self._dca_bar.winfo_width() or 180
        if self._dca_level>0:
            fw=max(1,int(w*self._dca_level/7))
            self._dca_bar.create_rectangle(0,0,fw,3,fill=C["red"],outline="")

    def update_price(self,price):
        self._price_lbl.config(text=f"$ {price:>12,.4f}")
        self.sparkline.push(price)

    def update_signals(self,short_lvl,long_lvl):
        self._short_meter.set_level(short_lvl)
        self._long_meter.set_level(long_lvl)
        self._sig_lbl.config(text=f"S{short_lvl} L{long_lvl}")
        if short_lvl>=3 and long_lvl==0:
            self._badge.config(text="◆ SHORT",fg=C["red"])
        elif long_lvl>=3 and short_lvl==0:
            self._badge.config(text="◆ LONG",fg=C["green"])
        else:
            self._badge.config(text="",fg=C["muted"])

    def update_short(self, in_short, avg_entry=0.0, dca_index=0,
                     current_price=0.0, leverage=1, funding_rate=0.0,
                     side="SHORT"):
        self._in_short  = in_short
        self._dca_level = dca_index
        if in_short and avg_entry > 0:
            if side == "LONG":
                pnl_pct = (current_price - avg_entry) / avg_entry * 100 if current_price > 0 else 0.0
                arrow   = "▲"
                bar_col = C["green"]
            else:
                pnl_pct = (avg_entry - current_price) / avg_entry * 100 if current_price > 0 else 0.0
                arrow   = "▼"
                bar_col = C["red"]
            pnl_col = C["green"] if pnl_pct >= 0 else C["red"]
            self._trade_lbl.config(
                text=f"{arrow} avg ${avg_entry:,.4f}  DCA#{dca_index}  {pnl_pct:+.2f}%",
                fg=pnl_col)
            self._top_bar.config(bg=bar_col)
            lev_str  = f"  {leverage}×" if leverage > 1 else ""
            fund_str = f"  fund {funding_rate*100:.4f}%/8h" if funding_rate != 0 else ""
            self._funding_lbl.config(
                text=f"{side}{lev_str}{fund_str}",
                fg=C["green"] if side == "LONG" else C["orange"])
        else:
            self._trade_lbl.config(text="NO POSITION", fg=C["muted"])
            self._top_bar.config(bg=self._color)
            self._dca_level = 0
            self._funding_lbl.config(text="")
        self._draw_dca_bar()

# ─────────────────────────────────────────────────────────────────────────────
# Futures Candlestick Chart  (click coin card to open)
# ─────────────────────────────────────────────────────────────────────────────
class FuturesCandlestickChart(tk.Toplevel):
    """
    Institutional futures chart with SHORT position overlays.

    Features:
      • OHLC candlesticks + volume bars (futures klines)
      • AI HIGH/LOW boundary lines from boundaries.json
      • Short position overlays: avg_entry line, cover target line, DCA levels
      • Crosshair hover with OHLCV tooltip
      • Timeframe switcher: 1H / 4H / 1D / 1W
      • Auto-refresh every 30 seconds via mark price ticker
      • Right-side panel: Open Short / Add / Cover / Limit Close
    """

    TF_MAP  = {"1m":"1m","15m":"15m","1H":"1h","4H":"4h","1D":"1d","1W":"1w","3D":"3d","1M":"1M"}
    TF_LIMIT= {"1m":120,"15m":120,"1H":120,"4H":100,"1D":100,"1W":80,"3D":80,"1M":80}
    PANEL_W = 260

    def __init__(self, parent, coin: str, color: str, client, settings: dict):
        super().__init__(parent)
        self._coin       = coin
        self._color      = color
        self._client     = client
        self._settings   = settings
        self._tf         = "1D"
        self._candles    = []
        self._boundaries = {}
        self._crosshair_x = None
        self._after_id    = None
        self._price_after = None
        self._live_price  = 0.0
        self._geo         = None

        # Position state
        self._in_short    = False
        self._avg_entry   = 0.0
        self._dca_index   = 0
        self._total_margin= 0.0
        self._leverage    = 1
        self._cover_pct   = 0.03

        # Overlay toggles — prefixed _tog_ to avoid colliding with method names
        self._show_fib    = True
        self._show_smc    = True
        self._tog_str     = True   # BOS / CHoCH
        self._tog_fvg     = True   # Fair Value Gaps
        self._tog_ob      = True   # Order Blocks / demand-supply zones
        self._tog_sw      = True   # Liquidity sweeps
        self._tog_liq     = True   # Equal Highs / Lows
        self._fib_btn     = None
        self._smc_btn     = None
        self._smc_sub_btns: dict = {}

        # SMC cache (recomputed on each redraw, cached per candle set)
        self._cached_candle_id = None

        self.title(f"{coin}  — Futures Chart  (SHORT)")
        self.configure(bg=C["bg"])
        self.geometry("1160x640")
        self.minsize(860,480)

        self._build()
        self._load_state()
        self._load_boundaries()
        self._fetch_and_draw()
        self._start_price_ticker()

    # ── Build ─────────────────────────────────────────────────────────────
    def _build(self):
        # Top bar
        topbar=tk.Frame(self,bg=C["chrome"],height=38)
        topbar.pack(fill="x"); topbar.pack_propagate(False)
        tk.Frame(topbar,bg=self._color,width=4).pack(side="left",fill="y")
        tk.Label(topbar,text=f"  {self._coin}  ▼ FUTURES",
                 bg=C["chrome"],fg=self._color,
                 font=("Courier New",8,"bold")).pack(side="left",padx=(6,10))

        # TF buttons — all 8 timeframes
        self._tf_btns={}
        for tf in self.TF_MAP:
            active=(tf==self._tf)
            btn=NeonButton(topbar,tf,C["orange"] if active else C["muted"],
                           command=lambda t=tf: self._switch_tf(t),
                           btn_w=36,btn_h=26)
            btn.pack(side="left",padx=1,pady=5)
            self._tf_btns[tf]=btn

        # Overlay toggles (right side, before REFRESH)
        NeonButton(topbar,"REFRESH",C["muted"],
                   command=self._fetch_and_draw,btn_w=70,btn_h=24).pack(side="right",padx=4,pady=6)

        # SMC sub-toggles (hidden until SMC is on)
        self._smc_sub_frame=tk.Frame(topbar,bg=C["chrome"])
        for key,lbl,col,attr in [
            ("STR","STR","#00FF88","_tog_str"),
            ("FVG","FVG","#44DDFF","_tog_fvg"),
            ("OB", "OB", "#FF8844","_tog_ob"),
            ("SW", "SW", "#FF4488","_tog_sw"),
            ("LIQ","LIQ","#CC88FF","_tog_liq"),
        ]:
            def _make(a=attr,c=col):
                def _toggle():
                    setattr(self,a,not getattr(self,a))
                    b._color=c if getattr(self,a) else C["muted"]; b._draw(); self._draw()
                return _toggle
            b=NeonButton(self._smc_sub_frame,lbl,col,command=_make(),btn_w=34,btn_h=22)
            b.pack(side="right",padx=1,pady=7)
            self._smc_sub_btns[key]=b

        def _toggle_smc():
            self._show_smc=not self._show_smc
            self._smc_btn._color=C["cyan"] if self._show_smc else C["muted"]
            self._smc_btn._draw()
            if self._show_smc: self._smc_sub_frame.pack(side="right",padx=0)
            else:              self._smc_sub_frame.pack_forget()
            self._draw()

        def _toggle_fib():
            self._show_fib=not self._show_fib
            self._fib_btn._color=C["yellow"] if self._show_fib else C["muted"]
            self._fib_btn._draw(); self._draw()

        self._smc_btn=NeonButton(topbar,"SMC",C["cyan"],command=_toggle_smc,btn_w=42,btn_h=26)
        self._smc_btn.pack(side="right",padx=2,pady=5)
        self._fib_btn=NeonButton(topbar,"FIB",C["yellow"],command=_toggle_fib,btn_w=40,btn_h=26)
        self._fib_btn.pack(side="right",padx=2,pady=5)
        # Show SMC sub-frame by default since SMC is on
        self._smc_sub_frame.pack(side="right",padx=0)

        self._ohlcv_lbl=tk.Label(topbar,text="",bg=C["chrome"],fg=C["text2"],font=F["xs"])
        self._ohlcv_lbl.pack(side="right",padx=6)
        self._refresh_dot=tk.Label(topbar,text="●",bg=C["chrome"],fg=C["muted"],font=F["xs"])
        self._refresh_dot.pack(side="right",padx=(0,2))

        _hairline(self,C["border2"]).pack(fill="x")

        # Body: chart + panel
        body=tk.Frame(self,bg=C["bg"]); body.pack(fill="both",expand=True)

        # Chart column
        chart_col=tk.Frame(body,bg=C["bg"]); chart_col.pack(side="left",fill="both",expand=True)
        self._chart=tk.Canvas(chart_col,bg=C["bg"],highlightthickness=0)
        self._chart.pack(fill="both",expand=True)
        _hairline(chart_col,C["border"]).pack(fill="x")
        self._vol_canvas=tk.Canvas(chart_col,bg=C["bg"],height=60,highlightthickness=0)
        self._vol_canvas.pack(fill="x")

        # Right panel
        _hairline(body,C["border2"],orient="v").pack(side="left",fill="y")
        self._panel=tk.Frame(body,bg=C["surface"],width=self.PANEL_W)
        self._panel.pack(side="left",fill="y"); self._panel.pack_propagate(False)
        self._build_panel()

        # Status bar
        sb=tk.Frame(self,bg=C["chrome"],height=20); sb.pack(fill="x")
        sb.pack_propagate(False)
        self._status_lbl=tk.Label(sb,text="Loading…",bg=C["chrome"],fg=C["muted"],font=F["xs"])
        self._status_lbl.pack(side="left",padx=10)
        self._update_lbl=tk.Label(sb,text="",bg=C["chrome"],fg=C["muted"],font=F["xs"])
        self._update_lbl.pack(side="right",padx=10)

        # Chart bindings
        self._chart.bind("<Configure>",lambda _: self._draw())
        self._chart.bind("<Motion>",   self._on_mouse_move)
        self._chart.bind("<Leave>",    self._on_mouse_leave)
        self.protocol("WM_DELETE_WINDOW",self._on_close)

    def _build_panel(self):
        """Right-side trade panel for futures actions."""
        p=self._panel
        PW=self.PANEL_W-16

        canvas=tk.Canvas(p,bg=C["surface"],highlightthickness=0)
        vsb=DarkScrollbar(p,command=canvas.yview)
        canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right",fill="y"); canvas.pack(side="left",fill="both",expand=True)
        sp=tk.Frame(canvas,bg=C["surface"])
        sw=canvas.create_window((0,0),window=sp,anchor="nw")
        sp.bind("<Configure>",lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>",lambda e: canvas.itemconfig(sw,width=e.width))
        sp.bind("<MouseWheel>",lambda e: canvas.yview_scroll(int(-1*(e.delta/120)),"units"))
        canvas.bind("<MouseWheel>",lambda e: canvas.yview_scroll(int(-1*(e.delta/120)),"units"))

        def _sep(): _hairline(sp,C["border"]).pack(fill="x",pady=3)
        def _lbl(t,col=C["label"]):
            tk.Label(sp,text=t,bg=C["surface"],fg=col,
                     font=("Courier New",8,"bold")).pack(anchor="w",padx=8,pady=(5,1))
        def _btn(t,col,cmd,h=26):
            NeonButton(sp,t,col,command=cmd,btn_w=PW,btn_h=h).pack(fill="x",padx=8,pady=2)
        def _row(label,var,unit=""):
            row=tk.Frame(sp,bg=C["surface"]); row.pack(fill="x",padx=8,pady=1)
            tk.Label(row,text=label,bg=C["surface"],fg=C["label"],
                     font=("Courier New",8),width=6,anchor="w").pack(side="left")
            tk.Entry(row,textvariable=var,bg=C["surface2"],fg=C["text"],
                     insertbackground=C["orange"],relief="flat",
                     width=9,font=("Courier New",8)).pack(side="left",padx=2)
            if unit: tk.Label(row,text=unit,bg=C["surface"],fg=C["muted"],
                              font=("Courier New",8)).pack(side="left")

        # Header
        tk.Frame(sp,bg=self._color,height=2).pack(fill="x")
        tk.Label(sp,text=f"  ▼ FUTURES  {self._coin}",
                 bg=C["surface"],fg=self._color,
                 font=("Courier New",10,"bold")).pack(anchor="w",padx=8,pady=(6,0))

        # Live price + PnL
        self._panel_price=tk.Label(sp,text="$ —",bg=C["surface"],fg=C["text"],
                                    font=("Courier New",14,"bold"))
        self._panel_price.pack(anchor="w",padx=8,pady=(2,0))
        self._panel_pnl=tk.Label(sp,text="",bg=C["surface"],fg=C["muted"],
                                  font=("Courier New",8))
        self._panel_pnl.pack(anchor="w",padx=8)
        _sep()

        # Position summary
        _lbl("POSITION",C["orange"])
        self._pos_lbl=tk.Label(sp,text="No open position",bg=C["surface"],fg=C["muted"],
                                font=("Courier New",8),justify="left",wraplength=PW)
        self._pos_lbl.pack(anchor="w",padx=8,pady=(0,2))
        _sep()

        # Open Short
        _lbl("OPEN SHORT",C["red"])
        self._open_usdt=tk.StringVar(value="10")
        self._open_lev =tk.StringVar(value="1")
        _row("USDT:",self._open_usdt,"USDT")
        lev_row=tk.Frame(sp,bg=C["surface"]); lev_row.pack(fill="x",padx=8,pady=1)
        tk.Label(lev_row,text="Lev:",bg=C["surface"],fg=C["label"],
                 font=("Courier New",8)).pack(side="left")
        for lv in ["1","2","3"]:
            tk.Radiobutton(lev_row,text=f" {lv}×",variable=self._open_lev,value=lv,
                           bg=C["surface"],fg=C["orange"],activebackground=C["surface"],
                           selectcolor=C["surface2"],font=("Courier New",8)).pack(side="left",padx=2)
        self._open_status=tk.Label(sp,text="",bg=C["surface"],fg=C["red"],
                                    font=("Courier New",7),wraplength=PW)
        self._open_status.pack(anchor="w",padx=8)
        _btn(f"OPEN SHORT  {self._coin}",C["red"],self._do_open_short,h=28)
        _sep()

        # Add to short (DCA)
        _lbl("ADD TO SHORT",C["orange"])
        self._add_usdt=tk.StringVar(value="10")
        _row("USDT:",self._add_usdt,"USDT")
        self._add_status=tk.Label(sp,text="",bg=C["surface"],fg=C["orange"],
                                   font=("Courier New",7),wraplength=PW)
        self._add_status.pack(anchor="w",padx=8)
        _btn("ADD TO SHORT",C["orange"],self._do_add_short)
        _sep()

        # Cover short
        _lbl("COVER SHORT",C["green"])
        tk.Label(sp,text="Closes entire position (BUY to cover)",
                 bg=C["surface"],fg=C["muted"],font=("Courier New",7),wraplength=PW).pack(anchor="w",padx=8)
        self._cover_status=tk.Label(sp,text="",bg=C["surface"],fg=C["green"],
                                     font=("Courier New",7),wraplength=PW)
        self._cover_status.pack(anchor="w",padx=8)
        _btn(f"COVER ALL  {self._coin}",C["green"],self._do_cover_all,h=28)

        self._partial_pct=tk.StringVar(value="50")
        _row("Cover%:",self._partial_pct,"%")
        _btn("COVER PARTIAL",C["green"],self._do_cover_partial)
        _sep()

        # Limit close (short)
        _lbl("LIMIT CLOSE",C["cyan"])
        tk.Label(sp,text="GTC buy order — fills even if offline",
                 bg=C["surface"],fg=C["muted"],font=("Courier New",7)).pack(anchor="w",padx=8)
        self._limit_price_var=tk.StringVar(value="")
        _row("Price:",self._limit_price_var,"USDT")
        self._limit_status=tk.Label(sp,text="",bg=C["surface"],fg=C["cyan"],
                                     font=("Courier New",7),wraplength=PW)
        self._limit_status.pack(anchor="w",padx=8)
        _btn("PLACE LIMIT CLOSE",C["cyan"],self._do_limit_close)
        _sep()

        # ── LONG SECTION ──────────────────────────────────────────────────
        _lbl("▲ OPEN LONG",C["green"])
        tk.Label(sp,text="BUY futures — profit when price rises",
                 bg=C["surface"],fg=C["muted"],font=("Courier New",7),wraplength=PW).pack(anchor="w",padx=8)
        self._long_usdt=tk.StringVar(value="10")
        self._long_lev =tk.StringVar(value="1")
        _row("USDT:",self._long_usdt,"USDT")
        long_lev_row=tk.Frame(sp,bg=C["surface"]); long_lev_row.pack(fill="x",padx=8,pady=1)
        tk.Label(long_lev_row,text="Lev:",bg=C["surface"],fg=C["label"],
                 font=("Courier New",8)).pack(side="left")
        for lv in ["1","2","3"]:
            tk.Radiobutton(long_lev_row,text=f" {lv}×",variable=self._long_lev,value=lv,
                           bg=C["surface"],fg=C["green"],activebackground=C["surface"],
                           selectcolor=C["surface2"],font=("Courier New",8)).pack(side="left",padx=2)
        self._long_open_status=tk.Label(sp,text="",bg=C["surface"],fg=C["green"],
                                         font=("Courier New",7),wraplength=PW)
        self._long_open_status.pack(anchor="w",padx=8)
        _btn(f"OPEN LONG  {self._coin}",C["green"],self._do_open_long,h=28)
        _sep()

        _lbl("▲ ADD TO LONG",C["cyan"])
        self._long_add_usdt=tk.StringVar(value="10")
        _row("USDT:",self._long_add_usdt,"USDT")
        self._long_add_status=tk.Label(sp,text="",bg=C["surface"],fg=C["cyan"],
                                        font=("Courier New",7),wraplength=PW)
        self._long_add_status.pack(anchor="w",padx=8)
        _btn("ADD TO LONG",C["cyan"],self._do_add_long)
        _sep()

        _lbl("▲ CLOSE LONG",C["green"])
        tk.Label(sp,text="Closes entire long (SELL to exit)",
                 bg=C["surface"],fg=C["muted"],font=("Courier New",7),wraplength=PW).pack(anchor="w",padx=8)
        self._long_close_status=tk.Label(sp,text="",bg=C["surface"],fg=C["green"],
                                          font=("Courier New",7),wraplength=PW)
        self._long_close_status.pack(anchor="w",padx=8)
        _btn(f"CLOSE LONG  {self._coin}",C["green"],self._do_close_long,h=28)
        self._long_partial_pct=tk.StringVar(value="50")
        _row("Close%:",self._long_partial_pct,"%")
        _btn("CLOSE LONG PARTIAL",C["cyan"],self._do_close_long_partial)
        _sep()

        _lbl("▲ LIMIT OPEN LONG",C["muted"])
        tk.Label(sp,text="GTC BUY order — fills even if offline",
                 bg=C["surface"],fg=C["muted"],font=("Courier New",7)).pack(anchor="w",padx=8)
        self._long_limit_price=tk.StringVar(value="")
        self._long_limit_usdt =tk.StringVar(value="10")
        _row("Price:",self._long_limit_price,"USDT")
        _row("USDT:", self._long_limit_usdt, "USDT")
        self._long_limit_status=tk.Label(sp,text="",bg=C["surface"],fg=C["muted"],
                                          font=("Courier New",7),wraplength=PW)
        self._long_limit_status.pack(anchor="w",padx=8)
        _btn("PLACE LIMIT LONG",C["muted"],self._do_limit_open_long)
        tk.Label(sp,text="",bg=C["surface"]).pack(pady=4)

    # ── State loading ──────────────────────────────────────────────────────
    def _load_state(self):
        """Load current short position from futures_state.json."""
        try:
            with open(FUT_STATE_PATH,"r") as f:
                state=json.load(f)
            ts=state.get(self._coin,{})
            self._in_short    =ts.get("in_trade",False)
            self._avg_entry   =ts.get("avg_entry",ts.get("entry_price",0.0))
            self._dca_index   =ts.get("dca_index",0)
            self._total_margin=ts.get("total_margin",0.0)
            self._leverage    =ts.get("leverage",1)
            cover_targets=[0.03,0.04,0.05,0.06,0.07,0.08,0.09,0.10]
            self._cover_pct=cover_targets[min(self._dca_index,len(cover_targets)-1)]
        except Exception:
            pass
        self._update_position_panel()

    def _update_position_panel(self):
        """Refresh position label in panel."""
        if self._in_short and self._avg_entry>0:
            cur=self._live_price or 0.0
            pnl=(self._avg_entry-cur)/self._avg_entry*100 if cur>0 else 0.0
            pnl_col=C["green"] if pnl>=0 else C["red"]
            cover_price=self._avg_entry*(1-self._cover_pct)
            nl=chr(10)
            self._pos_lbl.config(
                text=(f"IN SHORT  {self._leverage}×  DCA#{self._dca_index}{nl}"
                      f"Avg entry: ${self._avg_entry:,.4f}{nl}"
                      f"Margin:    ${self._total_margin:,.2f}{nl}"
                      f"P&L:       {pnl:+.2f}%{nl}"
                      f"Cover at:  ${cover_price:,.4f}"),
                fg=pnl_col if pnl!=0 else C["orange"])
        else:
            self._pos_lbl.config(text="No open position",fg=C["muted"])

    def _load_boundaries(self):
        """Load AI boundaries from boundaries.json."""
        tf_map={
            "1m":"1hr","15m":"1hr",          # short TFs use 1hr boundary
            "1H":"1hr","4H":"4hr","1D":"1day",
            "1W":"1wk","3D":"3day","1M":"1wk"
        }
        tf_key=tf_map.get(self._tf,"1day")
        try:
            nd=BASE_DIR if self._coin=="BTC" else BASE_DIR/self._coin
            bp=nd/"boundaries.json"
            if bp.exists():
                with open(bp,"r") as f: bd=json.load(f)
                self._boundaries=bd.get(tf_key,{})
                # Sanity: boundaries must be within 60% of last candle price
                if self._candles:
                    cur=float(self._candles[-1][4])
                    lo=self._boundaries.get("low",0.0)
                    hi=self._boundaries.get("high",0.0)
                    if lo>0 and abs(lo-cur)/cur>0.60: self._boundaries={}
                    elif hi>0 and abs(hi-cur)/cur>0.60: self._boundaries={}
        except Exception:
            self._boundaries={}

    # ── Price ticker ───────────────────────────────────────────────────────
    def _start_price_ticker(self):
        self._tick_price()

    def _tick_price(self):
        try:
            if not self.winfo_exists(): return
        except Exception: return

        def _fetch():
            try:
                price=self._client.get_mark_price(self._coin)
                self._live_price=price
                def _upd():
                    try:
                        if not self.winfo_exists(): return
                        self._panel_price.config(text=f"$ {price:,.4f}",fg=C["text"])
                        if self._in_short and self._avg_entry>0:
                            pnl=(self._avg_entry-price)/self._avg_entry*100
                            col=C["green"] if pnl>=0 else C["red"]
                            self._panel_pnl.config(
                                text=f"{pnl:+.2f}%  (avg ${self._avg_entry:,.4f})",fg=col)
                        self._update_position_panel()
                        if self._candles:
                            self._draw_live_price_tag(price)
                    except Exception: pass
                self.after(0,_upd)
            except Exception: pass
            finally:
                def _resched():
                    try:
                        if self.winfo_exists():
                            self._price_after=self.after(5000,self._tick_price)
                    except Exception: pass
                self.after(0,_resched)

        threading.Thread(target=_fetch,daemon=True).start()

    # ── Data fetch ─────────────────────────────────────────────────────────
    def _fetch_and_draw(self):
        if self._after_id:
            try: self.after_cancel(self._after_id)
            except: pass
            self._after_id=None
        try:
            if not self.winfo_exists(): return
        except Exception: return

        self._refresh_dot.config(fg=C["yellow"])
        self._status_lbl.config(text="Fetching data…")

        def _fetch():
            try:
                interval=self.TF_MAP.get(self._tf,"1d")
                limit=self.TF_LIMIT.get(self._tf,80)
                raw=self._client.get_klines(self._coin,interval,limit=limit)
                candles=[(int(k[0]),float(k[1]),float(k[2]),
                          float(k[3]),float(k[4]),float(k[5])) for k in raw]
                self._candles=candles
                self._load_state()
                self._load_boundaries()

                def _done():
                    try:
                        if not self.winfo_exists(): return
                        self._draw()
                        self._refresh_dot.config(fg=C["green"])
                        self._status_lbl.config(text=f"{len(candles)} candles  ·  {self._tf}")
                        self._update_lbl.config(text=f"Updated {time.strftime('%H:%M:%S')}")
                    except Exception as e:
                        print(f"[FutChart/{self._coin}] draw error: {e}")
                self.after(0,_done)

            except Exception as exc:
                errmsg=str(exc) or type(exc).__name__
                def _err(e=errmsg):
                    try:
                        if not self.winfo_exists(): return
                        self._status_lbl.config(text=f"Error: {e}",fg=C["red"])
                        self._refresh_dot.config(fg=C["red"])
                    except: pass
                self.after(0,_err)

            finally:
                def _reschedule():
                    try:
                        if self.winfo_exists():
                            delay=5000 if not self._candles else 30000
                            self._after_id=self.after(delay,self._fetch_and_draw)
                    except: pass
                self.after(0,_reschedule)

        threading.Thread(target=_fetch,daemon=True).start()

    def _switch_tf(self,tf):
        self._tf=tf
        for t,btn in self._tf_btns.items():
            btn._color=C["orange"] if t==tf else C["muted"]; btn._draw()
        self._fetch_and_draw()

    # ── Drawing ────────────────────────────────────────────────────────────
    def _draw(self):
        self._chart.delete("all")
        self._vol_canvas.delete("all")
        candles=self._candles
        if not candles:
            self._chart.create_text(
                self._chart.winfo_width()//2,self._chart.winfo_height()//2,
                text="No data — waiting for fetch…",fill=C["muted"],font=F["md"])
            return

        cw=self._chart.winfo_width()  or 860
        ch=self._chart.winfo_height() or 400
        vh=self._vol_canvas.winfo_height() or 60

        PAD_L=88; PAD_R=76; PAD_T=22; PAD_B=26
        plot_w=cw-PAD_L-PAD_R; plot_h=ch-PAD_T-PAD_B
        n=len(candles)
        slot_w=plot_w/n; candle_w=max(2,slot_w*0.6)

        highs=[c[2] for c in candles]; lows=[c[3] for c in candles]
        opens=[c[1] for c in candles]; closes=[c[4] for c in candles]
        price_hi=max(highs); price_lo=min(lows)

        # Include overlay prices in view range
        extras=[]
        bhi=self._boundaries.get("high",0.0); blo=self._boundaries.get("low",0.0)
        if bhi>0: extras.append(bhi)
        if blo>0: extras.append(blo)
        if self._in_short and self._avg_entry>0:
            extras.append(self._avg_entry)
            extras.append(self._avg_entry*(1-self._cover_pct))
        if extras:
            price_hi=max(price_hi,max(extras)); price_lo=min(price_lo,min(extras))
        price_range=price_hi-price_lo or 1.0
        price_hi+=price_range*0.07; price_lo-=price_range*0.07
        price_range=price_hi-price_lo

        def py(price): return PAD_T+(1-(price-price_lo)/price_range)*plot_h
        def px(i):     return PAD_L+(i+0.5)*slot_w

        # ── Grid ──────────────────────────────────────────────────────────
        for g in range(7):
            y=PAD_T+g*(plot_h/6); p_at_y=price_hi-g*(price_range/6)
            self._chart.create_line(PAD_L,y,cw-PAD_R,y,fill=C["border"],width=1)
            self._chart.create_text(PAD_L-4,y,text=f"{p_at_y:,.2f}",
                                     fill=C["label"],font=F["xs"],anchor="e")
        self._chart.create_line(PAD_L,PAD_T,PAD_L,ch-PAD_B,fill=C["border2"],width=1)
        self._chart.create_line(PAD_L,ch-PAD_B,cw-PAD_R,ch-PAD_B,fill=C["border2"],width=1)

        def _pos_line(price,color,dash,lbl_left,lbl_right,width=1):
            if price<=price_lo or price>=price_hi: return
            y=py(price)
            self._chart.create_line(PAD_L,y,cw-PAD_R,y,fill=color,width=width,dash=dash)
            self._chart.create_text(PAD_L+6,y-7,text=lbl_left,
                                     fill=color,font=F["xs"],anchor="w")
            self._chart.create_rectangle(cw-PAD_R,y-9,cw-PAD_R+70,y+9,fill=color,outline="")
            self._chart.create_text(cw-PAD_R+35,y,text=lbl_right,
                                     fill=C["bg"],font=F["xs"],anchor="center")

        # ── SMC overlays (drawn BEHIND candles) ───────────────────────────
        if self._show_smc and len(candles)>=10:
            self._draw_smc(candles,highs,lows,opens,closes,px,py,PAD_L,cw-PAD_R,ch-PAD_B,cw)

        # ── Fibonacci overlay ─────────────────────────────────────────────
        if self._show_fib and len(candles)>=10:
            self._draw_fibonacci(highs,lows,closes,px,py,PAD_L,cw-PAD_R,price_lo,price_hi)

        # ── AI boundary overlays ──────────────────────────────────────────
        if bhi>0:
            y=py(bhi)
            self._chart.create_line(PAD_L,y,cw-PAD_R,y,fill=C["purple"],width=2,dash=(8,4))
            self._chart.create_rectangle(cw-PAD_R,y-10,cw-2,y+10,fill=C["purple"],outline="")
            self._chart.create_text(cw-PAD_R+36,y,text=f"AI HI {bhi:,.2f}",
                                     fill="#ffffff",font=F["xs"],anchor="center")
            self._chart.create_text(PAD_L+6,y-8,text=f"AI HIGH  ${bhi:,.2f}",
                                     fill=C["purple"],font=F["xs"],anchor="w")
        if blo>0:
            y=py(blo)
            self._chart.create_line(PAD_L,y,cw-PAD_R,y,fill=C["cyan"],width=2,dash=(8,4))
            self._chart.create_rectangle(cw-PAD_R,y-10,cw-2,y+10,fill=C["cyan"],outline="")
            self._chart.create_text(cw-PAD_R+36,y,text=f"AI LO {blo:,.2f}",
                                     fill=C["bg"],font=F["xs"],anchor="center")
            self._chart.create_text(PAD_L+6,y-8,text=f"AI LOW  ${blo:,.2f}",
                                     fill=C["cyan"],font=F["xs"],anchor="w")

        # ── SHORT position overlays ───────────────────────────────────────
        if self._in_short and self._avg_entry>0:
            _pos_line(self._avg_entry,C["red"],(6,3),
                      f"ENTRY  ${self._avg_entry:,.4f}",
                      f"EN {self._avg_entry:,.2f}",width=2)
            cover_price=self._avg_entry*(1-self._cover_pct)
            _pos_line(cover_price,C["green"],(6,3),
                      f"COVER TARGET  -{self._cover_pct*100:.1f}%",
                      f"CV {cover_price:,.2f}",width=2)

        # ── Candlesticks + volume ─────────────────────────────────────────
        vol_max=max(c[5] for c in candles) or 1.0
        half_cw=candle_w/2
        for i,(ts,o,h,l,c,vol) in enumerate(candles):
            x=px(i); is_up=(c>=o)
            body_col=C["green"] if is_up else C["red"]
            self._chart.create_line(x,py(h),x,py(l),fill=body_col,width=1)
            y_top=py(max(o,c)); y_bot=py(min(o,c))
            self._chart.create_rectangle(x-half_cw,y_top,x+half_cw,
                                          max(y_top+1,y_bot),fill=body_col,outline=body_col)
            bar_h=max(1,int((vol/vol_max)*(vh-8)))
            self._vol_canvas.create_rectangle(
                x-half_cw,vh-bar_h,x+half_cw,vh,
                fill=_blend(body_col,0.45),outline="")

        # ── Time labels ───────────────────────────────────────────────────
        step=max(1,n//8)
        for i in range(0,n,step):
            ts_ms=candles[i][0]
            if self._tf in ("1M","1W","3D"):
                dt=time.strftime("%m/%d",time.localtime(ts_ms/1000))
            elif self._tf in ("1m","15m"):
                dt=time.strftime("%H:%M",time.localtime(ts_ms/1000))
            else:
                dt=time.strftime("%m/%d %H:%M",time.localtime(ts_ms/1000))
            self._chart.create_text(px(i),ch-PAD_B+10,text=dt,
                                     fill=C["muted"],font=F["xs"])

        # ── Last price tag ────────────────────────────────────────────────
        last_close=candles[-1][4]
        ylp=py(last_close)
        self._chart.create_line(PAD_L,ylp,cw-PAD_R,ylp,fill=self._color,width=1,dash=(2,4))
        self._chart.create_rectangle(cw-PAD_R,ylp-8,cw-2,ylp+8,fill=self._color,outline="")
        self._chart.create_text(cw-PAD_R+36,ylp,text=f"{last_close:,.2f}",
                                 fill=C["bg"],font=F["xs"],anchor="center")

        # ── Crosshair ─────────────────────────────────────────────────────
        if self._crosshair_x is not None:
            self._draw_crosshair(self._crosshair_x,candles,px,py,
                                  PAD_L,cw-PAD_R,PAD_T,ch-PAD_B,slot_w,n)

        self._geo=(PAD_L,PAD_R,PAD_T,PAD_B,plot_w,plot_h,slot_w,n,
                   price_lo,price_range,px,py)

    # ── Fibonacci retracement ──────────────────────────────────────────────
    def _draw_fibonacci(self,highs,lows,closes,px,py,x0,x1,price_lo,price_hi):
        """Draw Fibonacci retracement levels from the visible swing high to swing low."""
        fib_high=max(highs); fib_low=min(lows)
        fib_range=fib_high-fib_low
        if fib_range<=0: return

        FIB_LEVELS=[
            (0.000,"#666666","0.000",  False),
            (0.236,"#A0A0FF","0.236",  True),
            (0.382,"#FFD700","0.382 ★",True),
            (0.500,"#FF88AA","0.500 ★",True),
            (0.618,"#FF4444","0.618 ★",True),  # golden ratio — key SHORT entry zone
            (0.786,"#FFA500","0.786",  True),
            (1.000,"#666666","1.000",  False),
            (1.272,"#88FFCC","1.272",  True),  # extension
            (1.618,"#00FFCC","1.618 ★",True),  # golden extension
        ]

        # Shade the 0.382–0.618 zone (key SHORT supply zone for futures)
        y382=py(fib_high-fib_range*0.382)
        y618=py(fib_high-fib_range*0.618)
        if price_lo<(fib_high-fib_range*0.382)<price_hi and \
           price_lo<(fib_high-fib_range*0.618)<price_hi:
            self._chart.create_rectangle(x0,min(y382,y618),x1,max(y382,y618),
                                          fill="#330000",outline="",stipple="gray12")

        for ratio,color,label,is_key in FIB_LEVELS:
            fib_price=fib_high-fib_range*ratio
            if ratio>1.0: fib_price=fib_high+fib_range*(ratio-1.0)
            if fib_price<price_lo or fib_price>price_hi: continue
            y=py(fib_price)
            lw=2 if is_key else 1
            dash=(1,3) if not is_key else None
            kw={"fill":color,"width":lw}
            if dash: kw["dash"]=dash
            self._chart.create_line(x0,y,x1,y,**kw)
            self._chart.create_text(x0+6,y-7,text=f"Fib {label}  ${fib_price:,.2f}",
                                     fill=color,font=F["xs"],anchor="w")
            pill_w=64
            self._chart.create_rectangle(x1,y-8,x1+pill_w,y+8,
                                          fill=color,outline="",stipple="gray50")
            self._chart.create_text(x1+pill_w//2,y,text=f"{ratio:.3f}",
                                     fill="white",font=F["xs"],anchor="center")

    # ── SMC analysis helpers ───────────────────────────────────────────────
    def _smc_major_swings(self,highs,lows,lb=5,min_move=0.003):
        n=len(highs); swings=[]; last_p=highs[0]
        for i in range(lb,n-lb):
            h=highs[i]; lo=lows[i]
            if h==max(highs[max(0,i-lb):i+lb+1]):
                if abs(h-last_p)/max(last_p,0.001)>=min_move:
                    swings.append(("SH",i,h)); last_p=h
            elif lo==min(lows[max(0,i-lb):i+lb+1]):
                if abs(lo-last_p)/max(last_p,0.001)>=min_move:
                    swings.append(("SL",i,lo)); last_p=lo
        return swings

    def _smc_structure(self,swings):
        events=[]; trend="bearish"; last_sh=last_sl=None
        COLORS={
            "BOS_STRONG_BULL":("#00FF88","BOS+▲",2,(10,3)),
            "BOS_WEAK_BULL":  ("#88FFAA","bos▲", 1,(5,4)),
            "BOS_STRONG_BEAR":("#FF4444","BOS+▼",2,(10,3)),
            "BOS_WEAK_BEAR":  ("#FF9999","bos▼", 1,(5,4)),
            "CHOCH_BULL":     ("#FFD700","CHoCH▲",2,(6,3)),
            "CHOCH_BEAR":     ("#FFD700","CHoCH▼",2,(6,3)),
        }
        for t,idx,price in swings:
            if t=="SH":
                if last_sh and price>last_sh[1]:
                    st=(price-last_sh[1])/last_sh[1]
                    if trend=="bearish": events.append(("CHOCH_BULL",idx,last_sh[1])); trend="bullish"
                    elif st>=0.003:     events.append(("BOS_STRONG_BULL",idx,last_sh[1]))
                    else:               events.append(("BOS_WEAK_BULL",idx,last_sh[1]))
                last_sh=(idx,price)
            else:
                if last_sl and price<last_sl[1]:
                    st=(last_sl[1]-price)/last_sl[1]
                    if trend=="bullish": events.append(("CHOCH_BEAR",idx,last_sl[1])); trend="bearish"
                    elif st>=0.003:      events.append(("BOS_STRONG_BEAR",idx,last_sl[1]))
                    else:                events.append(("BOS_WEAK_BEAR",idx,last_sl[1]))
                last_sl=(idx,price)
        return events,trend,COLORS

    def _smc_fvg(self,highs,lows,n,min_gap=0.001):
        fvgs=[]
        for i in range(2,n):
            mid=(highs[i]+lows[i-2])/2 or 1.0
            if highs[i-2]<lows[i] and (lows[i]-highs[i-2])/mid>=min_gap:
                filled=any(lows[j]<=highs[i-2] for j in range(i+1,n))
                fvgs.append(("BULL_FVG",i-2,highs[i-2],lows[i],filled))
            if lows[i-2]>highs[i] and (lows[i-2]-highs[i])/mid>=min_gap:
                filled=any(highs[j]>=lows[i-2] for j in range(i+1,n))
                fvgs.append(("BEAR_FVG",i-2,highs[i],lows[i-2],filled))
        return ([f for f in fvgs if not f[4]][-6:]+[f for f in fvgs if f[4]][-3:])

    def _smc_order_blocks(self,highs,lows,opens,closes,n):
        obs=[]
        for i in range(1,n-1):
            up=(closes[i+1]-opens[i+1])/max(opens[i+1],0.001)
            dn=(opens[i+1]-closes[i+1])/max(opens[i+1],0.001)
            if closes[i]<opens[i] and up>=0.003:
                obs.append(("BULL_OB",i,lows[i],highs[i]))
            if closes[i]>opens[i] and dn>=0.003:
                obs.append(("BEAR_OB",i,lows[i],highs[i]))
        seen=[]; clean=[]
        for ob in reversed(obs):
            mid=(ob[2]+ob[3])/2
            if not any(abs(mid-s)/s<0.005 for s in seen):
                seen.append(mid); clean.append(ob)
        return list(reversed(clean))[-8:]

    def _smc_liquidity(self,highs,lows,tol=0.0025):
        eqh=[]; eql=[]; sh={}; sl={}
        for i in range(len(highs)):
            h=highs[i]; lo=lows[i]
            matched=False
            for ph,(pi,cnt) in list(sh.items()):
                if abs(h-ph)/ph<tol:
                    sh[ph]=(i,cnt+1)
                    if cnt+1==2: eqh.append((i,ph))
                    matched=True; break
            if not matched: sh[h]=(i,1)
            matched=False
            for pl,(pi,cnt) in list(sl.items()):
                if abs(lo-pl)/pl<tol:
                    sl[pl]=(i,cnt+1)
                    if cnt+1==2: eql.append((i,pl))
                    matched=True; break
            if not matched: sl[lo]=(i,1)
        return eqh[-5:],eql[-5:]

    def _smc_sweeps(self,highs,lows,closes,n):
        sweeps=[]
        for i in range(3,n):
            hi=highs[i]; lo=lows[i]; cl=closes[i]
            phi=highs[i-1]; plo=lows[i-1]
            if hi>phi and cl<phi and (hi-phi)/phi>=0.001:
                sweeps.append(("SW_HIGH",i,hi))
            if lo<plo and cl>plo and (plo-lo)/plo>=0.001:
                sweeps.append(("SW_LOW",i,lo))
        return sweeps[-10:]

    # ── Main SMC drawing ───────────────────────────────────────────────────
    def _draw_smc(self,candles,highs,lows,opens,closes,px,py,x0,x1,ybot,cw):
        n=len(candles)
        swings=self._smc_major_swings(highs,lows)
        events,trend,COLORS=self._smc_structure(swings)
        price=closes[-1]

        # ── Order Blocks / Demand-Supply Zones ────────────────────────────
        if self._tog_ob:
            obs=self._smc_order_blocks(highs,lows,opens,closes,n)
            for ob_type,ob_idx,ob_lo,ob_hi in obs:
                if ob_idx>=n: continue
                x_ob=px(ob_idx)-max(2,(x1-x0)/n/2)
                y0_ob=py(ob_hi); y1_ob=py(ob_lo)
                if ob_type=="BULL_OB":
                    # Demand zone (bullish OB) — green fill
                    self._chart.create_rectangle(x_ob,y0_ob,x1,y1_ob,
                                                  fill="#002211",outline="#00CC44",stipple="gray25")
                    self._chart.create_text(x_ob+4,y0_ob+8,text="DEMAND",
                                             fill="#00CC44",font=("Courier New",6,"bold"),anchor="w")
                else:
                    # Supply zone (bearish OB) — red fill
                    self._chart.create_rectangle(x_ob,y0_ob,x1,y1_ob,
                                                  fill="#220011",outline="#CC2244",stipple="gray25")
                    self._chart.create_text(x_ob+4,y0_ob+8,text="SUPPLY",
                                             fill="#CC2244",font=("Courier New",6,"bold"),anchor="w")

        # ── Fair Value Gaps ───────────────────────────────────────────────
        if self._tog_fvg:
            fvgs=self._smc_fvg(highs,lows,n)
            for fvg_type,fi,g_lo,g_hi,filled in fvgs:
                if fi>=n-1: continue
                y0f=py(g_hi); y1f=py(g_lo)
                if fvg_type=="BULL_FVG":
                    fc="#001122" if not filled else "#001108"
                    bc="#44DDFF" if not filled else "#224433"
                    lt="FVG↑" if not filled else "FVG↑✓"
                else:
                    fc="#220011" if not filled else "#110000"
                    bc="#FF6644" if not filled else "#442222"
                    lt="FVG↓" if not filled else "FVG↓✓"
                self._chart.create_rectangle(px(fi),y0f,x1,y1f,
                                              fill=fc,outline=bc,stipple="gray25" if not filled else "gray12")
                mid_y=(y0f+y1f)//2
                self._chart.create_text(px(fi)+4,mid_y,text=lt,
                                         fill=bc,font=("Courier New",6,"bold"),anchor="w")

        # ── Liquidity Sweeps ──────────────────────────────────────────────
        if self._tog_sw:
            sweeps=self._smc_sweeps(highs,lows,closes,n)
            for sw_type,si,sw_price in sweeps:
                x=px(si); y=py(sw_price)
                if sw_type=="SW_HIGH":
                    col="#FF4488"
                    self._chart.create_line(x,y,x,y+14,fill=col,width=2)
                    self._chart.create_polygon(x-5,y+14,x+5,y+14,x,y+22,fill=col,outline="")
                    self._chart.create_text(x,y-8,text="SW↑",fill=col,
                                             font=("Courier New",7,"bold"),anchor="center")
                else:
                    col="#44FF88"
                    self._chart.create_line(x,y,x,y-14,fill=col,width=2)
                    self._chart.create_polygon(x-5,y-14,x+5,y-14,x,y-22,fill=col,outline="")
                    self._chart.create_text(x,y+8,text="SW↓",fill=col,
                                             font=("Courier New",7,"bold"),anchor="center")

        # ── Swing High/Low markers ────────────────────────────────────────
        if self._tog_str:
            for sw_type,sw_idx,sw_price in swings:
                x=px(sw_idx); y=py(sw_price)
                if sw_type=="SH":
                    self._chart.create_polygon(x-5,y-6,x+5,y-6,x,y+2,fill="#FF6B9D",outline="")
                    self._chart.create_text(x,y-14,text="SH",fill="#FF6B9D",
                                             font=("Courier New",6),anchor="center")
                else:
                    self._chart.create_polygon(x-5,y+6,x+5,y+6,x,y-2,fill="#00E5FF",outline="")
                    self._chart.create_text(x,y+14,text="SL",fill="#00E5FF",
                                             font=("Courier New",6),anchor="center")

            # ── BOS / CHoCH lines ──────────────────────────────────────────
            for ev_type,ev_idx,ev_price in events[-10:]:
                if ev_type not in COLORS: continue
                col,lbl,lw,dash=COLORS[ev_type]
                y=py(ev_price); xev=px(ev_idx)
                self._chart.create_line(xev,y,x1,y,fill=col,width=lw,dash=dash)
                lbl_w=max(52,len(lbl)*7+10)
                self._chart.create_rectangle(xev,y-9,xev+lbl_w,y+9,fill=col,outline="")
                self._chart.create_text(xev+lbl_w//2,y,text=lbl,
                                         fill="#000000",font=("Courier New",7,"bold"),anchor="center")

            # Trend label
            t_txt="▲ BULLISH  HH+HL" if trend=="bullish" else "▼ BEARISH  LH+LL"
            t_col="#00FF88" if trend=="bullish" else "#FF4444"
            self._chart.create_rectangle(x0+4,28,x0+175,45,fill=C["chrome"],outline="")
            self._chart.create_text(x0+8,36,text=t_txt,fill=t_col,
                                     font=("Courier New",8,"bold"),anchor="w")

        # ── Equal Highs / Lows (liquidity pools) ─────────────────────────
        if self._tog_liq:
            eqh,eql=self._smc_liquidity(highs,lows)
            LIQ_COL="#CC88FF"
            for eq_idx,eq_price in eqh:
                y=py(eq_price)
                self._chart.create_line(x0,y,x1,y,fill=LIQ_COL,width=1,dash=(3,5))
                self._chart.create_rectangle(x1,y-8,x1+52,y+8,fill=LIQ_COL,outline="")
                self._chart.create_text(x1+26,y,text="EQH 🎯",fill="#000000",
                                         font=("Courier New",6,"bold"),anchor="center")
            for eq_idx,eq_price in eql:
                y=py(eq_price)
                self._chart.create_line(x0,y,x1,y,fill=LIQ_COL,width=1,dash=(3,5))
                self._chart.create_rectangle(x1,y-8,x1+52,y+8,fill=LIQ_COL,outline="")
                self._chart.create_text(x1+26,y,text="EQL 🎯",fill="#000000",
                                         font=("Courier New",6,"bold"),anchor="center")

    def _draw_live_price_tag(self,price):
        try:
            geo=self._geo
            if not geo: return
            PAD_L=geo[0]; PAD_R=geo[1]; py=geo[11]
            cw=self._chart.winfo_width() or 860
            self._chart.delete("live_price")
            ylp=py(price)
            self._chart.create_line(PAD_L,ylp,cw-PAD_R,ylp,
                                     fill=self._color,width=1,dash=(2,4),tags="live_price")
            self._chart.create_rectangle(cw-PAD_R,ylp-8,cw-2,ylp+8,
                                          fill=self._color,outline="",tags="live_price")
            self._chart.create_text(cw-PAD_R+36,ylp,
                                     text=f"{price:,.2f}",fill=C["bg"],
                                     font=F["xs"],anchor="center",tags="live_price")
        except Exception: pass

    def _draw_crosshair(self,mouse_x,candles,px,py,x0,x1,y0,y1,slot_w,n):
        ch_h=self._chart.winfo_height() or 400
        self._chart.create_line(mouse_x,y0,mouse_x,y1,fill=C["muted"],width=1,dash=(3,3))
        idx=max(0,min(n-1,int((mouse_x-x0)/slot_w)))
        ts,o,h,l,c,vol=candles[idx]
        dt=time.strftime("%Y-%m-%d %H:%M",time.localtime(ts/1000))
        col=C["green"] if c>=o else C["red"]
        self._ohlcv_lbl.config(
            text=f"{dt}   O:{o:,.4f}  H:{h:,.4f}  L:{l:,.4f}  C:{c:,.4f}   Vol:{vol:,.2f}",
            fg=col)
        yc=py(c)
        self._chart.create_line(x0,yc,x1,yc,fill=C["muted"],width=1,dash=(3,3))

    def _on_mouse_move(self,event):
        geo=self._geo
        if not geo or not self._candles: return
        PAD_L=geo[0]; PAD_R=geo[1]
        if PAD_L<=event.x<=self._chart.winfo_width()-PAD_R:
            self._crosshair_x=event.x; self._draw()

    def _on_mouse_leave(self,_=None):
        self._crosshair_x=None; self._ohlcv_lbl.config(text=""); self._draw()

    # ── Trade actions ──────────────────────────────────────────────────────
    def _action_log(self,msg,error=False):
        col=C["red"] if error else C["green"]
        self._status_lbl.config(text=msg,fg=col)
        print(f"[FutChart/{self._coin}] {msg}")

    # ── Central state-update helper ──────────────────────────────────────
    def _notify_hub(self, delay_ms: int = 500):
        """
        Called after every trade action (open, add, cover, limit).
        1. Waits delay_ms then reloads this chart's state + redraws.
        2. Forces an immediate hub refresh (KPI tiles, coin cards).
        3. Refreshes FuturesTradeWindow if it is open.
        """
        def _do():
            # Reload chart state
            try: self._load_state()
            except Exception: pass
            try: self._draw()
            except Exception: pass

            # Force hub refresh — hub is the Toplevel's master chain root
            try:
                hub = self._find_hub()
                if hub:
                    hub._refresh()
            except Exception: pass

            # Refresh open FuturesTradeWindow
            try:
                hub = self._find_hub()
                if hub and hasattr(hub, "_trade_win") and hub._trade_win:
                    if hub._trade_win.winfo_exists():
                        hub._trade_win.refresh()
            except Exception: pass

        self.after(delay_ms, _do)

    def _find_hub(self):
        """Walk up the Tk widget tree to find the FuturesHub root."""
        w = self.master
        for _ in range(10):
            if w is None: break
            if hasattr(w, "_kpi_tiles") and hasattr(w, "_refresh"):
                return w
            try: w = w.master
            except: break
        # Fallback: check all Toplevel windows
        try:
            for child in self.winfo_toplevel().winfo_children():
                if hasattr(child, "_kpi_tiles"):
                    return child
        except: pass
        return None

    def _do_open_long(self):
        try:
            usdt=float(self._long_usdt.get())
            lev =int(self._long_lev.get())
            if usdt<5: raise ValueError("Minimum $5 USDT margin")
            ok=messagebox.askyesno(
                "Confirm OPEN LONG",
                f"Open LONG {self._coin}?\n\n"
                f"  Margin:   ${usdt:.2f} USDT\n"
                f"  Leverage: {lev}×\n"
                f"  Notional: ~${usdt*lev:,.2f} USDT\n\n"
                "This opens a LONG futures position.\nAre you sure?",
                icon="warning")
            if not ok: return
            self._client.open_long(self._coin, usdt, lev)
            self._long_open_status.config(text=f"✓ LONG opened ${usdt:.2f} {lev}×", fg=C["green"])
            self._action_log(f"LONG opened ${usdt:.2f} {lev}×")
            # Write to long state file immediately
            self._write_long_open_to_disk(usdt, lev)
            self._notify_hub(600)
        except Exception as exc:
            self._long_open_status.config(text=f"✗ {exc}", fg=C["red"])
            self._action_log(f"Open LONG failed: {exc}", error=True)

    def _write_long_open_to_disk(self, usdt: float, lev: int):
        """Write a new LONG entry into futures_long_state.json immediately."""
        try:
            price = self._live_price or 0.0
            try:
                pos = self._client.get_position(self._coin)
                if pos: price = pos.get("entry_price", price)
            except Exception: pass
            long_path = BASE_DIR / "hub_data" / "futures_long_state.json"
            try:
                st = json.loads(long_path.read_text()) if long_path.exists() else {}
            except Exception: st = {}
            st[self._coin] = {"in_trade":True,"entry_price":price,"avg_entry":price,
                               "total_margin":usdt,"leverage":lev,"dca_index":0,
                               "dca_add_times":[],"has_dca":False,"trail_high":price}
            tmp = long_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(st,indent=2)); tmp.replace(long_path)
            long_port = BASE_DIR / "hub_data" / "futures_long_portfolio.json"
            try: pt = json.loads(long_port.read_text()) if long_port.exists() else {"deployed":{}}
            except: pt = {"deployed":{}}
            pt.setdefault("deployed",{})[self._coin] = pt["deployed"].get(self._coin,0.0)+usdt
            tmp = long_port.with_suffix(".tmp")
            tmp.write_text(json.dumps(pt,indent=2)); tmp.replace(long_port)
        except Exception as exc:
            self._action_log(f"Long state write error: {exc}", error=True)

    def _do_add_long(self):
        try:
            usdt=float(self._long_add_usdt.get())
            lev =self._leverage or 1
            if usdt<5: raise ValueError("Minimum $5 USDT")
            ok=messagebox.askyesno("Confirm ADD TO LONG",
                f"Add ${usdt:.2f} USDT to {self._coin} long?\nLeverage: {lev}×\n\nAre you sure?")
            if not ok: return
            self._client.add_long(self._coin, usdt, lev)
            self._long_add_status.config(text=f"✓ Added ${usdt:.2f} to long", fg=C["cyan"])
            self._action_log(f"Added ${usdt:.2f} to LONG")
            self._write_long_open_to_disk(usdt, lev)
            self._notify_hub(600)
        except Exception as exc:
            self._long_add_status.config(text=f"✗ {exc}", fg=C["red"])
            self._action_log(f"Add LONG failed: {exc}", error=True)

    def _do_close_long(self):
        try:
            ok=messagebox.askyesno(
                "Confirm CLOSE LONG",
                f"Close ENTIRE {self._coin} long position?\n\n"
                f"  Cur price: ${self._live_price:,.4f}\n\n"
                "This closes at market price.\nAre you sure?",
                icon="warning")
            if not ok: return
            self._client.close_long(self._coin)
            self._long_close_status.config(text="✓ Long closed", fg=C["green"])
            self._action_log("Long position closed")
            self._reset_long_state_on_disk(fully_closed=True)
            self._notify_hub(300)
        except Exception as exc:
            self._long_close_status.config(text=f"✗ {exc}", fg=C["red"])
            self._action_log(f"Close LONG failed: {exc}", error=True)

    def _do_close_long_partial(self):
        try:
            pct=float(self._long_partial_pct.get())/100.0
            if not (0.01<=pct<=1.0): raise ValueError("% must be 1–100")
            ok=messagebox.askyesno("Confirm CLOSE LONG PARTIAL",
                f"Close {pct*100:.0f}% of {self._coin} long?\nAre you sure?")
            if not ok: return
            self._client.close_long_partial(self._coin, pct)
            self._long_close_status.config(text=f"✓ Closed {pct*100:.0f}% of long", fg=C["green"])
            self._action_log(f"Closed {pct*100:.0f}% of LONG")
            self._reset_long_state_on_disk(fully_closed=False, close_pct=pct)
            self._notify_hub(300)
        except Exception as exc:
            self._long_close_status.config(text=f"✗ {exc}", fg=C["red"])
            self._action_log(f"Partial close LONG failed: {exc}", error=True)

    def _do_limit_open_long(self):
        try:
            price=float(self._long_limit_price.get())
            usdt =float(self._long_limit_usdt.get())
            if price<=0: raise ValueError("Enter a valid price")
            if usdt<5:   raise ValueError("Minimum $5 USDT")
            order=self._client.place_limit_open_long(self._coin, usdt, price)
            oid=order.get("orderId","?")
            self._long_limit_status.config(text=f"✓ Limit long @ ${price:,.2f}  ID:{oid}", fg=C["green"])
            self._action_log(f"Limit LONG placed @ ${price:,.2f}  #{oid}")
            self._notify_hub(300)
        except Exception as exc:
            self._long_limit_status.config(text=f"✗ {exc}", fg=C["red"])
            self._action_log(f"Limit LONG failed: {exc}", error=True)

    def _reset_long_state_on_disk(self, fully_closed: bool = True, close_pct: float = 1.0):
        """Reset futures_long_state.json and futures_long_portfolio.json."""
        try:
            long_path = BASE_DIR / "hub_data" / "futures_long_state.json"
            long_port = BASE_DIR / "hub_data" / "futures_long_portfolio.json"
            if long_path.exists():
                st = json.loads(long_path.read_text())
                if self._coin in st:
                    if fully_closed:
                        st[self._coin].update({"in_trade":False,"entry_price":0.0,
                            "avg_entry":0.0,"total_margin":0.0,"dca_index":0,
                            "dca_add_times":[],"has_dca":False,"trail_high":0.0})
                    else:
                        st[self._coin]["total_margin"] = (
                            st[self._coin].get("total_margin",0.0) * (1.0-close_pct))
                tmp = long_path.with_suffix(".tmp")
                tmp.write_text(json.dumps(st,indent=2)); tmp.replace(long_path)
            if long_port.exists():
                pt = json.loads(long_port.read_text())
                if fully_closed:
                    pt.setdefault("deployed",{})[self._coin] = 0.0
                else:
                    old=pt.get("deployed",{}).get(self._coin,0.0)
                    pt.setdefault("deployed",{})[self._coin] = old*(1.0-close_pct)
                tmp = long_port.with_suffix(".tmp")
                tmp.write_text(json.dumps(pt,indent=2)); tmp.replace(long_port)
        except Exception as exc:
            self._action_log(f"Long state reset error: {exc}", error=True)
        try:
            usdt=float(self._open_usdt.get())
            lev =int(self._open_lev.get())
            if usdt<5: raise ValueError("Minimum $5 USDT margin")
            ok=messagebox.askyesno(
                "Confirm OPEN SHORT",
                f"Open SHORT {self._coin}?\n\n"
                f"  Margin:    ${usdt:.2f} USDT\n"
                f"  Leverage:  {lev}×\n"
                f"  Notional:  ~${usdt*lev:,.2f} USDT\n\n"
                "This opens a REAL short position.\nAre you sure?",
                icon="warning")
            if not ok: return
            self._client.open_short(self._coin,usdt,lev)
            self._open_status.config(text=f"✓ SHORT opened ${usdt:.2f} {lev}×",fg=C["green"])
            self._action_log(f"SHORT opened ${usdt:.2f} {lev}×")

            # Write new position into futures_state.json immediately
            self._write_open_to_disk(usdt, lev)
            self._notify_hub(600)

        except Exception as exc:
            self._open_status.config(text=f"✗ {exc}",fg=C["red"])
            self._action_log(f"Open SHORT failed: {exc}",error=True)

    def _write_open_to_disk(self, usdt: float, lev: int):
        """Write a new SHORT entry into futures_state.json immediately."""
        try:
            import time as _t
            price = self._live_price or 0.0
            # Try to get actual fill price from Binance
            try:
                pos = self._client.get_position(self._coin)
                if pos: price = pos.get("entry_price", price)
            except Exception: pass

            try:
                with open(FUT_STATE_PATH,"r") as f: st = json.load(f)
            except Exception: st = {}

            st[self._coin] = {
                "in_trade":      True,
                "entry_price":   price,
                "avg_entry":     price,
                "total_margin":  usdt,
                "leverage":      lev,
                "dca_index":     0,
                "dca_add_times": [],
                "has_dca":       False,
                "trail_low":     price,
            }
            tmp = FUT_STATE_PATH.with_suffix(".tmp")
            with open(tmp,"w") as f: json.dump(st, f, indent=2)
            tmp.replace(FUT_STATE_PATH)

            try:
                with open(FUT_PORTFOLIO_PATH,"r") as f: pt = json.load(f)
            except Exception: pt = {"deployed":{}}
            pt.setdefault("deployed",{})[self._coin] = (
                pt["deployed"].get(self._coin, 0.0) + usdt)
            tmp = FUT_PORTFOLIO_PATH.with_suffix(".tmp")
            with open(tmp,"w") as f: json.dump(pt, f, indent=2)
            tmp.replace(FUT_PORTFOLIO_PATH)
        except Exception as exc:
            self._action_log(f"State write (open) error: {exc}", error=True)

    def _do_open_short(self):
        try:
            usdt=float(self._open_usdt.get())
            lev =int(self._open_lev.get())
            if usdt<5: raise ValueError("Minimum $5 USDT margin")
            ok=messagebox.askyesno(
                "Confirm OPEN SHORT",
                f"Open SHORT {self._coin}?\n\n"
                f"  Margin:    ${usdt:.2f} USDT\n"
                f"  Leverage:  {lev}×\n"
                f"  Notional:  ~${usdt*lev:,.2f} USDT\n\n"
                "This opens a REAL short position.\nAre you sure?",
                icon="warning")
            if not ok: return
            self._client.open_short(self._coin,usdt,lev)
            self._open_status.config(text=f"✓ SHORT opened ${usdt:.2f} {lev}×",fg=C["green"])
            self._action_log(f"SHORT opened ${usdt:.2f} {lev}×")
            self._write_open_to_disk(usdt, lev)
            self._notify_hub(600)
        except Exception as exc:
            self._open_status.config(text=f"✗ {exc}",fg=C["red"])
            self._action_log(f"Open SHORT failed: {exc}",error=True)

    def _do_add_short(self):
        try:
            usdt=float(self._add_usdt.get())
            lev=self._leverage or 1
            if usdt<5: raise ValueError("Minimum $5 USDT")
            ok=messagebox.askyesno(
                "Confirm ADD TO SHORT",
                f"Add ${usdt:.2f} USDT to {self._coin} short?\n"
                f"Leverage: {lev}×\n\nAre you sure?")
            if not ok: return
            self._client.add_short(self._coin,usdt,lev)
            self._add_status.config(text=f"✓ Added ${usdt:.2f} to short",fg=C["green"])
            self._action_log(f"Added ${usdt:.2f} to short")

            # Update state on disk immediately
            self._write_dca_to_disk(usdt)
            self._notify_hub(600)

        except Exception as exc:
            self._add_status.config(text=f"✗ {exc}",fg=C["red"])
            self._action_log(f"Add SHORT failed: {exc}",error=True)

    def _write_dca_to_disk(self, added_usdt: float):
        """Scale up margin in futures_state.json after DCA."""
        try:
            try:
                with open(FUT_STATE_PATH,"r") as f: st = json.load(f)
            except Exception: st = {}
            coin_st = st.get(self._coin, {})
            old_margin = coin_st.get("total_margin", 0.0)
            # Recalculate avg_entry from position if possible
            new_entry = coin_st.get("avg_entry", self._avg_entry)
            try:
                pos = self._client.get_position(self._coin)
                if pos: new_entry = pos.get("entry_price", new_entry)
            except Exception: pass
            coin_st.update({
                "total_margin": old_margin + added_usdt,
                "avg_entry":    new_entry,
                "dca_index":    coin_st.get("dca_index", 0) + 1,
                "has_dca":      True,
            })
            st[self._coin] = coin_st
            tmp = FUT_STATE_PATH.with_suffix(".tmp")
            with open(tmp,"w") as f: json.dump(st, f, indent=2)
            tmp.replace(FUT_STATE_PATH)

            try:
                with open(FUT_PORTFOLIO_PATH,"r") as f: pt = json.load(f)
            except Exception: pt = {"deployed":{}}
            pt.setdefault("deployed",{})[self._coin] = (
                pt["deployed"].get(self._coin, 0.0) + added_usdt)
            tmp = FUT_PORTFOLIO_PATH.with_suffix(".tmp")
            with open(tmp,"w") as f: json.dump(pt, f, indent=2)
            tmp.replace(FUT_PORTFOLIO_PATH)
        except Exception as exc:
            self._action_log(f"State write (DCA) error: {exc}", error=True)

    def _do_cover_all(self):
        try:
            ok=messagebox.askyesno(
                "Confirm COVER ALL",
                f"Cover ENTIRE {self._coin} short position?\n\n"
                f"  Avg entry:  ${self._avg_entry:,.4f}\n"
                f"  Cur price:  ${self._live_price:,.4f}\n\n"
                "This closes the position at market price.\nAre you sure?",
                icon="warning")
            if not ok: return

            self._client.close_short(self._coin)
            self._cover_status.config(text="✓ Position covered (closed)",fg=C["green"])
            self._action_log("Position covered (market buy)")

            # Write to disk immediately, then force full UI refresh
            self._reset_state_on_disk(fully_closed=True)
            self._in_short=False; self._avg_entry=0.0; self._total_margin=0.0
            self._dca_index=0; self._cover_pct=0.03
            self._notify_hub(300)

        except Exception as exc:
            self._cover_status.config(text=f"✗ {exc}",fg=C["red"])
            self._action_log(f"Cover failed: {exc}",error=True)

    def _do_cover_partial(self):
        try:
            pct=float(self._partial_pct.get())/100.0
            if not (0.01<=pct<=1.0): raise ValueError("% must be 1–100")
            ok=messagebox.askyesno(
                "Confirm COVER PARTIAL",
                f"Cover {pct*100:.0f}% of {self._coin} short?\nAre you sure?")
            if not ok: return
            self._client.close_short_partial(self._coin,pct)
            self._cover_status.config(text=f"✓ Covered {pct*100:.0f}%",fg=C["green"])
            self._action_log(f"Covered {pct*100:.0f}% of short")

            self._reset_state_on_disk(fully_closed=False, close_pct=pct)
            self._notify_hub(300)

        except Exception as exc:
            self._cover_status.config(text=f"✗ {exc}",fg=C["red"])
            self._action_log(f"Partial cover failed: {exc}",error=True)

    def _reset_state_on_disk(self, fully_closed: bool = True, close_pct: float = 1.0):
        """
        Directly reset futures_state.json and futures_portfolio.json
        after a manual cover so the hub UI updates immediately without
        waiting for the engine's next tick (which takes up to 15s).
        """
        try:
            import json as _json

            # ── futures_state.json ────────────────────────────────────────
            state_path = FUT_STATE_PATH
            try:
                with open(state_path,"r") as f: state = _json.load(f)
            except Exception: state = {}

            if self._coin in state:
                if fully_closed:
                    state[self._coin].update({
                        "in_trade":      False,
                        "entry_price":   0.0,
                        "avg_entry":     0.0,
                        "total_margin":  0.0,
                        "dca_index":     0,
                        "dca_add_times": [],
                        "has_dca":       False,
                        "trail_low":     0.0,
                    })
                else:
                    # Partial close — scale margin down
                    old = state[self._coin].get("total_margin", 0.0)
                    state[self._coin]["total_margin"] = old * (1.0 - close_pct)

            tmp = state_path.with_suffix(".tmp")
            with open(tmp,"w") as f: _json.dump(state, f, indent=2)
            tmp.replace(state_path)

            # ── futures_portfolio.json ────────────────────────────────────
            port_path = FUT_PORTFOLIO_PATH
            try:
                with open(port_path,"r") as f: port = _json.load(f)
            except Exception: port = {"deployed": {}}

            if fully_closed:
                port.setdefault("deployed",{})[self._coin] = 0.0
            else:
                old = port.get("deployed",{}).get(self._coin, 0.0)
                port.setdefault("deployed",{})[self._coin] = old * (1.0 - close_pct)

            tmp = port_path.with_suffix(".tmp")
            with open(tmp,"w") as f: _json.dump(port, f, indent=2)
            tmp.replace(port_path)

            self._action_log(
                f"State reset: {self._coin} {'fully closed' if fully_closed else f'{close_pct*100:.0f}% closed'}")

        except Exception as exc:
            self._action_log(f"State reset error: {exc}", error=True)

    def _do_limit_close(self):
        try:
            price=float(self._limit_price_var.get())
            if price<=0: raise ValueError("Enter a valid price")
            pos=self._client.get_position(self._coin)
            if not pos: raise ValueError("No open position to close")
            qty=pos["position_amt"]
            order=self._client.place_limit_close(self._coin,qty,price)
            oid=order.get("orderId","?")
            self._limit_status.config(text=f"✓ Limit close @ ${price:,.2f}  ID:{oid}",fg=C["cyan"])
            self._action_log(f"Limit close placed @ ${price:,.2f}  #{oid}")
            # Notify hub so activity log shows the order
            self._notify_hub(300)
        except Exception as exc:
            self._limit_status.config(text=f"✗ {exc}",fg=C["red"])
            self._action_log(f"Limit close failed: {exc}",error=True)

    # ── Cleanup ────────────────────────────────────────────────────────────
    def _on_close(self):
        if self._after_id:
            try: self.after_cancel(self._after_id)
            except: pass
        if self._price_after:
            try: self.after_cancel(self._price_after)
            except: pass
        self.destroy()


# ─────────────────────────────────────────────────────────────────────────────
# Process Row
# ─────────────────────────────────────────────────────────────────────────────
class ProcessRow(tk.Frame):
    def __init__(self,parent,name,**kw):
        super().__init__(parent,bg=C["surface"],**kw)
        self._dot=tk.Label(self,text="●",bg=C["surface"],fg=C["muted"],font=F["xs"])
        self._dot.pack(side="left",padx=(8,4))
        tk.Label(self,text=name,bg=C["surface"],fg=C["text2"],font=F["xs"],
                 width=13,anchor="w").pack(side="left")
        self._status=tk.Label(self,text="OFFLINE",bg=C["surface"],fg=C["muted"],font=F["xs"])
        self._status.pack(side="right",padx=(0,6))

    def set(self,status,color):
        self._dot.config(fg=color)
        self._status.config(text=status,fg=color)

# ─────────────────────────────────────────────────────────────────────────────
# Futures Trade Window
# ─────────────────────────────────────────────────────────────────────────────
class FuturesTradeWindow(tk.Toplevel):
    """
    Futures-specific trade window.
    Tabs: OPEN SHORTS | TRADE HISTORY | SUMMARY | PORTFOLIO CALC
    Uses futures_history.jsonl and futures_state.json exclusively.
    """
    def __init__(self,parent,hub):
        super().__init__(parent)
        self._hub=hub; self._after_id=None
        self.title("Futures Positions — PowerTrader")
        self.configure(bg=C["bg"])
        self.geometry("1300x660")
        self.minsize(900,500)
        self.protocol("WM_DELETE_WINDOW",self._on_close)
        self._active_tab=tk.StringVar(value="OPEN")
        self._build()
        self._refresh()

    def _build(self):
        # Header
        hdr=tk.Frame(self,bg=C["chrome"],height=40)
        hdr.pack(fill="x"); hdr.pack_propagate(False)
        tk.Frame(hdr,bg=C["red"],width=4).pack(side="left",fill="y")
        tk.Label(hdr,text="  FUTURES ENGINE  //  SHORT POSITIONS",
                 bg=C["chrome"],fg=C["red"],font=("Courier New",8,"bold")).pack(side="left",padx=6)
        self._last_lbl=tk.Label(hdr,text="",bg=C["chrome"],fg=C["muted"],font=F["xs"])
        self._last_lbl.pack(side="right",padx=12)
        NeonButton(hdr,"REFRESH",C["orange"],command=self._refresh,btn_w=90,btn_h=26).pack(side="right",padx=6,pady=6)
        _hairline(self,C["border2"]).pack(fill="x")

        # KPI strip
        kpi=tk.Frame(self,bg=C["surface"]); kpi.pack(fill="x")
        self._kpi_open   =self._kpi(kpi,"OPEN SHORTS","0",C["red"])
        self._kpi_wr     =self._kpi(kpi,"WIN RATE","—",C["green"])
        self._kpi_pnl    =self._kpi(kpi,"TOTAL P&L","—",C["orange"])
        self._kpi_unreal =self._kpi(kpi,"UNREALISED","—",C["yellow"])
        self._kpi_best   =self._kpi(kpi,"BEST TRADE","—",C["green"])
        self._kpi_worst  =self._kpi(kpi,"WORST TRADE","—",C["red"])
        _hairline(self,C["border2"]).pack(fill="x")

        # Tab bar
        tab_bar=tk.Frame(self,bg=C["bg"]); tab_bar.pack(fill="x")
        self._tab_btns={}
        for key,label,color in [
            ("OPEN",  "OPEN SHORTS",    C["red"]),
            ("HIST",  "TRADE HISTORY",  C["orange"]),
            ("SUM",   "SUMMARY",        C["purple"]),
            ("CALC",  "PORTFOLIO CALC", C["yellow"]),
        ]:
            b=NeonButton(tab_bar,label,color if key=="OPEN" else C["muted"],
                         command=lambda k=key,c=color: self._switch(k,c),
                         btn_w=150,btn_h=28)
            b.pack(side="left",padx=(0,2),pady=4)
            self._tab_btns[key]=(b,color)
        _hairline(self,C["border"]).pack(fill="x")

        # Content
        self._content=tk.Frame(self,bg=C["bg"]); self._content.pack(fill="both",expand=True)

        # Status bar
        sb=tk.Frame(self,bg=C["chrome"],height=22); sb.pack(fill="x",side="bottom")
        self._status=tk.Label(sb,text="",bg=C["chrome"],fg=C["muted"],font=F["xs"])
        self._status.pack(side="left",padx=10)
        self._switch("OPEN",C["red"])

    def _kpi(self,parent,label,value,color):
        f=tk.Frame(parent,bg=C["surface"])
        f.pack(side="left",fill="x",expand=True,padx=(0,1))
        tk.Label(f,text=label,bg=C["surface"],fg=C["muted"],font=F["xs"]).pack(anchor="w",padx=8,pady=(4,0))
        v=tk.Label(f,text=value,bg=C["surface"],fg=color,font=("Courier New",8,"bold"))
        v.pack(anchor="w",padx=8,pady=(0,4))
        return v

    def _switch(self,key,color=None):
        self._active_tab.set(key)
        for k,(b,c) in self._tab_btns.items():
            b._color=c if k==key else C["muted"]; b._draw()
        for w in self._content.winfo_children(): w.destroy()
        {"OPEN":self._tab_open,"HIST":self._tab_history,
         "SUM":self._tab_summary,"CALC":self._tab_calc}[key]()

    def _read_history(self):
        records=[]
        try:
            if FUT_HISTORY_PATH.exists():
                with open(FUT_HISTORY_PATH,"r",encoding="utf-8") as f:
                    for line in f:
                        line=line.strip()
                        if line:
                            try: records.append(json.loads(line))
                            except: pass
        except: pass
        return records

    def _read_state(self):
        try:
            with open(FUT_STATE_PATH,"r") as f: return json.load(f)
        except: return {}

    def _scrollable(self,parent):
        outer=tk.Frame(parent,bg=C["bg"]); outer.pack(fill="both",expand=True)
        canvas=tk.Canvas(outer,bg=C["bg"],highlightthickness=0)
        sb=DarkScrollbar(outer,command=canvas.yview)
        canvas.configure(yscrollcommand=sb.set)
        sb.pack(side="right",fill="y"); canvas.pack(side="left",fill="both",expand=True)
        inner=tk.Frame(canvas,bg=C["bg"])
        win=canvas.create_window((0,0),window=inner,anchor="nw")
        inner.bind("<Configure>",lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>",lambda e: canvas.itemconfig(win,width=e.width))
        inner.bind("<MouseWheel>",lambda e: canvas.yview_scroll(int(-1*(e.delta/120)),"units"))
        canvas.bind("<MouseWheel>",lambda e: canvas.yview_scroll(int(-1*(e.delta/120)),"units"))
        return inner

    # ── OPEN SHORTS tab ───────────────────────────────────────────────────
    def _tab_open(self):
        state=self._read_state()
        active={c:v for c,v in state.items() if v.get("in_trade")}
        inner=self._scrollable(self._content)

        count=len(active)
        tk.Label(inner,text=f"  {count} OPEN SHORT{'S' if count!=1 else ''}",
                 bg=C["bg"],fg=C["red"] if count else C["muted"],font=F["hdr"]).pack(anchor="w",padx=6,pady=(10,4))

        if not active:
            tk.Label(inner,text="  No open short positions — engine is waiting for entry signal.",
                     bg=C["bg"],fg=C["muted"],font=F["sm"]).pack(anchor="w",padx=14,pady=6)
            return

        COL_DEFS=[
            ("COIN",8),("ENTRY PRICE",14),("AVG ENTRY",14),("CUR PRICE",14),
            ("vs ENTRY",11),("P&L",12),("DCA LVL",10),("COVER PRICE",14),
            ("MARGIN",10),("LEV",5),
        ]
        hdr=tk.Frame(inner,bg=C["surface2"]); hdr.pack(fill="x",padx=6,pady=(0,1))
        for col,cw in COL_DEFS:
            tk.Label(hdr,text=col,bg=C["surface2"],fg=C["label"],
                     font=("Courier New",8,"bold"),width=cw,anchor="w").pack(side="left",padx=3,pady=3)

        for i,(coin,ts) in enumerate(active.items()):
            color=COIN_COLORS[i%len(COIN_COLORS)]
            entry=ts.get("entry_price",0.0)
            avg  =ts.get("avg_entry",  ts.get("avg_cost",0.0))
            dca_i=ts.get("dca_index",  0)
            margin=ts.get("total_margin",ts.get("total_usdt_spent",0.0))
            lev  =ts.get("leverage",   1)
            cur  =0.0
            try:
                if self._hub._client:
                    cur=self._hub._client.get_mark_price(coin)
            except: pass

            pnl_e=((entry-cur)/entry*100) if entry>0 and cur>0 else 0.0
            pnl_a=((avg-cur)/avg*100)     if avg>0  and cur>0 else 0.0

            # Cover target
            cover_targets=[0.03,0.04,0.05,0.06,0.07,0.08,0.09,0.10]
            ct=cover_targets[min(dca_i,len(cover_targets)-1)]
            cover_price=avg*(1-ct) if avg>0 else 0.0

            dca_bar="".join(["█" if d<dca_i else "░" for d in range(7)])
            bg2=C["surface"] if i%2==0 else C["surface2"]
            row=tk.Frame(inner,bg=bg2); row.pack(fill="x",padx=6)
            tk.Frame(row,bg=color,width=3).pack(side="left",fill="y")

            pnl_col=C["green"] if pnl_a>=0 else C["red"]
            for val,cw,col in [
                (coin,                              8,  color),
                (f"${entry:,.2f}",                 14, C["text"]),
                (f"${avg:,.2f}",                   14, C["text"]),
                (f"${cur:,.2f}" if cur else "—",   14, C["text"]),
                (f"{pnl_e:+.2f}%",                 11, C["green"] if pnl_e>=0 else C["red"]),
                (f"{pnl_a:+.2f}%",                 12, pnl_col),
                (f"#{dca_i}  {dca_bar}",            10, C["yellow"]),
                (f"${cover_price:,.2f} ({ct*100:.0f}%)", 14, C["cyan"]),
                (f"${margin:,.2f}",                 10, C["muted"]),
                (f"{lev}×",                          5, C["orange"]),
            ]:
                tk.Label(row,text=val,bg=bg2,fg=col,font=("Courier New",8),
                         width=cw,anchor="w").pack(side="left",padx=3,pady=4)

        total_margin=sum(v.get("total_margin",v.get("total_usdt_spent",0)) for v in active.values())
        _hairline(inner,C["border2"]).pack(fill="x",padx=6,pady=(8,2))
        tk.Label(inner,text=f"  Total margin deployed: ${total_margin:,.2f} USDT",
                 bg=C["bg"],fg=C["orange"],font=F["xs"]).pack(anchor="w",padx=6,pady=4)

    # ── TRADE HISTORY tab ─────────────────────────────────────────────────
    def _tab_history(self):
        all_records=list(reversed(self._read_history()))
        import datetime as _dt

        months_set=set(); coins_set=set()
        for r in all_records:
            ts=r.get("ts",0)
            if ts: months_set.add(_dt.datetime.fromtimestamp(ts).strftime("%Y-%m"))
            if r.get("coin"): coins_set.add(r["coin"])

        filter_month=tk.StringVar(value="ALL")
        filter_coin=tk.StringVar(value="ALL")
        filter_type=tk.StringVar(value="ALL")

        outer=tk.Frame(self._content,bg=C["bg"]); outer.pack(fill="both",expand=True)

        # Filter bar
        fbar=tk.Frame(outer,bg=C["chrome"]); fbar.pack(fill="x")
        tk.Frame(fbar,bg=C["orange"],width=4).pack(side="left",fill="y")

        def _dd(p,var,opts,label,w=110):
            f=tk.Frame(p,bg=C["chrome"]); f.pack(side="left",padx=(8,0),pady=6)
            tk.Label(f,text=label,bg=C["chrome"],fg=C["muted"],font=("Courier New",7)).pack(anchor="w")
            mn=tk.OptionMenu(f,var,*opts)
            mn.config(bg=C["surface2"],fg=C["text"],font=("Courier New",9),
                      relief="flat",activebackground=C["surface2"],highlightthickness=0,width=w//9)
            mn["menu"].config(bg=C["surface2"],fg=C["text"],font=("Courier New",9))
            mn.pack(anchor="w")

        month_opts=["ALL"]+[_dt.datetime(int(m[:4]),int(m[5:]),1).strftime("%b %Y")
                            for m in sorted(months_set,reverse=True)]
        _dd(fbar,filter_month,month_opts,"MONTH")
        _dd(fbar,filter_coin,["ALL"]+sorted(coins_set),"COIN",80)
        _dd(fbar,filter_type,["ALL","ENTRY","DCA","COVER","SHORT"],"TYPE",100)

        sum_f=tk.Frame(fbar,bg=C["chrome"]); sum_f.pack(side="right",padx=16,pady=6)
        sum_lbl=tk.Label(sum_f,text="",bg=C["chrome"],fg=C["muted"],font=("Courier New",7)); sum_lbl.pack(anchor="e")
        sum_pnl=tk.Label(sum_f,text="",bg=C["chrome"],fg=C["orange"],font=("Courier New",11,"bold")); sum_pnl.pack(anchor="e")

        tk.Frame(outer,bg=C["border2"],height=1).pack(fill="x")

        tbl_outer=tk.Frame(outer,bg=C["bg"]); tbl_outer.pack(fill="both",expand=True)
        canvas=tk.Canvas(tbl_outer,bg=C["bg"],highlightthickness=0)
        vsb=DarkScrollbar(tbl_outer,command=canvas.yview)
        canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right",fill="y"); canvas.pack(side="left",fill="both",expand=True)
        table_inner=tk.Frame(canvas,bg=C["bg"])
        cwin=canvas.create_window((0,0),window=table_inner,anchor="nw")
        table_inner.bind("<Configure>",lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>",lambda e: canvas.itemconfig(cwin,width=e.width))

        cols=["DATE/TIME","COIN","TYPE","PRICE","MARGIN/USDT","P&L","PROFIT","DCA","LEV"]
        widths=[120,48,120,110,100,85,90,48,40]

        def _apply(recs):
            sel_month=filter_month.get()
            sel_coin=filter_coin.get()
            sel_type=filter_type.get()
            out=[]
            for r in recs:
                ts=r.get("ts",0)
                d=_dt.datetime.fromtimestamp(ts) if ts else None
                if sel_month!="ALL" and d and d.strftime("%b %Y")!=sel_month: continue
                if sel_coin!="ALL" and r.get("coin","")!=sel_coin: continue
                action=r.get("action",""); tag=r.get("tag","")
                if sel_type=="ENTRY" and not (action=="SHORT" and tag=="ENTRY"): continue
                if sel_type=="DCA"   and not (action=="SHORT" and tag=="DCA"):   continue
                if sel_type=="COVER" and action!="COVER":                        continue
                if sel_type=="SHORT" and action!="SHORT":                        continue
                out.append(r)
            return out

        def _rebuild():
            for w in table_inner.winfo_children(): w.destroy()
            filtered=_apply(all_records)
            covers=[r for r in filtered if r.get("action")=="COVER"]
            tot_prof=sum(r.get("profit_usdt",0) for r in covers)
            wins=sum(1 for r in covers if r.get("pnl_pct",0)>=0)
            wr=wins/max(len(covers),1)*100

            sum_lbl.config(text=f"{len(filtered)} events · {len(covers)} covers · WR {wr:.0f}%")
            pc=C["green"] if tot_prof>=0 else C["red"]
            sum_pnl.config(text=f"${tot_prof:+.4f} USDT",fg=pc)

            if not filtered:
                tk.Label(table_inner,text="  No records match filters.",
                         bg=C["bg"],fg=C["muted"],font=F["sm"]).pack(anchor="w",padx=14,pady=20)
                return

            hdr_row=tk.Frame(table_inner,bg=C["surface2"]); hdr_row.pack(fill="x",pady=(4,0))
            for col,w in zip(cols,widths):
                cell=tk.Frame(hdr_row,bg=C["surface2"],width=w,height=22)
                cell.pack(side="left",padx=1); cell.pack_propagate(False)
                tk.Label(cell,text=col,bg=C["surface2"],fg=C["label"],
                         font=("Courier New",8,"bold"),anchor="w").pack(fill="both",expand=True,padx=3)

            cur_month=None
            for i,rec in enumerate(filtered):
                ts=rec.get("ts",0)
                d=_dt.datetime.fromtimestamp(ts) if ts else None
                mo=d.strftime("%B %Y") if d else ""
                if mo!=cur_month:
                    cur_month=mo
                    sep=tk.Frame(table_inner,bg=C["chrome"]); sep.pack(fill="x",pady=(6,0))
                    tk.Frame(sep,bg=C["orange"],width=3).pack(side="left",fill="y")
                    mo_recs=[r for r in filtered
                             if r.get("action")=="COVER" and
                             (_dt.datetime.fromtimestamp(r.get("ts",1)).strftime("%B %Y")==mo)]
                    mo_prof=sum(r.get("profit_usdt",0) for r in mo_recs)
                    mo_pc=C["green"] if mo_prof>=0 else C["red"]
                    mf=tk.Frame(sep,bg=C["chrome"]); mf.pack(side="left",padx=8,pady=4)
                    tk.Label(mf,text=mo,bg=C["chrome"],fg=C["orange"],
                             font=("Courier New",9,"bold")).pack(side="left")
                    if mo_recs:
                        tk.Label(mf,text=f"   {len(mo_recs)} covers  P&L: ${mo_prof:+.4f}",
                                 bg=C["chrome"],fg=mo_pc,font=("Courier New",9,"bold")).pack(side="left")

                action=rec.get("action","?")
                tag=rec.get("tag","?")
                pnl=rec.get("pnl_pct",0.0)
                profit=rec.get("profit_usdt",0.0)
                ts_str=time.strftime("%m-%d  %H:%M:%S",time.localtime(ts))

                if action=="SHORT" and tag=="ENTRY":
                    type_str="▼ SHORT ENTRY"; color=C["orange"]
                elif action=="SHORT" and tag=="DCA":
                    type_str="▼ SHORT DCA"; color=C["yellow"]
                elif action=="COVER":
                    type_str="✓ COVER"; color=C["green"] if pnl>=0 else C["red"]
                else:
                    type_str=f"{action} {tag}"; color=C["text"]

                price=rec.get("price",rec.get("avg_entry",0))
                margin=rec.get("usdt",rec.get("total_margin",0))
                lev=rec.get("leverage",1)
                vals=[ts_str,rec.get("coin","?"),type_str,
                      f"${price:,.2f}",f"${margin:,.2f}",
                      f"{pnl:+.2f}%" if action=="COVER" else "—",
                      f"${profit:+.2f}" if action=="COVER" else "—",
                      f"#{rec.get('dca_index',0)}",f"{lev}×"]
                bg2=C["surface"] if i%2==0 else C["bg"]
                row=tk.Frame(table_inner,bg=bg2); row.pack(fill="x")
                lbl_refs=[]
                for val,w in zip(vals,widths):
                    cell=tk.Frame(row,bg=bg2,width=w,height=20)
                    cell.pack(side="left",padx=1); cell.pack_propagate(False)
                    lbl=tk.Label(cell,text=val,bg=bg2,fg=color,
                                 font=("Courier New",8),anchor="w")
                    lbl.pack(fill="both",expand=True,padx=3)
                    lbl_refs.append(lbl)
                if action=="COVER":
                    lbl_refs[5].config(fg=C["green"] if pnl>=0 else C["red"])
                    lbl_refs[6].config(fg=C["green"] if profit>=0 else C["red"])

            if covers:
                foot=tk.Frame(table_inner,bg=C["chrome"]); foot.pack(fill="x",pady=(6,0))
                tk.Frame(foot,bg=C["orange"],width=3).pack(side="left",fill="y")
                fp=C["green"] if tot_prof>=0 else C["red"]
                tk.Label(foot,text=f"  {len(covers)} covers  WR {wr:.0f}%  NET: ${tot_prof:+.4f} USDT",
                         bg=C["chrome"],fg=fp,font=("Courier New",11,"bold")).pack(side="right",padx=16,pady=5)

        for v in (filter_month,filter_coin,filter_type):
            v.trace_add("write",lambda *a: _rebuild())
        _rebuild()

    # ── SUMMARY tab ───────────────────────────────────────────────────────
    def _tab_summary(self):
        records=self._read_history()
        state=self._read_state()
        inner=self._scrollable(self._content)

        stats={}; total_profit=0.0
        for rec in records:
            coin=rec.get("coin","?")
            if coin not in stats:
                stats[coin]={"entries":0,"dcas":0,"covers":0,
                             "wins":0,"losses":0,"total_pnl":0.0,
                             "total_profit":0.0,"best":None,"worst":None}
            s=stats[coin]
            action=rec.get("action",""); tag=rec.get("tag","")
            if action=="SHORT":
                if tag=="ENTRY": s["entries"]+=1
                else: s["dcas"]+=1
            elif action=="COVER":
                s["covers"]+=1
                pnl=rec.get("pnl_pct",0.0); profit=rec.get("profit_usdt",0.0)
                s["total_pnl"]+=pnl; s["total_profit"]+=profit; total_profit+=profit
                if pnl>=0: s["wins"]+=1
                else: s["losses"]+=1
                if s["best"] is None or pnl>s["best"]: s["best"]=pnl
                if s["worst"] is None or pnl<s["worst"]: s["worst"]=pnl

        total_covers=sum(s["covers"] for s in stats.values())
        total_wins=sum(s["wins"] for s in stats.values())
        wr=(total_wins/total_covers*100) if total_covers else 0.0
        open_count=sum(1 for v in state.values() if v.get("in_trade"))

        open_pnl=0.0
        if self._hub._client:
            for coin,ts in state.items():
                if ts.get("in_trade"):
                    try:
                        cur=self._hub._client.get_mark_price(coin)
                        avg=ts.get("avg_entry",ts.get("entry_price",0))
                        margin=ts.get("total_margin",0)
                        lev=ts.get("leverage",1)
                        if avg>0 and cur>0:
                            open_pnl+=(avg-cur)/avg*margin*lev
                    except: pass

        tk.Label(inner,text="  FUTURES PERFORMANCE SUMMARY",
                 bg=C["bg"],fg=C["orange"],font=F["hdr"]).pack(anchor="w",padx=6,pady=(10,6))

        kf=tk.Frame(inner,bg=C["bg"]); kf.pack(fill="x",padx=6,pady=(0,10))
        def _kcard(p,label,value,sub,color):
            card=tk.Frame(p,bg=C["surface"],padx=14,pady=8)
            card.pack(side="left",fill="x",expand=True,padx=(0,4))
            tk.Label(card,text=label,bg=C["surface"],fg=C["muted"],font=F["xs"]).pack(anchor="w")
            tk.Label(card,text=value,bg=C["surface"],fg=color,
                     font=("Courier New",8,"bold")).pack(anchor="w",pady=(2,0))
            if sub: tk.Label(card,text=sub,bg=C["surface"],fg=C["muted"],font=("Courier New",8)).pack(anchor="w")

        p_col=C["green"] if total_profit>=0 else C["red"]
        o_col=C["green"] if open_pnl>=0    else C["red"]
        w_col=C["green"] if wr>=50         else C["red"]
        _kcard(kf,"CLOSED TRADES",str(total_covers),f"{total_wins} wins / {total_covers-total_wins} losses",C["orange"])
        _kcard(kf,"WIN RATE",f"{wr:.1f}%",f"{total_wins}/{total_covers}",w_col)
        _kcard(kf,"REALISED P&L",f"${total_profit:+.4f}","USDT net closed",p_col)
        _kcard(kf,"UNREALISED P&L",f"${open_pnl:+.4f}",f"{open_count} open short{'s' if open_count!=1 else ''}",o_col)

        if not stats:
            tk.Label(inner,text="  No completed trades yet.",
                     bg=C["bg"],fg=C["muted"],font=F["sm"]).pack(anchor="w",padx=14,pady=10)
            return

        _hairline(inner,C["border2"]).pack(fill="x",padx=6,pady=(4,6))
        tk.Label(inner,text="  PER-COIN BREAKDOWN",bg=C["bg"],fg=C["label"],font=F["xs"]).pack(anchor="w",padx=6)

        hdr=tk.Frame(inner,bg=C["surface2"]); hdr.pack(fill="x",padx=6,pady=(4,0))
        for t,w in [("COIN",6),("COVERS",10),("WIN %",8),("AVG P&L",10),
                    ("REALISED",12),("BEST",10),("WORST",10),("DCA EVENTS",12)]:
            tk.Label(hdr,text=t,bg=C["surface2"],fg=C["label"],font=("Courier New",8,"bold"),
                     width=w,anchor="w").pack(side="left",padx=3,pady=3)

        for i,(coin,s) in enumerate(stats.items()):
            color=COIN_COLORS[i%len(COIN_COLORS)]
            wr_c=(s["wins"]/s["covers"]*100) if s["covers"] else 0.0
            avg_pnl=(s["total_pnl"]/s["covers"]) if s["covers"] else 0.0
            bg2=C["surface"] if i%2==0 else C["surface2"]
            row=tk.Frame(inner,bg=bg2); row.pack(fill="x",padx=6)
            for val,w,col in [
                (coin,6,color),(f"{s['covers']} trades",10,C["text"]),
                (f"{wr_c:.1f}%",8,C["green"] if wr_c>=50 else C["red"]),
                (f"{avg_pnl:+.2f}%",10,C["text"]),
                (f"${s['total_profit']:+.4f}",12,C["green"] if s["total_profit"]>=0 else C["red"]),
                (f"{s['best']:+.2f}%"  if s["best"]  is not None else "—",10,C["green"]),
                (f"{s['worst']:+.2f}%" if s["worst"] is not None else "—",10,C["red"]),
                (f"{s['dcas']} DCA{'s' if s['dcas']!=1 else ''}",12,C["yellow"]),
            ]:
                tk.Label(row,text=val,bg=bg2,fg=col,font=("Courier New",8),
                         width=w,anchor="w").pack(side="left",padx=3,pady=3)

    # ── PORTFOLIO CALC tab ────────────────────────────────────────────────
    def _tab_calc(self):
        """Futures-specific portfolio calculator (uses futures_portfolio_calc.json)."""
        def _load():
            try:
                if FUT_PCALC_PATH.exists():
                    with open(FUT_PCALC_PATH) as f: return json.load(f)
            except: pass
            return {"investors":[{"name":"Me","capital":1000.0,"joined_ts":0.0}],
                    "trades":[],"withdrawals":[]}

        def _save(d):
            try:
                with open(FUT_PCALC_PATH,"w") as f: json.dump(d,f,indent=2)
            except: pass

        data=_load()
        records=self._read_history()
        covers=[r for r in records if r.get("action")=="COVER"]
        bot_prof=sum(r.get("profit_usdt",0) for r in covers)
        bot_n=len(covers)

        outer=tk.Frame(self._content,bg=C["bg"]); outer.pack(fill="both",expand=True)
        canvas=tk.Canvas(outer,bg=C["bg"],highlightthickness=0)
        vsb=DarkScrollbar(outer,command=canvas.yview)
        canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right",fill="y"); canvas.pack(side="left",fill="both",expand=True)
        inner=tk.Frame(canvas,bg=C["bg"])
        cwin=canvas.create_window((0,0),window=inner,anchor="nw")
        inner.bind("<Configure>",lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>",lambda e: canvas.itemconfig(cwin,width=e.width))

        IC=[C["orange"],C["red"],C["yellow"],C["purple"],C["cyan"]]
        MF=("Courier New",9); BF=("Courier New",9,"bold"); HF=("Courier New",8)

        # Header
        hb=tk.Frame(inner,bg=C["chrome"]); hb.pack(fill="x")
        tk.Frame(hb,bg=C["red"],width=4).pack(side="left",fill="y")
        lc=tk.Frame(hb,bg=C["chrome"]); lc.pack(side="left",padx=12,pady=8)
        tk.Label(lc,text="FUTURES PORTFOLIO CALCULATOR",bg=C["chrome"],fg=C["red"],
                 font=("Courier New",12,"bold")).pack(anchor="w")
        tk.Label(lc,text="Profit split by capital & join date (futures trades only)",
                 bg=C["chrome"],fg=C["muted"],font=HF).pack(anchor="w")
        rc=tk.Frame(hb,bg=C["chrome"]); rc.pack(side="right",padx=12,pady=8)
        for lbl,val,col in [
            ("FUTURES P&L",f"${bot_prof:+.4f}",C["green"] if bot_prof>=0 else C["red"]),
            ("COVERS",str(bot_n),C["orange"]),
        ]:
            f=tk.Frame(rc,bg=C["chrome"]); f.pack(side="left",padx=10)
            tk.Label(f,text=lbl,bg=C["chrome"],fg=C["muted"],font=("Courier New",7)).pack(anchor="w")
            tk.Label(f,text=val,bg=C["chrome"],fg=col,font=("Courier New",11,"bold")).pack(anchor="w")

        # Investors
        tk.Frame(inner,bg=C["border2"],height=1).pack(fill="x",padx=12,pady=(12,4))
        tk.Label(inner,text="INVESTORS",bg=C["bg"],fg=C["orange"],
                 font=BF).pack(anchor="w",padx=12)

        inv_frame=tk.Frame(inner,bg=C["bg"]); inv_frame.pack(fill="x",padx=12)
        investor_rows=[]
        save_lbl=tk.Label(inner,text="",bg=C["bg"],fg=C["green"],font=HF)
        results_frame=tk.Frame(inner,bg=C["bg"]); results_frame.pack(fill="x",padx=12,pady=8)

        def _render_investors():
            for w in inv_frame.winfo_children(): w.destroy()
            investor_rows.clear()
            investors=data["investors"]
            total_cap=sum(max(i.get("capital",0),0) for i in investors) or 1.0
            hdr=tk.Frame(inv_frame,bg=C["surface2"]); hdr.pack(fill="x")
            for t,w in [("#",3),("NAME",20),("CAPITAL $",14),("JOINED",20),("SHARE",8),(" ",4)]:
                tk.Label(hdr,text=t,bg=C["surface2"],fg=C["label"],font=("Courier New",8,"bold"),
                         width=w,anchor="w").pack(side="left",padx=4,pady=3)

            for idx,inv in enumerate(investors):
                inv_col=IC[idx%len(IC)]
                bg2=C["surface"] if idx%2==0 else C["surface2"]
                row=tk.Frame(inv_frame,bg=bg2); row.pack(fill="x",pady=1)
                tk.Frame(row,bg=inv_col,width=3).pack(side="left",fill="y")
                nv=tk.StringVar(value=inv.get("name",f"Inv {idx+1}"))
                cv=tk.StringVar(value=str(inv.get("capital",1000.0)))
                import datetime as _dt
                jv=tk.StringVar(value=_dt.datetime.fromtimestamp(inv.get("joined_ts",0) or time.time()).strftime("%Y-%m-%d"))
                investor_rows.append((nv,cv,jv))
                share=inv.get("capital",0)/total_cap*100
                tk.Label(row,text=str(idx+1),bg=bg2,fg=C["muted"],font=MF,width=3,anchor="w").pack(side="left",padx=4,pady=3)
                tk.Entry(row,textvariable=nv,bg=C["surface2"],fg=inv_col,font=BF,
                         relief="flat",width=20,insertbackground=C["cyan"]).pack(side="left",padx=4,pady=3)
                tk.Entry(row,textvariable=cv,bg=C["surface2"],fg=C["text"],font=MF,
                         relief="flat",width=14,insertbackground=C["cyan"]).pack(side="left",padx=4,pady=3)
                tk.Entry(row,textvariable=jv,bg=C["surface2"],fg=C["text"],font=MF,
                         relief="flat",width=20,insertbackground=C["cyan"]).pack(side="left",padx=4,pady=3)
                tk.Label(row,text=f"{share:.1f}%",bg=bg2,fg=inv_col,font=BF,width=8,anchor="w").pack(side="left",padx=4)
                def _del(i=idx):
                    if len(data["investors"])>1:
                        data["investors"].pop(i); _save(data); _recalc()
                NeonButton(row,"✕",C["red"],command=_del,btn_w=26,btn_h=20).pack(side="left",padx=4,pady=3)

        def _add_investor():
            data["investors"].append({"name":f"Investor {len(data['investors'])+1}","capital":1000.0,"joined_ts":time.time()})
            _save(data); _recalc()

        def _save_investors():
            import datetime as _dt
            for idx,(nv,cv,jv) in enumerate(investor_rows):
                try:
                    data["investors"][idx]["name"]=nv.get().strip() or f"Investor {idx+1}"
                    data["investors"][idx]["capital"]=float(cv.get())
                    try:
                        dt=_dt.datetime.strptime(jv.get().strip(),"%Y-%m-%d")
                        data["investors"][idx]["joined_ts"]=dt.timestamp()
                    except: pass
                except: pass
            _save(data); _recalc()
            save_lbl.config(text="✓ Saved",fg=C["green"])
            inner.after(2000,lambda: save_lbl.config(text=""))

        _render_investors()
        ab=tk.Frame(inner,bg=C["bg"]); ab.pack(anchor="w",padx=12,pady=(4,0))
        NeonButton(ab,"+ ADD INVESTOR",C["orange"],command=_add_investor,btn_w=130,btn_h=24).pack(side="left",padx=(0,6))
        NeonButton(ab,"SAVE",C["green"],command=_save_investors,btn_w=60,btn_h=24).pack(side="left")
        save_lbl.pack(in_=ab,side="left",padx=8)

        # Import trades
        tk.Frame(inner,bg=C["border2"],height=1).pack(fill="x",padx=12,pady=(12,4))
        tb=tk.Frame(inner,bg=C["surface"]); tb.pack(fill="x",padx=12,pady=4)
        imp_lbl=tk.Label(tb,text="",bg=C["surface"],fg=C["muted"],font=HF)

        def _auto_import():
            existing={t.get("ts") for t in data.get("trades",[])}
            added=0
            for rec in covers:
                ts=rec.get("ts",0)
                if ts not in existing:
                    active=[i.get("name") for i in data["investors"] if i.get("joined_ts",0)<=ts]
                    data.setdefault("trades",[]).append({"ts":ts,
                        "label":f"{rec.get('coin','BTC')} COVER",
                        "profit":rec.get("profit_usdt",0.0),"active_investors":active})
                    existing.add(ts); added+=1
            if added: _save(data); _recalc(); imp_lbl.config(text=f"✓ {added} trade(s) imported",fg=C["green"])
            else: imp_lbl.config(text="Already up to date",fg=C["muted"])

        il=tk.Frame(tb,bg=C["surface"]); il.pack(side="left",padx=12,pady=8)
        tk.Label(il,text="FROM FUTURES BOT",bg=C["surface"],fg=C["muted"],font=("Courier New",7)).pack(anchor="w")
        NeonButton(il,"IMPORT COVERS",C["orange"],command=_auto_import,btn_w=130,btn_h=26).pack(anchor="w",pady=(4,0))
        imp_lbl.pack(in_=il,anchor="w")

        def _recalc():
            for w in results_frame.winfo_children(): w.destroy()
            _render_investors()
            investors=data.get("investors",[])
            trades=data.get("trades",[])
            total_cap=sum(max(i.get("capital",0),0) for i in investors) or 1.0
            total_prof=sum(t.get("profit",0) for t in trades)
            inv_gross={i.get("name","?"): 0.0 for i in investors}
            for trade in trades:
                p=trade.get("profit",0.0); ts=trade.get("ts",0)
                act=[i for i in investors if i.get("joined_ts",0)<=ts]
                if not act: continue
                ac=sum(max(i.get("capital",0),0) for i in act) or 1.0
                for i in act:
                    n=i.get("name","?")
                    inv_gross[n]=inv_gross.get(n,0.0)+p*(i.get("capital",0)/ac)
            inv_data=[]
            for idx,inv in enumerate(investors):
                name=inv.get("name","?")
                cap=inv.get("capital",0.0)
                gross=inv_gross.get(name,0.0)
                net=gross
                inv_data.append({"name":name,"capital":cap,"gross":gross,"net":net,
                                  "bal":cap+net,"col":IC[idx%len(IC)]})

            tk.Frame(results_frame,bg=C["border2"],height=1).pack(fill="x",pady=(0,8))
            tk.Label(results_frame,text="INVESTOR BREAKDOWN",bg=C["bg"],fg=C["orange"],
                     font=("Courier New",9,"bold")).pack(anchor="w",pady=(0,8))

            cards=tk.Frame(results_frame,bg=C["bg"]); cards.pack(fill="x",pady=(0,10))
            for inv in inv_data:
                col=inv["col"]
                card=tk.Frame(cards,bg=C["surface"]); card.pack(side="left",fill="x",expand=True,padx=(0,6),ipadx=10,ipady=8)
                tk.Frame(card,bg=col,height=3).pack(fill="x")
                tk.Label(card,text=inv["name"],bg=C["surface"],fg=col,font=BF).pack(anchor="w",padx=10,pady=(8,0))
                tk.Frame(card,bg=C["border"],height=1).pack(fill="x",padx=10)
                for lbl,val,vc in [
                    ("Capital",f"${inv['capital']:,.2f}",C["text"]),
                    ("Futures P&L",f"${inv['gross']:+.4f}",C["green"] if inv["gross"]>=0 else C["red"]),
                    ("Total Balance",f"${inv['bal']:,.4f}",col),
                ]:
                    r=tk.Frame(card,bg=C["surface"]); r.pack(fill="x",padx=10,pady=1)
                    tk.Label(r,text=lbl,bg=C["surface"],fg=C["muted"],font=HF,width=14,anchor="w").pack(side="left")
                    tk.Label(r,text=val,bg=C["surface"],fg=vc,font=("Courier New",10,"bold"),anchor="w").pack(side="left")

            # Totals
            tot_bal=sum(i["bal"] for i in inv_data)
            tb2=tk.Frame(results_frame,bg=C["chrome"]); tb2.pack(fill="x",pady=(0,10))
            tk.Frame(tb2,bg=C["orange"],width=4).pack(side="left",fill="y")
            for lbl,val,col in [
                ("TOTAL CAPITAL",f"${total_cap:,.2f}",C["text"]),
                ("FUTURES PROFIT",f"${total_prof:+.4f}",C["green"] if total_prof>=0 else C["red"]),
                ("TOTAL BALANCE",f"${tot_bal:,.4f}",C["orange"]),
            ]:
                f=tk.Frame(tb2,bg=C["chrome"]); f.pack(side="left",fill="x",expand=True,padx=1)
                tk.Label(f,text=lbl,bg=C["chrome"],fg=C["muted"],font=("Courier New",7)).pack(anchor="w",padx=10,pady=(6,0))
                tk.Label(f,text=val,bg=C["chrome"],fg=col,font=("Courier New",11,"bold")).pack(anchor="w",padx=10,pady=(0,6))

        _recalc()

    def _refresh(self):
        records=self._read_history()
        state=self._read_state()
        covers=[r for r in records if r.get("action")=="COVER"]
        wins=sum(1 for r in covers if r.get("pnl_pct",0)>=0)
        net_profit=sum(r.get("profit_usdt",0) for r in covers)
        win_rate=(wins/len(covers)*100) if covers else 0.0
        open_pos=sum(1 for v in state.values() if v.get("in_trade"))
        best=max((r.get("pnl_pct",0) for r in covers),default=None)
        worst=min((r.get("pnl_pct",0) for r in covers),default=None)

        self._kpi_open.config(text=str(open_pos),fg=C["red"] if open_pos else C["muted"])
        self._kpi_wr.config(text=f"{win_rate:.1f}%" if covers else "—",
                            fg=C["green"] if win_rate>=50 else C["red"])
        self._kpi_pnl.config(text=f"${net_profit:+.2f}" if covers else "—",
                             fg=C["green"] if net_profit>=0 else C["red"])
        self._kpi_best.config(text=f"{best:+.2f}%" if best is not None else "—")
        self._kpi_worst.config(text=f"{worst:+.2f}%" if worst is not None else "—",
                               fg=C["red"] if worst is not None and worst<0 else C["muted"])

        # Unrealised
        open_pnl=0.0
        if self._hub._client:
            for coin,ts in state.items():
                if ts.get("in_trade"):
                    try:
                        cur=self._hub._client.get_mark_price(coin)
                        avg=ts.get("avg_entry",0)
                        margin=ts.get("total_margin",0)
                        lev=ts.get("leverage",1)
                        if avg>0: open_pnl+=(avg-cur)/avg*margin*lev
                    except: pass
        self._kpi_unreal.config(text=f"${open_pnl:+.2f}",fg=C["green"] if open_pnl>=0 else C["red"])

        self._switch(self._active_tab.get())
        self._last_lbl.config(text=f"Refreshed {time.strftime('%H:%M:%S')}")
        self._status.config(text=f"File: {FUT_HISTORY_PATH}  ·  auto-refresh 15s")
        if self._after_id:
            try: self.after_cancel(self._after_id)
            except: pass
        self._after_id=self.after(15000,self._refresh)

    def _on_close(self):
        if self._after_id:
            try: self.after_cancel(self._after_id)
            except: pass
        self.destroy()

# ─────────────────────────────────────────────────────────────────────────────
# Futures Settings Panel
# ─────────────────────────────────────────────────────────────────────────────
class FuturesSettingsPanel(tk.Toplevel):
    def __init__(self,parent,settings,on_save):
        super().__init__(parent)
        self.title("Futures Settings — PowerTrader")
        self.configure(bg=C["bg"])
        self.resizable(False,False)
        self.grab_set()
        self._on_save=on_save
        self._vars={}
        self._mode_var=tk.StringVar(value=settings.get("futures_mode","demo"))
        self._settings=settings
        self._build(settings)

    def _build(self,s):
        tk.Frame(self,bg=C["orange"],height=3).pack(fill="x")
        wrap=tk.Frame(self,bg=C["bg"])
        wrap.pack(fill="both",expand=True,padx=24,pady=16)
        tk.Label(wrap,text="FUTURES ENGINE SETTINGS",bg=C["bg"],fg=C["orange"],font=F["hdr"]).pack(anchor="w")
        _hairline(wrap,C["border2"]).pack(fill="x",pady=(8,12))

        def _field(label,key,val):
            row=tk.Frame(wrap,bg=C["bg"]); row.pack(fill="x",pady=4)
            tk.Label(row,text=label,bg=C["bg"],fg=C["label"],font=F["xs"],width=26,anchor="w").pack(side="left")
            v=tk.StringVar(value=val); self._vars[key]=v
            tk.Entry(row,textvariable=v,bg=C["surface2"],fg=C["text"],
                     insertbackground=C["cyan"],relief="flat",width=36,font=F["sm"]).pack(side="left",padx=(6,0))

        def _section(text,color=C["orange"]):
            _hairline(wrap,C["border2"]).pack(fill="x",pady=(10,4))
            tk.Label(wrap,text=f"  {text}",bg=C["bg"],fg=color,font=F["xs"]).pack(anchor="w")

        _section("MODE",C["orange"])
        mode_row=tk.Frame(wrap,bg=C["bg"]); mode_row.pack(fill="x",padx=8,pady=4)
        tk.Label(mode_row,text="FUTURES MODE",bg=C["bg"],fg=C["label"],font=F["xs"],width=18,anchor="w").pack(side="left")
        for mode,color in [("live",C["orange"]),("demo",C["yellow"])]:
            tk.Radiobutton(mode_row,text=f"  {mode.upper()}",variable=self._mode_var,value=mode,
                           bg=C["bg"],fg=color,activebackground=C["bg"],
                           selectcolor=C["surface2"],font=F["xs"]).pack(side="left",padx=6)

        _section("TRADING",C["orange"])
        _section("STRATEGY",C["orange"])

        # Strategy radio buttons: SHORT / LONG / BOTH
        strat_frame = tk.Frame(wrap, bg=C["bg"]); strat_frame.pack(anchor="w", padx=8, pady=4)
        tk.Label(strat_frame, text="FUTURES STRATEGY", bg=C["bg"], fg=C["label"],
                 font=F["xs"], width=22, anchor="w").pack(side="left")
        self._strategy_var = tk.StringVar(value=s.get("futures_strategy","both"))
        for val, lbl, col in [("short","SHORT ONLY",C["red"]),
                               ("long", "LONG ONLY", C["green"]),
                               ("both", "BOTH",      C["orange"])]:
            tk.Radiobutton(strat_frame, text=f"  {lbl}", variable=self._strategy_var,
                           value=val, bg=C["bg"], fg=col, activebackground=C["bg"],
                           activeforeground=col, selectcolor=C["surface2"],
                           font=F["xs"]).pack(side="left", padx=8)

        _field("SHORT DCA LEVELS (%)", "futures_dca_levels",
               ", ".join(str(x) for x in s.get("futures_dca_levels",[2.5,5,10,20,30,40,50])))
        _field("LONG DCA LEVELS (%)",  "futures_long_dca_levels",
               ", ".join(str(x) for x in s.get("futures_long_dca_levels",[-2.5,-5,-10,-20,-30,-40,-50])))
        _field("SHORT RSI GATE (>)",   "futures_short_rsi_gate",
               str(s.get("futures_short_rsi_gate", 55.0)))
        _field("LONG RSI GATE (<)",    "futures_long_rsi_gate",
               str(s.get("futures_long_rsi_gate", 45.0)))

        coins_raw=s.get("coins",["BTC"])
        coins_str=", ".join(coins_raw) if isinstance(coins_raw,list) else str(coins_raw)
        _field("COINS",                 "coins_str",          coins_str)
        _field("TRADE START LEVEL",     "trade_start_level",  str(s.get("trade_start_level",3)))
        _field("ALLOCATION %",          "start_allocation_pct",str(s.get("start_allocation_pct",0.005)))
        _field("MAX DCA / 24H",         "max_dca_buys_per_24h",str(s.get("max_dca_buys_per_24h",2)))

        _section("RISK",C["yellow"])
        _field("FUTURES LEVERAGE",      "futures_leverage",   str(s.get("futures_leverage",1)))
        _field("USDT RESERVE FLOOR %",  "usdt_reserve_pct",   str(s.get("usdt_reserve_pct",0.40)))
        _field("MAX COIN EXPOSURE %",   "max_coin_exposure_pct",str(s.get("max_coin_exposure_pct",0.40)))
        _field("MAX CONCURRENT TRADES", "max_concurrent_trades",str(s.get("max_concurrent_trades",5)))

        _section("NOTIFICATIONS",C["purple"])
        _field("TELEGRAM TOKEN",   "telegram_token",   s.get("telegram_token",""))
        _field("TELEGRAM CHAT ID", "telegram_chat_id", s.get("telegram_chat_id",""))

        _section("NEURAL NETWORK",C["cyan"])
        _field("NEURAL FOLDER","neural_folder",s.get("neural_folder",str(BASE_DIR)))

        _hairline(wrap,C["border2"]).pack(fill="x",pady=12)
        btn_row=tk.Frame(wrap,bg=C["bg"]); btn_row.pack(anchor="w")
        NeonButton(btn_row,"APPLY",C["orange"],command=self._save,btn_w=100,btn_h=28).pack(side="left",padx=(0,8))
        NeonButton(btn_row,"API SETUP",C["purple"],command=self._api,btn_w=100,btn_h=28).pack(side="left",padx=(0,8))
        NeonButton(btn_row,"CLOSE",C["muted"],command=self.destroy,btn_w=80,btn_h=28).pack(side="left")
        self._status_lbl=tk.Label(wrap,text="",bg=C["bg"],fg=C["green"],font=F["xs"])
        self._status_lbl.pack(anchor="w",pady=(8,0))

    def _api(self):
        # Reuse APISetupDialog concept for futures slots
        dlg=tk.Toplevel(self)
        dlg.title("Futures API Keys"); dlg.configure(bg=C["bg"])
        dlg.geometry("600x400"); dlg.grab_set()
        tk.Frame(dlg,bg=C["orange"],height=3).pack(fill="x")
        wrap=tk.Frame(dlg,bg=C["bg"]); wrap.pack(fill="both",expand=True,padx=24,pady=16)
        tk.Label(wrap,text="FUTURES API CREDENTIALS",bg=C["bg"],fg=C["orange"],font=F["hdr"]).pack(anchor="w")
        tk.Label(wrap,text="FUTURES LIVE: fapi.binance.com  |  FUTURES DEMO: testnet.binancefuture.com",
                 bg=C["bg"],fg=C["muted"],font=F["xs"]).pack(anchor="w",pady=(4,12))

        slot_var=tk.StringVar(value="futures_demo")
        sr=tk.Frame(wrap,bg=C["bg"]); sr.pack(fill="x")
        for slot,lbl,col in [("futures_live","LIVE",C["orange"]),("futures_demo","DEMO",C["yellow"])]:
            tk.Radiobutton(sr,text=f"  {lbl}",variable=slot_var,value=slot,
                           bg=C["bg"],fg=col,activebackground=C["bg"],
                           selectcolor=C["surface2"],font=F["md_b"]).pack(side="left",padx=8)

        key_v=tk.StringVar(); sec_v=tk.StringVar()
        for lbl,var,show in [("API KEY",key_v,True),("API SECRET",sec_v,True)]:
            row=tk.Frame(wrap,bg=C["bg"]); row.pack(fill="x",pady=6)
            tk.Label(row,text=lbl,bg=C["bg"],fg=C["label"],font=F["xs"],width=14,anchor="w").pack(side="left")
            tk.Entry(row,textvariable=var,show="●" if show else "",
                     bg=C["surface2"],fg=C["text"],insertbackground=C["cyan"],
                     relief="flat",width=48,font=F["sm"]).pack(side="left",padx=6)

        st=tk.Label(wrap,text="",bg=C["bg"],fg=C["green"],font=F["xs"]); st.pack(anchor="w",pady=(8,0))
        def _save_keys():
            from pt_credentials import save_credentials
            try:
                backend=save_credentials(key_v.get().strip(),sec_v.get().strip(),
                                         BASE_DIR,slot=slot_var.get())
                st.config(text=f"✓ Saved to {backend}",fg=C["green"])
            except Exception as exc:
                st.config(text=f"✗ {exc}",fg=C["red"])
        NeonButton(wrap,"SAVE KEYS",C["orange"],command=_save_keys,btn_w=120,btn_h=28).pack(anchor="w",pady=(12,0))

    def _save(self):
        def _pf(key,default):
            try: return float(self._vars[key].get())
            except: return default
        def _pi(key,default):
            try: return int(self._vars[key].get())
            except: return default
        def _pl(key,default):
            try: return [float(x.strip()) for x in self._vars[key].get().split(",") if x.strip()]
            except: return default
        def _pc(key,default):
            try: return [c.strip().upper() for c in self._vars[key].get().split(",") if c.strip()]
            except: return default

        new=dict(self._settings)
        new["futures_mode"]             = self._mode_var.get()
        new["futures_testnet"]          = self._mode_var.get()=="demo"
        new["futures_strategy"]         = getattr(self,"_strategy_var",
                                              type("x",(),{"get":lambda s:"both"})()).get()
        new["futures_leverage"]         = _pi("futures_leverage",1)
        new["futures_dca_levels"]       = _pl("futures_dca_levels",[2.5,5,10,20,30,40,50])
        new["futures_long_dca_levels"]  = _pl("futures_long_dca_levels",[-2.5,-5,-10,-20,-30,-40,-50])
        new["futures_short_rsi_gate"]   = _pf("futures_short_rsi_gate", 55.0)
        new["futures_long_rsi_gate"]    = _pf("futures_long_rsi_gate",  45.0)
        new["start_allocation_pct"]  =_pf("start_allocation_pct",0.005)
        new["max_dca_buys_per_24h"]  =_pi("max_dca_buys_per_24h",2)
        new["usdt_reserve_pct"]      =_pf("usdt_reserve_pct",0.40)
        new["max_coin_exposure_pct"] =_pf("max_coin_exposure_pct",0.40)
        new["max_concurrent_trades"] =_pi("max_concurrent_trades",5)
        new["trade_start_level"]     =_pi("trade_start_level",3)
        new["coins"]                 =_pc("coins_str",["BTC"])
        new["telegram_token"]        =self._vars.get("telegram_token",tk.StringVar()).get().strip()
        new["telegram_chat_id"]      =self._vars.get("telegram_chat_id",tk.StringVar()).get().strip()
        new["neural_folder"]         =self._vars.get("neural_folder",tk.StringVar(value=str(BASE_DIR))).get().strip()
        self._on_save(new)
        self._status_lbl.config(text="✓ Settings saved",fg=C["green"])
        self.after(1500,self.destroy)

# ─────────────────────────────────────────────────────────────────────────────
# Main Futures Hub
# ─────────────────────────────────────────────────────────────────────────────
class FuturesHub(tk.Tk):

    def __init__(self):
        super().__init__()
        self.title("PowerTrader — Futures Engine  //  SHORT Accumulation")
        self.configure(bg=C["bg"])
        self.geometry("1280x800")
        self.minsize(1000,640)

        self._settings     = _load_settings()
        self._client       = None   # BinanceFuturesClient
        self._thinker_proc: Optional[subprocess.Popen] = None
        self._futures_proc: Optional[subprocess.Popen] = None
        self._thinker_running = False
        self._engine_running  = False
        self._gate_cache: dict = {}   # coin → last gate fingerprint, prevents spam
        self._coin_cards: Dict[str,FuturesCoinCard] = {}
        self._proc_rows:  Dict[str,ProcessRow]      = {}
        self._kpi_tiles:  Dict[str,KPITile]         = {}
        self._session_start = time.time()
        self._log_event_count   = 0
        self._syslog_event_count= 0
        self._log_text = None
        self._syslog_text = None

        # Mode variable — must be created before _build_ui accesses it
        self._mode_var = tk.StringVar(value=self._settings.get("futures_mode","demo"))

        # Selector engine — one instance, persists rotation state across scans
        try:
            from pt_futures_selector import FuturesSelectorEngine, load_last_selection
            self._selector = FuturesSelectorEngine()
            self._last_selection: dict = load_last_selection()
            self._selector_ok = True
        except ImportError:
            self._selector = None
            self._last_selection = {"selected": [], "decisions": [], "ts": 0}
            self._selector_ok = False
        self._selector_win: Optional[tk.Toplevel] = None
        self._trade_win:    Optional[tk.Toplevel] = None   # FuturesTradeWindow ref

        self._build_ui()
        self._check_credentials()
        self._start_refresh_loop()

    def _apply_styles(self):
        s=ttk.Style(self)
        s.theme_use("default")
        s.configure("Orange.Horizontal.TProgressbar",troughcolor=C["border2"],
                     background=C["orange"],bordercolor=C["border2"],
                     lightcolor=C["orange"],darkcolor=C["orange"])

    # ── UI Build ──────────────────────────────────────────────────────────
    def _build_ui(self):
        self._apply_styles()

        # TOP BAR
        topbar=tk.Frame(self,bg=C["chrome"],height=44)
        topbar.pack(fill="x",side="top"); topbar.pack_propagate(False)
        tk.Frame(topbar,bg=C["red"],width=4).pack(side="left",fill="y")
        tk.Label(topbar,text="  POWERTRADER",bg=C["chrome"],fg=C["text"],
                 font=("Courier New",8,"bold")).pack(side="left")
        tk.Label(topbar,text=" FUTURES ENGINE",bg=C["chrome"],fg=C["orange"],
                 font=("Courier New",8,"bold")).pack(side="left")
        tk.Label(topbar,text="  //  SHORT ACCUMULATION",bg=C["chrome"],fg=C["muted"],
                 font=("Courier New",8)).pack(side="left")

        # ── MODE SELECTOR (Live / Demo toggle) ─────────────────────────
        # Divider bar between brand and mode selector
        tk.Frame(topbar,bg=C["border2"],width=1,height=28).pack(side="left",padx=(12,0),fill=None)

        mode_wrap=tk.Frame(topbar,bg=C["chrome"])
        mode_wrap.pack(side="left",padx=(10,4),pady=6)

        tk.Label(mode_wrap,text="MODE",bg=C["chrome"],fg=C["label"],
                 font=("Courier New",7)).pack(anchor="w")

        self._mode_var=tk.StringVar(value=self._settings.get("futures_mode","demo"))
        mode_btn_row=tk.Frame(mode_wrap,bg=C["chrome"])
        mode_btn_row.pack()

        # LIVE radio
        self._live_rb=tk.Radiobutton(
            mode_btn_row,text="LIVE",variable=self._mode_var,value="live",
            bg=C["chrome"],fg=C["orange"],activebackground=C["chrome"],
            activeforeground=C["orange"],selectcolor=C["surface2"],
            font=("Courier New",8,"bold"),
            command=self._on_mode_select,
            indicatoron=True,
        )
        self._live_rb.pack(side="left",padx=(0,6))

        # DEMO radio
        self._demo_rb=tk.Radiobutton(
            mode_btn_row,text="DEMO",variable=self._mode_var,value="demo",
            bg=C["chrome"],fg=C["yellow"],activebackground=C["chrome"],
            activeforeground=C["yellow"],selectcolor=C["surface2"],
            font=("Courier New",8,"bold"),
            command=self._on_mode_select,
            indicatoron=True,
        )
        self._demo_rb.pack(side="left")

        # Live/Demo badge label (updates on switch)
        self._mode_badge=tk.Label(topbar,text="",bg=C["chrome"],
                                   fg=C["yellow"],font=("Courier New",8,"bold"))
        self._mode_badge.pack(side="left",padx=(4,0))
        self._update_mode_badge()

        tk.Frame(topbar,bg=C["border2"],width=1,height=28).pack(side="left",padx=(8,0),fill=None)

        # Buttons (right)
        ctrl=tk.Frame(topbar,bg=C["chrome"]); ctrl.pack(side="right",padx=12)
        self._btn_sett  =NeonButton(ctrl,"SETTINGS", C["purple"],self._open_settings,   btn_w=90,btn_h=26)
        self._btn_trades=NeonButton(ctrl,"POSITIONS",C["orange"],self._open_trades,      btn_w=90,btn_h=26)
        self._btn_sel   =NeonButton(ctrl,"SELECTOR", C["red"],   self._open_selector,   btn_w=85,btn_h=26)
        self._btn_train =NeonButton(ctrl,"TRAIN",    C["cyan"],  self._train_all,        btn_w=70,btn_h=26)
        self._btn_reset =NeonButton(ctrl,"RESET",    C["muted"],self._reset_state_manual,btn_w=68,btn_h=26)
        self._btn_stop  =NeonButton(ctrl,"STOP",     C["red"],   self._stop_engine,      btn_w=70,btn_h=26)
        self._btn_start =NeonButton(ctrl,"START",    C["orange"],self._start_engine,     btn_w=80,btn_h=26)
        for b in [self._btn_sett,self._btn_trades,self._btn_sel,
                  self._btn_train,self._btn_reset,self._btn_stop,self._btn_start]:
            b.pack(side="right",padx=2)
        self._btn_stop.config_state(False)

        # Clock
        self._clock=tk.Label(topbar,text="",bg=C["chrome"],fg=C["muted"],font=F["sm"])
        self._clock.pack(side="left",padx=16)
        self._tick_clock()

        # Status beacon
        self._beacon=tk.Label(topbar,text="● OFFLINE",bg=C["chrome"],fg=C["muted"],font=F["md_b"])
        self._beacon.pack(side="left",padx=8)

        _hairline(self,C["orange"]).pack(fill="x",side="top")

        # KPI STRIP
        kpi=tk.Frame(self,bg=C["bg"]); kpi.pack(fill="x",side="top")
        self._kpi_tiles["bal"]      =KPITile(kpi,"MARGIN BALANCE",C["orange"])
        self._kpi_tiles["shorts"]   =KPITile(kpi,"OPEN SHORTS",C["red"])
        self._kpi_tiles["deployed"] =KPITile(kpi,"MARGIN DEPLOYED",C["yellow"])
        self._kpi_tiles["unrealised"]=KPITile(kpi,"UNREALISED P&L",C["purple"])
        for t in self._kpi_tiles.values():
            t.pack(side="left",fill="x",expand=True,padx=(0,1))
        _hairline(self,C["border2"]).pack(fill="x",side="top")

        # BODY
        body=tk.Frame(self,bg=C["bg"]); body.pack(fill="both",expand=True,side="top")

        # LEFT panel
        left=tk.Frame(body,bg=C["surface"],width=220)
        left.pack(side="left",fill="y"); left.pack_propagate(False)
        self._build_left(left)
        _hairline(body,C["border2"],orient="v").pack(side="left",fill="y")

        # RIGHT panel
        right=tk.Frame(body,bg=C["surface"],width=220)
        right.pack(side="right",fill="y"); right.pack_propagate(False)
        self._build_right(right)
        _hairline(body,C["border2"],orient="v").pack(side="right",fill="y")

        # CENTRE
        centre=tk.Frame(body,bg=C["bg"]); centre.pack(side="left",fill="both",expand=True)
        self._build_centre(centre)

        _hairline(self,C["border2"]).pack(fill="x",side="top")
        self._build_log(self)

    def _build_left(self,parent):
        tk.Label(parent,text="PROCESSES",bg=C["surface"],fg=C["label"],font=F["xs"]).pack(anchor="w",padx=8,pady=(12,4))
        _hairline(parent,C["border"]).pack(fill="x")
        for name,key in [("HUB","hub"),("THINKER","thinker"),
                          ("FUTURES ENGINE","futures"),("TRAINER","trainer")]:
            row=ProcessRow(parent,name); row.pack(fill="x",pady=1)
            self._proc_rows[key]=row
        self._proc_rows["hub"].set("RUNNING",C["orange"])

        _hairline(parent,C["border"]).pack(fill="x",pady=(8,0))
        tk.Label(parent,text="ENGINE INFO",bg=C["surface"],fg=C["label"],font=F["xs"]).pack(anchor="w",padx=8,pady=(10,4))
        _hairline(parent,C["border"]).pack(fill="x")
        self._info_rows={}
        for label,default in [("TYPE","FUTURES SHORTS"),("STRATEGY","DCA ACCUMULATE"),
                               ("MAX LEVERAGE","—"),("COVER TARGET","—"),
                               ("FUNDING CHK","EACH ENTRY")]:
            row=tk.Frame(parent,bg=C["surface"]); row.pack(fill="x",padx=8,pady=2)
            tk.Label(row,text=label,bg=C["surface"],fg=C["label"],font=F["xs"],
                     width=14,anchor="w").pack(side="left")
            val=tk.Label(row,text=default,bg=C["surface"],fg=C["text2"],font=F["xs"])
            val.pack(side="right"); self._info_rows[label]=val

        _hairline(parent,C["border"]).pack(fill="x",pady=(8,0))
        tk.Label(parent,text="RISK GUARDS",bg=C["surface"],fg=C["label"],font=F["xs"]).pack(anchor="w",padx=8,pady=(10,4))
        _hairline(parent,C["border"]).pack(fill="x")
        self._risk_rows={}
        for label,default,color in [
            ("DAILY LOSS LIMIT","3%",C["text2"]),
            ("DRAWDOWN PAUSE","20%",C["text2"]),
            ("CONSEC LOSSES","5",C["text2"]),
            ("FUNDING GATE","0.03%/8h",C["text2"]),
            ("LIQ WARNING","10% dist",C["text2"]),
        ]:
            row=tk.Frame(parent,bg=C["surface"]); row.pack(fill="x",padx=8,pady=2)
            tk.Label(row,text=label,bg=C["surface"],fg=C["label"],font=F["xs"],
                     width=16,anchor="w").pack(side="left")
            val=tk.Label(row,text=default,bg=C["surface"],fg=color,font=F["xs"])
            val.pack(side="right"); self._risk_rows[label]=val

    def _build_right(self,parent):
        tk.Label(parent,text="SHORT SIGNAL DETAIL",bg=C["surface"],fg=C["label"],font=F["xs"]).pack(anchor="w",padx=8,pady=(12,4))
        _hairline(parent,C["border"]).pack(fill="x")

        # ── Scrollable wrapper so 10+ coins don't overflow ──────────────
        outer=tk.Frame(parent,bg=C["surface"]); outer.pack(fill="both",expand=True)
        canvas=tk.Canvas(outer,bg=C["surface"],highlightthickness=0)
        sb=DarkScrollbar(outer,command=canvas.yview)
        canvas.configure(yscrollcommand=sb.set)
        sb.pack(side="right",fill="y")
        canvas.pack(side="left",fill="both",expand=True)
        self._sig_frame=tk.Frame(canvas,bg=C["surface"])
        _sig_win=canvas.create_window((0,0),window=self._sig_frame,anchor="nw")
        self._sig_frame.bind("<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>",
            lambda e: canvas.itemconfig(_sig_win,width=e.width))
        # Mousewheel on right panel
        def _mwheel(ev):
            try: canvas.yview_scroll(int(-1*(ev.delta/120)),"units")
            except: pass
        canvas.bind("<MouseWheel>",_mwheel)
        self._sig_frame.bind("<MouseWheel>",_mwheel)
        self._sig_widgets={}

    def _rebuild_signal_detail(self,coins):
        for w in self._sig_frame.winfo_children(): w.destroy()
        self._sig_widgets={}
        for i,coin in enumerate(coins):
            color=COIN_COLORS[i%len(COIN_COLORS)]
            sect=tk.Frame(self._sig_frame,bg=C["surface"]); sect.pack(fill="x",pady=(0,8))
            hdr=tk.Frame(sect,bg=C["surface"]); hdr.pack(fill="x")
            tk.Frame(hdr,bg=color,width=3,height=12).pack(side="left",padx=(0,5))
            tk.Label(hdr,text=coin,bg=C["surface"],fg=color,font=F["sm_b"]).pack(side="left")
            tf_frame=tk.Frame(sect,bg=C["surface"]); tf_frame.pack(fill="x",padx=4,pady=(3,0))
            tf_w={}
            for tf in ["1hr","4hr","1day","1wk"]:
                row=tk.Frame(tf_frame,bg=C["surface"]); row.pack(fill="x")
                tk.Label(row,text=tf,bg=C["surface"],fg=C["label"],font=F["xs"],width=5,anchor="w").pack(side="left")
                sm=LevelMeter(row,C["red"],btn_w=28,btn_h=5)
                sm.pack(side="left",padx=(2,2))
                lm=LevelMeter(row,C["green"],btn_w=28,btn_h=5)
                lm.pack(side="left")
                tf_w[tf]=(sm,lm)
            self._sig_widgets[coin]=tf_w
            if i<len(coins)-1:
                _hairline(self._sig_frame,C["border"]).pack(fill="x",pady=(0,6))

    def _build_centre(self,parent):
        hdr=tk.Frame(parent,bg=C["bg"]); hdr.pack(fill="x",padx=12,pady=(8,0))
        tk.Frame(hdr,bg=C["red"],width=2,height=12).pack(side="left",padx=(0,6))
        tk.Label(hdr,text="COIN MATRIX",bg=C["bg"],fg=C["label"],font=F["xs"]).pack(side="left")
        self._coin_count_lbl=tk.Label(hdr,text="",bg=C["bg"],fg=C["muted"],font=F["xs"])
        self._coin_count_lbl.pack(side="right")

        outer=tk.Frame(parent,bg=C["bg"]); outer.pack(fill="both",expand=True,padx=10,pady=6)
        self._tiles_canvas=tk.Canvas(outer,bg=C["bg"],highlightthickness=0)
        sb=DarkScrollbar(outer,command=self._tiles_canvas.yview)
        self._tiles_canvas.configure(yscrollcommand=sb.set)
        sb.pack(side="right",fill="y"); self._tiles_canvas.pack(side="left",fill="both",expand=True)
        self._tiles_frame=tk.Frame(self._tiles_canvas,bg=C["bg"])
        self._tiles_window=self._tiles_canvas.create_window((0,0),window=self._tiles_frame,anchor="nw")
        self._tiles_frame.bind("<Configure>",lambda _: self._tiles_canvas.configure(
            scrollregion=self._tiles_canvas.bbox("all")))
        self._tiles_canvas.bind("<Configure>",lambda e: self._tiles_canvas.itemconfig(
            self._tiles_window,width=e.width))
        self._rebuild_cards()

    def _rebuild_cards(self):
        for w in self._tiles_frame.winfo_children(): w.destroy()
        self._coin_cards={}
        coins=_coin_list(self._settings)
        COLS=3
        for c in range(COLS): self._tiles_frame.columnconfigure(c,weight=1)
        for i,coin in enumerate(coins):
            color=COIN_COLORS[i%len(COIN_COLORS)]
            card=FuturesCoinCard(self._tiles_frame,coin,color,hub=self)
            card.grid(row=i//COLS,column=i%COLS,padx=5,pady=5,sticky="nsew")
            self._coin_cards[coin]=card
        self._coin_count_lbl.config(text=f"{len(coins)} INSTRUMENT{'S' if len(coins)!=1 else ''}")
        self._rebuild_signal_detail(coins)

    def _build_log(self,parent):
        footer=tk.Frame(parent,bg=C["chrome"],height=160)
        footer.pack(fill="x",side="bottom"); footer.pack_propagate(False)
        _hairline(footer,C["border2"]).pack(fill="x")

        def _setup_tags(w):
            w.tag_config("ts",      foreground=C["muted"])
            w.tag_config("ok",      foreground=C["green"])
            w.tag_config("warn",    foreground=C["yellow"])
            w.tag_config("error",   foreground=C["red"])
            w.tag_config("info",    foreground=C["text2"])
            w.tag_config("sys",     foreground=C["cyan"])
            w.tag_config("trade",   foreground=C["orange"])
            w.tag_config("short",   foreground=C["red"])
            w.tag_config("cover",   foreground=C["green"])
            w.tag_config("dca",     foreground=C["yellow"])
            w.tag_config("risk",    foreground=C["purple"])
            # Gate diagnostic tags
            w.tag_config("entry",   foreground="#00FF88",
                         font=("Courier New", 8, "bold"))   # green = entry OK
            w.tag_config("blocked", foreground="#FF4444",
                         font=("Courier New", 8))           # red   = blocked
            w.tag_config("gate_ok", foreground="#00CC66")   # individual ✓ gate
            w.tag_config("gate_fail",foreground="#FF6644")  # individual ✗ gate
            w.tag_config("gate_hdr",foreground="#AADDFF",
                         font=("Courier New", 8, "bold"))   # section header

        # Activity log (left)
        left=tk.Frame(footer,bg=C["chrome"]); left.pack(side="left",fill="both",expand=True)
        lhdr=tk.Frame(left,bg=C["chrome"]); lhdr.pack(fill="x",padx=10,pady=(4,0))
        tk.Frame(lhdr,bg=C["orange"],width=2,height=10).pack(side="left",padx=(0,6))
        tk.Label(lhdr,text="ACTIVITY LOG",bg=C["chrome"],fg=C["orange"],
                 font=("Courier New",8,"bold")).pack(side="left")
        self._log_count_lbl=tk.Label(lhdr,text="0 events",bg=C["chrome"],fg=C["muted"],font=F["xs"])
        self._log_count_lbl.pack(side="right")
        lbody=tk.Frame(left,bg=C["chrome"]); lbody.pack(fill="both",expand=True,pady=(2,4))
        self._log_text=tk.Text(lbody,bg=C["chrome"],fg=C["text"],font=("Courier New",8),
                                relief="flat",state="disabled",insertbackground=C["orange"],
                                selectbackground=C["purple"],padx=10,pady=4)
        lsb=DarkScrollbar(lbody,command=self._log_text.yview)
        self._log_text.configure(yscrollcommand=lsb.set)
        lsb.pack(side="right",fill="y"); self._log_text.pack(side="left",fill="both",expand=True)
        _setup_tags(self._log_text)

        _hairline(footer,C["border2"],orient="v").pack(side="left",fill="y")

        # Signal log (right)
        right=tk.Frame(footer,bg="#0A0E1A",width=560); right.pack(side="left",fill="both")
        right.pack_propagate(False)
        rhdr=tk.Frame(right,bg="#0A0E1A"); rhdr.pack(fill="x",padx=10,pady=(4,0))
        tk.Label(rhdr,text="SIGNAL LOG",bg="#0A0E1A",fg="#FF6B35",
                 font=("Courier New",8,"bold")).pack(side="left")
        self._syslog_count_lbl=tk.Label(rhdr,text="0",bg="#0A0E1A",fg="#3A3A3A",font=("Courier New",7))
        self._syslog_count_lbl.pack(side="right",padx=4)
        NeonButton(rhdr,"CLR",C["muted"],command=self._syslog_clear,btn_w=36,btn_h=16).pack(side="right",padx=4)
        rbody=tk.Frame(right,bg="#0A0E1A"); rbody.pack(fill="both",expand=True,pady=(2,4))
        self._syslog_text=tk.Text(rbody,bg="#0A0E1A",fg="#FF8855",font=("Courier New",8),
                                   relief="flat",state="disabled",
                                   insertbackground="#FF6B35",selectbackground="#3A1A0A",
                                   padx=10,pady=6,spacing1=1,spacing3=1)
        rsb=DarkScrollbar(rbody,command=self._syslog_text.yview)
        self._syslog_text.configure(yscrollcommand=rsb.set)
        rsb.pack(side="right",fill="y"); self._syslog_text.pack(side="left",fill="both",expand=True)
        _setup_tags(self._syslog_text)

    def _log(self,msg,level="info"):
        self._log_event_count+=1
        ts=time.strftime("%H:%M:%S")
        self._log_text.config(state="normal")
        self._log_text.insert("end",f"[{ts}]  ","ts")
        self._log_text.insert("end",msg+"\n",level)
        self._log_text.see("end"); self._log_text.config(state="disabled")
        self._log_count_lbl.config(text=f"{self._log_event_count} events")

    def _syslog(self, msg, level="info"):
        if not self._syslog_text: return
        self._syslog_event_count += 1
        ts  = time.strftime("%H:%M:%S")
        w   = self._syslog_text
        w.config(state="normal")

        # Auto-detect gate line coloring: ✓ → gate_ok, ✗ → gate_fail
        # Header lines (──) → gate_hdr, overrides the passed level
        if msg.startswith("──") or msg.startswith("──"):
            use_level = "gate_hdr"
        elif msg.lstrip().startswith("✓"):
            use_level = "gate_ok"
        elif msg.lstrip().startswith("✗"):
            use_level = "gate_fail"
        elif msg.strip().startswith("optional") and "ENTRY OK" in msg:
            use_level = "entry"
        elif msg.strip().startswith("optional") and "BLOCKED" in msg:
            use_level = "blocked"
        else:
            use_level = level

        # Timestamp only on header lines to keep gate sub-lines compact
        if use_level in ("gate_ok","gate_fail","blocked") and not msg.startswith("──"):
            w.insert("end", "          ", "ts")   # indent to align with header ts
        else:
            w.insert("end", f"[{ts}] ", "ts")

        w.insert("end", msg + "\n", use_level)
        w.see("end")
        w.config(state="disabled")
        self._syslog_count_lbl.config(text=str(self._syslog_event_count))

    def _syslog_clear(self):
        if self._syslog_text:
            self._syslog_text.config(state="normal")
            self._syslog_text.delete("1.0","end")
            self._syslog_text.config(state="disabled")
            self._syslog_event_count=0
            self._syslog_count_lbl.config(text="0")

    def _tick_clock(self):
        self._clock.config(text=time.strftime("%Y-%m-%d  %H:%M:%S"))
        self.after(1000,self._tick_clock)

    def _update_mode_badge(self):
        """Update the badge label text/color to reflect the current mode selection."""
        mode=self._mode_var.get()
        if mode=="live":
            self._mode_badge.config(text="[FUTURES LIVE]",fg=C["orange"])
        else:
            self._mode_badge.config(text="[FUTURES DEMO]",fg=C["yellow"])

    def _on_mode_select(self):
        """Called when user clicks the LIVE or DEMO radio button."""
        new_mode=self._mode_var.get()
        if new_mode=="live":
            # Require confirmation before switching to real money
            ok=messagebox.askyesno(
                "Switch to FUTURES LIVE",
                "You are switching to FUTURES LIVE mode.\n\n"
                "This will use REAL MONEY on your Binance Futures account.\n"
                "This is NOT a demo — real shorts will be opened!\n\n"
                "Are you sure you want to switch to LIVE mode?",
                icon="warning",
            )
            if not ok:
                # Revert back to demo
                self._mode_var.set("demo")
                self._update_mode_badge()
                return
            self._log("Mode changed → FUTURES LIVE (real money)","warn")
            self._syslog("Mode switched to FUTURES LIVE","warn")
        else:
            self._log("Mode changed → FUTURES DEMO (testnet)","sys")
            self._syslog("Mode switched to FUTURES DEMO","sys")

        # Stop any running engine when mode changes
        if self._engine_running:
            self._syslog("Stopping engine for mode switch …","warn")
            self._stop_engine()

        # Persist the new mode
        self._settings["futures_mode"]=new_mode
        self._settings["futures_testnet"]=(new_mode=="demo")
        _save_settings(self._settings)
        self._update_mode_badge()

        # Update start button color to reflect mode
        col=C["orange"] if new_mode=="live" else C["yellow"]
        self._btn_start._color=col
        self._btn_start._draw()

    # ── Credentials ───────────────────────────────────────────────────────
    def _check_credentials(self):
        self._syslog("── Futures Engine starting ──","sys")
        from pt_credentials import credentials_exist
        mode=self._mode_var.get()
        slot="futures_demo" if mode=="demo" else "futures_live"
        if not credentials_exist(BASE_DIR,slot=slot):
            self._log(f"No futures credentials [{slot}] — open Settings → API Setup.","warn")
            self.after(700,self._open_settings)
        else:
            self._log("Futures credentials verified. System ready.","ok")
            self._syslog(f"✓ Credentials found [{slot}]","ok")

    def _get_client(self):
        # ── Graceful import guard ─────────────────────────────────────────
        try:
            from pt_binance_futures import BinanceFuturesClient
        except ImportError:
            msg = (
                "pt_binance_futures.py not found!\n\n"
                "Make sure pt_binance_futures.py is in the same folder as this file.\n"
                "Download it from the PowerTrader package."
            )
            self._syslog("✗ pt_binance_futures.py missing","error")
            messagebox.showerror("Missing Module",msg)
            return None

        from pt_credentials import load_credentials, credentials_exist

        # Use the live mode radio button value (not stale settings)
        mode    = self._mode_var.get()
        is_demo = (mode == "demo")
        slot    = "futures_demo" if is_demo else "futures_live"
        server  = "testnet.binancefuture.com" if is_demo else "fapi.binance.com"

        self._syslog(f"Connecting [{slot}] → {server} …","sys")

        # Check credentials exist for this slot
        if not credentials_exist(BASE_DIR, slot=slot):
            slot_label = "FUTURES DEMO" if is_demo else "FUTURES LIVE"
            hint = (
                "To get Futures Testnet keys:\n"
                "1. Go to testnet.binancefuture.com\n"
                "2. Login and generate API keys\n"
                "3. Settings → API Setup → FUTURES DEMO tab"
            ) if is_demo else (
                "Go to Settings → API Setup → FUTURES LIVE tab"
            )
            self._syslog(f"✗ No credentials for [{slot}]","error")
            messagebox.showerror(
                f"{slot_label} Keys Not Found",
                f"No {slot_label} API keys configured.\n\n{hint}"
            )
            return None

        try:
            ak, sk = load_credentials(BASE_DIR, slot=slot)
            c = BinanceFuturesClient(ak, sk, testnet=is_demo)
            del ak, sk
            bal = c.get_usdt_balance()
            self._syslog(f"✓ Connected  balance=${bal:,.2f} USDT","ok")
            self._log(
                f"Futures connected [{slot}]  "
                f"mode={'DEMO (testnet)' if is_demo else 'LIVE (real money)'}","ok"
            )
            self._update_mode_badge()
            return c
        except Exception as exc:
            self._syslog(f"✗ Connection failed: {exc}","error")
            messagebox.showerror("Futures Connection Error", str(exc))
            return None

    # ── Engine controls ───────────────────────────────────────────────────
    def _start_engine(self):
        if self._engine_running:
            self._log("Engine already running.","warn"); return
        mode    = self._mode_var.get()
        is_demo = (mode == "demo")
        slot    = "futures_demo" if is_demo else "futures_live"
        self._syslog(f"── START Futures Engine [{slot}] ──","sys")
        client=self._get_client()
        if not client: return
        self._client=client

        # Sync settings with selected mode before launching subprocess
        self._settings["futures_mode"]    = mode
        self._settings["futures_testnet"] = is_demo

        # Start thinker if not running
        if not self._thinker_running:
            self._start_thinker()

        env={**os.environ,
             "POWERTRADER_BASE_DIR": str(BASE_DIR),
             "POWERTRADER_HUB_DIR":  str(HUB_DIR),
             "PT_CRED_SLOT":         slot,
             "PT_TESTNET":           "1" if is_demo else "0",
             "PYTHONUNBUFFERED":     "1",
             "TF_CPP_MIN_LOG_LEVEL": "3"}

        self._futures_proc=subprocess.Popen(
            [sys.executable,"-u",str(BASE_DIR/"pt_futures.py")],
            env=env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,bufsize=0)

        # Drain output silently (pt_console handles terminal display)
        def _drain(p=self._futures_proc):
            try:
                for _ in iter(p.stdout.readline,b""): pass
            except: pass
        threading.Thread(target=_drain,daemon=True,name="futures-drain").start()

        self._engine_running=True
        self._proc_rows["futures"].set("RUNNING",C["orange"] if not is_demo else C["yellow"])
        self._btn_start.config_state(False)
        self._btn_stop.config_state(True)
        beacon_color=C["orange"] if not is_demo else C["yellow"]
        beacon_text =f"● {'LIVE' if not is_demo else 'DEMO'}"
        self._beacon.config(text=beacon_text,fg=beacon_color)
        self._log(f"Futures engine started  [{slot}]","ok")
        self._syslog(f"✓ pt_futures.py running  slot={slot}","ok")

        # Update info panel
        lev=self._settings.get("futures_leverage",1)
        self._info_rows["MAX LEVERAGE"].config(text=f"{lev}×",fg=C["orange"])

    def _stop_engine(self):
        if self._futures_proc and self._futures_proc.poll() is None:
            self._futures_proc.terminate()
        self._futures_proc=None
        self._engine_running=False
        self._client=None
        self._proc_rows["futures"].set("OFFLINE",C["muted"])
        self._btn_start.config_state(True)
        self._btn_stop.config_state(False)
        self._beacon.config(text="● OFFLINE",fg=C["muted"])
        self._log("Futures engine stopped.","warn")
        self._syslog("Futures engine stopped.","warn")

        # ── Reset KPI tiles immediately — don't wait for next refresh ──
        self._kpi_tiles["bal"].update("—", sub="engine offline", color=C["muted"])

        # ── Clear stale state files so KPIs reset to 0 ─────────────────
        # The state files are written by pt_futures.py. When the engine
        # stops those files remain with stale data (open shorts = 2, etc.)
        # We reset them here so the hub shows 0 open shorts immediately.
        try:
            if FUT_STATE_PATH.exists():
                with open(FUT_STATE_PATH,"r") as f: st = json.load(f)
                for coin in list(st.keys()):
                    st[coin].update({
                        "in_trade":False,"entry_price":0.0,"avg_entry":0.0,
                        "total_margin":0.0,"dca_index":0,"dca_add_times":[],
                        "has_dca":False,"trail_low":0.0,
                    })
                tmp = FUT_STATE_PATH.with_suffix(".tmp")
                with open(tmp,"w") as f: json.dump(st,f,indent=2)
                tmp.replace(FUT_STATE_PATH)
        except Exception as _e:
            self._syslog(f"State reset on stop: {_e}","warn")

        try:
            if FUT_PORTFOLIO_PATH.exists():
                with open(FUT_PORTFOLIO_PATH,"r") as f: pt = json.load(f)
                for coin in list(pt.get("deployed",{}).keys()):
                    pt["deployed"][coin] = 0.0
                tmp = FUT_PORTFOLIO_PATH.with_suffix(".tmp")
                with open(tmp,"w") as f: json.dump(pt,f,indent=2)
                tmp.replace(FUT_PORTFOLIO_PATH)
        except Exception as _e:
            self._syslog(f"Portfolio reset on stop: {_e}","warn")

        # Force an immediate refresh so KPI tiles show 0 right away
        self.after(200, self._refresh)

        if not self._engine_running:
            self._stop_thinker()

    def _reset_state_manual(self):
        """
        RESET button — manually zero futures_state.json and
        futures_portfolio.json regardless of engine state.

        Use this when:
          • The hub shows stale open shorts after positions were manually
            closed on Binance or from a previous session.
          • The engine was killed without a clean shutdown.
          • You want to start fresh without residual position data.
        """
        if self._engine_running:
            ans = messagebox.askyesno(
                "Engine Running — Reset Anyway?",
                "The futures engine is currently running.\n\n"
                "Resetting state while the engine is running will cause it\n"
                "to lose track of open positions.\n\n"
                "It is strongly recommended to STOP the engine first.\n\n"
                "Reset state anyway?",
                icon="warning")
            if not ans:
                return

        # Zero every coin's state
        try:
            if FUT_STATE_PATH.exists():
                with open(FUT_STATE_PATH,"r") as f: st = json.load(f)
            else:
                st = {}

            for coin in list(st.keys()):
                st[coin] = {
                    "in_trade":False,"entry_price":0.0,"avg_entry":0.0,
                    "total_margin":0.0,"dca_index":0,"dca_add_times":[],
                    "has_dca":False,"trail_low":0.0,"leverage":1,
                }
            tmp = FUT_STATE_PATH.with_suffix(".tmp")
            with open(tmp,"w") as f: json.dump(st,f,indent=2)
            tmp.replace(FUT_STATE_PATH)

            if FUT_PORTFOLIO_PATH.exists():
                with open(FUT_PORTFOLIO_PATH,"r") as f: pt = json.load(f)
            else:
                pt = {"deployed":{}}
            for coin in list(pt.get("deployed",{}).keys()):
                pt["deployed"][coin] = 0.0
            tmp = FUT_PORTFOLIO_PATH.with_suffix(".tmp")
            with open(tmp,"w") as f: json.dump(pt,f,indent=2)
            tmp.replace(FUT_PORTFOLIO_PATH)

            self._log("State reset: all positions cleared to zero.","warn")
            self._syslog("RESET STATE: futures_state.json + futures_portfolio.json zeroed","warn")
            # Flash the reset button to confirm
            self._btn_reset._color = C["green"]
            self._btn_reset._draw()
            self.after(1500, lambda: (
                setattr(self._btn_reset,"_color",C["muted"]) or self._btn_reset._draw()))
            # Force immediate KPI refresh
            self.after(100, self._refresh)

        except Exception as exc:
            self._log(f"Reset state error: {exc}","error")
            self._syslog(f"Reset state error: {exc}","error")

    def _start_thinker(self):
        if self._thinker_running: return
        self._syslog("Starting thinker …","sys")
        mode    = self._mode_var.get()
        is_demo = (mode == "demo")
        slot    = "futures_demo" if is_demo else "futures_live"
        env={**os.environ,
             "POWERTRADER_BASE_DIR": str(BASE_DIR),
             "POWERTRADER_HUB_DIR":  str(HUB_DIR),
             "PT_CRED_SLOT":         slot,
             "PT_TESTNET":           "1" if is_demo else "0",
             "PYTHONUNBUFFERED":     "1"}
        try:
            from pt_credentials import load_credentials
            ak,sk=load_credentials(BASE_DIR,slot=slot)
            env["PT_BINANCE_API_KEY"]=ak
            env["PT_BINANCE_API_SECRET"]=sk
            del ak,sk
        except: pass

        self._thinker_proc=subprocess.Popen(
            [sys.executable,"-u",str(BASE_DIR/"pt_thinker.py")],
            env=env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,bufsize=0)
        self._thinker_running=True
        self._proc_rows["thinker"].set("RUNNING",C["purple"])
        self._log("Thinker started.","sys")
        self._syslog("✓ Thinker running","ok")

        def _drain(p=self._thinker_proc):
            try:
                for _ in iter(p.stdout.readline,b""): pass
            except: pass
        threading.Thread(target=_drain,daemon=True,name="thinker-drain").start()

    def _stop_thinker(self):
        if self._thinker_proc and self._thinker_proc.poll() is None:
            self._thinker_proc.terminate()
        self._thinker_proc=None; self._thinker_running=False
        self._proc_rows["thinker"].set("OFFLINE",C["muted"])

    def _train_all(self):
        if getattr(self,"_is_training",False):
            self._log("Training already in progress — please wait.","warn")
            return
        self._is_training=True

        def _run():
            # ── Pick training client ──────────────────────────────────────
            # Training fetches klines from the PUBLIC Binance spot API (no auth),
            # so it works regardless of futures mode (live/demo/testnet).
            # We pass the futures client just to satisfy the trainer's interface —
            # get_klines_range() now routes to the public endpoint automatically.
            train_client = self._client

            if train_client is None:
                # Engine not started yet — build a lightweight futures client
                # purely to call get_klines_range (which hits the public API)
                try:
                    from pt_binance_futures import BinanceFuturesClient
                    from pt_credentials import load_credentials
                    mode    = self._mode_var.get()
                    is_demo = (mode == "demo")
                    slot    = "futures_demo" if is_demo else "futures_live"
                    ak, sk  = load_credentials(BASE_DIR, slot=slot)
                    train_client = BinanceFuturesClient(ak, sk, testnet=is_demo)
                    del ak, sk
                    self._syslog("Training client ready (public klines endpoint)","ok")
                except Exception as exc:
                    self._log(f"Cannot create training client: {exc}","error")
                    self._is_training = False
                    return

            from pt_trainer import train_all
            self._proc_rows["trainer"].set("TRAINING",C["yellow"])
            self._btn_train.config_state(False)
            coins = _coin_list(self._settings)
            coin_str = ", ".join(coins)
            self._log(f"Training started — coins: {coin_str}","sys")
            self._syslog(
                "Training uses PUBLIC Binance klines (api.binance.com)\n"
                "         Full history back to 2017 — testnet mode does NOT affect training","sys")

            def _progress(coin, tf, pct):
                self._proc_rows["trainer"].set(f"{pct:3d}%",C["yellow"])
                self._syslog(f"Training {coin} [{tf}] {pct}%","info")

            try:
                train_all(train_client, progress_cb=_progress)
                self._log("Training complete. Boundaries updated.","ok")
                self._syslog("✓ Training complete — boundaries.json updated","ok")
                self._proc_rows["trainer"].set("COMPLETE",C["green"])
            except Exception as exc:
                self._log(f"Training error: {exc}","error")
                self._syslog(f"✗ Training error: {exc}","error")
                self._proc_rows["trainer"].set("ERROR",C["red"])
            finally:
                self._is_training = False
                self._btn_train.config_state(True)

        threading.Thread(target=_run,daemon=True,name="futures-trainer").start()

    def _open_selector(self):
        """Open or raise the Selector Dashboard window."""
        if self._selector_win and self._selector_win.winfo_exists():
            self._selector_win.lift(); return
        self._selector_win = SelectorDashboard(self)

    def _run_selector_scan(self):
        """Run one selector pipeline cycle in background thread."""
        if not self._selector_ok or self._selector is None: return
        def _scan():
            try:
                coins   = _coin_list(self._settings)
                balance = 0.0
                if self._client:
                    try: balance = self._client.get_usdt_balance()
                    except: pass
                result = self._selector.scan_once(
                    coins=coins, client=self._client,
                    settings=self._settings, balance=balance)
                self._last_selection = result
                # Log summary to activity log
                sel = result.get("selected", [])
                if sel:
                    top_str = ", ".join(f"{s['symbol']}({s['confidence']*100:.0f}%)" for s in sel[:3])
                    self.after(0, lambda: self._log(
                        f"Selector: {len(sel)} short(s) → {top_str}", "trade"))
                # Notify rotation events
                for d in result.get("decisions", []):
                    if d["action"] in ("NEW_ENTRY","ROTATE_OUT","EXIT_DECAY","EXIT"):
                        act = d["action"]; sym = d["symbol"]
                        col = "ok" if act == "NEW_ENTRY" else "warn"
                        self.after(0, lambda a=act,s=sym,c=col: self._log(
                            f"Rotation [{a}]: {s}", c))
                # Refresh selector window if open
                if self._selector_win and self._selector_win.winfo_exists():
                    self.after(0, self._selector_win.refresh)
            except Exception as exc:
                print(f"[Hub] Selector scan error: {exc}")
        threading.Thread(target=_scan, daemon=True, name="selector-scan").start()

    def _open_trades(self):
        # Reuse existing window if already open
        if self._trade_win and self._trade_win.winfo_exists():
            self._trade_win.lift(); return
        self._trade_win = FuturesTradeWindow(self, self)

    def _open_settings(self):
        FuturesSettingsPanel(self,self._settings,on_save=self._apply_settings)

    def _apply_settings(self,new):
        self._settings=new; _save_settings(new)
        # Sync the mode radio button if futures_mode changed in settings panel
        new_mode=new.get("futures_mode","demo")
        self._mode_var.set(new_mode)
        self._update_mode_badge()
        self._rebuild_cards()
        lev=new.get("futures_leverage",1)
        self._info_rows["MAX LEVERAGE"].config(text=f"{lev}×")
        self._log("Settings updated.","sys")

    # ── Refresh loop ──────────────────────────────────────────────────────
    def _start_refresh_loop(self):
        self._refresh()

    def _refresh(self):
        signals={}; positions={}
        try:
            with open(SIGNALS_PATH,"r") as f: signals=json.load(f)
        except: pass

        # Read unified positions file (new engine) with fallback to legacy state file
        try:
            if FUT_POSITIONS_PATH.exists():
                with open(FUT_POSITIONS_PATH,"r") as f: positions=json.load(f)
            elif FUT_STATE_PATH.exists():
                # Legacy format — convert on-the-fly
                with open(FUT_STATE_PATH,"r") as f: raw=json.load(f)
                for coin,v in raw.items():
                    if isinstance(v,dict) and v.get("in_trade"):
                        positions[coin]={**v,"side":"SHORT","coin":coin}
        except: pass

        open_shorts=0; open_longs=0
        total_margin=0.0; total_unrealised=0.0

        for coin,card in self._coin_cards.items():
            # Price
            if self._client:
                try:
                    price=self._client.get_mark_price(coin)
                    card.update_price(price)
                except: pass

            # Signals
            cs=signals.get(coin,{})
            short_max=max((v[1] for k,v in cs.items()
                           if not k.startswith("_") and isinstance(v,(list,tuple))),default=0)
            long_max =max((v[0] for k,v in cs.items()
                           if not k.startswith("_") and isinstance(v,(list,tuple))),default=0)
            card.update_signals(short_max,long_max)

            # Signal detail panel
            if coin in self._sig_widgets:
                for tf,(sm,lm) in self._sig_widgets[coin].items():
                    vals=cs.get(tf,[0,0])
                    if isinstance(vals,(list,tuple)) and len(vals)>=2:
                        sm.set_level(int(vals[1]))
                        lm.set_level(int(vals[0]))

            # Position state — unified LONG+SHORT
            pos=positions.get(coin,{})
            in_trade = bool(pos.get("in_trade", pos.get("side") and pos.get("avg_entry",0)>0))
            side      = pos.get("side","SHORT")
            avg_entry = float(pos.get("avg_entry",pos.get("entry_price",0.0)))
            dca_i     = int(pos.get("dca_index",0))
            margin    = float(pos.get("total_margin",0.0))
            lev       = int(pos.get("leverage",1))

            if in_trade:
                if side=="SHORT": open_shorts+=1
                else:             open_longs +=1
                total_margin+=margin
                cur=0.0
                if self._client:
                    try: cur=self._client.get_mark_price(coin)
                    except: pass
                if avg_entry>0 and cur>0:
                    # P&L direction-aware
                    if side=="SHORT":
                        pnl=(avg_entry-cur)/avg_entry*margin*lev
                    else:
                        pnl=(cur-avg_entry)/avg_entry*margin*lev
                    total_unrealised+=pnl

            funding=0.0
            if self._client:
                try: funding=self._client.get_funding_rate(coin)
                except: pass

            cur_px=0.0
            if self._client and in_trade:
                try: cur_px=self._client.get_mark_price(coin)
                except: pass

            card.update_short(in_trade, avg_entry=avg_entry, dca_index=dca_i,
                              current_price=cur_px, leverage=lev,
                              funding_rate=funding, side=side)

            # ── Full entry-gate diagnostic ──────────────────────────────────
            ind=cs.get("_indicators",{})
            rsi          = ind.get("rsi",         50.0)
            smc_score    = ind.get("smc_score",   0)
            smc_quality  = ind.get("smc_quality", "?")
            regime_4h    = ind.get("regime_4h",   "?")
            regime_1d    = ind.get("regime_1d",   "?")
            htf_bias     = ind.get("htf_bias",    "neutral")
            persistent   = ind.get("signal_persistent", False)
            persist_cnt  = ind.get("persistence_count", 0)
            fib_zone     = ind.get("fib_zone",    "?")
            fib_ok       = ind.get("fib_ok",      True)
            regime_ok    = ind.get("regime_ok",   True)
            smc_choch    = ind.get("smc_choch",   False)
            smc_sweep    = ind.get("smc_sweep",   False)
            smc_fvg      = ind.get("smc_fvg",     False)
            smc_ob       = ind.get("smc_ob",      False)

            if in_trade:
                # Direction-aware P&L label
                if side == "SHORT":
                    cur_pnl_pct = ((avg_entry - cur_px)/avg_entry*100) if avg_entry>0 and cur_px>0 else 0.0
                    pos_label = "IN SHORT"
                else:
                    cur_pnl_pct = ((cur_px - avg_entry)/avg_entry*100) if avg_entry>0 and cur_px>0 else 0.0
                    pos_label = "IN LONG"
                self._syslog(
                    f"[{coin}] {pos_label}  avg=${avg_entry:,.2f}"
                    f"  cur=${cur_px:,.2f}  pnl={cur_pnl_pct:+.2f}%"
                    f"  DCA#{dca_i}  fund={funding*100:.4f}%/8h",
                    "trade")

            elif short_max > 0 or long_max > 0:
                # Has a signal — run gate check for whichever is stronger
                trade_start    = int(self._settings.get("trade_start_level", 3))
                max_funding    = float(self._settings.get("futures_max_funding_rate", 0.0003))
                short_rsi_gate = float(self._settings.get("futures_short_rsi_gate", 55.0))
                long_rsi_gate  = float(self._settings.get("futures_long_rsi_gate",  45.0))
                strategy       = self._settings.get("futures_strategy","both").lower()

                # Load selection for both lists
                active_shorts=[]; active_longs=[]
                try:
                    sel_path = BASE_DIR/"hub_data"/"futures_selection.json"
                    if sel_path.exists():
                        sel_data=json.loads(sel_path.read_text())
                        active_shorts=sel_data.get("active_symbols",[])
                        active_longs =sel_data.get("long_symbols",[])
                except Exception: pass

                def _gate(ok, label, detail):
                    return f"{'✓' if ok else '✗'} {label}: {detail}"

                checks_done = False

                # ── SHORT gate check ───────────────────────────────────────
                if short_max >= trade_start and strategy in ("both","short"):
                    g_signal  = short_max >= trade_start
                    g_nolong  = long_max == 0
                    g_rsi     = rsi > short_rsi_gate
                    g_funding = funding >= -abs(max_funding)
                    g_persist = persistent
                    g_smc     = smc_score >= 3 or smc_score == 0
                    g_regime  = regime_ok
                    g_sel     = (coin in active_shorts) if active_shorts else True
                    sel_why   = (f"in shorts list ✓" if g_sel
                                 else f"NOT in active_symbols={active_shorts}")

                    optional_pass = sum([g_rsi,g_persist,g_regime,g_smc,g_sel])
                    entry_ok      = g_signal and g_nolong and optional_pass>=4

                    fp = ("S",short_max,long_max,g_rsi,g_funding,g_persist,g_smc,g_regime,g_sel,entry_ok)
                    if self._gate_cache.get(coin) != fp:
                        self._gate_cache[coin] = fp
                        lines=[
                            f"── [{coin}] ▼ SHORT S={short_max} — GATE CHECK ──",
                            _gate(g_signal, "SIGNAL  ",f"S={short_max} {'≥' if g_signal else '<'} {trade_start}"),
                            _gate(g_nolong, "NO-LONG ",f"L={long_max} {'= 0 ✓' if g_nolong else '> 0 — conflicting'}"),
                            _gate(g_rsi,    "RSI     ",f"{rsi:.1f} {'>' if g_rsi else '≤'} {short_rsi_gate:.0f}"),
                            _gate(g_funding,"FUNDING ",f"{funding*100:.4f}%/8h {'✓' if g_funding else '— SHORTS PAYING LONGS'}"),
                            _gate(g_persist,"PERSIST ",f"{persist_cnt}/2 {'✓' if g_persist else '— need 2 consecutive'}"),
                            _gate(g_smc,    "SMC     ",f"score={smc_score}/9 Q={smc_quality} {'✓' if g_smc else '< 3'}"),
                            _gate(g_regime, "REGIME  ",f"4H={regime_4h} bias={htf_bias} {'✓' if g_regime else '✗'}"),
                            _gate(g_sel,    "SELECTOR",sel_why),
                            f"   optional {optional_pass}/5 — {'✓ ENTRY OK' if entry_ok else f'✗ BLOCKED ({5-optional_pass} failing)'}",
                        ]
                        lv="entry" if entry_ok else "blocked"
                        for ln in lines: self._syslog(ln, lv)
                    checks_done = True

                # ── LONG gate check ────────────────────────────────────────
                if long_max >= trade_start and strategy in ("both","long"):
                    g_signal  = long_max >= trade_start
                    g_noshort = short_max == 0
                    g_rsi     = rsi < long_rsi_gate
                    g_funding = funding <= abs(max_funding)
                    g_persist = persistent
                    g_smc     = smc_score >= 3 or smc_score == 0
                    g_regime  = regime_ok and htf_bias != "bearish"
                    g_sel     = (coin in active_longs) if active_longs else True
                    sel_why   = (f"in long_symbols ✓" if g_sel
                                 else f"NOT in long_symbols={active_longs}")

                    optional_pass = sum([g_rsi,g_persist,g_regime,g_smc,g_sel])
                    entry_ok      = g_signal and g_noshort and optional_pass>=4

                    fp = ("L",short_max,long_max,g_rsi,g_funding,g_persist,g_smc,g_regime,g_sel,entry_ok)
                    cache_key = coin+"_L"
                    if self._gate_cache.get(cache_key) != fp:
                        self._gate_cache[cache_key] = fp
                        lines=[
                            f"── [{coin}] ▲ LONG L={long_max} — GATE CHECK ──",
                            _gate(g_signal, "SIGNAL  ",f"L={long_max} {'≥' if g_signal else '<'} {trade_start}"),
                            _gate(g_noshort,"NO-SHORT",f"S={short_max} {'= 0 ✓' if g_noshort else '> 0 — conflicting'}"),
                            _gate(g_rsi,    "RSI     ",f"{rsi:.1f} {'<' if g_rsi else '≥'} {long_rsi_gate:.0f} {'✓' if g_rsi else '— not oversold'}"),
                            _gate(g_funding,"FUNDING ",f"{funding*100:.4f}%/8h {'✓' if g_funding else '— LONGS PAYING SHORTS'}"),
                            _gate(g_persist,"PERSIST ",f"{persist_cnt}/2 {'✓' if g_persist else '— need 2 consecutive'}"),
                            _gate(g_smc,    "SMC     ",f"score={smc_score}/9 Q={smc_quality} {'✓' if g_smc else '< 3'}"),
                            _gate(g_regime, "REGIME  ",f"4H={regime_4h} bias={htf_bias} {'✓' if g_regime else '✗ bearish bias blocks long'}"),
                            _gate(g_sel,    "SELECTOR",sel_why),
                            f"   optional {optional_pass}/5 — {'✓ ENTRY OK' if entry_ok else f'✗ BLOCKED ({5-optional_pass} failing)'}",
                        ]
                        lv="entry" if entry_ok else "blocked"
                        for ln in lines: self._syslog(ln, lv)

        # ── KPI tiles — show LONG + SHORT counts ─────────────────────────
        if self._client:
            try:
                bal=self._client.get_usdt_balance()
                self._kpi_tiles["bal"].update(f"${bal:,.2f}",sub="futures wallet",color=C["orange"])
            except: pass

        open_total = open_shorts + open_longs
        if open_shorts > 0 and open_longs > 0:
            count_label = f"▼{open_shorts} ▲{open_longs}"
            count_sub   = f"{open_shorts} short · {open_longs} long"
        elif open_shorts > 0:
            count_label = str(open_shorts)
            count_sub   = f"active short{'s' if open_shorts!=1 else ''}"
        elif open_longs > 0:
            count_label = str(open_longs)
            count_sub   = f"active long{'s' if open_longs!=1 else ''}"
        else:
            count_label = "0"
            count_sub   = "no open positions"

        self._kpi_tiles["shorts"].update(count_label, sub=count_sub,
            color=C["red"] if open_shorts else C["green"] if open_longs else C["muted"])

        self._kpi_tiles["deployed"].update(f"${total_margin:,.2f}",
            sub="margin in positions",
            color=C["yellow"] if total_margin>0 else C["muted"])

        u_col=C["green"] if total_unrealised>=0 else C["red"]
        self._kpi_tiles["unrealised"].update(
            f"${total_unrealised:+.2f}", sub="USDT open P&L", color=u_col)

        # Thinker readiness
        try:
            with open(RUNNER_READY_PATH,"r") as f: rd=json.load(f)
            if rd.get("ready") and self._thinker_running:
                self._proc_rows["thinker"].set("READY",C["green"])
        except: pass

        # Engine process watchdog
        if self._engine_running and self._futures_proc:
            if self._futures_proc.poll() is not None:
                self._log("Futures engine exited unexpectedly — auto-restarting …","warn")
                self._syslog("Engine crashed — restarting …","error")
                self._engine_running=False
                self._proc_rows["futures"].set("RESTARTING",C["yellow"])
                self.after(5000,self._start_engine)

        # Selector scan — run every 5th refresh cycle (~25s)
        if not hasattr(self,"_refresh_count"): self._refresh_count=0
        self._refresh_count+=1
        if self._refresh_count % 5 == 0 and self._selector_ok:
            self._run_selector_scan()

        self.after(5000,self._refresh)


# ─────────────────────────────────────────────────────────────────────────────
# Selector Dashboard Window
# ─────────────────────────────────────────────────────────────────────────────
class SelectorDashboard(tk.Toplevel):
    """
    Live dashboard showing the futures short selector output.
    Displays: ranked candidates, scores, rotation log, kill switch status.
    """
    def __init__(self, hub):
        super().__init__(hub)
        self._hub = hub
        self._after_id = None
        self.title("Futures Selector — PowerTrader Elite")
        self.configure(bg=C["bg"])
        self.geometry("1100x720")
        self.minsize(900,500)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._build()
        self.refresh()

    def _build(self):
        # Header
        hdr=tk.Frame(self,bg=C["chrome"],height=42); hdr.pack(fill="x")
        hdr.pack_propagate(False)
        tk.Frame(hdr,bg=C["red"],width=4).pack(side="left",fill="y")
        tk.Label(hdr,text="  FUTURES SHORT SELECTOR  //  SMART ROTATION ENGINE",
                 bg=C["chrome"],fg=C["red"],font=("Courier New",9,"bold")).pack(side="left",padx=6)
        self._ts_lbl=tk.Label(hdr,text="",bg=C["chrome"],fg=C["muted"],font=F["xs"])
        self._ts_lbl.pack(side="right",padx=12)
        NeonButton(hdr,"SCAN NOW",C["orange"],command=self._manual_scan,
                   btn_w=90,btn_h=28).pack(side="right",padx=6,pady=6)
        self._kill_lbl=tk.Label(hdr,text="",bg=C["chrome"],fg=C["red"],
                                 font=("Courier New",8,"bold"))
        self._kill_lbl.pack(side="right",padx=12)
        _hairline(self,C["red"]).pack(fill="x")

        # KPI strip
        kpi=tk.Frame(self,bg=C["bg"]); kpi.pack(fill="x")
        self._kpi_selected=self._kpi(kpi,"SELECTED SHORTS","0",C["red"])
        self._kpi_avg_conf =self._kpi(kpi,"AVG CONFIDENCE","—",C["orange"])
        self._kpi_rotations=self._kpi(kpi,"ROTATIONS","0",C["yellow"])
        self._kpi_rejected =self._kpi(kpi,"FILTERED OUT","0",C["muted"])
        _hairline(self,C["border2"]).pack(fill="x")

        # Body: left (candidates) + right (log)
        body=tk.Frame(self,bg=C["bg"]); body.pack(fill="both",expand=True)

        # LEFT: ranked candidates
        left=tk.Frame(body,bg=C["bg"]); left.pack(side="left",fill="both",expand=True)
        lhdr=tk.Frame(left,bg=C["surface"]); lhdr.pack(fill="x")
        tk.Frame(lhdr,bg=C["red"],width=3,height=12).pack(side="left",padx=(8,6),pady=8)
        tk.Label(lhdr,text="SELECTED SHORTS — RANKED BY SCORE",
                 bg=C["surface"],fg=C["orange"],font=F["hdr"]).pack(side="left",pady=8)
        tk.Label(lhdr,text="click any row to open chart",
                 bg=C["surface"],fg=C["muted"],font=F["xs"]).pack(side="right",padx=12)

        # Candidates scrollable
        self._cand_frame=tk.Frame(left,bg=C["bg"])
        self._cand_frame.pack(fill="both",expand=True,padx=0)

        # RIGHT: rotation log
        _hairline(body,C["border2"],orient="v").pack(side="left",fill="y")
        right=tk.Frame(body,bg=C["surface"],width=360)
        right.pack(side="left",fill="y"); right.pack_propagate(False)
        tk.Label(right,text="ROTATION LOG",bg=C["surface"],fg=C["label"],
                 font=F["xs"]).pack(anchor="w",padx=8,pady=(10,4))
        _hairline(right,C["border"]).pack(fill="x")

        rot_outer=tk.Frame(right,bg=C["surface"]); rot_outer.pack(fill="both",expand=True)
        canvas=tk.Canvas(rot_outer,bg=C["surface"],highlightthickness=0)
        vsb=DarkScrollbar(rot_outer,command=canvas.yview)
        canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right",fill="y"); canvas.pack(side="left",fill="both",expand=True)
        self._rot_inner=tk.Frame(canvas,bg=C["surface"])
        cwin=canvas.create_window((0,0),window=self._rot_inner,anchor="nw")
        self._rot_inner.bind("<Configure>",lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>",lambda e: canvas.itemconfig(cwin,width=e.width))
        self._rot_canvas=canvas

        # Bottom: filtered out list
        _hairline(self,C["border2"]).pack(fill="x")
        bot=tk.Frame(self,bg=C["chrome"],height=80)
        bot.pack(fill="x",side="bottom"); bot.pack_propagate(False)
        tk.Label(bot,text="  FILTERED / REJECTED",bg=C["chrome"],fg=C["muted"],
                 font=("Courier New",7,"bold")).pack(anchor="w",padx=8,pady=(6,2))
        self._rejected_lbl=tk.Label(bot,text="—",bg=C["chrome"],fg=C["muted"],
                                     font=("Courier New",7),justify="left",wraplength=900)
        self._rejected_lbl.pack(anchor="w",padx=12)

    def _kpi(self,p,label,val,col):
        f=tk.Frame(p,bg=C["surface"]); f.pack(side="left",fill="x",expand=True,padx=(0,1))
        tk.Label(f,text=label,bg=C["surface"],fg=C["muted"],font=F["xs"]).pack(anchor="w",padx=8,pady=(4,0))
        v=tk.Label(f,text=val,bg=C["surface"],fg=col,font=("Courier New",9,"bold"))
        v.pack(anchor="w",padx=8,pady=(0,4)); return v

    def _manual_scan(self):
        """Trigger an immediate selector scan."""
        self._ts_lbl.config(text="Scanning…",fg=C["yellow"])
        self._hub._run_selector_scan()

    def refresh(self):
        """Rebuild the dashboard from last_selection."""
        sel = self._hub._last_selection
        selected  = sel.get("selected",  [])
        decisions = sel.get("decisions", [])
        rejected  = sel.get("rejected",  [])
        kill      = sel.get("kill_switch", False)
        ts_str    = sel.get("ts_str","—")

        # Timestamp
        self._ts_lbl.config(text=f"Last scan: {ts_str}",fg=C["muted"])

        # Kill switch
        if kill:
            self._kill_lbl.config(text="🚨 KILL SWITCH — CLOSE ALL SHORTS",fg=C["red"])
        else:
            self._kill_lbl.config(text="")

        # KPIs
        avg_conf = sum(s.get("confidence",0) for s in selected)/max(len(selected),1)*100
        rot_count= sum(1 for d in decisions if d.get("action") in ("ROTATE_OUT","EXIT","EXIT_DECAY","NEW_ENTRY"))
        self._kpi_selected.config(text=str(len(selected)),
                                   fg=C["red"] if selected else C["muted"])
        self._kpi_avg_conf.config(text=f"{avg_conf:.0f}%" if selected else "—",
                                   fg=C["green"] if avg_conf>=60 else C["yellow"])
        self._kpi_rotations.config(text=str(rot_count),
                                    fg=C["yellow"] if rot_count>0 else C["muted"])
        self._kpi_rejected.config(text=str(len(rejected)))

        # ── Candidate rows ────────────────────────────────────────────────
        for w in self._cand_frame.winfo_children(): w.destroy()

        # Header row
        col_defs=[
            ("#",3),("SYMBOL",7),("SCORE",7),("CONF%",6),("MTF",5),
            ("SMC",5),("Q",3),("TREND",8),("4H REGIME",10),("FIB",10),
            ("RSI",5),("CHoCH",5),("SW",3),("FVG",3),("OB",3),
            ("SECTOR",12),("MARGIN",8),
        ]
        hdr=tk.Frame(self._cand_frame,bg=C["surface2"]); hdr.pack(fill="x",padx=6,pady=(6,0))
        for col,w in col_defs:
            tk.Label(hdr,text=col,bg=C["surface2"],fg=C["label"],
                     font=("Courier New",7,"bold"),width=w,anchor="w").pack(side="left",padx=2,pady=4)

        if not selected:
            tk.Label(self._cand_frame,text="  No short candidates found this cycle.",
                     bg=C["bg"],fg=C["muted"],font=F["sm"]).pack(anchor="w",padx=14,pady=20)
            tk.Label(self._cand_frame,
                     text="  Selector needs: SHORT signal ≥ trade_start, bearish SMC structure,\n"
                          "  RSI not oversold, no conflicting LONG signal.",
                     bg=C["bg"],fg=C["muted"],font=F["xs"]).pack(anchor="w",padx=14)
        else:
            for i,s in enumerate(selected):
                coin   =s.get("symbol","?")
                score  =s.get("raw_score",0)
                conf   =s.get("confidence",0)*100
                mtf    =s.get("mtf_score",0)*100
                smc_s  =s.get("smc_score",0)
                quality=s.get("smc_quality","?")
                trend  =s.get("smc_trend","?")
                r4h    =s.get("regime_4h","?")
                fib    =s.get("fib_zone","?")
                rsi    =s.get("rsi",50.0)
                choch  ="✓" if s.get("has_choch") else "·"
                sweep  ="✓" if s.get("has_sweep") else "·"
                fvg    ="✓" if s.get("has_fvg")   else "·"
                ob     ="✓" if s.get("has_ob")     else "·"
                sector =s.get("sector","?")
                margin =s.get("margin_usdt",0.0)
                color  =COIN_COLORS[i%len(COIN_COLORS)]

                # Score bar
                bar_len=int(score/ShortScorer.MAX_SCORE*12)
                score_bar="█"*bar_len+"░"*(12-bar_len)

                conf_col=C["green"] if conf>=70 else C["yellow"] if conf>=50 else C["red"]
                trend_col=C["red"] if trend=="bearish" else C["green"] if trend=="bullish" else C["muted"]
                r4h_col= (C["red"] if "BEAR" in r4h else
                          C["yellow"] if "RANGE" in r4h else
                          C["orange"] if "VOL" in r4h else C["muted"])
                fib_col= (C["red"] if fib=="OVERBOUGHT" else
                          C["yellow"] if fib in ("GOLDEN","PULLBACK") else C["muted"])
                rsi_col= (C["red"] if rsi>70 else C["yellow"] if rsi>60 else C["muted"])
                q_col  = {"A":C["green"],"B":C["yellow"],"C":C["red"]}.get(quality,C["muted"])

                bg2=C["surface"] if i%2==0 else C["surface2"]
                row=tk.Frame(self._cand_frame,bg=bg2,cursor="hand2")
                row.pack(fill="x",padx=6,pady=1)
                tk.Frame(row,bg=color,width=3).pack(side="left",fill="y")

                for val,w,col,bold in [
                    (f"#{i+1}",3,color,True),
                    (coin,7,color,True),
                    (f"{score:.1f}[{score_bar}]",14,conf_col,False),
                    (f"{conf:.0f}%",6,conf_col,False),
                    (f"{mtf:.0f}%",5,C["cyan"],False),
                    (str(smc_s),5,C["purple"] if smc_s>=6 else C["muted"],False),
                    (quality,3,q_col,True),
                    (trend[:7],8,trend_col,False),
                    (r4h[:9],10,r4h_col,False),
                    (fib[:9],10,fib_col,False),
                    (f"{rsi:.0f}",5,rsi_col,False),
                    (choch,5,C["yellow"],False),
                    (sweep,3,C["yellow"],False),
                    (fvg,3,C["cyan"],False),
                    (ob,3,C["orange"],False),
                    (sector[:11],12,C["muted"],False),
                    (f"${margin:.2f}" if margin>0 else "—",8,C["text"],False),
                ]:
                    font=("Courier New",8,"bold") if bold else ("Courier New",8)
                    tk.Label(row,text=val,bg=bg2,fg=col,font=font,
                             width=w,anchor="w").pack(side="left",padx=2,pady=4)

                # Breakdown tooltip on hover
                breakdown=s.get("breakdown",{})
                if breakdown:
                    bd_str=", ".join(f"{k}:{v:+.1f}" for k,v in sorted(
                        breakdown.items(),key=lambda x: -abs(x[1])))
                    tk.Label(row,text=bd_str,bg=bg2,fg=C["muted"],
                             font=("Courier New",6),anchor="w").pack(side="left",padx=4,fill="x")

                # Click → open chart
                def _open_chart(c=coin, cl=color):
                    client=self._hub._client
                    if client:
                        FuturesCandlestickChart(self._hub,c,cl,client,self._hub._settings)
                row.bind("<Button-1>",lambda e,f=_open_chart: f())
                for child in row.winfo_children():
                    child.bind("<Button-1>",lambda e,f=_open_chart: f())
                # Hover highlight
                def _hl_on(e,r=row,b=bg2):  r.config(bg=C["surface2"])
                def _hl_off(e,r=row,b=bg2): r.config(bg=b)
                row.bind("<Enter>",_hl_on); row.bind("<Leave>",_hl_off)

        # ── Rotation log ──────────────────────────────────────────────────
        for w in self._rot_inner.winfo_children(): w.destroy()
        ACTION_COLORS={
            "KEEP":       C["muted"],
            "NEW_ENTRY":  C["green"],
            "ROTATE_OUT": C["orange"],
            "EXIT":       C["red"],
            "EXIT_DECAY": C["red"],
        }
        ACTION_ICONS={
            "KEEP":       "●",
            "NEW_ENTRY":  "◆",
            "ROTATE_OUT": "↙",
            "EXIT":       "✗",
            "EXIT_DECAY": "↘",
        }
        for d in reversed(decisions[-30:]):
            action=d.get("action","?")
            sym   =d.get("symbol","?")
            reason=d.get("reason","")
            score =d.get("score",0)
            col   =ACTION_COLORS.get(action,C["muted"])
            icon  =ACTION_ICONS.get(action,"·")
            row=tk.Frame(self._rot_inner,bg=C["surface"]); row.pack(fill="x",pady=1)
            tk.Label(row,text=icon,bg=C["surface"],fg=col,
                     font=("Courier New",9,"bold"),width=2).pack(side="left",padx=(6,2),pady=3)
            tk.Label(row,text=f"{sym:<6}",bg=C["surface"],fg=col,
                     font=("Courier New",8,"bold")).pack(side="left")
            tk.Label(row,text=f" {action:<14}",bg=C["surface"],fg=col,
                     font=("Courier New",8)).pack(side="left")
            tk.Label(row,text=reason[:36],bg=C["surface"],fg=C["muted"],
                     font=("Courier New",7),anchor="w").pack(side="left",fill="x")
            _hairline(self._rot_inner,C["border"]).pack(fill="x")

        if not decisions:
            tk.Label(self._rot_inner,text="  No rotation decisions yet.\n  Run first scan.",
                     bg=C["surface"],fg=C["muted"],font=F["xs"]).pack(anchor="w",padx=8,pady=12)

        self._rot_canvas.update_idletasks()
        self._rot_canvas.yview_moveto(0)

        # ── Rejected list ─────────────────────────────────────────────────
        if rejected:
            rej_parts=[f"{r['symbol']}({r['reason'][:30]})" for r in rejected[:8]]
            self._rejected_lbl.config(text="  ".join(rej_parts))
        else:
            self._rejected_lbl.config(text="None filtered")

        # Auto-refresh
        if self._after_id:
            try: self.after_cancel(self._after_id)
            except: pass
        self._after_id=self.after(10000,self.refresh)

    def _on_close(self):
        if self._after_id:
            try: self.after_cancel(self._after_id)
            except: pass
        self.destroy()

    # Need ShortScorer.MAX_SCORE accessible — import here
    @property
    def ShortScorer(self):
        try:
            from pt_futures_selector import ShortScorer
            return ShortScorer
        except: return type("S",(),{"MAX_SCORE":20.0})()


# Add MAX_SCORE reference needed by dashboard
try:
    from pt_futures_selector import ShortScorer
except Exception:
    class ShortScorer:  # type: ignore
        MAX_SCORE = 20.0


# ─────────────────────────────────────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    app=FuturesHub()
    app.mainloop()
