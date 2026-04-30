from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest


def _reset_monitor_state(rp) -> None:
    rp._profit_targets_hit.clear()
    rp._premium_quote_miss_counts.clear()
    rp._runner_peak_pnl_pct.clear()


@pytest.mark.asyncio
async def test_options_monitor_exits_position_on_take_profit_signal():
    import scripts.run_paper as rp
    from data.brokers.base import BrokerSnapshot, OptionContract, OptionSnapshot

    original_trade_mode = rp.settings.trade_mode
    rp.settings.trade_mode = "options"
    _reset_monitor_state(rp)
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
        _reset_monitor_state(rp)
        rp.settings.trade_mode = original_trade_mode

    mock_exit.assert_awaited_once_with(11, 1, "take_profit", is_partial=False)


@pytest.mark.asyncio
async def test_options_monitor_exits_position_on_trend_reversal():
    import scripts.run_paper as rp
    from data.brokers.base import BrokerSnapshot, OptionContract, OptionSnapshot

    original_trade_mode = rp.settings.trade_mode
    rp.settings.trade_mode = "options"
    _reset_monitor_state(rp)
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
        _reset_monitor_state(rp)
        rp.settings.trade_mode = original_trade_mode

    mock_exit.assert_awaited_once_with(21, 1, "trend_reversal", is_partial=False)


@pytest.mark.asyncio
async def test_options_monitor_uses_profit_protection_reason_for_profitable_trend_reversal():
    import scripts.run_paper as rp
    from data.brokers.base import BrokerSnapshot, OptionContract, OptionSnapshot

    original_trade_mode = rp.settings.trade_mode
    rp.settings.trade_mode = "options"
    _reset_monitor_state(rp)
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
            "trade_id": 22,
            "ticker": "AAPL",
            "direction": "long",
            "contracts": 1,
            "entry_price": 2.0,
            "option_type": "call",
            "strike": 200.0,
            "expiry": date.today() + timedelta(days=20),
            "entry_time": datetime.now(UTC) - timedelta(hours=2),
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
                            bid=2.28,
                            ask=2.32,  # mid=2.30 -> +15% vs entry 2.0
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
        _reset_monitor_state(rp)
        rp.settings.trade_mode = original_trade_mode

    mock_exit.assert_awaited_once_with(22, 1, "profit_protect_trend_reversal", is_partial=False)


@pytest.mark.asyncio
async def test_options_monitor_exits_fragile_breakout_when_prior_level_fails():
    import scripts.run_paper as rp
    from data.brokers.base import BrokerSnapshot, OptionContract, OptionSnapshot

    original_trade_mode = rp.settings.trade_mode
    rp.settings.trade_mode = "options"
    _reset_monitor_state(rp)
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
            "trade_id": 41,
            "ticker": "GE",
            "direction": "long",
            "contracts": 1,
            "entry_price": 2.0,
            "option_type": "call",
            "strike": 100.0,
            "expiry": date.today() + timedelta(days=20),
            "entry_time": datetime.now(UTC) - timedelta(days=1),
            "dte": 20,
            "is_reversal_trade": False,
            "fingerprint": {
                "setup_type": "impulse",
                "entry_lane": "fresh_breakout",
                "prior_level": 100.0,
                "first_bar_exception_used": True,
            },
        }

        base = datetime.now(UTC) - timedelta(hours=12)
        # chg-2026-04-30: 2-bar confirm + 60bp buffer (failure_level = 99.40 for prior=100).
        # Use near-threshold closes (99.39 / 99.38) to catch any `<` vs `<=` regression.
        weak_breakout_bars = [
            SimpleNamespace(close=100.4, timestamp=base + timedelta(minutes=15 * i))
            for i in range(22)
        ] + [
            SimpleNamespace(close=99.39, timestamp=base + timedelta(minutes=15 * 22)),
            SimpleNamespace(close=99.38, timestamp=base + timedelta(minutes=15 * 23)),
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
                        "GE": BrokerSnapshot(
                            symbol="GE",
                            last=99.3,
                            bid=99.2,
                            ask=99.4,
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
                                underlying="GE",
                                contract_id="GE260515C00100000",
                                expiry=open_trade["expiry"],
                                strike=100.0,
                                right="C",
                            ),
                            bid=1.85,
                            ask=1.95,
                            volume=500,
                            open_interest=1000,
                            delta=0.4,
                        )
                    ]
                ),
            ),
            patch.object(
                rp.execution_broker, "get_bars", AsyncMock(return_value=weak_breakout_bars)
            ),
            patch.object(rp, "_exit_trade", AsyncMock(return_value=True)) as mock_exit,
        ):
            await rp._monitor_open_positions()
    finally:
        _reset_monitor_state(rp)
        rp.settings.trade_mode = original_trade_mode

    mock_exit.assert_awaited_once_with(41, 1, "thesis_failed_breakout", is_partial=False)


@pytest.mark.asyncio
async def test_options_monitor_takes_first_profit_trim_earlier_for_fresh_trade():
    import scripts.run_paper as rp
    from data.brokers.base import BrokerSnapshot, OptionContract, OptionSnapshot

    original_trade_mode = rp.settings.trade_mode
    rp.settings.trade_mode = "options"
    _reset_monitor_state(rp)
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
            "trade_id": 30,
            "ticker": "AMD",
            "direction": "long",
            "contracts": 4,
            "entry_price": 2.0,
            "option_type": "call",
            "strike": 170.0,
            "expiry": date.today() + timedelta(days=18),
            "entry_time": datetime.now(UTC) - timedelta(hours=2),
            "dte": 18,
            "is_reversal_trade": False,
            "exited_contracts": 0,
            "original_contracts": 4,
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
                        "AMD": BrokerSnapshot(
                            symbol="AMD",
                            last=172.0,
                            bid=171.9,
                            ask=172.1,
                            volume=1_500_000,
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
                                underlying="AMD",
                                contract_id="AMD260417C00170000",
                                expiry=open_trade["expiry"],
                                strike=170.0,
                                right="C",
                            ),
                            bid=2.32,
                            ask=2.36,  # mid=2.34 -> +17% vs entry 2.0
                            volume=400,
                            open_interest=900,
                            delta=0.42,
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
                            close=160.0 + i,
                            timestamp=datetime.now(UTC)
                            - timedelta(hours=12)
                            + timedelta(minutes=15 * i),
                        )
                        for i in range(24)
                    ]
                ),
            ),
            patch.object(rp, "_exit_trade", AsyncMock(return_value=True)) as mock_exit,
        ):
            await rp._monitor_open_positions()
    finally:
        _reset_monitor_state(rp)
        rp.settings.trade_mode = original_trade_mode

    mock_exit.assert_awaited_once_with(30, 1, "profit_trim_1", is_partial=True)


@pytest.mark.asyncio
async def test_options_monitor_takes_first_profit_trim_for_multi_contract_winner():
    import scripts.run_paper as rp
    from data.brokers.base import BrokerSnapshot, OptionContract, OptionSnapshot

    original_trade_mode = rp.settings.trade_mode
    rp.settings.trade_mode = "options"
    _reset_monitor_state(rp)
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
            "trade_id": 31,
            "ticker": "AMD",
            "direction": "long",
            "contracts": 4,
            "entry_price": 2.0,
            "option_type": "call",
            "strike": 170.0,
            "expiry": date.today() + timedelta(days=18),
            "entry_time": datetime.now(UTC) - timedelta(days=2),
            "dte": 18,
            "is_reversal_trade": False,
            "exited_contracts": 0,
            "original_contracts": 4,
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
                        "AMD": BrokerSnapshot(
                            symbol="AMD",
                            last=172.0,
                            bid=171.9,
                            ask=172.1,
                            volume=1_500_000,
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
                                underlying="AMD",
                                contract_id="AMD260417C00170000",
                                expiry=open_trade["expiry"],
                                strike=170.0,
                                right="C",
                            ),
                            bid=2.65,
                            ask=2.75,  # mid=2.70 -> +35% vs entry 2.0
                            volume=400,
                            open_interest=900,
                            delta=0.42,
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
                            close=160.0 + i,
                            timestamp=datetime.now(UTC)
                            - timedelta(hours=12)
                            + timedelta(minutes=15 * i),
                        )
                        for i in range(24)
                    ]
                ),
            ),
            patch.object(rp, "_exit_trade", AsyncMock(return_value=True)) as mock_exit,
        ):
            await rp._monitor_open_positions()
    finally:
        _reset_monitor_state(rp)
        rp.settings.trade_mode = original_trade_mode

    mock_exit.assert_awaited_once_with(31, 1, "profit_trim_1", is_partial=True)


@pytest.mark.asyncio
async def test_options_monitor_exits_when_early_winner_fades_back_to_profit_floor():
    import scripts.run_paper as rp
    from data.brokers.base import BrokerSnapshot, OptionContract, OptionSnapshot

    original_trade_mode = rp.settings.trade_mode
    rp.settings.trade_mode = "options"
    _reset_monitor_state(rp)
    rp._runner_peak_pnl_pct[61] = 0.15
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
            "trade_id": 61,
            "ticker": "QQQ",
            "direction": "long",
            "contracts": 1,
            "entry_price": 2.0,
            "option_type": "call",
            "strike": 500.0,
            "expiry": date.today() + timedelta(days=18),
            "entry_time": datetime.now(UTC) - timedelta(days=1),
            "dte": 18,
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
                        "QQQ": BrokerSnapshot(
                            symbol="QQQ",
                            last=500.0,
                            bid=499.9,
                            ask=500.1,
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
                                underlying="QQQ",
                                contract_id="QQQ260417C00500000",
                                expiry=open_trade["expiry"],
                                strike=500.0,
                                right="C",
                            ),
                            bid=1.98,
                            ask=2.02,  # mid=2.00 -> back to flat after earlier +15% peak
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
                            close=495.0 + (i * 0.1),
                            timestamp=datetime.now(UTC)
                            - timedelta(hours=12)
                            + timedelta(minutes=15 * i),
                        )
                        for i in range(24)
                    ]
                ),
            ),
            patch.object(rp, "_exit_trade", AsyncMock(return_value=True)) as mock_exit,
        ):
            await rp._monitor_open_positions()
    finally:
        _reset_monitor_state(rp)
        rp.settings.trade_mode = original_trade_mode

    mock_exit.assert_awaited_once_with(61, 1, "profit_floor_breach", is_partial=False)


@pytest.mark.asyncio
async def test_options_monitor_restores_profit_floor_protection_after_restart():
    import scripts.run_paper as rp
    from data.brokers.base import BrokerSnapshot, OptionContract, OptionSnapshot

    original_trade_mode = rp.settings.trade_mode
    rp.settings.trade_mode = "options"
    _reset_monitor_state(rp)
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
            "trade_id": 62,
            "ticker": "QQQ",
            "direction": "long",
            "contracts": 1,
            "entry_price": 2.0,
            "option_type": "call",
            "strike": 500.0,
            "expiry": date.today() + timedelta(days=18),
            "entry_time": datetime.now(UTC) - timedelta(days=1),
            "dte": 18,
            "is_reversal_trade": False,
            "fingerprint": {
                "monitor_profit_state": {
                    "runner_peak_pnl_pct": 0.15,
                    "early_profit_armed": True,
                }
            },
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
                        "QQQ": BrokerSnapshot(
                            symbol="QQQ",
                            last=500.0,
                            bid=499.9,
                            ask=500.1,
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
                                underlying="QQQ",
                                contract_id="QQQ260417C00500000",
                                expiry=open_trade["expiry"],
                                strike=500.0,
                                right="C",
                            ),
                            bid=1.98,
                            ask=2.02,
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
                            close=495.0 + (i * 0.1),
                            timestamp=datetime.now(UTC)
                            - timedelta(hours=12)
                            + timedelta(minutes=15 * i),
                        )
                        for i in range(24)
                    ]
                ),
            ),
            patch.object(rp, "_exit_trade", AsyncMock(return_value=True)) as mock_exit,
        ):
            await rp._monitor_open_positions()
    finally:
        _reset_monitor_state(rp)
        rp.settings.trade_mode = original_trade_mode

    mock_exit.assert_awaited_once_with(62, 1, "profit_floor_breach", is_partial=False)


@pytest.mark.asyncio
async def test_options_monitor_exits_runner_on_post_trim_giveback():
    import scripts.run_paper as rp
    from data.brokers.base import BrokerSnapshot, OptionContract, OptionSnapshot

    original_trade_mode = rp.settings.trade_mode
    rp.settings.trade_mode = "options"
    _reset_monitor_state(rp)
    rp._profit_targets_hit[41] = {"trim1"}
    rp._runner_peak_pnl_pct[41] = 0.55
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
            "trade_id": 41,
            "ticker": "QQQ",
            "direction": "short",
            "contracts": 3,
            "entry_price": 4.0,
            "option_type": "put",
            "strike": 500.0,
            "expiry": date.today() + timedelta(days=12),
            "entry_time": datetime.now(UTC) - timedelta(days=2),
            "dte": 12,
            "is_reversal_trade": False,
            "exited_contracts": 1,
            "original_contracts": 4,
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
                        "QQQ": BrokerSnapshot(
                            symbol="QQQ",
                            last=497.0,
                            bid=496.9,
                            ask=497.1,
                            volume=2_200_000,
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
                                underlying="QQQ",
                                contract_id="QQQ260409P00500000",
                                expiry=open_trade["expiry"],
                                strike=500.0,
                                right="P",
                            ),
                            bid=5.45,
                            ask=5.59,  # mid=5.52 -> +38%, 17pt giveback from 55%
                            volume=600,
                            open_interest=1300,
                            delta=-0.38,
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
                            close=510.0 - i,
                            timestamp=datetime.now(UTC)
                            - timedelta(hours=12)
                            + timedelta(minutes=15 * i),
                        )
                        for i in range(24)
                    ]
                ),
            ),
            patch.object(rp, "_exit_trade", AsyncMock(return_value=True)) as mock_exit,
        ):
            await rp._monitor_open_positions()
    finally:
        _reset_monitor_state(rp)
        rp.settings.trade_mode = original_trade_mode

    mock_exit.assert_awaited_once_with(41, 3, "post_trim_giveback", is_partial=False)


@pytest.mark.asyncio
async def test_options_monitor_restores_post_trim_giveback_after_restart():
    import scripts.run_paper as rp
    from data.brokers.base import BrokerSnapshot, OptionContract, OptionSnapshot

    original_trade_mode = rp.settings.trade_mode
    rp.settings.trade_mode = "options"
    _reset_monitor_state(rp)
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
            "trade_id": 42,
            "ticker": "QQQ",
            "direction": "short",
            "contracts": 3,
            "entry_price": 4.0,
            "option_type": "put",
            "strike": 500.0,
            "expiry": date.today() + timedelta(days=12),
            "entry_time": datetime.now(UTC) - timedelta(days=2),
            "dte": 12,
            "is_reversal_trade": False,
            "exited_contracts": 1,
            "original_contracts": 4,
            "fingerprint": {
                "monitor_profit_state": {
                    "runner_peak_pnl_pct": 0.55,
                    "early_profit_armed": True,
                }
            },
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
                        "QQQ": BrokerSnapshot(
                            symbol="QQQ",
                            last=497.0,
                            bid=496.9,
                            ask=497.1,
                            volume=2_200_000,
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
                                underlying="QQQ",
                                contract_id="QQQ260409P00500000",
                                expiry=open_trade["expiry"],
                                strike=500.0,
                                right="P",
                            ),
                            bid=5.45,
                            ask=5.59,
                            volume=600,
                            open_interest=1300,
                            delta=-0.38,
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
                            close=510.0 - i,
                            timestamp=datetime.now(UTC)
                            - timedelta(hours=12)
                            + timedelta(minutes=15 * i),
                        )
                        for i in range(24)
                    ]
                ),
            ),
            patch.object(rp, "_exit_trade", AsyncMock(return_value=True)) as mock_exit,
        ):
            await rp._monitor_open_positions()
    finally:
        _reset_monitor_state(rp)
        rp.settings.trade_mode = original_trade_mode

    mock_exit.assert_awaited_once_with(42, 3, "post_trim_giveback", is_partial=False)


@pytest.mark.asyncio
async def test_options_monitor_uses_dte_aware_decay_stop_loss():
    import scripts.run_paper as rp
    from data.brokers.base import BrokerSnapshot, OptionContract, OptionSnapshot

    original_trade_mode = rp.settings.trade_mode
    rp.settings.trade_mode = "options"
    _reset_monitor_state(rp)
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
            "trade_id": 51,
            "ticker": "NFLX",
            "direction": "long",
            "contracts": 2,
            "entry_price": 2.0,
            "option_type": "call",
            "strike": 1000.0,
            "expiry": date.today() + timedelta(days=20),
            "entry_time": datetime.now(UTC) - timedelta(days=1),
            "dte": 20,
            "is_reversal_trade": False,
            "exited_contracts": 0,
            "original_contracts": 2,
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
                        "NFLX": BrokerSnapshot(
                            symbol="NFLX",
                            last=995.0,
                            bid=994.8,
                            ask=995.2,
                            volume=1_200_000,
                            spread=0.4,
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
                                underlying="NFLX",
                                contract_id="NFLX260416C01000000",
                                expiry=open_trade["expiry"],
                                strike=1000.0,
                                right="C",
                            ),
                            bid=1.20,
                            ask=1.30,  # mid=1.25 -> -37.5% vs entry 2.0
                            volume=250,
                            open_interest=800,
                            delta=0.35,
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
                            close=995.0 + (i * 0.2),
                            timestamp=datetime.now(UTC)
                            - timedelta(hours=12)
                            + timedelta(minutes=15 * i),
                        )
                        for i in range(24)
                    ]
                ),
            ),
            patch.object(rp, "_exit_trade", AsyncMock(return_value=True)) as mock_exit,
        ):
            await rp._monitor_open_positions()
    finally:
        _reset_monitor_state(rp)
        rp.settings.trade_mode = original_trade_mode

    mock_exit.assert_awaited_once_with(51, 2, "stop_loss", is_partial=False)


@pytest.mark.asyncio
async def test_credit_spread_monitor_exits_on_thesis_failure_using_close_cost_mark():
    import scripts.run_paper as rp
    from data.brokers.base import BrokerSnapshot, OptionContract, OptionSnapshot

    original_trade_mode = rp.settings.trade_mode
    rp.settings.trade_mode = "options"
    _reset_monitor_state(rp)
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
            "trade_id": 42,
            "ticker": "NKTR",
            "direction": "short",
            "contracts": 2,
            "entry_price": 0.4,
            "option_type": "put",
            "strike": 105.0,
            "expiry": date.today() + timedelta(days=25),
            "entry_time": datetime.now(UTC) - timedelta(hours=1),
            "dte": 25,
            "is_reversal_trade": False,
            "exited_contracts": 0,
            "original_contracts": 2,
            "fingerprint": json.dumps(
                {
                    "is_credit_spread": True,
                    "expression_type": "bull_put_spread",
                    "credit_spread_right": "P",
                    "credit_spread_short_strike": 105.0,
                    "credit_spread_long_strike": 100.0,
                    "credit_spread_net_credit": 0.4,
                    "entry_lane": "fresh_breakout",
                    "setup_type": "impulse",
                    "prior_level": 100.0,
                    "first_bar_exception_used": True,
                }
            ),
        }
        weak_breakout_bars = [
            SimpleNamespace(close=99.0, timestamp=datetime.now(UTC) - timedelta(minutes=30)),
            SimpleNamespace(close=98.5, timestamp=datetime.now(UTC) - timedelta(minutes=15)),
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
                        "NKTR": BrokerSnapshot(
                            symbol="NKTR",
                            last=98.0,
                            bid=97.9,
                            ask=98.1,
                            volume=800_000,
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
                                underlying="NKTR",
                                contract_id="NKTR260515P00105000",
                                expiry=open_trade["expiry"],
                                strike=105.0,
                                right="P",
                            ),
                            bid=7.6,
                            ask=8.1,
                            volume=500,
                            open_interest=1000,
                            delta=-0.6,
                        ),
                        OptionSnapshot(
                            contract=OptionContract(
                                underlying="NKTR",
                                contract_id="NKTR260515P00100000",
                                expiry=open_trade["expiry"],
                                strike=100.0,
                                right="P",
                            ),
                            bid=4.7,
                            ask=5.0,
                            volume=500,
                            open_interest=1000,
                            delta=-0.4,
                        ),
                    ]
                ),
            ),
            patch.object(
                rp.execution_broker, "get_bars", AsyncMock(return_value=weak_breakout_bars)
            ),
            patch.object(
                rp.order_manager,
                "execute_credit_spread_exit",
                AsyncMock(return_value=SimpleNamespace(success=True)),
            ) as mock_exit,
        ):
            await rp._monitor_open_positions()
    finally:
        _reset_monitor_state(rp)
        rp.settings.trade_mode = original_trade_mode

    mock_exit.assert_awaited_once_with(
        trade_id=42,
        contracts=2,
        reason="thesis_failed_breakout",
    )
