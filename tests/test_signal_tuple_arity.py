"""Regression: paper-trade signal gate must ALWAYS return a 4-tuple.

place_for_strategy unpacks `_fired, _why, _sig_strike, _sig_price = ...`.
Several error paths in `_intraday_signal` used to `return None, "msg"`
(2-tuple) -> `not enough values to unpack (expected 4, got 2)` -> every
paper order on those strategies was silently skipped ("live signal-check
crash"). `_today_signal` had the same bug on its outer-exception path.
"""
import json

import core.services.auto_paper as ap
import core.services.backtest_engine as be
import core.services.scanner as scanner_mod


def _leg():
    return {"option_type": "CE", "transaction": "BUY", "strike_selection": "atm", "lots": 1}


def _strategy(legs):
    return {"id": 1, "name": "x", "symbol": "NIFTY",
            "legs": json.dumps(legs), "indicators": "[]",
            "risk_management": "{}", "advanced_options": "{}", "timeframe": "15m"}


def test_intraday_signal_engine_failure_returns_4tuple(monkeypatch):
    # real leg + enough fresh bars so we reach BacktestEngine.run
    def boom(*a, **k):
        raise RuntimeError("boom")
    monkeypatch.setattr(be.BacktestEngine, "run", boom)
    monkeypatch.setattr(ap, "_INTRA_CACHE", {})
    import core.services.live_candle_builder as lcb
    monkeypatch.setattr(lcb, "get_bars", lambda sym, tf: [])

    class FakeScanner:
        def _fetch_intraday_bars(self, sym, tf):
            import datetime
            base = datetime.datetime.now() - datetime.timedelta(minutes=15 * 40)
            return [{"time": (base + datetime.timedelta(minutes=15 * i)).strftime("%Y-%m-%d %H:%M"),
                     "open": 100, "high": 101, "low": 99, "close": 100, "volume": 1000}
                    for i in range(40)]

    monkeypatch.setattr(scanner_mod, "OptionScanner", FakeScanner)

    res = ap._intraday_signal(1, _strategy([_leg()]), "2026-12-02")
    assert isinstance(res, tuple) and len(res) == 4, res
    # exactly what place_for_strategy does
    _fired, _why, _sig_strike, _sig_price = res


def test_intraday_signal_outer_exception_returns_4tuple(monkeypatch):
    # force an unexpected error inside the body -> outer catch must still
    # return a 4-tuple (it returned 2-tuple before).
    monkeypatch.setattr(ap, "_js", None, raising=False)
    s = _strategy([_leg()])
    s["advanced_options"] = None  # json.loads(None) would raise inside; must not leak
    # break the symbol read path hard
    class BadDict(dict):
        def get(self, *a, **k):
            raise RuntimeError("kaboom")
    res = ap._intraday_signal(1, BadDict(s), "2026-12-02")
    assert isinstance(res, tuple) and len(res) == 4, res


def test_today_signal_outer_exception_returns_4tuple():
    class BadDict(dict):
        def get(self, *a, **k):
            raise RuntimeError("kaboom")
    res = ap._today_signal(1, BadDict(_strategy([_leg()])), "2026-12-02")
    assert isinstance(res, tuple) and len(res) == 4, res
    _fires, _why, _sig_strike, _sig_price = res
