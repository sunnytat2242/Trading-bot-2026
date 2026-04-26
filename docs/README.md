# Docs Guide

Start with [DOCUMENTATION_MASTER.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/DOCUMENTATION_MASTER.md) when assigning docs to review agents or deciding whether a document is current, active strategy work, research, or archive-only history.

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
- [`DOCUMENTATION_MASTER.md`](./DOCUMENTATION_MASTER.md) — consolidated docs map and agent workstream split
- [`design_document_full.md`](./design_document_full.md) — current architecture overview

For exact runtime behavior, trust code and tests over prose:

- [`scripts/run_paper.py`](../scripts/run_paper.py)
- [`config/settings.py`](../config/settings.py)
- [`strategy/signal_gate.py`](../strategy/signal_gate.py)
- [`execution/order_manager.py`](../execution/order_manager.py)
- [`monitoring/telegram_alerts.py`](../monitoring/telegram_alerts.py)

## Archive Layout

Historical design notes now live under `docs/archive/`:

- `archive/legacy-architecture/` — older architecture/design docs replaced by `design_document_full.md`
- `archive/phase-reviews-202603/` — March 2026 phase reviews and research baseline
- `archive/completed-checklists/` — completed or superseded checklists
- `archive/historical-strategy-notes/` — dated strategy notes and 0DTE rewrite reviews
- `archive/old-rollout-plans/` — rollout plans retained for decision history

Archived documents are still useful for understanding why changes were proposed, what tradeoffs were discussed, and what earlier experiments found. They should not be treated as authoritative descriptions of the current runtime unless a current doc explicitly points back to them.

## Rule Of Thumb

1. If code and docs disagree, trust code and tests.
2. For live operation, trust [`README.md`](../README.md), the active profile files in `config/`, and the package `MODULE.md` files.
3. For design history, use the dated and phase-oriented docs as context only.
