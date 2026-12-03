import os
import threading
import time

try:
    import psycopg2
    import psycopg2.extras
    HAS_PSYCOPG2 = True
except Exception:
    HAS_PSYCOPG2 = False


class Database:
    _instance = None
    _db_path = None
    _use_postgres = False
    _pg_url = None
    # Sticky flag: once Postgres proves unreachable, route ALL queries to
    # SQLite until process restart (prevents %s/RealDictCursor crashes on
    # sqlite conns). Redeploy restarts the process and re-probes Postgres.
    _pg_failed = False
    # Self-heal: a TRANSIENT timeout must not kill Postgres for days (Render
    # SQLite is ephemeral - har deploy me wipe! - to lambi PG outage = data
    # loss). _pg_failed_at ke 10 min baad next query PG dobara try karegi.
    _pg_failed_at = 0.0
    _PG_RETRY_SECS = 600
    # Last Postgres error (password-free) for /api/db-status diagnostics.
    _pg_last_error = ""

    @classmethod
    def set_path(cls, path):
        cls._db_path = path

    @classmethod
    def get_instance(cls):
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def __init__(self):
        # Per-thread persistent connections (was: NEW connect + TLS/auth +
        # PRAGMAs on EVERY query - hundreds per backtest = minutes on cloud).
        try:
            self._local = threading.local()
        except Exception:
            self._local = None
        # Check for external DB first (Render Postgres, Supabase, Turso)
        pg_url = os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL") or os.environ.get("SUPABASE_DB_URL")
        if pg_url and pg_url.startswith(("postgres://", "postgresql://")) and HAS_PSYCOPG2:
            self._use_postgres = True
            self._pg_url = pg_url
            # Normalize postgres:// to postgresql:// for psycopg2
            if pg_url.startswith("postgres://"):
                pg_url = pg_url.replace("postgres://", "postgresql://", 1)
                self._pg_url = pg_url
            Database._use_postgres = True
            Database._pg_url = pg_url
            self._path = None
            return
        # Fallback to SQLite (local dev or Render disk)
        if Database._db_path is None:
            env_path = os.environ.get("DB_PATH")
            if env_path:
                Database._db_path = env_path
            else:
                Database._db_path = os.path.join(os.path.dirname(__file__), "..", "..", "data", "ratrade.db")
        # Inherit postgres flag from class if set
        if Database._use_postgres:
            self._use_postgres = True
            self._pg_url = Database._pg_url
            self._path = None
        else:
            os.makedirs(os.path.dirname(Database._db_path), exist_ok=True)
            self._path = Database._db_path

    def _is_postgres(self):
        try:
            if getattr(self, "_pg_failed", False) or Database._pg_failed:
                # Self-heal window guzar gayi? Dobara probe karo (transient
                # timeout permanent outage na bane).
                try:
                    import time as _t
                    _at = getattr(self, "_pg_failed_at", 0) or Database._pg_failed_at
                    if _t.time() - float(_at or 0) >= Database._PG_RETRY_SECS:
                        self._pg_failed = False
                        Database._pg_failed = False
                        try:
                            _lc = getattr(self, "_local", None)
                            if _lc is not None:
                                _lc.conn = None
                        except Exception:
                            pass
                    else:
                        return False
                except Exception:
                    return False
        except Exception:
            pass
        return bool(self._use_postgres and self._pg_url)

    def _fix_pg_url(self, url):
        """Encode ANY reserved char in the password (@ : / ? & = # %) for
        psycopg2/libpq. Splits on the LAST @ (hostnames never contain @),
        then unquote+quote the password so already-encoded values are NOT
        double-encoded. Also strips copy-paste quotes/whitespace."""
        try:
            import re
            from urllib.parse import quote, unquote
            url = (url or "").strip()
            # strip wrapping quotes from copy-paste
            if len(url) >= 2 and url[0] == url[-1] and url[0] in ("'", '"'):
                url = url[1:-1].strip()
            m = re.match(r"^([a-zA-Z][a-zA-Z0-9+.-]*://)(.*)$", url, re.S)
            if not m:
                return url
            scheme, rest = m.group(1), m.group(2)
            at = rest.rfind("@")
            if at == -1:
                out = scheme + rest
            else:
                creds, hostpath = rest[:at], rest[at + 1:]
                if ":" in creds:
                    user, pwd = creds.split(":", 1)
                    pwd = quote(unquote(pwd), safe="")
                    creds = user + ":" + pwd
                out = scheme + creds + "@" + hostpath
            # normalize postgres:// -> postgresql://
            if out.startswith("postgres://"):
                out = out.replace("postgres://", "postgresql://", 1)
            return out
        except Exception:
            return url

    def _redacted_host(self):
        try:
            import re
            u = self._pg_url or ""
            u = u[u.index("://") + 3:] if "://" in u else u
            hostpath = u.split("@")[-1]
            host = re.split(r"[/?#]", hostpath, 1)[0]
            return host
        except Exception:
            return ""

    def _mark_pg_failed(self, e):
        # Never store the URL itself (contains password) - message + host only.
        msg = str(e)[:300]
        host = self._redacted_host()
        print(f"Postgres connect failed (host={host}), falling back to SQLite: {msg}")
        try:
            import time as _t
            self._pg_failed_at = _t.time()
            Database._pg_failed_at = _t.time()
        except Exception:
            pass
        self._pg_failed = True
        Database._pg_failed = True
        Database._pg_last_error = (f"host={host} " if host else "") + msg

    def _pg_user(self):
        """Effective Postgres username (NOT secret - also visible in libpq
        errors). Used to detect stale env: if this differs from dashboard,
        the running process predates the env save."""
        try:
            u = self._pg_url or ""
            u = u[u.index("://") + 3:] if "://" in u else u
            creds = u.split("@")[0] if "@" in u else ""
            if ":" in creds:
                return creds.split(":")[0]
            return creds or ""
        except Exception:
            return ""

    def backend_status(self):
        """Password-free DB diagnostics for /api/db-status."""
        pg_configured = bool(os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL") or os.environ.get("SUPABASE_DB_URL"))
        # Broker env key NAMES only (never values) + empty flags, so a
        # misspelled/empty key is visible instantly instead of guessing.
        seen_keys = []
        try:
            for k, v in os.environ.items():
                ku = str(k).strip().upper()
                if ku.startswith("RATRADE_"):
                    seen_keys.append(str(k) if str(v).strip() else (str(k) + " (EMPTY)"))
        except Exception:
            pass
        return {
            "backend": "postgres" if self._is_postgres() else "sqlite",
            "pg_configured": pg_configured,
            "pg_user": self._pg_user(),
            "pg_host": self._redacted_host(),
            "pg_failed": bool(getattr(self, "_pg_failed", False) or Database._pg_failed),
            "pg_error": Database._pg_last_error or "",
            "sqlite_path": self._path,
            "env_keys_seen": sorted(seen_keys),
        }

    def _conn(self):
        # Reuse this thread's connection when healthy (no per-query handshake).
        try:
            _lc = getattr(self, "_local", None)
            if _lc is not None:
                c = getattr(_lc, "conn", None)
                if c is not None:
                    try:
                        if self._is_postgres():
                            if getattr(c, "closed", 0) == 0:
                                return c
                        else:
                            c.execute("SELECT 1").fetchone()
                            return c
                    except Exception:
                        pass
                    try:
                        c.close()
                    except Exception:
                        pass
                    try:
                        _lc.conn = None
                    except Exception:
                        pass
        except Exception:
            pass
        if self._is_postgres():
            try:
                # Fix URL (encode raw @ in password) before connecting
                fixed_url = self._fix_pg_url(self._pg_url)
                self._pg_url = fixed_url
                Database._pg_url = fixed_url
                # Fail fast (10s): without this a hanging Supabase stalls
                # EVERY DB-backed API and all buttons look dead.
                conn = psycopg2.connect(fixed_url, connect_timeout=10)
                conn.autocommit = False
                try:
                    # Pooler default statement_timeout chhota hota hai -
                    # bhari backfill/backtest queries beech me na marein.
                    _sc = conn.cursor()
                    try:
                        _sc.execute("SET statement_timeout = '120s'")
                    finally:
                        try:
                            _sc.close()
                        except Exception:
                            pass
                except Exception:
                    pass
                try:
                    if getattr(self, "_local", None) is not None:
                        self._local.conn = conn
                except Exception:
                    pass
                return conn
            except Exception as e:
                # Fall through to SQLite below (sticky flag routes later
                # queries to SQLite too, so no %s/cursor_factory mismatch)
                self._mark_pg_failed(e)
        import sqlite3
        if not self._path:
            self._path = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", "data", "ratrade.db"))
            try:
                os.makedirs(os.path.dirname(self._path), exist_ok=True)
            except Exception:
                pass
        conn = sqlite3.connect(self._path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            conn.execute("PRAGMA busy_timeout=5000")
        except Exception:
            pass
        try:
            if getattr(self, "_local", None) is not None:
                self._local.conn = conn
        except Exception:
            pass
        return conn

    def _adapt_query(self, query):
        # Convert ? placeholders to %s for postgres
        if self._is_postgres():
            return query.replace("?", "%s")
        return query

    def init_schema(self):
        if self._is_postgres():
            # Postgres schema (SERIAL, NOW(), no AUTOINCREMENT)
            sql = """
                CREATE TABLE IF NOT EXISTS bhavcopy_data (
                    id SERIAL PRIMARY KEY,
                    symbol TEXT NOT NULL,
                    trade_date TEXT NOT NULL,
                    expiry_date TEXT,
                    strike_price DOUBLE PRECISION,
                    option_type TEXT,
                    open_price DOUBLE PRECISION DEFAULT 0,
                    high_price DOUBLE PRECISION DEFAULT 0,
                    low_price DOUBLE PRECISION DEFAULT 0,
                    close_price DOUBLE PRECISION DEFAULT 0,
                    volume BIGINT DEFAULT 0,
                    oi BIGINT DEFAULT 0,
                    created_at TIMESTAMPTZ DEFAULT NOW()
                );
                CREATE INDEX IF NOT EXISTS idx_bhav_symbol_date ON bhavcopy_data(symbol, trade_date);
                CREATE INDEX IF NOT EXISTS idx_bhav_strike ON bhavcopy_data(symbol, strike_price, option_type);

                -- Real option ticks (1-min LTP from live WS) for tick-based backtests
                CREATE TABLE IF NOT EXISTS option_ticks (
                    id SERIAL PRIMARY KEY,
                    symbol TEXT NOT NULL,
                    trade_date TEXT NOT NULL,
                    bar_time TEXT NOT NULL,
                    expiry_date TEXT,
                    strike_price DOUBLE PRECISION NOT NULL,
                    option_type TEXT NOT NULL,
                    ltp DOUBLE PRECISION NOT NULL,
                    volume BIGINT DEFAULT 0,
                    source TEXT DEFAULT 'fyers_ws',
                    created_at TIMESTAMPTZ DEFAULT NOW(),
                    UNIQUE(symbol, trade_date, bar_time, strike_price, option_type, expiry_date)
                );
                CREATE INDEX IF NOT EXISTS idx_ticks_lookup
                    ON option_ticks(symbol, trade_date, strike_price, option_type);

                CREATE TABLE IF NOT EXISTS paper_trades (
                    id SERIAL PRIMARY KEY,
                    user_id INTEGER DEFAULT 1,
                    strategy_id INTEGER,
                    symbol TEXT NOT NULL,
                    option_type TEXT NOT NULL,
                    strike_price DOUBLE PRECISION NOT NULL,
                    expiry_date TEXT,
                    transaction_type TEXT NOT NULL,
                    quantity INTEGER DEFAULT 1,
                    lot_size INTEGER DEFAULT 50,
                    entry_price DOUBLE PRECISION NOT NULL,
                    exit_price DOUBLE PRECISION,
                    entry_date TEXT NOT NULL,
                    exit_date TEXT,
                    stop_loss DOUBLE PRECISION DEFAULT 0,
                    target DOUBLE PRECISION DEFAULT 0,
                    auto_action TEXT DEFAULT 'OFF',
                    total_cost DOUBLE PRECISION DEFAULT 0,
                    exit_cost DOUBLE PRECISION DEFAULT 0,
                    pnl DOUBLE PRECISION DEFAULT 0,
                    pnl_percent DOUBLE PRECISION DEFAULT 0,
                    status TEXT DEFAULT 'open',
                    trade_mode TEXT DEFAULT 'paper',
                    trade_type TEXT DEFAULT 'intraday',
                    broker_order_id TEXT DEFAULT '',
                    exit_status TEXT DEFAULT 'manual',
                    entry_iv DOUBLE PRECISION DEFAULT NULL,
                    active_sl DOUBLE PRECISION DEFAULT NULL,
                    highest_favorable_price DOUBLE PRECISION DEFAULT NULL,
                    created_at TIMESTAMPTZ DEFAULT NOW(),
                    updated_at TIMESTAMPTZ DEFAULT NOW()
                );
                CREATE INDEX IF NOT EXISTS idx_paper_user_status_created
                    ON paper_trades(user_id, status, created_at);
                CREATE INDEX IF NOT EXISTS idx_paper_user_status_entry
                    ON paper_trades(user_id, status, entry_date, created_at);

                -- Spec §Persistent 1-Month Intraday 5-Minute Option Data Store
                CREATE TABLE IF NOT EXISTS intraday_option_candles (
                    symbol TEXT NOT NULL,
                    strike_price DOUBLE PRECISION NOT NULL,
                    option_type TEXT NOT NULL,
                    expiry_date TEXT NOT NULL,
                    timeframe TEXT DEFAULT '5m',
                    bar_time TIMESTAMPTZ NOT NULL,
                    open_price DOUBLE PRECISION DEFAULT 0,
                    high_price DOUBLE PRECISION DEFAULT 0,
                    low_price DOUBLE PRECISION DEFAULT 0,
                    close_price DOUBLE PRECISION DEFAULT 0,
                    volume INTEGER DEFAULT 0,
                    source TEXT DEFAULT 'fyers',
                    PRIMARY KEY (symbol, strike_price, option_type, expiry_date, timeframe, bar_time)
                );
                CREATE INDEX IF NOT EXISTS idx_intra_opt_lookup
                    ON intraday_option_candles(symbol, expiry_date, bar_time);

                CREATE TABLE IF NOT EXISTS strategies (
                    id SERIAL PRIMARY KEY,
                    user_id INTEGER DEFAULT 1,
                    name TEXT NOT NULL,
                    symbol TEXT DEFAULT 'NIFTY',
                    start_date TEXT,
                    end_date TEXT,
                    timeframe TEXT DEFAULT 'daily',
                    description TEXT,
                    indicators TEXT DEFAULT '[]',
                    entry_conditions TEXT DEFAULT '[]',
                    exit_conditions TEXT DEFAULT '[]',
                    legs TEXT DEFAULT '[]',
                    advanced_options TEXT DEFAULT '{}',
                    risk_management TEXT DEFAULT '{}',
                    status TEXT DEFAULT 'active',
                    protected INTEGER DEFAULT 0,
                    last_backtest TEXT DEFAULT NULL,
                    last_backtest_hash TEXT DEFAULT NULL,
                    last_backtest_at TEXT DEFAULT NULL,
                    created_at TIMESTAMPTZ DEFAULT NOW(),
                    updated_at TIMESTAMPTZ DEFAULT NOW()
                );

                CREATE TABLE IF NOT EXISTS auto_trades (
                    id SERIAL PRIMARY KEY,
                    user_id INTEGER DEFAULT 1,
                    name TEXT,
                    strategy_id INTEGER,
                    mode TEXT DEFAULT 'paper',
                    trade_type TEXT DEFAULT 'intraday',
                    status TEXT DEFAULT 'stopped',
                    created_at TIMESTAMPTZ DEFAULT NOW(),
                    updated_at TIMESTAMPTZ DEFAULT NOW()
                );

                CREATE TABLE IF NOT EXISTS settings (
                    setting_key TEXT PRIMARY KEY,
                    setting_value TEXT,
                    updated_at TIMESTAMPTZ DEFAULT NOW()
                );

                CREATE TABLE IF NOT EXISTS strategy_results (
                    id SERIAL PRIMARY KEY,
                    strategy_id INTEGER NOT NULL,
                    run_id TEXT,
                    config_hash TEXT,
                    stored_at TEXT,
                    trades INTEGER DEFAULT 0,
                    net_pnl DOUBLE PRECISION DEFAULT 0,
                    win_rate DOUBLE PRECISION DEFAULT 0,
                    result_json TEXT,
                    created_at TIMESTAMPTZ DEFAULT NOW()
                );
                CREATE INDEX IF NOT EXISTS idx_stratres_sid ON strategy_results(strategy_id);
                CREATE INDEX IF NOT EXISTS idx_strategies_user_updated
                    ON strategies(user_id, updated_at);
                CREATE TABLE IF NOT EXISTS intraday_bars (
                    id SERIAL PRIMARY KEY,
                    symbol TEXT NOT NULL,
                    timeframe TEXT NOT NULL,
                    trade_date TEXT NOT NULL,
                    bar_time TEXT NOT NULL,
                    open_price DOUBLE PRECISION DEFAULT 0,
                    high_price DOUBLE PRECISION DEFAULT 0,
                    low_price DOUBLE PRECISION DEFAULT 0,
                    close_price DOUBLE PRECISION DEFAULT 0,
                    volume BIGINT DEFAULT 0,
                    created_at TIMESTAMPTZ DEFAULT NOW(),
                    UNIQUE(symbol, timeframe, trade_date, bar_time)
                );
                CREATE INDEX IF NOT EXISTS idx_intra_symbol_tf
                    ON intraday_bars(symbol, timeframe, trade_date);
            """
            try:
                with self._conn() as conn:
                    # Detect fallback to SQLite (psycopg2 has server_version, sqlite3 does not)
                    is_pg = hasattr(conn, "server_version") or "psycopg2" in str(type(conn))
                    if not is_pg:
                        # Fell back to SQLite -> run SQLite schema instead
                        raise RuntimeError("fallback_to_sqlite")
                    # Execute each statement separately for psycopg2
                    stmts = [s.strip() for s in sql.split(";") if s.strip()]
                    cur = conn.cursor()
                    try:
                        for stmt in stmts:
                            cur.execute(stmt)
                    finally:
                        try:
                            cur.close()
                        except Exception:
                            pass
                    conn.commit()
                # For Postgres (external DB), NEVER wipe bhavcopy_data - it's persistent
                try:
                    self._migrate()
                except Exception:
                    pass
                return
            except RuntimeError as e:
                if str(e) != "fallback_to_sqlite":
                    raise
                # fall through to SQLite path below
                print("Postgres unavailable during init_schema, using SQLite schema")
            except Exception as e:
                # If postgres init fails for any reason, log and fall through to sqlite.
                # Mark PG failed so ALL later routing (including the SQLite path's
                # connection below and _migrate) consistently uses SQLite instead
                # of a mixed PG/SQLite state (which crashed startup with
                # AttributeError: executescript on a psycopg2 connection).
                print(f"Postgres init_schema failed ({e}), falling back to SQLite schema")
                try:
                    self._mark_pg_failed(e)
                except Exception:
                    pass
                # do not change class flag, just continue to sqlite block
        # SQLite path (original) — open sqlite3 DIRECTLY, never via _conn()
        # (_conn() may still route to Postgres when only the PG *schema*
        # failed, and psycopg2 has no executescript -> exit 1 on Render).
        import sqlite3
        if not getattr(self, "_path", None):
            self._path = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", "data", "ratrade.db"))
            try:
                os.makedirs(os.path.dirname(self._path), exist_ok=True)
            except Exception:
                pass
        _sconn = sqlite3.connect(self._path)
        _sconn.row_factory = sqlite3.Row
        try:
            _sconn.execute("PRAGMA journal_mode=WAL")
        except Exception:
            pass
        try:
            _sconn.execute("PRAGMA foreign_keys=ON")
        except Exception:
            pass
        with _sconn:
            try:
                _sconn.executescript("""
                CREATE TABLE IF NOT EXISTS bhavcopy_data (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    symbol TEXT NOT NULL,
                    trade_date TEXT NOT NULL,
                    expiry_date TEXT,
                    strike_price REAL,
                    option_type TEXT,
                    open_price REAL DEFAULT 0,
                    high_price REAL DEFAULT 0,
                    low_price REAL DEFAULT 0,
                    close_price REAL DEFAULT 0,
                    volume INTEGER DEFAULT 0,
                    oi INTEGER DEFAULT 0,
                    created_at TEXT DEFAULT (datetime('now'))
                );
                CREATE INDEX IF NOT EXISTS idx_bhav_symbol_date ON bhavcopy_data(symbol, trade_date);
                CREATE INDEX IF NOT EXISTS idx_bhav_strike ON bhavcopy_data(symbol, strike_price, option_type);

                -- Real option ticks (1-min LTP from live WS) for tick-based backtests
                CREATE TABLE IF NOT EXISTS option_ticks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    symbol TEXT NOT NULL,
                    trade_date TEXT NOT NULL,
                    bar_time TEXT NOT NULL,
                    expiry_date TEXT,
                    strike_price REAL NOT NULL,
                    option_type TEXT NOT NULL,
                    ltp REAL NOT NULL,
                    volume INTEGER DEFAULT 0,
                    source TEXT DEFAULT 'fyers_ws',
                    created_at TEXT DEFAULT (datetime('now')),
                    UNIQUE(symbol, trade_date, bar_time, strike_price, option_type, expiry_date)
                );
                CREATE INDEX IF NOT EXISTS idx_ticks_lookup
                    ON option_ticks(symbol, trade_date, strike_price, option_type);

                CREATE TABLE IF NOT EXISTS paper_trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER DEFAULT 1,
                    strategy_id INTEGER,
                    symbol TEXT NOT NULL,
                    option_type TEXT NOT NULL,
                    strike_price REAL NOT NULL,
                    expiry_date TEXT,
                    transaction_type TEXT NOT NULL,
                    quantity INTEGER DEFAULT 1,
                    lot_size INTEGER DEFAULT 50,
                    entry_price REAL NOT NULL,
                    exit_price REAL,
                    entry_date TEXT NOT NULL,
                    exit_date TEXT,
                    stop_loss REAL DEFAULT 0,
                    target REAL DEFAULT 0,
                    auto_action TEXT DEFAULT 'OFF',
                    total_cost REAL DEFAULT 0,
                    exit_cost REAL DEFAULT 0,
                    pnl REAL DEFAULT 0,
                    pnl_percent REAL DEFAULT 0,
                    status TEXT DEFAULT 'open',
                    trade_mode TEXT DEFAULT 'paper',
                    trade_type TEXT DEFAULT 'intraday',
                    broker_order_id TEXT DEFAULT '',
                    exit_status TEXT DEFAULT 'manual',
                    entry_iv REAL DEFAULT NULL,
                    active_sl REAL DEFAULT NULL,
                    highest_favorable_price REAL DEFAULT NULL,
                    sl_unit TEXT DEFAULT 'rs',
                    tp_unit TEXT DEFAULT 'rs',
                    created_at TEXT DEFAULT (datetime('now')),
                    updated_at TEXT DEFAULT (datetime('now'))
                );
                CREATE INDEX IF NOT EXISTS idx_paper_user_status_created
                    ON paper_trades(user_id, status, created_at);
                CREATE INDEX IF NOT EXISTS idx_paper_user_status_entry
                    ON paper_trades(user_id, status, entry_date, created_at);

                -- Spec §Persistent 1-Month Intraday 5-Minute Option Data Store
                CREATE TABLE IF NOT EXISTS intraday_option_candles (
                    symbol TEXT NOT NULL,
                    strike_price REAL NOT NULL,
                    option_type TEXT NOT NULL,
                    expiry_date TEXT NOT NULL,
                    timeframe TEXT DEFAULT '5m',
                    bar_time TEXT NOT NULL,
                    open_price REAL DEFAULT 0,
                    high_price REAL DEFAULT 0,
                    low_price REAL DEFAULT 0,
                    close_price REAL DEFAULT 0,
                    volume INTEGER DEFAULT 0,
                    source TEXT DEFAULT 'fyers',
                    PRIMARY KEY (symbol, strike_price, option_type, expiry_date, timeframe, bar_time)
                );
                CREATE INDEX IF NOT EXISTS idx_intra_opt_lookup
                    ON intraday_option_candles(symbol, expiry_date, bar_time);

                CREATE TABLE IF NOT EXISTS strategies (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER DEFAULT 1,
                    name TEXT NOT NULL,
                    symbol TEXT DEFAULT 'NIFTY',
                    start_date TEXT,
                    end_date TEXT,
                    timeframe TEXT DEFAULT 'daily',
                    description TEXT,
                    indicators TEXT DEFAULT '[]',
                    entry_conditions TEXT DEFAULT '[]',
                    exit_conditions TEXT DEFAULT '[]',
                    legs TEXT DEFAULT '[]',
                    advanced_options TEXT DEFAULT '{}',
                    risk_management TEXT DEFAULT '{}',
                    status TEXT DEFAULT 'active',
                    protected INTEGER DEFAULT 0,
                    last_backtest TEXT DEFAULT NULL,
                    last_backtest_hash TEXT DEFAULT NULL,
                    last_backtest_at TEXT DEFAULT NULL,
                    created_at TEXT DEFAULT (datetime('now')),
                    updated_at TEXT DEFAULT (datetime('now'))
                );

                CREATE TABLE IF NOT EXISTS auto_trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER DEFAULT 1,
                    name TEXT,
                    strategy_id INTEGER,
                    mode TEXT DEFAULT 'paper',
                    trade_type TEXT DEFAULT 'intraday',
                    status TEXT DEFAULT 'stopped',
                    created_at TEXT DEFAULT (datetime('now')),
                    updated_at TEXT DEFAULT (datetime('now'))
                );

                CREATE TABLE IF NOT EXISTS settings (
                    setting_key TEXT PRIMARY KEY,
                    setting_value TEXT,
                    updated_at TEXT DEFAULT (datetime('now'))
                );

                CREATE TABLE IF NOT EXISTS strategy_results (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    strategy_id INTEGER NOT NULL,
                    run_id TEXT,
                    config_hash TEXT,
                    stored_at TEXT,
                    trades INTEGER DEFAULT 0,
                    net_pnl REAL DEFAULT 0,
                    win_rate REAL DEFAULT 0,
                    result_json TEXT,
                    created_at TEXT DEFAULT (datetime('now'))
                );
                CREATE INDEX IF NOT EXISTS idx_stratres_sid ON strategy_results(strategy_id);
                CREATE INDEX IF NOT EXISTS idx_strategies_user_updated
                    ON strategies(user_id, updated_at);
                CREATE TABLE IF NOT EXISTS intraday_bars (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    symbol TEXT NOT NULL,
                    timeframe TEXT NOT NULL,
                    trade_date TEXT NOT NULL,
                    bar_time TEXT NOT NULL,
                    open_price REAL DEFAULT 0,
                    high_price REAL DEFAULT 0,
                    low_price REAL DEFAULT 0,
                    close_price REAL DEFAULT 0,
                    volume INTEGER DEFAULT 0,
                    created_at TEXT DEFAULT (datetime('now')),
                    UNIQUE(symbol, timeframe, trade_date, bar_time)
                );
                CREATE INDEX IF NOT EXISTS idx_intra_symbol_tf
                    ON intraday_bars(symbol, timeframe, trade_date);
            """)
            except Exception as _dbe:
                # Drifted legacy DBs (e.g. option_ticks without trade_date)
                # must NOT abort the whole boot: migrations below still add
                # the new columns/tables used by live workers.
                try:
                    print("[db] schema script partial:", str(_dbe)[:120], flush=True)
                except Exception:
                    pass
        try:
            _sconn.close()
        except Exception:
            pass
        # Market data persists across restarts (backtest needs history).
        # NEVER wipe bhavcopy_data here — startup wipe destroyed all history
        # on every Render restart/deploy.
        try:
            self._migrate()
        except Exception:
            pass

    def _migrate(self):
        if self._is_postgres():
            # Postgres: check information_schema — normalize to lowercase (PG returns lowercase)
            try:
                rows = self.fetch_all("SELECT column_name FROM information_schema.columns WHERE table_name='strategies'")
                cols = {str(r["column_name"]).lower() for r in rows}
                if "status" not in cols:
                    self.execute("ALTER TABLE strategies ADD COLUMN status TEXT DEFAULT 'active'")
                for _cc, _ct in (("last_backtest", "TEXT DEFAULT NULL"),
                                 ("last_backtest_hash", "TEXT DEFAULT NULL"),
                                 ("last_backtest_at", "TEXT DEFAULT NULL")):
                    if _cc not in cols:
                        try:
                            self.execute(f"ALTER TABLE strategies ADD COLUMN {_cc} {_ct}")
                        except Exception:
                            pass
            except Exception:
                pass
            try:
                rows = self.fetch_all("SELECT column_name FROM information_schema.columns WHERE table_name='paper_trades'")
                cols = {str(r["column_name"]).lower() for r in rows}
                if "entry_iv" not in cols:
                    self.execute("ALTER TABLE paper_trades ADD COLUMN entry_iv DOUBLE PRECISION DEFAULT NULL")
                if "trade_type" not in cols:
                    self.execute("ALTER TABLE paper_trades ADD COLUMN trade_type TEXT DEFAULT 'intraday'")
                if "broker_order_id" not in cols:
                    self.execute("ALTER TABLE paper_trades ADD COLUMN broker_order_id TEXT DEFAULT ''")
                for _cc in ("active_sl", "highest_favorable_price"):
                    if _cc not in cols:
                        try:
                            self.execute(f"ALTER TABLE paper_trades ADD COLUMN {_cc} DOUBLE PRECISION DEFAULT NULL")
                        except Exception:
                            pass
            except Exception:
                pass
            # Durable 5m option store for databases created before this spec.
            try:
                self.execute("""CREATE TABLE IF NOT EXISTS intraday_option_candles (
                    symbol TEXT NOT NULL, strike_price DOUBLE PRECISION NOT NULL,
                    option_type TEXT NOT NULL, expiry_date TEXT NOT NULL,
                    timeframe TEXT DEFAULT '5m', bar_time TIMESTAMPTZ NOT NULL,
                    open_price DOUBLE PRECISION DEFAULT 0, high_price DOUBLE PRECISION DEFAULT 0,
                    low_price DOUBLE PRECISION DEFAULT 0, close_price DOUBLE PRECISION DEFAULT 0,
                    volume INTEGER DEFAULT 0, source TEXT DEFAULT 'fyers',
                    PRIMARY KEY (symbol, strike_price, option_type, expiry_date, timeframe, bar_time))""")
            except Exception:
                pass
            try:
                rows = self.fetch_all("SELECT column_name FROM information_schema.columns WHERE table_name='auto_trades'")
                cols = {r["column_name"] for r in rows}
                if "trade_type" not in cols:
                    self.execute("ALTER TABLE auto_trades ADD COLUMN trade_type TEXT DEFAULT 'intraday'")
            except Exception:
                pass
            try:
                self.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_bhav_unique ON bhavcopy_data(symbol, trade_date, COALESCE(expiry_date,''), COALESCE(strike_price,0), COALESCE(option_type,''))")
            except Exception:
                pass
            return
        # SQLite migrations (original)
        # NOTE: fetch_all returns DICTS (not tuples) - r[1] raises KeyError
        # (purana bug: saari SQLite migrations silently skip ho rahi thin).
        def _colnames(table):
            try:
                if self._is_postgres():
                    rows = self.fetch_all(
                        "SELECT column_name AS name FROM information_schema.columns "
                        "WHERE table_name=%s", [table])
                    return {(r["name"] if isinstance(r, dict) else r[0]) for r in (rows or [])}
                return {(r["name"] if isinstance(r, dict) else r[1])
                        for r in self.fetch_all(f"PRAGMA table_info({table})")}
            except Exception:
                return set()
        try:
            cols = _colnames("strategies")
            if "status" not in cols:
                self.execute("ALTER TABLE strategies ADD COLUMN status TEXT DEFAULT 'active'")
            for _cc, _ct in (("last_backtest", "TEXT DEFAULT NULL"),
                             ("last_backtest_hash", "TEXT DEFAULT NULL"),
                             ("last_backtest_at", "TEXT DEFAULT NULL"),
                             ("protected", "INTEGER DEFAULT 0")):
                if _cc not in cols:
                    try:
                        self.execute(f"ALTER TABLE strategies ADD COLUMN {_cc} {_ct}")
                    except Exception:
                        pass
        except Exception:
            pass
        try:
            cols = _colnames("paper_trades")
            if "entry_iv" not in cols:
                self.execute("ALTER TABLE paper_trades ADD COLUMN entry_iv REAL DEFAULT NULL")
            if "trade_type" not in cols:
                self.execute("ALTER TABLE paper_trades ADD COLUMN trade_type TEXT DEFAULT 'intraday'")
        except Exception:
            pass
        try:
            cols = _colnames("paper_trades")
            if "broker_order_id" not in cols:
                self.execute("ALTER TABLE paper_trades ADD COLUMN broker_order_id TEXT DEFAULT ''")
        except Exception:
            pass
        try:
            cols = _colnames("paper_trades")
            if "sl_unit" not in cols:
                self.execute("ALTER TABLE paper_trades ADD COLUMN sl_unit TEXT DEFAULT 'rs'")
            if "tp_unit" not in cols:
                self.execute("ALTER TABLE paper_trades ADD COLUMN tp_unit TEXT DEFAULT 'rs'")
            for _cc in ("active_sl", "highest_favorable_price"):
                if _cc not in cols:
                    try:
                        self.execute(f"ALTER TABLE paper_trades ADD COLUMN {_cc} REAL DEFAULT NULL")
                    except Exception:
                        pass
        except Exception:
            pass
        try:
            self.execute("""CREATE TABLE IF NOT EXISTS intraday_option_candles (
                symbol TEXT NOT NULL, strike_price REAL NOT NULL,
                option_type TEXT NOT NULL, expiry_date TEXT NOT NULL,
                timeframe TEXT DEFAULT '5m', bar_time TEXT NOT NULL,
                open_price REAL DEFAULT 0, high_price REAL DEFAULT 0,
                low_price REAL DEFAULT 0, close_price REAL DEFAULT 0,
                volume INTEGER DEFAULT 0, source TEXT DEFAULT 'fyers',
                PRIMARY KEY (symbol, strike_price, option_type, expiry_date, timeframe, bar_time))""")
            self.execute("CREATE INDEX IF NOT EXISTS idx_intra_opt_lookup "
                         "ON intraday_option_candles(symbol, expiry_date, bar_time)")
        except Exception:
            pass
        try:
            cols = _colnames("auto_trades")
            if "trade_type" not in cols:
                self.execute("ALTER TABLE auto_trades ADD COLUMN trade_type TEXT DEFAULT 'intraday'")
        except Exception:
            pass
        try:
            self.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_bhav_unique
                ON bhavcopy_data(symbol, trade_date, COALESCE(expiry_date,''),
                COALESCE(strike_price,0), COALESCE(option_type,''))""")
        except Exception:
            pass

    def fetch_one(self, query, params=None):
        if self._is_postgres():
            import psycopg2.extras
            q = self._adapt_query(query)
            with self._conn() as conn:
                with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                    try:
                        cur.execute(q, params or [])
                    except Exception:
                        try:
                            conn.rollback()
                        except Exception:
                            pass
                        raise
                    row = cur.fetchone()
                    return dict(row) if row else None
        else:
            with self._conn() as conn:
                row = conn.execute(query, params or []).fetchone()
                return dict(row) if row else None

    def fetch_all(self, query, params=None):
        if self._is_postgres():
            import psycopg2.extras
            q = self._adapt_query(query)
            with self._conn() as conn:
                with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                    try:
                        cur.execute(q, params or [])
                    except Exception:
                        try:
                            conn.rollback()
                        except Exception:
                            pass
                        raise
                    rows = cur.fetchall()
                    return [dict(r) for r in rows]
        else:
            with self._conn() as conn:
                rows = conn.execute(query, params or []).fetchall()
                return [dict(r) for r in rows]

    def execute(self, query, params=None):
        if self._is_postgres():
            q = self._adapt_query(query)
            # Handle RETURNING id for inserts - but only tables that HAVE an
            # id column (settings/others use setting_key PK; blindly appending
            # crashed live-toggle with UndefinedColumn on first enable).
            is_insert = q.strip().upper().startswith("INSERT")
            want_returning = is_insert and "RETURNING" not in q.upper()
            if want_returning:
                q = q.rstrip(";") + " RETURNING id"
            with self._conn() as conn:
                with conn.cursor() as cur:
                    try:
                        cur.execute(q, params or [])
                    except Exception as e:
                        # Table without id column (e.g. settings): retry plain
                        if want_returning and "UndefinedColumn" in type(e).__name__:
                            try:
                                conn.rollback()
                            except Exception:
                                pass
                            q = self._adapt_query(query)
                            cur.execute(q, params or [])
                            conn.commit()
                            return cur.rowcount
                        raise
                    # Try to get lastrowid
                    try:
                        if is_insert:
                            row = cur.fetchone()
                            last_id = row[0] if row else None
                        else:
                            last_id = cur.rowcount
                    except Exception:
                        last_id = None
                    conn.commit()
                    # For non-inserts, return rowcount; for inserts, return id
                    return last_id if is_insert else cur.rowcount
        else:
            with self._conn() as conn:
                cur = conn.execute(query, params or [])
                conn.commit()
                return cur.lastrowid

    def executemany(self, query, params_list):
        if self._is_postgres():
            q = self._adapt_query(query)
            with self._conn() as conn:
                with conn.cursor() as cur:
                    cur.executemany(q, params_list)
                conn.commit()
        else:
            with self._conn() as conn:
                conn.executemany(query, params_list)
                conn.commit()
