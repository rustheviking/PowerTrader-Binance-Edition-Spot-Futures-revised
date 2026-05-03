"""
pt_console.py -- PowerTrader Binance Edition
Institutional terminal dashboard for PowerShell.

Replaces the raw print() flood with a clean, structured,
color-coded dashboard that refreshes in-place -- similar to
professional trading terminals.

Usage: imported by pt_trader.py and pt_hub.py launcher.
"""

from __future__ import annotations

import os
import sys
import time
import threading
import json
from pathlib import Path
from collections import deque
from typing import Optional

# Force UTF-8 on Windows
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# ---------------------------------------------------------------------------
# ANSI color codes (work in Windows Terminal / modern PowerShell)
# ---------------------------------------------------------------------------

class C:
    RESET    = "\033[0m"
    BOLD     = "\033[1m"
    DIM      = "\033[2m"

    # Foreground
    BLACK    = "\033[30m"
    RED      = "\033[31m"
    GREEN    = "\033[32m"
    YELLOW   = "\033[33m"
    BLUE     = "\033[34m"
    MAGENTA  = "\033[35m"
    CYAN     = "\033[36m"
    WHITE    = "\033[37m"

    # Bright
    BRED     = "\033[91m"
    BGREEN   = "\033[92m"
    BYELLOW  = "\033[93m"
    BBLUE    = "\033[94m"
    BMAGENTA = "\033[95m"
    BCYAN    = "\033[96m"
    BWHITE   = "\033[97m"

    # Background
    BG_BLACK  = "\033[40m"
    BG_GREEN  = "\033[42m"
    BG_YELLOW = "\033[43m"
    BG_BLUE   = "\033[44m"
    BG_RED    = "\033[41m"
    BG_CYAN   = "\033[46m"

    @staticmethod
    def fg(r, g, b):
        return f"\033[38;2;{r};{g};{b}m"

    @staticmethod
    def bg(r, g, b):
        return f"\033[48;2;{r};{g};{b}m"


# Coin brand colors
COIN_COLORS = {
    "BTC": C.fg(247, 147, 26),   # BTC orange
    "ETH": C.fg(98,  126, 234),  # ETH blue
    "BNB": C.fg(243, 186, 47),   # BNB gold
}

def coin_col(coin: str) -> str:
    return COIN_COLORS.get(coin, C.BWHITE)


# ---------------------------------------------------------------------------
# Terminal control
# ---------------------------------------------------------------------------

def _clear():
    os.system("cls" if os.name == "nt" else "clear")


def _move(row: int, col: int = 1):
    sys.stdout.write(f"\033[{row};{col}H")


def _clr_line():
    sys.stdout.write("\033[2K")


def _hide_cursor():
    sys.stdout.write("\033[?25l")


def _show_cursor():
    sys.stdout.write("\033[?25h")


def _flush():
    sys.stdout.flush()


def _width() -> int:
    try:
        return os.get_terminal_size().columns
    except Exception:
        return 100


# ---------------------------------------------------------------------------
# Dashboard state (shared, thread-safe via lock)
# ---------------------------------------------------------------------------

class DashState:
    def __init__(self):
        self._lock         = threading.Lock()
        self.balance       = 0.0
        self.deployed      = 0.0
        self.coins         : list  = []
        self.positions     : dict  = {}   # coin -> {in_trade, avg, pnl, dca}
        self.signals       : dict  = {}   # coin -> {long, short, rsi, smc_score}
        self.regime        : dict  = {}   # coin -> {regime_4h, bias}
        self.logs          = deque(maxlen=12)
        self.errors        = deque(maxlen=5)
        self.last_trade    : str   = ""
        self.engine_status : str   = "RUNNING"
        self.thinker_ready : bool  = False
        self.poll_count    : int   = 0
        self.start_time    : float = time.time()
        self.entry_checks  : dict  = {}   # coin -> last entry check line
        self.oc_warnings   : dict  = {}   # coin -> warning msg
        self.smc           : dict  = {}   # coin -> {score, trend, quality}
        self.today_pnl     : float = 0.0

    def update(self, **kwargs):
        with self._lock:
            for k, v in kwargs.items():
                setattr(self, k, v)

    def log(self, msg: str, level: str = "info"):
        ts  = time.strftime("%H:%M:%S")
        with self._lock:
            self.logs.appendleft((ts, level, msg[:72]))

    def err(self, msg: str):
        ts = time.strftime("%H:%M:%S")
        with self._lock:
            self.errors.appendleft((ts, msg[:72]))

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "balance":       self.balance,
                "deployed":      self.deployed,
                "coins":         list(self.coins),
                "positions":     dict(self.positions),
                "signals":       dict(self.signals),
                "regime":        dict(self.regime),
                "logs":          list(self.logs),
                "errors":        list(self.errors),
                "last_trade":    self.last_trade,
                "engine_status": self.engine_status,
                "thinker_ready": self.thinker_ready,
                "poll_count":    self.poll_count,
                "start_time":    self.start_time,
                "entry_checks":  dict(self.entry_checks),
                "oc_warnings":   dict(self.oc_warnings),
                "smc":           dict(self.smc),
                "today_pnl":     self.today_pnl,
            }


# Global singleton
_state = DashState()


def get_state() -> DashState:
    return _state


# ---------------------------------------------------------------------------
# Rendering helpers
# ---------------------------------------------------------------------------

def _bar(val: float, max_val: float, width: int = 10,
         full_col: str = C.BGREEN, empty_col: str = C.DIM) -> str:
    filled = int(round(val / max(max_val, 0.001) * width))
    filled = max(0, min(width, filled))
    return (full_col + "#" * filled +
            empty_col + "." * (width - filled) + C.RESET)


def _sep(char: str = "-", width: int = 0, col: str = C.DIM) -> str:
    w = width or _width()
    return col + char * w + C.RESET


def _label(text: str, width: int = 18) -> str:
    return C.DIM + f"{text:<{width}}" + C.RESET


def _val(text: str, col: str = C.BWHITE) -> str:
    return col + str(text) + C.RESET


def _status_dot(ok: bool) -> str:
    return (C.BGREEN + "*" if ok else C.BRED + "*") + C.RESET


def _pnl_col(pnl: float) -> str:
    return C.BGREEN if pnl >= 0 else C.BRED


def _regime_col(regime: str) -> str:
    r = regime.upper()
    if "BULL" in r:   return C.BGREEN
    if "BEAR" in r:   return C.BRED
    if "VOLAT" in r:  return C.BYELLOW
    if "RANGE" in r:  return C.BCYAN
    return C.DIM


def _smc_col(score: int) -> str:
    if score >= 7: return C.BGREEN
    if score >= 4: return C.BYELLOW
    return C.BRED


def _uptime() -> str:
    elapsed = int(time.time() - _state.start_time)
    h, rem  = divmod(elapsed, 3600)
    m, s    = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


# ---------------------------------------------------------------------------
# Dashboard renderer
# ---------------------------------------------------------------------------

def _write_to_console(text: str):
    """Write using WriteConsoleW -- works in pipes, no encoding issues."""
    if os.name == "nt":
        try:
            import ctypes
            k32     = ctypes.windll.kernel32
            handle  = k32.GetStdHandle(-11)
            buf     = ctypes.create_unicode_buffer(text + "\n")
            written = ctypes.c_ulong(0)
            if k32.WriteConsoleW(handle, buf, len(buf)-1,
                                  ctypes.byref(written), None):
                return
        except Exception:
            pass
    try:
        safe = text.encode("ascii", errors="replace").decode("ascii")
        print(safe, flush=True)
    except Exception:
        pass


def _clear_console():
    """Clear via ANSI sequence."""
    if os.name == "nt":
        try:
            import ctypes
            k32    = ctypes.windll.kernel32
            handle = k32.GetStdHandle(-11)
            coord  = ctypes.c_uint32(0)
            k32.SetConsoleCursorPosition(handle, coord)
            buf = ctypes.create_unicode_buffer("\033[2J\033[H")
            wr  = ctypes.c_ulong(0)
            k32.WriteConsoleW(handle, buf, len(buf)-1, ctypes.byref(wr), None)
            return
        except Exception:
            pass
    os.system("cls" if os.name == "nt" else "clear")


def render(s: dict):
    """Render the full dashboard to stdout (clear + rewrite)."""
    w   = _width()
    out = []

    def line(text: str = ""):
        out.append(text)

    # -- HEADER ------------------------------------------------------------
    line()
    title = (C.bg(0,20,40) + C.BWHITE + C.BOLD +
             "  PowerTrader  //  Binance Elite v2  " +
             C.DIM + f"  uptime {_uptime()}  " +
             C.RESET)
    ts_str = C.DIM + time.strftime("  %Y-%m-%d  %H:%M:%S") + C.RESET
    line(title + ts_str)
    line(C.fg(0,60,120) + "-" * w + C.RESET)

    # -- SYSTEM STATUS -----------------------------------------------------
    thinker_ok = s["thinker_ready"]
    engine_col = C.BGREEN if s["engine_status"] == "RUNNING" else C.BRED
    bal        = s["balance"]
    dep        = s["deployed"]
    dep_pct    = dep / max(bal + dep, 0.001) * 100

    thinker_str = C.BGREEN + "READY" if thinker_ok else C.BYELLOW + "WAITING"
    line(
        C.DIM + "  BROKER " + C.RESET + C.BCYAN + "Binance LIVE" + C.RESET +
        C.DIM + "   ENGINE " + C.RESET + engine_col + s["engine_status"] + C.RESET +
        C.DIM + "   THINKER " + C.RESET + thinker_str + C.RESET +
        C.DIM + "   POLLS " + C.RESET + C.DIM + str(s["poll_count"]) + C.RESET +
        C.DIM + "   (refresh 10s)" + C.RESET
    )
    bar_str = _bar(dep, bal + dep, 12, C.BYELLOW, C.DIM)
    line(
        C.DIM + "  BAL " + C.RESET + C.BOLD + C.BWHITE + f"${bal:,.2f}" + C.RESET +
        C.DIM + "   DEPLOYED " + C.RESET + C.BYELLOW + f"${dep:,.2f}" + C.RESET +
        "  " + bar_str + C.DIM + f" {dep_pct:.0f}%" + C.RESET +
        C.DIM + "   P/L " + C.RESET +
        _val(f"{s['today_pnl']:+.4f} USDT", _pnl_col(s["today_pnl"]))
    )
    line(_sep())

    # -- COIN MATRIX -------------------------------------------------------
    line(C.BBLUE + C.BOLD + "  COIN MATRIX" + C.RESET +
         C.DIM + f"  {len(s['coins'])} instruments" + C.RESET)
    line()

    for coin in s["coins"]:
        cc      = coin_col(coin)
        sig     = s["signals"].get(coin, {})
        pos     = s["positions"].get(coin, {})
        smc     = s["smc"].get(coin, {})
        reg     = s["regime"].get(coin, {})
        ec      = s["entry_checks"].get(coin, {})
        oc_warn = s["oc_warnings"].get(coin, "")

        long_l  = sig.get("long",  0)
        short_l = sig.get("short", 0)
        rsi     = sig.get("rsi",   50.0)
        smc_s   = smc.get("score", 0)
        smc_q   = smc.get("quality", "?")
        trend   = smc.get("trend", "?")
        regime  = reg.get("regime_4h", "?")
        bias    = reg.get("bias",      "?")

        in_trade  = pos.get("in_trade",  False)
        avg_cost  = pos.get("avg_cost",  0.0)
        pnl_pct   = pos.get("pnl_pct",  0.0)
        dca_idx   = pos.get("dca_index", 0)

        # Coin name row
        pos_str = (C.BGREEN + "IN TRADE" + C.RESET if in_trade
                   else C.DIM + "NO POSITION" + C.RESET)
        line(
            cc + C.BOLD + f"  {coin:<5}" + C.RESET +
            _label("SIGNAL L/S") +
            _val(str(long_l),  C.BGREEN if long_l >= 3 else C.DIM) +
            C.DIM + "/" + C.RESET +
            _val(str(short_l), C.BRED if short_l > 0 else C.DIM) +
            "   " +
            _label("RSI") +
            _val(f"{rsi:.1f}", C.BGREEN if rsi < 50 else C.BYELLOW if rsi < 55 else C.BRED) +
            "   " +
            _label("SMC") +
            _val(f"{smc_s}/9", _smc_col(smc_s)) +
            " [" + _bar(smc_s, 9, 9, _smc_col(smc_s), C.DIM) + "]" +
            _val(f" Q={smc_q}", C.BGREEN if smc_q == "A" else C.BYELLOW if smc_q == "B" else C.DIM) +
            "   " + pos_str
        )

        # Regime + trend row
        line(
            C.DIM + "  " + " " * 5 + C.RESET +
            _label("REGIME") +
            _val(regime, _regime_col(regime)) +
            "   " +
            _label("TREND") +
            _val(trend, C.BGREEN if trend == "bullish" else C.BRED if trend == "bearish" else C.DIM) +
            "   " +
            _label("BIAS") +
            _val(bias, C.BGREEN if bias == "bullish" else C.BRED if bias == "bearish" else C.DIM)
        )

        # Position row (if in trade)
        if in_trade and avg_cost > 0:
            pnl_c = _pnl_col(pnl_pct)
            line(
                C.DIM + "  " + " " * 5 + C.RESET +
                _label("AVG COST") + _val(f"${avg_cost:,.4f}", C.BWHITE) +
                "   " +
                _label("P/L") + _val(f"{pnl_pct:+.2f}%", pnl_c) +
                "   " +
                _label("DCA#") + _val(str(dca_idx), C.BYELLOW)
            )

        # Entry check / warning row
        if oc_warn:
            line(C.DIM + "  " + " " * 5 + C.RESET +
                 C.BRED + "  [!] " + oc_warn[:w-10] + C.RESET)
        elif ec:
            persist_ok = ec.get("persist", False)
            short_ok   = ec.get("short", 1) == 0
            rsi_ok     = ec.get("rsi_ok", False)
            gates_pass = sum([long_l >= 3, short_ok, rsi_ok, persist_ok])
            gate_col   = C.BGREEN if gates_pass >= 3 else C.BYELLOW if gates_pass >= 2 else C.DIM
            line(
                C.DIM + "  " + " " * 5 + C.RESET +
                gate_col + f"  gates {gates_pass}/4" + C.RESET +
                C.DIM + "  persist=" + C.RESET +
                _val("OK" if persist_ok else "wait", C.BGREEN if persist_ok else C.DIM) +
                C.DIM + "  short=" + C.RESET +
                _val("OK" if short_ok else "BLOCK", C.BGREEN if short_ok else C.BRED)
            )

        line(C.DIM + C.fg(0,40,60) + "  " + "-" * (w - 4) + C.RESET)

    # -- LAST TRADE --------------------------------------------------------
    if s["last_trade"]:
        line()
        line(C.BYELLOW + C.BOLD + "  LAST TRADE  " + C.RESET +
             C.BWHITE + s["last_trade"] + C.RESET)

    # -- RECENT LOGS -------------------------------------------------------
    line()
    line(C.BBLUE + C.BOLD + "  RECENT LOGS" + C.RESET)
    line(C.fg(0,60,120) + "-" * w + C.RESET)

    level_cols = {
        "info":    C.DIM,
        "ok":      C.BGREEN,
        "warn":    C.BYELLOW,
        "error":   C.BRED,
        "trade":   C.BYELLOW + C.BOLD,
        "entry":   C.BGREEN + C.BOLD,
        "blocked": C.BRED,
        "smc":     C.BCYAN,
        "regime":  C.BBLUE,
    }

    for ts, level, msg in list(s["logs"])[:10]:
        col = level_cols.get(level, C.DIM)
        tag = {
            "ok":      "[OK]    ",
            "warn":    "[WARN]  ",
            "error":   "[ERROR] ",
            "trade":   "[TRADE] ",
            "entry":   "[ENTRY] ",
            "blocked": "[BLOCK] ",
            "smc":     "[SMC]   ",
            "regime":  "[MKT]   ",
        }.get(level, "[INFO]  ")
        line(C.DIM + f"  [{ts}] " + C.RESET + col + tag + msg + C.RESET)

    # -- ERRORS (if any) ---------------------------------------------------
    if s["errors"]:
        line()
        line(C.BRED + C.BOLD + "  WARNINGS" + C.RESET)
        for ts, msg in list(s["errors"])[:3]:
            line(C.BRED + f"  [{ts}] " + msg + C.RESET)

    # -- FOOTER ------------------------------------------------------------
    line(C.fg(0,60,120) + "-" * w + C.RESET)
    line(C.DIM +
         f"  Poll #{s['poll_count']}  |  "
         f"Press Ctrl+C to stop  |  "
         f"Signals refresh every 30s  |  "
         f"PowerTrader Elite v2" + C.RESET)

    # -- Cap lines at terminal width + write -----------------------------
    import re as _re
    _ansi = _re.compile(r"\[[0-9;]*m")
    capped = []
    for ln in out:
        visible_len = len(_ansi.sub("", ln))
        if visible_len > w:
            excess = len(ln) - visible_len   # total ANSI overhead chars
            capped.append(ln[:w + excess] + C.RESET)
        else:
            capped.append(ln)
    # Write directly to the real console (bypasses stdout pipe if any)
    _write_to_console("\n".join(capped))


# ---------------------------------------------------------------------------
# Public API -- called from pt_trader.py
# ---------------------------------------------------------------------------

def update_balance(balance: float, deployed: float = 0.0):
    _state.update(balance=balance, deployed=deployed)


def update_coins(coins: list):
    _state.update(coins=coins)


def update_signal(coin: str, long_lvl: int, short_lvl: int,
                  rsi: float, smc_score: int = 0,
                  smc_quality: str = "?", smc_trend: str = "?"):
    with _state._lock:
        _state.signals[coin] = {
            "long":    long_lvl,
            "short":   short_lvl,
            "rsi":     rsi,
        }
        _state.smc[coin] = {
            "score":   smc_score,
            "quality": smc_quality,
            "trend":   smc_trend,
        }


def update_regime(coin: str, regime_4h: str, bias: str):
    with _state._lock:
        _state.regime[coin] = {
            "regime_4h": regime_4h,
            "bias":      bias,
        }


def update_position(coin: str, in_trade: bool, avg_cost: float = 0.0,
                    pnl_pct: float = 0.0, dca_index: int = 0):
    with _state._lock:
        _state.positions[coin] = {
            "in_trade":  in_trade,
            "avg_cost":  avg_cost,
            "pnl_pct":   pnl_pct,
            "dca_index": dca_index,
        }


def update_entry_check(coin: str, long_lvl: int, short_lvl: int,
                        rsi_ok: bool, persist: bool):
    with _state._lock:
        _state.entry_checks[coin] = {
            "long":    long_lvl,
            "short":   short_lvl,
            "rsi_ok":  rsi_ok,
            "persist": persist,
        }
        _state.poll_count += 1


def set_thinker_ready(ready: bool):
    _state.update(thinker_ready=ready)


def set_engine_status(status: str):
    _state.update(engine_status=status)


def log(msg: str, level: str = "info"):
    _state.log(msg, level)


def warn(msg: str):
    _state.err(msg)


def log_trade(msg: str):
    _state.log(msg, "trade")
    with _state._lock:
        _state.last_trade = msg


def log_entry(msg: str):
    _state.log(msg, "entry")


def log_blocked(coin: str, reason: str):
    _state.log(f"{coin}: {reason}", "blocked")


def log_oc_warning(coin: str, msg: str):
    with _state._lock:
        _state.oc_warnings[coin] = msg
    _state.err(msg)


def clear_oc_warning(coin: str):
    with _state._lock:
        _state.oc_warnings.pop(coin, None)


def add_pnl(amount: float):
    with _state._lock:
        _state.today_pnl += amount


# ---------------------------------------------------------------------------
# Dashboard refresh thread
# ---------------------------------------------------------------------------

_render_thread: Optional[threading.Thread] = None
_running = False


def start_dashboard():
    """Start the auto-refresh dashboard in a background thread."""
    global _render_thread, _running
    _running = True

    # Enable color on Windows -- set UTF-8 code page + VT100
    if os.name == "nt":
        os.system("chcp 65001 > nul 2>&1")  # UTF-8 code page
        os.system("color")                    # enable VT100
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.GetStdHandle(-11)
            mode   = ctypes.c_ulong(0)
            kernel32.GetConsoleMode(handle, ctypes.byref(mode))
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
        except Exception:
            pass

    _hide_cursor()

    def _loop():
        import hashlib as _hl
        last_hash  = ""
        tick_count = 0
        while _running:
            try:
                s = _state.snapshot()
                snap_key = (
                    f"{s['balance']:.2f}" +
                    s["engine_status"] +
                    str(len(s["logs"])) +
                    str(sorted((k, v.get("in_trade", False),
                                round(v.get("pnl_pct", 0), 1))
                               for k, v in s["positions"].items()))
                )
                cur_hash = _hl.md5(snap_key.encode()).hexdigest()
                tick_count += 1
                # Render on data change OR every 3 ticks (~30s) for timestamp
                if cur_hash != last_hash or tick_count >= 3:
                    render(s)
                    last_hash  = cur_hash
                    tick_count = 0
            except Exception as e:
                try:
                    print("\r[Dashboard error]", end="", flush=True)
                except Exception:
                    pass
            time.sleep(10)   # poll every 10s
        _show_cursor()

    _render_thread = threading.Thread(target=_loop, daemon=True,
                                       name="dashboard-render")
    _render_thread.start()


def stop_dashboard():
    global _running
    _running = False
    _show_cursor()
    _clear()
