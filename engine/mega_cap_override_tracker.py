from __future__ import annotations

import csv
import os
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from core.models import Bar
from engine.near_miss import compute_forward_returns_from_bars

MEGA_CAP_OVERRIDE_REPORT_PATH = (
    Path(__file__).resolve().parent.parent / "logs" / "mega_cap_same_bar_overrides.csv"
)


@dataclass(slots=True)
class MegaCapOverrideRecord:
    timestamp: str
    symbol: str
    side: str
    setup_type: str
    pass_stage: str
    adjusted_relative_volume: float | None
    adjusted_relative_volume_threshold: float | None
    break_distance_actual: float | None
    break_distance_threshold: float | None
    intraday_chg_actual: float | None
    bars_since_event: int | None
    spot_price_actual: float | None
    mega_cap_same_bar_override_used: bool = True


def _coerce_timestamp(timestamp: datetime | None) -> datetime:
    if timestamp is None:
        return datetime.now(UTC)
    if timestamp.tzinfo is None:
        return timestamp.replace(tzinfo=UTC)
    return timestamp


def _mean(values: list[float]) -> float | None:
    if not values:
        return None
    return sum(values) / len(values)


def _parse_float(value: Any) -> float | None:
    if value in {None, ""}:
        return None
    return float(value)


def build_mega_cap_override_record(
    *,
    timestamp: datetime | None,
    symbol: str,
    side: str,
    setup_type: str,
    pass_stage: str,
    adjusted_relative_volume: float | None,
    adjusted_relative_volume_threshold: float | None,
    break_distance_actual: float | None,
    break_distance_threshold: float | None,
    intraday_chg_actual: float | None,
    bars_since_event: int | None,
    spot_price_actual: float | None = None,
) -> MegaCapOverrideRecord:
    ts = _coerce_timestamp(timestamp)
    return MegaCapOverrideRecord(
        timestamp=ts.isoformat(),
        symbol=symbol,
        side=side,
        setup_type=setup_type,
        pass_stage=pass_stage,
        adjusted_relative_volume=adjusted_relative_volume,
        adjusted_relative_volume_threshold=adjusted_relative_volume_threshold,
        break_distance_actual=break_distance_actual,
        break_distance_threshold=break_distance_threshold,
        intraday_chg_actual=intraday_chg_actual,
        bars_since_event=bars_since_event,
        spot_price_actual=spot_price_actual,
        mega_cap_same_bar_override_used=True,
    )


def append_mega_cap_override_csv(
    record: MegaCapOverrideRecord,
    *,
    output_path: Path | None = None,
) -> None:
    path = output_path or MEGA_CAP_OVERRIDE_REPORT_PATH
    if output_path is None and os.getenv("PYTEST_CURRENT_TEST"):
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    row = asdict(record)
    with path.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(row.keys()))
        if handle.tell() == 0:
            writer.writeheader()
        writer.writerow(row)


def persist_mega_cap_same_bar_override_pass(
    *,
    timestamp: datetime | None,
    symbol: str,
    side: str,
    setup_type: str,
    pass_stage: str,
    adjusted_relative_volume: float | None,
    adjusted_relative_volume_threshold: float | None,
    break_distance_actual: float | None,
    break_distance_threshold: float | None,
    intraday_chg_actual: float | None,
    bars_since_event: int | None,
    spot_price_actual: float | None = None,
    output_path: Path | None = None,
) -> MegaCapOverrideRecord:
    record = build_mega_cap_override_record(
        timestamp=timestamp,
        symbol=symbol,
        side=side,
        setup_type=setup_type,
        pass_stage=pass_stage,
        adjusted_relative_volume=adjusted_relative_volume,
        adjusted_relative_volume_threshold=adjusted_relative_volume_threshold,
        break_distance_actual=break_distance_actual,
        break_distance_threshold=break_distance_threshold,
        intraday_chg_actual=intraday_chg_actual,
        bars_since_event=bars_since_event,
        spot_price_actual=spot_price_actual,
    )
    append_mega_cap_override_csv(record, output_path=output_path)
    return record


async def enrich_mega_cap_override_rows(
    rows: list[dict[str, str]],
    *,
    fetch_bars: Callable[[str, str, datetime, datetime], Awaitable[list[Bar | Any]]],
) -> list[dict[str, Any]]:
    enriched: list[dict[str, Any]] = []
    for row in rows:
        symbol = (row.get("symbol") or "").strip()
        raw_timestamp = row.get("timestamp") or ""
        base_price = _parse_float(row.get("spot_price_actual"))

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

        bars = await fetch_bars(
            symbol,
            "1Min",
            ts,
            ts + timedelta(minutes=45),
            limit=60,
        )
        forward = compute_forward_returns_from_bars(
            timestamp=ts,
            base_price=base_price,
            bars=bars,
        )
        enriched_row = dict(row)
        enriched_row.update(forward)
        enriched.append(enriched_row)
    return enriched


def summarize_enriched_mega_cap_override_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    def _returns(key: str, *, symbol: str | None = None) -> list[float]:
        values: list[float] = []
        for row in rows:
            if symbol is not None and row.get("symbol") != symbol:
                continue
            value = _parse_float(row.get(key))
            if value is not None:
                values.append(value)
        return values

    def _put_win_rate(key: str, *, symbol: str | None = None) -> float | None:
        values = _returns(key, symbol=symbol)
        if not values:
            return None
        wins = sum(1 for value in values if value < 0.0)
        return wins / len(values)

    symbols = sorted({(row.get("symbol") or "").strip() for row in rows if row.get("symbol")})
    per_symbol: dict[str, dict[str, Any]] = {}
    for symbol in symbols:
        per_symbol[symbol] = {
            "count": sum(1 for row in rows if row.get("symbol") == symbol),
            "avg_fwd_5m_return": _mean(_returns("fwd_5m_return", symbol=symbol)),
            "avg_fwd_15m_return": _mean(_returns("fwd_15m_return", symbol=symbol)),
            "avg_fwd_30m_return": _mean(_returns("fwd_30m_return", symbol=symbol)),
            "put_win_rate_15m": _put_win_rate("fwd_15m_return", symbol=symbol),
            "put_win_rate_30m": _put_win_rate("fwd_30m_return", symbol=symbol),
        }

    return {
        "total_cases": len(rows),
        "avg_fwd_5m_return": _mean(_returns("fwd_5m_return")),
        "avg_fwd_15m_return": _mean(_returns("fwd_15m_return")),
        "avg_fwd_30m_return": _mean(_returns("fwd_30m_return")),
        "put_win_rate_15m": _put_win_rate("fwd_15m_return"),
        "put_win_rate_30m": _put_win_rate("fwd_30m_return"),
        "per_symbol": per_symbol,
    }


def render_mega_cap_override_summary(summary: dict[str, Any]) -> str:
    def _fmt_pct(value: float | None) -> str:
        if value is None:
            return "n/a"
        return f"{value:.2%}"

    lines = [
        "Mega-Cap Same-Bar PUT Override Summary",
        f"Total cases: {summary['total_cases']}",
        f"Avg fwd_5m_return: {_fmt_pct(summary['avg_fwd_5m_return'])}",
        f"Avg fwd_15m_return: {_fmt_pct(summary['avg_fwd_15m_return'])}",
        f"Avg fwd_30m_return: {_fmt_pct(summary['avg_fwd_30m_return'])}",
        f"PUT win rate 15m: {_fmt_pct(summary['put_win_rate_15m'])}",
        f"PUT win rate 30m: {_fmt_pct(summary['put_win_rate_30m'])}",
    ]
    if summary["per_symbol"]:
        lines.append("Per symbol:")
        for symbol, stats in summary["per_symbol"].items():
            lines.append(
                "  "
                f"{symbol}: count={stats['count']}, "
                f"avg15m={_fmt_pct(stats['avg_fwd_15m_return'])}, "
                f"avg30m={_fmt_pct(stats['avg_fwd_30m_return'])}, "
                f"win15m={_fmt_pct(stats['put_win_rate_15m'])}, "
                f"win30m={_fmt_pct(stats['put_win_rate_30m'])}"
            )
    return "\n".join(lines)
