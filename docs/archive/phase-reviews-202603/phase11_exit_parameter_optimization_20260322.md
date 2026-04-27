# Phase 11 — Exit Parameter Optimization

Date: 2026-03-22

## Scope

Phase 11 investigated three Phase 10 research targets and conducted a systematic exit
parameter sweep to find a better take-profit / hold-days combination.

**Phase 10 research targets investigated:**

1. GOOGL universe addition (2023+)
2. Cross-ETF breadth gate (`etf_min_bearish_etf_count`)
3. Symbol cooldown increase (2 → 5/7/10 days)

**New investigation:**

4. Take-profit target sweep (30%, 35%, 40%, 45%)
5. Hold-days sweep (7, 10)
6. Stop-loss width test (25%)
7. ETF calls direction test

## Changes

### Infrastructure: cross-ETF breadth gate parameter

Added `etf_min_bearish_etf_count` to `BacktestConfig` and a corresponding
`--etf-min-bearish-etf-count` CLI flag (default `1`). This gates ETF put entries
on the count of ETFs simultaneously showing bearish signals.

Implementation: `_run_portfolio` now computes `etf_bearish_count` from
`raw_directions` before the candidate loop, then blocks ETF puts when
`etf_bearish_count < config.etf_min_bearish_etf_count`.

At `min=1` (default) the gate is a no-op (any ETF signaling put satisfies count ≥ 1).
At `min=2` it requires confirmation from at least two of {SPY, QQQ, IWM}.

### Research parameters: TP=35%, hold=7

Previous standard: `--take-profit-pct 0.25 --hold-days 5`
Phase 11 standard:  `--take-profit-pct 0.35 --hold-days 7`

Argparse defaults updated to match.

## Rejected Hypotheses

### GOOGL universe addition

4-year net with GOOGL: −$403 vs Phase 10 baseline.

GOOGL changed market breadth calculations, indirectly removing winning 2024 stock
calls (AAPL Jul 3 +$171, BAC Jul 9 +$302). GOOGL itself generated one losing call
(Jul 2024 −$101, underlying_invalidation). The breadth effect was net negative in 2024
(−$587) which overwhelmed the 2023 improvement (+$183).

Decision: do not add GOOGL to the standard universe.

### Cross-ETF breadth gate (min=2)

4-year net with gate=2: +$956 vs Phase 10 +$1,417. Rejected.

While 2022 improved slightly (+$597 vs +$297), both 2023 and 2024 lost ground
(2023: −$103 vs +$136; 2024: +$364 vs +$937). The gate blocked real winners in
bull-year corrections (QQQ Apr 2024 +$194, IWM Jun 2024 +$208) that fired when
only one ETF was at fresh breakdown while the others lagged by a day or two.

Decision: keep default `etf_min_bearish_etf_count=1`.

### Symbol cooldown increase (5/7/10 days)

All cooldown values tested (5, 7, 10) were worse than the Phase 10 baseline (2):
- cooldown=5: 4-year total +$1,069
- cooldown=7: identical to cooldown=5
- cooldown=10: slightly better in 2022 (+$482) but worse in 2023 (+$20)

A longer cooldown after a stop loss blocks winners that follow shortly after the loss.
Phase 10's 2-day cooldown is the validated minimum gap needed to avoid entering the
exact same contract during the same breakdown.

Decision: keep `stop_loss_symbol_cooldown_days=2`.

### ETF calls direction

4-year total with ETF calls allowed: −$4,148. Catastrophic.

The bullish ETF signal fires constantly in bull years (2023: 34 ETF trades vs 11
for puts-only; 2024: 38 ETF trades). Win rate under 35%, too many losing entries
during bull-market consolidations. The ETF call signal is too noisy for production.

Decision: ETF allowed directions remain `put` only.

### Wider stop loss (SL=25%)

4-year total with SL=25%: −$661 (2022 −$224, 2023 −$437). Disastrous.

A wider stop allows losing trades to compound their losses over 7 days before exiting.
The strategy's edge comes from cutting losses at 20% and capturing trends with time.
Widening the stop eliminates that asymmetry.

Decision: keep `stop_loss_pct=0.20`.

## Accepted Changes

### Take-profit raised from 25% to 35%

With TP=35% and hold=5 (TP only change):
- 4-year total: +$1,996 vs +$1,257 at TP=25% (same code) — +$739 improvement

### Hold days extended from 5 to 7

With TP=35% and hold=7 (combined change):
- 4-year total: +$2,105 vs +$1,996 at hold=5 — additional +$109

The hold=7 improvement comes entirely from 2023 (+$416 vs +$307). Longer holds
give trend-following trades more time to reach the 35% target. Hold=10 produced
identical results to hold=7 (no additional benefit beyond the 7th day).

## Mechanism

The TP overshoot data from Phase 10 revealed the insight:
`avg_take_profit_overshoot_pct = 10%` — options routinely exceeded the 25% TP
target by an additional 10% before being exited at daily close. This meant the
exit price at TP=25% was approximately 27.5% above entry. Raising TP to 35%
captures this residual move without materially changing the stop-loss dynamics.

Specific examples:
- IWM Jan 2022: Phase 10 +$229 → Phase 11 +$632 (+$403 captured by holding longer)
- IWM Jun 2024: Phase 10 +$208 → Phase 11 +$718 (+$510 from holding 7 days)
- SPY Sep 2022: Phase 10 +$158 → Phase 11 +$463 (+$305)
- AAPL Nov 2023: Phase 10 +$59 → Phase 11 +$88, and the follow-on AAPL Nov 17 -$134
  loss was eliminated because hold=7 extended the Nov 15 position into the Nov 17 period.

## Cross-Year Results

Standard research parameters:
- `--take-profit-pct 0.35 --stop-loss-pct 0.20 --hold-days 7`
- `--min-abs-delta 0.25 --max-abs-delta 0.5 --target-abs-delta 0.35 --min-dte 20 --max-dte 45`
- `--min-iv-percentile-for-calls 0.3 --max-iv-percentile-for-calls 0.8 --max-iv-percentile-for-puts 0.7`
- `--account-value 30000 --max-risk-pct 0.01 --etf-capital-pct 0.65 --stock-capital-pct 0.35`
- `--min-market-bias-count 2 --min-market-bias-ratio 0.4`
- `--symbols spy,qqq,iwm,tsla,nvda,aapl,amzn,bac,msft`
- `--stock-allowed-directions call`

### 2022 (bear market)

Report: `logs/local_options_daily_backtest_20260322_170042_892587.json`

- trades: 20 | wins: 7 | losses: 13 | net: +$450.60 | ROI: +3.19%
- ETF: 20 trades, 7W/13L, +$450.60 | Stock: 0 trades

Notable wins: IWM Jan19 +$632, SPY Apr25 +$642, IWM Apr25 +$535, IWM Jun15 +$684,
  QQQ Sep19 +$293, SPY Sep19 +$463, SPY Sep22 +$284

Notable losses: 13 stop losses during bear-market counter-trend bounces (April, May,
  June, August, September, December)

Phase 10 comparison: was 19T 8W/11L +$297 → Phase 11 20T 7W/13L +$451 (+$154).
Win rate dropped (42% → 35%) but average win size increased substantially. The
larger winners more than offset the 2 additional stop losses.

### 2023 (bull market recovery)

Report: `logs/local_options_daily_backtest_20260322_170114_802228.json`

- trades: 10 | wins: 5 | losses: 5 | net: +$416.40 | ROI: +6.98%
- ETF: 9 trades, 4W/5L, +$328.20 | Stock: 1 trade, 1W/0L, +$88.20

Phase 10 comparison: was 11T 5W/6L +$136 → Phase 11 10T 5W/5L +$416 (+$281).
The AAPL Nov 17 -$134 stop loss from Phase 10 disappeared because hold=7 on the AAPL
Nov 15 trade extended it past the Nov 17 signal window. AAPL Nov 15 itself improved
from +$59 to +$88.

Win rate improved from 45% to 50%.

### 2024 (canonical baseline)

Report: `logs/local_options_daily_backtest_20260322_170140_220167.json`

- trades: 4 | wins: 3 | losses: 1 | net: +$1,191.10 | ROI: +61.02%
- ETF: 2 trades, 2W/0L, +$1,000.80 | Stock: 2 trades, 1W/1L, +$190.30

Trades:
- QQQ put 2024-04-26: +$283.20 TP (was +$194 at TP=25%)
- AAPL call 2024-05-16: −$111.80 underlying_invalidation (was +$62 at TP=25%)
- IWM put 2024-06-12: +$717.60 TP (was +$208 at TP=25%)
- BAC call 2024-07-09: +$302.10 TP (unchanged)

Phase 10 comparison: was 5T 5W/0L +$937 → Phase 11 4T 3W/1L +$1,191 (+$254).
AAPL May 2024 converted from a quick TP winner to an underlying_invalidation loss
(AAPL reversed within 7 days). But IWM June 2024 captured a much larger move
(+$718 vs +$208). The perfect 5/5 win rate is gone but the net is higher.

### 2025 (out-of-sample)

Report: `logs/local_options_daily_backtest_20260322_170206_372930.json`

- trades: 4 | wins: 2 | losses: 2 | net: +$46.70 | ROI: +1.63%

Phase 10 comparison: unchanged.

## Retention Decision

Retain Phase 11.

Why:
- TP overshoot data from Phase 10 validated that raising TP to 35% captures the
  residual move that was being left on the table at 25% exit.
- 4-year cumulative: +$2,105 on $30k = 7.0% total (vs Phase 10's 4.7%).
- Per-year: 2022 +$451 (+1.5%), 2023 +$416 (+1.4%), 2024 +$1,191 (+4.0%),
  2025 +$47 (+0.2%).
- 2023 now has equal wins and losses (5/5) — cleaner year-over-year consistency.
- 2024 net improved despite losing perfect win rate.

What changed for the worse:
- 2022 win rate: 42% → 35% (more stop losses from holding through bear bounces)
- 2024 win rate: 100% → 75% (AAPL May reversed within 7 days)

## New Active References

- 2022 bear market: `logs/local_options_daily_backtest_20260322_170042_892587.json`
- 2023 validation: `logs/local_options_daily_backtest_20260322_170114_802228.json`
- canonical 2024 baseline: `logs/local_options_daily_backtest_20260322_170140_220167.json`
- 2025 out-of-sample: `logs/local_options_daily_backtest_20260322_170206_372930.json`

## Remaining Issues

1. **2022 over-trades ETF puts**: Now 20 trades with 13 stop losses. The bear market
   over-firing problem worsened slightly (was 19T/11L). The cross-ETF gate (min=2)
   reduces this but at the cost of blocking good 2024 entries. No clean solution found.

2. **2025 IWM November loss (−$364.60)**: Unchanged. Still the largest single loss in
   the OOS year. No entry filter removes it without harming other valid entries.

3. **2024 AAPL May reversal (−$111.80)**: New with Phase 11. Hold=7 exposed AAPL to
   a within-week reversal. Trade was a call that TP'd quickly at TP=25% in Phase 10
   (+$62) but reversed and hit underlying_invalidation within 7 days. Net cost of
   Phase 11 on this specific trade: −$174.

4. **Low stock-lane trade count**: Stock lane generates 0–3 trades per year. The market
   bias gate is very restrictive — it requires 2+ stocks with bullish signals, 60%+
   watchlist above SMA50, and median 63-day return >5%. Relaxing these would add
   more stock trades but at risk of lower quality.

## Next Research Target

- Investigate whether a **per-direction hold-days** parameter would help: ETF puts
  could use hold=7 (strong trends), while stock calls use hold=5 (shorter momentum
  windows). The AAPL May 2024 underlying_invalidation suggests stock calls may do
  better with a 5-day hold.
- Revisit the 2022 stop loss cluster with a **minimum inter-entry gap** for ETF puts:
  require at least 3 trading days between any two ETF put entries on the same symbol,
  independent of whether the prior trade was a win or loss.
