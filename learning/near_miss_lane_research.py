from __future__ import annotations

import csv
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

OPTION_PAYOFF_PROXY_15M = 0.005
OPTION_PAYOFF_PROXY_30M = 0.0075


@dataclass(slots=True)
class NearMissEvent:
    event_id: str
    trade_date: str
    symbol: str
    side: str
    reject_stage: str
    reason_family: str
    start_timestamp: str
    end_timestamp: str
    observations: int
    first_spot_price: float | None
    min_break_gap: float | None
    min_rv_gap: float | None
    min_intraday_gap: float | None
    max_rv_actual: float | None
    max_near_miss_score: float | None
    flow_primary_detected: bool
    max_flow_primary_confidence: float | None
    liquid_underlying: bool
    fwd_15m_return: float | None
    fwd_30m_return: float | None
    lane: str


def _safe_float(value: Any) -> float | None:
    if value in {None, ""}:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _safe_bool(value: Any) -> bool:
    if value in {True, 1}:
        return True
    if value in {False, 0, None, ""}:
        return False
    return str(value).strip().lower() in {"1", "true", "yes", "y"}


def _reason_family(reason: str) -> str:
    return (reason or "").split(":", 1)[0].strip()


def _trade_date(timestamp: str) -> str:
    return (timestamp or "")[:10]


def _event_id(row: dict[str, str]) -> str:
    return "|".join(
        [
            _trade_date(row.get("timestamp") or ""),
            (row.get("symbol") or "").strip().upper(),
            (row.get("side") or "").strip().upper(),
            _reason_family(row.get("reject_reason") or ""),
        ]
    )


def _min_present(values: list[float | None]) -> float | None:
    present = [value for value in values if value is not None]
    return min(present) if present else None


def _max_present(values: list[float | None]) -> float | None:
    present = [value for value in values if value is not None]
    return max(present) if present else None


def classify_event_lane(
    *,
    reason_family: str,
    min_break_gap: float | None,
    max_rv_actual: float | None,
    max_near_miss_score: float | None,
    observations: int,
    flow_primary_detected: bool,
    liquid_underlying: bool,
) -> str:
    if reason_family == "first_bar_breakdown_lacks_confirmation":
        return "high_momentum_continuation"

    if (max_rv_actual or 0.0) >= 5.0 and (max_near_miss_score or 0.0) >= 0.55:
        return "high_momentum_continuation"

    # Close misses against the actual breakout/breakdown threshold belong to the
    # fresh-breakout lane, even if the observation repeated intraday.
    if min_break_gap is not None and min_break_gap <= 0.015:
        return "fresh_breakout"

    # Repeated late-after-* observations on liquid names or flow-detected names
    # are better modeled as pullback / continuation candidates than as fresh
    # breakouts. This is an inference for research, not live trading logic.
    if observations >= 2 and (flow_primary_detected or liquid_underlying):
        return "pullback_continuation"

    if observations >= 3:
        return "pullback_continuation"

    return "unclear_stale"


def load_rows(path: Path) -> list[dict[str, str]]:
    with path.open("r", newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def build_events(rows: list[dict[str, str]]) -> list[NearMissEvent]:
    grouped: defaultdict[str, list[dict[str, str]]] = defaultdict(list)
    for row in rows:
        grouped[_event_id(row)].append(row)

    events: list[NearMissEvent] = []
    for event_id, event_rows in grouped.items():
        ordered = sorted(event_rows, key=lambda row: row.get("timestamp") or "")
        first = ordered[0]
        side = (first.get("side") or "").strip().upper()
        reason_family = _reason_family(first.get("reject_reason") or "")
        min_break_gap = _min_present([_safe_float(row.get("break_gap")) for row in ordered])
        min_rv_gap = _min_present([_safe_float(row.get("rv_gap")) for row in ordered])
        min_intraday_gap = _min_present([_safe_float(row.get("intraday_gap")) for row in ordered])
        max_rv_actual = _max_present([_safe_float(row.get("rv_actual")) for row in ordered])
        max_near_miss_score = _max_present(
            [_safe_float(row.get("near_miss_score")) for row in ordered]
        )
        max_flow_primary_confidence = _max_present(
            [_safe_float(row.get("flow_primary_confidence")) for row in ordered]
        )
        flow_primary_detected = any(_safe_bool(row.get("flow_primary_detected")) for row in ordered)
        liquid_underlying = any(_safe_bool(row.get("liquid_underlying")) for row in ordered)
        lane = classify_event_lane(
            reason_family=reason_family,
            min_break_gap=min_break_gap,
            max_rv_actual=max_rv_actual,
            max_near_miss_score=max_near_miss_score,
            observations=len(ordered),
            flow_primary_detected=flow_primary_detected,
            liquid_underlying=liquid_underlying,
        )
        first_with_forward = next(
            (
                row
                for row in ordered
                if _safe_float(row.get("fwd_15m_return")) is not None
                or _safe_float(row.get("fwd_30m_return")) is not None
            ),
            first,
        )
        events.append(
            NearMissEvent(
                event_id=event_id,
                trade_date=_trade_date(first.get("timestamp") or ""),
                symbol=(first.get("symbol") or "").strip().upper(),
                side=side,
                reject_stage=(first.get("reject_stage") or "").strip(),
                reason_family=reason_family,
                start_timestamp=first.get("timestamp") or "",
                end_timestamp=ordered[-1].get("timestamp") or "",
                observations=len(ordered),
                first_spot_price=_safe_float(first.get("spot_price_actual")),
                min_break_gap=min_break_gap,
                min_rv_gap=min_rv_gap,
                min_intraday_gap=min_intraday_gap,
                max_rv_actual=max_rv_actual,
                max_near_miss_score=max_near_miss_score,
                flow_primary_detected=flow_primary_detected,
                max_flow_primary_confidence=max_flow_primary_confidence,
                liquid_underlying=liquid_underlying,
                fwd_15m_return=_safe_float(first_with_forward.get("fwd_15m_return")),
                fwd_30m_return=_safe_float(first_with_forward.get("fwd_30m_return")),
                lane=lane,
            )
        )
    return sorted(events, key=lambda event: event.start_timestamp)


def _side_correct_return_hit(side: str, value: float | None, threshold: float = 0.0) -> bool | None:
    if value is None:
        return None
    if side == "CALL":
        return value > threshold
    if side == "PUT":
        return value < -threshold
    return None


def _mean(values: list[float]) -> float | None:
    return (sum(values) / len(values)) if values else None


def analyze_events(events: list[NearMissEvent]) -> dict[str, Any]:
    by_date: dict[str, dict[str, Any]] = {}
    unique_symbols_by_date: defaultdict[str, set[str]] = defaultdict(set)

    for event in events:
        date_bucket = by_date.setdefault(
            event.trade_date,
            {
                "events": [],
                "lane_counts": Counter(),
                "reason_counts": Counter(),
                "side_counts": Counter(),
                "unique_symbol_count": 0,
            },
        )
        date_bucket["events"].append(event)
        date_bucket["lane_counts"][event.lane] += 1
        date_bucket["reason_counts"][event.reason_family] += 1
        date_bucket["side_counts"][event.side] += 1
        unique_symbols_by_date[event.trade_date].add(event.symbol)

    for trade_date, bucket in by_date.items():
        bucket["unique_symbol_count"] = len(unique_symbols_by_date[trade_date])
        lane_summaries: dict[str, dict[str, Any]] = {}
        events_for_day: list[NearMissEvent] = bucket["events"]
        for lane in sorted({event.lane for event in events_for_day}):
            lane_events = [event for event in events_for_day if event.lane == lane]
            raw_30m = [
                event.fwd_30m_return for event in lane_events if event.fwd_30m_return is not None
            ]
            raw_15m = [
                event.fwd_15m_return for event in lane_events if event.fwd_15m_return is not None
            ]
            directional_30m = [
                hit
                for event in lane_events
                if (hit := _side_correct_return_hit(event.side, event.fwd_30m_return)) is not None
            ]
            directional_15m = [
                hit
                for event in lane_events
                if (hit := _side_correct_return_hit(event.side, event.fwd_15m_return)) is not None
            ]
            payoff_proxy_30m = [
                hit
                for event in lane_events
                if (
                    hit := _side_correct_return_hit(
                        event.side, event.fwd_30m_return, threshold=OPTION_PAYOFF_PROXY_30M
                    )
                )
                is not None
            ]
            payoff_proxy_15m = [
                hit
                for event in lane_events
                if (
                    hit := _side_correct_return_hit(
                        event.side, event.fwd_15m_return, threshold=OPTION_PAYOFF_PROXY_15M
                    )
                )
                is not None
            ]
            lane_summaries[lane] = {
                "events": len(lane_events),
                "unique_symbols": len({event.symbol for event in lane_events}),
                "avg_observations": _mean([float(event.observations) for event in lane_events]),
                "avg_raw_fwd_15m_return": _mean(raw_15m),
                "avg_raw_fwd_30m_return": _mean(raw_30m),
                "directional_win_rate_15m": _mean([1.0 if hit else 0.0 for hit in directional_15m]),
                "directional_win_rate_30m": _mean([1.0 if hit else 0.0 for hit in directional_30m]),
                "option_proxy_hit_rate_15m": _mean(
                    [1.0 if hit else 0.0 for hit in payoff_proxy_15m]
                ),
                "option_proxy_hit_rate_30m": _mean(
                    [1.0 if hit else 0.0 for hit in payoff_proxy_30m]
                ),
                "coverage_15m": len(raw_15m),
                "coverage_30m": len(raw_30m),
                "top_symbols": Counter(event.symbol for event in lane_events).most_common(5),
            }
        bucket["lane_summaries"] = lane_summaries
    return {"by_date": by_date, "events": events}


def _fmt_pct(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"{value:.2%}"


def render_markdown_report(analysis: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append("# Near-Miss Lane Research")
    lines.append("")
    lines.append(
        "This report collapses repeated scan-cycle near-miss rows into one event per "
        "`trade_date + symbol + side + reason_family` and then classifies each event "
        "into an inferred entry lane for research."
    )
    lines.append("")
    lines.append("Lane heuristics used:")
    lines.append("- `fresh_breakout`: close to the breakout/breakdown threshold")
    lines.append(
        "- `pullback_continuation`: repeated late-after observations on liquid/flow-backed names"
    )
    lines.append(
        "- `high_momentum_continuation`: first-bar confirmation misses or extreme RVOL near-misses"
    )
    lines.append("- `unclear_stale`: none of the above")
    lines.append("")
    lines.append(
        f"Option payoff proxy thresholds: 15m >= {OPTION_PAYOFF_PROXY_15M:.2%}, "
        f"30m >= {OPTION_PAYOFF_PROXY_30M:.2%} in the trade direction."
    )
    lines.append("")

    for trade_date, bucket in sorted(analysis["by_date"].items()):
        lines.append(f"## {trade_date}")
        lines.append("")
        lines.append(
            f"- Unique events: `{len(bucket['events'])}` across `{bucket['unique_symbol_count']}` symbols"
        )
        lines.append(f"- Reason families: `{dict(bucket['reason_counts'])}`")
        lines.append(f"- Side mix: `{dict(bucket['side_counts'])}`")
        lines.append(f"- Lane mix: `{dict(bucket['lane_counts'])}`")
        lines.append("")
        lines.append(
            "| Lane | Events | Symbols | Avg Obs | 15m Dir Win | 30m Dir Win | 15m Payoff Proxy | 30m Payoff Proxy | 30m Raw Avg | Coverage 30m |"
        )
        lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
        for lane, summary in sorted(bucket["lane_summaries"].items()):
            lines.append(
                "| "
                + " | ".join(
                    [
                        lane,
                        str(summary["events"]),
                        str(summary["unique_symbols"]),
                        f"{(summary['avg_observations'] or 0.0):.1f}",
                        _fmt_pct(summary["directional_win_rate_15m"]),
                        _fmt_pct(summary["directional_win_rate_30m"]),
                        _fmt_pct(summary["option_proxy_hit_rate_15m"]),
                        _fmt_pct(summary["option_proxy_hit_rate_30m"]),
                        _fmt_pct(summary["avg_raw_fwd_30m_return"]),
                        str(summary["coverage_30m"]),
                    ]
                )
                + " |"
            )
        lines.append("")

        strongest = sorted(
            bucket["events"],
            key=lambda event: (event.max_near_miss_score or 0.0, event.max_rv_actual or 0.0),
            reverse=True,
        )[:10]
        lines.append("Top events:")
        for event in strongest:
            lines.append(
                "- "
                f"`{event.symbol} {event.side}` `{event.lane}` score={event.max_near_miss_score or 0.0:.3f} "
                f"rv={event.max_rv_actual or 0.0:.1f}x obs={event.observations} "
                f"reason={event.reason_family} 30m={_fmt_pct(event.fwd_30m_return)}"
            )
        lines.append("")

    return "\n".join(lines) + "\n"
