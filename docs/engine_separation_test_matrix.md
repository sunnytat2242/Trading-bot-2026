# Engine Separation Test Matrix

**Branch:** `architecture/phased-production-hardening`  
**Status:** Proposed  
**Scope:** Planning only, no implementation

## Purpose

Define the Phase 0 and migration-phase verification matrix for separating `stocks` and `options` into independent engines.

This is the testing companion to the stock parity contract.

## Test Philosophy

Use a contract-first approach:

- `stocks` is the frozen baseline
- `options` is allowed to evolve, but only inside its own engine boundary
- every shared-module change must prove stock invariance and options correctness

## Test Layers

Run tests in this order whenever a migration step changes runtime behavior:

1. unit tests for pure helpers
2. orchestration tests with mocking
3. CLI/bootstrap routing tests
4. dry-run validation with execution disabled
5. operator/monitoring assertions where runtime identity changes

## Phase 0 Golden Paths

### Stock Golden Paths

These should be frozen as the baseline:

1. no candidates
2. no Minervini-qualified candidates
3. gate blocked
4. AI rejected
5. macro blocked
6. allocated but execution disabled
7. allocated live execution
8. monitoring loop with open stock position

### Options Golden Paths

These should be captured as the current comparison baseline:

1. aggressive bullish path
2. aggressive bearish path
3. stable bullish path
4. stable bearish path
5. no candidates
6. no qualified candidates
7. gate blocked
8. AI rejected
9. macro blocked
10. allocated but execution disabled

## Required Regression Contracts

### Stock Parity Contracts

- changing `options_mode` must not change stock outputs
- stock mode must never resolve options policy
- stock mode must never fetch option quotes
- stock execution intents must remain stock-only
- stock off-hours mode must still stop before execution
- stock monitoring cadence and stop logic must remain unchanged

### Options Engine Contracts

- aggressive and stable must remain different where intended
- options dry-run must reach allocation but stop before execution when disabled
- bearish options path must still build `PUT` / short-direction signals
- contract selection must remain options-mode aware

### Runtime Contracts

- engine identity must be visible in heartbeats
- engine identity must be visible in scan summaries
- scheduler must launch the intended engine only
- no mixed stock/options runtime ambiguity

## Matrix By Boundary

### Shared Orchestration Boundary

Tests should prove:

- stock outputs unchanged
- options outputs unchanged or intentionally changed
- no cross-engine helper leakage

### Bootstrap And CLI Boundary

Tests should prove:

- `run_stocks` launches stock engine only
- `run_options` launches options engine only
- off-hours flags still disable execution correctly

### Scheduler Boundary

Tests should prove:

- scheduler launches only the configured engine
- scheduler labels logs and heartbeats with engine identity
- restart logic does not confuse stock and options instances

### Monitoring Boundary

Tests should prove:

- heartbeats carry `engine_name` and `instance_id`
- Telegram/operator summaries identify engine clearly
- dry-run and live status remain distinguishable

## Dry-Run Scenario Matrix

Recommended minimum matrix:

### Stocks

- stocks / no candidates / execution disabled
- stocks / gate blocked / execution disabled
- stocks / full pass / execution disabled
- stocks / full pass / execution enabled

### Options Aggressive

- aggressive / bullish / execution disabled
- aggressive / bearish / execution disabled
- aggressive / gate blocked
- aggressive / macro blocked

### Options Stable

- stable / bullish / execution disabled
- stable / bearish / execution disabled
- stable / AI rejected
- stable / full pass / execution enabled

## Preferred Assertion Style

For each scenario, assert both:

- what must happen
- what must not happen

Examples:

- early-return paths must not call later phases
- `allow_execution=False` must not emit broker execution side effects
- stock mode must not touch options-only dependencies
- options mode differences must appear in decisions, not in stock outputs

## Migration Gate

Do not proceed to the next migration phase unless:

- stock baseline tests still match
- changed-boundary tests pass
- dry-run matrix stays green
- any new runtime identity fields are asserted in tests

## Related Docs

- [stock_parity_contract.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/stock_parity_contract.md)
- [engine_separation_migration_plan.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/archive/old-rollout-plans/engine_separation_migration_plan.md)
- [agent_workflow_standard.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/agent_workflow_standard.md)
