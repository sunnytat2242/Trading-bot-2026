from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

import pandas as pd
import pyarrow.parquet as pq

EXPORT_COLUMNS = [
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

YFINANCE_TICKER_OVERRIDES = {
    "BRK.B": "BRK-B",
    "VIX": "^VIX",
}


@dataclass(frozen=True)
class UnderlyingExportResult:
    symbol: str
    source_symbol: str
    row_count: int
    start_date: str
    end_date: str
    output_path: Path


def yfinance_symbol(symbol: str) -> str:
    normalized = symbol.upper()
    return YFINANCE_TICKER_OVERRIDES.get(normalized, normalized)


def parquet_row_count(path: Path) -> int:
    if not path.exists():
        return 0
    return pq.ParquetFile(path).metadata.num_rows


def normalize_yfinance_underlying(symbol: str, df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return pd.DataFrame(columns=EXPORT_COLUMNS)

    frame = df.copy()
    if isinstance(frame.columns, pd.MultiIndex):
        frame.columns = frame.columns.get_level_values(0)

    frame = frame.reset_index().rename(columns=str.lower)
    if "date" not in frame.columns and "index" in frame.columns:
        frame = frame.rename(columns={"index": "date"})
    rename_map = {
        "adj close": "adjusted_close",
        "adjclose": "adjusted_close",
        "dividends": "dividend_amount",
        "stock splits": "split_coefficient",
        "stock_splits": "split_coefficient",
    }
    frame = frame.rename(columns=rename_map)

    frame["symbol"] = symbol.upper()
    frame["date"] = pd.to_datetime(frame["date"]).dt.tz_localize(None)
    frame["adjusted_close"] = frame.get("adjusted_close", frame["close"])
    frame["dividend_amount"] = frame.get("dividend_amount", 0.0)
    frame["split_coefficient"] = frame.get("split_coefficient", 1.0)

    for column in [
        "open",
        "high",
        "low",
        "close",
        "adjusted_close",
        "dividend_amount",
        "split_coefficient",
    ]:
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    frame["volume"] = pd.to_numeric(frame["volume"], errors="coerce").fillna(0).astype("int64")

    frame = frame[EXPORT_COLUMNS].dropna(
        subset=["date", "open", "high", "low", "close", "adjusted_close"]
    )
    frame = (
        frame.sort_values("date")
        .drop_duplicates(subset=["date"], keep="last")
        .reset_index(drop=True)
    )
    return frame


def fetch_yfinance_underlying(
    symbol: str,
    *,
    period: str = "max",
    start: str | None = None,
    end: str | None = None,
) -> pd.DataFrame:
    import yfinance as yf

    yf_symbol = yfinance_symbol(symbol)
    download_kwargs = {
        "progress": False,
        "auto_adjust": False,
        "actions": True,
    }
    if start or end:
        download_kwargs["start"] = start
        download_kwargs["end"] = end
    else:
        download_kwargs["period"] = period
    return yf.download(yf_symbol, **download_kwargs)


def export_underlying_parquet(
    symbol: str,
    output_path: str | Path,
    *,
    period: str = "max",
    start: str | None = None,
    end: str | None = None,
) -> UnderlyingExportResult:
    raw = fetch_yfinance_underlying(symbol, period=period, start=start, end=end)
    normalized = normalize_yfinance_underlying(symbol, raw)
    if normalized.empty:
        raise ValueError(f"No underlying rows returned for {symbol}")

    destination = Path(output_path)
    destination.parent.mkdir(parents=True, exist_ok=True)

    with NamedTemporaryFile(
        dir=destination.parent, prefix=destination.stem + ".", suffix=".parquet", delete=False
    ) as handle:
        temp_path = Path(handle.name)
    try:
        normalized.to_parquet(temp_path, index=False)
        temp_rows = parquet_row_count(temp_path)
        if temp_rows <= 0:
            raise ValueError(f"Refusing to write empty parquet for {symbol}")
        temp_path.replace(destination)
    finally:
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)

    return UnderlyingExportResult(
        symbol=symbol.upper(),
        source_symbol=yfinance_symbol(symbol),
        row_count=len(normalized),
        start_date=str(normalized["date"].min().date()),
        end_date=str(normalized["date"].max().date()),
        output_path=destination,
    )
