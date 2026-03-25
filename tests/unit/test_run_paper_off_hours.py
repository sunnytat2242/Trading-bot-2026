from __future__ import annotations

from unittest.mock import AsyncMock, Mock, PropertyMock, patch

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


@pytest.mark.asyncio
async def test_run_options_scan_cycle_resizes_contracts_to_premium_cap_before_execution():
    from datetime import date
    from types import SimpleNamespace

    import scripts.run_paper as rp

    original_trade_mode = rp.settings.trade_mode
    rp.settings.trade_mode = "options"
    try:
        scan = SimpleNamespace(
            decision=SimpleNamespace(
                bias=SimpleNamespace(value="bearish"),
                confidence=0.7142857142857143,
                intraday_conflict=False,
                structural_bias=SimpleNamespace(value="bearish"),
            ),
            candidates=[object()],
            rejected={},
        )

        def build_entry_plan(_scan, *, contracts=1):
            return SimpleNamespace(
                signal=SimpleNamespace(
                    ticker="NVDA",
                    option_type=SimpleNamespace(value="put"),
                    strike=172.5,
                    expiry=date.today(),
                ),
                option_quote=SimpleNamespace(
                    bid=3.36,
                    ask=3.38,
                    mid=3.37,
                ),
                quantity=contracts,
            )

        execute_entry = AsyncMock(
            return_value=SimpleNamespace(
                success=True,
                contracts=22,
                fill_price=3.38,
                trade_id=123,
            )
        )

        with patch.object(rp, "_ensure_db_ready", AsyncMock(return_value=True)), \
            patch.object(rp.db, "fetch", AsyncMock(return_value=[{"ticker": "NVDA"}])), \
            patch.object(rp.db, "fetchrow", AsyncMock(return_value={"cnt": 0})), \
            patch.object(rp, "_check_entry_momentum", AsyncMock(return_value=(True, "momentum ok"))), \
            patch.object(rp.options_orchestrator, "build_scan", AsyncMock(return_value=scan)), \
            patch.object(rp.options_orchestrator, "build_entry_plan", side_effect=build_entry_plan) as mock_build_plan, \
            patch.object(
                rp,
                "_build_risk_state",
                AsyncMock(
                    return_value=SimpleNamespace(
                        account_value=95_446.15,
                        size_multiplier_streak=1.0,
                        size_multiplier_drawdown=1.0,
                    )
                ),
            ), \
            patch.object(rp.options_orchestrator.trading, "execute_entry", execute_entry), \
            patch.object(rp.monitoring_state, "record_event", AsyncMock()), \
            patch.object(type(rp.fill_tracker), "size_multiplier", new_callable=PropertyMock, return_value=1.0):
            await rp._run_options_scan_cycle()
    finally:
        rp.settings.trade_mode = original_trade_mode

    assert mock_build_plan.call_args_list[0].kwargs["contracts"] == 1
    assert mock_build_plan.call_args_list[1].kwargs["contracts"] == 22
    executed_plan = execute_entry.await_args.args[0]
    assert executed_plan.quantity == 22


@pytest.mark.asyncio
async def test_options_scan_blocked_when_kill_switch_triggered():
    """Kill switch blocks new entries — scan cycle must return before calling build_scan."""
    import scripts.run_paper as rp

    original_triggered = rp.kill_switch.triggered
    original_trade_mode = rp.settings.trade_mode
    rp.settings.trade_mode = "options"
    rp.kill_switch.triggered = True
    try:
        mock_build_scan = AsyncMock()
        with patch.object(rp, "_ensure_db_ready", AsyncMock(return_value=True)), \
            patch.object(rp.options_orchestrator, "build_scan", mock_build_scan):
            await rp._run_options_scan_cycle()
    finally:
        rp.kill_switch.triggered = original_triggered
        rp.settings.trade_mode = original_trade_mode

    mock_build_scan.assert_not_awaited()


@pytest.mark.asyncio
async def test_options_scan_blocked_when_direction_confidence_too_low():
    """Direction confidence below threshold → skip entry (MSFT 2026-03-23: confidence=0.43)."""
    from types import SimpleNamespace

    import scripts.run_paper as rp

    original_trade_mode = rp.settings.trade_mode
    rp.settings.trade_mode = "options"
    try:
        low_confidence_scan = SimpleNamespace(
            decision=SimpleNamespace(
                bias=SimpleNamespace(value="bearish"),
                confidence=0.43,  # below _MIN_DIRECTION_CONFIDENCE=0.55
                intraday_conflict=False,
                structural_bias=SimpleNamespace(value="bearish"),
            ),
            candidates=[object()],  # has candidates but should not enter
            rejected={},
        )
        mock_build_plan = Mock()
        with patch.object(rp, "_ensure_db_ready", AsyncMock(return_value=True)), \
            patch.object(rp.db, "fetch", AsyncMock(return_value=[{"ticker": "MSFT"}])), \
            patch.object(rp.options_orchestrator, "build_scan", AsyncMock(return_value=low_confidence_scan)), \
            patch.object(rp.options_orchestrator, "build_entry_plan", mock_build_plan):
            await rp._run_options_scan_cycle()
    finally:
        rp.settings.trade_mode = original_trade_mode

    mock_build_plan.assert_not_called()
