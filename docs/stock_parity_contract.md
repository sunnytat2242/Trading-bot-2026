# Stock Parity Contract

**Branch:** `architecture/phased-production-hardening`  
**Status:** Proposed protected contract  
**Scope:** Mandatory during engine separation

## Purpose

Define the behavior that must remain unchanged for the stock workflow while `options` is extracted into an independent engine.

This is a contract, not a preference.

## Protected Baseline

The following stock behavior is protected:

- stock runtime entry behavior
- stock scan orchestration behavior
- stock signal gating behavior
- stock sizing behavior
- stock execution routing
- stock monitoring cadence
- stock exit routing
- stock operator summaries and skip reasons

## Hard Rules

1. No phase may change the behavior of the stock engine intentionally unless explicitly approved.
2. Shared-module changes must prove that stock-facing behavior is identical.
3. `options_mode` and options-only policy objects must be ignored by the stock path.
4. Stock execution must never call options contract-selection code.
5. Stock exit logic must never depend on options DTE, premium, or chain data.
6. Scheduler and monitoring must identify stock engine status clearly and independently.
7. Shared operational records must include stock engine identity explicitly.

## Allowed Additive Metadata Changes

The parity contract allows additive monitoring metadata when required by engine separation, as long as stock semantics do not change.

Allowed additive fields include:

- `engine_name`
- `instance_id`
- `allow_execution`

These fields may be added to operational records without counting as a stock-behavior regression, provided the underlying stock workflow meaning stays unchanged.

## Stock Invariance Checklist

For the same stock scenario inputs, these outputs must remain the same:

- scan summary counts
- skip reasons
- asset class in execution intents
- stock share sizing behavior
- risk-state gating results
- macro-filter decisions where shared inputs are unchanged
- monitoring heartbeat meaning
- engine name and instance identity in monitoring records
- off-hours no-execution behavior

## Golden Paths To Preserve

The migration must preserve these stock paths:

1. no candidates
2. candidates found but no Minervini pass
3. gate blocked
4. AI rejected
5. macro blocked
6. allocated with execution disabled
7. allocated live execution
8. monitoring loop for open stock positions

## Required Negative Proofs

The following must not happen in stock mode:

- no options policy resolution
- no option quote fetching
- no option DTE checks
- no option premium-decay logic
- no options contract scoring
- no options-only config requirement

## Required Test Gates

Every migration step that touches shared code must include:

- stock unit/regression tests for the touched boundary
- stock orchestration test
- stock off-hours/dry-run test when runtime behavior is involved
- explicit statement of why stock behavior is unchanged

Preferred proof style:

- golden-path snapshots
- contract tests for outputs
- dry-run validation without execution side effects

## Shared Modules Requiring Extra Care

These files are especially high-risk for parity leakage:

- `engine/scan_cycle.py`
- `scripts/run_paper.py`
- `strategy/signal_gate.py`
- `risk/position_sizer.py`
- `execution/order_manager.py`
- `scripts/scheduler.py`
- `monitoring/service_health.py`

## Failure Rule

If a migration phase causes stock tests to require behavior-changing updates, the phase is not ready.

The correct action is:

- stop
- isolate the leak
- either add a stricter guard or revert that phase

## Related Docs

- [engine_separation_architecture.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/engine_separation_architecture.md)
- [engine_separation_migration_plan.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/archive/old-rollout-plans/engine_separation_migration_plan.md)
- [agent_workflow_standard.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/agent_workflow_standard.md)
