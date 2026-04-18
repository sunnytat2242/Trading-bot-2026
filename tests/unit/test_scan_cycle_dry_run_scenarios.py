from __future__ import annotations

from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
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
    start = datetime.now(UTC) - timedelta(days=count)
    rows: list[dict] = []
    for index in range(count):
        close = 100.0 + index
        rows.append(
            {
                "instrument_id": instrument_id,
                "bar_time": start + timedelta(days=index),
                "open": close - 1.0,
                "high": close + 1.0,
                "low": close - 2.0,
                "close": close,
                "volume": 1_000_000,
            }
        )
    rows.reverse()
    return rows


def _uw_test_expiry(days_out: int = 21) -> str:
    return (datetime.now(UTC).date() + timedelta(days=days_out)).isoformat()


@contextmanager
def _temporary_uw_primary_settings(**overrides):
    originals = {}
    for key, value in overrides.items():
        section_name, field_name = key.split("__", 1)
        section = getattr(settings, section_name)
        originals[key] = getattr(section, field_name)
        setattr(section, field_name, value)
    try:
        yield
    finally:
        for key, value in originals.items():
            section_name, field_name = key.split("__", 1)
            setattr(getattr(settings, section_name), field_name, value)


async def _run_uw_primary_cycle(
    *,
    enable_primary: bool,
    enable_override: bool,
    flow_rows: list[dict] | None,
    freshness_result: tuple[bool, str, dict],
    core_intraday_structure_result: tuple[bool, str, dict] = (False, "", {}),
    recovery_breakout_result: tuple[bool, str, dict] = (False, "", {}),
    ai_conviction: int,
    expected_reason: str,
    expected_trades_allocated: int,
    stage2_result: tuple[bool, list[str]] = (False, ["not bullish"]),
    stage4_result: tuple[bool, list[str]] = (False, ["not bearish"]),
    extra_setting_overrides: dict[str, object] | None = None,
):
    import engine.scan_cycle as sc

    original_regime = sc.regime_classifier._current_regime
    original_bucket = getattr(sc.regime_classifier, "_last_vix_bucket", "UNKNOWN")
    original_reason = getattr(sc.regime_classifier, "_last_classification_reason", "unclassified")

    async def classify_side_effect(*args, **kwargs):
        if extra_setting_overrides and extra_setting_overrides.get(
            "regime__enable_recovery_regime"
        ):
            sc.regime_classifier._current_regime = Regime.HIGH_VOL
            sc.regime_classifier._last_vix_bucket = "RECOVERY"
            sc.regime_classifier._last_classification_reason = "absolute_threshold_recovery"
            return Regime.HIGH_VOL
        sc.regime_classifier._current_regime = Regime.TRENDING
        sc.regime_classifier._last_vix_bucket = "NORMAL"
        sc.regime_classifier._last_classification_reason = "legacy_percentile"
        return Regime.TRENDING

    async def fetch_side_effect(query: str, *args):
        if query == "SELECT ticker FROM instruments WHERE in_watchlist = true":
            return [{"ticker": "PFE"}]
        if query == "SELECT instrument_id, ticker, gics_sector, beta_to_spy FROM instruments":
            return [
                {
                    "instrument_id": 1,
                    "ticker": "PFE",
                    "gics_sector": "Health Care",
                    "beta_to_spy": 0.8,
                }
            ]
        if query == "SELECT ticker, gics_sector FROM instruments":
            return [{"ticker": "PFE", "gics_sector": "Health Care"}]
        if "SELECT * FROM bars WHERE instrument_id = $1 AND timeframe = '1d'" in query:
            return _make_bar_rows(args[0], 252)
        raise AssertionError(f"Unexpected query: {query}")

    async def fetchrow_side_effect(query: str, *args):
        if "SELECT instrument_id FROM instruments WHERE ticker = 'SPY'" in query:
            return {"instrument_id": 999}
        if "SELECT COUNT(*) AS cnt, MAX(bar_time) AS last_bar" in query:
            return {"cnt": 252, "last_bar": datetime.now(UTC)}
        raise AssertionError(f"Unexpected fetchrow query: {query}")

    logger = Mock()
    logger.info = Mock()
    logger.warning = Mock()
    logger.error = Mock()

    deps = ScanCycleDependencies(
        ensure_db_ready=AsyncMock(return_value=True),
        enrich_candidate=AsyncMock(
            return_value={
                "price": 120.0,
                "analyst_consensus": {},
                "news_headlines": [],
                "sentiment_score": 0.0,
                "earnings_calendar": [],
            }
        ),
        build_risk_state=AsyncMock(
            return_value=RiskState(account_value=100000.0, account_peak=100000.0)
        ),
        fetch_live_option_quote=AsyncMock(),
        logger=logger,
        et=UTC,
        allow_execution=False,
    )

    gate_result = SimpleNamespace(
        passed=True,
        checks_passed=["minervini_stage2", "rr_ratio (2.0:1)"],
        checks_failed=[],
    )
    macro_result = SimpleNamespace(
        allowed=True,
        reason="",
        size_multiplier=1.0,
    )
    allocations = [object()] if expected_trades_allocated else []
    snapshot_rows = [{"ticker": "PFE", "last": 120.0, "volume": 2_000_000}]
    if extra_setting_overrides and extra_setting_overrides.get("regime__enable_recovery_regime"):
        snapshot_rows[0] = {
            "ticker": "PFE",
            "last": 120.0,
            "day_open": 118.0,
            "prev_close": 117.0,
            "vwap": 119.0,
            "volume": 2_000_000,
        }

    try:
        with ExitStack() as stack:
            stack.enter_context(
                _temporary_trade_settings(
                    trade_mode="options",
                    options_mode="aggressive",
                )
            )
            stack.enter_context(
                _temporary_uw_primary_settings(
                    unusual_whales__enabled=True,
                    unusual_whales__api_key="test-key",
                    uw__enable_flow_primary_mode=enable_primary,
                    uw__enable_flow_override=enable_override,
                    ai_verdict__paper_aggressive_mechanical_approval_enabled=False,
                    macro_momentum__enabled=False,
                    whale_engine__enabled=False,
                    dealer_tape_flow__enabled=False,
                    **(extra_setting_overrides or {}),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage0_scanner_discovery_details",
                    AsyncMock(
                        return_value={
                            "tickers": ["PFE"],
                            "source_bucket_counts": {"top_perc_gain": 1},
                        }
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage1_snapshot_scan",
                    AsyncMock(return_value=snapshot_rows),
                )
            )
            stack.enter_context(
                patch.object(sc.db, "fetch", AsyncMock(side_effect=fetch_side_effect))
            )
            stack.enter_context(
                patch.object(sc.db, "fetchrow", AsyncMock(side_effect=fetchrow_side_effect))
            )
            stack.enter_context(
                patch.object(
                    sc.regime_classifier,
                    "classify",
                    AsyncMock(side_effect=classify_side_effect),
                )
            )
            stack.enter_context(
                patch.object(
                    sc,
                    "compute_technical_features",
                    return_value={"atr_14": 5.0, "rsi_14": 55.0, "adx_14": 30.0},
                )
            )
            stack.enter_context(patch.object(sc, "check_stage2", return_value=stage2_result))
            stack.enter_context(patch.object(sc, "check_stage4", return_value=stage4_result))
            stack.enter_context(
                patch("engine.scan_cycle._passes_freshness_gate", return_value=freshness_result)
            )
            stack.enter_context(
                patch(
                    "engine.scan_cycle._apply_freshness_live_data_overrides",
                    AsyncMock(side_effect=lambda ticker, snap, **kwargs: snap),
                )
            )
            stack.enter_context(
                patch(
                    "engine.scan_cycle._evaluate_intraday_recovery_breakout",
                    AsyncMock(return_value=recovery_breakout_result),
                )
            )
            stack.enter_context(
                patch(
                    "engine.scan_cycle._evaluate_core_intraday_structure_override",
                    AsyncMock(return_value=core_intraday_structure_result),
                )
            )
            stack.enter_context(
                patch.object(sc.execution_broker, "get_positions", AsyncMock(return_value=[]))
            )
            stack.enter_context(
                patch.object(
                    sc.execution_broker,
                    "get_account",
                    AsyncMock(return_value=SimpleNamespace(equity=100000.0)),
                )
            )
            mock_signal_gate = stack.enter_context(
                patch.object(
                    sc.signal_gate,
                    "evaluate",
                    AsyncMock(return_value=gate_result),
                )
            )
            mock_ai_evaluate = stack.enter_context(
                patch.object(
                    sc.ai_verdict,
                    "evaluate",
                    AsyncMock(
                        return_value=SimpleNamespace(
                            conviction=ai_conviction,
                            recommendation="buy" if ai_conviction >= 50 else "avoid",
                            cost_usd=0.001,
                            reasoning="scenario test",
                            key_risk="none",
                        )
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.macro_filter,
                    "check",
                    AsyncMock(return_value=macro_result),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.portfolio_constructor,
                    "construct",
                    AsyncMock(return_value=allocations),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.monitoring_state,
                    "start_scan_cycle",
                    AsyncMock(return_value=123),
                )
            )
            mock_finish_cycle = stack.enter_context(
                patch.object(
                    sc.monitoring_state,
                    "finish_scan_cycle",
                    AsyncMock(),
                )
            )
            mock_send_summary = stack.enter_context(
                patch.object(
                    sc.telegram_alerter,
                    "send_scan_summary",
                    AsyncMock(),
                )
            )
            mock_get_flow_alerts = stack.enter_context(
                patch.object(
                    sc.unusual_whales,
                    "get_flow_alerts",
                    AsyncMock(return_value=flow_rows or []),
                )
            )
            mock_get_market_tide = stack.enter_context(
                patch.object(
                    sc.unusual_whales,
                    "get_market_tide",
                    AsyncMock(
                        return_value=[
                            {"net_call_premium": 2_000_000.0, "net_put_premium": -250_000.0}
                        ]
                    ),
                )
            )
            stack.enter_context(
                patch.object(sc.whale_engine, "should_run_trade_alerts", return_value=False)
            )
            stack.enter_context(
                patch.object(sc.whale_engine, "should_run_index_volume_alerts", return_value=False)
            )
            stack.enter_context(
                patch.object(sc.whale_engine, "should_run_filter", return_value=False)
            )
            stack.enter_context(patch.object(sc.event_bus, "publish", AsyncMock()))
            stack.enter_context(patch.object(sc.portfolio_risk, "update_positions", Mock()))
            stack.enter_context(
                patch.object(
                    sc.execution_service,
                    "execute",
                    AsyncMock(),
                )
            )

            await run_full_scan_cycle(deps)
    finally:
        sc.regime_classifier._current_regime = original_regime
        sc.regime_classifier._last_vix_bucket = original_bucket
        sc.regime_classifier._last_classification_reason = original_reason

    mock_finish_cycle.assert_awaited_once()
    assert mock_finish_cycle.await_args.kwargs["skipped_reason"] == expected_reason
    if mock_send_summary.await_count:
        assert mock_send_summary.await_args.kwargs["skipped_reason"] == expected_reason
        assert mock_send_summary.await_args.kwargs["trades_allocated"] == expected_trades_allocated
    return SimpleNamespace(
        deps=deps,
        mock_signal_gate=mock_signal_gate,
        mock_ai_evaluate=mock_ai_evaluate,
        mock_get_flow_alerts=mock_get_flow_alerts,
        mock_get_market_tide=mock_get_market_tide,
        mock_finish_cycle=mock_finish_cycle,
        mock_send_summary=mock_send_summary,
    )


SCENARIOS = [
    {
        "name": "stocks_no_candidates",
        "trade_mode": "stocks",
        "options_mode": "aggressive",
        "stage": "no_candidates",
        "expected_reason": "No candidates were available for this cycle.",
        "expected_trades_allocated": 0,
        "expect_telegram_summary": False,  # suppressed: no ai_approved, no trades
    },
    {
        "name": "stocks_no_minervini_matches",
        "trade_mode": "stocks",
        "options_mode": "aggressive",
        "stage": "no_qualified",
        "expected_reason": "No candidates had a clear Minervini directional thesis (S2 or S4).",
        "expected_trades_allocated": 0,
        "expect_telegram_summary": False,  # suppressed: no ai_approved, no trades
    },
    {
        "name": "stocks_gate_blocks_all",
        "trade_mode": "stocks",
        "options_mode": "aggressive",
        "stage": "gate_blocked",
        "expected_reason": "No signals passed the mechanical gate.",
        "expected_trades_allocated": 0,
        "expect_telegram_summary": False,  # suppressed: AI never ran, ai_approved=[]
    },
    {
        "name": "stocks_ai_rejects_all",
        "trade_mode": "stocks",
        "options_mode": "aggressive",
        "stage": "ai_rejected",
        "expected_reason": "AI did not approve any gated signals.",
        "expected_trades_allocated": 0,
        "expect_telegram_summary": False,  # suppressed: AI rejected all, ai_approved=[]
    },
    {
        "name": "stocks_macro_blocks_all",
        "trade_mode": "stocks",
        "options_mode": "aggressive",
        "stage": "macro_blocked",
        "expected_reason": "Macro filter blocked all AI-approved signals.",
        "direction_setup": "stage4",
        "expected_trades_allocated": 0,
        "expect_telegram_summary": True,  # AI approved signals → actionable (macro blocked them)
    },
    {
        "name": "stocks_allocated_but_execution_disabled",
        "trade_mode": "stocks",
        "options_mode": "aggressive",
        "stage": "allocated_off_hours",
        "expected_reason": "Execution disabled in off-hours test mode.",
        "expected_trades_allocated": 1,
        "expect_telegram_summary": True,  # trade allocated → actionable
    },
    {
        "name": "options_aggressive_no_candidates",
        "trade_mode": "options",
        "options_mode": "aggressive",
        "stage": "no_candidates",
        "expected_reason": "No candidates were available for this cycle.",
        "expected_trades_allocated": 0,
        "expect_telegram_summary": False,  # suppressed: no candidates at all
    },
    {
        "name": "options_aggressive_allocated_but_execution_disabled",
        "trade_mode": "options",
        "options_mode": "aggressive",
        "stage": "allocated_off_hours",
        "expected_reason": "Execution disabled in off-hours test mode.",
        "ai_conviction": 62,
        "expected_trades_allocated": 1,
        "expect_telegram_summary": True,  # trade allocated → actionable
    },
    {
        "name": "options_stable_ai_rejects_all",
        "trade_mode": "options",
        "options_mode": "stable",
        "stage": "ai_rejected",
        "expected_reason": "AI did not approve any gated signals.",
        "ai_conviction": 62,
        "expected_trades_allocated": 0,
        "expect_telegram_summary": False,  # suppressed: AI rejected all, ai_approved=[]
    },
    {
        "name": "options_stable_allocated_but_execution_disabled",
        "trade_mode": "options",
        "options_mode": "stable",
        "stage": "allocated_off_hours",
        "expected_reason": "Execution disabled in off-hours test mode.",
        "direction_setup": "stage4",
        "expected_trades_allocated": 1,
        "expect_telegram_summary": True,  # trade allocated → actionable
    },
]


@pytest.mark.parametrize("scenario", SCENARIOS, ids=[case["name"] for case in SCENARIOS])
@pytest.mark.asyncio
async def test_off_hours_dry_run_scenario_matrix(scenario):
    import engine.scan_cycle as sc

    original_regime = sc.regime_classifier._current_regime
    stage = scenario["stage"]
    direction_setup = scenario.get("direction_setup", "stage2")

    async def classify_side_effect(*args, **kwargs):
        sc.regime_classifier._current_regime = Regime.TRENDING
        return Regime.TRENDING

    async def fetch_side_effect(query: str, *args):
        if query == "SELECT ticker FROM instruments WHERE in_watchlist = true":
            if stage == "no_candidates":
                return []
            return [{"ticker": "PFE"}]
        if query == "SELECT instrument_id, ticker, gics_sector, beta_to_spy FROM instruments":
            return [
                {
                    "instrument_id": 1,
                    "ticker": "PFE",
                    "gics_sector": "Health Care",
                    "beta_to_spy": 0.8,
                }
            ]
        if query == "SELECT ticker, gics_sector FROM instruments":
            return [{"ticker": "PFE", "gics_sector": "Health Care"}]
        if "SELECT * FROM bars WHERE instrument_id = $1 AND timeframe = '1d'" in query:
            instrument_id = args[0]
            return _make_bar_rows(instrument_id, 260 if instrument_id == 999 else 252)
        raise AssertionError(f"Unexpected query: {query}")

    async def fetchrow_side_effect(query: str, *args):
        if "SELECT instrument_id FROM instruments WHERE ticker = 'SPY'" in query:
            return {"instrument_id": 999}
        if "SELECT COUNT(*) AS cnt, MAX(bar_time) AS last_bar" in query:
            # Return coverage indicating bars are already loaded (no warmup needed)
            from datetime import datetime

            return {"cnt": 252, "last_bar": datetime.now(UTC)}
        raise AssertionError(f"Unexpected fetchrow query: {query}")

    logger = Mock()
    logger.info = Mock()
    logger.warning = Mock()
    logger.error = Mock()

    deps = ScanCycleDependencies(
        ensure_db_ready=AsyncMock(return_value=True),
        enrich_candidate=AsyncMock(
            return_value={
                "price": 120.0,
                "analyst_consensus": {},
                "news_headlines": [],
                "sentiment_score": 0.0,
                "earnings_calendar": [],
            }
        ),
        build_risk_state=AsyncMock(
            return_value=RiskState(account_value=100000.0, account_peak=100000.0)
        ),
        fetch_live_option_quote=AsyncMock(),
        logger=logger,
        et=UTC,
        allow_execution=False,
    )

    stage0_tickers = [] if stage == "no_candidates" else ["PFE"]
    stage1_snapshots = (
        [] if stage == "no_candidates" else [{"ticker": "PFE", "last": 120.0, "volume": 2_000_000}]
    )
    if stage == "no_qualified":
        stage2_result = (False, ["not bullish"])
        stage4_result = (False, ["not bearish"])
    elif direction_setup == "stage4":
        stage2_result = (False, ["not bullish"])
        stage4_result = (True, [])
    else:
        stage2_result = (True, [])
        stage4_result = (False, ["not bearish"])
    gate_result = SimpleNamespace(
        passed=stage != "gate_blocked",
        checks_passed=["minervini_stage2", "rr_ratio (2.0:1)"] if stage != "gate_blocked" else [],
        checks_failed=["blocked by test"] if stage == "gate_blocked" else [],
    )
    ai_conviction = scenario.get("ai_conviction", 10 if stage == "ai_rejected" else 72)
    macro_result = SimpleNamespace(
        allowed=stage != "macro_blocked",
        reason="blocked by test" if stage == "macro_blocked" else "",
        size_multiplier=1.0,
    )
    allocations = [object()] if stage == "allocated_off_hours" else []

    try:
        with ExitStack() as stack:
            stack.enter_context(
                _temporary_trade_settings(
                    trade_mode=scenario["trade_mode"],
                    options_mode=scenario["options_mode"],
                )
            )
            stack.enter_context(
                _temporary_uw_primary_settings(
                    ai_verdict__paper_aggressive_mechanical_approval_enabled=False,
                    dealer_tape_flow__enabled=False,
                )
            )
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage0_scanner_discovery_details",
                    AsyncMock(
                        return_value={
                            "tickers": stage0_tickers,
                            "source_bucket_counts": {"top_perc_gain": len(stage0_tickers)},
                        }
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage1_snapshot_scan",
                    AsyncMock(return_value=stage1_snapshots),
                )
            )
            stack.enter_context(
                patch.object(sc.db, "fetch", AsyncMock(side_effect=fetch_side_effect))
            )
            stack.enter_context(
                patch.object(sc.db, "fetchrow", AsyncMock(side_effect=fetchrow_side_effect))
            )
            stack.enter_context(
                patch.object(
                    sc.regime_classifier,
                    "classify",
                    AsyncMock(side_effect=classify_side_effect),
                )
            )
            stack.enter_context(
                patch.object(
                    sc,
                    "compute_technical_features",
                    return_value={"atr_14": 5.0, "rsi_14": 60.0, "adx_14": 30.0},
                )
            )
            stack.enter_context(patch.object(sc, "check_stage2", return_value=stage2_result))
            stack.enter_context(patch.object(sc, "check_stage4", return_value=stage4_result))
            stack.enter_context(
                patch("engine.scan_cycle._passes_freshness_gate", return_value=(True, "mocked", {}))
            )
            stack.enter_context(
                patch(
                    "engine.scan_cycle._apply_freshness_live_data_overrides",
                    AsyncMock(side_effect=lambda ticker, snap, **kwargs: snap),
                )
            )
            stack.enter_context(
                patch.object(sc.execution_broker, "get_positions", AsyncMock(return_value=[]))
            )
            stack.enter_context(
                patch.object(
                    sc.execution_broker,
                    "get_account",
                    AsyncMock(return_value=SimpleNamespace(equity=100000.0)),
                )
            )
            mock_signal_gate = stack.enter_context(
                patch.object(
                    sc.signal_gate,
                    "evaluate",
                    AsyncMock(return_value=gate_result),
                )
            )
            mock_ai_evaluate = stack.enter_context(
                patch.object(
                    sc.ai_verdict,
                    "evaluate",
                    AsyncMock(
                        return_value=SimpleNamespace(
                            conviction=ai_conviction,
                            recommendation="buy" if ai_conviction >= 50 else "avoid",
                            cost_usd=0.001,
                            reasoning="scenario test",
                            key_risk="none",
                        )
                    ),
                )
            )
            mock_macro_check = stack.enter_context(
                patch.object(
                    sc.macro_filter,
                    "check",
                    AsyncMock(return_value=macro_result),
                )
            )
            mock_construct = stack.enter_context(
                patch.object(
                    sc.portfolio_constructor,
                    "construct",
                    AsyncMock(return_value=allocations),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.monitoring_state,
                    "start_scan_cycle",
                    AsyncMock(return_value=123),
                )
            )
            mock_finish_cycle = stack.enter_context(
                patch.object(
                    sc.monitoring_state,
                    "finish_scan_cycle",
                    AsyncMock(),
                )
            )
            mock_send_summary = stack.enter_context(
                patch.object(
                    sc.telegram_alerter,
                    "send_scan_summary",
                    AsyncMock(),
                )
            )
            stack.enter_context(patch.object(sc.event_bus, "publish", AsyncMock()))
            stack.enter_context(patch.object(sc.portfolio_risk, "update_positions", Mock()))
            mock_execute = stack.enter_context(
                patch.object(
                    sc.execution_service,
                    "execute",
                    AsyncMock(),
                )
            )

            await run_full_scan_cycle(deps)
    finally:
        sc.regime_classifier._current_regime = original_regime

    mock_execute.assert_not_awaited()
    if scenario["trade_mode"] == "options" and stage not in {"no_candidates", "no_qualified"}:
        # Off-hours scans still build a normalized 1-contract option exposure for the
        # Greek-aware precheck, which requires a preflight quote even though Step 10
        # execution remains disabled.
        deps.fetch_live_option_quote.assert_awaited_once()
    else:
        deps.fetch_live_option_quote.assert_not_awaited()
    if scenario["expect_telegram_summary"]:
        mock_send_summary.assert_awaited_once()
        assert mock_send_summary.await_args.kwargs["skipped_reason"] == scenario["expected_reason"]
        assert (
            mock_send_summary.await_args.kwargs["trades_allocated"]
            == scenario["expected_trades_allocated"]
        )
    else:
        mock_send_summary.assert_not_awaited()
    mock_finish_cycle.assert_awaited_once()
    assert mock_finish_cycle.await_args.kwargs["trades_executed_count"] == 0

    # AI verdict runs in all modes (aggressive and stable).
    if stage in {"no_candidates", "no_qualified"}:
        deps.enrich_candidate.assert_not_awaited()
        mock_signal_gate.assert_not_awaited()
        mock_ai_evaluate.assert_not_awaited()
        mock_macro_check.assert_not_awaited()
    elif stage == "gate_blocked":
        deps.enrich_candidate.assert_not_awaited()
        mock_signal_gate.assert_awaited_once()
        mock_ai_evaluate.assert_not_awaited()
        mock_macro_check.assert_not_awaited()
    elif stage == "ai_rejected":
        deps.enrich_candidate.assert_awaited_once()
        mock_signal_gate.assert_awaited_once()
        mock_ai_evaluate.assert_awaited_once()
        mock_macro_check.assert_not_awaited()
    elif stage == "macro_blocked":
        deps.enrich_candidate.assert_awaited_once()
        mock_signal_gate.assert_awaited_once()
        mock_ai_evaluate.assert_awaited_once()
        mock_macro_check.assert_awaited_once()
    elif stage == "allocated_off_hours":
        deps.enrich_candidate.assert_awaited_once()
        mock_signal_gate.assert_awaited_once()
        mock_ai_evaluate.assert_awaited_once()
        mock_macro_check.assert_awaited_once()

    if stage == "allocated_off_hours":
        mock_construct.assert_awaited_once()
    else:
        mock_construct.assert_not_awaited()
    if direction_setup == "stage4" and stage not in {"no_candidates", "no_qualified"}:
        gated_signal = mock_signal_gate.await_args.args[0]
        assert gated_signal.option_type.name == "PUT"
        if scenario["trade_mode"] == "options":
            assert gated_signal.direction.name == "LONG"
            assert gated_signal.thesis_direction.name == "SHORT"
            if stage in {"ai_rejected", "macro_blocked", "allocated_off_hours"}:
                trade_context = mock_ai_evaluate.await_args.kwargs["trade_context"]
                assert trade_context["thesis_direction"] == "short"
                assert trade_context["position_side"] == "long"
                assert trade_context["option_type"] == "put"
        else:
            assert gated_signal.direction.name == "SHORT"


@pytest.mark.asyncio
async def test_uw_flow_primary_flag_off_keeps_ambiguous_behavior_unchanged():
    flow_rows = [
        {
            "ticker": "PFE",
            "type": "call",
            "side": "ask",
            "total_premium": 1_500_000.0,
            "volume": 2_500,
            "open_interest": 1_000,
            "expiry": _uw_test_expiry(),
            "strike": 121.0,
        }
    ]

    result = await _run_uw_primary_cycle(
        enable_primary=False,
        enable_override=False,
        flow_rows=flow_rows,
        freshness_result=(True, "mocked", {}),
        ai_conviction=72,
        expected_reason="No candidates had a clear Minervini directional thesis (S2 or S4).",
        expected_trades_allocated=0,
    )

    result.mock_get_flow_alerts.assert_not_awaited()
    result.mock_get_market_tide.assert_not_awaited()
    result.deps.enrich_candidate.assert_not_awaited()
    result.mock_signal_gate.assert_not_awaited()
    result.mock_ai_evaluate.assert_not_awaited()


@pytest.mark.asyncio
async def test_strong_uw_flow_can_create_signal_when_minervini_is_ambiguous():
    result = await _run_uw_primary_cycle(
        enable_primary=True,
        enable_override=False,
        flow_rows=[
            {
                "ticker": "PFE",
                "type": "call",
                "side": "ask",
                "total_premium": 1_500_000.0,
                "volume": 2_500,
                "open_interest": 1_000,
                "expiry": _uw_test_expiry(),
                "strike": 121.0,
            }
        ],
        freshness_result=(True, "mocked", {}),
        ai_conviction=72,
        expected_reason="Execution disabled in off-hours test mode.",
        expected_trades_allocated=1,
    )

    result.mock_get_flow_alerts.assert_awaited_once()
    result.mock_signal_gate.assert_awaited_once()
    gated_signal = result.mock_signal_gate.await_args.args[0]
    assert gated_signal.option_type.name == "CALL"
    assert gated_signal.fingerprint["thesis_source"] == "uw_flow"
    assert gated_signal.fingerprint["bypass_minervini_gate"] is True
    assert gated_signal.fingerprint["flow_primary_reason_code"] == "flow_override_minervini"
    result.mock_ai_evaluate.assert_awaited_once()
    scan_summary = result.mock_finish_cycle.await_args.args[1]
    assert scan_summary["freshness_passed_clean_count"] == 1
    assert scan_summary["freshness_passed_override_count"] == 0
    assert scan_summary["freshness_passed_stacked_recovery_count"] == 0
    assert scan_summary["step2_qualified_count"] == 1


@pytest.mark.asyncio
async def test_weak_uw_flow_does_not_increase_trade_count():
    result = await _run_uw_primary_cycle(
        enable_primary=True,
        enable_override=False,
        flow_rows=[
            {
                "ticker": "PFE",
                "type": "call",
                "side": "ask",
                "total_premium": 250_000.0,
                "volume": 2_500,
                "open_interest": 1_000,
                "expiry": _uw_test_expiry(),
                "strike": 121.0,
            }
        ],
        freshness_result=(True, "mocked", {}),
        ai_conviction=72,
        expected_reason="No candidates had a clear directional thesis (Minervini S2/S4 or UW flow).",
        expected_trades_allocated=0,
    )

    result.mock_get_flow_alerts.assert_awaited_once()
    result.mock_signal_gate.assert_not_awaited()
    result.mock_ai_evaluate.assert_not_awaited()


@pytest.mark.asyncio
async def test_uw_flow_primary_still_respects_ai_avoid():
    result = await _run_uw_primary_cycle(
        enable_primary=True,
        enable_override=False,
        flow_rows=[
            {
                "ticker": "PFE",
                "type": "call",
                "side": "ask",
                "total_premium": 1_500_000.0,
                "volume": 2_500,
                "open_interest": 1_000,
                "expiry": _uw_test_expiry(),
                "strike": 121.0,
            }
        ],
        freshness_result=(True, "mocked", {}),
        ai_conviction=25,
        expected_reason="AI did not approve any gated signals.",
        expected_trades_allocated=0,
    )

    result.mock_signal_gate.assert_awaited_once()
    result.mock_ai_evaluate.assert_awaited_once()


@pytest.mark.asyncio
async def test_uw_flow_freshness_override_only_applies_when_enabled():
    flow_rows = [
        {
            "ticker": "PFE",
            "type": "call",
            "side": "ask",
            "total_premium": 1_500_000.0,
            "volume": 2_500,
            "open_interest": 1_000,
            "expiry": _uw_test_expiry(),
            "strike": 121.0,
        }
    ]
    freshness_meta = {"intraday_chg": 0.02, "break_distance_pct": 0.015}

    blocked = await _run_uw_primary_cycle(
        enable_primary=True,
        enable_override=False,
        flow_rows=flow_rows,
        freshness_result=(False, "stale CALL", freshness_meta),
        ai_conviction=72,
        expected_reason="No clear Minervini or UW flow candidates survived the freshness gate.",
        expected_trades_allocated=0,
        stage2_result=(True, []),
        stage4_result=(False, ["not bearish"]),
    )
    blocked.mock_signal_gate.assert_not_awaited()
    blocked.mock_ai_evaluate.assert_not_awaited()

    allowed = await _run_uw_primary_cycle(
        enable_primary=True,
        enable_override=True,
        flow_rows=flow_rows,
        freshness_result=(False, "stale CALL", freshness_meta),
        ai_conviction=72,
        expected_reason="Execution disabled in off-hours test mode.",
        expected_trades_allocated=1,
        stage2_result=(True, []),
        stage4_result=(False, ["not bearish"]),
    )
    allowed.mock_signal_gate.assert_awaited_once()
    gated_signal = allowed.mock_signal_gate.await_args.args[0]
    assert gated_signal.fingerprint["flow_primary_override_used"] == "freshness"


@pytest.mark.asyncio
async def test_uw_recovery_probe_can_stack_minervini_and_freshness_override():
    flow_rows = [
        {
            "ticker": "PFE",
            "type": "call",
            "side": "ask",
            "total_premium": 1_500_000.0,
            "volume": 2_500,
            "open_interest": 1_000,
            "expiry": _uw_test_expiry(),
            "strike": 121.0,
        }
    ]
    freshness_meta = {
        "intraday_chg": 0.02,
        "break_distance_pct": 0.015,
        "live_break_distance_pct": 0.015,
        "volume_ratio": 1.5,
    }

    allowed = await _run_uw_primary_cycle(
        enable_primary=True,
        enable_override=False,
        flow_rows=flow_rows,
        freshness_result=(False, "stale CALL", freshness_meta),
        ai_conviction=72,
        expected_reason="Execution disabled in off-hours test mode.",
        expected_trades_allocated=1,
        stage2_result=(False, ["not bullish"]),
        stage4_result=(False, ["not bearish"]),
        extra_setting_overrides={
            "uw__enable_recovery_probe_override": True,
            "uw__recovery_probe_min_confidence": 0.80,
            "uw__recovery_probe_size_multiplier": 0.33,
            "regime__enable_recovery_regime": True,
        },
    )

    allowed.mock_signal_gate.assert_awaited_once()
    gated_signal = allowed.mock_signal_gate.await_args.args[0]
    assert gated_signal.fingerprint["flow_primary_override_used"] == "minervini+freshness"
    assert gated_signal.fingerprint["flow_primary_reason_code"] == "flow_override_stacked_recovery"
    assert gated_signal.fingerprint["recovery_probe_active"] is True
    assert gated_signal.fingerprint["recovery_probe_size_multiplier"] == pytest.approx(0.33)
    scan_summary = allowed.mock_finish_cycle.await_args.args[1]
    assert scan_summary["freshness_passed_clean_count"] == 0
    assert scan_summary["freshness_passed_override_count"] == 0
    assert scan_summary["freshness_passed_stacked_recovery_count"] == 1
    assert scan_summary["step2_qualified_count"] == 1
    diagnostics = scan_summary["recovery_regime_diagnostics"]
    assert diagnostics["feature_enabled"] is True
    assert diagnostics["vix_bucket"] == "RECOVERY"
    assert diagnostics["intraday_session_label"] == "trend_up"
    assert diagnostics["recovery_regime_active"] is True
    assert diagnostics["activation_reason"] == "high_vol_recovery_conditions_met"


@pytest.mark.asyncio
async def test_recovery_diagnostics_are_populated_when_inactive():
    result = await _run_uw_primary_cycle(
        enable_primary=True,
        enable_override=False,
        flow_rows=None,
        freshness_result=(True, "mocked", {}),
        ai_conviction=72,
        expected_reason="No candidates had a clear directional thesis (Minervini S2/S4 or UW flow).",
        expected_trades_allocated=0,
    )

    scan_summary = result.mock_finish_cycle.await_args.args[1]
    diagnostics = scan_summary["recovery_regime_diagnostics"]
    assert diagnostics["feature_enabled"] is False
    assert diagnostics["recovery_regime_active"] is False
    assert diagnostics["inactive_reason"] == "feature_disabled"


@pytest.mark.asyncio
async def test_uw_recovery_probe_does_not_rescue_puts():
    flow_rows = [
        {
            "ticker": "PFE",
            "type": "put",
            "side": "bid",
            "total_premium": 1_500_000.0,
            "volume": 2_500,
            "open_interest": 1_000,
            "expiry": _uw_test_expiry(),
            "strike": 119.0,
        }
    ]
    freshness_meta = {
        "intraday_chg": -0.02,
        "break_distance_pct": 0.015,
        "live_break_distance_pct": 0.015,
        "volume_ratio": 1.5,
    }

    blocked = await _run_uw_primary_cycle(
        enable_primary=True,
        enable_override=False,
        flow_rows=flow_rows,
        freshness_result=(False, "stale PUT", freshness_meta),
        ai_conviction=72,
        expected_reason="No clear Minervini or UW flow candidates survived the freshness gate.",
        expected_trades_allocated=0,
        stage2_result=(False, ["not bullish"]),
        stage4_result=(False, ["not bearish"]),
        extra_setting_overrides={
            "uw__enable_recovery_probe_override": True,
            "regime__enable_recovery_regime": True,
        },
    )

    blocked.mock_signal_gate.assert_not_awaited()
    blocked.mock_ai_evaluate.assert_not_awaited()


@pytest.mark.asyncio
async def test_uw_recovery_probe_requires_recovery_regime():
    flow_rows = [
        {
            "ticker": "PFE",
            "type": "call",
            "side": "ask",
            "total_premium": 1_500_000.0,
            "volume": 2_500,
            "open_interest": 1_000,
            "expiry": _uw_test_expiry(),
            "strike": 121.0,
        }
    ]
    freshness_meta = {
        "intraday_chg": 0.02,
        "break_distance_pct": 0.015,
        "live_break_distance_pct": 0.015,
        "volume_ratio": 1.5,
    }

    blocked = await _run_uw_primary_cycle(
        enable_primary=True,
        enable_override=False,
        flow_rows=flow_rows,
        freshness_result=(False, "stale CALL", freshness_meta),
        ai_conviction=72,
        expected_reason="No clear Minervini or UW flow candidates survived the freshness gate.",
        expected_trades_allocated=0,
        stage2_result=(False, ["not bullish"]),
        stage4_result=(False, ["not bearish"]),
        extra_setting_overrides={
            "uw__enable_recovery_probe_override": True,
            "uw__recovery_probe_min_confidence": 0.80,
        },
    )

    blocked.mock_signal_gate.assert_not_awaited()
    blocked.mock_ai_evaluate.assert_not_awaited()


@pytest.mark.asyncio
async def test_uw_recovery_probe_requires_continuation_confirmation():
    flow_rows = [
        {
            "ticker": "PFE",
            "type": "call",
            "side": "ask",
            "total_premium": 1_500_000.0,
            "volume": 2_500,
            "open_interest": 1_000,
            "expiry": _uw_test_expiry(),
            "strike": 121.0,
        }
    ]
    freshness_meta = {
        "intraday_chg": 0.002,
        "break_distance_pct": 0.015,
        "live_break_distance_pct": 0.008,
        "volume_ratio": 1.1,
    }

    blocked = await _run_uw_primary_cycle(
        enable_primary=True,
        enable_override=False,
        flow_rows=flow_rows,
        freshness_result=(False, "late_after_breakout", freshness_meta),
        ai_conviction=72,
        expected_reason="No clear Minervini or UW flow candidates survived the freshness gate.",
        expected_trades_allocated=0,
        stage2_result=(False, ["not bullish"]),
        stage4_result=(False, ["not bearish"]),
        extra_setting_overrides={
            "uw__enable_recovery_probe_override": True,
            "uw__recovery_probe_min_confidence": 0.80,
            "uw__recovery_probe_size_multiplier": 0.33,
            "regime__enable_recovery_regime": True,
        },
    )

    blocked.mock_signal_gate.assert_not_awaited()
    blocked.mock_ai_evaluate.assert_not_awaited()


@pytest.mark.asyncio
async def test_uw_recovery_probe_can_use_intraday_recovery_breakout_confirmation():
    flow_rows = [
        {
            "ticker": "PFE",
            "type": "call",
            "side": "ask",
            "total_premium": 1_500_000.0,
            "volume": 2_500,
            "open_interest": 1_000,
            "expiry": _uw_test_expiry(),
            "strike": 121.0,
        }
    ]
    freshness_meta = {
        "intraday_chg": 0.002,
        "break_distance_pct": -0.08,
        "live_break_distance_pct": -0.07,
        "volume_ratio": 1.1,
    }

    allowed = await _run_uw_primary_cycle(
        enable_primary=True,
        enable_override=False,
        flow_rows=flow_rows,
        freshness_result=(False, "late_after_breakout", freshness_meta),
        recovery_breakout_result=(
            True,
            "prior-day high + VWAP recovery breakout confirmed",
            {
                "recovery_breakout_confirmed": True,
                "recovery_breakout_reason": "prior_day_high_vwap_reclaim",
                "recovery_breakout_prior_day_level": 120.5,
                "recovery_breakout_vwap": 119.8,
                "recovery_breakout_bar_volume_ratio": 1.3,
                "recovery_breakout_bar_close_fraction": 0.8,
            },
        ),
        ai_conviction=72,
        expected_reason="Execution disabled in off-hours test mode.",
        expected_trades_allocated=1,
        stage2_result=(False, ["not bullish"]),
        stage4_result=(False, ["not bearish"]),
        extra_setting_overrides={
            "uw__enable_recovery_probe_override": True,
            "uw__recovery_probe_min_confidence": 0.80,
            "uw__recovery_probe_size_multiplier": 0.33,
            "regime__enable_recovery_regime": True,
        },
    )

    allowed.mock_signal_gate.assert_awaited_once()
    gated_signal = allowed.mock_signal_gate.await_args.args[0]
    assert gated_signal.fingerprint["flow_primary_override_used"] == "minervini+freshness"
    assert gated_signal.fingerprint["recovery_probe_active"] is True
    assert gated_signal.fingerprint["recovery_breakout_confirmed"] is True
    assert gated_signal.fingerprint["recovery_breakout_reason"] == "prior_day_high_vwap_reclaim"


@pytest.mark.asyncio
async def test_uw_phase2_priority_does_not_rescue_freshness_rejects():
    flow_rows = [
        {
            "ticker": "PFE",
            "type": "call",
            "side": "ask",
            "total_premium": 1_500_000.0,
            "volume": 2_500,
            "open_interest": 1_000,
            "expiry": _uw_test_expiry(),
            "strike": 121.0,
        }
    ]
    freshness_meta = {"intraday_chg": 0.02, "break_distance_pct": 0.015}

    with patch("engine.scan_cycle._apply_uw_phase2_priority_ordering") as mock_phase2:
        result = await _run_uw_primary_cycle(
            enable_primary=True,
            enable_override=False,
            flow_rows=flow_rows,
            freshness_result=(False, "stale CALL", freshness_meta),
            ai_conviction=72,
            expected_reason="No clear Minervini or UW flow candidates survived the freshness gate.",
            expected_trades_allocated=0,
            stage2_result=(True, []),
            stage4_result=(False, ["not bearish"]),
            extra_setting_overrides={"uw__next_session_ai_budget_priority_enabled": True},
        )

    mock_phase2.assert_not_called()
    result.mock_signal_gate.assert_not_awaited()
    result.mock_ai_evaluate.assert_not_awaited()


@pytest.mark.asyncio
async def test_core_intraday_structure_override_can_rescue_stale_call():
    freshness_meta = {
        "intraday_chg": 0.004,
        "break_distance_pct": -0.02,
        "live_break_distance_pct": 0.012,
        "volume_ratio": 1.0,
    }

    allowed = await _run_uw_primary_cycle(
        enable_primary=False,
        enable_override=False,
        flow_rows=None,
        freshness_result=(False, "late_after_breakout", freshness_meta),
        core_intraday_structure_result=(
            True,
            "5m breakout structure confirmed",
            {
                "core_intraday_structure_confirmed": True,
                "core_intraday_structure_override_used": True,
                "core_intraday_structure_reason": "5m breakout structure confirmed",
                "core_intraday_structure_consecutive_closes": 1,
                "entry_lane": "intraday_structure_continuation",
            },
        ),
        ai_conviction=72,
        expected_reason="Execution disabled in off-hours test mode.",
        expected_trades_allocated=1,
        stage2_result=(True, []),
        stage4_result=(False, ["not bearish"]),
        extra_setting_overrides={"freshness_gate__core_intraday_structure_override_enabled": True},
    )

    allowed.mock_signal_gate.assert_awaited_once()
    gated_signal = allowed.mock_signal_gate.await_args.args[0]
    scan_summary = allowed.mock_finish_cycle.await_args.args[1]
    assert gated_signal.fingerprint["core_intraday_structure_confirmed"] is True
    assert gated_signal.fingerprint["core_intraday_structure_override_used"] is True
    assert gated_signal.fingerprint["entry_lane"] == "intraday_structure_continuation"
    assert scan_summary["core_intraday_structure_override_evaluated_count"] == 1
    assert scan_summary["core_intraday_structure_override_count"] == 1
    assert scan_summary["core_intraday_structure_override_reject_count"] == 0
    assert scan_summary["freshness_passed_override_count"] == 1
    assert scan_summary["freshness_passed_clean_count"] == 0


@pytest.mark.asyncio
async def test_core_intraday_structure_override_can_rescue_stale_put():
    freshness_meta = {
        "intraday_chg": -0.004,
        "break_distance_pct": -0.02,
        "live_break_distance_pct": 0.012,
        "volume_ratio": 1.0,
    }

    allowed = await _run_uw_primary_cycle(
        enable_primary=False,
        enable_override=False,
        flow_rows=None,
        freshness_result=(False, "late_after_breakdown", freshness_meta),
        core_intraday_structure_result=(
            True,
            "5m breakdown structure confirmed",
            {
                "core_intraday_structure_confirmed": True,
                "core_intraday_structure_override_used": True,
                "core_intraday_structure_reason": "5m breakdown structure confirmed",
                "core_intraday_structure_consecutive_closes": 2,
                "entry_lane": "intraday_structure_continuation",
            },
        ),
        ai_conviction=72,
        expected_reason="Execution disabled in off-hours test mode.",
        expected_trades_allocated=1,
        stage2_result=(False, ["not bullish"]),
        stage4_result=(True, []),
        extra_setting_overrides={"freshness_gate__core_intraday_structure_override_enabled": True},
    )

    allowed.mock_signal_gate.assert_awaited_once()
    gated_signal = allowed.mock_signal_gate.await_args.args[0]
    scan_summary = allowed.mock_finish_cycle.await_args.args[1]
    assert gated_signal.fingerprint["core_intraday_structure_confirmed"] is True
    assert gated_signal.fingerprint["core_intraday_structure_override_used"] is True
    assert gated_signal.fingerprint["entry_lane"] == "intraday_structure_continuation"
    assert scan_summary["core_intraday_structure_override_evaluated_count"] == 1
    assert scan_summary["core_intraday_structure_override_count"] == 1
    assert scan_summary["core_intraday_structure_override_reject_count"] == 0
    assert scan_summary["freshness_passed_override_count"] == 1


@pytest.mark.asyncio
async def test_core_intraday_structure_override_failure_keeps_late_setup_blocked():
    freshness_meta = {
        "intraday_chg": 0.004,
        "break_distance_pct": -0.02,
        "live_break_distance_pct": 0.012,
        "volume_ratio": 1.0,
    }

    blocked = await _run_uw_primary_cycle(
        enable_primary=False,
        enable_override=False,
        flow_rows=None,
        freshness_result=(False, "late_after_breakout", freshness_meta),
        core_intraday_structure_result=(
            False,
            "latest 5m breakout bar closed too weak",
            {
                "core_intraday_structure_confirmed": False,
                "core_intraday_structure_reason": "latest 5m breakout bar closed too weak",
                "core_intraday_structure_bar_close_fraction": 0.45,
                "core_intraday_structure_consecutive_closes": 0,
            },
        ),
        ai_conviction=72,
        expected_reason="No clear Minervini candidates survived the freshness gate.",
        expected_trades_allocated=0,
        stage2_result=(True, []),
        stage4_result=(False, ["not bearish"]),
        extra_setting_overrides={"freshness_gate__core_intraday_structure_override_enabled": True},
    )

    scan_summary = blocked.mock_finish_cycle.await_args.args[1]
    blocked.mock_signal_gate.assert_not_awaited()
    assert scan_summary["core_intraday_structure_override_evaluated_count"] == 1
    assert scan_summary["core_intraday_structure_override_count"] == 0
    assert scan_summary["core_intraday_structure_override_reject_count"] == 1
    assert scan_summary["freshness_blocked_count"] == 1
    assert scan_summary["freshness_block_reasons"]["late_after_breakout"] == 1
