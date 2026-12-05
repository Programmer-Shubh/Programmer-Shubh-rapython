import json
import time
import urllib.request

BASE = "https://ratrade-iwi2.onrender.com/api/backtest"
body = json.dumps({
    "symbol": "SENSEX", "symbols": ["SENSEX"],
    "start_date": "2026-10-01", "end_date": "2026-11-25",
    "indicators": [{"id": "supertrend", "params": {"period": 10, "multiplier": 3}}],
    "legs": [{"option_type": "CE", "transaction": "sell", "lots": 1,
              "strike_selection": "atm", "expiry": "monthly"}],
    "advanced": {"timeframe": "1d", "trade_mode": "intraday"},
    "risk": {"daily_stop_loss": 20, "daily_take_profit": 25,
             "sl_unit": "pt", "tp_unit": "pt", "max_trades_per_day": 5},
}).encode()
req = urllib.request.Request(BASE + "/run-async", data=body,
                             headers={"Content-Type": "application/json"}, method="POST")
job = json.loads(urllib.request.urlopen(req, timeout=60).read())["job_id"]
for _ in range(60):
    time.sleep(4)
    r = json.loads(urllib.request.urlopen(BASE + "/result/" + job, timeout=60).read())
    if r.get("status") in ("done", "error"):
        break
res = (r.get("result") or {})
print("FINAL POLL:", {k: v for k, v in r.items() if k not in ("result",)})
print(json.dumps({
    "error": res.get("error") or r.get("error"),
    "data_routing": res.get("data_routing"),
    "diagnostics_summary": (res.get("diagnostics") or {}).get("summary"),
    "risk_warning": (res.get("diagnostics") or {}).get("risk_warning"),
    "symbol_sources": (res.get("diagnostics") or {}).get("symbol_sources"),
    "note": (res.get("note") or "")[:400],
}, indent=1, ensure_ascii=False))
