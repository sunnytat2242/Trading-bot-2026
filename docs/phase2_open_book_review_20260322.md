# Phase 2 Open-Book Review

Phase 2 added open-book premium/risk accounting to the causal local options backtest in
[scripts/run_local_options_daily_backtest.py](/Users/sirichaparala/Desktop/Trading-bot-2026/scripts/run_local_options_daily_backtest.py).

## Verification

- Unit tests: `venv/bin/python -m pytest tests/unit/test_local_options_daily_backtest.py -q`
- Result: `4 passed`

## Backtests

### Canonical combined 2024 comparison

- Phase 1 combined report:
  [local_options_daily_backtest_20260322_071804_114681.json](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/local_options_daily_backtest_20260322_071804_114681.json)
- Phase 2 combined report:
  [local_options_daily_backtest_20260322_081838_569783.json](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/local_options_daily_backtest_20260322_081838_569783.json)

Key delta:

- Trades: `52 -> 78`
- Net PnL: `-$4,756.60 -> -$2,237.40`
- ROI on premium: `-9.60% -> -6.18%`
- ETF lane net: `-$6,865.40 -> -$2,349.30`
- Stock lane net: `+$2,108.80 -> +$111.90`

Interpretation:

- Phase 2 materially reduced portfolio loss by constraining concurrent exposure.
- The ETF sleeve is still the main source of loss, but it is now less catastrophic because exposure stacking is capped.
- The stock sleeve edge mostly disappears under the more realistic open-book model.

### Stock-only 2024 note

- Phase 1 stock-only report:
  [local_options_daily_backtest_20260322_080436_307315.json](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/local_options_daily_backtest_20260322_080436_307315.json)
- Phase 2 stock-only report:
  [local_options_daily_backtest_20260322_081838_570799.json](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/local_options_daily_backtest_20260322_081838_570799.json)

This is not an apples-to-apples comparison because Phase 2 normalizes lane capital when only one lane is present:

- effective stock lane capital: `35% -> 100%`
- lane trade cap: `1 -> 3`

That makes stock-only research useful for stress testing, but the combined run is the correct baseline for the live multi-lane system.

## What Phase 2 Taught Us

### 1. Portfolio realism mattered

The new combined report shows the book actually used:

- peak open positions: `3`
- peak open premium: `$1,860`
- peak open risk: `$394`
- caps:
  - ETF open premium cap: `$1,560`
  - stock open premium cap: `$840`
  - overall open premium cap: `$2,400`
  - ETF open risk cap: `$390`
  - stock open risk cap: `$105`
  - overall open risk cap: `$495`

This means the old harness was overstating what the book could hold simultaneously.

### 2. ETF losses remain structurally bad

Worst combined-loss trades after Phase 2 still cluster in ETF puts:

- `IWM` `2024-07-08`: `-$489.90`
- `SPY` `2024-05-31`: `-$429.60`
- `IWM` `2024-06-11`: `-$392.40`
- `IWM` `2024-01-17`: `-$381.90`

The portfolio cap helped, but it did not fix the ETF entry logic.

### 3. Stock losses are concentrated, not diversified

The stock lane is now close to flat and still shows concentrated failure:

- `BAC`: `-$1,430.30`
- `AAPL`: `+$515.20`
- `AMZN`: `+$1,027.00`

Worst stock losses are still mostly `BAC` calls, which matches the earlier finding that the stock call logic buys weak or stale continuation setups.

### 4. Stops are still poor quality

Phase 2 now measures stop overshoot explicitly:

- ETF stop overshoot average: `23.17%`
- ETF stop overshoot max: `60.51%`
- Stock stop overshoot average: `17.94%`
- Stock stop overshoot max: `52.38%`

This confirms that daily premium stops are still too blunt, even after fixing book realism.

### 5. Stock lane sizing is now showing a second issue

Combined-run diagnostics:

- `stock.size_zero = 49`
- `stock.blocked_open_risk_cap = 39`

That means a large number of stock setups cannot fit inside the current stock sleeve risk budget once the book is modeled realistically. This is research-relevant, but it is not a signal fix by itself.

## Phase 3 Should Do

Phase 2 says the next strategy changes should be:

1. ETF entries first:
   require bearish regime alignment before put continuation entries.
2. Stock entries second:
   require short-term confirmation and freshness, especially for calls.
3. Ranking rewrite:
   remove extension-heavy scoring and replace it with setup-quality scoring.
4. Exit rewrite:
   add underlying-aware invalidation because stop overshoot is still too large.

Do not use the old pre-Phase-2 performance numbers as the decision baseline anymore. The combined Phase 2 report is the current reference point.
