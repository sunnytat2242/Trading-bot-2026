from datetime import date, datetime, timedelta

import pytest

from execution.position_truth import (
    load_latest_broker_positions_view,
    load_resolved_live_positions_view,
)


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
        "structure_family": None,
        "structure_template_id": None,
        "structure_execution_mode": None,
        "structure_live_behavior": None,
        "structure_execution_ready": False,
        "structure_legs": [],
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

    monkeypatch.setattr(
        "execution.position_truth.load_latest_broker_positions_view", fake_broker_view
    )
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
async def test_resolved_live_positions_marks_structured_match_as_not_auto_safe(monkeypatch):
    async def fake_broker_view(service_name: str = "run_paper"):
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
        if "FROM trade_structures ts" in query:
            return [
                {
                    "trade_id": 3,
                    "leg_id": "long_call",
                    "action": "BUY",
                    "right": "CALL",
                    "quantity_ratio": 1,
                    "role": None,
                    "target_delta": None,
                    "target_width": None,
                    "metadata": {},
                },
                {
                    "trade_id": 3,
                    "leg_id": "short_call",
                    "action": "SELL",
                    "right": "CALL",
                    "quantity_ratio": 1,
                    "role": None,
                    "target_delta": None,
                    "target_width": None,
                    "metadata": {},
                },
            ]
        return [
            {
                **_db_trade(
                    trade_id=3,
                    ticker="XOM",
                    direction="long",
                    option_type="call",
                    strike=160.0,
                    expiry=date(2026, 3, 27),
                    contracts=4,
                ),
                "structure_family": "debit_spread",
                "structure_template_id": "bull_call_debit",
                "structure_execution_mode": "deferred_multi_leg_candidate",
                "structure_live_behavior": "legacy_fallback",
                "structure_execution_ready": False,
            }
        ]

    monkeypatch.setattr(
        "execution.position_truth.load_latest_broker_positions_view", fake_broker_view
    )
    monkeypatch.setattr("execution.position_truth.db.fetch", fake_fetch)

    view = await load_resolved_live_positions_view()

    row = view["positions"][0]
    assert row["resolution_status"] == "matched"
    assert row["quantity_trusted"] is True
    assert row["safe_for_automation"] is False
    assert row["exit_automation_status"] == "structured_plan_pending"
    assert [leg["leg_id"] for leg in row["structure_legs"]] == ["long_call", "short_call"]


@pytest.mark.asyncio
async def test_resolved_live_positions_falls_back_when_structure_lookup_fails(monkeypatch):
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
        if "FROM trade_structures ts" in query:
            raise RuntimeError("structure lookup failed")
        return [
            _db_trade(
                trade_id=7,
                ticker="AAPL",
                direction="long",
                option_type="call",
                strike=210.0,
                expiry=date(2026, 4, 24),
                contracts=1,
            )
        ]

    monkeypatch.setattr(
        "execution.position_truth.load_latest_broker_positions_view", fake_broker_view
    )
    monkeypatch.setattr("execution.position_truth.db.fetch", fake_fetch)

    view = await load_resolved_live_positions_view()

    row = view["positions"][0]
    assert row["trade_id"] == 7
    assert row["structure_legs"] == []
    assert row["exit_automation_status"] == "legacy_single_leg_ready"


@pytest.mark.asyncio
async def test_latest_broker_positions_view_ignores_stale_historical_snapshots(monkeypatch):
    fresh_batch_at = datetime.now().astimezone().replace(microsecond=0)
    older_batch_at = fresh_batch_at - timedelta(minutes=10)

    async def fake_get_latest_broker_positions(service_name: str = "run_paper"):
        assert service_name == "run_paper"
        return [
            {
                "snapshot_id": 11,
                "captured_at": older_batch_at,
                "symbol": "XOM260327C00157500",
                "asset_class": "option",
                "underlying": "XOM",
                "option_type": "C",
                "expiry": date(2026, 3, 27),
                "strike": 157.5,
                "qty": 2,
                "avg_entry_price": 3.825,
                "unrealized_pl": 55.0,
            },
            {
                "snapshot_id": 12,
                "captured_at": older_batch_at,
                "symbol": "XOM260327C00160000",
                "asset_class": "option",
                "underlying": "XOM",
                "option_type": "C",
                "expiry": date(2026, 3, 27),
                "strike": 160.0,
                "qty": 4,
                "avg_entry_price": 2.18,
                "unrealized_pl": 312.0,
            },
            {
                "snapshot_id": 13,
                "captured_at": fresh_batch_at,
                "symbol": "MSFT260327P00390000",
                "asset_class": "option",
                "underlying": "MSFT",
                "option_type": "P",
                "expiry": date(2026, 3, 27),
                "strike": 390.0,
                "qty": 2,
                "avg_entry_price": 7.35,
                "unrealized_pl": -240.0,
            },
        ]

    monkeypatch.setattr(
        "execution.position_truth.get_latest_broker_positions",
        fake_get_latest_broker_positions,
    )

    async def fake_reconciliation_summary(service_name: str = "run_paper"):
        assert service_name == "run_paper"
        return None

    monkeypatch.setattr(
        "execution.position_truth.get_latest_reconciliation_summary",
        fake_reconciliation_summary,
    )

    view = await load_latest_broker_positions_view()

    assert view["available"] is True
    assert len(view["positions"]) == 1
    assert view["positions"][0]["symbol"] == "MSFT260327P00390000"


@pytest.mark.asyncio
async def test_latest_broker_positions_view_respects_newer_flat_book_reconciliation(monkeypatch):
    async def fake_get_latest_broker_positions(service_name: str = "run_paper"):
        assert service_name == "run_paper"
        return [
            {
                "snapshot_id": 12,
                "captured_at": datetime(2026, 3, 20, 13, 33, 18),
                "symbol": "XOM260327C00160000",
                "asset_class": "option",
                "underlying": "XOM",
                "option_type": "C",
                "expiry": date(2026, 3, 27),
                "strike": 160.0,
                "qty": 4,
                "avg_entry_price": 2.18,
                "unrealized_pl": 312.0,
            },
        ]

    async def fake_reconciliation_summary(service_name: str = "run_paper"):
        assert service_name == "run_paper"
        return {
            "started_at": datetime.now().astimezone(),
            "broker_position_count": 0,
        }

    monkeypatch.setattr(
        "execution.position_truth.get_latest_broker_positions",
        fake_get_latest_broker_positions,
    )
    monkeypatch.setattr(
        "execution.position_truth.get_latest_reconciliation_summary",
        fake_reconciliation_summary,
    )

    view = await load_latest_broker_positions_view()

    assert view["available"] is True
    assert view["positions"] == []


@pytest.mark.asyncio
async def test_latest_broker_positions_view_returns_fresh_empty_view_for_flat_book_without_snapshots(
    monkeypatch,
):
    async def fake_get_latest_broker_positions(service_name: str = "run_paper"):
        assert service_name == "run_paper"
        return []

    async def fake_reconciliation_summary(service_name: str = "run_paper"):
        assert service_name == "run_paper"
        return {
            "started_at": datetime.now().astimezone(),
            "broker_position_count": 0,
        }

    monkeypatch.setattr(
        "execution.position_truth.get_latest_broker_positions",
        fake_get_latest_broker_positions,
    )
    monkeypatch.setattr(
        "execution.position_truth.get_latest_reconciliation_summary",
        fake_reconciliation_summary,
    )

    view = await load_latest_broker_positions_view()

    assert view["available"] is True
    assert view["fresh"] is True
    assert view["positions"] == []


@pytest.mark.asyncio
async def test_latest_broker_positions_view_marks_incomplete_when_snapshot_persist_failed(
    monkeypatch,
):
    async def fake_get_latest_broker_positions(service_name: str = "run_paper"):
        assert service_name == "run_paper"
        return [
            {
                "snapshot_id": 12,
                "captured_at": datetime(2026, 3, 20, 13, 33, 18),
                "symbol": "XOM260327C00160000",
                "asset_class": "option",
                "underlying": "XOM",
                "option_type": "C",
                "expiry": date(2026, 3, 27),
                "strike": 160.0,
                "qty": 4,
                "avg_entry_price": 2.18,
                "unrealized_pl": 312.0,
            },
        ]

    async def fake_reconciliation_summary(service_name: str = "run_paper"):
        assert service_name == "run_paper"
        return {
            "started_at": datetime.now().astimezone(),
            "broker_position_count": 1,
            "metadata": {"snapshot_persisted": False},
        }

    monkeypatch.setattr(
        "execution.position_truth.get_latest_broker_positions",
        fake_get_latest_broker_positions,
    )
    monkeypatch.setattr(
        "execution.position_truth.get_latest_reconciliation_summary",
        fake_reconciliation_summary,
    )

    view = await load_latest_broker_positions_view()

    assert view["available"] is False
    assert view["reason"] == "incomplete"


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

    monkeypatch.setattr(
        "execution.position_truth.load_latest_broker_positions_view", fake_broker_view
    )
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

    monkeypatch.setattr(
        "execution.position_truth.load_latest_broker_positions_view", fake_broker_view
    )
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

    monkeypatch.setattr(
        "execution.position_truth.load_latest_broker_positions_view", fake_broker_view
    )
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

    monkeypatch.setattr(
        "execution.position_truth.load_latest_broker_positions_view", fake_broker_view
    )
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

    monkeypatch.setattr(
        "execution.position_truth.load_latest_broker_positions_view", fake_broker_view
    )
    monkeypatch.setattr("execution.position_truth.db.fetch", fake_fetch)

    view = await load_resolved_live_positions_view()

    assert view["available"] is False
    assert view["reason"] == "missing"
    row = view["positions"][0]
    assert row["resolution_status"] == "broker_truth_unavailable"
    assert row["source"] == "db_open_trades"


@pytest.mark.asyncio
async def test_resolved_live_positions_falls_back_explicitly_when_broker_truth_query_errors(
    monkeypatch,
):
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

    monkeypatch.setattr(
        "execution.position_truth.load_latest_broker_positions_view", fake_broker_view
    )
    monkeypatch.setattr("execution.position_truth.db.fetch", fake_fetch)

    view = await load_resolved_live_positions_view()

    assert view["available"] is False
    assert view["reason"] == "query_error"
    assert view["error"] == "db timeout"
    row = view["positions"][0]
    assert row["resolution_status"] == "broker_truth_unavailable"
    assert row["source"] == "db_open_trades"
