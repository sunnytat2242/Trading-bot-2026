from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from db.connection import db


class TradeReviewPersistence:
    """Persistence layer for manual trade review labels."""

    def __init__(self) -> None:
        self._schema_ready = False

    async def ensure_schema(self) -> None:
        if self._schema_ready:
            return

        statements = [
            """
            CREATE TABLE IF NOT EXISTS trade_review_labels (
                review_id BIGSERIAL PRIMARY KEY,
                trade_id INTEGER NOT NULL UNIQUE REFERENCES trades(trade_id) ON DELETE CASCADE,
                reviewed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                reviewer TEXT NOT NULL DEFAULT 'manual',
                setup_family TEXT NOT NULL,
                entry_confirmation TEXT NOT NULL,
                direction_alignment TEXT NOT NULL,
                thesis_confirmed_3bars BOOLEAN,
                execution_quality TEXT NOT NULL,
                exit_quality TEXT NOT NULL,
                dominant_failure TEXT NOT NULL DEFAULT 'none',
                lesson TEXT,
                metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_trade_review_labels_reviewed_at
                ON trade_review_labels(reviewed_at DESC)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_trade_review_labels_setup_family
                ON trade_review_labels(setup_family, reviewed_at DESC)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_trade_review_labels_dominant_failure
                ON trade_review_labels(dominant_failure, reviewed_at DESC)
            """,
        ]

        for statement in statements:
            await db.execute(statement)
        self._schema_ready = True

    async def save_label(
        self,
        *,
        trade_id: int,
        reviewer: str = "manual",
        setup_family: str,
        entry_confirmation: str,
        direction_alignment: str,
        thesis_confirmed_3bars: bool | None,
        execution_quality: str,
        exit_quality: str,
        dominant_failure: str,
        lesson: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> int:
        await self.ensure_schema()
        row = await db.fetchrow(
            """
            INSERT INTO trade_review_labels (
                trade_id, reviewed_at, reviewer, setup_family, entry_confirmation,
                direction_alignment, thesis_confirmed_3bars, execution_quality,
                exit_quality, dominant_failure, lesson, metadata
            ) VALUES (
                $1, $2, $3, $4, $5,
                $6, $7, $8,
                $9, $10, $11, $12::jsonb
            )
            ON CONFLICT (trade_id) DO UPDATE
            SET reviewed_at = EXCLUDED.reviewed_at,
                reviewer = EXCLUDED.reviewer,
                setup_family = EXCLUDED.setup_family,
                entry_confirmation = EXCLUDED.entry_confirmation,
                direction_alignment = EXCLUDED.direction_alignment,
                thesis_confirmed_3bars = EXCLUDED.thesis_confirmed_3bars,
                execution_quality = EXCLUDED.execution_quality,
                exit_quality = EXCLUDED.exit_quality,
                dominant_failure = EXCLUDED.dominant_failure,
                lesson = EXCLUDED.lesson,
                metadata = EXCLUDED.metadata,
                updated_at = NOW()
            RETURNING review_id
            """,
            trade_id,
            datetime.now(UTC),
            reviewer,
            setup_family,
            entry_confirmation,
            direction_alignment,
            thesis_confirmed_3bars,
            execution_quality,
            exit_quality,
            dominant_failure,
            lesson,
            json.dumps(metadata or {}),
        )
        return int(row["review_id"]) if row else 0
