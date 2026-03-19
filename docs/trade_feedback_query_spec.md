# Trade Feedback Query Spec

## Purpose

Define the initial read-only query surface for the trade-feedback service.

## Query Principles

- read-only only
- bounded windows by default
- stable return shapes
- query errors should degrade gracefully

## Initial Query Set

### `get_recent_trades(days=7)`

Returns recent trades with:
- trade id
- ticker
- direction
- option type
- strike
- expiry
- entry time
- exit time
- entry price
- exit price
- contracts
- actual pnl
- status
- regime
- ml confidence
- signal source

Purpose:
- core trade review
- realized/open trade reporting

### `get_recent_order_attempts(days=7)`

Returns recent order attempts with:
- attempt id
- trade id
- ticker
- broker order id
- action
- asset class
- status
- requested qty
- filled qty
- limit price
- fill price
- reason
- payload
- timestamps

Purpose:
- fill-rate analysis
- cancellation reason breakdown
- execution quality analysis

### `get_recent_scan_cycles(days=7)`

Returns scan-cycle summaries with:
- service name
- started/finished times
- market state
- broker profile
- trade mode
- funnel counts
- skipped reason
- metadata

Purpose:
- funnel conversion analysis
- candidate generation diagnostics

### `get_latest_daily_state()`

Returns latest daily state:
- realized pnl
- unrealized pnl
- kill switch pnl
- day trade count
- swing only mode

Purpose:
- current risk and pnl summary

### `get_recent_service_errors(days=7)`

Returns service events where severity is `ERROR` or `CRITICAL`.

Purpose:
- runtime reliability overlay

### `get_open_positions_snapshot()`

Returns current open trades from DB plus optionally broker-position summary later.

Purpose:
- open risk view
- open options inventory view

## Return Shape Standard

All query methods should return:
- concrete lists/dicts on success
- empty lists/dicts on no data
- a clearly tagged error object only at the top-level runner if needed

Avoid returning mixed raw row objects to report code.

## Window Defaults

Recommended defaults:
- trade review: 7 days
- cancellation review: 7 days
- scan cycles: 3 days for terminal summary, 7 days for reports
- service errors: 7 days

## Sorting Rules

- trades: newest first
- order attempts: newest first
- scan cycles: newest first
- service errors: newest first

## Future Query Additions

Phase 2+:
- expectancy by ticker
- expectancy by regime
- expectancy by delta bucket
- expectancy by DTE bucket
- blocked signal counterfactuals
- slippage vs expected rollups
- exit reason breakdowns

