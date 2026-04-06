from __future__ import annotations

from scripts.analyze_near_miss_close_misses import (
    build_events,
    is_strong_flow,
    is_true_close_miss,
    render_report,
)


def _row(
    *,
    timestamp: str,
    symbol: str,
    side: str,
    reject_reason: str,
    near_miss_score: str = "0.5",
    break_distance_actual: str = "-0.002",
    break_distance_threshold: str = "0.01",
    break_gap: str = "0.012",
    intraday_chg_actual: str = "0.0065",
    intraday_chg_threshold: str = "0.0075",
    rv_actual: str = "12.0",
    rv_threshold: str = "1.2",
    rv_gap: str = "0.0",
    flow_primary_detected: str = "True",
    flow_primary_direction: str = "bullish",
    flow_primary_confidence: str = "0.91",
    fwd_30m_return: str = "",
) -> dict[str, str]:
    return {
        "timestamp": timestamp,
        "symbol": symbol,
        "side": side,
        "reject_reason": reject_reason,
        "near_miss_score": near_miss_score,
        "break_distance_actual": break_distance_actual,
        "break_distance_threshold": break_distance_threshold,
        "break_gap": break_gap,
        "intraday_chg_actual": intraday_chg_actual,
        "intraday_chg_threshold": intraday_chg_threshold,
        "rv_actual": rv_actual,
        "rv_threshold": rv_threshold,
        "rv_gap": rv_gap,
        "spot_price_actual": "100.0",
        "flow_primary_detected": flow_primary_detected,
        "flow_primary_direction": flow_primary_direction,
        "flow_primary_confidence": flow_primary_confidence,
        "fwd_30m_return": fwd_30m_return,
    }


def test_build_events_collapses_repeated_rows_and_tags_close_miss() -> None:
    rows = [
        _row(
            timestamp="2026-04-02T10:01:00-04:00",
            symbol="ABC",
            side="CALL",
            reject_reason="late_after_breakout: continuation unmet",
            near_miss_score="0.40",
        ),
        _row(
            timestamp="2026-04-02T10:30:00-04:00",
            symbol="ABC",
            side="CALL",
            reject_reason="late_after_breakout: continuation unmet",
            near_miss_score="0.60",
            break_gap="0.008",
            intraday_chg_actual="0.0068",
        ),
        _row(
            timestamp="2026-04-02T10:02:00-04:00",
            symbol="XYZ",
            side="CALL",
            reject_reason="late_after_breakout: continuation unmet",
            break_gap="0.090",
            intraday_chg_actual="0.0001",
            flow_primary_confidence="0.95",
        ),
    ]

    events = build_events(rows, trade_date="2026-04-02")

    assert len(events) == 2
    abc = next(event for event in events if event.symbol == "ABC")
    xyz = next(event for event in events if event.symbol == "XYZ")

    assert abc.observations == 2
    assert abc.near_miss_score == 0.60
    assert is_strong_flow(abc, min_flow_confidence=0.75) is True
    assert (
        is_true_close_miss(
            abc,
            max_break_gap=0.02,
            max_intraday_gap=0.003,
            max_rv_gap=0.25,
        )
        is True
    )

    assert is_strong_flow(xyz, min_flow_confidence=0.75) is True
    assert (
        is_true_close_miss(
            xyz,
            max_break_gap=0.02,
            max_intraday_gap=0.003,
            max_rv_gap=0.25,
        )
        is False
    )


def test_render_report_marks_pending_when_outcomes_missing() -> None:
    events = build_events(
        [
            _row(
                timestamp="2026-04-02T10:30:00-04:00",
                symbol="ABC",
                side="CALL",
                reject_reason="late_after_breakout: continuation unmet",
                break_gap="0.008",
                intraday_chg_actual="0.0068",
            )
        ],
        trade_date="2026-04-02",
    )

    report = render_report(
        trade_date="2026-04-02",
        events=events,
        min_flow_confidence=0.75,
        max_break_gap=0.02,
        max_intraday_gap=0.003,
        max_rv_gap=0.25,
    )

    assert "Strong-flow close misses: `1`" in report
    assert "30m outcome available: `0`" in report
    assert "30m=pending" in report
    assert "Pending Outcomes" in report
