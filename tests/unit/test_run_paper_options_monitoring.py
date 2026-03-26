from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest


@pytest.mark.asyncio
async def test_options_monitor_exits_position_on_take_profit_signal():
    import scripts.run_paper as rp
    from data.brokers.base import BrokerSnapshot, OptionContract, OptionSnapshot

    original_trade_mode = rp.settings.trade_mode
    rp.settings.trade_mode = "options"
    try:
        runtime_report = SimpleNamespace(
            items=[],
            repair_actions_count=0,
            summary=lambda: {
                "matched_count": 0,
                "broker_only_count": 0,
                "db_only_count": 0,
                "qty_mismatch_count": 0,
                "repair_actions_count": 0,
                "unsupported_count": 0,
            },
        )
        open_trade = {
            "trade_id": 11,
            "ticker": "NVDA",
            "direction": "long",
            "contracts": 1,
            "entry_price": 2.0,
            "option_type": "call",
            "strike": 120.0,
            "expiry": date.today() + timedelta(days=10),
            "entry_time": datetime.now(UTC) - timedelta(days=1),
            "dte": 10,
            "is_reversal_trade": False,
        }

        with (
            patch.object(rp, "_ensure_db_ready", AsyncMock(return_value=True)),
            patch.object(rp.execution_broker, "get_positions", AsyncMock(return_value=[])),
            patch.object(
                rp.startup_reconciliation_service,
                "reconcile_runtime_positions",
                AsyncMock(return_value=runtime_report),
            ),
            patch.object(rp.db, "fetch", AsyncMock(return_value=[open_trade])),
            patch.object(
                rp.execution_broker,
                "get_snapshots",
                AsyncMock(
                    return_value={
                        "NVDA": BrokerSnapshot(
                            symbol="NVDA",
                            last=125.0,
                            bid=124.9,
                            ask=125.1,
                            volume=2_000_000,
                            spread=0.2,
                            source="alpaca",
                        )
                    }
                ),
            ),
            patch.object(
                rp.execution_broker,
                "get_option_chain",
                AsyncMock(
                    return_value=[
                        OptionSnapshot(
                            contract=OptionContract(
                                underlying="NVDA",
                                contract_id="NVDA260417C00120000",
                                expiry=open_trade["expiry"],
                                strike=120.0,
                                right="C",
                            ),
                            bid=4.0,
                            ask=4.2,  # mid=4.1 → 105% gain vs entry 2.0 → triggers TP=100%
                            volume=500,
                            open_interest=1000,
                            delta=0.4,
                        )
                    ]
                ),
            ),
            patch.object(
                rp.execution_broker,
                "get_bars",
                AsyncMock(
                    return_value=[
                        SimpleNamespace(
                            close=100.0 + i,
                            timestamp=datetime.now(UTC)
                            - timedelta(hours=12)
                            + timedelta(minutes=15 * i),
                        )
                        for i in range(25)
                    ]
                ),
            ),
            patch.object(rp, "_exit_trade", AsyncMock(return_value=True)) as mock_exit,
        ):
            await rp._monitor_open_positions()
    finally:
        rp.settings.trade_mode = original_trade_mode

    mock_exit.assert_awaited_once_with(11, 1, "take_profit", is_partial=False)


@pytest.mark.asyncio
async def test_options_monitor_exits_position_on_trend_reversal():
    import scripts.run_paper as rp
    from data.brokers.base import BrokerSnapshot, OptionContract, OptionSnapshot

    original_trade_mode = rp.settings.trade_mode
    rp.settings.trade_mode = "options"
    try:
        runtime_report = SimpleNamespace(
            items=[],
            repair_actions_count=0,
            summary=lambda: {
                "matched_count": 0,
                "broker_only_count": 0,
                "db_only_count": 0,
                "qty_mismatch_count": 0,
                "repair_actions_count": 0,
                "unsupported_count": 0,
            },
        )
        open_trade = {
            "trade_id": 21,
            "ticker": "AAPL",
            "direction": "long",
            "contracts": 1,
            "entry_price": 2.0,
            "option_type": "call",
            "strike": 200.0,
            "expiry": date.today() + timedelta(days=20),
            "entry_time": datetime.now(UTC) - timedelta(days=1),
            "dte": 20,
            "is_reversal_trade": False,
        }

        base = datetime.now(UTC) - timedelta(hours=12)
        reversal_bars = [
            SimpleNamespace(close=110.0 + (i * 0.1), timestamp=base + timedelta(minutes=15 * i))
            for i in range(22)
        ] + [
            SimpleNamespace(close=100.0, timestamp=base + timedelta(minutes=15 * 22)),
            SimpleNamespace(close=99.0, timestamp=base + timedelta(minutes=15 * 23)),
        ]

        with (
            patch.object(rp, "_ensure_db_ready", AsyncMock(return_value=True)),
            patch.object(rp.execution_broker, "get_positions", AsyncMock(return_value=[])),
            patch.object(
                rp.startup_reconciliation_service,
                "reconcile_runtime_positions",
                AsyncMock(return_value=runtime_report),
            ),
            patch.object(rp.db, "fetch", AsyncMock(return_value=[open_trade])),
            patch.object(
                rp.execution_broker,
                "get_snapshots",
                AsyncMock(
                    return_value={
                        "AAPL": BrokerSnapshot(
                            symbol="AAPL",
                            last=198.0,
                            bid=197.9,
                            ask=198.1,
                            volume=2_000_000,
                            spread=0.2,
                            source="alpaca",
                        )
                    }
                ),
            ),
            patch.object(
                rp.execution_broker,
                "get_option_chain",
                AsyncMock(
                    return_value=[
                        OptionSnapshot(
                            contract=OptionContract(
                                underlying="AAPL",
                                contract_id="AAPL260417C00200000",
                                expiry=open_trade["expiry"],
                                strike=200.0,
                                right="C",
                            ),
                            bid=1.8,
                            ask=1.9,
                            volume=500,
                            open_interest=1000,
                            delta=0.4,
                        )
                    ]
                ),
            ),
            patch.object(rp.execution_broker, "get_bars", AsyncMock(return_value=reversal_bars)),
            patch.object(rp, "_exit_trade", AsyncMock(return_value=True)) as mock_exit,
        ):
            await rp._monitor_open_positions()
    finally:
        rp.settings.trade_mode = original_trade_mode

    mock_exit.assert_awaited_once_with(21, 1, "trend_reversal", is_partial=False)
