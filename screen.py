"""Daily swing-setup screen for Lazy Radar.

Runs after the US close (GitHub Actions, free). No API keys, no Claude usage.

Method: a free port of the rules in tradermonty/claude-trading-skills
(vcp-screener + breakout-trade-planner, MIT licence):
  1. Universe: US stocks over $2bn market cap, over 1M shares/day, over $20
     (Yahoo screener), plus anything in watchlist.txt.
  2. (Info only) "tight" flag: within 5% of the 52-week high, above the 20-day
     average, calm last week. Not required; the VCP rules decide.
  3. Setup rules: all 7 Stage-2 trend checks, beats SPY over 6 months, and a
     valid VCP from the repo's own detector (vendor/vcp_pattern_calculator.py:
     2+ contractions, first one at least 8% deep, each about 25% tighter).
     Close within -5% to +3% of the pivot, stop no wider than 8%.
  4. Levels: trigger = VCP pivot + 0.1%, stop = low of the final contraction
     - 1%, target = 2R.
  5. Tracking: every listed setup is followed until it hits its target, its
     stop, or drops off. Every event goes to docs/history.csv, so the hit
     rate can be checked later.

Educational screen output, not trade calls.
"""

from __future__ import annotations

import csv
import io
import json
import math
import os
import smtplib
import sys
import time
import urllib.request
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path

import pandas as pd
import yfinance as yf

sys.path.insert(0, str(Path(__file__).resolve().parent / "vendor"))
from vcp_pattern_calculator import calculate_vcp_pattern  # noqa: E402  (MIT, tradermonty)

ROOT = Path(__file__).resolve().parent
DOCS = ROOT / "docs"
STATE_FILE = DOCS / "state.json"
LATEST_FILE = DOCS / "latest.json"
HISTORY_FILE = DOCS / "history.csv"
INDEX_FILE = DOCS / "index.html"
WATCHLIST_FILE = ROOT / "watchlist.txt"

# Rule settings (match the Lazy Radar table)
MIN_MCAP = 2e9
MIN_AVG_VOL = 1e6
MIN_PRICE = 20
NEAR_HIGH = 0.95          # "tight" info flag: within 5% of the 52-week high
MAX_WEEK_RANGE = 0.03     # average daily range over 5 days
VCP_LOOKBACK = 120        # sessions given to the VCP detector
RULES_VERSION = 3         # bump when the rules change: tracking restarts, old history is archived
DIST_MIN, DIST_MAX = -0.05, 0.03
MAX_RISK = 0.08
PIVOT_BUFFER = 0.001
STOP_BUFFER = 0.01
TARGET_R = 2.0
BREAKOUT_VOL = 1.4
DROP_AFTER_SESSIONS = 10  # untriggered setups that stop qualifying drop off
MAX_ROWS = 12

SP500_CSV = "https://raw.githubusercontent.com/datasets/s-and-p-500-companies/main/data/constituents.csv"
HISTORY_FIELDS = ["date", "ticker", "event", "price", "trigger", "stop", "target", "r_multiple", "note"]


# ---------------------------------------------------------------- universe
def yahoo_universe() -> list[str]:
    from yfinance import EquityQuery as Q

    query = Q("and", [
        Q("eq", ["region", "us"]),
        Q("is-in", ["exchange", "NMS", "NYQ", "NGM", "NCM", "ASE"]),
        Q("gt", ["intradaymarketcap", MIN_MCAP]),
        Q("gt", ["avgdailyvol3m", MIN_AVG_VOL]),
        Q("gt", ["intradayprice", MIN_PRICE]),
    ])
    tickers: list[str] = []
    for offset in range(0, 3000, 250):
        res = yf.screen(query, offset=offset, size=250, sortField="intradaymarketcap", sortAsc=False)
        quotes = res.get("quotes", [])
        tickers += [q["symbol"] for q in quotes if q.get("quoteType") == "EQUITY"]
        if len(quotes) < 250:
            break
        time.sleep(1)
    return tickers


def sp500_universe() -> list[str]:
    with urllib.request.urlopen(SP500_CSV, timeout=30) as r:
        rows = csv.DictReader(io.StringIO(r.read().decode()))
        return [row["Symbol"].replace(".", "-") for row in rows]


def load_universe(state: dict) -> list[str]:
    try:
        tickers = yahoo_universe()
        if len(tickers) < 300:
            raise RuntimeError(f"only {len(tickers)} names from Yahoo screener")
        source = "yahoo-screener"
    except Exception as e:  # fall back so one broken endpoint doesn't kill the run
        print(f"Yahoo screener failed ({e}); falling back to S&P 500 list")
        tickers = sp500_universe()
        source = "sp500-fallback"
    extra = []
    if WATCHLIST_FILE.exists():
        for line in WATCHLIST_FILE.read_text().splitlines():
            extra += [t.upper() for t in line.split("#", 1)[0].split()]
    tracked = list(state.get("setups", {}).keys())
    universe = sorted(set(tickers) | set(extra) | set(tracked))
    print(f"Universe: {len(universe)} names ({source}, +{len(extra)} watchlist, +{len(tracked)} tracked)")
    return universe


# ---------------------------------------------------------------- prices
def download(tickers: list[str]) -> dict[str, pd.DataFrame]:
    out: dict[str, pd.DataFrame] = {}
    for i in range(0, len(tickers), 200):
        chunk = tickers[i:i + 200]
        data = yf.download(chunk, period="13mo", interval="1d", group_by="ticker",
                           auto_adjust=False, threads=True, progress=False)
        for t in chunk:
            try:
                df = data[t] if isinstance(data.columns, pd.MultiIndex) else data
                df = df[["Open", "High", "Low", "Close", "Volume"]].dropna()
                if len(df) >= 210:
                    out[t] = df
            except KeyError:
                pass
        time.sleep(1)
    return out


# ---------------------------------------------------------------- rules
def vcp_for(df: pd.DataFrame, end: int) -> dict:
    """Run the repo's VCP detector on bars up to (not including) index `end`."""
    sub = df.iloc[max(0, end - VCP_LOOKBACK):end]
    bars = [{"date": str(d.date()), "open": float(r.Open), "high": float(r.High), "low": float(r.Low),
             "close": float(r.Close), "volume": float(r.Volume)} for d, r in sub.iterrows()]
    return calculate_vcp_pattern(bars[::-1], lookback_days=VCP_LOOKBACK)  # newest first


def analyse(t: str, df: pd.DataFrame, spy_ret_6m: float) -> dict | None:
    h, l, c, v = (df[k].to_numpy(dtype=float) for k in ("High", "Low", "Close", "Volume"))
    n = len(c)
    last = c[-1]

    def sma(arr, k, back=0):
        return arr[n - k - back:n - back].mean()

    s20, s50, s150, s200 = sma(c, 20), sma(c, 50), sma(c, 150), sma(c, 200)
    s200_prev = sma(c, 200, 21)
    hi52, lo52 = h[-252:].max(), l[-252:].min()
    week_range = ((h[-5:] - l[-5:]) / c[-5:]).mean()

    pre = last >= NEAR_HIGH * hi52 and last > s20 and s50 > s200 and week_range < MAX_WEEK_RANGE

    checks = [last > s150 and last > s200, s150 > s200, s200 > s200_prev,
              s50 > s150 and s50 > s200, last > s50, last >= 1.3 * lo52, last >= 0.75 * hi52]
    trend = sum(checks)
    rs = (last / c[-127] - 1) - spy_ret_6m

    vol50 = v[-51:-1].mean()

    # A breakout is today's close above the pivot of the pattern that formed up to yesterday.
    prev = vcp_for(df, n - 1)
    breakout = bool(prev.get("valid_vcp") and prev.get("pivot_price")
                    and last > prev["pivot_price"] and v[-1] >= BREAKOUT_VOL * vol50)
    vcp = prev if breakout else vcp_for(df, n)
    contractions = vcp.get("contractions") or []
    if not vcp.get("pivot_price") or not contractions:
        return None  # no pattern at all
    base = {"ok": bool(vcp.get("valid_vcp")), "pivot": float(vcp["pivot_price"]),
            "final_low": float(contractions[-1]["low_price"]),
            "t1": contractions[0]["depth_pct"] / 100, "final": contractions[-1]["depth_pct"] / 100,
            "count": len(contractions), "days": vcp.get("pattern_duration_days") or 0}

    pivot = base["pivot"]
    dist = last / pivot - 1
    trigger = pivot * (1 + PIVOT_BUFFER)
    stop = base["final_low"] * (1 - STOP_BUFFER)
    risk_from = last if breakout else trigger
    risk = (risk_from - stop) / risk_from
    target = risk_from + TARGET_R * (risk_from - stop)

    leader = trend == 7 and rs > 0
    qualifies = leader and base["ok"] and DIST_MIN <= dist <= DIST_MAX and 0 < risk <= MAX_RISK
    why = []
    if leader and base["ok"] and not qualifies:
        if dist < DIST_MIN:
            why.append(f"{-dist * 100:.0f}% below pivot")
        if dist > DIST_MAX:
            why.append(f"{dist * 100:.0f}% above pivot (extended)")
        if risk > MAX_RISK:
            why.append(f"stop {risk * 100:.0f}% away")
    return {
        "ticker": t, "close": round(last, 2), "high": round(h[-1], 2), "low": round(l[-1], 2),
        "trend": trend, "rs_6m": round(rs * 100, 1), "pivot": round(pivot, 2),
        "dist": round(dist * 100, 1), "contractions": base["count"],
        "base_weeks": round(base["days"] / 5, 1), "t1": round(base["t1"] * 100, 1),
        "depth": round(base["final"] * 100, 1), "vol_dryup": round(v[-10:].mean() / vol50, 2),
        "vol_today": round(v[-1] / vol50, 2), "breakout": bool(breakout),
        "trigger": round(trigger, 2), "stop": round(stop, 2), "risk": round(risk * 100, 1),
        "target": round(target, 2), "tight": bool(pre), "leader": bool(leader),
        "valid_vcp": base["ok"], "qualifies": bool(qualifies), "why": "; ".join(why),
    }


def status_for(a: dict) -> str:
    if a["breakout"]:
        return "Broke out"
    if a["dist"] >= -1.5:
        return "At pivot"
    return "Near pivot"


# ---------------------------------------------------------------- tracking
def update_tracking(state: dict, results: dict[str, dict], day: str) -> list[dict]:
    """Follow every listed setup and log what happens to it."""
    events = []
    setups = state.setdefault("setups", {})

    def log(t, event, price, s, note=""):
        r = ""
        if s.get("entry") and event in ("target", "stopped"):
            r = round((price - s["entry"]) / (s["entry"] - s["stop"]), 2)
        events.append({"date": day, "ticker": t, "event": event, "price": round(price, 2),
                       "trigger": s["trigger"], "stop": s["stop"], "target": s["target"],
                       "r_multiple": r, "note": note})

    # 1. existing setups
    for t in list(setups):
        s = setups[t]
        a = results.get(t)
        if a is None:
            continue
        if s["state"] == "watching":
            if a["high"] >= s["trigger"]:
                s.update(state="triggered", entry=s["trigger"], entry_date=day)
                log(t, "triggered", s["trigger"], s)
                if a["close"] < s["trigger"]:
                    s["note"] = "faded"
            elif a["qualifies"]:
                s.update(trigger=a["trigger"], stop=a["stop"], target=a["target"], misses=0)
            else:
                s["misses"] = s.get("misses", 0) + 1
                if s["misses"] >= DROP_AFTER_SESSIONS or a["low"] <= s["stop"]:
                    log(t, "dropped", a["close"], s, "no longer qualifies")
                    del setups[t]
                    continue
        if s["state"] == "triggered":
            if a["low"] <= s["stop"]:
                log(t, "stopped", s["stop"], s)
                del setups[t]
            elif a["high"] >= s["target"]:
                log(t, "target", s["target"], s)
                del setups[t]
            else:
                s["note"] = "faded" if a["close"] < s["entry"] else ""

    # 2. new setups
    for t, a in results.items():
        if a["qualifies"] and t not in setups:
            s = {"state": "watching", "first_seen": day, "trigger": a["trigger"], "stop": a["stop"],
                 "target": a["target"], "misses": 0}
            if a["breakout"]:
                s.update(state="triggered", entry=a["close"], entry_date=day)
                log(t, "breakout", a["close"], s)
            else:
                log(t, "added", a["close"], s)
            setups[t] = s
    return events


def build_rows(state: dict, results: dict[str, dict]) -> list[dict]:
    rows = []
    for t, s in state.get("setups", {}).items():
        a = results.get(t)
        if not a:
            continue
        if s["state"] == "triggered":
            status = "Triggered, faded" if s.get("note") == "faded" else "In play"
            if s.get("entry_date") == s.get("first_seen") and a["breakout"]:
                status = "Broke out"
        else:
            status = status_for(a)
        entry = s.get("entry") or s["trigger"]
        rows.append({**a, "status": status, "trigger": s["trigger"], "stop": s["stop"],
                     "target": s["target"], "risk": round((entry - s["stop"]) / entry * 100, 1),
                     "first_seen": s["first_seen"], "state": s["state"]})
    order = {"Broke out": 0, "At pivot": 1, "Near pivot": 2, "In play": 3, "Triggered, faded": 4}
    rows.sort(key=lambda r: (order.get(r["status"], 9), r["risk"]))
    return rows[:MAX_ROWS]


# ---------------------------------------------------------------- output
def append_history(events: list[dict]) -> None:
    new = not HISTORY_FILE.exists()
    with HISTORY_FILE.open("a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=HISTORY_FIELDS)
        if new:
            w.writeheader()
        w.writerows(events)


def scorecard() -> dict:
    if not HISTORY_FILE.exists():
        return {"closed": 0}
    df = pd.read_csv(HISTORY_FILE)
    closed = df[df["event"].isin(["target", "stopped"])]
    if closed.empty:
        return {"closed": 0}
    wins = (closed["event"] == "target").sum()
    r = pd.to_numeric(closed["r_multiple"], errors="coerce")
    return {"closed": int(len(closed)), "wins": int(wins),
            "win_rate": round(wins / len(closed) * 100), "avg_r": round(float(r.mean()), 2)}


def near_misses(results: dict[str, dict], listed: set[str]) -> list[dict]:
    """Leaders with a valid VCP that fail only on distance or stop width."""
    out = [a for t, a in results.items() if a["why"] and t not in listed]
    out.sort(key=lambda a: abs(a["dist"]))
    return out[:10]


def render_html(day: str, rows: list[dict], counts: dict, score: dict, misses: list[dict]) -> str:
    chip = {"Broke out": "#15171A;color:#F6F5F0", "At pivot": "#0F766E;color:#fff",
            "Near pivot": "#E6F2F0;color:#0F5F58", "In play": "#E6F2F0;color:#0F5F58",
            "Triggered, faded": "#FDE8D7;color:#7C2D12"}
    body = "".join(
        f"<tr><th scope='row'>{r['ticker']}</th>"
        f"<td><span class='chip' style='background:{chip.get(r['status'], '#ECEAE3;color:#3F444A')}'>{r['status']}</span></td>"
        f"<td>{r['close']:.2f}</td><td class='trig'>{r['trigger']:.2f}</td><td class='stop'>{r['stop']:.2f}</td>"
        f"<td>{r['risk']:.1f}%</td><td>{r['target']:.2f}</td><td>{r['base_weeks']:.0f} wk</td><td>{r['contractions']}× · {r['t1']:.0f}% → {r['depth']:.0f}%</td><td>{r['vol_dryup']:.2f}×</td></tr>"
        for r in rows) or "<tr><td colspan='10'>No setups pass the rules today.</td></tr>"
    miss_body = "".join(
        f"<tr><th scope='row'>{m['ticker']}</th><td>{m['why']}</td><td>{m['close']:.2f}</td>"
        f"<td>{m['pivot']:.2f}</td><td>{m['contractions']}× · {m['t1']:.0f}% → {m['depth']:.0f}%</td></tr>"
        for m in misses) or "<tr><td colspan='5'>None today.</td></tr>"
    sc = (f"{score['closed']} closed · {score['win_rate']}% hit target · average {score['avg_r']}R"
          if score.get("closed") else "No closed trades yet. The scorecard fills in as setups hit target or stop.")
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Lazy Radar · Daily swing screen</title>
<style>
body{{margin:0;background:#F6F5F0;color:#15171A;font:14px/1.5 Inter,system-ui,sans-serif}}
main{{max-width:980px;margin:0 auto;padding:24px 16px}}
h1{{font:700 24px 'Space Grotesk',system-ui,sans-serif;margin:0 0 4px}}
.sub{{color:#5A5F66;font-size:12.5px;margin:0 0 16px}}
.box{{background:#fff;border:1px solid #E3E1D9;border-radius:14px;padding:14px;overflow-x:auto}}
table{{border-collapse:collapse;width:100%;min-width:720px;font-family:ui-monospace,Menlo,monospace;font-size:13px}}
th,td{{padding:8px 10px;border-bottom:1px solid #ECEAE3;text-align:right}}
th[scope=row],thead th:first-child,thead th:nth-child(2),td:nth-child(2){{text-align:left}}
thead th{{font-size:10.5px;text-transform:uppercase;letter-spacing:.6px;color:#5A5F66;border-bottom:1.5px solid #15171A}}
.trig{{color:#0F766E;font-weight:700}}.stop{{color:#7C2D12}}
.chip{{font-size:10px;font-weight:700;text-transform:uppercase;letter-spacing:.5px;padding:3px 7px;border-radius:4px;white-space:nowrap}}
.note{{color:#5A5F66;font-size:12px;margin:12px 0 0}}
</style></head><body><main>
<h1>Daily swing screen</h1>
<p class="sub">US close {day} · {counts['universe']} stocks checked · {counts['leaders']} in a Stage-2 uptrend and beating SPY · {counts['vcp']} of those with a valid VCP · {counts['qualified']} met every rule · updated automatically</p>
<div class="box"><table>
<thead><tr><th>Ticker</th><th>Status</th><th>Close</th><th>Trigger</th><th>Stop</th><th>Risk</th><th>Target (2R)</th><th>Base</th><th>Pullbacks</th><th>Vol dry-up</th></tr></thead>
<tbody>{body}</tbody></table></div>
<h2 style="font:700 16px 'Space Grotesk',system-ui,sans-serif;margin:20px 0 8px">Close, but not yet</h2>
<div class="box"><table>
<thead><tr><th>Ticker</th><th>Why not</th><th>Close</th><th>Pivot</th><th>Pullbacks</th></tr></thead>
<tbody>{miss_body}</tbody></table></div>
<p class="note"><b>Scorecard:</b> {sc} · <a href="log.html">trade log &amp; account chart</a> · <a href="history.csv">full history (CSV)</a> · <a href="latest.json">latest.json</a></p>
<p class="note">Rules: all 7 Stage-2 trend checks, beats SPY over 6 months, a valid VCP from the repo's own detector (2+ contractions, first at least 8% deep, each about 25% tighter), close within −5% to +3% of the pivot, stop ≤8% wide. Trigger = VCP pivot + 0.1%; stop = low of the final contraction − 1%; target = 2× risk. Pullbacks column: first → final. Vol dry-up: last 10 days vs 50-day average volume. Method from tradermonty/claude-trading-skills (vcp-screener, breakout-trade-planner, MIT). Prices from Yahoo Finance via yfinance. Educational screen output, not financial advice or trade calls.</p>
</main></body></html>
"""


def to_json(x):
    """Turn numpy numbers into plain JSON values."""
    if hasattr(x, "item"):
        x = x.item()
    if isinstance(x, float) and math.isnan(x):
        return None
    return x


PAGE_URL = "https://izdiharyasik.github.io/swing-radar/"


def bot_section() -> tuple[list[str], str]:
    """Trading 212 bot activity for the email (empty if the bot isn't set up)."""
    f = DOCS / "bot.json"
    if not f.exists():
        return [], ""
    bot = json.loads(f.read_text())
    env = "DEMO (practice money)" if bot.get("env") != "live" else "LIVE (real money)"
    acts = [f"{a['ticker']} {a['event']}" + (f" @ {a['price']}" if a.get("price") != "" else "")
            + (f" (£{a['pnl_gbp']:+})" if a.get("pnl_gbp") not in ("", None) else "")
            + (f" - {a['note']}" if a.get("note") else "") for a in bot.get("last_log", [])]
    book = [f"{s} {t['state']}: qty {t['qty']}, trigger {t['trigger']:.2f}, stop {t['stop']:.2f}, target {t['target']:.2f}"
            for s, t in bot.get("trades", {}).items()]
    err = bot.get("errors", [])[-1:] if bot.get("errors") and bot["errors"][-1]["date"] == bot.get("last_run") else []
    txt = [f"Trading 212 bot · {env}"] + ["  Today: " + ("; ".join(acts) if acts else "no orders")] \
        + [f"  {b}" for b in book] + ([f"  ERROR: {err[0]['error']}"] if err else [])
    colour = "#0F766E" if bot.get("env") != "live" else "#B45309"
    html = (f"<div style='background:#fff;border:1px solid #E3E1D9;border-radius:10px;padding:12px 14px;margin-top:12px'>"
            f"<p style='margin:0 0 4px;font-size:11px;letter-spacing:1px;text-transform:uppercase;color:{colour};font-weight:bold'>Trading 212 bot · {env}</p>"
            f"<p style='margin:0 0 6px;font-size:13px'>{'<br>'.join(acts) if acts else 'No orders today.'}</p>"
            + (f"<p style='margin:0;font:12px Menlo,monospace;color:#3F444A'>{'<br>'.join(book)}</p>" if book else "")
            + (f"<p style='margin:6px 0 0;font-size:12px;color:#7C2D12'><b>Error:</b> {err[0]['error']}</p>" if err else "")
            + "</div>")
    return txt, html


def send_email(day: str, rows: list[dict], misses: list[dict], events: list[dict], counts: dict, score: dict) -> None:
    """Email the day's screen via Gmail. Needs repo secrets GMAIL_USER and GMAIL_APP_PASSWORD.

    EMAIL_TO (optional secret) overrides the recipient; EMAIL_ONLY_ON_EVENTS=true skips quiet days.
    """
    user, pwd = os.environ.get("GMAIL_USER", ""), os.environ.get("GMAIL_APP_PASSWORD", "")
    if not user or not pwd:
        print("Email: GMAIL_USER / GMAIL_APP_PASSWORD not set, skipping.")
        return
    if os.environ.get("EMAIL_ONLY_ON_EVENTS", "").lower() == "true" and not events:
        print("Email: quiet day, skipping.")
        return
    to = os.environ.get("EMAIL_TO") or user
    label = {"added": "new setup", "breakout": "broke out", "triggered": "triggered", "stopped": "stopped out",
             "target": "hit target", "dropped": "dropped"}
    ev_txt = [f"{e['ticker']} {label.get(e['event'], e['event'])} @ {e['price']}"
              + (f" ({e['r_multiple']:+}R)" if e["r_multiple"] != "" else "") for e in events]
    headline = ", ".join(ev_txt[:3]) if ev_txt else "no changes"
    subject = f"Swing Radar · {day} · {counts['qualified']} setup{'s' if counts['qualified'] != 1 else ''} · {headline}"

    sc = (f"{score['closed']} closed, {score['win_rate']}% hit target, average {score['avg_r']}R"
          if score.get("closed") else "no closed trades yet")
    lines = [f"Swing Radar, US close {day}",
             f"{counts['universe']} checked -> {counts['leaders']} leaders -> {counts['vcp']} valid VCPs -> {counts['qualified']} setups",
             "", "Today: " + ("; ".join(ev_txt) if ev_txt else "no changes"), "", "Watchlist:"]
    lines += [f"  {r['ticker']:<6} {r['status']:<17} trigger {r['trigger']:.2f}  stop {r['stop']:.2f}  risk {r['risk']:.1f}%  target {r['target']:.2f}"
              for r in rows] or ["  none"]
    if misses:
        lines += ["", "Close, but not yet: " + "; ".join(f"{m['ticker']} ({m['why']})" for m in misses[:5])]
    lines += ["", f"Scorecard: {sc}", f"Full page: {PAGE_URL}", "",
              "Screen output from fixed rules, not trade calls or financial advice."]

    td = "padding:6px 8px;border-bottom:1px solid #ECEAE3;font:13px Menlo,Consolas,monospace;text-align:right"
    trs = "".join(
        f"<tr><td style='{td};text-align:left;font-weight:bold'>{r['ticker']}</td><td style='{td};text-align:left;font-family:Arial'>{r['status']}</td>"
        f"<td style='{td};color:#0F766E;font-weight:bold'>{r['trigger']:.2f}</td><td style='{td};color:#7C2D12'>{r['stop']:.2f}</td>"
        f"<td style='{td}'>{r['risk']:.1f}%</td><td style='{td}'>{r['target']:.2f}</td></tr>" for r in rows
    ) or f"<tr><td colspan='6' style='{td};text-align:left;font-family:Arial'>No setups pass the rules today.</td></tr>"
    ev_html = "".join(f"<li style='margin:2px 0'>{t}</li>" for t in ev_txt) or "<li>No changes today.</li>"
    miss_html = ("<p style='margin:12px 0 0;font-size:12px;color:#5A5F66'><b>Close, but not yet:</b> "
                 + "; ".join(f"{m['ticker']} ({m['why']})" for m in misses[:5]) + "</p>") if misses else ""
    html = f"""<div style="background:#F6F5F0;padding:16px;font-family:Arial,Helvetica,sans-serif;color:#15171A">
<div style="max-width:600px;margin:0 auto">
<p style="margin:0;font-size:20px;font-weight:bold">Swing Radar</p>
<p style="margin:2px 0 12px;font:12px Menlo,monospace;color:#5A5F66;border-bottom:2px solid #15171A;padding-bottom:8px">US close {day} · {counts['universe']} checked → {counts['leaders']} leaders → {counts['vcp']} VCPs → {counts['qualified']} setups</p>
<div style="background:#fff;border:1px solid #E3E1D9;border-radius:10px;padding:12px 14px;margin-bottom:12px">
<p style="margin:0 0 4px;font-size:11px;letter-spacing:1px;text-transform:uppercase;color:#0F766E;font-weight:bold">Today</p>
<ul style="margin:0;padding-left:18px;font-size:14px">{ev_html}</ul></div>
<div style="background:#fff;border:1px solid #E3E1D9;border-radius:10px;padding:12px 14px">
<table style="border-collapse:collapse;width:100%"><tr>
<th style="{td};text-align:left;font:bold 10px Arial;color:#5A5F66">TICKER</th><th style="{td};text-align:left;font:bold 10px Arial;color:#5A5F66">STATUS</th>
<th style="{td};font:bold 10px Arial;color:#5A5F66">TRIGGER</th><th style="{td};font:bold 10px Arial;color:#5A5F66">STOP</th>
<th style="{td};font:bold 10px Arial;color:#5A5F66">RISK</th><th style="{td};font:bold 10px Arial;color:#5A5F66">2R</th></tr>{trs}</table>{miss_html}</div>
<p style="font-size:12px;color:#5A5F66;margin:12px 0"><b>Scorecard:</b> {sc}</p>
<p style="margin:0 0 14px"><a href="{PAGE_URL}" style="background:#0F766E;color:#fff;text-decoration:none;padding:9px 14px;border-radius:8px;font-size:13px;font-weight:bold">Open the daily screen</a></p>
<p style="font-size:11px;color:#5A5F66;margin:0">Screen output from fixed rules (tradermonty/claude-trading-skills, MIT; prices from Yahoo Finance). Not trade calls or financial advice. Capital at risk.</p>
</div></div>"""

    bot_txt, bot_html = bot_section()
    if bot_txt:
        lines[-3:-3] = [""] + bot_txt
        html = html.replace("<p style=\"font-size:12px;color:#5A5F66;margin:12px 0\"><b>Scorecard:</b>", bot_html
                            + "<p style=\"font-size:12px;color:#5A5F66;margin:12px 0\"><b>Scorecard:</b>", 1)
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, f"Swing Radar <{user}>", to
    msg.set_content("\n".join(lines))
    msg.add_alternative(html, subtype="html")
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as smtp:
            smtp.login(user, pwd)
            smtp.send_message(msg)
        print(f"Email: sent ({subject})")
    except Exception as e:  # an email problem must not lose the day's results
        print(f"Email: FAILED ({e}). Results were still saved.")


# ---------------------------------------------------------------- main
def main() -> int:
    DOCS.mkdir(exist_ok=True)
    if "--test-email" in sys.argv or "--email" in sys.argv:
        # --email: send today's results (after trader.py ran); skipped if the screen didn't run today
        # --test-email: re-send the latest results whatever their age
        d = json.loads(LATEST_FILE.read_text())
        age_h = (datetime.now(timezone.utc) - datetime.fromisoformat(d["generated"])).total_seconds() / 3600
        if "--email" in sys.argv and age_h > 1:
            print("Email: no new screen today (holiday or rerun), skipping.")
            return 0
        send_email(d["date"], d["rows"], d.get("near_misses", []), d.get("events", []), d["counts"], d["scorecard"])
        return 0
    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    if state.get("rules_version") != RULES_VERSION:
        old = state.get("rules_version", 1)
        if HISTORY_FILE.exists():
            HISTORY_FILE.rename(DOCS / f"history-rules-v{old}.csv")
        print(f"Rules changed (v{old} -> v{RULES_VERSION}): restarting tracking, old history archived.")
        state = {"rules_version": RULES_VERSION}

    spy = download(["SPY"]).get("SPY")
    if spy is None:
        print("Could not download SPY; aborting so the run shows as failed.")
        return 1
    day = str(spy.index[-1].date())
    if state.get("last_day") == day and "--force" not in sys.argv:
        print(f"Already ran for {day} (market holiday or rerun). Nothing to do.")
        return 0
    spy_c = spy["Close"].to_numpy(dtype=float)
    spy_ret = spy_c[-1] / spy_c[-127] - 1

    universe = load_universe(state)
    prices = download(universe)
    results: dict[str, dict] = {}
    for t, df in prices.items():
        if str(df.index[-1].date()) != day:
            continue  # stale or halted
        try:
            a = analyse(t, df, spy_ret)
            if a:
                results[t] = a
        except Exception as e:
            print(f"{t}: {e}")

    events = update_tracking(state, results, day)
    rows = build_rows(state, results)
    state["last_day"] = day
    append_history(events)
    score = scorecard()
    misses = near_misses(results, {r["ticker"] for r in rows})
    counts = {"universe": len(prices),
              "leaders": sum(1 for a in results.values() if a["leader"]),
              "vcp": sum(1 for a in results.values() if a["leader"] and a["valid_vcp"]),
              "qualified": sum(1 for a in results.values() if a["qualifies"])}

    STATE_FILE.write_text(json.dumps(state, indent=1, sort_keys=True, default=to_json))
    LATEST_FILE.write_text(json.dumps({"date": day, "generated": datetime.now(timezone.utc).isoformat(timespec="minutes"),
                                       "counts": counts, "scorecard": score, "rows": rows, "near_misses": misses, "events": events},
                                      indent=1, default=to_json))
    INDEX_FILE.write_text(render_html(day, rows, counts, score, misses))
    if os.environ.get("EMAIL_DEFER", "").lower() != "true":  # the workflow emails after trader.py instead
        send_email(day, rows, misses, events, counts, score)
    print(f"{day}: {counts['qualified']} setups qualify, {len(rows)} listed, {len(events)} events")
    for e in events:
        print(f"  {e['event']:>9} {e['ticker']} @ {e['price']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
