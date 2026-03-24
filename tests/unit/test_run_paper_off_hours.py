from __future__ import annotations

from unittest.mock import AsyncMock, Mock, patch

import pytest


@pytest.mark.asyncio
async def test_off_hours_scan_cycle_disables_execution():
    import scripts.run_paper as rp

    original_trade_mode = rp.settings.trade_mode
    rp.settings.trade_mode = "options"
    try:
        with patch.object(rp, "_run_options_scan_cycle", new_callable=AsyncMock) as mock_cycle:
            await rp._run_full_scan_cycle(allow_execution=False)
    finally:
        rp.settings.trade_mode = original_trade_mode

    mock_cycle.assert_awaited_once_with(allow_execution=False)


@pytest.mark.asyncio
async def test_main_scan_cycle_keeps_execution_enabled():
    import scripts.run_paper as rp

    original_trade_mode = rp.settings.trade_mode
    rp.settings.trade_mode = "options"
    try:
        with patch.object(rp, "_run_options_scan_cycle", new_callable=AsyncMock) as mock_cycle:
            await rp._run_full_scan_cycle()
    finally:
        rp.settings.trade_mode = original_trade_mode

    mock_cycle.assert_awaited_once_with(allow_execution=True)


@pytest.mark.asyncio
async def test_non_options_mode_is_rejected():
    import scripts.run_paper as rp

    original_trade_mode = rp.settings.trade_mode
    rp.settings.trade_mode = "stocks"
    try:
        with pytest.raises(RuntimeError, match="options mode only"):
            await rp._run_full_scan_cycle()
    finally:
        rp.settings.trade_mode = original_trade_mode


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


@pytest.mark.asyncio
async def test_run_off_hours_mode_sends_scan_error_alert_on_failure():
    import scripts.run_paper as rp

    fake_loop = Mock()
    fake_loop.add_signal_handler = Mock()

    with patch.object(rp, "startup", new_callable=AsyncMock, return_value=True), \
        patch.object(rp, "shutdown", new_callable=AsyncMock) as mock_shutdown, \
        patch.object(
            rp,
            "_run_full_scan_cycle",
            new_callable=AsyncMock,
            side_effect=RuntimeError("off-hours scan failed"),
        ), \
        patch.object(rp.telegram_alerter, "send_scan_error_alert", new_callable=AsyncMock) as mock_alert, \
        patch.object(rp.asyncio, "get_event_loop", return_value=fake_loop):
        with pytest.raises(RuntimeError, match="off-hours scan failed"):
            await rp.run(off_hours_test=True)

    mock_alert.assert_awaited_once()
    assert "off-hours scan failed" in mock_alert.await_args.kwargs["error"]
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


def test_bootstrap_options_regime_cache_seeds_only_in_options_mode():
    import scripts.run_paper as rp

    original_trade_mode = rp.settings.trade_mode
    rp.settings.trade_mode = "options"
    try:
        with patch.object(rp, "seed_classifier_from_cached_vix", return_value=22.94) as mock_seed, \
            patch.object(rp.regime_classifier, "get_status", return_value={"vix_history_length": 252}), \
            patch.object(rp, "logger") as mock_logger:
            current_vix = rp._bootstrap_options_regime_cache()
    finally:
        rp.settings.trade_mode = original_trade_mode

    assert current_vix == 22.94
    mock_seed.assert_called_once_with(rp.regime_classifier)
    mock_logger.info.assert_called_once()


def test_bootstrap_options_regime_cache_skips_non_options_mode():
    import scripts.run_paper as rp

    original_trade_mode = rp.settings.trade_mode
    rp.settings.trade_mode = "stocks"
    try:
        with patch.object(rp, "seed_classifier_from_cached_vix") as mock_seed:
            current_vix = rp._bootstrap_options_regime_cache()
    finally:
        rp.settings.trade_mode = original_trade_mode

    assert current_vix is None
    mock_seed.assert_not_called()
