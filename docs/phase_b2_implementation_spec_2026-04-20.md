# Phase B2 Implementation Spec - 2026-04-20

Status as of 2026-04-26: partially implemented.

Implemented in code:

- `engine/credit_spread_b2.py` contains the B2 environment decision and multi-strike spread selector.
- `tests/unit/test_credit_spread_b2_selector.py` covers environment blocking, ranking, and metadata persistence.

Not yet wired into the live scan path:

- `engine/scan_cycle.py` still calls the legacy `_fetch_credit_spread_contracts(...)` fast path before `_validate_credit_spread_entry(...)`.
- Treat this document as the active wiring checklist until `engine/scan_cycle.py` uses `select_credit_spread_contracts(...)`.

## Purpose

This document defines the implementation scope for Phase B2 of the spread-strategy
refactor.

Phase A already tightened spread entry quality.
Phase B1 already made spread execution opt-in by requiring explicit runtime
eligibility.

Phase B2 is the next step:

- replace generic spread short-leg selection
- add spread-specific environment checks
- make spread approval logic more independent from long-premium logic

This document exists so later work is unambiguous and attributable.

## Problem Statement

After Phase B1, the bot is safer, but the current spread engine still has two
fundamental weaknesses:

1. Spread short strikes are still inherited from the generic single-leg option selector.
2. Spread approval still lacks a true premium-selling environment model.

That means the runtime can now block obviously bad spread candidates, but it still
does not answer the deeper question well enough:

- "Which specific short strike and spread structure has positive premium-selling edge here?"

Phase B2 is the first phase that should answer that directly.

## B2 Goals

1. Stop borrowing short strikes from the long-option selector.
2. Introduce a spread-specific strike-ranking model.
3. Introduce spread-specific environment checks before strike ranking.
4. Preserve the B1 gate and metadata so we can attribute why a spread did or did not pass.
5. Keep the rollout narrow enough that exits, broader analytics, and family scaling stay out of scope.

## B2 Non-Goals

Phase B2 should not:

- retune exits
- widen spread frequency
- change long-option contract selection
- add full post-trade analytics or scorecards
- change the current EV/delta/credit floor safeguards from Phase A unless a bug is found
- replace the whole trade-expression layer

Those are separate concerns and should stay separate.

## Desired End State

After B2:

- a spread candidate must first pass B1 spread eligibility
- the runtime must then run spread-specific environment checks
- only then may it search for spread short strikes
- the short strike must be selected by a spread-specific ranking function
- the chosen strike pair must still pass Phase A validation before execution

Simple decision order:

1. Is a spread even allowed here?
2. Is this a premium-selling environment?
3. Which short strike has the best spread-specific geometry?
4. Does the chosen spread still pass all hard quality gates?
5. If yes, execute. If not, skip.

## Proposed Design

### 1. Add spread-specific environment evaluation

Add a new helper in [engine/scan_cycle.py](/Users/sirichaparala/Desktop/Trading-bot-2026/engine/scan_cycle.py), or split into a helper module if the file grows too large.

Suggested shape:

`_evaluate_credit_spread_environment(sig, snapshot_price, hv_20, days_to_earnings, ...)`

Return a structured decision similar to B1:

- `eligible`
- `status`
- `reason_codes`
- `block_reason`

First-pass B2 environment checks should be mechanical and interpretable:

- no event move classification
- no earnings proximity conflict
- acceptable IV/HV regime
- acceptable intraday move amplitude
- acceptable session regime for premium sale

This environment check should be independent from the long-option selector.

### 2. Replace generic short-leg selection

Current problem:

- `_fetch_credit_spread_contracts()` reuses `fetch_live_option_quote(...)` to select the short leg
- then it adds a fixed-width hedge

That is not a real spread selector.

B2 should replace this with a spread-specific selector, for example:

`_select_credit_spread_contracts(...)`

High-level behavior:

- fetch the full option chain for the target expiry / right
- consider multiple candidate short strikes
- filter by basic liquidity
- compute per-candidate spread metrics
- rank candidates
- select the best spread pair

### 3. Add spread-specific ranking inputs

Each candidate short strike should be scored using spread-specific criteria.

Minimum ranking inputs:

- short delta within preferred band
- credit-to-width ratio
- breakeven cushion
- distance from underlying
- liquidity quality
- expected-value estimate

Preferred later if available without too much complexity:

- support / resistance buffer
- expected-move distance
- IV regime quality

### 4. Keep fixed width for now

B2 should keep `credit_spread_width` fixed for the first iteration.

Reason:

- changing width and short-strike selection in one phase would make attribution harder

So B2 should improve:

- which short strike is chosen

but not yet:

- which width is chosen

### 5. Expand fingerprint metadata

B2 should add more diagnostic metadata so review/export can explain the actual spread choice.

Suggested new fingerprint fields:

- `spread_environment_status`
- `spread_environment_reason_codes`
- `spread_environment_block_reason`
- `spread_short_leg_candidates_considered`
- `spread_selected_short_strike`
- `spread_selected_short_delta`
- `spread_selected_credit_to_width`
- `spread_selected_breakeven_buffer_pct`
- `spread_selector_version`

These fields should make later review straightforward.

## File Plan

Primary files likely to change:

- [engine/scan_cycle.py](/Users/sirichaparala/Desktop/Trading-bot-2026/engine/scan_cycle.py)
- [tests/unit/test_credit_spread_scan_cycle.py](/Users/sirichaparala/Desktop/Trading-bot-2026/tests/unit/test_credit_spread_scan_cycle.py)
- [docs/current_strategy_deep_review_2026-04-20.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/current_strategy_deep_review_2026-04-20.md)
- [docs/strategy_improvement_backlog_2026-04-20.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/strategy_improvement_backlog_2026-04-20.md)

Possible optional split if the code becomes too crowded:

- new helper module under `engine/` for spread selection / environment evaluation

## Implementation Sequence

### Step 1

Add spread-environment evaluator and metadata only.

No strike-selection rewrite yet.

### Step 2

Refactor `_fetch_credit_spread_contracts()` into a spread-specific selector that:

- reads the chain directly
- ranks candidate short strikes
- returns the best spread pair

### Step 3

Write selected-strike metadata into the fingerprint.

### Step 4

Run existing Phase A validation on the selected spread.

### Step 5

Keep execution path unchanged after the spread pair is selected.

That reduces change surface.

## Test Plan

B2 should be considered incomplete without tests that prove:

1. Environment ineligible spread candidates are blocked before strike ranking.
2. Multiple candidate short strikes are considered.
3. The selector prefers the better strike by spread metrics instead of the generic option selector.
4. The chosen spread still passes existing hard gates.
5. A candidate can be skipped if no strike satisfies the ranking + validation requirements.

At minimum, add tests for:

- one chain with several short strikes where only one meets the target delta band
- one chain where the highest credit strike fails buffer and a safer strike is chosen
- one chain where all strikes fail and no spread executes
- one environment-block case where strike selection never runs

## Success Criteria

B2 is successful if:

- spread entries are still rarer than long-option entries
- selected spread strikes are explainable from logged metrics
- the runtime no longer depends on the single-leg selector for spread short strikes
- test coverage proves spread ranking is now strategy-specific

## Rollback Criteria

Rollback or pause B2 if:

- spread path becomes unstable at runtime
- the new selector introduces ambiguous or non-deterministic behavior
- tests become overly brittle because the selector is too complex
- B2 changes long-option behavior unexpectedly

## Hand-off To Later Phases

After B2, the next likely phases are:

- stricter separation of spread approval from long-premium approval
- measurement/reporting improvements
- only then, broader spread rollout decisions

B2 should be the point where the spread engine becomes technically distinct.
It does not need to become fully mature in one pass.
