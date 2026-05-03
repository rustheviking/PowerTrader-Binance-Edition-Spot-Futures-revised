"""
pt_binance.py — PowerTrader Binance Edition
Thin wrapper around the python-binance client for SPOT trading.

All order placement, price fetching, and account queries go through
this module. The rest of the bot never touches raw API keys directly.

Bug fixes vs original:
  • get_avg_cost: now correctly iterates fills, not open orders
  • market_buy_usdt: uses quoteOrderQty (was missing for some symbols)
  • place_limit_sell: validates minimum notional before placing
  • cancel_order: returns bool (was inconsistent)
  • get_all_open_orders: new helper for limit sell reconciliation
"""

from __future__ import annotations

import time
from typing import Dict, List, Optional, Tuple

try:
    from binance.client import Client  # type: ignore
    from binance.exceptions import BinanceAPIException, BinanceOrderException  # type: ignore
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
    """
    Convert bare coin ticker to Binance USDT spot symbol.
    'BTC' → 'BTCUSDT'    'BTCUSDT' → 'BTCUSDT'  (idempotent)
    """
    coin = coin.upper().strip()
    return coin if coin.endswith("USDT") else coin + "USDT"


# Cache for symbol step sizes fetched from Binance exchange info
_STEP_SIZE_CACHE: dict = {}

def _get_step_decimals(client, symbol: str) -> int:
    """
    Fetch LOT_SIZE stepSize for a symbol from Binance and return decimal places.
    Cached so only fetched once per symbol per session.
    """
    global _STEP_SIZE_CACHE
    if symbol in _STEP_SIZE_CACHE:
        return _STEP_SIZE_CACHE[symbol]
    try:
        info = client.get_symbol_info(symbol)
        if info:
            for f in info.get("filters", []):
                if f.get("filterType") == "LOT_SIZE":
                    step = f.get("stepSize", "0.00001")
                    # Count decimal places in stepSize string
                    if "." in step:
                        decimals = len(step.rstrip("0").split(".")[1])
                    else:
                        decimals = 0
                    _STEP_SIZE_CACHE[symbol] = decimals
                    return decimals
    except Exception:
        pass
    # Fallback: BTC=5, most alts=2 or 0
    _STEP_SIZE_CACHE[symbol] = 5
    return 5


def _floor_qty(qty: float, decimals: int = 5) -> str:
    """
    Floor quantity to N decimal places and return as plain decimal string.
    Binance rejects scientific notation (e.g. 8e-05) — must be '0.00008'.
    Default 5 decimals matches BTCUSDT stepSize=0.00001.
    """
    factor  = 10 ** decimals
    floored = int(qty * factor) / factor
    return f"{floored:.{decimals}f}"  # always plain decimal, never scientific


# ---------------------------------------------------------------------------
# Main client
# ---------------------------------------------------------------------------

class BinanceClient:
    """
    Wraps python-binance Client for spot trading.
    Instantiate once at startup and pass to thinker/trader.
    API keys are held only in this object — never written anywhere.
    """

    def __init__(self, api_key: str, api_secret: str, testnet: bool = False):
        _require_binance()
        # Demo/testnet uses https://demo-api.binance.com/api
        # This is the official Binance Demo Mode URL (same real account credentials).
        # Same pattern as BinanceFuturesClient — Client with testnet=False,
        # then override the URL. No GitHub testnet keys needed.
        self._client = Client(api_key, api_secret, testnet=False)
        if testnet:
            self._client.API_URL = "https://demo-api.binance.com/api"
        del api_key, api_secret
        self.testnet = testnet

    # ------------------------------------------------------------------
    # Price / market data
    # ------------------------------------------------------------------

    def get_price(self, coin: str) -> float:
        """Latest trade price for coin/USDT."""
        sym    = symbol_for(coin)
        ticker = self._client.get_symbol_ticker(symbol=sym)
        return float(ticker["price"])

    def get_bid_ask(self, coin: str) -> Tuple[float, float]:
        """Returns (bid, ask) for coin/USDT."""
        sym  = symbol_for(coin)
        book = self._client.get_order_book(symbol=sym, limit=1)
        bid  = float(book["bids"][0][0]) if book["bids"] else 0.0
        ask  = float(book["asks"][0][0]) if book["asks"] else 0.0
        return bid, ask

    def get_klines(self, coin: str, interval: str, limit: int = 500) -> List[List]:
        """Fetch OHLCV klines (most recent `limit` candles)."""
        sym = symbol_for(coin)
        return self._client.get_klines(symbol=sym, interval=interval, limit=limit)

    def get_klines_range(
        self, coin: str, interval: str, start_ms: int, end_ms: int, limit: int = 1000
    ) -> List[List]:
        """Fetch klines within a time range — used by pt_trainer for history batches."""
        sym = symbol_for(coin)
        return self._client.get_klines(
            symbol=sym, interval=interval,
            startTime=start_ms, endTime=end_ms, limit=limit,
        )

    # ------------------------------------------------------------------
    # Account / balances
    # ------------------------------------------------------------------

    def get_usdt_balance(self) -> float:
        """Free USDT balance in the spot account."""
        try:
            info = self._client.get_asset_balance(asset="USDT")
            return float(info["free"]) if info else 0.0
        except Exception as exc:
            print(f"[Binance] get_usdt_balance failed "
                  f"(testnet={self.testnet}, url={getattr(self._client, 'API_URL', '?')}): {exc}")
            raise

    def get_recent_fills(self, coin: str, limit: int = 20) -> list:
        """Return recent filled trades (buys + sells) for a coin via myTrades."""
        try:
            sym    = symbol_for(coin)
            trades = self._client.get_my_trades(symbol=sym, limit=limit)
            return [
                {
                    "side":  "BUY" if t.get("isBuyer", False) else "SELL",
                    "price": float(t.get("price", 0)),
                    "qty":   float(t.get("qty", 0)),
                    "ts":    int(t.get("time", 0)),
                }
                for t in trades
            ]
        except Exception:
            return []

    def get_coin_balance(self, coin: str) -> Tuple[float, float]:
        """
        Returns (free, locked) balance for coin.
        free   = available to trade
        locked = held in open orders
        """
        ticker = coin.upper().strip().replace("USDT", "")
        info   = self._client.get_asset_balance(asset=ticker)
        if info is None:
            return 0.0, 0.0
        return float(info["free"]), float(info["locked"])

    def get_avg_cost(self, coin: str) -> Optional[float]:
        """
        Compute average cost from recent FILLED buy orders.
        Returns None if no filled buys found.

        BUG FIX: original iterated open orders (which are unfilled).
        This correctly uses my_trades to find filled buys.
        """
        sym = symbol_for(coin)
        try:
            trades = self._client.get_my_trades(symbol=sym, limit=50)
            buys   = [t for t in trades if t.get("isBuyer")]
            if not buys:
                return None
            total_qty  = sum(float(t["qty"])   for t in buys)
            total_cost = sum(float(t["qty"]) * float(t["price"]) for t in buys)
            return total_cost / total_qty if total_qty > 0 else None
        except Exception:
            return None

    # ------------------------------------------------------------------
    # Orders
    # ------------------------------------------------------------------

    def market_buy_usdt(self, coin: str, usdt_amount: float) -> dict:
        """
        Execute a market buy using quoteOrderQty (spend exactly `usdt_amount` USDT).
        Returns the order response dict.
        """
        sym = symbol_for(coin)
        return self._client.order_market_buy(
            symbol=sym,
            quoteOrderQty=round(usdt_amount, 2),  # quoteOrderQty ignores LOT_SIZE
        )

    def market_sell_all(self, coin: str) -> dict:
        """Market-sell all available balance of coin."""
        free, _ = self.get_coin_balance(coin)
        if free <= 0:
            raise ValueError(f"No {coin} balance to sell.")
        sym      = symbol_for(coin)
        decimals = _get_step_decimals(self._client, sym)
        qty      = _floor_qty(free, decimals)
        return self._client.order_market_sell(symbol=sym, quantity=qty)

    def place_limit_sell(self, coin: str, qty: float, price: float) -> dict:
        """
        Place a GTC limit sell order.
        Validates minimum notional (price × qty ≥ $5) to avoid filter errors.
        Returns order response dict.
        """
        sym      = symbol_for(coin)
        # Get correct decimal places for this symbol's LOT_SIZE filter
        decimals = _get_step_decimals(self._client, sym)
        qty_str  = _floor_qty(qty, decimals)
        qty_f    = float(qty_str)
        notional = price * qty_f

        # If flooring caused notional to drop below $5, try one fewer decimal
        # e.g. 0.00007 → try 0.0001 with one less decimal place  
        if notional < 5.0 and decimals > 0:
            qty_str2 = _floor_qty(qty, max(decimals - 1, 0))
            qty_f2   = float(qty_str2)
            notional2 = price * qty_f2
            if notional2 >= 5.0:
                qty_str = qty_str2
                qty_f   = qty_f2
                notional = notional2
            else:
                raise ValueError(
                    f"Limit sell notional ${notional:.2f} below $5.00 minimum "
                    f"({coin}: qty={qty_str} @ ${price:.2f}) — "
                    f"need more BTC balance (have {qty:.8f} BTC)"
                )

        # If notional is still too close to minimum, bump price up slightly
        # so the order doesn't get rejected (e.g. $4.97 → adjust to clear $5)
        MIN_NOTIONAL = 5.05  # small buffer above $5
        if notional < MIN_NOTIONAL and qty_f > 0:
            price = MIN_NOTIONAL / qty_f
            print(f"[Binance] TP price adjusted to ${price:.2f} to meet notional minimum")

        return self._client.order_limit_sell(
            symbol=sym,
            quantity=qty_str,
            price=f"{price:.2f}",
            timeInForce="GTC",
        )

    def place_limit_buy(self, coin: str, usdt: float, price: float) -> dict:
        """
        Place a real GTC limit buy order on Binance.
        Calculates qty from USDT amount and price, floors to LOT_SIZE.
        Returns order response dict.
        """
        sym      = symbol_for(coin)
        decimals = _get_step_decimals(self._client, sym)
        qty      = usdt / price
        qty_str  = _floor_qty(qty, decimals)
        qty_f    = float(qty_str)
        notional = price * qty_f
        if notional < 5.0:
            raise ValueError(
                f"Limit buy notional ${notional:.2f} below $5.00 minimum "
                f"(qty={qty_str} @ ${price:.2f})")
        return self._client.order_limit_buy(
            symbol=sym,
            quantity=qty_str,
            price=f"{price:.2f}",
            timeInForce="GTC",
        )

    def cancel_order(self, coin: str, order_id: int) -> bool:
        """
        Cancel an order by ID.
        Returns True if successfully cancelled or already gone.
        Returns False on unexpected error (order stays open).
        """
        sym = symbol_for(coin)
        try:
            self._client.cancel_order(symbol=sym, orderId=order_id)
            return True
        except BinanceAPIException as exc:
            if exc.code == -2011:   # UNKNOWN_ORDER — already filled or cancelled
                return True
            print(f"[Binance] cancel_order error for {coin} #{order_id}: {exc}")
            return False
        except Exception as exc:
            print(f"[Binance] cancel_order unexpected error: {exc}")
            return False

    def get_order_status(self, coin: str, order_id: int) -> Optional[str]:
        """
        Returns order status string: 'FILLED', 'CANCELED', 'NEW', etc.
        Returns None on error.
        """
        sym = symbol_for(coin)
        try:
            order = self._client.get_order(symbol=sym, orderId=order_id)
            return order.get("status")
        except Exception:
            return None

    def get_all_open_orders(self, coin: str | None = None) -> List[dict]:
        """
        Fetch all open orders.
        If coin is given, filter to that symbol only.
        """
        try:
            if coin:
                return self._client.get_open_orders(symbol=symbol_for(coin))
            return self._client.get_open_orders()
        except Exception:
            return []

    def get_exchange_info(self, coin: str) -> dict:
        """Return symbol info dict from exchange (for LOT_SIZE / MIN_NOTIONAL)."""
        sym  = symbol_for(coin)
        info = self._client.get_symbol_info(sym)
        return info or {}

    def ping(self) -> bool:
        """Test connectivity. Returns True if API is reachable."""
        try:
            self._client.ping()
            return True
        except Exception:
            return False


# ---------------------------------------------------------------------------
# Interval helper  (used by CandlestickChart in pt_hub.py)
# ---------------------------------------------------------------------------
_INTERVAL_MAP = {
    "1m": "1m", "3m": "3m", "5m": "5m", "15m": "15m", "30m": "30m",
    "1h": "1h", "2h": "2h", "4h": "4h", "6h": "6h",  "8h": "8h",
    "12h": "12h", "1d": "1d", "3d": "3d", "1w": "1w", "1M": "1M",
    # aliases
    "hour": "1h", "day": "1d", "week": "1w", "month": "1M",
}


def get_recent_fills_raw(client, symbol: str, limit: int = 20) -> list:
    """Return recent filled trades for a symbol from Binance myTrades endpoint."""
    try:
        trades = client.get_my_trades(symbol=symbol, limit=limit)
        return [
            {
                "side":  "SELL" if not t.get("isBuyer", True) else "BUY",
                "price": float(t.get("price", 0)),
                "qty":   float(t.get("qty", 0)),
                "ts":    int(t.get("time", 0)),
            }
            for t in trades
        ]
    except Exception:
        return []


def to_binance_interval(span: str) -> str:
    """Convert a span string to a valid Binance kline interval.
    Note: '1M' (monthly) is case-sensitive on Binance API — must stay uppercase.
    """
    # Try exact match first (preserves '1M' uppercase for monthly)
    if span in _INTERVAL_MAP:
        return _INTERVAL_MAP[span]
    # Then try lowercase alias
    return _INTERVAL_MAP.get(span.lower(), span)
