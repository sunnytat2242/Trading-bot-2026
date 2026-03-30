from datetime import datetime

from monitoring.reporting import (
    ScanSummaryView,
    format_operator_snapshot,
    render_open_positions_block,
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
            source_bucket_counts={
                "top_perc_gain": 20,
                "hot_by_volume": 30,
                "db_watchlist": 18,
            },
            db_backed_count=55,
            priced_count=50,
            ready_count=32,
            warming_count=15,
            unavailable_count=3,
            minervini_passed=46,
            minervini_ambiguous_count=14,
            freshness_enabled=True,
            freshness_passed_count=31,
            freshness_blocked_count=15,
            freshness_block_reasons={
                "late_after_breakdown": 12,
                "stale CALL": 2,
                "first-bar block": 1,
            },
            ai_queue_count=5,
            ai_queue_cap=8,
            ai_deferred_count=3,
            top_candidates_count=8,
            enriched_count=5,
            signals_built_count=5,
            gate_passed=[
                {
                    "ticker": "PFE",
                    "direction": "LONG",
                    "setup": "Stage 2",
                    "rr_ratio": "(63.7:1)",
                },
                {
                    "ticker": "MU",
                    "direction": "LONG",
                    "setup": "Stage 2",
                    "rr_ratio": "(2493.0:1)",
                },
            ],
            gate_blocked=[{"ticker": "NVDA", "summary": "already open"}],
            ai_approved=[
                {
                    "ticker": "PFE",
                    "direction": "LONG",
                    "conviction": 62,
                    "recommendation": "buy",
                    "key_risk": "earnings volatility",
                }
            ],
            ai_rejected=[
                {
                    "ticker": "BAC",
                    "direction": "SHORT",
                    "conviction": 35,
                    "recommendation": "avoid",
                    "reason": "35% conviction < 50% threshold",
                    "key_risk": "weak follow-through",
                }
            ],
            macro_blocked=[{"ticker": "PFE", "reason": "FOMC meeting day"}],
            trades_allocated=0,
            ai_evaluated=2,
            ai_timeouts=1,
            scan_duration_ms=1842,
            last_ai_approval_at=datetime(2026, 3, 19, 9, 42),
            ai_cycle_history=({"evaluated": 2, "timeouts": 1, "approved": 1},),
            positions_summary="Account block here",
        ),
        now_et,
    )
    assert "Scan Update" in text
    assert "AI Health: DEGRADED" in text
    assert "Candidates: 91 from scanner, 135 after universe merge" in text
    assert "Sources: top_perc_gain=20, hot_by_volume=30, db_watchlist=18" in text
    assert "Funnel: 55 known instruments, 50 priced, 32 ready, 15 warming, 3 unavailable" in text
    assert (
        "Post-template: 46 Minervini-clear, 14 ambiguous, 31 passed freshness, "
        "15 blocked freshness, 5/8 queued for AI, 3 deferred, 5 enriched, 5 signals built" in text
    )
    assert "Freshness blockers: late_after_breakdown=12, stale CALL=2, first-bar block=1" in text
    assert "Rules Check: 2 passed gate / 1 blocked" in text
    assert "Timing: 1842 ms" in text
    assert "Awaiting AI Review" in text
    assert "MU | LONG | Stage 2 | R/R 2493.0:1" in text
    assert "AI Trade Ideas" in text
    assert "PFE | LONG | 62% buy | watch: earnings volatility" in text
    assert "AI Passed On" in text
    assert "BAC | SHORT | 35% avoid | 35% conviction < 50% threshold" in text
    assert "Why Not Trading" in text
    assert "Account block here" in text


def test_position_heartbeat_rendering():
    snap = _snapshot()
    now_et = datetime(2026, 3, 19, 10, 0)
    text = render_position_heartbeat(snap, now_et)
    assert "Position Heartbeat" in text
    assert "PFE" in text
    assert "Day P&amp;L" in text


def test_render_open_positions_block_includes_resolution_status():
    text = render_open_positions_block(
        [
            {
                "ticker": "MSFT",
                "option_type": "put",
                "strike": 390.0,
                "direction": "long",
                "contracts": 1,
                "entry_price": 5.50,
                "resolution_status": "matched",
            },
            {
                "ticker": "XOM",
                "option_type": "call",
                "strike": 160.0,
                "direction": "long",
                "contracts": 4,
                "entry_price": 2.18,
                "resolution_status": "quantity_mismatch",
                "broker_qty": 4,
                "db_qty": 2,
            },
        ]
    )
    assert "Open Positions (2)" in text
    assert "MSFT P $390 L 1x @ $5.50 [matched]" in text
    assert "XOM C $160 L 4x @ $2.18 [quantity_mismatch] broker=4 db=2" in text
