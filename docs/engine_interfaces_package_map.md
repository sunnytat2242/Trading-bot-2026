# Engine Interfaces And Package Map

**Branch:** `architecture/phased-production-hardening`  
**Status:** Proposed  
**Scope:** Planning only, no implementation

## Purpose

Define the package map and interface boundaries for the future independent `stocks` and `options` engines.

This is the bridge between architecture planning and future implementation.

## Design Goal

The package layout should make the engine split obvious in code:

- shared platform below
- engine-specific orchestration above
- bootstrap and scheduler at the top

## Proposed Package Map

```text
config/
core/
data/
db/
execution/
monitoring/
risk/

engines/
  stocks/
    __init__.py
    entrypoint.py
    orchestrator.py
    setup_builder.py
    gate.py
    sizing.py
    exit_policy.py
    monitor.py
  options/
    __init__.py
    entrypoint.py
    orchestrator.py
    setup_classifier.py
    contract_selector.py
    gate.py
    sizing.py
    exit_policy.py
    monitor.py

scripts/
  run_stocks.py
  run_options.py
  scheduler.py
```

## Dependency Rule

The package graph must stay one-way:

- shared platform modules must not import `engines/*`
- `engines/stocks/*` must not import `engines/options/*`
- `engines/options/*` must not import `engines/stocks/*`
- `scripts/*` may import engine entrypoints
- engines may import shared platform modules

## Shared Platform Responsibilities

These stay shared unless there is a strong reason to split them later:

- `config/`
  - deployment config
  - engine identity
  - broker/session settings

- `core/`
  - domain models
  - event bus
  - clock/session helpers

- `db/`
  - pooled connections
  - migrations
  - persistence helpers

- `data/`
  - broker adapters
  - market data adapters
  - raw chain/quote/history fetchers

- `monitoring/`
  - Telegram transport
  - service health transport
  - reporting sinks

- `execution/`
  - low-level order placement and reconciliation primitives

- `risk/`
  - neutral shared primitives only
  - kill switch
  - drawdown state
  - portfolio cap primitives

## Engine Interfaces

### Common Runtime Contract

Each engine should expose one runtime entry contract:

```python
async def run_engine(*, allow_execution: bool = True) -> None:
    ...
```

And one identity contract:

```python
ENGINE_NAME = "stocks"  # or "options"
```

Optional helper:

```python
def build_engine_context() -> EngineContext:
    ...
```

## Suggested Shared Context Types

These can remain in `core/` or a neutral shared module:

```python
@dataclass
class EngineIdentity:
    engine_name: str
    instance_id: str
    mode: str
    broker: str


@dataclass
class EngineContext:
    identity: EngineIdentity
    allow_execution: bool
    logger: object
```

## Identity Ownership Rule

`engine_name` and `instance_id` must have one source of truth.

Recommended ownership:

- bootstrap/config layer generates or resolves engine identity
- scheduler passes that identity into the launched runtime
- engines consume identity but do not invent their own alternate values
- monitoring records propagate the same identity unchanged

This avoids one engine appearing under multiple operational identities.

## Stocks Engine Interface

Suggested surface:

```python
async def run_stock_engine(*, allow_execution: bool = True) -> None:
    ...
```

Owned responsibilities:

- candidate discovery
- stock signal build
- stock gate
- stock sizing
- stock execution intent build
- stock monitoring loop

The stock engine should not accept:

- `options_mode`
- option-chain dependencies
- DTE-specific exit overlays

## Options Engine Interface

Suggested surface:

```python
async def run_options_engine(
    *,
    options_mode: str,
    allow_execution: bool = True,
) -> None:
    ...
```

Owned responsibilities:

- underlying setup qualification
- options setup qualification
- contract selection
- options gate
- options sizing
- options execution intent build
- options monitoring loop

## Orchestrator Boundary

Each engine should own its own orchestrator.

The orchestrator should:

- run the engine’s decision ladder
- call shared services through narrow interfaces
- emit engine-aware monitoring state
- stop before execution when `allow_execution=False`

The orchestrator should not:

- decide which engine it is at runtime
- import the other engine

## Bootstrap Layer

The scripts layer should be thin:

- parse startup args or environment
- resolve engine identity
- initialize logging
- call the correct engine entrypoint

This is where any bridge-phase compatibility wrapper should live, not inside the engines.

## Mapping From Current Files

Likely future mapping:

- current [engine/scan_cycle.py](/Users/sirichaparala/Desktop/Trading-bot-2026/engine/scan_cycle.py)
  - split into engine orchestrators

- current [scripts/run_paper.py](/Users/sirichaparala/Desktop/Trading-bot-2026/scripts/run_paper.py)
  - reduced to bootstrap and bridge helpers only

- current [strategy/options_policy.py](/Users/sirichaparala/Desktop/Trading-bot-2026/strategy/options_policy.py)
  - remains options-owned and moves conceptually under options engine scope

## Acceptance Criteria For This Package Map

Future implementation is aligned only if:

- engine identity is explicit at bootstrap
- each engine has its own orchestrator
- shared platform stays import-clean
- stock flow does not depend on options engine types
- options engine does not depend on stock runtime branches

## Related Docs

- [engine_separation_architecture.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/engine_separation_architecture.md)
- [engine_separation_migration_plan.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/archive/old-rollout-plans/engine_separation_migration_plan.md)
- [stock_parity_contract.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/stock_parity_contract.md)
- [options_engine_target_spec.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/options_engine_target_spec.md)
