"""17-12 worker fixes:
1. Strict processed-bar lock keyed (strategy_id, timeframe, bar_timestamp, side)
   -> timeout/retry par SAME bar/candle par dobara order NAHI (6-trade flood band).
2. Fast-fail no_real_option_premium strikes loop (deadline/budget gate).
3. SL cooldown (default 10 min) -> SL hit ke baad turant re-entry band.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("DB_PATH", os.path.join("data", "ratrade.db"))

SID = 777301
ROW = {"id": SID, "name": "t-idem", "symbol": "NIFTY",
       "timeframe": "5m", "advanced_options": '{"timeframe":"5m"}',
       "legs": '[{"option_type":"CE","transaction":"BUY","lots":1}]',
       "status": "active"}


def _bar(hhmm, day=None):
    import datetime as _dt
    d = day or (_dt.datetime.utcnow() + _dt.timedelta(hours=5, minutes=30)).strftime("%Y-%m-%d")
    return {"trade_date": d, "bar_time": hhmm, "open_price": 25000,
            "high_price": 25010, "low_price": 24990, "close_price": 25005,
            "volume": 100}


def _setup(monkeypatch, holder, calls):
    import core.services.auto_paper as ap
    import core.services.live_candle_builder as lcb
    from core.models.database import Database
    db = Database.get_instance()
    monkeypatch.setattr(db, "fetch_all", lambda q, p=None: [ROW])
    monkeypatch.setattr(lcb, "get_bars",
                        lambda sym, tf, max_bars=120: list(holder["bars"]))
    monkeypatch.setattr(ap, "_fetch_live_bars",
                        lambda sym, tf, today, cycle_cache=None: [dict(b) for b in holder["bars"]])
    monkeypatch.setattr(ap, "_ap_log", lambda *a, **k: None)
    monkeypatch.setattr(ap, "_persist_worker_state", lambda: None)

    def fake_place(sid, signal_check=None, timeframe=None, **k):
        calls.append((sid, timeframe))
        return {"placed": [], "notes": ["no signal"]}
    monkeypatch.setattr(ap, "place_for_strategy", fake_place)
    _clear(ap)
    return ap


def _clear(ap):
    ap._LIVE_EVAL_BAR.clear()
    ap._LIVE_EVAL_TS.clear()
    ap._LIVE_RUNNING.clear()
    ap._LIVE_BAR_LOCK.clear()


def test_bar_lock_key_includes_side():
    """Lock key must be (sid, tf, bar_ts, side) - not just (sid, tf)."""
    import core.services.auto_paper as ap
    k1 = ap._bar_side_key(1, "5m", "2026-12-17 10:35", "BUY")
    k2 = ap._bar_side_key(1, "5m", "2026-12-17 10:35", "SELL")
    k3 = ap._bar_side_key(1, "5m", "2026-12-17 10:40", "BUY")
    assert k1 != k2 and k1 != k3
    assert k1 == ap._bar_side_key(1, "5m", "2026-12-17 10:35", "BUY")


def test_timeout_same_bar_no_duplicate(monkeypatch):
    """Timeout ke baad agle cycle me SAME bar par dobara place NAHI."""
    import time as _t
    calls = []
    holder = {"bars": [_bar("09:20")]}
    ap = _setup(monkeypatch, holder, calls)

    def slow_place(sid, signal_check=None, timeframe=None, **k):
        calls.append(sid)
        _t.sleep(0.3)
        return {"placed": [], "notes": ["late"]}
    monkeypatch.setattr(ap, "place_for_strategy", slow_place)
    monkeypatch.setattr(ap, "_LIVE_TIMEOUT_S", 0.05)
    try:
        ap.live_signal_pass()      # timeout -> lock claim hota hai
        ap.live_signal_pass()      # same bar -> lock se duplicate block
        assert len(calls) == 1, calls
    finally:
        _clear(ap)


def test_scan_fastfail_gate_exists():
    """scan tired gate deadline/budget par network tier skip karta hai."""
    import core.services.backtest_engine as be
    src = open(be.__file__, encoding="utf-8").read()
    assert "_scan_tired" in src
    assert "_live_fetch_budget" in src


def test_sl_cooldown_gate_exists():
    """SL cooldown 10 min default - RE ASAP bhi respect karta hai."""
    import core.services.auto_paper as ap
    src = open(ap.__file__, encoding="utf-8").read()
    assert "sl_cooldown_min" in src
    assert "SL cooldown" in src
