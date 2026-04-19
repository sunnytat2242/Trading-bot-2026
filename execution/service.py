from __future__ import annotations

import json
import logging
from dataclasses import asdict, is_dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from config.settings import settings
from db.connection import db
from execution.models import ExecutionIntent, StructuredExecutionPlan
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
        payload = self._build_attempt_payload(intent)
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
            json.dumps(payload, default=_json_default),
        )

    def _build_attempt_payload(self, intent: ExecutionIntent) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "direction": intent.signal.direction.value,
            "option_type": intent.signal.option_type.value if intent.signal.option_type else None,
            "allocation_reason": intent.allocation_reason,
            "risk_budget": intent.risk_budget,
            "ai_conviction": intent.ai_conviction,
            "leg": intent.leg,
            "current_price": intent.current_price,
            "strike": intent.signal.strike,
            "expiry": intent.signal.expiry.isoformat() if intent.signal.expiry else None,
            "trade_mode": settings.trade_mode,
            "options_mode": settings.options.options_mode
            if settings.trade_mode == "options"
            else None,
            "runtime_mode": settings.mode,
            "regime": intent.signal.regime.value if intent.signal.regime else None,
            "ml_confidence": float(intent.signal.ml_confidence)
            if intent.signal.ml_confidence is not None
            else None,
        }
        if intent.signal.fingerprint:
            signal_context = {
                key: intent.signal.fingerprint[key]
                for key in (
                    "setup_type",
                    "bars_since_event",
                    "htf_bias_aligned",
                    "preferred_dte_min",
                    "preferred_dte_max",
                    "legacy_expression_type",
                    "expression_state",
                    "expression_type",
                    "expression_exit_policy",
                    "expression_shadow_mode",
                    "expression_live_behavior",
                    "expression_structure_family",
                    "expression_structure_template_id",
                )
                if key in intent.signal.fingerprint
            }
            if signal_context:
                payload["signal_context"] = signal_context
            option_economics = {
                key: intent.signal.fingerprint[key]
                for key in (
                    "theta_burden",
                    "spread_tax",
                    "iv_richness_soft_penalty",
                    "premium_to_move_ratio",
                    "dte_preference_penalty",
                    "ev_proxy",
                    "ev_proxy_ratio",
                    "ev_veto_reason",
                )
                if key in intent.signal.fingerprint
            }
            if option_economics:
                payload["option_economics"] = option_economics
        structure_plan = self._resolve_structure_plan(intent)
        if structure_plan is not None:
            payload["structure_plan"] = _serialize_dataclass(structure_plan)
            payload["expression_context"] = {
                "deferred_candidate": (
                    dict(intent.signal.fingerprint.get("expression_deferred_candidate") or {})
                    if intent.signal.fingerprint
                    else {}
                ),
                "structure_plan_present": True,
            }
        elif intent.signal.fingerprint:
            deferred_candidate = intent.signal.fingerprint.get("expression_deferred_candidate")
            if isinstance(deferred_candidate, dict) and deferred_candidate:
                payload["expression_context"] = {
                    "deferred_candidate": deferred_candidate,
                }
        if intent.option_quote is not None:
            payload["quote"] = {
                "expiry": intent.option_quote.expiry.isoformat()
                if intent.option_quote.expiry
                else None,
                "strike": intent.option_quote.strike,
                "bid": intent.option_quote.bid,
                "ask": intent.option_quote.ask,
                "mid": intent.option_quote.mid,
                "delta": intent.option_quote.delta,
                "volume": intent.option_quote.volume,
                "open_interest": intent.option_quote.open_interest,
                "dte": intent.option_quote.dte,
                "spread_pct": intent.option_quote.spread_pct,
            }
        if intent.portfolio_greek_snapshot is not None:
            payload["portfolio_greek_snapshot"] = _serialize_dataclass(
                intent.portfolio_greek_snapshot
            )
        if intent.candidate_option_exposure is not None:
            payload["candidate_option_exposure"] = _serialize_dataclass(
                intent.candidate_option_exposure
            )
        if intent.post_trade_portfolio_greek_snapshot is not None:
            payload["post_trade_portfolio_greek_snapshot"] = _serialize_dataclass(
                intent.post_trade_portfolio_greek_snapshot
            )
        return payload

    def _resolve_structure_plan(self, intent: ExecutionIntent) -> StructuredExecutionPlan | None:
        if intent.structure_plan is not None:
            return intent.structure_plan
        if not intent.signal.fingerprint:
            return None
        deferred_candidate = intent.signal.fingerprint.get("expression_deferred_candidate")
        if not isinstance(deferred_candidate, dict) or not deferred_candidate:
            return None
        return StructuredExecutionPlan.from_deferred_candidate(
            deferred_candidate,
            live_behavior=str(
                intent.signal.fingerprint.get("expression_live_behavior") or "legacy_fallback"
            ),
        )

    async def _finalize_attempt(
        self,
        attempt_id: int,
        result: OrderResult,
    ) -> None:
        status = (
            "filled"
            if result.success
            else ("cancelled" if result.action_taken == "cancelled" else "failed")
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
                payload = COALESCE(payload, '{}'::jsonb) || $7::jsonb,
                updated_at = $8
            WHERE attempt_id = $9
            """,
            result.trade_id,
            result.broker_order_id,
            status,
            result.filled_qty,
            result.fill_price if result.fill_price > 0 else None,
            result.reason,
            json.dumps(
                {
                    "success": result.success,
                    "action_taken": result.action_taken,
                    "result_reason": result.reason,
                    "requested_qty": result.requested_qty,
                    "filled_qty": result.filled_qty,
                    "fill_price": result.fill_price if result.fill_price > 0 else None,
                    "slippage": result.slippage,
                    "broker_order_id": result.broker_order_id,
                },
                default=_json_default,
            ),
            datetime.now(UTC),
            attempt_id,
        )

    async def execute(self, intent: ExecutionIntent) -> OrderResult:
        await self.ensure_schema()
        attempt_id = await self._insert_attempt(intent)
        structure_plan = self._resolve_structure_plan(intent)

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
                    structure_plan=structure_plan,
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


def _json_default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _serialize_dataclass(value: Any) -> Any:
    if not is_dataclass(value):
        return value
    payload = asdict(value)
    for key, raw in list(payload.items()):
        if isinstance(raw, date):
            payload[key] = raw.isoformat()
            continue
        if isinstance(raw, datetime):
            payload[key] = raw.isoformat()
    return payload
