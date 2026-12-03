import os
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

os.environ.setdefault("DB_PATH", os.path.join(os.path.dirname(__file__), "..", "data", "ratrade.db"))

from core.models.database import Database
from core.models.trade_model import TradeModel

LOG_DIR = os.path.join(os.path.dirname(__file__), "..", "data", "logs")
os.makedirs(LOG_DIR, exist_ok=True)


# Last scan ka poora hisaab (API/monitor me dikhane ke liye): closed +
# skipped-with-reason. "SL kyu nahi kata" ka jawab yahi + JSONL log me.
LAST_SCAN = {"ts": "", "closed": [], "skipped": []}


# Trailing-lock config per strategy (advanced_options.lock_profit_at /
# lock_profit) + short TTL cache - DB read har 10s scan me nahi.
_TRAIL_CFG = {}
_TRAIL_CFG_TS = {}


def _strategy_trail_cfg(strategy_id):
    """Trailing config: legacy lock_* (advanced_options) + spec §Dynamic TSL
    fields (risk_management.fixed_sl_pts / trail_trigger_pts / trail_step_pts).
    5-min cache keeps the 10s monitor from hammering the DB."""
    try:
        sid = int(strategy_id or 0)
    except Exception:
        return None
    if not sid:
        return None
    import time as _t
    now = _t.time()
    if now - float(_TRAIL_CFG_TS.get(sid) or 0) < 300:
        return _TRAIL_CFG.get(sid)
    cfg = None
    try:
        import json as _js
        from core.models.database import Database
        from utils.helpers import dynamic_trail_config as _dtcfg
        row = Database.get_instance().fetch_one(
            "SELECT advanced_options, risk_management FROM strategies WHERE id=?", [sid])
        adv = _js.loads((row or {}).get("advanced_options") or "{}") or {}
        risk = _js.loads((row or {}).get("risk_management") or "{}") or {}
        if isinstance(adv, dict):
            _la = float(adv.get("lock_profit_at") or 0)
            _lp = float(adv.get("lock_profit") or 0)
            if _la > 0:
                # PARITY: backtest `lock_profit_unit` (pt/pct) paper me bhi
                # wahi - pehle hamesha 'pct' default tha, SELL ka 5-pt lock
                # 5% ban jata tha aur SL galti se entry-5 par aa jata tha.
                cfg = {"lock_at": _la, "lock_amt": _lp,
                       "unit": str(adv.get("lock_profit_unit") or "pct").lower(),
                       "mode": str(adv.get("trailing") or "")}
        _fx, _trig, _stp = _dtcfg(risk)
        if _trig > 0:
            cfg = cfg or {}
            cfg.update({"fixed_sl_pts": _fx, "trail_trigger_pts": _trig,
                        "trail_step_pts": _stp})
    except Exception:
        cfg = None
    _TRAIL_CFG[sid] = cfg
    _TRAIL_CFG_TS[sid] = now
    return cfg


def _persist_tsl_state(trade_id, best, active_sl=None):
    """Persist trail progress so worker restart never resets the stop."""
    try:
        import json as _js
        _aa = {}
        try:
            _row = Database.get_instance().fetch_one(
                "SELECT auto_action FROM paper_trades WHERE id=?", [trade_id])
            _raw = (_row or {}).get("auto_action")
            if isinstance(_raw, str) and _raw.strip().startswith("{"):
                _aa = _js.loads(_raw) or {}
        except Exception:
            pass
        _aa["highest_favorable_price"] = round(float(best), 2)
        _aa["trail_best"] = round(float(best), 2)
        if active_sl is not None:
            _aa["active_sl"] = round(float(active_sl), 4)
        Database.get_instance().execute(
            "UPDATE paper_trades SET auto_action=?, highest_favorable_price=?, "
            "active_sl=COALESCE(?,active_sl), updated_at=CURRENT_TIMESTAMP WHERE id=?",
            [_js.dumps(_aa), round(float(best), 2),
             float(active_sl) if active_sl is not None else None, int(trade_id)])
    except Exception:
        pass


_EXIT_CFG = {}
_EXIT_CFG_TS = {}


def _strategy_exit_cfg(strategy_id):
    """Strategy ke exit-parity params (tp_fill_mode, slippage_pct) - 5-min
    cache. Backtest engine inhi advanced_options se ye values padhta hai."""
    try:
        sid = int(strategy_id or 0)
    except Exception:
        return {}
    if not sid:
        return {}
    import time as _t
    now = _t.time()
    if now - float(_EXIT_CFG_TS.get(sid) or 0) < 300 and sid in _EXIT_CFG:
        return _EXIT_CFG[sid]
    cfg = {}
    try:
        from core.models.database import Database as _DB
        row = _DB.get_instance().fetch_one(
            "SELECT advanced_options FROM strategies WHERE id=?", [sid])
        adv = json.loads((row or {}).get("advanced_options") or "{}") or {}
        if isinstance(adv, dict):
            cfg = {"tp_fill_mode": str(adv.get("tp_fill_mode") or "close"),
                   "slippage_pct": adv.get("slippage_pct", adv.get("slippage"))}
    except Exception:
        cfg = {}
    _EXIT_CFG[sid] = cfg
    _EXIT_CFG_TS[sid] = now
    return cfg


def check_stoploss_target(confirm_secs=2):
    """Intra-candle SL/TP check - same levels as backtest (shared helper
    utils.helpers.sltp_premium_level - BacktestEngine._check_sl_tp parity).
    For live, current LTP is treated as both High/Low - hit if level breached.
    confirm_secs: breach par itne second baad dobara quote karke pakka karo
      (single bad-tick/spread spike par kaatna band - wahi backtest-vs-paper
      gap tha: backtest smooth bar me tikta, paper ek tick par kat-ta).
      0 = purana turant-close behavior. TP single touch par (favourable).
    Returns {closed, skipped}: har skip ka reason likha jata hai (JSONL log
    data/logs/exit_skips_*.jsonl + LAST_SCAN) - silent `continue` khatm."""
    global LAST_SCAN
    trade_model = TradeModel()
    open_trades = trade_model.get_open_trades()
    closed, skipped = [], []
    # PARITY: multi-leg paper entries share `auto_action.spread_group`. When
    # one leg of a spread hits SL/TP, close ALL its legs together — the
    # backtest exits every leg of a defined-risk spread at one timestamp.
    _groups = {}
    _closed_ids = set()
    for _tr in open_trades:
        try:
            _aa = _tr.get("auto_action")
            _dd = json.loads(_aa) if isinstance(_aa, str) and _aa.strip().startswith("{") else {}
            _g = str((_dd or {}).get("spread_group") or "") if isinstance(_dd, dict) else ""
            if _g:
                _groups.setdefault(_g, []).append(_tr)
        except Exception:
            pass

    def _skip(trade, reason):
        try:
            skipped.append({"id": trade.get("id"), "symbol": trade.get("symbol", ""),
                            "reason": str(reason)[:150]})
            from utils.helpers import log_exit_skip as _log
            _log("sltp_monitor", trade.get("id"), trade.get("symbol"), reason)
        except Exception:
            pass

    for trade in open_trades:
        if int(trade.get("id") or 0) in _closed_ids:
            continue
        sl = float(trade.get("stop_loss", 0) or 0)
        tp = float(trade.get("target", 0) or 0)
        if sl <= 0 and tp <= 0:
            _skip(trade, "SL aur Target dono 0 - is trade par monitor disabled hai")
            continue
        current = trade_model.get_option_premium(
            trade["symbol"], trade["option_type"],
            trade["strike_price"], trade["expiry_date"]
        )
        if current is None:
            _skip(trade, "live premium nahi mila (market band/expiry/quote fail) - SL/TP check skip")
            continue
        # PARITY FIX (25-11): SL/TP levels backtest ke signal_entry_price se
        # calculate karo (auto_action JSON me store hota hai), live entry_price
        # se nahi. Live LTP aur backtest model premium alag hote hain, isliye
        # live entry se SL/TP level alag ban jati thi aur trades galat SL par
        # kat-te the.
        _sig_entry_price = None
        try:
            _aa_raw = trade.get("auto_action")
            _aa_d = json.loads(_aa_raw) if isinstance(_aa_raw, str) and _aa_raw.strip().startswith("{") else {}
            if isinstance(_aa_d, dict) and _aa_d.get("signal_entry_price"):
                _sig_entry_price = float(_aa_d.get("signal_entry_price"))
        except Exception:
            pass
        entry = float(_sig_entry_price) if _sig_entry_price else float(trade["entry_price"])
        is_buy = trade["transaction_type"] == "BUY"
        # BAD-CONTRACT / SPIKE GUARD (bug 27-10-2026): BANKNIFTY 54500 CE
        # (expiry Aaj) ka price galti se NEXT-month contract ka (Rs 904 vs
        # entry Rs 43) lag gaya -> SL ne 904 par kaat diya (fake -25,894).
        # Ab agar price entry se 3x se zyada (SELL) / 1/3 se kam (BUY) ho to
        # is scan me exit SKIP - agle scan par asli price par SL/TP check
        # hoga; SL/TP hi exit hai (user rule 2026-11-15 - time square-off removed).
        try:
            _ratio = (float(current) / entry) if entry > 0 else 0.0
            if (not is_buy and _ratio >= 3.0) or (is_buy and _ratio <= 0.3333):
                _skip(trade, f"price {float(current):.2f} entry {entry:.2f} se "
                             f"{_ratio:.2f}x - bad contract/spike, exit skip (agle scan par check)")
                continue
            # SOFT spike band: 10s scan me 40% tak ka jump = stale/wrong
            # quote nahi hota (11-11 bug: entry 175 par quote 249 aa raha tha
            # -> fake +42% target). Ek scan skip karo, agla scan confirm kare.
            if _ratio > 1.6 or _ratio < 0.6:
                _skip(trade, f"price {float(current):.2f} entry {entry:.2f} se "
                             f"{_ratio:.2f}x - soft spike (stale quote?), exit skip (agle scan par check)")
                continue
        except Exception:
            pass
        # Shared levels (utils.helpers.sltp_premium_level): backtest se identical.
        # Old inline copy yahan duplicate thi (drift ka khatra) - ab single source.
        from utils.helpers import sltp_premium_level as _lvl
        _trail_cfg = _strategy_trail_cfg(trade.get("strategy_id"))
        _dyn_trail = bool(_trail_cfg and float(_trail_cfg.get("trail_trigger_pts") or 0) > 0)
        _qty = int(trade.get("quantity", 1) or 1)
        _sl_u = trade.get("sl_unit") or None
        _tp_u = trade.get("tp_unit") or None
        if _dyn_trail and float((_trail_cfg or {}).get("fixed_sl_pts") or 0) > 0:
            # Spec §Dynamic TSL: initial SL from explicit fixed point distance.
            sl = float(_trail_cfg["fixed_sl_pts"])
            _sl_u = "pt"
        # Lot fallback: stored 0/NULL par effective_lot_size (sibling paths
        # trade_model 208-211 jaisa). Seedha 0 jaane par units=1 hokar SL
        # level 0.05/1600 ban jata tha = SL kabhi nahi kat-ta tha.
        try:
            from utils.helpers import effective_lot_size as _el
            _lot = int(_el(trade.get("symbol"), trade.get("lot_size")) or 0)
        except Exception:
            _lot = int(trade.get("lot_size", 0) or 0)
        if _lot <= 0:
            _lot = 50
        sl_level = _lvl(entry, sl, _qty, _lot, trade["transaction_type"], True, unit=_sl_u)
        tp_level = _lvl(entry, tp, _qty, _lot, trade["transaction_type"], False, unit=_tp_u)
        # ---- TRAILING LOCK (user rule): profit >= lock_profit_at% par SL
        # cost-price (breakeven) par chala jata hai; lock_profit% diya ho to
        # us profit ko LOCK kar deta hai (SL entry+lock%). Backtest engine
        # (BacktestEngine._check_sl_tp) ke EXACT same rule.
        _trail_cfg = _strategy_trail_cfg(trade.get("strategy_id"))
        _trail_armed = False
        _best_px = 0.0
        if _trail_cfg and entry > 0:
            try:
                import json as _js
                _aa = trade.get("auto_action")
                _aa_d = _js.loads(_aa) if isinstance(_aa, str) and _aa.strip().startswith("{") else {}
                _best_px = float((_aa_d or {}).get("trail_best") or 0) or 0.0
                if _best_px <= 0 or (is_buy and current > _best_px) or ((not is_buy) and current < _best_px):
                    _best_px = float(current)
                    # best price persist (deploy/restart par bhi yaad rahe)
                    try:
                        from core.models.database import Database as _DBT
                        _aa_d = dict(_aa_d or {})
                        _aa_d["trail_best"] = round(_best_px, 2)
                        _DBT.get_instance().execute(
                            "UPDATE paper_trades SET auto_action=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                            [_js.dumps(_aa_d), int(trade.get("id") or 0)])
                    except Exception:
                        pass
                from utils.helpers import trailing_lock_level as _tll
                _la = float(_trail_cfg.get("lock_at") or 0)
                _lp = float(_trail_cfg.get("lock_amt") or 0)
                _lunit = str(_trail_cfg.get("unit") or "pct").lower()
                # Direction guard: trailing lock SIRF tab jab price configured
                # profit threshold cross karke anukool direction me gayi ho.
                # BUY: best >= entry + threshold; SELL: best <= entry - threshold.
                if _lunit in ("pt", "pts", "point", "points"):
                    _moved = (float(_best_px) - entry) if is_buy else (entry - float(_best_px))
                else:
                    _moved = ((float(_best_px) - entry) / entry * 100.0) if is_buy else ((entry - float(_best_px)) / entry * 100.0)
                if _moved < _la:
                    _lock_level = 0.0
                else:
                    _lock_level = _tll(entry, _best_px, is_buy, _la, _lp, unit=_lunit)
                # % rule exclusive: agar strategy me lock_profit_at set hai
                # to wahi chalega (purana "any-profit breakeven lock" nahi).
                if _lock_level > 0:
                    if is_buy:
                        if _lock_level > sl_level:
                            sl_level = _lock_level
                            _trail_armed = True
                    else:
                        if sl_level == 0 or _lock_level < sl_level:
                            sl_level = _lock_level
                            _trail_armed = True
            except Exception:
                _trail_armed = False
        # Spec §Dynamic TSL (worker): track highest/lowest favourable price on
        # every scan (fyers_ws tick path in fast_exit too), arm at trigger and
        # advance by step. active_sl + best are PERSISTED, so a restart does
        # not reset trailing progress.
        if _dyn_trail and entry > 0:
            try:
                import json as _js2
                from utils.helpers import next_trailing_sl as _ntsl
                _raw = trade.get("auto_action")
                _st = _js2.loads(_raw) if isinstance(_raw, str) and _raw.strip().startswith("{") else {}
                _st = dict(_st or {})
                _best = float(_st.get("highest_favorable_price") or _st.get("trail_best") or 0)
                if _best <= 0 or (is_buy and current > _best) or ((not is_buy) and current < _best):
                    _best = float(current)
                _sl2, _fav, _armed = _ntsl(
                    entry, _best, is_buy, sl_level,
                    float(_trail_cfg.get("trail_trigger_pts") or 0),
                    float(_trail_cfg.get("trail_step_pts") or 0),
                    active_sl=_st.get("active_sl"))
                if _armed:
                    sl_level = _sl2
                    _trail_armed = True
                _persist_tsl_state(trade.get("id"), _best, _sl2 if _armed else None)
            except Exception:
                pass
        # Conservative intra-candle: current is proxy for High/Low - hit if breached
        hit_sl = (current <= sl_level) if is_buy else (current >= sl_level) if sl_level > 0 else False
        hit_tp = (current >= tp_level) if is_buy else (current <= tp_level) if tp_level > 0 else False
        # Re-quote confirmation (SL + TP): PARITY FIX 25-11.
        # Backtest default `tp_fill_mode="close"` hai - TP sirf tab book hota
        # hai jab confirm ho (completed bar close level ke paar). Paper pehle
        # TP ko SINGLE TOUCH par book karta tha (SL hi confirm hota tha) →
        # paper me zyada wins, backtest me kam. Ab TP bhi requote-confirmed;
        # `advanced.tp_fill_mode="touch"` ho to purana behavior (opt-in).
        _tp_mode = "close"
        try:
            _ec = _strategy_exit_cfg(trade.get("strategy_id"))
            _tp_mode = str((_ec or {}).get("tp_fill_mode") or "close").lower()
        except Exception:
            pass
        _need_tp_confirm = hit_tp and _tp_mode != "touch"
        if (hit_sl or _need_tp_confirm) and confirm_secs and confirm_secs > 0:
            try:
                import time as _t
                _t.sleep(min(float(confirm_secs), 15))
                requote = trade_model.get_option_premium(
                    trade["symbol"], trade["option_type"],
                    trade["strike_price"], trade["expiry_date"])
                if requote is not None and requote > 0:
                    current = float(requote)
                    hit_sl = (current <= sl_level) if is_buy else (current >= sl_level) if sl_level > 0 else False
                    hit_tp = (current >= tp_level) if is_buy else (current <= tp_level) if tp_level > 0 else False
            except Exception:
                pass
        # SL has priority (worst case) same as backtest (confirmation ke BAAD,
        # taaki un-confirmed SL TP ko na kha jaye).
        if hit_sl and hit_tp:
            hit_tp = False
        if hit_sl or hit_tp:
            reason = "stoploss" if hit_sl else "target"
            if hit_sl and _trail_armed:
                reason = "trailing_lock"
            # EXIT FILL PARITY (25-11): TP AUR SL DONO configured LEVEL par.
            # Pehle SL 'current quote' par bhar bhai tha (2% cap ke saath) →
            # 100 pt SL par bhi ~113+ pt overshoot (₹768.10→₹654.81) aur
            # P&L galat. Ab fill = SL/TP level; configured slippage close_trade
            # me SIRF EK BAAR lagti hai (backtest engine jaisa hi).
            _exit_px = current
            if hit_tp and tp_level > 0:
                _exit_px = tp_level
            elif hit_sl and sl_level > 0:
                _exit_px = sl_level
            _exit_date = datetime.now().strftime("%Y-%m-%d")
            trade_model.close_trade(trade["id"], _exit_px, _exit_date, reason)
            closed.append({"id": trade["id"], "reason": reason, "exit_price": round(float(_exit_px), 2)})
            _closed_ids.add(int(trade.get("id") or 0))
            # Close the rest of the spread at the SAME timestamp/reason.
            try:
                _aa_cur = trade.get("auto_action")
                _dd_cur = json.loads(_aa_cur) if isinstance(_aa_cur, str) and _aa_cur.strip().startswith("{") else {}
                _grp = str((_dd_cur or {}).get("spread_group") or "") if isinstance(_dd_cur, dict) else ""
                for _sib in _groups.get(_grp, []) if _grp else []:
                    if int(_sib.get("id") or 0) in _closed_ids:
                        continue
                    _spx = trade_model.get_option_premium(
                        _sib["symbol"], _sib["option_type"],
                        _sib["strike_price"], _sib["expiry_date"])
                    if _spx is None or float(_spx) <= 0:
                        _spx = float(_sib.get("entry_price") or 0)
                    if float(_spx) <= 0:
                        continue
                    trade_model.close_trade(_sib["id"], _spx, _exit_date, reason)
                    closed.append({"id": _sib["id"], "reason": reason,
                                   "exit_price": round(float(_spx), 2)})
                    _closed_ids.add(int(_sib.get("id") or 0))
            except Exception:
                pass
    try:
        LAST_SCAN = {"ts": datetime.now().isoformat(timespec="seconds"),
                     "closed": closed, "skipped": skipped}
    except Exception:
        pass
    return {"closed": closed, "skipped": skipped}


def run_auto_trade():
    print(f"[{datetime.now()}] Checking open trades...")
    res = check_stoploss_target() or {}
    closed = res.get("closed", []) if isinstance(res, dict) else (res or [])
    skipped = res.get("skipped", []) if isinstance(res, dict) else []
    log = {"timestamp": datetime.now().isoformat(), "checked": len(TradeModel().get_open_trades()), "closed": closed, "skipped": skipped}
    log_file = os.path.join(LOG_DIR, f"trade_{datetime.now().strftime('%Y%m%d_%H%M')}.json")
    with open(log_file, "w") as f:
        json.dump(log, f, indent=2)
    print(f"[{datetime.now()}] Done. Closed {len(closed)} trades.")


if __name__ == "__main__":
    run_auto_trade()
