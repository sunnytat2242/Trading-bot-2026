# Strategy Improvement Backlog - 2026-04-20

## Purpose

This backlog converts the deep strategy review and third-party feedback into an
implementation plan.

Goals:

- improve win rate
- stop mechanically bad spread entries before they reach execution
- separate directional trading from premium-selling
- keep changes measurable and reversible

This plan is grounded in:

- [current_strategy_deep_review_2026-04-20.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/current_strategy_deep_review_2026-04-20.md)
- [phase_b2_implementation_spec_2026-04-20.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/phase_b2_implementation_spec_2026-04-20.md)

## Updated Strategy Thesis

The current directional engine and the current spread engine are not equally mature.

The directional engine is a real strategy family.
The spread engine is not.

Today, the system often does this:

- detect a directional breakout-style idea
- decide long premium is unattractive in current context
- convert the same directional idea into a credit spread

That blended design is the core problem.

Simple version:

- "not attractive to buy" does not mean "attractive to sell"
- weak conviction should lead to smaller size or no trade
- it should not lead to a high-delta short-premium trade

## Guiding Principles

1. Immediate safeguards should block obviously negative-EV spreads now.
2. Spread trading should not rely on directional fallback logic.
3. Spread usage should stay constrained until spread-family metrics prove edge.
4. Skip is a valid strategy outcome and should be used often.

## Priority Order

### P0: Immediate Safeguards

These are the fastest, highest-signal changes.

1. Add a spread EV hard gate.
2. Enforce a realistic short-delta cap.
3. Enforce a stronger minimum credit-to-width ratio.
4. Remove the chop-breakout spread shortcut entirely.
5. Add classifier coherence checks.
6. Add top-N ranking / opportunity-cost control.

### P1: Mandatory Architectural Refactor

These changes are required before spreads should be trusted again.

1. Detach spread discovery from the directional discovery pipeline.
2. Build a dedicated spread contract selector.
3. Build a spread-specific environment detector.
4. Split spread approval from long-option approval.

Reference:

- [phase_b2_implementation_spec_2026-04-20.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/phase_b2_implementation_spec_2026-04-20.md)

### Phase B1 Checkpoint

Phase B1 is the first architectural checkpoint inside `P1`.

Intent:

- make spreads opt-in instead of fallback
- require explicit spread-eligibility metadata before spread execution
- keep the change small enough that `B2` can focus only on strike selection and
  environment modeling

Phase B1 implementation scope:

1. Add an explicit spread-eligibility evaluator in `engine/scan_cycle.py`
2. Write spread-eligibility metadata into the signal fingerprint
3. Require spread eligibility before `_fetch_credit_spread_contracts()` can run
4. Keep spread execution blocked when eligibility fails

Phase B1 intentionally does not:

- replace short-leg selection
- add full IV-rank / expected-move spread modeling
- retune exits
- widen spread usage

### P2: Measurement Before Re-Enable

These changes decide whether spreads deserve wider use.

1. Measure spread results separately from long options.
2. Export richer spread review context.
3. Keep spread rollout behind an explicit flag until isolated metrics justify it.

### P3: Exit Tuning

Do this only after entry quality is materially better.

1. Revisit adverse expansion threshold.
2. Add DTE-aware spread exits only if simple threshold tuning is insufficient.

## Immediate Safeguards

## 1. Add EV Hard Gate For Credit Spreads

**Problem**

`NKTR` and `MXL` were not just weak spreads. Based on stored short-leg delta,
credit, and width, they appear negative EV at entry.

Current `_validate_credit_spread_entry()` does not explicitly reject spreads for
negative expectancy.

**Files**

- [engine/scan_cycle.py](/Users/sirichaparala/Desktop/Trading-bot-2026/engine/scan_cycle.py)

**Change**

Add a hard gate at spread validation time using a simple first-pass expectancy model:

- `ev = (1 - short_delta) * credit - short_delta * (width - credit)`

Reject if:

- `ev <= 0`

Preferably reject with a positive buffer rather than zero:

- example: require EV to exceed a minimum fraction of max loss

**Why**

This blocks mathematically poor spreads even if freshness or regime labeling is imperfect.

**Expected impact**

- blocks `NKTR`-class and `MXL`-class spreads mechanically
- reduces reliance on classifier quality alone

## 2. Cap Credit-Spread Short Delta At 0.30

**Problem**

Short deltas around `0.53` to `0.57` are not defensible for premium-selling.
They are effectively directional bets with capped upside.

**Files**

- [engine/scan_cycle.py](/Users/sirichaparala/Desktop/Trading-bot-2026/engine/scan_cycle.py)
- [config/settings.base.yaml](/Users/sirichaparala/Desktop/Trading-bot-2026/config/settings.base.yaml)

**Change**

Set a strict hard cap:

- `credit_spread_short_delta_max = 0.30`

No mechanical fast-path exception.

**Expected impact**

- prevents high-directionality spreads
- forces strike placement into more realistic premium-selling territory

## 3. Raise Minimum Credit-To-Width Ratio

**Problem**

`NKTR` entered at `0.40` credit on a `5.00`-wide spread.
That is `8%` of width and should never pass.

**Files**

- [engine/scan_cycle.py](/Users/sirichaparala/Desktop/Trading-bot-2026/engine/scan_cycle.py)
- [config/settings.base.yaml](/Users/sirichaparala/Desktop/Trading-bot-2026/config/settings.base.yaml)

**Change**

Set a stronger floor:

- minimum credit-to-width `>= 25%`

Treat this as a hard reject, not a soft warning.

**Expected impact**

- eliminates thin-credit / poor-payoff spreads
- improves reward-to-risk quality immediately

## 4. Delete The Chop-Breakout Credit-Spread Shortcut

**Problem**

`engine/trade_expression/selector.py` can still convert `EARLY_BREAKOUT` into a
credit spread when `_prefer_credit_spread_for_chop_breakout(signal)` returns true.

That path is exactly what produced `MXL` and `NKTR`.

**Files**

- [engine/trade_expression/selector.py](/Users/sirichaparala/Desktop/Trading-bot-2026/engine/trade_expression/selector.py)

**Change**

Delete `_prefer_credit_spread_for_chop_breakout(...)` and remove the fallback path.

Replace it with:

- skip
- or keep long-directional expression only if other rules justify it

**Expected impact**

- stops the worst current spread-conversion behavior at the source

## 5. Add Classifier Coherence Check

**Problem**

The system currently allows both:

- `entry_lane = fresh_breakout`
- `intraday_session_regime = chop`

to coexist without conflict handling.

That is a warning sign because a true breakout and a non-trending session regime
should not be trusted together automatically.

**Files**

- [engine/scan_cycle.py](/Users/sirichaparala/Desktop/Trading-bot-2026/engine/scan_cycle.py)
- [engine/trade_expression/classifier.py](/Users/sirichaparala/Desktop/Trading-bot-2026/engine/trade_expression/classifier.py)

**Change**

Add a coherence rule such as:

- breakout-style lane plus `chop` regime -> mark as `inconclusive`
- inconclusive -> skip unless a stronger override exists

**Expected impact**

- fewer low-edge directional and spread trades in contradictory states

## 6. Add Top-N Ranking / Opportunity-Cost Control

**Problem**

Marginal trades fired within seconds of each other suggest the scan cycle is not
ranking simultaneous opportunities hard enough.

**Files**

- [engine/scan_cycle.py](/Users/sirichaparala/Desktop/Trading-bot-2026/engine/scan_cycle.py)

**Change**

When multiple candidates survive a cycle:

- rank by estimated edge
- limit actual entries to top `N`
- prefer one best trade over multiple mediocre trades

**Expected impact**

- lower overtrading
- better average trade quality

## Mandatory Architectural Refactor

## 7. Detach Spread Discovery From Directional Discovery

**Problem**

Right now the spread path is coupled to directional breakout discovery.
That means spreads are often just directional ideas in a premium-selling wrapper.

**Files**

- [engine/scan_cycle.py](/Users/sirichaparala/Desktop/Trading-bot-2026/engine/scan_cycle.py)
- [engine/trade_expression/*](/Users/sirichaparala/Desktop/Trading-bot-2026/engine/trade_expression)

**Change**

Create a separate spread-eligibility pipeline with its own entry point.

Spread candidates should be discovered because they satisfy premium-selling criteria,
not because long premium looked unattractive.

**Expected impact**

- cleaner architecture
- better attribution
- less strategy contamination

**Phase B1 note**

The first implementation checkpoint is narrower than the full end-state:

- `selector.py` can still label certain setups as spread expressions
- but `scan_cycle.py` must independently decide whether that spread expression is
  actually eligible for execution

That makes spreads opt-in at runtime even before the full pipeline split is complete.

## 8. Replace Generic Short-Leg Selection For Spreads

**Problem**

`_fetch_credit_spread_contracts()` currently reuses the generic single-leg option
selector, then adds a fixed-width hedge.

That is sufficient reason by itself to treat the current spread engine as incomplete.

**Files**

- [engine/scan_cycle.py](/Users/sirichaparala/Desktop/Trading-bot-2026/engine/scan_cycle.py)

**Change**

Build a dedicated spread short-leg selector that ranks strikes by:

- target delta band
- credit-to-width
- breakeven cushion
- liquidity
- expected-move safety
- technical distance from support / resistance

**Expected impact**

- better strikes
- better payoff geometry
- fewer accidental directional bets

## 9. Build A Spread-Specific Environment Detector

**Problem**

A real premium-selling strategy needs its own environment model.
That is not the same thing as a breakout detector.

**Files**

- [engine/scan_cycle.py](/Users/sirichaparala/Desktop/Trading-bot-2026/engine/scan_cycle.py)
- new helper modules as needed

**Change**

Create spread-only preconditions such as:

- acceptable volatility regime
- acceptable IV rank or IV/HV relationship
- event-clear window
- range stability or technical support/resistance quality
- acceptable DTE band

If no true premium-selling setups exist, the system should allow zero spread trades.

**Expected impact**

- spreads become a real strategy family instead of a fallback

## 10. Split Spread Approval From Long-Premium Approval

**Problem**

Mechanical paper approval currently makes spread evidence noisier and more permissive
than it should be.

**Files**

- [engine/scan_cycle.py](/Users/sirichaparala/Desktop/Trading-bot-2026/engine/scan_cycle.py)
- [strategy/signal_gate.py](/Users/sirichaparala/Desktop/Trading-bot-2026/strategy/signal_gate.py)

**Change**

Keep long-premium mechanical approval if useful, but make spread approval stricter.

Example:

- long-premium mechanical approval
- spread mechanical approval

with separate gates and no silent spread fast-path for weak-quality candidates.

**Expected impact**

- cleaner paper evidence
- fewer permissive spread approvals

## Measurement Before Re-Enable

## 11. Treat Skip As A First-Class Outcome

**Problem**

The current design still tends to solve uncertainty by changing instrument type.

**Files**

- [engine/trade_expression/selector.py](/Users/sirichaparala/Desktop/Trading-bot-2026/engine/trade_expression/selector.py)
- [engine/trade_expression/models.py](/Users/sirichaparala/Desktop/Trading-bot-2026/engine/trade_expression/models.py)

**Change**

Use `skip` intentionally for:

- extended moves
- classifier contradictions
- weak confirmation in chop
- weak spread eligibility

**Expected impact**

- higher average trade quality
- lower forced trading

## 12. Measure Results By Expression Family

**Problem**

Blended review hides whether spreads have any isolated edge.

**Files**

- [scripts/export_to_review_agent.py](/Users/sirichaparala/Desktop/Trading-bot-2026/scripts/export_to_review_agent.py)
- reporting scripts as needed

**Change**

Track metrics separately for:

- `long_call`
- `long_put`
- `bull_put_spread`
- `bear_call_spread`

Core metrics:

- win rate
- expectancy
- average winner
- average loser
- max adverse excursion
- exit reason distribution

**Expected impact**

- credible spread review
- better go / no-go decisions on rollout

## 13. Add Better Spread Review Serialization

**Problem**

Net spread entry / exit rows can hide the actual quality of the trade.

**Files**

- [scripts/export_to_review_agent.py](/Users/sirichaparala/Desktop/Trading-bot-2026/scripts/export_to_review_agent.py)

**Change**

Add a normalized `spread_summary` block including:

- short strike
- long strike
- width
- net credit
- credit-to-width ratio
- breakeven
- short leg delta at entry
- EV estimate at entry
- exit debit
- realized P&L

**Expected impact**

- more reliable third-party review
- faster attribution of spread-quality failures

## 14. Re-Enable Spreads Only Behind A Flag

**Problem**

The current spread path should not be treated as production-ready.

**Files**

- [config/settings.base.yaml](/Users/sirichaparala/Desktop/Trading-bot-2026/config/settings.base.yaml)
- [engine/scan_cycle.py](/Users/sirichaparala/Desktop/Trading-bot-2026/engine/scan_cycle.py)

**Change**

Gate broader spread usage behind an explicit rollout flag and require:

- immediate safeguards completed
- spread metrics reviewed in isolation
- spread architecture detached from directional fallback

**Expected impact**

- safer rollout control
- clearer accountability for performance

## Exit Tuning

## 15. Tune Spread Exits Only After Entry Refactor

**Problem**

Exit tuning matters, but it is not the first-order root cause of weak win rate.

**Files**

- [engines/options/exits.py](/Users/sirichaparala/Desktop/Trading-bot-2026/engines/options/exits.py)
- [config/settings.base.yaml](/Users/sirichaparala/Desktop/Trading-bot-2026/config/settings.base.yaml)
- [config/config_changelog.json](/Users/sirichaparala/Desktop/Trading-bot-2026/config/config_changelog.json)

**Change**

After entry quality improves:

- retune `credit_spread_adverse_cost_multiple`
- add DTE-aware exits only if simple threshold tuning still exits too many correct spreads

**Expected impact**

- better attribution
- fewer false conclusions from mixed changes

## Recommended Implementation Sequence

### Phase A: stop the bleeding

1. Add EV hard gate
2. Cap short delta at `0.30`
3. Raise minimum credit-to-width to `25%`
4. Delete chop-breakout spread shortcut
5. Add classifier coherence skip

### Phase B: remove architectural coupling

1. B1: add explicit spread-eligibility gating and metadata in `scan_cycle.py`
2. B1: require spread eligibility before spread contract fetch / execution
3. B2: replace generic spread short-leg selection
4. B2: build spread-specific environment detector
5. B2: split spread approval from long-premium approval

### Phase C: prove edge before wider rollout

1. Treat skip as normal
2. Track family-separated metrics
3. Export richer spread review context
4. Re-enable broader spread usage only behind a flag

### Phase D: optimize only after quality improves

1. Revisit adverse expansion threshold
2. Add DTE-aware spread exits if still needed

## Recommended First Changes

If we only do five things first, do these:

1. Add the EV gate.
2. Cap spread short delta at `0.30`.
3. Raise minimum credit-to-width to `25%`.
4. Delete `_prefer_credit_spread_for_chop_breakout(...)`.
5. Add a breakout-plus-chop coherence skip.

These five changes are the shortest path to reducing structurally bad spread entries.

## Final Recommendation

Treat the current spread engine as experimental and architecturally incomplete.

The safest path to better win rate is:

- trust the more mature directional engine first
- stop using spreads as a fallback for weak directional setups
- require spreads to prove isolated edge before broader use
