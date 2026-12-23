"""Proactive Fyers API rate-limit gate: queue caps, concurrency, Retry-After."""
import core.services.api_rate_limit as rl


def test_category_routing():
    assert rl.category_for("GET", "/data/quotes?symbols=NSE:NIFTY") == "data"
    assert rl.category_for("GET", "/api/v3/history") == "data"
    assert rl.category_for("POST", "/api/v3/orders/sync") == "transaction"
    assert rl.category_for("GET", "/api/v3/margins") == "transaction"


def test_proactive_sec_cap_and_retry_after():
    b = rl.DATA
    old = (b.per_sec, b.min_cap, b.per_day, b.max_conc, b.cooldown_until, b.r429)
    try:
        b.per_sec = 2
        b.min_cap = 30
        b.per_day = 3000
        b.max_conc = 2
        b.cooldown_until = 0.0
        assert b.acquire(timeout=0.2) is True
        assert b.acquire(timeout=0.2) is True
        # 3rd within same second must wait (timeout -> False, never sent)
        assert b.acquire(timeout=0.05) is False
        b.release(); b.release()
        b.on_429("12")
        st = b.stats()
        assert st["r429"] >= 1
        assert st["cooldown_s"] >= 11.0
        assert st["min_cap"] == 15
        assert b.acquire(timeout=0.05) is False
    finally:
        (b.per_sec, b.min_cap, b.per_day, b.max_conc, b.cooldown_until, b.r429) = old
        try:
            b._sem.release()
        except Exception:
            pass
