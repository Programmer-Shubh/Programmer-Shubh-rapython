"""Regression: expired saved `leg.expiry_date` must not survive rollover.

Production ID127 SENSEX CE ATM Buy - Easy Builder had
`end_date=2026-12-07` but `leg.expiry_date=2026-12-03`. On Dec 04 the
5m live worker used `eng.bt_expiry=2026-12-03` -> expired contract ->
no real SENSEX data / no premium / stoploss. Rollover must roll BOTH
strategy `end_date` AND saved `legs[].expiry_date` / advanced expiry.
"""
import json

from core.services.auto_paper import _roll_legs_for_engine
from routes.strategies import _rolled_legs


def test_rolled_legs_rolls_expired_expiry_date():
    legs = json.dumps([{"option_type": "CE", "transaction": "buy", "lots": 1,
                        "strike_selection": "atm", "expiry": "weekly",
                        "expiry_date": "2026-12-03"}])
    out = json.loads(_rolled_legs(legs, "2026-12-10"))
    assert out[0]["expiry_date"] == "2026-12-10"
    assert out[0]["expiry"] == "weekly"


def test_roll_legs_for_engine_sensex_dec04():
    legs = [{"option_type": "CE", "transaction": "buy", "lots": 1,
             "strike_selection": "atm", "expiry": "weekly",
             "expiry_date": "2026-12-03"}]
    out = _roll_legs_for_engine(legs, "SENSEX", "2026-12-04")
    assert out[0]["expiry_date"] != "2026-12-03"
    # SENSEX is BSE weekly Thursday -> next real weekly, not expired contract
    assert out[0]["expiry_date"] in ("2026-12-10", "2026-12-11", "2026-12-08",
                                     "2026-12-09") or out[0]["expiry_date"] > "2026-12-04"
