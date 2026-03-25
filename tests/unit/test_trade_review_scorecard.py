from __future__ import annotations

import pytest

from services.trade_feedback.review_metrics import build_trade_review_scorecard
from services.trade_feedback.review_reports import format_trade_review_scorecard


def _row(**overrides):
    row = {
        "trade_id": 1,
        "ticker": "SPY",
        "regime": "high_vol",
        "status": "closed",
        "actual_pnl": 100.0,
        "setup_family": "confirmed_breakdown",
        "entry_confirmation": "strong",
        "direction_alignment": "aligned",
        "thesis_confirmed_3bars": True,
        "execution_quality": "clean",
        "exit_quality": "good_take_profit",
        "dominant_failure": "none",
        "is_reversal_trade": False,
        "attempt_count": 1,
        "cancelled_attempt_count": 0,
        "slippage_samples": 1,
        "avg_slippage_bps": 8.0,
    }
    row.update(overrides)
    return row


def test_build_trade_review_scorecard_summarizes_overview_and_buckets():
    rows = [
        _row(trade_id=1, ticker="SPY", actual_pnl=100.0, setup_family="confirmed_breakdown"),
        _row(
            trade_id=2,
            ticker="SPY",
            actual_pnl=-80.0,
            setup_family="early_trend",
            entry_confirmation="weak",
            direction_alignment="mixed",
            thesis_confirmed_3bars=False,
            execution_quality="acceptable",
            exit_quality="late_cut",
            dominant_failure="thesis_early",
            attempt_count=2,
            cancelled_attempt_count=1,
            avg_slippage_bps=15.0,
        ),
        _row(
            trade_id=3,
            ticker="XOM",
            actual_pnl=-50.0,
            setup_family="early_trend",
            entry_confirmation="weak",
            direction_alignment="fighting_tape",
            thesis_confirmed_3bars=False,
            execution_quality="poor",
            exit_quality="good_cut",
            dominant_failure="execution_friction",
            is_reversal_trade=True,
            attempt_count=3,
            cancelled_attempt_count=2,
            avg_slippage_bps=25.0,
        ),
    ]

    scorecard = build_trade_review_scorecard(rows, days=14, unreviewed_count=2)

    assert scorecard["overview"]["reviewed_trades"] == 3
    assert scorecard["overview"]["unreviewed_trades"] == 2
    assert scorecard["overview"]["closed_trades"] == 3
    assert scorecard["overview"]["winners"] == 1
    assert scorecard["overview"]["losers"] == 2
    assert scorecard["overview"]["net_pnl"] == pytest.approx(-30.0)
    assert scorecard["overview"]["review_coverage"] == pytest.approx(0.6)

    early_trend = next(row for row in scorecard["by_setup_family"] if row["label"] == "early_trend")
    assert early_trend["total_trades"] == 2
    assert early_trend["losers"] == 2
    assert early_trend["net_pnl"] == pytest.approx(-130.0)

    reversal = next(row for row in scorecard["by_reversal"] if row["label"] == "reversal")
    assert reversal["total_trades"] == 1
    assert reversal["net_pnl"] == pytest.approx(-50.0)


def test_format_trade_review_scorecard_includes_key_sections():
    scorecard = build_trade_review_scorecard(
        [
            _row(),
            _row(
                trade_id=2,
                actual_pnl=-40.0,
                setup_family="early_trend",
                entry_confirmation="weak",
                direction_alignment="mixed",
                thesis_confirmed_3bars=False,
                dominant_failure="thesis_early",
            ),
        ],
        days=7,
        unreviewed_count=1,
    )

    report = format_trade_review_scorecard(scorecard)

    assert "Trade Review Scorecard (7 days)" in report
    assert "Coverage:" in report
    assert "Setup Families:" in report
    assert "Dominant Failures:" in report
