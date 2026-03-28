"""
Export recent closed option trades with direction-aware underlying excursion metrics.

Usage:
    venv/bin/python scripts/enrich_trade_excursion_report.py --days 14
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
    TRADE_EXCURSION_REPORT_PATH,
    build_trade_excursion_rows,
    enrich_closed_trade_excursion_rows,
    render_trade_excursion_summary,
    summarize_trade_excursion_rows,
)
from services.trade_feedback.queries import TradeFeedbackQueries


async def _run(days: int, output_path: Path) -> None:
    await db.init()
    try:
        queries = TradeFeedbackQueries()
        closed_option_trades = await queries.get_recent_closed_option_trades(days=days)
        rows = build_trade_excursion_rows(closed_option_trades)
        enriched = await enrich_closed_trade_excursion_rows(
            rows,
            fetch_bars=execution_broker.get_bars,
        )
    finally:
        await db.close()

    if not enriched:
        print("No closed option trades found for excursion learning.")
        return

    with output_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(enriched[0].keys()))
        writer.writeheader()
        writer.writerows(enriched)

    summary = summarize_trade_excursion_rows(enriched)
    print(f"Wrote {len(enriched)} enriched rows to {output_path}")
    print(render_trade_excursion_summary(summary))


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Export recent closed option trades with excursion learning metrics."
    )
    parser.add_argument("--days", type=int, default=14, help="Lookback window in days")
    parser.add_argument("--output", default=str(TRADE_EXCURSION_REPORT_PATH))
    args = parser.parse_args()

    asyncio.run(_run(days=args.days, output_path=Path(args.output)))


if __name__ == "__main__":
    main()
