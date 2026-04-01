from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from config.settings import settings
from core.clock import market_clock
from data.execution import execution_broker
from db.connection import db
from monitoring.db_queries import monitoring_queries

ET = ZoneInfo("US/Eastern")


@dataclass
class AccountSnapshot:
    equity: float = 0.0
    buying_power: float = 0.0
    realized_pnl: float = 0.0
    unrealized_pnl: float = 0.0

    @property
    def total_day_pnl(self) -> float:
        return self.realized_pnl + self.unrealized_pnl


@dataclass
class PositionSnapshot:
    symbol: str
    qty: str
    avg_entry_price: float
    current_price: float
    unrealized_pl: float
    unrealized_plpc: float


@dataclass
class OperatorSnapshot:
    service_name: str
    service_status: str = "unknown"
    service_pid: int | None = None
    heartbeat_at: datetime | None = None
    market_label: str = "Market CLOSED"
    next_open_label: str | None = None
    db_ok: bool = False
    pool_size: int = 0
    pool_free: int = 0
    recent_errors_1h: int = 0
    mode: str = ""
    broker: str = ""
    trade_mode: str = ""
    account: AccountSnapshot | None = None
    positions: list[PositionSnapshot] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)


class MonitoringStateService:
    """Central monitoring state for operator surfaces and durable health state."""

    def __init__(self, service_name: str = "run_paper"):
        self.service_name = service_name
        self._schema_ready = False

    @staticmethod
    def _normalize_details(details: Any) -> dict[str, Any]:
        if isinstance(details, dict):
            return dict(details)
        if isinstance(details, str):
            try:
                parsed = json.loads(details)
            except json.JSONDecodeError:
                return {"raw_details": details}
            if isinstance(parsed, dict):
                return parsed
            return {"raw_details": details}
        if details is None:
            return {}
        return {"raw_details": details}

    async def ensure_schema(self) -> None:
        if not db.is_initialized:
            return
        if self._schema_ready:
            return

        statements = [
            """
            CREATE TABLE IF NOT EXISTS service_heartbeats (
                heartbeat_id BIGSERIAL PRIMARY KEY,
                service_name TEXT NOT NULL,
                pid INTEGER,
                status TEXT NOT NULL,
                heartbeat_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                details JSONB NOT NULL DEFAULT '{}'::jsonb
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_service_heartbeats_service_time
            ON service_heartbeats(service_name, heartbeat_at DESC)
            """,
            """
            CREATE TABLE IF NOT EXISTS service_events (
                event_id BIGSERIAL PRIMARY KEY,
                service_name TEXT NOT NULL,
                severity TEXT NOT NULL,
                event_type TEXT NOT NULL,
                message TEXT NOT NULL,
                payload JSONB NOT NULL DEFAULT '{}'::jsonb,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_service_events_service_time
            ON service_events(service_name, created_at DESC)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_service_events_type_time
            ON service_events(event_type, created_at DESC)
            """,
            """
            CREATE TABLE IF NOT EXISTS scan_cycles (
                cycle_id BIGSERIAL PRIMARY KEY,
                service_name TEXT NOT NULL,
                started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                finished_at TIMESTAMPTZ,
                market_state TEXT NOT NULL,
                broker_profile TEXT NOT NULL,
                trade_mode TEXT NOT NULL,
                scanner_count INTEGER NOT NULL DEFAULT 0,
                priced_count INTEGER NOT NULL DEFAULT 0,
                minervini_pass_count INTEGER NOT NULL DEFAULT 0,
                gate_pass_count INTEGER NOT NULL DEFAULT 0,
                ai_evaluated_count INTEGER NOT NULL DEFAULT 0,
                ai_approved_count INTEGER NOT NULL DEFAULT 0,
                macro_pass_count INTEGER NOT NULL DEFAULT 0,
                trades_allocated_count INTEGER NOT NULL DEFAULT 0,
                trades_executed_count INTEGER NOT NULL DEFAULT 0,
                skipped_reason TEXT,
                metadata JSONB NOT NULL DEFAULT '{}'::jsonb
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_scan_cycles_service_started
            ON scan_cycles(service_name, started_at DESC)
            """,
        ]
        for statement in statements:
            await db.execute(statement)
        self._schema_ready = True

    async def write_heartbeat(
        self,
        status: str,
        *,
        details: dict[str, Any] | None = None,
        pid: int | None = None,
    ) -> None:
        if not db.is_initialized:
            return
        await self.ensure_schema()
        await db.execute(
            """
            INSERT INTO service_heartbeats (service_name, pid, status, heartbeat_at, details)
            VALUES ($1, $2, $3, NOW(), $4::jsonb)
            """,
            self.service_name,
            pid if pid is not None else os.getpid(),
            status,
            json.dumps(details or {}),
        )

    async def record_event(
        self,
        severity: str,
        event_type: str,
        message: str,
        *,
        payload: dict[str, Any] | None = None,
    ) -> None:
        if not db.is_initialized:
            return
        await self.ensure_schema()
        await db.execute(
            """
            INSERT INTO service_events (service_name, severity, event_type, message, payload)
            VALUES ($1, $2, $3, $4, $5::jsonb)
            """,
            self.service_name,
            severity.upper(),
            event_type,
            message,
            json.dumps(payload or {}),
        )

    async def start_scan_cycle(
        self,
        *,
        market_state: str,
        broker_profile: str,
        trade_mode: str,
        metadata: dict[str, Any] | None = None,
    ) -> int:
        await self.ensure_schema()
        cycle_id = await db.fetchval(
            """
            INSERT INTO scan_cycles (
                service_name, started_at, market_state, broker_profile, trade_mode, metadata
            ) VALUES ($1, NOW(), $2, $3, $4, $5::jsonb)
            RETURNING cycle_id
            """,
            self.service_name,
            market_state,
            broker_profile,
            trade_mode,
            json.dumps(metadata or {}),
        )
        return int(cycle_id)

    async def finish_scan_cycle(
        self,
        cycle_id: int,
        summary: dict[str, Any],
        *,
        skipped_reason: str | None = None,
        trades_executed_count: int = 0,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        if not db.is_initialized:
            return
        await self.ensure_schema()
        payload = {
            "merged_count": int(summary.get("merged_count", 0) or 0),
            "approval_mode": str(summary.get("approval_mode", "ai") or "ai"),
            "source_bucket_counts": summary.get("source_bucket_counts", {}),
            "db_backed_count": int(summary.get("db_backed_count", 0) or 0),
            "priced_count": int(summary.get("priced_count", 0) or 0),
            "ready_count": int(summary.get("ready_count", 0) or 0),
            "warming_count": int(summary.get("warming_count", 0) or 0),
            "unavailable_count": int(summary.get("unavailable_count", 0) or 0),
            "minervini_ambiguous_count": int(summary.get("minervini_ambiguous_count", 0) or 0),
            "freshness_passed_count": int(summary.get("freshness_passed_count", 0) or 0),
            "freshness_blocked_count": int(summary.get("freshness_blocked_count", 0) or 0),
            "freshness_block_reasons": summary.get("freshness_block_reasons", {}),
            "ai_queue_count": int(summary.get("ai_queue_count", 0) or 0),
            "ai_queue_cap": int(summary.get("ai_queue_cap", 0) or 0),
            "ai_deferred_count": int(summary.get("ai_deferred_count", 0) or 0),
            "top_candidates_count": int(summary.get("top_candidates_count", 0) or 0),
            "enriched_count": int(summary.get("enriched_count", 0) or 0),
            "signals_built_count": int(summary.get("signals_built_count", 0) or 0),
            "gate_passed": summary.get("gate_passed", []),
            "gate_blocked": summary.get("gate_blocked", []),
            "ai_approved": summary.get("ai_approved", []),
            "ai_rejected": summary.get("ai_rejected", []),
            "macro_blocked": summary.get("macro_blocked", []),
            "ai_timeouts": int(summary.get("ai_timeouts", 0) or 0),
            "scan_duration_ms": int(summary.get("scan_duration_ms", 0) or 0),
        }
        if metadata:
            payload.update(metadata)

        await db.execute(
            """
            UPDATE scan_cycles
            SET finished_at = NOW(),
                scanner_count = $2,
                priced_count = $3,
                minervini_pass_count = $4,
                gate_pass_count = $5,
                ai_evaluated_count = $6,
                ai_approved_count = $7,
                macro_pass_count = $8,
                trades_allocated_count = $9,
                trades_executed_count = $10,
                skipped_reason = $11,
                metadata = $12::jsonb
            WHERE cycle_id = $1
            """,
            cycle_id,
            int(summary.get("scanner_count", 0) or 0),
            int(summary.get("priced_count", 0) or 0),
            int(summary.get("minervini_passed", 0) or 0),
            len(summary.get("gate_passed", [])),
            int(summary.get("ai_evaluated", 0) or 0),
            len(summary.get("ai_approved", [])),
            max(0, len(summary.get("ai_approved", [])) - len(summary.get("macro_blocked", []))),
            int(summary.get("trades_allocated", 0) or 0),
            trades_executed_count,
            skipped_reason,
            json.dumps(payload),
        )

    async def build_operator_snapshot(
        self,
        *,
        include_positions: bool = True,
    ) -> OperatorSnapshot:
        health = await monitoring_queries.get_system_health()
        heartbeat = await monitoring_queries.get_latest_service_heartbeat(self.service_name)
        reconciliation = await monitoring_queries.get_latest_reconciliation(self.service_name)
        daily_summary = await monitoring_queries.get_daily_summary()

        if market_clock.is_market_open():
            market_label = "Market OPEN"
        elif market_clock.is_pre_market():
            market_label = "Pre-market"
        else:
            market_label = "Market CLOSED"

        next_open_label = None
        if not market_clock.is_market_open():
            next_open_label = market_clock.next_market_open().strftime("%A %H:%M ET")

        snapshot = OperatorSnapshot(
            service_name=self.service_name,
            service_status=heartbeat["status"] if heartbeat else "unknown",
            service_pid=heartbeat["pid"] if heartbeat else None,
            heartbeat_at=heartbeat["heartbeat_at"] if heartbeat else None,
            market_label=market_label,
            next_open_label=next_open_label,
            db_ok=bool(health.get("db_ok", False)),
            pool_size=int(health.get("pool_size", 0) or 0),
            pool_free=int(health.get("pool_free", 0) or 0),
            recent_errors_1h=int(health.get("recent_errors_1h", 0) or 0),
            mode=settings.mode,
            broker=settings.broker,
            trade_mode=settings.trade_mode,
            details=self._normalize_details(
                heartbeat["details"] if heartbeat and "details" in heartbeat else {}
            ),
        )
        if reconciliation:
            snapshot.details["startup_reconciliation"] = {
                "started_at": reconciliation["started_at"].isoformat()
                if reconciliation["started_at"]
                else None,
                "matched_count": reconciliation["matched_count"],
                "broker_only_count": reconciliation["broker_only_count"],
                "db_only_count": reconciliation["db_only_count"],
                "qty_mismatch_count": reconciliation["qty_mismatch_count"],
                "repair_actions_count": reconciliation["repair_actions_count"],
            }

        try:
            account = await execution_broker.get_account()
            realized_pnl = 0.0
            unrealized_pnl = 0.0
            if not daily_summary.get("error"):
                realized_pnl = float(daily_summary.get("realized_pnl", 0) or 0)
                unrealized_pnl = float(daily_summary.get("unrealized_pnl", 0) or 0)
            snapshot.account = AccountSnapshot(
                equity=float(self._get_field(account, "equity", 0) or 0),
                buying_power=float(self._get_field(account, "buying_power", 0) or 0),
                realized_pnl=realized_pnl,
                unrealized_pnl=unrealized_pnl,
            )
        except Exception:
            snapshot.account = None

        if include_positions:
            try:
                positions = await execution_broker.get_positions()
                snapshot.positions = [
                    PositionSnapshot(
                        symbol=str(self._get_field(pos, "symbol", "?")),
                        qty=str(self._get_field(pos, "qty", "?")),
                        avg_entry_price=float(self._get_field(pos, "avg_entry_price", 0) or 0),
                        current_price=float(self._get_field(pos, "current_price", 0) or 0),
                        unrealized_pl=float(self._get_field(pos, "unrealized_pl", 0) or 0),
                        unrealized_plpc=float(self._get_field(pos, "unrealized_plpc", 0) or 0),
                    )
                    for pos in positions
                ]
            except Exception:
                snapshot.positions = []

        return snapshot

    def _get_field(self, obj: Any, key: str, default: Any = None) -> Any:
        if isinstance(obj, dict):
            return obj.get(key, default)
        return getattr(obj, key, default)


monitoring_state = MonitoringStateService()
