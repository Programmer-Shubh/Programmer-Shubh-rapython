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


def test_timeframe_resolver_single_source():
    """resolve_timeframe must be the single source of truth — prefer adv,
    then row, canonicalize daily->1d, NO silent 15m fallback."""
    from utils.helpers import resolve_timeframe as rt, is_intraday_timeframe as iit
    assert rt({"timeframe": "5m"}, "15m") == "5m"
    assert rt({}, "5m") == "5m"
    assert rt({"timeframe": "daily"}, "") == "1d"
    assert rt({"timeframe": "1D"}, "") == "1d"
    assert rt({}, "") == "5m"  # default only when both missing
    assert iit("5m") is True and iit("1d") is False
    assert rt({"timeframe": "15m"}, "5m") == "15m"  # adv wins over row


def test_parse_symbol_legs_structured():
    from utils.helpers import parse_symbol_legs as pl, normalize_symbol as n
    # BANKEX glued form now normalized
    assert n("BANKEXCE-buy") == "BANKEX"
    assert pl("BANKNIFTYCE-sell") == {"symbol": "BANKNIFTY", "option_type": "CE", "side": "sell"}
    assert pl("NIFTYPE-sell") == {"symbol": "NIFTY", "option_type": "PE", "side": "sell"}
    assert pl("SENSEXCE-buy") == {"symbol": "SENSEX", "option_type": "CE", "side": "buy"}
    # stock + CE + side
    assert n("RELIANCECE-sell") == "RELIANCE"


def test_worker_state_persistence_functions_exist():
    import core.services.auto_paper as ap
    for fn in ("_persist_worker_state", "_load_worker_state"):
        assert hasattr(ap, fn), fn
    # log entries now carry timeframe/order detail
    ap._ap_log(0, "t", "test", "skipped", "no signal", timeframe="5m")
    last = ap._STATE["log"][-1]
    assert last["timeframe"] == "5m" and "order" in last


def test_morning_rehydrate_wired():
    import os
    p = os.path.join(os.path.dirname(__file__), "..", "main.py")
    with open(p, encoding="utf-8") as f:
        s = f.read()
    assert "morning_rehydrate" in s
    assert "normalize_saved_symbols" in open(
        os.path.join(os.path.dirname(__file__), "..", "core", "services", "morning_rehydrate.py"),
        encoding="utf-8").read()


def test_recent_trades_stale_while_revalidate():
    """Recent Trades section must survive mobile 10-min cache expiry: stale
    cache painted immediately, persistent summary cache, 2-min refresh, and
    repaint on visibilitychange."""
    p = os.path.join(os.path.dirname(__file__), "..", "static", "index.html")
    with open(p, encoding="utf-8") as f:
        s = f.read()
    assert "_getTTLCache('dashHistCache',true)" in s, "stale history cache not painted"
    assert "_getTTLCache('dashSummCache',true)" in s, "persistent summary cache missing"
    assert "_setTTLCache('dashSummCache',summHtml)" in s, "summary not persisted"
    assert "},120000);}catch(e){}" in s, "2-min history refresh missing"
    assert "loadDashHistory();" in s, "history repaint missing"
