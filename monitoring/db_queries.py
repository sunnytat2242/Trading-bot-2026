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
from typing import Any

import asyncpg

from db.connection import db
from execution.position_truth import (
    load_resolved_live_positions_view,
    summarize_latest_broker_positions,
)

logger = logging.getLogger(__name__)


class MonitoringQueries:
    """Reusable DB queries for monitoring, alerts, and reports."""

    # ── Data gap detection ────────────────────────────────────────

    async def get_bars_count_since(self, minutes: int) -> int:
        """Count bars collected in the last N minutes. 0 = possible data gap."""
        try:
            cutoff = datetime.utcnow() - timedelta(minutes=minutes)
            count = await db.fetchval("SELECT count(*) FROM bars WHERE bar_time >= $1", cutoff)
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
            bars_today = (
                await db.fetchval("SELECT count(*) FROM bars WHERE bar_time >= CURRENT_DATE") or 0
            )

            snaps_today = (
                await db.fetchval(
                    "SELECT count(*) FROM option_snapshots WHERE snapshot_time >= CURRENT_DATE"
                )
                or 0
            )

            features_today = (
                await db.fetchval("SELECT count(*) FROM features WHERE created_at >= CURRENT_DATE")
                or 0
            )

            vectors_today = (
                await db.fetchval(
                    "SELECT count(*) FROM feature_vectors WHERE feature_time >= CURRENT_DATE"
                )
                or 0
            )

            tickers_today = (
                await db.fetchval(
                    "SELECT count(DISTINCT instrument_id) FROM bars WHERE bar_time >= CURRENT_DATE"
                )
                or 0
            )

            # Daily state (P&L, streaks)
            state = await db.fetchrow("SELECT * FROM daily_state WHERE state_date = CURRENT_DATE")
            broker_summary = await summarize_latest_broker_positions("run_paper")

            # Today's trades
            trade_count = (
                await db.fetchval("SELECT count(*) FROM trades WHERE entry_time >= CURRENT_DATE")
                or 0
            )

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
            service_risk_events = await db.fetch("""
                SELECT event_type, message FROM service_events
                WHERE created_at >= CURRENT_DATE
                AND event_type IN (
                    'KILL_SWITCH_TRIGGERED', 'PDT_LIMIT_REACHED',
                    'PROTECT_MODE_ENTERED', 'DRAWDOWN_ALERT', 'CONNECTION_LOST'
                )
                ORDER BY created_at
            """)

            # Error count from system_log
            error_count = (
                await db.fetchval("""
                SELECT count(*) FROM system_log
                WHERE log_time >= CURRENT_DATE AND level = 'ERROR'
            """)
                or 0
            )
            service_error_count = (
                await db.fetchval("""
                SELECT count(*) FROM service_events
                WHERE created_at >= CURRENT_DATE AND severity = 'ERROR'
            """)
                or 0
            )
            latest_cycle = await self.get_latest_scan_cycle()

            return {
                "bars_today": bars_today,
                "snaps_today": snaps_today,
                "features_today": features_today,
                "vectors_today": vectors_today,
                "tickers_today": tickers_today,
                "trade_count": trade_count,
                "realized_pnl": state["realized_pnl"] if state else 0,
                "unrealized_pnl": (
                    broker_summary["unrealized_pnl"]
                    if broker_summary["available"]
                    else (state["unrealized_pnl"] if state else 0)
                ),
                "unrealized_pnl_source": (
                    "broker_position_snapshots" if broker_summary["available"] else "daily_state"
                ),
                "broker_truth_status": broker_summary["reason"] or "fresh",
                "broker_position_count": broker_summary["position_count"],
                "kill_switch_pnl": state["kill_switch_pnl"] if state else 0,
                "protect_mode": state["protect_mode"] if state else False,
                "swing_only": state["swing_only_mode"] if state else False,
                "risk_events": [
                    {"type": r["event_type"], "msg": r["message"]}
                    for r in [*risk_events, *service_risk_events]
                ],
                "error_count": error_count + service_error_count,
                "latest_cycle": dict(latest_cycle) if latest_cycle else None,
            }
        except Exception as e:
            logger.error(f"get_daily_summary failed: {e}")
            return {"error": str(e)}

    # ── Trade details (for EOD P&L sheet) ───────────────────────

    async def get_todays_trades(self) -> list[dict[str, Any]]:
        """Fetch all trades from today with ticker, direction, P&L, etc."""
        try:
            trades = await db.fetch("""
                SELECT t.trade_id, i.ticker, t.option_type, t.direction,
                       t.strike, t.expiry, t.entry_price, t.exit_price,
                       t.contracts, t.actual_pnl, t.status,
                       t.entry_time, t.exit_time, t.regime, t.ml_confidence,
                       t.is_reversal_trade,
                       ts.family AS structure_family,
                       ts.template_id AS structure_template_id,
                       ts.execution_mode AS structure_execution_mode,
                       ts.live_behavior AS structure_live_behavior
                FROM trades t
                JOIN instruments i ON t.instrument_id = i.instrument_id
                LEFT JOIN trade_structures ts ON ts.trade_id = t.trade_id
                WHERE t.entry_time >= CURRENT_DATE
                ORDER BY t.entry_time DESC
            """)
            return [
                {
                    "trade_id": t["trade_id"],
                    "ticker": t["ticker"],
                    "option_type": t["option_type"] or "",
                    "direction": t["direction"],
                    "strike": t["strike"] or 0,
                    "expiry": str(t["expiry"] or ""),
                    "entry_price": t["entry_price"],
                    "exit_price": t["exit_price"],
                    "contracts": t["contracts"],
                    "pnl": t["actual_pnl"],
                    "status": t["status"],
                    "entry_time": t["entry_time"],
                    "exit_time": t["exit_time"],
                    "regime": t["regime"],
                    "ml_confidence": t["ml_confidence"],
                    "is_reversal_trade": bool(t["is_reversal_trade"]),
                    "structure_family": t["structure_family"] or "",
                    "structure_template_id": t["structure_template_id"] or "",
                    "structure_execution_mode": t["structure_execution_mode"] or "",
                    "structure_live_behavior": t["structure_live_behavior"] or "",
                }
                for t in trades
            ]
        except Exception as e:
            logger.error(f"get_todays_trades failed: {e}")
            return []

    async def get_reversal_performance(self, days: int = 30) -> dict[str, Any]:
        """Compare reversal vs normal trade performance over the last N days.

        Uses the is_reversal_trade column set at entry time.
        Returns win rate, avg P&L, and total P&L split by trade type.
        """
        try:
            rows = await db.fetch(
                """
                SELECT
                    is_reversal_trade,
                    COUNT(*)                                                      AS trades,
                    COUNT(*) FILTER (WHERE actual_pnl > 0)                        AS winners,
                    ROUND(AVG(actual_pnl)::numeric, 2)                            AS avg_pnl,
                    ROUND(SUM(actual_pnl)::numeric, 2)                            AS total_pnl,
                    ROUND(AVG(CASE WHEN exit_price > 0 AND entry_price > 0
                                   THEN (exit_price / entry_price) - 1.0
                                   END)::numeric, 4)                              AS avg_return_pct
                FROM trades
                WHERE status = 'closed'
                  AND entry_time >= CURRENT_DATE - ($1 || ' days')::interval
                GROUP BY is_reversal_trade
                ORDER BY is_reversal_trade
            """,
                days,
            )
            result: dict[str, Any] = {"days": days, "normal": {}, "reversal": {}}
            for row in rows:
                key = "reversal" if row["is_reversal_trade"] else "normal"
                trades = int(row["trades"] or 0)
                winners = int(row["winners"] or 0)
                result[key] = {
                    "trades": trades,
                    "winners": winners,
                    "win_rate": round(winners / trades, 3) if trades else 0.0,
                    "avg_pnl": float(row["avg_pnl"] or 0),
                    "total_pnl": float(row["total_pnl"] or 0),
                    "avg_return_pct": float(row["avg_return_pct"] or 0),
                }
            return result
        except Exception as e:
            logger.error(f"get_reversal_performance failed: {e}")
            return {"error": str(e)}

    async def get_open_positions(self) -> list[dict[str, Any]]:
        """Fetch currently open trades with unrealized P&L."""
        try:
            resolved_view = await self.get_open_positions_view()
            return resolved_view["positions"]
        except Exception as e:
            logger.error(f"get_open_positions failed: {e}")
            return []

    async def get_open_positions_view(
        self,
        service_name: str = "run_paper",
    ) -> dict[str, Any]:
        """Fetch the resolved live-positions view used by monitoring/reporting."""
        try:
            return await load_resolved_live_positions_view(service_name)
        except Exception as e:
            logger.error(f"get_open_positions_view failed: {e}")
            return {
                "available": False,
                "fresh": False,
                "reason": "query_error",
                "error": str(e),
                "captured_at": None,
                "positions": [],
            }

    async def get_open_position_count(
        self,
        service_name: str = "run_paper",
    ) -> int:
        """Count actual live positions while excluding DB-only drift when broker truth is fresh."""
        resolved_view = await self.get_open_positions_view(service_name)
        positions = list(resolved_view.get("positions", []))
        if not resolved_view.get("available"):
            return len(positions)
        return sum(
            1 for position in positions if position.get("source") == "broker_position_snapshots"
        )

    # ── System health ─────────────────────────────────────────────

    async def get_system_health(self, service_name: str = "run_paper") -> dict[str, Any]:
        """Quick health check: DB responsive, pool stats, recent errors."""
        try:
            db_ok = await db.health_check()
            recent_errors = (
                await db.fetchval("""
                SELECT count(*) FROM system_log
                WHERE log_time >= now() - interval '1 hour'
                AND level IN ('ERROR', 'CRITICAL')
            """)
                or 0
            )
            service_errors = (
                await db.fetchval(
                    """
                SELECT count(*) FROM service_events
                WHERE created_at >= now() - interval '1 hour'
                AND service_name = $1
                AND severity IN ('ERROR', 'CRITICAL')
            """,
                    service_name,
                )
                or 0
            )
            latest_status = await db.fetchrow(
                """
                SELECT status, pid, heartbeat_at, details
                FROM service_heartbeats
                WHERE service_name = $1
                ORDER BY heartbeat_at DESC
                LIMIT 1
            """,
                service_name,
            )
            try:
                latest_reconciliation = await db.fetchrow(
                    """
                    SELECT *
                    FROM position_reconciliations
                    WHERE service_name = $1
                    ORDER BY started_at DESC
                    LIMIT 1
                """,
                    service_name,
                )
            except Exception:
                latest_reconciliation = None

            return {
                "db_ok": db_ok,
                "pool_size": db.pool_size,
                "pool_free": db.pool_free,
                "recent_errors_1h": recent_errors + service_errors,
                "service_status": latest_status["status"] if latest_status else "unknown",
                "service_pid": latest_status["pid"] if latest_status else None,
                "heartbeat_at": latest_status["heartbeat_at"] if latest_status else None,
                "heartbeat_details": latest_status["details"] if latest_status else {},
                "latest_reconciliation": dict(latest_reconciliation)
                if latest_reconciliation
                else None,
            }
        except Exception as e:
            logger.error(f"get_system_health failed: {e}")
            return {"db_ok": False, "error": str(e)}

    async def get_latest_service_heartbeat(
        self,
        service_name: str = "run_paper",
    ) -> asyncpg.Record | None:
        try:
            return await db.fetchrow(
                """
                SELECT service_name, pid, status, heartbeat_at, details
                FROM service_heartbeats
                WHERE service_name = $1
                ORDER BY heartbeat_at DESC
                LIMIT 1
            """,
                service_name,
            )
        except Exception as e:
            logger.error(f"get_latest_service_heartbeat failed: {e}")
            return None

    async def get_latest_scan_cycle(
        self,
        service_name: str = "run_paper",
    ) -> asyncpg.Record | None:
        try:
            return await db.fetchrow(
                """
                SELECT *
                FROM scan_cycles
                WHERE service_name = $1
                ORDER BY started_at DESC
                LIMIT 1
            """,
                service_name,
            )
        except Exception as e:
            logger.error(f"get_latest_scan_cycle failed: {e}")
            return None

    async def get_latest_reconciliation(
        self,
        service_name: str = "run_paper",
    ) -> asyncpg.Record | None:
        try:
            return await db.fetchrow(
                """
                SELECT *
                FROM position_reconciliations
                WHERE service_name = $1
                ORDER BY started_at DESC
                LIMIT 1
            """,
                service_name,
            )
        except Exception as e:
            logger.error(f"get_latest_reconciliation failed: {e}")
            return None

    # ── Weekly stats ──────────────────────────────────────────────

    async def get_weekly_stats(self) -> dict[str, Any]:
        """Aggregate stats for the past 7 calendar days."""
        try:
            week_ago = datetime.utcnow() - timedelta(days=7)

            bars_week = (
                await db.fetchval("SELECT count(*) FROM bars WHERE bar_time >= $1", week_ago) or 0
            )

            snaps_week = (
                await db.fetchval(
                    "SELECT count(*) FROM option_snapshots WHERE snapshot_time >= $1",
                    week_ago,
                )
                or 0
            )

            features_week = (
                await db.fetchval("SELECT count(*) FROM features WHERE created_at >= $1", week_ago)
                or 0
            )

            trades_week = (
                await db.fetchval("SELECT count(*) FROM trades WHERE entry_time >= $1", week_ago)
                or 0
            )

            # Connection drops
            conn_drops = (
                await db.fetchval(
                    """
                SELECT count(*) FROM system_log
                WHERE log_time >= $1 AND event_type = 'CONNECTION_LOST'
            """,
                    week_ago,
                )
                or 0
            )

            conn_restores = (
                await db.fetchval(
                    """
                SELECT count(*) FROM system_log
                WHERE log_time >= $1 AND event_type = 'CONNECTION_RESTORED'
            """,
                    week_ago,
                )
                or 0
            )

            errors_week = (
                await db.fetchval(
                    """
                SELECT count(*) FROM system_log
                WHERE log_time >= $1 AND level IN ('ERROR', 'CRITICAL')
            """,
                    week_ago,
                )
                or 0
            )

            # Days with data
            days_with_data = (
                await db.fetchval(
                    """
                SELECT count(DISTINCT bar_time::date) FROM bars
                WHERE bar_time >= $1
            """,
                    week_ago,
                )
                or 0
            )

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

    # ── Index engine (zero-DTE) ───────────────────────────────────

    async def get_index_engine_summary(self) -> dict[str, Any]:
        """Today's P&L, trade counts, and open positions from zero_dte_* tables."""
        try:
            closed_row = await db.fetchrow("""
                SELECT
                    COUNT(*)                                           AS total,
                    COUNT(*) FILTER (WHERE realized_pnl > 0)          AS winners,
                    ROUND(SUM(realized_pnl)::numeric, 2)              AS realized_pnl,
                    ROUND(AVG(realized_pnl)::numeric, 2)              AS avg_pnl,
                    ROUND(MAX(realized_pnl)::numeric, 2)              AS best_pnl,
                    ROUND(MIN(realized_pnl)::numeric, 2)              AS worst_pnl
                FROM zero_dte_positions
                WHERE status = 'closed'
                  AND closed_at >= CURRENT_DATE
            """)

            open_rows = await db.fetch("""
                SELECT trade_id, symbol, strategy_type, entry_credit,
                       current_pnl, opened_at,
                       short_put_distance_points, short_call_distance_points
                FROM zero_dte_positions
                WHERE status = 'open'
                ORDER BY opened_at
            """)

            risk_events_today = await db.fetch("""
                SELECT severity, reason_code, COUNT(*) AS cnt
                FROM zero_dte_risk_events
                WHERE event_time >= CURRENT_DATE
                GROUP BY severity, reason_code
                ORDER BY cnt DESC
            """)

            candidates_today = (
                await db.fetchval("""
                SELECT COUNT(*)
                FROM zero_dte_candidates
                WHERE created_at >= CURRENT_DATE
            """)
                or 0
            )

            approved_today = (
                await db.fetchval("""
                SELECT COUNT(*)
                FROM zero_dte_candidates
                WHERE created_at >= CURRENT_DATE
                  AND risk_approved = TRUE
            """)
                or 0
            )

            total = int(closed_row["total"] or 0) if closed_row else 0
            winners = int(closed_row["winners"] or 0) if closed_row else 0
            return {
                "closed_trades": total,
                "winners": winners,
                "win_rate": round(winners / total, 3) if total else 0.0,
                "realized_pnl": float(closed_row["realized_pnl"] or 0) if closed_row else 0.0,
                "avg_pnl": float(closed_row["avg_pnl"] or 0) if closed_row else 0.0,
                "best_pnl": float(closed_row["best_pnl"] or 0) if closed_row else 0.0,
                "worst_pnl": float(closed_row["worst_pnl"] or 0) if closed_row else 0.0,
                "open_count": len(open_rows),
                "open_positions": [
                    {
                        "trade_id": r["trade_id"],
                        "symbol": r["symbol"],
                        "strategy": r["strategy_type"],
                        "credit": float(r["entry_credit"] or 0),
                        "current_pnl": float(r["current_pnl"] or 0),
                        "put_dist": float(r["short_put_distance_points"] or 0),
                        "call_dist": float(r["short_call_distance_points"] or 0),
                        "opened_at": r["opened_at"],
                    }
                    for r in open_rows
                ],
                "risk_events": [
                    {"severity": r["severity"], "code": r["reason_code"], "count": int(r["cnt"])}
                    for r in risk_events_today
                ],
                "candidates_built": int(candidates_today),
                "candidates_approved": int(approved_today),
            }
        except Exception as e:
            logger.error("get_index_engine_summary failed: %s", e)
            return {"error": str(e)}


# ── Singleton ─────────────────────────────────────────────────
monitoring_queries = MonitoringQueries()
