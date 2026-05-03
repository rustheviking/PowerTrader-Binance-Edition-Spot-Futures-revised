"""
core/settings.py — PowerTrader Binance Edition
Centralized settings management.

All modules call load_settings() / get_setting() instead of
re-implementing their own JSON parsing. Thread-safe reload on demand.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from core.constants import GUI_SETTINGS_PATH, DEFAULTS

_lock:     threading.Lock = threading.Lock()
_settings: dict = {}
_loaded:   bool = False


def load_settings(path: Path = GUI_SETTINGS_PATH) -> dict:
    """
    Load (or reload) gui_settings.json.
    Falls back to DEFAULTS for any missing key.
    Thread-safe.
    """
    global _settings, _loaded
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        raw = {}
        _write_defaults(path)
    except json.JSONDecodeError as exc:
        print(f"[Settings] Corrupt gui_settings.json: {exc} — using defaults.")
        raw = {}

    with _lock:
        _settings = {**DEFAULTS, **raw}
        _loaded = True
    return dict(_settings)


def save_settings(settings: dict, path: Path = GUI_SETTINGS_PATH) -> None:
    """Atomically write settings dict to gui_settings.json."""
    tmp = Path(str(path) + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(settings, f, indent=2)
    tmp.replace(path)
    with _lock:
        global _settings
        _settings = {**DEFAULTS, **settings}


def get_setting(key: str, default: Any = None) -> Any:
    """
    Get a single setting value.
    Auto-loads if not yet loaded.
    """
    global _loaded
    if not _loaded:
        load_settings()
    with _lock:
        return _settings.get(key, DEFAULTS.get(key, default))


def coin_list(settings: dict | None = None) -> list[str]:
    """Return normalized list of coin tickers from settings."""
    s = settings or load_settings()
    coins = s.get("coins", ["BTC"])
    if isinstance(coins, str):
        coins = [c.strip() for c in coins.split(",") if c.strip()]
    return [c.upper() for c in coins if c.strip()]


def neural_dir(coin: str, settings: dict | None = None) -> Path:
    """Return the directory where a coin's boundaries.json lives."""
    from core.constants import BASE_DIR
    s = settings or load_settings()
    base = Path(s.get("neural_folder", str(BASE_DIR)))
    if coin.upper() == "BTC":
        return base
    d = base / coin.upper()
    d.mkdir(parents=True, exist_ok=True)
    return d


def _write_defaults(path: Path) -> None:
    """Write DEFAULTS to a fresh gui_settings.json."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(DEFAULTS, f, indent=2)
    print(f"[Settings] Created default settings at {path}")
    print("[Settings] Edit it to configure your coins and keys.")
