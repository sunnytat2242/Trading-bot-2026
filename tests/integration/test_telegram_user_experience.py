from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from core.events import EventType, event_bus
from monitoring.reporting import render_position_heartbeat
from monitoring.service_health import AccountSnapshot, OperatorSnapshot, PositionSnapshot
from monitoring.telegram_alerts import TelegramAlerter


def _snapshot(*, positions: bool) -> OperatorSnapshot:
    return OperatorSnapshot(
        service_name="run_paper",
        service_status="running",
        service_pid=12345,
        market_label="Market OPEN",
        next_open_label=None,
        db_ok=True,
        pool_size=5,
        pool_free=4,
        recent_errors_1h=0,
        mode="paper",
        broker="alpaca",
        trade_mode="options",
        account=AccountSnapshot(
            equity=50_000.0,
            buying_power=80_000.0,
            realized_pnl=125.0,
            unrealized_pnl=75.0,
        ),
        positions=[
            PositionSnapshot(
                symbol="AAPL240419C200",
                qty="1",
                avg_entry_price=2.15,
                current_price=2.65,
                unrealized_pl=50.0,
                unrealized_plpc=0.2326,
            )
        ] if positions else [],
        details={"startup_reconciliation": {"matched_count": 1}},
    )


async def _run_single_position_heartbeat(alerter: TelegramAlerter) -> None:
    sleep_mock = AsyncMock(side_effect=[None, asyncio.CancelledError()])
    with (
        patch("monitoring.telegram_alerts.asyncio.sleep", sleep_mock),
        patch("monitoring.telegram_alerts.market_clock.is_market_open", return_value=True),
    ):
        await alerter._position_heartbeat_loop()


def _message_titles(sent_messages: list[dict[str, str]]) -> list[str]:
    titles: list[str] = []
    for message in sent_messages:
        text = message["text"]
        first_line = text.splitlines()[0].strip()
        titles.append(first_line.replace("<b>", "").replace("</b>", ""))
    return titles


import asyncio


@pytest.mark.asyncio
async def test_mocked_session_emits_operator_visible_telegram_flow(mock_telegram_bot):
    alerter = TelegramAlerter()
    alerter._bot = mock_telegram_bot
    alerter._chat_id = "test_chat"
    alerter._enabled = True
    alerter._running = True

    startup_snapshot = _snapshot(positions=False)
    heartbeat_snapshot = _snapshot(positions=True)
    shutdown_snapshot = _snapshot(positions=False)

    event_bus.clear_all()
    event_bus.subscribe(EventType.REGIME_CHANGED, alerter._on_regime_changed)
    event_bus.subscribe(EventType.ORDER_PLACED, alerter._on_order_placed)
    event_bus.subscribe(EventType.FILL_RECEIVED, alerter._on_fill_received)

    try:
        with (
            patch(
                "monitoring.telegram_alerts.monitoring_state.build_operator_snapshot",
                new=AsyncMock(side_effect=[startup_snapshot, heartbeat_snapshot, shutdown_snapshot]),
            ),
            patch.object(
                alerter,
                "_build_positions_summary",
                new=AsyncMock(return_value="<b>Open Positions:</b>\n  - AAPL240419C200"),
            ),
        ):
            await alerter.send_startup_message()

            await event_bus.publish(
                EventType.REGIME_CHANGED,
                {"old_regime": "neutral", "new_regime": "bullish"},
            )

            await alerter.send_scan_summary(
                scanner_count=12,
                merged_count=8,
                minervini_passed=0,
                approval_mode="mechanical_options",
                gate_passed=[{"ticker": "AAPL", "direction": "call", "setup": "breakout"}],
                gate_blocked=[{"ticker": "TSLA", "reason": "spread_too_wide"}],
                ai_approved=[{"ticker": "AAPL", "direction": "call", "setup": "breakout"}],
                ai_rejected=[{"ticker": "TSLA", "reason": "spread_too_wide"}],
                macro_blocked=[],
                trades_allocated=1,
                source_bucket_counts={"watchlist": 8, "scanner": 4},
                db_backed_count=8,
                priced_count=8,
                ready_count=3,
                warming_count=1,
                unavailable_count=0,
                ai_queue_count=1,
                ai_queue_cap=5,
                ai_deferred_count=0,
                top_candidates_count=1,
                enriched_count=3,
                signals_built_count=3,
                ai_evaluated=0,
                ai_timeouts=0,
                scan_duration_ms=842,
            )

            await event_bus.publish(
                EventType.ORDER_PLACED,
                {
                    "ticker": "AAPL240419C200",
                    "direction": "buy to open",
                    "contracts": 1,
                    "order_type": "limit",
                    "limit_price": 2.15,
                    "order_id": "order-123",
                },
            )

            fill = SimpleNamespace(
                contract=SimpleNamespace(
                    localSymbol="AAPL240419C200",
                    symbol="AAPL",
                    strike=200.0,
                    right="C",
                    lastTradeDateOrContractMonth="20260419",
                ),
                execution=SimpleNamespace(side="BOT", shares=1, price=2.15),
            )
            trade = SimpleNamespace(order=SimpleNamespace(permId=987654))
            await event_bus.publish(EventType.FILL_RECEIVED, {"fill": fill, "trade": trade})

            await _run_single_position_heartbeat(alerter)

            await alerter.send_shutdown_message()
    finally:
        event_bus.clear_all()

    titles = _message_titles(mock_telegram_bot.sent_messages)
    assert titles == [
        "Trading Bot Started",
        "Market Regime Changed",
        "Scan Update",
        "Order Placed",
        "Trade Executed",
        "Position Heartbeat",
        "Trading Bot Shutting Down",
    ]

    for message in mock_telegram_bot.sent_messages:
        assert message["chat_id"] == "test_chat"

    assert "alpaca/options" in mock_telegram_bot.sent_messages[0]["text"]
    assert "To: bullish" in mock_telegram_bot.sent_messages[1]["text"]
    assert "Trades allocated: 1" in mock_telegram_bot.sent_messages[2]["text"]
    assert "BUY TO OPEN AAPL240419C200" in mock_telegram_bot.sent_messages[3]["text"]
    assert "BOUGHT: AAPL $200 C 20260419" in mock_telegram_bot.sent_messages[4]["text"]
    assert "Open Positions (1)" in mock_telegram_bot.sent_messages[5]["text"]
    assert "Restart the bot before next market open" in mock_telegram_bot.sent_messages[6]["text"]
