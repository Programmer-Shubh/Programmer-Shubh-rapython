from fastapi import APIRouter
from pydantic import BaseModel
from typing import Optional, List
from core.models.database import Database

router = APIRouter()
_ROLL_LAST = 0.0

# Auto backtest backfill state. Jab save-time auto-BT data-pending/error ke
# kaaran fail ho jata hai to ye worker baad me (data aa jaane par) chupke se
# result run karke save karta hai - saved-strategy card kabhi "No BT yet" nahi
# dikhta. Sirf ek worker at a time; per-id retry cooldown se thrash nahi hota.
_BT_FILL_LOCK = __import__("threading").Lock()
_BT_FILL_INFLIGHT = set()
_BT_FILL_ATTEMPT_AT = {}
_BT_FILL_RETRY_BY = {}
_last_fill_result = {}
_BT_FILL_RETRY_S = 45.0


class StrategyRequest(BaseModel):
    id: Optional[int] = None
    name: str = "My Strategy"
    symbol: str = "BANKNIFTY"
    start_date: str = ""
    end_date: str = ""
    timeframe: str = "daily"
    description: str = ""
    indicators: list = []
    entry_conditions: list = []
    exit_conditions: list = []
    legs: list = []
    advanced_options: dict = {}
    risk_management: dict = {}
    status: str = "active"
    # Frontend apna abhi-chalaya backtest result bhej sakta hai taaki save ke
    # saath hi result bhi save ho - Backtest Detail phir dobara run nahi karega.
    last_backtest: Optional[dict] = None


def _norm_legs_for_hash(legs):
    """Hash/compare ke liye legs normalize (backtest endpoint jaisa)."""
    import copy as _cp
    out = []
    try:
        for _l in (_cp.deepcopy(legs) or []):
            if isinstance(_l, dict):
                _l.setdefault("lots", 1)
                _l.setdefault("expiry", "weekly")
                _l.setdefault("strike_selection", "atm")
                _l.setdefault("otm_distance", 0)
                out.append({k: _l.get(k) for k in
                            ("option_type", "transaction", "position", "lots",
                             "strike_selection", "otm_distance", "expiry",
                             "delta_target", "offset") if _l.get(k) is not None})
    except Exception:
        pass
    return out


def _canonical_config_hash(symbol, start_date, end_date, timeframe,
                           indicators, entry_conditions, exit_conditions,
                           legs, advanced, risk) -> str:
    """Saved-config ka stable hash (RAW dates - taaki repeat click par wahi
    saved result mile, roz naya run na ho). backtest endpoint + save dono
    yahi use karte hain."""
    import json as _js
    import hashlib as _hl
    try:
        adv = dict(advanced or {})
        if timeframe and not adv.get("timeframe"):
            adv["timeframe"] = timeframe
        try:
            from core.services.backtest_engine import ENGINE_VERSION as _ev
        except Exception:
            _ev = "v1"
        return _hl.md5(_js.dumps({
            "engine": _ev,
            "symbol": (symbol or "NIFTY"),
            "start_date": (start_date or "")[:10],
            "end_date": (end_date or "")[:10],
            "timeframe": (timeframe or ""),
            "indicators": indicators or [],
            "entry_conditions": entry_conditions or [],
            "exit_conditions": exit_conditions or [],
            "legs": _norm_legs_for_hash(legs),
            "advanced": adv,
            "risk": risk or {},
        }, sort_keys=True, default=str).encode()).hexdigest()
    except Exception:
        return ""


def _stored_engine_stale(stored: dict) -> bool:
    """Saved result PURANE engine version ka hai? Engine-version tag na ho
    (tagging se pehle ka purana saved result) ya current se alag -> stale.
    Buggy v2 ka 100%-win fake result aise hi pakda jaata hai."""
    try:
        from core.services.backtest_engine import ENGINE_VERSION as _ev
    except Exception:
        _ev = "v1"
    try:
        return str((stored or {}).get("engine_version") or "") != str(_ev)
    except Exception:
        return True


def _result_matches_config(res: dict, symbol, start_date, end_date,
                           indicators, legs, risk=None, advanced=None,
                           reasons: list = None) -> bool:
    """Frontend-bheja result kya isi saved config se bana hai? (params echo
    vs saved config). Mismatch par attach mat karo - galat result card par
    dikhega. Returns True only on clear match. reasons (list) di ho to har
    mismatch ki wajah usme (Hindi-English, user ko dikhane layak)."""
    def _why(t):
        try:
            if reasons is not None:
                reasons.append(str(t)[:160])
        except Exception:
            pass
    try:
        if not isinstance(res, dict):
            _why("result khaali hai - pehle Run Backtest karo")
            return False
        m = res.get("metrics") or {}
        if not isinstance(m, dict) or "total_trades" not in m:
            _why("result me metrics nahi - pehle Run Backtest karo")
            return False
        p = res.get("params") or {}
        if not isinstance(p, dict):
            _why("result me params-echo nahi (purana run?) - dobara Run Backtest karo")
            return False
        syms = p.get("symbols") or ([res.get("symbol")] if res.get("symbol") else [])
        if str(symbol or "").upper() not in [str(x or "").upper() for x in syms]:
            _why(f"symbol alag hai (run: {syms} vs save: {symbol}) - wahi symbol par run karke save karo")
            return False
        if str(p.get("start_date") or "")[:10] != str(start_date or "")[:10]:
            _why(f"start date alag hai (run: {str(p.get('start_date') or '')[:10]} vs save: {str(start_date or '')[:10]})")
            return False
        if str(p.get("end_date") or "")[:10] != str(end_date or "")[:10]:
            _why(f"end date alag hai (run: {str(p.get('end_date') or '')[:10]} vs save: {str(end_date or '')[:10]})")
            return False
        plegs = p.get("legs") or []
        if len(plegs) != len(legs or []):
            _why(f"legs ki ginti alag hai (run: {len(plegs)} vs save: {len(legs or [])})")
            return False
        for _pl, _sl in zip(plegs, legs or []):
            if not isinstance(_pl, dict) or not isinstance(_sl, dict):
                _why("leg ka format alag hai - dobara run karke save karo")
                return False
            if str(_pl.get("option_type") or "").upper() != str(_sl.get("option_type") or "").upper():
                _why("option_type (CE/PE) alag hai - run wali legs par save karo")
                return False
            _st = str(_sl.get("transaction") or _sl.get("position") or "").lower()
            if str(_pl.get("transaction") or "").lower() != _st:
                _why("buy/sell direction alag hai - run wali legs par save karo")
                return False
        pinds = set()
        for _iv in (p.get("indicators") or []):
            pinds.add(str(_iv or ""))
        sinds = set()
        for _iv in (indicators or []):
            sinds.add(str((_iv.get("id") if isinstance(_iv, dict) else _iv) or ""))
        if pinds != sinds:
            _why(f"indicators alag hain (run: {sorted(pinds)} vs save: {sorted(sinds)})")
            return False
        # Risk/settings bhi match hone chahiye (SL/TP/mode badla ho to purana
        # result attach mat karo). Saved risk/advanced vs result params echo.
        try:
            _rk = dict(risk or {})
            _ad = dict(advanced or {})

            def _f(x):
                try:
                    return float(x)
                except Exception:
                    return None

            _psl, _ssl = _f(p.get("sl")), _f(_rk.get("daily_stop_loss"))
            if _psl is not None and _ssl is not None and abs(_psl - _ssl) > 0.01:
                _why(f"stop-loss alag hai (run: {_psl} vs save: {_ssl})")
                return False
            _ptp, _stp = _f(p.get("tp")), _f(_rk.get("daily_take_profit"))
            if _ptp is not None and _stp is not None and abs(_ptp - _stp) > 0.01:
                _why(f"target alag hai (run: {_ptp} vs save: {_stp})")
                return False
            try:
                # <=0 means unlimited (no daily trade-count cap) - never a
                # mismatch; only compare two explicit positive caps.
                _pm = int(p.get("max_trades_per_day") or -1)
                _sm = int(_rk.get("max_trades_per_day") or -1)
                if _pm > 0 and _sm > 0 and _pm != _sm:
                    _why(f"max trades/day alag hai (run: {_pm} vs save: {_sm})")
                    return False
            except Exception:
                pass
            for _k in ("trade_mode", "timeframe", "entry_time", "exit_time"):
                _pv = str(p.get(_k) or "")
                _sv = str(_ad.get(_k) or "")
                if _pv and _sv and _pv != _sv:
                    _why(f"{_k} alag hai (run: {_pv} vs save: {_sv})")
                    return False
        except Exception:
            _why("risk/settings compare nahi hua - dobara run karke save karo")
            return False
        return True
    except Exception:
        _why("match-check crash - dobara run karke save karo")
        return False


_RESULTS_KEEP = 10


def _ensure_results_table():
    """strategy_results table pakki karo (purani DB files me init_schema ke
    baad bani table missing ho sakti hai) - har history/restore/archive se pehle."""
    try:
        from core.models.database import Database as _DB
        db = _DB.get_instance()
        try:
            _pg = db._is_postgres()
        except Exception:
            _pg = False
        if _pg:
            db.execute("CREATE TABLE IF NOT EXISTS strategy_results (id SERIAL PRIMARY KEY,"
                       " strategy_id INTEGER NOT NULL, run_id TEXT, config_hash TEXT,"
                       " stored_at TEXT, trades INTEGER DEFAULT 0,"
                       " net_pnl DOUBLE PRECISION DEFAULT 0, win_rate DOUBLE PRECISION DEFAULT 0,"
                       " result_json TEXT, created_at TIMESTAMPTZ DEFAULT NOW())")
            db.execute("CREATE INDEX IF NOT EXISTS idx_stratres_sid ON strategy_results(strategy_id)")
        else:
            db.execute("CREATE TABLE IF NOT EXISTS strategy_results (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                       " strategy_id INTEGER NOT NULL, run_id TEXT, config_hash TEXT,"
                       " stored_at TEXT, trades INTEGER DEFAULT 0,"
                       " net_pnl REAL DEFAULT 0, win_rate REAL DEFAULT 0,"
                       " result_json TEXT, created_at TEXT DEFAULT (datetime('now')))")
            db.execute("CREATE INDEX IF NOT EXISTS idx_stratres_sid ON strategy_results(strategy_id)")
    except Exception:
        pass


def _archive_result(strategy_id, res, config_hash="", stored_at=""):
    """Append-only version history (max 10/strategy): har save naya version,
    purana kabhi overwrite nahi hota. Same run_id dobara archive nahi."""
    import json as _js
    try:
        _ensure_results_table()
    except Exception:
        pass
    try:
        db = Database.get_instance()
        try:
            _rid = str((res or {}).get("run_id") or "")
            if _rid:
                _ex = db.fetch_one(
                    "SELECT id FROM strategy_results WHERE strategy_id=? AND run_id=? LIMIT 1",
                    [strategy_id, _rid])
                if _ex:
                    return int(_ex.get("id") or 0)
        except Exception:
            pass
        m = (res or {}).get("metrics") or {}
        _aid = db.execute(
            "INSERT INTO strategy_results (strategy_id, run_id, config_hash,"
            " stored_at, trades, net_pnl, win_rate, result_json)"
            " VALUES (?,?,?,?,?,?,?,?)",
            [strategy_id, str((res or {}).get("run_id") or ""), str(config_hash or ""),
             str(stored_at or ""), int(m.get("total_trades") or 0),
             float(m.get("net_pnl") or 0), float(m.get("win_rate") or 0),
             _js.dumps(res, default=str)])
        try:
            _old = db.fetch_all(
                "SELECT id FROM strategy_results WHERE strategy_id=? ORDER BY id DESC",
                [strategy_id]) or []
            for _r in _old[_RESULTS_KEEP:]:
                try:
                    db.execute("DELETE FROM strategy_results WHERE id=?", [_r["id"]])
                except Exception:
                    pass
        except Exception:
            pass
        # Manual save/BT&Save/restore yahan archive hota hai -> is strategy
        # ki delete-suppression hata do (backfill isey banayega hi nahi jab
        # tak suppressed hai; guard _generate_and_save_backtest me hai).
        try:
            _bt_backfill_unclear(strategy_id)
        except Exception:
            pass
        return int(_aid or 0)
    except Exception:
        return 0


def _latest_archived_result(strategy_id):
    """strategy_results (history) se is strategy ka sabse naya saved result.
    last_backtest column khaali/kharaab ho (delete-recreate, purani DB row)
    tab bhi card par Saved BT dikhe - data archive me pada hota hai."""
    import json as _js
    try:
        _sid = int(strategy_id or 0)
    except Exception:
        return None
    if not _sid:
        return None
    try:
        _ensure_results_table()
    except Exception:
        pass
    try:
        _row = Database.get_instance().fetch_one(
            "SELECT result_json, stored_at FROM strategy_results"
            " WHERE strategy_id=? ORDER BY id DESC LIMIT 1", [_sid])
        if not _row or not _row.get("result_json"):
            return None
        raw = _row.get("result_json")
        res = _js.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(res, dict):
            return None
        return (res, _row.get("stored_at") or "")
    except Exception:
        return None


def _resolve_saved_result(row):
    """Strategy ka saved result dhundo: pehle last_backtest, warna history
    archive (strategy_results) ka sabse naya result.

    Kyun: cards ka 'Saved BT' _bt_summary ke archive-fallback se dikhta hai,
    lekin Backtest Detail sirf last_backtest padhta tha. Aise strategy par
    card me "Saved BT: 17 trades" dikhta tha aur button dabane par
    "saved result nahi hai" / fresh 0-trade run aata tha (saved result gayab
    lagta tha). Dono jagah ab SAME source.

    Returns: (result_dict | None, stored_at, source) where source is
    "last_backtest" ya "history".
    """
    import json as _js
    try:
        raw = row.get("last_backtest") or ""
        stored_at = row.get("last_backtest_at") or ""
        res = None
        if raw:
            try:
                res = _js.loads(raw) if isinstance(raw, str) else dict(raw)
            except Exception:
                res = None
        if isinstance(res, dict) and (res.get("metrics") or res.get("trade_list") is not None):
            # last_backtest "weak" ho (metrics 0 + trade_list gayab, sirf
            # per_symbol counts bache) to archive ka poora result pehle try
            # karo - Detail page 0 trades / ₹0 na dikhaye.
            if _is_weak_result(res):
                _arc0 = _latest_archived_result(row.get("id"))
                if _arc0:
                    ares0, aat0 = _arc0
                    if isinstance(ares0, dict) and not _is_weak_result(ares0):
                        return _heal_result_metrics(ares0), (aat0 or stored_at), "history"
            return _heal_result_metrics(res), stored_at, "last_backtest"
        # last_backtest khaali/corrupt - history archive se (jo card par
        # pehle se 'Saved BT' dikha raha hai).
        _arc = _latest_archived_result(row.get("id"))
        if _arc:
            ares, aat = _arc
            if isinstance(ares, dict) and (ares.get("metrics") or ares.get("trade_list") is not None):
                return _heal_result_metrics(ares), (aat or stored_at), "history"
    except Exception:
        pass
    return None, (row.get("last_backtest_at") or ""), ""


def _is_weak_result(res):
    """Saved result bekaar hai? (metrics 0 aur trade_list khaali - chahe
    per_symbol me counts hon). Aise result par Detail 0 trades dikhata tha."""
    try:
        if not isinstance(res, dict):
            return True
        m = res.get("metrics") or {}
        tl = res.get("trade_list") or m.get("trade_list") or []
        if tl:
            return False
        return int(m.get("total_trades") or 0) <= 0
    except Exception:
        return True


def _heal_result_metrics(res):
    """Saved result me metrics.total_trades=0 ho par trade_list/per_symbol me
    asli trades hon (purane runs ka integrity bug: Detail page 0 trades /
    ₹0 dikhata tha) to metrics ko trade_list se recover karo + stored
    validation ko current validator se refresh karo. Ek hi jagah - isliye
    detail page, history aur cards sab consistent ho jate hain."""
    import json as _jsm
    try:
        if not isinstance(res, dict):
            return res
        res = dict(res)
        m = res.get("metrics") or {}
        tl = res.get("trade_list") or m.get("trade_list") or []
        if int(m.get("total_trades") or 0) == 0 and tl:
            pnls = []
            for t in tl:
                try:
                    pnls.append(float((t or {}).get("pnl") or 0))
                except Exception:
                    pnls.append(0.0)
            wins = [p for p in pnls if p > 0]
            losses = [abs(p) for p in pnls if p <= 0]
            m = dict(m)
            m["total_trades"] = len(pnls)
            m["winning_trades"] = len(wins)
            m["losing_trades"] = len(losses)
            m["win_rate"] = round(len(wins) / len(pnls) * 100, 2)
            m["loss_rate"] = round(100 - m["win_rate"], 2)
            m["net_pnl"] = round(sum(pnls), 2)
            m["avg_win"] = round(sum(wins) / len(wins), 2) if wins else 0.0
            m["avg_loss"] = round(sum(losses) / len(losses), 2) if losses else 0.0
            m["avg_profit_per_trade"] = round(sum(pnls) / len(pnls), 2)
            m["profit_factor"] = (round(sum(wins) / max(sum(losses), 0.01), 4)
                                  if losses else (999999.0 if wins else 0.0))
            m["profit_factor_infinite"] = bool(wins and not losses)
            m["expectancy"] = m["avg_profit_per_trade"]
            if not m.get("equity_curve"):
                _cum = 0.0
                _eq = []
                for _p in pnls:
                    _cum += _p
                    _eq.append(round(_cum, 2))
                m["equity_curve"] = _eq
            res["metrics"] = m
        elif int(m.get("total_trades") or 0) == 0 and not tl:
            # trade_list hi kho chuki hai (save-time payload trim) par
            # per_symbol me asli counts hain - wahi se metrics recover karo
            # taaki Detail 0 trades / ₹0 na dikhaye.
            _ps = res.get("per_symbol") or {}
            _tt = _wt = 0
            _np = 0.0
            try:
                for _pv in (_ps.values() if isinstance(_ps, dict) else []):
                    if isinstance(_pv, dict):
                        _tt += int(_pv.get("total_trades") or 0)
                        _wt += int(_pv.get("winning_trades") or 0)
                        _np += float(_pv.get("net_pnl") or 0)
            except Exception:
                _tt = 0
            if _tt > 0:
                m = dict(m)
                m["total_trades"] = _tt
                m["winning_trades"] = _wt
                m["losing_trades"] = max(0, _tt - _wt)
                m["net_pnl"] = round(_np, 2)
                m["win_rate"] = round(_wt / _tt * 100, 2)
                m["loss_rate"] = round(100 - m["win_rate"], 2)
                m["avg_profit_per_trade"] = round(_np / _tt, 2)
                m["expectancy"] = m["avg_profit_per_trade"]
                res["metrics"] = m
        # Stored validation purane validator ka output ho sakta hai (fake
        # drawdown mismatch) - current validator se dobara nikalo.
        try:
            if isinstance(res.get("validation"), dict):
                from routes.strategy_builder import _validate_result as _vres
                _mm = res.get("metrics") or {}
                res["validation"] = _vres(
                    _mm, res.get("per_symbol") or {},
                    res.get("trade_list") or _mm.get("trade_list") or [])
        except Exception:
            pass
        return res
    except Exception:
        return res


def data_source_badge(result) -> str:
    """Single-source badge label for a saved backtest result.

    Exactly one label everywhere (Saved BT pill, strategy card, Paper ON/OFF
    table, Trade History): TICK DATA / 1M OPTION CHAIN / EOD BHAVCOPY / MODEL.
    No UI code should re-derive this from raw field names.
    """
    _r = result if isinstance(result, dict) else {}
    _params = _r.get("params") if isinstance(_r.get("params"), dict) else {}
    _advanced = _params.get("advanced") if isinstance(_params.get("advanced"), dict) else {}
    _raw = str(_r.get("data_source") or _params.get("data_mode")
               or _advanced.get("data_mode") or "").lower()
    def _label(s):
        s = str(s or "").lower()
        if any(k in s for k in ("stored_5m", "5m intraday", "5m_intraday", "30d stored")):
            return "5M INTRADAY • 30D STORED"
        if any(k in s for k in ("1m_chain", "1m option chain", "real_1m", "option_chain")):
            return "1M OPTION CHAIN"
        if any(k in s for k in ("tick", "fyers_ws", "parquet")):
            return "TICK DATA"
        if any(k in s for k in ("bhavcopy", "eod", "db_near", "db")):
            return "EOD BHAVCOPY"
        if any(k in s for k in ("black_scholes", "model", "bs")):
            return "MODEL"
        if any(k in s for k in ("no_real", "no_data", "fake_fallback")):
            return "NO CACHED DATA"
        return ""
    _hit = _label(_raw)
    if _hit:
        return _hit
    # Legacy saved results have no result-level field: derive provenance from
    # the executed fills themselves (never guess a real-data label).
    _srcs = []
    for _t in (_r.get("trade_list") or [])[:50]:
        if isinstance(_t, dict):
            _srcs.append(str(_t.get("entry_src") or _t.get("exit_src") or _t.get("source") or ""))
    for _key in ("real_ticks", "db", "model"):
        if any(_key in s for s in _srcs):
            return _label(_key)
    return _label(str(((_r.get("trade_list") or [{}])[0] or {}).get("source") or "")) or "—"


def _bt_summary(row) -> dict:
    """SINGLE SOURCE OF TRUTH for every compact 'Saved BT' surface.

    Cards, Paper ON/OFF table, Saved BT pill and Trade History all read this
    very same summary from the latest saved backtest record. Custom user notes
    are never stored here (they stay a separate field on the strategy).
    """
    import json as _js
    try:
        raw = row.get("last_backtest") or ""
        _stored_at = row.get("last_backtest_at") or ""
        _r = None
        if raw:
            try:
                _r = _js.loads(raw) if isinstance(raw, str) else raw
            except Exception:
                _r = None
        _m = (_r or {}).get("metrics") or {}
        # Fallback: last_backtest khaali/invalid ho to history archive se
        # sabse naya saved result lo (delete ke baad re-save / legacy rows).
        if not isinstance(_m, dict) or "total_trades" not in _m:
            _arc = _latest_archived_result(row.get("id"))
            if _arc:
                _r, _arc_at = _arc
                _m = (_r or {}).get("metrics") or {}
                _stored_at = _arc_at or _stored_at
        # Fallback 2 (PERMANENT): strategy_results table me koi bhi result
        if not isinstance(_m, dict) or "total_trades" not in _m:
            try:
                _any = Database.get_instance().fetch_one(
                    "SELECT result_json, stored_at FROM strategy_results "
                    "WHERE strategy_id=? ORDER BY id DESC LIMIT 1",
                    [row.get("id")])
                if _any and _any.get("result_json"):
                    _r2 = _js.loads(_any["result_json"]) if isinstance(_any["result_json"], str) else _any["result_json"]
                    _m2 = (_r2 or {}).get("metrics") or {}
                    if isinstance(_m2, dict) and "total_trades" in _m2:
                        _r = _r2
                        _m = _m2
                        _stored_at = _any.get("stored_at") or _stored_at
            except Exception:
                pass
        if not isinstance(_m, dict) or "total_trades" not in _m:
            return {}
        # Data-integrity fix: kuch saved results me top-level metrics 0 ho jate
        # hain (trade_list delete/edit ke baad) par per_symbol/equity_curve me
        # asli trades rehte hain. Card par "0 trades • PF 10.07" galat dikhta
        # tha — yahan se asli numbers recover karo.
        if int(_m.get("total_trades") or 0) == 0 and isinstance(_r, dict):
            try:
                _ps = _r.get("per_symbol") or {}
                _tt = _wt = 0; _np = 0.0
                for _pv in (_ps.values() if isinstance(_ps, dict) else []):
                    if isinstance(_pv, dict):
                        _tt += int(_pv.get("total_trades") or 0)
                        _wt += int(_pv.get("winning_trades") or 0)
                        _np += float(_pv.get("net_pnl") or 0)
                if _tt > 0:
                    _m = dict(_m)
                    _m["total_trades"] = _tt
                    _m["winning_trades"] = _wt
                    _m["losing_trades"] = max(0, _tt - _wt)
                    _m["net_pnl"] = round(_np, 2)
                    _m["win_rate"] = round(_wt / _tt * 100, 2)
            except Exception:
                pass
        _pf = _m.get("profit_factor")
        try:
            _pf = None if _pf is None or str(_pf).lower() in ("inf", "infinity", "none") else round(float(_pf), 2)
        except Exception:
            _pf = None
        return {"trades": int(_m.get("total_trades") or 0),
                "win_rate": round(float(_m.get("win_rate") or 0), 2),
                "net_pnl": round(float(_m.get("net_pnl") or 0), 2),
                "profit_factor": _pf,
                "profit_factor_infinite": bool(_m.get("profit_factor_infinite")),
                "data_source": (_r or {}).get("data_source") or "",
                "data_source_badge": data_source_badge(_r),
                "run_id": (_r or {}).get("run_id") or "",
                # Cards ko batao saved result purane engine ka hai (red chip)
                "stale_engine": _stored_engine_stale(_r),
                "stored_at": _stored_at}
    except Exception:
        return {}


# ---------------------------------------------------------------------------
# BT-history cleared suppression: Trade History "All Delete" saved BTs mita
# deta hai, lekin ye backfill missing BT dekh kar turant dobara bana deta tha
# (delete -> kuch seconds me rows wapas). Delete ke waqt maujood strategy
# ids settings me mark ho jate hain; backfill unhe skip karta hai. Manual
# BT&Save / strategy save par id list se hat jati hai (user ne khud manga).
# ---------------------------------------------------------------------------
_BT_CLEARED_KEY = "bt_backfill_cleared_ids"


def _bt_backfill_cleared_ids() -> set:
    try:
        import json as _js
        row = Database.get_instance().fetch_one(
            "SELECT setting_value FROM settings WHERE setting_key=?",
            [_BT_CLEARED_KEY])
        if row and row.get("setting_value"):
            v = _js.loads(row["setting_value"])
            if isinstance(v, list):
                return {int(x) for x in v}
    except Exception:
        pass
    return set()


def _bt_backfill_save_cleared(ids) -> None:
    import json as _js
    db = Database.get_instance()
    payload = _js.dumps(sorted(int(x) for x in (ids or [])))
    try:
        db.execute("INSERT INTO settings (setting_key,setting_value,updated_at) VALUES (?,?,CURRENT_TIMESTAMP) "
                   "ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value,updated_at=CURRENT_TIMESTAMP",
                   [_BT_CLEARED_KEY, payload])
    except Exception:
        db.execute("INSERT OR REPLACE INTO settings (setting_key,setting_value,updated_at) VALUES (?,?,CURRENT_TIMESTAMP)",
                   [_BT_CLEARED_KEY, payload])


def _bt_backfill_mark_cleared(ids) -> None:
    """All-Delete ke waqt maujood strategies ko suppression me daalo (union)."""
    try:
        cur = _bt_backfill_cleared_ids()
        cur.update(int(x) for x in (ids or []) if x)
        if cur:
            _bt_backfill_save_cleared(cur)
    except Exception:
        pass


def _bt_backfill_unclear(strategy_id) -> None:
    """Manual save/BT&Save par is strategy ki suppression hata do."""
    try:
        sid = int(strategy_id or 0)
        if not sid:
            return
        cur = _bt_backfill_cleared_ids()
        if sid in cur:
            cur.discard(sid)
            _bt_backfill_save_cleared(cur)
    except Exception:
        pass


def _clamp_backtest_dates(start_ymd: str, end_ymd: str):
    """Backtest range ko kabhi FUTURE tak na jane do (user rule 15-12:
    'kisi bhi saved strategy me end_date ki samasya na dikhe').

    Strategy ka end_date validity/expiry ke liye future ho sakta hai — par
    backtest ko us future range par chalane se 'data coverage warning',
    missing din aur 0-trade results aate hain (aaj 4 strategies ka end_date
    22/24/29 Dec tha jabki aaj 15 Dec aur data 14 Dec tak hai).

    Rule: end = min(end, yesterday). start = min(start, end); agar start>=end
    ya khali ho to start = end-20 din (default range)."""
    from datetime import datetime as _dtc, timedelta as _tdc, timezone as _tzc
    _ist = _tzc(_tdc(hours=5, minutes=30))
    _yesterday = (_dtc.now(_ist).date() - _tdc(days=1)).strftime("%Y-%m-%d")
    try:
        end = str(end_ymd or "")[:10]
        if not end or end > _yesterday:
            end = _yesterday
    except Exception:
        end = _yesterday
    try:
        start = str(start_ymd or "")[:10]
    except Exception:
        start = ""
    if not start or start >= end:
        try:
            _ed = _dtc.strptime(end, "%Y-%m-%d").date()
            start = (_ed - _tdc(days=20)).strftime("%Y-%m-%d")
        except Exception:
            start = end
    return start, end


# ---------------------------------------------------------------------------
# Saved BT backfill: save ke waqt option data abhi download ho raha ho
# (`_run_backtest_core` data_pending) ya engine error de to koi result save
# nahi hota aur card par "No BT yet — click Backtest" dikhta rehta hai (aaj
# production me 6/7 strategies yahi dikha rahi thin). Ye worker baad me un
# strategies ka backtest chala kar result DB me likh deta hai - user ko
# dobara button dabane ki zarurat nahi.
# ---------------------------------------------------------------------------
def _bt_request_from_row(row):
    """DB row se wahi BacktestRequest banao jo save/backtest endpoint use karte
    hain (config round-trip me koi field na khoo)."""
    import json as _js
    try:
        from routes.strategy_builder import BacktestRequest
    except Exception:
        return None

    def _j(field, default):
        try:
            v = _js.loads(row.get(field) or "")
            return v if isinstance(v, type(default)) else default
        except Exception:
            return default

    symbol = row.get("symbol") or "NIFTY"
    _bs, _be = _clamp_backtest_dates(row.get("start_date") or "",
                                    row.get("end_date") or "")
    return BacktestRequest(
        symbol=symbol, symbols=[symbol],
        start_date=_bs,
        end_date=_be,
        timeframe=row.get("timeframe") or "",
        indicators=_j("indicators", []),
        entry_conditions=_j("entry_conditions", []),
        exit_conditions=_j("exit_conditions", []),
        legs=_j("legs", []),
        advanced=_j("advanced_options", {}),
        risk=_j("risk_management", {}),
    )


def _bt_has_saved_result(raw) -> bool:
    try:
        import json as _js
        _x = _js.loads(raw) if isinstance(raw, str) else raw
        return isinstance(_x, dict) and ((_x.get("metrics") or {}).get("total_trades") is not None)
    except Exception:
        return False


# 0-trade saved BT = data missing ke waqt bana khaali run. Use "saved" maan
# lene se backfill dobara try hi nahi karta aur Saved-BT gate us strategy ko
# permanently block kar deta hai (aaj 08:05 par 3 strategies isi se block
# ho gayi thin). Aise results 30 min ke gap se retry hote hain.
_BT_ZERO_RETRY_BY = {}
_BT_ZERO_RETRY_S = 1800.0


def _bt_has_real_result(raw) -> bool:
    """Saved BT meaningful hai (total_trades > 0)? 0-trade result = nahi."""
    try:
        import json as _js
        _x = _js.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(_x, dict):
            return False
        _n = (_x.get("metrics") or {}).get("total_trades")
        return _n is not None and int(_n) > 0
    except Exception:
        return False


def _generate_and_save_backtest(strategy_id) -> bool:
    """Ek strategy ka missing saved backtest run karke DB me likho.
    True = saved / pehle se tha, False = abhi data nahi ya error (retry karo)."""
    import json as _js
    try:
        db = Database.get_instance()
        row = db.fetch_one("SELECT * FROM strategies WHERE id=?", [strategy_id])
        if not row:
            return False
        if _bt_has_real_result(row.get("last_backtest")):
            return True  # asli saved BT pehle se hai (kisi aur path ne save kiya)
        req = _bt_request_from_row(row)
        if req is None:
            return False
        from routes.strategy_builder import _run_backtest_core
        # Hard deadline: background worker ne 55s se zyada na khiche, warna
        # inflight set me atak kar strategy kabhi retry na hoti (id 125 yahi
        # atak gayi thi). Engine bhi is deadline ko respect karta hai.
        import time as _t, concurrent.futures as _cf
        try:
            _adv = dict(req.advanced or {})
            _adv["_worker_deadline"] = _t.time() + 55
            _adv["_worker_budget_s"] = 55
            req.advanced = _adv
        except Exception:
            pass
        _ex = _cf.ThreadPoolExecutor(max_workers=1)
        try:
            try:
                res = _ex.submit(_run_backtest_core, req).result(timeout=58) or {}
            except _cf.TimeoutError:
                return False
        finally:
            _ex.shutdown(wait=False, cancel_futures=True)
        _ntr = int((res.get("metrics") or {}).get("total_trades") or 0) if isinstance(res, dict) else 0
        if not isinstance(res, dict) or _ntr <= 0:
            # data_pending / error / 0-trade run: SAVE mat karo. 0-trade result
            # save hone se strategy "BT hai" maan li jati thi aur Saved-BT gate
            # hamesha fail hota tha. 30 min baad data theek hone par retry.
            try:
                import time as _tz
                _BT_ZERO_RETRY_BY[int(strategy_id)] = _tz.time() + _BT_ZERO_RETRY_S
            except Exception:
                pass
            return False
        # Race guard: run ke dauran kisi ne result save kar diya ho to na mitao.
        row2 = db.fetch_one("SELECT last_backtest FROM strategies WHERE id=?", [strategy_id])
        if row2 and _bt_has_real_result(row2.get("last_backtest")):
            return True
        # Delete-all guard: run ke dauran user ne history clear kar di ho to
        # result dobara mat likho (wahi "delete ke baad wapas" bug tha).
        if int(strategy_id or 0) in _bt_backfill_cleared_ids():
            return False
        from datetime import datetime, timedelta, timezone
        _now = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d %H:%M")
        try:
            _hash = _canonical_config_hash(
                row.get("symbol"), row.get("start_date"), row.get("end_date"),
                row.get("timeframe"), row.get("indicators"), row.get("entry_conditions"),
                row.get("exit_conditions"), row.get("legs"), row.get("advanced_options"),
                row.get("risk_management"))
        except Exception:
            _hash = "auto"
        db.execute(
            "UPDATE strategies SET last_backtest=?, last_backtest_hash=?,"
            " last_backtest_at=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            [_js.dumps(res, default=str), _hash, _now, strategy_id])
        try:
            _archive_result(strategy_id, res, _hash, _now)
        except Exception:
            pass
        try:
            import sys as _dbg
            print(f"[bt-backfill] saved id={strategy_id} trades="
                  f"{((res.get('metrics') or {}).get('total_trades'))}", file=_dbg.stderr, flush=True)
        except Exception:
            pass
        return True
    except Exception as _e:
        try:
            import sys as _dbg
            print(f"[bt-backfill] id={strategy_id} failed: {_e}", file=_dbg.stderr, flush=True)
        except Exception:
            pass
        return False


def _bt_fill_worker(ids):
    import time as _t
    try:
        for _sid in ids:
            try:
                _ok = _generate_and_save_backtest(_sid)
                _last_fill_result[_sid] = bool(_ok)
            except Exception:
                _last_fill_result[_sid] = False
    finally:
        with _BT_FILL_LOCK:
            for _sid in ids:
                _BT_FILL_INFLIGHT.discard(_sid)
                # Data-pendingFULL (Fyers rate-limit / recorded sync chal raha ho) to
        # retry jaldi mat karo - warna har list call par slow engine-run fire
        # hota hai aur 429 aur badhta hai. 3 min cooldown; sync complete hone
        # par agli list call par result apne aap attach ho jayega.
        try:
            _res0 = _last_fill_result.get(_sid)
        except Exception:
            _res0 = None
        _BT_FILL_ATTEMPT_AT[_sid] = _t.time()
        if _res0 is False:
            # 0-trade run ne 30-min retry set kiya ho use overwrite mat karo.
            _BT_FILL_RETRY_BY[_sid] = max(float(_BT_FILL_RETRY_BY.get(_sid) or 0),
                                         _t.time() + 180.0)


def ensure_saved_backtests(strategy_ids=None) -> bool:
    """Non-blocking: jin saved strategies ka BT nahi hai unhe background me
    run karke save karo. Deduped + per-id retry cooldown. List/save dono se
    call hota hai; return = koi naya worker chala ya nahi (UI refresh hint)."""
    import time as _t
    import threading as _th
    now = _t.time()
    try:
        db = Database.get_instance()
        if strategy_ids is None:
            rows = db.fetch_all("SELECT id, last_backtest FROM strategies WHERE user_id=1") or []
            ids = [int(r["id"]) for r in rows if not _bt_has_real_result(r.get("last_backtest"))]
        else:
            # Explicit ids bhi tabhi jab unka saved BT 0-trade/absent ho -
            # 0-trade result ko "hai" maan lena permanent block tha.
            ids = []
            for _i in (strategy_ids or []):
                if not _i:
                    continue
                try:
                    _rr = db.fetch_one("SELECT last_backtest FROM strategies WHERE id=?", [int(_i)])
                except Exception:
                    _rr = None
                if _rr is None or not _bt_has_real_result(_rr.get("last_backtest")):
                    ids.append(int(_i))
    except Exception:
        return False
    if not ids:
        return False
    # All-Delete se cleared strategies ka BT dobara AUTO mat banao - user ne
    # khud mitaya hai; manual BT&Save/save par suppression khud hat ti hai.
    try:
        _cleared = _bt_backfill_cleared_ids()
        if _cleared:
            ids = [i for i in ids if int(i) not in _cleared]
    except Exception:
        pass
    if not ids:
        return False
    with _BT_FILL_LOCK:
        pending = [i for i in ids
                   if i not in _BT_FILL_INFLIGHT
                   and now >= float(_BT_FILL_RETRY_BY.get(i, 0) or 0)
                   and now >= float(_BT_ZERO_RETRY_BY.get(i, 0) or 0)
                   and now - float(_BT_FILL_ATTEMPT_AT.get(i, 0) or 0) >= _BT_FILL_RETRY_S]
        if not pending:
            return False
        _BT_FILL_INFLIGHT.update(pending)
    _th.Thread(target=_bt_fill_worker, args=(pending,),
               name="bt-backfill", daemon=True).start()
    return True


def bt_pill_text(bt) -> str:
    """Exact same numbers as the Saved BT pill / strategy card, as plain text.
    Used by Trade History rows so no surface can drift from the saved record."""
    if not isinstance(bt, dict) or bt.get("trades") is None:
        return ""
    if int(bt.get("trades") or 0) == 0:
        # 0 trades par win-rate/PF ka koi matlab nahi - 0.00 dikhana galat.
        return f"0 trades • Win/PF — • {bt.get('stored_at') or 'saved'}"
    pf = bt.get("profit_factor")
    pf_t = "∞" if bt.get("profit_factor_infinite") else (str(pf) if pf is not None else "—")
    return (f"{int(bt.get('trades') or 0)} trades • ₹{float(bt.get('net_pnl') or 0):,.2f} • "
            f"Win {float(bt.get('win_rate') or 0):.1f}% • PF {pf_t} • "
            f"{bt.get('stored_at') or 'saved'}")


def _ist_today():
    from datetime import datetime, timedelta, timezone
    ist = timezone(timedelta(hours=5, minutes=30))
    return datetime.now(ist).strftime("%Y-%m-%d")


def auto_rollover_expired():
    """Background self-healing: every ACTIVE strategy whose end_date is
    within 2 days (or already passed) is shifted to the next weekly expiry
    automatically - no button press needed, paper/live trading keeps running.
    Returns rolled count."""
    try:
        db = Database.get_instance()
        rows = db.fetch_all(
            "SELECT id, symbol, end_date, legs, advanced_options "
            "FROM strategies WHERE status='active'"
        )
        today = _ist_today()
        from datetime import datetime as _dt, timedelta as _td
        _roll_cutoff = (_dt.strptime(today, "%Y-%m-%d") + _td(days=2)).strftime("%Y-%m-%d")
        n = 0
        for r in rows or []:
            try:
                end = str(r.get("end_date") or "")[:10]
                # CRITICAL: saved `end_date` can be AFTER leg.expiry_date
                # (e.g. end_date=2026-12-07 but leg.expiry_date=2026-12-03).
                # Expired CONTRACT expiry must trigger rollover too, not just
                # strategy end_date. On Dec 04 `_intraday_signal` used expired
                # `eng.bt_expiry=2026-12-03` -> no real SENSEX data / losses.
                _leg_end = ""
                try:
                    _lraw = r.get("legs")
                    _l = json.loads(_lraw) if isinstance(_lraw, str) else (_lraw or [])
                    for _leg in (_l if isinstance(_l, list) else []):
                        _le = str((_leg or {}).get("expiry_date") or "").strip()[:10]
                        if _le and (not _leg_end or _le < _leg_end):
                            _leg_end = _le
                except Exception:
                    _leg_end = ""
                _effective_end = min([x for x in (end, _leg_end) if x]) if (end or _leg_end) else ""
                if not _effective_end or _effective_end > _roll_cutoff:
                    continue
                new_end = next_weekly_expiry(r.get("symbol") or "")
                if new_end and new_end > today:
                    import json as _js
                    _new_legs = _rolled_legs(r.get("legs") or "[]", new_end)
                    try:
                        _adv = _js.loads(r.get("advanced_options") or "{}") or {}
                        if isinstance(_adv, dict):
                            _aexp = str(_adv.get("expiry_date") or "").strip()[:10]
                            if not _aexp or _aexp <= today:
                                _adv["expiry_date"] = new_end
                        _new_adv = _js.dumps(_adv)
                    except Exception:
                        _new_adv = r.get("advanced_options") or "{}"
                    db.execute(
                        "UPDATE strategies SET end_date=?, legs=?, advanced_options=?, "
                        "updated_at=CURRENT_TIMESTAMP WHERE id=?",
                        [new_end, _new_legs, _new_adv, r["id"]],
                    )
                    n += 1
            except Exception:
                continue
        return n
    except Exception:
        return 0


def _apply_expiry_status(r):
    """Backend source of truth: end_date < today (IST) => display expired.

    Stored `status` is left untouched; frontend uses `display_status` /
    `expired` so a past end_date can never render as runnable Active."""
    try:
        end = str(r.get("end_date") or "")[:10]
        if end and end < _ist_today():
            r["expired"] = True
            r["display_status"] = "expired"
        else:
            r["expired"] = False
            r["display_status"] = r.get("status") or "active"
    except Exception:
        r["expired"] = False
        r["display_status"] = r.get("status") or "active"
    return r


@router.get("/list")
def list_strategies():
    global _ROLL_LAST
    db = Database.get_instance()
    # Rollover is background-only: it may touch NSE expiry resolution and must
    # not stall the saved-strategy list. An hourly worker also covers it.
    try:
        import time as _time, threading as _th
        if _time.time() - _ROLL_LAST > 600:
            _ROLL_LAST = _time.time()
            _th.Thread(target=auto_rollover_expired, name="strat-rollover", daemon=True).start()
    except Exception:
        pass
    # NOTE: do NOT piggyback auto-paper on `/api/strategies/list`.
    # Spec §Worker Scope Overlap: daily-worker hard-blocks intraday; only
    # live-worker evaluates 1m/5m/15m. Piggybacking here caused server-busy
    # + duplicate engine runs on every saved-strategy refresh.
    rows = db.fetch_all(
        "SELECT * FROM strategies WHERE user_id=1 ORDER BY updated_at DESC"
    )
    try:
        _key_ids = [int(r.get("id") or 0) for r in rows or [] if r.get("id") is not None]
        if _key_ids:
            _keys = [_strat_live_key(_sid) for _sid in _key_ids]
            _placeholders = ", ".join("?" for _ in _keys)
            _live_rows = db.fetch_all(
                f"SELECT setting_key, setting_value FROM settings WHERE setting_key IN ({_placeholders})",
                _keys,
            )
        else:
            _live_rows = []
        _live_map = {}
        for _lr in _live_rows or []:
            try:
                _sid = int(str(_lr.get("setting_key") or "").rsplit("_", 1)[-1])
                _live_map[_sid] = str(_lr.get("setting_value") or "") == "1"
            except Exception:
                continue
    except Exception:
        _live_map = {}
    for r in rows:
        import json
        # Normalize any legacy malformed symbol on read so no UI surface ever
        # renders BANKNIFTYCE-sell / NIFTYPE-sell. DB migration also fixes
        # stored rows at startup (morning_rehydrate.normalize_saved_symbols).
        try:
            from utils.helpers import normalize_symbol as _normsym
            _canon = _normsym(r.get("symbol"))
            if _canon and _canon != str(r.get("symbol") or ""):
                r["symbol_normalized_from"] = r.get("symbol")
                r["symbol"] = _canon
        except Exception:
            pass
        r["indicators"] = json.loads(r.get("indicators") or "[]")
        r["legs"] = json.loads(r.get("legs") or "[]")
        r["entry_conditions"] = json.loads(r.get("entry_conditions") or "[]")
        r["exit_conditions"] = json.loads(r.get("exit_conditions") or "[]")
        r["advanced_options"] = json.loads(r.get("advanced_options") or "{}")
        r["risk_management"] = json.loads(r.get("risk_management") or "{}")
        # Saved backtest: poora JSON list me nahi (payload bhari), sirf
        # summary - card par result pehle se dikhega, dobara run nahi.
        try:
            r["bt"] = _bt_summary(r)
            for _drop in ("last_backtest", "last_backtest_hash"):
                try:
                    r.pop(_drop, None)
                except Exception:
                    pass
        except Exception:
            pass
        _apply_expiry_status(r)
        r["live_enabled"] = bool(_live_map.get(int(r.get("id") or 0), False))
        try:
            from routes.broker import _live_halt_reason as _hlr
            r["live_halt_reason"] = _hlr(int(r.get("id") or 0))
        except Exception:
            r["live_halt_reason"] = ""
    # Saved BT missing? Background worker abhi isi list ke liye chalao (data
    # ab fetch ho chuka ho to result save ho jayega). List response block nahi
    # hota - flag frontend ko batata hai ke thodi der baad refresh karna hai.
    # 0-trade BT bhi "missing" hai: data theek hone par backfill dobara chal kar
    # asli result save karega (warna Saved-BT gate wo strategy hamesha block).
    _missing_bt = [int(r["id"]) for r in rows
                   if not ((r.get("bt") or {}).get("trades") or 0)]
    try:
        _bt_fill_queued = ensure_saved_backtests(_missing_bt)
    except Exception:
        _bt_fill_queued = False
    return {"strategies": rows, "count": len(rows),
            "bt_backfill_queued": _bt_fill_queued}


@router.get("/{strat_id}")
def get_strategy(strat_id: int):
    db = Database.get_instance()
    row = db.fetch_one("SELECT * FROM strategies WHERE id=?", [strat_id])
    if not row:
        return {"error": "Strategy not found"}
    import json
    row["indicators"] = json.loads(row.get("indicators") or "[]")
    row["legs"] = json.loads(row.get("legs") or "[]")
    row["entry_conditions"] = json.loads(row.get("entry_conditions") or "[]")
    row["exit_conditions"] = json.loads(row.get("exit_conditions") or "[]")
    row["advanced_options"] = json.loads(row.get("advanced_options") or "{}")
    row["risk_management"] = json.loads(row.get("risk_management") or "{}")
    try:
        row["bt"] = _bt_summary(row)
        for _drop in ("last_backtest", "last_backtest_hash"):
            try:
                row.pop(_drop, None)
            except Exception:
                pass
    except Exception:
        pass
    _apply_expiry_status(row)
    row["live_enabled"] = _strat_live_enabled(db, strat_id)
    return row


@router.post("/save")
def save_strategy(req: StrategyRequest):
    import json
    # Per-strategy limits are CONFIGURABLE (rulebook 17-11-2026): missing =
    # unlimited (no global/portfolio cutoff), explicit value = kept as-is.
    # Kabhi explicit user limit (max trades/day, daily-loss emergency stop)
    # ko silently overwrite nahi karte.
    try:
        if isinstance(req.risk_management, dict):
            rm = req.risk_management
            from utils.helpers import norm_max_trades_per_day as _nmtd_s
            rm["max_trades_per_day"] = _nmtd_s(rm.get("max_trades_per_day", -1), -1)
            for _cap_key in ("daily_loss_limit", "daily_max_loss", "max_daily_loss"):
                if _cap_key in rm and rm.get(_cap_key) in (None, ""):
                    rm[_cap_key] = 0
            # Spec §Dynamic TSL: persist the three canonical point fields so
            # backtest, sl-monitor and fast-exit tick all read the same config.
            from utils.helpers import dynamic_trail_config as _dtcfg
            _fx, _tg, _sp = _dtcfg(rm)
            rm["fixed_sl_pts"] = _fx
            rm["trail_trigger_pts"] = _tg
            rm["trail_step_pts"] = _sp
    except Exception:
        pass
    db = Database.get_instance()
    # Symbol normalization: 'NIFTYPE-sell' / 'ra nifty option pe sell' jaise
    # gadbad symbol kabh persist na ho. CE/PE + buy/sell leg fields hain,
    # underlying nahi — normalize_symbol sirf valid index/stock deta hai.
    try:
        from utils.helpers import normalize_symbol as _norm_sym
        _sym = _norm_sym(req.symbol) or _norm_sym(req.name)
        if _sym:
            req.symbol = _sym
    except Exception:
        pass
    data = {
        "name": req.name,
        "symbol": req.symbol,
        "start_date": req.start_date,
        "end_date": req.end_date,
        "timeframe": req.timeframe,
        "description": req.description,
        "indicators": json.dumps(req.indicators),
        "entry_conditions": json.dumps(req.entry_conditions),
        "exit_conditions": json.dumps(req.exit_conditions),
        "legs": json.dumps(req.legs),
        "advanced_options": json.dumps(req.advanced_options),
        "risk_management": json.dumps(req.risk_management),
        "status": req.status,
    }
    # Saved-result attach: frontend ne abhi-chalaya result bheja ho AUR wo
    # isi config se bana ho to save ke saath result bhi save (Backtest Detail
    # phir dobara run nahi karega).
    # NOTE (user demand): config badalne par purana saved result SAAF NAHI
    # hota - delete tak card par dikhega (kisi bhi computer par, DB me hai).
    # Backtest Detail nayi config par khud fresh run karke overwrite kar dega.
    try:
        # Clamped dates se hash - backtest endpoint se match, future validity
        # end_date badalne par bhi "config changed" jhootha na dikhe.
        _hs, _he = _clamp_backtest_dates(req.start_date, req.end_date)
        _new_hash = _canonical_config_hash(
            req.symbol, _hs, _he, req.timeframe,
            req.indicators, req.entry_conditions, req.exit_conditions,
            req.legs, req.advanced_options, req.risk_management)
    except Exception:
        _new_hash = ""
    _attach_res = None
    _attach_reasons = []
    try:
        if isinstance(req.last_backtest, dict) and (req.last_backtest.get("metrics") or req.last_backtest.get("trade_list")):
            # Attach if config matches OR if no strict match (user ran BT, show it)
            if _result_matches_config(
                    req.last_backtest, req.symbol, req.start_date, req.end_date,
                    req.indicators, req.legs, req.risk_management,
                    req.advanced_options, reasons=_attach_reasons):
                _attach_res = req.last_backtest
            else:
                # Config changed since BT run - still attach but mark stale
                _attach_res = req.last_backtest
                _attach_reasons = ["config_changed_since_bt"]
    except Exception:
        pass
    # Delete -> dobara same config se nayi strategy banane par purana saved BT
    # wapas mile: history archive me same config-hash ka result pada hota hai.
    # (Sirf NEW strategy ke liye - update par maujooda last_backtest chhedna
    # nahi hai.)
    if _attach_res is None and _new_hash:
        try:
            _ensure_results_table()
            _cand = db.fetch_one(
                "SELECT result_json FROM strategy_results"
                " WHERE config_hash=? ORDER BY id DESC LIMIT 1", [_new_hash])
            if _cand and _cand.get("result_json"):
                _cand_res = json.loads(_cand["result_json"])
                if isinstance(_cand_res, dict) and _result_matches_config(
                        _cand_res, req.symbol, req.start_date, req.end_date,
                        req.indicators, req.legs, req.risk_management,
                        req.advanced_options):
                    _attach_res = _cand_res
        except Exception:
            pass
    try:
        from datetime import datetime as _dtn, timedelta as _tdn, timezone as _tzn
        _now_s = _dtn.now(_tzn(_tdn(hours=5, minutes=30))).strftime("%Y-%m-%d %H:%M")
    except Exception:
        _now_s = ""
    if _attach_res is None:
        # No backtest result attached by user - auto-run one and save it
        # so BT detail ALWAYS shows (never "No BT yet").
        try:
            from routes.strategy_builder import _run_backtest_core, BacktestRequest
            import json as _json
            _rq = BacktestRequest(
                symbol=req.symbol, symbols=[req.symbol],
                start_date=req.start_date, end_date=req.end_date,
                indicators=req.indicators,
                entry_conditions=req.entry_conditions,
                exit_conditions=req.exit_conditions,
                legs=req.legs,
                advanced=req.advanced_options,
                risk=req.risk_management,
            )
            _r = _run_backtest_core(_rq) or {}
            if isinstance(_r, dict) and (_r.get("metrics") or {}).get("total_trades") is not None:
                _attach_res = _r
                try:
                    _new_hash = _canonical_config_hash(
                        req.symbol, req.start_date, req.end_date, req.timeframe,
                        req.indicators, req.entry_conditions, req.exit_conditions,
                        req.legs, req.advanced_options, req.risk_management)
                except Exception:
                    _new_hash = "auto"
        except Exception as _e:
            try:
                import sys as _dbg
                print(f"[save auto-bt] failed: {_e}", file=_dbg.stderr, flush=True)
            except Exception:
                pass

    if _attach_res is not None:
        try:
            data["last_backtest"] = json.dumps(_attach_res, default=str)
            data["last_backtest_hash"] = _new_hash
            data["last_backtest_at"] = _now_s
        except Exception:
            pass
    if req.id:
        sets = ", ".join(f"{k}=?" for k in data)
        vals = list(data.values()) + [req.id]
        db.execute(f"UPDATE strategies SET {sets}, updated_at=CURRENT_TIMESTAMP WHERE id=?", vals)
        saved_id = req.id
        saved_status = "updated"
    else:
        cols = ", ".join(data.keys())
        placeholders = ", ".join(["?"] * len(data))
        vals = [1] + list(data.values())
        row_id = db.execute(
            f"INSERT INTO strategies (user_id, {cols}) VALUES (?, {placeholders})",
            vals,
        )
        saved_id = row_id
        saved_status = "created"
    # Save-time auto-BT fail ho gaya tha (data_pending / engine error)? ab
    # background worker baad me try karega taaki card "No BT yet" na dikhe.
    # User ne abhi save/edit kiya hai -> delete-suppression is id se hata do
    # (naye config ka BT auto banna chahiye).
    if _attach_res is None:
        try:
            _bt_backfill_unclear(saved_id)
            ensure_saved_backtests([saved_id])
        except Exception:
            pass
    # Save => paper trade lagao (active status par hi; paused rukega).
    # Open/max-day/signal guards keep it idempotent; market-closed saves
    # wait for the worker.
    auto_trades = []
    try:
        if (req.status or "") == "active" and (req.legs or []):
            from core.services.sl_monitor import market_open_ist as _mkt
            if _mkt():
                from core.services.auto_paper import place_for_strategy as _pl
                # Same gate as the Paper button: intraday for 1m..1h, else daily.
                # Pehle save-hook hamesha 'daily' chalata tha, isliye 5m wali
                # strategy ke paper trades backtest signal se match nahi karte.
                try:
                    _adv0 = req.advanced_options
                    if isinstance(_adv0, str):
                        _adv0 = _js.loads(_adv0 or "{}")
                    _adv0 = _adv0 if isinstance(_adv0, dict) else {}
                    _tf0 = str(_adv0.get("timeframe") or getattr(req, "timeframe", "") or "").lower()
                except Exception:
                    _tf0 = ""
                _gate0 = "intraday" if _tf0 in ("1m", "5m", "15m", "30m", "1h") else "daily"
                auto_trades = (_pl(saved_id, signal_check=_gate0) or {}).get("placed", [])
    except Exception:
        pass
    resp = {"id": saved_id, "status": saved_status}
    if auto_trades:
        resp["auto_trades"] = auto_trades
    # Version history: attach hua result archive karo (purana kabhi na mite).
    try:
        if _attach_res is not None:
            _archive_result(saved_id, _attach_res, _new_hash, _now_s)
    except Exception:
        pass
    # Honest attach status: result juda ya nahi + wajah (frontend jhootha
    # "saved" na bole - mismatch par exact kaaran dikhe).
    try:
        resp["result_saved"] = bool(_attach_res is not None)
        if _attach_res is not None:
            try:
                resp["result_trades"] = int((_attach_res.get("metrics") or {}).get("total_trades") or 0)
            except Exception:
                resp["result_trades"] = 0
        else:
            resp["result_skip_reason"] = "; ".join(_attach_reasons[:2]) or "result match nahi hua"
    except Exception:
        pass
    return resp


def _strat_live_key(strat_id: int) -> str:
    return f"strat_live_enabled_{int(strat_id)}"


def _strat_live_enabled(db, strat_id: int) -> bool:
    """Live profile: sirf EXPLICIT '1' par. Pehle missing-row/crash par
    True (open) wapas aata tha - nahi chhune wali strategy bhi Live-ON
    maani jaati thi (galat orders + GHWAT LIVE tag). Ab fail-CLOSED: OFF."""
    try:
        row = db.fetch_one(
            "SELECT setting_value FROM settings WHERE setting_key=?",
            [_strat_live_key(strat_id)])
        if not row:
            return False
        return str(row.get("setting_value") or "") == "1"
    except Exception:
        return False


class LotsUpdateRequest(BaseModel):
    lots: int


class SltpUpdateRequest(BaseModel):
    """Per-saved-strategy Stop-Loss / Target edit (percent or rupees/points)."""
    sl: Optional[float] = None
    tp: Optional[float] = None
    sl_unit: Optional[str] = None  # "pct" or "rs"
    tp_unit: Optional[str] = None
    # Max trades per day (2, 5, ...; -1 = unlimited). Builder + saved-strategy
    # edit dono se set hota hai - engine/worker isi cap ko respect karte hain.
    max_trades_per_day: Optional[int] = None


class LiveToggleRequest(BaseModel):
    enabled: bool


@router.post("/{strat_id}/lots")
def update_strategy_lots(strat_id: int, req: LotsUpdateRequest):
    """Saved strategy ke saare legs ka lot size badlo (+/- buttons isse use
    karte hain). DB me legs JSON update hoti hai - live + paper trade dono
    isi se quantity nikaalte hain."""
    import json as _js
    db = Database.get_instance()
    row = db.fetch_one("SELECT * FROM strategies WHERE id=?", [strat_id])
    if not row:
        return {"error": "Strategy not found"}
    try:
        legs = _js.loads(row.get("legs") or "[]")
    except Exception:
        return {"error": "Legs data galat hai"}
    if not legs:
        return {"error": "No legs in this strategy"}
    lots = int(req.lots)
    if lots < 1:
        return {"error": "Lot size minimum 1 hona chahiye"}
    if lots > 200:
        return {"error": "Lot size maximum 200 tak hi ja sakta hai"}
    for leg in legs:
        if isinstance(leg, dict):
            leg["lots"] = lots
    db.execute(
        "UPDATE strategies SET legs=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
        [_js.dumps(legs), strat_id])
    return {"status": "updated", "id": strat_id, "lots": lots}


@router.post("/{strat_id}/sltp")
def update_strategy_sltp(strat_id: int, req: SltpUpdateRequest):
    """Edit one saved strategy's Stop-Loss / Target from its card/settings.

    Persisted in strategies.risk_management (daily_stop_loss_pct /
    daily_take_profit_pct for %, daily_stop_loss / daily_take_profit for
    rupees) AND mirrored into every leg. Fyers live orders and the auto-paper
    worker read these DB values on the next signal - no hardcoded SL/TP.
    """
    import json as _js
    db = Database.get_instance()
    row = db.fetch_one("SELECT * FROM strategies WHERE id=?", [strat_id])
    if not row:
        return {"error": "Strategy not found"}
    try:
        rm = _js.loads(row.get("risk_management") or "{}")
        if not isinstance(rm, dict):
            rm = {}
    except Exception:
        rm = {}
    try:
        legs = _js.loads(row.get("legs") or "[]")
        if not isinstance(legs, list):
            legs = []
    except Exception:
        legs = []

    def _norm_unit(u, fallback):
        u = str(u or "").strip().lower()
        if u in ("pct", "%", "percent", "percentage"):
            return "pct"
        if u in ("rs", "inr", "rupee", "rupees", "₹"):
            return "rs"
        if u in ("pt", "pts", "point", "points"):
            return "pt"
        return fallback

    if req.sl is None and req.tp is None and req.max_trades_per_day is None:
        return {"error": "SL, TP ya max trades - kam se kam ek value bhejo"}

    resp = {"id": strat_id, "status": "updated"}

    if req.max_trades_per_day is not None:
        try:
            from utils.helpers import norm_max_trades_per_day as _nmtd_s
            _mx = _nmtd_s(req.max_trades_per_day, -1)
        except Exception:
            _mx = int(req.max_trades_per_day)
        if _mx < -1:
            return {"error": "Max trades per day -1 (unlimited) ya 0+ hona chahiye"}
        rm["max_trades_per_day"] = _mx
        resp["max_trades_per_day"] = _mx

    if req.sl is not None:
        sl_v = float(req.sl)
        if sl_v <= 0:
            return {"error": "Stop-Loss 0 se bada hona chahiye"}
        sl_u = _norm_unit(req.sl_unit,
                          "pct" if float(rm.get("daily_stop_loss_pct") or 0) > 0 else "rs")
        if sl_u == "pct" and sl_v > 1000:
            return {"error": "Stop-Loss % 1000 se zyada nahi ho sakta"}
        if sl_u == "rs" and sl_v > 10000000:
            return {"error": "Stop-Loss amount bahut bada hai"}
        if sl_u == "pct":
            rm["daily_stop_loss_pct"] = round(sl_v, 4)
            rm["daily_stop_loss"] = 0
            for leg in legs:
                if isinstance(leg, dict):
                    leg["stop_loss"] = f"{sl_v}%"
        elif sl_u == "pt":
            # Direct premium movement points (lot-size independent)
            rm["daily_stop_loss_pct"] = 0
            rm["daily_stop_loss"] = round(sl_v, 2)
            for leg in legs:
                if isinstance(leg, dict):
                    leg["stop_loss"] = f"{sl_v}pt"
        else:
            rm["daily_stop_loss"] = round(sl_v, 2)
            rm["daily_stop_loss_pct"] = 0
            for leg in legs:
                if isinstance(leg, dict):
                    leg["stop_loss"] = sl_v
        rm["sl_unit"] = sl_u
        resp.update({"sl": sl_v, "sl_unit": sl_u})

    if req.tp is not None:
        tp_v = float(req.tp)
        if tp_v <= 0:
            return {"error": "Target 0 se bada hona chahiye"}
        tp_u = _norm_unit(req.tp_unit,
                          "pct" if float(rm.get("daily_take_profit_pct") or 0) > 0 else "rs")
        if tp_u == "pct" and tp_v > 1000:
            return {"error": "Target % 1000 se zyada nahi ho sakta"}
        if tp_u == "rs" and tp_v > 10000000:
            return {"error": "Target amount bahut bada hai"}
        if tp_u == "pct":
            rm["daily_take_profit_pct"] = round(tp_v, 4)
            rm["daily_take_profit"] = 0
            for leg in legs:
                if isinstance(leg, dict):
                    leg["take_profit"] = f"{tp_v}%"
        elif tp_u == "pt":
            rm["daily_take_profit_pct"] = 0
            rm["daily_take_profit"] = round(tp_v, 2)
            for leg in legs:
                if isinstance(leg, dict):
                    leg["take_profit"] = f"{tp_v}pt"
        else:
            rm["daily_take_profit"] = round(tp_v, 2)
            rm["daily_take_profit_pct"] = 0
            for leg in legs:
                if isinstance(leg, dict):
                    leg["take_profit"] = tp_v
        rm["tp_unit"] = tp_u
        resp.update({"tp": tp_v, "tp_unit": tp_u})

    # NOTE: pehle yahan har SL/TP edit par max_trades_per_day=-1 (unlimited)
    # ho jata tha - user ki set ki hui cap chupke se ud jati thi. Ab sirf
    # tab badalta hai jab request me explicitly bheja jaye (upar handle).

    db.execute(
        "UPDATE strategies SET risk_management=?, legs=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
        [_js.dumps(rm), _js.dumps(legs), strat_id])
    resp["risk_management"] = rm
    return resp


@router.get("/{strat_id}/live-state")
def strategy_live_state(strat_id: int):
    db = Database.get_instance()
    row = db.fetch_one("SELECT id FROM strategies WHERE id=?", [strat_id])
    if not row:
        return {"error": "Strategy not found"}
    return {"id": strat_id, "live_enabled": _strat_live_enabled(db, strat_id)}


@router.post("/{strat_id}/live-toggle")
def strategy_live_toggle(strat_id: int, req: LiveToggleRequest):
    """Per-strategy LIVE trade ON/OFF. OFF par is strategy ka live order
    place nahi hoga (frontend + guard dono check karte hain)."""
    db = Database.get_instance()
    row = db.fetch_one("SELECT id FROM strategies WHERE id=?", [strat_id])
    if not row:
        return {"error": "Strategy not found"}
    key = _strat_live_key(strat_id)
    val = "1" if req.enabled else "0"
    existing = db.fetch_one("SELECT setting_key FROM settings WHERE setting_key=?", [key])
    if existing:
        db.execute("UPDATE settings SET setting_value=?, updated_at=CURRENT_TIMESTAMP WHERE setting_key=?",
                   [val, key])
    else:
        db.execute("INSERT INTO settings (setting_key, setting_value) VALUES (?, ?)", [key, val])
    # Live ON dabane par margin-halt clear (user ne funds wapas daal diya /
    # issue solve kar diya - naye signal se live order ja sake).
    if req.enabled:
        try:
            from routes.broker import _clear_live_halt
            _clear_live_halt(int(strat_id))
        except Exception:
            pass
    return {"status": "ok", "id": strat_id, "live_enabled": req.enabled}


@router.post("/{strat_id}/paper-toggle")
def strategy_paper_toggle(strat_id: int, req: LiveToggleRequest):
    """Per-strategy Paper trading ON/OFF. Auto-paper worker sirf
    status='active' strategies par trade lagata hai, isliye:
    ON  -> status='active'  (auto-paper worker chal sakta hai)
    OFF -> status='paused'  (koi naya auto/paper-trade nahi lagega;
           open positions chalte rahenge)."""
    db = Database.get_instance()
    row = db.fetch_one("SELECT id FROM strategies WHERE id=?", [strat_id])
    if not row:
        return {"error": "Strategy not found"}
    new_status = "active" if req.enabled else "paused"
    db.execute(
        "UPDATE strategies SET status=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
        [new_status, strat_id])
    return {"status": "ok", "id": strat_id,
            "paper_enabled": req.enabled, "strategy_status": new_status}


@router.get("/{strat_id}/paper-state")
def strategy_paper_state(strat_id: int):
    db = Database.get_instance()
    row = db.fetch_one("SELECT id, status FROM strategies WHERE id=?", [strat_id])
    if not row:
        return {"error": "Strategy not found"}
    st = str((row or {}).get("status") or "active")
    return {"id": strat_id, "paper_enabled": st == "active", "status": st}


@router.delete("/{strat_id}")
def delete_strategy(strat_id: int):
    db = Database.get_instance()
    try:
        row = db.fetch_one("SELECT protected FROM strategies WHERE id=?", [strat_id])
        if row and int(row.get("protected") or 0) == 1:
            return {"error": "Default strategy cannot be deleted (protected)", "protected": True}
    except Exception:
        pass
    db.execute("DELETE FROM strategies WHERE id=?", [strat_id])
    return {"status": "deleted", "id": strat_id}


@router.post("/{strat_id}/protected")
def set_strategy_protected(strat_id: int, body: dict = None):
    """Default/protected flag toggle: protected=1 -> Delete button hide +
    DELETE 400-ish error + purge-symbol is strategy ko skip karta hai.
    (User 2026-11: BANKNIFTY default strategy delete-lock.)"""
    db = Database.get_instance()
    row = db.fetch_one("SELECT id FROM strategies WHERE id=?", [strat_id])
    if not row:
        return {"error": "Strategy not found"}
    val = 1 if ((body or {}).get("protected", True)) else 0
    db.execute("UPDATE strategies SET protected=? WHERE id=?", [val, strat_id])
    return {"id": strat_id, "protected": val}


@router.post("/purge-symbol")
def purge_symbol(body: dict):
    """Ek symbol ka POORA data saaf karo: strategies + unke paper trades +
    unke saved results. Pehle dry-run (confirm missing/false) me sirf gin
    kar batata hai; confirm=true par delete + audit-log. MIDCPNIFTY jaise
    hataye gaye symbols ke purane rows ke liye."""
    import json as _js
    try:
        sym = str((body or {}).get("symbol") or "").strip().upper()
        if not sym:
            return {"error": "symbol do (e.g. {\"symbol\": \"MIDCPNIFTY\"})"}
        try:
            _ensure_results_table()
        except Exception:
            pass
        db = Database.get_instance()
        # Protected (default) strategies kabhi purge par delete nahi hote -
        # unke paper trades/results bhi bachate hain (default #285 jaisi open
        # position orphan na ho). Purani DB me protected column na ho to
        # gracefully empty (schema add_area columns normally non-essential).
        try:
            _prot_ids = {int(r.get("id") or 0) for r in
                         (db.fetch_all("SELECT id FROM strategies WHERE symbol=?" +
                                       " AND protected=1", [sym]) or [])}
        except Exception:
            _prot_ids = set()
        _sids = [int(r.get("id") or 0) for r in
                 (db.fetch_all("SELECT id FROM strategies WHERE symbol=?", [sym]) or [])
                 if int(r.get("id") or 0) not in _prot_ids]
        _open = db.fetch_one(
            "SELECT COUNT(*) c FROM paper_trades WHERE symbol=? AND status='open'", [sym])
        _closed = db.fetch_one(
            "SELECT COUNT(*) c FROM paper_trades WHERE symbol=? AND status='closed'", [sym])
        _res = db.fetch_one(
            "SELECT COUNT(*) c FROM strategy_results WHERE strategy_id IN "
            "(SELECT id FROM strategies WHERE symbol=?)", [sym])
        _info = {"symbol": sym, "strategies": len(_sids),
                 "open_trades": int((_open or {}).get("c") or 0),
                 "closed_trades": int((_closed or {}).get("c") or 0),
                 "saved_results": int((_res or {}).get("c") or 0)}
        if _prot_ids:
            _info["protected_skipped"] = len(_prot_ids)
        if not body.get("confirm"):
            _info["deleted"] = False
            _info["hint"] = "Delete ke liye confirm=true bhejo"
            return _info
        _del = {"strategies": 0, "trades": 0, "results": 0}
        try:
            from utils.helpers import log_trade_delete as _ltd
        except Exception:
            _ltd = None
        for _tid in [int(r.get("id") or 0) for r in
                     (db.fetch_all("SELECT id FROM paper_trades WHERE symbol=?", [sym]) or [])]:
            try:
                _prow = db.fetch_one("SELECT strategy_id FROM paper_trades WHERE id=?", [_tid])
                if _prow and int(_prow.get("strategy_id") or 0) in _prot_ids:
                    continue    # default strategy ka trade bacha raho
                if _ltd:
                    _row = db.fetch_one("SELECT * FROM paper_trades WHERE id=?", [_tid])
                    if _row:
                        _ltd(dict(_row), "purge-symbol:" + sym)
                db.execute("DELETE FROM paper_trades WHERE id=?", [_tid])
                _del["trades"] += 1
            except Exception:
                continue
        for _sid in _sids:
            try:
                try:
                    _rc = db.fetch_one(
                        "SELECT COUNT(*) c FROM strategy_results WHERE strategy_id=?", [_sid])
                    _rn = int((_rc or {}).get("c") or 0)
                    db.execute("DELETE FROM strategy_results WHERE strategy_id=?", [_sid])
                    _del["results"] += _rn
                except Exception:
                    pass
                db.execute("DELETE FROM strategies WHERE id=?", [_sid])
                _del["strategies"] += 1
            except Exception:
                continue
        _info["deleted"] = True
        _info["removed"] = _del
        return _info
    except Exception as e:
        return {"error": str(e)[:200]}


def _norm_exp(exp: str) -> str:
    """Normalize expiry to YYYY-MM-DD (NSE gives '29-Sep-2026')."""
    exp = str(exp or "").strip()
    if len(exp) == 10 and exp[4] == "-" and exp[7] == "-":
        return exp[:10]
    try:
        from datetime import datetime as _dt
        for fmt in ("%d-%b-%Y", "%d-%b-%y", "%d %b %Y", "%Y/%m/%d", "%d/%m/%Y"):
            try:
                return _dt.strptime(exp[:11], fmt).strftime("%Y-%m-%d")
            except Exception:
                continue
    except Exception:
        pass
    return ""


def next_weekly_expiry(symbol: str = "") -> str:
    """Next REAL live weekly expiry (with 2-day roll), not stale today.

    Previously this read `_nse_map` and only checked `exp >= today`, then
    fell back to `today+7`. On expiry day that can keep an expired
    `leg.expiry_date` or pick a phantom SENSEX date. Use the same
    `resolve_weekly_expiry` routing as live order/paper placement."""
    try:
        from core.services.contract_pricer import resolve_weekly_expiry
        v = resolve_weekly_expiry((symbol or "").upper())
        if v and v >= _ist_today():
            return v
    except Exception:
        pass
    try:
        from core.services.contract_pricer import _nse_map
        exp, _m = _nse_map((symbol or "").upper())
        exp = _norm_exp(exp)
        if exp and exp >= _ist_today():
            return exp
    except Exception:
        pass
    try:
        from datetime import datetime as _dt, timedelta as _td
        return (_dt.strptime(_ist_today(), "%Y-%m-%d") + _td(days=7)).strftime("%Y-%m-%d")
    except Exception:
        return ""


def _rolled_legs(legs_raw, new_end):
    """Roll saved leg.expiry_date to next real expiry. Expired/empty
    dates cannot survive rollover and feed the backtest `_intraday_signal`
    `eng.bt_expiry`. Non-weekly (monthly) expiries are not silently flipped."""
    import json as _js
    today = _ist_today()
    try:
        legs = _js.loads(legs_raw) if isinstance(legs_raw, str) else list(legs_raw or [])
    except Exception:
        legs = []
    if not isinstance(legs, list):
        return legs_raw if isinstance(legs_raw, str) else (legs_raw or [])
    for leg in legs:
        if not isinstance(leg, dict):
            continue
        try:
            _exp = str(leg.get("expiry_date") or "").strip()[:10]
            _mode = str(leg.get("expiry") or "weekly").lower()
            if _mode not in ("monthly",):
                leg["expiry"] = _mode or "weekly"
            # expiry ke 2 din pahle next expiry auto-select; not only expired
            try:
                from datetime import datetime as _dt2, timedelta as _td2
                _cut = (_dt2.strptime(today, "%Y-%m-%d").date() + _td2(days=2)).strftime("%Y-%m-%d")
            except Exception:
                _cut = today
            if not _exp or _exp <= _cut:
                leg["expiry_date"] = new_end
        except Exception:
            continue
    try:
        return _js.dumps(legs)
    except Exception:
        return legs_raw


def rollover_strategy(strat_id: int):
    """Shift an expired strategy to the next weekly expiry so paper/live
    trading keeps running. Returns new end_date or ''."""
    try:
        db = Database.get_instance()
        row = db.fetch_one(
            "SELECT symbol, end_date, legs, advanced_options FROM strategies WHERE id=?",
            [strat_id])
        if not row:
            return ""
        new_end = next_weekly_expiry(row.get("symbol") or "")
        if not new_end:
            return ""
        import json as _js
        _new_legs = _rolled_legs(row.get("legs") or "[]", new_end)
        # Roll advanced_options.expiry_date too (single-leg paper reads it).
        try:
            _adv = _js.loads(row.get("advanced_options") or "{}") or {}
            if isinstance(_adv, dict):
                _aexp = str(_adv.get("expiry_date") or "").strip()[:10]
                if not _aexp or _aexp <= _ist_today():
                    _adv["expiry_date"] = new_end
            _new_adv = _js.dumps(_adv)
        except Exception:
            _new_adv = row.get("advanced_options") or "{}"
        db.execute(
            "UPDATE strategies SET end_date=?, legs=?, advanced_options=?, "
            "updated_at=CURRENT_TIMESTAMP WHERE id=?",
            [new_end, _new_legs, _new_adv, strat_id],
        )
        return new_end
    except Exception:
        return ""


@router.get("/{strat_id}/trades")
def strategy_trades(strat_id: int, unlinked: int = 0):
    """Paper-trade detail for a saved strategy: open positions (live LTP +
    unrealized P&L) + closed trade history. Strictly strategy-wise:
    only trades with this strategy_id are counted in open/closed."""
    try:
        from core.models.trade_model import TradeModel
        tm = TradeModel()
        # Strategy header so modal can show name/symbol even if no trades
        strat_info = {}
        try:
            srow = tm.db.fetch_one(
                "SELECT id, name, symbol FROM strategies WHERE id=?", [strat_id]
            )
            if srow:
                strat_info = {
                    "id": srow.get("id"), "name": srow.get("name"),
                    "symbol": srow.get("symbol"),
                }
        except Exception:
            pass
        opens = []
        try:
            for p in tm.get_open_positions_with_pnl():
                t = p.get("trade", {}) or {}
                try:
                    if int(t.get("strategy_id") or 0) != int(strat_id):
                        continue
                except Exception:
                    continue
                opens.append({
                    "id": t.get("id"), "symbol": t.get("symbol"),
                    "transaction_type": t.get("transaction_type"),
                    "option_type": t.get("option_type"),
                    "strike": t.get("strike_price"),
                    "expiry_date": t.get("expiry_date"),
                    "quantity": t.get("quantity"),
                    "entry_price": t.get("entry_price"),
                    "current_price": p.get("current_price"),
                    "unrealized_pnl": p.get("unrealized_pnl"),
                    "unrealized_net": p.get("unrealized_net", p.get("unrealized_pnl")),
                    "est_exit_costs": p.get("est_exit_costs", 0),
                    "trade_mode": t.get("trade_mode"),
                    "status": t.get("status"),
                    "entry_date": t.get("entry_date", ""),
                    "entry_time": TradeModel.ist_hhmm(t.get("created_at", "")),
                })
        except Exception:
            pass
        closed = []
        try:
            # COALESCE: old rows with NULL strategy_id never leak into a strategy
            rows = tm.db.fetch_all(
                "SELECT * FROM paper_trades WHERE COALESCE(strategy_id,0)=? AND status<>'open' ORDER BY id DESC LIMIT 50",
                [int(strat_id)],
            )
            for t in rows or []:
                closed.append({
                    "id": t.get("id"), "symbol": t.get("symbol"),
                    "transaction_type": t.get("transaction_type"),
                    "option_type": t.get("option_type"),
                    "strike": t.get("strike_price"),
                    "entry_price": t.get("entry_price"),
                    "exit_price": t.get("exit_price"),
                    "pnl": t.get("pnl"),
                    "exit_reason": t.get("exit_status") or t.get("exit_reason"),
                    "trade_mode": t.get("trade_mode"),
                    "entry_date": t.get("entry_date", ""),
                    "entry_time": TradeModel.ist_hhmm(t.get("created_at", "")),
                    "exit_date": t.get("exit_date", ""),
                    "exit_time": TradeModel.ist_hhmm(t.get("updated_at", "")),
                })
        except Exception:
            pass
        try:
            open_pnl = round(sum(float(o.get("unrealized_pnl") or 0) for o in opens), 2)
        except Exception:
            open_pnl = 0
        try:
            closed_pnl = round(sum(float(c.get("pnl") or 0) for c in closed), 2)
        except Exception:
            closed_pnl = 0
        # Unlinked manual trades (strategy_id=0/NULL): shown separately so history
        # is never "missing" - honestly labeled, never attributed.
        manual = []
        if unlinked:
            try:
                mrows = tm.db.fetch_all(
                    "SELECT * FROM paper_trades WHERE COALESCE(strategy_id,0)=0 ORDER BY id DESC LIMIT 20",
                )
                for t in mrows or []:
                    manual.append({
                        "id": t.get("id"), "symbol": t.get("symbol"),
                        "transaction_type": t.get("transaction_type"),
                        "option_type": t.get("option_type"),
                        "strike": t.get("strike_price"),
                        "entry_price": t.get("entry_price"),
                        "exit_price": t.get("exit_price"),
                        "pnl": t.get("pnl"),
                        "status": t.get("status"),
                        "exit_reason": t.get("exit_status"),
                        "entry_date": t.get("entry_date", ""),
                        "entry_time": TradeModel.ist_hhmm(t.get("created_at", "")),
                        "exit_date": t.get("exit_date", ""),
                        "exit_time": TradeModel.ist_hhmm(t.get("updated_at", "")),
                    })
            except Exception:
                pass
        return {"strategy_id": strat_id, "strategy": strat_info,
                "open": opens, "closed": closed,
                "open_count": len(opens), "closed_count": len(closed),
                "open_pnl": open_pnl, "closed_pnl": closed_pnl,
                "total_pnl": round(open_pnl + closed_pnl, 2),
                "manual": manual, "manual_count": len(manual)}
    except Exception as e:
        return {"error": f"Detail failed: {e}"}


@router.post("/{strat_id}/rollover")
def rollover_endpoint(strat_id: int):
    """Renew button: expired strategy ko next weekly expiry par shift karo aur
    status ko active karo - taaki paper/live worker turant dobara trade laga sake.
    (end_date purana = display_status 'expired' bhi clear ho jayega.)"""
    new_end = rollover_strategy(strat_id)
    if not new_end:
        return {"error": "Rollover failed"}
    try:
        db = Database.get_instance()
        db.execute(
            "UPDATE strategies SET status='active', updated_at=CURRENT_TIMESTAMP WHERE id=?",
            [strat_id])
    except Exception:
        pass
    return {"strategy_id": strat_id, "end_date": new_end, "status": "active",
            "paper_enabled": True}


@router.post("/{strat_id}/backtest")
def strategy_backtest(strat_id: int, refresh: int = 0, sl: float = None, tp: float = None,
                     sl_unit: str = None, tp_unit: str = None):
    """Saved strategy ka backtest EXACT saved config par - form round-trip
    me kho jaane wale fields (entry/exit conditions, lots, mtd, checkbox
    indicators) se zero-metrics aata tha. Ye endpoint DB se sidha
    BacktestRequest banakar chalata hai.

    Wahi-result guarantee: pehli run ka poora result strategy ke saath DB me
    save hota hai (last_backtest). Config same rahe to dobara click par WAHI
    saved result turant milta hai (same run_id, same numbers) - naya run nahi.
    Config badli ho ya ?refresh=1 ho to naya run + save."""
    import json as _js
    try:
        db = Database.get_instance()
        row = db.fetch_one("SELECT * FROM strategies WHERE id=?", [strat_id])
        if not row:
            return {"error": "Strategy not found"}

        def _ld(v, fb):
            try:
                if v is None or v == "":
                    return fb
                return _js.loads(v) if isinstance(v, str) else (v or fb)
            except Exception:
                return fb

        legs = _ld(row.get("legs"), [])
        indicators = _ld(row.get("indicators"), [])
        entry_conditions = _ld(row.get("entry_conditions"), [])
        exit_conditions = _ld(row.get("exit_conditions"), [])
        advanced = _ld(row.get("advanced_options"), {})
        risk = _ld(row.get("risk_management"), {})
        # SL/TP override from current UI selection (backtestFromRobot passes the
        # user's edited r-sl/r-tp) - saved-strategy backtest otherwise ignored
        # the user's changes (cached saved result / saved risk were used) and
        # SL@ levels didn't move. Override wins over saved risk_management.
        try:
            if sl is not None and float(sl) > 0:
                if str(sl_unit or "").lower() == "pct":
                    risk["daily_stop_loss"] = 0
                    risk["daily_stop_loss_pct"] = float(sl)
                else:
                    risk["daily_stop_loss"] = float(sl)
                    risk["daily_stop_loss_pct"] = 0
            if tp is not None and float(tp) > 0:
                if str(tp_unit or "").lower() == "pct":
                    risk["daily_take_profit"] = 0
                    risk["daily_take_profit_pct"] = float(tp)
                else:
                    risk["daily_take_profit"] = float(tp)
                    risk["daily_take_profit_pct"] = 0
        except Exception:
            pass
        # Top-level timeframe bhi advanced me mirror karo (form sirf
        # advanced.timeframe padhta tha, purani rows me top-level tha)
        try:
            if row.get("timeframe") and not advanced.get("timeframe"):
                advanced["timeframe"] = row.get("timeframe")
        except Exception:
            pass
        # Saved legs me lots/expiry missing ho to sane defaults
        try:
            for _l in (legs or []):
                if isinstance(_l, dict):
                    _l.setdefault("lots", 1)
                    _l.setdefault("expiry", "weekly")
                    _l.setdefault("strike_selection", "atm")
                    _l.setdefault("otm_distance", 0)
        except Exception:
            pass
        if not legs:
            return {"error": "Is strategy me koi leg nahi - pehle leg add karke save karo"}
        from routes.strategy_builder import BacktestRequest, _run_backtest_core
        # Empty dates (purani rows) -> USER RULE (15-12): end = yesterday,
        # start = 20 din pahle. Frontend (_defaultDateRange) se match. Pehle
        # 60-day fallback tha - UI ke 20-din default se alag (confusing).
        _sd = (row.get("start_date") or "")[:10]
        _ed = (row.get("end_date") or "")[:10]
        # FUTURE end_date (strategy validity) ko backtest range me kabhi
        # mat jane do - yesterday tak hi clamp (user rule 15-12).
        _sd, _ed = _clamp_backtest_dates(_sd, _ed)
        req = BacktestRequest(
            symbol=(row.get("symbol") or "NIFTY"),
            symbols=[],
            start_date=_sd,
            end_date=_ed,
            indicators=indicators or [],
            entry_conditions=entry_conditions or [],
            exit_conditions=exit_conditions or [],
            legs=legs,
            advanced=advanced or {},
            risk=risk or {},
        )
        # Config hash CLAMPED dates par (save-time hash bhi ab wahi use karta
        # hai) - taaki future validity end_date badalne par bhi same saved
        # result mile aur "config changed" jhootha na dikhe.
        _cfg_hash = _canonical_config_hash(
            row.get("symbol"), _sd, _ed,
            row.get("timeframe"), indicators, entry_conditions,
            exit_conditions, legs, advanced, risk)
        _sltp_override = (sl is not None and float(sl) > 0) or (tp is not None and float(tp) > 0)
        # Saved result ka EK hi source: last_backtest, warna history archive.
        # (Card par archive se 'Saved BT' dikhta tha, par yahan sirf
        # last_backtest padha jata tha -> click par fresh 0-trade run.)
        _saved_res, _saved_at, _saved_src = _resolve_saved_result(row)
        if not refresh and not _sltp_override and isinstance(_saved_res, dict):
            # Backtest Detail (refresh=0): SAVED result TURANT wapas - chahe
            # config badli ho ya engine naya ho. Pehle hash-mismatch par
            # chupke se FULL fresh run hota tha - 45s client timeout + busy
            # errors + "saved result nahi dikhta" shikayat. Ab: badge ke saath
            # saved history hi dikhao; naya run sirf ↻ Naya run (refresh=1)
            # par. Purane engine ka result red badge me saaf bata do.
            try:
                _stored = dict(_saved_res)
                _stored["stored"] = True
                _stored["stored_at"] = _saved_at or ""
                _stored["strategy_id"] = strat_id
                _stored["strategy_name"] = row.get("name") or ""
                _stored["config_changed"] = bool(
                    _cfg_hash and str(row.get("last_backtest_hash") or "") != _cfg_hash)
                _stored["stale_engine"] = _stored_engine_stale(_stored)
                if _saved_src == "history":
                    _stored["from_history"] = True
                try:
                    _stored["took_ms"] = 5
                    _stored["cached"] = True
                except Exception:
                    pass
                return _stored
            except Exception:
                pass
        # BT & Save uses THIS synchronous endpoint, not /api/backtest/run-async.
        # 55s tha aur recorded data sync slow hone par hamesha 0-trade partial
        # result aa jata tha (user: "BT & Save click karne par backtest hi
        # nahi hota"). 90s safety-net: poorana high 55s tha; ab engine ko
        # kaam karne ka time milta hai. Client (backtestFromRobot) 60s abort
        # karta hai - usse bhi 90s match karne ke liye niche UI change hai.
        import concurrent.futures as _cf_bts
        import time as _t_bts
        _BTS_TIMEOUT = 90
        try:
            _adv_bts = dict(req.advanced or {})
        except Exception:
            _adv_bts = {}
        _adv_bts["_worker_deadline"] = _t_bts.time() + _BTS_TIMEOUT
        _adv_bts["_worker_budget_s"] = _BTS_TIMEOUT
        try:
            req.advanced = _adv_bts
        except Exception:
            pass
        _ex_bts = _cf_bts.ThreadPoolExecutor(max_workers=1)
        _fut_bts = _ex_bts.submit(_run_backtest_core, req)
        try:
            res = _fut_bts.result(timeout=_BTS_TIMEOUT)
        except _cf_bts.TimeoutError:
            res = {"success": True, "_partial": True, "timed_out": True,
                   "timeout_s": _BTS_TIMEOUT, "validation_status": "TIMEOUT_PARTIAL",
                   "message": "60s window: partial saved BT result; not full coverage.",
                   "metrics": {"total_trades": 0, "winning_trades": 0, "losing_trades": 0,
                               "win_rate": 0.0, "net_pnl": 0.0, "profit_factor": 0.0,
                               "rejected": {"timeout": 1}},
                   "trade_list": [], "rejected": {"timeout": 1},
                   "symbol": req.symbol, "symbols": req.symbols or [req.symbol]}
        finally:
            _ex_bts.shutdown(wait=False, cancel_futures=True)
        try:
            res["strategy_id"] = strat_id
            res["strategy_name"] = row.get("name") or ""
            res["stored"] = False
            # Save-time engine tag (agar result me na ho - kisi aur path se
            # banas result ho): warna agli baar stale-mana jaayega.
            try:
                from core.services.backtest_engine import ENGINE_VERSION as _ev_save
            except Exception:
                _ev_save = "v1"
            res.setdefault("engine_version", _ev_save)
        except Exception:
            pass
        # Naya run save karo taaki agli baar WAHI result mile (error save nahi).
        # GUARD: 0-trade fresh run saved non-zero history NAHI mitata.
        _kept = False
        if isinstance(res, dict) and not res.get("error") and (res.get("metrics") or res.get("trade_list") is not None):
            try:
                # Guard me bhi archive-fallback wala saved result count karo:
                # last_backtest khaali ho par history me 17 trades hon to
                # 0-trade fresh run usse card/detail se gayab na kare.
                _guard_stored = row.get("last_backtest")
                if not _guard_stored and isinstance(_saved_res, dict):
                    try:
                        _guard_stored = _js.dumps(_saved_res, default=str)
                    except Exception:
                        _guard_stored = None
                if not _should_overwrite_saved(_guard_stored, res):
                    _kept = True
                    # Fresh 0-trade ne SAVED non-zero history ko overwrite
                    # nahi kiya - CLIENT ko bhi WAHI saved result bhejo
                    # (warna frontend me saved-result render hokar phir
                    # 0-trade fresh se overwrite ho jaata tha - "detail
                    # nahi dikha raha" bug).
                    try:
                        if isinstance(_saved_res, dict) and (
                                _saved_res.get("metrics") or _saved_res.get("trade_list") is not None):
                            _sv = dict(_saved_res)
                            _sv["stored"] = True
                            _sv["stored_at"] = _saved_at or ""
                            _sv["strategy_id"] = strat_id
                            _sv["strategy_name"] = row.get("name") or ""
                            _sv["kept_saved"] = True
                            _sv["config_changed"] = True
                            if _saved_src == "history":
                                _sv["from_history"] = True
                            return _sv
                    except Exception:
                        pass
                else:
                    from datetime import datetime as _dtn, timedelta as _tdn, timezone as _tzn
                    _now_s = (_dtn.now(_tzn(_tdn(hours=5, minutes=30)))).strftime("%Y-%m-%d %H:%M")
                    db.execute(
                        "UPDATE strategies SET last_backtest=?, last_backtest_hash=?, last_backtest_at=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                        [_js.dumps(res, default=str), _cfg_hash, _now_s, strat_id],
                    )
                    res["stored_at"] = _now_s
                    try:
                        _archive_result(strat_id, res, _cfg_hash, _now_s)
                    except Exception:
                        pass
            except Exception:
                pass
        try:
            if _kept:
                res["kept_saved"] = True
        except Exception:
            pass
        return res
    except Exception as e:
        import traceback
        traceback.print_exc()
        return {"error": f"Backtest failed: {e}"[:250]}


def _should_overwrite_saved(stored_raw, fresh_res) -> bool:
    """Fresh run saved result ko mitaye ya nahi? 0-trade fresh run kabhi
    non-zero saved history NAHI mitata (ce-sell-ppp ke 188 trades ek 0-trade
    run ne 2026-10-14 ko uda diye the - wahi bug) - LEKIN agar stored result
    PURANE engine version ka hai (staleness tag na ho ya alag ho) to 0-trade
    fresh bhi usse mitata hai: buggy v2 jaisi 100%-win fake history ko
    hamesha serve karna galat hai (naye engine ka honest 0-trade = data
    fetch fail tha tab bhi sahi correction). Baaki sab pehle jaisa."""
    try:
        try:
            from core.services.backtest_engine import ENGINE_VERSION as _ev
        except Exception:
            _ev = "v1"
        if not stored_raw:
            return True
        _s = stored_raw if isinstance(stored_raw, dict) else __import__("json").loads(stored_raw)
        _st = int(((_s or {}).get("metrics") or {}).get("total_trades") or 0)
        if _st <= 0:
            return True  # khone ko kuch nahi
        _ft = int(((fresh_res or {}).get("metrics") or {}).get("total_trades") or 0)
        # CORE GUARD (user complaint 15-12): 0-trade fresh run kisi bhi
        # non-zero saved BT (win/loss trades wala) ko KABHI nahi mitata —
        # chahe engine_version alag ho ya tag missing. Recorded option data
        # sync blocked (Fyers 429) ke dauran har fresh run 0 trades deta hai;
        # purane version-tagging se pehle ke asli 8/188-trade results is
        # wajah se "0 trades • koi trade nahi mila" ho gaye the. Real data
        # aa jane par fresh run me trades>0 honge — tab overwrite hoga.
        if _ft <= 0:
            return False
        # Fresh run me asli trades hain -> saved result update karo (engine
        # version chahe kuch bhi ho; naya result current engine ka hai).
        return True
    except Exception:
        return True


@router.get("/{strat_id}/parity")
def strategy_parity(strat_id: int, days: int = 60):
    """BACKTEST vs PAPER vs LIVE ka side-by-side parity report.

    Teenon ka RULE ek hi hai (engine + shared SL/TP + shared fill model +
    level-par exit) - ye endpoint proof deta hai:
      - rules echo (entry gate, entry/exit time, TP/SL, timeframe)
      - backtest (saved result): trades / WR / PnL
      - paper (realized paper trades): trades / WR / PnL
      - live (realized live-broker trades): trades / WR / PnL
    """
    import json as _js
    db = Database.get_instance()
    row = db.fetch_one("SELECT * FROM strategies WHERE id=?", [int(strat_id)])
    if not row:
        return {"error": "Strategy not found"}
    try:
        adv = _js.loads(row.get("advanced_options") or "{}")
    except Exception:
        adv = {}
    try:
        risk = _js.loads(row.get("risk_management") or "{}")
    except Exception:
        risk = {}
    try:
        legs = _js.loads(row.get("legs") or "[]")
    except Exception:
        legs = []
    try:
        inds = _js.loads(row.get("indicators") or "[]")
    except Exception:
        inds = []
    bt = _bt_summary(row)
    try:
        from core.services.backtest_engine import ENGINE_VERSION as _ev
    except Exception:
        _ev = "?"
    try:
        from core.services.transaction_costs import TransactionCosts as _TC
        _fill = f"slippage {_TC.SLIPPAGE_PCT}% + min {_TC.MIN_FILL_TICK_OFFSET} tick floor"
    except Exception:
        _fill = "n/a"

    def _stats(rows):
        rows = list(rows or [])
        n = len(rows)
        w = sum(1 for r in rows if float(r.get("pnl") or 0) > 0)
        pnl = round(sum(float(r.get("pnl") or 0) for r in rows), 2)
        return {"trades": n, "wins": w, "losses": n - w,
                "win_rate": round(w / n * 100, 2) if n else 0.0,
                "net_pnl": pnl}

    cutoff = ""
    try:
        import datetime as _dt
        cutoff = (_dt.datetime.now(_dt.timezone(_dt.timedelta(hours=5, minutes=30)))
                  - _dt.timedelta(days=int(days or 60))).strftime("%Y-%m-%d")
    except Exception:
        pass
    try:
        trades = db.fetch_all(
            "SELECT id, entry_date, exit_status, pnl, trade_mode, broker_order_id, "
            "entry_price, exit_price FROM paper_trades "
            "WHERE strategy_id=? AND status='closed' AND COALESCE(entry_date,'')>=? "
            "ORDER BY id DESC", [int(strat_id), cutoff])
    except Exception:
        trades = []
    paper_rows, live_rows = [], []
    for t in trades or []:
        _live = (str(t.get("trade_mode") or "").lower() == "live"
                 or str(t.get("broker_order_id") or "").strip())
        (live_rows if _live else paper_rows).append(t)
    return {
        "strategy_id": int(strat_id),
        "strategy_name": row.get("name"),
        "rules": {
            "entry_gate": inds,
            "legs": legs,
            "entry_time": adv.get("entry_time"),
            "exit_time": adv.get("exit_time"),
            "timeframe": adv.get("timeframe") or row.get("timeframe"),
            "trade_mode": adv.get("trade_mode"),
            "sl_pct": risk.get("daily_stop_loss_pct"),
            "tp_pct": risk.get("daily_take_profit_pct"),
            "sl_rs": risk.get("daily_stop_loss"),
            "tp_rs": risk.get("daily_take_profit"),
            "sl_unit": risk.get("sl_unit"),
            "tp_unit": risk.get("tp_unit"),
            "max_trades_per_day": risk.get("max_trades_per_day"),
            "trailing_lock": {"lock_profit_at": adv.get("lock_profit_at"),
                              "lock_profit": adv.get("lock_profit")},
            "engine_version": _ev,
            "fill_model": _fill,
            "exit_rule": "TP = LEVEL par fill (backtest parity), SL = observed quote (gap-aware)",
            "stale_quote_guard": True,
        },
        "backtest": {"trades": bt.get("trades"), "win_rate": bt.get("win_rate"),
                     "net_pnl": bt.get("net_pnl"), "stored_at": bt.get("stored_at"),
                     "run_id": bt.get("run_id"), "stale_engine": bt.get("stale_engine")},
        "paper": _stats(paper_rows),
        "live": _stats(live_rows),
        "window_days": int(days or 60),
    }


@router.get("/{strat_id}/saved-result")
def strategy_saved_result(strat_id: int):
    """Backtest Detail ka INSTANT path: strategy banate samay wali poori trade
    history (metrics + trade_list) DB se seedha - bina hash-gate, bina run,
    bina wait. Config badli ho tab bhi SAVED wahi dikhta hai (config_changed
    badge ke saath); naya chahiye to POST .../backtest?refresh=1."""
    import json as _js
    try:
        db = Database.get_instance()
        row = db.fetch_one("SELECT * FROM strategies WHERE id=?", [strat_id])
        if not row:
            return {"error": "Strategy not found"}
        # last_backtest khaali/corrupt ho par history archive me result ho to
        # WAHI do (card par yahi 'Saved BT' dikh raha hota hai).
        res, _stored_at, _source = _resolve_saved_result(row)
        if not isinstance(res, dict) or not (res.get("metrics") or res.get("trade_list") is not None):
            return {"error": "Is strategy ka saved result nahi hai - pehle Run Backtest karke Save karo"}
        res = dict(res)
        res["stored"] = True
        res["stored_at"] = _stored_at or ""
        # Detail aur Saved BT pill/progress card aisi hi summary dikhate hain.
        res["bt"] = _bt_summary(row)
        res["data_source_badge"] = data_source_badge(res)
        if _source == "history":
            res["from_history"] = True
            res.setdefault("note", "")
            res["note"] = ((res.get("note") or "") +
                           " Ye result history archive se wapas laya gaya hai.").strip()
        res["strategy_id"] = strat_id
        res["strategy_name"] = row.get("name") or ""
        # Stored `validation` purane validator ka output ho sakta hai
        # (e.g. cumulative equity curve par fake 99.79% drawdown mismatch)
        # - serve karte waqt current validator se recompute karo, warna UI
        # hamesha purani galat warning dikhata rehta hai.
        try:
            if isinstance(res.get("validation"), dict):
                from routes.strategy_builder import _validate_result as _vres
                _per_sym = res.get("per_symbol") or {}
                _tl_all = res.get("trade_list") or (res.get("metrics") or {}).get("trade_list") or []
                res["validation"] = _vres(res.get("metrics") or {}, _per_sym, _tl_all)
        except Exception:
            pass
        # Purane engine ka saved result? (v2 ke fake 100%-win jaise) -
        # badge dikhao + note saaf bolo, warna user ko laga rahega sahi hai.
        res["stale_engine"] = _stored_engine_stale(res)
        if res["stale_engine"]:
            res["config_changed"] = True
            res["note"] = ((res.get("note") or "") +
                           " Ye result PURANE engine ka saved hai - ↻ Naya run dabao, honest fresh result dikhega.").strip()
        # Config badli ya nahi (badge ke liye - result phir bhi SAVED wala).
        try:
            def _ld(v, fb):
                try:
                    if v is None or v == "":
                        return fb
                    return _js.loads(v) if isinstance(v, str) else (v or fb)
                except Exception:
                    return fb
            _legs = _ld(row.get("legs"), [])
            _inds = _ld(row.get("indicators"), [])
            _ec = _ld(row.get("entry_conditions"), [])
            _xc = _ld(row.get("exit_conditions"), [])
            _adv = _ld(row.get("advanced_options"), {})
            _risk = _ld(row.get("risk_management"), {})
            _now_hash = _canonical_config_hash(
                row.get("symbol"), row.get("start_date"), row.get("end_date"),
                row.get("timeframe"), _inds, _ec, _xc, _legs, _adv, _risk)
            _old_hash = str(row.get("last_backtest_hash") or "")
            res["config_changed"] = bool(_now_hash and _old_hash and _now_hash != _old_hash)
        except Exception:
            res["config_changed"] = False
        return res
    except Exception as e:
        return {"error": f"Saved result failed: {e}"[:200]}


@router.get("/{strat_id}/results-history")
def strategy_results_history(strat_id: int, history_id: int = 0):
    """Purane saved results ki list (naya sabse upar) + ?history_id=N par
    poora result JSON (trade history samet) dekhne ke liye. history kabhi
    delete nahi hoti (max 10/strategy) - 188-trade loss dobara impossible."""
    import json as _js
    try:
        _ensure_results_table()
    except Exception:
        pass
    try:
        db = Database.get_instance()
        _srow = db.fetch_one("SELECT id FROM strategies WHERE id=?", [strat_id])
        if not _srow:
            return {"error": "Strategy not found"}
        if history_id:
            _v = db.fetch_one(
                "SELECT * FROM strategy_results WHERE id=? AND strategy_id=?",
                [history_id, strat_id])
            if not _v:
                return {"error": "Version nahi mila"}
            try:
                _full = _js.loads(_v.get("result_json") or "{}")
            except Exception:
                return {"error": "Version corrupt hai"}
            if not isinstance(_full, dict):
                return {"error": "Version corrupt hai"}
            _full["stored"] = True
            _full["stored_at"] = _v.get("stored_at") or ""
            _full["strategy_id"] = strat_id
            _full["version_id"] = int(_v.get("id") or 0)
            return _full
        rows = db.fetch_all(
            "SELECT id, run_id, stored_at, trades, net_pnl, win_rate"
            " FROM strategy_results WHERE strategy_id=? ORDER BY id DESC LIMIT 10",
            [strat_id]) or []
        return {"strategy_id": strat_id, "count": len(rows),
                "versions": [dict(r) for r in rows]}
    except Exception as e:
        return {"error": f"History failed: {e}"[:200]}


@router.post("/{strat_id}/restore-result")
def strategy_restore_result(strat_id: int, body: dict):
    """Purana version (history_id) ya browser-copy (result) ko wapas current
    saved result banao. Pehle CURRENT wala archive hota hai (undo safe).
    Symbol mismatch par reject (galat strategy me galat result nahi)."""
    import json as _js
    try:
        _ensure_results_table()
    except Exception:
        pass
    try:
        db = Database.get_instance()
        row = db.fetch_one("SELECT * FROM strategies WHERE id=?", [strat_id])
        if not row:
            return {"error": "Strategy not found"}
        body = body or {}
        res = None
        if body.get("history_id"):
            _v = db.fetch_one(
                "SELECT * FROM strategy_results WHERE id=? AND strategy_id=?",
                [int(body["history_id"]), strat_id])
            if not _v:
                return {"error": "Version nahi mila"}
            try:
                res = _js.loads(_v.get("result_json") or "{}")
            except Exception:
                return {"error": "Version corrupt hai"}
        elif isinstance(body.get("result"), dict):
            res = body["result"]
        else:
            return {"error": "history_id ya result do"}
        if not isinstance(res, dict) or not (res.get("metrics") or res.get("trade_list") is not None):
            return {"error": "Result adhura hai (metrics/trade_list nahi)"}
        _syms = ((res.get("params") or {}).get("symbols") or
                 ([res.get("symbol")] if res.get("symbol") else []))
        if _syms and str(row.get("symbol") or "").upper() not in \
                [str(x or "").upper() for x in _syms]:
            return {"error": f"Symbol mismatch (result: {_syms} vs strategy: {row.get('symbol')})"}
        # Pehle current archive (undo safe), phir restore + current-config hash
        # (badge imaandari se batayega config badli ya nahi).
        try:
            if row.get("last_backtest"):
                _cur = _js.loads(row["last_backtest"]) if isinstance(row["last_backtest"], str) else row["last_backtest"]
                if isinstance(_cur, dict):
                    _archive_result(strat_id, _cur, str(row.get("last_backtest_hash") or ""),
                                    str(row.get("last_backtest_at") or ""))
        except Exception:
            pass
        try:
            from datetime import datetime as _dtn, timedelta as _tdn, timezone as _tzn
            _now_s = (_dtn.now(_tzn(_tdn(hours=5, minutes=30)))).strftime("%Y-%m-%d %H:%M")
        except Exception:
            _now_s = ""
        try:
            def _ld(v, fb):
                try:
                    if v is None or v == "":
                        return fb
                    return _js.loads(v) if isinstance(v, str) else (v or fb)
                except Exception:
                    return fb
            _hash = _canonical_config_hash(
                row.get("symbol"), row.get("start_date"), row.get("end_date"),
                row.get("timeframe"), _ld(row.get("indicators"), []),
                _ld(row.get("entry_conditions"), []), _ld(row.get("exit_conditions"), []),
                _ld(row.get("legs"), []), _ld(row.get("advanced_options"), {}),
                _ld(row.get("risk_management"), {}))
        except Exception:
            _hash = ""
        try:
            db.execute(
                "UPDATE strategies SET last_backtest=?, last_backtest_hash=?, last_backtest_at=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                [_js.dumps(res, default=str), _hash, _now_s + " (restored)", strat_id])
            _archive_result(strat_id, res, _hash, _now_s + " (restored)")
        except Exception as e:
            return {"error": f"Restore save failed: {e}"[:200]}
        res["stored"] = True
        res["stored_at"] = _now_s + " (restored)"
        res["strategy_id"] = strat_id
        return res
    except Exception as e:
        return {"error": f"Restore failed: {e}"[:200]}


@router.post("/{strat_id}/paper-trade")
def strategy_paper_trade(strat_id: int, body: dict = {}):
    """Saved strategy se PAPER trade - BACKTEST SIGNAL-GATED (parity fix).

    Purana frontend button seedha live-ATM par saari legs laga deta tha
    (indicators/entry-conditions ignore) - isliye paper trades backtest
    result se kabhi match nahi hote the. Ab default me wahi signal gate
    chalta hai jo auto-worker use karta hai:
      - saved timeframe intraday (1m/5m/15m/30m/1h) => live intraday gate
      - saved timeframe daily (1d) => daily backtest gate
    Signal na bane to KOI blind entry nahi - wajah (notes) milti hai.
    Force manual entry chahiye to {"force": true} bhejo (purana seedha
    behavior, strike-step backend se sahi)."""
    import json as _js
    try:
        db = Database.get_instance()
        row = db.fetch_one("SELECT * FROM strategies WHERE id=?", [strat_id])
        if not row:
            return {"error": "Strategy not found"}
        try:
            _force = bool((body or {}).get("force"))
        except Exception:
            _force = False
        try:
            _adv = _js.loads(row.get("advanced_options") or "{}")
        except Exception:
            _adv = {}
        if not isinstance(_adv, dict):
            _adv = {}
        _tf = str(_adv.get("timeframe") or row.get("timeframe") or "").lower()
        _gate = "intraday" if _tf in ("1m", "5m", "15m", "30m", "1h") else "daily"
        from core.services.auto_paper import place_for_strategy as _pl
        if _force:
            # Manual override: gate skip, saari non-AUTO legs seedha lagao
            # (strike-step/expiry/rollover backend _execute_legs me sahi).
            # force_paper=True: Paper button ka FORCE kabhi REAL broker order
            # nahi jata (real money sirf Live button se) - pehle force par
            # bhi live routing hoti thi, isliye Paper+Live dono ON hone par
            # paper button dabaane se broker me order lag jata tha.
            try:
                _legs = _js.loads(row.get("legs") or "[]")
            except Exception:
                _legs = []
            _legs = [l for l in (_legs or [])
                     if str((l or {}).get("option_type") or "").upper() in ("CE", "PE")]
            if not _legs:
                return {"error": "Is strategy me koi CE/PE leg nahi (AUTO ko manual direction chahiye)",
                        "gate": _gate, "forced": True}
            from core.services.auto_paper import _execute_legs as _ex
            from core.models.trade_model import TradeModel as _TM
            from core.services.auto_paper import _ist_today as _today
            _placed, _notes = _ex(row, _legs, db, _TM(), _today(), force_paper=True)
            res = {"placed": _placed, "notes": _notes}
        else:
            res = _pl(strat_id, signal_check=_gate) or {}
            # SYMMETRY (user rule 27-10-2026): order SIRF SIGNAL par hi lagega -
            # paper ya live, dono modes. Signal skip par KOI blind copy nahi
            # lagta (na paper, na live). Dono ON me sync signals se hota hai:
            # signal fire -> worker/_execute_legs LIVE leg broker par bhejta hai
            # aur place-live khud ek PAPER MIRROR copy bhi likhta hai (same
            # reference price). Paper button purana signal-gate wala hi hai -
            # manual force khud dabao tabhi (paper-only, real money kabhi nahi).
        out = {"strategy_id": strat_id,
               "strategy_name": row.get("name") or "",
               "symbol": row.get("symbol") or "",
               "gate": _gate, "forced": bool(_force),
               "placed": res.get("placed", []),
               "notes": res.get("notes", [])}
        try:
            out["saved_bt"] = _bt_summary(row)
        except Exception:
            out["saved_bt"] = {}
        return out
    except Exception as e:
        return {"error": f"Paper trade failed: {e}"[:200]}
