"""Tests for engines.index_reaction.auto_tuner.

Covers safety rails, decision rules, and the top-level orchestration.
The runner script in scripts/run_nightly_review.py is exercised via
end-to-end smoke; this file focuses on the pure decision logic.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from engines.index_reaction.auto_tuner import (
    DailyDirection,
    TelemetryRow,
    TradeOutcome,
    TunerSafetyConfig,
    _bound_move,
    consecutive_losses,
    filter_recent_rows,
    first_row_per_day,
    halt_reason,
    predictor_accuracy_by_band,
    recommend_router_min_confidence,
    run_tuner,
    two_proportion_z_p_value,
    weekly_pnl_pct,
)

# ---------------------------------------------------------------------------
# Statistical helpers
# ---------------------------------------------------------------------------


def test_two_proportion_z_p_value_low_n_returns_one():
    """n<5 → too few samples; should return p=1.0 (no significance)."""
    assert two_proportion_z_p_value(p1=0.8, n1=4) == 1.0


def test_two_proportion_z_strong_signal_significant():
    """0.80 accuracy on n=30 vs 0.50 baseline should be significant."""
    p = two_proportion_z_p_value(p1=0.80, n1=30)
    assert p < 0.001


def test_two_proportion_z_weak_signal_not_significant():
    """0.55 accuracy on n=10 vs 0.50 baseline is not significant."""
    p = two_proportion_z_p_value(p1=0.55, n1=10)
    assert p > 0.10


def test_bound_move_caps_movement():
    assert _bound_move(0.50, 0.30, max_move=0.05) == 0.45  # cap downward
    assert _bound_move(0.50, 0.70, max_move=0.05) == 0.55  # cap upward
    assert _bound_move(0.50, 0.52, max_move=0.05) == 0.52  # within cap


# ---------------------------------------------------------------------------
# Halt conditions
# ---------------------------------------------------------------------------


def test_consecutive_losses_counts_from_end():
    outcomes = [
        TradeOutcome(date(2026, 5, 1), -100, False),
        TradeOutcome(date(2026, 5, 2), +200, True),  # winner breaks the streak
        TradeOutcome(date(2026, 5, 5), -300, False),
        TradeOutcome(date(2026, 5, 6), -100, False),
        TradeOutcome(date(2026, 5, 7), -660, False),
    ]
    assert consecutive_losses(outcomes) == 3


def test_consecutive_losses_empty_returns_zero():
    assert consecutive_losses([]) == 0


def test_consecutive_losses_all_winners_returns_zero():
    outcomes = [TradeOutcome(date(2026, 5, 7), +100, True)]
    assert consecutive_losses(outcomes) == 0


def test_consecutive_losses_aggregates_same_day_pnl_to_one_day():
    """Multiple trades on the same day count as ONE day. Two losing trades
    on 5/7 (SPY + QQQ both lose) must not count as 2 days in the streak."""
    outcomes = [
        TradeOutcome(date(2026, 5, 5), -100, False),
        TradeOutcome(date(2026, 5, 6), -200, False),
        TradeOutcome(date(2026, 5, 7), -300, False),  # SPY loser
        TradeOutcome(date(2026, 5, 7), -200, False),  # QQQ loser same day
    ]
    # 3 losing days, not 4 losing trades
    assert consecutive_losses(outcomes) == 3


def test_consecutive_losses_net_positive_day_breaks_streak():
    """A day with a winner that overcomes a same-day loser is NOT a loss day."""
    outcomes = [
        TradeOutcome(date(2026, 5, 5), -100, False),
        TradeOutcome(date(2026, 5, 6), -300, False),  # SPY loser
        TradeOutcome(date(2026, 5, 6), +500, True),  # QQQ winner — net +200
        TradeOutcome(date(2026, 5, 7), -100, False),
    ]
    # 5/6 net +200 → not a losing day → most-recent streak = just 5/7
    assert consecutive_losses(outcomes) == 1


def test_weekly_pnl_pct_computes_drawdown():
    now = datetime(2026, 5, 7, 16, 30, tzinfo=UTC)
    outcomes = [
        TradeOutcome(date(2026, 5, 1), -100, False),  # within window
        TradeOutcome(date(2026, 5, 5), -200, False),
        TradeOutcome(date(2026, 5, 7), -660, False),
        TradeOutcome(date(2026, 4, 28), -1000, False),  # too old (>7 days)
    ]
    assert weekly_pnl_pct(outcomes, paper_account_size=100_000, now=now) == pytest.approx(-0.0096)


def test_halt_consecutive_loss_trips_threshold():
    safety = TunerSafetyConfig(consecutive_loss_halt=3)
    outcomes = [TradeOutcome(date(2026, 5, i + 1), -100, False) for i in range(3)]
    reason = halt_reason(
        outcomes,
        safety=safety,
        now=datetime(2026, 5, 7, tzinfo=UTC),
        paper_account_size=100_000,
    )
    assert reason is not None
    assert "consecutive_losses=3" in reason


def test_halt_drawdown_trips_threshold():
    safety = TunerSafetyConfig(weekly_drawdown_pct_halt=-0.05)
    now = datetime(2026, 5, 7, tzinfo=UTC)
    outcomes = [
        TradeOutcome(date(2026, 5, 1), -3000, False),
        TradeOutcome(date(2026, 5, 2), -3000, False),
    ]  # -$6000 / $100k = -6%
    reason = halt_reason(outcomes, safety=safety, now=now, paper_account_size=100_000)
    assert reason is not None
    assert "weekly_drawdown" in reason


def test_halt_no_halt_when_within_thresholds():
    safety = TunerSafetyConfig()
    outcomes = [
        TradeOutcome(date(2026, 5, 5), -100, False),
        TradeOutcome(date(2026, 5, 6), +200, True),  # winner breaks streak
    ]
    reason = halt_reason(
        outcomes,
        safety=safety,
        now=datetime(2026, 5, 7, tzinfo=UTC),
        paper_account_size=100_000,
    )
    assert reason is None


# ---------------------------------------------------------------------------
# Telemetry filtering
# ---------------------------------------------------------------------------


def _row(ts: datetime, *, direction: str = "bullish", confidence: float = 0.40) -> TelemetryRow:
    return TelemetryRow(
        ts=ts,
        symbol="SPY",
        spot_price=720.0,
        predicted_direction=direction,
        predicted_confidence=confidence,
        selected_strategy="iron_corridor",
    )


def test_filter_recent_rows_drops_old():
    now = datetime(2026, 5, 7, 16, 30, tzinfo=UTC)
    rows = [
        _row(now - timedelta(days=1)),
        _row(now - timedelta(days=10)),
        _row(now - timedelta(days=40)),  # >30, should drop
    ]
    filtered = filter_recent_rows(rows, days=30, now=now)
    assert len(filtered) == 2


def test_first_row_per_day_dedupes_to_earliest():
    rows = [
        _row(datetime(2026, 5, 7, 9, 30, tzinfo=UTC)),
        _row(datetime(2026, 5, 7, 13, 0, tzinfo=UTC)),
        _row(datetime(2026, 5, 8, 9, 35, tzinfo=UTC)),
    ]
    out = first_row_per_day(rows)
    assert len(out) == 2
    # First-of-day for 5/7 was 9:30
    times_by_day = {r.ts.date(): r.ts.time() for r in out}
    assert times_by_day[date(2026, 5, 7)].hour == 9


def test_first_row_per_day_keeps_one_row_per_symbol():
    """Multi-symbol runs (SPY + QQQ) must keep one row per symbol per
    day. Day-only dedup would silently drop whichever symbol logged
    second, contaminating downstream accuracy."""
    spy_row = TelemetryRow(
        ts=datetime(2026, 5, 7, 9, 30, tzinfo=UTC),
        symbol="SPY",
        spot_price=720.0,
        predicted_direction="bullish",
        predicted_confidence=0.40,
        selected_strategy="iron_corridor",
    )
    qqq_row = TelemetryRow(
        ts=datetime(2026, 5, 7, 9, 35, tzinfo=UTC),
        symbol="QQQ",
        spot_price=700.0,
        predicted_direction="bearish",
        predicted_confidence=0.35,
        selected_strategy="iron_corridor",
    )
    out = first_row_per_day([spy_row, qqq_row])
    assert len(out) == 2  # both kept, not deduplicated to one
    symbols = {r.symbol for r in out}
    assert symbols == {"SPY", "QQQ"}


# ---------------------------------------------------------------------------
# Accuracy calculation
# ---------------------------------------------------------------------------


def test_predictor_accuracy_by_band_computes_correctly():
    rows = [
        # confidence 0.40, predicted bullish, actual bullish → correct
        _row(datetime(2026, 5, 1, 9, tzinfo=UTC), direction="bullish", confidence=0.40),
        # confidence 0.45, predicted bearish, actual bullish → wrong
        _row(datetime(2026, 5, 2, 9, tzinfo=UTC), direction="bearish", confidence=0.45),
        # confidence 0.60, predicted bullish, actual bullish → correct (high band)
        _row(datetime(2026, 5, 3, 9, tzinfo=UTC), direction="bullish", confidence=0.60),
        # confidence 0.10, neutral → skipped
        _row(datetime(2026, 5, 4, 9, tzinfo=UTC), direction="neutral", confidence=0.10),
    ]
    eod = {
        (date(2026, 5, 1), "SPY"): DailyDirection(date(2026, 5, 1), "SPY", "bullish", 0.005),
        (date(2026, 5, 2), "SPY"): DailyDirection(date(2026, 5, 2), "SPY", "bullish", 0.003),
        (date(2026, 5, 3), "SPY"): DailyDirection(date(2026, 5, 3), "SPY", "bullish", 0.008),
    }
    accuracy = predictor_accuracy_by_band(rows, eod, bands=[(0.30, 0.50), (0.50, 1.0)])
    assert accuracy[(0.30, 0.50)]["n"] == 2
    assert accuracy[(0.30, 0.50)]["correct"] == 1
    assert accuracy[(0.30, 0.50)]["accuracy"] == pytest.approx(0.5)
    assert accuracy[(0.50, 1.0)]["n"] == 1
    assert accuracy[(0.50, 1.0)]["correct"] == 1


def test_predictor_accuracy_skips_days_without_eod_data():
    rows = [_row(datetime(2026, 5, 1, 9, tzinfo=UTC))]
    accuracy = predictor_accuracy_by_band(rows, {}, bands=[(0.30, 0.50)])
    assert accuracy[(0.30, 0.50)]["n"] == 0
    assert accuracy[(0.30, 0.50)]["accuracy"] is None


def test_predictor_accuracy_scores_per_symbol_not_proxy():
    """QQQ telemetry must be scored against QQQ's EOD direction, not SPY's.
    Without symbol-keyed lookup, multi-symbol engines mis-score every QQQ
    row whenever SPY and QQQ diverge that day."""
    rows = [
        TelemetryRow(
            ts=datetime(2026, 5, 1, 9, tzinfo=UTC),
            symbol="QQQ",
            spot_price=720.0,
            predicted_direction="bullish",
            predicted_confidence=0.40,
            selected_strategy="iron_corridor",
        ),
    ]
    # SPY went bearish, QQQ went bullish. With symbol-blind scoring this
    # would be marked wrong; with symbol-keyed it's correct.
    eod = {
        (date(2026, 5, 1), "SPY"): DailyDirection(date(2026, 5, 1), "SPY", "bearish", -0.004),
        (date(2026, 5, 1), "QQQ"): DailyDirection(date(2026, 5, 1), "QQQ", "bullish", +0.006),
    }
    accuracy = predictor_accuracy_by_band(rows, eod, bands=[(0.30, 0.50)])
    assert accuracy[(0.30, 0.50)]["n"] == 1
    assert accuracy[(0.30, 0.50)]["correct"] == 1  # bullish prediction matched QQQ's actual


# ---------------------------------------------------------------------------
# Decision rules
# ---------------------------------------------------------------------------


def test_recommend_lowers_threshold_when_low_band_is_accurate():
    """Predictor is accurate at low confidence → router can be more permissive."""
    accuracy = {
        (0.30, 0.50): {"n": 30, "correct": 21, "accuracy": 0.70},  # strong & significant
        (0.50, 1.0): {"n": 5, "correct": 4, "accuracy": 0.80},  # n too small
    }
    safety = TunerSafetyConfig(min_sample_size=10, p_value_max=0.10, max_move_per_night=0.05)
    new_value, diag = recommend_router_min_confidence(
        accuracy_by_band=accuracy,
        current_threshold=0.50,
        safety=safety,
    )
    # Bounded move from 0.50 toward 0.30 → 0.45 (max ±0.05 per night)
    assert new_value == pytest.approx(0.45)
    assert diag["decision"] == "lower_threshold"


def test_recommend_no_change_when_low_band_below_min_n():
    accuracy = {
        (0.30, 0.50): {"n": 5, "correct": 4, "accuracy": 0.80},  # below min_sample
        (0.50, 1.0): {"n": 5, "correct": 3, "accuracy": 0.60},
    }
    safety = TunerSafetyConfig(min_sample_size=10)
    new_value, diag = recommend_router_min_confidence(
        accuracy_by_band=accuracy, current_threshold=0.50, safety=safety
    )
    assert new_value is None
    assert diag["decision"] == "no_change"


def test_recommend_no_change_when_low_band_not_significant():
    """Accuracy 0.55 over n=10 isn't statistically distinguishable from 0.50."""
    accuracy = {
        (0.30, 0.50): {"n": 10, "correct": 6, "accuracy": 0.60},
        (0.50, 1.0): {"n": 10, "correct": 6, "accuracy": 0.60},
    }
    safety = TunerSafetyConfig(min_sample_size=10, p_value_max=0.10)
    new_value, diag = recommend_router_min_confidence(
        accuracy_by_band=accuracy, current_threshold=0.50, safety=safety
    )
    assert new_value is None  # 0.60 over n=10 has p ≈ 0.26, above floor
    assert diag["decision"] == "no_change"


def test_recommend_raises_threshold_when_high_band_unreliable():
    accuracy = {
        (0.30, 0.50): {"n": 5, "correct": 2, "accuracy": 0.40},  # below min_sample
        (0.50, 1.0): {"n": 30, "correct": 9, "accuracy": 0.30},  # significantly < 0.50
    }
    safety = TunerSafetyConfig(min_sample_size=10, p_value_max=0.10)
    new_value, diag = recommend_router_min_confidence(
        accuracy_by_band=accuracy, current_threshold=0.50, safety=safety
    )
    # Bounded move from 0.50 toward 0.65 → 0.55
    assert new_value == pytest.approx(0.55)
    assert diag["decision"] == "raise_threshold"


# ---------------------------------------------------------------------------
# End-to-end decision
# ---------------------------------------------------------------------------


def test_run_tuner_halts_on_consecutive_losses_no_changes_written():
    outcomes = [
        TradeOutcome(date(2026, 5, 5), -100, False),
        TradeOutcome(date(2026, 5, 6), -200, False),
        TradeOutcome(date(2026, 5, 7), -660, False),
    ]
    decision = run_tuner(
        telemetry=[],
        eod_direction_by_day_and_symbol={},
        outcomes=outcomes,
        current_config={"direction_predictor_router_min_confidence": 0.50},
        paper_account_size=100_000,
        now=datetime(2026, 5, 7, 16, 30, tzinfo=UTC),
    )
    assert decision.halt is True
    assert "consecutive_losses=3" in decision.reason
    assert decision.parameter_changes == {}


def test_run_tuner_no_halt_no_data_returns_no_change():
    decision = run_tuner(
        telemetry=[],
        eod_direction_by_day_and_symbol={},
        outcomes=[],
        current_config={"direction_predictor_router_min_confidence": 0.50},
        paper_account_size=100_000,
        now=datetime(2026, 5, 7, 16, 30, tzinfo=UTC),
    )
    assert decision.halt is False
    assert decision.parameter_changes == {}


def test_run_tuner_applies_change_with_strong_evidence():
    """30 days of strong-accuracy low-band predictions → tuner lowers threshold."""
    now = datetime(2026, 5, 7, 16, 30, tzinfo=UTC)
    telemetry = []
    eod = {}
    # Build 30 days where confidence ~0.40 and predictions are 70% accurate
    import random

    random.seed(42)
    for i in range(30):
        day = now - timedelta(days=i + 1)
        d = day.date()
        actual_direction = "bullish" if i % 2 == 0 else "bearish"
        # 70% accurate on calls
        predicted = (
            actual_direction
            if random.random() < 0.70
            else ("bearish" if actual_direction == "bullish" else "bullish")
        )
        telemetry.append(
            TelemetryRow(
                ts=day,
                symbol="SPY",
                spot_price=720.0,
                predicted_direction=predicted,
                predicted_confidence=0.40,
                selected_strategy="iron_corridor",
            )
        )
        eod[(d, "SPY")] = DailyDirection(
            d,
            "SPY",
            actual_direction,
            eod_change_pct=0.005 if actual_direction == "bullish" else -0.005,
        )

    decision = run_tuner(
        telemetry=telemetry,
        eod_direction_by_day_and_symbol=eod,
        outcomes=[TradeOutcome(date(2026, 5, 6), +100, True)],  # one winner — no halt
        current_config={"direction_predictor_router_min_confidence": 0.50},
        paper_account_size=100_000,
        now=now,
    )
    assert decision.halt is False
    assert "direction_predictor_router_min_confidence" in decision.parameter_changes
    new_val = decision.parameter_changes["direction_predictor_router_min_confidence"]
    # Bounded ±0.05 per night → from 0.50 toward 0.30 → 0.45
    assert new_val == pytest.approx(0.45)
