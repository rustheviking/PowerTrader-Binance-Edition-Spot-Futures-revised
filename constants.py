"""
core/constants.py — PowerTrader Binance Edition
Single source of truth for all paths, strategy constants, and defaults.
Every other module imports from here — never hardcodes magic numbers.
"""

from __future__ import annotations

import os
from pathlib import Path

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
BASE_DIR = Path(os.environ.get("POWERTRADER_BASE_DIR", Path(__file__).parent.parent))
HUB_DIR  = Path(os.environ.get("POWERTRADER_HUB_DIR",  BASE_DIR / "hub_data"))
HUB_DIR.mkdir(parents=True, exist_ok=True)

# IPC files
SIGNALS_PATH        = HUB_DIR / "signals.json"
INDICATORS_PATH     = HUB_DIR / "indicators.json"
RUNNER_READY_PATH   = HUB_DIR / "runner_ready.json"
TRADE_STATE_PATH    = HUB_DIR / "trade_state.json"
FUTURES_STATE_PATH  = HUB_DIR / "futures_state.json"
TRADE_HISTORY_PATH  = HUB_DIR / "trade_history.jsonl"
FUTURES_HISTORY_PATH = HUB_DIR / "futures_history.jsonl"
PORTFOLIO_PATH      = HUB_DIR / "portfolio.json"
FUTURES_PORTFOLIO_PATH = HUB_DIR / "futures_portfolio.json"

# Config / HTML
GUI_SETTINGS_PATH   = BASE_DIR / "gui_settings.json"
LOW_BOUND_HTML_PATH  = BASE_DIR / "low_bound_prices.html"
HIGH_BOUND_HTML_PATH = BASE_DIR / "high_bound_prices.html"

# ---------------------------------------------------------------------------
# Strategy — DCA
# ---------------------------------------------------------------------------
# Drop percentages that trigger each DCA level (vs avg_cost)
DCA_LEVELS_DEFAULT: list[float] = [-2.5, -5.0, -10.0, -20.0, -30.0, -40.0, -50.0]

# Multipliers for each DCA buy (pyramid sizing: 1x, 2x, 3x, …)
DCA_ALLOC_MULTIPLIERS: list[float] = [1, 2, 3, 4, 6, 8, 10]

# Take-profit margins indexed by DCA depth (deeper = wider target)
DCA_SELL_TARGETS: list[float] = [0.04, 0.05, 0.06, 0.07, 0.08, 0.09, 0.10]

# Trailing sell gap indexed by DCA depth (wider at deeper levels)
DCA_TRAIL_GAPS: list[float] = [0.005, 0.008, 0.010, 0.012, 0.015, 0.018, 0.020]

# ---------------------------------------------------------------------------
# Strategy — Defaults (overridden by gui_settings.json at runtime)
# ---------------------------------------------------------------------------
DEFAULTS = {
    "coins":                  ["BTC", "ETH"],
    "neural_folder":          str(BASE_DIR),
    "trade_start_level":      3,
    "start_allocation_pct":   0.005,
    "dca_levels":             DCA_LEVELS_DEFAULT,
    "max_dca_buys_per_24h":   2,
    "usdt_reserve_pct":       0.40,
    "max_coin_exposure_pct":  0.40,
    "max_concurrent_trades":  5,
    "profit_margin":          0.05,
    "telegram_token":         "",
    "telegram_chat_id":       "",
    "testnet":                False,
    "active_mode":            "SPOT  DEMO",
    "spot_mode":              "demo",
}

# ---------------------------------------------------------------------------
# Thinker poll interval
# ---------------------------------------------------------------------------
THINKER_POLL_SECONDS = 30
TRADER_POLL_SECONDS  = 15

# ---------------------------------------------------------------------------
# Timeframes analysed by the thinker
# ---------------------------------------------------------------------------
TIMEFRAMES: dict[str, str] = {
    "1hr":  "1h",
    "4hr":  "4h",
    "1day": "1d",
    "3day": "3d",
    "1wk":  "1w",
}

# ---------------------------------------------------------------------------
# Trainer
# ---------------------------------------------------------------------------
LOOKBACK = 60   # LSTM input sequence length (candles)
EPOCHS   = 15   # training epochs per timeframe

# ---------------------------------------------------------------------------
# Futures
# ---------------------------------------------------------------------------
FUTURES_DEFAULT_LEVERAGE  = 5
FUTURES_COVER_TARGET_PCT  = 0.03   # 3% profit to cover short
FUTURES_MAX_FUNDING_RATE  = 0.0003 # skip entry if funding > 0.03% per 8h
FUTURES_LIQ_WARNING_PCT   = 0.10   # warn if liquidation within 10%
FUTURES_POLL_SECONDS      = 15

# ---------------------------------------------------------------------------
# Signal persistence
# ---------------------------------------------------------------------------
PERSISTENCE_REQUIRED = 2  # signal must hold N consecutive polls before entry
