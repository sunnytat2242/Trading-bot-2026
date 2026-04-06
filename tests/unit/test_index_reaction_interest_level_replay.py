from __future__ import annotations

from scripts.run_index_reaction_interest_level_replay import (
    InterestReactionRow,
    _cross_level,
    _summary,
    _touch_level,
)


def _row(
    *,
    level_type: str,
    symbol: str,
    gamma_regime: str,
    gex_sign: str | None,
    touch: bool,
    cross: bool,
    abs_return: float,
    range_pct: float,
) -> InterestReactionRow:
    return InterestReactionRow(
        level_type=level_type,
        symbol=symbol,
        trade_day="2026-04-01",
        level_price=100.0,
        level_rank=1,
        expiry_bucket="0_3d",
        source_mix=("SPY",),
        importance_score=1.0 if level_type == "interest" else 0.0,
        spot_close=100.0,
        distance_from_spot_pct=0.1,
        recency_minutes=5.0,
        off_hours_contribution=0.0,
        spx_context_reinforcement=0.0,
        catalyst_type="none",
        catalyst_intensity="low",
        gamma_regime=gamma_regime,
        gex_sign=gex_sign,
        close_to_close_return_pct=abs_return,
        abs_close_to_close_return_pct=abs_return,
        next_day_range_pct=range_pct,
        closest_approach_pct=0.0 if touch else 0.5,
        close_distance_to_level_pct=0.2 if touch else 0.8,
        touch_level=touch,
        cross_level=cross,
        interaction_type="break" if touch else "no_interaction",
    )


def test_touch_and_cross_level_helpers():
    next_row = {"high": 101.0, "low": 99.0, "close": 100.5, "open": 100.0}
    assert _touch_level(100.0, next_row) is True
    assert _cross_level(99.0, 100.0, next_row) is True
    assert _cross_level(101.0, 100.0, next_row) is True


def test_summary_reports_lift_against_random_controls():
    levels = [
        _row(
            level_type="interest",
            symbol="SPY",
            gamma_regime="trend",
            gex_sign="negative",
            touch=True,
            cross=True,
            abs_return=1.5,
            range_pct=2.0,
        ),
        _row(
            level_type="interest",
            symbol="SPY",
            gamma_regime="trend",
            gex_sign="negative",
            touch=True,
            cross=False,
            abs_return=1.0,
            range_pct=1.8,
        ),
    ]
    controls = [
        _row(
            level_type="random_control",
            symbol="SPY",
            gamma_regime="trend",
            gex_sign="negative",
            touch=False,
            cross=False,
            abs_return=0.4,
            range_pct=1.1,
        ),
        _row(
            level_type="random_control",
            symbol="SPY",
            gamma_regime="trend",
            gex_sign="negative",
            touch=False,
            cross=False,
            abs_return=0.3,
            range_pct=1.0,
        ),
    ]

    summary = _summary(levels, controls)

    assert summary["comparison"]["level_rows"] == 2
    assert summary["comparison"]["random_rows"] == 2
    assert summary["comparison"]["avg_abs_return_lift_pct"] > 0.0
    assert summary["comparison"]["avg_range_lift_pct"] > 0.0
    assert summary["comparison"]["touch_rate_lift"] > 0.0
    assert summary["comparison"]["closest_approach_lift_pct"] > 0.0
    assert summary["by_interaction_type"]["break"]["rows"] == 2
