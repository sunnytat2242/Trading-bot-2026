# Phase 3 Entry Filter Review

Phase 3 tightened the signal engine in
[scripts/run_local_options_daily_backtest.py](/Users/sirichaparala/Desktop/Trading-bot-2026/scripts/run_local_options_daily_backtest.py)
with:

- recent breakout/breakdown features in the underlying data
- ETF regime alignment plus fresh continuation confirmation
- stock confirmation and freshness gates
- a setup-quality candidate score that no longer rewards pure extension

## Verification

- `venv/bin/python -m pytest tests/unit/test_local_options_daily_backtest.py -q`
- Result: `6 passed`

## Canonical Comparison

- Phase 2 combined baseline:
  [local_options_daily_backtest_20260322_081838_569783.json](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/local_options_daily_backtest_20260322_081838_569783.json)
- Phase 3 combined rerun:
  [local_options_daily_backtest_20260322_083046_820327.json](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/local_options_daily_backtest_20260322_083046_820327.json)

Delta:

- trades: `78 -> 16`
- wins: `32 -> 7`
- win rate: `41.03% -> 43.75%`
- net pnl: `-$2,237.40 -> +$205.30`
- ROI on premium: `-6.18% -> +3.42%`

## What Improved

### ETF sleeve

- Phase 2 ETF net: `-$2,349.30`
- Phase 3 ETF net: `+$615.50`
- ETF trades: `29 -> 3`
- ETF wins/losses: `8/21 -> 3/0`

This is the clearest validation of the Phase 3 thesis. The bad ETF trades were low-quality bearish continuation entries inside mixed or still-bullish structure. The stricter bearish regime filter removed most of them.

### Exit quality

- average stop overshoot: `20.33% -> 18.30%`
- max stop overshoot: `60.51% -> 39.39%`

This improved even without a dedicated exit rewrite, because the new entries are materially cleaner.

## What Did Not Improve Enough

### Stock sleeve

- Phase 2 stock net: `+$111.90`
- Phase 3 stock net: `-$410.20`
- stock trades: `49 -> 13`
- stock wins/losses: `24/25 -> 4/9`

The stock sleeve is still not robust. The losses are concentrated in call trades:

- `BAC` `2024-01-30`: `-$187.60`
- `BAC` `2024-07-02`: `-$178.80`
- `AAPL` `2024-06-03`: `-$126.80`
- `AAPL` `2024-05-21`: `-$125.80`

Even after freshness and confirmation filters, long-call losses remain the dominant stock failure mode.

## Interpretation

Phase 3 succeeded on the portfolio objective:

- combined book is now positive
- combined win rate improved
- ETF lane is no longer the structural disaster it was in Phase 2

But the way it achieved that was by becoming highly selective. That is acceptable if the goal is capital preservation first, but it means the next improvement target is clearly the stock lane.

## Phase 4 Priority

The next feedback-driven fix should target stock-call failure, not ETFs:

1. add an option-aware movement sufficiency filter for stocks
2. add underlying invalidation exits for stock calls
3. then rerun the same combined 2024 baseline

Do not compare new work to the old pre-Phase-2 reports. The active research baseline is now the Phase 3 combined report above.
