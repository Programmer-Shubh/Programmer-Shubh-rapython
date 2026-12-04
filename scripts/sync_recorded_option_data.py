#!/usr/bin/env python
"""Download + persist REAL recorded market/option data for faster offline
backtests. No synthetic/fake fills. Honest no-data remains no-data.

Usage:
  python -m scripts.sync_recorded_option_data
  python scripts/sync_recorded_option_data.py

Stores:
- option_ticks (real `nse_bhavcopy` + purge fabricated + `fyers_ws` if present)
- data/lakehouse/option_ticks parquet (compacted; ignored by git, persist on disk)
- intraday_bars (underlying spot/index 1m/5m/15m when provider returns bars)
- intraday_option_candles (Fyers historical 5m spot + ATM±2 CE/PE when Fyers linked)
- bhavcopy_data (`nsefin` F&O bhavcopy when network reachable)

Render note: ephemeral FS -> set DATABASE_URL Postgres; committing this script
does NOT commit DB/parquet; run once in Render shell after redeploy, or let
`intraday_option_store.start_background()` run post-15:45 daily.
"""
import sys
import os
import json
import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

SYMBOLS = ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX")
TFS = ("1m", "5m", "15m")


def _report(db):
    out = {}
    for t in ("option_ticks", "intraday_bars", "intraday_option_candles", "bhavcopy_data"):
        try:
            out[t] = int(db.fetch_one(f"SELECT COUNT(*) c FROM {t}").get("c") or 0)
        except Exception as e:
            out[t] = f"err {e}"[:80]
    try:
        from core.services.option_lakehouse import OPTION_TICKS_ROOT
        out["lakehouse_root"] = OPTION_TICKS_ROOT
    except Exception:
        pass
    return out


def main():
    from core.models.database import Database
    from core.services.contract_pricer import _fyers_auth

    db = Database.get_instance()
    db.init_schema()
    print("[sync] start", datetime.datetime.now().isoformat(), flush=True)

    # Real NSE bhavcopy F&O ingestion (best effort; no synthetic).
    try:
        from core.services.nsefin_bhav import backfill_fno
        total = 0
        for _ in range(3):
            total += int(backfill_fno(days=90, per_run=10) or 0)
        print("[sync] nsefin_bhav backfill_fno +", total, flush=True)
    except Exception as e:
        print("[sync] nsefin_bhav unavailable:", str(e)[:120], flush=True)

    try:
        from core.services.nse_option_sync import auto_seed_if_empty
        print("[sync] nse_option_sync auto_seed_if_empty", auto_seed_if_empty(), flush=True)
    except Exception as e:
        print("[sync] nse_option_sync unavailable:", str(e)[:120], flush=True)

    # Recorded option_ticks from REAL bhavcopy; remove any fabricated sources.
    try:
        from core.services.tick_recorder import purge_fabricated_ticks, backfill_from_bhavcopy
        removed = purge_fabricated_ticks()
        n = backfill_from_bhavcopy(days=90)
        print("[sync] option_ticks purged", removed, "backfilled", n, flush=True)
    except Exception as e:
        print("[sync] option_ticks backfill failed:", str(e)[:120], flush=True)

    # Underlying spot/index intraday bars (real provider; no synthetic).
    try:
        from core.services.scanner import OptionScanner
        from core.services.intraday_cache import store_bars
        sc = OptionScanner()
        end = datetime.date.today().strftime("%Y-%m-%d")
        for sym in SYMBOLS:
            for tf in TFS:
                try:
                    bars = sc._fetch_intraday_bars(sym, tf) or []
                    if bars:
                        store_bars(sym, tf, bars)
                        print("[sync] intraday_bars", sym, tf, len(bars), flush=True)
                    else:
                        print("[sync] intraday_bars", sym, tf, "no real bars", flush=True)
                except Exception as e:
                    print("[sync] intraday_bars", sym, tf, "err", str(e)[:80], flush=True)
    except Exception as e:
        print("[sync] underlying intraday unavailable:", str(e)[:120], flush=True)

    # Persistent 30-day 5m spot + ATM±2 CE/PE option store (Fyers linked).
    app_id, token = _fyers_auth()
    if app_id and token:
        try:
            from core.services.intraday_option_store import sync_symbol, prune
            for sym in SYMBOLS:
                print("[sync] intraday_option_candles", sym,
                      sync_symbol(sym, days=30, max_contracts=10), flush=True)
            prune(30)
        except Exception as e:
            print("[sync] intraday_option_candles failed:", str(e)[:120], flush=True)
    else:
        print("[sync] Fyers not linked locally; skipping live 5m option download "
              "(existing recorded data + NSE bhavcopy still used; no fake)", flush=True)

    # Compact recorded parquet ticks (saved on disk; not committed to git).
    try:
        from core.services.option_lakehouse import compact_lakehouse
        print("[sync] lakehouse compact", json.dumps(compact_lakehouse(), default=str)[:400], flush=True)
    except Exception as e:
        print("[sync] lakehouse compact failed:", str(e)[:120], flush=True)

    print("[sync] done", json.dumps(_report(db), default=str), flush=True)
    print("[sync] NOTE: data/*.db + data/lakehouse are persistent on disk but "
          "gitignored; Render needs DATABASE_URL + runtime sync, not git data.", flush=True)


if __name__ == "__main__":
    main()
