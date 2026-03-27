from __future__ import annotations

import csv
import os
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from core.models import Bar

NEAR_MISS_REPORT_PATH = Path(__file__).resolve().parent.parent / "logs" / "near_miss_rejections.csv"


@dataclass(slots=True)
class NearMissRecord:
    timestamp: str
    symbol: str
    side: str
    reject_stage: str
    reject_reason: str
    rv_actual: float | None
    rv_threshold: float | None
    rv_gap: float | None
    intraday_chg_actual: float | None
    intraday_chg_threshold: float | None
    intraday_gap: float | None
    break_distance_actual: float | None
    break_distance_threshold: float | None
    break_gap: float | None
    near_miss_score: float
    spot_price_actual: float | None = None


def _coerce_timestamp(timestamp: datetime | None) -> datetime:
    if timestamp is None:
        return datetime.now(UTC)
    if timestamp.tzinfo is None:
        return timestamp.replace(tzinfo=UTC)
    return timestamp


def _positive_gap(actual: float | None, threshold: float | None) -> float | None:
    if actual is None or threshold is None:
        return None
    return max(threshold - actual, 0.0)


def _negative_gap(actual: float | None, threshold: float | None) -> float | None:
    if actual is None or threshold is None:
        return None
    return max(actual - threshold, 0.0)


def _positive_closeness(actual: float | None, threshold: float | None) -> float | None:
    if actual is None or threshold is None or threshold <= 0:
        return None
    return max(0.0, min(actual / threshold, 1.0))


def _negative_closeness(actual: float | None, threshold: float | None) -> float | None:
    if actual is None or threshold is None or threshold >= 0:
        return None
    downside_progress = max(-actual, 0.0)
    return max(0.0, min(downside_progress / abs(threshold), 1.0))


def _mean(values: list[float | None]) -> float:
    clean = [v for v in values if v is not None]
    if not clean:
        return 0.0
    return sum(clean) / len(clean)


def build_near_miss_record(
    *,
    timestamp: datetime | None,
    symbol: str,
    side: str,
    reject_stage: str,
    reject_reason: str,
    rv_actual: float | None,
    rv_threshold: float | None,
    intraday_chg_actual: float | None,
    intraday_chg_threshold: float | None,
    break_distance_actual: float | None,
    break_distance_threshold: float | None,
    spot_price_actual: float | None = None,
) -> NearMissRecord:
    ts = _coerce_timestamp(timestamp)
    rv_gap = _positive_gap(rv_actual, rv_threshold)
    intraday_gap = _negative_gap(intraday_chg_actual, intraday_chg_threshold)
    break_gap = _positive_gap(break_distance_actual, break_distance_threshold)
    near_miss_score = _mean(
        [
            _positive_closeness(rv_actual, rv_threshold),
            _negative_closeness(intraday_chg_actual, intraday_chg_threshold),
            _positive_closeness(break_distance_actual, break_distance_threshold),
        ]
    )
    return NearMissRecord(
        timestamp=ts.isoformat(),
        symbol=symbol,
        side=side,
        reject_stage=reject_stage,
        reject_reason=reject_reason,
        rv_actual=rv_actual,
        rv_threshold=rv_threshold,
        rv_gap=rv_gap,
        intraday_chg_actual=intraday_chg_actual,
        intraday_chg_threshold=intraday_chg_threshold,
        intraday_gap=intraday_gap,
        break_distance_actual=break_distance_actual,
        break_distance_threshold=break_distance_threshold,
        break_gap=break_gap,
        near_miss_score=near_miss_score,
        spot_price_actual=spot_price_actual,
    )


def append_near_miss_csv(
    record: NearMissRecord,
    *,
    output_path: Path | None = None,
) -> None:
    path = output_path or NEAR_MISS_REPORT_PATH
    if output_path is None and os.getenv("PYTEST_CURRENT_TEST"):
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    row = asdict(record)
    with path.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(row.keys()))
        if handle.tell() == 0:
            writer.writeheader()
        writer.writerow(row)


def persist_same_bar_bearish_near_miss(
    *,
    timestamp: datetime | None,
    symbol: str,
    reject_stage: str,
    reject_reason: str,
    rv_actual: float | None,
    rv_threshold: float | None,
    intraday_chg_actual: float | None,
    intraday_chg_threshold: float | None,
    break_distance_actual: float | None,
    break_distance_threshold: float | None,
    spot_price_actual: float | None = None,
    output_path: Path | None = None,
) -> NearMissRecord:
    record = build_near_miss_record(
        timestamp=timestamp,
        symbol=symbol,
        side="PUT",
        reject_stage=reject_stage,
        reject_reason=reject_reason,
        rv_actual=rv_actual,
        rv_threshold=rv_threshold,
        intraday_chg_actual=intraday_chg_actual,
        intraday_chg_threshold=intraday_chg_threshold,
        break_distance_actual=break_distance_actual,
        break_distance_threshold=break_distance_threshold,
        spot_price_actual=spot_price_actual,
    )
    append_near_miss_csv(record, output_path=output_path)
    return record


def _bar_timestamp(bar: Bar | Any) -> datetime | None:
    ts = getattr(bar, "bar_time", None)
    if ts is None:
        ts = getattr(bar, "timestamp", None)
    if ts is None:
        return None
    if ts.tzinfo is None:
        return ts.replace(tzinfo=UTC)
    return ts


def _target_close(
    bars: list[Bar | Any],
    *,
    target_time: datetime,
    bar_minutes: int,
) -> float | None:
    for bar in sorted(bars, key=lambda b: _bar_timestamp(b) or datetime.max.replace(tzinfo=UTC)):
        ts = _bar_timestamp(bar)
        if ts is None:
            continue
        if ts + timedelta(minutes=bar_minutes) >= target_time:
            return float(bar.close)
    return None


def compute_forward_returns_from_bars(
    *,
    timestamp: datetime | str,
    base_price: float | None,
    bars: list[Bar | Any],
    bar_minutes: int = 1,
) -> dict[str, float | None]:
    if isinstance(timestamp, str):
        ts = datetime.fromisoformat(timestamp)
    else:
        ts = timestamp
    ts = _coerce_timestamp(ts)
    if base_price is None or base_price <= 0:
        return {
            "fwd_5m_return": None,
            "fwd_15m_return": None,
            "fwd_30m_return": None,
        }

    def _ret(minutes: int) -> float | None:
        target_price = _target_close(
            bars,
            target_time=ts + timedelta(minutes=minutes),
            bar_minutes=bar_minutes,
        )
        if target_price is None or base_price <= 0:
            return None
        return (target_price / base_price) - 1.0

    return {
        "fwd_5m_return": _ret(5),
        "fwd_15m_return": _ret(15),
        "fwd_30m_return": _ret(30),
    }


async def enrich_near_miss_rows(
    rows: list[dict[str, str]],
    *,
    fetch_bars: Callable[[str, str, datetime, datetime], Awaitable[list[Bar | Any]]],
) -> list[dict[str, Any]]:
    enriched: list[dict[str, Any]] = []
    for row in rows:
        symbol = (row.get("symbol") or "").strip()
        raw_timestamp = row.get("timestamp") or ""
        base_price = None
        if row.get("spot_price_actual") not in {None, ""}:
            base_price = float(row["spot_price_actual"])

        try:
            ts = datetime.fromisoformat(raw_timestamp)
        except ValueError:
            enriched_row = dict(row)
            enriched_row.update(
                {
                    "fwd_5m_return": None,
                    "fwd_15m_return": None,
                    "fwd_30m_return": None,
                }
            )
            enriched.append(enriched_row)
            continue

        start = _coerce_timestamp(ts).astimezone(UTC)
        end = start + timedelta(minutes=35)
        bars = await fetch_bars(symbol, "1Min", start, end, limit=80)
        enriched_row = dict(row)
        enriched_row.update(
            compute_forward_returns_from_bars(
                timestamp=ts,
                base_price=base_price,
                bars=bars,
                bar_minutes=1,
            )
        )
        enriched.append(enriched_row)
    return enriched
