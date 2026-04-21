# Current Strategy Deep Review - 2026-04-20

## Purpose

This document reviews the current live strategy as implemented in code, not as intended in theory.

Goals:

- trace how trades move through the current runtime
- map the April 20 trades to the actual code paths they followed
- identify the real strategy root causes behind recent losses
- assess whether the current spread-trading approach has fundamental design issues
- propose a grounded plan to improve win rate

This review is based on:

- current code in `engine/scan_cycle.py`, `strategy/signal_gate.py`,
  `engine/trade_expression/*`, `engines/options/exits.py`, and
  `execution/order_manager.py`
- resolved runtime config from `config/settings.yaml`
- trade rows stored in the database for `2026-04-20`

Related implementation specs:

- [phase_b2_implementation_spec_2026-04-20.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/phase_b2_implementation_spec_2026-04-20.md)

## Executive Conclusion

The strategy problem is deeper than a few bad thresholds.

The current system has one strong directional core:

- freshness gate
- directional thesis generation
- long-option execution

But credit spreads are not implemented as an independent strategy with their own edge model.
They are mostly an expression fallback layered on top of the main directional scan.

That creates a structural mismatch:

- the bot finds a directional breakout-style idea
- the trade-expression selector sometimes converts it into a credit spread
- the spread is then validated mechanically
- but the spread itself was not selected because a spread-specific thesis said it had edge

Simple version:

The code is good at finding directional ideas.
It is not yet good at deciding when a premium-selling spread is the right instrument.

That is the main strategic problem.

There is also a harder version of the same conclusion:

the current spread path is not just loosely tuned, it is often structurally backwards.

If long premium looks unattractive, the system should usually:

- reduce size
- wait for a better location
- or skip

It should not automatically move toward a high-delta short-premium structure.

## Current Runtime Strategy

### 1. Candidate discovery and freshness

The live options scan is centered in `engine/scan_cycle.py`.

Relevant behavior:

- candidates first need a directional thesis source such as Minervini
- then they pass through `_passes_freshness_gate()`
- freshness classifies entries like:
  - `fresh_breakout`
  - `gap_extension`
  - continuation exceptions

Important observation:

The freshness gate is directional and event-based.
It is primarily answering:

- "is this directional move fresh enough to trade?"

It is not answering:

- "is this a good premium-selling setup?"

That matters later.

### 2. Signal building

After freshness, `engine/scan_cycle.py` builds a `Signal` with a fingerprint that stores:

- `entry_lane`
- `setup_type`
- `bars_since_event`
- `entry_intraday_chg`
- `entry_volume_ratio`
- `intraday_session_regime`
- `hv_20`
- flow metadata

This fingerprint is the main state carried into later stages.

### 3. Trade-expression layer

If `settings.trade_expression.enabled` is on, the scan calls:

- `engine.trade_expression.selector.annotate_signal_with_trade_expression()`

The key logic is in `engine/trade_expression/selector.py`.

Current design:

- invalid setups can be rejected
- reversal-risk setups are rejected
- otherwise legacy directional expression is the default:
  - CALL thesis -> `long_call`
  - PUT thesis -> `long_put`

Credit spreads are selected when:

- setup is `LATE_STABLE`
- or setup is `EARLY_BREAKOUT` and `_prefer_credit_spread_for_chop_breakout(signal)` is true

That helper currently prefers a credit spread when:

- session regime is `chop`
- setup type is `impulse`
- absolute intraday change is very small

This is the core structural issue:

the spread decision is driven by setup state plus regime labeling, not by a dedicated
premium-selling model.

### 4. Signal gate

Signals then pass through `strategy/signal_gate.py`.

Important current behavior:

- Minervini and other checks run first
- ML confidence is skipped entirely when `mechanical_approval_mode` is active
- for options:
  - `rr_ratio` is deferred
  - `edge_threshold` is deferred

Resolved runtime settings on this system show:

- `paper_aggressive_mechanical_approval_enabled = True`
- `is_paper = True`
- `trade_mode = options`
- `options_mode = aggressive`

That means the current runtime is in mechanical paper approval mode.

Practical result:

- ML confidence is skipped for signal-gate approval
- option R/R and edge are not hard-blocks at signal-gate time

### 5. Mechanical paper options approval

In `engine/scan_cycle.py`, Step 5 behaves differently in mechanical mode.

For long options:

- there is still a live contract preflight
- then a mechanical approval verdict is created
- AI is bypassed

For credit spreads:

- there is a dedicated fast path
- once `expression_type` is `bull_put_spread` or `bear_call_spread`,
  the scan directly:
  - fetches spread contracts
  - runs `_validate_credit_spread_entry()`
  - sizes the spread
  - executes it

This is important:

credit spreads in the current runtime do not go through a separate AI or spread-thesis review.
They are fast-pathed once the expression layer chooses them.

### 6. Credit spread contract selection

The spread contract builder is `_fetch_credit_spread_contracts()` in `engine/scan_cycle.py`.

Current behavior:

- it fetches the short leg by reusing the normal live option quote selection logic
- for bull put spreads: short leg is a PUT selected by the generic option quote selector
- for bear call spreads: short leg is a CALL selected by the generic option quote selector
- the long leg is then chosen at a fixed configured width away

This means the short strike is not chosen by a dedicated spread optimizer.
It is inherited from the generic single-leg option selection path.

That is another structural weakness.

### 7. Credit spread validation

After contract selection, `_validate_credit_spread_entry()` checks:

- IV/HV ratio
- earnings proximity
- intraday velocity
- liquidity
- max short delta
- minimum credit-to-width ratio
- OTM requirement
- minimum breakeven buffer

This is a good safety layer.
But it is still a validation layer, not a true edge model.

### 8. Execution and exits

Entries:

- credit spreads are executed via `execution/order_manager.py`
- current code now uses broker multi-leg orders for spread entry and exit

Exits:

- credit spread exits live in `engines/options/exits.py`
- current spread exit rules are:
  - short-strike breach
  - take profit
  - adverse expansion
  - stop loss
  - low DTE

This is much better operationally than before, but still mostly rule-based and not context-aware.

## Trade Mapping: April 20

### Trade 36: MRVL

Stored state:

- `entry_lane = fresh_breakout`
- `setup_type = impulse`
- `bars_since_event = 0`
- `intraday_session_regime = chop`
- `thesis_source = minervini`
- `flow_primary_direction = bearish`
- `flow_primary_reason_code = flow_conflict_with_thesis`

Observed path:

- directional bullish setup
- long call expression was used

Assessment:

- this is a normal directional trade path
- the main issue is thesis inconsistency because flow conflicted with the bullish idea

### Trade 37: GS

Stored state:

- `entry_lane = fresh_breakout`
- `setup_type = impulse`
- `bars_since_event = 0`
- `intraday_session_regime = chop`
- `expression_type = long_call`
- `legacy_expression_type = long_call`

Observed path:

- fresh breakout
- no spread expression selected
- approved as a directional long call

Assessment:

- this is a low-edge directional breakout in chop
- not a spread problem

### Trade 38: GFS

Stored state:

- `signal_source = broker_reconcile`
- `regime = unknown`
- no rich expression metadata on the row

Observed path:

- this row does not look like a clean normal strategy entry
- it reflects the broken spread execution / reconciliation behavior seen earlier

Assessment:

- this was primarily an execution-integrity failure, not a spread-thesis failure

### Trade 39: SOXS

Stored state:

- `expression_type = bear_call_spread`
- `is_credit_spread = True`
- `credit_spread_short_strike = 20`
- `credit_spread_long_strike = 25`
- `credit_spread_net_credit = 0.73`
- `ml_confidence = 0.0`
- `regime = unknown`

Observed path:

- this trade does not have the same rich setup fingerprint as MXL/NKTR
- it looks like an older / thinner spread path
- because runtime config has mechanical approval enabled, zero ML confidence alone would not
  block it in the current environment

Assessment:

- this is partly a legacy consistency problem
- the realized loss on SOXS is mostly an exit-policy question now

### Trade 41: MXL

Stored state:

- `entry_lane = fresh_breakout`
- `setup_type = impulse`
- `bars_since_event = 0`
- `intraday_session_regime = chop`
- `expression_state = early_breakout`
- `expression_type = bull_put_spread`
- `legacy_expression_type = long_call`
- `is_credit_spread = True`
- `credit_spread_short_strike = 31`
- `credit_spread_long_strike = 26`
- `credit_spread_net_credit = 1.65`

Observed path:

- directional bullish breakout candidate
- trade-expression layer converted it from `long_call` to `bull_put_spread`
- because it was an early breakout in `chop`
- then the spread fast path executed it

Assessment:

- this is the purest example of the structural strategy problem
- the spread was not chosen because a spread model liked it
- it was chosen because the system disliked paying for a call in chop
- based on stored short-delta and payoff geometry, this also appears negative EV at entry

### Trade 42: NKTR

Stored state:

- `entry_lane = fresh_breakout`
- `setup_type = impulse`
- `bars_since_event = 0`
- `intraday_session_regime = chop`
- `expression_state = early_breakout`
- `expression_type = bull_put_spread`
- `legacy_expression_type = long_call`
- `is_credit_spread = True`
- `credit_spread_short_strike = 105`
- `credit_spread_long_strike = 100`
- `credit_spread_net_credit = 0.40`

Observed path:

- same path family as MXL
- early breakout in chop
- long call thesis converted to bull put spread
- spread then executed via fast path

Assessment:

- NKTR is the clearest root-cause trade
- it demonstrates that the system was willing to:
  - accept a directional breakout thesis
  - relabel it into a short-premium structure
  - do so on a thin credit
- based on stored short-delta and payoff geometry, this also appears negative EV at entry

This is exactly the class of trade the current design is weakest at.

## Root Cause Findings

### Finding 1: Credit spreads are an expression fallback, not a real strategy family

This is the most important finding.

Current design logic is effectively:

- breakout or directional setup is detected
- if certain context labels apply, use a credit spread instead of long premium

That is not the same as:

- identify a true premium-selling opportunity with independent edge

This is the core strategic flaw.

The third-party feedback sharpened this point correctly:

at current short-delta levels, these trades are often not really "premium selling."
They are directional bets wearing a premium-selling wrapper.

### Finding 2: The spread short strike is inherited from generic single-leg option selection

The short leg comes from the generic live option quote selector.
Then the long leg is placed at fixed width.

This means the spread is not being chosen by:

- target probability of profit
- support/resistance location
- expected move
- regime-specific theta edge

That is a fundamental weakness in spread construction.

### Finding 3: Mechanical paper mode weakens review quality for options

With current runtime settings:

- ML confidence is skipped in signal gate
- options R/R is deferred
- options edge threshold is deferred
- credit spreads can go down a fast path before any richer review

That does not guarantee bad trades.
But it does mean the paper runtime is intentionally permissive.

Important qualification:

today's paper-session evidence proves the current permissive gates are insufficient.
It does not, by itself, prove that every possible spread strategy would fail under
stricter gates and a separate spread pipeline.

### Finding 4: Spread validation is now better, but still not a spread edge model

The new spread validator is a strong safety improvement.
It fixes missing controls.

But it still answers:

- "is this spread acceptable?"

more than:

- "is this spread truly attractive relative to alternatives?"

That distinction matters for win rate.

### Finding 5: Exit policy is not the main strategy root cause

Exits mattered operationally and still need tuning.
But exits are not the main reason win rate is weak.

The main issue is still upstream:

- candidate quality
- expression selection
- spread construction

## Does the Current Spread Strategy Have Fundamental Issues?

Yes.

Not because credit spreads are inherently bad.
But because the current implementation uses them in a fundamentally weak way.

### Fundamental issue A: wrong problem being solved

Right now the spread logic often solves this problem:

- "I do not want to buy expensive long premium here"

instead of:

- "this underlying and this strike location offer positive expectancy for short premium"

That is backwards.

Stronger statement:

the current blended idea of "use spreads when long premium is unattractive" should be
treated as unsound and removed, not lightly tuned.

### Fundamental issue B: no dedicated spread thesis

A strong spread strategy normally needs its own logic around:

- move type
- event risk
- expected move
- short-strike probability
- volatility regime
- support / resistance
- time-to-expiry sensitivity

Current implementation only partially covers this.

### Fundamental issue C: breakout logic and credit spreads are naturally in tension

Breakout logic is fundamentally about expansion.
Credit spreads are fundamentally about collecting decay while avoiding too much expansion.

Those can coexist in some cases, but only with careful design.
In the current system, the connection is too loose and too mechanical.

There is also a classifier-coherence issue:

the system currently allows:

- breakout-style entry lane
- chop regime

to coexist without forced conflict resolution.

That contradiction should usually result in `skip`, not an instrument switch.

### Bottom line on spreads

The current spread strategy is not ready to be trusted as a major win-rate driver.

It should be treated as experimental until it proves isolated edge by expression family.

More direct version:

the current spread path should be considered architecturally incomplete until it is
detached from the directional fallback pipeline.

## What Should Improve Win Rate

### Phase 1: Separate directional strategy from spread strategy

Do this first.

Plan:

- stop treating credit spreads as the default alternative to long premium
- require spread-specific qualification before a spread expression is even eligible
- if spread-specific qualification is absent, fall back to:
  - smaller directional size
  - or no trade

Expected impact:

- fewer structurally bad spread entries
- cleaner strategy attribution

Immediate hard-gate additions should happen before this refactor completes:

- EV hard gate
- short-delta cap around `0.30`
- stronger minimum credit-to-width
- deletion of the chop-breakout spread shortcut
- classifier coherence skip

### Phase B1 checkpoint

The first architectural checkpoint should not try to finish the whole spread redesign.

It should do one narrower thing:

- require explicit spread eligibility at runtime before any credit-spread fast path
  can execute

That means:

- spread expression label alone is not enough
- `scan_cycle.py` must independently stamp spread eligibility metadata
- ineligible spread candidates should be blocked before contract fetch

This is the clean handoff between:

- Phase A: quality safeguards
- Phase B2: true spread-specific strike selection and environment modeling

The concrete B2 implementation scope is documented in:

- [phase_b2_implementation_spec_2026-04-20.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/phase_b2_implementation_spec_2026-04-20.md)

### Phase 2: Add a real spread-specific selection model

Before a spread can be entered, require explicit spread edge checks such as:

- move type must be acceptable for premium sale
- short strike must satisfy target max delta and buffer
- credit-to-width must be strong enough
- breakeven must be outside expected move or support/resistance zone
- trade should not be a same-day breakout conversion unless explicitly allowed

Expected impact:

- better spread quality
- lower tail-loss frequency

### Phase 3: Tighten expression logic

Current rule:

- early breakout in chop may become a credit spread

Recommended rule:

- early breakout in chop should usually:
  - size down
  - require extra confirmation
  - or be skipped

Do not automatically map "chop breakout" to "sell premium."

Expected impact:

- better instrument matching
- fewer MXL/NKTR-style trades

### Phase 4: Reduce mechanical permissiveness for spreads

Recommended changes:

- keep mechanical mode for paper if useful
- but do not let credit spreads bypass richer approval so easily
- require spreads to pass stricter non-ML hard gates than long options

Expected impact:

- spreads become harder to approve than long options, which is appropriate

### Phase 5: Tune exits only after entry quality improves

Exit tuning still matters.

Recommended order:

- first improve spread entry quality
- then tune `credit_spread_adverse_cost_multiple`
- only after that consider DTE-aware spread exits

Expected impact:

- avoids mistaking entry-quality problems for exit-quality problems

### Phase 6: Measure by expression family

Before enabling spreads broadly, track isolated metrics for:

- long calls
- long puts
- bull put spreads
- bear call spreads

Key metrics:

- win rate
- average winner / loser
- max adverse excursion
- realized expectancy
- time in trade
- exit reason distribution

Expected impact:

- evidence-based strategy decisions instead of blended outcome guessing

## Recommended Immediate Policy

If the goal is near-term win-rate improvement, the safest immediate policy is:

1. keep long directional options active
2. keep spread trading on a short leash
3. allow only the highest-quality spread setups, or temporarily disable new credit spreads
4. review spread results as their own family before scaling them back in

Simple version:

The current directional engine is more mature than the current spread engine.
Win rate will likely improve faster by tightening or pausing spreads than by trying to
optimize everything at once.

## Final Summary

The strategy does have a real root-cause problem:

- spreads are being used as a fallback expression for directional ideas
- not as a separately proven premium-selling strategy

That is the main design flaw.

The current fix path should be:

1. separate spread eligibility from directional eligibility
2. stop mapping weak breakout setups into short-premium structures by default
3. require a spread-specific edge model
4. measure spread performance as its own strategy family

Until then, spread trading should be treated as experimental, not core.
