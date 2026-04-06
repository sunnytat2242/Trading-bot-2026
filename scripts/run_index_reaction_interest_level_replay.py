from __future__ import annotations

import argparse
import json
import random
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from statistics import median
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config.settings import settings
from engines.index_reaction.models import GammaRegimeSnapshot
from engines.index_reaction.snapshot_builder import build_interest_levels
from scripts.run_index_reaction_structure_replay import (
    _load_gamma_snapshots,
    _load_underlying_frames,
)
from services.uw_parsers import row_timestamp
from strategy.macro_filter import _FOMC_DATES

ET = ZoneInfo("America/New_York")

_CPI_DATES_2026 = {
    date(2026, 1, 14),
    date(2026, 2, 11),
    date(2026, 3, 12),
    date(2026, 4, 10),
    date(2026, 5, 12),
    date(2026, 6, 11),
    date(2026, 7, 15),
    date(2026, 8, 12),
    date(2026, 9, 11),
    date(2026, 10, 15),
    date(2026, 11, 12),
    date(2026, 12, 10),
}

_JOBS_DATES_2026 = {
    date(2026, 1, 9),
    date(2026, 2, 6),
    date(2026, 3, 6),
    date(2026, 4, 3),
    date(2026, 5, 8),
    date(2026, 6, 5),
    date(2026, 7, 2),
    date(2026, 8, 7),
    date(2026, 9, 4),
    date(2026, 10, 2),
    date(2026, 11, 6),
    date(2026, 12, 4),
}


@dataclass(frozen=True)
class InterestReactionRow:
    level_type: str
    symbol: str
    trade_day: str
    level_price: float
    level_rank: int
    expiry_bucket: str
    source_mix: tuple[str, ...]
    importance_score: float
    spot_close: float
    distance_from_spot_pct: float | None
    recency_minutes: float | None
    off_hours_contribution: float
    spx_context_reinforcement: float
    catalyst_type: str
    catalyst_intensity: str
    gamma_regime: str
    gex_sign: str | None
    close_to_close_return_pct: float
    abs_close_to_close_return_pct: float
    next_day_range_pct: float
    closest_approach_pct: float
    close_distance_to_level_pct: float
    touch_level: bool
    cross_level: bool
    interaction_type: str


def _load_artifact_records(snapshot_directory: str) -> list[dict[str, Any]]:
    base = Path(snapshot_directory)
    archive_path = base / "uw_index_trade_alerts_archive.json"
    live_path = base / "uw_index_trade_alerts.json"
    primary = archive_path if archive_path.exists() else live_path
    if not primary.exists():
        return []
    payload = json.loads(primary.read_text(encoding="utf-8"))
    records = payload.get("records")
    return records if isinstance(records, list) else []


def _group_rows_by_day(records: list[dict[str, Any]]) -> dict[date, list[dict[str, Any]]]:
    grouped: dict[date, list[dict[str, Any]]] = defaultdict(list)
    for row in records:
        if not isinstance(row, dict):
            continue
        ts = row_timestamp(row)
        if ts is None:
            continue
        grouped[ts.astimezone(ET).date()].append(row)
    return grouped


def _lookup_row(frame: pd.DataFrame | None, target_day: date) -> dict[str, float] | None:
    if frame is None:
        return None
    row = frame[frame["date"] == target_day].tail(1)
    if row.empty:
        return None
    item = row.iloc[-1]
    return {
        "open": float(item["open"]),
        "high": float(item["high"]),
        "low": float(item["low"]),
        "close": float(item["close"]),
    }


def _select_exit_day(frame: pd.DataFrame | None, trade_day: date, hold_days: int) -> date | None:
    if frame is None:
        return None
    future = [value for value in frame["date"].tolist() if value > trade_day]
    if not future:
        return None
    target = trade_day + timedelta(days=hold_days)
    on_or_after = [value for value in future if value >= target]
    return on_or_after[0] if on_or_after else future[-1]


def _source_symbols(symbol: str) -> tuple[str, ...]:
    ordered = [symbol.upper()]
    if symbol.upper() == "SPY":
        for extra in settings.index_reaction.spy_context_symbols:
            candidate = str(extra or "").strip().upper()
            if candidate and candidate not in ordered:
                ordered.append(candidate)
    return tuple(ordered)


def _gamma_for_day(
    gamma_by_day: dict[date, dict[str, GammaRegimeSnapshot]],
    trade_day: date,
    symbol: str,
) -> GammaRegimeSnapshot | None:
    return (gamma_by_day.get(trade_day) or {}).get(symbol.upper())


def _close_to_close_return(entry_close: float, exit_close: float) -> float:
    if entry_close <= 0:
        return 0.0
    return round(((exit_close - entry_close) / entry_close) * 100.0, 4)


def _next_day_range_pct(entry_close: float, next_row: dict[str, float]) -> float:
    if entry_close <= 0:
        return 0.0
    return round(((next_row["high"] - next_row["low"]) / entry_close) * 100.0, 4)


def _touch_level(level_price: float, next_row: dict[str, float]) -> bool:
    return next_row["low"] <= level_price <= next_row["high"]


def _cross_level(entry_close: float, level_price: float, next_row: dict[str, float]) -> bool:
    if entry_close < level_price:
        return next_row["high"] >= level_price
    if entry_close > level_price:
        return next_row["low"] <= level_price
    return True


def _closest_approach_pct(
    entry_close: float, level_price: float, next_row: dict[str, float]
) -> float:
    if entry_close <= 0:
        return 0.0
    if _touch_level(level_price, next_row):
        return 0.0
    closest = min(abs(next_row["high"] - level_price), abs(next_row["low"] - level_price))
    return round((closest / entry_close) * 100.0, 4)


def _close_distance_to_level_pct(
    entry_close: float, level_price: float, exit_close: float
) -> float:
    if entry_close <= 0:
        return 0.0
    return round((abs(exit_close - level_price) / entry_close) * 100.0, 4)


def _classify_catalyst(trade_day: date) -> tuple[str, str]:
    if trade_day in _FOMC_DATES:
        return "FOMC", "high"
    if trade_day in _CPI_DATES_2026:
        return "CPI", "high"
    if trade_day in _JOBS_DATES_2026:
        return "JOBS", "high"
    return "none", "low"


def _interaction_type(entry_close: float, level_price: float, next_row: dict[str, float]) -> str:
    touched = _touch_level(level_price, next_row)
    if not touched:
        return "no_interaction"
    if entry_close <= level_price and next_row["close"] > level_price:
        return "break"
    if entry_close >= level_price and next_row["close"] < level_price:
        return "break"
    return "reject"


def _random_level(
    *,
    symbol: str,
    trade_day: date,
    spot_close: float,
    distance_pct: float | None,
    rng: random.Random,
) -> float:
    pct = (distance_pct or 0.25) / 100.0
    if pct <= 0:
        pct = 0.0025
    sign = rng.choice([-1.0, 1.0])
    jitter = 1.5 + rng.random()
    raw = spot_close * (1.0 + (sign * pct * jitter))
    if symbol.upper() == "SPY":
        return round(raw, 2)
    return round(raw, 2)


def _group_summary(rows: list[InterestReactionRow], key: str) -> dict[str, Any]:
    grouped: dict[str, list[InterestReactionRow]] = defaultdict(list)
    for row in rows:
        grouped[str(getattr(row, key))].append(row)
    out: dict[str, Any] = {}
    for group_key, subset in sorted(grouped.items()):
        returns = [item.close_to_close_return_pct for item in subset]
        abs_returns = [item.abs_close_to_close_return_pct for item in subset]
        ranges = [item.next_day_range_pct for item in subset]
        approaches = [item.closest_approach_pct for item in subset]
        close_distances = [item.close_distance_to_level_pct for item in subset]
        out[group_key] = {
            "rows": len(subset),
            "avg_close_to_close_return_pct": round(sum(returns) / len(returns), 4)
            if returns
            else 0.0,
            "avg_abs_close_to_close_return_pct": round(sum(abs_returns) / len(abs_returns), 4)
            if abs_returns
            else 0.0,
            "avg_next_day_range_pct": round(sum(ranges) / len(ranges), 4) if ranges else 0.0,
            "avg_closest_approach_pct": round(sum(approaches) / len(approaches), 4)
            if approaches
            else 0.0,
            "median_closest_approach_pct": round(median(approaches), 4) if approaches else 0.0,
            "avg_close_distance_to_level_pct": round(sum(close_distances) / len(close_distances), 4)
            if close_distances
            else 0.0,
            "touch_rate": round(sum(1 for item in subset if item.touch_level) / len(subset), 4)
            if subset
            else 0.0,
            "cross_rate": round(sum(1 for item in subset if item.cross_level) / len(subset), 4)
            if subset
            else 0.0,
            "break_rate": round(
                sum(1 for item in subset if item.interaction_type == "break") / len(subset), 4
            )
            if subset
            else 0.0,
            "reject_rate": round(
                sum(1 for item in subset if item.interaction_type == "reject") / len(subset), 4
            )
            if subset
            else 0.0,
        }
    return out


def _summary(
    level_rows: list[InterestReactionRow], random_rows: list[InterestReactionRow]
) -> dict[str, Any]:
    all_rows = level_rows + random_rows
    return {
        "levels": _group_summary(level_rows, "symbol"),
        "random_controls": _group_summary(random_rows, "symbol"),
        "by_level_type": _group_summary(all_rows, "level_type"),
        "by_gamma_regime": _group_summary(level_rows, "gamma_regime"),
        "by_gex_sign": _group_summary(level_rows, "gex_sign"),
        "by_expiry_bucket": _group_summary(level_rows, "expiry_bucket"),
        "by_catalyst_type": _group_summary(level_rows, "catalyst_type"),
        "by_catalyst_intensity": _group_summary(level_rows, "catalyst_intensity"),
        "by_interaction_type": _group_summary(level_rows, "interaction_type"),
        "comparison": {
            "level_rows": len(level_rows),
            "random_rows": len(random_rows),
            "avg_abs_return_lift_pct": round(
                (
                    (
                        sum(item.abs_close_to_close_return_pct for item in level_rows)
                        / len(level_rows)
                    )
                    - (
                        sum(item.abs_close_to_close_return_pct for item in random_rows)
                        / len(random_rows)
                    )
                ),
                4,
            )
            if level_rows and random_rows
            else 0.0,
            "avg_range_lift_pct": round(
                (
                    (sum(item.next_day_range_pct for item in level_rows) / len(level_rows))
                    - (sum(item.next_day_range_pct for item in random_rows) / len(random_rows))
                ),
                4,
            )
            if level_rows and random_rows
            else 0.0,
            "touch_rate_lift": round(
                (
                    (sum(1 for item in level_rows if item.touch_level) / len(level_rows))
                    - (sum(1 for item in random_rows if item.touch_level) / len(random_rows))
                ),
                4,
            )
            if level_rows and random_rows
            else 0.0,
            "closest_approach_lift_pct": round(
                (
                    (sum(item.closest_approach_pct for item in random_rows) / len(random_rows))
                    - (sum(item.closest_approach_pct for item in level_rows) / len(level_rows))
                ),
                4,
            )
            if level_rows and random_rows
            else 0.0,
        },
    }


def run_interest_level_replay(
    *,
    symbols: tuple[str, ...],
    lookback_days: int,
    top_n: int,
    hold_days: int,
    seed: int,
) -> dict[str, Any]:
    records = _load_artifact_records(settings.index_reaction.snapshot_directory)
    grouped_by_day = _group_rows_by_day(records)
    available_days = sorted(grouped_by_day)
    selected_days = available_days[-lookback_days:] if lookback_days > 0 else available_days
    gamma_by_day = _load_gamma_snapshots(Path(settings.index_reaction.snapshot_directory))
    underlying_frames = _load_underlying_frames(sorted(set(symbols) | {"SPY", "QQQ"}))
    rng = random.Random(seed)
    level_rows: list[InterestReactionRow] = []
    random_rows: list[InterestReactionRow] = []
    diagnostics = {"skipped": []}

    for trade_day in selected_days:
        snapshot_time = datetime.combine(trade_day, time(15, 55), tzinfo=ET).astimezone(UTC)
        day_rows = grouped_by_day.get(trade_day, [])
        catalyst_type, catalyst_intensity = _classify_catalyst(trade_day)
        for symbol in symbols:
            frame = underlying_frames.get(symbol.upper())
            entry_row = _lookup_row(frame, trade_day)
            if entry_row is None:
                diagnostics["skipped"].append(
                    {
                        "symbol": symbol,
                        "trade_day": trade_day.isoformat(),
                        "reason": "missing_entry_row",
                    }
                )
                continue
            exit_day = _select_exit_day(frame, trade_day, hold_days)
            if exit_day is None:
                diagnostics["skipped"].append(
                    {
                        "symbol": symbol,
                        "trade_day": trade_day.isoformat(),
                        "reason": "missing_exit_day",
                    }
                )
                continue
            exit_row = _lookup_row(frame, exit_day)
            if exit_row is None:
                diagnostics["skipped"].append(
                    {
                        "symbol": symbol,
                        "trade_day": trade_day.isoformat(),
                        "reason": "missing_exit_row",
                    }
                )
                continue
            levels = build_interest_levels(
                symbol=symbol,
                flow_rows=day_rows,
                underlying_price=float(entry_row["close"]),
                as_of=snapshot_time,
                config=settings.index_reaction,
                source_symbols=_source_symbols(symbol),
                top_n=top_n,
            )
            gamma = _gamma_for_day(gamma_by_day, trade_day, symbol)
            for rank, level in enumerate(levels, start=1):
                level_rows.append(
                    InterestReactionRow(
                        level_type="interest",
                        symbol=symbol,
                        trade_day=trade_day.isoformat(),
                        level_price=level.level_price,
                        level_rank=rank,
                        expiry_bucket=level.expiry_bucket,
                        source_mix=level.source_mix,
                        importance_score=level.importance_score,
                        spot_close=round(float(entry_row["close"]), 4),
                        distance_from_spot_pct=level.distance_from_spot_pct,
                        recency_minutes=level.recency_minutes,
                        off_hours_contribution=level.off_hours_contribution,
                        spx_context_reinforcement=level.spx_context_reinforcement,
                        catalyst_type=catalyst_type,
                        catalyst_intensity=catalyst_intensity,
                        gamma_regime=gamma.regime if gamma is not None else "missing",
                        gex_sign=gamma.gex_sign if gamma is not None else None,
                        close_to_close_return_pct=_close_to_close_return(
                            float(entry_row["close"]), float(exit_row["close"])
                        ),
                        abs_close_to_close_return_pct=abs(
                            _close_to_close_return(
                                float(entry_row["close"]), float(exit_row["close"])
                            )
                        ),
                        next_day_range_pct=_next_day_range_pct(float(entry_row["close"]), exit_row),
                        closest_approach_pct=_closest_approach_pct(
                            float(entry_row["close"]), level.level_price, exit_row
                        ),
                        close_distance_to_level_pct=_close_distance_to_level_pct(
                            float(entry_row["close"]), level.level_price, float(exit_row["close"])
                        ),
                        touch_level=_touch_level(level.level_price, exit_row),
                        cross_level=_cross_level(
                            float(entry_row["close"]), level.level_price, exit_row
                        ),
                        interaction_type=_interaction_type(
                            float(entry_row["close"]), level.level_price, exit_row
                        ),
                    )
                )
                control_level = _random_level(
                    symbol=symbol,
                    trade_day=trade_day,
                    spot_close=float(entry_row["close"]),
                    distance_pct=level.distance_from_spot_pct,
                    rng=rng,
                )
                random_rows.append(
                    InterestReactionRow(
                        level_type="random_control",
                        symbol=symbol,
                        trade_day=trade_day.isoformat(),
                        level_price=control_level,
                        level_rank=rank,
                        expiry_bucket="control",
                        source_mix=(),
                        importance_score=0.0,
                        spot_close=round(float(entry_row["close"]), 4),
                        distance_from_spot_pct=level.distance_from_spot_pct,
                        recency_minutes=None,
                        off_hours_contribution=0.0,
                        spx_context_reinforcement=0.0,
                        catalyst_type=catalyst_type,
                        catalyst_intensity=catalyst_intensity,
                        gamma_regime=gamma.regime if gamma is not None else "missing",
                        gex_sign=gamma.gex_sign if gamma is not None else None,
                        close_to_close_return_pct=_close_to_close_return(
                            float(entry_row["close"]), float(exit_row["close"])
                        ),
                        abs_close_to_close_return_pct=abs(
                            _close_to_close_return(
                                float(entry_row["close"]), float(exit_row["close"])
                            )
                        ),
                        next_day_range_pct=_next_day_range_pct(float(entry_row["close"]), exit_row),
                        closest_approach_pct=_closest_approach_pct(
                            float(entry_row["close"]), control_level, exit_row
                        ),
                        close_distance_to_level_pct=_close_distance_to_level_pct(
                            float(entry_row["close"]), control_level, float(exit_row["close"])
                        ),
                        touch_level=_touch_level(control_level, exit_row),
                        cross_level=_cross_level(
                            float(entry_row["close"]), control_level, exit_row
                        ),
                        interaction_type=_interaction_type(
                            float(entry_row["close"]), control_level, exit_row
                        ),
                    )
                )

    return {
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "symbols": list(symbols),
        "days": [value.isoformat() for value in selected_days],
        "hold_days": hold_days,
        "top_n": top_n,
        "record_count": len(records),
        "notes": {
            "replay_type": "interest_level_vs_random_control",
            "pricing_note": "Daily-bar reaction study; this is not an intraday execution backtest.",
            "control_note": "Random controls reuse the same day/symbol and approximate the same distance-from-spot bucket as the corresponding interest level.",
        },
        "summary": _summary(level_rows, random_rows),
        "rows": {
            "interest": [asdict(row) for row in level_rows],
            "random_control": [asdict(row) for row in random_rows],
        },
        "diagnostics": diagnostics,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Replay archived index interest levels against daily price reactions and compare them to random control levels."
    )
    parser.add_argument("--symbols", nargs="+", default=["SPY", "QQQ"])
    parser.add_argument("--lookback-days", type=int, default=5)
    parser.add_argument("--top-n", type=int, default=5)
    parser.add_argument("--hold-days", type=int, default=1)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()

    payload = run_interest_level_replay(
        symbols=tuple(symbol.upper() for symbol in args.symbols),
        lookback_days=max(args.lookback_days, 1),
        top_n=max(args.top_n, 1),
        hold_days=max(args.hold_days, 1),
        seed=args.seed,
    )
    print(json.dumps(payload, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
