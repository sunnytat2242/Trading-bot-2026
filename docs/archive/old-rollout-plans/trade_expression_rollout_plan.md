# Trade Expression Rollout Plan
**Branch:** `main`
**Status:** Phases 1–7 complete. Next: credit spread execution (Later Phases)
**Goal:** Add a plug-and-play trade-expression layer to the existing options path without creating a second runtime and without losing the ability to revert instantly to the current behavior.

## Purpose

This document defines the idea, architecture, implementation phases, config details, measurement plan, testing plan, and rollback contract for the trade-expression layer.

The trade-expression layer does not answer whether a thesis exists. The current pipeline already does that.

Instead, it answers:

> Given an already-qualified thesis, what is the best way to express it?

Possible outputs over time:

- `long_call`
- `long_put`
- `call_debit_spread`
- `put_debit_spread`
- `bull_put_spread`
- `bear_call_spread`
- `iron_condor`
- `reject`

## Protected Baseline

The baseline we are protecting is the current main-path behavior:

- `scan_cycle` remains the main runtime path
- `signal_gate` remains the hard pre-trade gate owner
- existing contract filter, DTE floor, EV veto, sizing, portfolio risk, execution, and monitoring remain the active controls
- the feature can be disabled entirely by config
- disabling the feature returns the bot to the original behavior without code changes

## Design Goals

1. Reuse existing logic as much as possible.
2. Avoid duplicate gating and duplicate reporting.
3. Keep the feature plug-and-play.
4. Consider full end-to-end flow effects, not just entry selection.
5. Make results measurable in the same persistence and reporting surfaces the bot already uses.

## Existing Reusable Logic

### Main-path logic we must reuse

- `engine/scan_cycle.py`
  - owns main options pipeline assembly, fingerprint telemetry, contract filtering, DTE floor, EV veto, exact-size portfolio risk, and execution handoff
- `strategy/signal_gate.py`
  - owns hard pre-trade yes/no decisions
- `execution/service.py`
  - owns `order_attempts` persistence and attempt payload telemetry
- `monitoring/reporting.py` and `monitoring/db_queries.py`
  - own operator-facing reporting

### Existing structure logic we can reuse as patterns

- `engines/zero_dte/models.py`
  - has sane leg-based structure models such as `OptionLegQuote` and `StrategyCandidate`
- `engines/zero_dte/structure_builder.py`
  - has a working iron-condor builder
- `engines/index_reaction/corridor_engine.py`
  - has a more advanced range-to-condor builder
- `engines/index_reaction/runtime.py`
  - has a working specialized multi-leg runtime with rollback and leg persistence

### Existing persistence we can reuse later

- `services/zero_dte/persistence.py`
  - additive candidate and leg persistence for specialized multi-leg workflows

## Architecture Decision

The trade-expression layer will be implemented as a small extension inside the existing main path.

It will not be built as:

- a separate experiment module
- a second scan/orchestration path
- a second gate framework
- a second reporting pipeline

The clean integration point is:

`signal built -> expression resolver -> existing gate/selection/execution flow`

For early phases, the trade-expression layer writes metadata only. Existing execution continues unchanged.

## Rollback Contract

The feature must remain fully reversible at every phase.

Required rollback behavior:

1. `enable_trade_expression_layer: false`
   - no expression logic affects decisions
   - current behavior remains active
2. No later stage may assume expression metadata is always present.
3. Every new execution or monitoring dependency introduced by this feature must be guarded behind the same config flags.
4. We do not remove the legacy single-leg path until a later explicit migration plan exists.

## Config Design

New config section:

```yaml
trade_expression:
  enabled: false
  shadow_mode: true
  fail_closed_on_missing_inputs: true
  enable_debit_spreads: false
  enable_credit_spreads: false
  enable_iron_condors: false
  allow_legacy_directional_fallback: true
```

### Meaning of each field

- `enabled`
  - master feature switch
- `shadow_mode`
  - resolver runs and logs decisions, but does not change trade behavior
- `fail_closed_on_missing_inputs`
  - missing required inputs produce `reject` in expression logic rather than permissive guesses
- `enable_debit_spreads`
  - allows debit-spread decisions in phases that support them
- `enable_credit_spreads`
  - allows credit-spread decisions in phases that support them
- `enable_iron_condors`
  - allows iron-condor decisions in phases that support them
- `allow_legacy_directional_fallback`
  - when true, the resolver may fall back to current directional single-leg behavior instead of forcing `reject`

## Data and Telemetry Design

For the first phases, expression data should live on `signal.fingerprint` and flow into existing persistence/reporting.

Planned fingerprint fields:

- `expression_layer_enabled`
- `expression_shadow_mode`
- `legacy_expression_type`
- `expression_state`
- `expression_type`
- `expression_reason_codes`
- `expression_exit_policy`
- `expression_missing_inputs`
- `expression_shadow_decision`

The same information should then flow into:

- `scan_cycles.metadata`
- `order_attempts.payload`
- monitoring summaries and review tools

## Measurement Plan

Results should be measured in the same surfaces the bot already uses. Do not create a separate experiment log unless a later analysis step needs one.

### Minimum measurement set

Per scan candidate:

- legacy expression type
- expression state
- expression decision
- reason codes
- whether the feature was in shadow mode
- whether the decision changed the legacy path

Per executed trade:

- expression metadata snapshot at entry
- whether the trade followed legacy or expression behavior
- outcome grouped by setup state and expression type

### Questions we want to answer

1. How often does the expression layer disagree with legacy behavior?
2. Which setup states produce the most rejects?
3. For paper trades that still use legacy-compatible outputs, does the new state classification improve selection quality?
4. For deferred spread candidates, how often would a non-single-leg structure have been selected?
5. Which structure family shows promise before execution support is enabled?

### Reporting targets

- scan summary counts by expression state / type
- order attempt payloads that preserve expression metadata
- daily or weekly review grouped by expression state and expression type

## Testing Policy

Each phase must end in a stable, shippable, reversible state.

We do not start the next phase until the current phase has:

- implementation complete
- tests added
- tests run
- rollback behavior verified

## Phase Plan

### Phase 1: Config + telemetry-only resolver

Scope:

- add config flags
- add trade-expression models and resolver
- integrate resolver into `scan_cycle`
- write metadata into `signal.fingerprint`
- expose expression metadata in execution attempt payloads
- do not change trade behavior

Behavior:

- if feature is off: original behavior
- if feature is on and `shadow_mode` is true: log only
- no execution changes

Tests:

- config loading defaults
- resolver unit tests
- fingerprint annotation tests
- execution payload tests for expression metadata

Rollback:

- set `trade_expression.enabled: false`

### Phase 2: Legacy-compatible live behavior

Scope:

- allow resolver to actively choose:
  - `long_call`
  - `long_put`
  - `reject`
- still reuse current single-leg contract filter, DTE floor, EV veto, sizing, portfolio risk, and execution

Behavior:

- current execution path remains single-leg
- expression layer may block unsafe trades or preserve current single-leg behavior

Tests:

- regression tests proving single-leg execution path still works
- expression-on vs expression-off comparison tests
- gate and fallback tests

Rollback:

- set `trade_expression.enabled: false`

### Phase 3: Deferred multi-leg candidates

Scope:

- add candidate descriptions for debit spreads, credit spreads, and iron condors
- no execution support yet in main options lane
- use these for telemetry and analysis only

Behavior:

- main path still executes only legacy-compatible outputs
- spread decisions are logged as deferred candidates

Tests:

- candidate-shape tests
- reason-code tests
- telemetry propagation tests

Rollback:

- disable feature or disable per-family flags

### Phase 4: First true structure family

Scope:

- add generic multi-leg execution contracts and payload serialization
- do not place true broker-side spread orders yet in the main options lane
- recommended next executable family after this groundwork: debit spreads

Behavior:

- main path still executes the legacy single-leg order
- structured candidates now flow through an explicit execution contract for telemetry and later rollout
- rollback remains immediate because no broker behavior changes in this phase

Tests:

- execution contract tests
- payload propagation tests
- fallback tests for partial or invalid structure candidates

Rollback:

- keep `trade_expression.enabled: false` as the full rollback
- keep per-family flags disabled for any future executable rollout

### Phase 5: Durable structure persistence

Scope:

- persist structured trade plans alongside the existing root `trades` row
- keep persistence additive through side tables rather than changing the core single-leg trade contract
- reuse the same entry path and rollback switches

Behavior:

- every trade still has one normal root trade record
- when a structure plan exists, it is stored in additive tables for later monitoring, reconciliation, and analysis
- failures in additive structure persistence do not block the root trade record during paper rollout

Tests:

- entry-path propagation tests
- persistence hook tests
- safe fallback tests when no structure plan is present

Rollback:

- disable `trade_expression.enabled: false`
- ignore additive structure tables until a later executable phase uses them

### Phase 6: Monitoring and reconciliation visibility

Scope:

- expose persisted structure context in open-position truth views
- include structure metadata in daily trade reporting
- keep all decisions and broker behavior unchanged

Behavior:

- operators can now see whether an open or completed paper trade carried a structured plan
- reconciliation continues matching on the existing root trade identity
- structure metadata is visible for measurement but not yet used to drive exits

Tests:

- open-position view tests for structure metadata propagation
- daily-trade reporting tests for structure fields

Rollback:

- disable `trade_expression.enabled: false`
- ignore structure metadata fields in dashboards and reports

### Phase 7: Exit and reconciliation scaffolding

Scope:

- load structured leg plans into resolved open-position views
- explicitly mark structured positions as not yet safe for automated exits
- keep exit execution behavior unchanged

Behavior:

- matched single-leg positions remain automation-safe when broker/db quantities agree
- matched structured positions show their planned legs and an exit automation status
- the system remains honest that structured exits are not enabled yet

Tests:

- resolved-position tests for structured matched positions
- fallback tests when structure-leg lookup is unavailable

Rollback:

- disable `trade_expression.enabled: false`
- ignore structured exit-status fields until executable support is added

### Phase 8: Credit spread execution

Scope:

- enable broker-side `BULL_PUT_SPREAD` and `BEAR_CALL_SPREAD` orders in the main options lane
- add multi-leg budget allocation in `risk/position_sizer.py` (net debit/credit per contract rather than single-leg premium)
- add spread-aware exit logic in `engines/options/exits.py` (early close at target % of max profit; stop at % of max loss)
- expose net credit/debit PnL correctly in monitoring and reporting
- gate behind `enable_credit_spreads: true`

Behavior:

- when a `LATE_STABLE` setup triggers and `enable_credit_spreads` is true, the main path places a two-leg spread order instead of a single-leg order
- fallback to legacy single-leg remains available via `allow_legacy_directional_fallback`
- shadow mode still logs without placing orders

Tests:

- multi-leg sizing unit tests
- spread exit policy unit tests
- broker order payload tests for two-leg spread orders
- PnL calculation tests for credit received vs unrealized loss

Rollback:

- set `enable_credit_spreads: false`
- existing structure persistence and monitoring tables are additive and do not need to be dropped

### Phase 9: Iron condor execution

Scope:

- enable broker-side iron condor orders (four legs) in the main options lane
- extend position sizer for net credit across four legs
- extend exit logic for condor-specific rules (at max profit within range; wing breach stop)
- PnL reporting for range-bound vs breaching positions
- gate behind `enable_iron_condors: true`

Behavior:

- when a `RANGE_COMPRESSION` setup triggers and `enable_iron_condors` is true, the main path places a four-leg condor order
- all prior rollback switches remain in force

Tests:

- four-leg sizing and budget tests
- condor exit policy unit tests (in range, near wing, breached)
- broker order payload tests for four-leg orders
- PnL bucketing tests

Rollback:

- set `enable_iron_condors: false`

## Implementation Order

Phases 1–7 are complete. For Phase 8 (credit spreads):

1. Multi-leg budget allocation in `risk/position_sizer.py`
2. Spread exit rules in `engines/options/exits.py`
3. Broker order payload for two-leg spread in execution path
4. PnL reporting updates in `monitoring/db_queries.py`
5. Set `enable_credit_spreads: true` in `settings.paper.yaml`
6. Phase 8 tests
7. Only then enable iron condors (Phase 9)

## Phase 1 Exit Criteria

Phase 1 is complete when:

- the feature is off by default
- enabling the feature in shadow mode adds expression metadata but does not change decisions
- disabling the feature restores the original behavior
- unit tests for resolver and payload propagation pass
- there is a documented path for measuring results from existing telemetry

## Phase 2 Exit Criteria

Phase 2 is complete when:

- expression decisions can safely choose `long_call`, `long_put`, or `reject`
- all current contract/risk/execution stages still remain in force
- disabling the feature restores the original path
- focused regression tests pass

## Phase 8 Exit Criteria

Phase 8 is complete when:

- broker-side credit spread orders are placed correctly for `LATE_STABLE` setups
- net credit budget allocation produces correct contract counts
- spread exit logic fires at target profit % and max loss % thresholds
- PnL reported as net credit received vs mark-to-market change
- disabling `enable_credit_spreads` returns to single-leg execution
- multi-leg sizing, exit policy, and broker payload tests pass

## Phase 9 Exit Criteria

Phase 9 is complete when:

- broker-side iron condor orders are placed correctly for `RANGE_COMPRESSION` setups
- four-leg budget allocation and max risk per condor are correct
- exit logic distinguishes in-range, near-wing, and breached states
- disabling `enable_iron_condors` returns to single-leg execution
- condor sizing, exit policy, PnL bucketing, and broker payload tests pass
