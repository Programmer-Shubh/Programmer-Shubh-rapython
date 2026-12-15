# -*- coding: utf-8 -*-
"""BSE index-option bhavcopy -> bhavcopy_data (REAL SENSEX/BANKEX premiums).

WHY: NSE bhavcopy (nse_option_sync) covers NIFTY/BANKNIFTY/FINNIFTY/MIDCPNIFTY
only. SENSEX/BANKEX are BSE indices - their option premiums are in BSE's
official daily F&O bhavcopy CSV:

  https://www.bseindia.com/download/Bhavcopy/Derivative/BhavCopy_BSE_FO_0_0_0_{YYYYMMDD}_F_0000.CSV

Fyers /data/history does NOT serve EXPIRED option contracts (v3 limitation),
so historical SENSEX CE/PE premiums were missing -> every SENSEX backtest
rejected on `no_real_option_premium` (strategy 129/138: 0 trades). BSE has no
such limit - 2024-07-08 onwards rows are UDiFF CSV with the same columns the
engine reads (StrkPric, OptnTp, OpnPric/HghPric/LwPric/ClsPric, XpryDt).

Only SENSEX/BANKEX IDO (index-option) rows are stored, ATM +/-3 steps radius
(same as NSE sync). Idempotent ON CONFLICT DO NOTHING.
"""
from __future__ import annotations

import csv
import datetime as _dt
import io
import json as _js
import threading

INDICES = ("SENSEX", "BANKEX")
STEP = {"SENSEX": 100.0, "BANKEX": 100.0}
_RADIUS = 3
_IST = _dt.timezone(_dt.timedelta(hours=5, minutes=30))
_URL = ("https://www.bseindia.com/download/Bhavcopy/Derivative/"
        "BhavCopy_BSE_FO_0_0_0_{ymd}_F_0000.CSV")
_HDR = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
        "Accept": "text/csv,*/*"}
_LOCK = threading.Lock()
_RUNNING = False


def _db():
    from core.models.database import Database
    return Database.get_instance()


def _set_status(patch):
    try:
        db = _db()
        row = db.fetch_one("SELECT setting_value FROM settings WHERE setting_key='bse_option_sync_status'")
        cur = {}
        if row and row.get("setting_value"):
            try:
                cur = _js.loads(row["setting_value"]) or {}
            except Exception:
                cur = {}
        cur.update(patch)
        cur["updated_at"] = _dt.datetime.now(_IST).strftime("%Y-%m-%d %H:%M:%S")
        try:
            n = db.execute("UPDATE settings SET setting_value=? WHERE setting_key='bse_option_sync_status'",
                           [_js.dumps(cur)])
            if not n:
                db.execute("INSERT INTO settings (setting_key,setting_value) VALUES ('bse_option_sync_status',?)",
                           [_js.dumps(cur)])
        except Exception:
            db.execute("INSERT OR REPLACE INTO settings (setting_key,setting_value) VALUES ('bse_option_sync_status',?)",
                       [_js.dumps(cur)])
    except Exception:
        pass


def sync_status():
    row = _db().fetch_one("SELECT setting_value FROM settings WHERE setting_key='bse_option_sync_status'")
    d = _js.loads(row["setting_value"]) if row and row.get("setting_value") else {}
    d["sync_running"] = _RUNNING
    return d


def _fetch_csv(day):
    """BSE bhavcopy CSV for a date. Egress proxy first (cloud IP), then direct."""
    ymd = day.strftime("%Y%m%d")
    url = _URL.format(ymd=ymd)
    try:
        from core.services.egress_proxy import sync_request as _sr, cfg as _cfg
        if _cfg().get("configured"):
            r = _sr("GET", url, headers=_HDR, timeout=25)
            if r is not None and getattr(r, "status_code", 0) == 200:
                return r.text
    except Exception:
        pass
    import requests
    r = requests.get(url, headers=_HDR, timeout=20)
    if r.status_code != 200:
        raise RuntimeError(f"BSE HTTP {r.status_code} for {ymd}")
    return r.text


def _parse(text, day):
    """Parse UDiFF CSV -> rows[{symbol,trade_date,expiry_date,strike,opt,ohlc,vol,oi}]."""
    out = []
    ds = day.strftime("%Y-%m-%d")
    reader = csv.DictReader(io.StringIO(text))
    # First pass: underlying price per index from IDF (future) or IDO rows
    under = {}
    for row in reader:
        sym = str(row.get("TckrSymb") or "").strip().upper()
        if sym in INDICES:
            u = float(row.get("UndrlygPric") or 0)
            if u > 0:
                under[sym] = u
    reader = csv.DictReader(io.StringIO(text))
    for row in reader:
        sym = str(row.get("TckrSymb") or "").strip().upper()
        if sym not in INDICES or str(row.get("FinInstrmTp") or "").upper() != "IDO":
            continue
        try:
            st = float(row.get("StrkPric") or 0)
            opt = str(row.get("OptnTp") or "").strip().upper()
            if st <= 0 or opt not in ("CE", "PE"):
                continue
            # ATM +/- radius filter (keep rows lean like NSE sync)
            spot = under.get(sym) or 0
            if spot > 0 and abs(st - round(spot / STEP[sym]) * STEP[sym]) > _RADIUS * STEP[sym] + 0.01:
                continue
            op = float(row.get("OpnPric") or 0)
            hi = float(row.get("HghPric") or 0)
            lo = float(row.get("LwPric") or 0)
            cl = float(row.get("ClsPric") or 0)
            if cl <= 0:
                cl = float(row.get("LastPric") or 0) or float(row.get("SttlmPric") or 0)
            if cl <= 0:
                continue
            out.append({
                "symbol": sym, "trade_date": ds,
                "expiry_date": str(row.get("XpryDt") or "")[:10],
                "strike_price": st, "option_type": opt,
                "open_price": op or cl, "high_price": max(hi or cl, cl),
                "low_price": min(lo or cl, cl) if lo > 0 else cl,
                "close_price": cl,
                "volume": int(float(row.get("TtlTradgVol") or 0)),
                "oi": int(float(row.get("OpnIntrst") or 0)),
            })
        except Exception:
            continue
    return out


def _store(rows):
    if not rows:
        return 0
    db = _db()
    n = 0
    for a in range(0, len(rows), 200):
        batch = rows[a:a + 200]
        tup, params = [], []
        for r in batch:
            tup.append("(?,?,?,?,?,?,?,?,?,?,?)")
            params += [r["symbol"], r["trade_date"], r["expiry_date"],
                       r["strike_price"], r["option_type"],
                       round(r["open_price"], 2), round(r["high_price"], 2),
                       round(r["low_price"], 2), round(r["close_price"], 2),
                       r["volume"], r["oi"]]
        q = ("INSERT INTO bhavcopy_data (symbol,trade_date,expiry_date,strike_price,option_type,"
             "open_price,high_price,low_price,close_price,volume,oi) VALUES "
             + ",".join(tup) +
             " ON CONFLICT(symbol, trade_date, COALESCE(expiry_date,''), "
             "COALESCE(strike_price,0), COALESCE(option_type,'')) DO NOTHING")
        try:
            db.execute(q, params)
            n += len(batch)
        except Exception:
            pass
    return n


def sync_range(start_ymd: str, end_ymd: str, max_days: int = 45) -> dict:
    """Fetch BSE bhavcopy for each weekday in [start, end], store SENSEX/BANKEX options."""
    global _RUNNING
    if not _LOCK.acquire(blocking=False):
        return {"error": "sync already running"}
    _RUNNING = True
    result = {"days_done": 0, "days_failed": 0, "rows_stored": 0, "failed_dates": []}
    try:
        s = _dt.datetime.strptime(str(start_ymd)[:10], "%Y-%m-%d").date()
        e = _dt.datetime.strptime(str(end_ymd)[:10], "%Y-%m-%d").date()
        days = []
        d = s
        while d <= e and len(days) < max_days:
            if d.weekday() < 5:  # Mon-Fri only
                days.append(d)
            d += _dt.timedelta(days=1)
        for day in days:
            try:
                text = _fetch_csv(day)
                rows = _parse(text, day)
                result["rows_stored"] += _store(rows)
                result["days_done"] += 1
            except Exception as ex:
                result["days_failed"] += 1
                if len(result["failed_dates"]) < 15:
                    result["failed_dates"].append(f"{day}: {str(ex)[:100]}")
        _set_status({"state": "done", **result})
    finally:
        _RUNNING = False
        _LOCK.release()
    return result


def sync_async(start_ymd: str = "", end_ymd: str = ""):
    """Background runner for the API endpoint. Defaults to last 25 days."""
    global _RUNNING
    if _RUNNING:
        return {"started": False, "already_running": True}
    if not end_ymd:
        end_ymd = (_dt.datetime.now(_IST).date() - _dt.timedelta(days=1)).strftime("%Y-%m-%d")
    if not start_ymd:
        start_ymd = (_dt.datetime.strptime(end_ymd, "%Y-%m-%d").date()
                     - _dt.timedelta(days=25)).strftime("%Y-%m-%d")
    t = threading.Thread(target=sync_range, args=(start_ymd, end_ymd),
                         name="bse-option-sync", daemon=True)
    t.start()
    _set_status({"state": "running", "started_at": _dt.datetime.now(_IST).strftime("%Y-%m-%d %H:%M:%S"),
                 "start": start_ymd, "end": end_ymd})
    return {"started": True, "start": start_ymd, "end": end_ymd}
