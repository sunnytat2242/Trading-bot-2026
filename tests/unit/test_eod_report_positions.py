from __future__ import annotations

from datetime import datetime

import pytest

from scripts import eod_report


def test_format_cli_open_position_line_includes_resolution_status():
    text = eod_report.format_cli_open_position_line(
        {
            "ticker": "MSFT",
            "option_type": "put",
            "strike": 390.0,
            "direction": "long",
            "contracts": 1,
            "entry_price": 5.50,
            "resolution_status": "matched",
        }
    )
    assert text == "MSFT P $390 L 1x @ $5.50 [matched]"


def test_format_cli_open_position_line_includes_quantity_mismatch_details():
    text = eod_report.format_cli_open_position_line(
        {
            "ticker": "XOM",
            "option_type": "call",
            "strike": 160.0,
            "direction": "long",
            "contracts": 4,
            "entry_price": 2.18,
            "resolution_status": "quantity_mismatch",
            "broker_qty": 4,
            "db_qty": 2,
        }
    )
    assert text == "XOM C $160 L 4x @ $2.18 [quantity_mismatch] broker=4 db=2"


@pytest.mark.asyncio
async def test_report_trades_includes_resolved_open_positions(monkeypatch, capsys):
    async def fake_fetch(query, *args):
        if "FROM trades t" in query and "WHERE t.entry_time >= CURRENT_DATE" in query:
            return []
        if "FROM trade_legs tl" in query:
            return []
        raise AssertionError(f"unexpected fetch query: {query}")

    async def fake_resolved_view(service_name: str = "run_paper"):
        assert service_name == "run_paper"
        return {
            "available": False,
            "fresh": False,
            "reason": "query_error",
            "error": "db timeout",
            "captured_at": datetime(2026, 3, 19, 15, 45),
            "positions": [
                {
                    "ticker": "MSFT",
                    "option_type": "put",
                    "strike": 390.0,
                    "direction": "long",
                    "contracts": 1,
                    "entry_price": 5.50,
                    "resolution_status": "matched",
                },
                {
                    "ticker": "XOM",
                    "option_type": "call",
                    "strike": 160.0,
                    "direction": "long",
                    "contracts": 4,
                    "entry_price": 2.18,
                    "resolution_status": "quantity_mismatch",
                    "broker_qty": 4,
                    "db_qty": 2,
                },
            ],
        }

    monkeypatch.setattr("scripts.eod_report.db.fetch", fake_fetch)
    monkeypatch.setattr("scripts.eod_report.load_resolved_live_positions_view", fake_resolved_view)

    await eod_report.report_trades()

    output = capsys.readouterr().out
    assert "Resolved Open Positions" in output
    assert "broker-truth unavailable (query_error)" in output
    assert "MSFT P $390 L 1x @ $5.50 [matched]" in output
    assert "XOM C $160 L 4x @ $2.18 [quantity_mismatch] broker=4 db=2" in output
