from __future__ import annotations

import pytest

from services.zero_dte.backtest import zero_dte_backtest_service
from services.zero_dte.fixtures import build_fixture


@pytest.mark.asyncio
async def test_backtest_exits_neutral_fixture_at_take_profit():
    result = await zero_dte_backtest_service.run_fixture(
        fixture_name="neutral_take_profit",
        frames=build_fixture("neutral_take_profit"),
    )

    assert result.total_trades == 1
    assert result.wins == 1
    assert result.losses == 0
    assert result.net_realized_pnl > 0
    assert result.trades[0].exit_reason == "take_profit"


@pytest.mark.asyncio
async def test_backtest_skips_directional_fixture_in_mvp_mode():
    result = await zero_dte_backtest_service.run_fixture(
        fixture_name="directional_no_trade",
        frames=build_fixture("directional_no_trade"),
    )

    assert result.total_trades == 0
    assert result.net_realized_pnl == 0.0
    assert result.no_trade_frames == 1
