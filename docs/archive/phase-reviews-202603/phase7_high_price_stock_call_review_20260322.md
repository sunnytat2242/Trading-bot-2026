# Phase 7 High-Price Stock Call Review

## Scope

Phase 7 tightened the stock-call gate for medium and high-priced names inside `scripts/run_local_options_daily_backtest.py`.

The retained Phase 6 filter removed low-priced BAC-style grind breakouts. The remaining failures were mostly `AMZN` and `AAPL` call entries that fell into three patterns:

- overheated fresh breakouts already stretched far above the 20-day trend
- stale breakouts with weak follow-through
- soft breakouts with low participation and almost no separation above prior highs

Phase 7 rejects those patterns before contract selection.

## Verification

- `venv/bin/python -m py_compile scripts/run_local_options_daily_backtest.py tests/unit/test_local_options_daily_backtest.py`
- `venv/bin/python -m pytest tests/unit/test_local_options_daily_backtest.py -q`
- Result: `15 passed`

## Canonical Benchmark

Prior retained baseline:

- report: `logs/local_options_daily_backtest_20260322_090121_620013.json`
- trades: `13`
- wins / losses: `7 / 6`
- net pnl: `+$720.90`
- ROI on premium: `+15.14%`
- stock lane: `10` trades, `+$105.40`, `+3.55%`
- ETF lane: `3` trades, `+$615.50`, `+34.36%`

Phase 7 candidate:

- report: `logs/local_options_daily_backtest_20260322_090818_534987.json`
- trades: `8`
- wins / losses: `7 / 1`
- net pnl: `+$1,344.90`
- ROI on premium: `+39.57%`
- stock lane: `5` trades, `+$729.40`, `+45.37%`
- ETF lane: `3` trades, `+$615.50`, `+34.36%`

## What Changed

Removed stock-call trades from the retained 2024 benchmark:

- `AAPL 2024-05-22`: `-$125.80`
- `AAPL 2024-06-04`: `-$126.80`
- `AMZN 2024-02-12`: `-$109.80`
- `AMZN 2024-03-08`: `-$123.80`
- `AMZN 2024-11-07`: `-$97.80`
- `AMZN 2024-12-12`: `-$87.30`

Kept winners:

- `AAPL 2024-05-16`: `+$62.20`
- `AAPL 2024-07-03`: `+$171.20`
- `AMZN 2024-12-05`: `+$241.20`
- `BAC 2024-07-09`: `+$302.10`

One smaller replacement loss appeared:

- `AMZN 2024-11-08`: `-$47.30`

Net effect:

- the remaining `AMZN` and `AAPL` chase losses were mostly removed
- the stock sleeve improved from mildly positive to strongly positive
- the ETF sleeve was unchanged

## Out-of-Sample Check

Out-of-sample reference run:

- report: `logs/local_options_daily_backtest_20260322_090943_927424.json`
- period: `2025-01-01` through `2025-12-31`
- trades: `7`
- wins / losses: `2 / 5`
- net pnl: `-$584.70`
- ROI on premium: `-14.13%`
- stock lane: `3` trades, `-$631.40`, `-49.72%`
- ETF lane: `4` trades, `+$46.70`, `+1.63%`

The 2025 losses were concentrated in:

- `NVDA put 2025-04-04`: `-$356.30`
- `NVDA call 2025-10-02`: `-$123.80`
- `AAPL call 2025-10-30`: `-$151.30`

## Interpretation

Phase 7 is a valid improvement for the canonical 2024 benchmark. It removed the exact high-priced stock-call failure cluster that remained after Phase 6.

It is not enough to claim the strategy is robust across periods. The 2025 out-of-sample check is still negative, and the failure cluster has shifted:

- away from low-priced BAC churn
- away from 2024 `AMZN` chase calls
- toward 2025 `NVDA` and late-2025 `AAPL`

That means the next phase should not keep tuning the 2024 `AMZN` behavior. The next step should examine:

- `NVDA` stock entries across both calls and puts
- whether market-bias gating is too weak for high-beta names in 2025
- whether symbol-specific trend acceleration is overwhelming the current entry and exit logic

## Retention Decision

Retain Phase 7 as the new 2024 research baseline, but do not treat it as production-ready.

New active canonical baseline:

- `logs/local_options_daily_backtest_20260322_090818_534987.json`

Required next validation target:

- 2025 `NVDA` and `AAPL` stock failures
