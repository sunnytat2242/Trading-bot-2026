from contextlib import contextmanager
from datetime import UTC, date, datetime

import pytest

from config.settings import settings
from core.models import Direction, OptionType, Regime, RiskState, Signal
from risk.limits import resolve_active_portfolio_limits
from strategy.portfolio_constructor import portfolio_constructor


def _make_signal(
    ticker: str = "SPY",
    *,
    thesis_direction: Direction = Direction.LONG,
    option_type: OptionType = OptionType.CALL,
    sector: str = "ETF",
) -> Signal:
    return Signal(
        instrument_id=1,
        ticker=ticker,
        direction=Direction.LONG,
        option_type=option_type,
        strike=600.0,
        expiry=date(2026, 4, 17),
        dte=29,
        ml_confidence=0.8,
        confirming_indicators=["adx_bullish", "rsi_bullish"],
        expected_return=0.12,
        risk_score=0.4,
        execution_cost=0.02,
        alpha_score=0.9,
        regime=Regime.TRENDING,
        fingerprint={"gics_sector": sector, "beta": 1.0},
        signal_time=datetime.now(UTC),
        thesis_direction=thesis_direction,
    )


@contextmanager
def _temporary_trade_settings(*, trade_mode: str, options_mode: str, mode: str | None = None):
    original_trade_mode = settings.trade_mode
    original_options_mode = settings.options.options_mode
    original_mode = settings.mode
    settings.trade_mode = trade_mode
    settings.options.options_mode = options_mode
    if mode is not None:
        settings.mode = mode
    try:
        yield
    finally:
        settings.trade_mode = original_trade_mode
        settings.options.options_mode = original_options_mode
        settings.mode = original_mode


@pytest.mark.asyncio
async def test_portfolio_constructor_respects_explicit_max_risk_pct_override():
    portfolio_constructor.update_held_tickers(set())
    risk_state = RiskState(account_value=100_000, account_peak=100_000)
    approved = [(_make_signal(), type("Verdict", (), {"conviction": 70})())]

    results = await portfolio_constructor.construct(
        approved,
        risk_state,
        account_value=100_000,
        max_risk_pct=0.05,
    )

    assert len(results) == 1
    assert results[0].allocated_risk_budget == pytest.approx(5000.0)


@pytest.mark.asyncio
async def test_portfolio_constructor_applies_signal_macro_size_multiplier():
    portfolio_constructor.update_held_tickers(set())
    risk_state = RiskState(account_value=100_000, account_peak=100_000)
    signal = _make_signal()
    signal.fingerprint["macro_size_multiplier"] = 0.5

    results = await portfolio_constructor.construct(
        [(signal, type("Verdict", (), {"conviction": 70})())],
        risk_state,
        account_value=100_000,
        max_risk_pct=0.02,
    )

    assert len(results) == 1
    assert results[0].allocated_risk_budget == pytest.approx(1000.0)
    assert results[0].size_multiplier == pytest.approx(0.5)
    # Component fields: macro factor = 0.5, portfolio factor = 1.0 (no drawdown)
    assert results[0].macro_size_multiplier == pytest.approx(0.5)
    assert results[0].portfolio_size_multiplier == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_allocation_result_size_multiplier_components_are_correct_product():
    """size_multiplier must equal portfolio_size_multiplier × macro_size_multiplier."""
    from core.models import RiskState

    portfolio_constructor.update_held_tickers(set())
    signal = _make_signal()
    signal.fingerprint["macro_size_multiplier"] = 0.75
    # effective_size_multiplier defaults to 1.0 with no drawdown
    risk_state = RiskState(account_value=100_000, account_peak=100_000)

    results = await portfolio_constructor.construct(
        [(signal, type("Verdict", (), {"conviction": 70})())],
        risk_state,
        account_value=100_000,
        max_risk_pct=0.02,
    )

    assert len(results) == 1
    r = results[0]
    assert r.size_multiplier == pytest.approx(r.portfolio_size_multiplier * r.macro_size_multiplier)


@pytest.mark.asyncio
async def test_allocation_result_components_default_to_one_when_no_macro_adjustment():
    """Without a macro_size_multiplier fingerprint key, both components should be 1.0."""
    portfolio_constructor.update_held_tickers(set())
    risk_state = RiskState(account_value=100_000, account_peak=100_000)
    signal = _make_signal()  # no macro_size_multiplier in fingerprint

    results = await portfolio_constructor.construct(
        [(signal, type("Verdict", (), {"conviction": 70})())],
        risk_state,
        account_value=100_000,
        max_risk_pct=0.02,
    )

    assert len(results) == 1
    r = results[0]
    assert r.portfolio_size_multiplier == pytest.approx(1.0)
    assert r.macro_size_multiplier == pytest.approx(1.0)
    assert r.size_multiplier == pytest.approx(1.0)


def test_resolve_active_portfolio_limits_uses_aggressive_option_overrides():
    with _temporary_trade_settings(trade_mode="options", options_mode="aggressive"):
        limits = resolve_active_portfolio_limits()

    assert limits == (8, 2, 5.0)


def test_resolve_active_portfolio_limits_keeps_stock_limits_for_stocks():
    with _temporary_trade_settings(trade_mode="stocks", options_mode="aggressive"):
        limits = resolve_active_portfolio_limits()

    assert limits == (
        settings.risk.max_open_positions,
        settings.risk.max_per_sector,
        settings.risk.portfolio_beta_cap,
    )


@pytest.mark.asyncio
async def test_portfolio_constructor_uses_aggressive_open_position_override():
    portfolio_constructor.update_held_tickers(set())
    approved = [(_make_signal("QQQ"), type("Verdict", (), {"conviction": 70})())]
    risk_state = RiskState(
        account_value=100_000,
        account_peak=100_000,
        open_positions=7,
    )

    with _temporary_trade_settings(trade_mode="options", options_mode="aggressive"):
        results = await portfolio_constructor.construct(
            approved,
            risk_state,
            account_value=100_000,
            max_risk_pct=0.02,
        )

    assert len(results) == 1


@pytest.mark.asyncio
async def test_portfolio_constructor_paper_aggressive_still_respects_open_position_limit():
    portfolio_constructor.update_held_tickers(set())
    approved = [
        (_make_signal("QQQ"), type("Verdict", (), {"conviction": 70})()),
        (_make_signal("IWM"), type("Verdict", (), {"conviction": 68})()),
    ]
    risk_state = RiskState(
        account_value=100_000,
        account_peak=100_000,
        open_positions=8,
    )

    with _temporary_trade_settings(trade_mode="options", options_mode="aggressive", mode="paper"):
        results = await portfolio_constructor.construct(
            approved,
            risk_state,
            account_value=100_000,
            max_risk_pct=0.02,
        )

    assert results == []


@pytest.mark.asyncio
async def test_portfolio_constructor_paper_aggressive_skips_sector_cap_but_keeps_duplicates():
    portfolio_constructor.update_held_tickers({"QQQ"})
    approved = [
        (_make_signal("QQQ"), type("Verdict", (), {"conviction": 70})()),
        (_make_signal("IWM"), type("Verdict", (), {"conviction": 68})()),
    ]
    risk_state = RiskState(
        account_value=100_000,
        account_peak=100_000,
        open_positions=1,
        portfolio_beta=1.0,
        sector_exposure={"ETF": 2},
    )

    with _temporary_trade_settings(trade_mode="options", options_mode="aggressive", mode="paper"):
        results = await portfolio_constructor.construct(
            approved,
            risk_state,
            account_value=100_000,
            max_risk_pct=0.02,
        )

    assert [result.ticker for result in results] == ["IWM"]


@pytest.mark.asyncio
async def test_portfolio_constructor_paper_aggressive_skips_beta_cap():
    portfolio_constructor.update_held_tickers(set())
    approved = [(_make_signal("QQQ"), type("Verdict", (), {"conviction": 70})())]
    risk_state = RiskState(
        account_value=100_000,
        account_peak=100_000,
        open_positions=1,
        portfolio_beta=9.0,
        sector_exposure={"ETF": 1},
    )

    with _temporary_trade_settings(trade_mode="options", options_mode="aggressive", mode="paper"):
        results = await portfolio_constructor.construct(
            approved,
            risk_state,
            account_value=100_000,
            max_risk_pct=0.02,
        )

    assert [result.ticker for result in results] == ["QQQ"]


@pytest.mark.asyncio
async def test_portfolio_constructor_live_aggressive_still_respects_limits():
    portfolio_constructor.update_held_tickers(set())
    approved = [(_make_signal("QQQ"), type("Verdict", (), {"conviction": 70})())]
    risk_state = RiskState(
        account_value=100_000,
        account_peak=100_000,
        open_positions=8,
    )

    with _temporary_trade_settings(trade_mode="options", options_mode="aggressive", mode="live"):
        results = await portfolio_constructor.construct(
            approved,
            risk_state,
            account_value=100_000,
            max_risk_pct=0.02,
        )

    assert results == []


@pytest.mark.asyncio
async def test_portfolio_constructor_interleaves_bullish_and_bearish_candidates_in_paper_aggressive():
    portfolio_constructor.update_held_tickers(set())
    approved = [
        (
            _make_signal(
                "QQQ", thesis_direction=Direction.LONG, option_type=OptionType.CALL, sector="ETF"
            ),
            type("Verdict", (), {"conviction": 70})(),
        ),
        (
            _make_signal(
                "JPM",
                thesis_direction=Direction.SHORT,
                option_type=OptionType.PUT,
                sector="Financials",
            ),
            type("Verdict", (), {"conviction": 70})(),
        ),
        (
            _make_signal(
                "IWM", thesis_direction=Direction.LONG, option_type=OptionType.CALL, sector="ETF"
            ),
            type("Verdict", (), {"conviction": 70})(),
        ),
    ]
    risk_state = RiskState(account_value=100_000, account_peak=100_000)

    with _temporary_trade_settings(trade_mode="options", options_mode="aggressive", mode="paper"):
        results = await portfolio_constructor.construct(
            approved,
            risk_state,
            account_value=100_000,
            max_risk_pct=0.02,
        )

    assert [result.ticker for result in results] == ["QQQ", "JPM", "IWM"]
