"""
Append forward underlying returns to the mega-cap same-bar override CSV and print a summary.

Usage:
    venv/bin/python scripts/enrich_mega_cap_override_report.py
    venv/bin/python scripts/enrich_mega_cap_override_report.py --input logs/mega_cap_same_bar_overrides.csv
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from data.execution import execution_broker
from engine.mega_cap_override_tracker import (
    MEGA_CAP_OVERRIDE_REPORT_PATH,
    enrich_mega_cap_override_rows,
    render_mega_cap_override_summary,
    summarize_enriched_mega_cap_override_rows,
)


async def _run(input_path: Path, output_path: Path) -> None:
    if not input_path.exists():
        raise SystemExit(f"input file not found: {input_path}")

    with input_path.open("r", newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    enriched = await enrich_mega_cap_override_rows(rows, fetch_bars=execution_broker.get_bars)
    fieldnames = list(enriched[0].keys()) if enriched else []

    with output_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(enriched)

    summary = summarize_enriched_mega_cap_override_rows(enriched)
    print(f"Wrote {len(enriched)} enriched rows to {output_path}")
    print(render_mega_cap_override_summary(summary))


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Enrich mega-cap same-bar override CSV with forward returns."
    )
    parser.add_argument("--input", default=str(MEGA_CAP_OVERRIDE_REPORT_PATH))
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
