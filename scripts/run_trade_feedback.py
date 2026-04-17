"""
Standalone read-only trade feedback runner.

Usage:
    venv/bin/python scripts/run_trade_feedback.py --days 7
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

import nest_asyncio

nest_asyncio.apply()
sys.path.insert(0, str(Path(__file__).parent.parent))

from db.connection import db
from services.trade_feedback.reports import format_feedback_report
from services.trade_feedback.review_service import TradeReviewService
from services.trade_feedback.service import TradeFeedbackService


async def run(days: int, *, as_json: bool, save_snapshot: bool, review: bool) -> None:
    await db.init()
    try:
        if review:
            report = await TradeReviewService().build_report(days=days)
            print(report)
            return

        service = TradeFeedbackService()
        exported = await service.export(days=days)

        if save_snapshot:
            snapshot_id = await service.save_snapshot(days=days)
            print(f"Saved trade feedback snapshot {snapshot_id}")

        if as_json:
            print(json.dumps(exported, default=str, indent=2))
        else:
            print(format_feedback_report(exported["snapshot"], exported["anomalies"]))
    finally:
        await db.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run read-only trade feedback summary")
    parser.add_argument("--days", type=int, default=7, help="Lookback window in days")
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON output")
    parser.add_argument(
        "--save-snapshot", action="store_true", help="Persist a feedback snapshot row"
    )
    parser.add_argument("--review", action="store_true", help="Show labeled-trade review scorecard")
    args = parser.parse_args()
    asyncio.run(
        run(days=args.days, as_json=args.json, save_snapshot=args.save_snapshot, review=args.review)
    )


if __name__ == "__main__":
    main()
