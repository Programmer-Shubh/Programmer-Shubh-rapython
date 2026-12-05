"""One-off: grid se best honest intraday SELL strategies ko prod DB me save.
Sirf wahi results attach karte hain jo asli backtest se aaye (no fabrication).
"""
import json
import sys
import urllib.request

BASE = "https://ratrade-iwi2.onrender.com/api"


def post(path, payload):
    req = urllib.request.Request(
        BASE + path, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=180) as r:
        return json.loads(r.read().decode())


def get(path):
    with urllib.request.urlopen(BASE + path, timeout=60) as r:
        return json.loads(r.read().decode())


def pick(rows):
    best = {}
    for r in rows:
        m = r.get("result", {}).get("metrics") or {}
        tr = int(m.get("total_trades") or 0)
        wr = float(m.get("win_rate") or 0)
        net = float(m.get("net_pnl") or 0)
        if tr < 10 or wr < 50 or net <= 0 or r.get("error"):
            continue
        sym = r["symbol"]
        score = (wr, net)
        if sym not in best or score > best[sym][0]:
            best[sym] = (score, r)
    return best


if __name__ == "__main__":
    rows = []
    for fp in sys.argv[1:]:
        try:
            rows += json.load(open(fp, "r", encoding="utf-8"))
        except Exception as e:
            print("skip", fp, e, flush=True)
    _existing = get("/strategies/list") or {}
    print("existing:", [s.get("name") for s in (_existing.get("strategies") or [])], flush=True)
    best = pick(rows)
    if not best:
        print("Koi config profit+winrate criteria par nahi gaya — kuch save nahi kiya.")
        sys.exit(0)
    for sym, (_, r) in best.items():
        m = r["result"]["metrics"]
        p = r["payload"]
        name = f"Intraday {sym} Option SELL — 5m (BT {int(m['win_rate'])}% / ₹{int(m['net_pnl']):,})"
        body = {
            "name": name,
            "symbol": sym,
            "start_date": p["start_date"],
            "end_date": p["end_date"],
            "timeframe": "5m",
            "description": (
                f"Historical 5m backtest ({p['start_date']}→{p['end_date']}): "
                f"{m['total_trades']} trades, win {m['win_rate']}%, net ₹{round(m['net_pnl']):,}, "
                f"max DD {m.get('max_drawdown', 0)}%. "
                "Analytical setup only — SEBI non-advisory; past results guarantee nahi. "
                "Paper trial chhote size se karein."
            ),
            "indicators": p["indicators"],
            "entry_conditions": [], "exit_conditions": [],
            "legs": p["legs"],
            "advanced_options": p["advanced"],
            "risk_management": p["risk"],
            "status": "active",  # user ne paper trade lagana hai - active rakho
            "last_backtest": r["result"],
        }
        resp = post("/strategies/save", body)
        print(json.dumps({"saved": sym, "name": name, "resp": resp},
                         ensure_ascii=False), flush=True)
