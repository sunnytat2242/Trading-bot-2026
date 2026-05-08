"""Auto-tuner for the index_reaction direction predictor.

Reads the predictor telemetry CSV (`logs/direction_predictor_review.csv`) and
the trade outcome history (zero_dte_positions table), produces tuning
recommendations for predictor parameters, and applies them as a runtime
overrides file (`config/runtime_overrides.json`) that the live bot picks
up on next restart.

This module is the *decision logic only* — the runner script in
`scripts/run_nightly_review.py` calls these functions, persists the
overrides, writes the audit row, and notifies via Telegram.

The auto-tuner is LIVE (no shadow mode). Safety rails are inline:

  1. Per-parameter min sample size (default 10): a parameter only changes
     when its bucket has at least N qualifying observations.
  2. Two-proportion z-test p < 0.10: a parameter only changes when the
     observed accuracy difference vs. baseline is at least marginally
     significant. p<0.10 (loose) chosen because our data is thin.
  3. Bounded movement: no single parameter can move more than ±0.05
     absolute per night. Limits drift speed.
  4. Halt conditions: if the engine has 3+ consecutive losing days OR the
     weekly P&L drawdown exceeds the configured floor, the tuner returns
     a "halt" decision and writes no overrides.
  5. Audit trail: every decision (apply, no-op, halt) writes a row to
     `logs/auto_tuner_audit.csv` with the reasoning. Frozen schema.

Reversibility: deleting `config/runtime_overrides.json` reverts the bot
to static defaults on next restart. The audit CSV is the history.
"""

from __future__ import annotations

import csv
import math
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

# -------------------------------------------------------------------------- #
# Data models
# -------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class TelemetryRow:
    """One row from logs/direction_predictor_review.csv, parsed."""

    ts: datetime
    symbol: str
    spot_price: float
    predicted_direction: str
    predicted_confidence: float
    selected_strategy: str


@dataclass(frozen=True, slots=True)
class TradeOutcome:
    """Closed-trade summary used for backward attribution."""

    trade_date: date
    realized_pnl: float
    is_winner: bool


@dataclass(frozen=True, slots=True)
class DailyDirection:
    """Per-symbol EOD directional move for a date — used as the
    ground-truth label against which predictor accuracy is computed.

    Keyed by (trading_day, symbol) at the call site so engines trading
    multiple symbols (SPY + QQQ) get accurate per-symbol attribution.
    """

    trading_day: date
    symbol: str  # "SPY" / "QQQ" / etc
    eod_direction: str  # "bullish" / "bearish" / "neutral"
    eod_change_pct: float


@dataclass(frozen=True, slots=True)
class TunerSafetyConfig:
    min_sample_size: int = 10
    p_value_max: float = 0.10
    max_move_per_night: float = 0.05
    consecutive_loss_halt: int = 3
    weekly_drawdown_pct_halt: float = -0.05  # -5% of paper account


@dataclass(frozen=True, slots=True)
class TunerDecision:
    """One night's decision. May contain zero or more parameter changes
    (as a dict of name → new value) plus a halt flag and reason."""

    timestamp: datetime
    halt: bool
    reason: str
    parameter_changes: dict[str, float] = field(default_factory=dict)
    diagnostics: dict[str, Any] = field(default_factory=dict)


# -------------------------------------------------------------------------- #
# Telemetry parsing
# -------------------------------------------------------------------------- #


def load_telemetry_rows(path: str | Path) -> list[TelemetryRow]:
    p = Path(str(path))
    if not p.exists():
        return []
    out: list[TelemetryRow] = []
    with p.open() as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            try:
                out.append(
                    TelemetryRow(
                        ts=datetime.fromisoformat(row["ts"]),
                        symbol=str(row.get("symbol") or ""),
                        spot_price=float(row.get("spot_price") or 0.0),
                        predicted_direction=str(row.get("predicted_direction") or ""),
                        predicted_confidence=float(row.get("predicted_confidence") or 0.0),
                        selected_strategy=str(row.get("selected_strategy") or ""),
                    )
                )
            except (ValueError, KeyError):
                continue
    return out


def filter_recent_rows(
    rows: Iterable[TelemetryRow],
    *,
    days: int,
    now: datetime,
) -> list[TelemetryRow]:
    """Keep rows from the last N days (UTC)."""
    cutoff = now.timestamp() - days * 86400
    return [r for r in rows if r.ts.timestamp() >= cutoff]


def first_row_per_day(rows: Iterable[TelemetryRow]) -> list[TelemetryRow]:
    """Pick the earliest telemetry row per (trading_day, symbol). The
    morning's prediction is the most-actionable signal; later in-day rows
    reflect intraday drift, which is correlated with the underlying's
    actual move and would contaminate accuracy.

    Keyed by (date, symbol) so multi-symbol runs (SPY + QQQ) keep one
    row per symbol per day. Keying by day alone would silently drop
    whichever symbol logged second.
    """
    by_day_symbol: dict[tuple[date, str], TelemetryRow] = {}
    for r in rows:
        key = (r.ts.date(), str(r.symbol or "").strip().upper())
        if key not in by_day_symbol or r.ts < by_day_symbol[key].ts:
            by_day_symbol[key] = r
    return list(by_day_symbol.values())


# -------------------------------------------------------------------------- #
# Accuracy + safety calculations
# -------------------------------------------------------------------------- #


def predictor_accuracy_by_band(
    telemetry: list[TelemetryRow],
    eod_direction_by_day_and_symbol: dict[tuple[date, str], DailyDirection],
    *,
    bands: list[tuple[float, float]],
) -> dict[tuple[float, float], dict[str, Any]]:
    """For each confidence band, compute predictor accuracy on directional
    calls (skips neutral predictions — they have no direction to verify).

    Look-up keys are (trading_date, symbol) so engines that trade multiple
    symbols (default: SPY + QQQ) score each row against the matching
    underlying's EOD move, not against a single proxy. Rows whose symbol
    has no matching EOD entry are skipped (n stays small but uncontaminated).

    Returns dict band → {n, correct, accuracy}.
    """
    out: dict[tuple[float, float], dict[str, Any]] = {}
    for low, high in bands:
        n = 0
        correct = 0
        for row in telemetry:
            if row.predicted_direction not in {"bullish", "bearish"}:
                continue
            if not (low <= row.predicted_confidence < high):
                continue
            normalized_symbol = str(row.symbol or "").strip().upper()
            actual = eod_direction_by_day_and_symbol.get((row.ts.date(), normalized_symbol))
            if actual is None:
                continue
            if actual.eod_direction not in {"bullish", "bearish"}:
                continue  # skip flat days from the accuracy calc
            n += 1
            if row.predicted_direction == actual.eod_direction:
                correct += 1
        accuracy = (correct / n) if n > 0 else None
        out[(low, high)] = {
            "n": n,
            "correct": correct,
            "accuracy": accuracy,
        }
    return out


def two_proportion_z_p_value(
    *,
    p1: float,
    n1: int,
    p2: float = 0.50,
) -> float:
    """One-sided two-proportion z-test approximation: is p1 (sample
    accuracy) statistically distinguishable from p2 (random=0.50)?

    Returns one-sided p-value. Lower = more confidence that p1 is
    different from baseline. Uses normal approximation; valid when
    n1 * p1 >= 5 and n1 * (1-p1) >= 5.
    """
    if n1 < 5:
        return 1.0  # too few samples to claim significance
    if p1 <= 0.0 or p1 >= 1.0:
        # Edge case: degenerate proportion. Treat as significant only if
        # n is reasonably large.
        return 0.01 if n1 >= 30 else 1.0
    pooled_se = math.sqrt(p2 * (1.0 - p2) / n1)
    if pooled_se == 0.0:
        return 1.0
    z = (p1 - p2) / pooled_se
    # One-sided p-value from standard normal (approximation via erf)
    return 0.5 * (1.0 - math.erf(abs(z) / math.sqrt(2.0)))


# -------------------------------------------------------------------------- #
# Halt conditions
# -------------------------------------------------------------------------- #


def consecutive_losses(outcomes: list[TradeOutcome]) -> int:
    """Count consecutive losing trading **days** from the most recent
    backward. A day is a "losing day" iff its net P&L (sum across all
    closed trades that day) is negative.

    Counting days, not trades, matches the documented halt semantics —
    "3 consecutive losing days" must not trip after 3 losses on the
    same day from a multi-symbol run (SPY + QQQ both losing).
    """
    if not outcomes:
        return 0
    daily_pnl: dict[date, float] = {}
    for outcome in outcomes:
        daily_pnl[outcome.trade_date] = (
            daily_pnl.get(outcome.trade_date, 0.0) + outcome.realized_pnl
        )
    sorted_days = sorted(daily_pnl.keys())
    count = 0
    for d in reversed(sorted_days):
        if daily_pnl[d] >= 0:
            break
        count += 1
    return count


def weekly_pnl_pct(
    outcomes: list[TradeOutcome],
    *,
    paper_account_size: float,
    now: datetime,
) -> float:
    """Sum of realized P&L over the trailing 7 calendar days, expressed
    as fraction of `paper_account_size`. Returns 0 if account_size <= 0."""
    if paper_account_size <= 0:
        return 0.0
    cutoff = now.date()
    pnl = sum(o.realized_pnl for o in outcomes if (cutoff - o.trade_date).days <= 7)
    return pnl / paper_account_size


def halt_reason(
    outcomes: list[TradeOutcome],
    *,
    safety: TunerSafetyConfig,
    now: datetime,
    paper_account_size: float,
) -> str | None:
    """Return a halt reason string, or None if no halt condition trips."""
    streak = consecutive_losses(outcomes)
    if streak >= safety.consecutive_loss_halt:
        return f"consecutive_losses={streak}>={safety.consecutive_loss_halt}"
    if paper_account_size > 0:
        weekly = weekly_pnl_pct(
            outcomes,
            paper_account_size=paper_account_size,
            now=now,
        )
        if weekly <= safety.weekly_drawdown_pct_halt:
            return f"weekly_drawdown={weekly:.2%}<={safety.weekly_drawdown_pct_halt:.2%}"
    return None


# -------------------------------------------------------------------------- #
# Decision rules
# -------------------------------------------------------------------------- #


def _bound_move(
    current: float,
    target: float,
    *,
    max_move: float,
) -> float:
    """Apply bounded movement: no single change > max_move absolute."""
    delta = target - current
    if abs(delta) <= max_move:
        return target
    return round(current + math.copysign(max_move, delta), 4)


def recommend_router_min_confidence(
    *,
    accuracy_by_band: dict[tuple[float, float], dict[str, Any]],
    current_threshold: float,
    safety: TunerSafetyConfig,
) -> tuple[float | None, dict[str, Any]]:
    """Decide whether to adjust the router_min_confidence threshold.

    Logic (intentionally simple — clear over clever):
      - If the band [0.30, 0.50) has accuracy ≥ 0.60 over n ≥ min_sample
        AND p-value < p_value_max: lower threshold to 0.30
      - Else if the band [0.50, 1.0] has accuracy < 0.50 over n ≥ min_sample
        AND p-value < p_value_max: raise threshold (predictor unreliable
        even at high confidence; corridor is safer default)
      - Else: no change.

    Returns (new_value_or_None, diagnostics_dict).
    """
    diag: dict[str, Any] = {"rule": "router_min_confidence"}
    low_band = accuracy_by_band.get((0.30, 0.50))
    high_band = accuracy_by_band.get((0.50, 1.0))

    if (
        low_band is not None
        and low_band["n"] >= safety.min_sample_size
        and low_band["accuracy"] is not None
    ):
        p_val = two_proportion_z_p_value(p1=low_band["accuracy"], n1=low_band["n"])
        diag["low_band"] = {**low_band, "p_value": p_val}
        if low_band["accuracy"] >= 0.60 and p_val < safety.p_value_max:
            target = 0.30
            new_val = _bound_move(current_threshold, target, max_move=safety.max_move_per_night)
            diag["decision"] = "lower_threshold"
            diag["target"] = target
            diag["bounded_to"] = new_val
            return new_val, diag

    if (
        high_band is not None
        and high_band["n"] >= safety.min_sample_size
        and high_band["accuracy"] is not None
    ):
        p_val = two_proportion_z_p_value(p1=high_band["accuracy"], n1=high_band["n"])
        diag["high_band"] = {**high_band, "p_value": p_val}
        if high_band["accuracy"] < 0.50 and p_val < safety.p_value_max:
            target = 0.65
            new_val = _bound_move(current_threshold, target, max_move=safety.max_move_per_night)
            diag["decision"] = "raise_threshold"
            diag["target"] = target
            diag["bounded_to"] = new_val
            return new_val, diag

    diag["decision"] = "no_change"
    if low_band:
        diag["low_band"] = low_band
    if high_band:
        diag["high_band"] = high_band
    return None, diag


# -------------------------------------------------------------------------- #
# Top-level orchestration
# -------------------------------------------------------------------------- #


def run_tuner(
    *,
    telemetry: list[TelemetryRow],
    eod_direction_by_day_and_symbol: dict[tuple[date, str], DailyDirection],
    outcomes: list[TradeOutcome],
    current_config: dict[str, float],
    paper_account_size: float,
    safety: TunerSafetyConfig | None = None,
    now: datetime | None = None,
) -> TunerDecision:
    """One full nightly cycle: halt check → analysis → decision.

    `current_config` is a dict of the tunable parameters' current values.
    Today only `direction_predictor_router_min_confidence` is tuned;
    extending to other parameters is just adding more decision rules.
    """
    safety = safety or TunerSafetyConfig()
    now = now or datetime.utcnow()

    halt = halt_reason(
        outcomes,
        safety=safety,
        now=now,
        paper_account_size=paper_account_size,
    )
    if halt is not None:
        return TunerDecision(
            timestamp=now,
            halt=True,
            reason=halt,
            parameter_changes={},
            diagnostics={
                "safety": {
                    f.name: getattr(safety, f.name) for f in safety.__dataclass_fields__.values()
                }
            },
        )

    daily_telemetry = first_row_per_day(filter_recent_rows(telemetry, days=30, now=now))
    bands = [(0.30, 0.50), (0.50, 1.0)]
    accuracy = predictor_accuracy_by_band(
        daily_telemetry,
        eod_direction_by_day_and_symbol,
        bands=bands,
    )

    changes: dict[str, float] = {}
    diag: dict[str, Any] = {
        "safety": {f.name: getattr(safety, f.name) for f in safety.__dataclass_fields__.values()},
        "n_telemetry": len(daily_telemetry),
    }

    new_router_threshold, router_diag = recommend_router_min_confidence(
        accuracy_by_band=accuracy,
        current_threshold=float(
            current_config.get("direction_predictor_router_min_confidence", 0.50)
        ),
        safety=safety,
    )
    diag["router"] = router_diag
    if new_router_threshold is not None:
        current = float(current_config.get("direction_predictor_router_min_confidence", 0.50))
        if abs(new_router_threshold - current) > 1e-6:
            changes["direction_predictor_router_min_confidence"] = new_router_threshold

    return TunerDecision(
        timestamp=now,
        halt=False,
        reason="ok" if not changes else "changes_applied",
        parameter_changes=changes,
        diagnostics=diag,
    )
