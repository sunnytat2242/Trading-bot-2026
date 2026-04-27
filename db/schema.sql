-- ============================================================
-- AI Trading Bot — PostgreSQL Schema
-- Run once to initialize: psql -U bot -d trading_bot -f schema.sql
-- Or: docker-compose up (auto-runs via initdb.d mount)
-- ============================================================

-- ------------------------------------------------------------
-- 1. REFERENCE DATA
-- ------------------------------------------------------------

CREATE TABLE IF NOT EXISTS instruments (
    instrument_id   SERIAL PRIMARY KEY,
    ticker          VARCHAR(10) NOT NULL,
    name            VARCHAR(255),
    gics_sector     VARCHAR(100),
    gics_industry   VARCHAR(100),
    beta_to_spy     NUMERIC(6,4) DEFAULT 1.0,
    avg_option_vol  INTEGER DEFAULT 0,
    in_watchlist    BOOLEAN DEFAULT FALSE,
    created_at      TIMESTAMPTZ DEFAULT NOW(),
    updated_at      TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(ticker)
);

CREATE TABLE IF NOT EXISTS corporate_actions (
    action_id       SERIAL PRIMARY KEY,
    instrument_id   INTEGER NOT NULL REFERENCES instruments(instrument_id),
    action_date     DATE NOT NULL,
    action_type     VARCHAR(20) NOT NULL,
    factor          NUMERIC(12,6) NOT NULL,
    raw_payload     JSONB,
    applied         BOOLEAN DEFAULT FALSE,
    created_at      TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_corp_actions_lookup
    ON corporate_actions(instrument_id, action_date);

-- ------------------------------------------------------------
-- 2. MARKET DATA — OHLCV BARS (partitioned by month)
-- ------------------------------------------------------------

CREATE TABLE IF NOT EXISTS bars (
    bar_id          BIGSERIAL,
    instrument_id   INTEGER NOT NULL,
    timeframe       VARCHAR(5) NOT NULL,
    bar_time        TIMESTAMPTZ NOT NULL,
    open            NUMERIC(12,4) NOT NULL,
    high            NUMERIC(12,4) NOT NULL,
    low             NUMERIC(12,4) NOT NULL,
    close           NUMERIC(12,4) NOT NULL,
    volume          BIGINT NOT NULL,
    vwap            NUMERIC(12,4),
    adj_factor      NUMERIC(12,6) DEFAULT 1.0,
    source          VARCHAR(20) NOT NULL DEFAULT 'ibkr',
    PRIMARY KEY (bar_id, bar_time)
) PARTITION BY RANGE (bar_time);

CREATE UNIQUE INDEX IF NOT EXISTS uq_bars_instrument_timeframe_bar_time
    ON bars(instrument_id, timeframe, bar_time);

CREATE INDEX IF NOT EXISTS idx_bars_lookup
    ON bars(instrument_id, timeframe, bar_time DESC);

-- Generate monthly partitions for 2024-2027
-- (covers 2-year historical backfill + forward)
DO $$
DECLARE
    start_date DATE := '2024-01-01';
    end_date   DATE := '2028-01-01';
    curr       DATE := start_date;
    next_m     DATE;
    part_name  TEXT;
BEGIN
    WHILE curr < end_date LOOP
        next_m := curr + INTERVAL '1 month';
        part_name := 'bars_' || TO_CHAR(curr, 'YYYY_MM');
        EXECUTE format(
            'CREATE TABLE IF NOT EXISTS %I PARTITION OF bars
             FOR VALUES FROM (%L) TO (%L)',
            part_name, curr, next_m
        );
        curr := next_m;
    END LOOP;
END $$;

-- ------------------------------------------------------------
-- 3. OPTIONS DATA
-- ------------------------------------------------------------

CREATE TABLE IF NOT EXISTS option_snapshots (
    snapshot_id     BIGSERIAL,
    instrument_id   INTEGER NOT NULL,
    snapshot_time   TIMESTAMPTZ NOT NULL,
    expiry          DATE NOT NULL,
    strike          NUMERIC(10,2) NOT NULL,
    option_type     VARCHAR(4) NOT NULL,
    bid             NUMERIC(10,4),
    ask             NUMERIC(10,4),
    mid             NUMERIC(10,4),
    last            NUMERIC(10,4),
    volume          INTEGER DEFAULT 0,
    open_interest   INTEGER DEFAULT 0,
    implied_vol     NUMERIC(8,6),
    delta           NUMERIC(8,6),
    gamma           NUMERIC(8,6),
    theta           NUMERIC(8,6),
    vega            NUMERIC(8,6),
    iv_rank         NUMERIC(5,2),
    underlying_price NUMERIC(12,4),
    source          VARCHAR(20) NOT NULL DEFAULT 'ibkr',
    PRIMARY KEY (snapshot_id, snapshot_time)
) PARTITION BY RANGE (snapshot_time);

CREATE INDEX IF NOT EXISTS idx_opt_snap_lookup
    ON option_snapshots(instrument_id, expiry, strike, option_type, snapshot_time DESC);

-- Generate monthly partitions for option snapshots
DO $$
DECLARE
    start_date DATE := '2024-01-01';
    end_date   DATE := '2028-01-01';
    curr       DATE := start_date;
    next_m     DATE;
    part_name  TEXT;
BEGIN
    WHILE curr < end_date LOOP
        next_m := curr + INTERVAL '1 month';
        part_name := 'option_snapshots_' || TO_CHAR(curr, 'YYYY_MM');
        EXECUTE format(
            'CREATE TABLE IF NOT EXISTS %I PARTITION OF option_snapshots
             FOR VALUES FROM (%L) TO (%L)',
            part_name, curr, next_m
        );
        curr := next_m;
    END LOOP;
END $$;

CREATE TABLE IF NOT EXISTS iv_surface (
    surface_id      BIGSERIAL PRIMARY KEY,
    instrument_id   INTEGER NOT NULL REFERENCES instruments(instrument_id),
    surface_date    DATE NOT NULL,
    expiry          DATE NOT NULL,
    strike          NUMERIC(10,2) NOT NULL,
    option_type     VARCHAR(4) NOT NULL,
    implied_vol     NUMERIC(8,6) NOT NULL,
    source          VARCHAR(20) NOT NULL DEFAULT 'computed',
    created_at      TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_iv_surface_lookup
    ON iv_surface(instrument_id, surface_date, expiry);

-- ------------------------------------------------------------
-- 4. FEATURE STORE
-- ------------------------------------------------------------

-- Normalized: one row per feature per ticker per time
-- Used for IC monitoring (query single feature across all tickers)
CREATE TABLE IF NOT EXISTS features (
    feature_id      BIGSERIAL PRIMARY KEY,
    instrument_id   INTEGER NOT NULL,
    feature_time    TIMESTAMPTZ NOT NULL,
    timeframe       VARCHAR(5) NOT NULL,
    feature_name    VARCHAR(50) NOT NULL,
    feature_value   NUMERIC(16,8) NOT NULL,
    adj_version     INTEGER DEFAULT 1,
    created_at      TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_features_lookup
    ON features(instrument_id, feature_name, feature_time DESC);
CREATE INDEX IF NOT EXISTS idx_features_ic_monitor
    ON features(feature_name, feature_time DESC);

-- JSONB: one row per ticker per time with all features
-- Used for bulk training reads (one row = one complete sample)
CREATE TABLE IF NOT EXISTS feature_vectors (
    vector_id       BIGSERIAL PRIMARY KEY,
    instrument_id   INTEGER NOT NULL,
    feature_time    TIMESTAMPTZ NOT NULL,
    timeframe       VARCHAR(5) NOT NULL,
    features        JSONB NOT NULL,
    adj_version     INTEGER DEFAULT 1,
    UNIQUE(instrument_id, timeframe, feature_time)
);

-- ------------------------------------------------------------
-- 5. TRADING
-- ------------------------------------------------------------

CREATE TABLE IF NOT EXISTS trades (
    trade_id        SERIAL PRIMARY KEY,
    instrument_id   INTEGER NOT NULL REFERENCES instruments(instrument_id),
    option_contract VARCHAR(50),
    direction       VARCHAR(5) NOT NULL,
    option_type     VARCHAR(4),
    strike          NUMERIC(10,2),
    expiry          DATE,
    dte_at_entry    INTEGER,
    entry_time      TIMESTAMPTZ NOT NULL,
    exit_time       TIMESTAMPTZ,
    entry_price     NUMERIC(10,4) NOT NULL,
    exit_price      NUMERIC(10,4),
    contracts       INTEGER NOT NULL,
    planned_risk    NUMERIC(10,2),
    actual_pnl      NUMERIC(10,2),
    slippage_entry  NUMERIC(10,4),
    slippage_exit   NUMERIC(10,4),
    stop_type_hit   TEXT,
    status          VARCHAR(20) NOT NULL DEFAULT 'open',
    -- Context at time of trade
    regime          VARCHAR(20),
    ml_confidence   NUMERIC(5,4),
    ensemble_score  NUMERIC(5,4),
    alpha_score     NUMERIC(10,6),
    models_agreeing INTEGER,
    fingerprint     JSONB,
    vix_at_entry    NUMERIC(6,2),
    iv_rank_at_entry NUMERIC(5,2),
    signal_source   VARCHAR(20),
    blocked_reason  VARCHAR(100),
    is_reversal_trade BOOLEAN DEFAULT FALSE,
    created_at      TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_trades_status ON trades(status);
CREATE INDEX IF NOT EXISTS idx_trades_date ON trades(entry_time DESC);

CREATE TABLE IF NOT EXISTS trade_legs (
    leg_id          SERIAL PRIMARY KEY,
    trade_id        INTEGER REFERENCES trades(trade_id),
    leg_type        VARCHAR(20) NOT NULL,
    fill_time       TIMESTAMPTZ NOT NULL,
    fill_price      NUMERIC(10,4) NOT NULL,
    contracts       INTEGER NOT NULL,
    order_type      VARCHAR(20),
    perm_id         BIGINT,
    con_id          BIGINT,
    is_day_trade    BOOLEAN DEFAULT FALSE,
    created_at      TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_trade_legs_trade ON trade_legs(trade_id);
CREATE INDEX IF NOT EXISTS idx_trade_legs_perm ON trade_legs(perm_id);

CREATE TABLE IF NOT EXISTS trade_structures (
    structure_id     BIGSERIAL PRIMARY KEY,
    trade_id         INTEGER NOT NULL UNIQUE REFERENCES trades(trade_id) ON DELETE CASCADE,
    family           TEXT NOT NULL,
    template_id      TEXT NOT NULL,
    execution_mode   TEXT NOT NULL,
    execution_ready  BOOLEAN NOT NULL DEFAULT FALSE,
    live_behavior    TEXT NOT NULL DEFAULT 'legacy_fallback',
    underlying_ticker TEXT,
    state            TEXT,
    expression_type  TEXT,
    legacy_execution_fallback TEXT,
    confidence       NUMERIC(12,6),
    target_dte_min   INTEGER,
    target_dte_max   INTEGER,
    reason_codes     JSONB NOT NULL DEFAULT '[]'::jsonb,
    metadata         JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_trade_structures_trade ON trade_structures(trade_id);

CREATE TABLE IF NOT EXISTS trade_structure_legs (
    structure_leg_id BIGSERIAL PRIMARY KEY,
    structure_id     BIGINT NOT NULL REFERENCES trade_structures(structure_id) ON DELETE CASCADE,
    leg_id           TEXT NOT NULL,
    action           TEXT NOT NULL,
    "right"          TEXT NOT NULL,
    quantity_ratio   INTEGER NOT NULL DEFAULT 1,
    role             TEXT,
    target_delta     NUMERIC(12,6),
    target_width     NUMERIC(12,6),
    metadata         JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_trade_structure_legs_structure
    ON trade_structure_legs(structure_id);

CREATE TABLE IF NOT EXISTS order_attempts (
    attempt_id       BIGSERIAL PRIMARY KEY,
    trade_id         INTEGER REFERENCES trades(trade_id),
    ticker           TEXT NOT NULL,
    broker_order_id  TEXT,
    action           TEXT NOT NULL,
    asset_class      TEXT NOT NULL,
    status           TEXT NOT NULL,
    requested_qty    INTEGER NOT NULL DEFAULT 0,
    filled_qty       INTEGER NOT NULL DEFAULT 0,
    limit_price      NUMERIC(12,4),
    fill_price       NUMERIC(12,4),
    reason           TEXT,
    payload          JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_order_attempts_trade ON order_attempts(trade_id);
CREATE INDEX IF NOT EXISTS idx_order_attempts_ticker_created
    ON order_attempts(ticker, created_at DESC);

CREATE TABLE IF NOT EXISTS service_heartbeats (
    heartbeat_id BIGSERIAL PRIMARY KEY,
    service_name TEXT NOT NULL,
    pid INTEGER,
    status TEXT NOT NULL,
    heartbeat_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    details JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS idx_service_heartbeats_service_time
    ON service_heartbeats(service_name, heartbeat_at DESC);

CREATE TABLE IF NOT EXISTS service_events (
    event_id BIGSERIAL PRIMARY KEY,
    service_name TEXT NOT NULL,
    severity TEXT NOT NULL,
    event_type TEXT NOT NULL,
    message TEXT NOT NULL,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_service_events_service_time
    ON service_events(service_name, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_service_events_type_time
    ON service_events(event_type, created_at DESC);

CREATE TABLE IF NOT EXISTS position_reconciliations (
    reconciliation_id BIGSERIAL PRIMARY KEY,
    service_name TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'startup',
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    broker_position_count INTEGER NOT NULL DEFAULT 0,
    db_open_trade_count INTEGER NOT NULL DEFAULT 0,
    matched_count INTEGER NOT NULL DEFAULT 0,
    broker_only_count INTEGER NOT NULL DEFAULT 0,
    db_only_count INTEGER NOT NULL DEFAULT 0,
    qty_mismatch_count INTEGER NOT NULL DEFAULT 0,
    unsupported_count INTEGER NOT NULL DEFAULT 0,
    repair_actions_count INTEGER NOT NULL DEFAULT 0,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS idx_position_reconciliations_service_time
    ON position_reconciliations(service_name, started_at DESC);

CREATE TABLE IF NOT EXISTS position_reconciliation_items (
    item_id BIGSERIAL PRIMARY KEY,
    reconciliation_id BIGINT NOT NULL REFERENCES position_reconciliations(reconciliation_id) ON DELETE CASCADE,
    issue_type TEXT NOT NULL,
    action TEXT NOT NULL,
    asset_class TEXT NOT NULL,
    ticker TEXT NOT NULL,
    broker_symbol TEXT,
    broker_qty INTEGER,
    db_trade_id INTEGER,
    db_qty INTEGER,
    details JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_position_reconciliation_items_reconciliation
    ON position_reconciliation_items(reconciliation_id, created_at);

CREATE TABLE IF NOT EXISTS broker_position_snapshots (
    snapshot_id BIGSERIAL PRIMARY KEY,
    captured_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    service_name TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'runtime',
    broker TEXT,
    account_id TEXT,
    symbol TEXT NOT NULL,
    asset_class TEXT NOT NULL,
    underlying TEXT NOT NULL,
    option_type TEXT,
    expiry DATE,
    strike NUMERIC(12,4),
    qty INTEGER NOT NULL,
    avg_entry_price NUMERIC(12,4) NOT NULL DEFAULT 0,
    market_value NUMERIC(14,4) NOT NULL DEFAULT 0,
    unrealized_pl NUMERIC(14,4) NOT NULL DEFAULT 0,
    unrealized_plpc NUMERIC(10,6) NOT NULL DEFAULT 0,
    raw_payload JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS idx_broker_position_snapshots_service_time
    ON broker_position_snapshots(service_name, captured_at DESC);
CREATE INDEX IF NOT EXISTS idx_broker_position_snapshots_symbol_time
    ON broker_position_snapshots(symbol, captured_at DESC);

CREATE TABLE IF NOT EXISTS scan_cycles (
    cycle_id BIGSERIAL PRIMARY KEY,
    service_name TEXT NOT NULL,
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ,
    market_state TEXT NOT NULL,
    broker_profile TEXT NOT NULL,
    trade_mode TEXT NOT NULL,
    scanner_count INTEGER NOT NULL DEFAULT 0,
    priced_count INTEGER NOT NULL DEFAULT 0,
    minervini_pass_count INTEGER NOT NULL DEFAULT 0,
    gate_pass_count INTEGER NOT NULL DEFAULT 0,
    ai_evaluated_count INTEGER NOT NULL DEFAULT 0,
    ai_approved_count INTEGER NOT NULL DEFAULT 0,
    macro_pass_count INTEGER NOT NULL DEFAULT 0,
    trades_allocated_count INTEGER NOT NULL DEFAULT 0,
    trades_executed_count INTEGER NOT NULL DEFAULT 0,
    skipped_reason TEXT,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS idx_scan_cycles_service_started
    ON scan_cycles(service_name, started_at DESC);

-- ------------------------------------------------------------
-- 6. RISK STATE — persisted for crash recovery
-- ------------------------------------------------------------

CREATE TABLE IF NOT EXISTS daily_state (
    state_date           DATE PRIMARY KEY,
    realized_pnl         NUMERIC(10,2) DEFAULT 0,
    unrealized_pnl       NUMERIC(10,2) DEFAULT 0,
    kill_switch_pnl      NUMERIC(10,2) DEFAULT 0,
    kill_switch_triggered BOOLEAN DEFAULT FALSE,
    day_trade_count      INTEGER DEFAULT 0,
    streak_count         INTEGER DEFAULT 0,
    protect_mode         BOOLEAN DEFAULT FALSE,
    swing_only_mode      BOOLEAN DEFAULT FALSE,
    regime               VARCHAR(20),
    account_peak         NUMERIC(12,2),
    account_value        NUMERIC(12,2),
    drawdown_pct         NUMERIC(5,2) DEFAULT 0,
    updated_at           TIMESTAMPTZ DEFAULT NOW()
);

-- Add kill_switch_triggered column to existing deployments (idempotent)
ALTER TABLE daily_state ADD COLUMN IF NOT EXISTS kill_switch_triggered BOOLEAN DEFAULT FALSE;

CREATE TABLE IF NOT EXISTS pdt_trades (
    pdt_id          SERIAL PRIMARY KEY,
    con_id          BIGINT NOT NULL,
    open_date       DATE NOT NULL,
    close_date      DATE,
    is_day_trade    BOOLEAN DEFAULT FALSE,
    rolling_window_start DATE
);
CREATE INDEX IF NOT EXISTS idx_pdt_window
    ON pdt_trades(open_date DESC);

-- ------------------------------------------------------------
-- 7. MONITORING & ATTRIBUTION
-- ------------------------------------------------------------

CREATE TABLE IF NOT EXISTS attribution_model (
    attr_id         SERIAL PRIMARY KEY,
    week_ending     DATE NOT NULL,
    model_name      VARCHAR(20) NOT NULL,
    trade_count     INTEGER DEFAULT 0,
    total_pnl       NUMERIC(10,2) DEFAULT 0,
    win_rate        NUMERIC(5,4),
    avg_confidence  NUMERIC(5,4)
);

CREATE TABLE IF NOT EXISTS attribution_regime (
    attr_id         SERIAL PRIMARY KEY,
    week_ending     DATE NOT NULL,
    regime          VARCHAR(20) NOT NULL,
    trade_count     INTEGER DEFAULT 0,
    total_pnl       NUMERIC(10,2) DEFAULT 0,
    win_rate        NUMERIC(5,4),
    avg_position_size NUMERIC(5,2)
);

CREATE TABLE IF NOT EXISTS attribution_slippage (
    attr_id         SERIAL PRIMARY KEY,
    trade_id        INTEGER REFERENCES trades(trade_id),
    expected_fill   NUMERIC(10,4),
    actual_fill     NUMERIC(10,4),
    slippage_bps    NUMERIC(8,4),
    spread_at_signal NUMERIC(10,4),
    spread_at_fill  NUMERIC(10,4)
);

CREATE TABLE IF NOT EXISTS attribution_construction (
    attr_id         SERIAL PRIMARY KEY,
    signal_time     TIMESTAMPTZ NOT NULL,
    instrument_id   INTEGER REFERENCES instruments(instrument_id),
    alpha_score     NUMERIC(10,6),
    action          VARCHAR(20) NOT NULL,
    blocked_reason  VARCHAR(100),
    hypothetical_pnl NUMERIC(10,2)
);

-- ------------------------------------------------------------
-- 8. AI TOKEN USAGE
-- ------------------------------------------------------------

CREATE TABLE IF NOT EXISTS token_usage_log (
    usage_id        BIGSERIAL PRIMARY KEY,
    date            DATE NOT NULL DEFAULT CURRENT_DATE,
    model           VARCHAR(50) NOT NULL,
    input_tokens    INTEGER NOT NULL,
    output_tokens   INTEGER NOT NULL,
    cost_usd        NUMERIC(10,6) NOT NULL,
    command         VARCHAR(50),
    ticker          VARCHAR(10),
    created_at      TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_token_usage_date ON token_usage_log(date);

-- ------------------------------------------------------------
-- 9. BOT MESSAGE LOG — outgoing Telegram messages for analysis
-- ------------------------------------------------------------

CREATE TABLE IF NOT EXISTS bot_message_log (
    msg_id          BIGSERIAL PRIMARY KEY,
    created_at      TIMESTAMPTZ DEFAULT NOW(),
    chat_id         BIGINT NOT NULL,
    command         VARCHAR(50),
    ticker          VARCHAR(10),
    direction       VARCHAR(10) NOT NULL DEFAULT 'outgoing',
    message_text    TEXT NOT NULL,
    ai_model        VARCHAR(50),
    input_tokens    INTEGER,
    output_tokens   INTEGER,
    cost_usd        NUMERIC(10,6),
    polygon_data    JSONB,
    finnhub_data    JSONB,
    technical_data  JSONB
);
CREATE INDEX IF NOT EXISTS idx_bot_msg_log_time ON bot_message_log(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_bot_msg_log_ticker ON bot_message_log(ticker, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_bot_msg_log_cmd ON bot_message_log(command, created_at DESC);

-- ------------------------------------------------------------
-- 10. SYSTEM LOG
-- ------------------------------------------------------------

CREATE TABLE IF NOT EXISTS system_log (
    log_id          BIGSERIAL PRIMARY KEY,
    log_time        TIMESTAMPTZ DEFAULT NOW(),
    level           VARCHAR(10) NOT NULL,
    module          VARCHAR(50),
    event_type      VARCHAR(50),
    message         TEXT,
    data            JSONB
);
CREATE INDEX IF NOT EXISTS idx_system_log_time ON system_log(log_time DESC);

-- ------------------------------------------------------------
-- TRADE REVIEW LABELS — human annotation layer for learning loop
-- One row per trade (additive, never modified after insert)
-- ------------------------------------------------------------

CREATE TABLE IF NOT EXISTS trade_review_labels (
    review_id           SERIAL PRIMARY KEY,
    trade_id            INTEGER NOT NULL REFERENCES trades(trade_id) ON DELETE CASCADE,
    reviewed_at         TIMESTAMPTZ DEFAULT NOW(),
    reviewer            TEXT NOT NULL DEFAULT 'human',

    -- Setup classification
    setup_family        TEXT NOT NULL,       -- trend_continuation | early_trend | confirmed_breakdown | confirmed_breakout | reversal | event_driven | other
    entry_confirmation  TEXT NOT NULL,       -- strong | medium | weak
    direction_alignment TEXT NOT NULL,       -- aligned | mixed | fighting_tape

    -- Outcome classification
    thesis_confirmed_3bars BOOLEAN,          -- did the thesis work within 3 bars of entry?
    execution_quality   TEXT NOT NULL,       -- clean | acceptable | poor
    exit_quality        TEXT NOT NULL,       -- good_cut | premature_cut | late_cut | good_take_profit | unclear

    -- Failure attribution (null if trade was a winner)
    dominant_failure    TEXT,               -- thesis_wrong | thesis_early | execution_friction | exit_logic | regime_mismatch | ticker_liquidity | infra_issue | none

    -- Free-text lesson
    lesson              TEXT,

    -- Structured extras (spread, delta, DTE bucket, etc.)
    metadata            JSONB,

    UNIQUE (trade_id)   -- one review per trade
);
CREATE INDEX IF NOT EXISTS idx_trade_review_labels_trade ON trade_review_labels(trade_id);
CREATE INDEX IF NOT EXISTS idx_trade_review_labels_date  ON trade_review_labels(reviewed_at DESC);
CREATE INDEX IF NOT EXISTS idx_system_log_event ON system_log(event_type, log_time DESC);
