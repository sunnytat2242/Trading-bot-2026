from datetime import date, datetime

import pytest

from execution.position_truth import load_resolved_live_positions_view


def _db_trade(
    *,
    trade_id: int,
    ticker: str,
    direction: str,
    option_type: str,
    strike: float | None,
    expiry: date | None,
    contracts: int,
):
    return {
        "trade_id": trade_id,
        "ticker": ticker,
        "direction": direction,
        "option_type": option_type,
        "option_contract": f"{ticker}:{trade_id}",
        "strike": strike,
        "expiry": expiry,
        "contracts": contracts,
        "entry_price": 100.0,
        "entry_time": datetime(2026, 3, 19, 9, 35),
    }


@pytest.mark.asyncio
async def test_resolved_live_positions_matches_broker_and_db(monkeypatch):
    async def fake_broker_view(service_name: str = "run_paper"):
        assert service_name == "run_paper"
        return {
            "available": True,
            "fresh": True,
            "reason": None,
            "error": None,
            "captured_at": datetime(2026, 3, 19, 15, 50),
            "positions": [
                {
                    "snapshot_id": 11,
                    "captured_at": datetime(2026, 3, 19, 15, 50),
                    "symbol": "XOM260327C00160000",
                    "asset_class": "option",
                    "underlying": "XOM",
                    "option_type": "C",
                    "expiry": date(2026, 3, 27),
                    "strike": 160.0,
                    "qty": 4,
                    "avg_entry_price": 2.18,
                    "unrealized_pl": 12.0,
                }
            ],
        }

    async def fake_fetch(query, *args):
        assert "WHERE t.status = 'open'" in query
        return [
            _db_trade(
                trade_id=3,
                ticker="XOM",
                direction="long",
                option_type="call",
                strike=160.0,
                expiry=date(2026, 3, 27),
                contracts=4,
            )
        ]

    monkeypatch.setattr("execution.position_truth.load_latest_broker_positions_view", fake_broker_view)
    monkeypatch.setattr("execution.position_truth.db.fetch", fake_fetch)

    view = await load_resolved_live_positions_view()

    assert view["available"] is True
    assert view["reason"] is None
    assert len(view["positions"]) == 1
    row = view["positions"][0]
    assert row["resolution_status"] == "matched"
    assert row["quantity_trusted"] is True
    assert row["safe_for_automation"] is True
    assert row["trade_id"] == 3
    assert row["broker_qty"] == 4
    assert row["db_qty"] == 4


@pytest.mark.asyncio
async def test_resolved_live_positions_marks_quantity_mismatch(monkeypatch):
    async def fake_broker_view(service_name: str = "run_paper"):
        return {
            "available": True,
            "fresh": True,
            "reason": None,
            "error": None,
            "captured_at": datetime(2026, 3, 19, 15, 50),
            "positions": [
                {
                    "snapshot_id": 12,
                    "captured_at": datetime(2026, 3, 19, 15, 50),
                    "symbol": "MSFT260327P00390000",
                    "asset_class": "option",
                    "underlying": "MSFT",
                    "option_type": "P",
                    "expiry": date(2026, 3, 27),
                    "strike": 390.0,
                    "qty": 1,
                    "avg_entry_price": 5.50,
                    "unrealized_pl": -75.0,
                }
            ],
        }

    async def fake_fetch(query, *args):
        return [
            _db_trade(
                trade_id=6,
                ticker="MSFT",
                direction="long",
                option_type="put",
                strike=390.0,
                expiry=date(2026, 3, 27),
                contracts=2,
            )
        ]

    monkeypatch.setattr("execution.position_truth.load_latest_broker_positions_view", fake_broker_view)
    monkeypatch.setattr("execution.position_truth.db.fetch", fake_fetch)

    view = await load_resolved_live_positions_view()

    row = view["positions"][0]
    assert row["resolution_status"] == "quantity_mismatch"
    assert row["quantity_trusted"] is False
    assert row["safe_for_automation"] is False
    assert row["broker_qty"] == 1
    assert row["db_qty"] == 2


@pytest.mark.asyncio
async def test_resolved_live_positions_marks_broker_only(monkeypatch):
    async def fake_broker_view(service_name: str = "run_paper"):
        return {
            "available": True,
            "fresh": True,
            "reason": None,
            "error": None,
            "captured_at": datetime(2026, 3, 19, 15, 50),
            "positions": [
                {
                    "snapshot_id": 13,
                    "captured_at": datetime(2026, 3, 19, 15, 50),
                    "symbol": "PFE260417C00028000",
                    "asset_class": "option",
                    "underlying": "PFE",
                    "option_type": "C",
                    "expiry": date(2026, 4, 17),
                    "strike": 28.0,
                    "qty": 2,
                    "avg_entry_price": 1.25,
                    "unrealized_pl": 10.0,
                }
            ],
        }

    async def fake_fetch(query, *args):
        return []

    monkeypatch.setattr("execution.position_truth.load_latest_broker_positions_view", fake_broker_view)
    monkeypatch.setattr("execution.position_truth.db.fetch", fake_fetch)

    view = await load_resolved_live_positions_view()

    row = view["positions"][0]
    assert row["resolution_status"] == "broker_only"
    assert row["quantity_trusted"] is True
    assert row["safe_for_automation"] is False
    assert row["trade_id"] is None
    assert row["broker_qty"] == 2
    assert row["db_qty"] is None


@pytest.mark.asyncio
async def test_resolved_live_positions_marks_db_only(monkeypatch):
    async def fake_broker_view(service_name: str = "run_paper"):
        return {
            "available": True,
            "fresh": True,
            "reason": None,
            "error": None,
            "captured_at": datetime(2026, 3, 19, 15, 50),
            "positions": [],
        }

    async def fake_fetch(query, *args):
        return [
            _db_trade(
                trade_id=1,
                ticker="AMZN",
                direction="long",
                option_type="stk",
                strike=None,
                expiry=None,
                contracts=230,
            )
        ]

    monkeypatch.setattr("execution.position_truth.load_latest_broker_positions_view", fake_broker_view)
    monkeypatch.setattr("execution.position_truth.db.fetch", fake_fetch)

    view = await load_resolved_live_positions_view()

    row = view["positions"][0]
    assert row["resolution_status"] == "db_only"
    assert row["quantity_trusted"] is False
    assert row["safe_for_automation"] is False
    assert row["ticker"] == "AMZN"
    assert row["trade_id"] == 1
    assert row["broker_qty"] is None
    assert row["db_qty"] == 230


@pytest.mark.asyncio
async def test_resolved_live_positions_falls_back_explicitly_when_broker_truth_stale(monkeypatch):
    async def fake_broker_view(service_name: str = "run_paper"):
        return {
            "available": False,
            "fresh": False,
            "reason": "stale",
            "error": None,
            "captured_at": datetime(2026, 3, 19, 15, 10),
            "positions": [],
        }

    async def fake_fetch(query, *args):
        return [
            _db_trade(
                trade_id=2,
                ticker="NVDA",
                direction="long",
                option_type="stk",
                strike=None,
                expiry=None,
                contracts=100,
            )
        ]

    monkeypatch.setattr("execution.position_truth.load_latest_broker_positions_view", fake_broker_view)
    monkeypatch.setattr("execution.position_truth.db.fetch", fake_fetch)

    view = await load_resolved_live_positions_view()

    assert view["available"] is False
    assert view["reason"] == "stale"
    assert len(view["positions"]) == 1
    row = view["positions"][0]
    assert row["resolution_status"] == "broker_truth_unavailable"
    assert row["source"] == "db_open_trades"
    assert row["safe_for_automation"] is False


@pytest.mark.asyncio
async def test_resolved_live_positions_falls_back_explicitly_when_broker_truth_missing(monkeypatch):
    async def fake_broker_view(service_name: str = "run_paper"):
        return {
            "available": False,
            "fresh": False,
            "reason": "missing",
            "error": None,
            "captured_at": None,
            "positions": [],
        }

    async def fake_fetch(query, *args):
        return [
            _db_trade(
                trade_id=4,
                ticker="AAPL",
                direction="long",
                option_type="stk",
                strike=None,
                expiry=None,
                contracts=50,
            )
        ]

    monkeypatch.setattr("execution.position_truth.load_latest_broker_positions_view", fake_broker_view)
    monkeypatch.setattr("execution.position_truth.db.fetch", fake_fetch)

    view = await load_resolved_live_positions_view()

    assert view["available"] is False
    assert view["reason"] == "missing"
    row = view["positions"][0]
    assert row["resolution_status"] == "broker_truth_unavailable"
    assert row["source"] == "db_open_trades"


@pytest.mark.asyncio
async def test_resolved_live_positions_falls_back_explicitly_when_broker_truth_query_errors(monkeypatch):
    async def fake_broker_view(service_name: str = "run_paper"):
        return {
            "available": False,
            "fresh": False,
            "reason": "query_error",
            "error": "db timeout",
            "captured_at": None,
            "positions": [],
        }

    async def fake_fetch(query, *args):
        return [
            _db_trade(
                trade_id=5,
                ticker="QQQ",
                direction="long",
                option_type="stk",
                strike=None,
                expiry=None,
                contracts=25,
            )
        ]

    monkeypatch.setattr("execution.position_truth.load_latest_broker_positions_view", fake_broker_view)
    monkeypatch.setattr("execution.position_truth.db.fetch", fake_fetch)

    view = await load_resolved_live_positions_view()

    assert view["available"] is False
    assert view["reason"] == "query_error"
    assert view["error"] == "db timeout"
    row = view["positions"][0]
    assert row["resolution_status"] == "broker_truth_unavailable"
    assert row["source"] == "db_open_trades"
