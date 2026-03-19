from __future__ import annotations

from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from core.models import Direction, OptionType, Regime, Signal
from strategy.options_policy import OptionsModePolicy


def _make_signal() -> Signal:
    return Signal(
        instrument_id=1,
        ticker="AAPL",
        direction=Direction.LONG,
        option_type=OptionType.CALL,
        strike=210.0,
        expiry=date(2026, 4, 17),
        dte=21,
        ml_confidence=0.80,
        confirming_indicators=["rsi_14", "adx_14"],
        expected_return=0.08,
        risk_score=0.5,
        execution_cost=0.02,
        alpha_score=0.7,
        regime=Regime.TRENDING,
        signal_time=datetime.now(timezone.utc),
        fingerprint={"setup": "test"},
    )


def _make_snapshot(*, strike: float, expiry: date, bid: float, ask: float, delta: float, volume: int = 1000, right: str = "C"):
    return SimpleNamespace(
        contract=SimpleNamespace(
            strike=strike,
            expiry=expiry,
            right=right,
        ),
        bid=bid,
        ask=ask,
        delta=delta,
        volume=volume,
        open_interest=2000,
        last=(bid + ask) / 2,
        iv=0.30,
        gamma=0.02,
        theta=-0.08,
        vega=0.15,
    )


@pytest.mark.asyncio
async def test_fetch_live_option_quote_uses_policy_for_delta_and_dte(monkeypatch):
    import scripts.run_paper as rp

    signal = _make_signal()

    custom_policy = OptionsModePolicy(
        mode_name="aggressive",
        min_dte=7,
        max_dte=30,
        preferred_dte_min=18,
        preferred_dte_max=28,
        delta_min=0.30,
        delta_max=0.36,
        target_delta=0.35,
        max_spread_pct=0.10,
        max_spread_abs_floor=0.15,
        max_spread_abs_mid_multiplier=0.05,
        min_open_interest=500,
        min_daily_volume=100,
        min_confirming_indicators=2,
        min_ai_conviction=50,
        max_strike_distance_pct=0.10,
    )

    old_logic_winner_but_policy_rejects = _make_snapshot(
        strike=210.0,
        expiry=date.today().fromordinal(date.today().toordinal() + 21),
        bid=2.00,
        ask=2.10,
        delta=0.40,
    )
    selected = _make_snapshot(
        strike=210.0,
        expiry=date.today().fromordinal(date.today().toordinal() + 21),
        bid=2.00,
        ask=2.10,
        delta=0.35,
    )

    monkeypatch.setattr(
        rp,
        "market_data_provider",
        SimpleNamespace(
            provider_name="test-provider",
            get_option_chain=lambda ticker: _async_value([old_logic_winner_but_policy_rejects, selected]),
        ),
    )
    monkeypatch.setattr(rp, "resolve_options_policy", lambda **_: custom_policy)

    quote = await rp._fetch_live_option_quote(signal, 210.0)

    assert quote is not None
    assert quote.strike == selected.contract.strike
    assert quote.expiry == selected.contract.expiry
    assert quote.delta == selected.delta


@pytest.mark.asyncio
async def test_fetch_live_option_quote_preserves_current_default_behavior(monkeypatch):
    import scripts.run_paper as rp

    signal = _make_signal()
    near_expiry = date.today().fromordinal(date.today().toordinal() + 21)

    best = _make_snapshot(
        strike=210.0,
        expiry=near_expiry,
        bid=2.00,
        ask=2.10,
        delta=0.40,
    )
    too_wide = _make_snapshot(
        strike=210.0,
        expiry=near_expiry,
        bid=2.00,
        ask=2.60,
        delta=0.40,
    )

    monkeypatch.setattr(
        rp,
        "market_data_provider",
        SimpleNamespace(
            provider_name="test-provider",
            get_option_chain=lambda ticker: _async_value([too_wide, best]),
        ),
    )

    quote = await rp._fetch_live_option_quote(signal, 210.0)

    assert quote is not None
    assert quote.bid == best.bid
    assert quote.ask == best.ask
    assert quote.delta == best.delta


async def _async_value(value):
    return value
