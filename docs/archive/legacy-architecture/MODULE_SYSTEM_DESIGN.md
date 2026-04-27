# Module System Design
**Target state for production hardening**

## Architectural Style

The target design is a **modular monolith** with strict internal boundaries.

The top-level system should be split into these domains:

1. bootstrap and supervision
2. session orchestration
3. market data
4. research and enrichment
5. strategy and allocation
6. execution
7. risk and controls
8. monitoring and operator interfaces
9. persistence

## Module-by-Module Target Design

### 1. Bootstrap and Supervision

#### Responsibility

- process startup
- dependency wiring
- lock acquisition
- readiness publication
- signal handling
- clean shutdown

#### Target modules

- `app/bootstrap.py`
- `app/runtime_state.py`
- `app/service_lock.py`
- `app/service_config.py`

#### Inputs

- composed config
- logger
- dependency registry

#### Outputs

- initialized engine
- readiness state
- fatal startup reason on failure

#### Must not do

- scan logic
- broker-specific trade decisions
- Telegram formatting logic

### 2. Session Orchestrator

#### Responsibility

- decide whether to run a scan cycle, monitor-only cycle, or sleep
- enforce market session timing rules
- execute one cycle at a time

#### Target modules

- `engine/trading_service.py`
- `engine/session_orchestrator.py`
- `engine/cycle_result.py`

#### Key contract

```text
run_once(now, session_state, dependencies) -> CycleResult
```

### 3. Market Data

This should be split by capability, not by broker brand.

#### 3A. Market Data Provider

Responsibilities:

- scanner discovery
- stock snapshots
- historical bars
- option chain and option quotes

#### 3B. Execution Broker

Responsibilities:

- account
- positions
- executions
- place/cancel orders

#### Target modules

- `data/market/base.py`
- `data/market/alpaca.py`
- `data/market/ibkr.py`
- `data/execution/base.py`
- `data/execution/alpaca.py`
- `data/execution/ibkr.py`

#### Required capability flags

- `supports_scanner`
- `supports_stock_snapshots`
- `supports_option_chain`
- `supports_live_greeks`
- `supports_option_execution`
- `supports_historical_bars`

#### Why this matters

This prevents execution routing and data routing from being tangled together, which is one of the biggest sources of drift in the current design.

### 4. Research and Enrichment

#### Responsibility

- news
- sentiment
- earnings
- analyst data

#### Target modules

- `data/research/base.py`
- `data/research/polygon.py`
- `data/research/finnhub.py`
- `data/research/service.py`

#### Design rules

- enrichment providers should be optional
- cycle logic should degrade gracefully when they fail
- no enrichment provider should be required to keep the engine alive

### 5. Strategy and Allocation

#### Responsibility

- transform data into trade intent

#### Submodules

- `strategy/regime.py`
- `strategy/trend_filter.py`
- `strategy/signal_builder.py`
- `strategy/signal_gate.py`
- `strategy/ai_verdict.py`
- `strategy/macro_filter.py`
- `strategy/portfolio_constructor.py`

#### Typed outputs

- `QualifiedCandidate`
- `SignalDecision`
- `ApprovedSignal`
- `ExecutionIntent`

#### Design rule

Strategy modules should never submit orders directly.

### 6. Execution

#### Responsibility

- convert an `ExecutionIntent` into broker actions
- record trade attempts and fills
- manage exits and stop registration

#### Target modules

- `execution/execution_service.py`
- `execution/order_manager.py`
- `execution/fill_reconciler.py`
- `execution/stop_manager.py`
- `execution/pyramid_manager.py`

#### Design rules

- one writer only
- durable audit trail for every order attempt
- broker adapters hidden behind execution interface

### 7. Risk and Controls

#### Responsibility

- account-level guardrails
- trade-level sizing
- portfolio-level constraints

#### Target modules

- `risk/kill_switch.py`
- `risk/pdt_counter.py`
- `risk/drawdown_tracker.py`
- `risk/portfolio_risk.py`
- `risk/position_sizer.py`
- `risk/risk_state_service.py`

#### Design rules

- risk should consume broker/account state but not own broker connectivity
- risk rules should be deterministic and testable without live broker dependencies

### 8. Monitoring and Operator Surface

#### Responsibility

- human-readable alerts
- status summaries
- EOD and weekly reports

#### Target modules

- `monitoring/telegram_alerts.py`
- `monitoring/service_health.py`
- `monitoring/reporting.py`

#### Design rules

- monitoring observes system state
- monitoring should not contain core trading decisions
- alert failure must not stop trading

### 9. Persistence

#### Responsibility

- source of truth for durable operational history

#### Current good direction

- PostgreSQL remains the correct choice

#### Target persistence responsibilities

- store market data
- store cycle summaries
- store service events
- store broker reconciliation state
- store trades and order attempts

## Data Flow

### Target flow

1. bootstrap starts process
2. session orchestrator decides whether to run a cycle
3. market data provider returns candidates and quotes
4. research provider enriches top candidates
5. strategy stack builds approved signals
6. execution service submits orders
7. risk and monitoring observe resulting state
8. persistence records cycle, events, and trades

## Current-to-Target Mapping

| Current file | Target role |
|---|---|
| `scripts/run_paper.py` | split into bootstrap + session orchestrator + cycle runner |
| `data/market_data.py` | market data orchestration only |
| `data/brokers/*` | split into execution and market-data responsibilities |
| `execution/order_manager.py` | execution service + broker-specific routing cleanup |
| `monitoring/telegram_alerts.py` | monitoring consumer of structured state |

## Non-Goals

- no microservices
- no distributed queue
- no premature multi-process trade engine
- no strategy rewrites during architectural refactor

## Production Readiness Checklist by Module

### Bootstrap

- clear fatal reason on startup failure
- readiness state published
- no duplicate process starts

### Market Data

- broker capability flags explicit
- scanner and quote paths testable independently

### Strategy

- deterministic outputs for fixed inputs
- every rejection has an explainable reason

### Execution

- every order attempt is audited
- partial-fill behavior is explicit
- restart reconciliation is safe

### Monitoring

- no alert storm
- no false positive data-gap logic for Alpaca workflows
- clear operator summaries
