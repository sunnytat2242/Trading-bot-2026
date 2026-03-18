from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

from db.connection import db
from execution.models import ExecutionIntent
from execution.order_manager import OrderResult, order_manager

logger = logging.getLogger(__name__)


class ExecutionService:
    def __init__(self) -> None:
        self._schema_ready = False

    async def ensure_schema(self) -> None:
        if self._schema_ready:
            return

        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS order_attempts (
                attempt_id BIGSERIAL PRIMARY KEY,
                trade_id INTEGER REFERENCES trades(trade_id),
                ticker TEXT NOT NULL,
                broker_order_id TEXT,
                action TEXT NOT NULL,
                asset_class TEXT NOT NULL,
                status TEXT NOT NULL,
                requested_qty INTEGER NOT NULL DEFAULT 0,
                filled_qty INTEGER NOT NULL DEFAULT 0,
                limit_price NUMERIC(12,4),
                fill_price NUMERIC(12,4),
                reason TEXT,
                payload JSONB NOT NULL DEFAULT '{}'::jsonb,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        await db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_order_attempts_trade
                ON order_attempts(trade_id)
            """
        )
        await db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_order_attempts_ticker_created
                ON order_attempts(ticker, created_at DESC)
            """
        )
        self._schema_ready = True

    async def _insert_attempt(self, intent: ExecutionIntent) -> int:
        payload = {
            "direction": intent.signal.direction.value,
            "option_type": intent.signal.option_type.value if intent.signal.option_type else None,
            "allocation_reason": intent.allocation_reason,
            "risk_budget": intent.risk_budget,
            "ai_conviction": intent.ai_conviction,
            "leg": intent.leg,
            "current_price": intent.current_price,
            "strike": intent.signal.strike,
            "expiry": intent.signal.expiry.isoformat() if intent.signal.expiry else None,
        }
        return await db.fetchval(
            """
            INSERT INTO order_attempts (
                ticker, action, asset_class, status, requested_qty, limit_price, payload
            ) VALUES (
                $1, $2, $3, $4, $5, $6, $7::jsonb
            )
            RETURNING attempt_id
            """,
            intent.ticker,
            "entry",
            intent.asset_class,
            "pending",
            intent.quantity,
            intent.option_quote.mid if intent.option_quote else intent.current_price,
            json.dumps(payload),
        )

    async def _finalize_attempt(
        self,
        attempt_id: int,
        result: OrderResult,
    ) -> None:
        status = "filled" if result.success else (
            "cancelled" if result.action_taken == "cancelled" else "failed"
        )
        await db.execute(
            """
            UPDATE order_attempts
            SET trade_id = $1,
                broker_order_id = $2,
                status = $3,
                filled_qty = $4,
                fill_price = $5,
                reason = $6,
                updated_at = $7
            WHERE attempt_id = $8
            """,
            result.trade_id,
            result.broker_order_id,
            status,
            result.filled_qty,
            result.fill_price if result.fill_price > 0 else None,
            result.reason,
            datetime.now(timezone.utc),
            attempt_id,
        )

    async def execute(self, intent: ExecutionIntent) -> OrderResult:
        await self.ensure_schema()
        attempt_id = await self._insert_attempt(intent)

        try:
            if intent.asset_class == "stock":
                result = await order_manager.execute_stock_entry(
                    signal=intent.signal,
                    shares=intent.quantity,
                    current_price=float(intent.current_price or 0.0),
                )
            elif intent.asset_class == "option":
                if intent.option_quote is None:
                    raise ValueError(f"Option intent missing option_quote for {intent.ticker}")
                result = await order_manager.execute_option_entry(
                    signal=intent.signal,
                    contracts=intent.quantity,
                    option_quote=intent.option_quote,
                    leg=intent.leg,
                )
            else:
                raise ValueError(f"Unsupported asset_class={intent.asset_class}")
        except Exception as exc:
            logger.error(f"Execution service failed for {intent.ticker}: {exc}", exc_info=True)
            result = OrderResult(
                success=False,
                trade_id=None,
                fill_price=0.0,
                contracts=0,
                slippage=0.0,
                action_taken="cancelled",
                reason=f"execution service error: {exc}",
                requested_qty=intent.quantity,
                filled_qty=0,
            )

        await self._finalize_attempt(attempt_id, result)
        return result


execution_service = ExecutionService()
