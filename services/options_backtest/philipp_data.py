from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Optional

import duckdb
import pandas as pd

from services.options_backtest.models import BacktestQuote


@dataclass(frozen=True)
class PhilippContractRow:
    contract_id: str
    symbol: str
    expiration: date
    strike: float
    option_type: str
    mark: float
    bid: float
    ask: float
    volume: int
    open_interest: int
    quote_date: date
    delta: float
    dte: int


class PhilippOptionsDataset:
    """Research-only daily options dataset loader backed by DuckDB.

    This dataset is end-of-day chain history. It is useful for comparing exit
    logic, but it is not an intraday execution-quality or fill-quality source.
    """

    def __init__(
        self,
        connection: Optional[duckdb.DuckDBPyConnection] = None,
        local_paths: Optional[dict[str, str | Path]] = None,
    ):
        self._connection = connection or duckdb.connect()
        self._local_paths = {
            ticker.upper(): str(path)
            for ticker, path in (local_paths or {}).items()
        }

    @staticmethod
    def _options_url(ticker: str) -> str:
        return f"https://static.philippdubach.com/data/options/{ticker.lower()}/options.parquet"

    def _options_source(self, ticker: str) -> str:
        normalized = ticker.upper()
        if normalized in self._local_paths:
            return self._local_paths[normalized]
        return self._options_url(normalized)

    def select_entry_contract(
        self,
        *,
        ticker: str,
        trade_date: date,
        option_type: str,
        target_dte: int = 8,
        min_dte: int = 5,
        max_dte: int = 14,
        min_abs_delta: float = 0.2,
        max_abs_delta: float = 0.8,
        target_abs_delta: float = 0.45,
        min_volume: int = 1,
    ) -> Optional[PhilippContractRow]:
        query = f"""
            SELECT
                contract_id,
                symbol,
                expiration,
                strike,
                type,
                mark,
                bid,
                ask,
                volume,
                open_interest,
                date,
                delta,
                DATE_DIFF('day', date, expiration) AS dte
            FROM read_parquet('{self._options_url(ticker)}')
            WHERE date = ?
              AND type = ?
              AND bid IS NOT NULL
              AND ask IS NOT NULL
              AND mark IS NOT NULL
              AND volume >= ?
              AND ABS(delta) BETWEEN ? AND ?
              AND DATE_DIFF('day', date, expiration) BETWEEN ? AND ?
            ORDER BY
                ABS(ABS(delta) - ?) ASC,
                ABS(DATE_DIFF('day', date, expiration) - ?) ASC,
                volume DESC,
                open_interest DESC,
                contract_id ASC
            LIMIT 1
        """
        source = self._options_source(ticker)
        query = query.replace(self._options_url(ticker), source)
        df = self._connection.execute(
            query,
            (
                trade_date,
                option_type,
                min_volume,
                min_abs_delta,
                max_abs_delta,
                min_dte,
                max_dte,
                target_abs_delta,
                target_dte,
            ),
        ).fetchdf()
        if df.empty:
            return None
        row = df.iloc[0]
        open_interest = row["open_interest"]
        if pd.isna(open_interest):
            open_interest = 0
        return PhilippContractRow(
            contract_id=str(row["contract_id"]),
            symbol=str(row["symbol"]),
            expiration=row["expiration"],
            strike=float(row["strike"]),
            option_type=str(row["type"]),
            mark=float(row["mark"]),
            bid=float(row["bid"]),
            ask=float(row["ask"]),
            volume=int(row["volume"]),
            open_interest=int(open_interest),
            quote_date=row["date"],
            delta=float(row["delta"]),
            dte=int(row["dte"]),
        )

    def load_contract_history(
        self,
        *,
        ticker: str,
        contract_id: str,
        start_date: date,
        end_date: date,
    ) -> list[BacktestQuote]:
        query = f"""
            SELECT
                date,
                expiration,
                bid,
                ask,
                mark
            FROM read_parquet('{self._options_url(ticker)}')
            WHERE contract_id = ?
              AND date BETWEEN ? AND ?
              AND bid IS NOT NULL
              AND ask IS NOT NULL
              AND mark IS NOT NULL
            ORDER BY date ASC
        """
        source = self._options_source(ticker)
        query = query.replace(self._options_url(ticker), source)
        df = self._connection.execute(query, (contract_id, start_date, end_date)).fetchdf()
        quotes: list[BacktestQuote] = []
        if df.empty:
            return quotes
        for _, row in df.sort_values("date").iterrows():
            ts = datetime.combine(row["date"], datetime.min.time(), tzinfo=timezone.utc)
            dte = (row["expiration"] - row["date"]).days
            quotes.append(
                BacktestQuote(
                    timestamp=ts,
                    # End-of-day proxy quote from the daily dataset, not an
                    # executable intraday bid/ask stream.
                    bid=float(row["bid"]),
                    ask=float(row["ask"]),
                    mid=float(row["mark"]),
                    underlying_price=0.0,
                    dte=int(dte),
                )
            )
        return quotes
