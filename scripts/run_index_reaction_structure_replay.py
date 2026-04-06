from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from statistics import median
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config.settings import settings
from engines.index_reaction.models import GammaRegimeSnapshot, PriceZone, SessionPositioningSnapshot

ET = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class MarketOverlayState:
    trade_date: date
    vix_close: float | None
    vix_percentile: float | None
    vix_bucket: str
    realized_vol_ratio: float | None
    realized_vol_state: str


@dataclass(frozen=True)
class StructureReplayCandidate:
    symbol: str
    trade_date: date
    snapshot_created_at: str
    direction: str
    option_type: str
    snapshot_state: str
    flow_aligned: bool
    gex_sign: str | None
    gamma_regime: str | None
    reference_level: float
    entry_price: float
    zone_distance_pct: float
    support_zone_count: int
    resistance_zone_count: int
    snapshot_confidence: float
    pressure_score: float
    market_tide_bias: str
    expiration_profile: dict[str, int]
    flow_source_mode: str
    vix_bucket: str
    vix_percentile: float | None
    realized_vol_ratio: float | None
    realized_vol_state: str


@dataclass(frozen=True)
class StructureReplayTrade:
    symbol: str
    trade_date: str
    exit_date: str
    direction: str
    option_type: str
    flow_aligned: bool
    gamma_regime: str | None
    gex_sign: str | None
    entry_price: float
    exit_price: float
    directional_return_pct: float
    win: bool
    zone_distance_pct: float
    snapshot_state: str
    market_tide_bias: str
    distance_bucket: str
    flow_source_mode: str
    vix_bucket: str
    vix_percentile: float | None
    realized_vol_ratio: float | None
    realized_vol_state: str


def _parse_iso(value: str) -> datetime:
    text = str(value).strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _load_snapshot_file(path: Path) -> dict[str, SessionPositioningSnapshot]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    snapshots_payload = payload.get("snapshots") or {}
    loaded: dict[str, SessionPositioningSnapshot] = {}
    for symbol, row in snapshots_payload.items():
        if not isinstance(row, dict):
            continue
        loaded[str(symbol).upper()] = SessionPositioningSnapshot(
            symbol=str(row.get("symbol") or symbol).upper(),
            created_at=_parse_iso(str(row.get("created_at"))),
            valid_until=_parse_iso(str(row.get("valid_until"))),
            state=str(row.get("state") or "neutral"),
            confidence=float(row.get("confidence") or 0.0),
            pressure_score=float(row.get("pressure_score") or 0.0),
            bullish_flow_score=float(row.get("bullish_flow_score") or 0.0),
            bearish_flow_score=float(row.get("bearish_flow_score") or 0.0),
            support_zones=tuple(_deserialize_zone(item) for item in row.get("support_zones") or []),
            resistance_zones=tuple(
                _deserialize_zone(item) for item in row.get("resistance_zones") or []
            ),
            market_tide_bias=str(row.get("market_tide_bias") or "unavailable"),
            expiration_profile={
                str(key): int(value)
                for key, value in dict(row.get("expiration_profile") or {}).items()
            },
            source_flow_count=int(row.get("source_flow_count") or 0),
            source_rows_considered=int(row.get("source_rows_considered") or 0),
            invalid_strike_flow_count=int(row.get("invalid_strike_flow_count") or 0),
            low_score_flow_count=int(row.get("low_score_flow_count") or 0),
            actionable_flow_count=int(row.get("actionable_flow_count") or 0),
            bullish_flow_count=int(row.get("bullish_flow_count") or 0),
            bearish_flow_count=int(row.get("bearish_flow_count") or 0),
            mixed_flow_count=int(row.get("mixed_flow_count") or 0),
            context_only_flow_count=int(row.get("context_only_flow_count") or 0),
            likely_closing_flow_count=int(row.get("likely_closing_flow_count") or 0),
            directional_confidence_profile={
                str(key): int(value)
                for key, value in dict(row.get("directional_confidence_profile") or {}).items()
            },
            opening_confidence_profile={
                str(key): int(value)
                for key, value in dict(row.get("opening_confidence_profile") or {}).items()
            },
            usage_mode_profile={
                str(key): int(value)
                for key, value in dict(row.get("usage_mode_profile") or {}).items()
            },
            actionability_blocker_profile={
                str(key): int(value)
                for key, value in dict(row.get("actionability_blocker_profile") or {}).items()
            },
            invalidation_reason=str(row.get("invalidation_reason") or ""),
        )
    return loaded


def _deserialize_zone(row: dict[str, Any]) -> PriceZone:
    return PriceZone(
        level=float(row.get("level") or 0.0),
        strength=float(row.get("strength") or 0.0),
        score=float(row.get("score") or 0.0),
        hit_count=int(row.get("hit_count") or 0),
        kind=str(row.get("kind") or ""),
        dominant_bias=str(row.get("dominant_bias") or "mixed"),
    )


def _load_gamma_snapshot(path: Path) -> dict[date, dict[str, GammaRegimeSnapshot]]:
    if not path.exists():
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    snapshots_payload = payload.get("snapshots") or {}
    grouped: dict[date, dict[str, GammaRegimeSnapshot]] = defaultdict(dict)
    for symbol, row in snapshots_payload.items():
        if not isinstance(row, dict):
            continue
        as_of = _parse_iso(str(row.get("as_of")))
        et_day = as_of.astimezone(ET).date()
        grouped[et_day][str(symbol).upper()] = GammaRegimeSnapshot(
            symbol=str(row.get("symbol") or symbol).upper(),
            as_of=as_of,
            flip_level=float(row.get("flip_level") or 0.0),
            price=float(row.get("price") or 0.0),
            distance_from_flip_pct=float(row.get("distance_from_flip_pct") or 0.0),
            gex_sign=str(row.get("gex_sign") or "unknown"),
            gex_magnitude=float(row.get("gex_magnitude") or 0.0),
            nearest_wall=float(row["nearest_wall"])
            if row.get("nearest_wall") is not None
            else None,
            nearest_wall_distance_pct=(
                float(row["nearest_wall_distance_pct"])
                if row.get("nearest_wall_distance_pct") is not None
                else None
            ),
            regime=str(row.get("regime") or "unavailable"),
            confidence=float(row.get("confidence") or 0.0),
            provider=str(row.get("provider") or payload.get("provider") or "none"),
        )
    return grouped


def _load_gamma_snapshots(snapshot_dir: Path) -> dict[date, dict[str, GammaRegimeSnapshot]]:
    grouped: dict[date, dict[str, GammaRegimeSnapshot]] = {}
    dated_files = sorted(snapshot_dir.glob("gamma_snapshot_*.json"))
    for path in dated_files:
        for day, by_symbol in _load_gamma_snapshot(path).items():
            grouped.setdefault(day, {}).update(by_symbol)
    if grouped:
        return grouped
    return _load_gamma_snapshot(snapshot_dir / "gamma_snapshot_active.json")


def _load_underlying_frames(symbols: list[str]) -> dict[str, pd.DataFrame]:
    frames: dict[str, pd.DataFrame] = {}
    for symbol in symbols:
        path = ROOT / "data" / symbol.lower() / "underlying.parquet"
        if not path.exists():
            continue
        frame = pd.read_parquet(path, columns=["date", "open", "high", "low", "close"])
        frame["date"] = pd.to_datetime(frame["date"]).dt.date
        frames[symbol.upper()] = frame.sort_values("date").reset_index(drop=True)
    return frames


def _history_until(frame: pd.DataFrame, target_date: date) -> pd.DataFrame:
    return frame[frame["date"] <= target_date].sort_values("date").reset_index(drop=True)


def _flow_source_mode(snapshot: SessionPositioningSnapshot) -> str:
    if snapshot.source_flow_count > 0:
        return "flow_backed"
    if snapshot.support_zones or snapshot.resistance_zones:
        return "fallback_only"
    return "no_structure"


def _compute_vix_percentile(
    vix_frame: pd.DataFrame, trade_date: date
) -> tuple[float | None, float | None]:
    history = _history_until(vix_frame, trade_date)
    if history.empty:
        return None, None
    current_vix = float(history.iloc[-1]["close"])
    if len(history) < 20:
        return current_vix, None
    window = history.tail(min(len(history), 252))
    closes = window["close"].astype(float).tolist()
    percentile = sum(1 for value in closes if value <= current_vix) / len(closes) * 100.0
    return current_vix, round(percentile, 4)


def _resolve_vix_bucket(*, vix_close: float | None, vix_percentile: float | None) -> str:
    if vix_close is None:
        return "UNKNOWN"
    cfg = settings.regime
    if vix_close >= cfg.vix_extreme_crisis_threshold:
        return "EXTREME_CRISIS"
    if vix_close >= cfg.vix_crisis_threshold or (
        vix_percentile is not None and vix_percentile >= cfg.vix_crisis_percentile
    ):
        return "CRISIS"
    if vix_close >= cfg.vix_elevated_threshold or (
        vix_percentile is not None and vix_percentile >= cfg.vix_high_vol_percentile
    ):
        return "HIGH_VOL"
    if vix_close <= cfg.vix_calm_threshold or (
        vix_percentile is not None and vix_percentile <= cfg.vix_low_vol_percentile
    ):
        return "LOW_VOL"
    return "NORMAL"


def _compute_realized_vol_ratio(spy_frame: pd.DataFrame, trade_date: date) -> float | None:
    history = _history_until(spy_frame, trade_date)
    if len(history) < 31:
        return None
    closes = history["close"].astype(float)
    log_returns = np.log(closes / closes.shift(1))
    recent = log_returns.tail(5).dropna()
    baseline = log_returns.tail(30).dropna()
    if len(recent) < 4 or len(baseline) < 20:
        return None
    recent_vol = float(recent.std(ddof=0) * (252**0.5))
    baseline_vol = float(baseline.std(ddof=0) * (252**0.5))
    if baseline_vol <= 0:
        return None
    return round(recent_vol / baseline_vol, 4)


def _resolve_realized_vol_state(realized_vol_ratio: float | None) -> str:
    if realized_vol_ratio is None:
        return "unknown"
    if realized_vol_ratio >= settings.regime.realized_vol_high_ratio:
        return "expanded"
    return "normal"


def _build_market_overlay_state(
    *,
    trade_date: date,
    vix_frame: pd.DataFrame | None,
    spy_frame: pd.DataFrame | None,
) -> MarketOverlayState:
    vix_close = None
    vix_percentile = None
    if vix_frame is not None:
        vix_close, vix_percentile = _compute_vix_percentile(vix_frame, trade_date)
    realized_vol_ratio = (
        _compute_realized_vol_ratio(spy_frame, trade_date) if spy_frame is not None else None
    )
    return MarketOverlayState(
        trade_date=trade_date,
        vix_close=vix_close,
        vix_percentile=vix_percentile,
        vix_bucket=_resolve_vix_bucket(vix_close=vix_close, vix_percentile=vix_percentile),
        realized_vol_ratio=realized_vol_ratio,
        realized_vol_state=_resolve_realized_vol_state(realized_vol_ratio),
    )


def _trade_day_from_snapshot(snapshot: SessionPositioningSnapshot) -> date:
    return snapshot.created_at.astimezone(ET).date()


def _lookup_price(frame: pd.DataFrame, target_date: date) -> dict[str, float] | None:
    row = frame[frame["date"] == target_date].tail(1)
    if row.empty:
        return None
    last = row.iloc[-1]
    return {
        "open": float(last["open"]),
        "high": float(last["high"]),
        "low": float(last["low"]),
        "close": float(last["close"]),
    }


def _select_exit_date(frame: pd.DataFrame, trade_date: date, hold_days: int) -> date | None:
    target = trade_date + timedelta(days=hold_days)
    future = [value for value in frame["date"].tolist() if value > trade_date]
    if not future:
        return None
    on_or_after = [value for value in future if value >= target]
    return on_or_after[0] if on_or_after else future[-1]


def _pick_zone(zones: tuple[PriceZone, ...], price: float, direction: str) -> PriceZone | None:
    if not zones:
        return None
    if direction == "up":
        valid = [zone for zone in zones if zone.level >= price]
        return (
            min(valid, key=lambda zone: zone.level)
            if valid
            else min(zones, key=lambda zone: abs(zone.level - price))
        )
    valid = [zone for zone in zones if zone.level <= price]
    return (
        max(valid, key=lambda zone: zone.level)
        if valid
        else min(zones, key=lambda zone: abs(zone.level - price))
    )


def _zone_distance_pct(price: float, zone_level: float, direction: str) -> float:
    if zone_level <= 0:
        return float("inf")
    if direction == "up":
        return abs(max(price - zone_level, 0.0) / zone_level)
    return abs(max(zone_level - price, 0.0) / zone_level)


def _flow_alignment(snapshot: SessionPositioningSnapshot, direction: str) -> bool:
    if direction == "up":
        return snapshot.state in {"bullish_pressure", "compression"}
    return snapshot.state in {"bearish_pressure", "compression"}


def _directional_return_pct(entry_price: float, exit_price: float, direction: str) -> float:
    raw = ((exit_price - entry_price) / entry_price) * 100.0 if entry_price > 0 else 0.0
    return round(raw if direction == "up" else -raw, 4)


def _distance_bucket(distance_pct: float) -> str:
    if distance_pct <= 0.0025:
        return "0.00-0.25%"
    if distance_pct <= 0.005:
        return "0.25-0.50%"
    if distance_pct <= 0.01:
        return "0.50-1.00%"
    return ">1.00%"


def _candidate_from_snapshot(
    *,
    symbol: str,
    snapshot: SessionPositioningSnapshot,
    trade_day: date,
    price_row: dict[str, float],
    gamma: GammaRegimeSnapshot | None,
    max_distance_pct: float,
    overlay: MarketOverlayState,
) -> list[StructureReplayCandidate]:
    price = float(price_row["close"])
    candidates: list[StructureReplayCandidate] = []
    for direction, zones, option_type in (
        ("up", snapshot.resistance_zones, "call"),
        ("down", snapshot.support_zones, "put"),
    ):
        zone = _pick_zone(zones, price, direction)
        if zone is None:
            continue
        distance_pct = _zone_distance_pct(price, zone.level, direction)
        if distance_pct > max_distance_pct:
            continue
        candidates.append(
            StructureReplayCandidate(
                symbol=symbol,
                trade_date=trade_day,
                snapshot_created_at=snapshot.created_at.isoformat(),
                direction=direction,
                option_type=option_type,
                snapshot_state=snapshot.state,
                flow_aligned=_flow_alignment(snapshot, direction),
                gex_sign=gamma.gex_sign if gamma is not None else None,
                gamma_regime=gamma.regime if gamma is not None else None,
                reference_level=zone.level,
                entry_price=price,
                zone_distance_pct=round(distance_pct, 6),
                support_zone_count=len(snapshot.support_zones),
                resistance_zone_count=len(snapshot.resistance_zones),
                snapshot_confidence=snapshot.confidence,
                pressure_score=snapshot.pressure_score,
                market_tide_bias=snapshot.market_tide_bias,
                expiration_profile=snapshot.expiration_profile,
                flow_source_mode=_flow_source_mode(snapshot),
                vix_bucket=overlay.vix_bucket,
                vix_percentile=overlay.vix_percentile,
                realized_vol_ratio=overlay.realized_vol_ratio,
                realized_vol_state=overlay.realized_vol_state,
            )
        )
    return candidates


def _replay_candidate(
    candidate: StructureReplayCandidate,
    *,
    exit_date: date,
    exit_price: float,
) -> StructureReplayTrade:
    directional_return = _directional_return_pct(
        candidate.entry_price,
        exit_price,
        candidate.direction,
    )
    return StructureReplayTrade(
        symbol=candidate.symbol,
        trade_date=candidate.trade_date.isoformat(),
        exit_date=exit_date.isoformat(),
        direction=candidate.direction,
        option_type=candidate.option_type,
        flow_aligned=candidate.flow_aligned,
        gamma_regime=candidate.gamma_regime,
        gex_sign=candidate.gex_sign,
        entry_price=round(candidate.entry_price, 4),
        exit_price=round(exit_price, 4),
        directional_return_pct=directional_return,
        win=directional_return > 0.0,
        zone_distance_pct=round(candidate.zone_distance_pct * 100.0, 4),
        snapshot_state=candidate.snapshot_state,
        market_tide_bias=candidate.market_tide_bias,
        distance_bucket=_distance_bucket(candidate.zone_distance_pct),
        flow_source_mode=candidate.flow_source_mode,
        vix_bucket=candidate.vix_bucket,
        vix_percentile=candidate.vix_percentile,
        realized_vol_ratio=candidate.realized_vol_ratio,
        realized_vol_state=candidate.realized_vol_state,
    )


def _summary(rows: list[StructureReplayTrade]) -> dict[str, Any]:
    returns = [row.directional_return_pct for row in rows]
    return {
        "trades": len(rows),
        "win_rate": round(sum(1 for value in returns if value > 0.0) / len(returns), 4)
        if returns
        else 0.0,
        "avg_directional_return_pct": round(sum(returns) / len(returns), 4) if returns else 0.0,
        "median_directional_return_pct": round(median(returns), 4) if returns else 0.0,
        "by_symbol": _group_summary(rows, "symbol"),
        "by_direction": _group_summary(rows, "direction"),
        "by_state": _group_summary(rows, "snapshot_state"),
        "by_vix_bucket": _group_summary(rows, "vix_bucket"),
        "by_flow_source_mode": _group_summary(rows, "flow_source_mode"),
        "by_realized_vol_state": _group_summary(rows, "realized_vol_state"),
    }


def _group_summary(rows: list[StructureReplayTrade], key: str) -> dict[str, Any]:
    grouped: dict[str, list[StructureReplayTrade]] = defaultdict(list)
    for row in rows:
        grouped[str(getattr(row, key))].append(row)
    out: dict[str, Any] = {}
    for group_key, subset in sorted(grouped.items()):
        returns = [item.directional_return_pct for item in subset]
        out[group_key] = {
            "trades": len(subset),
            "win_rate": round(sum(1 for value in returns if value > 0.0) / len(returns), 4)
            if returns
            else 0.0,
            "avg_directional_return_pct": round(sum(returns) / len(returns), 4) if returns else 0.0,
        }
    return out


def _edge_slices(rows: list[StructureReplayTrade], top_n: int = 10) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str, str, str, str, str], list[StructureReplayTrade]] = defaultdict(
        list
    )
    for row in rows:
        key = (
            row.gex_sign or "unknown",
            "flow_aligned" if row.flow_aligned else "flow_unaligned",
            row.direction,
            row.distance_bucket,
            row.vix_bucket,
            row.flow_source_mode,
        )
        grouped[key].append(row)

    ranked: list[dict[str, Any]] = []
    for key, subset in grouped.items():
        returns = [item.directional_return_pct for item in subset]
        trades = len(subset)
        ranked.append(
            {
                "gex_sign": key[0],
                "flow_alignment": key[1],
                "direction": key[2],
                "distance_bucket": key[3],
                "vix_bucket": key[4],
                "flow_source_mode": key[5],
                "trades": trades,
                "win_rate": round(sum(1 for value in returns if value > 0.0) / trades, 4)
                if trades
                else 0.0,
                "avg_directional_return_pct": round(sum(returns) / trades, 4) if trades else 0.0,
            }
        )
    ranked.sort(
        key=lambda item: (item["win_rate"], item["avg_directional_return_pct"], item["trades"]),
        reverse=True,
    )
    return ranked[:top_n]


def _run_matrix(
    *,
    snapshots_by_day: dict[date, dict[str, SessionPositioningSnapshot]],
    gamma_by_day: dict[date, dict[str, GammaRegimeSnapshot]],
    underlying_frames: dict[str, pd.DataFrame],
    hold_days: int,
    max_distance_pct: float,
) -> dict[str, Any]:
    matrix_rows: dict[str, list[StructureReplayTrade]] = {
        "gamma_on_flow_on": [],
        "gamma_on_flow_off": [],
        "gamma_off_flow_on": [],
        "gamma_off_flow_off": [],
    }
    diagnostics = {
        "snapshot_days": sorted(day.isoformat() for day in snapshots_by_day.keys()),
        "gamma_days": sorted(day.isoformat() for day in gamma_by_day.keys()),
        "missing_underlying_days": [],
        "candidate_counts": {key: 0 for key in matrix_rows},
    }
    overlay_inventory: dict[str, Any] = {
        "available_inputs": [
            "gamma_regime",
            "gex_sign",
            "snapshot_state",
            "flow_source_mode",
            "vix_bucket",
            "vix_percentile",
            "realized_vol_ratio",
            "realized_vol_state",
        ],
        "not_yet_wired": [
            "vvix_level",
            "skew_level",
            "put_call_ratio",
            "spy_options_iv_skew",
            "near_far_iv_term_slope",
            "explicit_spx_spxw_context_flag",
        ],
    }
    vix_frame = underlying_frames.get("VIX")
    spy_frame = underlying_frames.get("SPY")

    for snapshot_day, snapshot_map in snapshots_by_day.items():
        for symbol, snapshot in snapshot_map.items():
            frame = underlying_frames.get(symbol)
            if frame is None:
                diagnostics["missing_underlying_days"].append(
                    {
                        "symbol": symbol,
                        "snapshot_day": snapshot_day.isoformat(),
                        "reason": "missing_underlying_frame",
                    }
                )
                continue
            trade_day = _trade_day_from_snapshot(snapshot)
            price_row = _lookup_price(frame, trade_day)
            if price_row is None:
                diagnostics["missing_underlying_days"].append(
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
                diagnostics["missing_underlying_days"].append(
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
                diagnostics["missing_underlying_days"].append(
                    {
                        "symbol": symbol,
                        "snapshot_day": snapshot_day.isoformat(),
                        "exit_day": exit_day.isoformat(),
                        "reason": "missing_exit_day_price",
                    }
                )
                continue

            gamma = (gamma_by_day.get(trade_day) or {}).get(symbol)
            overlay = _build_market_overlay_state(
                trade_date=trade_day,
                vix_frame=vix_frame,
                spy_frame=spy_frame,
            )
            candidates = _candidate_from_snapshot(
                symbol=symbol,
                snapshot=snapshot,
                trade_day=trade_day,
                price_row=price_row,
                gamma=gamma,
                max_distance_pct=max_distance_pct,
                overlay=overlay,
            )
            for candidate in candidates:
                for gamma_on, flow_on, key in (
                    (True, True, "gamma_on_flow_on"),
                    (True, False, "gamma_on_flow_off"),
                    (False, True, "gamma_off_flow_on"),
                    (False, False, "gamma_off_flow_off"),
                ):
                    if gamma_on and (candidate.gamma_regime != "trend"):
                        continue
                    if flow_on and not candidate.flow_aligned:
                        continue
                    diagnostics["candidate_counts"][key] += 1
                    matrix_rows[key].append(
                        _replay_candidate(
                            candidate,
                            exit_date=exit_day,
                            exit_price=float(exit_row["close"]),
                        )
                    )

    return {
        "matrix": {
            key: {
                "summary": _summary(rows),
                "edge_slices": _edge_slices(rows),
            }
            for key, rows in matrix_rows.items()
        },
        "diagnostics": diagnostics,
        "overlay_inventory": overlay_inventory,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Replay the index-reaction engine as a structure-only underlying move harness."
    )
    parser.add_argument(
        "--symbols",
        nargs="+",
        default=["SPY", "QQQ"],
        help="Symbols to include.",
    )
    parser.add_argument(
        "--snapshot-dir",
        default=str(ROOT / "data" / "research" / "index_reaction"),
        help="Directory containing session snapshot artifacts.",
    )
    parser.add_argument(
        "--hold-days",
        type=int,
        default=2,
        help="Close-to-close hold horizon in trading days.",
    )
    parser.add_argument(
        "--max-distance-pct",
        type=float,
        default=float(settings.index_reaction.breakout_max_distance_pct),
        help="Maximum zone distance allowed to treat a snapshot as actionable.",
    )
    args = parser.parse_args()

    snapshot_dir = Path(args.snapshot_dir)
    snapshot_files = sorted(snapshot_dir.glob("session_snapshot_*.json"))
    snapshots_by_day: dict[date, dict[str, SessionPositioningSnapshot]] = {}
    requested = {symbol.upper() for symbol in args.symbols}
    for path in snapshot_files:
        loaded = _load_snapshot_file(path)
        filtered = {symbol: snap for symbol, snap in loaded.items() if symbol in requested}
        if not filtered:
            continue
        payload = json.loads(path.read_text(encoding="utf-8"))
        generated_at = _parse_iso(str(payload.get("generated_at")))
        snapshots_by_day[generated_at.astimezone(ET).date()] = filtered

    gamma_by_day = _load_gamma_snapshots(snapshot_dir)
    underlying_frames = _load_underlying_frames(sorted(requested | {"SPY", "VIX"}))
    payload = {
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "symbols": sorted(requested),
        "hold_days": args.hold_days,
        "max_distance_pct": args.max_distance_pct,
        "notes": {
            "replay_type": "structure_only_underlying_move",
            "pricing_note": "No options pricing, no sizing, no execution slippage. This is underlying-only directional replay.",
            "data_note": "Uses saved index session snapshots, optional file-backed gamma snapshot, and local daily underlying parquet data.",
            "historical_gamma_note": "Only dates with matching gamma snapshot artifacts can participate in gamma-on slices.",
            "timing_note": "This version is daily-bar based, not intraday-trigger exact.",
        },
        **_run_matrix(
            snapshots_by_day=snapshots_by_day,
            gamma_by_day=gamma_by_day,
            underlying_frames=underlying_frames,
            hold_days=max(args.hold_days, 1),
            max_distance_pct=max(args.max_distance_pct, 0.0),
        ),
    }
    print(json.dumps(payload, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
