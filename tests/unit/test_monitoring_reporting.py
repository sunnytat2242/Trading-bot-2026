from datetime import datetime

from monitoring.reporting import (
    ScanSummaryView,
    format_operator_snapshot,
    render_position_heartbeat,
    render_scan_summary,
    render_shutdown_message,
    render_startup_message,
)
from monitoring.service_health import AccountSnapshot, OperatorSnapshot, PositionSnapshot


def _snapshot() -> OperatorSnapshot:
    snap = OperatorSnapshot(
        service_name="run_paper",
        service_status="ready",
        service_pid=1234,
        market_label="Market CLOSED",
        next_open_label="Thursday 08:30 ET",
        db_ok=True,
        pool_size=10,
        pool_free=8,
        recent_errors_1h=0,
        mode="paper",
        broker="alpaca",
        trade_mode="options",
        account=AccountSnapshot(
            equity=100000.0,
            buying_power=99500.0,
            realized_pnl=250.0,
            unrealized_pnl=-40.0,
        ),
        positions=[
            PositionSnapshot(
                symbol="PFE",
                qty="3",
                avg_entry_price=1.25,
                current_price=1.45,
                unrealized_pl=60.0,
                unrealized_plpc=0.16,
            )
        ],
        details={
            "startup_reconciliation": {
                "matched_count": 2,
                "broker_only_count": 1,
                "db_only_count": 0,
                "qty_mismatch_count": 0,
                "repair_actions_count": 1,
            }
        },
    )
    return snap


def test_operator_snapshot_includes_reconciliation_summary():
    text = format_operator_snapshot(_snapshot())
    assert "Startup Reconciliation" in text
    assert "matched=2" in text
    assert "broker_only=1" in text
    assert "Open Positions (1)" in text


def test_startup_and_shutdown_rendering():
    snap = _snapshot()
    now_et = datetime(2026, 3, 19, 8, 15)
    startup = render_startup_message(snap, now_et)
    shutdown = render_shutdown_message(snap, now_et)
    assert "Trading Bot Started" in startup
    assert "alpaca/options" in startup
    assert "ready (pid 1234)" in startup
    assert "Trading Bot Shutting Down" in shutdown
    assert "Restart the bot before next market open" in shutdown


def test_scan_summary_rendering():
    now_et = datetime(2026, 3, 19, 9, 45)
    text = render_scan_summary(
        ScanSummaryView(
            scanner_count=91,
            merged_count=135,
            minervini_passed=46,
            gate_passed=[{"ticker": "PFE", "summary": "long setup"}],
            gate_blocked=[{"ticker": "NVDA", "summary": "already open"}],
            ai_approved=[{"ticker": "PFE", "conviction": 62, "recommendation": "buy"}],
            ai_rejected=[{"ticker": "BAC", "reason": "35% conviction < 50% threshold"}],
            macro_blocked=[{"ticker": "PFE", "reason": "FOMC meeting day"}],
            trades_allocated=0,
            ai_evaluated=2,
            ai_timeouts=1,
            last_ai_approval_at=datetime(2026, 3, 19, 9, 42),
            ai_cycle_history=({"evaluated": 2, "timeouts": 1, "approved": 1},),
            positions_summary="Account block here",
        ),
        now_et,
    )
    assert "Scan Update" in text
    assert "AI Health: DEGRADED" in text
    assert "Passed Gate" in text
    assert "AI Approved" in text
    assert "Why Not Trading" in text
    assert "Account block here" in text


def test_position_heartbeat_rendering():
    snap = _snapshot()
    now_et = datetime(2026, 3, 19, 10, 0)
    text = render_position_heartbeat(snap, now_et)
    assert "Position Heartbeat" in text
    assert "PFE" in text
    assert "Day P&amp;L" in text
