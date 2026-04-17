"""
Daily trade labeling CLI — attaches human review labels to closed paper trades.

Usage:
    # Review today's closed trades (interactive prompt per trade)
    venv/bin/python scripts/label_trades.py

    # Review trades from the last N days
    venv/bin/python scripts/label_trades.py --days 3

    # Show already-labeled trades (report mode, no prompts)
    venv/bin/python scripts/label_trades.py --report

    # Review a specific trade ID
    venv/bin/python scripts/label_trades.py --trade-id 42

Label fields (from paper_trading_learning_loop.md):
    setup_family           — what type of trade
    entry_confirmation     — how strong was confirmation at entry
    direction_alignment    — tape alignment at entry
    thesis_confirmed_3bars — did the idea work within 3 bars?
    execution_quality      — fill quality
    exit_quality           — exit timing quality
    dominant_failure       — primary failure mode (if a loser)
    lesson                 — one free-text sentence
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import nest_asyncio

nest_asyncio.apply()
sys.path.insert(0, str(Path(__file__).parent.parent))

from db.connection import db

# ── allowed values ────────────────────────────────────────────────────────────

SETUP_FAMILIES = [
    "trend_continuation",
    "early_trend",
    "confirmed_breakdown",
    "confirmed_breakout",
    "reversal",
    "event_driven",
    "other",
]

ENTRY_CONFIRMATIONS = ["strong", "medium", "weak"]
DIRECTION_ALIGNMENTS = ["aligned", "mixed", "fighting_tape"]
EXECUTION_QUALITIES = ["clean", "acceptable", "poor"]
EXIT_QUALITIES = [
    "good_cut",
    "premature_cut",
    "late_cut",
    "good_take_profit",
    "unclear",
]
DOMINANT_FAILURES = [
    "thesis_wrong",
    "thesis_early",
    "execution_friction",
    "exit_logic",
    "regime_mismatch",
    "ticker_liquidity",
    "infra_issue",
    "none",
]

# ── helpers ───────────────────────────────────────────────────────────────────


def _pick(prompt: str, choices: list[str]) -> str:
    """Numbered menu pick — returns chosen value."""
    print(f"\n  {prompt}")
    for i, c in enumerate(choices, 1):
        print(f"    {i}) {c}")
    while True:
        raw = input("  Choice: ").strip()
        if raw.isdigit() and 1 <= int(raw) <= len(choices):
            return choices[int(raw) - 1]
        print(f"  Enter a number 1–{len(choices)}")


def _yn(prompt: str) -> bool | None:
    """y/n/s (skip → None)."""
    while True:
        raw = input(f"  {prompt} [y/n/s=skip]: ").strip().lower()
        if raw == "y":
            return True
        if raw == "n":
            return False
        if raw == "s":
            return None
        print("  Enter y, n, or s")


def _fmt_pnl(val: float | None) -> str:
    if val is None:
        return "?"
    sign = "+" if val >= 0 else ""
    return f"{sign}${val:.2f}"


def _fmt_trade(row: dict) -> str:
    ticker = row["ticker"]
    direction = row["direction"]
    otype = f" {row['option_type']}" if row["option_type"] else ""
    strike = f" @{row['strike']}" if row["strike"] else ""
    pnl = _fmt_pnl(row["actual_pnl"])
    status = row["status"]
    entry = row["entry_time"].strftime("%Y-%m-%d %H:%M") if row["entry_time"] else "?"
    regime = row["regime"] or "?"
    reversal = " [REVERSAL]" if row["is_reversal_trade"] else ""
    return (
        f"  Trade #{row['trade_id']} | {ticker}{otype}{strike} | {direction}{reversal}\n"
        f"  Entry: {entry} | Regime: {regime} | P&L: {pnl} | Status: {status}"
    )


# ── DB queries ────────────────────────────────────────────────────────────────


async def _fetch_unlabeled(days: int) -> list[dict]:
    since = datetime.now(UTC) - timedelta(days=days)
    rows = await db.fetch(
        """
        SELECT t.trade_id, i.ticker, t.direction, t.option_type, t.strike,
               t.entry_time, t.exit_time, t.actual_pnl, t.status,
               t.regime, t.is_reversal_trade, t.fingerprint
        FROM trades t
        JOIN instruments i USING (instrument_id)
        WHERE t.status IN ('closed', 'expired', 'stopped')
          AND t.entry_time >= $1
          AND t.trade_id NOT IN (SELECT trade_id FROM trade_review_labels)
        ORDER BY t.entry_time DESC
        """,
        since,
    )
    return [dict(r) for r in rows]


async def _fetch_single(trade_id: int) -> dict | None:
    row = await db.fetch(
        """
        SELECT t.trade_id, i.ticker, t.direction, t.option_type, t.strike,
               t.entry_time, t.exit_time, t.actual_pnl, t.status,
               t.regime, t.is_reversal_trade, t.fingerprint
        FROM trades t
        JOIN instruments i USING (instrument_id)
        WHERE t.trade_id = $1
        """,
        trade_id,
    )
    return dict(row[0]) if row else None


async def _save_label(
    trade_id: int,
    setup_family: str,
    entry_confirmation: str,
    direction_alignment: str,
    thesis_confirmed_3bars: bool | None,
    execution_quality: str,
    exit_quality: str,
    dominant_failure: str | None,
    lesson: str | None,
) -> None:
    await db.execute(
        """
        INSERT INTO trade_review_labels (
            trade_id, setup_family, entry_confirmation, direction_alignment,
            thesis_confirmed_3bars, execution_quality, exit_quality,
            dominant_failure, lesson
        ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)
        ON CONFLICT (trade_id) DO UPDATE SET
            setup_family           = EXCLUDED.setup_family,
            entry_confirmation     = EXCLUDED.entry_confirmation,
            direction_alignment    = EXCLUDED.direction_alignment,
            thesis_confirmed_3bars = EXCLUDED.thesis_confirmed_3bars,
            execution_quality      = EXCLUDED.execution_quality,
            exit_quality           = EXCLUDED.exit_quality,
            dominant_failure       = EXCLUDED.dominant_failure,
            lesson                 = EXCLUDED.lesson,
            reviewed_at            = NOW()
        """,
        trade_id,
        setup_family,
        entry_confirmation,
        direction_alignment,
        thesis_confirmed_3bars,
        execution_quality,
        exit_quality,
        dominant_failure,
        lesson,
    )


# ── report ────────────────────────────────────────────────────────────────────


async def _print_report(days: int) -> None:
    since = datetime.now(UTC) - timedelta(days=days)
    rows = await db.fetch(
        """
        SELECT r.review_id, i.ticker, t.direction, t.actual_pnl,
               t.is_reversal_trade, t.regime,
               r.setup_family, r.entry_confirmation, r.direction_alignment,
               r.thesis_confirmed_3bars, r.execution_quality, r.exit_quality,
               r.dominant_failure, r.lesson, r.reviewed_at
        FROM trade_review_labels r
        JOIN trades t USING (trade_id)
        JOIN instruments i USING (instrument_id)
        WHERE r.reviewed_at >= $1
        ORDER BY r.reviewed_at DESC
        """,
        since,
    )
    if not rows:
        print(f"No labeled trades in the last {days} day(s).")
        return

    print(f"\n{'─'*72}")
    print(f"  Labeled trades — last {days} day(s)  ({len(rows)} total)")
    print(f"{'─'*72}")
    for r in rows:
        pnl = _fmt_pnl(r["actual_pnl"])
        rev = " [R]" if r["is_reversal_trade"] else ""
        confirmed = {True: "YES", False: "NO", None: "?"}.get(r["thesis_confirmed_3bars"], "?")
        print(
            f"\n  {r['ticker']} {r['direction']}{rev} | P&L: {pnl} | Regime: {r['regime'] or '?'}"
        )
        print(
            f"  Family: {r['setup_family']}  |  Confirmation: {r['entry_confirmation']}  |  Tape: {r['direction_alignment']}"
        )
        print(
            f"  Thesis 3-bar: {confirmed}  |  Exec: {r['execution_quality']}  |  Exit: {r['exit_quality']}"
        )
        if r["dominant_failure"] and r["dominant_failure"] != "none":
            print(f"  Failure: {r['dominant_failure']}")
        if r["lesson"]:
            print(f"  Lesson: {r['lesson']}")

    # Summary counts
    print(f"\n{'─'*72}")
    from collections import Counter

    families = Counter(r["setup_family"] for r in rows)
    failures = Counter(
        r["dominant_failure"]
        for r in rows
        if r["dominant_failure"] and r["dominant_failure"] != "none"
    )
    confirmed_count = sum(1 for r in rows if r["thesis_confirmed_3bars"] is True)
    total = len(rows)
    print(f"  Setup families: {dict(families)}")
    print(f"  Thesis confirmed 3-bar: {confirmed_count}/{total}")
    if failures:
        print(f"  Dominant failures: {dict(failures)}")
    print()


# ── interactive label flow ────────────────────────────────────────────────────


def _label_one(trade: dict) -> dict | None:
    """Walk the user through labeling one trade. Returns label dict or None if skipped."""
    print(f"\n{'═'*72}")
    print(_fmt_trade(trade))
    print(f"{'─'*72}")

    skip = input("  [Enter] to label, [s] to skip, [q] to quit: ").strip().lower()
    if skip == "q":
        return None
    if skip == "s":
        return {}  # empty dict = skipped, not quit

    setup_family = _pick("Setup family?", SETUP_FAMILIES)
    entry_confirmation = _pick("Entry confirmation strength?", ENTRY_CONFIRMATIONS)
    direction_alignment = _pick("Direction / tape alignment?", DIRECTION_ALIGNMENTS)
    thesis_confirmed_3bars = _yn("Did thesis confirm within 3 bars?")
    execution_quality = _pick("Execution quality?", EXECUTION_QUALITIES)
    exit_quality = _pick("Exit quality?", EXIT_QUALITIES)

    pnl = trade.get("actual_pnl")
    if pnl is None or pnl < 0:
        dominant_failure = _pick("Dominant failure mode?", DOMINANT_FAILURES)
    else:
        dominant_failure = "none"

    lesson = input("\n  One-line lesson (Enter to skip): ").strip() or None

    return {
        "setup_family": setup_family,
        "entry_confirmation": entry_confirmation,
        "direction_alignment": direction_alignment,
        "thesis_confirmed_3bars": thesis_confirmed_3bars,
        "execution_quality": execution_quality,
        "exit_quality": exit_quality,
        "dominant_failure": dominant_failure,
        "lesson": lesson,
    }


# ── main ──────────────────────────────────────────────────────────────────────


async def run(days: int, report: bool, trade_id: int | None) -> None:
    await db.init()
    try:
        if report:
            await _print_report(days)
            return

        if trade_id is not None:
            trade = await _fetch_single(trade_id)
            if not trade:
                print(f"Trade #{trade_id} not found.")
                return
            trades = [trade]
        else:
            trades = await _fetch_unlabeled(days)

        if not trades:
            print(f"No unlabeled closed trades in the last {days} day(s). All caught up.")
            return

        print(f"\nFound {len(trades)} unlabeled trade(s). Label each one.")
        print("(s = skip trade, q = quit and save progress so far)\n")

        saved = 0
        for trade in trades:
            label = _label_one(trade)
            if label is None:
                print("\nStopped. Progress saved.")
                break
            if not label:
                print("  Skipped.")
                continue
            await _save_label(trade["trade_id"], **label)
            saved += 1
            print(f"  Saved label for trade #{trade['trade_id']}.")

        print(f"\nDone. {saved} trade(s) labeled this session.")
        if saved > 0:
            print("Run with --report to see the summary.")
    finally:
        await db.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Label closed paper trades for strategy review")
    parser.add_argument("--days", type=int, default=1, help="Lookback window in days (default: 1)")
    parser.add_argument(
        "--report", action="store_true", help="Show labeled trade report, no prompts"
    )
    parser.add_argument("--trade-id", type=int, default=None, help="Label a specific trade ID")
    args = parser.parse_args()
    asyncio.run(run(days=args.days, report=args.report, trade_id=args.trade_id))


if __name__ == "__main__":
    main()
