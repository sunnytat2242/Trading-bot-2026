# Phase 9 Stock Quality Redesign Review

## Scope

Phase 9 targeted the remaining weak stock-sleeve patterns after Phase 8:

- immature high-priced bullish breakouts that were still far from 52-week highs
- stale high-priced breakouts that no longer reclaimed the prior 20-day high
- moderately oversold stock puts triggered near the 52-week low

The implementation tightened `scripts/run_local_options_daily_backtest.py` so those setups are rejected before contract selection.

## Verification

- `venv/bin/python -m py_compile scripts/run_local_options_daily_backtest.py tests/unit/test_local_options_daily_backtest.py`
- `venv/bin/python -m pytest tests/unit/test_local_options_daily_backtest.py -q`
- Result: `20 passed`

## Cross-Year Results

### 2023

Prior Phase 8 reference:

- report: `logs/local_options_daily_backtest_20260322_091617_880281.json`
- trades: `13`
- wins / losses: `4 / 9`
- net pnl: `-$124.40`
- ROI on premium: `-1.85%`
- stock lane: `4` trades, `-$335.20`

Phase 9 rerun:

- report: `logs/local_options_daily_backtest_20260322_092315_659629.json`
- trades: `10`
- wins / losses: `4 / 6`
- net pnl: `+$144.50`
- ROI on premium: `+2.52%`
- stock lane: `1` trade, `-$66.30`

Removed 2023 stock losers:

- `AAPL put 2023-01-04`: `-$135.80`
- `AAPL call 2023-03-21`: `-$79.80`
- `AAPL call 2023-11-16`: `-$80.80`
- `AMZN call 2023-07-20`: `-$38.80`

One substitute stock trade remained:

- `AAPL call 2023-11-17`: `-$66.30`

Interpretation:

- Phase 9 removed the original 2023 stock failure cluster
- total 2023 performance flipped from negative to positive
- the stock sleeve is still not good in 2023, but it is materially less damaging

### 2024

Prior Phase 8 canonical baseline:

- report: `logs/local_options_daily_backtest_20260322_091434_487948.json`
- trades: `8`
- wins / losses: `7 / 1`
- net pnl: `+$1,344.90`
- ROI on premium: `+39.57%`
- stock lane: `5` trades, `+$729.40`

Phase 9 rerun:

- report: `logs/local_options_daily_backtest_20260322_092315_716452.json`
- trades: `7`
- wins / losses: `7 / 0`
- net pnl: `+$1,392.20`
- ROI on premium: `+45.55%`
- stock lane: `4` trades, `+$776.70`

Removed remaining 2024 stock loser:

- `AMZN call 2024-11-08`: `-$47.30`

Retained stock winners:

- `AAPL call 2024-05-16`: `+$62.20`
- `AAPL call 2024-07-03`: `+$171.20`
- `AMZN call 2024-12-05`: `+$241.20`
- `BAC call 2024-07-09`: `+$302.10`

Interpretation:

- Phase 9 improved the canonical 2024 baseline again
- the retained 2024 stock sleeve is now all winners

### 2025

Prior Phase 8 out-of-sample reference:

- report: `logs/local_options_daily_backtest_20260322_091434_498112.json`
- trades: `4`
- wins / losses: `2 / 2`
- net pnl: `+$46.70`
- ROI on premium: `+1.63%`
- stock lane: no trades

Phase 9 rerun:

- report: `logs/local_options_daily_backtest_20260322_092350_078599.json`
- result: unchanged

Interpretation:

- Phase 9 preserved the safer Phase 8 out-of-sample profile
- no new 2025 stock risk was introduced

## Retention Decision

Retain Phase 9.

Why:

- 2023 improved from `-$124.40` to `+$144.50`
- 2024 improved from `+$1,344.90` to `+$1,392.20`
- 2025 stayed positive and stable

What remains unresolved:

- the 2023 stock sleeve still produced one replacement `AAPL` loser
- the stock sleeve is becoming safer mainly by becoming more selective
- this is a valid quality redesign, but it is still not a broad proof of durable stock edge

New active references:

- canonical 2024 baseline: `logs/local_options_daily_backtest_20260322_092315_716452.json`
- out-of-sample 2025 reference: `logs/local_options_daily_backtest_20260322_092350_078599.json`
- 2023 validation reference: `logs/local_options_daily_backtest_20260322_092315_659629.json`

Next research target:

- inspect the remaining `AAPL 2023-11-17` substitute trade
- decide whether the stock sleeve should keep tightening around `AAPL` specifically or whether the next gain requires changing option selection and exit structure rather than entry filters
