"""
Fixture-driven options exit backtest runner.

Usage:
    venv/bin/python scripts/run_options_backtest.py
    venv/bin/python scripts/run_options_backtest.py --fixture green_then_giveback --strategy strategy_b_daily_profit
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from datetime import datetime, timezone

import nest_asyncio

nest_asyncio.apply()
sys.path.insert(0, str(Path(__file__).parent.parent))

from services.options_backtest.exit_strategies import STRATEGIES
from services.options_backtest.fixtures import FIXTURE_NAMES
from services.options_backtest.metrics import summarize_results
from services.options_backtest.alpaca_data import AlpacaHistoricalOptionsLoader, bars_to_backtest_inputs
from services.options_backtest.simulator import OptionsBacktestSimulator


async def _run_alpaca_bars(
    *,
    symbols: list[str],
    start: str,
    end: str,
    timeframe: str,
) -> None:
    loader = AlpacaHistoricalOptionsLoader()
    start_dt = datetime.fromisoformat(start).astimezone(timezone.utc)
    end_dt = datetime.fromisoformat(end).astimezone(timezone.utc)
    rows = await loader.fetch_historical_bars(
        symbols=symbols,
        start=start_dt,
        end=end_dt,
        timeframe=timeframe,
    )
    print(json.dumps([row.to_dict() for row in rows], indent=2, sort_keys=True))


async def _run_alpaca_simulation(
    *,
    symbol: str,
    start: str,
    end: str,
    timeframe: str,
    strategy_variant: str,
    contracts: int,
) -> None:
    loader = AlpacaHistoricalOptionsLoader()
    start_dt = datetime.fromisoformat(start).astimezone(timezone.utc)
    end_dt = datetime.fromisoformat(end).astimezone(timezone.utc)
    bars = await loader.fetch_historical_bars(
        symbols=[symbol],
        start=start_dt,
        end=end_dt,
        timeframe=timeframe,
    )
    position, quotes = bars_to_backtest_inputs(
        symbol=symbol,
        bars=bars,
        strategy_variant=strategy_variant,
        contracts=contracts,
    )
    simulator = OptionsBacktestSimulator()
    result = simulator.run_position_path(position=position, quotes=quotes)
    payload = {
        "input": {
            "symbol": symbol,
            "bars": len(bars),
            "timeframe": timeframe,
            "strategy_variant": strategy_variant,
            "contracts": contracts,
            "execution_assumption": "option_bar_close_proxy",
        },
        "result": result.to_dict(),
        "summary": summarize_results([result.to_dict()]),
    }
    print(json.dumps(payload, indent=2, sort_keys=True))


def main() -> None:
    parser = argparse.ArgumentParser(description="Run fixture-driven options exit backtests")
    parser.add_argument("--fixture", action="append", choices=FIXTURE_NAMES, help="Fixture name(s) to run")
    parser.add_argument("--strategy", action="append", choices=sorted(STRATEGIES), help="Strategy variant(s) to run")
    parser.add_argument("--alpaca-bars", action="store_true", help="Fetch Alpaca historical option bars instead of fixture replay")
    parser.add_argument("--alpaca-simulate", action="store_true", help="Fetch Alpaca historical option bars and run one-contract-path simulation")
    parser.add_argument("--symbol", action="append", help="OCC option symbol(s) for Alpaca historical bars")
    parser.add_argument("--start", help="ISO8601 UTC start for Alpaca bar fetch")
    parser.add_argument("--end", help="ISO8601 UTC end for Alpaca bar fetch")
    parser.add_argument("--timeframe", default="1Min", help="Alpaca option bar timeframe")
    parser.add_argument("--contracts", type=int, default=1, help="Contracts for Alpaca simulation")
    args = parser.parse_args()

    if args.alpaca_bars:
        if not args.symbol or not args.start or not args.end:
            parser.error("--alpaca-bars requires --symbol, --start, and --end")
        asyncio.run(
            _run_alpaca_bars(
                symbols=args.symbol,
                start=args.start,
                end=args.end,
                timeframe=args.timeframe,
            )
        )
        return

    if args.alpaca_simulate:
        if not args.symbol or len(args.symbol) != 1 or not args.start or not args.end:
            parser.error("--alpaca-simulate requires exactly one --symbol plus --start and --end")
        if not args.strategy or len(args.strategy) != 1:
            parser.error("--alpaca-simulate requires exactly one --strategy")
        asyncio.run(
            _run_alpaca_simulation(
                symbol=args.symbol[0],
                start=args.start,
                end=args.end,
                timeframe=args.timeframe,
                strategy_variant=args.strategy[0],
                contracts=args.contracts,
            )
        )
        return

    simulator = OptionsBacktestSimulator()
    payload = simulator.run(
        fixture_names=args.fixture or FIXTURE_NAMES,
        strategy_variants=args.strategy or sorted(STRATEGIES),
    )
    payload["summary"] = summarize_results(payload["results"])
    print(json.dumps(payload, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
