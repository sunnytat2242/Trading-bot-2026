"""
export_to_review_agent.py

Exports today's trades, open-position snapshots, near-miss rejections, and outcome metrics
from Trading-bot-2026 into the JSON files expected by review_agent:
  trades.json, open_positions.json, rejects.json, outcomes_input.json, gates_config.json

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
    """Write gates_config.json with current thresholds, spread controls, and active changelog."""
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
            "trade_expression": settings.trade_expression.model_dump(),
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
                "trade_expression": {
                    "purpose": (
                        "Control option structure selection and credit spread quality, "
                        "entry, and exit behavior"
                    ),
                    "tunable_params": [
                        "allow_credit_spreads",
                        "prefer_debit_spreads_in_chop",
                        "credit_spread_width",
                        "credit_spread_min_credit_pct_of_width",
                        "credit_spread_max_short_delta_abs",
                        "credit_spread_min_breakeven_buffer_pct",
                        "credit_spread_max_stock_intraday_move_pct",
                        "credit_spread_profit_pct",
                        "credit_spread_adverse_cost_multiple",
                        "credit_spread_loss_pct",
                        "credit_spread_short_strike_breach_buffer_pct",
                    ],
                    "config_section": "trade_expression",
                    "note": (
                        "Review-agent recommendations should reference exact field names from "
                        "the exported trade_expression section when proposing spread controls."
                    ),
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


def _coerce_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return dict(parsed) if isinstance(parsed, dict) else {}
    return {}


def _normalize_option_side(value: Any) -> str | None:
    text = str(value or "").strip().lower()
    if text in {"call", "c"}:
        return "C"
    if text in {"put", "p"}:
        return "P"
    return None


def _identity_key(
    *,
    asset_class: str,
    ticker: str,
    expiry: Any,
    strike: Any,
    option_side: str | None,
) -> tuple:
    normalized_expiry = expiry.isoformat() if hasattr(expiry, "isoformat") else expiry
    normalized_strike = None if strike in {None, ""} else round(float(strike), 3)
    return (
        asset_class,
        ticker,
        normalized_expiry,
        normalized_strike,
        option_side,
    )


async def _load_trade_structure_context_map(
    conn: asyncpg.Connection,
    trade_ids: list[int],
) -> dict[int, dict[str, Any]]:
    normalized_ids = [int(trade_id) for trade_id in trade_ids if int(trade_id) > 0]
    if not normalized_ids:
        return {}

    try:
        structure_rows = await conn.fetch(
            """
            SELECT
                ts.trade_id,
                ts.family,
                ts.template_id,
                ts.execution_mode,
                ts.execution_ready,
                ts.live_behavior,
                ts.expression_type,
                ts.reason_codes,
                ts.metadata
            FROM trade_structures ts
            WHERE ts.trade_id = ANY($1::int[])
            """,
            normalized_ids,
        )
    except Exception as exc:
        logger.warning("Skipping trade structure export (table unavailable): %s", exc)
        return {}

    try:
        leg_rows = await conn.fetch(
            """
            SELECT
                ts.trade_id,
                tsl.leg_id,
                tsl.action,
                tsl.right,
                tsl.quantity_ratio,
                tsl.role,
                tsl.target_delta,
                tsl.target_width,
                tsl.metadata
            FROM trade_structures ts
            JOIN trade_structure_legs tsl ON tsl.structure_id = ts.structure_id
            WHERE ts.trade_id = ANY($1::int[])
            ORDER BY ts.trade_id, tsl.structure_leg_id
            """,
            normalized_ids,
        )
    except Exception as exc:
        logger.warning("Skipping trade structure legs export (table unavailable): %s", exc)
        leg_rows = []

    context_map: dict[int, dict[str, Any]] = {}
    for row in structure_rows:
        trade_id = int(row["trade_id"])
        context_map[trade_id] = {
            "family": row["family"],
            "template_id": row["template_id"],
            "execution_mode": row["execution_mode"],
            "execution_ready": bool(row["execution_ready"]),
            "live_behavior": row["live_behavior"],
            "expression_type": row["expression_type"],
            "reason_codes": list(row["reason_codes"] or []),
            "metadata": _coerce_dict(row["metadata"]),
            "legs": [],
        }

    for row in leg_rows:
        trade_id = int(row["trade_id"])
        bucket = context_map.setdefault(
            trade_id,
            {
                "family": None,
                "template_id": None,
                "execution_mode": None,
                "execution_ready": False,
                "live_behavior": None,
                "expression_type": None,
                "reason_codes": [],
                "metadata": {},
                "legs": [],
            },
        )
        bucket["legs"].append(
            {
                "leg_id": row["leg_id"],
                "action": row["action"],
                "right": row["right"],
                "quantity_ratio": int(row["quantity_ratio"] or 1),
                "role": row["role"],
                "target_delta": (
                    float(row["target_delta"]) if row["target_delta"] is not None else None
                ),
                "target_width": (
                    float(row["target_width"]) if row["target_width"] is not None else None
                ),
                "metadata": _coerce_dict(row["metadata"]),
            }
        )

    return context_map


async def _load_trade_leg_summary_map(
    conn: asyncpg.Connection,
    trade_ids: list[int],
) -> dict[int, dict[str, list[dict[str, Any]]]]:
    normalized_ids = [int(trade_id) for trade_id in trade_ids if int(trade_id) > 0]
    if not normalized_ids:
        return {}

    try:
        rows = await conn.fetch(
            """
            SELECT
                trade_id,
                leg_type,
                fill_time,
                fill_price::float AS fill_price,
                contracts,
                order_type
            FROM trade_legs
            WHERE trade_id = ANY($1::int[])
            ORDER BY trade_id, fill_time, leg_id
            """,
            normalized_ids,
        )
    except Exception as exc:
        logger.warning("Skipping trade legs export (table unavailable): %s", exc)
        return {}

    summary_map: dict[int, dict[str, list[dict[str, Any]]]] = {}
    for row in rows:
        trade_id = int(row["trade_id"])
        bucket = summary_map.setdefault(trade_id, {"entry_legs": [], "exit_legs": []})
        payload = {
            "leg_type": row["leg_type"],
            "fill_time": row["fill_time"].isoformat() if row["fill_time"] else None,
            "fill_price": row["fill_price"],
            "contracts": int(row["contracts"] or 0),
            "order_type": row["order_type"],
        }
        leg_type = str(row["leg_type"] or "")
        if leg_type in {"entry_1", "pyramid_2", "pyramid_3"}:
            bucket["entry_legs"].append(payload)
        else:
            bucket["exit_legs"].append(payload)

    return summary_map


# ── trades ───────────────────────────────────────────────────────────────────


async def _fetch_trades(conn: asyncpg.Connection, trade_date: date) -> list[dict]:
    rows = await conn.fetch(
        """
        SELECT
            t.trade_id,
            i.ticker,
            t.entry_time                        AS timestamp,
            t.exit_time,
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
            t.is_reversal_trade,
            t.status,
            t.option_contract,
            t.blocked_reason,
            t.fingerprint
        FROM trades t
        JOIN instruments i USING (instrument_id)
        WHERE t.exit_time AT TIME ZONE 'America/New_York' >= $1::date
          AND t.exit_time AT TIME ZONE 'America/New_York' <  $1::date + INTERVAL '1 day'
          AND t.status = 'closed'
        ORDER BY t.exit_time
        """,
        trade_date,
    )

    trade_ids = [int(r["trade_id"]) for r in rows]
    structure_map = await _load_trade_structure_context_map(conn, trade_ids)
    leg_map = await _load_trade_leg_summary_map(conn, trade_ids)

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
            "status",
            "option_contract",
            "blocked_reason",
        ):
            val = r[key]
            if val is not None:
                features[key] = val
        for key in ("strike", "expiry"):
            val = r[key]
            if val is not None:
                features[key] = val.isoformat() if hasattr(val, "isoformat") else val

        fingerprint = _coerce_dict(r["fingerprint"])
        if fingerprint:
            features["fingerprint"] = fingerprint

        structure_context = structure_map.get(int(r["trade_id"]))
        if structure_context:
            features["structure"] = structure_context

        leg_summary = leg_map.get(int(r["trade_id"]))
        if leg_summary:
            features["fills"] = leg_summary

        trades.append(
            {
                "trade_id": int(r["trade_id"]),
                "ticker": r["ticker"],
                "timestamp": r["timestamp"].isoformat(),
                "direction": r["direction"],
                "entry_price": r["entry_price"],
                "exit_price": r["exit_price"],
                "exit_time": r["exit_time"].isoformat() if r["exit_time"] else None,
                "status": r["status"],
                "pnl": r["pnl"],
                "features": features,
            }
        )
    return trades


async def _fetch_open_positions_snapshot(
    conn: asyncpg.Connection,
    trade_date: date,
) -> dict[str, Any]:
    db_open_rows = await conn.fetch(
        """
        SELECT
            t.trade_id,
            i.ticker,
            t.direction,
            t.option_type,
            t.option_contract,
            t.strike,
            t.expiry,
            t.contracts,
            t.entry_price::float AS entry_price,
            t.entry_time,
            t.status,
            t.fingerprint
        FROM trades t
        JOIN instruments i ON t.instrument_id = i.instrument_id
        WHERE t.status = 'open'
        ORDER BY t.entry_time
        """
    )
    try:
        broker_rows = await conn.fetch(
            """
            WITH latest AS (
                SELECT MAX(captured_at) AS captured_at
                FROM broker_position_snapshots
                WHERE service_name = 'run_paper'
            )
            SELECT
                snapshot_id,
                captured_at,
                service_name,
                broker,
                account_id,
                symbol,
                asset_class,
                underlying,
                option_type,
                expiry,
                strike,
                qty,
                avg_entry_price::float AS avg_entry_price,
                market_value::float AS market_value,
                unrealized_pl::float AS unrealized_pl,
                unrealized_plpc::float AS unrealized_plpc
            FROM broker_position_snapshots
            WHERE service_name = 'run_paper'
              AND captured_at = (SELECT captured_at FROM latest)
              AND qty <> 0
            ORDER BY underlying, expiry NULLS FIRST, strike NULLS FIRST, option_type NULLS FIRST
            """
        )
    except Exception as exc:
        logger.warning("Skipping broker open-position snapshot export: %s", exc)
        broker_rows = []

    structure_map = await _load_trade_structure_context_map(
        conn,
        [int(row["trade_id"]) for row in db_open_rows],
    )

    db_identity_map: dict[tuple, dict[str, Any]] = {}
    db_long_leg_map: dict[tuple, dict[str, Any]] = {}
    db_only_open_trades: list[dict[str, Any]] = []

    for row in db_open_rows:
        option_side = _normalize_option_side(row["option_type"])
        expiry = row["expiry"]
        asset_class = "option" if expiry else "us_equity"
        key = _identity_key(
            asset_class=asset_class,
            ticker=row["ticker"],
            expiry=expiry,
            strike=row["strike"],
            option_side=option_side,
        )
        row_dict = {
            "trade_id": int(row["trade_id"]),
            "ticker": row["ticker"],
            "direction": row["direction"],
            "option_type": row["option_type"],
            "option_contract": row["option_contract"],
            "strike": float(row["strike"]) if row["strike"] is not None else None,
            "expiry": row["expiry"].isoformat() if row["expiry"] else None,
            "contracts": int(row["contracts"] or 0),
            "entry_price": row["entry_price"],
            "entry_time": row["entry_time"].isoformat() if row["entry_time"] else None,
            "status": row["status"],
            "opened_today": row["entry_time"].astimezone(UTC).date() == trade_date,
            "structure": structure_map.get(int(row["trade_id"])),
        }
        db_identity_map[key] = row_dict

        fingerprint = _coerce_dict(row["fingerprint"])
        if fingerprint.get("is_credit_spread"):
            long_strike = fingerprint.get("credit_spread_long_strike")
            right = str(fingerprint.get("credit_spread_right") or "").strip().upper()
            if long_strike not in {None, ""} and right in {"C", "P"} and row["expiry"]:
                long_key = _identity_key(
                    asset_class="option",
                    ticker=row["ticker"],
                    expiry=row["expiry"],
                    strike=long_strike,
                    option_side=right,
                )
                db_long_leg_map[long_key] = row_dict

    broker_positions: list[dict[str, Any]] = []
    matched_trade_ids: set[int] = set()
    captured_at = broker_rows[0]["captured_at"].isoformat() if broker_rows else None
    for row in broker_rows:
        key = _identity_key(
            asset_class="option"
            if str(row["asset_class"]).lower() in {"option", "us_option"}
            else "us_equity",
            ticker=row["underlying"],
            expiry=row["expiry"],
            strike=row["strike"],
            option_side=str(row["option_type"] or "").strip().upper() or None,
        )
        matched = db_identity_map.get(key) or db_long_leg_map.get(key)
        if matched is not None:
            matched_trade_ids.add(int(matched["trade_id"]))
        broker_positions.append(
            {
                "broker_symbol": row["symbol"],
                "ticker": row["underlying"],
                "asset_class": row["asset_class"],
                "option_type": row["option_type"],
                "strike": float(row["strike"]) if row["strike"] is not None else None,
                "expiry": row["expiry"].isoformat() if row["expiry"] else None,
                "qty": int(row["qty"] or 0),
                "avg_entry_price": row["avg_entry_price"],
                "market_value": row["market_value"],
                "unrealized_pl": row["unrealized_pl"],
                "unrealized_plpc": row["unrealized_plpc"],
                "captured_at": row["captured_at"].isoformat() if row["captured_at"] else None,
                "linked_trade_id": matched["trade_id"] if matched is not None else None,
                "linked_trade_opened_today": (
                    matched["opened_today"] if matched is not None else None
                ),
                "linked_structure_family": (
                    matched.get("structure", {}).get("family")
                    if matched is not None and matched.get("structure")
                    else None
                ),
            }
        )

    for row in db_open_rows:
        trade_id = int(row["trade_id"])
        if trade_id not in matched_trade_ids:
            db_only_open_trades.append(
                {
                    "trade_id": trade_id,
                    "ticker": row["ticker"],
                    "direction": row["direction"],
                    "option_type": row["option_type"],
                    "strike": float(row["strike"]) if row["strike"] is not None else None,
                    "expiry": row["expiry"].isoformat() if row["expiry"] else None,
                    "contracts": int(row["contracts"] or 0),
                    "entry_price": row["entry_price"],
                    "entry_time": row["entry_time"].isoformat() if row["entry_time"] else None,
                    "status": row["status"],
                    "opened_today": row["entry_time"].astimezone(UTC).date() == trade_date,
                    "structure": structure_map.get(trade_id),
                }
            )

    return {
        "captured_at": captured_at,
        "broker_position_count": len(broker_positions),
        "db_open_trade_count": len(db_open_rows),
        "broker_positions": broker_positions,
        "db_only_open_trades": db_only_open_trades,
    }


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


async def _fetch_bars_alpaca(tickers: list[str], trade_date: date) -> dict[str, list[dict]]:
    """Fetch 5m bars from Alpaca as fallback when DB has no data. Tries SIP then IEX."""
    try:
        import httpx
    except ImportError:
        logger.warning("httpx not installed — Alpaca bar fallback disabled")
        return {}
    try:
        alpaca = settings.alpaca
        api_key = alpaca.api_key
        api_secret = alpaca.api_secret
        data_url = alpaca.data_url
    except AttributeError:
        logger.warning("Alpaca settings missing — bar fallback disabled")
        return {}

    headers = {"APCA-API-KEY-ID": api_key, "APCA-API-SECRET-KEY": api_secret}
    start = f"{trade_date}T13:30:00Z"
    end = f"{trade_date}T20:00:00Z"
    bars_by_ticker: dict[str, list[dict]] = {}
    chunk_size = 20

    async with httpx.AsyncClient() as client:
        for feed in ("sip", "iex"):
            remaining = [t for t in tickers if not bars_by_ticker.get(t)]
            if not remaining:
                break
            for i in range(0, len(remaining), chunk_size):
                chunk = remaining[i : i + chunk_size]
                try:
                    resp = await client.get(
                        f"{data_url}/v2/stocks/bars",
                        headers=headers,
                        params={
                            "symbols": ",".join(chunk),
                            "timeframe": "5Min",
                            "start": start,
                            "end": end,
                            "limit": 1000,
                            "feed": feed,
                        },
                        timeout=30,
                    )
                    resp.raise_for_status()
                    for ticker, bars in resp.json().get("bars", {}).items():
                        if bars and ticker not in bars_by_ticker:
                            bars_by_ticker[ticker] = bars
                except Exception as exc:
                    logger.warning("Alpaca bars fetch failed (feed=%s): %s", feed, exc)

    logger.info(
        "Alpaca fallback: fetched bars for %d/%d tickers", len(bars_by_ticker), len(tickers)
    )
    return bars_by_ticker


def _outcomes_from_alpaca_bars(
    bars_by_ticker: dict[str, list[dict]],
    trades: list[dict],
    rejects: list[dict],
    existing_keys: set[str],
) -> list[dict]:
    """Build outcome records from Alpaca bar data for items missing from DB outcomes."""

    def parse_ts(s: str) -> datetime:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))

    outcomes: list[dict] = []

    def _prices_for(ticker: str, entry_ts_iso: str) -> dict | None:
        bars = sorted(bars_by_ticker.get(ticker, []), key=lambda b: b["t"])
        if not bars:
            return None
        entry_ts = parse_ts(entry_ts_iso)
        fwd = [b for b in bars if parse_ts(b["t"]) >= entry_ts]
        if not fwd:
            return None
        t15 = entry_ts + timedelta(minutes=15)
        bar_15m = next((b for b in fwd if parse_ts(b["t"]) >= t15), fwd[-1])
        t1h = entry_ts + timedelta(hours=1)
        fwd_1h = [b for b in fwd if parse_ts(b["t"]) >= t1h]
        return {
            "price_15m": float(bar_15m["c"]),
            "price_1h": float(fwd_1h[0]["c"]) if fwd_1h else float(fwd[-1]["c"]),
            "price_eod": float(bars[-1]["c"]),
            "future_prices": [float(b["c"]) for b in fwd],
        }

    for trade in trades:
        key = f"{trade['ticker']}|{trade['timestamp']}"
        if key in existing_keys:
            continue
        prices = _prices_for(trade["ticker"], trade["timestamp"])
        if prices:
            outcomes.append({"ticker": trade["ticker"], "timestamp": trade["timestamp"], **prices})

    _SIDE_TO_DIRECTION = {"CALL": "long", "PUT": "short", "LONG": "long", "SHORT": "short"}
    for reject in rejects:
        key = f"{reject['ticker']}|{reject['timestamp']}"
        if key in existing_keys:
            continue
        try:
            entry_price = float(reject.get("_spot_price", "") or "")
        except (TypeError, ValueError):
            continue
        direction = _SIDE_TO_DIRECTION.get(reject.get("_side", "").upper(), "long")
        prices = _prices_for(reject["ticker"], reject["timestamp"])
        if prices:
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


async def run(trade_date: date, output_dir: Path) -> None:
    # Write into a date-scoped subdirectory so history is preserved
    date_dir = output_dir / trade_date.isoformat()
    date_dir.mkdir(parents=True, exist_ok=True)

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
        open_positions = await _fetch_open_positions_snapshot(conn, trade_date)
        rejects = _load_rejects(_NEAR_MISS_CSV, trade_date)
        outcomes = await _fetch_outcomes(conn, trades, rejects, trade_date)
    finally:
        await conn.close()

    # Alpaca fallback: fetch bars for any trade/reject event missing from DB outcomes.
    # Missingness is event-level, not ticker-level: repeated same-ticker rejects can
    # have one DB outcome present while later scan timestamps still need bar fallback.
    outcome_keys = {f"{o['ticker']}|{o['timestamp']}" for o in outcomes}
    missing_tickers = sorted(
        {
            item["ticker"]
            for item in (*trades, *rejects)
            if f"{item['ticker']}|{item['timestamp']}" not in outcome_keys
        }
    )
    if missing_tickers:
        logger.info("DB missing bars for %d tickers — fetching from Alpaca", len(missing_tickers))
        alpaca_bars = await _fetch_bars_alpaca(missing_tickers, trade_date)
        if alpaca_bars:
            fallback_outcomes = _outcomes_from_alpaca_bars(
                alpaca_bars, trades, rejects, outcome_keys
            )
            outcomes.extend(fallback_outcomes)
            outcome_keys = {f"{o['ticker']}|{o['timestamp']}" for o in outcomes}
            logger.info("Alpaca fallback added %d outcome records", len(fallback_outcomes))

    # Only keep rejects that have a corresponding outcome entry (pipeline requires it)
    matched_rejects = [
        _enrich_reject(r) for r in rejects if f"{r['ticker']}|{r['timestamp']}" in outcome_keys
    ]

    (date_dir / "trades.json").write_text(json.dumps(trades, indent=2, default=str))
    (date_dir / "open_positions.json").write_text(json.dumps(open_positions, indent=2, default=str))
    (date_dir / "rejects.json").write_text(json.dumps(matched_rejects, indent=2, default=str))
    (date_dir / "outcomes_input.json").write_text(json.dumps(outcomes, indent=2, default=str))
    export_gate_config(date_dir)

    logger.info(
        "Wrote %d trades, %d broker open positions, %d/%d rejects (with outcomes), %d outcomes → %s",
        len(trades),
        len(open_positions["broker_positions"]),
        len(matched_rejects),
        len(rejects),
        len(outcomes),
        date_dir,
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
        help="Directory to write trades.json / open_positions.json / rejects.json / outcomes_input.json",
    )
    args = parser.parse_args()
    asyncio.run(run(date.fromisoformat(args.date), Path(args.output_dir)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
