"""
export_to_review_agent.py

Exports today's closed trades, near-miss rejections, and outcome metrics
from Trading-bot-2026 into the three JSON files expected by review_agent:
  trades.json, rejects.json, outcomes_input.json

outcomes_input.json covers both trades and rejects, keyed by ticker|timestamp.
Each entry contains actual prices (not returns):
  price_15m, price_1h, price_eod, future_prices
  + entry_price and direction for reject entries.

Run after market close (~4:15 PM ET):
    python scripts/export_to_review_agent.py
    python scripts/export_to_review_agent.py --date 2026-04-18
    python scripts/export_to_review_agent.py --output-dir /path/to/review_agent/data

Cron example (4:20 PM ET, Mon-Fri):
    20 16 * * 1-5 cd /path/to/Trading-bot-2026 && venv/bin/python3 scripts/export_to_review_agent.py >> logs/review_agent_export.log 2>&1
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import logging
import os
import sys
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import asyncpg

from config.settings import settings

logger = logging.getLogger(__name__)

_NEAR_MISS_CSV = ROOT / "logs" / "near_miss_rejections.csv"

_DEFAULT_OUTPUT = Path(
    os.getenv(
        "DATA_PATH",
        ROOT.parent / "review_agent--2026" / "review_agent--2026" / "data",
    )
)

# Fields from near_miss CSV that carry gate measurement context (not trade identity fields)
_REJECT_GATE_FIELDS = frozenset(
    {
        "rv_actual",
        "rv_threshold",
        "rv_gap",
        "intraday_chg_actual",
        "intraday_chg_threshold",
        "intraday_gap",
        "break_distance_actual",
        "break_distance_threshold",
        "break_gap",
        "near_miss_score",
        "fwd_5m_return",
        "fwd_15m_return",
        "fwd_30m_return",
        "flow_primary_detected",
        "flow_primary_direction",
        "flow_primary_confidence",
        "flow_primary_reason_code",
        "flow_freshness_qualifies",
        "flow_freshness_strong_premium",
        "flow_freshness_confidence",
        "flow_freshness_confidence_threshold",
        "intraday_confirmation_ok",
        "recovery_regime_active",
        "avg_dollar_volume_20",
        "liquid_adv_threshold",
        "liquid_underlying",
    }
)


# ── gate config snapshot ──────────────────────────────────────────────────────

_CHANGELOG_FILE = ROOT / "config" / "config_changelog.json"


def _load_active_changelog() -> list[dict]:
    """Return changelog entries with status='active', or empty list if file missing."""
    if not _CHANGELOG_FILE.exists():
        return []
    try:
        data = json.loads(_CHANGELOG_FILE.read_text())
        return [c for c in data.get("changes", []) if c.get("status") == "active"]
    except Exception as exc:
        logger.warning("Could not read config_changelog.json: %s", exc)
        return []


def export_gate_config(output_dir: Path) -> None:
    """Write gates_config.json — a read-only snapshot of current gate thresholds + active changelog."""
    try:
        from datetime import UTC

        from engines.options.models import INDEX_ETF_TICKERS, MEGA_CAP_TICKERS, FilterThresholds
    except ImportError as exc:
        logger.warning("Could not import gate internals for config snapshot: %s", exc)
        return

    try:
        active_changes = _load_active_changelog()
        snapshot = {
            "snapshot_time_utc": datetime.now(UTC).isoformat(),
            "active_changes": active_changes,
            "freshness_gate": settings.freshness_gate.model_dump(),
            "signals": settings.signals.model_dump(),
            "risk": settings.risk.model_dump(),
            "option_ev": settings.option_ev.model_dump(),
            "reversal": settings.reversal.model_dump(),
            "regime": settings.regime.model_dump(),
            "macro_momentum": settings.macro_momentum.model_dump(),
            "uw": settings.uw.model_dump(),
            "filter_thresholds_defaults": FilterThresholds().__dict__,
            "index_etf_tickers": sorted(INDEX_ETF_TICKERS),
            "mega_cap_tickers": sorted(MEGA_CAP_TICKERS),
            "trade_mode": settings.trade_mode,
            # Human-readable gate reference so review_agent can map reject_reason → parameters
            "gate_reference": {
                "late_after_breakout": {
                    "purpose": "Reject CALL setups where price has not closed at/above 20-day high within N recent bars",
                    "tunable_params": [
                        "max_bars_stock",
                        "max_bars_index_etf",
                        "live_break_threshold_pct",
                        "intraday_threshold_pct",
                    ],
                    "live_break_formula": "(max(snap_last, closes[-1]) - prior_high20) / prior_high20",
                    "intraday_formula": "(snap_last / closes[-1]) - 1.0",
                    "gate_fires_when": "no completed daily close >= prior_high20 in last max_bars bars",
                },
                "late_after_breakdown": {
                    "purpose": "Reject PUT setups where price has not closed at/below 20-day low within N recent bars",
                    "tunable_params": [
                        "max_bars_stock",
                        "max_bars_index_etf",
                        "live_break_threshold_pct",
                        "intraday_threshold_pct",
                    ],
                    "live_break_formula": "(prior_low20 - min(snap_last, closes[-1])) / prior_low20",
                    "gate_fires_when": "no completed daily close <= prior_low20 in last max_bars bars",
                },
                "first_bar_breakdown_lacks_confirmation": {
                    "purpose": "Reject PUT setups on first-bar breakdowns that lack volume or follow-through evidence",
                    "tunable_params": [
                        "first_bar_exception_break_distance_min",
                        "first_bar_put_relative_volume_ratio_min",
                        "first_bar_put_intraday_follow_through_min",
                        "first_bar_put_strong_break_distance_min",
                    ],
                    "confirmation_logic": (
                        "confirmed = has_min_break AND ("
                        "(has_rel_vol AND has_intraday_follow_through) OR "
                        "(has_strong_break AND (has_rel_vol OR has_intraday_follow_through)))"
                    ),
                    "note": "rv_actual in CSV is time-of-day adjusted: intraday_volume / (avg_daily_vol_20 * curve_fraction)",
                },
                "low_relative_volume_for_time_of_day": {
                    "purpose": "Reject when first-bar breakdown has min break but both RV and intraday fail (sub-case of first_bar_breakdown)",
                    "tunable_params": [
                        "first_bar_put_relative_volume_ratio_min",
                        "first_bar_put_intraday_follow_through_min",
                    ],
                },
                "ml_confidence": {
                    "purpose": "Reject when ML model confidence is below threshold",
                    "tunable_params": ["ml_confidence_threshold"],
                    "config_section": "signals",
                },
                "confirming_indicators": {
                    "purpose": "Require minimum number of corroborating indicators",
                    "tunable_params": ["min_confirming_indicators"],
                    "config_section": "signals",
                },
                "portfolio_risk": {
                    "purpose": "Sector concentration, correlation, beta, and Greeks limits",
                    "tunable_params": ["max_per_sector", "portfolio_beta_cap"],
                    "config_section": "risk",
                },
                "drawdown": {
                    "purpose": "Reduce or block new entries based on daily/cumulative drawdown ladder",
                    "config_section": "sizing.drawdown_ladder",
                },
                "ev_proxy": {
                    "purpose": "Reject contracts with insufficient expected value vs premium paid",
                    "tunable_params": ["min_ev_proxy_dollars", "min_ev_proxy_premium_ratio"],
                    "config_section": "option_ev",
                },
            },
        }
        (output_dir / "gates_config.json").write_text(json.dumps(snapshot, indent=2, default=str))
        logger.info("Wrote gates_config.json → %s", output_dir)
    except Exception as exc:
        logger.warning("Gate config export failed (non-fatal): %s", exc)


# ── helpers ───────────────────────────────────────────────────────────────────


def _enrich_reject(r: dict) -> dict:
    """Promote gate measurement fields to top-level and drop internal _ keys."""
    out = {k: v for k, v in r.items() if not k.startswith("_")}
    # Pull gate measurement fields out of features into a dedicated gate_measurements dict
    # so review_agent can compare actual vs threshold without digging through features
    gate_measurements: dict[str, Any] = {}
    features = out.get("features", {})
    for field in _REJECT_GATE_FIELDS:
        if field in features:
            try:
                gate_measurements[field] = float(features[field])
            except (TypeError, ValueError):
                gate_measurements[field] = features[field]
    if gate_measurements:
        out["gate_measurements"] = gate_measurements
    return out


def _to_utc(ts: datetime) -> datetime:
    if ts.tzinfo is None:
        return ts.replace(tzinfo=UTC)
    return ts.astimezone(UTC)


def _bars_index(rows) -> dict[str, list]:
    idx: dict[str, list] = defaultdict(list)
    for r in rows:
        idx[r["ticker"]].append(r)
    return idx


# ── trades ───────────────────────────────────────────────────────────────────


async def _fetch_trades(conn: asyncpg.Connection, trade_date: date) -> list[dict]:
    rows = await conn.fetch(
        """
        SELECT
            i.ticker,
            t.entry_time                        AS timestamp,
            t.direction,
            t.entry_price::float                AS entry_price,
            t.exit_price::float                 AS exit_price,
            t.actual_pnl::float                 AS pnl,
            t.option_type,
            t.strike::float                     AS strike,
            t.expiry,
            t.dte_at_entry,
            t.regime,
            t.ml_confidence::float              AS ml_confidence,
            t.ensemble_score::float             AS ensemble_score,
            t.vix_at_entry::float               AS vix_at_entry,
            t.iv_rank_at_entry::float           AS iv_rank_at_entry,
            t.signal_source,
            t.contracts,
            t.planned_risk::float               AS planned_risk,
            t.stop_type_hit,
            t.is_reversal_trade
        FROM trades t
        JOIN instruments i USING (instrument_id)
        WHERE t.entry_time AT TIME ZONE 'America/New_York' >= $1::date
          AND t.entry_time AT TIME ZONE 'America/New_York' <  $1::date + INTERVAL '1 day'
          AND t.status = 'closed'
          AND t.exit_price IS NOT NULL
          AND t.actual_pnl IS NOT NULL
        ORDER BY t.entry_time
        """,
        trade_date,
    )

    trades = []
    for r in rows:
        features: dict[str, Any] = {}
        for key in (
            "option_type",
            "dte_at_entry",
            "regime",
            "ml_confidence",
            "ensemble_score",
            "vix_at_entry",
            "iv_rank_at_entry",
            "signal_source",
            "contracts",
            "planned_risk",
            "stop_type_hit",
            "is_reversal_trade",
        ):
            val = r[key]
            if val is not None:
                features[key] = val
        for key in ("strike", "expiry"):
            val = r[key]
            if val is not None:
                features[key] = val.isoformat() if hasattr(val, "isoformat") else val

        trades.append(
            {
                "ticker": r["ticker"],
                "timestamp": r["timestamp"].isoformat(),
                "direction": r["direction"],
                "entry_price": r["entry_price"],
                "exit_price": r["exit_price"],
                "pnl": r["pnl"] or 0.0,
                "features": features,
            }
        )
    return trades


# ── rejects ──────────────────────────────────────────────────────────────────

_REJECT_SKIP_KEYS = frozenset({"timestamp", "symbol", "reject_reason", "reject_stage"})

# Map near_miss CSV 'side' values to long/short direction
_SIDE_TO_DIRECTION = {"CALL": "long", "PUT": "short", "LONG": "long", "SHORT": "short"}


def _load_rejects(csv_path: Path, trade_date: date) -> list[dict]:
    if not csv_path.exists():
        logger.warning("near_miss_rejections.csv not found at %s", csv_path)
        return []

    rejects = []
    with csv_path.open(newline="") as f:
        for row in csv.DictReader(f):
            try:
                ts = datetime.fromisoformat(row["timestamp"])
            except (ValueError, KeyError):
                continue
            if ts.date() != trade_date:
                continue

            reason = row.get("reject_reason") or row.get("reject_stage") or "unknown"
            features = {
                k: v
                for k, v in row.items()
                if k not in _REJECT_SKIP_KEYS and v not in ("", "None", None)
            }
            rejects.append(
                {
                    "ticker": row["symbol"],
                    "timestamp": row["timestamp"],
                    "reject_reason": reason,
                    # carry these through so _build_outcomes can use them
                    "_side": row.get("side", ""),
                    "_spot_price": row.get("spot_price_actual", ""),
                    "features": features,
                }
            )
    return rejects


# ── outcomes ─────────────────────────────────────────────────────────────────


async def _fetch_outcomes(
    conn: asyncpg.Connection,
    trades: list[dict],
    rejects: list[dict],
    trade_date: date,
) -> list[dict]:
    """
    Build outcomes_input.json covering both trades and rejects.

    Each record contains actual prices (not returns):
      price_15m     — close of bar nearest entry + 15m
      price_1h      — close of bar nearest entry + 1h
      price_eod     — close of last bar of the session
      future_prices — list of all 5m bar closes from entry to EOD

    Reject records additionally carry entry_price and direction so the
    review_agent pipeline can compute forward returns hypothetically.
    """
    all_tickers = list({t["ticker"] for t in trades} | {r["ticker"] for r in rejects})
    if not all_tickers:
        return []

    # Fetch 5m bars for all tickers on this date
    bars_5m_rows = await conn.fetch(
        """
        SELECT i.ticker, b.bar_time, b.close::float AS close
        FROM bars b
        JOIN instruments i USING (instrument_id)
        WHERE i.ticker = ANY($1)
          AND b.timeframe = '5m'
          AND b.bar_time AT TIME ZONE 'America/New_York' >= $2::date
          AND b.bar_time AT TIME ZONE 'America/New_York' <  $2::date + INTERVAL '1 day'
        ORDER BY b.bar_time
        """,
        all_tickers,
        trade_date,
    )

    # Fetch 1h bars for price_1h
    bars_1h_rows = await conn.fetch(
        """
        SELECT i.ticker, b.bar_time, b.close::float AS close
        FROM bars b
        JOIN instruments i USING (instrument_id)
        WHERE i.ticker = ANY($1)
          AND b.timeframe = '1h'
          AND b.bar_time AT TIME ZONE 'America/New_York' >= $2::date
          AND b.bar_time AT TIME ZONE 'America/New_York' <  $2::date + INTERVAL '1 day'
        ORDER BY b.bar_time
        """,
        all_tickers,
        trade_date,
    )

    five_min = _bars_index(bars_5m_rows)
    one_hour = _bars_index(bars_1h_rows)

    def _prices_for(ticker: str, entry_ts: datetime) -> dict | None:
        fwd_5m = [b for b in five_min.get(ticker, []) if b["bar_time"] >= entry_ts]
        if not fwd_5m:
            return None

        # price_15m: bar closest to entry + 15m
        t15 = entry_ts + timedelta(minutes=15)
        bar_15m = next((b for b in fwd_5m if b["bar_time"] >= t15), fwd_5m[-1])

        # price_1h: first 1h bar at or after entry + 1h
        t1h = entry_ts + timedelta(hours=1)
        fwd_1h = [b for b in one_hour.get(ticker, []) if b["bar_time"] >= t1h]
        price_1h = float(fwd_1h[0]["close"]) if fwd_1h else float(fwd_5m[-1]["close"])

        # price_eod: last 1h bar (or last 5m bar) of the session
        if one_hour.get(ticker):
            price_eod = float(one_hour[ticker][-1]["close"])
        else:
            price_eod = float(fwd_5m[-1]["close"])

        return {
            "price_15m": float(bar_15m["close"]),
            "price_1h": price_1h,
            "price_eod": price_eod,
            "future_prices": [float(b["close"]) for b in fwd_5m],
        }

    outcomes = []

    # Trade outcomes
    for trade in trades:
        entry_ts = _to_utc(datetime.fromisoformat(trade["timestamp"]))
        prices = _prices_for(trade["ticker"], entry_ts)
        if not prices:
            logger.debug("No bars for trade %s @ %s", trade["ticker"], trade["timestamp"])
            continue
        outcomes.append(
            {
                "ticker": trade["ticker"],
                "timestamp": trade["timestamp"],
                **prices,
            }
        )

    # Reject outcomes — also need entry_price + direction for the pipeline
    for reject in rejects:
        try:
            entry_ts = _to_utc(datetime.fromisoformat(reject["timestamp"]))
        except ValueError:
            continue

        spot_raw = reject.get("_spot_price", "")
        try:
            entry_price = float(spot_raw)
        except (TypeError, ValueError):
            logger.debug("No spot price for reject %s @ %s", reject["ticker"], reject["timestamp"])
            continue

        direction = _SIDE_TO_DIRECTION.get(reject.get("_side", "").upper(), "long")
        prices = _prices_for(reject["ticker"], entry_ts)
        if not prices:
            logger.debug("No bars for reject %s @ %s", reject["ticker"], reject["timestamp"])
            continue

        outcomes.append(
            {
                "ticker": reject["ticker"],
                "timestamp": reject["timestamp"],
                "entry_price": entry_price,
                "direction": direction,
                **prices,
            }
        )

    return outcomes


# ── main ─────────────────────────────────────────────────────────────────────


async def run(trade_date: date, output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)

    db = settings.database
    conn = await asyncpg.connect(
        host=db.host,
        port=db.port,
        database=db.name,
        user=db.user,
        password=db.password,
    )
    try:
        trades = await _fetch_trades(conn, trade_date)
        rejects = _load_rejects(_NEAR_MISS_CSV, trade_date)
        outcomes = await _fetch_outcomes(conn, trades, rejects, trade_date)
    finally:
        await conn.close()

    # Only keep rejects that have a corresponding outcome entry (pipeline requires it)
    outcome_keys = {f"{o['ticker']}|{o['timestamp']}" for o in outcomes}
    matched_rejects = [
        _enrich_reject(r) for r in rejects if f"{r['ticker']}|{r['timestamp']}" in outcome_keys
    ]

    (output_dir / "trades.json").write_text(json.dumps(trades, indent=2))
    (output_dir / "rejects.json").write_text(json.dumps(matched_rejects, indent=2))
    (output_dir / "outcomes_input.json").write_text(json.dumps(outcomes, indent=2))
    export_gate_config(output_dir)

    logger.info(
        "Wrote %d trades, %d/%d rejects (with outcomes), %d outcomes → %s",
        len(trades),
        len(matched_rejects),
        len(rejects),
        len(outcomes),
        output_dir,
    )


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )
    parser = argparse.ArgumentParser(description="Export daily data to review_agent format")
    parser.add_argument(
        "--date",
        default=date.today().isoformat(),
        help="Trade date YYYY-MM-DD (default: today)",
    )
    parser.add_argument(
        "--output-dir",
        default=str(_DEFAULT_OUTPUT),
        help="Directory to write trades.json / rejects.json / outcomes_input.json",
    )
    args = parser.parse_args()
    asyncio.run(run(date.fromisoformat(args.date), Path(args.output_dir)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
