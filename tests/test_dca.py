from datetime import datetime

import dca


def test_new_cash_goes_to_underweight():
    o = dca.plan_orders({"VWRP": 700, "AGBP": 300}, {"VWRP": 0.6, "AGBP": 0.4}, 100, 0.05)
    assert o == {"AGBP": 100.0}  # all new cash to bonds, no selling


def test_first_buy_splits_by_target():
    assert dca.plan_orders({}, {"VWRP": 0.6, "AGBP": 0.4}, 100, 0.05) == {"VWRP": 60.0, "AGBP": 40.0}


def test_big_drift_triggers_rebalance_with_sell():
    o = dca.plan_orders({"VWRP": 900, "AGBP": 100}, {"VWRP": 0.6, "AGBP": 0.4}, 100, 0.05)
    assert o["VWRP"] < 0 and o["AGBP"] > 0
    assert round(900 + o["VWRP"], 2) == 660.0 and round(100 + o["AGBP"], 2) == 440.0


def test_gbx_prices_converted():
    assert dca.to_gbp(11250, "GBX") == 112.5 and dca.to_gbp(112.5, "GBP") == 112.5


def test_due_once_a_month_on_weekdays():
    mon = datetime(2027, 2, 1)  # Monday
    assert dca.due({}, mon, 1)
    assert not dca.due({"done_month": "2027-02"}, mon, 1)
    assert not dca.due({}, datetime(2027, 5, 1), 1)  # Saturday
    assert dca.due({}, datetime(2027, 5, 3), 1)      # next Monday catches up
