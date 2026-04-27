# Index Reaction Engine Implementation Plan

**Status:** In progress  
**Scope:** Standalone SPY/QQQ runtime that reuses shared repo services without changing the main scan cycle

## Goal

Build a snapshot-driven index reaction engine for `SPY` and `QQQ` that:

- reuses shared data, normalization, execution, and risk modules
- runs through its own entrypoint and runtime loop
- does not change `engine/scan_cycle.py` or the existing options paper runtime

## Architecture Decision

Use a **parallel runtime, shared platform** model.

Keep shared:

- `services/unusual_whales_client.py`
- `services/uw_normalization.py`
- `strategy/whale_filter.py`
- `core/models.py`
- `engines/options/models.py`
- `execution/service.py`
- `risk/position_sizer.py`
- `db/`, `config/`, `monitoring/`, `core/clock.py`

Add new engine-owned code:

- `engines/index_reaction/models.py`
- `engines/index_reaction/snapshot_builder.py`
- `engines/index_reaction/gamma_regime.py`
- `engines/index_reaction/trigger_engine.py`
- `engines/index_reaction/runtime.py`
- `scripts/run_index_reaction.py`

## Why Not Reuse `scan_cycle.py`

The main scan cycle already owns mixed options workflow behavior, AI budgeting, gate sequencing, and candidate prioritization. Reusing that orchestration would increase disruption risk for existing options runtime behavior.

This engine should reuse shared services and domain models, but own its own orchestration.

## Data Contracts

### `SessionPositioningSnapshot`

Produced after-hours / premarket from Unusual Whales flow.

Fields:

- `symbol`
- `created_at`
- `valid_until`
- `state`
- `confidence`
- `pressure_score`
- `bullish_flow_score`
- `bearish_flow_score`
- `support_zones`
- `resistance_zones`
- `market_tide_bias`
- `expiration_profile`
- `source_flow_count`
- `source_rows_considered`
- `invalidation_reason`

### `GammaRegimeSnapshot`

Produced from external gamma/GEX provider adapter.

Fields:

- `symbol`
- `as_of`
- `flip_level`
- `price`
- `distance_from_flip_pct`
- `gex_sign`
- `gex_magnitude`
- `nearest_wall`
- `nearest_wall_distance_pct`
- `regime`
- `confidence`
- `provider`

### `IndexEntryDecision`

Produced intraday when price/volume confirms.

Fields:

- `symbol`
- `decision`
- `reason`
- `option_type`
- `reference_level`
- `snapshot_state`
- `gamma_regime`
- `confidence`

## Planned Reuse By Module

### `snapshot_builder.py`

Reuse:

- `normalize_uw_trade(...)`
- `classify_market_tide_bias(...)`
- `evaluate_primary_flow_signal(...)` where helpful for direction/freshness consistency

Own:

- score aggregation
- zone clustering
- snapshot classification

### `gamma_regime.py`

Own:

- provider interface
- regime classification

Do not embed provider-specific logic into runtime.

### `runtime.py`

Reuse:

- `settings`
- `market_clock`
- `execution_service`
- `calculate_position_size(...)`

Own:

- SPY/QQQ-only schedule
- artifact load/save
- trigger evaluation
- order handoff

## Phased Rollout

### Phase 1

Safe pure-logic slice:

- config section
- dataclasses
- snapshot builder
- unit tests

### Phase 2

Gamma overlay:

- provider interface
- regime classifier
- tests with fixtures

### Phase 3

Standalone runtime:

- entrypoint
- session artifact generation
- live monitoring loop
- execution handoff

### Phase 4

Ops hardening:

- monitoring labels
- Telegram summaries
- persistence/audit trail
- launchd/agent deployment
- gamma snapshot operator format

## Review Pass

### Duplication risk

Low for Phase 1 if we reuse UW fetch + normalization and keep orchestration separate.

### Disruption risk

Low for Phase 1 because no existing runtime paths are modified beyond additive config.

### Main open risk

Gamma/GEX provider contract is still the least-defined part of the design and should remain adapter-driven until the source is finalized.

## First Implementation Slice

This turn implements:

- additive `index_reaction` config
- `engines/index_reaction/` package scaffold
- snapshot models
- pure snapshot builder using existing UW normalization
- unit tests
- standalone runtime entrypoint
- file-backed gamma snapshot format
- launchd agent/plist support

## Deferred Until Next Slice

- scheduler-driven Telegram/reporting polish
- production gamma snapshot generation workflow
