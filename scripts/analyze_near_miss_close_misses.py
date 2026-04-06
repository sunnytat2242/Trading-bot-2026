from __future__ import annotations

import argparse
import csv
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path


def _safe_float(value: str | None) -> float | None:
    if value in {None, ""}:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _safe_bool(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "y"}


def _reason_family(reason: str) -> str:
    return (reason or "").split(":", 1)[0].strip()


def _pct(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"{value:.2%}"


def _score_gap(value: float | None) -> float:
    return value if value is not None else 1e9


@dataclass(slots=True)
class NearMissEvent:
    event_id: str
    trade_date: str
    timestamp: str
    symbol: str
    side: str
    reason_family: str
    reject_reason: str
    observations: int
    near_miss_score: float
    break_distance_actual: float | None
    break_distance_threshold: float | None
    break_gap: float | None
    intraday_chg_actual: float | None
    intraday_chg_threshold: float | None
    intraday_gap_abs: float | None
    rv_actual: float | None
    rv_threshold: float | None
    rv_gap: float | None
    spot_price_actual: float | None
    flow_primary_detected: bool
    flow_primary_direction: str
    flow_primary_confidence: float | None
    signed_fwd_30m_return: float | None


def _event_id(row: dict[str, str]) -> str:
    return "|".join(
        [
            (row.get("timestamp") or "")[:10],
            (row.get("symbol") or "").strip().upper(),
            (row.get("side") or "").strip().upper(),
            _reason_family(row.get("reject_reason") or ""),
        ]
    )


def load_rows(path: Path) -> list[dict[str, str]]:
    with path.open("r", newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def build_events(rows: list[dict[str, str]], *, trade_date: str) -> list[NearMissEvent]:
    grouped: defaultdict[str, list[dict[str, str]]] = defaultdict(list)
    for row in rows:
        if not str(row.get("timestamp") or "").startswith(trade_date):
            continue
        grouped[_event_id(row)].append(row)

    events: list[NearMissEvent] = []
    for event_id, event_rows in grouped.items():
        ordered = sorted(event_rows, key=lambda row: row.get("timestamp") or "")
        representative = max(
            ordered,
            key=lambda row: (
                _safe_float(row.get("near_miss_score")) or 0.0,
                -_score_gap(_safe_float(row.get("break_gap"))),
                -_score_gap(
                    abs(
                        (_safe_float(row.get("intraday_chg_threshold")) or 0.0)
                        - (_safe_float(row.get("intraday_chg_actual")) or 0.0)
                    )
                ),
                row.get("timestamp") or "",
            ),
        )

        side = (representative.get("side") or "").strip().upper()
        fwd_30m = next(
            (
                _safe_float(row.get("fwd_30m_return"))
                for row in ordered
                if _safe_float(row.get("fwd_30m_return")) is not None
            ),
            None,
        )
        signed_fwd_30m_return = None
        if fwd_30m is not None:
            signed_fwd_30m_return = fwd_30m if side == "CALL" else -fwd_30m

        intraday_actual = _safe_float(representative.get("intraday_chg_actual"))
        intraday_threshold = _safe_float(representative.get("intraday_chg_threshold"))

        events.append(
            NearMissEvent(
                event_id=event_id,
                trade_date=(representative.get("timestamp") or "")[:10],
                timestamp=representative.get("timestamp") or "",
                symbol=(representative.get("symbol") or "").strip().upper(),
                side=side,
                reason_family=_reason_family(representative.get("reject_reason") or ""),
                reject_reason=representative.get("reject_reason") or "",
                observations=len(ordered),
                near_miss_score=_safe_float(representative.get("near_miss_score")) or 0.0,
                break_distance_actual=_safe_float(representative.get("break_distance_actual")),
                break_distance_threshold=_safe_float(
                    representative.get("break_distance_threshold")
                ),
                break_gap=_safe_float(representative.get("break_gap")),
                intraday_chg_actual=intraday_actual,
                intraday_chg_threshold=intraday_threshold,
                intraday_gap_abs=(
                    abs(intraday_threshold - intraday_actual)
                    if intraday_actual is not None and intraday_threshold is not None
                    else None
                ),
                rv_actual=_safe_float(representative.get("rv_actual")),
                rv_threshold=_safe_float(representative.get("rv_threshold")),
                rv_gap=_safe_float(representative.get("rv_gap")),
                spot_price_actual=_safe_float(representative.get("spot_price_actual")),
                flow_primary_detected=_safe_bool(representative.get("flow_primary_detected")),
                flow_primary_direction=str(representative.get("flow_primary_direction") or "")
                .strip()
                .lower(),
                flow_primary_confidence=_safe_float(representative.get("flow_primary_confidence")),
                signed_fwd_30m_return=signed_fwd_30m_return,
            )
        )

    return sorted(events, key=lambda event: event.timestamp)


def is_strong_flow(event: NearMissEvent, *, min_flow_confidence: float) -> bool:
    return (
        event.flow_primary_detected
        and event.flow_primary_confidence is not None
        and event.flow_primary_confidence >= min_flow_confidence
        and event.flow_primary_direction in {"bullish", "bearish"}
    )


def is_true_close_miss(
    event: NearMissEvent,
    *,
    max_break_gap: float,
    max_intraday_gap: float,
    max_rv_gap: float,
) -> bool:
    break_close = event.break_gap is not None and event.break_gap <= max_break_gap
    intraday_close = (
        event.intraday_gap_abs is not None and event.intraday_gap_abs <= max_intraday_gap
    )
    rv_close = event.rv_gap is None or event.rv_gap <= max_rv_gap
    return break_close and intraday_close and rv_close


def render_report(
    *,
    trade_date: str,
    events: list[NearMissEvent],
    min_flow_confidence: float,
    max_break_gap: float,
    max_intraday_gap: float,
    max_rv_gap: float,
) -> str:
    strong_flow_events = [
        event for event in events if is_strong_flow(event, min_flow_confidence=min_flow_confidence)
    ]
    close_miss_events = [
        event
        for event in strong_flow_events
        if is_true_close_miss(
            event,
            max_break_gap=max_break_gap,
            max_intraday_gap=max_intraday_gap,
            max_rv_gap=max_rv_gap,
        )
    ]
    resolved_close_miss_events = [
        event for event in close_miss_events if event.signed_fwd_30m_return is not None
    ]

    lines: list[str] = []
    lines.append(f"# Near-Miss Close Review — {trade_date}")
    lines.append("")
    lines.append(
        "This report collapses repeated near-miss scan rows into one event per "
        "`date + symbol + side + reason_family`, then highlights only strong-flow names "
        "that were actually close to the configured freshness thresholds."
    )
    lines.append("")
    lines.append("## Filters")
    lines.append("")
    lines.append(
        f"- Strong flow: `flow_primary_detected=true` and confidence >= `{min_flow_confidence:.2f}`"
    )
    lines.append(f"- Close miss break gap: <= `{max_break_gap:.2%}`")
    lines.append(f"- Close miss intraday gap: <= `{max_intraday_gap:.2%}`")
    lines.append(f"- Close miss rv gap: <= `{max_rv_gap:.2f}x`")
    lines.append("")
    lines.append("## Summary")
    lines.append("")
    lines.append(f"- Total unique near-miss events: `{len(events)}`")
    lines.append(f"- Strong-flow events: `{len(strong_flow_events)}`")
    lines.append(f"- Strong-flow close misses: `{len(close_miss_events)}`")
    lines.append(
        f"- Strong-flow close misses with 30m outcome available: `{len(resolved_close_miss_events)}`"
    )
    lines.append("")

    if not close_miss_events:
        lines.append("## Result")
        lines.append("")
        lines.append(
            "No strong-flow events were close enough to both the break-distance and intraday "
            "confirmation thresholds to justify a settings change."
        )
        lines.append("")
    else:
        lines.append("## Strong-Flow Close Misses")
        lines.append("")
        for event in sorted(
            close_miss_events,
            key=lambda item: (
                item.near_miss_score,
                -(item.flow_primary_confidence or 0.0),
                -(item.break_gap or 1.0),
            ),
            reverse=True,
        ):
            outcome = (
                _pct(event.signed_fwd_30m_return)
                if event.signed_fwd_30m_return is not None
                else "pending"
            )
            lines.append(
                f"- `{event.symbol} {event.side}` at `{event.timestamp}`: "
                f"break_gap={_pct(event.break_gap)} intraday_gap={_pct(event.intraday_gap_abs)} "
                f"rv_gap={event.rv_gap or 0.0:.2f}x flow_conf={event.flow_primary_confidence or 0.0:.2f} "
                f"near_miss_score={event.near_miss_score:.3f} 30m={outcome}"
            )
        lines.append("")

    if strong_flow_events:
        unresolved = [event for event in strong_flow_events if event.signed_fwd_30m_return is None]
        if unresolved:
            lines.append("## Pending Outcomes")
            lines.append("")
            lines.append(
                "Today’s near-miss file does not have 30-minute forward returns populated yet for "
                "the strong-flow events below, so this is still a structural review rather than a "
                "payoff review."
            )
            lines.append("")
            for event in sorted(
                strong_flow_events,
                key=lambda item: (
                    item.near_miss_score,
                    item.flow_primary_confidence or 0.0,
                ),
                reverse=True,
            )[:12]:
                lines.append(
                    f"- `{event.symbol} {event.side}`: "
                    f"reason=`{event.reason_family}` break_gap={_pct(event.break_gap)} "
                    f"intraday_gap={_pct(event.intraday_gap_abs)} "
                    f"flow_conf={event.flow_primary_confidence or 0.0:.2f}"
                )
            lines.append("")

    lines.append("## Recommendation")
    lines.append("")
    if close_miss_events:
        lines.append(
            "Wait for the 30-minute outcomes to populate before changing thresholds. The report now "
            "isolates the small subset that is actually close enough to matter."
        )
    else:
        lines.append(
            "Do not broaden the strategy from this sample yet. The strong-flow rejects today were "
            "mostly still too far from confirmation, not tiny threshold misses."
        )
    lines.append("")

    return "\n".join(lines)


def _default_trade_date() -> str:
    return datetime.now().date().isoformat()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Normalize daily near-miss rows into unique events and highlight strong-flow close misses."
    )
    parser.add_argument("--input", default="logs/near_miss_rejections.csv")
    parser.add_argument("--date", default=_default_trade_date())
    parser.add_argument("--output", help="Optional markdown output path")
    parser.add_argument("--min-flow-confidence", type=float, default=0.75)
    parser.add_argument("--max-break-gap", type=float, default=0.02)
    parser.add_argument("--max-intraday-gap", type=float, default=0.003)
    parser.add_argument("--max-rv-gap", type=float, default=0.25)
    args = parser.parse_args()

    rows = load_rows(Path(args.input))
    events = build_events(rows, trade_date=args.date)
    report = render_report(
        trade_date=args.date,
        events=events,
        min_flow_confidence=args.min_flow_confidence,
        max_break_gap=args.max_break_gap,
        max_intraday_gap=args.max_intraday_gap,
        max_rv_gap=args.max_rv_gap,
    )

    if args.output:
        output_path = Path(args.output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(report, encoding="utf-8")
        print(f"Wrote close-miss report to {output_path}")
    else:
        print(report)


if __name__ == "__main__":
    main()
