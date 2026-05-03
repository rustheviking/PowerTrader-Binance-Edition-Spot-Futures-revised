"""
pt_telegram.py — PowerTrader Binance Edition
Telegram bot notification layer.

Changes vs original:
  • Rate-limit guard: max 1 message per second (Telegram enforces 30/sec global)
  • Retry on transient 429 / connection errors (up to 3 attempts)
  • All notify_* functions call send() — no duplicated HTML building
  • Lazy config load — no crash if token not yet set
"""

from __future__ import annotations

import time
import threading
from typing import Optional

_last_send: float = 0.0
_lock = threading.Lock()
_MIN_INTERVAL = 1.1   # seconds between messages


def _get_config() -> tuple[str, str]:
    """Load token and chat_id from settings (lazy, never crashes)."""
    try:
        from core.settings import load_settings
        s = load_settings()
        return str(s.get("telegram_token", "")), str(s.get("telegram_chat_id", ""))
    except Exception:
        return "", ""


def send(message: str) -> bool:
    """
    Send an HTML-formatted message to the configured Telegram chat.
    Returns True on success, False on failure.
    Thread-safe with rate limiting.
    """
    token, chat_id = _get_config()
    if not token or not chat_id:
        return False

    global _last_send
    with _lock:
        now  = time.time()
        wait = _MIN_INTERVAL - (now - _last_send)
        if wait > 0:
            time.sleep(wait)
        _last_send = time.time()

    url = f"https://api.telegram.org/bot{token}/sendMessage"

    for attempt in range(3):
        try:
            import urllib.request
            import urllib.parse
            data = urllib.parse.urlencode({
                "chat_id":    chat_id,
                "text":       message,
                "parse_mode": "HTML",
            }).encode()
            req = urllib.request.Request(url, data=data, method="POST")
            req.add_header("Content-Type", "application/x-www-form-urlencoded")
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status == 200
        except Exception as exc:
            if attempt < 2:
                time.sleep(2 ** attempt)
            else:
                print(f"[Telegram] Send failed after 3 attempts: {exc}")
    return False


def test_connection() -> bool:
    """Send a test message. Returns True if successful."""
    return send(
        "✅ <b>PowerTrader connected!</b>\n"
        "Telegram notifications are working correctly."
    )


# ---------------------------------------------------------------------------
# Typed notification helpers
# ---------------------------------------------------------------------------

def notify_bot_started(coins: list[str]) -> None:
    send(
        f"🟢 <b>PowerTrader STARTED</b>\n"
        f"Monitoring: {', '.join(coins)}\n"
        f"Time: {time.strftime('%Y-%m-%d %H:%M:%S')}"
    )


def notify_bot_stopped() -> None:
    send(
        f"🔴 <b>PowerTrader STOPPED</b>\n"
        f"Time: {time.strftime('%Y-%m-%d %H:%M:%S')}"
    )


def notify_entry(
    coin: str, price: float, usdt: float,
    long_lvl: int, rsi: float, balance: float,
) -> None:
    send(
        f"🟢 <b>BUY {coin}</b>  — Entry\n"
        f"Price:   <code>${price:,.4f}</code>\n"
        f"Spent:   <code>${usdt:,.2f} USDT</code>\n"
        f"Signal:  L{long_lvl}  RSI {rsi:.1f}\n"
        f"Balance: <code>${balance:,.2f} USDT</code>"
    )


def notify_dca(
    coin: str, dca_num: int, price: float, usdt: float,
    avg_cost: float, pct: float, balance: float, total_deployed: float,
) -> None:
    depth_emoji  = "🟡" if dca_num <= 3 else "🔴"
    deep_warning = "\n⚠️ <b>DEEP DCA — large position building</b>" if dca_num >= 4 else ""
    send(
        f"{depth_emoji} <b>DCA #{dca_num} {coin}</b>\n"
        f"Price:    <code>${price:,.4f}</code>  ({pct:+.2f}%)\n"
        f"Bought:   <code>${usdt:,.2f} USDT</code>\n"
        f"Avg cost: <code>${avg_cost:,.4f}</code>\n"
        f"Deployed: <code>${total_deployed:,.2f} USDT</code>\n"
        f"Balance:  <code>${balance:,.2f} USDT</code>"
        f"{deep_warning}"
    )


def notify_sell(
    coin: str, price: float, avg_cost: float,
    pct: float, profit_usdt: float, dca_count: int,
) -> None:
    emoji = "💰" if pct >= 0 else "📉"
    send(
        f"{emoji} <b>SELL {coin}</b>\n"
        f"Price:    <code>${price:,.4f}</code>\n"
        f"Avg cost: <code>${avg_cost:,.4f}</code>\n"
        f"P&L:      <code>{pct:+.2f}%</code>  (${profit_usdt:+.2f})\n"
        f"DCA used: {dca_count} level(s)"
    )


def notify_limit_sell_set(coin: str, tp_price: float, margin_pct: float,
                           avg_cost: float, order_id: int) -> None:
    send(
        f"📌 <b>Limit Sell SET {coin}</b>\n"
        f"Price:    <code>${tp_price:,.4f}</code>  (+{margin_pct:.1f}%)\n"
        f"Avg cost: <code>${avg_cost:,.4f}</code>\n"
        f"Order ID: {order_id}\n"
        f"<i>Executes even if bot is offline</i>"
    )


def notify_reserve_warning(balance: float, total: float, pct: float) -> None:
    send(
        f"⚠️ <b>USDT Reserve Warning</b>\n"
        f"Available: <code>${balance:,.2f}</code> ({pct:.1f}% of total)\n"
        f"Reserve floor is 40%. New entries paused.\n"
        f"Total balance: <code>${total:,.2f}</code>"
    )


def notify_max_positions(count: int, limit: int) -> None:
    send(
        f"ℹ️ Max concurrent positions reached ({count}/{limit})\n"
        f"New entries paused until a position closes."
    )


def notify_daily_summary(stats: dict) -> None:
    lines = ["📊 <b>Daily P&L Summary</b>"]
    total_pnl = 0.0
    for coin, s in stats.items():
        pnl = s.get("daily_pnl", 0.0)
        total_pnl += pnl
        lines.append(f"  {coin}: {pnl:+.2f}%")
    lines.append(f"\nTotal: <code>{total_pnl:+.2f}%</code>")
    lines.append(f"Time: {time.strftime('%Y-%m-%d %H:%M')}")
    send("\n".join(lines))


# ---------------------------------------------------------------------------
# Futures-specific notifications (merged from pt_futures.py helpers)
# ---------------------------------------------------------------------------

def notify_short_entry(coin: str, price: float, usdt: float,
                        short_lvl: int, rsi: float, balance: float,
                        leverage: int) -> None:
    send(
        f"📉 <b>SHORT {coin}</b>  — Entry\n"
        f"Price:     <code>${price:,.4f}</code>\n"
        f"Margin:    <code>${usdt:,.2f} USDT</code>\n"
        f"Leverage:  {leverage}×\n"
        f"Signal:    S{short_lvl}  RSI {rsi:.1f}\n"
        f"Balance:   <code>${balance:,.2f} USDT</code>"
    )


def notify_short_dca(coin: str, dca_num: int, price: float, usdt: float,
                      avg_entry: float, pct: float, balance: float,
                      deployed: float, leverage: int) -> None:
    emoji = "🟡" if dca_num <= 3 else "🔴"
    warn  = "\n⚠️ <b>DEEP SHORT DCA — large position building</b>" if dca_num >= 4 else ""
    send(
        f"{emoji} <b>SHORT DCA #{dca_num} {coin}</b>\n"
        f"Price:      <code>${price:,.4f}</code>  ({pct:+.2f}%)\n"
        f"Added:      <code>${usdt:,.2f} USDT</code> ({leverage}×)\n"
        f"Avg entry:  <code>${avg_entry:,.4f}</code>\n"
        f"Deployed:   <code>${deployed:,.2f} USDT</code>\n"
        f"Balance:    <code>${balance:,.2f} USDT</code>"
        f"{warn}"
    )


def notify_short_cover(coin: str, price: float, avg_entry: float,
                        pct: float, profit_usdt: float, dca_count: int) -> None:
    emoji = "💰" if pct >= 0 else "📉"
    send(
        f"{emoji} <b>COVER SHORT {coin}</b>\n"
        f"Price:      <code>${price:,.4f}</code>\n"
        f"Avg entry:  <code>${avg_entry:,.4f}</code>\n"
        f"P&L:        <code>{pct:+.2f}%</code>  (${profit_usdt:+.2f})\n"
        f"DCA levels: {dca_count}"
    )


def notify_funding_warning(coin: str, rate: float) -> None:
    send(
        f"⚠️ <b>Funding Rate Warning — {coin}</b>\n"
        f"Rate: <code>{rate*100:.4f}%</code> per 8h\n"
        f"Shorts are paying longs. Entry skipped."
    )


def notify_liquidation_warning(coin: str, liq_dist: float, liq_price: float) -> None:
    send(
        f"🚨 <b>LIQUIDATION WARNING — {coin}</b>\n"
        f"Distance:   <code>{liq_dist:.1f}%</code>\n"
        f"Liq Price:  <code>${liq_price:,.4f}</code>\n"
        f"DCA paused for safety."
    )
