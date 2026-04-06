from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from enum import Enum

from data.brokers.base import OptionSnapshot

from .models import (
    LegSide,
    PricingBasis,
    RankedOpportunity,
    StructureCandidate,
    StructureLeg,
)
from .templates import StrategyTemplateId


class ReplayStatus(str, Enum):
    """Outcome status for a realized replay attempt."""

    REPLAYED = "replayed"
    MISSING_EXIT_QUOTES = "missing_exit_quotes"
    INVALID_ENTRY = "invalid_entry"


@dataclass(frozen=True)
class ReplayPricingContext:
    """Pricing assumptions for realized replay comparisons."""

    pricing_basis: PricingBasis = PricingBasis.MID
    include_displayed_slippage: bool = True


@dataclass(frozen=True)
class ReplayTradeResult:
    """Realized replay result for one ranked opportunity."""

    status: ReplayStatus
    ticker: str
    template_id: StrategyTemplateId
    entry_date: date
    exit_date: date | None
    holding_days: int | None
    capital_at_risk: float
    gross_pnl_dollars: float | None = None
    net_pnl_dollars: float | None = None
    entry_value_per_share: float | None = None
    exit_value_per_share: float | None = None
    entry_rank_score: float | None = None
    entry_projected_pnl: float | None = None
    missing_contract_ids: tuple[str, ...] = field(default_factory=tuple)
    warnings: tuple[str, ...] = field(default_factory=tuple)


def replay_ranked_opportunity(
    opportunity: RankedOpportunity,
    *,
    exit_snapshots: Sequence[OptionSnapshot],
    entry_date: date,
    exit_date: date,
    context: ReplayPricingContext | None = None,
) -> ReplayTradeResult:
    """Replay a ranked opportunity against a later set of option snapshots."""

    return replay_structure_candidate(
        opportunity.structure_candidate,
        exit_snapshots=exit_snapshots,
        entry_date=entry_date,
        exit_date=exit_date,
        context=context,
        entry_rank_score=opportunity.rank_score,
        entry_projected_pnl=opportunity.projected_pnl_at_profile_horizon,
    )


def replay_structure_candidate(
    structure: StructureCandidate,
    *,
    exit_snapshots: Sequence[OptionSnapshot],
    entry_date: date,
    exit_date: date,
    context: ReplayPricingContext | None = None,
    entry_rank_score: float | None = None,
    entry_projected_pnl: float | None = None,
) -> ReplayTradeResult:
    """Replay a built structure against a later set of option snapshots."""

    replay_context = context or ReplayPricingContext(
        pricing_basis=structure.structure_pricing_basis,
    )
    entry_value = _entry_value_per_share(structure)
    if entry_value is None:
        return ReplayTradeResult(
            status=ReplayStatus.INVALID_ENTRY,
            ticker=structure.underlying_candidate.ticker,
            template_id=structure.template_id,
            entry_date=entry_date,
            exit_date=exit_date,
            holding_days=(exit_date - entry_date).days,
            capital_at_risk=float(structure.capital_at_risk or 0.0),
            entry_rank_score=entry_rank_score,
            entry_projected_pnl=entry_projected_pnl,
            warnings=("entry structure did not have a usable debit/credit basis",),
        )

    lookup = build_snapshot_lookup(exit_snapshots)
    missing_contract_ids: list[str] = []
    exit_value = 0.0
    exit_slippage = 0.0
    for leg in structure.legs:
        snapshot = _find_matching_snapshot(leg, lookup)
        if snapshot is None:
            missing_contract_ids.append(str(leg.contract.contract_id))
            continue
        leg_price = _leg_mark_price(
            leg=leg, snapshot=snapshot, pricing_basis=replay_context.pricing_basis
        )
        sign = 1.0 if leg.side is LegSide.LONG else -1.0
        exit_value += sign * leg_price * max(int(leg.quantity_ratio or 1), 1)
        if (
            replay_context.include_displayed_slippage
            and replay_context.pricing_basis is PricingBasis.MID
        ):
            exit_slippage += _half_spread_dollars(snapshot) * max(int(leg.quantity_ratio or 1), 1)

    if missing_contract_ids:
        return ReplayTradeResult(
            status=ReplayStatus.MISSING_EXIT_QUOTES,
            ticker=structure.underlying_candidate.ticker,
            template_id=structure.template_id,
            entry_date=entry_date,
            exit_date=exit_date,
            holding_days=(exit_date - entry_date).days,
            capital_at_risk=float(structure.capital_at_risk or 0.0),
            entry_value_per_share=round(entry_value, 4),
            entry_rank_score=entry_rank_score,
            entry_projected_pnl=entry_projected_pnl,
            missing_contract_ids=tuple(missing_contract_ids),
            warnings=("one or more exit-leg quotes were missing",),
        )

    multiplier = (
        max(int(structure.legs[0].contract.multiplier or 100), 1) if structure.legs else 100
    )
    gross_pnl = round((exit_value - entry_value) * multiplier, 2)
    entry_slippage = (
        float(structure.estimated_slippage_dollars)
        if replay_context.include_displayed_slippage
        and replay_context.pricing_basis is PricingBasis.MID
        else 0.0
    )
    net_pnl = round(gross_pnl - entry_slippage - exit_slippage, 2)

    warnings: list[str] = []
    if replay_context.pricing_basis is PricingBasis.MID:
        warnings.append("realized replay uses mid marks and displayed-spread slippage estimates")

    return ReplayTradeResult(
        status=ReplayStatus.REPLAYED,
        ticker=structure.underlying_candidate.ticker,
        template_id=structure.template_id,
        entry_date=entry_date,
        exit_date=exit_date,
        holding_days=(exit_date - entry_date).days,
        capital_at_risk=float(structure.capital_at_risk or 0.0),
        gross_pnl_dollars=gross_pnl,
        net_pnl_dollars=net_pnl,
        entry_value_per_share=round(entry_value, 4),
        exit_value_per_share=round(exit_value, 4),
        entry_rank_score=entry_rank_score,
        entry_projected_pnl=entry_projected_pnl,
        warnings=tuple(warnings),
    )


def build_snapshot_lookup(
    snapshots: Sequence[OptionSnapshot],
) -> Mapping[str, OptionSnapshot]:
    """Build a replay lookup keyed by contract id and a deterministic fallback identity."""

    lookup: dict[str, OptionSnapshot] = {}
    for snapshot in snapshots:
        contract_id = str(snapshot.contract.contract_id or "")
        if contract_id:
            lookup[f"id:{contract_id}"] = snapshot
        fallback = _fallback_identity(
            expiry=snapshot.contract.expiry.isoformat(),
            strike=float(snapshot.contract.strike),
            right=str(snapshot.contract.right),
        )
        lookup[f"fallback:{fallback}"] = snapshot
    return lookup


def _find_matching_snapshot(
    leg: StructureLeg,
    lookup: Mapping[str, OptionSnapshot],
) -> OptionSnapshot | None:
    contract_id = str(leg.contract.contract_id or "")
    if contract_id:
        snapshot = lookup.get(f"id:{contract_id}")
        if snapshot is not None:
            return snapshot
    fallback = _fallback_identity(
        expiry=leg.contract.expiry.isoformat(),
        strike=float(leg.contract.strike),
        right=str(leg.contract.right),
    )
    return lookup.get(f"fallback:{fallback}")


def _entry_value_per_share(structure: StructureCandidate) -> float | None:
    if structure.net_debit is not None:
        return float(structure.net_debit)
    if structure.net_credit is not None:
        return -float(structure.net_credit)
    return None


def _leg_mark_price(
    *,
    leg: StructureLeg,
    snapshot: OptionSnapshot,
    pricing_basis: PricingBasis,
) -> float:
    bid = float(snapshot.bid or 0.0)
    ask = float(snapshot.ask or 0.0)
    if pricing_basis is PricingBasis.NATURAL_SIDE:
        return bid if leg.side is LegSide.LONG else ask
    if bid > 0.0 and ask > 0.0:
        return (bid + ask) / 2.0
    return max(float(snapshot.last or 0.0), 0.0)


def _half_spread_dollars(snapshot: OptionSnapshot) -> float:
    bid = float(snapshot.bid or 0.0)
    ask = float(snapshot.ask or 0.0)
    multiplier = max(int(snapshot.contract.multiplier or 100), 1)
    return max(ask - bid, 0.0) * 0.5 * multiplier


def _fallback_identity(
    *,
    expiry: str,
    strike: float,
    right: str,
) -> str:
    return f"{expiry}:{strike:.4f}:{right.upper()}"


__all__ = [
    "ReplayPricingContext",
    "ReplayStatus",
    "ReplayTradeResult",
    "build_snapshot_lookup",
    "replay_ranked_opportunity",
    "replay_structure_candidate",
]
