import time
from fastapi import APIRouter
from pydantic import BaseModel
from typing import Optional
from core.models.bhavcopy_model import BhavcopyModel
from core.models.trade_model import TradeModel
from core.services.live_market_data import LiveMarketData
from core.services.transaction_costs import TransactionCosts
from utils.helpers import get_lot_size, get_strike_step, align_strike_price, black_scholes, model_premium, sltp_unit

router = APIRouter()


class TradeRequest(BaseModel):
    symbol: str
    option_type: str
    strike: float
    expiry: str
    date: str
    transaction_type: str
    quantity: int = 1
    stop_loss: float = 500.0
    take_profit: float = 1000.0
    sl_unit: str = "rs"
    tp_unit: str = "rs"
    trade_type: str = "intraday"
    strategy_id: int = 0
    # Single fresh LTP shared with LIVE leg of the same strategy signal.
    execution_ltp: float = 0.0


@router.get("/dates/{symbol}")
def get_dates(symbol: str):
    bhav = BhavcopyModel()
    return {"dates": bhav.get_dates(symbol)[:30]}


@router.get("/symbols")
def get_symbols():
    bhav = BhavcopyModel()
    db_symbols = bhav.get_symbols()
    # Full F&O master list - ensure all F&O stocks+indices appear even if DB has only 7.
    # Non-F&O names (GOLDBEES/SILVERBEES ETFs) are EXCLUDED everywhere:
    # options don't exist on them (is_optionable block would refuse anyway).
    master = ['NIFTY','BANKNIFTY','FINNIFTY','MIDCPNIFTY','SENSEX','RELIANCE','HDFCBANK','ICICIBANK','TCS','INFY','ITC','SBIN','AXISBANK','KOTAKBANK','LT','HINDUNILVR','BHARTIARTL','M&M','MARUTI','BAJFINANCE','WIPRO','ONGC','SUNPHARMA','ULTRACEMCO','NTPC','POWERGRID','TATAMOTORS','TATASTEEL','HCLTECH','JSWSTEEL','COALINDIA','DRREDDY','CIPLA','ADANIENT','SBILIFE','BPCL','GRASIM','TECHM','DIVISLAB','EICHERMOT','BRITANNIA','HINDALCO','VEDL','INDUSINDBK','SHREECEM','NESTLEIND','BAJAJFINSV','HEROMOTOCO','APOLLOHOSP','UPL']
    try:
        from utils.helpers import is_optionable as _isopt
        symbols = [s for s in master if _isopt(s)]
        for s in (db_symbols or []):
            if s not in symbols and _isopt(s):
                symbols.append(s)
    except Exception:
        symbols = master.copy()
        for s in (db_symbols or []):
            if s not in symbols:
                symbols.append(s)
    return {"symbols": symbols}


_OTM_CACHE = {"ts": 0, "min_premium": None, "result": None}


EXCLUDE_SYMBOLS = {"NIFTYNXT50", "NIFTYFPI"}  # DB me rows hain par NSE derivatives nahi
OTM_FILTER_DTE = 28  # monthly expiry basis: positional traders ka instrument;
# weekly par far-OTM me time-value nahi bachta isliye sirf ~22 pass hote the


@router.get("/symbols-otm")
def symbols_otm(min_premium: float = 20.0, otm_to: int = 6, dte: int = 28):
    """Symbol filter: sirf wahi F&O symbols jinke OTM 1..otm_to (CE upar +
    PE neeche) ka model premium >= min_premium ho. dte=7 weekly (next-week),
    dte=28 monthly. DB spot (+live fallback) + local model, 15-min cache."""
    import time as _t
    try:
        min_premium = float(min_premium or 20.0)
    except Exception:
        min_premium = 20.0
    try:
        otm_to = max(1, min(int(otm_to or 6), 6))
    except Exception:
        otm_to = 6
    try:
        dte = int(dte or 28)
        if dte not in (7, 14, 28):
            dte = 28
    except Exception:
        dte = 28
    try:
        if (_t.time() - _OTM_CACHE.get("ts", 0) < 900
                and _OTM_CACHE.get("min_premium") == min_premium
                and _OTM_CACHE.get("otm_to") == otm_to
                and _OTM_CACHE.get("dte") == dte
                and _OTM_CACHE.get("result")):
            return _OTM_CACHE["result"]
    except Exception:
        pass
    master = ['NIFTY', 'BANKNIFTY', 'FINNIFTY', 'SENSEX', 'BANKEX', 'RELIANCE', 'HDFCBANK', 'ICICIBANK', 'TCS', 'INFY', 'ITC', 'SBIN', 'AXISBANK', 'KOTAKBANK', 'LT', 'HINDUNILVR', 'BHARTIARTL', 'M&M', 'MARUTI', 'BAJFINANCE', 'WIPRO', 'ONGC', 'SUNPHARMA', 'ULTRACEMCO', 'NTPC', 'POWERGRID', 'TATAMOTORS', 'TATASTEEL', 'HCLTECH', 'JSWSTEEL', 'COALINDIA', 'DRREDDY', 'CIPLA', 'ADANIENT', 'SBILIFE', 'BPCL', 'GRASIM', 'TECHM', 'DIVISLAB', 'EICHERMOT', 'BRITANNIA', 'HINDALCO', 'VEDL', 'INDUSINDBK', 'SHREECEM', 'NESTLEIND', 'BAJAJFINSV', 'HEROMOTOCO', 'APOLLOHOSP', 'UPL']
    # Universe = master + DB ke ASLI listed derivatives (official NSE F&O
    # bhavcopy me 50+ option rows = options exist karte hain; static F&O
    # list maintain karne ya manual add karne ki zaroorat nahi - sab automatic).
    try:
        _uni = list(master)
        try:
            _db_opt = BhavcopyModel().db.fetch_all(
                "SELECT symbol FROM bhavcopy_data WHERE option_type IN ('CE','PE') "
                "GROUP BY symbol HAVING COUNT(*) >= 50")
            for _r in (_db_opt or []):
                _s = str((_r or {}).get("symbol") or "").upper()
                if _s and _s not in _uni:
                    _uni.append(_s)
        except Exception:
            pass
    except Exception:
        _uni = master
    ok, detail, failed = [], {}, {}
    try:
        bhav = BhavcopyModel()
        # Spots: pehle DB, jo missing unke liye live batch (Render par deploy
        # ke baad DB khaali hota hai - bina fallback ke list hamesha khaali).
        _spots, _src, _missing = {}, {}, []
        for sym in _uni:
            try:
                row = bhav.db.fetch_one(
                    "SELECT close_price FROM bhavcopy_data WHERE symbol=? AND option_type IS NULL ORDER BY trade_date DESC LIMIT 1",
                    [sym])
                _sp = float(row["close_price"]) if row and row["close_price"] else 0
            except Exception:
                _sp = 0
            if _sp > 0:
                _spots[sym] = _sp
                _src[sym] = "db"
            else:
                _missing.append(sym)
        # Live fallback SIRF master list tak, Yahoo v8 PARALLEL me
        # (shared session, 10 workers - purana serial NSE-chain minutes
        # lagata tha). Baaki naam nightly seeding ke baad DB se khud jud jayenge.
        _master_set = set(master)
        _miss_master = [s for s in _missing if s in _master_set]
        if _miss_master:
            try:
                from concurrent.futures import ThreadPoolExecutor as _TPE
                from core.services.free_data import _yahoo_fallback_quote as _yq1
                def _one(_s):
                    try:
                        _q = _yq1(_s, timeout=6) or {}
                        return _s, float(_q.get("spot") or 0)
                    except Exception:
                        return _s, 0
                with _TPE(max_workers=10) as _ex:
                    for _ms, _lv in _ex.map(_one, _miss_master):
                        try:
                            if _lv and float(_lv) > 0:
                                _spots[_ms] = float(_lv)
                                _src[_ms] = "yahoo"
                        except Exception:
                            pass
            except Exception:
                pass
        for sym in _uni:
            try:
                spot = float(_spots.get(sym) or 0)
                if spot <= 0:
                    failed[sym] = 0
                    continue
                step = get_strike_step(sym) or 0
                if step <= 0:
                    failed[sym] = 0
                    continue
                if sym in EXCLUDE_SYMBOLS:
                    failed[sym] = 0
                    continue
                atm = round(spot / step) * step
                ce = [model_premium(spot, atm + i * step, dte, "CE", symbol=sym) for i in range(1, otm_to + 1)]
                pe = [model_premium(spot, atm - i * step, dte, "PE", symbol=sym) for i in range(1, otm_to + 1)]
                ce = [round(float(x or 0), 2) for x in ce]
                pe = [round(float(x or 0), 2) for x in pe]
                _mn = min(ce + pe) if (ce and pe) else 0
                if all(v >= min_premium for v in ce + pe):
                    ok.append(sym)
                    detail[sym] = {"spot": round(spot, 2), "spot_src": _src.get(sym, "db"),
                                   "otm_ce": ce, "otm_pe": pe}
                else:
                    failed[sym] = _mn
            except Exception:
                continue
    except Exception as e:
        return {"symbols": [], "error": str(e)[:150]}
    res = {"symbols": ok, "count": len(ok), "min_premium": min_premium,
           "otm_to": otm_to, "dte": dte, "detail": detail, "failed": failed}
    try:
        _OTM_CACHE.update({"ts": _t.time(), "min_premium": min_premium,
                           "otm_to": otm_to, "dte": dte, "result": res})
    except Exception:
        pass
    return res


@router.get("/expiries/{symbol}/{date}")
def get_expiries(symbol: str, date: str):
    bhav = BhavcopyModel()
    exps = bhav.get_expiries(symbol, date)
    if not exps:
        # Aaj ka bhavcopy abhi publish nahi hua hota (intraday) to us date
        # par expiries khaali aati thi aur UI expiry select "Loading..." par
        # atak jata tha. Sabse latest available date (<= requested) ke
        # expiries fallback do taaki select hamesha bhara rahe.
        try:
            _dates = bhav.get_dates(symbol) or []
            for _d in _dates[:10]:
                if str(_d)[:10] <= str(date)[:10]:
                    exps = bhav.get_expiries(symbol, _d)
                    if exps:
                        break
            if not exps and _dates:
                exps = bhav.get_expiries(symbol, _dates[0])
        except Exception:
            pass
    return {"expiries": exps or []}


@router.get("/chain/{symbol}/{date}/{expiry}")
def get_chain(symbol: str, date: str, expiry: str):
    bhav = BhavcopyModel()
    live = LiveMarketData()
    chain = bhav.get_option_chain(symbol, date, expiry)
    spot = live.get_spot_price(symbol)
    step = get_strike_step(symbol)
    atm = round(spot / step) * step if spot > 0 else 0
    ce = {}
    pe = {}
    if chain:
        for r in chain:
            strike = r["strike_price"]
            item = {"strike": strike, "ltp": r["close_price"], "oi": r.get("oi", 0), "vol": r.get("volume", 0), "open": r.get("open_price", 0), "high": r.get("high_price", 0), "low": r.get("low_price", 0)}
            if r["option_type"] == "CE":
                ce[strike] = item
            else:
                pe[strike] = item
    all_strikes = sorted(set(list(ce.keys()) + list(pe.keys())))
    rows = []
    for strike in all_strikes:
        rows.append({
            "strike": strike,
            "distance": int(strike - atm),
            "ce_ltp": ce.get(strike, {}).get("ltp", 0),
            "ce_oi": ce.get(strike, {}).get("oi", 0),
            "ce_vol": ce.get(strike, {}).get("volume", 0),
            "pe_ltp": pe.get(strike, {}).get("ltp", 0),
            "pe_oi": pe.get(strike, {}).get("oi", 0),
            "pe_vol": pe.get(strike, {}).get("volume", 0),
        })
    return {"symbol": symbol, "date": date, "expiry": expiry, "spot": spot, "atm": atm, "rows": rows}


# Chain page ab WS-only: koi slow NSE/Fyers REST tier nahi (500/timeout hatane
# ke liye). Price source = Fyers Data Socket ticks (shared cache).
CHAIN_WS_ONLY = True


@router.get("/live/{symbol}")
def get_live_chain(symbol: str, expiry: str = ""):
    live = LiveMarketData()
    sym = symbol.upper()
    req_expiry = str(expiry or "").strip()[:10]
    if req_expiry.lower() in ("live", "live data", ""):
        req_expiry = ""

    def _chain_spot(_s):
        # WS spot (fast_exit likhata hai) sabse pehle - zero network.
        try:
            from core.services.live_market_data import _LIVE_CACHE as _LC
            _e = _LC.get(_s) or {}
            if str(_e.get("source") or "") == "fyers_ws":
                _v = float(_e.get("data", {}).get("spot") or 0)
                if _v > 0:
                    return _v
        except Exception:
            pass
        # Cloud par spot sources 30-60s latakte hain -> chain endpoint timeout.
        # 3s cap: na mile to DB spot (fast).
        import concurrent.futures as _cf
        for _fn in (lambda: (live.get_live_spot(_s) or {}).get("spot"),
                    lambda: live.get_spot_price(_s)):
            _ex = _cf.ThreadPoolExecutor(max_workers=1)
            try:
                _v = float(_ex.submit(_fn).result(timeout=3.0) or 0)
                if _v > 0:
                    return _v
            except Exception:
                pass
            finally:
                _ex.shutdown(wait=False, cancel_futures=True)
        try:
            _r = bhav.db.fetch_one(
                "SELECT close_price FROM bhavcopy_data WHERE symbol=? AND option_type IS NULL "
                "ORDER BY trade_date DESC LIMIT 1", [_s])
            return float((_r or {}).get("close_price") or 0)
        except Exception:
            return 0.0

    # 0) Real NSE chain (exact NSE live prices). Local = direct; cloud = via
    # configured egress proxy (fixed IP) — ab Render par bhi NSE chain load
    # hoti hai aur live prices NSE se match karte hain. Pehle cloud par NSE
    # skip tha aur slow per-contract model lookups se endpoint timeout hota tha.
    _step = get_strike_step(sym) or 50
    try:
        from core.services.nse_client import is_cloud as _is_cloud, nse_fetch_option_chain_v3
        if (not CHAIN_WS_ONLY) and (not _is_cloud()):
            nse = nse_fetch_option_chain_v3(sym, timeout=6)
            if nse and nse.get("rows"):
                _atm = nse.get("atm") or 0
                _rows = []
                for r in nse["rows"]:
                    if _atm and abs(float(r.get("strike") or 0) - _atm) > 10 * _step:
                        continue
                    _rows.append({"strike": r["strike"], "distance": int(r["strike"] - _atm) if _atm else 0,
                                  "ce_ltp": r.get("ce_ltp", 0), "ce_oi": r.get("ce_oi", 0), "ce_vol": r.get("ce_vol", 0), "ce_iv": r.get("ce_iv", 0), "ce_oi_change": r.get("ce_oi_change", 0),
                                  "pe_ltp": r.get("pe_ltp", 0), "pe_oi": r.get("pe_oi", 0), "pe_vol": r.get("pe_vol", 0), "pe_iv": r.get("pe_iv", 0), "pe_oi_change": r.get("pe_oi_change", 0)})
                return {"symbol": sym, "spot": nse.get("spot", 0), "atm": _atm, "rows": _rows,
                        "source": "nse", "expiry": nse.get("expiry", ""), "pcr": nse.get("pcr"),
                        "timestamp": nse.get("timestamp", "")}
    except Exception:
        pass
    # 0b) Cloud: proxy-aware NSE chain (free_data.fetch_nse_option_chain already
    # routes through egress proxy when configured). Fast + real NSE LTPs.
    try:
        from core.services.nse_client import is_cloud as _is_cloud2
        if (not CHAIN_WS_ONLY) and _is_cloud2():
            from core.services.free_data import fetch_nse_option_chain as _fnc
            _chain = _fnc(sym) or {}  # {expiry: {strike: {CE,PE}}}
            if _chain:
                _exp = req_expiry if (req_expiry and req_expiry in _chain) else sorted(_chain.keys())[-1]
                _emap = _chain.get(_exp) or {}
                _spot = _chain_spot(sym)
                _atm = round(_spot / _step) * _step if _spot > 0 else 0
                _rows = []
                for _st in sorted(_emap):
                    if _atm and abs(_st - _atm) > 10 * _step:
                        continue
                    _p = _emap[_st]
                    _rows.append({"strike": _st, "distance": int(_st - _atm) if _atm else 0,
                                  "ce_ltp": _p.get("CE", 0), "pe_ltp": _p.get("PE", 0),
                                  "ce_oi": 0, "pe_oi": 0, "ce_vol": 0, "pe_vol": 0,
                                  "ce_iv": 0, "pe_iv": 0})
                if _rows:
                    return {"symbol": sym, "spot": _spot, "atm": _atm, "rows": _rows,
                            "source": "nse", "expiry": _exp}
    except Exception:
        pass
    # 1) DB chain ONLY if fresh (trade_date == today IST). A stale EOD chain
    # shows old LTPs (e.g. POWERGRID 370 CE 3.75) while orders price off live
    # spot (270 PE 5.91) -> chain vs entry mismatch on every symbol. Stale DB
    # falls through to the model chain below, which always matches order entry.
    bhav = BhavcopyModel()
    dates = bhav.get_dates(symbol)
    chain = None
    try:
        import datetime as _dt
        _today = (_dt.datetime.utcnow() + _dt.timedelta(hours=5, minutes=30)).strftime("%Y-%m-%d")
    except Exception:
        _today = ""
    if dates and dates[0] == _today:
        expiries = bhav.get_expiries(symbol, dates[0])
        if expiries:
            chain = bhav.get_option_chain(symbol, dates[0], expiries[0])
    # 2) Get spot price: live (NSE/Stooq/Google, no Yahoo) -> DB
    spot = _chain_spot(symbol)
    step = get_strike_step(symbol)
    atm = round(spot / step) * step if spot > 0 else 0
    # 2b) ONE shared pricer for every contract (same function the positions
    # table uses): broker token-quote -> fresh DB -> model. Chain vs positions
    # can no longer diverge by source.
    # Requested expiry wins (the order form sends the same value, so chain
    # LTP == entry price by construction). Validated against DB expiries;
    # any future date is accepted for model DTE.
    expiry_use = ""
    try:
        _exps = bhav.get_expiries(symbol, dates[0]) if dates else []
        if req_expiry:
            if _exps and req_expiry in [str(e)[:10] for e in _exps]:
                expiry_use = req_expiry
            elif req_expiry >= _today:
                expiry_use = req_expiry
        if not expiry_use and chain and _exps:
            expiry_use = str(_exps[0])[:10]
    except Exception:
        pass
    if not expiry_use:
        try:
            expiry_use = (_dt.datetime.strptime(_today, "%Y-%m-%d") + _dt.timedelta(days=7)).strftime("%Y-%m-%d")
        except Exception:
            expiry_use = ""
    # STOCK options: koi weekly expiry nahi - chain bhi WAHI real monthly
    # expiry dikhaye jo live order route karta hai (warna chain Nov-3 ka
    # model/next contract dikhata tha aur entry Oct monthly par lagti thi).
    try:
        from core.services.symbol_resolver import is_index_symbol as _is_idx
        if expiry_use and not _is_idx(sym):
            from core.services.contract_pricer import resolve_expiry_hint as _reh_c
            expiry_use = _reh_c(sym, req_expiry or "") or expiry_use
    except Exception:
        pass
    # Fresh DB strikes only for the priced expiry (never another expiry's)
    if expiry_use:
        try:
            _exp_chain = bhav.get_option_chain(symbol, dates[0], expiry_use) if dates else []
            chain = _exp_chain or ([] if req_expiry else chain)
        except Exception:
            if req_expiry:
                chain = []
    oi_map = {}
    if chain:
        for r in chain:
            try:
                oi_map[(float(r["strike_price"]), r["option_type"])] = {
                    "oi": r.get("oi", 0), "vol": r.get("volume", 0),
                    "open": r.get("open_price", 0), "high": r.get("high_price", 0), "low": r.get("low_price", 0)}
            except Exception:
                continue
    db_strikes = sorted(set(k[0] for k in oi_map)) if oi_map else []
    # Limit to ATM ± 10 strikes (21 rows). Pura 158-strike chain har load par
    # 30+ contract price lookups karta tha -> Render par timeout. UI ko near-ATM
    # chain chahiye; isse load turant hota hai aur live prices bhi match rehte hain.
    _N = 10
    if db_strikes:
        all_strikes = [s for s in db_strikes if abs(s - atm) <= _N * step][: (_N * 2 + 1)] if atm else db_strikes[: (_N * 2 + 1)]
        src = "db"
    elif spot > 0 and atm > 0:
        all_strikes = [atm + i * step for i in range(-_N, _N + 1) if atm + i * step > 0]
        src = "model"
    else:
        all_strikes = []
        src = "none"
    rows = []
    if all_strikes:
        _pxsrc = {}
        try:
            from core.services.contract_pricer import get_contract_ltps
            contracts = [(s, "CE") for s in all_strikes] + [(s, "PE") for s in all_strikes]
            px = get_contract_ltps(sym, contracts, expiry_use, sources=_pxsrc,
                                   ws_only=CHAIN_WS_ONLY)
            if CHAIN_WS_ONLY:
                # In dikh rahe strikes ko turant WS me subscribe karo (reconcile
                # throttle ka intezaar nahi) - agli tick se prices aa jayenge.
                try:
                    from core.services.fast_exit import subscribe_now
                    from core.services.symbol_resolver import _fyers_symbol as _fs
                    subscribe_now([_fs(sym, expiry_use, float(s), o)
                                   for s in all_strikes for o in ("CE", "PE")][:100])
                except Exception:
                    pass
        except Exception:
            px = {}
        # LAST RESORT (18-12): Fyers quote limit (429) / NSE block ki wajah se
        # real tier fail ho jate hain to chain khali (0) nahi chhodte. Live
        # spot se model premium dikhate hain aur source "model" label karte
        # hain. Paper entry bhi isi fallback ka use karti hai (place_trade),
        # isliye chain aur entry ek hi number par rehte hain.
        if spot > 0 and expiry_use:
            try:
                import datetime as _mdt
                _dte = 7
                try:
                    _ed = _mdt.datetime.strptime(str(expiry_use)[:10], "%Y-%m-%d")
                    _diff = (_ed - _mdt.datetime.now()).days
                    _dte = max(1, _diff) if _diff <= 30 else 7
                except Exception:
                    pass
                from utils.helpers import model_premium as _mpc
                for _s in all_strikes:
                    for _o in ("CE", "PE"):
                        if float(px.get((float(_s), _o), 0) or 0) <= 0:
                            _v = float(_mpc(spot, float(_s), _dte, _o, symbol=sym) or 0)
                            if _v > 0:
                                px[(float(_s), _o)] = round(_v, 2)
                                if _pxsrc is not None:
                                    _pxsrc[(float(_s), _o)] = "model"
            except Exception:
                pass
        # HONEST source label (user rule 27-10-2026): pehle sirf token hone
        # par "broker" likha jata tha, chahe price model/db fallback se aaya
        # ho -> user Fyers se compare karke mismatch samajhta tha. Ab asli
        # tier dikhta hai (broker-quote / nse-chain / db-close / model).
        _vals = set(_pxsrc.values()) if _pxsrc else set()
        if _vals:
            _bk = sum(1 for v in _pxsrc.values() if v == "broker-quote")
            _md = sum(1 for v in _pxsrc.values() if v == "model")
            if _bk == len(_pxsrc):
                src = "broker-quote"
            elif _md == len(_pxsrc):
                src = "model"
            elif _bk and _md:
                src = f"broker-quote {_bk}/{len(_pxsrc)} (baki model)"
            else:
                src = "+".join(sorted(_vals))
        for s in all_strikes:
            ce_ltp = px.get((float(s), "CE"), 0) or 0
            pe_ltp = px.get((float(s), "PE"), 0) or 0
            ce_oi = oi_map.get((float(s), "CE"), {})
            pe_oi = oi_map.get((float(s), "PE"), {})
            rows.append({"strike": s, "distance": int(s - atm),
                         "ce_ltp": ce_ltp, "ce_oi": ce_oi.get("oi", 0), "ce_vol": ce_oi.get("vol", ce_oi.get("volume", 0)), "ce_iv": 0,
                         "pe_ltp": pe_ltp, "pe_oi": pe_oi.get("oi", 0), "pe_vol": pe_oi.get("vol", pe_oi.get("volume", 0)), "pe_iv": 0})
    if rows:
        return {"symbol": symbol, "spot": spot, "atm": atm, "rows": rows, "source": src, "expiry": expiry_use}
    # 3) Removed: the old hardcoded-dte=7 model chain diverged from positions.
    # The unified block above already serves the model tier (real DTE, current
    # IV) through the same pricer the positions table uses.
    # Last resort: stale DB chain (any recent date) instead of an error, so the
    # page never shows "No chain data available" when history exists
    try:
        _stale = bhav.get_dates(symbol)
        for _d in (_stale or [])[:3]:
            _exps = bhav.get_expiries(symbol, _d)
            if not _exps:
                continue
            _ch = bhav.get_option_chain(symbol, _d, _exps[0])
            if _ch:
                _ce = {}
                _pe = {}
                for r in _ch:
                    item = {"strike": r["strike_price"], "ltp": r["close_price"], "oi": r.get("oi", 0), "vol": r.get("volume", 0)}
                    if r["option_type"] == "CE":
                        _ce[r["strike_price"]] = item
                    else:
                        _pe[r["strike_price"]] = item
                _all = sorted(set(list(_ce.keys()) + list(_pe.keys())))
                _rows = [{"strike": s, "distance": 0, "ce_ltp": _ce.get(s, {}).get("ltp", 0), "ce_oi": 0, "ce_vol": 0, "ce_iv": 0, "pe_ltp": _pe.get(s, {}).get("ltp", 0), "pe_oi": 0, "pe_vol": 0, "pe_iv": 0} for s in _all]
                if _rows:
                    return {"symbol": symbol, "spot": spot, "atm": atm, "rows": _rows, "source": "db-stale", "note": f"Stale chain {_d} (live spot unavailable)"}
    except Exception:
        pass
    return {"error": "No chain data available"}


@router.get("/ltpdiag")
def ltp_diag(symbol: str = "NIFTY", strike: float = 0.0, opt: str = "CE", expiry: str = ""):
    """ASLI LTP diagnostics: har tier ka samay & result (no trade side effects).
    /api/chain/ltpdiag?symbol=NIFTY&strike=24800&opt=CE&expiry=2026-10-30"""
    import time as _t
    out = {"symbol": symbol, "strike": strike, "opt": opt, "expiry": expiry, "tiers": {}}
    sym = symbol.upper()
    if CHAIN_WS_ONLY:
        from core.services.contract_pricer import (
            ws_ltp_for, get_contract_ltps as _gcp)
        _t0 = _t.time()
        out["tiers"]["fyers_ws"] = {
            "ltp": ws_ltp_for(sym, [(float(strike), opt.upper())], expiry),
            "sec": round(_t.time()-_t0, 2)}
        _t1 = _t.time()
        out["tiers"]["pricer"] = {
            "ltp": _gcp(sym, [(float(strike), opt.upper())], expiry,
                        fresh=True, ws_only=True),
            "sec": round(_t.time()-_t1, 2)}
        out["total_sec"] = round(_t.time()-_t0, 2)
        return out
    _t0 = _t.time()
    # Tier: NSE live chain
    try:
        from core.services.free_data import nse_chain_ltp as _n
        _r = _n(sym, strike, opt, expiry)
        out["tiers"]["nse_chain"] = {"ltp": _r, "sec": round(_t.time()-_t0, 1)}
    except Exception as e:
        out["tiers"]["nse_chain"] = {"err": str(e)[:120], "sec": round(_t.time()-_t0, 1)}
    # Tier: Fyers broker quote (exact contract LTP - same tier paper+live use)
    try:
        _t1 = _t.time()
        from core.services.contract_pricer import _fyers_chain_ltp, _fyers_quote_ltp
        _fl = _fyers_chain_ltp(sym, expiry, [(strike, opt)])
        if not _fl:
            _fl = _fyers_quote_ltp(sym, expiry, [(strike, opt)])
        out["tiers"]["fyers_quote"] = {"ltp": _fl, "sec": round(_t.time()-_t1, 1)}
    except Exception as e:
        out["tiers"]["fyers_quote"] = {"err": str(e)[:120]}
    # Tier: full pricer result
    try:
        _t2 = _t.time()
        from core.services.contract_pricer import get_contract_ltps
        _r2 = get_contract_ltps(sym, [(float(strike), opt.upper())], expiry, fresh=True)
        out["tiers"]["pricer"] = {"ltp": _r2, "sec": round(_t.time()-_t2, 1)}
    except Exception as e:
        out["tiers"]["pricer"] = {"err": str(e)[:120]}
    out["total_sec"] = round(_t.time()-_t0, 1)
    return out


@router.post("/place-trade")
def place_trade(req: TradeRequest):
    try:
        # Market-hours gate: band market me PAPER entry nahi (live LTP nahi
        # hota - model/stale rate par order lag jata tha). Close/exit/delete
        # par koi rok nahi (wo alag endpoints hain). Auto paths (heartbeat /
        # worker / save-hook) pehle se gated hain; ye manual button ka gate.
        from core.services.sl_monitor import market_open_ist as _mkt
        if not bool(_mkt()):
            return {"error": "Market band hai - paper trade sirf market hours me lagega (Mon-Fri 9:15-15:30 IST). Market khulne par dobara try karo."}
    except Exception:
        pass
    try:
        # 3:00 PM entry cutoff (user rule): iske baad KOI nayi entry nahi -
        # exit/SL/Target par koi rok nahi (wo alag endpoints + monitor hain).
        from core.services.sl_monitor import entry_open_ist as _eok, entry_block_reason as _ebr
        if not bool(_eok()):
            return {"error": _ebr()}
    except Exception:
        pass
    try:
        # Strategy expiry: auto-rollover to next weekly expiry by default so
        # paper trading keeps running instead of blocking on a past end_date.
        _rolled_to = ""
        _strike_snapped = None
        if req.strategy_id:
            try:
                from core.models.database import Database as _DB
                from datetime import datetime as _dt, timedelta as _td, timezone as _tz
                _srow = _DB.get_instance().fetch_one(
                    "SELECT name, end_date, legs FROM strategies WHERE id=?", [req.strategy_id]
                )
                if _srow:
                    _end = str(_srow.get("end_date") or "")[:10]
                    _today = _dt.now(_tz(_td(hours=5, minutes=30))).strftime("%Y-%m-%d")
                    # Roll not just on strategy end_date but on expired
                    # saved `leg.expiry_date` (SENSEX 2026-12-03 on Dec 04).
                    _leg_exp = ""
                    try:
                        import json as _js_rol
                        _lraw = _srow.get("legs")
                        _l = _js_rol.loads(_lraw) if isinstance(_lraw, str) else (_lraw or [])
                        for _leg in (_l if isinstance(_l, list) else []):
                            _le = str((_leg or {}).get("expiry_date") or "").strip()[:10]
                            if _le and (not _leg_exp or _le < _leg_exp):
                                _leg_exp = _le
                    except Exception:
                        _leg_exp = ""
                    if (_end and _end < _today) or (_leg_exp and _leg_exp < _today):
                        from routes.strategies import rollover_strategy as _roll
                        _rolled_to = _roll(req.strategy_id) or ""
            except Exception:
                pass
        # Expiry normalize: dashboard forms send today/''/'Live'/'weekly' - a
        # same-day expiry collapses model DTE to 1 while the chain shows
        # weekly, so entry price never matches chain LTP. Normalize to the
        # live weekly expiry for pricing AND storage. Shared helper
        # (contract_pricer.resolve_expiry_hint) = the SAME date the live
        # order is routed to (broker's live expiry) - so a paper trade and a
        # live trade of the same strategy hit the SAME contract at the SAME
        # price.
        try:
            import datetime as _nx
            _ist_t = (_nx.datetime.utcnow() + _nx.timedelta(hours=5, minutes=30)).strftime("%Y-%m-%d")
            _exp = str(req.expiry or "").strip()[:10]
            _needs = (not _exp) or (_exp.lower() in ("live", "live data", "weekly", "monthly", "today")) \
                or (_exp < _ist_t and "-" in _exp) or (_exp == _ist_t)
            if _needs:
                try:
                    from core.services.contract_pricer import resolve_expiry_hint as _reh
                    req.expiry = _reh(req.symbol, req.expiry or "") or ""
                except Exception:
                    try:
                        from core.services.contract_pricer import resolve_weekly_expiry as _rwe
                        _weekly = _rwe(req.symbol) or ""
                    except Exception:
                        _weekly = ""
                    if not _weekly:
                        _weekly = (_nx.datetime.strptime(_ist_t, "%Y-%m-%d") + _nx.timedelta(days=7)).strftime("%Y-%m-%d")
                    req.expiry = _weekly
            else:
                # Explicit future date: snap guard - date jo is symbol ki REAL
                # exchange expiry nahi hai (10-29 Thursday NIFTY jaisa phantom)
                # -> nearest real weekly. Phantom expiry par broker/NSE quotes
                # aate hi nahi the aur paper entry model-price par lagti thi
                # (backtest se durr bhaagti thi - "kal tak same tha" ki wajah).
                try:
                    from core.services.contract_pricer import resolve_expiry_hint as _reh2
                    req.expiry = _reh2(req.symbol, req.expiry or "") or req.expiry
                except Exception:
                    pass
        except Exception:
            pass
        # Mandatory SL/Target validation
        if req.stop_loss is None or req.take_profit is None:
            return {"error": "Stop-Loss and Target are mandatory - cannot be blank (SELL requires SL to prevent unmanaged risk)"}
        if req.stop_loss <= 0 or req.take_profit <= 0:
            return {"error": "Stop-Loss and Target must be > 0 - mandatory fields"}
        # Official-lot gate (fail-closed): unverified lot par order BLOCK -
        # galat lot (SENSEX-10 jaisa) par kabhi trade na lage.
        try:
            from utils.helpers import lot_guard_error as _lge
            _lot_err = _lge(req.symbol)
            if _lot_err:
                return {"error": _lot_err}
        except Exception:
            pass
        # Data Validation: symbol, option_type, quantity, strike checks
        if not req.symbol or not str(req.symbol).strip():
            return {"error": "Symbol missing"}
        # No options on non-F&O symbols (GOLDBEES/SILVERBEES): block fantasy orders
        try:
            from utils.helpers import is_optionable as _isopt2
            if not _isopt2(req.symbol):
                return {"error": f"{str(req.symbol).upper()} par koi options nahi hain (F&O me nahi) - order lagana impossible"}
        except Exception:
            pass
        if req.option_type not in ("CE", "PE"):
            return {"error": "Option type must be CE or PE"}
        if req.quantity <= 0:
            return {"error": "Quantity must be > 0"}
        # OTM cap guard (user rule 27-10-2026 "otm 20 filter"): live spot se
        # strike >20% door ho to entry REJECTED - far-OTM junk (BOSCHLTD
        # 47000 CE jab spot ~19K ho) paper jaise fantasy trades band.
        try:
            from core.services.live_market_data import LiveMarketData as _LMD
            _spot2 = _LMD().get_spot_price(req.symbol) or 0
            if _spot2 > 0:
                _dpct = abs(float(req.strike) - _spot2) / _spot2 * 100.0
                if _dpct > 20.0:
                    return {"error": (f"{str(req.symbol).upper()} {int(float(req.strike))}{req.option_type} spot ₹{_spot2:g} se {_dpct:.1f}% door hai (>20% OTM cap) - SKIP. ATM ke najdeek strike chuno.")}
        except Exception:
            pass
        # Strike validation: reject 0, '01', missing, not aligned
        raw_strike = str(req.strike).strip() if req.strike is not None else ""
        if req.strike is None or req.strike <= 0:
            # Auto-select ATM if strike 0 or invalid (fixes BANKNIFTY CE 0 bug)
            try:
                live_tmp = LiveMarketData()
                spot_tmp = live_tmp.get_spot_price(req.symbol)
                if spot_tmp <= 0:
                    ls = live_tmp.get_live_spot(req.symbol)
                    spot_tmp = float(ls["spot"]) if ls and ls.get("spot") else 0
                step_tmp = get_strike_step(req.symbol)
                if spot_tmp > 0:
                    req.strike = round(spot_tmp / step_tmp) * step_tmp
                else:
                    return {"error": f"Invalid strike price {req.strike} (0) - no live spot to auto-select ATM"}
            except Exception as e:
                return {"error": f"Invalid strike price {req.strike}: {e}"}
        # Reject faulty leading zero like '01' (comes as 1.0)
        if raw_strike.startswith("0") and raw_strike not in ("0", "0.0") and not raw_strike.startswith("0."):
            return {"error": f"Faulty strike price '{raw_strike}' - remove leading zeros"}
        # Global strike alignment: snap to nearest valid step (e.g. Cipla 123 -> 120)
        try:
            aligned = align_strike_price(req.symbol, req.strike)
            if abs(aligned - req.strike) > 0.01:
                req.strike = aligned
        except Exception:
            pass
        # ATM-distance guard: relaxed to 12% and chain-aware (fixes false 60% error for KOTAKBANK/BANKNIFTY)
        # If the exact strike exists in the visible chain (DB or model), allow it even if dev >12% — stale price, not stale strike.
        try:
            _live0 = LiveMarketData()
            _spot0 = _live0.get_spot_price(req.symbol) or 0
            if _spot0 > 0:
                # chain_has_strike = already fetched chain contains this strike?
                _chain_has = False
                try:
                    if 'chain' in locals() and chain:
                        _chain_has = any(float(r.get("strike_price",0))==float(req.strike) for r in chain)
                except: pass
                if not _chain_has:
                    try:
                        bhav2 = BhavcopyModel()
                        _chk = bhav2.get_option_chain(req.symbol, req.date, req.expiry) if req.date and req.expiry else []
                        if _chk and any(float(r.get("strike_price",0))==float(req.strike) for r in _chk):
                            _chain_has = True
                    except: pass
                _step0 = get_strike_step(req.symbol)
                _atm0 = round(_spot0 / _step0) * _step0
                _dev = abs(float(req.strike) - _atm0) / _spot0 if _spot0 else 0
                # Block far ITM/OTM orders: allow ATM ±10 steps or ±6% (saved
                # robots store stale strikes — e.g. CIPLA 1180 vs ATM 1380 at
                # trade time). For saved-robot replays auto-snap instead of error.
                _allow = max(10 * _step0, 0.06 * _spot0)
                if _dev * _spot0 > _allow and not _chain_has:
                    # Snap stale strike to ATM for saved-robot/paper replays instead of hard error
                    try:
                        # keep direction (OTM/ITM) if possible
                        _orig = float(req.strike)
                        _snapped = _atm0
                        # try to preserve OTM vs ATM intent (if original was below ATM for PE / above for CE small drift, keep near ATM)
                        req.strike = float(_snapped)
                        # Parity note: backtest ATM par chalta hai, paper bhi ab
                        # ATM par — strike alag hone se winrate gap aata tha.
                        # Response me flag taaki UI/paper-detail me dikhe.
                        _strike_snapped = {"from": _orig, "to": float(_snapped)}
                    except Exception:
                        return {"error": f"Strike {req.strike} ATM {_atm0} se bahut door hai (spot {_spot0:,.2f}) - ATM ke 2-3 strike upar-neeche chunho"}
        except Exception:
            pass
        # Deduplication check before insert
        from core.models.trade_model import TradeModel as _TM
        _tm = _TM()
        dup = _tm.db.fetch_one("SELECT id FROM paper_trades WHERE symbol=? AND strike_price=? AND option_type=? AND transaction_type=? AND status='open' LIMIT 1", [req.symbol, req.strike, req.option_type, req.transaction_type])
        if dup:
            return {"error": f"Duplicate open position for {req.symbol} {req.strike} {req.option_type} {req.transaction_type} (ID {dup['id']}) - already open"}
        bhav = BhavcopyModel()
        live = LiveMarketData()
        chain = bhav.get_option_chain(req.symbol, req.date, req.expiry)
        ce_data = {r["strike_price"]: r for r in chain if r["option_type"] == "CE"}
        pe_data = {r["strike_price"]: r for r in chain if r["option_type"] == "PE"}
        chain_row = ce_data.get(req.strike) if req.option_type == "CE" else pe_data.get(req.strike)
        premium = float(chain_row.get("close_price", 0)) if chain_row else 0
        # Historical-date honesty: if the order date is NOT today and the DB has no
        # premium for this strike/date, NEVER fall back to live pricing (that mixes
        # a stale chain view with a live rate, e.g. chain 370@3.75 vs entry 5.91).
        # Fail with a clear message so the rate always matches the visible chain.
        try:
            import datetime as _dt
            _ist = (_dt.datetime.utcnow() + _dt.timedelta(hours=5, minutes=30)).strftime("%Y-%m-%d")
        except Exception:
            _ist = ""
        # Aaj ka trade -> REAL broker LTP sabse pehle, DB bhavcopy uske
        # baad (bhavcopy EOD par update hoti hai) - paper entry aur live
        # entry dono SAME pricer se price lete hain.
        _today = bool(req.date) and str(req.date)[:10] == _ist
        _px_source = ""
        _fetched_ltp = 0.0
        _quote_ts_p = 0.0
        _fp = None
        _requested_ltp = float(getattr(req, "execution_ltp", 0) or 0) or None
        if _today:
            # PAPER = LIVE ek hi FRESH LTP authority (WS tick / direct quote).
            # Koi cached/stale price, DB close ya model premium nahi.
            from core.services.execution_price import FreshPrice, signal_ltp
            import time as _pt
            _fp = (FreshPrice(_requested_ltp, "signal-ltp", _pt.time(),
                              req.symbol, req.strike, req.option_type, req.expiry)
                   if _requested_ltp and _requested_ltp > 0
                   else signal_ltp(req.symbol, req.strike, req.option_type, req.expiry))
            if _fp and _fp.ltp > 0:
                premium = _fp.ltp
                _fetched_ltp = _fp.ltp
                _px_source = _fp.source
                _quote_ts_p = _fp.ts
            else:
                return {"error": (f"{req.symbol} {int(float(req.strike))}{req.option_type} ka FRESH LTP "
                                  "na mila (WS/quote unavailable ya 429) - PAPER trade ABORT; "
                                  "stale/cached/model price par entry nahi hogi."),
                        "execution_mode": "PAPER", "ltp_source": "none",
                        "requested_ltp": _requested_ltp, "fetched_ltp": 0}
        elif premium <= 0:
            try:
                from core.services.contract_pricer import get_contract_ltps as _gcl
                _srcs = {}
                _res = _gcl(req.symbol, [(req.strike, req.option_type)],
                            req.expiry, fresh=True, sources=_srcs) or {}
                for _v in _res.values():
                    if _v and float(_v) > 0:
                        premium = float(_v)
                        break
                for _v in _srcs.values():
                    _px_source = str(_v or "")
            except Exception:
                premium = 0
                _px_source = ""
        # Past date + DB me bhi premium nahi -> live price mix nahi karenge
        if premium <= 0 and req.date and _ist and str(req.date)[:10] < _ist:
            return {"error": f"No {req.option_type} {req.strike} premium on {req.date} for {req.symbol} - pick a strike visible in that date's chain (live rate not applied to past dates)"}
        # If no DB premium, try live (shared pricer: broker token-quote ->
        # fresh DB -> model; same rate the chain table shows)
        if premium <= 0:
            live_premium = live.get_option_ltp(req.symbol, req.strike, req.option_type, req.expiry)
            premium = live_premium if live_premium and live_premium > 0 else 0
        # If still no premium, instant model premium via LIVE spot (same as
        # chain's model_rows - live first, then DB - so entry == chain)
        if premium <= 0:
            try:
                _spot_g = live.get_spot_price(req.symbol) or 0
                if _spot_g <= 0:
                    try:
                        _ls = live.get_live_spot(req.symbol)
                        _spot_g = float(_ls["spot"]) if _ls and _ls.get("spot") else 0
                    except: pass
                # Fallback to DB spot only if live unavailable (same order as chain)
                if _spot_g <= 0:
                    try:
                        _dr = bhav.db.fetch_one("SELECT close_price FROM bhavcopy_data WHERE symbol=? AND option_type IS NULL ORDER BY trade_date DESC LIMIT 1", [req.symbol])
                        _spot_g = float(_dr["close_price"]) if _dr and _dr["close_price"] else 0
                    except: pass
                if _spot_g > 0 and req.strike > 0:
                    try:
                        # Real DTE from (normalized) expiry - same formula the
                        # chain pricer uses, so entry == chain LTP.
                        import datetime as _ed
                        expiry_days = 7
                        try:
                            if req.expiry and "-" in str(req.expiry):
                                ed = _ed.datetime.strptime(str(req.expiry)[:10], "%Y-%m-%d")
                                diff = (ed - _ed.datetime.now()).days
                                if diff > 30:
                                    expiry_days = 7
                                else:
                                    expiry_days = max(1, diff)
                        except Exception:
                            pass
                        premium = model_premium(_spot_g, req.strike, expiry_days, req.option_type, symbol=req.symbol)
                    except Exception:
                        premium = 0  # purana spot*1.5% synthetic HATAYA - fantasy fill nahi
            except Exception:
                pass
        if premium <= 0:
            # Try DB spot as last real check (no synthetic 2% of strike)
            try:
                latest = bhav.db.fetch_one(
                    "SELECT close_price FROM bhavcopy_data WHERE symbol=? AND option_type IS NULL ORDER BY trade_date DESC LIMIT 1",
                    [req.symbol],
                )
                spot_est = float(latest['close_price']) if latest and latest['close_price'] else 0
            except:
                spot_est = 0
            if spot_est <= 0:
                try:
                    live_spot = live.get_live_spot(req.symbol)
                    if live_spot and live_spot.get('spot'):
                        spot_est = float(live_spot['spot'])
                except Exception:
                    pass
            if spot_est > 0 and req.strike > 0:
                # Unified model premium - SAME real-DTE formula as scanner
                # suggestion (contract_pricer.dte_to_expiry): suggestion floor
                # paas karke order floor par fail hona khatm.
                try:
                    if req.expiry and "monthly" in req.expiry.lower():
                        expiry_days = 28
                    else:
                        try:
                            from core.services.contract_pricer import dte_to_expiry as _dte
                            expiry_days = _dte(req.expiry, 7)
                        except Exception:
                            expiry_days = 7
                    premium = model_premium(spot_est, req.strike, expiry_days, req.option_type, symbol=req.symbol)
                except Exception:
                    premium = 0  # purana spot*1.5% synthetic HATAYA - fantasy fill nahi
            if premium <= 0:
                return {"error": "No premium data for this strike"}
            # Stale-DB guard: DB close like 1.50 for ATM is unrealistic (shows 1.50 vs scanner 105) -> ALWAYS recompute via SAME model_premium as scanner (fixes NIFTY 105 vs 1.50 mismatch for all symbols)
            # Use DB/historical spot FIRST (same as scanner's _suggest_option), then live — ensures dashboard 25000 vs order 25000 match, not 23376
            if premium is not None and premium < 10:
                try:
                    spot_chk = 0
                    # Prefer DB/historical spot (scanner uses this when live cache miss, shows 25000)
                    try:
                        _latest = bhav.db.fetch_one("SELECT close_price FROM bhavcopy_data WHERE symbol=? AND option_type IS NULL ORDER BY trade_date DESC LIMIT 1", [req.symbol])
                        spot_chk = float(_latest['close_price']) if _latest and _latest['close_price'] else 0
                    except: pass
                    if spot_chk <= 0:
                        try:
                            spot_chk = live.get_spot_price(req.symbol)
                        except Exception:
                            pass
                    if spot_chk <= 0:
                        try:
                            ls = live.get_live_spot(req.symbol)
                            spot_chk = float(ls["spot"]) if ls and ls.get("spot") else 0
                        except Exception:
                            spot_chk = 0
                    if spot_chk > 0:
                        if req.expiry and "monthly" in req.expiry.lower():
                            expiry_days = 28
                        else:
                            try:
                                from core.services.contract_pricer import dte_to_expiry as _dte2
                                expiry_days = _dte2(req.expiry, 7)
                            except Exception:
                                expiry_days = 7
                        # Use same model as scanner — ensures 105 vs 1.50 mismatch never happens for any symbol
                        premium = model_premium(spot_chk, req.strike, expiry_days, req.option_type, symbol=req.symbol)
                except Exception:
                    pass
        # Hard floor: ₹1-2 lottery tickets (far-OTM) kabhi place nahi hote
        try:
            from utils.helpers import check_min_premium as _cmp
            _merr = _cmp(premium, req.option_type)
            if _merr:
                return {"error": _merr}
        except Exception:
            pass
        # SPREAD-AWARE ENTRY (user rule): BUY = best Ask (+1 tick),
        # SELL = best Bid (-1 tick), ya Ask/Bid na mile to LTP ± half-spread.
        # Paper aur Live dono ek hi execution formula aur quote se price lete hain.
        if _today and _fp and _fp.ltp > 0:
            adj_premium = _fp.execution_price(req.transaction_type)
        else:
            try:
                from core.services.strategy_rulebook import round_tick as _rtick_p
                adj_premium = _rtick_p(premium)
            except Exception:
                adj_premium = premium
        lot_size = get_lot_size(req.symbol)
        costs = TransactionCosts.calculate(adj_premium * req.quantity * lot_size, req.transaction_type == "SELL", is_live=True)
        trade_model = TradeModel()
        from utils.helpers import model_iv as _model_iv
        try:
            trade_id = trade_model.insert_trade({
                "symbol": req.symbol,
                "option_type": req.option_type,
                "strike_price": req.strike,
                "expiry_date": req.expiry,
                "transaction_type": req.transaction_type,
                "quantity": req.quantity,
                "lot_size": lot_size,
                "entry_price": adj_premium,
                "stop_loss": req.stop_loss,
                "target": req.take_profit,
                "sl_unit": sltp_unit(req.sl_unit),
                "tp_unit": sltp_unit(req.tp_unit),
                "total_cost": costs["total"],
                "entry_date": req.date,
                "entry_iv": _model_iv(req.symbol),
                "trade_type": req.trade_type,
                "strategy_id": req.strategy_id or 0,
            }, atomic_dedup=True)
        except ValueError as _de:
            return {"error": str(_de)[:200]}
        _resp = {"trade_id": trade_id, "entry_price": round(adj_premium, 2), "costs": costs,
                 "ltp": round(float(premium), 2),
                 "price_source": (_px_source or ("broker-quote" if premium else "model")),
                 "expiry": req.expiry, "strike": req.strike,
                 "execution_mode": "PAPER",
                 "requested_ltp": _requested_ltp,
                 "fetched_ltp": _fetched_ltp or round(float(premium), 2),
                 "bid": (_fp.bid if _fp else 0.0),
                 "ask": (_fp.ask if _fp else 0.0),
                 "spread": (_fp.spread if _fp else 0.0),
                 "execution_price": round(adj_premium, 2),
                 "quote_time": _quote_ts_p,
                 "actual_fill_price": round(adj_premium, 2)}
        try:
            _tqty = int(req.quantity or 1) * int(lot_size or 0)
            if str(req.transaction_type or "").upper() == "BUY":
                _resp["margin"] = {"required": round(float(adj_premium) * _tqty, 2),
                                   "note": "BUY: premium×qty (exact)"}
            else:
                _resp["margin"] = {"required": round(0.12 * float(req.strike) * _tqty, 2),
                                   "note": "SELL estimate ~12% (SPAN approx)"}
        except Exception:
            pass
        if _rolled_to:
            _resp["rolled_to"] = _rolled_to
        if _strike_snapped:
            _resp["strike_snapped"] = _strike_snapped
        return _resp
    except Exception as e:
        import traceback
        traceback.print_exc()
        return {"error": f"Order failed: {str(e)[:250]}"}


@router.get("/greeks/{symbol}")
def option_greeks(symbol: str, date: str = "", expiry: str = ""):
    """nsefin Greeks (delta/gamma/theta/vega/IV) on latest DB chain snapshot.
    Optional ?date=YYYY-MM-DD&expiry=YYYY-MM-DD."""
    try:
        from core.models.database import Database
        import pandas as pd
        sym = (symbol or "").upper()
        db = Database.get_instance()
        if not date:
            r = db.fetch_one("SELECT MAX(trade_date) d FROM bhavcopy_data WHERE symbol=? AND option_type IN ('CE','PE')", [sym])
            date = (r["d"] if r and r["d"] else "") or ""
        if not date:
            return {"error": f"No chain data for {sym}. Run /api/backtest/seed first."}
        if not expiry:
            r = db.fetch_one("SELECT expiry_date e, COUNT(*) c FROM bhavcopy_data WHERE symbol=? AND trade_date=? AND option_type IN ('CE','PE') GROUP BY expiry_date ORDER BY c DESC LIMIT 1", [sym, date])
            expiry = (r["e"] if r and r["e"] else "") or ""
        rows = db.fetch_all("SELECT strike_price, option_type, close_price FROM bhavcopy_data WHERE symbol=? AND trade_date=? AND expiry_date=? AND option_type IN ('CE','PE')", [sym, date, expiry])
        ce = {float(r["strike_price"]): float(r["close_price"] or 0) for r in rows if r["option_type"] == "CE"}
        pe = {float(r["strike_price"]): float(r["close_price"] or 0) for r in rows if r["option_type"] == "PE"}
        strikes = sorted(set(ce) & set(pe))
        if len(strikes) < 3:
            return {"error": f"Need 3+ strikes with CE+PE on {sym} {date} (found {len(strikes)})"}
        spot_r = db.fetch_one("SELECT close_price FROM bhavcopy_data WHERE symbol=? AND trade_date=? AND option_type IS NULL", [sym, date])
        spot = float(spot_r["close_price"]) if spot_r and spot_r["close_price"] else 0.0
        import datetime as _dt
        exp_fmt = _dt.datetime.strptime(expiry, "%Y-%m-%d").strftime("%d-%b-%Y")
        df = pd.DataFrame({"strike": strikes, "ce_ltp": [ce[s] for s in strikes],
                           "pe_ltp": [pe[s] for s in strikes], "spot_price": spot, "expiry": exp_fmt})
        from nsefin import get_nse_instance
        g = get_nse_instance().compute_greek(df, strike_diff=get_strike_step(sym))
        keep = {"strike", "ce_ltp", "pe_ltp", "spot_price", "dte"}
        out = []
        for _, r2 in g.iterrows():
            d2 = dict(r2)
            row = {}
            for k, v in d2.items():
                kl = str(k).lower()
                if k in keep or any(x in kl for x in ("delta", "gamma", "theta", "vega", "iv")):
                    try:
                        row[k] = round(float(v), 4)
                    except Exception:
                        row[k] = str(v)
            out.append(row)
        atm = round(spot / get_strike_step(sym)) * get_strike_step(sym) if spot > 0 else 0
        return {"symbol": sym, "date": date, "expiry": expiry, "spot": spot, "atm": atm,
                "count": len(out), "greeks": out[:121]}
    except Exception as e:
        import traceback
        traceback.print_exc()
        return {"error": str(e)[:300]}
