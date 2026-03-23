# Phase 5 Harness Cleanup Review

Phase 5 addressed the trust issues found in the review of the local daily options backtest harness.

## Changes

- explicit same-bar daily exit precedence in
  [scripts/run_local_options_daily_backtest.py](/Users/sirichaparala/Desktop/Trading-bot-2026/scripts/run_local_options_daily_backtest.py)
  with conservative ordering:
  `underlying_invalidation -> stop_loss -> take_profit`
- `underlying_invalidation` now uses the same symbol cooldown semantics as `stop_loss`
- dead backtest knobs were removed from the local harness CLI/config surface:
  - `stock_call_high_proximity`
  - `stock_bull_score_min`
  - `stock_bear_score_min`
  - `stock_opposing_score_max`
- the family-runner wrapper was updated to stop passing removed flags

## Verification

- `venv/bin/python -m pytest tests/unit/test_local_options_daily_backtest.py -q`
- Result: `10 passed`

New coverage added:

- same-bar protective exit precedence
- invalidation-triggered cooldown behavior

## Benchmark

- pre-cleanup retained baseline:
  [local_options_daily_backtest_20260322_084431_990085.json](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/local_options_daily_backtest_20260322_084431_990085.json)
- post-cleanup retained baseline:
  [local_options_daily_backtest_20260322_085355_468905.json](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/local_options_daily_backtest_20260322_085355_468905.json)

Headline result did not change:

- trades: `16`
- win rate: `43.75%`
- net pnl: `+$205.30`
- ROI on premium: `+3.42%`
- ETF lane: `+$615.50`
- stock lane: `-$410.20`

That is the correct outcome for this phase. The cleanup improved modeling clarity and reduced false configurability without changing the retained strategy result.

## What Changed In The Report

The main numerical difference is in diagnostics, not PnL:

- `underlying_invalidation_exits` remain present
- `blocked_symbol_cooldown` increases because invalidation now behaves like a defensive stop
- stop-overshoot metrics remain:
  - average stop overshoot: `13.15%`
  - max stop overshoot: `28.22%`

## Active Baseline

The active retained combined 2024 benchmark is now:

- [local_options_daily_backtest_20260322_085355_468905.json](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/local_options_daily_backtest_20260322_085355_468905.json)

Future strategy work should compare against this cleaned baseline, not the earlier pre-cleanup report.
