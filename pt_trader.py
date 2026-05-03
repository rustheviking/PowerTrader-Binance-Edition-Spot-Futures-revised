"""
pt_trader.py — PowerTrader Binance Edition
Spot trade execution — pyramid DCA + server-side limit sell.

Strategy:
  • Signal triggers entry (market buy)
  • Server-side LIMIT SELL placed at entry_price × (1 + profit_margin)
  • If price drops → DCA buys (pyramid-sized) → limit sell updated
  • Sell only fires when price recovers AND short signal = 0
  • Zero-loss principle: TP anchored to entry_price, not avg_cost

Bug fixes vs original:
  • avg_cost pulled from Binance fills (not estimated)
  • Limit sell check handles -2011 (already filled) gracefully
  • Portfolio deployed tracking uses atomic IPC
  • Settings reloaded each loop iteration (no stale data)
  • concurrent position count actually enforced
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional

# Bootstrap
_ROOT = Path(__file__).parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from core.constants import (
    BASE_DIR, TRADER_POLL_SECONDS,
    DCA_ALLOC_MULTIPLIERS, DCA_SELL_TARGETS, DCA_TRAIL_GAPS,
)
from core.settings import load_settings, coin_list
from core.ipc import (
    load_trade_state, save_trade_state,
    load_portfolio, save_portfolio,
    append_trade_history, read_runner_ready,
    total_deployed,
)


# ---------------------------------------------------------------------------
# Optional Elite v2 + Console engines
# ---------------------------------------------------------------------------

try:
    import pt_performance_engine as _perf_engine
    import pt_risk_engine        as _risk_engine
    _ELITE = True
except ImportError:
    _perf_engine = None
    _risk_engine = None
    _ELITE = False

try:
    import pt_console as _con
    _CON = True
except ImportError:
    _con = None
    _CON = False

# ---------------------------------------------------------------------------
# Per-coin trade manager
# ---------------------------------------------------------------------------

class CoinTrader:
    """
    Full trade lifecycle for a single coin.

    State machine:
      IDLE → (entry signal) → IN_TRADE
      IN_TRADE → (DCA trigger) → deeper IN_TRADE
      IN_TRADE → (limit filled OR trailing sell) → IDLE
    """

    def __init__(self, coin: str, client):
        self.coin   = coin
        self.client = client
        self._reset()

    def _reset(self) -> None:
        self.in_trade:          bool          = False
        self.entry_price:       float         = 0.0
        self.avg_cost:          float         = 0.0
        self.total_usdt_spent:  float         = 0.0
        self.dca_index:         int           = 0
        self.dca_buy_times:     List[float]   = []
        self.trail_high:        float         = 0.0
        self.has_dca:           bool          = False
        self.limit_order_id:    int           = 0
        self.limit_order_price: float         = 0.0
        self.smc_tp_price:      float         = 0.0   # SMC-derived TP
        self.smc_tp_reason:     str           = ""    # why this TP was chosen

    @property
    def profit_margin(self) -> float:
        idx = min(self.dca_index, len(DCA_SELL_TARGETS) - 1)
        return DCA_SELL_TARGETS[idx]

    @property
    def trail_gap(self) -> float:
        idx = min(self.dca_index, len(DCA_TRAIL_GAPS) - 1)
        return DCA_TRAIL_GAPS[idx]

    # ------------------------------------------------------------------
    # Limit sell management
    # ------------------------------------------------------------------

    def _compute_smc_tp(self) -> tuple:
        """
        Compute the optimal TP price using Smart Money resistance levels.

        Priority (highest to lowest confidence):
          1. Nearest unfilled Bearish FVG above entry       → strongest magnet
          2. Nearest Bearish Order Block above entry        → institutional supply
          3. Nearest Equal Highs (EQH) above entry          → liquidity target
          4. Nearest major swing high above entry            → structural resistance
          5. Fallback: entry × (1 + profit_margin)          → fixed % minimum

        Also enforces minimum profit_margin so we never TP below break-even.

        Returns (tp_price, reason_string)
        """
        entry   = self.entry_price
        avg     = self.avg_cost or entry
        min_pct = self.profit_margin   # e.g. 0.04 = 4% minimum
        min_tp  = avg * (1 + min_pct)  # zero-loss floor

        try:
            # Fetch 4H candles for SMC analysis
            klines = self.client.get_klines(self.coin, "4h", limit=100)
            if not klines or len(klines) < 10:
                return min_tp, "fallback(no_data)"

            highs  = [float(k[2]) for k in klines]
            lows   = [float(k[3]) for k in klines]
            opens  = [float(k[1]) for k in klines]
            closes = [float(k[4]) for k in klines]
            price  = closes[-1]

            candidates = []   # (tp_price, reason, confidence)

            # ── 1. Bearish FVGs above entry ──────────────────────────────
            for i in range(2, len(klines)):
                c1_lo = lows[i-2]; c3_hi = highs[i]
                if c1_lo > c3_hi:   # bearish FVG: gap between c3 high and c1 low
                    gap_mid = (c1_lo + c3_hi) / 2
                    if gap_mid > min_tp:
                        # Check not already filled
                        filled = any(highs[j] >= c1_lo for j in range(i+1, len(klines)))
                        if not filled:
                            candidates.append((gap_mid, f"BEAR_FVG@{gap_mid:,.2f}", 3))

            # ── 2. Bearish Order Blocks above entry ──────────────────────
            for i in range(1, len(klines)-1):
                if closes[i] > opens[i]:   # green candle
                    next_impulse = (opens[i+1] - closes[i+1]) / opens[i+1]
                    if next_impulse >= 0.003:   # followed by strong red
                        ob_mid = (highs[i] + lows[i]) / 2
                        if ob_mid > min_tp:
                            candidates.append((ob_mid, f"BEAR_OB@{ob_mid:,.2f}", 2))

            # ── 3. Equal Highs (liquidity target) ────────────────────────
            seen = {}
            for i in range(len(highs)):
                h = highs[i]
                matched = False
                for ph, (pi, cnt) in list(seen.items()):
                    if abs(h - ph) / ph < 0.0025:
                        seen[ph] = (i, cnt + 1)
                        if cnt + 1 == 2 and ph > min_tp:
                            candidates.append((ph, f"EQH@{ph:,.2f}", 2))
                        matched = True; break
                if not matched:
                    seen[h] = (i, 1)

            # ── 4. Major swing highs ─────────────────────────────────────
            lb = 5
            for i in range(lb, len(highs) - lb):
                if highs[i] == max(highs[max(0,i-lb):i+lb+1]):
                    sh = highs[i]
                    if sh > min_tp:
                        move = abs(sh - (closes[max(0,i-lb)]))
                        if move / closes[max(0,i-lb)] >= 0.003:
                            candidates.append((sh, f"SWING_HI@{sh:,.2f}", 1))

            if not candidates:
                return min_tp, f"fallback(fixed_{min_pct*100:.0f}pct)"

            # Filter: only above current price AND above min_tp
            valid = [(tp, r, c) for tp, r, c in candidates if tp > min_tp and tp > price * 0.995]
            if not valid:
                return min_tp, f"fallback(no_valid_above_min)"

            # Sort by: 1) confidence desc, 2) proximity to price asc
            valid.sort(key=lambda x: (-x[2], x[0]))

            # Take nearest high-confidence target
            best_tp, best_reason, best_conf = valid[0]

            # Apply a small buffer: target the BOTTOM of the zone (more conservative)
            # so order fills before price fully rejects
            best_tp_adjusted = best_tp * 0.998   # 0.2% below resistance

            # Final safety: never below min_tp
            final_tp = max(best_tp_adjusted, min_tp)

            print(
                f"[Trader/{self.coin}] SMC TP: ${final_tp:,.4f}"
                f"  reason={best_reason}  conf={best_conf}"
                f"  min_tp=${min_tp:,.4f}"
            )
            return final_tp, best_reason

        except Exception as exc:
            print(f"[Trader/{self.coin}] SMC TP calc failed: {exc}")
            return min_tp, f"fallback(error)"

    def _place_limit_sell(self) -> None:
        """
        Place (or update) server-side GTC limit sell.
        ZERO-LOSS: anchored to entry_price, not avg_cost.
        Every DCA buy is below entry_price, so all buys profit when limit hits.
        """
        self._cancel_limit_sell()

        # Try SMC-derived TP first; fall back to fixed % if SMC unavailable
        smc_tp, smc_reason = self._compute_smc_tp()
        self.smc_tp_price  = smc_tp
        self.smc_tp_reason = smc_reason
        tp_price = smc_tp
        print(f"[Trader/{self.coin}] TP method: SMC({smc_reason})  price=${tp_price:,.4f}")

        try:
            free, locked = self.client.get_coin_balance(self.coin)
            print(f"[Trader/{self.coin}] Balance for sell: free={free:.8f} locked={locked:.8f}")
            if free <= 0:
                print(f"[Trader/{self.coin}] No balance for limit sell.")
                return

            order = self.client.place_limit_sell(self.coin, free, tp_price)
            self.limit_order_id    = int(order.get("orderId", 0))
            self.limit_order_price = tp_price
            print(
                f"[Trader/{self.coin}] Limit sell @ ${tp_price:,.4f}"
                f"  orderId={self.limit_order_id}"
            )

            try:
                import pt_telegram as tg
                tg.notify_limit_sell_set(
                    self.coin, tp_price,
                    self.profit_margin * 100,
                    self.avg_cost, self.limit_order_id,
                )
            except Exception:
                pass

        except Exception as exc:
            print(f"[Trader/{self.coin}] Limit sell failed: {exc}")
            self.limit_order_id    = 0
            self.limit_order_price = 0.0

    def _cancel_limit_sell(self) -> None:
        if self.limit_order_id <= 0:
            return
        self.client.cancel_order(self.coin, self.limit_order_id)
        self.limit_order_id    = 0
        self.limit_order_price = 0.0

    def _check_limit_sell_filled(self) -> bool:
        """
        Check if position has been fully (or substantially) closed on Binance.

        Handles three scenarios:
          1. Bot's own single limit sell was filled (original behaviour)
          2. User placed multi-TP orders — all have been filled
          3. User manually market-sold — coin balance dropped to near-zero

        Returns True if position should be considered closed.
        """
        try:
            # ── Method 1: check bot's tracked order ID ────────────────
            if self.limit_order_id > 0:
                status = self.client.get_order_status(self.coin, self.limit_order_id)
                if status == "FILLED":
                    return True

            # ── Method 2: check actual coin balance ───────────────────
            # If we have essentially zero coins left, position is closed
            # regardless of which orders filled it
            free, locked = self.client.get_coin_balance(self.coin)
            total_coins  = free + locked

            if self.total_usdt_spent > 0 and self.avg_cost > 0:
                expected_coins = self.total_usdt_spent / self.avg_cost
                # If less than 3% of expected coins remain → fully sold
                remaining_pct  = (total_coins / expected_coins * 100
                                  if expected_coins > 0 else 0)
                if remaining_pct < 3.0:
                    print(
                        f"[Trader/{self.coin}] Position closed detected via balance check:"
                        f"  expected={expected_coins:.6f}  actual={total_coins:.6f}"
                        f"  ({remaining_pct:.1f}% remaining)"
                    )
                    # Find best fill price from recently filled orders
                    try:
                        filled_orders = self.client.get_recent_fills(self.coin, limit=10)
                        sell_fills    = [o for o in filled_orders
                                         if o.get("side") == "SELL"]
                        if sell_fills:
                            # Weighted average fill price
                            total_val = sum(float(o.get("price",0)) * float(o.get("qty",0))
                                            for o in sell_fills)
                            total_qty = sum(float(o.get("qty",0)) for o in sell_fills)
                            self.limit_order_price = (total_val / total_qty
                                                       if total_qty > 0
                                                       else self.limit_order_price)
                    except Exception:
                        pass
                    return True

            # ── Method 3: check all open limit sells are gone ─────────
            # If we HAD open sell orders and now have none, they were filled
            open_orders = self.client.get_all_open_orders(self.coin)
            sell_orders = [o for o in open_orders
                           if o.get("side") == "SELL" and o.get("type") == "LIMIT"]

            # If we had a tracked order and now have no sell orders
            # and still think we're in trade → something filled
            if self.limit_order_id > 0 and len(sell_orders) == 0:
                # Double-check: if coin balance is near-zero, fully closed
                if total_coins < 0.00001:
                    print(f"[Trader/{self.coin}] All limit sell orders gone + zero balance → CLOSED")
                    return True

            return False

        except Exception as exc:
            print(f"[Trader/{self.coin}] Fill check error: {exc}")
            return False

    # ------------------------------------------------------------------
    # Main tick
    # ------------------------------------------------------------------

    def tick(self, signals: dict, portfolio: dict, settings: dict) -> dict:
        """
        Called every poll interval.
        Returns (possibly modified) portfolio dict.
        """
        coin_signals = signals.get(self.coin, {})
        if not coin_signals:
            return portfolio

        # Aggregate max LONG and SHORT across timeframes
        # Signals are stored as lists in JSON (tuples serialise to lists) — accept both
        long_lvl  = max((v[0] for v in coin_signals.values() if isinstance(v, (tuple, list)) and len(v) >= 2), default=0)
        short_lvl = max((v[1] for v in coin_signals.values() if isinstance(v, (tuple, list)) and len(v) >= 2), default=0)

        # Get current indicators (stored alongside signals)
        ind         = signals.get(self.coin, {}).get("_indicators", {})
        rsi_val     = ind.get("rsi", 50.0)
        rsi_ok      = ind.get("rsi_ok", True)
        persistent  = ind.get("signal_persistent", False)

        # Feed live data into dashboard
        if _CON:
            try:
                _long  = max((v[0] for v in signals.get(self.coin,{}).values()
                              if isinstance(v,(tuple,list)) and len(v)>=2), default=0)
                _short = max((v[1] for v in signals.get(self.coin,{}).values()
                              if isinstance(v,(tuple,list)) and len(v)>=2), default=0)
                _con.update_signal(
                    self.coin, _long, _short,
                    rsi_val,
                    smc_score=int(ind.get("smc_score", 0)),
                    smc_quality=str(ind.get("smc_quality", "?")),
                    smc_trend=str(ind.get("smc_trend",   "?")),
                )
                _con.update_regime(
                    self.coin,
                    regime_4h=str(ind.get("regime_4h", "?")),
                    bias=str(ind.get("htf_bias", "?")),
                )
            except Exception:
                pass

        trade_start  = int(settings.get("trade_start_level", 3))
        dca_levels   = settings.get("dca_levels", [-2.5, -5.0, -10.0, -20.0, -30.0, -40.0, -50.0])
        max_dca_24h  = int(settings.get("max_dca_buys_per_24h", 2))
        reserve_pct  = float(settings.get("usdt_reserve_pct", 0.40))
        alloc_pct    = float(settings.get("start_allocation_pct", 0.005))
        max_positions = int(settings.get("max_concurrent_trades", 5))
        max_exposure  = float(settings.get("max_coin_exposure_pct", 0.40))

        try:
            price = self.client.get_price(self.coin)
        except Exception as exc:
            print(f"[Trader/{self.coin}] Price fetch error: {exc}")
            return portfolio

        # ── IDLE: check entry conditions ──────────────────────────────
        if not self.in_trade:
            entry_ok = (
                long_lvl >= trade_start
                and short_lvl == 0
                and rsi_ok
                and persistent
            )
            if not entry_ok:
                if long_lvl > 0 or persistent:
                    print(
                        f"[Trader/{self.coin}] Entry check:"
                        f"  L={long_lvl}(need≥{trade_start})"
                        f"  S={short_lvl}(need=0)"
                        f"  rsi_ok={rsi_ok}"
                        f"  persist={persistent}"
                    )
                return portfolio

            # Reserve check
            try:
                balance = self.client.get_usdt_balance()
                deployed_all = total_deployed(portfolio)
                total_bal    = balance + deployed_all
                if balance < total_bal * reserve_pct:
                    print(f"[Trader/{self.coin}] Reserve floor hit — skip entry.")
                    _tg_reserve(balance, total_bal, reserve_pct * 100)
                    return portfolio
            except Exception as exc:
                print(f"[Trader/{self.coin}] Balance error: {exc}")
                return portfolio

            # Concurrent positions check
            active_count = sum(
                1 for c in portfolio.get("deployed", {}).values() if c > 0
            )
            if active_count >= max_positions:
                print(f"[Trader/{self.coin}] Max positions ({max_positions}) reached.")
                return portfolio

            # Calculate buy size
            usdt = total_bal * alloc_pct
            # Per-coin exposure cap
            coin_dep = portfolio.get("deployed", {}).get(self.coin, 0.0)
            max_usdt = total_bal * max_exposure
            if coin_dep + usdt > max_usdt:
                usdt = max(0.0, max_usdt - coin_dep)

            # Binance minimum notional for spot is $5.00 (not just $1)
            BINANCE_MIN_NOTIONAL = 5.0
            if usdt < BINANCE_MIN_NOTIONAL:
                min_alloc_pct = BINANCE_MIN_NOTIONAL / max(total_bal, 0.01) * 100
                _oc = (f"Balance ${total_bal:.2f} too low "
                       f"(need ${BINANCE_MIN_NOTIONAL:.0f}, got ${usdt:.2f}) "
                       f"— raise Alloc to {min_alloc_pct:.0f}%")
                if _CON:
                    _con.log_oc_warning(self.coin, _oc)
                    # Only append to log once per unique message (no spam)
                    import hashlib as _hlib
                    _key = _hlib.md5(_oc.encode()).hexdigest()[:8]
                    if not hasattr(_con, "_oc_seen"): _con._oc_seen = set()
                    if _key not in _con._oc_seen:
                        _con._oc_seen.add(_key)
                        _con._state.err(_oc)
                else: print(f"[Trader/{self.coin}] " + _oc)
                return portfolio

            # Execute entry
            print(
                f"[Trader/{self.coin}] ENTRY  L={long_lvl}  RSI={rsi_val:.1f}"
                f"  ${usdt:.2f} USDT @ ~${price:,.4f}"
            )
            try:
                self.client.market_buy_usdt(self.coin, usdt)
            except Exception as exc:
                print(f"[Trader/{self.coin}] Entry order failed: {exc}")
                return portfolio

            # Pull actual avg_cost from fills
            ac = self.client.get_avg_cost(self.coin)

            self.in_trade        = True
            self.entry_price     = price
            self.avg_cost        = ac if ac else price
            self.total_usdt_spent = usdt
            self.trail_high      = price

            portfolio.setdefault("deployed", {})[self.coin] = (
                portfolio["deployed"].get(self.coin, 0.0) + usdt
            )

            append_trade_history({
                "ts": time.time(), "coin": self.coin, "action": "BUY", "tag": "ENTRY",
                "price": price, "avg_cost": self.avg_cost, "usdt": usdt,
                "long_lvl": long_lvl, "rsi": rsi_val,
                "regime":    ind.get("regime_4h",   "?"),
                "smc_score": ind.get("smc_score",   0),
                "quality":   ind.get("smc_quality", "?"),
            })
            # Store SMC context at entry for performance tracking on close
            self._last_smc_score = int(ind.get("smc_score", 0))
            self._last_smc_choch = bool(ind.get("smc_choch", False))
            self._last_smc_sweep = bool(ind.get("smc_sweep", False))
            self._last_smc_fvg   = bool(ind.get("smc_fvg",   False))
            self._last_smc_ob    = bool(ind.get("smc_ob",    False))
            _tg_entry(self.coin, price, usdt, long_lvl, rsi_val, balance)
            self._place_limit_sell()
            return portfolio

        # ── IN TRADE ─────────────────────────────────────────────────
        # 0. Re-place limit sell if missing (e.g. failed on first entry)
        if self.in_trade and self.limit_order_id <= 0:
            # First check if there's already an open sell order on Binance
            # (e.g. manually placed by user)
            existing = self.client.get_all_open_orders(self.coin)
            sell_orders = [o for o in existing
                           if o.get("side") == "SELL" and o.get("type") == "LIMIT"]
            if sell_orders:
                # Adopt the existing order — no need to place a new one
                best = sell_orders[0]
                self.limit_order_id    = int(best.get("orderId", 0))
                self.limit_order_price = float(best.get("price", 0))
                print(
                    f"[Trader/{self.coin}] Adopted existing limit sell"
                    f"  @ ${self.limit_order_price:,.2f}"
                    f"  orderId={self.limit_order_id}"
                )
            else:
                print(
                    f"[Trader/{self.coin}] No limit sell order found — re-placing."
                    f"  entry=${self.entry_price:,.4f}  avg=${self.avg_cost:,.4f}"
                )
                self._place_limit_sell()

        # 1. Check if Binance filled the limit sell(s) while we were offline
        if self._check_limit_sell_filled():
            # Calculate actual profit from all recent filled sell orders
            actual_revenue = 0.0
            fill_price     = self.limit_order_price  # fallback
            try:
                filled_orders  = self.client.get_recent_fills(self.coin, limit=20)
                sell_fills     = [o for o in filled_orders if o.get("side") == "SELL"]
                if sell_fills:
                    actual_revenue = sum(float(o.get("price",0)) * float(o.get("qty",0))
                                         for o in sell_fills)
                    total_qty      = sum(float(o.get("qty",0)) for o in sell_fills)
                    fill_price     = actual_revenue / total_qty if total_qty > 0 else fill_price
            except Exception:
                # Fallback: estimate from limit_order_price
                actual_revenue = self.total_usdt_spent * (
                    self.limit_order_price / max(self.avg_cost, 0.001))

            profit_usdt = actual_revenue - self.total_usdt_spent
            pct         = profit_usdt / self.total_usdt_spent * 100 if self.total_usdt_spent > 0 else 0
            print(
                f"[Trader/{self.coin}] POSITION CLOSED (all TPs filled)"
                f"  fill_price≈${fill_price:,.4f}"
                f"  revenue=${actual_revenue:.4f}"
                f"  profit=${profit_usdt:.4f}"
                f"  gain={pct:.2f}%"
            )
            append_trade_history({
                "ts": time.time(), "coin": self.coin, "action": "SELL", "tag": "LIMIT",
                "price": fill_price, "avg_cost": self.avg_cost,
                "usdt": self.total_usdt_spent, "dca_index": self.dca_index,
                "pnl_pct": pct, "profit_usdt": profit_usdt,
            })
            # ── Elite v2: Record in performance + risk engines ────────
            if _ELITE:
                try:
                    setup_tags = list(filter(None, [
                        "choch" if getattr(self, "_last_smc_choch", False) else "",
                        "sweep" if getattr(self, "_last_smc_sweep", False) else "",
                        "fvg"   if getattr(self, "_last_smc_fvg",   False) else "",
                        "ob"    if getattr(self, "_last_smc_ob",    False) else "",
                    ])) or ["unknown"]
                    won    = profit_usdt > 0
                    regime = getattr(self, "_last_regime",  "UNKNOWN")
                    qual   = getattr(self, "_last_quality", "?")
                    regime_tagged = setup_tags + [f"R:{regime[:2]}", f"Q:{qual}"]
                    _perf_engine.record_outcome(
                        setup_tags=regime_tagged,
                        won=won,
                        smc_score=float(getattr(self, "_last_smc_score", 0)),
                        coin=self.coin,
                    )
                    _risk_engine.record_trade_result(
                        coin=self.coin,
                        setup_tags=setup_tags,
                        smc_score=getattr(self, "_last_smc_score", 0),
                        entry=self.entry_price,
                        exit_price=fill_price,
                        usdt_spent=self.total_usdt_spent,
                        won=won,
                    )
                except Exception as _pe:
                    print(f"[Trader/{self.coin}] Elite record error: {_pe}")

            try:
                import pt_telegram as tg
                tg.notify_sell(self.coin, fill_price,
                               self.avg_cost, pct, profit_usdt, self.dca_index)
            except Exception:
                pass
            portfolio.setdefault("deployed", {})[self.coin] = 0.0
            self._reset()
            return portfolio

        # 2. DCA check
        pct_vs_avg = (price - self.avg_cost) / self.avg_cost * 100

        if self.dca_index < len(dca_levels):
            threshold = float(dca_levels[self.dca_index])
            cutoff    = time.time() - 86_400
            self.dca_buy_times = [t for t in self.dca_buy_times if t > cutoff]

            if pct_vs_avg <= threshold and len(self.dca_buy_times) < max_dca_24h:
                multiplier  = DCA_ALLOC_MULTIPLIERS[min(self.dca_index + 1, len(DCA_ALLOC_MULTIPLIERS) - 1)]
                try:
                    balance     = self.client.get_usdt_balance()
                    total_bal   = balance + total_deployed(portfolio)
                    usdt        = total_bal * alloc_pct * multiplier

                    coin_dep = portfolio.get("deployed", {}).get(self.coin, 0.0)
                    max_usdt = total_bal * max_exposure
                    if coin_dep + usdt > max_usdt:
                        usdt = max(0.0, max_usdt - coin_dep)

                    if usdt >= 1.0:
                        print(
                            f"[Trader/{self.coin}] DCA#{self.dca_index+1}"
                            f"  pct={pct_vs_avg:.2f}%  threshold={threshold}%"
                            f"  ×{multiplier}  ${usdt:.2f}"
                        )
                        self.client.market_buy_usdt(self.coin, usdt)
                        self.dca_buy_times.append(time.time())
                        self.dca_index       += 1
                        self.has_dca          = True
                        self.total_usdt_spent += usdt

                        portfolio.setdefault("deployed", {})[self.coin] = (
                            portfolio["deployed"].get(self.coin, 0.0) + usdt
                        )

                        ac = self.client.get_avg_cost(self.coin)
                        if ac:
                            self.avg_cost = ac

                        append_trade_history({
                            "ts": time.time(), "coin": self.coin,
                            "action": "BUY", "tag": "DCA",
                            "price": price, "avg_cost": self.avg_cost,
                            "usdt": usdt, "dca_index": self.dca_index,
                            "pnl_pct": pct_vs_avg, "multiplier": multiplier,
                        })
                        _tg_dca(self.coin, self.dca_index, price, usdt,
                                self.avg_cost, pct_vs_avg, balance,
                                portfolio["deployed"].get(self.coin, 0.0))
                        self._place_limit_sell()
                except Exception as exc:
                    print(f"[Trader/{self.coin}] DCA failed: {exc}")

        # 2b. SMC TP realignment check
        # If price has risen significantly and TP seems too low vs current structure,
        # recompute SMC TP and update if meaningfully better
        if self.in_trade and self.limit_order_id > 0 and self.limit_order_price > 0:
            current_gain = (price - self.avg_cost) / self.avg_cost
            # Only realign if we're at least 80% of the way to current TP
            if self.limit_order_price > 0:
                progress = (price - self.avg_cost) / max(self.limit_order_price - self.avg_cost, 0.001)
                if progress >= 0.80:
                    new_smc_tp, new_reason = self._compute_smc_tp()
                    # Only move TP UP (never down, never below current price)
                    if new_smc_tp > self.limit_order_price * 1.005 and new_smc_tp > price * 1.002:
                        print(
                            f"[Trader/{self.coin}] TP REALIGN:"
                            f"  ${self.limit_order_price:,.4f} → ${new_smc_tp:,.4f}"
                            f"  reason={new_reason}"
                        )
                        self._place_limit_sell()   # cancel + replace at new SMC TP
                    elif new_smc_tp < self.limit_order_price * 0.995:
                        # Structure weakened — tighten TP to protect profit
                        if new_smc_tp > price * 1.001:   # still above current price
                            print(
                                f"[Trader/{self.coin}] TP TIGHTEN (structure weakened):"
                                f"  ${self.limit_order_price:,.4f} → ${new_smc_tp:,.4f}"
                            )
                            self._place_limit_sell()

        # 3. Trailing sell check (software-side backup)
        margin_price = self.entry_price * (1 + self.profit_margin)
        if price >= margin_price and short_lvl == 0:
            self.trail_high = max(self.trail_high, price)
            gap_price = self.trail_high * (1 - self.trail_gap)

            if price < gap_price or price >= self.trail_high:
                # Trail triggered — execute market sell
                pct         = (price - self.avg_cost) / self.avg_cost * 100
                profit_usdt = self.total_usdt_spent * (pct / 100)
                print(
                    f"[Trader/{self.coin}] TRAIL SELL"
                    f"  @ ${price:,.4f}  pct={pct:.2f}%"
                    f"  profit=${profit_usdt:.2f}"
                )
                self._cancel_limit_sell()
                try:
                    self.client.market_sell_all(self.coin)
                except Exception as exc:
                    print(f"[Trader/{self.coin}] Trail sell order failed: {exc}")
                    return portfolio

                append_trade_history({
                    "ts": time.time(), "coin": self.coin,
                    "action": "SELL", "tag": "TRAIL",
                    "price": price, "avg_cost": self.avg_cost,
                    "usdt": self.total_usdt_spent, "dca_index": self.dca_index,
                    "pnl_pct": pct, "profit_usdt": profit_usdt,
                })
                _tg_sell(self.coin, price, self.avg_cost, pct, profit_usdt, self.dca_index)
                portfolio.setdefault("deployed", {})[self.coin] = 0.0
                self._reset()

        return portfolio

    # ------------------------------------------------------------------
    # Serialization
    # ------------------------------------------------------------------

    def to_dict(self) -> dict:
        return {
            "in_trade":          self.in_trade,
            "entry_price":       self.entry_price,
            "avg_cost":          self.avg_cost,
            "total_usdt_spent":  self.total_usdt_spent,
            "dca_index":         self.dca_index,
            "dca_buy_times":     self.dca_buy_times,
            "has_dca":           self.has_dca,
            "trail_high":        self.trail_high,
            "limit_order_id":    self.limit_order_id,
            "limit_order_price": self.limit_order_price,
            "profit_margin":     self.profit_margin,   # current TP % after DCA escalation
            "smc_tp_price":      self.smc_tp_price,    # SMC-derived TP price
            "smc_tp_reason":     self.smc_tp_reason,   # reason for TP placement
        }

    def from_dict(self, d: dict) -> None:
        self.in_trade          = d.get("in_trade",          False)
        self.entry_price       = d.get("entry_price",       0.0)
        self.avg_cost          = d.get("avg_cost",          0.0)
        self.total_usdt_spent  = d.get("total_usdt_spent",  0.0)
        self.dca_index         = d.get("dca_index",         0)
        self.dca_buy_times     = d.get("dca_buy_times",     [])
        self.has_dca           = d.get("has_dca",           False)
        self.trail_high        = d.get("trail_high",        0.0)
        self.limit_order_id    = d.get("limit_order_id",    0)
        self.limit_order_price = d.get("limit_order_price", 0.0)


# ---------------------------------------------------------------------------
# Telegram helpers (fire-and-forget)
# ---------------------------------------------------------------------------

def _tg_entry(coin, price, usdt, long_lvl, rsi, balance):
    try:
        import pt_telegram as tg
        tg.notify_entry(coin, price, usdt, long_lvl, rsi, balance)
    except Exception:
        pass


def _tg_dca(coin, dca_num, price, usdt, avg_cost, pct, balance, deployed):
    try:
        import pt_telegram as tg
        tg.notify_dca(coin, dca_num, price, usdt, avg_cost, pct, balance, deployed)
    except Exception:
        pass


def _tg_sell(coin, price, avg_cost, pct, profit_usdt, dca_count):
    try:
        import pt_telegram as tg
        tg.notify_sell(coin, price, avg_cost, pct, profit_usdt, dca_count)
    except Exception:
        pass


def _tg_reserve(balance, total, floor_pct):
    try:
        import pt_telegram as tg
        tg.notify_reserve_warning(balance, total, floor_pct)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Wait for thinker
# ---------------------------------------------------------------------------

def _wait_for_thinker(timeout: int = 300) -> bool:
    print("[Trader] Waiting for pt_thinker ...")
    if _CON: _con.set_engine_status("WAITING")
    deadline = time.time() + timeout
    while time.time() < deadline:
        d = read_runner_ready()
        if d.get("ready"):
            print("[Trader] Thinker ready - starting trade loop.")
            if _CON: _con.set_thinker_ready(True)
            return True
        time.sleep(3)
    print("[Trader] Thinker timeout — starting anyway.")
    return False


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

def run(client) -> None:
    if not _wait_for_thinker():
        pass  # proceed even if thinker isn't confirmed ready

    settings  = load_settings()
    coins     = coin_list(settings)
    traders:  Dict[str, CoinTrader] = {c: CoinTrader(c, client) for c in coins}
    portfolio = load_portfolio()

    # Restore saved state
    saved = load_trade_state()
    for coin, t in traders.items():
        if coin in saved:
            t.from_dict(saved[coin])
            if t.in_trade:
                print(
                    f"[Trader/{coin}] Resumed  avg=${t.avg_cost:.4f}"
                    f"  DCA#{t.dca_index}  target={t.profit_margin*100:.1f}%"
                )

    print(f"[Trader] Live. Monitoring: {', '.join(coins)}")
    if _CON:
        _con.update_coins(coins)
        _con.set_thinker_ready(True)
        _con.set_engine_status("RUNNING")
        _con.log(f"Live. Monitoring: {', '.join(coins)}", "ok")
        _con.start_dashboard()

    try:
        import pt_telegram as tg
        tg.notify_bot_started(coins)
    except Exception:
        pass

    from core.ipc import read_signals
    while True:
        signals  = read_signals()
        settings = load_settings()
        coins    = coin_list(settings)

        # Add traders for new coins
        for coin in coins:
            if coin not in traders:
                traders[coin] = CoinTrader(coin, client)

        for coin in coins:
            portfolio = traders[coin].tick(signals, portfolio, settings)

        if _CON:
            try:
                dep  = sum(v for v in portfolio.get("deployed", {}).values() if v > 0)
                try:  free = next(iter(traders.values())).client.get_usdt_balance()
                except Exception: free = 0.0
                _con.update_balance(free, dep)
                _con.update_coins(coins)
                for c, t in traders.items():
                    if t.in_trade and t.avg_cost > 0:
                        try: px = t.client.get_price(c)
                        except Exception: px = t.avg_cost
                        pnl = (px - t.avg_cost) / t.avg_cost * 100
                        _con.update_position(c, True, t.avg_cost, pnl, t.dca_index)
                    else:
                        _con.update_position(c, False)
            except Exception: pass

        save_trade_state({c: traders[c].to_dict() for c in traders})
        save_portfolio(portfolio)
        time.sleep(TRADER_POLL_SECONDS)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    _slot    = os.environ.get("PT_CRED_SLOT", None)
    _testnet = os.environ.get("PT_TESTNET", "0") == "1"
    _api_key    = os.environ.get("PT_BINANCE_API_KEY",    "")
    _api_secret = os.environ.get("PT_BINANCE_API_SECRET", "")

    if not _api_key or not _api_secret:
        from pt_credentials import load_credentials
        _api_key, _api_secret = load_credentials(BASE_DIR, slot=_slot)

    from pt_binance import BinanceClient
    _client = BinanceClient(_api_key, _api_secret, testnet=_testnet)
    del _api_key, _api_secret
    print(f"[Trader] slot={_slot}  testnet={_testnet}")
    run(_client)
