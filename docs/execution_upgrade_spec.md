# RaTrade Architectural & Execution Upgrade Specification

**Objective:** Synchronize backtest and live paper-trading execution on next-candle open, implement dynamic trailing stop-loss across paper workers and backtesting, enforce closed-candle indicator evaluation, and replace EOD Bhavcopy backtesting with a persistent 1-month intraday 5-minute option candle store.

## 1. Next-Candle Execution (Backtest & Live Sync)

- **Strict Signal-to-Entry Shift:** Neither the backtest engine nor the live paper-trading worker may enter a trade on the candle that generated the signal.
- **Backtest Execution Price:** When a strategy condition is true at the close of candle T, the simulated entry executes at the **Open of candle T+1** (plus configurable slippage/latency buffer). `advanced.latency_delay_bars` defaults to 1; pending orders expire if the next bar cannot trade. `signal_time` records bar T, `entry_time` records bar T+1.
- **Live Paper Execution Price:** When the signal is confirmed on close of T, the worker places the paper order at the opening tick of T+1 (fyers_ws LTP at the new bar). User Log records *Signal Time* = close of T and *Entry Time* = execution timestamp in T+1.

## 2. Dynamic Trailing Stop-Loss (TSL) for Paper Trading & Backtest

- **Strategy Schema Extension:** `risk_management` carries `fixed_sl_pts` (initial SL distance), `trail_trigger_pts` (favourable move to arm trailing), `trail_step_pts` (step size). UI form, save route and DB JSON all persist these fields.
- **Worker Execution:** `sl-monitor` and the `fast-exit` tick path track highest favourable price (BUY) / lowest favourable price (SELL) on every tick. At trigger, SL moves to breakeven; each further full step advances SL by `trail_step_pts`. SL only tightens, never widens; `active_sl` and `highest_favorable_price` are persisted in `paper_trades` so restarts preserve trailing progress.
- **Backtest Parity:** The candle evaluator mirrors the same state machine using prior closed bars only. If one candle breaches both SL and TP, SL is evaluated first (conservative worst-case fill).

## 3. Closed-Candle-Only Indicator Evaluation (live-worker)

- Indicators (SuperTrend, MACD, RSI, EMA, VWAP) are never calculated on an incomplete forming candle. `live_candle_builder.get_bars()` returns closed buckets only; `drop_forming_bars` is the shared guard.
- **Bar-Close Boundary Trigger:** evaluation runs strictly after a timeframe bar closes (5m: 09:20:01, 09:25:01, 09:30:01 IST) using finalized OHLCV candles up to bar T.
- **Worker Health & Sync:** `worker_watchdog` auto-restarts `sl-monitor`, `fast-exit`, `live-signals` and the 5m store thread during market hours (09:15–15:30 IST).

## 4. Persistent 1-Month Intraday 5-Minute Option Data Store for Backtesting

- **Replace EOD Bhavcopy Dependency:** EOD bhavcopy is no longer the primary source for intraday (5m/15m) strategy backtests.
- **Symbol-Linked Historical Ingestion:** A background job uses Fyers Historical Data API to fetch and persist rolling 30-day 5-minute OHLCV candles for the underlying and its ATM/OTM option contracts for every symbol in the Backtest selector (NIFTY, BANKNIFTY, FINNIFTY, MIDCPNIFTY, SENSEX and F&O stocks from saved strategies).
- **Local Database Caching & Retention:** Bars live in `intraday_option_candles`, indexed by (symbol, strike, option_type, expiry, timestamp). Daily refresh runs after 15:45 IST; data older than 30 days is pruned.
- **Backtest Engine Routing:** When the store has data for the selected symbol, intraday backtests query it exclusively and display the badge **5M INTRADAY • 30D STORED** instead of EOD BHAVCOPY.

## 5. Production Hardening (observed incidents)

- `engine timeout/fail`: real timeouts (cooperative engine deadline + non-blocking executor shutdown) and clock-aware caching of live LTPs (no 12s network fetch per bar).
- `list index out of range`: unpriceable exits are recorded explicitly instead of appending sentinel entries; all `exits[-1]` uses are guarded and the end-of-run close loop is bounded.
- `no fresh 5m bars (25+ chahiye)`: persisted intraday bars are tried before provider fallback; empty provider results are never cached.
- Trade Opportunities `Load failed (timeout)`: cold/refresh scans are served stale-while-revalidate from a background thread, never synchronously in the request.
