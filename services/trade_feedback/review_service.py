from __future__ import annotations

from typing import Any

from services.trade_feedback.review_metrics import build_trade_review_scorecard
from services.trade_feedback.review_persistence import TradeReviewPersistence
from services.trade_feedback.review_queries import TradeReviewQueries
from services.trade_feedback.review_reports import format_trade_review_scorecard


class TradeReviewService:
    """Read-only scorecard service for labeled paper-trade review."""

    def __init__(self, queries: TradeReviewQueries | None = None) -> None:
        self.queries = queries or TradeReviewQueries()
        self.persistence = TradeReviewPersistence()

    async def export_scorecard(self, days: int = 14) -> dict[str, Any]:
        await self.persistence.ensure_schema()
        rows = await self.queries.get_labeled_trade_rows(days=days)
        unreviewed_count = await self.queries.count_unreviewed_trades(days=days)
        return build_trade_review_scorecard(
            rows,
            days=days,
            unreviewed_count=unreviewed_count,
        )

    async def build_report(self, days: int = 14) -> str:
        scorecard = await self.export_scorecard(days=days)
        return format_trade_review_scorecard(scorecard)
