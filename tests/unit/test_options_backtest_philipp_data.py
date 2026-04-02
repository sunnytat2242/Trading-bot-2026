from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

pytest.importorskip("duckdb")

from services.options_backtest.philipp_data import PhilippOptionsDataset


class _FakeConnection:
    def __init__(self, responses: list[pd.DataFrame]):
        self.responses = responses
        self.calls: list[tuple[str, tuple]] = []

    def execute(self, query: str, params: tuple):
        self.calls.append((query, params))
        return self

    def fetchdf(self) -> pd.DataFrame:
        return self.responses[len(self.calls) - 1]


def test_select_entry_contract_prefers_delta_then_volume():
    conn = _FakeConnection(
        [
            pd.DataFrame(
                [
                    {
                        "contract_id": "XOM260327C00160000",
                        "symbol": "XOM",
                        "expiration": date(2026, 3, 27),
                        "strike": 160.0,
                        "type": "call",
                        "mark": 2.4,
                        "bid": 2.3,
                        "ask": 2.5,
                        "volume": 500,
                        "open_interest": 700,
                        "date": date(2026, 3, 19),
                        "delta": 0.44,
                        "dte": 8,
                    },
                    {
                        "contract_id": "XOM260327C00157500",
                        "symbol": "XOM",
                        "expiration": date(2026, 3, 27),
                        "strike": 157.5,
                        "type": "call",
                        "mark": 3.5,
                        "bid": 3.4,
                        "ask": 3.6,
                        "volume": 1200,
                        "open_interest": 1300,
                        "date": date(2026, 3, 19),
                        "delta": 0.55,
                        "dte": 8,
                    },
                ]
            )
        ]
    )
    dataset = PhilippOptionsDataset(connection=conn)

    contract = dataset.select_entry_contract(
        ticker="XOM",
        trade_date=date(2026, 3, 19),
        option_type="call",
    )

    assert contract is not None
    assert contract.contract_id == "XOM260327C00160000"


def test_select_entry_contract_uses_local_path_override():
    conn = _FakeConnection(
        [
            pd.DataFrame(
                [
                    {
                        "contract_id": "SPY250117C00580000",
                        "symbol": "SPY",
                        "expiration": date(2025, 1, 17),
                        "strike": 580.0,
                        "type": "call",
                        "mark": 4.2,
                        "bid": 4.1,
                        "ask": 4.3,
                        "volume": 100,
                        "open_interest": 200,
                        "date": date(2025, 1, 15),
                        "delta": 0.45,
                        "dte": 2,
                    }
                ]
            )
        ]
    )
    dataset = PhilippOptionsDataset(connection=conn, local_paths={"SPY": "data/options.parquet"})

    dataset.select_entry_contract(
        ticker="SPY",
        trade_date=date(2025, 1, 15),
        option_type="call",
    )

    query, _ = conn.calls[0]
    assert "data/options.parquet" in query
    assert "static.philippdubach.com" not in query


def test_load_contract_history_builds_sorted_quotes():
    conn = _FakeConnection(
        [
            pd.DataFrame(
                [
                    {
                        "date": date(2026, 3, 20),
                        "expiration": date(2026, 3, 27),
                        "bid": 2.5,
                        "ask": 2.7,
                        "mark": 2.6,
                    },
                    {
                        "date": date(2026, 3, 19),
                        "expiration": date(2026, 3, 27),
                        "bid": 2.3,
                        "ask": 2.5,
                        "mark": 2.4,
                    },
                ]
            )
        ]
    )
    dataset = PhilippOptionsDataset(connection=conn)

    quotes = dataset.load_contract_history(
        ticker="xom",
        contract_id="XOM260327C00160000",
        start_date=date(2026, 3, 19),
        end_date=date(2026, 3, 20),
    )

    assert [quote.mid for quote in quotes] == [2.4, 2.6]
    assert [quote.dte for quote in quotes] == [8, 7]


def test_load_contract_history_uses_local_path_override():
    conn = _FakeConnection(
        [
            pd.DataFrame(
                [
                    {
                        "date": date(2025, 1, 15),
                        "expiration": date(2025, 1, 17),
                        "bid": 4.1,
                        "ask": 4.3,
                        "mark": 4.2,
                    }
                ]
            )
        ]
    )
    dataset = PhilippOptionsDataset(connection=conn, local_paths={"SPY": "data/options.parquet"})

    dataset.load_contract_history(
        ticker="SPY",
        contract_id="SPY250117C00580000",
        start_date=date(2025, 1, 15),
        end_date=date(2025, 1, 17),
    )

    query, _ = conn.calls[0]
    assert "data/options.parquet" in query
    assert "static.philippdubach.com" not in query


def test_select_entry_contract_returns_none_when_no_match():
    conn = _FakeConnection([pd.DataFrame(columns=["contract_id"])])
    dataset = PhilippOptionsDataset(connection=conn)

    contract = dataset.select_entry_contract(
        ticker="XOM",
        trade_date=date(2026, 3, 19),
        option_type="call",
    )

    assert contract is None


def test_load_contract_history_returns_empty_list_when_missing():
    conn = _FakeConnection([pd.DataFrame(columns=["date", "expiration", "bid", "ask", "mark"])])
    dataset = PhilippOptionsDataset(connection=conn)

    quotes = dataset.load_contract_history(
        ticker="xom",
        contract_id="XOM260327C00160000",
        start_date=date(2026, 3, 19),
        end_date=date(2026, 3, 20),
    )

    assert quotes == []
