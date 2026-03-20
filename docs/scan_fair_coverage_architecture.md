# Scan Fair-Coverage Architecture

## Goal

Increase trading opportunities by giving every relevant discovered stock a real scan chance during market hours, while keeping the live trading loop fast enough for production use.

This design is for paper trading rollout first, but it is written as if it must eventually support real money.

## Fresh-Lens Conclusion

The previous direction was still too complicated.

The simpler and more production-worthy model is:

- use proven stock discovery sources
- prepare history and features before the open
- price all discovered names during market hours
- run mechanical filters on all priced and ready names
- keep only the expensive downstream steps selective

So the principle is:

- scan coverage should be broad
- expensive depth should be bounded

## Proven Scanner Pattern We Are Adopting

This design follows the common universe-selection pattern used by mature trading systems:

1. broad discovery
2. cheap live market data
3. cached readiness and precomputed features
4. deeper selection only for the smaller winning set

For this repo, the discovery sources should be:

- Alpaca movers
- Alpaca most-actives
- DB watchlist carryover

Optional future source:

- Polygon broad stock snapshot for even wider discovery

For options trading, the important point is:

- discovery should happen at the stock level
- options-chain work should happen only after a stock passes the mechanical stock filter

## Current Problems

The current live scan couples too many jobs:

- discovery
- pricing
- instrument enrollment
- historical backfill
- feature dependency
- signal building
- enrichment and AI throttling

That creates three real problems:

1. Broad discovery does not translate into broad evaluation.
2. The hot path becomes vulnerable to bar-backfill cost.
3. Operators cannot tell which names were truly evaluated versus merely discovered.

## New Design Principles

1. Market-hours scan should be cheap.
   It should do pricing, joins, filtering, and gating, not bulk preparation.

2. Readiness should be prepared before the open.
   If a ticker lacks instrument rows or enough daily bars, that should already be known.

3. All priced and ready names should get a mechanical chance.
   No top-8 or top-5 bottleneck before the mechanical gate.

4. Only expensive late-stage work should be capped.
   This means enrichment, AI, and options-chain deep selection.

5. Reporting should reflect the real funnel.
   Operators should be able to see discovery, pricing, readiness, gate, AI, and execution separately.

## Target Runtime Architecture

### Premarket Prep Path

Premarket should do the heavy lifting.

It should:

- ensure instrument rows exist for the intended scan universe
- ensure daily bars are available locally
- compute and cache technical features needed by the template and gate
- mark each ticker with a readiness state

Readiness states:

- `ready`
  instrument exists and enough local data exists
- `warming`
  instrument exists or was discovered, but prep is incomplete
- `unavailable`
  data fetch failed or integrity checks failed

Premarket prep should be the only place where broad enrollment and backfill happen.

### Live Scan Path

The live market-hours scan should be:

1. discover stocks from proven scanner sources
2. merge with watchlist carryover
3. snapshot-price all discovered names
4. join each priced ticker to local readiness and cached features
5. mechanically evaluate all `priced + ready` names
6. run the mechanical gate on all built signals
7. rank gate-passed names for enrichment and AI
8. only then do expensive options selection and execution

Important honesty rule:

- before the premarket prep path is live, fairness only applies to `priced + ready` names
- `warming` names are visible opportunity debt, not fully evaluated opportunities

In short:

- `discover -> price -> join -> filter -> gate -> deepen`

not:

- `discover -> insert -> backfill -> compute -> rank -> deepen`

## Why This Is Simpler

The system no longer needs the live loop to decide:

- how many tickers are safe to backfill
- which missing instruments should be inserted now
- which names deserve history right away

The live loop only asks:

- did we discover it
- do we have a valid price
- is it ready
- did it pass the template and gate

That is far easier to reason about and far safer operationally.

## What Remains Selective

This design does not make every stage uncapped.

It makes scan coverage broad, but still keeps expensive depth selective:

- enrichment
- AI review
- options-chain deep selection
- execution

That is the right place for cost and latency control.

## Target Funnel

The operator-facing funnel should become:

1. `scanner_count`
2. `merged_count`
3. `source_bucket_counts`
4. `priced_count`
5. `ready_count`
6. `warming_count`
7. `unavailable_count`
8. `minervini_passed`
9. `signals_built_count`
10. `gate_passed_count`
11. `ai_queue_count`
12. `ai_queue_cap`
13. `enriched_count`
14. `ai_approved_count`
15. `macro_passed_count`
16. `trades_allocated`
17. `trades_executed`
18. `scan_duration_ms`
19. per-stage timing metrics or timeout counts

Core invariant:

- `ready_count + warming_count + unavailable_count = priced_count`

This makes it obvious whether opportunities were lost because:

- they were never discovered
- they were priced but not ready
- they were ready but failed the template
- they passed the gate but lost the AI/selection budget

## Premarket Job Design

Premarket prep should be a separate job or service, not hidden inside the live scan.

It should:

- take a universe seed from:
  - DB watchlist
  - recent scanner discoveries
  - manually preferred names
- create missing instrument rows
- backfill missing daily bars
- compute or refresh cached features
- mark readiness

Important limits:

- single-flight lock
- per-run wall-clock budget
- per-run and per-day backfill cap
- retry cooldown for repeated failures

## Live-Path Guardrails

The market-hours scan should have these rules:

- single-flight lock
- wall-clock budget with degraded-mode abort
- default behavior prices all discovered names, but a hard emergency ceiling must exist for runaway discovery events
- no broad historical backfill
- no incidental `instruments` growth as part of normal scanning
- no deep options-chain work before the gate
- no hidden pre-gate top-volume cap
- clear degraded-mode reporting if readiness is incomplete
- stale or missing prep must fail to `warming` or `unavailable`, not silently pass as `ready`

## Recommended Rollout

### Phase 1: Honest Observability

Add readiness-aware funnel metrics first.

### Phase 2: Full Snapshot Coverage

Price all discovered names in batched Stage 1 snapshots.

### Phase 3: Remove Hot-Path Enrollment

Eliminate instrument creation and daily-bar backfill from `run_full_scan_cycle`.

### Phase 4: Gate All Ready Names

Let every priced and ready candidate reach signal build and the mechanical gate.

### Phase 5: Add Premarket Prep Job

Create the separate preparation path for instrument enrollment, bars, features, and readiness.

### Phase 6: Tune Late-Stage Ranking

Only after the fairer funnel is live should we tune:

- AI queue ranking
- options-chain ranking
- source preference weighting

## Recommendation

The best real design is not:

- cap scan coverage harder

It is:

- make scan coverage broad
- make premarket prep strong
- make market-hours logic cheap
- keep only expensive late-stage work selective

That is the simplest straight-line design that improves opportunities without making the live trading loop fragile.
