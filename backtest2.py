"""Head-to-head portfolio backtest: Clenow momentum vs VCP v2 vs VCP v1 (the live bot).

Rules and pass/fail criteria were fixed BEFORE the first run (2026-12-21) and must
not be tuned on the 2020-2026 results.

Universe: point-in-time S&P 500 membership (fja05680/sp500 "Ticker Intervals").
A stock is only traded while it was actually in the index. Names Yahoo no longer
has (most delistings, old tickers) are missing, so some survivorship bias remains.

Common: start equity 1.0, cash earns 0, fees 15 bps per side (and a 30 bps run),
fractional shares, daily bars from yfinance.

A. Clenow, "Stocks on the Move" (weekly)
   score   = annualised slope of a 90-day regression of ln(close) x R^2
   eligible: index member, close > 100-day SMA, no daily move > 15% in 90 days
   signal on the first trading day of each week with weekday >= Wednesday, trade at next open
   sell    if not in the top 20% of eligible names, below its 100-day SMA, a > 15% move,
           or no longer in the index
   buy     only if SPY close > its 200-day SMA: walk the ranking, size = 0.1% of equity / ATR(20),
           until cash runs out. (Simplification: no fortnightly re-sizing.)

B. VCP v2 = live screen entries with three changes
   - new entries only when SPY close > its 200-day SMA (on the signal day)
   - no 2R target: initial stop intraday, then exit at next open after a close below the
     lowest low of the prior 20 sessions
   - up to 10 positions, 1% of equity at risk each (capped by cash)

C. VCP v1 = the live bot: 5 slots, 2R target on a touch, 1% risk, no market filter.

Pre-registered pass test (out-of-sample 2020-01-01 .. end, 15 bps):
   Sharpe >= 0.8 x SPY's Sharpe, max drawdown smaller than SPY's, CAGR > 0,
   and CAGR still > 0 at 30 bps.  Winner = the passing strategy with the best OOS Sharpe.
   If none pass: keep the live bot small and test ETF dual momentum next.
"""
from __future__ import annotations

import io
import math
import sys
import time
import urllib.request
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

import screen
from screen import analyse, status_for

OUT = Path(__file__).resolve().parent / "backtest"
START = "2012-01-01"
OOS = "2020-01-01"
HISTORY_START = "2010-06-01"
INTERVALS_URL = "https://raw.githubusercontent.com/fja05680/sp500/master/S%26P%20500%20Ticker%20Intervals.csv"
ENTRY_STATUSES = {"At pivot", "Near pivot"}
CHASE_LIMIT, COOLDOWN_DAYS, DROP_AFTER = 0.03, 14, screen.DROP_AFTER_SESSIONS

ARR: dict[str, dict] = {}
CURRENT = {"t": None}


def _fast_vcp_for(df, end):
    a = ARR[CURRENT["t"]]
    s = max(0, end - screen.VCP_LOOKBACK)
    bars = [{"date": a["d"][i], "open": a["o"][i], "high": a["h"][i], "low": a["l"][i],
             "close": a["c"][i], "volume": a["v"][i]} for i in range(s, end)]
    return screen.calculate_vcp_pattern(bars[::-1], lookback_days=screen.VCP_LOOKBACK)


# ── data ─────────────────────────────────────────────────────────────────────
def membership() -> pd.DataFrame:
    with urllib.request.urlopen(INTERVALS_URL, timeout=60) as r:
        m = pd.read_csv(io.StringIO(r.read().decode()))
    m["start_date"] = pd.to_datetime(m.start_date)
    m["end_date"] = pd.to_datetime(m.end_date)
    m = m[m.end_date.isna() | (m.end_date >= pd.Timestamp(START))].copy()
    m["yahoo"] = m.ticker.str.replace(".", "-", regex=False)
    return m


def download(tickers):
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
                df = df[(df.Close > 0) & (df.Volume > 0) & (df.Open > 0)]
                if len(df) >= 260:
                    out[t] = df
            except KeyError:
                pass
        time.sleep(1)
    return out


def member_mask(m: pd.DataFrame, t: str, idx: pd.DatetimeIndex) -> np.ndarray:
    mask = np.zeros(len(idx), dtype=bool)
    for _, r in m[m.yahoo == t].iterrows():
        end = r.end_date if pd.notna(r.end_date) else pd.Timestamp("2100-01-01")
        mask |= (idx >= r.start_date) & (idx < end)
    return mask


# ── indicators ───────────────────────────────────────────────────────────────
def clenow_score(c: np.ndarray, n: int = 90) -> np.ndarray:
    out = np.full(len(c), np.nan)
    if len(c) < n:
        return out
    y = np.log(c)
    w = np.lib.stride_tricks.sliding_window_view(y, n)
    x = np.arange(n, dtype=float)
    xm = x - x.mean()
    ym = w - w.mean(axis=1, keepdims=True)
    slope = (ym @ xm) / (xm @ xm)
    r2 = (slope ** 2) * (xm @ xm) / np.maximum((ym ** 2).sum(axis=1), 1e-12)
    out[n - 1:] = (np.exp(slope * 252) - 1) * r2
    return out


def prep(t, df, spy6m, mmask):
    c, h, l = df.Close, df.High, df.Low
    s50, s100, s150, s200 = (c.rolling(k).mean() for k in (50, 100, 150, 200))
    hi52, lo52 = h.rolling(252, min_periods=1).max(), l.rolling(252, min_periods=1).min()
    trend = ((c > s150) & (c > s200) & (s150 > s200) & (s200 > s200.shift(21)) & (s50 > s150) & (s50 > s200)
             & (c > s50) & (c >= 1.3 * lo52) & (c >= 0.75 * hi52))
    rs = (c / c.shift(126) - 1) - spy6m.reindex(c.index)
    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    ARR[t] = {"d": [str(x.date()) for x in df.index], "o": df.Open.astype(float).tolist(),
              "h": h.astype(float).tolist(), "l": l.astype(float).tolist(),
              "c": c.astype(float).tolist(), "v": df.Volume.astype(float).tolist(),
              "pos": {d: i for i, d in enumerate(df.index)},
              "leader": (trend & (rs > 0)).fillna(False).to_numpy(),
              "member": mmask,
              "score": clenow_score(c.to_numpy(dtype=float)),
              "sma100": s100.to_numpy(), "atr20": tr.rolling(20).mean().to_numpy(),
              "bigmove": (c.pct_change().abs().rolling(90).max() > 0.15).to_numpy(),
              "low20": l.rolling(20).min().shift(1).to_numpy(),
              "last": df.index[-1]}


def vcp_signals(data, spy, days):
    spy6m = spy.Close / spy.Close.shift(126) - 1
    out = {}
    for k, d in enumerate(days):
        today = {}
        for t, df in data.items():
            a_ = ARR[t]
            i = a_["pos"].get(d)
            if i is None or i < 252 or not a_["leader"][i] or not a_["member"][i]:
                continue
            CURRENT["t"] = t
            a = analyse(t, df.iloc[:i + 1], float(spy6m.loc[d]))
            if a is not None and a["qualifies"] and not a["breakout"] and status_for(a) in ENTRY_STATUSES:
                today[t] = a
        out[d] = today
        if k % 250 == 0:
            print(f"vcp screen {d.date()}: {len(today)}", flush=True)
    return out


# ── portfolio engine ─────────────────────────────────────────────────────────
class Book:
    def __init__(self, fee):
        self.cash, self.fee, self.pos, self.trades, self.last_px = 1.0, fee, {}, [], {}

    def px(self, t, d):
        i = ARR[t]["pos"].get(d)
        if i is not None:
            self.last_px[t] = ARR[t]["c"][i]
        return self.last_px.get(t)

    def equity(self, d):
        return self.cash + sum(p["sh"] * (self.px(t, d) or p["entry"]) for t, p in self.pos.items())

    def buy(self, t, d, price, sh, **extra):
        cost = sh * price * (1 + self.fee)
        if cost > self.cash:
            sh = self.cash / (price * (1 + self.fee))
            cost = self.cash
        if sh * price < 1e-4:
            return False
        self.cash -= cost
        self.pos[t] = {"sh": sh, "entry": price, "entry_date": d, **extra}
        return True

    def sell(self, t, d, price, why):
        p = self.pos.pop(t)
        self.cash += p["sh"] * price * (1 - self.fee)
        ret = price * (1 - self.fee) / (p["entry"] * (1 + self.fee)) - 1
        r = ""
        if p.get("stop") and p["entry"] > p["stop"]:
            r = round((price * (1 - self.fee) - p["entry"] * (1 + self.fee)) / (p["entry"] - p["stop"]), 3)
        self.trades.append({"ticker": t, "entry_date": str(p["entry_date"].date()), "exit_date": str(d.date()),
                            "entry": round(p["entry"], 4), "exit": round(price, 4), "ret": round(ret, 4),
                            "r": r, "why": why})

    def delisted(self, d):
        for t in list(self.pos):
            if d > ARR[t]["last"]:
                self.sell(t, d, self.last_px.get(t, self.pos[t]["entry"]), "data ended")


def bar(t, d):
    a = ARR[t]
    i = a["pos"].get(d)
    return None if i is None else (a["o"][i], a["h"][i], a["l"][i], a["c"][i], i)


def run_clenow(data, spy, days, fee):
    b, curve, orders = Book(fee), {}, None
    spy_ok = (spy.Close > spy.Close.rolling(200).mean())
    week_seen = None
    for d in days:
        b.delisted(d)
        if orders:  # execute at today's open
            sells, buys = orders
            for t in sells:
                if t in b.pos and (x := bar(t, d)):
                    b.sell(t, d, x[0], "rank/trend exit")
            for t, risk_frac in buys:
                if t not in b.pos and (x := bar(t, d)):
                    b.buy(t, d, x[0], b.equity(d) * risk_frac / x[0])
            orders = None
        curve[d] = b.equity(d)
        wk = d.isocalendar()[:2]
        if d.weekday() < 2 or wk == week_seen:
            continue
        week_seen = wk
        elig = []
        for t in data:
            a = ARR[t]
            i = a["pos"].get(d)
            if i is None or not a["member"][i] or np.isnan(a["score"][i]) or np.isnan(a["sma100"][i]):
                continue
            ok = a["c"][i] > a["sma100"][i] and not a["bigmove"][i]
            elig.append((t, a["score"][i], ok, a["atr20"][i], a["c"][i]))
        ranked = sorted([e for e in elig if e[2]], key=lambda e: -e[1])
        top = {e[0] for e in ranked[:max(1, len(ranked) // 5)]}
        okset = {e[0] for e in elig if e[2]}
        sells = [t for t in b.pos if t not in top or t not in okset]
        buys = []
        if spy_ok.get(d, False):
            eq = b.equity(d)
            free = b.cash + sum(b.pos[t]["sh"] * (b.px(t, d) or 0) for t in sells)
            for t, s, ok, atr, c in ranked[:max(1, len(ranked) // 5)]:
                if t in b.pos or not atr or np.isnan(atr):
                    continue
                notional = eq * 0.001 / atr * c
                if notional > free:
                    break
                free -= notional
                buys.append((t, notional / eq))  # fraction of equity, re-applied at the open
        orders = (sells, buys)
    return pd.Series(curve), pd.DataFrame(b.trades)


def run_vcp(data, spy, days, sig, fee, v2: bool):
    b, curve, pending, cooldown = Book(fee), {}, {}, {}
    max_open = 10 if v2 else 5
    spy_ok = (spy.Close > spy.Close.rolling(200).mean())
    exit_next = set()
    for d in days:
        b.delisted(d)
        for t in list(exit_next):  # trailing exits decided at yesterday's close
            if t in b.pos and (x := bar(t, d)):
                b.sell(t, d, x[0], "trail")
                cooldown[t] = d
        exit_next.clear()
        for t in list(b.pos):
            x = bar(t, d)
            if x is None:
                continue
            o, h, l, c, i = x
            p = b.pos[t]
            if p["entry_date"] == d:
                continue
            if o <= p["stop"]:
                b.sell(t, d, o, "stop (gap)"); cooldown[t] = d
            elif l <= p["stop"]:
                b.sell(t, d, p["stop"], "stop"); cooldown[t] = d
            elif not v2 and o >= p["target"]:
                b.sell(t, d, o, "target (gap)"); cooldown[t] = d
            elif not v2 and h >= p["target"]:
                b.sell(t, d, p["target"], "target"); cooldown[t] = d
            elif v2 and not np.isnan(ARR[t]["low20"][i]) and c < ARR[t]["low20"][i]:
                exit_next.add(t)
        for t in list(pending):
            p = pending[t]
            x = bar(t, d)
            if x is None:
                continue
            o, h, l, c, i = x
            limit = p["trigger"] * (1 + CHASE_LIMIT)
            fill = None
            if o >= p["trigger"]:
                if o > limit:
                    del pending[t]
                    continue
                fill = o
            elif h >= p["trigger"]:
                fill = p["trigger"]
            if fill is not None:
                del pending[t]
                eq = b.equity(d)
                sh = eq * 0.01 / max(fill - p["stop"], 1e-9)
                if b.buy(t, d, fill, sh, stop=p["stop"], target=fill + 2 * (fill - p["stop"])):
                    if l <= p["stop"]:
                        b.sell(t, d, p["stop"], "stop"); cooldown[t] = d
            elif l <= p["stop"]:
                del pending[t]
        curve[d] = b.equity(d)
        today = sig[d]
        for t, p in pending.items():
            p["misses"] = 0 if t in today else p["misses"] + 1
        for t in [t for t, p in pending.items() if p["misses"] >= DROP_AFTER]:
            del pending[t]
        if v2 and not spy_ok.get(d, False):
            continue
        for a in sorted(today.values(), key=lambda a: a["risk"]):
            t = a["ticker"]
            if len(b.pos) + len(pending) >= max_open:
                break
            if t in b.pos or t in pending or (t in cooldown and (d - cooldown[t]).days < COOLDOWN_DAYS):
                continue
            pending[t] = {"trigger": a["trigger"], "stop": a["stop"], "misses": 0}
    return pd.Series(curve), pd.DataFrame(b.trades)


# ── metrics ──────────────────────────────────────────────────────────────────
def metrics(eq: pd.Series) -> dict:
    eq = eq / eq.iloc[0]
    yrs = (eq.index[-1] - eq.index[0]).days / 365.25
    r = eq.pct_change().dropna()
    return {"cagr": eq.iloc[-1] ** (1 / yrs) - 1, "maxdd": (eq / eq.cummax() - 1).min(),
            "sharpe": r.mean() / r.std() * math.sqrt(252) if r.std() > 0 else 0, "vol": r.std() * math.sqrt(252)}


def periods(eq):
    return {"Full": metrics(eq), "In-sample 2012-19": metrics(eq[eq.index < OOS]),
            "Out-of-sample 2020-26": metrics(eq[eq.index >= OOS])}


def main() -> int:
    screen.vcp_for = _fast_vcp_for
    OUT.mkdir(exist_ok=True)
    m = membership()
    tickers = sorted(m.yahoo.unique())
    print(f"{len(tickers)} tickers were S&P 500 members since {START}")
    data = download(tickers + ["SPY"])
    spy = data.pop("SPY")
    spy6m = spy.Close / spy.Close.shift(126) - 1
    for t, df in data.items():
        prep(t, df, spy6m, member_mask(m, t, df.index))
    print(f"{len(data)} with Yahoo data ({len(tickers) - len(data)} missing: delisted/renamed)")
    days = [d for d in spy.index if d >= pd.Timestamp(START)]
    sig = vcp_signals(data, spy, days)

    results, curves = {}, {}
    for fee in (0.0015, 0.0030):
        tag = f"{int(fee * 1e4)}bps"
        for name, fn in [("Clenow momentum", lambda: run_clenow(data, spy, days, fee)),
                         ("VCP v2", lambda: run_vcp(data, spy, days, sig, fee, True)),
                         ("VCP v1 (live bot)", lambda: run_vcp(data, spy, days, sig, fee, False))]:
            eq, tr = fn()
            results[(name, tag)] = (periods(eq), tr)
            curves[f"{name} {tag}"] = eq
            if fee == 0.0015:
                tr.to_csv(OUT / f"trades_{name.split()[0].lower()}{'_v2' if 'v2' in name else ''}{'_v1' if 'v1' in name else ''}.csv", index=False)
            print(name, tag, {k: round(v["cagr"], 4) for k, v in results[(name, tag)][0].items()}, flush=True)
    spy_eq = spy.Close[spy.Close.index >= pd.Timestamp(START)]
    spy_p = periods(spy_eq)
    pd.DataFrame(curves).assign(SPY=spy_eq / spy_eq.iloc[0]).round(4).to_csv(OUT / "equity_h2h.csv")

    L = [f"# Head-to-head: Clenow momentum vs VCP v2 vs live VCP ({START} to {days[-1].date()})", "",
         f"Point-in-time S&P 500 membership; {len(data)} of {len(tickers)} historical members had Yahoo data. "
         f"Run {date.today()}. Rules fixed before the run (see backtest2.py).", ""]
    for per in ("Out-of-sample 2020-26", "In-sample 2012-19", "Full"):
        L += [f"## {per}", "", "| Strategy | Fees/side | CAGR | Max drawdown | Sharpe | Volatility |", "|---|---|---|---|---|---|"]
        for (name, tag), (p, _) in results.items():
            x = p[per]
            L.append(f"| {name} | {tag} | {x['cagr']:+.1%} | {x['maxdd']:.1%} | {x['sharpe']:.2f} | {x['vol']:.1%} |")
        x = spy_p[per]
        L += [f"| SPY buy-and-hold (price only) | – | {x['cagr']:+.1%} | {x['maxdd']:.1%} | {x['sharpe']:.2f} | {x['vol']:.1%} |", ""]
    L += ["## Trades (15 bps)", "", "| Strategy | Trades | Per year | Win rate | Avg trade return | Median hold (days) |", "|---|---|---|---|---|---|"]
    yrs = (days[-1] - days[0]).days / 365.25
    for (name, tag), (_, tr) in results.items():
        if tag != "15bps" or tr.empty:
            continue
        hold = (pd.to_datetime(tr.exit_date) - pd.to_datetime(tr.entry_date)).dt.days.median()
        L.append(f"| {name} | {len(tr)} | {len(tr) / yrs:.0f} | {(tr.ret > 0).mean():.0%} | {tr.ret.mean():+.2%} | {hold:.0f} |")
    L += ["", "## Pre-registered verdict (out-of-sample, 15 bps)", ""]
    s_spy = spy_p["Out-of-sample 2020-26"]
    passing = []
    for name in ("Clenow momentum", "VCP v2", "VCP v1 (live bot)"):
        o = results[(name, "15bps")][0]["Out-of-sample 2020-26"]
        o30 = results[(name, "30bps")][0]["Out-of-sample 2020-26"]
        checks = {"Sharpe >= 0.8x SPY": o["sharpe"] >= 0.8 * s_spy["sharpe"],
                  "drawdown smaller than SPY": o["maxdd"] > s_spy["maxdd"],
                  "CAGR > 0": o["cagr"] > 0, "CAGR > 0 at 30 bps": o30["cagr"] > 0}
        ok = all(checks.values())
        if ok:
            passing.append((o["sharpe"], name))
        L.append(f"- **{name}: {'PASS' if ok else 'FAIL'}** — " + ", ".join(f"{k} {'✓' if v else '✗'}" for k, v in checks.items()))
    L += ["", f"**Winner:** {max(passing)[1] if passing else 'none passed: keep the live bot small, test ETF dual momentum next'}", "",
          "## Known limits", "- Delisted names Yahoo no longer serves are missing (residual survivorship bias).",
          "- Cash earns nothing; SPY excludes dividends; no taxes.",
          "- Clenow: no fortnightly re-sizing; VCP: daily high/low approximate the bot's intraday checks."]
    (OUT / "results_h2h.md").write_text("\n".join(L) + "\n")
    print("\n".join(L))
    return 0


if __name__ == "__main__":
    sys.exit(main())
