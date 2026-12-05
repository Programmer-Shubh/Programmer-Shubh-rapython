"""One-off: prod par intraday NIFTY/BANKNIFTY SELL-leg grid backtest.
Sirf REAL data; koi fabricated result nahi. Best configs ko JSON me likho.
"""
import json
import sys
import time
import urllib.request

BASE = "https://ratrade-iwi2.onrender.com/api/backtest"
IND = [{"id": "supertrend", "params": {"period": 10, "multiplier": 3}}]
START, END = "2026-10-01", "2026-11-25"


def _post(path, payload):
    req = urllib.request.Request(
        BASE + path, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read().decode())


def _get(path):
    with urllib.request.urlopen(BASE + path, timeout=60) as r:
        return json.loads(r.read().decode())


def run(payload, wait=300):
    j = _post("/run-async", payload)
    job = j.get("job_id") or j.get("jobId") or j.get("id")
    if not job:
        return j
    t0 = time.time()
    while time.time() - t0 < wait:
        time.sleep(4)
        r = _get("/result/" + str(job))
        if r.get("status") == "done":
            return r.get("result") or {}
        if r.get("status") == "error":
            return {"error": r.get("error")}
    return {"error": "timeout"}


def legs_for(kind):
    mk = lambda ot, tx, s, d: {"option_type": ot, "transaction": tx,
                               "strike_selection": s, "otm_distance": d,
                               "lots": 1, "expiry": "weekly"}
    return {
        "sell_ce_atm": [mk("CE", "sell", "atm", 0)],
        "sell_pe_atm": [mk("PE", "sell", "atm", 0)],
        "sell_ce_otm2": [mk("CE", "sell", "otm", 2)],
        "sell_pe_otm2": [mk("PE", "sell", "otm", 2)],
        "bear_call_spread": [mk("CE", "sell", "otm", 2), mk("CE", "buy", "otm", 5)],
        "bull_put_spread": [mk("PE", "sell", "otm", 2), mk("PE", "buy", "otm", 5)],
    }[kind]


if __name__ == "__main__":
    out = json.load(open(sys.argv[1], "r", encoding="utf-8")) if len(sys.argv) > 2 else []
    done = {(r.get("symbol"), r.get("kind")) for r in out}
    for sym in ("NIFTY", "BANKNIFTY"):
        for kind in ("sell_ce_atm", "sell_pe_atm", "sell_ce_otm2",
                     "sell_pe_otm2", "bear_call_spread", "bull_put_spread"):
            if (sym, kind) in done:
                print("SKIP", sym, kind, flush=True)
                continue
            payload = {
                "symbol": sym, "symbols": [sym],
                "start_date": START, "end_date": END,
                "indicators": IND,
                "legs": legs_for(kind),
                "advanced": {"timeframe": "5m", "trade_mode": "intraday"},
                "risk": {"daily_stop_loss": 20, "daily_take_profit": 25,
                         "sl_unit": "pt", "tp_unit": "pt",
                         "max_trades_per_day": 5},
            }
            print("RUN", sym, kind, flush=True)
            res = run(payload)
            m = res.get("metrics") or {}
            row = {
                "symbol": sym, "kind": kind, "error": res.get("error"),
                "trades": m.get("total_trades", 0),
                "win_rate": m.get("win_rate", 0),
                "net_pnl": m.get("net_pnl", 0),
                "total_return": m.get("total_return", 0),
                "max_dd": m.get("max_drawdown", 0),
                "profit_factor": m.get("profit_factor", 0),
                "payload": payload,
                "result": res,
            }
            out.append(row)
            print(json.dumps({k: row[k] for k in ("symbol", "kind", "error", "trades",
                                                  "win_rate", "net_pnl", "max_dd")},
                             ensure_ascii=False), flush=True)
            if not row["error"]:
                out.append(row)
            json.dump(out, open(sys.argv[1], "w", encoding="utf-8"),
                      indent=1, ensure_ascii=False)
