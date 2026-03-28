from __future__ import annotations

import csv
import json
import os
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from core.clock import market_clock
from core.models import Bar
from engine.near_miss import compute_forward_returns_from_bars

MEGA_CAP_OVERRIDE_REPORT_PATH = (
    Path(__file__).resolve().parent.parent / "logs" / "mega_cap_same_bar_overrides.csv"
)
MEGA_CAP_OVERRIDE_REVIEW_DIR = Path(__file__).resolve().parent.parent / "data" / "learning_reviews"
MEGA_CAP_OVERRIDE_LEARNING_JSON_PATH = (
    MEGA_CAP_OVERRIDE_REVIEW_DIR / "mega_cap_override_latest.json"
)
MEGA_CAP_OVERRIDE_LEARNING_CSV_PATH = MEGA_CAP_OVERRIDE_REVIEW_DIR / "mega_cap_override_latest.csv"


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


def _confidence_level(sample_size: int) -> str:
    if sample_size >= 15:
        return "high"
    if sample_size >= 5:
        return "medium"
    return "low"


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
    benchmark_symbol: str = "SPY",
) -> list[dict[str, Any]]:
    enriched: list[dict[str, Any]] = []
    cache: dict[tuple[str, str, str], list[Bar | Any]] = {}

    async def _fetch_cached(
        symbol: str,
        start: datetime,
        end: datetime,
    ) -> list[Bar | Any]:
        key = (symbol, start.isoformat(), end.isoformat())
        if key not in cache:
            cache[key] = await fetch_bars(symbol, "1Min", start, end, limit=60)
        return cache[key]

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
                    "benchmark_symbol": benchmark_symbol,
                    "fwd_5m_return": None,
                    "fwd_15m_return": None,
                    "fwd_30m_return": None,
                    "benchmark_fwd_5m_return": None,
                    "benchmark_fwd_15m_return": None,
                    "benchmark_fwd_30m_return": None,
                    "excess_vs_benchmark_5m_return": None,
                    "excess_vs_benchmark_15m_return": None,
                    "excess_vs_benchmark_30m_return": None,
                }
            )
            enriched.append(enriched_row)
            continue

        end_ts = ts + timedelta(minutes=45)
        bars = await _fetch_cached(symbol, ts, end_ts)
        forward = compute_forward_returns_from_bars(
            timestamp=ts,
            base_price=base_price,
            bars=bars,
        )

        benchmark_forward = {
            "fwd_5m_return": None,
            "fwd_15m_return": None,
            "fwd_30m_return": None,
        }
        if benchmark_symbol:
            benchmark_bars = await _fetch_cached(benchmark_symbol, ts, end_ts)
            benchmark_base_price = None
            if benchmark_bars:
                first_bar = benchmark_bars[0]
                benchmark_base_price = float(getattr(first_bar, "close", 0) or 0)
            benchmark_forward = compute_forward_returns_from_bars(
                timestamp=ts,
                base_price=benchmark_base_price,
                bars=benchmark_bars,
            )

        enriched_row = dict(row)
        enriched_row.update(forward)
        enriched_row["benchmark_symbol"] = benchmark_symbol
        enriched_row["benchmark_fwd_5m_return"] = benchmark_forward["fwd_5m_return"]
        enriched_row["benchmark_fwd_15m_return"] = benchmark_forward["fwd_15m_return"]
        enriched_row["benchmark_fwd_30m_return"] = benchmark_forward["fwd_30m_return"]
        for minutes in (5, 15, 30):
            own_key = f"fwd_{minutes}m_return"
            benchmark_key = f"benchmark_fwd_{minutes}m_return"
            own_ret = _parse_float(enriched_row.get(own_key))
            benchmark_ret = _parse_float(enriched_row.get(benchmark_key))
            enriched_row[f"excess_vs_benchmark_{minutes}m_return"] = (
                None if own_ret is None or benchmark_ret is None else own_ret - benchmark_ret
            )
        enriched.append(enriched_row)
    return enriched


def summarize_enriched_mega_cap_override_rows(
    rows: list[dict[str, Any]],
    *,
    benchmark_symbol: str = "SPY",
) -> dict[str, Any]:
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
            "avg_excess_vs_benchmark_15m_return": _mean(
                _returns("excess_vs_benchmark_15m_return", symbol=symbol)
            ),
            "avg_excess_vs_benchmark_30m_return": _mean(
                _returns("excess_vs_benchmark_30m_return", symbol=symbol)
            ),
            "put_win_rate_15m": _put_win_rate("fwd_15m_return", symbol=symbol),
            "put_win_rate_30m": _put_win_rate("fwd_30m_return", symbol=symbol),
            "put_outperformance_rate_15m": _put_win_rate(
                "excess_vs_benchmark_15m_return", symbol=symbol
            ),
            "put_outperformance_rate_30m": _put_win_rate(
                "excess_vs_benchmark_30m_return", symbol=symbol
            ),
        }

    return {
        "benchmark_symbol": benchmark_symbol,
        "total_cases": len(rows),
        "avg_fwd_5m_return": _mean(_returns("fwd_5m_return")),
        "avg_fwd_15m_return": _mean(_returns("fwd_15m_return")),
        "avg_fwd_30m_return": _mean(_returns("fwd_30m_return")),
        "avg_excess_vs_benchmark_15m_return": _mean(_returns("excess_vs_benchmark_15m_return")),
        "avg_excess_vs_benchmark_30m_return": _mean(_returns("excess_vs_benchmark_30m_return")),
        "put_win_rate_15m": _put_win_rate("fwd_15m_return"),
        "put_win_rate_30m": _put_win_rate("fwd_30m_return"),
        "put_outperformance_rate_15m": _put_win_rate("excess_vs_benchmark_15m_return"),
        "put_outperformance_rate_30m": _put_win_rate("excess_vs_benchmark_30m_return"),
        "per_symbol": per_symbol,
    }


def build_mega_cap_override_learning_recommendations(
    rows: list[dict[str, Any]],
    *,
    benchmark_symbol: str = "SPY",
    limit: int = 3,
) -> list[dict[str, Any]]:
    summary = summarize_enriched_mega_cap_override_rows(rows, benchmark_symbol=benchmark_symbol)
    recommendations: list[dict[str, Any]] = []

    for symbol, stats in summary.get("per_symbol", {}).items():
        count = int(stats.get("count") or 0)
        avg_15m = _parse_float(stats.get("avg_fwd_15m_return"))
        avg_30m = _parse_float(stats.get("avg_fwd_30m_return"))
        excess_15m = _parse_float(stats.get("avg_excess_vs_benchmark_15m_return"))
        excess_30m = _parse_float(stats.get("avg_excess_vs_benchmark_30m_return"))

        if (
            count >= 5
            and avg_15m is not None
            and avg_30m is not None
            and excess_15m is not None
            and excess_30m is not None
            and avg_15m < 0.0
            and avg_30m < 0.0
            and excess_15m < 0.0
            and excess_30m < 0.0
        ):
            action_type = "KEEP"
            exact_condition = (
                "Keep the current live mega-cap same-bar PUT override unchanged for "
                f"{symbol} while collecting more override-triggered cases."
            )
        else:
            action_type = "INVESTIGATE"
            exact_condition = (
                "Do not change live override behavior. Review additional override-triggered "
                f"{symbol} cases before tightening or expanding the current override."
            )

        why = (
            f"Observed override sample {count}; avg forward return "
            f"{'n/a' if avg_15m is None else f'{avg_15m:.2%}'} at 15m and "
            f"{'n/a' if avg_30m is None else f'{avg_30m:.2%}'} at 30m; "
            f"excess vs {benchmark_symbol} "
            f"{'n/a' if excess_15m is None else f'{excess_15m:.2%}'} at 15m and "
            f"{'n/a' if excess_30m is None else f'{excess_30m:.2%}'} at 30m."
        )
        recommendations.append(
            {
                "rule_being_tested": (f"current live mega-cap same-bar PUT override for {symbol}"),
                "exact_condition": exact_condition,
                "why": why,
                "sample_size": count,
                "confidence_level": _confidence_level(count),
                "action_type": action_type,
            }
        )

    recommendations.sort(
        key=lambda item: (
            {"INVESTIGATE": 0, "KEEP": 1, "TEST": 2}.get(str(item.get("action_type") or ""), 3),
            -int(item.get("sample_size") or 0),
            str(item.get("rule_being_tested") or ""),
        )
    )
    return recommendations[:limit]


def render_mega_cap_override_summary(summary: dict[str, Any]) -> str:
    def _fmt_pct(value: float | None) -> str:
        if value is None:
            return "n/a"
        return f"{value:.2%}"

    benchmark_symbol = summary.get("benchmark_symbol", "SPY")
    lines = [
        "Mega-Cap Same-Bar PUT Override Summary",
        f"Total cases: {summary['total_cases']}",
        f"Avg fwd_5m_return: {_fmt_pct(summary['avg_fwd_5m_return'])}",
        f"Avg fwd_15m_return: {_fmt_pct(summary['avg_fwd_15m_return'])}",
        f"Avg fwd_30m_return: {_fmt_pct(summary['avg_fwd_30m_return'])}",
        f"Avg excess vs {benchmark_symbol} 15m: {_fmt_pct(summary['avg_excess_vs_benchmark_15m_return'])}",
        f"Avg excess vs {benchmark_symbol} 30m: {_fmt_pct(summary['avg_excess_vs_benchmark_30m_return'])}",
        f"PUT win rate 15m: {_fmt_pct(summary['put_win_rate_15m'])}",
        f"PUT win rate 30m: {_fmt_pct(summary['put_win_rate_30m'])}",
        f"PUT outperformance rate vs {benchmark_symbol} 15m: {_fmt_pct(summary['put_outperformance_rate_15m'])}",
        f"PUT outperformance rate vs {benchmark_symbol} 30m: {_fmt_pct(summary['put_outperformance_rate_30m'])}",
    ]
    if summary["per_symbol"]:
        lines.append("Per symbol:")
        for symbol, stats in summary["per_symbol"].items():
            lines.append(
                "  "
                f"{symbol}: count={stats['count']}, "
                f"avg15m={_fmt_pct(stats['avg_fwd_15m_return'])}, "
                f"avg30m={_fmt_pct(stats['avg_fwd_30m_return'])}, "
                f"excess15m={_fmt_pct(stats['avg_excess_vs_benchmark_15m_return'])}, "
                f"excess30m={_fmt_pct(stats['avg_excess_vs_benchmark_30m_return'])}, "
                f"win15m={_fmt_pct(stats['put_win_rate_15m'])}, "
                f"win30m={_fmt_pct(stats['put_win_rate_30m'])}"
            )
    return "\n".join(lines)


def render_mega_cap_override_learning_report(
    summary: dict[str, Any],
    recommendations: list[dict[str, Any]],
) -> str:
    lines = [render_mega_cap_override_summary(summary), "", "Recommendations:"]
    if not recommendations:
        lines.append("1. KEEP current override tracking unchanged")
    else:
        for idx, item in enumerate(recommendations, start=1):
            lines.append(
                f"{idx}. {item['action_type']} {item['rule_being_tested']} "
                f"(confidence {item['confidence_level']}, n={item['sample_size']})"
            )
            lines.append(f"   Condition: {item['exact_condition']}")
            lines.append(f"   Why: {item['why']}")
    return "\n".join(lines)


def build_mega_cap_override_learning_payload(
    *,
    input_path: Path,
    enriched_output_path: Path,
    summary: dict[str, Any],
    recommendations: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "run_date_et": market_clock.now_et().date().isoformat(),
        "source_file": str(input_path),
        "enriched_output_file": str(enriched_output_path),
        "benchmark_symbol": summary.get("benchmark_symbol", "SPY"),
        "total_cases": summary.get("total_cases", 0),
        "summary": summary,
        "recommendations": recommendations,
        "human_review_required": True,
    }


def save_mega_cap_override_learning_review(
    payload: dict[str, Any],
    *,
    json_path: Path = MEGA_CAP_OVERRIDE_LEARNING_JSON_PATH,
    csv_path: Path = MEGA_CAP_OVERRIDE_LEARNING_CSV_PATH,
) -> None:
    json_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    recommendations = payload.get("recommendations", []) or []
    rows = []
    for item in recommendations:
        rows.append(
            {
                "generated_at": payload.get("generated_at"),
                "run_date_et": payload.get("run_date_et"),
                "source_file": payload.get("source_file"),
                "enriched_output_file": payload.get("enriched_output_file"),
                "benchmark_symbol": payload.get("benchmark_symbol"),
                "total_cases": payload.get("total_cases"),
                "rule_being_tested": item.get("rule_being_tested"),
                "exact_condition": item.get("exact_condition"),
                "why": item.get("why"),
                "sample_size": item.get("sample_size"),
                "confidence_level": item.get("confidence_level"),
                "action_type": item.get("action_type"),
                "human_review_required": True,
            }
        )

    fieldnames = (
        list(rows[0].keys())
        if rows
        else [
            "generated_at",
            "run_date_et",
            "source_file",
            "enriched_output_file",
            "benchmark_symbol",
            "total_cases",
            "rule_being_tested",
            "exact_condition",
            "why",
            "sample_size",
            "confidence_level",
            "action_type",
            "human_review_required",
        ]
    )
    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
