# Trade Feedback Service Architecture

## Architecture Goal

Introduce a separate analytics service that reads trading outcomes and produces
strategy feedback without joining the live execution path.

Target shape:
- trading bot remains the producer of execution telemetry
- feedback service becomes the consumer and analyst
- recommendation output remains advisory, not autonomous

## High-Level Design

### Existing Producer

Current producer:
- `scripts/run_paper.py`

Current relevant write surfaces:
- `trades`
- `trade_legs`
- `order_attempts`
- `scan_cycles`
- `daily_state`
- `position_reconciliations`
- `service_heartbeats`
- `service_events`

### New Consumer

New service:
- `scripts/run_trade_feedback.py`

New internal package:
- `services/trade_feedback/`

Suggested modules:
- `services/trade_feedback/queries.py`
- `services/trade_feedback/classify.py`
- `services/trade_feedback/metrics.py`
- `services/trade_feedback/attribution.py`
- `services/trade_feedback/reports.py`
- `services/trade_feedback/anomalies.py`
- `services/trade_feedback/recommendations.py`

## Dependency Rules

Hard rules:
- trading bot must not import feedback service modules
- feedback service may read shared DB/config modules
- feedback service must not import execution-path internals unless strictly read-only
- feedback service failure must never block startup of the trading bot

One-way dependency:
- trading bot -> database
- feedback service -> database
- no runtime dependency from trading bot -> feedback service

## Data Flow

### Flow 1: Trade Lifecycle Analysis

Inputs:
- `trades`
- `trade_legs`
- `order_attempts`

Outputs:
- trade outcome classification
- fill quality metrics
- hold-time and exit metrics

### Flow 2: Candidate And Construction Analysis

Inputs:
- `scan_cycles`
- blocked reasons
- candidate counts

Outputs:
- pass-through rates
- AI approval conversion
- macro/risk block rates
- construction bottleneck analysis

### Flow 3: Reconciliation And Reliability Analysis

Inputs:
- `position_reconciliations`
- `service_events`
- `service_heartbeats`

Outputs:
- startup reliability trends
- runtime health alerts
- reconciliation anomaly counts

## Read/Write Contract

### Read-Only Inputs

The service should initially read:
- current trades
- historical trades
- order attempts
- monitoring tables

### Additive Writes

The service may write only to:
- `attribution_model`
- `attribution_regime`
- `attribution_slippage`
- `attribution_construction`
- one optional new table: `strategy_feedback_snapshots`
- one optional new table: `strategy_experiments`

No updates to live trading state tables should be required for Phase 1.

## Suggested New Tables

### `strategy_feedback_snapshots`

Purpose:
- store periodic computed metrics for audit and trend analysis

Suggested fields:
- `snapshot_id`
- `snapshot_time`
- `service_name`
- `trade_mode`
- `options_mode`
- `window_start`
- `window_end`
- `metrics`
- `recommendations`

### `strategy_experiments`

Purpose:
- track controlled parameter tests

Suggested fields:
- `experiment_id`
- `name`
- `strategy_area`
- `start_date`
- `end_date`
- `hypothesis`
- `variant_a`
- `variant_b`
- `success_metric`
- `result`
- `approved_by`

## Service Modes

### Mode 1: Snapshot

Run on demand:
- query recent data
- compute current metrics
- print report

### Mode 2: Daily Batch

Run after market close:
- calculate daily metrics
- append snapshot row
- send summary

### Mode 3: Weekly Review

Run Friday close or weekend:
- compute attribution tables
- generate recommendation packet
- produce experiment proposals

## Scheduling

Recommended schedule:
- daily summary after market close
- weekly report Friday close
- optional hourly anomaly scan during market hours

Scheduler should treat the feedback service as independent from `run_paper.py`.

## Failure Model

If feedback service fails:
- log to `service_events`
- alert via Telegram if desired
- do not impact live trading

If DB reads fail:
- retry
- degrade to terminal report
- never alter trade state

## Security And Safety

Guardrails:
- no broker credentials needed beyond existing read context unless explicitly required
- no write access to order placement modules
- no mutation of current positions
- no config rewrites by default

## Review Boundary

The service should recommend changes in categories:
- execution
- contract selection
- filtering
- sizing
- exits

But recommendation output must be:
- evidence-based
- reversible
- human reviewed

## Future Extensions

Later additions can include:
- stock feedback service mode
- options-specific expectancy model
- blocked-trade counterfactual analysis
- auto-generated experiment ranking
- dashboard views per ticker, regime, and mode

