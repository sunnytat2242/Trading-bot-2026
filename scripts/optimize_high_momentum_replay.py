from __future__ import annotations

import argparse
import csv
import sys
from collections import defaultdict
from dataclasses import dataclass
from itertools import product
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from config.settings import settings

HM_REASON_FAMILIES = {
    "first_bar_breakdown_lacks_confirmation",
    "late_after_breakdown",
    "late_after_breakout",
}


def _safe_float(value: str | None) -> float | None:
    if value in {None, ""}:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _reason_family(reason: str) -> str:
    return (reason or "").split(":", 1)[0].strip()


def _event_id(row: dict[str, str]) -> str:
    return "|".join(
        [
            (row.get("timestamp") or "")[:10],
            (row.get("symbol") or "").strip().upper(),
            (row.get("side") or "").strip().upper(),
            _reason_family(row.get("reject_reason") or ""),
        ]
    )


def _mean(values: list[float]) -> float | None:
    return (sum(values) / len(values)) if values else None


def _pct(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"{value:.2%}"


@dataclass(slots=True)
class ReplayEvent:
    event_id: str
    trade_date: str
    symbol: str
    side: str
    reason_family: str
    representative_timestamp: str
    observations: int
    rv_actual: float
    break_distance_actual: float
    intraday_chg_actual: float | None
    dir_return_30m: float


def load_rows(path: Path) -> list[dict[str, str]]:
    with path.open("r", newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def build_events(
    rows: list[dict[str, str]],
    *,
    start_date: str | None = None,
    end_date: str | None = None,
) -> list[ReplayEvent]:
    grouped: defaultdict[str, list[dict[str, str]]] = defaultdict(list)
    for row in rows:
        grouped[_event_id(row)].append(row)

    events: list[ReplayEvent] = []
    for event_id, event_rows in grouped.items():
        ordered = sorted(event_rows, key=lambda row: row.get("timestamp") or "")
        trade_date = (ordered[0].get("timestamp") or "")[:10]
        if start_date and trade_date < start_date:
            continue
        if end_date and trade_date > end_date:
            continue

        representative = max(
            ordered,
            key=lambda row: (
                _safe_float(row.get("near_miss_score")) or 0.0,
                _safe_float(row.get("rv_actual")) or 0.0,
                row.get("timestamp") or "",
            ),
        )
        reason_family = _reason_family(representative.get("reject_reason") or "")
        if reason_family not in HM_REASON_FAMILIES:
            continue

        side = (representative.get("side") or "").strip().upper()
        fwd_30m = next(
            (
                _safe_float(row.get("fwd_30m_return"))
                for row in ordered
                if _safe_float(row.get("fwd_30m_return")) is not None
            ),
            None,
        )
        if fwd_30m is None:
            continue
        dir_return_30m = fwd_30m if side == "CALL" else -fwd_30m

        events.append(
            ReplayEvent(
                event_id=event_id,
                trade_date=trade_date,
                symbol=(representative.get("symbol") or "").strip().upper(),
                side=side,
                reason_family=reason_family,
                representative_timestamp=representative.get("timestamp") or "",
                observations=len(ordered),
                rv_actual=_safe_float(representative.get("rv_actual")) or 0.0,
                break_distance_actual=_safe_float(representative.get("break_distance_actual"))
                or 0.0,
                intraday_chg_actual=_safe_float(representative.get("intraday_chg_actual")),
                dir_return_30m=dir_return_30m,
            )
        )
    return sorted(events, key=lambda event: event.representative_timestamp)


@dataclass(frozen=True, slots=True)
class SweepParams:
    volume_ratio_min: float
    extreme_volume_ratio_min: float
    break_distance_min: float
    same_bar_break_distance_min: float
    recent_retrace_tolerance: float
    adverse_intraday_tolerance: float


def passes_proxy(event: ReplayEvent, params: SweepParams) -> bool:
    intraday = event.intraday_chg_actual
    if intraday is None:
        return False
    not_strongly_opposite = (
        intraday >= -params.adverse_intraday_tolerance
        if event.side == "CALL"
        else intraday <= params.adverse_intraday_tolerance
    )
    same_bar = (
        event.reason_family == "first_bar_breakdown_lacks_confirmation"
        and event.rv_actual >= params.extreme_volume_ratio_min
        and event.break_distance_actual >= params.same_bar_break_distance_min
        and not_strongly_opposite
    )
    live_break = (
        event.rv_actual >= params.volume_ratio_min
        and event.break_distance_actual >= params.break_distance_min
    )
    recent_impulse = (
        event.rv_actual >= params.extreme_volume_ratio_min
        and event.break_distance_actual >= -params.recent_retrace_tolerance
        and not_strongly_opposite
    )
    return same_bar or live_break or recent_impulse


def summarize_events(events: list[ReplayEvent]) -> dict[str, float | int | None]:
    if not events:
        return {
            "events": 0,
            "directional_win_rate_30m": None,
            "payoff_hit_rate_30m": None,
            "avg_dir_return_30m": None,
        }
    return {
        "events": len(events),
        "directional_win_rate_30m": _mean(
            [1.0 if event.dir_return_30m > 0 else 0.0 for event in events]
        ),
        "payoff_hit_rate_30m": _mean(
            [1.0 if event.dir_return_30m > 0.0075 else 0.0 for event in events]
        ),
        "avg_dir_return_30m": _mean([event.dir_return_30m for event in events]),
    }


def sweep_params(
    events: list[ReplayEvent], *, min_events: int
) -> list[tuple[float, SweepParams, dict[str, float | int | None], list[ReplayEvent]]]:
    all_dates = sorted({event.trade_date for event in events})
    results: list[tuple[float, SweepParams, dict[str, float | int | None], list[ReplayEvent]]] = []
    for values in product(
        [6.0, 8.0, 10.0, 12.0],
        [20.0, 25.0, 30.0, 40.0],
        [0.01, 0.015, 0.02],
        [0.003, 0.0035, 0.005, 0.0075],
        [0.02, 0.03, 0.04],
        [0.003, 0.005, 0.0075],
    ):
        params = SweepParams(*values)
        if params.extreme_volume_ratio_min < params.volume_ratio_min:
            continue
        picked = [event for event in events if passes_proxy(event, params)]
        if len(picked) < min_events:
            continue
        summary = summarize_events(picked)

        per_date_scores: list[float] = []
        for trade_date in all_dates:
            day_picks = [event for event in picked if event.trade_date == trade_date]
            if not day_picks:
                continue
            day_summary = summarize_events(day_picks)
            per_date_scores.append(
                (day_summary["payoff_hit_rate_30m"] or 0.0) * 2.0
                + (day_summary["directional_win_rate_30m"] or 0.0)
                + (day_summary["avg_dir_return_30m"] or 0.0) * 10.0
            )
        if len(per_date_scores) < 2:
            continue
        score = _mean(per_date_scores) or 0.0
        results.append((score, params, summary, picked))
    return sorted(
        results,
        key=lambda item: (
            item[0],
            item[2]["payoff_hit_rate_30m"] or 0.0,
            item[2]["directional_win_rate_30m"] or 0.0,
            item[2]["events"] or 0,
            item[2]["avg_dir_return_30m"] or 0.0,
        ),
        reverse=True,
    )


def format_report(
    *,
    events: list[ReplayEvent],
    current_params: SweepParams,
    current_summary: dict[str, float | int | None],
    current_picks: list[ReplayEvent],
    top_results: list[tuple[float, SweepParams, dict[str, float | int | None], list[ReplayEvent]]],
) -> str:
    lines: list[str] = []
    lines.append("# High-Momentum Replay Threshold Sweep")
    lines.append("")
    lines.append(
        "This sweep uses event-level near-miss replay rows to proxy the high-momentum freshness exception. "
        "It is useful for relative comparisons, but it does not model all live gating inputs such as "
        "session regime, close-shape windows, or upstream Minervini classification."
    )
    lines.append("")
    lines.append(f"- Eligible replay events with 30m forward return: `{len(events)}`")
    lines.append(f"- Trade dates covered: `{sorted({event.trade_date for event in events})}`")
    lines.append("")
    lines.append("## Current Proxy")
    lines.append("")
    lines.append(
        f"- Params: `vol={current_params.volume_ratio_min}`, "
        f"`extreme_vol={current_params.extreme_volume_ratio_min}`, "
        f"`break={current_params.break_distance_min:.2%}`, "
        f"`same_bar_break={current_params.same_bar_break_distance_min:.2%}`, "
        f"`retrace={current_params.recent_retrace_tolerance:.2%}`, "
        f"`adverse={current_params.adverse_intraday_tolerance:.2%}`"
    )
    lines.append(
        f"- Picks: `{current_summary['events']}` | "
        f"30m win `{_pct(current_summary['directional_win_rate_30m'])}` | "
        f"30m payoff `{_pct(current_summary['payoff_hit_rate_30m'])}` | "
        f"avg dir return `{_pct(current_summary['avg_dir_return_30m'])}`"
    )
    lines.append("")
    lines.append("## Top Candidates")
    lines.append("")
    lines.append("| Score | Picks | 30m Win | 30m Payoff | Avg Dir 30m | Params |")
    lines.append("|---:|---:|---:|---:|---:|---|")
    for score, params, summary, _picked in top_results[:10]:
        lines.append(
            "| "
            + " | ".join(
                [
                    f"{score:.3f}",
                    str(summary["events"]),
                    _pct(summary["directional_win_rate_30m"]),
                    _pct(summary["payoff_hit_rate_30m"]),
                    _pct(summary["avg_dir_return_30m"]),
                    (
                        f"vol={params.volume_ratio_min}, "
                        f"extreme={params.extreme_volume_ratio_min}, "
                        f"break={params.break_distance_min:.2%}, "
                        f"same_bar={params.same_bar_break_distance_min:.2%}, "
                        f"retrace={params.recent_retrace_tolerance:.2%}, "
                        f"adverse={params.adverse_intraday_tolerance:.2%}"
                    ),
                ]
            )
            + " |"
        )
    lines.append("")
    lines.append("## Current Picks")
    lines.append("")
    for event in current_picks:
        lines.append(
            f"- `{event.trade_date}` `{event.symbol}` `{event.side}` "
            f"`{event.reason_family}` rv={event.rv_actual:.1f}x "
            f"break={event.break_distance_actual:.2%} "
            f"30m={event.dir_return_30m:.2%}"
        )
    lines.append("")
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Sweep high-momentum replay thresholds against near-miss event outcomes."
    )
    parser.add_argument("--input", default="logs/near_miss_rejections.csv")
    parser.add_argument("--start-date")
    parser.add_argument("--end-date")
    parser.add_argument("--min-events", type=int, default=4)
    parser.add_argument("--output")
    args = parser.parse_args()

    events = build_events(
        load_rows(Path(args.input)),
        start_date=args.start_date,
        end_date=args.end_date,
    )
    current_params = SweepParams(
        volume_ratio_min=settings.freshness_gate.high_momentum_continuation_volume_ratio_min,
        extreme_volume_ratio_min=settings.freshness_gate.high_momentum_continuation_extreme_volume_ratio_min,
        break_distance_min=settings.freshness_gate.high_momentum_continuation_break_distance_min,
        same_bar_break_distance_min=settings.freshness_gate.high_momentum_continuation_same_bar_break_distance_min,
        recent_retrace_tolerance=settings.freshness_gate.high_momentum_continuation_recent_retrace_tolerance,
        adverse_intraday_tolerance=settings.freshness_gate.high_momentum_continuation_adverse_intraday_tolerance,
    )
    current_picks = [event for event in events if passes_proxy(event, current_params)]
    current_summary = summarize_events(current_picks)
    results = sweep_params(events, min_events=args.min_events)
    report = format_report(
        events=events,
        current_params=current_params,
        current_summary=current_summary,
        current_picks=current_picks,
        top_results=results,
    )
    if args.output:
        output_path = Path(args.output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(report, encoding="utf-8")
        print(f"Wrote threshold sweep report to {output_path}")
    else:
        print(report)


if __name__ == "__main__":
    main()
