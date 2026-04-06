from datetime import UTC, date, datetime

from core.models import OptionType
from data.brokers.base import OptionContract, OptionSnapshot
from strategy_center import (
    DirectionalFamily,
    LegRole,
    LegSide,
    PricingBasis,
    ProjectedPnlMethod,
    RankedOpportunity,
    ReplayStatus,
    StrategyTemplateId,
    StructureCandidate,
    StructureLeg,
    UnderlyingCandidate,
    replay_ranked_opportunity,
)


def _underlying() -> UnderlyingCandidate:
    return UnderlyingCandidate(
        directional_family=DirectionalFamily.BULLISH,
        pass_id="bullish_pass_01",
        ticker="NVDA",
        underlying_price=177.0,
        setup_score=0.78,
        setup_reasons=("breakout",),
    )


def _snapshot(
    *,
    contract_id: str,
    right: str,
    strike: float,
    bid: float,
    ask: float,
    ts: datetime,
) -> OptionSnapshot:
    return OptionSnapshot(
        contract=OptionContract(
            underlying="NVDA",
            contract_id=contract_id,
            expiry=date(2026, 4, 17),
            strike=strike,
            right=right,
            exchange="OPRA",
            multiplier=100,
        ),
        timestamp=ts,
        bid=bid,
        ask=ask,
        last=(bid + ask) / 2.0,
        volume=1000,
        open_interest=5000,
        iv=0.40,
        delta=0.45,
        gamma=0.05,
        theta=-0.09,
        vega=0.12,
    )


def test_replay_ranked_opportunity_prices_long_call_with_round_trip_slippage():
    entry_ts = datetime(2026, 4, 3, 15, 30, tzinfo=UTC)
    exit_ts = datetime(2026, 4, 10, 15, 30, tzinfo=UTC)
    entry_leg = StructureLeg(
        snapshot=_snapshot(
            contract_id="NVDA260417C00180000",
            right="C",
            strike=180.0,
            bid=5.8,
            ask=6.0,
            ts=entry_ts,
        ),
        option_type=OptionType.CALL,
        role=LegRole.LONG_CALL,
        side=LegSide.LONG,
        pricing_basis=PricingBasis.MID,
        quote_timestamp=entry_ts,
        quote_age_seconds=5.0,
    )
    structure = StructureCandidate(
        template_id=StrategyTemplateId.LONG_CALL,
        underlying_candidate=_underlying(),
        legs=(entry_leg,),
        structure_pricing_basis=PricingBasis.MID,
        net_debit=5.9,
        max_loss=590.0,
        capital_at_risk=590.0,
        estimated_slippage_dollars=10.0,
        execution_realism_note="displayed spread only",
    )
    opportunity = RankedOpportunity(
        structure_candidate=structure,
        raw_quality_score=0.66,
        rank_score=0.04,
        normalized_score_per_dollar_at_risk=0.04,
        projected_pnl_at_profile_horizon=30.0,
        projected_pnl_method=ProjectedPnlMethod.HALF_IMPLIED_MOVE_MID_MARK,
    )

    replay = replay_ranked_opportunity(
        opportunity,
        entry_date=date(2026, 4, 3),
        exit_date=date(2026, 4, 10),
        exit_snapshots=(
            _snapshot(
                contract_id="NVDA260417C00180000",
                right="C",
                strike=180.0,
                bid=7.8,
                ask=8.0,
                ts=exit_ts,
            ),
        ),
    )

    assert replay.status is ReplayStatus.REPLAYED
    assert replay.gross_pnl_dollars == 200.0
    assert replay.net_pnl_dollars == 180.0
    assert replay.exit_value_per_share == 7.9


def test_replay_ranked_opportunity_handles_two_leg_debit_spread():
    entry_ts = datetime(2026, 4, 3, 15, 30, tzinfo=UTC)
    exit_ts = datetime(2026, 4, 10, 15, 30, tzinfo=UTC)
    long_leg = StructureLeg(
        snapshot=_snapshot(
            contract_id="NVDA260417C00180000",
            right="C",
            strike=180.0,
            bid=5.8,
            ask=6.0,
            ts=entry_ts,
        ),
        option_type=OptionType.CALL,
        role=LegRole.LONG_CALL,
        side=LegSide.LONG,
        pricing_basis=PricingBasis.MID,
        quote_timestamp=entry_ts,
        quote_age_seconds=5.0,
    )
    short_leg = StructureLeg(
        snapshot=_snapshot(
            contract_id="NVDA260417C00185000",
            right="C",
            strike=185.0,
            bid=4.0,
            ask=4.2,
            ts=entry_ts,
        ),
        option_type=OptionType.CALL,
        role=LegRole.SHORT_CALL,
        side=LegSide.SHORT,
        pricing_basis=PricingBasis.MID,
        quote_timestamp=entry_ts,
        quote_age_seconds=5.0,
    )
    structure = StructureCandidate(
        template_id=StrategyTemplateId.BULL_CALL_DEBIT,
        underlying_candidate=_underlying(),
        legs=(long_leg, short_leg),
        structure_pricing_basis=PricingBasis.MID,
        net_debit=1.8,
        max_loss=180.0,
        max_profit=320.0,
        breakevens=(181.8,),
        capital_at_risk=180.0,
        estimated_slippage_dollars=20.0,
        execution_realism_note="displayed spread only",
    )
    opportunity = RankedOpportunity(
        structure_candidate=structure,
        raw_quality_score=0.68,
        rank_score=0.08,
        normalized_score_per_dollar_at_risk=0.08,
        projected_pnl_at_profile_horizon=40.0,
        projected_pnl_method=ProjectedPnlMethod.HALF_IMPLIED_MOVE_MID_MARK,
    )

    replay = replay_ranked_opportunity(
        opportunity,
        entry_date=date(2026, 4, 3),
        exit_date=date(2026, 4, 10),
        exit_snapshots=(
            _snapshot(
                contract_id="NVDA260417C00180000",
                right="C",
                strike=180.0,
                bid=7.9,
                ask=8.1,
                ts=exit_ts,
            ),
            _snapshot(
                contract_id="NVDA260417C00185000",
                right="C",
                strike=185.0,
                bid=4.4,
                ask=4.6,
                ts=exit_ts,
            ),
        ),
    )

    assert replay.status is ReplayStatus.REPLAYED
    assert replay.gross_pnl_dollars == 170.0
    assert replay.net_pnl_dollars == 130.0
    assert replay.exit_value_per_share == 3.5
