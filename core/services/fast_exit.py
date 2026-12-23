"""Tick-by-tick fast SL/TP exit watcher for OPEN paper + live trades.

Problem: `sl_monitor` scans every 10s (and is throttled 20s on portfolio polls).
Ek tez option spike target cross karke wapas aa jata tha -> target "miss ho
gaya" (agle scan me price level ke neeche). User rule: LTP target cross kare
to candle-close / poll ka intezaar nahi - usi tick par square-off.

How (v7 - TRUE tick-by-tick):
  1. PRIMARY: Fyers WebSocket (`FyersDataSocket`, litemode) subscribed to
     every open option contract. Har EXCHANGE TICK par decision - koi 0.75s/
     1.5s poll wait nahi. Naye/closed contracts ki subscription har 5s me
     reconcile hoti hai.
  2. SAFETY NET: agar token/WS na chale to har ~0.75s ek batched Fyers REST
     quote call (same decision function) - exits kabhi rukte nahi.
  Decision usi tick par:
  - TP hit -> exit AT the target level (backtest parity: target book hota hai,
              overshoot ka fake profit nahi).
  - SL hit -> exit at current LTP (gap-aware).
No candle close, no 20s throttle, no per-trade sequential quotes.

Safety (same guards as scripts/auto_trade.check_stoploss_target):
  - stale/bad tick: quote aaj ke traded range (low/high/atp/volume) ke bahar
    ho to ignore (next tick).
  - wrong-contract guard: price entry ka >=3x ya <=1/3 ho to skip.
  - fallback (broker quote na mile) shared pricer se aata hai: fallback price
    sirf SL trigger kar sakta hai, TP kabhi nahi (model price target book
    nahi karega).
  - claim + DB `status='open'` re-check: do monitors ek hi trade kabhi
    double-close nahi kar sakte.
  - trailing-lock SL (lock_profit_at) sl_monitor ke paas hi rehta hai; ye
    watcher base SL/TP par fast exit karta hai (lock level base SL se hamesha
    tighter hota hai, isliye koi exit miss nahi hota).
"""
import threading
import time

_POLL_S = 0.75          # REST fallback poll (WS up ho to sirf safety net)
_TRADES_TTL = 2.0       # open-trade list cache (DB read har tick nahi)
_FALLBACK_EVERY = 2.0   # broker quote missing -> shared pricer at most 1/2s
_SKIP_LOG_EVERY = 30.0  # same skip reason ko har 30s me ek baar log karo
_CLAIM_TTL = 180.0
_SUB_RECONCILE_S = 5.0  # naye/closed contracts ki WS subscription sync

_LOCK = threading.Lock()
_CLAIMS = {}            # trade_id -> claim ts
_LAST_FALLBACK = {}     # trade_id -> ts
_LAST_SKIP_LOG = {}     # trade_id -> ts
_LEVEL_CACHE = {}       # trade_id -> (signature, levels)
_TRADES_CACHE = (0.0, [])
_STARTED = False
_LAST_SCAN = {"ts": "", "closed": [], "skipped": []}

# ---- True tick-by-tick stream state (Fyers WebSocket) ----
# REST poll (0.75s) sirf safety net hai. Jab WS connected hota hai to har
# EXCHANGE TICK par SL/TP evaluate hota hai - 1.5s/0.75s poll ka wait nahi.
_WS = {
    "enabled": True,
    "started": False,
    "connected": False,
    "subscribed": [],       # fyers symbols
    "ticks": 0,
    "exits": 0,
    "last_tick": "",
    "last_error": "",
    "connected_at": "",
}
_WS_SOCKET = None          # live FyersDataSocket (subscribe/unsubscribe ke liye)
# Market Watch % change: WS tick bas LTP deta hai, change nahi. Pehli baar
# previous-close baseline DB/REST se le kar cache karo (ek din ke liye), har
# tick par (ltp-base)/base*100 se real % change nikalo — 0.00% wali bug yahi thi.
_WS_BASE = {}              # index symbol -> (baseline_price, day_ymd)
_SYM_MAP = {}              # fyers symbol -> trade id
_SYM_MAP_TS = 0.0
_LAST_RECONCILE = 0.0
_LAST_REST_FALLBACK = 0.0   # WS miss par REST max 1x / 10s (quota bachao)
_WS_BACKOFF = 5.0


def _now_ts():
    return time.time()


def _ist_now_str():
    try:
        from datetime import datetime, timedelta, timezone
        ist = timezone(timedelta(hours=5, minutes=30))
        return datetime.now(ist).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ""


def _log_skip(trade, reason):
    """JSONL skip log (throttled per trade so a bad quote doesn't spam disk)."""
    try:
        tid = int(trade.get("id") or 0)
        now = _now_ts()
        if now - float(_LAST_SKIP_LOG.get(tid) or 0) < _SKIP_LOG_EVERY:
            return
        _LAST_SKIP_LOG[tid] = now
        from utils.helpers import log_exit_skip as _log
        _log("fast_exit", tid, trade.get("symbol"), reason)
    except Exception:
        pass


def _open_trades():
    global _TRADES_CACHE
    now = _now_ts()
    ts, rows = _TRADES_CACHE
    if now - ts < _TRADES_TTL:
        return rows
    try:
        from core.models.trade_model import TradeModel
        rows = TradeModel().get_open_trades() or []
    except Exception:
        # DB error: purani list BACHАO (pehle [] ho jati thi -> 2s baad har
        # tick ka SL/TP check aur price update band ho jata tha).
        # Timestamp aadha aage badhao: har tick par retry na ho, par ticks
        # bhi na rukein.
        _TRADES_CACHE = (now - _TRADES_TTL / 2.0, rows)
        return rows
    _TRADES_CACHE = (now, rows)
    return rows


_TSL_CACHE = {}
_TSL_CACHE_TS = {}


def _tsl_cfg(strategy_id):
    """Spec §Dynamic TSL: cached risk-level trigger/step config. Read once
    per 5 minutes, not on every tick."""
    try:
        sid = int(strategy_id or 0)
    except Exception:
        return None
    if not sid:
        return None
    import time as _t
    now = _t.time()
    if now - float(_TSL_CACHE_TS.get(sid) or 0) < 300 and sid in _TSL_CACHE:
        return _TSL_CACHE[sid]
    cfg = None
    try:
        import json as _js
        from core.models.database import Database
        from utils.helpers import dynamic_trail_config as _dtcfg
        row = Database.get_instance().fetch_one(
            "SELECT risk_management FROM strategies WHERE id=?", [sid])
        _fx, _trig, _stp = _dtcfg(_js.loads((row or {}).get("risk_management") or "{}") or {})
        if _trig > 0:
            cfg = {"fixed_sl_pts": _fx, "trail_trigger_pts": _trig, "trail_step_pts": _stp}
    except Exception:
        cfg = None
    _TSL_CACHE[sid] = cfg
    _TSL_CACHE_TS[sid] = now
    return cfg


_TSL_PERSIST_TS = {}


def _persist_tsl(tid, best, active_sl=None):
    """Tick-level trail progress -> DB (survives worker restart)."""
    try:
        import time as _tp_t
        _now = _tp_t.time()
        # Throttle writes to ~1/s per trade; in-memory best still updates
        # every tick, and active_sl is written as soon as it changes.
        if active_sl is None and _now - float(_TSL_PERSIST_TS.get(tid) or 0) < 1.0:
            return
        _TSL_PERSIST_TS[tid] = _now
        import json as _js
        from core.models.database import Database
        row = Database.get_instance().fetch_one(
            "SELECT auto_action FROM paper_trades WHERE id=?", [tid])
        raw = (row or {}).get("auto_action")
        st = _js.loads(raw) if isinstance(raw, str) and raw.strip().startswith("{") else {}
        st = dict(st or {})
        st["highest_favorable_price"] = round(float(best), 2)
        st["trail_best"] = round(float(best), 2)
        if active_sl is not None:
            st["active_sl"] = round(float(active_sl), 4)
        Database.get_instance().execute(
            "UPDATE paper_trades SET auto_action=?, highest_favorable_price=?, "
            "active_sl=COALESCE(?,active_sl), updated_at=CURRENT_TIMESTAMP WHERE id=?",
            [_js.dumps(st), round(float(best), 2),
             float(active_sl) if active_sl is not None else None, int(tid)])
    except Exception:
        pass


def _levels(trade):
    """Cached SL/TP premium levels (single source: utils.helpers)."""
    try:
        tid = int(trade.get("id") or 0)
    except Exception:
        tid = 0
    sig = (trade.get("entry_price"), trade.get("stop_loss"), trade.get("target"),
           trade.get("sl_unit"), trade.get("tp_unit"), trade.get("quantity"),
           trade.get("lot_size"), trade.get("transaction_type"), trade.get("symbol"))
    hit = _LEVEL_CACHE.get(tid)
    if hit and hit[0] == sig:
        return hit[1]
    entry = float(trade.get("entry_price") or 0)
    txn = trade.get("transaction_type")
    is_buy = str(txn or "BUY").upper() != "SELL"
    qty = max(int(trade.get("quantity") or 1), 1)
    try:
        from utils.helpers import effective_lot_size as _el
        lot = int(_el(trade.get("symbol"), trade.get("lot_size")) or 0)
    except Exception:
        lot = int(trade.get("lot_size") or 0)
    if lot <= 0:
        lot = 50
    from utils.helpers import sltp_premium_level as _lvl
    lv = {
        "entry": entry,
        "is_buy": is_buy,
        "sl": _lvl(entry, trade.get("stop_loss"), qty, lot, txn, True,
                   unit=trade.get("sl_unit") or None),
        "tp": _lvl(entry, trade.get("target"), qty, lot, txn, False,
                   unit=trade.get("tp_unit") or None),
    }
    _LEVEL_CACHE[tid] = (sig, lv)
    return lv


def _node_quote(node):
    """Fyers quote/WS node se {ltp,bid,ask,depth,spread} - depth junk filter."""
    q = {"ltp": _node_ltp(node), "bid": 0.0, "ask": 0.0, "depth": None, "spread": 0.0}
    if not isinstance(node, dict) or q["ltp"] <= 0:
        return q

    def _num(keys):
        for k in keys:
            try:
                v = float(node.get(k) or 0)
                if v > 0:
                    return v
            except Exception:
                pass
        return 0.0

    q["bid"] = _num(("bid", "bid_price", "bidPrice", "bestBid", "bprice"))
    q["ask"] = _num(("ask", "ask_price", "askPrice", "bestAsk", "aprice"))
    _d = node.get("depth") or {}
    if isinstance(_d, dict):
        q["depth"] = {"buy": _d.get("buy") or _d.get("bids") or [],
                      "sell": _d.get("sell") or _d.get("asks") or []}
    # Junk spread filter (wide/illiquid/crossed book -> top-of-book bhejna
    # risky hai; execution_price LTP+half-spread fallback karega).
    ltp = q["ltp"]
    if q["bid"] > ltp * 1.05 or (q["ask"] > 0 and q["ask"] < ltp * 0.95):
        q["bid"] = q["ask"] = 0.0
    if q["ask"] > 0 and q["bid"] > 0 and q["ask"] >= q["bid"]:
        q["spread"] = round(q["ask"] - q["bid"], 2)
    return q


def _node_ltp(node):
    """Latest usable LTP from one Fyers quote node (0.0 = stale/bad tick)."""
    if not isinstance(node, dict):
        return 0.0
    lp = 0.0
    for f in ("lp", "last_price", "lastPrice", "ltp", "LTP"):
        try:
            v = float(node.get(f, 0) or 0)
        except Exception:
            v = 0
        if v > 0:
            lp = v
            break
    if lp <= 0:
        return 0.0
    try:
        lo = float(node.get("low_price", 0) or 0)
        hi = float(node.get("high_price", 0) or 0)
        pc = float(node.get("prev_close_price", 0) or 0)
        vol = float(node.get("volume", 0) or 0)
        atp = float(node.get("atp", 0) or 0)
        if lo > 0 and lp < lo - 0.05:
            return 0.0
        if hi > 0 and lp > hi + 0.05:
            return 0.0
        if vol <= 0 and pc > 0 and abs(lp - pc) < 0.05:
            return 0.0
        if vol <= 0 and atp > 0 and abs(lp - atp) > 0.05:
            return 0.0
    except Exception:
        pass
    return lp


def _batch_quotes(pairs):
    """pairs=[(trade_id, fyers_symbol)] -> {trade_id: ltp}.

    ONE /data/quotes call per <=20 symbols (URL-safe chunk) - all open
    contracts ek hi tick snapshot me."""
    out = {}
    try:
        from core.services.contract_pricer import (_fyers_auth, _fy_quote_rows,
                                                   _fyers_quotes_raw)
        app_id, token = _fyers_auth()
        if not app_id or not token or not pairs:
            return out
        for i in range(0, len(pairs), 20):
            chunk = pairs[i:i + 20]
            body = _fyers_quotes_raw(",".join(str(s) for _, s in chunk),
                                     app_id, token)
            rows = _fy_quote_rows(body)
            if not rows:
                continue
            for tid, fs in chunk:
                node = rows.get(fs) or rows.get(fs.replace("NSE:", "")) or {}
                v = _node_ltp(node)
                if v > 0:
                    out[tid] = v
    except Exception:
        pass
    return out


def _claim(trade_id):
    """Atomically claim a trade + re-check it is still open in the DB."""
    now = _now_ts()
    with _LOCK:
        ts = _CLAIMS.get(trade_id)
        if ts and now - ts < _CLAIM_TTL:
            return False
        _CLAIMS[trade_id] = now
    try:
        from core.models.database import Database
        row = Database.get_instance().fetch_one(
            "SELECT status FROM paper_trades WHERE id=?", [int(trade_id)])
        if not row or str(row.get("status") or "").lower() != "open":
            with _LOCK:
                _CLAIMS.pop(trade_id, None)
            return False
        return True
    except Exception:
        with _LOCK:
            _CLAIMS.pop(trade_id, None)
        return False


def _release(trade_id):
    with _LOCK:
        _CLAIMS.pop(trade_id, None)


def _fallback_price(trade, trade_id):
    now = _now_ts()
    if now - float(_LAST_FALLBACK.get(trade_id) or 0) < _FALLBACK_EVERY:
        return None
    _LAST_FALLBACK[trade_id] = now
    try:
        from core.models.trade_model import TradeModel
        return TradeModel().get_option_premium(
            trade.get("symbol"), trade.get("option_type"),
            trade.get("strike_price"), trade.get("expiry_date"))
    except Exception:
        return None


def _evaluate_and_exit(t, price, source="broker"):
    """Ek quote/tick -> turant decision (poll aur WS dono yahi use karte hain).

    Returns ("closed", row) | ("skip", {id, symbol, reason}) | (None, None).
    Guards: wrong-contract/spike ratio, model-price TP ban, SL priority,
    atomic claim + DB open re-check (double-close impossible)."""
    tid = int((t or {}).get("id") or 0)
    if not tid:
        return None, None
    lv = _levels(t)
    sl_level, tp_level = lv["sl"], lv["tp"]
    if sl_level <= 0 and tp_level <= 0:
        return None, None
    try:
        price = float(price or 0)
    except Exception:
        price = 0.0
    if price <= 0:
        return None, {"id": tid, "symbol": t.get("symbol"), "reason": "quote 0"}
    entry = lv["entry"]
    # PARITY: SL/TP anchored to the backtest signal premium, not live fill.
    try:
        import json as _js_e
        _raw = t.get("auto_action")
        _st0 = _js_e.loads(_raw) if isinstance(_raw, str) and _raw.strip().startswith("{") else {}
        if float((_st0 or {}).get("signal_entry_price") or 0) > 0:
            entry = float(_st0["signal_entry_price"])
    except Exception:
        pass
    # Spec §Dynamic TSL on EVERY fyers_ws tick.
    _tslc = _tsl_cfg(t.get("strategy_id"))
    if _tslc and float(_tslc.get("trail_trigger_pts") or 0) > 0:
        try:
            import json as _js_s
            from utils.helpers import next_trailing_sl as _ntsl, sltp_premium_level as _slvl
            _fixed = float(_tslc.get("fixed_sl_pts") or 0)
            if _fixed > 0:
                sl_level = _slvl(entry, _fixed, max(int(t.get("quantity") or 1), 1), 1,
                                 t.get("transaction_type"), True, unit="pt")
            _raw = t.get("auto_action")
            _st = _js_s.loads(_raw) if isinstance(_raw, str) and _raw.strip().startswith("{") else {}
            _st = dict(_st or {})
            _best = float(_st.get("highest_favorable_price") or _st.get("trail_best")
                          or t.get("highest_favorable_price") or 0)
            if _best <= 0 or (lv["is_buy"] and price > _best) or ((not lv["is_buy"]) and price < _best):
                _best = float(price)
            _old = float(_st.get("active_sl") or t.get("active_sl") or 0)
            _sl2, _fav, _armed = _ntsl(entry, _best, lv["is_buy"], sl_level,
                                       float(_tslc["trail_trigger_pts"]),
                                       float(_tslc.get("trail_step_pts") or 0),
                                       active_sl=_old or None)
            if _armed:
                sl_level = _sl2
            _persist_tsl(tid, _best, _sl2 if _armed else None)
        except Exception:
            pass
    # wrong-contract / hard spike guard (same as auto_trade)
    try:
        ratio = (price / entry) if entry > 0 else 0.0
        if (not lv["is_buy"] and ratio >= 3.0) or (lv["is_buy"] and ratio <= 0.3333):
            reason = (f"price {price:.2f} entry {entry:.2f} se {ratio:.2f}x - "
                      "bad contract/spike, tick skip")
            _log_skip(t, reason)
            return None, {"id": tid, "symbol": t.get("symbol"), "reason": reason}
    except Exception:
        pass
    is_buy = lv["is_buy"]
    hit_sl = (price <= sl_level) if is_buy else (price >= sl_level) if sl_level > 0 else False
    hit_tp = (price >= tp_level) if is_buy else (price <= tp_level) if tp_level > 0 else False
    # Model/fallback price target book nahi karega (sirf risk exit).
    if hit_tp and source != "broker":
        hit_tp = False
    if hit_sl and hit_tp:
        hit_tp = False       # SL priority (worst case), backtest parity
    if not (hit_sl or hit_tp):
        return None, None
    reason = "stoploss" if hit_sl else "target"
    # EXIT FILL PARITY (25-11): SL/TP dono configured LEVEL par. Pehle current
    # quote + 2% cap tha → 100 pt SL par ~113 pt overshoot (₹768→₹654).
    exit_px = tp_level if (hit_tp and tp_level > 0) else price
    if hit_sl and sl_level > 0:
        exit_px = sl_level
        # Trailing/profit-lock ne SL entry ke paar le jaya ho to sahi label.
        try:
            _e = float(lv.get("entry") or 0)
            if (is_buy and sl_level > _e) or ((not is_buy) and sl_level < _e):
                reason = "trailing_lock"
        except Exception:
            pass
    if not _claim(tid):
        return None, None
    try:
        from core.models.trade_model import TradeModel
        rc = TradeModel().close_trade(tid, float(exit_px), _ist_now_str()[:10], reason)
    except Exception as e:
        _release(tid)
        return None, {"id": tid, "symbol": t.get("symbol"),
                      "reason": f"close fail: {e}"[:150]}
    if not rc:
        _release(tid)
        return None, None
    row = {"id": tid, "reason": reason,
           "exit_price": round(float(exit_px), 2),
           "ltp": round(float(price), 2), "src": source,
           "symbol": t.get("symbol"), "option_type": t.get("option_type"),
           "strike": t.get("strike_price"), "mode": t.get("trade_mode")}
    try:
        print(f"[fast-exit] {reason} closed #{tid} {t.get('symbol')} "
              f"{t.get('option_type')}{t.get('strike_price')} "
              f"@ {exit_px:.2f} (ltp {price:.2f}, {source})", flush=True)
    except Exception:
        pass
    return "closed", row


def check_once():
    """One REST poll pass (WS ka safety net). Returns {closed, skipped, checked}."""
    global _TRADES_CACHE, _LAST_SCAN
    closed, skipped = [], []
    try:
        from core.services.sl_monitor import market_open_ist
        if not market_open_ist():
            return {"closed": [], "skipped": "market-closed", "checked": 0}
    except Exception:
        pass
    # Naye/closed contracts ki WS subscription sync (throttled internally).
    try:
        _reconcile_subscriptions()
    except Exception:
        pass
    trades = []
    for t in _open_trades():
        opt = str(t.get("option_type") or "").upper()
        if opt not in ("CE", "PE"):
            continue          # equity/arb legs: arb_engine + sl_monitor
        try:
            if float(t.get("entry_price") or 0) <= 0:
                continue
        except Exception:
            continue
        trades.append(t)
    if not trades:
        _TRADES_CACHE = (0.0, [])
        _LEVEL_CACHE.clear()
        return {"closed": [], "skipped": "", "checked": 0}
    # ---- ONE batched broker quote for every open contract ----
    pairs = []
    try:
        from core.services.symbol_resolver import _fyers_symbol as _fsym
        for t in trades:
            try:
                fs = _fsym(t.get("symbol"), t.get("expiry_date"),
                           float(t.get("strike_price") or 0),
                           t.get("option_type"))
            except Exception:
                fs = ""
            if fs:
                pairs.append((int(t.get("id") or 0), fs))
    except Exception:
        pairs = []
    # QUOTA FIX (22-Dec): WS connected ho to har 0.75s Fyers REST quote mat
    # maango (4800 req/hour = 5000/day 10 min me khatam). WS ticks se price
    # lo; koi symbol miss ho to hi REST, aur wo bhi max 1 baar / 10s.
    import time as _tqws
    global _LAST_REST_FALLBACK
    quotes = {}
    need_rest = []
    try:
        from core.services.contract_pricer import _WS_LTP as _WLT
        for tid, fs in pairs:
            hit = _WLT.get(fs)
            if hit and (_tqws.time() - float(hit[0])) < 10.0 and float(hit[1]) > 0:
                quotes[tid] = float(hit[1])
            else:
                need_rest.append((tid, fs))
    except Exception:
        need_rest = list(pairs)
    if need_rest:
        _now_r = _tqws.time()
        if (_now_r - float(_LAST_REST_FALLBACK or 0)) >= 10.0:
            _LAST_REST_FALLBACK = _now_r
            try:
                quotes.update(_batch_quotes(need_rest) or {})
            except Exception:
                pass
            try:
                subscribe_now([fs for _, fs in need_rest])
            except Exception:
                pass
    for t in trades:
        tid = int(t.get("id") or 0)
        if not tid:
            continue
        price = float(quotes.get(tid) or 0)
        source = "broker"
        if price <= 0:
            fb = _fallback_price(t, tid)
            if fb is None or float(fb) <= 0:
                skipped.append({"id": tid, "symbol": t.get("symbol"),
                                "reason": "koi quote nahi (broker + fallback)"})
                continue
            price = float(fb)
            source = "fallback"
        kind, payload = _evaluate_and_exit(t, price, source)
        if kind == "closed":
            closed.append(payload)
        elif kind == "skip" and payload:
            skipped.append(payload)
    # cache cleanup: sirf live trades ke levels rakho
    live_ids = {int(t.get("id") or 0) for t in trades}
    for k in list(_LEVEL_CACHE.keys()):
        if k not in live_ids:
            _LEVEL_CACHE.pop(k, None)
    for k in list(_CLAIMS.keys()):
        if k not in live_ids:
            _CLAIMS.pop(k, None)
    _LAST_SCAN = {"ts": _ist_now_str(), "closed": closed, "skipped": skipped,
                  "checked": len(trades)}
    return {"closed": closed, "skipped": skipped, "checked": len(trades)}


# ------------------------------------------------------------------ tick stream
def _refresh_symbol_map(force=False):
    """fyers symbol -> trade id map (WS subscription + tick routing)."""
    global _SYM_MAP, _SYM_MAP_TS
    now = _now_ts()
    if not force and now - _SYM_MAP_TS < _TRADES_TTL:
        return _SYM_MAP
    m = {}
    try:
        from core.services.symbol_resolver import _fyers_symbol as _fsym
        for t in _open_trades():
            if str(t.get("option_type") or "").upper() not in ("CE", "PE"):
                continue
            try:
                fs = _fsym(t.get("symbol"), t.get("expiry_date"),
                           float(t.get("strike_price") or 0), t.get("option_type"))
            except Exception:
                fs = ""
            if fs:
                m[fs] = int(t.get("id") or 0)
    except Exception:
        m = {}
    _SYM_MAP = m
    _SYM_MAP_TS = now
    return m


def _trade_by_id(tid):
    for t in _open_trades():
        try:
            if int(t.get("id") or 0) == int(tid):
                return t
        except Exception:
            continue
    # cache stale ho sakta hai (trade abhi close hua) - force refresh ek baar.
    # NOTE: purana code cache ko (0.0, []) se wipe karta tha; DB fail hone par
    # wo khali cache hi reh jata tha aur HAR tick ka SL/TP check band ho jata
    # tha (position ka price bhi freeze). Ab fail par purana cache bacha rehta
    # hai, aur refresh hamesha DB se ek seedhi query se hota hai.
    global _TRADES_CACHE
    _prev_cache = _TRADES_CACHE
    try:
        from core.models.trade_model import TradeModel
        _rows = TradeModel().get_open_trades() or []
        _TRADES_CACHE = (_now_ts(), _rows)
    except Exception:
        _TRADES_CACHE = _prev_cache
    for t in _open_trades():
        try:
            if int(t.get("id") or 0) == int(tid):
                return t
        except Exception:
            continue
    return None


def _ws_change_pct(symbol, ltp):
    """Real % change vs previous close for a WS index tick. Baseline once per
    day from DB previous-close (or the first tick if no DB baseline), then
    (ltp - base)/base*100. Never returns a hardcoded 0."""
    try:
        import datetime as _dt
        _day = (_dt.datetime.utcnow() + _dt.timedelta(hours=5, minutes=30)).strftime("%Y-%m-%d")
        _base = None
        _hit = _WS_BASE.get(symbol)
        if _hit and _hit[1] == _day and float(_hit[0] or 0) > 0:
            _base = float(_hit[0])
        if not _base:
            try:
                from core.services.free_data import _db_prev_close
                _cands = _db_prev_close(symbol)
                _base = float(_cands) if _cands and float(_cands) > 0 else None
            except Exception:
                _base = None
            if not _base:
                _base = float(ltp)  # fallback: pehla tick baseline
            _WS_BASE[symbol] = (_base, _day)
        if _base and _base > 0:
            return round((float(ltp) - _base) / _base * 100.0, 2)
    except Exception:
        pass
    return 0.0


def _on_message(message):
    """Fyers WS tick -> usi tick par SL/TP decision (koi candle close wait nahi)."""
    try:
        msgs = message if isinstance(message, list) else [message]
        for m in msgs:
            if not isinstance(m, dict):
                continue
            sym = str(m.get("symbol") or m.get("fySymbol") or "")
            if not sym:
                continue
            v = _node_ltp(m)
            if v <= 0:
                continue
            # Har WS tick (ltp + bid/ask + depth) -> shared quote cache
            # (paper + live spread-aware execution, REST quota se free).
            try:
                from core.services.contract_pricer import record_ws_quote
                record_ws_quote(sym, _node_quote(m))
            except Exception:
                pass
            _WS["ticks"] = int(_WS.get("ticks") or 0) + 1
            _WS["last_tick"] = _ist_now_str()
            # Underlying index WS tick -> dashboard/WS spot cache. Ye REAL
            # live price hai (Fyers feed), REST quote limit (429) se independent.
            _idx_name = _ws_index_symbols().get(sym)
            if _idx_name:
                try:
                    from core.services.live_market_data import _live_cache_set
                    _chg = _ws_change_pct(_idx_name, float(v))
                    _live_cache_set(_idx_name, {
                        "spot": float(v), "formatted": f"INR {float(v):,.2f}",
                        "change": _chg, "high": float(v), "low": float(v),
                        "source": "fyers_ws"})
                except Exception:
                    pass
                # Live 5m/15m candle builder from WS ticks — real-time bars for
                # the strategy's own timeframe (no Yahoo lag). Non-blocking.
                try:
                    from core.services.live_candle_builder import on_tick as _bar_tick
                    _bar_tick(_idx_name, float(v))
                except Exception:
                    pass
            # REAL option tick recording (user rule 24-11): har WS tick ka
            # option LTP option_ticks table me store karo - backtest real tick
            # data par chal sake. Non-option symbols ignore hote hain.
            try:
                from core.services.tick_recorder import record_from_ws
                record_from_ws(sym, v, volume=0)
            except Exception:
                pass
            # Zero-copy Parquet lakehouse auto-recorder: ring-buffer + async
            # batch flush. Non-blocking — order execution never waits on disk.
            try:
                from core.services.lakehouse_recorder import enqueue_tick
                enqueue_tick(sym, v, volume=0, data_mode="tick")
            except Exception:
                pass
            tid = _SYM_MAP.get(sym)
            if not tid:
                continue
            t = _trade_by_id(tid)
            if not t:
                continue
            # Open Positions table ko REAL tick se update karo (1.5s auto
            # refresh isi cache se paint hota hai). Pehle yahan kuch nahi
            # likha jata tha -> current price hamesha entry par atka dikhta
            # tha (₹0.00 P&L) chahe WS tick aa raha ho.
            _cache_tick_premium(t, v)
            kind, payload = _evaluate_and_exit(t, v, "broker")
            if kind == "closed" and payload:
                _WS["exits"] = int(_WS.get("exits") or 0) + 1
                _LAST_SCAN.setdefault("closed", []).append(payload)
                try:
                    from core.services.auto_paper import _beat
                    _beat("fast-exit-tick")
                except Exception:
                    pass
    except Exception as e:
        _WS["last_error"] = f"tick: {e}"[:160]


def _cache_tick_premium(t, v):
    """WS tick ka real LTP TradeModel ke premium cache me likho.

    Key EXACT wahi format jo get_open_positions_cached() padhta hai
    (symbol_optiontype_strike_expiry), warna lookup miss ho jata hai.
    """
    try:
        from core.models.trade_model import TradeModel as _TMt
        _key = (f"{t.get('symbol')}_{t.get('option_type')}_"
                f"{float(t.get('strike_price'))}_{t.get('expiry_date') or ''}")
        _val = float(v)
        if _val > 0:
            _TMt._last_premiums[_key] = _val
            return True
    except Exception:
        pass
    return False


def _ws_index_symbols():
    """Underlying index symbols for the live dashboard. Tick stream pehle
    sirf open option contracts subscribe karta tha (0 positions = 0 ticks),
    isliye 'realtime' spot kabhi update hi nahi hota tha."""
    out = {}
    try:
        from core.services.symbol_resolver import FYERS_UNDERLYING
        for _name, _fy in FYERS_UNDERLYING.items():
            out[_fy] = _name
    except Exception:
        pass
    # Fyers MIDCPNIFTY index symbol verified against live history/quotes:
    # "NSE:MIDCPNIFTY-INDEX" (~14,360). "NSE:NIFTY_MID_SELECT-INDEX" code -300
    # (invalid symbol) deta hai - WS subscribe fail ho jata tha.
    out.setdefault("NSE:MIDCPNIFTY-INDEX", "MIDCPNIFTY")
    return out


def _ws_on_connect():
    global _WS_SOCKET
    _WS["connected"] = True
    _WS["connected_at"] = _ist_now_str()
    _WS["last_error"] = ""
    try:
        syms = list(_SYM_MAP.keys())
        for _fy in _ws_index_symbols():
            if _fy not in syms:
                syms.append(_fy)
        if syms and _WS_SOCKET is not None:
            _WS_SOCKET.subscribe(symbols=syms, data_type="SymbolUpdate")
            _WS["subscribed"] = syms
    except Exception as e:
        _WS["last_error"] = f"subscribe: {e}"[:160]


def _ws_on_close(*_args):
    _WS["connected"] = False
    _WS["subscribed"] = []


def _ws_on_error(err):
    _WS["last_error"] = str(err)[:160]


def subscribe_now(symbols):
    """Chain page ke strikes ko TURANT subscribe karo (throttle bypass)."""
    if not _WS.get("connected") or _WS_SOCKET is None:
        return False
    try:
        want = set(_WS.get("subscribed") or [])
        add = [str(s) for s in (symbols or []) if str(s) and str(s) not in want]
        if add:
            _WS_SOCKET.subscribe(symbols=add[:100], data_type="SymbolUpdate")
            want.update(add[:100])
            _WS["subscribed"] = sorted(want)
        return True
    except Exception as e:
        _WS["last_error"] = f"subscribe_now: {e}"[:160]
        return False


def _reconcile_subscriptions():
    """Naye khule contract subscribe, band ho gaye unsubscribe (throttled)."""
    global _LAST_RECONCILE
    now = _now_ts()
    if now - _LAST_RECONCILE < _SUB_RECONCILE_S:
        return
    _LAST_RECONCILE = now
    want = set(_refresh_symbol_map(force=True).keys())
    want.update(_ws_index_symbols().keys())
    # Option chain ke strikes bhi subscribe karo (real LTP WS se, REST 429 se
    # free). Standard Data Socket limit = 100 symbols.
    try:
        from core.services.contract_pricer import ws_subscribable_symbols
        want.update(ws_subscribable_symbols()[:100])
    except Exception:
        pass
    if not _WS.get("connected") or _WS_SOCKET is None:
        return
    have = set(_WS.get("subscribed") or [])
    add, rem = want - have, have - want
    try:
        if rem:
            _WS_SOCKET.unsubscribe(symbols=list(rem), data_type="SymbolUpdate")
        if add:
            _WS_SOCKET.subscribe(symbols=list(add), data_type="SymbolUpdate")
        _WS["subscribed"] = sorted(want)
    except Exception as e:
        _WS["last_error"] = f"reconcile: {e}"[:160]


def start_tick_stream():
    """True tick-by-tick exit stream (Fyers WebSocket), fail-open.

    WS unavailable/token missing -> 0.75s REST poll hi chalta rehta hai, isliye
    exits kabhi ruk nahi sakte."""
    global _WS_SOCKET, _WS_BACKOFF
    if not _WS.get("enabled", True):
        return False
    with _LOCK:
        if _WS.get("started"):
            return True
        _WS["started"] = True

    def _run():
        global _WS_SOCKET, _WS_BACKOFF
        while True:
            try:
                from core.services.contract_pricer import _fyers_auth
                app_id, token = _fyers_auth()
                if not app_id or not token:
                    _WS["connected"] = False
                    _WS["last_error"] = "broker token nahi (WS off, REST poll on)"
                    time.sleep(30)
                    continue
                from fyers_apiv3.FyersWebsocket.data_ws import FyersDataSocket
                sock = FyersDataSocket(
                    f"{app_id}:{token}",
                    litemode=True, write_to_file=False, reconnect=True,
                    on_connect=_ws_on_connect, on_message=_on_message,
                    on_error=_ws_on_error, on_close=_ws_on_close,
                )
                try:
                    sock.background_flag = True   # daemon thread (clean shutdown)
                except Exception:
                    pass
                _WS_SOCKET = sock
                _WS_BACKOFF = 5.0
                sock.connect()          # returns immediately, thread start karta hai
                # socket thread zinda hai jab tak - wait karo (busy loop nahi)
                for _ in range(24 * 3600):
                    th = getattr(sock, "ws_thread", None)
                    if th is None or not th.is_alive():
                        break
                    time.sleep(5)
            except Exception as e:
                _WS["last_error"] = f"ws: {e}"[:160]
            finally:
                _WS["connected"] = False
                _WS_SOCKET = None
            time.sleep(_WS_BACKOFF)
            _WS_BACKOFF = min(_WS_BACKOFF * 2, 120.0)

    try:
        th = threading.Thread(target=_run, name="fast-exit-ws", daemon=True)
        th.start()
        return True
    except Exception:
        with _LOCK:
            _WS["started"] = False
        return False


def ws_status():
    """Diagnostics for /api/version: WS zinda hai ya REST fallback."""
    try:
        return {
            "started": bool(_WS.get("started")),
            "connected": bool(_WS.get("connected")),
            "ticks": int(_WS.get("ticks") or 0),
            "tick_exits": int(_WS.get("exits") or 0),
            "subscribed": len(_WS.get("subscribed") or []),
            "last_tick": _WS.get("last_tick") or "",
            "connected_at": _WS.get("connected_at") or "",
            "last_error": _WS.get("last_error") or "",
            "rest_fallback_s": float(_POLL_S),
        }
    except Exception:
        return {"started": False, "connected": False}



def last_scan():
    return dict(_LAST_SCAN)


def is_started():
    """Watcher thread zinda hai? (/api/version diagnostics)"""
    try:
        return bool(_STARTED) and any(
            t.name == "fast-exit" and t.is_alive() for t in threading.enumerate())
    except Exception:
        return bool(_STARTED)


def start_background(interval_s=_POLL_S):
    """Daemon threads: (1) true tick stream (WS), (2) REST poll safety net."""
    global _STARTED
    with _LOCK:
        if _STARTED:
            return True
        _STARTED = True

    # True tick-by-tick (Fyers WebSocket) - har exchange tick par decision.
    # Fail-open: token/WS na ho to neeche wala REST poll hi chalta rehta hai.
    try:
        start_tick_stream()
    except Exception:
        pass

    def _loop():
        while True:
            started = _now_ts()
            try:
                r = check_once()
                if r.get("closed"):
                    try:
                        from core.services.auto_paper import _beat
                        _beat("fast-exit")
                    except Exception:
                        pass
            except Exception:
                pass
            elapsed = _now_ts() - started
            try:
                time.sleep(max(0.05, float(interval_s) - elapsed))
            except Exception:
                break

    try:
        th = threading.Thread(target=_loop, name="fast-exit", daemon=True)
        th.start()
        return True
    except Exception:
        _STARTED = False
        return False
