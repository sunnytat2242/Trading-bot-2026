# risk/ — Risk Management Module

**Status:** Active runtime package

## Purpose

Enforces hard risk constraints for the live trading runtime. This package can block entries, reduce size, trigger protective actions, and halt trading entirely when required.

The older “partially implemented” description is stale. The code in this package is live and tested.

## Main Files

### `kill_switch.py`

Event-driven daily loss-cap enforcement. Tracks realized and unrealized loss state, reacts to fills and position updates, and provides a polling fallback for safety.

### `pdt_counter.py`

Tracks day trades in a rolling window, manages swing-only fallback behavior, and persists PDT state for crash recovery and restarts.

### `drawdown_tracker.py`

Tracks account high-water mark, computes drawdown ladder transitions, and emits events when drawdown-based risk controls escalate.

### `portfolio_risk.py`

Portfolio-level limits for sector concentration, correlation, beta, and option-book Greek / premium concentration. Supports both candidate prechecks and exact-size rechecks.

### `position_sizer.py`

Sizing helpers used to convert risk budget into trade size while respecting runtime constraints.

## Primary Consumers

- `strategy/signal_gate.py`
- `strategy/portfolio_constructor.py`
- `scripts/run_paper.py`
- execution and monitoring flows that need current risk state

## Notes

- Risk controls override strategy preferences when they disagree.
- Historical phase docs under `docs/` are design context, not the source of truth for current risk behavior.
