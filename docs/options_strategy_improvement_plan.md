# Options Strategy Improvement Plan

**Status:** Draft for review  
**Scope:** `trade_mode == "options"` only  
**Non-negotiable:** `trade_mode == "stocks"` remains behaviorally unchanged

## Purpose

This document proposes the next strategy-improvement phase for the options workflow after today's live observations.

The goal is not to redesign the entire trading system in one pass. The goal is to improve the current directional long-premium options strategy so it behaves more like a disciplined options system and less like a stock scanner with option execution bolted on.

This plan covers:

1. proven external strategy patterns worth borrowing
2. the specific gaps in the current repo
3. a phased design that protects stock flow
4. testing and review standards before implementation

## Problem Statement

Today's live session exposed a few strategy-quality issues:

- bearish opportunities were historically easy to mis-express in the options path
- the gate is still more stock-shaped than option-shaped
- the AI prompt has been too generic for call-vs-put evaluation
- profit exits on long premium are too coarse, which can let meaningful intraday gains fade away
- live options management still relies too much on stock-style logic instead of option-specific time and premium behavior

In plain English:

- we are finding some real opportunities
- but we are not yet managing them with the kind of discipline that proven long-option traders usually use

## External Research Summary

The strongest common patterns from broker education and options education materials were:

1. define the exit plan before entry
2. manage long options with explicit awareness of time decay
3. avoid letting near-expiration time decay silently take over the trade
4. treat long calls and long puts as bullish/bearish option expressions, not just generic stock opinions
5. realize gains before expiration risk and theta compression become the whole story

Key references:

- Fidelity says an exit strategy should be defined before entry and adapted as the position evolves:
  https://www.fidelity.com/learning-center/trading-investing/trading/managing-options-trade
- Fidelity highlights that expiration choice should be tied to how long the move may take, and that theta explicitly erodes purchased options over time:
  https://www.fidelity.com/viewpoints/active-investor/options-expiration-date
- Schwab's Greeks overview emphasizes that time decay works against option buyers and typically speeds up as expiration approaches:
  https://www.schwab.com/options/options-greeks
- OIC's long call and long put guides emphasize that long options are harmed by time decay and that gains need to be realized before expiration:
  https://www.optionseducation.org/strategies/all-strategies/long-call
  https://www.optionseducation.org/strategies/all-strategies/long-put

Useful implementation-oriented references:

- PyOptionTrader:
  https://github.com/ldt9/PyOptionTrader
- OptionSuite:
  https://github.com/sirnfs/OptionSuite
- options_backtester:
  https://github.com/lambdaclass/options_backtester

## Design Principles

1. Keep stock flow frozen.
2. Change one strategy layer at a time.
3. Prefer option-aware logic over stock-only proxies when the trade is an option.
4. Make every rule measurable in the trade-feedback service.
5. Use explicit phased rollout with paper validation before promotion.

## Stock Safety Contract

This plan is only valid if these rules hold:

- no behavior change in `trade_mode == "stocks"`
- no stock routing changes
- no stock sizing changes
- no stock monitoring changes
- no shared default changes that alter stock behavior
- any shared-module edits must be guarded behind `trade_mode == "options"`

Files requiring special care:

- `engine/scan_cycle.py`
- `strategy/signal_gate.py`
- `strategy/ai_verdict.py`
- `scripts/run_paper.py`
- `execution/order_manager.py`
- `execution/stop_manager.py`

## Module Boundary Map

New options behavior should live in options-only policy and adapter layers first.

Preferred ownership:

- options semantics and thresholds:
  - `strategy/options_policy.py`
  - new options-only helpers where needed
- options gate adapters:
  - options-only helper consumed by `strategy/signal_gate.py`
- options AI prompt building:
  - options-only prompt builder or options-only branch inside `strategy/ai_verdict.py`
- options exit thresholds:
  - resolved from the options policy layer
- shared modules:
  - may consume already-resolved options policy only when `trade_mode == "options"`

Hard rule:

- shared modules must not acquire new stock-facing defaults as part of this rollout
- if shared hot paths are edited, the options behavior must be behind explicit `trade_mode == "options"` guards

## Target Near-Term Strategy Identity

Near-term identity:

> A directional long-premium swing strategy that uses stock structure to discover opportunity, then uses option-aware contract selection and option-aware trade management to express and manage that opportunity.

That means:

- bullish opportunity -> long call
- bearish opportunity -> long put
- no short puts or short calls as the primary aggressive directional expression
- no spread migration in this phase

Spreads remain a future roadmap item, not part of this redesign phase.

## Current Gaps

### 1. Setup Semantics

The system has historically overloaded direction semantics:

- underlying thesis
- option expression
- execution side

These need to remain separate.

Required model:

- `thesis_direction`
  - bullish or bearish view on the underlying
- `position_side`
  - long premium or short premium
- `option_type`
  - call or put

### 2. Gate Design

The gate still relies too much on:

- stock-style placeholders
- generic confirmation counts
- weak differentiation between bullish-call and bearish-put opportunity quality

### 3. AI Framing

The AI decision layer still needs clearer trade framing:

- buy call vs buy put
- long premium
- DTE, delta, spread, volume, OI
- expiration and decay risk

### 4. Exit Logic

This is the most urgent strategy-quality gap from today's live trading.

Current issues:

- first profit take on long premium is too far away for many realistic swing gains
- there is no explicit profit-protection giveback rule after the trade turns green
- there is no explicit "theta is taking over" exit for stalled long-premium positions
- there is no explicit end-of-day de-risk rule for fragile short-dated winners

## Recommended Strategy Changes

## Phase 1: Correct Trade Semantics and Setup Framing

Goal:

- ensure every bullish/bearish setup becomes the intended options expression

Rules:

- bullish setup -> `LONG CALL`
- bearish setup -> `LONG PUT`
- the underlying thesis must not directly imply short premium

Acceptance:

- no Stage 4 bearish long-premium candidate can become `SELL PUT`
- stock path remains unchanged
- stock regression slice passes

## Phase 2: Make the Gate Direction-Aware

Goal:

- evaluate calls and puts for the right reasons

Design:

- keep Stage 2 as the bullish underlying template
- keep Stage 4 as the bearish underlying template
- make confirmations direction-aware for options
- keep global safety rules shared

Examples:

- calls should prefer bullish momentum/confirmation
- puts should prefer bearish momentum/confirmation
- both should respect liquidity, spread, risk, and macro rules

Acceptance:

- bullish and bearish rejections become explainable in option terms
- trade-feedback metrics can break down pass/fail by call vs put
- stock regression slice passes

## Phase 3: Redesign the AI Prompt Around the Actual Trade

Goal:

- make AI judge the trade expression, not generic stock attractiveness

Prompt must include:

- bullish/bearish thesis
- buy call / buy put
- long-premium expression
- contract details:
  - expiry
  - DTE
  - strike
  - delta
  - bid/ask/spread
  - OI
  - volume
- explicit output schema:
  - `execute` or `pass`
  - conviction
  - rationale
  - option-specific risks

Acceptance:

- bearish put prompts read clearly as bearish put prompts
- AI rejection reasons become directionally coherent
- prompt snapshot tests assert:
  - trade expression
  - DTE
  - delta
  - spread
  - OI
  - volume
- stock regression slice passes

## Phase 4: Make Long-Premium Exits More Realistic

Goal:

- stop giving back too much of ordinary swing profits

### Proposed Exit Framework

Keep:

- premium loss stop
- emergency underlying structure stop
- earnings exit
- remaining-DTE floor
- max-hold rule

Add:

- earlier first profit harvest
- second profit harvest
- profit-protection giveback trail after first target
- stall-and-decay exit
- optional end-of-day de-risk for fragile short-dated winners

Implementation fence:

- Phase 4 is options-only and paper-first
- all new thresholds must resolve through the options policy layer
- no stock exit defaults change in this phase
- profit trims are additive to existing hard stops, not a replacement for them

### Proposed Aggressive Exit Ladder

These are the draft thresholds to review before implementation:

- first trim at `+15%` to `+20%` premium
- second trim at `+30%` to `+40%`
- runner managed by:
  - premium giveback from peak, or
  - tighter stop once DTE compresses
- forced review/exit if:
  - remaining DTE is too low
  - premium quotes become unreliable repeatedly
  - the trade stalls while theta becomes dominant

Trim prerequisites:

- fresh option quote is available
- spread is within the mode-specific spread cap
- liquidity still satisfies minimum tradability rules
- partial-fill handling is defined and tested
- if quote freshness or liquidity checks fail, trims fail closed and existing hard stops remain active

Rationale:

- today's profitable moves were meaningful, but they never reached the current `+25%` first target in a stable enough way
- long options are decaying assets, so waiting for a bigger move without profit protection is structurally expensive

### Proposed Stable Exit Ladder

Stable mode should be less reactive but still option-aware:

- first trim at `+20%` to `+25%`
- second trim at `+40%` to `+50%`
- tighter contract-quality requirements at entry so exits do less rescue work
- stronger DTE discipline than aggressive mode

Mode rule:

- stable and aggressive exit ladders must be mode-specific policy outputs
- this document does not authorize one global ladder for all options trades

## Phase 5: Add Time-and-Theta Awareness

Goal:

- exit long-premium trades before time decay, not just after price damage

Rules to add:

- a stalled long-premium trade should not stay open just because the hard stop has not hit
- remaining DTE should matter more as expiration approaches
- near-expiration ATM exposure should be managed more aggressively

Design idea:

- when remaining DTE falls below a mode-specific threshold, tighten profit giveback and stop rules
- if a trade is flat or only slightly green while theta risk is rising, close it instead of hoping

Phase 5 implementation note:

- these DTE/theta exits must also remain options-only and paper-first until stock regression coverage passes

## Phase 6: Measure Everything in the Feedback Loop

Goal:

- make every strategy change observable

Required metrics:

- pass rate by Stage 2 vs Stage 4
- AI approval rate by call vs put
- fill rate by call vs put
- zero-contract rate by call vs put
- expectancy by call vs put
- exit reason distribution
- profit captured vs peak unrealized profit
- DTE-at-entry and DTE-at-exit distribution
- cancel rate by spread bucket

Success means we can answer:

- are we missing bearish opportunities?
- are puts being judged fairly?
- are profit targets too ambitious for actual swing behavior?
- are we letting theta erase edge?

## Implementation Order

Recommended order:

1. protect stock flow with regression tests
2. finalize trade-semantics contract
3. refine gate behavior
4. redesign AI prompts
5. redesign aggressive exits
6. redesign stable exits
7. extend feedback metrics
8. paper validate before any live promotion

Canonical step 1 for coding:

- semantics first, because exits should not be redesigned on top of ambiguous call/put execution semantics
- once semantics, gate directionality, and AI framing are locked, exit redesign becomes the highest-priority next coding step

## Testing Standard

Every phase must follow:

1. write or update the design note
2. add failing tests first
3. implement the smallest safe change
4. run targeted tests
5. get multiple-agent review
6. act on feedback
7. rerun tests
8. run paper or dry-run scenarios
9. only then commit and push

Required scenario coverage:

- bullish Stage 2 -> long call
- bearish Stage 4 -> long put
- bullish candidate rejected for good option reasons
- bearish candidate rejected for good option reasons
- profitable long option trims before full giveback
- stalled long option exits because of DTE/theta pressure
- stock profile regression unchanged
- trim skipped on stale quote or excessive spread
- partial-fill profit trim behavior is correct
- prompt snapshot remains stable for bullish and bearish options cases

## Per-Phase Validation Matrix

### Phase 1

- positive fixture:
  - Stage 2 candidate resolves to `LONG CALL`
- negative fixture:
  - Stage 4 candidate must not resolve to `SELL PUT`
- required assertion:
  - stock profile outputs unchanged

### Phase 2

- positive fixture:
  - bullish call candidate passes for bullish option reasons
- negative fixture:
  - bearish put candidate fails with explicit bearish reason code
- required assertion:
  - reason codes are stable and testable

### Phase 3

- positive fixture:
  - bearish long-put prompt includes trade expression and contract metadata
- negative fixture:
  - prompt snapshot test fails if call/put framing drifts
- required assertion:
  - structured AI output remains parseable

### Phase 4

- positive fixture:
  - profitable aggressive long option trims at the approved first threshold
- negative fixture:
  - no trim fires when quote freshness or liquidity prerequisites fail
- required assertion:
  - hard stops remain active after trim logic is added

### Phase 5

- positive fixture:
  - low-DTE stalled long option exits under theta-pressure logic
- negative fixture:
  - healthy high-DTE runner is not exited prematurely
- required assertion:
  - stock profile outputs unchanged

### Phase 6

- positive fixture:
  - feedback service records exit reason and profit-captured metrics
- negative fixture:
  - missing telemetry is surfaced explicitly instead of silently ignored
- required assertion:
  - call vs put metrics are separable

## Open Decisions For Review

These need review before implementation:

1. exact aggressive first-trim threshold:
   `+15%` vs `+20%`
2. whether stable mode should keep two trims or one trim plus tighter time exit
3. whether end-of-day de-risk should apply only to short-dated positions or all aggressive winners
4. whether DTE tightening should use absolute thresholds, entry-relative thresholds, or both

## Recommendation

The first high-value strategy redesign after the semantic cleanup should be the exit redesign, not a full entry rewrite.

Why:

- today's live pain was not just signal quality
- it was profit capture and option-specific management quality
- earlier and more disciplined long-premium exits are the highest-signal improvement with the lowest conceptual risk

The cleanest rollout path is:

1. finish locking semantics/gates/AI framing
2. redesign aggressive exit management
3. redesign stable exit management
4. measure the result in the feedback service
5. only then decide whether entries need a larger rewrite
