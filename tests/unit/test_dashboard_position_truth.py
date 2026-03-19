from __future__ import annotations

from datetime import date, datetime, timezone

from monitoring.dashboard_position_truth import (
    build_dashboard_snapshot_view,
    load_dashboard_resolved_positions,
)


def test_build_dashboard_snapshot_view_marks_stale_rows():
    snapshot_view = build_dashboard_snapshot_view(
        [
            {
                "snapshot_id": 1,
                "captured_at": datetime(2026, 3, 19, 15, 0, tzinfo=timezone.utc),
                "underlying": "XOM",
                "option_type": "C",
                "expiry": date(2026, 3, 27),
                "strike": 160.0,
                "qty": 4,
                "avg_entry_price": 2.18,
                "unrealized_pl": 12.0,
                "symbol": "XOM260327C00160000",
                "asset_class": "option",
            }
        ],
        now=datetime(2026, 3, 19, 15, 30, tzinfo=timezone.utc),
    )

    assert snapshot_view["available"] is False
    assert snapshot_view["reason"] == "stale"


def test_load_dashboard_resolved_positions_handles_query_error_as_broker_unavailable():
    def fake_query(sql: str, params=None):
        if "broker_position_snapshots" in sql:
            raise RuntimeError("dashboard broker query failed")
        if "FROM trades t" in sql:
            return [
                {
                    "trade_id": 1,
                    "ticker": "AMZN",
                    "direction": "long",
                    "option_type": "stk",
                    "option_contract": "AMZN:1",
                    "strike": None,
                    "expiry": None,
                    "contracts": 230,
                    "entry_price": 214.16,
                    "entry_time": datetime(2026, 3, 19, 9, 35),
                }
            ]
        raise AssertionError(f"unexpected sql: {sql}")

    view = load_dashboard_resolved_positions(fake_query)

    assert view["available"] is False
    assert view["reason"] == "query_error"
    assert view["positions"][0]["resolution_status"] == "broker_truth_unavailable"
    assert view["positions"][0]["source"] == "db_open_trades"


def test_load_dashboard_resolved_positions_keeps_mixed_resolution_states():
    captured_at = datetime(2026, 3, 19, 15, 50, tzinfo=timezone.utc)

    def fake_query(sql: str, params=None):
        if "broker_position_snapshots" in sql:
            return [
                {
                    "snapshot_id": 11,
                    "captured_at": captured_at,
                    "symbol": "XOM260327C00160000",
                    "asset_class": "option",
                    "underlying": "XOM",
                    "option_type": "C",
                    "expiry": date(2026, 3, 27),
                    "strike": 160.0,
                    "qty": 4,
                    "avg_entry_price": 2.18,
                    "unrealized_pl": 12.0,
                },
                {
                    "snapshot_id": 12,
                    "captured_at": captured_at,
                    "symbol": "PFE260417C00028000",
                    "asset_class": "option",
                    "underlying": "PFE",
                    "option_type": "C",
                    "expiry": date(2026, 4, 17),
                    "strike": 28.0,
                    "qty": 2,
                    "avg_entry_price": 1.25,
                    "unrealized_pl": 10.0,
                },
            ]
        if "FROM trades t" in sql:
            return [
                {
                    "trade_id": 3,
                    "ticker": "XOM",
                    "direction": "long",
                    "option_type": "call",
                    "option_contract": "XOM:3",
                    "strike": 160.0,
                    "expiry": date(2026, 3, 27),
                    "contracts": 2,
                    "entry_price": 2.22,
                    "entry_time": datetime(2026, 3, 19, 10, 15),
                },
                {
                    "trade_id": 9,
                    "ticker": "AMZN",
                    "direction": "long",
                    "option_type": "stk",
                    "option_contract": "AMZN:9",
                    "strike": None,
                    "expiry": None,
                    "contracts": 230,
                    "entry_price": 214.16,
                    "entry_time": datetime(2026, 3, 19, 9, 35),
                },
            ]
        raise AssertionError(f"unexpected sql: {sql}")

    view = load_dashboard_resolved_positions(
        fake_query,
        now=datetime(2026, 3, 19, 15, 55, tzinfo=timezone.utc),
    )

    assert [row["resolution_status"] for row in view["positions"]] == [
        "quantity_mismatch",
        "broker_only",
        "db_only",
    ]
