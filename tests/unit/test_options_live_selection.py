from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from data.brokers.base import OptionContract, OptionSnapshot
from engines.options.live_selection import select_top_option_candidate
from engines.options.models import OptionType


@pytest.mark.asyncio
async def test_select_top_option_candidate_reuses_clean_slate_filters():
    broker = AsyncMock()
    broker.get_option_chain = AsyncMock(
        return_value=[
            OptionSnapshot(
                contract=OptionContract(
                    underlying="SPY",
                    contract_id="SPY_GOOD",
                    expiry=date.today() + timedelta(days=14),
                    strike=510.0,
                    right="C",
                ),
                timestamp=datetime.now(UTC),
                bid=4.8,
                ask=5.0,
                volume=500,
                open_interest=2000,
                delta=0.42,
                iv=0.20,
                theta=-0.10,
            ),
            OptionSnapshot(
                contract=OptionContract(
                    underlying="SPY",
                    contract_id="SPY_BAD",
                    expiry=date.today() + timedelta(days=2),
                    strike=530.0,
                    right="C",
                ),
                timestamp=datetime.now(UTC),
                bid=0.5,
                ask=1.5,
                volume=5,
                open_interest=20,
                delta=0.05,
                iv=0.80,
            ),
        ]
    )

    candidate = await select_top_option_candidate(
        broker=broker,
        ticker="SPY",
        option_type=OptionType.CALL,
        underlying_price=510.0,
        setup_score=0.9,
        setup_reasons=["bullish_breakout_confirmed"],
    )

    assert candidate is not None
    assert candidate.contract.contract_id == "SPY_GOOD"
