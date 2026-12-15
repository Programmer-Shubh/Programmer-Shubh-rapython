"""Saved BT overwrite guard: 0-trade fresh run non-zero saved BT ko kabhi
nahi mitata (user complaint 15-12: pehle win/loss trades dikhte the, ab
0-trade 'koi trade nahi mila' dikh raha hai - bar bar ye problem hoti hai).

Root cause tha: engine_version alag hone par 0-trade fresh run purane
(8/188-trade) saved result ko overwrite kar deta tha. Recorded data sync
blocked (Fyers 429) ke dauran har fresh run 0-trades deta hai -> saved
history permanently gayab.
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("DB_PATH", os.path.join("data", "ratrade.db"))

from routes.strategies import _should_overwrite_saved


def _res(trades, version="v2"):
    return {"metrics": {"total_trades": trades}, "engine_version": version}


def test_zero_trade_fresh_never_overwrites_nonzero_saved():
    saved = json.dumps(_res(8, version="v1"))
    # engine version alag (puraana saved) + fresh 0-trade -> DO NOT overwrite
    assert _should_overwrite_saved(saved, _res(0, version="v2")) is False
    # tag missing (version-tagging se pehle ka result) + fresh 0-trade
    assert _should_overwrite_saved(json.dumps(_res(8, version="")), _res(0)) is False
    # saved non-zero, fresh non-zero -> overwrite OK
    assert _should_overwrite_saved(saved, _res(5, version="v2")) is True


def test_zero_trade_saved_has_nothing_to_lose():
    saved = json.dumps(_res(0, version="v2"))
    assert _should_overwrite_saved(saved, _res(5, version="v2")) is True
    assert _should_overwrite_saved(None, _res(0, version="v2")) is True
