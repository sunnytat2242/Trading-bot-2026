# Index Reaction Iron Corridor Layer

**Status:** Paper-entry and intraday exit management enabled  
**Date:** 2026-04-13

## Purpose

Use the existing `index_reaction` snapshot engine to do two separate jobs:

- infer the likely intraday `SPX` path
- convert that path into an `iron corridor` candidate instead of a single-leg call/put idea

This layer is intentionally additive. It now supports paper-entry routing for
iron corridor structures generated from the `SPY` reaction map, while keeping
the existing breakout runtime intact for symbols that do not use the corridor
path.

## Working Model

The existing engine already gives us the inputs we need:

- `support_zones`
- `resistance_zones`
- `snapshot state`
- `pressure_score`
- `market_tide_bias`
- `gamma regime`

The corridor layer uses those to build:

- a projected lower bound
- a projected upper bound
- a directional bias: `bullish`, `bearish`, or `neutral`
- a confidence score

Then it selects short strikes outside that projected range and matches long
wings farther out to create a defined-risk iron corridor.

## How The Heuristic Works

### 1. Pick The Live References

From the current snapshot:

- nearest support at or below spot
- nearest resistance at or above spot

Those are the raw range anchors.

### 2. Score Direction

Directional skew comes from:

- `snapshot.state`
- `pressure_score`
- `market_tide_bias`
- `gamma.regime` plus spot vs flip level when gamma says `trend`

This does not force a breakout trade. It simply shifts the projected corridor.

### 3. Shape The Corridor

- `trend` gamma slightly widens the corridor
- `pin` / `range` gamma slightly tightens it
- `bullish` bias gives more upside room and a tighter downside buffer
- `bearish` bias does the opposite
- `neutral` keeps the corridor closer to the raw support/resistance map

### 4. Build The Structure

The planner then:

- finds the nearest short put strike at or below the projected lower bound
- finds the nearest short call strike at or above the projected upper bound
- adds long wings outside each short strike
- rejects the setup if the credit floor is not met

## Current Scope

Implemented in:

- [engines/index_reaction/corridor_engine.py](/Users/sirichaparala/Desktop/Trading-bot-2026/engines/index_reaction/corridor_engine.py)
- [tests/unit/test_index_reaction_corridor_engine.py](/Users/sirichaparala/Desktop/Trading-bot-2026/tests/unit/test_index_reaction_corridor_engine.py)

The new module currently provides:

- `explain_index_corridor_range(...)`
- `build_index_iron_corridor_plan(...)`
- `build_iron_corridor_candidate(...)`

The runtime now also:

- maps `SPY` corridor trades to an Alpaca-paper-compatible `SPY` options wrapper
- keeps the original `SPX` / `SPXW` planning path available for non-Alpaca routing
- places the 4 paper legs sequentially through the broker adapter
- manages open corridor positions each cycle using live option-chain marks
- closes positions on profit target, stop, or force-flat timing
- records candidate / risk / open-position artifacts in the zero-DTE tables
- blocks duplicate `SPY` entries when an open `SPX` / `SPXW` option position already exists

## Remaining Limitation

The runtime can now open and manage paper corridor positions, but the exit path
still uses leg-by-leg broker routing rather than an atomic multi-leg spread
order.

So the next step is to wire:

- broker-aware reconciliation for partially filled exit sequences
- stronger restart recovery around working exit orders
- optional broker-native spread routing where available

## Strict Range Premium Module

There is now also a separate strict range-premium path for `SPY` and `QQQ`.

Design goals:

- disabled by default
- paper-only by default
- evaluate only during confidently `range` sessions
- reject when gamma is missing, unstable, or not range-friendly
- reject when spot is too close to either edge of the qualified range
- reject when credit, liquidity, width, or max-loss quality is poor

This path is intentionally conservative:

- it only proposes or routes iron-condor-style structures
- it does not guess through `transition` or `trend`
- it returns `no trade` whenever the session is ambiguous

Implementation lives in:

- [engines/index_reaction/range_premium_engine.py](/Users/sirichaparala/Desktop/Trading-bot-2026/engines/index_reaction/range_premium_engine.py)
- [docs/index_range_premium_module_2026-04-21.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/index_range_premium_module_2026-04-21.md)

Important first-pass limitation:

- the strategy uses the existing corridor execution plumbing for paper-safe
  routing, so trade management still inherits the current corridor management
  path rather than a dedicated premium-selling exit engine
