"""Fyers API v3 broker automation - Historical Data (OHLC candles).

Automated auth (Client ID + Access Token) + /data/history candles,
raw list -> pandas DataFrame, epoch -> readable IST datetime, basic
error-handling + rate-limit safety.

Symbols: 'NSE:NIFTY50-INDEX', 'NSE:SBIN-EQ', NFO options 'NSE:SBIN24500CE'
Docs: Fyers API v3 fyers-apiv3 SDK (SessionModel + FyersModel.history).
"""
import json

import pandas as pd


def generate_access_token(client_id: str, secret_key: str, redirect_uri: str,
                          auth_code: str) -> dict:
    """Automation auth setup: authorization_code -> access_token (+ refresh).
    auth_code = login URL se mila ?auth_code=..."""
    from fyers_apiv3 import fyersModel
    session = fyersModel.SessionModel(
        client_id=client_id, secret_key=secret_key, redirect_uri=redirect_uri,
        response_type="code", grant_type="authorization_code")
    session.auth_code = auth_code
    resp = session.generate_token()
    if not resp or ((resp or {}).get("s") not in ("ok", "success")):
        return {"success": False, "error": str((resp or {}).get("message") or resp)[:200]}
    return {"success": True,
            "access_token": resp.get("access_token", ""),
            "refresh_token": resp.get("refresh_token", "")}


class FyersHistoryData:
    """Historical OHLC candles -> pandas DataFrame (IST datetime index)."""

    RESOLUTIONS = ("1", "2", "3", "5", "10", "15", "20", "30", "60",
                   "120", "240", "D", "1D", "1W", "1M")
    # Fyers Standard plan: 5 req/sec + 50 req/min. 0.25s sirf per-sec limit
    # dekhta tha - minute limit cross hone par 429 (aur repeated 429 par din
    # bhar block) milta tha. 1.3s gap = ~46 req/min, dono limits ke andar.
    _MIN_GAP = 1.3
    # GLOBAL 429 COOLDOWN (shared by every instance/thread): Fyers par lagatar
    # retry karne se limit badhti hai aur 3 bar cross hone par account DIN
    # BHAR block ho jata hai. 429 milte hi thodi der Fyers ko chhedna band -
    # cached/DB data se kaam chalta rahe. Har naye 429 par cooldown double
    # (max 15 min), safal call par reset.
    _COOLDOWN_UNTIL = 0.0
    _COOLDOWN_LEN = 60.0
    _COOLDOWN_MAX = 900.0
    # v3 data host (the SDK's base URL changed between versions and the old
    # one 404s -> use the documented endpoint directly).
    HISTORY_URL = "https://api-t1.fyers.in/data/history"

    @classmethod
    def cooldown_remaining(cls) -> float:
        import time as _t
        return max(0.0, float(cls._COOLDOWN_UNTIL) - _t.time())

    @classmethod
    def _trip_cooldown(cls):
        import time as _t
        cls._COOLDOWN_UNTIL = _t.time() + float(cls._COOLDOWN_LEN)
        cls._COOLDOWN_LEN = min(float(cls._COOLDOWN_MAX), float(cls._COOLDOWN_LEN) * 2)

    @classmethod
    def _reset_cooldown(cls):
        cls._COOLDOWN_UNTIL = 0.0
        cls._COOLDOWN_LEN = 60.0

    def __init__(self, client_id: str, access_token: str, log_path: str = ""):
        self.client_id = (client_id or "").strip()
        self.access_token = (access_token or "").strip()
        self.log_path = log_path
        self._last_call = 0.0
        self._fy = None

    @property
    def fy(self):
        if self._fy is None:
            from fyers_apiv3 import fyersModel
            self._fy = fyersModel.FyersModel(
                client_id=self.client_id, token=self.access_token,
                is_async=False, log_path=self.log_path)
        return self._fy

    # ---------- rate limit ----------
    def _throttle(self):
        import time
        gap = time.time() - self._last_call
        if gap < self._MIN_GAP:
            time.sleep(self._MIN_GAP - gap)
        self._last_call = time.time()

    # ---------- validation ----------
    @staticmethod
    def _validate(symbol, range_from, range_to, resolution):
        sym = (symbol or "").strip().upper()
        if ":" not in sym:
            return "Symbol 'EXCHANGE:NAME' format me do (jaise 'NSE:NIFTY50-INDEX' ya 'NSE:SBIN-EQ')"
        if not range_from or not range_to:
            return "range_from aur range_to chahiye (YYYY-MM-DD)"
        try:
            import datetime as _dt
            d1 = _dt.datetime.strptime(str(range_from), "%Y-%m-%d")
            d2 = _dt.datetime.strptime(str(range_to), "%Y-%m-%d")
            if d1 > d2:
                return "range_from range_to se pehle hona chahiye"
            if (d2 - d1).days > 720:
                return "Ek saath max ~720 din (resolution D par chhote chhunks me rakho)"
        except ValueError:
            return "Dates 'YYYY-MM-DD' format me do"
        res = str(resolution or "D").upper()
        if res.endswith("D") and res not in ("D", "1D"):
            res = res[1:]
        if res not in [r for r in FyersHistoryData.RESOLUTIONS]:
            return f"resolution in {FyersHistoryData.RESOLUTIONS} me do (got '{resolution}')"
        return ""

    # ---------- main ----------
    _HTTP_TIMEOUT = 8   # per-transport cap: 30s x kai transports = minute-long hang

    def _native_history(self, payload: dict) -> dict:
        """Bounded v3 data-host call.

        DIRECT pehle (quotes isi host par direct chalte hain), proxy sirf
        network-fail par. Har transport par 8s cap: pehle proxy 30s + direct
        30s + SDK milakar ek call minute se zyada latak sakti thi - sync aur
        live worker dono isi me phanste the. `_net` marker network-fail batata
        hai taaki caller SDK/retry se aur na wait kare."""
        try:
            import requests as _rq
        except Exception:
            _rq = None
        if not (self.client_id and self.access_token):
            return {"s": "error", "message": "client id / access token missing"}
        headers = {
            "Authorization": f"{self.client_id}:{self.access_token}",
            "Content-Type": "application/json",
            "version": "3",
        }
        _last = {"s": "error", "message": "no route", "_net": True}

        def _from_resp(_r):
            if getattr(_r, "status_code", 0) == 200:
                try:
                    body = _r.json() or {}
                except Exception:
                    body = None
                if isinstance(body, dict):
                    if body.get("candles") is not None:
                        return {"s": "ok", "code": 200, "message": "", **body}
                    return body
                return {"s": "error", "message": "non-JSON response"}
            return {"s": "error", "code": getattr(_r, "status_code", 0),
                    "message": (getattr(_r, "text", "") or "")[:200]}

        # 1) DIRECT (fast path - same host jahan quotes direct chalte hain)
        if _rq is not None:
            try:
                _r = _rq.get(self.HISTORY_URL, params=payload, headers=headers,
                             timeout=self._HTTP_TIMEOUT)
                _last = _from_resp(_r)
                if _last.get("s") == "ok" or _last.get("code"):
                    return _last      # HTTP jawab mil gaya - proxy/SDK ki zaroorat nahi
            except Exception as e:
                _last = {"s": "error", "_net": True,
                         "message": f"direct: {str(e)[:120]}"}
        # 2) Static-IP egress proxy (sirf network-fail par)
        try:
            from core.services import egress_proxy as _eg
            _r = _eg.sync_request("GET", self.HISTORY_URL, headers=headers,
                                  params=payload, timeout=self._HTTP_TIMEOUT)
            if _r is not None:
                _last = _from_resp(_r)
                return _last
        except Exception as e:
            _last = {"s": "error", "_net": True,
                     "message": f"proxy: {str(e)[:120]}"}
        return _last

    def _sdk_history(self, payload: dict) -> dict:
        resp = self.fy.history(data=payload)
        if isinstance(resp, dict) and resp.get("candles") is not None:
            return {"s": "ok", **resp}
        return resp if isinstance(resp, dict) else {"s": "error", "message": str(resp)[:150]}

    def history(self, symbol: str, range_from: str, range_to: str,
                resolution: str = "D", retries: int = 3) -> dict:
        """Raw API call + error mapping. Success: {'s':'ok','candles':[[ts,o,h,l,c,v],...],...}"""
        err = self._validate(symbol, range_from, range_to, resolution)
        if err:
            return {"s": "error", "message": err}
        payload = {"symbol": symbol.strip().upper(),
                   "resolution": str(resolution or "D").upper(),
                   "date_format": 1,  # 1 = YYYY-MM-DD input allowed
                   "range_from": str(range_from)[:10],
                   "range_to": str(range_to)[:10],
                   "cont_flag": "1"}
        import time
        last_err = ""
        if self.cooldown_remaining() > 0:
            # Cooldown active: Fyers ko mat chhedo (warna block aur lamba).
            return {"s": "error", "code": "429",
                    "message": (f"rate-limit cooldown {int(self.cooldown_remaining())}s - "
                                "cached/DB data se kaam chalta rahega; thodi der baad retry")}
        for attempt in range(1, max(1, retries) + 1):
            self._throttle()
            resp = self._native_history(payload)
            if not resp.get("s") == "ok":
                # An invalid symbol will NOT succeed via the SDK either, and
                # retrying it just burns the Fyers rate budget + triggers 429.
                if "invalid symbol" in str(resp.get("message") or "").lower():
                    return {"s": "error", "code": str(resp.get("code") or "-300"),
                            "message": str(resp.get("message") or "Invalid symbol provided")[:200]}
                # SDK fallback SIRF 404 (base URL mismatch) par. SDK apna
                # timeout khud rakhta hai - 429/403/network par use call karna
                # sirf minute-long hang tha (502 gateway tak).
                if str(resp.get("code") or "") == "404":
                    try:
                        alt = self._sdk_history(payload)
                        if isinstance(alt, dict) and alt.get("s") == "ok":
                            resp = alt
                    except Exception as e:
                        resp = {"s": "error", "message": f"SDK error: {str(e)[:150]}"}
            if resp.get("s") == "ok":
                self._reset_cooldown()
                return resp
            code = str(resp.get("code", "") or "")
            if code == "429" or "rate" in str(resp.get("message", "")).lower():
                self._trip_cooldown()
                # Koi retry/sleep nahi: global cooldown khud hi sab callers ko
                # fail-fast kar deta hai. Pehle yahan 4-8s sleep + dobara call
                # hoti thi -> request 60s+ ho jati thi (Render 502).
                return {"s": "error", "code": "429",
                        "message": (f"429 rate-limit (cooldown "
                                    f"{int(self.cooldown_remaining())}s) - "
                                    "thodi der baad retry")}
            if code == "411" or "invalid" in str(resp.get("message", "")).lower() and "token" in str(resp.get("message", "")).lower():
                return {"s": "error", "code": code,
                        "message": "Access token invalid/expired - Refresh Tokens dabao (Brokers page)"}
            if resp.get("_net"):
                # Network timeout/reset: wahi request dobara bhejna sirf
                # aur time khaata hai (Fyers limit bhi nahi khulti).
                return {"s": "error", "code": "", "_net": True,
                        "message": str(resp.get("message") or "network fail")[:200]}
            # Sirf 429 retry hota hai (upar handle); baaki har error terminal
            # hai. Pehle non-JSON 200/HTML block page 3 baar retry hota tha
            # (har attempt ~24s) -> 60s+ hang -> Render 502.
            return {"s": "error", "code": code,
                    "message": str(resp.get("message") or json.dumps(resp)[:200])}
        return {"s": "error", "message": last_err[:200]}

    @staticmethod
    def to_dataframe(resp: dict) -> pd.DataFrame:
        """Raw candles -> pandas DataFrame, epoch -> readable IST datetime.
        Columns: timestamp(IS, IST tz), open, high, low, close, volume."""
        if not resp or resp.get("s") != "ok":
            raise ValueError(str(resp.get("message") or "history response not ok"))
        candles = resp.get("candles") or []
        if not candles:
            raise ValueError("No candles (symbol/expiry/range check karo)")
        df = pd.DataFrame(candles, columns=["epoch", "open", "high", "low", "close", "volume"])
        df["timestamp"] = (pd.to_datetime(df["epoch"], unit="s", utc=True)
                              .dt.tz_convert("Asia/Kolkata"))
        df = df[["timestamp", "open", "high", "low", "close", "volume"]]
        df = df.sort_values("timestamp").reset_index(drop=True)
        # same-timestamp duplicates: last wins (re-send candles guard)
        dup = df.duplicated(subset=["timestamp"], keep="last")
        if dup.any():
            df = df[~dup].reset_index(drop=True)
        return df

    def get_history_df(self, symbol: str, range_from: str, range_to: str,
                       resolution: str = "D", retries: int = 3) -> pd.DataFrame:
        """/api/... use: validate -> fetch -> DataFrame (500 rows me bonus? pura)."""
        resp = self.history(symbol, range_from, range_to, resolution, retries)
        if resp.get("s") != "ok":
            raise ValueError(str(resp.get("message") or "fetch failed"))
        return self.to_dataframe(resp)
