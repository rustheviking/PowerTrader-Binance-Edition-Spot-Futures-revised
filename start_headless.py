#!/usr/bin/env python3
"""
start_headless.py — PowerTrader Binance Edition
Headless launcher for VPS / Linux environments.

Usage:
    python start_headless.py                      # uses mode from gui_settings.json
    python start_headless.py --setup              # first-time API key setup
    python start_headless.py --mode spot_live     # explicit mode
    python start_headless.py --mode futures_demo  # futures testnet
    python start_headless.py --mode spot_demo     # spot demo
"""
from __future__ import annotations
import argparse, json, os, signal, subprocess, sys, time
from pathlib import Path

BASE_DIR = Path(__file__).parent
HUB_DIR  = BASE_DIR / "hub_data"
LOG_DIR  = BASE_DIR / "logs"
HUB_DIR.mkdir(parents=True, exist_ok=True)
LOG_DIR.mkdir(parents=True, exist_ok=True)

MODES = {
    "spot_live":    {"script": "pt_trader.py",  "slot": "spot_live",    "testnet": False},
    "spot_demo":    {"script": "pt_trader.py",  "slot": "spot_demo",    "testnet": True},
    "futures_live": {"script": "pt_futures.py", "slot": "futures_live", "testnet": False},
    "futures_demo": {"script": "pt_futures.py", "slot": "futures_demo", "testnet": True},
}

def _c(t, code): return f"\033[{code}m{t}\033[0m"
cyan   = lambda t: _c(t, "96")
green  = lambda t: _c(t, "92")
yellow = lambda t: _c(t, "93")
red    = lambda t: _c(t, "91")
bold   = lambda t: _c(t, "1")

BANNER = f"""
{_c('╔══════════════════════════════════════════════╗','96')}
{_c('║','96')}  {_c('PowerTrader Binance Edition','1')}                  {_c('║','96')}
{_c('║','96')}  Headless VPS Mode                           {_c('║','96')}
{_c('╚══════════════════════════════════════════════╝','96')}
"""

def _tg(msg: str):
    try:
        import pt_telegram as tg; tg.send(msg)
    except Exception: pass

def run_setup():
    print(BANNER)
    print(yellow("  First-time setup — enter Binance API credentials."))
    print(yellow("  Press Enter to skip any slot.\n"))
    try:
        from pt_credentials import save_credentials, credentials_exist
    except ImportError as e:
        print(red(f"  Error: {e}")); sys.exit(1)
    import getpass
    for slot, cfg in MODES.items():
        label  = slot.upper().replace("_", " ")
        server = "testnet" if cfg["testnet"] else "live Binance"
        print(f"  {bold(label)}  ({server})")
        if credentials_exist(BASE_DIR, slot=slot):
            if input(f"    Keys exist — update? (y/N): ").strip().lower() != "y":
                print("    Skipped.\n"); continue
        ak = input("    API Key    : ").strip()
        if not ak: print("    Skipped.\n"); continue
        sk = getpass.getpass("    API Secret : ").strip()
        if not sk: print("    Skipped.\n"); continue
        try:
            backend = save_credentials(ak, sk, BASE_DIR, slot=slot)
            del ak, sk
            print(green(f"    ✓ {label} saved ({backend}).\n"))
        except Exception as exc:
            print(red(f"    Error: {exc}\n"))
    print(green("  Setup complete.\n"))

def load_settings(mode: str) -> dict:
    sp = BASE_DIR / "gui_settings.json"
    defaults = {
        "coins": ["BTC"], "neural_folder": str(BASE_DIR),
        "trade_start_level": 3, "start_allocation_pct": 0.10,
        "dca_levels": [-2.5,-5,-10,-20,-30,-40,-50],
        "max_dca_buys_per_24h": 2, "usdt_reserve_pct": 0.40,
        "max_coin_exposure_pct": 0.40, "max_concurrent_trades": 5,
        "telegram_token": "", "telegram_chat_id": "",
        "testnet": False, "futures_leverage": 1,
        "futures_dca_levels": [2.5,5,10,20,30,40,50],
    }
    if not sp.exists():
        print(yellow("  gui_settings.json not found — using defaults."))
        with open(sp, "w") as f: json.dump(defaults, f, indent=2)
        return defaults
    with open(sp) as f: raw = json.load(f)
    merged = {**defaults, **raw}
    profiles = raw.get("profiles", {})
    if mode in profiles:
        merged.update(profiles[mode])
        print(green(f"  ✓ Loaded [{mode}] profile"))
    coins = merged.get("coins", ["BTC"])
    if isinstance(coins, str):
        coins = [c.strip().upper() for c in coins.split(",") if c.strip()]
    merged["coins"] = coins
    print(green(f"  ✓ Monitoring: {', '.join(coins)}"))
    if merged.get("telegram_token"): print(green("  ✓ Telegram enabled"))
    else: print(yellow("  ⚠ Telegram not configured"))
    return merged

def check_credentials(mode: str) -> tuple:
    from pt_credentials import load_credentials, credentials_exist
    slot = MODES[mode]["slot"]
    if not credentials_exist(BASE_DIR, slot=slot):
        print(red(f"  No credentials for slot [{slot}]."))
        print(yellow("  Run: python start_headless.py --setup"))
        sys.exit(1)
    ak, sk = load_credentials(BASE_DIR, slot=slot)
    print(green(f"  ✓ Credentials loaded [{slot}]"))
    return ak, sk

def check_boundaries(settings: dict):
    coins  = settings.get("coins", ["BTC"])
    neural = Path(settings.get("neural_folder", str(BASE_DIR)))
    for coin in coins:
        bp = neural / "boundaries.json" if coin == "BTC" else neural / coin / "boundaries.json"
        if not bp.exists(): print(yellow(f"  ⚠ No boundaries.json for {coin}"))
        else: print(green(f"  ✓ Boundaries found for {coin}"))

def check_python():
    v = sys.version_info
    if v.major != 3 or v.minor < 9:
        print(red(f"  Python {v.major}.{v.minor} not supported. Need 3.9–3.11."))
        sys.exit(1)
    if v.minor > 11:
        print(yellow(f"  ⚠ Python {v.major}.{v.minor} — TensorFlow may have issues"))
    else:
        print(green(f"  ✓ Python {v.major}.{v.minor}"))

def check_scripts(mode: str):
    for s in ["pt_thinker.py", MODES[mode]["script"]]:
        if not (BASE_DIR / s).exists():
            print(red(f"  Missing: {s}")); sys.exit(1)
    print(green("  ✓ Bot scripts found"))

class ProcessManager:
    RESTART_DELAY = 10
    MAX_RESTARTS  = 20

    def __init__(self, mode, ak, sk, settings):
        self._mode = mode; self._ak = ak; self._sk = sk
        self._settings = settings
        self._procs: dict = {}; self._restarts: dict = {}
        self._running = True
        signal.signal(signal.SIGINT,  self._shutdown)
        signal.signal(signal.SIGTERM, self._shutdown)

    def _env(self):
        cfg = MODES[self._mode]
        e   = os.environ.copy()
        e.update({
            "POWERTRADER_BASE_DIR":  str(BASE_DIR),
            "POWERTRADER_HUB_DIR":   str(HUB_DIR),
            "PT_BINANCE_API_KEY":    self._ak,
            "PT_BINANCE_API_SECRET": self._sk,
            "PT_CRED_SLOT":          cfg["slot"],
            "PT_TESTNET":            "1" if cfg["testnet"] else "0",
            "PYTHONUNBUFFERED":      "1",
            "TF_CPP_MIN_LOG_LEVEL":  "3",
            "TF_ENABLE_ONEDNN_OPTS": "0",
        })
        return e

    def _shutdown(self, sig, frame):
        print(f"\n{yellow('  Shutdown signal — stopping...')}")
        _tg(f"🛑 PowerTrader [{self._mode}] stopped (signal {sig})")
        self._running = False
        self.stop_all(); sys.exit(0)

    def start(self, name: str, script: str):
        proc = subprocess.Popen(
            [sys.executable, str(BASE_DIR / script)],
            env=self._env(), stdout=sys.stdout, stderr=sys.stderr)
        self._procs[name] = proc
        self._restarts.setdefault(name, 0)
        print(green(f"  ✓ {name} started (PID {proc.pid})"))
        return proc

    def stop_all(self):
        for name, proc in self._procs.items():
            if proc and proc.poll() is None:
                print(yellow(f"  Stopping {name}...")); proc.terminate()
                try: proc.wait(timeout=8)
                except subprocess.TimeoutExpired: proc.kill()
        self._procs.clear()
        print(green("  All processes stopped."))

    def monitor(self):
        while self._running:
            time.sleep(5)
            for name, proc in list(self._procs.items()):
                if proc.poll() is not None:
                    rc = proc.returncode; n = self._restarts[name]
                    if n >= self.MAX_RESTARTS:
                        _tg(f"💀 [{self._mode}] {name} crashed {n}× — giving up!")
                        print(red(f"  {name} crashed {n} times — giving up."))
                        self._running = False; self.stop_all(); return
                    print(yellow(f"  {name} exited ({rc}) — restart {n+1}/{self.MAX_RESTARTS} in {self.RESTART_DELAY}s"))
                    _tg(f"⚠️ [{self._mode}] {name} crashed (exit {rc}) — restart {n+1}/{self.MAX_RESTARTS}")
                    time.sleep(self.RESTART_DELAY)
                    script = "pt_thinker.py" if name == "thinker" else MODES[self._mode]["script"]
                    self._procs[name] = self.start(name, script)
                    self._restarts[name] += 1

def main():
    parser = argparse.ArgumentParser(description="PowerTrader Headless Launcher")
    parser.add_argument("--setup",      action="store_true")
    parser.add_argument("--mode",       choices=list(MODES.keys()), default=None)
    parser.add_argument("--no-restart", action="store_true")
    args = parser.parse_args()

    print(BANNER)
    if args.setup: run_setup(); return

    mode = args.mode
    if not mode:
        sp = BASE_DIR / "gui_settings.json"
        if sp.exists():
            with open(sp) as f: s = json.load(f)
            mode = f"spot_{s.get('spot_mode','live')}"
        else: mode = "spot_live"
        print(yellow(f"  No --mode specified — using [{mode}]"))

    print(bold(f"  Mode: [{mode}]\n"))
    check_python()
    ak, sk   = check_credentials(mode)
    settings = load_settings(mode)
    check_boundaries(settings)
    check_scripts(mode)
    print()

    coins_str = ", ".join(settings.get("coins", ["BTC"]))
    _tg(f"🚀 PowerTrader [{mode}] started — {coins_str}")

    mgr = ProcessManager(mode, ak, sk, settings)
    del ak, sk
    mgr.start("thinker", "pt_thinker.py")
    time.sleep(3)
    mgr.start("engine",  MODES[mode]["script"])

    print(f"\n{green('  ✓ Bot is running.')}")
    print(f"  Mode:  {bold(mode)}  |  Coins: {coins_str}")
    print(f"  {cyan('Ctrl+C to stop.')}\n")

    if args.no_restart:
        for p in mgr._procs.values(): p.wait()
    else:
        mgr.monitor()

if __name__ == "__main__":
    main()
