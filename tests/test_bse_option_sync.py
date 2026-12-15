"""BSE option bhavcopy sync: real SENSEX/BANKEX premiums into bhavcopy_data.

NSE bhavcopy covers only NIFTY group. SENSEX (BSE index) backtests were
getting `no_real_option_premium` -> 0 trades (strategy 129/138). BSE's
official UDiFF F&O CSV has real SENSEX CE/PE OHLC for all historical days.
"""
import csv
import io
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("DB_PATH", os.path.join("data", "ratrade.db"))

from core.services import bse_option_sync as bse


SAMPLE = ("TradDt,BizDt,Sgmt,Src,FinInstrmTp,TckrSymb,XpryDt,StrkPric,OptnTp,"
          "OpnPric,HghPric,LwPric,ClsPric,LastPric,UndrlygPric,TtlTradgVol,OpnIntrst\n"
          "2026-12-14,2026-12-14,FO,BSE,IDO,SENSEX,2026-12-17,84600.00,CE,"
          "100.00,120.00,90.00,110.50,110.00,84602.55,1000,5000\n"
          "2026-12-14,2026-12-14,FO,BSE,IDO,SENSEX,2026-12-17,84600.00,PE,"
          "200.00,220.00,190.00,210.00,211.00,84602.55,800,3000\n"
          "2026-12-14,2026-12-14,FO,BSE,IDF,SENSEX,2026-12-31,0,XX,"
          "0,0,0,0,0,84602.55,0,0\n"
          "2026-12-14,2026-12-14,FO,BSE,IDO,NIFTY,2026-12-15,26000.00,CE,"
          "10,12,9,11,11,26000,100,200\n")


def test_parse_bse_udiff():
    import datetime as dt
    rows = bse._parse(SAMPLE, dt.date(2026, 12, 14))
    assert len(rows) == 2, rows   # SENSEX CE+PE only; NIFTY + IDF skipped
    ce = [r for r in rows if r["option_type"] == "CE"][0]
    assert ce["symbol"] == "SENSEX"
    assert ce["strike_price"] == 84600.0
    assert ce["close_price"] == 110.5
    assert ce["expiry_date"] == "2026-12-17"
    assert ce["trade_date"] == "2026-12-14"


def test_url_format():
    assert "20261214" in bse._URL.format(ymd="20261214")
    assert "BhavCopy_BSE_FO_0_0_0_" in bse._URL
