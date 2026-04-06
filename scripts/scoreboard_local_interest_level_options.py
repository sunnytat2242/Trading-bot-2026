from __future__ import annotations

import argparse
import json
import sys
from calendar import monthrange
from datetime import date
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.replay_local_interest_level_options import run_replay


def _month_bounds(year: int, month: int) -> tuple[str, str]:
    start = date(year, month, 1)
    end = date(year, month, monthrange(year, month)[1])
    return start.isoformat(), end.isoformat()


def _weighted_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    trades = sum(int(row.get("trades", 0)) for row in rows)
    if trades == 0:
        return {
            "trades": 0,
            "win_rate": 0.0,
            "avg_return_pct": 0.0,
            "avg_win_pct": 0.0,
            "avg_loss_pct": 0.0,
            "profit_factor": None,
        }

    gross_profit = sum(float(row.get("gross_profit_pct", 0.0)) for row in rows)
    gross_loss = sum(float(row.get("gross_loss_pct", 0.0)) for row in rows)
    winners = sum(
        round(float(row.get("win_rate", 0.0)) * int(row.get("trades", 0))) for row in rows
    )

    avg_return = (
        sum(float(row.get("avg_return_pct", 0.0)) * int(row.get("trades", 0)) for row in rows)
        / trades
    )

    winning_rows = [row for row in rows if float(row.get("gross_profit_pct", 0.0)) > 0]
    losing_rows = [row for row in rows if float(row.get("gross_loss_pct", 0.0)) < 0]

    total_wins = sum(
        round(float(row.get("win_rate", 0.0)) * int(row.get("trades", 0))) for row in winning_rows
    )
    total_losses = sum(
        int(row.get("trades", 0))
        - round(float(row.get("win_rate", 0.0)) * int(row.get("trades", 0)))
        for row in losing_rows
    )

    avg_win = gross_profit / total_wins if total_wins > 0 else 0.0
    avg_loss = gross_loss / total_losses if total_losses > 0 else 0.0
    profit_factor = (gross_profit / abs(gross_loss)) if gross_loss < 0 else None

    return {
        "trades": trades,
        "win_rate": round(winners / trades, 4),
        "avg_return_pct": round(avg_return, 4),
        "avg_win_pct": round(avg_win, 4) if avg_win else 0.0,
        "avg_loss_pct": round(avg_loss, 4) if avg_loss else 0.0,
        "profit_factor": round(profit_factor, 4) if profit_factor is not None else None,
    }


def build_scoreboard(
    *,
    symbols: list[str],
    year: int,
    months: list[int],
    top_n_levels: int,
    stop_loss_pct: float,
) -> dict[str, Any]:
    by_month_symbol: dict[str, Any] = {}
    by_symbol_strategy_rows: dict[str, list[dict[str, Any]]] = {}

    for month in months:
        start_date, end_date = _month_bounds(year, month)
        month_key = f"{year}-{month:02d}"
        by_month_symbol[month_key] = {}
        for symbol in symbols:
            payload = run_replay(
                symbols=[symbol],
                start_date=start_date,
                end_date=end_date,
                top_n_levels=top_n_levels,
                stop_loss_pct=stop_loss_pct,
            )
            by_month_symbol[month_key][symbol] = payload["overall"]
            for strategy, summary in payload["overall"].items():
                by_symbol_strategy_rows.setdefault(f"{symbol}_{strategy}", []).append(summary)

    overall_rows: dict[str, list[dict[str, Any]]] = {"reaction": [], "breakout": []}
    for symbol_strategy, rows in by_symbol_strategy_rows.items():
        strategy = symbol_strategy.split("_", 1)[1]
        overall_rows[strategy].extend(rows)

    return {
        "year": year,
        "months": months,
        "symbols": symbols,
        "top_n_levels": top_n_levels,
        "stop_loss_pct": stop_loss_pct,
        "by_month_symbol": by_month_symbol,
        "by_symbol_strategy": {
            key: _weighted_summary(rows) for key, rows in sorted(by_symbol_strategy_rows.items())
        },
        "overall": {
            strategy: _weighted_summary(rows) for strategy, rows in sorted(overall_rows.items())
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Month-by-month scoreboard for local interest-level option replay."
    )
    parser.add_argument("--symbols", nargs="+", default=["SPY", "TSLA", "META", "NVDA", "AMD"])
    parser.add_argument("--year", type=int, default=2025)
    parser.add_argument("--months", nargs="+", type=int, default=[1])
    parser.add_argument("--top-n-levels", type=int, default=5)
    parser.add_argument("--stop-loss-pct", type=float, default=20.0)
    args = parser.parse_args()

    payload = build_scoreboard(
        symbols=[symbol.upper() for symbol in args.symbols],
        year=args.year,
        months=sorted(set(month for month in args.months if 1 <= month <= 12)),
        top_n_levels=max(args.top_n_levels, 1),
        stop_loss_pct=max(args.stop_loss_pct, 1.0),
    )
    print(json.dumps(payload, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
