"""One-off: BANKNIFTY intraday SELL-leg grid on prod (real data only)."""
import json
import sys
import time
import urllib.request

sys.path.insert(0, "scripts")
from _find_sell_strategies import legs_for, IND  # noqa: E402

BASE = "https://ratrade-iwi2.onrender.com/api/backtest"


def post(path, payload):
    req = urllib.request.Request(BASE + path, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read().decode())


def get(path):
    with urllib.request.urlopen(BASE + path, timeout=60) as r:
        return json.loads(r.read().decode())


def run(payload, wait=300):
    j = post("/run-async", payload)
    job = j.get("job_id") or j.get("jobId")
    if not job:
        return j
    t0 = time.time()
    while time.time() - t0 < wait:
        time.sleep(4)
        r = get("/result/" + str(job))
        if r.get("status") in ("done", "error"):
            return r.get("result") or {"error": r.get("error")}
    return {"error": "timeout"}


if __name__ == "__main__":
    out = []
    for kind in ("sell_pe_atm", "sell_pe_otm2", "sell_ce_atm", "sell_ce_otm2"):
        payload = {
            "symbol": "BANKNIFTY", "symbols": ["BANKNIFTY"],
            "start_date": "2026-10-01", "end_date": "2026-11-25",
            "indicators": IND, "legs": legs_for(kind),
            "advanced": {"timeframe": "5m", "trade_mode": "intraday"},
            "risk": {"daily_stop_loss": 20, "daily_take_profit": 25,
                     "sl_unit": "pt", "tp_unit": "pt", "max_trades_per_day": 5},
        }
        print("RUN BANKNIFTY", kind, flush=True)
        res = run(payload)
        m = res.get("metrics") or {}
        row = {"symbol": "BANKNIFTY", "kind": kind, "error": res.get("error"),
               "trades": m.get("total_trades", 0), "win_rate": m.get("win_rate", 0),
               "net_pnl": m.get("net_pnl", 0), "max_dd": m.get("max_drawdown", 0),
               "payload": payload, "result": res}
        print(json.dumps({k: row[k] for k in ("kind", "error", "trades", "win_rate", "net_pnl")},
                         ensure_ascii=False), flush=True)
        if not row["error"]:
            out.append(row)
        json.dump(out, open(sys.argv[1], "w", encoding="utf-8"), indent=1, ensure_ascii=False)
