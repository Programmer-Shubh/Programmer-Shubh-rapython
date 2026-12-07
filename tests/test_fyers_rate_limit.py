"""Fyers 429 handling: global cooldown se lagatar retry band hoti hai.

Lagatar 429 par retry karne se Fyers limit badhti hai aur 3 bar cross hone
par account din bhar block ho jata hai. Ab: 429 -> shared cooldown, us
dauran koi Fyers call nahi (cached/DB data se kaam chalta hai).
"""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


def _fresh(monkeypatch):
    from core.services.fyers_data import FyersHistoryData as F
    monkeypatch.setattr(F, "_COOLDOWN_UNTIL", 0.0)
    monkeypatch.setattr(F, "_COOLDOWN_LEN", 60.0)
    monkeypatch.setattr(F, "_MIN_GAP", 0.0)
    fd = F("APP-100", "token")
    return F, fd


def test_429_trips_cooldown_and_stops_calls(monkeypatch):
    F, fd = _fresh(monkeypatch)
    calls = {"n": 0}

    def fake_native(payload):
        calls["n"] += 1
        return {"s": "error", "code": "429", "message": "rate limit"}

    monkeypatch.setattr(fd, "_native_history", fake_native)
    monkeypatch.setattr(fd, "_sdk_history",
                        lambda payload: {"s": "error", "message": "rate limit"})
    r = fd.history("NSE:NIFTY50-INDEX", "2026-11-01", "2026-12-01", "5", retries=3)
    assert r.get("s") == "error", r
    assert F.cooldown_remaining() > 0, "429 ke baad cooldown set hona chahiye"
    _after_first = calls["n"]
    assert _after_first <= 2, calls      # retry loop chhota (2 attempts)
    # Cooldown ke dauran: koi network call nahi
    r2 = fd.history("NSE:NIFTY50-INDEX", "2026-11-01", "2026-12-01", "5", retries=3)
    assert r2.get("s") == "error" and "cooldown" in str(r2.get("message"))
    assert calls["n"] == _after_first, calls


def test_success_resets_cooldown(monkeypatch):
    F, fd = _fresh(monkeypatch)
    monkeypatch.setattr(fd, "_native_history",
                        lambda payload: {"s": "ok", "candles": [[1, 1, 1, 1, 1, 0]]})
    F._COOLDOWN_UNTIL = time.time() - 1  # expired cooldown
    r = fd.history("NSE:NIFTY50-INDEX", "2026-11-01", "2026-12-01", "5", retries=1)
    assert r.get("s") == "ok", r
    assert F.cooldown_remaining() == 0.0
