# AI Trading Bot - Current Design Document

Session date: March 28, 2026
Last updated: March 28, 2026
Status: Current-state runtime design; options-first paper/live runtime active
Scope: Live architecture, operator workflow, boundaries, and source-of-truth pointers

## Document Intent

This file is a current-state design overview for the trading runtime that exists in this repository today.

It replaces the older mixed document that combined live behavior, aspirational phase plans, and session-by-session design notes in one place. That older format had become misleading because the repo is now materially more operational than the original plan.

Use this document to understand how the system is organized now.

When details matter operationally, trust these sources in this order:

1. Code and tests
2. `README.md`
3. Package-level `MODULE.md` files
4. This document

For historical plans and archived decision history, use `docs/README.md` and the dated or phase-oriented files under `docs/`.

## System Summary

The project is an intraday US options trading bot with:

- a canonical runtime in `scripts/run_paper.py`
- a service wrapper in `manage.sh`
- profile-based configuration in `config/`
- broker and market-data abstractions in `data/`
- option-focused scan and decision logic in `engine/`, `engines/`, and `strategy/`
- execution and reconciliation in `execution/`
- hard risk controls in `risk/`
- operator alerts and monitoring in `monitoring/`
- read-only analytics, review, and learning utilities in `monitoring/`, `learning/`, and `services/trade_feedback/`

The recommended default deployment is `paper + alpaca-options`.

That is a meaningful change from earlier documentation: the current repo is not best described as "IBKR-first with paper support later." Broker abstraction is part of the live design, and the default operator workflow is now Alpaca-paper-options unless a team member intentionally chooses an IBKR path.

## What Runs Today

The live path currently includes:

- multi-stage scan, gate, and approval flow
- EV-aware option contract ranking and veto logic
- spread-aware options entries and exits
- portfolio-level Greek and premium exposure checks
- intraday session regime classification with chop-aware size reduction
- same-bar bearish protection logic with a narrow mega-cap PUT override path
- near-miss rejection logging and enrichment
- trade feedback and profitability attribution reporting
- Telegram alerts, runtime health snapshots, and operator-facing review surfaces

The runtime is options-first. Stock-related paths still exist in the codebase, but they are not the main operating model documented here.

## Design Goals

1. Keep the live runtime safe by failing closed on missing or unsafe market, execution, or risk inputs.
2. Separate runtime behavior from configuration through validated, profile-based settings.
3. Support broker portability without rewriting scan, risk, or monitoring logic.
4. Make operator visibility first-class through logs, health checks, Telegram alerts, and dashboards.
5. Keep post-trade learning advisory only; the live strategy must not self-modify unattended.
6. Prioritize option economics and portfolio exposure controls over generic equity-only heuristics.

## Non-Goals

- This is not a generic multi-asset execution framework.
- This is not an unattended self-optimizing strategy platform.
- This document is not a changelog for every experiment under `scripts/`.
- Historical phase notes are preserved for context, but they are not the current operating spec.

## Current Runtime Footprint

### Canonical Entry Points

- `scripts/run_paper.py` - main trading runtime
- `manage.sh` - operator wrapper for runtime, logs, status, scheduler, and Telegram bot management
- `scripts/scheduler.py` - daily lifecycle orchestration
- `scripts/pre_market_prep.py` - pre-market briefing and readiness workflow

### Current Deployment Assumptions

- Default active manifest: `paper + alpaca-options`
- PostgreSQL is required from day one; there is no SQLite local-dev source of truth
- Telegram alerts are optional but are a first-class operator surface
- Anthropic, Finnhub, and Polygon are supplemental capabilities, not the only way the bot functions
- IBKR remains supported but is not required for the default runtime profile

## Architecture Overview

### 1. Configuration Layer

Primary files:

- `config/settings.py`
- `config/settings.yaml`
- `config/settings.base.yaml`
- `config/settings.paper.yaml`
- `config/settings.live.yaml`
- `config/settings.alpaca-options.yaml`
- `config/settings.alpaca-stocks.yaml`

`config/settings.py` is the configuration loader and runtime validation layer. It supports:

- a legacy flat config shape when needed
- profile composition using `settings.base.yaml` plus one or more active profiles
- optional manifest overrides in `config/settings.yaml`
- environment overrides through `TRADING_BOT_PROFILE` and `TRADING_BOT_EXTRA_PROFILES`
- `${VAR}` expansion from `config/secrets.env` or OS environment variables
- typed access through Pydantic models

Design intent:

- config should be composable and reviewable
- invalid runtime settings should fail at startup, not mid-session
- operational profile changes should not require code edits

### 2. Broker And Data Layer

Primary packages and files:

- `data/brokers/`
- `data/execution/`
- `data/market/`
- `data/alpaca_connector.py`
- `data/ibkr_connector.py`
- `data/corporate_actions.py`
- `data/historical.py`
- `data/finnhub_client.py`

This layer abstracts broker and market-data access so the trading runtime can reason in terms of positions, bars, option quotes, and account state rather than vendor-specific APIs.

Key design points:

- execution broker selection happens through the broker factory in `data.execution`
- the live runtime can operate under Alpaca or IBKR-backed workflows
- supplemental data providers exist for events, news, or enrichment tasks
- corporate-action handling exists so stored data remains usable after splits or dividends
- historical and enrichment utilities live in the same broader layer, but they are not all equally on the live critical path

### 3. Scan And Decision Layer

Primary packages and files:

- `engine/scan_cycle.py`
- `engine/intraday_session_regime.py`
- `engine/near_miss.py`
- `engine/mega_cap_override_tracker.py`
- `engines/options/`
- `strategy/regime_classifier.py`
- `strategy/signal_gate.py`
- `strategy/macro_filter.py`
- `strategy/options_policy.py`
- `strategy/ai_verdict.py`
- `strategy/portfolio_constructor.py`

`engine/scan_cycle.py` is the main orchestration point for intraday candidate evaluation.

The decision stack is intentionally layered:

1. gather bars, quotes, and candidate context
2. classify regime and session state
3. apply signal-quality and macro filters
4. evaluate option contract economics
5. apply portfolio-risk and premium-cap checks
6. pass surviving candidates through allocation and execution intent building

Supporting design choices:

- option economics are evaluated before the runtime commits capital
- same-bar bearish protections and mega-cap override tracking are explicit, not implicit
- near-miss logging is retained for later review rather than discarded
- intraday regime currently informs sizing more than signal eligibility
- AI verdict handling exists in the strategy layer, but the runtime is still designed to be understandable through deterministic gates and stored telemetry

### 4. Execution Layer

Primary files:

- `execution/order_manager.py`
- `execution/stop_manager.py`
- `execution/pyramid_manager.py`
- `execution/fill_tracker.py`
- `execution/reconciliation.py`
- `execution/position_truth.py`
- `execution/service.py`

Responsibilities:

- place broker-backed entries and exits
- enforce spread-aware routing rules for options
- track fills and order attempts
- manage stop logic and staged exits
- reconcile broker positions against database state
- expose normalized position truth for operator tools

Execution design principles:

- risk exits must be able to override normal trade-management preferences
- fill and order-attempt telemetry should survive beyond the live session
- broker-vs-DB drift should be visible, not silently ignored

### 5. Risk Layer

Primary files:

- `risk/kill_switch.py`
- `risk/pdt_counter.py`
- `risk/drawdown_tracker.py`
- `risk/portfolio_risk.py`
- `risk/position_sizer.py`

The risk layer is designed to overrule strategy preference when necessary.

Current responsibilities include:

- daily loss-cap enforcement
- PDT tracking and persistence
- drawdown-based size reduction and escalation
- sector, correlation, beta, and option-book exposure checks
- position sizing based on available risk budget

Design principle:

- if strategy and risk disagree, risk wins

### 6. Monitoring And Operator Layer

Primary files:

- `monitoring/telegram_alerts.py`
- `monitoring/service_health.py`
- `monitoring/reporting.py`
- `monitoring/db_queries.py`
- `monitoring/dashboard.py`
- `monitoring/dashboard_position_truth.py`
- `monitoring/weekly_report.py`
- `scripts/monitor_agent.py`

This layer exists so operators can understand what the bot is doing without manually stitching together logs and SQL queries.

Current operator surfaces include:

- startup and shutdown notifications
- scan summaries
- fill and trade-error alerts
- periodic position heartbeat messages
- end-of-day summaries
- dashboard views for health, trades, and position truth
- report helpers for weekly summaries and operator snapshots

Some monitoring surfaces are still more complete than others. In particular, deeper attribution and some review-oriented utilities remain narrower than the core alerting path.

### 7. Persistence And Durable State

Primary files:

- `db/connection.py`
- `db/schema.sql`
- `app/runtime_state.py`
- `app/service_lock.py`

Persistence design:

- PostgreSQL is the primary system of record
- `asyncpg` is used for the shared async pool
- runtime state is durable across restarts where appropriate
- instance locks prevent multiple live runtimes from managing the same session accidentally

Persisted categories include:

- bars and option snapshots
- instruments and corporate actions
- trades and trade legs
- daily risk state and PDT tracking
- system logs and monitoring summaries
- attribution and review-support tables

The repo also stores local artifacts under `logs/` and `data/learning_reviews/`, but those are support outputs, not the canonical execution-state backend.

### 8. Learning, Review, And Feedback Layer

Primary files and packages:

- `learning/`
- `engine/near_miss.py`
- `engine/mega_cap_override_tracker.py`
- `services/trade_feedback/`
- `scripts/run_trade_feedback.py`
- `scripts/enrich_near_miss_report.py`
- `scripts/enrich_mega_cap_override_report.py`
- `scripts/run_trade_review_scorecard.py`

This layer is intentionally read-only with respect to live trading behavior.

Its role is to:

- export structured review artifacts
- enrich rejection and override logs with forward-looking context
- summarize trade quality and operational anomalies
- produce recommendations that humans can review

Important design boundary:

- learning outputs may inform future tuning, but they do not automatically rewrite live settings or strategy behavior
- human review is required before any change based on these outputs

### Research-Only Pattern Mining

One reasonable extension for the review layer is agglomerative clustering over rejected trades, near-miss rows, override outcomes, and post-trade feedback artifacts.

Why it fits this repo:

- the review workflow already groups outcomes by ticker, regime, reason, and setup family
- hierarchical clustering is easier to inspect than a black-box latent representation
- operators can review cluster-level failure patterns before changing live thresholds

Intended use if added later:

- group similar failure cases such as bearish ETF rejects, wide-spread contracts, or regime-mismatch trades
- surface recurring clusters for human review
- support paper-only analysis and parameter-tuning discussions

Current status:

- not part of the live trading path
- not a source of autonomous strategy changes
- should remain an offline analytics tool unless explicitly promoted through code, tests, and operator review

## End-To-End Runtime Flow

### Startup

`scripts/run_paper.py` currently follows this high-level startup sequence:

1. load config
2. initialize and verify the database
3. verify options-only mode assumptions
4. connect to the configured broker
5. restore persisted state such as PDT and risk context
6. start the corporate-action pipeline
7. start monitoring loops
8. enter the main loop

Supporting process guards include:

- process-level logging bootstrap
- runtime-state writes for operator visibility
- instance lock acquisition

### Intraday Loop

The current runtime cadence is:

- pre-market snapshot scan path before normal trading
- no new entries during the first 30 minutes after open
- main scan cycle every 15 minutes
- continuous monitor loop for exits while positions exist
- no new entries during the last 15 minutes before close

Within each scan cycle, the bot:

1. gathers fresh market and option context
2. classifies regime and session state
3. filters candidates through strategy and macro gates
4. checks option economics and portfolio constraints
5. builds execution intents for approved names
6. routes eligible orders through the execution layer
7. records telemetry for monitoring and later review

### Exit And Protection Paths

While positions are open, the runtime continues to:

- monitor stop and trend-reversal conditions
- enforce kill-switch and drawdown actions
- reconcile open positions against broker truth
- emit alerts when human attention is needed

### Shutdown

Shutdown is designed to be orderly:

- background tasks are cancelled cleanly
- runtime state is updated
- Telegram shutdown and end-of-day messages can be sent
- locks and connections are released

## Operational Model

### Normal Operator Workflow

Primary commands:

- `./manage.sh trade-start`
- `./manage.sh trade-status`
- `./manage.sh trade-logs`
- `./manage.sh trade-errors`
- `./manage.sh trade-stop`

For daily automation:

- `scripts/scheduler.py` coordinates pre-market prep, runtime launch, supervision, and shutdown
- `scripts/pre_market_prep.py` builds the morning readiness and intelligence briefing
- `./scripts/install_scheduler.sh` manages launchd installation on macOS

### Alerting Model

Telegram is the primary operator notification channel.

Current alerts include:

- startup and shutdown
- scan summaries
- trade fills
- trade errors
- periodic position heartbeats
- end-of-day summaries
- critical risk or connectivity events

### Logs And Review Artifacts

Examples:

- runtime logs under `logs/`
- near-miss and override CSVs under `logs/`
- learning review JSON and CSV outputs under `data/learning_reviews/`

These artifacts are meant to improve operator visibility and post-trade review, not to replace the database as the canonical source of live state.

## Configuration Model

The runtime is no longer driven by one giant handwritten config file.

The current model is:

- shared defaults in `config/settings.base.yaml`
- environment-specific or broker-specific overlays in profile files
- active profile selection in `config/settings.yaml`
- optional environment overrides for ad hoc runs

This design supports:

- safer paper/live separation
- broker-specific behavior without copy-pasting the entire config
- explicit test-only overrides when needed

High-value config sections for operators and contributors include:

- `risk`
- `market_hours`
- `freshness_gate`
- `option_ev`
- `option_exit_execution`
- `intraday_session_regime`
- `sizing_cascade`
- `ai_verdict`

## Cross-Cutting Design Rules

1. Code and tests outrank prose when they disagree.
2. Risk controls override strategy preferences.
3. Learning outputs are advisory and require human review.
4. Broker adapters should shield most of the runtime from vendor-specific details.
5. Operator visibility is a design requirement, not a nice-to-have.
6. The default documented workflow should reflect the active profile and runtime that people actually use.

## Known Boundaries And Cautions

- Some scripts in `scripts/` are research or one-off utilities rather than live-path infrastructure.
- Some monitoring and attribution surfaces are narrower or more partial than the core runtime, execution, and alerting layers.
- This document is intentionally less detailed than the code on exact thresholds, formulas, and edge-case behavior.
- The repo still contains historical docs that describe earlier plans. Those are useful context, but they should not be treated as the current operating contract.

## Source Of Truth Pointers

For current behavior, start with:

- `README.md`
- `docs/README.md`
- `scripts/run_paper.py`
- `config/settings.py`
- `engine/scan_cycle.py`
- `strategy/signal_gate.py`
- `execution/order_manager.py`
- `risk/portfolio_risk.py`
- `monitoring/telegram_alerts.py`

For package overviews, use:

- `config/MODULE.md`
- `data/MODULE.md`
- `strategy/MODULE.md`
- `execution/MODULE.md`
- `risk/MODULE.md`
- `monitoring/MODULE.md`
- `scripts/MODULE.md`

## Historical Context

Historical design notes, rollout plans, and session-level decision logs are still kept under `docs/` because they explain why certain changes were proposed and what alternatives were considered.

They are useful for design archaeology, not for live operation.

When you need the historical map, use `docs/README.md`.
