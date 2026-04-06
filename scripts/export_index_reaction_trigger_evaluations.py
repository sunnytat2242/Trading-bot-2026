from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from statistics import median
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config.settings import settings
from engines.index_reaction.models import GammaRegimeSnapshot, PriceZone, SessionPositioningSnapshot
from scripts.run_index_reaction_structure_replay import (
    ET,
    MarketOverlayState,
    _build_market_overlay_state,
    _directional_return_pct,
    _flow_source_mode,
    _load_gamma_snapshots,
    _load_snapshot_file,
    _load_underlying_frames,
    _lookup_price,
    _pick_zone,
    _select_exit_date,
    _trade_day_from_snapshot,
    _zone_distance_pct,
)


@dataclass(frozen=True)
class TriggerEvaluationRow:
    symbol: str
    snapshot_day: str
    trade_day: str
    snapshot_created_at: str
    direction: str
    option_type: str
    snapshot_state: str
    flow_aligned: bool
    state_ok: bool
    gamma_available: bool
    gamma_regime: str
    gamma_trend_ok: bool
    gex_sign: str | None
    gex_magnitude: float | None
    flip_level: float | None
    flip_distance_pct: float | None
    flip_distance_bucket: str
    nearest_wall: float | None
    wall_distance_pct: float | None
    wall_distance_bucket: str
    reference_level: float | None
    has_reference_zone: bool
    zone_distance_pct: float | None
    zone_distance_bucket: str
    distance_ok: bool
    support_zone_count: int
    resistance_zone_count: int
    snapshot_confidence: float
    pressure_score: float
    market_tide_bias: str
    flow_source_mode: str
    vix_bucket: str
    vix_percentile: float | None
    realized_vol_ratio: float | None
    realized_vol_state: str
    source_rows_considered: int
    source_flow_count: int
    invalid_strike_flow_count: int
    low_score_flow_count: int
    actionable_flow_count: int
    bullish_flow_count: int
    bearish_flow_count: int
    mixed_flow_count: int
    context_only_flow_count: int
    likely_closing_flow_count: int
    directional_confidence_profile: dict[str, int]
    opening_confidence_profile: dict[str, int]
    usage_mode_profile: dict[str, int]
    actionability_blocker_profile: dict[str, int]
    entry_price: float
    exit_date: str
    exit_price: float
    directional_return_pct: float
    win: bool
    passes_baseline: bool
    passes_no_gamma_gate: bool
    passes_no_flow_gate: bool
    passes_no_distance_gate: bool
    gate_failures: tuple[str, ...]
    notes: tuple[str, ...]


def _state_ok(snapshot: SessionPositioningSnapshot, direction: str) -> bool:
    if direction == "up":
        return snapshot.state in {"bullish_pressure", "compression"}
    return snapshot.state in {"bearish_pressure", "compression"}


def _pct_bucket(distance_pct: float | None) -> str:
    if distance_pct is None:
        return "missing"
    if distance_pct <= 0.001:
        return "0.00-0.10%"
    if distance_pct <= 0.0025:
        return "0.10-0.25%"
    if distance_pct <= 0.005:
        return "0.25-0.50%"
    return ">0.50%"


def _near_far_bucket(distance_pct: float | None, *, threshold: float) -> str:
    if distance_pct is None:
        return "missing"
    return "near" if distance_pct <= threshold else "far"


def _distance_from_level_pct(price: float, level: float | None) -> float | None:
    if level is None or level <= 0 or price <= 0:
        return None
    return abs(price - level) / price


def _gate_failures(
    *,
    gamma_available: bool,
    gamma_trend_ok: bool,
    flow_aligned: bool,
    state_ok: bool,
    has_reference_zone: bool,
    distance_ok: bool,
) -> tuple[str, ...]:
    failures: list[str] = []
    if not gamma_available:
        failures.append("gamma_missing")
    elif not gamma_trend_ok:
        failures.append("gamma_not_trend")
    if not flow_aligned:
        failures.append("flow_misaligned")
    if not state_ok:
        failures.append("state_ineligible")
    if not has_reference_zone:
        failures.append("no_reference_zone")
    elif not distance_ok:
        failures.append("distance_too_wide")
    return tuple(failures)


def _notes() -> tuple[str, ...]:
    return (
        "daily_bar_structure_only",
        "no_intraday_volume_confirmation",
        "no_intraday_momentum_confirmation",
        "no_regime_drift_series",
    )


def _make_row(
    *,
    symbol: str,
    snapshot_day: date,
    snapshot: SessionPositioningSnapshot,
    gamma: GammaRegimeSnapshot | None,
    overlay: MarketOverlayState,
    direction: str,
    option_type: str,
    entry_price: float,
    exit_date: date,
    exit_price: float,
    max_distance_pct: float,
) -> TriggerEvaluationRow:
    zone_pool: tuple[PriceZone, ...] = (
        snapshot.resistance_zones if direction == "up" else snapshot.support_zones
    )
    reference_zone = _pick_zone(zone_pool, entry_price, direction)
    zone_distance_pct = (
        _zone_distance_pct(entry_price, reference_zone.level, direction)
        if reference_zone is not None
        else None
    )
    gamma_available = gamma is not None
    gamma_regime = gamma.regime if gamma is not None else "missing"
    gamma_trend_ok = gamma is not None and gamma.regime == "trend"
    flow_aligned = (
        snapshot.state in {"bullish_pressure", "compression"}
        if direction == "up"
        else snapshot.state in {"bearish_pressure", "compression"}
    )
    state_ok = _state_ok(snapshot, direction)
    has_reference_zone = reference_zone is not None
    distance_ok = (
        has_reference_zone
        and zone_distance_pct is not None
        and zone_distance_pct <= max_distance_pct
    )
    gate_failures = _gate_failures(
        gamma_available=gamma_available,
        gamma_trend_ok=gamma_trend_ok,
        flow_aligned=flow_aligned,
        state_ok=state_ok,
        has_reference_zone=has_reference_zone,
        distance_ok=distance_ok,
    )
    directional_return_pct = _directional_return_pct(entry_price, exit_price, direction)
    passes_baseline = not gate_failures
    passes_no_gamma_gate = flow_aligned and state_ok and has_reference_zone and distance_ok
    passes_no_flow_gate = gamma_trend_ok and state_ok and has_reference_zone and distance_ok
    passes_no_distance_gate = gamma_trend_ok and flow_aligned and state_ok and has_reference_zone
    flip_distance_pct = (
        _distance_from_level_pct(entry_price, gamma.flip_level) if gamma is not None else None
    )
    wall_distance_pct = (
        _distance_from_level_pct(entry_price, gamma.nearest_wall) if gamma is not None else None
    )
    return TriggerEvaluationRow(
        symbol=symbol,
        snapshot_day=snapshot_day.isoformat(),
        trade_day=_trade_day_from_snapshot(snapshot).isoformat(),
        snapshot_created_at=snapshot.created_at.isoformat(),
        direction=direction,
        option_type=option_type,
        snapshot_state=snapshot.state,
        flow_aligned=flow_aligned,
        state_ok=state_ok,
        gamma_available=gamma_available,
        gamma_regime=gamma_regime,
        gamma_trend_ok=gamma_trend_ok,
        gex_sign=gamma.gex_sign if gamma is not None else None,
        gex_magnitude=gamma.gex_magnitude if gamma is not None else None,
        flip_level=gamma.flip_level if gamma is not None else None,
        flip_distance_pct=round(flip_distance_pct * 100.0, 4)
        if flip_distance_pct is not None
        else None,
        flip_distance_bucket=_near_far_bucket(
            flip_distance_pct,
            threshold=float(settings.index_reaction.gamma_near_flip_pct),
        ),
        nearest_wall=gamma.nearest_wall if gamma is not None else None,
        wall_distance_pct=round(wall_distance_pct * 100.0, 4)
        if wall_distance_pct is not None
        else None,
        wall_distance_bucket=_near_far_bucket(
            wall_distance_pct,
            threshold=float(settings.index_reaction.gamma_near_wall_pct),
        ),
        reference_level=reference_zone.level if reference_zone is not None else None,
        has_reference_zone=has_reference_zone,
        zone_distance_pct=round(zone_distance_pct * 100.0, 4)
        if zone_distance_pct is not None
        else None,
        zone_distance_bucket=_pct_bucket(zone_distance_pct),
        distance_ok=distance_ok,
        support_zone_count=len(snapshot.support_zones),
        resistance_zone_count=len(snapshot.resistance_zones),
        snapshot_confidence=snapshot.confidence,
        pressure_score=snapshot.pressure_score,
        market_tide_bias=snapshot.market_tide_bias,
        flow_source_mode=_flow_source_mode(snapshot),
        vix_bucket=overlay.vix_bucket,
        vix_percentile=overlay.vix_percentile,
        realized_vol_ratio=overlay.realized_vol_ratio,
        realized_vol_state=overlay.realized_vol_state,
        source_rows_considered=snapshot.source_rows_considered,
        source_flow_count=snapshot.source_flow_count,
        invalid_strike_flow_count=snapshot.invalid_strike_flow_count,
        low_score_flow_count=snapshot.low_score_flow_count,
        actionable_flow_count=snapshot.actionable_flow_count,
        bullish_flow_count=snapshot.bullish_flow_count,
        bearish_flow_count=snapshot.bearish_flow_count,
        mixed_flow_count=snapshot.mixed_flow_count,
        context_only_flow_count=snapshot.context_only_flow_count,
        likely_closing_flow_count=snapshot.likely_closing_flow_count,
        directional_confidence_profile=snapshot.directional_confidence_profile,
        opening_confidence_profile=snapshot.opening_confidence_profile,
        usage_mode_profile=snapshot.usage_mode_profile,
        actionability_blocker_profile=snapshot.actionability_blocker_profile,
        entry_price=round(entry_price, 4),
        exit_date=exit_date.isoformat(),
        exit_price=round(exit_price, 4),
        directional_return_pct=directional_return_pct,
        win=directional_return_pct > 0.0,
        passes_baseline=passes_baseline,
        passes_no_gamma_gate=passes_no_gamma_gate,
        passes_no_flow_gate=passes_no_flow_gate,
        passes_no_distance_gate=passes_no_distance_gate,
        gate_failures=gate_failures,
        notes=_notes(),
    )


def _group_summary(rows: list[TriggerEvaluationRow], field: str) -> dict[str, Any]:
    grouped: dict[str, list[TriggerEvaluationRow]] = defaultdict(list)
    for row in rows:
        grouped[str(getattr(row, field))].append(row)
    summary: dict[str, Any] = {}
    for key, subset in sorted(grouped.items()):
        returns = [item.directional_return_pct for item in subset]
        summary[key] = {
            "evaluations": len(subset),
            "win_rate": round(sum(1 for value in returns if value > 0.0) / len(returns), 4)
            if returns
            else 0.0,
            "avg_directional_return_pct": round(sum(returns) / len(returns), 4) if returns else 0.0,
            "median_directional_return_pct": round(median(returns), 4) if returns else 0.0,
        }
    return summary


def _pass_summary(rows: list[TriggerEvaluationRow], field: str) -> dict[str, Any]:
    selected = [row for row in rows if getattr(row, field)]
    returns = [row.directional_return_pct for row in selected]
    return {
        "evaluations": len(selected),
        "win_rate": round(sum(1 for value in returns if value > 0.0) / len(returns), 4)
        if returns
        else 0.0,
        "avg_directional_return_pct": round(sum(returns) / len(returns), 4) if returns else 0.0,
        "median_directional_return_pct": round(median(returns), 4) if returns else 0.0,
    }


def _table_a(rows: list[TriggerEvaluationRow]) -> list[dict[str, Any]]:
    slices: list[tuple[str, list[TriggerEvaluationRow]]] = [
        ("Gamma trend", [row for row in rows if row.gamma_regime == "trend"]),
        (
            "Gamma non-trend",
            [row for row in rows if row.gamma_available and row.gamma_regime != "trend"],
        ),
        ("Flow aligned", [row for row in rows if row.flow_aligned]),
        ("Flow misaligned/neutral", [row for row in rows if not row.flow_aligned]),
        (
            "Trend + aligned",
            [row for row in rows if row.gamma_regime == "trend" and row.flow_aligned],
        ),
        (
            "Trend + misaligned",
            [row for row in rows if row.gamma_regime == "trend" and not row.flow_aligned],
        ),
    ]
    for bucket in ("0.00-0.10%", "0.10-0.25%", "0.25-0.50%", ">0.50%"):
        slices.append(
            (f"Distance {bucket}", [row for row in rows if row.zone_distance_bucket == bucket])
        )
    for bucket in ("near", "far"):
        slices.append(
            (f"Flip-distance {bucket}", [row for row in rows if row.flip_distance_bucket == bucket])
        )
        slices.append(
            (f"Wall-distance {bucket}", [row for row in rows if row.wall_distance_bucket == bucket])
        )

    out: list[dict[str, Any]] = []
    for label, subset in slices:
        returns = [row.directional_return_pct for row in subset]
        out.append(
            {
                "slice_key": label,
                "n_evaluations": len(subset),
                "n_baseline_pass": sum(1 for row in subset if row.passes_baseline),
                "win_rate": round(sum(1 for value in returns if value > 0.0) / len(returns), 4)
                if returns
                else 0.0,
                "avg_move_pct": round(sum(returns) / len(returns), 4) if returns else 0.0,
                "median_move_pct": round(median(returns), 4) if returns else 0.0,
            }
        )
    return out


def export_trigger_evaluations(
    *,
    symbols: tuple[str, ...],
    snapshot_dir: Path,
    hold_days: int,
    max_distance_pct: float,
) -> dict[str, Any]:
    requested = {symbol.upper() for symbol in symbols}
    snapshot_files = sorted(snapshot_dir.glob("session_snapshot_*.json"))
    snapshots_by_day: dict[date, dict[str, SessionPositioningSnapshot]] = {}
    for path in snapshot_files:
        loaded = _load_snapshot_file(path)
        filtered = {symbol: snap for symbol, snap in loaded.items() if symbol in requested}
        if not filtered:
            continue
        payload = json.loads(path.read_text(encoding="utf-8"))
        generated_at = datetime.fromisoformat(
            str(payload.get("generated_at")).replace("Z", "+00:00")
        )
        snapshots_by_day[generated_at.astimezone(ET).date()] = filtered

    gamma_by_day = _load_gamma_snapshots(snapshot_dir)
    underlying_frames = _load_underlying_frames(sorted(requested | {"SPY", "VIX"}))
    vix_frame = underlying_frames.get("VIX")
    spy_frame = underlying_frames.get("SPY")

    rows: list[TriggerEvaluationRow] = []
    diagnostics: dict[str, Any] = {
        "snapshot_days": sorted(day.isoformat() for day in snapshots_by_day),
        "gamma_days": sorted(day.isoformat() for day in gamma_by_day),
        "missing_prices": [],
    }

    for snapshot_day, snapshot_map in snapshots_by_day.items():
        for symbol, snapshot in snapshot_map.items():
            frame = underlying_frames.get(symbol)
            if frame is None:
                diagnostics["missing_prices"].append(
                    {
                        "symbol": symbol,
                        "snapshot_day": snapshot_day.isoformat(),
                        "reason": "missing_underlying_frame",
                    }
                )
                continue
            trade_day = _trade_day_from_snapshot(snapshot)
            entry_row = _lookup_price(frame, trade_day)
            if entry_row is None:
                diagnostics["missing_prices"].append(
                    {
                        "symbol": symbol,
                        "snapshot_day": snapshot_day.isoformat(),
                        "trade_day": trade_day.isoformat(),
                        "reason": "missing_entry_day_price",
                    }
                )
                continue
            exit_day = _select_exit_date(frame, trade_day, hold_days)
            if exit_day is None:
                diagnostics["missing_prices"].append(
                    {
                        "symbol": symbol,
                        "snapshot_day": snapshot_day.isoformat(),
                        "trade_day": trade_day.isoformat(),
                        "reason": "missing_exit_day_price",
                    }
                )
                continue
            exit_row = _lookup_price(frame, exit_day)
            if exit_row is None:
                diagnostics["missing_prices"].append(
                    {
                        "symbol": symbol,
                        "snapshot_day": snapshot_day.isoformat(),
                        "exit_day": exit_day.isoformat(),
                        "reason": "missing_exit_day_price",
                    }
                )
                continue

            overlay = _build_market_overlay_state(
                trade_date=trade_day,
                vix_frame=vix_frame,
                spy_frame=spy_frame,
            )
            gamma = (gamma_by_day.get(trade_day) or {}).get(symbol)
            entry_price = float(entry_row["close"])
            exit_price = float(exit_row["close"])
            rows.append(
                _make_row(
                    symbol=symbol,
                    snapshot_day=snapshot_day,
                    snapshot=snapshot,
                    gamma=gamma,
                    overlay=overlay,
                    direction="up",
                    option_type="call",
                    entry_price=entry_price,
                    exit_date=exit_day,
                    exit_price=exit_price,
                    max_distance_pct=max_distance_pct,
                )
            )
            rows.append(
                _make_row(
                    symbol=symbol,
                    snapshot_day=snapshot_day,
                    snapshot=snapshot,
                    gamma=gamma,
                    overlay=overlay,
                    direction="down",
                    option_type="put",
                    entry_price=entry_price,
                    exit_date=exit_day,
                    exit_price=exit_price,
                    max_distance_pct=max_distance_pct,
                )
            )

    return {
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "symbols": sorted(requested),
        "hold_days": hold_days,
        "max_distance_pct": max_distance_pct,
        "notes": {
            "export_type": "trigger_evaluation_rows",
            "timing_note": "Daily-bar structure export. It does not yet include intraday momentum, intraday volume confirmation, or regime drift series.",
            "pricing_note": "Underlying-only forward move export. No options pricing, no sizing, no execution slippage.",
        },
        "diagnostics": diagnostics,
        "summary": {
            "rows": len(rows),
            "baseline": _pass_summary(rows, "passes_baseline"),
            "no_gamma_gate": _pass_summary(rows, "passes_no_gamma_gate"),
            "no_flow_gate": _pass_summary(rows, "passes_no_flow_gate"),
            "no_distance_gate": _pass_summary(rows, "passes_no_distance_gate"),
            "by_symbol": _group_summary(rows, "symbol"),
            "by_direction": _group_summary(rows, "direction"),
            "by_gamma_regime": _group_summary(rows, "gamma_regime"),
            "by_snapshot_state": _group_summary(rows, "snapshot_state"),
            "by_flow_alignment": _group_summary(rows, "flow_aligned"),
            "by_zone_distance_bucket": _group_summary(rows, "zone_distance_bucket"),
            "by_flip_distance_bucket": _group_summary(rows, "flip_distance_bucket"),
            "by_wall_distance_bucket": _group_summary(rows, "wall_distance_bucket"),
            "by_vix_bucket": _group_summary(rows, "vix_bucket"),
            "table_a": _table_a(rows),
        },
        "rows": [asdict(row) for row in rows],
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Export research-only index-reaction trigger evaluation rows from saved snapshots."
    )
    parser.add_argument("--symbols", nargs="+", default=["SPY", "QQQ"])
    parser.add_argument(
        "--snapshot-dir",
        default=str(ROOT / "data" / "research" / "index_reaction"),
        help="Directory containing session snapshot artifacts.",
    )
    parser.add_argument("--hold-days", type=int, default=2)
    parser.add_argument(
        "--max-distance-pct",
        type=float,
        default=float(settings.index_reaction.breakout_max_distance_pct),
    )
    args = parser.parse_args()

    payload = export_trigger_evaluations(
        symbols=tuple(symbol.upper() for symbol in args.symbols),
        snapshot_dir=Path(args.snapshot_dir),
        hold_days=max(args.hold_days, 1),
        max_distance_pct=max(args.max_distance_pct, 0.0),
    )
    print(json.dumps(payload, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
