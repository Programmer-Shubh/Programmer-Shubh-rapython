"""Unified execution: Paper -> Fyers. Single router for Strategy/Webhook/Live."""
from typing import Dict, List
from core.services.live_market_data import LiveMarketData
from utils.helpers import get_lot_size, get_strike_step
from core.services.transaction_costs import TransactionCosts

def execute(legs: List[Dict], symbol: str, mode: str = "PAPER", sl: float = 1500, tp: float = 3000,
            sl_unit=None, tp_unit=None) -> Dict:
    """legs: [{option_type, transaction, lots, strike_selection, otm_distance}]"""
    mode = mode.upper()
    if mode == "PAPER":
        # Market-hours gate (button/webhook PAPER entries): band market me
        # fantasy rate par order nahi. LIVE broker flow untouched (AMO etc.
        # broker khud handle karta hai).
        try:
            from core.services.sl_monitor import market_open_ist as _mkt
            if not bool(_mkt()):
                return {"error": "Market band hai - paper trade sirf market hours me lagega (Mon-Fri 9:15-3:30 IST)."}
        except Exception:
            pass
        # 3:00 PM entry cutoff (user rule).
        try:
            from core.services.sl_monitor import entry_open_ist as _eok
            from core.services.sl_monitor import entry_block_reason as _ebr
            if not bool(_eok()):
                return {"error": _ebr()}
        except Exception:
            pass
    # Official-lot gate (fail-closed): unverified lot par order BLOCK.
    try:
        from utils.helpers import lot_guard_error as _lge5
        _lot_err5 = _lge5(symbol)
        if _lot_err5:
            return {"error": _lot_err5}
    except Exception:
        pass
    live = LiveMarketData()
    spot = live.get_spot_price(symbol) or 0
    if spot <= 0:
        sd = live.get_live_spot(symbol)
        spot = float(sd["spot"]) if sd and sd.get("spot") else 0
    if mode == "PAPER":
        from core.models.trade_model import TradeModel
        # place first leg as paper trade (multi-leg handled via Backtest spread later)
        leg = legs[0] if legs else {"option_type":"CE","transaction":"buy","lots":1}
        step = get_strike_step(symbol)
        atm = round(spot/step)*step if spot and step else 0
        otm = int(leg.get("otm_distance",1))
        sel = leg.get("strike_selection","atm")
        if sel == "otm": strike = atm + (otm*step if leg["option_type"]=="CE" else -otm*step)
        elif sel == "itm": strike = atm + (-otm*step if leg["option_type"]=="CE" else otm*step)
        else: strike = atm
        # premium via unified model (per-symbol IV, floor 1.5 — backtest parity).
        # DTE: weekly legs -> 7, monthly -> 28 (pehle hardcoded 7 tha, monthly
        # paper entry backtest se sasta/mahanga padta tha).
        premium = 0
        try:
            from utils.helpers import model_premium, model_iv
            _exp_hint = str((leg.get("expiry") or "")).lower()
            _dte = 28 if _exp_hint == "monthly" else 7
            premium = model_premium(spot, strike, _dte, leg["option_type"], symbol=symbol)
        except Exception:
            premium = 0  # purana spot*2% synthetic HATAYA - fantasy fill nahi
        if not premium or premium <= 0:
            return {"error": f"No premium for {symbol} {strike}{leg['option_type']} (spot/model fail) - order nahi laga"}
        adj = TransactionCosts.apply_fill_slippage(premium, leg["transaction"].upper(), is_live=False)
        lot = get_lot_size(symbol)
        costs = TransactionCosts.calculate(adj * int(leg.get("lots",1)) * lot, leg["transaction"].lower()=="sell", is_live=False)
        tm = TradeModel()
        try:
            from utils.helpers import model_iv as _miv
            _eiv = _miv(symbol)
        except Exception:
            _eiv = None
        tid = tm.insert_trade({"symbol":symbol,"option_type":leg["option_type"],"strike_price":strike,"expiry_date":"","transaction_type":leg["transaction"].upper(),"quantity":int(leg.get("lots",1)),"lot_size":lot,"entry_price":adj,"stop_loss":sl,"target":tp,"total_cost":costs["total"],"entry_date":__import__("datetime").date.today().strftime("%Y-%m-%d"),"entry_iv":_eiv})
        return {"mode":"PAPER","trade_id":tid,"strike":strike,"premium":adj}
    # Live: route to the broker (Fyers is the main broker).
    broker_map = {"FYERS": "fyers", "FYN": "fyers", "ANGEL": "angel", "BIGUL": "bigul"}
    broker = broker_map.get(mode, "fyers")
    try:
        if broker == "fyers":
            from core.services.broker_fyers import FyersV3
            cfg = _broker_config("fyers")
            fy = FyersV3(app_id=cfg.get("app_id", ""), secret_key=cfg.get("secret", ""),
                         redirect_uri=cfg.get("redirect_uri", ""),
                         access_token=cfg.get("access_token", ""),
                         refresh_token=cfg.get("refresh_token", ""))
            if not fy.access_token:
                return {"error": "Fyers connected nahi hai - Brokers tab se Connect karo"}
            leg = legs[0] if legs else {"option_type": "CE", "transaction": "BUY", "lots": 1}
            lot = get_lot_size(symbol)
            qty = int(leg.get("lots", 1)) * lot
            expiry = leg.get("expiry") or ""
            strike = leg.get("strike") or 0
            _opt_l = str(leg.get("option_type", "CE")).upper()
            _txn_l = str(leg.get("transaction", "BUY")).upper()
            from core.services.symbol_resolver import _fyers_symbol
            fy_sym = _fyers_symbol(symbol, expiry, float(strike or 0), _opt_l)
            import asyncio as _aio

            _tpsl_holder = []
            _fp_holder = []

            async def _place_safe():
                # ONE FRESH LTP (WS / direct Fyers quote) - koi cache/model/
                # MARKET fail-open nahi. 429/timeout => ABORT cleanly.
                import asyncio
                import concurrent.futures as _cf
                from core.services.execution_price import resolve_fresh_ltp
                def _get_fp():
                    return resolve_fresh_ltp(symbol, float(strike or 0), _opt_l, expiry)
                try:
                    asyncio.get_running_loop()
                    _ex = _cf.ThreadPoolExecutor(max_workers=1)
                    try:
                        _fp = _ex.submit(_get_fp).result(timeout=8.0)
                    finally:
                        _ex.shutdown(wait=False, cancel_futures=True)
                except RuntimeError:
                    _fp = _get_fp()
                if not _fp or _fp.ltp <= 0:
                    return {"success": False, "data": {},
                            "error": "Fresh LTP na mila (WS/quote 429/timeout) - webhook LIVE order ABORT",
                            "rejection_type": "rate_limit", "execution_mode": "LIVE"}
                _fp_holder.append(_fp)
                _lp = _fp.execution_price(_txn_l)
                # BROKER-side SL/TP (user rule: live order ke sath SL/TP lage):
                # manual live order jaisa hi - absolute level (sltp_premium_
                # level, paper wali hi math) -> Fyers OFFSET points me
                # (_tpsl_offsets, legType=1 place_order andar lagata hai).
                # Ref price na ho to offsets 0 (kuch na bhejo, galat distance
                # kabhi nahi). Webhook live par DB trade record banta hi
                # nahi, isliye broker TPSL hi protection hai - double-exit
                # ka sawal nahi.
                _sl_off = 0.0
                _tp_off = 0.0
                if _lp > 0:
                    try:
                        from utils.helpers import sltp_premium_level as _lvl_e
                        from routes.broker import _tpsl_offsets as _offs_e
                        _lots_e = int(leg.get("lots", 1) or 1)
                        _sl_lv = float(_lvl_e(_lp, float(sl or 0), _lots_e, lot,
                                              _txn_l, True, unit=sl_unit) or 0)
                        _tp_lv = float(_lvl_e(_lp, float(tp or 0), _lots_e, lot,
                                              _txn_l, False, unit=tp_unit) or 0)
                        _sl_off, _tp_off = _offs_e(_lp, _sl_lv, _tp_lv, _txn_l)
                    except Exception:
                        _sl_off = 0.0
                        _tp_off = 0.0
                _tpsl_holder.append((_sl_off, _tp_off))
                return await fy.place_order(fy_sym, _txn_l, qty, order_type="LTP",
                                            price=_lp, validity="IOC",
                                            stop_loss=_sl_off, take_profit=_tp_off)

            res = _aio.run(_place_safe())
            if not res.get("success"):
                return {"error": f"Fyers rejected order ({res.get('rejection_type') or 'other'}): {res.get('error')}",
                        "rejection_type": res.get("rejection_type") or "other",
                        "execution_mode": "LIVE"}
            _so, _to = (_tpsl_holder[0] if _tpsl_holder else (0.0, 0.0))
            _fp0 = _fp_holder[0] if _fp_holder else None
            return {"mode": "LIVE", "execution_mode": "LIVE", "broker": "fyers",
                    "symbol": fy_sym, "fetched_ltp": (_fp0.ltp if _fp0 else 0),
                    "bid": (_fp0.bid if _fp0 else 0),
                    "ask": (_fp0.ask if _fp0 else 0),
                    "spread": (_fp0.spread if _fp0 else 0),
                    "ltp_source": (_fp0.source if _fp0 else "none"),
                    "order_type": "LTP", "limit_price": (_fp0.execution_price(_txn_l) if _fp0 else 0),
                    "order_id": (res.get("data") or {}).get("order_id", ""),
                    "tpsl_attached": bool(_so > 0 or _to > 0),
                    "stop_loss_offset": _so, "take_profit_offset": _to}
        else:
            return {"error": f"Live broker {mode} not configured"}
    except Exception as e:
        return {"error": str(e)}


def _broker_config(name):
    """Stored broker config (DB + env seed) for the live router."""
    try:
        from routes.broker import _get_config
        return _get_config(name) or {}
    except Exception:
        return {}
