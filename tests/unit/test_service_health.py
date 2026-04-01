from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from monitoring.service_health import MonitoringStateService


@pytest.mark.asyncio
async def test_build_operator_snapshot_normalizes_json_string_details(monkeypatch):
    service = MonitoringStateService(service_name="test-service")

    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_system_health",
        AsyncMock(
            return_value={"db_ok": True, "pool_size": 5, "pool_free": 4, "recent_errors_1h": 0}
        ),
    )
    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_latest_service_heartbeat",
        AsyncMock(
            return_value={
                "status": "ready",
                "pid": 1234,
                "heartbeat_at": datetime.now(UTC),
                "details": '{"phase":"startup","ready":true}',
            }
        ),
    )
    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_latest_reconciliation",
        AsyncMock(
            return_value={
                "started_at": datetime.now(UTC),
                "matched_count": 1,
                "broker_only_count": 0,
                "db_only_count": 0,
                "qty_mismatch_count": 0,
                "repair_actions_count": 0,
            }
        ),
    )
    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_daily_summary",
        AsyncMock(return_value={"realized_pnl": 0, "unrealized_pnl": 0}),
    )
    monkeypatch.setattr(
        "monitoring.service_health.execution_broker.get_account",
        AsyncMock(return_value=None),
    )

    snapshot = await service.build_operator_snapshot(include_positions=False)

    assert snapshot.service_status == "ready"
    assert snapshot.details["phase"] == "startup"
    assert snapshot.details["ready"] is True
    assert snapshot.details["startup_reconciliation"]["matched_count"] == 1


@pytest.mark.asyncio
async def test_build_operator_snapshot_handles_non_json_string_details(monkeypatch):
    service = MonitoringStateService(service_name="test-service")

    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_system_health",
        AsyncMock(
            return_value={"db_ok": True, "pool_size": 5, "pool_free": 4, "recent_errors_1h": 0}
        ),
    )
    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_latest_service_heartbeat",
        AsyncMock(
            return_value={
                "status": "ready",
                "pid": 1234,
                "heartbeat_at": datetime.now(UTC),
                "details": "plain-text-heartbeat",
            }
        ),
    )
    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_latest_reconciliation",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_daily_summary",
        AsyncMock(return_value={"realized_pnl": 0, "unrealized_pnl": 0}),
    )
    monkeypatch.setattr(
        "monitoring.service_health.execution_broker.get_account",
        AsyncMock(return_value=None),
    )

    snapshot = await service.build_operator_snapshot(include_positions=False)

    assert snapshot.details["raw_details"] == "plain-text-heartbeat"


@pytest.mark.asyncio
async def test_build_operator_snapshot_handles_non_object_json_details(monkeypatch):
    service = MonitoringStateService(service_name="test-service")

    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_system_health",
        AsyncMock(
            return_value={"db_ok": True, "pool_size": 5, "pool_free": 4, "recent_errors_1h": 0}
        ),
    )
    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_latest_service_heartbeat",
        AsyncMock(
            return_value={
                "status": "ready",
                "pid": 1234,
                "heartbeat_at": datetime.now(UTC),
                "details": '["stale", "shape"]',
            }
        ),
    )
    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_latest_reconciliation",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_daily_summary",
        AsyncMock(return_value={"realized_pnl": 0, "unrealized_pnl": 0}),
    )
    monkeypatch.setattr(
        "monitoring.service_health.execution_broker.get_account",
        AsyncMock(return_value=None),
    )

    snapshot = await service.build_operator_snapshot(include_positions=False)

    assert snapshot.details["raw_details"] == '["stale", "shape"]'


@pytest.mark.asyncio
async def test_build_operator_snapshot_preserves_native_non_object_details(monkeypatch):
    service = MonitoringStateService(service_name="test-service")

    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_system_health",
        AsyncMock(
            return_value={"db_ok": True, "pool_size": 5, "pool_free": 4, "recent_errors_1h": 0}
        ),
    )
    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_latest_service_heartbeat",
        AsyncMock(
            return_value={
                "status": "ready",
                "pid": 1234,
                "heartbeat_at": datetime.now(UTC),
                "details": ["stale", "shape"],
            }
        ),
    )
    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_latest_reconciliation",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_daily_summary",
        AsyncMock(return_value={"realized_pnl": 0, "unrealized_pnl": 0}),
    )
    monkeypatch.setattr(
        "monitoring.service_health.execution_broker.get_account",
        AsyncMock(return_value=None),
    )

    snapshot = await service.build_operator_snapshot(include_positions=False)

    assert snapshot.details["raw_details"] == ["stale", "shape"]


@pytest.mark.asyncio
async def test_build_operator_snapshot_preserves_falsy_native_details(monkeypatch):
    service = MonitoringStateService(service_name="test-service")

    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_system_health",
        AsyncMock(
            return_value={"db_ok": True, "pool_size": 5, "pool_free": 4, "recent_errors_1h": 0}
        ),
    )
    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_latest_service_heartbeat",
        AsyncMock(
            return_value={
                "status": "ready",
                "pid": 1234,
                "heartbeat_at": datetime.now(UTC),
                "details": [],
            }
        ),
    )
    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_latest_reconciliation",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_daily_summary",
        AsyncMock(return_value={"realized_pnl": 0, "unrealized_pnl": 0}),
    )
    monkeypatch.setattr(
        "monitoring.service_health.execution_broker.get_account",
        AsyncMock(return_value=None),
    )

    snapshot = await service.build_operator_snapshot(include_positions=False)

    assert snapshot.details["raw_details"] == []


@pytest.mark.asyncio
async def test_build_operator_snapshot_uses_daily_summary_for_day_pnl(monkeypatch):
    service = MonitoringStateService(service_name="test-service")

    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_system_health",
        AsyncMock(
            return_value={"db_ok": True, "pool_size": 5, "pool_free": 4, "recent_errors_1h": 0}
        ),
    )
    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_latest_service_heartbeat",
        AsyncMock(
            return_value={
                "status": "ready",
                "pid": 1234,
                "heartbeat_at": datetime.now(UTC),
                "details": {},
            }
        ),
    )
    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_latest_reconciliation",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_daily_summary",
        AsyncMock(return_value={"realized_pnl": -754.45, "unrealized_pnl": 0.0}),
    )
    monkeypatch.setattr(
        "monitoring.service_health.execution_broker.get_account",
        AsyncMock(return_value={"equity": "102508.69", "buying_power": "410034.76"}),
    )

    snapshot = await service.build_operator_snapshot(include_positions=False)

    assert snapshot.account is not None
    assert snapshot.account.equity == pytest.approx(102508.69)
    assert snapshot.account.buying_power == pytest.approx(410034.76)
    assert snapshot.account.realized_pnl == pytest.approx(-754.45)
    assert snapshot.account.unrealized_pnl == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_build_operator_snapshot_zeros_day_pnl_when_daily_summary_errors(monkeypatch):
    service = MonitoringStateService(service_name="test-service")

    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_system_health",
        AsyncMock(
            return_value={"db_ok": True, "pool_size": 5, "pool_free": 4, "recent_errors_1h": 0}
        ),
    )
    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_latest_service_heartbeat",
        AsyncMock(
            return_value={
                "status": "ready",
                "pid": 1234,
                "heartbeat_at": datetime.now(UTC),
                "details": {},
            }
        ),
    )
    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_latest_reconciliation",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_daily_summary",
        AsyncMock(return_value={"error": "db unavailable"}),
    )
    monkeypatch.setattr(
        "monitoring.service_health.execution_broker.get_account",
        AsyncMock(return_value={"equity": "102508.69", "buying_power": "410034.76"}),
    )

    snapshot = await service.build_operator_snapshot(include_positions=False)

    assert snapshot.account is not None
    assert snapshot.account.realized_pnl == 0.0
    assert snapshot.account.unrealized_pnl == 0.0
