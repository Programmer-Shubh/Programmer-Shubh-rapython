import sqlite3

c = sqlite3.connect("data/ratrade.db")
c.row_factory = sqlite3.Row
rows = c.execute(
    "SELECT id,name,symbol,timeframe,status,indicators,entry_conditions,"
    "advanced_options,risk_management,legs FROM strategies "
    "WHERE lower(name) LIKE '%bank nifty ce%'").fetchall()
for r in rows:
    print(dict(r))
