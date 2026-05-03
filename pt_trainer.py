"""
pt_trainer.py — PowerTrader Binance Edition
Neural boundary trainer.

Fetches up to 8 years of Binance kline history per coin, trains
an LSTM model per timeframe, and writes boundaries.json with
predicted low/high price boundaries for the thinker to use.

Key design:
  • Scale-invariant: trains on % changes (not raw prices)
  • Batched fetch: handles coins with <8yr history gracefully
  • TensorFlow optional: falls back to statistical bounds if TF missing
  • Progress callback for GUI integration

BUG FIX (SOL / new coins returning 0 candles):
  Old behaviour: if batch is empty → BREAK the loop entirely
  Problem: coins listed after 2017 (SOL=2020, APT=2022, etc.) get 0 candles
    because the first batch (2017-2018) is empty and the loop stops immediately.
  Fix: if batch is empty → advance start_ms by one year and CONTINUE
    Empty batches are capped at MAX_EMPTY_BATCHES to prevent infinite loops.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np

# Bootstrap
_ROOT = Path(__file__).parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from core.constants import BASE_DIR, TIMEFRAMES, LOOKBACK, EPOCHS
from core.settings import load_settings, coin_list, neural_dir

# Optional TensorFlow
try:
    import tensorflow as tf       # type: ignore
    from sklearn.preprocessing import MinMaxScaler  # type: ignore
    _TF_OK = True
except ImportError:
    _TF_OK = False


# ---------------------------------------------------------------------------
# Data fetching
# ---------------------------------------------------------------------------

# Binance launched in Aug 2017 — start batched fetch here
_BINANCE_GENESIS_MS = 1502928000000   # 2017-08-17 00:00:00 UTC
_BATCH_MS           = 365 * 24 * 3600 * 1000   # 1 year in ms

# Safety cap: skip at most this many empty yearly batches before giving up.
# SOL was listed Aug 2020 → up to 3 empty batches (2017, 2018, 2019).
# APT/SUI were listed in 2022 → up to 5 empty batches.
# Setting 8 covers any coin launched up to 2025.
MAX_EMPTY_BATCHES = 8


def _fetch_full_history(
    client,
    coin: str,
    interval: str,
    progress_cb: Optional[Callable] = None,
) -> List[List]:
    """
    Fetch all available klines for coin/USDT from 2017 to now.
    Returns list of kline rows.

    FIX vs original:
      - Empty batch now advances start_ms instead of breaking the loop.
        This allows newer coins (SOL, APT, ARB, etc.) to be trained correctly
        because their pre-listing batches return [] but later batches have data.
      - MAX_EMPTY_BATCHES cap prevents infinite loops.
    """
    all_klines:    List[List] = []
    start_ms       = _BINANCE_GENESIS_MS
    end_ms         = int(time.time() * 1000)
    empty_streak   = 0   # consecutive empty batches counter

    while start_ms < end_ms:
        batch_end = min(start_ms + _BATCH_MS, end_ms)
        try:
            batch = client.get_klines_range(coin, interval, start_ms, batch_end)

            if not batch:
                empty_streak += 1
                if empty_streak >= MAX_EMPTY_BATCHES:
                    # Tried 8 years of empty batches — coin genuinely has no data
                    print(
                        f"[Trainer/{coin}]   {interval}: "
                        f"{empty_streak} consecutive empty batches — no data found"
                    )
                    break
                # Advance one year and try again (coin may not be listed yet)
                import datetime as _dt
                dt = _dt.datetime.fromtimestamp(start_ms / 1000)
                print(
                    f"[Trainer/{coin}]   {interval}: "
                    f"No data for {dt.strftime('%Y-%m')} — advancing (coin not yet listed)"
                )
                start_ms = batch_end + 1
                continue

            # Got data — reset empty streak
            empty_streak = 0
            all_klines.extend(batch)
            start_ms = int(batch[-1][6]) + 1   # close_time of last candle + 1ms

        except Exception as exc:
            errmsg = str(exc)
            if "Invalid symbol" in errmsg:
                raise
            # Transient error — try advancing 1 year
            print(f"[Trainer/{coin}]   Batch error (advancing): {exc}")
            start_ms += _BATCH_MS

        if progress_cb:
            progress_cb(coin, interval, min(99, int((len(all_klines) / 30000) * 100)))

    return all_klines


def _klines_to_arrays(klines: List[List]) -> Tuple[
    np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray
]:
    """Unpack kline rows to numpy arrays (opens, highs, lows, closes, volumes)."""
    opens   = np.array([float(k[1]) for k in klines])
    highs   = np.array([float(k[2]) for k in klines])
    lows    = np.array([float(k[3]) for k in klines])
    closes  = np.array([float(k[4]) for k in klines])
    volumes = np.array([float(k[5]) for k in klines])
    return opens, highs, lows, closes, volumes


# ---------------------------------------------------------------------------
# Statistical fallback (no TensorFlow)
# ---------------------------------------------------------------------------

def _simple_boundary(
    highs: np.ndarray,
    lows:  np.ndarray,
    closes: np.ndarray,
) -> Tuple[float, float]:
    """
    Simple statistical boundary: rolling percentile of highs/lows.
    Used when TensorFlow is not available.
    """
    low_bound  = float(np.percentile(lows[-500:],  15))
    high_bound = float(np.percentile(highs[-500:], 85))
    # Sanity: boundaries must straddle current price
    current = float(closes[-1])
    low_bound  = min(low_bound,  current * 0.85)
    high_bound = max(high_bound, current * 1.15)
    return low_bound, high_bound


# ---------------------------------------------------------------------------
# LSTM training
# ---------------------------------------------------------------------------

def _build_sequences(
    closes: np.ndarray,
    highs:  np.ndarray,
    lows:   np.ndarray,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, object]:
    """
    Build LSTM training sequences from percentage-change series.
    Scale-invariant: works for BTC at $3k and $90k equally.
    """
    from sklearn.preprocessing import MinMaxScaler

    pct = np.zeros(len(closes))
    pct[1:] = np.diff(closes) / np.where(closes[:-1] != 0, closes[:-1], 1.0)
    pct = np.clip(pct, -0.50, 0.50)   # clip extreme outliers

    scaler = MinMaxScaler(feature_range=(0, 1))
    norm   = scaler.fit_transform(pct.reshape(-1, 1)).flatten()

    X, y_h, y_l = [], [], []
    for i in range(LOOKBACK, len(norm) - 1):
        X.append(norm[i - LOOKBACK:i])
        last = closes[i]
        if last <= 0:
            continue
        y_h.append((highs[i + 1]  - last) / last)
        y_l.append((lows[i + 1]   - last) / last)

    if not X:
        return np.array([]), np.array([]), np.array([]), scaler

    return np.array(X), np.array(y_h), np.array(y_l), scaler


def _build_model(input_len: int):
    inp = tf.keras.Input(shape=(input_len, 1))
    x   = tf.keras.layers.LSTM(64, return_sequences=True)(inp)
    x   = tf.keras.layers.LSTM(32)(x)
    x   = tf.keras.layers.Dense(32, activation="relu")(x)
    x   = tf.keras.layers.Dropout(0.1)(x)
    out = tf.keras.layers.Dense(1)(x)
    model = tf.keras.Model(inputs=inp, outputs=out)
    model.compile(optimizer="adam", loss="mse")
    return model


def _train_boundary(X: np.ndarray, y: np.ndarray, epochs: int = EPOCHS,
                    callbacks=None):
    X_3d  = X[..., np.newaxis]
    model = _build_model(X.shape[1])
    model.fit(X_3d, y, epochs=epochs,
              batch_size=128,
              verbose=0, validation_split=0.1,
              callbacks=callbacks or [])
    return model


def _predict_bound(model, last_window: np.ndarray, current_price: float) -> float:
    """Predict boundary as price from percentage-change output."""
    X_3d = last_window[np.newaxis, :, np.newaxis]
    pct  = float(model.predict(X_3d, verbose=0)[0][0])
    return current_price * (1 + pct)


# ---------------------------------------------------------------------------
# Per-coin training
# ---------------------------------------------------------------------------

def train_coin(
    coin: str,
    client,
    settings: Optional[dict] = None,
    progress_cb: Optional[Callable] = None,
) -> None:
    """
    Train all timeframe models for a single coin and write boundaries.json.
    progress_cb(coin, stage, pct_int) called periodically for GUI progress.
    """
    if settings is None:
        settings = load_settings()

    nd = neural_dir(coin, settings)
    print(f"\n[Trainer/{coin}] Starting  → {nd}")

    bounds: dict = {}

    for tf_name, tf_str in TIMEFRAMES.items():
        print(f"[Trainer/{coin}]   Fetching {tf_name} history …")

        if progress_cb:
            progress_cb(coin, tf_name, 5)

        try:
            klines = _fetch_full_history(client, coin, tf_str, progress_cb)
        except Exception as exc:
            print(f"[Trainer/{coin}]   Skip {tf_name}: {exc}")
            continue

        n_fetched = len(klines)
        if n_fetched < LOOKBACK + 10:
            print(f"[Trainer/{coin}]   {tf_name}: only {n_fetched} candles — skipping.")
            continue

        _, highs, lows, closes, _ = _klines_to_arrays(klines)
        current_price = float(closes[-1])

        if _TF_OK and n_fetched >= LOOKBACK * 3:
            try:
                X, y_h, y_l, scaler = _build_sequences(closes, highs, lows)

                if len(X) < 50:
                    raise ValueError("Not enough sequences for LSTM.")

                MAX_SEQ = 8000
                if len(X) > MAX_SEQ:
                    X    = X[-MAX_SEQ:]
                    y_h  = y_h[-MAX_SEQ:]
                    y_l  = y_l[-MAX_SEQ:]

                n_seq  = len(X)
                capped = n_fetched > MAX_SEQ
                cap_note = f" [capped from {n_fetched}]" if capped else ""
                print(f"[Trainer/{coin}]   {tf_name}: training LSTM "
                      f"({n_seq} sequences{cap_note}) …")

                if progress_cb:
                    progress_cb(coin, tf_name, 40)

                model_h = _train_boundary(X, y_h)

                if progress_cb:
                    progress_cb(coin, tf_name, 65)

                model_l = _train_boundary(X, y_l)

                if progress_cb:
                    progress_cb(coin, tf_name, 80)

                last_window = X[-1]
                high_bound  = _predict_bound(model_h, last_window, current_price)
                low_bound   = _predict_bound(model_l, last_window, current_price)

                # Sanity clamp
                low_bound  = min(low_bound,  current_price * 0.95)
                high_bound = max(high_bound, current_price * 1.05)

            except Exception as exc:
                print(f"[Trainer/{coin}]   {tf_name}: LSTM error ({exc}) — using stats.")
                low_bound, high_bound = _simple_boundary(highs, lows, closes)
        else:
            reason = "TF not available" if not _TF_OK else "insufficient data"
            print(f"[Trainer/{coin}]   {tf_name}: {reason} — using stats.")
            low_bound, high_bound = _simple_boundary(highs, lows, closes)

        bounds[tf_name] = {
            "low":     round(low_bound,  8),
            "high":    round(high_bound, 8),
            "candles": n_fetched,
            "trained": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        print(
            f"[Trainer/{coin}]   {tf_name}:"
            f"  low=${low_bound:,.4f}  high=${high_bound:,.4f}"
        )

        if progress_cb:
            progress_cb(coin, tf_name, 100)

    # Save
    out_path = nd / "boundaries.json"
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(bounds, f, indent=2)
    print(f"[Trainer/{coin}] Saved → {out_path}")

    if progress_cb:
        progress_cb(coin, "done", 100)


def train_all(client, progress_cb: Optional[Callable] = None) -> None:
    """Train all coins listed in gui_settings.json."""
    settings = load_settings()
    coins    = coin_list(settings)
    for i, coin in enumerate(coins):
        print(f"\n[Trainer] ── Coin {i+1}/{len(coins)}: {coin} ──")
        train_coin(coin, client, settings, progress_cb=progress_cb)
    print("\n[Trainer] All coins trained.")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    from pt_credentials import load_credentials
    from pt_binance import BinanceClient
    _api_key, _api_secret = load_credentials(BASE_DIR)
    _client = BinanceClient(_api_key, _api_secret)
    del _api_key, _api_secret
    train_all(_client)
