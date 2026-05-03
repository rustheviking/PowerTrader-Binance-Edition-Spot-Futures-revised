"""
pt_futures.py — PowerTrader Binance Edition
Futures entry point — delegates to pt_futures_engine.py

The full 8-step institutional pipeline lives in pt_futures_engine.py:
  MarketScanner → SMCEngine → ScoringAI → PortfolioSelector →
  RotationManager → RiskEngine → ExecutionSystem → LearningSystem

Both LONG and SHORT are handled by a single unified engine.
State files: hub_data/futures_positions.json  (replaces futures_state.json)
             hub_data/futures_portfolio.json
             hub_data/futures_history.jsonl
"""

from __future__ import annotations
import os, sys
from pathlib import Path

_ROOT = Path(__file__).parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from pt_futures_engine import run   # noqa — the unified 8-step pipeline


if __name__ == "__main__":
    from core.constants import BASE_DIR

    _slot    = os.environ.get("PT_CRED_SLOT", None)
    _testnet = os.environ.get("PT_TESTNET", "0") == "1"
    _api_key    = os.environ.get("PT_BINANCE_API_KEY",    "")
    _api_secret = os.environ.get("PT_BINANCE_API_SECRET", "")

    if not _api_key or not _api_secret:
        from pt_credentials import load_credentials
        for _try in ([_slot] if _slot else []) + [
                "futures_demo","futures_live","spot_live","spot_demo",None]:
            try:
                _api_key, _api_secret = load_credentials(BASE_DIR, slot=_try)
                if _api_key and _api_secret:
                    if _try != _slot:
                        print(f"[Futures] Credentials from fallback slot [{_try}]")
                    break
            except RuntimeError:
                continue

    if not _api_key or not _api_secret:
        print("[Futures] ERROR: No credentials found.")
        raise SystemExit(1)

    from pt_binance_futures import BinanceFuturesClient
    _client = BinanceFuturesClient(_api_key, _api_secret, testnet=_testnet)
    del _api_key, _api_secret
    print(f"[Futures] slot={_slot}  testnet={_testnet}")
    run(_client)
