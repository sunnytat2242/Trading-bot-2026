from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable

from execution.position_truth import BROKER_SNAPSHOT_FRESHNESS, resolve_live_positions_view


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
) -> dict[str, Any]:
    if not broker_positions:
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
        snapshot_view = build_dashboard_snapshot_view(broker_positions, now=now)

    db_open_trades = query_fn(OPEN_TRADES_SYNC_QUERY, None)
    return resolve_live_positions_view(snapshot_view, db_open_trades)
