"""
Export recent rejected candidates from scan-cycle metadata and append forward returns.

Usage:
    venv/bin/python scripts/enrich_rejected_candidate_report.py --days 7
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from data.execution import execution_broker
from db.connection import db
from services.trade_feedback.learning_analytics import (
    REJECTED_CANDIDATE_REPORT_PATH,
    enrich_rejected_candidate_rows,
    flatten_rejected_candidate_rows,
    render_rejected_candidate_summary,
    summarize_rejected_candidate_rows,
)
from services.trade_feedback.queries import TradeFeedbackQueries


async def _run(days: int, output_path: Path) -> None:
    await db.init()
    try:
        queries = TradeFeedbackQueries()
        scan_cycles = await queries.get_recent_scan_cycles(days=days)
        rows = flatten_rejected_candidate_rows(scan_cycles)
        enriched = await enrich_rejected_candidate_rows(rows, fetch_bars=execution_broker.get_bars)
    finally:
        await db.close()

    if not enriched:
        print("No rejected candidate learning rows found.")
        return

    with output_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(enriched[0].keys()))
        writer.writeheader()
        writer.writerows(enriched)

    summary = summarize_rejected_candidate_rows(enriched)
    print(f"Wrote {len(enriched)} enriched rows to {output_path}")
    print(render_rejected_candidate_summary(summary))


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Export recent rejected candidate learning rows with forward returns."
    )
    parser.add_argument("--days", type=int, default=7, help="Lookback window in days")
    parser.add_argument("--output", default=str(REJECTED_CANDIDATE_REPORT_PATH))
    args = parser.parse_args()

    asyncio.run(_run(days=args.days, output_path=Path(args.output)))


if __name__ == "__main__":
    main()
