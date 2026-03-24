from __future__ import annotations

import pytest

from engines.zero_dte.models import StrategyType
from services.zero_dte.candidate_service import zero_dte_candidate_service
from services.zero_dte.fixtures import build_fixture


@pytest.mark.asyncio
async def test_dry_run_builds_iron_condor_for_neutral_fixture():
    frame = build_fixture("neutral_take_profit")[0]

    result = await zero_dte_candidate_service.dry_run(
        snapshot=frame.snapshot,
        bars=frame.bars,
        chain=frame.chain,
    )

    assert result.selection.selected_strategy == StrategyType.IRON_CONDOR_0DTE
    assert result.candidate is not None
    assert result.candidate.entry_net_credit >= 3.5
    assert len(result.candidate.legs) == 4


@pytest.mark.asyncio
async def test_dry_run_rejects_directional_fixture_in_mvp_mode():
    frame = build_fixture("directional_no_trade")[0]

    result = await zero_dte_candidate_service.dry_run(
        snapshot=frame.snapshot,
        bars=frame.bars,
        chain=frame.chain,
    )

    assert result.selection.selected_strategy == StrategyType.NO_TRADE
    assert result.candidate is None
    assert "mvp_neutral_condor_only" in result.selection.reason_codes
