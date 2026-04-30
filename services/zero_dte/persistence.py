from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from db.connection import db
from engines.zero_dte.models import ExpectedMove, MarketContext, RiskDecision, StrategyCandidate


class ZeroDTEPersistence:
    """Additive persistence layer for zero-DTE candidates and risk artifacts."""

    def __init__(self) -> None:
        self._schema_ready = False

    def _schema_path(self) -> Path:
        return Path(__file__).resolve().parents[2] / "db" / "zero_dte_schema.sql"

    def _load_schema_sql(self) -> str:
        return self._schema_path().read_text()

    async def ensure_schema(self) -> None:
        if self._schema_ready:
            return

        schema_sql = self._load_schema_sql()
        async with db.acquire() as conn:
            await conn.execute(schema_sql)
        self._schema_ready = True

    async def save_candidate(
        self,
        *,
        candidate: StrategyCandidate,
        market_context: MarketContext | None = None,
        expected_move: ExpectedMove | None = None,
        premium_context: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        await self.ensure_schema()

        premium_context = premium_context or {}
        metadata = metadata or {}
        now = datetime.now(UTC)

        async with db.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    """
                    INSERT INTO zero_dte_candidates (
                        candidate_id,
                        trade_id,
                        symbol,
                        strategy_type,
                        candidate_status,
                        snapshot_time,
                        session_phase,
                        entry_net_credit,
                        width_points,
                        max_loss,
                        score,
                        day_type,
                        context_confidence,
                        risk_mode,
                        expected_move_points,
                        upper_expected_move,
                        lower_expected_move,
                        move_consumed_pct,
                        premium_state,
                        context_reason_codes,
                        reason_codes,
                        premium_context,
                        metadata,
                        updated_at
                    ) VALUES (
                        $1, $2, $3, $4, $5, $6, $7, $8, $9, $10,
                        $11, $12, $13, $14, $15, $16, $17, $18, $19,
                        $20::jsonb, $21::jsonb, $22::jsonb, $23::jsonb, $24
                    )
                    ON CONFLICT (candidate_id) DO UPDATE SET
                        trade_id = EXCLUDED.trade_id,
                        symbol = EXCLUDED.symbol,
                        strategy_type = EXCLUDED.strategy_type,
                        candidate_status = EXCLUDED.candidate_status,
                        snapshot_time = EXCLUDED.snapshot_time,
                        session_phase = EXCLUDED.session_phase,
                        entry_net_credit = EXCLUDED.entry_net_credit,
                        width_points = EXCLUDED.width_points,
                        max_loss = EXCLUDED.max_loss,
                        score = EXCLUDED.score,
                        day_type = EXCLUDED.day_type,
                        context_confidence = EXCLUDED.context_confidence,
                        risk_mode = EXCLUDED.risk_mode,
                        expected_move_points = EXCLUDED.expected_move_points,
                        upper_expected_move = EXCLUDED.upper_expected_move,
                        lower_expected_move = EXCLUDED.lower_expected_move,
                        move_consumed_pct = EXCLUDED.move_consumed_pct,
                        premium_state = EXCLUDED.premium_state,
                        context_reason_codes = EXCLUDED.context_reason_codes,
                        reason_codes = EXCLUDED.reason_codes,
                        premium_context = EXCLUDED.premium_context,
                        metadata = EXCLUDED.metadata,
                        updated_at = EXCLUDED.updated_at
                    """,
                    candidate.candidate_id,
                    candidate.trade_id,
                    candidate.symbol,
                    candidate.strategy.value,
                    "built",
                    candidate.snapshot_time,
                    candidate.session_phase.value,
                    candidate.entry_net_credit,
                    candidate.width_points,
                    candidate.max_loss,
                    candidate.score,
                    market_context.day_type.value if market_context else None,
                    market_context.confidence if market_context else None,
                    market_context.risk_mode if market_context else None,
                    expected_move.expected_move_points if expected_move else None,
                    expected_move.upper_expected_move if expected_move else None,
                    expected_move.lower_expected_move if expected_move else None,
                    expected_move.move_consumed_pct if expected_move else None,
                    premium_context.get("premium_state"),
                    json.dumps(
                        list(market_context.reason_codes) if market_context else [],
                        default=_json_default,
                    ),
                    json.dumps(list(candidate.reason_codes), default=_json_default),
                    json.dumps(premium_context, default=_json_default),
                    json.dumps(metadata, default=_json_default),
                    now,
                )

                await conn.execute(
                    "DELETE FROM zero_dte_candidate_legs WHERE candidate_id = $1",
                    candidate.candidate_id,
                )
                await conn.executemany(
                    """
                    INSERT INTO zero_dte_candidate_legs (
                        candidate_id,
                        leg_id,
                        action,
                        right_type,
                        strike,
                        expiry,
                        quantity,
                        option_symbol,
                        broker_contract_id,
                        bid,
                        ask,
                        mid,
                        delta,
                        updated_at
                    ) VALUES (
                        $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14
                    )
                    """,
                    [
                        (
                            candidate.candidate_id,
                            leg.leg_id,
                            leg.action,
                            leg.right,
                            leg.strike,
                            leg.expiry,
                            leg.quantity,
                            leg.option_symbol,
                            leg.broker_contract_id,
                            leg.bid,
                            leg.ask,
                            leg.mid,
                            leg.delta,
                            now,
                        )
                        for leg in candidate.legs
                    ],
                )

        return candidate.candidate_id

    async def save_risk_decision(
        self,
        *,
        candidate_id: str,
        decision: RiskDecision,
        scope: str = "candidate",
        trade_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        await self.ensure_schema()

        metadata = metadata or {}
        now = datetime.now(UTC)
        status = "risk_approved" if decision.approved else "risk_rejected"

        async with db.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    """
                    UPDATE zero_dte_candidates
                    SET risk_approved = $2,
                        risk_position_size = $3,
                        risk_budget_used_pct = $4,
                        risk_reason_codes = $5::jsonb,
                        candidate_status = $6,
                        updated_at = $7
                    WHERE candidate_id = $1
                    """,
                    candidate_id,
                    decision.approved,
                    decision.position_size,
                    decision.risk_budget_used_pct,
                    json.dumps(list(decision.risk_reason_codes), default=_json_default),
                    status,
                    now,
                )

                if decision.risk_reason_codes:
                    await conn.executemany(
                        """
                        INSERT INTO zero_dte_risk_events (
                            event_time,
                            severity,
                            scope,
                            candidate_id,
                            trade_id,
                            target_id,
                            reason_code,
                            metadata
                        ) VALUES (
                            $1, $2, $3, $4, $5, $6, $7, $8::jsonb
                        )
                        """,
                        [
                            (
                                now,
                                "warning" if decision.approved else "hard_stop",
                                scope,
                                candidate_id,
                                trade_id,
                                candidate_id,
                                reason_code,
                                json.dumps(metadata, default=_json_default),
                            )
                            for reason_code in decision.risk_reason_codes
                        ],
                    )

    async def get_candidate_row(self, candidate_id: str):
        await self.ensure_schema()
        return await db.fetchrow(
            "SELECT * FROM zero_dte_candidates WHERE candidate_id = $1",
            candidate_id,
        )

    async def get_candidate_for_trade(self, trade_id: str) -> dict | None:
        await self.ensure_schema()
        row = await db.fetchrow(
            "SELECT * FROM zero_dte_candidates WHERE trade_id = $1",
            trade_id,
        )
        if row is None:
            return None
        candidate_legs = await db.fetch(
            "SELECT * FROM zero_dte_candidate_legs WHERE candidate_id = $1 ORDER BY candidate_leg_id",
            row["candidate_id"],
        )
        position_legs = await db.fetch(
            "SELECT * FROM zero_dte_position_legs WHERE trade_id = $1 ORDER BY position_leg_id",
            trade_id,
        )
        return {
            "candidate": dict(row),
            "legs": self._merge_trade_legs(
                candidate_legs=[dict(leg) for leg in candidate_legs],
                position_legs=[dict(leg) for leg in position_legs],
            ),
        }

    def _merge_trade_legs(
        self,
        *,
        candidate_legs: list[dict[str, Any]],
        position_legs: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Overlay executed position legs onto candidate legs.

        Candidate legs retain contract metadata such as option symbols. Executed
        position legs carry the broker-filled quantity and prices. Monitoring and
        close flows must use the executed quantity once the trade is open.
        """
        if not position_legs:
            return candidate_legs

        candidate_by_leg_id = {
            str(leg.get("leg_id") or ""): dict(leg)
            for leg in candidate_legs
            if str(leg.get("leg_id") or "")
        }
        merged: list[dict[str, Any]] = []
        merged_leg_ids: set[str] = set()

        for position_leg in position_legs:
            leg_id = str(position_leg.get("leg_id") or "")
            base_leg = dict(candidate_by_leg_id.get(leg_id, {}))
            base_leg.update(position_leg)
            merged.append(base_leg)
            if leg_id:
                merged_leg_ids.add(leg_id)

        for candidate_leg in candidate_legs:
            leg_id = str(candidate_leg.get("leg_id") or "")
            if leg_id and leg_id in merged_leg_ids:
                continue
            merged.append(dict(candidate_leg))

        return merged

    async def save_position_open(
        self,
        *,
        candidate,
        filled_credit: float,
        opened_at: datetime,
    ) -> None:
        await self.ensure_schema()
        now = datetime.now(UTC)
        async with db.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO zero_dte_positions (
                    trade_id, candidate_id, symbol, strategy_type,
                    status, opened_at, entry_credit,
                    metadata, created_at, updated_at
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9, $10)
                ON CONFLICT (trade_id) DO NOTHING
                """,
                candidate.trade_id,
                candidate.candidate_id,
                candidate.symbol,
                candidate.strategy.value,
                "open",
                opened_at,
                filled_credit,
                "{}",
                now,
                now,
            )

    async def save_position_mark(
        self,
        *,
        trade_id: str,
        debit_to_close: float,
        pnl: float,
        phase: str,
        short_put_distance_points: float | None = None,
        short_call_distance_points: float | None = None,
    ) -> None:
        await self.ensure_schema()
        now = datetime.now(UTC)
        async with db.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO zero_dte_marks (
                    trade_id, mark_time, debit_to_close, pnl, session_phase,
                    short_put_distance_points, short_call_distance_points, metadata
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb)
                """,
                trade_id,
                now,
                debit_to_close,
                pnl,
                phase,
                short_put_distance_points,
                short_call_distance_points,
                "{}",
            )
            await conn.execute(
                """
                UPDATE zero_dte_positions
                SET current_debit_to_close = $2, current_pnl = $3, updated_at = $4,
                    short_put_distance_points = COALESCE($5, short_put_distance_points),
                    short_call_distance_points = COALESCE($6, short_call_distance_points)
                WHERE trade_id = $1
                """,
                trade_id,
                debit_to_close,
                pnl,
                now,
                short_put_distance_points,
                short_call_distance_points,
            )

    async def save_position_legs(
        self,
        *,
        trade_id: str,
        legs: list[dict],
    ) -> None:
        """Write executed legs to zero_dte_position_legs (upsert by trade_id + leg_id)."""
        if not legs:
            return
        await self.ensure_schema()
        now = datetime.now(UTC)
        async with db.acquire() as conn:
            await conn.executemany(
                """
                INSERT INTO zero_dte_position_legs (
                    trade_id, leg_id, action, right_type, strike, expiry,
                    quantity, entry_price, status, metadata, created_at, updated_at
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10::jsonb, $11, $12)
                ON CONFLICT (trade_id, leg_id) DO UPDATE
                    SET entry_price = EXCLUDED.entry_price,
                        quantity    = EXCLUDED.quantity,
                        updated_at  = EXCLUDED.updated_at
                """,
                [
                    (
                        trade_id,
                        leg["leg_id"],
                        leg["action"],
                        leg["right_type"],
                        leg["strike"],
                        leg["expiry"],
                        leg["quantity"],
                        leg.get("entry_price"),
                        "open",
                        "{}",
                        now,
                        now,
                    )
                    for leg in legs
                ],
            )

    async def save_position_close(
        self,
        *,
        trade_id: str,
        exit_debit: float,
        realized_pnl: float,
        exit_reason: str,
        closed_at: datetime,
    ) -> None:
        await self.ensure_schema()
        now = datetime.now(UTC)
        async with db.acquire() as conn:
            await conn.execute(
                """
                UPDATE zero_dte_positions
                SET status = 'closed',
                    closed_at = $2,
                    exit_debit = $3,
                    realized_pnl = $4,
                    metadata = jsonb_set(
                        COALESCE(metadata, '{}'::jsonb),
                        '{exit_reason}',
                        to_jsonb($5::text)
                    ),
                    updated_at = $6
                WHERE trade_id = $1
                """,
                trade_id,
                closed_at,
                exit_debit,
                realized_pnl,
                exit_reason,
                now,
            )

    async def get_open_positions(self) -> list[dict]:
        await self.ensure_schema()
        rows = await db.fetch(
            "SELECT * FROM zero_dte_positions WHERE status = 'open' ORDER BY opened_at DESC"
        )
        return [dict(row) for row in rows]

    async def get_todays_trade_count(
        self,
        *,
        trading_day: date,
        symbols: list[str],
    ) -> int:
        """Return how many positions were opened for the given symbols on trading_day (ET)."""
        await self.ensure_schema()
        result = await db.fetchval(
            """
            SELECT COUNT(*)
            FROM zero_dte_positions
            WHERE (opened_at AT TIME ZONE 'US/Eastern')::date = $1
              AND symbol = ANY($2)
            """,
            trading_day,
            symbols,
        )
        return int(result or 0)

    async def get_todays_traded_symbols(
        self,
        *,
        trading_day: date,
        symbols: list[str],
    ) -> set[str]:
        """Return the SET of symbols that had a position opened on trading_day (ET).

        Used to populate the in-memory _entered_symbols across runtime restarts
        so the same-day re-entry block in _execute_iron_corridor_candidate
        survives a process bounce.
        """
        await self.ensure_schema()
        rows = await db.fetch(
            """
            SELECT DISTINCT symbol
            FROM zero_dte_positions
            WHERE (opened_at AT TIME ZONE 'US/Eastern')::date = $1
              AND symbol = ANY($2)
            """,
            trading_day,
            symbols,
        )
        return {str(r["symbol"]).upper() for r in rows if r.get("symbol")}


zero_dte_persistence = ZeroDTEPersistence()


def _json_default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        return value.isoformat()
    return value
