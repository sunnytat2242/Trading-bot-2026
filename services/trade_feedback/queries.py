from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from db.connection import db

logger = logging.getLogger(__name__)


class TradeFeedbackQueries:
    """Read-only query helpers for the trade feedback service."""

    async def get_recent_trades(self, days: int = 7) -> list[dict[str, Any]]:
        cutoff = datetime.utcnow() - timedelta(days=days)
        try:
            rows = await db.fetch(
                """
                SELECT t.trade_id, i.ticker, t.direction, t.option_type,
                       t.strike, t.expiry, t.entry_time, t.exit_time,
                       t.entry_price, t.exit_price, t.contracts, t.actual_pnl,
                       t.status, t.regime, t.ml_confidence, t.signal_source,
                       t.stop_type_hit, t.is_reversal_trade, t.dte_at_entry, t.fingerprint
                FROM trades t
                JOIN instruments i ON t.instrument_id = i.instrument_id
                WHERE t.entry_time >= $1
                ORDER BY t.entry_time DESC
                """,
                cutoff,
            )
            return [dict(row) for row in rows]
        except Exception as e:
            logger.error(f"get_recent_trades failed: {e}")
            return []

    async def get_recent_order_attempts(self, days: int = 7) -> list[dict[str, Any]]:
        cutoff = datetime.utcnow() - timedelta(days=days)
        try:
            rows = await db.fetch(
                """
                SELECT attempt_id, trade_id, ticker, broker_order_id, action,
                       asset_class, status, requested_qty, filled_qty,
                       limit_price, fill_price, reason, payload,
                       created_at, updated_at
                FROM order_attempts
                WHERE created_at >= $1
                ORDER BY created_at DESC
                """,
                cutoff,
            )
            return [dict(row) for row in rows]
        except Exception as e:
            logger.error(f"get_recent_order_attempts failed: {e}")
            return []

    async def get_recent_scan_cycles(self, days: int = 7) -> list[dict[str, Any]]:
        cutoff = datetime.utcnow() - timedelta(days=days)
        try:
            rows = await db.fetch(
                """
                SELECT cycle_id, service_name, started_at, finished_at, market_state,
                       broker_profile, trade_mode, scanner_count, priced_count,
                       minervini_pass_count, gate_pass_count, ai_evaluated_count,
                       ai_approved_count, macro_pass_count, trades_allocated_count,
                       trades_executed_count, skipped_reason, metadata
                FROM scan_cycles
                WHERE started_at >= $1
                ORDER BY started_at DESC
                """,
                cutoff,
            )
            return [dict(row) for row in rows]
        except Exception as e:
            logger.error(f"get_recent_scan_cycles failed: {e}")
            return []

    async def get_recent_closed_option_trades(self, days: int = 7) -> list[dict[str, Any]]:
        cutoff = datetime.utcnow() - timedelta(days=days)
        try:
            rows = await db.fetch(
                """
                SELECT
                    t.trade_id,
                    i.ticker,
                    t.direction,
                    t.option_type,
                    t.expiry,
                    t.entry_time,
                    t.exit_time,
                    t.entry_price,
                    t.exit_price,
                    t.contracts,
                    t.actual_pnl,
                    t.regime,
                    t.stop_type_hit,
                    t.is_reversal_trade,
                    t.dte_at_entry,
                    t.fingerprint,
                    entry_attempt.payload AS entry_payload,
                    exit_attempt.payload AS exit_payload,
                    exit_attempt.reason AS exit_reason,
                    exit_attempt.limit_price AS exit_reference_price,
                    exit_attempt.fill_price AS exit_fill_price
                FROM trades t
                JOIN instruments i ON t.instrument_id = i.instrument_id
                LEFT JOIN LATERAL (
                    SELECT oa.payload
                    FROM order_attempts oa
                    WHERE oa.trade_id = t.trade_id
                      AND oa.asset_class = 'option'
                      AND oa.action = 'entry'
                    ORDER BY oa.created_at ASC
                    LIMIT 1
                ) entry_attempt ON TRUE
                LEFT JOIN LATERAL (
                    SELECT oa.payload, oa.reason, oa.limit_price, oa.fill_price
                    FROM order_attempts oa
                    WHERE oa.trade_id = t.trade_id
                      AND oa.asset_class = 'option'
                      AND oa.action = 'exit'
                    ORDER BY oa.created_at DESC
                    LIMIT 1
                ) exit_attempt ON TRUE
                WHERE t.entry_time >= $1
                  AND t.status = 'closed'
                  AND t.option_type IS NOT NULL
                ORDER BY t.entry_time DESC
                """,
                cutoff,
            )
            return [dict(row) for row in rows]
        except Exception as e:
            logger.error(f"get_recent_closed_option_trades failed: {e}")
            return []

    async def get_recent_option_exit_attempts(self, days: int = 7) -> list[dict[str, Any]]:
        cutoff = datetime.utcnow() - timedelta(days=days)
        try:
            rows = await db.fetch(
                """
                SELECT
                    oa.attempt_id,
                    oa.trade_id,
                    oa.ticker,
                    oa.status,
                    oa.reason,
                    oa.limit_price,
                    oa.fill_price,
                    oa.payload,
                    oa.created_at,
                    t.actual_pnl,
                    t.stop_type_hit,
                    t.exit_time
                FROM order_attempts oa
                LEFT JOIN trades t ON t.trade_id = oa.trade_id
                WHERE oa.created_at >= $1
                  AND oa.asset_class = 'option'
                  AND oa.action = 'exit'
                ORDER BY oa.created_at DESC
                """,
                cutoff,
            )
            return [dict(row) for row in rows]
        except Exception as e:
            logger.error(f"get_recent_option_exit_attempts failed: {e}")
            return []

    async def get_latest_daily_state(self) -> dict[str, Any]:
        try:
            row = await db.fetchrow(
                """
                SELECT state_date, realized_pnl, unrealized_pnl, kill_switch_pnl,
                       day_trade_count, swing_only_mode
                FROM daily_state
                ORDER BY state_date DESC
                LIMIT 1
                """
            )
            return dict(row) if row else {}
        except Exception as e:
            logger.error(f"get_latest_daily_state failed: {e}")
            return {}

    async def get_recent_service_errors(self, days: int = 7) -> list[dict[str, Any]]:
        cutoff = datetime.utcnow() - timedelta(days=days)
        try:
            rows = await db.fetch(
                """
                SELECT service_name, severity, event_type, message, payload, created_at
                FROM service_events
                WHERE created_at >= $1
                  AND severity IN ('ERROR', 'CRITICAL')
                ORDER BY created_at DESC
                """,
                cutoff,
            )
            return [dict(row) for row in rows]
        except Exception as e:
            logger.error(f"get_recent_service_errors failed: {e}")
            return []

    async def get_open_positions_snapshot(self) -> list[dict[str, Any]]:
        try:
            rows = await db.fetch(
                """
                SELECT t.trade_id, i.ticker, t.direction, t.option_type, t.strike,
                       t.expiry, t.contracts, t.entry_price, t.entry_time,
                       t.regime, t.ml_confidence, t.signal_source
                FROM trades t
                JOIN instruments i ON t.instrument_id = i.instrument_id
                WHERE t.status = 'open'
                ORDER BY t.entry_time DESC
                """
            )
            return [dict(row) for row in rows]
        except Exception as e:
            logger.error(f"get_open_positions_snapshot failed: {e}")
            return []
