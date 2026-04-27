# Options Engine Target Specification

**Branch:** `architecture/phased-production-hardening`  
**Status:** Proposed  
**Scope:** Planning only, no implementation

## Purpose

Describe the target behavior and module ownership for the future independent `options` engine.

This document does not replace the current options-mode docs. It defines the longer-term engine boundary those mode docs should eventually live inside.

## Strategy Identity

Near-term target:

- directional long-premium swing trading
- `aggressive` and `stable` modes remain options-only modes inside the options engine

Longer-term roadmap:

- more options-native setup scoring
- more options-specific exits
- possible spread execution in a later phase

## Core Design Goal

The options engine should stop being “stock scan plus option wrapper” and become:

1. underlying setup qualification
2. options setup qualification
3. contract-quality selection
4. options-specific risk validation
5. options-specific sizing and trade management

## Engine Decision Ladder

### Step 0: Shared Preconditions

Still shared with the platform:

- DB ready
- broker/data path healthy
- kill switch clear
- account/risk state usable
- market session valid

### Step 1: Underlying Setup Qualification

Purpose:

- decide whether the stock offers a directional opportunity worth expressing with options

Near-term baseline:

- Stage 2 bullish
- Stage 4 bearish

Later improvements:

- breakout continuation
- pullback continuation
- extension detection
- event-risk exclusion overlays

### Step 2: Options Setup Qualification

Purpose:

- decide whether the directional thesis is suitable for long premium

Target inputs:

- IV or IV-rank context
- expected move vs thesis size
- liquidity quality
- event calendar impact
- premium affordability

This is the biggest gap between the current mixed runtime and the target options engine.

### Step 3: Contract Selection

Purpose:

- pick the best contract for the chosen mode

Inputs:

- DTE
- preferred DTE window
- delta range and target
- spread percentage and absolute spread
- strike distance from spot
- open interest
- daily volume

Modes:

- `aggressive` favors faster participation with wider acceptable bands
- `stable` is stricter on chain quality and confirmation

### Step 4: Entry Gate

Purpose:

- confirm the trade is acceptable after contract selection

Inputs:

- confirming indicators
- AI conviction
- macro filter
- portfolio constraints
- risk-state constraints

### Step 5: Position Sizing

Purpose:

- size the option trade with options-specific loss mechanics

Target characteristics:

- premium-aware stop logic
- spread-cost-aware sizing
- DTE-aware participation bias
- mode-aware participation control

### Step 6: Position Monitoring

Purpose:

- manage open option risk differently from stock risk

Target characteristics:

- DTE-aware polling cadence
- premium-decay awareness
- remaining-DTE exit floor
- earnings/event exit overlays
- options-specific stop/exit policy

## Recommended Module Ownership

Suggested engine package:

- `engines/options/`

Suggested internal modules:

- `orchestrator.py`
- `setup_classifier.py`
- `contract_selector.py`
- `gate.py`
- `sizing.py`
- `exit_policy.py`
- `monitor.py`

Shared platform dependencies:

- `config/`
- `core/`
- `db/`
- `data/`
- `monitoring/`

## Interface Expectations

The options engine should consume shared platform services and emit neutral domain events, but it should own its own decisions.

That means:

- use shared market data adapters, but not shared stock orchestration
- use shared execution plumbing, but not stock-specific route logic
- use shared monitoring transport, but emit engine-specific labels and summaries

## Relationship To Current Options-Mode Docs

Current docs remain valid as the bridge-phase plan:

- [options_modes_rollout_plan.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/archive/old-rollout-plans/options_modes_rollout_plan.md)
- [options_modes_strategy_spec.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/options_modes_strategy_spec.md)

This target spec adds the next architectural step:

- the options-mode logic should eventually live inside the independent options engine, not inside shared stock/options orchestration

## Non-Goals

This target spec does not require immediate:

- spread execution
- new ML architecture
- data-vendor replacement
- scheduler rewrite in the same phase

## Acceptance Standard For Future Implementation

The options engine is ready only when:

- it can run independently from the stock engine
- it has explicit engine-aware monitoring
- `aggressive` and `stable` remain options-only concerns
- stock parity remains intact
- the old mixed orchestration is no longer required for options runtime behavior

## Related Docs

- [engine_separation_architecture.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/engine_separation_architecture.md)
- [engine_separation_migration_plan.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/archive/old-rollout-plans/engine_separation_migration_plan.md)
- [stock_parity_contract.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/stock_parity_contract.md)
- [options_modes_strategy_spec.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/options_modes_strategy_spec.md)
