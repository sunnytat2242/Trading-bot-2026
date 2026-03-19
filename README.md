# AI Trading Bot

Personal AI/ML-powered trading bot for US stocks and options markets. Connects to Interactive Brokers for real-time data and execution, uses ML models for signal generation, and enforces institutional-grade risk controls.

---

## Table of Contents

- [Prerequisites](#prerequisites)
- [Required Subscriptions & Accounts](#required-subscriptions--accounts)
- [Environment Setup](#environment-setup)
- [Configuration](#configuration)
- [Running the Bot](#running-the-bot)
- [Architecture Overview](#architecture-overview)
- [Agent Workflow Standard](#agent-workflow-standard)
- [Project Structure](#project-structure)
- [Build Phases](#build-phases)
- [Key Constraints](#key-constraints)
- [Testing](#testing)
- [Troubleshooting](#troubleshooting)

---

## Prerequisites

| Requirement | Version | Notes |
|-------------|---------|-------|
| Python | 3.11+ | `python3 --version` to check |
| Docker | Latest | For PostgreSQL — `brew install --cask docker` on macOS |
| IBKR TWS or Gateway | Latest | Trader Workstation or IB Gateway must be running |
| Git | Any | Version control |

---

## Required Subscriptions & Accounts

### 1. Interactive Brokers (Required)

**Account:** [interactivebrokers.com](https://www.interactivebrokers.com)

- Sign up for an Individual or Paper Trading account
- Paper trading is free and sufficient for development/testing
- Live trading requires funding ($0 minimum, but $25k+ recommended to avoid PDT restrictions)

**Software — install ONE of:**

| Software | Port (Paper) | Port (Live) | Use Case |
|----------|-------------|-------------|----------|
| TWS (Trader Workstation) | 7497 | 7496 | Full GUI + API |
| IB Gateway | 4002 | 4001 | Headless API only (lighter) |

**TWS/Gateway API Settings (must configure):**

1. Open TWS or IB Gateway
2. Go to **Edit → Global Configuration → API → Settings**
3. Enable: **"Enable ActiveX and Socket Clients"**
4. Set **Socket Port**: `7497` (paper) or `7496` (live)
5. Enable: **"Allow connections from localhost only"** (security)
6. Set **Master API client ID**: leave default or set to `0`
7. Enable: **"Maintain and resubmit orders when connection is restored"**
8. Uncheck: **"Read-Only API"** (needed for order placement in Phase 3+)

**IBKR Market Data Subscriptions (for live data):**

| Subscription | Cost | Required For |
|--------------|------|-------------|
| US Securities Snapshot and Futures Value Bundle | ~$10/mo | Real-time stock quotes |
| US Equity and Options Add-On Streaming Bundle | ~$4.95/mo | Real-time options data + Greeks |
| OPRA (US Options Exchanges) | Included above | Options chain data |

> Paper accounts get 15-minute delayed data by default. For real-time paper data, you need the same subscriptions as live. Check your subscriptions at: **Account Management → Settings → Market Data Subscriptions**

**IBKR Data Limits:**
- **100 concurrent streaming data lines** shared between TWS GUI and all API clients
- The bot reserves 10 lines for TWS overhead, using max 90
- This is a hard IBKR limit — not configurable

### 2. Polygon.io (Optional — Recommended)

**Account:** [polygon.io](https://polygon.io)

| Tier | Cost | Rate Limit | Features |
|------|------|-----------|----------|
| Basic (Free) | $0/mo | 5 calls/min | Limited historical, news headlines |
| Starter | $29/mo | 100 calls/min | Full historical bars, news + sentiment |
| Developer | $79/mo | Unlimited | Everything + WebSocket streaming |

Used for: news/sentiment analysis, historical intraday bars (backup to IBKR), gap-fill when IBKR is unavailable.

> The bot works without Polygon but has reduced data redundancy. The free tier is sufficient for basic news sentiment.

### 3. Telegram (Optional — Phase 4)

**Setup a Telegram Bot for real-time alerts:**

1. Open Telegram, search for **@BotFather**
2. Send `/newbot`, follow prompts to create a bot
3. Save the **Bot Token** (format: `123456789:ABCdefGHI...`)
4. Create a group/channel, add your bot
5. Get your **Chat ID**: send a message to the bot, then visit `https://api.telegram.org/bot<TOKEN>/getUpdates` to find the chat ID

Alert types (Phase 4): fill notifications, risk breaches, daily P&L summaries, regime transitions, connection status.

### 4. PostgreSQL (Required — via Docker)

No separate subscription needed. PostgreSQL 16 runs locally via Docker (included in `docker-compose.yml`). Data persists in a Docker volume.

---

## Environment Setup

### Step 1: Clone and Enter Project

```bash
cd ~/Desktop/Trading-bot-2026  # or wherever the project is located
```

### Step 2: Create Python Virtual Environment

```bash
python3.11 -m venv venv
source venv/bin/activate    # macOS/Linux
# venv\Scripts\activate     # Windows
```

### Step 3: Install Dependencies

```bash
pip install -r requirements.txt
```

### Step 4: Configure Secrets

```bash
cp config/secrets.env.example config/secrets.env
```

Edit `config/secrets.env` with your actual credentials:

```env
# Database (choose a secure password)
DB_PASSWORD=your_secure_database_password

# Polygon.io (get from polygon.io/dashboard)
POLYGON_API_KEY=your_polygon_api_key_here

# Telegram (from BotFather — optional, Phase 4)
TELEGRAM_BOT_TOKEN=your_telegram_bot_token_here
TELEGRAM_CHAT_ID=your_telegram_chat_id_here
```

> **IMPORTANT:** `config/secrets.env` is in `.gitignore` — never commit this file.

### Step 5: Start PostgreSQL

```bash
# Start Docker Desktop first (must be running)
docker compose up -d
```

Verify the database is running:

```bash
docker compose ps    # Should show "trading_bot_db" as "Up"
```

### Step 6: Initialize Database

```bash
python scripts/init_db.py
```

This creates all 16 tables, monthly partitions (2024-2028), and seeds 49 instruments (top S&P 500 by options liquidity + SPY, QQQ, IWM).

### Step 7: Backfill Historical Data

```bash
python scripts/seed_historical.py
```

Downloads 2 years of daily OHLCV bars for all watchlist tickers via yfinance.

### Step 8: Verify Setup

```bash
# Run all tests
python -m pytest tests/ -v

# Quick database check
python -c "
import asyncio
from db.connection import db
async def check():
    await db.init()
    count = await db.fetchval('SELECT count(*) FROM instruments')
    print(f'Instruments: {count}')
    bars = await db.fetchval('SELECT count(*) FROM bars')
    print(f'Bars: {bars}')
    await db.close()
asyncio.run(check())
"
```

---

## Configuration

All parameters live in `config/settings.yaml` — the single source of truth.

### Key Configuration Sections

| Section | File Location | Purpose |
|---------|-------------|---------|
| `ibkr` | `config/settings.yaml` | IBKR connection (host, port, data limits) |
| `database` | `config/settings.yaml` | PostgreSQL connection pool |
| `polygon` | `config/settings.yaml` | Polygon.io API settings |
| `telegram` | `config/settings.yaml` | Telegram bot alerts |
| `risk` | `config/settings.yaml` | All risk thresholds (daily cap, PDT, drawdown) |
| `sizing` | `config/settings.yaml` | Streak scaling + drawdown ladder |
| `options` | `config/settings.yaml` | DTE range, delta, spread limits, OI minimums |
| `signals` | `config/settings.yaml` | ML confidence, R/R ratio, edge multiplier |
| `regime` | `config/settings.yaml` | ADX, Hurst, VIX thresholds for regime detection |
| `market_hours` | `config/settings.yaml` | No-trade zones, pre-market scan time |
| `execution` | `config/settings.yaml` | Order types by spread width |
| `pyramiding` | `config/settings.yaml` | Minervini 50/30/20 sizing |
| `stops` | `config/settings.yaml` | ATR multipliers, gamma adjustment |
| `ml` | `config/settings.yaml` | Retrain schedule, PSI/IC thresholds |

---

## Agent Workflow Standard

Non-trivial agent work in this repo should follow the standard in [docs/agent_workflow_standard.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/agent_workflow_standard.md).

That means:
- plan before editing
- get secondary-agent review for runtime-sensitive work
- prefer test-first safety fixes
- rerun tests after acting on feedback
- isolate commits from unrelated local changes

### Switching Modes

```yaml
# In config/settings.yaml
mode: paper  # paper | live | dev
broker: alpaca  # alpaca | ibkr
trade_mode: stocks  # stocks | options
```

### Most Important Runtime Settings

These are the settings you'll change most often in [`config/settings.yaml`](/Users/sirichaparala/Desktop/Trading-bot-2026/config/settings.yaml):

| Setting | Example | What it does |
|---------|---------|--------------|
| `mode` | `paper` | Chooses paper vs live behavior |
| `broker` | `alpaca` | Selects the execution/data broker |
| `trade_mode` | `stocks` or `options` | Chooses stock workflow vs options workflow |
| `ai_verdict.max_latency_ms` | `7000` | Max wait time for the AI verdict before default reject |
| `options.min_dte` | `7` | Prevents very short-dated options |
| `options.preferred_dte_min` / `options.preferred_dte_max` | `14` / `30` | Preferred expiration window |
| `options.delta_min` / `options.delta_max` | `0.30` / `0.50` | Target delta range for option selection |
| `options.max_spread_pct` | `0.10` | Hard spread-percent cap for options |
| `options.max_spread_abs` | `0.15` | Base absolute spread cap; high-premium options may use a wider effective cap in code |

### Paper-Test Overrides

These are test-only switches for paper sessions. They are useful for dry runs and late-day validation, but they should normally stay `false`.

| Setting | Purpose |
|---------|---------|
| `paper_test_ignore_fomc` | Allows paper entries even on FOMC days |
| `paper_test_ignore_kill_switch` | Prevents the paper kill switch from shutting the bot down |
| `paper_test_ignore_close_window` | Allows paper entries inside the normal last-15-minutes no-trade window |

Example:

```yaml
mode: paper
broker: alpaca
trade_mode: options

paper_test_ignore_fomc: true
paper_test_ignore_kill_switch: true
paper_test_ignore_close_window: true
```

### IBKR Port Configuration

| Mode | TWS Port | Gateway Port |
|------|----------|-------------|
| Paper | 7497 | 4002 |
| Live | 7496 | 4001 |

Update `config/settings.yaml` → `ibkr.port` to match your setup.

---

## Running the Bot

### Prerequisites Before Running

1. Docker Desktop is running (`docker compose ps` shows healthy)
2. IBKR TWS or Gateway is running and logged in
3. API connections are enabled in TWS/Gateway settings
4. Virtual environment is activated (`source venv/bin/activate`)

### Start Paper Trading

```bash
python scripts/run_paper.py
```

**Startup sequence:**
1. Connects to PostgreSQL, runs health check
2. Loads persisted PDT state from database
3. Connects to the configured broker (`alpaca` or `ibkr`)
4. Retrieves account summary
5. Wires event bus (fills → PDT counter + kill switch)
6. Starts corporate action pipeline
7. Starts kill switch fallback polling
8. Starts Telegram monitoring agent (health checks + EOD summary)
9. Sends "Bot Started" Telegram notification
10. Enters main loop

**Main loop behavior (Phase 1 — data collection only):**

| Market State | Bot Action |
|-------------|-----------|
| Pre-market (after 8:30 AM ET) | Snapshot scan every 5 min |
| First 30 min (9:30-10:00 AM ET) | Log only — no trades (Rule 7) |
| Tradeable hours | Run scan cycle every 30 min |
| Last 15 min (3:45-4:00 PM ET) | Log only — no trades (Rule 7) |
| Market closed | Sleep, log next open time |

**Logs:** Console output + `logs/run_paper.log`.

### Stop the Bot

Press `Ctrl+C` — triggers graceful shutdown:
1. Sends "Bot Shutting Down" Telegram alert
2. Stops Telegram monitoring agent
3. Cancels all persistent data streams
4. Stops corporate action pipeline
5. Disconnects from the configured broker
6. Closes database connection pool

### Other Scripts

```bash
# Re-initialize database (idempotent — safe to re-run)
python scripts/init_db.py

# Re-run historical backfill (idempotent — no duplicates)
python scripts/seed_historical.py

# Pre-market validation (run before market open to check all systems)
python scripts/pre_market_check.py

# End-of-day report (terminal-based daily summary after market close)
python scripts/eod_report.py

# Weekly report (sends summary to Telegram + prints to terminal)
python monitoring/weekly_report.py
```

### Telegram Monitoring

The bot includes an autonomous monitoring agent that sends Telegram alerts when human intervention is needed. Configure in `config/secrets.env`:

```env
TELEGRAM_BOT_TOKEN=your_bot_token_here
TELEGRAM_CHAT_ID=your_chat_id_here
```

**Alerts you'll receive:**

| Alert | Trigger | Severity |
|-------|---------|----------|
| IBKR Connection Lost | TWS/Gateway disconnects | Action needed |
| IBKR Connection Restored | Auto-reconnect succeeds | Info |
| Kill Switch Triggered | Daily loss cap hit | Action needed |
| PDT Limit Reached | 3 day trades in 5 days | Warning |
| Regime Changed | Market regime shift | Info |
| Data Gap Detected | Missing expected live data for non-Alpaca workflows | Action needed |
| Database Unreachable | DB health check fails | Action needed |
| Daily EOD Summary | 4:05 PM ET every trading day | Info |
| Bot Started / Shutdown | Startup and graceful shutdown | Info |

Additional operator updates now include:

- startup notifications
- scan summaries after each cycle
- AI health summary in scan updates
- open-position / account heartbeat updates during market hours

Notes:

- In the current `alpaca` workflow, the old raw `bars`-based data-gap alert is intentionally suppressed because Alpaca stock/options monitoring relies on snapshots and account polling instead of constant intraday bar writes.
- The canonical runtime log is [logs/run_paper.log](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/run_paper.log).

---

## Architecture Overview

For the full architecture diagram, see [`docs/ARCHITECTURE_DIAGRAM.md`](docs/ARCHITECTURE_DIAGRAM.md).

### High-Level Flow

```
IBKR TWS ──► ibkr_connector ──► 3-Stage Pipeline ──► PostgreSQL
                                  │                       │
              Polygon.io ─────────┤                       ▼
              yfinance ───────────┘                 Feature Pipeline
                                                          │
                                                          ▼
    Event Bus ◄──── Risk Layer (kill switch, PDT) ◄── Strategy Layer
        │                                                 │
        ▼                                                 ▼
    Monitoring ◄──────────────────────────────────── Execution Layer
    (Telegram + Dashboard)
```

### Three-Stage Market Data Pipeline

- **Stage 1 — Snapshot:** Scan 50 tickers (0 persistent data lines)
- **Stage 2 — Greeks:** Stream top 8 candidates briefly (~1s each)
- **Stage 3 — Persistent:** Hold top 3 contracts open for live trading

### Risk Controls (Defense-in-Depth)

1. **Kill Switch** — 1.5% daily loss cap, event-driven (fires on every fill)
2. **PDT Counter** — 3 day trades per 5 business days (accounts < $25k)
3. **Drawdown Ladder** — 5%/8%/10%/15% escalation (Phase 3)
4. **Portfolio Constraints** — Sector, correlation, beta limits (Phase 3)
5. **Position Sizer** — 1% per trade, spread cost included (Phase 3)

---

## Project Structure

```
Trading-bot-2026/
├── config/                     # Configuration
│   ├── settings.py             # Settings singleton (loads YAML + secrets)
│   ├── settings.yaml           # All tunable parameters
│   ├── secrets.env.example     # Template for secrets
│   └── secrets.env             # Your actual secrets (git-ignored)
│
├── core/                       # Shared infrastructure
│   ├── models.py               # 8 enums + 9 data classes
│   ├── events.py               # Async event bus (27 event types)
│   └── clock.py                # Market calendar + no-trade zones
│
├── data/                       # Data acquisition
│   ├── ibkr_connector.py       # IBKR connection + async watchdog
│   ├── market_data.py          # 3-stage pipeline
│   ├── options_chain.py        # Strike selection (stub)
│   ├── corporate_actions.py    # Split/dividend adjustment
│   ├── polygon_client.py       # Polygon.io API client
│   ├── historical.py           # Historical backfill
│   └── normalizer.py           # Bar normalization + dedup
│
├── db/                         # Database
│   ├── schema.sql              # Full PostgreSQL schema (16 tables)
│   ├── connection.py           # asyncpg connection pool
│   └── migrations/             # (empty — future migrations)
│
├── features/                   # Feature engineering
│   ├── technical.py            # 18 technical indicators
│   ├── options_features.py     # Options-derived features (stub)
│   ├── regime_features.py      # Regime classification features
│   └── pipeline.py             # Feature orchestrator
│
├── strategy/                   # Signal generation (Phase 2-3 stubs)
│   ├── regime_classifier.py    # 5-regime detector
│   ├── signal_gate.py          # Pre-trade checklist
│   ├── trend_template.py       # Minervini Stage 2/4
│   ├── portfolio_construction.py  # Alpha scoring + constraints
│   └── setup_fingerprint.py    # No-repeat-trade logic
│
├── ml/                         # Machine learning (Phase 2 stubs)
│   ├── trainer.py              # XGBoost training pipeline
│   ├── predictor.py            # Live inference
│   ├── calibrator.py           # Platt scaling
│   ├── feature_monitor.py      # IC/PSI drift detection
│   └── ensemble.py             # 4-specialist ensemble
│
├── risk/                       # Risk management
│   ├── kill_switch.py          # Daily loss cap (implemented)
│   ├── pdt_counter.py          # PDT tracker (implemented)
│   ├── position_sizer.py       # Formula sizing (stub)
│   ├── drawdown_tracker.py     # Drawdown ladder (stub)
│   └── portfolio_risk.py       # Portfolio constraints (stub)
│
├── execution/                  # Order execution (Phase 3 stubs)
│   ├── order_manager.py        # Order placement
│   ├── stop_manager.py         # Dual stop system
│   ├── pyramid_manager.py      # Minervini 50/30/20
│   └── fill_tracker.py         # Slippage monitoring
│
├── monitoring/                 # Observability
│   ├── telegram_alerts.py      # Autonomous Telegram alert engine (implemented)
│   ├── db_queries.py           # Async query helpers for monitoring (implemented)
│   ├── weekly_report.py        # Weekly Telegram + terminal report (implemented)
│   ├── dashboard.py            # Streamlit dashboard (Phase 5 stub)
│   └── attribution.py          # 4-table performance attribution (Phase 5 stub)
│
├── scripts/                    # Entry points
│   ├── init_db.py              # Database initialization + seed
│   ├── seed_historical.py      # Historical data backfill
│   ├── run_paper.py            # Main paper trading loop
│   ├── pre_market_check.py     # Pre-market system validation (41 checks)
│   └── eod_report.py           # End-of-day terminal report (8 sections)
│
├── tests/                      # Test suite
│   ├── test_models.py
│   ├── test_events.py
│   ├── test_clock.py
│   ├── test_settings.py
│   └── ...
│
├── docs/                       # Documentation
│   ├── design_document.md      # Full trading rulebook
│   ├── architecture.md         # Schema, tasks, constraints
│   └── ARCHITECTURE_DIAGRAM.md # Visual system diagrams
│
├── docker-compose.yml          # PostgreSQL 16 container
├── requirements.txt            # Python dependencies
└── README.md                   # This file
```

Each module directory contains a `MODULE.md` with detailed documentation of every class, method, and data flow.

---

## Build Phases

| Phase | Description | Status | Key Deliverables |
|-------|-------------|--------|-----------------|
| **Phase 1** | Data pipeline + infrastructure | **In progress** | IBKR connection, 3-stage pipeline, features, PostgreSQL, risk (kill switch + PDT) |
| **Phase 2** | Single ML model | Planned | XGBoost baseline, Platt calibration, signal gate |
| **Phase 2b** | Ensemble architecture | Planned | 4 specialist models + meta-allocator (after 150 paper trades) |
| **Phase 3** | Signal + execution layer | Planned | Order manager, dual stops, pyramiding, position sizing, portfolio construction |
| **Phase 4** | Paper trading + alerts | **Partially complete** | Telegram alert engine (implemented), health check loop, EOD summary, weekly reports. Remaining: 150+ trade validation |
| **Phase 5** | Monitoring + go-live | Planned | Streamlit dashboard, attribution tables, ML model monitoring |

---

## Key Constraints

| Constraint | Value | Source |
|-----------|-------|--------|
| IBKR data lines | 100 max (10 reserved for TWS) | IBKR hard limit |
| Daily loss cap | 1.5% of account | Rule 1 (PTJ) |
| Per-trade risk | 1% of account | Rule 6 |
| Day trades | 3 per 5 business days (< $25k) | FINRA Rule 4210 |
| Min DTE | 7 days (no 0DTE) | Rule 7 |
| Preferred DTE | 14-30 days | Architecture decision |
| R/R minimum | 3:1 hard floor | Rule 4 (PTJ) |
| ML confidence | ≥ 60% (calibrated) | Rule 4 |
| Paper trading gate | 150+ trades, win rate ≥ 50%, Sharpe > 0.8, max DD < 12% | Rule 7 |
| Feature warmup | 252 bars (longest: IV rank) | No signals before warmup |

---

## Testing

```bash
# Run all tests
python -m pytest tests/ -v

# Run specific test file
python -m pytest tests/test_models.py -v

# Run with output
python -m pytest tests/ -v -s
```

All 19 tests should pass on a fresh setup.

---

## Troubleshooting

### Docker/PostgreSQL Issues

```bash
# Check if PostgreSQL is running
docker compose ps

# View PostgreSQL logs
docker compose logs db

# Restart PostgreSQL
docker compose restart db

# Reset database completely (destroys all data)
docker compose down -v && docker compose up -d
```

### IBKR Connection Issues

| Problem | Solution |
|---------|---------|
| Connection refused | Ensure TWS/Gateway is running and API enabled |
| Wrong port | Check `config/settings.yaml` → `ibkr.port` matches TWS/Gateway |
| "Not connected" errors | TWS must be logged in (not just running) |
| Data line limit hit | Reduce `persistent_stream_size` in settings.yaml |
| Delayed data | Subscribe to real-time market data in Account Management |

### Python Environment Issues

```bash
# Verify Python version
python --version   # Must be 3.11+

# Verify virtual environment is active
which python       # Should point to venv/bin/python

# Reinstall dependencies
pip install -r requirements.txt --force-reinstall
```

### Common Errors

| Error | Cause | Fix |
|-------|-------|-----|
| `ModuleNotFoundError` | venv not activated | `source venv/bin/activate` |
| `asyncpg.ConnectionError` | PostgreSQL not running | `docker compose up -d` |
| `ConnectionRefusedError` on 7497 | TWS not running or API disabled | Start TWS, enable API |
| `RuntimeError: pool not initialized` | `db.init()` not called | Run `scripts/init_db.py` first |

---

## Documentation

- **Design Document:** [`docs/design_document.md`](docs/design_document.md) — Full trading rulebook (10 rules), tech stack, ML pipeline
- **Architecture:** [`docs/architecture.md`](docs/architecture.md) — Schema design, Phase 1 task breakdown, constraints
- **Architecture Diagram:** [`docs/ARCHITECTURE_DIAGRAM.md`](docs/ARCHITECTURE_DIAGRAM.md) — Visual system flow diagrams
- **Module Docs:** Each module directory contains a `MODULE.md` with class/method documentation

---

## Tech Stack

| Layer | Technology |
|-------|-----------|
| Language | Python 3.11+ |
| Database | PostgreSQL 16 (Docker) |
| Broker API | ib_insync (IBKR TWS API) |
| ML | scikit-learn, XGBoost |
| Options Math | py_vollib |
| Supplemental Data | Polygon.io, yfinance |
| Dashboard | Streamlit |
| Alerts | python-telegram-bot |
| HTTP | aiohttp, requests |
| Scheduling | APScheduler |
| Testing | pytest, pytest-asyncio |
