from __future__ import annotations

from engines.zero_dte.expected_move import zero_dte_expected_move_engine
from engines.zero_dte.market_context import zero_dte_market_context_engine
from engines.zero_dte.models import (
    DryRunResult,
    IntradayBar,
    MarketSnapshot,
    OptionChainQuote,
    StrategyType,
)
from engines.zero_dte.premium_context import zero_dte_premium_context_engine
from engines.zero_dte.selector import zero_dte_strategy_selector
from engines.zero_dte.structure_builder import zero_dte_structure_builder
from engines.zero_dte.timing import zero_dte_timing_engine
from services.zero_dte.persistence import zero_dte_persistence


class ZeroDTECandidateService:
    """Build a dry-run 0DTE candidate bundle from normalized inputs."""

    async def dry_run(
        self,
        *,
        snapshot: MarketSnapshot,
        bars: list[IntradayBar],
        chain: list[OptionChainQuote],
        persist_candidate: bool = False,
    ) -> DryRunResult:
        session_phase = zero_dte_timing_engine.get_phase(snapshot.timestamp)
        market_context = zero_dte_market_context_engine.classify(snapshot, bars)
        premium_context = zero_dte_premium_context_engine.evaluate(snapshot.vix, snapshot.vix1d)
        expected_move = zero_dte_expected_move_engine.compute(snapshot, chain)
        selection = zero_dte_strategy_selector.choose(
            context=market_context,
            expected_move=expected_move,
            premium_context=premium_context,
            session_phase=session_phase,
            entry_allowed=zero_dte_timing_engine.allow_new_entries(session_phase),
        )

        candidate = None
        if selection.selected_strategy == StrategyType.IRON_CONDOR_0DTE:
            candidate = zero_dte_structure_builder.build_iron_condor(
                symbol=snapshot.symbol,
                snapshot_time=snapshot.timestamp,
                session_phase=session_phase,
                expected_move=expected_move,
                chain=chain,
                reason_codes=selection.reason_codes,
            )
            if persist_candidate:
                await zero_dte_persistence.save_candidate(
                    candidate=candidate,
                    market_context=market_context,
                    expected_move=expected_move,
                    premium_context=premium_context.model_dump(mode="python"),
                )

        return DryRunResult(
            snapshot=snapshot,
            session_phase=session_phase,
            market_context=market_context,
            premium_context=premium_context,
            expected_move=expected_move,
            selection=selection,
            candidate=candidate,
        )


zero_dte_candidate_service = ZeroDTECandidateService()
