from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.options_backtest.underlying_parquet import export_underlying_parquet, parquet_row_count


def _output_path(symbol: str, output_root: Path) -> Path:
    return output_root / symbol.lower() / "underlying.parquet"


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and write local underlying parquet data.")
    parser.add_argument("--symbols", required=True, help="Comma-separated tickers, for example spy,qqq,iwm")
    parser.add_argument("--output-root", default="data")
    parser.add_argument("--period", default="max")
    parser.add_argument("--start-date")
    parser.add_argument("--end-date")
    parser.add_argument("--force", action="store_true", help="Overwrite even when a non-empty parquet already exists")
    args = parser.parse_args()

    output_root = Path(args.output_root)
    symbols = [symbol.strip() for symbol in args.symbols.split(",") if symbol.strip()]
    if not symbols:
        raise SystemExit("No symbols provided")

    for symbol in symbols:
        destination = _output_path(symbol, output_root)
        existing_rows = parquet_row_count(destination)
        if existing_rows > 0 and not args.force:
            print(f"{symbol.upper()}: skip existing parquet with {existing_rows} rows at {destination}")
            continue

        result = export_underlying_parquet(
            symbol,
            destination,
            period=args.period,
            start=args.start_date,
            end=args.end_date,
        )
        print(
            f"{result.symbol}: wrote {result.row_count} rows "
            f"({result.start_date} -> {result.end_date}) "
            f"from {result.source_symbol} to {result.output_path}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
