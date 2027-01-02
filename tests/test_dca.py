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


def test_dips_fire_once_per_level_and_respect_cash():
    dips = [{"symbol": "VWRP", "price": 139.80, "gbp": 350}, {"symbol": "VWRP", "price": 132.50, "gbp": 350}]
    buys, notes = dca.dips_hit(dips, {}, {"VWRP": 139.0}, 800)
    assert [d["price"] for d in buys] == [139.80] and notes == []
    buys, _ = dca.dips_hit(dips, {}, {"VWRP": 130.0}, 800)   # gap through both levels: both fire
    assert len(buys) == 2
    buys, notes = dca.dips_hit(dips, {"VWRP@139.80": "2027-01-04"}, {"VWRP": 130.0}, 100)
    assert buys == [] and "only £100.00" in notes[0]            # second level hit, not enough spare cash
    assert dca.dips_hit(dips, {}, {"VWRP": 142.0}, 800) == ([], [])


class FakeT212:
    orders = []

    def __init__(self, *a):
        pass

    def instruments(self):
        return [{"shortName": "VWRP", "currencyCode": "GBP", "ticker": "VWRPl_EQ"}]

    def summary(self):
        return {"cash": {"availableToTrade": 2314.81}}

    def positions(self):
        return [{"instrument": {"ticker": "VWRPl_EQ"}, "quantity": 4.9, "currentPrice": 139.5}]

    def market(self, ticker, qty):
        FakeT212.orders.append((ticker, qty))


def _run_main(monkeypatch, tmp_path, state, now, price):
    import json as _j
    monkeypatch.setattr(dca, "T212", FakeT212)
    monkeypatch.setattr(dca, "STATE", tmp_path / "s.json")
    monkeypatch.setattr(dca, "live_price_gbp", lambda s: price)
    monkeypatch.setattr(dca.notify, "send", lambda *a: None)

    class _DT(datetime):
        @classmethod
        def now(cls, tz=None):
            return now
    monkeypatch.setattr(dca, "datetime", _DT)
    for k, v in {"T212_DCA_API_KEY": "k", "T212_DCA_API_SECRET": "s", "DCA_MODE": "trade", "DCA_ENV": "live",
                 "DCA_GBP": "350", "DCA_RESERVE_GBP": "1500"}.items():
        monkeypatch.setenv(k, v)
    (tmp_path / "s.json").write_text(_j.dumps(state))
    FakeT212.orders = []
    dca.main()
    return _j.loads((tmp_path / "s.json").read_text())


def test_dip_day_buys_extra_once_without_touching_the_monthly(monkeypatch, tmp_path):
    from datetime import timezone
    now = datetime(2027, 1, 4, 9, 5, tzinfo=timezone.utc)  # Monday, January already done
    st = _run_main(monkeypatch, tmp_path, {"done_month": "2027-01", "retry": {}}, now, 139.5)
    assert len(FakeT212.orders) == 1 and abs(FakeT212.orders[0][1] * 139.5 - 350) < 1
    assert st["dips_done"] == {"VWRP@139.80": "2027-01-04"} and st["done_month"] == "2027-01"
    st2 = _run_main(monkeypatch, tmp_path, st, now, 139.5)   # same level again: nothing
    assert FakeT212.orders == [] and st2["dips_done"] == st["dips_done"]
