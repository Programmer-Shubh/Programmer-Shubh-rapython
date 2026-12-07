"""Saved BT backfill: jab save-time BT data-pending/error ke kaaran miss ho
jaye to background worker baad me result run karke save karta hai - card par
"No BT yet — click Backtest" nahi dikhta."""
import os
import sys
import json

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("DB_PATH", os.path.join("data", "ratrade.db"))

TAG = "t-bt-backfill-probe"


def _body(**kw):
    b = {"name": TAG, "symbol": "NIFTY", "start_date": "2026-09-01",
         "end_date": "2026-09-20", "timeframe": "5m",
         "indicators": [{"id": "supertrend", "params": {"period": 10}}],
         "legs": [{"option_type": "CE", "transaction": "buy", "lots": 1,
                   "strike_selection": "atm", "otm_distance": 0,
                   "expiry": "weekly"}],
         "advanced_options": {"trade_mode": "intraday", "timeframe": "5m"},
         "risk_management": {"daily_stop_loss": 50, "daily_take_profit": 60,
                             "sl_unit": "pt", "tp_unit": "pt",
                             "max_trades_per_day": 5},
         "status": "paused", "last_backtest": None}
    b.update(kw)
    return b


def _drop():
    from core.models.database import Database
    try:
        Database.get_instance().execute("DELETE FROM strategies WHERE name=?", [TAG])
    except Exception:
        pass


def _make_strategy():
    from routes.strategies import StrategyRequest, save_strategy
    from core.models.database import Database
    _drop()
    r = save_strategy(StrategyRequest(**_body()))
    sid = int(r["id"])
    # Simulate the real miss: save-time auto-BT data tha nahi -> kuch save nahi
    # (archive bhi khali - warna _bt_summary fallback se result mil jayega).
    Database.get_instance().execute(
        "UPDATE strategies SET last_backtest=NULL, last_backtest_at=NULL WHERE id=?", [sid])
    Database.get_instance().execute("DELETE FROM strategy_results WHERE strategy_id=?", [sid])
    return sid


def test_backfill_saves_missing_result(monkeypatch):
    import routes.strategies as S
    import routes.strategy_builder as SB
    from core.models.database import Database

    def _fake(req):
        return {"run_id": "bt-backfill-test", "symbol": req.symbol,
                "metrics": {"total_trades": 7, "win_rate": 71.43,
                            "net_pnl": 999.0, "profit_factor": 2.0}}

    monkeypatch.setattr(SB, "_run_backtest_core", _fake)
    sid = _make_strategy()
    try:
        assert S._generate_and_save_backtest(sid) is True
        row = Database.get_instance().fetch_one("SELECT * FROM strategies WHERE id=?", [sid])
        assert S._bt_summary(row)["trades"] == 7, row
        assert json.loads(row["last_backtest"])["run_id"] == "bt-backfill-test"
        assert row["last_backtest_at"]
        # Doosri call duplicate nahi banati
        assert S._generate_and_save_backtest(sid) is True
    finally:
        _drop()


def test_data_pending_is_not_saved(monkeypatch):
    import routes.strategies as S
    import routes.strategy_builder as SB
    from core.models.database import Database

    def _pending(req):
        return {"success": False, "data_pending": True, "error": "fetch chal raha hai"}

    monkeypatch.setattr(SB, "_run_backtest_core", _pending)
    sid = _make_strategy()
    try:
        assert S._generate_and_save_backtest(sid) is False
        row = Database.get_instance().fetch_one(
            "SELECT last_backtest FROM strategies WHERE id=?", [sid])
        assert not row.get("last_backtest")
    finally:
        _drop()


def test_hung_backtest_times_out_and_can_retry(monkeypatch):
    """Background worker 55s+ atak gaya to False return kare (inflight
    release ho); agle list call par dobara try ho sakta hai."""
    import concurrent.futures as cf
    import routes.strategies as S
    from core.models.database import Database

    class _Future:
        def result(self, timeout=None):
            raise cf.TimeoutError()

    class _Executor:
        def __init__(self, *a, **kw): pass
        def submit(self, *a, **kw): return _Future()
        def shutdown(self, *a, **kw): pass

    monkeypatch.setattr(cf, "ThreadPoolExecutor", _Executor)
    sid = _make_strategy()
    try:
        assert S._generate_and_save_backtest(sid) is False
        row = Database.get_instance().fetch_one(
            "SELECT last_backtest FROM strategies WHERE id=?", [sid])
        assert not row.get("last_backtest")
    finally:
        _drop()


def test_heal_saved_metrics_and_validation():
    """Saved result me metrics.total_trades=0 par trade_list me trades hon
    (purana integrity bug) to read par metrics recover ho + stale DD
    mismatch validation refresh ho jaye."""
    import routes.strategies as S
    tl = [{"pnl": 1381.85}, {"pnl": -188.28}, {"pnl": 1000.0}]
    res = {"metrics": {"total_trades": 0, "max_drawdown": 0.02,
                       "equity_curve": []},
           "trade_list": tl,
           "validation": {"ok": False,
                          "failed": ["drawdown mismatch: calc=100.02 shown=0.02"]}}
    out = S._heal_result_metrics(res)
    m = out["metrics"]
    assert m["total_trades"] == 3, m
    assert m["winning_trades"] == 2 and m["losing_trades"] == 1, m
    assert abs(m["net_pnl"] - 2193.57) < 0.01, m
    assert m["equity_curve"] == [1381.85, 1193.57, 2193.57], m
    v = out["validation"]
    assert not any("drawdown mismatch" in f for f in (v.get("failed") or [])), v
    # Original dict mutate nahi hota
    assert res["metrics"]["total_trades"] == 0


def test_heal_from_per_symbol_when_trade_list_lost():
    """trade_list kho chuki ho par per_symbol me counts hon - metrics wahi
    se recover (Detail page 0 trades / ₹0 nahi dikhaye)."""
    import routes.strategies as S
    res = {"metrics": {"total_trades": 0, "net_pnl": 0.0},
           "trade_list": [],
           "per_symbol": {"NIFTY": {"total_trades": 8, "winning_trades": 7,
                                    "net_pnl": 4410.09}}}
    out = S._heal_result_metrics(res)
    m = out["metrics"]
    assert m["total_trades"] == 8, m
    assert m["winning_trades"] == 7 and m["losing_trades"] == 1, m
    assert m["win_rate"] == 87.5 and m["net_pnl"] == 4410.09, m
    assert S._is_weak_result(res) is True
    assert S._is_weak_result(out) is False


def test_frontend_has_single_bt_source():
    root = os.path.join(os.path.dirname(__file__), "..")
    html = open(os.path.join(root, "static", "index.html"), encoding="utf-8").read()
    assert "watchBtBackfill()" in html
    assert "bt_backfill_queued" in html
    # 429 par purani "No BT yet" paint zinda nahi rehti (TTL cache).
    assert "_cachedHtml('robotSavedCache_v2')" in html
    assert "_cachedHtml('stratCardsCache')" in html
    # 429 circuit-breaker + Retry-After + in-flight dedupe maujood hon.
    assert "window._rlUntil" in html
    assert "retryAfter" in html
    assert "_inflight[key]" in html
    # Date Range default: end = aaj-2 din, start = end-20 din; Edit future
    # end date ko isi default par clamp karta hai.
    assert "function _defaultDateRange()" in html
    assert "Date.now()-2*86400000" in html
    assert "if(!_ed || _ed>_dr.end){ set('eb-start',_dr.start); set('eb-end',_dr.end); }" in html
    # Purana misleading "No BT yet — click Backtest" text hataya gaya.
    assert 'const dis=isExp?' not in html
    assert "No BT yet — click Backtest" not in html
    assert "BT abhi save nahi hua" in html
