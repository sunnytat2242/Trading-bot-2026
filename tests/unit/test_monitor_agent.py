import pytest

from scripts.monitor_agent import MonitorAgent, parse_log_event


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

        async def get_system_health(self):
            return {"service_status": "ready", "recent_errors_1h": 0}

        async def get_latest_scan_cycle(self):
            return {
                "scanner_count": 10,
                "gate_pass_count": 3,
                "ai_approved_count": 1,
                "trades_executed_count": 1,
            }

    agent = MonitorAgent()
    agent.queries = StubQueries()

    summary = await agent.build_summary()

    assert "Open positions: 1" in summary
