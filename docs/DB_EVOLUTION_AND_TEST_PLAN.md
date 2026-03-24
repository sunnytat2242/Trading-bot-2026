# DB Evolution and Test Plan
**Purpose:** Support phased architectural refactor without losing runtime safety.

## Database Opinion

PostgreSQL should remain the central durable store.

It is already the right system for this project because it supports:

- strong auditability
- structured trade records
- partitioned time-series tables
- operational state recovery

The DB should evolve from "mainly market data and trades" to "full operational truth mirror."

## Current Strengths

- `instruments`
- `bars`
- `option_snapshots`
- `features`
- `trades`

These are a solid base.

## Gaps to Close

### 1. Cycle-Level Audit

Need a table to explain:

- what the bot saw
- what passed
- what was rejected
- why nothing was traded

#### Proposed table: `scan_cycles`

Suggested columns:

- `cycle_id BIGSERIAL PRIMARY KEY`
- `service_name TEXT NOT NULL`
- `started_at TIMESTAMPTZ NOT NULL`
- `finished_at TIMESTAMPTZ`
- `market_state TEXT NOT NULL`
- `broker_profile TEXT NOT NULL`
- `trade_mode TEXT NOT NULL`
- `scanner_count INTEGER DEFAULT 0`
- `priced_count INTEGER DEFAULT 0`
- `minervini_pass_count INTEGER DEFAULT 0`
- `gate_pass_count INTEGER DEFAULT 0`
- `ai_evaluated_count INTEGER DEFAULT 0`
- `ai_approved_count INTEGER DEFAULT 0`
- `macro_pass_count INTEGER DEFAULT 0`
- `trades_allocated_count INTEGER DEFAULT 0`
- `trades_executed_count INTEGER DEFAULT 0`
- `skipped_reason TEXT`
- `metadata JSONB DEFAULT '{}'::jsonb`

### 2. Service Health and Lifecycle

#### Proposed table: `service_heartbeats`

Suggested columns:

- `heartbeat_id BIGSERIAL PRIMARY KEY`
- `service_name TEXT NOT NULL`
- `pid INTEGER`
- `status TEXT NOT NULL`
- `heartbeat_at TIMESTAMPTZ NOT NULL`
- `details JSONB DEFAULT '{}'::jsonb`

Use:

- last known engine state
- monitor health independent of logs

#### Proposed table: `service_events`

Suggested columns:

- `event_id BIGSERIAL PRIMARY KEY`
- `service_name TEXT NOT NULL`
- `severity TEXT NOT NULL`
- `event_type TEXT NOT NULL`
- `message TEXT NOT NULL`
- `payload JSONB DEFAULT '{}'::jsonb`
- `created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()`

Use:

- startup failure reasons
- reconnect failures
- kill-switch activations
- manual overrides

### 3. Order Attempt Audit

Current `trades` are not enough by themselves for production execution traceability.

#### Proposed table: `order_attempts`

Suggested columns:

- `attempt_id BIGSERIAL PRIMARY KEY`
- `trade_id INTEGER REFERENCES trades(trade_id)`
- `ticker TEXT NOT NULL`
- `broker_order_id TEXT`
- `action TEXT NOT NULL`
- `asset_class TEXT NOT NULL`
- `status TEXT NOT NULL`
- `limit_price NUMERIC(12,4)`
- `filled_qty INTEGER DEFAULT 0`
- `fill_price NUMERIC(12,4)`
- `reason TEXT`
- `payload JSONB DEFAULT '{}'::jsonb`
- `created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()`

Use:

- reconstruct order path
- debug partial fills and cancellations

### 4. Reconciliation State

#### Proposed table: `position_reconciliation`

Suggested columns:

- `recon_id BIGSERIAL PRIMARY KEY`
- `started_at TIMESTAMPTZ NOT NULL`
- `finished_at TIMESTAMPTZ`
- `broker_profile TEXT NOT NULL`
- `positions_seen JSONB NOT NULL`
- `differences_found JSONB DEFAULT '[]'::jsonb`
- `repair_actions JSONB DEFAULT '[]'::jsonb`
- `status TEXT NOT NULL`

Use:

- startup recoverability
- safe restart validation

## Migration Strategy

### Rule 1

Only additive schema changes during refactor phases.

Do not rewrite or drop current core tables while the bot is still being stabilized.

### Rule 2

Write new tables in parallel before switching monitoring/reporting to depend on them.

### Rule 3

Introduce backfill/compatibility logic where necessary so old runtime behavior is preserved during transition.

## Test Strategy

## Test Pyramid

### 1. Unit Tests

Purpose:

- deterministic logic
- no real broker dependency

Priority modules:

- `risk/position_sizer.py`
- `strategy/signal_gate.py`
- `strategy/minervini_filter.py`
- `strategy/macro_filter.py`
- `core/clock.py`

### 2. Component Tests

Purpose:

- one module with faked dependencies

Examples:

- cycle runner with fake market data provider
- execution service with fake broker
- Telegram summary rendering from fake cycle summary

### 3. Integration Tests

Purpose:

- DB + module interaction

Examples:

- trade record insert/update flow
- cycle summary persistence
- reconciliation record write path

### 4. Workflow Smoke Tests

Purpose:

- validate the end-to-end workflow with live paper dependencies

Examples:

- `scripts/test_pipeline.py`
- `scripts/run_paper.py --off-hours-test`

## Mandatory Test Cases by Phase

### Phase 1: Bootstrap

- duplicate process start is blocked
- readiness marker is written
- shutdown clears state cleanly

### Phase 2: Scan Cycle Extraction

- no-candidate cycle
- candidates but no gate pass
- gate pass but no AI approval
- AI approval with macro block
- successful execution intent generation

### Phase 3: Broker Boundary Split

- Alpaca execution + Alpaca market data
- IBKR execution + IBKR market data
- Alpaca execution + IBKR market data
- unsupported capability falls back cleanly

### Phase 4: Execution Hardening

- position sizer returns zero contracts
- successful order attempt
- cancelled order attempt
- partial fill
- DB failure on trade record insert must surface as failure

### Phase 5: Monitoring

- startup alert
- shutdown alert
- scan summary formatting
- AI degraded summary
- no false `data_gap` in Alpaca workflow

### Phase 6: Config Profiles

- paper profile load
- live profile load
- options profile load
- test override profile load
- missing profile fails clearly

### Phase 7: Reconciliation

- broker has open position but DB does not
- DB has open trade but broker does not
- mismatched contract quantity
- stale lock / stale state recovery

## Test Data and Fixtures

Recommended fixtures to add:

- valid bullish daily bar series
- valid bearish daily bar series
- corrupted daily bar series with non-finite values
- liquid low-premium option quote
- liquid high-premium option quote
- illiquid wide-spread option quote
- broker positions fixture with stock and option cases
- cycle summary fixture with no-trade explanation

## Operational Acceptance Tests

Before any paid data upgrade or live mode consideration, require:

1. five consecutive successful dry runs
2. three successful managed restarts
3. at least one verified long option candidate flow end to end
4. at least one verified short option candidate flow end to end
5. no unexplained process death
6. all no-trade outcomes explainable from persisted cycle data

## Recommendation

The first DB changes should be:

1. `scan_cycles`
2. `service_events`
3. `service_heartbeats`

These produce the highest operational clarity with the lowest immediate risk.
