"""Open Positions ko WS tick se real-time update: tick ka LTP TradeModel ke
premium cache me likha jaye (wahi key jo /api/trades/open/fast padhta hai).
Pehle price hamesha entry par atka dikhta tha (₹0.00 P&L).
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("DB_PATH", os.path.join("data", "ratrade.db"))


def test_tick_updates_premium_cache_with_matching_key():
    from core.services.fast_exit import _cache_tick_premium
    from core.models.trade_model import TradeModel
    trade = {"id": 471, "symbol": "NIFTY", "option_type": "PE",
             "strike_price": 25850, "expiry_date": "2026-12-15"}
    key = "NIFTY_PE_25850.0_2026-12-15"
    TradeModel._last_premiums.pop(key, None)
    try:
        assert _cache_tick_premium(trade, 112.35) is True
        assert TradeModel._last_premiums[key] == 112.35
        # open/fast jis key se padhta hai wahi key hai
        assert key == (f"{trade['symbol']}_{trade['option_type']}_"
                       f"{float(trade['strike_price'])}_{trade['expiry_date']}")
    finally:
        TradeModel._last_premiums.pop(key, None)


def test_tick_zero_or_bad_is_ignored():
    from core.services.fast_exit import _cache_tick_premium
    assert _cache_tick_premium({"symbol": "NIFTY", "option_type": "PE",
                                "strike_price": 25850,
                                "expiry_date": "2026-12-15"}, 0) is False
    assert _cache_tick_premium({}, 100) is False
