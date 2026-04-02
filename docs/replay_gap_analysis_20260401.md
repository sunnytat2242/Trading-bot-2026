# Replay Gap Analysis

This note explains why several replay names were not traded, what the low-return pattern means, and which settings change is justified by the current replay sample.

## Scope

- Source: `logs/near_miss_rejections.csv`
- Window observed in the current replay report: `2026-03-27` through `2026-04-01`
- Focus: names rejected by the freshness gate that later moved in the trade direction

## What Caused The Low Returns

The replay is not missing a large number of clean, high-payoff setups. Most rejected events that later moved were small directionally-correct drifts, not strong payoff candidates.

Event-level summary with 30m forward coverage:

- `late_after_breakout`: `27` events, `40.7%` directional win rate, `11.1%` payoff-proxy hit rate, average direction-correct 30m return about `-0.13%`
- `late_after_breakdown`: `25` events, `20.0%` directional win rate, `4.0%` payoff-proxy hit rate, average direction-correct 30m return about `-0.31%`
- `first_bar_breakdown_lacks_confirmation`: `9` events, `55.6%` directional win rate, `11.1%` payoff-proxy hit rate, but heavily skewed by one loser (`GV`)

The current low-return issue is mostly a quality problem, not just a missed-trade problem. Widening ordinary continuation rules increases trade count fast, but win rate falls quickly.

## The Missed Winners

Only a handful of missed names cleared the 30m payoff proxy:

- `INTC CALL` `2026-04-01 10:01 ET`: rejected as `late_after_breakout`; later moved `+1.88%`
- `SOXS PUT` `2026-04-01 10:01 ET`: rejected as `late_after_breakdown`; later moved `+1.50%` in thesis direction
- `TSLA CALL` `2026-04-01 15:32 ET`: rejected as `late_after_breakout`; later moved `+1.08%`
- `MU CALL` `2026-04-01 11:36 ET`: rejected as `late_after_breakout`; later moved `+0.98%`
- `SOXS PUT` `2026-04-01 12:03 ET`: rejected as `first_bar_breakdown_lacks_confirmation`; later moved `+0.94%` in thesis direction

Why they were rejected:

- `INTC`, `TSLA`, `MU`: these were deep retrace CALL setups. They failed the stale CALL continuation checks because live price was well back below the breakout level and intraday follow-through was weak. These are not “slightly too strict” misses; they are materially different setups.
- `SOXS` `late_after_breakdown`: this is better modeled as a high-momentum retrace-memory setup than an ordinary stale PUT continuation.
- `SOXS` `first_bar_breakdown_lacks_confirmation`: the setup had extreme RVOL and a valid same-bar break, but it sat in the narrow high-momentum same-bar bucket.

## Threshold Sweep Result

Paper-only proxy sweep on the replay sample:

- Current HM proxy shape: extreme RVOL `>= 25x`, retrace tolerance `3%`, adverse intraday tolerance `0.3%`, same-bar break `0.75%`
- Proxy result: `5` picks, `80%` directional win rate, `40%` payoff-proxy hit rate

If recent-retrace tolerance is widened to catch the `INTC` / `TSLA` / `MU` style CALLs:

- Retrace tolerance `5%`: `14` picks, win rate drops to `57.1%`, payoff-proxy hit rate to `21.4%`
- Retrace tolerance `10%`: `25` picks, win rate drops to `48.0%`, payoff-proxy hit rate to `16.0%`
- Retrace tolerance `25%`: `29` picks, win rate only `44.8%`

Conclusion: widening the ordinary continuation or HM retrace-memory path enough to catch those deep CALL retraces hurts quality too much.

The only narrow improvement that held up in the current replay slice was lowering the same-bar HM break floor slightly:

- Same-bar HM break `0.75%`: `5` proxy picks, `80%` win rate, `40%` payoff-proxy hit rate
- Same-bar HM break `0.35%`: `6` proxy picks, `83.3%` win rate, `33.3%` payoff-proxy hit rate

That added `COIN` while still excluding weaker low-break names such as `MARA`.

## Recommended Setting

Keep these unchanged:

- `high_momentum_continuation_recent_retrace_tolerance`
- `call_continuation_break_distance_min`
- `call_continuation_intraday_follow_through_min`
- `high_momentum_continuation_extreme_volume_ratio_min`

Change only this in the active paper profile:

- `freshness_gate.high_momentum_continuation_same_bar_break_distance_min: 0.0035`

Why:

- It is the narrowest change that adds a clean missed same-bar breakdown candidate (`COIN`)
- It does not require opening the weak late-retrace CALL bucket
- It preserves the current replay quality much better than widening retrace tolerance

## Practical Reading

If we want more trades, the data says not to loosen ordinary stale-continuation rules broadly. The better path is:

1. Keep the broader continuation filters strict.
2. Let high-RVOL same-bar breakdowns through with a slightly lower HM same-bar break floor.
3. Treat deep-retrace CALL winners as a separate research lane later, not as a simple threshold tweak to the current breakout logic.
