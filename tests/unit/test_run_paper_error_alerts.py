from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

import pytest

from config.settings import settings


@contextmanager
def _temporary_trade_settings(*, trade_mode: str):
    original_trade_mode = settings.trade_mode
    settings.trade_mode = trade_mode
    try:
        yield
    finally:
        settings.trade_mode = original_trade_mode


@pytest.mark.asyncio
async def test_exit_trade_sends_alert_when_execution_fails():
    import scripts.run_paper as run_paper

    with _temporary_trade_settings(trade_mode="options"):
        with (
            patch.object(
                run_paper.order_manager,
                "execute_option_exit",
                AsyncMock(return_value=SimpleNamespace(success=False)),
            ) as mock_execute,
            patch.object(
                run_paper.telegram_alerter,
                "send_trade_error_alert",
                AsyncMock(),
            ) as mock_alert,
        ):
            success = await run_paper._exit_trade(
                trade_id=42,
                contracts=3,
                reason="stop_loss",
            )

    assert success is False
    mock_execute.assert_awaited_once_with(
        trade_id=42,
        contracts=3,
        reason="stop_loss",
        is_partial=False,
    )
    mock_alert.assert_awaited_once()
    assert mock_alert.await_args.kwargs["trade_id"] == 42
    assert mock_alert.await_args.kwargs["contracts"] == 3
    assert mock_alert.await_args.kwargs["reason"] == "stop_loss"


@pytest.mark.asyncio
async def test_collect_unmanaged_open_trade_ids_returns_stale_rows():
    import scripts.run_paper as run_paper

    run_paper._logged_unmanaged_open_trade_ids.clear()
    items = [
        SimpleNamespace(
            issue_type="db_only_open_trade",
            db_trade_id=3,
            identity=SimpleNamespace(label=lambda: "XOM 2026-03-27 160 C"),
        ),
        SimpleNamespace(
            issue_type="db_only_open_trade",
            db_trade_id=4,
            identity=SimpleNamespace(label=lambda: "XOM 2026-03-27 157.5 C"),
        ),
    ]

    trade_ids = run_paper._collect_unmanaged_open_trade_ids(
        items,
        source="runtime_reconciliation",
    )

    assert trade_ids == {3, 4}
    run_paper._logged_unmanaged_open_trade_ids.clear()


@pytest.mark.asyncio
async def test_collect_unmanaged_open_trade_ids_is_noop_without_db_only_rows():
    import scripts.run_paper as run_paper

    run_paper._logged_unmanaged_open_trade_ids.clear()
    trade_ids = run_paper._collect_unmanaged_open_trade_ids(
        [SimpleNamespace(issue_type="broker_only_position", db_trade_id=None)],
        source="runtime_reconciliation",
    )

    assert trade_ids == set()


@pytest.mark.asyncio
async def test_collect_unmanaged_open_trade_ids_logs_each_trade_once_per_process():
    import scripts.run_paper as run_paper

    run_paper._logged_unmanaged_open_trade_ids.clear()
    items = [
        SimpleNamespace(
            issue_type="db_only_open_trade",
            db_trade_id=3,
            identity=SimpleNamespace(label=lambda: "XOM 2026-03-27 160 C"),
        ),
        SimpleNamespace(
            issue_type="db_only_open_trade",
            db_trade_id=4,
            identity=SimpleNamespace(label=lambda: "XOM 2026-03-27 157.5 C"),
        ),
    ]

    with patch.object(run_paper.logger, "warning") as mock_warning:
        first_ids = run_paper._collect_unmanaged_open_trade_ids(
            items,
            source="runtime_reconciliation",
        )
        second_ids = run_paper._collect_unmanaged_open_trade_ids(
            items,
            source="runtime_reconciliation",
        )

    assert first_ids == {3, 4}
    assert second_ids == {3, 4}
    assert mock_warning.call_count == 2
    run_paper._logged_unmanaged_open_trade_ids.clear()


@pytest.mark.asyncio
async def test_run_startup_reconciliation_reports_unmanaged_db_only_count():
    import scripts.run_paper as run_paper

    fake_report = SimpleNamespace(
        items=[
            SimpleNamespace(
                issue_type="db_only_open_trade",
                action="manual_review",
                db_trade_id=3,
                broker_qty=None,
                db_qty=2,
                details={},
                identity=SimpleNamespace(
                    asset_class="option", ticker="XOM", label=lambda: "XOM 2026-03-27 160 C"
                ),
            ),
        ],
        summary=lambda: {
            "matched_count": 1,
            "broker_only_count": 0,
            "db_only_count": 1,
            "qty_mismatch_count": 0,
            "repair_actions_count": 0,
            "unsupported_count": 0,
        },
    )

    with (
        patch.object(run_paper.execution_broker, "get_positions", AsyncMock(return_value=[])),
        patch.object(
            run_paper.startup_reconciliation_service,
            "reconcile_startup_positions",
            AsyncMock(return_value=fake_report),
        ),
        patch.object(
            run_paper.monitoring_state,
            "record_event",
            AsyncMock(),
        ),
    ):
        summary = await run_paper._run_startup_reconciliation()

    assert summary["unmanaged_count"] == 1


@pytest.mark.asyncio
async def test_monitor_open_positions_skips_db_only_open_trades():
    import scripts.run_paper as run_paper

    run_paper._logged_unmanaged_open_trade_ids.clear()
    fake_runtime_report = SimpleNamespace(
        items=[
            SimpleNamespace(
                issue_type="db_only_open_trade",
                db_trade_id=3,
                identity=SimpleNamespace(label=lambda: "XOM 2026-03-27 160 C"),
            ),
        ],
        repair_actions_count=0,
        summary=lambda: {
            "matched_count": 0,
            "broker_only_count": 0,
            "db_only_count": 1,
            "qty_mismatch_count": 0,
            "repair_actions_count": 0,
            "unsupported_count": 0,
        },
    )

    with (
        patch.object(run_paper, "_ensure_db_ready", AsyncMock(return_value=True)),
        patch.object(
            run_paper.execution_broker,
            "get_positions",
            AsyncMock(return_value=[]),
        ),
        patch.object(
            run_paper.startup_reconciliation_service,
            "reconcile_runtime_positions",
            AsyncMock(return_value=fake_runtime_report),
        ),
        patch.object(
            run_paper.db,
            "fetch",
            AsyncMock(return_value=[{"trade_id": 3, "dte": None, "option_type": "call"}]),
        ),
        patch.object(
            run_paper.market_data_provider,
            "stage1_snapshot_scan",
            AsyncMock(),
        ) as mock_snapshots,
    ):
        await run_paper._monitor_open_positions()

    mock_snapshots.assert_not_awaited()
    run_paper._logged_unmanaged_open_trade_ids.clear()


@pytest.mark.asyncio
async def test_monitor_open_positions_only_warns_once_for_repeated_db_only_rows():
    import scripts.run_paper as run_paper

    run_paper._logged_unmanaged_open_trade_ids.clear()
    fake_runtime_report = SimpleNamespace(
        items=[
            SimpleNamespace(
                issue_type="db_only_open_trade",
                db_trade_id=3,
                identity=SimpleNamespace(label=lambda: "XOM 2026-03-27 160 C"),
            ),
        ],
        repair_actions_count=0,
        summary=lambda: {
            "matched_count": 0,
            "broker_only_count": 0,
            "db_only_count": 1,
            "qty_mismatch_count": 0,
            "repair_actions_count": 0,
            "unsupported_count": 0,
        },
    )

    with (
        patch.object(run_paper, "_ensure_db_ready", AsyncMock(return_value=True)),
        patch.object(
            run_paper.execution_broker,
            "get_positions",
            AsyncMock(return_value=[]),
        ),
        patch.object(
            run_paper.startup_reconciliation_service,
            "reconcile_runtime_positions",
            AsyncMock(return_value=fake_runtime_report),
        ),
        patch.object(
            run_paper.db,
            "fetch",
            AsyncMock(return_value=[{"trade_id": 3, "dte": None, "option_type": "call"}]),
        ),
        patch.object(
            run_paper.market_data_provider,
            "stage1_snapshot_scan",
            AsyncMock(),
        ),
        patch.object(run_paper.logger, "warning") as mock_warning,
    ):
        await run_paper._monitor_open_positions()
        await run_paper._monitor_open_positions()

    assert mock_warning.call_count == 2
    run_paper._logged_unmanaged_open_trade_ids.clear()


@pytest.mark.asyncio
async def test_exit_trade_does_not_alert_when_execution_succeeds():
    import scripts.run_paper as run_paper

    with _temporary_trade_settings(trade_mode="options"):
        with (
            patch.object(
                run_paper.order_manager,
                "execute_option_exit",
                AsyncMock(return_value=SimpleNamespace(success=True)),
            ),
            patch.object(
                run_paper.telegram_alerter,
                "send_trade_error_alert",
                AsyncMock(),
            ) as mock_alert,
        ):
            success = await run_paper._exit_trade(
                trade_id=42,
                contracts=1,
                reason="profit_target",
            )

    assert success is True
    mock_alert.assert_not_awaited()


@pytest.mark.asyncio
async def test_exit_trade_sends_alert_when_execution_raises():
    import scripts.run_paper as run_paper

    with _temporary_trade_settings(trade_mode="options"):
        with (
            patch.object(
                run_paper.order_manager,
                "execute_option_exit",
                AsyncMock(side_effect=RuntimeError("broker down")),
            ),
            patch.object(
                run_paper.telegram_alerter,
                "send_trade_error_alert",
                AsyncMock(),
            ) as mock_alert,
        ):
            success = await run_paper._exit_trade(
                trade_id=7,
                contracts=2,
                reason="stop_loss",
            )

    assert success is False
    mock_alert.assert_awaited_once()
    assert mock_alert.await_args.kwargs["trade_id"] == 7
    assert "broker down" in mock_alert.await_args.kwargs["error"]


@pytest.mark.asyncio
async def test_main_loop_sends_scan_error_alert_on_scan_cycle_failure():
    import scripts.run_paper as run_paper

    original_shutdown_called = run_paper._shutdown_called

    async def fake_sleep(_seconds: float):
        run_paper._shutdown_called = True

    try:
        run_paper._shutdown_called = False
        with (
            patch.object(run_paper, "append_bootstrap_log", Mock()),
            patch.object(
                type(run_paper.db),
                "is_initialized",
                new_callable=PropertyMock,
                return_value=False,
            ),
            patch.object(
                run_paper.market_clock,
                "is_market_open",
                return_value=True,
            ),
            patch.object(
                run_paper.market_clock,
                "is_tradeable",
                return_value=True,
            ),
            patch.object(
                run_paper,
                "_run_full_scan_cycle",
                AsyncMock(side_effect=RuntimeError("scan exploded")),
            ),
            patch.object(
                run_paper.telegram_alerter,
                "send_scan_error_alert",
                AsyncMock(),
            ) as mock_alert,
            patch.object(
                run_paper.asyncio,
                "sleep",
                side_effect=fake_sleep,
            ),
        ):
            await run_paper.main_loop()
    finally:
        run_paper._shutdown_called = original_shutdown_called

    mock_alert.assert_awaited_once()
    assert "scan exploded" in mock_alert.await_args.kwargs["error"]


@pytest.mark.asyncio
async def test_main_loop_does_not_send_scan_error_alert_on_successful_cycle():
    import scripts.run_paper as run_paper

    original_shutdown_called = run_paper._shutdown_called

    async def fake_sleep(_seconds: float):
        run_paper._shutdown_called = True

    try:
        run_paper._shutdown_called = False
        with (
            patch.object(run_paper, "append_bootstrap_log", Mock()),
            patch.object(
                type(run_paper.db),
                "is_initialized",
                new_callable=PropertyMock,
                return_value=False,
            ),
            patch.object(
                run_paper.market_clock,
                "is_market_open",
                return_value=True,
            ),
            patch.object(
                run_paper.market_clock,
                "is_tradeable",
                return_value=True,
            ),
            patch.object(
                run_paper,
                "_run_full_scan_cycle",
                AsyncMock(return_value=None),
            ),
            patch.object(
                run_paper.telegram_alerter,
                "send_scan_error_alert",
                AsyncMock(),
            ) as mock_alert,
            patch.object(
                run_paper.asyncio,
                "sleep",
                side_effect=fake_sleep,
            ),
        ):
            await run_paper.main_loop()
    finally:
        run_paper._shutdown_called = original_shutdown_called

    mock_alert.assert_not_awaited()


@pytest.mark.asyncio
async def test_main_loop_does_not_send_scan_error_alert_for_non_scan_exception():
    import scripts.run_paper as run_paper

    original_shutdown_called = run_paper._shutdown_called

    async def fake_sleep(_seconds: float):
        run_paper._shutdown_called = True

    try:
        run_paper._shutdown_called = False
        with (
            patch.object(run_paper, "append_bootstrap_log", Mock()),
            patch.object(
                type(run_paper.db),
                "is_initialized",
                new_callable=PropertyMock,
                return_value=False,
            ),
            patch.object(
                run_paper.market_clock,
                "is_market_open",
                return_value=True,
            ),
            patch.object(
                run_paper.market_clock,
                "is_tradeable",
                side_effect=RuntimeError("clock glitch"),
            ),
            patch.object(
                run_paper.telegram_alerter,
                "send_scan_error_alert",
                AsyncMock(),
            ) as mock_alert,
            patch.object(
                run_paper.asyncio,
                "sleep",
                side_effect=fake_sleep,
            ),
        ):
            await run_paper.main_loop()
    finally:
        run_paper._shutdown_called = original_shutdown_called

    mock_alert.assert_not_awaited()
