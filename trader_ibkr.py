"""Swing Radar auto-trader for Interactive Brokers (Web API, headless OAuth 1.0a).

Same plan as trader.py (Trading 212), with one upgrade: the entry goes in as a
BRACKET, so the stop-loss is attached at the broker from the moment of entry
instead of waiting for the next run.

  entry   buy stop-limit at the trigger, limit = trigger + 3% (never chases a gap)
  stop    child sell stop at the screen's stop, active as soon as the entry fills
  target  when a check sees the price at or above the 2R target (the live price in the
          daytime runs, the close in the evening run), the stop is cancelled and the
          position is sold with a market order (at the next open if the market is shut)
  size    whole shares = RISK_GBP / (trigger - stop), converted to GBP
  limits  at most MAX_OPEN trades; only fresh setups ("At pivot" / "Near pivot");
          14-day cooldown after any exit

SAFETY
- Runs only when the IBKR_* secrets exist. With none, it does nothing.
- Paper by default. IBKR paper accounts have ids starting "DU". If the account is
  NOT a paper account, the bot refuses to trade unless the repository variable
  IBKR_ENV is exactly "live". Changing that is your decision, made in GitHub.
- Every order carries a client order id (cOID) built from ticker + date, so a
  re-run can't double-submit: IBKR rejects a repeated cOID.
- The bot's book is saved to docs/bot_ibkr.json before the next order is sent.
- Educational tool. Not financial advice. Capital at risk.

python trader_ibkr.py           daily run
python trader_ibkr.py --check   connection test only: logs in, reads the account,
                                looks up a contract, previews (what-if) an order.
                                Places NOTHING.
"""
from __future__ import annotations

import csv
import json
import math
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import notify

ROOT = Path(__file__).resolve().parent
DOCS = ROOT / "docs"
LATEST_FILE = DOCS / "latest.json"
BOT_FILE = DOCS / "bot_ibkr.json"
TRADES_FILE = DOCS / "trades_ibkr.csv"

# Own budget so a bigger paper size never changes the real-money Trading 212 bot
RISK_GBP = float(os.environ.get("IBKR_RISK_GBP") or os.environ.get("RISK_GBP") or 10)
MAX_OPEN = int(os.environ.get("MAX_OPEN") or 5)
CHASE_LIMIT = 0.03
MAX_RISK_PCT = 0.08
COOLDOWN_DAYS = 14
ENTRY_STATUSES = {"At pivot", "Near pivot"}
DONE_STATUSES = {"filled", "cancelled", "inactive", "apicancelled"}
TRADE_FIELDS = ["date", "env", "ticker", "event", "qty", "price", "trigger", "stop", "target", "pnl_gbp", "note"]


# ── broker adapter ───────────────────────────────────────────────────────────
class IBKR:
    """Thin wrapper over IBind's IbkrClient, returning plain dicts the logic can use."""

    def __init__(self, client=None):
        if client is None:
            from ibind import IbkrClient
            client = IbkrClient(use_oauth=True)  # reads IBIND_* env vars
        self.c = client
        accts = self.c.portfolio_accounts().data or []
        if not accts:
            raise RuntimeError("logged in, but IBKR returned no accounts")
        self.account_id = accts[0].get("accountId") or accts[0].get("id")
        self.c.account_id = self.account_id
        self.base_ccy = accts[0].get("currency") or "GBP"
        self._conids: dict[str, int] = {}

    @property
    def is_paper(self) -> bool:
        return str(self.account_id).upper().startswith("DU")

    def conid(self, symbol: str) -> int | None:
        if symbol not in self._conids:
            try:
                res = self.c.stock_conid_by_symbol(symbol.replace("-", " "))
                self._conids[symbol] = int(list(res.data.values())[0])
            except Exception as e:
                print(f"  conid lookup failed for {symbol}: {str(e)[:120]}")
                return None
        return self._conids[symbol]

    def positions(self) -> dict[int, dict]:
        out = {}
        page = 0
        while True:
            rows = self.c.positions(self.account_id, page=page).data or []
            for p in rows:
                qty = float(p.get("position") or 0)
                if qty:
                    out[int(p["conid"])] = {"qty": qty, "avg_price": float(p.get("avgPrice") or p.get("avgCost") or 0),
                                            "price": float(p.get("mktPrice") or 0)}
            if len(rows) < 100:
                return out
            page += 1

    def open_orders(self) -> dict[str, dict]:
        # The first call after login can come back empty while IBKR builds the list.
        data = {}
        for _ in range(2):
            data = self.c.live_orders(account_id=self.account_id).data or {}
            if data.get("orders"):
                break
            time.sleep(1.5)
        out = {}
        for o in data.get("orders") or []:
            if str(o.get("status", "")).lower() in DONE_STATUSES:
                continue
            out[str(o["orderId"])] = {"conid": int(o.get("conid") or 0), "side": o.get("side"),
                                      "status": o.get("status"), "ref": o.get("order_ref")}
        return out

    def available_funds(self) -> tuple[float, dict]:
        s = self.c.portfolio_summary(self.account_id).data or {}
        val = lambda k: (s.get(k) or {}).get("amount")  # noqa: E731
        return float(val("availablefunds") or 0), {
            "total": val("netliquidation"), "cash": val("totalcashvalue"), "available": val("availablefunds"),
            "currency": (s.get("netliquidation") or {}).get("currency") or self.base_ccy}

    def _order(self, conid, side, qty, order_type, coid, price=None, aux=None, parent=None, tif="GTC"):
        from ibind import OrderRequest
        return OrderRequest(conid=conid, side=side, quantity=qty, order_type=order_type, acct_id=self.account_id,
                            price=price, aux_price=aux, coid=coid, parent_id=parent, tif=tif)

    def _answers(self):
        from ibind import QuestionType
        return {q: True for q in QuestionType}

    def _ids(self, res) -> list[str]:
        data = res.data if hasattr(res, "data") else res
        return [str(d.get("order_id")) for d in (data or []) if isinstance(d, dict) and d.get("order_id")]

    def bracket(self, conid, qty, trigger, limit, stop, coid) -> tuple[str | None, str | None]:
        """Buy stop-limit with an attached sell stop. Returns (entry_id, stop_id)."""
        parent = self._order(conid, "BUY", qty, "STP LMT", coid, price=limit, aux=trigger)
        # IBKR links a bracket child through parentId only; the child gets no cOID of its own
        child = self._order(conid, "SELL", qty, "STP", None, price=stop, parent=coid)
        ids = self._ids(self.c.place_order([parent, child], self._answers(), self.account_id))
        return (ids[0] if ids else None), (ids[1] if len(ids) > 1 else None)

    def stop(self, conid, qty, stop, coid) -> str | None:
        ids = self._ids(self.c.place_order(self._order(conid, "SELL", qty, "STP", coid, price=stop),
                                           self._answers(), self.account_id))
        return ids[0] if ids else None

    def conid_on(self, symbol: str, exchanges=("LSEETF", "LSE")) -> int | None:
        """Conid of a non-US listing (e.g. a London UCITS ETF). IBind filters to US contracts
        by default, so this asks for the raw list and picks the first matching exchange."""
        key = f"{symbol}@{'/'.join(exchanges)}"
        if key not in self._conids:
            res = self.c.security_stocks_by_symbol(symbol, default_filtering=False).data or {}
            found = [(c.get("exchange"), c.get("conid")) for inst in res.get(symbol, []) for c in inst.get("contracts", [])]
            for ex in exchanges:
                hit = next((cid for e, cid in found if e == ex), None)
                if hit:
                    self._conids[key] = int(hit)
                    break
            else:
                raise RuntimeError(f"{symbol} not found on {exchanges} at IBKR (found {found[:6]})")
        return self._conids[key]

    def market_buy(self, conid, qty, coid) -> str | None:
        ids = self._ids(self.c.place_order(self._order(conid, "BUY", qty, "MKT", coid, tif="DAY"),
                                           self._answers(), self.account_id))
        return ids[0] if ids else None

    def market_sell(self, conid, qty, coid) -> str | None:
        ids = self._ids(self.c.place_order(self._order(conid, "SELL", qty, "MKT", coid, tif="DAY"),
                                           self._answers(), self.account_id))
        return ids[0] if ids else None

    def cancel(self, order_id):
        return self.c.cancel_order(order_id, self.account_id)

    def whatif(self, conid, qty, price):
        return self.c.whatif_order(self._order(conid, "BUY", qty, "LMT", f"check-{int(time.time())}", price=price),
                                   self.account_id).data


# ── helpers ──────────────────────────────────────────────────────────────────
def gbp_per_usd() -> float:
    import yfinance as yf
    px = yf.download("GBPUSD=X", period="5d", interval="1d", progress=False, auto_adjust=False)
    usd_per_gbp = float(px["Close"].dropna().to_numpy().ravel()[-1])
    if not 0.8 < usd_per_gbp < 2.5:
        raise RuntimeError(f"odd GBPUSD rate {usd_per_gbp}")
    return 1 / usd_per_gbp


def days_between(a: str, b: str) -> int:
    try:
        return (datetime.fromisoformat(b) - datetime.fromisoformat(a)).days
    except ValueError:
        return 0


def log_trade(rows: list[dict]) -> None:
    if not rows:
        return
    new = not TRADES_FILE.exists()
    with TRADES_FILE.open("a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=TRADE_FIELDS)
        if new:
            w.writeheader()
        w.writerows(rows)


# ── daily logic ──────────────────────────────────────────────────────────────
def run(api, latest: dict, bot: dict, fx: float, env: str, today: str, save=lambda: None) -> list[dict]:
    log: list[dict] = []
    trades = bot.setdefault("trades", {})
    cooldown = bot.setdefault("cooldown", {})

    def note(sym, event, t, qty="", price="", pnl="", msg=""):
        log.append({"date": today, "env": env, "ticker": sym, "event": event, "qty": qty, "price": price,
                    "trigger": t.get("trigger", ""), "stop": t.get("stop", ""), "target": t.get("target", ""),
                    "pnl_gbp": pnl, "note": msg})
        print(f"  {event:>15} {sym} {qty} {price} {msg}")

    positions = api.positions()
    orders = api.open_orders()
    rows = {r["ticker"]: r for r in latest.get("rows", [])}
    closes = {r["ticker"]: r["close"] for r in latest.get("rows", [])}
    closes.update({m["ticker"]: m["close"] for m in latest.get("near_misses", [])})

    # 1. reconcile the book with the broker
    for sym, t in list(trades.items()):
        pos = positions.get(t["conid"])
        held = pos["qty"] if pos else 0.0

        if t["state"] == "pending":
            if held > 0:
                t.update(state="open", qty=held, entry_price=pos["avg_price"] or t["trigger"], opened=today)
                note(sym, "entry filled", t, held, t["entry_price"])
            elif t.get("entry_order") not in orders:
                note(sym, "entry gone", t, msg="entry no longer working (cancelled, rejected or expired)")
                if t.get("stop_order") in orders:
                    api.cancel(t["stop_order"])
                del trades[sym]
                continue
            elif sym not in rows or rows[sym]["status"] not in ENTRY_STATUSES:
                api.cancel(t["entry_order"])  # cancelling the parent cancels its attached stop
                note(sym, "entry cancelled", t, msg="setup no longer on the list")
                del trades[sym]
                continue

        if t["state"] == "open":
            if held <= 0:
                pnl = round((t["stop"] - t["entry_price"]) * t["qty"] * fx, 2)
                note(sym, "closed", t, t["qty"], t["stop"], pnl, "position gone: stop hit or sold by hand")
                cooldown[sym] = today
                del trades[sym]
                continue
            # Same rule as the Trading 212 bot: a touch of the target at any check takes the 2R.
            price = (pos or {}).get("price") or closes.get(sym) or 0
            if price >= t["target"]:
                if t.get("stop_order") in orders:
                    api.cancel(t["stop_order"])
                    time.sleep(1)
                oid = api.market_sell(t["conid"], held, f"SR-{sym}-{today}-TP")
                pnl = round((price - t["entry_price"]) * held * fx, 2)
                t.update(state="exiting", exit_order=oid, exit_day=today)
                note(sym, "target sell", t, held, price, pnl, "market sell")
            elif t.get("stop_order") not in orders:
                oid = api.stop(t["conid"], held, t["stop"], f"SR-{sym}-{today}-SL")
                t["stop_order"] = oid
                note(sym, "stop re-placed", t, held, t["stop"], msg="attached stop was missing")

        if t["state"] == "exiting" and held <= 0 and t.get("exit_day") != today:
            note(sym, "exit filled", t)
            cooldown[sym] = today
            del trades[sym]

    # 2. new entries
    cash, account = api.available_funds()
    bot["account"] = account
    active = len(trades)
    for sym, r in rows.items():
        if active >= MAX_OPEN:
            break
        if sym in trades or r["status"] not in ENTRY_STATUSES:
            continue
        if sym in cooldown and days_between(cooldown[sym], today) < COOLDOWN_DAYS:
            continue
        trigger, stop, target = float(r["trigger"]), float(r["stop"]), float(r["target"])
        lvl = {"trigger": trigger, "stop": stop, "target": target}
        risk = trigger - stop
        if risk <= 0 or risk / trigger > MAX_RISK_PCT:
            continue
        qty = int(math.floor(RISK_GBP / (risk * fx) + 1e-9))
        limit = round(trigger * (1 + CHASE_LIMIT), 2)
        cost = qty * limit * fx
        if qty < 1:
            note(sym, "skipped", lvl, msg=f"risk budget £{RISK_GBP:.0f} buys less than 1 share")
            continue
        if cost > cash:
            note(sym, "skipped", lvl, qty, msg=f"needs ~£{cost:.0f}, £{cash:.0f} free")
            continue
        conid = api.conid(sym)
        if not conid:
            note(sym, "skipped", lvl, msg="no IBKR contract found")
            continue
        coid = f"SR-{sym}-{today}"
        try:
            entry_id, stop_id = api.bracket(conid, qty, round(trigger, 2), limit, round(stop, 2), coid)
        except Exception as e:
            note(sym, "order refused", lvl, qty, msg=str(e)[:160])
            continue
        trades[sym] = {"conid": conid, "state": "pending", "entry_order": entry_id, "stop_order": stop_id,
                       "qty": qty, "trigger": trigger, "stop": stop, "target": target, "placed": today, "coid": coid}
        save()  # record before the next order
        cash -= cost
        active += 1
        note(sym, "entry placed", trades[sym], qty, trigger, msg=f"bracket: buy stop-limit + stop, ~£{cost:.0f}")

    bot["last_run"] = today
    bot["env"] = env
    return log


def secrets_present() -> bool:
    return all(os.environ.get(k) for k in ("IBIND_OAUTH1A_CONSUMER_KEY", "IBIND_OAUTH1A_ACCESS_TOKEN",
                                           "IBIND_OAUTH1A_ACCESS_TOKEN_SECRET", "IBIND_OAUTH1A_DH_PRIME",
                                           "IBIND_OAUTH1A_SIGNATURE_KEY_FP", "IBIND_OAUTH1A_ENCRYPTION_KEY_FP"))


def check(api) -> int:
    """Connection test. Places nothing."""
    acct = str(api.account_id)
    print(f"✓ Logged in. Account {acct[:2]}…{acct[-3:]} ({'PAPER' if api.is_paper else 'LIVE'}), base {api.base_ccy}")
    cash, a = api.available_funds()
    print(f"✓ Account summary: net liquidation {a['total']} {a['currency']}, available {cash}")
    print(f"✓ Positions: {len(api.positions())}   Open orders: {len(api.open_orders())}")
    conid = api.conid("AAPL")
    print(f"✓ Contract lookup: AAPL -> conid {conid}")
    if conid:
        try:
            w = api.whatif(conid, 1, 1.00)  # 1 share at $1: preview only, never sent
            print(f"✓ Order preview (what-if, NOT placed): {json.dumps(w)[:300]}")
        except Exception as e:
            print(f"⚠ Order preview failed: {str(e)[:200]}")
    print("Connection test finished. No orders were placed.")
    return 0


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not secrets_present():
        print("IBKR: OAuth secrets not set, skipping.")
        return 0
    api = IBKR()
    if "--check" in argv:
        return check(api)
    env = "paper" if api.is_paper else "live"
    if env == "live" and os.environ.get("IBKR_ENV", "").strip().lower() != "live":
        print("IBKR: this is a REAL-MONEY account and IBKR_ENV is not 'live'. Refusing to trade.")
        return 1
    latest = json.loads(LATEST_FILE.read_text())
    bot = json.loads(BOT_FILE.read_text()) if BOT_FILE.exists() else {}
    if bot.get("env") and bot["env"] != env:
        BOT_FILE.rename(DOCS / f"bot_ibkr-{bot['env']}-archive.json")
        bot = {}
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    print(f"IBKR trader ({env.upper()}): risk £{RISK_GBP:.0f}/trade, max {MAX_OPEN} open")
    save = lambda: BOT_FILE.write_text(json.dumps(bot, indent=1))  # noqa: E731
    try:
        log = run(api, latest, bot, gbp_per_usd(), env, today, save)
    except Exception as e:
        print(f"IBKR trader FAILED ({e}). No further orders sent this run.")
        notify.send(f"Swing Radar · IBKR ({env}) FAILED", [str(e)[:300]])
        bot.setdefault("errors", []).append({"date": today, "error": str(e)[:300]})
        bot["errors"] = bot["errors"][-10:]
        save()
        return 1
    bot["last_log"] = log
    save()
    log_trade(log)
    notify.send(f"Swing Radar · IBKR ({env})", notify.lines(log))
    print(f"IBKR trader: {len(bot.get('trades', {}))} trades open or pending, {len(log)} actions")
    return 0


if __name__ == "__main__":
    sys.exit(main())
