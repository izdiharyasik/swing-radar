"""ETF dual momentum backtest. Rules and pass test fixed BEFORE the first run (2026-12-21).

Assets (US ETFs as long-history stand-ins for UCITS equivalents; total-return prices):
  US stocks SPY (~CSPX/VUAG), ex-US stocks VEU (~VEVE/ISAC ex-US), bonds IEF (~IBTM),
  cash BIL (~IB01).

A. Classic GEM (Antonacci): at each month-end, 12-month return of SPY vs VEU; hold the
   winner if it beat BIL over 12 months, else hold IEF. Trade at the next day's close.
B. Ensemble GEM (primary): score = average of 3/6/9/12-month returns (63/126/189/252 days).
   Best of SPY/VEU if its score > BIL's; else IEF if IEF's score > BIL's; else BIL.
   Money split into 4 tranches; each week one tranche is re-decided (each tranche
   every 4 weeks), at the next day's close.
Benchmarks: SPY buy-and-hold, 60/40 SPY/IEF rebalanced monthly (both total return).
Costs: 15 bps per side on every switch (30 bps stress run). Cash in the strategy = BIL.

Pass test (out-of-sample 2020-01-01 .. end, 15 bps), for B:
  max drawdown no worse than 0.6x SPY's, CAGR >= SPY CAGR - 4 points,
  Sharpe >= 0.8x SPY's, and still passes the drawdown and CAGR tests at 30 bps.
"""
from __future__ import annotations

import math
import sys
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

OUT = Path(__file__).resolve().parent / "backtest"
TICKERS = ["SPY", "VEU", "IEF", "BIL"]
OOS = "2020-01-01"
LOOKS = (63, 126, 189, 252)


def load() -> pd.DataFrame:
    import yfinance as yf
    px = yf.download(TICKERS, start="2007-01-01", auto_adjust=True, progress=False)["Close"]
    return px[TICKERS].dropna()


def pick(score: pd.Series) -> str:
    best = "SPY" if score["SPY"] >= score["VEU"] else "VEU"
    if score[best] > score["BIL"]:
        return best
    return "IEF" if score["IEF"] > score["BIL"] else "BIL"


def pick_classic(r12: pd.Series) -> str:
    best = "SPY" if r12["SPY"] >= r12["VEU"] else "VEU"
    return best if r12[best] > r12["BIL"] else "IEF"


def simulate(px: pd.DataFrame, fee: float, ensemble: bool):
    rets = px.pct_change().fillna(0)
    ens = sum(px / px.shift(n) - 1 for n in LOOKS) / len(LOOKS)
    r12 = px / px.shift(252) - 1
    days = px.index[252:]
    if ensemble:
        wk = pd.Series([d.isocalendar()[:2] for d in days], index=days)
        last_of_week = wk != wk.shift(-1)
        week_no = (wk != wk.shift()).cumsum() - 1
        n_tr = 4
    else:
        m = pd.Series(days.to_period("M"), index=days)
        last_of_week = m != m.shift(-1)
        week_no = pd.Series(0, index=days)
        n_tr = 1
    hold = [None] * n_tr
    val = np.full(n_tr, 1.0 / n_tr)
    queued: dict[int, str] = {}
    curve, switches, log = {}, 0, []
    for i, d in enumerate(days):
        r = rets.loc[d]
        for k in range(n_tr):
            if hold[k]:
                val[k] *= 1 + r[hold[k]]
        for k, asset in queued.items():          # act at today's close
            if hold[k] != asset:
                val[k] *= (1 - fee) if hold[k] is None else (1 - fee) ** 2
                switches += hold[k] is not None
                log.append({"date": str(d.date()), "tranche": k, "from": hold[k], "to": asset})
                hold[k] = asset
        queued = {}
        curve[d] = val.sum()
        if last_of_week.loc[d]:
            k = int(week_no.loc[d]) % n_tr if ensemble else 0
            queued[k] = pick(ens.loc[d]) if ensemble else pick_classic(r12.loc[d])
            if i == 0 or any(h is None for h in hold):  # start: fill every empty tranche
                for j in range(n_tr):
                    if hold[j] is None:
                        queued[j] = queued[k]
    return pd.Series(curve), switches, pd.DataFrame(log)


def metrics(eq: pd.Series) -> dict:
    eq = eq / eq.iloc[0]
    yrs = (eq.index[-1] - eq.index[0]).days / 365.25
    r = eq.pct_change().dropna()
    return {"cagr": eq.iloc[-1] ** (1 / yrs) - 1, "maxdd": (eq / eq.cummax() - 1).min(),
            "sharpe": r.mean() / r.std() * math.sqrt(252), "vol": r.std() * math.sqrt(252)}


def main() -> int:
    OUT.mkdir(exist_ok=True)
    px = load()
    rets = px.pct_change().fillna(0)
    curves, nsw = {}, {}
    for fee in (0.0015, 0.0030):
        for name, ensb in (("Ensemble dual momentum", True), ("Classic GEM", False)):
            eq, sw, log = simulate(px, fee, ensb)
            curves[(name, fee)] = eq
            nsw[(name, fee)] = sw
            if fee == 0.0015:
                log.to_csv(OUT / f"switches_{'ensemble' if ensb else 'classic'}.csv", index=False)
    idx = curves[("Classic GEM", 0.0015)].index
    spy = px.SPY.loc[idx]
    m = pd.Series(idx.to_period("M"), index=idx)
    w = rets.loc[idx, ["SPY", "IEF"]]
    sixty, v = {}, np.array([0.6, 0.4])
    for i, d in enumerate(idx):
        v = v * (1 + w.loc[d].to_numpy())
        sixty[d] = v.sum()
        if i + 1 < len(idx) and m.iloc[i + 1] != m.iloc[i]:
            v = np.array([0.6, 0.4]) * v.sum()
    bench = {"SPY buy-and-hold": spy, "60/40 SPY/IEF": pd.Series(sixty)}
    yrs = (idx[-1] - idx[0]).days / 365.25
    pers = {"Out-of-sample 2020-26": lambda s: s[s.index >= OOS],
            "In-sample 2012-19": lambda s: s[(s.index >= "2012-01-01") & (s.index < OOS)],
            "Crisis 2008-11": lambda s: s[s.index < "2012-01-01"],
            f"Full {idx[0].year}-26": lambda s: s}
    L = [f"# ETF dual momentum backtest ({idx[0].date()} to {idx[-1].date()})", "",
         f"SPY / VEU / IEF / BIL total-return prices from Yahoo. Run {date.today()}. Rules fixed before the run (see backtest3.py).", ""]
    for per, f in pers.items():
        L += [f"## {per}", "", "| Strategy | Fees/side | CAGR | Max drawdown | Sharpe | Volatility |", "|---|---|---|---|---|---|"]
        for (name, fee), eq in curves.items():
            x = metrics(f(eq))
            L.append(f"| {name} | {fee * 1e4:.0f}bps | {x['cagr']:+.1%} | {x['maxdd']:.1%} | {x['sharpe']:.2f} | {x['vol']:.1%} |")
        for name, eq in bench.items():
            x = metrics(f(eq))
            L.append(f"| {name} | – | {x['cagr']:+.1%} | {x['maxdd']:.1%} | {x['sharpe']:.2f} | {x['vol']:.1%} |")
        L.append("")
    L += ["## Switches (15 bps)", ""]
    for name in ("Ensemble dual momentum", "Classic GEM"):
        L.append(f"- {name}: {nsw[(name, 0.0015)]} tranche switches, {nsw[(name, 0.0015)] / yrs:.1f} a year")
    o = lambda s: s[s.index >= OOS]  # noqa: E731
    s_ = metrics(o(spy))
    e15, e30 = metrics(o(curves[("Ensemble dual momentum", 0.0015)])), metrics(o(curves[("Ensemble dual momentum", 0.0030)]))
    checks = {"drawdown <= 0.6x SPY's": e15["maxdd"] >= 0.6 * s_["maxdd"],
              "CAGR >= SPY - 4 pts": e15["cagr"] >= s_["cagr"] - 0.04,
              "Sharpe >= 0.8x SPY": e15["sharpe"] >= 0.8 * s_["sharpe"],
              "drawdown and CAGR tests hold at 30 bps": e30["maxdd"] >= 0.6 * s_["maxdd"] and e30["cagr"] >= s_["cagr"] - 0.04}
    ok = all(checks.values())
    L += ["", "## Pre-registered verdict (ensemble, out-of-sample, 15 bps)", "",
          f"**{'PASS' if ok else 'FAIL'}** — " + ", ".join(f"{k} {'✓' if v else '✗'}" for k, v in checks.items()), "",
          "## Known limits", "- US ETFs stand in for UCITS versions (similar indices, different fees/tax drag).",
          "- One-day signal lag at the close; no slippage; no taxes (an ISA removes them)."]
    pd.DataFrame({f"{n} {f * 1e4:.0f}bps": c for (n, f), c in curves.items()}).assign(
        SPY=spy / spy.iloc[0], sixty_forty=bench["60/40 SPY/IEF"]).round(4).to_csv(OUT / "equity_dualmom.csv")
    (OUT / "results_dualmom.md").write_text("\n".join(L) + "\n")
    print("\n".join(L))
    return 0


if __name__ == "__main__":
    sys.exit(main())
