"""Saved strategy end_date: backtest range kabhi future na jaye (user rule
15-12: 'kisi bhi saved strategy me end_date ki samasya na dikhe').

Strategy validity/expiry future ho sakti hai (滚动), par backtest ko future
dates par chalane se data-coverage warnings aur 0-trade results aate the
(4 strategies ka end_date 22/24/29 Dec tha, aaj 15 Dec, data 14 Dec tak).
"""
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("DB_PATH", os.path.join("data", "ratrade.db"))

from routes.strategies import _clamp_backtest_dates


def _yesterday():
    ist = dt.timezone(dt.timedelta(hours=5, minutes=30))
    return (dt.datetime.now(ist).date() - dt.timedelta(days=1)).strftime("%Y-%m-%d")


def test_future_end_clamped_to_yesterday():
    y = _yesterday()
    s, e = _clamp_backtest_dates("2026-11-11", "2026-12-29")   # future
    assert e == y, (s, e)
    assert s == "2026-11-11"


def test_past_end_kept():
    s, e = _clamp_backtest_dates("2026-11-01", "2026-12-10")
    assert e == "2026-12-10" and s == "2026-11-01"


def test_invalid_range_gets_default_start():
    y = _yesterday()
    s, e = _clamp_backtest_dates("", "")
    assert e == y
    assert (dt.datetime.strptime(e, "%Y-%m-%d").date()
            - dt.datetime.strptime(s, "%Y-%m-%d").date()).days == 20
    # start >= end -> reset to end-20
    s2, e2 = _clamp_backtest_dates("2026-12-20", "2026-12-14")
    assert e2 <= y and s2 < e2
