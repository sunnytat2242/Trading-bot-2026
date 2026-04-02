from pathlib import Path

from learning.near_miss_lane_research import (
    analyze_events,
    build_events,
    classify_event_lane,
    load_rows,
)


def test_classify_event_lane_detects_high_momentum_first_bar_breakdown() -> None:
    lane = classify_event_lane(
        reason_family="first_bar_breakdown_lacks_confirmation",
        min_break_gap=0.01,
        max_rv_actual=25.0,
        max_near_miss_score=0.66,
        observations=1,
        flow_primary_detected=False,
        liquid_underlying=True,
    )
    assert lane == "high_momentum_continuation"


def test_build_events_collapses_repeated_rows_into_one_event() -> None:
    rows = [
        {
            "timestamp": "2026-04-01T10:01:00-04:00",
            "symbol": "TSLA",
            "side": "CALL",
            "reject_stage": "freshness_gate",
            "reject_reason": "late_after_breakout: no close at/above 20-day high within 4 bars",
            "break_gap": "0.08",
            "rv_gap": "0.3",
            "intraday_gap": "0.002",
            "rv_actual": "1.1",
            "near_miss_score": "0.45",
            "flow_primary_detected": "true",
            "flow_primary_confidence": "0.97",
            "liquid_underlying": "true",
            "fwd_15m_return": "0.001",
            "fwd_30m_return": "0.002",
        },
        {
            "timestamp": "2026-04-01T10:31:00-04:00",
            "symbol": "TSLA",
            "side": "CALL",
            "reject_stage": "freshness_gate",
            "reject_reason": "late_after_breakout: no close at/above 20-day high within 4 bars",
            "break_gap": "0.05",
            "rv_gap": "0.2",
            "intraday_gap": "0.001",
            "rv_actual": "1.4",
            "near_miss_score": "0.52",
            "flow_primary_detected": "true",
            "flow_primary_confidence": "0.98",
            "liquid_underlying": "true",
            "fwd_15m_return": "",
            "fwd_30m_return": "",
        },
    ]

    events = build_events(rows)

    assert len(events) == 1
    event = events[0]
    assert event.symbol == "TSLA"
    assert event.observations == 2
    assert event.reason_family == "late_after_breakout"
    assert event.lane == "pullback_continuation"
    assert event.fwd_30m_return == 0.002


def test_analyze_events_summarizes_lane_directional_results() -> None:
    rows = [
        {
            "timestamp": "2026-04-01T10:01:00-04:00",
            "symbol": "SOXS",
            "side": "PUT",
            "reject_stage": "freshness_gate",
            "reject_reason": "first_bar_breakdown_lacks_confirmation: SOXS PUT breakdown on bar[-1]",
            "break_gap": "0.005",
            "rv_gap": "0.0",
            "intraday_gap": "0.01",
            "rv_actual": "40.0",
            "near_miss_score": "0.66",
            "flow_primary_detected": "false",
            "flow_primary_confidence": "",
            "liquid_underlying": "true",
            "fwd_15m_return": "-0.009",
            "fwd_30m_return": "-0.012",
        },
        {
            "timestamp": "2026-04-01T10:05:00-04:00",
            "symbol": "PBR",
            "side": "CALL",
            "reject_stage": "freshness_gate",
            "reject_reason": "late_after_breakout: no close at/above 20-day high within 6 bars",
            "break_gap": "0.009",
            "rv_gap": "0.0",
            "intraday_gap": "0.0",
            "rv_actual": "3.0",
            "near_miss_score": "0.50",
            "flow_primary_detected": "false",
            "flow_primary_confidence": "",
            "liquid_underlying": "false",
            "fwd_15m_return": "0.008",
            "fwd_30m_return": "0.010",
        },
    ]

    analysis = analyze_events(build_events(rows))
    day = analysis["by_date"]["2026-04-01"]

    assert day["lane_counts"]["high_momentum_continuation"] == 1
    assert day["lane_counts"]["fresh_breakout"] == 1
    assert day["lane_summaries"]["high_momentum_continuation"]["option_proxy_hit_rate_30m"] == 1.0
    assert day["lane_summaries"]["fresh_breakout"]["directional_win_rate_30m"] == 1.0


def test_fixture_replay_events_are_stable() -> None:
    fixture_path = (
        Path(__file__).resolve().parents[1] / "fixtures" / "high_momentum_replay_fixture.csv"
    )

    events = build_events(load_rows(fixture_path))

    assert [event.event_id for event in events] == [
        "2026-04-01|TSLA|CALL|late_after_breakout",
        "2026-04-01|SOXS|PUT|first_bar_breakdown_lacks_confirmation",
        "2026-04-01|NVDA|PUT|late_after_breakdown",
        "2026-04-01|PFE|CALL|late_after_breakout",
    ]
    assert [event.lane for event in events] == [
        "fresh_breakout",
        "high_momentum_continuation",
        "pullback_continuation",
        "high_momentum_continuation",
    ]
    assert events[1].observations == 2
    assert events[1].fwd_30m_return == -0.012
    assert events[3].max_rv_actual == 11.0

    analysis = analyze_events(events)
    day = analysis["by_date"]["2026-04-01"]

    assert day["lane_counts"] == {
        "fresh_breakout": 1,
        "high_momentum_continuation": 2,
        "pullback_continuation": 1,
    }
    assert day["lane_summaries"]["high_momentum_continuation"]["coverage_30m"] == 2
    assert day["lane_summaries"]["high_momentum_continuation"]["directional_win_rate_30m"] == 1.0
    assert day["lane_summaries"]["high_momentum_continuation"]["option_proxy_hit_rate_30m"] == 1.0
