# Engine Separation Migration Plan

**Branch:** `architecture/phased-production-hardening`  
**Status:** Proposed  
**Scope:** Planning only, no implementation

## Purpose

Define the phased migration plan for splitting `stocks` and `options` into independent engines without disrupting the current stock workflow.

## Migration Rule

No phase is complete unless:

- the phase is shippable on its own
- stock parity still holds
- rollback for that phase is clear
- tests for the changed boundary pass

## Recommended Sequence

### Phase 0: Freeze The Baseline

Goal:

- capture the current behavior before moving code

Actions:

- identify all shared modules touched by both flows
- capture golden-path behavior for stocks
- capture current golden paths for options
- define explicit stock invariance checks

Artifacts:

- `docs/stock_parity_contract.md`
- golden-path test list
- dry-run scenario matrix

Exit criteria:

- stock baseline is documented
- current options baseline is documented
- migration work can be measured against parity instead of opinion

### Phase 1: Make Engine Identity Explicit

Goal:

- introduce an explicit engine concept at startup without changing behavior

Actions:

- add a deployment-level engine selector in planning
- define engine-aware runtime naming, logs, and heartbeat fields
- keep the current monolithic path behind a bridge layer

Exit criteria:

- runtime can state clearly which engine it is
- stock behavior remains identical
- options behavior remains runnable

### Phase 2: Add Engine Interfaces

Goal:

- define the seam before extracting logic

Actions:

- specify stock and options engine contracts
- define shared platform interfaces used by both engines
- keep old orchestration behind those interfaces initially

Exit criteria:

- engine contracts are documented
- shared platform boundaries are documented
- no behavior change yet

### Phase 3: Extract Options Engine First

Goal:

- move options-specific orchestration into its own engine boundary first

Why options first:

- options already contains the most mode-specific behavior
- options is the higher-risk flow to evolve
- stock can remain frozen while options gets cleaner

Actions:

- isolate options orchestration
- isolate options policy resolution
- isolate options contract selection
- isolate options sizing and exit overlays

Exit criteria:

- options engine runs through its own orchestration path
- stock still runs through the protected baseline path
- stock tests stay unchanged

### Phase 4: Split Runtime Entrypoints

Goal:

- stop launching one monolithic trading process

Actions:

- add dedicated stock and options entrypoints
- make scheduler launch an explicit engine
- separate engine-specific logs, locks, and heartbeats
- keep entrypoints as thin bridge wrappers until both engine boundaries are complete
- do not treat this phase as the final stock-engine cutover yet

Exit criteria:

- one runtime equals one engine
- scheduler/operator output clearly identifies the engine
- rollback is still possible through the bridge wrappers

### Phase 5: Extract Stocks Engine

Goal:

- wrap the current stock behavior in its own engine boundary without changing it

Actions:

- move stock orchestration into a thin engine package
- keep stock decision logic behaviorally identical
- preserve all current stock-facing outputs

Exit criteria:

- stock engine is isolated
- parity tests still match the baseline

### Phase 6: Remove Hot-Path Mode Branching

Goal:

- stop relying on `trade_mode` branching inside shared orchestration

Actions:

- remove engine switching from shared hot paths
- reduce shared modules to neutral primitives and adapters
- keep only engine-agnostic behavior in common modules

Exit criteria:

- shared runtime code is engine-neutral
- engine-specific behavior lives in engine packages

### Phase 7: Cutover And Cleanup

Goal:

- complete the architectural cutover safely

Actions:

- retire the legacy bridge path
- update docs and operator procedures
- keep rollback notes until production confidence is established

Exit criteria:

- no critical dependency on the legacy mixed-engine path
- operator runbooks are updated

## Rollback Strategy

Rollback should be phase-scoped:

- revert only the current phase if parity breaks
- keep the old mixed runtime runnable until both engines are stable
- avoid irreversible config or schema changes unless backward-compatible

## Test Gates Per Phase

Every phase should run:

1. targeted unit tests for the touched boundary
2. stock parity regression tests
3. options engine regression tests
4. dry-run validation where applicable

High-priority scenarios:

- stock no-candidate cycle
- stock full-pass cycle
- stock off-hours cycle
- options aggressive bullish
- options aggressive bearish
- options stable bullish
- options stable bearish
- engine-specific dry-run with execution disabled

## Go / No-Go Rules

Go only if:

- stock results still match the baseline contract
- engine identity is explicit in runtime artifacts
- no mixed-mode ambiguity remains in the phase being changed
- new tests cover the moved boundary

No-go if:

- stock requires behavior-changing test updates
- scheduler can still launch the wrong engine ambiguously
- a shared-module edit lacks an explicit engine guard
- rollback is unclear

## Related Docs

- [engine_separation_architecture.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/engine_separation_architecture.md)
- [stock_parity_contract.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/stock_parity_contract.md)
- [options_engine_target_spec.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/options_engine_target_spec.md)
- [agent_workflow_standard.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/agent_workflow_standard.md)
