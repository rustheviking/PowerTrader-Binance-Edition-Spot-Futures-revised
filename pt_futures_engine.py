"""
pt_futures_engine.py — PowerTrader Binance Edition
Unified Futures Engine — Institutional Pipeline

8-step pipeline, both LONG and SHORT in one coherent system:

  Step 1  MarketScanner    — universe + live indicators
  Step 2  SMCEngine        — BOS/CHoCH, FVG, OB, sweeps, EQH/L
  Step 3  ScoringAI        — adaptive weighted confluence (direction-aware)
  Step 4  PortfolioSelector— top-N per direction, sector-diversified
  Step 5  RotationManager  — KEEP / ROTATE_OUT / NEW_ENTRY decisions
  Step 6  RiskEngine       — sizing, daily-loss, drawdown, consec-loss gates
  Step 7  ExecutionSystem  — open / DCA / close (LONG & SHORT unified)
  Step 8  LearningSystem   — outcome recording, weight adaptation

Design principles:
  • UNIFIED positions  — one dict  {coin: Position}  with side=LONG|SHORT
  • NO CONFLICTS       — can't hold LONG + SHORT on same coin simultaneously
  • DIRECTION-AWARE    — same SMC data scores both directions differently
  • RISK-FIRST         — max-loss known before any order is placed
  • IMMEDIATE writes   — state files updated atomically on every change
"""

from __future__ import annotations

import json
import math
import os
import sys
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# ── Bootstrap ─────────────────────────────────────────────────────────────────
_ROOT = Path(__file__).parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from core.constants import (
    BASE_DIR, DCA_ALLOC_MULTIPLIERS,
    FUTURES_MAX_FUNDING_RATE, FUTURES_LIQ_WARNING_PCT, FUTURES_POLL_SECONDS,
)
from core.settings import load_settings, coin_list
from core.ipc import read_signals, read_runner_ready

HUB_DIR = BASE_DIR / "hub_data"
HUB_DIR.mkdir(parents=True, exist_ok=True)

# Unified state files (replaces 4 separate short/long files)
POSITIONS_PATH  = HUB_DIR / "futures_positions.json"
PORTFOLIO_PATH  = HUB_DIR / "futures_portfolio.json"
HISTORY_PATH    = HUB_DIR / "futures_history.jsonl"
SELECTION_PATH  = HUB_DIR / "futures_selection.json"
WEIGHTS_PATH    = HUB_DIR / "futures_weights.json"
RISK_PATH       = HUB_DIR / "futures_risk.json"


# ═════════════════════════════════════════════════════════════════════════════
# Data structures
# ═════════════════════════════════════════════════════════════════════════════

@dataclass
class Position:
    """A single open futures position — LONG or SHORT."""
    coin:          str
    side:          str    # "LONG" or "SHORT"
    entry_price:   float  = 0.0
    avg_entry:     float  = 0.0
    total_margin:  float  = 0.0
    leverage:      int    = 1
    dca_index:     int    = 0
    dca_times:     List[float] = field(default_factory=list)
    has_dca:       bool   = False
    # Entry context for learning
    smc_score:     int    = 0
    smc_quality:   str    = "C"
    choch:         bool   = False
    sweep:         bool   = False
    fvg:           bool   = False
    ob:            bool   = False
    regime_4h:     str    = "UNKNOWN"
    entry_ts:      float  = 0.0

    def pnl_pct(self, current_price: float) -> float:
        if self.avg_entry <= 0: return 0.0
        raw = (current_price - self.avg_entry) / self.avg_entry * 100
        return raw if self.side == "LONG" else -raw

    def unrealised_usdt(self, current_price: float) -> float:
        return self.total_margin * (self.pnl_pct(current_price) / 100) * self.leverage

    def to_dict(self) -> dict:
        return asdict(self)

    @staticmethod
    def from_dict(d: dict) -> "Position":
        d2 = {k: v for k, v in d.items() if k in Position.__dataclass_fields__}
        return Position(**d2)


@dataclass
class CoinScore:
    """Scoring result for one coin — both directions computed simultaneously."""
    coin:        str
    short_score: float = 0.0   # 0-20 — how good for SHORT
    long_score:  float = 0.0   # 0-20 — how good for LONG
    confidence:  float = 0.0   # 0-1 combined
    rsi:         float = 50.0
    regime_4h:   str   = "UNKNOWN"
    regime_1d:   str   = "UNKNOWN"
    htf_bias:    str   = "neutral"
    fib_zone:    str   = "NEUTRAL"
    smc_score:   int   = 0
    smc_quality: str   = "C"
    choch:       bool  = False
    sweep:       bool  = False
    fvg:         bool  = False
    ob:          bool  = False
    funding:     float = 0.0
    max_short:   int   = 0
    max_long:    int   = 0
    rejected:    bool  = False
    reject_reason:str  = ""

    @property
    def best_side(self) -> str:
        return "SHORT" if self.short_score >= self.long_score else "LONG"

    @property
    def best_score(self) -> float:
        return max(self.short_score, self.long_score)


# ═════════════════════════════════════════════════════════════════════════════
# Step 1 — MarketScanner
# ═════════════════════════════════════════════════════════════════════════════

class MarketScanner:
    """
    Reads live thinker signals + indicators for all monitored coins.
    No extra API calls — reuses what pt_thinker already computed.
    """

    def scan(self, coins: List[str]) -> Dict[str, dict]:
        """Return {coin: indicator_dict} for all coins."""
        try:
            signals = read_signals()
        except Exception:
            signals = {}

        result = {}
        for coin in coins:
            cs  = signals.get(coin, {})
            ind = cs.get("_indicators", {})

            max_short = max(
                (v[1] for k, v in cs.items()
                 if not k.startswith("_") and isinstance(v, (list, tuple)) and len(v) >= 2),
                default=0)
            max_long  = max(
                (v[0] for k, v in cs.items()
                 if not k.startswith("_") and isinstance(v, (list, tuple)) and len(v) >= 2),
                default=0)

            result[coin] = {
                "max_short":   max_short,
                "max_long":    max_long,
                "rsi":         float(ind.get("rsi",         50.0)),
                "above_ema":   bool(ind.get("above_ema",    False)),
                "vol_ratio":   float(ind.get("volume_ratio",1.0)),
                "macd_bull":   bool(ind.get("macd_bullish", False)),
                "smc_score":   int(ind.get("smc_score",     0)),
                "smc_quality": str(ind.get("smc_quality",   "C")),
                "smc_trend":   str(ind.get("smc_trend",     "neutral")),
                "choch":       bool(ind.get("smc_choch",    False)),
                "sweep":       bool(ind.get("smc_sweep",    False)),
                "fvg":         bool(ind.get("smc_fvg",      False)),
                "ob":          bool(ind.get("smc_ob",       False)),
                "regime_4h":   str(ind.get("regime_4h",     "UNKNOWN")),
                "regime_1d":   str(ind.get("regime_1d",     "UNKNOWN")),
                "htf_bias":    str(ind.get("htf_bias",      "neutral")),
                "fib_zone":    str(ind.get("fib_zone",      "NEUTRAL")),
                "fib_ok":      bool(ind.get("fib_ok",       True)),
                "regime_ok":   bool(ind.get("regime_ok",    True)),
                "persistent":  bool(ind.get("signal_persistent", False)),
                "persist_cnt": int(ind.get("persistence_count",  0)),
                "stab_mult":   float(ind.get("stab_mult",   1.0)),
            }
        return result


# ═════════════════════════════════════════════════════════════════════════════
# Step 2 — SMCEngine
# ═════════════════════════════════════════════════════════════════════════════

class SMCEngine:
    """
    Interprets SMC indicators from the thinker for both directions.
    Key insight: same CHoCH/FVG/OB/sweep data means different things
    for LONG vs SHORT.
    """

    def evaluate(self, ind: dict) -> dict:
        """
        Returns direction-specific SMC analysis.
        For LONG: bullish CHoCH, bullish FVG, demand OB, sweep-low = positive
        For SHORT: bearish trend, overbought, supply zone = positive
        """
        smc   = ind.get("smc_score", 0)
        trend = ind.get("smc_trend", "neutral")
        bias  = ind.get("htf_bias",  "neutral")
        choch = ind.get("choch",     False)
        sweep = ind.get("sweep",     False)
        fvg   = ind.get("fvg",       False)
        ob    = ind.get("ob",        False)
        rsi   = ind.get("rsi",       50.0)
        fib   = ind.get("fib_zone",  "NEUTRAL")
        regime= ind.get("regime_4h", "UNKNOWN")
        stab  = ind.get("stab_mult", 1.0)

        # ── LONG confluence ───────────────────────────────────────────────
        # Strong when: bullish structure, oversold RSI, demand zone, sweep-low
        long_factors = []
        long_score   = 0.0

        if trend == "bullish":            long_score += 3.0; long_factors.append("bullish_trend")
        if bias  == "bullish":            long_score += 2.0; long_factors.append("bullish_bias")
        if choch and trend == "bullish":  long_score += 2.0; long_factors.append("bull_choch")
        if sweep:                         long_score += 2.0; long_factors.append("sweep_low")
        if fvg:                           long_score += 1.5; long_factors.append("bull_fvg")
        if ob:                            long_score += 1.5; long_factors.append("demand_ob")
        if rsi < 35:                      long_score += 2.0; long_factors.append(f"oversold_rsi{rsi:.0f}")
        elif rsi < 45:                    long_score += 1.0; long_factors.append(f"low_rsi{rsi:.0f}")
        if fib in ("GOLDEN","DEEP"):      long_score += 1.5; long_factors.append(f"fib_{fib}")
        if fib == "PULLBACK":             long_score += 1.0; long_factors.append("fib_pullback")
        if regime in ("RANGE","TREND_BULL"): long_score += 1.0; long_factors.append(f"regime_{regime}")

        # Apply stability multiplier
        long_score = round(long_score * stab, 2)

        # ── SHORT confluence ──────────────────────────────────────────────
        # Strong when: bearish structure, overbought RSI, supply zone
        short_factors = []
        short_score   = 0.0

        if trend == "bearish":            short_score += 3.0; short_factors.append("bearish_trend")
        if bias  == "bearish":            short_score += 2.0; short_factors.append("bearish_bias")
        if choch and trend == "bearish":  short_score += 2.0; short_factors.append("bear_choch")
        if sweep:                         short_score += 1.5; short_factors.append("sweep_high")
        if rsi > 70:                      short_score += 2.0; short_factors.append(f"overbought_rsi{rsi:.0f}")
        elif rsi > 60:                    short_score += 1.0; short_factors.append(f"high_rsi{rsi:.0f}")
        if fib == "OVERBOUGHT":           short_score += 2.0; short_factors.append("fib_overbought")
        if regime in ("TREND_BEAR","RANGE"): short_score += 1.0; short_factors.append(f"regime_{regime}")
        # Use smc_score as base for shorts (thinker scores bullish → invert for short context)
        # But reward high smc_score universally (strong structure = clear market)
        if smc >= 7:                      short_score += 2.0; short_factors.append("strong_smc")
        elif smc >= 4:                    short_score += 1.0; short_factors.append("moderate_smc")

        short_score = round(short_score * stab, 2)

        return {
            "long_score":    long_score,
            "long_factors":  long_factors,
            "short_score":   short_score,
            "short_factors": short_factors,
            "smc_score":     smc,
            "smc_quality":   ind.get("smc_quality", "C"),
        }


# ═════════════════════════════════════════════════════════════════════════════
# Step 3 — ScoringAI
# ═════════════════════════════════════════════════════════════════════════════

# Default weights — adapted by LearningSystem over time
DEFAULT_WEIGHTS = {
    "smc":       0.30,   # SMC confluence score
    "regime":    0.25,   # market regime alignment
    "rsi":       0.15,   # RSI positioning
    "fib":       0.15,   # Fibonacci zone
    "persistence":0.15,  # signal persistence
}

class ScoringAI:
    """
    Combines scanner + SMC data into final LONG/SHORT scores using
    adaptive weights. Scores update as the LearningSystem records outcomes.
    """

    def __init__(self):
        self._weights = self._load_weights()

    def _load_weights(self) -> dict:
        try:
            if WEIGHTS_PATH.exists():
                w = json.loads(WEIGHTS_PATH.read_text())
                # Merge with defaults (new keys get default weight)
                return {**DEFAULT_WEIGHTS, **w}
        except Exception:
            pass
        return dict(DEFAULT_WEIGHTS)

    def score(self, coin: str, ind: dict, smc_eval: dict,
              settings: dict) -> CoinScore:
        """
        Produce a CoinScore for both LONG and SHORT simultaneously.
        All gates are evaluated — result includes rejection reason if failed.
        """
        trade_start       = int(settings.get("trade_start_level", 3))
        short_rsi_gate    = float(settings.get("futures_short_rsi_gate", 55.0))
        long_rsi_gate     = float(settings.get("futures_long_rsi_gate",  45.0))
        max_funding_rate  = float(settings.get("futures_max_funding_rate",
                                               FUTURES_MAX_FUNDING_RATE))

        max_short    = ind.get("max_short", 0)
        max_long     = ind.get("max_long",  0)
        rsi          = ind.get("rsi",       50.0)
        regime_ok    = ind.get("regime_ok", True)
        persistent   = ind.get("persistent",False)
        persist_cnt  = ind.get("persist_cnt",0)
        htf_bias     = ind.get("htf_bias",  "neutral")
        fib_zone     = ind.get("fib_zone",  "NEUTRAL")
        smc_score    = ind.get("smc_score", 0)

        cs = CoinScore(
            coin        = coin,
            rsi         = rsi,
            regime_4h   = ind.get("regime_4h", "UNKNOWN"),
            regime_1d   = ind.get("regime_1d", "UNKNOWN"),
            htf_bias    = htf_bias,
            fib_zone    = fib_zone,
            smc_score   = smc_score,
            smc_quality = ind.get("smc_quality","C"),
            choch       = ind.get("choch",  False),
            sweep       = ind.get("sweep",  False),
            fvg         = ind.get("fvg",    False),
            ob          = ind.get("ob",     False),
            max_short   = max_short,
            max_long    = max_long,
        )

        w = self._weights

        # ── SHORT score (0-20) ────────────────────────────────────────────
        if max_short >= trade_start and rsi > short_rsi_gate:
            raw_short = smc_eval["short_score"]   # 0-15 from SMC
            # Add weighted signal strength (0-5)
            sig_norm  = min(max_short / 5.0, 1.0)
            raw_short += sig_norm * 5.0
            # Scale by weights
            cs.short_score = round(min(raw_short, 20.0) * w["smc"]
                                   + (5.0 if regime_ok else 0.0) * w["regime"]
                                   + (5.0 if rsi > short_rsi_gate else 0.0) * w["rsi"]
                                   + (5.0 if fib_zone == "OVERBOUGHT" else
                                      2.5 if fib_zone == "NEUTRAL" else 0.0) * w["fib"]
                                   + (5.0 if persistent else persist_cnt*2.5) * w["persistence"],
                               2)
            # Normalise to 0-20
            cs.short_score = min(cs.short_score * 4.0, 20.0)

        # ── LONG score (0-20) ─────────────────────────────────────────────
        if max_long >= trade_start and rsi < long_rsi_gate:
            raw_long  = smc_eval["long_score"]    # 0-15 from SMC
            sig_norm  = min(max_long / 5.0, 1.0)
            raw_long += sig_norm * 5.0
            cs.long_score = round(min(raw_long, 20.0) * w["smc"]
                                  + (5.0 if regime_ok else 0.0) * w["regime"]
                                  + (5.0 if rsi < long_rsi_gate else 0.0) * w["rsi"]
                                  + (5.0 if fib_zone in ("GOLDEN","DEEP") else
                                     2.5 if fib_zone == "PULLBACK" else 0.0) * w["fib"]
                                  + (5.0 if persistent else persist_cnt*2.5) * w["persistence"],
                              2)
            cs.long_score = min(cs.long_score * 4.0, 20.0)

        # ── Confidence ────────────────────────────────────────────────────
        best = cs.best_score
        cs.confidence = round(min(best / 20.0, 1.0), 3)

        return cs

    def update_weights(self, new_weights: dict) -> None:
        self._weights = {**self._weights, **new_weights}
        try:
            WEIGHTS_PATH.write_text(json.dumps(self._weights, indent=2))
        except Exception:
            pass


# ═════════════════════════════════════════════════════════════════════════════
# Step 4 — PortfolioSelector
# ═════════════════════════════════════════════════════════════════════════════

class PortfolioSelector:
    """
    Picks top-N coins per direction, enforcing:
      • No coin appears as both LONG and SHORT candidate
      • Sector diversification (no more than 2 per sector)
      • Minimum score threshold
    """

    # Coin → sector mapping (expandable)
    SECTORS = {
        "BTC": "L1_major", "ETH": "L1_major",
        "BNB": "exchange",  "OKB": "exchange",
        "SOL": "L1_alt",   "AVAX":"L1_alt",  "NEAR":"L1_alt",
        "ARB": "L2",       "OP":  "L2",      "MATIC":"L2",
        "XRP": "payments", "XLM": "payments","ALGO": "payments",
        "DOGE":"meme",     "SHIB":"meme",    "PEPE": "meme",
        "LINK":"oracle",   "UNI": "defi",    "AAVE": "defi",
    }
    MAX_PER_SECTOR = 2
    MIN_SCORE      = 5.0   # minimum score to be selectable

    def select(
        self,
        scores:  List[CoinScore],
        top_n:   int,
        settings: dict,
    ) -> Tuple[List[CoinScore], List[CoinScore], List[dict]]:
        """
        Returns (short_candidates, long_candidates, rejected_list).
        A coin can appear in EITHER list but not both.
        """
        rejected = []
        sector_count: Dict[str, int] = {}

        # Sort by best_score descending
        eligible = [s for s in scores if s.best_score >= self.MIN_SCORE]
        eligible.sort(key=lambda s: s.best_score, reverse=True)

        shorts: List[CoinScore] = []
        longs:  List[CoinScore] = []
        assigned: set = set()   # coins already given a direction

        for cs in eligible:
            if cs.coin in assigned:
                continue
            sector = self.SECTORS.get(cs.coin, "other")
            sc     = sector_count.get(sector, 0)
            if sc >= self.MAX_PER_SECTOR:
                rejected.append({"coin": cs.coin,
                                  "reason": f"sector cap ({sector}={sc})"})
                continue
            # Assign to the direction with the higher score
            if cs.short_score >= cs.long_score and cs.short_score >= self.MIN_SCORE:
                if len(shorts) < top_n:
                    shorts.append(cs)
                    assigned.add(cs.coin)
                    sector_count[sector] = sc + 1
            elif cs.long_score > cs.short_score and cs.long_score >= self.MIN_SCORE:
                if len(longs) < top_n:
                    longs.append(cs)
                    assigned.add(cs.coin)
                    sector_count[sector] = sc + 1
            else:
                rejected.append({"coin": cs.coin,
                                  "reason": f"score too low (S={cs.short_score:.1f} L={cs.long_score:.1f})"})

        return shorts, longs, rejected


# ═════════════════════════════════════════════════════════════════════════════
# Step 5 — RotationManager
# ═════════════════════════════════════════════════════════════════════════════

class RotationManager:
    """
    Manages existing positions against new selection.
    Decisions: KEEP / ROTATE_OUT / SCORE_DECAY_EXIT / REGIME_FLIP_EXIT
    """

    SCORE_DECAY_THRESHOLD = 3.0   # exit if score drops below this
    KEEP_THRESHOLD        = 5.0   # keep if score stays above this

    def decide(
        self,
        positions:   Dict[str, Position],
        new_shorts:  List[CoinScore],
        new_longs:   List[CoinScore],
        current_scores: Dict[str, CoinScore],
    ) -> Dict[str, str]:
        """
        Returns {coin: decision} for all open positions.
        Possible decisions: KEEP, ROTATE_OUT, SCORE_DECAY, REGIME_FLIP
        """
        short_syms = {s.coin for s in new_shorts}
        long_syms  = {s.coin for s in new_longs}
        decisions  = {}

        for coin, pos in positions.items():
            cs = current_scores.get(coin)
            if cs is None:
                decisions[coin] = "KEEP"   # no fresh data — hold
                continue

            # Score for the current direction
            cur_score = cs.short_score if pos.side == "SHORT" else cs.long_score

            # Regime flip: coin now strongly biased opposite direction
            if pos.side == "SHORT" and cs.htf_bias == "bullish" and cs.long_score > 10:
                decisions[coin] = "REGIME_FLIP"
            elif pos.side == "LONG" and cs.htf_bias == "bearish" and cs.short_score > 10:
                decisions[coin] = "REGIME_FLIP"
            # Score decayed below exit threshold
            elif cur_score < self.SCORE_DECAY_THRESHOLD:
                decisions[coin] = "SCORE_DECAY"
            # No longer in selection AND score below keep threshold
            elif (pos.side == "SHORT" and coin not in short_syms
                  and cur_score < self.KEEP_THRESHOLD):
                decisions[coin] = "ROTATE_OUT"
            elif (pos.side == "LONG" and coin not in long_syms
                  and cur_score < self.KEEP_THRESHOLD):
                decisions[coin] = "ROTATE_OUT"
            else:
                decisions[coin] = "KEEP"

        return decisions


# ═════════════════════════════════════════════════════════════════════════════
# Step 6 — RiskEngine
# ═════════════════════════════════════════════════════════════════════════════

class RiskEngine:
    """
    Position sizing + circuit breakers.
    Always answers: how much USDT can I risk on this trade?
    """

    DAILY_LOSS_LIMIT   = 0.03   # 3% of balance
    DRAWDOWN_PAUSE     = 0.15   # pause at 15% drawdown
    DRAWDOWN_REDUCE    = 0.08   # half size at 8%
    MAX_CONSEC_LOSSES  = 4
    BASE_RISK_PCT      = 0.01   # 1% per trade
    MAX_RISK_PCT       = 0.025  # 2.5% max
    MIN_RISK_PCT       = 0.003  # 0.3% min

    def __init__(self):
        self._state = self._load()

    def _load(self) -> dict:
        try:
            if RISK_PATH.exists():
                return json.loads(RISK_PATH.read_text())
        except Exception:
            pass
        return {"daily_loss":0.0,"daily_date":"","peak_balance":0.0,
                "consec_losses":0,"paused":False,"pause_reason":"",
                "total_trades":0}

    def _save(self) -> None:
        try:
            tmp = RISK_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._state, indent=2))
            tmp.replace(RISK_PATH)
        except Exception:
            pass

    def check_gates(self, balance: float) -> Tuple[bool, str]:
        """Returns (allowed, reason). False = all entries blocked."""
        s = self._state
        today = time.strftime("%Y-%m-%d")

        # Reset daily counters
        if s.get("daily_date") != today:
            s["daily_loss"] = 0.0
            s["daily_date"] = today
            self._save()

        if s.get("paused"):
            return False, f"PAUSED: {s.get('pause_reason','')}"

        # Daily loss gate
        start_bal = s.get("daily_start_balance", balance)
        if balance > 0 and s["daily_loss"] / max(balance, 1) >= self.DAILY_LOSS_LIMIT:
            s["paused"] = True
            s["pause_reason"] = f"Daily loss {s['daily_loss']:.2f} ≥ {self.DAILY_LOSS_LIMIT*100:.0f}% limit"
            self._save()
            return False, s["pause_reason"]

        # Drawdown gate
        peak = max(s.get("peak_balance", balance), balance)
        s["peak_balance"] = peak
        dd   = (peak - balance) / peak if peak > 0 else 0.0
        if dd >= self.DRAWDOWN_PAUSE:
            s["paused"] = True
            s["pause_reason"] = f"Drawdown {dd*100:.1f}% ≥ {self.DRAWDOWN_PAUSE*100:.0f}%"
            self._save()
            return False, s["pause_reason"]

        # Consecutive losses gate
        if s.get("consec_losses", 0) >= self.MAX_CONSEC_LOSSES:
            return False, f"Consec losses: {s['consec_losses']}"

        return True, "ok"

    def size_position(
        self,
        balance:    float,
        confidence: float,   # 0-1 from ScoringAI
        score:      float,   # 0-20
        regime:     str,
    ) -> dict:
        """
        Kelly-inspired position sizing.
        Returns {usdt_size, risk_pct, blocked, reason}
        """
        allowed, reason = self.check_gates(balance)
        if not allowed:
            return {"usdt_size": 0.0, "risk_pct": 0.0, "blocked": True, "reason": reason}

        # Confidence multiplier (0.5 at conf=0, 1.5 at conf=1)
        conf_mult  = 0.5 + confidence

        # Regime multiplier
        regime_mult = {
            "TREND_BULL": 1.2, "TREND_BEAR": 1.2,   # clear trend = good for both
            "RANGE":      0.9,
            "VOLATILE":   0.4,
            "LOW_VOL":    0.0,
        }.get(regime, 0.7)

        if regime_mult == 0.0:
            return {"usdt_size":0.0,"risk_pct":0.0,"blocked":True,"reason":f"REGIME_BLOCK:{regime}"}

        # Drawdown size reduction
        peak = self._state.get("peak_balance", balance)
        dd   = (peak - balance) / peak if peak > 0 else 0.0
        dd_mult = 0.5 if dd >= self.DRAWDOWN_REDUCE else 1.0

        raw_risk = self.BASE_RISK_PCT * conf_mult * regime_mult * dd_mult
        risk_pct = max(self.MIN_RISK_PCT, min(self.MAX_RISK_PCT, raw_risk))
        usdt     = max(5.0, min(balance * risk_pct, balance * 0.25))

        return {
            "usdt_size": round(usdt, 2),
            "risk_pct":  round(risk_pct, 4),
            "blocked":   False,
            "reason":    "ok",
        }

    def record_outcome(self, won: bool, pnl_usdt: float) -> None:
        s = self._state
        s["total_trades"] = s.get("total_trades", 0) + 1
        if won:
            s["consec_losses"] = 0
            # Auto-unpause on win
            if s.get("paused") and "Consec" in s.get("pause_reason",""):
                s["paused"]       = False
                s["pause_reason"] = ""
        else:
            s["consec_losses"] = s.get("consec_losses", 0) + 1
            s["daily_loss"]    = s.get("daily_loss", 0.0) + abs(pnl_usdt)
        self._save()

    @property
    def status(self) -> dict:
        return {
            "paused":        self._state.get("paused",       False),
            "pause_reason":  self._state.get("pause_reason", ""),
            "consec_losses": self._state.get("consec_losses",0),
            "daily_loss":    self._state.get("daily_loss",   0.0),
            "total_trades":  self._state.get("total_trades", 0),
        }


# ═════════════════════════════════════════════════════════════════════════════
# Step 7 — ExecutionSystem
# ═════════════════════════════════════════════════════════════════════════════

class ExecutionSystem:
    """
    Opens, DCA's, and closes LONG and SHORT positions using the same interface.
    All actions write state immediately so hub sees changes within milliseconds.
    """

    def __init__(self, client):
        self.client = client

    # ── State I/O ─────────────────────────────────────────────────────────

    def load_positions(self) -> Dict[str, Position]:
        try:
            if POSITIONS_PATH.exists():
                raw = json.loads(POSITIONS_PATH.read_text())
                return {k: Position.from_dict(v) for k, v in raw.items()
                        if isinstance(v, dict)}
        except Exception:
            pass
        return {}

    def save_positions(self, positions: Dict[str, Position]) -> None:
        try:
            data = {k: v.to_dict() for k, v in positions.items()}
            tmp  = POSITIONS_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=2))
            tmp.replace(POSITIONS_PATH)
        except Exception as e:
            print(f"[Exec] Position save error: {e}")

    def load_portfolio(self) -> dict:
        try:
            if PORTFOLIO_PATH.exists():
                return json.loads(PORTFOLIO_PATH.read_text())
        except Exception:
            pass
        return {"deployed": {}, "total_start_balance": 0.0}

    def save_portfolio(self, port: dict) -> None:
        try:
            tmp = PORTFOLIO_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(port, indent=2))
            tmp.replace(PORTFOLIO_PATH)
        except Exception:
            pass

    def append_history(self, record: dict) -> None:
        try:
            with open(HISTORY_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(record) + "\n")
        except Exception:
            pass

    # ── Validation ────────────────────────────────────────────────────────

    def validate_positions(self, positions: Dict[str, Position]) -> Dict[str, Position]:
        """
        Check each claimed position against live Binance.
        Clear stale entries (manually closed, liquidated, etc.)
        """
        clean = {}
        dirty = False
        for coin, pos in positions.items():
            try:
                live = self.client.get_position(coin)
                qty  = abs(float(live.get("position_amt", 0))) if live else 0.0
                if qty > 1e-6:
                    clean[coin] = pos   # confirmed on exchange
                else:
                    print(f"[Exec] {coin} STALE ({pos.side}) — no Binance position, clearing")
                    dirty = True
            except Exception as e:
                print(f"[Exec] {coin} validation error: {e} — keeping")
                clean[coin] = pos   # keep on API error
        return clean, dirty

    # ── Open ──────────────────────────────────────────────────────────────

    def open_position(
        self,
        coin:      str,
        side:      str,          # "LONG" or "SHORT"
        usdt:      float,
        leverage:  int,
        cs:        CoinScore,
        positions: Dict[str, Position],
        portfolio: dict,
    ) -> bool:
        """Open a new position. Returns True on success."""
        if coin in positions:
            print(f"[Exec] {coin} already has a {positions[coin].side} position — skip")
            return False

        try:
            if side == "SHORT":
                self.client.open_short(coin, usdt, leverage)
            else:
                self.client.open_long(coin, usdt, leverage)
        except Exception as e:
            print(f"[Exec] {coin} {side} open failed: {e}")
            return False

        # Pull actual entry from Binance
        try:
            live         = self.client.get_position(coin)
            actual_entry = float(live["entry_price"]) if live else 0.0
        except Exception:
            actual_entry = self.client.get_mark_price(coin)

        pos = Position(
            coin         = coin,
            side         = side,
            entry_price  = actual_entry,
            avg_entry    = actual_entry,
            total_margin = usdt,
            leverage     = leverage,
            smc_score    = cs.smc_score,
            smc_quality  = cs.smc_quality,
            choch        = cs.choch,
            sweep        = cs.sweep,
            fvg          = cs.fvg,
            ob           = cs.ob,
            regime_4h    = cs.regime_4h,
            entry_ts     = time.time(),
        )
        positions[coin] = pos
        portfolio.setdefault("deployed", {})[coin] = (
            portfolio["deployed"].get(coin, 0.0) + usdt)

        self.save_positions(positions)
        self.save_portfolio(portfolio)
        self.append_history({
            "ts": time.time(), "coin": coin, "side": side,
            "action": "OPEN", "price": actual_entry, "usdt": usdt,
            "leverage": leverage, "smc_score": cs.smc_score,
            "smc_quality": cs.smc_quality, "regime_4h": cs.regime_4h,
        })

        print(
            f"[Exec] OPEN {side} {coin}"
            f"  @ ${actual_entry:,.4f}  ${usdt:.2f}×{leverage}"
            f"  SMC={cs.smc_score}/9 Q={cs.smc_quality}"
        )
        self._telegram(
            f"{'📈' if side=='LONG' else '📉'} <b>{side} {coin}</b>\n"
            f"Entry: <code>${actual_entry:,.4f}</code>\n"
            f"Margin: <code>${usdt:.2f}</code> {leverage}×\n"
            f"SMC: {cs.smc_score}/9 Q={cs.smc_quality}"
        )
        return True

    # ── DCA ───────────────────────────────────────────────────────────────

    def add_to_position(
        self,
        coin:      str,
        usdt:      float,
        positions: Dict[str, Position],
        portfolio: dict,
        settings:  dict,
    ) -> bool:
        """DCA into an existing position. Returns True on success."""
        pos = positions.get(coin)
        if not pos: return False

        max_dca     = int(settings.get("max_dca_buys_per_24h", 2))
        cutoff      = time.time() - 86_400
        recent_dca  = [t for t in pos.dca_times if t > cutoff]
        if len(recent_dca) >= max_dca:
            print(f"[Exec] {coin} DCA rate limit ({len(recent_dca)}/{max_dca}/24h)")
            return False

        # Liquidation safety check before DCA
        if not self.client.is_safe_to_add(coin, FUTURES_LIQ_WARNING_PCT):
            print(f"[Exec] {coin} DCA blocked — liquidation too close")
            return False

        try:
            if pos.side == "SHORT":
                self.client.add_short(coin, usdt, pos.leverage)
            else:
                self.client.add_long(coin, usdt, pos.leverage)
        except Exception as e:
            print(f"[Exec] {coin} DCA failed: {e}")
            return False

        # Update avg_entry from Binance
        try:
            live = self.client.get_position(coin)
            if live: pos.avg_entry = float(live["entry_price"])
        except Exception:
            pass

        pos.total_margin += usdt
        pos.dca_index    += 1
        pos.dca_times     = recent_dca + [time.time()]
        pos.has_dca       = True
        portfolio.setdefault("deployed",{})[coin] = (
            portfolio["deployed"].get(coin, 0.0) + usdt)

        self.save_positions(positions)
        self.save_portfolio(portfolio)

        cur_price = 0.0
        try: cur_price = self.client.get_mark_price(coin)
        except Exception: pass

        pnl = pos.pnl_pct(cur_price) if cur_price else 0.0
        print(f"[Exec] DCA#{pos.dca_index} {pos.side} {coin}  +${usdt:.2f}  avg=${pos.avg_entry:.4f}  pnl={pnl:+.2f}%")
        self.append_history({
            "ts": time.time(), "coin": coin, "side": pos.side,
            "action": "DCA", "usdt": usdt, "dca_index": pos.dca_index,
            "avg_entry": pos.avg_entry, "pnl_pct": pnl,
        })
        return True

    # ── Close ─────────────────────────────────────────────────────────────

    def close_position(
        self,
        coin:      str,
        reason:    str,
        positions: Dict[str, Position],
        portfolio: dict,
        risk:      RiskEngine,
    ) -> bool:
        """Close an entire position. Returns True on success."""
        pos = positions.get(coin)
        if not pos: return False

        try:
            cur_price = self.client.get_mark_price(coin)
        except Exception:
            cur_price = pos.avg_entry

        try:
            if pos.side == "SHORT":
                self.client.close_short(coin)
            else:
                self.client.close_long(coin)
        except Exception as e:
            print(f"[Exec] {coin} close failed: {e}")
            return False

        pnl_pct   = pos.pnl_pct(cur_price)
        pnl_usdt  = pos.unrealised_usdt(cur_price)
        won        = pnl_usdt > 0

        print(
            f"[Exec] CLOSE {pos.side} {coin}"
            f"  @ ${cur_price:,.4f}  pnl={pnl_pct:+.2f}%  ${pnl_usdt:+.2f}"
            f"  reason={reason}"
        )
        self.append_history({
            "ts": time.time(), "coin": coin, "side": pos.side,
            "action": "CLOSE", "reason": reason,
            "price": cur_price, "avg_entry": pos.avg_entry,
            "usdt": pos.total_margin, "dca_index": pos.dca_index,
            "pnl_pct": pnl_pct, "pnl_usdt": pnl_usdt,
            "smc_score": pos.smc_score, "smc_quality": pos.smc_quality,
        })

        risk.record_outcome(won, pnl_usdt)
        portfolio.setdefault("deployed",{})[coin] = 0.0
        del positions[coin]

        self.save_positions(positions)
        self.save_portfolio(portfolio)

        emoji = "💰" if won else "📉"
        self._telegram(
            f"{emoji} <b>CLOSE {pos.side} {coin}</b>\n"
            f"Price: <code>${cur_price:,.4f}</code>\n"
            f"P&L:   <code>{pnl_pct:+.2f}%  (${pnl_usdt:+.2f})</code>\n"
            f"Reason: {reason}"
        )
        return True

    def _telegram(self, msg: str) -> None:
        try:
            import pt_telegram as tg
            tg.send(msg)
        except Exception:
            pass


# ═════════════════════════════════════════════════════════════════════════════
# Step 8 — LearningSystem
# ═════════════════════════════════════════════════════════════════════════════

class LearningSystem:
    """
    Reads trade history and adapts ScoringAI weights.
    Runs once per N ticks — not every cycle.
    """

    ADAPT_EVERY  = 20   # adapt weights every 20 closed trades
    MIN_TRADES   = 10   # need at least 10 trades before adapting
    SMOOTH_ALPHA = 0.2  # weight update smoothing (20% toward target)

    def __init__(self, scorer: ScoringAI):
        self._scorer = scorer
        self._last_count = 0

    def maybe_adapt(self) -> bool:
        """Check history and adapt weights if enough new trades. Returns True if adapted."""
        history = self._load_history()
        closes  = [r for r in history if r.get("action") == "CLOSE"]
        n       = len(closes)

        if n < self.MIN_TRADES:
            return False
        if n - self._last_count < self.ADAPT_EVERY:
            return False

        self._last_count = n
        self._adapt(closes)
        return True

    def _load_history(self) -> List[dict]:
        records = []
        try:
            if HISTORY_PATH.exists():
                for line in HISTORY_PATH.read_text().splitlines():
                    try: records.append(json.loads(line))
                    except Exception: pass
        except Exception:
            pass
        return records

    def _adapt(self, closes: List[dict]) -> None:
        """
        Compute per-factor win rates from recent 50 closed trades.
        Update ScoringAI weights proportionally.
        """
        recent = closes[-50:]   # last 50 for recency bias
        if not recent: return

        # Track wins per SMC quality grade
        grade_wins: Dict[str, list] = {"A":[], "B":[], "C":[]}
        regime_wins: Dict[str, list] = {}
        smc_wins: list = []   # (smc_score, won)

        for r in recent:
            won     = r.get("pnl_usdt", 0) > 0
            grade   = r.get("smc_quality", "C")
            regime  = r.get("regime_4h",   "UNKNOWN")
            score   = r.get("smc_score",   0)

            if grade in grade_wins: grade_wins[grade].append(won)
            regime_wins.setdefault(regime, []).append(won)
            smc_wins.append((score, won))

        # Compute target weights based on what's actually predicting wins
        total_wins = sum(1 for r in recent if r.get("pnl_usdt", 0) > 0)
        win_rate   = total_wins / len(recent) if recent else 0.5

        # Grade A trades winning much more → boost smc weight
        a_wr = (sum(grade_wins["A"]) / len(grade_wins["A"])) if grade_wins["A"] else win_rate
        # SMC correlation: high-score trades winning more → boost smc weight
        hi_smc = [won for sc, won in smc_wins if sc >= 7]
        hi_wr  = (sum(hi_smc) / len(hi_smc)) if hi_smc else win_rate

        # Adjust weights
        cur = self._scorer._weights
        new_smc      = max(0.1, min(0.5, 0.30 * (0.5 + hi_wr)))
        new_regime   = max(0.1, min(0.4, 0.25 * (0.5 + win_rate)))
        new_rsi      = cur.get("rsi",         0.15)
        new_fib      = cur.get("fib",         0.15)
        new_persist  = max(0.05, min(0.25, 0.15 * (0.5 + a_wr)))

        # Smooth toward target
        def _smooth(cur_v: float, tgt: float) -> float:
            return round(cur_v + (tgt - cur_v) * self.SMOOTH_ALPHA, 4)

        updated = {
            "smc":         _smooth(cur.get("smc",        0.30), new_smc),
            "regime":      _smooth(cur.get("regime",     0.25), new_regime),
            "rsi":         _smooth(new_rsi, new_rsi),
            "fib":         _smooth(new_fib, new_fib),
            "persistence": _smooth(cur.get("persistence",0.15), new_persist),
        }
        # Renormalise so weights sum to 1
        total = sum(updated.values())
        updated = {k: round(v/total, 4) for k, v in updated.items()}

        self._scorer.update_weights(updated)
        print(
            f"[Learn] Weights adapted from {len(recent)} trades"
            f"  (WR={win_rate*100:.0f}%  hi_SMC_WR={hi_wr*100:.0f}%)"
        )
        print(f"[Learn] New weights: " +
              "  ".join(f"{k}={v:.3f}" for k, v in updated.items()))


# ═════════════════════════════════════════════════════════════════════════════
# Orchestrator — ties all 8 steps together
# ═════════════════════════════════════════════════════════════════════════════

class FuturesEngine:
    """
    Main engine loop. On each tick:
      1. Scan market indicators (from thinker)
      2. Evaluate SMC for each coin
      3. Score all coins (LONG + SHORT simultaneously)
      4. Select top candidates
      5. Apply rotation decisions to open positions
      6. Risk-size new entries
      7. Execute opens / DCAs / closes
      8. (Periodically) adapt weights via learning
    """

    def __init__(self, client):
        self.client   = client
        self.scanner  = MarketScanner()
        self.smc      = SMCEngine()
        self.scorer   = ScoringAI()
        self.selector = PortfolioSelector()
        self.rotation = RotationManager()
        self.risk     = RiskEngine()
        self.executor = ExecutionSystem(client)
        self.learner  = LearningSystem(self.scorer)
        self._tick_count = 0

    def tick(self, settings: dict) -> None:
        self._tick_count += 1
        coins     = coin_list(settings)
        leverage  = max(1, min(int(settings.get("futures_leverage", 1)),
                               self.client.MAX_LEVERAGE))
        top_n     = int(settings.get("max_concurrent_trades", 5))
        strategy  = settings.get("futures_strategy", "both").lower()
        run_short = strategy in ("both", "short")
        run_long  = strategy in ("both", "long")

        # ── Load current state ────────────────────────────────────────────
        positions = self.executor.load_positions()
        portfolio = self.executor.load_portfolio()
        balance   = 0.0
        try: balance = self.client.get_usdt_balance()
        except Exception as e:
            print(f"[Engine] Balance error: {e}")
            return

        if portfolio.get("total_start_balance", 0) == 0:
            portfolio["total_start_balance"] = balance + sum(
                portfolio.get("deployed", {}).values())

        # On first tick (startup) — validate all positions against Binance
        if self._tick_count == 1:
            positions, dirty = self.executor.validate_positions(positions)
            if dirty:
                self.executor.save_positions(positions)
                portfolio.setdefault("deployed", {})
                for coin in list(portfolio["deployed"]):
                    if coin not in positions:
                        portfolio["deployed"][coin] = 0.0
                self.executor.save_portfolio(portfolio)
                print("[Engine] Stale positions cleared on startup")

        # ── Step 1: Scan ──────────────────────────────────────────────────
        indicators = self.scanner.scan(coins)

        # ── Steps 2+3: SMC + Score all coins ─────────────────────────────
        scores: List[CoinScore] = []
        score_map: Dict[str, CoinScore] = {}
        for coin in coins:
            ind      = indicators.get(coin, {})
            smc_eval = self.smc.evaluate(ind)
            cs       = self.scorer.score(coin, ind, smc_eval, settings)
            cs.funding = 0.0
            try:
                cs.funding = self.client.get_funding_rate(coin)
            except Exception:
                pass
            scores.append(cs)
            score_map[coin] = cs

        # ── Step 4: Portfolio selection ───────────────────────────────────
        new_shorts, new_longs, rejected = self.selector.select(
            scores, top_n, settings)
        short_syms = {s.coin for s in new_shorts}
        long_syms  = {s.coin for s in new_longs}

        # Save selection to disk (hub reads this for display)
        self._save_selection(new_shorts, new_longs, rejected, score_map)

        # ── Step 5: Rotation decisions ────────────────────────────────────
        decisions = self.rotation.decide(
            positions, new_shorts, new_longs, score_map)

        # ── Step 7a: Execute rotations / exits ────────────────────────────
        for coin, decision in decisions.items():
            if decision in ("ROTATE_OUT", "SCORE_DECAY", "REGIME_FLIP"):
                print(f"[Engine] EXIT {coin}: {decision}")
                self.executor.close_position(
                    coin, decision, positions, portfolio, self.risk)

        # Reload after closes
        positions = self.executor.load_positions()
        portfolio = self.executor.load_portfolio()
        balance   = 0.0
        try: balance = self.client.get_usdt_balance()
        except Exception: pass

        # ── Risk gate check ───────────────────────────────────────────────
        allowed, risk_reason = self.risk.check_gates(balance)
        if not allowed:
            print(f"[Engine] Risk gate: {risk_reason} — no new entries")
            # Still run DCA on existing positions
            self._run_dca(positions, portfolio, indicators, settings, score_map)
            return

        # ── Step 6+7b: Size and open new entries ──────────────────────────
        deployed   = sum(portfolio.get("deployed", {}).values())
        reserve_pct= float(settings.get("usdt_reserve_pct", 0.40))
        avail_pct  = balance / max(balance + deployed, 1.0)

        if avail_pct < reserve_pct:
            print(f"[Engine] Reserve floor ({avail_pct*100:.0f}% < {reserve_pct*100:.0f}%) — no new entries")
            self._run_dca(positions, portfolio, indicators, settings, score_map)
            return

        if run_short:
            for cs in new_shorts:
                if cs.coin in positions: continue   # already in a position
                if cs.coin in score_map:
                    # Funding check for shorts: negative funding = shorts pay longs
                    if cs.funding < -abs(settings.get("futures_max_funding_rate",
                                                       FUTURES_MAX_FUNDING_RATE)):
                        print(f"[Engine] {cs.coin} SHORT: funding {cs.funding*100:.4f}%/8h — skip")
                        continue
                sizing = self.risk.size_position(
                    balance, cs.confidence, cs.short_score,
                    cs.regime_4h)
                if sizing["blocked"]:
                    print(f"[Engine] {cs.coin} SHORT sizing blocked: {sizing['reason']}")
                    continue
                self.executor.open_position(
                    cs.coin, "SHORT", sizing["usdt_size"], leverage,
                    cs, positions, portfolio)
                # Reload state after each open
                positions = self.executor.load_positions()
                portfolio = self.executor.load_portfolio()
                try: balance = self.client.get_usdt_balance()
                except Exception: pass

        if run_long:
            for cs in new_longs:
                if cs.coin in positions: continue
                # Funding check for longs: positive funding = longs pay shorts
                if cs.funding > abs(settings.get("futures_max_funding_rate",
                                                   FUTURES_MAX_FUNDING_RATE)):
                    print(f"[Engine] {cs.coin} LONG: funding {cs.funding*100:.4f}%/8h — skip")
                    continue
                sizing = self.risk.size_position(
                    balance, cs.confidence, cs.long_score, cs.regime_4h)
                if sizing["blocked"]:
                    print(f"[Engine] {cs.coin} LONG sizing blocked: {sizing['reason']}")
                    continue
                self.executor.open_position(
                    cs.coin, "LONG", sizing["usdt_size"], leverage,
                    cs, positions, portfolio)
                positions = self.executor.load_positions()
                portfolio = self.executor.load_portfolio()
                try: balance = self.client.get_usdt_balance()
                except Exception: pass

        # ── DCA on existing positions ─────────────────────────────────────
        self._run_dca(positions, portfolio, indicators, settings, score_map)

        # ── Step 8: Learning (periodically) ──────────────────────────────
        if self._tick_count % 10 == 0:
            self.learner.maybe_adapt()

    def _run_dca(
        self,
        positions:  Dict[str, Position],
        portfolio:  dict,
        indicators: Dict[str, dict],
        settings:   dict,
        score_map:  Dict[str, CoinScore],
    ) -> None:
        """Check each open position for DCA trigger."""
        dca_levels_short = settings.get(
            "futures_dca_levels",     [2.5,5.0,10.0,20.0,30.0,40.0,50.0])
        dca_levels_long  = settings.get(
            "futures_long_dca_levels",[-2.5,-5.0,-10.0,-20.0,-30.0,-40.0,-50.0])
        base_alloc = float(settings.get("start_allocation_pct", 0.005))

        for coin, pos in list(positions.items()):
            if pos.dca_index >= len(DCA_ALLOC_MULTIPLIERS):
                continue
            try:
                price = self.client.get_mark_price(coin)
            except Exception:
                continue

            pct_move = (price - pos.avg_entry) / pos.avg_entry * 100

            # For SHORT: DCA when price pumps above avg_entry
            # For LONG:  DCA when price drops below avg_entry
            if pos.side == "SHORT":
                levels    = [float(x) for x in dca_levels_short]
                threshold = levels[pos.dca_index] if pos.dca_index < len(levels) else 999.0
                trigger   = pct_move >= threshold   # pumped above entry
            else:
                levels    = [float(x) for x in dca_levels_long]
                threshold = levels[pos.dca_index] if pos.dca_index < len(levels) else -999.0
                trigger   = pct_move <= threshold   # dropped below entry

            if not trigger:
                continue

            try: balance = self.client.get_usdt_balance()
            except Exception: balance = 0.0

            mult  = DCA_ALLOC_MULTIPLIERS[min(pos.dca_index + 1,
                                               len(DCA_ALLOC_MULTIPLIERS)-1)]
            usdt  = balance * base_alloc * mult
            if usdt < 1.0: continue

            print(f"[Engine] DCA trigger {pos.side} {coin}"
                  f"  move={pct_move:+.2f}%  threshold={threshold:+.1f}%"
                  f"  +${usdt:.2f}")
            self.executor.add_to_position(
                coin, usdt, positions, portfolio, settings)

        # Check TP/cover targets on all positions
        self._check_exits(positions, portfolio, settings, score_map)

    def _check_exits(
        self,
        positions:  Dict[str, Position],
        portfolio:  dict,
        settings:   dict,
        score_map:  Dict[str, CoinScore],
    ) -> None:
        """Check take-profit and stop conditions for all open positions."""
        # TP targets by DCA depth (same as spot trader pattern)
        TP_TARGETS = [0.04, 0.05, 0.06, 0.07, 0.08, 0.09, 0.10]

        for coin, pos in list(positions.items()):
            try:
                price = self.client.get_mark_price(coin)
            except Exception:
                continue

            pnl_pct = pos.pnl_pct(price)
            tp_target = TP_TARGETS[min(pos.dca_index, len(TP_TARGETS)-1)]
            cs = score_map.get(coin)

            # Take-profit hit
            if pnl_pct >= tp_target * 100:
                # For shorts: only close if no opposing LONG signal appears
                # For longs: only close if no opposing SHORT signal appears
                opposing_signal = False
                if cs:
                    if pos.side == "SHORT" and cs.long_score > 8:
                        opposing_signal = True
                    elif pos.side == "LONG" and cs.short_score > 8:
                        opposing_signal = True
                if not opposing_signal:
                    self.executor.close_position(
                        coin, "TP_HIT", positions, portfolio, self.risk)
                else:
                    print(f"[Engine] {coin} TP hit but opposing signal present — holding")

            # Reversal exit: strong signal in opposite direction
            elif cs:
                if pos.side == "SHORT" and cs.long_score > 12 and cs.max_long >= 4:
                    self.executor.close_position(
                        coin, "REVERSAL_LONG", positions, portfolio, self.risk)
                elif pos.side == "LONG" and cs.short_score > 12 and cs.max_short >= 4:
                    self.executor.close_position(
                        coin, "REVERSAL_SHORT", positions, portfolio, self.risk)

    def _save_selection(
        self,
        new_shorts:  List[CoinScore],
        new_longs:   List[CoinScore],
        rejected:    List[dict],
        score_map:   Dict[str, CoinScore],
    ) -> None:
        try:
            result = {
                "ts":       time.time(),
                "ts_str":   time.strftime("%Y-%m-%d %H:%M:%S"),
                "active_symbols": [cs.coin for cs in new_shorts],
                "long_symbols":   [cs.coin for cs in new_longs],
                "kill_switch":    False,
                "selected": [
                    {"symbol":     cs.coin,
                     "side":       "SHORT",
                     "raw_score":  cs.short_score,
                     "confidence": cs.confidence,
                     "smc_score":  cs.smc_score,
                     "smc_quality":cs.smc_quality,
                     "regime_4h":  cs.regime_4h,
                     "htf_bias":   cs.htf_bias,
                     "rsi":        cs.rsi,
                     "fib_zone":   cs.fib_zone}
                    for cs in new_shorts
                ] + [
                    {"symbol":     cs.coin,
                     "side":       "LONG",
                     "raw_score":  cs.long_score,
                     "confidence": cs.confidence,
                     "smc_score":  cs.smc_score,
                     "smc_quality":cs.smc_quality,
                     "regime_4h":  cs.regime_4h,
                     "htf_bias":   cs.htf_bias,
                     "rsi":        cs.rsi,
                     "fib_zone":   cs.fib_zone}
                    for cs in new_longs
                ],
                "rejected": rejected,
            }
            tmp = SELECTION_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(result, indent=2))
            tmp.replace(SELECTION_PATH)
        except Exception as e:
            print(f"[Engine] Selection save error: {e}")


# ═════════════════════════════════════════════════════════════════════════════
# run() — the main loop called from pt_futures.py
# ═════════════════════════════════════════════════════════════════════════════

def run(client) -> None:
    """
    Drop-in replacement for the old pt_futures.run().
    Call this from pt_futures.py __main__ or start_headless.py.
    """
    # Wait for thinker
    print("[Engine] Waiting for pt_thinker …")
    deadline = time.time() + 300
    while time.time() < deadline:
        if read_runner_ready().get("ready"):
            print("[Engine] Thinker ready — starting engine loop.")
            break
        time.sleep(3)

    settings = load_settings()
    engine   = FuturesEngine(client)
    coins    = coin_list(settings)

    print(f"[Engine] Pipeline: MarketScanner→SMC→ScoringAI→Selector→Rotation→Risk→Execution→Learning")
    print(f"[Engine] Strategy: {settings.get('futures_strategy','both').upper()}")
    print(f"[Engine] Monitoring: {', '.join(coins)}")

    try:
        import pt_telegram as tg
        tg.send(
            f"📊 <b>Futures Engine started</b>\n"
            f"Strategy: <b>{settings.get('futures_strategy','both').upper()}</b>\n"
            f"Coins: {', '.join(coins)}\n"
            f"Pipeline: 8-step institutional"
        )
    except Exception:
        pass

    while True:
        try:
            settings = load_settings()
            engine.tick(settings)
        except Exception as exc:
            import traceback
            print(f"[Engine] Tick error: {exc}")
            traceback.print_exc()
        time.sleep(FUTURES_POLL_SECONDS)
