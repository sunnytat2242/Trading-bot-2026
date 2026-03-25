"""
Persist or update one manual trade review label row.

Usage example:
    venv/bin/python scripts/save_trade_review_label.py \
        --trade-id 27 \
        --setup-family early_trend \
        --entry-confirmation weak \
        --direction-alignment mixed \
        --thesis-confirmed-3bars false \
        --execution-quality clean \
        --exit-quality unclear \
        --dominant-failure thesis_early \
        --lesson "Bearish thesis fired before clearer tape confirmation."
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
from services.trade_feedback.review_persistence import TradeReviewPersistence  # noqa: E402

SETUP_FAMILIES = (
    "trend_continuation",
    "early_trend",
    "confirmed_breakdown",
    "confirmed_breakout",
    "reversal",
    "event_driven",
    "other",
)
ENTRY_CONFIRMATIONS = ("strong", "medium", "weak")
DIRECTION_ALIGNMENTS = ("aligned", "mixed", "fighting_tape")
EXECUTION_QUALITIES = ("clean", "acceptable", "poor")
EXIT_QUALITIES = ("good_cut", "premature_cut", "late_cut", "good_take_profit", "unclear")
DOMINANT_FAILURES = (
    "thesis_wrong",
    "thesis_early",
    "execution_friction",
    "exit_logic",
    "regime_mismatch",
    "ticker_liquidity",
    "infra_issue",
    "none",
)
THESIS_CONFIRM_CHOICES = ("true", "false", "unknown")


def _parse_optional_bool(value: str) -> bool | None:
    normalized = value.strip().lower()
    if normalized == "true":
        return True
    if normalized == "false":
        return False
    return None


async def run(args: argparse.Namespace) -> None:
    await db.init()
    try:
        persistence = TradeReviewPersistence()
        review_id = await persistence.save_label(
            trade_id=args.trade_id,
            reviewer=args.reviewer,
            setup_family=args.setup_family,
            entry_confirmation=args.entry_confirmation,
            direction_alignment=args.direction_alignment,
            thesis_confirmed_3bars=_parse_optional_bool(args.thesis_confirmed_3bars),
            execution_quality=args.execution_quality,
            exit_quality=args.exit_quality,
            dominant_failure=args.dominant_failure,
            lesson=args.lesson,
            metadata=json.loads(args.metadata_json) if args.metadata_json else {},
        )
        print(f"Saved trade review label {review_id} for trade_id={args.trade_id}")
    finally:
        await db.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Save one trade review label row")
    parser.add_argument("--trade-id", type=int, required=True)
    parser.add_argument("--reviewer", default="manual")
    parser.add_argument("--setup-family", required=True, choices=SETUP_FAMILIES)
    parser.add_argument("--entry-confirmation", required=True, choices=ENTRY_CONFIRMATIONS)
    parser.add_argument("--direction-alignment", required=True, choices=DIRECTION_ALIGNMENTS)
    parser.add_argument(
        "--thesis-confirmed-3bars",
        default="unknown",
        choices=THESIS_CONFIRM_CHOICES,
        help="Whether the thesis confirmed within roughly the first 3 bars after entry",
    )
    parser.add_argument("--execution-quality", required=True, choices=EXECUTION_QUALITIES)
    parser.add_argument("--exit-quality", required=True, choices=EXIT_QUALITIES)
    parser.add_argument("--dominant-failure", required=True, choices=DOMINANT_FAILURES)
    parser.add_argument("--lesson")
    parser.add_argument("--metadata-json", help="Optional JSON object with extra review context")
    args = parser.parse_args()
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
