from __future__ import annotations

import argparse
import json
import random
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.replay_local_interest_level_options import run_replay

BEST_STRATEGY_BY_SYMBOL = {
    "SPY": "reaction",
    "TSLA": "breakout",
    "META": "reaction",
    "NVDA": "reaction",
    "AMD": "breakout",
}

MONTH_NAMES = {
    1: "Jan",
    2: "Feb",
    3: "Mar",
    4: "Apr",
    5: "May",
    6: "Jun",
    7: "Jul",
    8: "Aug",
    9: "Sep",
    10: "Oct",
    11: "Nov",
    12: "Dec",
}


@dataclass(frozen=True)
class TradeReturn:
    symbol: str
    strategy: str
    entry_day: str
    realized_return_pct: float


def _month_bounds(year: int, month: int) -> tuple[str, str]:
    from calendar import monthrange
    from datetime import date

    start = date(year, month, 1)
    end = date(year, month, monthrange(year, month)[1])
    return start.isoformat(), end.isoformat()


def _load_january_trade_library(
    *,
    symbols: list[str],
    year: int,
    top_n_levels: int,
    stop_loss_pct: float,
) -> dict[str, list[TradeReturn]]:
    start_date, end_date = _month_bounds(year, 1)
    trade_library: dict[str, list[TradeReturn]] = {}

    for symbol in symbols:
        payload = run_replay(
            symbols=[symbol],
            start_date=start_date,
            end_date=end_date,
            top_n_levels=top_n_levels,
            stop_loss_pct=stop_loss_pct,
            include_all_trades=True,
        )
        strategy = BEST_STRATEGY_BY_SYMBOL[symbol]
        rows = payload.get("all_trades") or []
        selected = [
            TradeReturn(
                symbol=symbol,
                strategy=strategy,
                entry_day=row["entry_day"],
                realized_return_pct=float(row["realized_return_pct"]),
            )
            for row in rows
            if row["symbol"] == symbol and row["strategy"] == strategy
        ]
        selected.sort(key=lambda row: (row.entry_day, row.symbol))
        trade_library[symbol] = selected
    return trade_library


def _apply_trade_sequence(
    *,
    starting_balance: float,
    trades: list[TradeReturn],
    deployment_fraction: float,
) -> tuple[float, dict[str, Any]]:
    balance = starting_balance
    wins = 0
    losses = 0
    gross_profit = 0.0
    gross_loss = 0.0

    for trade in trades:
        deployed = balance * deployment_fraction
        pnl = deployed * (trade.realized_return_pct / 100.0)
        balance += pnl
        if pnl >= 0:
            wins += 1
            gross_profit += pnl
        else:
            losses += 1
            gross_loss += pnl

    ending_balance = balance
    return ending_balance, {
        "trades": len(trades),
        "wins": wins,
        "losses": losses,
        "gross_profit_dollars": round(gross_profit, 2),
        "gross_loss_dollars": round(gross_loss, 2),
        "month_pnl_dollars": round(ending_balance - starting_balance, 2),
        "month_return_pct": round(((ending_balance / starting_balance) - 1.0) * 100.0, 2)
        if starting_balance > 0
        else 0.0,
    }


def _project_year(
    *,
    starting_balance: float,
    deployment_fraction: float,
    trade_library: dict[str, list[TradeReturn]],
    simulations: int,
    seed: int,
) -> dict[str, Any]:
    rng = random.Random(seed)

    month_paths: dict[int, list[dict[str, float]]] = defaultdict(list)

    actual_january = sorted(
        [trade for trades in trade_library.values() for trade in trades],
        key=lambda row: (row.entry_day, row.symbol),
    )
    january_trade_counts = {symbol: len(trades) for symbol, trades in trade_library.items()}

    for _ in range(simulations):
        balance = starting_balance

        ending_balance, january_summary = _apply_trade_sequence(
            starting_balance=balance,
            trades=actual_january,
            deployment_fraction=deployment_fraction,
        )
        month_paths[1].append(
            {
                "starting_balance": balance,
                "ending_balance": ending_balance,
                "month_pnl_dollars": january_summary["month_pnl_dollars"],
                "month_return_pct": january_summary["month_return_pct"],
            }
        )
        balance = ending_balance

        for month in range(2, 13):
            synthetic_trades: list[TradeReturn] = []
            for symbol, source_trades in trade_library.items():
                count = january_trade_counts[symbol]
                if not source_trades or count <= 0:
                    continue
                sampled = [rng.choice(source_trades) for _ in range(count)]
                synthetic_trades.extend(sampled)
            rng.shuffle(synthetic_trades)
            ending_balance, summary = _apply_trade_sequence(
                starting_balance=balance,
                trades=synthetic_trades,
                deployment_fraction=deployment_fraction,
            )
            month_paths[month].append(
                {
                    "starting_balance": balance,
                    "ending_balance": ending_balance,
                    "month_pnl_dollars": summary["month_pnl_dollars"],
                    "month_return_pct": summary["month_return_pct"],
                }
            )
            balance = ending_balance

    month_table = []
    for month in range(1, 13):
        rows = month_paths[month]
        start_balances = [row["starting_balance"] for row in rows]
        end_balances = [row["ending_balance"] for row in rows]
        pnls = [row["month_pnl_dollars"] for row in rows]
        returns = [row["month_return_pct"] for row in rows]
        month_table.append(
            {
                "month": MONTH_NAMES[month],
                "expected_start_balance": round(sum(start_balances) / len(start_balances), 2),
                "expected_pnl_dollars": round(sum(pnls) / len(pnls), 2),
                "median_pnl_dollars": round(median(pnls), 2),
                "expected_end_balance": round(sum(end_balances) / len(end_balances), 2),
                "expected_return_pct": round(sum(returns) / len(returns), 2),
            }
        )

    final_balances = [
        rows[-1]["ending_balance"]
        for rows in [[month_paths[m][i] for m in range(1, 13)] for i in range(simulations)]
    ]

    return {
        "starting_balance": starting_balance,
        "deployment_fraction": deployment_fraction,
        "best_strategy_by_symbol": BEST_STRATEGY_BY_SYMBOL,
        "january_trade_counts": january_trade_counts,
        "month_table": month_table,
        "expected_ending_balance": round(sum(final_balances) / len(final_balances), 2),
        "median_ending_balance": round(median(final_balances), 2),
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Project month-by-month account PnL using local interest-level option replay."
    )
    parser.add_argument("--symbols", nargs="+", default=["SPY", "TSLA", "META", "NVDA", "AMD"])
    parser.add_argument("--year", type=int, default=2025)
    parser.add_argument("--starting-balance", type=float, default=10000.0)
    parser.add_argument("--deployment-fraction", type=float, default=0.50)
    parser.add_argument("--top-n-levels", type=int, default=5)
    parser.add_argument("--stop-loss-pct", type=float, default=20.0)
    parser.add_argument("--simulations", type=int, default=5000)
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args()

    symbols = [symbol.upper() for symbol in args.symbols]
    trade_library = _load_january_trade_library(
        symbols=symbols,
        year=args.year,
        top_n_levels=max(args.top_n_levels, 1),
        stop_loss_pct=max(args.stop_loss_pct, 1.0),
    )
    payload = _project_year(
        starting_balance=max(args.starting_balance, 100.0),
        deployment_fraction=min(max(args.deployment_fraction, 0.01), 1.0),
        trade_library=trade_library,
        simulations=max(args.simulations, 100),
        seed=args.seed,
    )
    print(json.dumps(payload, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
