# Phased Refactor Plan
**Branch:** `architecture/phased-production-hardening`  
**Goal:** Move the bot toward the production architecture in small, testable steps without breaking the current Alpaca-first workflow.

## Refactor Principles

1. Preserve current behavior before improving structure.
2. Change one boundary at a time.
3. Run dry-run and paper-run verification after every phase.
4. Do not mix architecture refactors with strategy changes.
5. Keep stock and options smoke tests green throughout.
6. Keep a runnable system at the end of every phase.

## Current Protected Baseline

The baseline we are protecting is:

- `mode: paper`
- `broker: alpaca`
- `trade_mode: options`
- stock dry run passes
- options dry run passes
- Telegram monitoring works
- canonical runtime log is `logs/run_paper.log`

## Delivery Strategy

Each phase should produce:

- code changes limited to one architectural boundary
- a test checklist
- a written rollback path
- a green dry-run result

## Phase Order

### Phase 0: Freeze and Baseline

Purpose:

- preserve current working state
- document known-good behavior
- avoid further architecture changes without a testable checkpoint

Scope:

- branch creation
- architecture memo
- phased plan
- module design
- DB/test design

Files:

- `docs/PRODUCTION_ARCHITECTURE_MEMO.md`
- `docs/PHASED_REFACTOR_PLAN.md`
- `docs/MODULE_SYSTEM_DESIGN.md`
- `docs/DB_EVOLUTION_AND_TEST_PLAN.md`

Verification:

- `scripts/test_pipeline.py`
- stock selector smoke test
- option selector smoke test

Risk:

- none to runtime behavior

### Phase 1: Bootstrap and Runtime Supervision Extraction

Purpose:

- reduce the size and responsibility of `scripts/run_paper.py`
- make startup, shutdown, readiness, and singleton locking explicit

Target result:

- `scripts/run_paper.py` becomes a thin launcher
- runtime lifecycle moves into `app/bootstrap.py` and `app/runtime_state.py`

Suggested modules:

- `app/bootstrap.py`
- `app/runtime_state.py`
- `app/service_lock.py`

Primary files touched:

- `scripts/run_paper.py`
- `manage.sh`

Verification:

- `./manage.sh trade-start`
- `./manage.sh trade-status`
- `./manage.sh trade-stop`
- confirm state file and bootstrap log behavior
- confirm no regression in scan start

Risk:

- medium

Rollback:

- restore old `run_paper.py` bootstrap path

### Phase 2: Scan Cycle Extraction

Purpose:

- isolate scan logic from process lifecycle

Target result:

- one orchestrator entrypoint:
  - `engine/scan_cycle.py`
- one typed result:
  - `CycleResult`

Scope:

- candidate discovery
- snapshot scan
- Minervini qualification
- enrichment
- signal build
- gate
- AI
- macro
- portfolio construction
- execution intent generation

Primary files touched:

- `scripts/run_paper.py`
- `data/market_data.py`
- `strategy/*`

Verification:

- `scripts/test_pipeline.py`
- one off-hours test run
- compare cycle summary before/after

Risk:

- medium-high

Rollback:

- route `run_paper.py` back to inline cycle logic

### Phase 3: Execution Broker / Market Data Provider Split

Purpose:

- stop treating “broker” as both execution and data source

Target result:

- execution interface
- market data interface
- research provider interface

Suggested modules:

- `data/execution/base.py`
- `data/execution/alpaca.py`
- `data/execution/ibkr.py`
- `data/market/base.py`
- `data/market/alpaca.py`
- `data/market/ibkr.py`
- `data/research/polygon.py`
- `data/research/finnhub.py`

Primary files touched:

- `data/brokers/*`
- `data/market_data.py`
- `execution/order_manager.py`
- `risk/kill_switch.py`

Verification:

- stock dry run
- options dry run
- order selector smoke tests
- account/position polling smoke test

Risk:

- high

Rollback:

- preserve compatibility adapters until migration is complete

### Phase 4: Execution Layer Hardening

Purpose:

- make order placement and fill tracking broker-agnostic and durable

Target result:

- execution manager consumes `ExecutionIntent`
- durable order attempt records
- explicit partial-fill flow
- no direct low-level IBKR imports in generic execution paths

Primary files touched:

- `execution/order_manager.py`
- `execution/stop_manager.py`
- `execution/pyramid_manager.py`
- `db/schema.sql`

Verification:

- mock execution tests
- paper order smoke test
- exit-path smoke test

Risk:

- high

Rollback:

- preserve existing order-manager path behind a compatibility wrapper

### Phase 5: Monitoring and Operator Surface Cleanup

Purpose:

- make monitoring observe engine state rather than infer it ad hoc

Target result:

- Telegram uses structured cycle and service state
- data-gap logic depends on workflow profile
- startup/shutdown/heartbeat/reporting are cleanly derived from engine state

Primary files touched:

- `monitoring/telegram_alerts.py`
- `monitoring/db_queries.py`
- `scripts/eod_report.py`
- `scripts/monitor_agent.py`

Verification:

- startup alert
- scan summary alert
- position heartbeat alert
- EOD summary

Risk:

- low-medium

Rollback:

- revert alert formatting/consumption while preserving engine state tables

### Phase 6: Config Profiles and Environment Discipline

Purpose:

- isolate production settings from test overrides

Target result:

- profile-based config composition
- test overrides moved out of day-to-day config

Primary files touched:

- `config/settings.py`
- `config/settings.yaml`
- new profile YAML files

Verification:

- config loading tests
- paper profile smoke test
- options profile smoke test

Risk:

- medium

Rollback:

- keep compatibility loader for existing flat config

### Phase 7: Startup Reconciliation and Service State

Purpose:

- guarantee safe restart and restart-time healing

Target result:

- reconcile broker positions to DB on startup
- persist service heartbeats and service events
- engine restart is safe and explainable

Primary files touched:

- `db/schema.sql`
- `scripts/run_paper.py`
- `risk/*`
- `execution/*`

Verification:

- restart with open positions
- stale state reconciliation
- kill-switch recovery

Risk:

- high

Rollback:

- make reconciliation read-only first, then enable repair mode

## Phase Exit Gates

A phase is not complete until:

1. target files are refactored
2. tests for that boundary pass
3. stock dry run still passes
4. options dry run still passes
5. one short architecture note is added describing what changed

## Mandatory Smoke Tests After Every Phase

### Stocks

- `scripts/test_pipeline.py` under `trade_mode: stocks`
- verify scanner, gate, AI path still works

### Options

- `scripts/test_pipeline.py` under `trade_mode: options`
- verify call and put candidates still exist
- verify option selector returns valid quotes for at least one long and one short

### Service

- `./manage.sh trade-start`
- `./manage.sh trade-status`
- `./manage.sh trade-stop`

## Recommended First Implementation Module

The safest first real refactor is **Phase 1: Bootstrap and Runtime Supervision Extraction**.

Why:

- it reduces the biggest file
- it improves reliability immediately
- it changes less strategy logic than other phases
- it gives us a cleaner base for all later work
