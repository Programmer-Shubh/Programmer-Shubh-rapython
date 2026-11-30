"""Regression: deleting a saved-backtest row from Trade History must not 500.

Root cause was `SELECT last_backtest, strategy FROM strategies` — the
strategies table has `name`, not `strategy`, so every DELETE raised
OperationalError -> HTTP 500 ("Delete error: HTTP 500" in the UI).
Run: python -m pytest tests/test_bt_history_delete.py -q
"""
import os
import sys
import json

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("DB_PATH", os.path.join("data", "ratrade.db"))

from core.models.database import Database
from routes.paper_trade import delete_bt_trade


def test_delete_bt_trade_row():
    db = Database.get_instance()
    tid = db.execute(
        "INSERT INTO strategies (user_id, name, symbol, indicators, legs, "
        " advanced_options, risk_management, status, last_backtest) "
        "VALUES (99999, 'bt-delete-regression', 'NIFTY', '[]', '[]', '{}', '{}', "
        " 'active', ?)",
        [json.dumps({"trade_list": [
            {"pnl": 100.0, "symbol": "NIFTY"},
            {"pnl": -50.0, "symbol": "NIFTY"},
        ], "metrics": {"total_trades": 2}})])
    try:
        out = delete_bt_trade(int(tid), 0)
        assert not out.get("error"), out
        assert out.get("remaining") == 1
        row = db.fetch_one("SELECT last_backtest FROM strategies WHERE id=?", [int(tid)])
        res = json.loads(row["last_backtest"])
        assert len(res["trade_list"]) == 1
        assert res["metrics"]["total_trades"] == 1
        assert res["metrics"]["net_pnl"] == -50.0
        # Missing index returns a clean error, never an exception.
        bad = delete_bt_trade(int(tid), 99)
        assert "not found" in str(bad.get("error")), bad
    finally:
        db.execute("DELETE FROM strategies WHERE id=?", [int(tid)])


def test_delete_bt_trade_http_200():
    """Same flow through the actual FastAPI route (status must be 200)."""
    from fastapi.testclient import TestClient
    from main import app

    db = Database.get_instance()
    tid = db.execute(
        "INSERT INTO strategies (user_id, name, symbol, indicators, legs, "
        " advanced_options, risk_management, status, last_backtest) "
        "VALUES (99999, 'bt-delete-http', 'NIFTY', '[]', '[]', '{}', '{}', "
        " 'active', ?)",
        [json.dumps({"trade_list": [{"pnl": 10.0}], "metrics": {"total_trades": 1}})])
    try:
        with TestClient(app) as client:
            r = client.delete(f"/api/trades/bt/{int(tid)}/0")
        assert r.status_code == 200, (r.status_code, r.text)
        assert r.json().get("status") == "deleted", r.text
    finally:
        db.execute("DELETE FROM strategies WHERE id=?", [int(tid)])


def test_bt_summary_recovers_zeroed_metrics_from_per_symbol():
    """Saved result me top-level metrics 0 ho jate hain (trade_list delete ke
    baad) par per_symbol me asli trades rehte hain — card par '0 trades •
    PF 10.07' galat dikhta tha. Summary ko asli numbers dikhane chahiye."""
    from routes.strategies import _bt_summary
    row = {"id": 99998,
           "last_backtest": json.dumps({
               "metrics": {"total_trades": 0, "win_rate": 0, "net_pnl": 0,
                           "profit_factor": 10.07},
               "per_symbol": {"NIFTY": {"total_trades": 9, "winning_trades": 8,
                                        "net_pnl": 14066.34}},
           })}
    out = _bt_summary(row)
    assert out["trades"] == 9, out
    assert out["win_rate"] == 88.89, out
    assert out["net_pnl"] == 14066.34, out
