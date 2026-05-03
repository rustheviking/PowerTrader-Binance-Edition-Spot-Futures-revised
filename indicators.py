"""
core/indicators.py — PowerTrader Binance Edition
Pure-numpy technical indicator computations.

Extracted from pt_thinker.py (was duplicated there and partially
in pt_futures.py). Single implementation, tested independently.
"""

from __future__ import annotations

import numpy as np
from typing import List


def rsi(closes: List[float], period: int = 14) -> float:
    """
    Wilder RSI over `period` bars.
    Returns 50.0 if not enough data.
    Range: 0–100.
    """
    if len(closes) < period + 1:
        return 50.0
    arr    = np.array(closes[-(period * 3):], dtype=float)
    deltas = np.diff(arr)
    gains  = np.where(deltas > 0, deltas, 0.0)
    losses = np.where(deltas < 0, -deltas, 0.0)

    avg_gain = float(np.mean(gains[:period]))
    avg_loss = float(np.mean(losses[:period]))

    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period

    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def ema(closes: List[float], period: int = 50) -> float:
    """
    Exponential moving average over `period` bars.
    Returns closes[-1] if not enough data.
    """
    if not closes:
        return 0.0
    if len(closes) < period:
        return float(closes[-1])
    arr = np.array(closes[-(period * 2):], dtype=float)
    k   = 2.0 / (period + 1.0)
    val = float(np.mean(arr[:period]))
    for price in arr[period:]:
        val = price * k + val * (1.0 - k)
    return val


def volume_ratio(volumes: List[float], lookback: int = 20) -> float:
    """
    Current bar volume as ratio to rolling average of the prior `lookback` bars.
    >1.5 = above-average (bullish confirmation when buying dips).
    Returns 1.0 if not enough data.
    """
    if len(volumes) < 2:
        return 1.0
    recent = volumes[-lookback:]
    avg    = float(np.mean(recent[:-1])) if len(recent) > 1 else float(recent[0])
    if avg == 0:
        return 1.0
    return float(volumes[-1]) / avg


def macd(
    closes: List[float],
    fast: int = 12,
    slow: int = 26,
    signal: int = 9,
) -> tuple[float, float, float]:
    """
    MACD line, signal line, histogram.
    Returns (0.0, 0.0, 0.0) if not enough data.
    """
    if len(closes) < slow + signal:
        return 0.0, 0.0, 0.0
    fast_ema   = ema(closes, fast)
    slow_ema   = ema(closes, slow)
    macd_line  = fast_ema - slow_ema

    # Build a rolling series of (fast_ema - slow_ema) for the signal
    n = min(len(closes), slow * 3)
    arr = np.array(closes[-n:], dtype=float)
    macd_series: List[float] = []
    for i in range(slow, len(arr)):
        fe = ema(list(arr[:i+1]), fast)
        se = ema(list(arr[:i+1]), slow)
        macd_series.append(fe - se)

    if len(macd_series) < signal:
        return macd_line, 0.0, macd_line

    sig_line  = ema(macd_series, signal)
    histogram = macd_line - sig_line
    return macd_line, sig_line, histogram


def atr(highs: List[float], lows: List[float], closes: List[float],
        period: int = 14) -> float:
    """
    Average True Range — volatility measure.
    Returns 0.0 if not enough data.
    """
    if len(closes) < 2 or len(highs) < period or len(lows) < period:
        return 0.0
    h = np.array(highs[-period-1:], dtype=float)
    l = np.array(lows[-period-1:],  dtype=float)
    c = np.array(closes[-period-1:], dtype=float)

    tr = np.maximum(h[1:] - l[1:],
         np.maximum(np.abs(h[1:] - c[:-1]),
                    np.abs(l[1:] - c[:-1])))
    return float(np.mean(tr))


def compute_all(
    closes:  List[float],
    highs:   List[float],
    lows:    List[float],
    volumes: List[float],
    rsi_period: int = 14,
    ema_period: int = 50,
) -> dict:
    """
    Convenience: compute all indicators at once and return a dict.
    Used by pt_thinker and pt_futures on each poll cycle.
    """
    current_price = closes[-1] if closes else 0.0
    ema_val       = ema(closes, ema_period)
    rsi_val       = rsi(closes, rsi_period)
    vol_ratio     = volume_ratio(volumes)
    macd_l, macd_s, macd_h = macd(closes)
    atr_val       = atr(highs, lows, closes)

    return {
        "price":            float(current_price),
        "rsi":              float(rsi_val),
        "ema":              float(ema_val),
        "above_ema":        bool(current_price > ema_val),   # must be plain bool for JSON
        "volume_ratio":     float(vol_ratio),
        "macd_line":        float(macd_l),
        "macd_signal":      float(macd_s),
        "macd_hist":        float(macd_h),
        "macd_bullish":     bool(macd_l > macd_s),           # must be plain bool for JSON
        "atr":              float(atr_val),
        "rsi_ok":           bool(rsi_val < 55),              # must be plain bool for JSON
        "vol_confirmed":    bool(vol_ratio >= 1.5),          # must be plain bool for JSON
    }
