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


def _make_policy(mode_name: str, **overrides) -> OptionsModePolicy:
    base = {
        "aggressive": {
            "mode_name": "aggressive",
            "max_risk_per_trade_pct": 0.02,
            "force_market_entry": False,
            "max_open_positions": 8,
            "max_per_sector": 2,
            "portfolio_beta_cap": 5.0,
            "min_dte": 5,
            "max_dte": 45,
            "preferred_dte_min": 10,
            "preferred_dte_max": 30,
            "delta_min": 0.25,
            "delta_max": 0.70,
            "target_delta": 0.45,
            "max_spread_pct": 0.10,
            "max_spread_abs_floor": 0.25,
            "max_spread_abs_mid_multiplier": 0.08,
            "min_open_interest": 250,
            "min_daily_volume": 50,
            "min_confirming_indicators": 1,
            "min_ai_conviction": 35,
            "min_underlying_price": 15.0,
            "min_underlying_adv20": 50_000_000.0,
            "max_strike_distance_pct": 0.15,
            "strike_distance_weight": 100,
            "dte_weight": 1.0,
            "delta_weight": 10,
            "spread_pct_weight": 10,
            "volume_penalty_no_print": 2.0,
            "position_size_multiplier": 1.0,
            "min_remaining_dte_exit": 5,
            "first_profit_trim_gain_pct": 0.15,
            "first_profit_trim_fraction": 1.0,
            "second_profit_trim_gain_pct": 0.35,
            "second_profit_trim_fraction": 0.50,
            "final_profit_exit_gain_pct": 1.00,
            "post_trim_giveback_exit_pct": 0.10,
            "low_dte_post_trim_giveback_exit_pct": 0.05,
        },
        "stable": {
            "mode_name": "stable",
            "max_risk_per_trade_pct": 0.01,
            "force_market_entry": False,
            "max_open_positions": 5,
            "max_per_sector": 2,
            "portfolio_beta_cap": 5.0,
            "min_dte": 14,
            "max_dte": 30,
            "preferred_dte_min": 18,
            "preferred_dte_max": 28,
            "delta_min": 0.30,
            "delta_max": 0.45,
            "target_delta": 0.35,
            "max_spread_pct": 0.08,
            "max_spread_abs_floor": 0.12,
            "max_spread_abs_mid_multiplier": 0.04,
            "min_open_interest": 1000,
            "min_daily_volume": 250,
            "min_confirming_indicators": 3,
            "min_ai_conviction": 65,
            "min_underlying_price": 20.0,
            "min_underlying_adv20": 100_000_000.0,
            "max_strike_distance_pct": 0.07,
            "strike_distance_weight": 120,
            "dte_weight": 1.5,
            "delta_weight": 12,
            "spread_pct_weight": 16,
            "volume_penalty_no_print": 4.0,
            "position_size_multiplier": 0.85,
            "min_remaining_dte_exit": 7,
            "first_profit_trim_gain_pct": 0.25,
            "first_profit_trim_fraction": 0.25,
            "second_profit_trim_gain_pct": 0.50,
            "second_profit_trim_fraction": 0.50,
            "final_profit_exit_gain_pct": 1.00,
            "post_trim_giveback_exit_pct": 0.12,
            "low_dte_post_trim_giveback_exit_pct": 0.08,
        },
    }[mode_name].copy()
    base.update(overrides)
    return OptionsModePolicy(**base)


def _make_snapshot(
    *,
    strike: float,
    expiry: date,
    bid: float,
    ask: float,
    delta: float,
    volume: int = 1000,
    open_interest: int | None = 2000,
    right: str = "C",
):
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
        open_interest=open_interest,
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

    custom_policy = _make_policy(
        "aggressive",
        max_dte=30,
        preferred_dte_min=18,
        preferred_dte_max=28,
        delta_min=0.30,
        delta_max=0.36,
        target_delta=0.35,
        max_spread_pct=0.10,
        max_spread_abs_floor=0.15,
        max_spread_abs_mid_multiplier=0.05,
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
    quote = await rp._fetch_live_option_quote(signal, 210.0, policy=custom_policy)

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


@pytest.mark.asyncio
async def test_aggressive_and_stable_choose_different_contracts(monkeypatch):
    import scripts.run_paper as rp

    signal = _make_signal()
    chain = [
        _make_snapshot(
            strike=210.0,
            expiry=date.today().fromordinal(date.today().toordinal() + 12),
            bid=3.00,
            ask=3.18,
            delta=0.48,
            volume=500,
        ),
        _make_snapshot(
            strike=210.0,
            expiry=date.today().fromordinal(date.today().toordinal() + 22),
            bid=3.00,
            ask=3.12,
            delta=0.35,
            volume=500,
        ),
    ]

    monkeypatch.setattr(
        rp,
        "market_data_provider",
        SimpleNamespace(
            provider_name="test-provider",
            get_option_chain=lambda ticker: _async_value(chain),
        ),
    )

    aggressive_quote = await rp._fetch_live_option_quote(
        signal,
        210.0,
        policy=_make_policy("aggressive"),
    )

    stable_quote = await rp._fetch_live_option_quote(
        signal,
        210.0,
        policy=_make_policy("stable"),
    )

    assert aggressive_quote is not None
    assert stable_quote is not None
    assert aggressive_quote.expiry != stable_quote.expiry
    assert aggressive_quote.delta == 0.48
    assert stable_quote.delta == 0.35


@pytest.mark.asyncio
async def test_aggressive_and_stable_weights_flip_winner_when_both_contracts_are_admissible(monkeypatch):
    import scripts.run_paper as rp

    signal = _make_signal()
    chain = [
        _make_snapshot(
            strike=210.0,
            expiry=date.today().fromordinal(date.today().toordinal() + 18),
            bid=3.00,
            ask=3.18,
            delta=0.44,
            volume=500,
            open_interest=2000,
        ),
        _make_snapshot(
            strike=210.0,
            expiry=date.today().fromordinal(date.today().toordinal() + 24),
            bid=3.00,
            ask=3.03,
            delta=0.35,
            volume=500,
            open_interest=2000,
        ),
    ]

    monkeypatch.setattr(
        rp,
        "market_data_provider",
        SimpleNamespace(
            provider_name="test-provider",
            get_option_chain=lambda ticker: _async_value(chain),
        ),
    )

    aggressive_quote = await rp._fetch_live_option_quote(
        signal,
        210.0,
        policy=_make_policy("aggressive"),
    )

    stable_quote = await rp._fetch_live_option_quote(
        signal,
        210.0,
        policy=_make_policy("stable"),
    )

    assert aggressive_quote is not None
    assert stable_quote is not None
    assert aggressive_quote.expiry != stable_quote.expiry
    assert aggressive_quote.delta == 0.44
    assert stable_quote.delta == 0.35


@pytest.mark.asyncio
async def test_fetch_live_option_quote_tolerates_missing_open_interest(monkeypatch):
    import scripts.run_paper as rp

    signal = _make_signal()
    near_expiry = date.today().fromordinal(date.today().toordinal() + 21)

    missing_oi = _make_snapshot(
        strike=210.0,
        expiry=near_expiry,
        bid=2.00,
        ask=2.10,
        delta=0.40,
        volume=800,
        open_interest=None,
    )

    monkeypatch.setattr(
        rp,
        "market_data_provider",
        SimpleNamespace(
            provider_name="test-provider",
            get_option_chain=lambda ticker: _async_value([missing_oi]),
        ),
    )

    quote = await rp._fetch_live_option_quote(signal, 210.0)

    assert quote is not None
    assert quote.open_interest == 0
    assert quote.delta == missing_oi.delta


@pytest.mark.asyncio
async def test_fetch_live_option_quote_tolerates_missing_volume_with_penalty(monkeypatch):
    import scripts.run_paper as rp

    signal = _make_signal()
    near_expiry = date.today().fromordinal(date.today().toordinal() + 21)

    no_print = _make_snapshot(
        strike=210.0,
        expiry=near_expiry,
        bid=2.00,
        ask=2.10,
        delta=0.40,
        volume=None,
        open_interest=2000,
    )

    monkeypatch.setattr(
        rp,
        "market_data_provider",
        SimpleNamespace(
            provider_name="test-provider",
            get_option_chain=lambda ticker: _async_value([no_print]),
        ),
    )

    quote = await rp._fetch_live_option_quote(signal, 210.0)

    assert quote is not None
    assert quote.volume == 0
    assert quote.delta == no_print.delta


@pytest.mark.asyncio
async def test_fetch_live_option_quote_prefers_printed_volume_over_no_print(monkeypatch):
    import scripts.run_paper as rp

    signal = _make_signal()
    near_expiry = date.today().fromordinal(date.today().toordinal() + 21)

    no_print = _make_snapshot(
        strike=210.0,
        expiry=near_expiry,
        bid=2.00,
        ask=2.10,
        delta=0.40,
        volume=None,
        open_interest=2000,
    )
    printed = _make_snapshot(
        strike=210.0,
        expiry=near_expiry,
        bid=2.00,
        ask=2.10,
        delta=0.40,
        volume=800,
        open_interest=2000,
    )

    monkeypatch.setattr(
        rp,
        "market_data_provider",
        SimpleNamespace(
            provider_name="test-provider",
            get_option_chain=lambda ticker: _async_value([no_print, printed]),
        ),
    )

    quote = await rp._fetch_live_option_quote(signal, 210.0)

    assert quote is not None
    assert quote.volume == printed.volume
    assert quote.delta == printed.delta


@pytest.mark.asyncio
async def test_fetch_live_option_quote_can_fall_back_to_printed_volume_when_open_interest_is_light(monkeypatch):
    import scripts.run_paper as rp

    signal = _make_signal()
    near_expiry = date.today().fromordinal(date.today().toordinal() + 21)

    low_oi = _make_snapshot(
        strike=210.0,
        expiry=near_expiry,
        bid=2.00,
        ask=2.10,
        delta=0.40,
        volume=800,
        open_interest=100,
    )

    monkeypatch.setattr(
        rp,
        "market_data_provider",
        SimpleNamespace(
            provider_name="test-provider",
            get_option_chain=lambda ticker: _async_value([low_oi]),
        ),
    )

    quote = await rp._fetch_live_option_quote(signal, 210.0)

    assert quote is not None
    assert quote.open_interest == low_oi.open_interest


@pytest.mark.asyncio
async def test_fetch_live_option_quote_can_fall_back_to_open_interest_when_volume_is_light(monkeypatch):
    import scripts.run_paper as rp

    signal = _make_signal()
    near_expiry = date.today().fromordinal(date.today().toordinal() + 21)

    low_volume = _make_snapshot(
        strike=210.0,
        expiry=near_expiry,
        bid=2.00,
        ask=2.10,
        delta=0.40,
        volume=49,
        open_interest=2000,
    )

    monkeypatch.setattr(
        rp,
        "market_data_provider",
        SimpleNamespace(
            provider_name="test-provider",
            get_option_chain=lambda ticker: _async_value([low_volume]),
        ),
    )

    quote = await rp._fetch_live_option_quote(signal, 210.0)

    assert quote is not None
    assert quote.volume == low_volume.volume


@pytest.mark.asyncio
async def test_aggressive_default_accepts_contract_stable_rejects_due_to_looser_bounds(monkeypatch):
    import scripts.run_paper as rp

    signal = _make_signal()
    candidate = _make_snapshot(
        strike=236.0,
        expiry=date.today().fromordinal(date.today().toordinal() + 42),
        bid=2.00,
        ask=2.18,
        delta=0.68,
        volume=60,
        open_interest=300,
    )

    monkeypatch.setattr(
        rp,
        "market_data_provider",
        SimpleNamespace(
            provider_name="test-provider",
            get_option_chain=lambda ticker: _async_value([candidate]),
        ),
    )

    aggressive_quote = await rp._fetch_live_option_quote(
        signal,
        210.0,
        policy=_make_policy("aggressive"),
    )
    stable_quote = await rp._fetch_live_option_quote(
        signal,
        210.0,
        policy=_make_policy("stable"),
    )

    assert aggressive_quote is not None
    assert aggressive_quote.delta == candidate.delta
    assert aggressive_quote.volume == candidate.volume
    assert stable_quote is None


@pytest.mark.asyncio
async def test_fetch_live_option_quote_rejects_contract_without_any_liquidity_signal(monkeypatch):
    import scripts.run_paper as rp

    signal = _make_signal()
    near_expiry = date.today().fromordinal(date.today().toordinal() + 21)

    empty = _make_snapshot(
        strike=210.0,
        expiry=near_expiry,
        bid=2.00,
        ask=2.10,
        delta=0.40,
        volume=0,
        open_interest=0,
    )

    monkeypatch.setattr(
        rp,
        "market_data_provider",
        SimpleNamespace(
            provider_name="test-provider",
            get_option_chain=lambda ticker: _async_value([empty]),
        ),
    )

    quote = await rp._fetch_live_option_quote(signal, 210.0)

    assert quote is None


@pytest.mark.asyncio
async def test_fetch_live_option_quote_uses_strike_distance_when_delta_is_missing(monkeypatch):
    import scripts.run_paper as rp

    signal = _make_signal()
    near_expiry = date.today().fromordinal(date.today().toordinal() + 21)

    no_delta = _make_snapshot(
        strike=210.0,
        expiry=near_expiry,
        bid=2.00,
        ask=2.10,
        delta=None,
        volume=80,
        open_interest=500,
    )

    monkeypatch.setattr(
        rp,
        "market_data_provider",
        SimpleNamespace(
            provider_name="test-provider",
            get_option_chain=lambda ticker: _async_value([no_delta]),
        ),
    )

    quote = await rp._fetch_live_option_quote(signal, 210.0)

    assert quote is not None
    assert quote.delta == 0.0


async def _async_value(value):
    return value
