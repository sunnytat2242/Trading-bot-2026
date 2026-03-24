# Phase 4 Stock Exit Review

Phase 4 tested two stock-sleeve ideas after the Phase 3 combined baseline:

1. stock movement sufficiency gate plus underlying invalidation exit
2. underlying invalidation exit only

## Verification

- `venv/bin/python -m pytest tests/unit/test_local_options_daily_backtest.py -q`
- Result: `8 passed`

## Baselines

- Phase 3 retained baseline:
  [local_options_daily_backtest_20260322_083046_820327.json](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/local_options_daily_backtest_20260322_083046_820327.json)
- Phase 4 movement-gate variant:
  [local_options_daily_backtest_20260322_084209_099900.json](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/local_options_daily_backtest_20260322_084209_099900.json)
- Phase 4 retained variant, invalidation-only:
  [local_options_daily_backtest_20260322_084431_990085.json](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/local_options_daily_backtest_20260322_084431_990085.json)

## Result

### Rejected: movement gate + invalidation exit

This version made the system worse:

- trades: `16 -> 15`
- win rate: `43.75% -> 40.00%`
- net pnl: `+$205.30 -> -$150.50`
- stock lane: `-$410.20 -> -$766.00`

Conclusion:

- the movement sufficiency gate removed too much useful stock flow
- it did not solve the actual stock-call problem
- it should not remain active

### Kept: invalidation exit only

This version preserved the Phase 3 headline performance:

- trades: `16 -> 16`
- win rate: `43.75% -> 43.75%`
- net pnl: `+$205.30 -> +$205.30`
- stock lane: `-$410.20 -> -$410.20`

But it improved loss quality:

- underlying invalidation exits: `3`
- average stop overshoot: `18.30% -> 13.15%`
- max stop overshoot: `39.39% -> 28.22%`

Conclusion:

- the invalidation exit is worth keeping
- it improves risk handling without harming the retained Phase 3 PnL

## What Phase 4 Actually Taught Us

The stock sleeve is still not fixed by filtering on broad realized daily movement. The remaining issue is more specific:

- stock calls still fail on weak continuation names, especially `BAC`
- better exits help, but they do not create a stock edge by themselves
- the next improvement needs to target stock entry quality, not just general movement sufficiency

## Next Priority

The next feedback-driven phase should target stock-call setup classification:

1. separate high-beta momentum names from low-beta grind names
2. downgrade or reject low-vol stock calls after shallow breakouts
3. rerun the same combined 2024 benchmark

The active retained baseline is now the invalidation-only Phase 4 report above.
