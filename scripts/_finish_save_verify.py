"""One-off finisher: wait for deploy -> save best SELL strategies -> verify
saved BT attach, /parity and forced paper trade (real prod data only)."""
import json
import sys
import time
import urllib.request

sys.path.insert(0, "scripts")
from _save_sell_strategies import pick  # noqa: E402

BASE = "https://ratrade-iwi2.onrender.com/api"
WANT_COMMIT = "3bd410c"


def req(path, method="GET", payload=None, timeout=180):
    data = json.dumps(payload).encode() if payload is not None else None
    r = urllib.request.Request(BASE + path, data=data, method=method,
                               headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(r, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def wait_deploy():
    for i in range(30):
        try:
            j = req("/version", timeout=30)
            c = str(j.get("commit") or "")[:7]
            print("deploy", i, c, flush=True)
            if c.startswith(WANT_COMMIT):
                return True
        except Exception as e:
            print("deploy err", i, type(e).__name__, flush=True)
        time.sleep(10)
    return False


if __name__ == "__main__":
    if not wait_deploy():
        print("DEPLOY TIMEOUT - save skip", flush=True)
        sys.exit(1)

    rows = []
    for fp in ("scripts/_sell_grid.json", "scripts/_banknifty_grid.json"):
        rows += json.load(open(fp, "r", encoding="utf-8"))
    best = pick(rows)
    print("best:", {k: (v[1]["kind"], v[1]["win_rate"], round(v[1]["net_pnl"]))
                    for k, v in best.items()}, flush=True)

    out = {"saved": {}, "verify": {}}
    for sym, (_, r) in best.items():
        m, p = r["result"]["metrics"], r["payload"]
        name = (f"Intraday {sym} Option SELL - 5m "
                f"(BT {int(m['win_rate'])}pc / Rs {int(m['net_pnl']):,})")
        body = {
            "name": name, "symbol": sym,
            "start_date": p["start_date"], "end_date": p["end_date"],
            "timeframe": "5m",
            "description": (
                f"Historical 5m backtest {p['start_date']}..{p['end_date']}: "
                f"{m['total_trades']} trades, win {m['win_rate']}%, "
                f"net Rs {round(m['net_pnl']):,}, max DD {m.get('max_drawdown', 0)}%. "
                "Analytical only - SEBI non-advisory; no guarantee. "
                "Naked short PE = unlimited downside risk; hedge/size carefully."
            ),
            "indicators": p["indicators"], "entry_conditions": [],
            "exit_conditions": [], "legs": p["legs"],
            "advanced_options": p["advanced"], "risk_management": p["risk"],
            "status": "active", "last_backtest": r["result"],
        }
        sv = req("/strategies/save", "POST", body)
        out["saved"][sym] = sv
        print("saved", sym, sv, flush=True)

    lst = req("/strategies/list") or {}
    ids = {}
    for s in lst.get("strategies") or []:
        ids[s.get("name")] = s.get("id")
    print("strategy ids:", ids, flush=True)

    for sym, sv in out["saved"].items():
        sid = sv.get("id")
        if not sid:
            continue
        v = {}
        for label, path, method, body in (
            ("strategy", f"/strategies/{sid}", "GET", None),
            ("parity", f"/strategies/{sid}/parity", "GET", None),
            ("paper_forced", f"/strategies/{sid}/paper-trade", "POST", {"force": True}),
        ):
            try:
                j = req(path, method, body, timeout=180)
                if label == "strategy":
                    j = {"name": j.get("name"), "status": j.get("status"),
                         "has_saved_bt": bool(j.get("last_backtest")),
                         "trades": len(j.get("last_backtest", {}).get("trade_list") or [])}
                v[label] = j
            except Exception as e:
                v[label] = {"error": str(e)[:180]}
        out["verify"][sym] = v
        print("verify", sym, json.dumps(v, ensure_ascii=False)[:1200], flush=True)

    try:
        out["open_trades"] = req("/trades/open")
    except Exception as e:
        out["open_trades"] = {"error": str(e)}
    json.dump(out, open("scripts/_save_verify_out.json", "w", encoding="utf-8"),
              indent=1, ensure_ascii=False)
    print("DONE", flush=True)
