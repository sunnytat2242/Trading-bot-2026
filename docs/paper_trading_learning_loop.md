# Paper Trading Learning Loop

## Goal

Use paper trading as an evidence engine for strategy improvement.

The purpose is not to react to every winning or losing trade. The purpose is to:

- separate setup quality from execution quality
- find the repeatable trade patterns that actually have edge
- identify weak setups before they reach live trading
- adjust strategy rules through small controlled experiments

This loop is advisory and human-driven. It must not auto-change the trading bot.

## What We Already Have

The repo already captures enough telemetry to start learning immediately.

### Existing inputs

- `trades` — entry, exit, P&L, regime, contract details
- `trade_legs` — exit legs and partials
- `order_attempts` — fills, cancellations, retries, reasons
- `scan_cycles` — funnel counts and scan-level outcomes
- `daily_state` — realized/unrealized P&L, PDT state, kill switch state
- `position_reconciliations` — broker-vs-DB truth checks
- `service_events` / `service_heartbeats` — reliability context
- `attribution_slippage` — expected vs actual fill quality

### Existing active feedback loops

- `risk.kill_switch` — blocks new entries after daily loss cap breach
- `execution.fill_tracker` — reduces size or halts on bad rolling slippage
- `risk.drawdown_tracker` — reduces size, pauses, or stops during drawdowns
- `risk.pdt_counter` — enables swing-only mode and caution rules
- `execution.reconciliation` — repairs broker/DB truth gaps

### Existing passive review tools

- `scripts/run_trade_feedback.py` — snapshot/report runner
- `services/trade_feedback/*` — summary metrics, anomaly detection, recommendations
- `monitoring.db_queries.get_reversal_performance()` — reversal vs normal comparison

## Current Limitation

The system can already tell us:

- whether trades made or lost money
- whether execution was clean or messy
- whether cancellations, slippage, or infra issues are elevated
- which tickers and regimes show up most often

It cannot yet reliably tell us:

- whether a trade was a real breakdown or an early fade
- whether the thesis failed or the timing failed
- whether the exit was good, late, or premature
- whether a setup family is improving after a rule change

That missing layer is the strategy learning layer.

## Design Principles

1. No strategy changes from a single trade.
2. Review setups in buckets, not anecdotes.
3. One hypothesis at a time.
4. Separate signal quality from fill quality.
5. Prefer weekly decisions over intraday emotional reactions.
6. Keep experiments reversible and documented.

## The Learning Loop

### Stage 1 — Collect

At the end of each day, collect:

- trade outcomes
- order/fill behavior
- scan funnel counts
- slippage state
- service/reconciliation anomalies

Primary sources:

- `scripts/run_trade_feedback.py --days 7`
- `trades`
- `order_attempts`
- `trade_legs`
- `attribution_slippage`

### Stage 2 — Classify

Every filled trade should receive a strategy-review label set.

This is the key missing step.

Recommended manual labels for Phase 1:

| Field | Purpose | Allowed values |
|---|---|---|
| `setup_family` | What type of trade was this? | `trend_continuation`, `early_trend`, `confirmed_breakdown`, `confirmed_breakout`, `reversal`, `event_driven`, `other` |
| `entry_confirmation` | How strong was entry confirmation? | `strong`, `medium`, `weak` |
| `direction_alignment` | Was the trade aligned with immediate tape? | `aligned`, `mixed`, `fighting_tape` |
| `thesis_confirmed_3bars` | Did the idea work soon after entry? | `true`, `false` |
| `execution_quality` | Was the fill process clean? | `clean`, `acceptable`, `poor` |
| `exit_quality` | Was the exit behavior correct? | `good_cut`, `premature_cut`, `late_cut`, `good_take_profit`, `unclear` |
| `dominant_failure` | If the trade was bad, what failed first? | `thesis_wrong`, `thesis_early`, `execution_friction`, `exit_logic`, `regime_mismatch`, `ticker_liquidity`, `infra_issue`, `none` |
| `lesson` | Human takeaway | free text |

The SPY put example would likely be labeled:

- `setup_family = early_trend`
- `entry_confirmation = weak`
- `direction_alignment = mixed`
- `dominant_failure = thesis_early` if the bearish move did not confirm quickly

### Stage 3 — Score

Once trades are labeled, compute results by bucket.

Minimum first-pass scorecards:

- expectancy by `setup_family`
- expectancy by `entry_confirmation`
- win rate by ticker
- fill rate / cancel rate by ticker
- slippage by ticker
- expectancy by regime
- reversal vs non-reversal performance
- exit-quality distribution by stop type / exit reason

These are the first questions the review should answer:

1. Which setup families make money?
2. Which setup families lose because they are early?
3. Which tickers are good ideas but bad option-execution names?
4. Which losses are strategy losses versus execution losses?
5. Which exit patterns improve expectancy?

### Stage 4 — Form One Hypothesis

A weekly review should produce at most one primary strategy hypothesis and one secondary observation.

Examples:

- `early_trend puts on index ETFs lose money unless thesis confirms within 2 bars`
- `XOM options are execution-poor despite decent trade ideas`
- `reversals only work in the first hour`
- `high-vol regime supports breakdown trades but hurts weak continuation entries`

### Stage 5 — Run One Controlled Experiment

Each strategy change should be treated as an experiment.

Experiment template:

- `name`
- `start_date`
- `hypothesis`
- `rule_before`
- `rule_after`
- `success_metric`
- `guardrail_metrics`
- `sample_target`
- `owner`
- `status`
- `decision`

Good success metrics:

- expectancy improvement
- smaller average loser
- lower max adverse excursion
- better thesis confirmation rate in first 3 bars

Good guardrails:

- fill rate does not collapse
- cancel rate does not spike
- slippage does not worsen materially
- trade count does not become too small to evaluate

### Stage 6 — Keep, Roll Back, or Continue

At the end of an experiment window:

- keep if outcome improved and guardrails held
- roll back if expectancy worsened or sample quality collapsed
- continue if the hypothesis is promising but still under-sampled

## Review Cadence

### Daily Review

Goal: capture context while it is still fresh.

Time budget:

- 10 to 15 minutes after market close

Checklist:

1. Run trade feedback snapshot.
2. Review all filled trades from the day.
3. Label each trade with the strategy-review fields.
4. Mark any infra or execution anomalies.
5. Write one short sentence: `What did today teach us?`

Daily output:

- updated labeled trade rows
- one daily lesson

### Weekly Review

Goal: decide whether to change anything.

Time budget:

- 45 to 60 minutes on Friday close or weekend

Checklist:

1. Review 2- to 4-week bucket performance.
2. Compare setup families, tickers, regimes, and reversal splits.
3. Separate strategy problems from fill problems.
4. Choose one experiment only.
5. Document why the change is justified.

Weekly output:

- one scorecard
- one hypothesis
- zero or one approved strategy experiment

### Monthly Review

Goal: prune clutter and promote stable findings.

Checklist:

1. Retire underlyings that remain execution-poor.
2. Promote stable high-expectancy buckets into preferred setups.
3. Review whether paper results are becoming consistent enough for stricter paper rules or small live pilots.

## Proposed New Artifacts

### 1. `trade_review_labels`

Purpose:

- persist the human interpretation layer missing from raw telemetry

Suggested fields:

- `review_id`
- `trade_id`
- `reviewed_at`
- `reviewer`
- `setup_family`
- `entry_confirmation`
- `direction_alignment`
- `thesis_confirmed_3bars`
- `execution_quality`
- `exit_quality`
- `dominant_failure`
- `lesson`
- `metadata JSONB`

Constraints:

- one primary review row per trade
- additive only
- no dependency from live execution path

### 2. `strategy_experiments`

This is already suggested elsewhere in the feedback architecture docs and should be used for controlled changes.

Suggested fields:

- `experiment_id`
- `name`
- `strategy_area`
- `start_date`
- `end_date`
- `hypothesis`
- `rule_before`
- `rule_after`
- `success_metric`
- `guardrails`
- `sample_target`
- `result`
- `approved_by`

### 3. `strategy_feedback_snapshots` enhancement

Current snapshots are useful, but they should eventually include:

- window start/end
- setup-family metrics
- confirmation-bucket metrics
- ticker quality metrics
- experiment context if an experiment is active

## Recommended Metrics By Phase

### Phase 1 — Use Existing Data + Manual Labels

No execution-path changes required.

Metrics:

- expectancy by setup family
- win rate by setup family
- expectancy by ticker
- fill rate / cancel rate by ticker
- slippage by ticker
- expectancy by regime
- reversal vs non-reversal
- losses by dominant failure

### Phase 2 — Add Better Strategy Context

Additive telemetry only.

Recommended additions:

- structured entry context in `fingerprint`
  - above/below day open
  - above/below prior close
  - above/below VWAP
  - last 1-bar and 2-bar tape state
- structured exit reason normalization
- contract quality snapshot at entry
  - spread bucket
  - delta bucket
  - DTE bucket
  - option volume / OI bucket

### Phase 3 — Attribution and Experiment Tracking

Metrics:

- expectancy before vs after experiment start
- bucket performance trend over time
- MAE / MFE if captured later
- thesis confirmation rate by setup family

## Decision Rules

To avoid overfitting paper results:

- do not change rules on fewer than 8 trades in a bucket
- prefer promotion decisions only after 15 to 20 trades or 3 consistent weekly reviews
- do not accept a rule change based on win rate alone
- require expectancy or average-loss improvement
- reject changes that improve P&L only by reducing trade count to near zero

## First Practical Version

The fastest useful version for this repo is:

1. keep the current read-only feedback service
2. add one label row per closed paper trade
3. review setup-family, ticker, regime, reversal, and execution splits weekly
4. choose one experiment at a time
5. document results in `strategy_experiments`

This gives a disciplined path from:

`paper trades -> labeled evidence -> hypothesis -> small rule change -> new paper evidence`

without putting analytics logic into the hot execution path.

## Immediate Next Step

Start with the last 2 weeks of paper trades and manually label each one using:

- `setup_family`
- `entry_confirmation`
- `direction_alignment`
- `thesis_confirmed_3bars`
- `execution_quality`
- `exit_quality`
- `dominant_failure`

That first labeled set will tell us whether the biggest issue is:

- weak setup selection
- early entries
- poor exits
- ticker-specific execution friction
- or infrastructure noise
