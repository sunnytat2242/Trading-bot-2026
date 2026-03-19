# Options Bearish Semantics Rollout

## Goal

Fix the current options workflow so bearish opportunities are expressed and judged correctly, without changing the stock trading flow.

This rollout addresses three linked problems:

1. bearish Stage 4 setups are currently expressed with incorrect option-side semantics
2. the gate is still too stock-shaped for bullish call vs bearish put opportunities
3. the AI verdict prompt is not explicitly told which options trade it is judging

The rollout must preserve `stocks` behavior exactly.

## Protected Baseline

The stock workflow remains frozen under the rules in:

- [docs/stock_parity_contract.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/stock_parity_contract.md)
- [docs/options_modes_rollout_plan.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/options_modes_rollout_plan.md)
- [docs/agent_workflow_standard.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/agent_workflow_standard.md)

Hard rule:

- no behavior change when `trade_mode == "stocks"`

## Problem Summary

### 1. Signal semantics mismatch

Current bearish Stage 4 candidates are created as:

- `direction = SHORT`
- `option_type = PUT`

That later executes as a `sell put`, not a `buy put`.

For the current long-premium strategy bridge, bearish opportunity semantics should be:

- bearish thesis on the underlying
- long put option expression

### 2. Gate mismatch

The gate correctly checks Stage 2 for calls and Stage 4 for puts, but:

- it still uses mostly stock-style placeholder signal economics
- its confirmation rules are not explicit about bullish call vs bearish put opportunity structure
- the current Stage 4 filter is very strict and can reject many weak-but-tradable bearish names

### 3. AI prompt mismatch

The AI prompt says it is judging an options trade, but it is not explicitly given:

- buy call vs buy put
- bullish vs bearish thesis
- long-premium expression
- contract metadata like DTE, delta, spread, OI, volume

That makes it easy for the model to evaluate the stock direction generically rather than the actual option trade.

## Outside Feedback

The following external references reinforce the intended semantics:

- Schwab long options overview:
  https://international.schwab.com/story/trading-long-calls-and-puts-on-thinkorswim-web
- Schwab strategy overview:
  https://www.schwab.com/options/options-trading-strategies
- tastylive long put:
  https://tastytrade.com/learn/options/long-put/
- Anthropic prompt engineering:
  https://docs.anthropic.com/en/docs/prompt-engineering

Useful open-source architecture references:

- OptionSuite:
  https://github.com/sirnfs/OptionSuite
- Optopsy:
  https://github.com/michaelchu/optopsy
- PyOptionTrader:
  https://github.com/ldt9/PyOptionTrader

## Desired Near-Term Strategy Semantics

This rollout stays within the current bridge strategy:

- directional long-premium swing trading
- bullish opportunities expressed as long calls
- bearish opportunities expressed as long puts

This rollout does not introduce credit spreads or put-selling as the primary bearish strategy.

## Required Signal Contract

Before Phase 1 code changes, the options path must stop overloading one field with two meanings.

The current problem is:

- one concept is needed for the underlying thesis
- another concept is needed for the actual option position side

These are the required meanings:

- `thesis_direction`
  - the directional thesis on the underlying
  - `LONG` means bullish underlying thesis
  - `SHORT` means bearish underlying thesis
  - used by:
    - ATR-based stop logic
    - profit-target logic on the underlying
    - setup/gate reasoning

- `position_side`
  - the actual option position side
  - `LONG` means long premium
  - `SHORT` means short premium
  - used by:
    - entry order side
    - exit order side
    - premium-decay stop semantics
    - DB trade direction for broker-exit reconstruction

Near-term strategy mapping for the current bridge system:

- Stage 2 bullish call
  - `thesis_direction = LONG`
  - `position_side = LONG`
  - `option_type = CALL`

- Stage 4 bearish put
  - `thesis_direction = SHORT`
  - `position_side = LONG`
  - `option_type = PUT`

Stock flow rule:

- stocks do not depend on new options-only thesis/position semantics
- stock behavior remains unchanged

Implementation rule:

- if the final design adds a new options-only field or helper, stock code must either ignore it or use a backward-compatible default
- Phase 1 must not rely on ambiguous reuse of `direction`

## Phase Plan

### Phase 0: Safety Lock

Goal:

- lock stock invariance and options-only scope before behavior changes

Work:

- add or extend regression tests proving stock behavior is unchanged
- add tests proving new options behavior only activates when `trade_mode == "options"`
- document the long-call / long-put semantics explicitly

Acceptance:

- stock regression slice passes
- no new stock-path behavior changes

### Phase 1: Signal Semantics Fix

Goal:

- represent bearish opportunities correctly for the current long-premium strategy

Target behavior:

- Stage 2 -> long call expression
- Stage 4 -> long put expression

Design rule:

- separate underlying thesis from broker execution side
- do not overload one field so that bearish thesis automatically means sell-to-open
- make the contract in `Required Signal Contract` explicit in code before behavior changes spread outward

Implementation intent:

- update options signal semantics only
- preserve stock semantics
- make execution derive from the explicit options position side
- make stop/profit logic derive from the explicit underlying thesis direction

Required tests first:

- bullish Stage 2 candidate produces a buy-call options intent
- bearish Stage 4 candidate produces a buy-put options intent
- no Stage 4 long-premium path results in `sell put`
- long put monitoring/stop logic still treats underlying downside as favorable
- stock-path tests remain unchanged

Acceptance:

- puts are expressed as long puts for the aggressive long-premium workflow
- no stock-flow regressions

### Phase 2: Gate Corrections

Goal:

- make call and put opportunities pass/fail for the right reasons

Design:

- keep Stage 2 as the bullish underlying template
- keep Stage 4 as the bearish underlying template
- refine the options gate to be explicit about bullish-call vs bearish-put opportunity evaluation
- keep shared safety checks identical

Near-term constraints:

- no full options-edge rewrite yet
- no stock gate changes

Required tests first:

- Stage 2 bullish candidate still passes the intended call path
- Stage 4 bearish candidate still passes the intended put path
- direction-specific gate failures are visible in reasons
- stock gate behavior is unchanged

Acceptance:

- bearish put opportunities are not being filtered with bullish or ambiguous semantics
- gate reasons remain inspectable

### Phase 3: AI Prompt Redesign

Goal:

- make the AI judge the actual option trade, not just the stock

Prompt requirements:

- explicit thesis direction: bullish or bearish
- explicit expression: buy call or buy put
- explicit contract details:
  - strike
  - expiry
  - DTE
  - delta
  - spread
  - volume
  - open interest
- explicit option-risk framing:
  - long premium
  - time decay
  - event risk

Output requirements:

- structured JSON only
- recommendation should reflect execution decision, not stock opinion
- reasoning should refer to the option expression where relevant

Required tests first:

- bullish call prompt contains the correct trade expression
- bearish put prompt contains the correct trade expression
- structured parse remains stable
- stock flow remains isolated from options prompt changes

Acceptance:

- AI rejection/approval text aligns with the actual options trade
- bearish put setups are no longer described with stock-only or bullish-biased framing

### Phase 4: Feedback Loop Extension

Goal:

- measure whether the fixes actually improve bearish options participation and outcomes

Metrics to add or expose:

- Stage 2 pass rate
- Stage 4 pass rate
- AI approve/reject by setup type
- zero-contract rate by setup type
- fill rate by call vs put
- cancel rate by call vs put
- expectancy by call vs put

Acceptance:

- the feedback service can distinguish bullish call performance from bearish put performance

### Phase 5: Paper Validation

Goal:

- validate the corrected semantics under paper trading before any further strategy work

Required scenarios:

1. bullish Stage 2 -> long call
2. bearish Stage 4 -> long put
3. bearish candidate rejected by gate
4. bearish candidate rejected by AI
5. bearish candidate blocked for liquidity
6. bearish candidate blocked by sizing
7. aggressive bearish path
8. stable bearish path
9. off-hours bearish dry run
10. stock regression run unchanged

Acceptance:

- live paper logs show bearish candidates becoming long puts, not short puts

## Review Standard

Every phase must follow:

1. design note
2. tests first
3. implementation
4. targeted tests
5. reviewer pass
6. act on feedback
7. rerun tests
8. paper or dry-run validation
9. commit and push only when the phase is clean

## Recommended Order

1. Phase 0 safety lock
2. Phase 1 signal semantics
3. Phase 2 gate corrections
4. Phase 3 AI prompt redesign
5. Phase 4 feedback metrics
6. Phase 5 paper validation

## Recommendation

Do not start with the AI prompt.

The first fix should be the signal-semantics mismatch, because until bearish opportunities are expressed correctly, the gate and AI layers cannot be evaluated honestly.
