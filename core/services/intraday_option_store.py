"""Persistent rolling 30-day 5-minute OPTION candle store (spec §9).

Replaces EOD-bhavcopy dependence for intraday backtests. Real Fyers
historical 5m candles for the underlying (spot/index) AND its ATM/OTM
option contracts are fetched by a background job after the market closes
and persisted in `intraday_option_candles`, indexed by
(symbol, strike, option_type, expiry, timeframe, bar_time).

Honest by construction: no synthetic bars. If the broker is not linked or
the API rejects a contract, that contract is simply skipped and the
backtest keeps its previous honest fallback/source label.
"""
from __future__ import annotations

import datetime as _dt
import time as _time

from core.models.database import Database

TIMEFRAME = "5m"
RETENTION_DAYS = 30
SYMBOLS = ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX")
# Underlying recorded bars the user asked to persist. `intraday_bars`
# supports 1m/5m/15m; `intraday_option_candles` also stores SPOT rows.
UNDERLYING_TFS = ("1m", "5m", "15m")
OPTION_TFS = ("5m",)
# Fyers `/data/history` resolutions are "1"/"5"/"15", NOT "1m"/"5m".
_FYERS_RESOLUTION = {"1m": "1", "5m": "5", "15m": "15", "1h": "60"}
_STRIKE_OFFSETS = (-2, -1, 0, 1, 2)
_CONTRACT_SLEEP = 0.35  # Fyers rate limit: 5 req/sec, stay under it
_LAST_SYNC = {}


def _ist_now():
    return _dt.datetime.utcnow() + _dt.timedelta(hours=5, minutes=30)


def _parse_ts(raw):
    """Fyers date_format=1 -> 'YYYY-MM-DD HH:MM:SS'; tolerate epoch too."""
    if isinstance(raw, (int, float)):
        try:
            return _dt.datetime.utcfromtimestamp(float(raw)) + _dt.timedelta(hours=5, minutes=30)
        except Exception:
            return None
    s = str(raw or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M",
                "%d-%m-%Y %H:%M:%S", "%Y-%m-%d"):
        try:
            return _dt.datetime.strptime(s[:19], fmt)
        except Exception:
            continue
    try:
        return _dt.datetime.utcfromtimestamp(float(s)) + _dt.timedelta(hours=5, minutes=30)
    except Exception:
        return None


def _underlying_symbol(symbol):
    sym = str(symbol or "").upper().replace(" ", "")
    from core.services.fyers_history_sync import _INDEX_FYERS
    for cand in _INDEX_FYERS.get(sym, []):
        return cand
    if sym in ("BANKEX", "SENSEX50"):
        return "BSE:" + sym + "-INDEX"
    return f"NSE:{sym}-EQ"


def _candles_to_rows(symbol, strike, option_type, expiry, candles, source="fyers",
                      timeframe=TIMEFRAME):
    rows = []
    for c in candles or []:
        try:
            ts = _parse_ts(c[0])
            if ts is None:
                continue
            o, h, l, cl, vol = (float(c[1]), float(c[2]), float(c[3]),
                                float(c[4]), int(float(c[5] or 0)))
            if min(o, h, l, cl) <= 0:
                continue
            rows.append((str(symbol).upper(), float(strike), str(option_type).upper(),
                         str(expiry)[:10], str(timeframe or TIMEFRAME).lower(),
                         ts.strftime("%Y-%m-%d %H:%M:%S"),
                         o, h, l, cl, vol, source))
        except Exception:
            continue
    return rows


def _candles_to_intraday_rows(symbol, candles, timeframe, source="fyers"):
    """Shape for `intraday_bars` (underlying spot/index), no option fields."""
    rows = []
    for c in candles or []:
        try:
            ts = _parse_ts(c[0])
            if ts is None:
                continue
            o, h, l, cl, vol = (float(c[1]), float(c[2]), float(c[3]),
                                float(c[4]), int(float(c[5] or 0)))
            if min(o, h, l, cl) <= 0:
                continue
            rows.append({"symbol": str(symbol).upper(), "trade_date": ts.strftime("%Y-%m-%d"),
                         "bar_time": ts.strftime("%H:%M"), "open_price": o, "high_price": h,
                         "low_price": l, "close_price": cl, "volume": vol})
        except Exception:
            continue
    return rows


def _store(rows):
    if not rows:
        return 0
    try:
        db = Database.get_instance()
        if db._is_postgres():
            q = ("INSERT INTO intraday_option_candles(symbol,strike_price,option_type,expiry_date,"
                 "timeframe,bar_time,open_price,high_price,low_price,close_price,volume,source) "
                 "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING")
        else:
            q = ("INSERT OR IGNORE INTO intraday_option_candles(symbol,strike_price,option_type,"
                 "expiry_date,timeframe,bar_time,open_price,high_price,low_price,close_price,volume,source) "
                 "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)")
        for a in range(0, len(rows), 400):
            db.executemany(q, rows[a:a + 400])
        return len(rows)
    except Exception:
        return 0


def store_bars(symbol, strike, option_type, expiry, candles, source="fyers",
               timeframe=TIMEFRAME):
    """Public upsert (used by tests and manual sync endpoints)."""
    return _store(_candles_to_rows(symbol, strike, option_type, expiry, candles,
                                   source, timeframe=timeframe))


def store_underlying_bars(symbol, timeframe, candles, source="fyers"):
    """Persist real underlying/index recorded bars to `intraday_bars`
    (1m/5m/15m); also mirror into `intraday_option_candles` SPOT rows."""
    try:
        from core.services.intraday_cache import store_bars as _store_intra
        rows = _candles_to_intraday_rows(symbol, candles, timeframe, source)
        n = _store_intra(str(symbol).upper(), str(timeframe or "").lower(), rows)
    except Exception:
        n = 0
    m = _store(_candles_to_rows(symbol, 0, "SPOT", "", candles, source,
                                timeframe=str(timeframe or "").lower()))
    return n + m


def _client():
    from core.services.contract_pricer import _fyers_auth
    from core.services.fyers_data import FyersHistoryData
    app_id, token = _fyers_auth()
    if not app_id or not token:
        return None
    return FyersHistoryData(app_id, token)


def sync_symbol(symbol, days=RETENTION_DAYS, strikes=None, max_contracts=10):
    """Fetch + persist rolling 30d 5m spot/underlying + ATM/OTM option bars.

    Returns {'symbol':..., 'stored':n, 'contracts':k, 'error':str|''}.
    Best-effort and bounded: at most `max_contracts` contracts per run so
    a single symbol cannot stall the background thread.
    """
    sym = str(symbol or "").upper().replace(" ", "")
    out = {"symbol": sym, "stored": 0, "contracts": 0, "error": ""}
    client = _client()
    if client is None:
        out["error"] = "fyers not linked"
        return out
    try:
        end = _ist_now().date()
        start = end - _dt.timedelta(days=max(1, min(int(days or 30), 90)))
        fsym = _underlying_symbol(sym)
        # RECORDED UNDERLYING 1m/5m/15m + recorded 5m option prints.
        for _tf in UNDERLYING_TFS:
            try:
                _res = _FYERS_RESOLUTION.get(_tf, _tf)
                _ur = client.history(fsym, str(start), str(end), _res, retries=2)
                if _ur.get("s") == "ok":
                    out["stored"] += store_underlying_bars(sym, _tf, _ur.get("candles"),
                                                           f"fyers_{_tf}_spot")
            except Exception:
                continue
        # 5m underlying retained for compatibility/legacy queries.
        _opt_res = _FYERS_RESOLUTION.get(TIMEFRAME, "5")
        resp = client.history(fsym, str(start), str(end), _opt_res, retries=2)
        if resp.get("s") != "ok":
            out["error"] = str(resp.get("message") or "history failed")[:120]
            # Continue with whatever underlying TFs were stored; do not
            # fabricate. Option fetch can still be attempted below if ATM known.
        else:
            out["stored"] += _store(_candles_to_rows(sym, 0, "SPOT", "",
                                                     resp.get("candles"), "fyers_5m_spot",
                                                     timeframe=TIMEFRAME))
        from core.services.fyers_history_sync import expiry_dates
        from core.services.symbol_resolver import _fyers_symbol
        from core.services.historical_fetcher import _fetch_nsepython_historical
        from utils.helpers import get_strike_step
        exps = expiry_dates(sym, str(start), str(end)) or []
        # Spot close -> ATM strike (real DB/nsepy daily print, no synthetic).
        atm = 0.0
        try:
            rows = _fetch_nsepython_historical(sym, str(start), str(end)) or []
            if rows:
                atm = float(rows[-1].get("close_price") or 0)
        except Exception:
            pass
        if atm <= 0:
            try:
                db = Database.get_instance()
                r = db.fetch_one("SELECT close_price FROM bhavcopy_data WHERE symbol=? "
                                 "AND option_type IS NULL ORDER BY trade_date DESC LIMIT 1", [sym])
                atm = float((r or {}).get("close_price") or 0)
            except Exception:
                pass
        if atm <= 0 or not exps:
            out["error"] = "no ATM reference / expiry"
            return out
        step = float(get_strike_step(sym) or 50)
        atm = round(atm / step) * step
        offsets = list(strikes if strikes is not None else _STRIKE_OFFSETS)
        for exp in exps[-2:]:
            for off in offsets:
                if out["contracts"] >= max_contracts:
                    return out
                strike = atm + off * step
                for opt in ("CE", "PE"):
                    if out["contracts"] >= max_contracts:
                        return out
                    try:
                        opt_sym = _fyers_symbol(sym, exp, strike, opt)
                        _time.sleep(_CONTRACT_SLEEP)
                        r2 = client.history(opt_sym, str(start), str(end), _opt_res, retries=1)
                        if r2.get("s") == "ok":
                            out["stored"] += _store(_candles_to_rows(
                                sym, strike, opt, exp, r2.get("candles"),
                                "fyers_5m_option", timeframe=TIMEFRAME))
                            out["contracts"] += 1
                    except Exception:
                        continue
    except Exception as e:
        out["error"] = str(e)[:120]
    return out


def prune(days=RETENTION_DAYS):
    """Drop bars older than the rolling window."""
    try:
        cutoff = (_ist_now().date() - _dt.timedelta(days=max(1, int(days or 30)))).strftime("%Y-%m-%d")
        db = Database.get_instance()
        n = db.execute("DELETE FROM intraday_option_candles WHERE bar_time < ?", [cutoff]) or 0
        try:
            n += db.execute("DELETE FROM intraday_bars WHERE trade_date < ?", [cutoff]) or 0
        except Exception:
            pass
        return n
    except Exception:
        return 0


def coverage(symbol=None, lookback_days=RETENTION_DAYS):
    """{'stored':n, 'days':d, 'latest':ISO} for the 5M badge / routing."""
    try:
        cutoff = (_ist_now().date() - _dt.timedelta(days=max(1, int(lookback_days or 30)))).strftime("%Y-%m-%d")
        db = Database.get_instance()
        q = ("SELECT COUNT(*) AS c, COUNT(DISTINCT substr(bar_time,1,10)) AS d, "
             "MAX(bar_time) AS latest FROM intraday_option_candles "
             "WHERE bar_time >= ?")
        p = [cutoff]
        if symbol:
            q += " AND symbol=?"
            p.append(str(symbol).upper())
        r = db.fetch_one(q, p) or {}
        return {"stored": int(r.get("c") or 0), "days": int(r.get("d") or 0),
                "latest": str(r.get("latest") or "")[:19]}
    except Exception:
        return {"stored": 0, "days": 0, "latest": ""}


def symbols_for_sync():
    """Every symbol in the Backtest page selector + saved strategy symbols."""
    out = set(SYMBOLS)
    try:
        for r in Database.get_instance().fetch_all("SELECT DISTINCT symbol FROM strategies") or []:
            sym = str(r.get("symbol") or "").upper().replace(" ", "")
            if sym and sym not in ("", "NONE"):
                out.add(sym)
    except Exception:
        pass
    return sorted(out)


def run_daily_sync(days=RETENTION_DAYS, max_symbols=5, max_contracts=6):
    """Post-market (after 15:45 IST) rolling refresh, then prune >30d.
    Bounded and exception-proof — called from a daemon thread at boot."""
    try:
        if _ist_now().hour * 60 + _ist_now().minute < 15 * 60 + 45:
            return {"skipped": "before 15:45 IST"}
    except Exception:
        pass
    results = []
    for sym in symbols_for_sync()[:max_symbols]:
        try:
            results.append(sync_symbol(sym, days=days, max_contracts=max_contracts))
        except Exception as e:
            results.append({"symbol": sym, "error": str(e)[:100]})
    try:
        prune(days)
    except Exception:
        pass
    return {"results": results, "coverage": coverage()}


def start_background(interval_s=86400, check_s=300):
    """Daemon thread: wait for 15:45 IST, sync once per day, never exit."""
    def _loop():
        while True:
            try:
                now = _ist_now()
                key = now.strftime("%Y-%m-%d")
                if (now.hour * 60 + now.minute >= 15 * 60 + 45
                        and _LAST_SYNC.get("day") != key):
                    _LAST_SYNC["day"] = key
                    run_daily_sync()
            except Exception:
                pass
            _time.sleep(check_s)
    try:
        import threading
        threading.Thread(target=_loop, name="intraday-5m-store", daemon=True).start()
        return True
    except Exception:
        return False
