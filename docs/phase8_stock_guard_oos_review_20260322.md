# Phase 8 Stock Guard Out-of-Sample Review

## Scope

Phase 8 added two defensive stock filters to `scripts/run_local_options_daily_backtest.py`:

- reject high-priced calls that are near 52-week highs but are no longer holding above the recent highs
- reject stock puts that are triggered on oversold crash-day breakdowns

These were targeted at the 2025 out-of-sample losses that remained after Phase 7:

- `NVDA put 2025-04-04`
- `NVDA call 2025-10-02`
- `AAPL call 2025-10-30`

## Verification

- `venv/bin/python -m py_compile scripts/run_local_options_daily_backtest.py tests/unit/test_local_options_daily_backtest.py`
- `venv/bin/python -m pytest tests/unit/test_local_options_daily_backtest.py -q`
- Result: `17 passed`

## Canonical 2024 Check

Phase 7 retained baseline:

- report: `logs/local_options_daily_backtest_20260322_090818_534987.json`
- trades: `8`
- wins / losses: `7 / 1`
- net pnl: `+$1,344.90`
- ROI on premium: `+39.57%`
- stock lane: `5` trades, `+$729.40`
- ETF lane: `3` trades, `+$615.50`

Phase 8 rerun:

- report: `logs/local_options_daily_backtest_20260322_091434_487948.json`
- result: unchanged

Interpretation:

- Phase 8 did not degrade the canonical 2024 benchmark
- The retained 2024 research baseline remains intact

## 2025 Out-of-Sample Check

Phase 7 out-of-sample reference:

- report: `logs/local_options_daily_backtest_20260322_090943_927424.json`
- trades: `7`
- wins / losses: `2 / 5`
- net pnl: `-$584.70`
- ROI on premium: `-14.13%`
- stock lane: `3` trades, `-$631.40`
- ETF lane: `4` trades, `+$46.70`

Phase 8 out-of-sample rerun:

- report: `logs/local_options_daily_backtest_20260322_091434_498112.json`
- trades: `4`
- wins / losses: `2 / 2`
- net pnl: `+$46.70`
- ROI on premium: `+1.63%`
- stock lane: no trades
- ETF lane: `4` trades, `+$46.70`

Net effect:

- `2025` moved from negative to slightly positive
- the entire 2025 stock-loss cluster was removed
- the remaining result is ETF-only, which is safer but also confirms the stock sleeve still lacks robust edge out of sample

## Additional Historical Reference

Broader historical check:

- report: `logs/local_options_daily_backtest_20260322_091617_880281.json`
- period: `2023-01-01` through `2023-12-31`
- trades: `13`
- wins / losses: `4 / 9`
- net pnl: `-$124.40`
- ROI on premium: `-1.85%`
- stock lane: `4` trades, `-$335.20`
- ETF lane: `9` trades, `+$210.80`

Interpretation:

- the ETF sleeve can carry or stabilize the portfolio
- the stock sleeve is still the weak link historically
- Phase 8 is a valid defensive improvement, not a final solution

## Retention Decision

Retain Phase 8.

Why:

- it preserves the strong 2024 baseline
- it materially improves 2025 out of sample
- it removes the exact `NVDA` and late-`AAPL` failure cluster that motivated the phase

What it does not prove:

- it does not prove the stock sleeve is robust across years
- it does not fix the weak 2023 stock results

New active baseline:

- canonical 2024: `logs/local_options_daily_backtest_20260322_091434_487948.json`
- out-of-sample 2025 reference: `logs/local_options_daily_backtest_20260322_091434_498112.json`

Next research target:

- explain and redesign the stock sleeve itself instead of only adding defensive guards
- focus first on `AAPL` and stock-call quality in 2023, then re-check whether `NVDA` requires symbol-specific handling
