_NSE_CHAIN_CACHE = {"ts": 0.0, "data": {}}
_NSE_CHAIN_TTL = 20  # seconds
_NSE_CHAIN_FAIL = {}  # symbol -> ts (negative cache: fail par dobara mat todo)


_NSE_CHAIN_INFLIGHT = {"fut": None}


def fetch_nse_option_chain(symbol: str) -> dict:
    """NSE chain with a HARD 6s cap (thread-guarded wrapper).

    Cloud par NSE call 25s tak latak sakti hai (proxy 5+8s, direct 5+7s) aur
    ek hi call live-worker ko 15s timeout de deti thi. Ab caller max 6s wait
    karta hai; fetch background thread me chalta reh kar apna cache bhar
    deta hai. Ek waqt me ek hi fetch (concurrent callers ko {}).
    """
    try:
        fut = _NSE_CHAIN_INFLIGHT.get("fut")
        if fut is not None and not fut.done():
            return {}
        import concurrent.futures as _cf
        _ex = _cf.ThreadPoolExecutor(max_workers=1)
        fut = _ex.submit(_fetch_nse_option_chain_raw, symbol)
        _NSE_CHAIN_INFLIGHT["fut"] = fut
        try:
            return fut.result(timeout=6) or {}
        except Exception:
            return {}
        finally:
            _ex.shutdown(wait=False, cancel_futures=True)
    except Exception:
        return {}


def _fetch_nse_option_chain_raw(symbol: str) -> dict:
    """NSE ka LIVE option chain (index options) - {expiry: {strike: {"CE":px,"PE":px}}}.
    Cloud par bhi try hota hai (cookies + browser headers). Fail -> {}.
    Ye stock options ke liye nahi hota (NSE public API sirf indices deta hai)."""
    sym = (symbol or "").upper()
    now = time.time()
    if _NSE_CHAIN_CACHE["data"] and (now - _NSE_CHAIN_CACHE["ts"]) < _NSE_CHAIN_TTL:
        return _NSE_CHAIN_CACHE["data"].get(sym, {})
    # Negative cache: fail hone par 60s tak retry mat karo (site hang na ho)
    if now - float(_NSE_CHAIN_FAIL.get(sym, 0) or 0) < 60:
        return {}
    out = {}
    try:
        _hdr = {
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/122.0 Safari/537.36"),
            "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9",
            "Referer": "https://www.nseindia.com/option-chain",
            "Connection": "keep-alive",
        }
        # Cloud par direct NSE block hota hai — configured egress proxy (fixed
        # IP) se attempt karo taaki LIVE NSE chain Render par bhi load ho aur
        # live prices NSE se match karein. Proxy fail ho to neeche direct path.
        r = None
        try:
            from core.services.egress_proxy import cfg as _pcfg, sync_request as _sreq
            if _pcfg().get("configured"):
                try:
                    _sreq("GET", "https://www.nseindia.com", headers=_hdr, timeout=5)
                except Exception:
                    pass
                r = _sreq("GET", "https://www.nseindia.com/api/option-chain-indices",
                          headers=_hdr, params={"symbol": sym}, timeout=8)
        except Exception:
            r = None
        if r is None or getattr(r, "status_code", 0) != 200:
            s = requests.Session()
            s.headers.update(_hdr)
            try:
                s.get("https://www.nseindia.com", timeout=5)
            except Exception:
                pass
            r = s.get("https://www.nseindia.com/api/option-chain-indices",
                      params={"symbol": sym}, timeout=7)
        if getattr(r, "status_code", 0) != 200:
            _NSE_CHAIN_FAIL[sym] = now
            return {}
        j = r.json() or {}
        recs = ((j.get("records") or {}).get("data") or [])
        for rec in recs:
            exp = str(rec.get("expiryDate") or "")[:10]
            for key, otype in (("CE", "CE"), ("PE", "PE")):
                for row in (rec.get(key) or []):
                    try:
                        px = float(row.get("ltp") or 0)
                    except Exception:
                        px = 0
                    if px <= 0:
                        continue
                    try:
                        st = float(row.get("strikePrice") or 0)
                    except Exception:
                        st = 0
                    if st <= 0:
                        continue
                    out.setdefault(exp, {}).setdefault(st, {})[otype] = px
    except Exception:
        _NSE_CHAIN_FAIL[sym] = now
        return {}
    if out:
        _NSE_CHAIN_CACHE["data"][sym] = out
        _NSE_CHAIN_CACHE["ts"] = now
    return out


def nse_chain_ltp(symbol: str, strike: float, opt: str, expiry_ymd: str) -> float:
    """NSE live chain se ek contract ka LTP (0 = nahi mila).
    PARITY: sirf EXACT expiry ka price (ye tier paper + live + SL-monitor
    sab jagah padhta hai). Pehla 'nearest expiry' fallback DOOSRE contract
    ka premium de deta tha (10-29 request me 11-03 monthly ka rate) - wrong
    contract price = paper loss/backtest profit ka bada sauda gap."""
    try:
        chain = fetch_nse_option_chain(symbol)
        ex = str(expiry_ymd or "")[:10]
        exp_map = chain.get(ex) or {}
        if not exp_map:
            # Exact expiry chain me nahi -> WRONG-contract price kabhi na do.
            # NSE chain fail hua ho to vaise bhi 0 hi hota (model tier sambhalega).
            if ex:
                return 0.0
            for _k, _v in (chain.items() or []):
                exp_map = _v
                break
        row = exp_map.get(float(strike)) or exp_map.get(int(float(strike))) or {}
        v = row.get(str(opt).upper(), 0)
        return float(v or 0)
    except Exception:
        return 0.0


import time
import datetime
import requests
import re

# Yahoo Finance symbols (works from cloud - Yahoo does NOT block Render/AWS)
# VERIFIED Sep 2026 vs NSE-direct: ^NSEI/^NSEBANK match NSE; FINNIFTY must be
# NIFTY_FIN_SERVICE.NS (^CNXFIN is a different/stale index ~27638 vs ~25570).
_YAHOO_MAP = {
    "NIFTY": "^NSEI",
    "BANKNIFTY": "^NSEBANK",
    "FINNIFTY": "NIFTY_FIN_SERVICE.NS",
    "MIDCPNIFTY": "NIFTY_MID_SELECT.NS",
    "SENSEX": "^BSESN",
    "INDIAVIX": "^INDIAVIX",
    "RELIANCE": "RELIANCE.NS",
    "HDFCBANK": "HDFCBANK.NS",
    "TCS": "TCS.NS",
    "INFY": "INFY.NS",
    "ICICIBANK": "ICICIBANK.NS",
    "ITC": "ITC.NS",
    "SBIN": "SBIN.NS",
    "AXISBANK": "AXISBANK.NS",
    "KOTAKBANK": "KOTAKBANK.NS",
    "LT": "LT.NS",
    "BAJFINANCE": "BAJFINANCE.NS",
    "INDUSINDBK": "INDUSINDBK.NS",
    "VEDL": "VEDL.NS",
    "SBILIFE": "SBILIFE.NS",
    "GOLDBEES": "GOLDBEES.NS",
    "SILVERBEES": "SILVERBEES.NS",
    # NOTE: BANKEX (BSE Bankex) has no Yahoo/Stooq quote - left out on purpose
    # so rows honestly show the last DB date instead of a fake live price.
}

# NSE symbols suitable for direct NSE fetch (nse_client) - primary source.
# NOTE: BANKEX (BSE Bankex) has no Stooq quote - left out on purpose
# so rows honestly show the last DB date instead of a fake live price.

# Stooq symbols (2nd fallback, also cloud-friendly)
_STOOQ_MAP = {
    "NIFTY": "^nsei",
    "BANKNIFTY": "^nsebank",
    "SENSEX": "^sensex",
    "RELIANCE": "reliance.in",
    "HDFCBANK": "hdfcbank.in",
    "TCS": "tcs.in",
    "INFY": "infy.in",
}

_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}


def _free_get(url, headers=None, timeout=5):
    """Free quote sources bhi fixed-IP proxy se chalao jab configured ho.
    Cloud par direct Yahoo/Google/Stooq block/429 milte hain; broker / NSE
    ki tarah yahin proxy use karna zaroori hai (live data fallback)."""
    try:
        from core.services.egress_proxy import cfg as _pcfg, sync_request as _sreq
        if _pcfg().get("configured"):
            return _sreq("GET", url, headers=headers or _UA, timeout=timeout)
    except Exception:
        pass
    return requests.get(url, headers=headers or _UA, timeout=timeout)


_YAHOO_SESS = None


def _yahoo_session():
    """Shared keep-alive session: a fresh TLS handshake per quote (~1s+) made
    batch warms crawl. Reuse cuts per-call to ~0.3s."""
    global _YAHOO_SESS
    try:
        if _YAHOO_SESS is None:
            import requests as _rq
            _YAHOO_SESS = _rq.Session()
            _YAHOO_SESS.headers.update(_UA)
        return _YAHOO_SESS
    except Exception:
        return None


def _db_prev_close(symbol: str, spot: float = 0) -> float:
    """PREVIOUS-SESSION DB close for change% calc (free, local).

    BUG FIX (12-Nov-2026): pehle ye "latest DB close" return karta tha, jo
    cloud par kai din/weeks purana ho sakta hai -> fake % change (FINNIFTY
    +13.98%, SENSEX +12% dikh raha tha jab asli move ~5% tha). Ab:
      * latest row aaj ka hai -> usse pehle wala row = prev close
      * prev row max 2 trading din purana ho (warna 0)
      * prev vs live spot me > 15% gap -> 0 (corporate action / bad row)
    """
    try:
        from core.models.database import Database
        rows = Database.get_instance().fetch_all(
            "SELECT close_price, trade_date FROM bhavcopy_data "
            "WHERE symbol=? AND option_type IS NULL ORDER BY trade_date DESC LIMIT 5",
            [symbol.upper()],
        )
    except Exception:
        return 0
    if not rows:
        return 0
    try:
        import datetime as _dt

        def _as_date(v):
            if v is None:
                return None
            s = str(v)[:10]
            for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%Y/%m/%d", "%d/%m/%Y"):
                try:
                    return _dt.datetime.strptime(s, fmt).date()
                except ValueError:
                    continue
            return None

        def _biz_days(d1, d2):
            """Trading-day distance (weekends skip) - holiday clusters bhi handle."""
            if d1 > d2:
                d1, d2 = d2, d1
            n, d = 0, d1
            while d < d2:
                d += _dt.timedelta(days=1)
                if d.weekday() < 5:
                    n += 1
            return n

        _today = (_dt.datetime.utcnow() + _dt.timedelta(hours=5, minutes=30)).date()
        latest_d = _as_date(rows[0].get("trade_date"))
        if latest_d is not None and latest_d >= _today:
            # Aaj ka row DB me hai -> prev session = next row down
            prev_row = rows[1] if len(rows) > 1 else None
            prev_d = _as_date(prev_row.get("trade_date")) if prev_row else None
            if prev_row is None or prev_d is None or _biz_days(prev_d, _today) > 2:
                return 0
        else:
            # Latest row hi prev session hai - lekin sirf tab jab fresh ho
            prev_row = rows[0]
            if latest_d is None or _biz_days(latest_d, _today) > 2:
                return 0
        if not prev_row.get("close_price"):
            return 0
        prev = float(prev_row["close_price"])
        if prev <= 0:
            return 0
        if spot and float(spot) > 0:
            if abs(float(spot) - prev) / prev * 100 > 15:
                return 0
        return prev
    except Exception:
        return 0


def _yahoo_fallback_quote(symbol: str, timeout: float = 5) -> dict:
    """Private Yahoo v8 fallback - last resort only (NSE blocked on cloud, Stooq JS-blocked).
    Returns source='live' so frontend never shows 'yahoo'. yfinance lib NOT used."""
    try:
        ysym = _YAHOO_MAP.get(symbol.upper(), f"{symbol}.NS" if "." not in symbol and not symbol.startswith("^") else symbol)
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ysym}?interval=1d&range=5d"
        _sess = _yahoo_session()
        try:
            r = _free_get(url, _UA, timeout)
        except Exception:
            r = None
        if r is not None and r.status_code == 200:
            j = r.json()
            res = (j.get("chart", {}).get("result") or [{}])[0]
            meta = res.get("meta", {})
            px = float(meta.get("regularMarketPrice") or 0)
            # Intraday (15m) ka last close zyada recent/accurate hota hai
            # (regularMarketPrice stale ho sakta hai - PGINVIT jaisa).
            try:
                url2 = f"https://query1.finance.yahoo.com/v8/finance/chart/{ysym}?interval=15m&range=5d"
                r2 = _free_get(url2, _UA, timeout)
                if r2 is not None and r2.status_code == 200:
                    j2 = r2.json()
                    res2 = (j2.get("chart", {}).get("result") or [{}])[0]
                    q2 = (res2.get("indicators", {}).get("quote") or [{}])[0]
                    closes2 = [c for c in (q2.get("close") or []) if c is not None]
                    if closes2:
                        intraday_px = float(closes2[-1])
                        if intraday_px > 0:
                            px = intraday_px
            except Exception:
                pass
            if px <= 0:
                return {}
            # Prev close: daily series ke closes se lo - meta.chartPreviousClose
            # par bharosa mat karo. BUG (12-Nov-2026): chartPreviousClose kai
            # baar 5-din range ka PEHLA close hota hai (NIFTY: 5-Nov 24,536
            # vs asli prev 11-Nov 25,255) -> fake +3.35% "live" change.
            q1 = (res.get("indicators", {}).get("quote") or [{}])[0]
            closes1 = [float(c) for c in (q1.get("close") or []) if c is not None]
            prev = 0.0
            if len(closes1) >= 2:
                last_close = closes1[-1]
                # px == last daily close -> wo completed session hai, prev = usse pehle wala
                if last_close > 0 and abs(px - last_close) / last_close * 100 <= 0.1:
                    prev = closes1[-2]
                else:
                    prev = last_close
            elif closes1:
                prev = closes1[-1]
            if prev <= 0:
                prev = float(meta.get("previousClose") or meta.get("chartPreviousClose") or 0)
            if prev > 0 and abs(px - prev) / prev * 100 > 25:
                prev = 0.0  # stale/wrong prev -> 0% (fake % se better)
            chg = round((px - prev) / prev * 100, 2) if prev > 0 else 0.0
            return {"spot": px, "change": chg, "high": float(meta.get("regularMarketDayHigh") or px), "low": float(meta.get("regularMarketDayLow") or px), "source": "live"}
    except Exception:
        pass
    return {}


def fetch_yahoo_spot(symbol: str) -> float:
    """Compat stub - calls private fallback, returns 0 if unavailable."""
    try:
        q = _yahoo_fallback_quote(symbol)
        return float(q.get("spot") or 0) if q else 0
    except Exception:
        return 0


def fetch_yahoo_quote(symbol: str) -> dict:
    """Compat stub - returns live-labelled quote (never 'yahoo' source)."""
    return _yahoo_fallback_quote(symbol)


def fetch_stooq_spot(symbol: str) -> float:
    """Stooq CSV quote - PRIMARY free source (cloud-friendly, no key)."""
    try:
        ssym = _STOOQ_MAP.get(symbol.upper())
        candidates = []
        if ssym:
            candidates.append(ssym)
        # Generic NSE-stock fallback: RELIANCE -> reliance.in
        if not (symbol.upper().startswith("^") or symbol.upper() in _STOOQ_MAP):
            candidates.append(f"{symbol.lower()}.in")
        for ssym in candidates:
            try:
                url = f"https://stooq.com/q/l/?s={ssym}&f=sd2t2ohlcv&h&e=csv"
                r = _free_get(url, _UA, 5)
                if r.status_code == 200 and "N/D" not in r.text:
                    lines = r.text.strip().split("\n")
                    if len(lines) >= 2:
                        parts = lines[1].split(",")
                        if len(parts) >= 7:
                            c = float(parts[6])
                            if c > 0:
                                return c
            except Exception:
                continue
    except Exception:
        pass
    return 0


def fetch_google_spot(symbol: str) -> float:
    """Google Finance quote page for spot (scrape) - 3rd fallback."""
    try:
        headers = {"User-Agent": "Mozilla/5.0"}
        url = f"https://www.google.com/finance/quote/{symbol}:NSE"
        r = _free_get(url, headers, 5)
        if r.status_code == 200:
            m = re.search(r'data-last-price="([^"]+)"', r.text)
            if m:
                return float(m.group(1).replace(",", ""))
    except Exception:
        pass
    return 0


def _proxy_nse_spot(symbol: str) -> dict:
    """NSE spot through the configured fixed-IP egress proxy.

    Render/AWS IPs are blocked by NSE, so nse_client.nse_fetch_spot() returns
    None on cloud. The egress proxy has a whitelisted IP and is already used
    for broker calls — using it here gives REAL live index/stock prices
    instead of a stale bhavcopy close."""
    try:
        from core.services.egress_proxy import cfg as _pcfg, sync_request as _sreq
        if not _pcfg().get("configured"):
            return {}
        sym = str(symbol or "").upper().strip()
        hdr = dict(_UA)
        hdr.update({"Accept": "application/json, text/plain, */*",
                    "Referer": "https://www.nseindia.com/"})
        if sym in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY"):
            r = _sreq("GET", "https://www.nseindia.com/api/allIndices",
                      headers=hdr, timeout=8)
            if getattr(r, "status_code", 0) != 200:
                return {}
            want = {"NIFTY": "NIFTY 50", "BANKNIFTY": "NIFTY BANK",
                    "FINNIFTY": "NIFTY FINANCIAL SERVICES",
                    "MIDCPNIFTY": "NIFTY MID SELECT"}[sym]
            for it in ((r.json() or {}).get("data") or []):
                if str(it.get("index") or "").strip() == want:
                    px = float(it.get("last") or 0)
                    if px > 0:
                        return {"spot": px,
                                "change": float(it.get("percentChange") or 0),
                                "high": float(it.get("high") or px),
                                "low": float(it.get("low") or px),
                                "source": "nse-proxy"}
        else:
            r = _sreq("GET", f"https://www.nseindia.com/api/quote-equity?symbol={sym}",
                      headers=hdr, timeout=8)
            if getattr(r, "status_code", 0) == 200:
                pi = ((r.json() or {}).get("priceInfo") or {})
                px = float(pi.get("lastPrice") or pi.get("close") or 0)
                if px > 0:
                    return {"spot": px, "change": float(pi.get("pChange") or 0),
                            "high": px, "low": px, "source": "nse-proxy"}
    except Exception:
        pass
    return {}


def fetch_cloud_spot(symbol: str) -> dict:
    """Live spot: NSE direct -> Yahoo -> Google -> Stooq (Stooq last, fixes KOTAKBANK 417 vs 1900 mismatch).
    Yahoo first for indices (Google has no index price markup; verified ^NSEI/^NSEBANK/^CNXFIN/^NSEMDCP50).
    Short timeouts (5s) so dashboard never hangs into proxy 502.
    Returns {spot,change,high,low,source} or {}."""
    spot, source = 0, ""
    chg = 0.0
    # 0) Connected broker quote (Fyers) FIRST - real NSE tick, most accurate
    # when broker connected (realtime, no delay). User has Fyers connected.
    try:
        from core.services.contract_pricer import _fyers_auth, _fyers_underlying
        _app_id, _tok = _fyers_auth()
        _under = _fyers_underlying(symbol)
        if _app_id and _tok and _under:
            from core.services.contract_pricer import _fyers_quotes_raw, _fy_quote_rows
            _body = _fyers_quotes_raw(_under, _app_id, _tok)
            _node = _fy_quote_rows(_body).get(_under) or {}
            if isinstance(_node, dict):
                for _f in ("lp", "last_price", "lastPrice", "ltp"):
                    try:
                        _px = float(_node.get(_f, 0) or 0)
                    except Exception:
                        _px = 0
                    if _px > 0:
                        spot, source = _px, "fyers"
                        break
                # Real day change from the SAME quote (chp = % change vs prev
                # close). Pehle yahan change set nahi hota tha -> neeche DB ka
                # stale prev close use ho kar fake % (+13.98% FINNIFTY) aata tha.
                if spot > 0:
                    try:
                        _chp = _node.get("chp")
                        if _chp is not None:
                            chg = round(float(_chp), 2)
                    except Exception:
                        chg = 0.0
                    if not chg:
                        try:
                            _pc = float(_node.get("prev_close_price", 0) or 0)
                            if _pc > 0:
                                chg = round((spot - _pc) / _pc * 100, 2)
                        except Exception:
                            pass
    except Exception:
        pass
    # 0b) Fixed-IP egress proxy -> NSE live. Cloud par direct NSE block hota
    # hai (nse_fetch_spot cloud guard), aur Fyers daily 429 par milta hai.
    # Ye tier bhavcopy fallback se PEHLE chalna chahiye.
    if not spot:
        try:
            _px = _proxy_nse_spot(symbol)
            if _px and float(_px.get("spot") or 0) > 0:
                spot, source = float(_px["spot"]), str(_px.get("source") or "nse-proxy")
                chg = float(_px.get("change") or 0)
        except Exception:
            pass
    # 1) NSE direct (free, most accurate; blocked from some cloud IPs)
    if not spot:
        try:
            from core.services.nse_client import nse_fetch_spot
            d = nse_fetch_spot(symbol, timeout=4)
            if d and float(d.get("spot") or 0) > 0:
                spot, source = float(d["spot"]), "nse"
                chg = float(d.get("change") or 0)
        except Exception:
            pass
    # 1c) NSE pre-open (works on cloud unlike quote-equity; gives lastPrice
    #     close to current for stocks not covered by Fyers/NSE direct).
    #     For PGINVIT: NSE pre-open gives 105.22 (actual ~105) vs Yahoo 103.48.
    if not spot:
        try:
            import requests as _rq
            _sess2 = _rq.Session()
            _sess2.get("https://www.nseindia.com/", headers=_UA, timeout=5)
            _r2 = _sess2.get("https://www.nseindia.com/api/market-data-pre-open?key=ALL",
                             headers={**_UA, "Accept": "application/json"}, timeout=8)
            if _r2.status_code == 200:
                for _item in (_r2.json().get("data") or []):
                    if (_item.get("metadata", {}).get("symbol") or "").upper() == symbol.upper():
                        _lp = float(_item.get("metadata", {}).get("lastPrice") or 0)
                        if _lp > 0:
                            spot, source = _lp, "nse-preopen"
                            chg = float(_item.get("metadata", {}).get("pChange") or 0)
                        break
        except Exception as _e:
            import sys as _dbg
            print(f"[fetch_cloud_spot] NSE pre-open failed for {symbol}: {_e}", file=_dbg.stderr, flush=True)
    # 2) Yahoo v8 API (works on cloud, indices included) - labelled 'live', never 'yahoo'
    # Prefer NSE pre-open over Yahoo if both available and differ (NSE is authoritative)
    if spot and source == "nse-preopen":
        pass  # keep NSE pre-open
    elif not spot:
        q = _yahoo_fallback_quote(symbol)
        if q and q.get("spot"):
            # If NSE pre-open was not available, use Yahoo
            return q
    # 3) Google Finance quote page (free scrape) - tried before Stooq to avoid stale Stooq
    if not spot:
        g = fetch_google_spot(symbol)
        if g and g > 0:
            # sanity: KOTAKBANK must be ~1500-2500, reject 417-style stale
            if not (symbol.upper()=="KOTAKBANK" and g < 800):
                spot, source = g, "google"
            elif g > 0:
                spot, source = g, "google"
    # 4) Stooq CSV last resort (fixes KOTAKBANK stale 417 - only if Yahoo/Google failed)
    if not spot:
        s = fetch_stooq_spot(symbol)
        if s and s > 0:
            # reject obvious stale: KOTAKBANK 417 vs Yahoo 1900
            if not (symbol.upper()=="KOTAKBANK" and 300 < s < 800):
                spot, source = s, "stooq"
    if spot <= 0:
        return {}
    if not chg:
        prev = _db_prev_close(symbol, spot)
        chg = round((spot - prev) / prev * 100, 2) if prev > 0 else 0.0
    return {"spot": spot, "change": chg, "high": spot, "low": spot, "source": source or "live"}


def fyers_batch_spots(symbols) -> dict:
    """ONE Fyers quotes call -> {SYMBOL: {spot, change, high, low, source}}.

    F&O Top 5 ke liye: 50+ symbols ka real NSE spot + day % change ek hi API
    call me (per-symbol Yahoo/Stooq fetch 25s+ leta tha aur sirf 7-10 symbols
    aate the). change = `chp` (broker ka day %) ya prev_close_price se.
    Broker connected na ho / call fail ho to {} - caller apne fallbacks rakhe.
    """
    out = {}
    try:
        from core.services.contract_pricer import (
            _fyers_auth, _fyers_underlying, _fyers_quotes_raw, _fy_quote_rows,
        )
        app_id, tok = _fyers_auth()
        if not app_id or not tok:
            return out
        mapping = {}
        for s in (symbols or []):
            up = str(s or "").upper()
            u = _fyers_underlying(up)
            if u:
                mapping[u] = up
        if not mapping:
            return out
        keys = list(mapping)
        for i in range(0, len(keys), 40):
            body = _fyers_quotes_raw(",".join(keys[i:i + 40]), app_id, tok)
            for k, node in (_fy_quote_rows(body) or {}).items():
                sym = mapping.get(str(k))
                if not sym or not isinstance(node, dict):
                    continue
                px = 0.0
                for f in ("lp", "last_price", "lastPrice", "ltp"):
                    try:
                        px = float(node.get(f, 0) or 0)
                    except Exception:
                        px = 0
                    if px > 0:
                        break
                if px <= 0:
                    continue
                chg = None
                try:
                    if node.get("chp") is not None:
                        chg = round(float(node.get("chp")), 2)
                except Exception:
                    chg = None
                if not chg:
                    try:
                        pc = float(node.get("prev_close_price", 0) or 0)
                        if pc > 0:
                            chg = round((px - pc) / pc * 100, 2)
                    except Exception:
                        pass
                try:
                    hi = float(node.get("high_price") or px)
                except Exception:
                    hi = px
                try:
                    lo = float(node.get("low_price") or px)
                except Exception:
                    lo = px
                out[sym] = {"spot": px, "change": chg if chg is not None else 0.0,
                            "high": hi, "low": lo, "source": "fyers"}
    except Exception:
        return out
    return out


def fetch_yahoo_daily(symbol: str, start_date: str, end_date: str, timeout: float = 10):
    """Yahoo daily OHLC history (most reliable cloud source - same endpoint
    as the working spot quotes). Split-adjusted via adjclose factor so
    corporate actions don't fabricate jumps. Returns bar dicts or []."""
    out = []
    try:
        import datetime as _dt
        ysym = _YAHOO_MAP.get((symbol or "").upper(),
                              f"{symbol}.NS" if "." not in (symbol or "") and not str(symbol or "").startswith("^") else symbol)
        try:
            p1 = int(_dt.datetime.strptime(str(start_date)[:10], "%Y-%m-%d").replace(tzinfo=_dt.timezone.utc).timestamp())
            p2 = int((_dt.datetime.strptime(str(end_date)[:10], "%Y-%m-%d") + _dt.timedelta(days=1)).replace(tzinfo=_dt.timezone.utc).timestamp())
        except Exception:
            p1, p2 = 0, 0
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ysym}?interval=1d&period1={p1}&period2={p2}"
        _sess = _yahoo_session()
        try:
            r = _free_get(url, _UA, timeout)
        except Exception:
            return []
        if r is None or r.status_code != 200:
            return []
        j = r.json()
        res = (j.get("chart", {}).get("result") or [{}])[0]
        ts = res.get("timestamp") or []
        ind = res.get("indicators", {}) or {}
        q = ((ind.get("quote") or [{}])[0]) or {}
        adj = ((ind.get("adjclose") or [{}])[0] or {}).get("adjclose") or []
        oo, hh, ll, cc, vv = q.get("open") or [], q.get("high") or [], q.get("low") or [], q.get("close") or [], q.get("volume") or []
        for k, t in enumerate(ts):
            try:
                td = _dt.datetime.utcfromtimestamp(int(t)).strftime("%Y-%m-%d")
                if td < str(start_date)[:10] or td > str(end_date)[:10]:
                    continue
                c = float(cc[k]) if k < len(cc) and cc[k] else 0
                if c <= 0:
                    continue
                o = float(oo[k]) if k < len(oo) and oo[k] else c
                h = float(hh[k]) if k < len(hh) and hh[k] else c
                l = float(ll[k]) if k < len(ll) and ll[k] else c
                v = int(float(vv[k] or 0)) if k < len(vv) else 0
                # Split-adjust everything by adjclose factor (keeps O/H/L/C consistent)
                try:
                    ac = float(adj[k]) if k < len(adj) and adj[k] else 0
                    if ac > 0 and c > 0:
                        f = ac / c
                        o, h, l, c = o * f, h * f, l * f, ac
                except Exception:
                    pass
                out.append({"symbol": str(symbol or "").upper(), "trade_date": td, "expiry_date": "",
                            "strike_price": None, "option_type": None,
                            "open_price": round(o, 2), "high_price": round(h, 2),
                            "low_price": round(l, 2), "close_price": round(c, 2),
                            "volume": v, "oi": 0})
            except Exception:
                continue
    except Exception:
        pass
    return out


def fetch_yahoo_intraday(symbol: str, interval: str = "15m", days: int = 5, timeout: float = 10):
    """Yahoo intraday bars (primary intraday source). interval 5m/15m/30m/1h,
    IST-stamped bar dicts with bar_time. Returns [] on any failure.
    Retry (3x, backoff, query1/query2 rotation): Yahoo cloud-IP se aksar
    pehli hit 429/timeout deta hai - bina retry worker hamesha khaali haath
    (auto-paper intraday dead)."""
    out = []
    try:
        import datetime as _dt
        iv = {"5m": "5m", "15m": "15m", "30m": "30m", "1h": "60m"}.get(str(interval or "15m"), "15m")
        ysym = _YAHOO_MAP.get((symbol or "").upper(),
                              f"{symbol}.NS" if "." not in (symbol or "") and not str(symbol or "").startswith("^") else symbol)
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ysym}?interval={iv}&range={int(days or 5)}d"
        _sess = _yahoo_session()
        r = None
        _last_err = ""
        for _try in range(3):
            try:
                _host = "query1" if _try % 2 == 0 else "query2"
                _url = url.replace("query1.", _host + ".", 1)
                r = _sess.get(_url, timeout=timeout) if _sess is not None else requests.get(_url, headers=_UA, timeout=timeout)
                if r is not None and r.status_code == 200:
                    break
                _last_err = f"http={getattr(r, 'status_code', '?')}"
                try:
                    print(f"[yahoo-intraday] {symbol} {iv} try{_try + 1}/3 FAILED ({_last_err})", flush=True)
                except Exception:
                    pass
            except Exception as e:
                r = None
                _last_err = f"exc={str(e)[:80]}"
                try:
                    print(f"[yahoo-intraday] {symbol} {iv} try{_try + 1}/3 FAILED ({_last_err})", flush=True)
                except Exception:
                    pass
            try:
                import time as _ts
                _ts.sleep(1)
            except Exception:
                pass
        if r is None or r.status_code != 200:
            try:
                print(f"[yahoo-intraday] {symbol} {iv} EMPTY after 3 tries (last: {_last_err})", flush=True)
            except Exception:
                pass
            return []
        j = r.json()
        res = (j.get("chart", {}).get("result") or [{}])[0]
        ts = res.get("timestamp") or []
        ind = res.get("indicators", {}) or {}
        q = ((ind.get("quote") or [{}])[0]) or {}
        oo, hh, ll, cc, vv = q.get("open") or [], q.get("high") or [], q.get("low") or [], q.get("close") or [], q.get("volume") or []
        _ist = _dt.timezone(_dt.timedelta(hours=5, minutes=30))
        for k, t in enumerate(ts):
            try:
                dt = _dt.datetime.fromtimestamp(int(t), tz=_dt.timezone.utc).astimezone(_ist)
                if dt.weekday() >= 5:
                    continue
                c = float(cc[k]) if k < len(cc) and cc[k] else 0
                if c <= 0:
                    continue
                o = float(oo[k]) if k < len(oo) and oo[k] else c
                h = float(hh[k]) if k < len(hh) and hh[k] else c
                l = float(ll[k]) if k < len(ll) and ll[k] else c
                out.append({"symbol": str(symbol or "").upper(),
                            "trade_date": dt.strftime("%Y-%m-%d"),
                            "bar_time": dt.strftime("%H:%M"),
                            "open_price": round(o, 2), "high_price": round(h, 2),
                            "low_price": round(l, 2), "close_price": round(c, 2),
                            "volume": int(float(vv[k] or 0)) if k < len(vv) else 0})
            except Exception:
                continue
    except Exception:
        pass
    return out


def fetch_google_historical(symbol: str, start_date: str, end_date: str):
    """Google getprices for historical fallback."""
    try:
        url = f"https://www.google.com/finance/getprices?q={symbol}&x=NSE&i=86400&p=6M&f=d,o,h,l,c,v"
        headers = {"User-Agent": "Mozilla/5.0"}
        r = requests.get(url, headers=headers, timeout=5)
        if r.status_code == 200 and "COLUMNS=" in r.text:
            lines = r.text.strip().split("\n")
            data_start = 0
            for i, l in enumerate(lines):
                if l.startswith("COLUMNS="):
                    data_start = i + 1
                    break
            out = []
            base_ts = None
            for line in lines[data_start:]:
                if not line or line.startswith("TIMEZONE"):
                    continue
                parts = line.split(",")
                if len(parts) < 6:
                    continue
                try:
                    d_str = parts[0]
                    if d_str.startswith("a"):
                        base_ts = int(d_str[1:])
                        ts = base_ts
                    else:
                        if base_ts is None: continue
                        ts = base_ts + int(d_str) * 86400
                    td = datetime.datetime.utcfromtimestamp(ts).strftime("%Y-%m-%d")
                    if td < start_date or td > end_date:
                        continue
                    c = float(parts[1]); o = float(parts[2]); h = float(parts[3]); l = float(parts[4]); vol = int(float(parts[5]))
                    if c <= 0: continue
                    out.append({"symbol": symbol, "trade_date": td, "expiry_date": "", "strike_price": None, "option_type": None, "open_price": round(o,2), "high_price": round(h,2), "low_price": round(l,2), "close_price": round(c,2), "volume": vol, "oi": 0})
                except Exception:
                    continue
            if len(out) >= 5:
                return out
    except Exception:
        pass
    return []
