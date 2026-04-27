# AI Trading Bot — Architecture & Phase 1 Task Breakdown
**Created:** March 15, 2026
**Last updated:** March 17, 2026 (Operations layer added: scheduler, pre-market intelligence, manage.sh, AI budget)
**Parent document:** trading_bot_project_(9).md (Design Document)
**Purpose:** Turn the design document into a buildable architecture with concrete tasks, schemas, module boundaries, and dependency order before writing any code.

---

## Resolved Decisions (Closing Open Questions)

The design document carried 5 open questions. All must be resolved before Phase 1 begins because they directly affect the data pipeline, schema design, and storage requirements.

| Question | Decision | Rationale |
|---|---|---|
| Stock universe | **S&P 500 filtered by options liquidity** — snapshot scan top 50, stream top 8–10 | Largest, most liquid options market. Filter by avg daily options volume ≥ 10k contracts + avg spread ≤ $0.15. Refreshed weekly. |
| Timeframe | **Multi-timeframe: 5-min, 1-hour, daily** — all three collected from day 1 | Design doc already references 5m/1h/daily in Rules 4, 6, and 9. All three are required for signal alignment checks. |
| DTE preference | **14–30 DTE primary target, 7–14 DTE secondary** | 14–30 DTE gives the dual stop system room to work, aligns with PTJ 3:1 R/R minimum, avoids worst theta decay. 7–14 DTE allowed but capped at 3:1 R/R ceiling per Rule 4. |
| ML retraining frequency | **Weekly scheduled retrain (Saturday) + emergency retrain on PSI trigger** | Weekly catches gradual drift. PSI > 25% triggers immediate halt + retrain per existing protocol. Monthly is too slow for options markets; daily is overfit risk. |
| Watchlist size | **Already resolved in Session 9** — ≤ 10 streaming, 40–50 snapshot scan | Forced by IBKR 100-line data limit. Not negotiable. |

**Additional decision required — development database:**

| Question | Decision | Rationale |
|---|---|---|
| Dev database | **PostgreSQL from day 1, no SQLite** | The design doc lists SQLite for local dev, but the corporate action pipeline, IV surface storage, and time-series partitioning all need PostgreSQL features (partitioning, JSONB, window functions). Running two database backends doubles the bug surface. Use PostgreSQL locally via Docker from the start. |

---

## Project Directory Structure

```
trading-bot/
│
├── config/
│   ├── settings.py              # All configuration — single source of truth
│   ├── settings.yaml            # Environment-specific overrides (dev/paper/live)
│   └── secrets.env              # IBKR credentials, Polygon API key (gitignored)
│
├── db/
│   ├── schema.sql               # Full PostgreSQL schema — run once to init
│   ├── migrations/              # Numbered migration files (001_init.sql, etc.)
│   └── connection.py            # Connection pool, session management
│
├── core/
│   ├── __init__.py
│   ├── events.py                # Internal event bus (kill switch, regime change, fill)
│   ├── clock.py                 # Market hours, trading calendar, session boundaries
│   └── models.py                # Shared data classes (Bar, OptionQuote, Signal, Trade)
│
├── data/
│   ├── __init__.py
│   ├── ibkr_connector.py        # IBKR connection, watchdog, reconnect infrastructure
│   ├── market_data.py           # 3-stage market data pipeline (snapshot/stream/persist)
│   ├── options_chain.py         # Options chain retrieval, Greeks streaming
│   ├── corporate_actions.py     # Corporate action detection + adjustment pipeline
│   ├── polygon_client.py        # Polygon.io news + sentiment + historical data
│   ├── historical.py            # Historical OHLCV + IV surface data acquisition
│   └── normalizer.py            # Canonical bar format, single source of truth
│
├── features/
│   ├── __init__.py
│   ├── technical.py             # RSI, MACD, EMA, Bollinger, ATR, volume
│   ├── options_features.py      # IV rank, put/call ratio, OI change, unusual flow
│   ├── regime_features.py       # ADX, Hurst exponent, VIX percentile, breadth
│   └── pipeline.py              # Feature pipeline orchestrator — adjusted bars in, features out
│
├── risk/
│   ├── __init__.py
│   ├── pdt_counter.py           # PDT day trade counter + swing-only fallback
│   ├── kill_switch.py           # Event-driven kill switch (daily loss cap)
│   ├── position_sizer.py        # Formula-driven sizing with spread cost
│   ├── drawdown_tracker.py      # Drawdown ladder + streak counter
│   └── portfolio_risk.py        # Sector limits, EWMA correlation, beta cap
│
├── strategy/
│   ├── __init__.py
│   ├── regime_classifier.py     # Regime detection (trending/mean-rev/high-vol/low-vol/crisis)
│   ├── signal_gate.py           # Rule 4 pre-trade checklist enforcement
│   ├── minervini_filter.py      # Stage 2 / Stage 4 trend template
│   ├── macro_filter.py          # Rule 5 macro/sentiment context
│   └── portfolio_constructor.py # Rule 10 — ranking, constraint enforcement, allocation
│
├── ml/
│   ├── __init__.py
│   ├── trainer.py               # Model training pipeline
│   ├── predictor.py             # Live inference (single model → ensemble)
│   ├── calibrator.py            # Platt scaling + reliability curves
│   ├── feature_monitor.py       # IC decay tracking, PSI drift detection
│   └── ensemble.py              # Phase 2b — meta-allocator, model weighting
│
├── execution/
│   ├── __init__.py
│   ├── order_manager.py         # Order placement, execution policy engine
│   ├── stop_manager.py          # Dual stop system (ATR + premium decay)
│   ├── pyramid_manager.py       # 50/30/20 pyramiding with constant risk
│   └── fill_tracker.py          # Fill reconciliation, slippage logging
│
├── monitoring/
│   ├── __init__.py
│   ├── telegram_alerts.py       # Telegram bot notifications
│   ├── dashboard.py             # Streamlit dashboard entry point
│   ├── attribution.py           # 4 attribution tables (model/regime/slippage/construction)
│   └── weekly_report.py         # Friday close automated report
│
├── tests/
│   ├── unit/                    # Per-module unit tests
│   ├── integration/             # Cross-module integration tests
│   └── fixtures/                # Test data (sample bars, fills, corporate actions)
│
├── scripts/
│   ├── init_db.py               # Database initialization
│   ├── seed_historical.py       # Historical data backfill script
│   ├── full_backfill.py         # Full backfill (instruments + bars + features)
│   ├── run_paper.py             # Main entry point for paper trading (788 lines)
│   ├── scheduler.py             # Daily lifecycle orchestrator (348 lines)
│   ├── pre_market_prep.py       # 8-phase pre-market intelligence (1050 lines)
│   ├── telegram_bot.py          # Interactive Telegram bot (1073 lines)
│   ├── scan_opportunities.py    # Minervini Stage 2/4 scanner
│   └── install_scheduler.sh     # macOS LaunchAgent installer
│
├── manage.sh                    # Master CLI (489 lines, 18 commands)
├── com.tradingbot.scheduler.plist  # macOS launchd agent config
├── requirements.txt
├── docker-compose.yml           # PostgreSQL + app container
├── .env.example
└── README.md
```

**Module boundary rules:**

- Every module communicates through `core/models.py` data classes — no raw dicts crossing module boundaries
- The `core/events.py` event bus is the only way modules trigger cross-cutting actions (kill switch fires → execution cancels all pending orders)
- Database access only through `db/connection.py` — no module opens its own connection
- Configuration only through `config/settings.py` — no hardcoded values anywhere else
- All timestamps are UTC internally, converted to ET only at display/logging boundaries

---

## PostgreSQL Schema Design

This schema supports Phase 1 through Phase 5. All tables are created in Phase 1 even if they're not populated until later phases — avoids migrations during critical phases.

```sql
-- ============================================================
-- SCHEMA: trading_bot
-- ============================================================

-- ------------------------------------------------------------
-- 1. REFERENCE DATA
-- ------------------------------------------------------------

CREATE TABLE instruments (
    instrument_id   SERIAL PRIMARY KEY,
    ticker          VARCHAR(10) NOT NULL,
    name            VARCHAR(255),
    gics_sector     VARCHAR(100),
    gics_industry   VARCHAR(100),
    beta_to_spy     NUMERIC(6,4),        -- updated weekly
    avg_option_vol  INTEGER,              -- avg daily options volume, updated weekly
    in_watchlist    BOOLEAN DEFAULT FALSE,
    updated_at      TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(ticker)
);

CREATE TABLE corporate_actions (
    action_id       SERIAL PRIMARY KEY,
    instrument_id   INTEGER REFERENCES instruments(instrument_id),
    action_date     DATE NOT NULL,
    action_type     VARCHAR(20) NOT NULL, -- 'split', 'reverse_split', 'dividend', 'spinoff'
    factor          NUMERIC(12,6) NOT NULL, -- e.g. 2.0 for 2:1 split, 0.5 for reverse
    raw_payload     JSONB,                -- full IBKR event payload for audit
    applied         BOOLEAN DEFAULT FALSE,
    created_at      TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX idx_corp_actions_ticker_date ON corporate_actions(instrument_id, action_date);

-- ------------------------------------------------------------
-- 2. MARKET DATA — OHLCV BARS (partitioned by month)
-- ------------------------------------------------------------

CREATE TABLE bars (
    bar_id          BIGSERIAL,
    instrument_id   INTEGER NOT NULL REFERENCES instruments(instrument_id),
    timeframe       VARCHAR(5) NOT NULL,  -- '5m', '1h', '1d'
    bar_time        TIMESTAMPTZ NOT NULL,
    open            NUMERIC(12,4) NOT NULL,
    high            NUMERIC(12,4) NOT NULL,
    low             NUMERIC(12,4) NOT NULL,
    close           NUMERIC(12,4) NOT NULL,
    volume          BIGINT NOT NULL,
    vwap            NUMERIC(12,4),
    adj_factor      NUMERIC(12,6) DEFAULT 1.0, -- cumulative corporate action adjustment
    source          VARCHAR(20) NOT NULL,  -- 'ibkr', 'polygon', 'yfinance'
    PRIMARY KEY (bar_id, bar_time)
) PARTITION BY RANGE (bar_time);

-- Create monthly partitions (script generates these dynamically)
-- Example: CREATE TABLE bars_2026_03 PARTITION OF bars FOR VALUES FROM ('2026-03-01') TO ('2026-04-01');

CREATE INDEX idx_bars_lookup ON bars(instrument_id, timeframe, bar_time DESC);

-- ------------------------------------------------------------
-- 3. OPTIONS DATA
-- ------------------------------------------------------------

CREATE TABLE option_snapshots (
    snapshot_id     BIGSERIAL,
    instrument_id   INTEGER NOT NULL REFERENCES instruments(instrument_id),
    snapshot_time   TIMESTAMPTZ NOT NULL,
    expiry          DATE NOT NULL,
    strike          NUMERIC(10,2) NOT NULL,
    option_type     VARCHAR(4) NOT NULL,   -- 'call' or 'put'
    bid             NUMERIC(10,4),
    ask             NUMERIC(10,4),
    mid             NUMERIC(10,4),
    last            NUMERIC(10,4),
    volume          INTEGER,
    open_interest   INTEGER,
    implied_vol     NUMERIC(8,6),
    delta           NUMERIC(8,6),
    gamma           NUMERIC(8,6),
    theta           NUMERIC(8,6),
    vega            NUMERIC(8,6),
    iv_rank         NUMERIC(5,2),          -- 0–100 percentile
    underlying_price NUMERIC(12,4),
    source          VARCHAR(20) NOT NULL,
    PRIMARY KEY (snapshot_id, snapshot_time)
) PARTITION BY RANGE (snapshot_time);

CREATE INDEX idx_opt_snap_lookup ON option_snapshots(instrument_id, expiry, strike, option_type, snapshot_time DESC);

CREATE TABLE iv_surface (
    surface_id      BIGSERIAL PRIMARY KEY,
    instrument_id   INTEGER NOT NULL REFERENCES instruments(instrument_id),
    surface_date    DATE NOT NULL,
    expiry          DATE NOT NULL,
    strike          NUMERIC(10,2) NOT NULL,
    option_type     VARCHAR(4) NOT NULL,
    implied_vol     NUMERIC(8,6) NOT NULL,
    source          VARCHAR(20) NOT NULL,  -- 'cboe', 'polygon', 'computed'
    created_at      TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX idx_iv_surface_lookup ON iv_surface(instrument_id, surface_date, expiry);

-- ------------------------------------------------------------
-- 4. FEATURE STORE
-- ------------------------------------------------------------

CREATE TABLE features (
    feature_id      BIGSERIAL PRIMARY KEY,
    instrument_id   INTEGER NOT NULL REFERENCES instruments(instrument_id),
    feature_time    TIMESTAMPTZ NOT NULL,
    timeframe       VARCHAR(5) NOT NULL,
    feature_name    VARCHAR(50) NOT NULL,
    feature_value   NUMERIC(16,8) NOT NULL,
    adj_version     INTEGER DEFAULT 1,     -- increments when corporate action re-adjusts
    created_at      TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX idx_features_lookup ON features(instrument_id, feature_name, feature_time DESC);

-- Alternative: store features as JSONB blob per (instrument, timeframe, time)
-- for bulk reads — benchmark both approaches in Phase 1
CREATE TABLE feature_vectors (
    vector_id       BIGSERIAL PRIMARY KEY,
    instrument_id   INTEGER NOT NULL REFERENCES instruments(instrument_id),
    feature_time    TIMESTAMPTZ NOT NULL,
    timeframe       VARCHAR(5) NOT NULL,
    features        JSONB NOT NULL,        -- {"rsi_14": 55.2, "macd": 0.45, ...}
    adj_version     INTEGER DEFAULT 1,
    UNIQUE(instrument_id, timeframe, feature_time)
);

-- ------------------------------------------------------------
-- 5. TRADING — populated from Phase 4 onward, schema built now
-- ------------------------------------------------------------

CREATE TABLE trades (
    trade_id        SERIAL PRIMARY KEY,
    instrument_id   INTEGER NOT NULL REFERENCES instruments(instrument_id),
    option_contract VARCHAR(50),           -- OCC symbol or IBKR conId
    direction       VARCHAR(5) NOT NULL,   -- 'long' or 'short'
    option_type     VARCHAR(4),            -- 'call' or 'put'
    strike          NUMERIC(10,2),
    expiry          DATE,
    dte_at_entry    INTEGER,
    entry_time      TIMESTAMPTZ NOT NULL,
    exit_time       TIMESTAMPTZ,
    entry_price     NUMERIC(10,4) NOT NULL, -- actual fill price (ask side)
    exit_price      NUMERIC(10,4),          -- actual fill price (bid side)
    contracts       INTEGER NOT NULL,
    planned_risk    NUMERIC(10,2),          -- risk budget allocated
    actual_pnl      NUMERIC(10,2),
    slippage_entry  NUMERIC(10,4),          -- fill vs mid at signal time
    slippage_exit   NUMERIC(10,4),
    stop_type_hit   VARCHAR(20),            -- 'atr', 'premium_decay', 'trailing', 'manual'
    status          VARCHAR(20) NOT NULL DEFAULT 'open', -- 'open', 'closed', 'cancelled'
    -- Context at time of trade
    regime          VARCHAR(20),
    ml_confidence   NUMERIC(5,4),
    ensemble_score  NUMERIC(5,4),
    alpha_score     NUMERIC(10,6),          -- portfolio construction score
    models_agreeing INTEGER,                -- how many specialist models agreed
    fingerprint     JSONB,                  -- Rule 2 setup fingerprint
    vix_at_entry    NUMERIC(6,2),
    iv_rank_at_entry NUMERIC(5,2),
    -- Attribution
    signal_source   VARCHAR(20),            -- 'model_a', 'model_b', 'ensemble', etc.
    blocked_reason  VARCHAR(100),           -- NULL if executed; reason if blocked by construction
    created_at      TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE trade_legs (
    leg_id          SERIAL PRIMARY KEY,
    trade_id        INTEGER REFERENCES trades(trade_id),
    leg_type        VARCHAR(10) NOT NULL,   -- 'entry_1' (50%), 'pyramid_2' (30%), 'pyramid_3' (20%), 'exit'
    fill_time       TIMESTAMPTZ NOT NULL,
    fill_price      NUMERIC(10,4) NOT NULL,
    contracts       INTEGER NOT NULL,
    order_type      VARCHAR(20),            -- 'marketable_limit', 'passive_limit', 'cancel'
    perm_id         BIGINT,                 -- IBKR permanent order ID
    con_id          BIGINT,                 -- IBKR contract ID
    is_day_trade    BOOLEAN DEFAULT FALSE,  -- PDT tracking
    created_at      TIMESTAMPTZ DEFAULT NOW()
);

-- ------------------------------------------------------------
-- 6. RISK STATE — real-time state persisted for crash recovery
-- ------------------------------------------------------------

CREATE TABLE daily_state (
    state_date      DATE PRIMARY KEY,
    realized_pnl    NUMERIC(10,2) DEFAULT 0,
    unrealized_pnl  NUMERIC(10,2) DEFAULT 0,
    kill_switch_pnl NUMERIC(10,2) DEFAULT 0, -- realized + min(unrealized, 0)
    day_trade_count INTEGER DEFAULT 0,
    streak_count    INTEGER DEFAULT 0,        -- positive = wins, negative = losses
    protect_mode    BOOLEAN DEFAULT FALSE,
    swing_only_mode BOOLEAN DEFAULT FALSE,
    regime          VARCHAR(20),
    account_peak    NUMERIC(12,2),            -- for drawdown ladder
    account_value   NUMERIC(12,2),
    drawdown_pct    NUMERIC(5,2) DEFAULT 0
);

CREATE TABLE pdt_trades (
    pdt_id          SERIAL PRIMARY KEY,
    con_id          BIGINT NOT NULL,
    open_date       DATE NOT NULL,
    close_date      DATE,                     -- NULL until same-day close (= day trade)
    is_day_trade    BOOLEAN DEFAULT FALSE,
    rolling_window_start DATE                 -- oldest date in 5-business-day window
);

-- ------------------------------------------------------------
-- 7. MONITORING & ATTRIBUTION — Phase 5 tables, schema now
-- ------------------------------------------------------------

CREATE TABLE attribution_model (
    attr_id         SERIAL PRIMARY KEY,
    week_ending     DATE NOT NULL,
    model_name      VARCHAR(20) NOT NULL,     -- 'model_a', 'model_b', 'model_c', 'model_d', 'ensemble'
    trade_count     INTEGER,
    total_pnl       NUMERIC(10,2),
    win_rate        NUMERIC(5,4),
    avg_confidence  NUMERIC(5,4)
);

CREATE TABLE attribution_regime (
    attr_id         SERIAL PRIMARY KEY,
    week_ending     DATE NOT NULL,
    regime          VARCHAR(20) NOT NULL,
    trade_count     INTEGER,
    total_pnl       NUMERIC(10,2),
    win_rate        NUMERIC(5,4),
    avg_position_size NUMERIC(5,2)
);

CREATE TABLE attribution_slippage (
    attr_id         SERIAL PRIMARY KEY,
    trade_id        INTEGER REFERENCES trades(trade_id),
    expected_fill   NUMERIC(10,4),
    actual_fill     NUMERIC(10,4),
    slippage_bps    NUMERIC(8,4),
    spread_at_signal NUMERIC(10,4),
    spread_at_fill  NUMERIC(10,4)
);

CREATE TABLE attribution_construction (
    attr_id         SERIAL PRIMARY KEY,
    signal_time     TIMESTAMPTZ NOT NULL,
    instrument_id   INTEGER REFERENCES instruments(instrument_id),
    alpha_score     NUMERIC(10,6),
    action          VARCHAR(20) NOT NULL,     -- 'allocated', 'blocked'
    blocked_reason  VARCHAR(100),             -- 'sector_limit', 'beta_cap', 'correlation', etc.
    hypothetical_pnl NUMERIC(10,2)            -- what would have happened (filled in post-hoc)
);
```

---

## Core Data Classes (`core/models.py`)

These are the shared data structures that cross module boundaries. Every module speaks this language — no raw dicts.

```python
from dataclasses import dataclass, field
from datetime import datetime, date
from enum import Enum
from typing import Optional

# ---- Enums ----

class Timeframe(Enum):
    M5 = "5m"
    H1 = "1h"
    D1 = "1d"

class Regime(Enum):
    TRENDING = "trending"
    MEAN_REVERSION = "mean_reversion"
    HIGH_VOL = "high_vol"
    LOW_VOL = "low_vol"
    CRISIS = "crisis"

class Direction(Enum):
    LONG = "long"
    SHORT = "short"

class OptionType(Enum):
    CALL = "call"
    PUT = "put"

class OrderAction(Enum):
    MARKETABLE_LIMIT = "marketable_limit"
    PASSIVE_LIMIT = "passive_limit"
    CANCEL = "cancel"
    DO_NOT_COMPLETE = "do_not_complete"

class StopType(Enum):
    ATR = "atr"
    PREMIUM_DECAY = "premium_decay"
    TRAILING = "trailing"

# ---- Data Classes ----

@dataclass
class Bar:
    instrument_id: int
    ticker: str
    timeframe: Timeframe
    bar_time: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int
    vwap: Optional[float] = None
    adj_factor: float = 1.0

@dataclass
class OptionQuote:
    instrument_id: int
    ticker: str
    snapshot_time: datetime
    expiry: date
    strike: float
    option_type: OptionType
    bid: float
    ask: float
    mid: float
    volume: int
    open_interest: int
    implied_vol: float
    delta: float
    gamma: float
    theta: float
    vega: float
    iv_rank: float
    underlying_price: float

@dataclass
class Signal:
    """Output of the signal gate — a qualified trade candidate."""
    instrument_id: int
    ticker: str
    direction: Direction
    option_type: OptionType
    strike: float
    expiry: date
    dte: int
    ml_confidence: float
    confirming_indicators: list[str]
    expected_return: Optional[float]   # None in Phase 2, populated Phase 2b+
    risk_score: float
    execution_cost: float
    alpha_score: float
    regime: Regime
    fingerprint: dict
    signal_time: datetime

@dataclass
class RiskState:
    """Snapshot of current risk state — rebuilt on reconnect."""
    account_value: float
    account_peak: float
    drawdown_pct: float
    daily_realized_pnl: float
    daily_unrealized_pnl: float
    kill_switch_pnl: float        # realized + min(unrealized, 0)
    day_trade_count: int
    streak_count: int
    protect_mode: bool
    swing_only_mode: bool
    open_positions: int
    portfolio_beta: float
    sector_exposure: dict[str, int]   # sector → position count
    correlation_matrix: dict          # simplified representation

@dataclass
class ConnectionState:
    """IBKR connection health — updated by watchdog."""
    connected: bool
    last_heartbeat: datetime
    reconnect_count: int
    missed_heartbeats: int
    last_disconnect: Optional[datetime] = None
    offline_fills_pending: int = 0
```

---

## Internal Event Bus (`core/events.py`)

The event bus is how modules communicate without tight coupling. The kill switch doesn't import the order manager — it publishes a `KILL_SWITCH_TRIGGERED` event, and the order manager subscribes.

```
Events published:
    FILL_RECEIVED         → kill switch, PDT counter, P&L tracker, slippage logger
    POSITION_UPDATED      → kill switch, portfolio risk, drawdown tracker
    KILL_SWITCH_TRIGGERED  → order manager (cancel all), telegram alerts
    REGIME_CHANGED        → signal gate, position sizer, dashboard
    CONNECTION_LOST       → watchdog, telegram alerts
    CONNECTION_RESTORED   → order manager (reconcile), stop manager (re-arm)
    CORPORATE_ACTION      → data normalizer, feature pipeline (re-adjust)
    PDT_LIMIT_REACHED     → signal gate (swing-only mode), telegram alerts
    PROTECT_MODE_ENTERED  → signal gate (block new entries), telegram alerts
    DAILY_RESET           → streak counter, PDT window roll, daily state reset

Subscription pattern:
    event_bus.subscribe(EventType.FILL_RECEIVED, kill_switch.on_fill)
    event_bus.subscribe(EventType.FILL_RECEIVED, pdt_counter.on_fill)
    event_bus.publish(EventType.FILL_RECEIVED, fill_data)
```

---

## Phase 1 — Task Breakdown

Phase 1 is the data pipeline + infrastructure. Nothing here involves ML, signals, or trading logic — only the foundation they depend on.

**Estimated duration: 3–4 weeks** (the design doc says 2 weeks — that's optimistic given the hard constraints).

### Dependency Graph

```
Task 0: Project Scaffolding
    │
    ├──► Task 1: PostgreSQL Schema + Docker
    │       │
    │       ├──► Task 4: Corporate Action Pipeline (needs DB)
    │       │       │
    │       │       └──► Task 6: Data Normalizer (needs adj factors)
    │       │               │
    │       │               └──► Task 7: Feature Engineering Pipeline
    │       │
    │       └──► Task 5: Historical Data Backfill (needs DB)
    │
    ├──► Task 2: IBKR Connection + Watchdog
    │       │
    │       ├──► Task 3: PDT Counter (needs reliable fills)
    │       │
    │       └──► Task 5b: Market Data Pipeline (needs connection)
    │              │
    │              └──► Task 7: Feature Engineering Pipeline
    │
    └──► Task 8: Polygon.io Client (independent)
```

---

### Task 0 — Project Scaffolding
**Duration:** 0.5 days  
**Dependencies:** None  
**Blocks:** Everything

| Sub-task | Description | Acceptance criteria |
|---|---|---|
| 0.1 | Create directory structure as defined above | All directories exist, `__init__.py` files present |
| 0.2 | Create `requirements.txt` with pinned versions | `ib_insync==0.9.86`, `asyncio`, `asyncpg`, `sqlalchemy`, `pandas`, `numpy`, `pyyaml`, `python-telegram-bot`, `requests` (Polygon), `py_vollib` |
| 0.3 | Create `docker-compose.yml` with PostgreSQL 16 | `docker-compose up` starts PostgreSQL, accessible on localhost:5432 |
| 0.4 | Create `config/settings.py` with all configuration | Single source of truth: IBKR host/port/clientId, DB connection string, Polygon API key, watchlist params, risk params, all magic numbers from the rulebook |
| 0.5 | Create `config/settings.yaml` with dev/paper/live profiles | `mode: paper` loads paper trading config; `mode: live` loads live config with stricter limits |
| 0.6 | Create `core/models.py` with all data classes | All dataclasses from the schema above, importable |
| 0.7 | Create `core/events.py` event bus | Publish/subscribe pattern working with test events |
| 0.8 | Create `core/clock.py` market calendar | `is_market_open()`, `next_market_open()`, `is_first_30_min()`, `is_last_15_min()`, holidays through 2027 |

**Config values to define (all magic numbers from the rulebook, centralized):**

```yaml
# config/settings.yaml
mode: paper  # paper | live

ibkr:
  host: "127.0.0.1"
  port: 7497          # 7497=paper TWS, 7496=live TWS, 4002=paper gateway, 4001=live gateway
  client_id: 1
  max_data_lines: 100
  snapshot_scan_size: 50
  greeks_stream_size: 8
  persistent_stream_size: 3
  watchdog_interval_sec: 5
  reconnect_delay_sec: 1.5

database:
  host: "localhost"
  port: 5432
  name: "trading_bot"
  user: "bot"
  password: "${DB_PASSWORD}"

polygon:
  api_key: "${POLYGON_API_KEY}"
  news_poll_interval_sec: 300

risk:
  max_risk_per_trade_pct: 0.01        # 1%
  daily_loss_cap_pct: 0.015           # 1.5%
  daily_protect_trigger_usd: 500
  max_open_positions: 5
  max_per_sector: 2
  max_correlated_positions: 3
  correlation_block_threshold: 0.75
  correlation_resume_threshold: 0.65
  portfolio_beta_cap: 2.0
  max_premium_at_risk_pct: 0.08       # 8%
  max_daily_slippage_pct: 0.005       # 0.5%
  pdt_limit: 3
  account_min_for_no_pdt: 25000

sizing:
  streak_scale:
    loss_2: 0.75
    loss_3: 0.50
    loss_4_plus: 0.25
    win_3: 1.0
    win_5_plus: 1.25
  drawdown_ladder:
    pct_5: 0.75        # 25% size reduction
    pct_8: 0.50        # 50% size reduction
    pct_10: 0          # pause 3 days
    pct_15: -1          # full stop — manual review

options:
  min_dte: 7
  preferred_dte_min: 14
  preferred_dte_max: 30
  min_open_interest: 500
  max_spread_pct: 0.10               # 10% of premium
  max_spread_abs: 0.15               # $0.15
  min_daily_volume: 100
  premium_decay_stop_pct: 0.40       # 40% stop

signals:
  ml_confidence_threshold: 0.60
  min_confirming_indicators: 2
  min_rr_ratio: 3.0
  min_rr_ratio_swing: 5.0
  min_edge_multiplier: 2.0           # expected return >= 2x execution cost
  min_pattern_win_rate: 0.55
  min_pattern_occurrences: 30

regime:
  adx_trending_threshold: 25
  adx_mean_rev_threshold: 20
  hurst_trending_threshold: 0.55
  hurst_mean_rev_threshold: 0.45
  vix_crisis_percentile: 90
  vix_high_vol_percentile: 70
  vix_low_vol_percentile: 20
  update_interval_min: 30

market_hours:
  no_trade_open_min: 30               # first 30 min
  no_trade_close_min: 15              # last 15 min
  pre_market_scan_time: "08:30"
  protect_mode_override_ml: 0.75
```

---

### Task 1 — PostgreSQL Schema + Docker Setup
**Duration:** 1 day  
**Dependencies:** Task 0  
**Blocks:** Tasks 4, 5, 6, 7

| Sub-task | Description | Acceptance criteria |
|---|---|---|
| 1.1 | Write `docker-compose.yml` with PostgreSQL 16 + volume persistence | `docker-compose up -d` starts DB, data survives container restart |
| 1.2 | Write `db/schema.sql` from schema above | All tables, indexes, and partitions created on fresh DB |
| 1.3 | Write partition generation script | Generates monthly partitions for `bars` and `option_snapshots` for next 12 months |
| 1.4 | Write `db/connection.py` with asyncpg connection pool | Pool created on startup, `async with db.connection() as conn` pattern works |
| 1.5 | Write `scripts/init_db.py` | Runs schema.sql, creates partitions, seeds `instruments` table with S&P 500 tickers + GICS sector mapping |
| 1.6 | Write seed script for instruments table | Load S&P 500 constituents with GICS sectors — static CSV or fetched from a reference source |

**Decision: Feature store format**  
The schema includes both a normalized `features` table and a JSONB `feature_vectors` table. In Task 1, build both. During Task 7 (feature pipeline), benchmark read performance of each. The JSONB approach is likely faster for bulk reads during model training (one row per ticker per timestamp vs N rows), but the normalized approach is better for IC monitoring (query a single feature across all tickers). Keep both — write to JSONB for training, write to normalized for monitoring.

---

### Task 2 — IBKR Connection + Watchdog + Reconnect Infrastructure
**Duration:** 3–4 days  
**Dependencies:** Task 0  
**Blocks:** Tasks 3, 5b

This is the highest-risk task in Phase 1. The watchdog must be rock-solid because every risk rule depends on knowing the connection is alive.

| Sub-task | Description | Acceptance criteria |
|---|---|---|
| 2.1 | Write `data/ibkr_connector.py` — basic connection | Connects to TWS paper account, prints account summary, disconnects cleanly |
| 2.2 | Implement asyncio event loop integration | `ib_insync` runs inside asyncio loop, no blocking calls, `ib.run()` or `ib.connect()` + manual loop |
| 2.3 | Build `ConnectionState` tracking | Tracks `connected`, `last_heartbeat`, `reconnect_count` — updated on every heartbeat |
| 2.4 | Build async watchdog coroutine | Runs `await asyncio.sleep(5)` loop, detects `ib.isConnected() == False`, calls reconnect. **Must be asyncio coroutine, not thread** (per Grok bug fix). |
| 2.5 | Build `reconnect_and_sync()` | 4-step reconnect: `reqOpenOrders()` → `reqAllOpenOrders()` → `reqPositions()` → `reqExecutions()`. Rebuilds `order_map` (keyed by `permId`) and `position_map` (keyed by `conId`). |
| 2.6 | Build offline fill reconciliation | After reconnect, compare `ib.positions()` vs internal `position_map`. Any delta = offline fill. Log as `reconciled_offline_fill`. Update P&L, streak counter. |
| 2.7 | Publish `CONNECTION_LOST` / `CONNECTION_RESTORED` events | Event bus fires on disconnect detection and on successful reconnect |
| 2.8 | Test: simulate disconnect | Kill TWS mid-session, verify watchdog detects within 5 seconds, reconnects, rebuilds state. Manual test — document the procedure. |
| 2.9 | Verify TWS setting | Document that "Maintain and resubmit orders when connection is restored" must be enabled in TWS API settings. Add startup check if possible. |

**Critical implementation note:**  
The `order_map` must be keyed by `permId` (server-assigned, globally unique, survives reconnects), NOT by `orderId` (client-local, can be reused across sessions). This was called out in the Grok review and is easy to get wrong.

```python
# CORRECT
order_map: dict[int, Trade] = {}   # permId → Trade

# WRONG — will break on reconnect
order_map: dict[int, Trade] = {}   # orderId → Trade
```

---

### Task 3 — PDT Day Trade Counter + Swing-Only Fallback
**Duration:** 2 days  
**Dependencies:** Task 2 (needs reliable fill tracking)  
**Blocks:** None directly (but must exist before live trading)

| Sub-task | Description | Acceptance criteria |
|---|---|---|
| 3.1 | Write `risk/pdt_counter.py` | Subscribes to `FILL_RECEIVED` events. Tracks `today_open_legs` dict (conId → entry_date). Detects same-day round trips. |
| 3.2 | Implement rolling 5-business-day window | Maintains count of day trades in rolling window. Uses market calendar (not just weekdays — must exclude holidays). |
| 3.3 | Implement swing-only fallback mode | When `day_trade_count >= PDT_LIMIT` and `account_value < 25000`: publish `PDT_LIMIT_REACHED`, set `swing_only_mode = True`. Block all intraday signals. Only DTE ≥ 7 entries allowed. Block same-day exits unless stop triggered. |
| 3.4 | Persist PDT state to `pdt_trades` table | Survives restart. On startup, rebuild count from DB for current rolling window. |
| 3.5 | Daily reset logic | At midnight ET, roll the window forward. If oldest day trade exits the 5-day window, decrement count. If count drops below limit, publish event to exit swing-only mode. |
| 3.6 | Write unit tests | Test: 3 day trades → swing mode activates. Test: day trade rolls out of window → mode deactivates. Test: holiday handling. Test: overnight hold does not count as day trade. |

**Implementation detail from design doc:**
```python
# eventkit += syntax, NOT decorator — ib_insync uses eventkit
ib.execDetailsEvent += on_fill   # CORRECT
# @ib.execDetailsEvent            # WRONG — does not work in ib_insync
```

---

### Task 4 — Corporate Action Adjustment Pipeline
**Duration:** 2 days  
**Dependencies:** Task 1 (needs DB)  
**Blocks:** Task 6 (normalizer needs adjusted data)

| Sub-task | Description | Acceptance criteria |
|---|---|---|
| 4.1 | Subscribe to IBKR corporate action events | `wshEvent` callback captures splits, dividends, reverse splits, spinoffs. Raw payload stored to `corporate_actions` table. |
| 4.2 | Build adjustment factor calculator | For splits: multiply all pre-split OHLCV by factor. For dividends: adjust close only. Store cumulative factor per bar. |
| 4.3 | Build retroactive adjustment runner | Given a new corporate action, scan all `bars` rows for that instrument prior to action date, apply adjustment factor, update `adj_factor` column. |
| 4.4 | Increment `adj_version` in feature store | After adjustment, bump `adj_version` so feature pipeline knows to regenerate features for affected bars. |
| 4.5 | Startup check | On bot startup, query IBKR for any corporate actions that occurred while offline. Run adjustments before any feature generation. |
| 4.6 | Write unit tests | Test: 2-for-1 split correctly halves all pre-split prices and doubles volumes. Test: adjustment is idempotent (running twice doesn't double-adjust). |

**Why this matters (from design doc):** One 2-for-1 split on unadjusted bars poisons every EMA, Bollinger Band, RSI, and Minervini Stage 2/4 filter silently. The bot would trade on garbage data with no error raised.

---

### Task 5 — Historical Data Backfill
**Duration:** 2 days  
**Dependencies:** Task 1 (needs DB), Task 4 (adjustments should be in place)

| Sub-task | Description | Acceptance criteria |
|---|---|---|
| 5.1 | Write `data/historical.py` — OHLCV backfill | Fetch 2 years of daily bars + 6 months of 1h bars + 30 days of 5m bars per watchlist ticker. Source: yfinance for daily, Polygon.io for intraday (if available), IBKR historical for remainder. |
| 5.2 | Apply corporate action adjustments to historical data | Any historical splits/dividends already in the data must be verified. Cross-check yfinance adjusted close vs raw close to detect unadjusted data. |
| 5.3 | Write `data/historical.py` — IV surface backfill | Acquire historical IV surface data from CBOE DataShop or Polygon.io historical options. Store to `iv_surface` table. Minimum: 1 year of weekly snapshots for top 20 tickers. |
| 5.4 | Write `scripts/seed_historical.py` | Runnable script that backfills all historical data for the full watchlist. Idempotent — can be re-run without duplicating data. |
| 5.5 | Data quality checks | After backfill: no gaps > 1 bar in daily data (exclude weekends/holidays), no negative prices, no zero volumes on trading days, adjustment factors consistent with known splits. |

**Data volume estimate:**
- 50 tickers × 2 years daily = ~25,000 bars
- 50 tickers × 6 months 1h bars ≈ 390,000 bars
- 10 tickers × 30 days 5m bars ≈ 234,000 bars
- IV surface: 20 tickers × 52 weeks × ~50 strikes × 2 types = ~104,000 rows

This fits comfortably in PostgreSQL without special optimization.

---

### Task 5b — Three-Stage Market Data Pipeline (Live)
**Duration:** 3–4 days  
**Dependencies:** Task 2 (needs IBKR connection), Task 1 (needs DB)  
**Blocks:** Task 7

| Sub-task | Description | Acceptance criteria |
|---|---|---|
| 5b.1 | Write `data/market_data.py` — Stage 1 snapshot scan | Iterate watchlist (up to 50 tickers), call `reqMktData(snapshot=True)` with 200ms pacing. Extract price, volume, spread. Cancel immediately after each. **Consumes 0 persistent data lines.** |
| 5b.2 | Build ticker ranking logic from snapshot | Rank tickers by signal potential (price vs MAs from stored bars + live snapshot price + volume surge). Select top 8 for Stage 2. |
| 5b.3 | Write `data/options_chain.py` — Stage 2 Greeks streaming | For top 8 candidates: call `reqSecDefOptParams()` (no data lines consumed) to get chain. Stream promising strikes with `reqMktData(snapshot=False, genericTickList='100')`. Wait ~1s for Greeks to populate. Extract delta, gamma, IV rank, OI. Cancel after qualifying. |
| 5b.4 | Build strike selection logic | Select strikes by: DTE 14–30, delta 0.30–0.50 for directional, OI ≥ 500, spread within limits. Return top 3 contracts. |
| 5b.5 | Write Stage 3 persistent streaming | For final 3 contracts: `reqMktData(snapshot=False)` held open. Stream live Greeks + bid/ask. These consume persistent data lines. Track line count to stay within budget. |
| 5b.6 | Build data line accounting | Track how many persistent lines are in use. Hard block at 90 lines (leaving 10 for TWS GUI overhead). Log current usage every scan cycle. |
| 5b.7 | Build bar aggregator | Aggregate live ticks into 5m bars. Store completed bars to `bars` table. Handle partial bars at market open/close. |
| 5b.8 | Build options snapshot writer | Write live options data to `option_snapshots` table at configurable interval (every 5 min during market hours). |
| 5b.9 | Write integration test | Run full 3-stage pipeline on paper account for 1 hour. Verify: snapshots complete without error, Greeks populate on Stage 2, persistent streams maintain connection, bars written to DB, no data line leaks (lines are always cancelled when no longer needed). |

**Critical constraint from design doc:** Snapshot mode (`reqMktData(snapshot=True)`) cannot return generic tick types including Greeks (tick 100). Greeks require streaming mode. This is why Stage 2 exists — you can't skip directly from snapshot to persistent streaming without a Greeks qualification step.

---

### Task 6 — Data Normalizer
**Duration:** 1 day  
**Dependencies:** Task 4 (needs corporate action pipeline)

| Sub-task | Description | Acceptance criteria |
|---|---|---|
| 6.1 | Write `data/normalizer.py` — canonical bar format | Single function: raw bars from any source (IBKR, Polygon, yfinance) → `Bar` dataclass with adjustment applied. Timezone normalized to UTC. |
| 6.2 | Source priority logic | If multiple sources have the same bar, priority: IBKR > Polygon > yfinance. Log conflicts. |
| 6.3 | Adjustment application | Every bar read from DB is returned with current cumulative `adj_factor` applied. Raw bars are never exposed to downstream modules. |
| 6.4 | Write unit tests | Test: same raw bar from 3 sources produces identical normalized output. Test: corporate action adjustment correctly modifies historical bars. |

---

### Task 7 — Feature Engineering Pipeline
**Duration:** 3–4 days  
**Dependencies:** Task 5 (needs historical data), Task 5b (needs live data), Task 6 (needs normalized bars)

| Sub-task | Description | Acceptance criteria |
|---|---|---|
| 7.1 | Write `features/technical.py` — Model A features | RSI(14), MACD(12/26/9), EMA 9/21/50/200, EMA alignment score, volume surge ratio (vs 20-day avg), price vs all MAs, ATR(14), ATR direction. All computed from normalized bars. |
| 7.2 | Write `features/options_features.py` — Model B features | IV rank (52-week percentile), put/call ratio, OI change 1-day, unusual flow (vs 20-day avg), delta/gamma at strike, options volume vs OI ratio. Computed from `option_snapshots` table. |
| 7.3 | Write `features/regime_features.py` — Model C+D features | **Model C:** VIX percentile (52-week), realized vol ratio (vs 30-day avg), ATR expansion/contraction, VIX term structure slope. **Model D:** Bollinger Band z-score, RSI extremes flags, VWAP deviation %, price vs 20-day MA, stochastic oscillator. |
| 7.4 | Write `features/pipeline.py` — orchestrator | Given a ticker and timestamp, produce a complete feature vector across all 4 model groups. Write to both `features` (normalized) and `feature_vectors` (JSONB) tables. |
| 7.5 | Hurst exponent implementation | Rolling 60-day Hurst exponent calculation. This is nontrivial — use R/S analysis method. Validate against known trending (Hurst > 0.55) and mean-reverting (Hurst < 0.45) periods. |
| 7.6 | Market breadth feature | % of S&P 500 stocks above 50-day MA. Requires daily scan of all 500 tickers (can use stored daily bars, not live data). |
| 7.7 | Run feature pipeline on historical data | Generate features for full 2-year historical dataset. Verify no NaN gaps after warmup period (200 bars for 200-day MA). |
| 7.8 | Benchmark feature store read performance | Compare read time: normalized `features` table vs JSONB `feature_vectors` for a training-sized query (50 tickers × 1 year × daily). Document results for Phase 2 decision. |

**Warmup periods per feature (no valid signal before this many bars):**

| Feature | Warmup bars (daily) | Notes |
|---|---|---|
| EMA 200 | 200 | Longest MA in the system |
| RSI(14) | 15 | 14 periods + 1 |
| MACD(12/26/9) | 35 | 26 + 9 signal line |
| Bollinger(20) | 20 | |
| ATR(14) | 15 | |
| IV Rank (52-week) | 252 | 1 year of trading days |
| Hurst (60-day) | 60 | |
| VIX percentile (52-week) | 252 | |

The feature pipeline must track the maximum warmup needed per ticker and refuse to generate signals until all required features have valid data.

---

### Task 8 — Polygon.io Client
**Duration:** 1 day  
**Dependencies:** Task 0 (independent)

| Sub-task | Description | Acceptance criteria |
|---|---|---|
| 8.1 | Write `data/polygon_client.py` — news feed | Poll Polygon.io news endpoint every 5 min. Store headline, ticker, sentiment score, timestamp. |
| 8.2 | Build sentiment scoring | NLP sentiment score per ticker per time window. Simple approach: Polygon returns pre-scored sentiment if available; otherwise, keyword-based scoring as fallback. |
| 8.3 | Historical tick data fetch | Function to pull historical OHLCV from Polygon when IBKR historical is unavailable or rate-limited. |
| 8.4 | Rate limit handling | Polygon free tier: 5 calls/min. Paid tier: higher. Implement rate limiter with backoff. |

---

### Task 9 — Integration Testing + Smoke Test
**Duration:** 2 days  
**Dependencies:** All above tasks

| Sub-task | Description | Acceptance criteria |
|---|---|---|
| 9.1 | End-to-end data flow test | Start bot → connect to IBKR paper → run snapshot scan → promote to Stage 2 → stream Greeks → promote to Stage 3 → write bars to DB → run feature pipeline → features in DB. All in one run. |
| 9.2 | Watchdog resilience test | While 9.1 is running, kill TWS. Verify: watchdog detects, reconnects, rebuilds state, resumes data collection. No data line leaks. |
| 9.3 | Corporate action simulation | Insert a fake 2:1 split into `corporate_actions` for a test ticker. Verify: all historical bars adjusted, features regenerated, `adj_version` bumped. |
| 9.4 | PDT counter test | Simulate 3 same-day round trips via manual order placement on paper account. Verify: counter reaches 3, swing-only mode activates, intraday signals blocked. |
| 9.5 | Overnight persistence test | Start bot, run for 30 min, stop bot, restart. Verify: `daily_state` rebuilt from DB, PDT count correct, no duplicate bars in DB, feature pipeline resumes correctly. |
| 9.6 | Performance baseline | Measure: snapshot scan latency (target: < 15s for 50 tickers), Greeks streaming cycle (target: < 20s for 8 candidates), feature generation per ticker (target: < 500ms), DB write throughput. |

---

## Phase 1 Summary — Effort Estimate

| Task | Duration | Dependency |
|---|---|---|
| 0 — Scaffolding | 0.5 days | None |
| 1 — PostgreSQL + Docker | 1 day | Task 0 |
| 2 — IBKR Connection + Watchdog | 3–4 days | Task 0 |
| 3 — PDT Counter | 2 days | Task 2 |
| 4 — Corporate Actions | 2 days | Task 1 |
| 5 — Historical Backfill | 2 days | Task 1, 4 |
| 5b — Live Market Data Pipeline | 3–4 days | Task 1, 2 |
| 6 — Data Normalizer | 1 day | Task 4 |
| 7 — Feature Pipeline | 3–4 days | Task 5, 5b, 6 |
| 8 — Polygon Client | 1 day | Task 0 |
| 9 — Integration Testing | 2 days | All above |

**Critical path: Task 0 → Task 2 → Task 5b → Task 7 → Task 9**  
**Total estimated: 21–26 working days (4–5 weeks)**

The design doc estimated 2 weeks. The realistic estimate is 4–5 weeks for a solo developer, accounting for IBKR API quirks, async debugging, and the inevitable discovery of undocumented behavior in `ib_insync`. Plan for 5 weeks and be pleased if it takes 4.

---

## Phase 1 Exit Criteria (Definition of Done)

Phase 1 is complete when ALL of the following are true:

1. **IBKR paper account connected** with watchdog running — survives TWS restart without human intervention
2. **3-stage market data pipeline** running during market hours — snapshot scan → Greeks stream → persistent stream → bars in DB
3. **Historical data backfilled** — 2 years daily, 6 months 1h, 30 days 5m for full watchlist. IV surface data for top 20 tickers.
4. **Corporate action pipeline live** — new actions detected, historical bars adjusted, features regenerated automatically
5. **PDT counter tracking** — accurate count on paper account (even though paper doesn't enforce it)
6. **Feature pipeline producing valid features** — all 4 model groups generating features for live and historical data
7. **PostgreSQL storing all data** — bars, options snapshots, features, daily state, PDT trades
8. **All integration tests passing** — watchdog resilience, corporate action adjustment, PDT counter, overnight restart
9. **Performance within targets** — scan < 15s, Greeks cycle < 20s, feature gen < 500ms/ticker

**What Phase 1 does NOT include:** No ML model, no signal generation, no order placement, no risk engine, no dashboard, no Telegram alerts. Those are Phase 2–5.

---

## Notes for Phase 2 Readiness

When Phase 1 is done, Phase 2 (ML model) needs:

- Feature vectors for ≥ 1 year of daily data across the watchlist — produced by Task 7
- A labeled training dataset — **this is the first task of Phase 2**, not Phase 1. The label (stock moves > 1% in N bars) requires deciding the N horizon per DTE, which was deferred to Phase 2.
- IV surface data for backtesting stops across IV regimes — acquired in Task 5.3
- The regime classifier features (ADX, Hurst, VIX percentile, breadth) — produced by Task 7.3

Phase 1 gives Phase 2 everything it needs to start training immediately.

---

## Operations Layer (Added 2026-03-17)

### Daily Scheduler System

macOS launchd fires `scheduler.py` at 7:45 AM weekdays. Full lifecycle:

1. **Trading day check** — exits immediately on weekends/holidays
2. **Pre-market intelligence** — 8-phase `pre_market_prep.py` run (~8 min)
3. **Morning briefing** — formatted HTML Telegram message with all intelligence
4. **TWS verification** — checks IBKR port 7497, retries 10 min, alerts on failure
5. **Trading bot launch** — starts `run_paper.py` as subprocess at 9:25 AM
6. **Health monitoring** — checks subprocess every 60s, auto-restarts up to 3x
7. **Graceful shutdown** — SIGTERM after market close + 20 min buffer

### New DB Tables

- `token_usage_log` — AI API cost tracking (date, model, input/output tokens, cost, command, ticker)
- `bot_message_log` — Telegram message logging (direction, command, ticker, AI model, enrichment JSONB)

### New Config Section

```yaml
scheduler:
  pre_market_start: "07:50"
  trading_start_buffer_min: 5
  post_close_buffer_min: 20
  max_restart_attempts: 3
  pre_market_client_id: 2
  news_scan_top_n: 20
  gap_threshold_pct: 2.0
```

### Execution Wiring (run_paper.py Step 10)

The full order execution path is now wired:
1. Option chain discovery via `reqSecDefOptParams`
2. ATM strike selection in 14-30 DTE window (`_select_promising_strikes()`)
3. Live option quote streaming (~2s brief stream for bid/ask)
4. Spread-based execution policy: ≤5% marketable limit, 5-10% passive 30s timeout, >10% cancel
5. On fill: pyramid manager starts (50/30/20 split)

---

*Architecture document generated by Claude — claude.ai — March 15, 2026*
*Updated March 17, 2026 — Operations layer*
