"""All-Delete ke baad BT rows dobara na aayein (backfill suppression).

Bug: Trade History "All Delete" last_backtest=NULL + strategy_results clear
karta tha, lekin saved-BT backfill missing BT dekh kar seconds me result
dobara bana deta tha -> rows wapas dikhne lagti thi. Fix: delete ke waqt
maujood strategy ids settings me mark; backfill unhe skip karta hai.
Manual save/BT&Save par suppression hat ti hai.
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("DB_PATH", os.path.join("data", "ratrade.db"))


class _FakeDB:
    def __init__(self):
        self.settings = {}
        self.executes = []
        self.paper_rows = [{"id": 11}, {"id": 12}]
        self.strat_rows = [{"id": 5}, {"id": 7}]

    def fetch_one(self, q, p=None):
        p = p or []
        if "FROM settings" in q and p:
            v = self.settings.get(p[0])
            return {"setting_value": v} if v is not None else None
        return None

    def fetch_all(self, q, p=None):
        if "FROM paper_trades" in q:
            return list(self.paper_rows)
        if "FROM strategies" in q:
            return list(self.strat_rows)
        if "FROM settings" in q:
            return []
        return []

    def execute(self, q, p=None):
        self.executes.append((q, list(p or [])))
        if "settings" in q and p and len(p) >= 2:
            self.settings[p[0]] = p[1]
        return 1


def _patch(monkeypatch, fake):
    import routes.strategies as st
    import core.models.database as dbmod
    monkeypatch.setattr(dbmod.Database, "get_instance", classmethod(lambda cls: fake))
    # strategies module apna Database import rakhta hai - wahi class hai.
    return st


def test_mark_and_read_cleared_ids(monkeypatch):
    fake = _FakeDB()
    st = _patch(monkeypatch, fake)
    st._bt_backfill_mark_cleared([5, 7])
    assert st._bt_backfill_cleared_ids() == {5, 7}
    st._bt_backfill_mark_cleared([9])
    assert st._bt_backfill_cleared_ids() == {5, 7, 9}
    st._bt_backfill_unclear(5)
    assert st._bt_backfill_cleared_ids() == {7, 9}
    st._bt_backfill_unclear(999)  # no-op, no crash
    assert st._bt_backfill_cleared_ids() == {7, 9}


def test_ensure_skips_cleared_ids(monkeypatch):
    fake = _FakeDB()
    st = _patch(monkeypatch, fake)
    st._bt_backfill_mark_cleared([5])
    started = []

    class _FakeThread:
        def __init__(self, target=None, args=(), name=None, daemon=None):
            self.args = args

        def start(self):
            started.append(list(self.args[0]) if self.args else [])

    import threading as _thr
    monkeypatch.setattr(_thr, "Thread", _FakeThread)
    # Sab cleared -> kuch queue nahi, False.
    assert st.ensure_saved_backtests([5]) is False
    assert started == []
    # 7 cleared nahi -> worker chalta hai sirf 7 ke liye.
    assert st.ensure_saved_backtests([5, 7]) is True
    assert started == [[7]]


class _FakeDB2(_FakeDB):
    def __init__(self, last_backtest):
        super().__init__()
        self.last_backtest = last_backtest

    def fetch_one(self, q, p=None):
        if "SELECT last_backtest FROM strategies" in q:
            return {"last_backtest": self.last_backtest}
        return super().fetch_one(q, p)

    def execute(self, q, p=None):
        self.executes.append((q, list(p or [])))
        if "settings" in q and p and len(p) >= 2:
            self.settings[p[0]] = p[1]
        if "UPDATE strategies SET last_backtest=" in q:
            self.last_backtest = (p or [None])[0]
        return 1


def test_delete_bt_row_marks_suppression(monkeypatch):
    """Per-row BT delete ke baad bhi backfill suppress ho (aakhri row delete
    hone par trade_list khaali hoti thi aur poora BT rebuild ho jata tha)."""
    res = {"metrics": {"total_trades": 2, "win_rate": 50.0, "net_pnl": 10.0},
           "trade_list": [{"pnl": 10.0}, {"pnl": 0.0}]}
    fake = _FakeDB2(json.dumps(res))
    _patch(monkeypatch, fake)
    import routes.paper_trade as pt
    out = pt.delete_bt_trade(5, 1)
    assert out.get("status") == "deleted", out
    assert out.get("remaining") == 1, out
    assert out.get("bt_backfill_suppressed") is True, out
    assert json.loads(fake.settings.get("bt_backfill_cleared_ids") or "[]") == [5]
    saved = json.loads(fake.last_backtest)
    assert len(saved.get("trade_list") or []) == 1


def test_delete_all_marks_suppression(monkeypatch):
    fake = _FakeDB()
    _patch(monkeypatch, fake)
    import routes.paper_trade as pt

    class _FakeTM:
        def delete_trade(self, tid):
            pass

    monkeypatch.setattr(pt, "TradeModel", _FakeTM)
    out = pt.delete_all_trades()
    assert out["status"] == "deleted_all"
    assert out["removed_trades"] == 2
    assert out["bt_backfill_suppressed"] == 2
    # strategies clear hui + suppression settings me ids likhi
    assert any("last_backtest=NULL" in q for q, _ in fake.executes)
    val = fake.settings.get("bt_backfill_cleared_ids")
    assert json.loads(val) == [5, 7]
