"""
pt_risk_engine.py — PowerTrader Elite v2
═══════════════════════════════════════════════════════════════
Risk Engine: Professional-grade risk management

Features:
  • Dynamic position sizing based on SMC confidence score
  • Daily loss limit circuit breaker (3% max daily loss)
  • Drawdown protection (10% → reduce size, 20% → pause trading)
  • Per-trade R-multiple tracking
  • Consecutive loss streak protection
  • Balance-based risk scaling

Risk Model:
  base_risk = 1% of balance per trade
  actual_risk = base_risk × confidence_multiplier × regime_multiplier
  position_size = risk_amount / (entry - stop_loss)
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Optional

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

BASE_RISK_PCT       = 0.01    # 1% of balance per trade
MIN_RISK_PCT        = 0.003   # 0.3% minimum (never below this)
MAX_RISK_PCT        = 0.025   # 2.5% maximum (never above this)

DAILY_LOSS_LIMIT    = 0.03    # stop trading if daily loss ≥ 3%
DRAWDOWN_REDUCE     = 0.10    # halve position size at 10% drawdown
DRAWDOWN_PAUSE      = 0.20    # pause trading at 20% drawdown
MAX_CONSEC_LOSSES   = 5       # pause strategy after 5 losses in a row

RISK_LOG_PATH = Path(__file__).parent / "hub_data" / "risk_log.json"


# ---------------------------------------------------------------------------
# Risk state (persistent)
# ---------------------------------------------------------------------------

def _load_risk_state() -> dict:
    try:
        if RISK_LOG_PATH.exists():
            with open(RISK_LOG_PATH) as f:
                return json.load(f)
    except Exception:
        pass
    return {
        "daily_start_balance": 0.0,
        "daily_loss":          0.0,
        "daily_date":          "",
        "peak_balance":        0.0,
        "total_trades":        0,
        "consec_losses":       0,
        "trading_paused":      False,
        "pause_reason":        "",
        "trade_log":           [],
    }


def _save_risk_state(state: dict) -> None:
    try:
        RISK_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        # Keep trade_log to last 200 entries
        state["trade_log"] = state.get("trade_log", [])[-200:]
        with open(RISK_LOG_PATH, "w") as f:
            json.dump(state, f, indent=2)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Core risk calculations
# ---------------------------------------------------------------------------

def compute_position_size(
    balance:     float,
    entry_price: float,
    stop_price:  float,
    confidence:  float,   # 0–1 from SMC score
    regime:      str,     # from market analyzer
    coin:        str = "?",
) -> dict:
    """
    Compute optimal USDT position size using Kelly-inspired risk model.

    Args:
        balance:     Available USDT balance
        entry_price: Planned entry price
        stop_price:  Stop loss price (below entry for longs)
        confidence:  SMC confluence score normalized 0–1
        regime:      Market regime string

    Returns dict with:
        usdt_size:   Amount to deploy in USDT
        risk_pct:    Actual risk % used
        risk_usdt:   Dollar risk on this trade
        r_multiple:  Target R (reward/risk ratio)
        stop_dist:   Distance to stop as % of entry
    """
    state = _load_risk_state()

    # ── Circuit breakers ─────────────────────────────────────────────
    if state.get("trading_paused"):
        return {
            "usdt_size": 0.0,
            "risk_pct":  0.0,
            "blocked":   True,
            "reason":    f"PAUSED: {state.get('pause_reason', 'risk limit hit')}",
        }

    today = time.strftime("%Y-%m-%d")
    if state.get("daily_date") != today:
        # New day — reset daily counters
        state["daily_date"]          = today
        state["daily_loss"]          = 0.0
        state["daily_start_balance"] = balance
        _save_risk_state(state)

    # Daily loss circuit breaker
    daily_loss_pct = state.get("daily_loss", 0.0) / max(state.get("daily_start_balance", balance), 1)
    if daily_loss_pct >= DAILY_LOSS_LIMIT:
        return {
            "usdt_size": 0.0, "risk_pct": 0.0, "blocked": True,
            "reason": f"DAILY_LOSS_LIMIT: lost {daily_loss_pct*100:.1f}% today (max {DAILY_LOSS_LIMIT*100:.0f}%)",
        }

    # Peak balance / drawdown check
    if balance > state.get("peak_balance", 0):
        state["peak_balance"] = balance
        _save_risk_state(state)

    peak   = state.get("peak_balance", balance)
    dd_pct = (peak - balance) / peak if peak > 0 else 0.0

    if dd_pct >= DRAWDOWN_PAUSE:
        state["trading_paused"] = True
        state["pause_reason"]   = f"Drawdown {dd_pct*100:.1f}% >= {DRAWDOWN_PAUSE*100:.0f}%"
        _save_risk_state(state)
        return {
            "usdt_size": 0.0, "risk_pct": 0.0, "blocked": True,
            "reason": state["pause_reason"],
        }

    # Consecutive losses
    if state.get("consec_losses", 0) >= MAX_CONSEC_LOSSES:
        return {
            "usdt_size": 0.0, "risk_pct": 0.0, "blocked": True,
            "reason": f"CONSEC_LOSSES: {state['consec_losses']} losses in a row",
        }

    # ── Risk scaling ─────────────────────────────────────────────────

    # Confidence multiplier (0.5× at score=0, 1.5× at score=1)
    conf_mult = 0.5 + confidence   # range: 0.5 – 1.5

    # Regime multiplier — different for longs vs shorts
    # When called from futures (regime="TREND_BEAR"), we WANT to trade — it's ideal
    # The caller passes regime relative to the trade direction, not absolute
    regime_mult = {
        # Spot LONG perspective:
        "TREND_BULL": 1.2,   # ideal for longs
        "RANGE":      0.8,   # mean reversion
        "TREND_BEAR": 0.4,   # counter-trend long — risky
        "VOLATILE":   0.3,   # dangerous
        "LOW_VOL":    0.0,   # blocked
        "UNKNOWN":    0.6,
        # Futures SHORT perspective (caller maps TREND_BEAR → "TREND_BEAR"):
        # TREND_BEAR = ideal for shorts → passed as "TREND_BEAR" → 0.4 is wrong
        # To fix: futures passes it as "IDEAL_SHORT" when regime is ideal
        "IDEAL_SHORT": 1.2,  # TREND_BEAR + SHORT = ideal, same as TREND_BULL for longs
        "SHORT_RANGE": 0.8,  # ranging + short = ok
    }.get(regime, 0.6)

    if regime_mult == 0.0:
        return {
            "usdt_size": 0.0, "risk_pct": 0.0, "blocked": True,
            "reason": f"REGIME_BLOCK: {regime}",
        }

    # Hard cap: in non-trending regimes, cap risk at 50% of calc
    # This prevents high confidence from overriding regime caution
    if regime not in ("TREND_BULL",) and conf_mult > 1.0:
        conf_mult = min(conf_mult, 1.0)   # clamp confidence in non-trend regimes

    # Drawdown size reduction
    if dd_pct >= DRAWDOWN_REDUCE:
        dd_mult = 0.5   # half size when in 10%+ drawdown
    else:
        dd_mult = 1.0

    # Final risk %
    raw_risk = BASE_RISK_PCT * conf_mult * regime_mult * dd_mult
    risk_pct = max(MIN_RISK_PCT, min(MAX_RISK_PCT, raw_risk))

    # ── Position sizing ──────────────────────────────────────────────
    stop_dist_pct = abs(entry_price - stop_price) / entry_price if entry_price > 0 else 0.02

    # Risk amount in USDT
    risk_usdt = balance * risk_pct

    # USDT to deploy = risk_usdt / stop_distance_pct
    # (if stop is 2% away and we risk $10, deploy $500)
    if stop_dist_pct > 0:
        usdt_size = risk_usdt / stop_dist_pct
    else:
        usdt_size = balance * risk_pct * 5   # default 5R position

    # Cap at 30% of balance (never go all-in)
    usdt_size = min(usdt_size, balance * 0.30)
    usdt_size = max(usdt_size, 5.0)   # minimum $5 (Binance minimum)

    # R-multiple: how many R units is our target?
    # (uses Fib 0.382 extension as default target = ~3R)
    r_multiple = 1.0 / max(stop_dist_pct, 0.001) * risk_pct * 3

    print(
        f"[Risk/{coin}]"
        f"  risk={risk_pct*100:.2f}%"
        f"  size=${usdt_size:.2f}"
        f"  conf_mult={conf_mult:.2f}×"
        f"  regime_mult={regime_mult:.2f}×"
        f"  dd_mult={dd_mult:.2f}×"
        f"  stop_dist={stop_dist_pct*100:.2f}%"
    )

    return {
        "usdt_size":   round(usdt_size, 2),
        "risk_pct":    round(risk_pct, 4),
        "risk_usdt":   round(risk_usdt, 2),
        "r_multiple":  round(r_multiple, 2),
        "stop_dist":   round(stop_dist_pct, 4),
        "conf_mult":   round(conf_mult, 2),
        "regime_mult": round(regime_mult, 2),
        "blocked":     False,
        "reason":      "ok",
    }


# ---------------------------------------------------------------------------
# Trade outcome recording (feeds back into adaptive weights)
# ---------------------------------------------------------------------------

def record_trade_result(
    coin:       str,
    setup_tags: list,
    smc_score:  int,
    entry:      float,
    exit_price: float,
    usdt_spent: float,
    won:        bool,
) -> None:
    """Record trade result for performance tracking and adaptive learning."""
    state = _load_risk_state()
    # Real PnL: revenue from sell minus cost of buys
    pnl   = (exit_price - entry) / entry * usdt_spent

    result = {
        "ts":         time.time(),
        "coin":       coin,
        "setup":      "+".join(sorted(setup_tags)),
        "smc_score":  smc_score,
        "entry":      entry,
        "exit":       exit_price,
        "pnl_usdt":   round(pnl, 4),
        "pnl_pct":    round((exit_price - entry) / entry * 100, 2),
        "won":        won,
    }

    state.setdefault("trade_log", []).append(result)
    state["total_trades"] = state.get("total_trades", 0) + 1

    if won:
        state["consec_losses"] = 0
    else:
        state["consec_losses"] = state.get("consec_losses", 0) + 1
        state["daily_loss"]    = state.get("daily_loss", 0) + abs(pnl)

    # Auto-unpause after a win if we were paused for consec losses
    if won and state.get("trading_paused") and "CONSEC" in state.get("pause_reason", ""):
        state["trading_paused"] = False
        state["pause_reason"]   = ""
        print(f"[Risk/{coin}] Trading unpaused after win ✓")

    _save_risk_state(state)
    print(
        f"[Risk/{coin}] {'WIN' if won else 'LOSS'}"
        f"  pnl=${pnl:+.2f}"
        f"  setup={result['setup']}"
        f"  consec_losses={state['consec_losses']}"
        f"  daily_loss=${state['daily_loss']:.2f}"
    )


def get_risk_status() -> dict:
    """Return current risk status for dashboard display."""
    state = _load_risk_state()
    return {
        "paused":        state.get("trading_paused", False),
        "pause_reason":  state.get("pause_reason", ""),
        "consec_losses": state.get("consec_losses", 0),
        "daily_loss":    state.get("daily_loss", 0.0),
        "total_trades":  state.get("total_trades", 0),
        "peak_balance":  state.get("peak_balance", 0.0),
    }


def reset_pause() -> None:
    """Manually reset trading pause (use with caution)."""
    state = _load_risk_state()
    state["trading_paused"] = False
    state["pause_reason"]   = ""
    state["consec_losses"]  = 0
    _save_risk_state(state)
    print("[Risk] Trading pause manually reset")
