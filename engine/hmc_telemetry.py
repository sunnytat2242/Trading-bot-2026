"""HMC decision telemetry writer.

Appends one row to the configured shadow CSV for every HMC decision
(admit / shadow_admit / reject). Schema is stable; column additions are
append-only at the end. See I11 in
docs/hmc_admission_lane_implementation_rules_2026-04-28.md.

Failure to write must never break the trading path — callers should wrap
in a broad except. This module's `write_hmc_decision_row` will swallow
its own filesystem errors as a defense-in-depth measure but the caller's
guard is still required (hmc_telemetry import itself could fail).
"""

from __future__ import annotations

import csv
from datetime import UTC, datetime
from pathlib import Path

from engine.hmc_evaluator import HMCDecision

# Column order is frozen. New fields are appended; existing fields never
# reordered. Downstream consumers (notebooks, learning loop) rely on this.
COLUMNS: tuple[str, ...] = (
    "ts_iso",
    "decision",
    "tier",
    "reason",
    "ticker",
    "side",
    "volume_ratio",
    "intraday_chg",
    "live_break_distance",
    "bars_since_event",
    "avg_vol_20",
    "is_index_etf",
    "session_regime",
    "flow_qualified",
    "open_hmc_count",
    "session_hmc_count",
)


def write_hmc_decision_row(
    decision: HMCDecision,
    *,
    path: str,
    now: datetime | None = None,
) -> None:
    """Append a single decision row to `path`.

    Creates the file with header if it does not exist. Header is written only
    once (idempotent on re-run). All exceptions are caught and silently
    dropped — telemetry must never break the trading path.
    """
    try:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        ts = (now or datetime.now(UTC)).isoformat(timespec="seconds")
        row = {col: "" for col in COLUMNS}
        row["ts_iso"] = ts
        # Pull from decision.telemetry; missing keys default to empty string.
        tel = decision.telemetry or {}
        for key in COLUMNS:
            if key in tel:
                row[key] = tel[key]
        # decision/tier/reason are authoritative on HMCDecision itself —
        # derive from HMCDecision fields (not the telemetry dict, which is
        # mutable) so the CSV row cannot disagree with the actual decision.
        if decision.admit:
            row["decision"] = "admit"
        elif decision.tier is not None:
            row["decision"] = "shadow_admit"
        else:
            row["decision"] = "reject"
        row["tier"] = decision.tier or ""
        row["reason"] = decision.reason

        write_header = not target.exists() or target.stat().st_size == 0
        with target.open("a", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=COLUMNS)
            if write_header:
                writer.writeheader()
            writer.writerow(row)
    except Exception:  # noqa: BLE001 — never break the trading path
        # Best-effort telemetry; swallow filesystem errors. The caller also
        # wraps in a try/except, but defense-in-depth is cheap here.
        return
