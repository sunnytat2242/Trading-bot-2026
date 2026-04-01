from __future__ import annotations

from typing import Any

from engine.near_miss import load_near_miss_summary
from services.trade_feedback.anomalies import detect_anomalies
from services.trade_feedback.learning_analytics import load_rejected_candidate_learning_summary
from services.trade_feedback.metrics import build_feedback_snapshot
from services.trade_feedback.persistence import TradeFeedbackPersistence
from services.trade_feedback.queries import TradeFeedbackQueries
from services.trade_feedback.recommendations import build_recommendations
from services.trade_feedback.reports import format_feedback_report


class TradeFeedbackService:
    """Read-only service wrapper for trade feedback analytics."""

    def __init__(self, queries: TradeFeedbackQueries | None = None) -> None:
        self.queries = queries or TradeFeedbackQueries()
        self.persistence = TradeFeedbackPersistence()

    async def build_snapshot(self, days: int = 7) -> dict[str, Any]:
        trades = await self.queries.get_recent_trades(days=days)
        order_attempts = await self.queries.get_recent_order_attempts(days=days)
        scan_cycles = await self.queries.get_recent_scan_cycles(days=days)
        daily_state = await self.queries.get_latest_daily_state()
        service_errors = await self.queries.get_recent_service_errors(days=days)
        open_positions = await self.queries.get_open_positions_snapshot()
        closed_option_trades_fn = getattr(self.queries, "get_recent_closed_option_trades", None)
        option_exit_attempts_fn = getattr(self.queries, "get_recent_option_exit_attempts", None)
        closed_option_trades = (
            await closed_option_trades_fn(days=days) if callable(closed_option_trades_fn) else []
        )
        option_exit_attempts = (
            await option_exit_attempts_fn(days=days) if callable(option_exit_attempts_fn) else []
        )
        rejected_candidate_learning = load_rejected_candidate_learning_summary(days=days)
        near_miss_learning = load_near_miss_summary(days=days)

        return build_feedback_snapshot(
            trades=trades,
            order_attempts=order_attempts,
            scan_cycles=scan_cycles,
            daily_state=daily_state,
            service_errors=service_errors,
            open_positions=open_positions,
            closed_option_trades=closed_option_trades,
            option_exit_attempts=option_exit_attempts,
            rejected_candidate_learning=rejected_candidate_learning,
            near_miss_learning=near_miss_learning,
        )

    async def build_report(self, days: int = 7) -> str:
        snapshot = await self.build_snapshot(days=days)
        anomalies = detect_anomalies(snapshot)
        snapshot["recommendations"] = build_recommendations(snapshot, anomalies)
        return format_feedback_report(snapshot, anomalies)

    async def export(self, days: int = 7) -> dict[str, Any]:
        snapshot = await self.build_snapshot(days=days)
        anomalies = detect_anomalies(snapshot)
        recommendations = build_recommendations(snapshot, anomalies)
        snapshot["recommendations"] = recommendations
        return {
            "snapshot": snapshot,
            "anomalies": anomalies,
            "recommendations": recommendations,
        }

    async def save_snapshot(self, days: int = 7) -> int:
        exported = await self.export(days=days)
        return await self.persistence.save_snapshot(
            lookback_days=days,
            snapshot=exported["snapshot"],
            anomalies=exported["anomalies"],
            recommendations=exported["recommendations"],
        )
