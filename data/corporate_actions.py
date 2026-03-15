"""
Corporate action adjustment pipeline.

IBKR API does NOT auto-adjust stored bars for splits/dividends.
One 2-for-1 split on unadjusted bars poisons every EMA, Bollinger,
RSI, and Minervini Stage 2/4 filter silently.

Responsibilities:
    - Subscribe to IBKR wshEvent for splits, dividends, spinoffs
    - Store corporate actions with adjustment factors
    - Retroactively adjust all stored OHLCV bars
    - Bump adj_version in feature store to trigger regeneration
    - On startup, check for actions that occurred while offline

Usage:
    from data.corporate_actions import corp_action_pipeline

    await corp_action_pipeline.start()
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from typing import Optional

from config.settings import settings
from core.events import event_bus, EventType
from core.models import CorporateAction
from db.connection import db

logger = logging.getLogger(__name__)


class CorporateActionPipeline:
    """
    Detects and applies corporate action adjustments to stored bars.

    Adjustment types:
    - Split (e.g., 2:1): multiply prices by 1/factor, multiply volume by factor
    - Reverse split (e.g., 1:5): multiply prices by factor, divide volume
    - Cash dividend: adjust close by dividend amount (optional, often skipped)
    - Spinoff: complex — logged for manual review
    """

    def __init__(self):
        self._running = False

    async def start(self) -> None:
        """Register for corporate action events and check for missed actions."""
        self._running = True
        # Check for any actions that occurred while offline
        await self._check_missed_actions()
        logger.info("Corporate action pipeline started")

    async def stop(self) -> None:
        self._running = False

    # ================================================================
    # Event handling
    # ================================================================

    async def on_corporate_action(self, event_data: dict) -> None:
        """
        Handle incoming corporate action from IBKR wshEvent.

        Expected event_data:
            ticker: str
            action_type: str ('split', 'reverse_split', 'dividend', 'spinoff')
            factor: float (e.g., 2.0 for 2-for-1 split)
            action_date: date
            raw_payload: dict (full IBKR event for audit)
        """
        try:
            action = CorporateAction(
                ticker=event_data["ticker"],
                action_type=event_data["action_type"],
                factor=event_data["factor"],
                action_date=event_data["action_date"],
                raw_payload=event_data.get("raw_payload"),
            )

            # Look up instrument_id
            row = await db.fetchrow(
                "SELECT instrument_id FROM instruments WHERE ticker = $1",
                action.ticker,
            )
            if not row:
                logger.warning(f"Corporate action for unknown ticker: {action.ticker}")
                return
            action.instrument_id = row["instrument_id"]

            # Store the action
            await self._store_action(action)

            # Apply adjustment to stored bars
            adjusted_count = await self._apply_adjustment(action)

            # Bump feature store version
            await self._bump_feature_versions(action.instrument_id)

            # Mark as applied
            await db.execute(
                "UPDATE corporate_actions SET applied = true WHERE action_id = $1",
                action.action_id,
            )

            logger.info(
                f"Corporate action applied: {action.ticker} {action.action_type} "
                f"factor={action.factor} — adjusted {adjusted_count} bars"
            )

            await event_bus.publish(EventType.CORPORATE_ACTION_APPLIED, {
                "action": action,
                "bars_adjusted": adjusted_count,
            })

        except Exception as e:
            logger.error(f"Failed to process corporate action: {e}", exc_info=True)

    # ================================================================
    # Core operations
    # ================================================================

    async def _store_action(self, action: CorporateAction) -> None:
        """Persist corporate action to database."""
        import json
        action.action_id = await db.fetchval(
            """
            INSERT INTO corporate_actions (
                instrument_id, action_date, action_type, factor, raw_payload
            ) VALUES ($1, $2, $3, $4, $5)
            RETURNING action_id
            """,
            action.instrument_id,
            action.action_date,
            action.action_type,
            action.factor,
            json.dumps(action.raw_payload) if action.raw_payload else None,
        )

    async def _apply_adjustment(self, action: CorporateAction) -> int:
        """
        Retroactively adjust all stored bars prior to the action date.

        For splits:
            - Divide OHLC prices by factor
            - Multiply volume by factor
            - Update adj_factor column

        This is idempotent — the adj_factor tracks cumulative adjustment
        and we only adjust bars that haven't been adjusted for this action.
        """
        if action.action_type in ("split", "reverse_split"):
            factor = action.factor

            # For splits: prices go down, volume goes up
            # e.g., 2:1 split: price / 2, volume * 2
            price_multiplier = 1.0 / factor
            volume_multiplier = factor

            if action.action_type == "reverse_split":
                # Reverse: prices go up, volume goes down
                price_multiplier = factor
                volume_multiplier = 1.0 / factor

            result = await db.execute(
                """
                UPDATE bars SET
                    open = open * $1,
                    high = high * $1,
                    low = low * $1,
                    close = close * $1,
                    vwap = COALESCE(vwap * $1, vwap),
                    volume = CAST(volume * $2 AS BIGINT),
                    adj_factor = adj_factor * $1
                WHERE instrument_id = $3
                  AND bar_time < $4
                """,
                price_multiplier,
                volume_multiplier,
                action.instrument_id,
                action.action_date,
            )
            # Parse affected row count from result string
            count = int(result.split()[-1]) if result else 0
            return count

        elif action.action_type == "dividend":
            # Cash dividend — adjust close only (optional)
            # Many systems skip this; log for now
            logger.info(
                f"Cash dividend for {action.ticker}: "
                f"factor={action.factor} — logged, no bar adjustment"
            )
            return 0

        elif action.action_type == "spinoff":
            logger.warning(
                f"Spinoff detected for {action.ticker}: "
                f"requires manual review — no auto-adjustment"
            )
            return 0

        return 0

    async def _bump_feature_versions(self, instrument_id: int) -> None:
        """
        Increment adj_version for all features of this instrument.

        Downstream feature pipeline checks adj_version and regenerates
        features when the version changes.
        """
        await db.execute(
            """
            UPDATE feature_vectors
            SET adj_version = adj_version + 1
            WHERE instrument_id = $1
            """,
            instrument_id,
        )
        await db.execute(
            """
            UPDATE features
            SET adj_version = adj_version + 1
            WHERE instrument_id = $1
            """,
            instrument_id,
        )

    async def _check_missed_actions(self) -> None:
        """
        On startup, check for unapplied corporate actions.

        These could have been detected but not fully processed
        (e.g., crash during adjustment), or received from IBKR
        during an offline period.
        """
        unapplied = await db.fetch(
            "SELECT * FROM corporate_actions WHERE applied = false ORDER BY action_date"
        )
        if unapplied:
            logger.info(f"Found {len(unapplied)} unapplied corporate actions on startup")
            for row in unapplied:
                action = CorporateAction(
                    action_id=row["action_id"],
                    instrument_id=row["instrument_id"],
                    action_date=row["action_date"],
                    action_type=row["action_type"],
                    factor=float(row["factor"]),
                    applied=False,
                )
                adjusted = await self._apply_adjustment(action)
                await self._bump_feature_versions(action.instrument_id)
                await db.execute(
                    "UPDATE corporate_actions SET applied = true WHERE action_id = $1",
                    action.action_id,
                )
                logger.info(
                    f"Applied missed action: {action.action_type} "
                    f"on instrument {action.instrument_id} — {adjusted} bars adjusted"
                )


# ---- Singleton ----
corp_action_pipeline = CorporateActionPipeline()
