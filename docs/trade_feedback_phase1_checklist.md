# Trade Feedback Phase 1 Checklist

## Goal

Deliver a read-only `trade-feedback` service that can analyze existing trading
data without changing the live trading bot.

## Phase 1 Boundary

Allowed:
- new service package
- new read-only queries
- new reporting logic
- new standalone script
- unit tests

Not allowed:
- changes to live trade routing
- auto parameter tuning
- blocking hooks in `run_paper.py`
- non-additive schema changes

## Step-by-Step Checklist

### 1. Service Skeleton

- [ ] Create `services/trade_feedback/`
- [ ] Add `__init__.py`
- [ ] Add query module
- [ ] Add metrics module
- [ ] Add report module
- [ ] Add anomaly module placeholder

### 2. Standalone Entrypoint

- [ ] Add `scripts/run_trade_feedback.py`
- [ ] Support terminal output
- [ ] Keep DB usage read-only
- [ ] Exit cleanly on query failures

### 3. Minimum Query Set

- [ ] Fetch recent trades
- [ ] Fetch recent order attempts
- [ ] Fetch recent scan cycles
- [ ] Fetch latest daily state
- [ ] Fetch recent service errors

### 4. Minimum Metrics

- [ ] Open trades count
- [ ] Closed trades count
- [ ] Win/loss counts
- [ ] Net realized P&L
- [ ] Net unrealized P&L
- [ ] Order fill/cancel rates
- [ ] Cancellation reasons
- [ ] Latest scan funnel summary

### 5. Minimum Report

- [ ] Current positions summary
- [ ] Recent fills summary
- [ ] Recent cancellations summary
- [ ] Fill-rate summary
- [ ] Top problems / anomalies

### 6. Testing

- [ ] Unit test metrics rollups from fake rows
- [ ] Unit test report formatting
- [ ] Unit test anomaly detection
- [ ] Unit test service runner with monkeypatched queries

### 7. Manual Validation

- [ ] Run service locally against current DB
- [ ] Confirm no writes occur
- [ ] Confirm no trading process dependency
- [ ] Confirm output is understandable

## Acceptance Criteria

Phase 1 is complete when:
- service runs independently
- service reads current DB state
- service produces a useful terminal summary
- no live trading code path was modified

## Immediate Follow-On After Phase 1

Phase 2 should focus on additive telemetry improvements:
- structured block reasons
- structured exit reasons
- more complete order attempt payloads
- options-specific contract metadata snapshots

