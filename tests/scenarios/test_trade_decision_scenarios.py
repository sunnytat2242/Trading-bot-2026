from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from engine.whale_engine import WhaleReversalResult
from engines.options.models import MarketBias
from strategy.options_policy import resolve_options_policy
from tests.scenarios.helpers import (
    ScenarioConfig,
    ScenarioTickerConfig,
    bearish_features,
    bullish_features,
    make_ai_verdict,
    make_direction_decision,
    make_macro_result,
    make_option_quote,
    make_put_continuation_bar_rows,
    make_stage2_breakout_bar_rows,
    make_stage4_breakdown_bar_rows,
    run_scan_cycle_scenario,
)


def _contradictory_bearish_whale_data() -> dict[str, object]:
    return {
        "whale_data": {
            "npp_zscore": 2.2,
            "ncp_net": -45_000_000.0,
            "uwd_direction": "bearish",
            "flow_structure": "one_sided",
            "volume": 3_000,
            "open_interest": 1_000,
            "side": "ask",
            "is_multileg": False,
        }
    }


async def _run_late_contract_failure_scenario(
    *,
    name: str,
    ticker: str,
    option_quote,
):
    if option_quote is not None and hasattr(option_quote, "implied_vol"):
        option_quote.implied_vol = 0.0
    return await run_scan_cycle_scenario(
        ScenarioConfig(
            name=name,
            allow_execution=True,
            direction_decision=make_direction_decision(bias=MarketBias.NEUTRAL),
            tickers=(
                ScenarioTickerConfig(
                    ticker=ticker,
                    stage2_pass=True,
                    stage4_pass=False,
                    features=bullish_features(),
                    ai_verdict=make_ai_verdict(),
                    macro_result=make_macro_result(),
                    freshness_override=(True, "mocked freshness pass", {"bars_since_event": 1}),
                    option_quote=option_quote,
                    use_real_late_contract_check=True,
                ),
            ),
        )
    )


def _assert_late_contract_failure(trace, *, reason: str):
    assert trace.option_type == "CALL"
    assert trace.gate_result is not None and trace.gate_result.passed
    assert trace.macro_result is not None and trace.macro_result.allowed
    assert trace.macro_block_reason is None
    assert trace.whale_result is not None and trace.whale_result.reason == "no_whale_data"
    assert trace.whale_filter_blocked is False
    assert trace.allocated is True
    assert trace.executed is False
    assert trace.pre_execute_allowed is False
    assert trace.pre_execute_reason == reason
    assert trace.final_stage == "pre_execute_hook"
    assert trace.final_rejection_reason == reason


@pytest.mark.asyncio
async def test_stock_bearish_market_bullish_strong_stage4_still_takes_put():
    result = await run_scan_cycle_scenario(
        ScenarioConfig(
            name="stock_bearish_market_bullish_stage4",
            direction_decision=make_direction_decision(bias=MarketBias.BULLISH),
            tickers=(
                ScenarioTickerConfig(
                    ticker="XOM",
                    stage2_pass=False,
                    stage4_pass=True,
                    features=bearish_features(),
                    ai_verdict=make_ai_verdict(),
                    macro_result=make_macro_result(),
                    freshness_override=(True, "mocked freshness pass", {"bars_since_event": 1}),
                ),
            ),
        )
    )

    trace = result.trace("XOM")

    assert trace.option_type == "PUT"
    assert trace.is_reversal_trade is False
    assert trace.freshness_passed is True
    assert trace.gate_result is not None and trace.gate_result.passed
    assert trace.macro_result is not None and trace.macro_result.allowed
    assert trace.whale_result is not None and trace.whale_result.reason == "no_whale_data"
    assert trace.whale_filter_blocked is False
    assert trace.allocated is True
    assert trace.sizing_path == "normal"
    assert trace.ai_trade_context is not None
    assert trace.ai_trade_context["option_type"] == "put"
    assert trace.ai_trade_context["thesis_direction"] == "short"


@pytest.mark.asyncio
async def test_stock_bullish_market_bearish_strong_stage2_still_takes_call():
    result = await run_scan_cycle_scenario(
        ScenarioConfig(
            name="stock_bullish_market_bearish_stage2",
            direction_decision=make_direction_decision(bias=MarketBias.BEARISH),
            tickers=(
                ScenarioTickerConfig(
                    ticker="NVDA",
                    stage2_pass=True,
                    stage4_pass=False,
                    features=bullish_features(),
                    ai_verdict=make_ai_verdict(),
                    macro_result=make_macro_result(),
                    freshness_override=(True, "mocked freshness pass", {"bars_since_event": 1}),
                ),
            ),
        )
    )

    trace = result.trace("NVDA")

    assert trace.option_type == "CALL"
    assert trace.is_reversal_trade is False
    assert trace.freshness_passed is True
    assert trace.gate_result is not None and trace.gate_result.passed
    assert trace.macro_result is not None and trace.macro_result.allowed
    assert trace.whale_result is not None and trace.whale_result.reason == "no_whale_data"
    assert trace.allocated is True
    assert trace.sizing_path == "normal"
    assert trace.ai_trade_context is not None
    assert trace.ai_trade_context["option_type"] == "call"
    assert trace.ai_trade_context["thesis_direction"] == "long"


@pytest.mark.asyncio
async def test_real_bar_stage4_setup_still_routes_to_put_in_bullish_market_context():
    bars_rows = make_stage4_breakdown_bar_rows("SLB")
    latest_close = float(bars_rows[0]["close"])
    result = await run_scan_cycle_scenario(
        ScenarioConfig(
            name="real_bar_stage4_vs_bullish_market",
            direction_decision=make_direction_decision(bias=MarketBias.BULLISH),
            tickers=(
                ScenarioTickerConfig(
                    ticker="SLB",
                    stage2_pass=False,
                    stage4_pass=False,
                    snapshot_price=round(latest_close * 0.99, 2),
                    snapshot_volume=2_900_000,
                    bars_rows=bars_rows,
                    ai_verdict=make_ai_verdict(),
                    macro_result=make_macro_result(),
                    use_real_stage_checks=True,
                    use_real_features=True,
                ),
            ),
        )
    )

    trace = result.trace("SLB")

    assert trace.option_type == "PUT"
    assert trace.is_reversal_trade is False
    assert trace.signal is not None
    assert trace.signal.fingerprint["stage2"] is False
    assert trace.signal.fingerprint["stage4"] is True
    assert set(trace.signal.confirming_indicators) >= {
        "rsi_bearish",
        "macd_bearish",
        "adx_trending",
        "volume_surge",
    }
    assert trace.freshness_passed is True
    assert trace.freshness_reason is not None
    assert "fresh PUT breakdown confirmed" in trace.freshness_reason
    assert trace.gate_result is not None and trace.gate_result.passed
    assert trace.macro_result is not None and trace.macro_result.allowed
    assert trace.whale_result is not None and trace.whale_result.reason == "no_whale_data"
    assert trace.allocated is True
    assert trace.ai_trade_context is not None
    assert trace.ai_trade_context["option_type"] == "put"
    assert trace.ai_trade_context["thesis_direction"] == "short"


@pytest.mark.asyncio
async def test_real_bar_stage2_setup_still_routes_to_call_in_bearish_market_context():
    bars_rows = make_stage2_breakout_bar_rows("ANET")
    latest_close = float(bars_rows[0]["close"])
    stronger_breakout_close = round(latest_close * 1.02, 2)
    bars_rows[0]["close"] = stronger_breakout_close
    bars_rows[0]["open"] = stronger_breakout_close - 0.6
    bars_rows[0]["high"] = stronger_breakout_close + 0.7
    bars_rows[0]["low"] = stronger_breakout_close - 0.9
    result = await run_scan_cycle_scenario(
        ScenarioConfig(
            name="real_bar_stage2_vs_bearish_market",
            direction_decision=make_direction_decision(bias=MarketBias.BEARISH),
            tickers=(
                ScenarioTickerConfig(
                    ticker="ANET",
                    stage2_pass=False,
                    stage4_pass=False,
                    snapshot_price=round(stronger_breakout_close * 1.01, 2),
                    snapshot_volume=3_400_000,
                    bars_rows=bars_rows,
                    ai_verdict=make_ai_verdict(),
                    macro_result=make_macro_result(),
                    use_real_stage_checks=True,
                    use_real_features=True,
                    # Use IV close to synthetic HV (~11%) so EV proxy check passes.
                    option_quote=make_option_quote(
                        ticker="ANET",
                        underlying_price=round(stronger_breakout_close * 1.01, 2),
                        implied_vol=0.12,
                    ),
                ),
            ),
        )
    )

    trace = result.trace("ANET")

    assert trace.option_type == "CALL"
    assert trace.is_reversal_trade is False
    assert trace.signal is not None
    assert trace.signal.fingerprint["stage2"] is True
    assert trace.signal.fingerprint["stage4"] is False
    assert set(trace.signal.confirming_indicators) >= {
        "rsi_bullish",
        "macd_bullish",
        "adx_trending",
        "volume_surge",
    }
    assert trace.freshness_passed is True
    assert trace.freshness_reason is not None
    assert "fresh CALL breakout confirmed" in trace.freshness_reason
    assert trace.gate_result is not None and trace.gate_result.passed
    assert trace.macro_result is not None and trace.macro_result.allowed
    assert trace.whale_result is not None and trace.whale_result.reason == "no_whale_data"
    assert trace.allocated is True
    assert trace.ai_trade_context is not None
    assert trace.ai_trade_context["option_type"] == "call"
    assert trace.ai_trade_context["thesis_direction"] == "long"


@pytest.mark.asyncio
async def test_reversal_candidate_with_whale_confirm_stays_active_and_bypasses_normal_whale_filter():
    result = await run_scan_cycle_scenario(
        ScenarioConfig(
            name="reversal_confirm",
            direction_decision=make_direction_decision(
                bias=MarketBias.BULLISH,
                structural_bias=MarketBias.BEARISH,
                intraday_conflict=True,
                reversal_type="bounce",
            ),
            reversal_whale_result=WhaleReversalResult(
                verdict="confirm",
                reason="uw_reversal_confirmation",
                confidence=0.88,
            ),
            enable_reversal_confirmation=True,
            tickers=(
                ScenarioTickerConfig(
                    ticker="AAPL",
                    stage2_pass=True,
                    stage4_pass=False,
                    features=bullish_features(),
                    enrichment=_contradictory_bearish_whale_data(),
                    ai_verdict=make_ai_verdict(),
                    macro_result=make_macro_result(),
                    freshness_override=(
                        True,
                        "reversal freshness bypass telemetry",
                        {"bars_since_event": 2},
                    ),
                ),
            ),
        )
    )

    trace = result.trace("AAPL")

    assert result.scan_summary["reversal_mode_active"] is True
    assert result.scan_summary["reversal_whale_verdict"] == "confirm"
    assert trace.option_type == "CALL"
    assert trace.is_reversal_trade is True
    assert trace.gate_result is not None and trace.gate_result.passed
    assert trace.macro_result is not None and trace.macro_result.allowed
    assert trace.whale_result is not None and trace.whale_result.reason == "reversal_bypass"
    assert trace.whale_filter_blocked is False
    assert trace.allocated is True
    assert trace.sizing_path == "reversal"
    assert trace.signal is not None
    assert trace.signal.fingerprint["reversal_whale_verdict"] == "confirm"


@pytest.mark.asyncio
async def test_reversal_candidate_with_whale_veto_falls_back_to_normal_path():
    result = await run_scan_cycle_scenario(
        ScenarioConfig(
            name="reversal_veto_fallback",
            direction_decision=make_direction_decision(
                bias=MarketBias.BULLISH,
                structural_bias=MarketBias.BEARISH,
                intraday_conflict=True,
                reversal_type="bounce",
            ),
            reversal_whale_result=WhaleReversalResult(
                verdict="veto",
                reason="uw_reversal_contradiction",
                confidence=0.91,
            ),
            enable_reversal_confirmation=True,
            tickers=(
                ScenarioTickerConfig(
                    ticker="CVX",
                    stage2_pass=False,
                    stage4_pass=True,
                    features=bearish_features(),
                    ai_verdict=make_ai_verdict(),
                    macro_result=make_macro_result(),
                    freshness_override=(True, "mocked freshness pass", {"bars_since_event": 1}),
                ),
            ),
        )
    )

    trace = result.trace("CVX")

    assert result.scan_summary["reversal_mode_active"] is False
    assert result.scan_summary["reversal_whale_verdict"] == "veto"
    assert trace.option_type == "PUT"
    assert trace.is_reversal_trade is False
    assert trace.gate_result is not None and trace.gate_result.passed
    assert trace.whale_result is not None and trace.whale_result.reason == "no_whale_data"
    assert trace.allocated is True
    assert trace.sizing_path == "normal"


@pytest.mark.asyncio
async def test_reversal_candidate_with_whale_neutral_keeps_current_reversal_semantics():
    result = await run_scan_cycle_scenario(
        ScenarioConfig(
            name="reversal_neutral",
            direction_decision=make_direction_decision(
                bias=MarketBias.BULLISH,
                structural_bias=MarketBias.BEARISH,
                intraday_conflict=True,
                reversal_type="bounce",
            ),
            reversal_whale_result=WhaleReversalResult(
                verdict="neutral",
                reason="uw_reversal_neutral",
                confidence=0.52,
            ),
            enable_reversal_confirmation=True,
            tickers=(
                ScenarioTickerConfig(
                    ticker="META",
                    stage2_pass=True,
                    stage4_pass=False,
                    features=bullish_features(),
                    enrichment=_contradictory_bearish_whale_data(),
                    ai_verdict=make_ai_verdict(),
                    macro_result=make_macro_result(),
                    freshness_override=(
                        True,
                        "reversal freshness bypass telemetry",
                        {"bars_since_event": 2},
                    ),
                ),
            ),
        )
    )

    trace = result.trace("META")

    assert result.scan_summary["reversal_mode_active"] is True
    assert result.scan_summary["reversal_whale_verdict"] == "neutral"
    assert trace.option_type == "CALL"
    assert trace.is_reversal_trade is True
    assert trace.whale_result is not None and trace.whale_result.reason == "reversal_bypass"
    assert trace.gate_result is not None and trace.gate_result.passed
    assert trace.allocated is True
    assert trace.sizing_path == "reversal"
    assert trace.signal is not None
    assert trace.signal.fingerprint["reversal_whale_verdict"] == "neutral"


@pytest.mark.asyncio
async def test_strong_setup_with_missing_whale_data_is_not_killed():
    result = await run_scan_cycle_scenario(
        ScenarioConfig(
            name="missing_whale_data",
            direction_decision=make_direction_decision(bias=MarketBias.NEUTRAL),
            tickers=(
                ScenarioTickerConfig(
                    ticker="AMD",
                    stage2_pass=True,
                    stage4_pass=False,
                    features=bullish_features(),
                    ai_verdict=make_ai_verdict(),
                    macro_result=make_macro_result(),
                    enrichment={},
                    freshness_override=(True, "mocked freshness pass", {"bars_since_event": 1}),
                ),
            ),
        )
    )

    trace = result.trace("AMD")

    assert trace.option_type == "CALL"
    assert trace.is_reversal_trade is False
    assert trace.gate_result is not None and trace.gate_result.passed
    assert trace.macro_result is not None and trace.macro_result.allowed
    assert trace.whale_result is not None and trace.whale_result.reason == "no_whale_data"
    assert trace.whale_filter_blocked is False
    assert trace.allocated is True


@pytest.mark.asyncio
async def test_whale_contradiction_blocks_otherwise_valid_trade():
    result = await run_scan_cycle_scenario(
        ScenarioConfig(
            name="whale_contradiction_block",
            direction_decision=make_direction_decision(bias=MarketBias.NEUTRAL),
            tickers=(
                ScenarioTickerConfig(
                    ticker="SHOP",
                    stage2_pass=True,
                    stage4_pass=False,
                    features=bullish_features(),
                    enrichment=_contradictory_bearish_whale_data(),
                    ai_verdict=make_ai_verdict(),
                    macro_result=make_macro_result(),
                    freshness_override=(True, "mocked freshness pass", {"bars_since_event": 1}),
                ),
            ),
        )
    )

    trace = result.trace("SHOP")

    assert trace.option_type == "CALL"
    assert trace.is_reversal_trade is False
    assert trace.sizing_path == "normal"
    assert trace.gate_result is not None and trace.gate_result.passed
    assert trace.macro_result is not None and trace.macro_result.allowed
    assert trace.whale_result is not None and trace.whale_result.reason == "flow_contradiction"
    assert trace.whale_filter_reason == "flow_contradiction"
    assert trace.whale_filter_reason != "reversal_bypass"
    assert trace.whale_filter_blocked is True
    assert trace.final_stage == "whale_filter"
    assert trace.final_rejection_reason == "flow_contradiction"
    assert trace.allocated is False
    assert result.skipped_reason == "Whale filter blocked all AI-approved signals."


@pytest.mark.asyncio
async def test_ai_semantic_drift_rejects_high_conviction_non_approval_label():
    result = await run_scan_cycle_scenario(
        ScenarioConfig(
            name="ai_semantic_drift",
            direction_decision=make_direction_decision(bias=MarketBias.NEUTRAL),
            tickers=(
                ScenarioTickerConfig(
                    ticker="SNOW",
                    stage2_pass=True,
                    stage4_pass=False,
                    features=bullish_features(),
                    ai_verdict=make_ai_verdict(
                        conviction=91,
                        recommendation="hold",
                        verdict="",
                        reasoning="label drifted away from buy semantics",
                    ),
                    macro_result=make_macro_result(),
                    freshness_override=(True, "mocked freshness pass", {"bars_since_event": 1}),
                ),
            ),
        )
    )

    trace = result.trace("SNOW")

    assert trace.option_type == "CALL"
    assert trace.gate_result is not None and trace.gate_result.passed
    assert trace.ai_verdict is not None and trace.ai_verdict.conviction == 91
    assert trace.ai_rejection_reason == "recommendation 'hold' is not an approval label"
    assert trace.final_stage == "ai_approval"
    assert trace.final_rejection_reason == "recommendation 'hold' is not an approval label"
    assert trace.macro_result is None
    assert trace.whale_result is None
    assert trace.allocated is False
    assert result.skipped_reason == "AI did not approve any gated signals."


@pytest.mark.asyncio
async def test_reversal_outside_allowed_time_window_is_blocked_at_gate():
    result = await run_scan_cycle_scenario(
        ScenarioConfig(
            name="reversal_outside_time_window",
            now_et=datetime(2026, 3, 30, 11, 5, tzinfo=ZoneInfo("America/New_York")),
            direction_decision=make_direction_decision(
                bias=MarketBias.BULLISH,
                structural_bias=MarketBias.BEARISH,
                intraday_conflict=True,
                reversal_type="bounce",
            ),
            reversal_whale_result=WhaleReversalResult(
                verdict="confirm",
                reason="uw_reversal_confirmation",
                confidence=0.89,
            ),
            enable_reversal_confirmation=True,
            tickers=(
                ScenarioTickerConfig(
                    ticker="META",
                    stage2_pass=True,
                    stage4_pass=False,
                    features=bullish_features(),
                    ai_verdict=make_ai_verdict(),
                    macro_result=make_macro_result(),
                    freshness_override=(
                        True,
                        "reversal freshness bypass telemetry",
                        {"bars_since_event": 2},
                    ),
                ),
            ),
        )
    )

    trace = result.trace("META")

    assert result.scan_summary["reversal_mode_active"] is True
    assert result.scan_summary["reversal_whale_verdict"] == "confirm"
    assert trace.option_type == "CALL"
    assert trace.is_reversal_trade is True
    assert trace.sizing_path == "reversal"
    assert trace.gate_result is not None and trace.gate_result.passed is False
    assert any("reversal_time_window" in item for item in trace.gate_result.checks_failed)
    assert trace.final_stage == "signal_gate"
    assert trace.final_rejection_reason is not None
    assert trace.final_rejection_reason.startswith("reversal_time_window:")
    assert trace.macro_result is None
    assert trace.whale_result is None
    assert trace.allocated is False
    assert result.skipped_reason == "No signals passed the mechanical gate."


@pytest.mark.asyncio
async def test_macro_approved_signal_can_fail_late_contract_quality_without_macro_whale_misattribution():
    result = await run_scan_cycle_scenario(
        ScenarioConfig(
            name="late_contract_quality_block",
            allow_execution=True,
            direction_decision=make_direction_decision(bias=MarketBias.NEUTRAL),
            tickers=(
                ScenarioTickerConfig(
                    ticker="MDB",
                    stage2_pass=True,
                    stage4_pass=False,
                    features=bullish_features(),
                    ai_verdict=make_ai_verdict(),
                    macro_result=make_macro_result(),
                    freshness_override=(True, "mocked freshness pass", {"bars_since_event": 1}),
                    option_quote=make_option_quote(
                        underlying_price=120.0,
                        implied_vol=2.0,
                    ),
                ),
            ),
        )
    )

    trace = result.trace("MDB")

    assert trace.option_type == "CALL"
    assert trace.gate_result is not None and trace.gate_result.passed
    assert trace.macro_result is not None and trace.macro_result.allowed
    assert trace.whale_result is not None and trace.whale_result.reason == "no_whale_data"
    assert trace.whale_filter_blocked is False
    assert trace.allocated is True
    assert trace.executed is False
    assert trace.final_stage == "contract_filter"
    assert trace.final_rejection_reason is not None
    assert "IV too expensive" in trace.final_rejection_reason
    assert trace.macro_block_reason is None
    assert trace.sizing_path == "normal"


@pytest.mark.asyncio
async def test_wide_spread_contract_is_rejected_late_with_explicit_reason():
    result = await _run_late_contract_failure_scenario(
        name="late_wide_spread_reject",
        ticker="CRM",
        option_quote=make_option_quote(
            ticker="CRM",
            underlying_price=120.0,
            bid=4.40,
            ask=5.60,
            volume=300,
            open_interest=1_200,
            delta=0.45,
        ),
    )

    trace = result.trace("CRM")

    # Wide spread is caught at the signal gate by _check_option_contract_quality,
    # which enforces spread limits before AI evaluation.
    assert trace.option_type == "CALL"
    assert trace.gate_result is not None and not trace.gate_result.passed
    assert "option_contract_quality: spread 24.0% > 10.0%" in trace.gate_result.checks_failed
    assert trace.allocated is False
    assert trace.executed is False
    assert trace.final_stage == "signal_gate"
    assert trace.final_rejection_reason == "option_contract_quality: spread 24.0% > 10.0%"


@pytest.mark.asyncio
async def test_low_open_interest_contract_is_rejected_late_with_explicit_reason():
    result = await _run_late_contract_failure_scenario(
        name="late_low_open_interest_reject",
        ticker="ADBE",
        option_quote=make_option_quote(
            ticker="ADBE",
            underlying_price=120.0,
            bid=4.95,
            ask=5.05,
            volume=300,
            open_interest=100,
            delta=0.45,
        ),
    )

    trace = result.trace("ADBE")

    _assert_late_contract_failure(
        trace,
        reason="open interest too low: 100 < 250",
    )


@pytest.mark.asyncio
async def test_low_volume_contract_is_rejected_late_with_explicit_reason():
    result = await _run_late_contract_failure_scenario(
        name="late_low_volume_reject",
        ticker="INTU",
        option_quote=make_option_quote(
            ticker="INTU",
            underlying_price=120.0,
            bid=4.95,
            ask=5.05,
            volume=10,
            open_interest=1_200,
            delta=0.45,
        ),
    )

    trace = result.trace("INTU")

    _assert_late_contract_failure(
        trace,
        reason="option volume too low: 10 < 50",
    )


@pytest.mark.asyncio
async def test_unusable_quote_is_rejected_late_with_explicit_reason():
    result = await _run_late_contract_failure_scenario(
        name="late_unusable_quote_reject",
        ticker="PANW",
        option_quote=make_option_quote(
            ticker="PANW",
            underlying_price=120.0,
            bid=0.0,
            ask=5.00,
            volume=300,
            open_interest=1_200,
            delta=0.45,
        ),
    )

    trace = result.trace("PANW")

    # bid=0 produces a 200% spread, which the gate catches via option_contract_quality
    # before reaching the pre-execute "invalid bid/ask" path.
    assert trace.option_type == "CALL"
    assert trace.gate_result is not None and not trace.gate_result.passed
    assert any("spread" in f for f in trace.gate_result.checks_failed)
    assert trace.allocated is False
    assert trace.executed is False
    assert trace.final_stage == "signal_gate"


@pytest.mark.asyncio
async def test_bad_delta_band_contract_is_rejected_late_with_explicit_reason():
    result = await _run_late_contract_failure_scenario(
        name="late_bad_delta_reject",
        ticker="ORCL",
        option_quote=make_option_quote(
            ticker="ORCL",
            underlying_price=120.0,
            bid=4.95,
            ask=5.05,
            volume=300,
            open_interest=1_200,
            delta=0.15,
        ),
    )

    trace = result.trace("ORCL")

    _assert_late_contract_failure(
        trace,
        reason="delta out of range: 0.15 not in [0.25, 0.70] (target 0.45)",
    )


@pytest.mark.asyncio
async def test_awkward_dte_contract_is_rejected_late_with_explicit_reason():
    quote_time = datetime(2026, 3, 30, 14, 0, tzinfo=UTC)
    result = await _run_late_contract_failure_scenario(
        name="late_bad_dte_reject",
        ticker="ZS",
        option_quote=make_option_quote(
            ticker="ZS",
            snapshot_time=quote_time,
            expiry=(quote_time + timedelta(days=7)).date(),
            underlying_price=120.0,
            bid=4.95,
            ask=5.05,
            volume=300,
            open_interest=1_200,
            delta=0.45,
        ),
    )

    trace = result.trace("ZS")

    # DTE=7 is caught by the scan-cycle DTE floor (enabled in paper settings,
    # floor=15) before reaching the pre-execute hook.
    assert trace.option_type == "CALL"
    assert trace.gate_result is not None and trace.gate_result.passed
    assert trace.allocated is True
    assert trace.executed is False
    assert trace.pre_execute_allowed is None
    assert trace.final_stage == "dte_floor"
    assert "DTE 7" in str(trace.final_rejection_reason)


@pytest.mark.asyncio
async def test_missing_required_option_greeks_blocks_at_gate_precheck():
    result = await run_scan_cycle_scenario(
        ScenarioConfig(
            name="missing_required_option_greeks",
            direction_decision=make_direction_decision(bias=MarketBias.NEUTRAL),
            tickers=(
                ScenarioTickerConfig(
                    ticker="DDOG",
                    stage2_pass=True,
                    stage4_pass=False,
                    features=bullish_features(),
                    ai_verdict=make_ai_verdict(),
                    macro_result=make_macro_result(),
                    freshness_override=(True, "mocked freshness pass", {"bars_since_event": 1}),
                    option_quote=make_option_quote(
                        underlying_price=120.0,
                        delta=0.55,
                        gamma=None,
                        vega=None,
                        available_greeks=("delta",),
                    ),
                    use_real_portfolio_check=True,
                ),
            ),
        )
    )

    trace = result.trace("DDOG")

    assert trace.option_type == "CALL"
    assert trace.gate_candidate_option_exposure is not None
    assert trace.gate_result is not None and trace.gate_result.passed is False
    assert any("portfolio_risk:" in item for item in trace.gate_result.checks_failed)
    assert trace.final_stage == "signal_gate"
    assert trace.final_rejection_reason is not None
    assert "candidate missing Greeks" in trace.final_rejection_reason
    assert trace.signal is not None
    assert "candidate missing Greeks" in trace.signal.fingerprint["portfolio_greek_block_reason"]
    assert trace.macro_result is None
    assert trace.whale_result is None
    assert trace.allocated is False
    assert result.skipped_reason == "No signals passed the mechanical gate."


@pytest.mark.asyncio
async def test_ai_approve_vs_reject_split_is_clean_with_identical_mechanical_inputs():
    base_ticker = dict(
        ticker="NOW",
        stage2_pass=True,
        stage4_pass=False,
        features=bullish_features(),
        macro_result=make_macro_result(),
        freshness_override=(True, "mocked freshness pass", {"bars_since_event": 1}),
    )

    approved_result = await run_scan_cycle_scenario(
        ScenarioConfig(
            name="ai_split_approved",
            enable_whale_filter=False,
            direction_decision=make_direction_decision(bias=MarketBias.NEUTRAL),
            tickers=(
                ScenarioTickerConfig(
                    **base_ticker,
                    ai_verdict=make_ai_verdict(
                        conviction=78,
                        recommendation="buy",
                        verdict="approve",
                        reasoning="AI approves the setup",
                    ),
                ),
            ),
        )
    )
    rejected_result = await run_scan_cycle_scenario(
        ScenarioConfig(
            name="ai_split_rejected",
            enable_whale_filter=False,
            direction_decision=make_direction_decision(bias=MarketBias.NEUTRAL),
            tickers=(
                ScenarioTickerConfig(
                    **base_ticker,
                    ai_verdict=make_ai_verdict(
                        conviction=78,
                        recommendation="buy",
                        verdict="reject",
                        reasoning="AI vetoed this setup",
                    ),
                ),
            ),
        )
    )

    approved = approved_result.trace("NOW")
    rejected = rejected_result.trace("NOW")

    assert approved.option_type == rejected.option_type == "CALL"
    assert approved.freshness_passed is True and rejected.freshness_passed is True
    assert approved.freshness_reason == rejected.freshness_reason == "mocked freshness pass"
    assert approved.gate_result is not None and approved.gate_result.passed is True
    assert rejected.gate_result is not None and rejected.gate_result.passed is True
    assert approved.sizing_path == rejected.sizing_path == "normal"
    assert approved.htf_penalty_applied == rejected.htf_penalty_applied
    assert approved.htf_penalty_multiplier == rejected.htf_penalty_multiplier
    assert not approved.whale_size_boost_applied
    assert not rejected.whale_size_boost_applied
    assert approved.whale_size_boost_multiplier == rejected.whale_size_boost_multiplier == 1.0
    assert not approved.vix_multiplier_effect_present
    assert not rejected.vix_multiplier_effect_present
    assert approved.vix_multiplier == rejected.vix_multiplier == 1.0
    assert approved.confirmation_multiplier_effect_present
    assert rejected.confirmation_multiplier_effect_present
    assert approved.confirmation_multiplier == rejected.confirmation_multiplier == 0.75

    assert approved.allocated is True
    assert approved.final_stage is None
    assert approved.macro_result is not None and approved.macro_result.allowed

    assert rejected.allocated is False
    assert rejected.final_stage == "ai_approval"
    assert rejected.ai_rejection_reason == "AI vetoed this setup"
    assert rejected.final_rejection_reason == "AI vetoed this setup"
    assert rejected.macro_result is None


@pytest.mark.asyncio
async def test_existing_reversal_open_and_second_same_cycle_reversal_hits_real_cap_view():
    aggressive_policy = replace(resolve_options_policy(), reversal_max_concurrent=2)
    result = await run_scan_cycle_scenario(
        ScenarioConfig(
            name="existing_and_same_cycle_reversal_cap",
            direction_decision=make_direction_decision(
                bias=MarketBias.BULLISH,
                structural_bias=MarketBias.BEARISH,
                intraday_conflict=True,
                reversal_type="bounce",
            ),
            reversal_whale_result=WhaleReversalResult(
                verdict="confirm",
                reason="uw_reversal_confirmation",
                confidence=0.87,
            ),
            enable_reversal_confirmation=True,
            options_policy_override=aggressive_policy,
            live_positions=(
                SimpleNamespace(
                    symbol="XOM260327C00157500",
                    asset_class="option",
                    qty=1,
                    avg_entry_price=4.2,
                ),
            ),
            open_reversal_tickers=frozenset({"XOM"}),
            tickers=(
                ScenarioTickerConfig(
                    ticker="AAPL",
                    stage2_pass=True,
                    stage4_pass=False,
                    features=bullish_features(),
                    ai_verdict=make_ai_verdict(),
                    macro_result=make_macro_result(),
                    freshness_override=(
                        True,
                        "reversal freshness bypass telemetry",
                        {"bars_since_event": 2},
                    ),
                ),
                ScenarioTickerConfig(
                    ticker="MSFT",
                    stage2_pass=True,
                    stage4_pass=False,
                    features=bullish_features(),
                    ai_verdict=make_ai_verdict(),
                    macro_result=make_macro_result(),
                    freshness_override=(
                        True,
                        "reversal freshness bypass telemetry",
                        {"bars_since_event": 2},
                    ),
                ),
            ),
        )
    )

    first = result.trace("AAPL")
    second = result.trace("MSFT")

    assert first.is_reversal_trade is True
    assert first.open_reversal_count_at_gate == 1
    assert first.gate_result is not None and first.gate_result.passed
    assert first.allocated is True

    assert second.is_reversal_trade is True
    assert second.open_reversal_count_at_gate == 2
    assert second.gate_result is not None and second.gate_result.passed is False
    assert any("reversal_max_concurrent" in item for item in second.gate_result.checks_failed)
    assert second.allocated is False


@pytest.mark.asyncio
async def test_strong_put_continuation_near_freshness_threshold_still_gets_through():
    result = await run_scan_cycle_scenario(
        ScenarioConfig(
            name="freshness_near_threshold_continuation",
            direction_decision=make_direction_decision(bias=MarketBias.NEUTRAL),
            tickers=(
                ScenarioTickerConfig(
                    ticker="PLTR",
                    stage2_pass=False,
                    stage4_pass=True,
                    snapshot_price=92.5,
                    snapshot_volume=500_000,
                    bars_rows=make_put_continuation_bar_rows("PLTR"),
                    features=bearish_features(),
                    ai_verdict=make_ai_verdict(),
                    macro_result=make_macro_result(),
                    option_quote=make_option_quote(underlying_price=92.5),
                ),
            ),
        )
    )

    trace = result.trace("PLTR")

    assert trace.freshness_passed is True
    assert trace.freshness_reason is not None
    assert "fresh PUT continuation confirmed" in trace.freshness_reason
    assert trace.freshness_meta["put_continuation_exception_used"] is True
    assert trace.option_type == "PUT"
    assert trace.is_reversal_trade is False
    assert trace.gate_result is not None and trace.gate_result.passed
    assert trace.macro_result is not None and trace.macro_result.allowed
    assert trace.whale_result is not None and trace.whale_result.reason == "no_whale_data"
    assert trace.allocated is True
