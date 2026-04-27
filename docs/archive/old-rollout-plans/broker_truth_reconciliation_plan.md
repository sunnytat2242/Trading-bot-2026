# Broker-Truth Reconciliation Plan

**Branch:** `architecture/phased-production-hardening`  
**Status:** Proposed implementation plan  
**Scope:** Production hardening for live positions, P&L, reconciliation, and reporting

## Purpose

Close the production gap between:

- broker-truth live positions and P&L
- database-recorded trade intent and lifecycle

The current system is useful for strategy journaling and execution history, but it is not yet reliable enough as the sole live source of truth for:

- open position quantities
- option contract inventory
- unrealized P&L
- end-of-day reporting

This plan defines how to fix that without disturbing the current trading bot hot path more than necessary.

## Core Production Rule

Use an explicit dual-source model:

- **Broker is the source of truth for live positions, live quantities, and live unrealized P&L**
- **Database is the source of truth for strategy intent, order lifecycle, analytics, and audit history**

The system becomes production-ready when a reconciliation layer joins those two views continuously and safely.

## Current Gap In This Repo

Today the repo already has useful building blocks:

- `trades`
- `order_attempts`
- `service_heartbeats`
- `service_events`
- `position_reconciliations`
- `position_reconciliation_items`
- `daily_state`

But several production gaps remain:

1. broker positions can diverge from DB trades
2. DB can retain stale open trades
3. quantity mismatches are not fully repaired
4. `daily_state.unrealized_pnl` is not broker-truth accurate
5. EOD and monitoring can report stale values
6. broker-only positions can still require manual interpretation

## Production Target State

The target state should look like this:

### Live Position Truth

- every live broker position is captured into a broker-truth snapshot
- every snapshot has a stable contract identity
- every broker-truth position is mapped to:
  - matched DB trade
  - broker-only live position
  - quantity mismatch
  - stale DB-only open trade

### Reporting Truth

- monitoring reads broker-truth snapshots first
- EOD unrealized P&L comes from broker-truth positions
- trade journal metrics still come from `trades` and `trade_legs`

### Recovery Truth

- startup reconciliation can adopt broker-only option positions into managed state
- runtime reconciliation reports drift continuously
- no live broker position remains unmanaged

## Proposed Architecture

## Runtime Ownership And Cadence

Operational ownership must be explicit.

Recommended runtime ownership:

- `run_paper.py`
  - owns broker snapshot capture at startup
  - owns read-only runtime reconciliation on monitor cadence
- separate reporting/read services
  - read broker-truth snapshots and derived views
  - do not influence live execution
- scheduler
  - does not own reconciliation logic
  - only ensures the trading runtime stays alive

Recommended cadence:

- startup:
  - capture broker snapshot
  - run startup reconciliation once
- runtime monitor loop:
  - capture broker snapshot on the existing monitor cadence
  - run read-only reconciliation only
- reporting:
  - read latest broker-truth snapshot
  - never fetch broker state inline during report rendering unless explicitly approved

Hard rule:

- broker-truth snapshot capture may run inside the trading runtime
- broker-truth reporting may become authoritative before execution does
- live execution and exit decisions must not consume the new broker-truth read model until explicitly promoted in a later controlled phase

### Layer 1: Broker Snapshot Layer

New responsibility:

- record canonical broker position snapshots at startup and on monitor cadence

Recommended new table:

`broker_position_snapshots`

Suggested fields:

- `snapshot_id`
- `captured_at`
- `service_name`
- `broker`
- `account_id`
- `symbol`
- `asset_class`
- `underlying`
- `option_type`
- `expiry`
- `strike`
- `qty`
- `avg_entry_price`
- `current_price`
- `market_value`
- `unrealized_pl`
- `raw_payload`

Recommended stable identity key:

- `broker`
- `account_id`
- `underlying`
- `expiry`
- `strike`
- `option_type`

For stocks:

- `broker`
- `account_id`
- `symbol`

### Layer 2: Reconciliation Layer

Expand the existing reconciliation model instead of replacing it.

Current useful tables:

- `position_reconciliations`
- `position_reconciliation_items`

Extend reconciliation to classify each item more strictly:

- `matched`
- `quantity_mismatch`
- `broker_only`
- `db_only`
- `stale_pending_order`
- `unsupported_asset`

Each reconciliation item should also carry:

- broker snapshot identity
- matched trade id if any
- broker quantity
- db quantity
- broker unrealized P&L if available
- recommended action

### Layer 3: Derived Position Truth View

Create one derived read model for operators and reports:

Recommended materialized view or service-built view:

`resolved_live_positions`

Each row should answer:

- what does the broker say is live?
- what trade, if any, does the DB associate with it?
- is quantity trusted?
- is this safe for automated monitoring?

This is the main read surface for:

- dashboard
- EOD
- feedback service

Not initially:

- live execution decisions
- stop triggering
- order routing

The live monitor may inspect this view for diagnostics during the additive phase, but it must not depend on it for execution behavior until an explicit promotion phase is approved and tested.

### Layer 4: P&L Truth Layer

Split realized and unrealized truth:

- **Unrealized P&L:** broker-truth only
- **Realized P&L:** from closed trades and/or broker fills/activities

`daily_state` should become a derived snapshot, not an independently trusted live ledger.

Recommended new fields or derived producer:

- `realized_pnl_source`
- `unrealized_pnl_source`
- `last_reconciled_at`
- `broker_equity`

## Recommended Service Breakdown

### 1. Broker Snapshot Service

New service or module:

- `execution/broker_snapshot_service.py`

Responsibilities:

- fetch broker positions
- normalize them
- write `broker_position_snapshots`

### 2. Reconciliation Service

Extend:

- [reconciliation.py](/Users/sirichaparala/Desktop/Trading-bot-2026/execution/reconciliation.py)

Responsibilities:

- compare broker snapshots to open DB trades
- create reconciliation item rows
- classify drift
- recommend actions

### 3. Position Truth Resolver

New module:

- `execution/position_truth.py`

Responsibilities:

- resolve broker-first live position view
- provide reusable helpers for:
  - EOD
  - monitoring
  - dashboard
  - trade feedback

### 4. Daily State Deriver

New module:

- `monitoring/daily_state_deriver.py`

Responsibilities:

- compute end-of-day and current-session derived totals from:
  - broker-truth unrealized
  - trade-ledger realized
- update `daily_state`

## Rollout Plan

## Source Precedence And Freshness Rules

The plan needs explicit fallback rules so broker-truth can fail closed.

### Position And P&L Precedence

For operator-facing reporting:

1. fresh broker snapshot
2. resolved live position view built from that snapshot
3. DB trade journal for historical intent/context

For live execution behavior during the additive rollout:

1. existing live execution path remains authoritative
2. broker-truth views are diagnostic only
3. execution cannot switch to broker-truth reads until a later explicit cutover

### Freshness Contract

A broker snapshot is considered fresh only if:

- captured within the expected monitor interval plus tolerance
- fetched successfully for the target account
- complete enough to include all broker-reported open positions

Recommended initial tolerance:

- `fresh <= monitor_interval + 30s`

If broker snapshots are stale or unavailable:

- reporting must show the snapshot as stale
- EOD/manual reports must label broker-truth fields as stale or unavailable
- live execution must not infer a flat book from a missing snapshot
- no automatic DB repair/adoption may run from stale snapshots

## Rollout Controls

Every authoritative cutover needs an operator-visible control.

Recommended flags:

- `broker_truth_capture_enabled`
- `broker_truth_reporting_enabled`
- `broker_truth_daily_state_enabled`
- `broker_truth_execution_enabled`
- `startup_option_auto_adoption_enabled`

Required initial defaults:

- capture: enabled once tested
- reporting: enabled after additive validation
- daily-state derivation: disabled until Phase 5
- execution consumption: disabled until a future explicit promotion
- startup auto-adoption: disabled by default until provenance rules are implemented

### Phase 1: Add Broker Snapshot Storage

Goal:

- capture normalized broker positions without changing current behavior

Work:

- add `broker_position_snapshots`
- add snapshot writer
- unit test snapshot normalization

Acceptance:

- snapshots persist correctly for:
  - stocks
  - options
  - empty position set
- malformed or unsupported broker payloads are persisted as unsupported instead of crashing the runtime
- snapshot write failure does not block startup or monitoring

### Phase 2: Upgrade Reconciliation Output

Goal:

- make drift explicit and queryable

Work:

- extend reconciliation items with stronger identity and quantities
- ensure option identity is stable
- write tests for:
  - matched
  - broker only
  - db only
  - quantity mismatch

Acceptance:

- reconciliation output can explain every live broker position
- explicit test fixtures cover:
  - matched option position
  - broker-only option position
  - DB-only stock trade
  - quantity mismatch
  - malformed/unsupported broker symbol
  - runtime reconciliation remains read-only
  - startup reconciliation is allowed to classify for later adoption without mutating runtime state unexpectedly

### Phase 3: Build Broker-Truth Read Model

Goal:

- give monitoring and reporting a safer read surface

Work:

- add `resolved_live_positions`
- update operator-facing readers to prefer this view

Acceptance:

- dashboard and reporting readers do not rely on stale `trades` rows alone
- a fresh-snapshot fixture and a stale-snapshot fixture are both covered
- fallback behavior is explicit when snapshots are missing or stale

### Phase 4: Fix EOD And Position Monitoring

Goal:

- make EOD and operator views broker-truth accurate

Work:

- EOD unrealized P&L from broker snapshots
- open-position counts from broker-truth view
- trade breakdown still from DB journal
- flag stale DB-only trades separately
- keep live execution and stop logic on the existing path during this phase

Acceptance:

- manual EOD and Telegram EOD match broker positions and unrealized P&L
- manual EOD, Telegram EOD, and operator reporting use the same precedence rule
- reports explicitly show stale-broker-state warnings when broker-truth is unavailable

### Phase 5: Derived Daily State

Goal:

- stop treating `daily_state` as primary live truth

Work:

- compute `daily_state` from derived broker+trade truth
- timestamp source freshness

Acceptance:

- `daily_state.unrealized_pnl` matches broker-truth snapshot
- derived fields store source and freshness metadata
- fallback behavior is defined if broker-truth is unavailable at derivation time

### Phase 6: Controlled Auto-Adoption

Goal:

- safely manage broker-only positions

Work:

- startup-only auto-adoption for supported options positions
- runtime remains conservative and read-only unless explicitly approved
- require provenance and manual-review gate on adoption candidates

Recommended startup adoption gate:

- supported asset class only
- stable option identity parse succeeds
- broker quantity is non-zero and coherent
- no conflicting matched DB trade exists
- adoption record includes:
  - provenance=`broker_only_startup_adoption`
  - original broker snapshot id
  - account id
  - imported_as_manual_review=true

Not allowed:

- runtime auto-adoption during monitor cycles
- silent adoption of malformed or ambiguous broker-only positions
- adoption without provenance metadata

Acceptance:

- no supported live broker option remains outside managed stop/exit coverage after startup reconciliation
- unsupported or ambiguous broker-only positions are quarantined into manual review, not auto-managed
- negative test proves runtime reconciliation never mutates DB while startup adoption may create quarantined manual-review records only

## Testing Plan

### Unit Tests

- normalize Alpaca option position payloads
- normalize stock position payloads
- stable identity key generation
- broker snapshot persistence
- derived unrealized P&L math

### Reconciliation Tests

- matched option position
- quantity mismatch on option position
- broker-only option position
- stale DB-only stock trade
- mixed stock/options snapshot set
- malformed broker symbol payload
- unsupported asset-class payload
- runtime read-only reconciliation negative case
- startup adoption provenance case
- startup adoption rejection for ambiguous broker-only payload

### Reporting Tests

- Telegram EOD uses broker-truth unrealized P&L
- manual EOD matches broker-truth open positions
- dashboard open position counts come from resolved live positions
- stale-snapshot fallback is clearly labeled
- reports do not silently substitute DB totals for missing broker-truth totals

### Regression Tests

- stock execution flow unchanged
- options execution flow unchanged
- startup still succeeds if broker snapshot persistence fails gracefully
- scheduler and monitoring remain operational if broker snapshot reads fail temporarily

## Non-Negotiable Safety Rules

1. Broker-truth reporting must be additive before it becomes authoritative.
2. Runtime reconciliation should stay read-only until startup reconciliation is trustworthy.
3. No automatic DB mutation of live positions during monitor cycles without explicit approval.
4. Stock flow must remain behaviorally unchanged unless specifically approved.
5. Every rollout phase must prove EOD/reporting improvements before replacing old reads.
6. Broker-truth read models must not influence live exits or order routing until a separate execution cutover is approved.
7. Startup auto-adoption must require provenance, quarantine/manual-review tagging, and explicit operator visibility.

## Recommended Immediate Next Steps

1. Add `broker_position_snapshots`
2. Build `execution/position_truth.py`
3. Fix Telegram/manual EOD to use broker-truth unrealized P&L
4. Add broker-vs-DB mismatch tests for XOM/MSFT-style option positions
