from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config.settings import settings
from engines.index_reaction.snapshot_builder import build_interest_levels
from services.uw_parsers import row_timestamp

ET = ZoneInfo("America/New_York")


def _load_artifact_records(snapshot_directory: str) -> list[dict[str, Any]]:
    base = Path(snapshot_directory)
    archive_path = base / "uw_index_trade_alerts_archive.json"
    live_path = base / "uw_index_trade_alerts.json"
    primary = archive_path if archive_path.exists() else live_path
    if not primary.exists():
        return []
    payload = json.loads(primary.read_text(encoding="utf-8"))
    records = payload.get("records")
    return records if isinstance(records, list) else []


def _group_rows_by_day(records: list[dict[str, Any]]) -> dict[date, list[dict[str, Any]]]:
    grouped: dict[date, list[dict[str, Any]]] = defaultdict(list)
    for row in records:
        if not isinstance(row, dict):
            continue
        ts = row_timestamp(row)
        if ts is None:
            continue
        grouped[ts.astimezone(ET).date()].append(row)
    return grouped


def _load_underlying_frame(symbol: str) -> pd.DataFrame | None:
    path = ROOT / "data" / symbol.lower() / "underlying.parquet"
    if not path.exists():
        return None
    frame = pd.read_parquet(path, columns=["date", "close"])
    frame["date"] = pd.to_datetime(frame["date"]).dt.date
    return frame.sort_values("date").reset_index(drop=True)


def _lookup_close(frame: pd.DataFrame | None, trading_day: date) -> float | None:
    if frame is None:
        return None
    row = frame[frame["date"] == trading_day].tail(1)
    if row.empty:
        return None
    return float(row.iloc[-1]["close"])


def _source_symbols(symbol: str) -> tuple[str, ...]:
    values = [symbol.upper()]
    if symbol.upper() == "SPY":
        for extra in settings.index_reaction.spy_context_symbols:
            candidate = str(extra or "").strip().upper()
            if candidate and candidate not in values:
                values.append(candidate)
    return tuple(values)


def export_interest_levels(
    *,
    symbols: tuple[str, ...],
    lookback_days: int,
    top_n: int,
) -> dict[str, Any]:
    records = _load_artifact_records(settings.index_reaction.snapshot_directory)
    grouped_by_day = _group_rows_by_day(records)
    if not grouped_by_day:
        return {
            "generated_at_utc": datetime.now(UTC).isoformat(),
            "record_count": 0,
            "days": [],
            "rows": [],
            "summary": {},
        }

    available_days = sorted(grouped_by_day)
    selected_days = available_days[-lookback_days:] if lookback_days > 0 else available_days
    underlying_frames = {symbol: _load_underlying_frame(symbol) for symbol in symbols}
    rows: list[dict[str, Any]] = []
    by_symbol: dict[str, Counter[str]] = defaultdict(Counter)
    by_day: dict[str, Counter[str]] = defaultdict(Counter)

    for trading_day in selected_days:
        snapshot_time = datetime.combine(trading_day, time(15, 55), tzinfo=ET).astimezone(UTC)
        day_rows = grouped_by_day.get(trading_day, [])
        for symbol in symbols:
            close_price = _lookup_close(underlying_frames.get(symbol), trading_day)
            if close_price is None or close_price <= 0:
                continue
            levels = build_interest_levels(
                symbol=symbol,
                flow_rows=day_rows,
                underlying_price=close_price,
                as_of=snapshot_time,
                config=settings.index_reaction,
                source_symbols=_source_symbols(symbol),
                top_n=top_n,
            )
            for rank, level in enumerate(levels, start=1):
                record = asdict(level)
                record["trade_day"] = trading_day.isoformat()
                record["rank"] = rank
                record["spot_close"] = round(close_price, 4)
                rows.append(record)
                by_symbol[symbol]["levels"] += 1
                by_symbol[symbol][level.expiry_bucket] += 1
                if level.off_hours_contribution > 0:
                    by_symbol[symbol]["off_hours_levels"] += 1
                if level.spx_context_reinforcement > 0:
                    by_symbol[symbol]["spx_reinforced_levels"] += 1
                day_key = trading_day.isoformat()
                by_day[day_key]["levels"] += 1
                by_day[day_key][symbol] += 1

    return {
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "record_count": len(records),
        "days": [value.isoformat() for value in selected_days],
        "rows": rows,
        "summary": {
            "by_symbol": {symbol: dict(counter) for symbol, counter in sorted(by_symbol.items())},
            "by_day": {day: dict(counter) for day, counter in sorted(by_day.items())},
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Export research interest levels for SPY/QQQ from archived index flow."
    )
    parser.add_argument("--symbols", nargs="+", default=["SPY", "QQQ"])
    parser.add_argument("--lookback-days", type=int, default=5)
    parser.add_argument("--top-n", type=int, default=15)
    args = parser.parse_args()

    payload = export_interest_levels(
        symbols=tuple(symbol.upper() for symbol in args.symbols),
        lookback_days=max(args.lookback_days, 1),
        top_n=max(args.top_n, 1),
    )
    print(json.dumps(payload, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
