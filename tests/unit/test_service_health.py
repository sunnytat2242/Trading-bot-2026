from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from monitoring.service_health import MonitoringStateService


@pytest.mark.asyncio
async def test_build_operator_snapshot_normalizes_json_string_details(monkeypatch):
    service = MonitoringStateService(service_name="test-service")

    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_system_health",
        AsyncMock(return_value={"db_ok": True, "pool_size": 5, "pool_free": 4, "recent_errors_1h": 0}),
    )
    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_latest_service_heartbeat",
        AsyncMock(
            return_value={
                "status": "ready",
                "pid": 1234,
                "heartbeat_at": datetime.now(timezone.utc),
                "details": '{"phase":"startup","ready":true}',
            }
        ),
    )
    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_latest_reconciliation",
        AsyncMock(
            return_value={
                "started_at": datetime.now(timezone.utc),
                "matched_count": 1,
                "broker_only_count": 0,
                "db_only_count": 0,
                "qty_mismatch_count": 0,
                "repair_actions_count": 0,
            }
        ),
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
        AsyncMock(return_value={"db_ok": True, "pool_size": 5, "pool_free": 4, "recent_errors_1h": 0}),
    )
    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_latest_service_heartbeat",
        AsyncMock(
            return_value={
                "status": "ready",
                "pid": 1234,
                "heartbeat_at": datetime.now(timezone.utc),
                "details": "plain-text-heartbeat",
            }
        ),
    )
    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_latest_reconciliation",
        AsyncMock(return_value=None),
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
        AsyncMock(return_value={"db_ok": True, "pool_size": 5, "pool_free": 4, "recent_errors_1h": 0}),
    )
    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_latest_service_heartbeat",
        AsyncMock(
            return_value={
                "status": "ready",
                "pid": 1234,
                "heartbeat_at": datetime.now(timezone.utc),
                "details": '["stale", "shape"]',
            }
        ),
    )
    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_latest_reconciliation",
        AsyncMock(return_value=None),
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
        AsyncMock(return_value={"db_ok": True, "pool_size": 5, "pool_free": 4, "recent_errors_1h": 0}),
    )
    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_latest_service_heartbeat",
        AsyncMock(
            return_value={
                "status": "ready",
                "pid": 1234,
                "heartbeat_at": datetime.now(timezone.utc),
                "details": ["stale", "shape"],
            }
        ),
    )
    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_latest_reconciliation",
        AsyncMock(return_value=None),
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
        AsyncMock(return_value={"db_ok": True, "pool_size": 5, "pool_free": 4, "recent_errors_1h": 0}),
    )
    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_latest_service_heartbeat",
        AsyncMock(
            return_value={
                "status": "ready",
                "pid": 1234,
                "heartbeat_at": datetime.now(timezone.utc),
                "details": [],
            }
        ),
    )
    monkeypatch.setattr(
        "monitoring.service_health.monitoring_queries.get_latest_reconciliation",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "monitoring.service_health.execution_broker.get_account",
        AsyncMock(return_value=None),
    )

    snapshot = await service.build_operator_snapshot(include_positions=False)

    assert snapshot.details["raw_details"] == []
