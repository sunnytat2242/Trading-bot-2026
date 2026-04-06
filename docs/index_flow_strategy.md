# Index Flow Strategy

**Status:** Current working model  
**Last updated:** 2026-04-05

## Purpose

This document explains how our index flow strategy combines:

- `UW flow`
- `GEX / gamma regime`
- `volume`
- `news / catalyst context`
- `price`

The strategy is designed for index products such as `SPY` and `QQQ`.

## Core Idea

Each input has a different job:

- `UW flow` tells us where the market is concentrated
- `GEX` tells us whether price is more likely to pin, chop, or expand
- `volume` tells us whether a move is being accepted
- `news` tells us whether there is a reason to trust directional follow-through
- `price` tells us when the trade is actually valid

In short:

> UW finds the level, GEX explains the behavior, news provides context, volume confirms participation, and price triggers the trade.

## Strategy Logic

### 1. UW Flow Builds The Interest Map

We do not treat Unusual Whales flow as a direct bullish or bearish order signal by default.

Instead, we use it to locate levels that matter.

The engine builds that map from:

- total premium
- call premium vs put premium
- volume
- open interest
- volume / OI ratio
- recency
- distance from spot
- concentration across repeated rows
- concentration across expirations
- off-hours contribution
- dark-pool contribution
- `SPX` / `SPXW` reinforcement for `SPY`

That produces two useful views:

- `InterestLevel`
  - a ranked strike or price level that looks important
- `SessionPositioningSnapshot`
  - a session-level view of bullish pressure, bearish pressure, or compression

The practical output is not:

- `buy call now`
- `buy put now`

The practical output is:

- `this level matters`
- `watch how price behaves around it`

## 2. GEX Classifies The Expected Behavior

Once we know which levels matter, we use gamma to decide how price is likely to behave around them.

Current regime framing:

- `negative gamma` -> `trend`
  - moves are more likely to expand once price escapes a level
- `positive gamma` near the wall -> `pin`
  - price is more likely to get pulled back toward the level
- `positive gamma` away from wall -> `range`
  - moves are less trustworthy as continuation
- `near flip` -> `unstable`
  - avoid trusting the first break too quickly

So the same UW level can mean very different things depending on GEX:

- heavy flow at a strike plus `negative gamma` can become a breakout or breakdown launch point
- heavy flow at a strike plus `positive gamma` can become a magnet or rejection area

## 3. Volume Confirms Whether The Break Is Real

Volume is what stops us from trading every touch of an important level.

The trigger layer looks for:

- recent bar volume expansion
- smoothed volume expansion across a short recent block
- enough participation to confirm that price is not just poking through the level

Conceptually:

- UW says the level matters
- price crosses the level
- volume tells us whether the move is being accepted

Without volume confirmation, the move is treated as weak or early.

## 4. News Provides Directional Trust, Not The Trigger

News and macro catalysts are part of the strategy because index moves often need a reason to travel.

We use news to answer questions like:

- is there a macro event helping this move continue?
- is the headline backdrop aligned with the direction?
- is this likely to be a real expansion day or just noise around a crowded level?

Important rule:

- `news does not trigger the trade by itself`

It changes how much trust we place in a move away from an important level.

Current implementation note:

- the live index engine already uses flow context and `market_tide` alignment
- the explicit `news` role is still mostly a strategy overlay, not a hard coded trigger gate

So news is part of the model, but price and volume still own the actual entry.

## 5. Price Is The Final Trigger

Price is the final decision-maker.

We only enter after regular-hours price confirms behavior around a mapped level.

Current timing rule:

- do not start index entries until `09:45 ET`
- let the first `15` minutes set the opening range and absorb the opening noise

Bullish example:

- UW shows an important resistance area
- gamma is `trend`
- price breaks above that level
- recent bars hold above it
- volume confirms participation
- result: `CALL`

Bearish example:

- UW shows an important support area
- gamma is `trend`
- price breaks below that level
- recent bars hold below it
- volume confirms participation
- result: `PUT`

This keeps the strategy from front-running flow data.

## 6. How The Inputs Work Together

The decision stack is:

1. `UW flow`: where is the important level?
2. `news / catalyst`: is there a reason for directional follow-through?
3. `GEX`: should we expect expansion, pinning, or instability?
4. `price`: did spot actually break or reject the level?
5. `volume`: is the move being accepted strongly enough to trade?

If those pieces disagree, we usually do nothing.

Examples:

- `strong UW level + positive gamma + repeated snap-back` -> likely no momentum trade
- `strong UW level + negative gamma + clean break + strong volume` -> valid continuation setup
- `strong UW level + mixed price + gamma near flip` -> likely unstable, wait or skip

Special case:

- if direction is uncertain and both call-side and put-side levels matter, we can still trade the break
- this is only allowed when volatility is high enough to support expansion
- in the current runtime, that means a `trend` gamma regime plus valid support and resistance references
- once price and volume confirm one side, we trade that side rather than guessing in advance

## 7. When We Usually Avoid Trades

We should usually stand down when:

- gamma is missing and the runtime is not configured to trade without it
- gamma says `pin`, `range`, or `unstable` and price is not escaping cleanly
- volume does not confirm the move
- price is already too far beyond the reference level
- the UW map is weak, stale, or heavily multileg/context-only
- news or macro context directly contradicts the move

## 8. Current Engine Mapping

This strategy already maps closely to the current index reaction engine:

- [snapshot_builder.py](/Users/sirichaparala/Desktop/Trading-bot-2026/engines/index_reaction/snapshot_builder.py)
  - turns UW flow into ranked levels, support zones, resistance zones, and session pressure
- [gamma_regime.py](/Users/sirichaparala/Desktop/Trading-bot-2026/engines/index_reaction/gamma_regime.py)
  - classifies `trend`, `pin`, `range`, and `unstable` regimes from GEX inputs
- [trigger_engine.py](/Users/sirichaparala/Desktop/Trading-bot-2026/engines/index_reaction/trigger_engine.py)
  - requires price confirmation, volume confirmation, and a valid gamma regime before entry
- [index_reaction_interest_map_strategy_20260404.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/index_reaction_interest_map_strategy_20260404.md)
  - earlier design note that established the interest-map framing

## Final Summary

Our index flow strategy is not "follow UW blindly."

It is:

- use `UW flow` to map important levels
- use `news` to understand whether there is a catalyst
- use `GEX` to understand how those levels may behave
- use `price + volume` to confirm the move in real time

That is the operating model: level first, behavior second, trigger last.
