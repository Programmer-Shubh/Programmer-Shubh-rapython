import sqlite3, datetime as dt, sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
con = sqlite3.connect(os.path.join(os.path.dirname(__file__), '..', 'data', 'ratrade.db'))
con.row_factory = sqlite3.Row
rows = con.execute("SELECT * FROM strategies WHERE status='active' ORDER BY id").fetchall()
con.close()
from core.services.auto_paper import _intraday_signal
today = (dt.datetime.utcnow() + dt.timedelta(hours=5, minutes=30)).strftime('%Y-%m-%d')
for r in rows:
    s = dict(r)
    try:
        fired, why, strike, price = _intraday_signal(s['id'], s, today)
        print(f"#{s['id']} {s['name']}: fired={bool(fired)} why={why} strike={strike} price={price}")
    except Exception as e:
        print(f"#{s['id']} {s['name']}: ERROR {e}")
