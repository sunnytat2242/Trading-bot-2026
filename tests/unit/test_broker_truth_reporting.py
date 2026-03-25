from datetime import date, datetime

import pytest

from monitoring.db_queries import MonitoringQueries
from scripts import eod_report


@pytest.mark.asyncio
async def test_daily_summary_prefers_broker_snapshot_unrealized_pnl(monkeypatch):
    queries = MonitoringQueries()

    async def fake_broker_summary(service_name: str = "run_paper"):
        assert service_name == "run_paper"
        return {
            "available": True,
            "fresh": True,
            "reason": None,
            "error": None,
            "position_count": 2,
            "unrealized_pnl": -148.0,
            "captured_at": datetime(2026, 3, 19, 15, 45),
        }

    async def fake_fetchval(query, *args):
        if "FROM bars" in query:
            return 10
        if "FROM option_snapshots" in query:
            return 5
        if "FROM features" in query:
            return 3
        if "FROM feature_vectors" in query:
            return 4
        if "count(DISTINCT instrument_id)" in query:
            return 2
        if "SELECT count(*) FROM trades" in query:
            return 1
        if "FROM system_log" in query and "level = 'ERROR'" in query:
            return 0
        if "FROM service_events" in query and "severity = 'ERROR'" in query:
            return 0
        raise AssertionError(f"unexpected fetchval query: {query}")

    async def fake_fetchrow(query, *args):
        if "FROM daily_state" in query:
            return {
                "realized_pnl": 25.0,
                "unrealized_pnl": 0.0,
                "kill_switch_pnl": -10.0,
                "protect_mode": False,
                "swing_only_mode": False,
            }
        return None

    async def fake_fetch(query, *args):
        return []

    async def fake_latest_cycle():
        return None

    monkeypatch.setattr("monitoring.db_queries.summarize_latest_broker_positions", fake_broker_summary)
    monkeypatch.setattr("monitoring.db_queries.db.fetchval", fake_fetchval)
    monkeypatch.setattr("monitoring.db_queries.db.fetchrow", fake_fetchrow)
    monkeypatch.setattr("monitoring.db_queries.db.fetch", fake_fetch)
    monkeypatch.setattr(queries, "get_latest_scan_cycle", fake_latest_cycle)

    summary = await queries.get_daily_summary()

    assert summary["realized_pnl"] == 25.0
    assert summary["unrealized_pnl"] == -148.0
    assert summary["unrealized_pnl_source"] == "broker_position_snapshots"
    assert summary["broker_truth_status"] == "fresh"
    assert summary["broker_position_count"] == 2


@pytest.mark.asyncio
async def test_get_open_positions_prefers_broker_snapshots(monkeypatch):
    queries = MonitoringQueries()

    async def fake_resolved_view(service_name: str = "run_paper"):
        assert service_name == "run_paper"
        return {
            "available": True,
            "fresh": True,
            "reason": None,
            "error": None,
            "captured_at": datetime(2026, 3, 19, 15, 50),
            "positions": [
                {
                    "trade_id": 6,
                    "ticker": "MSFT",
                    "option_type": "put",
                    "direction": "long",
                    "strike": 390.0,
                    "expiry": "2026-03-27",
                    "entry_price": 5.50,
                    "contracts": 1,
                    "entry_time": datetime(2026, 3, 19, 15, 50),
                    "source": "broker_position_snapshots",
                    "resolution_status": "matched",
                    "quantity_trusted": True,
                    "safe_for_automation": True,
                    "broker_qty": 1,
                    "db_qty": 1,
                },
                {
                    "trade_id": 3,
                    "ticker": "XOM",
                    "option_type": "call",
                    "direction": "short",
                    "strike": 160.0,
                    "expiry": "2026-03-27",
                    "entry_price": 2.18,
                    "contracts": 2,
                    "entry_time": datetime(2026, 3, 19, 15, 50),
                    "source": "broker_position_snapshots",
                    "resolution_status": "quantity_mismatch",
                    "quantity_trusted": False,
                    "safe_for_automation": False,
                    "broker_qty": -2,
                    "db_qty": -1,
                },
            ],
        }

    monkeypatch.setattr("monitoring.db_queries.load_resolved_live_positions_view", fake_resolved_view)

    positions = await queries.get_open_positions()

    assert positions == [
        {
            "trade_id": 6,
            "ticker": "MSFT",
            "option_type": "put",
            "direction": "long",
            "strike": 390.0,
            "expiry": "2026-03-27",
            "entry_price": 5.50,
            "contracts": 1,
            "entry_time": datetime(2026, 3, 19, 15, 50),
            "source": "broker_position_snapshots",
            "resolution_status": "matched",
            "quantity_trusted": True,
            "safe_for_automation": True,
            "broker_qty": 1,
            "db_qty": 1,
        },
        {
            "trade_id": 3,
            "ticker": "XOM",
            "option_type": "call",
            "direction": "short",
            "strike": 160.0,
            "expiry": "2026-03-27",
            "entry_price": 2.18,
            "contracts": 2,
            "entry_time": datetime(2026, 3, 19, 15, 50),
            "source": "broker_position_snapshots",
            "resolution_status": "quantity_mismatch",
            "quantity_trusted": False,
            "safe_for_automation": False,
            "broker_qty": -2,
            "db_qty": -1,
        },
    ]


@pytest.mark.asyncio
async def test_get_open_positions_falls_back_to_db_open_trades(monkeypatch):
    queries = MonitoringQueries()

    async def fake_resolved_view(service_name: str = "run_paper"):
        assert service_name == "run_paper"
        return {
            "available": False,
            "fresh": False,
            "reason": "missing",
            "error": None,
            "captured_at": None,
            "positions": [
                {
                    "trade_id": 9,
                    "ticker": "AMZN",
                    "asset_class": "us_equity",
                    "option_type": "",
                    "direction": "long",
                    "strike": None,
                    "expiry": "",
                    "entry_price": 214.16,
                    "contracts": 230,
                    "entry_time": datetime(2026, 3, 19, 9, 35),
                    "source": "db_open_trades",
                    "broker_snapshot_id": None,
                    "broker_symbol": None,
                    "broker_qty": None,
                    "db_qty": 230,
                    "unrealized_pl": None,
                    "resolution_status": "broker_truth_unavailable",
                    "quantity_trusted": False,
                    "safe_for_automation": False,
                }
            ],
        }

    monkeypatch.setattr("monitoring.db_queries.load_resolved_live_positions_view", fake_resolved_view)

    positions = await queries.get_open_positions()

    assert positions[0]["ticker"] == "AMZN"
    assert positions[0]["source"] == "db_open_trades"
    assert positions[0]["resolution_status"] == "broker_truth_unavailable"


@pytest.mark.asyncio
async def test_get_open_position_count_excludes_db_only_rows_when_broker_truth_available(monkeypatch):
    queries = MonitoringQueries()

    async def fake_resolved_view(service_name: str = "run_paper"):
        assert service_name == "run_paper"
        return {
            "available": True,
            "fresh": True,
            "reason": None,
            "error": None,
            "captured_at": datetime(2026, 3, 19, 15, 50),
            "positions": [
                {
                    "trade_id": 6,
                    "ticker": "MSFT",
                    "source": "broker_position_snapshots",
                    "resolution_status": "matched",
                },
                {
                    "trade_id": 9,
                    "ticker": "AMZN",
                    "source": "db_open_trades",
                    "resolution_status": "db_only",
                },
            ],
        }

    monkeypatch.setattr("monitoring.db_queries.load_resolved_live_positions_view", fake_resolved_view)

    count = await queries.get_open_position_count()

    assert count == 1


@pytest.mark.asyncio
async def test_get_open_position_count_uses_db_fallback_when_broker_truth_unavailable(monkeypatch):
    queries = MonitoringQueries()

    async def fake_resolved_view(service_name: str = "run_paper"):
        assert service_name == "run_paper"
        return {
            "available": False,
            "fresh": False,
            "reason": "missing",
            "error": None,
            "captured_at": None,
            "positions": [
                {
                    "trade_id": 9,
                    "ticker": "AMZN",
                    "source": "db_open_trades",
                    "resolution_status": "broker_truth_unavailable",
                }
            ],
        }

    monkeypatch.setattr("monitoring.db_queries.load_resolved_live_positions_view", fake_resolved_view)

    count = await queries.get_open_position_count()

    assert count == 1


@pytest.mark.asyncio
async def test_daily_summary_falls_back_to_daily_state_when_broker_truth_unavailable(monkeypatch):
    queries = MonitoringQueries()

    async def fake_broker_summary(service_name: str = "run_paper"):
        assert service_name == "run_paper"
        return {
            "available": False,
            "fresh": False,
            "reason": "query_error",
            "error": "db timeout",
            "position_count": 0,
            "unrealized_pnl": 0.0,
            "captured_at": None,
        }

    async def fake_fetchval(query, *args):
        if "FROM bars" in query:
            return 0
        if "FROM option_snapshots" in query:
            return 0
        if "FROM features" in query:
            return 0
        if "FROM feature_vectors" in query:
            return 0
        if "count(DISTINCT instrument_id)" in query:
            return 0
        if "SELECT count(*) FROM trades" in query:
            return 0
        if "FROM system_log" in query and "level = 'ERROR'" in query:
            return 0
        if "FROM service_events" in query and "severity = 'ERROR'" in query:
            return 0
        raise AssertionError(f"unexpected fetchval query: {query}")

    async def fake_fetchrow(query, *args):
        if "FROM daily_state" in query:
            return {
                "realized_pnl": 12.0,
                "unrealized_pnl": -9.5,
                "kill_switch_pnl": 0.0,
                "protect_mode": False,
                "swing_only_mode": False,
            }
        return None

    async def fake_fetch(query, *args):
        return []

    async def fake_latest_cycle():
        return None

    monkeypatch.setattr("monitoring.db_queries.summarize_latest_broker_positions", fake_broker_summary)
    monkeypatch.setattr("monitoring.db_queries.db.fetchval", fake_fetchval)
    monkeypatch.setattr("monitoring.db_queries.db.fetchrow", fake_fetchrow)
    monkeypatch.setattr("monitoring.db_queries.db.fetch", fake_fetch)
    monkeypatch.setattr(queries, "get_latest_scan_cycle", fake_latest_cycle)

    summary = await queries.get_daily_summary()

    assert summary["unrealized_pnl"] == -9.5
    assert summary["unrealized_pnl_source"] == "daily_state"
    assert summary["broker_truth_status"] == "query_error"


@pytest.mark.asyncio
async def test_get_open_positions_labels_unclassified_option_snapshot(monkeypatch):
    queries = MonitoringQueries()

    async def fake_resolved_view(service_name: str = "run_paper"):
        assert service_name == "run_paper"
        return {
            "available": True,
            "fresh": True,
            "reason": None,
            "error": None,
            "captured_at": datetime(2026, 3, 19, 15, 50),
            "positions": [
                {
                    "trade_id": None,
                    "ticker": "NOT_A_VALID_OPTION",
                    "asset_class": "option",
                    "option_type": "unclassified",
                    "direction": "long",
                    "strike": None,
                    "expiry": "",
                    "entry_price": 1.0,
                    "contracts": 1,
                    "entry_time": datetime(2026, 3, 19, 15, 50),
                    "source": "broker_position_snapshots",
                    "broker_snapshot_id": 15,
                    "broker_symbol": "NOT_A_VALID_OPTION",
                    "broker_qty": 1,
                    "db_qty": None,
                    "unrealized_pl": 0.0,
                    "resolution_status": "broker_only",
                    "quantity_trusted": True,
                    "safe_for_automation": False,
                },
            ],
        }

    monkeypatch.setattr("monitoring.db_queries.load_resolved_live_positions_view", fake_resolved_view)

    positions = await queries.get_open_positions()

    assert positions[0]["ticker"] == "NOT_A_VALID_OPTION"
    assert positions[0]["option_type"] == "unclassified"
    assert positions[0]["source"] == "broker_position_snapshots"


@pytest.mark.asyncio
async def test_get_open_positions_preserves_mixed_resolution_statuses(monkeypatch):
    queries = MonitoringQueries()

    async def fake_resolved_view(service_name: str = "run_paper"):
        assert service_name == "run_paper"
        captured = datetime(2026, 3, 19, 15, 50)
        return {
            "available": True,
            "fresh": True,
            "reason": None,
            "error": None,
            "captured_at": captured,
            "positions": [
                {
                    "trade_id": 1,
                    "ticker": "XOM",
                    "option_type": "call",
                    "direction": "long",
                    "strike": 160.0,
                    "expiry": "2026-03-27",
                    "entry_price": 2.18,
                    "contracts": 4,
                    "entry_time": captured,
                    "source": "broker_position_snapshots",
                    "resolution_status": "matched",
                    "quantity_trusted": True,
                    "safe_for_automation": True,
                },
                {
                    "trade_id": None,
                    "ticker": "PFE",
                    "option_type": "call",
                    "direction": "long",
                    "strike": 28.0,
                    "expiry": "2026-04-17",
                    "entry_price": 1.25,
                    "contracts": 2,
                    "entry_time": captured,
                    "source": "broker_position_snapshots",
                    "resolution_status": "broker_only",
                    "quantity_trusted": True,
                    "safe_for_automation": False,
                },
                {
                    "trade_id": 9,
                    "ticker": "AMZN",
                    "option_type": "",
                    "direction": "long",
                    "strike": None,
                    "expiry": "",
                    "entry_price": 214.16,
                    "contracts": 230,
                    "entry_time": captured,
                    "source": "db_open_trades",
                    "resolution_status": "db_only",
                    "quantity_trusted": False,
                    "safe_for_automation": False,
                },
                {
                    "trade_id": 10,
                    "ticker": "QQQ",
                    "option_type": "",
                    "direction": "long",
                    "strike": None,
                    "expiry": "",
                    "entry_price": 500.0,
                    "contracts": 10,
                    "entry_time": captured,
                    "source": "db_open_trades",
                    "resolution_status": "broker_truth_unavailable",
                    "quantity_trusted": False,
                    "safe_for_automation": False,
                },
            ],
        }

    monkeypatch.setattr("monitoring.db_queries.load_resolved_live_positions_view", fake_resolved_view)

    positions = await queries.get_open_positions()

    assert [p["resolution_status"] for p in positions] == [
        "matched",
        "broker_only",
        "db_only",
        "broker_truth_unavailable",
    ]


@pytest.mark.asyncio
async def test_report_pnl_prefers_broker_truth_snapshot(monkeypatch, capsys):
    async def fake_fetchrow(query, *args):
        assert "FROM daily_state" in query
        return {
            "realized_pnl": 10.0,
            "unrealized_pnl": 0.0,
            "kill_switch_pnl": 0.0,
            "streak_count": 0,
            "protect_mode": False,
            "swing_only_mode": False,
        }

    async def fake_broker_summary(service_name: str = "run_paper"):
        assert service_name == "run_paper"
        return {
            "available": True,
            "fresh": True,
            "reason": None,
            "error": None,
            "position_count": 3,
            "unrealized_pnl": -101.0,
            "captured_at": datetime(2026, 3, 19, 15, 58),
        }

    monkeypatch.setattr("scripts.eod_report.db.fetchrow", fake_fetchrow)
    monkeypatch.setattr("scripts.eod_report.summarize_latest_broker_positions", fake_broker_summary)

    await eod_report.report_pnl()

    output = capsys.readouterr().out
    assert "Unrealized P&L" in output
    assert "$-101.00" in output
    assert "broker-truth" in output.lower()


@pytest.mark.asyncio
async def test_report_pnl_fallback_labels_daily_state_source(monkeypatch, capsys):
    async def fake_fetchrow(query, *args):
        assert "FROM daily_state" in query
        return {
            "realized_pnl": 10.0,
            "unrealized_pnl": -55.0,
            "kill_switch_pnl": 0.0,
            "streak_count": 0,
            "protect_mode": False,
            "swing_only_mode": False,
        }

    async def fake_broker_summary(service_name: str = "run_paper"):
        assert service_name == "run_paper"
        return {
            "available": False,
            "fresh": False,
            "reason": "stale",
            "error": None,
            "position_count": 1,
            "unrealized_pnl": 0.0,
            "captured_at": datetime(2026, 3, 19, 15, 10),
        }

    monkeypatch.setattr("scripts.eod_report.db.fetchrow", fake_fetchrow)
    monkeypatch.setattr("scripts.eod_report.summarize_latest_broker_positions", fake_broker_summary)

    await eod_report.report_pnl()

    output = capsys.readouterr().out
    assert "$-55.00" in output
    assert "daily_state fallback" in output
    assert "stale" in output
