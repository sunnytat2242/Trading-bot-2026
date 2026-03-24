# Options Strategy Experiment Log

## Purpose

Track realistic options-strategy experiments, not just the current winner.

The goal is to understand:
- which parameters actually matter
- where the edge comes from
- whether the edge survives broader testing
- whether the strategy scales with more trades per day

## Current Realistic Test Assumptions

- Universe: primarily `SPY`, `QQQ`, `IWM`
- Account size: `$30,000`
- Slippage: `2%` entry, `2%` exit
- Options-only
- Same-day management through the new monitor/exit flow
- Direction based on market regime
- Entry based on underlying intraday confirmation

## Tested Dimensions So Far

### Risk

- `1%`
- `2%`
- `5%`
- `10%`

Current finding:
- `5%` is the strongest tested region so far.
- `1%` and `2%` undertrade.
- `10%` is not clearly better than `5%`.

### Premium Cap

- `$500`
- `$1000`
- `$1500`
- `$1800`
- `$2000`
- `$2400`

Current finding:
- `$1800` to `$2000` is the strongest tested region so far.
- Very low caps reject too many otherwise valid trades.
- Looser caps have not added enough quality trades to justify themselves yet.

### Warmup / Confirmation

- `1`
- `2`
- `3`
- `4`
- `5`
- `6`

Current finding:
- shorter warmups beat the older 30-minute style entry.
- `2` bars is a strong default.
- `1` to `4` bars are currently similar in the best cases.

### Breakout Buffer

- `0.0`
- `0.001`
- `0.002`

Current finding:
- `0.0` and `0.001` are effectively tied in the current winning region.
- no evidence yet that larger confirmation buffers help.

### Entry Volume Floor

- `1`
- `5`

Current finding:
- `5` is better than `1`.
- lower volume allows more trades but quality deteriorates.

### Trades Per Day

Already tested:
- `1`
- `2`

Current finding before the expanded sweep:
- `2` was better than `1`
- but this is not enough to conclude an optimal cap

Next expansion:
- `3`
- `5`
- `10`

## Best Confirmed Config Before Expanded Trade-Count Sweep

- Universe: `SPY,QQQ,IWM`
- Bias: bearish puts
- Account: `$30k`
- Risk: `5%`
- Premium cap: `$1800`
- Warmup: `2`
- Breakout buffer: `0.001`
- Min entry volume: `5`
- Max trades/day: `2`

Best confirmed reports:
- `logs/walkforward_realistic_stress_20260321_091504.json`
- `logs/walkforward_realistic_stress_20260321_091508.json`

Both produced:
- `2` trades
- `2` wins
- `0` losses
- `+$930.64`
- `28.57%` ROI on deployed premium

## Important Caveat

This edge is still narrow.

It is currently strongest in:
- bearish ETF puts
- mostly `SPY` contribution

It is not yet proven that:
- the edge generalizes across active single-name stocks
- the edge improves with higher trade count
- the edge remains strong over much longer horizons

## Active-Stock Testing

Raw “most active” universes from scanners are noisy and often contain:
- junk symbols
- leveraged products
- poor option-history coverage

Current process:
1. build active-stock universe
2. filter to plausible optionable names
3. probe IBKR historical option-bar availability
4. test only the names that actually clear

## Next Questions

1. Does the strategy still work at `3`, `5`, or `10` trades/day?
2. Is the edge mostly `SPY`, or does `QQQ/IWM` contribute materially?
3. Which active stocks have enough clean option history to join the test universe?
4. Can local long-history parquet data be used for longer daily-level backtests, especially for `SPY`, `NVDA`, and `TSLA`?
