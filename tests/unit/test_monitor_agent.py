from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from scripts.monitor_agent import (
    MonitorAgent,
    acquire_instance_lock,
    parse_log_event,
    release_instance_lock,
)


def test_parse_trade_rejected_json():
    line = '2026-03-18 09:40:00 [INFO] strategy.signal_gate: {"event": "trade_rejected", "ticker": "AAPL", "gate": "pdt_caution", "failing_value": "confidence 70% < 80%", "timestamp": "2026-03-18T14:40:00Z"}'
    event = parse_log_event(line)
    assert event is not None
    assert event.kind == "skipped"
    assert event.ticker == "AAPL"
    assert event.reason == "pdt_caution"


def test_parse_recorded_stock_trade():
    line = "2026-03-18 09:45:00 [INFO] execution.order_manager: Recorded stock trade: trade_id=42 AAPL 10sh"
    event = parse_log_event(line)
    assert event is not None
    assert event.kind == "traded"
    assert event.reason == "entry_recorded"


def test_parse_stop_trigger():
    line = "2026-03-18 10:12:00 [WARNING] scripts.run_paper: [monitor] STOP triggered: trade_id=42 AAPL reason=atr"
    event = parse_log_event(line)
    assert event is not None
    assert event.kind == "exited"
    assert event.ticker == "AAPL"
    assert event.reason == "atr"


def test_parse_earnings_exit():
    line = "2026-03-18 15:55:00 [WARNING] scripts.run_paper: [monitor] EARNINGS PROXIMITY: NVDA trade_id=99 earnings in 1d (threshold=1d) — forcing exit"
    event = parse_log_event(line)
    assert event is not None
    assert event.kind == "exited"
    assert event.ticker == "NVDA"
    assert event.reason == "earnings_proximity"


def test_parse_unrelated_line_returns_none():
    assert parse_log_event("just a harmless line") is None


@pytest.mark.asyncio
async def test_build_summary_uses_authoritative_open_position_count():
    class StubQueries:
        async def get_daily_summary(self):
            return {"trade_count": 1, "realized_pnl": 25.0}

        async def get_open_position_count(self):
            return 1

        async def get_system_health(self, service_name="run_paper"):
            return {"service_status": "ready", "recent_errors_1h": 0}

        async def get_latest_scan_cycle(self):
            return {
                "scanner_count": 10,
                "gate_pass_count": 3,
                "ai_approved_count": 1,
                "trades_executed_count": 1,
            }

        async def get_latest_service_heartbeat(self, service_name):
            return None

        async def get_index_engine_summary(self):
            return {
                "closed_trades": 0,
                "winners": 0,
                "win_rate": 0.0,
                "realized_pnl": 0.0,
                "avg_pnl": 0.0,
                "best_pnl": 0.0,
                "worst_pnl": 0.0,
                "open_count": 0,
                "open_positions": [],
                "risk_events": [],
                "candidates_built": 1,
                "candidates_approved": 1,
            }

    agent = MonitorAgent()
    agent.queries = StubQueries()

    summary = await agent.build_summary()

    assert "Open positions: 1" in summary
    assert "Index reaction:" in summary


@pytest.mark.asyncio
async def test_check_service_health_alerts_on_index_gamma_expiry(monkeypatch):
    import scripts.monitor_agent as monitor_agent

    class StubQueries:
        async def get_latest_service_heartbeat(self, service_name):
            if service_name == "run_paper":
                return {
                    "status": "running",
                    "heartbeat_at": datetime(2026, 3, 27, 10, 0, tzinfo=ZoneInfo("US/Eastern")),
                    "details": {},
                }
            return {
                "status": "degraded",
                "heartbeat_at": datetime(2026, 3, 27, 10, 0, tzinfo=ZoneInfo("US/Eastern")),
                "details": {"gamma_snapshot_expired": True},
            }

    agent = MonitorAgent()
    agent.queries = StubQueries()
    agent._send_message = AsyncMock()
    original_allow_without_gamma = monitor_agent.settings.index_reaction.allow_trading_without_gamma
    monitor_agent.settings.index_reaction.allow_trading_without_gamma = False

    now_et = datetime(2026, 3, 27, 10, 1, tzinfo=ZoneInfo("US/Eastern"))
    monkeypatch.setattr(monitor_agent.market_clock, "now_et", lambda: now_et)
    monkeypatch.setattr(monitor_agent.market_clock, "is_market_open", lambda now=None: True)

    try:
        await agent._check_service_health()
    finally:
        monitor_agent.settings.index_reaction.allow_trading_without_gamma = (
            original_allow_without_gamma
        )

    agent._send_message.assert_awaited_once()
    sent_text = agent._send_message.await_args.args[0]
    assert "Index reaction" in sent_text
    assert "gamma snapshot expired" in sent_text


@pytest.mark.asyncio
async def test_after_hours_summary_is_suppressed_until_next_open(monkeypatch):
    import scripts.monitor_agent as monitor_agent

    agent = MonitorAgent()
    agent._send_message = AsyncMock()
    agent.build_summary = AsyncMock(return_value="summary")

    now_et = datetime(2026, 3, 27, 18, 15, tzinfo=ZoneInfo("US/Eastern"))
    next_open = datetime(2026, 3, 30, 9, 30, tzinfo=ZoneInfo("US/Eastern"))
    monkeypatch.setattr(monitor_agent.market_clock, "now_et", lambda: now_et)
    monkeypatch.setattr(monitor_agent.market_clock, "is_market_open", lambda now=None: False)
    monkeypatch.setattr(monitor_agent.market_clock, "next_market_open", lambda now=None: next_open)

    deadline = await agent._maybe_emit_summary(100.0, 3600)

    agent._send_message.assert_not_awaited()
    agent.build_summary.assert_not_awaited()
    assert deadline == pytest.approx(100.0 + (next_open - now_et).total_seconds())


@pytest.mark.asyncio
async def test_once_mode_still_emits_summary_after_hours(monkeypatch):
    import scripts.monitor_agent as monitor_agent

    agent = MonitorAgent()
    agent._send_message = AsyncMock()
    agent.build_summary = AsyncMock(return_value="summary")

    now_et = datetime(2026, 3, 27, 18, 15, tzinfo=ZoneInfo("US/Eastern"))
    monkeypatch.setattr(monitor_agent.market_clock, "now_et", lambda: now_et)
    monkeypatch.setattr(monitor_agent.market_clock, "is_market_open", lambda now=None: False)

    deadline = await agent._maybe_emit_summary(100.0, 3600, once=True)

    agent.build_summary.assert_awaited_once()
    agent._send_message.assert_awaited_once_with("summary")
    assert deadline == 3700.0


def test_monitor_agent_single_instance_lock(tmp_path: Path):
    lock_path = tmp_path / "monitor_agent.lock"

    first = acquire_instance_lock(lock_path)
    second = acquire_instance_lock(lock_path)

    assert first is not None
    assert second is None

    release_instance_lock(first)

    third = acquire_instance_lock(lock_path)
    assert third is not None
    release_instance_lock(third)
