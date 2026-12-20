"""Swing Radar auto-trader for Trading 212.

Runs after screen.py in the daily GitHub job. It turns the screen's setups into
real orders on Trading 212, using the same plan the page shows:

  entry   buy stop-limit at the trigger (pivot + 0.1%), limit = trigger + 3%
          so it never chases a big gap up
  stop    once filled, a sell stop at the screen's stop level (good till cancelled)
  target  when a daily close is at or above the 2R target, the stop is cancelled
          and the position is sold at the next open (market order)
  size    quantity = RISK_GBP / (trigger - stop), converted to GBP, so a stop-out
          loses about RISK_GBP before costs and gaps
  limits  at most MAX_OPEN trades open or pending; only fresh setups
          ("At pivot" / "Near pivot"), never ones that already broke out

SAFETY
- Uses the DEMO (practice money) account unless the repo variable T212_ENV is
  set to exactly "live". Changing that is your decision, made in GitHub.
- Needs repo secrets T212_API_KEY and T212_API_SECRET. With no keys it does nothing.
- Order endpoints are not idempotent, so every order it places is recorded in
  docs/bot.json before the next one, and nothing is ever re-sent blindly.
- Educational tool. Not financial advice. Capital at risk.
"""

from __future__ import annotations

import base64
import csv
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DOCS = ROOT / "docs"
LATEST_FILE = DOCS / "latest.json"
BOT_FILE = DOCS / "bot.json"
TRADES_FILE = DOCS / "trades.csv"

RISK_GBP = float(os.environ.get("RISK_GBP") or 10)
MAX_OPEN = int(os.environ.get("MAX_OPEN") or 5)
CHASE_LIMIT = 0.03          # buy limit = trigger + 3%
MAX_RISK_PCT = 0.08         # never take a stop wider than 8% (matches the screen)
MIN_QTY = 0.01
TRADE_FIELDS = ["date", "env", "ticker", "event", "qty", "price", "trigger", "stop", "target", "pnl_gbp", "note"]
ENTRY_STATUSES = {"At pivot", "Near pivot"}


# ---------------------------------------------------------------- broker client
class T212:
    """Minimal Trading 212 Public API v0 client (HTTP Basic auth: key + secret)."""

    def __init__(self, key: str, secret: str, env: str):
        host = "live" if env == "live" else "demo"
        self.base = f"https://{host}.trading212.com/api/v0"
        self.auth = "Basic " + base64.b64encode(f"{key}:{secret}".encode()).decode()
        self._legacy = key  # older Trading 212 keys use the raw key as the header
        self._last: dict[str, float] = {}

    def _call(self, method: str, path: str, body: dict | None = None, gap: float = 2.2):
        # simple per-endpoint pacing to stay inside the documented rate limits
        key = path.split("?")[0].rstrip("/0123456789")
        wait = self._last.get(key, 0) + gap - time.time()
        if wait > 0:
            time.sleep(wait)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Authorization": self.auth, "Content-Type": "application/json"})
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    self._last[key] = time.time()
                    raw = r.read().decode()
                    return json.loads(raw) if raw else None
            except urllib.error.HTTPError as e:
                self._last[key] = time.time()
                if e.code == 401 and method == "GET" and self._legacy and self.auth != self._legacy:
                    print("Trader: key+secret login refused, trying the older key-only login")
                    self.auth = self._legacy
                    req.add_header("Authorization", self.auth)  # replaces the header
                    continue
                if e.code == 401:
                    raise RuntimeError(f"{method} {path} -> HTTP 401: login refused. Check the key is from the "
                                       f"{'PRACTICE' if 'demo' in self.base else 'REAL-MONEY'} account and that "
                                       "T212_API_KEY / T212_API_SECRET are not swapped.") from None
                if e.code == 429 and method == "GET" and attempt < 2:  # only GETs are safe to retry
                    time.sleep(6)
                    continue
                raise RuntimeError(f"{method} {path} -> HTTP {e.code}: {e.read().decode()[:300]}") from None

    def summary(self):
        return self._call("GET", "/equity/account/summary", gap=5.5)

    def instruments(self):
        return self._call("GET", "/equity/metadata/instruments", gap=0)

    def positions(self):
        return self._call("GET", "/equity/positions", gap=1.2)

    def orders(self):
        return self._call("GET", "/equity/orders", gap=1.2)

    def cancel(self, order_id):
        return self._call("DELETE", f"/equity/orders/{order_id}")

    def stop_limit(self, ticker, qty, stop, limit):
        return self._call("POST", "/equity/orders/stop_limit", {
            "ticker": ticker, "quantity": qty, "stopPrice": stop, "limitPrice": limit,
            "timeValidity": "GOOD_TILL_CANCEL"})

    def stop(self, ticker, qty, stop):
        return self._call("POST", "/equity/orders/stop", {
            "ticker": ticker, "quantity": qty, "stopPrice": stop, "timeValidity": "GOOD_TILL_CANCEL"})

    def market(self, ticker, qty):
        return self._call("POST", "/equity/orders/market", {"ticker": ticker, "quantity": qty})


# ---------------------------------------------------------------- helpers
def gbp_per_usd() -> float:
    """GBP value of 1 USD (Yahoo GBPUSD=X close)."""
    import yfinance as yf
    px = yf.download("GBPUSD=X", period="5d", interval="1d", progress=False, auto_adjust=False)
    usd_per_gbp = float(px["Close"].dropna().to_numpy().ravel()[-1])
    if not 0.8 < usd_per_gbp < 2.5:
        raise RuntimeError(f"odd GBPUSD rate {usd_per_gbp}")
    return 1 / usd_per_gbp


def t212_ticker_map(instruments: list[dict]) -> dict[str, str]:
    """Yahoo symbol -> Trading 212 ticker, US stocks priced in USD only."""
    out = {}
    for i in instruments:
        t = i.get("ticker", "")
        if i.get("type") == "STOCK" and i.get("currencyCode") == "USD" and t.endswith("_US_EQ"):
            sym = (i.get("shortName") or t.split("_")[0]).upper().replace(".", "-")
            out.setdefault(sym, t)
    return out


def log_trade(rows: list[dict]) -> None:
    if not rows:
        return
    new = not TRADES_FILE.exists()
    with TRADES_FILE.open("a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=TRADE_FIELDS)
        if new:
            w.writeheader()
        w.writerows(rows)


def floor_qty(q: float) -> float:
    return round(math.floor(q / MIN_QTY + 1e-9) * MIN_QTY, 2)


COOLDOWN_DAYS = 14          # no re-entry into a ticker this soon after any exit


def days_between(a: str, b: str) -> int:
    try:
        return (datetime.fromisoformat(b) - datetime.fromisoformat(a)).days
    except ValueError:
        return 0


# ---------------------------------------------------------------- main logic
def run(api, latest: dict, bot: dict, fx: float, env: str, today: str) -> list[dict]:
    """One daily pass. Returns the activity log (also written to trades.csv)."""
    log: list[dict] = []
    trades = bot.setdefault("trades", {})
    cooldown = bot.setdefault("cooldown", {})
    skips = bot.setdefault("skips", {})

    def note(ticker, event, t, qty="", price="", pnl="", msg=""):
        if event == "skipped":
            if skips.get(ticker) == msg.split(",")[0].split("needs")[0]:
                return
            skips[ticker] = msg.split(",")[0].split("needs")[0]
        log.append({"date": today, "env": env, "ticker": ticker, "event": event, "qty": qty, "price": price,
                    "trigger": t.get("trigger", ""), "stop": t.get("stop", ""), "target": t.get("target", ""),
                    "pnl_gbp": pnl, "note": msg})
        print(f"  {event:>14} {ticker} {qty} {price} {msg}")

    positions = {p["instrument"]["ticker"] if "instrument" in p else p.get("ticker"): p for p in (api.positions() or [])}
    pending = {o["id"]: o for o in (api.orders() or [])}
    rows = {r["ticker"]: r for r in latest.get("rows", [])}
    closes = {r["ticker"]: r["close"] for r in latest.get("rows", [])}
    closes.update({m["ticker"]: m["close"] for m in latest.get("near_misses", [])})

    # 1. reconcile what we already have
    for sym, t in list(trades.items()):
        tk = t["t212"]
        pos = positions.get(tk)
        held = float(pos["quantity"]) if pos else 0.0

        if t["state"] == "pending":
            if held > 0:  # entry filled
                t.update(state="open", qty=held, entry_price=float(pos.get("averagePricePaid") or t["trigger"]),
                         opened=today)
                note(sym, "entry filled", t, held, t["entry_price"])
            elif t["entry_order"] not in pending:  # cancelled, rejected or expired
                note(sym, "entry gone", t, msg="order no longer pending; dropped")
                del trades[sym]
                continue
            elif sym not in rows or rows[sym]["status"] not in ENTRY_STATUSES:
                api.cancel(t["entry_order"])
                note(sym, "entry cancelled", t, msg="setup no longer on the list")
                del trades[sym]
                continue

        if t["state"] == "open":
            if held <= 0:  # stop hit (or sold by hand)
                exit_px = t["stop"]
                pnl = round((exit_px - t["entry_price"]) * t["qty"] * fx, 2)
                note(sym, "closed", t, t["qty"], exit_px, pnl, "position gone: stop hit or sold manually")
                cooldown[sym] = today
                del trades[sym]
                continue
            avail = float(pos.get("quantityAvailableForTrading") or held)
            price = float(pos.get("currentPrice") or closes.get(sym) or 0)
            if t.get("stop_order") and t["stop_order"] not in pending and avail > 0 and price > t["stop"]:
                t["stop_order"] = None  # stop order vanished (rejected/expired) -> re-place below
            if price >= t["target"]:
                if t.get("stop_order") in pending:
                    api.cancel(t["stop_order"])
                    time.sleep(2)
                o = api.market(tk, -held)
                pnl = round((price - t["entry_price"]) * held * fx, 2)
                t.update(state="exiting", exit_order=o.get("id") if o else None, exit_day=today)
                note(sym, "target sell", t, held, price, pnl, "market sell at next open")
            elif not t.get("stop_order"):
                o = api.stop(tk, -avail, round(t["stop"], 2))
                t["stop_order"] = o.get("id") if o else None
                note(sym, "stop placed", t, avail, t["stop"])

        if t["state"] == "exiting" and held <= 0 and t.get("exit_day") != today:
            note(sym, "exit filled", t)
            cooldown[sym] = today
            del trades[sym]

    # 2. new entries
    active = len(trades)
    summary = api.summary() or {}
    cash = float((summary.get("cash") or {}).get("availableToTrade") or 0)
    tmap = None
    for sym, r in rows.items():
        if active >= MAX_OPEN:
            break
        if sym in trades or r["status"] not in ENTRY_STATUSES:
            continue
        if sym in cooldown and days_between(cooldown[sym], today) < COOLDOWN_DAYS:
            continue
        trigger, stop, target = float(r["trigger"]), float(r["stop"]), float(r["target"])
        risk_per_share = trigger - stop
        if risk_per_share <= 0 or risk_per_share / trigger > MAX_RISK_PCT:
            note(sym, "skipped", {"trigger": trigger, "stop": stop, "target": target},
                 msg=f"stop {risk_per_share / trigger:.1%} away (max {MAX_RISK_PCT:.0%})")
            continue
        if tmap is None:
            tmap = t212_ticker_map(api.instruments() or [])
        tk = tmap.get(sym)
        if not tk:
            note(sym, "skipped", {"trigger": trigger, "stop": stop, "target": target}, msg="not tradable on Trading 212")
            continue
        qty = floor_qty(RISK_GBP / (risk_per_share * fx))
        cost_gbp = qty * trigger * (1 + CHASE_LIMIT) * fx
        if qty < MIN_QTY or cost_gbp > cash:
            note(sym, "skipped", {"trigger": trigger, "stop": stop, "target": target}, qty,
                 msg=f"needs ~£{cost_gbp:.0f}, £{cash:.0f} free")
            continue
        try:
            o = api.stop_limit(tk, qty, round(trigger, 2), round(trigger * (1 + CHASE_LIMIT), 2))
        except RuntimeError as e:
            note(sym, "order refused", {"trigger": trigger, "stop": stop, "target": target}, qty, msg=str(e)[:160])
            continue
        trades[sym] = {"t212": tk, "state": "pending", "entry_order": o.get("id") if o else None,
                       "qty": qty, "trigger": trigger, "stop": stop, "target": target, "placed": today}
        BOT_FILE.write_text(json.dumps(bot, indent=1))  # record before the next order (orders aren't idempotent)
        cash -= cost_gbp
        active += 1
        note(sym, "entry placed", trades[sym], qty, trigger, msg=f"buy stop-limit, ~£{cost_gbp:.0f}")

    bot["last_run"] = today
    bot["env"] = env
    bot["cash_gbp"] = round(cash, 2)
    return log


def main() -> int:
    key, secret = os.environ.get("T212_API_KEY", ""), os.environ.get("T212_API_SECRET", "")
    if not key or not secret:
        print("Trader: no Trading 212 keys set (T212_API_KEY / T212_API_SECRET), skipping.")
        return 0
    env = "live" if os.environ.get("T212_ENV", "").strip().lower() == "live" else "demo"
    latest = json.loads(LATEST_FILE.read_text())
    bot = json.loads(BOT_FILE.read_text()) if BOT_FILE.exists() else {}
    if bot.get("env") and bot["env"] != env:
        print(f"Trader: switching {bot['env']} -> {env}; starting a fresh trade book (old one archived).")
        BOT_FILE.rename(DOCS / f"bot-{bot['env']}-archive.json")
        bot = {}
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    print(f"Trader ({env.upper()}): risk £{RISK_GBP:.0f}/trade, max {MAX_OPEN} open")
    api = T212(key, secret, env)
    try:
        fx = gbp_per_usd()
        log = run(api, latest, bot, fx, env, today)
    except Exception as e:
        print(f"Trader: FAILED ({e}). No further orders sent this run.")
        bot["env"] = env
        bot.setdefault("errors", []).append({"date": today, "error": str(e)[:300]})
        bot["errors"] = bot["errors"][-10:]
        BOT_FILE.write_text(json.dumps(bot, indent=1))
        return 1
    bot["last_log"] = log
    BOT_FILE.write_text(json.dumps(bot, indent=1))
    log_trade(log)
    print(f"Trader: {len(bot.get('trades', {}))} trades open or pending, {len(log)} actions")
    return 0


if __name__ == "__main__":
    sys.exit(main())
