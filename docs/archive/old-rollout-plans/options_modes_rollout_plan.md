# Options Modes Rollout Plan
**Branch:** `architecture/phased-production-hardening`  
**Status:** Proposed  
**Goal:** Add two options-only trading modes, `aggressive` and `stable`, without changing the current stock workflow.

## Purpose

This document defines the design, module boundaries, phased implementation order, and verification checkpoints for adding options strategy modes.

The rollout must preserve the current `stocks` flow exactly while creating a clean extension point for future options strategy work.

For the initial rollout, the near-term strategy thesis is:

> a directional long-premium swing system with two options-only modes: `aggressive` and `stable`

This rollout does not claim true multi-leg spread execution yet. Debit and credit spreads remain a later execution-phase roadmap item.

## Protected Baseline

The baseline we are protecting is:

- `trade_mode: stocks` behavior remains unchanged
- stock execution routing remains unchanged
- stock sizing remains unchanged
- stock monitoring loop behavior remains unchanged
- current options workflow remains runnable throughout the rollout
- every phase ends in a testable, shippable state

## Stock Invariance Contract

The stock workflow is a protected contract, not just a preference.

The following rules apply to every implementation phase:

1. No edit may change behavior inside the existing `trade_mode == "stocks"` execution branch unless explicitly approved.
2. Any shared-module change must be guarded so it only activates when `trade_mode == "options"`.
3. No shared-module commit may refactor stock and options logic in the same behavioral change.
4. No stock defaults may be changed indirectly through shared config refactors.
5. Any new policy object, mode selector, or threshold resolver must be ignored by the stock path.
6. Every phase must pass stock regression checks before it can be confirmed and pushed.

Shared modules that may be touched with isolation guards:

- `engine/scan_cycle.py`
- `scripts/run_paper.py`
- `strategy/signal_gate.py`
- `strategy/ai_verdict.py`
- `strategy/macro_filter.py`

Required proof for any shared-module change:

- show the guard condition that keeps the stock path unchanged
- run stock workflow tests
- run `pytest tests/integration/test_workflows.py -q`
- summarize why the stock branch is behaviorally identical

## Design Principles

1. Do not disrupt the current stock flow.
2. Preserve current options behavior before introducing mode-specific changes.
3. Keep mode selection options-only.
4. Centralize options mode decisions behind one policy layer.
5. Keep all shared safety rails global unless there is a strong reason not to.
6. Change one boundary at a time and test after each step.

## Strategy Intent

The two target options modes are:

### 1. Aggressive

Purpose:

- swing-trade oriented participation
- faster directional entries
- higher willingness to take defined-risk directional trades

Near-term implementation target:

- preserve the current long call / long put workflow first
- tune contract selection and entry thresholds to be more permissive than `stable`
- this is the default mode during Phase 1 and Phase 2, because it is the compatibility bridge for current options behavior

Behavior characteristics:

- wider acceptable DTE and delta bands
- slightly looser liquidity tolerance, still within safe limits
- lower conviction threshold than `stable`
- designed for stronger participation in trend continuation

### 2. Stable

Purpose:

- more selective, calculated options trading
- lower churn, tighter contract quality, stronger confirmation

Near-term implementation target:

- keep the same single-leg infrastructure initially
- make filters and thresholds stricter than `aggressive`
- treat `stable` as a stricter directional single-leg mode during the initial rollout, not as an activated premium-selling mode yet

Behavior characteristics:

- tighter DTE and delta bands
- stricter spread and liquidity thresholds
- stronger confirmation requirements
- higher conviction threshold
- fewer but cleaner entries

## Scope Boundary

### In Scope

- options-only config
- options mode selection
- options policy resolution
- options contract selection rules
- options entry threshold differences
- options-only tests
- documentation for the new modes

### Out of Scope for Initial Rollout

- stock flow redesign
- stock routing changes
- spread-order execution redesign
- multi-leg broker execution architecture
- full debit-spread or credit-spread execution support
- non-options strategy redesign outside the mode layer

## Architecture Shape

The design should follow the modular monolith boundaries already described in the repo:

- `config/`
  - owns composed settings and validation
- `strategy/`
  - owns options mode policy and signal-level decisions
- `engine/`
  - owns orchestration and policy injection into the options path
- `scripts/`
  - owns runtime assembly and live option quote selection
- `tests/`
  - owns stock-regression and options-mode verification

## Proposed Module Design

### 1. Config Layer

Primary files:

- `config/settings.py`
- `config/settings.base.yaml`

Responsibility:

- add an options-only mode selector
- validate mode names
- hold mode-aware options settings or references to them

Design rule:

- nothing under `trade_mode: stocks` should read `options_mode`

### 2. Options Policy Layer

Suggested new module:

- `strategy/options_policy.py`

Responsibility:

- resolve one normalized policy object for the active options mode
- expose one place to read thresholds for:
  - DTE rules
  - delta rules
  - spread rules
  - liquidity rules
  - AI conviction
  - confirmation count
  - ranking bias

Suggested contract:

```python
policy = resolve_options_policy(settings)
```

or

```python
policy = resolve_options_policy(settings.options.mode, settings.options)
```

Suggested dataclass shape:

```python
@dataclass(frozen=True)
class OptionsModePolicy:
    mode_name: str
    min_dte: int
    max_dte: int
    preferred_dte_min: int
    preferred_dte_max: int
    delta_min: float
    delta_max: float
    max_spread_pct: float
    max_spread_abs_floor: float
    max_spread_abs_mid_multiplier: float
    min_open_interest: int
    min_daily_volume: int
    min_confirming_indicators: int
    min_ai_conviction: int
    target_delta: float
    max_strike_distance_pct: float
    spread_pct_weight: float
    strike_distance_weight: float
    delta_weight: float
    dte_weight: float
    volume_penalty_no_print: float
```

### 3. Engine / Strategy Integration

Primary file:

- `engine/scan_cycle.py`

Responsibility:

- use the resolved options policy only in the options path
- keep the stock branch unchanged
- avoid scattered direct reads of raw options thresholds where the new policy should be used instead

Design rule:

- `trade_mode == "stocks"` must remain behaviorally identical

### 4. Live Option Contract Selection

Primary file:

- `scripts/run_paper.py`

Responsibility:

- use the options policy for contract filtering and scoring
- allow aggressive vs stable to diverge on contract quality and selection

Likely policy-driven knobs:

- DTE range
- preferred DTE window
- delta range
- target delta
- spread tolerance
- minimum liquidity
- scoring penalties

### 5. Tests

Primary files:

- `tests/integration/test_workflows.py`
- new targeted unit tests for options policy resolution
- targeted tests for contract selection behavior

Responsibility:

- prove the stock workflow is unchanged
- prove both options modes resolve correctly
- prove aggressive and stable produce different options decisions when given the same candidate set

## Delivery Strategy

Each implementation step should produce:

- one isolated change set
- one explicit verification checklist
- one concise summary of what changed
- one confirmation checkpoint before the next step
- one commit and push after confirmation

## Phase Order

### Phase 0: Document and Freeze

Purpose:

- document the rollout
- freeze the protected stock baseline
- avoid mixing design and behavior changes

Files:

- `docs/options_modes_rollout_plan.md`

Verification:

- documentation reviewed
- no runtime behavior changes

Risk:

- none

### Phase 1: Config and Policy Scaffolding

Purpose:

- add the options mode concept without changing runtime behavior

Scope:

- add `options_mode`
- add config validation
- add `strategy/options_policy.py`
- map current options behavior to the default mode

Primary files:

- `config/settings.py`
- `config/settings.base.yaml`
- `strategy/options_policy.py`

Verification:

- config validation tests
- policy resolution tests
- stock workflow smoke test remains green

Risk:

- low

Rollback:

- remove `options_mode` and policy module

### Phase 2: Route Existing Options Flow Through Policy

Purpose:

- centralize options decision inputs without changing behavior

Scope:

- use policy values in options-only contract selection and threshold reads
- keep aggressive mode equivalent to current behavior

Primary files:

- `engine/scan_cycle.py`
- `scripts/run_paper.py`

Verification:

- targeted options flow tests
- stock workflow regression tests
- compare contract selection behavior before and after for default mode

Risk:

- medium

Rollback:

- restore direct settings reads in the options path

### Phase 3: Introduce Aggressive vs Stable Behavior

Purpose:

- create real options-only behavior differences between the two modes

Scope:

- contract selection divergence
- entry threshold divergence
- AI threshold divergence if desired

Primary files:

- `strategy/options_policy.py`
- `engine/scan_cycle.py`
- `scripts/run_paper.py`

Verification:

- targeted unit tests showing different policy outputs
- targeted integration tests showing different contract picks or gate behavior
- stock workflow regression tests stay green

Risk:

- medium

Rollback:

- route both modes to the same effective policy

### Phase 4: Optional Options-Specific Refinement

Purpose:

- improve options behavior after the mode split is stable

Candidate scope:

- options-only sizing bias
- options-only hold rules
- options-only exit refinement
- future migration toward true debit/credit spread execution

Verification:

- one behavior change at a time
- option-mode tests
- stock regression tests

Risk:

- medium-high

Rollback:

- revert to Phase 3 mode behavior

## Testing Strategy

Every phase should include:

### 1. Stock Invariance Checks

- confirm `trade_mode: stocks` path still behaves the same
- confirm no stock-specific tests regress

### 2. Options Policy Checks

- confirm default mode reproduces current options thresholds
- confirm invalid mode values fail validation cleanly

### 3. Options Mode Divergence Checks

Once aggressive and stable are introduced:

- same candidate set can yield different contract filtering results
- same signal can pass one mode and fail the other when expected

### 4. Manual Verification Checklist

After each step:

- review touched files for stock-flow leakage
- run targeted tests
- summarize results
- wait for confirmation before commit/push

### 5. Phase Acceptance Gate

No phase is complete until all of the following are true:

- stock regression checks pass
- default options mode still behaves as intended for that phase
- new options-mode tests for that phase pass
- touched shared modules have explicit options-only guards
- rollback path is still clear and small

## Initial Recommended Defaults

Default mode decision:

- `aggressive` is the default mode
- in Phase 1 and Phase 2, `aggressive` must resolve to current options behavior for compatibility
- the differentiated aggressive parameters below activate only in Phase 3

These are the exact initial differentiated defaults to activate in Phase 3 after the no-behavior-change phases are complete.

| Field | Aggressive | Stable |
|---|---|---|
| Initial rollout identity | directional single-leg swing mode | stricter directional single-leg swing mode |
| Min DTE | `7` | `14` |
| Max DTE | `35` | `30` |
| Preferred DTE min | `10` | `18` |
| Preferred DTE max | `24` | `28` |
| Delta min | `0.35` | `0.30` |
| Delta max | `0.60` | `0.45` |
| Target delta | `0.45` | `0.35` |
| Max spread pct | `0.12` | `0.08` |
| Max spread abs floor | `0.20` | `0.12` |
| Max spread abs mid multiplier | `0.06` | `0.04` |
| Min open interest | `500` | `1000` |
| Min daily volume | `100` | `250` |
| Min confirming indicators | `2` | `3` |
| Min AI conviction | `50` | `65` |
| Max strike distance from spot | `10%` | `7%` |

These defaults define the first real mode split. They are intentionally concrete so implementation and tests do not rely on interpretation.
These defaults should not be activated until Phase 3.

## Contract Scoring Formula

Once Phase 3 activates mode divergence, valid contracts should be ranked with a single explicit formula:

```text
score =
    (abs(strike - spot) / spot) * strike_distance_weight
  + dte_penalty * dte_weight
  + abs(abs(delta) - target_delta) * delta_weight
  + spread_pct * spread_pct_weight
  + liquidity_penalty
```

Where:

- `dte_penalty = 0` if DTE is inside the preferred window, otherwise distance from the nearest preferred boundary
- `liquidity_penalty = 0` when both volume and open interest thresholds pass
- `liquidity_penalty = volume_penalty_no_print` when volume is zero or stale
- contracts failing hard filters are rejected before scoring
- hard spread filters are evaluated in this order:
  1. reject if `spread_pct > max_spread_pct`
  2. compute `effective_max_spread_abs = max(max_spread_abs_floor, mid * max_spread_abs_mid_multiplier)`
  3. reject if `spread > effective_max_spread_abs`

Initial weights:

| Weight | Aggressive | Stable |
|---|---|---|
| `strike_distance_weight` | `100` | `120` |
| `dte_weight` | `1.0` | `1.5` |
| `delta_weight` | `10` | `12` |
| `spread_pct_weight` | `10` | `16` |
| `volume_penalty_no_print` | `2.0` | `4.0` |

This keeps aggressive more tolerant of near-term, wider-spread contracts while making stable more fill-quality sensitive.

## Open Design Decisions

These should be decided before Phase 3:

1. Should `options_mode` live as a top-level setting or under `options`?
2. When do we introduce true multi-leg spread execution instead of single-leg placeholders?
3. Should stable mode later remain directional-only, or transition into premium-selling after the single-leg bridge phase?
4. Should pyramiding remain identical in both modes after the initial rollout?

## Future Roadmap

These are explicitly not part of the initial strategy identity:

- aggressive eventually expressed as debit verticals
- stable eventually expressed as credit verticals
- true multi-leg order placement
- options-specific exit overlays beyond the current bridge-phase stops

Those are later execution and strategy-evolution phases, not claims about the initial rollout.

## Recommendation

Implement this rollout in the smallest safe increments:

1. add docs
2. add config and policy scaffolding
3. route current options behavior through the policy layer
4. introduce aggressive/stable divergence
5. consider true spread execution later

That order keeps the system runnable, testable, and safe for the protected stock workflow at every checkpoint.
