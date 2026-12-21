# Swing Radar VCP backtest (2012-01-01 to 2026-12-21)

Universe: today's S&P 500 (500 names with data). Run 2026-12-21.

| Version | Trades | Win rate | Avg R (after fees) | Median R | Profit factor | Total R | Max drawdown (R) | Worst losing streak | Gap-down stops | Avg hold (days) |
|---|---|---|---|---|---|---|---|---|---|---|
| Bot rules (max 5 open) | 267 | 43% | +0.23 | -1.03 | 1.37 | +61.4 | -15.5 | 11 | 21 | 64 |
| Every signal (no slot limit) | 391 | 46% | +0.34 | -1.03 | 1.58 | +132.6 | -22.4 | 11 | 36 | 64 |

Breakeven win rate at a 2R target is about 34% before fees.

**Equity, 1% risk per trade, bot rules:** CAGR +4.0%, max drawdown -14.8%, end value 1.79x.  
**SPY buy-and-hold (price only):** CAGR +12.4%, max drawdown -34.1%, end value 5.74x.

## By year (bot rules)

| Year | Trades | Win rate | Avg R | Total R |
|---|---|---|---|---|
| 2012 | 19 | 32% | -0.10 | -2.0 |
| 2013 | 18 | 78% | +1.29 | +23.2 |
| 2014 | 14 | 43% | +0.26 | +3.6 |
| 2015 | 20 | 50% | +0.43 | +8.6 |
| 2016 | 17 | 29% | -0.16 | -2.8 |
| 2017 | 21 | 67% | +0.95 | +20.0 |
| 2018 | 26 | 31% | -0.11 | -2.8 |
| 2019 | 9 | 89% | +1.59 | +14.3 |
| 2020 | 9 | 22% | -0.43 | -3.9 |
| 2021 | 25 | 44% | +0.28 | +7.0 |
| 2022 | 15 | 27% | -0.25 | -3.7 |
| 2023 | 19 | 26% | -0.24 | -4.6 |
| 2024 | 22 | 32% | -0.10 | -2.1 |
| 2025 | 15 | 40% | +0.10 | +1.5 |
| 2026 | 18 | 44% | +0.29 | +5.2 |

## Biases to keep in mind
- Survivorship: today's S&P 500 list. Stocks that fell out (often losers) are missing, which flatters momentum strategies.
- Intraday order of high/low is unknown; a day that hits both stop and target counts as a stop.
- No slippage beyond gaps; fees are Trading 212's 0.15% FX per side.
- Fractional shares assumed (Trading 212 allows them).
