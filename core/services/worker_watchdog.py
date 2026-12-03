"""Auto-restart watchdog for market-hours workers (spec §Closed-Candle-Only
§Worker Health & Sync). A dead tick/SL worker means SL/TSL/TP exits stall;
this supervisor checks named daemon threads every 30s and re-start them.

Deliberately simple and exception-proof: it never touches the request path.
"""
from __future__ import annotations

import threading
import time as _time

_HEARTBEAT = {}


def _alive(name):
    try:
        return any(t.name == name and t.is_alive() for t in threading.enumerate())
    except Exception:
        return False


def _restart(name):
    try:
        if name == "sl-monitor":
            from core.services.sl_monitor import start_background as _f
            return _f(10)
        if name == "fast-exit":
            import core.services.fast_exit as _fe
            _fe._STARTED = False  # clear the one-shot guard before restart
            return _fe.start_background(0.75)
        if name == "live-signals":
            from core.services.auto_paper import start_live_background as _f
            return _f(60)
        if name == "intraday-5m-store":
            from core.services.intraday_option_store import start_background as _f
            return _f()
        if name == "auto-paper":
            from core.services.auto_paper import start_background as _f
            return _f(1800)
    except Exception:
        pass
    return False


WATCHED = ("sl-monitor", "fast-exit", "live-signals", "intraday-5m-store", "auto-paper")


def check_once():
    """Returns {name: 'alive'|'restarted'|'failed'} for diagnostics."""
    out = {}
    for name in WATCHED:
        if _alive(name):
            out[name] = "alive"
        else:
            ok = _restart(name)
            out[name] = "restarted" if ok else "failed"
            if ok:
                _HEARTBEAT[name] = _time.time()
    return out


def start_watchdog(interval_s=30):
    def _loop():
        while True:
            try:
                check_once()
            except Exception:
                pass
            try:
                _time.sleep(interval_s)
            except Exception:
                _time.sleep(1)
    try:
        threading.Thread(target=_loop, name="worker-watchdog", daemon=True).start()
        return True
    except Exception:
        return False


def status():
    return {"threads": {n: ("alive" if _alive(n) else "dead") for n in WATCHED},
            "last_restart": dict(_HEARTBEAT)}
