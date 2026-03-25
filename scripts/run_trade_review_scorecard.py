"""
Standalone read-only trade review scorecard runner.

Usage:
    venv/bin/python scripts/run_trade_review_scorecard.py --days 14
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

from db.connection import db  # noqa: E402
from services.trade_feedback.review_service import TradeReviewService  # noqa: E402


async def run(days: int, *, as_json: bool) -> None:
    await db.init()
    try:
        service = TradeReviewService()
        scorecard = await service.export_scorecard(days=days)
        if as_json:
            print(json.dumps(scorecard, default=str, indent=2))
        else:
            print(await service.build_report(days=days))
    finally:
        await db.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run labeled trade review scorecard")
    parser.add_argument("--days", type=int, default=14, help="Lookback window in days")
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON output")
    args = parser.parse_args()
    asyncio.run(run(days=args.days, as_json=args.json))


if __name__ == "__main__":
    main()
