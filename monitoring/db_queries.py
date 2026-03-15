"""
Shared async query helpers for monitoring modules.

Uses the bot's existing asyncpg connection pool (db singleton).

Usage:
    from monitoring.db_queries import MonitoringQueries
    queries = MonitoringQueries()
    summary = await queries.get_daily_summary()
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any, Optional

from db.connection import db

logger = logging.getLogger(__name__)


class MonitoringQueries:
    """Reusable DB queries for monitoring, alerts, and reports."""

    # ── Data gap detection ────────────────────────────────────────

    async def get_bars_count_since(self, minutes: int) -> int:
        """Count bars collected in the last N minutes. 0 = possible data gap."""
        try:
            cutoff = datetime.utcnow() - timedelta(minutes=minutes)
            count = await db.fetchval(
                "SELECT count(*) FROM bars WHERE bar_time >= $1", cutoff
            )
            return count or 0
        except Exception as e:
            logger.error(f"get_bars_count_since failed: {e}")
            return -1  # Signal query failure

    async def get_snapshots_count_since(self, minutes: int) -> int:
        """Count option snapshots in the last N minutes."""
        try:
            cutoff = datetime.utcnow() - timedelta(minutes=minutes)
            count = await db.fetchval(
                "SELECT count(*) FROM option_snapshots WHERE snapshot_time >= $1",
                cutoff,
            )
            return count or 0
        except Exception as e:
            logger.error(f"get_snapshots_count_since failed: {e}")
            return -1

    # ── Daily summary (for EOD alert) ─────────────────────────────

    async def get_daily_summary(self) -> dict[str, Any]:
        """Aggregate today's stats for the daily summary message."""
        try:
            bars_today = await db.fetchval(
                "SELECT count(*) FROM bars WHERE bar_time >= CURRENT_DATE"
            ) or 0

            snaps_today = await db.fetchval(
                "SELECT count(*) FROM option_snapshots WHERE snapshot_time >= CURRENT_DATE"
            ) or 0

            features_today = await db.fetchval(
                "SELECT count(*) FROM features WHERE created_at >= CURRENT_DATE"
            ) or 0

            vectors_today = await db.fetchval(
                "SELECT count(*) FROM feature_vectors WHERE feature_time >= CURRENT_DATE"
            ) or 0

            tickers_today = await db.fetchval(
                "SELECT count(DISTINCT instrument_id) FROM bars WHERE bar_time >= CURRENT_DATE"
            ) or 0

            # Daily state (P&L, streaks)
            state = await db.fetchrow(
                "SELECT * FROM daily_state WHERE state_date = CURRENT_DATE"
            )

            # Today's trades
            trade_count = await db.fetchval(
                "SELECT count(*) FROM trades WHERE entry_time >= CURRENT_DATE"
            ) or 0

            # Risk events
            risk_events = await db.fetch("""
                SELECT event_type, message FROM system_log
                WHERE log_time >= CURRENT_DATE
                AND event_type IN (
                    'KILL_SWITCH_TRIGGERED', 'PDT_LIMIT_REACHED',
                    'PROTECT_MODE_ENTERED', 'DRAWDOWN_ALERT', 'CONNECTION_LOST'
                )
                ORDER BY log_time
            """)

            # Error count from system_log
            error_count = await db.fetchval("""
                SELECT count(*) FROM system_log
                WHERE log_time >= CURRENT_DATE AND level = 'ERROR'
            """) or 0

            return {
                "bars_today": bars_today,
                "snaps_today": snaps_today,
                "features_today": features_today,
                "vectors_today": vectors_today,
                "tickers_today": tickers_today,
                "trade_count": trade_count,
                "realized_pnl": state["realized_pnl"] if state else 0,
                "unrealized_pnl": state["unrealized_pnl"] if state else 0,
                "kill_switch_pnl": state["kill_switch_pnl"] if state else 0,
                "protect_mode": state["protect_mode"] if state else False,
                "swing_only": state["swing_only_mode"] if state else False,
                "risk_events": [
                    {"type": r["event_type"], "msg": r["message"]}
                    for r in risk_events
                ],
                "error_count": error_count,
            }
        except Exception as e:
            logger.error(f"get_daily_summary failed: {e}")
            return {"error": str(e)}

    # ── System health ─────────────────────────────────────────────

    async def get_system_health(self) -> dict[str, Any]:
        """Quick health check: DB responsive, pool stats, recent errors."""
        try:
            db_ok = await db.health_check()
            recent_errors = await db.fetchval("""
                SELECT count(*) FROM system_log
                WHERE log_time >= now() - interval '1 hour'
                AND level IN ('ERROR', 'CRITICAL')
            """) or 0

            return {
                "db_ok": db_ok,
                "pool_size": db.pool_size,
                "pool_free": db.pool_free,
                "recent_errors_1h": recent_errors,
            }
        except Exception as e:
            logger.error(f"get_system_health failed: {e}")
            return {"db_ok": False, "error": str(e)}

    # ── Weekly stats ──────────────────────────────────────────────

    async def get_weekly_stats(self) -> dict[str, Any]:
        """Aggregate stats for the past 7 calendar days."""
        try:
            week_ago = datetime.utcnow() - timedelta(days=7)

            bars_week = await db.fetchval(
                "SELECT count(*) FROM bars WHERE bar_time >= $1", week_ago
            ) or 0

            snaps_week = await db.fetchval(
                "SELECT count(*) FROM option_snapshots WHERE snapshot_time >= $1",
                week_ago,
            ) or 0

            features_week = await db.fetchval(
                "SELECT count(*) FROM features WHERE created_at >= $1", week_ago
            ) or 0

            trades_week = await db.fetchval(
                "SELECT count(*) FROM trades WHERE entry_time >= $1", week_ago
            ) or 0

            # Connection drops
            conn_drops = await db.fetchval("""
                SELECT count(*) FROM system_log
                WHERE log_time >= $1 AND event_type = 'CONNECTION_LOST'
            """, week_ago) or 0

            conn_restores = await db.fetchval("""
                SELECT count(*) FROM system_log
                WHERE log_time >= $1 AND event_type = 'CONNECTION_RESTORED'
            """, week_ago) or 0

            errors_week = await db.fetchval("""
                SELECT count(*) FROM system_log
                WHERE log_time >= $1 AND level IN ('ERROR', 'CRITICAL')
            """, week_ago) or 0

            # Days with data
            days_with_data = await db.fetchval("""
                SELECT count(DISTINCT bar_time::date) FROM bars
                WHERE bar_time >= $1
            """, week_ago) or 0

            return {
                "bars_week": bars_week,
                "snaps_week": snaps_week,
                "features_week": features_week,
                "trades_week": trades_week,
                "conn_drops": conn_drops,
                "conn_restores": conn_restores,
                "errors_week": errors_week,
                "days_with_data": days_with_data,
            }
        except Exception as e:
            logger.error(f"get_weekly_stats failed: {e}")
            return {"error": str(e)}


# ── Singleton ─────────────────────────────────────────────────
monitoring_queries = MonitoringQueries()
