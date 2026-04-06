from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import defaultdict
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config.settings import settings
from engines.index_reaction.gamma_regime import _gamma_total_from_row
from services.unusual_whales_client import UnusualWhalesClient

ET = ZoneInfo("America/New_York")


def _snapshot_path(trading_day: date) -> Path:
    base = Path(settings.index_reaction.snapshot_directory)
    return base / f"gamma_snapshot_{trading_day.strftime('%Y%m%d')}.json"


def _parse_day(value: Any) -> date | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _row_price(row: dict[str, Any]) -> float | None:
    value = row.get("price")
    if value in {None, ""}:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _build_daily_snapshot(symbol: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    ordered = [row for row in rows if isinstance(row, dict)]
    if not ordered:
        raise ValueError(f"no rows for {symbol}")
    last = ordered[-1]
    latest_total = _gamma_total_from_row(last)
    gex_sign = "unknown"
    if abs(latest_total) > 1e-9:
        gex_sign = "positive" if latest_total > 0 else "negative"
    history = [
        abs(_gamma_total_from_row(row)) for row in ordered if abs(_gamma_total_from_row(row)) > 1e-9
    ]
    latest_abs = abs(latest_total)
    if history:
        baseline = sorted(history)[len(history) // 2]
        gex_magnitude = (
            round(min(max(latest_abs / baseline, 0.0), 10.0), 4) if baseline > 0 else 0.0
        )
    else:
        gex_magnitude = 0.0
    price = _row_price(last) or 0.0
    trade_day = _parse_day(last.get("date"))
    as_of = datetime.combine(
        trade_day or datetime.now(ET).date(), time(16, 0), tzinfo=ET
    ).astimezone(UTC)
    # Historical API currently gives us dated greek-exposure rows but not historical strike surfaces.
    # For research we preserve a low-confidence trend/non-trend proxy:
    # negative gamma -> trend, positive gamma -> range, unknown -> unavailable.
    regime = "unavailable"
    if gex_sign == "negative":
        regime = "trend"
    elif gex_sign == "positive":
        regime = "range"
    return {
        "symbol": symbol.upper(),
        "as_of": as_of.isoformat(),
        "price": round(price, 4),
        "flip_level": round(price, 4) if price > 0 else 0.0,
        "gex_sign": gex_sign,
        "gex_magnitude": gex_magnitude,
        "nearest_wall": None,
        "nearest_wall_distance_pct": None,
        "distance_from_flip_pct": 0.0 if price > 0 else None,
        "regime": regime,
        "confidence": 0.35 if regime != "unavailable" else 0.0,
        "provider": "uw_historical_greek_exposure_daily",
        "method_note": "historical_daily_proxy_sign_magnitude_only",
        "historical_fields_available": ["gex_sign", "gex_magnitude", "price", "date"],
        "historical_fields_missing": ["historical_flip_level", "historical_nearest_wall"],
        "row_count": len(ordered),
    }


async def backfill_gamma(
    *,
    symbols: tuple[str, ...],
    start_date: date | None,
    end_date: date | None,
    overwrite: bool,
) -> dict[str, Any]:
    client = UnusualWhalesClient()
    try:
        payloads: dict[str, list[dict[str, Any]]] = {}
        for symbol in symbols:
            rows = await client.get_greek_exposure(symbol, timeframe="5m")
            payloads[symbol] = rows if isinstance(rows, list) else []
    finally:
        close = getattr(client, "close", None)
        if close:
            await close()

    grouped: dict[date, dict[str, list[dict[str, Any]]]] = defaultdict(dict)
    for symbol, rows in payloads.items():
        by_day: dict[date, list[dict[str, Any]]] = defaultdict(list)
        for row in rows:
            day = _parse_day(row.get("date"))
            if day is None:
                continue
            if start_date is not None and day < start_date:
                continue
            if end_date is not None and day > end_date:
                continue
            by_day[day].append(row)
        for day, day_rows in by_day.items():
            grouped[day][symbol] = sorted(day_rows, key=lambda item: str(item.get("date") or ""))

    results: list[dict[str, Any]] = []
    for trading_day in sorted(grouped):
        path = _snapshot_path(trading_day)
        should_write = overwrite or not path.exists()
        snapshots: dict[str, Any] = {}
        for symbol, rows in grouped[trading_day].items():
            snapshots[symbol] = _build_daily_snapshot(symbol, rows)
        if should_write and snapshots:
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "generated_at": datetime.combine(trading_day, time(16, 0), tzinfo=ET)
                .astimezone(UTC)
                .isoformat(),
                "provider": "uw_historical_greek_exposure_daily",
                "historical_proxy": True,
                "snapshots": snapshots,
            }
            path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        results.append(
            {
                "trading_day": trading_day.isoformat(),
                "snapshot_path": str(path),
                "written": should_write and bool(snapshots),
                "symbols": sorted(snapshots),
            }
        )
    return {
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "provider": "uw_historical_greek_exposure_daily",
        "results": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Backfill dated research gamma snapshots from UW historical greek exposure."
    )
    parser.add_argument("--symbols", nargs="+", default=["SPY", "QQQ"])
    parser.add_argument("--start-date", default=None)
    parser.add_argument("--end-date", default=None)
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args()

    start_date = date.fromisoformat(args.start_date) if args.start_date else None
    end_date = date.fromisoformat(args.end_date) if args.end_date else None
    payload = asyncio.run(
        backfill_gamma(
            symbols=tuple(symbol.upper() for symbol in args.symbols),
            start_date=start_date,
            end_date=end_date,
            overwrite=args.overwrite,
        )
    )
    print(json.dumps(payload, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
