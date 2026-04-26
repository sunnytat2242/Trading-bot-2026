"""
Update early-sector shadow CSV rows with forward underlying returns.

Usage:
    .venv/bin/python scripts/enrich_early_sector_shadow.py
    .venv/bin/python scripts/enrich_early_sector_shadow.py --input logs/early_sector_shadow.csv
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from data.execution import execution_broker
from engine.early_momentum import DEFAULT_SHADOW_EVENT_PATH, enrich_shadow_event_csv


async def _run(input_path: Path, output_path: Path | None) -> None:
    enriched = await enrich_shadow_event_csv(
        input_path=input_path,
        output_path=output_path,
        fetch_bars=execution_broker.get_bars,
    )
    destination = output_path or input_path
    print(f"Wrote {len(enriched)} enriched rows to {destination}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Enrich early-sector shadow CSV with forward returns."
    )
    parser.add_argument("--input", default=str(DEFAULT_SHADOW_EVENT_PATH))
    parser.add_argument("--output", help="Defaults to overwriting the input file in place")
    args = parser.parse_args()

    input_path = Path(args.input)
    if not input_path.exists():
        raise SystemExit(f"input file not found: {input_path}")
    output_path = Path(args.output) if args.output else None
    asyncio.run(_run(input_path=input_path, output_path=output_path))


if __name__ == "__main__":
    main()
