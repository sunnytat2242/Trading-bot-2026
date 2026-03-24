from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from engines.zero_dte.models import (
    PositionState,
    PositionStatus,
    SessionPhase,
    StrategyCandidate,
    StrategyType,
    OptionLegQuote,
)


def _leg(*, leg_id: str, action: str, right: str, strike: float) -> OptionLegQuote:
    return OptionLegQuote(
        leg_id=leg_id,
        action=action,
        right=right,
        strike=strike,
        expiry=date(2026, 3, 22),
        quantity=1,
        bid=1.0,
        ask=1.2,
        mid=1.1,
    )


def test_iron_condor_candidate_requires_four_legs():
    with pytest.raises(ValueError, match="requires 4 legs"):
        StrategyCandidate(
            candidate_id="cand-1",
            trade_id="trade-1",
            strategy=StrategyType.IRON_CONDOR_0DTE,
            symbol="SPX",
            snapshot_time=datetime.now(timezone.utc),
            session_phase=SessionPhase.PRIMARY_ENTRY_WINDOW,
            legs=[
                _leg(leg_id="sp", action="SELL", right="PUT", strike=5200),
                _leg(leg_id="lp", action="BUY", right="PUT", strike=5180),
            ],
            entry_net_credit=4.5,
            width_points=20,
            max_loss=1550,
        )


def test_credit_spread_candidate_requires_balanced_defined_risk_legs():
    with pytest.raises(ValueError, match="balanced buy and sell legs"):
        StrategyCandidate(
            candidate_id="cand-2",
            trade_id="trade-2",
            strategy=StrategyType.PUT_CREDIT_SPREAD_0DTE,
            symbol="SPX",
            snapshot_time=datetime.now(timezone.utc),
            session_phase=SessionPhase.PRIMARY_ENTRY_WINDOW,
            legs=[
                _leg(leg_id="sp", action="SELL", right="PUT", strike=5200),
                _leg(leg_id="sp2", action="SELL", right="PUT", strike=5190),
            ],
            entry_net_credit=2.0,
            width_points=10,
            max_loss=800,
        )


def test_position_profit_capture_pct_uses_entry_credit_and_debit_to_close():
    position = PositionState(
        trade_id="trade-3",
        strategy=StrategyType.IRON_CONDOR_0DTE,
        symbol="SPX",
        status=PositionStatus.OPEN,
        opened_at=datetime.now(timezone.utc),
        entry_credit=5.0,
        current_debit_to_close=3.0,
    )

    assert position.profit_capture_pct == pytest.approx(0.4)
