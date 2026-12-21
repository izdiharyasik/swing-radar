"""Backtest of the Swing Radar VCP strategy, replaying the live rules day by day.

Signals come from screen.analyse() itself (same code the daily screen runs), on
data up to each day's close only. Orders follow trader.py:

  entry   buy stop-limit from the next session: trigger = pivot + 0.1%,
          limit = trigger + 3%. A gap open above the limit = no fill (cancelled).
          The order works while the setup keeps qualifying, up to 10 sessions,
          and is cancelled if price trades through the stop first.
  stop    low of the final contraction - 1%. A gap below it fills at the open.
  target  2R, taken on a touch (gap above fills at the open).
          A day that hits both stop and target counts as a stop (conservative).
  costs   Trading 212 FX fee 0.15% on the buy and on the sell.
  limits  at most 5 trades open or pending (lowest-risk setups first),
          14-day cooldown after an exit, one trade per ticker at a time.

Run in GitHub Actions (needs Yahoo). Writes backtest/results.md, trades.csv, equity.csv.
Known biases: today's S&P 500 list (survivorship: delisted losers are missing),
yfinance split-adjusted prices, no slippage beyond gaps, the bot's 3:45/7:15 pm
checks approximated by daily high/low.
"""
from __future__ import annotations

import io
import math
import os
import sys
import time
import urllib.request
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

import screen
from screen import TARGET_R, DROP_AFTER_SESSIONS, analyse, status_for

OUT = Path(__file__).resolve().parent / "backtest"
START = os.environ.get("BT_START", "2012-01-01")
HISTORY_START = "2010-06-01"   # warm-up for the 200-day average and 52-week range
MAX_OPEN = int(os.environ.get("BT_MAX_OPEN") or 5)
CHASE_LIMIT = 0.03
COOLDOWN_DAYS = 14
FX_FEE = 0.0015                # per side
RISK_PCT = 0.01                # equity curve: 1% of equity at risk per trade
ENTRY_STATUSES = {"At pivot", "Near pivot"}


# ── fast VCP input: same bars as screen.vcp_for, without iterrows ─────────────
ARR: dict[str, dict] = {}   # ticker -> plain lists of the bars
CURRENT = {"t": None}       # ticker analyse() is working on


def _fast_vcp_for(df: pd.DataFrame, end: int) -> dict:
    a = ARR[CURRENT["t"]]
    s = max(0, end - screen.VCP_LOOKBACK)
    bars = [{"date": a["d"][i], "open": a["o"][i], "high": a["h"][i], "low": a["l"][i],
             "close": a["c"][i], "volume": a["v"][i]} for i in range(s, end)]
    return screen.calculate_vcp_pattern(bars[::-1], lookback_days=screen.VCP_LOOKBACK)


def _attach_arrays(t: str, df: pd.DataFrame) -> pd.DataFrame:
    ARR[t] = {"d": [str(x.date()) for x in df.index], "o": df.Open.astype(float).tolist(),
              "h": df.High.astype(float).tolist(), "l": df.Low.astype(float).tolist(),
              "c": df.Close.astype(float).tolist(), "v": df.Volume.astype(float).tolist()}
    return df


# ── data ─────────────────────────────────────────────────────────────────────
def universe() -> list[str]:
    with urllib.request.urlopen(screen.SP500_CSV, timeout=30) as r:
        import csv
        return sorted(row["Symbol"].replace(".", "-") for row in csv.DictReader(io.StringIO(r.read().decode())))


def download(tickers: list[str]) -> dict[str, pd.DataFrame]:
    import yfinance as yf
    out = {}
    for i in range(0, len(tickers), 100):
        chunk = tickers[i:i + 100]
        data = yf.download(chunk, start=HISTORY_START, interval="1d", group_by="ticker",
                           auto_adjust=False, threads=True, progress=False)
        for t in chunk:
            try:
                df = data[t] if isinstance(data.columns, pd.MultiIndex) else data
                df = df[["Open", "High", "Low", "Close", "Volume"]].dropna()
                df = df[(df.Close > 0) & (df.Volume > 0)]
                if len(df) >= 260:
                    out[t] = df
            except KeyError:
                pass
        time.sleep(1)
    return out


def leader_mask(df: pd.DataFrame, spy6m: pd.Series) -> np.ndarray:
    """Cheap vectorised pre-filter: all 7 trend checks and RS > 0 (same maths as analyse)."""
    c, h, l = df.Close, df.High, df.Low
    s50, s150, s200 = (c.rolling(k).mean() for k in (50, 150, 200))
    s200_prev = s200.shift(21)
    hi52, lo52 = h.rolling(252, min_periods=1).max(), l.rolling(252, min_periods=1).min()
    trend = ((c > s150) & (c > s200) & (s150 > s200) & (s200 > s200_prev) & (s50 > s150) & (s50 > s200)
             & (c > s50) & (c >= 1.3 * lo52) & (c >= 0.75 * hi52))
    rs = (c / c.shift(126) - 1) - spy6m.reindex(c.index)
    return (trend & (rs > 0)).fillna(False).to_numpy()


# ── simulation ───────────────────────────────────────────────────────────────
def signals(data: dict[str, pd.DataFrame], spy: pd.DataFrame) -> tuple[list, dict]:
    """Run the screen on every day after the close. Returns days and {day: {ticker: analysis}}."""
    spy6m = spy.Close / spy.Close.shift(126) - 1
    days = [d for d in spy.index if d >= pd.Timestamp(START)]
    pos = {t: {d: i for i, d in enumerate(df.index)} for t, df in data.items()}
    leaders = {t: leader_mask(df, spy6m) for t, df in data.items()}
    out = {}
    for k, d in enumerate(days):
        today = {}
        for t, df in data.items():
            i = pos[t].get(d)
            if i is None or i < 252 or not leaders[t][i]:
                continue
            CURRENT["t"] = t
            a = analyse(t, df.iloc[:i + 1], float(spy6m.loc[d]))
            if a is not None and a["qualifies"] and not a["breakout"] and status_for(a) in ENTRY_STATUSES:
                today[t] = a
        out[d] = today
        if k % 250 == 0:
            print(f"screen {d.date()}: {len(today)} setups", flush=True)
    return days, out


def simulate(data: dict[str, pd.DataFrame], days: list, sig: dict, max_open: int) -> pd.DataFrame:
    pos = {t: {d: i for i, d in enumerate(df.index)} for t, df in data.items()}
    pending, open_, cooldown, trades = {}, {}, {}, []

    def bar(t, d):
        i = pos[t].get(d)
        if i is None:
            return None
        a = ARR[t]
        return a["o"][i], a["h"][i], a["l"][i], a["c"][i]

    def close_trade(t, d, px, why):
        tr = open_.pop(t)
        risk = tr["entry"] - tr["stop"]
        cost = FX_FEE * (tr["entry"] + px)
        trades.append({**tr, "exit_date": str(d.date()), "exit": round(px, 4), "outcome": why,
                       "r_gross": round((px - tr["entry"]) / risk, 3),
                       "r": round((px - tr["entry"] - cost) / risk, 3)})
        cooldown[t] = d

    for k, d in enumerate(days):
        # 1. manage open trades on today's bar
        for t in list(open_):
            b = bar(t, d)
            if b is None:
                continue
            o, h, l, c = b
            tr = open_[t]
            if o <= tr["stop"]:
                close_trade(t, d, o, "stop (gap)")
            elif l <= tr["stop"]:
                close_trade(t, d, tr["stop"], "stop")
            elif o >= tr["target"]:
                close_trade(t, d, o, "target (gap)")
            elif h >= tr["target"]:
                close_trade(t, d, tr["target"], "target")

        # 2. working entry orders
        for t in list(pending):
            p = pending[t]
            b = bar(t, d)
            if b is None:
                continue
            o, h, l, c = b
            limit = p["trigger"] * (1 + CHASE_LIMIT)
            fill = None
            if o >= p["trigger"]:
                fill = o if o <= limit else None
                if fill is None:
                    del pending[t]   # gapped through the limit: treat as missed
                    continue
            elif h >= p["trigger"]:
                fill = p["trigger"]
            if fill is not None:
                del pending[t]
                open_[t] = {"ticker": t, "signal_date": p["signal_date"], "entry_date": str(d.date()),
                            "entry": round(fill, 4), "stop": p["stop"],
                            "target": round(fill + TARGET_R * (fill - p["stop"]), 4)}
                if l <= p["stop"]:
                    close_trade(t, d, p["stop"], "stop")
            elif l <= p["stop"]:
                del pending[t]

        # 3. today's screen (after the close) -> setups list
        today = sig[d]
        for t, p in pending.items():
            p["misses"] = 0 if t in today else p["misses"] + 1
        quals = [a for t, a in today.items() if t not in pending]
        for t in [t for t, p in pending.items() if p["misses"] >= DROP_AFTER_SESSIONS]:
            del pending[t]

        # 4. new entry orders for tomorrow, lowest risk first
        for a in sorted(quals, key=lambda a: a["risk"]):
            t = a["ticker"]
            if len(open_) + len(pending) >= max_open:
                break
            if t in open_ or (t in cooldown and (d - cooldown[t]).days < COOLDOWN_DAYS):
                continue
            pending[t] = {"trigger": a["trigger"], "stop": a["stop"], "signal_date": str(d.date()), "misses": 0}
        if k % 250 == 0:
            print(f"sim {d.date()}  open {len(open_)}  pending {len(pending)}  closed {len(trades)}", flush=True)

    for t, tr in list(open_.items()):  # mark to market at the end
        c = ARR[t]["c"][-1]
        close_trade(t, days[-1], c, "open at end")
    return pd.DataFrame(trades)


# ── report ───────────────────────────────────────────────────────────────────
def stats(tr: pd.DataFrame) -> dict:
    done = tr[tr.outcome != "open at end"]
    r = done.r
    wins = r[r > 0]
    curve = r.cumsum()
    dd = (curve - curve.cummax()).min() if len(r) else 0
    pf = wins.sum() / -r[r <= 0].sum() if (r <= 0).any() else math.inf
    streak = longest = 0
    for x in r:
        streak = streak + 1 if x <= 0 else 0
        longest = max(longest, streak)
    return {"trades": len(done), "win_rate": len(wins) / len(r) if len(r) else 0,
            "avg_r": r.mean() if len(r) else 0, "median_r": r.median() if len(r) else 0,
            "profit_factor": pf, "total_r": r.sum(), "max_dd_r": dd, "worst_losing_streak": longest,
            "gap_stops": int((done.outcome == "stop (gap)").sum()),
            "avg_hold_days": (pd.to_datetime(done.exit_date) - pd.to_datetime(done.entry_date)).dt.days.mean()}


def equity(tr: pd.DataFrame, spy: pd.DataFrame) -> pd.DataFrame:
    """1% of equity risked per trade, compounded by exit date, vs SPY buy-and-hold."""
    done = tr.sort_values("exit_date")
    eq, rows = 1.0, {}
    for _, x in done.iterrows():
        eq *= 1 + RISK_PCT * x.r
        rows[x.exit_date] = eq
    idx = spy.index[spy.index >= pd.Timestamp(START)]
    s = pd.Series(rows, dtype=float)
    s.index = pd.to_datetime(s.index)
    s = s.groupby(level=0).last().reindex(idx, method="ffill").fillna(1.0)
    b = spy.Close.loc[idx] / spy.Close.loc[idx].iloc[0]
    return pd.DataFrame({"strategy": s.round(4), "spy": b.round(4)})


def cagr(series: pd.Series) -> float:
    yrs = (series.index[-1] - series.index[0]).days / 365.25
    return series.iloc[-1] ** (1 / yrs) - 1 if yrs > 0 else 0


def report(tr: pd.DataFrame, tr_all: pd.DataFrame, eq: pd.DataFrame, n_names: int) -> str:
    s, sa = stats(tr), stats(tr_all)
    done = tr[tr.outcome != "open at end"].copy()
    done["year"] = done.exit_date.str[:4]
    by_year = done.groupby("year").r.agg(["count", lambda x: (x > 0).mean(), "mean", "sum"])
    by_year.columns = ["trades", "win rate", "avg R", "total R"]
    dd = lambda x: (x / x.cummax() - 1).min()  # noqa: E731
    fmt = lambda d: (f"| {d['trades']} | {d['win_rate']:.0%} | {d['avg_r']:+.2f} | {d['median_r']:+.2f} | "  # noqa: E731
                     f"{d['profit_factor']:.2f} | {d['total_r']:+.1f} | {d['max_dd_r']:.1f} | "
                     f"{d['worst_losing_streak']} | {d['gap_stops']} | {d['avg_hold_days']:.0f} |")
    lines = [
        f"# Swing Radar VCP backtest ({START} to {eq.index[-1].date()})",
        "",
        f"Universe: today's S&P 500 ({n_names} names with data). Run {date.today()}.",
        "",
        "| Version | Trades | Win rate | Avg R (after fees) | Median R | Profit factor | Total R | Max drawdown (R) | Worst losing streak | Gap-down stops | Avg hold (days) |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
        f"| Bot rules (max {MAX_OPEN} open) " + fmt(s),
        "| Every signal (no slot limit) " + fmt(sa),
        "",
        "Breakeven win rate at a 2R target is about 34% before fees.",
        "",
        f"**Equity, 1% risk per trade, bot rules:** CAGR {cagr(eq.strategy):+.1%}, "
        f"max drawdown {dd(eq.strategy):.1%}, end value {eq.strategy.iloc[-1]:.2f}x.  ",
        f"**SPY buy-and-hold (price only):** CAGR {cagr(eq.spy):+.1%}, max drawdown {dd(eq.spy):.1%}, "
        f"end value {eq.spy.iloc[-1]:.2f}x.",
        "",
        "## By year (bot rules)",
        "",
        "| Year | Trades | Win rate | Avg R | Total R |",
        "|---|---|---|---|---|",
        *[f"| {y} | {int(r.trades)} | {r['win rate']:.0%} | {r['avg R']:+.2f} | {r['total R']:+.1f} |"
          for y, r in by_year.iterrows()],
        "",
        "## Biases to keep in mind",
        "- Survivorship: today's S&P 500 list. Stocks that fell out (often losers) are missing, which flatters momentum strategies.",
        "- Intraday order of high/low is unknown; a day that hits both stop and target counts as a stop.",
        "- No slippage beyond gaps; fees are Trading 212's 0.15% FX per side.",
        "- Fractional shares assumed (Trading 212 allows them).",
    ]
    return "\n".join(lines) + "\n"


def main() -> int:
    screen.vcp_for = _fast_vcp_for
    OUT.mkdir(exist_ok=True)
    tickers = universe()
    print(f"Downloading {len(tickers)} names + SPY from {HISTORY_START}")
    data = download(tickers + ["SPY"])
    spy = data.pop("SPY", None)
    if spy is None:
        print("No SPY data")
        return 1
    data = {t: _attach_arrays(t, df) for t, df in data.items()}
    print(f"{len(data)} names with data")
    days, sig = signals(data, spy)
    tr = simulate(data, days, sig, MAX_OPEN)
    tr_all = simulate(data, days, sig, 10_000)
    eq = equity(tr[tr.outcome != "open at end"], spy)
    tr.to_csv(OUT / "trades.csv", index=False)
    tr_all.to_csv(OUT / "trades_all_signals.csv", index=False)
    eq.to_csv(OUT / "equity.csv")
    (OUT / "results.md").write_text(report(tr, tr_all, eq, len(data)))
    print((OUT / "results.md").read_text())
    return 0


if __name__ == "__main__":
    sys.exit(main())
