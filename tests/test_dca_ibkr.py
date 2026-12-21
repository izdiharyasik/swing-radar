import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import dca_ibkr as D  # noqa: E402

CFG = {"targets": {"VWRP": 1.0}, "monthly_gbp": 350, "day": 1, "drift": 0.05}
MON = datetime(2027, 2, 1, 9, 5)  # Monday


class FakeIBKR:
    def __init__(self, held=0, fail=False):
        self.held, self.fail, self.calls = held, fail, []

    def conid_on(self, s):
        return 77

    def positions(self):
        return {77: {"qty": self.held}} if self.held else {}

    def market_buy(self, conid, qty, coid):
        if self.fail:
            raise RuntimeError("HTTP 400: market closed")
        self.calls.append(("buy", qty, coid))

    def market_sell(self, conid, qty, coid):
        self.calls.append(("sell", qty, coid))


def test_buys_whole_shares_and_carries_the_rest(monkeypatch):
    monkeypatch.delenv("DCA_GBP", raising=False)
    api, state = FakeIBKR(), {}
    lines = D.run(api, CFG, state, MON, prices={"VWRP": 130.0})
    assert api.calls == [("buy", 2, "DCA-VWRP-2027-02-B")]
    assert state["done_month"] == "2027-02" and state["carry_gbp"] == 90.0 and state["contributed_gbp"] == 350
    assert "put in £350.00" in lines[-1]


def test_carry_is_spent_next_month(monkeypatch):
    monkeypatch.delenv("DCA_GBP", raising=False)
    api = FakeIBKR(held=2)
    state = {"done_month": "2027-02", "carry_gbp": 90.0, "contributed_gbp": 350}
    D.run(api, CFG, state, datetime(2027, 3, 1), prices={"VWRP": 130.0})
    assert api.calls == [("buy", 3, "DCA-VWRP-2027-03-B")]   # (350 + 90) // 130 = 3
    assert state["carry_gbp"] == 50.0 and state["contributed_gbp"] == 700


def test_not_due_does_nothing():
    api = FakeIBKR()
    assert D.run(api, CFG, {"done_month": "2027-02"}, MON, prices={"VWRP": 130.0}) is None
    assert api.calls == []


def test_refused_order_is_retried_not_counted(monkeypatch):
    monkeypatch.delenv("DCA_GBP", raising=False)
    state = {}
    D.run(FakeIBKR(fail=True), CFG, state, MON, prices={"VWRP": 130.0})
    assert "done_month" not in state and state["retry"] == {"VWRP": 350.0}
    api = FakeIBKR()
    D.run(api, CFG, state, MON, prices={"VWRP": 130.0})  # next run: still due, so a fresh full plan
    assert api.calls == [("buy", 2, "DCA-VWRP-2027-02-B")] and state["done_month"] == "2027-02"


def test_whole_shares_rounds_down():
    assert D.whole_shares({"A": 259.99, "B": -140.0}, {"A": 130.0, "B": 50.0}) == {"A": 1, "B": -2}
