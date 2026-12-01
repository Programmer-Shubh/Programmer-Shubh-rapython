"""Dec 01 2026 platform fixes: symbol normalization, worker User Log, % change.

Bug classes covered:
- 'NIFTYPE-sell' / 'ra nifty option pe sell' name-derived symbols must become NIFTY
- auto-paper User Log ring buffer records per-strategy cycle status
- WS tick % change is computed vs baseline, never a hardcoded 0
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("DB_PATH", os.path.join("data", "ratrade.db"))


def test_normalize_symbol():
    from utils.helpers import normalize_symbol as n
    assert n("NIFTYPE-sell") == "NIFTY"
    assert n("ra nifty option pe sell") == "NIFTY"
    assert n("NIFTY") == "NIFTY"
    assert n("BANKNIFTY") == "BANKNIFTY"
    assert n("bank nifty ce buy") == "BANKNIFTY"
    assert n("FINNIFTY") == "FINNIFTY"
    assert n("MIDCPNIFTY") == "MIDCPNIFTY"
    assert n("SENSEX") == "SENSEX"
    assert n("RELIANCE") == "RELIANCE"
    assert n("") == "" and n("garbageXYZ") == ""


def test_user_log_ring_buffer():
    import core.services.auto_paper as ap
    n0 = len(ap._STATE["log"])
    ap._ap_log(999, "t-strat", "daily", "skipped", "no signal")
    ap._ap_log(999, "t-strat", "live", "order placed", "1 trade(s): 42")
    log = ap._STATE["log"]
    assert len(log) >= n0 + 2
    assert log[-2]["status"] == "skipped" and log[-2]["message"] == "no signal"
    assert log[-1]["status"] == "order placed" and "42" in log[-1]["message"]
    from core.services.auto_paper import worker_state
    assert "log" in worker_state()


def test_ws_change_pct_real_value():
    from core.services.fast_exit import _WS_BASE, _ws_change_pct
    _WS_BASE.pop("_TESTIDX", None)
    _ws_change_pct("_TESTIDX", 25000.0)   # seed baseline
    chg = _ws_change_pct("_TESTIDX", 25250.0)  # +1% over baseline
    assert chg > 0.5, chg
