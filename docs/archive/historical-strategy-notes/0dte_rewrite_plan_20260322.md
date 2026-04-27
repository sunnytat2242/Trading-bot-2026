# 0DTE Rewrite Plan

Date: 2026-03-22

## Goal

Build a separate SPX-first 0DTE engine inside this repository without destabilizing the current directional options runtime.

## Core Decision

Do not rewrite the entire repo into the FastAPI layout from the addendum as the first move.

Instead:
- keep the current repo structure
- add a parallel 0DTE package boundary
- prove domain logic, persistence, and combo-order execution first
- add HTTP/control-plane surfaces later if they are still useful

## Proposed Package Layout

```text
engines/
  zero_dte/
    __init__.py
    models.py
    timing.py
    market_context.py
    expected_move.py
    premium_context.py
    selector.py
    structure_builder.py
    validators.py
    policy.py
    exit_engine.py

services/
  zero_dte/
    __init__.py
    candidate_service.py
    orchestration_service.py
    position_service.py

db/
  zero_dte_schema.sql

scripts/
  run_zero_dte_paper.py
```

Optional later:

```text
api/
  zero_dte/
```

## Non-Goals For Phase 1

- no in-place replacement of `scripts/run_paper.py`
- no refactor of the current directional scan cycle
- no SQLAlchemy/Alembic migration unless asyncpg becomes a hard blocker
- no Redis dependency unless lock/state semantics actually require it
- no SPY fallback
- no directional spreads
- no dashboard work

## Phase 0: Freeze The Missing Decisions

Deliverable: one short spec addendum that makes the design executable.

Must define:
- primary paper/live broker for SPX combo orders
- exact expected-move formula
- exact day-type thresholds
- exact VIX/VIX1D premium-state thresholds
- exact condor strike-selection and wing-width policy
- exact stop/target rules
- exact stale-data thresholds
- exact kill-switch scopes and reset rules

Acceptance criteria:
- no qualitative rule text remains in the MVP path
- every reject path emits a stable reason code

## Phase 1: Domain Contracts And Persistence

Deliverable: first-class internal models and DB tables for 0DTE combos.

Build:
- `engines/zero_dte/models.py`
- `db/zero_dte_schema.sql`

Tables:
- `zero_dte_candidates`
- `zero_dte_candidate_legs`
- `zero_dte_orders`
- `zero_dte_order_legs`
- `zero_dte_positions`
- `zero_dte_position_legs`
- `zero_dte_marks`
- `zero_dte_risk_events`

Acceptance criteria:
- a full condor candidate can be persisted without opaque JSON being the primary state carrier
- a combo order lifecycle can be represented without schema changes

## Phase 2: Market Snapshot And Deterministic Context

Deliverable: dry-run market evaluation with no execution.

Build:
- snapshot builder for SPX + VIX + VIX1D + event calendar
- timing engine
- market context engine
- expected move engine
- premium context engine

Acceptance criteria:
- one command can print a full dry-run decision bundle
- deterministic unit tests cover session phases and classification thresholds

## Phase 3: Candidate Construction

Deliverable: build and validate one iron-condor candidate.

Build:
- strategy selector
- condor-only structure builder
- candidate validator
- policy engine

Acceptance criteria:
- dry-run can return either `no_trade` or a persisted candidate
- every rejection includes machine-stable reason codes

## Phase 4: Combo Execution Adapter

Deliverable: safe paper submission for one condor candidate.

Build:
- broker combo-order abstraction
- broker-specific adapter for the chosen broker
- fill reconciliation
- broken-state handling
- operator-visible kill path

Acceptance criteria:
- one submitted combo can move cleanly through submitted -> open -> closing -> closed
- unsafe partial states are detected and persisted

## Phase 5: Position Management

Deliverable: automated early-management loop.

Build:
- position refresh service
- condor exit engine
- force-flat logic
- trade-level and session-level kill-switch triggers

Acceptance criteria:
- open positions can be refreshed from live marks
- exit decisions are deterministic and test-covered

## Phase 6: Research And Replay

Deliverable: replay a recorded session through the same engines.

Build:
- replay loader
- candidate/exit evaluation replay
- summary metrics

Acceptance criteria:
- one recorded trading day can be replayed end-to-end
- parameter comparison is reproducible from stored inputs

## FastAPI Placement

FastAPI should be introduced only after Phases 1-4 are stable.

When added, it should be thin:
- health
- candidate inspection
- risk status
- open positions
- manual control endpoints

It should call services directly. The scheduler should not call HTTP endpoints on the same process.

## First Implementation Slice

Start with:
- `engines/zero_dte/models.py`
- tests for those models
- a dry-run-only candidate path after that

This is the safest way to begin the rewrite while the current application remains active.
