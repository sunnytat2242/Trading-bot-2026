from datetime import date, datetime, timezone

import pytest

from core.models import Direction, OptionType, Regime, RiskState, Signal
from strategy.portfolio_constructor import portfolio_constructor


def _make_signal(ticker: str = "SPY") -> Signal:
    return Signal(
        instrument_id=1,
        ticker=ticker,
        direction=Direction.LONG,
        option_type=OptionType.CALL,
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
        fingerprint={"gics_sector": "ETF", "beta": 1.0},
        signal_time=datetime.now(timezone.utc),
    )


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
