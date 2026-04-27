# Phase 6 Stock Call Classification Review

## Scope

Phase 6 tightened stock-call selection inside `scripts/run_local_options_daily_backtest.py` for low-priced, low-volatility grind names. The new filter keeps the broader Phase 5 stock breakout logic intact, but adds an extra gate when:

- `close < 75`
- `avg_abs_ret20 < 0.015`

For those names, calls are now rejected unless the breakout remains controlled across short-term extension, moving-average stretch, volume, and 52-week-high proximity.

## Verification

- `venv/bin/python -m py_compile scripts/run_local_options_daily_backtest.py tests/unit/test_local_options_daily_backtest.py`
- `venv/bin/python -m pytest tests/unit/test_local_options_daily_backtest.py -q`
- Result: `12 passed`

## Benchmark

Retained baseline before Phase 6:

- report: `logs/local_options_daily_backtest_20260322_085355_468905.json`
- trades: `16`
- wins / losses: `7 / 9`
- net pnl: `+$205.30`
- ROI on premium: `+3.42%`
- stock lane: `13` trades, `-$410.20`, `-9.73%`
- ETF lane: `3` trades, `+$615.50`, `+34.36%`

Phase 6 candidate:

- report: `logs/local_options_daily_backtest_20260322_090121_620013.json`
- trades: `13`
- wins / losses: `7 / 6`
- net pnl: `+$720.90`
- ROI on premium: `+15.14%`
- stock lane: `10` trades, `+$105.40`, `+3.55%`
- ETF lane: `3` trades, `+$615.50`, `+34.36%`

## What Changed

The ETF sleeve was unchanged. The improvement came entirely from stock-call selection.

Removed stock-call trades:

- `BAC 2024-01-31`: `-$187.60`
- `BAC 2024-03-08`: `-$115.20`
- `BAC 2024-07-03`: `-$178.80`
- `BAC 2024-11-11`: `-$104.00`
- `AAPL 2024-11-27`: `+$117.40`

Added / shifted stock-call trades:

- `AAPL 2024-07-03`: `+$171.20`
- `AMZN 2024-03-08`: `-$123.80`

Net effect:

- the low-price BAC churn cluster was largely removed
- the best BAC winner (`BAC 2024-07-09`, `+$302.10`) remained
- the stock lane moved from negative to positive

## Interpretation

The retained failure mode was real: low-priced grind names were being treated like valid breakout calls even when the setup was already extended relative to their usual daily movement. The added filter reduced that specific class of false positives without harming the ETF sleeve.

There is still a remaining stock-call weakness:

- `AMZN` now dominates the residual stock losses
- `AAPL` still has two meaningful losing calls

That means the next phase should not revisit BAC-style grind filters. The next target should be medium/high-priced momentum names where the setup passes the breakout logic but still fails to follow through.

## Retention Decision

Retain Phase 6.

New active baseline:

- `logs/local_options_daily_backtest_20260322_090121_620013.json`

Next research target:

- classify and tighten `AMZN`/`AAPL` style stock-call failures without degrading the ETF sleeve
