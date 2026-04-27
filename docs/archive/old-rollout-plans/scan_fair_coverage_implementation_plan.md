# Scan Fair-Coverage Implementation Plan

## Scope

Implement the simplified scan architecture in paper trading first, with production-style safeguards.

This plan intentionally separates:

- what the live scan must do now
- what premarket prep will do

## Phase 1

Phase 1 is the first code rollout.

It should deliver:

- full snapshot coverage for all discovered names
- readiness-aware live scan behavior
- no hot-path instrument insertion
- no hot-path historical bar backfill
- no pre-gate top-volume cap
- complete funnel reporting through gate and AI queue

Important honesty rule:

- in Phase 1, every discovered name gets priced
- only `ready` names get a full mechanical scan chance
- `warming` names are surfaced explicitly so we can measure what premarket prep still needs to solve

It should not yet require:

- a new DB table
- a new daemon
- scheduler changes

Phase 1 is designed to be small enough to validate safely in paper trading.

## Phase 1 Runtime Behavior

### Live Scan

The market-hours scan should:

1. discover names from scanners
2. merge with DB watchlist carryover
3. price all discovered names using batched snapshots
4. classify each priced ticker as:
   - `ready`
   - `warming`
   - `unavailable`
5. only evaluate `ready` names
6. build signals for all qualified `ready` names
7. gate all built signals
8. cap only the AI/enrichment queue

Phase 1 must also report:

- per-source discovery counts
- AI queue cap
- scan duration

### Readiness Rules

For Phase 1:

- `ready`
  - instrument row exists
  - enough local daily bars exist
  - bar values pass integrity checks
- `warming`
  - instrument row missing
  - or daily bars are insufficient
- `unavailable`
  - local data exists but is invalid
  - or required local queries fail

This keeps the live scan honest without yet building the full premarket prep path.

## Phase 1 Code Changes

### `data/market_data.py`

- keep batched Alpaca snapshot pricing for all discovered names
- remove any remaining “first N only” behavior from the Alpaca path

### `engine/scan_cycle.py`

- remove hot-path helpers that auto-insert instruments
- remove hot-path helpers that fetch and persist daily bars
- add a lightweight readiness classification step using local DB state only
- evaluate all `priced + ready` names
- preserve AI/enrichment cap after gate
- add scan duration timing and degraded-mode reporting
- add a single-flight guard around the live scan entry point

### `monitoring/reporting.py`

- show the readiness-aware funnel:
  - priced
  - ready
  - warming
  - unavailable
  - minervini
  - built
  - gate
  - AI queue
  - AI approved

### `monitoring/service_health.py`

- persist the new funnel metrics in `scan_cycles.metadata`

### `monitoring/telegram_alerts.py`

- render the latest-cycle funnel using the new readiness fields

## Phase 1 Tests

Minimum tests required:

1. all discovered names are passed into Stage 1 snapshot batching
2. missing instrument rows become `warming`, not auto-inserted
3. insufficient local daily bars become `warming`, not backfilled
4. invalid local bars become `unavailable`
5. all `ready` names that qualify reach signal build and gate before AI cap
6. AI cap still applies only after gate
7. scan summary reporting shows the new readiness-aware funnel and AI queue cap
8. source-bucket counts are persisted and reported
9. a mocked cycle asserts `ready + warming + unavailable = priced`
10. scan duration is reported for a completed cycle
11. off-hours dry-run still never executes trades

## Phase 1 Acceptance

Phase 1 is acceptable when:

- live scan no longer backfills bars or inserts instruments
- all discovered names are priced in Stage 1 batches
- all priced and ready names can reach the gate
- funnel counts reconcile cleanly
- reporting makes the true bottleneck obvious
- off-hours E2E dry-run remains clean

## Phase 2

Phase 2 adds the premarket prep job.

It should:

- seed the universe from watchlist and recent scanner discoveries
- create missing instrument rows
- backfill daily bars
- refresh cached feature inputs
- mark readiness for the next session

Phase 2 should be implemented separately from Phase 1 so the live path stays simple while we validate the runtime behavior.

## Phase 2 Guardrails

- single-flight lock
- wall-clock budget
- per-run backfill cap
- per-day backfill cap
- retry cooldown

## Operational Success Criteria

After Phase 1:

- the scan summary should show a large priced universe
- `warming_count` should tell us how much opportunity is being lost to missing prep

After Phase 2:

- `warming_count` should fall materially
- `ready_count` should rise materially
- gate throughput should increase without increasing runtime instability

## Recommendation

Implement Phase 1 now.

Do not wait for the full premarket prep job before fixing the live scan path.

Phase 1 gives us:

- honest coverage
- honest readiness reporting
- simpler runtime behavior

Then Phase 2 can improve opportunity coverage further by making more names ready before the market opens.
