# Trading Bot 2026

Intraday US options trading bot with a live paper-trading runtime, profile-based configuration, portfolio risk controls, spread-aware execution, and lightweight post-trade analytics.

This README is for the current operator workflow in this repo, not the older phased design notes.
For a current-vs-historical docs map, see [docs/README.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/README.md).

## What Runs Today

The canonical runtime is:

- [scripts/run_paper.py](/Users/sirichaparala/Desktop/Trading-bot-2026/scripts/run_paper.py): options-focused paper/live trading loop
- [manage.sh](/Users/sirichaparala/Desktop/Trading-bot-2026/manage.sh): service wrapper for starting, stopping, and monitoring the trading bot

Core features currently wired into the live path include:

- multi-stage scan/gate/AI approval flow
- EV-aware option contract ranking and veto
- Greek-aware portfolio exposure limits
- spread-aware option entries and exits
- near-miss rejection logging and enrichment
- mega-cap same-bar PUT override tracking
- intraday session regime detection
- chop-only regime sizing reduction
- trade feedback / profitability attribution reports

## Current Runtime Assumptions

- The recommended default profile is `paper + alpaca-options`
- The trading bot can run with Alpaca even if IBKR is unreachable
- IBKR is only required if you intentionally run an IBKR-based workflow
- The trading bot runtime is options-first; stock code paths exist, but this README focuses on the current trading workflow

## Quick Start

### 1. Prerequisites

- Python `3.11+`
- Docker Desktop running locally
- One broker path configured:
  - Alpaca paper options: recommended
  - IBKR: optional unless you choose an IBKR profile

Optional but useful:

- Anthropic API key for AI approval in non-mechanical paths
- Finnhub API key for earnings/event checks
- Polygon API key for supplemental data
- Telegram bot credentials for alerts

### 2. Create the Virtual Environment

The repo currently contains references to both `.venv` and `venv`. The easiest path is to create `.venv` and symlink `venv` to it so every helper script works.

```bash
python3.11 -m venv .venv
ln -sfn .venv venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 3. Configure Secrets

Copy the template:

```bash
cp config/secrets.env.example config/secrets.env
```

Fill in the values you actually use:

```env
DB_PASSWORD=choose_a_local_db_password

# Required for the default alpaca-options profile
ALPACA_API_KEY=your_alpaca_key
ALPACA_API_SECRET=your_alpaca_secret
ALPACA_BASE_URL=https://paper-api.alpaca.markets/v2
ALPACA_DATA_URL=https://data.alpaca.markets

# Required for AI approval in stable / AI-driven paths
ANTHROPIC_API_KEY=your_anthropic_key

# Recommended for event / earnings checks
FINNHUB_API_KEY=your_finnhub_key

# Optional
POLYGON_API_KEY=your_polygon_key
TELEGRAM_BOT_TOKEN=your_telegram_bot_token
TELEGRAM_CHAT_ID=your_telegram_chat_id
```

### 4. Understand the Config Model

The runtime is no longer driven by one giant flat `settings.yaml`.

Current config model:

- [config/settings.base.yaml](/Users/sirichaparala/Desktop/Trading-bot-2026/config/settings.base.yaml): main defaults
- [config/settings.paper.yaml](/Users/sirichaparala/Desktop/Trading-bot-2026/config/settings.paper.yaml): paper profile
- [config/settings.live.yaml](/Users/sirichaparala/Desktop/Trading-bot-2026/config/settings.live.yaml): live profile
- [config/settings.alpaca-options.yaml](/Users/sirichaparala/Desktop/Trading-bot-2026/config/settings.alpaca-options.yaml): Alpaca options profile
- [config/settings.alpaca-stocks.yaml](/Users/sirichaparala/Desktop/Trading-bot-2026/config/settings.alpaca-stocks.yaml): Alpaca stocks profile
- [config/settings.yaml](/Users/sirichaparala/Desktop/Trading-bot-2026/config/settings.yaml): active manifest

Current active manifest example:

```yaml
profiles:
  - paper
  - alpaca-options

overrides: {}
```

You can also override profiles via environment variables:

```bash
TRADING_BOT_PROFILE=paper,alpaca-options
TRADING_BOT_EXTRA_PROFILES=test-overrides
```

### 5. Start PostgreSQL

```bash
docker compose up -d
docker compose ps
```

### 6. Initialize the Database

```bash
venv/bin/python scripts/init_db.py
```

### 7. Seed Historical Data

```bash
venv/bin/python scripts/seed_historical.py
```

### 8. Validate Before Running

Pre-market systems check:

```bash
venv/bin/python scripts/pre_market_check.py
```

Safe dry run with no execution:

```bash
venv/bin/python scripts/run_paper.py --off-hours-test
```

## Running the Trading Bot

### Recommended Service Commands

Use [manage.sh](/Users/sirichaparala/Desktop/Trading-bot-2026/manage.sh) for normal operation.

```bash
./manage.sh trade-start
./manage.sh trade-status
./manage.sh trade-logs
./manage.sh trade-errors
./manage.sh trade-restart
./manage.sh trade-stop
```

Important:

- `./manage.sh start` manages the Telegram bot
- `./manage.sh trade-start` manages the trading bot

### Direct Run

If you want foreground logs instead of the service wrapper:

```bash
venv/bin/python scripts/run_paper.py
```

### Runtime Behavior

Current behavior in the main loop:

- pre-market: snapshot scan path runs
- first 30 minutes after open: no new entries
- main scan cycle cadence: every `15` minutes
- last 15 minutes before close: no new entries
- monitor loop: continuous position/exit management while positions are open

The 15-minute cadence comes from [config/settings.base.yaml](/Users/sirichaparala/Desktop/Trading-bot-2026/config/settings.base.yaml) via `regime.update_interval_min`.

### What the Bot Logs

Primary runtime log:

- [logs/run_paper.log](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/run_paper.log)

Useful live helpers:

```bash
./manage.sh trade-logs
./manage.sh trade-status
./manage.sh trade-errors
```

## Monitoring and Alerts

### Telegram Alerts

Configured through:

- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_CHAT_ID`

Current alerting includes:

- startup / shutdown
- scan summaries
- trade fills
- trade errors
- hourly position heartbeat
- daily EOD summary

### Read-Only Monitor Agent

Optional helper:

```bash
venv/bin/python scripts/monitor_agent.py
venv/bin/python scripts/monitor_agent.py --telegram
venv/bin/python scripts/monitor_agent.py --once
```

Purpose:

- summarize why trades were taken, skipped, and exited
- surface log warnings/errors
- provide an operator-facing monitor summary without touching trading logic

## Current Feature Set

### Entry Quality

- freshness gate with time-of-day-adjusted relative volume
- same-bar bearish protections with narrow mega-cap override
- EV-aware contract ranking
- final option-economics veto

### Portfolio Risk

- portfolio-level option delta / premium / vega / gamma limits
- fail-closed option Greek checks when required inputs are missing

### Execution

- spread-aware entries
- spread-aware, state-aware option exits
- exit modes:
  - `urgent_risk_exit`
  - `normal_exit`
  - `profit_harvest_exit`

### Analytics

- trade funnel analytics
- profitability attribution
- exit quality analytics
- near-miss analyzer
- mega-cap override tracker
- trade feedback reports

### Intraday Regime

Each scan cycle now logs:

- `chop`
- `trend_up`
- `trend_down`

Phase 2 currently uses this only for sizing:

- `chop`: reduced size
- `trend_up`: neutral sizing
- `trend_down`: neutral sizing

No signal eligibility rules depend on this layer yet.

## High-Value Config Areas

If you are tuning or operating the options bot, these sections matter most:

- `risk`
- `freshness_gate`
- `option_ev`
- `option_exit_execution`
- `intraday_session_regime`
- `sizing_cascade`
- `market_hours`
- `ai_verdict`

See [config/settings.base.yaml](/Users/sirichaparala/Desktop/Trading-bot-2026/config/settings.base.yaml) for the actual current defaults.

## Analytics and Review Scripts

### Trade Feedback

Read-only summary:

```bash
venv/bin/python scripts/run_trade_feedback.py --days 7
venv/bin/python scripts/run_trade_feedback.py --days 30 --save-snapshot
```

### Near-Miss Review

Live CSV output:

- [logs/near_miss_rejections.csv](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/near_miss_rejections.csv)

Enrich with forward returns:

```bash
venv/bin/python scripts/enrich_near_miss_report.py
```

Output:

- [logs/near_miss_rejections_enriched.csv](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/near_miss_rejections_enriched.csv)

### Mega-Cap Override Review

Live CSV output:

- [logs/mega_cap_same_bar_overrides.csv](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/mega_cap_same_bar_overrides.csv)

Enrich and summarize:

```bash
venv/bin/python scripts/enrich_mega_cap_override_report.py
```

## Scheduler

The macOS scheduler helper is available through either:

```bash
./manage.sh scheduler-install
./manage.sh scheduler-status
./manage.sh scheduler-logs
./manage.sh scheduler-run
```

or directly:

```bash
./scripts/install_scheduler.sh install
./scripts/install_scheduler.sh status
./scripts/install_scheduler.sh run-now
```

## Testing

Recommended commands:

```bash
# full unit suite
venv/bin/python -m pytest tests/unit -q

# options scan/runtime focused
venv/bin/python -m pytest tests/unit/test_scan_cycle_off_hours.py -q

# config validation
venv/bin/python -m pytest tests/unit/test_settings_validation.py -q

# monitoring helper
venv/bin/python -m pytest tests/unit/test_monitor_agent.py -q
```

Do not rely on the old “19 tests” note from earlier docs. The current suite is much larger.

## Troubleshooting

### `trade-status` shows `IBKR TWS: UNREACHABLE`

That is expected if you are running the default Alpaca profile and not using IBKR.

### `manage.sh trade-start` fails because `.venv` is missing

Create `.venv` and symlink `venv` to it:

```bash
python3.11 -m venv .venv
ln -sfn .venv venv
```

### `run_paper.py --off-hours-test` passes but no trades execute

That is expected. Off-hours mode is intentionally non-executing.

### No new bearish trades despite a selloff

Use these review artifacts before tuning thresholds:

- [logs/near_miss_rejections.csv](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/near_miss_rejections.csv)
- [logs/near_miss_rejections_enriched.csv](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/near_miss_rejections_enriched.csv)
- [logs/mega_cap_same_bar_overrides.csv](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/mega_cap_same_bar_overrides.csv)

### Runtime state looks inconsistent after a restart

Check:

```bash
./manage.sh trade-status
./manage.sh trade-logs
```

The runtime state file and startup reconciliation are designed to recover cleanly, but the logs are the first source of truth.

## Related Docs

- [docs/options_flow.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/options_flow.md): detailed options scan-to-exit flow
- [docs/ARCHITECTURE_DIAGRAM.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/ARCHITECTURE_DIAGRAM.md): architecture diagrams
- [docs/agent_workflow_standard.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/agent_workflow_standard.md): coding workflow standard

## Short Version

If you only need the practical operator workflow:

```bash
python3.11 -m venv .venv
ln -sfn .venv venv
source .venv/bin/activate
pip install -r requirements.txt
cp config/secrets.env.example config/secrets.env
docker compose up -d
venv/bin/python scripts/init_db.py
venv/bin/python scripts/seed_historical.py
venv/bin/python scripts/pre_market_check.py
venv/bin/python scripts/run_paper.py --off-hours-test
./manage.sh trade-start
./manage.sh trade-status
./manage.sh trade-logs
```
