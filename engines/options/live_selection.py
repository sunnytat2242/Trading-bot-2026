from __future__ import annotations

from collections import Counter

from data.brokers.base import BrokerBase

from .models import FilterThresholds, OptionCandidate, OptionType
from .scanning import ScanFilterEngine


async def select_top_option_candidates(
    *,
    broker: BrokerBase,
    ticker: str,
    option_type: OptionType,
    underlying_price: float,
    setup_score: float,
    setup_reasons: list[str] | None = None,
    hv_20: float = 0.0,
    atr_14: float = 0.0,
    is_reversal: bool = False,
    max_candidates: int = 1,
    thresholds: FilterThresholds | None = None,
) -> tuple[list[OptionCandidate], Counter[str]]:
    chain = await broker.get_option_chain(ticker)
    if not chain:
        return [], Counter({"no_chain": 1})

    engine = ScanFilterEngine(broker, thresholds=thresholds)
    accepted, rejection_counts = engine._filter_chain(
        ticker=ticker,
        chain=chain,
        option_type=option_type,
        underlying_price=underlying_price,
        setup_score=setup_score,
        setup_reasons=setup_reasons or [],
        hv_20=hv_20,
        atr_14=atr_14,
        is_reversal=is_reversal,
    )
    return accepted[:max_candidates], rejection_counts


async def select_top_option_candidate(
    *,
    broker: BrokerBase,
    ticker: str,
    option_type: OptionType,
    underlying_price: float,
    setup_score: float,
    setup_reasons: list[str] | None = None,
    hv_20: float = 0.0,
    atr_14: float = 0.0,
    is_reversal: bool = False,
    thresholds: FilterThresholds | None = None,
) -> OptionCandidate | None:
    candidates, _ = await select_top_option_candidates(
        broker=broker,
        ticker=ticker,
        option_type=option_type,
        underlying_price=underlying_price,
        setup_score=setup_score,
        setup_reasons=setup_reasons,
        hv_20=hv_20,
        atr_14=atr_14,
        is_reversal=is_reversal,
        max_candidates=1,
        thresholds=thresholds,
    )
    return candidates[0] if candidates else None
