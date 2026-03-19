from __future__ import annotations

from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from config.settings import settings
from core.models import Regime, RiskState
from engine.scan_cycle import ScanCycleDependencies, run_full_scan_cycle


@contextmanager
def _temporary_trade_settings(*, trade_mode: str, options_mode: str):
    original_trade_mode = settings.trade_mode
    original_options_mode = settings.options.options_mode
    settings.trade_mode = trade_mode
    settings.options.options_mode = options_mode
    try:
        yield
    finally:
        settings.trade_mode = original_trade_mode
        settings.options.options_mode = original_options_mode


def _make_bar_rows(instrument_id: int, count: int) -> list[dict]:
    start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    rows: list[dict] = []
    for index in range(count):
        close = 100.0 + index
        rows.append({
            "instrument_id": instrument_id,
            "bar_time": start + timedelta(days=index),
            "open": close - 1.0,
            "high": close + 1.0,
            "low": close - 2.0,
            "close": close,
            "volume": 1_000_000,
        })
    return rows


@pytest.mark.asyncio
async def test_scan_cycle_skips_live_execution_when_allow_execution_is_false():
    import engine.scan_cycle as sc

    original_regime = sc.regime_classifier._current_regime

    async def classify_side_effect(*args, **kwargs):
        sc.regime_classifier._current_regime = Regime.TRENDING
        return Regime.TRENDING

    async def fetch_side_effect(query: str, *args):
        if query == "SELECT ticker FROM instruments":
            return [{"ticker": "PFE"}]
        if query == "SELECT instrument_id, ticker, gics_sector, beta_to_spy FROM instruments":
            return [{
                "instrument_id": 1,
                "ticker": "PFE",
                "gics_sector": "Health Care",
                "beta_to_spy": 0.8,
            }]
        if query == "SELECT ticker, gics_sector FROM instruments":
            return [{"ticker": "PFE", "gics_sector": "Health Care"}]
        if "SELECT * FROM bars WHERE instrument_id = $1 AND timeframe = '1d'" in query:
            instrument_id = args[0]
            return _make_bar_rows(instrument_id, 260 if instrument_id == 999 else 252)
        raise AssertionError(f"Unexpected query: {query}")

    logger = Mock()
    logger.info = Mock()
    logger.warning = Mock()
    logger.error = Mock()

    deps = ScanCycleDependencies(
        ensure_db_ready=AsyncMock(return_value=True),
        enrich_candidate=AsyncMock(return_value={
            "price": 120.0,
            "analyst_consensus": {},
            "news_headlines": [],
            "sentiment_score": 0.0,
            "earnings_calendar": [],
        }),
        build_risk_state=AsyncMock(return_value=RiskState(account_value=100000.0, account_peak=100000.0)),
        fetch_live_option_quote=AsyncMock(),
        logger=logger,
        et=timezone.utc,
        allow_execution=False,
    )

    try:
        with ExitStack() as stack:
            stack.enter_context(_temporary_trade_settings(trade_mode="options", options_mode="aggressive"))
            stack.enter_context(patch.object(
                sc.market_data_provider,
                "stage0_scanner_discovery",
                AsyncMock(return_value=["PFE"]),
            ))
            stack.enter_context(patch.object(
                sc.market_data_provider,
                "stage1_snapshot_scan",
                AsyncMock(return_value=[{"ticker": "PFE", "last": 120.0, "volume": 2_000_000}]),
            ))
            stack.enter_context(patch.object(sc.db, "fetch", AsyncMock(side_effect=fetch_side_effect)))
            stack.enter_context(patch.object(sc.db, "fetchrow", AsyncMock(return_value={"instrument_id": 999})))
            stack.enter_context(patch.object(
                sc.regime_classifier,
                "classify",
                AsyncMock(side_effect=classify_side_effect),
            ))
            stack.enter_context(patch.object(
                sc,
                "compute_technical_features",
                return_value={"atr_14": 5.0, "rsi_14": 60.0, "adx_14": 30.0},
            ))
            stack.enter_context(patch.object(sc, "check_stage2", return_value=(True, [])))
            stack.enter_context(patch.object(sc, "check_stage4", return_value=(False, ["not bearish"])))
            stack.enter_context(patch.object(sc.execution_broker, "get_positions", AsyncMock(return_value=[])))
            stack.enter_context(patch.object(
                sc.execution_broker,
                "get_account",
                AsyncMock(return_value=SimpleNamespace(equity=100000.0)),
            ))
            stack.enter_context(patch.object(
                sc.signal_gate,
                "evaluate",
                AsyncMock(return_value=SimpleNamespace(
                    passed=True,
                    checks_passed=["minervini_stage2", "rr_ratio (2.0:1)"],
                    checks_failed=[],
                )),
            ))
            stack.enter_context(patch.object(
                sc.ai_verdict,
                "evaluate",
                AsyncMock(return_value=SimpleNamespace(
                    conviction=72,
                    recommendation="buy",
                    cost_usd=0.001,
                    reasoning="trend confirmed",
                    key_risk="none",
                )),
            ))
            stack.enter_context(patch.object(
                sc.macro_filter,
                "check",
                AsyncMock(return_value=SimpleNamespace(
                    allowed=True,
                    reason="",
                    size_multiplier=1.0,
                )),
            ))
            stack.enter_context(patch.object(
                sc.portfolio_constructor,
                "construct",
                AsyncMock(return_value=[object()]),
            ))
            stack.enter_context(patch.object(
                sc.monitoring_state,
                "start_scan_cycle",
                AsyncMock(return_value=123),
            ))
            mock_finish_cycle = stack.enter_context(patch.object(
                sc.monitoring_state,
                "finish_scan_cycle",
                AsyncMock(),
            ))
            mock_send_summary = stack.enter_context(patch.object(
                sc.telegram_alerter,
                "send_scan_summary",
                AsyncMock(),
            ))
            stack.enter_context(patch.object(sc.event_bus, "publish", AsyncMock()))
            stack.enter_context(patch.object(sc.portfolio_risk, "update_positions", Mock()))
            mock_execute = stack.enter_context(patch.object(
                sc.execution_service,
                "execute",
                AsyncMock(),
            ))

            await run_full_scan_cycle(deps)
    finally:
        sc.regime_classifier._current_regime = original_regime

    deps.fetch_live_option_quote.assert_not_awaited()
    mock_execute.assert_not_awaited()
    mock_send_summary.assert_awaited_once()
    assert (
        mock_send_summary.await_args.kwargs["skipped_reason"]
        == "Execution disabled in off-hours test mode."
    )
    mock_finish_cycle.assert_awaited_once()
    assert mock_finish_cycle.await_args.kwargs["trades_executed_count"] == 0
    logger.info.assert_any_call("Step 10: Off-hours test mode — execution disabled")


@pytest.mark.asyncio
async def test_scan_cycle_uses_cached_vix_for_regime_classification():
    import engine.scan_cycle as sc

    original_regime = sc.regime_classifier._current_regime

    async def fetch_side_effect(query: str, *args):
        if query == "SELECT ticker FROM instruments":
            return [{"ticker": "PFE"}]
        if query == "SELECT instrument_id, ticker, gics_sector, beta_to_spy FROM instruments":
            return []
        if "SELECT * FROM bars WHERE instrument_id = $1 AND timeframe = '1d'" in query:
            return _make_bar_rows(args[0], 260)
        raise AssertionError(f"Unexpected query: {query}")

    logger = Mock()
    logger.info = Mock()
    logger.warning = Mock()
    logger.error = Mock()

    deps = ScanCycleDependencies(
        ensure_db_ready=AsyncMock(return_value=True),
        enrich_candidate=AsyncMock(),
        build_risk_state=AsyncMock(),
        fetch_live_option_quote=AsyncMock(),
        logger=logger,
        et=timezone.utc,
        allow_execution=False,
    )

    try:
        with ExitStack() as stack:
            stack.enter_context(patch.object(
                sc.market_data_provider,
                "stage0_scanner_discovery",
                AsyncMock(return_value=[]),
            ))
            stack.enter_context(patch.object(
                sc.market_data_provider,
                "stage1_snapshot_scan",
                AsyncMock(return_value=[]),
            ))
            stack.enter_context(patch.object(sc.db, "fetch", AsyncMock(side_effect=fetch_side_effect)))
            stack.enter_context(patch.object(sc.db, "fetchrow", AsyncMock(return_value={"instrument_id": 999})))
            stack.enter_context(patch.object(
                sc,
                "compute_technical_features",
                return_value={"adx_14": 31.0, "hurst_exp": 0.61},
            ))
            stack.enter_context(patch.object(
                sc.regime_classifier,
                "get_latest_vix",
                return_value=22.94,
            ))
            mock_classify = stack.enter_context(patch.object(
                sc.regime_classifier,
                "classify",
                AsyncMock(return_value=Regime.TRENDING),
            ))
            stack.enter_context(patch.object(
                sc.monitoring_state,
                "start_scan_cycle",
                AsyncMock(return_value=123),
            ))
            stack.enter_context(patch.object(
                sc.monitoring_state,
                "finish_scan_cycle",
                AsyncMock(),
            ))
            stack.enter_context(patch.object(
                sc.telegram_alerter,
                "send_scan_summary",
                AsyncMock(),
            ))

            await run_full_scan_cycle(deps)
    finally:
        sc.regime_classifier._current_regime = original_regime

    assert mock_classify.await_args.kwargs["vix"] == 22.94
