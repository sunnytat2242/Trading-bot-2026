"""Telemetry writer for the direction predictor.

Writes one row per predictor evaluation to a CSV at
`settings.index_reaction.direction_predictor_telemetry_path`. The schema is
frozen — append columns, never reorder — so the CSV doubles as the audit
trail for "should we flip predictor_router_enabled / pivot_enabled to True?"

Each row captures: timestamp, symbol, spot price, predictor inputs, decision
(direction + confidence + score + driver attributions), and the chosen
strategy. After enough rows accumulate, the operator can join against
realized P&L (from the index_reaction logs) to evaluate prediction
accuracy.

Columns:
  ts                       — UTC ISO timestamp
  symbol                   — source symbol (SPY/SPX/etc)
  spot_price               — float
  morning_direction        — bullish/bearish/neutral/missing
  morning_confidence       — high/medium/low/missing
  morning_score            — float (raw briefing score)
  premarket_gap_pct        — float (avg ETF premarket change)
  live_trend               — bullish/bearish/neutral
  gamma_distance_signed    — float (price - flip) / flip
  vix_change_pct           — float (intraday VIX change)
  predicted_direction      — bullish/bearish/neutral
  predicted_confidence     — float [0, 1]
  predicted_score          — float [-1, +1]
  driver_morning_bias      — float (weighted contribution)
  driver_premarket_gap     — float
  driver_live_trend        — float
  driver_gamma_context     — float
  driver_vix_change        — float
  selected_strategy        — bull_put_spread/bear_call_spread/iron_corridor
  router_admitted          — true/false (did router actually use predictor?)
  open_position_strategy   — strategy of any current open position (or empty)
  pivot_signal             — true/false (would predictor flip current trade?)
"""

from __future__ import annotations

import csv
import logging
from datetime import datetime
from pathlib import Path
from typing import Any

from engines.index_reaction.direction_predictor import (
    DirectionDecision,
    DirectionPredictorInputs,
)

logger = logging.getLogger(__name__)


_FIELDNAMES: tuple[str, ...] = (
    "ts",
    "symbol",
    "spot_price",
    "morning_direction",
    "morning_confidence",
    "morning_score",
    "premarket_gap_pct",
    "live_trend",
    "gamma_distance_signed",
    "vix_change_pct",
    "predicted_direction",
    "predicted_confidence",
    "predicted_score",
    "driver_morning_bias",
    "driver_premarket_gap",
    "driver_live_trend",
    "driver_gamma_context",
    "driver_vix_change",
    "selected_strategy",
    "router_admitted",
    "open_position_strategy",
    "pivot_signal",
)


def append_predictor_telemetry_row(
    *,
    path: str | Path,
    ts: datetime,
    symbol: str,
    spot_price: float,
    inputs: DirectionPredictorInputs,
    decision: DirectionDecision,
    selected_strategy: str,
    router_admitted: bool,
    open_position_strategy: str | None = None,
    pivot_signal: bool = False,
) -> None:
    """Append one row to the telemetry CSV. Creates parent dir + header if missing.

    Errors are caught and logged at WARNING — telemetry must never block
    the trading pipeline.
    """
    try:
        path = Path(str(path))
        path.parent.mkdir(parents=True, exist_ok=True)
        write_header = not path.exists() or path.stat().st_size == 0

        drivers = dict(decision.drivers)
        row: dict[str, Any] = {
            "ts": ts.isoformat() if ts.tzinfo else ts.isoformat() + "+00:00",
            "symbol": str(symbol or ""),
            "spot_price": round(float(spot_price or 0.0), 4),
            "morning_direction": str(inputs.morning_direction or ""),
            "morning_confidence": str(inputs.morning_confidence or ""),
            "morning_score": (
                round(float(inputs.morning_score), 4) if inputs.morning_score is not None else ""
            ),
            "premarket_gap_pct": (
                round(float(inputs.premarket_gap_pct), 6)
                if inputs.premarket_gap_pct is not None
                else ""
            ),
            "live_trend": str(inputs.live_trend or ""),
            "gamma_distance_signed": (
                round(float(inputs.gamma_distance_signed_pct), 6)
                if inputs.gamma_distance_signed_pct is not None
                else ""
            ),
            "vix_change_pct": (
                round(float(inputs.vix_change_pct), 6) if inputs.vix_change_pct is not None else ""
            ),
            "predicted_direction": decision.direction,
            "predicted_confidence": round(float(decision.confidence), 4),
            "predicted_score": round(float(decision.score), 4),
            "driver_morning_bias": round(float(drivers.get("morning_bias", 0.0)), 4),
            "driver_premarket_gap": round(float(drivers.get("premarket_gap", 0.0)), 4),
            "driver_live_trend": round(float(drivers.get("live_trend", 0.0)), 4),
            "driver_gamma_context": round(float(drivers.get("gamma_context", 0.0)), 4),
            "driver_vix_change": round(float(drivers.get("vix_change", 0.0)), 4),
            "selected_strategy": str(selected_strategy or ""),
            "router_admitted": "true" if router_admitted else "false",
            "open_position_strategy": str(open_position_strategy or ""),
            "pivot_signal": "true" if pivot_signal else "false",
        }

        with path.open("a", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=_FIELDNAMES)
            if write_header:
                writer.writeheader()
            writer.writerow(row)
    except Exception as exc:
        logger.warning(
            "[direction_predictor] Telemetry write failed for %s: %s",
            symbol,
            exc,
        )


def telemetry_columns() -> tuple[str, ...]:
    """Frozen schema for tests and downstream consumers."""
    return _FIELDNAMES
