import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import trader_ibkr as T  # noqa: E402


class FakeAPI:
    def __init__(self, positions=None, orders=None, cash=5000.0, conids=None):
        self._pos, self._orders, self._cash = positions or {}, orders or {}, cash
        self.conids = conids or {"AAA": 101, "BBB": 102}
        self.calls = []
        self.n = 0

    def positions(self):
        return dict(self._pos)

    def open_orders(self):
        return dict(self._orders)

    def available_funds(self):
        return self._cash, {"total": 10000, "cash": self._cash, "available": self._cash, "currency": "GBP"}

    def conid(self, s):
        return self.conids.get(s)

    def _id(self):
        self.n += 1
        return str(1000 + self.n)

    def bracket(self, conid, qty, trigger, limit, stop, coid):
        self.calls.append(("bracket", conid, qty, trigger, limit, stop, coid))
        e, s = self._id(), self._id()
        self._orders[e] = {"conid": conid}
        self._orders[s] = {"conid": conid}
        return e, s

    def stop(self, conid, qty, stop, coid):
        self.calls.append(("stop", conid, qty, stop, coid))
        return self._id()

    def market_sell(self, conid, qty, coid):
        self.calls.append(("market_sell", conid, qty, coid))
        return self._id()

    def cancel(self, oid):
        self.calls.append(("cancel", oid))
        self._orders.pop(oid, None)


def latest(*rows):
    return {"rows": [dict(ticker=t, status=s, trigger=tr, stop=st, target=tg, close=c) for t, s, tr, st, tg, c in rows],
            "near_misses": []}


FX = 0.8   # £ per $


def test_places_bracket_sized_by_risk():
    api, bot = FakeAPI(), {}
    log = T.run(api, latest(("AAA", "At pivot", 100.0, 95.0, 110.0, 99.0)), bot, FX, "paper", "2026-12-21")
    kind, conid, qty, trig, limit, stop, coid = api.calls[0]
    assert kind == "bracket" and conid == 101
    assert qty == int(T.RISK_GBP / (5 * FX))           # £10 / ($5 * 0.8) = 2 shares
    assert limit == 103.0 and stop == 95.0 and coid == "SR-AAA-2026-12-21"
    assert bot["trades"]["AAA"]["state"] == "pending" and log[-1]["event"] == "entry placed"


def test_skips_wide_stop_extended_and_cooldown_and_no_cash():
    api = FakeAPI(cash=1.0)
    bot = {"cooldown": {"BBB": "2026-12-15"}}
    L = latest(("AAA", "Broke out", 100.0, 95.0, 110.0, 101.0),     # already broke out: never chase
               ("BBB", "At pivot", 100.0, 95.0, 110.0, 99.0),       # cooldown
               ("CCC", "At pivot", 100.0, 80.0, 140.0, 99.0))       # 20% stop: too wide
    T.run(api, L, bot, FX, "paper", "2026-12-21")
    assert api.calls == [] and bot["trades"] == {}
    api2 = FakeAPI(cash=1.0)
    log = T.run(api2, latest(("AAA", "At pivot", 100.0, 95.0, 110.0, 99.0)), {}, FX, "paper", "2026-12-21")
    assert api2.calls == [] and "free" in log[0]["note"]


def test_lifecycle_fill_target_exit():
    api, bot = FakeAPI(), {}
    L = latest(("AAA", "At pivot", 100.0, 95.0, 110.0, 99.0))
    T.run(api, L, bot, FX, "paper", "2026-12-21")
    t = bot["trades"]["AAA"]
    # filled next day
    api._pos = {101: {"qty": 2.0, "avg_price": 100.5, "price": 102.0}}
    api._orders.pop(t["entry_order"])
    log = T.run(api, L, bot, FX, "paper", "2026-12-22")
    assert bot["trades"]["AAA"]["state"] == "open" and log[0]["event"] == "entry filled"
    # intraday touch above target, daily close still below -> no sell
    api._pos[101]["price"] = 111.0
    T.run(api, L, bot, FX, "paper", "2026-12-23", after_close=False)
    assert bot["trades"]["AAA"]["state"] == "open" and not any(c[0] == "market_sell" for c in api.calls)
    # daily close above target -> cancel stop, market sell
    L = latest(("AAA", "At pivot", 100.0, 95.0, 110.0, 111.0))
    T.run(api, L, bot, FX, "paper", "2026-12-23")
    assert ("cancel", t["stop_order"]) in api.calls and api.calls[-1][0] == "market_sell"
    assert bot["trades"]["AAA"]["state"] == "exiting"
    # sold at next open
    api._pos = {}
    log = T.run(api, latest(), bot, FX, "paper", "2026-12-24")
    assert "AAA" not in bot["trades"] and bot["cooldown"]["AAA"] == "2026-12-24"


def test_stop_out_and_missing_stop_replaced():
    api = FakeAPI(positions={101: {"qty": 2.0, "avg_price": 100.0, "price": 98.0}})
    bot = {"trades": {"AAA": {"conid": 101, "state": "open", "qty": 2.0, "entry_price": 100.0, "trigger": 100.0,
                              "stop": 95.0, "target": 110.0, "stop_order": "999"}}}
    T.run(api, latest(), bot, FX, "paper", "2026-12-21")
    assert api.calls[0][0] == "stop"                     # 999 wasn't working -> re-placed
    api._pos = {}
    log = T.run(api, latest(), bot, FX, "paper", "2026-12-22")
    assert log[0]["event"] == "closed" and log[0]["pnl_gbp"] == round(-5 * 2 * FX, 2)


def test_pending_entry_cancelled_when_setup_drops():
    api, bot = FakeAPI(), {}
    T.run(api, latest(("AAA", "At pivot", 100.0, 95.0, 110.0, 99.0)), bot, FX, "paper", "2026-12-21")
    entry = bot["trades"]["AAA"]["entry_order"]
    log = T.run(api, latest(), bot, FX, "paper", "2026-12-22")
    assert ("cancel", entry) in api.calls and log[0]["event"] == "entry cancelled"


def test_main_skips_without_secrets(monkeypatch):
    for k in list(__import__("os").environ):
        if k.startswith("IBIND_"):
            monkeypatch.delenv(k)
    assert T.main([]) == 0


def test_refuses_live_without_flag(monkeypatch):
    class Live:
        account_id, is_paper, base_ccy = "U1234567", False, "GBP"
    for k in ("IBIND_OAUTH1A_CONSUMER_KEY", "IBIND_OAUTH1A_ACCESS_TOKEN", "IBIND_OAUTH1A_ACCESS_TOKEN_SECRET",
              "IBIND_OAUTH1A_DH_PRIME", "IBIND_OAUTH1A_SIGNATURE_KEY_FP", "IBIND_OAUTH1A_ENCRYPTION_KEY_FP"):
        monkeypatch.setenv(k, "x")
    monkeypatch.delenv("IBKR_ENV", raising=False)
    monkeypatch.setattr(T, "IBKR", lambda: Live())
    assert T.main([]) == 1


def test_adapter_parses_ibkr_payloads():
    from types import SimpleNamespace as NS

    class C:
        account_id = None
        def portfolio_accounts(self): return NS(data=[{"accountId": "DU123", "currency": "GBP"}])
        def positions(self, acct, page=0): return NS(data=[{"conid": 265598, "position": 3, "avgPrice": 190.5, "mktPrice": 195.0},
                                                          {"conid": 1, "position": 0}])
        def live_orders(self, account_id=None): return NS(data={"orders": [
            {"orderId": 11, "conid": 265598, "status": "Submitted", "side": "SELL"},
            {"orderId": 12, "conid": 265598, "status": "Filled", "side": "BUY"}]})
        def portfolio_summary(self, acct): return NS(data={"availablefunds": {"amount": 900.0},
                                                           "netliquidation": {"amount": 1000.0, "currency": "GBP"},
                                                           "totalcashvalue": {"amount": 950.0}})
    api = T.IBKR(client=C())
    assert api.is_paper and api.account_id == "DU123"
    assert api.positions() == {265598: {"qty": 3.0, "avg_price": 190.5, "price": 195.0}}
    assert list(api.open_orders()) == ["11"]
    cash, a = api.available_funds()
    assert cash == 900.0 and a["total"] == 1000.0
    assert api._ids(NS(data=[{"order_id": "77"}, {"order_id": "78"}])) == ["77", "78"]
