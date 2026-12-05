import sys, os, json, datetime as dt
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from core.services.scanner import OptionScanner
from core.services.backtest_engine import BacktestEngine
from utils.helpers import drop_forming_bars

today = (dt.datetime.utcnow() + dt.timedelta(hours=5, minutes=30)).strftime('%Y-%m-%d')
print("today:", today)

# Production-like config: NIFTY BUY CE ATM, SuperTrend, 5m intraday
sym = 'NIFTY'
bars = OptionScanner()._fetch_intraday_bars(sym, '5m')
print("raw bars:", len(bars) if bars else 0)
if bars:
    print("first bar date:", bars[0].get('trade_date'), "last bar date:", bars[-1].get('trade_date'))
    print("last bar:", bars[-1])
bars = drop_forming_bars(bars, '5m')
print("after drop forming:", len(bars))
today_bars = [b for b in bars if str(b.get('trade_date'))[:10] == today]
print("today bars:", len(today_bars))

inds = [{"id": "supertrend", "params": {"period": 10, "multiplier": 3}}]
legs = [{"option_type": "CE", "transaction": "buy", "strike_selection": "atm", "otm_distance": 0, "lots": 1, "expiry": "weekly"}]
adv = {"trade_mode": "intraday", "timeframe": "5m", "entry_time": "09:35", "exit_time": "15:15"}
risk = {"max_trades_per_day": 5, "daily_stop_loss": 50, "daily_take_profit": 120, "sl_unit": "pt", "tp_unit": "pt"}
eng = BacktestEngine(is_live=False)
eng._allow_live_premium = True  # paper signal path flag
res = eng.run(bars[-120:], sym, today, today, inds, [], [], legs, adv, risk, is_live=False)
tl = res.get('trade_list') or []
tl2 = (res.get('metrics') or {}).get('trade_list') or []
print("engine trades (top):", len(tl), "metrics.trade_list:", len(tl2))
tl = tl or tl2
for t in tl[:5]:
    print("  ", t.get('entry_date'), t.get('entry_time'), t.get('option_type'), t.get('transaction'), t.get('entry_price'))
diag = res.get('diagnostics') or {}
print("res keys:", list(res.keys()))
m = res.get('metrics') or {}
print("metrics total_trades:", m.get('total_trades'))
print("metrics keys:", list(m.keys())[:30])
print("realism:", json.dumps(m.get('realism') or {}, default=str)[:800])
print("diagnostics keys:", list(diag.keys())[:20])
print("signals_generated:", diag.get('signals_generated'), "signals_buy:", diag.get('signals_buy'), "signals_sell:", diag.get('signals_sell'))
print("rejected:", json.dumps(diag.get('rejected') or {}, default=str)[:500])
print("error:", res.get('error'))
print("success:", res.get('success'))
# Check the ST values calculated
pre = res.get('precomputed') or {}
print("precomputed keys:", list(pre.keys())[:10])
