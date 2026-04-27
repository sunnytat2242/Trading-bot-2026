from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from core.models import Direction, OptionQuote, OptionType, Regime, Signal
from engine.credit_spread_b2 import (
    evaluate_credit_spread_environment,
    select_credit_spread_contracts,
)


def _quote(
    strike: float,
    *,
    right: OptionType = OptionType.PUT,
    bid: float,
    ask: float,
    delta: float,
    volume: int = 1000,
    open_interest: int = 1000,
) -> OptionQuote:
    return OptionQuote(
        instrument_id=1,
        ticker="AMD",
        snapshot_time=datetime(2026, 4, 24, 15, 0, tzinfo=UTC),
        expiry=(datetime(2026, 4, 24, tzinfo=UTC) + timedelta(days=21)).date(),
        strike=strike,
        option_type=right,
        bid=bid,
        ask=ask,
        mid=(bid + ask) / 2.0,
        volume=volume,
        open_interest=open_interest,
        implied_vol=0.35,
        delta=delta,
        underlying_price=100.0,
    )


def _signal(**fingerprint_overrides) -> Signal:
    fingerprint = {
        "expression_type": "bull_put_spread",
        "expression_state": "late_stable",
        "entry_lane": "confirmed_continuation",
        "setup_type": "continuation",
        "bars_since_event": 3,
        "entry_intraday_chg": 0.006,
    }
    fingerprint.update(fingerprint_overrides)
    return Signal(
        instrument_id=1,
        ticker="AMD",
        direction=Direction.LONG,
        option_type=OptionType.CALL,
        strike=100.0,
        expiry=(datetime.now(UTC) + timedelta(days=21)).date(),
        dte=21,
        ml_confidence=0.7,
        confirming_indicators=[],
        expected_return=None,
        risk_score=0.2,
        execution_cost=1.0,
        alpha_score=0.7,
        regime=Regime.TRENDING,
        fingerprint=fingerprint,
        signal_time=datetime.now(UTC),
    )


def test_b2_environment_blocks_before_ranking_on_discovery_move():
    decision = evaluate_credit_spread_environment(
        sig=_signal(entry_intraday_chg=0.09),
        snapshot_price=100.0,
        hv_20=0.20,
        representative_iv=0.35,
        days_to_earnings=30,
    )

    assert decision.passed is False
    assert "spread_intraday_velocity_too_high" in decision.reason_codes
    assert decision.block_reason


def test_b2_selector_ranks_multiple_short_strikes_and_persists_metadata():
    sig = _signal()
    chain = [
        _quote(99, bid=1.60, ask=1.70, delta=-0.42),  # too much delta
        _quote(97, bid=1.20, ask=1.30, delta=-0.27),
        _quote(95, bid=0.45, ask=0.52, delta=-0.16),  # long for 100/95? no, candidate short too low
        _quote(92, bid=0.18, ask=0.22, delta=-0.08),
        _quote(90, bid=0.08, ask=0.10, delta=-0.04),
    ]

    selection = select_credit_spread_contracts(
        sig=sig,
        snapshot_price=100.0,
        chain=chain,
        spread_width=5.0,
        hv_20=0.20,
        days_to_earnings=30,
    )

    assert selection is not None
    assert selection.short_quote.strike == pytest.approx(97.0)
    assert selection.long_quote.strike == pytest.approx(92.0)
    assert selection.candidates_considered >= 2
    assert selection.net_credit == pytest.approx(1.20 - 0.22)
    assert sig.fingerprint["spread_environment_status"] == "passed"
    assert (
        sig.fingerprint["spread_short_leg_candidates_considered"] == selection.candidates_considered
    )
    assert sig.fingerprint["spread_selected_short_strike"] == pytest.approx(97.0)
    assert sig.fingerprint["spread_selected_short_delta"] == pytest.approx(0.27)
    assert sig.fingerprint["spread_selector_version"] == "b2_v1"


def test_b2_selector_returns_none_when_environment_blocks():
    sig = _signal(entry_intraday_chg=0.09)
    chain = [
        _quote(97, bid=1.20, ask=1.30, delta=-0.27),
        _quote(92, bid=0.18, ask=0.22, delta=-0.08),
    ]

    selection = select_credit_spread_contracts(
        sig=sig,
        snapshot_price=100.0,
        chain=chain,
        spread_width=5.0,
        hv_20=0.20,
        days_to_earnings=30,
    )

    assert selection is None
    assert sig.fingerprint["spread_environment_status"] == "blocked"
    assert sig.fingerprint["spread_short_leg_candidates_considered"] == 0
