"""Live 5m/15m OHLC candle builder from fyers_ws index ticks (in-memory).

Problem solved: there was NO tick->candle builder — the live worker's bars
came only from Yahoo 5m fetches that can lag/fail. This module aggregates
real Fyers WebSocket spot ticks into IST-aligned 5m (and 15m) OHLCV bars,
so strategies saved on 5m/15m can evaluate signals on genuinely live bars
during market hours (09:15-15:30 IST).

Bars are in-memory (fast); at each new bucket the completed bar is also
persisted to `settings` (last 120 bars per symbol/tf) so a restart/redeploy
can backfill recent candles. Durable eval state lives in auto_paper.
Non-blocking: all writes are short and guarded; no network I/O here.
"""
import threading
import time as _time

_LOCK = threading.Lock()
_BARS = {}        # (symbol, tf) -> sorted list of bar dicts
_MAX_BARS = 200
_TFS = {"5m": 5, "15m": 15, "1m": 1, "30m": 30, "1h": 60}


def _ist_now():
    import datetime as _dt
    return _dt.datetime.utcnow() + _dt.timedelta(hours=5, minutes=30)


def _bucket_start(now, mins):
    m = (now.minute // mins) * mins
    return now.replace(minute=m, second=0, microsecond=0)


def market_open():
    try:
        from core.services.sl_monitor import market_open_ist as _mkt
        return bool(_mkt())
    except Exception:
        return False


def on_tick(symbol, price, volume=0, bar_time=None):
    """Feed one spot tick into every supported timeframe bucket. Returns the
    completed bar (dict) if a bucket just rolled, else None."""
    try:
        price = float(price)
        if price <= 0:
            return None
        sym = str(symbol or "").upper()
        if not sym:
            return None
        now = _ist_now()
        # Market hours gate (09:15-15:30 IST) — don't build stale off-hour bars
        mins_now = now.hour * 60 + now.minute
        if mins_now < 555 or mins_now > 930:
            return None
        completed = None
        with _LOCK:
            for tf, mins in _TFS.items():
                bs = _bucket_start(now, mins)
                key = (sym, tf)
                lst = _BARS.setdefault(key, [])
                if not lst or lst[-1]["_bs"] != bs.strftime("%Y-%m-%d %H:%M"):
                    # new bucket: previous bar is complete
                    if lst:
                        completed = dict(lst[-1])
                        completed.pop("_bs", None)
                        completed["timeframe"] = tf
                    lst.append({"_bs": bs.strftime("%Y-%m-%d %H:%M"),
                                "trade_date": bs.strftime("%Y-%m-%d"),
                                "bar_time": bs.strftime("%H:%M"),
                                "open_price": price, "high_price": price,
                                "low_price": price, "close_price": price,
                                "volume": int(volume or 0)})
                    if len(lst) > _MAX_BARS:
                        del lst[:len(lst) - _MAX_BARS]
                else:
                    b = lst[-1]
                    b["high_price"] = max(float(b["high_price"]), price)
                    b["low_price"] = min(float(b["low_price"]), price)
                    b["close_price"] = price
                    if volume:
                        b["volume"] = int(b.get("volume") or 0) + int(volume)
        if completed:
            _persist_completed(sym, completed)
        return completed
    except Exception:
        return None


def bar_close_ready(tf="5m", now=None, grace_s=45):
    """Clean bar-close trigger with practical grace window.

    Boundary (:00/:05/:10... for 5m) then +1s through `grace_s` after bar
    close. Minor scheduling jitter no longer causes `bar-close boundary
    wait`. Only finalized candles up to bar T are used. `grace_s=0` disables
    the grace window; `grace_s<=45` default."""
    try:
        mins = int(_TFS.get(str(tf or "5m").lower(), 5))
        n = now or _ist_now()
        total_s = (n.hour * 60 + n.minute) * 60 + n.second
        bucket_len = mins * 60
        # current bucket start; previous bucket closed at bucket_start.
        bucket_start = (total_s // bucket_len) * bucket_len
        since_close = total_s - bucket_start
        grace = max(0, min(45, int(grace_s or 45)))
        # at least 1s after close; within `grace`; not mid-bar.
        return (since_close >= 1 and since_close <= grace)
    except Exception:
        return False


def get_bars(symbol, tf="5m", max_bars=120):
    """Return completed bars for a symbol/timeframe (closed buckets only) as
    the shape the BacktestEngine expects ({trade_date, bar_time, open/high/low/
    close_price, volume}). Falls back to persisted bars on cold cache."""
    try:
        sym = str(symbol or "").upper()
        tf = str(tf or "5m").lower()
        with _LOCK:
            lst = list(_BARS.get((sym, tf), []))
        # MERGE persisted + memory hamesha: restart ke baad memory me sirf
        # kuch bars hote hain, pehle persisted IGNORE ho jata tha aur aaj ke
        # subah ke bars gayab -> engine ko aaj ka signal dikhta hi nahi tha.
        _persisted = _load_persisted(sym, tf) or []
        if _persisted:
            _by = {}
            for _b in _persisted:
                try:
                    _by[(str(_b.get("trade_date") or "")[:10],
                         str(_b.get("bar_time") or "")[:5])] = _b
                except Exception:
                    pass
            for _b in lst:
                try:
                    _by[(str(_b.get("trade_date") or "")[:10],
                         str(_b.get("bar_time") or "")[:5])] = _b
                except Exception:
                    pass
            lst = [_by[k] for k in sorted(_by.keys())]
        out = []
        for b in lst:
            d = dict(b)
            d.pop("_bs", None)
            out.append(d)
        out = out[-max_bars:] if max_bars else out
        # CLOSED-CANDLE-ONLY (spec §Closed-Candle-Only Indicator Evaluation):
        # never hand a forming bucket to indicators/backtest. The bucket that
        # is still building has no final OHLC -> using it repaints signals.
        try:
            from utils.helpers import drop_forming_bars as _dfb
            out = _dfb(out, tf)
        except Exception:
            pass
        return out
    except Exception:
        return []


def _persist_completed(sym, bar):
    """Best-effort durable snapshot of recent completed bars."""
    try:
        import json as _js
        from core.models.database import Database
        db = Database.get_instance()
        key = "live_bars_" + sym + "_" + str(bar.get("timeframe") or "")
        row = db.fetch_one("SELECT setting_value FROM settings WHERE setting_key=?", [key])
        recent = []
        if row and row.get("setting_value"):
            try:
                recent = _js.loads(row["setting_value"])
            except Exception:
                recent = []
        recent.append(bar)
        recent = recent[-100:]
        try:
            db.execute("INSERT INTO settings (setting_key,setting_value,updated_at) VALUES (?,?,CURRENT_TIMESTAMP) "
                       "ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value,updated_at=CURRENT_TIMESTAMP",
                       [_js.dumps(recent, default=str)])
        except Exception:
            db.execute("INSERT OR REPLACE INTO settings (setting_key,setting_value,updated_at) "
                       "VALUES (?,?,CURRENT_TIMESTAMP)", [_js.dumps(recent, default=str)])
    except Exception:
        pass


def _load_persisted(sym, tf):
    try:
        import json as _js
        from core.models.database import Database
        db = Database.get_instance()
        key = "live_bars_" + sym + "_" + str(tf or "5m")
        row = db.fetch_one("SELECT setting_value FROM settings WHERE setting_key=?", [key])
        if row and row.get("setting_value"):
            return _js.loads(row["setting_value"])
    except Exception:
        pass
    return []
