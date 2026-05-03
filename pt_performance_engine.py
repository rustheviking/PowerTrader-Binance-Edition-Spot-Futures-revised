"""
pt_performance_engine.py — PowerTrader Elite v2
═══════════════════════════════════════════════════════════════
Performance Engine: Self-Learning & Adaptive Weights

This is what separates the system from a static bot.
It tracks EVERY trade by setup type and automatically adjusts
signal weights based on real performance data.

How it works:
  1. Every trade is tagged with its SMC setup (choch+sweep+fvg etc.)
  2. Win/loss rates tracked per setup combination
  3. Signal weights updated: winning setups weighted higher
  4. Losing setups reduced automatically
  5. Setup with <30% winrate gets disabled after min_trades
  6. Performance reports generated in hub_data/

Adaptive weight update formula:
  new_weight = base_weight × (0.5 + winrate)
  (50% winrate = no change, 80% winrate = 1.3× weight)
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Dict, List

PERF_PATH  = Path(__file__).parent / "hub_data" / "performance.json"
WEIGHTS_PATH = Path(__file__).parent / "hub_data" / "smc_weights.json"

MIN_TRADES_TO_ADAPT = 5      # need at least 5 trades before adapting weights
MIN_WINRATE_ACTIVE  = 0.30   # disable setup if winrate < 30% after min_trades
MAX_WEIGHT          = 3.0    # cap individual weights
MIN_WEIGHT          = 0.1    # floor for weights (never fully disabled by data)

# Base weights (starting point — adapts over time)
BASE_WEIGHTS = {
    "choch":   2.0,
    "sweep":   2.0,
    "fvg":     1.5,
    "ob":      1.5,
    "trend":   2.0,
    "fib618":  1.5,
    "fib786":  1.0,
    "volume":  1.0,
    "macd":    0.8,
}


# ---------------------------------------------------------------------------
# I/O helpers
# ---------------------------------------------------------------------------

def _load_perf() -> dict:
    try:
        if PERF_PATH.exists():
            with open(PERF_PATH) as f:
                return json.load(f)
    except Exception:
        pass
    return {"setups": {}, "total_trades": 0, "last_updated": ""}


def _save_perf(data: dict) -> None:
    try:
        PERF_PATH.parent.mkdir(parents=True, exist_ok=True)
        data["last_updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(PERF_PATH, "w") as f:
            json.dump(data, f, indent=2)
    except Exception:
        pass


def load_weights() -> dict:
    """Load adaptive weights, falling back to base weights."""
    try:
        if WEIGHTS_PATH.exists():
            with open(WEIGHTS_PATH) as f:
                w = json.load(f)
            # Merge with base (new signals get base weight)
            merged = dict(BASE_WEIGHTS)
            merged.update(w)
            return merged
    except Exception:
        pass
    return dict(BASE_WEIGHTS)


def save_weights(weights: dict) -> None:
    try:
        WEIGHTS_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(WEIGHTS_PATH, "w") as f:
            json.dump(weights, f, indent=2)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Score computation (used by thinker instead of hardcoded scores)
# ---------------------------------------------------------------------------

def compute_score(signals: dict) -> tuple:
    """
    Compute weighted SMC confluence score using adaptive weights.

    Args:
        signals: dict of signal_name → bool/float
            e.g. {"choch": True, "sweep": True, "fvg": False,
                  "ob": True, "trend": True, "fib618": False}

    Returns:
        (score: float, max_score: float, breakdown: dict)
    """
    weights    = load_weights()
    score      = 0.0
    max_score  = sum(weights.values())
    breakdown  = {}

    for signal, active in signals.items():
        w = weights.get(signal, 1.0)
        if isinstance(active, bool):
            contribution = w if active else 0.0
        else:
            # Float signal (0–1): scale by weight
            contribution = w * float(active)

        breakdown[signal] = round(contribution, 3)
        score += contribution

    normalized = score / max_score if max_score > 0 else 0.0

    return round(score, 3), round(max_score, 3), round(normalized, 3), breakdown


# ---------------------------------------------------------------------------
# Trade recording and weight adaptation
# ---------------------------------------------------------------------------

def record_outcome(
    setup_tags:  list,   # active signals: ["choch", "sweep", "fvg"]
    won:         bool,
    smc_score:   float,
    coin:        str = "?",
) -> None:
    """
    Record trade outcome and update adaptive weights.

    Called by pt_trader after every trade closes.
    """
    perf = _load_perf()
    key  = "+".join(sorted(setup_tags)) if setup_tags else "unknown"

    setups = perf.setdefault("setups", {})
    s      = setups.setdefault(key, {
        "wins": 0, "losses": 0, "total": 0,
        "avg_score": smc_score, "last_seen": "",
    })

    s["wins" if won else "losses"] += 1
    s["total"]    += 1
    s["avg_score"] = (s["avg_score"] * (s["total"] - 1) + smc_score) / s["total"]
    s["last_seen"] = time.strftime("%Y-%m-%d")
    # Track avg win/loss size (exponential moving average, 20-trade window)
    if won:
        prev = s.get("avg_win_usdt", 0.0)
        s["avg_win_usdt"] = prev * 0.85 + smc_score * 0.15   # proxy until real PnL wired
    else:
        prev = s.get("avg_loss_usdt", 0.0)
        s["avg_loss_usdt"] = prev * 0.85 + smc_score * 0.15

    perf["total_trades"] = perf.get("total_trades", 0) + 1
    _save_perf(perf)

    # ── Adapt weights ────────────────────────────────────────────────
    _adapt_weights(perf, coin)

    winrate = s["wins"] / s["total"]
    print(
        f"[Perf/{coin}] setup={key}"
        f"  {'WIN' if won else 'LOSS'}"
        f"  winrate={winrate*100:.0f}%({s['wins']}/{s['total']})"
        f"  score={smc_score:.1f}"
    )


def _adapt_weights(perf: dict, coin: str = "?") -> None:
    """Update signal weights based on historical performance."""
    weights = load_weights()
    setups  = perf.get("setups", {})
    changed = False

    for signal in BASE_WEIGHTS:
        # Gather all setups that contained this signal
        relevant = {k: v for k, v in setups.items() if signal in k.split("+")}
        if not relevant:
            continue

        total_wins   = sum(v["wins"]   for v in relevant.values())
        total_trades = sum(v["total"]  for v in relevant.values())

        if total_trades < MIN_TRADES_TO_ADAPT:
            continue   # not enough data yet

        winrate = total_wins / total_trades

        # Disable weak setups
        if winrate < MIN_WINRATE_ACTIVE:
            new_w = max(MIN_WEIGHT, BASE_WEIGHTS[signal] * 0.3)
            if abs(new_w - weights.get(signal, 0)) > 0.05:
                print(f"[Perf] {signal}: weight REDUCED "
                      f"{weights.get(signal, 0):.2f}→{new_w:.2f} "
                      f"(winrate={winrate*100:.0f}%<{MIN_WINRATE_ACTIVE*100:.0f}%)")
                weights[signal] = new_w
                changed = True
        else:
            # Scale weight by winrate
            target_w = min(MAX_WEIGHT, BASE_WEIGHTS[signal] * (0.5 + winrate))
            # Smooth update (move 20% toward target each time)
            current  = weights.get(signal, BASE_WEIGHTS[signal])
            new_w    = current + (target_w - current) * 0.20
            new_w    = round(max(MIN_WEIGHT, min(MAX_WEIGHT, new_w)), 3)
            if abs(new_w - current) > 0.01:
                weights[signal] = new_w
                changed = True

    # ── Decay for inactive signals (prevents stale bias) ──────────────
    for signal in list(weights.keys()):
        relevant = {k: v for k, v in setups.items() if signal in k.split("+")}
        if not relevant:
            continue
        # Find last_seen date for this signal
        last_dates = [v.get("last_seen", "") for v in relevant.values() if v.get("last_seen")]
        if not last_dates:
            continue
        last_active = max(last_dates)
        try:
            import datetime
            last_dt  = datetime.datetime.strptime(last_active, "%Y-%m-%d")
            days_ago = (datetime.datetime.now() - last_dt).days
            if days_ago > 30:
                # Signal not used for 30+ days → gentle decay
                decay = max(MIN_WEIGHT, weights[signal] * 0.95)
                if abs(decay - weights[signal]) > 0.01:
                    weights[signal] = round(decay, 3)
                    changed = True
                    print(f"[Perf] {signal}: decayed (inactive {days_ago}d) → {decay:.2f}")
        except Exception:
            pass

    if changed:
        save_weights(weights)
        print(f"[Perf] Weights updated: "
              + "  ".join(f"{k}={v:.2f}" for k, v in weights.items()))


# ---------------------------------------------------------------------------
# Performance report
# ---------------------------------------------------------------------------

def get_report() -> dict:
    """Return a full performance report for GUI display."""
    perf    = _load_perf()
    weights = load_weights()
    setups  = perf.get("setups", {})

    report = {
        "total_trades":    perf.get("total_trades", 0),
        "last_updated":    perf.get("last_updated", "never"),
        "weights":         weights,
        "setups":          [],
    }

    for key, data in sorted(
            setups.items(),
            key=lambda x: x[1].get("total", 0),
            reverse=True):
        total = data.get("total", 0)
        wins  = data.get("wins", 0)
        wr    = wins / total if total > 0 else 0
        avg_win  = data.get("avg_win_usdt",  0.0)
        avg_loss = data.get("avg_loss_usdt", 0.0)
        # Expectancy = (WR × avg_win) − (LR × avg_loss)
        # Positive = system is profitable on this setup
        loss_rate   = 1 - wr
        expectancy  = (wr * avg_win) - (loss_rate * abs(avg_loss)) if total >= MIN_TRADES_TO_ADAPT else None

        report["setups"].append({
            "setup":      key,
            "total":      total,
            "wins":       wins,
            "losses":     data.get("losses", 0),
            "winrate":    round(wr, 3),
            "avg_score":  round(data.get("avg_score", 0), 1),
            "avg_win":    round(avg_win, 4),
            "avg_loss":   round(avg_loss, 4),
            "expectancy": round(expectancy, 4) if expectancy is not None else None,
            "status":     "ACTIVE" if wr >= MIN_WINRATE_ACTIVE or total < MIN_TRADES_TO_ADAPT
                          else "WEAK",
        })

    return report


def print_report() -> None:
    """Print a formatted performance report to console."""
    r = get_report()
    print(f"\n{'='*60}")
    print(f"  POWERTRADER PERFORMANCE REPORT")
    print(f"  Total trades: {r['total_trades']}  |  Updated: {r['last_updated']}")
    print(f"{'='*60}")
    print(f"\n  ADAPTIVE WEIGHTS:")
    for k, v in r["weights"].items():
        bar = "█" * int(v * 5) + "░" * max(0, 15 - int(v * 5))
        print(f"    {k:<12} {bar} {v:.2f}")

    print(f"\n  SETUP PERFORMANCE:")
    for s in r["setups"]:
        wr_bar  = "█" * int(s["winrate"] * 10) + "░" * (10 - int(s["winrate"] * 10))
        status  = "✓" if s["status"] == "ACTIVE" else "✗"
        exp_str = f"  E={s['expectancy']:+.4f}" if s.get("expectancy") is not None else ""
        exp_col = "+" if s.get("expectancy", 0) > 0 else "-"
        print(f"    {status} {s['setup']:<28} "
              f"WR={s['winrate']*100:.0f}%[{wr_bar}] "
              f"({s['wins']}/{s['total']})"
              f"{exp_str} "
              f"score={s['avg_score']:.1f}")
    print(f"{'='*60}\n")
