# Options Exit Backtest Specification

**Status:** Draft for review  
**Scope:** `trade_mode == "options"` research and simulation only  
**Non-negotiable:** no effect on live `stocks` flow

## Purpose

Define how this repo should compare competing options exit strategies with enough rigor to support real strategy decisions.

This document exists because:

- today's live session exposed weaknesses in exit behavior
- we want to compare a more swing-oriented exit ladder against a more daily-profit-oriented approach
- the current repo does not yet have the historical option quote data needed for a trustworthy options backtest

This spec focuses on:

1. what to compare
2. what data is required
3. what can and cannot be trusted
4. what to borrow from older code and public references
5. how to implement a realistic simulator in this repo later

## Core Conclusion Up Front

The repo is not yet data-ready for a trustworthy historical options exit backtest.

Why:

- the live Postgres `option_snapshots` table currently has `0` rows
- [data/historical.py](/Users/sirichaparala/Desktop/Trading-bot-2026/data/historical.py) still leaves historical options / IV backfill as `TODO`
- we do not currently have a real historical option quote store that can replay bids, asks, mids, spreads, DTE, and contract identity through time

So the simulator design can be defined now, but trustworthy win-rate claims require real historical option data first.

## External Guidance

The strongest backtesting lessons from current external references are:

1. compare exit criteria as deliberately as entry criteria
2. use realistic execution assumptions for options
3. measure more than win rate
4. parameterize DTE, delta, stop loss, profit target, and slippage

Key references:

- IBKR / ORATS on backtesting options strategies:
  https://www.interactivebrokers.com/campus/ibkr-quant-news/backtesting-180-million-options-strategies-insights-from-orats-latest-research/
- Alpaca on backtesting options trading strategies:
  https://alpaca.markets/learn/backtesting-your-options-trading-strategies
- Fidelity on managing options trades:
  https://www.fidelity.com/learning-center/trading-investing/trading/managing-options-trade
- Schwab on options Greeks / theta:
  https://www.schwab.com/options/options-greeks

Useful open-source references:

- options_backtester:
  https://github.com/lambdaclass/options_backtester
- OptionSuite:
  https://github.com/sirnfs/OptionSuite

## What We Found In The Old `tradingbot` Project

The old Desktop project at `/Users/sirichaparala/Desktop/tradingbot` contains useful backtest structure, especially:

- [`backtest.py`](/Users/sirichaparala/Desktop/tradingbot/backtest.py)
- [`backtestAggressive.py`](/Users/sirichaparala/Desktop/tradingbot/backtestAggressive.py)

What is useful there:

- event-loop structure for entries and exits
- explicit exit-reason recording
- time-stop, profit-target, stop-loss, and trailing-style logic
- performance summaries like win rate, profit factor, and exit-reason counts

What is not trustworthy enough to reuse as truth:

- synthetic option pricing from Black-Scholes approximations
- synthetic volatility assumptions instead of real historical option quotes
- implied option spreads derived from rules of thumb rather than recorded bid/ask history

Conclusion:

- we should borrow the simulator structure style
- we should not borrow the synthetic option-pricing assumptions as a basis for production strategy claims

## Simulation Goals

The simulator should answer:

1. Which exit framework produces better realized trade outcomes?
2. Which framework captures more of peak open profit?
3. Which framework produces more green days?
4. Which framework behaves better by ticker, DTE bucket, and regime?
5. Which framework creates fewer green-to-red reversals?

## Strategies To Compare

## Strategy A: Current Aggressive Ladder

Current near-term aggressive exit family:

- first trim at `+15%`
- second trim at `+35%`
- final full exit at `+100%`
- post-first-trim giveback exit
- tighter post-trim giveback when DTE is low
- existing loss stop, DTE floor, earnings exit, and max-hold rules remain in force

This should be treated as the current reference strategy.

## Strategy B: Daily-Profit Style Exit

This is the comparison strategy focused on realizing gains more consistently.

Recommended draft rules:

- `1 contract`
  - full exit at `+20%`
- `2 contracts`
  - exit `1` at `+15%`
  - manage the last `1` with a tighter giveback rule
- `3+ contracts`
  - first reduction at `+15%`
  - second reduction at `+25%` to `+30%`
  - smaller runner with tighter protection
- stronger de-risking as DTE compresses
- optional afternoon de-risk if the goal is daily realized profit

This strategy is not yet approved for implementation; it is the primary comparison candidate.

## Strategy C: Hybrid

Optional hybrid candidate:

- keep the current aggressive entry logic
- use the current first trim
- use the daily-profit style second trim and stronger runner protection

This is only worth simulating after A and B are clearly specified.

## Data Requirements

To run a realistic options backtest, each simulated contract path needs:

- underlying ticker
- timestamp
- expiry
- strike
- option type
- bid
- ask
- mid
- volume if available
- open interest if available
- delta if available
- DTE

Minimum realism requirement:

- bid/ask or a defensible execution proxy

Strongly preferred:

- actual bid/ask snapshots
- contract identity continuity through time
- timestamped option quotes aligned to underlying bars

Alpaca's options-backtesting guidance explicitly reinforces that realistic options backtests should include option-side fields such as bid/ask, last price, volume, open interest, strike, expiry, and contract selection filters:

- https://alpaca.markets/learn/backtesting-your-options-trading-strategies

## Required Datasets

### Required

- historical option quote data
- historical underlying bars

### Strongly preferred

- historical IV or implied-vol proxies
- delta snapshots or enough data to estimate delta buckets

### Nice to have

- earnings calendar
- market regime labels
- sector / index context

## Candidate Ticker Basket

Start with liquid, volatile names:

- `SPY`
- `QQQ`
- `NVDA`
- `TSLA`
- `AAPL`
- `MSFT`
- `AMD`
- `META`

Rationale:

- liquid options
- high participation
- enough movement to stress exit rules
- closer fit to the contracts we are likely to trade

## Entry Standard For Comparison

To isolate exit quality, entries must be fixed before comparing exits.

That means:

- same entry timestamp
- same contract identity
- same entry execution assumption
- same size

Only the exit logic should vary.

## Execution Assumptions

The ORATS / IBKR guidance is clear that options backtests need realistic execution assumptions.

Required assumptions:

- entry uses realistic executable price
- exit uses realistic executable price
- spreads are not ignored
- slippage is explicit

Recommended default:

- buy-to-open at or near ask-side executable logic
- sell-to-close at or near bid-side executable logic
- sensitivity analysis for:
  - optimistic
  - base
  - conservative slippage assumptions

## Metrics To Score

The simulator must report more than win rate.

Required metrics:

- win rate
- average return per trade
- median return per trade
- gross profit
- gross loss
- profit factor
- max drawdown
- average hold time
- median hold time
- total realized P&L
- percent of peak profit captured
- green-to-red reversal count
- realized daily P&L distribution
- trade count
- time in market

Breakdowns required:

- by strategy
- by ticker
- by call vs put
- by DTE bucket
- by regime if available
- by contract-count bucket

## Canonical Run Manifest

Every simulator run must emit a manifest so results are reproducible.

Required fields:

- `code_sha`
- `data_snapshot_id` or equivalent dataset version
- `config_hash`
- `timezone`
- `random_seed`
- `simulation_started_at`
- `strategy_variants`
- `ticker_universe`
- `date_range`
- `execution_assumption_profile`

Determinism rules:

- contract rows must be processed in deterministic sort order
- tie-break rules must be explicit
- equal-score candidate ordering must be stable
- repeated runs on the same code and dataset must produce identical outputs

## Special Metrics For Your Goal

Because the stated objective is daily profits, the simulator should also compute:

- fraction of days finishing green
- average realized profit on green days
- average giveback on days that were green intraday and finished red
- ratio of realized to peak intraday portfolio profit
- count of positions that were up materially but finished flat/red

These are just as important as raw win rate.

## Position-Size-Aware Exit Logic

The simulator must not treat all contract counts the same.

Rules:

- `1 contract`
  - compare only full-exit styles
- `2 contracts`
  - compare one-trim-plus-runner styles
- `3+ contracts`
  - compare layered scale-out styles

This matters because trim logic is structurally different for `1` contract versus `3` contracts.

## What We Can Simulate Now

Without historical option quotes, we can only do:

- toy simulations
- synthetic option-pricing experiments
- rule-shape comparisons

These can be useful for engineering dry-runs, but not for production strategy conclusions.

## What We Cannot Claim Yet

We cannot honestly claim:

- real historical win rate
- real historical expectancy
- real slippage-adjusted performance
- real DTE / spread sensitivity

until the historical option quote dataset exists.

## Recommended Implementation Architecture

When we build this, it should be a separate research path, not part of the live bot.

Recommended locations:

- `services/options_backtest/`
- `services/options_backtest/data_loader.py`
- `services/options_backtest/entry_replay.py`
- `services/options_backtest/exit_strategies.py`
- `services/options_backtest/simulator.py`
- `services/options_backtest/metrics.py`
- `scripts/run_options_backtest.py`

Hard rule:

- the backtest service must not affect live trading behavior
- no import path should let the live bot depend on historical simulation code
- the backtest package must not import live execution entrypoints like `scripts/run_paper.py`
- the backtest package must not depend on live orchestration in `engine/scan_cycle.py`

## Phased Build Plan

### Phase 1: Spec And Parameter Freeze

Deliverables:

- exact strategy definitions for A and B
- exact execution assumptions
- exact metric definitions

### Phase 2: Data Readiness

Deliverables:

- historical option quote source selected
- contract schema mapped into repo format
- quality checks for gaps and quote sanity
- source provenance documented for every dataset used

Accepted source classes:

- broker/provider historical options quotes
- licensed historical options datasets
- internally recorded option snapshots once history is sufficient

Not accepted as production-truth sources:

- synthetic Black-Scholes-only quote generation
- hand-tuned spread models without recorded quote history

### Phase 3: Replay Engine

Deliverables:

- fixed-entry replay path
- exit strategy pluggability
- result capture by trade

### Phase 4: Metrics Layer

Deliverables:

- strategy comparison table
- ticker / DTE / regime breakdowns
- daily-profit metrics

### Phase 5: Validation

Deliverables:

- sanity-check cases against hand-worked examples
- stable outputs under repeated runs
- documented assumptions and caveats

Required validation fixtures:

- `1` contract full-exit case
- `2` contract trim-plus-runner case
- `3+` contract layered-exit case
- low-DTE giveback case
- stale/missing quote rejection case
- bid/ask sensitivity case

## Validation Standard

Before trusting results:

1. hand-check a few trades manually
2. verify execution prices are realistic
3. verify DTE paths match the contract timeline
4. verify partial exits use valid contract counts
5. verify position-size-aware logic works for `1`, `2`, and `3+` contracts
6. verify repeated runs over the same dataset produce identical results
7. verify strategy metrics and daily-profit metrics reconcile to trade-level outputs
8. verify no lookahead bias is present in entry, DTE, or quote selection
9. verify quote coverage and missing/stale quote counts are reported explicitly

## Validation Gates

### Phase 1

- required output:
  - exact strategy parameter manifest for A and B
- failure condition:
  - ambiguous thresholds or execution assumptions remain

### Phase 2

- required output:
  - documented data source and schema map
  - quote coverage report
- failure condition:
  - missing provenance
  - missing quote coverage report

### Phase 3

- required output:
  - replay results for fixed fixtures with exact expected exits
- failure condition:
  - any fixture exit reason or quantity differs from expected output

### Phase 4

- required output:
  - canonical metrics table and canonical trade-level output schema
- failure condition:
  - summary metrics do not reconcile to trade-level outputs

### Phase 5

- required output:
  - repeated-run reproducibility proof
  - manual spot-check report
- failure condition:
  - same input produces different outputs
  - manual checks disagree with replay output

## Canonical Output Schema

Every run should produce at least:

- run manifest
- trade-level results
- summary metrics
- daily-profit metrics
- quote coverage metrics

Trade-level rows should include:

- strategy variant
- ticker
- option type
- strike
- expiry
- entry timestamp
- exit timestamp
- entry executable price
- exit executable price
- contracts
- exit reason
- realized P&L
- peak unrealized P&L
- percent of peak captured

## Acceptance Criteria

This backtest spec is only considered complete when:

- the compared strategies are defined exactly
- the data requirements are explicit
- the realism limits are explicit
- the metrics reflect both trade quality and daily-profit behavior
- the simulator architecture is separate from live trading

## Recommendation

Do not build conclusions from synthetic option pricing.

Use the old `tradingbot` backtests only as inspiration for:

- simulator structure
- exit-reason bookkeeping
- metrics formatting

But require real historical option quote data before claiming win rates.

That is the only credible path if we want to compare:

- the current aggressive ladder
- a daily-profit style exit framework

with production-level confidence.
