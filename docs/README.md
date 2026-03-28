# Docs Guide

This repo has two kinds of documentation:

1. Current reference docs for the live runtime and operator workflow.
2. Historical design notes, reviews, and rollout plans kept for context.

## Current Reference Docs

- [`README.md`](../README.md) — canonical operator workflow, setup, and runtime commands
- [`config/MODULE.md`](../config/MODULE.md) — active configuration model and profile composition
- [`scripts/MODULE.md`](../scripts/MODULE.md) — entry-point map for runtime, ops, enrichment, and research scripts
- [`data/MODULE.md`](../data/MODULE.md) — current data/connectivity package overview
- [`strategy/MODULE.md`](../strategy/MODULE.md) — current strategy-layer overview
- [`execution/MODULE.md`](../execution/MODULE.md) — current execution-layer overview
- [`risk/MODULE.md`](../risk/MODULE.md) — current risk-layer overview
- [`monitoring/MODULE.md`](../monitoring/MODULE.md) — current monitoring/operator-surface overview

For exact runtime behavior, trust code and tests over prose:

- [`scripts/run_paper.py`](../scripts/run_paper.py)
- [`config/settings.py`](../config/settings.py)
- [`strategy/signal_gate.py`](../strategy/signal_gate.py)
- [`execution/order_manager.py`](../execution/order_manager.py)
- [`monitoring/telegram_alerts.py`](../monitoring/telegram_alerts.py)

## Historical Design Notes

Most files under `docs/` with these patterns are retained as design history, not source of truth:

- dated suffixes such as `*_20260321.md` or `*_20260322.md`
- phase or rollout files such as `PHASED_REFACTOR_PLAN.md`, `PHASE_*_NOTE.md`, and `phase*.md`
- one-off plans, specs, and reviews such as `*_plan.md`, `*_review*.md`, `*_spec.md`, and `*_experiment_log.md`

These documents are still useful for understanding why changes were proposed, what tradeoffs were discussed, and what earlier experiments found. They should not be treated as authoritative descriptions of the current runtime unless a current doc explicitly points back to them.

## Rule Of Thumb

1. If code and docs disagree, trust code and tests.
2. For live operation, trust [`README.md`](../README.md), the active profile files in `config/`, and the package `MODULE.md` files.
3. For design history, use the dated and phase-oriented docs as context only.
