from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.models import Direction, OptionType, Regime, RiskState, Signal
from engine.scan_cycle import _apply_whale_filter_to_macro_passed
from strategy.portfolio_constructor import portfolio_constructor
from strategy.whale_filter import (
    classify_market_tide_bias,
    evaluate_primary_flow_signal,
    evaluate_whale_filter,
)


def _make_signal(
    ticker: str = "AAPL",
    *,
    option_type: OptionType = OptionType.CALL,
    is_reversal_trade: bool = False,
) -> Signal:
    thesis_direction = Direction.LONG if option_type == OptionType.CALL else Direction.SHORT
    return Signal(
        instrument_id=1,
        ticker=ticker,
        direction=Direction.LONG,
        option_type=option_type,
        strike=150.0,
        expiry=datetime.now(UTC).date() + timedelta(days=21),
        dte=21,
        ml_confidence=0.8,
        confirming_indicators=["adx", "rsi"],
        expected_return=0.12,
        risk_score=0.4,
        execution_cost=0.02,
        alpha_score=0.0,
        regime=Regime.TRENDING,
        fingerprint={
            "gics_sector": "Technology",
            "beta": 1.0,
            "is_reversal_trade": is_reversal_trade,
        },
        signal_time=datetime.now(UTC),
        thesis_direction=thesis_direction,
    )


def _valid_whale_data(**overrides) -> dict[str, object]:
    data: dict[str, object] = {
        "ncp_net": 30_000_000.0,
        "npp_zscore": 1.8,
        "uwd_direction": "bullish",
        "flow_structure": "one_sided",
        "volume": 1_500,
        "open_interest": 1_000,
        "side": "ask",
        "is_multileg": False,
    }
    data.update(overrides)
    return data


def _primary_flow_row(**overrides) -> dict[str, object]:
    row: dict[str, object] = {
        "ticker": "AAPL",
        "type": "call",
        "side": "ask",
        "total_premium": 1_250_000.0,
        "volume": 2_000,
        "open_interest": 1_000,
        "expiry": "2026-04-17",
        "strike": 190.0,
    }
    row.update(overrides)
    return row


def _macro_tuple(signal: Signal, enrichment: dict | None = None) -> tuple:
    return (
        signal,
        SimpleNamespace(conviction=70),
        enrichment or {},
        1.0,
        None,
    )


def _empty_scan_summary() -> dict[str, object]:
    return {
        "hard_block_audit": {
            "by_category": {},
            "by_stage": {},
            "by_reason": {},
        }
    }


def test_whale_filter_allows_weak_flow_without_impact():
    result = evaluate_whale_filter(
        SimpleNamespace(direction="CALL"),
        _valid_whale_data(npp_zscore=0.7),
    )

    assert result.allow is True
    assert result.score_adjust == 0
    assert result.trade_score == 0
    assert result.reason == "weak_flow"


def test_whale_filter_ignores_likely_closing_flow():
    result = evaluate_whale_filter(
        SimpleNamespace(direction="CALL"),
        _valid_whale_data(volume=1_000, open_interest=1_000),
    )

    assert result.allow is True
    assert result.reason == "likely_closing_flow"
    assert result.score_adjust == 0


def test_whale_filter_prefers_native_opening_flags_when_enabled():
    result = evaluate_whale_filter(
        SimpleNamespace(direction="CALL"),
        _valid_whale_data(
            volume=1_000,
            open_interest=1_000,
            all_opening_trades="true",
            uwd_direction="mixed",
            ncp_net=5_000_000.0,
        ),
        prefer_native_opening_signals=True,
    )

    assert result.allow is True
    assert result.reason == "flow_ok"
    assert result.score_adjust == 0


def test_whale_filter_can_disable_native_opening_preference():
    result = evaluate_whale_filter(
        SimpleNamespace(direction="CALL"),
        _valid_whale_data(
            volume=1_000,
            open_interest=1_000,
            all_opening_trades="true",
            uwd_direction="mixed",
            ncp_net=5_000_000.0,
        ),
        prefer_native_opening_signals=False,
    )

    assert result.allow is True
    assert result.reason == "likely_closing_flow"
    assert result.score_adjust == 0


def test_whale_filter_native_false_overrides_fallback_opening_heuristic():
    result = evaluate_whale_filter(
        SimpleNamespace(direction="CALL"),
        _valid_whale_data(
            volume=1_500,
            open_interest=1_000,
            all_opening_trades="false",
            uwd_direction="mixed",
            ncp_net=5_000_000.0,
        ),
        prefer_native_opening_signals=True,
    )

    assert result.allow is True
    assert result.reason == "likely_closing_flow"
    assert result.score_adjust == 0


def test_whale_filter_ignores_multileg_flow():
    result = evaluate_whale_filter(
        SimpleNamespace(direction="CALL"),
        _valid_whale_data(is_multileg=True),
    )

    assert result.allow is True
    assert result.reason == "multileg_uncertain"
    assert result.score_adjust == 0


def test_whale_filter_blocks_high_zscore_when_multileg_status_is_unknown():
    whale_data = _valid_whale_data()
    whale_data.pop("is_multileg")

    result = evaluate_whale_filter(
        SimpleNamespace(direction="CALL"),
        whale_data,
    )

    assert result.allow is False
    assert result.reason == "multileg_unknown_high_zscore"
    assert result.score_adjust == 0


def test_whale_filter_allows_lower_conviction_flow_when_multileg_status_is_unknown():
    whale_data = _valid_whale_data(npp_zscore=1.5)
    whale_data.pop("is_multileg")

    result = evaluate_whale_filter(
        SimpleNamespace(direction="CALL"),
        whale_data,
    )

    assert result.allow is True
    assert result.reason == "flow_ok"


def test_whale_filter_allows_explicit_single_leg_flow_without_regression():
    result = evaluate_whale_filter(
        SimpleNamespace(direction="CALL"),
        _valid_whale_data(is_multileg=False),
    )

    assert result.allow is True
    assert result.reason == "flow_ok"


def test_whale_filter_ignores_bid_side_flow():
    result = evaluate_whale_filter(
        SimpleNamespace(direction="CALL"),
        _valid_whale_data(side="bid"),
    )

    assert result.allow is True
    assert result.reason == "not_aggressive"
    assert result.score_adjust == 0


def test_whale_filter_blocks_event_risk_flow():
    result = evaluate_whale_filter(
        SimpleNamespace(direction="CALL"),
        _valid_whale_data(npp_zscore=3.0, flow_structure="two_sided"),
    )

    assert result.allow is False
    assert result.reason == "event_risk_flow"
    assert result.score_adjust == 0


def test_whale_filter_blocks_call_when_strong_flow_contradicts():
    result = evaluate_whale_filter(
        SimpleNamespace(direction="CALL"),
        _valid_whale_data(uwd_direction="bearish"),
    )

    assert result.allow is False
    assert result.reason == "flow_contradiction"
    assert result.score_adjust == 0


def test_whale_filter_blocks_put_when_strong_flow_contradicts():
    result = evaluate_whale_filter(
        SimpleNamespace(direction="PUT"),
        _valid_whale_data(uwd_direction="bullish"),
    )

    assert result.allow is False
    assert result.reason == "flow_contradiction"
    assert result.score_adjust == 0


def test_whale_filter_adds_small_alignment_boost():
    result = evaluate_whale_filter(
        SimpleNamespace(direction="CALL"),
        _valid_whale_data(ncp_net=5_000_000.0, npp_zscore=1.0),
    )

    assert result.allow is True
    assert result.reason == "flow_ok"
    assert result.score_adjust == 5
    assert result.trade_score > 0


def test_primary_flow_signal_qualifies_strict_bullish_call():
    result = evaluate_primary_flow_signal(
        [_primary_flow_row()],
        underlying_price=185.0,
        current_date=date(2026, 3, 31),
    )

    assert result.qualifies is True
    assert result.reason_code == "flow_primary_signal_created"
    assert result.direction == "bullish"
    assert result.option_type == OptionType.CALL
    assert result.strong_premium is True
    assert result.confidence > 0.0


def test_primary_flow_signal_rejects_weak_flow():
    result = evaluate_primary_flow_signal(
        [_primary_flow_row(total_premium=250_000.0)],
        underlying_price=185.0,
        current_date=date(2026, 3, 31),
    )

    assert result.qualifies is False
    assert result.reason_code == "flow_rejected_low_quality"


def test_primary_flow_signal_combines_chunked_same_expiry_flow():
    result = evaluate_primary_flow_signal(
        [
            _primary_flow_row(total_premium=600_000.0, volume=650, open_interest=1_000),
            _primary_flow_row(
                total_premium=480_000.0,
                volume=500,
                open_interest=1_000,
                created_at="2026-03-31T14:01:00Z",
            ),
        ],
        underlying_price=185.0,
        current_date=date(2026, 3, 31),
    )

    assert result.qualifies is True
    assert result.reason_code == "flow_primary_signal_created"
    assert result.strong_premium is True
    assert result.premium == pytest.approx(1_080_000.0)


def test_primary_flow_signal_does_not_merge_different_expiry_chunks():
    result = evaluate_primary_flow_signal(
        [
            _primary_flow_row(total_premium=600_000.0, expiry="2026-04-17"),
            _primary_flow_row(
                total_premium=620_000.0,
                expiry="2026-05-15",
                created_at="2026-03-31T14:01:00Z",
            ),
        ],
        underlying_price=185.0,
        current_date=date(2026, 3, 31),
    )

    assert result.qualifies is True
    assert result.strong_premium is False
    assert result.premium == pytest.approx(620_000.0)


def test_primary_flow_signal_fails_closed_on_missing_required_fields():
    result = evaluate_primary_flow_signal(
        [_primary_flow_row(expiry="")],
        underlying_price=185.0,
        current_date=date(2026, 3, 31),
        flow_fail_closed_on_missing=True,
    )

    assert result.qualifies is False
    assert result.reason_code == "flow_missing_data_blocked"


def test_primary_flow_signal_blocks_conflicting_directions():
    result = evaluate_primary_flow_signal(
        [
            _primary_flow_row(type="call", side="ask", total_premium=1_500_000.0),
            _primary_flow_row(type="put", side="bid", total_premium=1_800_000.0, strike=180.0),
        ],
        underlying_price=185.0,
        current_date=date(2026, 3, 31),
        require_ask_side=False,
    )

    assert result.qualifies is False
    assert result.reason_code == "flow_conflict_blocked"


def test_primary_flow_signal_remains_strict_side_only_when_require_ask_side_disabled(
    monkeypatch, caplog
):
    import strategy.whale_filter as wf

    monkeypatch.setattr(wf, "_STRICT_PRIMARY_FLOW_SIDE_WARNING_EMITTED", False)

    with caplog.at_level("WARNING", logger="strategy.whale_filter"):
        result = evaluate_primary_flow_signal(
            [_primary_flow_row(side="bid")],
            underlying_price=185.0,
            current_date=date(2026, 3, 31),
            require_ask_side=False,
        )

    assert result.qualifies is False
    assert result.reason_code == "flow_rejected_low_quality"
    assert any("strict-side-only" in rec.message for rec in caplog.records)


def test_market_tide_bias_is_context_only_and_supportive():
    bias, reason = classify_market_tide_bias(
        [
            {"net_call_premium": 3_000_000.0, "net_put_premium": -500_000.0},
            {"net_call_premium": 2_500_000.0, "net_put_premium": -250_000.0},
        ],
        option_type=OptionType.CALL,
    )

    assert bias > 0.0
    assert reason == "market_tide_supportive"


def test_whale_filter_uses_configurable_strong_flow_threshold():
    result = evaluate_whale_filter(
        SimpleNamespace(direction="CALL"),
        _valid_whale_data(ncp_net=3_000_000.0, uwd_direction="bearish"),
        strong_ncp_net_threshold=1_000_000.0,
    )

    assert result.allow is False
    assert result.reason == "flow_contradiction"


def test_scan_cycle_whale_filter_bypasses_reversal_trades():
    signal = _make_signal("NVDA", option_type=OptionType.CALL, is_reversal_trade=True)
    logger = Mock()
    logger.info = Mock()

    filtered = _apply_whale_filter_to_macro_passed(
        [
            _macro_tuple(
                signal,
                {"whale_data": _valid_whale_data(uwd_direction="bearish")},
            )
        ],
        scan_summary=_empty_scan_summary(),
        logger=logger,
    )

    assert len(filtered) == 1
    assert signal.fingerprint["whale_filter_reason"] == "reversal_bypass"
    assert signal.fingerprint["whale_filter_allow"] is True
    assert signal.fingerprint["whale_score_adjust"] == 0


def test_scan_cycle_whale_filter_can_be_disabled(monkeypatch):
    import engine.scan_cycle as sc

    original_engine_enabled = sc.settings.whale_engine.enabled
    sc.settings.whale_engine.enabled = False
    signal = _make_signal("AAPL", option_type=OptionType.CALL, is_reversal_trade=False)
    logger = Mock()
    logger.info = Mock()

    try:
        filtered = [
            _macro_tuple(
                signal,
                {"whale_data": _valid_whale_data(uwd_direction="bearish")},
            )
        ]
        if sc.whale_engine.should_run_filter():
            filtered = _apply_whale_filter_to_macro_passed(
                filtered,
                scan_summary=_empty_scan_summary(),
                logger=logger,
            )
    finally:
        sc.settings.whale_engine.enabled = original_engine_enabled

    assert len(filtered) == 1
    assert "whale_filter_reason" not in signal.fingerprint


def test_scan_cycle_whale_filter_allows_normal_trade_without_conflict():
    signal = _make_signal("MSFT", option_type=OptionType.CALL, is_reversal_trade=False)
    logger = Mock()
    logger.info = Mock()
    scan_summary = _empty_scan_summary()

    filtered = _apply_whale_filter_to_macro_passed(
        [
            _macro_tuple(
                signal,
                {
                    "whale_data": _valid_whale_data(
                        ncp_net=5_000_000.0,
                        npp_zscore=1.2,
                        uwd_direction="mixed",
                    )
                },
            )
        ],
        scan_summary=scan_summary,
        logger=logger,
    )

    assert len(filtered) == 1
    assert signal.fingerprint["whale_filter_allow"] is True
    assert signal.fingerprint["whale_score_adjust"] == 0
    assert signal.fingerprint["whale_trade_score"] > 0
    assert signal.fingerprint["whale_size_boost_multiplier"] == 1.0
    assert signal.fingerprint["whale_filter_reason"] == "flow_ok"
    assert scan_summary["hard_block_audit"]["by_stage"] == {}


def test_scan_cycle_whale_filter_sets_paper_size_boost_when_enabled(monkeypatch):
    import engine.scan_cycle as sc

    signal = _make_signal("MSFT", option_type=OptionType.CALL, is_reversal_trade=False)
    logger = Mock()
    logger.info = Mock()
    scan_summary = _empty_scan_summary()

    original_mode = sc.settings.mode
    original_engine_enabled = sc.settings.whale_engine.enabled
    original_size_boost_enabled = sc.settings.whale_engine.paper_size_boost_enabled
    original_min_score = sc.settings.whale_engine.paper_size_boost_min_score
    original_aggressiveness = sc.settings.whale_engine.paper_size_boost_aggressiveness

    sc.settings.mode = "paper"
    sc.settings.whale_engine.enabled = True
    sc.settings.whale_engine.paper_size_boost_enabled = True
    sc.settings.whale_engine.paper_size_boost_min_score = 40
    sc.settings.whale_engine.paper_size_boost_aggressiveness = 1.0

    try:
        filtered = _apply_whale_filter_to_macro_passed(
            [
                _macro_tuple(
                    signal,
                    {"whale_data": _valid_whale_data()},
                )
            ],
            scan_summary=scan_summary,
            logger=logger,
        )
    finally:
        sc.settings.mode = original_mode
        sc.settings.whale_engine.enabled = original_engine_enabled
        sc.settings.whale_engine.paper_size_boost_enabled = original_size_boost_enabled
        sc.settings.whale_engine.paper_size_boost_min_score = original_min_score
        sc.settings.whale_engine.paper_size_boost_aggressiveness = original_aggressiveness

    assert len(filtered) == 1
    assert signal.fingerprint["whale_trade_score"] >= 40
    assert signal.fingerprint["whale_size_boost_multiplier"] > 1.0


@pytest.mark.asyncio
async def test_whale_score_adjust_changes_portfolio_ranking():
    portfolio_constructor.update_held_tickers(set())
    risk_state = RiskState(account_value=100_000, account_peak=100_000)
    lower_conviction_but_boosted = _make_signal("AMD", option_type=OptionType.CALL)
    lower_conviction_but_boosted.fingerprint["whale_score_adjust"] = 5
    higher_conviction_unboosted = _make_signal("ORCL", option_type=OptionType.CALL)

    results = await portfolio_constructor.construct(
        [
            (higher_conviction_unboosted, SimpleNamespace(conviction=70)),
            (lower_conviction_but_boosted, SimpleNamespace(conviction=40)),
        ],
        risk_state,
        account_value=100_000,
        max_risk_pct=0.02,
    )

    assert [result.ticker for result in results[:2]] == ["AMD", "ORCL"]
