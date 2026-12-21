"""Swing Radar auto-trader for Trading 212.

Runs after screen.py in the daily GitHub job. It turns the screen's setups into
real orders on Trading 212, using the same plan the page shows:

  entry   buy stop-limit at the trigger (pivot + 0.1%), limit = trigger + 3%
          so it never chases a big gap up
  stop    once filled, a sell stop at the screen's stop level (good till cancelled)
  target  when a check sees the price at or above the 2R target (the live price in the
          daytime runs, the close in the evening run), the stop is cancelled and the
          position is sold with a market order (at the next open if the market is shut)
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

import notify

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
                note(sym, "target sell", t, held, price, pnl, "market sell")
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
    inv = summary.get("investments") or {}
    bot["account"] = {"total": summary.get("totalValue"), "cash": (summary.get("cash") or {}).get("availableToTrade"),
                      "reserved": (summary.get("cash") or {}).get("reservedForOrders"),
                      "invested": inv.get("currentValue"), "cost": inv.get("totalCost"),
                      "realized": inv.get("realizedProfitLoss"), "unrealized": inv.get("unrealizedProfitLoss"),
                      "currency": summary.get("currency")}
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


# ---------------------------------------------------------------- recap: equity curve, journal, page
EQUITY_FILE = DOCS / "equity.csv"
JOURNAL_FILE = DOCS / "journal.csv"
LOG_PAGE = DOCS / "log.html"
EQUITY_FIELDS = ["date", "env", "total_gbp", "cash_gbp", "invested_gbp", "realized_gbp", "unrealized_gbp", "open_trades"]
JOURNAL_FIELDS = ["ticker", "env", "status", "opened", "entry", "qty", "stop", "target", "closed", "exit", "pnl_gbp", "r_multiple"]


def read_csv(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(newline="") as f:
        return list(csv.DictReader(f))


def write_csv(path: Path, fields: list[str], rows: list[dict]) -> None:
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def snapshot_equity(bot: dict, env: str, today: str) -> None:
    """One row per day (the latest run of the day wins): the real account numbers."""
    a = bot.get("account") or {}
    if a.get("total") is None:
        return
    rows = [r for r in read_csv(EQUITY_FILE) if not (r["date"] == today and r["env"] == env)]
    rnd = lambda x: "" if x is None else round(float(x), 2)  # noqa: E731
    rows.append({"date": today, "env": env, "total_gbp": rnd(a.get("total")), "cash_gbp": rnd(a.get("cash")),
                 "invested_gbp": rnd(a.get("invested")), "realized_gbp": rnd(a.get("realized")),
                 "unrealized_gbp": rnd(a.get("unrealized")), "open_trades": len(bot.get("trades", {}))})
    rows.sort(key=lambda r: r["date"])
    write_csv(EQUITY_FILE, EQUITY_FIELDS, rows)


def build_journal(bot: dict) -> list[dict]:
    """One row per trade, rebuilt from trades.csv (closed) plus bot.json (open / pending)."""
    journal, open_ = [], {}
    for e in read_csv(TRADES_FILE):
        key = (e["env"], e["ticker"])
        if e["event"] == "entry placed":
            open_[key] = {"ticker": e["ticker"], "env": e["env"], "status": "pending", "opened": e["date"],
                          "entry": "", "qty": e["qty"], "stop": e["stop"], "target": e["target"]}
        elif e["event"] == "entry filled" and key in open_:
            open_[key].update(status="open", opened=e["date"], entry=e["price"], qty=e["qty"])
        elif e["event"] in ("entry gone", "entry cancelled") and key in open_:
            open_.pop(key)
        elif e["event"] in ("closed", "target sell") and key in open_:
            t = open_.pop(key)
            entry, exit_ = float(t["entry"] or 0), float(e["price"] or 0)
            risk = entry - float(t["stop"] or 0)
            t.update(status="won" if e["event"] == "target sell" else ("won" if exit_ > entry else "lost"),
                     closed=e["date"], exit=e["price"], pnl_gbp=e["pnl_gbp"],
                     r_multiple=round((exit_ - entry) / risk, 2) if risk > 0 and entry else "")
            journal.append(t)
    journal += list(open_.values())
    write_csv(JOURNAL_FILE, JOURNAL_FIELDS, journal)
    return journal


def render_log_page(bot: dict, env: str, journal: list[dict]) -> None:
    eq = [r for r in read_csv(EQUITY_FILE) if r["env"] == env]
    closed = [j for j in journal if j["status"] in ("won", "lost")]
    wins = sum(j["status"] == "won" for j in closed)
    pnl = sum(float(j["pnl_gbp"] or 0) for j in closed)
    rs = [float(j["r_multiple"]) for j in closed if j.get("r_multiple") not in ("", None)]
    a = bot.get("account") or {}
    first = float(eq[0]["total_gbp"]) if eq else None
    now = float(eq[-1]["total_gbp"]) if eq else None
    chg = f"{(now - first):+.2f}" if first is not None else "–"
    stats = [("Account value", f"£{now:,.2f}" if now is not None else "–"), ("Since start", f"£{chg}"),
             ("Closed trades", str(len(closed))), ("Win rate", f"{wins / len(closed):.0%}" if closed else "–"),
             ("Realised P&L", f"£{pnl:+.2f}"), ("Average R", f"{sum(rs) / len(rs):+.2f}R" if rs else "–")]
    tiles = "".join(f"<div class='tile'><span>{k}</span><b>{v}</b></div>" for k, v in stats)
    colour = {"won": "#0F766E", "lost": "#7C2D12", "open": "#B45309", "pending": "#5A5F66"}
    rows = "".join(
        f"<tr><th scope='row'>{j['ticker']}</th><td><span class='chip' style='color:{colour.get(j['status'], '#333')}'>{j['status']}</span></td>"
        f"<td>{j['opened']}</td><td>{j.get('entry') or '–'}</td><td>{j['qty']}</td><td>{j['stop']}</td><td>{j['target']}</td>"
        f"<td>{j.get('closed') or '–'}</td><td>{j.get('exit') or '–'}</td><td>{j.get('pnl_gbp') or '–'}</td><td>{j.get('r_multiple') or '–'}</td></tr>"
        for j in reversed(journal)) or "<tr><td colspan='11'>No trades yet.</td></tr>"
    labels = json.dumps([r["date"] for r in eq])
    values = json.dumps([float(r["total_gbp"]) for r in eq])
    env_label = "LIVE · real money" if env == "live" else "DEMO · practice money"
    LOG_PAGE.write_text(f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Swing Radar · Trade log</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js"></script>
<style>
body{{margin:0;background:#F6F5F0;color:#15171A;font:14px/1.5 Inter,system-ui,sans-serif}}
main{{max-width:980px;margin:0 auto;padding:24px 16px}}
h1{{font:700 24px system-ui,sans-serif;margin:0}} h2{{font:700 16px system-ui,sans-serif;margin:22px 0 8px}}
.sub{{color:#5A5F66;font-size:12.5px;margin:2px 0 16px}} .env{{font:700 11px monospace;letter-spacing:.6px;color:{'#B45309' if env == 'live' else '#0F766E'}}}
.tiles{{display:flex;flex-wrap:wrap;gap:10px}} .tile{{flex:1 1 140px;background:#fff;border:1px solid #E3E1D9;border-radius:12px;padding:10px 12px}}
.tile span{{display:block;font-size:11.5px;color:#5A5F66}} .tile b{{font:700 20px ui-monospace,Menlo,monospace}}
.box{{background:#fff;border:1px solid #E3E1D9;border-radius:14px;padding:14px;overflow-x:auto}}
table{{border-collapse:collapse;width:100%;min-width:760px;font:13px ui-monospace,Menlo,monospace}}
th,td{{padding:7px 9px;border-bottom:1px solid #ECEAE3;text-align:right}} th[scope=row],td:nth-child(2){{text-align:left}}
thead th{{font:700 10.5px system-ui;text-transform:uppercase;letter-spacing:.6px;color:#5A5F66;border-bottom:1.5px solid #15171A}}
.chip{{font:700 10.5px system-ui;text-transform:uppercase}} a{{color:#0F766E}} .note{{color:#5A5F66;font-size:12px}}
</style></head><body><main>
<h1>Trade log</h1>
<p class="sub"><span class="env">{env_label}</span> · updated {bot.get('last_run', '')} · <a href="index.html">daily screen</a> · <a href="journal.csv">journal.csv</a> · <a href="equity.csv">equity.csv</a></p>
<div class="tiles">{tiles}</div>
<h2>Account value</h2>
<div class="box"><canvas id="eq" height="110" role="img" aria-label="Line chart of the account value over time"></canvas></div>
<h2>Every trade</h2>
<div class="box"><table><thead><tr><th>Ticker</th><th>Status</th><th>Opened</th><th>Entry $</th><th>Qty</th><th>Stop $</th><th>Target $</th><th>Closed</th><th>Exit $</th><th>P&amp;L £</th><th>R</th></tr></thead>
<tbody>{rows}</tbody></table></div>
<p class="note">Account value and P&amp;L come from Trading 212 (in {a.get('currency') or 'GBP'}, after FX). Prices in the table are in USD. Educational project, not financial advice. Capital at risk.</p>
</main>
<script>
new Chart(document.getElementById('eq'), {{type: 'line',
  data: {{labels: {labels}, datasets: [{{data: {values}, borderColor: '#0F766E', backgroundColor: 'rgba(15,118,110,.08)', fill: true, tension: .25, pointRadius: 3}}]}},
  options: {{plugins: {{legend: {{display: false}}}}, scales: {{y: {{ticks: {{callback: v => '£' + v}}}}}}}}}});
</script></body></html>
""")


def monthly_recap(env: str, today: str, bot: dict) -> None:
    """On the first evening run of a new month, email last month's recap (needs the Gmail secrets)."""
    month = today[:7]
    last = bot.get("recap_month")
    if last is None:                       # first ever run: start counting from this month
        bot["recap_month"] = month
        return
    if last == month or os.environ.get("DAYTIME", "").lower() == "true":
        return
    user, pwd = os.environ.get("GMAIL_USER", ""), os.environ.get("GMAIL_APP_PASSWORD", "")
    prev = last
    journal = [j for j in read_csv(JOURNAL_FILE) if j["env"] == env]
    closed = [j for j in journal if (j.get("closed") or "")[:7] == prev]
    opened = [j for j in journal if (j.get("opened") or "")[:7] == prev]
    wins = [j for j in closed if j["status"] == "won"]
    pnl = sum(float(j["pnl_gbp"] or 0) for j in closed)
    rs = [float(j["r_multiple"]) for j in closed if j.get("r_multiple")]
    eq = [r for r in read_csv(EQUITY_FILE) if r["env"] == env]
    in_month = [r for r in eq if r["date"][:7] == prev]
    before = [r for r in eq if r["date"][:7] < prev]
    start = float((before[-1] if before else (in_month[0] if in_month else {"total_gbp": 0}))["total_gbp"] or 0)
    end = float(in_month[-1]["total_gbp"]) if in_month else start
    best = max(closed, key=lambda j: float(j["pnl_gbp"] or 0), default=None)
    worst = min(closed, key=lambda j: float(j["pnl_gbp"] or 0), default=None)
    mname = datetime.fromisoformat(prev + "-01").strftime("%B %Y")
    lines = [f"{mname}: {len(closed)} trade{'s' if len(closed) != 1 else ''} closed, {len(wins)} won, "
             f"realised £{pnl:+.2f}, account £{start:.2f} -> £{end:.2f} ({end - start:+.2f})"]
    lines += [f"Entries taken: {len(opened)}",
              f"Average R: {sum(rs) / len(rs):+.2f}" if rs else "Average R: -",
              f"Best: {best['ticker']} £{float(best['pnl_gbp']):+.2f}" if best else "Best: -",
              f"Worst: {worst['ticker']} £{float(worst['pnl_gbp']):+.2f}" if worst else "Worst: -",
              f"Still open: {', '.join(bot.get('trades', {})) or 'none'}", "",
              "Trade log & chart: https://izdiharyasik.github.io/swing-radar/log.html",
              f"Mode: {'LIVE (real money)' if env == 'live' else 'DEMO'}. Educational project, not financial advice."]
    print("Monthly recap:\n  " + "\n  ".join(lines))
    if user and pwd:
        import smtplib
        from email.message import EmailMessage
        msg = EmailMessage()
        msg["Subject"] = f"Swing Radar · {mname} recap · £{pnl:+.2f}, {len(wins)}/{len(closed)} wins"
        msg["From"], msg["To"] = f"Swing Radar <{user}>", os.environ.get("EMAIL_TO") or user
        msg.set_content("\n".join(lines))
        try:
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as smtp:
                smtp.login(user, pwd)
                smtp.send_message(msg)
        except Exception as e:
            print(f"Monthly recap email failed ({e})")
            return  # try again next run
    bot["recap_month"] = month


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
        notify.send(f"Swing Radar · Trading 212 ({env}) FAILED", [str(e)[:300]])
        bot["env"] = env
        bot.setdefault("errors", []).append({"date": today, "error": str(e)[:300]})
        bot["errors"] = bot["errors"][-10:]
        BOT_FILE.write_text(json.dumps(bot, indent=1))
        return 1
    bot["last_log"] = log
    BOT_FILE.write_text(json.dumps(bot, indent=1))
    log_trade(log)
    notify.send(f"Swing Radar · Trading 212 ({env})", notify.lines(log))
    snapshot_equity(bot, env, today)
    render_log_page(bot, env, build_journal(bot))
    monthly_recap(env, today, bot)
    BOT_FILE.write_text(json.dumps(bot, indent=1))
    print(f"Trader: {len(bot.get('trades', {}))} trades open or pending, {len(log)} actions")
    return 0


if __name__ == "__main__":
    sys.exit(main())
