# Index Reaction Interest-Map Strategy

**Status:** Working design  
**Date:** 2026-04-04  
**Purpose:** Reframe the index engine so Unusual Whales flow, dark-pool context, and off-hours positioning are used to find important strikes and expirations, while direction comes from news, gamma, and regular-hours price behavior.

## Core Idea

Do not treat UW flow as a direct bullish or bearish signal by default.

Instead:

- `UW + dark pool + off-hours flow` tell us where the market cares
- `news / macro catalyst` tells us why price may move
- `gamma / GEX` tells us how price may behave around that area
- `regular-hours price action` tells us when to take the trade

This turns UW into an **interest map** instead of a forced directional trigger.

## Final Opinion

This is the strategy design worth pursuing.

The earlier version of the index engine tried to force UW rows into clean directional flow. That was too brittle for the data we actually have. The better design is to treat options flow and dark-pool context as a map of important levels, then let gamma and price behavior decide whether those levels are likely to pin, reject, or expand.

In one sentence:

> Build an index strategy that finds important strike/expiry levels from UW and dark-pool activity, uses news and gamma to classify expected behavior around those levels, and only takes calls or puts after regular-hours price confirmation.

## What We Are Trying To Find

We want strikes and expirations that look important because they show:

- large premium concentration
- repeated prints near the same strike
- repeated prints across nearby expirations
- high volume / open interest participation
- recent activity close to spot

The output is not:

- `buy call now`
- `buy put now`

The output is:

- `this strike / expiry zone matters`
- `watch how price behaves around it`

## New Strategy Framing

### Step 1: Build Interest Levels

From UW flow, dark-pool context, and off-hours positioning, rank strikes and expirations by importance.

Candidate inputs:

- total premium
- call premium
- put premium
- call/put balance
- volume
- open interest
- volume / OI ratio
- recency
- distance from spot
- concentration across multiple rows
- concentration across multiple expiries
- dark-pool print concentration
- off-hours and premarket reinforcement
- SPX/SPXW reinforcement for SPY levels

### Step 2: Classify Market Behavior Around The Level

Use news, gamma, and price context to decide what kind of level it is.

Possible interpretations:

- `pin candidate`
  - positive gamma
  - high positioning around one level
  - price keeps returning to that level

- `breakout candidate`
  - negative gamma
  - strong interest around one level
  - price escapes and holds away from it

- `unstable / no-trade candidate`
  - gamma near flip
  - mixed price behavior
  - failed breaks around the level

News does not create the trade by itself. It changes how much trust we place in a move away from an important level.

### Step 3: Trigger Trade Only On Price Confirmation

Trade only when regular-hours price confirms the expected behavior.

Examples:

- above important strike + negative gamma + hold above level -> `CALL`
- below important strike + negative gamma + hold below level -> `PUT`
- positive gamma + repeated rejection back into level -> likely no momentum trade

## What UW Should Mean In This Model

### Mixed Calls And Puts At One Strike

If price was `$80` and UW showed:

- `30M` calls at `80`
- `40M` puts at `80`
- same expiration

that should not automatically mean:

- bullish
- bearish

It should mean:

- `80` is important
- there is heavy positioning there
- that strike may act like a pin / battle / launch level depending on gamma and price

This is the core design shift:

- mixed call/put flow is still useful
- unclear open/close intent is still useful
- off-hours flow is still useful

as long as we use them for **importance**, not direct direction.

### Heavy Call Interest Above Spot

If price was `$80` and there is large call concentration at `85`:

- the level may matter if price starts approaching it
- if gamma is negative and price pushes through, it may become an acceleration level

### Heavy Put Interest Below Spot

If price was `$80` and there is large put concentration at `75`:

- that level may matter as downside support / break point
- if price loses nearby support and gamma is negative, the move through `75` may accelerate

## Simple Scenario Set

### Scenario A: Mixed ATM Interest, Negative Gamma

- price near `80`
- UW concentration at `80`
- calls and puts both large
- gamma negative
- price breaks above `80` and holds

Interpretation:

- `80` matters
- negative gamma means escape from the level can expand
- upside confirmation -> `CALL`

### Scenario B: Mixed ATM Interest, Positive Gamma

- price near `80`
- same strong concentration at `80`
- gamma positive
- price keeps snapping back toward `80`

Interpretation:

- level acts more like pin / magnet
- likely avoid momentum trade

### Scenario C: Upper Strike Interest, Negative Gamma

- price near `80`
- large call interest at `85`
- gamma negative
- price pushes through `83` and then `85`

Interpretation:

- `85` is an important trigger level
- break through the level can expand
- upside confirmation -> `CALL`

### Scenario D: Lower Strike Interest, Negative Gamma

- price near `80`
- large put interest at `75`
- gamma negative
- price loses `78` and starts moving into `75`

Interpretation:

- `75` is a downside acceleration level
- breakdown confirmation -> `PUT`

### Scenario E: Important Level, Unstable Gamma

- large UW interest at one strike
- gamma near flip
- repeated failed breaks

Interpretation:

- level matters
- but price behavior is unstable
- probably no trade until a clean escape happens

## Data We Should Use For Direction

Direction should come from a combination of:

- news / scheduled macro catalyst
- gamma regime
- distance to flip
- distance to nearest wall
- options volume
- options open interest
- call/put premium balance
- net options positioning features
- spot price relative to important strike
- price acceptance / rejection around the level
- intraday momentum / volume confirmation

## Session Rules

We should not throw away off-hours and premarket data completely.

Use two channels:

- `level-significance channel`
  - includes regular hours, premarket, and selected off-hours flow
  - off-hours gets heavier decay and lower confidence weight
  - purpose: discover important levels

- `trade-trigger channel`
  - regular hours only
  - purpose: decide if we actually buy a call or put

This preserves useful overnight context without letting weak off-hours execution become the trigger.

## SPY Context Rules

For `SPY`, do not treat `SPX` and `SPXW` as minor afterthoughts.

Use them as important context inputs for level discovery:

- `SPY` rows still matter directly
- `SPX/SPXW` rows can reinforce the same strike area
- `SPX/SPXW` should not automatically dominate every level
- but they should absolutely be allowed to raise the importance of a SPY-adjacent level

Simple rule:

- `SPY only` level = valid
- `SPY + SPX/SPXW` reinforced level = stronger
- `SPX/SPXW only` level = context candidate, promoted only if price is near it or if reinforcement is strong

## Data Objects

The runtime should eventually consume three simple objects:

### 1. Interest Level

Represents where the market seems to care.

Fields:

- symbol
- level_price
- strike
- expiry_bucket
- source mix (`SPY`, `QQQ`, `SPX`, `SPXW`, dark-pool)
- importance score
- total premium
- call premium
- put premium
- volume
- open interest
- recency
- distance from spot

### 2. Catalyst Context

Represents why the market may be ready to move.

Fields:

- event type (`CPI`, `jobs`, `FOMC`, `none`)
- event timing
- catalyst intensity (`high`, `medium`, `low`)
- catalyst direction (`bullish`, `bearish`, `neutral`, `unclear`)

### 3. Gamma Behavior Snapshot

Represents how price is likely to behave around the level.

Fields:

- `gex_sign`
- `gex_magnitude`
- `flip_level`
- `nearest_wall`
- `pin / expansion / unstable` classification
- distance to flip
- distance to wall

## Proposed Research Outputs

### 1. Interest Level Table

One row per symbol / strike / expiry group:

- symbol
- trade date
- strike
- expiry
- spot_at_flow
- total premium
- call premium
- put premium
- volume
- open interest
- volume / OI
- recency
- distance from spot
- importance score
- source mix
- off-hours contribution
- dark-pool contribution
- SPX/SPXW reinforcement

### 2. Level Behavior Table

One row per level per evaluation window:

- symbol
- strike
- expiry
- gamma regime
- flip distance
- wall distance
- price above / below / inside level
- breakout / rejection / pin outcome
- forward return
- MFE / MAE

### 3. Trigger Table

One row per actual strategy trigger:

- symbol
- date
- level used
- reason for trigger
- gamma regime
- price behavior at trigger
- option side chosen
- realized move

### 4. Catalyst Table

One row per session:

- symbol
- date
- catalyst type
- catalyst intensity
- catalyst direction
- gap context
- event window flag

## First Backtest Questions

1. Do high-importance levels predict meaningful price reactions at all?
2. Are reactions different in `negative gamma` vs `positive gamma`?
3. Are mixed call+put concentrations still useful as levels?
4. Are near-spot levels better than far OTM levels?
5. Are near expiries better than far expiries for intraday reaction?
6. Do off-hours-reinforced levels work better than regular-hours-only levels?
7. Do `SPY + SPX/SPXW` reinforced levels work better than `SPY`-only levels?
8. Do catalyst-aligned breaks work better than non-catalyst breaks?

## First Falsification Pass

Do not start with a complex formula-heavy engine.

Start with the simplest useful test:

1. Build a ranked list of important levels from:
   - premium concentration
   - recency
   - distance from spot
   - simple reinforcement across expiries and sources
2. Compare those levels to random levels.
3. Split results by:
   - gamma positive vs negative
   - catalyst day vs non-catalyst day
   - regular-hours-only reinforcement vs off-hours-reinforced
   - SPY-only vs SPY+SPX/SPXW reinforcement
4. Only if that shows real lift should we add a more detailed scoring formula.

## What We Are Not Doing

- We are not treating UW as a direct bullish/bearish oracle.
- We are not requiring every row to be clean opening ask-side flow.
- We are not using off-hours flow as an immediate trade trigger.
- We are not optimizing option wrappers before proving the underlying level logic.
