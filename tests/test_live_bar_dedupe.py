"""Live-worker bar dedupe (phase-free fix):

Purana gate `bar_close_ready` sirf bar-close ke 1-45s window me True hota
tha. Live-worker har 60s par uth-ta hai, isliye worker ki phase 46-59s par
pad jaye to kisi 5m bar par evaluate hi nahi hota tha aur intraday paper
entry miss hoti thi. Ab rule: naya closed bar -> ek baar evaluate,
wahi bar -> waiting (dedupe), timeout -> mark nahi (agle wake par retry).
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("DB_PATH", os.path.join("data", "ratrade.db"))

SID = 999001
ROW = {"id": SID, "name": "t-live-dedupe", "symbol": "NIFTY",
       "timeframe": "5m", "advanced_options": '{"timeframe": "5m"}',
       "status": "active"}


def _setup(monkeypatch, bars_holder, calls):
    import core.services.auto_paper as ap
    import core.services.live_candle_builder as lcb
    from core.models.database import Database

    db = Database.get_instance()
    monkeypatch.setattr(db, "fetch_all", lambda q, p=None: [ROW])
    monkeypatch.setattr(lcb, "get_bars",
                        lambda sym, tf, max_bars=120: list(bars_holder["bars"]))
    monkeypatch.setattr(ap, "_ap_log", lambda *a, **k: None)
    monkeypatch.setattr(ap, "_persist_worker_state", lambda: None)

    def fake_place(sid, signal_check=None, timeframe=None, **k):
        calls.append((sid, timeframe))
        return {"placed": [], "notes": ["no signal"]}

    monkeypatch.setattr(ap, "place_for_strategy", fake_place)
    ap._LIVE_EVAL_BAR.pop((SID, "5m"), None)
    return ap


def _bar(hhmm):
    return {"trade_date": "2026-12-07", "bar_time": hhmm,
            "open_price": 26000, "high_price": 26010, "low_price": 25990,
            "close_price": 26005, "volume": 100}


def test_same_bar_evaluated_once_new_bar_reevaluates(monkeypatch):
    calls = []
    holder = {"bars": [_bar("09:15"), _bar("09:20")]}
    ap = _setup(monkeypatch, holder, calls)
    try:
        ap.live_signal_pass()
        assert len(calls) == 1, calls          # naya bar -> evaluate
        ap.live_signal_pass()
        assert len(calls) == 1, calls          # wahi bar -> waiting (dedupe)
        holder["bars"] = [_bar("09:20"), _bar("09:25")]
        ap.live_signal_pass()
        assert len(calls) == 2, calls          # naya bar -> phir evaluate
        ap.live_signal_pass()
        assert len(calls) == 2, calls
    finally:
        ap._LIVE_EVAL_BAR.pop((SID, "5m"), None)


def test_no_builder_bars_falls_back_to_evaluate(monkeypatch):
    """Builder khaali (cold cache) ho to gate skip: _intraday_signal khud
    persisted/scanner bars lata hai, isliye evaluate attempt hona chahiye."""
    calls = []
    holder = {"bars": []}
    ap = _setup(monkeypatch, holder, calls)
    try:
        ap.live_signal_pass()
        assert len(calls) == 1, calls
    finally:
        ap._LIVE_EVAL_BAR.pop((SID, "5m"), None)


def test_timeout_bar_not_marked_retries_next_pass(monkeypatch):
    """Timeout par bar 'evaluated' mark NAHI hota - agle wake par
    wahi bar dobara try hota hai (cold fetch warm ho gaya hoga)."""
    import time as _t
    import core.services.auto_paper as ap
    calls = []
    holder = {"bars": [_bar("09:20")]}

    def slow_place(sid, signal_check=None, timeframe=None, **k):
        calls.append(sid)
        _t.sleep(6)
        return {"placed": [], "notes": ["late"]}

    ap2 = _setup(monkeypatch, holder, [])
    monkeypatch.setattr(ap2, "place_for_strategy", slow_place)
    monkeypatch.setattr(ap, "_LIVE_TIMEOUT_S", 0.5)
    try:
        ap.live_signal_pass()
        assert ap._LIVE_EVAL_BAR.get((SID, "5m")) is None
        assert len(calls) >= 1
    finally:
        ap._LIVE_EVAL_BAR.pop((SID, "5m"), None)
