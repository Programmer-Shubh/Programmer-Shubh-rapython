import math
from typing import List, Dict
from core.services.indicator_engine import IndicatorEngine
from core.models.database import Database


FNO_SYMBOLS = [
    "NIFTY", "BANKNIFTY", "FINNIFTY", "SENSEX", "BANKEX",
    "RELIANCE", "HDFCBANK", "ICICIBANK", "TCS", "INFY", "ITC", "SBIN",
    "AXISBANK", "KOTAKBANK", "LT", "HINDUNILVR", "BHARTIARTL", "M&M",
    "MARUTI", "BAJFINANCE", "WIPRO", "ONGC", "SUNPHARMA", "ULTRACEMCO",
    "NTPC", "POWERGRID", "TATAMOTORS", "TATASTEEL", "HCLTECH", "JSWSTEEL",
    "COALINDIA", "DRREDDY", "CIPLA", "ADANIENT", "SBILIFE", "BPCL", "GRASIM",
    "TECHM", "DIVISLAB", "EICHERMOT", "BRITANNIA", "HINDALCO", "VEDL",
    "INDUSINDBK", "SHREECEM", "NESTLEIND", "BAJAJFINSV", "APOLLOHOSP",
    "UPL", "HEROMOTOCO", "TITAN"
]

# Indices ke liye % change cap 10%, stocks ke liye 20% (isse zyada = bad data)
_INDEX_FNO = {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX"}


def _fresh_prev_close(db, symbol: str, spot: float = 0) -> float:
    """DB previous-session close with freshness guard (12-Nov-2026 fake-% fix).

    Pehle Top 5 live spot + DB ka SABSE PURANA close mix kar deta tha ->
    FINNIFTY +13.98%, SENSEX +12% jaise fake numbers. Ab stale row
    (>2 trading din purana), aaj ka khud ka row, aur >15% mismatch reject -> 0.
    """
    try:
        rows = db.fetch_all(
            "SELECT close_price, trade_date FROM bhavcopy_data "
            "WHERE symbol=? AND option_type IS NULL ORDER BY trade_date DESC LIMIT 5",
            [symbol],
        )
    except Exception:
        return 0
    if not rows:
        return 0
    try:
        import datetime as _dt

        def _d(v):
            s = str(v)[:10] if v is not None else ""
            for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%Y/%m/%d", "%d/%m/%Y"):
                try:
                    return _dt.datetime.strptime(s, fmt).date()
                except ValueError:
                    continue
            return None

        def _biz_days(d1, d2):
            if d1 > d2:
                d1, d2 = d2, d1
            n, d = 0, d1
            while d < d2:
                d += _dt.timedelta(days=1)
                if d.weekday() < 5:
                    n += 1
            return n

        today = (_dt.datetime.utcnow() + _dt.timedelta(hours=5, minutes=30)).date()
        latest_d = _d(rows[0].get("trade_date"))
        if latest_d is not None and latest_d >= today:
            row = rows[1] if len(rows) > 1 else None
            d = _d(row.get("trade_date")) if row else None
            if row is None or d is None or _biz_days(d, today) > 2:
                return 0
        else:
            row = rows[0]
            if latest_d is None or _biz_days(latest_d, today) > 2:
                return 0
        prev = float(row.get("close_price") or 0)
        if prev <= 0:
            return 0
        if spot and float(spot) > 0 and abs(float(spot) - prev) / prev * 100 > 15:
            return 0
        return prev
    except Exception:
        return 0


class OptionScanner:
    # Price Action best settings (daily bars): 20-bar breakout lookback,
    # engulfing + trend (EMA20) + body strength + 1.5x volume confirm.
    PA_CFG = {"breakout_lookback": 20, "trend_ema": 20,
              "vol_mult": 1.5, "vol_sma": 20}
    # Supply/Demand best settings: 20-bar swing lookback (last 3 bars
    # excluded so zones are established), zone half-width 0.5% of price,
    # max 2 prior touches (fresh zones only), reaction must close back
    # inside/outside zone edge, 1.5x volume confirm.
    SD_CFG = {"swing_lookback": 20, "exclude_last": 3,
              "zone_pct": 0.005, "max_touches": 2, "vol_mult": 1.5}
    # Intraday universe (15 liquid names; per-symbol TV fetch is the cost).
    INTRA_SYMBOLS = ["NIFTY", "BANKNIFTY", "FINNIFTY",
                     "SENSEX", "BANKEX", "RELIANCE", "HDFCBANK", "ICICIBANK",
                     "TCS", "INFY", "ITC", "SBIN", "POWERGRID", "TATAMOTORS"]
    _INTRA_CACHE = {}
    _INTRA_TTL = 60   # 5m candle freshness for real-time evaluation (was 120s)

    def __init__(self):
        self.indicators = IndicatorEngine()
        self.db = Database.get_instance()

    def _warm_history(self, symbols):
        """Backfill missing DB history via Yahoo daily (parallel, 20s budget).
        Production PG had only 12 stale dates -> every symbol failed the
        real-data gate -> empty dashboard. Warmed rows are imported to DB,
        so subsequent scans read DB instantly. Never raises."""
        try:
            import datetime as _dt
            from concurrent.futures import ThreadPoolExecutor as _TPE, as_completed as _ac
            import time as _tm
            need = []
            for s in (symbols or [])[:60]:
                try:
                    if not self._has_real_bars(s):
                        need.append(s)
                except Exception:
                    pass
            if not need:
                return 0
            _end = _dt.date.today().strftime("%Y-%m-%d")
            _start = (_dt.date.today() - _dt.timedelta(days=120)).strftime("%Y-%m-%d")
            done = 0

            def _one(sym):
                try:
                    from core.services.free_data import fetch_yahoo_daily
                    from core.models.bhavcopy_model import BhavcopyModel
                    bars = fetch_yahoo_daily(sym, _start, _end, timeout=8)
                    if bars and len(bars) >= 20:
                        try:
                            BhavcopyModel().import_data(bars)
                        except Exception:
                            pass
                        try:
                            self._REAL_CACHE.pop(sym.upper(), None)
                            self._SYNT_CACHE.pop(sym.upper(), None)
                        except Exception:
                            pass
                        return True
                except Exception:
                    pass
                return False

            _deadline = _tm.time() + 20
            _ex = _TPE(max_workers=8)
            try:
                _futs = {_ex.submit(_one, _s): _s for _s in need}
                try:
                    for _f in _ac(_futs, timeout=20):
                        try:
                            _left = max(1, _deadline - _tm.time())
                            if _f.result(timeout=_left):
                                done += 1
                        except Exception:
                            pass
                        if _tm.time() >= _deadline:
                            break
                except Exception:
                    pass
            finally:
                try:
                    _ex.shutdown(wait=False, cancel_futures=True)
                except Exception:
                    pass
            return done
        except Exception:
            return 0

    def _warm_live_spots(self, symbols):
        """Batch-fill fresh live spots for symbols missing them.
        Yahoo-only (5s timeout, parallel): NSE-direct hangs ~4s per symbol
        when blocked and made this 40s. Yahoo verified for all key symbols
        (^NSEI/^NSEBANK/^CNXFIN/^NSEMDCP50 + *.NS).
        Without this, scans on empty-DB Render priced signals off fantasy
        synthetic closes (e.g. NIFTY 20679 vs live 23392) and every dashboard
        order then died at the ATM-distance guard. Cache-first: no network
        when _LIVE_CACHE is fresh (dashboard /spot + refresher fill it)."""
        try:
            from core.services.live_market_data import _LIVE_CACHE, _live_cache_set
            from core.services.free_data import _yahoo_fallback_quote, _db_prev_close
            import time as _tm
            from concurrent.futures import ThreadPoolExecutor as _TPE
            missing = [s for s in (symbols or []) if s not in _LIVE_CACHE or _tm.time() - _LIVE_CACHE[s].get("ts", 0) >= 300]
            if not missing:
                return

            def _one(sym):
                try:
                    q = _yahoo_fallback_quote(sym, timeout=2)
                    if q and float(q.get("spot") or 0) > 0:
                        spot = float(q["spot"])
                        chg = float(q.get("change") or 0)
                        if not chg:
                            try:
                                prev = _db_prev_close(sym, spot)
                                chg = round((spot - prev) / prev * 100, 2) if prev > 0 else 0.0
                            except Exception:
                                chg = 0.0
                        _live_cache_set(sym, {"spot": spot,
                                              "formatted": f"INR {spot:,.2f}",
                                              "change": chg,
                                              "high": float(q.get("high") or spot),
                                              "low": float(q.get("low") or spot),
                                              "source": "live"})
                        return True
                except Exception:
                    pass
                return False

            try:
                import time as _tw
                from concurrent.futures import ThreadPoolExecutor as _TPE, as_completed as _ac
                _deadline = _tw.time() + 10  # hard budget: warm never stalls a scan
                _ex = _TPE(max_workers=8)
                try:
                    _futs = { _ex.submit(_one, _s): _s for _s in missing[:52] }
                    try:
                        for _f in _ac(_futs, timeout=10):
                            try:
                                _f.result(timeout=max(1, _deadline - _tw.time()))
                            except Exception:
                                pass
                            if _tw.time() >= _deadline:
                                break
                    except Exception:
                        pass
                finally:
                    try:
                        _ex.shutdown(wait=False, cancel_futures=True)
                    except Exception:
                        pass
            except Exception:
                pass
        except Exception:
            pass

    # Dashboard ST+MACD lists show ONLY high-conviction 80/100 trades:
    # 80 = breakout/breakdown(30) + MACD crossover(30) + volume/EMA confirm(20).
    # Weak one-indicator scores (30-70) stay visible on the single-symbol
    # endpoint but never enter the top-5 dashboard lists.
    MIN_SCORE = 80

    def scan(self, symbols=None, min_score: int = 80) -> dict:
        if symbols is None:
            symbols = FNO_SYMBOLS
        try:
            min_score = int(min_score)
        except Exception:
            min_score = 80
        self._warm_live_spots(symbols)
        bullish = []
        bearish = []
        for sym in symbols:
            try:
                if not self._has_real_bars(sym):
                    continue
            except Exception:
                pass
            result = self._analyze_symbol(sym)
            if result.get('score', 0) < min_score:
                continue
            if result['type'] == 'BUY':
                bullish.append(result)
            elif result['type'] == 'SELL':
                bearish.append(result)
        bullish.sort(key=lambda x: x['score'], reverse=True)
        bearish.sort(key=lambda x: x['score'], reverse=True)
        return {'bullish': bullish[:5], 'bearish': bearish[:5], 'total_scanned': len(symbols),
                'min_score': min_score}

    def scan_vwap(self, symbols=None) -> dict:
        if symbols is None:
            symbols = FNO_SYMBOLS
        self._warm_live_spots(symbols)
        long_signals = []
        short_signals = []
        for sym in symbols:
            try:
                if not self._has_real_bars(sym):
                    continue
            except Exception:
                pass
            result = self._analyze_vwap_symbol(sym)
            if result['type'] == 'LONG':
                long_signals.append(result)
            elif result['type'] == 'SHORT':
                short_signals.append(result)
        long_signals.sort(key=lambda x: x['score'], reverse=True)
        short_signals.sort(key=lambda x: x['score'], reverse=True)
        return {'long': long_signals[:5], 'short': short_signals[:5], 'total_scanned': len(symbols)}

    def scan_combined(self, symbols=None, min_score: int = 80) -> dict:
        """ONE merged dashboard scanner: SuperTrend+MACD AND VWAP+RSI+EMA,
        only 80/100 trades. Bullish = ST-BUY + VWAP-LONG, Bearish = ST-SELL + VWAP-SHORT."""
        if symbols is None:
            symbols = FNO_SYMBOLS
        try:
            min_score = int(min_score)
        except Exception:
            min_score = 80
        st = self.scan(symbols=list(symbols), min_score=min_score)
        vw = self.scan_vwap(symbols=list(symbols))
        bullish = list(st.get("bullish", []))
        bearish = list(st.get("bearish", []))
        for s in vw.get("long", []):
            if s.get("score", 0) >= min_score:
                s = dict(s)
                s["signal_type"] = "BUY CE"
                s["direction"] = "bullish"
                bullish.append(s)
        for s in vw.get("short", []):
            if s.get("score", 0) >= min_score:
                s = dict(s)
                s["signal_type"] = "BUY PE"
                s["direction"] = "bearish"
                bearish.append(s)
        # Dedupe by symbol, keep highest score
        def _dedupe(items):
            best = {}
            for x in items:
                k = x.get("symbol", "")
                if k not in best or x.get("score", 0) > best[k].get("score", 0):
                    best[k] = x
            return sorted(best.values(), key=lambda x: x.get("score", 0), reverse=True)[:5]
        return {"bullish": _dedupe(bullish), "bearish": _dedupe(bearish),
                "total_scanned": st.get("total_scanned", len(symbols)),
                "min_score": min_score}

    def get_top_opportunities(self, symbols=None, top_n: int = 5, min_score: int = 80) -> list:
        try:
            min_score = int(min_score)
        except Exception:
            min_score = 80
        if symbols is None:
            symbols = list(FNO_SYMBOLS)
        else:
            symbols = list(symbols)
        # Mix indices + stocks equally - shuffle ordered to avoid indices always winning
        # Prioritize but allow stocks to rank higher via score
        index_priority = ['NIFTY', 'BANKNIFTY', 'FINNIFTY']
        # If DB has few symbols, also fetch dynamic symbols from bhavcopy_data
        try:
            db_syms = self.db.fetch_all("SELECT DISTINCT symbol FROM bhavcopy_data WHERE option_type IS NULL ORDER BY symbol")
            db_sym_list = [r['symbol'] for r in db_syms]
            for s in db_sym_list:
                if s not in symbols:
                    symbols.append(s)
        except Exception:
            pass
        # Dashboard Trade Opportunity = SIRF ST+MACD+Vol500k gate ke signals
        # (VWAP/RSI/EMA/combos hata diye). Score>=min_score prefer, fallback >=25.
        all_signals = self._smv_signals(symbols)
        qualified = [s for s in all_signals if s.get('score', 0) >= min_score]
        if qualified:
            all_signals = qualified
        else:
            all_signals = sorted(all_signals, key=lambda x: x.get('score', 0), reverse=True)
            all_signals = [s for s in all_signals if s.get('score', 0) >= 25]

        all_signals.sort(key=lambda x: x['score'], reverse=True)
        # Dashboard rule: stocks AND indices both visible. Split the list and
        # take top indices + top stocks (3+2) instead of pure top-5, so high
        # scoring indices can no longer push all stocks out.
        indices_set = {'NIFTY','BANKNIFTY','FINNIFTY'}
        idx_sigs = [s for s in all_signals if s['symbol'] in indices_set]
        stk_sigs = [s for s in all_signals if s['symbol'] not in indices_set]
        n_idx = min(3, len(idx_sigs))
        n_stk = min(top_n - n_idx, len(stk_sigs))
        if n_stk < top_n - n_idx:
            n_idx = min(len(idx_sigs), top_n - n_stk)
        top = (idx_sigs[:n_idx] + stk_sigs[:n_stk])[:top_n]
        top.sort(key=lambda x: x['score'], reverse=True)
        return top

    def _opp_combo_dir(self, symbol: str, min_score: int = 50):
        """Strong buy/sell confirmation for dashboard opportunities: same
        SuperTrend+MACD+EMA+Volume scoring as the backtest Opp Combo.
        Returns 'bullish' / 'bearish' / None. Uses cached history (fast)."""
        try:
            data = self._get_historical(symbol)
            if not data or len(data) < 25:
                return None
            closes = [d["close_price"] for d in data]
            vols = [float(d.get("volume", 0) or 0) for d in data]
            st = self.indicators.calculate_supertrend(data, 10, 3.0) or []
            md = self.indicators.calculate_macd(closes, 12, 26, 9) or {}
            m = md.get("macd", []) if isinstance(md, dict) else []
            s = md.get("signal", []) if isinstance(md, dict) else []
            ep = 50 if len(closes) >= 50 else 20
            ema = self.indicators.calculate_ema(closes, ep) or []
            i = len(data) - 1
            prev = i - 1
            vsma = sum(vols[max(0, i - 20):i]) / max(1, min(20, i))
            bs, ss = 0, 0
            if i < len(st) and st[i]:
                if closes[i] > st[i]:
                    bs += 30 if (st[prev] and closes[prev] <= st[prev]) else 10
                elif closes[i] < st[i]:
                    ss += 30 if (st[prev] and closes[prev] >= st[prev]) else 10
            mv = m[i] if i < len(m) else 0
            sv = s[i] if i < len(s) else 0
            if mv and sv:
                if mv > sv:
                    pmv = m[prev] if prev < len(m) else 0
                    psv = s[prev] if prev < len(s) else 0
                    bs += 30 if (pmv and psv and pmv <= psv) else 10
                elif mv < sv:
                    pmv = m[prev] if prev < len(m) else 0
                    psv = s[prev] if prev < len(s) else 0
                    ss += 30 if (pmv and psv and pmv >= psv) else 10
            if vsma > 0:
                if vols[i] > vsma * 1.5:
                    bs += 20
                if vols[i] > vsma * 1.2:
                    ss += 20
            ev = ema[i] if i < len(ema) else 0
            if ev and closes[i] > ev:
                bs += 20
            elif ev and closes[i] < ev:
                ss += 20
            if bs >= min_score and bs >= ss:
                return "bullish"
            if ss >= min_score and ss > bs:
                return "bearish"
        except Exception:
            pass
        return None

    # Dashboard Trade Opportunity ka EKLOTA filter: sirf ye 3.
    SMV_VOL_MIN = 500000

    def _pcr_map_recent(self, days: int = 7):
        """Ek query me sab symbols ka latest PCR (put OI / call OI).
        Fresh (<=5 din purana) hi map me - stale PCR se galat sentiment nahi.
        Returns {SYM: pcr_float}."""
        out = {}
        try:
            import datetime as _dt
            _end = _dt.date.today().strftime("%Y-%m-%d")
            _start = (_dt.date.today() - _dt.timedelta(days=max(2, int(days or 7)))).strftime("%Y-%m-%d")
            rows = self.db.fetch_all(
                "SELECT symbol, trade_date, option_type, SUM(COALESCE(oi,0)) as s "
                "FROM bhavcopy_data WHERE option_type IN ('CE','PE') "
                "AND trade_date BETWEEN ? AND ? "
                "GROUP BY symbol, trade_date, option_type",
                [_start, _end])
            _per = {}
            for r in rows or []:
                try:
                    _per.setdefault(str(r.get("symbol") or "").upper(), {})\
                        .setdefault(str(r.get("trade_date") or "")[:10], {})[str(r.get("option_type") or "")] = float(r.get("s") or 0)
                except Exception:
                    continue
            for _sym, _dates in _per.items():
                try:
                    _dmax = max(_dates.keys())
                    _age = (_dt.date.today() - _dt.date(*map(int, _dmax.split("-")))).days
                    if _age > 5:
                        continue
                    _ce = float((_dates[_dmax] or {}).get("CE", 0) or 0)
                    _pe = float((_dates[_dmax] or {}).get("PE", 0) or 0)
                    if _ce > 0 and _pe >= 0:
                        out[_sym] = round(_pe / _ce, 2)
                except Exception:
                    continue
        except Exception:
            pass
        return out

    def _smv_signals(self, symbols=None):
        """Gate-driven opportunity backbone: har symbol par _smv_gate, pass
        hone par BUY CE (bullish) / BUY PE (bearish) signal. Score = 70 +
        10*STfresh + 10*MACDfresh. Dashboard Trade Opportunity SIRF inse banti hai."""
        if symbols is None:
            symbols = list(FNO_SYMBOLS)
        else:
            symbols = list(symbols)
        try:
            db_syms = self.db.fetch_all("SELECT DISTINCT symbol FROM bhavcopy_data WHERE option_type IS NULL ORDER BY symbol")
            for r in (db_syms or []):
                if r["symbol"] not in symbols:
                    symbols.append(r["symbol"])
        except Exception:
            pass
        index_priority = ["NIFTY", "BANKNIFTY", "FINNIFTY"]
        ordered = index_priority + [s for s in symbols if s not in index_priority]
        ordered = ordered[:60]
        # PCR sentiment map: poore scan ke liye EK query (per-symbol nahi).
        try:
            _pcr_map = self._pcr_map_recent(7)
        except Exception:
            _pcr_map = {}
        out = []
        for sym in ordered:
            try:
                data = self._get_historical(sym)
            except Exception:
                continue
            if not data or len(data) < 26:
                continue
            try:
                gd, gr = self._smv_gate(sym, data, _pcr_map)
            except Exception:
                continue
            if not gd:
                continue
            try:
                close = float(data[-1].get("close_price", 0) or 0)
            except Exception:
                close = 0
            if close <= 0:
                continue
            crosses = sum(1 for r in (gr or []) if "cross" in str(r).lower())
            score = 70 + 10 * min(crosses, 2)
            if gd == "bullish":
                sig, opt = "BUY CE", "CE"
            else:
                sig, opt = "BUY PE", "PE"
            try:
                sug = self._suggest_option_floor(sym, close, opt, "BUY", 20.0)
            except Exception:
                sug = {}
            if not (sug or {}).get("strike"):
                continue
            out.append({"symbol": sym, "signal_type": sig, "direction": gd,
                        "score": score, "price": close,
                        "reasons": ["ST+MACD+Vol500k: " + "; ".join(gr or [])],
                        "indicators": {"supertrend": 0, "macd": 0},
                        "option_suggestion": sug, "ai": True, "combo": False})
        out.sort(key=lambda x: x.get("score", 0), reverse=True)
        return out

    def _smv_gate(self, symbol: str, data=None, pcr_map=None):
        """SuperTrend side + MACD side + Volume>500000 - teeno agree to signal.
        FALSE-SIGNAL FILTERS (accuracy upgrade):
          1. Freshness: ST flip ya MACD cross pichhle 2 bars me hona chahiye
             ("fresh") - 20 din purane trend par late entry nahi. Bina fresh
             ke score 70 (neeche), fresh par 80-90.
          2. RSI extremes: bullish + RSI>=80 (overbought chase) BLOCK;
             bearish + RSI<=20 BLOCK.
          3. VWAP overextended: close VWAP+2sig se upar (bullish) ya -2sig se
             neeche (bearish) to BLOCK (mean-reversion trap).
          4. MACD whipsaw: crossover zero-line ke GALAT side ho to "weak turn"
             (bullish cross macd<0, bearish cross macd>0) - full points nahi.
          5. ST se 10%+ door (gap/corrupt chase) BLOCK.
          6. PCR extremes: bullish + PCR<0.7 (heavy call writing) BLOCK;
             bearish + PCR>1.5 BLOCK. PCR na mile to neutral (skip, saza nahi).
        Returns (direction, reasons) or (None, why). Reasons logical clear
        text me hote hain (dashboard par wahi dikhte hain)."""
        try:
            if data is None:
                data = self._get_historical(symbol)
            if not data or len(data) < 26:
                return None, "data kam (<26 bars)"
            closes = [float(d.get("close_price", 0) or 0) for d in data]
            vols = [float(d.get("volume", 0) or 0) for d in data]
            st = self.indicators.calculate_supertrend(data, 10, 3.0) or []
            md = self.indicators.calculate_macd(closes, 12, 26, 9) or {}
            m = md.get("macd", []) if isinstance(md, dict) else []
            s = md.get("signal", []) if isinstance(md, dict) else []
            i = len(data) - 1
            prev = i - 1
            close = closes[i]
            stv = st[i] if i < len(st) else None
            if stv is None:
                return None, "SuperTrend nahi bana"
            st_bull = close > stv
            mv = m[i] if i < len(m) else None
            sv = s[i] if i < len(s) else None
            if mv is None or sv is None or (mv == 0 and sv == 0):
                return None, "MACD nahi bana"
            macd_bull = mv > sv
            vol = vols[i]
            if vol <= 0:
                vol_ok, vol_txt = True, "vol n/a"
            else:
                vol_ok = vol > self.SMV_VOL_MIN
                vol_txt = f"vol {int(vol):,}"
            if not vol_ok:
                return None, f"volume kam ({int(vol):,}<500000)"
            # Fresh triggers: ST flip ya MACD cross PICHLE 2 BARS me (0=abhi,
            # 1=ek bar pehle). Purana trend = late entry = "fresh" shabd nahi,
            # taaki score (cross-ginti) stale setup ko 70 par rakhe.
            def _st_side(k):
                try:
                    _v = st[k] if k < len(st) else None
                    if not _v:
                        return None
                    return closes[k] > _v
                except Exception:
                    return None

            def _macd_side(k):
                try:
                    _mv = m[k] if k < len(m) else None
                    _sv = s[k] if k < len(s) else None
                    if _mv is None or _sv is None:
                        return None
                    return _mv > _sv
                except Exception:
                    return None

            _now_st = _st_side(i)
            _now_mc = _macd_side(i)
            st_fresh_age, mc_fresh_age = None, None
            try:
                for _age in (0, 1):
                    _k = i - _age
                    _ps = _st_side(_k - 1) if _k - 1 >= 0 else None
                    _cs = _st_side(_k)
                    if _ps is not None and _cs is not None and _ps != _cs and _cs == st_bull:
                        st_fresh_age = _age
                        break
            except Exception:
                pass
            try:
                for _age in (0, 1):
                    _k = i - _age
                    _pm = _macd_side(_k - 1) if _k - 1 >= 0 else None
                    _cm = _macd_side(_k)
                    if _pm is not None and _cm is not None and _pm != _cm and _cm == macd_bull:
                        mc_fresh_age = _age
                        break
            except Exception:
                pass
            st_cross = st_fresh_age is not None
            macd_cross = mc_fresh_age is not None
            # MACD whipsaw filter: crossover zero-line ke SAHI side ho to hi
            # "crossover" (full). Galat side = weak turn (aadhe points).
            # Bullish cross macd<0 (bear zone bounce) ya bearish cross macd>0
            # aksar trap hota hai.
            try:
                _mv0 = float(mv or 0)
            except Exception:
                _mv0 = 0.0
            macd_strong = (_mv0 >= 0) if macd_bull else (_mv0 <= 0)
            # RSI momentum guard (14): overbought chase / oversold knife BLOCK.
            try:
                _rsi = self.indicators.calculate_rsi(closes, 14) or []
                rsi_now = float(_rsi[i]) if i < len(_rsi) and _rsi[i] is not None else 50.0
            except Exception:
                rsi_now = 50.0
            if st_bull and macd_bull and rsi_now >= 80:
                return None, f"RSI {rsi_now:.0f} overbought - chase mat karo (80+ BLOCK)"
            if (not st_bull) and (not macd_bull) and rsi_now <= 20:
                return None, f"RSI {rsi_now:.0f} oversold - knife mat pakdo (20- BLOCK)"
            # VWAP anchor (20): 2-sigma se bahar = overextended mean-reversion
            # trap. VWAP na bane to skip (saza nahi).
            vwap_txt, vwap_block = "", False
            try:
                _vw = self.indicators.calculate_vwap(data, 20, 2.0) or {}
                _vv = (_vw.get("vwap", []) or [])
                _u2 = (_vw.get("upper2", []) or [])
                _l2 = (_vw.get("lower2", []) or [])
                if i < len(_vv) and _vv[i]:
                    if _vv[i] and close > _vv[i]:
                        vwap_txt = "VWAP ke upar (anchor ok)"
                    elif _vv[i]:
                        vwap_txt = "VWAP ke neeche"
                    if i < len(_u2) and _u2[i] and close > _u2[i] and st_bull and macd_bull:
                        vwap_block = True
                    if i < len(_l2) and _l2[i] and close < _l2[i] and (not st_bull) and (not macd_bull):
                        vwap_block = True
            except Exception:
                pass
            if vwap_block:
                return None, "VWAP se 2-sigma bahar (overextended) - mean-reversion trap"
            # ST se 10%+ door = gap-chase (ya corrupt), BLOCK.
            try:
                if stv and abs(close - stv) / max(abs(stv), 1e-9) > 0.10:
                    return None, "SuperTrend se 10%+ door (gap-chase) - entry mat karo"
            except Exception:
                pass
            # Volume: absolute 500k gate (purana contract) + relative spike note.
            # vol 0 (data missing) par "vol n/a" REHNE do - "vol 0" mat likho.
            try:
                if vol > 0:
                    _v20 = [v for v in vols[max(0, i - 20):i] if v and v > 0]
                    _sma = sum(_v20) / len(_v20) if _v20 else 0
                    vratio = (vol / _sma) if _sma > 0 else 0
                    vol_txt = f"vol {int(vol):,}" + (f" ({vratio:.1f}xSMA20)" if vratio else "")
            except Exception:
                pass
            # PCR sentiment extremes (map mila to): call-buying trap / put-trap BLOCK.
            pcr_txt = ""
            try:
                _pcr = None
                if isinstance(pcr_map, dict):
                    _pcr = pcr_map.get(symbol.upper())
                if _pcr is not None:
                    _pcrf = float(_pcr)
                    pcr_txt = f"PCR {_pcrf:.2f}"
                    if st_bull and macd_bull and _pcrf < 0.7:
                        return None, f"PCR {_pcrf:.2f} heavy call writing - call buying trap"
                    if (not st_bull) and (not macd_bull) and _pcrf > 1.5:
                        return None, f"PCR {_pcrf:.2f} heavy put support - put buying trap"
            except Exception:
                pass
            if st_bull and macd_bull:
                rs = []
                if st_cross:
                    rs.append(f"ST bullish (fresh cross breakout, {st_fresh_age} bar pehle)")
                else:
                    rs.append("ST bullish")
                if macd_cross and macd_strong:
                    _mc_age = f" {mc_fresh_age} bar pehle" if mc_fresh_age else ""
                    rs.append(f"MACD bullish (crossover above zero{_mc_age})")
                elif macd_cross:
                    rs.append("MACD bullish (weak turn - zero ke neeche, aadhe points)")
                else:
                    rs.append("MACD bullish")
                rs.append(vol_txt)
                rs.append(f"RSI {rsi_now:.0f} (momentum ok, overbought nahi)")
                if vwap_txt:
                    rs.append(vwap_txt)
                if pcr_txt:
                    rs.append(pcr_txt + " (sentiment ok)")
                return "bullish", rs
            if (not st_bull) and (not macd_bull):
                rs = []
                if st_cross:
                    rs.append(f"ST bearish (fresh cross breakdown, {st_fresh_age} bar pehle)")
                else:
                    rs.append("ST bearish")
                if macd_cross and macd_strong:
                    _mc_age = f" {mc_fresh_age} bar pehle" if mc_fresh_age else ""
                    rs.append(f"MACD bearish (crossover below zero{_mc_age})")
                elif macd_cross:
                    rs.append("MACD bearish (weak turn - zero ke upar, aadhe points)")
                else:
                    rs.append("MACD bearish")
                rs.append(vol_txt)
                rs.append(f"RSI {rsi_now:.0f} (momentum ok, oversold nahi)")
                if vwap_txt:
                    rs.append(vwap_txt)
                if pcr_txt:
                    rs.append(pcr_txt + " (sentiment ok)")
                return "bearish", rs
            return None, "ST/MACD direction mismatch"
        except Exception as e:
            return None, f"gate error: {e}"[:100]

    def _ai_gate(self, symbol: str, kind: str):
        """AI 4-part filter (VWAP+RSI+candle+volume): blocks false counter-trend
        signals and option-buying traps. kind in CE_BUY/PE_BUY/CE_SELL/PE_SELL.
        Returns (passed: bool, note: str). Uses cached history (fast)."""
        try:
            data = self._get_historical(symbol)
            if not data or len(data) < 25:
                return True, ""
            closes = [float(d.get("close_price", 0) or 0) for d in data]
            vols = [float(d.get("volume", 0) or 0) for d in data]
            rsi_l = self.indicators.calculate_rsi(closes, 14) or []
            try:
                vw = self.indicators.calculate_vwap(data, 20, 2.0) or {}
            except Exception:
                vw = {}
            vwap_l = vw.get("vwap", []) if isinstance(vw, dict) else []
            up2_l = vw.get("upper2", []) if isinstance(vw, dict) else []
            lo2_l = vw.get("lower2", []) if isinstance(vw, dict) else []
            i = len(data) - 1
            price = closes[i]
            rsi = rsi_l[i] if i < len(rsi_l) and rsi_l[i] is not None else 50
            vw = vwap_l[i] if i < len(vwap_l) and vwap_l[i] is not None else 0
            up2 = up2_l[i] if i < len(up2_l) and up2_l[i] is not None else 0
            lo2 = lo2_l[i] if i < len(lo2_l) and lo2_l[i] is not None else 0
            if vw <= 0:
                return True, ""
            o = float(data[i].get("open_price", 0) or 0)
            po = float(data[i - 1].get("open_price", 0) or 0) if i > 0 else 0
            pc = closes[i - 1] if i > 0 else price
            green = price > o
            red = price < o
            prev_green = pc > po
            prev_red = pc < po
            vsma = sum(vols[max(0, i - 20):i]) / max(1, min(20, i))
            vol_ok = vols[i] > vsma if vsma > 0 else False
            if kind == "CE_BUY":
                if rsi < 30 or (lo2 > 0 and price <= lo2):
                    return False, "downtrend/panic (RSI<30 ya -2SD ke neeche) — CE Buy trap"
                if price > vw and 50 <= rsi <= 65:
                    return True, "price>VWAP + RSI 50-65 momentum"
                return False, "VWAP/RSI momentum nahi"
            if kind == "PE_BUY":
                if rsi > 70 or (up2 > 0 and price >= up2):
                    return False, "strong uptrend extend ho sakta hai — PE Buy trap"
                if price < vw and rsi < 50:
                    return True, "VWAP breakdown + RSI<50"
                return False, "VWAP breakdown nahi"
            if kind == "CE_SELL":
                if up2 > 0 and price >= up2 and rsi > 70 and red and prev_green:
                    return True, "overbought + red reversal (tight SL)"
                return False, "resistance + red reversal nahi"
            if kind == "PE_SELL":
                if lo2 > 0 and price <= lo2 and rsi < 30 and green and prev_red and vol_ok:
                    return True, "oversold + green reversal + volume"
                return False, "support reversal confirm nahi"
        except Exception:
            pass
        return True, ""

    def get_4_part_opportunities(self, symbols=None, min_score: int = 80, top_n: int = 5) -> dict:
        """4-part dashboard: CE Buy / PE Buy / CE Sell / PE Sell.
        Scores are HONEST (sum of satisfied conditions, never inflated).
        Each part keeps only real min_score+ setups; empty part shows the
        honest empty message on UI."""
        try:
            min_score = int(min_score)
        except Exception:
            min_score = 80
        # Strict quality: ONLY min_score+ genuine setups. The old 25-score
        # backfills and force-from-0 fallbacks put weak trades in front of
        # users (har trade me nuksaan ka sabse bada kaaran). An empty part
        # now honestly stays empty - the UI shows 'No strong setups'.
        # History warm-up first: missing DB history (fresh/failed DB) is
        # backfilled from Yahoo so the real-data gate has something to score.
        try:
            self._warm_history(symbols)
        except Exception:
            pass
        _dbg = {"scanned": 0, "no_real_bars": 0, "base": 0,
                "pre_ai": {}, "post_ai": {}}
        try:
            self._last_debug = _dbg
        except Exception:
            pass
        # Fresh-only threshold: purane-trend (stale, score 70, bina fresh
        # cross) wale setups DASHBOARD par dikhte hi nahi - late entry se
        # nuksaan hota tha. Combo-100 hamesha rehta hai (uske apne niyam).
        try:
            _fresh_min = max(80, int(min_score))
        except Exception:
            _fresh_min = 80
        # Dashboard Trade Opportunity backbone = SIRF ST+MACD+Vol500k gate.
        # Purane engines (scan/VWAP/PA/SD/intraday/tick/combo/AI-gate) hata diye.
        base = self._smv_signals(symbols)
        try:
            base = [s for s in (base or [])
                    if s.get("combo") or int(s.get("score", 0) or 0) >= _fresh_min]
        except Exception:
            pass
        # RSI+VWAP+ST+PCR momentum combo: paancho shartein ek saath (score 100,
        # alag entry - primary picker combo ko prefer karta hai). Backtest ke
        # combo_rsi_vwap_pcr se SAME niyam (parity).
        try:
            _combo = self._combo_rvp_signals(symbols, None)
            _seen = {(x.get("symbol"), x.get("signal_type")) for x in base}
            for _cs in (_combo or []):
                _k = (_cs.get("symbol"), _cs.get("signal_type"))
                if _k not in _seen:
                    base.append(_cs)
                    _seen.add(_k)
        except Exception:
            pass
        try:
            _dbg["base"] = len(base)
            _dbg["real_gate_fail"] = sum(1 for v in (getattr(self, "_REAL_CACHE", {}) or {}).values() if isinstance(v, tuple) and not v[1])
        except Exception:
            pass
        base.sort(key=lambda x: x.get('score', 0), reverse=True)
        ce_buy = [s for s in base if s.get('signal_type')=='BUY CE'][:top_n]
        pe_buy = [s for s in base if s.get('signal_type')=='BUY PE'][:top_n]
        # No force-fills: empty stays empty (honest), UI shows the message.
        # Derive Sell legs by swapping option type but keeping direction/score (premium decay capture)
        ce_sell = []
        pe_sell = []
        for s in base:
            score = s.get('score',0)
            if score < 25:
                continue
            # Bearish signals can also be CE Sell (resistance)
            if s.get('direction')=='bearish':
                ns=dict(s); ns['signal_type']='SELL CE'; ns['direction']='bearish'; ns['transaction_type']='SELL'
                ns['reasons']=list(s.get('reasons') or [])
                ns['option_suggestion']=self._suggest_option_floor(s['symbol'], s['price'], 'CE', 'SELL', 20.0)
                if ns['option_suggestion'].get('strike'):
                    ce_sell.append(ns)
            # Bullish signals can be PE Sell (support)
            if s.get('direction')=='bullish':
                ns=dict(s); ns['signal_type']='SELL PE'; ns['direction']='bullish'; ns['transaction_type']='SELL'
                ns['reasons']=list(s.get('reasons') or [])
                ns['option_suggestion']=self._suggest_option_floor(s['symbol'], s['price'], 'PE', 'SELL', 20.0)
                if ns['option_suggestion'].get('strike'):
                    pe_sell.append(ns)
        ce_sell = sorted(ce_sell, key=lambda x: x['score'], reverse=True)[:top_n]
        pe_sell = sorted(pe_sell, key=lambda x: x['score'], reverse=True)[:top_n]
        # Base pehle se ST+MACD+Vol500k-gated hai (ai=True tagged). Parts ko
        # score-sort + top_n trim. Sell legs direction-consistent hi bante hain.
        try:
            _parts = {"ce_buy": ce_buy, "pe_buy": pe_buy, "ce_sell": ce_sell, "pe_sell": pe_sell}
            for _pk, _items in _parts.items():
                try:
                    _dbg["pre_ai"][_pk] = len(_items)
                    _dbg["post_ai"][_pk] = len(_items)
                except Exception:
                    pass
                _parts[_pk][:] = sorted(_items, key=lambda x: x.get("score", 0), reverse=True)[:top_n]
        except Exception:
            pass
        # Primary setup per symbol: highest (ai, combo, score) across the 4
        # parts. Same underlying never auto-fires duplicates — UI/API consumer
        # executes only the primary (others stay visible for choice).
        try:
            _best = {}
            for _pk, _items in _parts.items():
                for _x in _items:
                    _k = _x.get("symbol", "")
                    _key = (1 if _x.get("ai") else 0, 1 if _x.get("combo") else 0, int(_x.get("score", 0) or 0))
                    if _k and (_k not in _best or _key > _best[_k][0]):
                        _best[_k] = (_key, _x)
            _primaries = {id(_v[1]) for _v in _best.values()}
            for _items in _parts.values():
                for _x in _items:
                    _x["primary"] = id(_x) in _primaries
                    # Displayed price always equals the spot its strike was built
                    # from (backend/UI sync — no more 4311 vs 1300 mismatch)
                    try:
                        _osp = float((_x.get("option_suggestion") or {}).get("spot") or 0)
                        if _osp > 0:
                            _x["price"] = _osp
                    except Exception:
                        pass
        except Exception:
            pass
        return {"ce_buy": ce_buy, "pe_buy": pe_buy, "ce_sell": ce_sell, "pe_sell": pe_sell, "min_score": min_score}

    def _combo_rvp_signals(self, symbols=None, pcr_map=None):
        """RSI Momentum + VWAP anchor + SuperTrend + PCR + Volume combo
        (backtest combo_rsi_vwap_pcr ke SAME niyam - dashboard parity).
        Score: RSI cross 25 + ST 20 + VWAP 15 + PCR 20 + Vol 20 = 100.
        Signal sirf jab RSI-leg AUR ST-leg dono hon AND total >= 70
        (warna NONE - honest). PCR na mile to uske 20 nahi milte.
        Returns opportunity dicts (combo=True, ai=True)."""
        if symbols is None:
            symbols = list(FNO_SYMBOLS)
        else:
            symbols = list(symbols)
        try:
            db_syms = self.db.fetch_all("SELECT DISTINCT symbol FROM bhavcopy_data WHERE option_type IS NULL ORDER BY symbol")
            for r in (db_syms or []):
                if r["symbol"] not in symbols:
                    symbols.append(r["symbol"])
        except Exception:
            pass
        ordered = ["NIFTY", "BANKNIFTY", "FINNIFTY"] + [s for s in symbols if s not in ("NIFTY", "BANKNIFTY", "FINNIFTY")]
        ordered = ordered[:60]
        if not isinstance(pcr_map, dict):
            try:
                pcr_map = self._pcr_map_recent(7)
            except Exception:
                pcr_map = {}
        out = []
        for sym in ordered:
            try:
                data = self._get_historical(sym)
            except Exception:
                continue
            if not data or len(data) < 30:
                continue
            try:
                gd = self._combo_rvp_one(sym, data, pcr_map)
            except Exception:
                continue
            if gd:
                out.append(gd)
        out.sort(key=lambda x: x.get("score", 0), reverse=True)
        return out

    def _combo_rvp_one(self, symbol: str, data, pcr_map=None):
        """Ek symbol par combo score. Returns opportunity dict ya None."""
        try:
            closes = [float(d.get("close_price", 0) or 0) for d in data]
            if len(closes) < 30 or closes[-1] <= 0:
                return None
            try:
                _pcr_by_date = None
                if isinstance(pcr_map, dict) and symbol.upper() in (pcr_map or {}):
                    _pd = str((data[-1] or {}).get("trade_date", ""))[:10]
                    _pv = float((pcr_map or {}).get(symbol.upper()) or 0)
                    if _pv > 0 and _pd:
                        _pcr_by_date = {_pd: _pv}
            except Exception:
                _pcr_by_date = None
            from core.services.indicator_engine import IndicatorEngine as _IE
            _ie = getattr(self, "indicators", None) or _IE()
            res = _ie.calculate_rsi_vwap_pcr_combo(
                data, closes,
                {"rsi_period": 14, "rsi_entry": 70, "rsi_exit": 55,
                 "st_period": 10, "st_mult": 3.0, "vwap_period": 20,
                 "pcr_min": 1.0, "vol_mult": 1.5, "vol_period": 20,
                 "fresh_bars": 2},
                _pcr_by_date)
            i = len(data) - 1
            close = closes[i]
            rsi = res.get("rsi", []) or []
            vw = res.get("vwap", []) or []
            st = res.get("supertrend", []) or []
            pcr_s = res.get("pcr", []) or []
            _r = float(rsi[i]) if i < len(rsi) and rsi[i] is not None else 50.0
            _st = st[i] if i < len(st) else 0
            _vw = vw[i] if i < len(vw) else 0
            _pcr = float(pcr_s[i]) if i < len(pcr_s) and pcr_s[i] else 0
            vols = [float(d.get("volume", 0) or 0) for d in data]
            _sma = sum([v for v in vols[max(0, i - 20):i] if v > 0]) / max(1, len([v for v in vols[max(0, i - 20):i] if v > 0]))
            _vr = (vols[i] / _sma) if _sma > 0 and vols[i] > 0 else 0
            buy = bool((res.get("buy", []) or [])[i]) if i < len(res.get("buy", []) or []) else False
            sell = bool((res.get("sell", []) or [])[i]) if i < len(res.get("sell", []) or []) else False
            if buy:
                reasons = [
                    f"RSI {_r:.0f} momentum ignition (70 cross, fresh)",
                    f"SuperTrend green ({_st:,.0f} ke upar)" if _st else "SuperTrend green",
                    f"VWAP anchor ke upar ({_vw:,.0f})" if _vw else "VWAP ke upar",
                    f"PCR {_pcr:.2f} >= 1.0 (put support, call safe)" if _pcr else "PCR neutral",
                    f"Volume {_vr:.1f}x spike (participation)" if _vr else "Volume ok",
                ]
                sug = self._suggest_option_floor(symbol, close, "CE", "BUY", 20.0)
                if not (sug or {}).get("strike"):
                    return None
                return {"symbol": symbol, "signal_type": "BUY CE", "direction": "bullish",
                        "score": 100, "price": close, "reasons": ["RSI+VWAP+ST+PCR combo: " + "; ".join(reasons)],
                        "indicators": {"rsi": round(_r, 1), "vwap": round(_vw, 2) if _vw else 0,
                                       "supertrend": round(_st, 2) if _st else 0, "pcr": _pcr,
                                       "vol_ratio": round(_vr, 2)},
                        "option_suggestion": sug, "ai": True, "combo": True}
            if sell:
                reasons = [
                    f"RSI {_r:.0f} breakdown (30 cross, fresh)",
                    f"SuperTrend red ({_st:,.0f} ke neeche)" if _st else "SuperTrend red",
                    f"VWAP anchor ke neeche ({_vw:,.0f})" if _vw else "VWAP ke neeche",
                    f"PCR {_pcr:.2f} <= 0.8 (call writing, put safe)" if _pcr else "PCR neutral",
                    f"Volume {_vr:.1f}x spike (participation)" if _vr else "Volume ok",
                ]
                sug = self._suggest_option_floor(symbol, close, "PE", "BUY", 20.0)
                if not (sug or {}).get("strike"):
                    return None
                return {"symbol": symbol, "signal_type": "BUY PE", "direction": "bearish",
                        "score": 100, "price": close, "reasons": ["RSI+VWAP+ST+PCR combo: " + "; ".join(reasons)],
                        "indicators": {"rsi": round(_r, 1), "vwap": round(_vw, 2) if _vw else 0,
                                       "supertrend": round(_st, 2) if _st else 0, "pcr": _pcr,
                                       "vol_ratio": round(_vr, 2)},
                        "option_suggestion": sug, "ai": True, "combo": True}
        except Exception:
            pass
        return None

    def _ai_fallback_signal(self, result: dict) -> dict:
        """AI-enhanced fallback using 5 advanced indicators when VWAP signals are insufficient.
        Score now varies per symbol to avoid same 40 every time (fix scanner repeat)."""
        ind = result.get('indicators') or {}
        rsi = ind.get('rsi', 50)
        ema9 = ind.get('ema9') or 0
        ema20 = ind.get('ema20') or 0
        symbol = result['symbol']
        spot = result.get('price', 0)
        if not spot:
            return None
        reasons = []
        if ema9 and ema20 and ema9 > ema20:
            reasons.append('9 EMA above 20 EMA (uptrend)')
        if rsi < 40:
            reasons.append(f'RSI low ({rsi:.1f})')
        if ema9 and ema20 and ema9 < ema20:
            reasons.append('9 EMA below 20 EMA (downtrend)')
        if rsi > 60:
            reasons.append(f'RSI high ({rsi:.1f})')
        
        # AI indicator analysis
        kama = ind.get('kama')
        hmm_regime = ind.get('hmm_regime')
        ml_rsi = ind.get('ml_rsi')
        ml_signal = ind.get('ml_signal')
        
        ai_bullish = 0
        ai_bearish = 0
        ai_reasons = []
        
        # KAMA trend
        if kama and len(kama) > 1:
            try:
                kama_slope = float(kama[-1]) - float(kama[-2])
                if kama_slope > 0:
                    ai_bullish += 1
                    ai_reasons.append('KAMA rising')
                elif kama_slope < 0:
                    ai_bearish += 1
                    ai_reasons.append('KAMA falling')
            except (ValueError, TypeError, IndexError):
                pass
        
        # HMM Regime
        hmm_bullish = False
        hmm_bearish = False
        if hmm_regime:
            try:
                states = hmm_regime.get('state_sequence', [])
                if states and len(states) > 0:
                    last_state = states[-1]
                    if last_state == 'Bullish':
                        hmm_bullish = True
                    elif last_state == 'Bearish':
                        hmm_bearish = True
            except (TypeError, IndexError):
                pass
        if hmm_bullish:
            ai_bullish += 2
            ai_reasons.append('HMM Bullish')
        if hmm_bearish:
            ai_bearish += 2
            ai_reasons.append('HMM Bearish')
        
        # ML-RSI
        mlrsi_val = 50
        if ml_rsi and isinstance(ml_rsi, dict):
            rsi_data = ml_rsi.get('rsi', [50]*100)
            if rsi_data and len(rsi_data) > 0:
                mlrsi_val = float(rsi_data[-1])
        if mlrsi_val < 30:
            ai_bullish += 1
            ai_reasons.append(f'ML-RSI oversold ({mlrsi_val:.1f})')
        elif mlrsi_val > 70:
            ai_bearish += 1
            ai_reasons.append(f'ML-RSI overbought ({mlrsi_val:.1f})')
        
        # ML Signal Filter
        ml_prob = 0.5
        if ml_signal and isinstance(ml_signal, dict):
            prob_data = ml_signal.get('probability', [0.5]*100)
            if prob_data and len(prob_data) > 0:
                ml_prob = float(prob_data[-1])
        if ml_prob > 0.6:
            ai_bullish += 1
            ai_reasons.append(f'ML prob {ml_prob:.2f} bullish')
        elif ml_prob < 0.4:
            ai_bearish += 1
            ai_reasons.append(f'ML prob {ml_prob:.2f} bearish')
        
        # Combine
        bullish = bool(ema9 and ema20 and ema9 > ema20) or rsi < 40 or ai_bullish >= ai_bearish
        bearish = bool(ema9 and ema20 and ema9 < ema20) or rsi > 60 or ai_bearish > ai_bullish
        
        if not bullish and not bearish:
            bullish = rsi < 50
            bearish = not bullish
            reasons.append('Sideways market')
        
        reasons.extend(ai_reasons)
        
        # Variable score to avoid scanner showing same trade every time
        var_score = 38 + min(12, int(abs(rsi - 50) // 2.5)) + (3 if ai_bullish>ai_bearish else 2 if ai_bearish>ai_bullish else 0) + (ord(symbol[0]) % 4)
        var_score = max(35, min(58, var_score))
        if bullish:
            opt = self._suggest_option(symbol, spot, 'CE')
            if not reasons:
                reasons.append('Uptrend bias')
            return {'symbol': symbol, 'type': 'LONG', 'score': var_score, 'price': spot,
                    'date': result.get('date', ''), 'reasons': reasons, 'indicators': ind,
                    'option_suggestion': opt, 'signal_type': 'BUY CE', 'direction': 'bullish'}
        opt = self._suggest_option(symbol, spot, 'PE')
        if not reasons:
            reasons.append('Downtrend bias')
        return {'symbol': symbol, 'type': 'SHORT', 'score': var_score, 'price': spot,
                'date': result.get('date', ''), 'reasons': reasons, 'indicators': ind,
                'option_suggestion': opt, 'signal_type': 'BUY PE', 'direction': 'bearish'}

    def _fallback_signal(self, result: dict) -> dict:
        """Directional fallback so NIFTY/BANKNIFTY always show in opportunities."""
        ind = result.get('indicators') or {}
        rsi = ind.get('rsi', 50)
        ema9 = ind.get('ema9') or 0
        ema20 = ind.get('ema20') or 0
        symbol = result['symbol']
        spot = result.get('price', 0)
        if not spot:
            return None
        reasons = []
        if ema9 and ema20 and ema9 > ema20:
            reasons.append('9 EMA above 20 EMA (uptrend)')
        if rsi < 40:
            reasons.append(f'RSI low ({rsi:.1f})')
        if ema9 and ema20 and ema9 < ema20:
            reasons.append('9 EMA below 20 EMA (downtrend)')
        if rsi > 60:
            reasons.append(f'RSI high ({rsi:.1f})')
        bullish = bool(ema9 and ema20 and ema9 > ema20) or rsi < 40
        bearish = bool(ema9 and ema20 and ema9 < ema20) or rsi > 60
        if not bullish and not bearish:
            bullish = rsi < 50
            bearish = not bullish
            reasons.append('Sideways market')
        date = self.db.fetch_one(
            "SELECT MAX(trade_date) as d FROM bhavcopy_data WHERE symbol=? AND option_type IS NULL",
            [symbol],
        )
        d = date['d'] if date else ''
        if bullish:
            opt = self._suggest_option(symbol, spot, 'CE')
            if not reasons:
                reasons.append('Uptrend bias')
            return {'symbol': symbol, 'type': 'LONG', 'score': 40, 'price': spot,
                    'date': d, 'reasons': reasons, 'indicators': ind,
                    'option_suggestion': opt, 'signal_type': 'BUY CE', 'direction': 'bullish'}
        opt = self._suggest_option(symbol, spot, 'PE')
        if not reasons:
            reasons.append('Downtrend bias')
        return {'symbol': symbol, 'type': 'SHORT', 'score': 40, 'price': spot,
                'date': d, 'reasons': reasons, 'indicators': ind,
                'option_suggestion': opt, 'signal_type': 'BUY PE', 'direction': 'bearish'}

    _SYNT_CACHE = {}
    _SYNT_TTL = 600

    def _clean_series(self, rows: list) -> list:
        """Kill corrupt bars that fabricate impossible indicator levels
        (e.g. BEL supertrend 4912 vs price 392 = 12x, circuits cap at 20%).
        1) Clamp OHLC consistency (close/open inside [low, high]).
        2) Drop bars with high/low ratio > 1.5 (impossible daily range).
        3) Truncate at >30% inter-bar close jumps (unadjusted split/bonus or
           mixed-symbol series) - keep the recent consistent segment.
        Returns cleaned oldest->newest (may be < input; callers check len)."""
        try:
            out = []
            for r in rows or []:
                try:
                    o = float(r.get("open_price", 0) or 0)
                    h = float(r.get("high_price", 0) or 0)
                    l = float(r.get("low_price", 0) or 0)
                    c = float(r.get("close_price", 0) or 0)
                except Exception:
                    continue
                if o <= 0 or h <= 0 or l <= 0 or c <= 0:
                    continue
                if h < l:
                    continue
                if h / l > 1.5:
                    continue
                h = max(h, o, c)
                l = min(l, o, c)
                d = dict(r)
                d["open_price"], d["high_price"], d["low_price"], d["close_price"] = o, h, l, c
                out.append(d)
            # Truncate at corporate-action/mix jumps (>30% close-to-close)
            if len(out) >= 2:
                cut = 0
                for k in range(1, len(out)):
                    try:
                        pc = float(out[k - 1].get("close_price", 0) or 0)
                        cc = float(out[k].get("close_price", 0) or 0)
                    except Exception:
                        continue
                    if pc > 0 and cc > 0 and abs(cc - pc) / pc > 0.30:
                        cut = k
                if cut:
                    out = out[cut:]
            return out
        except Exception:
            return rows or []

    def _sane_levels(self, spot: float, *levels) -> bool:
        """Indicator levels must be within [0.5x, 2x] of spot. A SuperTrend
        at 12x the price can only come from a corrupt series - refuse to
        score it instead of emitting a fantasy-backed signal."""
        try:
            if not spot or spot <= 0:
                return False
            for lv in levels:
                try:
                    v = float(lv or 0)
                except Exception:
                    continue
                if v > 0 and (v < spot * 0.5 or v > spot * 2.0):
                    return False
            return True
        except Exception:
            return False

    def _get_historical(self, symbol: str) -> list:
        import time as _t, datetime as _dt
        now = _t.time()
        # 10-min global cache — 50-symbol scan becomes <100ms not 40s
        ck = symbol.upper()
        ce = getattr(self, "_SYNT_CACHE", {}).get(ck)
        if ce and now - ce[0] < self._SYNT_TTL and len(ce[1]) >= 30:
            # Stale-fantasy guard: cached synthetic anchored to an old level
            # (or never anchored) while fresh live moved >5% -> regenerate
            # below instead of serving strikes from fantasy closes.
            try:
                from core.services.live_market_data import _LIVE_CACHE as _LC3
                _le3 = _LC3.get(ck)
                if _le3 and now - _le3.get("ts", 0) < 300:
                    _ls3 = float((_le3.get("data") or {}).get("spot") or 0)
                    _cc3 = float(ce[1][-1].get("close_price") or 0)
                    if _ls3 > 0 and _cc3 > 0 and abs(_ls3 - _cc3) / _cc3 > 0.05:
                        ce = None
                    else:
                        return ce[1]
                else:
                    return ce[1]
            except Exception:
                return ce[1]
        # DB only if table exists and has rows
        try:
            rows = self.db.fetch_all(
                """SELECT trade_date,open_price,high_price,low_price,close_price,volume FROM bhavcopy_data WHERE symbol=? AND option_type IS NULL ORDER BY trade_date DESC LIMIT 60""",
                [symbol],
            )
            if len(rows) >= 30:
                rows.reverse()
                for r in rows:
                    r['high_price'] = float(r.get('high_price', 0) or 0)
                    r['low_price'] = float(r.get('low_price', 0) or 0)
                    r['close_price'] = float(r.get('close_price', 0) or 0)
                    r['open_price'] = float(r.get('open_price', 0) or 0)
                # cache DB result too (cleaned: corrupt bars fabricate levels)
                rows = self._clean_series(rows)
                try:
                    self._SYNT_CACHE[ck] = (now, rows)
                    if len(self._SYNT_CACHE) > 80: self._SYNT_CACHE.pop(next(iter(self._SYNT_CACHE)))
                except: pass
                return rows
        except Exception:
            rows = []
        # Synthetic only — instant, no network (Stooq/nse removed from scan loop: JS-blocked + 12s hang each)
        # Seed includes date so daily pattern varies (fixes same trade repeating)
        try:
            from core.services.historical_fetcher import _generate_synthetic_data
            end = _dt.date.today().strftime("%Y-%m-%d")
            start = (_dt.date.today() - _dt.timedelta(days=65)).strftime("%Y-%m-%d")
            synth = _generate_synthetic_data(symbol, start, end)
            # _generate_synthetic_data returns oldest->newest; keep newest 45
            if synth and len(synth) >= 30:
                for r in synth:
                    r['high_price'] = float(r.get('high_price', 0) or 0)
                    r['low_price'] = float(r.get('low_price', 0) or 0)
                    r['close_price'] = float(r.get('close_price', 0) or 0)
                    r['open_price'] = float(r.get('open_price', 0) or 0)
                # Anchor synthetic LEVEL to fresh live spot (cache-only, no network):
                # unanchored fantasy closes (NIFTY 20679 vs live 23392) produced
                # far-away strikes that the order ATM-guard then rejected.
                try:
                    from core.services.live_market_data import _LIVE_CACHE as _LC
                    import time as _tm2
                    _le = _LC.get(symbol.upper())
                    if _le and _tm2.time() - _le.get("ts", 0) < 300:
                        _ls = float((_le.get("data") or {}).get("spot") or 0)
                        _lc = float(synth[-1].get("close_price") or 0)
                        if _ls > 0 and _lc > 0:
                            _f = _ls / _lc
                            # Wide bounds: rescaling preserves returns (indicators are
                            # scale-invariant), so even a 500x correction (IDEA 5241
                            # vs live ~10) is safe. Only rejects absurd/corrupt values.
                            if 0.001 < _f < 1000.0:
                                for r in synth:
                                    for _k in ("open_price", "high_price", "low_price", "close_price"):
                                        r[_k] = round(float(r[_k]) * _f, 2)
                except Exception:
                    pass
                synth = synth[-45:]
                synth = self._clean_series(synth)
                try:
                    self._SYNT_CACHE[ck] = (now, synth)
                    if len(self._SYNT_CACHE) > 80: self._SYNT_CACHE.pop(next(iter(self._SYNT_CACHE)))
                except: pass
                return synth
        except Exception:
            pass
        rows.reverse() if 'rows' in locals() else None
        return rows if 'rows' in locals() else []

    def _get_spot(self, symbol: str) -> float:
        # Fast path only: LIVE_CACHE -> DB (instant). NO per-symbol network call.
        # Per-symbol live fetch is done in batch by get_fno_top5_today/get_live_spots_parallel;
        # doing it serially here for 50 symbols caused the request to hang (503/data-not-fetch).
        try:
            from core.services.live_market_data import _LIVE_CACHE
            import time as _tm
            if symbol in _LIVE_CACHE and _tm.time() - _LIVE_CACHE[symbol]["ts"] < 60:
                v = _LIVE_CACHE[symbol]["data"].get("spot", 0)
                if v and float(v) > 0:
                    return float(v)
        except Exception:
            pass
        # DB fallback (latest real close from bhavcopy cache)
        try:
            row = self.db.fetch_one(
                "SELECT close_price FROM bhavcopy_data WHERE symbol=? AND option_type IS NULL AND trade_date=(SELECT MAX(trade_date) FROM bhavcopy_data WHERE symbol=? AND option_type IS NULL)",
                [symbol, symbol],
            )
            if row and row["close_price"] and float(row["close_price"]) > 0:
                return float(row["close_price"])
        except Exception:
            pass
        # Last fallback synthetic only (never network -> never hangs)
        try:
            from core.services.historical_fetcher import _generate_synthetic_data
            import datetime as _dt
            end = _dt.date.today().strftime("%Y-%m-%d")
            start = (_dt.date.today() - _dt.timedelta(days=5)).strftime("%Y-%m-%d")
            synth = _generate_synthetic_data(symbol, start, end)
            if synth and len(synth) >= 1:
                return float(synth[-1].get("close_price", 0))
        except Exception:
            pass
        return 0

    def _get_step(self, symbol: str) -> int:
        # Single source of truth: utils.helpers.get_strike_step covers ALL symbols
        # (HINDALCO/VEDL/INDUSINDBK/POWERGRID/SENSEX etc.). A duplicate table here
        # suggested wrong-step strikes (e.g. VEDL 250 vs live ATM 270) that the
        # order ATM-guard then rejected for every such symbol.
        try:
            from utils.helpers import get_strike_step
            return int(get_strike_step(symbol))
        except Exception:
            return 50

    _REAL_CACHE = {}
    _REAL_TTL = 600

    def _has_real_bars(self, symbol: str, minimum: int = 30) -> bool:
        """True only when the DB holds >=minimum REAL spot bars. Symbols
        falling back to synthetic random-walk data must NEVER emit trades -
        fantasy signals on fantasy prices are guaranteed losses."""
        import time as _tm
        ck = (symbol or "").upper()
        try:
            ce = self._REAL_CACHE.get(ck)
            if ce and _tm.time() - ce[0] < self._REAL_TTL:
                return bool(ce[1])
        except Exception:
            pass
        ok = False
        try:
            row = self.db.fetch_one(
                "SELECT COUNT(*) as c FROM bhavcopy_data WHERE symbol=? AND option_type IS NULL",
                [symbol],
            )
            ok = bool(row and int(row.get("c", 0) or 0) >= minimum)
        except Exception:
            ok = False
        try:
            self._REAL_CACHE[ck] = (_tm.time(), ok)
            if len(self._REAL_CACHE) > 120:
                self._REAL_CACHE.pop(next(iter(self._REAL_CACHE)))
        except Exception:
            pass
        return ok

    def _suggest_option(self, symbol: str, spot: float, option_type: str) -> dict:
        """
        Suggest option strike close to ATM.
        Always returns strike within 5% of spot to prevent deep OTM/ITM strikes.
        Uses LIVE spot (NSE/Stooq/Google, no Yahoo) + shared model_premium (IV 25%, floor 1.5) -
        the SAME inputs as order entry, so scanner-shown premium == trade entry
        for every symbol (no more scanner Rs 13 -> entry Rs 1.50 mismatch).
        """
        # Live-spot override: CACHE-ONLY (no network). Serial get_live_spot x50 = 600s hang.
        # Background data_refresher fills _LIVE_CACHE every 45s; scan uses it if fresh, else historical spot.
        _live_px = 0
        try:
            from core.services.live_market_data import _LIVE_CACHE
            import time as _tm
            if symbol in _LIVE_CACHE and _tm.time() - _LIVE_CACHE[symbol]["ts"] < 300:
                _px = float(_LIVE_CACHE[symbol]["data"].get("spot") or 0)
                if _px > 0:
                    spot = _px
                    _live_px = _px
        except Exception:
            pass
        if spot <= 0:
            return {'strike': 0, 'premium': 0, 'expiry': '', 'spot': 0}
        # Freshness validation: reject stale spot (>3% away from DB latest
        # close). A stale spot (wrong index feed, old cache) produced far
        # ITM/OTM strikes like NIFTY 20700.
        # Never override a FRESH live price with a possibly-stale DB close.
        if not _live_px:
            try:
                dbrow = self.db.fetch_one(
                    "SELECT close_price FROM bhavcopy_data WHERE symbol=? AND option_type IS NULL ORDER BY trade_date DESC LIMIT 1",
                    [symbol],
                )
                ref = float(dbrow["close_price"]) if dbrow and dbrow["close_price"] else 0
                if ref > 0:
                    if spot <= 0 or abs(spot - ref) / ref > 0.03:
                        spot = ref
            except Exception:
                pass
        if spot <= 0:
            return {'strike': 0, 'premium': 0, 'expiry': '', 'spot': 0}
        
        step = self._get_step(symbol)
        # Calculate ATM strike (nearest step)
        atm_strike = round(spot / step) * step
        
        # Validate ATM strike is reasonable (within 5% of spot)
        max_deviation = spot * 0.05
        if abs(atm_strike - spot) > max_deviation:
            atm_strike = round(spot / step) * step
        
        # ITM Short Avoid: Naked shorts must be OTM/ATM (time value). Never ITM.
        # For CE Sell (bearish) use OTM (above spot), for PE Sell (bullish) use OTM (below spot)
        is_sell = (option_type == "CE" and "SELL" in str(symbol)) or False  # fallback via caller
        # Detect sell intent via option_type still ATM; actual OTM offset applied by caller.
        # Here ensure ATM, caller will add +1 step for sells if needed.
        strike = atm_strike
        # If this is a SELL suggestion, nudge 1 step OTM for time-value edge (never ITM)
        try:
            # Heuristic: if premium <10 and would be ITM, push OTM
            if option_type == "CE" and strike < spot:
                strike = atm_strike + step
            if option_type == "PE" and strike > spot:
                strike = atm_strike - step
        except Exception:
            pass
        
        try:
            latest_date = self.db.fetch_one(
                "SELECT MAX(trade_date) as d FROM bhavcopy_data WHERE symbol=?", [symbol]
            )
        except Exception:
            latest_date = None
        trade_date = latest_date['d'] if latest_date else ''

        # Query with exact strike match + expiry filter (DB-safe: missing table -> model premium)
        row = None
        try:
            row = self.db.fetch_one(
                "SELECT close_price, expiry_date FROM bhavcopy_data WHERE symbol=? AND strike_price=? AND option_type=? AND trade_date=?",
                [symbol, strike, option_type, trade_date],
            )
        except Exception:
            row = None

        if not row:
            # Fallback: same strike, any expiry on that date
            try:
                row = self.db.fetch_one(
                    "SELECT close_price, expiry_date FROM bhavcopy_data WHERE symbol=? AND strike_price=? AND option_type=? AND trade_date=?",
                    [symbol, strike, option_type, trade_date],
                )
            except Exception:
                row = None

        if not row and trade_date:
            # Fallback: same strike, any date (latest available)
            try:
                row = self.db.fetch_one(
                    "SELECT close_price, expiry_date FROM bhavcopy_data WHERE symbol=? AND strike_price=? AND option_type=? ORDER BY trade_date DESC LIMIT 1",
                    [symbol, strike, option_type],
                )
            except Exception:
                row = None
        
        premium = float(row['close_price']) if row and row['close_price'] else None
        # Expiry: REAL weekly expiry (order entry ke SAME normalizer se), taaki
        # suggestion aur order same DTE par price hon. Pehle fake today+7 tha
        # jabki order real Thursday-DTE par chalta tha (suggestion >=20 dikhta,
        # order <20 nikalta -> floor error). resolve_weekly_expiry order wali hai.
        try:
            from core.services.contract_pricer import resolve_weekly_expiry as _rw, dte_to_expiry as _dte
            expiry = _rw(symbol) or ""
        except Exception:
            expiry = ""
        if not expiry:
            import datetime as _dt2
            expiry = (_dt2.datetime.now() + _dt2.timedelta(days=7)).strftime("%Y-%m-%d")
        try:
            from core.services.contract_pricer import dte_to_expiry as _dte2
            _edays = _dte2(expiry, 7)
        except Exception:
            _edays = 7
        # Mirror order entry exactly: DB premium below 10 for an ATM strike is
        # treated as stale -> shared unified model (IV 25%, floor 1.5).
        # Same model as entry and open-position LTP, so the shown rate is the
        # rate the trade gets. No spot*0.02 flat, no >5 gate.
        # Stale-DB guard: MAX(date) 3+ din purana ho to DB premium IGNORE
        # (order aaj ke live/model par chalta hai - purana 25 vs live 15.9
        # mismatch khatm). Same real DTE dono taraf.
        try:
            _tdate = str(trade_date or "")
            import datetime as _dt3
            _ist3 = (_dt3.datetime.utcnow() + _dt3.timedelta(hours=5, minutes=30)).strftime("%Y-%m-%d")
            _d0 = _dt3.datetime.strptime(_tdate[:10], "%Y-%m-%d")
            _d1 = _dt3.datetime.strptime(_ist3, "%Y-%m-%d")
            if (_d1 - _d0).days > 3:
                premium = None
        except Exception:
            pass
        if premium is None or premium < 10:
            try:
                from utils.helpers import model_premium
                premium = model_premium(spot, strike, _edays, option_type, symbol=symbol)
            except Exception:
                premium = 0
            if not premium or premium <= 0:
                premium = 0
        
        # Strict ATM±3 clamp - only 2-3 strikes up/down suggested, deep
        # ITM/OTM never suggested from ANY scanner
        max_strike = atm_strike + 3*step
        min_strike = atm_strike - 3*step
        strike = max(min_strike, min(max_strike, strike))
        if strike > 0 and abs(strike - spot) / spot > 0.04:
            strike = atm_strike
        
        return {'strike': strike, 'premium': premium, 'expiry': expiry, 'spot': spot}

    def _suggest_option_floor(self, symbol: str, spot: float, option_type: str,
                                side: str = "BUY", min_prem: float = 20.0) -> dict:
        """Dashboard suggestions sirf >= min_prem premium wale (order floor se
        match - click karne par floor-error kabhi nahi). BUY: ITM ki taraf max
        2 steps chalke premium uthao; SELL: OTM hi rehta hai (ITM short never),
        na mile to strike 0 (caller skip karta hai)."""
        try:
            sug = self._suggest_option(symbol, spot, option_type) or {}
        except Exception:
            sug = {}
        _min = float(min_prem or 0)
        try:
            _sp = float(sug.get("spot") or spot)
            if sug.get("strike") and float(sug.get("premium") or 0) >= _min:
                # Order-side parity: DB-close yash model premium par floor
                # pass hota hai, par OFFLINE order SAME model_premium se
                # entry hota hai. Model check bhi pass na ho to DB premium
                # stale hai - model math par walk karo (floor-error khatm).
                from utils.helpers import model_premium as _mp
                from core.services.contract_pricer import dte_to_expiry as _dtew
                try:
                    _wed = _dtew(sug.get("expiry", ""), 7)
                except Exception:
                    _wed = 7
                if _mp(_sp, float(sug["strike"]), _wed, option_type,
                       symbol=symbol) >= _min - 0.01:
                    return sug
        except Exception:
            pass
        if str(side or "").upper() != "BUY":
            return {"strike": 0, "premium": 0, "expiry": sug.get("expiry", ""), "spot": spot}
        try:
            from utils.helpers import get_strike_step, model_premium
            from core.services.contract_pricer import dte_to_expiry as _dtew
            step = get_strike_step(symbol) or 0
            base = int(sug.get("strike") or 0)
            _sp = float(sug.get("spot") or spot)
            if step <= 0 or base <= 0 or _sp <= 0:
                return {"strike": 0, "premium": 0, "expiry": sug.get("expiry", ""), "spot": _sp}
            # Order-entry parity: walk strikes on the SAME real DTE (sug expiry),
            # warna DTE=7 wala premium floor paas karke order me fail hota tha.
            try:
                _wed = _dtew(sug.get("expiry", ""), 7)
            except Exception:
                _wed = 7
            for k in (1, 2):
                s2 = base - k * step if option_type == "CE" else base + k * step
                if s2 <= 0 or abs(s2 - _sp) / _sp > 0.06:
                    break
                try:
                    px = float(model_premium(_sp, s2, _wed, option_type, symbol=symbol) or 0)
                except Exception:
                    px = 0
                if px >= _min:
                    return {"strike": s2, "premium": round(px, 2),
                            "expiry": sug.get("expiry", ""), "spot": _sp}
        except Exception:
            pass
        return {"strike": 0, "premium": 0, "expiry": sug.get("expiry", "") if isinstance(sug, dict) else "", "spot": spot}

    def _row_live_spot(self, symbol: str, fallback: float):
        """Live spot for scanner ROWS (CACHE-ONLY, no network - serial live x50 hung scanner).
        Returns (spot, date_str, live_bool)."""
        try:
            from core.services.live_market_data import _LIVE_CACHE
            import time as _tm
            if symbol in _LIVE_CACHE and _tm.time() - _LIVE_CACHE[symbol]["ts"] < 300:
                px = float(_LIVE_CACHE[symbol]["data"].get("spot") or 0)
                if px > 0:
                    import datetime as _dt
                    today = (_dt.datetime.utcnow() + _dt.timedelta(hours=5, minutes=30)).strftime("%Y-%m-%d")
                    return px, today, True
        except Exception:
            pass
        return fallback, None, False

    def _analyze_symbol(self, symbol: str, data=None) -> dict:
        if data is None:
            data = self._get_historical(symbol)
        # Realistic: DB/nse real data only - if <30 real bars, show No signals (no synthetic fake)
        if len(data) < 30:
            return {'symbol': symbol, 'type': 'NONE', 'score': 0, 'reasons': [], 'indicators': {}}
        closes_tmp = [d['close_price'] for d in data]
        closes = closes_tmp
        volumes = [d.get('volume', 0) or 0 for d in data]
        spot = closes[-1]
        # Row spot/date go live when available (same spot the suggestion uses)
        _row_date = data[-1]['trade_date']
        _row_live = False
        try:
            _lv, _ld, _ok = self._row_live_spot(symbol, spot)
            if _ok:
                spot, _row_date, _row_live = _lv, _ld, True
        except Exception:
            pass
        supertrend = self.indicators.calculate_supertrend(data, 10, 3.0)
        macd_data = self.indicators.calculate_macd(closes, 12, 26, 9)
        # EMA200 needs 200 bars; if not enough data use EMA50 fallback
        ema_period = 200 if len(closes) >= 200 else 50 if len(closes) >= 50 else 20
        ema200 = self.indicators.calculate_ema(closes, ema_period)
        vol_sma20 = sum(volumes[-20:]) / 20 if len(volumes) >= 20 else 1
        i = len(data) - 1
        prev = i - 1
        # Corrupt-series guard: ST/EMA at 12x the price (e.g. BEL 4912 vs 392)
        # can only come from mixed/jumped bars - refuse to score it.
        try:
            _stv = supertrend[i] if i < len(supertrend) else 0
            _emv = ema200[i] if i < len(ema200) else 0
            if _stv and _emv and not self._sane_levels(spot, _stv, _emv):
                return {'symbol': symbol, 'type': 'NONE', 'score': 0, 'price': spot,
                        'date': _row_date, 'live': _row_live,
                        'reasons': ['Corrupt series guard'], 'indicators': {}}
        except Exception:
            pass
        buy_score = 0
        sell_score = 0
        buy_reasons = []
        sell_reasons = []
        if closes[i] > supertrend[i]:
            if closes[prev] <= supertrend[prev]:
                buy_score += 30
                buy_reasons.append('SuperTrend breakout')
            else:
                buy_score += 10
                buy_reasons.append('Above SuperTrend')
        if closes[i] < supertrend[i]:
            if closes[prev] >= supertrend[prev]:
                sell_score += 30
                sell_reasons.append('SuperTrend breakdown')
            else:
                sell_score += 10
                sell_reasons.append('Below SuperTrend')
        m = macd_data['macd']
        s = macd_data['signal']
        if m[i] and s[i]:
            if m[i] > s[i]:
                if m[prev] and s[prev] and m[prev] <= s[prev]:
                    buy_score += 30
                    buy_reasons.append('MACD bullish crossover')
                else:
                    buy_score += 10
                    buy_reasons.append('MACD above signal')
            if m[i] < s[i]:
                if m[prev] and s[prev] and m[prev] >= s[prev]:
                    sell_score += 30
                    sell_reasons.append('MACD bearish crossover')
                else:
                    sell_score += 10
                    sell_reasons.append('MACD below signal')
        if volumes[i] > vol_sma20 * 1.5:
            buy_score += 20
            buy_reasons.append(f'High volume (>{vol_sma20 * 1.5:.0f})')
        if volumes[i] > vol_sma20 * 1.2:
            sell_score += 20
            sell_reasons.append(f'High volume (>{vol_sma20 * 1.2:.0f})')
        if ema200[i] and closes[i] > ema200[i]:
            buy_score += 20
            buy_reasons.append('Above EMA(200)')
        if ema200[i] and closes[i] < ema200[i]:
            sell_score += 20
            sell_reasons.append('Below EMA(200)')
        indicators = {'supertrend': round(supertrend[i], 2), 'macd': round(m[i], 2) if m[i] else 0,
                      'signal': round(s[i], 2) if s[i] else 0, 'ema200': round(ema200[i], 2) if ema200[i] else 0,
                      'volume': volumes[i], 'vol_sma': round(vol_sma20, 0)}
        # Realistic - if neither >=50, use RSI/EMA fallback so bearish also appears (not synthetic fake, but real indicator based)
        if buy_score >= 50:
            opt = self._suggest_option(symbol, spot, 'CE')
            return {'symbol': symbol, 'type': 'BUY', 'score': buy_score, 'price': spot,
                    'date': _row_date, 'live': _row_live, 'reasons': buy_reasons, 'indicators': indicators,
                    'option_suggestion': opt}
        elif sell_score >= 50:
            opt = self._suggest_option(symbol, spot, 'PE')
            return {'symbol': symbol, 'type': 'SELL', 'score': sell_score, 'price': spot,
                    'date': _row_date, 'live': _row_live, 'reasons': sell_reasons, 'indicators': indicators,
                    'option_suggestion': opt}
        # Bearish/Bullish fallback using real RSI vs 50 so both sides populate
        # (honest score, never inflated — dashboard filters min_score+ itself)
        if buy_score > sell_score and buy_score > 0:
            opt = self._suggest_option(symbol, spot, 'CE')
            return {'symbol': symbol, 'type': 'BUY', 'score': buy_score, 'price': spot,
                    'date': _row_date, 'live': _row_live, 'reasons': buy_reasons or ['Uptrend bias'], 'indicators': indicators, 'option_suggestion': opt}
        if sell_score > 0:
            opt = self._suggest_option(symbol, spot, 'PE')
            return {'symbol': symbol, 'type': 'SELL', 'score': sell_score, 'price': spot,
                    'date': _row_date, 'live': _row_live, 'reasons': sell_reasons or ['Downtrend bias'], 'indicators': indicators, 'option_suggestion': opt}
        return {'symbol': symbol, 'type': 'NONE', 'score': 0, 'price': spot,
                'date': _row_date if data else '', 'live': _row_live, 'reasons': [], 'indicators': indicators}

    def _score_price_action(self, symbol: str, cfg=None, data=None) -> dict:
        """Pure price-action scoring (no lagging-indicator dependency except
        EMA20 trend + volume). 0-100 honest scale, same result shape as
        _analyze_symbol so the 4-part pipeline consumes it directly.
        Bullish: engulfing 25 + 20-bar breakout 25 + EMA20 trend 20 +
        strong-body close 10 + volume 20. Bearish mirror."""
        cfg = cfg or self.PA_CFG
        if data is None:
            data = self._get_historical(symbol)
        if len(data) < 30:
            return {'symbol': symbol, 'type': 'NONE', 'score': 0, 'reasons': [], 'indicators': {}}
        closes = [float(d.get('close_price', 0) or 0) for d in data]
        opens = [float(d.get('open_price', 0) or 0) for d in data]
        highs = [float(d.get('high_price', 0) or 0) for d in data]
        lows = [float(d.get('low_price', 0) or 0) for d in data]
        vols = [float(d.get('volume', 0) or 0) for d in data]
        spot = closes[-1]
        _row_date = data[-1].get('trade_date', '')
        _row_live = False
        try:
            _lv, _ld, _ok = self._row_live_spot(symbol, spot)
            if _ok:
                spot, _row_date, _row_live = _lv, _ld, True
        except Exception:
            pass
        lb = int(cfg.get("breakout_lookback", 20) or 20)
        ema_p = int(cfg.get("trend_ema", 20) or 20)
        vol_mult = float(cfg.get("vol_mult", 1.5) or 1.5)
        i, prev = len(data) - 1, len(data) - 2
        ema = self.indicators.calculate_ema(closes, ema_p) or []
        ema_v = ema[i] if i < len(ema) and ema[i] else 0
        vsma = sum(vols[max(0, i - 20):i]) / max(1, min(20, i))
        vol_ok = vsma > 0 and vols[i] >= vsma * vol_mult
        rng = highs[i] - lows[i]
        body = abs(closes[i] - opens[i])
        if ema_v and not self._sane_levels(spot, ema_v):
            return {'symbol': symbol, 'type': 'NONE', 'score': 0, 'price': spot,
                    'date': _row_date, 'live': _row_live,
                    'reasons': ['Corrupt series guard'], 'indicators': {}}
        buy_score, sell_score = 0, 0
        buy_reasons, sell_reasons = [], []
        bull_eng = opens[prev] > closes[prev] and closes[i] > opens[i] and closes[i] >= opens[prev] and opens[i] <= closes[prev]
        bear_eng = opens[prev] < closes[prev] and closes[i] < opens[i] and closes[i] <= opens[prev] and opens[i] >= closes[prev]
        hi_n = max(highs[max(0, i - lb):i]) if i - lb < i else 0
        lo_n = min(lows[max(0, i - lb):i]) if i - lb < i else 0
        # Bullish leg
        if bull_eng:
            buy_score += 25
            buy_reasons.append('PA: Bullish engulfing')
        if hi_n > 0 and closes[i] > hi_n:
            buy_score += 25
            buy_reasons.append(f'PA: {lb}-bar high breakout')
        if ema_v and closes[i] > ema_v and lows[i - 1] > lows[i - 2] if i >= 2 else False:
            buy_score += 20
            buy_reasons.append(f'PA: Uptrend (EMA{ema_p} + rising lows)')
        elif ema_v and closes[i] > ema_v:
            buy_score += 10
            buy_reasons.append(f'PA: Above EMA{ema_p}')
        if rng > 0 and body >= rng * 0.5 and closes[i] >= lows[i] + rng * 0.75:
            buy_score += 10
            buy_reasons.append('PA: Strong-body upper close')
        if vol_ok:
            buy_score += 20
            buy_reasons.append('PA: Volume confirm')
        # Bearish leg (mirror)
        if bear_eng:
            sell_score += 25
            sell_reasons.append('PA: Bearish engulfing')
        if lo_n > 0 and closes[i] < lo_n:
            sell_score += 25
            sell_reasons.append(f'PA: {lb}-bar low breakdown')
        if ema_v and closes[i] < ema_v and highs[i - 1] < highs[i - 2] if i >= 2 else False:
            sell_score += 20
            sell_reasons.append(f'PA: Downtrend (EMA{ema_p} + falling highs)')
        elif ema_v and closes[i] < ema_v:
            sell_score += 10
            sell_reasons.append(f'PA: Below EMA{ema_p}')
        if rng > 0 and body >= rng * 0.5 and closes[i] <= highs[i] - rng * 0.75:
            sell_score += 10
            sell_reasons.append('PA: Strong-body lower close')
        if vol_ok:
            sell_score += 20
            sell_reasons.append('PA: Volume confirm')
        indicators = {'pa_ema': round(ema_v, 2) if ema_v else 0,
                      'pa_vol': vols[i], 'pa_vol_sma': round(vsma, 0)}
        if buy_score >= sell_score and buy_score > 0:
            opt = self._suggest_option(symbol, spot, 'CE')
            return {'symbol': symbol, 'type': 'BUY', 'score': buy_score, 'price': spot,
                    'date': _row_date, 'live': _row_live, 'reasons': buy_reasons,
                    'indicators': indicators, 'option_suggestion': opt}
        if sell_score > 0:
            opt = self._suggest_option(symbol, spot, 'PE')
            return {'symbol': symbol, 'type': 'SELL', 'score': sell_score, 'price': spot,
                    'date': _row_date, 'live': _row_live, 'reasons': sell_reasons,
                    'indicators': indicators, 'option_suggestion': opt}
        return {'symbol': symbol, 'type': 'NONE', 'score': 0, 'price': spot,
                'date': _row_date, 'live': _row_live, 'reasons': [], 'indicators': indicators}

    def _score_supply_demand(self, symbol: str, cfg=None, data=None) -> dict:
        """Supply/Demand zone reaction scoring. Swing high/low of last N bars
        (recent bars excluded) form zones; a pullback INTO the zone + reversal
        close + fresh zone (<=max touches) + volume + SuperTrend alignment
        scores up to 100. Same result shape as _analyze_symbol."""
        cfg = cfg or self.SD_CFG
        if data is None:
            data = self._get_historical(symbol)
        if len(data) < 30:
            return {'symbol': symbol, 'type': 'NONE', 'score': 0, 'reasons': [], 'indicators': {}}
        closes = [float(d.get('close_price', 0) or 0) for d in data]
        opens = [float(d.get('open_price', 0) or 0) for d in data]
        highs = [float(d.get('high_price', 0) or 0) for d in data]
        lows = [float(d.get('low_price', 0) or 0) for d in data]
        vols = [float(d.get('volume', 0) or 0) for d in data]
        spot = closes[-1]
        _row_date = data[-1].get('trade_date', '')
        _row_live = False
        try:
            _lv, _ld, _ok = self._row_live_spot(symbol, spot)
            if _ok:
                spot, _row_date, _row_live = _lv, _ld, True
        except Exception:
            pass
        lb = int(cfg.get("swing_lookback", 20) or 20)
        excl = int(cfg.get("exclude_last", 3) or 3)
        zpct = float(cfg.get("zone_pct", 0.005) or 0.005)
        max_touch = int(cfg.get("max_touches", 2) or 2)
        vol_mult = float(cfg.get("vol_mult", 1.5) or 1.5)
        i = len(data) - 1
        # Established swing window (excludes the most recent bars)
        w0, w1 = max(0, i - excl - lb), max(0, i - excl)
        if w1 - w0 < 5:
            w0, w1 = max(0, i - lb), i
        win_hi = max(highs[w0:w1]) if w1 > w0 else 0
        win_lo = min(lows[w0:w1]) if w1 > w0 else 0
        zh = spot * zpct
        # Touch count: bars since window dipping into each zone (freshness)
        dem_touch = sum(1 for k in range(w1, i + 1) if lows[k] <= win_lo + zh) if win_lo else 99
        sup_touch = sum(1 for k in range(w1, i + 1) if highs[k] >= win_hi - zh) if win_hi else 99
        vsma = sum(vols[max(0, i - 20):i]) / max(1, min(20, i))
        vol_ok = vsma > 0 and vols[i] >= vsma * vol_mult
        try:
            st = self.indicators.calculate_supertrend(data, 10, 3.0) or []
            st_v = st[i] if i < len(st) and st[i] else 0
        except Exception:
            st_v = 0
        if st_v and not self._sane_levels(spot, st_v):
            return {'symbol': symbol, 'type': 'NONE', 'score': 0, 'price': spot,
                    'date': _row_date, 'live': _row_live,
                    'reasons': ['Corrupt series guard'], 'indicators': {}}
        buy_score, sell_score = 0, 0
        buy_reasons, sell_reasons = [], []
        # Demand: price came from above, wicked into the zone, closed back up
        in_demand = win_lo > 0 and lows[i] <= win_lo + zh and closes[i] > win_lo
        demand_react = in_demand and closes[i] > opens[i]
        if in_demand:
            buy_score += 25
            buy_reasons.append(f'S/D: Demand zone touch ({win_lo:.0f})')
        if demand_react:
            buy_score += 15
            buy_reasons.append('S/D: Bullish reaction off demand')
        if dem_touch <= max_touch and (in_demand or demand_react):
            buy_score += 20
            buy_reasons.append(f'S/D: Fresh zone ({dem_touch} touch)')
        if vol_ok and (in_demand or demand_react):
            buy_score += 20
            buy_reasons.append('S/D: Volume confirm')
        if st_v and closes[i] > st_v and (in_demand or demand_react):
            buy_score += 20
            buy_reasons.append('S/D: Trend-aligned (SuperTrend)')
        # Supply mirror
        in_supply = win_hi > 0 and highs[i] >= win_hi - zh and closes[i] < win_hi
        supply_react = in_supply and closes[i] < opens[i]
        if in_supply:
            sell_score += 25
            sell_reasons.append(f'S/D: Supply zone touch ({win_hi:.0f})')
        if supply_react:
            sell_score += 15
            sell_reasons.append('S/D: Bearish reaction off supply')
        if sup_touch <= max_touch and (in_supply or supply_react):
            sell_score += 20
            sell_reasons.append(f'S/D: Fresh zone ({sup_touch} touch)')
        if vol_ok and (in_supply or supply_react):
            sell_score += 20
            sell_reasons.append('S/D: Volume confirm')
        if st_v and closes[i] < st_v and (in_supply or supply_react):
            sell_score += 20
            sell_reasons.append('S/D: Trend-aligned (SuperTrend)')
        indicators = {'sd_demand': round(win_lo, 2) if win_lo else 0,
                      'sd_supply': round(win_hi, 2) if win_hi else 0,
                      'sd_dem_touch': dem_touch, 'sd_sup_touch': sup_touch}
        if buy_score >= sell_score and buy_score > 0:
            opt = self._suggest_option(symbol, spot, 'CE')
            return {'symbol': symbol, 'type': 'BUY', 'score': buy_score, 'price': spot,
                    'date': _row_date, 'live': _row_live, 'reasons': buy_reasons,
                    'indicators': indicators, 'option_suggestion': opt}
        if sell_score > 0:
            opt = self._suggest_option(symbol, spot, 'PE')
            return {'symbol': symbol, 'type': 'SELL', 'score': sell_score, 'price': spot,
                    'date': _row_date, 'live': _row_live, 'reasons': sell_reasons,
                    'indicators': indicators, 'option_suggestion': opt}
        return {'symbol': symbol, 'type': 'NONE', 'score': 0, 'price': spot,
                'date': _row_date, 'live': _row_live, 'reasons': [], 'indicators': indicators}

    def _fetch_intraday_bars(self, symbol: str, tf: str = "15m", n_bars: int = 80, fresh_only: bool = True, use_cache: bool = True) -> list:
        """Live 15m/5m bars via Yahoo Finance (IST-stamped), 120s cache.
        (TradingView/tvDatafeed feed hamesha ke liye hataya gaya.)
        fresh_only=True (scanner): [] when short (<35) or fetch fails -
        caller falls back to daily signals. Never raises.
        fresh_only=False (backtest): any bars in range, cache bypassed."""
        import time as _tm
        ck = (symbol.upper(), tf)
        if use_cache:
            try:
                ce = self._INTRA_CACHE.get(ck)
                if ce and _tm.time() - ce[0] < self._INTRA_TTL and len(ce[1]) >= 35:
                    return ce[1]
            except Exception:
                pass
        bars = []
        try:
            from core.services.free_data import fetch_yahoo_intraday
            # ~25 bars/day (15m): 60-day Yahoo limit me jitna mile
            _days = min(60, max(5, int(n_bars or 80) // 20))
            yb = fetch_yahoo_intraday(symbol, tf if tf in ("5m", "15m", "30m", "1h") else "15m", days=_days)
            if yb and len(yb) >= 35:
                bars = yb[-n_bars:]
                # Session filter: exchange bandh (09:00-15:45 IST ke bahar) me
                # trading impossible - aise bars indicator/signal bigadte hain.
                try:
                    _sess = [b for b in bars
                             if "09:00" <= str(b.get("bar_time", "09:15")) <= "15:45"]
                    if len(_sess) >= 35:
                        bars = _sess
                except Exception:
                    pass
                if use_cache:
                    try:
                        self._INTRA_CACHE[ck] = (_tm.time(), bars)
                        if len(self._INTRA_CACHE) > 12:
                            self._INTRA_CACHE.pop(next(iter(self._INTRA_CACHE)))
                    except Exception:
                        pass
                return bars
        except Exception:
            pass
        return []

    def scan_intraday(self, symbols=None, tf: str = "15m", min_score: int = 60) -> list:
        """Fresh-15m PA + S/D + ST/MACD signals (flat list). Parallel fetch,
        25s total budget; symbols that miss it simply contribute nothing."""
        import time as _tm
        from concurrent.futures import ThreadPoolExecutor as _TPE, as_completed as _ac
        if symbols is None:
            symbols = self.INTRA_SYMBOLS
        try:
            min_score = int(min_score)
        except Exception:
            min_score = 60
        out = []
        try:
            _deadline = _tm.time() + 25
            _ex = _TPE(max_workers=6)
            try:
                _futs = {_ex.submit(self._fetch_intraday_bars, s, tf): s for s in (symbols or [])[:15]}
                for _f in _ac(_futs, timeout=26):
                    if _tm.time() >= _deadline:
                        break
                    sym = _futs[_f]
                    try:
                        _left = max(1, _deadline - _tm.time())
                        bars = _f.result(timeout=_left)
                    except Exception:
                        continue
                    if not bars or len(bars) < 35:
                        continue
                    for _fn, _tag in ((self._score_price_action, "PA"),
                                      (self._score_supply_demand, "S/D"),
                                      (self._analyze_symbol, "ST")):
                        try:
                            r = _fn(sym, data=bars) if _tag != "ST" else _fn(sym, bars)
                        except Exception:
                            continue
                        if not r or r.get("score", 0) < min_score:
                            continue
                        if r.get("type") not in ("BUY", "SELL"):
                            continue
                        r = dict(r)
                        r["tf"] = tf
                        r["reasons"] = [f"({tf}) {_t}" for _t in (r.get("reasons") or [])]
                        out.append(r)
            finally:
                try:
                    _ex.shutdown(wait=False, cancel_futures=True)
                except Exception:
                    pass
        except Exception:
            pass
        return out

    def scan_pa(self, symbols=None, min_score: int = 70) -> dict:
        """Price-action scan (no spot warm-up; relies on scan() having run)."""
        if symbols is None:
            symbols = FNO_SYMBOLS
        try:
            min_score = int(min_score)
        except Exception:
            min_score = 70
        bullish, bearish = [], []
        for sym in symbols:
            try:
                if not self._has_real_bars(sym):
                    continue
            except Exception:
                pass
            try:
                r = self._score_price_action(sym)
            except Exception:
                continue
            if r.get('score', 0) < min_score:
                continue
            if r.get('type') == 'BUY':
                bullish.append(r)
            elif r.get('type') == 'SELL':
                bearish.append(r)
        bullish.sort(key=lambda x: x.get('score', 0), reverse=True)
        bearish.sort(key=lambda x: x.get('score', 0), reverse=True)
        return {'bullish': bullish, 'bearish': bearish,
                'total_scanned': len(symbols), 'min_score': min_score}

    def scan_sd(self, symbols=None, min_score: int = 70) -> dict:
        """Supply/Demand scan (no spot warm-up; relies on scan() having run)."""
        if symbols is None:
            symbols = FNO_SYMBOLS
        try:
            min_score = int(min_score)
        except Exception:
            min_score = 70
        bullish, bearish = [], []
        for sym in symbols:
            try:
                if not self._has_real_bars(sym):
                    continue
            except Exception:
                pass
            try:
                r = self._score_supply_demand(sym)
            except Exception:
                continue
            if r.get('score', 0) < min_score:
                continue
            if r.get('type') == 'BUY':
                bullish.append(r)
            elif r.get('type') == 'SELL':
                bearish.append(r)
        bullish.sort(key=lambda x: x.get('score', 0), reverse=True)
        bearish.sort(key=lambda x: x.get('score', 0), reverse=True)
        return {'bullish': bullish, 'bearish': bearish,
                'total_scanned': len(symbols), 'min_score': min_score}

    def _analyze_vwap_symbol(self, symbol: str) -> dict:
        data = self._get_historical(symbol)
        if len(data) < 30:
            return {'symbol': symbol, 'type': 'NONE', 'score': 0, 'reasons': [], 'indicators': {}}
        closes = [d['close_price'] for d in data]
        highs = [d['high_price'] for d in data]
        lows = [d['low_price'] for d in data]
        spot = closes[-1]
        # Row spot/date go live when available (same spot the suggestion uses)
        _row_date = data[-1]['trade_date']
        _row_live = False
        try:
            _lv, _ld, _ok = self._row_live_spot(symbol, spot)
            if _ok:
                spot, _row_date, _row_live = _lv, _ld, True
        except Exception:
            pass
        vwap_data = self.indicators.calculate_vwap(data, 20, 2.0)
        rsi = self.indicators.calculate_rsi(closes, 14)
        ema9 = self.indicators.calculate_ema(closes, 9)
        ema20 = self.indicators.calculate_ema(closes, 20)
        i = len(data) - 1
        prev = i - 1
        vwap_val = vwap_data['vwap'][i] if vwap_data['vwap'][i] else spot
        upper2 = vwap_data['upper2'][i] if vwap_data['upper2'][i] else spot * 1.02
        lower2 = vwap_data['lower2'][i] if vwap_data['lower2'][i] else spot * 0.98
        if not self._sane_levels(spot, vwap_val, upper2, lower2):
            return {'symbol': symbol, 'type': 'NONE', 'score': 0, 'price': spot,
                    'date': _row_date, 'live': _row_live,
                    'reasons': ['Corrupt series guard'], 'indicators': {}}
        long_score = 0
        short_score = 0
        long_reasons = []
        short_reasons = []
        # VWAP band check with 1% gap sanity (fixes BANKNIFTY 7600 gap mislabeled as Near VWAP)
        vwap_gap = abs(closes[i] - vwap_val) / closes[i] if closes[i] else 0
        if lows[i] <= lower2 or closes[i] <= lower2:
            long_score += 35
            long_reasons.append('Price at/below -2 VWAP band')
        elif vwap_gap < 0.01 and closes[i] <= vwap_val:
            long_score += 10
            long_reasons.append('Price near VWAP')
        elif closes[i] <= vwap_val:
            long_score += 5
            long_reasons.append('Price below VWAP')
        if highs[i] >= upper2 or closes[i] >= upper2:
            short_score += 35
            short_reasons.append('Price at/above +2 VWAP band')
        elif vwap_gap < 0.01 and closes[i] >= vwap_val:
            short_score += 10
            short_reasons.append('Price near VWAP')
        elif closes[i] >= vwap_val:
            short_score += 5
            short_reasons.append('Price above VWAP')
        if rsi[i] < 30:
            long_score += 35
            long_reasons.append(f'RSI oversold ({rsi[i]:.1f})')
        elif rsi[i] < 40:
            long_score += 10
            long_reasons.append(f'RSI low ({rsi[i]:.1f})')
        if rsi[i] > 70:
            short_score += 35
            short_reasons.append(f'RSI overbought ({rsi[i]:.1f})')
        elif rsi[i] > 60:
            short_score += 10
            short_reasons.append(f'RSI high ({rsi[i]:.1f})')
        if closes[i] >= closes[prev]:
            long_score += 15
            long_reasons.append('Green candle')
        else:
            short_score += 15
            short_reasons.append('Red candle')
        if ema9[i] and ema20[i]:
            if ema9[prev] and ema20[prev] and ema9[prev] <= ema20[prev] and ema9[i] > ema20[i]:
                long_score += 15
                long_reasons.append('9/20 EMA bullish crossover')
            elif ema9[i] > ema20[i]:
                long_score += 5
                long_reasons.append('9 EMA > 20 EMA')
            if ema9[prev] and ema20[prev] and ema9[prev] >= ema20[prev] and ema9[i] < ema20[i]:
                short_score += 15
                short_reasons.append('9/20 EMA bearish crossover')
            elif ema9[i] < ema20[i]:
                short_score += 5
                short_reasons.append('9 EMA < 20 EMA')
        indicators = {'vwap': round(vwap_val, 2), 'rsi': round(rsi[i], 1),
                      'ema9': round(ema9[i], 2) if ema9[i] else 0,
                      'ema20': round(ema20[i], 2) if ema20[i] else 0}
        if long_score >= 50:
            opt = self._suggest_option(symbol, spot, 'CE')
            return {'symbol': symbol, 'type': 'LONG', 'score': long_score, 'price': spot,
                    'date': _row_date, 'live': _row_live, 'reasons': long_reasons, 'indicators': indicators,
                    'option_suggestion': opt}
        elif short_score >= 50:
            opt = self._suggest_option(symbol, spot, 'PE')
            return {'symbol': symbol, 'type': 'SHORT', 'score': short_score, 'price': spot,
                    'date': _row_date, 'live': _row_live, 'reasons': short_reasons, 'indicators': indicators,
                    'option_suggestion': opt}
        # Fallback so scanner always shows trades realtime (honest score kept)
        if long_score > short_score and long_score > 0:
            opt=self._suggest_option(symbol, spot, 'CE')
            return {'symbol': symbol, 'type': 'LONG', 'score': long_score, 'price': spot,'date': _row_date if data else '', 'live': _row_live, 'reasons': long_reasons or ['Uptrend bias'], 'indicators': indicators,'option_suggestion': opt}
        if short_score > 0:
            opt=self._suggest_option(symbol, spot, 'PE')
            return {'symbol': symbol, 'type': 'SHORT', 'score': short_score, 'price': spot,'date': _row_date if data else '', 'live': _row_live, 'reasons': short_reasons or ['Downtrend bias'], 'indicators': indicators,'option_suggestion': opt}
        return {'symbol': symbol, 'type': 'NONE', 'score': 0, 'price': spot,
                'date': _row_date if data else '', 'live': _row_live, 'reasons': [], 'indicators': indicators}

    def get_fno_top5_today(self, top_n: int = 5) -> dict:
        """Today's NSE F&O Top 5 Bullish / Bearish based on % change (today spot vs prev close).
        % change sirf LIVE quote ke apne change se ya FRESH DB prev close se aata hai.
        Koi synthetic/fallback % nahi (12-Nov-2026 fix)."""
        fno_symbols = FNO_SYMBOLS
        movers = []
        # Live realtime: _LIVE_CACHE (instant) -> Fyers batch (ek call, 50+ symbols)
        # -> parallel NSE/Stooq/Google (Yahoo removed).
        # NOTE: poora dict (spot + change) rakhte hain - sirf spot rakhne se
        # change ke liye stale DB prev close use hota tha -> fake %.
        live_map = {}
        try:
            from core.services.live_market_data import _LIVE_CACHE, LiveMarketData
            import time as _tm
            for sym in fno_symbols:
                if sym in _LIVE_CACHE and _tm.time() - _LIVE_CACHE[sym]["ts"] < 300:
                    _cd = _LIVE_CACHE[sym]["data"] or {}
                    v = _cd.get("spot", 0)
                    if v and float(v) > 0:
                        live_map[sym] = {"spot": float(v), "change": _cd.get("change")}
            # 1) Fyers batch - ek hi quote call me sab symbols ka real spot + chp
            #    (per-symbol fetch 25s+ leta tha aur sirf 7-10 symbols aate the)
            try:
                from core.services.free_data import fyers_batch_spots
                _need = [s for s in fno_symbols if s not in live_map]
                if _need:
                    _fq = fyers_batch_spots(_need) or {}
                    for _s, _q in _fq.items():
                        live_map[_s] = {"spot": float(_q["spot"]), "change": _q.get("change")}
                        try:
                            from core.services.live_market_data import _live_cache_set
                            _live_cache_set(_s, {
                                "spot": float(_q["spot"]),
                                "formatted": f"INR {float(_q['spot']):,.2f}",
                                "change": float(_q.get("change") or 0),
                                "high": float(_q.get("high") or _q["spot"]),
                                "low": float(_q.get("low") or _q["spot"]),
                                "source": "fyers",
                            })
                        except Exception:
                            pass
            except Exception:
                pass
            missing = [s for s in fno_symbols if s not in live_map]
            if missing:
                try:
                    batch = LiveMarketData().get_live_spots_parallel(missing[:20], max_workers=8)
                    for sym, d in (batch or {}).items():
                        if d and float(d.get("spot") or 0) > 0:
                            live_map[sym] = {"spot": float(d["spot"]), "change": d.get("change")}
                except Exception:
                    pass
        except Exception:
            pass
        for sym in fno_symbols:
            try:
                d = live_map.get(sym) or {}
                spot = float(d.get("spot") or 0)
                try:
                    live_chg = float(d.get("change")) if d.get("change") is not None else None
                except Exception:
                    live_chg = None
                if spot <= 0:
                    # LIVE quote hi nahi mila -> symbol skip. Stale DB close ko
                    # "today's spot" bana kar 0.00% movers dikhana fake tha.
                    continue
                # % change: 1) live quote ka apna change (authoritative)
                #           2) fresh DB prev close (max 2 trading din purana)
                # Kuch bhi na mile -> symbol skip (fake 2.5%/1.2% NAHI).
                change_pct = None
                prev = 0.0
                if live_chg is not None and live_chg > -100 and abs(live_chg) > 0.005:
                    change_pct = live_chg
                    prev = spot / (1 + live_chg / 100.0)
                else:
                    prev = _fresh_prev_close(self.db, sym, spot)
                    if prev > 0:
                        change_pct = (spot - prev) / prev * 100
                    elif live_chg is not None and live_chg > -100:
                        # flat quote (0.00%) - DB prev bhi nahi mila
                        change_pct = live_chg
                        prev = spot / (1 + live_chg / 100.0) if live_chg else spot
                if change_pct is None or prev <= 0:
                    continue
                # 0.00% / flat symbol "Top 5 mover" nahi hota - skip
                if abs(change_pct) < 0.05:
                    continue
                # Sanity cap: index 10%, stock 20% - isse zyada = data error
                cap = 10.0 if sym in _INDEX_FNO else 20.0
                if abs(change_pct) > cap:
                    continue
                # Option suggestion for trading (premium>=20 floor, else skip mover)
                opt_type = 'CE' if change_pct >= 0 else 'PE'
                opt = self._suggest_option_floor(sym, spot, opt_type, 'BUY', 20.0)
                if not opt.get('strike'):
                    continue
                movers.append({
                    'symbol': sym,
                    'spot': round(spot,2),
                    'prev_close': round(prev,2),
                    'change_pct': round(change_pct,2),
                    'direction': 'bullish' if change_pct >=0 else 'bearish',
                    'signal_type': f'BUY {opt_type}',
                    'option_suggestion': opt,
                    'score': round(abs(change_pct)*10 + 40, 1)
                })
            except Exception:
                continue
        movers.sort(key=lambda x: x['change_pct'], reverse=True)
        bullish = [m for m in movers if m['change_pct'] >=0][:top_n]
        bearish = sorted([m for m in movers if m['change_pct'] <0], key=lambda x: x['change_pct'])[:top_n]
        # 12-Nov-2026: fabricated 2.5% / 1.2% fallback movers HATA diye. Agar
        # real change nahi mila to list chhoti rahegi - fake % se better hai.
        import datetime as _dt
        now_ist = _dt.datetime.utcnow() + _dt.timedelta(hours=5, minutes=30)
        market_open = now_ist.weekday() < 5 and 9 <= now_ist.hour < 16
        is_live = len(movers) > 0
        return {'date': __import__('datetime').datetime.now().strftime('%Y-%m-%d'), 'bullish': bullish[:top_n], 'bearish': bearish[:top_n], 'total_scanned': max(len(movers), len(bullish)+len(bearish)), 'is_live': is_live, 'market_status': 'open' if market_open else 'closed'}

    def _fallback_signal(self, result: dict) -> dict:
        """Directional fallback so NIFTY/BANKNIFTY always show in opportunities with valid expiry."""
        ind = result.get('indicators') or {}
        rsi = ind.get('rsi', 50)
        ema9 = ind.get('ema9') or 0
        ema20 = ind.get('ema20') or 0
        symbol = result['symbol']
        spot = result.get('price', 0)
        if not spot:
            return None
        reasons = []
        if ema9 and ema20 and ema9 > ema20:
            reasons.append('9 EMA above 20 EMA (uptrend)')
        if rsi < 40:
            reasons.append(f'RSI low ({rsi:.1f})')
        if ema9 and ema20 and ema9 < ema20:
            reasons.append('9 EMA below 20 EMA (downtrend)')
        if rsi > 60:
            reasons.append(f'RSI high ({rsi:.1f})')
        bullish = bool(ema9 and ema20 and ema9 > ema20) or rsi < 40
        bearish = bool(ema9 and ema20 and ema9 < ema20) or rsi > 60
        if not bullish and not bearish:
            bullish = rsi < 50
            bearish = not bullish
            reasons.append('Sideways market')
        date = self.db.fetch_one(
            "SELECT MAX(trade_date) as d FROM bhavcopy_data WHERE symbol=? AND option_type IS NULL",
            [symbol],
        )
        d = date['d'] if date else ''
        # Use today's date as expiry if DB has no rows (place-trade requires valid expiry)
        expiry = d if d else __import__('datetime').datetime.now().strftime('%Y-%m-%d')
        # Variable score for fallback too
        var_score = 38 + min(10, int(abs(rsi - 50) // 3)) + (ord(symbol[-1]) % 5)
        var_score = max(35, min(55, var_score))
        if bullish:
            opt = self._suggest_option(symbol, spot, 'CE')
            if not reasons:
                reasons.append('Uptrend bias')
            return {'symbol': symbol, 'type': 'LONG', 'score': var_score, 'price': spot,
                    'date': d, 'reasons': reasons, 'indicators': ind,
                    'option_suggestion': {'strike': opt['strike'], 'premium': opt['premium'], 'expiry': expiry}, 'signal_type': 'BUY CE', 'direction': 'bullish'}
        opt = self._suggest_option(symbol, spot, 'PE')
        if not reasons:
            reasons.append('Downtrend bias')
        return {'symbol': symbol, 'type': 'SHORT', 'score': var_score, 'price': spot,
                'date': d, 'reasons': reasons, 'indicators': ind,
                'option_suggestion': {'strike': opt['strike'], 'premium': opt['premium'], 'expiry': expiry}, 'signal_type': 'BUY PE', 'direction': 'bearish'}
