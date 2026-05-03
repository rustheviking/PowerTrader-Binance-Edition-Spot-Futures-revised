"""
pt_thinker.py — PowerTrader Binance Edition
AI signal engine.

Computes per-coin, per-timeframe LONG/SHORT levels using:
  • LSTM price-boundary predictions (from trained boundaries.json)
  • RSI(14)   — entry blocked when RSI ≥ 55
  • EMA(50)   — trend reference
  • Volume confirmation — signal +1 when volume > 1.5× average
  • MACD      — trend direction confirmation (enhancement)
  • Signal persistence — must hold for 2 consecutive polls

Writes:
  hub_data/signals.json     — per-coin LONG/SHORT levels per timeframe
  hub_data/indicators.json  — RSI / EMA / volume values for GUI display
  hub_data/runner_ready.json — handshake for pt_trader to start
  low_bound_prices.html / high_bound_prices.html — visual debugging
"""

from __future__ import annotations

import json
import os
import sys

# Force UTF-8 on Windows stdout/stderr to prevent UnicodeEncodeError with bar chars
if hasattr(sys.stdout, "reconfigure"):
    try: sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception: pass
if hasattr(sys.stderr, "reconfigure"):
    try: sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception: pass
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np

# ---------------------------------------------------------------------------
# Bootstrap path so child process can find core/ package
# ---------------------------------------------------------------------------
_ROOT = Path(__file__).parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from core.constants import (
    BASE_DIR, HUB_DIR, GUI_SETTINGS_PATH,
    LOW_BOUND_HTML_PATH, HIGH_BOUND_HTML_PATH,
    TIMEFRAMES, THINKER_POLL_SECONDS, PERSISTENCE_REQUIRED,
)
from core.settings import load_settings, coin_list, neural_dir
from core.ipc import (
    write_signals, write_runner_ready, atomic_write,
    INDICATORS_PATH,
)
from core.indicators import compute_all

# ── Elite v2 Engines ─────────────────────────────────────────────────────────
try:
    import pt_market_analyzer   as _mkt_analyzer
    import pt_risk_engine       as _risk_engine
    import pt_performance_engine as _perf_engine
    _ELITE_ENGINES = True
    print("[Thinker] Elite v2 engines loaded ✓")
except ImportError as _e:
    _ELITE_ENGINES = False
    print(f"[Thinker] Elite engines not found ({_e}) — running standard mode")


# ---------------------------------------------------------------------------
# Boundary loading
# ---------------------------------------------------------------------------

def _load_boundaries(coin: str, settings: dict) -> Optional[dict]:
    nd = neural_dir(coin, settings)
    bp = nd / "boundaries.json"
    if not bp.exists():
        print(f"[Thinker] No boundaries for {coin} — run Training first.")
        return None
    with open(bp, "r", encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------------------
# Fast rolling-window boundary updater
# ---------------------------------------------------------------------------

BOUNDARY_REFRESH_POLLS = 20   # refresh every 20 polls = 10 minutes at 30s interval
_boundary_poll_counter: dict = {}  # per-coin counter

def _refresh_boundaries_fast(client, coin: str, settings: dict) -> bool:
    """
    Lightweight boundary refresh using rolling statistical window.
    Runs every BOUNDARY_REFRESH_POLLS cycles (~10 min).
    Uses 200-candle percentile approach — no LSTM, completes in <1 second.

    Strategy:
      - Fetch last 200 x 1hr candles
      - HIGH boundary = 85th percentile of highs (resistance zone)
      - LOW  boundary = 15th percentile of lows  (support zone)
      - Blend 70% statistical + 30% LSTM-trained value (keeps LSTM signal)

    Returns True if boundaries were updated.
    """
    global _boundary_poll_counter
    _boundary_poll_counter[coin] = _boundary_poll_counter.get(coin, 0) + 1
    if _boundary_poll_counter[coin] % BOUNDARY_REFRESH_POLLS != 0:
        return False

    try:
        nd = neural_dir(coin, settings)
        bp = nd / "boundaries.json"
        if not bp.exists():
            return False

        with open(bp, "r", encoding="utf-8") as f:
            bounds = json.load(f)

        # Fetch recent candles for statistical update
        klines_1h  = client.get_klines(coin, "1h",  limit=200)
        klines_4h  = client.get_klines(coin, "4h",  limit=100)
        klines_1d  = client.get_klines(coin, "1d",  limit=60)

        def _stat_bounds(klines, pct_lo=15, pct_hi=85):
            if not klines:
                return None, None
            highs = [float(k[2]) for k in klines]
            lows  = [float(k[3]) for k in klines]
            hi = float(np.percentile(highs, pct_hi))
            lo = float(np.percentile(lows,  pct_lo))
            return lo, hi

        def _blend(stat_val, lstm_val, stat_weight=0.4):
            """Blend statistical and LSTM values."""
            if lstm_val <= 0:
                return stat_val
            return stat_val * stat_weight + lstm_val * (1 - stat_weight)

        tf_kline_map = {
            "1hr":  klines_1h,
            "4hr":  klines_4h,
            "1day": klines_1d,
            "3day": klines_1d,
            "1wk":  klines_1d,
        }

        updated = False
        for tf_key, klines in tf_kline_map.items():
            if tf_key not in bounds:
                continue
            stat_lo, stat_hi = _stat_bounds(klines)
            if stat_lo is None:
                continue
            lstm_lo = float(bounds[tf_key].get("low",  0))
            lstm_hi = float(bounds[tf_key].get("high", 0))
            new_lo  = _blend(stat_lo, lstm_lo)
            new_hi  = _blend(stat_hi, lstm_hi)

            # Sanity: new bounds must be within 30% of current price
            cur_price = float(klines[-1][4])  # last close
            if cur_price > 0:
                if abs(new_lo - cur_price) / cur_price > 0.40:
                    new_lo = cur_price * 0.92  # fallback: 8% below current
                if abs(new_hi - cur_price) / cur_price > 0.40:
                    new_hi = cur_price * 1.08  # fallback: 8% above current

            bounds[tf_key]["low"]  = round(new_lo, 4)
            bounds[tf_key]["high"] = round(new_hi, 4)
            bounds[tf_key]["last_stat_refresh"] = time.time()
            updated = True

        if updated:
            with open(bp, "w", encoding="utf-8") as f:
                json.dump(bounds, f, indent=2)
            print(f"[Thinker] {coin}  boundaries refreshed (rolling window)")

        return updated

    except Exception as exc:
        print(f"[Thinker] {coin}  boundary refresh failed: {exc}")
        return False


# ---------------------------------------------------------------------------
# Signal computation
# ---------------------------------------------------------------------------

def _compute_signal_level(
    current_price: float,
    low_bound:     float,
    high_bound:    float,
) -> Tuple[int, int]:
    """
    Map price position within [low_bound, high_bound] to (long_level, short_level).
    Both are 0–5.  Price near low_bound → high long.  Near high_bound → high short.
    """
    if high_bound <= low_bound or current_price <= 0:
        return 0, 0

    mid   = (high_bound + low_bound) / 2
    span  = high_bound - low_bound
    pos   = max(-2.0, min(2.0, (current_price - mid) / (span / 2)))

    long_lvl  = max(0, min(5, int((-pos + 1) * 2.5)))
    short_lvl = max(0, min(5, int(( pos + 1) * 2.5)))
    return long_lvl, short_lvl


def _compute_indicators(client, coin: str, interval: str = "1h", limit: int = 120) -> dict:
    """
    Fetch recent klines and compute all indicators.
    Returns indicator dict (see core/indicators.py).
    """
    try:
        klines  = client.get_klines(coin, interval, limit=limit)
        closes  = [float(k[4]) for k in klines]
        highs   = [float(k[2]) for k in klines]
        lows    = [float(k[3]) for k in klines]
        volumes = [float(k[5]) for k in klines]
        return compute_all(closes, highs, lows, volumes)
    except Exception as exc:
        print(f"[Thinker] Indicator fetch failed for {coin}: {exc}")
        return {"rsi": 50.0, "ema": 0.0, "above_ema": False,
                "volume_ratio": 1.0, "rsi_ok": True, "vol_confirmed": False,
                "macd_bullish": False, "price": 0.0, "atr": 0.0}


# ---------------------------------------------------------------------------
# Fibonacci confirmation engine
# ---------------------------------------------------------------------------

# Cache: fib levels per coin, refreshed every N polls
_fib_cache:     dict = {}   # coin → {fib levels}
_fib_poll_ctr:  dict = {}   # coin → poll counter
FIB_REFRESH_POLLS = 10      # refresh every 10 polls (~5 min)

def _compute_fibonacci(client, coin: str) -> dict:
    """
    Compute Fibonacci retracement levels from the last 60 daily candles.
    Returns dict with keys: high, low, f236, f382, f500, f618, f786,
    zone, trend_1d, ema50_1d, ema200_1d
    """
    try:
        # 60 daily candles for swing high/low + trend
        klines_1d = client.get_klines(coin, "1d", limit=60)
        # 60 4H candles for entry zone check
        klines_4h = client.get_klines(coin, "4h", limit=60)

        if not klines_1d or not klines_4h:
            return {}

        # Swing high/low from 1D
        highs_1d  = [float(k[2]) for k in klines_1d]
        lows_1d   = [float(k[3]) for k in klines_1d]
        closes_1d = [float(k[4]) for k in klines_1d]
        swing_hi  = max(highs_1d)
        swing_lo  = min(lows_1d)
        span      = swing_hi - swing_lo

        if span <= 0:
            return {}

        # Fibonacci levels (retracement from high)
        f382 = swing_hi - span * 0.382
        f500 = swing_hi - span * 0.500
        f618 = swing_hi - span * 0.618
        f786 = swing_hi - span * 0.786

        # Dual EMA trend filter on 1D (EMA50 vs EMA200)
        def _ema(series: list, period: int) -> float:
            k = 2.0 / (period + 1)
            val = series[0]
            for p in series[1:]:
                val = p * k + val * (1 - k)
            return val

        ema50_1d  = _ema(closes_1d[-50:],  50)  if len(closes_1d) >= 50  else closes_1d[-1]
        ema200_1d = _ema(closes_1d[-200:], 200) if len(closes_1d) >= 200 else closes_1d[-1]
        trend_1d  = "bullish" if ema50_1d > ema200_1d else "bearish"

        # Current price from 4H (for zone classification)
        price_4h = float(klines_4h[-1][4])

        # Classify price zone
        if f618 <= price_4h <= f500:
            zone = "GOLDEN"      # 0.5–0.618 — ideal entry zone
        elif price_4h <= f786:
            zone = "DEEP"        # below 0.786 — DCA zone
        elif f500 < price_4h <= f382:
            zone = "PULLBACK"    # 0.382–0.5 — early pullback
        elif price_4h > swing_hi * 0.98:
            zone = "OVERBOUGHT"  # near swing high
        else:
            zone = "NEUTRAL"     # between levels

        return {
            "high":     swing_hi,
            "low":      swing_lo,
            "f382":     f382,
            "f500":     f500,
            "f618":     f618,
            "f786":     f786,
            "zone":     zone,
            "trend_1d": trend_1d,
            "ema50":    ema50_1d,
            "ema200":   ema200_1d,
            "price_4h": price_4h,
        }
    except Exception as exc:
        print(f"[Thinker/Fib] {coin}: {exc}")
        return {}


def _get_fib(client, coin: str) -> dict:
    """Return cached Fibonacci levels, refreshing every FIB_REFRESH_POLLS polls."""
    global _fib_cache, _fib_poll_ctr
    _fib_poll_ctr[coin] = _fib_poll_ctr.get(coin, 0) + 1
    if coin not in _fib_cache or _fib_poll_ctr[coin] % FIB_REFRESH_POLLS == 1:
        result = _compute_fibonacci(client, coin)
        if result:
            _fib_cache[coin] = result
            print(f"[Thinker/Fib] {coin}  zone={result.get('zone','?')}"
                  f"  trend={result.get('trend_1d','?')}"
                  f"  0.618=${result.get('f618',0):,.2f}"
                  f"  0.786=${result.get('f786',0):,.2f}")
    return _fib_cache.get(coin, {})


def _fib_confirmation(fib: dict, price: float) -> tuple[bool, str]:
    """
    Returns (confirmed: bool, reason: str).
    Confirmed = trend is bullish AND price is in golden zone or below.
    This acts as an ADDITIONAL gate on top of AI signal.
    """
    if not fib:
        return True, "fib_skip"   # no data → don't block entry

    trend = fib.get("trend_1d", "bullish")
    zone  = fib.get("zone", "NEUTRAL")

    # Trend must be bullish (EMA50 > EMA200 on 1D)
    if trend == "bearish":
        return False, f"fib_bearish_trend(EMA50<EMA200)"

    # Price must be in a supportive Fibonacci zone
    if zone in ("GOLDEN", "DEEP", "PULLBACK"):
        return True, f"fib_ok({zone})"
    elif zone == "OVERBOUGHT":
        return False, f"fib_overbought"
    else:
        # NEUTRAL — allow entry but note it
        return True, f"fib_neutral"


# ---------------------------------------------------------------------------
# Signal persistence tracker
# ---------------------------------------------------------------------------

class SignalPersistence:
    """Requires a signal to be present for N consecutive polls before acting."""

    def __init__(self, required: int = PERSISTENCE_REQUIRED):
        self.required = required
        self._counts:  Dict[str, int] = {}

    def update(self, coin: str, long_lvl: int, min_level: int) -> None:
        key = f"{coin}_long"
        if long_lvl >= min_level:
            self._counts[key] = self._counts.get(key, 0) + 1
        else:
            self._counts[key] = 0

    def is_persistent(self, coin: str) -> bool:
        return self._counts.get(f"{coin}_long", 0) >= self.required

    def count(self, coin: str) -> int:
        return self._counts.get(f"{coin}_long", 0)


# ---------------------------------------------------------------------------
# HTML boundary report
# ---------------------------------------------------------------------------

def _write_bound_html(path: Path, title: str, coins: List[str], data: dict) -> None:
    rows = ""
    for coin in coins:
        for tf, price in data.get(coin, {}).items():
            rows += (
                f"<tr><td>{coin}</td><td>{tf}</td>"
                f"<td>${price:,.4f}</td></tr>\n"
            )
    html = (
        f"<!DOCTYPE html><html><head><title>{title}</title>"
        f"<style>body{{font-family:monospace;background:#07080f;color:#c8d0e8}}"
        f"table{{border-collapse:collapse;width:100%}}"
        f"th,td{{border:1px solid #1e2240;padding:8px;text-align:left}}"
        f"th{{background:#0b0d1c}}</style></head><body>"
        f"<h2>{title}</h2><p>{time.strftime('%Y-%m-%d %H:%M:%S')}</p>"
        f"<table><tr><th>Coin</th><th>Timeframe</th><th>Price</th></tr>"
        f"{rows}</table></body></html>"
    )
    try:
        path.write_text(html, encoding="utf-8")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Smart Money Concepts (SMC) Analysis Engine
# ---------------------------------------------------------------------------

_smc_cache: dict = {}        # per-coin cached analysis
_smc_poll_ctr: dict = {}     # per-coin poll counter
SMC_REFRESH_POLLS = 8        # refresh every 8 polls (~4 min)


def _smc_major_swings(highs: list, lows: list, lb: int = 5) -> list:
    """Detect major swing highs/lows with noise filter (min 0.3% move)."""
    n = len(highs)
    swings = []
    last_p = highs[0]
    for i in range(lb, n - lb):
        h = highs[i]; lo = lows[i]
        is_sh = h  == max(highs[max(0,i-lb):i+lb+1])
        is_sl = lo == min(lows [max(0,i-lb):i+lb+1])
        if is_sh and abs(h  - last_p) / max(last_p, 0.001) >= 0.003:
            swings.append(("SH", i, h));  last_p = h
        elif is_sl and abs(lo - last_p) / max(last_p, 0.001) >= 0.003:
            swings.append(("SL", i, lo)); last_p = lo
    return swings


def _smc_structure(swings: list) -> tuple:
    """
    Detect BOS / CHoCH from major swings.
    Returns (events_list, current_trend).
    """
    events = []
    trend  = "bearish"
    last_sh = last_sl = None
    for t, idx, price in swings:
        if t == "SH":
            if last_sh and price > last_sh[1]:
                strength = (price - last_sh[1]) / last_sh[1]
                if trend == "bearish":
                    events.append(("CHOCH_BULL", idx, last_sh[1]))
                    trend = "bullish"
                else:
                    tag = "BOS_STRONG" if strength >= 0.003 else "BOS_WEAK"
                    events.append((tag + "_BULL", idx, last_sh[1]))
            last_sh = (idx, price)
        else:
            if last_sl and price < last_sl[1]:
                strength = (last_sl[1] - price) / last_sl[1]
                if trend == "bullish":
                    events.append(("CHOCH_BEAR", idx, last_sl[1]))
                    trend = "bearish"
                else:
                    tag = "BOS_STRONG" if strength >= 0.003 else "BOS_WEAK"
                    events.append((tag + "_BEAR", idx, last_sl[1]))
            last_sl = (idx, price)
    return events, trend


def _smc_sweeps(highs: list, lows: list, closes: list) -> list:
    """Detect liquidity sweeps: wick past prev high/low, close back inside."""
    sweeps = []
    for i in range(3, len(highs)):
        if highs[i] > highs[i-1] and closes[i] < highs[i-1]:
            if (highs[i] - highs[i-1]) / highs[i-1] >= 0.001:
                sweeps.append(("SW_HIGH", i, highs[i]))
        if lows[i] < lows[i-1] and closes[i] > lows[i-1]:
            if (lows[i-1] - lows[i]) / lows[i-1] >= 0.001:
                sweeps.append(("SW_LOW", i, lows[i]))
    return sweeps


def _smc_fvg(highs: list, lows: list, min_gap: float = 0.001) -> list:
    """Detect Fair Value Gaps (3-candle imbalances)."""
    fvgs = []
    for i in range(2, len(highs)):
        mid = (highs[i] + lows[i-2]) / 2 or 1.0
        # Bullish FVG
        if highs[i-2] < lows[i]:
            if (lows[i] - highs[i-2]) / mid >= min_gap:
                fvgs.append(("BULL_FVG", i-2, highs[i-2], lows[i]))
        # Bearish FVG
        if lows[i-2] > highs[i]:
            if (lows[i-2] - highs[i]) / mid >= min_gap:
                fvgs.append(("BEAR_FVG", i-2, highs[i], lows[i-2]))
    # Keep only recent UNFILLED (not revisited)
    result = []
    for fvg_type, fi, g_lo, g_hi in fvgs[-20:]:
        filled = False
        for j in range(fi+3, len(highs)):
            if fvg_type == "BULL_FVG" and lows[j] <= g_lo:
                filled = True; break
            if fvg_type == "BEAR_FVG" and highs[j] >= g_hi:
                filled = True; break
        if not filled:
            result.append((fvg_type, fi, g_lo, g_hi))
    return result[-6:]


def _smc_order_blocks(highs: list, lows: list, opens: list, closes: list) -> list:
    """Detect order blocks: last opposing candle before strong impulse."""
    obs = []
    for i in range(1, len(closes)-1):
        impulse_up   = (closes[i+1] - opens[i+1]) / opens[i+1]
        impulse_down = (opens[i+1] - closes[i+1]) / opens[i+1]
        # Bullish OB: red candle before strong green
        if closes[i] < opens[i] and impulse_up >= 0.003:
            obs.append(("BULL_OB", i, lows[i], highs[i]))
        # Bearish OB: green candle before strong red
        if closes[i] > opens[i] and impulse_down >= 0.003:
            obs.append(("BEAR_OB", i, lows[i], highs[i]))
    # Deduplicate by price proximity
    seen, clean = [], []
    for ob in reversed(obs):
        mid = (ob[2] + ob[3]) / 2
        if not any(abs(mid - s) / s < 0.005 for s in seen):
            seen.append(mid); clean.append(ob)
    return list(reversed(clean))[-6:]


def _compute_smc(client, coin: str) -> dict:
    """
    Full SMC analysis on 4H candles.
    Returns a rich dict used by entry_ok logic and stored in indicators.
    """
    global _smc_cache, _smc_poll_ctr
    _smc_poll_ctr[coin] = _smc_poll_ctr.get(coin, 0) + 1
    if coin in _smc_cache and _smc_poll_ctr[coin] % SMC_REFRESH_POLLS != 1:
        return _smc_cache[coin]

    try:
        klines = client.get_klines(coin, "4h", limit=100)
        if not klines or len(klines) < 10:
            return {}

        highs  = [float(k[2]) for k in klines]
        lows   = [float(k[3]) for k in klines]
        opens  = [float(k[1]) for k in klines]
        closes = [float(k[4]) for k in klines]
        price  = closes[-1]
        n      = len(klines)

        swings            = _smc_major_swings(highs, lows)
        struct_events, trend = _smc_structure(swings)
        sweep_list        = _smc_sweeps(highs, lows, closes)
        fvg_list          = _smc_fvg(highs, lows)
        ob_list           = _smc_order_blocks(highs, lows, opens, closes)

        # ── Confluence scoring ──────────────────────────────────────────
        # Each factor adds points. Score ≥ threshold = high-probability entry
        score     = 0
        factors   = []
        blockers  = []

        # 1. Trend structure: must be bullish (BOS or CHoCH recently confirmed)
        recent_bull = [e for e in struct_events[-6:]
                       if "BULL" in e[0]]
        if trend == "bullish":
            score += 2; factors.append("trend=bullish(+2)")
        elif recent_bull:
            score += 1; factors.append("recent_bull_event(+1)")
        else:
            blockers.append("no_bullish_structure")

        # 2. CHoCH recently = trend just flipped = higher conviction
        recent_choch = [e for e in struct_events[-4:] if "CHOCH_BULL" in e[0]]
        if recent_choch:
            score += 2; factors.append("CHoCH_bullish(+2)")

        # 3. Bullish sweep near current price (stop hunt → reversal)
        recent_sweeps = [s for s in sweep_list[-5:] if s[0] == "SW_LOW"]
        if recent_sweeps:
            last_sw = recent_sweeps[-1]
            sw_dist = abs(price - last_sw[2]) / price
            if sw_dist < 0.03:   # sweep within 3%
                score += 2; factors.append(f"SW_LOW_nearby({sw_dist*100:.1f}%)(+2)")
            elif sw_dist < 0.06:
                score += 1; factors.append(f"SW_LOW_recent({sw_dist*100:.1f}%)(+1)")

        # 4. Bullish FVG below current price (unfilled gap = magnet)
        bull_fvgs = [(t,fi,lo,hi) for t,fi,lo,hi in fvg_list if t == "BULL_FVG"]
        if bull_fvgs:
            # Nearest unfilled bullish FVG below price
            below = [(t,fi,lo,hi) for t,fi,lo,hi in bull_fvgs if hi < price]
            if below:
                nearest = max(below, key=lambda x: x[3])  # highest gap below price
                fvg_dist = (price - nearest[3]) / price
                if fvg_dist < 0.02:   # within 2%
                    score += 2; factors.append(f"in_BULL_FVG({fvg_dist*100:.1f}%)(+2)")
                elif fvg_dist < 0.05:
                    score += 1; factors.append(f"near_BULL_FVG({fvg_dist*100:.1f}%)(+1)")

        # 5. Bullish Order Block near current price
        bull_obs = [(t,i,lo,hi) for t,i,lo,hi in ob_list if t == "BULL_OB"]
        if bull_obs:
            nearby_ob = [(t,i,lo,hi) for t,i,lo,hi in bull_obs
                         if lo <= price <= hi * 1.02]
            if nearby_ob:
                score += 2; factors.append("price_in_BULL_OB(+2)")
            else:
                close_ob = [(t,i,lo,hi) for t,i,lo,hi in bull_obs
                            if abs(price - (lo+hi)/2) / price < 0.04]
                if close_ob:
                    score += 1; factors.append("near_BULL_OB(+1)")

        # ── Bearish blockers ─────────────────────────────────────────────
        # If a bearish sweep just happened at current price → don't buy
        bear_sweeps_now = [s for s in sweep_list[-3:] if s[0] == "SW_HIGH"
                           and abs(price - s[2]) / price < 0.02]
        if bear_sweeps_now:
            blockers.append("bearish_sweep_at_price")
            score -= 2

        # If inside a bearish FVG (supply zone) → caution
        bear_fvgs_here = [(t,fi,lo,hi) for t,fi,lo,hi in fvg_list
                          if t == "BEAR_FVG" and lo <= price <= hi]
        if bear_fvgs_here:
            blockers.append("inside_BEAR_FVG")
            score -= 1

        # ── Signal quality grading ───────────────────────────────────────
        choch_strength = 0.0
        sweep_strength = 0.0
        fvg_strength   = 0.0

        if recent_choch:
            try:
                ci  = recent_choch[-1][1]
                cp  = recent_choch[-1][2]
                rng = max(highs[-20:]) - min(lows[-20:]) if len(highs) >= 20 else 1.0
                choch_strength = abs(closes[min(ci, len(closes)-1)] - cp) / max(rng, 0.001)
            except Exception:
                choch_strength = 0.0

        if recent_sweeps:
            try:
                si = recent_sweeps[-1][1]
                if 0 < si < len(highs):
                    candle = max(highs[si] - lows[si], 0.001)
                    body   = abs(closes[si] - opens[si])
                    wick   = max(candle - body, 0.0)
                    sweep_strength = wick / candle
            except Exception:
                sweep_strength = 0.0

        if bull_fvgs:
            try:
                _, _fi, g_lo, g_hi = bull_fvgs[-1]
                mid = (g_lo + g_hi) / 2 or 1.0
                fvg_strength = (g_hi - g_lo) / mid
            except Exception:
                fvg_strength = 0.0

        if choch_strength > 0.3 and sweep_strength > 0.5:
            q_grade = "A"
        elif choch_strength > 0.1 or sweep_strength > 0.2:
            q_grade = "B"
        else:
            q_grade = "C"

        signal_quality = {
            "grade":          q_grade,
            "choch_strength": round(choch_strength, 4),
            "sweep_strength": round(sweep_strength, 4),
            "fvg_strength":   round(fvg_strength,   4),
        }

        # Grade A: +1 bonus | Grade C: -1 penalty
        if q_grade == "A":
            score += 1; factors.append("quality=A(+1)")
        elif q_grade == "C" and score > 0:
            score -= 1; factors.append("quality=C(-1)")
        score = max(0, score)

        # ── Final result ─────────────────────────────────────────────────
        smc_result = {
            "score":          score,
            "max_score":      9,
            "factors":        factors,
            "blockers":       blockers,
            "trend":          trend,
            "has_choch":      bool(recent_choch),
            "has_sweep":      bool(recent_sweeps),
            "has_bull_fvg":   bool(bull_fvgs),
            "has_bull_ob":    bool(bull_obs),
            "struct_events":  len(struct_events),
            "signal_quality": signal_quality,
        }

        _smc_cache[coin] = smc_result
        score_bar = "█" * min(score, 9) + "░" * max(0, 9 - score)
        print(
            f"[SMC/{coin}] score={score}/9  [{score_bar}]  "
            f"trend={trend}  "
            f"factors: {', '.join(factors) or 'none'}  "
            f"blockers: {', '.join(blockers) or 'none'}"
        )
        return smc_result

    except Exception as exc:
        print(f"[SMC/{coin}] analysis failed: {exc}")
        return {}


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

def run(client) -> None:
    print("[Thinker] Starting signal engine …")
    write_runner_ready(False, "starting")

    persistence = SignalPersistence()
    settings    = load_settings()
    coins       = coin_list(settings)

    print(f"[Thinker] Monitoring: {', '.join(coins)}")

    while True:
        try:
            settings     = load_settings()
            coins        = coin_list(settings)
            trade_start  = int(settings.get("trade_start_level", 3))

            signals:    dict = {}
            indicators: dict = {}
            low_data:   dict = {}
            high_data:  dict = {}

            ready_coins = []

            for coin in coins:
                # Fast rolling-window boundary update (every 10 min, <1 sec)
                _refresh_boundaries_fast(client, coin, settings)

                # Fibonacci levels (cached, refreshed every ~5 min)
                fib = _get_fib(client, coin)

                # Smart Money Concepts analysis (cached, refreshed every ~4 min)
                smc = _compute_smc(client, coin)

                # ── Elite v2: Market regime + HTF bias ───────────────────
                mkt = {}
                if _ELITE_ENGINES:
                    try:
                        mkt = _mkt_analyzer.analyze(client, coin)
                    except Exception as _me:
                        print(f"[Thinker] MarketAnalyzer error: {_me}")

                # ── Elite v2: Adaptive weighted score ────────────────────
                if _ELITE_ENGINES:
                    try:
                        signal_map = {
                            "choch":  smc.get("has_choch", False),
                            "sweep":  smc.get("has_sweep", False),
                            "fvg":    smc.get("has_bull_fvg", False),
                            "ob":     smc.get("has_bull_ob", False),
                            "trend":  mkt.get("bias") == "bullish",
                            "fib618": fib.get("zone") in ("GOLDEN", "PULLBACK"),
                            "volume": ind.get("vol_confirmed", False),
                            "macd":   ind.get("macd_bullish", False),
                        }
                        w_score, w_max, w_norm, w_breakdown = _perf_engine.compute_score(signal_map)
                        smc["adaptive_score"]     = w_score
                        smc["adaptive_norm"]      = w_norm
                        smc["weight_breakdown"]   = w_breakdown
                    except Exception as _we:
                        print(f"[Thinker] PerfEngine score error: {_we}")

                bounds = _load_boundaries(coin, settings)
                if bounds is None:
                    signals[coin]    = {tf: (0, 0) for tf in TIMEFRAMES}
                    indicators[coin] = _compute_indicators(client, coin)
                    continue

                ind = _compute_indicators(client, coin)
                indicators[coin] = ind
                signals[coin]    = {}
                low_data[coin]   = {}
                high_data[coin]  = {}

                for tf_name, tf_str in TIMEFRAMES.items():
                    tf_bounds = bounds.get(tf_name)
                    if not tf_bounds:
                        signals[coin][tf_name] = (0, 0)
                        continue

                    lb = float(tf_bounds.get("low",  0))
                    hb = float(tf_bounds.get("high", 0))
                    low_data[coin][tf_name]  = lb
                    high_data[coin][tf_name] = hb

                    price = ind.get("price", 0.0)
                    if price <= 0:
                        try:
                            price = client.get_price(coin)
                            ind["price"] = price
                        except Exception:
                            pass

                    long_lvl, short_lvl = _compute_signal_level(price, lb, hb)

                    # Volume boost: strong volume raises LONG signal by 1
                    if ind.get("vol_confirmed") and long_lvl > 0:
                        long_lvl = min(5, long_lvl + 1)

                    # MACD boost: MACD bullish crossover boosts LONG by 1
                    if ind.get("macd_bullish") and long_lvl > 0:
                        long_lvl = min(5, long_lvl + 1)

                    # Fibonacci boost: price in golden zone adds +1 to LONG
                    fib_zone = fib.get("zone", "NEUTRAL")
                    if fib_zone == "GOLDEN" and long_lvl > 0:
                        long_lvl = min(5, long_lvl + 1)

                    # SMC boost: high confluence score boosts signal
                    smc_score = smc.get("score", 0)
                    if smc_score >= 6 and long_lvl > 0:
                        long_lvl = min(5, long_lvl + 2)   # strong confluence: +2
                    elif smc_score >= 4 and long_lvl > 0:
                        long_lvl = min(5, long_lvl + 1)   # decent confluence: +1

                    signals[coin][tf_name] = (long_lvl, short_lvl)

                # Aggregate max long / max short across timeframes
                max_long  = max(v[0] for v in signals[coin].values() if isinstance(v, tuple))
                max_short = max(v[1] for v in signals[coin].values() if isinstance(v, tuple))

                # ── Elite v2: Adaptive weighted score (ind is defined here) ──
                if _ELITE_ENGINES:
                    try:
                        signal_map = {
                            "choch":  smc.get("has_choch",    False),
                            "sweep":  smc.get("has_sweep",    False),
                            "fvg":    smc.get("has_bull_fvg", False),
                            "ob":     smc.get("has_bull_ob",  False),
                            "trend":  mkt.get("bias") == "bullish",
                            "fib618": fib.get("zone") in ("GOLDEN", "PULLBACK"),
                            "volume": ind.get("vol_confirmed", False),
                            "macd":   ind.get("macd_bullish",  False),
                        }
                        w_score, w_max, w_norm, w_breakdown = _perf_engine.compute_score(signal_map)
                        smc["adaptive_score"]   = w_score
                        smc["adaptive_norm"]    = w_norm
                        smc["weight_breakdown"] = w_breakdown
                    except Exception as _we:
                        print(f"[Thinker] PerfEngine score error: {_we}")

                # Signal persistence
                persistence.update(coin, max_long, trade_start)
                persistent = persistence.is_persistent(coin)
                indicators[coin]["signal_persistent"] = persistent
                indicators[coin]["persistence_count"] = persistence.count(coin)

                # Fibonacci confirmation gate
                fib_ok, fib_reason = _fib_confirmation(fib, price)

                # Store fib info in indicators for GUI display
                indicators[coin]["fib_zone"]    = fib.get("zone", "N/A")
                indicators[coin]["fib_trend"]   = fib.get("trend_1d", "N/A")
                indicators[coin]["fib_ok"]      = fib_ok
                indicators[coin]["fib_reason"]  = fib_reason
                indicators[coin]["fib_f618"]    = fib.get("f618", 0.0)
                indicators[coin]["fib_f786"]    = fib.get("f786", 0.0)

                indicators[coin]["smc_score"]      = smc.get("score", 0)
                indicators[coin]["smc_trend"]      = smc.get("trend", "N/A")
                indicators[coin]["smc_choch"]      = smc.get("has_choch", False)
                indicators[coin]["smc_sweep"]      = smc.get("has_sweep", False)
                indicators[coin]["smc_fvg"]        = smc.get("has_bull_fvg", False)
                indicators[coin]["smc_ob"]         = smc.get("has_bull_ob", False)
                indicators[coin]["smc_factors"]    = ", ".join(smc.get("factors", []))
                indicators[coin]["smc_adaptive"]   = round(smc.get("adaptive_norm", 0), 3)
                # Market regime indicators (use mkt which is always set above)
                indicators[coin]["regime_1d"]      = mkt.get("regime_1d", {}).get("regime", "N/A")
                indicators[coin]["regime_4h"]      = mkt.get("regime_4h", {}).get("regime", "N/A")
                indicators[coin]["htf_bias"]       = mkt.get("bias", "N/A")
                indicators[coin]["htf_aligned"]    = mkt.get("aligned", False)

                rsi_ok = ind.get("rsi_ok", True)

                smc_score    = smc.get("score", 0)
                smc_blockers = smc.get("blockers", [])
                smc_ok       = (smc_score >= 3 or not smc)

                # ── Elite v2: Market regime + risk gates (always initialized) ──
                regime_ok      = True    # safe default
                regime_str     = "N/A"
                risk_ok        = True    # safe default
                blockers_extra = []

                if _ELITE_ENGINES:
                    try:
                        if mkt:
                            regime_ok   = mkt.get("allow_long", True)
                            regime_str  = mkt.get("regime_4h", {}).get("regime", "?")
                            if mkt.get("bias", "neutral") == "bearish":
                                regime_ok = False
                            # Apply stability multiplier — unstable regime reduces score
                            stab_mult = mkt.get("conf_stab_mult", 1.0)
                            if stab_mult < 1.0 and smc_score > 0:
                                if smc_score * stab_mult < 3:
                                    regime_ok = False
                    except Exception as _rme:
                        print(f"[Thinker] regime gate error: {_rme}")
                    try:
                        rs = _risk_engine.get_risk_status()
                        if rs.get("paused"):
                            risk_ok = False
                            blockers_extra = [f"RISK_PAUSED({rs.get('pause_reason','')[:40]})"]
                    except Exception as _rke:
                        print(f"[Thinker] risk gate error: {_rke}")

                # Store regime_ok + quality grade AFTER computed
                indicators[coin]["regime_ok"]   = regime_ok
                indicators[coin]["regime_str"]  = regime_str
                indicators[coin]["smc_quality"] = smc.get("signal_quality", {}).get("grade", "?")
                indicators[coin]["stab_mult"]   = mkt.get("conf_stab_mult", 1.0) if mkt else 1.0

                # Use adaptive score if available
                if _ELITE_ENGINES and smc.get("adaptive_norm", 0) > 0:
                    effective_score = smc["adaptive_norm"]
                    smc_ok = effective_score >= 0.30
                else:
                    effective_score = smc_score / 9.0

                # Flexible gate: mandatory + score 4/5 optional
                mandatory_ok = (max_short == 0 and risk_ok and max_long >= trade_start)
                optional_gates = [
                    ("rsi",       rsi_ok),
                    ("persistent",persistent),
                    ("fib",       fib_ok),
                    ("smc",       smc_ok),
                    ("regime",    regime_ok),
                ]
                optional_score = sum(1 for _, ok in optional_gates if ok)
                optional_ok    = optional_score >= 4
                entry_ok       = mandatory_ok and optional_ok

                # Diagnostic log every poll
                blockers = []
                if max_long < trade_start:   blockers.append(f"LONG={max_long}<{trade_start}")
                if max_short > 0:            blockers.append(f"SHORT={max_short}>0")
                if not rsi_ok:               blockers.append(f"RSI≥55({ind.get('rsi',50):.1f})")
                if not persistent:           blockers.append(f"persist({persistence.count(coin)}/{PERSISTENCE_REQUIRED})")
                if not fib_ok:               blockers.append(fib_reason)

                if not smc_ok:       blockers.append(f"SMC={smc_score}<3")
                if not regime_ok:    blockers.append(f"REGIME={regime_str}")
                if not risk_ok:      blockers.extend(blockers_extra)
                if not mandatory_ok: blockers.append("MANDATORY_FAILED")

                gate_str  = f"gates={optional_score}/5"
                block_str = (
                    f"  blocked[{gate_str}]: " + ", ".join(blockers)
                    if not entry_ok else f"  ✓ ENTRY OK [{gate_str}]"
                )
                smc_bar   = "█" * min(smc_score, 9) + "░" * max(0, 9 - smc_score)
                adapt_pct = int(smc.get("adaptive_norm", 0) * 10)
                adapt_bar = "█" * adapt_pct + "░" * (10 - adapt_pct)
                qual      = smc.get("signal_quality", {}).get("grade", "?")
                stab      = f"×{mkt.get('conf_stab_mult',1.0):.2f}" if mkt else ""
                print(
                    f"[Thinker] {coin}"
                    f"  L={max_long} S={max_short}"
                    f"  RSI={ind.get('rsi',50):.1f}"
                    f"  Fib={fib.get('zone','?')}"
                    f"  SMC={smc_score}/9[{smc_bar}]Q={qual}"
                    f"  AW=[{adapt_bar}]{smc.get('adaptive_norm',0)*100:.0f}%"
                    f"  1D={mkt.get('regime_1d',{}).get('regime','?')}"
                    f"  4H={mkt.get('regime_4h',{}).get('regime','?')}"
                    f"  stab{stab}"
                    f"  {'CHoCH' if smc.get('has_choch') else ''}"
                    f"  {'SW↓' if smc.get('has_sweep') else ''}"
                    f"  {'FVG↑' if smc.get('has_bull_fvg') else ''}"
                    f"  {'OB' if smc.get('has_bull_ob') else ''}"
                    f"{block_str}"
                )

                if entry_ok:
                    ready_coins.append(coin)

            # Embed indicators into signals[coin]["_indicators"] so pt_hub.py
            # can read them as cs.get("_indicators", {}) — original format.
            for coin in list(signals.keys()):
                if coin in indicators:
                    signals[coin]["_indicators"] = indicators[coin]

            # Sanitize before writing: convert tuples→lists and numpy types→
            # plain Python so json.dump never raises TypeError.
            def _clean(obj):
                try:
                    import numpy as _np
                    if isinstance(obj, _np.bool_):    return bool(obj)
                    if isinstance(obj, _np.integer):  return int(obj)
                    if isinstance(obj, _np.floating): return float(obj)
                    if isinstance(obj, _np.ndarray):  return [_clean(v) for v in obj.tolist()]
                except ImportError:
                    pass
                if isinstance(obj, dict):            return {k: _clean(v) for k, v in obj.items()}
                if isinstance(obj, (list, tuple)):   return [_clean(v) for v in obj]
                return obj

            write_signals(_clean(signals), _clean(indicators))
            atomic_write(INDICATORS_PATH, _clean(indicators))

            all_ready = len(ready_coins) > 0 or len(coins) == 0
            write_runner_ready(True, "ready", ready_coins, len(coins))

            _write_bound_html(LOW_BOUND_HTML_PATH,  "Predicted Low Boundaries",  coins, low_data)
            _write_bound_html(HIGH_BOUND_HTML_PATH, "Predicted High Boundaries", coins, high_data)

        except Exception as exc:
            print(f"[Thinker] Loop error: {exc}")

        time.sleep(THINKER_POLL_SECONDS)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    # pt_hub.py injects PT_BINANCE_API_KEY / PT_BINANCE_API_SECRET directly
    # into the subprocess env via _start_active() — use those first.
    # Fall back to loading from the credential slot (PT_CRED_SLOT) so the
    # thinker works both when launched by the hub and standalone.
    _api_key    = os.environ.get("PT_BINANCE_API_KEY",    "")
    _api_secret = os.environ.get("PT_BINANCE_API_SECRET", "")

    if not _api_key or not _api_secret:
        from pt_credentials import load_credentials
        # Read the slot the hub passed in; try common slots as fallback
        _slot = os.environ.get("PT_CRED_SLOT", None)
        if _slot:
            try:
                _api_key, _api_secret = load_credentials(BASE_DIR, slot=_slot)
            except RuntimeError:
                _api_key, _api_secret = "", ""
        # If still empty, try each slot in order until one works
        if not _api_key or not _api_secret:
            for _try_slot in ["spot_live", "spot_demo", "futures_live", "futures_demo", None]:
                try:
                    _api_key, _api_secret = load_credentials(BASE_DIR, slot=_try_slot)
                    print(f"[Thinker] Loaded credentials from slot [{_try_slot}]")
                    break
                except RuntimeError:
                    continue

    if not _api_key or not _api_secret:
        print("[Thinker] ERROR: No credentials found in any slot.")
        print("[Thinker] Open pt_hub.py → Settings → API Setup and save your keys.")
        raise SystemExit(1)

    from pt_binance import BinanceClient
    _testnet = os.environ.get("PT_TESTNET", "0") == "1"
    _client  = BinanceClient(_api_key, _api_secret, testnet=_testnet)
    del _api_key, _api_secret

    run(_client)
