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
from data.brokers.alpaca import AlpacaBroker
from data.brokers.base import OptionContract
from engines.index_reaction.models import InterestLevel
from engines.index_reaction.snapshot_builder import build_interest_levels
from scripts.export_index_reaction_interest_levels import _group_rows_by_day, _load_artifact_records
from scripts.run_index_reaction_structure_replay import (
    _load_gamma_snapshots,
    _load_underlying_frames,
)
from services.options_backtest.alpaca_data import AlpacaHistoricalOptionsLoader

ET = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class OptionSignal:
    signal_day: str
    entry_day: str
    level_price: float
    entry_underlying_open: float
    entry_underlying_close: float
    side: str
    level_rank: int
    importance_score: float
    expiry_bucket: str
    source_mix: tuple[str, ...]
    gex_sign: str | None
    gamma_regime: str | None
    gamma_bucket: str


@dataclass(frozen=True)
class OptionTrade:
    strategy: str
    stop_pct: float
    target_pct: float
    max_hold_days: int
    signal_day: str
    entry_day: str
    exit_day: str
    option_type: str
    contract_id: str
    expiry: str
    strike: float
    dte_at_entry: int
    entry_price: float
    exit_price: float
    exit_reason: str
    pnl_pct: float
    win: bool
    level_price: float
    entry_underlying_open: float
    entry_underlying_close: float
    gex_sign: str | None
    gamma_regime: str | None
    gamma_bucket: str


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


def _next_trading_day(frame: pd.DataFrame, after_day: date) -> date | None:
    future = [value for value in frame["date"].tolist() if value > after_day]
    return future[0] if future else None


def _source_symbols() -> tuple[str, ...]:
    ordered = ["SPY"]
    for extra in settings.index_reaction.spy_context_symbols:
        candidate = str(extra or "").strip().upper()
        if candidate and candidate not in ordered:
            ordered.append(candidate)
    return tuple(ordered)


def _gamma_bucket(gex_sign: str | None, gamma_regime: str | None) -> str:
    sign = (gex_sign or "missing").strip().lower() or "missing"
    regime = (gamma_regime or "missing").strip().lower() or "missing"
    return f"{sign}_{regime}"


def _level_side(entry_open: float, level_price: float) -> str | None:
    if entry_open < level_price:
        return "resistance"
    if entry_open > level_price:
        return "support"
    return None


def _option_type_for_strategy(strategy: str, side: str) -> str:
    if strategy == "reaction":
        return "put" if side == "resistance" else "call"
    if strategy == "breakout":
        return "call" if side == "resistance" else "put"
    raise ValueError(f"Unsupported strategy: {strategy}")


def _payoff_summary(
    trades: list[OptionTrade], *, starting_balance: float, trading_days: int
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
        "ending_balance_full_allocation": round(balance, 2),
        "total_return_pct_full_allocation": round(total_return_pct, 4),
        "monthlyized_return_pct_full_allocation": round(monthlyized_return_pct, 4)
        if monthlyized_return_pct is not None
        else None,
        "max_drawdown_pct_full_allocation": round(max_drawdown_pct, 4),
    }


def _simulate_option_trade(
    *,
    bars: list[dict[str, Any]],
    entry_price: float,
    target_pct: float,
    stop_pct: float,
    max_hold_days: int,
) -> tuple[str, float, str] | None:
    if entry_price <= 0:
        return None
    future = bars[1 : 1 + max_hold_days]
    if not future:
        return None
    target = entry_price * (1.0 + target_pct / 100.0)
    stop = entry_price * (1.0 - stop_pct / 100.0)
    exit_bar = future[-1]
    exit_reason = "time_exit"
    for row in future:
        hit_stop = float(row["low"]) <= stop
        hit_target = float(row["high"]) >= target
        if hit_stop and hit_target:
            return row["date"], stop, "stop_same_day"
        if hit_stop:
            return row["date"], stop, "stop_loss"
        if hit_target:
            return row["date"], target, "take_profit"
    return exit_bar["date"], float(exit_bar["close"]), exit_reason


async def _select_contract(
    *,
    broker: AlpacaBroker,
    bars_loader: AlpacaHistoricalOptionsLoader,
    option_type: str,
    entry_day: date,
    entry_underlying_close: float,
    min_dte: int,
    max_dte: int,
    target_dte: int,
    strike_band_pct: float,
    max_contract_candidates: int,
    max_hold_days: int,
) -> tuple[OptionContract, list[dict[str, Any]]] | None:
    right = "C" if option_type == "call" else "P"
    strike_low = max(entry_underlying_close * (1.0 - strike_band_pct / 100.0), 1.0)
    strike_high = entry_underlying_close * (1.0 + strike_band_pct / 100.0)
    contracts = await broker.get_option_contracts(
        "SPY",
        right=right,
        strike_range=(strike_low, strike_high),
    )
    if not contracts:
        return None

    eligible: list[OptionContract] = []
    for contract in contracts:
        dte = (contract.expiry - entry_day).days
        if min_dte <= dte <= max_dte:
            eligible.append(contract)
    if not eligible:
        return None

    eligible.sort(
        key=lambda contract: (
            abs((contract.expiry - entry_day).days - target_dte),
            abs(contract.strike - entry_underlying_close),
            contract.expiry,
        )
    )

    start_dt = datetime.combine(entry_day, time(0, 0), tzinfo=UTC)
    end_dt = datetime.combine(
        entry_day + timedelta(days=max_hold_days + 2), time(23, 59), tzinfo=UTC
    )
    for contract in eligible[:max_contract_candidates]:
        try:
            raw_bars = await bars_loader.fetch_historical_bars(
                symbols=[contract.contract_id],
                start=start_dt,
                end=end_dt,
                timeframe="1Day",
            )
        except Exception:
            continue
        if not raw_bars:
            continue
        bars = [
            {
                "date": bar.timestamp.date().isoformat(),
                "open": float(bar.open),
                "high": float(bar.high),
                "low": float(bar.low),
                "close": float(bar.close),
                "volume": int(bar.volume),
            }
            for bar in raw_bars
        ]
        if not bars or bars[0]["date"] != entry_day.isoformat():
            continue
        if float(bars[0]["close"]) <= 0:
            continue
        return contract, bars
    return None


def _build_signals(
    *,
    grouped_rows: dict[date, list[dict[str, Any]]],
    frame: pd.DataFrame,
    top_n: int,
    gamma_by_day: dict[date, dict[str, Any]],
    start_date: date,
    end_date: date,
) -> tuple[dict[date, OptionSignal], dict[str, Any]]:
    signals_by_day: dict[date, OptionSignal] = {}
    diagnostics: dict[str, Any] = {"skipped": []}
    for signal_day in sorted(day for day in grouped_rows if start_date <= day <= end_date):
        signal_row = _lookup_row(frame, signal_day)
        if signal_row is None:
            diagnostics["skipped"].append(
                {"signal_day": signal_day.isoformat(), "reason": "missing_signal_row"}
            )
            continue
        entry_day = _next_trading_day(frame, signal_day)
        if entry_day is None or entry_day > end_date:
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
        signals_by_day[signal_day] = OptionSignal(
            signal_day=signal_day.isoformat(),
            entry_day=entry_day.isoformat(),
            level_price=level.level_price,
            entry_underlying_open=float(entry_row["open"]),
            entry_underlying_close=float(entry_row["close"]),
            side=side,
            level_rank=rank,
            importance_score=level.importance_score,
            expiry_bucket=level.expiry_bucket,
            source_mix=level.source_mix,
            gex_sign=gex_sign,
            gamma_regime=gamma_regime,
            gamma_bucket=_gamma_bucket(gex_sign, gamma_regime),
        )
    return signals_by_day, diagnostics


async def run_simulation(
    *,
    start_date: date,
    end_date: date,
    top_n: int,
    min_dte: int,
    max_dte: int,
    target_dte: int,
    strike_band_pct: float,
    stop_pcts: tuple[float, ...],
    target_pcts: tuple[float, ...],
    hold_days_list: tuple[int, ...],
    starting_balance: float,
    min_trades: int,
) -> dict[str, Any]:
    records = _load_artifact_records(settings.index_reaction.snapshot_directory)
    grouped_rows = _group_rows_by_day(records)
    frames = _load_underlying_frames(["SPY"])
    frame = frames["SPY"]
    gamma_by_day = _load_gamma_snapshots(Path(settings.index_reaction.snapshot_directory))
    trading_days = len(
        [value for value in frame["date"].tolist() if start_date <= value <= end_date]
    )
    signals_by_day, diagnostics = _build_signals(
        grouped_rows=grouped_rows,
        frame=frame,
        top_n=top_n,
        gamma_by_day=gamma_by_day,
        start_date=start_date,
        end_date=end_date,
    )

    broker = AlpacaBroker()
    loader = AlpacaHistoricalOptionsLoader()
    contract_cache: dict[
        tuple[str, str, int], tuple[OptionContract, list[dict[str, Any]]] | None
    ] = {}
    combo_results: list[dict[str, Any]] = []

    for strategy in ("reaction", "breakout"):
        for stop_pct in stop_pcts:
            for target_pct in target_pcts:
                for max_hold_days in hold_days_list:
                    trades: list[OptionTrade] = []
                    for _signal_day, signal in signals_by_day.items():
                        entry_day = date.fromisoformat(signal.entry_day)
                        option_type = _option_type_for_strategy(strategy, signal.side)
                        cache_key = (signal.entry_day, option_type, max_hold_days)
                        if cache_key not in contract_cache:
                            contract_cache[cache_key] = await _select_contract(
                                broker=broker,
                                bars_loader=loader,
                                option_type=option_type,
                                entry_day=entry_day,
                                entry_underlying_close=signal.entry_underlying_close,
                                min_dte=min_dte,
                                max_dte=max_dte,
                                target_dte=target_dte,
                                strike_band_pct=strike_band_pct,
                                max_contract_candidates=12,
                                max_hold_days=max_hold_days,
                            )
                        selection = contract_cache[cache_key]
                        if selection is None:
                            continue
                        contract, bars = selection
                        entry_bar = bars[0]
                        trade_result = _simulate_option_trade(
                            bars=bars,
                            entry_price=float(entry_bar["close"]),
                            target_pct=target_pct,
                            stop_pct=stop_pct,
                            max_hold_days=max_hold_days,
                        )
                        if trade_result is None:
                            continue
                        exit_day, exit_price, exit_reason = trade_result
                        entry_price = float(entry_bar["close"])
                        pnl_pct = (
                            round(((exit_price / entry_price) - 1.0) * 100.0, 4)
                            if entry_price > 0
                            else 0.0
                        )
                        trades.append(
                            OptionTrade(
                                strategy=strategy,
                                stop_pct=stop_pct,
                                target_pct=target_pct,
                                max_hold_days=max_hold_days,
                                signal_day=signal.signal_day,
                                entry_day=signal.entry_day,
                                exit_day=exit_day,
                                option_type=option_type,
                                contract_id=contract.contract_id,
                                expiry=contract.expiry.isoformat(),
                                strike=contract.strike,
                                dte_at_entry=(contract.expiry - entry_day).days,
                                entry_price=round(entry_price, 4),
                                exit_price=round(exit_price, 4),
                                exit_reason=exit_reason,
                                pnl_pct=pnl_pct,
                                win=pnl_pct > 0,
                                level_price=signal.level_price,
                                entry_underlying_open=signal.entry_underlying_open,
                                entry_underlying_close=signal.entry_underlying_close,
                                gex_sign=signal.gex_sign,
                                gamma_regime=signal.gamma_regime,
                                gamma_bucket=signal.gamma_bucket,
                            )
                        )
                    if len(trades) < min_trades:
                        continue
                    combo_results.append(
                        {
                            "strategy": strategy,
                            "stop_pct": stop_pct,
                            "target_pct": target_pct,
                            "max_hold_days": max_hold_days,
                            "summary": _payoff_summary(
                                trades,
                                starting_balance=starting_balance,
                                trading_days=trading_days,
                            ),
                            "sample_trades": [asdict(trade) for trade in trades[:5]],
                        }
                    )

    combo_results.sort(
        key=lambda item: (
            item["summary"]["ending_balance_full_allocation"],
            item["summary"]["profit_factor"] or 0.0,
            item["summary"]["win_rate"],
        ),
        reverse=True,
    )
    grouped_best: dict[str, list[dict[str, Any]]] = {"reaction": [], "breakout": []}
    for item in combo_results:
        grouped_best[item["strategy"]].append(item)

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
        "options_data_source": "alpaca_historical_option_bars",
        "notes": {
            "signal_source": "archived UW interest levels",
            "selection_rule": "At most one touched interest level per signal day, then one option contract selected by nearest strike and target DTE.",
            "entry_rule": "Entry at the selected option's daily close on the touched entry day.",
            "exit_rule": "Daily option-bar stop/target using a conservative same-day ordering: stop before target.",
            "contract_rule": "Long calls/puts only; contract chosen from currently available Alpaca SPY contracts within the requested DTE band.",
        },
        "signal_count": len(signals_by_day),
        "signal_counts_by_gamma_bucket": dict(sorted(signal_counts_by_gamma_bucket.items())),
        "best_reaction_combos": grouped_best["reaction"][:10],
        "best_breakout_combos": grouped_best["breakout"][:10],
        "diagnostics": diagnostics,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Simulate SPY interest-level strategies using actual option bars."
    )
    parser.add_argument("--start-date", required=True, help="YYYY-MM-DD")
    parser.add_argument("--end-date", required=True, help="YYYY-MM-DD")
    parser.add_argument("--top-n", type=int, default=5)
    parser.add_argument("--min-dte", type=int, default=7)
    parser.add_argument("--max-dte", type=int, default=21)
    parser.add_argument("--target-dte", type=int, default=10)
    parser.add_argument("--strike-band-pct", type=float, default=3.0)
    parser.add_argument("--starting-balance", type=float, default=10000.0)
    parser.add_argument("--min-trades", type=int, default=3)
    args = parser.parse_args()

    payload = asyncio.run(
        run_simulation(
            start_date=date.fromisoformat(args.start_date),
            end_date=date.fromisoformat(args.end_date),
            top_n=max(args.top_n, 1),
            min_dte=max(args.min_dte, 1),
            max_dte=max(args.max_dte, max(args.min_dte, 1)),
            target_dte=max(args.target_dte, max(args.min_dte, 1)),
            strike_band_pct=max(args.strike_band_pct, 0.5),
            stop_pcts=(25.0, 35.0, 50.0),
            target_pcts=(25.0, 50.0, 75.0, 100.0),
            hold_days_list=(1, 2, 3),
            starting_balance=max(args.starting_balance, 1.0),
            min_trades=max(args.min_trades, 1),
        )
    )
    print(json.dumps(payload, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
