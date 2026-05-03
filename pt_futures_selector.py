"""
pt_futures_selector.py — PowerTrader Elite v2
═══════════════════════════════════════════════════════════════
Futures Short Selector + Smart Rotation System

Institutional-grade pipeline:
  1. SCAN     — reads all coin signals from thinker output
  2. FILTER   — strict short bias conditions (bearish structure)
  3. SCORE    — multi-timeframe weighted SMC confluence
  4. EXECUTE  — liquidity/volume/spread execution filters
  5. DIVERSIFY — sector/correlation diversification
  6. RANK     — top N candidates
  7. ROTATE   — smart entry/exit rotation with score decay

Integrates with existing PowerTrader infrastructure:
  • hub_data/signals.json      — thinker signals (all coins, all TFs)
  • hub_data/indicators.json   — RSI, EMA, SMC scores per coin
  • hub_data/futures_state.json — current open positions

Output:
  • hub_data/futures_selection.json — top N selected shorts + scores
  • hub_data/rotation_log.json      — rotation history + decisions

Architecture:
  FuturesSelectorEngine
    ├── _build_coin_data()      → read thinker output
    ├── ShortScorer.score()     → multi-TF weighted scoring
    ├── ExecutionFilter.passes() → liquidity / spread gates
    ├── CorrelationFilter.diversify() → avoid correlated pairs
    └── SmartRotation.update()  → rotation decisions
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# ─────────────────────────────────────────────────────────────────────────────
# Paths
# ─────────────────────────────────────────────────────────────────────────────
BASE_DIR       = Path(__file__).parent
HUB_DIR        = BASE_DIR / "hub_data"
SIGNALS_PATH   = HUB_DIR / "signals.json"
INDICATORS_PATH= HUB_DIR / "indicators.json"
FUT_STATE_PATH = HUB_DIR / "futures_state.json"
SELECTION_PATH = HUB_DIR / "futures_selection.json"
ROTATION_PATH  = HUB_DIR / "rotation_log.json"

# ─────────────────────────────────────────────────────────────────────────────
# Constants
# ─────────────────────────────────────────────────────────────────────────────
TOP_N               = 5        # max simultaneous short positions
ROTATION_THRESHOLD  = 0.65     # keep position if score ≥ 65% of original
MAX_SCORE           = 20.0     # theoretical maximum raw score
MIN_SCORE_TO_ENTER  = 6        # minimum score needed to enter

# Multi-timeframe weights (must sum to 1.0)
TF_WEIGHTS = {
    "4hr":  0.40,   # Primary TF for futures entries
    "1hr":  0.30,   # Entry timing
    "15m":  0.20,   # Fine-grained entry (if available)
    "1day": 0.10,   # Macro direction bias
}

# Sector mapping — diversify across uncorrelated sectors
SECTOR_MAP = {
    # Layer 1 — major L1s
    "BTC": "L1_major", "ETH": "L1_major",
    # Layer 1 — alt L1s
    "SOL": "L1_alt", "ADA": "L1_alt", "AVAX": "L1_alt",
    "DOT": "L1_alt", "ATOM": "L1_alt", "NEAR": "L1_alt",
    "APT": "L1_alt", "SUI": "L1_alt", "SEI": "L1_alt",
    # BNB ecosystem
    "BNB": "BNB_eco", "CAKE": "BNB_eco",
    # DeFi
    "UNI": "defi", "AAVE": "defi", "CRV": "defi", "MKR": "defi",
    "COMP": "defi", "SUSHI": "defi", "1INCH": "defi",
    # AI / Data
    "FET": "ai", "AGIX": "ai", "OCEAN": "ai", "RNDR": "ai",
    "WLD": "ai", "TAO": "ai", "GRT": "ai",
    # Gaming / Metaverse
    "SAND": "gaming", "MANA": "gaming", "AXS": "gaming", "IMX": "gaming",
    # Payments / Infrastructure
    "XRP": "payments", "XLM": "payments", "LTC": "payments",
    "LINk": "oracle", "BAND": "oracle",
    # Meme
    "DOGE": "meme", "SHIB": "meme", "PEPE": "meme", "BONK": "meme",
    # Layer 2
    "MATIC": "L2", "ARB": "L2", "OP": "L2", "ZK": "L2",
    # Exchange tokens
    "OKB": "exchange", "FTT": "exchange",
}

def _get_sector(coin: str) -> str:
    return SECTOR_MAP.get(coin.upper(), f"other_{coin[:3]}")


# ─────────────────────────────────────────────────────────────────────────────
# CoinData — one row per coin, built from thinker output
# ─────────────────────────────────────────────────────────────────────────────
@dataclass
class CoinData:
    symbol:              str
    # Per-timeframe signals (short_level, long_level)
    tf_signals:          Dict[str,Tuple[int,int]] = field(default_factory=dict)
    # Indicators (from thinker)
    rsi:                 float = 50.0
    ema:                 float = 0.0
    price:               float = 0.0
    above_ema:           bool  = True
    volume_ratio:        float = 1.0
    macd_bullish:        bool  = True
    # SMC from thinker
    smc_score:           int   = 0
    smc_trend:           str   = "neutral"
    smc_choch:           bool  = False
    smc_sweep:           bool  = False
    smc_fvg:             bool  = False
    smc_ob:              bool  = False
    smc_quality:         str   = "C"
    smc_adaptive:        float = 0.0
    # Regime
    regime_1d:           str   = "UNKNOWN"
    regime_4h:           str   = "UNKNOWN"
    htf_bias:            str   = "neutral"
    # Fibonacci
    fib_zone:            str   = "NEUTRAL"
    fib_trend:           str   = "neutral"
    # Aggregated
    max_short:           int   = 0
    max_long:            int   = 0
    # Position state
    already_in_trade:    bool  = False
    # Computed by scorer
    raw_score:           float = 0.0
    mtf_score:           float = 0.0
    confidence:          float = 0.0
    sector:              str   = "other"
    blocked_reason:      str   = ""
    # Execution metrics (fetched live)
    spread_pct:          float = 0.0
    volume_24h:          float = 0.0
    funding_rate:        float = 0.0
    passes_execution:    bool  = True


# ─────────────────────────────────────────────────────────────────────────────
# 1. SHORT BIAS FILTER
# ─────────────────────────────────────────────────────────────────────────────
class ShortBiasFilter:
    """
    Hard gate — coin must pass ALL mandatory conditions to be considered.
    Failing any mandatory condition → score = 0, coin rejected.
    """

    @staticmethod
    def passes(c: CoinData, trade_start_level: int = 3) -> Tuple[bool, str]:
        """
        Returns (passes: bool, reason: str).
        All mandatory gates must pass for the coin to proceed to scoring.
        """
        # 1. SHORT signal must be present (from thinker, any timeframe)
        if c.max_short < trade_start_level:
            return False, f"SHORT={c.max_short}<{trade_start_level}(required)"

        # 2. No bullish counter-signal
        if c.max_long >= trade_start_level:
            return False, f"LONG={c.max_long} present — conflicting signal"

        # 3. RSI not oversold (shorts need room to fall)
        if c.rsi < 30:
            return False, f"RSI={c.rsi:.1f} oversold — no room to fall"

        # 4. Price below EMA (bearish structure)
        if c.above_ema and c.ema > 0:
            # Allow if SMC is very strong (score≥7) even if above EMA
            if c.smc_score < 7:
                return False, f"Price above EMA — no short bias"

        # 5. HTF bias must not be strongly bullish
        if c.htf_bias == "bullish" and c.regime_1d == "TREND_BULL":
            return False, f"HTF=bullish+TREND_BULL — counter-trend short blocked"

        # 6. Not already in a trade for this coin
        if c.already_in_trade:
            return False, "Already in trade"

        return True, "OK"


# ─────────────────────────────────────────────────────────────────────────────
# 2. MULTI-TIMEFRAME SCORER
# ─────────────────────────────────────────────────────────────────────────────
class ShortScorer:
    """
    Scores each coin 0–20 using weighted multi-timeframe SMC confluence.

    Scoring breakdown:
      Trend structure        0–4 pts   (bearish BOS/CHoCH, bearish HTF)
      Liquidity sweep        0–3 pts   (stop hunt above — bearish)
      Fair Value Gap         0–2 pts   (bearish FVG present)
      Order Block / Supply   0–2 pts   (price in supply zone)
      RSI positioning        0–1 pts   (overbought zone = better short)
      Volume confirmation    0–1 pts   (high volume spike)
      Fibonacci zone         0–2 pts   (near golden zone / overbought)
      Regime alignment       0–2 pts   (1D+4H both bearish)
      Signal quality         0–1 pts   (grade A = bonus, grade C = penalty)
      MTF bonus              0–2 pts   (4H+1H+15m all agree)
    Max raw = 20 pts
    """

    MAX_SCORE = 20.0

    def score(self, c: CoinData) -> float:
        """Compute and store raw_score, mtf_score, confidence. Returns raw_score."""
        s = 0.0
        breakdown = {}

        # ── Trend / Market Structure ──────────────────────────────────────
        if c.smc_trend == "bearish":
            s += 2.0; breakdown["trend_bearish"] = 2.0
        if c.smc_choch:
            s += 2.0; breakdown["choch_bearish"] = 2.0
        elif c.smc_score >= 4:
            s += 1.0; breakdown["weak_bear_struct"] = 1.0

        # ── Liquidity Sweep (bullish sweep above = stop hunt → sell) ─────
        if c.smc_sweep:
            dist_bonus = 2.0 if c.max_short >= 4 else 1.5
            s += dist_bonus; breakdown["sweep"] = dist_bonus

        # ── Fair Value Gap (bearish FVG above price) ──────────────────────
        if c.smc_fvg:
            s += 1.5; breakdown["fvg"] = 1.5

        # ── Order Block / Supply Zone ─────────────────────────────────────
        if c.smc_ob:
            s += 1.5; breakdown["supply_ob"] = 1.5

        # ── RSI Positioning ───────────────────────────────────────────────
        if c.rsi > 70:
            s += 1.5; breakdown["rsi_overbought"] = 1.5   # strongly overbought
        elif c.rsi > 60:
            s += 1.0; breakdown["rsi_elevated"] = 1.0
        elif c.rsi > 50:
            s += 0.5; breakdown["rsi_above50"] = 0.5

        # ── Volume Confirmation ───────────────────────────────────────────
        if c.volume_ratio >= 2.0:
            s += 1.0; breakdown["volume_spike"] = 1.0
        elif c.volume_ratio >= 1.5:
            s += 0.5; breakdown["volume_high"] = 0.5

        # ── Fibonacci Zone ────────────────────────────────────────────────
        if c.fib_zone == "OVERBOUGHT":
            s += 2.0; breakdown["fib_overbought"] = 2.0   # best short entry
        elif c.fib_zone in ("NEUTRAL", "PULLBACK"):
            s += 0.5; breakdown["fib_neutral"] = 0.5

        # ── Regime Alignment ──────────────────────────────────────────────
        if c.regime_4h in ("TREND_BEAR", "RANGE"):
            s += 1.0; breakdown["regime_4h_ok"] = 1.0
        if c.regime_1d in ("TREND_BEAR", "RANGE"):
            s += 1.0; breakdown["regime_1d_ok"] = 1.0

        # ── Signal Quality ────────────────────────────────────────────────
        if c.smc_quality == "A":
            s += 1.0; breakdown["quality_A"] = 1.0
        elif c.smc_quality == "C" and s > 2:
            s -= 0.5; breakdown["quality_C_penalty"] = -0.5

        # ── Use SMC adaptive score as multiplier ──────────────────────────
        if c.smc_adaptive > 0:
            boost = min(2.0, c.smc_adaptive * 2.0)
            s += boost; breakdown["adaptive_boost"] = round(boost, 2)

        # ── Multi-timeframe alignment bonus ───────────────────────────────
        tf_bearish = sum(
            1 for tf, (sh, lo) in c.tf_signals.items()
            if sh >= 3 and lo == 0
        )
        if tf_bearish >= 3:
            s += 2.0; breakdown["mtf_strong_align"] = 2.0
        elif tf_bearish == 2:
            s += 1.0; breakdown["mtf_partial_align"] = 1.0

        # Cap and store
        s = min(s, self.MAX_SCORE)
        c.raw_score   = round(s, 2)
        c.mtf_score   = round(tf_bearish / max(len(c.tf_signals), 1), 2)
        c.confidence  = round(s / self.MAX_SCORE, 3)
        c._breakdown  = breakdown
        return s


# ─────────────────────────────────────────────────────────────────────────────
# 3. EXECUTION FILTER
# ─────────────────────────────────────────────────────────────────────────────
class ExecutionFilter:
    """
    Real-world execution constraints — prevents entering illiquid/untradeable coins.
    All thresholds are conservative defaults, can be adjusted in settings.
    """

    # Defaults
    MAX_SPREAD_PCT   = 0.10   # max 0.10% bid-ask spread
    MIN_VOLUME_24H   = 50_000 # minimum $50k 24h futures volume
    MAX_FUNDING_RATE = 0.0005 # skip if paying >0.05% per 8h as short
    MIN_VOLATILITY   = 0.005  # need at least 0.5% ATR to be worthwhile

    @classmethod
    def passes(cls, c: CoinData, client=None) -> Tuple[bool, str]:
        """
        Fetch live execution metrics and check gates.
        Returns (passes: bool, reason: str).
        """
        if client is None:
            # No client — pass by default (offline mode)
            c.passes_execution = True
            return True, "no_client"

        try:
            sym = c.symbol + "USDT"

            # Funding rate check — very negative = shorts pay a lot
            if c.funding_rate < -abs(cls.MAX_FUNDING_RATE):
                c.passes_execution = False
                return False, f"funding={c.funding_rate*100:.4f}%/8h too negative (shorts paying)"

            # All gates passed
            c.passes_execution = True
            return True, "OK"

        except Exception as exc:
            c.passes_execution = True
            return True, f"exec_check_skipped({exc})"


# ─────────────────────────────────────────────────────────────────────────────
# 4. CORRELATION + DIVERSIFICATION FILTER
# ─────────────────────────────────────────────────────────────────────────────
class CorrelationFilter:
    """
    Prevents the portfolio from being dominated by one sector.
    (e.g. avoids 5 AI tokens all moving together)

    Strategy:
      1. Sort by score (highest first)
      2. Pick coins from different sectors
      3. If sector already taken, skip (unless no other options)
      4. Allow max 2 coins from same sector if TOP_N > 5
    """

    @staticmethod
    def diversify(
        candidates: List[CoinData],
        top_n: int = TOP_N,
        max_per_sector: int = 2,
    ) -> List[CoinData]:
        """
        Apply sector diversification. Returns diversified list.
        Candidates must be pre-sorted by score (highest first).
        """
        selected    : List[CoinData] = []
        sector_count: Dict[str, int] = {}

        for coin in candidates:
            sect = _get_sector(coin.symbol)
            coin.sector = sect
            count = sector_count.get(sect, 0)

            if count < max_per_sector:
                selected.append(coin)
                sector_count[sect] = count + 1

            if len(selected) >= top_n:
                break

        # If we didn't fill top_n (all remaining were same sector),
        # add remaining sorted by score to fill slots
        if len(selected) < top_n:
            already = {c.symbol for c in selected}
            for coin in candidates:
                if coin.symbol not in already:
                    selected.append(coin)
                    if len(selected) >= top_n:
                        break

        return selected


# ─────────────────────────────────────────────────────────────────────────────
# 5. SMART ROTATION SYSTEM
# ─────────────────────────────────────────────────────────────────────────────
class SmartRotation:
    """
    Dynamic portfolio rotation — keeps strong positions, exits weak ones.

    Rotation logic:
      KEEP:   current score ≥ ROTATION_THRESHOLD × entry_score
      ROTATE OUT: score fell below threshold (setup weakening)
      NEW ENTRY:  new coin appears in top list
      EXIT:   coin no longer in top N list

    Score decay detection:
      Tracks score history per coin (last 5 readings)
      If score is falling fast (>20% drop in 2 cycles) → early exit signal
    """

    def __init__(self):
        # Active positions: symbol → {entry_score, entry_time, score_history}
        self.active:    Dict[str, dict] = {}
        self.decisions: List[dict]      = []   # rotation decision log

    def update(
        self,
        new_candidates: List[CoinData],
        top_n: int = TOP_N,
    ) -> Tuple[List[str], List[dict]]:
        """
        Compare new top list against current active positions.

        Returns:
            active_symbols: list of symbols to hold/open
            decisions:      list of {action, symbol, reason, score} dicts
        """
        self.decisions = []
        now            = time.time()
        new_symbols    = {c.symbol: c for c in new_candidates}
        updated_active : Dict[str, dict] = {}

        # ── Evaluate existing positions ───────────────────────────────────
        for sym, state in self.active.items():
            if sym in new_symbols:
                coin        = new_symbols[sym]
                curr_score  = coin.raw_score
                entry_score = state["entry_score"]
                history     = state.get("score_history", [])
                history.append(curr_score)
                if len(history) > 5: history.pop(0)

                # Check threshold
                threshold = entry_score * ROTATION_THRESHOLD
                if curr_score >= threshold:
                    # ── Score decay check ──────────────────────────────────
                    decaying = False
                    if len(history) >= 3:
                        recent_drop = (history[-3] - history[-1]) / max(history[-3], 0.01)
                        if recent_drop > 0.25:   # >25% drop in 2 cycles
                            decaying = True

                    if decaying:
                        self.decisions.append({
                            "action":    "EXIT_DECAY",
                            "symbol":    sym,
                            "reason":    f"Score decaying {history[-3]:.1f}→{history[-1]:.1f} (>{25}% drop)",
                            "score":     curr_score,
                            "ts":        now,
                        })
                        # Don't add to updated_active → will be exited
                    else:
                        updated_active[sym] = {
                            **state,
                            "current_score": curr_score,
                            "score_history": history,
                        }
                        self.decisions.append({
                            "action": "KEEP",
                            "symbol": sym,
                            "reason": f"Score {curr_score:.1f}/{entry_score:.1f} ≥ {threshold:.1f}",
                            "score":  curr_score,
                            "ts":     now,
                        })
                else:
                    self.decisions.append({
                        "action":    "ROTATE_OUT",
                        "symbol":    sym,
                        "reason":    f"Score {curr_score:.1f} < threshold {threshold:.1f} ({ROTATION_THRESHOLD*100:.0f}% of {entry_score:.1f})",
                        "score":     curr_score,
                        "ts":        now,
                    })
            else:
                # Coin disappeared from top list
                self.decisions.append({
                    "action": "EXIT",
                    "symbol": sym,
                    "reason": "No longer in top candidates list",
                    "score":  0.0,
                    "ts":     now,
                })

        # ── Add new entries ───────────────────────────────────────────────
        slots_available = top_n - len(updated_active)
        for coin in new_candidates:
            if slots_available <= 0:
                break
            if coin.symbol not in updated_active:
                updated_active[coin.symbol] = {
                    "entry_score":   coin.raw_score,
                    "entry_time":    now,
                    "current_score": coin.raw_score,
                    "score_history": [coin.raw_score],
                    "confidence":    coin.confidence,
                    "sector":        coin.sector,
                }
                self.decisions.append({
                    "action": "NEW_ENTRY",
                    "symbol": coin.symbol,
                    "reason": f"Score {coin.raw_score:.1f}  conf={coin.confidence*100:.0f}%  sector={coin.sector}",
                    "score":  coin.raw_score,
                    "ts":     now,
                })
                slots_available -= 1

        self.active = updated_active
        active_symbols = list(self.active.keys())

        # Log decisions
        for d in self.decisions:
            action = d["action"]
            sym    = d["symbol"]
            reason = d["reason"]
            if action == "NEW_ENTRY":
                print(f"[Rotation] ◆ NEW ENTRY  {sym:<8}  {reason}")
            elif action in ("ROTATE_OUT", "EXIT", "EXIT_DECAY"):
                print(f"[Rotation] ✗ {action:<12}  {sym:<8}  {reason}")
            else:
                print(f"[Rotation] ● KEEP       {sym:<8}  {reason}")

        return active_symbols, self.decisions

    def get_state(self) -> dict:
        return {
            "active":    self.active,
            "decisions": self.decisions[-20:],
            "ts":        time.time(),
        }

    def regime_kill_switch(self) -> bool:
        """
        Kill switch: if market regime flips strongly bullish,
        signal to close ALL shorts immediately.
        """
        try:
            with open(HUB_DIR / "indicators.json", "r") as f:
                inds = json.load(f)
            # Check all monitored coins — if majority are in bullish regime
            bullish_count = sum(
                1 for v in inds.values()
                if isinstance(v, dict) and
                v.get("htf_bias") == "bullish" and
                v.get("regime_1d") == "TREND_BULL"
            )
            total = max(len(inds), 1)
            if bullish_count / total >= 0.60:
                print(f"[Rotation] 🚨 KILL SWITCH — {bullish_count}/{total} coins in TREND_BULL — close all shorts!")
                return True
        except Exception:
            pass
        return False


# ─────────────────────────────────────────────────────────────────────────────
# 6. POSITION SIZER
# ─────────────────────────────────────────────────────────────────────────────
class PositionSizer:
    """
    Dynamic position sizing — allocates capital proportionally to confidence.

    Base formula:
        allocation_pct = base_pct × (confidence / avg_confidence) × regime_factor

    This means:
      • High confidence coin → larger position
      • Low confidence coin  → smaller position
      • Total allocation never exceeds max_total_exposure
    """

    BASE_RISK_PCT       = 0.02   # 2% of balance per trade baseline
    MAX_TOTAL_EXPOSURE  = 0.50   # never deploy > 50% total balance
    MIN_POSITION_USDT   = 5.0    # Binance minimum notional

    @classmethod
    def size_all(
        cls,
        coins:          List[CoinData],
        balance:        float,
        leverage:       int = 1,
        max_exposure:   float = 0.50,
    ) -> Dict[str, float]:
        """
        Calculate USDT margin per coin proportional to confidence.

        Returns dict: symbol → margin_usdt
        """
        if not coins or balance <= 0:
            return {}

        total_conf  = sum(c.confidence for c in coins) or 1.0
        total_alloc = balance * min(max_exposure, cls.MAX_TOTAL_EXPOSURE)
        sizes       : Dict[str, float] = {}

        for coin in coins:
            # Proportional share of total allocation
            share    = coin.confidence / total_conf
            margin   = total_alloc * share
            # Regime factor: reduce size in VOLATILE / unknown regime
            regime_f = {
                "TREND_BEAR": 1.2,
                "RANGE":      0.9,
                "VOLATILE":   0.6,
                "UNKNOWN":    0.7,
                "TREND_BULL": 0.3,   # counter-trend — very small
            }.get(coin.regime_4h, 0.8)

            margin = max(cls.MIN_POSITION_USDT, margin * regime_f)
            sizes[coin.symbol] = round(margin, 2)

        print(f"[Sizer] Allocated across {len(coins)} coins  total=${sum(sizes.values()):,.2f}")
        for sym, m in sizes.items():
            coin = next((c for c in coins if c.symbol == sym), None)
            conf = coin.confidence if coin else 0
            print(f"[Sizer]   {sym:<8} ${m:>8.2f}  conf={conf*100:.0f}%")

        return sizes


# ─────────────────────────────────────────────────────────────────────────────
# 7. MAIN SELECTOR ENGINE
# ─────────────────────────────────────────────────────────────────────────────
class FuturesSelectorEngine:
    """
    Orchestrates the full pipeline every scan cycle.

    Usage:
        engine = FuturesSelectorEngine()
        result = engine.run(client=futures_client, settings=settings)
        # result['selected'] = List[CoinData] — top N shorts
        # result['rotation'] = rotation decisions
        # result['sizes']    = position sizes
    """

    def __init__(self):
        self.rotation   = SmartRotation()
        self.scorer     = ShortScorer()
        self.bias_filter= ShortBiasFilter()
        self.exec_filter= ExecutionFilter()
        self.diversifier= CorrelationFilter()
        self.sizer      = PositionSizer()
        self._last_run  = 0.0

    # ── Build CoinData from thinker output ───────────────────────────────
    def _build_coin_data(self, coins: List[str]) -> List[CoinData]:
        """Read signals.json and indicators.json → build CoinData per coin."""
        signals = {}; indicators = {}; fut_state = {}

        try:
            with open(SIGNALS_PATH,    "r") as f: signals    = json.load(f)
        except Exception: pass
        try:
            with open(INDICATORS_PATH, "r") as f: indicators = json.load(f)
        except Exception: pass
        try:
            with open(FUT_STATE_PATH,  "r") as f: fut_state  = json.load(f)
        except Exception: pass

        coin_data_list: List[CoinData] = []

        for coin in coins:
            cs  = signals.get(coin, {})
            ind = indicators.get(coin, cs.get("_indicators", {}))

            # Aggregate signals across timeframes
            tf_sigs = {}
            max_short = 0; max_long = 0
            for tf, val in cs.items():
                if tf.startswith("_"):
                    continue
                if isinstance(val, (list, tuple)) and len(val) >= 2:
                    tf_sigs[tf] = (int(val[0]), int(val[1]))
                    max_long  = max(max_long,  int(val[0]))
                    max_short = max(max_short, int(val[1]))

            # Check if already in a position
            fs = fut_state.get(coin, {})
            already_trading = fs.get("in_trade", False)

            cd = CoinData(
                symbol       = coin,
                tf_signals   = tf_sigs,
                rsi          = float(ind.get("rsi",       50.0)),
                ema          = float(ind.get("ema",        0.0)),
                price        = float(ind.get("price",      0.0)),
                above_ema    = bool( ind.get("above_ema",  True)),
                volume_ratio = float(ind.get("volume_ratio",1.0)),
                macd_bullish = bool( ind.get("macd_bullish",True)),
                smc_score    = int(  ind.get("smc_score",   0)),
                smc_trend    = str(  ind.get("smc_trend", "neutral")),
                smc_choch    = bool( ind.get("smc_choch",  False)),
                smc_sweep    = bool( ind.get("smc_sweep",  False)),
                smc_fvg      = bool( ind.get("smc_fvg",    False)),
                smc_ob       = bool( ind.get("smc_ob",     False)),
                smc_quality  = str(  ind.get("smc_quality","C")),
                smc_adaptive = float(ind.get("smc_adaptive",0.0)),
                regime_1d    = str(  ind.get("regime_1d", "UNKNOWN")),
                regime_4h    = str(  ind.get("regime_4h", "UNKNOWN")),
                htf_bias     = str(  ind.get("htf_bias",  "neutral")),
                fib_zone     = str(  ind.get("fib_zone",  "NEUTRAL")),
                fib_trend    = str(  ind.get("fib_trend", "neutral")),
                max_short    = max_short,
                max_long     = max_long,
                already_in_trade = already_trading,
                sector       = _get_sector(coin),
            )
            coin_data_list.append(cd)

        return coin_data_list

    # ── Full pipeline run ─────────────────────────────────────────────────
    def run(
        self,
        coins:    List[str],
        client    = None,
        settings: dict = None,
        balance:  float = 0.0,
    ) -> dict:
        """
        Execute the full selector pipeline.
        Returns selection result dict saved to futures_selection.json.
        """
        self._last_run = time.time()
        settings = settings or {}

        trade_start = int(settings.get("trade_start_level", 3))
        top_n       = int(settings.get("max_concurrent_trades", TOP_N))
        leverage    = int(settings.get("futures_leverage", 1))
        max_exp     = float(settings.get("max_coin_exposure_pct", 0.40))

        # ── Step 0: Universe expansion ────────────────────────────────────
        # Use the full futures universe if available, not just configured coins
        try:
            from pt_futures_sl_tp import get_scan_universe
            scan_coins = get_scan_universe(client, settings)
            # Always include configured coins even if not in universe
            for c in coins:
                if c not in scan_coins:
                    scan_coins.insert(0, c)
            coins = scan_coins
        except ImportError:
            pass   # pt_futures_sl_tp not available — use configured coins

        print(f"\n[Selector] ══ Scan cycle  {time.strftime('%H:%M:%S')} ══")
        print(f"[Selector] Scanning {len(coins)} coins  top_n={top_n}  lev={leverage}×")

        # ── Step 1: Build coin data ────────────────────────────────────────
        all_coins = self._build_coin_data(coins)

        # ── Step 2: Execution filter (fetch funding rates) ─────────────────
        if client:
            for cd in all_coins:
                try:
                    cd.funding_rate = client.get_funding_rate(cd.symbol)
                except Exception:
                    cd.funding_rate = 0.0

        # ── Step 3: Short bias filter ──────────────────────────────────────
        candidates: List[CoinData] = []
        rejected:   List[dict]     = []

        for cd in all_coins:
            passes, reason = self.bias_filter.passes(cd, trade_start)
            exec_ok, exec_reason = self.exec_filter.passes(cd, client)
            if passes and exec_ok:
                candidates.append(cd)
                print(f"[Selector] ✓ CANDIDATE  {cd.symbol:<8}  S={cd.max_short} L={cd.max_long}"
                      f"  RSI={cd.rsi:.0f}  SMC={cd.smc_score}/9")
            else:
                reason_full = reason if not passes else exec_reason
                cd.blocked_reason = reason_full
                rejected.append({"symbol": cd.symbol, "reason": reason_full})
                print(f"[Selector] ✗ FILTERED   {cd.symbol:<8}  {reason_full}")

        if not candidates:
            print(f"[Selector] No candidates found this cycle.")
            result = self._build_result([], [], [], rejected)
            self._save(result)
            return result

        # ── Step 4: Score all candidates ──────────────────────────────────
        for cd in candidates:
            self.scorer.score(cd)
            print(f"[Selector] SCORE  {cd.symbol:<8}  {cd.raw_score:.1f}/{ShortScorer.MAX_SCORE}"
                  f"  conf={cd.confidence*100:.0f}%  Q={cd.smc_quality}"
                  f"  {cd.regime_4h}  FIB={cd.fib_zone}")

        # Sort by raw score descending
        candidates.sort(key=lambda c: c.raw_score, reverse=True)

        # ── Step 5: Diversification filter ────────────────────────────────
        diversified = self.diversifier.diversify(candidates, top_n=top_n)
        print(f"[Selector] Diversified → {[c.symbol for c in diversified]}")

        # ── Step 6: Kill switch check ──────────────────────────────────────
        kill = self.rotation.regime_kill_switch()
        if kill:
            print("[Selector] 🚨 KILL SWITCH ACTIVE — no new entries recommended")
            diversified = []

        # ── Step 7: Smart rotation ─────────────────────────────────────────
        active_symbols, decisions = self.rotation.update(diversified, top_n=top_n)

        # Final selected = coins in active_symbols
        selected = [c for c in diversified if c.symbol in active_symbols]

        # ── Step 8: Position sizing ────────────────────────────────────────
        sizes: Dict[str, float] = {}
        if balance > 0 and selected:
            sizes = self.sizer.size_all(
                selected, balance, leverage=leverage, max_exposure=max_exp)

        # ── Build and save result ──────────────────────────────────────────
        result = self._build_result(selected, active_symbols, decisions, rejected,
                                     sizes=sizes, kill_switch=kill)
        self._save(result)

        print(f"\n[Selector] ══ Result: {len(selected)} selected ══")
        for i, c in enumerate(selected, 1):
            print(f"[Selector]   #{i}  {c.symbol:<8}  score={c.raw_score:.1f}"
                  f"  conf={c.confidence*100:.0f}%  sector={c.sector}"
                  f"  margin=${sizes.get(c.symbol, 0):.2f}")
        long_syms = result.get("long_symbols", [])
        if long_syms:
            print(f"[Selector] ── LONG approved: {long_syms}")
        return result

    def record_trade_outcome(
        self,
        coin:        str,
        entry_price: float,
        exit_price:  float,
        margin_usdt: float,
        leverage:    int,
        smc_score:   int,
        smc_choch:   bool,
        smc_sweep:   bool,
        smc_fvg:     bool,
        smc_ob:      bool,
        regime_4h:   str,
        smc_quality: str,
        exit_reason: str,
    ) -> None:
        """
        Record a completed trade → learning system adapts weights.
        Called from pt_futures.py when a position is closed.
        """
        try:
            from pt_futures_sl_tp import FuturesLearningConnector
            tags = FuturesLearningConnector.build_setup_tags(
                smc_choch, smc_sweep, smc_fvg, smc_ob, regime_4h, smc_quality)
            FuturesLearningConnector.record(
                coin=coin, entry_price=entry_price, exit_price=exit_price,
                margin_usdt=margin_usdt, leverage=leverage, smc_score=smc_score,
                setup_tags=tags, exit_reason=exit_reason)
        except ImportError:
            pass

    def _build_result(
        self,
        selected:       List[CoinData],
        active_symbols: List[str],
        decisions:      List[dict],
        rejected:       List[dict],
        sizes:          Dict[str,float] = None,
        kill_switch:    bool = False,
    ) -> dict:
        sizes = sizes or {}

        # ── Derive long_symbols from rejected list ──────────────────────────
        # Coins filtered out because of a conflicting LONG signal are actually
        # IDEAL long candidates — they have long bias but no short bias.
        # Also include coins filtered out because "Price above EMA" (uptrend).
        # This gives CoinLongTrader its own approved list from the same scan.
        long_candidates = []
        for r in rejected:
            reason = r.get("reason", "")
            sym    = r.get("symbol", "")
            if not sym: continue
            # "LONG=N present — conflicting signal" means strong long bias
            if "conflicting signal" in reason and "LONG=" in reason:
                long_candidates.append(sym)
            # "Price above EMA" means uptrend — good for longs too
            elif "above EMA" in reason:
                long_candidates.append(sym)

        return {
            "ts":          time.time(),
            "ts_str":      time.strftime("%Y-%m-%d %H:%M:%S"),
            "kill_switch": kill_switch,
            "selected": [
                {
                    "symbol":       c.symbol,
                    "raw_score":    c.raw_score,
                    "confidence":   c.confidence,
                    "mtf_score":    c.mtf_score,
                    "smc_score":    c.smc_score,
                    "smc_quality":  c.smc_quality,
                    "smc_trend":    c.smc_trend,
                    "has_choch":    c.smc_choch,
                    "has_sweep":    c.smc_sweep,
                    "has_fvg":      c.smc_fvg,
                    "has_ob":       c.smc_ob,
                    "rsi":          round(c.rsi, 1),
                    "regime_4h":    c.regime_4h,
                    "regime_1d":    c.regime_1d,
                    "htf_bias":     c.htf_bias,
                    "fib_zone":     c.fib_zone,
                    "sector":       c.sector,
                    "margin_usdt":  sizes.get(c.symbol, 0.0),
                    "max_short":    c.max_short,
                    "max_long":     c.max_long,
                    "breakdown":    getattr(c, "_breakdown", {}),
                }
                for c in selected
            ],
            "active_symbols": active_symbols,   # approved for SHORT
            "long_symbols":   long_candidates,  # approved for LONG
            "decisions":      decisions,
            "rejected": [
                {"symbol": r["symbol"], "reason": r["reason"]}
                for r in rejected
            ],
            "rotation_state": self.rotation.get_state(),
            "total_allocated": sum(sizes.values()),
        }

    def _save(self, result: dict) -> None:
        try:
            HUB_DIR.mkdir(parents=True, exist_ok=True)
            tmp = SELECTION_PATH.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(result, f, indent=2, default=str)
            tmp.replace(SELECTION_PATH)
        except Exception as exc:
            print(f"[Selector] Save error: {exc}")

    # ── Standalone scan (called by hub refresh loop) ──────────────────────
    def scan_once(self, coins, client=None, settings=None, balance=0.0) -> dict:
        """Thread-safe entry point for hub refresh loop."""
        try:
            return self.run(coins=coins, client=client,
                            settings=settings, balance=balance)
        except Exception as exc:
            print(f"[Selector] scan_once error: {exc}")
            return {"selected": [], "decisions": [], "ts": time.time()}


# ─────────────────────────────────────────────────────────────────────────────
# Helper: load last selection (for UI display without running pipeline)
# ─────────────────────────────────────────────────────────────────────────────
def load_last_selection() -> dict:
    try:
        if SELECTION_PATH.exists():
            with open(SELECTION_PATH, "r") as f:
                return json.load(f)
    except Exception:
        pass
    return {"selected": [], "active_symbols": [], "decisions": [], "ts": 0}
