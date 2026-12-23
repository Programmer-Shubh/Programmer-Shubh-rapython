"""Single source of truth for per-contract option LTP.

Chain table and open-positions table MUST show the same price for the same
contract. Priority per (symbol, strike, CE/PE, expiry):
  1. Broker live quote keyed by the contract's EXACT instrument token
     (Fyers contract symbol via /api/v3/quotes or /api/v3/options-chain,
     Angel symboltoken via /quote/). One batched HTTP call per symbol.
     Never the underlying spot.
  2. Fresh-today DB close (same IST date only - never stale EOD).
  3. Black-Scholes model with CURRENT model_iv + real DTE from expiry
     (identical formula for chain and positions - no entry-IV pin, no
     neighbour-strike substitution).

Paper AND live orders price off THIS module (entry_price()), so a paper
trade and a live trade of the same contract can never drift apart - they
quote the same broker tick through the same slippage model.

Caches: TOKENS 6h (tokens are static identifiers, not prices);
PRICES 10s (rate-limit courtesy, never served as "live" beyond that).
Every network hop is guarded - any failure falls through to the next tier.
"""
import json
import time

_TOKEN_CACHE = {}   # key -> (ts, value); 6h
_TOKEN_TTL = 6 * 3600
_PRICE_CACHE = {}   # key -> (ts, ltp); 10s
_PRICE_TTL = 10
# Fyers Data Socket (WebSocket) se aaye REAL LTP - REST quote 429 se free.
_WS_LTP = {}        # fyers_symbol -> (ts, ltp)
_WS_QUOTE = {}      # fyers_symbol -> (ts, {ltp, bid, ask, depth})
_WS_SYMBOL_MAP = {}  # fyers_symbol -> {(strike, OPT): expiry_ymd}
_WS_TTL = 30       # 30s se purana WS tick stale maana jayega


def record_ws_ltp(fyers_symbol: str, ltp: float, ts=None):
    """WebSocket tick ko shared price cache me likho (paper + live ek hi tick)."""
    import time as _t
    try:
        if not fyers_symbol or float(ltp or 0) <= 0:
            return
        _ts = float(ts or _t.time())
        _fs = str(fyers_symbol)
        _WS_LTP[_fs] = (_ts, float(ltp))
        _old = _WS_QUOTE.get(_fs) or (0, {})
        _WS_QUOTE[_fs] = (_ts, {**(_old[1] or {}), "ltp": float(ltp)})
        import re as _re
        _m = _re.match(r"^[^:]+:([A-Z]+)", _fs)
        _sym = _m.group(1) if _m else ""
        for _key, _exp in (_WS_SYMBOL_MAP.get(_fs) or {}).items():
            _pk = f"{_sym}_{_key[0]}_{_key[1]}_{str(_exp)[:10]}"
            _PRICE_CACHE[_pk] = (_ts, float(ltp))
    except Exception:
        pass


def ws_ltp_for(symbol: str, contracts, expiry_ymd="") -> dict:
    """{(strike, OPT): ltp} jo WS se fresh aaya ho (network call nahi)."""
    import time as _t
    out = {}
    try:
        from core.services.symbol_resolver import _fyers_symbol as _fs
        now = _t.time()
        for key in (contracts or []):
            fs = _fs(symbol, expiry_ymd, float(key[0]), str(key[1]).upper())
            hit = _WS_LTP.get(fs)
            if hit and (now - float(hit[0])) < _WS_TTL and float(hit[1]) > 0:
                out[(float(key[0]), str(key[1]).upper())] = float(hit[1])
    except Exception:
        pass
    return out


def record_ws_quote(fyers_symbol: str, quote: dict, ts=None):
    """Full WS tick (ltp + bid/ask + depth) ko shared quote cache me likho."""
    import time as _t
    try:
        if not fyers_symbol or not isinstance(quote, dict):
            return
        _ts = float(ts or _t.time())
        ltp = float(quote.get("ltp") or 0)
        _fs = str(fyers_symbol)
        _WS_QUOTE[_fs] = (_ts, quote)
        if ltp > 0:
            record_ws_ltp(_fs, ltp, _ts)
    except Exception:
        pass


def ws_quote_for(symbol: str, contracts, expiry_ymd="") -> dict:
    """{(strike, OPT): {ltp,bid,ask,depth}} fresh WS quote (no network)."""
    import time as _t
    out = {}
    try:
        from core.services.symbol_resolver import _fyers_symbol as _fs
        now = _t.time()
        for key in (contracts or []):
            fs = _fs(symbol, expiry_ymd, float(key[0]), str(key[1]).upper())
            hit = _WS_QUOTE.get(fs)
            if hit and (now - float(hit[0])) < _WS_TTL and float(
                    (hit[1] or {}).get("ltp") or 0) > 0:
                out[(float(key[0]), str(key[1]).upper())] = hit[1]
    except Exception:
        pass
    return out


def ws_subscribable_symbols() -> list:
    """Chain ne jin contracts ko price kiya hai - unhe WS me subscribe karo."""
    return list(_WS_SYMBOL_MAP.keys())[:100]

_ANGEL_BASE = "https://apiconnect.angelone.in"


def _ist_today():
    from datetime import datetime, timedelta, timezone
    ist = timezone(timedelta(hours=5, minutes=30))
    return datetime.now(ist).strftime("%Y-%m-%d")


# Weekly expiry WEEKDAY rule (NSE 2025+ spec): NSE weeklies = Tuesday
# (weekday 1); BSE (SENSEX/BANKEX) = Thursday (weekday 3). Same rule as
# routes/broker._resolve_expiry - paper, live aur backtest sab ekahi rule.
def _is_index(symbol: str = "") -> bool:
    """Kya is symbol ke weekly (index-style) contracts hain.
    NIFTY/SENSEX/BANKEX par hi weeklies; BANKNIFTY/FINNIFTY/stocks MONTHLY."""
    try:
        from core.services.symbol_resolver import has_weekly_options
        return bool(has_weekly_options(symbol))
    except Exception:
        return str(symbol or "").upper().replace(" ", "") in (
            "NIFTY", "SENSEX", "BANKEX")


def _weekly_weekday(symbol: str = "") -> int:
    return 3 if str(symbol or "").upper().replace(" ", "") in ("SENSEX", "BANKEX") else 1


def next_weekly_on_or_after(symbol: str = "", from_ymd: str = "") -> str:
    """Pehla REAL weekly expiry date (>= from_ymd, exchange weekday).
    Fallback jab broker/NSE expiry list available na ho - phantom
    'today+7' (10-22 + 7 = 10-29 Thursday, jo kabhi expire hota hi nahi
    tha) ki jagah. Caller normally from_ymd=tomorrow bhejta hai."""
    try:
        import datetime as _dt
        base = str(from_ymd or _ist_today())[:10]
        d = _dt.datetime.strptime(base, "%Y-%m-%d").date()
        wd = _weekly_weekday(symbol)
        for _ in range(35):
            if d.weekday() == wd:
                return d.strftime("%Y-%m-%d")
            d += _dt.timedelta(days=1)
    except Exception:
        pass
    return ""


def _weekly_on_or_before(symbol: str = "", upto_ymd: str = "") -> str:
    """Pichla REAL weekly expiry (<= upto_ymd, exchange weekday)."""
    try:
        import datetime as _dt
        base = str(upto_ymd or _ist_today())[:10]
        d = _dt.datetime.strptime(base, "%Y-%m-%d").date()
        wd = _weekly_weekday(symbol)
        for _ in range(35):
            if d.weekday() == wd:
                return d.strftime("%Y-%m-%d")
            d -= _dt.timedelta(days=1)
    except Exception:
        pass
    return ""


def _snap_future_expiry(symbol: str, ymd: str) -> str:
    """Future explicit date jo REAL expiry nahi hai -> nearest real weekly
    expiry (same weekday, pehle/baad me jo zyada paas ho; barabar par
    pehle wali). Ye paper, live aur backtest ko ek hi contract par le
    aata hai - 10-29 (Thursday) jaisi ghayr-existent dates katam."""
    try:
        import datetime as _dt
        d = _dt.datetime.strptime(str(ymd or "")[:10], "%Y-%m-%d").date()
    except Exception:
        return str(ymd or "")
    wd = _weekly_weekday(symbol)
    txt = d.strftime("%Y-%m-%d")
    if d.weekday() == wd:
        return txt
    prev = _weekly_on_or_before(symbol, txt)
    nxt = next_weekly_on_or_after(symbol, txt)
    try:
        _d0 = _dt.datetime.strptime(txt, "%Y-%m-%d").date()
        opts = [(abs((_dt.datetime.strptime(x, "%Y-%m-%d").date() - _d0).days), i, x)
                for i, x in enumerate((prev, nxt)) if x]
        if not opts:
            return str(ymd)[:10]
        opts.sort()
        # tie -> earlier date (dono options me pehla index = prev)
        return opts[0][2]
    except Exception:
        return (prev or nxt) or str(ymd)[:10]


def resolve_weekly_expiry(symbol: str = "") -> str:
    """Next expiry YYYY-MM-DD shared by scanner suggestion AND order
    entry (pehle dono alag-alag expiry/DTE par price karte the - suggestion
    DTE=7 par >=20 dikhata, order real DTE=2 par <20 nikalta -> floor error).
    Priority: the CONNECTED BROKER's live expiry list (exactly the date a
    live order will be routed to - paper & live same contract), else the NSE
    map, else the REAL weekday rule (Tue NSE / Thu BSE). Phantom
    'today+7' fallback hata diya - 10-29 jaisi fake expiry par paper
    entries model-price par lagti thi aur backtest se door bhaagti thi.

    STOCK options: koi weekly expiry nahi - sirf monthly (last Tuesday).
    Yahi shared date paper, chain aur live order teeno use karte hain.
    Expiry ke DIN stock ka entry NEXT month (physically-settled block)."""
    try:
        from core.services.symbol_resolver import order_expiry, has_weekly_options, roll_two_days
        if not has_weekly_options(symbol):
            _se = order_expiry(symbol)
            if _se:
                return _se[:10]
    except Exception:
        pass
    try:
        from core.services.symbol_resolver import _nearest_on_or_after, roll_two_days
        _exps = _fyers_expiry_list()
        if _exps:
            _snap = _nearest_on_or_after(_exps)
            if _snap:
                # 2-DAY ROLL: within 2 days (or passed) -> next REAL expiry.
                return roll_two_days(symbol, _snap)
    except Exception:
        pass
    try:
        _ne, _nm = _nse_map((symbol or "").upper())
        try:
            from routes.strategies import _norm_exp as _nxnorm
            _ne = _nxnorm(_ne)
        except Exception:
            pass
        if _ne:
            from core.services.symbol_resolver import roll_two_days
            return roll_two_days(symbol, _ne)
    except Exception:
        pass
    try:
        import datetime as _dt
        from core.services.symbol_resolver import roll_two_days
        _tom = (_dt.datetime.strptime(_ist_today(), "%Y-%m-%d")
                + _dt.timedelta(days=1)).strftime("%Y-%m-%d")
        _base = next_weekly_on_or_after(symbol, _tom)
        return roll_two_days(symbol, _base) if _base else ""
    except Exception:
        return ""


def resolve_expiry_hint(symbol: str = "", hint: str = "") -> str:
    """Normalise ANY expiry hint to a concrete YYYY-MM-DD expiry date.

    'weekly' / '' / 'live' / 'today' -> the live weekly expiry (same date the
    live order routes to, so paper and live price the SAME contract).
    'monthly'                      -> last weekly expiry of the month.
    'YYYY-MM-DD'                   -> kept as-is (explicit date)."""
    h = str(hint or "").strip()
    try:
        if h and h[:10].count("-") == 2:
            import datetime as _dt
            _d = _dt.datetime.strptime(h[:10], "%Y-%m-%d").date()
            if _d >= _dt.datetime.strptime(_ist_today(), "%Y-%m-%d").date():
                # STOCK: koi bhi date -> us month ka REAL monthly expiry
                # (weekly weekday snap stock par invalid contract banata tha).
                if not _is_index(symbol):
                    from core.services.symbol_resolver import order_expiry
                    _se = order_expiry(symbol, _d.strftime("%Y-%m-%d"))
                    if _se:
                        return _se[:10]
                # Explicit date ka snap guard: date jo is symbol ki REAL
                # exchange expiry weekday par na ho (10-29 Thursday NIFTY ho
                # hi nahi sakta) -> nearest real weekly par le jao. Warna
                # phantom contract par broker/NSE quotes aate hi nahi aur
                # paper model-price par lag jata tha (backtest se gap).
                snapped = _snap_future_expiry(symbol, _d.strftime("%Y-%m-%d"))
                from core.services.symbol_resolver import roll_two_days
                return roll_two_days(symbol, snapped)
    except Exception:
        pass
    if h.lower().startswith("month"):
        if not _is_index(symbol):
            try:
                from core.services.symbol_resolver import order_expiry
                _se = order_expiry(symbol)
                if _se:
                    return _se[:10]
            except Exception:
                pass
        try:
            import calendar as _cal
            import datetime as _dt
            from core.services.symbol_resolver import roll_two_days
            _today = _dt.datetime.strptime(_ist_today(), "%Y-%m-%d").date()
            _wd = 3 if (symbol or "").upper() == "SENSEX" else 1
            _last = _dt.date(_today.year, _today.month, _cal.monthrange(_today.year, _today.month)[1])
            while _last.weekday() != _wd:
                _last -= _dt.timedelta(days=1)
            return roll_two_days(symbol, _last, monthly=True)
        except Exception:
            pass
    return resolve_weekly_expiry(symbol)


def dte_to_expiry(expiry_ymd: str, default: int = 7, cap: int = 45) -> int:
    """Real calendar days from NOW to expiry (min 1). Scanner suggestion aur
    order entry dono yahi DTE use karte hain - model premium identical."""
    try:
        import datetime as _dt
        _exp = str(expiry_ymd or "").strip()[:10]
        if _exp and "-" in _exp:
            _ed = _dt.datetime.strptime(_exp, "%Y-%m-%d")
            _diff = (_ed - _dt.datetime.now()).days
            if _diff > 30:
                return int(default)
            return max(1, min(int(cap), _diff))
    except Exception:
        pass
    return int(default)


def _real_token(tok):
    return bool(tok) and not str(tok).startswith(("SIM-", "ANG-"))


def _broker_cfg(name):
    try:
        from core.models.database import Database
        row = Database.get_instance().fetch_one(
            "SELECT setting_value FROM settings WHERE setting_key=?", [f"broker_{name}"]
        )
        if row and row.get("setting_value"):
            cfg = json.loads(row["setting_value"])
            if isinstance(cfg, dict):
                cfg = {k: (v.strip() if isinstance(v, str) else v) for k, v in cfg.items()}
                # DB wins (live truth); env only seeds keys the DB lacks.
                try:
                    import os
                    _seeds = {}
                    if name == "fyers":
                        for k, e in (("app_id", "RATRADE_FYERS_APP_ID"),
                                     ("secret", "RATRADE_FYERS_SECRET"),
                                     ("redirect_uri", "RATRADE_FYERS_REDIRECT_URI"),
                                     ("pin", "RATRADE_FYERS_PIN"),
                                     # Token/env fallback: redeploy ke baad DB row
                                     # se token gayab ho to WS/orders dead nahi
                                     # hote - env me token ho to wahi use hota hai
                                     # (DB value hamesha priority par rehti hai).
                                     ("access_token", "RATRADE_FYERS_ACCESS_TOKEN"),
                                     ("refresh_token", "RATRADE_FYERS_REFRESH_TOKEN"),
                                     ("fy_id", "RATRADE_FYERS_FY_ID"),
                                     ("totp_secret", "RATRADE_FYERS_TOTP_SECRET")):
                            if os.environ.get(e):
                                _seeds[k] = os.environ[e]
                    elif name == "angel":
                        for k, e in (("api_key", "ANGEL_API_KEY"), ("client_code", "ANGEL_CLIENT_CODE"),
                                     ("access_token", "ANGEL_ACCESS_TOKEN")):
                            if os.environ.get(e):
                                _seeds[k] = os.environ[e]
                    for k, v in _seeds.items():
                        if v and not cfg.get(k):
                            cfg[k] = v
                except Exception:
                    pass
                return cfg
    except Exception:
        pass
    return {}


# ---------------- Fyers: batch LTP (sync, best-effort) ----------------

def _fyers_auth():
    """(app_id, access_token) from the stored Fyers config, '' if not linked."""
    try:
        cfg = _broker_cfg("fyers") or {}
        app_id = str(cfg.get("app_id") or "").strip()
        token = str(cfg.get("access_token") or "").strip()
        if not app_id or not _real_token(token):
            return "", ""
        return app_id, token
    except Exception:
        return "", ""


def _fyers_headers(app_id, token):
    return {
        "Authorization": f"{app_id}:{token}" if app_id else token,
        "Content-Type": "application/json",
        # Cloudflare (Fyers data host) default python-requests UA ko 429/block
        # kar deta hai - browser UA zaroori hai, warna /data/quotes dead.
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
        "Accept": "application/json, text/plain, */*",
        "version": "3",
    }


def _fyers_underlying(symbol: str) -> str:
    """Fyers index instrument symbol (NSE:NIFTY50-INDEX etc) or stock EQ symbol."""
    try:
        from core.services.symbol_resolver import FYERS_UNDERLYING
        up = (symbol or "").upper()
        if up in FYERS_UNDERLYING:
            return FYERS_UNDERLYING[up]
        # Stocks: use Fyers EQ format (NSE:SYMBOL-EQ)
        if up and up not in ("NIFTY", "BANKNIFTY", "FINNIFTY", "SENSEX"):
            return f"NSE:{up}-EQ"
        return ""
    except Exception:
        return ""


def _fyers_expiry_param(expiry_ymd: str) -> str:
    """Fyers options-chain expiry param (dd-MMM-yyyy, e.g. 22-OCT-2026)."""
    try:
        import datetime as _dt
        d = _dt.datetime.strptime(str(expiry_ymd or "")[:10], "%Y-%m-%d").date()
        return d.strftime("%d-%b-%Y").upper()
    except Exception:
        return str(expiry_ymd or "")[:10]


def _fyers_expiry_list() -> list:
    """Live Fyers expiry list (YYYY-MM-DD), sync + best-effort.

    This is the SAME expiry the live order is routed to - so the paper trade
    and the live trade of a strategy hit the SAME contract (same LTP)."""
    app_id, token = _fyers_auth()
    if not app_id or not token:
        return []
    body = {}
    for _p in ("/api/v3/options-chain?symbol=NSE:NIFTY50-INDEX&strikecount=1",
               "/data/options-chain?symbol=NSE:NIFTY50-INDEX&strikecount=1"):
        body = _fyers_get(_p, app_id, token)
        if body:
            break
    if not body:
        return []
    data = body.get("data") or {}
    raw = data.get("expiryData") or data.get("expiry_dates") or []
    out = []
    import datetime as _dt
    for e in raw if isinstance(raw, list) else []:
        val = ""
        if isinstance(e, str):
            val = e
        elif isinstance(e, dict):
            for k in ("date", "expiry", "expiryDate"):
                if e.get(k):
                    val = str(e[k])
                    break
        if not val:
            continue
        for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d-%b-%Y", "%d-%B-%Y", "%d-%b-%y"):
            try:
                out.append(_dt.datetime.strptime(val[:10], fmt).strftime("%Y-%m-%d"))
                break
            except Exception:
                continue
    return sorted(set(out))


_FYERS_429_UNTIL = 0.0   # quota breaker: 429 ke baad 5 min tak quote/chain skip


def _fyers_get(path: str, app_id: str, token: str, timeout: int = 3,
               quota_guard: bool = True):
    """GET on Fyers v3 host. Returns parsed json dict or {}.

    FIX (18-12): 429 par 3 retries aur 4 chain paths x 3 quote paths - ek
    chain refresh me 20+ Fyers calls (har 8s me refresh) => 5000/day quota
    ghanto me khatam. Ab 429 = 5-min circuit breaker; us dauran quota
    bachane ke liye koi Fyers quote/chain call nahi (doosre tiers chalein).
    quota_guard=False sirf order-book LTP ke liye (alag endpoint, LIMIT ka
    source)."""
    import time as _tq
    # 429 breaker (5 min): WS primary price source hai, isliye REST quote par
    # short latch safe hai aur 5000/day quota ko burst se bachata hai.
    if quota_guard and _tq.time() < _FYERS_429_UNTIL:
        return {}
    # Central proactive rate-limit queue (per-sec/per-min/per-day + concurrency)
    import core.services.api_rate_limit as _rl
    _rl_cat = _rl.category_for("GET", path)
    if not _rl.acquire(_rl_cat, timeout=6.0):
        return {}
    try:
        import requests
        url = f"https://api-t1.fyers.in{path}"
        def _fetch():
            # Render ke rotating IP par Fyers quotes tab whitelisted IP se
            # aane chahiye — broker_fyers order path proxy use karta tha,
            # UI quote path sidha requests.get se chala jata tha (blank live).
            try:
                from core.services.egress_proxy import sync_request as _sreq
                _r = _sreq("GET", url, headers=_fyers_headers(app_id, token),
                           timeout=timeout)
                if getattr(_r, "status_code", 0) == 200:
                    return _r
            except Exception:
                pass
            return requests.get(url, headers=_fyers_headers(app_id, token),
                                timeout=timeout)
        r = _fetch()
        if getattr(r, "status_code", 0) == 429:
            # Egress proxy (snipy free) 429 deta hai to DIRECT Fyers try karo -
            # warna pricer model fallback par chala jata hai aur paper price
            # broker LTP se alag dikhta hai (user report 21-Dec). quote-debug
            # direct requests.get se isi LTP ko successfully padhta hai.
            try:
                _rd = requests.get(url, headers=_fyers_headers(app_id, token),
                                   timeout=timeout)
                if getattr(_rd, "status_code", 0) == 200:
                    r = _rd
            except Exception:
                pass
        if getattr(r, "status_code", 0) == 429:
            # Direct bhi 429 = quota/WAF: Retry-After follow + frequency half,
            # 5 min REST breaker. WS ticks aur signal parity chalte rahenge.
            _ra = getattr(r, "headers", {}).get("Retry-After") or getattr(
                r, "headers", {}).get("retry-after")
            _rl.on_429(_rl_cat, _ra)
            if quota_guard:
                _FYERS_429_UNTIL = _tq.time() + max(300.0, float(_ra or 0))
            return {}
        if getattr(r, "status_code", 0) != 200:
            return {}
        body = r.json() or {}
    except Exception:
        return {}
    finally:
        _rl.release(_rl_cat)
    if not isinstance(body, dict):
        return {}
    s = str(body.get("s") or "").strip().lower()
    if s and s not in ("ok", "success"):
        return {}
    return body


def _fyers_chain_ltp(symbol, expiry_ymd, contracts):
    """{(strike, OPT): ltp} from ONE Fyers options-chain call (index underlyings)."""
    res = {}
    try:
        app_id, token = _fyers_auth()
        if not app_id or not token:
            return res
        under = _fyers_underlying(symbol)
        if not under:
            return res
        exp = _fyers_expiry_param(expiry_ymd)
        body = {}
        for _p in (f"/api/v3/options-chain?symbol={under}&strikecount=100&expiry={exp}",
                   f"/data/options-chain?symbol={under}&strikecount=100&expiry={exp}"):
            body = _fyers_get(_p, app_id, token)
            if body:
                break
        if not body:
            return res
        data = body.get("data") or {}
        records = data.get("records") or {}
        rows = records.get("data") if isinstance(records, dict) else records
        want = {(float(s), "CE" if str(o).upper().startswith("C") else "PE")
                for s, o in (contracts or [])}
        for row in (rows if isinstance(rows, list) else []):
            if not isinstance(row, dict):
                continue
            try:
                strike = float(row.get("strikePrice", row.get("strike_price", 0)) or 0)
            except Exception:
                continue
            if strike <= 0:
                continue
            for opt in ("CE", "PE"):
                key = (strike, opt)
                if key not in want or key in res:
                    continue
                leg = row.get(opt) or row.get(opt.lower()) or {}
                if not isinstance(leg, dict):
                    continue
                for f in ("lastPrice", "last_price", "ltp", "LTP"):
                    try:
                        v = float(leg.get(f, 0) or 0)
                    except Exception:
                        v = 0
                    if v > 0:
                        res[key] = v
                        break
    except Exception:
        pass
    return res


def _fyers_orderbook_ltp(symbol, contracts, expiry_ymd):
    """{(strike, OPT): LTP} from Fyers ORDER BOOK field 'lp'.

    Ye ALAG endpoint (/api/v3/orders) hai - quote API (/data/quotes) jab
    Standard-plan 5000/day limit se 429 de, tab bhi yahi real LTP milta
    hai jo Fyers UI order book me 'LTP' column me dikhta hai. Isi se live
    LIMIT banta hai taaki broker ki 10% price-protection band na lage.
    """
    res = {}
    try:
        app_id, token = _fyers_auth()
        if not app_id or not token:
            return res
        from core.services.symbol_resolver import _fyers_symbol as _fsym
        want = {}
        for s, o in (contracts or []):
            try:
                _k = (float(s), str(o).upper())
                want[_fsym(symbol, expiry_ymd, _k[0], _k[1])] = _k
            except Exception:
                pass
        if not want:
            return res
        # Sync _fyers_get egress-proxy se 429 ho jata hai; ASYNC Fyers client
        # (jo /api/broker/orders bhi use karta hai) reliably order book padhta
        # hai - wahi LTP Fyers UI dikhata hai. Sync + async dono contexts ke
        # liye safe runner.
        import asyncio as _ao
        from routes.broker import _fyers_client as _fc
        import concurrent.futures as _cf

        async def _getob():
            return await _ao.wait_for(
                _fc(_broker_cfg("fyers") or {}).get_order_book(), timeout=6.0)

        def _runob():
            return _ao.run(_getob())

        try:
            _ao.get_running_loop()
            _ex = _cf.ThreadPoolExecutor(max_workers=1)
            try:
                body = _ex.submit(_runob).result(timeout=8.0)
            finally:
                _ex.shutdown(wait=False, cancel_futures=True)
        except RuntimeError:
            body = _runob()
        rows = ((body or {}).get("data") or {}).get("orderBook") or []
        for row in (rows if isinstance(rows, list) else []):
            if not isinstance(row, dict):
                continue
            _k = want.get(str(row.get("symbol") or ""))
            if not _k:
                continue
            for _f in ("lp", "ltp", "lastPrice"):
                try:
                    _v = float(row.get(_f, 0) or 0)
                except Exception:
                    _v = 0
                if _v > 0:
                    res[_k] = _v
                    break
    except Exception:
        pass
    return res


_FYERS_QUOTE_BASES = ("/data/quotes?symbols=", "/api/v3/quotes?symbols=",
                      "/api/v2/quotes?symbols=")


def _fyers_quotes_raw(symbols_csv: str, app_id: str = "", token: str = ""):
    """Fyers quote call with host-path fallback.

    MARKET DATA v3 Fyers par `/data/quotes` par hai; `/api/v3/quotes` 404
    deta hai. Isi 404 ki wajah se stock options ka koi quote tier kaam nahi
    kar raha tha -> shared pricer MODEL (floor Rs 1.5) par chala jata tha
    aur live LIMIT Rs 1.65 banta tha (asli premium Rs 40+)."""
    if not app_id or not token:
        app_id, token = _fyers_auth()
    if not app_id or not token:
        return {}
    # Pehla path (/data/quotes) hi sahi jawab deta hai; baaki 404/429 hain -
    # unhe try karne se chain 60s+ latak jati thi.
    return _fyers_get(_FYERS_QUOTE_BASES[0] + symbols_csv, app_id, token)


def _fy_quote_rows(body):
    """Fyers quote response ko normalise karo -> {symbol: node}.

    Fyers v3 ACTUAL shape: {"d": [{"n": "NSE:X", "v": {...}, "s": "ok"}]}.
    Purana/alt shape: {"data": {"NSE:X": {...}}}. Dono support - pehle sirf
    `data` padha jata tha, isliye har stock-option quote "empty" aata tha
    aur pricer model floor (Rs 1.5) par chala jata tha."""
    out = {}
    if not isinstance(body, dict):
        return out
    data = body.get("data")
    if isinstance(data, dict):
        for k, v in data.items():
            if isinstance(v, dict):
                out[str(k)] = v
    rows = body.get("d")
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict):
                continue
            name = row.get("n") or row.get("symbol") or row.get("name")
            node = row.get("v") or row.get("values") or row.get("data")
            if name and isinstance(node, dict):
                out[str(name)] = node
    return out


_TOPBOOK_CACHE = {}
_TOPBOOK_TTL = 5.0


def top_of_book(symbol, strike, option_type, expiry_ymd):
    """Fyers top-of-book: {"ltp": x, "bid": b, "ask": a} ya {} (best-effort).

    Live order ka DEPTH-BASED cross price (BUY=best ask, SELL=best bid) isi
    se banta hai - plan Step-3. 5s cache: IOC retry loop same quote use
    kare, fyers API par 429 na aaye."""
    try:
        from core.services.symbol_resolver import _fyers_symbol as _fsym
        fs = _fsym(symbol, expiry_ymd, float(strike),
                   "CE" if str(option_type or "CE").upper().startswith("C") else "PE")
    except Exception:
        return {}
    if not fs:
        return {}
    hit = _TOPBOOK_CACHE.get(fs)
    now = time.time()
    if hit and now - hit[0] < _TOPBOOK_TTL:
        return hit[1]
    out = {}
    try:
        app_id, token = _fyers_auth()
        if app_id and token:
            body = _fyers_quotes_raw(fs, app_id, token)
            node = _fy_quote_rows(body).get(fs) or {}
            if isinstance(node, dict):
                for f in ("lp", "last_price", "lastPrice", "ltp"):
                    try:
                        v = float(node.get(f, 0) or 0)
                    except Exception:
                        v = 0
                    if v > 0:
                        out["ltp"] = v
                        break
                for f in ("bid", "bid_price", "bidPrice"):
                    try:
                        v = float(node.get(f, 0) or 0)
                    except Exception:
                        v = 0
                    if v > 0 and out.get("ltp") and v <= out["ltp"] * 3.0 + 0.5:
                        out["bid"] = v
                        break
                for f in ("ask", "ask_price", "askPrice"):
                    try:
                        v = float(node.get(f, 0) or 0)
                    except Exception:
                        v = 0
                    if v > 0 and out.get("ltp") and v <= out["ltp"] * 3.0 + 0.5:
                        out["ask"] = v
                        break
    except Exception:
        return {}
    _TOPBOOK_CACHE[fs] = (now, out)
    return out


def _fyers_quote_ltp(symbol, expiry_ymd, contracts):
    """{(strike, OPT): ltp} from Fyers /quotes for the EXACT contract symbols
    (works for stock options too, where no index chain exists)."""
    res = {}
    try:
        app_id, token = _fyers_auth()
        if not app_id or not token:
            return res
        from core.services.symbol_resolver import _fyers_symbol as _fsym
        syms = {}
        for (strike, opt) in (contracts or []):
            try:
                fs = _fsym(symbol, expiry_ymd, float(strike), opt)
            except Exception:
                continue
            if fs:
                syms[fs] = (float(strike), opt)
        if not syms:
            return res
        keys = list(syms.keys())
        for _i in range(0, len(keys), 10):          # chunked (URL length safe)
            chunk = keys[_i:_i + 10]
            body = {}
            for _try in range(2):                   # 429 par ek retry + gap
                body = _fyers_quotes_raw(",".join(chunk), app_id, token)
                if _fy_quote_rows(body):
                    break
                try:
                    import time as _t2
                    _t2.sleep(0.6)
                except Exception:
                    pass
            quotes = _fy_quote_rows(body)
            if not quotes:
                continue
            for fs, key in syms.items():
                node = quotes.get(fs) or quotes.get(fs.replace("NSE:", "")) or {}
                if not isinstance(node, dict):
                    continue
                _lp = 0.0
                for f in ("lp", "last_price", "lastPrice", "ltp", "LTP"):
                    try:
                        v = float(node.get(f, 0) or 0)
                    except Exception:
                        v = 0
                    if v > 0:
                        _lp = v
                        break
                if _lp <= 0:
                    continue
                # ---- STALE-QUOTE GUARD (11-Nov-2026 bug) --------------
                # Fyers lp "last traded price" hai - thin contract me wo
                # MINUTE/HOURS purana ho sakta hai (ya pichle din ka close).
                # Aaj NIFTY 25200 CE: low_price 202.3 tha par app ne entry
                # 175 par lagai (kabhi trade nahi hua) -> turant "+42% target
                # profit" fake. Ab: lp aaj ke traded range (low/high) ke
                # BAHAR ho to stale maankar ignore (next tier par jao);
                # aur volume 0 + lp == prev_close = "aaj koi trade hi nahi".
                try:
                    _lo = float(node.get("low_price", 0) or 0)
                    _hi = float(node.get("high_price", 0) or 0)
                    _pc = float(node.get("prev_close_price", 0) or 0)
                    _vol = float(node.get("volume", 0) or 0)
                    _atp = float(node.get("atp", 0) or 0)
                    _stale = False
                    if _lo > 0 and _lp < _lo - 0.05:
                        _stale = True
                    elif _hi > 0 and _lp > _hi + 0.05:
                        _stale = True
                    elif _vol <= 0 and _pc > 0 and abs(_lp - _pc) < 0.05:
                        _stale = True
                    elif _vol <= 0 and _atp > 0 and abs(_lp - _atp) > 0.05:
                        _stale = True
                    if _stale:
                        # Stale lp = usable price nahi. Agar atp (average
                        # traded) range ke andar hai to woh use karo, warna
                        # is contract ko tier se hata do (model/chain par).
                        _use = 0.0
                        if _atp > 0 and (_lo <= 0 or _atp >= _lo - 0.05) and (_hi <= 0 or _atp <= _hi + 0.05):
                            _use = _atp
                        if _use > 0:
                            res[key] = _use
                        continue
                except Exception:
                    pass
                res[key] = _lp
            try:
                import time as _t3
                _t3.sleep(0.35)                     # burst protection (Cloudflare 429)
            except Exception:
                pass
    except Exception:
        pass
    return res


# ---------------- Angel: token resolve + batch LTP (sync, best-effort) ----------------

def _angel_tsym(symbol, expiry_ymd, strike, opt):
    try:
        from core.services.broker_angel_live import angel_tsym as _ts
        return _ts(symbol, expiry_ymd, strike, opt)
    except Exception:
        return ""


def _angel_batch_ltp(symbol, contracts, expiry_ymd):
    """contracts: [(strike, OPT)]. Returns {(strike, OPT): ltp}."""
    res = {}
    try:
        import requests
        cfg = _broker_cfg("angel")
        jwt = str(cfg.get("access_token") or cfg.get("jwt") or "")
        api_key = str(cfg.get("api_key", "") or "")
        if not _real_token(jwt) or not api_key:
            return res
        sym = (symbol or "").upper()
        want = {}
        for strike, opt in contracts:
            tsym = _angel_tsym(sym, expiry_ymd, strike, opt)
            if tsym:
                want[tsym] = (float(strike), opt)
        if not want:
            return res
        H = {"Content-Type": "application/json", "Accept": "application/json",
             "X-UserType": "USER", "X-SourceID": "WEB",
             "X-ClientLocalIP": "127.0.0.1", "X-ClientPublicIP": "127.0.0.1",
             "X-MACAddress": "00:00:00:00:00:00",
             "X-PrivateKey": api_key, "Authorization": f"Bearer {jwt}"}
        tokens = []
        for tsym, (strike, opt) in want.items():
            ckey = f"angel_tok_{tsym}"
            hit = _TOKEN_CACHE.get(ckey)
            if hit and time.time() - hit[0] < _TOKEN_TTL and hit[1]:
                tokens.append((tsym, hit[1], strike, opt))
                continue
            try:
                r = requests.post(_ANGEL_BASE + "/rest/secure/angelbroking/order/v1/searchScrip",
                                  headers=H, json={"exchange": "NFO", "searchscrip": tsym}, timeout=6)
                body = r.json() if r.status_code == 200 else {}
                items = (body.get("data") or []) if isinstance(body, dict) else []
                tok = ""
                for it in items if isinstance(items, list) else []:
                    if isinstance(it, dict) and str(it.get("tradingsymbol", "")).upper() == tsym and it.get("symboltoken"):
                        tok = str(it["symboltoken"])
                        break
                if tok:
                    _TOKEN_CACHE[ckey] = (time.time(), tok)
                    tokens.append((tsym, tok, strike, opt))
            except Exception:
                continue
        if not tokens:
            return res
        try:
            r = requests.post(_ANGEL_BASE + "/rest/secure/angelbroking/market/v1/quote/",
                              headers=H,
                              json={"mode": "LTP", "exchangeTokens": {"NFO": [t[1] for t in tokens]}},
                              timeout=8)
            body = r.json() if r.status_code == 200 else {}
        except Exception:
            return res
        data = (body.get("data") or {}) if isinstance(body, dict) else {}
        fetched = data.get("fetched") or []
        by_tok = {(t[1]): (t[2], t[3]) for t in tokens}
        for it in fetched if isinstance(fetched, list) else []:
            if not isinstance(it, dict):
                continue
            key = by_tok.get(str(it.get("symbolToken") or it.get("symboltoken") or ""))
            if not key:
                continue
            try:
                v = float(it.get("ltp") or it.get("lastTradedPrice") or 0)
            except Exception:
                v = 0
            if v > 0:
                res[key] = v
    except Exception:
        pass
    return res


# ---------------- shared fallback: fresh DB -> model ----------------

def _fallback_ltp(symbol, strike, option_type, expiry_ymd, with_source=False):
    """Fresh-today DB close -> Black-Scholes model.

    with_source=True returns (ltp, source) where source is
    'db-close' | 'model' (never None when a price was found)."""
    sym = (symbol or "").upper()
    try:
        strike_f = float(strike)
    except Exception:
        return (None, "none") if with_source else None
    # Fresh-today DB close only (same IST date; stale EOD never served as live)
    try:
        from core.models.database import Database
        db = Database.get_instance()
        row = db.fetch_one(
            "SELECT close_price FROM bhavcopy_data WHERE symbol=? AND strike_price=? AND option_type=? "
            "AND trade_date=?",
            [sym, strike_f, option_type, _ist_today()],
        )
        if row and row.get("close_price") and float(row["close_price"]) > 0:
            return (float(row["close_price"]), "db-close") if with_source else float(row["close_price"])
    except Exception:
        pass
    # NO synthetic/Black-Scholes premium (user rule): backtest uses real ticks
    # / bhavcopy only and REFUSES a trade when the exact contract has no real
    # print. Paper/live must follow the same rule or BT != paper P&L. If the
    # broker quote and fresh-today DB close are both unavailable, return None
    # so the caller skips the order instead of filling on a modeled number.
    return (None, "none") if with_source else None


# ---------------- Tier 0: NSE full-chain map (local only, expiry-matched) ----------------

def _nse_map(symbol):
    """(expiry_ymd, {(strike, OPT): ltp}) from one NSE fetch. Cached 10s.
    Returns ('', {}) on cloud (NSE IP-blocked) or any failure."""
    sym = (symbol or "").upper()
    ck = f"nse_map_{sym}"
    now = time.time()
    hit = _PRICE_CACHE.get(ck)
    if hit and now - hit[0] < _PRICE_TTL:
        return hit[1]
    out = ("", {})
    try:
        from core.services.nse_client import is_cloud as _is_cloud, nse_fetch_option_chain_v3
        if _is_cloud():
            return out
        nse = nse_fetch_option_chain_v3(sym, timeout=6)
        if nse and nse.get("rows"):
            m = {}
            for r in nse["rows"]:
                try:
                    s = float(r.get("strike", 0) or 0)
                except Exception:
                    continue
                for opt, k in (("CE", "ce_ltp"), ("PE", "pe_ltp")):
                    try:
                        v = float(r.get(k, 0) or 0)
                    except Exception:
                        v = 0
                    if v > 0:
                        m[(s, opt)] = v
            out = (str(nse.get("expiry", ""))[:10], m)
    except Exception:
        pass
    _PRICE_CACHE[ck] = (now, out)
    return out


# ---------------- public API ----------------

def get_contract_ltps(symbol, contracts, expiry_ymd="", fresh=False, sources=None,
                      ws_only=False):
    """Batch: contracts=[(strike, OPT)]. Returns {(strike, OPT): ltp} for hits.
    Tier 1 broker-token quotes, Tier 2/3 shared fallback per missing contract.
    fresh=True skips the 10s price-cache READ (open positions always want the
    live tick; cache is still written).
    sources: optional dict - filled with the tier that produced each price
    ('broker-quote' | 'nse-chain' | 'db-close' | 'model' | 'cache')."""
    sym = (symbol or "").upper()
    # HEAL (27-10-2026): stock/BANKNIFTY (non-weekly) par purane records me
    # phantom weekly dates thi (BANKNIFTY 2026-11-03 - contract exist hi nahi
    # karta, quote khali). Us month ke REAL monthly expiry par map hote hai
    # (26NOV symbol) -> OPEN paper positions ke current price bhi aaj se
    # real broker quote se.
    try:
        from core.services.symbol_resolver import stock_monthly_expiry, has_weekly_options
        if not has_weekly_options(sym):
            expiry_ymd = stock_monthly_expiry(sym, expiry_ymd) or expiry_ymd
    except Exception:
        pass
    norm = []
    for s, o in (contracts or []):
        try:
            norm.append((float(s), "CE" if str(o or "CE").upper().startswith("C") else "PE"))
        except Exception:
            continue
    if not norm:
        return {}
    # WS (Fyers Data Socket) me ye contracts register karo taaki aane wale
    # ticks unki LTP ban jayein (REST quote quota se free).
    try:
        from core.services.symbol_resolver import _fyers_symbol as _fsreg
        for key in norm:
            _fs = _fsreg(sym, str(expiry_ymd or "")[:10], key[0], key[1])
            _WS_SYMBOL_MAP.setdefault(_fs, {})[key] = str(expiry_ymd or "")[:10]
        if len(_WS_SYMBOL_MAP) > 300:
            _WS_SYMBOL_MAP.clear()
    except Exception:
        pass
    # Fresh price cache first (10s) - skipped when fresh=True.
    # WS tick sabse pehle (fresh=True par bhi) - real broker LTP, 429 se free.
    out = {}
    missing = []
    now = time.time()
    _wsmap = ws_ltp_for(sym, norm, expiry_ymd)
    for key in norm:
        pk = f"{sym}_{key[0]}_{key[1]}_{str(expiry_ymd or '')[:10]}"
        if key in _wsmap and float(_wsmap[key]) > 0:
            out[key] = float(_wsmap[key])
            if sources is not None:
                sources[key] = "fyers-ws"
            continue
        hit = None if fresh else _PRICE_CACHE.get(pk)
        if hit and now - hit[0] < _PRICE_TTL:
            out[key] = hit[1]
            if sources is not None:
                sources[key] = "cache"
        else:
            missing.append(key)
    if missing and not ws_only:
        live = {}
        _tier = {}          # key -> source tier
        # HARD TIME BUDGET: cloud par chain endpoint ko 12s se zyada hang na
        # hone do. Har slow tier se pehle budget check — over ho to baki tiers
        # skip aur model fallback se turant chain return. (Pehle 4× network
        # tiers × retries = 60s+ → option chain timeout.)
        _budget_start = time.time()
        _BUDGET_S = 30.0   # 12s me order-book tier skip ho jata tha -> stale tick
        def _over():
            return (time.time() - _budget_start) > _BUDGET_S
        # Tier FAST: Fyers order-book LTP ('lp') sabse pehle. Non-blocking
        # async runner (8s cap) - quote/chain 429 me 60s+ latakte hain aur
        # budget khatam kar dete hain -> paper stale tick dikhta tha.
        try:
            if missing and not _over():
                _obm = _fyers_orderbook_ltp(sym, list(missing), expiry_ymd)
                for _k, _v in _obm.items():
                    live[_k] = float(_v)
                    _tier[_k] = "order-book"
        except Exception:
            pass
        # Tier 0: NSE chain map, ONLY when its expiry == requested expiry
        # (a weekly LTP must never price a monthly contract).
        try:
            _nexp, _nmap = _nse_map(sym)
            if _nmap and _nexp and str(expiry_ymd or "")[:10] == _nexp:
                for key in missing:
                    if key in _nmap:
                        live[key] = _nmap[key]
                        _tier[key] = "nse-chain"
        except Exception:
            pass
        # Tier 1a: Fyers broker quote (exact contract LTP). Paper AND live
        # both read this tier, so a paper trade and a live trade of the same
        # contract land on the SAME price.
        try:
            _need = [k for k in missing if k not in live]
            # QUOTE PEHLE (21-Dec fix): chain endpoint 4 paths try karta hai
            # aur 12s budget kharch ho jata hai - quote tier skip ho kar
            # paper model price par chala jata tha. Seedha quote (1 call)
            # pehle, rehte contracts ke liye chain baad me.
            if _need and not _over():
                _fq = _fyers_quote_ltp(sym, expiry_ymd, _need)
                for _k, _v in _fq.items():
                    live[_k] = _v
                    _tier[_k] = "broker-quote"
            _need2 = [k for k in _need if k not in live]
            if _need2 and not _over():
                _fc = _fyers_chain_ltp(sym, expiry_ymd, _need2)
                for _k, _v in _fc.items():
                    live[_k] = _v
                    _tier[_k] = "broker-quote"
        except Exception:
            pass
        # Tier 1c: NSE live option chain (index options) - real LTP bina
        # kisi broker data-subscription ke. FAST PATH: NSE chain ek hi baar
        # fetch karo (poora chain map) aur sab contracts usse price karo —
        # pehle har contract ke liye alag fetch (8 × slow network) hota tha
        # jo cloud par option-chain endpoint ko timeout karta tha.
        try:
            _nse_missing = [k for k in missing if k not in live]
            if _nse_missing and not _over():
                from core.services.free_data import fetch_nse_option_chain as _fnc
                _nmap_all = _fnc(sym) or {}
                _emap = _nmap_all.get(str(expiry_ymd)[:10]) or {}
                if _emap:
                    for _k in _nse_missing:
                        _row = _emap.get(float(_k[0])) or _emap.get(int(_k[0])) or {}
                        _v = _row.get(_k[1], 0)
                        if _v and float(_v) > 0:
                            live[_k] = float(_v)
                            _tier[_k] = "nse-chain"
        except Exception:
            pass
        # Tier 1b: Angel token batch (anything with NFO symbol)
        try:
            still = [k for k in missing if k not in live]
            if still and not _over():
                _ab = _angel_batch_ltp(sym, still, expiry_ymd)
                for _k, _v in _ab.items():
                    live[_k] = _v
                    _tier[_k] = "broker-quote"
        except Exception:
            pass
        for key in missing:
            if key in live and live[key] and float(live[key]) > 0:
                out[key] = round(float(live[key]), 2)
                if sources is not None:
                    sources[key] = _tier.get(key, "broker-quote")
            else:
                fb, fsrc = _fallback_ltp(sym, key[0], key[1], expiry_ymd, with_source=True)
                if fb and float(fb) > 0:
                    out[key] = round(float(fb), 2)
                    if sources is not None:
                        sources[key] = fsrc or "model"
        # Stamp price cache. MODEL/floor values kabhi stamp nahi hote (user
        # rule 27-10: model Rs 1.5 ko 10s tak "live" bana kar chain/positions
        # me dikhana galat hai) - agli call asli quote dobara try karegi.
        for key, val in out.items():
            if key in missing:
                _src_k = (sources or {}).get(key, "")
                if _src_k == "model":
                    continue
                pk = f"{sym}_{key[0]}_{key[1]}_{str(expiry_ymd or '')[:10]}"
                _PRICE_CACHE[pk] = (now, val)
    return out


def get_contract_ltp(symbol, strike, option_type, expiry_ymd="", fresh=False):
    """Single-contract wrapper. Returns float or None."""
    try:
        res = get_contract_ltps(symbol, [(strike, option_type)], expiry_ymd, fresh=fresh)
        for v in res.values():
            return float(v)
    except Exception:
        pass
    return None


# ---------------- Shared entry price (paper == live) ----------------

def entry_price(symbol, strike, option_type, expiry_ymd, side="BUY",
                fresh=True, apply_slippage=True):
    """THE single entry-price function for BOTH paper and live orders.

    Returns (price, source):
      price  - rounded fill price (LTP + slippage, same slippage model for
               paper and live so the two never drift apart)
      source - 'broker-quote' | 'model' | 'none'

    Paper (routes/option_chain.place_trade) and live
    (routes/broker.place_live_order) BOTH call this - same contract, same
    moment-ish tick, same slippage = same price on paper and on the
    exchange feed.
    """
    try:
        from core.services.transaction_costs import TransactionCosts
    except Exception:
        TransactionCosts = None
    ltp = 0.0
    src = "none"
    try:
        _srcs = {}
        _res = get_contract_ltps(symbol, [(strike, option_type)], expiry_ymd,
                                 fresh=fresh, sources=_srcs)
        for _v in _res.values():
            ltp = float(_v)
            break
        for _k, _v in _srcs.items():
            src = _v
            break
    except Exception:
        ltp = 0.0
    if ltp <= 0:
        src = "none"
    if ltp <= 0:
        # Model fallback (DB close -> Black-Scholes) - same numbers the chain
        # table shows, so paper/live still agree with each other.
        fb = _fallback_ltp((symbol or "").upper(), strike, option_type, expiry_ymd)
        if fb and float(fb) > 0:
            ltp = float(fb)
            src = "model"
    if ltp <= 0:
        return 0.0, "none"
    price = ltp
    if apply_slippage and TransactionCosts is not None:
        try:
            price = float(TransactionCosts.apply_fill_slippage(
                ltp, str(side or "BUY").upper(), is_live=True))
        except Exception:
            price = ltp
    return round(float(price), 2), src


def price_source_detail(symbol, strike, option_type, expiry_ymd, fresh=True):
    """Human-readable origin of the current price (UI diagnostics).
    source: broker-quote | nse-chain | db-close | model | cache | none

    fresh=False = 10s cache pehle (live order preview ke liye: cache bhi real
    broker quote hi hai, aur rate-limited fresh call fail hone par bhi
    price aur limit ek hi number par rehte hain)."""
    try:
        _srcs = {}
        _res = get_contract_ltps(symbol, [(strike, option_type)], expiry_ymd,
                                 fresh=fresh, sources=_srcs)
        ltp = None
        for _v in _res.values():
            ltp = float(_v)
            break
        src = "none"
        for _v in _srcs.values():
            src = _v
            break
        if ltp and float(ltp) > 0:
            return {"ltp": round(float(ltp), 2), "source": src}
    except Exception:
        pass
    try:
        fb, fsrc = _fallback_ltp((symbol or "").upper(), strike, option_type,
                                 expiry_ymd, with_source=True)
    except Exception:
        fb, fsrc = None, "none"
    if fb and float(fb) > 0:
        return {"ltp": round(float(fb), 2), "source": fsrc or "model"}
    return {"ltp": None, "source": "none"}
