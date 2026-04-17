from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from services.trade_feedback.anomalies import detect_anomalies
from services.trade_feedback.metrics import (
    build_feedback_snapshot,
    normalize_order_reason,
    summarize_order_attempts,
    summarize_trades,
)
from services.trade_feedback.persistence import _json_default
from services.trade_feedback.recommendations import build_recommendations
from services.trade_feedback.reports import format_feedback_report
from services.trade_feedback.service import TradeFeedbackService


def test_summarize_trades_computes_expectancy_and_counts():
    trades = [
        {"status": "closed", "actual_pnl": 120.0},
        {"status": "closed", "actual_pnl": -50.0},
        {"status": "open", "actual_pnl": None},
    ]
    daily_state = {"realized_pnl": 70.0, "unrealized_pnl": 10.0}

    summary = summarize_trades(trades, daily_state)

    assert summary["total_trades"] == 3
    assert summary["open_trades"] == 1
    assert summary["closed_trades"] == 2
    assert summary["winners"] == 1
    assert summary["losers"] == 1
    assert summary["net_realized_pnl"] == 70.0
    assert summary["net_unrealized_pnl"] == 10.0
    assert summary["expectancy"] == pytest.approx(35.0)


def test_summarize_order_attempts_groups_failures():
    attempts = [
        {"status": "filled", "reason": None},
        {"status": "cancelled", "reason": "fill timeout"},
        {"status": "cancelled", "reason": "fill timeout"},
        {"status": "rejected", "reason": "broker rejected"},
    ]

    summary = summarize_order_attempts(attempts)

    assert summary["total_attempts"] == 4
    assert summary["filled"] == 1
    assert summary["cancelled"] == 2
    assert summary["rejected"] == 1
    assert summary["fill_rate"] == pytest.approx(0.25)
    assert summary["failure_reasons"]["fill timeout"] == 2
    assert summary["normalized_reasons"]["fill_timeout"] == 2
    assert summary["normalized_reasons"]["broker_rejected"] == 1


def test_normalize_order_reason_maps_common_categories():
    assert normalize_order_reason("fill timeout") == "fill_timeout"
    assert (
        normalize_order_reason("spread 11.1% exceeds illiquidity threshold") == "illiquidity_block"
    )
    assert normalize_order_reason("execution error: boom") == "execution_error"
    assert normalize_order_reason("broker rejected") == "broker_rejected"
    assert normalize_order_reason("filled") == "filled"


def test_detect_anomalies_flags_high_cancel_and_errors():
    snapshot = build_feedback_snapshot(
        trades=[],
        order_attempts=[
            {"status": "cancelled", "reason": "fill timeout"},
            {"status": "cancelled", "reason": "fill timeout"},
            {"status": "filled", "reason": None},
        ],
        scan_cycles=[
            {
                "trade_mode": "options",
                "priced_count": 10,
                "ai_approved_count": 2,
                "trades_executed_count": 0,
            }
        ],
        daily_state={"realized_pnl": -25.0, "unrealized_pnl": 0.0},
        service_errors=[{"severity": "ERROR"}],
        open_positions=[],
    )

    anomalies = detect_anomalies(snapshot)

    assert "High order cancellation rate" in anomalies
    assert "Recent service errors detected" in anomalies
    assert "Negative realized P&L in current window" in anomalies


def test_format_feedback_report_includes_core_sections():
    snapshot = build_feedback_snapshot(
        trades=[{"status": "closed", "actual_pnl": 20.0}],
        order_attempts=[{"status": "filled", "reason": None}],
        scan_cycles=[
            {
                "trade_mode": "options",
                "priced_count": 5,
                "ai_approved_count": 1,
                "trades_executed_count": 1,
            }
        ],
        daily_state={"realized_pnl": 20.0, "unrealized_pnl": 5.0},
        service_errors=[],
        open_positions=[{"ticker": "XOM"}],
    )

    snapshot["recommendations"] = ["Review fill routing."]
    report = format_feedback_report(snapshot, ["High order cancellation rate"])

    assert "Trade Feedback Summary" in report
    assert "Trades:" in report
    assert "Orders:" in report
    assert "Latest Scan:" in report
    assert "Anomalies:" in report
    assert "Recommendations:" in report


def test_build_feedback_snapshot_includes_option_analytics_and_block_audit():
    now = datetime(2026, 3, 27, tzinfo=UTC)
    snapshot = build_feedback_snapshot(
        trades=[{"status": "closed", "actual_pnl": 20.0}],
        order_attempts=[{"status": "filled", "reason": None}],
        scan_cycles=[
            {
                "trade_mode": "options",
                "priced_count": 12,
                "ai_approved_count": 2,
                "trades_executed_count": 1,
                "metadata": {
                    "funnel_counts": {
                        "candidates_found": 12,
                        "passed_signal_gate": 4,
                        "passed_macro_filter": 2,
                        "passed_contract_filter": 2,
                        "passed_portfolio_risk": 1,
                        "passed_ev_veto": 1,
                        "executed": 1,
                    },
                    "hard_block_audit": {
                        "by_category": {"option_economics": 2, "timing_uncertainty": 1},
                        "by_stage": {"ev_veto": 2, "signal_gate": 1},
                        "by_reason": {"EV proxy below threshold": 2, "rr_ratio too low": 1},
                        "by_reason_code": {"ev_veto": 2, "rr_ratio": 1},
                    },
                },
            }
        ],
        daily_state={"realized_pnl": 20.0, "unrealized_pnl": 5.0},
        service_errors=[],
        open_positions=[],
        closed_option_trades=[
            {
                "trade_id": 1,
                "actual_pnl": 120.0,
                "entry_time": now,
                "exit_time": now.replace(hour=18),
                "is_reversal_trade": False,
                "fingerprint": {
                    "setup_type": "impulse",
                    "bars_since_event": 0,
                    "htf_bias_aligned": True,
                    "core_intraday_structure_override_used": True,
                    "core_intraday_structure_confirmed": True,
                },
                "dte_at_entry": 7,
                "entry_payload": {
                    "quote": {"dte": 7, "delta": 0.41, "spread_pct": 0.04},
                    "option_economics": {"ev_proxy_ratio": 0.18},
                    "signal_context": {"setup_type": "impulse"},
                },
                "exit_payload": {"exit_mode": "profit_harvest_exit"},
                "stop_type_hit": "take_profit",
            },
            {
                "trade_id": 2,
                "actual_pnl": -40.0,
                "entry_time": now,
                "exit_time": now.replace(hour=16),
                "is_reversal_trade": True,
                "fingerprint": {},
                "dte_at_entry": 14,
                "entry_payload": {},
                "exit_payload": {},
                "stop_type_hit": "stop_loss",
            },
        ],
        option_exit_attempts=[
            {
                "trade_id": 1,
                "fill_price": 5.10,
                "actual_pnl": 120.0,
                "payload": {
                    "exit_mode": "profit_harvest_exit",
                    "spread_bucket": "tight",
                    "initial_exit_price_target": 5.00,
                    "retry_count": 1,
                    "timeout_count": 0,
                    "escalated": True,
                    "slippage": 0.02,
                },
            }
        ],
    )

    assert snapshot["option_profitability"]["trade_count"] == 2
    assert snapshot["option_profitability"]["by_setup_type"]["impulse"]["trade_count"] == 1
    assert snapshot["option_profitability"]["by_setup_type"]["reversal"]["trade_count"] == 1
    assert snapshot["freshness_path_performance"]["trade_count"] == 2
    assert (
        snapshot["freshness_path_performance"]["by_freshness_path"][
            "core_intraday_structure_override"
        ]["trade_count"]
        == 1
    )
    assert (
        snapshot["freshness_path_performance"]["override_vs_ordinary"]["override_path"][
            "trade_count"
        ]
        == 1
    )
    assert snapshot["trade_funnel"]["counts"]["candidates_found"] == 12
    assert snapshot["trade_funnel"]["counts"]["passed_portfolio_risk"] == 1
    assert snapshot["exit_quality"]["by_exit_mode"]["profit_harvest_exit"]["attempt_count"] == 1
    assert snapshot["hard_block_audit"]["by_category"]["option_economics"] == 2
    assert snapshot["hard_block_audit"]["top_reason_codes"]["ev_veto"] == 2


def test_format_feedback_report_includes_option_analytics_sections():
    now = datetime(2026, 3, 27, tzinfo=UTC)
    snapshot = build_feedback_snapshot(
        trades=[{"status": "closed", "actual_pnl": 20.0}],
        order_attempts=[{"status": "filled", "reason": None}],
        scan_cycles=[
            {
                "trade_mode": "options",
                "priced_count": 5,
                "ai_approved_count": 1,
                "trades_executed_count": 1,
                "metadata": {
                    "funnel_counts": {
                        "candidates_found": 5,
                        "passed_signal_gate": 2,
                        "passed_macro_filter": 1,
                        "passed_contract_filter": 1,
                        "passed_portfolio_risk": 1,
                        "passed_ev_veto": 1,
                        "executed": 1,
                    },
                    "hard_block_audit": {"by_category": {"liquidity": 1}},
                },
            }
        ],
        daily_state={"realized_pnl": 20.0, "unrealized_pnl": 5.0},
        service_errors=[],
        open_positions=[],
        closed_option_trades=[
            {
                "trade_id": 1,
                "actual_pnl": 80.0,
                "entry_time": now,
                "exit_time": now.replace(hour=17),
                "fingerprint": {
                    "setup_type": "impulse",
                    "bars_since_event": 0,
                    "core_intraday_structure_override_used": True,
                },
                "entry_payload": {
                    "quote": {"dte": 7, "delta": 0.40, "spread_pct": 0.03},
                    "option_economics": {"ev_proxy_ratio": 0.12},
                },
                "exit_payload": {"exit_mode": "profit_harvest_exit"},
                "stop_type_hit": "take_profit",
            }
        ],
        option_exit_attempts=[
            {
                "trade_id": 1,
                "fill_price": 5.05,
                "actual_pnl": 80.0,
                "payload": {
                    "exit_mode": "profit_harvest_exit",
                    "spread_bucket": "tight",
                    "initial_exit_price_target": 5.00,
                    "retry_count": 0,
                    "timeout_count": 0,
                    "escalated": False,
                    "slippage": 0.01,
                },
            }
        ],
        rejected_candidate_learning={
            "total_rows": 4,
            "avg_fwd_15m_return": -0.012,
            "avg_fwd_30m_return": -0.018,
            "top_reason_codes": {"ai_label_not_approved": 2},
        },
        near_miss_learning={
            "total_rows": 3,
            "avg_near_miss_score": 0.72,
            "avg_fwd_15m_return": -0.01,
            "avg_fwd_30m_return": -0.015,
            "top_reasons": {"low_relative_volume_for_time_of_day": 2},
            "uw_bullish_late_after_breakout_review": {
                "total_rows": 2,
                "avg_near_miss_score": 0.85,
                "avg_fwd_15m_return": -0.0015,
                "avg_fwd_30m_return": 0.0015,
                "top_symbols": {"TSLA": 1, "QQQ": 1},
            },
        },
    )
    snapshot["recommendations"] = ["Keep logging exit telemetry."]

    report = format_feedback_report(snapshot, [])

    assert "Option Attribution:" in report
    assert "Freshness Path Performance:" in report
    assert "Path core_intraday_structure_override" in report
    assert "Override vs ordinary:" in report
    assert "Trade Funnel:" in report
    assert "Exit Quality:" in report
    assert "Hard Blocks:" in report
    assert "Rejected Candidate Learning:" in report
    assert "Near Miss Learning:" in report
    assert "UW Freshness Review:" in report
    assert "Liquid bullish UW primary blocked as late_after_breakout: 2" in report


def test_build_recommendations_uses_snapshot_patterns():
    snapshot = build_feedback_snapshot(
        trades=[{"status": "closed", "actual_pnl": -10.0, "ticker": "XOM", "regime": "high_vol"}],
        order_attempts=[
            {"status": "cancelled", "reason": "fill timeout", "ticker": "XOM"},
            {"status": "cancelled", "reason": "fill timeout", "ticker": "XOM"},
            {"status": "cancelled", "reason": "fill timeout", "ticker": "XOM"},
        ],
        scan_cycles=[],
        daily_state={"realized_pnl": -10.0, "unrealized_pnl": 0.0},
        service_errors=[{"severity": "ERROR"}],
        open_positions=[],
    )
    anomalies = detect_anomalies(snapshot)

    recs = build_recommendations(snapshot, anomalies)

    assert any("fill timeouts" in r for r in recs)
    assert any("execution telemetry" in r or "regime and ticker breakdown" in r for r in recs)


class _FakeQueries:
    async def get_recent_trades(self, days: int = 7):
        return [{"status": "closed", "actual_pnl": 30.0}]

    async def get_recent_order_attempts(self, days: int = 7):
        return [{"status": "filled", "reason": None}]

    async def get_recent_scan_cycles(self, days: int = 7):
        return [
            {
                "trade_mode": "options",
                "priced_count": 4,
                "ai_approved_count": 1,
                "trades_executed_count": 1,
            }
        ]

    async def get_latest_daily_state(self):
        return {"realized_pnl": 30.0, "unrealized_pnl": 0.0}

    async def get_recent_service_errors(self, days: int = 7):
        return []

    async def get_open_positions_snapshot(self):
        return []


@pytest.mark.asyncio
async def test_trade_feedback_service_builds_report_from_query_layer():
    service = TradeFeedbackService(queries=_FakeQueries())

    report = await service.build_report(days=3)

    assert "Trade Feedback Summary" in report
    assert "Realized P&L: $30.00" in report
    assert "Recommendations:" in report


@pytest.mark.asyncio
async def test_trade_feedback_service_export_includes_recommendations():
    service = TradeFeedbackService(queries=_FakeQueries())

    exported = await service.export(days=3)

    assert "snapshot" in exported
    assert "anomalies" in exported
    assert "recommendations" in exported
    assert exported["snapshot"]["recommendations"] == exported["recommendations"]


@pytest.mark.asyncio
async def test_trade_feedback_service_save_snapshot_uses_persistence(monkeypatch):
    service = TradeFeedbackService(queries=_FakeQueries())
    captured = {}

    async def fake_save_snapshot(**kwargs):
        captured.update(kwargs)
        return 77

    monkeypatch.setattr(service.persistence, "save_snapshot", fake_save_snapshot)

    snapshot_id = await service.save_snapshot(days=5)

    assert snapshot_id == 77
    assert captured["lookback_days"] == 5
    assert "snapshot" in captured
    assert "recommendations" in captured


def test_feedback_persistence_json_default_handles_decimal_and_datetime():
    assert _json_default(Decimal("2.34")) == 2.34
    assert _json_default(datetime(2026, 3, 19, tzinfo=UTC)) == "2026-03-19T00:00:00+00:00"
