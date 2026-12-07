"""Trade History BT rows ka delete: pehle /api/trades/{negative_id} par jata
tha -> koi paper row nahi -> jhootha success aur row agli load par WAPAS.
Ab: /api/trades/bt/{strategy_id}/{index} saved result se row hatata hai.
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("DB_PATH", os.path.join("data", "ratrade.db"))

TAG = "t-bt-row-delete"


def _mk():
    from core.models.database import Database
    db = Database.get_instance()
    db.execute("DELETE FROM strategies WHERE name=?", [TAG])
    res = {"run_id": "bt-row-del", "metrics": {
        "total_trades": 3, "winning_trades": 2, "losing_trades": 1,
        "net_pnl": 2193.57, "win_rate": 66.67},
        "trade_list": [{"pnl": 1381.85, "entry_date": "2026-12-01"},
                       {"pnl": -188.28, "entry_date": "2026-12-02"},
                       {"pnl": 1000.0, "entry_date": "2026-12-03"}]}
    db.execute(
        "INSERT INTO strategies (user_id, name, symbol, status, last_backtest,"
        " last_backtest_at) VALUES (1,?, 'NIFTY','active',?, '2026-12-07 10:00')",
        [TAG, json.dumps(res)])
    return int(db.fetch_one("SELECT id FROM strategies WHERE name=?", [TAG])["id"]), db


def test_delete_bt_row_removes_from_saved_result():
    from routes.paper_trade import delete_bt_trade
    sid, db = _mk()
    try:
        r = delete_bt_trade(sid, 1)
        assert r.get("status") == "deleted" and r.get("remaining") == 2, r
        row = db.fetch_one("SELECT last_backtest FROM strategies WHERE id=?", [sid])
        saved = json.loads(row["last_backtest"])
        assert len(saved["trade_list"]) == 2, saved
        assert saved["metrics"]["total_trades"] == 2, saved
        assert saved["metrics"]["win_rate"] == 100.0, saved  # loss wala row hata
        # Deleted row dobara load par wapas nahi aati (history endpoint read)
        from routes.paper_trade import get_history
        h = get_history()
        ids = [t.get("strategy_id") for t in (h.get("bt_trades") or [])]
        assert sid in ids
        assert all(t.get("pnl") != -188.28 for t in (h.get("bt_trades") or [])
                   if t.get("strategy_id") == sid)
    finally:
        db.execute("DELETE FROM strategies WHERE id=?", [sid])


def test_delete_negative_id_is_rejected_not_fake_success():
    from routes.paper_trade import delete_trade
    r = delete_trade(-1000005)
    assert r.get("error") and "BT row" in r["error"], r
