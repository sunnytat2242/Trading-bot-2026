"""Intraday 0DTE session runner — multi-symbol.

Usage:
    python scripts/run_zero_dte_session.py [--symbols SPY,QQQ,TSLA,...] [--max-positions 2] [--dry-run]

Schedule: Run once per trading day, starting at or before 9:30 AM ET.
The script self-manages the full session lifecycle:

  9:30–9:35  Observation window (wait, do nothing)
  9:35–10:00 Entry window: evaluate all symbols, enter best condor(s)
 10:00–15:00 Management: monitor every 5 min, exit each at TP (50%) or SL (2x)
 15:00–15:30 Force-flat: close any remaining positions at market
 15:30+      Session done, script exits

All decisions and outcomes are persisted to zero_dte_* DB tables.
Accumulated data becomes the replay dataset for future backtesting.

Default symbols (liquid intraday options universe):
  SPY, QQQ, IWM, TSLA, NVDA, AAPL
Same-day expiries are broker- and date-dependent, so availability is verified
from the live option chain rather than assumed from a static schedule.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from data.brokers.alpaca import AlpacaBroker
from db.connection import db
from engines.zero_dte.models import ExitAction, ExitDecision, PositionState, RiskSeverity
from engines.zero_dte.timing import zero_dte_timing_engine
from services.zero_dte.live_session import zero_dte_live_session

ET = ZoneInfo("US/Eastern")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("zero_dte_session")

MONITOR_INTERVAL_SECONDS = 300  # 5 minutes

DEFAULT_SYMBOLS = ["SPY", "QQQ", "IWM", "TSLA", "NVDA", "AAPL"]


async def run_session(symbols: list[str], max_positions: int, dry_run: bool) -> None:
    broker = AlpacaBroker()
    open_positions: list[PositionState] = []
    entry_attempted = False

    logger.info(
        "=== 0DTE Session start: symbols=%s max_positions=%d dry_run=%s ===",
        ",".join(symbols),
        max_positions,
        dry_run,
    )

    while True:
        now = datetime.now(UTC)
        now_et = now.astimezone(ET)
        phase = zero_dte_timing_engine.get_phase(now)

        if now_et.hour >= 16:
            logger.info("=== Session ended (after 16:00 ET) ===")
            break

        # ── Entry window ──────────────────────────────────────────────────
        if not entry_attempted and zero_dte_timing_engine.allow_new_entries(phase):
            entry_attempted = True
            slots_available = max_positions - len(open_positions)
            logger.info(
                "[0DTE] Entry window open — evaluating %d symbols, slots=%d",
                len(symbols),
                slots_available,
            )

            candidates = await _evaluate_all_symbols(broker, symbols, now, dry_run)

            # Take up to slots_available positions, ranked by confidence
            for sym, candidate_result in candidates[:slots_available]:
                if dry_run:
                    logger.info(
                        "[0DTE] DRY RUN — would enter %s strategy=%s confidence=%.2f",
                        sym,
                        candidate_result.selection.selected_strategy.value,
                        candidate_result.selection.confidence,
                    )
                else:
                    position = await zero_dte_live_session.run_entry_window(broker, sym, now)
                    if position:
                        open_positions.append(position)
                        logger.info("[0DTE] Entered %s → trade=%s", sym, position.trade_id[:8])

        # ── Monitoring ────────────────────────────────────────────────────
        elif open_positions and not zero_dte_timing_engine.should_force_flat(now):
            still_open = []
            for position in open_positions:
                decision = await zero_dte_live_session.monitor_position(broker, position, now)
                if decision.action == ExitAction.HOLD:
                    still_open.append(position)
                else:
                    if not dry_run:
                        await zero_dte_live_session.close_position(broker, position, decision, now)
                    else:
                        logger.info(
                            "[0DTE] DRY RUN — would exit %s: %s %s",
                            position.symbol,
                            decision.action.value,
                            decision.reason_codes,
                        )
            open_positions = still_open

        # ── Force flat ────────────────────────────────────────────────────
        elif open_positions and zero_dte_timing_engine.should_force_flat(now):
            force_decision = ExitDecision(
                action=ExitAction.FORCE_FLAT,
                reason_codes=["force_flat_time"],
                severity=RiskSeverity.WARNING,
            )
            for position in open_positions:
                if not dry_run:
                    await zero_dte_live_session.close_position(
                        broker, position, force_decision, now
                    )
                else:
                    logger.info("[0DTE] DRY RUN — would force-flat %s", position.symbol)
            open_positions = []

        await asyncio.sleep(MONITOR_INTERVAL_SECONDS)


async def _evaluate_all_symbols(
    broker: AlpacaBroker,
    symbols: list[str],
    now: datetime,
    dry_run: bool,
) -> list[tuple[str, object]]:
    """Evaluate all symbols concurrently. Returns list of (symbol, dry_run_result)
    sorted by confidence, filtered to only those with a valid candidate."""
    from services.zero_dte.candidate_service import zero_dte_candidate_service

    async def eval_one(sym: str):
        try:
            snapshot, bars, chain = await zero_dte_live_session.fetch_market_inputs(
                broker, sym, now
            )
            if len(chain) < 4:
                logger.info("[0DTE] %s: insufficient chain (%d contracts)", sym, len(chain))
                return None
            result = await zero_dte_candidate_service.dry_run(
                snapshot=snapshot,
                bars=bars,
                chain=chain,
                persist_candidate=True,
            )
            logger.info(
                "[0DTE] %s: %s confidence=%.2f",
                sym,
                result.selection.selected_strategy.value,
                result.selection.confidence,
            )
            return (sym, result) if result.candidate is not None else None
        except Exception as exc:
            logger.warning("[0DTE] %s eval failed: %s", sym, exc)
            return None

    results = await asyncio.gather(*[eval_one(sym) for sym in symbols])
    valid = [r for r in results if r is not None]
    # Sort by confidence descending
    valid.sort(key=lambda x: x[1].selection.confidence, reverse=True)
    return valid


async def main() -> None:
    parser = argparse.ArgumentParser(description="Run a live 0DTE session (paper trading).")
    parser.add_argument(
        "--symbols",
        default=",".join(DEFAULT_SYMBOLS),
        help=f"Comma-separated symbols to evaluate (default: {','.join(DEFAULT_SYMBOLS)})",
    )
    parser.add_argument(
        "--max-positions",
        type=int,
        default=2,
        help="Max concurrent 0DTE positions per session (default: 2)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Evaluate signals and persist candidates but do not place orders",
    )
    args = parser.parse_args()

    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]

    await db.init()
    try:
        await run_session(
            symbols=symbols,
            max_positions=args.max_positions,
            dry_run=args.dry_run,
        )
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
