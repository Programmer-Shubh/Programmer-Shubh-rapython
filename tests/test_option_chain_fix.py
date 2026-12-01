"""Option chain cloud fix: NSE chain via egress proxy + ATM±10 row cap.

On Render (cloud) the direct NSE chain was skipped -> slow per-contract
model lookups (158 strikes) timed out. Fix: proxy-aware NSE fetch + limit
rows to ATM ± 10 (21 rows). Local NSE path unchanged.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("DB_PATH", os.path.join("data", "ratrade.db"))


def test_live_chain_returns_bounded_rows():
    from routes.option_chain import get_live_chain
    r = get_live_chain("NIFTY")
    rows = r.get("rows") or []
    assert rows, ("no rows returned", r.get("error"))
    # ATM ± 10 => at most 21 strikes
    assert len(rows) <= 21, len(rows)
    # Every row has a strike and a premium on at least one side
    for row in rows:
        assert row.get("strike") is not None
        assert (row.get("ce_ltp") or 0) > 0 or (row.get("pe_ltp") or 0) > 0


def test_nse_fetch_uses_proxy_when_configured(monkeypatch):
    """free_data.fetch_nse_option_chain routes through egress proxy on cloud."""
    import core.services.free_data as fd

    class _Resp:
        status_code = 200
        def json(self):
            return {"records": {"data": [], "underlyingValue": 25000}}

    called = {"proxy": False}

    import core.services.egress_proxy as ep
    monkeypatch.setattr(ep, "cfg", lambda: {"configured": True})
    def _sreq(method, url, **kw):
        called["proxy"] = True
        return _Resp()
    monkeypatch.setattr(ep, "sync_request", _sreq)

    fd._NSE_CHAIN_CACHE.update({"ts": 0.0, "data": {}})
    fd._NSE_CHAIN_FAIL.clear()
    fd.fetch_nse_option_chain("NIFTY")
    assert called["proxy"], "egress proxy was not used for NSE chain on cloud"
