"""Tests for engines.index_reaction.directional_spread_engine.

Covers strike selection, credit floor, width fitting, and the helper
`is_directional_spread_strategy`. The builders are pure functions over an
option-chain list — these tests construct the chain inline and verify the
chosen short/long strikes against the policy's buffer/max-distance bands.
"""

from __future__ import annotations

from datetime import date, datetime

import pytest

from engines.index_reaction.directional_spread_engine import (
    IndexDirectionalSpreadPolicy,
    build_bear_call_spread_candidate,
    build_bull_put_spread_candidate,
    is_directional_spread_strategy,
)
from engines.zero_dte.models import OptionChainQuote, StrategyType

_EXPIRY = date(2026, 5, 7)
_NOW = datetime(2026, 5, 7, 13, 30)


def _quote(right: str, strike: float, bid: float, ask: float) -> OptionChainQuote:
    return OptionChainQuote(
        option_symbol=f"SPY{_EXPIRY:%y%m%d}{right[0]}{int(strike*1000):08d}",
        right=right,
        strike=strike,
        expiry=_EXPIRY,
        bid=bid,
        ask=ask,
    )


def _spy_chain(spot: float = 720.0) -> list[OptionChainQuote]:
    """Build a 5-point-spaced SPY-like chain centered on `spot`.

    Premiums fall off with distance from spot, mimicking real option pricing.
    """
    chain: list[OptionChainQuote] = []
    # Strikes from spot-25 to spot+25 in 5-point steps.
    for offset in range(-25, 30, 5):
        strike = spot + offset
        # PUT premium: increases as strike rises toward/past spot
        if strike < spot:
            distance = spot - strike
            mid = max(0.10, 1.50 - 0.05 * distance)
        else:
            mid = 1.50 + 0.10 * (strike - spot)  # ITM put
        chain.append(_quote("PUT", strike, mid - 0.05, mid + 0.05))
        # CALL premium: increases as strike falls toward/past spot
        if strike > spot:
            distance = strike - spot
            mid = max(0.10, 1.50 - 0.05 * distance)
        else:
            mid = 1.50 + 0.10 * (spot - strike)  # ITM call
        chain.append(_quote("CALL", strike, mid - 0.05, mid + 0.05))
    return chain


_DEFAULT_POLICY = IndexDirectionalSpreadPolicy(
    execution_symbol="SPY",
    same_day_only=True,
    wing_width_points=5.0,
    min_credit=0.20,
    min_credit_width_ratio=0.0,  # disabled — these tests check strike selection, not ratio gate
    short_strike_buffer_pct=0.005,
    short_strike_max_distance_pct=0.025,
)


def test_bull_put_spread_picks_short_within_buffer_band():
    spot = 720.0
    chain = _spy_chain(spot)
    candidate = build_bull_put_spread_candidate(
        symbol="SPY",
        spot_price=spot,
        chain=chain,
        snapshot_time=_NOW,
        policy=_DEFAULT_POLICY,
    )
    assert candidate.strategy == StrategyType.PUT_CREDIT_SPREAD_0DTE
    assert len(candidate.legs) == 2
    short_put = next(leg for leg in candidate.legs if leg.leg_id == "short_put")
    long_put = next(leg for leg in candidate.legs if leg.leg_id == "long_put")
    # Short strike must be below spot - buffer (720 * 0.995 = 716.4)
    assert short_put.strike <= 716.4
    # And above spot - max_distance (720 * 0.975 = 702)
    assert short_put.strike >= 702.0
    # Long strike must be 5 points below short
    assert short_put.strike - long_put.strike == pytest.approx(5.0)
    # Credit must be above floor
    assert candidate.entry_net_credit >= _DEFAULT_POLICY.min_credit


def test_bear_call_spread_picks_short_within_buffer_band():
    spot = 720.0
    chain = _spy_chain(spot)
    candidate = build_bear_call_spread_candidate(
        symbol="SPY",
        spot_price=spot,
        chain=chain,
        snapshot_time=_NOW,
        policy=_DEFAULT_POLICY,
    )
    assert candidate.strategy == StrategyType.CALL_CREDIT_SPREAD_0DTE
    assert len(candidate.legs) == 2
    short_call = next(leg for leg in candidate.legs if leg.leg_id == "short_call")
    long_call = next(leg for leg in candidate.legs if leg.leg_id == "long_call")
    # Short strike must be above spot + buffer (720 * 1.005 = 723.6)
    assert short_call.strike >= 723.6
    # And below spot + max_distance (720 * 1.025 = 738)
    assert short_call.strike <= 738.0
    # Long strike must be 5 points above short
    assert long_call.strike - short_call.strike == pytest.approx(5.0)
    assert candidate.entry_net_credit >= _DEFAULT_POLICY.min_credit


def test_bull_put_legs_are_correctly_signed():
    candidate = build_bull_put_spread_candidate(
        symbol="SPY",
        spot_price=720.0,
        chain=_spy_chain(720.0),
        snapshot_time=_NOW,
        policy=_DEFAULT_POLICY,
    )
    short_put = next(leg for leg in candidate.legs if leg.leg_id == "short_put")
    long_put = next(leg for leg in candidate.legs if leg.leg_id == "long_put")
    assert short_put.action == "SELL"
    assert long_put.action == "BUY"
    assert short_put.right == "PUT"
    assert long_put.right == "PUT"


def test_bear_call_legs_are_correctly_signed():
    candidate = build_bear_call_spread_candidate(
        symbol="SPY",
        spot_price=720.0,
        chain=_spy_chain(720.0),
        snapshot_time=_NOW,
        policy=_DEFAULT_POLICY,
    )
    short_call = next(leg for leg in candidate.legs if leg.leg_id == "short_call")
    long_call = next(leg for leg in candidate.legs if leg.leg_id == "long_call")
    assert short_call.action == "SELL"
    assert long_call.action == "BUY"
    assert short_call.right == "CALL"
    assert long_call.right == "CALL"


def test_max_loss_equals_width_minus_credit():
    candidate = build_bull_put_spread_candidate(
        symbol="SPY",
        spot_price=720.0,
        chain=_spy_chain(720.0),
        snapshot_time=_NOW,
        policy=_DEFAULT_POLICY,
    )
    expected_max_loss = round(
        (candidate.width_points * 100.0) - (candidate.entry_net_credit * 100.0), 2
    )
    assert candidate.max_loss == expected_max_loss
    assert candidate.max_loss > 0


def test_bull_put_raises_when_no_strikes_in_band():
    """An empty/sparse chain should raise rather than fall back silently."""
    sparse_chain = [_quote("CALL", 720.0, 1.0, 1.1)]  # no puts at all
    with pytest.raises(ValueError, match="short_put"):
        build_bull_put_spread_candidate(
            symbol="SPY",
            spot_price=720.0,
            chain=sparse_chain,
            snapshot_time=_NOW,
            policy=_DEFAULT_POLICY,
        )


def test_bear_call_raises_when_no_strikes_in_band():
    sparse_chain = [_quote("PUT", 720.0, 1.0, 1.1)]
    with pytest.raises(ValueError, match="short_call"):
        build_bear_call_spread_candidate(
            symbol="SPY",
            spot_price=720.0,
            chain=sparse_chain,
            snapshot_time=_NOW,
            policy=_DEFAULT_POLICY,
        )


def test_min_credit_floor_excludes_thin_spreads():
    # Build a chain where strike spacing is fine but the put-side credit
    # drops below the floor — builder must reject rather than ship
    # something below min_credit.
    spot = 720.0
    chain: list[OptionChainQuote] = []
    for offset in range(-25, 30, 5):
        strike = spot + offset
        # Put premium ~0.10 across the board → spread credit < 0.20 floor
        chain.append(_quote("PUT", strike, 0.05, 0.15))
        chain.append(_quote("CALL", strike, 0.05, 0.15))
    with pytest.raises(ValueError, match="bull_put_spread"):
        build_bull_put_spread_candidate(
            symbol="SPY",
            spot_price=spot,
            chain=chain,
            snapshot_time=_NOW,
            policy=_DEFAULT_POLICY,
        )


def test_picks_highest_credit_short_strike_via_score():
    """Among candidate short strikes, the builder picks the best
    credit-per-width score — typically the closest-to-spot strike since
    premium falls off with distance."""
    candidate = build_bull_put_spread_candidate(
        symbol="SPY",
        spot_price=720.0,
        chain=_spy_chain(720.0),
        snapshot_time=_NOW,
        policy=_DEFAULT_POLICY,
    )
    short_put = next(leg for leg in candidate.legs if leg.leg_id == "short_put")
    # Since premium falls off with distance, the highest-score strike should
    # be near the buffer boundary (spot * 0.995 = 716.4 → strike 715 or
    # nearest-below).
    assert short_put.strike == 715.0


def test_is_directional_spread_strategy_recognizes_both_credit_spreads():
    assert is_directional_spread_strategy(StrategyType.PUT_CREDIT_SPREAD_0DTE) is True
    assert is_directional_spread_strategy(StrategyType.CALL_CREDIT_SPREAD_0DTE) is True
    assert is_directional_spread_strategy(StrategyType.IRON_CONDOR_0DTE) is False
    assert is_directional_spread_strategy(StrategyType.NO_TRADE) is False
    assert is_directional_spread_strategy(None) is False


def test_is_directional_spread_strategy_accepts_string_form():
    """Persisted candidate dicts carry the enum's `value` (string), not the
    enum instance. The helper must accept both."""
    assert is_directional_spread_strategy("put_credit_spread_0dte") is True
    assert is_directional_spread_strategy("call_credit_spread_0dte") is True
    assert is_directional_spread_strategy("iron_condor_0dte") is False
    assert is_directional_spread_strategy("definitely_not_a_strategy") is False


def test_is_directional_spread_strategy_handles_unknown_string_gracefully():
    """Unknown strings must not raise — they return False."""
    assert is_directional_spread_strategy("") is False
    assert is_directional_spread_strategy("garbage") is False


def test_credit_width_ratio_gate_rejects_thin_ratio():
    """A spread with credit below the ratio threshold is rejected even if
    the absolute min_credit would pass.

    At 5% ratio on a $5 spread, need $0.25. A chain yielding $0.15 credit
    ($0.15 / $5 = 3%) must fail the ratio check.
    """
    ratio_policy = IndexDirectionalSpreadPolicy(
        execution_symbol="SPY",
        same_day_only=True,
        wing_width_points=5.0,
        min_credit=0.10,  # absolute floor passes
        min_credit_width_ratio=0.05,  # 5% requires $0.25 on $5
        short_strike_buffer_pct=0.005,
        short_strike_max_distance_pct=0.025,
    )
    # Chain with thin premiums: ~$0.15 credit per spread
    spot = 720.0
    chain: list[OptionChainQuote] = []
    for offset in range(-25, 30, 5):
        strike = spot + offset
        # ~$0.15 mid — spread credit will be ~$0.10-$0.15, below 5% ratio
        chain.append(_quote("PUT", strike, 0.10, 0.20))
        chain.append(_quote("CALL", strike, 0.10, 0.20))
    with pytest.raises(ValueError, match="bull_put_spread"):
        build_bull_put_spread_candidate(
            symbol="SPY",
            spot_price=spot,
            chain=chain,
            snapshot_time=_NOW,
            policy=ratio_policy,
        )


def test_credit_width_ratio_gate_passes_adequate_ratio():
    """A spread with credit above the ratio threshold passes.

    At 5% ratio on $5 width, $0.30 credit (6%) should succeed.
    """
    ratio_policy = IndexDirectionalSpreadPolicy(
        execution_symbol="SPY",
        same_day_only=True,
        wing_width_points=5.0,
        min_credit=0.20,
        min_credit_width_ratio=0.05,
        short_strike_buffer_pct=0.005,
        short_strike_max_distance_pct=0.025,
    )
    # Use the standard chain which has healthy premiums
    candidate = build_bull_put_spread_candidate(
        symbol="SPY",
        spot_price=720.0,
        chain=_spy_chain(720.0),
        snapshot_time=_NOW,
        policy=ratio_policy,
    )
    # Credit / width must exceed 5%
    assert candidate.entry_net_credit / candidate.width_points >= 0.05


def test_default_ratio_is_five_percent():
    """The policy default ratio must be 0.05 (5%), not 0.15.

    0.15 was the original value but was unreachable in low-vol regimes —
    every historical directional spread had $0.10-$0.17 credit on $5 width.
    """
    policy = IndexDirectionalSpreadPolicy()
    assert policy.min_credit_width_ratio == 0.05
