"""Multi-timeframe data pipeline: 1m base se 5m/15m resample + missing-date gap detect.

User demand: 1m, 5m, 15m, Daily sab timeframes ka data bina gap ke cache ho,
aur intraday strategy EOD bhavcopy par na chale.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("DB_PATH", os.path.join("data", "ratrade.db"))


def _bar(t, o, h, l, c, v=10):
    return {"trade_date": "2026-12-07", "bar_time": t,
            "open_price": o, "high_price": h, "low_price": l,
            "close_price": c, "volume": v}


def test_resample_1m_to_5m_ohlcv():
    from core.services.intraday_option_store import resample_bars
    bars = [_bar("09:15", 100, 103, 99, 102),
            _bar("09:16", 102, 105, 101, 104),
            _bar("09:17", 104, 104, 98, 99),
            _bar("09:18", 99, 101, 97, 100),
            _bar("09:19", 100, 102, 99, 101),
            _bar("09:20", 101, 106, 100, 105)]
    out = resample_bars(bars, 5)
    assert len(out) == 2, out
    b0 = out[0]
    assert b0["bar_time"] == "09:15", b0
    assert b0["open_price"] == 100 and b0["close_price"] == 101, b0
    assert b0["high_price"] == 105 and b0["low_price"] == 97, b0
    assert b0["volume"] == 50, b0
    assert out[1]["bar_time"] == "09:20" and out[1]["close_price"] == 105, out


def test_resample_15m_and_daily_tf_strings():
    from core.services.intraday_option_store import resample_bars
    bars = [_bar(f"{9+i//12:02d}:{(15+i*5)%60:02d}", 100 + i, 101 + i, 99 + i, 100 + i)
            for i in range(20)]
    out15 = resample_bars(bars, 15)
    assert out15, out15
    # har bucket 15-min grid par shuru hota hai aur unique hai
    assert all(int(b["bar_time"].split(":")[1]) % 15 == 0 for b in out15), out15
    assert len(out15) == len({(b["trade_date"], b["bar_time"]) for b in out15})
    # volume aggregate exactly barabar (koi bar na khoya)
    assert sum(b["volume"] for b in out15) == sum(b["volume"] for b in bars)


def test_resample_skips_invalid_bars():
    from core.services.intraday_option_store import resample_bars
    bars = [_bar("09:15", 0, 0, 0, 0), _bar("09:16", 100, 105, 99, 104)]
    out = resample_bars(bars, 5)
    assert len(out) == 1 and out[0]["open_price"] == 100, out


def test_missing_dates_detects_gap(monkeypatch):
    import core.services.intraday_cache as ic
    import core.services.intraday_option_store as ios
    have = [{"trade_date": "2026-12-04", "bar_time": "09:15"},
            {"trade_date": "2026-12-07", "bar_time": "09:15"}]
    monkeypatch.setattr(ic, "get_cached_bars",
                        lambda sym, tf, s, e: have)
    miss = ios.missing_dates("NIFTY", "5m", "2026-12-04", "2026-12-08")
    # 04 (Fri, cached), 07 (Mon, cached), 08 (Tue, missing)
    assert miss == ["2026-12-08"], miss


def test_sync_source_is_intraday_store_for_intraday_tf():
    """Intraday TF par engine stored 5m option store select karta hai jab data
    ho (EOD bhavcopy nahi)."""
    root = os.path.join(os.path.dirname(__file__), "..")
    src = open(os.path.join(root, "routes", "strategy_builder.py"),
               encoding="utf-8").read()
    assert "_stored_5m_on = int((_store_cov(_sym, 30) or {}).get(\"stored\") or 0) > 0" in src
    assert "engine._stored_5m = _stored_5m_on" in src
