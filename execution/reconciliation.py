from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

from core.models import Direction, Regime, TradeStatus
from data.brokers.base import BrokerPosition
from db.connection import db

logger = logging.getLogger(__name__)

_OCC_OPTION_SYMBOL_RE = re.compile(
    r"^(?P<underlying>[A-Z]+)(?P<expiry>\d{6})(?P<right>[CP])(?P<strike>\d{8})$"
)


@dataclass(frozen=True)
class PositionIdentity:
    asset_class: str
    ticker: str
    expiry: date | None = None
    strike: float | None = None
    option_side: str | None = None

    def as_key(self) -> tuple:
        strike = None if self.strike is None else round(float(self.strike), 3)
        return (
            self.asset_class,
            self.ticker,
            self.expiry.isoformat() if self.expiry else None,
            strike,
            self.option_side,
        )

    def label(self) -> str:
        if self.asset_class == "option":
            expiry = self.expiry.isoformat() if self.expiry else "?"
            strike = f"{self.strike:g}" if self.strike is not None else "?"
            side = self.option_side or "?"
            return f"{self.ticker} {expiry} {strike} {side}"
        return self.ticker


@dataclass
class ReconciliationItem:
    issue_type: str
    action: str
    identity: PositionIdentity
    broker_symbol: str | None = None
    broker_qty: int | None = None
    db_trade_id: int | None = None
    db_qty: int | None = None
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class ReconciliationReport:
    broker_position_count: int = 0
    db_open_trade_count: int = 0
    matched_count: int = 0
    broker_only_count: int = 0
    db_only_count: int = 0
    qty_mismatch_count: int = 0
    unsupported_count: int = 0
    repair_actions_count: int = 0
    items: list[ReconciliationItem] = field(default_factory=list)

    def summary(self) -> dict[str, int]:
        return {
            "broker_position_count": self.broker_position_count,
            "db_open_trade_count": self.db_open_trade_count,
            "matched_count": self.matched_count,
            "broker_only_count": self.broker_only_count,
            "db_only_count": self.db_only_count,
            "qty_mismatch_count": self.qty_mismatch_count,
            "unsupported_count": self.unsupported_count,
            "repair_actions_count": self.repair_actions_count,
        }


def parse_occ_option_symbol(symbol: str) -> PositionIdentity | None:
    match = _OCC_OPTION_SYMBOL_RE.match(symbol)
    if not match:
        return None

    expiry = match.group("expiry")
    try:
        exp_date = date(
            2000 + int(expiry[:2]),
            int(expiry[2:4]),
            int(expiry[4:6]),
        )
    except ValueError:
        return None

    return PositionIdentity(
        asset_class="option",
        ticker=match.group("underlying"),
        expiry=exp_date,
        strike=int(match.group("strike")) / 1000.0,
        option_side=match.group("right"),
    )


def broker_identity(position: BrokerPosition) -> PositionIdentity | None:
    if position.asset_class in {"option", "us_option"}:
        return parse_occ_option_symbol(position.symbol)
    return PositionIdentity(asset_class="us_equity", ticker=position.symbol)


def normalize_broker_position_snapshot(
    position: BrokerPosition,
    *,
    broker: str | None,
    account_id: str | None,
    service_name: str,
) -> dict[str, Any]:
    """Normalize a broker position into a persistable snapshot row."""
    identity = broker_identity(position)

    asset_class = identity.asset_class if identity is not None else position.asset_class
    underlying = identity.ticker if identity is not None else position.symbol
    option_type = identity.option_side if identity is not None else None
    expiry = identity.expiry if identity is not None else None
    strike = identity.strike if identity is not None else None

    return {
        "service_name": service_name,
        "broker": broker,
        "account_id": account_id,
        "symbol": position.symbol,
        "asset_class": asset_class,
        "underlying": underlying,
        "option_type": option_type,
        "expiry": expiry,
        "strike": strike,
        "qty": int(position.qty),
        "avg_entry_price": float(position.avg_entry_price),
        "market_value": float(position.market_value),
        "unrealized_pl": float(position.unrealized_pl),
        "unrealized_plpc": float(position.unrealized_plpc),
        "raw_payload": position.raw or {},
    }


def db_trade_identity(row: Any) -> PositionIdentity:
    option_type = (row["option_type"] or "").lower()
    if option_type == "stk" or not row["expiry"]:
        return PositionIdentity(asset_class="us_equity", ticker=row["ticker"])

    option_side = "C" if option_type in {"call", "c"} else "P"
    return PositionIdentity(
        asset_class="option",
        ticker=row["ticker"],
        expiry=row["expiry"],
        strike=float(row["strike"]),
        option_side=option_side,
    )


def _credit_spread_long_leg_identity(row: Any) -> PositionIdentity | None:
    fingerprint = row.get("fingerprint") if hasattr(row, "get") else row["fingerprint"]
    if isinstance(fingerprint, str):
        try:
            fingerprint = json.loads(fingerprint)
        except json.JSONDecodeError:
            return None
    if not isinstance(fingerprint, dict) or not fingerprint.get("is_credit_spread"):
        return None

    expiry = row["expiry"]
    ticker = row["ticker"]
    long_strike = fingerprint.get("credit_spread_long_strike")
    right = str(fingerprint.get("credit_spread_right") or "").strip().upper()
    contracts = int(row["contracts"] or 0)
    if not ticker or not expiry or not long_strike or right not in {"C", "P"} or contracts <= 0:
        return None

    return PositionIdentity(
        asset_class="option",
        ticker=ticker,
        expiry=expiry,
        strike=float(long_strike),
        option_side=right,
    )


def signed_db_quantity(row: Any) -> int:
    qty = abs(int(row["contracts"]))
    return qty if row["direction"] == Direction.LONG.value else -qty


def build_reconciliation_report(
    broker_positions: list[BrokerPosition],
    db_open_trades: list[Any],
) -> ReconciliationReport:
    report = ReconciliationReport(
        broker_position_count=len(broker_positions),
        db_open_trade_count=len(db_open_trades),
    )

    broker_map: dict[tuple, tuple[PositionIdentity, BrokerPosition]] = {}
    for position in broker_positions:
        identity = broker_identity(position)
        if identity is None:
            report.unsupported_count += 1
            report.items.append(
                ReconciliationItem(
                    issue_type="unsupported_broker_position",
                    action="manual_review",
                    identity=PositionIdentity(
                        asset_class=position.asset_class,
                        ticker=position.symbol,
                    ),
                    broker_symbol=position.symbol,
                    broker_qty=int(position.qty),
                    details={"asset_class": position.asset_class},
                )
            )
            continue
        broker_map[identity.as_key()] = (identity, position)

    db_map: dict[tuple, tuple[Any, int]] = {}
    credit_spread_long_leg_map: dict[tuple, tuple[Any, int]] = {}
    for row in db_open_trades:
        db_map[db_trade_identity(row).as_key()] = (row, signed_db_quantity(row))
        long_leg_identity = _credit_spread_long_leg_identity(row)
        if long_leg_identity is not None:
            credit_spread_long_leg_map[long_leg_identity.as_key()] = (
                row,
                abs(int(row["contracts"])),
            )

    matched_trade_ids: set[int] = set()

    for key, (identity, broker_pos) in broker_map.items():
        db_entry = db_map.get(key) or credit_spread_long_leg_map.get(key)
        if db_entry is None:
            report.broker_only_count += 1
            report.items.append(
                ReconciliationItem(
                    issue_type="broker_only_position",
                    action="adopt_into_db"
                    if identity.asset_class in {"us_equity", "option"}
                    else "manual_review",
                    identity=identity,
                    broker_symbol=broker_pos.symbol,
                    broker_qty=int(broker_pos.qty),
                    details={"avg_entry_price": float(broker_pos.avg_entry_price)},
                )
            )
            continue

        db_row, db_qty = db_entry
        matched_trade_ids.add(int(db_row["trade_id"]))
        broker_qty = int(broker_pos.qty)
        if db_qty != broker_qty:
            report.qty_mismatch_count += 1
            report.items.append(
                ReconciliationItem(
                    issue_type="quantity_mismatch",
                    action="manual_review",
                    identity=identity,
                    broker_symbol=broker_pos.symbol,
                    broker_qty=broker_qty,
                    db_trade_id=int(db_row["trade_id"]),
                    db_qty=db_qty,
                    details={
                        "db_option_contract": db_row["option_contract"],
                        "db_entry_price": float(db_row["entry_price"]),
                        "broker_avg_entry_price": float(broker_pos.avg_entry_price),
                    },
                )
            )
            continue

        report.matched_count += 1

    for key, (db_row, db_qty) in db_map.items():
        if key in broker_map or int(db_row["trade_id"]) in matched_trade_ids:
            continue
        identity = db_trade_identity(db_row)
        report.db_only_count += 1
        report.items.append(
            ReconciliationItem(
                issue_type="db_only_open_trade",
                action="manual_review",
                identity=identity,
                db_trade_id=int(db_row["trade_id"]),
                db_qty=db_qty,
                details={
                    "option_contract": db_row["option_contract"],
                    "entry_time": db_row["entry_time"].isoformat(),
                    "entry_price": float(db_row["entry_price"]),
                },
            )
        )

    return report


class StartupReconciliationService:
    def __init__(self, service_name: str = "run_paper"):
        self.service_name = service_name
        self._schema_ready = False

    async def ensure_schema(self) -> None:
        if not db.is_initialized:
            return
        if self._schema_ready:
            return

        statements = [
            """
            CREATE TABLE IF NOT EXISTS position_reconciliations (
                reconciliation_id BIGSERIAL PRIMARY KEY,
                service_name TEXT NOT NULL,
                mode TEXT NOT NULL DEFAULT 'startup',
                started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                finished_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                broker_position_count INTEGER NOT NULL DEFAULT 0,
                db_open_trade_count INTEGER NOT NULL DEFAULT 0,
                matched_count INTEGER NOT NULL DEFAULT 0,
                broker_only_count INTEGER NOT NULL DEFAULT 0,
                db_only_count INTEGER NOT NULL DEFAULT 0,
                qty_mismatch_count INTEGER NOT NULL DEFAULT 0,
                unsupported_count INTEGER NOT NULL DEFAULT 0,
                repair_actions_count INTEGER NOT NULL DEFAULT 0,
                metadata JSONB NOT NULL DEFAULT '{}'::jsonb
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_position_reconciliations_service_time
            ON position_reconciliations(service_name, started_at DESC)
            """,
            """
            CREATE TABLE IF NOT EXISTS position_reconciliation_items (
                item_id BIGSERIAL PRIMARY KEY,
                reconciliation_id BIGINT NOT NULL REFERENCES position_reconciliations(reconciliation_id) ON DELETE CASCADE,
                issue_type TEXT NOT NULL,
                action TEXT NOT NULL,
                asset_class TEXT NOT NULL,
                ticker TEXT NOT NULL,
                broker_symbol TEXT,
                broker_qty INTEGER,
                db_trade_id INTEGER,
                db_qty INTEGER,
                details JSONB NOT NULL DEFAULT '{}'::jsonb,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_position_reconciliation_items_reconciliation
            ON position_reconciliation_items(reconciliation_id, created_at)
            """,
            """
            CREATE TABLE IF NOT EXISTS broker_position_snapshots (
                snapshot_id BIGSERIAL PRIMARY KEY,
                captured_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                service_name TEXT NOT NULL,
                mode TEXT NOT NULL DEFAULT 'runtime',
                broker TEXT,
                account_id TEXT,
                symbol TEXT NOT NULL,
                asset_class TEXT NOT NULL,
                underlying TEXT NOT NULL,
                option_type TEXT,
                expiry DATE,
                strike NUMERIC(12,4),
                qty INTEGER NOT NULL,
                avg_entry_price NUMERIC(12,4) NOT NULL DEFAULT 0,
                market_value NUMERIC(14,4) NOT NULL DEFAULT 0,
                unrealized_pl NUMERIC(14,4) NOT NULL DEFAULT 0,
                unrealized_plpc NUMERIC(10,6) NOT NULL DEFAULT 0,
                raw_payload JSONB NOT NULL DEFAULT '{}'::jsonb
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_broker_position_snapshots_service_time
            ON broker_position_snapshots(service_name, captured_at DESC)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_broker_position_snapshots_symbol_time
            ON broker_position_snapshots(symbol, captured_at DESC)
            """,
        ]
        for statement in statements:
            await db.execute(statement)
        self._schema_ready = True

    async def reconcile_startup_positions(
        self, broker_positions: list[BrokerPosition]
    ) -> ReconciliationReport:
        return await self.reconcile_positions(
            broker_positions, mode="startup", persist_if_clean=True
        )

    async def reconcile_runtime_positions(
        self, broker_positions: list[BrokerPosition]
    ) -> ReconciliationReport:
        return await self.reconcile_positions(
            broker_positions,
            mode="runtime",
            persist_if_clean=False,
            adopt_broker_only=False,
        )

    async def reconcile_positions(
        self,
        broker_positions: list[BrokerPosition],
        *,
        mode: str = "startup",
        persist_if_clean: bool = False,
        adopt_broker_only: bool = True,
    ) -> ReconciliationReport:
        await self.ensure_schema()
        snapshot_persisted = False
        snapshot_captured_at: datetime | None = None
        try:
            if broker_positions:
                snapshot_captured_at = await self._persist_broker_position_snapshots(
                    broker_positions,
                    mode=mode,
                )
                snapshot_persisted = True
            else:
                snapshot_persisted = True
        except Exception as exc:
            logger.warning("Failed to persist broker position snapshots: %s", exc)

        db_open_trades = await db.fetch(
            """
            SELECT
                t.trade_id,
                i.ticker,
                t.direction,
                t.option_type,
                t.option_contract,
                t.strike,
                t.expiry,
                t.contracts,
                t.entry_price,
                t.entry_time,
                t.fingerprint
            FROM trades t
            JOIN instruments i ON t.instrument_id = i.instrument_id
            WHERE t.status = 'open'
            """
        )

        report = build_reconciliation_report(broker_positions, db_open_trades)

        for item in report.items:
            if item.issue_type != "broker_only_position":
                continue
            if not adopt_broker_only:
                continue
            if item.identity.asset_class == "us_equity":
                trade_id = await self._adopt_broker_stock_position(item)
            elif item.identity.asset_class == "option":
                trade_id = await self._adopt_broker_option_position(item, mode=mode)
            else:
                continue
            item.db_trade_id = trade_id
            item.action = "adopted_into_db"
            report.repair_actions_count += 1

        if (
            persist_if_clean
            or report.items
            or report.repair_actions_count
            or report.broker_position_count == 0
        ):
            await self._persist_report(
                report,
                mode=mode,
                metadata={
                    "snapshot_persisted": snapshot_persisted,
                    "snapshot_captured_at": snapshot_captured_at.isoformat()
                    if snapshot_captured_at
                    else None,
                },
            )
        return report

    async def _persist_broker_position_snapshots(
        self,
        broker_positions: list[BrokerPosition],
        *,
        mode: str,
        broker: str | None = None,
        account_id: str | None = None,
    ) -> datetime | None:
        if not broker_positions:
            return None

        batch_captured_at = datetime.now(UTC)
        rows = [
            normalize_broker_position_snapshot(
                position,
                broker=broker,
                account_id=account_id,
                service_name=self.service_name,
            )
            for position in broker_positions
        ]

        await db.executemany(
            """
            INSERT INTO broker_position_snapshots (
                captured_at, service_name, mode, broker, account_id, symbol,
                asset_class, underlying, option_type, expiry, strike,
                qty, avg_entry_price, market_value, unrealized_pl,
                unrealized_plpc, raw_payload
            ) VALUES (
                $1, $2, $3, $4, $5, $6,
                $7, $8, $9, $10, $11,
                $12, $13, $14, $15,
                $16, $17::jsonb
            )
            """,
            [
                (
                    batch_captured_at,
                    row["service_name"],
                    mode,
                    row["broker"],
                    row["account_id"],
                    row["symbol"],
                    row["asset_class"],
                    row["underlying"],
                    row["option_type"],
                    row["expiry"],
                    row["strike"],
                    row["qty"],
                    row["avg_entry_price"],
                    row["market_value"],
                    row["unrealized_pl"],
                    row["unrealized_plpc"],
                    json.dumps(row["raw_payload"], default=_json_default),
                )
                for row in rows
            ],
        )
        return batch_captured_at

    async def _ensure_instrument_id(self, ticker: str) -> int:
        instrument_id = await db.fetchval(
            """
            INSERT INTO instruments (ticker, name, in_watchlist)
            VALUES ($1, $1, false)
            ON CONFLICT (ticker) DO UPDATE SET updated_at = NOW()
            RETURNING instrument_id
            """,
            ticker,
        )
        return int(instrument_id)

    async def _adopt_broker_stock_position(self, item: ReconciliationItem) -> int:
        instrument_id = await self._ensure_instrument_id(item.identity.ticker)

        avg_entry_price = float(item.details.get("avg_entry_price", 0) or 0)
        qty = abs(int(item.broker_qty or 0))
        direction = Direction.LONG.value if (item.broker_qty or 0) >= 0 else Direction.SHORT.value

        trade_id = await db.fetchval(
            """
            INSERT INTO trades (
                instrument_id, option_contract, direction, option_type,
                strike, expiry, dte_at_entry, entry_time, entry_price,
                contracts, planned_risk, slippage_entry, status,
                regime, ml_confidence, alpha_score, fingerprint, signal_source
            ) VALUES (
                $1, $2, $3, $4, $5, NULL, 0, $6, $7,
                $8, NULL, 0.0, $9,
                $10, NULL, NULL, $11::jsonb, $12
            )
            RETURNING trade_id
            """,
            instrument_id,
            f"STOCK:{item.identity.ticker}:BROKER_RECON",
            direction,
            "stk",
            avg_entry_price,
            datetime.now(UTC),
            avg_entry_price,
            qty,
            TradeStatus.OPEN.value,
            Regime.UNKNOWN.value,
            "{}",
            "startup_reconcile",
        )
        logger.warning(
            "Reconciliation adopted live broker position into trades table: "
            "trade_id=%s ticker=%s qty=%s direction=%s entry_price=%.4f",
            trade_id,
            item.identity.ticker,
            qty,
            direction,
            avg_entry_price,
        )
        return int(trade_id)

    async def _adopt_broker_option_position(self, item: ReconciliationItem, *, mode: str) -> int:
        instrument_id = await self._ensure_instrument_id(item.identity.ticker)

        avg_entry_price = float(item.details.get("avg_entry_price", 0) or 0)
        qty = abs(int(item.broker_qty or 0))
        direction = Direction.LONG.value if (item.broker_qty or 0) >= 0 else Direction.SHORT.value
        option_type = "call" if item.identity.option_side == "C" else "put"
        expiry = item.identity.expiry
        dte_at_entry = max(0, (expiry - datetime.now(UTC).date()).days) if expiry else 0

        trade_id = await db.fetchval(
            """
            INSERT INTO trades (
                instrument_id, option_contract, direction, option_type,
                strike, expiry, dte_at_entry, entry_time, entry_price,
                contracts, planned_risk, slippage_entry, status,
                regime, ml_confidence, alpha_score, fingerprint, signal_source
            ) VALUES (
                $1, $2, $3, $4,
                $5, $6, $7, $8, $9,
                $10, NULL, 0.0, $11,
                $12, NULL, NULL, $13::jsonb, $14
            )
            RETURNING trade_id
            """,
            instrument_id,
            item.broker_symbol or item.identity.label(),
            direction,
            option_type,
            item.identity.strike,
            expiry,
            dte_at_entry,
            datetime.now(UTC),
            avg_entry_price,
            qty,
            TradeStatus.OPEN.value,
            Regime.UNKNOWN.value,
            json.dumps(
                {
                    "reconcile_mode": mode,
                    "adopted_from": "broker_only_position",
                    "broker_symbol": item.broker_symbol,
                    "broker_qty": item.broker_qty,
                    "asset_class": item.identity.asset_class,
                }
            ),
            "broker_reconcile",
        )
        logger.warning(
            "Reconciliation adopted live broker option into trades table: "
            "trade_id=%s ticker=%s contract=%s qty=%s direction=%s entry_price=%.4f",
            trade_id,
            item.identity.ticker,
            item.broker_symbol,
            qty,
            direction,
            avg_entry_price,
        )
        return int(trade_id)

    async def _persist_report(
        self,
        report: ReconciliationReport,
        *,
        mode: str = "startup",
        metadata: dict[str, Any] | None = None,
    ) -> None:
        payload = report.summary()
        if metadata:
            payload.update(metadata)
        reconciliation_id = await db.fetchval(
            """
            INSERT INTO position_reconciliations (
                service_name, mode, started_at, finished_at,
                broker_position_count, db_open_trade_count, matched_count,
                broker_only_count, db_only_count, qty_mismatch_count,
                unsupported_count, repair_actions_count, metadata
            ) VALUES (
                $1, $2, NOW(), NOW(),
                $3, $4, $5, $6, $7, $8, $9, $10, $11::jsonb
            )
            RETURNING reconciliation_id
            """,
            self.service_name,
            mode,
            report.broker_position_count,
            report.db_open_trade_count,
            report.matched_count,
            report.broker_only_count,
            report.db_only_count,
            report.qty_mismatch_count,
            report.unsupported_count,
            report.repair_actions_count,
            json.dumps(payload),
        )

        if report.items:
            await db.executemany(
                """
                INSERT INTO position_reconciliation_items (
                    reconciliation_id, issue_type, action, asset_class, ticker,
                    broker_symbol, broker_qty, db_trade_id, db_qty, details
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10::jsonb)
                """,
                [
                    (
                        int(reconciliation_id),
                        item.issue_type,
                        item.action,
                        item.identity.asset_class,
                        item.identity.ticker,
                        item.broker_symbol,
                        item.broker_qty,
                        item.db_trade_id,
                        item.db_qty,
                        json.dumps(
                            {
                                **item.details,
                                "label": item.identity.label(),
                                "expiry": item.identity.expiry.isoformat()
                                if item.identity.expiry
                                else None,
                                "strike": item.identity.strike,
                                "option_side": item.identity.option_side,
                            }
                        ),
                    )
                    for item in report.items
                ],
            )


startup_reconciliation_service = StartupReconciliationService()


def _json_default(value: Any) -> Any:
    if isinstance(value, date | datetime):
        return value.isoformat()
    return str(value)
