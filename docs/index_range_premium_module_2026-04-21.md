# Index Range Premium Module

**Status:** First pass implemented  
**Date:** 2026-04-21

## Purpose

Add a strict, no-trade-first premium-selling path for:

- `SPY`
- `QQQ`

This module is meant for clearly range-bound sessions only. It does not replace
the existing directional breakout logic, and it does not loosen any existing
entry behavior.

## Design Rules

- disabled by default
- paper-only by default
- only evaluates during the existing `range` branch in the index runtime
- requires `compression` session positioning
- requires range-friendly gamma
- rejects ambiguous, low-confidence, late, low-credit, or low-liquidity setups

The module is intentionally conservative. If anything important is missing or
weak, it returns `no trade`.

## What It Uses

This first pass reuses existing code paths rather than introducing a separate
execution stack.

Reused inputs:

- session positioning snapshot
- range/trend regime classification
- gamma snapshot
- option chain fetch
- iron corridor plan builder
- iron corridor execution path

Main implementation:

- [engines/index_reaction/range_premium_engine.py](/Users/sirichaparala/Desktop/Trading-bot-2026/engines/index_reaction/range_premium_engine.py)

Runtime integration:

- [engines/index_reaction/runtime.py](/Users/sirichaparala/Desktop/Trading-bot-2026/engines/index_reaction/runtime.py)

## Evaluation Flow

### 1. Feature Gate

The module only evaluates when:

- `range_premium_enabled = true`
- symbol is in `range_premium_allowed_symbols`
- the runtime is already in the `range` session-regime branch

If not, the old runtime behavior continues.

### 2. Session Qualification

The module requires all of the following:

- `session_regime.regime == "range"`
- `positioning.state == "compression"`
- gamma is present
- gamma is not unstable
- gamma is range-friendly
- entry is not too late in the session

It then builds a deterministic expected range and rejects if:

- bounds are inconsistent
- range is too narrow
- range is too wide
- spot is too close to either boundary
- breakout risk is too high
- confidence is below the configured minimum

### 3. Structure Selection

This first pass only targets an iron-condor-style structure.

Implementation behavior:

- normalize option-chain snapshots into internal quote objects
- require short strikes outside the qualified range
- require minimum short-strike distance from spot
- require acceptable delta, spread width, bid/ask width, volume, and OI
- build a plan through the existing corridor planner
- build a candidate through the existing iron corridor candidate builder

Then reject if:

- credit is below minimum
- credit-to-width is too low
- spread width is too large
- max loss exceeds configured risk
- short strikes fall inside the expected range

### 4. Execution Mode

If a candidate qualifies:

- it logs a clear `Range premium trade ...` message
- if `range_premium_paper_only = true`, execution is forced into dry-run mode
- execution reuses the existing corridor execution plumbing

## Important First-Pass Limitations

### Execution

This feature still relies on the current corridor execution path, which uses
the existing multi-leg management flow already present in the index engine.
It is not a brand-new broker-native condor router.

### One-Sided Fallback

The config has an `allow_one_sided_credit_spread_fallback` field for future
work, but this first pass intentionally does not implement that path.

If a clean condor cannot be built, the module rejects the trade.

### Exit Logic

The feature adds configuration placeholders for:

- profit target
- stop-loss multiple
- force-exit time

These are recorded into candidate reason codes for traceability, but this first
pass still inherits the existing corridor position-management flow instead of a
fully separate premium-selling manager.

## Logging

The runtime now emits one of two high-level messages when this module is active:

- `Range premium rejected ...`
- `Range premium trade ...`

The log payload includes:

- range bounds
- confidence
- reject reason
- or structure details such as short strikes, credit, width, and paper-only mode

## Safety Defaults

Default settings are intentionally conservative:

- feature disabled
- paper-only
- positive/range gamma required
- strict confidence threshold
- strict distance from bounds
- strict liquidity and credit checks

## Tests

Focused tests were added for:

- clean range qualification
- trend rejection
- negative/unstable gamma rejection
- spot too close to edge rejection
- valid iron condor selection
- bad liquidity rejection
- config flag behavior
- runtime integration without changing existing breakout flow when disabled
