from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config.settings import settings
from services.unusual_whales_client import unusual_whales
from services.uw_alert_artifact import (
    build_index_flow_record,
    persist_index_flow_archive_records,
    persist_index_flow_records,
)


def _utc_start(day: date) -> datetime:
    return datetime.combine(day, time(0, 0), tzinfo=UTC)


def _utc_end(day: date) -> datetime:
    return datetime.combine(day + timedelta(days=1), time(0, 0), tzinfo=UTC)


async def _fetch_symbol_day(symbol: str, day: date, *, limit: int) -> list[dict[str, Any]]:
    rows = await unusual_whales.get_flow_alerts(
        ticker=symbol,
        limit=limit,
        newer_than=_utc_start(day).isoformat().replace("+00:00", "Z"),
        older_than=_utc_end(day).isoformat().replace("+00:00", "Z"),
    )
    return [build_index_flow_record(row) for row in rows if isinstance(row, dict)]


async def backfill_index_flow(
    *,
    symbols: list[str],
    start_date: date,
    end_date: date,
    limit: int,
) -> dict[str, Any]:
    if end_date < start_date:
        raise ValueError("end_date must be on or after start_date")

    all_records: list[dict[str, Any]] = []
    per_day: list[dict[str, Any]] = []
    current = start_date
    while current <= end_date:
        day_summary: dict[str, Any] = {"date": current.isoformat(), "symbols": {}}
        for symbol in symbols:
            rows = await _fetch_symbol_day(symbol, current, limit=limit)
            day_summary["symbols"][symbol] = {
                "rows_fetched": len(rows),
                "sample_ids": [str(row.get("id") or "") for row in rows[:3]],
            }
            all_records.extend(rows)
        per_day.append(day_summary)
        current += timedelta(days=1)

    persisted = persist_index_flow_records(all_records, config=settings.index_reaction)
    archived = persist_index_flow_archive_records(all_records, config=settings.index_reaction)
    usage = unusual_whales.get_usage_snapshot()
    await unusual_whales.close()

    return {
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "symbols": symbols,
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "raw_rows_fetched": len(all_records),
        "rows_persisted": persisted,
        "rows_archived": archived,
        "per_day": per_day,
        "uw_usage": usage,
        "artifact_path": str(
            Path(settings.index_reaction.snapshot_directory) / "uw_index_trade_alerts.json"
        ),
        "archive_path": str(
            Path(settings.index_reaction.snapshot_directory) / "uw_index_trade_alerts_archive.json"
        ),
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Backfill richer historical index flow rows from the Unusual Whales API."
    )
    parser.add_argument("--symbols", nargs="+", default=["SPY", "QQQ", "SPX", "SPXW"])
    parser.add_argument("--start-date", required=True, help="YYYY-MM-DD")
    parser.add_argument("--end-date", required=True, help="YYYY-MM-DD")
    parser.add_argument("--limit", type=int, default=200, help="Per-symbol per-day limit")
    args = parser.parse_args()

    payload = asyncio.run(
        backfill_index_flow(
            symbols=[symbol.upper() for symbol in args.symbols],
            start_date=date.fromisoformat(args.start_date),
            end_date=date.fromisoformat(args.end_date),
            limit=max(1, min(args.limit, 200)),
        )
    )
    print(json.dumps(payload, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
