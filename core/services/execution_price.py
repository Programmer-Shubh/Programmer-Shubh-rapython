"""ONE fresh, spread/depth-aware execution price authority for PAPER + LIVE.

User rule:
  * Real-time spread + depth (Fyers WS tick / direct /data/quotes) se order
    rejection aur slippage bachao.
  * BUY  = best ASK (+ 1 tick marketable buffer), ya Ask na mile to
           LTP + half-spread (+ 1 tick).
  * SELL = best BID  (- 1 tick marketable buffer), ya Bid na mile to
           LTP - half-spread (- 1 tick).
  * Fyers MARKET (type 2) par MPP protection band (~10-20% options) lagti hai
    aur limitPrice>0 reject hota hai -> marketable LIMIT (type 1) hi safest.
  * 429/timeout ya junk depth par order ABORT - stale/cache/model price nahi.

Same signal ke paper + live legs ek hi quote snapshot (3s) use karte hain.
"""
import asyncio
import concurrent.futures as _cf
import logging
import time

logger = logging.getLogger(__name__)
TICK_SIZE = 0.05
BUFFER_TICKS = 1          # top-of-book par marketable (1 tick = ₹0.05)
MAX_SPREAD_PCT = 0.05     # 5% se zyada spread = junk/illiquid -> abort
_SIGNAL_LTP = {}          # key -> (ts, FreshPrice)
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
    """Fresh LTP + top-of-book (bid/ask/depth) + derived execution price."""

    def __init__(self, ltp, source, ts, symbol="", strike=0.0,
                 option_type="", expiry="", bid=0.0, ask=0.0, depth=None):
        self.ltp = round_tick(ltp)
        self.source = str(source or "none")
        self.ts = float(ts or time.time())
        self.symbol = str(symbol or "").upper()
        self.strike = float(strike or 0)
        self.option_type = str(option_type or "").upper()
        self.expiry = str(expiry or "")[:10]
        self.bid = round_tick(bid)
        self.ask = round_tick(ask)
        self.depth = depth if isinstance(depth, dict) else None
        self.spread = 0.0
        self.half_spread = 0.0
        if self.ltp > 0 and (self.bid > 0 or self.ask > 0):
            # Junk/crossed book (wide spread / crossed bid-ask) -> top-of-book
            # bhejna risky; LTP ± half-spread fallback par chalte hain.
            _ok = (self.bid > 0 and self.ask > 0 and self.ask >= self.bid
                   and self.bid <= self.ltp * 1.05
                   and self.ask <= self.ltp * (1 + MAX_SPREAD_PCT))
            if _ok:
                self.spread = round(self.ask - self.bid, 2)
                self.half_spread = round(self.spread / 2.0, 2)
            else:
                self.bid = 0.0
                self.ask = 0.0

    def execution_price(self, side: str, buffer_ticks: int = BUFFER_TICKS) -> float:
        """BUY = Ask (+1 tick) / SELL = Bid (-1 tick); fallback LTP ± half-spread."""
        buy = str(side or "BUY").upper().startswith("B")
        if self.ltp <= 0:
            return 0.0
        if buy:
            if self.ask > 0:
                px = self.ask + buffer_ticks * TICK_SIZE
            else:
                _hs = self.half_spread if self.half_spread > 0 else max(
                    TICK_SIZE, round(self.ltp * 0.0025, 2))
                px = self.ltp + _hs + buffer_ticks * TICK_SIZE
        else:
            if self.bid > 0:
                px = self.bid - buffer_ticks * TICK_SIZE
            else:
                _hs = self.half_spread if self.half_spread > 0 else max(
                    TICK_SIZE, round(self.ltp * 0.0025, 2))
                px = self.ltp - _hs - buffer_ticks * TICK_SIZE
        return round_tick(max(TICK_SIZE, px))

    def as_dict(self):
        return {
            "fetched_ltp": self.ltp,
            "bid": self.bid,
            "ask": self.ask,
            "spread": self.spread,
            "half_spread": self.half_spread,
            "depth": self.depth,
            "ltp_source": self.source,
            "quote_time": self.ts,
            "age_ms": int((time.time() - self.ts) * 1000),
            "symbol": self.symbol,
            "strike": self.strike,
            "option_type": self.option_type,
            "expiry": self.expiry,
        }


def _direct_quote(symbol, strike, option_type, expiry_ymd=""):
    """One bounded direct Fyers /data/quotes call -> (node_dict, source, fs)."""
    try:
        from core.services.contract_pricer import (
            _fyers_auth, _fyers_quotes_raw, _fy_quote_rows)
        from core.services.symbol_resolver import _fyers_symbol
        app_id, token = _fyers_auth()
        if not app_id or not token:
            return {}, "no_token", ""
        fs = _fyers_symbol(symbol, str(expiry_ymd or "")[:10],
                           float(strike), str(option_type).upper())
        body = _fyers_quotes_raw(fs, app_id, token)
        node = _fy_quote_rows(body).get(fs) or {}
        if float(node.get("lp", 0) or 0) <= 0:
            return {}, "quote_unavailable_or_429", fs
        return node, "fyers-quote", fs
    except Exception as e:
        return {}, f"quote_error:{str(e)[:60]}", ""


def _node_to_fresh(node, source, ts, symbol, strike, option_type, expiry):
    """Convert a Fyers quote node (lp/bid/ask/depth) into FreshPrice."""
    def _num(keys):
        for k in keys:
            try:
                v = float(node.get(k) or 0)
                if v > 0:
                    return v
            except Exception:
                pass
        return 0.0

    ltp = _num(("lp", "ltp", "lastPrice", "last_price"))
    bid = _num(("bid", "bid_price", "bidPrice", "bestBid"))
    ask = _num(("ask", "ask_price", "askPrice", "bestAsk"))
    return FreshPrice(ltp, source, ts, symbol, strike, option_type, expiry,
                      bid=bid, ask=ask, depth=node.get("depth"))


def resolve_fresh_quote(symbol, strike, option_type, expiry_ymd="",
                        max_age=10.0, allow_direct=True):
    """Fresh spread-aware quote (WS tick first, then direct Fyers quote).

    Returns FreshPrice or None (caller must ABORT). No cache/model/stale.
    """
    symbol = str(symbol or "").upper()
    option_type = "CE" if str(option_type or "CE").upper().startswith("C") else "PE"
    strike = float(strike or 0)
    exp = str(expiry_ymd or "")[:10]
    now = time.time()
    try:
        from core.services.contract_pricer import ws_quote_for
        qm = ws_quote_for(symbol, [(strike, option_type)], exp)
        q = qm.get((strike, option_type))
        if q and float(q.get("ltp") or 0) > 0:
            return _node_to_fresh(q, "fyers_ws", now,
                                  symbol, strike, option_type, exp)
    except Exception:
        pass
    if not allow_direct:
        return None
    try:
        try:
            asyncio.get_running_loop()
            _ex = _cf.ThreadPoolExecutor(max_workers=1)
            try:
                node, src, _fs = _ex.submit(
                    _direct_quote, symbol, strike, option_type, exp).result(timeout=6.0)
            finally:
                _ex.shutdown(wait=False, cancel_futures=True)
        except RuntimeError:
            node, src, _fs = _direct_quote(symbol, strike, option_type, exp)
        if node:
            return _node_to_fresh(node, src, time.time(),
                                  symbol, strike, option_type, exp)
        logger.warning("FRESH QUOTE UNAVAILABLE %s %s%s %s (%s) - abort",
                       symbol, strike, option_type, exp, src)
    except Exception as e:
        logger.warning("FRESH QUOTE ERROR %s %s%s: %s", symbol, strike, option_type, e)
    return None


def resolve_fresh_ltp(symbol, strike, option_type, expiry_ymd="",
                      max_age=10.0, allow_direct=True):
    """Backward-compatible wrapper returning FreshPrice (now spread-aware)."""
    return resolve_fresh_quote(symbol, strike, option_type, expiry_ymd,
                               max_age=max_age, allow_direct=allow_direct)


def signal_ltp(symbol, strike, option_type, expiry_ymd="", ttl=_SIGNAL_TTL):
    """One fresh spread-aware quote shared by PAPER + LIVE of this signal."""
    key = (str(symbol or "").upper(), float(strike or 0),
           str(option_type or "").upper(), str(expiry_ymd or "")[:10])
    hit = _SIGNAL_LTP.get(key)
    if hit and (time.time() - float(hit[0])) < ttl and hit[1] and hit[1].ltp > 0:
        return hit[1]
    fp = resolve_fresh_quote(*key)
    if fp:
        _SIGNAL_LTP[key] = (time.time(), fp)
    return fp


signal_quote = signal_ltp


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
