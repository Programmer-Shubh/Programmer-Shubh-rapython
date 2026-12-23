from fastapi import APIRouter
from pydantic import BaseModel
from typing import List, Optional, Dict
from core.models.trade_model import TradeModel
from core.services.transaction_costs import TransactionCosts
from core.services.historical_replay import HistoricalReplayEngine
from core.services.backtest_engine import BacktestEngine
from utils.helpers import get_lot_size, format_currency, effective_lot_size, sltp_unit

router = APIRouter()


@router.get("/tick-data/status")
def tick_data_status():
    """Real option tick data status: kitne ticks store hain, kab se, kaunsa
    source. Backfill trigger bhi (query param backfill=1) - broker offline par
    bhi 3-month NSE bhavcopy se real data load karne ke liye."""
    try:
        from core.services.tick_recorder import tick_count
        from core.models.database import Database
        db = Database.get_instance()
        try:
            rng = db.fetch_one(
                "SELECT MIN(trade_date) as d0, MAX(trade_date) as d1, COUNT(*) as c FROM option_ticks")
        except Exception:
            rng = {}
        return {"success": True,
                "ticks": int((rng or {}).get("c") or 0),
                "from": (rng or {}).get("d0") or "", "to": (rng or {}).get("d1") or "",
                "sources": (db.fetch_all(
                    "SELECT source, COUNT(*) as c FROM option_ticks GROUP BY source")
                    if tick_count() > 0 else [])}
    except Exception as e:
        return {"success": False, "error": str(e)[:150]}


@router.post("/tick-data/backfill")
def tick_data_backfill(days: int = 90):
    """Manually seed 3-month real option data into option_ticks (idempotent).
    Broker connect zaroori nahi - NSE bhavcopy DB se data aata hai."""
    try:
        from core.services.tick_recorder import backfill_from_bhavcopy
        n = backfill_from_bhavcopy(days)
        return {"success": True, "rows_written": n, "days": days}
    except Exception as e:
        return {"success": False, "error": str(e)[:150]}


class PlaceTradeRequest(BaseModel):
    symbol: str
    option_type: str
    strike: float
    expiry: str = ""
    transaction_type: str
    quantity: int = 1
    entry_price: float
    stop_loss: float = 1500.0
    take_profit: float = 3000.0
    sl_unit: str = "rs"
    tp_unit: str = "rs"
    date: str = ""
    trade_type: str = "intraday"
    strategy_id: int = 0


class CloseTradeRequest(BaseModel):
    trade_id: int
    exit_price: float
    date: str


class UpdateSLTPRequest(BaseModel):
    trade_id: int
    stop_loss: Optional[float] = None
    target: Optional[float] = None
    sl_unit: Optional[str] = None
    tp_unit: Optional[str] = None


class TradeModeRequest(BaseModel):
    trade_id: int
    trade_mode: str



@router.post("/fix-target-exits")
def fix_target_exits(user_id: int = 1, dry_run: bool = True):
    """Historical paper trades ka TARGET-exit correction (11-Nov-2026 bug).

    Paper monitor pehle TP hit par CURRENT QUOTE par exit karta tha, level
    par nahi - jisse NIFTY CE me 175.02 entry par 249.50 ka "target" exit
    (+42%) book hota tha jabki TP sirf 7% tha. Is endpoint se:
      - exit price = TP LEVEL (backtest parity) + exit slippage
      - exit cost + P&L + P&L% recompute
      - exit_status = 'target_fixed' (audit trail)

    Returns {scanned, fixed, items:[...]}. Default dry_run=True (preview).
    """
    import json as _js
    from core.models.database import Database
    from core.models.trade_model import TradeModel
    from core.services.transaction_costs import TransactionCosts
    db = Database.get_instance()
    tm = TradeModel()
    try:
        rows = db.fetch_all(
            "SELECT * FROM paper_trades WHERE user_id=? AND status='closed' "
            "AND exit_status IN ('target','auto_gap_target')", [user_id])
    except Exception as e:
        return {"error": str(e)[:200]}
    scanned = len(rows or [])
    fixed, items = 0, []
    for r in rows or []:
        try:
            entry = float(r.get("entry_price") or 0)
            exitp = float(r.get("exit_price") or 0)
            if entry <= 0 or exitp <= 0:
                continue
            qty = int(r.get("quantity") or 1)
            lot = int(r.get("lot_size") or 50)
            units = qty * lot
            is_buy = str(r.get("transaction_type") or "BUY").upper() == "BUY"
            sl_level, tp_level = tm._sl_tp_levels(r, entry, qty, lot)
            if not tp_level or tp_level <= 0:
                continue
            # Sirf wahi rows jahan exit LEVEL se aage hai (fake bada profit)
            beyond = (exitp > tp_level + 0.01) if is_buy else (exitp < tp_level - 0.01)
            if not beyond:
                continue
            closing_side = "SELL" if is_buy else "BUY"
            new_exit = float(TransactionCosts.apply_fill_slippage(
                tp_level, closing_side, is_live=True))
            exit_costs = TransactionCosts.calculate(
                new_exit * units, is_buy, is_live=True)
            total_cost = float(r.get("total_cost") or 0)
            gross = ((new_exit - entry) if is_buy else (entry - new_exit)) * units
            new_pnl = gross - total_cost - exit_costs["total"]
            new_pct = (new_pnl / (entry * units) * 100.0) if entry > 0 else 0.0
            item = {"id": r.get("id"), "symbol": r.get("symbol"),
                    "old_exit": round(exitp, 2), "new_exit": round(new_exit, 2),
                    "tp_level": round(float(tp_level), 2),
                    "old_pnl": round(float(r.get("pnl") or 0), 2),
                    "new_pnl": round(new_pnl, 2)}
            if not dry_run:
                db.execute(
                    "UPDATE paper_trades SET exit_price=?, exit_cost=?, pnl=?, "
                    "pnl_percent=?, exit_status='target_fixed', "
                    "updated_at=CURRENT_TIMESTAMP WHERE id=?",
                    [new_exit, exit_costs["total"], new_pnl, new_pct, r.get("id")])
            fixed += 1
            items.append(item)
        except Exception:
            continue
    return {"scanned": scanned, "fixed": fixed, "dry_run": bool(dry_run),
            "items": items[:200]}


@router.get("/open/fast")
def get_open_trades_fast():
    trade_model = TradeModel()
    positions = trade_model.get_open_positions_cached()
    try:
        _srows = trade_model.db.fetch_all("SELECT id, name FROM strategies") or []
        _smap = {int(r.get("id") or 0): str(r.get("name") or "") for r in _srows}
    except Exception:
        _smap = {}
    total_pnl = sum(p["unrealized_pnl"] for p in positions)
    try:
        total_net = round(sum(float(p.get("unrealized_net", p["unrealized_pnl"])) for p in positions), 2)
    except Exception:
        total_net = round(total_pnl, 2)
    _lots = {}
    for t in positions:
        sym = str(t["trade"].get("symbol") or "")
        if sym not in _lots:
            try:
                _lots[sym] = effective_lot_size(sym, t["trade"].get("lot_size"))
            except Exception:
                try:
                    _lots[sym] = int(t["trade"].get("lot_size") or 50)
                except Exception:
                    _lots[sym] = 50
    return {
        "count": len(positions),
        "total_pnl": round(total_pnl, 2),
        "total_pnl_formatted": format_currency(total_pnl),
        "total_net": total_net,
        "total_net_formatted": format_currency(total_net),
        "price_source": "cached",
        "positions": [
            {
                "id": t["trade"]["id"],
                "symbol": t["trade"]["symbol"],
                "option_type": t["trade"]["option_type"],
                "strike": t["trade"]["strike_price"],
                "transaction_type": t["trade"]["transaction_type"],
                "quantity": t["trade"]["quantity"],
                "lot_size": _lots.get(str(t["trade"].get("symbol") or ""), t["trade"].get("lot_size", 50)),
                "entry_price": t["trade"]["entry_price"],
                "current_price": t["current_price"],
                "pnl": t["unrealized_pnl"],
                "pnl_net": t.get("unrealized_net", t["unrealized_pnl"]),
                "est_exit_costs": t.get("est_exit_costs", 0),
                "sl": t["trade"]["stop_loss"],
                "tp": t["trade"]["target"],
                "sl_unit": t["trade"].get("sl_unit", "rs"),
                "tp_unit": t["trade"].get("tp_unit", "rs"),
                "trade_mode": t["trade"].get("trade_mode", "paper"),
                "broker_order_id": t["trade"].get("broker_order_id", ""),
                "trade_type": t["trade"].get("trade_type", "intraday"),
                "entry_date": t["trade"].get("entry_date", ""),
                "entry_time": TradeModel.ist_hhmm(t["trade"].get("created_at", "")),
                "expiry_date": t["trade"].get("expiry_date", ""),
                "strategy_id": t["trade"].get("strategy_id", 0) or 0,
                "strategy_name": _smap.get(int(t["trade"].get("strategy_id") or 0), ""),
            }
            for t in positions
        ],
    }


@router.get("/open")
def get_open_trades():
    trade_model = TradeModel()
    # Auto-exits before listing: overnight gap SL/TP, expiry square-off,
    # 30-day max hold, strategy exit_time EOD exit, then 15:20 intraday-only
    # square-off (positional carries)
    try:
        trade_model.check_overnight_gap()
        trade_model.close_max_hold_trades()
        trade_model.close_expired_trades()
        trade_model.close_strategy_exit_time_trades()
        trade_model.close_intraday_trades()
    except Exception:
        pass
    try:
        # SL/TP auto-exit (throttled 20s) before listing - background thread
        # (page load stall na ho; speed fix 11-11-2026)
        from core.services.sl_monitor import run_once as _sl_once
        _sl_once(block=False)
    except Exception:
        pass
    positions = trade_model.get_open_positions_with_pnl(auto_exit=False)
    # Strategy name map (Open Positions me naam dikhane ke liye - 26-10)
    try:
        _srows = trade_model.db.fetch_all("SELECT id, name FROM strategies") or []
        _smap = {int(r.get("id") or 0): str(r.get("name") or "") for r in _srows}
    except Exception:
        _smap = {}
    total_pnl = sum(p["unrealized_pnl"] for p in positions)
    # Realistic total (exit slippage + costs net) — backtest net se compare
    # karne ke liye; gross total_pnl backward-compat ke liye rakha hai.
    try:
        total_net = round(sum(float(p.get("unrealized_net", p["unrealized_pnl"])) for p in positions), 2)
    except Exception:
        total_net = round(total_pnl, 2)
    return {
        "count": len(positions),
        "total_pnl": round(total_pnl, 2),
        "total_pnl_formatted": format_currency(total_pnl),
        "total_net": total_net,
        "total_net_formatted": format_currency(total_net),
        "positions": [
            {
                "id": t["trade"]["id"],
                "symbol": t["trade"]["symbol"],
                "option_type": t["trade"]["option_type"],
                "strike": t["trade"]["strike_price"],
                "transaction_type": t["trade"]["transaction_type"],
                "quantity": t["trade"]["quantity"],
                "lot_size": effective_lot_size(t["trade"]["symbol"], t["trade"].get("lot_size")),
                "entry_price": t["trade"]["entry_price"],
                "current_price": t["current_price"],
                "pnl": t["unrealized_pnl"],
                "pnl_net": t.get("unrealized_net", t["unrealized_pnl"]),
                "est_exit_costs": t.get("est_exit_costs", 0),
                "sl": t["trade"]["stop_loss"],
                "tp": t["trade"]["target"],
                "sl_unit": t["trade"].get("sl_unit", "rs"),
                "tp_unit": t["trade"].get("tp_unit", "rs"),
                "trade_mode": t["trade"].get("trade_mode", "paper"),
                "broker_order_id": t["trade"].get("broker_order_id", ""),
                "trade_type": t["trade"].get("trade_type", "intraday"),
                "entry_date": t["trade"].get("entry_date", ""),
                "entry_time": TradeModel.ist_hhmm(t["trade"].get("created_at", "")),
                "expiry_date": t["trade"].get("expiry_date", ""),
                "strategy_id": t["trade"].get("strategy_id", 0) or 0,
                "strategy_name": _smap.get(int(t["trade"].get("strategy_id") or 0), ""),
            }
            for t in positions
        ],
    }


@router.post("/monitor")
def run_monitor(key: str = ""):
    """External trigger for SL/TP auto-exit (cron backup). Idempotent: only
    closes genuinely breached open trades. Optional MONITOR_KEY guard."""
    try:
        import os as _os
        _need = _os.environ.get("MONITOR_KEY", "")
        if _need and key != _need:
            return {"error": "forbidden"}
        from core.services.sl_monitor import run_once as _sl_once
        _out = {"success": True, **_sl_once(min_interval=0, market_hours=True)}
        # Gayab-trade diagnosis: aaj ke delete-log ki tail (kisne-kya hataya).
        try:
            import os as _os2, json as _js2, datetime as _dt2
            _day = (_dt2.datetime.utcnow() + _dt2.timedelta(hours=5, minutes=30)).strftime("%Y%m%d")
            _lp = os.path.join(os.path.dirname(__file__), "..", "data", "logs",
                               f"trade_deletes_{_day}.jsonl")
            _tail = []
            try:
                with open(os.path.abspath(_lp), "r", encoding="utf-8") as _f:
                    _lines = _f.read().strip().split("\n")
                for _ln in _lines[-10:]:
                    try:
                        _tail.append(_js2.loads(_ln))
                    except Exception:
                        pass
            except Exception:
                pass
            _out["recent_deletes"] = _tail
        except Exception:
            _out["recent_deletes"] = []
        return _out
    except Exception as e:
        return {"error": str(e)[:200]}


@router.get("/deleted-trades")
def list_deleted_trades(days: int = 7):
    """Delete-log se hataye gaye trades ki list (restore ke liye). Har DELETE
    ka snapshot data/logs/trade_deletes_YYYYMMDD.jsonl me hota hai."""
    import os as _os, json as _js, datetime as _dt, glob as _glob
    _base = _os.path.join(_os.path.dirname(__file__), "..", "data", "logs")
    _out = []
    try:
        _today = _dt.date.today()
        for _d in range(max(0, int(days))):
            _day = (_today - _dt.timedelta(days=_d)).strftime("%Y%m%d")
            _p = _os.path.join(_base, f"trade_deletes_{_day}.jsonl")
            if not _os.path.exists(_p):
                continue
            with open(_p, "r", encoding="utf-8") as _f:
                for _ln in _f:
                    try:
                        _row = _js.loads(_ln)
                        _tr = _row.get("trade") or {}
                        if _tr.get("id"):
                            _out.append({"ts": _row.get("ts"), "where": _row.get("where"), **_tr})
                    except Exception:
                        pass
    except Exception as e:
        return {"error": str(e)[:150]}
    return {"deleted": _out, "count": len(_out)}


@router.post("/restore-deleted")
def restore_deleted_trades(trade_ids: list = []):
    """Delete-log se specific trades ko paper_trades me wapas insert karo.
    Body: {"trade_ids":[426,427,...]}. Idempotent — jo pehle se ho usse skip."""
    import os as _os, json as _js, datetime as _dt
    from core.models.database import Database
    db = Database.get_instance()
    _base = _os.path.join(_os.path.dirname(__file__), "..", "data", "logs")
    _wanted = {int(x) for x in (trade_ids or []) if str(x).isdigit()}
    if not _wanted:
        return {"error": "trade_ids list khaali hai"}
    _snapshots = {}
    try:
        _today = _dt.date.today()
        for _d in range(30):
            _day = (_today - _dt.timedelta(days=_d)).strftime("%Y%m%d")
            _p = _os.path.join(_base, f"trade_deletes_{_day}.jsonl")
            if not _os.path.exists(_p):
                continue
            with open(_p, "r", encoding="utf-8") as _f:
                for _ln in _f:
                    try:
                        _row = _js.loads(_ln)
                        _tr = _row.get("trade") or {}
                        if int(_tr.get("id") or 0) in _wanted:
                            _snapshots[int(_tr["id"])] = _tr
                    except Exception:
                        pass
    except Exception as e:
        return {"error": str(e)[:150]}
    _restored, _skipped, _missing = [], [], []
    for _tid in sorted(_wanted):
        _tr = _snapshots.get(_tid)
        if not _tr:
            _missing.append(_tid); continue
        try:
            if db.fetch_one("SELECT id FROM paper_trades WHERE id=?", [_tid]):
                _skipped.append(_tid); continue
            db.execute(
                "INSERT INTO paper_trades (id,user_id,strategy_id,symbol,option_type,strike_price,"
                "expiry_date,transaction_type,quantity,lot_size,entry_price,exit_price,entry_date,"
                "exit_date,pnl,status,trade_mode,exit_status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [_tid, 1, _tr.get("strategy_id"), _tr.get("symbol"), _tr.get("option_type"),
                 float(_tr.get("strike_price") or 0), _tr.get("expiry_date") or "",
                 _tr.get("transaction_type") or "BUY", int(_tr.get("quantity") or 1),
                 int(_tr.get("lot_size") or 50), float(_tr.get("entry_price") or 0),
                 float(_tr.get("exit_price")) if _tr.get("exit_price") not in (None, "") else None,
                 _tr.get("entry_date") or "", _tr.get("exit_date") or "",
                 float(_tr.get("pnl") or 0), _tr.get("status") or "closed",
                 _tr.get("trade_mode") or "paper", _tr.get("exit_status") or "restored"])
            _restored.append(_tid)
        except Exception as e:
            _skipped.append(f"{_tid}:{str(e)[:60]}")
    return {"restored": _restored, "skipped": _skipped, "missing_snapshot": _missing}


@router.post("/heartbeat")
def heartbeat(key: str = ""):
    """One wake-up call that does EVERYTHING (browser band ho tab bhi):
    SL/TP exits + auto-paper entries + strategy rollover. Idempotent and
    safe to call often - GitHub cron hits this every 15 min in market hours.
    This is what keeps paper trading alive while nobody watches."""
    try:
        import os as _os
        _need = _os.environ.get("MONITOR_KEY", "")
        if _need and key != _need:
            return {"error": "forbidden"}
        out = {"success": True}
        try:
            from core.services.sl_monitor import run_once as _sl_once
            out["exits"] = _sl_once(min_interval=0, market_hours=True)
        except Exception as e:
            out["exits"] = {"error": str(e)[:120]}
        try:
            from core.services.auto_paper import run_once as _ap_once
            out["entries"] = _ap_once(min_interval=0, market_hours=True)
        except Exception as e:
            out["entries"] = {"error": str(e)[:120]}
        try:
            from routes.strategies import auto_rollover_expired
            out["rolled"] = auto_rollover_expired()
        except Exception as e:
            out["rolled"] = f"error: {e}"[:120]
        return out
    except Exception as e:
        return {"error": str(e)[:200]}


@router.get("/auto-paper-status")
def auto_paper_status(run: int = 0):
    """Dry-run diagnosis: why each strategy did/didn't paper-trade. No orders.
    ?run=1 forces one worker pass now (same idempotent 1/day rules)."""
    try:
        from core.services.auto_paper import dry_run_status, run_once, worker_state
        out = {"success": True, **dry_run_status()}
        try:
            out["worker"] = worker_state()
        except Exception:
            pass
        if run:
            try:
                out["forced_run"] = run_once(min_interval=0)
            except Exception as e:
                out["forced_run"] = {"error": str(e)[:150]}
            try:
                out.update({k: v for k, v in dry_run_status().items() if k == "strategies"})
            except Exception:
                pass
        return out
    except Exception as e:
        return {"error": str(e)[:200]}


@router.post("/place")
def place_trade(req: PlaceTradeRequest):
    try:
        # Market-hours gate (chain place-trade jaisa): band market me entry nahi.
        from core.services.sl_monitor import market_open_ist as _mkt
        if not bool(_mkt()):
            return {"error": "Market band hai - paper trade sirf market hours me lagega (Mon-Fri 9:15-15:30 IST)."}
    except Exception:
        pass
    try:
        # 3:00 PM entry cutoff (user rule): iske baad KOI nayi entry nahi.
        from core.services.sl_monitor import entry_open_ist as _eok
        from core.services.sl_monitor import entry_block_reason as _ebr
        if not bool(_eok()):
            return {"error": _ebr()}
    except Exception:
        pass
    # Mandatory Risk Management: SL/Target required (especially for option selling)
    if req.stop_loss is None or req.take_profit is None:
        return {"error": "Stop-Loss and Target are mandatory - cannot be blank"}
    if req.stop_loss <= 0 or req.take_profit <= 0:
        return {"error": "Stop-Loss and Target must be > 0 (mandatory for risk management, especially for SELL)"}
    # Official-lot gate (fail-closed): unverified lot par order BLOCK.
    try:
        from utils.helpers import lot_guard_error as _lge2
        _lot_err2 = _lge2(req.symbol)
        if _lot_err2:
            return {"error": _lot_err2}
    except Exception:
        pass
    # Global strike alignment (before validation)
    try:
        from utils.helpers import align_strike_price
        req.strike = align_strike_price(req.symbol, req.strike)
    except Exception:
        pass
    # Data Validation: strike, quantity, symbol checks
    trade_model = TradeModel()
    v_err = trade_model.validate_trade_data({"symbol": req.symbol, "option_type": req.option_type, "strike_price": req.strike, "quantity": req.quantity, "entry_price": req.entry_price})
    if v_err:
        return {"error": v_err}
    # Prevent faulty strike '01' etc already handled, also reject strike 0
    if req.entry_price <= 0 or req.strike <= 0:
        return {"error": "Enter valid strike (>0) and premium (>0) - Strike 0 invalid, use ATM"}
    # Premium sanity: option premium should not be ~spot price (EICHERMOT bug ₹3128) - must be <20% of spot
    try:
        from core.services.live_market_data import LiveMarketData as _LMD2
        _sp = _LMD2().get_spot_price(req.symbol) if ' _spot' not in dir() else _spot
        if _sp and _sp>0 and req.entry_price > _sp*0.25:
            # allow deep ITM CE where premium ~ spot-strike, but cap at spot*0.25 or intrinsic+500
            intrinsic = max(0, _sp - req.strike) if req.option_type=="CE" else max(0, req.strike - _sp)
            if req.entry_price > intrinsic + 600:
                return {"error": f"Premium ₹{req.entry_price} too high vs spot ₹{_sp:.0f} (likely spot sent as premium). Correct premium ~₹{intrinsic+80:.0f}. Use option LTP, not spot."}
    except Exception: pass
    # Live requote guard (fantasy-entry block): typed premium live LTP se
    # 25% se zyada alag ho to reject - paper fill achievable hona chahiye
    # (typed 5 vs LTP 105 jaisa phantom PnL block). Live na mile to allow.
    try:
        _live = trade_model.get_option_premium(req.symbol, req.option_type, req.strike, "")
        if _live and float(_live) > 0 and req.entry_price > 0:
            _dev = abs(float(req.entry_price) - float(_live)) / float(_live)
            if _dev > 0.25:
                return {"error": f"Premium ₹{req.entry_price} live LTP ₹{float(_live):.2f} se {_dev*100:.0f}% alag hai (25% limit) - LTP ke paas price dalo ya chain se order karo"}
    except Exception:
        pass
    # (Purana dead ATM-distance guard block HATAYA - `if False` kabhi chalta
    # nahi tha, sirf bhavcopy DB roundtrips kharch karta tha.)
    # Deduplication: if identical open position exists, block duplicate
    existing = trade_model.db.fetch_one("SELECT id FROM paper_trades WHERE symbol=? AND strike_price=? AND option_type=? AND transaction_type=? AND status='open' LIMIT 1", [req.symbol, req.strike, req.option_type, req.transaction_type])
    if existing:
        return {"error": f"Duplicate open position exists for {req.symbol} {req.strike} {req.option_type} {req.transaction_type} (ID {existing['id']}) - close or delete existing first"}
    # Manual PAPER entry bhi usi FRESH LTP par (exact, koi slippage/cached nahi).
    from core.services.execution_price import signal_ltp
    import time as _pt
    _requested_ltp = float(req.entry_price or 0)
    _fp = signal_ltp(req.symbol, req.strike, req.option_type,
                     req.expiry or _pt.strftime("%Y-%m-%d"))
    if not _fp or _fp.ltp <= 0:
        return {"error": ("Fresh LTP na mila (WS/quote unavailable ya 429) - "
                          "PAPER entry ABORT; stale/cached price par trade nahi khulegi."),
                "execution_mode": "PAPER", "ltp_source": "none",
                "requested_ltp": _requested_ltp, "fetched_ltp": 0}
    adj_premium = _fp.execution_price(req.transaction_type)
    _exec_src = _fp.source
    # Hard floor: ₹1-2 lottery tickets kabhi place nahi hote
    try:
        from utils.helpers import check_min_premium as _cmp2
        _merr2 = _cmp2(adj_premium, req.option_type)
        if _merr2:
            return {"error": _merr2}
    except Exception:
        pass
    lot_size = get_lot_size(req.symbol)
    costs = TransactionCosts.calculate(adj_premium * req.quantity * lot_size, req.transaction_type == "SELL", is_live=True)
    trade_model = TradeModel()
    try:
        tid = trade_model.insert_trade({
            "symbol": req.symbol,
            "option_type": req.option_type,
            "strike_price": req.strike,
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
            "trade_type": req.trade_type,
            "strategy_id": req.strategy_id,
        }, atomic_dedup=True)
    except ValueError as _de:
        return {"error": str(_de)[:200]}
    return {"trade_id": tid, "entry_price": round(adj_premium, 2), "costs": costs,
            "execution_mode": "PAPER", "requested_ltp": _requested_ltp,
            "fetched_ltp": _fp.ltp, "ltp_source": _exec_src,
            "bid": _fp.bid, "ask": _fp.ask, "spread": _fp.spread,
            "execution_price": round(adj_premium, 2),
            "actual_fill_price": round(adj_premium, 2),
            "quote_time": _fp.ts}


@router.post("/close")
def close_trade(req: CloseTradeRequest):
    trade_model = TradeModel()
    _row = trade_model.db.fetch_one("SELECT * FROM paper_trades WHERE id=?", [req.trade_id])
    if not _row:
        return {"error": f"Trade {req.trade_id} nahi mila"}
    # Live requote guard (fantasy-exit block): typed exit live LTP se 50%
    # se zyada alag ho to reject (typed 200 vs LTP 100 = phantom +6500).
    # Live na mile to allow (can't verify). Band 50% hai taaki tez market
    # me legit close na ruke.
    try:
        # Exit fast hona chahiye (user: Exit button click par trade nahi band
        # hoti thi). Purana sync quote call 429 par 128s latakta tha -> browser
        # timeout -> "exit nahi hua". 2s cap: quote na mile to guard skip
        # (purana behavior: live na mile to allow).
        _live = None
        import concurrent.futures as _cf
        _ex = _cf.ThreadPoolExecutor(max_workers=1)
        try:
            _f = _ex.submit(
                trade_model.get_option_premium,
                _row.get("symbol"), _row.get("option_type"),
                _row.get("strike_price"), _row.get("expiry_date"))
            _live = _f.result(timeout=2.0)
        except Exception:
            _live = None
        finally:
            _ex.shutdown(wait=False, cancel_futures=True)
        if _live and float(_live) > 0 and req.exit_price > 0:
            _dev = abs(float(req.exit_price) - float(_live)) / float(_live)
            if _dev > 0.50:
                return {"error": f"Exit ₹{req.exit_price} live LTP ₹{float(_live):.2f} se {_dev*100:.0f}% alag hai (50% limit) - LTP ke paas price dalo"}
    except Exception:
        pass
    trade_model.close_trade(req.trade_id, req.exit_price, req.date)
    return {"status": "closed", "trade_id": req.trade_id}


@router.post("/update-sltp")
def update_sltp(req: UpdateSLTPRequest):
    trade_model = TradeModel()
    trade_model.update_management(req.trade_id, req.stop_loss, req.target, "OFF",
                                  sl_unit=req.sl_unit, tp_unit=req.tp_unit)
    return {"status": "updated", "trade_id": req.trade_id, "sl_unit": req.sl_unit or "rs",
            "tp_unit": req.tp_unit or "rs"}


@router.post("/check-sltp")
def check_sltp_now():
    """Force an immediate SL/TP check on all open paper/live trades.
    Frontend can call this when user visits Trades/Dashboard page so
    breached SL/TP trades exit immediately (Render free-tier background
    thread may sleep between visits)."""
    try:
        from scripts.auto_trade import check_stoploss_target
        res = check_stoploss_target(confirm_secs=2) or {}
        return {
            "status": "checked",
            "closed": res.get("closed", []),
            "skipped": res.get("skipped", []),
            "closed_count": len(res.get("closed", [])),
            "skipped_count": len(res.get("skipped", [])),
        }
    except Exception as e:
        return {"status": "error", "error": str(e)[:200]}


@router.delete("/all")
def delete_all_trades():
    """Delete ALL Trade History rows. Clears paper/live trade rows AND
    saved-backtest history pointers, but NEVER deletes saved strategies.
    Confirmation is the caller's responsibility (UI asks)."""
    from core.models.database import Database
    trade_model = TradeModel()
    db = Database.get_instance()
    removed = 0
    try:
        rows = db.fetch_all("SELECT id FROM paper_trades") or []
    except Exception:
        rows = []
    for r in rows:
        try:
            tid = int(r.get("id") or 0)
            if tid:
                trade_model.delete_trade(tid)  # writes delete-audit log
                removed += 1
        except Exception:
            continue
    # Clear saved-backtest history sources used by /api/trades/history.
    for _tbl in ("auto_trades", "strategy_results"):
        try:
            db.execute(f"DELETE FROM {_tbl}")
        except Exception:
            pass
    # Suppression mark: backfill cleared BTs dobara na banaye (warna rows
    # seconds me wapas aa jati thi - "delete ho jata hai, phir dikhta hai").
    _suppressed = 0
    try:
        from routes.strategies import _bt_backfill_mark_cleared
        _sids = [int(r.get("id") or 0)
                 for r in (db.fetch_all("SELECT id FROM strategies") or [])]
        _sids = [x for x in _sids if x]
        _bt_backfill_mark_cleared(_sids)
        _suppressed = len(_sids)
    except Exception:
        pass
    try:
        db.execute("UPDATE strategies SET last_backtest=NULL, "
                   "last_backtest_hash=NULL, last_backtest_at=NULL")
    except Exception:
        pass
    return {"status": "deleted_all", "removed_trades": removed,
            "saved_backtests_cleared": True, "strategies_kept": True,
            "bt_backfill_suppressed": _suppressed}


@router.delete("/{trade_id}")
def delete_trade(trade_id: int):
    if trade_id < 0:
        # BT row (synthetic negative id) - paper_trades me aisi row hoti hi
        # nahi. Pehle yahan "deleted" ka jhootha success milta tha aur row
        # agli load par saved result se WAPAS aa jati thi.
        return {"error": "BT row hai - /api/trades/bt/{strategy_id}/{index} se delete karo"}
    trade_model = TradeModel()
    trade_model.delete_trade(trade_id)
    return {"status": "deleted", "trade_id": trade_id}


@router.delete("/bt/{strategy_id}/{index}")
def delete_bt_trade(strategy_id: int, index: int):
    """Delete ONE saved-backtest trade from Trade History.

    BT rows in /api/trades/history are synthetic rows derived from the saved
    result (`last_backtest` / strategy_results), with id = -(1000000 +
    strategy_id*10000 + trade_index). A real paper_trades DELETE can't touch
    them. Remove that row from the SAVED trade_list and recompute the simple
    counts so the pill/summary never shows a deleted trade.
    """
    import json as _js
    from core.models.database import Database
    db = Database.get_instance()
    try:
        # NOTE: strategies table has `name`, NOT `strategy`. Selecting the
        # old non-existent column raised OperationalError -> HTTP 500 on
        # EVERY BT-row delete in Trade History.
        row = db.fetch_one("SELECT last_backtest FROM strategies WHERE id=?",
                           [int(strategy_id)])
    except Exception as _e:
        return {"error": f"Strategy read failed: {str(_e)[:160]}"}
    if not row:
        return {"error": "Strategy not found"}
    raw = row.get("last_backtest")
    try:
        res = _js.loads(raw) if isinstance(raw, str) else (raw or {})
    except Exception:
        return {"error": "Saved backtest unreadable"}
    if not isinstance(res, dict):
        return {"error": "Saved backtest unreadable"}
    tl = list(res.get("trade_list") or [])
    if index < 0 or index >= len(tl):
        return {"error": f"BT trade #{index} not found"}
    tl.pop(index)
    res["trade_list"] = tl
    # Keep headline metrics honest after removing the row.
    try:
        m = res.setdefault("metrics", {})
        wins = sum(1 for t in tl if float((t or {}).get("pnl") or 0) > 0)
        net = round(sum(float((t or {}).get("pnl") or 0) for t in tl), 2)
        m["total_trades"] = len(tl)
        m["winning_trades"] = wins
        m["losing_trades"] = len(tl) - wins
        m["net_pnl"] = net
        m["win_rate"] = round(wins / len(tl) * 100, 2) if tl else 0.0
    except Exception:
        pass
    try:
        payload = _js.dumps(res, default=str)
        db.execute("UPDATE strategies SET last_backtest=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                   [payload, int(strategy_id)])
    except Exception as _e:
        return {"error": f"Saved result update failed: {str(_e)[:160]}"}
    # Same saved result in the history archive — warna fallback se row wapas aa jaye.
    try:
        db.execute("UPDATE strategy_results SET result_json=? WHERE id="
                   "(SELECT MAX(id) FROM strategy_results WHERE strategy_id=?)",
                   [payload, int(strategy_id)])
    except Exception:
        pass
    # Backfill suppression: user ne khud BT row(s) mitai hain - auto backfill
    # unhe dobara na banaye (aakhri row delete hone par trade_list khaali ho
    # jati thi aur backfill poora BT rebuild kar deta tha = "delete ke baad
    # wapas"). Manual BT&Save/save par suppression khud hat ti hai.
    try:
        from routes.strategies import _bt_backfill_mark_cleared
        _bt_backfill_mark_cleared([int(strategy_id)])
    except Exception:
        pass
    return {"status": "deleted", "strategy_id": int(strategy_id), "index": index,
            "remaining": len(tl), "bt_backfill_suppressed": True}


@router.post("/mode")
def set_trade_mode(req: TradeModeRequest):
    """Manual paper/live flip. LIVE tag par strict guard: ye tag SIRF us
    trade ko milega jisme bina RL ASLI broker order (broker_order_id) hai -
    warna bina order ke trade 'LIVE' dikhate the (NIFTY/BOSCHLTD wala galat
    task). Paper flip hamescha allowed."""
    trade_model = TradeModel()
    if str(req.trade_mode or "").lower() == "live":
        row = trade_model.db.fetch_one(
            "SELECT broker_order_id FROM paper_trades WHERE id=?",
            [int(req.trade_id or 0)])
        if not row:
            return {"error": f"Trade #{req.trade_id} not found"}
        _bid = str(row.get("broker_order_id") or "").strip()
        if not _bid:
            return {"error": "Is trade me ASLI broker order nahi hai (broker_order_id khali) - LIVE tag sirf real broker fills ke liye hai. Trade PAPER hi rahegi."}
    n = trade_model.set_trade_mode(req.trade_id, req.trade_mode)
    if n == -1:
        return {"error": "Mode must be paper or live"}
    if n == 0:
        return {"error": f"Trade #{req.trade_id} not found"}
    return {"status": "mode_updated", "trade_id": req.trade_id, "trade_mode": req.trade_mode}


@router.post("/deduplicate")
def deduplicate_trades():
    trade_model = TradeModel()
    dup_count = trade_model.deduplicate_open_trades()
    # Clean faulty strikes: 0, 01, <100 etc and missing values
    faulty = trade_model.db.fetch_all("SELECT id, symbol, strike_price FROM paper_trades WHERE status='open' AND (strike_price <= 100 OR strike_price IS NULL OR strike_price = '' OR symbol IS NULL OR symbol='' OR option_type IS NULL OR option_type='')")
    faulty_ids = [r["id"] for r in faulty]
    for fid in faulty_ids:
        try:
            _row = trade_model.db.fetch_one("SELECT * FROM paper_trades WHERE id=?", [fid])
            if _row:
                from utils.helpers import log_trade_delete as _ltd
                _ltd(dict(_row), "deduplicate-faulty")
        except Exception:
            pass
        trade_model.db.execute("DELETE FROM paper_trades WHERE id=?", [fid])
    # Clean specific user reported duplicates: ensure clean accurate format
    # Return summary
    return {"status": "cleaned", "duplicates_removed": dup_count, "faulty_removed": len(faulty_ids), "faulty_ids": faulty_ids}


@router.get("/clean-preview")
def clean_preview():
    trade_model = TradeModel()
    open_trades = trade_model.get_open_trades()
    # Group by key to find duplicates
    groups = {}
    for t in open_trades:
        k = f"{t['symbol']}_{t['strike_price']}_{t['option_type']}_{t['transaction_type']}"
        groups.setdefault(k, []).append(t)
    dups = {k: v for k, v in groups.items() if len(v) > 1}
    faulty = [t for t in open_trades if not t["symbol"] or not t["option_type"] or t["strike_price"] is None or float(t["strike_price"] or 0) <= 100]
    return {"duplicates": dups, "faulty": faulty, "total_open": len(open_trades)}


@router.get("/history")
def get_history():
    trade_model = TradeModel()
    import json as _js
    def _sig_time(t):
        try:
            aa = t.get("auto_action")
            d = _js.loads(aa) if isinstance(aa, str) and aa.strip().startswith("{") else (aa or {})
            if isinstance(d, dict) and d.get("signal_time"):
                return str(d["signal_time"])
        except Exception:
            pass
        try:
            return trade_model.ist_hhmm(t.get("created_at", "")) or ""
        except Exception:
            return ""
    closed = trade_model.get_closed_trades()
    total_pnl = sum(t["pnl"] for t in closed)
    # Strategy linkage (paper-vs-backtest compare ke liye): id -> name map.
    try:
        _srows = trade_model.db.fetch_all("SELECT id, name FROM strategies") or []
        _smap = {int(r.get("id") or 0): str(r.get("name") or "") for r in _srows}
    except Exception:
        _smap = {}
    # PARITY FIX (25-11): yahan win count sirf pehle 30 rows par nikalta tha
    # jabki dashboard get_stats() POORE closed set par. Isi se UI me alag
    # 'winning trades' dikhte the (backtest vs paper compare bhi galat tha).
    # Ab dono jagah same rule: net pnl > 0, denominator = sab closed trades.
    _shown = closed[:30]
    _w = sum(1 for t in closed if float(t.get("pnl") or 0) > 0)
    # ---- Single source of truth: latest saved backtest for every strategy ----
    # Trade History BT rows and every Saved BT pill read the SAME record from
    # strategies.last_backtest / strategy_results (no second calculation).
    _bt_by_strategy = {}
    _bt_rows = []
    _bt_trades = []
    try:
        from routes.strategies import (_bt_summary, _resolve_saved_result,
                                       bt_pill_text, data_source_badge)
        _bt_rows = trade_model.db.fetch_all("SELECT * FROM strategies") or []
        for _s in _bt_rows:
            _sid = int(_s.get("id") or 0)
            _summ = _bt_summary(_s) or {}
            if _summ:
                _bt_by_strategy[_sid] = {
                    "bt": _summ,
                    "bt_badge": bt_pill_text(_summ),
                    "data_source_badge": _summ.get("data_source_badge") or "—",
                    "strategy_name": _s.get("name") or "",
                }
            _res, _, _ = _resolve_saved_result(_s)
            if not isinstance(_res, dict):
                continue
            _ds = _summ.get("data_source_badge") or data_source_badge(_res)
            # USER RULE (15-12): BT trades Trade History me KABHI na dikhe.
            # Sirf real executed (paper/live) trades dikhte hain. Saved BT ka
            # summary pill/card alag jagah dikhta hai - yahin BT rows nikal
            # diye the jis se "BT rows 8" history me aa jate the (user:
            # "Trade History me BT trade na dikhe kabhi bhi").
            # NOTE: _bt_by_strategy (pill summary) zinda rakha hai - sirf
            # synthetic negative-id rows banane band kiye.
            if False:  # BT rows disabled permanently
                for _i, _t in enumerate((_res.get("trade_list") or [])):
                    if not isinstance(_t, dict):
                        continue
                    _pos = str(_t.get("position") or _t.get("signal_side") or "").upper()
                    _pnl = float(_t.get("pnl") or _t.get("net_pnl") or 0)
                    _bt_trades.append({
                        "id": -(1000000 + _sid * 10000 + _i),
                        "is_bt": True,
                        "date": _t.get("entry_date") or "",
                        "entry_date": _t.get("entry_date") or "",
                        "entry_time": _t.get("entry_time") or "",
                        "exit_date": _t.get("exit_date") or "",
                        "exit_time": _t.get("exit_time") or "",
                        "symbol": _t.get("symbol") or _s.get("symbol") or "",
                        "option_type": _t.get("option_type") or "",
                        "transaction_type": "BUY" if "BUY" in _pos else ("SELL" if "SELL" in _pos else ""),
                        "strike": _t.get("strike") or "",
                        "expiry_date": _t.get("expiry") or "",
                        "entry": float(_t.get("entry_price") or 0),
                        "exit": float(_t.get("exit_price") or 0),
                        "pnl": round(_pnl, 2),
                        "pnl_formatted": format_currency(_pnl),
                        "exit_status": _t.get("exit_reason") or _t.get("reason") or "",
                        "trade_mode": "bt",
                        "strategy_id": _sid,
                        "strategy_name": _s.get("name") or "",
                        "bt_badge": "BT",
                        "data_source_badge": _ds,
                        "bt_summary": _summ.get("trades") is not None and bt_pill_text(_summ) or "",
                    })
    except Exception:
        pass
    return {
        "bt_by_strategy": _bt_by_strategy,
        "bt_trades": _bt_trades,
        "count": len(closed),
        "total_pnl": round(total_pnl, 2),
        "total_pnl_formatted": format_currency(total_pnl),
        "winning_trades": _w,
        "losing_trades": len(closed) - _w,
        "win_rate": round(_w / len(closed) * 100, 1) if closed else 0,
        "trades": [
            {
                "id": t["id"],
                "date": t["entry_date"],
                "entry_date": t["entry_date"],
                "entry_time": TradeModel.ist_hhmmss(t.get("created_at", "")),
                "exit_date": t.get("exit_date", ""),
                "exit_time": TradeModel.ist_hhmmss(t.get("updated_at", "")),
                "symbol": t["symbol"],
                "option_type": t["option_type"],
                "strike": t["strike_price"],
                "entry": t["entry_price"],
                "exit": t.get("exit_price", 0),
                "pnl": t["pnl"],
                "pnl_formatted": format_currency(t["pnl"]),
                "entry_cost": t.get("total_cost", 0),
                "exit_cost": t.get("exit_cost", 0),
                "lot_size": t.get("lot_size", 50),
                "quantity": t.get("quantity", 1),
                "total_qty": t.get("quantity", 1) * (t.get("lot_size", 50) or 50),
                "transaction_type": t.get("transaction_type",""),
                "expiry_date": t.get("expiry_date", ""),
                "exit_status": t.get("exit_status", ""),
                "signal_time": _sig_time(t),
                "trade_mode": ("live" if (str(t.get("trade_mode") or "").lower() == "live"
                               or (t.get("broker_order_id") and str(t.get("broker_order_id")).strip()))
                               else "paper"),
                "strategy_id": int(t.get("strategy_id") or 0),
                "strategy_name": _smap.get(int(t.get("strategy_id") or 0), ""),
                "bt_badge": "BT" if int(t.get("strategy_id") or 0) in _bt_by_strategy else "",
                "data_source_badge": (_bt_by_strategy.get(int(t.get("strategy_id") or 0), {})
                                      .get("data_source_badge") or ""),
                "bt_summary": (_bt_by_strategy.get(int(t.get("strategy_id") or 0), {})
                               .get("bt_badge") or ""),
                "calc": f"({t.get('exit_price',0):.2f}-{t['entry_price']:.2f})×{t.get('lot_size',50)}" if t.get("transaction_type")=="BUY" else f"({t['entry_price']:.2f}-{t.get('exit_price',0):.2f})×{t.get('lot_size',50)}",
                "analysis": f"{t.get('transaction_type','')} {t['option_type']} {'profit' if ((t.get('exit_price',0)-t['entry_price'])>0 if t.get('transaction_type')=='BUY' else (t['entry_price']-t.get('exit_price',0))>0) else 'loss'}: ₹{t['entry_price']:.2f}→₹{t.get('exit_price',0):.2f} × Lot {t.get('lot_size',50)} = Gross ₹{((t.get('exit_price',0)-t['entry_price']) if t.get('transaction_type')=='BUY' else (t['entry_price']-t.get('exit_price',0)))*t.get('quantity',1)*t.get('lot_size',50):,.2f} - Costs = Net {format_currency(t['pnl'])}",
            }
            for t in closed[:30]
        ],
    }


@router.post("/clean-history")
def clean_history():
    trade_model = TradeModel()
    result = trade_model.clean_and_fix_history()
    return result


@router.get("/risk-analysis")
def risk_analysis():
    trade_model = TradeModel()
    return trade_model.get_risk_analysis()


@router.get("/nifty-fix")
def nifty_fix():
    trade_model = TradeModel()
    # Trigger NIFTY incomplete fix via clean
    result = trade_model.clean_and_fix_history()
    return {"nifty": "fixed" if any("NIFTY" in i for i in result.get("issues", [])) else "ok", "details": result}


class HistoricalReplayRequest(BaseModel):
    symbol: str = "NIFTY"
    start_date: str = "2026-08-01"
    end_date: str = "2026-08-20"
    indicators: List[Dict] = []
    entry_conditions: List[Dict] = []
    exit_conditions: List[Dict] = []
    legs: List[Dict] = []
    advanced: Dict = {}
    risk: Dict = {}


@router.post("/historical-replay")
def run_historical_replay(req: HistoricalReplayRequest):
    """Run paper trade on historical data with EXACT backtest logic.
    This ensures paper trade results match backtest results exactly."""
    try:
        engine = HistoricalReplayEngine()
        engine.configure(
            symbol=req.symbol,
            start_date=req.start_date,
            end_date=req.end_date,
            ind_list=req.indicators,
            entry_conditions=req.entry_conditions,
            exit_conditions=req.exit_conditions,
            legs=req.legs,
            advanced_options=req.advanced,
            risk_management=req.risk,
        )
        result = engine.run_replay()
        return result
    except Exception as e:
        import traceback
        traceback.print_exc()
        return {"success": False, "error": str(e)}


@router.post("/backtest-compare")
def backtest_compare(req: HistoricalReplayRequest):
    """Run both backtest and historical replay, return both for comparison.
    Both consume the SAME replay-loaded bars (single data path) so any
    nonzero diff is a real logic divergence, not a data artifact."""
    try:
        # One shared history load (replay loader = DB spot history)
        _loader = HistoricalReplayEngine()
        _loader.configure(
            symbol=req.symbol,
            start_date=req.start_date,
            end_date=req.end_date,
            ind_list=req.indicators,
            entry_conditions=req.entry_conditions,
            exit_conditions=req.exit_conditions,
            legs=req.legs,
            advanced_options=req.advanced,
            risk_management=req.risk,
        )
        historical = list(_loader.historical_data)
        # Run backtest on those exact bars
        bt_engine = BacktestEngine(is_live=False)
        try:
            bt_engine._skip_db = True
        except Exception:
            pass
        bt_result = bt_engine.run(
            historical=historical,
            symbol=req.symbol,
            start_date=req.start_date,
            end_date=req.end_date,
            ind_list=req.indicators,
            entry_conditions=req.entry_conditions,
            exit_conditions=req.exit_conditions,
            legs=req.legs,
            advanced_options=req.advanced,
            risk_management=req.risk,
            is_live=False,
        )

        # Run historical replay (same bars, independent loop).
        # Model-only pricing on BOTH sides: DB LTP presence varies by path,
        # so premiums are pinned to the model to compare pure LOGIC
        # (signals/exits/math), not data-source luck.
        replay_engine = HistoricalReplayEngine()
        replay_engine.configure(
            symbol=req.symbol,
            start_date=req.start_date,
            end_date=req.end_date,
            ind_list=req.indicators,
            entry_conditions=req.entry_conditions,
            exit_conditions=req.exit_conditions,
            legs=req.legs,
            advanced_options=req.advanced,
            risk_management=req.risk,
        )
        try:
            replay_engine.bt_engine._skip_db = True
        except Exception:
            pass
        replay_result = replay_engine.run_replay()
        
        # Compare
        bt_metrics = bt_result.get("metrics", {})
        replay_metrics = replay_result.get("metrics", {})
        
        comparison = {
            "backtest": bt_metrics,
            "historical_replay": replay_metrics,
            "match": {
                "total_return_pct": round(bt_metrics.get("total_return_pct", 0) - replay_metrics.get("total_return_pct", 0), 4),
                "total_trades": bt_metrics.get("total_trades", 0) - replay_metrics.get("total_trades", 0),
                "win_rate": round(bt_metrics.get("win_rate", 0) - replay_metrics.get("win_rate", 0), 4),
                "max_drawdown": round(bt_metrics.get("max_drawdown", 0) - replay_metrics.get("max_drawdown", 0), 4),
                "sharpe_ratio": round(bt_metrics.get("sharpe_ratio", 0) - replay_metrics.get("sharpe_ratio", 0), 4),
            },
            "exact_match": (
                abs(bt_metrics.get("total_return_pct", 0) - replay_metrics.get("total_return_pct", 0)) < 0.01 and
                bt_metrics.get("total_trades", 0) == replay_metrics.get("total_trades", 0) and
                abs(bt_metrics.get("win_rate", 0) - replay_metrics.get("win_rate", 0)) < 0.01
            )
        }
        
        return comparison
    except Exception as e:
        import traceback
        traceback.print_exc()
        return {"success": False, "error": str(e)}
