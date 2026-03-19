from __future__ import annotations

from unittest.mock import AsyncMock, Mock, patch

import pytest


@pytest.mark.asyncio
async def test_off_hours_scan_cycle_disables_execution():
    import scripts.run_paper as rp

    with patch.object(rp, "run_engine_scan_cycle", new_callable=AsyncMock) as mock_cycle:
        await rp._run_full_scan_cycle(allow_execution=False)

    deps = mock_cycle.await_args.args[0]
    assert deps.allow_execution is False


@pytest.mark.asyncio
async def test_main_scan_cycle_keeps_execution_enabled():
    import scripts.run_paper as rp

    with patch.object(rp, "run_engine_scan_cycle", new_callable=AsyncMock) as mock_cycle:
        await rp._run_full_scan_cycle()

    deps = mock_cycle.await_args.args[0]
    assert deps.allow_execution is True


@pytest.mark.asyncio
async def test_run_off_hours_mode_routes_through_non_executing_scan_cycle():
    import scripts.run_paper as rp

    fake_loop = Mock()
    fake_loop.add_signal_handler = Mock()

    with patch.object(rp, "startup", new_callable=AsyncMock, return_value=True), \
        patch.object(rp, "shutdown", new_callable=AsyncMock) as mock_shutdown, \
        patch.object(rp, "_run_full_scan_cycle", new_callable=AsyncMock) as mock_cycle, \
        patch.object(rp, "main_loop", new_callable=AsyncMock) as mock_main_loop, \
        patch.object(rp.asyncio, "get_event_loop", return_value=fake_loop):
        await rp.run(off_hours_test=True)

    mock_cycle.assert_awaited_once_with(allow_execution=False)
    mock_main_loop.assert_not_awaited()
    mock_shutdown.assert_awaited_once()


def test_cli_main_routes_off_hours_flag_to_run():
    import scripts.run_paper as rp

    with patch.object(rp, "configure_process_logging") as mock_configure_logging, \
        patch.object(rp, "install_process_guards") as mock_install_guards, \
        patch.object(rp.asyncio, "run") as mock_asyncio_run, \
        patch.object(rp, "run", new=Mock(return_value="RUN_COROUTINE")) as mock_run:
        rp.main(["--off-hours-test"])

    mock_run.assert_called_once_with(off_hours_test=True)
    mock_asyncio_run.assert_called_once_with("RUN_COROUTINE")
    mock_configure_logging.assert_called_once()
    mock_install_guards.assert_called_once()
