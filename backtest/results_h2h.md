# Head-to-head: Clenow momentum vs VCP v2 vs live VCP (2012-01-01 to 2026-12-21)

Point-in-time S&P 500 membership; 628 of 854 historical members had Yahoo data. Run 2026-12-21. Rules fixed before the run (see backtest2.py).

## Out-of-sample 2020-26

| Strategy | Fees/side | CAGR | Max drawdown | Sharpe | Volatility |
|---|---|---|---|---|---|
| Clenow momentum | 15bps | +5.8% | -27.2% | 0.40 | 18.5% |
| VCP v2 | 15bps | -2.9% | -29.4% | -0.30 | 8.6% |
| VCP v1 (live bot) | 15bps | +1.3% | -16.1% | 0.21 | 7.4% |
| Clenow momentum | 30bps | +4.2% | -27.6% | 0.31 | 18.5% |
| VCP v2 | 30bps | -3.7% | -31.1% | -0.39 | 8.7% |
| VCP v1 (live bot) | 30bps | +0.5% | -17.3% | 0.11 | 7.4% |
| SPY buy-and-hold (price only) | – | +12.3% | -34.1% | 0.68 | 20.2% |

## In-sample 2012-19

| Strategy | Fees/side | CAGR | Max drawdown | Sharpe | Volatility |
|---|---|---|---|---|---|
| Clenow momentum | 15bps | +10.4% | -16.1% | 0.74 | 14.9% |
| VCP v2 | 15bps | +7.8% | -11.2% | 0.83 | 9.6% |
| VCP v1 (live bot) | 15bps | +4.4% | -13.0% | 0.58 | 8.0% |
| Clenow momentum | 30bps | +8.7% | -16.8% | 0.64 | 14.8% |
| VCP v2 | 30bps | +7.1% | -11.8% | 0.76 | 9.6% |
| VCP v1 (live bot) | 30bps | +3.6% | -13.8% | 0.49 | 8.0% |
| SPY buy-and-hold (price only) | – | +12.3% | -20.2% | 0.97 | 12.9% |

## Full

| Strategy | Fees/side | CAGR | Max drawdown | Sharpe | Volatility |
|---|---|---|---|---|---|
| Clenow momentum | 15bps | +8.3% | -29.3% | 0.57 | 16.6% |
| VCP v2 | 15bps | +2.7% | -29.4% | 0.33 | 9.2% |
| VCP v1 (live bot) | 15bps | +2.9% | -16.1% | 0.41 | 7.7% |
| Clenow momentum | 30bps | +6.6% | -31.4% | 0.47 | 16.7% |
| VCP v2 | 30bps | +1.9% | -31.1% | 0.25 | 9.2% |
| VCP v1 (live bot) | 30bps | +2.2% | -17.3% | 0.32 | 7.7% |
| SPY buy-and-hold (price only) | – | +12.4% | -34.1% | 0.78 | 16.7% |

## Trades (15 bps)

| Strategy | Trades | Per year | Win rate | Avg trade return | Median hold (days) |
|---|---|---|---|---|---|
| Clenow momentum | 1684 | 113 | 47% | +2.36% | 56 |
| VCP v2 | 260 | 17 | 37% | +0.77% | 46 |
| VCP v1 (live bot) | 228 | 15 | 42% | +1.16% | 40 |

## Pre-registered verdict (out-of-sample, 15 bps)

- **Clenow momentum: FAIL** — Sharpe >= 0.8x SPY ✗, drawdown smaller than SPY ✓, CAGR > 0 ✓, CAGR > 0 at 30 bps ✓
- **VCP v2: FAIL** — Sharpe >= 0.8x SPY ✗, drawdown smaller than SPY ✓, CAGR > 0 ✗, CAGR > 0 at 30 bps ✗
- **VCP v1 (live bot): FAIL** — Sharpe >= 0.8x SPY ✗, drawdown smaller than SPY ✓, CAGR > 0 ✓, CAGR > 0 at 30 bps ✓

**Winner:** none passed: keep the live bot small, test ETF dual momentum next

## Known limits
- Delisted names Yahoo no longer serves are missing (residual survivorship bias).
- Cash earns nothing; SPY excludes dividends; no taxes.
- Clenow: no fortnightly re-sizing; VCP: daily high/low approximate the bot's intraday checks.
