from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from typing import Any

from db.connection import db
from execution.reconciliation import db_trade_identity, signed_db_quantity

BROKER_SNAPSHOT_FRESHNESS = timedelta(minutes=15)


_LATEST_BROKER_POSITIONS_QUERY = """
WITH ranked AS (
    SELECT
        snapshot_id,
        captured_at,
        service_name,
        broker,
        account_id,
        symbol,
        asset_class,
        underlying,
        option_type,
        expiry,
        strike,
        qty,
        avg_entry_price,
        market_value,
        unrealized_pl,
        unrealized_plpc,
        raw_payload,
        ROW_NUMBER() OVER (
            PARTITION BY
                COALESCE(broker, ''),
                COALESCE(account_id, ''),
                underlying,
                COALESCE(expiry, DATE '1900-01-01'),
                COALESCE(strike, -1),
                COALESCE(option_type, '')
            ORDER BY captured_at DESC, snapshot_id DESC
        ) AS rn
    FROM broker_position_snapshots
    WHERE service_name = $1
)
SELECT
    snapshot_id,
    captured_at,
    service_name,
    broker,
    account_id,
    symbol,
    asset_class,
    underlying,
    option_type,
    expiry,
    strike,
    qty,
    avg_entry_price,
    market_value,
    unrealized_pl,
    unrealized_plpc,
    raw_payload
FROM ranked
WHERE rn = 1
  AND qty <> 0
ORDER BY underlying, expiry NULLS FIRST, strike NULLS FIRST, option_type NULLS FIRST
"""

_OPEN_TRADES_QUERY = """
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
    ts.family AS structure_family,
    ts.template_id AS structure_template_id,
    ts.execution_mode AS structure_execution_mode,
    ts.live_behavior AS structure_live_behavior,
    ts.execution_ready AS structure_execution_ready
FROM trades t
JOIN instruments i ON t.instrument_id = i.instrument_id
LEFT JOIN trade_structures ts ON ts.trade_id = t.trade_id
WHERE t.status = 'open'
"""

_LATEST_RECONCILIATION_SUMMARY_QUERY = """
SELECT
    started_at,
    broker_position_count,
    metadata
FROM position_reconciliations
WHERE service_name = $1
ORDER BY started_at DESC
LIMIT 1
"""


async def get_latest_broker_positions(service_name: str = "run_paper") -> list[Any]:
    return await db.fetch(_LATEST_BROKER_POSITIONS_QUERY, service_name)


async def get_latest_reconciliation_summary(service_name: str = "run_paper") -> Any:
    return await db.fetchrow(_LATEST_RECONCILIATION_SUMMARY_QUERY, service_name)


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def filter_latest_snapshot_batch(positions: list[Any]) -> list[Any]:
    """Treat the newest captured snapshot set as authoritative.

    broker_position_snapshots only stores non-zero rows, so older positions can linger
    historically after they are closed at the broker. Restricting reporting to the most
    recent capture batch prevents stale broker-only rows from surviving indefinitely.
    """
    if not positions:
        return []

    latest_captured_at = _as_utc(max(row["captured_at"] for row in positions))
    assert latest_captured_at is not None
    return [row for row in positions if _as_utc(row["captured_at"]) == latest_captured_at]


def _empty_snapshot_view_for_timestamp(captured_at: datetime | None) -> dict[str, Any]:
    normalized = _as_utc(captured_at)
    if normalized is None:
        return {
            "available": False,
            "fresh": False,
            "reason": "missing",
            "error": None,
            "positions": [],
            "captured_at": None,
        }
    freshness_cutoff = datetime.now(UTC) - BROKER_SNAPSHOT_FRESHNESS
    fresh = normalized >= freshness_cutoff
    return {
        "available": fresh,
        "fresh": fresh,
        "reason": None if fresh else "stale",
        "error": None,
        "positions": [],
        "captured_at": normalized,
    }


def _normalize_reconciliation_metadata(metadata: Any) -> dict[str, Any]:
    if isinstance(metadata, dict):
        return dict(metadata)
    if isinstance(metadata, str):
        try:
            parsed = json.loads(metadata)
        except json.JSONDecodeError:
            return {}
        return dict(parsed) if isinstance(parsed, dict) else {}
    return {}


async def load_latest_broker_positions_view(service_name: str = "run_paper") -> dict[str, Any]:
    try:
        positions = await get_latest_broker_positions(service_name)
    except Exception as exc:
        return {
            "available": False,
            "fresh": False,
            "reason": "query_error",
            "error": str(exc),
            "positions": [],
            "captured_at": None,
        }

    latest_reconciliation = await get_latest_reconciliation_summary(service_name)
    latest_flat_book_at = None
    latest_snapshot_persisted = None
    latest_snapshot_captured_at = None
    if latest_reconciliation:
        reconciliation_metadata = _normalize_reconciliation_metadata(
            latest_reconciliation.get("metadata")
        )
        latest_snapshot_persisted = reconciliation_metadata.get("snapshot_persisted")
        latest_snapshot_captured_at = (
            _as_utc(datetime.fromisoformat(reconciliation_metadata["snapshot_captured_at"]))
            if reconciliation_metadata.get("snapshot_captured_at")
            else None
        )

    if latest_reconciliation and int(latest_reconciliation["broker_position_count"] or 0) == 0:
        latest_flat_book_at = _as_utc(latest_reconciliation["started_at"])

    if not positions:
        if latest_flat_book_at is not None:
            return _empty_snapshot_view_for_timestamp(latest_flat_book_at)
        if latest_reconciliation and latest_snapshot_persisted is False:
            return {
                "available": False,
                "fresh": False,
                "reason": "incomplete",
                "error": None,
                "positions": [],
                "captured_at": None,
            }
        return {
            "available": False,
            "fresh": False,
            "reason": "missing",
            "error": None,
            "positions": [],
            "captured_at": None,
        }

    positions = list(positions)
    if latest_snapshot_captured_at is not None:
        positions = [
            row for row in positions if _as_utc(row["captured_at"]) == latest_snapshot_captured_at
        ]
        if (
            latest_reconciliation
            and int(latest_reconciliation["broker_position_count"] or 0) > 0
            and not positions
        ):
            return {
                "available": False,
                "fresh": False,
                "reason": "missing",
                "error": None,
                "positions": [],
                "captured_at": latest_snapshot_captured_at,
            }
    else:
        positions = filter_latest_snapshot_batch(positions)
    latest_captured_at = _as_utc(max(row["captured_at"] for row in positions))
    assert latest_captured_at is not None
    if latest_flat_book_at is not None and latest_flat_book_at > latest_captured_at:
        return _empty_snapshot_view_for_timestamp(latest_flat_book_at)
    if (
        latest_reconciliation
        and int(latest_reconciliation["broker_position_count"] or 0) > 0
        and latest_snapshot_persisted is False
    ):
        return {
            "available": False,
            "fresh": False,
            "reason": "incomplete",
            "error": None,
            "positions": [],
            "captured_at": latest_captured_at,
        }
    freshness_cutoff = datetime.now(UTC) - BROKER_SNAPSHOT_FRESHNESS
    fresh = latest_captured_at >= freshness_cutoff
    return {
        "available": fresh,
        "fresh": fresh,
        "reason": None if fresh else "stale",
        "error": None,
        "positions": positions,
        "captured_at": latest_captured_at,
    }


async def summarize_latest_broker_positions(service_name: str = "run_paper") -> dict[str, Any]:
    snapshot_view = await load_latest_broker_positions_view(service_name)
    positions = snapshot_view["positions"]
    if not snapshot_view["available"]:
        return {
            "available": False,
            "fresh": snapshot_view["fresh"],
            "reason": snapshot_view["reason"],
            "error": snapshot_view["error"],
            "position_count": len(positions),
            "unrealized_pnl": 0.0,
            "captured_at": snapshot_view["captured_at"],
        }

    unrealized_pnl = sum(float(row["unrealized_pl"] or 0) for row in positions)
    return {
        "available": True,
        "fresh": True,
        "reason": None,
        "error": None,
        "position_count": len(positions),
        "unrealized_pnl": unrealized_pnl,
        "captured_at": snapshot_view["captured_at"],
    }


def _structured_trade_requires_manual_exit(row: Any) -> bool:
    return bool(row.get("structure_family"))


def _exit_automation_status(row: Any) -> str:
    if not _structured_trade_requires_manual_exit(row):
        return "legacy_single_leg_ready"
    if bool(row.get("structure_execution_ready", False)):
        return "structured_exit_not_enabled"
    return "structured_plan_pending"


async def _load_trade_structure_context_map(trade_ids: list[int]) -> dict[int, dict[str, Any]]:
    normalized_ids = [int(trade_id) for trade_id in trade_ids if int(trade_id) > 0]
    if not normalized_ids:
        return {}

    rows = await db.fetch(
        """
        SELECT
            ts.trade_id,
            tsl.leg_id,
            tsl.action,
            tsl."right",
            tsl.quantity_ratio,
            tsl.role,
            tsl.target_delta,
            tsl.target_width,
            tsl.metadata
        FROM trade_structures ts
        JOIN trade_structure_legs tsl ON tsl.structure_id = ts.structure_id
        WHERE ts.trade_id = ANY($1::int[])
        ORDER BY ts.trade_id, tsl.structure_leg_id
        """,
        normalized_ids,
    )

    context_map: dict[int, dict[str, Any]] = {}
    for row in rows:
        trade_id = int(row["trade_id"])
        bucket = context_map.setdefault(trade_id, {"structure_legs": []})
        bucket["structure_legs"].append(
            {
                "leg_id": row["leg_id"],
                "action": row["action"],
                "right": row["right"],
                "quantity_ratio": int(row["quantity_ratio"] or 1),
                "role": row["role"],
                "target_delta": (
                    float(row["target_delta"]) if row["target_delta"] is not None else None
                ),
                "target_width": (
                    float(row["target_width"]) if row["target_width"] is not None else None
                ),
                "metadata": row["metadata"] or {},
            }
        )
    return context_map


def resolve_live_positions_view(
    snapshot_view: dict[str, Any], db_open_trades: list[Any]
) -> dict[str, Any]:
    if not snapshot_view["available"]:
        return {
            "available": False,
            "fresh": snapshot_view["fresh"],
            "reason": snapshot_view["reason"],
            "error": snapshot_view["error"],
            "captured_at": snapshot_view["captured_at"],
            "positions": [
                _resolved_row_from_db(
                    row,
                    source="db_open_trades",
                    resolution_status="broker_truth_unavailable",
                )
                for row in db_open_trades
            ],
        }

    broker_map = {_broker_snapshot_identity(row): row for row in snapshot_view["positions"]}
    db_map = {db_trade_identity(row).as_key(): row for row in db_open_trades}

    resolved_positions: list[dict[str, Any]] = []

    for key, broker_row in broker_map.items():
        resolved = _resolved_row_from_broker(broker_row)
        db_row = db_map.get(key)
        if db_row is None:
            resolved.update(
                {
                    "resolution_status": "broker_only",
                    "quantity_trusted": True,
                    "safe_for_automation": False,
                }
            )
            resolved_positions.append(resolved)
            continue

        db_qty = signed_db_quantity(db_row)
        broker_qty = int(broker_row["qty"])
        resolved["trade_id"] = int(db_row["trade_id"])
        resolved["db_qty"] = db_qty
        resolved["structure_family"] = db_row.get("structure_family")
        resolved["structure_template_id"] = db_row.get("structure_template_id")
        resolved["structure_execution_mode"] = db_row.get("structure_execution_mode")
        resolved["structure_live_behavior"] = db_row.get("structure_live_behavior")
        resolved["structure_execution_ready"] = bool(db_row.get("structure_execution_ready", False))
        resolved["structure_legs"] = list(db_row.get("structure_legs") or [])
        resolved["exit_automation_status"] = _exit_automation_status(db_row)

        if db_qty == broker_qty:
            resolved.update(
                {
                    "resolution_status": "matched",
                    "quantity_trusted": True,
                    "safe_for_automation": not _structured_trade_requires_manual_exit(db_row),
                }
            )
        else:
            resolved.update(
                {
                    "resolution_status": "quantity_mismatch",
                    "quantity_trusted": False,
                    "safe_for_automation": False,
                }
            )
        resolved_positions.append(resolved)

    for key, db_row in db_map.items():
        if key in broker_map:
            continue
        resolved_positions.append(
            _resolved_row_from_db(
                db_row,
                source="db_open_trades",
                resolution_status="db_only",
            )
        )

    return {
        "available": True,
        "fresh": True,
        "reason": None,
        "error": None,
        "captured_at": snapshot_view["captured_at"],
        "positions": resolved_positions,
    }


def broker_row_to_reporting_position(row: Any) -> dict[str, Any]:
    option_type = (row["option_type"] or "").upper()
    option_label = ""
    if option_type == "C":
        option_label = "call"
    elif option_type == "P":
        option_label = "put"
    elif str(row["asset_class"]).lower() in {"option", "us_option"}:
        option_label = "unclassified"

    expiry = row["expiry"]
    if isinstance(expiry, date):
        expiry_value = expiry.isoformat()
    else:
        expiry_value = str(expiry or "")

    return {
        "trade_id": None,
        "ticker": row["underlying"],
        "option_type": option_label,
        "direction": "long" if int(row["qty"]) > 0 else "short",
        "strike": float(row["strike"]) if row["strike"] is not None else 0,
        "expiry": expiry_value,
        "entry_price": float(row["avg_entry_price"] or 0),
        "contracts": abs(int(row["qty"])),
        "entry_time": row["captured_at"],
        "source": "broker_position_snapshots",
    }


def _broker_snapshot_identity(row: Any) -> tuple:
    strike = None if row["strike"] is None else round(float(row["strike"]), 3)
    expiry = row["expiry"].isoformat() if row["expiry"] else None
    asset_class = (
        "option" if str(row["asset_class"]).lower() in {"option", "us_option"} else "us_equity"
    )
    return (
        asset_class,
        row["underlying"],
        expiry,
        strike,
        row["option_type"],
    )


def _resolved_row_from_broker(row: Any) -> dict[str, Any]:
    return {
        "trade_id": None,
        "ticker": row["underlying"],
        "asset_class": "option"
        if str(row["asset_class"]).lower() in {"option", "us_option"}
        else "us_equity",
        "option_type": broker_row_to_reporting_position(row)["option_type"],
        "strike": float(row["strike"]) if row["strike"] is not None else None,
        "expiry": row["expiry"].isoformat()
        if isinstance(row["expiry"], date)
        else str(row["expiry"] or ""),
        "entry_price": float(row["avg_entry_price"] or 0),
        "entry_time": row["captured_at"],
        "source": "broker_position_snapshots",
        "broker_snapshot_id": row.get("snapshot_id"),
        "broker_symbol": row["symbol"],
        "broker_qty": int(row["qty"]),
        "db_qty": None,
        "unrealized_pl": float(row["unrealized_pl"] or 0),
        "structure_family": None,
        "structure_template_id": None,
        "structure_execution_mode": None,
        "structure_live_behavior": None,
        "structure_execution_ready": False,
        "structure_legs": [],
        "exit_automation_status": "broker_only_unknown",
    }


def _resolved_row_from_db(row: Any, *, source: str, resolution_status: str) -> dict[str, Any]:
    option_type = (row["option_type"] or "").lower()
    if option_type in {"call", "c"}:
        option_label = "call"
    elif option_type in {"put", "p"}:
        option_label = "put"
    elif option_type == "stk":
        option_label = ""
    else:
        option_label = "unclassified" if row["expiry"] else ""

    return {
        "trade_id": int(row["trade_id"]),
        "ticker": row["ticker"],
        "asset_class": "option" if row["expiry"] else "us_equity",
        "option_type": option_label,
        "strike": float(row["strike"]) if row["strike"] is not None else None,
        "expiry": row["expiry"].isoformat()
        if isinstance(row["expiry"], date)
        else str(row["expiry"] or ""),
        "entry_price": float(row["entry_price"] or 0),
        "entry_time": row["entry_time"],
        "source": source,
        "broker_snapshot_id": None,
        "broker_symbol": None,
        "broker_qty": None,
        "db_qty": signed_db_quantity(row),
        "unrealized_pl": None,
        "structure_family": row.get("structure_family"),
        "structure_template_id": row.get("structure_template_id"),
        "structure_execution_mode": row.get("structure_execution_mode"),
        "structure_live_behavior": row.get("structure_live_behavior"),
        "structure_execution_ready": bool(row.get("structure_execution_ready", False)),
        "structure_legs": list(row.get("structure_legs") or []),
        "exit_automation_status": _exit_automation_status(row),
        "resolution_status": resolution_status,
        "quantity_trusted": False,
        "safe_for_automation": False,
    }


async def load_resolved_live_positions_view(service_name: str = "run_paper") -> dict[str, Any]:
    snapshot_view = await load_latest_broker_positions_view(service_name)
    db_open_trades = await db.fetch(_OPEN_TRADES_QUERY)
    trade_ids = [int(row["trade_id"]) for row in db_open_trades if int(row["trade_id"] or 0) > 0]
    try:
        structure_context = await _load_trade_structure_context_map(trade_ids)
    except Exception:
        structure_context = {}
    enriched_rows: list[Any] = []
    for row in db_open_trades:
        row_dict = dict(row)
        row_dict.update(structure_context.get(int(row_dict["trade_id"]), {}))
        enriched_rows.append(row_dict)
    return resolve_live_positions_view(snapshot_view, enriched_rows)
