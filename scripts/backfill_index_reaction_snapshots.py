from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config.settings import IndexReactionConfig, settings
from engines.index_reaction.runtime import _filter_snapshot_source_rows, _serialize_snapshot
from engines.index_reaction.snapshot_builder import build_session_positioning_snapshot
from services.uw_parsers import row_timestamp

ET = ZoneInfo("America/New_York")


def _snapshot_path(config: IndexReactionConfig, trading_day: date) -> Path:
    return (
        Path(config.snapshot_directory) / f"session_snapshot_{trading_day.strftime('%Y%m%d')}.json"
    )


def _load_artifact_records(config: IndexReactionConfig) -> list[dict[str, Any]]:
    archive_path = Path(config.snapshot_directory) / "uw_index_trade_alerts_archive.json"
    primary_path = (
        archive_path
        if archive_path.exists()
        else Path(config.snapshot_directory) / "uw_index_trade_alerts.json"
    )
    if not primary_path.exists():
        return []
    try:
        payload = json.loads(primary_path.read_text(encoding="utf-8"))
    except Exception:
        return []
    records = payload.get("records")
    return records if isinstance(records, list) else []


def _load_underlying_frames(symbols: tuple[str, ...]) -> dict[str, pd.DataFrame]:
    frames: dict[str, pd.DataFrame] = {}
    for symbol in symbols:
        path = ROOT / "data" / symbol.lower() / "underlying.parquet"
        if not path.exists():
            continue
        frame = pd.read_parquet(path, columns=["date", "close"])
        frame["date"] = pd.to_datetime(frame["date"]).dt.date
        frames[symbol.upper()] = frame.sort_values("date").reset_index(drop=True)
    return frames


def _lookup_close(frame: pd.DataFrame | None, trading_day: date) -> float | None:
    if frame is None:
        return None
    row = frame[frame["date"] == trading_day].tail(1)
    if row.empty:
        return None
    return float(row.iloc[-1]["close"])


def _flow_source_symbols(config: IndexReactionConfig, symbol: str) -> tuple[str, ...]:
    normalized = symbol.upper()
    ordered = [normalized]
    if normalized == "SPY":
        for context_symbol in config.spy_context_symbols:
            candidate = str(context_symbol or "").strip().upper()
            if candidate and candidate not in ordered:
                ordered.append(candidate)
    return tuple(ordered)


def _group_rows_by_day(records: list[dict[str, Any]]) -> dict[date, list[dict[str, Any]]]:
    grouped: dict[date, list[dict[str, Any]]] = defaultdict(list)
    for record in records:
        if not isinstance(record, dict):
            continue
        ts = row_timestamp(record)
        if ts is None:
            continue
        grouped[ts.astimezone(ET).date()].append(record)
    return grouped


def backfill_snapshots(
    *,
    config: IndexReactionConfig,
    symbols: tuple[str, ...],
    overwrite: bool,
) -> dict[str, Any]:
    records = _load_artifact_records(config)
    grouped_by_day = _group_rows_by_day(records)
    underlying_frames = _load_underlying_frames(tuple(sorted(set(symbols))))
    results: list[dict[str, Any]] = []

    for trading_day in sorted(grouped_by_day):
        snapshot_time = datetime.combine(trading_day, time(15, 55), tzinfo=ET).astimezone(UTC)
        day_rows = grouped_by_day[trading_day]
        payload_snapshots: dict[str, Any] = {}
        per_symbol_summary: dict[str, Any] = {}
        built_any = False

        for symbol in symbols:
            price = _lookup_close(underlying_frames.get(symbol.upper()), trading_day)
            if price is None or price <= 0:
                per_symbol_summary[symbol] = {"status": "missing_underlying_close"}
                continue

            source_symbols = set(_flow_source_symbols(config, symbol))
            symbol_rows = [
                row
                for row in day_rows
                if str(row.get("ticker") or row.get("ticker_symbol") or "").upper()
                in source_symbols
            ]
            if not symbol_rows:
                per_symbol_summary[symbol] = {"status": "no_flow_rows"}
                continue
            filtered_rows, session_counts, dropped_counts = _filter_snapshot_source_rows(
                symbol_rows,
                allowed_sessions=config.snapshot_actionable_sessions,
            )

            snapshot = build_session_positioning_snapshot(
                symbol=symbol,
                flow_rows=filtered_rows,
                source_symbols=tuple(source_symbols),
                underlying_price=price,
                market_tide_rows=None,
                as_of=snapshot_time,
                config=config,
            )
            payload_snapshots[symbol] = _serialize_snapshot(snapshot)
            per_symbol_summary[symbol] = {
                "status": "built",
                "source_rows": len(symbol_rows),
                "filtered_rows": len(filtered_rows),
                "session_counts": dict(session_counts),
                "dropped_counts": dict(dropped_counts),
                "state": snapshot.state,
                "support_zones": len(snapshot.support_zones),
                "resistance_zones": len(snapshot.resistance_zones),
            }
            built_any = True

        path = _snapshot_path(config, trading_day)
        should_write = built_any and (overwrite or not path.exists())
        if should_write:
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "generated_at": snapshot_time.isoformat(),
                "snapshots": payload_snapshots,
            }
            path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")

        results.append(
            {
                "trading_day": trading_day.isoformat(),
                "snapshot_path": str(path),
                "written": should_write,
                "symbols": per_symbol_summary,
            }
        )

    return {
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "artifact_record_count": len(records),
        "days_seen": len(grouped_by_day),
        "results": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Backfill dated index-reaction session snapshots from stored UW flow artifact."
    )
    parser.add_argument("--symbols", nargs="+", default=["SPY", "QQQ"])
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args()

    payload = backfill_snapshots(
        config=settings.index_reaction,
        symbols=tuple(symbol.upper() for symbol in args.symbols),
        overwrite=args.overwrite,
    )
    print(json.dumps(payload, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
