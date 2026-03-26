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
    deps.fetch_live_option_quote.assert_not_awaited()
    if scenario.get("expect_telegram_summary", True):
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

    # Determine whether this scenario uses mechanical approval (paper aggressive options)
    # rather than AI-based approval.
    uses_mechanical_approval = (
        scenario["trade_mode"] == "options" and scenario["options_mode"] == "aggressive"
    )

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
        if uses_mechanical_approval:
            # Mechanical approval: no enrichment or AI call
            deps.enrich_candidate.assert_not_awaited()
            mock_signal_gate.assert_awaited_once()
            mock_ai_evaluate.assert_not_awaited()
            mock_macro_check.assert_not_awaited()
        else:
            deps.enrich_candidate.assert_awaited_once()
            mock_signal_gate.assert_awaited_once()
            mock_ai_evaluate.assert_awaited_once()
            mock_macro_check.assert_not_awaited()
    elif stage == "macro_blocked":
        if uses_mechanical_approval:
            deps.enrich_candidate.assert_not_awaited()
            mock_signal_gate.assert_awaited_once()
            mock_ai_evaluate.assert_not_awaited()
            mock_macro_check.assert_awaited_once()
        else:
            deps.enrich_candidate.assert_awaited_once()
            mock_signal_gate.assert_awaited_once()
            mock_ai_evaluate.assert_awaited_once()
            mock_macro_check.assert_awaited_once()
    elif stage == "allocated_off_hours":
        if uses_mechanical_approval:
            deps.enrich_candidate.assert_not_awaited()
            mock_signal_gate.assert_awaited_once()
            mock_ai_evaluate.assert_not_awaited()
            mock_macro_check.assert_awaited_once()
        else:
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
            if (
                stage in {"ai_rejected", "macro_blocked", "allocated_off_hours"}
                and not uses_mechanical_approval
            ):
                trade_context = mock_ai_evaluate.await_args.kwargs["trade_context"]
                assert trade_context["thesis_direction"] == "short"
                assert trade_context["position_side"] == "long"
                assert trade_context["option_type"] == "put"
        else:
            assert gated_signal.direction.name == "SHORT"
