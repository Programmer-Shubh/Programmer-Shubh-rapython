"""Regression tests for the execution-upgrade spec (Dec 2026)."""
import json

import core.services.auto_paper as ap
import core.services.backtest_engine as be
import core.services.live_candle_builder as lcb
from routes.strategies import data_source_badge
from utils.helpers import dynamic_trail_config, next_trailing_sl


def test_dynamic_tsl_config_and_state_machine():
    cfg = dynamic_trail_config({"fixed_sl_pts": "15", "trail_trigger_pts": 20,
                                "trail_step_pts": 10, "daily_stop_loss": 1500})
    assert cfg == (15.0, 20.0, 10.0)
    # BUY: entry 100, initial SL 85; best 120 -> +20 triggers BE, +30 -> 110.
    sl, fav, armed = next_trailing_sl(100, 120, True, 85, 20, 10)
    assert armed and sl == 110.0 and fav >= 20
    # SELL: entry 100, initial SL 115; best 70 -> +30 -> 80, never widens.
    sl2, fav2, armed2 = next_trailing_sl(100, 70, False, 115, 20, 10)
    assert armed2 and sl2 == 80.0 and fav2 == 30
    # Previously trailed stop is never given back (no widening).
    sl3, _, armed3 = next_trailing_sl(100, 72, False, 115, 20, 10, active_sl=80)
    assert armed3 and sl3 == 80.0
    # No trigger -> initial stop, not armed.
    sl4, _, armed4 = next_trailing_sl(100, 110, True, 85, 20, 10)
    assert not armed4 and sl4 == 85


def test_unpriceable_exit_never_leaves_dangling_entry():
    eng = be.BacktestEngine(is_live=False)
    entries = [{"strike": 25000, "price": 100, "quantity": 75, "total_cost": 100.0,
                "legs": [{"option_type": "CE"}]}]
    exits = []
    eng._close_position(entries, exits, entries[0], None, "intraday", "2026-12-03", 75, "buy")
    assert len(entries) == 1 and len(exits) == 1
    assert exits[-1]["pnl"] == 0.0 and exits[-1]["prem_src"] == "no_data"
    assert exits[-1]["reason"] == "unpriceable"


def test_live_candle_builder_hides_forming_bar(monkeypatch):
    _today = lcb._ist_now().strftime("%Y-%m-%d")
    bars = [
        {"trade_date": _today, "bar_time": "00:00", "open_price": 1,
         "high_price": 2, "low_price": 1, "close_price": 2, "volume": 1},
        {"trade_date": _today, "bar_time": "23:55", "open_price": 9,
         "high_price": 9, "low_price": 9, "close_price": 9, "volume": 1},
    ]
    monkeypatch.setattr(lcb, "_BARS", {("NIFTY", "5m"): bars})
    got = lcb.get_bars("NIFTY", "5m")
    assert len(got) == 1 and got[0]["bar_time"] == "00:00"
    assert lcb.bar_close_ready("5m") in (True, False)  # pure helper, no crash


def test_empty_timeout_error_is_diagnosable(monkeypatch):
    """concurrent.futures.TimeoutError has empty str(); User Log must not
    show just 'engine timeout/fail: -'."""
    import concurrent.futures as cf
    ap._INTRA_CACHE.clear()
    monkeypatch.setattr(ap, "_INTRA_CACHE", {})
    monkeypatch.setattr("core.services.backtest_engine.BacktestEngine.run",
                        lambda *a, **k: (_ for _ in ()).throw(cf.TimeoutError()))
    import core.services.live_candle_builder as _lcb
    bars = [{"trade_date": "2026-12-03", "bar_time": f"{9 + i // 12:02d}:{(i % 12) * 5:02d}",
             "open_price": 100, "high_price": 101, "low_price": 99, "close_price": 100,
             "volume": 10} for i in range(40)]
    monkeypatch.setattr(_lcb, "get_bars", lambda sym, tf, **k: bars)
    s = {"id": 7, "symbol": "NIFTY",
         "legs": json.dumps([{"option_type": "CE", "transaction": "buy", "lots": 1}]),
         "indicators": "[]", "risk_management": "{}",
         "advanced_options": json.dumps({"trade_mode": "intraday", "timeframe": "5m"})}
    fired, note, _, _ = ap._intraday_signal(7, s, "2026-12-03")
    assert fired is None
    assert "engine timeout/fail after" in note and "TimeoutError" in note


def test_need_more_than_unlimited_normalization():
    assert ap._norm_need_more_than("unlimited") == -1
    assert ap._norm_need_more_than("UNLIMITED") == -1
    assert ap._norm_need_more_than(-1) == -1
    assert ap._norm_need_more_than(None) == -1
    assert ap._norm_need_more_than("garbage") == 0  # fail-closed, not unlimited
    assert ap._norm_need_more_than(3) == 3


def test_max_trades_per_day_unlimited_normalization():
    from utils.helpers import norm_max_trades_per_day as n
    assert n("-unlimited") == -1
    assert n("unlimited") == -1
    assert n("UNLIMITED") == -1
    assert n(-1) == -1
    assert n(None) == -1
    assert n("", -1) == -1
    assert n(0) == 0          # explicit zero-trades stays 0, not unlimited
    assert n(5) == 5
    assert n("garbage", -1) == -1  # garbage -> unlimited default, not 0


def test_stored_5m_badge():
    assert data_source_badge({"data_source": "stored_5m_option"}) == "5M INTRADAY • 30D STORED"


def test_intraday_signal_note_reports_signal_and_entry_clocks(monkeypatch):
    """Next-candle audit: a fired signal note carries both T-close and T+1 time."""
    captured = {}

    def _fake(*a, **k):
        return {"trade_list": [{"entry_date": "2026-12-02", "entry_time": "09:35",
                                "strike": 25000, "entry_price": 100.0,
                                "option_type": "CE", "position": "BUY"}]}

    monkeypatch.setattr(ap, "_INTRA_CACHE", {})
    monkeypatch.setattr("core.services.backtest_engine.BacktestEngine.run", _fake)
    import core.services.live_candle_builder as _lcb
    bars = [{"trade_date": "2026-12-02", "bar_time": f"{9 + i // 12:02d}:{(i % 12) * 5:02d}",
             "open_price": 100, "high_price": 101, "low_price": 99, "close_price": 100,
             "volume": 100} for i in range(40)]
    monkeypatch.setattr(_lcb, "get_bars", lambda sym, tf, **k: bars)
    s = {"id": 1, "symbol": "NIFTY",
         "legs": json.dumps([{"option_type": "CE", "transaction": "buy", "lots": 1}]),
         "indicators": "[]", "risk_management": "{}",
         "advanced_options": json.dumps({"trade_mode": "intraday", "timeframe": "5m"})}
    fired, note, _, _ = ap._intraday_signal(1, s, "2026-12-02")
    if fired:
        assert "signal T-close" in note and "entry T+1 open" in note
