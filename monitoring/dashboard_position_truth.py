from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable

from execution.position_truth import (
    BROKER_SNAPSHOT_FRESHNESS,
    _normalize_reconciliation_metadata,
    filter_latest_snapshot_batch,
    resolve_live_positions_view,
)


LATEST_BROKER_POSITIONS_SYNC_QUERY = """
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
    WHERE service_name = %s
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

OPEN_TRADES_SYNC_QUERY = """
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
    t.entry_time
FROM trades t
JOIN instruments i ON t.instrument_id = i.instrument_id
WHERE t.status = 'open'
"""

LATEST_RECONCILIATION_SYNC_QUERY = """
SELECT
    started_at,
    broker_position_count,
    metadata
FROM position_reconciliations
WHERE service_name = %s
ORDER BY started_at DESC
LIMIT 1
"""


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def build_dashboard_snapshot_view(
    broker_positions: list[dict[str, Any]],
    *,
    now: datetime | None = None,
    latest_reconciliation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    broker_positions = list(broker_positions)
    latest_flat_book_at = None
    reconciliation_metadata = _normalize_reconciliation_metadata(
        latest_reconciliation.get("metadata") if latest_reconciliation else None
    )
    latest_snapshot_persisted = reconciliation_metadata.get("snapshot_persisted")
    latest_snapshot_captured_at = _as_utc(
        datetime.fromisoformat(reconciliation_metadata["snapshot_captured_at"])
    ) if reconciliation_metadata.get("snapshot_captured_at") else None
    if latest_reconciliation and int(latest_reconciliation.get("broker_position_count", 0) or 0) == 0:
        latest_flat_book_at = _as_utc(latest_reconciliation.get("started_at"))
    if latest_snapshot_captured_at is not None:
        broker_positions = [
            row for row in broker_positions
            if _as_utc(row["captured_at"]) == latest_snapshot_captured_at
        ]
    else:
        broker_positions = filter_latest_snapshot_batch(broker_positions)
    if not broker_positions:
        if latest_flat_book_at is not None:
            current_time = now or datetime.now(timezone.utc)
            current_time = _as_utc(current_time)
            assert current_time is not None
            fresh = latest_flat_book_at >= current_time - BROKER_SNAPSHOT_FRESHNESS
            return {
                "available": fresh,
                "fresh": fresh,
                "reason": None if fresh else "stale",
                "error": None,
                "positions": [],
                "captured_at": latest_flat_book_at,
            }
        if latest_snapshot_persisted is False:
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

    latest_captured_at = _as_utc(max(row["captured_at"] for row in broker_positions))
    assert latest_captured_at is not None
    if latest_flat_book_at is not None and latest_flat_book_at > latest_captured_at:
        current_time = now or datetime.now(timezone.utc)
        current_time = _as_utc(current_time)
        assert current_time is not None
        fresh = latest_flat_book_at >= current_time - BROKER_SNAPSHOT_FRESHNESS
        return {
            "available": fresh,
            "fresh": fresh,
            "reason": None if fresh else "stale",
            "error": None,
            "positions": [],
            "captured_at": latest_flat_book_at,
        }
    if latest_snapshot_persisted is False:
        return {
            "available": False,
            "fresh": False,
            "reason": "incomplete",
            "error": None,
            "positions": [],
            "captured_at": latest_captured_at,
        }
    current_time = now or datetime.now(timezone.utc)
    current_time = _as_utc(current_time)
    assert current_time is not None
    freshness_cutoff = current_time - BROKER_SNAPSHOT_FRESHNESS
    fresh = latest_captured_at >= freshness_cutoff
    return {
        "available": fresh,
        "fresh": fresh,
        "reason": None if fresh else "stale",
        "error": None,
        "positions": broker_positions,
        "captured_at": latest_captured_at,
    }


def load_dashboard_resolved_positions(
    query_fn: Callable[[str, tuple | None], list[dict[str, Any]]],
    *,
    service_name: str = "run_paper",
    now: datetime | None = None,
) -> dict[str, Any]:
    latest_reconciliation = None
    try:
        broker_positions = query_fn(LATEST_BROKER_POSITIONS_SYNC_QUERY, (service_name,))
    except Exception as exc:
        snapshot_view = {
            "available": False,
            "fresh": False,
            "reason": "query_error",
            "error": str(exc),
            "positions": [],
            "captured_at": None,
        }
    else:
        latest_reconciliation = query_fn(LATEST_RECONCILIATION_SYNC_QUERY, (service_name,))
        if latest_reconciliation:
            latest_reconciliation = latest_reconciliation[0]
        snapshot_view = build_dashboard_snapshot_view(
            broker_positions,
            now=now,
            latest_reconciliation=latest_reconciliation,
        )

    db_open_trades = query_fn(OPEN_TRADES_SYNC_QUERY, None)
    return resolve_live_positions_view(snapshot_view, db_open_trades)
