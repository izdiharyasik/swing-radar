# ETF dual momentum backtest (2008-05-29 to 2026-12-21)

SPY / VEU / IEF / BIL total-return prices from Yahoo. Run 2026-12-21. Rules fixed before the run (see backtest3.py).

## Out-of-sample 2020-26

| Strategy | Fees/side | CAGR | Max drawdown | Sharpe | Volatility |
|---|---|---|---|---|---|
| Ensemble dual momentum | 15bps | +6.3% | -32.5% | 0.45 | 16.6% |
| Classic GEM | 15bps | +6.0% | -33.7% | 0.41 | 18.9% |
| Ensemble dual momentum | 30bps | +5.6% | -32.6% | 0.42 | 16.6% |
| Classic GEM | 30bps | +5.3% | -33.7% | 0.37 | 18.9% |
| SPY buy-and-hold | – | +13.9% | -33.7% | 0.75 | 20.2% |
| 60/40 SPY/IEF | – | +8.4% | -21.3% | 0.73 | 12.1% |

## In-sample 2012-19

| Strategy | Fees/side | CAGR | Max drawdown | Sharpe | Volatility |
|---|---|---|---|---|---|
| Ensemble dual momentum | 15bps | +10.3% | -13.2% | 0.92 | 11.5% |
| Classic GEM | 15bps | +9.4% | -20.6% | 0.80 | 12.3% |
| Ensemble dual momentum | 30bps | +9.7% | -14.1% | 0.86 | 11.5% |
| Classic GEM | 30bps | +9.0% | -21.1% | 0.77 | 12.3% |
| SPY buy-and-hold | – | +14.6% | -19.3% | 1.13 | 12.8% |
| 60/40 SPY/IEF | – | +9.9% | -10.6% | 1.36 | 7.1% |

## Crisis 2008-11

| Strategy | Fees/side | CAGR | Max drawdown | Sharpe | Volatility |
|---|---|---|---|---|---|
| Ensemble dual momentum | 15bps | +0.9% | -20.2% | 0.14 | 17.0% |
| Classic GEM | 15bps | +5.6% | -20.9% | 0.38 | 19.2% |
| Ensemble dual momentum | 30bps | -0.3% | -21.1% | 0.07 | 17.0% |
| Classic GEM | 30bps | +5.2% | -21.2% | 0.36 | 19.2% |
| SPY buy-and-hold | – | -0.8% | -50.7% | 0.12 | 29.4% |
| 60/40 SPY/IEF | – | +3.9% | -30.8% | 0.32 | 15.7% |

## Full 2008-26

| Strategy | Fees/side | CAGR | Max drawdown | Sharpe | Volatility |
|---|---|---|---|---|---|
| Ensemble dual momentum | 15bps | +7.0% | -32.5% | 0.54 | 14.7% |
| Classic GEM | 15bps | +7.5% | -33.7% | 0.53 | 16.4% |
| Ensemble dual momentum | 30bps | +6.3% | -32.6% | 0.49 | 14.7% |
| Classic GEM | 30bps | +7.0% | -33.7% | 0.50 | 16.4% |
| SPY buy-and-hold | – | +11.3% | -50.7% | 0.64 | 19.8% |
| 60/40 SPY/IEF | – | +8.2% | -30.8% | 0.76 | 11.1% |

## Switches (15 bps)

- Ensemble dual momentum: 179 tranche switches, 9.6 a year
- Classic GEM: 29 tranche switches, 1.6 a year

## Pre-registered verdict (ensemble, out-of-sample, 15 bps)

**FAIL** — drawdown <= 0.6x SPY's ✗, CAGR >= SPY - 4 pts ✗, Sharpe >= 0.8x SPY ✗, drawdown and CAGR tests hold at 30 bps ✗

## Known limits
- US ETFs stand in for UCITS versions (similar indices, different fees/tax drag).
- One-day signal lag at the close; no slippage; no taxes (an ISA removes them).
