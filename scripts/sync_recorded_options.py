"""Download REAL recorded underlying + option data into local DB (offline backtest).

Symbols default: NIFTY, BANKNIFTY, FINNIFTY, MIDCPNIFTY, SENSEX.
Underlying saved 1m/5m/15m -> `intraday_bars` (+ SPOT rows).
Recorded option contracts saved 5m CE/PE -> `intraday_option_candles`
(symbol, strike, option_type, expiry, timeframe, bar_time, OHLCV, source).
Also useful existing stores: `option_ticks`, `bhavcopy_data`, parquet lakehouse.

No synthetic/fake bars. Requires linked Fyers token (`_fyers_auth`) for
Fyers `/data/history`; expired historical option contracts may need NSE
F&O bhavcopy / your own recorded `option_ticks` instead of Fyers.

Usage:
  python -m scripts.sync_recorded_options --days 30
  python -m scripts.sync_recorded_options --symbols NIFTY,SENSEX --days 30
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.models.database import Database
from core.services.intraday_option_store import (
    RETENTION_DAYS, SYMBOLS, coverage, prune, sync_symbol)

DEFAULT_SYMBOLS = list(SYMBOLS)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=RETENTION_DAYS)
    ap.add_argument("--symbols", default=",".join(DEFAULT_SYMBOLS))
    ap.add_argument("--max-contracts", type=int, default=10)
    ap.add_argument("--no-options", action="store_true")
    args = ap.parse_args()

    db = Database.get_instance()
    try:
        db.init_schema()
    except Exception as e:
        print("init_schema warning:", str(e)[:160])

    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    for sym in symbols:
        try:
            r = sync_symbol(sym, days=args.days,
                            max_contracts=0 if args.no_options else args.max_contracts)
        except Exception as e:
            r = {"symbol": sym, "stored": 0, "contracts": 0, "error": str(e)[:120]}
        print(r)
    try:
        prune(args.days)
    except Exception:
        pass
    print("coverage intraday_option_candles:", coverage(None, args.days))
    for sym in symbols:
        try:
            n = db.fetch_one("SELECT COUNT(*) AS c FROM intraday_bars WHERE symbol=?", [sym]) or {}
            print("intraday_bars", sym, n.get("c", 0))
        except Exception as e:
            print("intraday_bars", sym, "error", str(e)[:100])


if __name__ == "__main__":
    main()
