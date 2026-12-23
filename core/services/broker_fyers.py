import asyncio
import json
import logging
import re
import time
import urllib.parse
from datetime import datetime

import httpx

logger = logging.getLogger(__name__)


class FyersV3Error(Exception):
    pass


def _is_wrong_host(error_msg: str) -> bool:
    """api.fyers.in (v2 host) answers 'Invalid Request, please provide valid
    method' for v3 paths - it means 'wrong host', not 'bad request'."""
    m = str(error_msg or "").lower()
    return "valid method" in m or "invalid request" in m


def _resp_ok(status_code: int, body: dict) -> bool:
    """Fyers v3 success shape = {"s":"ok","code":200,...}; errors carry
    {"s":"error","code":-99/-352,...}. HTTP 200 alone is NOT success here."""
    if not isinstance(body, dict):
        return False
    if status_code != 200:
        return False
    s = str(body.get("s") or "").strip().lower()
    if s:
        return s in ("ok", "success")
    code = body.get("code")
    return code in (200, "200", 0, "0", None)


class FyersV3:
    # v3 REST endpoints live on api-t1.fyers.in (api.fyers.in is the v2 host
    # and answers 'Invalid Request, please provide valid method' for /api/v3/*)
    BASE_URL = "https://api-t1.fyers.in"
    FALLBACK_BASE_URL = "https://api.fyers.in"
    # OAuth 2.0 (v3, current): authcode -> validate-authcode (appIdHash).
    # FIX: token endpoints MUST be api-t1 host (official fyers_apiv3 v3.1.15 uses api-t1 for all v3)
    AUTH_URL = "https://api-t1.fyers.in/api/v3/generate-authcode"
    TOKEN_URL = "https://api-t1.fyers.in/api/v3/validate-authcode"
    REFRESH_URL = "https://api-t1.fyers.in/api/v3/validate-refresh-token"
    # ORDER SAFETY (user rule 15-12): order POST par 3 retries = duplicate
    # order ka khata risk + 3x12s=36s latency (Render 60s edge -> 502).
    # Order sirf EK baar bheja jata hai; fail par clear error, retry caller.
    MAX_RETRIES = 1
    # Fyers App ID format = "<appId>-<appType>" (e.g. ABCDEFGH-100 for web apps).
    # Without the suffix the API answers "invalid clientId" on the login page.
    DEFAULT_APP_TYPE = "100"

    def __init__(
        self,
        app_id: str,
        secret_key: str,
        redirect_uri: str,
        access_token: str = None,
        refresh_token: str = None,
        pin: str = None,
        fy_id: str = None,
        totp_secret: str = None,
    ):
        self.app_id = self.normalize_app_id(app_id)
        self.secret_key = secret_key
        self.redirect_uri = redirect_uri
        self.access_token = access_token
        self.refresh_token = refresh_token
        # Fyers trading PIN = 4 digits (used by validate-refresh-token).
        # Strip spaces/extra chars so a pasted "1234 " still works.
        self.pin = re.sub(r"\D", "", str(pin or ""))
        if self.pin and len(self.pin) != 4:
            logger.warning("Fyers PIN length %d (expected 4 digits)", len(self.pin))
        # Daily headless auto-login creds (refresh API SEBI-disabled hai).
        self.fy_id = str(fy_id or "").strip()
        self.totp_secret = str(totp_secret or "").strip()
        self._auto_login_ts: float = 0
        self._token_expiry: float = 0
        # True when an access token was refreshed mid-flight (caller must persist it)
        self.refreshed: bool = False

    def _auto_login_cfg(self) -> dict:
        return {
            "fy_id": self.fy_id, "totp_secret": self.totp_secret,
            "pin": self.pin, "app_id": self.app_id,
            "secret": self.secret_key, "redirect_uri": self.redirect_uri,
        }

    async def try_auto_login(self) -> bool:
        """Headless login (TOTP+PIN) jab refresh-token available na ho.
        Skipped if creds missing; at most once per 5 min per client."""
        if not (self.fy_id and self.totp_secret and self.pin):
            return False
        try:
            import time as _t
            if _t.time() - getattr(self, "_auto_login_ts", 0) < 300:
                return False
            self._auto_login_ts = _t.time()
            from core.services.fyers_auto_login import auto_login
            r = await auto_login(self._auto_login_cfg())
            if r.get("success") and r.get("access_token"):
                self.access_token = r["access_token"]
                if r.get("refresh_token"):
                    self.refresh_token = r["refresh_token"]
                self._token_expiry = _t.time() + 86400 - 600
                self.refreshed = True
                logger.info("Fyers AUTO-LOGIN succeeded (headless TOTP+PIN)")
                return True
            logger.error("Fyers AUTO-LOGIN failed: %s", str(r.get("error"))[:250])
            return False
        except Exception as e:
            logger.error("Fyers AUTO-LOGIN crash: %s", e, exc_info=True)
            return False

    @classmethod
    def normalize_app_id(cls, app_id: str) -> str:
        """Accept 'ABCDEFGH' or 'ABCDEFGH-100' -> always 'ABCDEFGH-100'.
        Fyers MyAPI dashboard shows the id WITH the appType suffix; users often
        paste only the first part, which the API rejects as 'invalid clientId'."""
        aid = str(app_id or "").strip()
        if not aid:
            return ""
        if re.search(r"-\d+$", aid):
            return aid
        return f"{aid}-{cls.DEFAULT_APP_TYPE}"

    def app_id_hash(self) -> str:
        import hashlib
        return hashlib.sha256(f"{self.app_id}:{self.secret_key}".encode()).hexdigest()

    def _fallback_url(self, path: str) -> str:
        return f"{self.FALLBACK_BASE_URL}{path}"

    def get_auth_url(self) -> str:
        params = {
            "client_id": self.app_id,
            "redirect_uri": self.redirect_uri,
            "response_type": "code",
            "state": "ratrade_login",
        }
        query = urllib.parse.urlencode(params)
        return f"{self.AUTH_URL}?{query}"

    def _egress_modes(self) -> list:
        """Transport modes (proxy-first, direct fallback) - Fyers ko
        WHITELISTED IP dikhane ke liye (order -50 'IP not whitelisted' fix).
        egress_proxy.py configured nahi hai to sirf direct."""
        try:
            from core.services.egress_proxy import httpx_kwargs as _ekw
            kw = _ekw()
            if kw:
                return [("egress-proxy", kw), ("direct", {})]
        except Exception:
            pass
        return [("direct", {})]

    async def generate_token(self, auth_code: str) -> dict:
        import urllib.parse as _up
        auth_code = _up.unquote((auth_code or "").strip())
        payload = {
            "grant_type": "authorization_code",
            "appIdHash": self.app_id_hash(),
            "code": auth_code,
        }
        # Try primary (api-t1) then fallback (api) - Fyers docs mix hosts
        urls = [self.TOKEN_URL, "https://api.fyers.in/api/v3/validate-authcode", "https://api-t1.fyers.in/api/v3/validate-authcode"]
        last_body = {}
        modes = self._egress_modes()
        import core.services.api_rate_limit as _rl_tok
        for mode, egress_kw in modes:
          for url in urls:
            if not await asyncio.to_thread(_rl_tok.acquire, "transaction", 10.0):
                return {"success": False, "data": {}, "error": "Token API rate-limit queue timeout"}
            try:
                logger.info("Fyers token gen via %s %s", mode, url)
                async with httpx.AsyncClient(timeout=30, **egress_kw) as client:
                    resp = await client.post(url, json=payload, headers={"Content-Type": "application/json"})
                try:
                    body = resp.json()
                except Exception:
                    body = {"raw": (resp.text or "")[:500]}
                last_body = body
                if resp.status_code == 200 and body.get("access_token"):
                    self.access_token = body["access_token"]
                    self.refresh_token = body.get("refresh_token")
                    self._token_expiry = time.time() + body.get("expires_in", 86400)
                    logger.info("Fyers token generated successfully (v3 OAuth) via %s", url)
                    return {"success": True, "data": body, "error": ""}
                # invalid auth code is not retryable - but try next host if 400 with method error
                msg = str(body.get("message") or body.get("error") or body)[:300]
                if "method" in msg.lower() and url != urls[-1]:
                    continue
                if body.get("access_token"):
                    return {"success": True, "data": body, "error": ""}
                return {"success": False, "data": body, "error": msg or "Token generation failed (check App ID, Secret, Redirect URI match Fyers app settings). Code single-use, expires in 60s - start fresh OAuth."}
            except httpx.RequestError as exc:
                logger.error("Fyers token generation error %s: %s", url, exc)
                last_body = {"error": str(exc)}
                continue
            finally:
                _rl_tok.release("transaction")
        return {"success": False, "data": last_body, "error": str(last_body.get("message") or last_body.get("error") or last_body)[:300] or "Token generation failed"}

    async def refresh_access_token(self, pin: str = "") -> dict:
        if not self.refresh_token:
            return {"success": False, "data": {}, "error": "No refresh token available — Login with Fyers again"}
        payload = {
            "grant_type": "refresh_token",
            "appIdHash": self.app_id_hash(),
            "refresh_token": self.refresh_token,
        }
        pin = str(pin or self.pin or "").strip()
        if pin:
            payload["pin"] = pin
        modes = self._egress_modes()
        last_err = ""
        import core.services.api_rate_limit as _rl_tok
        for mode, egress_kw in modes:
            if not await asyncio.to_thread(_rl_tok.acquire, "transaction", 10.0):
                return {"success": False, "data": {}, "error": "Token API rate-limit queue timeout"}
            try:
                logger.info("Fyers token refresh via %s", mode)
                async with httpx.AsyncClient(timeout=30, **egress_kw) as client:
                    resp = await client.post(self.REFRESH_URL, json=payload)
                body = resp.json()
                if resp.status_code == 429:
                    _rl_tok.on_429("transaction", resp.headers.get("Retry-After"))
                    return {"success": False, "data": body,
                            "error": "Fyers 429 (Retry-After follow karo)"}
                if resp.status_code == 200 and body.get("access_token"):
                    self.access_token = body["access_token"]
                    self.refresh_token = body.get("refresh_token", self.refresh_token)
                    self._token_expiry = time.time() + body.get("expires_in", 86400)
                    self.refreshed = True
                    logger.info("Fyers token refreshed successfully (via %s)", mode)
                    return {"success": True, "data": body, "error": ""}
                msg = body.get("message", "")
                if "pin" in msg.lower():
                    msg += " (Fyers needs your trading PIN for refresh — else login again)"
                # SEBI/ECN guideline: Fyers ne validate-refresh-token API disable
                # kar di hai -> ye USER-ka-nahi-FYERS-ka status hai. Trading tab
                # tak chalti hai jab tak stored access token valid hai; press
                # Connect/OAuth login karke naya token liya jaa sakta hai.
                _mlow = str(msg).lower()
                if ("sebi" in _mlow or "regulation" in _mlow
                        or "disabled" in _mlow and "refresh" in _mlow):
                    msg = ("Fyers ne refresh-token API band ki hai (SEBI guideline) "
                           "- ye Fyers ka notice hai, app ka fault nahi. "
                           "Trading tab tak chalti rahegi jab tak ye token valid hai; "
                           "token khatam hone par Brokers tab me 'Connect' (OAuth "
                           "login) karke naya token le lena.")
                    return {"success": False, "data": body,
                            "error": msg, "sebi_disabled": True}
                last_err = msg or "Token refresh failed — Login with Fyers again"
                # API-side error (401/4xx) transport nahi hai -> direct try
                # karne se same jawab milega; proxy mode pe hi return.
                if mode == modes[-1][0]:
                    return {"success": False, "data": body, "error": last_err}
                logger.warning("Fyers refresh via %s failed (%s)", mode, last_err)
            except httpx.RequestError as exc:
                last_err = str(exc)
                logger.error("Fyers token refresh error [%s]: %s", mode, exc)
                if mode == modes[-1][0]:
                    return {"success": False, "data": {}, "error": last_err}
            finally:
                _rl_tok.release("transaction")
        return {"success": False, "data": {}, "error": last_err or "Token refresh failed"}

    async def _request(
        self, method: str, path: str, data: dict = None, retries: int = MAX_RETRIES
    ) -> dict:
        if not self.access_token:
            return {"success": False, "data": {}, "error": "No access token. Authenticate first."}

        if self._token_expiry and time.time() > self._token_expiry:
            logger.warning("Fyers access token expired, attempting refresh")
            refresh_result = await self.refresh_access_token()
            if not refresh_result["success"]:
                # refresh-token API SEBI-disabled hai -> headless AUTO-LOGIN
                if await self.try_auto_login():
                    logger.info("Token expired -> AUTO-LOGIN se naya token")
                else:
                    return {
                        "success": False,
                        "data": {},
                        "error": "Token expired, refresh/auto-login dono fail - Brokers me Connect karo.",
                    }

        url = f"{self.BASE_URL}{path}"
        # PROACTIVE RATE LIMIT: sab Fyers REST calls controlled queue se.
        import core.services.api_rate_limit as _rl
        _rl_cat = _rl.category_for(method, path)
        # Fyers v3 auth header: {app_id}:{access_token}
        auth_val = f"{self.app_id}:{self.access_token}" if self.app_id else self.access_token
        headers = {
            "Authorization": auth_val,
            "Content-Type": "application/json",
            "version": "3",
        }
        # Transport: egress proxy FIRST (whitelisted static IP - order -50
        # 'IP not whitelisted' fix), transport fail par direct fallback.
        modes = self._egress_modes()

        # ORDER SAFETY (15-12): order POST ("/orders") ko sirf EK attempt —
        # 3 retries = duplicate broker order ka khata risk. Par GET/quote
        # ke liye 3 attempts chahiye (proxy 407 -> direct fallback).
        _is_order = (method == "POST" and "orders" in str(path))
        # 407/429 = proxy/auth transport failure, broker tak request NAHI gayi
        # -> order POST bhi EK baar direct mode try kar sakta hai (duplicate
        # risk nahi). Baaki failures par ORDER sirf 1 attempt (duplicate se
        # bachao).
        _order_407_retry = False
        _attempts = (2 if (_is_order and len(modes) > 1)
                     else 1 if _is_order else max(retries, len(modes)))
        for attempt in range(1, _attempts + 1):
            _rl_held = False
            try:
                # Queue me wait (per-sec / per-min / per-day + concurrency cap)
                # BEFORE bhejne ke liye - 429 aane se pehle hi frequency kam.
                _rl_ok = await asyncio.to_thread(_rl.acquire, _rl_cat, 12.0)
                if not _rl_ok:
                    return {"success": False, "data": {},
                            "error": "Fyers API rate-limit queue timeout - request nahi bheja; Retry-After ke baad karo",
                            "rejection_type": "rate_limit"}
                _rl_held = True
                mode, egress_kw = modes[min(attempt - 1, len(modes) - 1)]
                logger.info("Fyers %s %s attempt=%d/%d via %s",
                            method, path, attempt, retries, mode)
                # 30s x attempts = 90s+ latak jata tha -> live order request
                # timeout (browser 60s cap par khali order book). 12s per
                # attempt: fast fail + clear reason, retry loop 3 attempts tak.
                async with httpx.AsyncClient(timeout=12, **egress_kw) as client:
                    if method == "GET":
                        resp = await client.get(url, headers=headers)
                    elif method == "POST":
                        resp = await client.post(url, headers=headers, json=data)
                    elif method == "PUT":
                        resp = await client.put(url, headers=headers, json=data)
                    elif method == "DELETE":
                        resp = await client.delete(url, headers=headers)
                    else:
                        raise FyersV3Error(f"Unsupported method: {method}")

                body = resp.json()

                # Egress proxy 407 (auth expire/galat) = TRANSPORT failure,
                # broker ne response nahi diya. Agle mode (direct) par turant
                # retry - sirf GET/quote (order ke liye 1 attempt, duplicate
                # risk). Ye "407 Proxy Authentication Required" wala bug hai.
                if resp.status_code in (407, 429):
                    # 429 = FYERS rate limit -> Retry-After follow karo,
                    # frequency half karo, NO immediate retry (queue se hi
                    # agla request control hoga).
                    _ra = resp.headers.get("Retry-After") or resp.headers.get("retry-after")
                    _rl.on_429(_rl_cat, _ra)
                    if resp.status_code == 407 and mode == "egress-proxy":
                        try:
                            from core.services.egress_proxy import mark_proxy_407
                            mark_proxy_407()   # 30 min direct mode (auto-recover)
                        except Exception:
                            pass
                        _can_retry = (attempt < _attempts and
                                      (not _is_order or not _order_407_retry))
                        if _can_retry:
                            if _is_order:
                                _order_407_retry = True
                            continue
                        _err = "Proxy 407 (auth expire) - direct mode 30 min, retry karo"
                    else:
                        _bmsg = str(body.get("message") or body.get("error") or "")
                        _err = ("Fyers 429 (Too Many Requests) - rate limit hit; "
                                "Retry-After follow karke queue se retry hoga. "
                                + _bmsg[:140])
                    return {"success": False, "data": body, "error": _err,
                            "rejection_type": "rate_limit", "retry_after": _ra}

                if resp.status_code == 401:
                    logger.warning("Fyers token expired or invalid")
                    _old_tok = self.access_token
                    refresh_result = await self.refresh_access_token()
                    if not refresh_result["success"]:
                        # SEBI-blocked refresh -> headless AUTO-LOGIN
                        await self.try_auto_login()
                    # Sirf tab retry jab token BADLA ho (refresh/auto-login
                    # safal) - warna dead token se 401 infinite-loop hota.
                    if self.access_token and self.access_token != _old_tok:
                        # Fyers v3 header must stay "<app_id>:<access_token>"
                        headers["Authorization"] = (
                            f"{self.app_id}:{self.access_token}"
                            if self.app_id else self.access_token
                        )
                        continue
                    return {
                        "success": False,
                        "data": body,
                        "error": ("Token expired. Auto-login fail - "
                                  "Brokers me Connect (OAuth) karo."),
                    }

                if not _resp_ok(resp.status_code, body):
                    error_msg = body.get("message", body.get("error", str(body)))
                    # Wrong host answers 'Invalid Request, please provide valid
                    # method' for v3 paths (api.fyers.in vs api-t1.fyers.in).
                    if _is_wrong_host(error_msg) and url != self._fallback_url(path):
                        logger.warning("Fyers %s: host mismatch, retrying %s",
                                       path, self._fallback_url(path))
                        url = self._fallback_url(path)
                        continue
                    logger.error(
                        "Fyers %s %s returned %d: %s",
                        method, path, resp.status_code, error_msg,
                    )
                    if (not _is_order and attempt < _attempts and
                            resp.status_code >= 500):
                        await asyncio.sleep(2 ** attempt)
                        continue
                    if _is_order and resp.status_code >= 500 and attempt == 1 and len(modes) > 1:
                        # 5xx se pehle order broker tak gayi ho sakti hai ->
                        # POST dobara nahi (duplicate risk). Direct sirf
                        # 407/429 par (upar), yahan nahi.
                        return {"success": False, "data": body,
                                "error": error_msg}
                    return {"success": False, "data": body, "error": error_msg}

                logger.info("Fyers %s %s succeeded", method, path)
                return {"success": True, "data": body, "error": ""}

            except httpx.TimeoutException:
                logger.warning("Fyers %s %s timed out attempt=%d via %s",
                               method, path, attempt, mode)
                # Proxy mode par timeout = proxy dead/slow -> 30 min direct
                # mode (auto-recover). Ye 407 ke alawa dusra failure mode hai.
                if mode == "egress-proxy":
                    try:
                        from core.services.egress_proxy import mark_proxy_407
                        mark_proxy_407()
                    except Exception:
                        pass
                if _is_order:
                    # POST timeout par DOBARA nahi bhejte - order broker tak
                    # gayi ho sakti thi (duplicate order ka risk). User ko
                    # order book check karke manually retry karna chahiye.
                    return {"success": False, "data": {},
                            "error": "Fyers order request timed out - order book check karo, phir manually retry"}
                if attempt < _attempts:
                    await asyncio.sleep(2 ** attempt)
                    continue
                return {
                    "success": False,
                    "data": {},
                    "error": f"Request timed out after {retries} attempts",
                }
            except httpx.RequestError as exc:
                logger.error("Fyers %s %s request error: %s", method, path, exc)
                if _is_order:
                    # Transport error par bhi POST retry nahi (duplicate risk)
                    return {"success": False, "data": {}, "error": str(exc)}
                if attempt < retries:
                    await asyncio.sleep(2 ** attempt)
                    continue
                return {"success": False, "data": {}, "error": str(exc)}
            finally:
                if _rl_held:
                    _rl.release(_rl_cat)

        return {"success": False, "data": {}, "error": "Max retries exceeded"}

    @staticmethod
    def _round_tick(px: float) -> float:
        try:
            return round(round(float(px) / 0.05) * 0.05, 2)
        except Exception:
            return 0.0

    async def place_order(
        self,
        symbol: str,
        transaction_type: str,
        quantity: int,
        order_type: str = "MARKET",
        price: float = 0,
        exchange: str = "NSE",
        validity: str = "DAY",
        stop_loss: float = 0,
        take_profit: float = 0,
    ) -> dict:
        """REAL order to Fyers v3. STRICT spec (user-confirmed):
        - type: 1 = LIMIT, 2 = MARKET, 3 = SL, 4 = SL-M (pehle INVERTED tha -
          MARKET ko 1 bhej rahe the -> Fyers usse LIMIT samajhta tha
          limitPrice=0 par -> order broker me rest/reject, kabhi execute nahi)
        - side: 1 = BUY, -1 = SELL (strict int)
        - qty: strict int, lot-size multiple (caller ki zimmedari), >= 1
        - stop_loss/take_profit: entry se OFFSET points (Fyers spec), absolute price NAHI
        - Poori response (code + message) error me detail-log hoti hai taaki
          order rejection ka ASLI reason turant dikhe."""
        fy_order_type_map = {
            "LIMIT": 1,
            # Fyers Web ka "LTP" order = Limit @ current LTP. API v3 me alag
            # LTP code nahi: type 2 (Market MPP) ko limitPrice>0 bhejne par
            # Fyers "limitPrice does not match: 0" reject karta hai, aur
            # limitPrice=0 par MPP ~10% protection band lagti hai. Isliye
            # "LTP" -> type 1 (Limit) + exact fresh LTP (tie highest parity).
            "LTP": 1,
            "MARKET": 2,
            "SL": 3,
            "SL-M": 4,
        }
        try:
            qty_i = int(quantity)
        except Exception:
            return {"success": False, "data": {}, "error": f"Invalid qty: {quantity!r} (int hona chahiye)"}
        if qty_i < 1:
            return {"success": False, "data": {}, "error": f"Invalid qty: {qty_i} (< 1)"}
        _ot = str(order_type or "MARKET").upper()
        _txn = str(transaction_type or "BUY").upper()
        # Exchange tick-size rounding (₹0.05) - fresh LTP ko exact tick par
        # bhejo, koi buffer / absolute SL-TP level nahi.
        _px = round(round(float(price or 0) / 0.05) * 0.05, 2)
        try:
            _sl = float(stop_loss or 0)
        except Exception:
            _sl = 0.0
        try:
            _tp = float(take_profit or 0)
        except Exception:
            _tp = 0.0
        if _ot in ("LIMIT", "LTP") and _px <= 0:
            return {"success": False, "data": {},
                    "error": f"{_ot} order ke liye fresh LTP > 0 chahiye (stale/cached price par order nahi)"}
        payload = {
            "symbol": symbol,
            "qty": qty_i,
            "type": int(fy_order_type_map.get(_ot, 2)),
            "side": 1 if _txn == "BUY" else -1,
            "productType": "INTRADAY",
            "limitPrice": _px if _ot in ("LIMIT", "LTP") else 0,
            "stopPrice": 0,
            "validity": str(validity or "DAY").upper(),
            "stopLoss": self._round_tick(_sl) if _sl > 0 else 0,
            "takeProfit": self._round_tick(_tp) if _tp > 0 else 0,
            "disclosedQty": 0,
            "offlineOrder": False,
        }
        # Fyers SDK spec: stopLoss/takeProfit = OFFSET from entry price,
        # legType 1 = points (2 = % of entry). Caller absolute level ki
        # jagah offset bhejta hai (routes/broker._tpsl_offsets). SL/TP
        # na ho to legType mat bhejo (purana payload bilkul same).
        if _sl > 0 or _tp > 0:
            payload["legType"] = 1
        logger.info("EXEC LIVE mode=LIVE order_type=%s limitPrice=%.2f symbol=%s qty=%s",
                    _ot, _px, symbol, qty_i)
        logger.info("Fyers place_order payload: %s", json.dumps(payload))
        try:
            result = await self._request("POST", "/api/v3/orders/sync", data=payload)
        except Exception as e:
            # API call crash (network/loop) - exact reason log + return, phir
            # kabhi "silent no-order" na lage.
            logger.error("Fyers place_order CRASH %s: %s", symbol, e, exc_info=True)
            return {"success": False, "data": {}, "error": f"Fyers place_order crashed: {str(e)[:200]}"}
        if result["success"]:
            _d = result.get("data") or {}
            result["data"] = {"order_id": _d.get("id", ""), "raw": _d}
            logger.info("Fyers order SENT: %s -> order_id=%s", symbol, _d.get("id", ""))
        else:
            # Poora broker response log (code/message jaise -300, margin,
            # invalid symbol) - rejection ka real reason yahan dikhega.
            _body = result.get("data") or {}
            try:
                from core.services.execution_price import classify_rejection
                _rtype = classify_rejection(result.get("error") or _body)
            except Exception:
                _rtype = "other"
            result["rejection_type"] = _rtype
            result["rejection_price"] = _px
            logger.error(
                "LIVE REJECT type=%s mode=LIVE order_type=%s limitPrice=%.2f %s %s qty=%s: status_msg=%r | code=%s | body=%s",
                _rtype, _ot, _px, _txn, symbol, qty_i,
                str(result.get("error") or "")[:300],
                _body.get("code"), json.dumps(_body)[:500],
            )
        return result

    async def modify_order(
        self, order_id: str, quantity: int = None, price: float = None
    ) -> dict:
        payload = {"id": order_id}
        if quantity is not None:
            payload["qty"] = quantity
        if price is not None:
            payload["limitPrice"] = price
        return await self._request("PUT", "/api/v3/orders/sync", data=payload)

    async def cancel_order(self, order_id: str) -> dict:
        return await self._request("DELETE", "/api/v3/orders/sync", data={"id": order_id})

    async def get_positions(self) -> dict:
        return await self._request("GET", "/api/v3/positions")

    async def get_order_book(self) -> dict:
        """Order book (live orders + fills). Used to verify the real fill
        price after placing an order (averagePrice)."""
        return await self._request("GET", "/api/v3/orders")

    async def get_holdings(self) -> dict:
        return await self._request("GET", "/api/v3/holdings")

    async def get_funds(self) -> dict:
        return await self._request("GET", "/api/v3/funds")

    @staticmethod
    def _pick_fund(data, *keys):
        """Tolerant fund-field picker (Fyers funds payload shape varies)."""
        for k in keys:
            if isinstance(data, dict) and data.get(k) is not None:
                return data.get(k)
        return None

    @staticmethod
    def _parse_funds(res) -> dict:
        """Fyers v3 /api/v3/funds payload -> {available_margin, total_balance}.

        ACTUAL shape (verified live 11-Nov-2026):
            data.fund_limit = [{id, title, equityAmount, commodityAmount}]
            titles: "Total Balance", "Utilized Amount", "Clear Balance",
                    "Available Balance", "Limit at start of the day", ...
        Older/other shapes bhi handle hote hain (dict of numeric fields, ya
        list of {title, value}).
        """
        out = {"available_margin": None, "total_balance": None}
        data = (res or {}).get("data") if isinstance(res, dict) else None
        if data is None:
            data = res if isinstance(res, dict) else {}
        # Case 1: dict of numeric fields
        if isinstance(data, dict):
            out["available_margin"] = FyersV3._pick_fund(
                data, "avail_margin", "available_margin", "availMargin",
                "margin_available", "available_balance", "available")
            out["total_balance"] = FyersV3._pick_fund(
                data, "total_balance", "totalBalance", "balance",
                "net_balance", "total")
        # Case 2: Fyers v3 ACTUAL shape - data.fund_limit = [{id,title,
        #        equityAmount, commodityAmount}].
        _fl = data.get("fund_limit") if isinstance(data, dict) else None
        if isinstance(_fl, list):
            for item in _fl:
                try:
                    title = str(item.get("title") or "").strip().lower()
                    if not title:
                        continue
                    _val = 0.0
                    for _v in (item.get("equityAmount"), item.get("commodityAmount")):
                        try:
                            if _v is not None:
                                _val += float(_v)
                        except Exception:
                            continue
                    if "available" in title and ("balance" in title or "margin" in title):
                        out["available_margin"] = _val
                    elif "total balance" in title or title == "total":
                        out["total_balance"] = _val
                except Exception:
                    continue
        # Case 3: list of {title, value}
        if isinstance(data, list):
            for item in data:
                try:
                    title = str(item.get("title") or item.get("name") or "").lower()
                    val = item.get("value")
                    if val is None:
                        continue
                    if "margin" in title and "available" in title:
                        out["available_margin"] = val
                    elif "available" in title and "margin" not in title:
                        out["available_margin"] = val
                    elif "total" in title and ("balance" in title or "value" in title):
                        out["total_balance"] = val
                except Exception:
                    continue
        for _f in ("available_margin", "total_balance"):
            try:
                if out[_f] is not None:
                    out[_f] = float(out[_f])
            except Exception:
                out[_f] = None
        return out

    async def get_available_margin(self) -> dict:
        """Funds + available margin (REAL MONEY pre-flight ke liye).

        Returns {available_margin, total_balance, ok, raw}.
        """
        out = {"available_margin": None, "total_balance": None,
               "ok": False, "raw": {}}
        try:
            res = await self.get_funds()
        except Exception as e:
            out["error"] = str(e)[:180]
            return out
        out["raw"] = res if isinstance(res, dict) else {}
        parsed = self._parse_funds(out["raw"])
        out["available_margin"] = parsed.get("available_margin")
        out["total_balance"] = parsed.get("total_balance")
        out["ok"] = out["available_margin"] is not None
        return out

    async def get_profile(self) -> dict:
        """Cheap read-only call used to verify a token for real (readiness
        ping) - a stored token alone does not mean 'connected'."""
        return await self._request("GET", "/api/v3/profile")

    async def validate(self) -> dict:
        """True/False with reason: token alive or not."""
        if not self.access_token:
            return {"success": False, "error": "No access token. OAuth login required."}
        prof = await self.get_profile()
        if prof.get("success"):
            data = prof.get("data") or {}
            name = data.get("display_name") or data.get("name") or ""
            return {"success": True, "error": "", "detail": f"token valid ({name})" if name else "token valid"}
        return {"success": False, "error": str(prof.get("error") or "token invalid")[:200]}

    async def get_option_chain(self, symbol: str, expiry: str) -> dict:
        return await self._request(
            "GET", f"/option-chain?symbol={symbol}&expiry={expiry}"
        )
