"""
pt_futures_sl_tp.py — PowerTrader Elite v2
═══════════════════════════════════════════════════════════════
Futures SL/TP Manager + Active Trade Monitor

Plugs the CRITICAL gap in pt_futures.py:
  After entry → place real Binance stop-loss + take-profit orders
  While active → monitor score decay, trailing SL, partial exits

STOP LOSS:
  For shorts: SL placed ABOVE the sweep high (stops out if breakout)
  Formula: avg_entry × (1 + sl_pct)
  Default sl_pct = 5% above avg_entry

TAKE PROFIT (multi-level):
  TP1 = avg_entry × (1 - tp1_pct)  → 50% of position, closes here
  TP2 = avg_entry × (1 - tp2_pct)  → 30% at next support
  Trail = trailing remainder         → 20% with trailing stop

TRAILING SL:
  Once price drops X% in favor → move SL down to lock profit
  e.g. price falls 2% → trail SL to breakeven
         price falls 4% → trail SL 2% below entry

SCORE DECAY EXIT:
  During active trade, re-score the coin every 30s
  If score drops below EXIT_THRESHOLD → close position early

INTEGRATION:
  Called from pt_futures.py tick() after every entry and DCA
  Saves SL/TP order IDs to futures_state.json
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Optional, Tuple, List

BASE_DIR       = Path(__file__).parent
HUB_DIR        = BASE_DIR / "hub_data"
FUT_STATE_PATH = HUB_DIR / "futures_state.json"
SIGNALS_PATH   = HUB_DIR / "signals.json"
INDICATORS_PATH= HUB_DIR / "indicators.json"

# ─────────────────────────────────────────────────────────────────────────────
# SL/TP Constants (can be overridden per-coin by selector score)
# ─────────────────────────────────────────────────────────────────────────────

SL_PCT_DEFAULT   = 0.05   # 5%  above avg_entry for short SL
TP1_PCT_DEFAULT  = 0.03   # 3%  drop → TP1 (50% of position)
TP2_PCT_DEFAULT  = 0.06   # 6%  drop → TP2 (30% of position)
TRAIL_ACTIVATE   = 0.025  # Start trailing after 2.5% in profit
TRAIL_DISTANCE   = 0.015  # Trail 1.5% behind best price
SCORE_EXIT_THRESHOLD = 0.35  # Exit if score drops below 35% of entry score

# ─────────────────────────────────────────────────────────────────────────────
# SL/TP Order Manager
# ─────────────────────────────────────────────────────────────────────────────

class FuturesSLTPManager:
    """
    Places and manages Stop Loss + Take Profit orders on Binance Futures.

    Lifecycle:
      1. on_entry(coin, avg_entry, qty, leverage) → place SL + TP1 + TP2
      2. on_dca(coin, new_avg_entry, total_qty)   → cancel old SL, place new SL
      3. tick(coin, current_price)                → trailing SL update
      4. on_close(coin)                           → cancel all remaining orders

    Binance Futures order types used:
      STOP_MARKET     → SL (triggers market close when price hits)
      TAKE_PROFIT_MARKET → TP (triggers market close when price hits)
    """

    def __init__(self, client):
        self._client = client
        # Per-coin order tracking: {coin: {sl_id, tp1_id, tp2_id, trail_price, ...}}
        self._orders: dict = {}

    # ── Entry: place SL + TP after opening a short ──────────────────────────
    def on_entry(
        self,
        coin:       str,
        avg_entry:  float,
        qty:        float,
        leverage:   int   = 1,
        sl_pct:     float = SL_PCT_DEFAULT,
        tp1_pct:    float = TP1_PCT_DEFAULT,
        tp2_pct:    float = TP2_PCT_DEFAULT,
        sweep_high: float = 0.0,   # if known, SL goes above this
    ) -> dict:
        """
        Place SL + TP1 + TP2 immediately after opening a short.

        SL placement (SHORT):
          If sweep_high known:  SL = sweep_high × 1.002  (just above the wick)
          Otherwise:            SL = avg_entry × (1 + sl_pct)

        TP1 = avg_entry × (1 - tp1_pct)   50% of position
        TP2 = avg_entry × (1 - tp2_pct)   30% of position
        (remaining 20% managed with trailing stop via tick())
        """
        result = {"coin": coin, "sl_id": 0, "tp1_id": 0, "tp2_id": 0,
                  "sl_price": 0.0, "tp1_price": 0.0, "tp2_price": 0.0}

        if avg_entry <= 0 or qty <= 0:
            return result

        # Calculate levels
        sl_price  = (sweep_high * 1.002) if sweep_high > avg_entry else (avg_entry * (1 + sl_pct))
        tp1_price = avg_entry * (1 - tp1_pct)
        tp2_price = avg_entry * (1 - tp2_pct)

        # Quantities for partial TPs
        qty_tp1 = round(qty * 0.50, 6)   # 50% at TP1
        qty_tp2 = round(qty * 0.30, 6)   # 30% at TP2
        # 20% left for trailing (managed via tick)

        print(
            f"[SLTP/{coin}] Placing orders:"
            f"  SL=${sl_price:,.4f}  TP1=${tp1_price:,.4f}({qty_tp1:.4f})"
            f"  TP2=${tp2_price:,.4f}({qty_tp2:.4f})"
        )

        # Place SL (STOP_MARKET, full position, reduceOnly)
        try:
            sl_order = self._place_stop_market(coin, sl_price, qty)
            result["sl_id"]    = sl_order.get("orderId", 0)
            result["sl_price"] = sl_price
            print(f"[SLTP/{coin}] ✓ SL placed @ ${sl_price:,.4f}  id={result['sl_id']}")
        except Exception as exc:
            print(f"[SLTP/{coin}] ✗ SL failed: {exc}")

        # Place TP1 (50%)
        try:
            tp1_order = self._place_take_profit_market(coin, tp1_price, qty_tp1)
            result["tp1_id"]    = tp1_order.get("orderId", 0)
            result["tp1_price"] = tp1_price
            print(f"[SLTP/{coin}] ✓ TP1 placed @ ${tp1_price:,.4f}  id={result['tp1_id']}")
        except Exception as exc:
            print(f"[SLTP/{coin}] ✗ TP1 failed: {exc}")

        # Place TP2 (30%)
        try:
            tp2_order = self._place_take_profit_market(coin, tp2_price, qty_tp2)
            result["tp2_id"]    = tp2_order.get("orderId", 0)
            result["tp2_price"] = tp2_price
            print(f"[SLTP/{coin}] ✓ TP2 placed @ ${tp2_price:,.4f}  id={result['tp2_id']}")
        except Exception as exc:
            print(f"[SLTP/{coin}] ✗ TP2 failed: {exc}")

        self._orders[coin] = {
            **result,
            "avg_entry":   avg_entry,
            "qty":         qty,
            "trail_best":  avg_entry,   # best price seen (lowest for shorts)
            "trail_sl":    0.0,         # current trailing SL price (0 = not active)
            "tp1_filled":  False,
            "tp2_filled":  False,
            "trail_id":    0,
        }
        self._persist_orders()
        return result

    # ── DCA: update SL after adding to position ──────────────────────────────
    def on_dca(
        self,
        coin:          str,
        new_avg_entry: float,
        total_qty:     float,
        sl_pct:        float = SL_PCT_DEFAULT,
    ) -> dict:
        """
        After DCA buy: cancel old SL, place new SL at new avg_entry level.
        TP levels are NOT moved (they remain at original entry levels = better R:R).
        """
        state = self._orders.get(coin, {})

        # Cancel old SL
        old_sl_id = state.get("sl_id", 0)
        if old_sl_id > 0:
            try:
                self._client.cancel_order(coin, old_sl_id)
                print(f"[SLTP/{coin}] Old SL #{old_sl_id} cancelled (DCA)")
            except Exception as exc:
                print(f"[SLTP/{coin}] Cancel old SL warning: {exc}")

        new_sl_price = new_avg_entry * (1 + sl_pct)
        result = {"sl_id": 0, "sl_price": new_sl_price}
        try:
            sl_order = self._place_stop_market(coin, new_sl_price, total_qty)
            result["sl_id"] = sl_order.get("orderId", 0)
            print(f"[SLTP/{coin}] ✓ New SL (post-DCA) @ ${new_sl_price:,.4f}  id={result['sl_id']}")
        except Exception as exc:
            print(f"[SLTP/{coin}] ✗ New SL (DCA) failed: {exc}")

        if coin in self._orders:
            self._orders[coin].update({
                "sl_id":     result["sl_id"],
                "sl_price":  new_sl_price,
                "avg_entry": new_avg_entry,
                "qty":       total_qty,
            })
        self._persist_orders()
        return result

    # ── Tick: trailing SL management ─────────────────────────────────────────
    def tick(self, coin: str, current_price: float) -> Optional[str]:
        """
        Called every poll cycle for each active short position.
        Manages trailing stop loss.

        Returns action string if something happened:
          "TRAIL_UPDATED"  — trailing SL moved down
          "TRAIL_HIT"      — trailing SL was triggered (price bounced)
          None             — nothing to do
        """
        state = self._orders.get(coin)
        if not state:
            return None

        avg_entry  = state.get("avg_entry",  0.0)
        trail_best = state.get("trail_best", avg_entry)
        trail_sl   = state.get("trail_sl",   0.0)
        trail_id   = state.get("trail_id",   0)

        if avg_entry <= 0 or current_price <= 0:
            return None

        # Update best (lowest) price seen for short
        if current_price < trail_best:
            self._orders[coin]["trail_best"] = current_price
            trail_best = current_price

        profit_pct = (avg_entry - current_price) / avg_entry

        # Activate trailing once price moved enough in our favor
        if profit_pct < TRAIL_ACTIVATE:
            return None

        # New trailing SL = best_price × (1 + TRAIL_DISTANCE)
        new_trail_sl = trail_best * (1 + TRAIL_DISTANCE)

        # Only move SL DOWN (lock more profit) for shorts
        if trail_sl > 0 and new_trail_sl >= trail_sl:
            return None   # SL already lower (better for us), don't move up

        print(
            f"[SLTP/{coin}] Trail SL: {trail_sl:,.4f} → {new_trail_sl:,.4f}"
            f"  (profit={profit_pct*100:.2f}%  best=${trail_best:,.4f})"
        )

        # Cancel old trailing SL
        if trail_id > 0:
            try:
                self._client.cancel_order(coin, trail_id)
            except Exception:
                pass

        # Get remaining qty (after TP1/TP2 fills)
        remaining_qty = self._get_remaining_qty(coin, current_price)
        if remaining_qty <= 0:
            return None

        # Place new trailing SL
        try:
            sl_order = self._place_stop_market(coin, new_trail_sl, remaining_qty)
            self._orders[coin]["trail_id"] = sl_order.get("orderId", 0)
            self._orders[coin]["trail_sl"] = new_trail_sl
            self._persist_orders()
            return "TRAIL_UPDATED"
        except Exception as exc:
            print(f"[SLTP/{coin}] Trail SL place failed: {exc}")
            return None

    def _get_remaining_qty(self, coin: str, current_price: float) -> float:
        """Estimate remaining position qty after TP fills."""
        state = self._orders.get(coin, {})
        total = state.get("qty", 0.0)
        if state.get("tp1_filled"): total -= total * 0.50
        if state.get("tp2_filled"): total -= total * 0.30
        return max(0.0, round(total, 6))

    # ── On close: cancel all open SL/TP orders ───────────────────────────────
    def on_close(self, coin: str) -> None:
        """Cancel all SL/TP/trail orders when position is manually closed."""
        state = self._orders.get(coin, {})
        for key in ("sl_id", "tp1_id", "tp2_id", "trail_id"):
            oid = state.get(key, 0)
            if oid > 0:
                try:
                    self._client.cancel_order(coin, oid)
                    print(f"[SLTP/{coin}] Cancelled {key} #{oid}")
                except Exception as exc:
                    print(f"[SLTP/{coin}] Cancel {key} warning: {exc}")
        if coin in self._orders:
            del self._orders[coin]
        self._persist_orders()

    # ── Check fills ──────────────────────────────────────────────────────────
    def check_fills(self, coin: str) -> List[str]:
        """
        Check which orders have been filled on Binance.
        Returns list of fill events: ["SL_HIT", "TP1_FILLED", "TP2_FILLED"]
        """
        state  = self._orders.get(coin, {})
        events = []

        for key, event in [("sl_id", "SL_HIT"), ("tp1_id", "TP1_FILLED"),
                            ("tp2_id", "TP2_FILLED"), ("trail_id", "TRAIL_HIT")]:
            oid = state.get(key, 0)
            if oid <= 0:
                continue
            try:
                status = self._client.get_order_status(coin, oid)
                if status == "FILLED":
                    events.append(event)
                    print(f"[SLTP/{coin}] {event} — order #{oid} filled!")
                    if key == "tp1_id":
                        self._orders[coin]["tp1_filled"] = True
                    elif key == "tp2_id":
                        self._orders[coin]["tp2_filled"] = True
            except Exception:
                pass

        return events

    # ── Binance futures order placement helpers ──────────────────────────────
    def _place_stop_market(self, coin: str, stop_price: float, qty: float) -> dict:
        """Place STOP_MARKET reduceOnly order (SL for short = triggers BUY)."""
        from pt_binance_futures import symbol_for, _floor_qty, _get_futures_step_decimals
        sym      = symbol_for(coin)
        decimals = _get_futures_step_decimals(self._client._client, sym)
        qty_str  = _floor_qty(qty, decimals)
        return self._client._client.futures_create_order(
            symbol       = sym,
            side         = "BUY",
            type         = "STOP_MARKET",
            stopPrice    = f"{stop_price:.4f}",
            quantity     = qty_str,
            positionSide = "BOTH",
            reduceOnly   = True,
            timeInForce  = "GTC",
        )

    def _place_take_profit_market(self, coin: str, tp_price: float, qty: float) -> dict:
        """Place TAKE_PROFIT_MARKET reduceOnly order (TP for short = BUY)."""
        from pt_binance_futures import symbol_for, _floor_qty, _get_futures_step_decimals
        sym      = symbol_for(coin)
        decimals = _get_futures_step_decimals(self._client._client, sym)
        qty_str  = _floor_qty(qty, decimals)
        return self._client._client.futures_create_order(
            symbol       = sym,
            side         = "BUY",
            type         = "TAKE_PROFIT_MARKET",
            stopPrice    = f"{tp_price:.4f}",
            quantity     = qty_str,
            positionSide = "BOTH",
            reduceOnly   = True,
            timeInForce  = "GTC",
        )

    # ── Persistence ──────────────────────────────────────────────────────────
    def _persist_orders(self) -> None:
        """Save order state to hub_data/futures_sltp.json for restart recovery."""
        try:
            path = HUB_DIR / "futures_sltp.json"
            tmp  = path.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"orders": self._orders, "ts": time.time()}, f, indent=2)
            tmp.replace(path)
        except Exception as exc:
            print(f"[SLTP] Persist error: {exc}")

    def load_from_disk(self) -> None:
        """Restore order state after restart."""
        try:
            path = HUB_DIR / "futures_sltp.json"
            if path.exists():
                with open(path) as f:
                    data = json.load(f)
                self._orders = data.get("orders", {})
                print(f"[SLTP] Restored {len(self._orders)} coin SL/TP states")
        except Exception as exc:
            print(f"[SLTP] Load error: {exc}")


# ─────────────────────────────────────────────────────────────────────────────
# Active Trade Monitor
# ─────────────────────────────────────────────────────────────────────────────

class ActiveTradeMonitor:
    """
    Monitors active short positions for:
      1. Score decay        → early exit if setup deteriorating
      2. Opposing signals   → reduce or exit if long signal appears
      3. Regime flip        → emergency close if market turns bullish
      4. Fill detection     → SL/TP hit detection
      5. Partial exit log   → records TP1/TP2 fills to history

    Called every tick from pt_futures.py coin_trader.tick()
    """

    def __init__(self, sl_tp_manager: FuturesSLTPManager):
        self._sltp    = sl_tp_manager
        # Per-coin score tracking: {coin: {entry_score, score_history, entry_ts}}
        self._tracked : dict = {}

    def on_entry(self, coin: str, entry_score: float) -> None:
        """Register a new position for monitoring."""
        self._tracked[coin] = {
            "entry_score":   entry_score,
            "score_history": [entry_score],
            "entry_ts":      time.time(),
            "last_action":   None,
        }
        print(f"[Monitor/{coin}] Tracking started  entry_score={entry_score:.1f}")

    def on_close(self, coin: str) -> None:
        """Deregister coin from monitoring."""
        self._tracked.pop(coin, None)
        self._sltp.on_close(coin)

    def tick(
        self,
        coin:          str,
        current_price: float,
        current_score: float,
        short_signal:  int,
        long_signal:   int,
        regime_4h:     str,
    ) -> Optional[str]:
        """
        Called every poll cycle. Returns action recommendation:
          "EXIT_SCORE_DECAY"  — close: setup deteriorated
          "EXIT_REGIME_FLIP"  — close: market turned bullish
          "REDUCE_LONG_SIGNAL"— close 50%: conflicting long signal appeared
          "TRAIL_UPDATED"     — trailing SL moved
          "SL_HIT"            — stop loss triggered
          "TP1_FILLED"        — first take profit hit
          "TP2_FILLED"        — second take profit hit
          None                — nothing to do
        """
        state = self._tracked.get(coin)
        if not state:
            return None

        # ── Update score history ──────────────────────────────────────────
        history = state["score_history"]
        history.append(current_score)
        if len(history) > 6: history.pop(0)

        # ── Check SL/TP fills ─────────────────────────────────────────────
        fill_events = self._sltp.check_fills(coin)
        if "SL_HIT" in fill_events:
            print(f"[Monitor/{coin}] SL HIT — position closed by stop")
            self.on_close(coin)
            return "SL_HIT"
        if "TP1_FILLED" in fill_events:
            print(f"[Monitor/{coin}] TP1 FILLED — 50% position closed at profit")
            return "TP1_FILLED"
        if "TP2_FILLED" in fill_events:
            print(f"[Monitor/{coin}] TP2 FILLED — 30% more closed at profit")
            return "TP2_FILLED"
        if "TRAIL_HIT" in fill_events:
            print(f"[Monitor/{coin}] TRAILING SL HIT — remainder closed")
            self.on_close(coin)
            return "SL_HIT"

        # ── Trailing SL update ────────────────────────────────────────────
        trail_action = self._sltp.tick(coin, current_price)
        if trail_action:
            return trail_action

        # ── Regime flip check ─────────────────────────────────────────────
        if regime_4h == "TREND_BULL" and long_signal >= 3:
            print(f"[Monitor/{coin}] REGIME FLIP → 4H=TREND_BULL + L={long_signal}")
            return "EXIT_REGIME_FLIP"

        # ── Score decay check ─────────────────────────────────────────────
        entry_score = state["entry_score"]
        if len(history) >= 3 and entry_score > 0:
            curr   = history[-1]
            oldest = history[-3]
            decay  = (oldest - curr) / max(oldest, 0.01)

            # Fast decay: >40% score drop in 3 cycles
            if decay > 0.40 and curr < entry_score * SCORE_EXIT_THRESHOLD:
                print(
                    f"[Monitor/{coin}] SCORE DECAY EXIT"
                    f"  {oldest:.1f}→{curr:.1f} ({decay*100:.0f}% drop)"
                    f"  entry={entry_score:.1f}"
                )
                return "EXIT_SCORE_DECAY"

        # ── Opposing long signal ──────────────────────────────────────────
        if long_signal >= 3 and short_signal == 0:
            last_action = state.get("last_action")
            if last_action != "REDUCE_LONG_SIGNAL":
                print(f"[Monitor/{coin}] Opposing LONG={long_signal} — recommend reduce")
                self._tracked[coin]["last_action"] = "REDUCE_LONG_SIGNAL"
                return "REDUCE_LONG_SIGNAL"

        return None


# ─────────────────────────────────────────────────────────────────────────────
# Futures Learning Connector
# ─────────────────────────────────────────────────────────────────────────────

class FuturesLearningConnector:
    """
    Connects futures trade outcomes to pt_performance_engine.py
    so adaptive weights improve over time based on what actually works.

    Called after every COVER (position close) with:
      - Setup tags (what signals were active at entry)
      - Whether it was a win or loss
      - SMC score at entry
      - Actual P&L

    The performance engine then:
      - Increases weights for signals that led to wins
      - Decreases weights for signals that led to losses
    """

    @staticmethod
    def record(
        coin:        str,
        entry_price: float,
        exit_price:  float,
        margin_usdt: float,
        leverage:    int,
        smc_score:   int,
        setup_tags:  List[str],
        exit_reason: str,       # "COVER", "SL_HIT", "ROTATE_OUT", "TRAIL_HIT"
    ) -> None:
        """Record a completed futures trade to the performance engine."""
        try:
            import pt_performance_engine as pe
            import pt_risk_engine as re_engine

            # For shorts: profit = price went DOWN
            pnl_pct  = (entry_price - exit_price) / entry_price
            pnl_usdt = margin_usdt * pnl_pct * leverage
            won      = pnl_usdt > 0

            # Tag with exit reason so engine learns which setups exit well
            tags_with_exit = setup_tags + [f"exit:{exit_reason}", "SHORT"]

            pe.record_outcome(
                setup_tags = tags_with_exit,
                won        = won,
                smc_score  = float(smc_score),
                coin       = coin,
            )
            re_engine.record_trade_result(
                coin       = coin,
                setup_tags = tags_with_exit,
                smc_score  = smc_score,
                entry      = entry_price,
                exit_price = exit_price,
                usdt_spent = margin_usdt,
                won        = won,
            )
            result_str = "WIN" if won else "LOSS"
            print(
                f"[Learning/{coin}] {result_str}"
                f"  pnl=${pnl_usdt:+.2f}  score={smc_score}"
                f"  tags={'+'.join(tags_with_exit[:4])}"
                f"  reason={exit_reason}"
            )
        except ImportError:
            pass   # Performance engine not installed — skip silently
        except Exception as exc:
            print(f"[Learning/{coin}] Record error: {exc}")

    @staticmethod
    def build_setup_tags(
        smc_choch:   bool,
        smc_sweep:   bool,
        smc_fvg:     bool,
        smc_ob:      bool,
        regime_4h:   str,
        smc_quality: str,
    ) -> List[str]:
        """Build setup tag list from entry indicators."""
        tags = []
        if smc_choch:   tags.append("choch")
        if smc_sweep:   tags.append("sweep")
        if smc_fvg:     tags.append("fvg")
        if smc_ob:      tags.append("ob")
        tags.append(f"R:{regime_4h[:4]}")
        tags.append(f"Q:{smc_quality}")
        return tags or ["unknown"]


# ─────────────────────────────────────────────────────────────────────────────
# Universe Scanner — Step 1 of the pipeline
# ─────────────────────────────────────────────────────────────────────────────

class FuturesUniverseScanner:
    """
    Scans ALL available USDT-M futures pairs and pre-filters to a tradeable
    universe before the selector runs.

    Pre-filters (hard gates before even scoring):
      Volume: 24h volume > $10M (liquid enough to trade)
      Exclude stablecoins / leveraged tokens
      Exclude coins where funding is extreme
      Sort by volume descending → top N = universe

    Output: list of coin tickers (e.g. ["BTC","ETH","BNB","SOL","XRP",...])
    Saved to: hub_data/futures_universe.json (refreshed every 4H)
    """

    UNIVERSE_PATH    = HUB_DIR / "futures_universe.json"
    REFRESH_INTERVAL = 4 * 3600   # 4 hours

    # Tokens to always exclude
    EXCLUDE_KEYWORDS = [
        "USDC","USDT","BUSD","DAI","TUSD","USDP",   # stablecoins
        "UP","DOWN","BULL","BEAR","3L","3S","2L","2S",# leveraged tokens
        "BTCDOM","DEFI","ALT","TOTAL",               # index products
    ]

    @classmethod
    def should_refresh(cls) -> bool:
        try:
            if cls.UNIVERSE_PATH.exists():
                data = json.loads(cls.UNIVERSE_PATH.read_text())
                return time.time() - data.get("ts", 0) > cls.REFRESH_INTERVAL
        except Exception:
            pass
        return True

    @classmethod
    def scan(cls, client, min_volume_usdt: float = 10_000_000, max_coins: int = 50) -> List[str]:
        """
        Fetch all USDT-M futures pairs, filter by volume/exclusions.
        Returns list of coin tickers (without USDT suffix).
        """
        try:
            # Get exchange info for all symbols
            info = client._client.futures_exchange_info()
            symbols = [
                s["baseAsset"]
                for s in info.get("symbols", [])
                if (s.get("quoteAsset") == "USDT"
                    and s.get("status") == "TRADING"
                    and s.get("contractType") == "PERPETUAL"
                    and not any(kw in s["symbol"] for kw in cls.EXCLUDE_KEYWORDS))
            ]

            # Get 24h ticker data for volume filter
            tickers = client._client.futures_ticker()
            vol_map = {
                t["symbol"].replace("USDT", ""): float(t.get("quoteVolume", 0))
                for t in tickers
                if t["symbol"].endswith("USDT")
            }

            # Filter and sort by volume
            filtered = sorted(
                [(s, vol_map.get(s, 0)) for s in symbols if vol_map.get(s, 0) >= min_volume_usdt],
                key=lambda x: -x[1]
            )[:max_coins]

            coins = [s for s, _ in filtered]
            print(f"[Universe] Scanned {len(symbols)} pairs → {len(coins)} qualify (vol≥${min_volume_usdt/1e6:.0f}M)")
            for s, v in filtered[:10]:
                print(f"[Universe]   {s:<10} ${v/1e6:.0f}M/24h")

            # Save
            data = {"coins": coins, "ts": time.time(), "count": len(coins),
                    "ts_str": time.strftime("%Y-%m-%d %H:%M:%S")}
            tmp = cls.UNIVERSE_PATH.with_suffix(".tmp")
            with open(tmp, "w") as f: json.dump(data, f, indent=2)
            tmp.replace(cls.UNIVERSE_PATH)
            return coins

        except Exception as exc:
            print(f"[Universe] Scan failed: {exc} — using fallback list")
            return cls.load_cached()

    @classmethod
    def load_cached(cls) -> List[str]:
        """Load last scanned universe from disk."""
        try:
            if cls.UNIVERSE_PATH.exists():
                data = json.loads(cls.UNIVERSE_PATH.read_text())
                coins = data.get("coins", [])
                print(f"[Universe] Using cached universe ({len(coins)} coins, "
                      f"age={int((time.time()-data.get('ts',0))/3600)}h)")
                return coins
        except Exception:
            pass
        # Hard fallback — top perpetuals by typical volume
        return ["BTC","ETH","BNB","SOL","XRP","ADA","DOGE","AVAX",
                "LINK","DOT","MATIC","UNI","ATOM","LTC","ETC",
                "APT","OP","ARB","INJ","SUI","TIA","NEAR","FIL"]


# ─────────────────────────────────────────────────────────────────────────────
# Full pipeline integration helper
# ─────────────────────────────────────────────────────────────────────────────

def get_scan_universe(client, settings: dict) -> List[str]:
    """
    Get the list of coins to scan.

    Priority:
      1. If universe scanner is available + client connected → auto-scan all pairs
      2. If cached universe exists → use it
      3. Fall back to configured coins from settings
    """
    # Use configured coins if user has more than 3 (specific selection)
    configured = settings.get("coins", [])
    if isinstance(configured, str):
        configured = [c.strip() for c in configured.split(",") if c.strip()]

    if client and FuturesUniverseScanner.should_refresh():
        try:
            return FuturesUniverseScanner.scan(client)
        except Exception:
            pass

    cached = FuturesUniverseScanner.load_cached()
    if cached:
        return cached

    return [c.upper() for c in configured if c.strip()]
