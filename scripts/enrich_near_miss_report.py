"""
Append forward underlying returns to the near-miss rejection CSV.

Usage:
    venv/bin/python scripts/enrich_near_miss_report.py
    venv/bin/python scripts/enrich_near_miss_report.py --input logs/near_miss_rejections.csv
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from data.execution import execution_broker
from engine.near_miss import NEAR_MISS_REPORT_PATH, enrich_near_miss_rows


async def _run(input_path: Path, output_path: Path) -> None:
    if not input_path.exists():
        raise SystemExit(f"input file not found: {input_path}")

    with input_path.open("r", newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    enriched = await enrich_near_miss_rows(rows, fetch_bars=execution_broker.get_bars)
    fieldnames = list(enriched[0].keys()) if enriched else []

    with output_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(enriched)

    print(f"Wrote {len(enriched)} enriched rows to {output_path}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Enrich near-miss rejection CSV with forward returns."
    )
    parser.add_argument("--input", default=str(NEAR_MISS_REPORT_PATH))
    parser.add_argument("--output", help="Defaults to <input>_enriched.csv")
    args = parser.parse_args()

    input_path = Path(args.input)
    output_path = (
        Path(args.output)
        if args.output
        else input_path.with_name(f"{input_path.stem}_enriched.csv")
    )
    asyncio.run(_run(input_path=input_path, output_path=output_path))


if __name__ == "__main__":
    main()
