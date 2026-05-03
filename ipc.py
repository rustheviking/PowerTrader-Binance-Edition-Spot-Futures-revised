"""
core/ipc.py — PowerTrader Binance Edition
Atomic inter-process communication helpers.

Replaces the 5+ copies of _atomic_write_json / _load_trade_state /
_save_trade_state scattered across pt_thinker, pt_trader, pt_futures.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

try:
    import numpy as _np
    _NUMPY_OK = True
except ImportError:
    _NUMPY_OK = False

from core.constants import (
    SIGNALS_PATH, INDICATORS_PATH, RUNNER_READY_PATH,
    TRADE_STATE_PATH, FUTURES_STATE_PATH,
    TRADE_HISTORY_PATH, FUTURES_HISTORY_PATH,
    PORTFOLIO_PATH, FUTURES_PORTFOLIO_PATH,
)


# ---------------------------------------------------------------------------
# Low-level atomic helpers
# ---------------------------------------------------------------------------

def atomic_read(path: Path, default: Any = None) -> Any:
    """
    Read a JSON file safely.
    Returns `default` on any error (missing file, corrupt JSON, race condition).
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default if default is not None else {}


def _sanitize(obj: Any) -> Any:
    """
    Recursively convert numpy types and Python tuples to plain JSON-safe
    Python types so json.dump never raises TypeError.

    Handles:
      numpy.bool_    → bool
      numpy.integer  → int
      numpy.floating → float
      numpy.ndarray  → list
      tuple          → list  (JSON has no tuple type)
      dict / list    → recurse
    """
    if _NUMPY_OK:
        if isinstance(obj, _np.bool_):
            return bool(obj)
        if isinstance(obj, _np.integer):
            return int(obj)
        if isinstance(obj, _np.floating):
            return float(obj)
        if isinstance(obj, _np.ndarray):
            return [_sanitize(v) for v in obj.tolist()]
    if isinstance(obj, dict):
        return {k: _sanitize(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize(v) for v in obj]
    return obj


def atomic_write(path: Path, data: Any) -> None:
    """
    Write data as JSON atomically (write tmp → replace).
    Sanitizes numpy types and tuples before serializing so this
    never raises 'Object of type bool is not JSON serializable'.
    """
    tmp = Path(str(path) + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_sanitize(data), f, indent=2)
        tmp.replace(path)
    except Exception as exc:
        print(f"[IPC] Write error {path}: {exc}")
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass


def append_line(path: Path, record: dict) -> None:
    """Append a JSON record to an append-only .jsonl history file."""
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(_sanitize(record)) + "\n")
    except Exception as exc:
        print(f"[IPC] Append error {path}: {exc}")


# ---------------------------------------------------------------------------
# Typed helpers — signals / indicators
# ---------------------------------------------------------------------------

def read_signals() -> dict:
    return atomic_read(SIGNALS_PATH, {})


def write_signals(signals: dict, indicators: dict) -> None:
    atomic_write(SIGNALS_PATH, signals)
    atomic_write(INDICATORS_PATH, indicators)


# ---------------------------------------------------------------------------
# Thinker handshake
# ---------------------------------------------------------------------------

def write_runner_ready(
    ready: bool,
    stage: str,
    ready_coins: list | None = None,
    total_coins: int = 0,
) -> None:
    atomic_write(RUNNER_READY_PATH, {
        "timestamp":   time.time(),
        "ready":       bool(ready),
        "stage":       stage,
        "ready_coins": ready_coins or [],
        "total_coins": int(total_coins),
    })


def read_runner_ready() -> dict:
    return atomic_read(RUNNER_READY_PATH, {"ready": False, "stage": "unknown"})


# ---------------------------------------------------------------------------
# Spot trade state
# ---------------------------------------------------------------------------

def load_trade_state() -> dict:
    return atomic_read(TRADE_STATE_PATH, {})


def save_trade_state(state: dict) -> None:
    atomic_write(TRADE_STATE_PATH, state)


def append_trade_history(record: dict) -> None:
    append_line(TRADE_HISTORY_PATH, record)


# ---------------------------------------------------------------------------
# Futures trade state
# ---------------------------------------------------------------------------

def load_futures_state() -> dict:
    return atomic_read(FUTURES_STATE_PATH, {})


def save_futures_state(state: dict) -> None:
    atomic_write(FUTURES_STATE_PATH, state)


def append_futures_history(record: dict) -> None:
    append_line(FUTURES_HISTORY_PATH, record)


# ---------------------------------------------------------------------------
# Portfolios
# ---------------------------------------------------------------------------

_PORTFOLIO_DEFAULT = {
    "total_start_balance": 0.0,
    "daily_start_balance": 0.0,
    "daily_start_ts":      time.time(),
    "deployed":            {},
}


def load_portfolio() -> dict:
    return atomic_read(PORTFOLIO_PATH, dict(_PORTFOLIO_DEFAULT))


def save_portfolio(p: dict) -> None:
    atomic_write(PORTFOLIO_PATH, p)


def load_futures_portfolio() -> dict:
    return atomic_read(FUTURES_PORTFOLIO_PATH, {"deployed": {}, "total_start_balance": 0.0})


def save_futures_portfolio(p: dict) -> None:
    atomic_write(FUTURES_PORTFOLIO_PATH, p)


def total_deployed(portfolio: dict) -> float:
    return sum(portfolio.get("deployed", {}).values())
