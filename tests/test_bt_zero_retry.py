"""0-trade saved BT: save mat karo + 30 min retry.

Bug: data missing ke waqt backfill ne 0-trade result save kar diya. Uske
baad `_bt_has_saved_result` use "saved" maanta tha, isliye retry nahi hota
tha aur Saved-BT gate (min 1 trade) us strategy ko PERMANENTLY block kar
deta tha (live ON hone par bhi koi trade nahi).
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("DB_PATH", os.path.join("data", "ratrade.db"))


def _raw(trades):
    return json.dumps({"metrics": {"total_trades": trades}})


class _FakeDB:
    def __init__(self, last_backtest=None):
        self.last_backtest = last_backtest
        self.executes = []

    def fetch_one(self, q, p=None):
        p = p or []
        if "FROM settings" in q:
            return None
        if "SELECT * FROM strategies WHERE id=?" in q:
            return {"id": int(p[0]), "symbol": "NIFTY", "start_date": "2026-11-01",
                    "end_date": "2026-12-01", "timeframe": "5m",
                    "indicators": "[]", "entry_conditions": "[]",
                    "exit_conditions": "[]", "legs": "[]",
                    "advanced_options": "{}", "risk_management": "{}",
                    "last_backtest": self.last_backtest}
        if "SELECT last_backtest FROM strategies WHERE id=?" in q:
            return {"last_backtest": self.last_backtest}
        return None

    def fetch_all(self, q, p=None):
        return []

    def execute(self, q, p=None):
        self.executes.append((q, list(p or [])))
        if "UPDATE strategies SET last_backtest=" in q:
            self.last_backtest = (p or [None])[0]
        return 1


def _patch(monkeypatch, fake):
    import core.models.database as dbmod
    import routes.strategies as st
    monkeypatch.setattr(dbmod.Database, "get_instance", classmethod(lambda cls: fake))
    return st


def test_bt_has_real_result():
    import routes.strategies as st
    assert st._bt_has_real_result(_raw(8)) is True
    assert st._bt_has_real_result(_raw(0)) is False
    assert st._bt_has_real_result(None) is False
    assert st._bt_has_real_result("") is False
    assert st._bt_has_real_result("not-json") is False


def test_zero_trade_backtest_not_saved_and_schedules_retry(monkeypatch):
    fake = _FakeDB(last_backtest=None)
    st = _patch(monkeypatch, fake)
    monkeypatch.setattr(st, "_bt_request_from_row", lambda row: object())
    import routes.strategy_builder as sb
    monkeypatch.setattr(sb, "_run_backtest_core",
                        lambda req: {"metrics": {"total_trades": 0}, "trade_list": []})
    st._BT_ZERO_RETRY_BY.pop(5, None)
    ok = st._generate_and_save_backtest(5)
    assert ok is False
    # last_backtest overwrite NAHI hua
    assert not any("UPDATE strategies SET last_backtest=" in q for q, _ in fake.executes)
    # 30 min retry schedule hua
    assert st._BT_ZERO_RETRY_BY.get(5, 0) > time.time() + 1700
    st._BT_ZERO_RETRY_BY.pop(5, None)


def test_zero_trade_saved_bt_is_retried(monkeypatch):
    fake = _FakeDB(last_backtest=_raw(0))
    st = _patch(monkeypatch, fake)
    started = []

    class _FakeThread:
        def __init__(self, target=None, args=(), name=None, daemon=None):
            self.args = args

        def start(self):
            started.append(list(self.args[0]) if self.args else [])

    import threading as _thr
    monkeypatch.setattr(_thr, "Thread", _FakeThread)
    st._BT_FILL_RETRY_BY.pop(5, None)
    st._BT_FILL_ATTEMPT_AT.pop(5, None)
    st._BT_ZERO_RETRY_BY.pop(5, None)
    assert st.ensure_saved_backtests([5]) is True
    assert started == [[5]]
    # Retry window active -> dobara queue nahi
    st._BT_ZERO_RETRY_BY[5] = time.time() + 1800
    st._BT_FILL_INFLIGHT.discard(5)
    st._BT_FILL_ATTEMPT_AT.pop(5, None)
    assert st.ensure_saved_backtests([5]) is False
    st._BT_ZERO_RETRY_BY.pop(5, None)
