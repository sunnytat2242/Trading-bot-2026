from __future__ import annotations

import pandas as pd

from services.options_backtest.underlying_parquet import normalize_yfinance_underlying, yfinance_symbol


def test_normalize_yfinance_underlying_flattens_multiindex_columns():
    index = pd.to_datetime(["2024-01-02", "2024-01-03"])
    columns = pd.MultiIndex.from_tuples(
        [
            ("Open", "SPY"),
            ("High", "SPY"),
            ("Low", "SPY"),
            ("Close", "SPY"),
            ("Adj Close", "SPY"),
            ("Volume", "SPY"),
            ("Dividends", "SPY"),
            ("Stock Splits", "SPY"),
        ]
    )
    frame = pd.DataFrame(
        [
            [470.0, 472.0, 469.0, 471.0, 469.5, 10_000, 0.0, 1.0],
            [471.0, 473.0, 470.5, 472.5, 471.0, 12_500, 0.0, 1.0],
        ],
        index=index,
        columns=columns,
    )

    normalized = normalize_yfinance_underlying("spy", frame)

    assert list(normalized.columns) == [
        "symbol",
        "date",
        "open",
        "high",
        "low",
        "close",
        "adjusted_close",
        "volume",
        "dividend_amount",
        "split_coefficient",
    ]
    assert normalized["symbol"].tolist() == ["SPY", "SPY"]
    assert normalized["volume"].tolist() == [10_000, 12_500]
    assert normalized["adjusted_close"].tolist() == [469.5, 471.0]


def test_yfinance_symbol_handles_provider_specific_aliases():
    assert yfinance_symbol("spy") == "SPY"
    assert yfinance_symbol("brk.b") == "BRK-B"
    assert yfinance_symbol("vix") == "^VIX"
