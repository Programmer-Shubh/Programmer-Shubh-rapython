from fastapi import APIRouter, Request
from pydantic import BaseModel
from typing import Optional, Dict, Any
import json
import asyncio
from core.models.database import Database
from core.services.broker_fyers import FyersV3
from utils.helpers import sltp_unit

router = APIRouter()

# ---------------- Static-IP egress proxy (broker IP pinning) ----------------

class EgressConfig(BaseModel):
    enabled: bool = True
    url: str = ""
    token: str = ""
    ip: str = ""


@router.get("/egress")
def egress_get():
    """Proxy config status (token masked) + kahan se aa raha hai (env/db)."""
    try:
        from core.services.egress_proxy import status
        return {"success": True, "egress": status()}
    except Exception as e:
        return {"success": False, "error": str(e)[:200]}


@router.post("/egress")
def egress_save(req: EgressConfig):
    """UI se proxy save/settings-table me (env vars zyada priority hote hain)."""
    try:
        url = (req.url or "").strip().rstrip("/")
        ip = (req.ip or "").strip()
        token = (req.token or "").strip()
        if req.enabled and not (url.startswith(("http://", "https://")) and token and ip):
            return {"success": False, "error": "Proxy URL (https://...), token aur IPv6 teeno bharo (ya enabled off chhod do)"}
        payload = {"enabled": bool(req.enabled), "url": url, "token": token, "ip": ip}
        db = Database.get_instance()
        existing = db.fetch_one("SELECT setting_key FROM settings WHERE setting_key='egress_proxy'")
        if existing:
            db.execute("UPDATE settings SET setting_value=?, updated_at=CURRENT_TIMESTAMP WHERE setting_key=?",
                       [json.dumps(payload), "egress_proxy"])
        else:
            db.execute("INSERT INTO settings (setting_key, setting_value) VALUES (?, ?)",
                       ["egress_proxy", json.dumps(payload)])
        from core.services.egress_proxy import status
        return {"success": True, "message": "Egress proxy saved", "egress": status()}
    except Exception as e:
        return {"success": False, "error": str(e)[:200]}


@router.post("/egress-test")
async def egress_test():
    """Proxy sahi chal raha hai? Snipy free plan sirf broker-domains allow
    karta hai (ipify/outside host 403) - isliye test target api.kite.trade
    (snipy ke apne doc-sample jaisa "take the red pill" 200 body)."""
    try:
        import httpx
        out = {}
        try:
            from core.services.egress_proxy import cfg, httpx_kwargs
            c = cfg()
            kw = httpx_kwargs()
            out["proxy_on"] = bool(c.get("configured"))
            out["proxy_url"] = c.get("url", "")
            out["whitelisted_ip"] = c.get("ip", "")
            if kw:
                async with httpx.AsyncClient(timeout=25, **kw) as cl:
                    r = await cl.get("https://api.kite.trade/")
                out["proxy_ok"] = (r.status_code == 200 and
                                   "kite" in (r.text or "").lower())
                if not out["proxy_ok"]:
                    out["proxy_detail"] = f"HTTP {r.status_code} {(r.text or '')[:120]}"
                    # 407 (auth expire) ya 429 (snipy free-plan limit) par
                    # proxy 30 min ke liye band - saare broker calls direct.
                    if r.status_code in (407, 429):
                        try:
                            from core.services.egress_proxy import mark_proxy_407
                            mark_proxy_407()
                            out["auto_direct_mode"] = "proxy disabled 30 min (auto-recover)"
                        except Exception:
                            pass
            else:
                out["proxy_ok"] = False
                out["proxy_detail"] = "proxy off"
        except Exception as e:
            out["proxy_ok"] = False
            out["proxy_error"] = str(e)[:200]
            # Snipy proxy 429/407 aksar EXCEPTION ke rup me aata hai
            # ("429 Too Many Requests" message, status_code nahi) - yahan
            # bhi 30 min direct mode trigger karo (auto-recover).
            if "429" in str(e) or "407" in str(e):
                try:
                    from core.services.egress_proxy import mark_proxy_407
                    mark_proxy_407()
                    out["auto_direct_mode"] = "proxy disabled 30 min (auto-recover)"
                except Exception:
                    pass
        try:
            async with httpx.AsyncClient(timeout=15) as cl:
                r2 = await cl.get("https://api.ipify.org?format=json")
            out["direct_ip"] = ((r2.json() or {}).get("ip") if r2.status_code == 200 else "") or ""
        except Exception as e:
            out["direct_error"] = str(e)[:200]
        return {"success": True, **out}
    except Exception as e:
        return {"success": False, "error": str(e)[:200]}



BROKER_DEFAULTS = {
    "fyers": {"name": "Fyers", "icon": "bi-currency-exchange", "color": "text-danger", "fields": ["app_id", "secret", "redirect_uri", "access_token", "refresh_token", "pin", "fy_id", "totp_secret"], "desc": "App ID + Secret + TOTP secret - daily token AUTO-login (Historical OHLC + LIVE orders)"},
    "bigul": {"name": "Bigul", "icon": "bi-bullseye", "color": "text-warning", "fields": ["client_id", "api_key", "api_secret", "totp_secret"], "desc": "Bigul Connect API — TOTP auto-login, token roz auto-generate (valid till 12:30 AM)"},
}

# API-only brokers (UI me nahi dikhte) - direct API calls ke liye.
BROKER_INTERNAL = {
    "angel": {"name": "Angel One", "icon": "bi-bullseye", "color": "text-info", "fields": ["api_key", "client_code", "password", "totp_secret"], "desc": "SmartAPI"},
    "shoonya": {"name": "Shoonya", "icon": "bi-bullseye", "color": "text-info", "fields": ["uid", "pwd", "vc", "apikey", "secret"], "desc": "Noren"},
}

# Live-order priority: FYERS is the MAIN broker (#1), Bigul next.
BROKER_ORDER = ("fyers", "bigul", "angel", "shoonya")

BROKER_FIELD_LABELS = {
    "fyers": {"app_id": "App ID (MyAPI dashboard se, format XXXXXXXXX-100)", "secret": "Secret Key", "redirect_uri": "Redirect URI (Wahan sirf ratrade-iwi2.onrender.com/api/broker/fyers-callback hona chahiye)", "access_token": "Access Token (auto-fill ka rahega)", "refresh_token": "Refresh Token (auto-fill ka rahega)", "pin": "Fyers Trading PIN (4-digit, auto-login ke liye)", "fy_id": "Fyers Client ID (jaise ABCD1234 - daily auto-login ke liye)", "totp_secret": "TOTP 2FA Secret (Fyers profile > 2FA TOTP se - daily auto-login ke liye)"},
    "bigul": {"client_id": "Client ID", "api_key": "API Key (x-api-key)", "api_secret": "API Secret (x-api-secret)", "totp_secret": "TOTP Secret"},
}


class BrokerConfig(BaseModel):
    broker: str
    config: Dict[str, Any] = {}


class ConnectRequest(BaseModel):
    broker: str


class AuthRequest(BaseModel):
    broker: str
    code: str = ""


class LiveOrderRequest(BaseModel):
    symbol: str
    option_type: str = "CE"
    transaction_type: str = "BUY"
    quantity: int = 1
    strike: float = 0
    expiry: str = ""
    stop_loss: float = 1500.0
    take_profit: float = 3000.0
    sl_unit: str = "rs"
    tp_unit: str = "rs"
    broker: str = ""
    dry_run: bool = False
    trade_type: str = "intraday"
    strategy_id: int = 0
    # PERMANENT fast LIMIT path: fresh-LTP LIMIT order, par slow prechecks
    # (Fyers expiry list / min-premium quote / margin preflight) skip - taaki
    # order Render ke 60s edge timeout ke andar broker tak pahunche.
    fast_limit: bool = False


class LiveToggleRequest(BaseModel):
    enabled: bool = False


def _auto_live_broker() -> str:
    """Real broker connected -> LIVE stays ON by itself (no toggle needed).
    Priority: Fyers (main broker) first, then Bigul."""
    try:
        for b in BROKER_ORDER:
            if _real_token(b):
                return b
    except Exception:
        pass
    return ""


def _live_enabled() -> bool:
    try:
        if _auto_live_broker():
            return True
        db = Database.get_instance()
        row = db.fetch_one("SELECT setting_value FROM settings WHERE setting_key='live_trading_enabled'")
        return (row.get("setting_value") if row else "0") == "1"
    except Exception:
        return False


def _real_token(broker: str) -> bool:
    """A 'real' token excludes the app's simulated SIM-/ANG- tokens."""
    tok = (_get_config(broker) or {}).get("access_token", "")
    return bool(tok) and not str(tok).startswith(("SIM-", "ANG-"))


def _is_disconnected(broker: str) -> bool:
    """User ne 'Disconnect' daba diya -> ye broker ab use nahi hoga, chahe
    env vars me creds maujood hon (env seed se wapas revive nahi hona chahiye)."""
    try:
        db = Database.get_instance()
        row = db.fetch_one("SELECT setting_value FROM settings WHERE setting_key=?",
                           [f"broker_disconnected_{broker}"])
        return str((row or {}).get("setting_value") or "") == "1"
    except Exception:
        return False


def _set_disconnected(broker: str, flag: bool):
    """Persist the disconnect flag (1 = disconnected, 0 = connected again)."""
    db = Database.get_instance()
    key = f"broker_disconnected_{broker}"
    try:
        n = db.execute("UPDATE settings SET setting_value=?, updated_at=CURRENT_TIMESTAMP WHERE setting_key=?",
                       ["1" if flag else "0", key])
    except Exception:
        n = 0
    if not n:
        try:
            row = db.fetch_one("SELECT setting_key FROM settings WHERE setting_key=?", [key])
            if row:
                db.execute("UPDATE settings SET setting_value=?, updated_at=CURRENT_TIMESTAMP WHERE setting_key=?",
                           ["1" if flag else "0", key])
            else:
                db.execute("INSERT INTO settings (setting_key, setting_value) VALUES (?, ?)",
                           [key, "1" if flag else "0"])
        except Exception:
            pass


def _clear_broker_row(broker: str):
    """Delete the stored credentials row for a broker."""
    try:
        db = Database.get_instance()
        db.execute("DELETE FROM settings WHERE setting_key=?", [f"broker_{broker}"])
    except Exception:
        pass


def _resolve_expiry(symbol: str, hint: str) -> str:
    """Return YYYY-MM-DD expiry: YYYY-MM-DD hint as-is; Weekly -> next expiry
    weekday (Tue for NSE F&O, Thu for SENSEX); Monthly (or stocks) -> last such
    weekday of month. (NSE moved expiries: NIFTY Tue, BANKNIFTY/FINNIFTY monthly
    last-Tue - verified against the broker scrip master Sep 2026.)"""
    import datetime as _dt
    import calendar as _cal
    hint = str(hint or "").strip()
    try:
        _d = _dt.datetime.strptime(hint[:10], "%Y-%m-%d").strftime("%Y-%m-%d")
    except Exception:
        pass
    else:
        # Explicit date snap guard: NON-existent expiry date (10-29 Thursday
        # NIFTY jaisa phantom) par broker order/cquote REJECT - paper & live
        # same contract par price ho, isliye nearest real weekly par le jao.
        try:
            from core.services.contract_pricer import _snap_future_expiry as _snap
            return _snap(symbol, _d)
        except Exception:
            return _d
    today = (_dt.datetime.utcnow() + _dt.timedelta(hours=5, minutes=30)).date()
    wd = 3 if symbol.upper() == "SENSEX" else 1  # Thu vs Tue
    weekly_idx = {"NIFTY", "BANKNIFTY", "FINNIFTY", "SENSEX", "BANKEX"}
    hl = hint.lower()
    if hl.startswith("month"):
        pass  # monthly calc below
    elif hl.startswith("week") or symbol.upper() in weekly_idx:
        d = today + _dt.timedelta(days=1)
        while d.weekday() != wd:
            d += _dt.timedelta(days=1)
        return d.strftime("%Y-%m-%d")
    last = _dt.date(today.year, today.month, _cal.monthrange(today.year, today.month)[1])
    while last.weekday() != wd:
        last -= _dt.timedelta(days=1)
    if last < today:
        m = today.month + 1 if today.month < 12 else 1
        y = today.year if today.month < 12 else today.year + 1
        last = _dt.date(y, m, _cal.monthrange(y, m)[1])
        while last.weekday() != wd:
            last -= _dt.timedelta(days=1)
    return last.strftime("%Y-%m-%d")


def _expiry_is_explicit(hint: str) -> bool:
    import datetime as _dt
    try:
        _dt.datetime.strptime(str(hint or "")[:10], "%Y-%m-%d")
        return True
    except Exception:
        return False


def _fyers_symbol(symbol: str, expiry_ymd: str, strike: float, option_type: str) -> str:
    """Fyers F&O symbols (verified against official skill docs + community):
    monthly: NSE:NIFTY26JAN25500CE  ({YY}{MMM})
    weekly:  NSE:NIFTY2611325500CE  ({YY}{M}{dd}, M = 1-9/O/N/D single-char code).
    Monthly <=> expiry is the month's last Thursday, else weekly."""
    import datetime as _dt
    import calendar as _cal
    d = _dt.datetime.strptime(expiry_ymd[:10], "%Y-%m-%d").date()
    wd = 3 if symbol.upper() == "SENSEX" else 1  # monthly weekday: Thu vs Tue
    last = _dt.date(d.year, d.month, _cal.monthrange(d.year, d.month)[1])
    while last.weekday() != wd:
        last -= _dt.timedelta(days=1)
    yy = d.strftime("%y")
    if d == last:
        mon = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"][d.month - 1]
        code = f"{yy}{mon}"
    else:
        mcode = {1: "1", 2: "2", 3: "3", 4: "4", 5: "5", 6: "6",
                 7: "7", 8: "8", 9: "9", 10: "O", 11: "N", 12: "D"}[d.month]
        code = f"{yy}{mcode}{d.day:02d}"
    return f"NSE:{symbol.upper()}{code}{int(float(strike))}{option_type.upper()}"


@router.get("/funds")
async def broker_funds():
    """Broker funds + available margin (Fyers). UI me dikhata hai ki live
    order bhejne layak balance hai ya nahi."""
    broker = _auto_live_broker() or "fyers"
    out = {"broker": broker, "available_margin": None, "total_balance": None,
           "ok": False}
    try:
        if broker == "fyers" and _real_token("fyers"):
            from core.services.broker_fyers import FyersV3
            cfg = _get_config("fyers") or {}
            fy = FyersV3(app_id=cfg.get("app_id", ""), secret_key=cfg.get("secret", ""),
                         redirect_uri=cfg.get("redirect_uri", ""),
                         access_token=cfg.get("access_token", ""))
            res = await fy.get_available_margin()
            out["available_margin"] = res.get("available_margin")
            out["total_balance"] = res.get("total_balance")
            out["ok"] = bool(res.get("ok"))
            if res.get("error"):
                out["error"] = res.get("error")
            try:
                import json as _js
                _raw = res.get("raw") or {}
                out["raw"] = _js.dumps(_raw, default=str)[:1800]
            except Exception:
                out["raw"] = str(res.get("raw"))[:800]
    except Exception as e:
        out["error"] = str(e)[:180]
    return out


@router.get("/live-status")
def live_status():
    real = [b for b in BROKER_ORDER if _real_token(b)]
    auto = _auto_live_broker()
    return {"enabled": _live_enabled(), "real_brokers": real, "auto": bool(auto),
            "auto_broker": auto,
            "note": "Fyers is the main broker (priority #1). Dry-run first to verify symbol/token."}


@router.get("/quote-debug")
def quote_debug(symbols: str = "NSE:DIVISLAB26OCT9700CE,NSE:NIFTY26O0322750CE"):
    """Read-only diag: Fyers /quotes ke saare candidate paths ka jawab
    (koi secret nahi). Stock option par paper/live price model-par kyun ja
    raha hai - yahi dekhne ke liye."""
    try:
        import requests as _rq
        from core.services.contract_pricer import _fyers_auth, _fyers_headers, _FYERS_QUOTE_BASES
        app_id, token = _fyers_auth()
        if not app_id or not token:
            return {"error": "Fyers not connected (app_id/access_token missing)"}
        out = {"symbols": symbols, "attempts": []}
        for base in _FYERS_QUOTE_BASES:
            url = "https://api-t1.fyers.in" + base + str(symbols)
            try:
                r = _rq.get(url, headers=_fyers_headers(app_id, token), timeout=12)
                try:
                    body = r.json()
                except Exception:
                    body = str(r.text or "")[:300]
                out["attempts"].append({"path": base, "status": r.status_code, "body": body})
            except Exception as e:
                out["attempts"].append({"path": base, "error": str(e)[:150]})
        return out
    except Exception as e:
        return {"error": str(e)[:200]}


@router.get("/orders")
async def broker_orders():
    """Read-only: Fyers order book (aaj ke orders - status, avg fill, time).
    Website ke entry price/time ko broker se compare karne ke liye."""
    out = {"broker": "fyers", "orders": []}
    try:
        if not _real_token("fyers"):
            return {"broker": "fyers", "error": "Fyers REAL session nahi hai"}
        cfg = _get_config("fyers") or {}
        fy = _fyers_client(cfg)
        ob = await fy.get_order_book()
        rows = ((ob or {}).get("data") or {}).get("orderBook") or []
        clean = []
        for r in (rows if isinstance(rows, list) else []):
            if not isinstance(r, dict):
                continue
            clean.append({
                "id": str(r.get("id") or r.get("orderId") or ""),
                "symbol": r.get("symbol") or "",
                "side": ("SELL" if int(r.get("side") or 1) == -1 else "BUY"),
                "qty": r.get("qty"), "filled": r.get("filledQty"),
                "limit_price": r.get("limitPrice"),
                "avg_fill": r.get("averagePrice"),
                "status": r.get("status"),
                "message": r.get("statusMessage") or r.get("message") or "",
                "order_time": r.get("orderDateTime") or r.get("orderTime") or "",
                "product": r.get("productType"), "type": r.get("type"),
            })
        out["orders"] = clean
        out["count"] = len(clean)
    except Exception as e:
        out["error"] = str(e)[:200]
    return out


@router.post("/disconnect")
def disconnect_broker(req: ConnectRequest):
    """Broker ka session tod do: stored creds delete + disconnect flag ON
    (env vars se wapas revive nahi hoga). Re-enable ke liye Setup/Connect."""
    broker = (req.broker or "").lower()
    if broker not in BROKER_DEFAULTS and broker not in BROKER_INTERNAL:
        return {"success": False, "error": f"Unknown broker '{req.broker}'"}
    had = bool(_get_config(broker))
    _clear_broker_row(broker)
    _set_disconnected(broker, True)
    name = (BROKER_DEFAULTS.get(broker) or BROKER_INTERNAL.get(broker) or {}).get("name", broker)
    return {"success": True, "broker": broker, "disconnected": True,
            "had_session": had,
            "message": f"{name} disconnected. LIVE band (agar koi aur broker connected nahi hai). "
                       f"Re-connect ke liye Setup + Connect dabao."}


@router.post("/live-toggle")
def live_toggle(req: LiveToggleRequest):
    # UPDATE-first (never triggers the settings-table RETURNING-id path);
    # INSERT only when the row is missing (now safe via execute fallback).
    db = Database.get_instance()
    try:
        n = db.execute("UPDATE settings SET setting_value=?, updated_at=CURRENT_TIMESTAMP WHERE setting_key='live_trading_enabled'",
                       ["1" if req.enabled else "0"])
    except Exception:
        n = 0
    if not n:
        try:
            row = db.fetch_one("SELECT setting_key FROM settings WHERE setting_key='live_trading_enabled'")
            if not row:
                db.execute("INSERT INTO settings (setting_key, setting_value) VALUES ('live_trading_enabled', ?)",
                           ["1" if req.enabled else "0"])
            else:
                db.execute("UPDATE settings SET setting_value=?, updated_at=CURRENT_TIMESTAMP WHERE setting_key='live_trading_enabled'",
                           ["1" if req.enabled else "0"])
        except Exception as e:
            return {"error": f"live-toggle failed: {e}"[:200]}
    # A connected real broker keeps LIVE always-ON: explicit disable is
    # refused so trading never silently goes dark while connected.
    auto = _auto_live_broker()
    if auto and not req.enabled:
        return {"enabled": True, "auto": True, "auto_broker": auto,
                "note": f"LIVE stays ON - {auto} connected (disconnect broker to disable)"}
    return {"enabled": bool(req.enabled), "auto": bool(auto), "auto_broker": auto}


def _env_config(broker: str) -> dict:
    """Broker credentials from environment variables (survive Render redeploys
    + opencode edits, unlike the ephemeral SQLite DB which wipes on deploy).
    Naming: RATRADE_<BROKER>_<FIELD> e.g. RATRADE_FYERS_APP_ID.
    Also accepted: <BROKER>_<FIELD> (FYERS_APP_ID) and per-field aliases
    (RATRADE_FYERS_SECRET_ID / _SECRET_KEY / _APP_SECRET -> 'secret')."""
    import os
    # Forgiving aliases: common misspellings/naming variants still work.
    _ENV_ALIASES = {
        "redirect_uri": ["redirect_url", "callback_url"],
        "secret": ["secret_id", "secret_key", "app_secret"],
        "app_id": ["appid", "client_id"],
        "fy_id": ["fyers_id", "user_id", "client_id", "clientid"],
        "totp_secret": ["totp", "totp_key", "authsecret"],
    }
    try:
        fields = (BROKER_DEFAULTS.get(broker, {}) or {}).get("fields", []) or []
    except Exception:
        fields = []
    # Normalized lookup: strip whitespace + uppercase, so keys with
    # accidental spaces/case issues (e.g. pasted from chat) still match.
    _norm = {}
    for k, v in os.environ.items():
        try:
            _norm[str(k).strip().upper()] = v
        except Exception:
            pass
    _b = broker.upper()
    out = {}
    for f in fields:
        # 1) RATRADE_<BROKER>_<FIELD>  2) <BROKER>_<FIELD>  3) aliases
        cands = [f"RATRADE_{_b}_{f.upper()}", f"{_b}_{f.upper()}"]
        cands += [f"RATRADE_{_b}_{a.upper()}" for a in _ENV_ALIASES.get(f, [])]
        cands += [f"{_b}_{a.upper()}" for a in _ENV_ALIASES.get(f, [])]
        for c in cands:
            v = _norm.get(c, "")
            if v and str(v).strip():
                out[f] = str(v).strip()
                break
    return out


def _normalize_broker_cfg(broker: str, cfg: dict) -> dict:
    """Fyers App ID must be '<appId>-<appType>' (e.g. ABCDEFGH-100) - the API
    answers 'invalid clientId' without the suffix. Normalize everywhere so
    DB values, dashboard values and env values all behave the same."""
    if broker != "fyers" or not isinstance(cfg, dict):
        return cfg
    try:
        from core.services.broker_fyers import FyersV3
        aid = str(cfg.get("app_id") or "").strip()
        if aid:
            cfg["app_id"] = FyersV3.normalize_app_id(aid)
    except Exception:
        pass
    return cfg


# Fields where a Render env value is AUTHORITATIVE over the DB copy (creds).
# Tokens stay DB-first (the browser OAuth writes them there).
_ENV_PRIORITY_FIELDS = {
    "fyers": {"app_id", "secret", "redirect_uri", "pin", "fy_id", "totp_secret"},
}


def _get_config(broker: str) -> dict:
    # Disconnected broker: koi bhi cred (DB ya env) use nahi hoti - jab tak
    # user dobara Setup/Connect na kare.
    if _is_disconnected(broker):
        return {}
    db = Database.get_instance()
    cfg = {}
    row = db.fetch_one("SELECT setting_value FROM settings WHERE setting_key=?", [f"broker_{broker}"])
    if row and row.get("setting_value"):
        try:
            loaded = json.loads(row["setting_value"])
            # Strip already-saved values too (old trailing-space entries)
            cfg = {k: (v.strip() if isinstance(v, str) else v) for k, v in loaded.items()} if isinstance(loaded, dict) else {}
        except Exception:
            cfg = {}
    # DB wins over env: UI connects + token-keeper renewals are the live
    # truth (env/dashboard values are only the first-boot seed). The keeper
    # syncs any valid env rotation INTO the DB by itself.
    # Exception: credential fields listed in _ENV_PRIORITY_FIELDS (Fyers
    # App ID/Secret) - the Render env is the source of truth for those, so
    # a rotated env value is never shadowed by a stale DB copy.
    try:
        env = _env_config(broker) or {}
        prio = _ENV_PRIORITY_FIELDS.get(broker) or set()
        for k, v in env.items():
            if k in prio:
                cfg[k] = v
            elif k not in cfg or not cfg.get(k):
                cfg[k] = v
    except Exception:
        pass
    return _normalize_broker_cfg(broker, cfg)


def _save_config(broker: str, config: dict):
    # Naya credential save = broker dobara connected (disconnect flag hatao).
    try:
        if _is_disconnected(broker):
            _set_disconnected(broker, False)
    except Exception:
        pass
    db = Database.get_instance()
    try:
        config = {k: (v.strip() if isinstance(v, str) else v) for k, v in (config or {}).items()}
    except Exception:
        pass
    config = _normalize_broker_cfg(broker, config)
    existing = db.fetch_one("SELECT setting_key FROM settings WHERE setting_key=?", [f"broker_{broker}"])
    if existing:
        db.execute("UPDATE settings SET setting_value=?, updated_at=CURRENT_TIMESTAMP WHERE setting_key=?", [json.dumps(config), f"broker_{broker}"])
    else:
        db.execute("INSERT INTO settings (setting_key, setting_value) VALUES (?, ?)", [f"broker_{broker}", json.dumps(config)])


def _fyers_client(config: dict):
    """Build a FyersV3 client from saved/env config (app id normalized).
    fy_id + totp_secret pass hote hain daily headless AUTO-LOGIN ke liye
    (refresh-token API SEBI-blocked hai)."""
    from core.services.broker_fyers import FyersV3
    cfg = _normalize_broker_cfg("fyers", dict(config or {}))
    return FyersV3(
        app_id=cfg.get("app_id", ""),
        secret_key=cfg.get("secret", ""),
        redirect_uri=(cfg.get("redirect_uri") or "").strip() or _default_redirect(),
        access_token=cfg.get("access_token", ""),
        refresh_token=cfg.get("refresh_token", ""),
        pin=cfg.get("pin", ""),
        fy_id=cfg.get("fy_id", ""),
        totp_secret=cfg.get("totp_secret", ""),
    )


def _is_configured(broker: str) -> bool:
    return bool(_get_config(broker))


@router.get("/bigul-auth-url")
def bigul_auth_url():
    return {"success": True, "url": "https://bigul.co/login"}

@router.get("/bigul-callback")
async def bigul_callback(request: Request):
    from fastapi.responses import HTMLResponse
    try:
        qp = dict(request.query_params)
    except Exception:
        qp = {}
    tok = (qp.get("access_token") or qp.get("code") or qp.get("token") or "").strip()
    if tok:
        cfg = _get_config("bigul") or {}
        cfg["access_token"] = tok
        _save_config("bigul", cfg)
        return HTMLResponse("<h3 style='color:green'>Bigul connected! Token auto-saved.</h3><p>Close this tab and return to RaTrade.</p>")
    return HTMLResponse("<h3>Bigul login — mobile OTP se login karo, phir token auto-fetch hoga. Agar token URL me aaye to wapas yahan redirect hoga.</h3><p>Manual: Bigul app se API token copy karke RaTrade Bigul Setup me paste karo, Auto-connect dabao.</p>")

@router.get("/angel-auth-url")
def angel_auth_url():
    """Returns the Angel One login URL for OAuth flow."""
    config = _get_config("angel")
    if not config or not config.get("client_code"):
        return {"success": False, "error": "Angel not configured. Set Client Code first."}
    return {"success": True, "url": "https://api.angelone.in/api/v2/oauth/authorize"}


@router.get("/angel-callback")
async def angel_callback(request: Request):
    """Auto-capture Angel One access_token after OAuth login via ?code= redirect."""
    from fastapi.responses import HTMLResponse
    try:
        qp = dict(request.query_params)
    except Exception:
        qp = {}
    code = (qp.get("code") or "").strip()
    if not code:
        return HTMLResponse("<h3 style='color:red'>No code received from Angel One.</h3><p>Login again or paste token <a href='/' style='color:#0d6efd'>back to RaTrade</a>.</p>", status_code=400)
    config = _get_config("angel")
    from core.services.broker_angel_live import AngelLive
    try:
        an = AngelLive(
            api_key=config.get("api_key", ""),
            client_code=config.get("client_code", ""),
            password=config.get("password", ""),
            totp_secret=config.get("totp_secret", "")
        )
        # Login with stored credentials + exchange OAuth code
        result = await an.login_by_oauth(code)
        if result["success"]:
            config["access_token"] = an.jwt
            config["refresh_token"] = an.refresh_token
            config["feed_token"] = an.feed_token
            _save_config("angel", config)
            return HTMLResponse("<h3 style='color:green'>Angel One connected! Token auto-saved.</h3><p>You can close this tab and return to RaTrade → Brokers.</p>")
        return HTMLResponse(f"<h3 style='color:red'>Angel One login failed.</h3><p>{result.get('error','Unknown error')}</p>", status_code=400)
    except Exception as e:
        return HTMLResponse(f"<h3 style='color:red'>Angel One login failed.</h3><p>{str(e)[:200]}</p>", status_code=400)


@router.post("/angel-callback")
async def angel_callback_post(req: dict):
    """POST version for frontend P() call — saves Angel token directly."""
    config = _get_config("angel")
    if isinstance(req, dict):
        if req.get("code"): config["access_token"] = req["code"]
        if req.get("access_token"): config["access_token"] = req["access_token"]
    _save_config("angel", config)
    return {"success": True, "message": "Angel token saved"}


@router.post("/auto-connect")
async def auto_connect_brokers():
    """Auto-connect all configured brokers (Fyers + Bigul) by validating
    tokens live. If a token is invalid, attempts refresh. Returns results."""
    results = []
    for key in ("fyers", "bigul"):
        config = _get_config(key)
        if not config:
            results.append({"broker": key, "status": "not_configured"})
            continue
        try:
            if key == "fyers":
                if not (config.get("app_id") and config.get("secret")):
                    results.append({"broker": key, "status": "failed",
                                    "error": "App ID + Secret missing (Setup ya env)"})
                    continue
                fy = _fyers_client(config)
                if fy.access_token:
                    v = await fy.validate()
                    if v.get("success"):
                        if fy.refreshed and fy.access_token:
                            config["access_token"] = fy.access_token
                            _save_config("fyers", config)
                        results.append({"broker": key, "status": "connected"})
                    elif fy.refresh_token:
                        rr = await fy.refresh_access_token()
                        if rr.get("success"):
                            config["access_token"] = fy.access_token
                            if fy.refresh_token:
                                config["refresh_token"] = fy.refresh_token
                            _save_config("fyers", config)
                            results.append({"broker": key, "status": "renewed"})
                        else:
                            results.append({"broker": key, "status": "needs_login",
                                            "error": str(rr.get("error",""))[:150]})
                    else:
                        results.append({"broker": key, "status": "needs_login",
                                        "error": str(v.get("error",""))[:150]})
                elif fy.refresh_token:
                    rr = await fy.refresh_access_token()
                    if rr.get("success"):
                        config["access_token"] = fy.access_token
                        if fy.refresh_token:
                            config["refresh_token"] = fy.refresh_token
                        _save_config("fyers", config)
                        results.append({"broker": key, "status": "renewed"})
                    else:
                        results.append({"broker": key, "status": "needs_login",
                                        "error": str(rr.get("error",""))[:150]})
                else:
                    results.append({"broker": key, "status": "needs_login",
                                    "error": "OAuth login required (browser)"})
            elif key == "bigul":
                from core.services.broker_angel_live import AngelLive
                an = AngelLive(api_key=config.get("api_key",""), client_code=config.get("client_id",""),
                               password=config.get("password",""), totp_secret=config.get("totp_secret",""))
                result = await an.login()
                # Pehle OFFICIAL Bigul Connect TOTP login try karo (docs flow):
                # api_key + api_secret + client_id + totp_secret sab hain to naya
                # automated login hi chalega (token valid till 12:30 AM).
                if config.get("api_key") and config.get("api_secret") and config.get("client_id") and config.get("totp_secret"):
                    from core.services.broker_bigul_connect import BigulConnect
                    bc = BigulConnect(api_key=config.get("api_key",""), api_secret=config.get("api_secret",""),
                                      client_code=config.get("client_id",""), totp_secret=config.get("totp_secret",""))
                    result = await bc.login()
                    if result.get("success"):
                        config["access_token"] = result.get("token","")
                        _save_config("bigul", config)
                        results.append({"broker": key, "status": "connected"})
                        continue
                    results.append({"broker": key, "status": "failed", "error": result.get("error","")})
                    continue
                if result.get("success"):
                    config["access_token"] = an.jwt
                    _save_config("bigul", config)
                    results.append({"broker": key, "status": "connected"})
                else:
                    results.append({"broker": key, "status": "failed", "error": result.get("error","")})
        except Exception as e:
            results.append({"broker": key, "status": "error", "error": str(e)[:150]})
    return {"success": True, "results": results}


@router.get("/broker-config")
def broker_config_get():
    """Get current broker config status for auto-connect."""
    configs = {}
    for key in BROKER_DEFAULTS:
        c = _get_config(key)
        configs[key] = {"configured": bool(c), "has_token": bool(c.get("access_token","")),
                        "disconnected": _is_disconnected(key)}
    return {"success": True, "configs": configs}


@router.get("/list")
def list_brokers():
    brokers = []
    # Order = priority: Fyers (#1, main broker) then Bigul.
    for key, info in BROKER_DEFAULTS.items():
        config = _get_config(key)
        configured = bool(config)
        disconnected = _is_disconnected(key)
        try:
            from_env = sorted(_env_config(key).keys())
        except Exception:
            from_env = []
        brokers.append({
            "key": key,
            "name": info["name"],
            "icon": info["icon"],
            "color": info["color"],
            "desc": info["desc"],
            "fields": info["fields"],
            "configured": configured,
            "connected": bool(configured and _real_token(key)),
            "disconnected": disconnected,
            "config": config,
            "from_env": from_env,
        })
    return {"brokers": brokers}


@router.post("/save-config")
def save_config(req: BrokerConfig):
    if req.broker not in BROKER_DEFAULTS and req.broker not in BROKER_INTERNAL:
        return {"success": False, "error": "Invalid broker"}
    config = req.config
    _save_config(req.broker, config)
    return {"success": True, "message": "Config saved"}


@router.post("/fyers-auth")
async def fyers_auth(req: AuthRequest):
    config = _get_config("fyers")
    if not config:
        return {"success": False, "error": "Fyers not configured. Setup first."}
    fy = _fyers_client(config)
    result = await fy.generate_token(req.code)
    if result["success"]:
        config["access_token"] = fy.access_token
        config["refresh_token"] = fy.refresh_token
        _save_config("fyers", config)
        return {"success": True, "message": "Fyers connected! Tokens auto-refresh daily."}
    return {"success": False, "error": result["error"]}


def _default_redirect() -> str:
    import os
    base = (os.environ.get("SELF_URL") or os.environ.get("RENDER_EXTERNAL_URL") or os.environ.get("RENDER_EXTERNAL_HOSTNAME") and f"https://{os.environ['RENDER_EXTERNAL_HOSTNAME']}" or "https://ratrade-iwi2.onrender.com").rstrip("/")
    return base + "/api/broker/fyers-callback"


@router.get("/fyers-callback")
async def fyers_callback(request: Request, code: str = "", state: str = ""):
    """Fyers v3 redirects here after login with ?auth_code=...&state=...
    (older docs say ?code=... - accept both). Exchange auth_code for
    access_token (24h) and store in DB. Register this exact URL in the Fyers
    app settings as Redirect URI."""
    from fastapi.responses import HTMLResponse
    try:
        qp = dict(request.query_params) if request is not None else {}
    except Exception:
        qp = {}
    # Fyers v3 sends ?s=ok&code=200&auth_code=eyJ... (code=200 is HTTP status, NOT the auth code!)
    # Must prefer auth_code; plain `code` is numeric and will fail validation (code_len=3 bug).
    raw_code = (code or "").strip()
    raw_qp_code = (qp.get("code") or "").strip()
    raw_auth = (qp.get("auth_code") or "").strip()
    # Prefer JWT-looking value: contains '.' and long, otherwise use raw_auth
    auth_code = ""
    for cand in [raw_auth, raw_code, raw_qp_code]:
        if cand and ("." in cand or len(cand) > 20):
            auth_code = cand
            break
    if not auth_code:
        # fallback: if no JWT-looking, take longest non-empty (covers legacy ?code=<jwt>)
        candidates = [c for c in [raw_auth, raw_code, raw_qp_code] if c]
        if candidates:
            auth_code = max(candidates, key=len)
    # Detect Fyers error flag: s != ok
    s_flag = (qp.get("s") or "").strip().lower()
    if s_flag and s_flag not in ("ok", "success"):
        err_flag = (qp.get("message") or qp.get("error") or qp.get("s") or "").strip()
        dbg_qs = str(dict(qp))[:500] if qp else "empty"
        return HTMLResponse(f"<h3 style='color:red'>Fyers login rejected (s={s_flag}).</h3><p>{err_flag or 'User denied or app not approved'}</p><p style='font-size:11px;color:#6c757d'>Debug: {dbg_qs}</p><p>Expected Redirect URI: <code>{_default_redirect()}</code></p>", status_code=400)
    err_flag = (qp.get("error") or qp.get("message") or "").strip()
    # also capture state for debugging
    dbg_qs = str(dict(qp))[:500] if qp else "empty"
    config = _get_config("fyers")
    if not auth_code:
        detail = ""
        if err_flag:
            detail = f"<p>Fyers said: <code>{err_flag}</code> (access denied or app not approved?)</p>"
        detail += f"<p style='font-size:11px;color:#6c757d'>Debug: received params {dbg_qs}</p>"
        return HTMLResponse("<h3>Fyers login failed: no auth code received.</h3>" + detail + "<p>Go back and click 'OAuth Login' again. Make sure the Redirect URI in your Fyers app settings EXACTLY matches: <code>https://ratrade-iwi2.onrender.com/api/broker/fyers-callback</code> (no extra / at end). If you see 'blocked' on fyers.in, try mobile hotspot.</p>", status_code=400)
    if not config:
        return HTMLResponse("<h3>Fyers not configured.</h3><p>Set App ID + Secret in RaTrade Brokers tab first.</p>", status_code=400)
    ruri_cb = (config.get("redirect_uri") or "").strip() or _default_redirect()
    fy = _fyers_client({**config, "redirect_uri": ruri_cb})
    result = await fy.generate_token(auth_code)
    if result["success"]:
        config["access_token"] = fy.access_token
        if fy.refresh_token:
            config["refresh_token"] = fy.refresh_token
        _save_config("fyers", config)
        return HTMLResponse("<h3 style='color:green'>Fyers connected! Token saved for 24 hours.</h3><p>You can close this tab and return to RaTrade → Brokers.</p>")
    dbg = f"code_len={len(auth_code)}, hash_prefix={fy.app_id_hash()[:8]}..., params={dbg_qs}"
    return HTMLResponse(f"<h3 style='color:red'>Fyers login failed.</h3><p>{result['error']}</p><p style='font-size:11px;color:#6c757d'>Debug: {dbg}</p><p>Check App ID, Secret and Redirect URI match your Fyers app settings. Expected: <code>{ruri_cb}</code><br>Code single-use, 60s expiry - start FRESH OAuth, don't refresh this page.</p>", status_code=400)


@router.get("/fyers-auth-url")
def fyers_auth_url():
    config = _get_config("fyers")
    if not config:
        return {"success": False, "error": "Fyers not configured"}
    ruri = (config.get("redirect_uri") or "").strip() or _default_redirect()
    # use live host if env SELF_URL missing (covers old hosts)
    if "ratrade.onrender.com" in ruri and "ratrade-iwi2.onrender.com" not in ruri:
        try:
            import os
            if os.environ.get("RENDER_EXTERNAL_URL"):
                ruri = os.environ["RENDER_EXTERNAL_URL"].rstrip("/") + "/api/broker/fyers-callback"
        except: pass
    fy = _fyers_client({**config, "redirect_uri": ruri})
    return {"success": True, "url": fy.get_auth_url()}


@router.get("/fyers-history")
async def fyers_history(symbol: str = "NSE:NIFTY50-INDEX",
                        range_from: str = "", range_to: str = "",
                        resolution: str = "D", rows: int = 40):
    """Fyers API v3 Historical OHLC candles -> pandas DataFrame (IST datetime).
    Example: /api/broker/fyers-history?symbol=NSE:SBIN-EQ&range_from=2026-09-01&range_to=2026-10-20&resolution=5"""
    from core.services.fyers_data import FyersHistoryData, generate_access_token
    config = _get_config("fyers") or {}
    token = str(config.get("access_token", "") or "")
    if not config.get("app_id") or not token:
        return {"success": False,
                "error": "Fyers connected nahi hai - Brokers page par Setup + OAuth Login karo"}
    fh = FyersHistoryData(client_id=config.get("app_id", ""), access_token=token)
    resp = fh.history(symbol, range_from or "", range_to or "", resolution)
    if resp.get("s") != "ok":
        return {"success": False, "error": str(resp.get("message") or resp)[:220],
                "code": resp.get("code", "")}
    try:
        df = FyersHistoryData.to_dataframe(resp)
    except Exception as e:
        return {"success": False, "error": f"DataFrame banane me error: {str(e)[:150]}"}
    out = df.copy()
    recent = out.tail(max(1, min(int(rows or 40), len(out))))
    # numpy scalars (int64/float64) are NOT JSON serializable -> FastAPI 500.
    # to_dict(orient='records') boxes them into native python types.
    records = recent.to_dict(orient="records")
    clean_rows = []
    for rec in records:
        r = {k: (str(v) if k == "timestamp" else v) for k, v in rec.items()}
        clean_rows.append(r)
    return {"success": True, "symbol": symbol, "resolution": resolution,
            "range": [str(range_from)[:10], str(range_to)[:10]],
            "total_candles": int(len(out)),
            "columns": list(out.columns),
            "rows": clean_rows,
            }


@router.post("/connect")
async def connect_broker(req: ConnectRequest):
    if req.broker not in BROKER_DEFAULTS and req.broker not in BROKER_INTERNAL:
        return {"success": False, "error": "Invalid broker"}
    config = _get_config(req.broker)
    if not config:
        return {"success": False, "error": "No credentials configured. Click Setup first."}

    if req.broker == "fyers":
        # REAL validation: token is verified live against Fyers (profile ping)
        # so the UI never shows 'Connected' for a dead token.
        if not config.get("app_id") or not config.get("secret"):
            return {"success": False, "error": "Fyers App ID + Secret missing. Save Setup / env first."}
        fy = _fyers_client(config)
        if config.get("access_token"):
            v = await fy.validate()
            if v.get("success"):
                if fy.refreshed and fy.access_token:
                    config["access_token"] = fy.access_token
                    _save_config("fyers", config)
                return {"success": True, "message": "Fyers connected! Token verified live."}
            detail = str(v.get("error") or "")[:150]
            # Expired token -> try refresh (needs refresh_token, PIN optional)
            if config.get("refresh_token"):
                rr = await fy.refresh_access_token()
                if rr.get("success"):
                    config["access_token"] = fy.access_token
                    if fy.refresh_token:
                        config["refresh_token"] = fy.refresh_token
                    _save_config("fyers", config)
                    v2 = await fy.validate()
                    if v2.get("success"):
                        return {"success": True, "message": "Fyers connected! Token refreshed + verified."}
                    return {"success": False, "error": f"Token refreshed but verify failed: {str(v2.get('error',''))[:120]}"}
                return {"success": False, "error": f"{detail} | Refresh failed: {str(rr.get('error',''))[:120]}"}
            return {"success": False, "error": f"{detail} - Click 'OAuth Login' (browser) to connect again."}
        if config.get("refresh_token"):
            # Try refresh once, but don't fail Connect if it errors - token may still be valid
            fy2 = _fyers_client(config)
            result = await fy2.refresh_access_token()
            if result["success"]:
                config["access_token"] = fy2.access_token
                if fy2.refresh_token:
                    config["refresh_token"] = fy2.refresh_token
                _save_config("fyers", config)
                return {"success": True, "message": "Fyers connected (token auto-refreshed)"}
            return {"success": False, "error": f"Token refresh failed: {str(result.get('error',''))[:150]}"}
        return {"success": False, "error": "Fyers needs OAuth login. Click 'OAuth Login'."}

    if req.broker == "shoonya":
        # REAL Noren QuickAuth login (TOTP auto-generated from stored secret).
        # No simulated tokens: success stores the real session token.
        try:
            from core.services.broker_shoonya_live import ShoonyaLive
            sh = ShoonyaLive(uid=config.get("uid", ""), password=config.get("pwd", ""),
                             totp_secret=config.get("secret", "") or config.get("secret_code", ""),
                             vendor_code=config.get("vc", ""), api_key=config.get("apikey", ""))
            result = await sh.login()
        except Exception as e:
            return {"success": False, "error": f"Shoonya login crashed: {str(e)[:150]}"}
        if result.get("success"):
            config["access_token"] = sh.susertoken
            config["actid"] = sh.actid
            config.pop("refresh_token", None)
            _save_config("shoonya", config)
            return {"success": True, "message": "Shoonya connected! Real session token."}
        return {"success": False, "error": f"Shoonya login failed: {result.get('error')}. Check uid/password/TOTP-secret/vendor-code/api-key."}

    if req.broker == "angel":
        # REAL SmartAPI loginByPassword (TOTP auto-generated from stored secret).
        try:
            from core.services.broker_angel_live import AngelLive
            an = AngelLive(api_key=config.get("api_key", ""), client_code=config.get("client_code", ""),
                           password=config.get("password", ""), totp_secret=config.get("totp_secret", ""))
            result = await an.login()
        except Exception as e:
            return {"success": False, "error": f"Angel login crashed: {str(e)[:150]}"}
        if result.get("success"):
            config["access_token"] = an.jwt
            config["refresh_token"] = an.refresh_token
            config["feed_token"] = an.feed_token
            _save_config("angel", config)
            return {"success": True, "message": "Angel One connected! Real JWT session."}
        return {"success": False, "error": f"Angel login failed: {result.get('error')}. Check api-key/client-code/password/TOTP-secret."}

    if req.broker == "bigul":
        # REAL Bigul Connect login (official docs, connect.bigul.co):
        # TOTP auto-generate -> access token (valid till 12:30 AM daily).
        try:
            if (config.get("api_key") and config.get("api_secret")
                    and config.get("client_id") and config.get("totp_secret")):
                from core.services.broker_bigul_connect import BigulConnect
                bc = BigulConnect(api_key=config.get("api_key", ""), api_secret=config.get("api_secret", ""),
                                  client_code=config.get("client_id", ""), totp_secret=config.get("totp_secret", ""))
                result = await bc.login()
                if result.get("success"):
                    config["access_token"] = result.get("token", "")
                    config.pop("password", None)  # purana pwd field ab required nahi
                    _save_config("bigul", config)
                    return {"success": True, "message": "Bigul Connect connected! TOTP auto-login verified."}
                return {"success": False, "error": f"Bigul login failed: {result.get('error')}"}
        except Exception as e:
            return {"success": False, "error": f"Bigul login crashed: {str(e)[:150]}"}
        # Fallback: Angel-compatible purana flow (api_secret save nahi hua to)
        try:
            from core.services.broker_angel_live import AngelLive
            an = AngelLive(api_key=config.get("api_key", ""), client_code=config.get("client_id", ""),
                           password=config.get("password", ""), totp_secret=config.get("totp_secret", ""))
            result = await an.login()
        except Exception as e:
            return {"success": False, "error": f"Bigul (legacy) login crashed: {str(e)[:150]}"}
        if result.get("success"):
            config["access_token"] = an.jwt
            _save_config("bigul", config)
            return {"success": True, "message": "Bigul connected (legacy mode)! Real session token."}
        return {"success": False,
                "error": (f"Bigul login failed: {result.get('error')}. "
                          "Bigul Connect dashboard se API Key + API Secret + Client ID + TOTP secret save karo "
                          "(new automated flow usi par chalta hai).")}

    return {"success": True, "message": f"{req.broker} connected (demo mode)"}


def _is_sebi_refresh_error(msg) -> bool:
    """Fyers 'refresh token api disabled (SEBI regulation)' style messages."""
    m = str(msg or "").lower()
    return ("sebi" in m or ("disabled" in m and "refresh" in m)
            or "regulation" in m)


@router.post("/fyers-selftest")
async def fyers_selftest():
    """Diagnosis: auto-login ke liye kya-kya creds hain/kami + LIVE ek
    auto-login attempt (safal ho to naya token DB me save). Yahan exact
    error dikhega - TOTP galat/PIN galat/network - guess nahi karna."""
    try:
        cfg = _get_config("fyers") or {}
    except Exception as e:
        return {"error": f"config read fail: {str(e)[:180]}"}
    try:
        from core.services.fyers_auto_login import missing_creds, auto_login
    except Exception as e:
        return {"error": f"auto-login module load fail: {str(e)[:180]}"}
    out = {
        "missing_creds": missing_creds(cfg),
        "has_field": {k: bool(str(cfg.get(k) or "").strip())
                      for k in ("app_id", "secret", "redirect_uri", "pin",
                                "fy_id", "totp_secret", "access_token", "refresh_token")},
        "masked": {"app_id": str(cfg.get("app_id") or "")[:8],
                   "fy_id": str(cfg.get("fy_id") or ""),
                   "totp_len": len(str(cfg.get("totp_secret") or "").strip()),
                   "pin_len": len(str(cfg.get("pin") or "").strip())},
    }
    if not out["missing_creds"]:
        try:
            r = await auto_login(cfg)
        except Exception as e:
            out["autologin"] = {"success": False,
                                "error": f"auto-login crash: {str(e)[:250]}"}
            return out
        out["autologin"] = {"success": bool(r.get("success")),
                            "error": str(r.get("error") or "")[:300]}
        if r.get("success") and r.get("access_token"):
            cfg["access_token"] = r["access_token"]
            if r.get("refresh_token"):
                cfg["refresh_token"] = r["refresh_token"]
            _save_config("fyers", cfg)
            out["token_saved_to_db"] = True
    return out


@router.post("/sync-historical")
async def sync_historical():
    """Fyers se real option premiums + index daily bars bhavcopy_data me laao.

    Dashboard/UI: Brokers page -> "Sync Fyers History" button. Idempotent.
    Runs in a background thread (ye request turant return karega; state
    /api/broker/sync-historical/status se poll karo).

    NOTE: Fyers /data/history serves ACTIVE symbols only - the NIFTY/etc.
    index daily bars succeed, but EXPIRED option contracts always fail here
    (Fyers v3 limitation). The REAL option-premium path is
    POST /api/broker/nse-option-sync (NSE official bhavcopy)."""
    try:
        from core.services.fyers_history_sync import sync_async
        # Last ~4 months is enough for strategy backtests. Fetching the whole
        # year on every click made the index-bars phase take 6+ minutes and
        # ate the rate-limit budget before option contracts were reached.
        import datetime as _dt
        _start = (_dt.date.today() - _dt.timedelta(days=120)).strftime("%Y-%m-%d")
        return sync_async(start_date=_start)
    except Exception as e:
        return {"started": False, "error": str(e)[:200]}


@router.post("/sensex-option-sync")
async def sensex_option_sync():
    """Dedicated SENSEX-only Fyers sync — BSE index bars + real option premiums
    for the active weekly and monthly contracts. Saves rate limit for the one
    index that NSE bhavcopy can never supply."""
    try:
        from core.services.fyers_history_sync import sync_async
        import datetime as _dt
        _start = (_dt.date.today() - _dt.timedelta(days=120)).strftime("%Y-%m-%d")
        return sync_async(start_date=_start, indices=("SENSEX",))
    except Exception as e:
        return {"started": False, "error": str(e)[:200]}


_SYNC_REC = {"running": False, "started_at": "", "results": [], "done": False}


def _sync_recorded_worker(_syms, days, max_contracts):
    """Background sync body: har symbol sync + prune. State _SYNC_REC me."""
    from core.services.intraday_option_store import sync_symbol, prune, coverage
    try:
        for _s in _syms:
            try:
                _SYNC_REC["results"].append(
                    sync_symbol(_s, days=days, max_contracts=max_contracts))
            except Exception as e:
                _SYNC_REC["results"].append({"symbol": _s, "error": str(e)[:120]})
        try:
            prune(days)
        except Exception:
            pass
        try:
            _SYNC_REC["coverage"] = coverage(None, days)
        except Exception:
            pass
    finally:
        _SYNC_REC["running"] = False
        _SYNC_REC["done"] = True


@router.post("/sync-recorded-options")
def sync_recorded_options(symbols: str = "NIFTY,BANKNIFTY,FINNIFTY,MIDCPNIFTY,SENSEX",
                          days: int = 30, max_contracts: int = 10,
                          wait_s: int = 100):
    """Download REAL recorded underlying 1m/5m/15m + recorded 5m option
    candles and save locally. No synthetic. Fyers token required for Fyers
    history; expired historical contracts may require NSE bhavcopy / own
    recorded `option_ticks`. `engine._skip_db=false` uses saved data offline.

    BOUNDED response: Fyers slow/rate-limited ho to `wait_s` ke baad partial
    status laut-ta hai; sync background thread me chalta rehta hai (repeat
    calls naya thread nahi banate - GET jaisa status dikhate hain)."""
    try:
        import threading as _thr
        import datetime as _dtm
        _syms = [s.strip().upper() for s in (symbols or "").split(",") if s.strip()]
        if _SYNC_REC.get("running"):
            return {"started": False, "already_running": True,
                    "started_at": _SYNC_REC.get("started_at"),
                    "done": False,
                    "results": list(_SYNC_REC.get("results") or []),
                    "note": "Pehle wala sync abhi background me chal raha hai - "
                            "dobara Fyers ko mat chhedo (429 aur lamba ho jata hai)"}
        _SYNC_REC.update({"running": True, "done": False, "results": [],
                          "started_at": _dtm.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                          "coverage": None})
        _th = _thr.Thread(target=_sync_recorded_worker,
                          args=(_syms, days, max_contracts),
                          name="recorded-opt-sync", daemon=True)
        _th.start()
        _th.join(timeout=max(5, min(int(wait_s or 100), 240)))
        _done = bool(_SYNC_REC.get("done"))
        return {"started": True, "done": _done,
                "results": list(_SYNC_REC.get("results") or []),
                "coverage": _SYNC_REC.get("coverage") if _done else None,
                "note": "" if _done else
                        ("Fyers slow/rate-limited - sync background me chalta "
                         "rahega; missing dates agle run par resume honge")}
    except Exception as e:
        try:
            _SYNC_REC["running"] = False
        except Exception:
            pass
        return {"started": False, "error": str(e)[:200]}


@router.get("/recorded-sync/status")
def recorded_sync_status():
    """Recorded option-data sync status: manual run (background) + daily
    auto-sync retry state + saved-data coverage. Kuch bhi trigger nahi karta."""
    out = {}
    try:
        out["manual"] = {"running": bool(_SYNC_REC.get("running")),
                         "done": bool(_SYNC_REC.get("done")),
                         "started_at": _SYNC_REC.get("started_at") or "",
                         "results": list(_SYNC_REC.get("results") or [])[-6:]}
    except Exception:
        out["manual"] = {}
    try:
        from core.services.intraday_option_store import sync_status
        out["auto"] = sync_status()
    except Exception as e:
        out["auto"] = {"error": str(e)[:150]}
    return out


@router.post("/bse-option-sync")
def bse_option_sync(start_date: str = "", end_date: str = ""):
    """BSE bhavcopy se REAL SENSEX/BANKEX option premiums import karo.

    NSE bhavcopy NIFTY/BANKNIFTY/FINNIFTY/MIDCPNIFTY hi deta hai — SENSEX
    (BSE index) ke option premiums isi endpoint se aate hain. Fyers /data/
    history expired contracts nahi deta, isliye SENSEX backtests pehle
    `no_real_option_premium` se 0 trades dete the. Background thread —
    progress /api/broker/bse-option-sync/status se dekho.
    """
    try:
        from core.services.bse_option_sync import sync_async
        return sync_async(start_date, end_date)
    except Exception as e:
        return {"started": False, "error": str(e)[:200]}


@router.get("/bse-option-sync/status")
def bse_option_sync_status():
    try:
        from core.services.bse_option_sync import sync_status
        return sync_status()
    except Exception as e:
        return {"error": str(e)[:200]}


@router.post("/nse-option-sync")
async def nse_option_sync():
    """NSE official F&O bhavcopy se REAL index-option premiums bhavcopy_data
    me laao (ATM +/- 3 steps of spot per index, CE/PE, weekly+monthly expiry).

    Fyers ke expired-option limitation ki wajah se ye primary path hai.
    Background thread; progress: GET /api/broker/nse-option-sync/status"""
    try:
        from core.services.nse_option_sync import sync_async
        return sync_async(start_date="2026-01-01")
    except Exception as e:
        return {"started": False, "error": str(e)[:200]}


@router.get("/nse-option-sync/status")
def nse_option_sync_status():
    """NSE option-premium sync ki progress."""
    try:
        from core.services.nse_option_sync import sync_status
        return sync_status()
    except Exception as e:
        return {"state": "error", "error": str(e)[:200]}


@router.post("/stock-history-sync")
async def stock_history_sync():
    """Top F&O stocks (FNO_STOCKS, ~92 symbols) ke daily OHLC 1-year Supabase
    bhavcopy_data me laao (SPOT rows - engine stock backtests par use karta
    hai). Idempotent.
    Background thread; progress: GET /api/broker/stock-history-sync/status"""
    try:
        from core.services.stock_history_sync import sync_async
        return sync_async()
    except Exception as e:
        return {"started": False, "error": str(e)[:200]}


@router.get("/stock-history-sync/debug")
def stock_history_sync_debug():
    """Temp diagnostic - _set_status को सीधे call karke error force karta hai."""
    try:
        from core.services import stock_history_sync as shs
        from core.models.database import Database
        db = Database.get_instance()
        try:
            row = db.fetch_one("SELECT setting_key, updated_at FROM settings WHERE setting_key='stock_history_sync_status'")
            cur = row.get("setting_value") if row else "row MISSING"
        except Exception as e:
            cur = f"SELECT FAIL: {e}"
        try:
            shs._set_status({"state": "debug_test"})
            post = shs.sync_status()
        except Exception as e:
            post = f"_set_status/sync_status FAIL: {e}"
        return {"row_before": cur, "post": post, "top_stocks_len": len(shs.TOP_STOCKS)}
    except Exception as e:
        return {"error": str(e)[:400]}


@router.get("/stock-history-sync/status")
def stock_history_sync_status():
    """Stock OHLC sync ki progress (stage, counts, symbols_ok/failed, rows_stored)."""
    try:
        from core.services.stock_history_sync import sync_status
        return sync_status()
    except Exception as e:
        return {"state": "error", "error": str(e)[:200]}


@router.get("/sync-historical/status")
def sync_historical_status():
    """Fyers history sync ki progress (stage, counts, coverage, errors)."""
    try:
        from core.services.fyers_history_sync import sync_status
        return sync_status()
    except Exception as e:
        return {"state": "error", "error": str(e)[:200]}


@router.post("/refresh-tokens")
async def refresh_tokens():
    results = {}
    for key in BROKER_ORDER:
        try:
            results[key] = await _refresh_one(key)
        except Exception as e:
            results[key] = {"success": False,
                            "error": f"refresh crash: {str(e)[:150]}"}
    return {"success": True, "results": results}


async def _refresh_one(key):
    config = _get_config(key)
    if not config:
        return {"success": False, "error": "Not configured"}
    if key == "fyers":
        fy = _fyers_client(config)
        if not fy.refresh_token:
            return {"success": False, "error": "No refresh token - OAuth login again"}
        result = await fy.refresh_access_token()
        if result["success"]:
            config["access_token"] = fy.access_token
            if fy.refresh_token:
                config["refresh_token"] = fy.refresh_token
            _save_config("fyers", config)
            return {"success": True, "message": "Token refreshed"}
        if result.get("sebi_disabled") or _is_sebi_refresh_error(result.get("error")):
            # Fyers ne refresh-token API band ki hai (SEBI guideline) -
            # ab seedhe HEADLESS AUTO-LOGIN (TOTP+PIN) try karo.
            try:
                from core.services.fyers_auto_login import auto_login as _al
                _alr = await _al(config)
                if _alr.get("success") and _alr.get("access_token"):
                    config["access_token"] = _alr["access_token"]
                    if _alr.get("refresh_token"):
                        config["refresh_token"] = _alr["refresh_token"]
                    _save_config("fyers", config)
                    return {"success": True,
                            "message": "AUTO-LOGIN ok (TOTP+PIN) — daily naya token, login ki zaroorat nahi"}
                return {"success": False,
                        "error": (f"Refresh SEBI-blocked + AUTO-LOGIN fail: "
                                  f"{str(_alr.get('error') or '')[:180]}. "
                                  f"fy_id/totp_secret/pin Fyers card me bharo.")}
            except Exception as _ex:
                return {"success": False,
                        "error": f"Refresh SEBI-blocked, auto-login crash: {str(_ex)[:120]}"}
        return {"success": False, "error": result["error"]}
    if key == "angel":
        # OAuth mode: access_token exists but no password
        if config.get("access_token") and not config.get("password"):
            return {"success": True, "message": "Token cached (OAuth mode)"}
        return {"success": bool(config.get("access_token")), "message": "Tokens cached"}
    return {"success": False, "error": "no refresh flow"}


_TOKEN_CHECK_TS = {}
_TOKEN_CHECK_RES = {}


@router.get("/token-status")
async def token_status():
    """Real validity: the broker token is pinged live (60s cache) so the UI
    never shows 'Connected' for an expired token."""
    import time as _tt
    status = {}
    try:
        _keys = list(BROKER_DEFAULTS)
    except Exception as e:
        return {"success": False, "status": {}, "error": str(e)[:200]}
    for key in _keys:
        try:
            config = _get_config(key)
        except Exception as e:
            status[key] = {"valid": False, "expires_at": "",
                           "detail": f"config error: {str(e)[:120]}"}
            continue
        tok = str(config.get("access_token", "") or "")
        if not (tok and not tok.startswith(("SIM-", "ANG-"))):
            status[key] = {"valid": False, "expires_at": "", "detail": "not connected"}
            continue
        if key == "fyers":
            # Live ping (profile) so 'Connected' never means 'token saved but dead'
            try:
                if _tt.time() - _TOKEN_CHECK_TS.get(key, 0) < 60 and key in _TOKEN_CHECK_RES:
                    status[key] = _TOKEN_CHECK_RES[key]
                    continue
                fy = _fyers_client(config)
                v = await fy.validate()
                res = {"valid": bool(v.get("success")), "expires_at": "",
                       "detail": str(v.get("detail") or v.get("error") or "")[:150]}
                if v.get("success") and fy.refreshed and fy.access_token:
                    config["access_token"] = fy.access_token
                    if fy.refresh_token:
                        config["refresh_token"] = fy.refresh_token
                    _save_config("fyers", config)
                    res["detail"] = "token valid (auto-refreshed)"
                _TOKEN_CHECK_TS[key] = _tt.time()
                _TOKEN_CHECK_RES[key] = res
                status[key] = res
            except Exception as e:
                status[key] = {"valid": False, "expires_at": "", "detail": str(e)[:120]}
        else:
            status[key] = {"valid": True, "expires_at": "", "detail": "saved (OAuth mode)"}
    return {"success": True, "status": status}


@router.post("/account")
async def view_account(req: ConnectRequest):
    if req.broker not in BROKER_DEFAULTS and req.broker not in BROKER_INTERNAL:
        return {"success": False, "error": "Invalid broker"}
    config = _get_config(req.broker)
    if not config:
        return {"success": False, "error": "Not connected. Click Setup first."}

    if req.broker == "fyers" and config.get("access_token"):
        fy = _fyers_client(config)
        funds = await fy.get_funds()
        positions = await fy.get_positions()
        holdings = await fy.get_holdings()
        if fy.refreshed and fy.access_token:
            config["access_token"] = fy.access_token
            if fy.refresh_token:
                config["refresh_token"] = fy.refresh_token
            _save_config("fyers", config)
        return {
            "success": True,
            "funds": funds.get("data", {}).get("fund_limit", [{}])[0] if funds.get("data", {}).get("fund_limit") else {"message": "Live fetch pending"},
            "positions": positions.get("data", []) if positions.get("data") else [],
            "holdings": holdings.get("data", []) if holdings.get("data") else [],
            "orders": [],
        }

    if req.broker == "shoonya" and config.get("access_token"):
        # Simulated account data
        return {
            "success": True,
            "funds": {"available_margin": 100000, "used_margin": 20000},
            "positions": [{"symbol": "NIFTY", "quantity": 25, "average_price": 24500}],
            "holdings": [{"symbol": "RELIANCE", "quantity": 5, "average_price": 2500}],
            "orders": [],
        }

    if req.broker == "angel" and config.get("access_token"):
        # Simulated Angel account
        return {
            "success": True,
            "funds": {"available_margin": 50000, "used_margin": 10000},
            "positions": [{"symbol": "NIFTY", "quantity": 15}],
            "holdings": [{"symbol": "TCS", "quantity": 3}],
            "orders": [],
        }

    return {
        "success": True,
        "funds": {"available_margin": 0, "used_margin": 0},
        "positions": [],
        "holdings": [],
        "orders": [],
    }


async def _estimate_margin(broker: str, cfg: dict, preview: dict,
                           symbol: str, opt: str, strike: float) -> dict:
    """Required margin preview per broker (dry-run only, never orders).
    Fyers/Angel: best-effort official endpoints.
    Shoonya: no public margin API -> unavailable note."""
    def _num(x):
        try:
            return round(float(x), 2)
        except Exception:
            return None

    def _pick_margin(obj):
        if not isinstance(obj, dict):
            return None
        for k in ("totalMargin", "total_margin", "totalmargin", "marginRequired",
                  "margin_required", "requiredMargin"):
            v = _num(obj.get(k))
            if v:
                return v
        span = _num(obj.get("spanMargin", obj.get("span_margin", 0))) or 0
        expo = _num(obj.get("exposureMargin", obj.get("exposure_margin", 0))) or 0
        if span or expo:
            return round(span + expo, 2)
        return None

    # Premium estimate for price-sensitive calculators
    px = 0.0
    try:
        from core.models.trade_model import TradeModel as _TM
        px = float(_TM().get_option_premium(
            symbol, opt, strike, preview.get("expiry", "")) or 0)
    except Exception:
        px = 0.0
    if px <= 0:
        try:
            from core.services.live_market_data import LiveMarketData as _LM
            from utils.helpers import model_premium as _mp
            spot = _LM().get_spot_price(symbol)
            px = float(_mp(spot or strike, strike, 7, opt, symbol=symbol)) if spot else 50.0
        except Exception:
            px = 50.0
    qty = int(preview.get("quantity", 0) or 0)
    side = str(preview.get("side", "BUY")).upper()

    if broker == "fyers":
        try:
            from core.services.broker_fyers import FyersV3
            c = cfg or {}
            fy = FyersV3(app_id=c.get("app_id", ""), secret_key=c.get("secret", ""),
                         redirect_uri=c.get("redirect_uri", ""),
                         access_token=c.get("access_token", ""),
                         refresh_token=c.get("refresh_token", ""))
            res = await fy._request("POST", "/api/v3/margins", data={
                "symbol": preview.get("symbol", ""), "qty": qty,
                "type": 1, "side": 1 if side == "BUY" else -1,
                "productType": "INTRADAY", "limitPrice": px, "stopPrice": 0,
                "validity": "DAY", "disclosedQty": 0, "offlineOrder": False,
            })
            if res.get("success"):
                m = _pick_margin(res.get("data") or {})
                if m:
                    return {"required": m, "note": "Fyers margin estimate"}
            return {"required": None,
                    "note": f"Fyers margin unavailable ({str(res.get('error', ''))[:100]})"}
        except Exception as e:
            return {"required": None, "note": f"Fyers margin error: {str(e)[:100]}"}

    if broker == "angel":
        try:
            from core.services.broker_angel_live import AngelLive
            c = cfg or {}
            an = AngelLive(api_key=c.get("api_key", ""), client_code=c.get("client_code", ""),
                           password=c.get("password", ""), totp_secret=c.get("totp_secret", ""))
            an.jwt = c.get("access_token", "")
            res = await an._post("/rest/secure/angelbroking/margin/v1/batch", {"positionList": [{
                "exchange": "NFO", "symboltoken": str(preview.get("symboltoken", "")),
                "tradingsymbol": preview.get("symbol", ""), "transactiontype": side,
                "quantity": str(qty), "price": str(px),
                "producttype": preview.get("product", "INTRADAY"),
                "triggerprice": "0",
            }]})
            if res.get("success"):
                data = res.get("data") or {}
                rows = data if isinstance(data, list) else data.get("data") or []
                row = rows[0] if rows else data
                m = _pick_margin(row if isinstance(row, dict) else {})
                if m:
                    return {"required": m, "note": "Angel margin estimate"}
            return {"required": None,
                    "note": f"Angel margin unavailable ({str(res.get('error', ''))[:100]})"}
        except Exception as e:
            return {"required": None, "note": f"Angel margin error: {str(e)[:100]}"}

    return {"required": None, "note": "Shoonya has no public margin API — check RMS/Span in app"}


class MarginPreviewRequest(BaseModel):
    symbol: str
    option_type: str = "CE"
    transaction_type: str = "BUY"
    quantity: int = 1
    strike: float = 0
    expiry: str = ""
    trade_type: str = "intraday"
    mode: str = "paper"  # paper | live
    broker: str = ""


@router.post("/margin-preview")
async def margin_preview(req: MarginPreviewRequest):
    """Har order window me required margin dikhane ke liye.
    live + Fyers connected => official margin calculator.
    paper / no-broker => honest local estimate (BUY = premium×qty exact,
    SELL = ~12% underlying SPAN estimate). Kabhi order nahi lagata."""
    try:
        from utils.helpers import get_lot_size, get_strike_step, model_premium
        symbol = (req.symbol or "").upper()
        if not symbol:
            return {"error": "Symbol required"}
        opt = str(req.option_type or "CE").upper()
        txn = str(req.transaction_type or "BUY").upper()
        lots = max(1, int(req.quantity or 1))
        lot = get_lot_size(symbol)
        strike = float(req.strike or 0)
        if strike <= 0:
            try:
                from core.services.live_market_data import LiveMarketData as _LM
                spot0 = _LM().get_spot_price(symbol) or 0
                step0 = get_strike_step(symbol)
                strike = round(spot0 / step0) * step0 if spot0 and step0 else 0
            except Exception:
                strike = 0
        if strike <= 0:
            return {"error": "Strike required"}
        # Premium (local pricer, no order)
        px = 0.0
        try:
            from core.models.trade_model import TradeModel as _TM
            px = float(_TM().get_option_premium(symbol, opt, strike, req.expiry or "") or 0)
        except Exception:
            px = 0.0
        if px <= 0:
            try:
                from core.services.live_market_data import LiveMarketData as _LM2
                spot1 = _LM2().get_spot_price(symbol) or 0
                px = float(model_premium(spot1 or strike, strike, 7, opt, symbol=symbol)) if spot1 else 0.0
            except Exception:
                px = 0.0
        total_qty = lots * lot
        # LIVE + Fyers connected => official margin calculator
        if str(req.mode or "").lower() == "live":
            try:
                want = (req.broker or "").lower() or _auto_live_broker() or "fyers"
                if want == "fyers" and _real_token("fyers"):
                    from core.services.symbol_resolver import resolve_contract
                    _res = await resolve_contract("fyers", _get_config("fyers") or {},
                                                  symbol, req.expiry or "weekly", strike, opt)
                    if _res.get("ok"):
                        _tt = str(req.trade_type or "intraday").lower()
                        _pv = {"quantity": total_qty, "side": txn,
                               "symbol": (_res.get("refs") or {}).get("symbol", ""),
                               "expiry": _res.get("expiry_used", ""),
                               "product": "MARGIN" if _tt == "positional" else "INTRADAY"}
                        m = await _estimate_margin("fyers", _get_config("fyers") or {}, _pv, symbol, opt, strike)
                        if m.get("required"):
                            _naked = (txn == "SELL")
                            return {"required": m["required"], "source": "fyers-official",
                                    "premium": round(px, 2), "lot_size": lot, "total_qty": total_qty,
                                    "naked": _naked,
                                    "note": "Fyers SPAN+exposure (official)" + (" NAKED SELL: unlimited loss possible - hedge lagao" if _naked else "")}
            except Exception as e:
                return {"required": None, "premium": round(px, 2),
                        "note": f"Fyers margin unavailable: {str(e)[:100]}"}
        # Local estimate (paper ya no-broker): BUY exact, SELL ~SPAN
        if txn == "BUY":
            return {"required": round(px * total_qty, 2), "source": "estimate",
                    "premium": round(px, 2), "lot_size": lot, "total_qty": total_qty,
                    "naked": False,
                    "note": "BUY me premium×qty hi lagta hai (exact)"}
        base = strike or px
        return {"required": round(0.12 * base * total_qty, 2), "source": "estimate",
                "premium": round(px, 2), "lot_size": lot, "total_qty": total_qty,
                "naked": True,
                "note": "SELL estimate ~12% underlying (SPAN approx, broker se confirm karo). NAKED SELL: unlimited loss possible - hedge (spread) lagao"}
    except Exception as e:
        return {"error": f"Margin preview failed: {e}"[:200]}


def _round_tick(px: float, tick: float = 0.05) -> float:
    try:
        return round(round(float(px) / tick) * tick, 2)
    except Exception:
        return 0.0


def _tpsl_offsets(ref_px, sl_level, tp_level, txn):
    """Fyers TPSL offsets (points from entry) from absolute premium levels.

    Fyers Python SDK spec: stopLoss/takeProfit are OFFSETS relative to
    entry (legType 1 = points), NOT absolute prices. Pehle absolute level
    seedha bhej diya jata tha (entry 100, SL level 70 -> broker ko "70
    points door" samjha = asli SL 30 par). Ab: BUY sl_off=ref-level,
    tp_off=level-ref; SELL ulte. Direction galat / ref gayab ho to 0
    (broker ko kuch na bhejo - app ka apna SL/TP monitor handle karega).
    Returns (sl_offset, tp_offset), tick-rounded to 0.05."""
    try:
        ref = float(ref_px or 0)
        sl = float(sl_level or 0)
        tp = float(tp_level or 0)
    except Exception:
        return 0.0, 0.0
    if ref <= 0:
        return 0.0, 0.0
    _buy = str(txn or "BUY").upper() != "SELL"
    sl_off = (ref - sl) if (_buy and sl > 0) else ((sl - ref) if (not _buy and sl > 0) else 0.0)
    tp_off = (tp - ref) if (_buy and tp > 0) else ((ref - tp) if (not _buy and tp > 0) else 0.0)
    sl_off = _round_tick(sl_off) if sl_off > 0 else 0.0
    tp_off = _round_tick(tp_off) if tp_off > 0 else 0.0
    if sl_off <= 0:
        sl_off = 0.0
    if tp_off <= 0:
        tp_off = 0.0
    return sl_off, tp_off


# ---------------------------------------------------------------------------
# MARGIN GUARD (REAL MONEY): Fyers ne aaj 12 orders "Margin Shortfall:
# Available INR 0.00" par REJECT kiye - har signal par ek rejected order.
# Ab: (a) order bhejne se PEHLE available margin check, (b) friendly reason,
# (c) 3 consecutive margin rejects par us strategy ka LIVE auto-HALT (spam
# band, user funds deposit karke Live ON dobara kar sakta hai).
# ---------------------------------------------------------------------------
_MARGIN_CACHE = {"ts": 0.0, "val": None, "ok": False}
_MARGIN_TTL = 30.0  # seconds


def _margin_halt_key(strat_id: int) -> str:
    return f"live_margin_halt_{int(strat_id)}"


def _margin_fail_key(strat_id: int) -> str:
    return f"live_margin_fails_{int(strat_id)}"


def _setting_get(key: str, default: str = "") -> str:
    try:
        from core.models.database import Database
        row = Database.get_instance().fetch_one(
            "SELECT setting_value FROM settings WHERE setting_key=?", [key])
        return str((row or {}).get("setting_value") or default)
    except Exception:
        return default


def _setting_set(key: str, value: str):
    try:
        from core.models.database import Database
        db = Database.get_instance()
        row = db.fetch_one("SELECT setting_key FROM settings WHERE setting_key=?", [key])
        if row:
            db.execute(
                "UPDATE settings SET setting_value=?, updated_at=CURRENT_TIMESTAMP WHERE setting_key=?",
                [value, key])
        else:
            db.execute(
                "INSERT INTO settings (setting_key, setting_value, updated_at) VALUES (?,?,CURRENT_TIMESTAMP)",
                [key, value])
    except Exception:
        pass


def _live_halt_reason(strat_id: int) -> str:
    """Empty string = no halt. Otherwise human-readable reason."""
    if not strat_id:
        return ""
    return _setting_get(_margin_halt_key(int(strat_id)), "").strip()


def _clear_live_halt(strat_id: int):
    if not strat_id:
        return
    _setting_set(_margin_halt_key(int(strat_id)), "")
    _setting_set(_margin_fail_key(int(strat_id)), "0")


def _is_margin_rejection(msg: str) -> bool:
    m = str(msg or "").lower()
    return ("margin shortfall" in m or "insufficient" in m
            or "avail:inr 0.00" in m or "avail: inr 0.00" in m
            or "insufficient funds" in m or "margin blocked" in m
            or "funds unavailable" in m)


def _friendly_margin_error(msg: str) -> str:
    """Fyers margin-shortfall message ko actionable banao."""
    need = ""
    avail = ""
    raw = str(msg or "")
    try:
        import re as _re
        _m = _re.search(r"shortfall[:\s]*inr\s*([\d,]+)", raw, _re.I)
        if _m:
            need = _m.group(1)
        _m2 = _re.search(r"available[:\s]*inr\s*([\d,.]+)", raw, _re.I)
        if _m2:
            avail = _m2.group(1)
    except Exception:
        pass
    parts = ["Fyers margin shortfall - order place nahi hua (broker par koi position nahi)."]
    if need:
        parts.append(f"Required margin: INR {need}.")
    if avail:
        parts.append(f"Available: INR {avail}.")
    parts.append("Fyers app/portal me funds deposit karo aur F&O (F&O intraday) segment "
                 "active karo; phir strategy ka Live ON dobara dabao.")
    return " ".join(parts)


def _note_margin_rejection(strat_id: int, msg: str) -> str:
    """PEHLE margin reject par hi LIVE HALT (user rule 17-12): ek rejected
    order ke baad 3 baar dobara order na jaye. Pehle 3 reject tak wait karte
    the - broker me har symbol 3 baar dikhta tha. Ab 1 hi order, reject hone
    par live band (funds add karke Live ON dobara dabana padta hai)."""
    try:
        sid = int(strat_id or 0)
    except Exception:
        sid = 0
    if not sid:
        return ""
    reason = _friendly_margin_error(msg)
    try:
        from routes.strategies import _strat_live_key
        _setting_set(_strat_live_key(sid), "0")
    except Exception:
        pass
    _setting_set(_margin_halt_key(sid), reason)
    _setting_set(_margin_fail_key(sid), "1")
    return (reason + " (Live auto-HALT: margin reject par turant band - "
            "3 baar repeat nahi. Funds deposit karke Live ON dobara karo.)")


async def _fyers_available_margin(max_age: float = _MARGIN_TTL):
    """Fyers available margin (cached) - None = pata nahi chala."""
    import time as _t
    try:
        if (_t.time() - float(_MARGIN_CACHE.get("ts") or 0)) < max_age:
            return _MARGIN_CACHE.get("val")
    except Exception:
        pass
    val = None
    try:
        from core.services.broker_fyers import FyersV3
        cfg = _get_config("fyers") or {}
        fy = FyersV3(app_id=cfg.get("app_id", ""), secret_key=cfg.get("secret", ""),
                     redirect_uri=cfg.get("redirect_uri", ""),
                     access_token=cfg.get("access_token", ""))
        res = await fy.get_available_margin()
        val = res.get("available_margin")
    except Exception:
        val = None
    _MARGIN_CACHE["ts"] = _t.time()
    _MARGIN_CACHE["val"] = val
    return val


async def _broker_limit_price(symbol: str, opt: str, strike: float, exp_ymd: str, txn: str,
                              buffer_mult: float = 1.0, cross: bool = False,
                              quick: bool = False):
    """LIMIT price = the SHARED contract LTP (contract_pricer) + SAFE side
    buffer (user fix: market-order wild slippage band).

    Yahi wahi pricer hai jo paper trade use karta hai (contract_pricer.
    entry_price) - isliye paper aur live EK HI reference price par land
    karte hain. Buffer upar/neeche side ke hisaab se:
      BUY  = LTP + buffer   (fill hone layak, par outlier spike se door)
      SELL = LTP - buffer   (under-value fill nahi)
    buffer = max(3 exchange ticks (0.15), LTP ka 0.5%), cap 2.0;
    buffer_mult (retry) se double hota hai. Result 0.05 tick pe ROUNDED
    (exchange tick-size rule).

    cross=True (IOC retry ka LAST attempt): top-of-book CROSS price -
      BUY  = best ASK   (turant fill; market-order jaisa par price-bound)
      SELL = best BID
    (Plan Step-3 ka ulta mapping - SELL=ask - galat tha: wahan order rest
    hota, kabhi fill nahi hota. Wide-spread cheap stock options (bid 1.4 /
    ask 2.5) mein sirf cross par hi fill milta hai.) Junk ask/bid (LTP ka
    3x + 0.5) par cross ki jagah buffered price hi jaata hai.

    STRICT: sirf LIVE quote source (broker-quote / nse-chain / cache) par
    LIMIT banta hai. Model/DB-close fallback price par LIMIT kabhi nahi -
    None return (caller MARKET fail-open karta hai). Wajah: stock option
    par quote fail hone se LIMIT Rs 1.65 (model floor Rs 1.5 + buffer) ban
    raha tha jabki asli premium Rs 40+ tha -> broker reject / galat fill."""
    import logging as _lgb, time as _tb
    _t_start = _tb.time()
    ltp = 0.0
    src = ""
    try:
        if quick:
            # fast_limit: paper/chain jo LTP dikhate hain wahi _PRICE_CACHE
            # me hota hai (10s TTL). Usi tick ko LIMIT banao -> EXACT parity
            # aur koi network call nahi (fresh quote 10-12s me timeout deta
            # tha -> MARKET fail-open). Cache miss par direct quote fallback.
            try:
                from core.services.contract_pricer import _PRICE_CACHE, _PRICE_TTL
                _pk = (f"{str(symbol).upper()}_{float(strike)}_"
                       f"{str(opt).upper()[:2]}_{str(exp_ymd or '')[:10]}")
                _hit = _PRICE_CACHE.get(_pk)
                # 30s tak ka real tick bhi LIMIT ke layak (10s se upar
                # expiry par MARKET fail-open ho jata tha).
                if _hit and (_tb.time() - float(_hit[0])) < 30:
                    _cv = float(_hit[1] or 0)
                    if _cv > 0:
                        ltp, src = _cv, "paper-cache"
            except Exception:
                pass
            if ltp <= 0:
                # Cache miss: single direct Fyers quote (paper bhi yahi
                # source use karti hai).
                try:
                    import asyncio as _aoq2
                    from core.services.contract_pricer import (
                        _fyers_auth as _faq, _fyers_quotes_raw as _fqr,
                        _fy_quote_rows as _fqrows)
                    from core.services.symbol_resolver import _fyers_symbol as _fsymq
                    _appq, _tokq = _faq()
                    _fsymq_s = _fsymq(symbol, exp_ymd, float(strike), str(opt).upper())
                    # Single quote call (/data/quotes pe 200 milta hai).
                    _bodyq = await _aoq2.wait_for(
                        _aoq2.to_thread(_fqr, _fsymq_s, _appq, _tokq), timeout=10.0)
                    _nodeq = _fqrows(_bodyq).get(_fsymq_s) or {}
                    _vq2 = float(_nodeq.get("lp", 0) or 0)
                    if _vq2 > 0:
                        ltp, src = _vq2, "fyers-quote"
                except Exception:
                    pass
            if ltp <= 0:
                # Quote unavailable: order-book LTP fallback (alag endpoint).
                try:
                    import asyncio as _aoq
                    from core.services.symbol_resolver import _fyers_symbol as _fsq
                    _want = _fsq(symbol, exp_ymd, float(strike), str(opt).upper())
                    _fyq = _fyers_client(_get_config("fyers") or {})
                    _obq = await _aoq.wait_for(_fyq.get_order_book(), timeout=6.0)
                    _rowsq = ((_obq or {}).get("data") or {}).get("orderBook") or []
                    for _rq in (_rowsq if isinstance(_rowsq, list) else []):
                        if str(_rq.get("symbol") or "") != _want:
                            continue
                        for _fq in ("lp", "ltp", "lastPrice"):
                            try:
                                _vq = float(_rq.get(_fq, 0) or 0)
                            except Exception:
                                _vq = 0
                            if _vq > 0:
                                ltp = _vq
                                src = "order-book"
                                break
                        if ltp > 0:
                            break
                except Exception:
                    ltp, src = 0.0, ""
        else:
            from core.services.contract_pricer import get_contract_ltps
            _srcs = {}
            # FIX (18-12): fresh=True - 10s price-cache READ skip karo. Purana
            # fresh=False cached tick se LIMIT banta tha jabki paper/dashboard
            # fresh tick dikhate the -> LIMIT LTP se 15-20% upar gaya.
            _res = get_contract_ltps(symbol, [(strike, opt)], exp_ymd,
                                     fresh=True, sources=_srcs)
            for _v in _res.values():
                ltp = float(_v or 0)
                break
            for _v in _srcs.values():
                src = str(_v or "")
                break
    except Exception:
        ltp, src = 0.0, ""
    # Sirf REAL live tick se LIMIT banta hai. 'cache'/'db-close'/'model'
    # stale/synthetic ho sakte hain - in par LIMIT nahi (MARKET fail-open).
    # paper-cache = 10s TTL wala real quote tick jo paper/chain dikha rahe
    # hain (fast_limit me yahi LIMIT ka source hai - exact parity).
    if ltp <= 0 or src not in ("broker-quote", "nse-chain", "order-book",
                               "paper-cache"):
        _lgb.getLogger(__name__).warning(
            "LIMIT SKIP %s %s%s %s: no fresh real LTP (src=%s, ltp=%s)" %
            (symbol, strike, opt, exp_ymd, src, ltp))
        return None
    # FIX (18-12): LIMIT = FRESH LTP, tick-rounded. Koi buffer/cross nahi aur
    # upar ki taraf koi clamp nahi - broker LIMIT kabhi LTP se upar nahi jata.
    _limit = max(0.05, _round_tick(ltp))
    _lgb.getLogger(__name__).info(
        "LIMIT QUOTE %s %s%s %s txn=%s src=%s ltp=%.2f limit=%.2f quote_ms=%d" %
        (symbol, strike, opt, exp_ymd, txn, src, ltp, _limit,
         int((_tb.time() - _t_start) * 1000)))
    return _limit


def _angel_direct_ltp(symbol: str, strike: float, opt: str, expiry_ymd: str) -> float:
    """Angel/Bigul resolved contract ka REAL LTP (order se pehle)."""
    try:
        from core.services.contract_pricer import _angel_batch_ltp
        m = _angel_batch_ltp(symbol, [(float(strike), str(opt).upper())], expiry_ymd)
        for v in m.values():
            f = float(v or 0)
            if f > 0:
                return f
    except Exception:
        pass
    return 0.0


def _strategy_sltp_from_db(strategy_id):
    """Read a strategy's saved SL/TP (the ONLY source used by execution).

    Priority per field: percent key -> rupee key. Returns
    (sl, sl_unit, tp, tp_unit); any of them None when the strategy has not
    saved a value (caller then keeps its own value). Editing SL/TP on the
    strategy card immediately changes the next Fyers order.
    """
    if not strategy_id:
        return None, None, None, None
    try:
        row = Database.get_instance().fetch_one(
            "SELECT risk_management FROM strategies WHERE id=?",
            [int(strategy_id)])
    except Exception:
        return None, None, None, None
    if not row:
        return None, None, None, None
    try:
        rm = json.loads(row.get("risk_management") or "{}")
    except Exception:
        rm = {}
    if not isinstance(rm, dict):
        rm = {}

    def _pick(pct_key, rs_key):
        try:
            p = rm.get(pct_key)
            if p not in (None, "", 0, 0.0) and float(p) > 0:
                return float(p), "pct"
        except Exception:
            pass
        try:
            r = rm.get(rs_key)
            if r not in (None, "", 0, 0.0) and float(r) > 0:
                return float(r), "rs"
        except Exception:
            pass
        return None, None

    dsl, dsl_u = _pick("daily_stop_loss_pct", "daily_stop_loss")
    dtp, dtp_u = _pick("daily_take_profit_pct", "daily_take_profit")
    return dsl, dsl_u, dtp, dtp_u


def _latest_paper_entry(strategy_id: int, symbol: str, opt: str) -> dict:
    """Latest PAPER entry of the same strategy+symbol+option (price parity
    check between paper and live). {} = no paper trade yet."""
    try:
        from core.models.database import Database
        db = Database.get_instance()
        if strategy_id:
            row = db.fetch_one(
                "SELECT entry_price, entry_date, strike_price, expiry_date, id "
                "FROM paper_trades WHERE strategy_id=? AND symbol=? AND option_type=? "
                "ORDER BY id DESC LIMIT 1",
                [int(strategy_id), str(symbol or "").upper(), str(opt or "").upper()])
        else:
            row = db.fetch_one(
                "SELECT entry_price, entry_date, strike_price, expiry_date, id "
                "FROM paper_trades WHERE symbol=? AND option_type=? "
                "ORDER BY id DESC LIMIT 1",
                [str(symbol or "").upper(), str(opt or "").upper()])
        if not row:
            return {}
        return {"entry_price": float(row.get("entry_price") or 0),
                "entry_date": str(row.get("entry_date") or ""),
                "strike": float(row.get("strike_price") or 0),
                "expiry": str(row.get("expiry_date") or ""),
                "trade_id": row.get("id")}
    except Exception:
        return {}

def _paper_mirror_insert(strategy_id, tm, adj, costs, _dt, lots, lot, symbol,
                         opt, strike, exp_ymd, txn, sl, tp, sl_unit="rs", tp_unit="rs"):
    """LIVE order ka PAPER mirror (user rule: Paper + Live dono ON to DONO
    orders). Live insert ke turant baad strategy_id se PAPER trade bhi likhi
    jati hai - entry_price bilkul live `adj` ke barabar (ek hi reference
    price par sync). Sirf ACTIVE strategy par mirror chalta hai (paper OFF
    = status paused), aur KOI bhi failure SILENT nahi: (paper_tid, note)
    wapas - note place-live response ke paper_mirror_note field me dikhega,
    jisse user ko turant pata chalta hai paper copy kyun nahi bana (pehle
    `except: pass` tha - paper gayab + wajah bhi chhup jati thi)."""
    try:
        sid = int(strategy_id or 0)
    except Exception:
        sid = 0
    if not sid:
        return 0, "strategy_id nahi mila - paper mirror skip"
    try:
        from core.models.database import Database as _DBm
        _srow = _DBm.get_instance().fetch_one("SELECT status FROM strategies WHERE id=?", [sid])
        if not _srow:
            return 0, f"strategy {sid} DB me nahi mili - paper mirror skip"
        _status = str(_srow.get("status") or "").lower()
        if _status and _status != "active":
            return 0, f"strategy status='{_srow.get('status')}' (Paper Trade OFF?) - paper mirror skip"
        try:
            paper_tid = tm.insert_trade({
                "symbol": symbol, "option_type": opt, "strike_price": strike,
                "expiry_date": exp_ymd, "transaction_type": txn,
                "quantity": lots, "lot_size": lot, "entry_price": adj,
                "stop_loss": float(sl or 0), "target": float(tp or 0),
                "sl_unit": sltp_unit(sl_unit), "tp_unit": sltp_unit(tp_unit),
                "total_cost": float(costs.get("total", 0) or 0),
                "entry_date": _dt.datetime.now().strftime("%Y-%m-%d"),
                "trade_mode": "paper", "broker_order_id": "",
                "strategy_id": sid,
            })
            return int(paper_tid or 0), ""
        except Exception as e:
            import traceback
            traceback.print_exc()
            return 0, f"paper mirror insert FAIL: {str(e)[:80]}"
    except Exception as e:
        import traceback
        traceback.print_exc()
        return 0, f"paper mirror check fail: {str(e)[:80]}"


@router.get("/live-diagnose")
async def live_diagnose(symbol: str = "NIFTY", strike: float = 25850,
                        option_type: str = "CE", expiry: str = "2026-12-22"):
    """READ-ONLY: koi order NAHI bhejta. Live-order chain ke har step ka
    timing/result dikhata hai - taaki 62s/502 ki asli jagah pakdi ja sake."""
    import time as _td
    out = {"symbol": symbol, "steps": {}}
    t0 = _td.time()

    def _step(name, val):
        out["steps"][name] = {"sec": round(_td.time() - t0, 1), "value": str(val)[:300]}

    try:
        out["token_present"] = bool(_get_config("fyers").get("access_token"))
    except Exception as e:
        out["token_present"] = f"ERR {e}"
    _step("config", "done")
    try:
        from core.services.symbol_resolver import _fyers_expiries
        from core.services.broker_fyers import FyersV3
        cfg = _get_config("fyers") or {}
        fy = FyersV3(app_id=cfg.get("app_id", ""), secret_key=cfg.get("secret", ""),
                     redirect_uri=cfg.get("redirect_uri", ""),
                     access_token=cfg.get("access_token", ""))
        import asyncio as _ad
        try:
            exps = await _ad.wait_for(_fyers_expiries(fy), timeout=8.0)
            _step("expiries", exps[:6])
        except Exception as e:
            _step("expiries", f"FAIL/TIMEOUT {repr(e)[:120]}")
        from core.services.symbol_resolver import resolve_contract
        try:
            res = await _ad.wait_for(
                resolve_contract("fyers", cfg, symbol, expiry, strike, option_type),
                timeout=10.0)
            _step("resolve_contract", json.dumps(res, default=str)[:400])
        except Exception as e:
            _step("resolve_contract", f"FAIL/TIMEOUT {repr(e)[:120]}")
        sym = (res or {}).get("refs", {}).get("symbol", "") if isinstance(res, dict) else ""
        if sym:
            try:
                from core.services.contract_pricer import get_contract_ltps
                px = await _ad.wait_for(
                    _ad.to_thread(get_contract_ltps, symbol,
                                  [(float(strike), str(option_type or "CE").upper())],
                                  (res or {}).get("expiry_used", "")),
                    timeout=12.0)
                _step("quote", json.dumps(px, default=str)[:300])
            except Exception as e:
                _step("quote", f"FAIL/TIMEOUT {repr(e)[:120]}")
    except Exception as e:
        out["chain_error"] = repr(e)[:200]
    out["total_sec"] = round(_td.time() - t0, 1)
    return out


@router.post("/place-live")
async def place_live_order(req: LiveOrderRequest, fast: int = 0):
    """REAL live order execution (real money). Safety chain:
    1. dry_run=true -> only previews the exact broker payload, sends nothing.
    2. Global kill-switch: live_trading_enabled must be ON (Brokers tab).
    3. Broker must hold a REAL token (simulated SIM-/ANG- tokens rejected).
    4. Fyers is the main broker (priority #1); symbol auto-built.
    Quantity sent to broker = lots x lot_size (never raw lots).
    Fills are tracked trade_mode='live' with broker_order_id stored.
    The price used = the SHARED contract LTP (same pricer the paper trade
    uses), so paper and live of the same contract land on the same price.
    """
    # FIX (18-12): signal vs broker-send timing + one shared tick source.
    import datetime as _dtstamp
    _IST = _dtstamp.timezone(_dtstamp.timedelta(hours=5, minutes=30))
    _signal_time = _dtstamp.datetime.now(_IST).isoformat(timespec="seconds")
    try:
        from core.models.trade_model import TradeModel
        from core.services.transaction_costs import TransactionCosts
        from utils.helpers import get_lot_size, get_strike_step, model_premium
        from core.services.live_market_data import LiveMarketData
        symbol = (req.symbol or "").upper()
        if not symbol:
            return {"error": "Symbol required"}
        # dry_run check PEHLE - koi bhi network call (Fyers quote/contract/margin)
        # se pehle return kar do, taaki broker down/429 par dry_run preview
        # bhi 502 na de.
        if req.dry_run:
            # Dry-run SL/TP preview (local, no network): dikhata hai ki real
            # order ke saath SL/TP offsets (points) lage honge ya nahi.
            _dry_pv = {"broker": "fyers", "symbol": symbol,
                       "strike": float(req.strike or 0),
                       "expiry": str(req.expiry or "")[:10],
                       "side": str(req.transaction_type or "BUY").upper(),
                       "lots": max(1, int(req.quantity or 1)),
                       "lot_size": get_lot_size(symbol),
                       "quantity": max(1, int(req.quantity or 1)) * get_lot_size(symbol),
                       "order_type": "MARKET", "product": "INTRADAY",
                       "ltp": 0, "price_source": "none",
                       "note": "Preview only - nothing sent to broker."}
            try:
                from utils.helpers import model_premium as _dry_mp, sltp_premium_level as _dry_sl
                _dry_ref = float(_dry_mp(float(req.strike or 0), float(req.strike or 0), 0.3,
                                         str(req.option_type or "CE").upper(), symbol) or 0)
                _dry_txn = str(req.transaction_type or "BUY").upper()
                _dry_lot = get_lot_size(symbol)
                _dry_slv = float(_dry_sl(_dry_ref, float(req.stop_loss or 0),
                                         max(1, int(req.quantity or 1)), _dry_lot,
                                         _dry_txn, True, unit=req.sl_unit or "pt") or 0)
                _dry_tpv = float(_dry_sl(_dry_ref, float(req.take_profit or 0),
                                         max(1, int(req.quantity or 1)), _dry_lot,
                                         _dry_txn, False, unit=req.tp_unit or "pt") or 0)
                if _dry_ref > 0 and _dry_slv > 0 and _dry_tpv > 0:
                    _buy = _dry_txn != "SELL"
                    _soff = (_dry_ref - _dry_slv) if _buy else (_dry_slv - _dry_ref)
                    _toff = (_dry_tpv - _dry_ref) if _buy else (_dry_ref - _dry_tpv)
                    _dry_pv["stop_loss"] = round(_dry_slv, 2)
                    _dry_pv["take_profit"] = round(_dry_tpv, 2)
                    _dry_pv["tpsl_sl_offset"] = round(max(0.0, _soff), 2)
                    _dry_pv["tpsl_tp_offset"] = round(max(0.0, _toff), 2)
                    _dry_pv["tpsl_attached"] = True
            except Exception:
                pass
            return {"success": True, "dry_run": True,
                    "preview": _dry_pv,
                    "note": "Preview only - nothing sent to broker."}
        # DATA-DRIVEN SL/TP (user rule 2026-11): a strategy-triggered order ALWAYS
        # uses the SL/TP saved on that strategy (DB), never a caller's hardcoded
        # default. Editing the value on the strategy card changes the next
        # Fyers order automatically.
        if req.strategy_id:
            _dsl, _dsl_u, _dtp, _dtp_u = _strategy_sltp_from_db(req.strategy_id)
            if _dsl is not None:
                req.stop_loss, req.sl_unit = _dsl, _dsl_u
            if _dtp is not None:
                req.take_profit, req.tp_unit = _dtp, _dtp_u
        try:
            from utils.helpers import is_optionable as _isopt3
            if not _isopt3(symbol):
                return {"error": f"{symbol} par koi options nahi hain (F&O me nahi) - live order impossible"}
        except Exception:
            pass
        # 3:00 PM entry cutoff (user rule, REAL MONEY): iske baad live
        # order bhi nahi. Exits broker par hamescha allowed.
        # dry_run preview cutoff ke baad bhi allowed (kuch nahi bheja jata,
        # sirf REAL LTP + LIMIT price dikhana zaroori hai).
        try:
            from core.services.sl_monitor import entry_open_ist as _eok5
            from core.services.sl_monitor import entry_block_reason as _ebr5
            if not bool(_eok5()) and not req.dry_run:
                return {"error": _ebr5()}
        except Exception:
            pass
        # Official-lot gate (fail-closed, REAL MONEY): unverified lot par
        # live order BLOCK - galat lot par broker order kabhi na jaye.
        try:
            from utils.helpers import lot_guard_error as _lge4
            _lot_err4 = _lge4(symbol)
            if _lot_err4:
                return {"error": _lot_err4}
        except Exception:
            pass
        # Strategy expiry: auto-rollover to next weekly expiry by default so
        # live trading keeps running instead of blocking on a past end_date.
        _rolled_to = ""
        if req.strategy_id:
            # Per-strategy LIVE toggle guard: OFF strategy par koi real order
            # nahi jayega (dry-run preview allowed hai, confirm screen ke liye).
            if not req.dry_run:
                try:
                    from core.models.database import Database as _DB0
                    from routes.strategies import _strat_live_enabled as _sle2
                    if not _sle2(_DB0.get_instance(), req.strategy_id):
                        return {"error": "Is strategy ka Live Trade OFF hai - Trading Center ke saved strategy card par Live ON karo"}
                except Exception:
                    pass
            # Live HALT (margin rejects): funds wapas aane tak naye live
            # orders nahi jayenge (spam + broker risk dono band).
            if not req.dry_run:
                _halt = _live_halt_reason(req.strategy_id)
                if _halt:
                    return {"error": ("Live HALTED - " + _halt +
                                      " Funds deposit karke strategy ka Live ON dobara dabao."),
                            "live_halted": True}
            try:
                from core.models.database import Database as _DB2
                from datetime import datetime as _dt2, timedelta as _td2, timezone as _tz2
                _srow = _DB2.get_instance().fetch_one(
                    "SELECT name, end_date FROM strategies WHERE id=?", [req.strategy_id]
                )
                if _srow:
                    _end = str(_srow.get("end_date") or "")[:10]
                    _today = _dt2.now(_tz2(_td2(hours=5, minutes=30))).strftime("%Y-%m-%d")
                    if _end and _end < _today:
                        from routes.strategies import rollover_strategy as _roll2
                        _rolled_to = _roll2(req.strategy_id) or ""
            except Exception:
                pass
        lots = max(1, int(req.quantity or 1))
        lot = get_lot_size(symbol)
        broker_qty = lots * lot
        txn = str(req.transaction_type or "BUY").upper()
        if txn not in ("BUY", "SELL"):
            txn = "BUY"
        opt = str(req.option_type or "CE").upper()
        if opt not in ("CE", "PE"):
            opt = "CE"
        strike = float(req.strike or 0)
        if strike <= 0:
            spot = LiveMarketData().get_spot_price(symbol)
            step = get_strike_step(symbol)
            strike = round((spot or 0) / step) * step if spot and step else 0
            if strike <= 0:
                return {"error": "Strike required (spot unavailable for ATM calc)"}
        # Global strike alignment
        try:
            from utils.helpers import align_strike_price
            strike = align_strike_price(symbol, strike)
        except Exception:
            pass
        # Hard floor: Rs 1-2 lottery tickets (far-OTM) - dry_run aur real dono
        # blocked. Pehle ye sirf MODEL premium se check hota tha (BANKNIFTY
        # 54700 CE pe model Rs 16.82 < 120 => asli quote bhi nahi dekha gaya)
        # aur expiry hint bhi raw 'weekly' jata tha. Ab RESOLVED expiry +
        # REAL quote pehle, model sirf tab jab real quote fail ho.
        _exp_hint = str(req.expiry or "").strip()[:10]
        # _quick: fast=1 (pure MARKET) ya fast_limit=1 (fresh-LTP LIMIT, slow
        # prechecks skip). Dono ka matlab: 60s edge timeout se pehle order bhejo.
        _quick = bool(fast) or bool(getattr(req, "fast_limit", False))
        if _exp_hint:
            try:
                from core.services.contract_pricer import resolve_expiry_hint as _reh_f
                exp_ymd_f = _reh_f(symbol, _exp_hint)
            except Exception:
                exp_ymd_f = _exp_hint
        else:
            exp_ymd_f = ""
        # fast=1 / fast_limit=1: Fyers quote API abhi 27s+ lataka hai ->
        # yahan sync get_contract_ltp() call skip (order broker tak pahunchna
        # zaroori). LIMIT price niche alag, 5s-capped fresh call se banta hai.
        if not _quick:
            try:
                from utils.helpers import check_min_premium as _cmp3
                from core.services.contract_pricer import get_contract_ltp as _gcl
                _px3 = 0.0
                try:
                    _px3 = float(_gcl(symbol, strike, opt, exp_ymd_f, fresh=True) or 0)
                except Exception:
                    _px3 = 0.0
                if _px3 <= 0:
                    try:
                        from core.models.trade_model import TradeModel as _TM3
                        _px3 = float(_TM3().get_option_premium(symbol, opt, strike, exp_ymd_f) or 0)
                    except Exception:
                        _px3 = 0.0
                _merr3 = _cmp3(_px3, opt) if _px3 > 0 else None
                if _merr3:
                    return {"error": _merr3}
            except Exception:
                pass
        exp_hint = req.expiry or "weekly"
        # Broker choice
        want = (req.broker or "").lower()
        if want and want not in BROKER_DEFAULTS:
            return {"error": f"Unknown broker '{req.broker}'"}
        # (Simulated SIM-/ANG- tokens are rejected by _real_token below.)
        if want and not _real_token(want):
            return {"error": f"{want} has no REAL session (old simulated token?). Hit Connect in Brokers tab to login for real - order NOT placed."}
        broker = want or next((b for b in BROKER_ORDER if _real_token(b)), "")
        if not broker:
            return {"error": "No broker with a REAL token connected. Connect Fyers (main broker) or Bigul first - order NOT placed."}
        if broker not in BROKER_ORDER:
            return {"error": f"Live execution supports Fyers/Bigul (got {broker})."}
        # ---- Universal resolution: NEVER route an unvalidated expiry ----
        try:
            from core.services.symbol_resolver import resolve_contract
        except Exception as e:
            return {"error": f"Resolver missing: {str(e)[:120]}"}
        try:
            if _quick:
                # Constructed symbol turant - Fyers expiry list 9s+ slow.
                from core.services.symbol_resolver import _fyers_symbol as _cfs2, order_expiry as _coe2
                _fe = _coe2(symbol, exp_hint or "weekly")
                _res = {"ok": True,
                        "refs": {"symbol": _cfs2(symbol, _fe, strike, opt)},
                        "expiry_used": _fe, "source": "fast-constructed",
                        "available_expiries": []}
            else:
                _res = await asyncio.wait_for(
                    resolve_contract(broker, _get_config(broker) or {},
                                     symbol, exp_hint, strike, opt),
                    timeout=6.0)
        except asyncio.TimeoutError:
            # Fyers expiry list slow/WAF -> constructed symbol fallback:
            # order ko validation ke intezaar me rokna zyada nuksaan deta
            # hai (user: order time par broker tak jaye).
            from core.services.symbol_resolver import _fyers_symbol as _cfs, order_expiry as _coe
            _fb_exp = _coe(symbol, exp_hint or "weekly")
            _res = {"ok": True,
                    "refs": {"symbol": _cfs(symbol, _fb_exp, strike, opt)},
                    "expiry_used": _fb_exp,
                    "source": "constructed-fallback",
                    "available_expiries": []}
        except Exception as e:
            return {"error": f"{broker} resolution crashed: {str(e)[:150]}"}
        if not _res.get("ok"):
            _msg = str(_res.get("error", "contract not resolved"))
            # Strip any leaked HTML/block pages so alerts stay readable
            try:
                import re as _re2
                if "<" in _msg:
                    _msg = _re2.sub(r"<[^>]*>", " ", _msg)
                    _msg = _re2.sub(r"\s+", " ", _msg).strip()
                    if not _msg:
                        _msg = "broker blocked the request (network/WAF) — reconnect and retry"
                _msg = _msg[:200]
            except Exception:
                _msg = _msg[:200]
            _av = _res.get("available_expiries") or []
            if _av:
                _msg += f" Valid expiries: {', '.join(_av[:8])}"
            return {"error": f"{broker}: {_msg} - order NOT placed."}
        exp_ymd = _res.get("expiry_used", "")
        _refs = _res.get("refs", {})
        _tt = str(req.trade_type or "intraday").lower()
        # ---- FAST MODE: use local model_premium (0.1s) instead of 27s+ Fyers quote ----
        if fast:
            from utils.helpers import model_premium
            _ref_px = float(model_premium(strike, strike, 0.3, opt, symbol) or 0)
            _ltp_price = _ref_px
            _ltp_source = "model-premium"
            _limit_px = None  # skip LIMIT-IOC in fast mode -> pure MARKET
            # SL/TP offsets from model premium (mirror non-fast pattern exactly)
            _tpsl_sl = 0.0
            _tpsl_tp = 0.0
            _tpsl_sl_off = 0.0
            _tpsl_tp_off = 0.0
            _tpsl_native = False
            try:
                from utils.helpers import sltp_premium_level as _sltp_level
                if _ref_px > 0:
                    _tpsl_sl = float(_sltp_level(
                        _ref_px, float(req.stop_loss or 0), lots, lot, txn, True,
                        unit=req.sl_unit or "pt") or 0)
                    _tpsl_tp = float(_sltp_level(
                        _ref_px, float(req.take_profit or 0), lots, lot, txn, False,
                        unit=req.tp_unit or "pt") or 0)
                    if txn == "BUY" and _tpsl_sl >= _ref_px: _tpsl_sl = 0.0
                    if txn == "BUY" and _tpsl_tp <= _ref_px: _tpsl_tp = 0.0
                    if txn == "SELL" and _tpsl_sl <= _ref_px: _tpsl_sl = 0.0
                    if txn == "SELL" and _tpsl_tp >= _ref_px: _tpsl_tp = 0.0
                    _tpsl_sl_off, _tpsl_tp_off = _tpsl_offsets(
                        _ref_px, _tpsl_sl, _tpsl_tp, txn)
                    _tpsl_native = bool(_tpsl_sl_off > 0 or _tpsl_tp_off > 0)
            except Exception:
                pass
        else:
            _ltp_price = 0.0
            _ltp_source = "none"
            _limit_px = None
        # ---- PRE-FLIGHT margin check (REAL MONEY, Fyers) ----
        # Available margin 0 hai to order broker tak bhejna hi nahi - warna
        # har signal par ek REJECTED order (aaj 12 orders aise hi gaye).
        if not req.dry_run and broker == "fyers" and not _quick:
            try:
                _am = await asyncio.wait_for(_fyers_available_margin(), timeout=4.0)
                if _am is not None and float(_am) <= 0:
                    return {"error": ("Fyers account me available margin 0 hai - order broker tak "
                                       "bheja hi nahi (broker par reject hota). Fyers app/portal me "
                                       "funds deposit karo + F&O segment active karo, phir Live ON "
                                       "dobara dabao."),
                            "available_margin": float(_am), "margin_shortfall": True}
            except Exception:
                pass
        if broker == "fyers":
            preview = {"broker": "fyers", "symbol": _refs.get("symbol", ""), "underlying": symbol,
                       "strike": strike, "expiry": exp_ymd, "side": txn,
                       "lots": lots, "lot_size": lot, "quantity": broker_qty,
                       "order_type": "MARKET", "product": "INTRADAY",
                       "source": _res.get("source", "")}
        elif broker in ("angel", "bigul"):
            preview = {"broker": broker, "symbol": _refs.get("tradingsymbol", ""),
                       "symboltoken": _refs.get("symboltoken", ""), "underlying": symbol,
                       "strike": strike, "expiry": exp_ymd, "side": txn,
                       "lots": lots, "lot_size": lot, "quantity": broker_qty,
                       "order_type": "MARKET",
                       "product": "MARGIN" if _tt == "positional" else "INTRADAY",
                       "source": _res.get("source", "")}
        elif broker == "shoonya":
            _slot = int(_refs.get("lot_size") or 0) or lot
            preview = {"broker": "shoonya", "symbol": _refs.get("tsym", ""),
                       "token": _refs.get("token", ""), "underlying": symbol,
                       "strike": strike, "expiry": exp_ymd, "side": txn,
                       "lots": lots, "lot_size": _slot, "quantity": lots * _slot,
                       "order_type": "MKT",
                       "product": "M" if _tt == "positional" else "I",
                       "source": _res.get("source", "")}
            broker_qty = lots * _slot
            lot = _slot
        # ------------------------------------------------ SHARED LTP FIRST
        # The SHARED LTP (contract_pricer) is the single price source for
        # paper AND live. Pehle yahi nikalte hain (ek hi broker quote call),
        # phir isi number se safe LIMIT banate hain - warna LTP aur limit
        # do alag quote calls se aate the aur 429 par limit model price par
        # chala jata tha.
        # FIX (18-12): LTP = LIMIT = SL/TP reference - EK HI fresh tick se.
        # Purane code me price_source_detail(fresh=False) cached/stale LTP
        # deta tha, LIMIT doosre call se, SL/TP teesre tick se -> broker
        # LIMIT LTP se 15-20% upar aur P&L entry/current se match nahi karta.
        _ltp_price = 0.0
        _ltp_source = "none"
        _quote_time = ""
        _limit_px = None
        if not fast:
            try:
                # Fyers quote slow hai: 5s cap, warna MARKET fail-open.
                import asyncio as _adl
                _limit_px = await _adl.wait_for(
                    _broker_limit_price(symbol, opt, strike, exp_ymd, txn,
                                        quick=bool(getattr(req, "fast_limit", False))),
                    timeout=12.0 if getattr(req, "fast_limit", False) else 5.0)
            except Exception:
                _limit_px = None
            if _limit_px and float(_limit_px) > 0:
                # EK HI tick: display LTP aur SL/TP reference = LIMIT price.
                _ltp_price = float(_limit_px)
                _ltp_source = "shared-fresh-ltp"
                try:
                    _quote_time = _dtstamp.datetime.now(_IST).isoformat(timespec="seconds")
                except Exception:
                    pass
        # if fast: _limit_px stays None -> pure MARKET order
        import logging as _lgv
        _lgv.getLogger(__name__).info(
            "PRICE CTX %s %s%s %s signal=%s quote=%s ltp=%s limit=%s src=%s" %
            (symbol, strike, opt, exp_ymd, _signal_time, _quote_time or "-",
             _ltp_price, _limit_px or 0, _ltp_source))
        # PARITY (user rule): saved strategy ki open PAPER trade ka entry
        # price hi broker LIMIT - paper aur live EXACT same number dikhaye.
        # (Tick aage-peeche gaya to bhi dono ek hi price par rehte hain.)
        if _limit_px and int(req.strategy_id or 0):
            try:
                _pr = _latest_paper_entry(int(req.strategy_id), symbol, opt)
                if _pr and float(_pr.get("entry_price") or 0) > 0:
                    _ps = float(_pr.get("strike") or 0)
                    _pe = str(_pr.get("expiry") or "")
                    if (abs(_ps - float(strike)) < 0.001 and
                            (not _pe or _pe[:10] == str(exp_ymd or "")[:10])):
                        _limit_px = _round_tick(float(_pr["entry_price"]))
                        _ltp_price = _limit_px
                        _ltp_source = "paper-entry-parity"
                        preview["paper_entry_price"] = _limit_px
            except Exception:
                pass
        if _limit_px:
            preview["limit_price"] = _limit_px
            if preview.get("broker") == "fyers":
                preview["order_type"] = "LIMIT-IOC"
            else:
                for _b in ("angel", "bigul"):
                    if preview.get("broker") == _b:
                        preview["order_type"] = "LIMIT"
        if _ltp_price <= 0 and _limit_px:
            _ltp_price = float(_limit_px)
            _ltp_source = "limit-price"
        preview["ltp"] = _round_tick(_ltp_price) if _ltp_price > 0 else 0
        preview["price_source"] = _ltp_source
        _tpsl_sl = 0.0
        _tpsl_tp = 0.0
        _tpsl_sl_off = 0.0
        _tpsl_tp_off = 0.0
        _tpsl_native = False
        try:
            from utils.helpers import sltp_premium_level as _sltp_level
            _ref_px = _ltp_price or _limit_px or float(preview.get("ltp") or 0)
            if _ref_px and float(_ref_px) > 0:
                _tpsl_sl = float(_sltp_level(
                    _ref_px, float(req.stop_loss or 0), lots, lot, txn, True,
                    unit=req.sl_unit or None) or 0)
                _tpsl_tp = float(_sltp_level(
                    _ref_px, float(req.take_profit or 0), lots, lot, txn, False,
                    unit=req.tp_unit or None) or 0)
                if txn == "BUY" and _tpsl_sl >= float(_ref_px):
                    _tpsl_sl = 0.0
                if txn == "BUY" and _tpsl_tp <= float(_ref_px):
                    _tpsl_tp = 0.0
                if txn == "SELL" and _tpsl_sl <= float(_ref_px):
                    _tpsl_sl = 0.0
                if txn == "SELL" and _tpsl_tp >= float(_ref_px):
                    _tpsl_tp = 0.0
                if _tpsl_sl > 0:
                    _tpsl_sl = _round_tick(_tpsl_sl)
                if _tpsl_tp > 0:
                    _tpsl_tp = _round_tick(_tpsl_tp)
                # Fyers ko ABSOLUTE level nahi, entry se OFFSET (points)
                # jata hai (SDK: stopLoss/takeProfit relative to entry,
                # legType 1 = points). Absolute bhejne par broker usko
                # doori samajh leta tha - SL galat distance par lagta tha.
                _tpsl_sl_off, _tpsl_tp_off = _tpsl_offsets(
                    _ref_px, _tpsl_sl, _tpsl_tp, txn)
        except Exception:
            pass
        if _tpsl_sl > 0:
            preview["stop_loss"] = _tpsl_sl
        if _tpsl_tp > 0:
            preview["take_profit"] = _tpsl_tp
        if _tpsl_sl_off > 0:
            preview["tpsl_sl_offset"] = _tpsl_sl_off
        if _tpsl_tp_off > 0:
            preview["tpsl_tp_offset"] = _tpsl_tp_off
        if _tpsl_sl_off > 0 or _tpsl_tp_off > 0:
            preview["tpsl_attached"] = True
        if not _limit_px and _ltp_source in ("model", "db-close", "none"):
            # Safety (user bug 27-10): model/DB price par LIMIT nahi bhejte -
            # stock option par Rs 1.65 LIMIT vs asli Rs 40 premium jaisa
            # mismatch broker reject deta hai. MARKET fail-open.
            preview["price_note"] = (f"Live quote nahi mila (source: {_ltp_source}) - "
                                     "safe LIMIT price available nahi, isliye MARKET "
                                     "order fail-open jayega. Chain se price check karo.")
        if req.dry_run:
            try:
                _req_exp = str(exp_hint or "")[:10]
                if _req_exp and exp_ymd and _req_exp != exp_ymd[:10]:
                    preview["expiry_requested"] = _req_exp
                    preview["expiry_note"] = (f"Requested {_req_exp} does not exist — "
                                              f"snapped to live expiry {exp_ymd[:10]}")
                # Strike snap note (e.g., 7740 -> 7700)
                try:
                    if "strike-snapped" in str(preview.get("source","")):
                        _res_sym = str(preview.get("resolved_symbol") or preview.get("symbol") or "")
                        _used = None
                        for part in _res_sym.replace("PE","-PE").replace("CE","-CE").split("-"):
                            try:
                                _used = float(part.strip())
                                if 100 <= _used <= 100000:
                                    break
                            except: continue
                        if _used and abs(_used - float(strike)) > 0.01:
                            preview["strike_requested"] = float(strike)
                            preview["strike_used"] = _used
                            preview["strike_note"] = f"Requested strike {int(float(strike))} not available — snapped to {int(_used)}"
                except: pass
                preview["margin"] = await _estimate_margin(
                    broker, _get_config(broker) or {}, preview, symbol, opt, strike)
            except Exception:
                preview["margin"] = {"required": None, "note": "margin unavailable"}
            return {"success": True, "dry_run": True, "preview": preview,
                    "note": "Preview only - nothing sent to broker."}
        if not _live_enabled():
            return {"error": "LIVE trading is OFF (safety switch). Enable it in Brokers tab first - order NOT placed.",
                    "preview": preview}
        order_id = ""
        broker_ref = ""
        _order_attempts = []
        if broker == "fyers":
            cfg = _get_config("fyers")
            # Client with fy_id/totp_secret: token expire ho to _request
            # khud headless AUTO-LOGIN kar lega (refresh API SEBI-blocked).
            fy = _fyers_client(cfg)

            async def _fy_fill_verify(oid):
                """Fill verify: real average price + final status. FAILED
                order par fake position NAHI likhenge.

                PERF (user rule 15-12): 5 attempts x (1.2s + 12s HTTP) = 66s
                -> order lagne ke baad request 502 ho jati thi (broker me
                order tha par app ko pata nahi chalta tha). Ab 2 attempts,
                3s HTTP cap: order record turant banega, fill price baad me
                tick/order-book se update ho jayega."""
                _px, _st, _row = None, "", None
                for _i in range(2):
                    try:
                        await asyncio.sleep(0.8)
                        _ob = await asyncio.wait_for(fy.get_order_book(), timeout=3.0)
                        _rows = ((_ob or {}).get("data") or {}).get("orderBook") or []
                        for _r0 in (_rows if isinstance(_rows, list) else []):
                            if not isinstance(_r0, dict):
                                continue
                            if str(_r0.get("id") or _r0.get("orderId") or "") != str(oid):
                                continue
                            try:
                                _avg = float(_r0.get("averagePrice") or _r0.get("average_price") or 0)
                            except Exception:
                                _avg = 0.0
                            if _avg > 0:
                                _px = _round_tick(_avg)
                            _row = _r0
                            _st = str(_r0.get("status") or _r0.get("orderStatus") or "").upper()
                            if _st in ("REJECTED", "FAILED", "CANCELLED", "CANCELED",
                                       "EXECUTED", "TRADED", "COMPLETE", "COMPLETED", "FILLED"):
                                break
                    except Exception:
                        continue
                return _px, _st, _row

            async def _fy_persist():
                # Auto-login ya refresh mid-flight hua ho -> naya token SAVE
                # (warna agli call me wapas purana dead token use hoga).
                try:
                    if fy.refreshed and fy.access_token:
                        cfg["access_token"] = fy.access_token
                        if fy.refresh_token:
                            cfg["refresh_token"] = fy.refresh_token
                        _save_config("fyers", cfg)
                        fy.refreshed = False
                except Exception:
                    pass

            def _fy_is_reject(_st):
                return str(_st or "").upper() in ("REJECTED", "FAILED")

            _lp0 = float(_limit_px or 0)
            if _lp0 > 0:
                # SAFETY GUARD (user rule): safe limit price mila to MARKET
                # order KABHI nahi. LIMIT-IOC buffered price par -
                # BUY = LTP + buffer / SELL = LTP - buffer (0.05-tick rounded)
                # -> latency/OTM-spread spikes par ₹36 vs ₹101 jaisa wild fill
                # impossible. IOC = resting/partial order ka bhi koi risk nahi.
                _filled = False
                _unfilled_note = ""
                # Retry ladder: LTP+1x buffer -> LTP+2x buffer -> CROSS at
                # touch (BUY=ask / SELL=bid). Cheap stock options ka spread
                # bahut wide hota hai (DIVISLAB 9700 CE: bid 1.4 / ask 2.5,
                # LTP 1.0) - buffered limit wahan kabhi fill nahi hoti, isliye
                # aakhri attempt touch cross karta hai (market-order jaisa
                # fill, par LIMIT se price-bound). Plan Step-3 ki taraf se
                # sahi implementation.
                # 3 ladder attempts x 5s quote cap = 15s -> Render 60s edge
                # timeout. Ek hi buffered attempt: fill na ho to MARKET
                # fail-open (neeche) - order time par broker tak jayega.
                for _mult, _cross in ((1.0, False),):
                    if (getattr(req, "fast_limit", False) and _limit_px
                            and float(_limit_px) > 0):
                        # EK HI tick: preview LTP = paper price = broker LIMIT.
                        # Doosri quote call na karo (6s cap me timeout ho jata
                        # tha aur MARKET fail-open chal jata tha).
                        _px_i = float(_limit_px)
                    else:
                        try:
                            # Render 60s edge timeout se bachao: send-time quote
                            # bhi 5s se zyada wait nahi karta (preview ki tarah).
                            _px_i = await asyncio.wait_for(
                                _broker_limit_price(symbol, opt, strike, exp_ymd, txn,
                                                    buffer_mult=_mult, cross=_cross,
                                                    quick=bool(getattr(req, "fast_limit", False))),
                                timeout=5.0)
                        except Exception:
                            _px_i = None
                    if not _px_i or float(_px_i) <= 0:
                        _unfilled_note = "safe limit price fresh nahi mila"
                        # Quotes chale gaye -> neeche MARKET fail-open
                        _filled = None
                        break
                    # FIX (18-12): order bhejne se THEEK PEHLE fresh LTP se
                    # re-check. Preview ke baad tick badla to send-time price
                    # hi broker ko jayega (kabhi stale/cached price nahi).
                    _px_i = max(0.05, _round_tick(float(_px_i)))
                    _send_time = _dtstamp.datetime.now(_IST).isoformat(timespec="seconds")
                    preview["signal_time"] = _signal_time
                    preview["quote_time"] = _quote_time or "-"
                    preview["broker_send_time"] = _send_time
                    preview["limit_price"] = _px_i
                    preview["limit_source"] = "fresh-ltp"
                    if _limit_px and abs(float(_px_i) - float(_limit_px)) > 0.0001:
                        _lgv.getLogger(__name__).warning(
                            "LIMIT RECLAMP %s %s%s %s preview=%.2f send=%.2f signal=%s send=%s" %
                            (symbol, strike, opt, exp_ymd, float(_limit_px), _px_i,
                             _signal_time, _send_time))
                    _lgv.getLogger(__name__).info(
                        "BROKER SEND %s %s%s %s txn=%s LIMIT=%.2f signal=%s quote=%s send=%s" %
                        (symbol, strike, opt, exp_ymd, txn, _px_i,
                         _signal_time, _quote_time or "-", _send_time))
                    try:
                        res = await asyncio.wait_for(
                            fy.place_order(preview["symbol"], txn, broker_qty,
                                           order_type="LIMIT",
                                           price=max(0.05, _round_tick(_px_i)),
                                           validity="IOC",
                                           stop_loss=_tpsl_sl_off,
                                           take_profit=_tpsl_tp_off),
                            timeout=20.0)
                    except asyncio.TimeoutError:
                        return {"error": f"Fyers order request timeout (20s) - broker/WAF slow, retry after some time",
                                "preview": preview}
                    if not res.get("success"):
                        _rerr = str(res.get("error") or res.get("data") or "")
                        if _is_margin_rejection(_rerr):
                            _merr = _note_margin_rejection(req.strategy_id, _rerr)
                            return {"error": _merr, "preview": preview,
                                    "broker_response": res.get("data", {}),
                                    "margin_shortfall": True}
                        return {"error": f"Fyers rejected order: {_rerr}",
                                "preview": preview, "broker_response": res.get("data", {})}
                    order_id = str((res.get("data") or {}).get("order_id", ""))
                    _tpsl_native = bool((_tpsl_sl_off > 0 or _tpsl_tp_off > 0) and order_id)
                    broker_ref = preview["symbol"]
                    _order_attempts.append({"order_id": order_id, "limit_price": _round_tick(_px_i),
                                            "attempt": f"{'cross-touch' if _cross else 'buffer'}x{_mult or 1}",
                                            "buffer_mult": _mult or 1, "cross": _cross,
                                            "validity": "IOC"})
                    await _fy_persist()
                    if _quick:
                        # Order broker me gaya - abhi response do (fill verify
                        # 6s+ aur delay). Position record limit-price se banega,
                        # asli fill tick/order-book se update ho jayega.
                        _fill_px, _st, _row = None, "", None
                    else:
                        _fill_px, _st, _row = await _fy_fill_verify(order_id)
                    if _fy_is_reject(_st):
                        _rsn = str((_row or {}).get("statusMessage") or (_row or {}).get("message")
                                   or (_row or {}).get("remarks") or _st)
                        if _is_margin_rejection(_rsn):
                            _merr = _note_margin_rejection(req.strategy_id, _rsn)
                            return {"error": _merr, "preview": preview,
                                    "broker_response": _row or {},
                                    "margin_shortfall": True}
                        return {"error": (f"Fyers order FAILED/REJECTED: {_rsn}. "
                                          f"Open position record NAHI hua (broker verify fail)."),
                                "preview": preview, "broker_response": _row or {}}
                    if _fill_px:
                        _filled = True
                        break
                    _unfilled_note = f"IOC fill nahi hua @ {_round_tick(_px_i)}"
                if _filled is not True and _lp0 > 0:
                    # PERF+USER RULE (15-12): pehle yahan "fill nahi hua,
                    # position nahi likhenge" return tha -> order broker me
                    # tha par app me gayab. Ab MARKET fail-open: order (open
                    # position) turant likho, asli fill tick/order-book se
                    # baad me update ho jayega.
                    _lp0 = 0  # fail-open: neeche MARKET order
                if _fill_px and _filled:
                    preview["fill_price"] = _fill_px
            if _lp0 <= 0:
                # LTP/model dono fail (na mili) ya IOC fill nahi hua ->
                # fail-open MARKET. MARKET order ka LIMIT nahi hota: purana
                # preview limit clear karo warna entry galat limit se likhi
                # jayegi (P&L mismatch).
                preview["limit_price"] = None
                preview["limit_source"] = "market-failopen"
                preview["broker_send_time"] = _dtstamp.datetime.now(_IST).isoformat(timespec="seconds")
                # order entry ko block karna worse hai. Marked in attempts.
                try:
                    res = await asyncio.wait_for(
                        fy.place_order(preview["symbol"], txn, broker_qty, order_type="MARKET",
                                       stop_loss=_tpsl_sl_off, take_profit=_tpsl_tp_off),
                        timeout=20.0)
                except asyncio.TimeoutError:
                    return {"error": f"Fyers order request timeout (20s) - broker/WAF slow, retry after some time",
                            "preview": preview}
                if not res.get("success"):
                    _rerr = str(res.get("error") or res.get("data") or "")
                    if _is_margin_rejection(_rerr):
                        _merr = _note_margin_rejection(req.strategy_id, _rerr)
                        return {"error": _merr, "preview": preview,
                                "broker_response": res.get("data", {}),
                                "margin_shortfall": True}
                    return {"error": f"Fyers rejected order: {_rerr}",
                            "preview": preview, "broker_response": res.get("data", {})}
                order_id = str((res.get("data") or {}).get("order_id", ""))
                broker_ref = preview["symbol"]
                _order_attempts.append({"order_id": order_id, "order_type": "MARKET"})
                await _fy_persist()
                if _quick:
                    # Order broker me gaya - fill verify 6s+ mat karo,
                    # response turant do. Asli fill tick se update hoga.
                    _fill_px, _st, _row = None, "", None
                else:
                    _fill_px, _st, _row = await _fy_fill_verify(order_id)
                if _fy_is_reject(_st):
                    _rsn = str((_row or {}).get("statusMessage") or (_row or {}).get("message")
                               or (_row or {}).get("remarks") or _st)
                    if _is_margin_rejection(_rsn):
                        _merr = _note_margin_rejection(req.strategy_id, _rsn)
                        return {"error": _merr, "preview": preview,
                                "broker_response": _row or {},
                                "margin_shortfall": True}
                    return {"error": (f"Fyers order FAILED/REJECTED: {_rsn}. "
                                      f"Open position record NAHI hua (broker verify fail)."),
                            "preview": preview, "broker_response": _row or {}}
                if _fill_px:
                    preview["fill_price"] = _fill_px
        elif broker in ("angel", "bigul"):
            _ac = _get_config(broker) or {}
            from core.services.broker_angel_live import AngelLive
            an = AngelLive(api_key=_ac.get("api_key", ""), client_code=_ac.get("client_code", ""),
                           password=_ac.get("password", ""), totp_secret=_ac.get("totp_secret", ""))
            an.jwt = _ac.get("access_token", "")
            res = await an.place_order(preview["symbol"], preview["symboltoken"], txn,
                                       broker_qty, product=preview.get("product", "INTRADAY"),
                                       order_type=("LIMIT" if _limit_px else "MARKET"),
                                       price=(_limit_px or 0))
            if not res.get("success"):
                return {"error": f"Angel rejected order: {res.get('error')}",
                        "preview": preview, "broker_response": res.get("data", {})}
            order_id = str((res.get("data") or {}).get("order_id", ""))
            broker_ref = preview["symbol"]
            # Angel/Bigul fill verify: orderbook me status + asli avg price.
            _fill_px = None
            for _i in range(5):
                try:
                    await asyncio.sleep(1.2)
                    _ob = await an.order_book()
                    _rows = ((_ob or {}).get("data") or {}).get("data") if isinstance(_ob, dict) else None
                    if not _rows:
                        continue
                    _row = None
                    for _r0 in _rows:
                        if str(_r0.get("orderid") or _r0.get("orderId") or "") == order_id:
                            _row = _r0
                            break
                    if not _row:
                        continue
                    _st = str(_row.get("orderstatus") or _row.get("orderStatus") or "").lower()
                    try:
                        _avg = float(_row.get("averageprice") or _row.get("averagePrice") or 0)
                    except Exception:
                        _avg = 0.0
                    if _avg > 0:
                        _fill_px = _round_tick(_avg)
                    if _st in ("rejected", "cancelled", "failed"):
                        return {"error": (f"{broker} order FAILED: "
                                          f"{_row.get('text') or _row.get('statusmessage') or _st}. "
                                          f"Open position record NAHI hua (broker verify fail)."),
                                "preview": preview, "broker_response": _row}
                    if _st in ("complete", "completed", "filled", "executed"):
                        break
                except Exception:
                    continue
            if _fill_px:
                preview["fill_price"] = _fill_px
        elif broker == "shoonya":
            _sc = _get_config("shoonya") or {}
            from core.services.broker_shoonya_live import ShoonyaLive
            sh = ShoonyaLive(uid=_sc.get("uid", ""), password=_sc.get("pwd", ""),
                             totp_secret=_sc.get("secret", "") or _sc.get("secret_code", ""),
                             vendor_code=_sc.get("vc", ""), api_key=_sc.get("apikey", ""))
            sh.susertoken = _sc.get("access_token", "")
            sh.actid = _sc.get("actid", _sc.get("uid", ""))
            res = await sh.place_order(preview["symbol"], txn, broker_qty,
                                       product=preview.get("product", "I"))
            if not res.get("success"):
                return {"error": f"Shoonya rejected order: {res.get('error')}",
                        "preview": preview, "broker_response": res.get("data", {})}
            order_id = str((res.get("data") or {}).get("order_id", ""))
            broker_ref = preview["symbol"]
        # Track the live fill locally (entry: broker real fill > SHARED pricer
        # price). The shared pricer (contract_pricer.entry_price) is the SAME
        # function the paper trade uses - so paper and live of one contract
        # land on the same price.
        _px_src = float(preview.get("fill_price") or 0)
        _price_source = "broker-fill"
        if _px_src > 0:
            adj = _round_tick(_px_src)
        else:
            adj = 0.0
            # FIX (18-12): broker fill na mile to live entry = wahi LIMIT
            # price jo order me bheja gaya (same fresh tick). Pehle alag
            # entry_price() call se alag tick/slippage aa jata tha aur paper
            # vs live P&L match nahi karta tha.
            _lim_rec = float(preview.get("limit_price") or 0)
            if _lim_rec > 0:
                adj = _round_tick(_lim_rec)
                _price_source = "order-limit-fresh-ltp"
            if adj <= 0 and not fast:
                try:
                    from core.services.contract_pricer import entry_price as _shared_entry
                    _adj2, _src2 = _shared_entry(symbol, strike, opt, exp_ymd, side=txn, fresh=True)
                    if _adj2 and float(_adj2) > 0:
                        adj = _round_tick(float(_adj2))
                        _price_source = _src2 or "shared-pricer"
                except Exception:
                    adj = 0.0
            if adj <= 0 and not fast:
                premium = None
                try:
                    premium = LiveMarketData().get_option_ltp(symbol, strike, opt, exp_ymd, fresh=True)
                except Exception:
                    premium = None
                if not premium or float(premium) <= 0:
                    try:
                        premium = TradeModel().get_option_premium(symbol, opt, strike, exp_ymd)
                    except Exception:
                        premium = None
                if not premium or float(premium) <= 0:
                    spot = LiveMarketData().get_spot_price(symbol)
                    if not spot or spot <= 0:
                        return {"error": f"Live premium/spot nahi mila {symbol} {strike}{opt} - bina price ke live fill record nahi hoga"}
                    premium = model_premium(spot, strike, 7, opt, symbol=symbol)
                premium = TransactionCosts.apply_fill_slippage(float(premium), txn, is_live=True)
                adj = _round_tick(float(premium))
                _price_source = "model"
            if fast and adj <= 0:
                # Order broker me gaya par quote slow tha - position record
                # abhi bana do (price 0 = pending), tick se update hoga.
                adj = 0.0
                _price_source = "pending-quote"
        costs = TransactionCosts.calculate(adj * lots * lot, txn == "SELL", is_live=True)
        import datetime as _dt
        tm = TradeModel()
        tid = tm.insert_trade({
            "symbol": symbol, "option_type": opt, "strike_price": strike,
            "expiry_date": exp_ymd, "transaction_type": txn,
            "quantity": lots, "lot_size": lot, "entry_price": adj,
            "stop_loss": float(req.stop_loss or 0), "target": float(req.take_profit or 0),
            "sl_unit": sltp_unit(req.sl_unit), "tp_unit": sltp_unit(req.tp_unit),
            "total_cost": costs["total"],
            "entry_date": _dt.datetime.now().strftime("%Y-%m-%d"),
            "trade_mode": "live", "broker_order_id": order_id,
            "strategy_id": req.strategy_id,
            "auto_action": __import__("json").dumps({
                "native_sltp": bool(_tpsl_native),
                "broker_tpsl_stop": _tpsl_sl,
                "broker_tpsl_target": _tpsl_tp,
                "broker_tpsl_sl_offset": _tpsl_sl_off,
                "broker_tpsl_tp_offset": _tpsl_tp_off,
            }),
        })
        # Mirror: strategy me Paper ON bhi hai to ek PAPER COPY bhi dalo
        # (user rule: dono ON to ek hi signal par DONO orders dikhen/lagen).
        # Fail SILENT NAHI: note response me jata hai (paper_mirror_note) -
        # pehle `except: pass` tha, isliye agar mirror fail hota to sirf
        # live order dikhta tha, paper gayab - aur reason bhi chhup jata tha.
        _paper_tid, _pm_note = _paper_mirror_insert(
            req.strategy_id, tm, adj, costs, _dt, lots, lot,
            symbol, opt, strike, exp_ymd, txn,
            float(req.stop_loss or 0), float(req.take_profit or 0),
            sl_unit=req.sl_unit, tp_unit=req.tp_unit)
        _lresp = {"success": True, "trade_id": tid, "broker_order_id": order_id,
                "broker": broker, "broker_symbol": broker_ref, "quantity": broker_qty,
                "entry_price": round(adj, 2), "mode": "live",
                "ltp": float(preview.get("ltp") or 0) or None,
                "price_source": _price_source,
                "expiry": exp_ymd, "strike": strike, "option_type": opt,
                "order_type": (preview.get("order_type") or ""),
                "limit_price": float(preview.get("limit_price") or 0) or None,
                "signal_time": _signal_time,
                "quote_time": preview.get("quote_time") or "",
                "broker_send_time": preview.get("broker_send_time") or "",
                "limit_source": preview.get("limit_source") or ""}
        # Dual-mode sync (user rule: Paper + Live dono ON = ek hi signal, EK HI
        # reference price): paper mirror ki ID bhi wapas bhejo UI comparison
        # ke liye - mirror entry price = live adj (same number).
        if _paper_tid:
            _lresp["paper_trade_id"] = _paper_tid
            _lresp["synced_with_paper"] = True
        if _pm_note:
            _lresp["paper_mirror_note"] = _pm_note
        if _order_attempts:
            _lresp["order_attempts"] = _order_attempts
        # Paper-vs-live price check: same strategy + same symbol + same option
        # type ka latest PAPER entry - UI isko side-by-side dikhata hai.
        try:
            _paper_ref = _latest_paper_entry(req.strategy_id, symbol, opt)
            if _paper_ref:
                _lresp["paper_ref"] = _paper_ref
                _pl = float(_paper_ref.get("entry_price") or 0)
                if _pl > 0:
                    _lresp["paper_live_delta"] = round(adj - _pl, 2)
                    _lresp["paper_live_delta_pct"] = round((adj - _pl) / _pl * 100, 2) if _pl else 0.0
        except Exception:
            pass
        if _rolled_to:
            _lresp["rolled_to"] = _rolled_to
        return _lresp
    except Exception as e:
        import traceback
        traceback.print_exc()
        return {"error": f"Live order failed: {str(e)}"}
