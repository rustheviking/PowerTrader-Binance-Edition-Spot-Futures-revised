"""
pt_market_analyzer.py — PowerTrader Elite v2
═══════════════════════════════════════════════════════════════
Market Analyzer: Context Awareness Layer

Determines WHAT KIND of market we are in before any trade decision.
Running in the wrong regime is the #1 cause of bot losses.

Regimes:
  TREND_BULL  — strong uptrend (HH+HL, EMA50 > EMA200, ADX > 25)
  TREND_BEAR  — strong downtrend (LH+LL)
  RANGE       — sideways consolidation (ATR low, price ping-ponging)
  VOLATILE    — high ATR, no clear direction (news, liquidation)
  LOW_VOL     — very quiet market (avoid entries)

HTF Bias:
  Checks 1D and 4H trend alignment for multi-timeframe confluence.
  Entry only allowed when LTF signal agrees with HTF bias.
"""

from __future__ import annotations
import time
import json
from pathlib import Path
from typing import Optional


# ---------------------------------------------------------------------------
# Regime constants
# ---------------------------------------------------------------------------

REGIME_TREND_BULL = "TREND_BULL"
REGIME_TREND_BEAR = "TREND_BEAR"
REGIME_RANGE      = "RANGE"
REGIME_VOLATILE   = "VOLATILE"
REGIME_LOW_VOL    = "LOW_VOL"
REGIME_UNKNOWN    = "UNKNOWN"

# Regimes where bot is ALLOWED to enter longs
SAFE_LONG_REGIMES = {REGIME_TREND_BULL, REGIME_RANGE}

# ---------------------------------------------------------------------------
# Cache + Regime History (for stability check)
# ---------------------------------------------------------------------------
_regime_cache:   dict = {}   # coin → full analysis result
_regime_history: dict = {}   # coin → list of last N regimes
REGIME_TTL       = 300       # refresh every 5 minutes
REGIME_HISTORY_N = 5         # track last 5 readings


def _update_regime_history(coin: str, regime: str) -> dict:
    """
    Track last N regimes to detect unstable/transitioning markets.

    Returns stability info:
      stable      : bool  — all last N readings are same regime
      changing    : bool  — regime changed in last 3 readings
      confidence_mult: float — multiplier to apply to entry confidence
    """
    history = _regime_history.setdefault(coin, [])
    history.append(regime)
    if len(history) > REGIME_HISTORY_N:
        history.pop(0)

    if len(history) < 3:
        return {"stable": True, "changing": False, "confidence_mult": 1.0,
                "history": list(history)}

    last3  = history[-3:]
    unique = len(set(last3))

    if unique == 1:
        # All same — very stable
        mult   = 1.2   # boost confidence in stable regime
        stable = True
        changing = False
    elif unique == 2:
        # Minor flip — slightly unstable
        mult   = 0.85
        stable = False
        changing = True
    else:
        # Regime changed every reading — very unstable, false transitions likely
        mult   = 0.60
        stable = False
        changing = True

    return {
        "stable":          stable,
        "changing":        changing,
        "confidence_mult": mult,
        "history":         list(history),
        "unique_last3":    unique,
    }


# ---------------------------------------------------------------------------
# EMA helper (no numpy dependency)
# ---------------------------------------------------------------------------

def _ema_series(closes: list, period: int) -> list:
    """Return full EMA series for a given period."""
    if len(closes) < period:
        return [closes[-1]] * len(closes)
    k   = 2.0 / (period + 1)
    out = [sum(closes[:period]) / period]
    for p in closes[period:]:
        out.append(p * k + out[-1] * (1 - k))
    return out


def _ema(closes: list, period: int) -> float:
    return _ema_series(closes, period)[-1]


def _atr(highs: list, lows: list, closes: list, period: int = 14) -> float:
    if len(closes) < period + 1:
        return 0.0
    trs = []
    for i in range(1, len(closes)):
        h, l, pc = highs[i], lows[i], closes[i-1]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return sum(trs[-period:]) / period


def _adx(highs: list, lows: list, closes: list, period: int = 14) -> float:
    """Simplified ADX — returns 0–100 trend strength."""
    if len(closes) < period * 2:
        return 0.0
    dm_plus = dm_minus = []
    for i in range(1, len(closes)):
        up   = highs[i] - highs[i-1]
        down = lows[i-1] - lows[i]
        dm_plus.append(up if up > down and up > 0 else 0.0)
        dm_minus.append(down if down > up and down > 0 else 0.0)

    atr_val = _atr(highs, lows, closes, period)
    if atr_val == 0:
        return 0.0

    di_plus  = (sum(dm_plus[-period:])  / period) / atr_val * 100
    di_minus = (sum(dm_minus[-period:]) / period) / atr_val * 100
    dx_sum   = abs(di_plus - di_minus) / max(di_plus + di_minus, 0.001) * 100

    return dx_sum


# ---------------------------------------------------------------------------
# Swing detection (lightweight)
# ---------------------------------------------------------------------------

def _swing_trend(closes: list, lookback: int = 5) -> str:
    """Return 'bullish', 'bearish', or 'neutral' from swing structure."""
    n = len(closes)
    if n < lookback * 3:
        return "neutral"

    highs_idx = []
    lows_idx  = []
    for i in range(lookback, n - lookback):
        if closes[i] == max(closes[i-lookback:i+lookback]):
            highs_idx.append((i, closes[i]))
        if closes[i] == min(closes[i-lookback:i+lookback]):
            lows_idx.append((i, closes[i]))

    if len(highs_idx) >= 2 and len(lows_idx) >= 2:
        hh = highs_idx[-1][1] > highs_idx[-2][1]
        hl = lows_idx[-1][1]  > lows_idx[-2][1]
        lh = highs_idx[-1][1] < highs_idx[-2][1]
        ll = lows_idx[-1][1]  < lows_idx[-2][1]
        if hh and hl:
            return "bullish"
        if lh and ll:
            return "bearish"
    return "neutral"


# ---------------------------------------------------------------------------
# Core regime detection
# ---------------------------------------------------------------------------

def detect_regime(
    closes: list,
    highs:  list,
    lows:   list,
    volumes: list,
) -> dict:
    """
    Detect market regime from OHLCV data.

    Returns:
        regime        : str  — one of the REGIME_* constants
        confidence    : float 0–1 — how certain we are
        ema50         : float
        ema200        : float
        atr           : float
        atr_pct       : float — ATR as % of price
        adx           : float
        swing_trend   : str
        reason        : str — human-readable explanation
    """
    if len(closes) < 30:
        return {"regime": REGIME_UNKNOWN, "confidence": 0.0,
                "reason": "insufficient_data"}

    price    = closes[-1]
    ema50    = _ema(closes, 50)  if len(closes) >= 50  else _ema(closes, len(closes)//2)
    ema200   = _ema(closes, 200) if len(closes) >= 200 else _ema(closes, min(len(closes)-1, 100))
    atr_val  = _atr(highs, lows, closes, 14)
    atr_pct  = atr_val / price * 100 if price > 0 else 0
    adx_val  = _adx(highs, lows, closes, 14)
    swing    = _swing_trend(closes)

    # Volume trend
    avg_vol  = sum(volumes[-20:]) / 20 if len(volumes) >= 20 else sum(volumes) / len(volumes)
    vol_now  = volumes[-1] if volumes else avg_vol
    vol_ratio = vol_now / avg_vol if avg_vol > 0 else 1.0

    # ── Regime classification ─────────────────────────────────────────
    confidence = 0.0
    regime     = REGIME_UNKNOWN
    reason     = ""

    # LOW_VOL: very quiet — stay out
    if atr_pct < 0.5:
        regime     = REGIME_LOW_VOL
        confidence = 0.85
        reason     = f"ATR={atr_pct:.2f}% very low — avoid entries"

    # VOLATILE: large ATR, no clear structure — dangerous
    elif atr_pct > 4.0 and adx_val < 20:
        regime     = REGIME_VOLATILE
        confidence = 0.8
        reason     = f"ATR={atr_pct:.2f}% high + ADX={adx_val:.0f} weak — choppy/news"

    # TREND_BULL: strong uptrend
    elif (ema50 > ema200 and swing == "bullish"
          and adx_val > 20):
        confidence = min(1.0, 0.6 + (adx_val - 20) / 80)
        if adx_val > 25:
            regime = REGIME_TREND_BULL
            reason = (f"EMA50>{ema200:.0f} EMA200, swing=bullish, "
                      f"ADX={adx_val:.0f}")
        else:
            regime = REGIME_TREND_BULL
            reason = f"Weak bullish trend (ADX={adx_val:.0f})"

    # TREND_BEAR: strong downtrend
    elif (ema50 < ema200 and swing == "bearish"
          and adx_val > 20):
        regime     = REGIME_TREND_BEAR
        confidence = min(1.0, 0.6 + (adx_val - 20) / 80)
        reason     = (f"EMA50<EMA200, swing=bearish, ADX={adx_val:.0f}")

    # RANGE: sideways — EMA close together, low ADX
    elif adx_val < 20 and atr_pct < 2.5:
        regime     = REGIME_RANGE
        confidence = 0.7
        reason     = f"ADX={adx_val:.0f}<20 + ATR={atr_pct:.2f}% moderate — ranging"

    else:
        regime     = REGIME_RANGE
        confidence = 0.5
        reason     = "mixed signals"

    return {
        "regime":     regime,
        "confidence": round(confidence, 3),
        "ema50":      round(ema50, 4),
        "ema200":     round(ema200, 4),
        "atr":        round(atr_val, 4),
        "atr_pct":    round(atr_pct, 3),
        "adx":        round(adx_val, 1),
        "swing":      swing,
        "vol_ratio":  round(vol_ratio, 2),
        "reason":     reason,
    }


# ---------------------------------------------------------------------------
# HTF Bias (1D + 4H alignment)
# ---------------------------------------------------------------------------

def compute_htf_bias(client, coin: str) -> dict:
    """
    Fetch 1D and 4H candles and compute higher-timeframe trend bias.

    Returns:
        bias          : "bullish" | "bearish" | "neutral"
        aligned       : bool — 1D and 4H agree
        regime_1d     : dict
        regime_4h     : dict
        allow_long    : bool
        reason        : str
    """
    try:
        klines_1d = client.get_klines(coin, "1d", limit=220)
        klines_4h = client.get_klines(coin, "4h", limit=100)

        def _parse(klines):
            return (
                [float(k[4]) for k in klines],   # closes
                [float(k[2]) for k in klines],   # highs
                [float(k[3]) for k in klines],   # lows
                [float(k[5]) for k in klines],   # volumes
            )

        closes_1d, highs_1d, lows_1d, vols_1d = _parse(klines_1d)
        closes_4h, highs_4h, lows_4h, vols_4h = _parse(klines_4h)

        r1d = detect_regime(closes_1d, highs_1d, lows_1d, vols_1d)
        r4h = detect_regime(closes_4h, highs_4h, lows_4h, vols_4h)

        # HTF = 1D regime (primary)
        htf_bull = r1d["regime"] == REGIME_TREND_BULL
        htf_bear = r1d["regime"] == REGIME_TREND_BEAR
        ltf_bull = r4h["regime"] in (REGIME_TREND_BULL, REGIME_RANGE)
        ltf_bear = r4h["regime"] == REGIME_TREND_BEAR

        if htf_bull and ltf_bull:
            bias, aligned = "bullish", True
        elif htf_bear and ltf_bear:
            bias, aligned = "bearish", True
        elif htf_bull:
            bias, aligned = "bullish", False
        elif htf_bear:
            bias, aligned = "bearish", False
        else:
            bias, aligned = "neutral", False

        # Long allowed: 1D not bearish, not low-vol/volatile on 4H
        allow_long = (
            r1d["regime"] != REGIME_TREND_BEAR
            and r4h["regime"] not in (REGIME_LOW_VOL, REGIME_VOLATILE)
        )

        # Short allowed: 1D bearish or ranging, 4H not bullish trend
        # (don't short in LOW_VOL — no momentum, and not in TREND_BULL)
        allow_short = (
            r1d["regime"] in (REGIME_TREND_BEAR, REGIME_RANGE, REGIME_UNKNOWN)
            and r4h["regime"] not in (REGIME_LOW_VOL,)
            and r1d["regime"] != REGIME_TREND_BULL
        )

        # Best short conditions: 1D bearish + 4H ranging or bearish
        ideal_short = (
            r1d["regime"] == REGIME_TREND_BEAR
            and r4h["regime"] in (REGIME_TREND_BEAR, REGIME_RANGE)
        )

        reason = (
            f"1D={r1d['regime']}(conf={r1d['confidence']:.0%})"
            f"  4H={r4h['regime']}(conf={r4h['confidence']:.0%})"
            f"  aligned={aligned}"
            f"  allow_short={allow_short}"
        )

        return {
            "bias":         bias,
            "aligned":      aligned,
            "allow_long":   allow_long,
            "allow_short":  allow_short,
            "ideal_short":  ideal_short,
            "regime_1d":    r1d,
            "regime_4h":    r4h,
            "reason":       reason,
        }

    except Exception as exc:
        return {
            "bias": "neutral", "aligned": False, "allow_long": True,
            "reason": f"htf_error({exc})", "regime_1d": {}, "regime_4h": {}
        }


# ---------------------------------------------------------------------------
# Cached analysis (main entry point)
# ---------------------------------------------------------------------------

_htf_cache: dict = {}

def analyze(client, coin: str) -> dict:
    """
    Returns full market analysis for a coin.
    Cached for REGIME_TTL seconds to avoid excess API calls.
    """
    global _htf_cache
    now = time.time()
    if coin in _htf_cache and now - _htf_cache[coin].get("ts", 0) < REGIME_TTL:
        return _htf_cache[coin]

    result = compute_htf_bias(client, coin)
    # Add regime stability check
    stability = _update_regime_history(coin, result.get("regime_4h", {}).get("regime", "UNKNOWN"))
    result["stability"]        = stability
    result["regime_stable"]    = stability["stable"]
    result["regime_changing"]  = stability["changing"]
    result["conf_stab_mult"]   = stability["confidence_mult"]

    result["ts"]   = now
    result["coin"] = coin
    _htf_cache[coin] = result

    r1 = result.get("regime_1d", {})
    r4 = result.get("regime_4h", {})
    stab_txt = "STABLE" if stability["stable"] else f"CHANGING(×{stability['confidence_mult']:.2f})"
    print(
        f"[MarketAnalyzer/{coin}]"
        f"  bias={result['bias']}"
        f"  1D={r1.get('regime','?')}({r1.get('confidence',0):.0%})"
        f"  4H={r4.get('regime','?')}({r4.get('confidence',0):.0%})"
        f"  allow_long={result['allow_long']}"
        f"  aligned={result['aligned']}"
        f"  regime={stab_txt}"
    )
    return result
