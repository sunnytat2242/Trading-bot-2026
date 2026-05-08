"""Nightly auto-tuner runner for the index_reaction predictor.

Cron entry point. Default schedule: weekdays at 16:30 ET (after market
close). Reads predictor telemetry CSV + closed-trade history from DB,
runs the auto-tuner decision logic, persists overrides, writes audit
row, and sends a Telegram summary.

Usage:
    # Normal nightly run (writes overrides, audit, telegram)
    python scripts/run_nightly_review.py

    # Show what the tuner would do without writing anything
    python scripts/run_nightly_review.py --dry-run

    # Revert all auto-tuner overrides (delete runtime_overrides.json)
    python scripts/run_nightly_review.py --revert

    # Use a custom paper account size for the drawdown halt check
    python scripts/run_nightly_review.py --account-size 100000
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import logging
import sys
from datetime import UTC, date, datetime
from pathlib import Path

# Make sibling imports work when invoked as a script.
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from config.settings import settings
from db.connection import db
from engines.index_reaction.auto_tuner import (
    DailyDirection,
    TradeOutcome,
    TunerDecision,
    TunerSafetyConfig,
    load_telemetry_rows,
    run_tuner,
)

_OVERRIDES_PATH = _PROJECT_ROOT / "config" / "runtime_overrides.json"
_AUDIT_PATH = _PROJECT_ROOT / "logs" / "auto_tuner_audit.csv"
_AUDIT_FIELDS = (
    "ts",
    "halt",
    "reason",
    "n_telemetry",
    "parameter_changes_json",
    "diagnostics_summary",
)


logger = logging.getLogger("auto_tuner")


# -------------------------------------------------------------------------- #
# Data loading
# -------------------------------------------------------------------------- #


async def load_closed_trade_outcomes(*, days: int) -> list[TradeOutcome]:
    """Pull closed index_reaction trades from DB. Each becomes a TradeOutcome
    keyed on the close date."""
    if not db.is_initialized:
        await db.init()
    rows = await db.fetch(
        """
        SELECT closed_at, realized_pnl
        FROM zero_dte_positions
        WHERE closed_at IS NOT NULL
          AND closed_at >= NOW() - ($1::int || ' days')::interval
          AND trade_id LIKE 'index_reaction_%'
        ORDER BY closed_at ASC
        """,
        days,
    )
    out: list[TradeOutcome] = []
    for row in rows:
        closed_at = row["closed_at"]
        pnl = float(row["realized_pnl"] or 0.0)
        out.append(
            TradeOutcome(
                trade_date=closed_at.date()
                if hasattr(closed_at, "date")
                else date.fromisoformat(str(closed_at)[:10]),
                realized_pnl=pnl,
                is_winner=pnl > 0,
            )
        )
    return out


async def load_eod_directions(
    *, days: int, symbols: tuple[str, ...] = ("SPY", "QQQ")
) -> dict[tuple[date, str], DailyDirection]:
    """Per-symbol EOD direction over the last N days from the daily bars
    table. Engines that trade multiple underlyings (default: SPY + QQQ)
    must score each telemetry row against the matching symbol's actual
    move; using a single proxy contaminates accuracy on divergent days."""
    if not db.is_initialized:
        await db.init()
    rows = await db.fetch(
        """
        SELECT i.ticker, bar_time, open, close
        FROM bars b
        JOIN instruments i ON b.instrument_id = i.instrument_id
        WHERE i.ticker = ANY($1::text[])
          AND timeframe = '1d'
          AND bar_time >= NOW() - ($2::int || ' days')::interval
        ORDER BY bar_time ASC
        """,
        list(symbols),
        days,
    )
    out: dict[tuple[date, str], DailyDirection] = {}
    for row in rows:
        o = float(row["open"] or 0.0)
        c = float(row["close"] or 0.0)
        if o <= 0:
            continue
        change = (c - o) / o
        if change > 0.001:
            direction = "bullish"
        elif change < -0.001:
            direction = "bearish"
        else:
            direction = "neutral"
        bt = row["bar_time"]
        d = bt.date() if hasattr(bt, "date") else date.fromisoformat(str(bt)[:10])
        symbol = str(row["ticker"] or "").strip().upper()
        out[(d, symbol)] = DailyDirection(
            trading_day=d,
            symbol=symbol,
            eod_direction=direction,
            eod_change_pct=round(change, 5),
        )
    return out


# -------------------------------------------------------------------------- #
# Persistence + notification
# -------------------------------------------------------------------------- #


def persist_overrides(decision: TunerDecision) -> None:
    """Merge new parameter changes into config/runtime_overrides.json."""
    if not decision.parameter_changes:
        return
    _OVERRIDES_PATH.parent.mkdir(parents=True, exist_ok=True)
    existing: dict = {}
    if _OVERRIDES_PATH.exists():
        try:
            existing = json.loads(_OVERRIDES_PATH.read_text(encoding="utf-8"))
        except Exception:
            existing = {}
    if not isinstance(existing, dict):
        existing = {}
    ir = existing.setdefault("index_reaction", {})
    if not isinstance(ir, dict):
        ir = {}
        existing["index_reaction"] = ir
    ir.update(decision.parameter_changes)
    existing["_last_updated"] = decision.timestamp.isoformat()
    tmp = _OVERRIDES_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(existing, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(_OVERRIDES_PATH)


def append_audit_row(decision: TunerDecision) -> None:
    _AUDIT_PATH.parent.mkdir(parents=True, exist_ok=True)
    write_header = not _AUDIT_PATH.exists() or _AUDIT_PATH.stat().st_size == 0
    summary_keys = ("safety", "n_telemetry", "router")
    diag_summary = {
        k: decision.diagnostics.get(k) for k in summary_keys if k in decision.diagnostics
    }
    row = {
        "ts": decision.timestamp.isoformat(),
        "halt": "true" if decision.halt else "false",
        "reason": decision.reason,
        "n_telemetry": decision.diagnostics.get("n_telemetry", ""),
        "parameter_changes_json": json.dumps(decision.parameter_changes, sort_keys=True),
        "diagnostics_summary": json.dumps(diag_summary, default=str, sort_keys=True),
    }
    with _AUDIT_PATH.open("a", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=_AUDIT_FIELDS)
        if write_header:
            writer.writeheader()
        writer.writerow(row)


async def send_telegram(decision: TunerDecision) -> None:
    """Best-effort Telegram. Failures must not crash the runner."""
    try:
        from monitoring.telegram_alerts import send as _tg
    except Exception:
        return

    if decision.halt:
        msg = (
            f"[auto_tuner] HALT — {decision.reason}\n"
            "No config changes written. Auto-tuner frozen until halt clears."
        )
    elif decision.parameter_changes:
        change_lines = "\n".join(
            f"  • {k}: → {v}" for k, v in sorted(decision.parameter_changes.items())
        )
        msg = (
            f"[auto_tuner] Applied {len(decision.parameter_changes)} change(s):\n"
            f"{change_lines}\n"
            f"Reason: {decision.reason}"
        )
    else:
        msg = (
            f"[auto_tuner] No-op — {decision.reason}\n"
            f"n_telemetry={decision.diagnostics.get('n_telemetry', 0)}"
        )
    try:
        await _tg(msg)
    except Exception as exc:
        logger.warning("Telegram notify failed: %s", exc)


# -------------------------------------------------------------------------- #
# Main entry
# -------------------------------------------------------------------------- #


async def run(*, dry_run: bool, account_size: float) -> int:
    telemetry_path = settings.index_reaction.direction_predictor_telemetry_path
    telemetry = load_telemetry_rows(telemetry_path)
    outcomes = await load_closed_trade_outcomes(days=14)
    eod = await load_eod_directions(days=45)

    current_config = {
        "direction_predictor_router_min_confidence": float(
            settings.index_reaction.direction_predictor_router_min_confidence
        ),
    }

    decision = run_tuner(
        telemetry=telemetry,
        eod_direction_by_day_and_symbol=eod,
        outcomes=outcomes,
        current_config=current_config,
        paper_account_size=account_size,
        safety=TunerSafetyConfig(),
        now=datetime.now(UTC),
    )

    print(f"[auto_tuner] decision: halt={decision.halt} reason={decision.reason}")
    print(f"[auto_tuner] changes: {decision.parameter_changes}")
    print(f"[auto_tuner] n_telemetry={decision.diagnostics.get('n_telemetry', 0)}")

    if dry_run:
        print("[auto_tuner] dry-run: no writes")
        return 0

    if not decision.halt:
        persist_overrides(decision)
    append_audit_row(decision)
    await send_telegram(decision)
    return 0


def revert() -> int:
    if _OVERRIDES_PATH.exists():
        _OVERRIDES_PATH.unlink()
        print(f"[auto_tuner] Reverted: deleted {_OVERRIDES_PATH}")
    else:
        print(f"[auto_tuner] No overrides to revert ({_OVERRIDES_PATH} does not exist)")
    return 0


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dry-run", action="store_true", help="Show decision, write nothing")
    p.add_argument(
        "--revert",
        action="store_true",
        help="Delete config/runtime_overrides.json (revert all auto-tuner changes)",
    )
    p.add_argument(
        "--account-size",
        type=float,
        default=100_000.0,
        help="Paper account size for drawdown halt check (default 100000)",
    )
    return p.parse_args()


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    args = parse_args()
    if args.revert:
        return revert()
    return asyncio.run(run(dry_run=args.dry_run, account_size=args.account_size))


if __name__ == "__main__":
    sys.exit(main())
