# Production Architecture Memo
**Project:** AI Trading Bot  
**Date:** 2026-03-18  
**Author:** Codex architecture review  
**Status:** Opinionated recommendation for production hardening

## Executive Summary

The codebase is no longer best described as an "IBKR-first trading system." The working runtime has evolved into an **Alpaca-first paper trader with legacy IBKR capabilities still present in the codebase**. That is the single most important architectural fact to recognize, because many of the system's past failures came from the gap between:

- what the repo and docs claimed the architecture was
- what the runtime actually did

My recommendation is to move this project toward a **production-grade modular monolith** with:

1. **one trading engine process**
2. **one execution broker abstraction**
3. **one market data abstraction**
4. **durable state in PostgreSQL**
5. **clear service supervision and readiness**
6. **Alpaca as the default production profile**
7. **IBKR as an optional adapter, not an architectural assumption**

This should **not** become a microservices system. It is a single-user trading platform with strict correctness and state-coordination requirements. The right architecture is a disciplined monolith with explicit boundaries, not distributed complexity.

## Current-State Assessment

### What is strong

- The system already has many of the right domain boundaries:
  - broker abstraction in [data/brokers/base.py](/Users/sirichaparala/Desktop/Trading-bot-2026/data/brokers/base.py)
  - shared domain models in [core/models.py](/Users/sirichaparala/Desktop/Trading-bot-2026/core/models.py)
  - persistent storage in [db/schema.sql](/Users/sirichaparala/Desktop/Trading-bot-2026/db/schema.sql)
  - staged scan pipeline in [data/market_data.py](/Users/sirichaparala/Desktop/Trading-bot-2026/data/market_data.py)
  - orchestration in [scripts/run_paper.py](/Users/sirichaparala/Desktop/Trading-bot-2026/scripts/run_paper.py)
- The bot now has materially better supervision:
  - canonical log path
  - readiness/state file
  - cleaner managed launch path
  - Telegram scan summaries and health messages
- The options workflow is now viable on Alpaca paper mode.

### What is weak

- The architecture has **identity drift**:
  - docs still describe an IBKR-centered system
  - the live path now relies on Alpaca
- [scripts/run_paper.py](/Users/sirichaparala/Desktop/Trading-bot-2026/scripts/run_paper.py) is too large and mixes:
  - process lifecycle
  - scan orchestration
  - monitoring
  - enrichment
  - risk-state assembly
  - execution preparation
- The current broker abstraction is doing too much. A single `BrokerBase` tries to represent:
  - execution
  - account state
  - scans
  - snapshots
  - options chain
  - historical bars
  - P&L
  This looks elegant on paper, but in practice it hides major capability differences between Alpaca and IBKR.
- Test-only overrides currently live inside the main runtime config surface. They were useful for recovery work, but they should not remain a casual production path.
- Some legacy IBKR-native assumptions still leak into broker-agnostic areas such as [execution/order_manager.py](/Users/sirichaparala/Desktop/Trading-bot-2026/execution/order_manager.py).

## Architecture Opinion

The right target architecture is:

### 1. Modular Monolith

Keep one repo and one deployable trading application, but enforce strict internal boundaries.

Why:

- order state is highly sensitive
- risk checks depend on current positions and fills
- race conditions are more dangerous than throughput limits
- this is a personal trading system, not a horizontally scaled SaaS

### 2. Single Writer for Orders

At any moment, exactly one process is allowed to place orders.

That process should own:

- open-position monitoring
- order submission
- stop updates
- pyramiding logic
- kill-switch enforcement

Everything else can be auxiliary, but the execution engine must remain the only writer to live trade state.

### 3. Separate "Execution Broker" from "Market Data Provider"

This is the most important design correction.

Today the broker abstraction conflates two concerns:

- where the bot gets quotes/scanners/options chains
- where the bot places orders and reads account state

In production, these should be separate interfaces:

#### Execution Broker

Responsibilities:

- place/cancel orders
- get positions
- get account
- get executions
- get realized/unrealized P&L

Implementations:

- `AlpacaExecutionBroker`
- `IBKRExecutionBroker`

#### Market Data Provider

Responsibilities:

- scanner discovery
- stock snapshots
- historical bars
- options chain / quotes
- Greeks if available

Implementations:

- `AlpacaMarketDataProvider`
- `IBKRMarketDataProvider`
- `PolygonResearchProvider`
- `FinnhubResearchProvider`

This change would remove the ambiguity currently visible in [data/market_data.py](/Users/sirichaparala/Desktop/Trading-bot-2026/data/market_data.py), where analysis and execution concerns are entangled.

## Recommended Production Topology

### Process 1: Trading Engine

This is the only critical process.

Responsibilities:

- initialize dependencies
- acquire singleton lock
- publish readiness
- run scan cycle
- monitor open positions
- manage stops and exits
- record all state transitions

Recommended future module split:

- `app/bootstrap.py`
- `app/runtime_state.py`
- `engine/scan_cycle.py`
- `engine/position_monitor.py`
- `engine/risk_state.py`
- `engine/trading_service.py`

### Process 2: Telegram Bot / Operator Interface

Keep as a separate process.

Responsibilities:

- operator commands
- status reporting
- alert delivery
- manual inspection tools

This is important, but it must not be a dependency for the engine to trade safely.

### Process 3: Scheduler

Keep minimal.

Responsibilities:

- start engine at the desired session time
- restart only if configured to do so
- never make trading decisions

The scheduler should not contain strategy logic.

### Core Infrastructure

- PostgreSQL
- local logs
- optional dashboard

No message broker is required at this stage.

## Proposed Internal Architecture

### A. Bootstrap Layer

Purpose:

- config loading
- dependency wiring
- singleton lock
- signal handlers
- readiness publishing

Rules:

- no trading logic
- no broker-specific logic
- fail fast with one explicit fatal reason

Current issue:

- [scripts/run_paper.py](/Users/sirichaparala/Desktop/Trading-bot-2026/scripts/run_paper.py) currently mixes bootstrap and trading logic in one file.

### B. Session Orchestrator

Purpose:

- run one scan cycle
- determine whether to trade, monitor only, or sleep
- coordinate timing windows and market state

This should become a standalone engine module with one clear contract:

```text
run_cycle(now, state, dependencies) -> CycleResult
```

### C. Signal Pipeline

Stages:

1. candidate discovery
2. snapshot pricing
3. historical-bar qualification
4. feature calculation
5. signal build
6. gate
7. AI verdict
8. macro filter
9. portfolio construction
10. execution intent creation

This part already exists conceptually. The improvement needed is packaging:

- strategy decisions should return typed results
- execution layer should consume a small, explicit allocation object

### D. Execution Layer

Purpose:

- convert approved allocations into broker orders
- wait for fills
- record trades
- register stops

Requirements for production:

- fully broker-agnostic at the interface boundary
- no direct imports of low-level IBKR connector in generic paths
- durable order-attempt audit trail
- explicit partial-fill handling

Current warning sign:

- [execution/order_manager.py](/Users/sirichaparala/Desktop/Trading-bot-2026/execution/order_manager.py) still contains both broker-agnostic logic and IBKR-specific assumptions.

### E. Monitoring Layer

Purpose:

- alerts
- periodic operator summaries
- liveness checks
- EOD / weekly reporting

Production recommendation:

- monitoring should observe the engine, not define core engine behavior
- operator alerts should be derived from durable engine state where possible

## State and Persistence Model

### Keep PostgreSQL as the source of truth

This is the correct choice.

What should be persisted durably:

- trades
- fills
- positions mirrored from broker
- bars
- option snapshots
- cycle summaries
- service heartbeats
- fatal runtime events
- operator overrides

### New tables I recommend adding

#### `service_heartbeats`

Columns:

- `service_name`
- `pid`
- `status`
- `heartbeat_at`
- `details_json`

Use:

- replaces informal state-file-only supervision with DB-visible status

#### `scan_cycles`

Columns:

- `cycle_id`
- `started_at`
- `finished_at`
- `market_state`
- `scanner_count`
- `qualified_count`
- `gate_passed_count`
- `ai_approved_count`
- `executed_count`
- `skipped_reason`
- `metadata_json`

Use:

- operator audit trail
- regression analysis
- fast troubleshooting

#### `service_events`

Columns:

- `event_id`
- `service_name`
- `severity`
- `event_type`
- `message`
- `payload_json`
- `created_at`

Use:

- fatal startup reasons
- reconnect failures
- broker disconnects
- kill-switch firings

## Configuration Strategy

### Current problem

The runtime config has become a mixture of:

- production settings
- paper settings
- broker routing
- test-only escape hatches

### Production recommendation

Use layered config profiles:

- `settings.base.yaml`
- `settings.paper.yaml`
- `settings.live.yaml`
- `settings.alpaca-options.yaml`
- `settings.alpaca-stocks.yaml`
- `settings.test-overrides.yaml`

The effective config should be composed explicitly at startup.

Benefits:

- far lower accidental drift
- easier reproducibility
- cleaner operator reasoning

Test overrides such as:

- `paper_test_ignore_fomc`
- `paper_test_ignore_kill_switch`
- `paper_test_ignore_close_window`

should move into a clearly marked override profile, not live in the main day-to-day config flow.

## Observability Requirements for Production

### Must-have

1. one canonical runtime log
2. one readiness signal
3. one heartbeat source
4. one cycle-level audit record
5. explicit reason for every no-trade outcome
6. explicit reason for every skipped execution

### Logging standard

Every scan cycle should have:

- `cycle_id`
- `session_id`
- `broker_profile`
- `trade_mode`

Every trade decision should include:

- `ticker`
- `direction`
- `stage`
- `decision`
- `reason`

Today the system is much better than before, but production readiness still requires moving from "good logs" to "structured lifecycle records."

## Reliability Principles

### 1. Fail closed on execution

If any of the following are unclear, do not place a trade:

- account state
- position state
- order fill persistence
- stop registration

### 2. Fail open on monitoring

If Telegram is down:

- continue trading if engine/risk state is healthy
- record alert failure
- do not let chat delivery become a single point of failure

### 3. One truth for positions

Broker positions are the immediate truth.
Database positions are the audit mirror.

On startup and reconnect:

- broker state should be reconciled first
- DB state should be repaired to reflect broker truth

### 4. Capability-driven routing

Never infer behavior from broker name alone.

Instead, query capability flags such as:

- supports_scanner
- supports_options_chain
- supports_live_greeks
- supports_option_execution
- supports_realtime_stock_snapshots

This prevents the exact class of confusion that caused IBKR/Alpaca drift in the current system.

## Production Readiness Definition

I would consider the architecture production-ready only when all of the following are true:

1. The trading engine can restart cleanly without operator cleanup.
2. The engine can reconcile live broker positions into DB state on startup.
3. Every no-trade result is explainable from stored cycle data.
4. Every placed trade can be traced from signal to gate to AI to execution to stop.
5. Broker-specific failures do not leak confusingly into unrelated paths.
6. The system can run one full market session without manual intervention.
7. Test-mode overrides are fully isolated from normal runtime behavior.

## Refactor Plan in Recommended Order

### Phase 1: Architectural Identity Cleanup

- Update docs to describe Alpaca as current default runtime
- Document IBKR as optional broker/data adapter
- Define execution broker vs market data provider split

### Phase 2: Engine Extraction

- Move scan-cycle logic out of [scripts/run_paper.py](/Users/sirichaparala/Desktop/Trading-bot-2026/scripts/run_paper.py)
- Keep `run_paper.py` as bootstrap and lifecycle only
- Introduce `CycleResult` and `ExecutionIntent` domain objects

### Phase 3: Broker Boundary Hardening

- Remove direct low-level IBKR usage from generic execution paths
- Introduce capability flags
- Fully separate execution/account APIs from market-data APIs

### Phase 4: Durable Operational State

- Add `scan_cycles`, `service_heartbeats`, and `service_events`
- Persist cycle summaries instead of only logging them
- Add broker reconciliation report on startup

### Phase 5: Config Profiles

- Split test overrides from normal runtime profiles
- Add explicit named runtime profiles for:
  - paper stocks
  - paper options
  - live stocks
  - live options

### Phase 6: Live-Readiness Gate

- Create a hard production checklist
- Require passing paper-session stability criteria before enabling any paid data upgrades or live mode

## Final Recommendation

Do not add more architectural complexity.

Do not add microservices.

Do not optimize for theoretical broker flexibility before the runtime is simplified.

The best production architecture for this project is:

- **modular monolith**
- **Alpaca-first default runtime**
- **IBKR optional**
- **single execution writer**
- **separate execution vs market-data interfaces**
- **durable operational state**
- **explicit cycle audit trail**

That architecture is realistic, maintainable, and aligned with the system you are actually operating now.
