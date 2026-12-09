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


def resample_bars(bars, minutes):
    """1m bars -> N-minute OHLCV (5/15). Sirf real bars se; koi synthetic
    fill nahi. Bucket ka bar_time bucket-start hota hai (5m: 09:15, 09:20…)."""
    import datetime as _dt
    out = []
    cur = None
    try:
        seq = sorted((b for b in (bars or []) if str(b.get("trade_date") or "")),
                     key=lambda b: (str(b.get("trade_date"))[:10], str(b.get("bar_time"))[:5]))
    except Exception:
        seq = list(bars or [])
    for b in seq:
        try:
            hh, mm = [int(x) for x in str(b.get("bar_time"))[:5].split(":")]
        except Exception:
            continue
        key = (str(b.get("trade_date"))[:10], (hh * 60 + mm) // int(minutes))
        o = float(b.get("open_price") or 0); h = float(b.get("high_price") or 0)
        l = float(b.get("low_price") or 0); c = float(b.get("close_price") or 0)
        v = int(float(b.get("volume") or 0))
        if min(o, h, l, c) <= 0:
            continue
        if cur is not None and cur["_k"] == key:
            cur["high_price"] = max(cur["high_price"], h)
            cur["low_price"] = min(cur["low_price"], l)
            cur["close_price"] = c
            cur["volume"] += v
        else:
            if cur is not None:
                out.append(cur)
            _m = key[1] * int(minutes)
            cur = {"_k": key, "trade_date": key[0],
                   "bar_time": f"{_m//60:02d}:{_m%60:02d}",
                   "open_price": o, "high_price": h, "low_price": l,
                   "close_price": c, "volume": v}
    if cur is not None:
        out.append(cur)
    for b in out:
        b.pop("_k", None)
    return out


def missing_dates(symbol, timeframe, start_ymd, end_ymd):
    """Range ke weekday dates jo cache me nahi hain (gap-fill ke liye)."""
    import datetime as _dt
    try:
        from core.services.intraday_cache import get_cached_bars as _gcb
        have = {str(b.get("trade_date"))[:10]
                for b in (_gcb(symbol, timeframe, start_ymd, end_ymd) or [])}
        d0 = _dt.datetime.strptime(str(start_ymd)[:10], "%Y-%m-%d").date()
        d1 = _dt.datetime.strptime(str(end_ymd)[:10], "%Y-%m-%d").date()
        out = []
        d = d0
        while d <= d1 and len(out) < 30:
            if d.weekday() < 5 and d.strftime("%Y-%m-%d") not in have:
                out.append(d.strftime("%Y-%m-%d"))
            d += _dt.timedelta(days=1)
        return out
    except Exception:
        return []


def _sync_underlying_all_tfs(client, sym, fsym, start, end):
    """1m base ek baar fetch karke 5m/15m resample + Daily (D) alag fetch.
    Teen alag 1m/5m/15m requests budget khaate the (Fyers 429), isliye ab
    sirf 2 requests (1m + D) aur 5m/15m local resample."""
    stored = 0
    base_1m = []
    try:
        _r1 = client.history(fsym, str(start), str(end), "1", retries=1)
        if _r1.get("s") == "ok":
            base_1m = _candles_to_intraday_rows(sym, _r1.get("candles"), "1m",
                                                "fyers_1m_spot")
            stored += _store_intraday(sym, "1m", base_1m)
    except Exception:
        base_1m = []
    for _tf, _mins in (("5m", 5), ("15m", 15)):
        try:
            rows = resample_bars(base_1m, _mins)
            if rows:
                stored += _store_intraday(sym, _tf, rows)
                if _tf == "5m":
                    # Legacy SPOT mirror (intraday_option_candles) - kuch purane
                    # paths isi se spot padhte hain.
                    try:
                        _store([(str(sym).upper(), 0.0, "SPOT", "", "5m",
                                 f"{b['trade_date']} {b['bar_time']}:00",
                                 b["open_price"], b["high_price"], b["low_price"],
                                 b["close_price"], int(b["volume"]),
                                 "fyers_5m_spot") for b in rows])
                    except Exception:
                        pass
            else:
                # 1m na mila to seedha Fyers se wahi TF ek baar mangwao.
                _rr = client.history(fsym, str(start), str(end),
                                     _FYERS_RESOLUTION.get(_tf, _tf[:1]), retries=1)
                if _rr.get("s") == "ok":
                    stored += store_underlying_bars(sym, _tf, _rr.get("candles"),
                                                     f"fyers_{_tf}_spot")
        except Exception:
            continue
    # Daily bars (1D) - same intraday_bars table, timeframe '1d'.
    try:
        _rd = client.history(fsym, str(start), str(end), "D", retries=1)
        if _rd.get("s") == "ok":
            drows = _candles_to_intraday_rows(sym, _rd.get("candles"), "1d",
                                              "fyers_1d_spot")
            for b in drows:
                b["bar_time"] = "15:15"
            stored += _store_intraday(sym, "1d", drows)
    except Exception:
        pass
    return stored


def _store_intraday(sym, tf, rows):
    try:
        from core.services.intraday_cache import store_bars as _si
        return _si(str(sym).upper(), str(tf), rows)
    except Exception:
        return 0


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
        # MULTI-TIMEFRAME UNDERLYING (1m base -> 5m/15m resample + Daily):
        # sirf 2 Fyers requests (pehle 4 the - rate budget khatam hokar 5m
        # underlying hi miss ho jata tha). Real bars only, koi synthetic nahi.
        _opt_res = _FYERS_RESOLUTION.get(TIMEFRAME, "5")
        out["stored"] += _sync_underlying_all_tfs(client, sym, fsym, start, end)
        # Data coverage gap: jo din abhi bhi missing hain unki jankari
        # (fetch Fyers se hota hai; rate-limit ho to agla run resume karta hai).
        try:
            _miss = missing_dates(sym, "5m", str(start), str(end))
            if _miss:
                out["missing_5m_days"] = _miss[:15]
        except Exception:
            pass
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
        # User rule: market band hone ke baad 15:35 IST se daily auto-sync
        # (1m/5m/15m/Daily) chale taaki agle din ka data 100% tayaar ho.
        if _ist_now().hour * 60 + _ist_now().minute < 15 * 60 + 35:
            return {"skipped": "before 15:35 IST"}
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


_RETRY_S = 20 * 60          # fail hone par agla attempt 20 min baad
_MAX_ATTEMPTS = 12          # 15:35 + 12x20min = ~19:35 tak retry window


def _sync_ok(res):
    """Kya is run me kuch REAL data store hua? 429/cooldown par stored=0
    rehta hai - tab din ko 'done' mark karna data kho deta tha."""
    try:
        for r in ((res or {}).get("results") or []):
            if int((r or {}).get("stored") or 0) > 0:
                return True
        return False
    except Exception:
        return False


def sync_status():
    """Last auto-sync attempt ka status (UI/debug ke liye) + coverage."""
    try:
        return {"last": dict(_LAST_SYNC), "coverage": coverage()}
    except Exception:
        return {"last": {}, "coverage": {}}


def start_background(interval_s=86400, check_s=300):
    """Daemon thread: 15:35 IST ke baad daily sync, aur FAIL (429/cooldown/
    timeout) hone par har 20 min retry - ek 429 poori shaam ka data nahi
    khaata. Retry window ~19:35 tak; data milte hi ruk jata hai."""
    def _loop():
        while True:
            try:
                now = _ist_now()
                key = now.strftime("%Y-%m-%d")
                mins = now.hour * 60 + now.minute
                if 15 * 60 + 35 <= mins <= 23 * 60:
                    if _LAST_SYNC.get("day") != key:
                        _LAST_SYNC.update({"day": key, "ok": False,
                                           "attempts": 0, "ts": 0.0,
                                           "last": {}})
                    _due = (not _LAST_SYNC.get("ok")
                            and int(_LAST_SYNC.get("attempts") or 0) < _MAX_ATTEMPTS
                            and (_time.time() - float(_LAST_SYNC.get("ts") or 0)
                                 >= _RETRY_S))
                    if _due:
                        _LAST_SYNC["attempts"] = int(_LAST_SYNC.get("attempts") or 0) + 1
                        _LAST_SYNC["ts"] = _time.time()
                        try:
                            _res = run_daily_sync()
                        except Exception as _e:
                            _res = {"error": str(_e)[:120]}
                        _LAST_SYNC["last"] = _res
                        _LAST_SYNC["ok"] = _sync_ok(_res)
            except Exception:
                pass
            _time.sleep(check_s)
    try:
        import threading
        threading.Thread(target=_loop, name="intraday-5m-store", daemon=True).start()
        return True
    except Exception:
        return False
