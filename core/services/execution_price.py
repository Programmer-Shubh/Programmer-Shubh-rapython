"""ONE fresh-LTP authority for PAPER and LIVE execution.

User rule: order place karte waqt FRESH LTP (Fyers WebSocket tick ya direct
Fyers quote) - koi stale cache, DB close ya model premium nahi. 429/timeout
hone par order ABORT (safe fallback), kabhi purane tick par fill nahi.

Same signal ke paper + live legs ek hi tick par land karein isliye
``signal_ltp`` ek chhota (3s) in-memory snapshot rakhta hai.
"""
import asyncio
import concurrent.futures as _cf
import logging
import time

logger = logging.getLogger(__name__)
TICK_SIZE = 0.05
_SIGNAL_LTP = {}       # key -> (ts, FreshPrice)
_SIGNAL_TTL = 3.0


def round_tick(px: float, symbol: str = "") -> float:
    """Exchange tick-size rounding (NFO/BSE options = ₹0.05)."""
    try:
        v = float(px or 0)
        if v <= 0:
            return 0.0
        return round(round(v / TICK_SIZE) * TICK_SIZE, 2)
    except Exception:
        return 0.0


class FreshPrice:
    def __init__(self, ltp, source, ts, symbol="", strike=0.0,
                 option_type="", expiry=""):
        self.ltp = round_tick(ltp)
        self.source = str(source or "none")
        self.ts = float(ts or time.time())
        self.symbol = str(symbol or "").upper()
        self.strike = float(strike or 0)
        self.option_type = str(option_type or "").upper()
        self.expiry = str(expiry or "")[:10]

    def as_dict(self):
        return {
            "fetched_ltp": self.ltp,
            "ltp_source": self.source,
            "quote_time": self.ts,
            "age_ms": int((time.time() - self.ts) * 1000),
            "symbol": self.symbol,
            "strike": self.strike,
            "option_type": self.option_type,
            "expiry": self.expiry,
        }


def _direct_quote(symbol, strike, option_type, expiry_ymd=""):
    """One bounded direct Fyers /data/quotes call. (0, reason, fyers_symbol)."""
    try:
        from core.services.contract_pricer import (
            _fyers_auth, _fyers_quotes_raw, _fy_quote_rows)
        from core.services.symbol_resolver import _fyers_symbol
        app_id, token = _fyers_auth()
        if not app_id or not token:
            return 0.0, "no_token", ""
        fs = _fyers_symbol(symbol, str(expiry_ymd or "")[:10],
                           float(strike), str(option_type).upper())
        body = _fyers_quotes_raw(fs, app_id, token)
        node = _fy_quote_rows(body).get(fs) or {}
        px = float(node.get("lp", 0) or 0)
        if px <= 0:
            return 0.0, "quote_unavailable_or_429", fs
        return px, "fyers-quote", fs
    except Exception as e:
        return 0.0, f"quote_error:{str(e)[:60]}", ""


def resolve_fresh_ltp(symbol, strike, option_type, expiry_ymd="",
                      max_age=10.0, allow_direct=True):
    """Return FreshPrice or None if no FRESH LTP (caller must ABORT).

    Priority:
      1) Fyers Data Socket tick (REST quota-free, real-time)
      2) Direct Fyers /data/quotes (bounded 6s)
    No _PRICE_CACHE / DB close / model premium / order-book fallback.
    """
    symbol = str(symbol or "").upper()
    option_type = "CE" if str(option_type or "CE").upper().startswith("C") else "PE"
    strike = float(strike or 0)
    exp = str(expiry_ymd or "")[:10]
    now = time.time()
    try:
        from core.services.contract_pricer import ws_ltp_for
        m = ws_ltp_for(symbol, [(strike, option_type)], exp)
        px = float(m.get((strike, option_type), 0) or 0)
        if px > 0:
            return FreshPrice(px, "fyers_ws", now, symbol, strike, option_type, exp)
    except Exception:
        pass
    if not allow_direct:
        return None
    try:
        try:
            asyncio.get_running_loop()
            _ex = _cf.ThreadPoolExecutor(max_workers=1)
            try:
                px, src, _fs = _ex.submit(
                    _direct_quote, symbol, strike, option_type, exp).result(timeout=6.0)
            finally:
                _ex.shutdown(wait=False, cancel_futures=True)
        except RuntimeError:
            px, src, _fs = _direct_quote(symbol, strike, option_type, exp)
        if px > 0:
            return FreshPrice(px, src, time.time(), symbol, strike, option_type, exp)
        logger.warning("FRESH LTP UNAVAILABLE %s %s%s %s (%s) - abort",
                       symbol, strike, option_type, exp, src)
    except Exception as e:
        logger.warning("FRESH LTP ERROR %s %s%s: %s", symbol, strike, option_type, e)
    return None


def signal_ltp(symbol, strike, option_type, expiry_ymd="", ttl=_SIGNAL_TTL):
    """One fresh tick shared by PAPER + LIVE legs of the same signal."""
    key = (str(symbol or "").upper(), float(strike or 0),
           str(option_type or "").upper(), str(expiry_ymd or "")[:10])
    hit = _SIGNAL_LTP.get(key)
    if hit and (time.time() - float(hit[0])) < ttl and hit[1] and hit[1].ltp > 0:
        return hit[1]
    fp = resolve_fresh_ltp(*key)
    if fp:
        _SIGNAL_LTP[key] = (time.time(), fp)
    return fp


def classify_rejection(message) -> str:
    """Broker rejection category for logs/UI (margin vs price vs quota)."""
    m = str(message or "").lower()
    if "margin" in m or "shortfall" in m or "funds" in m:
        return "margin"
    if "429" in m or "rate limit" in m or "5,000" in m or "1015" in m:
        return "rate_limit"
    if "407" in m or "proxy" in m:
        return "proxy"
    if "token" in m or "auth" in m or "401" in m:
        return "auth"
    if "price" in m or "limitprice" in m or "tick" in m or "bitprice" in m:
        return "price"
    if "invalid" in m or "not whitelisted" in m:
        return "symbol_or_ip"
    return "other"
