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
from engines.index_reaction.snapshot_builder import build_interest_levels
from scripts.run_index_reaction_interest_level_replay import _interaction_type
from scripts.run_index_reaction_structure_replay import _load_underlying_frames
from services.unusual_whales_client import unusual_whales
from services.uw_alert_artifact import build_index_flow_record

ET = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class LevelTrade:
    strategy: str
    symbol: str
    trade_day: str
    exit_day: str
    hold_days: int
    level_price: float
    level_rank: int
    interaction_type: str
    direction: str
    entry_close: float
    exit_close: float
    pnl_pct: float
    win: bool
    importance_score: float
    expiry_bucket: str
    source_mix: tuple[str, ...]


def _utc_start(day: date) -> datetime:
    return datetime.combine(day, time(0, 0), tzinfo=UTC)


def _utc_end(day: date) -> datetime:
    return datetime.combine(day + timedelta(days=1), time(0, 0), tzinfo=UTC)


def _select_source_symbols(symbol: str) -> tuple[str, ...]:
    ordered = [symbol.upper()]
    if symbol.upper() == "SPY":
        for extra in settings.index_reaction.spy_context_symbols:
            candidate = str(extra or "").strip().upper()
            if candidate and candidate not in ordered:
                ordered.append(candidate)
    return tuple(ordered)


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


def _direction_and_pnl(
    *,
    strategy: str,
    entry_close: float,
    level_price: float,
    exit_close: float,
) -> tuple[str, float] | None:
    if level_price <= 0:
        return None

    if strategy == "reaction":
        if entry_close < level_price:
            return "short_reject", round(((level_price - exit_close) / level_price) * 100.0, 4)
        if entry_close > level_price:
            return "long_reject", round(((exit_close - level_price) / level_price) * 100.0, 4)
        return None

    if strategy == "breakout":
        if entry_close < level_price:
            return "long_break", round(((exit_close - level_price) / level_price) * 100.0, 4)
        if entry_close > level_price:
            return "short_break", round(((level_price - exit_close) / level_price) * 100.0, 4)
        return None

    raise ValueError(f"Unsupported strategy: {strategy}")


def _payoff_summary(trades: list[LevelTrade]) -> dict[str, Any]:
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
    }


async def _fetch_flow_rows(
    *,
    symbols: tuple[str, ...],
    start_date: date,
    end_date: date,
    limit: int,
) -> dict[date, list[dict[str, Any]]]:
    grouped: dict[date, list[dict[str, Any]]] = defaultdict(list)
    current = start_date
    while current <= end_date:
        for symbol in symbols:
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


async def evaluate_interest_level_payoff(
    *,
    symbols: tuple[str, ...],
    start_date: date,
    end_date: date,
    top_n: int,
    hold_days_list: tuple[int, ...],
    limit: int,
) -> dict[str, Any]:
    fetch_symbols: list[str] = []
    for symbol in symbols:
        for item in _select_source_symbols(symbol):
            if item not in fetch_symbols:
                fetch_symbols.append(item)

    grouped_rows = await _fetch_flow_rows(
        symbols=tuple(fetch_symbols),
        start_date=start_date,
        end_date=end_date,
        limit=limit,
    )
    frames = _load_underlying_frames(sorted(set(fetch_symbols) | set(symbols)))

    trades_by_strategy_and_hold: dict[str, dict[int, list[LevelTrade]]] = {
        "reaction": defaultdict(list),
        "breakout": defaultdict(list),
    }
    diagnostics: dict[str, Any] = {"skipped": []}

    trade_days = sorted(grouped_rows)
    for trade_day in trade_days:
        snapshot_time = datetime.combine(trade_day, time(15, 55), tzinfo=ET).astimezone(UTC)
        day_rows = grouped_rows.get(trade_day, [])
        for symbol in symbols:
            frame = frames.get(symbol.upper())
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

            levels = build_interest_levels(
                symbol=symbol,
                flow_rows=day_rows,
                underlying_price=float(entry_row["close"]),
                as_of=snapshot_time,
                config=settings.index_reaction,
                source_symbols=_select_source_symbols(symbol),
                top_n=top_n,
            )
            if not levels:
                diagnostics["skipped"].append(
                    {"symbol": symbol, "trade_day": trade_day.isoformat(), "reason": "no_levels"}
                )
                continue

            for hold_days in hold_days_list:
                exit_day = _select_exit_day(frame, trade_day, hold_days)
                if exit_day is None:
                    diagnostics["skipped"].append(
                        {
                            "symbol": symbol,
                            "trade_day": trade_day.isoformat(),
                            "hold_days": hold_days,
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
                            "hold_days": hold_days,
                            "reason": "missing_exit_row",
                        }
                    )
                    continue

                for rank, level in enumerate(levels, start=1):
                    interaction = _interaction_type(
                        float(entry_row["close"]), level.level_price, exit_row
                    )
                    if interaction == "no_interaction":
                        continue

                    for strategy in ("reaction", "breakout"):
                        trade_data = _direction_and_pnl(
                            strategy=strategy,
                            entry_close=float(entry_row["close"]),
                            level_price=level.level_price,
                            exit_close=float(exit_row["close"]),
                        )
                        if trade_data is None:
                            continue
                        direction, pnl_pct = trade_data
                        trades_by_strategy_and_hold[strategy][hold_days].append(
                            LevelTrade(
                                strategy=strategy,
                                symbol=symbol.upper(),
                                trade_day=trade_day.isoformat(),
                                exit_day=exit_day.isoformat(),
                                hold_days=hold_days,
                                level_price=level.level_price,
                                level_rank=rank,
                                interaction_type=interaction,
                                direction=direction,
                                entry_close=round(float(entry_row["close"]), 4),
                                exit_close=round(float(exit_row["close"]), 4),
                                pnl_pct=pnl_pct,
                                win=pnl_pct > 0,
                                importance_score=level.importance_score,
                                expiry_bucket=level.expiry_bucket,
                                source_mix=level.source_mix,
                            )
                        )

    await unusual_whales.close()

    strategies: dict[str, Any] = {}
    for strategy, by_hold in trades_by_strategy_and_hold.items():
        hold_payload: dict[str, Any] = {}
        for hold_days, trades in sorted(by_hold.items()):
            by_symbol: dict[str, list[LevelTrade]] = defaultdict(list)
            for trade in trades:
                by_symbol[trade.symbol].append(trade)
            hold_payload[str(hold_days)] = {
                "overall": _payoff_summary(trades),
                "by_symbol": {
                    symbol: _payoff_summary(symbol_trades)
                    for symbol, symbol_trades in sorted(by_symbol.items())
                },
                "sample_trades": [asdict(trade) for trade in trades[:10]],
            }
        strategies[strategy] = hold_payload

    return {
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "symbols": list(symbols),
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "top_n": top_n,
        "hold_days": list(hold_days_list),
        "notes": {
            "trade_definition": "Underlying-only research proxy. Entry is assumed at the interest level once price touches it; exit uses the selected forward daily close.",
            "reaction_definition": "Fade the touched level: short at resistance or long at support.",
            "breakout_definition": "Follow the touched level: long on upside pressure or short on downside pressure.",
            "payoff_note": "Payoff uses both winning and losing trades via avg_win/avg_loss and profit_factor.",
        },
        "strategies": strategies,
        "diagnostics": diagnostics,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Evaluate win rate and payoff for interest-level reaction and breakout trades."
    )
    parser.add_argument("--symbols", nargs="+", default=["SPY", "MU", "TSLA", "META"])
    parser.add_argument("--start-date", required=True, help="YYYY-MM-DD")
    parser.add_argument("--end-date", required=True, help="YYYY-MM-DD")
    parser.add_argument("--top-n", type=int, default=5)
    parser.add_argument("--hold-days", nargs="+", type=int, default=[1, 2])
    parser.add_argument("--limit", type=int, default=200, help="Per-symbol per-day UW flow limit")
    args = parser.parse_args()

    payload = asyncio.run(
        evaluate_interest_level_payoff(
            symbols=tuple(symbol.upper() for symbol in args.symbols),
            start_date=date.fromisoformat(args.start_date),
            end_date=date.fromisoformat(args.end_date),
            top_n=max(args.top_n, 1),
            hold_days_list=tuple(max(int(value), 1) for value in args.hold_days),
            limit=max(1, min(args.limit, 200)),
        )
    )
    print(json.dumps(payload, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
