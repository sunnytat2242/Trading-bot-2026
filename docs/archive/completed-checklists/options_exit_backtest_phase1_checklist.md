# Options Exit Backtest Phase 1 Checklist

**Status:** Draft for review  
**Related docs:** [options_exit_backtest_spec.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/options_exit_backtest_spec.md), [options_strategy_improvement_plan.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/options_strategy_improvement_plan.md)

## Purpose

Turn the backtest specification into a concrete first implementation phase.

Phase 1 does **not** attempt a full historical options backtest yet.

Phase 1 only builds:

- separate backtest service scaffolding
- canonical run manifest
- canonical output schema
- fixed-fixture replay support
- two exact exit strategy definitions

It explicitly does **not** depend on live trading and does **not** modify live execution behavior.

Reference note:

- Alpaca's options backtesting guidance is consistent with this staged design: realistic historical option testing requires option-side quote fields and liquidity-aware contract handling, which is why Phase 1 stays fixture-driven until the data layer exists.
  https://alpaca.markets/learn/backtesting-your-options-trading-strategies

## Phase 1 Goal

Create a separate research-only simulation package that can replay hand-built or fixture-driven option trades deterministically, so the exit logic can be tested before real historical quote ingestion is added.

## Non-Negotiable Rules

- no behavior change in `trade_mode == "stocks"`
- no behavior change in live `trade_mode == "options"`
- no imports from `scripts/run_paper.py`
- no imports from `engine/scan_cycle.py`
- no simulator code in the live execution path
- live modules must not import `services/options_backtest/*`

## Deliverables

Phase 1 is complete only when all of these exist:

1. `services/options_backtest/`
2. `services/options_backtest/__init__.py`
3. `services/options_backtest/models.py`
4. `services/options_backtest/exit_strategies.py`
5. `services/options_backtest/simulator.py`
6. `services/options_backtest/metrics.py`
7. `scripts/run_options_backtest.py`
8. unit tests for fixed-fixture replay
9. a sample manifest + result output

## Exact Strategy Definitions Required In Phase 1

Phase 1 must freeze two exact exit policies:

### Strategy A: Current Aggressive Ladder

- `1 contract`
  - full exit at `+35%`
- `2+ contracts`
  - first trim at `+15%`
  - second trim at `+35%`
  - post-first-trim giveback exit at `10%` from peak premium
  - low-DTE post-first-trim giveback exit at `5%` from peak premium

### Strategy B: Daily-Profit Style

- `1 contract`
  - full exit at `+20%`
- `2 contracts`
  - exit `1` at `+15%`
  - full exit on the last `1` after `7%` giveback from peak premium
- `3+ contracts`
  - first reduction at `+15%`
  - second reduction at `+25%`
  - smaller runner with `7%` giveback from peak premium

Hard rule:

- these phase-1 definitions must be fixture-testable and must not depend on live market services

## Required Models

Phase 1 should introduce minimal simulation models:

- `BacktestQuote`
  - timestamp
  - bid
  - ask
  - mid
  - underlying_price
  - dte
- `BacktestPosition`
  - ticker
  - option_type
  - strike
  - expiry
  - entry_timestamp
  - entry_price
  - contracts
  - strategy_variant
- `BacktestExitEvent`
  - timestamp
  - reason
  - contracts_exited
  - exit_price
- `BacktestRunManifest`
  - `code_sha`
  - `data_snapshot_id`
  - `config_hash`
  - `timezone`
  - `random_seed`
  - `strategy_variants`

## Phase 1 Fixtures

Phase 1 must use deterministic fixtures instead of historical data.

Required fixture types:

1. `1 contract` steady winner
2. `1 contract` green-then-giveback case
3. `2 contracts` trim-plus-runner case
4. `3+ contracts` layered-exit case
5. low-DTE giveback case
6. quote gap / stale quote rejection case

Each fixture must contain:

- entry state
- a timestamped quote path
- expected exit events
- expected final realized P&L
- expected exit-reason enums

Required canonical stale/gap behavior:

- stale or gap fixtures resolve to `no_exit_due_to_missing_quote` unless the tested strategy explicitly defines a forced protective exit

## Required Output Schema

Every Phase 1 run should produce:

- run manifest JSON
- trade-level result rows
- summary metrics JSON

Trade-level results must include:

- strategy variant
- ticker
- contracts
- exit events
- final realized P&L
- peak unrealized P&L
- percent of peak captured

Deterministic ordering:

- trade rows sorted by:
  - `ticker`
  - `entry_timestamp`
  - `strategy_variant`
- same-timestamp exit events sorted by:
  - `event_timestamp`
  - `reason`
  - `contracts_exited`

## Metrics Required In Phase 1

Phase 1 only needs a minimal metric set:

- realized P&L
- win/loss
- hold time
- exit reason counts
- percent of peak captured

Phase 1 does **not** need:

- regime breakdowns
- ticker universe studies
- portfolio drawdown studies

Those belong to later phases after real historical data exists.

## Implementation Steps

### Step 1: Package Scaffolding

- create `services/options_backtest/`
- add minimal model definitions
- add empty but typed simulator and metrics modules

Acceptance:

- package imports cleanly
- no live modules are imported

### Step 2: Strategy Encoding

- encode Strategy A
- encode Strategy B
- keep strategies deterministic and pure

Acceptance:

- strategy functions accept only backtest models / plain data
- no DB access
- no broker access

### Step 3: Fixed-Fixture Replay

- implement replay over a synthetic quote path
- emit exit events deterministically

Acceptance:

- repeated runs over the same fixture are identical
- contract-count-aware exits behave correctly

### Step 4: Result Formatting

- emit manifest
- emit trade-level output
- emit summary metrics

Acceptance:

- output schema is stable
- summary metrics reconcile to trade-level output

### Step 5: CLI Runner

- add `scripts/run_options_backtest.py`
- support fixture-based runs only in Phase 1

Acceptance:

- one command runs the replay and writes the output

## Validation Gates

Phase 1 is only done if:

1. fixed fixtures produce exact expected exits
2. `1`, `2`, and `3+` contract behaviors differ correctly
3. low-DTE tightening behaves as specified
4. repeated runs are identical
5. manifest and outputs are deterministic
6. no simulator code leaks into live runtime imports
7. exit-reason enums match fixture expectations exactly
8. trade-row ordering matches canonical ordering exactly

## Out Of Scope

Phase 1 does not include:

- historical option quote ingestion
- real provider integrations
- regime-aware analytics
- portfolio-level backtesting
- automatic strategy selection
- live bot integration

## Recommendation

This is the right first implementation phase because it gives us:

- a clean research package
- deterministic exit-rule testing
- no dependency on missing historical option data
- no risk to live trading

Once Phase 1 is complete, the next phase should be historical quote ingestion and schema normalization, not more simulator complexity.
