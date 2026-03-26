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

    with (
        patch.object(rp, "startup", new_callable=AsyncMock, return_value=True),
        patch.object(rp, "shutdown", new_callable=AsyncMock) as mock_shutdown,
        patch.object(rp, "_run_full_scan_cycle", new_callable=AsyncMock) as mock_cycle,
        patch.object(rp, "main_loop", new_callable=AsyncMock) as mock_main_loop,
        patch.object(rp.asyncio, "get_event_loop", return_value=fake_loop),
    ):
        await rp.run(off_hours_test=True)

    mock_cycle.assert_awaited_once_with(allow_execution=False)
    mock_main_loop.assert_not_awaited()
    mock_shutdown.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_off_hours_mode_sends_scan_error_alert_on_failure():
    import scripts.run_paper as rp

    fake_loop = Mock()
    fake_loop.add_signal_handler = Mock()

    with (
        patch.object(rp, "startup", new_callable=AsyncMock, return_value=True),
        patch.object(rp, "shutdown", new_callable=AsyncMock) as mock_shutdown,
        patch.object(
            rp,
            "_run_full_scan_cycle",
            new_callable=AsyncMock,
            side_effect=RuntimeError("off-hours scan failed"),
        ),
        patch.object(
            rp.telegram_alerter, "send_scan_error_alert", new_callable=AsyncMock
        ) as mock_alert,
        patch.object(rp.asyncio, "get_event_loop", return_value=fake_loop),
    ):
        with pytest.raises(RuntimeError, match="off-hours scan failed"):
            await rp.run(off_hours_test=True)

    mock_alert.assert_awaited_once()
    assert "off-hours scan failed" in mock_alert.await_args.kwargs["error"]
    mock_shutdown.assert_awaited_once()


def test_cli_main_routes_off_hours_flag_to_run():
    import scripts.run_paper as rp

    with (
        patch.object(rp, "configure_process_logging") as mock_configure_logging,
        patch.object(rp, "install_process_guards") as mock_install_guards,
        patch.object(rp.asyncio, "run") as mock_asyncio_run,
        patch.object(rp, "run", new=Mock(return_value="RUN_COROUTINE")) as mock_run,
    ):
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
        with (
            patch.object(rp, "seed_classifier_from_cached_vix", return_value=22.94) as mock_seed,
            patch.object(
                rp.regime_classifier, "get_status", return_value={"vix_history_length": 252}
            ),
            patch.object(rp, "logger") as mock_logger,
        ):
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


@pytest.mark.asyncio
async def test_run_options_scan_cycle_delegates_to_canonical_scan_cycle():
    import scripts.run_paper as rp

    original_triggered = rp.kill_switch.triggered
    original_trade_mode = rp.settings.trade_mode
    rp.settings.trade_mode = "options"
    rp.kill_switch.triggered = False
    try:
        deps = object()
        with (
            patch.object(rp, "_build_scan_cycle_deps", return_value=deps) as mock_build_deps,
            patch.object(rp, "run_canonical_scan_cycle", new_callable=AsyncMock) as mock_run_cycle,
        ):
            await rp._run_options_scan_cycle(allow_execution=False)
    finally:
        rp.kill_switch.triggered = original_triggered
        rp.settings.trade_mode = original_trade_mode

    mock_build_deps.assert_called_once_with(allow_execution=False)
    mock_run_cycle.assert_awaited_once_with(deps)


@pytest.mark.asyncio
async def test_options_scan_blocked_when_kill_switch_triggered():
    """Kill switch blocks new entries before canonical scan-cycle orchestration starts."""
    import scripts.run_paper as rp

    original_triggered = rp.kill_switch.triggered
    original_trade_mode = rp.settings.trade_mode
    rp.settings.trade_mode = "options"
    rp.kill_switch.triggered = True
    try:
        mock_run_cycle = AsyncMock()
        with patch.object(rp, "run_canonical_scan_cycle", mock_run_cycle):
            await rp._run_options_scan_cycle()
    finally:
        rp.kill_switch.triggered = original_triggered
        rp.settings.trade_mode = original_trade_mode

    mock_run_cycle.assert_not_awaited()


@pytest.mark.asyncio
async def test_pre_execute_signal_blocks_same_day_reentry_before_momentum_check():
    import scripts.run_paper as rp

    original_trade_mode = rp.settings.trade_mode
    rp.settings.trade_mode = "options"
    try:
        signal = Mock(
            ticker="MSFT",
            option_type=rp.OptionType.PUT,
            strike=370.0,
            expiry=None,
            fingerprint={},
        )
        # fetchval returns 1 = open position exists
        with (
            patch.object(rp.db, "fetchval", AsyncMock(return_value=1)),
            patch.object(rp, "_check_entry_momentum", new_callable=AsyncMock) as mock_momentum,
        ):
            allowed, reason = await rp._pre_execute_signal(signal, None)
    finally:
        rp.settings.trade_mode = original_trade_mode

    assert allowed is False
    assert "open position" in reason
    mock_momentum.assert_not_awaited()


@pytest.mark.asyncio
async def test_pre_execute_signal_allows_clean_entry_after_momentum_confirmation():
    import scripts.run_paper as rp

    original_trade_mode = rp.settings.trade_mode
    rp.settings.trade_mode = "options"
    try:
        signal = Mock(
            ticker="NVDA",
            option_type=rp.OptionType.PUT,
            strike=175.0,
            expiry=None,
            fingerprint={},
        )
        # Both fetchval calls return 0 — no open position, no stop-loss today
        with (
            patch.object(rp.db, "fetchval", AsyncMock(return_value=0)),
            patch.object(
                rp, "_check_entry_momentum", AsyncMock(return_value=(True, "momentum ok"))
            ),
        ):
            allowed, reason = await rp._pre_execute_signal(signal, None)
    finally:
        rp.settings.trade_mode = original_trade_mode

    assert allowed is True
    assert reason == "momentum ok"


@pytest.mark.asyncio
async def test_pre_execute_signal_records_momentum_block_event():
    import scripts.run_paper as rp

    original_trade_mode = rp.settings.trade_mode
    rp.settings.trade_mode = "options"
    try:
        signal = Mock(
            ticker="SPY",
            option_type=rp.OptionType.PUT,
            strike=650.0,
            expiry=None,
            fingerprint={},
        )
        option_quote = Mock(strike=651.0, expiry=None)
        with (
            patch.object(rp.db, "fetchval", AsyncMock(return_value=0)),
            patch.object(
                rp,
                "_check_entry_momentum",
                AsyncMock(return_value=(False, "PUT momentum rejected: SPY +0.6% last 15-min bar")),
            ),
            patch.object(rp.monitoring_state, "record_event", AsyncMock()) as mock_record_event,
        ):
            allowed, reason = await rp._pre_execute_signal(signal, option_quote)
    finally:
        rp.settings.trade_mode = original_trade_mode

    assert allowed is False
    assert "momentum rejected" in reason
    mock_record_event.assert_awaited_once()
