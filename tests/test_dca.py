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


class FakeAPI:
    def __init__(self, ok_decimals):
        self.ok, self.calls = ok_decimals, []

    def market(self, ticker, qty):
        self.calls.append(qty)
        if round(qty, self.ok) != qty:
            raise RuntimeError('POST /equity/orders/market -> HTTP 400: {"type":"/api-errors/quantity-precision-mismatch"}')


def test_place_retries_with_fewer_decimals():
    api = FakeAPI(ok_decimals=2)
    qty, note = dca.place(api, "AGBPl_EQ", 140.0, 4.5746)
    assert note == "" and qty == 30.6 and api.calls == [30.6037, 30.603, 30.6]


def test_place_gives_up_on_other_errors():
    class Bad:
        def market(self, t, q):
            raise RuntimeError("HTTP 400: insufficient funds")
    qty, note = dca.place(Bad(), "X", 50.0, 10.0)
    assert note.startswith("refused") and "insufficient" in note
