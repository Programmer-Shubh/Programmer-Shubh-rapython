"""Auto paper-trading for ACTIVE saved strategies (the missing executor).

Why: backtest never creates paper trades and the Auto Trade button only
flipped a label - so saved strategies produced ZERO history. This worker
mirrors the manual Paper Trade button once daily per strategy, in market
hours: live-ATM strike resolution, same SL/TP/costs path (place_trade),
strategy_id attached, expired strategies auto-rolled by place_trade.

Safety rails (no blind loops):
- One entry per strategy per day (skip if open position OR today's entry).
- AUTO option_type legs are skipped (no signal engine here) with a note.
- Throttled: at most one full scan per 20 min, thread-safe.
- Any exception -> skip that strategy, never crash the loop.
"""
import threading
import time

_LOCK = threading.Lock()
_LAST_RUN = 0.0
_MIN_INTERVAL = 600
# Entry-time window (backtest parity): saved strategy ka advanced.entry_time
# (default 09:35) ke [entry_time, entry_time+15m) window me hi auto entry -
# backtest engine bhi entry SIRF entry_time bar par lagata hai. Worker ke
# random pass-times (10:12/12:42) par entry = backtest se alag prices +
# entry_time se door ke fills = paper/backtest results ka big gap (aaj ka
# bug). 10-min worker cadence har window ko pakka pakadta hai.
_ENTRY_WINDOW_MIN = 15
# Observable worker state (heartbeat for /auto-paper-status)
_STATE = {"threads": {}, "last_daily": {}, "last_live": {}, "log": []}
# User Log: har strategy ke har worker cycle ka chhota snapshot (ring buffer).
# Client ko "signal checked / skipped reason / order placed" saaf dikhane ke liye.
_LOG_MAX = 300


def _ap_log(sid, name, worker, status, msg="", timeframe="", bar_time="", order=None):
    """Append one per-strategy cycle entry to the User Log.

    Entry carries timeframe, bar_timestamp, price/signal context, exact skip
    reason, and (on fill) order details — persisted to DB via settings so the
    log survives restarts/redeploys (see _persist_worker_state).
    """
    try:
        import datetime as _ldt
        _ts = (_ldt.datetime.utcnow() + _ldt.timedelta(hours=5, minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
        _entry = {"ts": _ts, "sid": sid, "name": str(name or ""),
                  "worker": worker, "status": status,
                  "timeframe": str(timeframe or ""), "bar_time": str(bar_time or ""),
                  "message": str(msg or "")[:240], "order": order or {}}
        with _LOCK:
            _STATE["log"].append(_entry)
            if len(_STATE["log"]) > _LOG_MAX:
                del _STATE["log"][:len(_STATE["log"]) - _LOG_MAX]
        _persist_worker_state()
    except Exception:
        pass


def _persist_worker_state():
    """Mirror in-memory worker state (threads, last_* , recent log) into the
    durable `settings` table so it survives Render restarts/redeploys."""
    try:
        import json as _js3
        from core.models.database import Database
        db = Database.get_instance()
        with _LOCK:
            _snap = {"threads": dict(_STATE.get("threads") or {}),
                     "last_daily": dict(_STATE.get("last_daily") or {}),
                     "last_live": dict(_STATE.get("last_live") or {}),
                     "log": list((_STATE.get("log") or [])[-50:])}
        _val = _js3.dumps(_snap, default=str)
        try:
            db.execute("INSERT INTO settings (setting_key,setting_value,updated_at) VALUES "
                       "('auto_paper_worker_state',?,CURRENT_TIMESTAMP) ON CONFLICT(setting_key) "
                       "DO UPDATE SET setting_value=excluded.setting_value,updated_at=CURRENT_TIMESTAMP", [_val])
        except Exception:
            db.execute("INSERT OR REPLACE INTO settings (setting_key,setting_value,updated_at) "
                       "VALUES ('auto_paper_worker_state',?,CURRENT_TIMESTAMP)", [_val])
    except Exception:
        pass


def _load_worker_state():
    """Restore persisted worker state at startup (restart/redeploy recovery)."""
    try:
        import json as _js4
        from core.models.database import Database
        db = Database.get_instance()
        row = db.fetch_one("SELECT setting_value FROM settings WHERE setting_key='auto_paper_worker_state'")
        if not row or not row.get("setting_value"):
            return False
        snap = _js4.loads(row["setting_value"])
        with _LOCK:
            for k in ("threads", "last_daily", "last_live"):
                if isinstance(snap.get(k), dict):
                    _STATE[k] = snap[k]
            if isinstance(snap.get("log"), list):
                _STATE["log"] = snap["log"][-_LOG_MAX:]
        return True
    except Exception:
        return False
# Bandwidth saver caches: history refetch was the top per-run eater
# (120d Yahoo fetch per strategy per worker run + per heartbeat).
_HIST_CACHE = {}  # (sym, start, end) -> (ts, hist); TTL 6h
_HIST_TTL = 6 * 3600
_SIGNAL_CACHE = {}  # (sid, today, cfghash) -> (ts, fires, why); TTL 30 min
_SIGNAL_TTL = 1800
_INTRA_CACHE = {}  # sym -> (ts, bars); shared across strategies
_BARS_MISS_AT = {}  # (sym, tf) -> ts: scanner ne <25 bars diye the (45s retry gap)
# Intraday signal freshness: pehle 15-min TTL tha — 5m candle close ke baad
# SuperTrend signal 15 min tak evaluate hi nahi hota tha. Ab 60s: har live
# worker cycle (60s) par fresh 5m/15m bars, real-time parity ke saath.
_INTRA_TTL = 60


def _beat(name):
    try:
        import datetime as _dt
        with _LOCK:
            _STATE["threads"][name] = _dt.datetime.utcnow().strftime("%H:%M:%S")
    except Exception:
        pass


def worker_state():
    try:
        from core.services.sl_monitor import market_open_ist as _mkt
        _open = bool(_mkt())
    except Exception:
        _open = None
    try:
        import datetime as _dt
        _now = (_dt.datetime.utcnow() + _dt.timedelta(hours=5, minutes=30)).strftime("%Y-%m-%d %H:%M")
    except Exception:
        _now = ""
    with _LOCK:
        st = {"threads": dict(_STATE["threads"]),
              "last_daily": dict(_STATE["last_daily"]),
              "last_live": dict(_STATE["last_live"]),
              "log": list(_STATE.get("log") or [])}
    st["server_ist"] = _now
    st["market_open"] = _open
    return st


def _ist_today():
    try:
        from datetime import datetime, timedelta, timezone
        ist = timezone(timedelta(hours=5, minutes=30))
        return datetime.now(ist).strftime("%Y-%m-%d")
    except Exception:
        return ""


def _market_open():
    try:
        from core.services.sl_monitor import market_open_ist
        return bool(market_open_ist())
    except Exception:
        return True


def run_once(min_interval=_MIN_INTERVAL, market_hours=True):
    """Place today's paper trades for due ACTIVE strategies."""
    global _LAST_RUN
    try:
        with _LOCK:
            if time.time() - _LAST_RUN < min_interval:
                return {"placed": [], "skipped": "throttled"}
            _LAST_RUN = time.time()
    except Exception:
        pass
    if market_hours and not _market_open():
        return {"placed": [], "skipped": "market-closed"}
    placed, notes = [], []
    try:
        import json as _js
        from core.models.database import Database
        from core.models.trade_model import TradeModel
        from core.services.live_market_data import LiveMarketData
        from utils.helpers import get_strike_step
        db = Database.get_instance()
        tm = TradeModel()
        today = _ist_today()
        try:
            # STRICT TIMEFRAME ROUTING (spec): daily-worker ONLY daily /
            # multi-day. Intraday hard-blocked at DB query level AND in
            # `_one`. live-worker has EXCLUSIVE ownership of intraday
            # (1m/3m/5m/15m/30m/1h). No duplicate engine-runs / overlap.
            _intra_sql = ",".join("'" + t + "'" for t in
                                  ("1m", "3m", "5m", "15m", "30m", "1h"))
            rows = db.fetch_all(
                "SELECT * FROM strategies WHERE status='active' "
                "AND NOT (LOWER(COALESCE(timeframe,'daily')) IN (" + _intra_sql + ")) "
                "ORDER BY updated_at DESC"
            )
        except Exception:
            return {"placed": [], "skipped": "no-strategies-table"}
        # Parallel per-strategy evaluation (history+signal network-bound;
        # DB writes per-strategy). Pehle serial tha - 5 ON strategies par har
        # pass minutes lag karta tha ("daily trade late").
        def _one(_s):
            try:
                from utils.helpers import resolve_timeframe as _rt, is_intraday_timeframe as _iit
                _tf = _rt(_s.get("advanced_options"), _s.get("timeframe"))
                if _iit(_tf):
                    return {"placed": [],
                            "notes": [f"daily-worker intraday {_tf} hard-blocked; live-worker owns it - skipped"]}
                _gate = "daily"   # daily-worker never calls engine-run for intraday
                return place_for_strategy(_s.get("id"), signal_check=_gate, timeframe=_tf)
            except Exception as _e:
                return {"placed": [], "notes": [f"signal-check crash: {str(_e)[:100]}"]}
        try:
            import concurrent.futures as _cf_ap
            with _cf_ap.ThreadPoolExecutor(max_workers=4) as _ex_ap:
                _srows = list(rows or [])
                for _s, r in zip(_srows, _ex_ap.map(_one, _srows)):
                    _pl = r.get("placed", [])
                    placed.extend(_pl)
                    _nt = r.get("notes", []) or []
                    notes.extend(_nt[:2])
                    # User Log: timeframe + bar + price/signal context + exact skip reason
                    from utils.helpers import resolve_timeframe as _rt_d
                    _tf = _rt_d(_s.get("advanced_options"), _s.get("timeframe"))
                    if _pl:
                        _ord = [{"order_id": str(p.get("trade_id", "")),
                                 "symbol": str(s.get("symbol") or ""),
                                 "side": str((_s.get("legs") or [{}])[0].get("transaction") or ""),
                                 "qty": p.get("qty", 1), "price": p.get("entry", 0)} for p in _pl[:4]]
                        _ap_log(_s.get("id"), _s.get("name"), "daily", "order placed",
                                f"{len(_pl)} trade(s)", timeframe=_tf, order=_ord)
                    else:
                        _ap_log(_s.get("id"), _s.get("name"), "daily", "skipped",
                                " | ".join(_nt[:3]) or r.get("skipped", "") or "no signal", timeframe=_tf)
        except Exception:
            for _s in rows or []:
                r = _one(_s)
                _pl = r.get("placed", [])
                placed.extend(_pl)
                _nt = r.get("notes", []) or []
                notes.extend(_nt[:2])
                _ap_log(_s.get("id"), _s.get("name"), "daily",
                        "order placed" if _pl else "skipped",
                        (f"{len(_pl)} trade(s)" if _pl else " | ".join(_nt[:3]) or "no signal"))
        return {"placed": placed, "skipped": "", "notes": notes[:10]}
    except Exception as e:
        return {"placed": [], "skipped": f"error: {e}"[:150]}


def _recent_signal_ok(entry_dates, today, lookback_days, traded_dates):
    """Pure decision helper (unit-tested): latest backtest entry within
    [today-lookback, today) that has NOT been paper-traded since.
    Returns (ok: bool, signal_date: str). Dates are YYYY-MM-DD strings."""
    try:
        lb = max(0, min(15, int(lookback_days or 0)))
    except Exception:
        lb = 0
    if lb <= 0:
        return False, ""
    try:
        import datetime as _dt
        _t = _dt.datetime.strptime(str(today)[:10], "%Y-%m-%d").date()
        _cut = (_t - _dt.timedelta(days=lb)).strftime("%Y-%m-%d")
    except Exception:
        return False, ""
    try:
        _traded = {str(p or "")[:10] for p in (traded_dates or []) if p}
    except Exception:
        _traded = set()
    try:
        cands = sorted({str(d or "")[:10] for d in (entry_dates or [])
                        if d and str(d)[:10] < str(today)[:10]
                        and str(d)[:10] >= _cut}, reverse=True)
    except Exception:
        return False, ""
    for _d in cands:
        try:
            if not any(_d < str(p or "")[:10] <= str(today)[:10] for p in _traded):
                return True, _d
        except Exception:
            continue
    return False, ""


def _load_conds(s, key):
    """Saved strategy ki entry/exit conditions (JSON string ya list) — paper
    signal gate ko backtest ke SAME conditions par chalane ke liye. Pehle
    always [] bheja jata tha -> backtest 'custom AND' branch, paper indicator
    fallback = alag signals = paper/backtest mismatch."""
    import json as _js
    try:
        v = _js.loads((s or {}).get(key) or "[]")
        return v if isinstance(v, list) else []
    except Exception:
        return []


def _norm4(res):
    """Normalize a signal result to a 4-tuple (fired, note, strike, price).

    Defensive: a signal helper (or a mock/stub) that returns fewer than 4
    values must NOT crash `place_for_strategy` with
    `not enough values to unpack (expected 4, got 2)` - that silently
    blocks every paper order. Pad missing strike/price with None/0.0."""
    if isinstance(res, tuple):
        vals = list(res)
    elif isinstance(res, list):
        vals = list(res)
    else:
        vals = [res]
    fired = vals[0] if len(vals) > 0 else None
    note = vals[1] if len(vals) > 1 else ""
    strike = vals[2] if len(vals) > 2 else None
    try:
        price = float(vals[3]) if len(vals) > 3 and vals[3] is not None else 0.0
    except Exception:
        price = 0.0
    return fired, note, strike, price


def _norm_need_more_than(need_more_than):
    """`need_more_than=unlimited` / -1 / 'unlimited' / 'unbounded' / None ->
    NO Nth-signal parity cap. `max_trades_per_day` (risk) still caps order
    count; this only removes the backtest-parity `already paper-traded`
    skip. Returns int >=0, or -1 for unlimited."""
    if need_more_than in (None, "", "unlimited", "UNLIMITED", "Unlimited",
                          "unbounded", "UNBOUNDED", "no_limit", "nolimit",
                          "inf", "infinity", "max"):
        return -1
    try:
        n = int(float(need_more_than))
    except Exception:
        # Non-numeric garbage is NOT silently treated as unlimited; keep
        # fail-closed parity behavior for unknown values.
        return 0
    return -1 if n < 0 else n


def _today_signal(sid, s, today, need_more_than=0):
    """True if the strategy's own indicators fire an entry dated TODAY on
    REAL history (backtest engine, same legs/config). Guards:
    - needs 30+ real DB bars (never signals on synthetic fallback);
    - 180s cap (worker must not hang).
    Returns (fires: bool, note: str, strike, price) - always a 4-tuple,
    matching the caller's unpack; error paths included."""
    try:
        import json as _js
        import concurrent.futures as _cf
        sym = str(s.get("symbol") or "").upper()
        if not sym:
            return False, "no symbol", None, 0.0
        try:
            # Full fetch chain (DB -> nsepython -> Yahoo -> Stooq -> AV/TD),
            # NOT DB-only: production DB had 12 stale dates while Yahoo has
            # 1y - DB-only gate starved every strategy forever.
            # Bandwidth saver: day-cache (6h TTL) - same symbol fetched once,
            # not on every worker/heartbeat run.
            import datetime as _dt
            _end = _dt.datetime.strptime(today, "%Y-%m-%d").date()
            _start = (_end - _dt.timedelta(days=120)).strftime("%Y-%m-%d")
            _ck = (sym, _start, today)
            _ch = _HIST_CACHE.get(_ck)
            if _ch and time.time() - _ch[0] < _HIST_TTL:
                _hist = _ch[1]
            else:
                from core.services.historical_fetcher import fetch_historical
                _hist = fetch_historical(sym, _start, today)
                try:
                    _HIST_CACHE[_ck] = (time.time(), _hist)
                    if len(_HIST_CACHE) > 30:
                        _HIST_CACHE.pop(next(iter(_HIST_CACHE)))
                except Exception:
                    pass
            if not _hist or len(_hist) < 30:
                return False, "no real history (synthetic par signal nahi)", None, 0.0
        except Exception:
            return False, "history unreadable", None, 0.0
        try:
            legs = _js.loads(s.get("legs") or "[]")
        except Exception:
            legs = []
        if not legs:
            return False, "no legs", None, 0.0
        # Roll expired saved leg.expiry_date before backtest pricing.
        legs = _roll_legs_for_engine(legs, sym, today)
        # Per-day signal cache (same config): worker/heartbeat har pass me
        # 60-din backtest dobara na chalaye (timeout pressure + CPU). 30 min TTL.
        try:
            import hashlib as _hl2
            # Include risk/advanced settings in the hash: SL/TP, expiry and
            # entry/exit time change the signal, so a cached result from the
            # old config must never be reused (paper-vs-backtest divergence).
            _cfgh = _hl2.md5(_js.dumps(
                [legs, _js.loads(s.get("indicators") or "[]"),
                 _js.loads(s.get("risk_management") or "{}"),
                 _js.loads(s.get("advanced_options") or "{}"),
                 _load_conds(s, "entry_conditions"),
                 _load_conds(s, "exit_conditions")],
                sort_keys=True, default=str).encode()).hexdigest()[:12]
            _sck = (int(sid or 0), today, _cfgh, int(need_more_than or 0))
            _shit = _SIGNAL_CACHE.get(_sck)
            if _shit and time.time() - _shit[0] < (_shit[3] if len(_shit) > 3 else _SIGNAL_TTL):
                # Return the cached strike/premium too — caller unpacks 4
                # values. Earlier this returned only 2, so every cached
                # re-attempt crashed and the paper trade was silently skipped.
                return (bool(_shit[1]), str(_shit[2]),
                        _shit[4] if len(_shit) > 4 else None,
                        _shit[5] if len(_shit) > 5 else 0.0)
        except Exception:
            _sck, _cfgh = None, ""
        def _sig_store(_fires, _why, _strike=None, _price=None):
            try:
                if _sck:
                    # Negative (abhi signal nahi mila) sirf 5 min cache hota hai -
                    # pehle 30 min cache tha: entry-window ke shuru me False
                    # cache ho jata tha aur agli 3 passes skip => daily trade
                    # late/miss ho jati thi. Positive 30 min (heavy backtest na
                    # dobara chale).
                    _ttl = _SIGNAL_TTL if _fires else 300
                    _SIGNAL_CACHE[_sck] = (time.time(), bool(_fires), str(_why), _ttl,
                                           _strike, _price)
                    if len(_SIGNAL_CACHE) > 60:
                        _SIGNAL_CACHE.pop(next(iter(_SIGNAL_CACHE)))
            except Exception:
                pass
            return _fires, _why, _strike, _price
        try:
            adv = _js.loads(s.get("advanced_options") or "{}")
        except Exception:
            adv = {}
        if not isinstance(adv, dict):
            adv = {}
        adv = dict(adv)
        adv.setdefault("trade_mode", "intraday")
        adv.setdefault("timeframe", "1d")
        try:
            risk = _js.loads(s.get("risk_management") or "{}")
        except Exception:
            risk = {}
        if not isinstance(risk, dict):
            risk = {}

        def _run():
            from routes.strategy_builder import _run_backtest_core, BacktestRequest
            req = BacktestRequest(
                symbol=sym, symbols=[sym],
                start_date=(min(h.get("trade_date", today) for h in _hist[-60:]) if _hist else today),
                end_date=today, indicators=[],
                legs=[], advanced={}, risk={})
            # Real saved config (indicators + legs), not blanks
            try:
                inds = _js.loads(s.get("indicators") or "[]")
            except Exception:
                inds = []
            req.indicators = inds if isinstance(inds, list) else []
            req.legs = legs if isinstance(legs, list) else []
            req.advanced = dict(adv or {})
            # Cooperative deadline reaches the engine inside _run_backtest_core
            # too (not only direct runs), so daily gate cannot hang silently.
            req.advanced["_worker_deadline"] = time.time() + 150
            req.risk = risk
            # BACKTEST == PAPER: saved custom conditions MUST reach the same
            # engine branch (pehle yahan [] tha -> alag signal logic).
            req.entry_conditions = _load_conds(s, "entry_conditions")
            req.exit_conditions = _load_conds(s, "exit_conditions")
            return _run_backtest_core(req)

        # REAL timeout: `with ThreadPoolExecutor` used to call shutdown(wait=True)
        # even after result(timeout=...) raised - the runaway engine thread kept
        # burning CPU/network and piled up every cycle. Explicit executor +
        # non-blocking shutdown + cooperative BacktestEngine._deadline.
        _ex = _cf.ThreadPoolExecutor(max_workers=1)
        _t0 = time.time()
        try:
            res = _ex.submit(_run).result(timeout=180)
        except Exception as e:
            # TimeoutError() has an EMPTY str() - old logs only showed
            # "engine timeout/fail: -". Report elapsed + exception type.
            return _sig_store(False, f"engine timeout/fail after {time.time()-_t0:.0f}s "
                              f"({type(e).__name__} {str(e)[:40]})"[:100])
        finally:
            _ex.shutdown(wait=False, cancel_futures=True)
        try:
            # trade_list TOP-LEVEL aata hai _run_backtest_core se (metrics ke
            # andar NAHI - purana path hamesha [] deta tha = auto kabhi nahi
            # lagta tha; wahi "click par lagta, auto nahi" bug tha).
            _res = res or {}
            tl = _res.get("trade_list") or ((_res.get("metrics") or {}).get("trade_list") or [])
        except Exception:
            tl = []
        try:
            _today_tl = [t for t in tl if str(t.get("entry_date", ""))[:10] == today]
        except Exception:
            _today_tl = []

        def _paper_pick(st):
            """Spread trade -> stash per-leg strikes/premiums on the strategy
            row so place_for_strategy fires ALL legs together (same as BT)."""
            try:
                _fired, _spread = _legs_for_backtest_trade(st or {}, legs)
                if _spread:
                    s["_paper_leg_overrides"] = _fired
                    return None, 0.0
            except Exception:
                pass
            return (st or {}).get("strike"), float((st or {}).get("entry_price") or 0)

        # Parity gate for re-entries: paper may only consume the SAME number
        # of intraday signals the backtest actually produced today (in time
        # order). Before this, after the first exit the worker re-entered on
        # "aaj ka signal hai" and produced 12:01/12:17/13:17 trades that the
        # backtest never had -> same strategy, different sample, 40% vs 86%.
        if _today_tl:
            _n_bt_today = len(_today_tl)
            _nm = _norm_need_more_than(need_more_than)
            # `need_more_than=unlimited`: no `already paper-traded` cap.
            # `max_trades_per_day` in risk is enforced separately in
            # place_for_strategy, so order count is still bounded.
            _unlimited = _nm < 0
            if not _unlimited and _nm == 0:
                _st = _today_tl[0]
                _sk, _sp = _paper_pick(_st)
                return _sig_store(True, "aaj ka signal mila", _sk, _sp)
            if not _unlimited and _n_bt_today <= _nm:
                return _sig_store(False, f"aaj backtest me sirf {_n_bt_today} signal the, "
                                         f"{_nm} already paper-traded - naya signal nahi")
            _pick_idx = 0 if _unlimited else min(_nm, _n_bt_today - 1)
            try:
                _times = sorted(str(t.get("entry_time") or "")[:5] for t in _today_tl
                                if str(t.get("entry_time") or "").strip())
                _nxt_idx = _pick_idx
                _nxt = _times[_nxt_idx] if len(_times) > _nxt_idx else ""
                import datetime as _dt3
                _now_ist = (_dt3.datetime.utcnow() + _dt3.timedelta(hours=5, minutes=30)).strftime("%H:%M")
                if _nxt and _now_ist < _nxt:
                    return _sig_store(False, f"agla backtest signal {_nxt} par hai - abhi skip "
                                             f"(parity: entry backtest ke time par hi)")
            except Exception:
                pass
            _st = _today_tl[_pick_idx]
            _sk, _sp = _paper_pick(_st)
            _nlabel = "unlimited" if _unlimited else str(_nm + 1)
            return _sig_store(True, f"aaj ka signal #{_nlabel} mila "
                                f"(backtest me {_n_bt_today})", _sk, _sp)
        # Lookback fallback: aaj ka signal na ho par pichhle N din me asli
        # signal bana ho AUR us par ab tak koi paper entry na hui ho to lagao
        # (trend-follow, once-per-signal - roz dobara nahi). N =
        # signal_lookback_days (risk/advanced me EXPLICIT rakho tabhi).
        # DEFAULT: daily timeframe (1d) strategies ke liye 1 — kyunki aaj ki
        # daily bar market band hone tak complete nahi hoti, lekin entry_open_ist
        # 3:00 PM ke baad block kar deta hai. Isliye daily strategies kal ke
        # complete bar ke signal par aaj enter kar sakti hain. Intraday
        # (1m/5m/15m/30m/1h) ke liye default 0 rahta hai (sirf aaj ka live
        # bar signal). Yeh sirf tab laagu hota hai jab user ne explicitly
        # signal_lookback_days nahi set kiya ho.
        try:
            _lb = 0
            try:
                _v = (risk or {}).get("signal_lookback_days", None)
                if _v is None:
                    _v = (adv or {}).get("signal_lookback_days", None)
                _lb = 0 if _v is None else int(_v)
            except Exception:
                _lb = 0
            # Daily timeframe: agar user ne explicitly lookback nahi set kiya,
            # to default 1 (kal ka complete bar signal = aaj ka entry).
            if _lb == 0 and str((adv or {}).get("timeframe") or "1d").lower() == "1d":
                _lb = 1
            _lb = max(0, min(15, _lb))
            if _lb > 0:
                from core.models.database import Database as _DB
                _prows = _DB.get_instance().fetch_all(
                    "SELECT entry_date FROM paper_trades WHERE strategy_id=?", [sid])
                _traded = [str(r.get("entry_date") or "")[:10] for r in (_prows or [])]
                _ok, _sd = _recent_signal_ok(
                    [str(t.get("entry_date", ""))[:10] for t in tl],
                    today, _lb, _traded)
                if _ok:
                    try:
                        import datetime as _dt2
                        _age = (_dt2.datetime.strptime(today, "%Y-%m-%d").date()
                                - _dt2.datetime.strptime(_sd, "%Y-%m-%d").date()).days
                    except Exception:
                        _age = 0
                    _sig_trade = [t for t in tl if str(t.get("entry_date", ""))[:10] == _sd]
                    _stk, _stk_px = _paper_pick(_sig_trade[0]) if _sig_trade else (None, 0.0)
                    return _sig_store(True, f"{_age} din purana signal {_sd} (trend follow, pehli entry)",
                                      _stk, _stk_px)
        except Exception:
            pass
        return _sig_store(False, "aaj koi signal nahi", None, 0.0)
    except Exception as e:
        return False, f"signal-check fail: {e}"[:120], None, 0.0


def _legs_for_backtest_trade(t, legs):
    """Map the engine's picked trade back to the SAVED legs.

    Multi-leg engine trades carry `position` as a combined string
    ("Sell PE 25000 + Buy PE 24800") — matching that string against a leg's
    BUY/SELL (as the old live gate did) produced ZERO fired legs, so a saved
    Bull Put Spread never paper-traded. Engine also stores `legs_detail`
    (exact strike + premium per leg); use it so every leg enters at the same
    strikes/premiums the backtest used, not one shared ATM strike.
    Returns (legs_with_overrides, is_spread)."""
    try:
        _is_spread = bool(t.get("is_spread")) or str(t.get("option_type") or "").lower() == "spread"
        if not _is_spread:
            _o = str(t.get("option_type") or "").upper()
            _p = str(t.get("position") or "").upper()
            for leg in legs or []:
                if (str(leg.get("option_type") or "").upper() == _o
                        and str(leg.get("transaction") or "").upper() == _p):
                    return [dict(leg)], False
            return [], False
        details = t.get("legs_detail") or []
        out = []
        for leg in legs or []:
            cp = dict(leg)
            _ot = str(leg.get("option_type") or "").upper()
            _tx = str(leg.get("transaction") or "").upper()
            for d in details:
                _dtx = str(d.get("transaction") or d.get("type") or "").upper()
                if str(d.get("option_type") or "").upper() == _ot and _dtx == _tx:
                    try:
                        if d.get("strike") not in (None, ""):
                            cp["strike_override"] = float(d["strike"])
                        if float(d.get("premium") or 0) > 0:
                            cp["_signal_price"] = float(d["premium"])
                    except Exception:
                        pass
                    break
            out.append(cp)
        return (out or [dict(l) for l in (legs or [])]), True
    except Exception:
        return [dict(l) for l in (legs or [])], False


def _roll_legs_for_engine(legs, sym, today):
    """Roll expired `leg.expiry_date` to next REAL expiry before backtest.

    `_intraday_signal` passed `legs[0].expiry_date` straight into
    BacktestEngine. Saved `2026-12-03` on Dec 04 => `eng.bt_expiry`
    expired contract -> no data/no real premium. `order_expiry` applies
    the same 2-day roll as live order routing. Also sanitize `end_date`
    not needed here."""
    try:
        import json as _js_rl
        _legs = _js_rl.loads(_js_rl.dumps(legs)) if legs else []
    except Exception:
        _legs = []
    try:
        from core.services.symbol_resolver import order_expiry as _oexp
        _t = str(today or "")[:10]
        _s = str(sym or "").upper()
        for leg in (_legs if isinstance(_legs, list) else []):
            if not isinstance(leg, dict):
                continue
            _exp = str(leg.get("expiry_date") or "").strip()[:10]
            if _exp:
                # SPEC: expiry ke 2 din pahle automatically NEXT expiry
                # select karo (not just after expiry). `order_expiry` applies
                # days <= 2 roll; explicit future >2d untouched. Not a manual
                # "rollover" - saved leg itself stays tradeable next contract.
                _rolled = _oexp(_s, _exp) or _exp
                if _rolled != _exp:
                    leg["expiry_date"] = _rolled
            else:
                leg["expiry_date"] = _oexp(_s, "weekly") or ""
    except Exception:
        pass
    return _legs


# Per-strategy live evaluation timeout. 5s bahut kam tha: har strategy apna
# bars-fetch + engine-run dobara karti thi, isliye market hours me SAB
# strategies "strategy timeout 5s - skipped" ho jati thin (0 trades).
# 15s safety-net hai; asal speed per-cycle bars cache + parallel symbol
# prefetch se aati hai (ek symbol ek baar fetch, sab strategies share).
_LIVE_TIMEOUT_S = 25.0
_LIVE_MAX_BARS = 100
# Per-(strategy, timeframe) ka sabse naya EVALUATED closed bar. Live-worker
# har 60s uthta hai; purana gate sirf bar-close ke 1-45s window me khulta tha,
# isliye worker ki phase (process start time) 46-59s par pad jaye to 5m bars
# KABHI evaluate nahi hote the (intraday paper entry miss). Ab rule simple hai:
# naya closed bar aaya -> ek baar evaluate; wahi bar -> waiting. Phase-free.
_LIVE_EVAL_BAR = {}
# (sid, tf) -> timestamp jab wahi bar aakhri baar evaluate hua. Safety net:
# bar STALE ho (WS down / builder ruk jaye) to bhi 15 min baad dobara evaluate
# hoga - warna ek hi purana bar hamesha "already evaluated" hokar saari
# strategies permanently dead ho jati thin (aaj: 2 PM ke baad 0 trades).
_LIVE_EVAL_TS = {}
_LIVE_STALE_REEVAL_S = 900
# Abhi chal rahe per-strategy evaluations. Timeout ke baad thread turant
# nahi marti (network call chal rahi hoti hai) - overlap na hone do, warna
# har 60s ek naya thread usi strategy par stack hota jata hai aur sab slow
# ho jata hai.
_LIVE_RUNNING = set()

# Strict processed-bar LOCK (user rule 17-12): key =
# (strategy_id, timeframe, bar_timestamp, side). Kayi baar timeout ke baad
# same bar dobara evaluate hoti hai aur 6 trades ek hi candle par lag jati
# hain. Har (sid, tf, bar_ts, side) ko EK BAAR hi process hone do - timeout ya
# retry hone par bhi duplicate order nahi. Purana _LIVE_EVAL_BAR sirf
# (sid, tf) tha aur timeout par mark nahi hota tha (duplicate ka root cause).
_LIVE_BAR_LOCK = {}
# Lock TTL = _LIVE_STALE_REEVAL_S (15 min safety valve). Stuck/stale bar
# us window ke baad dobara evaluate hoti hai - permanent deadlock nahi.


def _bar_side_key(sid, tf, bar_ts, side):
    """Canonical processed-bar lock key. side = leg transaction (BUY/SELL)."""
    return (int(sid or 0), str(tf or "").lower(),
            str(bar_ts or "")[:16], str(side or "").upper())


def _live_latest_bar(symbol, tf, today=None, cycle_cache=None):
    """Latest CLOSED bar ka stable key (date + bar_time), ya "" jab koi
    fresh bar na ho (tab caller purane behavior se evaluate karega).

    IMPORTANT: bars wahi use karta hai jo engine isi cycle me dekhne wala hai
    (per-cycle cache = WS builder + persisted store + scanner REST merge).
    Pehle sirf WS builder dekha jata tha: WS down hote hi last bar freeze ho
    jata tha aur har strategy hamesha "already evaluated" skip ho jati thi.
    Na-fresh (purane din ka) bar par bhi "" - purana bar kabhi gate band
    nahi karega."""
    _bars = None
    try:
        if cycle_cache is not None and today:
            _c = cycle_cache.get(("bars", str(symbol or "").upper(), str(tf or "5m").lower()))
            if _c:
                _bars = list(_c)
    except Exception:
        _bars = None
    if _bars is None:
        try:
            from core.services.live_candle_builder import get_bars as _gb_lv
            _bars = _gb_lv(symbol, tf, max_bars=3) or []
        except Exception:
            _bars = []
    try:
        from utils.helpers import drop_forming_bars as _dfb
        _bars = _dfb(_bars or [], tf)
    except Exception:
        pass
    if not _bars:
        return ""
    _lb = _bars[-1] or {}
    _d = str(_lb.get("trade_date") or "")[:10]
    if today and _d != str(today)[:10]:
        return ""
    return (_d + " " + str(_lb.get("bar_time") or "")).strip()


def _bar_key(b):
    _d = str((b or {}).get("trade_date") or "")[:10]
    _t = str((b or {}).get("bar_time") or "").strip()
    try:
        _hp = _t.split(":")
        _t = f"{int(_hp[0]):02d}:{int(_hp[1]):02d}"
    except Exception:
        _t = _t[:5]
    return (_d, _t)


def _merge_bar_lists(hist, fresh):
    """History + fresh builder bars merge (same bar par fresh/builder jeete).
    Pehle builder ke <25 bars discard hokar sirf purani scanner history
    chalti thi - deploy restart ke baad to aaj ke bars hi gayab the, isliye
    engine ko aaj ki entry kabhi dikhti hi nahi thi (attempts_today=0)."""
    _by = {}
    for _b in (hist or []):
        try:
            _by[_bar_key(_b)] = _b
        except Exception:
            pass
    for _b in (fresh or []):
        try:
            _by[_bar_key(_b)] = _b
        except Exception:
            pass
    return [_by[k] for k in sorted(_by.keys())]


def _fetch_live_bars_uncached(sym, tf, today):
    """Bars fetch exactly as _intraday_signal pehle karti thi:
    WS builder pehle (fast), phir 60s intra-cache, phir persisted store,
    aakhir me scanner REST. Order/status bilkul same - sirf ek jagah.
    FARK: builder ke partial today bars ab history ke SAATH MERGE hote
    hain (pehle <25 par discard -> engine ko aaj ke bars hi nahi milte the)."""
    _builder = []
    try:
        from core.services.live_candle_builder import get_bars as _live_bars
        _builder = _live_bars(sym, tf) or []
    except Exception:
        _builder = []
    _hist = None
    _ick = (sym, tf)
    _ic = _INTRA_CACHE.get(_ick)
    if _ic and time.time() - _ic[0] < _INTRA_TTL and len(_ic[1] or []) >= 25:
        _hist = list(_ic[1])
    if _hist is None:
        # PERSISTED 5m STORE FIRST (spec §Persistent 1-Month Store):
        # cached REAL 5m bars survive WS outage/provider 429.
        try:
            import datetime as _dtb
            _endb = _dtb.datetime.strptime(today, "%Y-%m-%d").date()
            _ist_today = (_dtb.datetime.utcnow() + _dtb.timedelta(hours=5, minutes=30)).date()
            if _endb == _ist_today:
                _startb = (_endb - _dtb.timedelta(days=10)).strftime("%Y-%m-%d")
                from core.services.intraday_cache import get_cached_bars as _cached_bars
                _hist = _cached_bars(sym, tf, _startb, today) or []
        except Exception:
            _hist = []
        if not _hist or len(_hist) < 25:
            # Negative cache (45s): scanner REST kai baar 10s+ leta hai aur
            # <25 bars par har cycle dobara try karne se strategy 15s timeout
            # ho jati thi (finnifty ce buy). Kuch nahi mila to 45s chup raho,
            # phir dobara try.
            _miss_key = (sym, tf)
            _miss_at = _BARS_MISS_AT.get(_miss_key, 0)
            if time.time() - float(_miss_at or 0) < 45:
                _hist = _hist or []
            else:
                from core.services.scanner import OptionScanner
                _hist = OptionScanner()._fetch_intraday_bars(sym, tf) or []
                if len(_hist) < 25:
                    _BARS_MISS_AT[_miss_key] = time.time()
                else:
                    _BARS_MISS_AT.pop(_miss_key, None)
        # NEVER cache an empty result in the 60s intra-cache: one provider
        # failure used to make every strategy report "no fresh bars" for 60s.
        if _hist and len(_hist) >= 25:
            try:
                _INTRA_CACHE[_ick] = (time.time(), _hist)
                if len(_INTRA_CACHE) > 20:
                    _INTRA_CACHE.pop(next(iter(_INTRA_CACHE)))
            except Exception:
                pass
    if _builder:
        return _merge_bar_lists(_hist, _builder)
    return _hist or []


def _fetch_live_bars(sym, tf, today, cycle_cache=None):
    """Per-cycle deduped bars: ek hi (symbol, timeframe) is worker pass me
    sirf EK baar fetch hoga - NIFTY ki 3 strategies teenon wahi bars use
    karengi. Har caller ko dict-copies milti hain (engine mutation se
    dusri strategies ke bars kharab nahi honge). Cache na ho to seedha
    uncached fetch (manual/daily path bilkul pehle jaisa).

    SLOT-BASED WAIT (lock nahi): dusri thread pehle se fetch kar rahi ho to
    uska result wait karte hain - pehle 8s lock par line lagti thi aur
    timeout par har strategy APNA alag network fetch bhi kar leti thi (3x
    slow). Ab ek fetch, sab share."""
    if cycle_cache is None:
        return _fetch_live_bars_uncached(sym, tf, today)
    _key = ("bars", sym, tf)
    with _LOCK:
        if _key in cycle_cache:
            return [dict(b) for b in (cycle_cache.get(_key) or [])]
        _slot = cycle_cache.get(("slot", sym, tf))
        if _slot is None:
            _slot = {"ev": threading.Event(), "bars": None}
            cycle_cache[("slot", sym, tf)] = _slot
            _owner = True
        else:
            _owner = False
    if not _owner:
        _slot["ev"].wait(timeout=12)
        _bars = _slot.get("bars")
        if _bars is None:
            return []
        return [dict(b) for b in _bars]
    try:
        _bars = _fetch_live_bars_uncached(sym, tf, today)
        _slot["bars"] = _bars or []
        with _LOCK:
            cycle_cache[_key] = [dict(b) for b in (_bars or [])]
        return [dict(b) for b in (_bars or [])]
    finally:
        _slot["ev"].set()


def _saved_bt_gate(s, adv=None):
    """Saved Backtest gatekeeper (execution se PEHLE, signal ke baad).

    Gate HAMESHA ON hai, lekin KOI hardcoded default niyam nahi hai:
    thresholds sirf wahi lagte hain jo SAVED STRATEGY ke advanced_options
    me save hon (bt_gate_min_trades / bt_gate_profit_factor /
    bt_gate_win_rate). Purani strategies par unke apne Saved BT se
    calibrated thresholds pehle se save hain. Jis strategy me thresholds
    save nahi, wahan sirf itna check hoga ke Saved BT maujood ho
    (kam se kam 1 trade). Entry/exit rules aur risk guards isse nahi
    badalte - ye sirf ek execution gatekeeper hai.
    Returns (ok, reason, summary)."""
    bt = {}
    try:
        from routes.strategies import _bt_summary
        bt = _bt_summary(s) or {}
    except Exception:
        bt = {}
    trades = bt.get("trades")
    _pf_txt = "inf" if bt.get("profit_factor_infinite") else bt.get("profit_factor")
    _summ = (f"Saved BT: {trades if trades is not None else 'none'} trades, "
             f"PF {_pf_txt}, WR {bt.get('win_rate') or 0}%, stored {bt.get('stored_at') or '-'}")
    if trades is None:
        return False, f"Saved BT nahi hai ({_summ}) - pehle BT & Save karo", _summ
    adv = adv if isinstance(adv, dict) else {}

    def _saved_thr(_key):
        """Sirf wahi threshold jo SAVED STRATEGY me save ho; na ho to None
        (koi hardcoded default niyam nahi)."""
        _v = adv.get(_key)
        if _v in (None, ""):
            return None
        try:
            return float(_v)
        except Exception:
            return None

    # Min-trades: saved strategy ki setting, warna bas Saved BT hona
    # chahiye (trades >= 1).
    # 0-trade saved BT (data missing / record sync pending) -> purane
    # calibrated thresholds (min_tr=3, PF, WR) meaningless ho gaye hain -
    # 8-trade BT se calibrate kiye gaye the. Ab 0-trade par unhe lagane se
    # strategy hamesha block ho jati hai aur live order kabhi nahi jata
    # (user complaint: 1 month pehle live order lagta tha, ab nahi).
    # Is case me gate WARN ke saath pass karo - data aane par naya BT save hoga.
    if int(trades or 0) == 0:
        return True, (f"Saved BT gate WARN: trades 0 (no saved BT data) - "
                      f"entry allowed but monitor closely ({_summ})"), _summ
    _min_tr_f = _saved_thr("bt_gate_min_trades")
    _min_tr = max(1, int(_min_tr_f)) if _min_tr_f is not None else 1
    if int(trades or 0) < _min_tr:
        # Saved BT me hi _min_tr se kam trades hain -> gate kabhi pass nahi
        # hoga. Reason me action likho warna user ko lagta hai signal kharab
        # hai (aaj sensex ce sell: 1 trade vs threshold 3).
        return False, (f"Saved BT gate FAIL: trades {trades} < {_min_tr} - "
                       f"Saved BT me kaafi trades nahi; naya BT chalao ya "
                       f"threshold kam karo ({_summ})"), _summ
    # PF threshold: sirf jab saved strategy me save ho (infinite PF pass).
    _pf_need = _saved_thr("bt_gate_profit_factor")
    if _pf_need is not None and not bt.get("profit_factor_infinite"):
        _pf = bt.get("profit_factor")
        try:
            _pf_f = float(_pf) if _pf is not None else None
        except Exception:
            _pf_f = None
        if _pf_f is None or _pf_f < _pf_need:
            return False, f"Saved BT gate FAIL: PF {_pf} < {_pf_need} ({_summ})", _summ
    # WinRate threshold: sirf jab saved strategy me save ho.
    _wr_need = _saved_thr("bt_gate_win_rate")
    if _wr_need is not None:
        try:
            _wr_f = float(bt.get("win_rate") or 0)
        except Exception:
            _wr_f = 0.0
        if _wr_f < _wr_need:
            return False, (f"Saved BT gate FAIL: WR {bt.get('win_rate')}% "
                           f"< {_wr_need}% ({_summ})"), _summ
    return True, "", _summ


def _ensure_option_subscriptions(sym, nearby=2):
    """SPEC no_real_option_premium fix.

    Pre-subscribe ATM + nearby OTM CE/PE for active underlying on fyers_ws
    and refresh dynamically as spot crosses strikes. `_live_contract_cached`
    then has a synchronous REST quote fallback before `no_real_option_premium`.
    Best-effort, non-blocking, never raises."""
    try:
        import core.services.fast_exit as _fe
        sock = getattr(_fe, "_WS_SOCKET", None)
        ws = getattr(_fe, "_WS", {})
        if not sock or not ws.get("connected"):
            return
        from core.services.live_market_data import LiveMarketData
        from core.services.symbol_resolver import order_expiry, _fyers_symbol
        from utils.helpers import get_strike_step
        sym = str(sym or "").upper()
        spot = LiveMarketData().get_spot_price(sym) or 0
        if spot <= 0:
            return
        step = float(get_strike_step(sym) or 50)
        atm = round(float(spot) / step) * step
        try:
            exp = order_expiry(sym, "weekly")
        except Exception:
            exp = ""
        if not exp:
            return
        subs = list(ws.get("subscribed") or [])
        have = set(subs)
        want = []
        n = max(1, int(nearby or 2))
        for off in range(-n, n + 1):
            strike = atm + off * step
            for opt in ("CE", "PE"):
                try:
                    fsym = _fyers_symbol(sym, exp, strike, opt)
                    if fsym and fsym not in have:
                        want.append(fsym)
                except Exception:
                    continue
        if want:
            sock.subscribe(symbols=want, data_type="SymbolUpdate")
            try:
                ws["subscribed"] = sorted(set(subs) | set(want))
            except Exception:
                pass
    except Exception:
        pass


def _intraday_signal(sid, s, today, need_more_than=0, timeframe=None, timeout_s=None, cycle_cache=None):
    """Live bar signal check on the strategy's OWN timeframe (5m/15m/1h):
    runs the strategy's own indicators on fresh intraday bars and returns the
    legs that fired TODAY. NEVER falls back to a hardcoded 15m.
    Returns (fired_legs_or_None, note, strike, price). Never raises."""
    import json as _js
    try:
        sym = str(s.get("symbol") or "").upper()
        if not sym:
            return None, "no symbol", None, 0.0
        # Pre-subscribe ATM + nearby OTM on fyers_ws + REST fallback later.
        # Per-cycle dedupe: ek hi symbol is pass me ek baar subscribe-check.
        if cycle_cache is not None and ("subs", sym) in cycle_cache:
            pass
        else:
            _ensure_option_subscriptions(sym, nearby=2)
            if cycle_cache is not None:
                try:
                    cycle_cache[("subs", sym)] = True
                except Exception:
                    pass
        # Config PEHLE parse karo (neeche cache-timeframe ko chahiye) - pehle
        # `adv` neeche define tha par upar use ho raha tha = NameError, har
        # cold call par live worker dead ("no fresh bars" milta tha).
        try:
            _adv0 = _js.loads(s.get("advanced_options") or "{}")
        except Exception:
            _adv0 = {}
        if not isinstance(_adv0, dict):
            _adv0 = {}
        # Mirror row-level timeframe into adv when missing - backtest does the
        # same (line ~1330) so saved 5m strategies evaluate 5m live too. Pehle
        # blank adv.timeframe -> default "15m" -> 5m strategies 15m par signal
        # check hote + entry miss ("paper trade lag nahi lag rahi" root cause).
        if not str((_adv0 or {}).get("timeframe") or "").strip() and str(s.get("timeframe") or "").strip():
            _adv0 = dict(_adv0)
            _adv0["timeframe"] = str(s.get("timeframe") or "").strip()
        try:
            # Per-strategy TIMEFRAME AUTHORITY: use the resolved TF (5m/15m/etc)
            # from the caller / saved config — NO hardcoded 15m fallback.
            from utils.helpers import resolve_timeframe as _rtf
            _tf0 = _rtf(timeframe or _adv0, s.get("timeframe"))
            # LIVE WS bars first (builder), per-cycle cache: is pass me ye
            # (symbol, tf) sirf EK baar fetch hoga, baaki strategies share
            # karengi (pehle NIFTY 3x, SENSEX 2x alag fetch = har cycle >5s).
            bars = _fetch_live_bars(sym, _tf0, today, cycle_cache)
        except Exception:
            bars = []
        if not bars or len(bars) < 25:
            return None, f"no fresh {_tf0} bars (25+ chahiye)", None, 0.0
        # No forming-bar signals: CHAL RAHI candle hatao - backtest bhi sirf
        # closed (completed) bars par signal banata hai. Shared helper
        # (utils.helpers.drop_forming_bars) exact check karta hai (candle
        # sach me abhi ban rahi hai ya complete ho chuki).
        try:
            from utils.helpers import drop_forming_bars as _dfb
            bars = _dfb(bars, _tf0)
        except Exception:
            try:
                bars = list(bars[:-1]) if len(bars) > 26 else list(bars)
            except Exception:
                pass
        if not bars or len(bars) < 25:
            return None, f"no fresh {_tf0} bars (25+ chahiye)", None, 0.0
        try:
            legs = _js.loads(s.get("legs") or "[]")
        except Exception:
            legs = []
        if not legs:
            return None, "no legs", None, 0.0
        if any(str(l.get("option_type", "")).upper() == "AUTO" for l in legs):
            return None, "AUTO legs need manual direction", None, 0.0
        # Roll expired `leg.expiry_date` before engine pricing + leg match.
        legs = _roll_legs_for_engine(legs, sym, today)
        try:
            adv = _js.loads(s.get("advanced_options") or "{}")
        except Exception:
            adv = {}
        if not isinstance(adv, dict):
            adv = {}
        adv = dict(adv)
        # Saved config parity: backtest jis trade_mode/timeframe par chala,
        # paper bhi usi par (pehle hamesha intraday/15m force hota tha ->
        # positional-1d backtest vs intraday paper kabhi match nahi hota tha).
        # Sirf missing ho to intraday/15m default.
        _saved_mode = str(adv.get("trade_mode") or "").lower()
        if _saved_mode not in ("intraday", "positional", "btst"):
            adv["trade_mode"] = "intraday"
        # Single-source TF: enforce the resolved timeframe on the engine too —
        # no silent 15m downgrade that would diverge from the saved strategy.
        adv["timeframe"] = _tf0
        try:
            risk = _js.loads(s.get("risk_management") or "{}")
        except Exception:
            risk = {}
        if not isinstance(risk, dict):
            risk = {}
        try:
            inds = _js.loads(s.get("indicators") or "[]")
        except Exception:
            inds = []
        # Saved entry/exit conditions: backtest aur paper DONO ko wahi
        # custom condition branch chalan hai (pehle yahin [] tha).
        ent_c = _load_conds(s, "entry_conditions")
        ext_c = _load_conds(s, "exit_conditions")

        _engine_holder = {}
        _scan_entries = []
        _scan_attempts = []
        _ts = float(timeout_s or _LIVE_TIMEOUT_S)

        def _run():
            from core.services.backtest_engine import BacktestEngine
            eng = BacktestEngine(is_live=False)
            _engine_holder["eng"] = eng
            eng._phase = "engine-init"
            # Paper signal check on TODAY's live bars: no same-day bhavcopy
            # print exists, so allow a REAL live chain/broker LTP to price the
            # entry (never a synthetic BS premium). Backtests don't set this.
            eng._allow_live_premium = True
            # Signal-scan fast path: warmup bars ki pricing skip + aaj ke
            # contracts memoized (per-bar lakehouse/DB/live-chain hits hi
            # 15s timeout ka root cause the). Sirf is scan engine par lagta
            # hai - backtests aur daily gate bilkul unaffected.
            eng._live_signal_scan = True
            eng._scan_from_date = today
            eng._live_fetch_budget = 40
            # OPEN-ENTRY RECORDER: engine trade_list me sirf CLOSED trades
            # aate hain. Aaj ki entry jo abhi open hai (SL/TP hit nahi) wo
            # trade_list me nahi dikhti thi -> scan "no signal" bolta tha
            # aur paper trade kabhi lagta hi nahi tha (user complaint).
            # Successful _enter_single/_enter_spread calls record karo;
            # neeche fired-determination me aaj ki recorded entry ko bhi
            # signal mana jayega (execution pricing exact contract par
            # _execute_legs me hi hoti hai - rules unchanged).
            try:
                _orig_single = eng._enter_single

                def _rec_single(_d, _spot, _sym, _leg, _ss, _dt_, _od, _o=_orig_single):
                    _scan_attempts.append(str(_d)[:10])
                    _r = _o(_d, _spot, _sym, _leg, _ss, _dt_, _od)
                    if _r:
                        _scan_entries.append(_r)
                    return _r

                eng._enter_single = _rec_single
            except Exception:
                pass
            try:
                _orig_spread = eng._enter_spread

                def _rec_spread(_d, _spot, _sym, _legs_, _ss, _dt_, _od, _o=_orig_spread):
                    _scan_attempts.append(str(_d)[:10])
                    _r = _o(_d, _spot, _sym, _legs_, _ss, _dt_, _od)
                    if _r:
                        _scan_entries.append(_r)
                    return _r

                eng._enter_spread = _rec_spread
            except Exception:
                pass
            # Live worker already enforces `_entry_window_ok_for` (outer);
            # don't double-reject today's signals inside the engine on
            # `entry_time_window` — that produced eval + no `_today_tl`.
            eng._ignore_entry_time_window = True
            # NEXT-CANDLE execution + real deadline (spec): signal on closed
            # bar T, fill on T+1 open. STRICT per-strategy timeout (15s
            # safety-net; bars per-cycle cache se aate hain isliye asal
            # cycle isse bahut kam hai). One slow strategy cannot stall the
            # worker loop or saturate API/DB. No 121s engine-run hangs.
            eng._deadline = time.time() + max(0.5, _ts - 0.5)
            try:
                eng.bt_expiry = str((adv or {}).get("expiry_date") or "")
            except Exception:
                pass
            eng._phase = "engine-run"
            # COUNTING + FILTERING FIX: `_in_range = cur_date >= start_date`.
            # Passing start_date=today made `signals_evaluated=0` whenever no
            # today bar was evaluated (warmup/prev-day bars dominated). Use
            # first bar date for EVALUATION counting; `_today_tl` still
            # filters actual entry_date == today. end_date stays today.
            # SPEC: cap default 5m history to 100 bars (80-100) unless a
            # strategy explicitly requires longer indicator period. Prevents
            # `engine deadline reached` truncation + 150-375 bar hangs.
            _cap = int((risk or {}).get("max_lookback_bars")
                       or (adv or {}).get("max_lookback_bars")
                       or _LIVE_MAX_BARS)
            _cap = max(5, min(_cap, 500))
            _eb = bars[-_cap:] if len(bars) > _cap else list(bars)
            _eval_start = (str((_eb[0] or {}).get("trade_date") or today)[:10]
                           if _eb else today)
            return eng.run(_eb, sym, _eval_start, today,
                           inds if isinstance(inds, list) else [],
                           ent_c, ext_c, legs if isinstance(legs, list) else [],
                           adv, risk, is_live=False)

        import concurrent.futures as _cf
        # Real timeout (no shutdown(wait=True) trap), see daily gate above.
        _ex = _cf.ThreadPoolExecutor(max_workers=1)
        _t0 = time.time()
        try:
            res = _ex.submit(_run).result(timeout=_ts)
        except Exception as e:
            _eng = _engine_holder.get("eng")
            _ph = str(getattr(_eng, "_phase", "") or "")
            _dl = bool(getattr(_eng, "_deadline_hit", False))
            return None, (f"engine timeout/fail after {time.time()-_t0:.1f}s "
                          f"({_ph}{' deadline' if _dl else ''}, "
                          f"{type(e).__name__} {str(e)[:35]})"[:100]), None, 0.0
        finally:
            _ex.shutdown(wait=False, cancel_futures=True)
        try:
            # CRITICAL FIX (24-11): purana path `metrics.trade_list` hamesha
            # KHALI tha - _final_res (routes/strategy_builder.py) metrics ko
            # selective fields se banata hai, trade_list TOP-LEVEL hota hai
            # (wahi bug _today_signal me pehle fix hua tha). Is wajah se live
            # intraday worker ko kabhi koi signal nahi milta tha = ZERO auto
            # paper trades. Ab top-level FIRST, metrics fallback (direct
            # BacktestEngine.run path ke liye).
            tl = (res or {}).get("trade_list") or ((res or {}).get("metrics") or {}).get("trade_list") or []
        except Exception:
            tl = []
        fired = []
        try:
            _today_tl = [t for t in tl if str(t.get("entry_date", ""))[:10] == today]
            # Same parity gate as _today_signal. `need_more_than=unlimited`
            # removes the `already paper-traded` Nth cap; `max_trades_per_day`
            # in risk still bounds total orders separately.
            _nm = _norm_need_more_than(need_more_than)
            _unlimited = _nm < 0
            _ordered = sorted(_today_tl, key=lambda x: str(x.get("entry_time") or ""))
            if not _unlimited and _nm > 0:
                if len(_ordered) <= _nm:
                    return None, (f"aaj backtest me sirf {len(_ordered)} signal the, "
                                  f"{_nm} already paper-traded"), None, 0.0
                try:
                    _times = [str(t.get("entry_time") or "")[:5] for t in _ordered
                              if str(t.get("entry_time") or "").strip()]
                    _nxt = _times[_nm] if len(_times) > _nm else ""
                    import datetime as _dt4
                    _now_ist = (_dt4.datetime.utcnow() + _dt4.timedelta(hours=5, minutes=30)).strftime("%H:%M")
                    if _nxt and _now_ist < _nxt:
                        return None, f"agla backtest signal {_nxt} par hai - abhi skip", None, 0.0
                except Exception:
                    pass
            _pick_idx = 0 if _unlimited else min(_nm, len(_ordered) - 1)
            _pick = _ordered[_pick_idx] if _ordered else None
            _sig_strike = None
            _sig_price = 0.0
            if _pick:
                _sig_strike = _pick.get("strike")
                try:
                    _sig_price = float(_pick.get("entry_price") or 0)
                except Exception:
                    _sig_price = 0.0
            for t in ([_pick] if _pick else []):
                _matched, _spread = _legs_for_backtest_trade(t, legs)
                if _spread:
                    # All legs of a defined-risk spread enter together at the
                    # engine's exact strikes/premiums. One shared signal strike
                    # would collapse a Bull Put Spread into two same-strike legs.
                    fired = _matched
                    _sig_strike = None
                    _sig_price = 0.0
                else:
                    for leg in _matched:
                        if leg not in fired:
                            fired.append(leg)
        except Exception:
            pass
        if not fired and _scan_entries:
            # OPEN-ENTRY fallback: aaj ki entry engine me bani par position
            # abhi open hai (SL/TP hit nahi) isliye closed trade_list me
            # nahi aayi - scan usko "no signal" bol raha tha aur paper trade
            # kabhi lagta hi nahi tha. Recorded entry hi aaj ka confirmed
            # signal hai; asli order pricing _execute_legs me hoti hai.
            try:
                _today_entries = [e for e in _scan_entries
                                  if str(e.get("date") or e.get("entry_date") or "")[:10] == today]
                if _today_entries:
                    _e0 = _today_entries[0]
                    if _e0.get("is_spread") or _e0.get("type") == "spread":
                        _matched, _spread = _legs_for_backtest_trade(
                            {"is_spread": True, "legs_detail": _e0.get("legs") or []}, legs)
                        if _spread:
                            fired = _matched
                    else:
                        _lg0 = ((_e0.get("legs") or [{}])[0] or {})
                        _t0 = {"option_type": _lg0.get("option_type"),
                               "position": str(_lg0.get("type") or _e0.get("type") or "")}
                        _matched, _spread = _legs_for_backtest_trade(_t0, legs)
                        if _matched and not _spread:
                            fired = list(_matched)
                            try:
                                _sig_strike = float(_e0.get("strike"))
                            except Exception:
                                _sig_strike = None
                            try:
                                _sig_price = float(_e0.get("price") or 0)
                            except Exception:
                                _sig_price = 0.0
            except Exception:
                pass
        if fired:
            # NEXT-CANDLE audit: signal confirmed at close of candle T, paper
            # order placed at the opening tick of candle T+1. Log both clocks.
            try:
                _sig_bar = bars[-1] if bars else {}
                _sig_clock = str(_sig_bar.get("bar_time") or "")[:16]
                if not _sig_clock:
                    _sig_clock = str(_sig_bar.get("trade_date") or "")[:10]
            except Exception:
                _sig_clock = ""
            try:
                import datetime as _dt_sig
                _istnow = (_dt_sig.datetime.utcnow() + _dt_sig.timedelta(hours=5, minutes=30)).strftime("%H:%M")
            except Exception:
                _istnow = ""
            return fired, (f"{len(fired)} leg(s) fired on {_tf0} "
                           f"(signal T-close {_sig_clock} -> entry T+1 open {_istnow})"), _sig_strike, _sig_price
        # Diagnostic note: ab "no signal" ke saath bars / evaluated / rejection
        # reasons bhi dikhte hain — bank nifty ce buy jaise strategies ke liye
        # pata chalta hai ki data nahi, signal nahi ya entry-window band hai.
        _why = []
        try:
            _mt = ((res or {}).get("metrics") or {})
            _ev = _mt.get("signals_evaluated")
            if _ev is not None:
                _why.append(f"eval={_ev}")
            _rj = _mt.get("rejected") or (res or {}).get("rejected") or {}
            if isinstance(_rj, dict):
                _top = sorted(_rj.items(), key=lambda kv: -float(kv[1] or 0))[:2]
                _why += [f"{k}:{v}" for k, v in _top]
        except Exception:
            pass
        _dl = bool(getattr(_engine_holder.get("eng"), "_deadline_hit", False))
        if _dl:
            _why.append("engine deadline reached")
        try:
            _se_today = [e for e in _scan_entries
                         if str(e.get("date") or e.get("entry_date") or "")[:10] == today]
            _why.append(f"scan_entries_today={len(_se_today)}")
            if _scan_entries and not _se_today:
                _why.append(f"scan_entries_total={len(_scan_entries)}")
            if _se_today:
                _why.append(f"first_today={_se_today[0].get('date')} {_se_today[0].get('time')}")
            _att_today = [d for d in _scan_attempts if d == today]
            _why.append(f"entry_attempts_today={len(_att_today)}")
        except Exception:
            pass
        try:
            _src_c = getattr(_engine_holder.get("eng"), "_scan_src_counts", {}) or {}
            if _src_c:
                _why.append("src=" + ",".join(f"{k}:{v}" for k, v in sorted(_src_c.items())))
        except Exception:
            pass
        return None, (f"no {_tf0} signal right now"
                      + (f" ({len(bars)} bars, {'; '.join(_why)})" if _why else "")), None, 0.0
    except Exception as e:
        return None, (f"signal-check fail: {e}"[:120]), None, 0.0


def _execute_legs(s, legs, db, tm, today, force_paper=False,
                  signal_strike=None, signal_price=None):
    """Shared leg executor: live ATM + place_trade per leg. Returns (placed, notes).

    LIVE ROUTING (user fix): is strategy ka Live toggle ON ho + khud REAL
    broker session (token) baitha ho to signal legs REAL broker order ki tarah
    gayengi (poori live sanity-chain: lot-guard, entry cutoff, real
    LTP, fill-verify) — pehle ye hamesha sirf PAPER me jaati thi, isliye
    Live-ON strategy kabhi broker me order nahi janti thi. Live fail ho to
    wadi ki purani tarah paper leg lagegi + error note me raas reason.

    force_paper=True (sirf routes/strategies.py ka manual Paper button):
    live detection pura ignore - legs HAMESHA paper me jaati hain. Paper
    button ka FORCE par koi REAL broker order kabhi nahi jayega (real money
    sirf Live button / live worker se). Default False = bilkul purana
    behavior, auto-worker/live-parity bilkul untouched.

    signal_strike/signal_price (25-11 PARITY FIX): backtest signal ke saath
    SAME strike aur entry price use karo — paper live ATM se alag strike
    laga raha tha jisse SL immediately hit ho raha tha."""
    import json as _js
    from core.services.live_market_data import LiveMarketData
    from utils.helpers import get_strike_step
    placed, notes = [], []
    sid = s.get("id")
    try:
        rm = _js.loads(s.get("risk_management") or "{}")
    except Exception:
        rm = {}
    # SINGLE shared SL/TP resolver (backtest + paper + live same rule):
    # pct -> rs -> leg -> default Rs1500/3000. Pehle backtest alag rule
    # chala raha tha (0 = disabled, Rs500/1000) - isi se backtest ka exit
    # distribution paper se alag tha (win-rate gap).
    try:
        _legs0 = _js.loads(s.get("legs") or "[]")
    except Exception:
        _legs0 = []
    sym = str(s.get("symbol") or "").upper()
    try:
        from utils.helpers import resolve_strategy_sltp as _res_sltp
        # symbol chahiye - per-index tight defaults (rulebook 16-11-2026:
        # NIFTY 15/20, FINNIFTY 18/22, BANKNIFTY 25/35 points) tab lagte
        # hain jab strategy me explicit SL/TP nahi hai.
        sl, sl_u, tp, tp_u = _res_sltp(rm, (_legs0[0] if _legs0 else {}), symbol=sym)
    except Exception:
        sl, sl_u, tp, tp_u = 1500.0, "rs", 3000.0, "rs"
    if not sym:
        return placed, ["no symbol - skipped"]
    try:
        spot = LiveMarketData().get_spot_price(sym) or 0
    except Exception:
        spot = 0
    if spot <= 0:
        return placed, [f"{s.get('name')}: no live spot - skipped"]
    step = get_strike_step(sym)
    atm = round(spot / step) * step if step > 0 else spot
    # ---- LIVE mode detection (strict, fail-CLOSED) ----
    _live_mode, _live_broker = False, ""
    try:
        from routes.strategies import _strat_live_enabled as _sle
        if bool(_sle(db, sid)):
            try:
                from routes.broker import _real_token as _rt, BROKER_ORDER as _BO
                for _b in _BO:
                    if _rt(_b):
                        _live_mode, _live_broker = True, _b
                        break
            except Exception:
                _live_mode = False
    except Exception:
        _live_mode = False
    if force_paper and _live_mode:
        # Paper button per kabhi real order nahi - live routing yahan band.
        _live_mode = False
    if _live_mode:
        notes.append(f"{s.get('name')}: LIVE route via {_live_broker}")
    # Spread legs from ONE signal share an exit group: SL/TP monitor closes
    # them together, same as the backtest's single net-premium exit.
    try:
        import uuid as _uuid
        _spread_group = _uuid.uuid4().hex[:12] if len(legs or []) > 1 else ""
    except Exception:
        _spread_group = ""
    from routes.option_chain import place_trade, TradeRequest
    for leg in legs:
        try:
            opt = str(leg.get("option_type") or "CE").upper()
            if opt not in ("CE", "PE"):
                continue
            txn = str(leg.get("transaction") or "buy").upper()
            if txn not in ("BUY", "SELL"):
                txn = "BUY"
            sel = str(leg.get("strike_selection") or "atm").lower()
            dist = int(leg.get("otm_distance") or 0)
            # PARITY (25-11): backtest signal ke saath hi strike/use karo —
            # live ATM se alag strike laga ne par SL immediately hit hota tha.
            if leg.get("strike_override") not in (None, ""):
                # Engine's exact strike for THIS leg of a spread (parity).
                strike = float(leg["strike_override"])
            elif signal_strike:
                strike = float(signal_strike)
            else:
                strike = atm
                if sel == "otm":
                    strike = atm + (dist * step if opt == "CE" else -dist * step)
                elif sel == "itm":
                    strike = atm + (-dist * step if opt == "CE" else dist * step)
            # ---- OTM cap guard (user rule 27-10-2026: "otm 20 filter") ----
            # Strike live spot se otm_pct_cap % se DUR ho to leg SKIP - far
            # OTM junk stock strikes (BOSCHLTD 47000 CE jab spot ~19K hai)
            # auto fire nahi honge. Cap strategy ke advanced_options me
            # 'otm_pct_cap' se set ho sakta hai (default 20).
            try:
                # DB me advanced_options aksar JSON STRING hota hai - purane
                # code me string par .get() called -> AttributeError -> cap
                # hamesha 20.0 (user ka saved cap ignore ho jata tha).
                _ao_raw = s.get("advanced_options") or {}
                _ao = _js.loads(_ao_raw) if isinstance(_ao_raw, str) else _ao_raw
                _cap = float((_ao or {}).get("otm_pct_cap") or 20.0)
            except Exception:
                _cap = 20.0
            try:
                _dist_pct = abs(float(strike) - float(spot)) / float(spot) * 100.0
            except Exception:
                _dist_pct = 0.0
            if _dist_pct > _cap:
                notes.append(f"{s.get('name')}: {sym} {int(strike)}{opt} spot-{spot:g} ({_dist_pct:.1f}% OTM > cap {_cap:g}%) - SKIP")
                continue
            # PARITY FIX (18-12): jis strategy ka OPEN PAPER position hai, usi
            # strike/expiry par LIVE order bhejo. Purane code me live ATM strike
            # (spot badhne par 25750) gaya jabki app open position 25650 dikha
            # rahi thi -> user ko dono alag contract dikhte the (1:21 PM order).
            _live_expiry = ""
            if _live_mode:
                try:
                    _op = db.fetch_one(
                        "SELECT strike_price, expiry_date FROM paper_trades "
                        "WHERE strategy_id=? AND status='open' AND symbol=? AND option_type=? "
                        "AND (trade_mode IS NULL OR trade_mode!='live') "
                        "ORDER BY id DESC LIMIT 1", [sid, sym, opt])
                except Exception:
                    _op = None
                if _op and float(_op.get("strike_price") or 0) > 0:
                    strike = float(_op["strike_price"])
                    _live_expiry = str(_op.get("expiry_date") or "")[:10]
                    notes.append(f"{s.get('name')}: live strike aligned to open paper {int(strike)}{opt}")
            # ---- SINGLE FRESH LTP for PAPER + LIVE of this signal ----
            # Fresh WS/direct Fyers LTP only; 429/timeout => SKIP (abort), no
            # cached/stale/model price ever reaches broker or paper.
            from core.services.execution_price import signal_ltp
            _sig_exp = _live_expiry or str(leg.get("expiry_date") or leg.get("expiry") or "")
            _fp = signal_ltp(sym, float(strike or 0), opt, _sig_exp)
            if not _fp or _fp.ltp <= 0:
                notes.append(f"{s.get('name')}: FRESH LTP na mila (WS/quote unavailable ya 429) - {sym} {int(strike)}{opt} SKIP (stale price par order nahi)")
                continue
            # Spread-aware marketable execution price: BUY=Ask(+tick),
            # SELL=Bid(-tick); fallback LTP ± half-spread. Paper + LIVE dono
            # ek hi price par.
            _exec_ltp = _fp.execution_price(txn)
            _exec_src = _fp.source
            try:
                from utils.helpers import check_min_premium as _cmp_auto
                _merr_auto = _cmp_auto(_exec_ltp, opt)
                if _merr_auto:
                    notes.append(f"{s.get('name')}: {sym} {int(strike)}{opt} premium ₹{_exec_ltp:.2f} < ₹15 floor - SKIP")
                    continue
            except Exception:
                pass
            # ---- LIVE leg (Live toggle ON + real broker) ----
            if _live_mode:
                _done = False
                try:
                    import asyncio as _aio
                    from routes.broker import LiveOrderRequest, place_live_order
                    _lreq = LiveOrderRequest(
                        symbol=sym, option_type=opt, transaction_type=txn,
                        quantity=max(1, int(leg.get("lots") or 1)),
                        strike=float(strike or 0), expiry=_live_expiry or str(leg.get("expiry_date") or leg.get("expiry") or ""),
                        stop_loss=sl, take_profit=tp, sl_unit=sl_u, tp_unit=tp_u,
                        trade_type="intraday",
                        strategy_id=int(sid or 0), dry_run=False,
                        execution_ltp=_exec_ltp)
                    # execution_ltp fresh hai -> place_live_order ko doosra
                    # network quote nahi karna; LIMIT = exact fresh LTP.
                    _lres = _aio.run(place_live_order(_lreq, fast=1))
                    if isinstance(_lres, dict) and _lres.get("success"):
                        placed.append({
                            "strategy": s.get("name"), "mode": "LIVE",
                            "broker_order_id": _lres.get("broker_order_id", ""),
                            "trade_id": _lres.get("trade_id"),
                            "entry": _lres.get("entry_price"),
                            "fetched_ltp": _exec_ltp, "ltp_source": _exec_src,
                            "ltp": _fp.ltp, "bid": _fp.bid, "ask": _fp.ask,
                            "spread": _fp.spread,
                            "order_type": _lres.get("order_type") or "LTP",
                            "rolled_to": _lres.get("rolled_to", ""),
                            "strike_snapped": None})
                        _done = True
                        # BOTH ON: LIVE ke saath paper trade bhi - dono sankhya same.
                    else:
                        _lerr = _lres.get("error") or "unknown" if isinstance(_lres, dict) else str(_lres)[:160]
                        _ltype = _lres.get("rejection_type") or "other" if isinstance(_lres, dict) else "other"
                        notes.append(f"{s.get('name')}: LIVE REJECT ({_ltype}) @LTP ₹{_exec_ltp} [{_exec_src}]: {str(_lerr)[:140]} - paper par gayi")
                except Exception as e:
                    notes.append(f"{s.get('name')}: LIVE crash ({str(e)[:160]}) - paper par gayi")
                # yahan '_done' par continue NAHI: har signal par paper trade banti hai.
                try:
                    _has_open_paper = bool(db.fetch_one(
                        "SELECT id FROM paper_trades WHERE strategy_id=? AND status='open' "
                        "AND (trade_mode IS NULL OR trade_mode!='live') LIMIT 1", [sid]))
                except Exception:
                    _has_open_paper = False
                if _has_open_paper:
                    # Live fail + paper copy pehle se open: duplicate paper
                    # entry mat lagao (BOTH ON me paper position live ko
                    # block nahi karti, par double paper bhi nahi banega).
                    notes.append(f"{s.get('name')}: paper copy already open - duplicate paper entry skip")
                    return {"placed": placed, "notes": notes}
            req = TradeRequest(
                symbol=sym, option_type=opt, strike=float(strike),
                expiry=str(leg.get("expiry_date") or leg.get("expiry") or ""), date=today,
                transaction_type=txn,
                quantity=max(1, int(leg.get("lots") or 1)),
                stop_loss=sl, take_profit=tp,
                sl_unit=sl_u, tp_unit=tp_u,
                trade_type="intraday", strategy_id=int(sid or 0),
                execution_ltp=_exec_ltp)
            res = place_trade(req)
            if isinstance(res, dict) and res.get("trade_id"):
                # Signal Time (UI Recent Trades me '—' aa raha tha): actual
                # worker eval timestamp auto_action JSON me store karo (no new
                # DB column/migration). Backtest ke signal_time se parity.
                try:
                    import datetime as _dt5, json as _js5
                    _ist5 = _dt5.timezone(_dt5.timedelta(hours=5, minutes=30))
                    _stamp5 = _dt5.datetime.now(_ist5).strftime("%Y-%m-%d %H:%M:%S")
                    _arow5 = db.fetch_one("SELECT auto_action FROM paper_trades WHERE id=?", [res["trade_id"]])
                    _aad5 = _js5.loads((_arow5 or {}).get("auto_action") or "{}") or {}
                    if isinstance(_aad5, dict):
                        _aad5["signal_time"] = _stamp5
                        _aad5["execution_mode"] = "PAPER"
                        _aad5["fetched_ltp"] = _exec_ltp
                        _aad5["ltp_source"] = _exec_src
                        _aad5["ltp"] = _fp.ltp
                        _aad5["bid"] = _fp.bid
                        _aad5["ask"] = _fp.ask
                        _aad5["spread"] = _fp.spread
                        _aad5["requested_ltp"] = _exec_ltp
                        # PARITY FIX (25-11): signal entry price (backtest ke
                        # model premium se) store karo taaki SL/TP levels
                        # backtest se match hon. Live entry price alag ho
                        # sakti hai (LTP vs model), isliye signal_price se
                        # SL/TP levels calculate karo.
                        _leg_sig_px = float(leg.get("_signal_price") or 0) or float(signal_price or 0)
                        if _leg_sig_px > 0:
                            _aad5["signal_entry_price"] = round(_leg_sig_px, 2)
                        if _spread_group:
                            _aad5["spread_group"] = _spread_group
                        db.execute("UPDATE paper_trades SET auto_action=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                                   [_js5.dumps(_aad5), res["trade_id"]])
                except Exception:
                    pass
                placed.append({"strategy": s.get("name"), "mode": "PAPER",
                               "trade_id": res["trade_id"],
                               "entry": res.get("entry_price"),
                               "fetched_ltp": _exec_ltp, "ltp_source": _exec_src,
                               "ltp": _fp.ltp, "bid": _fp.bid, "ask": _fp.ask,
                               "spread": _fp.spread,
                               "execution_mode": "PAPER",
                               "rolled_to": res.get("rolled_to", ""),
                               "strike_snapped": res.get("strike_snapped") or None})
            elif isinstance(res, dict) and res.get("error"):
                notes.append(f"{s.get('name')}: {str(res['error'])[:100]}")
                break
        except Exception as e:
            notes.append(f"{s.get('name')}: leg failed {e}"[:120])
            break
    return placed, notes


def _parse_clock_min(value, fallback=0):
    try:
        s = str(value or "").strip()
        if not s:
            return fallback
        p = s.split(":")
        return max(0, min(23 * 60 + 59, int(p[0]) * 60 + int(p[1]) if len(p) > 1 else int(p[0]) * 60))
    except Exception:
        return fallback


def _entry_window_ok_for(adv: dict, note_out: list, _now=None):
    """Paper strategy entry timing (user rule 26-10-2026):

    - [entry_time, entry_time+15m)       = ON-TIME entry (backtest parity,
      backtest engine entry_time par hi entry lagata hai - ye window pehle
      wali priority hai, jab tak khali slot hai)
    - entry_time window miss hone par bhi 15:00 (3 PM) market cutoff tak
      entry ALLOWED - user demand: "market hours 3 baje tak order lagta
      hai". Late entries same open/max-day guards + 15:00 entry cutoff se
      bound hain (place_for_strategy me pehle se guard hai).
    - entry_time se PEHLE                = wait (abhi entry nahi)
    - 15:00 ke baad / market band        = skip (entry_open_ist guard bhi)

    _now: test hook (IST datetime or ISO string)."""
    try:
        import datetime as _dt
        if _now is None:
            _now = _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=5, minutes=30)))
        elif isinstance(_now, str):
            _now = _dt.datetime.fromisoformat(_now)
        _mins = _now.hour * 60 + _now.minute
        # STRATEGY-LEVEL ENTRY WINDOW (new builder control): same window the
        # backtest engine uses, so a morning-only / afternoon-only strategy
        # can never place paper entries outside its configured IST window.
        # Existing strategies WITHOUT entry_window keep the legacy
        # entry_time(+15m) then till-15:00 rule below (no behaviour change).
        _ew = (adv or {}).get("entry_window")
        if isinstance(_ew, dict) and (_ew.get("start") or _ew.get("end")):
            _ws = _parse_clock_min(_ew.get("start"), 9 * 60 + 15)
            _we = _parse_clock_min(_ew.get("end"), 15 * 60)
            if _we < _ws:
                _ws, _we = 9 * 60 + 15, 15 * 60
            _lbl = str(_ew.get("label") or "Entry Window")
            if _mins < _ws:
                if note_out is not None:
                    note_out.append(f"{_lbl} {_ew.get('start')} se pehle - entry skip")
                return False, str(_ew.get("start") or "09:15")
            if _mins > _we:
                if note_out is not None:
                    note_out.append(f"{_lbl} {_ew.get('end')} ke baad - entry skip (exits chalu)")
                return False, str(_ew.get("end") or "15:15")
            return True, str(_ew.get("start") or "09:15")
        _et = str((adv or {}).get("entry_time") or "09:35").strip()[:5]
        try:
            _eh, _em = _et.split(":")
            _start = int(_eh) * 60 + int(_em)
        except Exception:
            _start = 9 * 60 + 35
        _end = _start + _ENTRY_WINDOW_MIN
        if _start <= _mins < _end:
            return True, _et
        if _mins < _start:
            if note_out is not None:
                note_out.append(f"entry_time {_et} se pehle - entry us time par hogi - skipped")
            return False, _et
        # Late entry: entry_time window miss, par 15:00 cutoff tak allowed
        # (market hours rule - user demand 26-10-2026).
        _cutoff = 15 * 60  # 15:00 IST entry cutoff (3 PM)
        if _mins < _cutoff:
            return True, _et
        if note_out is not None:
            note_out.append(f"entry_time {_et} window ke baad 15:00 cutoff par entry band hai - skipped")
        return False, _et
    except Exception:
        return True, ""  # fail-open (manual button par koi rok nahi)


def place_for_strategy(sid, signal_check="daily", timeframe=None, cycle_cache=None):
    """Place paper trades for ONE strategy now (used by worker + save hook).
    signal_check: 'daily' (backtest gate), 'intraday' (live bar gate on the
    strategy's OWN timeframe — 5m/15m/etc), 'done' (caller already gated).
    Same open/max-day guards, so Save is idempotent. Returns {placed, notes}.
    timeframe: explicit canonical TF from the single-source resolver; when
    omitted it is resolved from the saved strategy config."""
    placed, notes = [], []
    try:
        import json as _js
        from core.models.database import Database
        from core.models.trade_model import TradeModel
        from core.services.live_market_data import LiveMarketData
        from utils.helpers import get_strike_step
        db = Database.get_instance()
        tm = TradeModel()
        today = _ist_today()
        s = db.fetch_one("SELECT * FROM strategies WHERE id=?", [sid])
        if not s:
            return {"placed": placed, "notes": ["strategy not found"]}
        # 3:00 PM entry cutoff (user rule): iske baad worker/save-hook/manual
        # se KOI nayi entry nahi. Exits (SL monitor) isse affected nahi.
        try:
            from core.services.sl_monitor import entry_open_ist as _eok
            from core.services.sl_monitor import entry_block_reason as _ebr
            if not bool(_eok()):
                return {"placed": placed, "notes": [_ebr()]}
        except Exception:
            pass
        # Paused/draft strategies stay stopped - only active ones trade.
        if str(s.get("status") or "") != "active":
            return {"placed": placed, "notes": [f"{s.get('name')}: status {s.get('status')} (paused) - skipped"]}
        # Entry-time window (backtest parity): entry_time (default 09:35) ke
        # window me hi auto entry, warna backtest bar-timings se alag prices
        # par entries lagti thi (paper/backtest/live fusion ka gap).
        try:
            adv0 = _js.loads(s.get("advanced_options") or "{}")
        except Exception:
            adv0 = {}
        if not isinstance(adv0, dict):
            adv0 = {}
        if not globals().get("_ENTRY_WINDOW_PASS", False):
            _ewok, _ewet = _entry_window_ok_for(adv0, notes)
            if not _ewok:
                return {"placed": placed, "notes": notes}
        try:
            rm0 = _js.loads(s.get("risk_management") or "{}")
        except Exception:
            rm0 = {}
        # User rule (2026-11): NO GLOBAL daily trade-count cap / no global
        # daily stop-loss circuit. Har strategy ka APNA max_trades_per_day
        # (rulebook: Sell 5, Buy 2; -1/blank = unlimited) respect hota hai -
        # backtest engine ke saath parity.
        n_today_count = 0
        _open_paper = []
        try:
            _open_rows = db.fetch_all(
                "SELECT id, trade_mode FROM paper_trades WHERE strategy_id=? AND status='open'",
                [sid]) or []
        except Exception:
            _open_rows = None
        if _open_rows is None:
            try:
                _ho = db.fetch_one(
                    "SELECT id FROM paper_trades WHERE strategy_id=? AND status='open' LIMIT 1", [sid])
                _open_rows = [dict(_ho, trade_mode="")] if _ho else []
            except Exception:
                _open_rows = []
        _open_live = [r for r in _open_rows
                      if str((r or {}).get("trade_mode") or "").lower() == "live"]
        _open_paper = [r for r in _open_rows
                       if str((r or {}).get("trade_mode") or "").lower() != "live"]
        # Live ON hai ya nahi (same strict check jo execution karta hai) -
        # sirf is guard ke liye, yahan execute wali variable available nahi.
        _live_on_g = False
        try:
            from routes.strategies import _strat_live_enabled as _sle_g
            from routes.broker import _real_token as _rt_g, BROKER_ORDER as _BO_g
            if bool(_sle_g(db, sid)) and any(_rt_g(_b) for _b in _BO_g):
                _live_on_g = True
        except Exception:
            _live_on_g = False
        if _live_on_g:
            # BOTH ON / LIVE ON (user rule 14-12): khuli PAPER position live
            # entry ko block nahi karti - sirf khuli LIVE position.
            if _open_live:
                return {"placed": placed, "notes": [f"{s.get('name')}: open LIVE position #{_open_live[0].get('id')} running - skipped"]}
        else:
            if _open_paper:
                return {"placed": placed, "notes": [f"{s.get('name')}: open position running - skipped"]}
            if _open_live:
                return {"placed": placed, "notes": [f"{s.get('name')}: open LIVE position running (live band hai) - skipped"]}
        try:
            n_today = db.fetch_one(
                "SELECT COUNT(*) as c FROM paper_trades WHERE strategy_id=? AND entry_date=?", [sid, today])
            n_today_count = int((n_today or {}).get("c", 0) or 0)
        except Exception:
            pass
        # ---- RULEBOOK (16-11-2026): per-strategy caps + re-entry policy ----
        # No GLOBAL cutoff/trade-count circuit. Sirf strategy ka apna
        # max_trades_per_day (Sell default 5, Buy default 2; -1/blank =
        # unlimited) aur "No Re-entry"/"RE Next Day" SL block - backtest
        # engine ke EXACT same rules (parity).
        try:
            from utils.helpers import norm_max_trades_per_day as _nmtd
            _mtd_raw = (rm0 or {}).get("max_trades_per_day")
            if _mtd_raw is not None and str(_mtd_raw).strip() != "":
                _mtd = _nmtd(_mtd_raw, -1)
                # -1 / 'unlimited' / '-unlimited' = UNLIMITED; only an
                # explicit non-negative cap blocks. `max_trades_per_day=-1`
                # is NOT "already reached".
                if _mtd >= 0 and n_today_count >= _mtd:
                    return {"placed": placed,
                            "notes": [f"{s.get('name')}: max_trades_per_day {_mtd} reached - skipped"]}
        except Exception:
            pass
        try:
            _pol_sl = str((adv0 or {}).get("reentry_on_sl") or "").strip().lower()
            if _pol_sl.startswith("no") or "next day" in _pol_sl:
                _last_exit = db.fetch_one(
                    "SELECT exit_status FROM paper_trades WHERE strategy_id=? AND entry_date=? "
                    "AND status!='open' ORDER BY exit_date DESC, id DESC LIMIT 1", [sid, today])
                if _last_exit and any(k in str(_last_exit.get("exit_status") or "").lower()
                                      for k in ("stoploss", "trailing_lock")):
                    return {"placed": placed,
                            "notes": [f"{s.get('name')}: No Re-entry after SL (rulebook) - skipped"]}
        except Exception:
            pass
        # SL COOLDOWN (user suggestion 17-12): SL hit ke baad 1-2 candle
        # (default 10 min = 2 x 5m) tak nayi entry band. 15-Dec wali 2-11s
        # ki lagataar 5 haar isi turant re-entry se thi. Purana "RE ASAP"
        # policy bhi ab cooldown respect karta hai. Config:
        # advanced_options.sl_cooldown_min (default 10), 0 = band.
        try:
            _ao_cd = adv0 or {}
            if isinstance(_ao_cd, str):
                _ao_cd = _js.loads(_ao_cd or "{}")
            _cd_min = float((_ao_cd or {}).get("sl_cooldown_min", 10) or 0)
            if _cd_min > 0:
                _last_sl = db.fetch_one(
                    "SELECT exit_status, updated_at, exit_date FROM paper_trades "
                    "WHERE strategy_id=? AND status!='open' "
                    "ORDER BY updated_at DESC, id DESC LIMIT 1", [sid])
                if _last_sl and any(k in str(_last_sl.get("exit_status") or "").lower()
                                    for k in ("stoploss", "trailing_lock")):
                    _sl_ts = str(_last_sl.get("updated_at") or "")
                    _sl_age_min = -1.0
                    if _sl_ts:
                        try:
                            import datetime as _dtc
                            _sl_dt = _dtc.datetime.fromisoformat(_sl_ts.replace("Z", "+00:00"))
                            if _sl_dt.tzinfo is None:
                                _sl_dt = _sl_dt.replace(tzinfo=_dtc.timezone.utc)
                            _sl_age_min = (_dtc.datetime.now(_dtc.timezone.utc) - _sl_dt).total_seconds() / 60.0
                        except Exception:
                            _sl_age_min = -1.0
                    if _sl_age_min < 0:
                        # updated_at parse na ho to exit_date (din) se comparison
                        _ed = str(_last_sl.get("exit_date") or "")[:10]
                        _sl_age_min = 0.0 if _ed >= str(today)[:10] else 9999.0
                    if _sl_age_min < _cd_min:
                        return {"placed": placed,
                                "notes": [f"{s.get('name')}: SL cooldown {_cd_min:g}min "
                                          f"(abhi {_sl_age_min:.1f}min) - re-entry skip"]}
        except Exception:
            pass
        try:
            legs = _js.loads(s.get("legs") or "[]")
        except Exception:
            legs = []
        if not legs:
            return {"placed": placed, "notes": [f"{s.get('name')}: no legs - skipped"]}
        if any(str(l.get("option_type", "")).upper() == "AUTO" for l in legs):
            return {"placed": placed, "notes": [f"{s.get('name')}: AUTO legs need manual direction - skipped"]}
        # Signal gate: 'daily' runs the backtest gate, 'intraday' runs the
        # live-15m gate (only fired legs), 'done' skips (caller gated).
        use_legs = legs
        _bt_summ = ""
        # Fail-CLOSED: gate me exception aaye to SKIP (place kabhi nahi).
        # Pehle `except: pass` tha - gate crash hone par bina signal entry
        # lag jati thi (andha trade). Ab crash = skip + wajah.
        _sig_strike = None
        _sig_price = 0.0
        if signal_check == "daily":
            try:
                _fires, _why, _sig_strike, _sig_price = _norm4(
                    _today_signal(sid, s, today, need_more_than=_norm_need_more_than(-1)))
            except Exception as _ge:
                return {"placed": placed,
                        "notes": [f"{s.get('name')}: signal-check crash - skipped ({str(_ge)[:80]})"]}
            if not _fires:
                return {"placed": placed, "notes": [f"{s.get('name')}: {_why} - skipped"]}
        elif signal_check == "intraday":
            try:
                _fired, _why, _sig_strike, _sig_price = _norm4(_intraday_signal(
                    sid, s, today, need_more_than=_norm_need_more_than(-1), timeframe=timeframe,
                    cycle_cache=cycle_cache))
            except Exception as _ge:
                return {"placed": placed,
                        "notes": [f"{s.get('name')}: live signal-check crash - skipped ({str(_ge)[:80]})"]}
            if not _fired:
                return {"placed": placed, "notes": [f"{s.get('name')}: {_why} - skipped"]}
            # CHART INDICATOR CONFIRMATION ho gaya (`_intraday_signal` sirf
            # closed bars par strategy ke apne indicators engine se chala
            # kar fired legs deta hai - leg side alignment engine ke andar).
            # Uske baad SAVED BT GATE: bina saved backtest (ya strategy-wise
            # bt_gate_* thresholds fail) par order NAHI lagega. Entry/exit
            # rules aur risk guards bilkul nahi badle - ye sirf ek
            # gatekeeper hai, fail par saaf wajah log me jayegi.
            _bt_ok, _bt_why, _bt_summ = _saved_bt_gate(s, adv0)
            if not _bt_ok:
                return {"placed": placed,
                        "notes": [f"{s.get('name')}: indicator confirmed [{_why}] par "
                                  f"Saved BT gate FAIL - skipped ({_bt_why})"]}
            use_legs = _fired
        # Multi-leg spread: signal helper stashed the engine's exact per-leg
        # strikes/premiums on the row. Use them so paper fires all legs together.
        use_legs = s.pop("_paper_leg_overrides", None) or use_legs
        _pl, _nt = _execute_legs(s, use_legs, db, tm, today,
                                 signal_strike=_sig_strike, signal_price=_sig_price)
        placed.extend(_pl)
        notes.extend(_nt)
        if signal_check == "intraday" and _pl:
            # User Log me saaf dikhe: indicator + Saved BT gate pass, aur
            # order Paper me laga ya Live (broker) me.
            try:
                _modes = ",".join(sorted({
                    str(p.get("mode") or ("live" if p.get("broker_order_id") else "paper"))
                    for p in _pl}))
            except Exception:
                _modes = "paper"
            notes.append(f"{s.get('name')}: indicator+Saved BT gate PASS ({_bt_summ}) mode={_modes}")
    except Exception as e:
        notes.append(f"strategy {sid} failed: {e}"[:120])
    return {"placed": placed, "notes": notes}


def live_signal_pass(min_interval=240):
    """Background live evaluation (every ~5 min, market hours): each ACTIVE
    strategy's indicators are evaluated on FRESH 15m candles; fired legs
    place paper trades immediately (max/day + open guards hold)."""
    global _LAST_RUN
    try:
        from core.models.database import Database
        db = Database.get_instance()
        try:
            rows = db.fetch_all(
                "SELECT * FROM strategies WHERE status='active' ORDER BY updated_at DESC"
            )
        except Exception:
            return {"placed": [], "notes": ["no-strategies-table"]}
        placed, notes = [], []
        from utils.helpers import resolve_timeframe as _rt_lv
        # PER-CYCLE CACHE + SYMBOL PREFETCH: is pass me har (symbol, tf) ke
        # bars sirf ek baar fetch honge (WS builder pehle), chahe us symbol
        # par 3 strategies hon. Prefetch bhi parallel hai aur 12s capped -
        # slow symbol baaki strategies ko nahi rokta (lock 8s par chhod
        # kar apna fetch kar lega).
        _cycle_cache = {}
        try:
            _uniq = []
            _seen_u = set()
            for _s in (rows or []):
                _k = (str(_s.get("symbol") or "").upper(),
                      _rt_lv(_s.get("advanced_options"), _s.get("timeframe")))
                if _k[0] and _k not in _seen_u:
                    _seen_u.add(_k)
                    _uniq.append(_k)
            if _uniq:
                import concurrent.futures as _cf_pre
                _today_pre = _ist_today()
                with _cf_pre.ThreadPoolExecutor(max_workers=min(4, len(_uniq))) as _ex_pre:
                    _futs = [_ex_pre.submit(_fetch_live_bars, _sym, _tf_u, _today_pre, _cycle_cache)
                             for (_sym, _tf_u) in _uniq]
                    for _f in _futs:
                        try:
                            _f.result(timeout=12)
                        except Exception:
                            pass
        except Exception:
            pass
        # Parallel per-strategy live signal check on EACH strategy's own TF.
        def _one_live(_s):
            try:
                _tf = _rt_lv(_s.get("advanced_options"), _s.get("timeframe"))
                # PHASE-FREE closed-bar dedupe (purana 1-45s bar_close_ready
                # window worker phase par depend tha: start-offset 46-59s ho
                # to 5m strategy kabhi evaluate hi nahi hoti thi). Ab: naya
                # closed bar -> evaluate ek baar; wahi bar -> waiting.
                # Bar key ENGINE ke bars se (WS + persisted + REST merge) aur
                # sirf AAJ ka bar gate band kar sakta hai; stale bar par
                # 15 min baad force re-eval (permanent deadlock nahi).
                _latest_bar = _live_latest_bar(_s.get("symbol"), _tf,
                                               today=_today_lv,
                                               cycle_cache=_cycle_cache)
                _bar_key = (_s.get("id"), _tf)
                # STRICT per-(sid, tf, bar_ts, side) processed-bar LOCK:
                # timeout/retry ke baad bhi ek hi candle par dobara order nahi.
                # Saath ka side-derived key leg transaction se banta hai (legs
                # abhi nahi parse kiye - neeche _lock_side nikala jata hai).
                _lock_side = ""
                try:
                    import json as _jslk
                    _lk_legs = _jslk.loads(_s.get("legs") or "[]")
                    _lk_sides = sorted({str((_l or {}).get("transaction") or "BUY").upper()
                                        for _l in _lk_legs if isinstance(_l, dict)})
                    _lock_side = "|".join(_lk_sides)
                except Exception:
                    _lock_side = "ANY"
                _lock_key = _bar_side_key(_s.get("id"), _tf, _latest_bar, _lock_side)
                _now_lk = time.time()
                with _LOCK:
                    # TTL expire karo (purana lock hatao)
                    for _lk in [k for k, v in _LIVE_BAR_LOCK.items()
                                if _now_lk - float(v or 0) > _LIVE_STALE_REEVAL_S]:
                        _LIVE_BAR_LOCK.pop(_lk, None)
                    _already_locked = _lock_key in _LIVE_BAR_LOCK
                    if not _already_locked and _latest_bar:
                        _LIVE_BAR_LOCK[_lock_key] = _now_lk
                if _already_locked and _latest_bar:
                    return {"placed": [], "notes": [f"{_tf} processed-bar lock ({_lock_side}) - is candle par pehle hi evaluate/order hua, duplicate skip"],
                            "_waiting": True, "_eval_ms": 0}
                if _latest_bar:
                    with _LOCK:
                        _seen = (_LIVE_EVAL_BAR.get(_bar_key) == _latest_bar
                                 and time.time() - float(_LIVE_EVAL_TS.get(_bar_key) or 0)
                                 < _LIVE_STALE_REEVAL_S)
                    if _seen:
                        return {"placed": [], "notes": [f"{_tf} latest closed bar already evaluated - waiting for next bar"],
                                "_waiting": True, "_eval_ms": 0}
                # OVERLAP GUARD: timeout ke baad purana thread network call me
                # phansa reh sakta hai; usi strategy par naya eval stack na ho.
                _sid_l = _s.get("id")
                with _LOCK:
                    if _sid_l in _LIVE_RUNNING:
                        return {"placed": [], "notes": [f"{_tf} pichla eval abhi chal raha hai - overlap skip"],
                                "_waiting": True, "_eval_ms": 0}
                    _LIVE_RUNNING.add(_sid_l)
                _t0 = time.time()
                _timed_out = False
                # STRICT per-STRATEGY timeout (not just engine-run): `_intraday_signal`
                # can't stall `_execute_legs`/premium/order path. One slow
                # strategy cannot block `live_signal_pass`. 15s safety-net
                # (bars cache + parallel prefetch ke saath cycle fast hai).
                import concurrent.futures as _cf_one
                _ex1 = _cf_one.ThreadPoolExecutor(max_workers=1)
                try:
                    _f1 = _ex1.submit(place_for_strategy, _s.get("id"),
                                      signal_check="intraday", timeframe=_tf,
                                      cycle_cache=_cycle_cache)
                except Exception:
                    with _LOCK:
                        _LIVE_RUNNING.discard(_sid_l)
                    raise
                # Discard tab jab thread SACH me khatam ho (timeout par bhi
                # future chalta rehta hai - tab tak overlap block rahe).
                _f1.add_done_callback(lambda _f, _sid=_sid_l: _LIVE_RUNNING.discard(_sid))
                try:
                    _res = _f1.result(timeout=_LIVE_TIMEOUT_S)
                except _cf_one.TimeoutError:
                    _timed_out = True
                    _res = {"placed": [],
                            "notes": [f"strategy timeout {_LIVE_TIMEOUT_S:g}s - skipped (agle cycle me retry hoga, bar mark nahi hua)"],
                            "_eval_ms": int((time.time() - _t0) * 1000)}
                finally:
                    _ex1.shutdown(wait=False, cancel_futures=True)
                # Bar tabhi "evaluated" mark karo jab attempt pura hua ho.
                # Timeout par mark NAHI - agle wake (60s) par wahi bar par
                # dobara try hoga (cold fetch uss tak warm ho jata hai).
                if _latest_bar and not _timed_out:
                    with _LOCK:
                        _LIVE_EVAL_BAR[_bar_key] = _latest_bar
                        _LIVE_EVAL_TS[_bar_key] = time.time()
                try:
                    _res["_eval_ms"] = int((time.time() - _t0) * 1000)
                except Exception:
                    pass
                return _res
            except Exception as _e:
                return {"placed": [], "notes": [f"live signal-check crash: {str(_e)[:100]}"],
                        "_eval_ms": 0}
        try:
            import concurrent.futures as _cf_lv
            _srows = list(rows or [])
            _today_lv = _ist_today()
            with _cf_lv.ThreadPoolExecutor(max_workers=max(4, min(8, len(_srows) or 4))) as _ex_lv:
                for _s, r in zip(_srows, _ex_lv.map(_one_live, _srows)):
                    _pl = r.get("placed", [])
                    placed.extend(_pl)
                    _nt = r.get("notes", []) or []
                    notes.extend(_nt[:2])
                    _tf_s = _rt_lv(_s.get("advanced_options"), _s.get("timeframe"))
                    _eval_ms = int(r.get("_eval_ms") or 0)
                    if r.get("_waiting"):
                        # routine: is closed bar par pehle hi evaluate ho chuka
                        _ap_log(_s.get("id"), _s.get("name"), "live", "waiting",
                                ("latest closed bar already evaluated; next bar ka wait"
                                 + f" (eval={_eval_ms}ms)"), timeframe=_tf_s)
                    elif _pl:
                        _ord = [{"order_id": str(p.get("trade_id", "")), "symbol": str(_s.get("symbol") or ""),
                                 "mode": str(p.get("mode") or ("live" if p.get("broker_order_id") else "paper")),
                                 "qty": p.get("qty", 1), "price": p.get("entry", 0)} for p in _pl[:4]]
                        _gate_note = next((n for n in _nt if "gate PASS" in n), "")
                        _mode_s = _ord[0].get("mode", "paper") if _ord else "paper"
                        _ap_log(_s.get("id"), _s.get("name"), "live", "order placed",
                                f"{len(_pl)} trade(s) mode={_mode_s} | {_gate_note} (eval={_eval_ms}ms)",
                                timeframe=_tf_s, order=_ord)
                    else:
                        _ap_log(_s.get("id"), _s.get("name"), "live", "skipped",
                                (" | ".join(_nt[:3]) or "no signal") + f" (eval={_eval_ms}ms)", timeframe=_tf_s)
        except Exception:
            for s in rows or []:
                try:
                    _tf = _rt_lv(s.get("advanced_options"), s.get("timeframe"))
                    r = place_for_strategy(s.get("id"), signal_check="intraday", timeframe=_tf,
                                           cycle_cache=_cycle_cache)
                    _pl = r.get("placed", [])
                    placed.extend(_pl)
                    _nt = r.get("notes", []) or []
                    notes.extend(_nt[:2])
                    _ap_log(s.get("id"), s.get("name"), "live",
                            "order placed" if _pl else "skipped",
                            (f"{len(_pl)} trade(s)" if _pl else " | ".join(_nt[:3]) or "no signal"))
                except Exception as _e:
                    _ap_log(s.get("id"), s.get("name"), "live", "error", str(_e)[:120])
        return {"placed": placed, "notes": notes[:12]}
    except Exception as e:
        return {"placed": [], "notes": [f"error: {e}"[:150]]}


def dry_run_status():
    """No trades placed. Reports per ACTIVE strategy: due or skip-reason.
    Used to diagnose empty history without touching anything."""
    out = []
    try:
        import json as _js
        from core.models.database import Database
        db = Database.get_instance()
        today = _ist_today()
        try:
            rows = db.fetch_all(
                "SELECT id, name, symbol, status, end_date, legs FROM strategies ORDER BY updated_at DESC"
            )
        except Exception as e:
            return {"error": f"strategies unreadable: {e}"[:150], "today": today}
        # BATCHED state (per-strategy 2 queries × N strategies = 13+ remote
        # DB round-trips -> endpoint 16s le raha tha, Render 429/502). Ab 2
        # queries poore set ke liye; fail ho to purana per-strategy path.
        _open_by_sid, _today_by_sid, _batch_ok = {}, {}, False
        _live_on_sids = set()
        try:
            from routes.strategies import _strat_live_enabled as _sle_d
            from routes.broker import _real_token as _rt_d, BROKER_ORDER as _BO_d
            _any_real = any(_rt_d(_b) for _b in _BO_d)
            for _s0 in rows:
                if _any_real and _sle_d(db, _s0.get("id")):
                    _live_on_sids.add(int(_s0.get("id") or 0))
        except Exception:
            pass
        try:
            for r in db.fetch_all(
                    "SELECT strategy_id, id, trade_mode FROM paper_trades WHERE status='open'"):
                _sid0 = int(r.get("strategy_id") or 0)
                # BOTH ON: open PAPER position live entry ko block nahi karta —
                # display me bhi 'wait' na dikhao agar strategy LIVE ON hai.
                if _sid0 in _live_on_sids and str((r.get("trade_mode") or "")).lower() != "live":
                    continue
                _open_by_sid.setdefault(_sid0, r.get("id"))
            for r in db.fetch_all(
                    "SELECT strategy_id, COUNT(*) AS c FROM paper_trades "
                    "WHERE entry_date=? GROUP BY strategy_id", [today]):
                _today_by_sid[int(r.get("strategy_id") or 0)] = int(r.get("c") or 0)
            _batch_ok = True
        except Exception:
            _batch_ok = False
        for s in rows or []:
            try:
                sid = s.get("id")
                st = str(s.get("status") or "")
                if st != "active":
                    out.append({"id": sid, "name": s.get("name"), "decision": "skip",
                                "reason": f"status={st} (Auto Trade ON karo)"})
                    continue
                if str(s.get("status") or "") != "active":
                    out.append({"id": sid, "name": s.get("name"), "decision": "skip",
                                "reason": f"status={s.get('status')} (paused = stopped)"})
                    continue
                try:
                    legs = _js.loads(s.get("legs") or "[]")
                except Exception:
                    legs = []
                if not legs:
                    out.append({"id": sid, "name": s.get("name"), "decision": "skip",
                                "reason": "no legs saved"})
                    continue
                if any(str(l.get("option_type", "")).upper() == "AUTO" for l in legs):
                    out.append({"id": sid, "name": s.get("name"), "decision": "skip",
                                "reason": "AUTO legs need manual direction"})
                    continue
                try:
                    if _batch_ok:
                        _open_id = _open_by_sid.get(int(sid or 0))
                        if _open_id:
                            out.append({"id": sid, "name": s.get("name"), "decision": "wait",
                                        "reason": f"open position #{_open_id} running"})
                            continue
                        _done_today = int(_today_by_sid.get(int(sid or 0)) or 0)
                    else:
                        # BOTH ON: sirf open LIVE position block karta hai;
                        # khuli PAPER position live entry ko rok nahi.
                        has_open = None
                        for _orow in (db.fetch_all(
                                "SELECT id, trade_mode FROM paper_trades "
                                "WHERE strategy_id=? AND status='open'", [sid]) or []):
                            if int(sid) in _live_on_sids and str((_orow.get("trade_mode") or "")).lower() != "live":
                                continue
                            has_open = _orow
                            break
                        if has_open:
                            out.append({"id": sid, "name": s.get("name"), "decision": "wait",
                                        "reason": f"open position #{has_open['id']} running"})
                            continue
                        # Daily trade-count cap removed (user rule 2026-11):
                        # count is informational only, never blocks.
                        try:
                            _nt = db.fetch_one(
                                "SELECT COUNT(*) as c FROM paper_trades WHERE strategy_id=? AND entry_date=?", [sid, today])
                            _done_today = int((_nt or {}).get("c", 0) or 0)
                        except Exception:
                            _done_today = 0
                except Exception as e:
                    out.append({"id": sid, "name": s.get("name"), "decision": "skip",
                                "reason": f"db check failed: {e}"[:120]})
                    continue
                out.append({"id": sid, "name": s.get("name"), "decision": "DUE",
                            "trades_today": _done_today,
                            "reason": f"{len(legs)} leg(s): guards pass, signal worker-pass par check hoga"
                                      " (koi daily trade cap nahi)"})
            except Exception:
                continue
        return {"today": today, "strategies": out}
    except Exception as e:
        return {"error": str(e)[:150]}


def start_background(interval_s=600):
    """Daemon thread: auto paper-trade scan every `interval_s` (default 10min,
    so a closed position re-enters intraday without manual clicks)."""
    # Restart/redeploy recovery: restore persisted worker state first.
    try:
        _load_worker_state()
    except Exception:
        pass
    def _onescan():
        try:
            _beat("daily-worker")
            r = run_once()
            with _LOCK:
                _STATE["last_daily"] = {"placed": len(r.get("placed", [])),
                                        "notes": (r.get("notes", []) or [])[:3],
                                        "skipped": r.get("skipped", "")}
            if r.get("placed"):
                try:
                    print(f"[auto-paper] placed: {r['placed']}", flush=True)
                except Exception:
                    pass
            _beat("daily-worker")
            _persist_worker_state()
        except Exception:
            pass

    def _loop():
        # NON-BLOCKING: har cycle chala hi rehta hai — koi bhi exception
        # thread ko permanently kill nahi karta (pehle break tha).
        while True:
            try:
                _onescan()
            except Exception:
                pass
            try:
                time.sleep(interval_s)
            except Exception:
                time.sleep(1)  # never exit the worker loop
    try:
        th = threading.Thread(target=_loop, name="auto-paper", daemon=True)
        th.start()
        return True
    except Exception:
        return False


def start_live_background(interval_s=300):
    """Daemon thread: live 15m signal evaluation every `interval_s`."""
    def _onescan():
        try:
            _beat("live-worker")
            r = {"placed": [], "notes": []}
            try:
                from core.services.sl_monitor import market_open_ist as _mkt
                if _mkt():
                    r = live_signal_pass()
            except Exception:
                pass
            with _LOCK:
                _STATE["last_live"] = {"placed": len((r or {}).get("placed", [])),
                                       "notes": ((r or {}).get("notes", []) or [])[:3]}
            if (r or {}).get("placed"):
                try:
                    print(f"[live-signals] placed: {r['placed']}", flush=True)
                except Exception:
                    pass
        except Exception:
            pass

    def _loop():
        # NON-BLOCKING: turant pehla scan (pehle 60s sleep tha — Render free
        # tier par process recycle hone par worker kabhi start hi nahi hota
        # tha), aur koi exception loop ko kabhi break nahi karta.
        while True:
            try:
                _onescan()
            except Exception:
                pass
            try:
                # heartbeat reliable every loop, independent of engine-run
                _beat("live-worker")
                _persist_worker_state()
            except Exception:
                pass
            try:
                time.sleep(interval_s)
            except Exception:
                time.sleep(1)  # never exit the worker loop
    try:
        th = threading.Thread(target=_loop, name="live-signals", daemon=True)
        th.start()
        return True
    except Exception:
        return False
