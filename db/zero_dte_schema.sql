-- ============================================================
-- Zero-DTE Options Engine Schema
-- Additive schema for SPX-first 0DTE defined-risk structures.
-- Safe to apply alongside the existing trading_bot schema.
-- ============================================================

CREATE TABLE IF NOT EXISTS zero_dte_candidates (
    candidate_id             TEXT PRIMARY KEY,
    trade_id                 TEXT NOT NULL UNIQUE,
    symbol                   TEXT NOT NULL,
    strategy_type            TEXT NOT NULL,
    candidate_status         TEXT NOT NULL DEFAULT 'built',
    snapshot_time            TIMESTAMPTZ NOT NULL,
    session_phase            TEXT NOT NULL,
    entry_net_credit         NUMERIC(12,4) NOT NULL,
    width_points             NUMERIC(10,2) NOT NULL,
    max_loss                 NUMERIC(12,2) NOT NULL,
    score                    NUMERIC(12,6),
    day_type                 TEXT,
    context_confidence       NUMERIC(8,6),
    risk_mode                TEXT,
    expected_move_points     NUMERIC(12,4),
    upper_expected_move      NUMERIC(12,4),
    lower_expected_move      NUMERIC(12,4),
    move_consumed_pct        NUMERIC(12,6),
    premium_state            TEXT,
    context_reason_codes     JSONB NOT NULL DEFAULT '[]'::jsonb,
    reason_codes             JSONB NOT NULL DEFAULT '[]'::jsonb,
    premium_context          JSONB NOT NULL DEFAULT '{}'::jsonb,
    risk_approved            BOOLEAN,
    risk_position_size       INTEGER,
    risk_budget_used_pct     NUMERIC(12,6),
    risk_reason_codes        JSONB NOT NULL DEFAULT '[]'::jsonb,
    metadata                 JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at               TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at               TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_zero_dte_candidates_snapshot_time
    ON zero_dte_candidates(snapshot_time DESC);
CREATE INDEX IF NOT EXISTS idx_zero_dte_candidates_status
    ON zero_dte_candidates(candidate_status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_zero_dte_candidates_symbol_status
    ON zero_dte_candidates(symbol, candidate_status, created_at DESC);

CREATE TABLE IF NOT EXISTS zero_dte_candidate_legs (
    candidate_leg_id         BIGSERIAL PRIMARY KEY,
    candidate_id             TEXT NOT NULL REFERENCES zero_dte_candidates(candidate_id) ON DELETE CASCADE,
    leg_id                   TEXT NOT NULL,
    action                   TEXT NOT NULL,
    right_type               TEXT NOT NULL,
    strike                   NUMERIC(12,4) NOT NULL,
    expiry                   DATE NOT NULL,
    quantity                 INTEGER NOT NULL,
    option_symbol            TEXT,
    broker_contract_id       TEXT,
    bid                      NUMERIC(12,4),
    ask                      NUMERIC(12,4),
    mid                      NUMERIC(12,4),
    delta                    NUMERIC(12,6),
    created_at               TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at               TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(candidate_id, leg_id)
);

CREATE INDEX IF NOT EXISTS idx_zero_dte_candidate_legs_candidate
    ON zero_dte_candidate_legs(candidate_id);

CREATE TABLE IF NOT EXISTS zero_dte_orders (
    order_id                 BIGSERIAL PRIMARY KEY,
    candidate_id             TEXT REFERENCES zero_dte_candidates(candidate_id) ON DELETE SET NULL,
    trade_id                 TEXT NOT NULL,
    broker_name              TEXT,
    broker_order_ref         TEXT,
    order_scope              TEXT NOT NULL DEFAULT 'entry',
    order_status             TEXT NOT NULL,
    requested_quantity       INTEGER NOT NULL DEFAULT 0,
    filled_quantity          INTEGER NOT NULL DEFAULT 0,
    submitted_credit         NUMERIC(12,4),
    filled_credit            NUMERIC(12,4),
    submitted_at             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    filled_at                TIMESTAMPTZ,
    metadata                 JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at               TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at               TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_zero_dte_orders_trade_id
    ON zero_dte_orders(trade_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_zero_dte_orders_candidate_id
    ON zero_dte_orders(candidate_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_zero_dte_orders_broker_ref
    ON zero_dte_orders(broker_order_ref);

CREATE TABLE IF NOT EXISTS zero_dte_order_legs (
    order_leg_id             BIGSERIAL PRIMARY KEY,
    order_id                 BIGINT NOT NULL REFERENCES zero_dte_orders(order_id) ON DELETE CASCADE,
    leg_id                   TEXT NOT NULL,
    broker_leg_ref           TEXT,
    action                   TEXT NOT NULL,
    right_type               TEXT NOT NULL,
    strike                   NUMERIC(12,4) NOT NULL,
    expiry                   DATE NOT NULL,
    quantity                 INTEGER NOT NULL,
    leg_status               TEXT NOT NULL DEFAULT 'pending',
    requested_price          NUMERIC(12,4),
    filled_price             NUMERIC(12,4),
    metadata                 JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at               TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at               TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(order_id, leg_id)
);

CREATE INDEX IF NOT EXISTS idx_zero_dte_order_legs_order
    ON zero_dte_order_legs(order_id);

CREATE TABLE IF NOT EXISTS zero_dte_positions (
    trade_id                 TEXT PRIMARY KEY,
    candidate_id             TEXT REFERENCES zero_dte_candidates(candidate_id) ON DELETE SET NULL,
    symbol                   TEXT NOT NULL,
    strategy_type            TEXT NOT NULL,
    status                   TEXT NOT NULL,
    opened_at                TIMESTAMPTZ NOT NULL,
    closed_at                TIMESTAMPTZ,
    entry_credit             NUMERIC(12,4) NOT NULL,
    exit_debit               NUMERIC(12,4),
    realized_pnl             NUMERIC(12,2),
    current_debit_to_close   NUMERIC(12,4),
    current_pnl              NUMERIC(12,2),
    short_put_distance_points NUMERIC(12,4),
    short_call_distance_points NUMERIC(12,4),
    metadata                 JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at               TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at               TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_zero_dte_positions_status
    ON zero_dte_positions(status, opened_at DESC);
CREATE INDEX IF NOT EXISTS idx_zero_dte_positions_candidate
    ON zero_dte_positions(candidate_id);

CREATE TABLE IF NOT EXISTS zero_dte_position_legs (
    position_leg_id          BIGSERIAL PRIMARY KEY,
    trade_id                 TEXT NOT NULL REFERENCES zero_dte_positions(trade_id) ON DELETE CASCADE,
    leg_id                   TEXT NOT NULL,
    action                   TEXT NOT NULL,
    right_type               TEXT NOT NULL,
    strike                   NUMERIC(12,4) NOT NULL,
    expiry                   DATE NOT NULL,
    quantity                 INTEGER NOT NULL,
    entry_price              NUMERIC(12,4),
    exit_price               NUMERIC(12,4),
    current_price            NUMERIC(12,4),
    broker_order_ref         TEXT,
    broker_contract_id       TEXT,
    status                   TEXT NOT NULL DEFAULT 'open',
    metadata                 JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at               TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at               TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(trade_id, leg_id)
);

CREATE INDEX IF NOT EXISTS idx_zero_dte_position_legs_trade
    ON zero_dte_position_legs(trade_id);

CREATE TABLE IF NOT EXISTS zero_dte_marks (
    mark_id                  BIGSERIAL PRIMARY KEY,
    trade_id                 TEXT NOT NULL REFERENCES zero_dte_positions(trade_id) ON DELETE CASCADE,
    mark_time                TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    debit_to_close           NUMERIC(12,4),
    pnl                      NUMERIC(12,2),
    short_put_distance_points NUMERIC(12,4),
    short_call_distance_points NUMERIC(12,4),
    session_phase            TEXT,
    metadata                 JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS idx_zero_dte_marks_trade_time
    ON zero_dte_marks(trade_id, mark_time DESC);

CREATE TABLE IF NOT EXISTS zero_dte_risk_events (
    risk_event_id            BIGSERIAL PRIMARY KEY,
    event_time               TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    severity                 TEXT NOT NULL,
    scope                    TEXT NOT NULL,
    candidate_id             TEXT,
    trade_id                 TEXT,
    target_id                TEXT,
    reason_code              TEXT NOT NULL,
    metadata                 JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS idx_zero_dte_risk_events_time
    ON zero_dte_risk_events(event_time DESC);
CREATE INDEX IF NOT EXISTS idx_zero_dte_risk_events_target
    ON zero_dte_risk_events(scope, target_id, event_time DESC);
