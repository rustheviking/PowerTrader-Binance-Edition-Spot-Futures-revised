"""
pt_binance_futures.py — PowerTrader Binance Edition
Thin wrapper around python-binance for USDT-M Futures trading.

Supports:
  • LIVE  → fapi.binance.com        (real USDT-M Futures)
  • DEMO  → testnet.binancefuture.com (Binance Futures Testnet)

Note on Demo mode:
  The Binance Futures Testnet requires separate API keys generated at:
    https://testnet.binancefuture.com
  These are NOT the same as real API keys.

Safety hardcaps:
  • MAX_LEVERAGE  = 3   (never exceeds 3× even if settings say higher)
  • Isolated margin mode enforced on every position open
  • Minimum notional $5 checked before every order

Bug fixes vs common patterns:
  • Uses futures_create_order, not order_market_buy (spot method)
  • Quantity calculated from margin × leverage / mark_price
  • Lot size floored to stepSize from futures exchange info
  • Liquidation distance computed from mark price vs liquidation price
"""

from __future__ import annotations

import math
import time
from typing import Dict, List, Optional, Tuple

try:
    from binance.client import Client          # type: ignore
    from binance.exceptions import (           # type: ignore
        BinanceAPIException, BinanceOrderException
    )
    _BINANCE_OK = True
except ImportError:
    _BINANCE_OK = False


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _require_binance() -> None:
    if not _BINANCE_OK:
        raise RuntimeError(
            "python-binance is not installed.\n"
            "Run: pip install python-binance"
        )


def symbol_for(coin: str) -> str:
    """'BTC' → 'BTCUSDT'  (idempotent)"""
    coin = coin.upper().strip()
    return coin if coin.endswith("USDT") else coin + "USDT"


# Cache step sizes per symbol so we don't hit the API repeatedly
_STEP_CACHE: dict = {}

def _get_futures_step_decimals(client, symbol: str) -> int:
    """Fetch LOT_SIZE stepSize for a futures symbol → decimal places."""
    global _STEP_CACHE
    if symbol in _STEP_CACHE:
        return _STEP_CACHE[symbol]
    try:
        info = client.futures_exchange_info()
        for s in info.get("symbols", []):
            if s["symbol"] == symbol:
                for f in s.get("filters", []):
                    if f.get("filterType") == "LOT_SIZE":
                        step = f.get("stepSize", "0.001")
                        if "." in step:
                            dec = len(step.rstrip("0").split(".")[1])
                        else:
                            dec = 0
                        _STEP_CACHE[symbol] = dec
                        return dec
    except Exception:
        pass
    _STEP_CACHE[symbol] = 3
    return 3


def _floor_qty(qty: float, decimals: int) -> str:
    """Floor to N decimals, return plain decimal string (no scientific notation)."""
    factor  = 10 ** decimals
    floored = int(qty * factor) / factor
    return f"{floored:.{decimals}f}"


# ---------------------------------------------------------------------------
# BinanceFuturesClient
# ---------------------------------------------------------------------------

class BinanceFuturesClient:
    """
    USDT-M Futures wrapper for PowerTrader.

    Instantiate once at startup, pass to pt_futures.py engine.
    API keys are held only in this object — never written to disk.
    """

    MAX_LEVERAGE = 3   # hard cap — safety first

    def __init__(self, api_key: str, api_secret: str, testnet: bool = False):
        _require_binance()
        self._client = Client(api_key, api_secret, testnet=False)
        self.testnet = testnet

        if testnet:
            # Binance Futures Testnet
            self._client.FUTURES_URL = "https://testnet.binancefuture.com/fapi"
        del api_key, api_secret

    # ------------------------------------------------------------------
    # Price / market data
    # ------------------------------------------------------------------

    def get_mark_price(self, coin: str) -> float:
        """Current mark price for coin/USDT perpetual."""
        sym  = symbol_for(coin)
        data = self._client.futures_mark_price(symbol=sym)
        return float(data["markPrice"])

    def get_price(self, coin: str) -> float:
        """Alias: mark price (for compatibility with hub refresh code)."""
        return self.get_mark_price(coin)

    def get_klines(self, coin: str, interval: str, limit: int = 100) -> List[List]:
        """
        Fetch OHLCV klines.
        Tries futures endpoint first; falls back to public spot API if needed.
        Public spot klines require no authentication and have full history.
        """
        sym = symbol_for(coin)
        try:
            result = self._client.futures_klines(symbol=sym, interval=interval, limit=limit)
            if result:
                return result
        except Exception:
            pass
        # Fallback: public spot klines (same OHLCV format, no auth needed)
        return self._public_spot_klines(sym, interval, limit=limit)

    def get_klines_range(self, coin: str, interval: str,
                          start_ms: int, end_ms: int, limit: int = 1000) -> List[List]:
        """
        Fetch klines within a time range (used by pt_trainer for full history).

        Root cause of "0 candles" bug:
          Futures TESTNET (testnet.binancefuture.com) has very limited history
          (only a few months) and returns [] for any startTime before ~2022.
          The trainer starts from 2017, so every batch returns 0 candles.

        Fix:
          Always use the PUBLIC Binance spot API (api.binance.com/api/v3/klines)
          for historical training data. Spot klines:
            • Require NO authentication (completely public endpoint)
            • Have full history back to 2017 for BTC/ETH
            • Return identical OHLCV format to futures klines
            • Price boundaries are the same whether derived from spot or futures
        """
        sym = symbol_for(coin)
        # Always use public spot API for range queries (training)
        # so testnet / futures mode never breaks historical data access
        return self._public_spot_klines(
            sym, interval,
            start_ms=start_ms, end_ms=end_ms, limit=limit,
        )

    @staticmethod
    def _public_spot_klines(
        symbol: str,
        interval: str,
        start_ms: int = None,
        end_ms:   int = None,
        limit:    int = 1000,
    ) -> List[List]:
        """
        Fetch klines from the public Binance spot REST API.
        No API key required. Endpoint: api.binance.com/api/v3/klines
        Returns the same list-of-lists format as python-binance methods.
        """
        import urllib.request, urllib.parse, json as _json

        params: dict = {"symbol": symbol, "interval": interval, "limit": min(limit, 1000)}
        if start_ms is not None:
            params["startTime"] = int(start_ms)
        if end_ms is not None:
            params["endTime"] = int(end_ms)

        url = "https://api.binance.com/api/v3/klines?" + urllib.parse.urlencode(params)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "PowerTrader/1.0"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                return _json.loads(resp.read())
        except Exception as exc:
            print(f"[FuturesClient] public klines fallback failed ({symbol} {interval}): {exc}")
            return []

    def get_funding_rate(self, coin: str) -> float:
        """
        Current funding rate for coin (as decimal, e.g. 0.0001 = 0.01%).
        Positive = longs pay shorts. Negative = shorts pay longs.
        We skip shorting when rate is very negative (shorts pay a lot).
        """
        sym = symbol_for(coin)
        try:
            data = self._client.futures_mark_price(symbol=sym)
            return float(data.get("lastFundingRate", 0.0))
        except Exception:
            return 0.0

    # ------------------------------------------------------------------
    # Account / balances
    # ------------------------------------------------------------------

    def get_usdt_balance(self) -> float:
        """Available USDT balance in the futures wallet."""
        try:
            balances = self._client.futures_account_balance()
            for b in balances:
                if b.get("asset") == "USDT":
                    return float(b.get("availableBalance", 0.0))
        except Exception as exc:
            print(f"[FuturesClient] get_usdt_balance failed: {exc}")
            raise
        return 0.0

    def get_position(self, coin: str) -> Optional[dict]:
        """
        Return current position info for coin.

        Returns dict with:
          entry_price       : float
          position_amt      : float (positive = long, negative = short)
          unrealized_pnl    : float
          leverage          : int
          liquidation_price : float
          side              : 'SHORT' | 'LONG' | 'NONE'
          margin_type       : 'isolated' | 'cross'
        Returns None if no position.
        """
        sym = symbol_for(coin)
        try:
            positions = self._client.futures_position_information(symbol=sym)
            for pos in positions:
                amt = float(pos.get("positionAmt", 0.0))
                if abs(amt) > 1e-8:
                    side = "SHORT" if amt < 0 else "LONG"
                    return {
                        "entry_price":       float(pos.get("entryPrice", 0.0)),
                        "position_amt":      abs(amt),
                        "unrealized_pnl":    float(pos.get("unrealizedProfit", 0.0)),
                        "leverage":          int(pos.get("leverage", 1)),
                        "liquidation_price": float(pos.get("liquidationPrice", 0.0)),
                        "side":              side,
                        "margin_type":       pos.get("marginType", "isolated"),
                        "notional":          float(pos.get("notional", 0.0)),
                    }
        except Exception as exc:
            print(f"[FuturesClient] get_position failed for {coin}: {exc}")
        return None

    def get_all_positions(self) -> List[dict]:
        """
        Return all open positions (qty != 0) across all symbols.
        Used by hub KPI strip to count open shorts.
        """
        positions = []
        try:
            raw = self._client.futures_position_information()
            for pos in raw:
                amt = float(pos.get("positionAmt", 0.0))
                if abs(amt) > 1e-8:
                    side = "SHORT" if amt < 0 else "LONG"
                    positions.append({
                        "coin":           pos.get("symbol", "").replace("USDT", ""),
                        "symbol":         pos.get("symbol", ""),
                        "side":           side,
                        "entry_price":    float(pos.get("entryPrice", 0.0)),
                        "position_amt":   abs(amt),
                        "unrealized_pnl": float(pos.get("unrealizedProfit", 0.0)),
                        "leverage":       int(pos.get("leverage", 1)),
                    })
        except Exception as exc:
            print(f"[FuturesClient] get_all_positions failed: {exc}")
        return positions

    # ------------------------------------------------------------------
    # Safety checks
    # ------------------------------------------------------------------

    def compute_liquidation_distance(self, coin: str) -> float:
        """
        Returns distance to liquidation price as % of mark price.
        e.g. 8.5 means liquidation is 8.5% away from current mark price.
        Returns 100.0 if no position (safe).
        """
        try:
            pos        = self.get_position(coin)
            if not pos:
                return 100.0
            mark       = self.get_mark_price(coin)
            liq        = pos["liquidation_price"]
            if mark <= 0 or liq <= 0:
                return 100.0
            if pos["side"] == "SHORT":
                dist = (liq - mark) / mark * 100
            else:
                dist = (mark - liq) / mark * 100
            return max(0.0, dist)
        except Exception:
            return 100.0

    def is_safe_to_add(self, coin: str, min_distance_pct: float = 10.0) -> bool:
        """
        Returns True if it's safe to add to the position
        (liquidation is more than min_distance_pct away).
        """
        dist = self.compute_liquidation_distance(coin)
        return dist >= min_distance_pct

    # ------------------------------------------------------------------
    # Order placement
    # ------------------------------------------------------------------

    def _set_leverage(self, coin: str, leverage: int) -> None:
        """Set leverage for a symbol (capped at MAX_LEVERAGE)."""
        sym = symbol_for(coin)
        lev = max(1, min(leverage, self.MAX_LEVERAGE))
        try:
            self._client.futures_change_leverage(symbol=sym, leverage=lev)
        except BinanceAPIException as exc:
            if exc.code == -4046:
                pass  # "No need to change leverage." — already set
            else:
                print(f"[FuturesClient] set_leverage warning: {exc}")

    def _set_isolated_margin(self, coin: str) -> None:
        """Switch symbol to ISOLATED margin mode (prevents cascade liquidation)."""
        sym = symbol_for(coin)
        try:
            self._client.futures_change_margin_type(symbol=sym, marginType="ISOLATED")
        except BinanceAPIException as exc:
            if exc.code == -4046:
                pass  # Already isolated
            else:
                print(f"[FuturesClient] set_isolated_margin note: {exc}")

    def open_short(self, coin: str, margin_usdt: float, leverage: int) -> dict:
        """
        Open a new SHORT position.

        Args:
            coin:         coin ticker (e.g. "BTC")
            margin_usdt:  how much USDT to use as margin
            leverage:     desired leverage (capped at MAX_LEVERAGE)

        Returns Binance order response dict.
        """
        sym = symbol_for(coin)
        lev = max(1, min(leverage, self.MAX_LEVERAGE))

        self._set_isolated_margin(coin)
        self._set_leverage(coin, lev)

        # Calculate quantity: notional = margin × leverage, qty = notional / price
        mark = self.get_mark_price(coin)
        if mark <= 0:
            raise ValueError(f"Invalid mark price for {coin}: {mark}")

        notional = margin_usdt * lev
        raw_qty  = notional / mark
        decimals = _get_futures_step_decimals(self._client, sym)
        qty_str  = _floor_qty(raw_qty, decimals)
        qty_f    = float(qty_str)

        if qty_f * mark < 5.0:
            raise ValueError(
                f"Notional ${qty_f * mark:.2f} below $5 minimum. "
                f"Increase margin or leverage. (qty={qty_str} @ ${mark:,.2f})"
            )

        print(
            f"[FuturesClient] OPEN SHORT {sym}"
            f"  margin=${margin_usdt:.2f}  lev={lev}×"
            f"  qty={qty_str}  mark=${mark:,.2f}"
            f"  notional=${qty_f*mark:,.2f}"
        )

        return self._client.futures_create_order(
            symbol=sym,
            side="SELL",
            type="MARKET",
            quantity=qty_str,
            positionSide="BOTH",   # One-way mode
        )

    def add_short(self, coin: str, margin_usdt: float, leverage: int) -> dict:
        """
        Add to an existing SHORT position (DCA into short).
        Same mechanics as open_short — just adds on top of existing position.
        """
        return self.open_short(coin, margin_usdt, leverage)

    def close_short(self, coin: str) -> dict:
        """
        Close the entire SHORT position for coin (BUY to cover).
        """
        sym = symbol_for(coin)
        pos = self.get_position(coin)
        if not pos:
            raise ValueError(f"No open position for {coin} to close.")

        qty_f    = pos["position_amt"]
        decimals = _get_futures_step_decimals(self._client, sym)
        qty_str  = _floor_qty(qty_f, decimals)

        print(f"[FuturesClient] CLOSE SHORT {sym}  qty={qty_str}")

        return self._client.futures_create_order(
            symbol=sym,
            side="BUY",
            type="MARKET",
            quantity=qty_str,
            positionSide="BOTH",
            reduceOnly=True,
        )

    def close_short_partial(self, coin: str, pct: float) -> dict:
        """
        Close a percentage of the SHORT position.
        pct: 0.0–1.0 (e.g. 0.5 = close 50%)
        """
        sym = symbol_for(coin)
        pos = self.get_position(coin)
        if not pos:
            raise ValueError(f"No open position for {coin} to partially close.")

        qty_f    = pos["position_amt"] * max(0.01, min(1.0, pct))
        decimals = _get_futures_step_decimals(self._client, sym)
        qty_str  = _floor_qty(qty_f, decimals)

        if float(qty_str) <= 0:
            raise ValueError(f"Partial close qty too small after rounding: {qty_f:.8f}")

        print(f"[FuturesClient] CLOSE SHORT PARTIAL {sym}  qty={qty_str}  ({pct*100:.0f}%)")

        return self._client.futures_create_order(
            symbol=sym,
            side="BUY",
            type="MARKET",
            quantity=qty_str,
            positionSide="BOTH",
            reduceOnly=True,
        )

    def place_limit_close(self, coin: str, qty: float, price: float) -> dict:
        """Place a GTC limit BUY order to close a short at a specific price."""
        sym      = symbol_for(coin)
        decimals = _get_futures_step_decimals(self._client, sym)
        qty_str  = _floor_qty(qty, decimals)
        return self._client.futures_create_order(
            symbol=sym,
            side="BUY",
            type="LIMIT",
            quantity=qty_str,
            price=f"{price:.2f}",
            timeInForce="GTC",
            positionSide="BOTH",
            reduceOnly=True,
        )

    # ------------------------------------------------------------------
    # LONG position methods  (mirror of SHORT — BUY to open, SELL to close)
    # ------------------------------------------------------------------

    def open_long(self, coin: str, margin_usdt: float, leverage: int) -> dict:
        """
        Open a new LONG position (BUY futures contract).

        Args:
            coin:         coin ticker (e.g. "BTC")
            margin_usdt:  USDT margin to use
            leverage:     desired leverage (capped at MAX_LEVERAGE)

        Returns Binance order response dict.
        """
        sym = symbol_for(coin)
        lev = max(1, min(leverage, self.MAX_LEVERAGE))

        self._set_isolated_margin(coin)
        self._set_leverage(coin, lev)

        mark = self.get_mark_price(coin)
        if mark <= 0:
            raise ValueError(f"Invalid mark price for {coin}: {mark}")

        notional = margin_usdt * lev
        raw_qty  = notional / mark
        decimals = _get_futures_step_decimals(self._client, sym)
        qty_str  = _floor_qty(raw_qty, decimals)
        qty_f    = float(qty_str)

        if qty_f * mark < 5.0:
            raise ValueError(
                f"Notional ${qty_f * mark:.2f} below $5 minimum. "
                f"Increase margin or leverage. (qty={qty_str} @ ${mark:,.2f})"
            )

        print(
            f"[FuturesClient] OPEN LONG {sym}"
            f"  margin=${margin_usdt:.2f}  lev={lev}×"
            f"  qty={qty_str}  mark=${mark:,.2f}"
            f"  notional=${qty_f*mark:,.2f}"
        )

        return self._client.futures_create_order(
            symbol=sym,
            side="BUY",
            type="MARKET",
            quantity=qty_str,
            positionSide="BOTH",
        )

    def add_long(self, coin: str, margin_usdt: float, leverage: int) -> dict:
        """
        Add to an existing LONG position (DCA into long).
        Same mechanics as open_long — adds on top of existing position.
        """
        return self.open_long(coin, margin_usdt, leverage)

    def close_long(self, coin: str) -> dict:
        """
        Close the entire LONG position for coin (SELL to exit).
        """
        sym = symbol_for(coin)
        pos = self.get_position(coin)
        if not pos:
            raise ValueError(f"No open position for {coin} to close.")

        qty_f    = pos["position_amt"]
        decimals = _get_futures_step_decimals(self._client, sym)
        qty_str  = _floor_qty(qty_f, decimals)

        print(f"[FuturesClient] CLOSE LONG {sym}  qty={qty_str}")

        return self._client.futures_create_order(
            symbol=sym,
            side="SELL",
            type="MARKET",
            quantity=qty_str,
            positionSide="BOTH",
            reduceOnly=True,
        )

    def close_long_partial(self, coin: str, pct: float) -> dict:
        """
        Close a percentage of the LONG position.
        pct: 0.0–1.0 (e.g. 0.5 = close 50%)
        """
        sym = symbol_for(coin)
        pos = self.get_position(coin)
        if not pos:
            raise ValueError(f"No open position for {coin} to partially close.")

        qty_f    = pos["position_amt"] * max(0.01, min(1.0, pct))
        decimals = _get_futures_step_decimals(self._client, sym)
        qty_str  = _floor_qty(qty_f, decimals)

        if float(qty_str) <= 0:
            raise ValueError(f"Partial close qty too small after rounding: {qty_f:.8f}")

        print(f"[FuturesClient] CLOSE LONG PARTIAL {sym}  qty={qty_str}  ({pct*100:.0f}%)")

        return self._client.futures_create_order(
            symbol=sym,
            side="SELL",
            type="MARKET",
            quantity=qty_str,
            positionSide="BOTH",
            reduceOnly=True,
        )

    def place_limit_open_long(self, coin: str, usdt: float, price: float) -> dict:
        """Place a GTC limit BUY order to open a long at a specific price."""
        sym      = symbol_for(coin)
        decimals = _get_futures_step_decimals(self._client, sym)
        qty      = usdt / price
        qty_str  = _floor_qty(qty, decimals)
        return self._client.futures_create_order(
            symbol=sym,
            side="BUY",
            type="LIMIT",
            quantity=qty_str,
            price=f"{price:.2f}",
            timeInForce="GTC",
            positionSide="BOTH",
        )

    def place_limit_close_long(self, coin: str, qty: float, price: float) -> dict:
        """Place a GTC limit SELL order to close a long (take profit) at a specific price."""
        sym      = symbol_for(coin)
        decimals = _get_futures_step_decimals(self._client, sym)
        qty_str  = _floor_qty(qty, decimals)
        return self._client.futures_create_order(
            symbol=sym,
            side="SELL",
            type="LIMIT",
            quantity=qty_str,
            price=f"{price:.2f}",
            timeInForce="GTC",
            positionSide="BOTH",
            reduceOnly=True,
        )

    def cancel_order(self, coin: str, order_id: int) -> bool:
        """Cancel a futures order. Returns True if cancelled or already gone."""
        sym = symbol_for(coin)
        try:
            self._client.futures_cancel_order(symbol=sym, orderId=order_id)
            return True
        except BinanceAPIException as exc:
            if exc.code in (-2011, -1102):  # Unknown order or already filled/cancelled
                return True
            print(f"[FuturesClient] cancel_order error {coin} #{order_id}: {exc}")
            return False
        except Exception as exc:
            print(f"[FuturesClient] cancel_order unexpected error: {exc}")
            return False

    def get_order_status(self, coin: str, order_id: int) -> Optional[str]:
        """Returns order status: 'FILLED', 'CANCELED', 'NEW', etc."""
        sym = symbol_for(coin)
        try:
            order = self._client.futures_get_order(symbol=sym, orderId=order_id)
            return order.get("status")
        except Exception:
            return None

    def get_all_open_orders(self, coin: str = None) -> List[dict]:
        """Fetch all open futures orders, optionally filtered by coin."""
        try:
            if coin:
                return self._client.futures_get_open_orders(symbol=symbol_for(coin))
            return self._client.futures_get_open_orders()
        except Exception:
            return []

    def get_recent_fills(self, coin: str, limit: int = 20) -> List[dict]:
        """Recent filled trades for a futures symbol."""
        sym = symbol_for(coin)
        try:
            trades = self._client.futures_account_trades(symbol=sym, limit=limit)
            result = []
            for t in trades:
                side = "BUY" if t.get("buyer") else "SELL"
                result.append({
                    "side":  side,
                    "price": float(t.get("price", 0)),
                    "qty":   float(t.get("qty", 0)),
                    "ts":    int(t.get("time", 0)),
                })
            return result
        except Exception:
            return []

    def ping(self) -> bool:
        """Test connectivity."""
        try:
            self._client.futures_ping()
            return True
        except Exception:
            return False


# ---------------------------------------------------------------------------
# Interval map (shared with spot)
# ---------------------------------------------------------------------------
_INTERVAL_MAP = {
    "1m":"1m","3m":"3m","5m":"5m","15m":"15m","30m":"30m",
    "1h":"1h","2h":"2h","4h":"4h","6h":"6h","8h":"8h",
    "12h":"12h","1d":"1d","3d":"3d","1w":"1w","1M":"1M",
    "hour":"1h","day":"1d","week":"1w","month":"1M",
}

def to_binance_interval(span: str) -> str:
    if span in _INTERVAL_MAP:
        return _INTERVAL_MAP[span]
    return _INTERVAL_MAP.get(span.lower(), span)
