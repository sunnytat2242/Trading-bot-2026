# Trade Feedback Metrics Spec

## Purpose

Define the exact metrics the feedback service should compute so the strategy can
improve based on evidence instead of anecdotes.

This spec is intentionally split into:
- execution metrics
- strategy metrics
- risk metrics
- options-specific metrics
- review outputs

## Metric Design Principles

- distinguish signal quality from execution quality
- distinguish live fills from blocked or skipped opportunities
- prefer additive metrics over inferred narratives
- keep metrics comparable by mode, regime, ticker, and time bucket

## Core Entity Groups

### Trade Metrics

Derived from:
- `trades`
- `trade_legs`

### Order Metrics

Derived from:
- `order_attempts`

### Scan Metrics

Derived from:
- `scan_cycles`

### Reliability Metrics

Derived from:
- `service_heartbeats`
- `service_events`
- `position_reconciliations`

## Required Trade Metrics

### Outcome Metrics

- total trades
- open trades
- closed trades
- winners
- losers
- win rate
- gross profit
- gross loss
- net P&L
- average P&L
- median P&L
- expectancy

Expectancy formula:
- `(win_rate * avg_win) - (loss_rate * avg_loss_abs)`

### Hold Metrics

- average hold time
- median hold time
- hold time by winner
- hold time by loser
- hold time by exit reason

### Exit Metrics

- exits by stop type
- exits by profit target
- exits by manual/forced action
- P&L by exit reason

## Required Execution Metrics

### Fill Metrics

- submitted orders
- filled orders
- cancelled orders
- rejected orders
- fill rate
- cancel rate
- reject rate
- average time to fill

### Price Quality Metrics

- expected entry price vs actual entry price
- expected exit price vs actual exit price
- entry slippage
- exit slippage
- cumulative slippage cost

### Retry Metrics

For aggressive options:
- direct market fill rate
- passive first-try fill rate
- passive->market retry fill rate
- passive->market retry cancel rate

## Required Scan Funnel Metrics

- scan cycles run
- candidates priced
- Minervini pass count
- gate pass count
- AI evaluated count
- AI approved count
- macro pass count
- allocated count
- executed count

Derived conversion rates:
- priced -> setup pass
- setup pass -> gate pass
- gate pass -> AI approval
- AI approval -> allocation
- allocation -> execution

## Required Cancellation Metrics

Cancellation reasons must be grouped by:
- fill timeout
- illiquidity block
- execution error
- broker rejection
- manual cancel
- post-timeout retry failure

For each reason track:
- count
- percentage of submissions
- P&L opportunity estimate if available

## Options-Specific Metrics

### Contract Quality Metrics

- fill rate by spread bucket
- fill rate by delta bucket
- fill rate by DTE bucket
- fill rate by OI bucket
- fill rate by volume bucket

### Expectancy Metrics

- expectancy by delta bucket
- expectancy by DTE bucket
- expectancy by spread bucket
- expectancy by ticker
- expectancy by regime
- expectancy by options mode

### Position Economics

- premium at risk
- entry premium vs exit premium
- premium decay before exit
- realized move in underlying vs expected option outcome

## Regime Metrics

- trades by regime
- win rate by regime
- expectancy by regime
- cancel rate by regime
- fill rate by regime
- average slippage by regime

This is especially important for:
- `high_vol`
- `trending`
- `unknown`

## Ticker Quality Metrics

Per underlying:
- trade count
- fill rate
- cancel rate
- win rate
- expectancy
- average spread
- average slippage

This should identify names that are:
- attractive stock setups
- but poor option execution candidates

## Mode Metrics

Compare `aggressive` vs `stable` on:
- fill rate
- cancel rate
- win rate
- expectancy
- average slippage
- average hold time
- average spread at entry

## Reliability Metrics

- startup reconciliation mismatch count
- unsupported broker positions
- trading runtime restarts
- runtime error count
- order execution error count

These metrics matter because bad runtime quality can contaminate strategy evaluation.

## Review Outputs

### Daily Summary

Must answer:
- what filled
- what cancelled
- what lost
- what is open
- what looks abnormal

### Weekly Summary

Must answer:
- did expectancy improve or worsen
- where is edge strongest
- where are fills failing
- what should change next week

### Recommendation Format

Each recommendation should include:
- category
- observed problem
- supporting metrics
- proposed change
- expected benefit
- confidence level

## First Recommendation Categories

Priority order:
1. execution routing
2. spread and liquidity filters
3. contract selection by delta/DTE
4. exit behavior
5. regime participation
6. ticker allowlist/denylist

## First Three Experiments

### Experiment 1: Passive Retry Policy

Hypothesis:
- aggressive passive-limit entries improve fill rate with one retry as market

Success metrics:
- higher fill rate
- no unacceptable slippage jump

### Experiment 2: Spread Discipline

Hypothesis:
- reducing participation in wider-spread contracts improves expectancy

Success metrics:
- lower cancel rate
- better realized expectancy

### Experiment 3: Delta/DTE Calibration

Hypothesis:
- a tighter contract band improves payoff consistency

Success metrics:
- better expectancy
- fewer dead-money holds

## Acceptance Criteria

The feedback loop is useful when it can produce:
- one factual weekly scorecard
- one ranked list of problems
- one small set of controlled experiments
- one clear statement of what improved and what did not

