"""Trade History: every row (paper + saved BT) has a working Delete button."""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("DB_PATH", os.path.join("data", "ratrade.db"))


def test_delete_saved_bt_trade(monkeypatch):
    from routes.paper_trade import delete_bt_trade

    res = {
        "trade_list": [
            {"entry_date": "2026-11-01", "pnl": 100.0},
            {"entry_date": "2026-11-02", "pnl": -50.0},
        ],
        "metrics": {"total_trades": 2, "winning_trades": 1, "losing_trades": 1,
                    "net_pnl": 50.0, "win_rate": 50.0},
    }

    class _DB:
        def __init__(self):
            self.row = {"last_backtest": json.dumps(res), "strategy": "NIFTY"}
            self.calls = []

        def fetch_one(self, q, params=None):
            return dict(self.row)

        def execute(self, q, params=None):
            self.calls.append(q)
            if "UPDATE strategies" in q:
                self.row["last_backtest"] = params[0]

    db = _DB()
    monkeypatch.setattr("core.models.database.Database.get_instance",
                        staticmethod(lambda: db))
    out = delete_bt_trade(7, 1)   # negative UI id maps to (strategy 7, index 1)
    assert out["status"] == "deleted" and out["remaining"] == 1
    saved = json.loads(db.row["last_backtest"])
    assert len(saved["trade_list"]) == 1
    assert saved["metrics"]["total_trades"] == 1
    assert saved["metrics"]["net_pnl"] == 100.0
    assert any("strategy_results" in q for q in db.calls), db.calls


def test_ui_delete_button_on_every_history_row():
    p = os.path.join(os.path.dirname(__file__), "..", "static", "index.html")
    with open(p, encoding="utf-8") as fh:
        html = fh.read()
    assert "function deleteBtTrade" in html
    assert "deleteBtTrade('+t.id+')" in html
    assert "deleteTrade('+t.id+')" in html
    assert "/api/trades/bt/" in html
    # The old 'Saved BT' placeholder in the Action cell is gone.
    assert "?t.is_bt?'<small class=\"text-muted\">Saved BT</small>'" not in html
