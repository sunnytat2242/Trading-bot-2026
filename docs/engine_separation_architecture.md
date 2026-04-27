# Engine Separation Architecture

**Branch:** `architecture/phased-production-hardening`  
**Status:** Proposed  
**Scope:** Planning only, no implementation

## Purpose

Define the target architecture for separating `stocks` and `options` into independent trading engines while preserving the current stock workflow during migration.

This document is the architecture reference for:

- engine boundaries
- shared vs engine-specific ownership
- runtime entrypoints
- scheduler and monitoring shape
- migration constraints

## Core Recommendation

Use a shared platform plus two independent engines:

- `stocks` engine
- `options` engine

Do not create two copies of the whole codebase.

The shared platform should continue to own infrastructure. Each engine should own its own trading decisions and orchestration.

## Why This Change Is Needed

The current runtime still behaves as one bot with mode switches. The most important coupling points are:

- `engine/scan_cycle.py`
- `scripts/run_paper.py`
- `strategy/signal_gate.py`
- `risk/position_sizer.py`
- `scripts/scheduler.py`
- `monitoring/service_health.py`

This creates four risks:

1. a change for options can leak into stocks through shared orchestration
2. one runtime can carry both stock and options failure modes
3. scheduler and monitoring still think in terms of one trading service
4. config ambiguity can select the wrong behavior at runtime

## Design Principles

1. `stocks` is the protected baseline during migration.
2. Engine identity must be explicit at startup.
3. Shared infrastructure stays shared.
4. Trading decisions become engine-owned, not mode-switched deep inside shared code.
5. Scheduler launches engines but does not contain trading logic.
6. Monitoring and heartbeats must be engine-aware.
7. Each migration phase must be independently shippable and reversible.

## Dependency Direction Rule

The architecture must obey a one-way dependency rule:

- shared platform modules must not import `engines/*`
- `engines/stocks/` must not import `engines/options/`
- `engines/options/` must not import `engines/stocks/`
- scheduler and bootstrap layers may depend on engine entrypoints
- engines may depend on shared platform modules

This rule is the main guard against drifting back into deep `trade_mode` branching.

## Target Runtime Shape

Recommended process model:

- one deployed runtime selects exactly one engine
- engine is fixed for the lifetime of the process
- stock and options can be deployed independently
- scheduler launches a specific engine instance
- logs, PID files, lock files, and heartbeats are separated by engine

Recommended entrypoints:

- `scripts/run_stocks.py`
- `scripts/run_options.py`

Optional bridge-phase alternative:

- one thin bootstrap script with mandatory `--engine stocks|options`

The important rule is that the engine is chosen once at startup, not inferred repeatedly in hot-path logic.

## Architecture Layers

### Shared Platform

Owns neutral infrastructure:

- config loading and validation
- DB access and schema
- broker adapters
- market data adapters
- event bus
- clock and session rules
- common domain models
- monitoring, Telegram, and reporting

Suggested modules:

- `config/`
- `core/`
- `db/`
- `data/`
- `monitoring/`

### Stocks Engine

Owns stock-specific trading behavior:

- stock candidate discovery
- stock signal building
- stock gate thresholds
- stock sizing policy
- stock execution orchestration
- stock monitoring cadence
- stock exit policy

Suggested package:

- `engines/stocks/`

### Options Engine

Owns options-specific trading behavior:

- underlying setup qualification for options
- options candidate ranking
- contract selection
- options gate thresholds
- options sizing policy
- options exit policy
- DTE-aware monitor cadence

Suggested package:

- `engines/options/`

## Shared vs Engine-Owned Responsibilities

Keep shared:

- `Bar`, `Trade`, `RiskState`, and similar neutral models
- DB pool and migrations
- broker connectivity and raw API adapters
- market clock and holiday/session logic
- monitoring transports
- global kill switch and drawdown primitives when they are truly common

Move to engines:

- scan orchestration
- signal construction
- threshold resolution
- contract-scoring rules
- asset-class-specific sizing
- asset-class-specific exit behavior
- monitor cadence rules

Do not leave these as scattered `trade_mode` branches inside shared runtime code long term.

## Scheduler And Monitoring Model

Scheduler should become a lifecycle tool only:

- choose engine
- launch engine
- supervise engine process
- expose operator status

Scheduler should not:

- make strategy decisions
- infer engine from mixed profile stacks
- merge stock and options health into one ambiguous status

Monitoring changes required at the architecture level:

- engine name in every heartbeat
- engine ID or instance ID in every heartbeat
- engine name in every scan summary
- engine ID or instance ID in every scan summary
- engine-specific log prefix
- engine-specific dry-run status
- engine name in alert payloads
- separate operator alerts when both engines are ever run in parallel

## Config Shape

Recommended high-level shape:

```yaml
deployment:
  engine: stocks | options
  mode: paper | live | dev
  broker: alpaca | ibkr
  instance_id: options-paper-1

profiles:
  - paper
  - alpaca
  - options

options:
  options_mode: aggressive | stable
```

Rules:

- `engine` is explicit
- `options_mode` only exists when `engine=options`
- mixed stock/options profile composition should fail validation

## Non-Goals

This architecture proposal does not imply:

- immediate multi-leg spread execution
- immediate broker split by asset class
- immediate schema redesign
- immediate ML system redesign
- immediate removal of all shared modules

## Decision Record

This architecture was shaped by:

- current repo coupling points
- internal planning docs already in the repo
- multi-agent review across architecture, safety, testing, and config
- outside project patterns such as QuantConnect LEAN, `options_portfolio_backtester`, and `thetagang`

## Related Docs

- [options_modes_rollout_plan.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/archive/old-rollout-plans/options_modes_rollout_plan.md)
- [options_modes_strategy_spec.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/options_modes_strategy_spec.md)
- [stock_parity_contract.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/stock_parity_contract.md)
- [engine_separation_migration_plan.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/archive/old-rollout-plans/engine_separation_migration_plan.md)
- [options_engine_target_spec.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/options_engine_target_spec.md)
