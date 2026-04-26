## Phase 7: Startup Reconciliation and Service State

This phase moves restart healing out of `scripts/run_paper.py` and into a dedicated startup reconciliation service.

What changed:

- startup reconciliation now lives in [execution/reconciliation.py](/Users/sirichaparala/Desktop/Trading-bot-2026/execution/reconciliation.py)
- broker positions are compared against open DB trades on every startup
- the existing safe repair behavior remains in place:
  - broker-only stock positions are adopted into `trades`
- higher-risk cases stay read-only for now:
  - DB-only open trades
  - quantity mismatches
  - unsupported broker positions
- every startup reconciliation is persisted in:
  - `position_reconciliations`
  - `position_reconciliation_items`

Operator impact:

- service state now includes the latest startup reconciliation summary
- stale runtime-state recovery is explicitly recorded
- restart problems are explainable from persisted state instead of only logs

Safety posture:

- no automatic closure or mutation of DB-only trades yet
- no automatic quantity repair yet
- only the previously trusted broker-to-DB adoption path is automatic
