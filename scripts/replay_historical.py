"""
replay_historical.py

Replays all historical trading days through review_agent end-to-end:

  1. Discovers all dates with closed trades in the DB
  2. For each date:
       a. Backfills 5m and 1h intraday bars from yfinance (for traded tickers)
       b. Exports trades.json / rejects.json / outcomes_input.json
       c. Runs review_agent to produce a date-stamped report

Output layout:
  review_agent--2026/
    data/
      2026-04-05/trades.json
      2026-04-05/rejects.json
      2026-04-05/outcomes_input.json
      ...
    reports/
      2026-04-05/daily_strategy_report.md
      ...

Usage:
    # Replay all available dates
    venv/bin/python3 scripts/replay_historical.py

    # Replay a specific date only
    venv/bin/python3 scripts/replay_historical.py --date 2026-04-10

    # Force re-run even if report already exists
    venv/bin/python3 scripts/replay_historical.py --force

Requirements:
    - yfinance installed in the Trading-bot-2026 venv
    - PostgreSQL running with trading_bot database accessible
    - review_agent venv at review_agent--2026/.venv with API_KEY set
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import math
import os
import subprocess
import sys
from datetime import UTC, date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import asyncpg

from config.settings import settings

logger = logging.getLogger(__name__)

# ── paths ─────────────────────────────────────────────────────────────────────

_REVIEW_AGENT_ROOT = ROOT.parent / "review_agent--2026" / "review_agent--2026"
_REVIEW_AGENT_PYTHON = _REVIEW_AGENT_ROOT / ".venv" / "bin" / "python3"
_NEAR_MISS_CSV = ROOT / "logs" / "near_miss_rejections.csv"


# ── step 1: discover trading dates ────────────────────────────────────────────


async def fetch_trading_dates(conn: asyncpg.Connection) -> list[date]:
    rows = await conn.fetch(
        """
        SELECT DISTINCT (entry_time AT TIME ZONE 'America/New_York')::date AS day
        FROM trades
        WHERE status = 'closed'
          AND exit_price IS NOT NULL
          AND actual_pnl IS NOT NULL
        ORDER BY day
        """
    )
    return [r["day"] for r in rows]


async def fetch_tickers_for_date(conn: asyncpg.Connection, trade_date: date) -> list[str]:
    rows = await conn.fetch(
        """
        SELECT DISTINCT i.ticker
        FROM trades t
        JOIN instruments i USING (instrument_id)
        WHERE (t.entry_time AT TIME ZONE 'America/New_York')::date = $1
          AND t.status = 'closed'
          AND t.exit_price IS NOT NULL
        ORDER BY i.ticker
        """,
        trade_date,
    )
    return [r["ticker"] for r in rows]


# ── step 2: ensure monthly bar partition exists ────────────────────────────────


async def ensure_bar_partition(conn: asyncpg.Connection, trade_date: date) -> None:
    """Create the monthly bars partition for trade_date if it doesn't exist."""
    first = trade_date.replace(day=1)
    # next month
    if first.month == 12:
        next_first = first.replace(year=first.year + 1, month=1)
    else:
        next_first = first.replace(month=first.month + 1)

    partition_name = f"bars_{first.strftime('%Y_%m')}"
    exists = await conn.fetchval("SELECT 1 FROM pg_class WHERE relname = $1", partition_name)
    if not exists:
        await conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {partition_name}
            PARTITION OF bars
            FOR VALUES FROM ('{first}') TO ('{next_first}')
            """
        )
        logger.info("Created partition %s", partition_name)


# ── step 3: backfill intraday bars from yfinance ──────────────────────────────

_YFINANCE_OVERRIDES = {"BRK.B": "BRK-B", "VIX": "^VIX"}


async def backfill_bars(
    conn: asyncpg.Connection,
    tickers: list[str],
    trade_date: date,
) -> None:
    """
    Fetch 5m and 1h bars from yfinance for given tickers on trade_date.
    yfinance supports up to 60 days of 5m history.
    """
    import yfinance as yf

    # yfinance end is exclusive — request the next day
    yf_start = trade_date.isoformat()
    yf_end = (trade_date + timedelta(days=1)).isoformat()

    # Fetch instrument_id mapping
    rows = await conn.fetch(
        "SELECT instrument_id, ticker FROM instruments WHERE ticker = ANY($1)",
        tickers,
    )
    ticker_map = {r["ticker"]: r["instrument_id"] for r in rows}

    loop = asyncio.get_event_loop()

    for ticker in tickers:
        instrument_id = ticker_map.get(ticker)
        if not instrument_id:
            logger.warning("Ticker %s not in instruments table — skipping", ticker)
            continue

        yf_ticker = _YFINANCE_OVERRIDES.get(ticker.upper(), ticker)

        for timeframe, interval in [("5m", "5m"), ("1h", "1h")]:
            try:
                df = await loop.run_in_executor(
                    None,
                    lambda t=yf_ticker, iv=interval: yf.download(
                        t,
                        start=yf_start,
                        end=yf_end,
                        interval=iv,
                        progress=False,
                        auto_adjust=True,
                    ),
                )
            except Exception as exc:
                logger.error("%s %s download failed: %s", ticker, timeframe, exc)
                continue

            if df is None or df.empty:
                logger.debug("%s %s: no data from yfinance", ticker, timeframe)
                continue

            # flatten MultiIndex columns (yfinance v0.2+)
            if hasattr(df.columns, "levels") and len(df.columns.levels) > 1:
                df.columns = df.columns.get_level_values(0)
            df.columns = [c.lower() for c in df.columns]

            bars = []
            for idx, row_data in df.iterrows():
                try:
                    o = float(row_data["open"])
                    h = float(row_data["high"])
                    lo = float(row_data["low"])
                    c = float(row_data["close"])
                    v = float(row_data.get("volume", 0))
                    if not all(math.isfinite(x) for x in (o, h, lo, c)):
                        continue
                    ts = idx.to_pydatetime()
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=UTC)
                    else:
                        ts = ts.astimezone(UTC)
                    bars.append(
                        (instrument_id, timeframe, ts, o, h, lo, c, int(v), "yfinance", 1.0)
                    )
                except (ValueError, TypeError, AttributeError):
                    continue

            if not bars:
                continue

            await conn.executemany(
                """
                INSERT INTO bars
                    (instrument_id, timeframe, bar_time, open, high, low, close, volume, source, adj_factor)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
                ON CONFLICT (instrument_id, timeframe, bar_time) DO NOTHING
                """,
                bars,
            )
            logger.info("  %s %s: %d bars stored", ticker, timeframe, len(bars))


# ── step 4: export JSON files ─────────────────────────────────────────────────

# Import the export functions directly rather than subprocess, to avoid
# re-initialising the DB connection for every date.
sys.path.insert(0, str(ROOT / "scripts"))
import json

from export_to_review_agent import (
    _enrich_reject,
    _fetch_outcomes,
    _fetch_trades,
    _load_rejects,
    export_gate_config,
)


async def export_date(
    conn: asyncpg.Connection,
    trade_date: date,
    data_dir: Path,
) -> tuple[int, int, int]:
    data_dir.mkdir(parents=True, exist_ok=True)

    trades = await _fetch_trades(conn, trade_date)
    rejects = _load_rejects(_NEAR_MISS_CSV, trade_date)
    outcomes = await _fetch_outcomes(conn, trades, rejects, trade_date)

    outcome_keys = {f"{o['ticker']}|{o['timestamp']}" for o in outcomes}
    matched_rejects = [
        _enrich_reject(r) for r in rejects if f"{r['ticker']}|{r['timestamp']}" in outcome_keys
    ]

    (data_dir / "trades.json").write_text(json.dumps(trades, indent=2))
    (data_dir / "rejects.json").write_text(json.dumps(matched_rejects, indent=2))
    (data_dir / "outcomes_input.json").write_text(json.dumps(outcomes, indent=2))
    export_gate_config(data_dir)

    return len(trades), len(matched_rejects), len(outcomes)


# ── step 5: run review_agent ──────────────────────────────────────────────────


def run_review_agent(trade_date: date, data_dir: Path, report_dir: Path) -> bool:
    if not _REVIEW_AGENT_PYTHON.exists():
        logger.error(
            "review_agent venv not found at %s — run:\n"
            "  cd %s && python -m venv .venv && .venv/bin/pip install -e .",
            _REVIEW_AGENT_PYTHON,
            _REVIEW_AGENT_ROOT,
        )
        return False

    api_key = os.getenv("API_KEY", "")
    if not api_key:
        logger.warning("API_KEY not set — AI reasoning step will be skipped")

    env = {
        **os.environ,
        "DATA_PATH": str(data_dir),
        "REPORT_PATH": str(report_dir),
        "API_KEY": api_key,
        "PYTHONPATH": str(_REVIEW_AGENT_ROOT / "src"),
    }
    report_dir.mkdir(parents=True, exist_ok=True)

    result = subprocess.run(
        [str(_REVIEW_AGENT_PYTHON), "-m", "strategy_lab.jobs"],
        cwd=str(_REVIEW_AGENT_ROOT),
        env=env,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        logger.error("review_agent failed for %s:\n%s", trade_date, result.stderr[-2000:])
        return False

    logger.info("  report → %s/daily_strategy_report.md", report_dir)
    return True


# ── main ──────────────────────────────────────────────────────────────────────


async def replay(target_date: date | None, force: bool) -> None:
    db_cfg = settings.database
    conn = await asyncpg.connect(
        host=db_cfg.host,
        port=db_cfg.port,
        database=db_cfg.name,
        user=db_cfg.user,
        password=db_cfg.password,
    )

    review_data_root = _REVIEW_AGENT_ROOT / "data"
    review_report_root = _REVIEW_AGENT_ROOT / "reports"

    try:
        if target_date:
            trading_dates = [target_date]
        else:
            trading_dates = await fetch_trading_dates(conn)

        logger.info("Replaying %d trading date(s)", len(trading_dates))

        for trade_date in trading_dates:
            report_dir = review_report_root / trade_date.isoformat()
            report_file = report_dir / "daily_strategy_report.md"

            if report_file.exists() and not force:
                logger.info("[%s] already done — skipping (use --force to re-run)", trade_date)
                continue

            logger.info("─── %s ───────────────────────────────────────", trade_date)

            # Ensure partition exists for this month
            await ensure_bar_partition(conn, trade_date)

            # Backfill bars for traded tickers
            tickers = await fetch_tickers_for_date(conn, trade_date)
            logger.info("  tickers: %s", ", ".join(tickers))
            await backfill_bars(conn, tickers, trade_date)

            # Export JSON files to a date-scoped data directory
            data_dir = review_data_root / trade_date.isoformat()
            n_trades, n_rejects, n_outcomes = await export_date(conn, trade_date, data_dir)
            logger.info(
                "  exported %d trades, %d rejects, %d outcomes → %s",
                n_trades,
                n_rejects,
                n_outcomes,
                data_dir,
            )

            # Run review agent
            ok = run_review_agent(trade_date, data_dir, report_dir)
            if not ok:
                logger.warning("  [%s] review_agent step failed — continuing", trade_date)

    finally:
        await conn.close()

    logger.info("Replay complete.")


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )
    parser = argparse.ArgumentParser(
        description="Replay all historical trading days through review_agent"
    )
    parser.add_argument(
        "--date",
        help="Replay a single date only (YYYY-MM-DD). Omit to replay all available dates.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-run even if a report already exists for that date",
    )
    args = parser.parse_args()

    target = date.fromisoformat(args.date) if args.date else None
    asyncio.run(replay(target, args.force))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
