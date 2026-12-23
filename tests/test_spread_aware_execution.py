"""Spread/depth-aware execution: BUY=Ask+tick, SELL=Bid-tick, fallback half-spread."""
from core.services.execution_price import FreshPrice, round_tick


def test_buy_uses_ask_plus_one_tick():
    q = FreshPrice(100.0, "fyers_ws", 1, "NIFTY", 25000, "CE", "2026-12-29",
                   bid=99.8, ask=100.3)
    assert q.spread == 0.5
    assert q.execution_price("BUY") == 100.35
    assert q.execution_price("SELL") == 99.75


def test_fallback_half_spread_when_book_missing():
    q = FreshPrice(100.0, "fyers_ws", 1, "NIFTY", 25000, "CE", "2026-12-29")
    assert q.spread == 0.0
    # default half-spread = max(0.05, 0.25%) = 0.25 + 1 tick
    assert q.execution_price("BUY") == 100.3
    assert q.execution_price("SELL") == 99.7


def test_junk_wide_spread_ignored():
    q = FreshPrice(100.0, "fyers_ws", 1, "NIFTY", 25000, "CE", "2026-12-29",
                   bid=90.0, ask=115.0)
    assert q.spread == 0.0
    assert q.ask == 0.0 and q.bid == 0.0


def test_tick_rounding():
    assert round_tick(100.37) == 100.35
    assert round_tick(100.38) == 100.4
