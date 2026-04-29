"""RV-bypass decision telemetry writer.

Appends one row to the configured shadow CSV for every RV-bypass evaluation
(tier1 / tier2 / no_tier). Schema is stable; column additions are append-only
at the end. Mirrors the HMC telemetry pattern in engine/hmc_telemetry.py.

Failure to write must never break the trading path — this module swallows
its own filesystem errors as defense-in-depth, but callers should also wrap
in a broad except.
"""

from __future__ import annotations

import csv
import logging
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

COLUMNS: tuple[str, ...] = (
    "ts_iso",
    "decision",
    "tier",
    "ticker",
    "side",
    "volume_ratio",
    "intraday_chg",
    "direction_confirmed",
    "shadow_mode",
    "is_index_etf",
    "session_regime",
    "flow_qualified",
    "live_break_distance",
    "bars_since_event",
)


def write_rv_bypass_decision_row(
    *,
    path: str,
    ticker: str,
    side: str,
    tier: str | None,
    volume_ratio: float,
    intraday_chg: float,
    direction_confirmed: bool,
    shadow_mode: bool,
    is_index_etf: bool,
    session_regime: str | None,
    flow_qualified: bool,
    live_break_distance: float | None,
    bars_since_event: int | None,
    now: datetime | None = None,
) -> None:
    """Append a single decision row to `path`. Header written once on first run."""
    try:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        if tier is None:
            decision = "no_tier"
        elif shadow_mode:
            decision = "shadow_admit"
        else:
            decision = "admit"
        row = {
            "ts_iso": (now or datetime.now(UTC)).isoformat(timespec="seconds"),
            "decision": decision,
            "tier": tier or "",
            "ticker": ticker,
            "side": side,
            "volume_ratio": volume_ratio,
            "intraday_chg": intraday_chg,
            "direction_confirmed": direction_confirmed,
            "shadow_mode": shadow_mode,
            "is_index_etf": is_index_etf,
            "session_regime": session_regime or "",
            "flow_qualified": flow_qualified,
            "live_break_distance": "" if live_break_distance is None else live_break_distance,
            "bars_since_event": "" if bars_since_event is None else bars_since_event,
        }
        write_header = not target.exists() or target.stat().st_size == 0
        with target.open("a", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=COLUMNS)
            if write_header:
                writer.writeheader()
            writer.writerow(row)
    except Exception as exc:  # noqa: BLE001 — never break the trading path
        # Log so silent telemetry loss is at least observable.
        logger.warning("RV bypass telemetry write failed: %s", exc, exc_info=True)
        return
