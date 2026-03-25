from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from db.connection import db

logger = logging.getLogger(__name__)


class TradeReviewQueries:
    """Read-only query helpers for review labels and scorecards."""

    async def get_labeled_trade_rows(self, days: int = 14) -> list[dict[str, Any]]:
        cutoff = datetime.utcnow() - timedelta(days=days)
        try:
            rows = await db.fetch(
                """
                WITH attempt_summary AS (
                    SELECT
                        trade_id,
                        COUNT(*) AS attempt_count,
                        COUNT(*) FILTER (WHERE LOWER(status) = 'filled') AS filled_attempt_count,
                        COUNT(*) FILTER (WHERE LOWER(status) = 'cancelled') AS cancelled_attempt_count,
                        COUNT(*) FILTER (
                            WHERE LOWER(COALESCE(reason, '')) LIKE '%fill timeout%'
                        ) AS fill_timeout_count
                    FROM order_attempts
                    GROUP BY trade_id
                ),
                slippage_summary AS (
                    SELECT
                        trade_id,
                        AVG(slippage_bps) AS avg_slippage_bps,
                        MAX(ABS(slippage_bps)) AS max_abs_slippage_bps,
                        COUNT(*) AS slippage_samples
                    FROM attribution_slippage
                    GROUP BY trade_id
                )
                SELECT
                    l.review_id,
                    l.trade_id,
                    l.reviewed_at,
                    l.reviewer,
                    l.setup_family,
                    l.entry_confirmation,
                    l.direction_alignment,
                    l.thesis_confirmed_3bars,
                    l.execution_quality,
                    l.exit_quality,
                    l.dominant_failure,
                    l.lesson,
                    l.metadata,
                    i.ticker,
                    t.direction,
                    t.option_type,
                    t.regime,
                    t.status,
                    t.entry_time,
                    t.exit_time,
                    t.entry_price,
                    t.exit_price,
                    t.contracts,
                    t.actual_pnl,
                    t.stop_type_hit,
                    t.signal_source,
                    t.is_reversal_trade,
                    COALESCE(a.attempt_count, 0) AS attempt_count,
                    COALESCE(a.filled_attempt_count, 0) AS filled_attempt_count,
                    COALESCE(a.cancelled_attempt_count, 0) AS cancelled_attempt_count,
                    COALESCE(a.fill_timeout_count, 0) AS fill_timeout_count,
                    COALESCE(s.avg_slippage_bps, 0.0) AS avg_slippage_bps,
                    COALESCE(s.max_abs_slippage_bps, 0.0) AS max_abs_slippage_bps,
                    COALESCE(s.slippage_samples, 0) AS slippage_samples
                FROM trade_review_labels l
                JOIN trades t ON t.trade_id = l.trade_id
                JOIN instruments i ON i.instrument_id = t.instrument_id
                LEFT JOIN attempt_summary a ON a.trade_id = l.trade_id
                LEFT JOIN slippage_summary s ON s.trade_id = l.trade_id
                WHERE t.entry_time >= $1
                ORDER BY t.entry_time DESC
                """,
                cutoff,
            )
            return [dict(row) for row in rows]
        except Exception as exc:
            logger.error("get_labeled_trade_rows failed: %s", exc)
            return []

    async def count_unreviewed_trades(self, days: int = 14) -> int:
        cutoff = datetime.utcnow() - timedelta(days=days)
        try:
            value = await db.fetchval(
                """
                SELECT COUNT(*)
                FROM trades t
                LEFT JOIN trade_review_labels l ON l.trade_id = t.trade_id
                WHERE t.entry_time >= $1
                  AND l.trade_id IS NULL
                """,
                cutoff,
            )
            return int(value or 0)
        except Exception as exc:
            logger.error("count_unreviewed_trades failed: %s", exc)
            return 0
