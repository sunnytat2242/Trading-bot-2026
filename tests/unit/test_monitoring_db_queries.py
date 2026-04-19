from __future__ import annotations

from datetime import datetime

import pytest

from monitoring.db_queries import MonitoringQueries


@pytest.mark.asyncio
async def test_get_todays_trades_includes_structure_metadata(monkeypatch):
    queries = MonitoringQueries()

    async def fake_fetch(query, *args):
        assert "LEFT JOIN trade_structures ts ON ts.trade_id = t.trade_id" in query
        return [
            {
                "trade_id": 41,
                "ticker": "AAPL",
                "option_type": "call",
                "direction": "long",
                "strike": 210.0,
                "expiry": "2026-04-24",
                "entry_price": 4.2,
                "exit_price": None,
                "contracts": 2,
                "actual_pnl": None,
                "status": "open",
                "entry_time": datetime(2026, 4, 18, 10, 15),
                "exit_time": None,
                "regime": "trending",
                "ml_confidence": 0.76,
                "is_reversal_trade": False,
                "structure_family": "debit_spread",
                "structure_template_id": "bull_call_debit",
                "structure_execution_mode": "deferred_multi_leg_candidate",
                "structure_live_behavior": "legacy_fallback",
            }
        ]

    monkeypatch.setattr("monitoring.db_queries.db.fetch", fake_fetch)

    trades = await queries.get_todays_trades()

    assert len(trades) == 1
    trade = trades[0]
    assert trade["trade_id"] == 41
    assert trade["structure_family"] == "debit_spread"
    assert trade["structure_template_id"] == "bull_call_debit"
    assert trade["structure_execution_mode"] == "deferred_multi_leg_candidate"
    assert trade["structure_live_behavior"] == "legacy_fallback"


@pytest.mark.asyncio
async def test_get_todays_trades_defaults_blank_structure_metadata(monkeypatch):
    queries = MonitoringQueries()

    async def fake_fetch(query, *args):
        return [
            {
                "trade_id": 42,
                "ticker": "MSFT",
                "option_type": "put",
                "direction": "short",
                "strike": 390.0,
                "expiry": "",
                "entry_price": 3.1,
                "exit_price": 2.5,
                "contracts": 1,
                "actual_pnl": 60.0,
                "status": "closed",
                "entry_time": datetime(2026, 4, 18, 9, 45),
                "exit_time": datetime(2026, 4, 18, 10, 30),
                "regime": "high_vol",
                "ml_confidence": 0.61,
                "is_reversal_trade": True,
                "structure_family": None,
                "structure_template_id": None,
                "structure_execution_mode": None,
                "structure_live_behavior": None,
            }
        ]

    monkeypatch.setattr("monitoring.db_queries.db.fetch", fake_fetch)

    trades = await queries.get_todays_trades()

    assert len(trades) == 1
    trade = trades[0]
    assert trade["structure_family"] == ""
    assert trade["structure_template_id"] == ""
    assert trade["structure_execution_mode"] == ""
    assert trade["structure_live_behavior"] == ""
