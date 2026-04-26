# Options Modes Strategy Specification
**Branch:** `architecture/phased-production-hardening`  
**Status:** Draft implementation spec  
**Related docs:** [`docs/archive/old-rollout-plans/options_modes_rollout_plan.md`](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/archive/old-rollout-plans/options_modes_rollout_plan.md), [`docs/workflow_spec.md`](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/workflow_spec.md), [`docs/fellow_trader_feedback_response.md`](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/fellow_trader_feedback_response.md)

## Purpose

This document is the detailed strategy implementation spec for the new options-only modes:

- `aggressive`
- `stable`

It answers four questions:

1. What exactly should each mode do?
2. In what order should the bot make those decisions?
3. Which modules should own each decision?
4. How do we implement and test the strategy one step at a time without affecting the stock workflow?

Near-term strategy thesis:

> This is a directional long-premium swing system for options, split into a more permissive `aggressive` mode and a stricter `stable` mode.

Future spread-based structures are roadmap items, not part of the initial live strategy identity.

## Non-Negotiable Constraint

This spec assumes the following rule at every stage:

> `trade_mode: stocks` must remain behaviorally unchanged.

That means:

- no edits to the stock execution branch unless explicitly approved
- no stock sizing changes
- no stock monitoring changes
- no shared config defaults that alter stock behavior
- all new logic must be gated behind `trade_mode == "options"`

## Stock Invariance Contract

This strategy spec is only valid if the stock workflow is protected mechanically.

Required implementation rules:

1. The existing stock execution branch must not be behaviorally changed.
2. Shared modules may be edited only when the new logic is inside an options-only guard.
3. Shared-module commits may not combine stock-path refactors with options-mode behavior changes.
4. If a shared threshold becomes mode-aware, the stock path must continue using its current behavior.
5. No phase is complete until stock regression tests pass.

Shared modules that require explicit isolation guards:

- `engine/scan_cycle.py`
- `scripts/run_paper.py`
- `strategy/signal_gate.py`
- `strategy/ai_verdict.py`
- `strategy/macro_filter.py`

Required test gate for every implementation step:

- stock workflow integration test passes
- `pytest tests/integration/test_workflows.py -q` passes
- any changed stock-facing assertions remain unchanged
- summary explicitly states why stock behavior is still identical

## Strategy Summary in Plain English

### Aggressive Mode

The aggressive mode is a directional swing-trading mode for options.

It should:

- look for stronger directional participation
- accept more valid setups than `stable`
- favor faster entries into trend continuation
- tolerate somewhat wider option characteristics while staying inside hard safety limits

The long-term structure target is:

- debit verticals

The near-term implementation target is:

- keep current single-leg long calls / long puts operational
- make the filters, contract selection, and thresholds more swing-oriented than `stable`
- use this as the initial rollout identity in code and tests
- use this as the default mode in Phase 1 and Phase 2 for compatibility with current options behavior

### Stable Mode

The stable mode is a more selective, calculated options mode.

It should:

- trade less often
- require cleaner setups
- prefer tighter contract quality
- avoid marginal option chains
- rely more on confirmation than on participation

The long-term structure target is:

- credit verticals

The near-term implementation target is:

- use the same single-leg infrastructure first
- tighten the rules relative to `aggressive`
- define `stable` initially as a stricter directional single-leg swing mode, not as an activated credit-spread execution mode

## Initial Rollout Parameter Table

These are the exact first-pass parameters for the first differentiated implementation.

| Field | Aggressive | Stable |
|---|---|---|
| Rollout identity | directional single-leg swing mode | stricter directional single-leg swing mode |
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
| Max strike distance from spot | `10%` | `7%` |
| Min confirming indicators | `2` | `3` |
| Min AI conviction | `50` | `65` |

These values are intentionally concrete so Phase 3 implementation and tests do not depend on interpretation.

Default mode rule:

- `aggressive` is the default mode
- in Phase 1 and Phase 2, default `aggressive` must reproduce current options behavior
- the differentiated parameter table above activates only in Phase 3

## Strategy Architecture

The strategy should be implemented as a decision ladder.

The bot should make decisions in this order:

1. Is trading allowed at all?
2. Is this a valid directional setup?
3. Does this setup qualify for the chosen options mode?
4. Is there a tradeable contract that matches the mode?
5. Does portfolio/risk state allow entry?
6. Does AI and macro context permit entry?
7. What is the correct size?
8. How will the position be monitored and exited?

Each rung of the ladder should be explicit and testable.

## Decision Ladder

### Step 0: Shared Global Preconditions

These remain shared across both options modes and stock flow:

- DB healthy
- broker connected
- kill switch not triggered
- daily loss cap not breached
- max open positions not breached
- PDT rules satisfied
- market session timing rules satisfied

Ownership:

- existing risk, broker, and session modules

Implementation note:

- do not move any of this into options mode logic

### Step 1: Market Regime Qualification

Purpose:

- determine whether the market environment is acceptable for any new options trade

Current framework:

- `TRENDING`
- `MEAN_REVERSION`
- `HIGH_VOL`
- `LOW_VOL`
- `CRISIS`

Mode behavior:

#### Aggressive

- allowed in `TRENDING`
- allowed in `LOW_VOL`
- allowed in `HIGH_VOL` only with reduced size and tighter execution caution
- normally avoided in `CRISIS`

#### Stable

- preferred in `TRENDING`
- allowed in `LOW_VOL`
- much more selective in `HIGH_VOL`
- blocked in `CRISIS`

Suggested implementation policy:

- both modes obey hard `CRISIS` block
- `stable` can optionally require a stronger regime posture in a later phase

Ownership:

- `strategy/regime_classifier.py`
- `strategy/options_policy.py`

Tests:

- aggressive and stable both block in crisis
- high-vol size reduction remains active
- stock flow unaffected

### Step 2: Underlying Setup Qualification

Purpose:

- identify whether the underlying stock is offering a swing-worthy directional setup

This remains stock-derived, but the modes should use it differently.

Base setup families:

- bullish continuation
- bearish continuation
- bullish pullback within trend
- bearish pullback within trend

Current live baseline:

- Minervini Stage 2 for bullish calls
- Minervini Stage 4 for bearish puts

Near-term implementation decision:

- keep Minervini Stage 2/4 as the mechanical baseline for both modes

Future extension:

- add setup labels to the signal fingerprint:
  - `breakout_continuation`
  - `trend_pullback`
  - `late_extension`
  - `mean_reversion_candidate`

Mode behavior:

#### Aggressive

- accepts valid Stage 2 / Stage 4 continuation setups sooner
- more willing to trade early continuation
- more tolerant of names that are still transitioning into trend strength

#### Stable

- prefers cleaner, more mature trend structure
- less tolerant of borderline trend templates
- may later require stronger quality checks around extension and trend persistence

Ownership:

- current: `strategy/minervini_filter.py`
- later: `strategy/signal_builder.py` or `strategy/options_setup_classifier.py`

Tests:

- same Stage 2 ticker is valid for both modes at baseline
- future stricter stable checks only affect options path

### Step 3: Setup Confirmation Rules

Purpose:

- prevent entries on weak directional evidence

Current baseline signals include:

- confirming indicator count
- placeholder ML confidence
- expected return / execution cost proxy

Near-term options-realism note:

- until IV-aware filters are added, this remains a directional long-premium bridge strategy
- aggressive vs stable should be understood as looser vs stricter directional participation, not yet as distinct volatility-arbitrage styles

Near-term implementation rule:

- both modes start from the current confirmation framework
- mode-specific differences are introduced gradually

Mode behavior:

#### Aggressive

- lower minimum confirming indicators than stable
- lower AI conviction threshold than stable
- more willing to enter with strong directional evidence plus acceptable options chain quality

#### Stable

- higher minimum confirming indicators
- higher AI conviction threshold
- more emphasis on alignment across technicals, macro, and chain quality

Suggested initial target:

#### Aggressive

- confirming indicators: `>= 2`
- AI conviction: `>= 50`

#### Stable

- confirming indicators: `>= 3`
- AI conviction: `>= 65`

Ownership:

- `strategy/signal_gate.py`
- `strategy/ai_verdict.py`
- `strategy/options_policy.py`

Implementation approach:

- do not hardcode new mode thresholds directly in `signal_gate.py`
- inject or resolve them through a policy object

Tests:

- one signal can pass aggressive and fail stable
- stock mode still uses current unchanged thresholds unless separately approved

### Step 4: Contract Eligibility Rules

Purpose:

- ensure the selected option contract is actually tradeable and aligned with the intended mode

This is where the options strategy becomes meaningfully options-specific.

Shared hard filters:

- bid and ask must exist
- nonzero quote quality
- valid expiry
- valid delta
- spread cannot exceed global safety limits

Shared hard filters to add in the next strategy phase after the mode split:

- IV rank gate
- earnings-event premium caution gate
- expected-move sanity check

Mode-specific soft filters:

- DTE range
- preferred DTE
- delta range
- target delta
- spread tolerance
- minimum volume
- minimum open interest
- strike distance from underlying

Suggested first differentiated values:

### Aggressive

- DTE window: `7-35`
- preferred DTE: `10-24`
- delta range: `0.35-0.60`
- target delta: `0.45`
- max spread pct: `0.12`
- max spread abs rule: `max(0.20, mid * 0.06)`
- min open interest: `500`
- min daily volume: `100`
- max strike distance from spot: `10%`
- accepts nearer-term contracts for faster swing response

### Stable

- DTE window: `14-30`
- preferred DTE: `18-28`
- delta range: `0.30-0.45`
- target delta: `0.35`
- max spread pct: `0.08`
- max spread abs rule: `max(0.12, mid * 0.04)`
- min open interest: `1000`
- min daily volume: `250`
- max strike distance from spot: `7%`
- tighter spread tolerance
- stronger liquidity requirements
- avoids very short-dated contracts

Reasoning:

- aggressive wants more convexity and responsiveness
- stable wants less theta stress and cleaner fills

Ownership:

- `scripts/run_paper.py`
- later extraction target: `strategy/options_contract_selector.py`
- policy source: `strategy/options_policy.py`

Tests:

- same chain can produce different best contracts under aggressive vs stable
- contracts outside stable DTE can still be valid under aggressive
- stock flow untouched

### Step 5: Contract Scoring Rules

Purpose:

- rank valid contracts rather than only pass/fail them

Each valid contract should receive a score based on:

- strike distance from underlying
- DTE proximity to preferred window
- delta proximity to target
- spread quality
- volume
- open interest

Explicit first-pass score formula:

```text
score =
    (abs(strike - spot) / spot) * strike_distance_weight
  + dte_penalty * dte_weight
  + abs(abs(delta) - target_delta) * delta_weight
  + spread_pct * spread_pct_weight
  + liquidity_penalty
```

Definitions:

- `dte_penalty = 0` when DTE is within the preferred window
- `dte_penalty = preferred_dte_min - dte` when DTE is below the preferred window
- `dte_penalty = dte - preferred_dte_max` when DTE is above the preferred window
- `liquidity_penalty = 0` when volume and open interest thresholds pass
- `liquidity_penalty = volume_penalty_no_print` when volume is zero or stale
- contracts that fail hard filters are rejected before scoring
- spread evaluation order is:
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

Mode behavior:

#### Aggressive

- lower penalty for short DTE
- lower penalty for slightly wider spreads
- higher tolerance for closer-to-the-money contracts with more convexity

#### Stable

- higher penalty for wide spreads
- higher penalty for low liquidity
- higher penalty for short-dated options
- more preference for predictable fills over responsiveness

Calibration rule:

- these weights are initial rollout defaults, not production-truth values
- before Phase 4, they should be reviewed against paper-trade logs or backtest-style replay data
- if no calibration evidence exists, favor simpler deterministic ranking over adding more weight dimensions

Ownership:

- current: `scripts/run_paper.py`
- future: `strategy/options_contract_selector.py`

Tests:

- deterministic ranking for fixed snapshot inputs
- mode changes ranking as expected

### Step 6: Trade Structure Mapping

Purpose:

- define what the bot is conceptually trying to trade

This section separates the near-term implementation from the long-term design target.

#### Near-Term Implementation

Both modes initially use:

- long call for bullish setups
- long put for bearish setups

This is not the final strategy design. It is the compatibility bridge.

Initial rollout interpretation:

- `aggressive` is the more permissive directional single-leg mode
- `stable` is the stricter directional single-leg mode
- neither mode should be documented as true spread execution until multi-leg order support exists

#### Future Roadmap

Potential later evolution after the initial single-leg strategy is stable:

- aggressive:
  - bullish: bull call debit spread
  - bearish: bear put debit spread
- stable:
  - bullish: bull put credit spread
  - bearish: bear call credit spread

Implementation rule:

- do not attempt true spread execution in the initial options-modes rollout
- finish policy split first
- add multi-leg execution only after contract selection, gating, and test coverage are stable

Future ownership:

- execution + signal structure mapping

Tests for future spread phase:

- correct leg pairing
- correct max risk calculation
- correct fill/partial-fill handling

### Step 7: Risk Budget and Sizing Rules

Purpose:

- decide how much account risk to allocate to each trade

Shared baseline:

- global risk caps remain in force
- account-level kill switch remains global
- drawdown and streak controls remain global

Mode behavior:

#### Aggressive

- may use a modest options-only participation multiplier
- still must obey global max risk and premium-at-risk caps

#### Stable

- can use stricter caps or lower participation multipliers
- should bias toward smaller, cleaner participation

Recommended phased approach:

#### Phase A

- no mode-specific sizing changes
- preserve current sizing behavior

#### Phase B

- allow a small mode multiplier after contract-selection differences are stable

Important design note:

- sizing should not be the first differentiator
- contract quality and entry selectivity should differentiate the modes before size does

Ownership:

- `risk/position_sizer.py`
- `strategy/options_policy.py`

Tests:

- baseline mode preserves current contract count behavior
- later mode multipliers affect options only
- stock sizing unchanged

### Step 8: AI and Macro Interaction Rules

Purpose:

- make AI and macro behavior explicit by mode

Shared macro rules:

- both modes obey:
  - FOMC blocking
  - earnings-day blocking
  - crisis blocking

Mode differences:

#### Aggressive

- more tolerant of entering when macro is merely imperfect, not prohibited
- lower AI threshold than stable

#### Stable

- higher AI threshold
- more selective under high-vol conditions
- stronger bias toward no trade unless context is clean

Recommended implementation order:

1. keep macro rules shared
2. differentiate only AI conviction threshold
3. later consider more mode-specific behavior under `HIGH_VOL`

Ownership:

- `strategy/macro_filter.py`
- `strategy/ai_verdict.py`
- `strategy/options_policy.py`

Tests:

- both modes respect hard blocks
- one signal can pass aggressive AI threshold but fail stable

### Step 9: Position Management Rules

Purpose:

- define how the trade is monitored after entry

Current workflow is still underlying-centric:

- ATR-based stop on underlying
- premium decay stop on option
- trailing logic on underlying
- pyramid adds on underlying move

That should remain the baseline initially because it is already implemented and testable.

Mode behavior:

#### Aggressive

- more tolerant of faster movement
- better fit for quicker profit-taking and swing participation

#### Stable

- should eventually have tighter time and quality management
- may later favor fewer pyramids or stricter add conditions

Recommended phased approach:

#### Phase A

- preserve current stop system for both modes

#### Phase B

- add options-only overlays:
  - minimum remaining DTE exit
  - premium return checkpoints
  - IV shock caution for event proximity

First required options-specific exit overlay after the bridge phase:

- force exit when remaining DTE falls below the mode minimum remaining-life threshold:
  - aggressive: exit when remaining DTE `< 5`
  - stable: exit when remaining DTE `< 7`

#### Phase C

- consider mode-specific exit behavior:
  - aggressive exits faster into strong favorable moves
  - stable exits more mechanically around predefined targets

Ownership:

- `execution/stop_manager.py`
- `execution/pyramid_manager.py`
- `scripts/run_paper.py`

Tests:

- stop registration unchanged at baseline
- future mode-specific exit behavior affects options only

### Step 10: Earnings and Time-Risk Policy

Purpose:

- keep options out of avoidable IV-crush and time-decay traps

Shared rules:

- do not hold through earnings by default unless explicitly configured later

Mode behavior:

#### Aggressive

- can still be blocked ahead of earnings
- may allow closer-to-event positions only if explicitly designed later

#### Stable

- should remain strongly anti-earnings by default
- stronger forced-exit behavior around event risk

Immediate implementation recommendation:

- keep shared earnings policy for initial rollout
- do not create mode-specific earnings exceptions yet

Ownership:

- `strategy/macro_filter.py`
- monitor loop in `scripts/run_paper.py`

Tests:

- both modes block earnings-day entries
- open position forced-exit behavior remains correct

## Exact Implementation Breakdown

This section maps the strategy design into a step-by-step coding plan.

### Implementation Step 1: Add Mode Scaffolding

Goal:

- create the concept of `options_mode` with no behavior change

Code work:

- add `options_mode`
- add policy dataclass
- resolve current options defaults through policy

Files:

- `config/settings.py`
- `config/settings.base.yaml`
- `strategy/options_policy.py`

Tests:

- config loads default mode
- policy reproduces current thresholds
- stock workflow unaffected

Expected result:

- no runtime behavior change

Acceptance criteria:

- `options_mode` exists and validates cleanly
- resolved default policy reproduces current options values
- no stock regression failures
- `pytest tests/integration/test_workflows.py -q` passes
- `pytest tests/unit/test_settings_validation.py -q` passes

### Implementation Step 2: Route Current Options Reads Through Policy

Goal:

- centralize options decision inputs

Code work:

- use policy values in option contract filtering and scoring
- preserve current behavior by mapping current defaults to the default mode

Files:

- `scripts/run_paper.py`
- `engine/scan_cycle.py`

Tests:

- same contract selected in default mode as before
- stock branch unchanged

Expected result:

- options path cleaner
- behavior unchanged

Acceptance criteria:

- current default mode picks the same contracts as before for existing fixtures
- stock workflow remains unchanged
- all policy reads in touched files are options-only guarded
- `pytest tests/integration/test_workflows.py -q` passes

### Implementation Step 3: Introduce Contract Selection Divergence

Goal:

- make aggressive and stable pick different contracts when appropriate

Code work:

- add mode-specific DTE
- add mode-specific delta rules
- add mode-specific spread/liquidity weighting

Files:

- `strategy/options_policy.py`
- `scripts/run_paper.py`

Tests:

- same chain yields different best contracts by mode
- invalid chains rejected consistently
- stock flow unchanged

Expected result:

- first real mode difference

Acceptance criteria:

- at least one deterministic contract-selection test shows aggressive and stable diverge
- stable rejects at least one aggressive-valid chain due to tighter contract quality
- stock tests remain green

### Implementation Step 4: Introduce Entry Threshold Divergence

Goal:

- make aggressive and stable differ in selectivity

Code work:

- mode-specific confirming indicators
- mode-specific AI conviction threshold
- optional mode-specific gate policy

Files:

- `strategy/options_policy.py`
- `strategy/signal_gate.py`
- `engine/scan_cycle.py`

Tests:

- signal can pass aggressive and fail stable
- shared hard blocks unchanged
- stock flow unchanged

Expected result:

- second real mode difference

Acceptance criteria:

- at least one signal passes aggressive and fails stable in tests
- shared hard blocks still behave identically
- stock tests remain green

### Implementation Step 5: Optional Sizing Divergence

Goal:

- tune participation after contract and signal behavior are stable

Code work:

- options-only mode multiplier or stricter cap

Files:

- `risk/position_sizer.py`
- `strategy/options_policy.py`

Tests:

- options size differs by mode only when enabled
- stock sizing unchanged

Expected result:

- risk expression refined without changing core structure

Acceptance criteria:

- options-only sizing difference is measurable in tests
- stock sizing assertions remain unchanged

### Implementation Step 6: Optional Exit Refinement

Goal:

- make options management less stock-centric over time

Code work:

- DTE-aware exits
- premium-return checkpoints
- event-proximity refinement

Files:

- `execution/stop_manager.py`
- `scripts/run_paper.py`
- possibly a new `strategy/options_exit_policy.py`

Tests:

- options exits behave as designed
- stock exits unchanged

Expected result:

- improved options-specific trade management

Acceptance criteria:

- new options exit logic is covered by targeted tests
- stock exit flow remains identical

## Module Ownership Map

### Config

- `config/settings.py`
- `config/settings.base.yaml`

Owns:

- mode names
- default values
- validation

### Policy

- `strategy/options_policy.py`

Owns:

- mode-resolved thresholds
- policy object for downstream modules

### Signal / Gate

- `engine/scan_cycle.py`
- `strategy/signal_gate.py`

Owns:

- mode-aware entry selectivity
- policy-driven gating

### Contract Selection

- `scripts/run_paper.py`

Owns:

- mode-aware contract filtering
- mode-aware contract scoring

### Sizing / Exits

- `risk/position_sizer.py`
- `execution/stop_manager.py`
- `execution/pyramid_manager.py`

Owns:

- later options-only sizing and exit differences

### Tests

- `tests/integration/test_workflows.py`
- new unit tests for options policy
- new tests for option contract selection

Owns:

- stock invariance proof
- options mode divergence proof

## Test Plan by Strategy Stage

### Baseline Invariance Tests

These must pass at every implementation step:

- stock workflow integration tests
- options workflow still runnable
- config still loads cleanly

### Contract Selection Tests

Scenarios:

- tight chain with many valid contracts
- short-DTE chain where aggressive accepts and stable rejects
- wider-spread chain where aggressive ranks lower but still valid, stable rejects
- low-volume chain rejected by both

### Gate Divergence Tests

Scenarios:

- signal with 2 confirmations passes aggressive, fails stable
- signal with medium AI conviction passes aggressive, fails stable
- both modes fail on macro hard block

### Risk and Exit Tests

Scenarios:

- both modes respect kill switch
- both modes respect earnings hard block
- future options-only exit overlay does not alter stock monitor behavior

### Acceptance Metrics

These are implementation-readiness metrics, not profitability promises.

For a phase to be accepted:

- all targeted tests for that phase pass
- stock regression tests pass
- options default-mode compatibility tests pass where required
- new mode-difference tests pass where required
- no touched shared module lacks an explicit options-only guard

Recommended canonical commands during rollout:

- `pytest tests/integration/test_workflows.py -q`
- `pytest tests/unit/test_settings_validation.py -q`
- targeted new tests for options policy and contract selection as they are added

## Open Decisions Before Full Strategy Activation

These should be decided before the modes are considered fully designed:

1. At what phase do we move from single-leg implementation to true multi-leg spreads?
2. After spread execution exists, should `stable` remain directional-only or transition toward premium-selling by default?
3. Should pyramiding remain enabled equally in both modes?
4. Which IV-aware gate should be added first after the bridge phase: IV rank, expected move, or event premium check?

## Recommended Activation Path

The safest activation path is:

1. add mode scaffolding
2. centralize options policy
3. differentiate contract selection
4. differentiate entry selectivity
5. optionally differentiate sizing
6. later upgrade to true spread execution

## Final Recommendation

The first version of the strategy should not try to do everything at once.

The right sequence is:

- preserve stock flow
- preserve current options functionality
- create a policy layer
- split aggressive and stable through contract selection and gating first
- leave multi-leg spread execution for a later dedicated execution phase

That gives the project a clean strategy design now, while keeping the implementation safe, testable, and realistic.
