from __future__ import annotations

import argparse
import asyncio
import json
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
from engines.index_reaction.models import InterestLevel
from engines.index_reaction.snapshot_builder import build_interest_levels
from scripts.run_index_reaction_structure_replay import (
    _load_gamma_snapshots,
    _load_underlying_frames,
)
from services.unusual_whales_client import unusual_whales
from services.uw_alert_artifact import build_index_flow_record

ET = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class TradeSignal:
    signal_day: str
    entry_day: str
    entry_price: float
    direction: str
    level_price: float
    level_rank: int
    importance_score: float
    expiry_bucket: str
    source_mix: tuple[str, ...]
    gex_sign: str | None
    gamma_regime: str | None
    gamma_bucket: str


@dataclass(frozen=True)
class ComboTrade:
    strategy: str
    path_mode: str
    stop_pct: float
    target_pct: float
    max_hold_days: int
    signal_day: str
    entry_day: str
    exit_day: str
    direction: str
    level_price: float
    entry_price: float
    exit_price: float
    exit_reason: str
    pnl_pct: float
    win: bool
    gex_sign: str | None
    gamma_regime: str | None
    gamma_bucket: str


def _utc_start(day: date) -> datetime:
    return datetime.combine(day, time(0, 0), tzinfo=UTC)


def _utc_end(day: date) -> datetime:
    return datetime.combine(day + timedelta(days=1), time(0, 0), tzinfo=UTC)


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


def _source_symbols() -> tuple[str, ...]:
    ordered = ["SPY"]
    for extra in settings.index_reaction.spy_context_symbols:
        candidate = str(extra or "").strip().upper()
        if candidate and candidate not in ordered:
            ordered.append(candidate)
    return tuple(ordered)


def _next_trading_day(frame: pd.DataFrame, after_day: date) -> date | None:
    future = [value for value in frame["date"].tolist() if value > after_day]
    return future[0] if future else None


def _trading_days_from(frame: pd.DataFrame, start_day: date, max_days: int) -> list[date]:
    future = [value for value in frame["date"].tolist() if value >= start_day]
    return future[:max_days]


def _level_side(entry_open: float, level_price: float) -> str | None:
    if entry_open < level_price:
        return "resistance"
    if entry_open > level_price:
        return "support"
    return None


def _direction_for_strategy(strategy: str, side: str) -> str:
    if strategy == "reaction":
        return "short" if side == "resistance" else "long"
    if strategy == "breakout":
        return "long" if side == "resistance" else "short"
    raise ValueError(f"Unsupported strategy: {strategy}")


def _simulate_trade(
    *,
    direction: str,
    entry_price: float,
    rows: list[tuple[date, dict[str, float]]],
    stop_pct: float,
    target_pct: float,
    path_mode: str,
) -> tuple[date, float, str]:
    if direction not in {"long", "short"}:
        raise ValueError(f"Unsupported direction: {direction}")

    if direction == "long":
        stop_price = entry_price * (1.0 - stop_pct / 100.0)
        target_price = entry_price * (1.0 + target_pct / 100.0)
    else:
        stop_price = entry_price * (1.0 + stop_pct / 100.0)
        target_price = entry_price * (1.0 - target_pct / 100.0)

    for day, row in rows:
        if direction == "long":
            stop_hit = row["low"] <= stop_price
            target_hit = row["high"] >= target_price
        else:
            stop_hit = row["high"] >= stop_price
            target_hit = row["low"] <= target_price

        if stop_hit and target_hit:
            if path_mode == "optimistic":
                return day, target_price, "target_same_day"
            return day, stop_price, "stop_same_day"
        if target_hit:
            return day, target_price, "target"
        if stop_hit:
            return day, stop_price, "stop"

    final_day, final_row = rows[-1]
    return final_day, float(final_row["close"]), "time_exit"


def _pnl_pct(direction: str, entry_price: float, exit_price: float) -> float:
    if entry_price <= 0:
        return 0.0
    if direction == "long":
        return round(((exit_price - entry_price) / entry_price) * 100.0, 4)
    return round(((entry_price - exit_price) / entry_price) * 100.0, 4)


def _payoff_summary(
    trades: list[ComboTrade], *, starting_balance: float, trading_days: int
) -> dict[str, Any]:
    pnl_values = [trade.pnl_pct for trade in trades]
    winners = [value for value in pnl_values if value > 0]
    losers = [value for value in pnl_values if value < 0]
    gross_profit = round(sum(winners), 4)
    gross_loss = round(sum(losers), 4)
    avg_win = round(sum(winners) / len(winners), 4) if winners else 0.0
    avg_loss = round(sum(losers) / len(losers), 4) if losers else 0.0
    payoff_ratio = (
        round(avg_win / abs(avg_loss), 4) if winners and losers and avg_loss != 0 else None
    )
    profit_factor = (
        round(gross_profit / abs(gross_loss), 4) if winners and losers and gross_loss != 0 else None
    )
    balance = starting_balance
    peak = starting_balance
    max_drawdown_pct = 0.0
    for trade in trades:
        balance *= 1.0 + (trade.pnl_pct / 100.0)
        peak = max(peak, balance)
        if peak > 0:
            max_drawdown_pct = max(max_drawdown_pct, ((peak - balance) / peak) * 100.0)
    total_return_pct = ((balance / starting_balance) - 1.0) * 100.0 if starting_balance > 0 else 0.0
    monthlyized_return_pct = (
        ((balance / starting_balance) ** (21.0 / trading_days) - 1.0) * 100.0
        if starting_balance > 0 and balance > 0 and trading_days > 0
        else None
    )
    return {
        "trades": len(trades),
        "win_rate": round(len(winners) / len(trades), 4) if trades else 0.0,
        "avg_pnl_pct": round(sum(pnl_values) / len(pnl_values), 4) if pnl_values else 0.0,
        "median_pnl_pct": round(median(pnl_values), 4) if pnl_values else 0.0,
        "avg_win_pct": avg_win,
        "avg_loss_pct": avg_loss,
        "gross_profit_pct": gross_profit,
        "gross_loss_pct": gross_loss,
        "payoff_ratio": payoff_ratio,
        "profit_factor": profit_factor,
        "ending_balance": round(balance, 2),
        "total_return_pct": round(total_return_pct, 4),
        "monthlyized_return_pct": round(monthlyized_return_pct, 4)
        if monthlyized_return_pct is not None
        else None,
        "max_drawdown_pct": round(max_drawdown_pct, 4),
    }


def _gamma_bucket(gex_sign: str | None, gamma_regime: str | None) -> str:
    sign = (gex_sign or "missing").strip().lower() or "missing"
    regime = (gamma_regime or "missing").strip().lower() or "missing"
    return f"{sign}_{regime}"


async def _fetch_flow_rows(
    start_date: date, end_date: date, *, limit: int
) -> dict[date, list[dict[str, Any]]]:
    grouped: dict[date, list[dict[str, Any]]] = defaultdict(list)
    current = start_date
    source_symbols = _source_symbols()
    while current <= end_date:
        if current.weekday() >= 5:
            current += timedelta(days=1)
            continue
        for symbol in source_symbols:
            rows = await unusual_whales.get_flow_alerts(
                ticker=symbol,
                limit=limit,
                newer_than=_utc_start(current).isoformat().replace("+00:00", "Z"),
                older_than=_utc_end(current).isoformat().replace("+00:00", "Z"),
            )
            grouped[current].extend(
                build_index_flow_record(row) for row in rows if isinstance(row, dict)
            )
        current += timedelta(days=1)
    return grouped


async def run_simulation(
    *,
    start_date: date,
    end_date: date,
    top_n: int,
    limit: int,
    stop_pcts: tuple[float, ...],
    target_pcts: tuple[float, ...],
    hold_days_list: tuple[int, ...],
    path_modes: tuple[str, ...],
    starting_balance: float,
    min_trades: int,
) -> dict[str, Any]:
    grouped_rows = await _fetch_flow_rows(start_date, end_date, limit=limit)
    frames = _load_underlying_frames(["SPY"])
    frame = frames["SPY"]
    gamma_by_day = _load_gamma_snapshots(Path(settings.index_reaction.snapshot_directory))
    trading_days = len(
        [value for value in frame["date"].tolist() if start_date <= value <= end_date]
    )
    signals_by_day: dict[date, TradeSignal] = {}
    diagnostics: dict[str, Any] = {"skipped": []}

    for signal_day in sorted(grouped_rows):
        signal_row = _lookup_row(frame, signal_day)
        if signal_row is None:
            diagnostics["skipped"].append(
                {"signal_day": signal_day.isoformat(), "reason": "missing_signal_row"}
            )
            continue
        entry_day = _next_trading_day(frame, signal_day)
        if entry_day is None:
            diagnostics["skipped"].append(
                {"signal_day": signal_day.isoformat(), "reason": "missing_entry_day"}
            )
            continue
        entry_row = _lookup_row(frame, entry_day)
        if entry_row is None:
            diagnostics["skipped"].append(
                {"signal_day": signal_day.isoformat(), "reason": "missing_entry_row"}
            )
            continue
        snapshot_time = datetime.combine(signal_day, time(15, 55), tzinfo=ET).astimezone(UTC)
        levels = build_interest_levels(
            symbol="SPY",
            flow_rows=grouped_rows[signal_day],
            underlying_price=float(signal_row["close"]),
            as_of=snapshot_time,
            config=settings.index_reaction,
            source_symbols=_source_symbols(),
            top_n=top_n,
        )
        touched: list[tuple[InterestLevel, int]] = []
        for rank, level in enumerate(levels, start=1):
            if entry_row["low"] <= level.level_price <= entry_row["high"]:
                touched.append((level, rank))
        if not touched:
            diagnostics["skipped"].append(
                {"signal_day": signal_day.isoformat(), "reason": "no_touched_levels"}
            )
            continue
        touched.sort(
            key=lambda item: (
                item[0].importance_score,
                -(abs(item[0].distance_from_spot_pct or 0.0)),
            ),
            reverse=True,
        )
        level, rank = touched[0]
        side = _level_side(float(entry_row["open"]), level.level_price)
        if side is None:
            diagnostics["skipped"].append(
                {"signal_day": signal_day.isoformat(), "reason": "open_equals_level"}
            )
            continue
        gamma = (gamma_by_day.get(signal_day) or {}).get("SPY")
        gex_sign = gamma.gex_sign if gamma is not None else None
        gamma_regime = gamma.regime if gamma is not None else None
        signals_by_day[signal_day] = TradeSignal(
            signal_day=signal_day.isoformat(),
            entry_day=entry_day.isoformat(),
            entry_price=level.level_price,
            direction=side,
            level_price=level.level_price,
            level_rank=rank,
            importance_score=level.importance_score,
            expiry_bucket=level.expiry_bucket,
            source_mix=level.source_mix,
            gex_sign=gex_sign,
            gamma_regime=gamma_regime,
            gamma_bucket=_gamma_bucket(gex_sign, gamma_regime),
        )

    combo_results: list[dict[str, Any]] = []
    for strategy in ("reaction", "breakout"):
        for path_mode in path_modes:
            for stop_pct in stop_pcts:
                for target_pct in target_pcts:
                    for max_hold_days in hold_days_list:
                        trades: list[ComboTrade] = []
                        for _signal_day, signal in signals_by_day.items():
                            entry_day = date.fromisoformat(signal.entry_day)
                            row_days = _trading_days_from(frame, entry_day, max_hold_days)
                            if len(row_days) < max_hold_days:
                                continue
                            rows: list[tuple[date, dict[str, float]]] = []
                            for row_day in row_days:
                                row = _lookup_row(frame, row_day)
                                if row is None:
                                    rows = []
                                    break
                                rows.append((row_day, row))
                            if len(rows) < max_hold_days:
                                continue
                            trade_direction = _direction_for_strategy(strategy, signal.direction)
                            exit_day, exit_price, exit_reason = _simulate_trade(
                                direction=trade_direction,
                                entry_price=signal.entry_price,
                                rows=rows,
                                stop_pct=stop_pct,
                                target_pct=target_pct,
                                path_mode=path_mode,
                            )
                            pnl_pct = _pnl_pct(trade_direction, signal.entry_price, exit_price)
                            trades.append(
                                ComboTrade(
                                    strategy=strategy,
                                    path_mode=path_mode,
                                    stop_pct=stop_pct,
                                    target_pct=target_pct,
                                    max_hold_days=max_hold_days,
                                    signal_day=signal.signal_day,
                                    entry_day=signal.entry_day,
                                    exit_day=exit_day.isoformat(),
                                    direction=trade_direction,
                                    level_price=signal.level_price,
                                    entry_price=signal.entry_price,
                                    exit_price=round(exit_price, 4),
                                    exit_reason=exit_reason,
                                    pnl_pct=pnl_pct,
                                    win=pnl_pct > 0,
                                    gex_sign=signal.gex_sign,
                                    gamma_regime=signal.gamma_regime,
                                    gamma_bucket=signal.gamma_bucket,
                                )
                            )
                        if len(trades) < min_trades:
                            continue
                        summary = _payoff_summary(
                            trades,
                            starting_balance=starting_balance,
                            trading_days=trading_days,
                        )
                        combo_results.append(
                            {
                                "strategy": strategy,
                                "path_mode": path_mode,
                                "stop_pct": stop_pct,
                                "target_pct": target_pct,
                                "max_hold_days": max_hold_days,
                                "summary": summary,
                                "sample_trades": [asdict(trade) for trade in trades[:5]],
                            }
                        )

    await unusual_whales.close()

    combo_results.sort(
        key=lambda item: (
            item["summary"]["ending_balance"],
            item["summary"]["profit_factor"] or 0.0,
            item["summary"]["win_rate"],
        ),
        reverse=True,
    )
    grouped_best: dict[str, list[dict[str, Any]]] = {"reaction": [], "breakout": []}
    for item in combo_results:
        grouped_best[item["strategy"]].append(item)

    combo_details: list[tuple[dict[str, Any], list[ComboTrade]]] = []
    for strategy in ("reaction", "breakout"):
        for path_mode in path_modes:
            for stop_pct in stop_pcts:
                for target_pct in target_pcts:
                    for max_hold_days in hold_days_list:
                        trades: list[ComboTrade] = []
                        for _signal_day, signal in signals_by_day.items():
                            entry_day = date.fromisoformat(signal.entry_day)
                            row_days = _trading_days_from(frame, entry_day, max_hold_days)
                            if len(row_days) < max_hold_days:
                                continue
                            rows: list[tuple[date, dict[str, float]]] = []
                            for row_day in row_days:
                                row = _lookup_row(frame, row_day)
                                if row is None:
                                    rows = []
                                    break
                                rows.append((row_day, row))
                            if len(rows) < max_hold_days:
                                continue
                            trade_direction = _direction_for_strategy(strategy, signal.direction)
                            exit_day, exit_price, exit_reason = _simulate_trade(
                                direction=trade_direction,
                                entry_price=signal.entry_price,
                                rows=rows,
                                stop_pct=stop_pct,
                                target_pct=target_pct,
                                path_mode=path_mode,
                            )
                            pnl_pct = _pnl_pct(trade_direction, signal.entry_price, exit_price)
                            trades.append(
                                ComboTrade(
                                    strategy=strategy,
                                    path_mode=path_mode,
                                    stop_pct=stop_pct,
                                    target_pct=target_pct,
                                    max_hold_days=max_hold_days,
                                    signal_day=signal.signal_day,
                                    entry_day=signal.entry_day,
                                    exit_day=exit_day.isoformat(),
                                    direction=trade_direction,
                                    level_price=signal.level_price,
                                    entry_price=signal.entry_price,
                                    exit_price=round(exit_price, 4),
                                    exit_reason=exit_reason,
                                    pnl_pct=pnl_pct,
                                    win=pnl_pct > 0,
                                    gex_sign=signal.gex_sign,
                                    gamma_regime=signal.gamma_regime,
                                    gamma_bucket=signal.gamma_bucket,
                                )
                            )
                        if len(trades) < min_trades:
                            continue
                        combo_details.append(
                            (
                                {
                                    "strategy": strategy,
                                    "path_mode": path_mode,
                                    "stop_pct": stop_pct,
                                    "target_pct": target_pct,
                                    "max_hold_days": max_hold_days,
                                },
                                trades,
                            )
                        )

    best_by_gamma_bucket = {"reaction": {}, "breakout": {}}
    bucket_min_trades = max(3, min_trades // 2)
    for strategy in ("reaction", "breakout"):
        bucket_best: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for combo_meta, trades in combo_details:
            if combo_meta["strategy"] != strategy:
                continue
            trades_by_bucket: dict[str, list[ComboTrade]] = defaultdict(list)
            for trade in trades:
                trades_by_bucket[trade.gamma_bucket].append(trade)
            for bucket, bucket_trades in trades_by_bucket.items():
                if len(bucket_trades) < bucket_min_trades:
                    continue
                bucket_best[bucket].append(
                    {
                        **combo_meta,
                        "summary": _payoff_summary(
                            bucket_trades,
                            starting_balance=starting_balance,
                            trading_days=trading_days,
                        ),
                        "sample_trades": [asdict(trade) for trade in bucket_trades[:5]],
                    }
                )
        best_by_gamma_bucket[strategy] = {
            bucket: sorted(
                rows,
                key=lambda item: (
                    item["summary"]["ending_balance"],
                    item["summary"]["profit_factor"] or 0.0,
                    item["summary"]["win_rate"],
                ),
                reverse=True,
            )[:5]
            for bucket, rows in sorted(bucket_best.items())
        }

    signal_counts_by_gamma_bucket: dict[str, int] = defaultdict(int)
    for signal in signals_by_day.values():
        signal_counts_by_gamma_bucket[signal.gamma_bucket] += 1

    return {
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "symbol": "SPY",
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "top_n": top_n,
        "starting_balance": starting_balance,
        "notes": {
            "selection_rule": "At most one trade per signal day, using the highest-importance level touched on the next trading day.",
            "entry_rule": "Entry assumed at the touched level price.",
            "direction_rule": "If entry-day open starts below the level, treat it as resistance; above the level, treat it as support.",
            "path_note": "Daily OHLC proxy. If stop and target both hit the same day, path_mode decides which fills first.",
        },
        "best_reaction_combos": grouped_best["reaction"][:10],
        "best_breakout_combos": grouped_best["breakout"][:10],
        "best_by_gamma_bucket": best_by_gamma_bucket,
        "signal_count": len(signals_by_day),
        "signal_counts_by_gamma_bucket": dict(sorted(signal_counts_by_gamma_bucket.items())),
        "diagnostics": diagnostics,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Simulate SPY interest-level trade management combinations."
    )
    parser.add_argument("--start-date", required=True, help="YYYY-MM-DD")
    parser.add_argument("--end-date", required=True, help="YYYY-MM-DD")
    parser.add_argument("--top-n", type=int, default=5)
    parser.add_argument("--limit", type=int, default=200)
    parser.add_argument("--starting-balance", type=float, default=10000.0)
    parser.add_argument("--min-trades", type=int, default=8)
    args = parser.parse_args()

    payload = asyncio.run(
        run_simulation(
            start_date=date.fromisoformat(args.start_date),
            end_date=date.fromisoformat(args.end_date),
            top_n=max(args.top_n, 1),
            limit=max(1, min(args.limit, 200)),
            stop_pcts=(0.25, 0.4, 0.5, 0.75, 1.0),
            target_pcts=(0.25, 0.4, 0.5, 0.75, 1.0, 1.5),
            hold_days_list=(1, 2, 3),
            path_modes=("conservative", "optimistic"),
            starting_balance=max(args.starting_balance, 1.0),
            min_trades=max(args.min_trades, 1),
        )
    )
    print(json.dumps(payload, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
