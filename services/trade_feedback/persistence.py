from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from db.connection import db


class TradeFeedbackPersistence:
    """Persistence layer for additive feedback-service artifacts."""

    def __init__(self) -> None:
        self._schema_ready = False

    async def ensure_schema(self) -> None:
        if self._schema_ready:
            return

        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS strategy_feedback_snapshots (
                snapshot_id BIGSERIAL PRIMARY KEY,
                snapshot_time TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                service_name TEXT NOT NULL,
                lookback_days INTEGER NOT NULL,
                metrics JSONB NOT NULL DEFAULT '{}'::jsonb,
                anomalies JSONB NOT NULL DEFAULT '[]'::jsonb,
                recommendations JSONB NOT NULL DEFAULT '[]'::jsonb,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        await db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_strategy_feedback_snapshots_time
                ON strategy_feedback_snapshots(snapshot_time DESC)
            """
        )
        self._schema_ready = True

    async def save_snapshot(
        self,
        *,
        lookback_days: int,
        snapshot: dict[str, Any],
        anomalies: list[str],
        recommendations: list[str],
    ) -> int:
        await self.ensure_schema()
        return await db.fetchval(
            """
            INSERT INTO strategy_feedback_snapshots (
                snapshot_time, service_name, lookback_days, metrics, anomalies, recommendations
            ) VALUES (
                $1, $2, $3, $4::jsonb, $5::jsonb, $6::jsonb
            )
            RETURNING snapshot_id
            """,
            datetime.now(timezone.utc),
            "trade-feedback",
            lookback_days,
            json.dumps(snapshot, default=_json_default),
            json.dumps(anomalies, default=_json_default),
            json.dumps(recommendations, default=_json_default),
        )


def _json_default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)
