# execution/ — Order Execution Module

**Status:** Active runtime package

## Purpose

Handles live order routing, stop logic, scaling, reconciliation, fill telemetry, and broker-vs-DB position truth. This package is part of the live path used by the trading runtime.

This overview replaces the older phase-based stub notes. For exact behavior, trust the code, tests, and runtime docstrings.

## Main Files

### `order_manager.py`

Primary execution entry point. Handles broker-backed entries and exits, spread-aware options routing, paper-account safety checks, fill persistence, and broker-specific behavior.

### `stop_manager.py`

Tracks dual stop logic for active trades, including ATR-based underlying stops and premium-decay stops.

### `pyramid_manager.py`

Coordinates staged add-on behavior for positions that scale in over time.

### `fill_tracker.py`

Tracks order attempts and fills so downstream monitoring and review tooling can reason about slippage, execution outcomes, and retries.

### `reconciliation.py`

Normalizes broker positions, compares them against DB open trades, and produces actionable startup/runtime reconciliation reports.

### `position_truth.py`

Builds normalized broker position snapshots and reporting views consumed by monitoring and operator surfaces.

### `service.py`

Higher-level execution helpers used by the runtime loop.

### `models.py`

Shared execution dataclasses and supporting types.

## Primary Consumers

- `scripts/run_paper.py`
- `engine/scan_cycle.py`
- `monitoring/`

## Notes

- This package is not “stub only” anymore.
- Historical execution design notes under `docs/` are retained for context, not as the source of truth for current behavior.
