"""Morning rehydration (09:00-09:15 IST) + boot recovery for the auto-paper stack.

Problem solved: Render free tier recycles the process overnight/redeploy. The
auto-paper worker's in-memory caches (_HIST_CACHE, _SIGNAL_CACHE, _INTRA_CACHE,
_STATE) are gone on boot, so the first trading cycles can skip every strategy
("no fresh bars" / stale eval). This module restores durable state from DB,
normalizes any malformed saved symbols, warms bar caches for active PAPER ON
strategies, and logs readiness for live-worker, sl-monitor and fyers_ws.

Idempotent per IST date via a `settings` flag, so restarts/redeploys on the
same day do not re-run the work. Runs immediately at boot (catch-up) and again
scheduled at 09:00 IST.
"""
import threading
import time as _time


def _ist_now():
    import datetime as _dt
    return _dt.datetime.utcnow() + _dt.timedelta(hours=5, minutes=30)


def _flag_key():
    return "morning_rehydrate_" + _ist_now().strftime("%Y-%m-%d")


def _flag_done(db):
    try:
        row = db.fetch_one("SELECT setting_value FROM settings WHERE setting_key=?", [_flag_key()])
        return bool(row and str(row.get("setting_value") or "") == "1")
    except Exception:
        return False


def _mark_done(db):
    try:
        db.execute("INSERT INTO settings (setting_key,setting_value,updated_at) VALUES (?,?,CURRENT_TIMESTAMP) "
                   "ON CONFLICT(setting_key) DO UPDATE SET setting_value='1',updated_at=CURRENT_TIMESTAMP",
                   [_flag_key(), "1"])
    except Exception:
        try:
            db.execute("INSERT OR REPLACE INTO settings (setting_key,setting_value,updated_at) "
                       "VALUES (?,?,CURRENT_TIMESTAMP)", [_flag_key(), "1"])
        except Exception:
            pass


def normalize_saved_symbols(db):
    """One-time data migration: clean malformed concatenated symbols in the
    strategies table (BANKNIFTYCE-sell -> BANKNIFTY) and persist normalized
    leg metadata. Guarded by a one-time settings flag (both DB backends)."""
    try:
        row = db.fetch_one("SELECT setting_value FROM settings WHERE setting_key='normalize_symbols_v2_done'")
        if row and str(row.get("setting_value") or "") == "1":
            return 0
    except Exception:
        pass
    import json as _js
    from utils.helpers import normalize_symbol as _norm, parse_symbol_legs as _parse
    n = 0
    try:
        rows = db.fetch_all("SELECT id, symbol, legs FROM strategies") or []
        for r in rows:
            try:
                sym = str(r.get("symbol") or "")
                canon = _norm(sym)
                if not canon:
                    continue
                update = {}
                if canon != sym:
                    update["symbol"] = canon
                # Fill missing leg option_type/side from malformed symbol tokens
                try:
                    legs = _js.loads(r.get("legs") or "[]")
                except Exception:
                    legs = []
                changed = False
                pm = _parse(sym)
                for leg in (legs or []):
                    if not isinstance(leg, dict):
                        continue
                    if not str(leg.get("option_type") or "").strip() and pm.get("option_type"):
                        leg["option_type"] = pm["option_type"]; changed = True
                    if not str(leg.get("transaction") or "").strip() and pm.get("side"):
                        leg["transaction"] = pm["side"]; changed = True
                if changed:
                    update["legs"] = _js.dumps(legs)
                if update:
                    sets = ",".join(k + "=?" for k in update)
                    db.execute("UPDATE strategies SET " + sets + " WHERE id=?",
                               list(update.values()) + [r["id"]])
                    n += 1
            except Exception:
                continue
        try:
            db.execute("INSERT INTO settings (setting_key,setting_value,updated_at) VALUES "
                       "('normalize_symbols_v2_done','1',CURRENT_TIMESTAMP) ON CONFLICT(setting_key) "
                       "DO UPDATE SET setting_value='1',updated_at=CURRENT_TIMESTAMP")
        except Exception:
            db.execute("INSERT OR REPLACE INTO settings (setting_key,setting_value,updated_at) "
                       "VALUES ('normalize_symbols_v2_done','1',CURRENT_TIMESTAMP)")
    except Exception:
        pass
    return n


def rehydrate_once(force=False):
    """Main entry: restore durable state + normalize + warm caches + log readiness."""
    try:
        from core.models.database import Database
        db = Database.get_instance()
        if not force and _flag_done(db):
            return {"skipped": "already_done_today"}
        # 1) normalize malformed symbols (durable)
        n_norm = normalize_saved_symbols(db)
        # 2) restore persisted worker state (threads/last_*/log)
        from core.services.auto_paper import _load_worker_state
        restored = _load_worker_state()
        # 3) clear stale in-memory caches so fresh bars/signals are rebuilt
        from core.services import auto_paper as _ap
        with getattr(_ap, "_LOCK", __import__("threading").Lock()):
            for _c in ("_HIST_CACHE", "_SIGNAL_CACHE", "_INTRA_CACHE"):
                try:
                    getattr(_ap, _c).clear()
                except Exception:
                    pass
        # 4) warm intraday bars for active PAPER ON strategies (their own TF)
        from utils.helpers import resolve_timeframe as _rt
        warmed, failed = [], []
        try:
            rows = db.fetch_all("SELECT id, name, symbol, timeframe, advanced_options FROM strategies WHERE status='active'") or []
            from core.services.scanner import OptionScanner
            _sc = OptionScanner()
            for r in rows:
                sid = r.get("id")
                sym = str(r.get("symbol") or "").upper()
                if not sym:
                    continue
                tf = _rt(r.get("advanced_options"), r.get("timeframe"))
                if tf == "1d":
                    continue
                try:
                    bars = _sc._fetch_intraday_bars(sym, tf)
                    if bars:
                        with getattr(_ap, "_LOCK", __import__("threading").Lock()):
                            _ap._INTRA_CACHE[(sym, tf)] = (_time.time(), bars)
                        warmed.append(f"{sid}:{sym}:{tf}")
                    else:
                        failed.append(f"{sid}:{sym}:{tf}")
                except Exception:
                    failed.append(f"{sid}:{sym}:{tf}")
        except Exception:
            pass
        # 5) log readiness confirmation
        try:
            from core.services.auto_paper import _ap_log, _persist_worker_state
            _ap_log(0, "worker", "rehydrate", "ready",
                    f"normalized={n_norm} restored_state={restored} warm={len(warmed)} fail={len(failed)}")
            _persist_worker_state()
        except Exception:
            pass
        if not force:
            _mark_done(db)
        return {"normalized": n_norm, "restored_state": restored,
                "warmed": warmed, "failed": failed}
    except Exception as e:
        return {"error": str(e)[:200]}


def _loop():
    """Wait until 09:00 IST, then rehydrate. Also do an immediate catch-up at
    boot if it's already morning and today's flag is unset."""
    while True:
        try:
            now = _ist_now()
            # immediate catch-up during market hours if not done today
            if 9 <= now.hour <= 15 and not rehydrate_once(force=False).get("skipped"):
                pass
            # seconds until next 09:00 IST
            target = now.replace(hour=9, minute=0, second=0, microsecond=0)
            if now >= target:
                target = target + __import__("datetime").timedelta(days=1)
            wait = (target - now).total_seconds()
            _time.sleep(min(wait, 3600))  # wake hourly to re-check
        except Exception:
            _time.sleep(300)


def start_background():
    """Non-blocking daemon thread: boot catch-up + 09:00 IST rehydration."""
    try:
        # immediate boot catch-up (fast, cheap)
        try:
            rehydrate_once(force=False)
        except Exception:
            pass
        t = threading.Thread(target=_loop, name="morning-rehydrate", daemon=True)
        t.start()
        return True
    except Exception:
        return False
