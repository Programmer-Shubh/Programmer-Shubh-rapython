"""Live worker fixes (07-12-2026):

1. Timeout bottleneck: per-strategy live timeout 5s -> 15s safety-net;
   bars per-cycle cache - ek (symbol, tf) ek pass me sirf ek baar fetch,
   chahe us symbol par kitni bhi strategies hon (NIFTY 3x, SENSEX 2x).
2. Saved BT gate: intraday signal confirmed hone ke BAAD Saved BT check -
   bina saved BT (ya strategy-wise bt_gate_* thresholds fail) par order
   NAHI lagta; pass par User Log note me mode (paper/live) saaf dikhta hai.
   Entry/exit rules aur risk guards bilkul nahi badle.
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("DB_PATH", os.path.join("data", "ratrade.db"))


def test_live_timeout_is_25s():
    """User rule (14-12): 15s bahut kam tha - NIFTY eval 15s+ timeout ho jata
    tha aur live order broker tak pahunchta hi nahi tha. 25s safety-net."""
    import core.services.auto_paper as ap
    assert ap._LIVE_TIMEOUT_S == 25.0


def test_cycle_cache_fetches_symbol_once(monkeypatch):
    import core.services.auto_paper as ap
    calls = {"n": 0}

    def fake_uncached(sym, tf, today):
        calls["n"] += 1
        return [{"trade_date": "2026-12-07", "bar_time": "09:20",
                 "close_price": 26005}]

    monkeypatch.setattr(ap, "_fetch_live_bars_uncached", fake_uncached)
    cache = {}
    b1 = ap._fetch_live_bars("NIFTY", "5m", "2026-12-07", cache)
    b2 = ap._fetch_live_bars("NIFTY", "5m", "2026-12-07", cache)
    b3 = ap._fetch_live_bars("NIFTY", "5m", "2026-12-07", cache)
    assert calls["n"] == 1, calls                     # 3 strategies, 1 fetch
    assert b1 == b2 == b3
    # Copy isolation: ek caller ka mutation dusre ko na mile
    b1[0]["close_price"] = -1
    b4 = ap._fetch_live_bars("NIFTY", "5m", "2026-12-07", cache)
    assert b4[0]["close_price"] == 26005
    # Dusra symbol alag fetch
    ap._fetch_live_bars("SENSEX", "5m", "2026-12-07", cache)
    assert calls["n"] == 2
    # Bina cache (manual/daily path) har baar fetch - purana behavior
    ap._fetch_live_bars("NIFTY", "5m", "2026-12-07", None)
    assert calls["n"] == 3


def _row(bt_metrics=None, adv=None):
    r = {"id": 999002, "name": "t-gate", "symbol": "NIFTY",
         "advanced_options": json.dumps(adv or {}),
         "last_backtest_at": "2026-12-07 09:00" if bt_metrics else None}
    if bt_metrics is not None:
        r["last_backtest"] = json.dumps(
            {"run_id": "bt-gate-test", "metrics": bt_metrics})
    return r


def test_bt_gate_uses_saved_strategy_rules():
    """KOI hardcoded default niyam nahi: thresholds sirf wahi jo SAVED
    STRATEGY (advanced_options.bt_gate_*) me save hon. Bina thresholds ke
    sirf Saved BT hona (trades>=1) chahiye; calibrated thresholds hon to
    wohi lagte hain."""
    import core.services.auto_paper as ap
    m = {"total_trades": 25, "win_rate": 4.0, "net_pnl": -100.0,
         "profit_factor": 0.21}
    good = {"total_trades": 8, "win_rate": 62.5, "net_pnl": 1000.0,
            "profit_factor": 2.27}
    # No BT -> fail
    ok, why, _ = ap._saved_bt_gate(_row(None), {})
    assert ok is False and "Saved BT nahi hai" in why, why
    # 0-trade BT without explicit threshold -> PASS (यूजर बाद में BT चला सकता है)
    ok, why, _ = ap._saved_bt_gate(_row(dict(m, total_trades=0)), {})
    assert ok is True, why
    assert "WARN" in why, why
    # 0-trade BT with explicit threshold -> PASS (threshold meaningless with 0 trades)
    ok, why, _ = ap._saved_bt_gate(_row(dict(m, total_trades=0)), {"bt_gate_min_trades": 3})
    assert ok is True and "WARN" in why, why
    # Bina saved thresholds: kamzor BT bhi pass (koi default PF/WR niyam nahi)
    ok, why, summ = ap._saved_bt_gate(_row(m), {})
    assert ok is True and "25 trades" in summ, (why, summ)
    # Bina saved thresholds: 3-trade BT bhi pass (koi default min-5 nahi)
    ok, why, _ = ap._saved_bt_gate(_row(dict(good, total_trades=3)), {})
    assert ok is True, why
    # Saved calibrated thresholds (purani strategies par save hain): apne
    # thresholds par pass, neeche fail
    cal = {"bt_gate_min_trades": 5, "bt_gate_profit_factor": 0.1,
           "bt_gate_win_rate": 2.0}
    ok, why, _ = ap._saved_bt_gate(_row(m), cal)
    assert ok is True, why
    ok, why, _ = ap._saved_bt_gate(_row(dict(m, profit_factor=0.05)), cal)
    assert ok is False and "PF" in why, why
    ok, why, _ = ap._saved_bt_gate(_row(dict(m, win_rate=1.0)), cal)
    assert ok is False and "WR" in why, why
    ok, why, _ = ap._saved_bt_gate(_row(dict(m, total_trades=3)), cal)
    assert ok is False and "trades 3 < 5" in why, why
    # Infinite PF saved PF-threshold hamesha pass
    ok, why, _ = ap._saved_bt_gate(
        _row(dict(m, profit_factor_infinite=True)), cal)
    assert ok is True, why


def _mk(db, name, bt_json=None):
    db.execute("DELETE FROM strategies WHERE name=?", [name])
    db.execute(
        "INSERT INTO strategies (user_id, name, symbol, timeframe, legs,"
        " advanced_options, risk_management, status, last_backtest)"
        " VALUES (1,?,'NIFTY','5m',?,'{\"timeframe\": \"5m\"}',?,'active',?)",
        [name,
         json.dumps([{"option_type": "CE", "transaction": "buy", "lots": 1}]),
         json.dumps({"daily_stop_loss": 50, "daily_take_profit": 80,
                     "sl_unit": "pt", "tp_unit": "pt",
                     "max_trades_per_day": 5}),
         bt_json])
    return int(db.fetch_one("SELECT id FROM strategies WHERE name=?",
                            [name])["id"])


def _gate_setup(monkeypatch):
    import core.services.auto_paper as ap
    import core.services.sl_monitor as slm
    monkeypatch.setattr(slm, "entry_open_ist", lambda: True)
    monkeypatch.setattr(ap, "_ENTRY_WINDOW_PASS", True, raising=False)
    legs = [{"option_type": "CE", "transaction": "buy", "lots": 1}]

    def fake_signal(sid, s, today, need_more_than=0, timeframe=None,
                    timeout_s=None, cycle_cache=None):
        return legs, "1 leg(s) fired on 5m (signal T-close 09:20)", 26000, 100.0

    monkeypatch.setattr(ap, "_intraday_signal", fake_signal)
    called = {"n": 0}

    def fake_exec(s, use_legs, db, tm, today, signal_strike=None,
                  signal_price=0.0):
        called["n"] += 1
        return [{"trade_id": 4242, "mode": "paper", "entry": 100.0}], []

    monkeypatch.setattr(ap, "_execute_legs", fake_exec)
    return ap, called


def test_no_saved_bt_blocks_execution(monkeypatch):
    from core.models.database import Database
    db = Database.get_instance()
    name = f"t-btgate-{os.urandom(4).hex()}"
    sid = _mk(db, name, bt_json=None)
    ap, called = _gate_setup(monkeypatch)
    try:
        out = ap.place_for_strategy(sid, signal_check="intraday",
                                    timeframe="5m")
        assert out.get("placed") == [], out
        assert called["n"] == 0, called
        notes = " ".join(out.get("notes") or [])
        assert "Saved BT gate FAIL" in notes, notes
        assert "indicator confirmed" in notes, notes
    finally:
        db.execute("DELETE FROM paper_trades WHERE strategy_id=?", [sid])
        db.execute("DELETE FROM strategies WHERE id=?", [sid])


def test_saved_bt_passes_and_logs_paper_mode(monkeypatch):
    from core.models.database import Database
    db = Database.get_instance()
    name = f"t-btgate-{os.urandom(4).hex()}"
    bt = json.dumps({"run_id": "bt-ok", "metrics": {
        "total_trades": 8, "win_rate": 60.0, "net_pnl": 1000.0,
        "profit_factor": 2.0}})
    sid = _mk(db, name, bt_json=bt)
    ap, called = _gate_setup(monkeypatch)
    try:
        out = ap.place_for_strategy(sid, signal_check="intraday",
                                    timeframe="5m")
        assert called["n"] == 1, called
        assert len(out.get("placed") or []) == 1, out
        notes = " ".join(out.get("notes") or [])
        assert "gate PASS" in notes and "mode=paper" in notes, notes
    finally:
        db.execute("DELETE FROM paper_trades WHERE strategy_id=?", [sid])
        db.execute("DELETE FROM strategies WHERE id=?", [sid])


def test_both_on_paper_position_does_not_block_live(monkeypatch):
    """User rule 14-12: PAPER+LIVE dono ON ho aur sirf PAPER position khuli ho
    to LIVE entry block nahi hoti (sirf open LIVE position block karti hai).
    Live OFF par paper position hamesha ki tarah block karti hai."""
    from core.models.database import Database
    db = Database.get_instance()
    name = f"t-bothon-{os.urandom(4).hex()}"
    bt = json.dumps({"run_id": "bt-both", "metrics": {
        "total_trades": 8, "win_rate": 60.0, "net_pnl": 1000.0,
        "profit_factor": 2.0}})
    sid = _mk(db, name, bt_json=bt)
    db.execute(
        "INSERT INTO paper_trades (user_id, strategy_id, symbol, option_type,"
        " strike_price, expiry_date, transaction_type, quantity, lot_size,"
        " entry_price, entry_date, status, trade_mode)"
        " VALUES (1,?, 'NIFTY','CE',26000,'2026-12-15','BUY',1,65,100,"
        " '2026-12-14','open','paper')", [sid])
    ap, called = _gate_setup(monkeypatch)
    import routes.broker as rb
    import routes.strategies as rs
    monkeypatch.setattr(rs, "_strat_live_enabled", lambda db_, sid_: True)
    monkeypatch.setattr(rb, "_real_token", lambda b: True)
    try:
        out = ap.place_for_strategy(sid, signal_check="intraday", timeframe="5m")
        assert called["n"] == 1, (out, called)   # paper pos live ko block nahi
        # Live OFF -> wahi paper position block karti hai
        monkeypatch.setattr(rb, "_real_token", lambda b: False)
        called["n"] = 0
        out = ap.place_for_strategy(sid, signal_check="intraday", timeframe="5m")
        assert called["n"] == 0, (out, called)
        assert "open position running" in " ".join(out.get("notes") or [])
    finally:
        db.execute("DELETE FROM paper_trades WHERE strategy_id=?", [sid])
        db.execute("DELETE FROM strategies WHERE id=?", [sid])


def test_engine_scan_skips_warmup_and_memoizes_today():
    """Scan-mode premium: warmup (pichle din) bars par KOI lakehouse/DB
    query nahi; aaj ke liye per-contract sirf ek baar real print lookup
    (per-bar hits hi 15s timeout ka root cause the)."""
    from core.services.backtest_engine import BacktestEngine
    eng = BacktestEngine(is_live=False)
    eng._skip_db = True
    eng._live_signal_scan = True
    eng._scan_from_date = "2026-12-07"
    calls = {"lake": 0, "db": 0}

    def fake_lake(date, strike, option_type, anchor_exp=None):
        calls["lake"] += 1
        return 123.0

    def fake_db(date, strike, option_type, for_exit=False):
        calls["db"] += 1
        return None

    eng._lakehouse_premium = fake_lake
    eng._db_premium = fake_db
    # Warmup bars: seedha None, zero queries
    assert eng._entry_premium("2026-12-04", 26000, 26000, "CE") is None
    assert eng._close_premium("2026-12-04", 26000, 26000, "CE") is None
    assert calls == {"lake": 0, "db": 0}, calls
    # Aaj: pehli lookup lake se, dusri (wahi contract) memo se
    assert eng._entry_premium("2026-12-07", 26000, 26000, "CE") == 123.0
    assert eng._entry_premium("2026-12-07", 26050, 26100, "CE") == 123.0
    assert eng._entry_premium("2026-12-07", 26010, 26000, "CE") == 123.0
    assert calls["lake"] == 2, calls   # 2 contracts, 2 lookups - 3 nahi


def test_scan_premium_nearest_expiry_fallback(monkeypatch):
    """bt_expiry (monthly 29th) par live chain miss ho to scan nearest
    WEEKLY expiry (8th) par real LTP try karta hai - NSE proxy chain me
    wahi hota hai. Bina iske saari entries no_real_option_premium se skip
    ho jati thin."""
    import core.services.contract_pricer as cp
    from core.services.backtest_engine import BacktestEngine
    eng = BacktestEngine(is_live=False)
    eng._skip_db = True
    eng._live_signal_scan = True
    eng._scan_from_date = "2026-12-07"
    eng._allow_live_premium = True
    eng.bt_symbol = "FINNIFTY"
    eng.bt_expiry = "2026-12-29"
    eng._lakehouse_premium = lambda *a, **k: None
    eng._db_premium = lambda *a, **k: None
    eng._live_contract_cached = lambda *a, **k: None
    eng._expiry_for_date = lambda d: "2026-12-08"
    from core.models.database import Database as _DBt
    monkeypatch.setattr(_DBt.get_instance(), "fetch_one", lambda q, p=None: None)
    seen = {}

    def fake_gcl(sym, contracts, expiry="", **k):
        seen["expiry"] = expiry
        return {(28600.0, "CE"): 609.7}

    monkeypatch.setattr(cp, "get_contract_ltps", fake_gcl)
    assert eng._entry_premium("2026-12-07", 28623, 28600, "CE") == 609.7
    # Weekly candidate pehle try hota hai, 2-day roll ke saath: bar-date
    # 07-Dec (Mon) par Tue 08-Dec 2 din ke andar hai -> skip -> 15-Dec.
    assert seen["expiry"] == "2026-12-15", seen


def test_scan_premium_chain_map_fallback(monkeypatch):
    """Engine expiry monthly (29th) ho to bhi scan NSE proxy chain ke
    nearest available expiry (weekly 8th) ka asli LTP use kare. Bina iske
    FINNIFTY par saari entries no_real_option_premium se skip hoti thin."""
    import core.services.free_data as fd
    from core.services.backtest_engine import BacktestEngine
    eng = BacktestEngine(is_live=False)
    eng._skip_db = True
    eng._live_signal_scan = True
    eng._scan_from_date = "2026-12-07"
    eng._allow_live_premium = True
    eng.bt_symbol = "FINNIFTY"
    eng.bt_expiry = "2026-12-29"
    eng._lakehouse_premium = lambda *a, **k: None
    eng._db_premium = lambda *a, **k: None
    eng._live_contract_cached = lambda *a, **k: None
    eng._expiry_for_date = lambda d: "2026-12-29"   # monthly == bt_expiry
    import core.services.contract_pricer as cp
    from core.models.database import Database as _DBt2
    monkeypatch.setattr(_DBt2.get_instance(), "fetch_one", lambda q, p=None: None)
    monkeypatch.setattr(cp, "get_contract_ltps", lambda *a, **k: {})
    monkeypatch.setattr(fd, "fetch_nse_option_chain",
                        lambda sym: {"2026-12-08": {28600.0: {"CE": 609.7,
                                                               "PE": 402.0}}})
    assert eng._entry_premium("2026-12-07", 28623, 28600, "CE") == 609.7
    assert eng._entry_premium("2026-12-07", 28623, 28600, "PE") == 402.0


def test_scan_live_miss_cached_per_contract(monkeypatch):
    """Ek contract ka live price poore scan run me sirf EK baar try hota hai.
    Pehle har date par wahi contract chain/pricer se dobara mangwaya jata
    tha (33 baar) - SENSEX scan 15s timeout ka bada hissa."""
    from core.services.backtest_engine import BacktestEngine
    import core.services.contract_pricer as cp
    import core.services.free_data as fd
    from core.models.database import Database as _DBt
    eng = BacktestEngine(is_live=False)
    eng._skip_db = True
    eng._live_signal_scan = True
    eng._scan_from_date = "2026-12-07"
    eng._allow_live_premium = True
    eng.bt_symbol = "SENSEX"
    eng.bt_expiry = "2026-12-10"
    eng._lakehouse_premium = lambda *a, **k: None
    eng._db_premium = lambda *a, **k: None
    calls = []

    def _no_live(*a, **k):
        calls.append(a)
        return None

    eng._live_contract_cached = _no_live
    eng._expiry_for_date = lambda d: "2026-12-10"
    monkeypatch.setattr(_DBt.get_instance(), "fetch_one", lambda q, p=None: None)
    monkeypatch.setattr(cp, "get_contract_ltps", lambda *a, **k: {})
    monkeypatch.setattr(fd, "fetch_nse_option_chain", lambda sym: {})
    for d in ("2026-12-07", "2026-12-04", "2026-12-03"):
        assert eng._scan_premium(d, 85000, "CE") is None
    assert len(calls) == 1, calls


def test_scan_premium_auto_selects_weekly_expiry(monkeypatch):
    """Expiry auto-select: saved monthly expiry (29th) par recorded print
    na mile to scan nearest WEEKLY expiry (2-day roll ke baad wala bada
    weekly, 15th) par asli print uthaye - koi hardcoded expiry demand
    nahi."""
    from core.services.backtest_engine import BacktestEngine
    eng = BacktestEngine(is_live=False)
    eng._skip_db = True
    eng._live_signal_scan = True
    eng._scan_from_date = "2026-12-07"
    eng._allow_live_premium = True
    eng.bt_symbol = "FINNIFTY"
    eng.bt_expiry = "2026-12-29"
    seen = []

    def fake_lake(date, strike, option_type, anchor_exp=None):
        seen.append(anchor_exp)
        return 555.0 if anchor_exp == "2026-12-15" else None

    eng._lakehouse_premium = fake_lake
    eng._db_premium = lambda *a, **k: None
    eng._live_contract_cached = lambda *a, **k: None
    from core.models.database import Database as _DBt3
    monkeypatch.setattr(_DBt3.get_instance(), "fetch_one", lambda q, p=None: None)
    assert eng._entry_premium("2026-12-07", 28623, 28600, "CE") == 555.0
    assert seen[0] is None and "2026-12-15" in seen, seen


def test_scan_premium_prev_close_proxy_last_resort(monkeypatch):
    """Saare real sources miss hon (Fyers token dead) to scan sirf signal
    detection ke liye pichle din ka DB close proxy use kare - warna
    indicator signal kabhi fire hi nahi hota tha."""
    import core.services.contract_pricer as cp
    import core.services.free_data as fd
    from core.models.database import Database
    from core.services.backtest_engine import BacktestEngine
    eng = BacktestEngine(is_live=False)
    eng._skip_db = True
    eng._live_signal_scan = True
    eng._scan_from_date = "2026-12-07"
    eng._allow_live_premium = True
    eng.bt_symbol = "NIFTY"
    eng.bt_expiry = "2026-12-08"
    eng._lakehouse_premium = lambda *a, **k: None
    eng._db_premium = lambda *a, **k: None
    eng._live_contract_cached = lambda *a, **k: None
    eng._expiry_for_date = lambda d: "2026-12-08"
    monkeypatch.setattr(cp, "get_contract_ltps", lambda *a, **k: {})
    monkeypatch.setattr(fd, "fetch_nse_option_chain", lambda sym: {})
    db = Database.get_instance()
    monkeypatch.setattr(db, "fetch_one",
                        lambda q, p=None: {"close_price": 137.5})
    assert eng._entry_premium("2026-12-07", 25750, 25750, "CE") == 137.5


def test_intraday_signal_detects_still_open_today_entry(monkeypatch):
    """ROOT BUG: aaj ki entry engine me banti hai par position open rehne
    par closed trade_list me nahi aati thi -> scan hamesha "no signal"
    bolta tha aur paper trade kabhi lagta hi nahi tha. Recorded open
    entry ab signal mani jayegi."""
    import core.services.auto_paper as ap
    import core.services.contract_pricer as cp
    import core.services.free_data as fd
    from core.services.backtest_engine import BacktestEngine

    def _bars():
        out = []
        # Kal (2026-12-04): girta hua trend 25200 -> 25000
        px = 25200.0
        for i in range(75):
            c = px - i * 2.7
            out.append({'trade_date': '2026-12-04', 'bar_time': f"{9+i//12:02d}:{(15+i*5)%60:02d}",
                        'open_price': c + 2, 'high_price': c + 3, 'low_price': c - 3,
                        'close_price': c, 'volume': 0})
        # Aaj (2026-12-07): uthta hua trend 25000 -> 25350
        for i in range(60):
            c = 25000.0 + i * 6.0
            out.append({'trade_date': '2026-12-07', 'bar_time': f"{9+i//12:02d}:{(15+i*5)%60:02d}",
                        'open_price': c - 2, 'high_price': c + 3, 'low_price': c - 3,
                        'close_price': c, 'volume': 0})
        return out

    bars = _bars()
    monkeypatch.setattr(ap, "_fetch_live_bars",
                        lambda sym, tf, today, cache=None: [dict(b) for b in bars])
    monkeypatch.setattr(ap, "_ensure_option_subscriptions", lambda *a, **k: None)
    monkeypatch.setattr(BacktestEngine, "_lakehouse_premium", lambda self, *a, **k: None)
    monkeypatch.setattr(BacktestEngine, "_db_premium", lambda self, *a, **k: None)
    monkeypatch.setattr(cp, "get_contract_ltps", lambda *a, **k: {})
    monkeypatch.setattr(fd, "fetch_nse_option_chain", lambda sym: {})
    s = {"id": 999003, "name": "t-scan-open", "symbol": "NIFTY", "timeframe": "5m",
         "advanced_options": json.dumps(
             {"trade_mode": "intraday", "timeframe": "5m", "entry_time": "09:35",
              "exit_time": "15:15", "expiry_date": "2026-12-08"}),
         "indicators": json.dumps([{"id": "supertrend", "params": {"period": 10, "multiplier": 3}}]),
         "legs": json.dumps([{"option_type": "CE", "transaction": "buy", "lots": 1,
                              "strike_selection": "atm", "otm_distance": 0,
                              "expiry": "weekly", "expiry_date": "2026-12-08"}]),
         "entry_conditions": "[]", "exit_conditions": "[]",
         "risk_management": json.dumps({"daily_stop_loss": 50, "daily_take_profit": 80,
                                        "sl_unit": "pt", "tp_unit": "pt",
                                        "max_trades_per_day": 5})}
    fired, why, strike, price = ap._intraday_signal(999003, s, "2026-12-07", timeframe="5m")
    assert fired, why
    assert float(price or 0) > 0, (strike, price, why)


def test_fetch_live_bars_merges_fresh_builder_today(monkeypatch):
    """ROOT BUG: deploy restart ke baad builder ke paas sirf aaj ke kuch
    bars hote the (<25) - purana code unhe discard karke sirf kal tak ki
    scanner history deta tha, isliye engine ko aaj ke bars hi nahi milte
    the (entry_attempts_today=0). Ab fresh builder bars history ke SAATH
    merge hote hain."""
    import core.services.auto_paper as ap
    import core.services.live_candle_builder as lcb
    import core.services.intraday_cache as icache
    from core.services.scanner import OptionScanner

    def _bar(d, t, c):
        return {"trade_date": d, "bar_time": t, "open_price": c,
                "high_price": c + 5, "low_price": c - 5, "close_price": c, "volume": 0}

    hist = [_bar("2026-12-04", f"{9+i//12:02d}:{(15+i*5)%60:02d}", 25600.0 + i)
            for i in range(30)]
    fresh = [_bar("2026-12-07", "09:15", 25770.0), _bar("2026-12-07", "09:20", 25775.0),
             _bar("2026-12-07", "09:35", 25776.1)]
    monkeypatch.setattr(lcb, "get_bars", lambda sym, tf, max_bars=120: list(fresh))
    monkeypatch.setattr(icache, "get_cached_bars", lambda *a, **k: [])
    monkeypatch.setattr(OptionScanner, "_fetch_intraday_bars",
                        lambda self, sym, tf: list(hist))
    _saved_ic = ap._INTRA_CACHE.pop(("NIFTY", "5m"), None)
    try:
        out = ap._fetch_live_bars_uncached("NIFTY", "5m", "2026-12-07")
    finally:
        if _saved_ic is not None:
            ap._INTRA_CACHE[("NIFTY", "5m")] = _saved_ic
    keys = [(b["trade_date"], b["bar_time"][:5]) for b in out]
    assert ("2026-12-07", "09:35") in keys, keys[-5:]
    assert ("2026-12-04", "09:15") in keys
    assert keys == sorted(keys)
    assert len(keys) == len(set(keys)) == 33


def test_builder_get_bars_merges_persisted_after_restart(monkeypatch):
    """Restart ke baad memory me sirf 1-2 bars hote hain; persisted (DB)
    subah ke bars merge hone chahiye warna engine ko aaj ka signal dikhta
    hi nahi tha (entry_attempts_today=0)."""
    import core.services.live_candle_builder as lcb

    def _bar(d, t, c):
        return {"trade_date": d, "bar_time": t, "open_price": c,
                "high_price": c + 5, "low_price": c - 5, "close_price": c,
                "volume": 0, "_bs": 0}

    persisted = [_bar("2026-12-04", "14:55", 25680.0),
                 _bar("2026-12-07", "09:35", 25776.0)]
    memory = [_bar("2026-12-07", "13:45", 25740.0),
              _bar("2026-12-07", "09:35", 25780.0)]   # duplicate key, memory jeete
    monkeypatch.setattr(lcb, "_load_persisted", lambda sym, tf: list(persisted))
    monkeypatch.setitem(lcb._BARS, ("NIFTY", "5m"), list(memory))
    out = lcb.get_bars("NIFTY", "5m", max_bars=120)
    keys = [(b["trade_date"], b["bar_time"][:5]) for b in out]
    assert ("2026-12-07", "09:35") in keys, keys
    assert ("2026-12-04", "14:55") in keys
    assert ("2026-12-07", "13:45") in keys
    _dup = [b for b in out if b["bar_time"][:5] == "09:35"]
    assert _dup and _dup[0]["close_price"] == 25780.0   # memory wins


def test_close_position_loss_not_tagged_target():
    """Target tagging sacchai: net loss par exit ko "target" NAHI dikhana
    (slippage/charges ke baad entry se neeche nikle to exit_loss)."""
    from core.services.backtest_engine import BacktestEngine
    eng = BacktestEngine(is_live=False)
    eng._skip_db = True
    entry = {"strike": "25750", "price": 201.0, "quantity": 50,
             "costs": {"total": 10.0}, "total_cost": 201.0 * 50 + 10.0,
             "spot": 25750.0,
             "legs": [{"option_type": "CE", "strike": 25750, "type": "buy", "lots": 1}]}
    exits = []
    eng._close_position([], exits, entry, 196.0, "target", "2026-12-07", 50, "buy",
                        trigger="TP@226.45")
    assert exits[-1]["pnl"] < 0, exits
    assert exits[-1]["reason"] == "exit_loss", exits
    assert exits[-1]["exit_status"] == "exit_loss", exits
    exits2 = []
    eng._close_position([], exits2, entry, 230.0, "target", "2026-12-07", 50, "buy")
    assert exits2[-1]["pnl"] > 0 and exits2[-1]["reason"] == "target", exits2


def test_engine_post_sl_fresh_setup_block():
    """SL hit ke baad same day dobara entry tabhi jab setup reset hokar
    naya signal bane (sustained condition par turant re-entry BLOCK)."""
    from core.services.backtest_engine import BacktestEngine

    def _bar(d, t, c):
        return {"trade_date": d, "bar_time": t, "open_price": c - 2,
                "high_price": c + 3, "low_price": c - 3, "close_price": c, "volume": 0}

    bars = []
    px = 25200.0
    for i in range(40):
        c = px - i * 3.0
        bars.append(_bar("2026-12-04", f"{9+i//12:02d}:{(15+i*5)%60:02d}", c))
    for i in range(70):
        c = 25080.0 + i * 5.0
        bars.append(_bar("2026-12-07", f"{9+i//12:02d}:{(15+i*5)%60:02d}", c))
    eng = BacktestEngine(is_live=False)
    eng._skip_db = True

    def _prem(date, spot, strike, opt, anchor_exp=None):
        # 11:00 wale bar par premium crash -> SL hit; baaki sab 100.
        return 40.0 if str(getattr(eng, "_cur_bar_time", ""))[:5] == "11:00" else 100.0

    eng._entry_premium = lambda date, spot, strike, opt: _prem(date, spot, strike, opt)
    eng._close_premium = lambda date, spot, strike, opt, anchor_exp=None: _prem(
        date, spot, strike, opt, anchor_exp)
    _orig_enter = eng._enter_single
    calls = []

    def _spy(date, spot, symbol, leg, ss, dt_, od):
        calls.append((str(date)[:10], str(getattr(eng, "_cur_bar_time", ""))[:5]))
        return _orig_enter(date, spot, symbol, leg, ss, dt_, od)

    eng._enter_single = _spy
    inds = [{"id": "supertrend", "params": {"period": 10, "multiplier": 3}}]
    legs = [{"option_type": "CE", "transaction": "buy", "lots": 1,
             "strike_selection": "atm", "otm_distance": 0, "expiry": "weekly"}]
    adv = {"trade_mode": "intraday", "timeframe": "5m", "entry_time": "09:35",
           "exit_time": "15:15"}
    risk = {"daily_stop_loss": 50, "daily_take_profit": 80, "sl_unit": "pt",
            "tp_unit": "pt", "max_trades_per_day": 5}
    res = eng.run(bars, "NIFTY", bars[0]["trade_date"], "2026-12-07",
                  inds, [], [], legs, adv, risk, is_live=False)
    today_calls = [c for c in calls if c[0] == "2026-12-07"]
    # SL 11:00 par hit hota hai; uske baad turant re-entry BLOCK hai -
    # agli entry sirf fresh reset (condition False -> True) ke baad aati hai.
    def _mins(t):
        h, m = t.split(":")
        return int(h) * 60 + int(m)
    assert today_calls and _mins(today_calls[0][1]) < _mins("11:00"), today_calls
    assert all(_mins(c[1]) >= _mins("12:00") for c in today_calls[1:]), today_calls


def test_validate_drawdown_cumulative_curve():
    """Cumulative-PnL equity curve par validator ka DD ~100% fake nahi
    hona chahiye (calc=100.24 shown=0.25 mismatch bug)."""
    from routes.strategy_builder import _validate_result
    m = {"total_trades": 0, "winning_trades": 0, "net_pnl": -10024.0,
         "win_rate": 0.0, "avg_win": 0.0, "avg_loss": 0.0, "expectancy": 0.0,
         "max_drawdown": 1.0024, "equity_curve": [-5000.0, -10024.0]}
    v = _validate_result(m, {}, [])
    assert "drawdown reconcile" in (v.get("passed") or []), v
    assert not any("drawdown mismatch" in f for f in (v.get("failed") or [])), v


def test_scan_proxy_nearest_strike_when_exact_missing(monkeypatch):
    """Exact strike ka DB print na ho to nearest strike ka close proxy
    (sirf signal detection) - warna entries no_real_option_premium se skip
    ho jati thin."""
    from core.models.database import Database
    from core.services.backtest_engine import BacktestEngine
    eng = BacktestEngine(is_live=False)
    eng._skip_db = True
    eng._live_signal_scan = True
    eng._scan_from_date = "2026-12-08"
    eng._allow_live_premium = False
    eng.bt_symbol = "NIFTY"
    eng.bt_expiry = "2026-12-15"
    eng._lakehouse_premium = lambda *a, **k: None
    eng._db_premium = lambda *a, **k: None

    def _fetch(q, p=None):
        if "ABS(strike_price-?)" in q:
            return {"close_price": 111.0}
        return None   # exact strike ka koi print nahi

    monkeypatch.setattr(Database.get_instance(), "fetch_one", _fetch)
    assert eng._entry_premium("2026-12-08", 25850, 25850, "PE") == 111.0


def test_nearest_weekly_expiry_two_day_roll():
    """2-day roll: expiry bar-date ke 2 din ke andar ho to next weekly."""
    from core.services.backtest_engine import BacktestEngine
    eng = BacktestEngine(is_live=False)
    eng.bt_symbol = "FINNIFTY"
    # Mon 07-Dec: Tue 08-Dec ek din door -> roll -> 15-Dec
    assert eng._nearest_weekly_expiry("2026-12-07") == "2026-12-15"
    # Sat 05-Dec: Tue 08-Dec teen din door -> wahi
    assert eng._nearest_weekly_expiry("2026-12-05") == "2026-12-08"
    # SENSEX (Thu): Mon 07-Dec -> Thu 10-Dec (3 din door) wahi
    eng.bt_symbol = "SENSEX"
    assert eng._nearest_weekly_expiry("2026-12-07") == "2026-12-10"
    # Tue 08-Dec: Thu 10-Dec do din door -> roll -> 17-Dec
    assert eng._nearest_weekly_expiry("2026-12-08") == "2026-12-17"


def test_chain_expiries_fallback_latest_date(monkeypatch):
    """Aaj ka bhavcopy publish nahi hua ho to expiries khaali nahi hoti -
    latest available date ke expiries milte hain (UI select atak nahi
    hota)."""
    import routes.option_chain as oc

    class FakeBhav:
        def get_expiries(self, sym, date):
            return ["2026-12-08", "2026-12-29"] if date == "2026-12-04" else []

        def get_dates(self, sym):
            return ["2026-12-04", "2026-12-03"]

    monkeypatch.setattr(oc, "BhavcopyModel", FakeBhav)
    assert oc.get_expiries("FINNIFTY", "2026-12-04") == {
        "expiries": ["2026-12-08", "2026-12-29"]}
    assert oc.get_expiries("FINNIFTY", "2026-12-07") == {
        "expiries": ["2026-12-08", "2026-12-29"]}
