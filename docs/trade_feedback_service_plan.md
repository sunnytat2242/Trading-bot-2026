# Trade Feedback Service Plan

## Purpose

Build a separate `trade-feedback` service that analyzes live and paper trading outcomes
without disturbing the current trading bot.

This service is responsible for:
- turning raw trade/order/scan data into reviewable metrics
- identifying execution issues vs strategy issues
- generating weekly review artifacts
- proposing strategy adjustments for human approval

This service is not responsible for:
- placing trades
- changing live bot settings automatically
- blocking or modifying the live trading loop

## Non-Negotiable Constraint

The current trading bot must remain operationally independent.

The feedback service must:
- run as a separate process
- tolerate outages without affecting trading
- default to read-only behavior
- use additive schema changes only
- never sit in the hot execution path

## Why A Separate Service

The current bot already writes useful operational data into the database:
- `trades`
- `trade_legs`
- `order_attempts`
- `scan_cycles`
- `daily_state`
- `position_reconciliations`
- service heartbeats and events

That means feedback analysis can be built without embedding analytics logic into
`run_paper.py`.

Benefits:
- protects live trading flow
- isolates analytics failures
- supports backfills and re-computation
- makes weekly review repeatable
- creates a foundation for future stock/options engine separation

## Service Scope

Phase 1 scope:
- read recent and historical trading data
- classify outcomes into consistent buckets
- calculate execution and strategy metrics
- generate daily and weekly summaries
- store attribution snapshots

Out of scope initially:
- auto parameter tuning
- auto disabling strategies
- direct integration into live order routing
- automatic promotion of recommendations into config

## Outcome Buckets

Every qualified candidate or order attempt should be explainable as one of:
- `filled_winner`
- `filled_loser`
- `filled_open`
- `blocked_pre_execution`
- `submitted_not_filled`
- `submitted_rejected`
- `execution_error`

This separation is critical because:
- strategy quality is not the same as execution quality
- cancellation rate is not the same as bad alpha
- blocked trades need their own attribution

## Rollout Phases

### Phase 0: Inventory And Baseline

Goals:
- confirm all required source tables exist
- document current data gaps
- define canonical metrics

Deliverables:
- source inventory
- query library
- review checklist

### Phase 1: Read-Only Feedback Service

Goals:
- create a standalone feedback runner
- compute metrics from existing tables only
- produce human-readable reports

Deliverables:
- `scripts/run_trade_feedback.py`
- report generator
- basic anomaly detection

Acceptance:
- no runtime changes required in trading bot
- reports generated from current DB state

### Phase 2: Additive Telemetry Hardening

Goals:
- patch telemetry gaps revealed by Phase 1
- keep all changes additive and non-blocking

Examples:
- structured blocked reasons
- structured cancellation reasons
- contract-quality metadata snapshots
- exit-reason normalization

Acceptance:
- no behavior change in trading logic
- added fields only improve analytics completeness

### Phase 3: Attribution Persistence

Goals:
- populate attribution tables on schedule
- compute weekly rollups

Deliverables:
- regime attribution
- slippage attribution
- construction attribution
- mode attribution

### Phase 4: Review Workflow

Goals:
- define weekly review process
- turn metrics into controlled experiments

Deliverables:
- Friday review template
- experiment tracker
- recommendation output

### Phase 5: Optional Decision Support

Goals:
- suggest parameter changes
- rank changes by evidence quality

Guardrail:
- human approval required before any runtime change

## First Questions The Service Must Answer

1. Are losses coming from poor setup selection or poor fills?
2. Which cancellations are healthy discipline vs missed opportunity?
3. Which spreads, deltas, and DTE buckets actually work?
4. Which tickers are good options underlyings for this bot?
5. Which regimes help or hurt aggressive mode?
6. Are exits improving expectancy or cutting trades incorrectly?

## Initial Deliverables

Create these planning/implementation artifacts:
- service architecture
- metrics spec
- query inventory
- report format
- review cadence

Create these runtime artifacts later:
- feedback service entrypoint
- attribution jobs
- weekly report extensions
- dashboard views

## Recommended Ownership Boundary

Trading bot owns:
- execution
- position management
- risk enforcement
- live monitoring

Feedback service owns:
- analytics
- attribution
- experiment evaluation
- recommendation generation

## Acceptance Standard

The service is successful when:
- it runs independently of the bot
- it can explain winners, losers, skips, and cancellations
- it produces concrete weekly recommendations
- it does not disturb the live trading path

