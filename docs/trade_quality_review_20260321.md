# Trade Quality Review

Reference runs:
- [1% baseline](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/walkforward_realistic_stress_20260321_203122_172808.json)
- [3% comparison](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/walkforward_realistic_stress_20260321_210201_433301.json)
- [10% comparison](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/walkforward_realistic_stress_20260321_211218_720677.json)

## Summary

The clean walk-forward now tests the strategy correctly. The main finding is not that affordability alone is the problem. When risk was increased from `1%` to `3%` and `10%`, many trades that were previously blocked by sizing were allowed in, and performance got worse.

This means the system's main issue is `trade quality`, not just contract affordability.

### Run Comparison

| Run | Trades | Wins | Losses | Net PnL | ROI on Premium | Sizing Rejects | No Confirmation |
|---|---:|---:|---:|---:|---:|---:|---:|
| 1% | 7 | 2 | 5 | +17.52 | +0.65% | 10 | 8 |
| 3% | 16 | 6 | 10 | -282.66 | -1.60% | 1 | 8 |
| 10% | 17 | 6 | 11 | -1369.24 | -2.01% | 0 | 8 |

Important observation:
- `no intraday confirmation` stayed fixed at `8` in all runs
- the deterioration came from newly admitted sized trades, not from looser entry confirmation

## Exact Trade List

### 1% Run

| Day | Symbol | Side | Setup | Contracts | Exit | PnL $ | PnL % |
|---|---|---|---:|---:|---|---:|---:|
| 2026-03-11 | BAC | P | 1.00 | 2 | trend_reversal | -17.68 | -7.05 |
| 2026-03-12 | BAC | P | 1.00 | 2 | session_close | -7.08 | -2.14 |
| 2026-03-17 | BAC | P | 0.75 | 4 | session_close | -18.40 | -3.92 |
| 2026-03-18 | BAC | P | 1.00 | 3 | session_close | +71.34 | +20.10 |
| 2026-03-18 | AAPL | P | 0.75 | 1 | take_profit | +104.56 | +27.34 |
| 2026-03-19 | AMZN | P | 0.75 | 1 | stop_loss | -79.90 | -19.34 |
| 2026-03-19 | AAPL | P | 1.00 | 1 | session_close | -35.32 | -7.05 |

### 3% Run

Newly admitted trades vs 1% were mostly additional TSLA, AAPL, and AMZN puts. Those extra trades made results worse.

Biggest losses:
- 2026-03-09 `TSLA P`: `-270.70`, `stop_loss`
- 2026-03-19 `AMZN P`: `-239.70`, `stop_loss`
- 2026-03-19 `TSLA P`: `-184.06`, `stop_loss`
- 2026-03-20 `AAPL P`: `-181.32`, `stop_loss`

Best wins:
- 2026-03-18 `AAPL P`: `+313.68`, `take_profit`
- 2026-03-18 `BAC P`: `+214.02`, `session_close`
- 2026-03-18 `TSLA P`: `+157.48`, `session_close`

### 10% Run

The same weak patterns were simply scaled up.

Biggest losses:
- 2026-03-19 `AMZN P`: `-958.80`, `stop_loss`
- 2026-03-19 `TSLA P`: `-920.30`, `stop_loss`
- 2026-03-09 `TSLA P`: `-812.10`, `stop_loss`
- 2026-03-20 `AAPL P`: `-634.62`, `stop_loss`

Best wins:
- 2026-03-18 `AAPL P`: `+1045.60`, `take_profit`
- 2026-03-18 `BAC P`: `+760.96`, `session_close`
- 2026-03-18 `TSLA P`: `+551.18`, `session_close`

## Patterns

### What Stayed Constant
- The strategy only traded `puts` in these runs.
- `no intraday confirmation` stayed fixed at `8`.
- So the additional losing trades were created by reduced affordability pressure, not by more permissive confirmation logic.

### What Got Worse
- `TSLA` became a major source of loss once sizing allowed it through.
- `AMZN` bearish puts were weak and often failed via `stop_loss`.
- `AAPL` had one strong winner, but later bearish put entries lost when more size was allowed.

### What Held Up Best
- `BAC` was mixed but not catastrophic.
- `AAPL` had the cleanest single winner.
- `2026-03-18` was the strongest day across multiple symbols.

## Preliminary Root Cause Hypotheses

1. `Setup logic is too permissive for bearish puts on single stocks.`
   The same bearish setup score repeatedly approves trades that do not survive intraday execution well once sizing allows them through.

2. `The strategy is over-reliant on daily bearish setup and under-sensitive to intraday deterioration.`
   Many losses exit by `stop_loss` or weak `session_close`, not fast `trend_reversal`.

3. `Symbol quality is uneven.`
   `TSLA` and `AMZN` bearish put trades become net harmful when no longer blocked by affordability.

4. `Trend reversal exit is not the main issue.`
   It only triggered once in the clean runs and that trade still lost.

## Next Questions

- Should bearish single-stock puts be disabled or heavily constrained?
- Should daily bearish setup require stronger momentum than `0.75` to trade?
- Should the strategy treat high-volatility names like `TSLA` separately from slower names like `BAC`?
- Should exits be tightened for bearish stock puts that do not work quickly?
