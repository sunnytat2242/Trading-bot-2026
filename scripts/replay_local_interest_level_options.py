from __future__ import annotations

import argparse
import json
import math
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path
from statistics import median
from typing import Any

import pandas as pd
import pyarrow.dataset as ds

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from strategy.options_policy import resolve_options_policy


@dataclass(frozen=True)
class MockInterestLevel:
    symbol: str
    trade_date: str
    level_price: float
    importance_score: float
    total_premium: float
    total_open_interest: int
    total_volume: int
    dominant_option_type: str
    dominant_side_ratio: float
    nearest_dte: int | None


@dataclass(frozen=True)
class ReplayTrade:
    symbol: str
    strategy: str
    signal_day: str
    entry_day: str
    exit_day: str
    side: str
    option_type: str
    level_price: float
    importance_score: float
    contract_id: str
    strike: float
    expiry: str
    dte_at_entry: int
    entry_price: float
    realized_return_pct: float
    win: bool
    exit_reason: str
    trim1_hit: bool
    trim2_hit: bool
    final_target_hit: bool


def _load_underlying(symbol: str, start_date: str, end_date: str) -> pd.DataFrame:
    path = ROOT / "data" / symbol.lower() / "underlying.parquet"
    dataset = ds.dataset(str(path), format="parquet")
    table = dataset.to_table(
        columns=["date", "open", "high", "low", "close"],
        filter=(ds.field("date") >= pd.Timestamp(start_date))
        & (ds.field("date") <= pd.Timestamp(end_date)),
    )
    frame = table.to_pandas()
    frame["date"] = pd.to_datetime(frame["date"]).dt.date
    return frame.sort_values("date").reset_index(drop=True)


def _load_options(
    symbol: str, start_date: str, end_date: str, extra_days: int = 20
) -> pd.DataFrame:
    path = ROOT / "data" / symbol.lower() / "options.parquet"
    dataset = ds.dataset(str(path), format="parquet")
    cols = [
        "contract_id",
        "symbol",
        "expiration",
        "strike",
        "type",
        "last",
        "mark",
        "bid",
        "ask",
        "volume",
        "open_interest",
        "date",
        "implied_volatility",
        "delta",
    ]
    table = dataset.to_table(
        columns=cols,
        filter=(ds.field("date") >= pd.Timestamp(start_date))
        & (ds.field("date") <= (pd.Timestamp(end_date) + pd.Timedelta(days=extra_days))),
    )
    frame = table.to_pandas()
    if frame.empty:
        return frame
    frame["date"] = pd.to_datetime(frame["date"]).dt.normalize()
    frame["expiration"] = pd.to_datetime(frame["expiration"]).dt.normalize()
    frame["dte"] = (frame["expiration"] - frame["date"]).dt.days
    mid = (frame["bid"].fillna(0) + frame["ask"].fillna(0)) / 2.0
    option_price = mid.where((frame["bid"] > 0) & (frame["ask"] > 0), frame["mark"])
    option_price = option_price.where(option_price > 0, frame["last"])
    frame["option_price"] = option_price
    frame["abs_delta"] = frame["delta"].abs()
    frame["premium_traded"] = frame["option_price"].fillna(0) * frame["volume"].fillna(0) * 100.0
    frame["oi_notional"] = (
        frame["option_price"].fillna(0) * frame["open_interest"].fillna(0) * 100.0
    )
    return frame


def _next_trading_day(frame: pd.DataFrame, current_day) -> Any | None:
    future = frame.loc[frame["date"] > current_day, "date"]
    return future.iloc[0] if not future.empty else None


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
    raise ValueError(strategy)


def _build_mock_interest_levels(
    *,
    symbol: str,
    chain: pd.DataFrame,
    spot_close: float,
    trade_day: str,
    top_n: int,
) -> list[MockInterestLevel]:
    if chain.empty or spot_close <= 0:
        return []
    working = chain.copy()
    working = working[(working["dte"] >= 7) & (working["dte"] <= 21)]
    working = working[working["option_price"] > 0]
    if working.empty:
        return []

    grouped: list[MockInterestLevel] = []
    for strike, rows in working.groupby("strike"):
        strike = float(strike)
        total_premium = float(rows["premium_traded"].sum())
        total_oi = int(rows["open_interest"].fillna(0).sum())
        total_volume = int(rows["volume"].fillna(0).sum())
        if total_premium <= 0 and total_oi <= 0:
            continue
        call_premium = float(rows.loc[rows["type"] == "call", "premium_traded"].sum())
        put_premium = float(rows.loc[rows["type"] == "put", "premium_traded"].sum())
        dominant_option_type = "call" if call_premium >= put_premium else "put"
        dominant_side = max(call_premium, put_premium)
        dominant_side_ratio = dominant_side / max(total_premium, 1.0)
        distance_pct = abs(strike - spot_close) / spot_close
        spot_weight = math.exp(-(distance_pct / 0.03))
        nearest_dte = int(rows["dte"].min()) if not rows["dte"].isna().all() else None
        dte_weight = 1.2 if nearest_dte is not None and nearest_dte <= 10 else 1.0
        score = (
            (math.log1p(total_premium) + 0.15 * math.log1p(max(total_oi, 0)))
            * spot_weight
            * dte_weight
        )
        grouped.append(
            MockInterestLevel(
                symbol=symbol,
                trade_date=trade_day,
                level_price=round(strike, 2),
                importance_score=round(score, 4),
                total_premium=round(total_premium, 2),
                total_open_interest=total_oi,
                total_volume=total_volume,
                dominant_option_type=dominant_option_type,
                dominant_side_ratio=round(dominant_side_ratio, 4),
                nearest_dte=nearest_dte,
            )
        )
    grouped.sort(
        key=lambda row: (
            row.importance_score,
            row.total_premium,
            -abs(row.level_price - spot_close),
        ),
        reverse=True,
    )
    return grouped[:top_n]


def _select_contract(
    chain: pd.DataFrame,
    *,
    option_type: str,
    underlying_close: float,
    policy,
) -> pd.Series | None:
    candidates = chain[
        (chain["type"] == option_type)
        & (chain["dte"] >= policy.min_dte)
        & (chain["dte"] <= policy.max_dte)
        & (chain["option_price"] > 0)
        & (chain["abs_delta"] >= policy.delta_min)
        & (chain["abs_delta"] <= policy.delta_max)
        & (chain["volume"] >= policy.min_daily_volume)
        & (chain["open_interest"] >= policy.min_open_interest)
    ].copy()
    if candidates.empty:
        return None
    candidates["delta_distance"] = (candidates["abs_delta"] - policy.target_delta).abs()
    candidates["strike_distance_pct"] = (candidates["strike"] - underlying_close).abs() / max(
        underlying_close, 1e-9
    )
    candidates["preferred_dte_distance"] = (
        candidates["dte"] - ((policy.preferred_dte_min + policy.preferred_dte_max) / 2.0)
    ).abs()
    candidates = candidates.sort_values(
        by=[
            "delta_distance",
            "strike_distance_pct",
            "preferred_dte_distance",
            "volume",
            "open_interest",
            "option_price",
        ],
        ascending=[True, True, True, False, False, True],
    )
    return candidates.iloc[0]


def _simulate_with_policy(
    path: pd.DataFrame,
    *,
    entry_day: pd.Timestamp,
    entry_price: float,
    stop_loss_pct: float,
    policy,
) -> tuple[float, str, bool, bool, bool, str] | None:
    path = path.loc[path["date"] >= entry_day].sort_values("date").reset_index(drop=True)
    if path.empty:
        return None
    future = path.iloc[1:].copy()
    if future.empty:
        return None

    remaining = 1.0
    realized = 0.0
    trim1_hit = False
    trim2_hit = False
    final_hit = False
    peak_after_trim: float | None = None
    exit_reason = "time_exit"
    exit_day = str(future.iloc[-1]["date"].date())

    for idx, row in future.iterrows():
        current_price = float(row["option_price"])
        if current_price <= 0:
            continue
        pnl_pct = ((current_price / entry_price) - 1.0) * 100.0
        dte = int(row["dte"])
        exit_day = str(pd.Timestamp(row["date"]).date())

        if pnl_pct <= -stop_loss_pct:
            realized += remaining * (-stop_loss_pct)
            remaining = 0.0
            exit_reason = "stop_loss"
            break

        if not trim1_hit and pnl_pct >= policy.first_profit_trim_gain_pct * 100.0:
            realized += policy.first_profit_trim_fraction * (
                policy.first_profit_trim_gain_pct * 100.0
            )
            remaining -= policy.first_profit_trim_fraction
            trim1_hit = True
            peak_after_trim = pnl_pct

        if trim1_hit and not trim2_hit and pnl_pct >= policy.second_profit_trim_gain_pct * 100.0:
            realized += policy.second_profit_trim_fraction * (
                policy.second_profit_trim_gain_pct * 100.0
            )
            remaining -= policy.second_profit_trim_fraction
            trim2_hit = True
            peak_after_trim = pnl_pct

        if pnl_pct >= policy.final_profit_exit_gain_pct * 100.0:
            realized += remaining * (policy.final_profit_exit_gain_pct * 100.0)
            remaining = 0.0
            final_hit = True
            exit_reason = "final_target"
            break

        if trim1_hit:
            peak_after_trim = max(peak_after_trim or pnl_pct, pnl_pct)
            giveback_threshold = (
                policy.low_dte_post_trim_giveback_exit_pct
                if dte <= max(policy.min_remaining_dte_exit + 1, 7)
                else policy.post_trim_giveback_exit_pct
            ) * 100.0
            if peak_after_trim is not None and (peak_after_trim - pnl_pct) >= giveback_threshold:
                realized += remaining * pnl_pct
                remaining = 0.0
                exit_reason = "post_trim_giveback"
                break

        if dte <= policy.min_remaining_dte_exit:
            realized += remaining * pnl_pct
            remaining = 0.0
            exit_reason = "min_dte_exit"
            break

        held_days = idx
        if held_days >= policy.time_stop_days and pnl_pct < policy.time_stop_min_gain_pct * 100.0:
            realized += remaining * pnl_pct
            remaining = 0.0
            exit_reason = "time_stop"
            break

    if remaining > 0:
        final_price = float(future.iloc[-1]["option_price"])
        final_pnl_pct = ((final_price / entry_price) - 1.0) * 100.0
        realized += remaining * final_pnl_pct

    return round(realized, 4), exit_reason, trim1_hit, trim2_hit, final_hit, exit_day


def _summary(trades: list[ReplayTrade]) -> dict[str, Any]:
    pnl_values = [trade.realized_return_pct for trade in trades]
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
        "avg_return_pct": round(sum(pnl_values) / len(pnl_values), 4) if pnl_values else 0.0,
        "median_return_pct": round(median(pnl_values), 4) if pnl_values else 0.0,
        "avg_win_pct": avg_win,
        "avg_loss_pct": avg_loss,
        "gross_profit_pct": gross_profit,
        "gross_loss_pct": gross_loss,
        "payoff_ratio": payoff_ratio,
        "profit_factor": profit_factor,
    }


def run_replay(
    *,
    symbols: list[str],
    start_date: str,
    end_date: str,
    top_n_levels: int,
    stop_loss_pct: float,
    include_all_trades: bool = False,
) -> dict[str, Any]:
    policy = resolve_options_policy("aggressive")
    all_trades: list[ReplayTrade] = []
    by_symbol_strategy: dict[str, list[ReplayTrade]] = defaultdict(list)
    diagnostics: dict[str, Any] = defaultdict(lambda: defaultdict(int))

    for symbol in symbols:
        underlying = _load_underlying(symbol, start_date, end_date)
        options = _load_options(symbol, start_date, end_date)
        if underlying.empty or options.empty:
            diagnostics[symbol]["missing_data"] += 1
            continue

        options_by_date = {
            pd.Timestamp(date).date(): frame.reset_index(drop=True)
            for date, frame in options.groupby("date", sort=False)
        }
        options_by_contract = {
            contract_id: frame.sort_values("date").reset_index(drop=True)
            for contract_id, frame in options.groupby("contract_id", sort=False)
        }

        underlying_lookup = underlying.set_index("date")
        trade_days = [
            day
            for day in underlying["date"].tolist()
            if pd.Timestamp(start_date).date() <= day <= pd.Timestamp(end_date).date()
        ]

        for signal_day in trade_days[:-1]:
            signal_chain = options_by_date.get(signal_day)
            if (
                signal_chain is None
                or signal_chain.empty
                or signal_day not in underlying_lookup.index
            ):
                diagnostics[symbol]["missing_signal_chain"] += 1
                continue
            spot_close = float(underlying_lookup.loc[signal_day]["close"])
            levels = _build_mock_interest_levels(
                symbol=symbol.upper(),
                chain=signal_chain,
                spot_close=spot_close,
                trade_day=signal_day.isoformat(),
                top_n=top_n_levels,
            )
            if not levels:
                diagnostics[symbol]["no_levels"] += 1
                continue

            entry_day = _next_trading_day(underlying, signal_day)
            if entry_day is None or entry_day not in underlying_lookup.index:
                diagnostics[symbol]["missing_entry_day"] += 1
                continue
            entry_row = underlying_lookup.loc[entry_day]
            touched = [
                level
                for level in levels
                if float(entry_row["low"]) <= level.level_price <= float(entry_row["high"])
            ]
            if not touched:
                diagnostics[symbol]["no_touched_levels"] += 1
                continue
            touched.sort(key=lambda row: row.importance_score, reverse=True)
            level = touched[0]
            side = _level_side(float(entry_row["open"]), level.level_price)
            if side is None:
                diagnostics[symbol]["open_equals_level"] += 1
                continue

            entry_chain = options_by_date.get(entry_day)
            if entry_chain is None or entry_chain.empty:
                diagnostics[symbol]["missing_entry_chain"] += 1
                continue

            for strategy in ("reaction", "breakout"):
                option_type = _option_type_for_strategy(strategy, side)
                contract = _select_contract(
                    entry_chain,
                    option_type=option_type,
                    underlying_close=float(entry_row["close"]),
                    policy=policy,
                )
                if contract is None:
                    diagnostics[symbol][f"{strategy}_no_contract"] += 1
                    continue
                path = options_by_contract.get(str(contract["contract_id"]))
                if path is None or path.empty:
                    diagnostics[symbol][f"{strategy}_no_path"] += 1
                    continue
                entry_price = float(contract["option_price"])
                result = _simulate_with_policy(
                    path,
                    entry_day=pd.Timestamp(entry_day),
                    entry_price=entry_price,
                    stop_loss_pct=stop_loss_pct,
                    policy=policy,
                )
                if result is None:
                    diagnostics[symbol][f"{strategy}_empty_path"] += 1
                    continue
                realized_return_pct, exit_reason, trim1_hit, trim2_hit, final_hit, exit_day = result
                trade = ReplayTrade(
                    symbol=symbol.upper(),
                    strategy=strategy,
                    signal_day=signal_day.isoformat(),
                    entry_day=entry_day.isoformat(),
                    exit_day=exit_day,
                    side=side,
                    option_type=option_type,
                    level_price=level.level_price,
                    importance_score=level.importance_score,
                    contract_id=str(contract["contract_id"]),
                    strike=float(contract["strike"]),
                    expiry=str(pd.Timestamp(contract["expiration"]).date()),
                    dte_at_entry=int(contract["dte"]),
                    entry_price=round(entry_price, 4),
                    realized_return_pct=realized_return_pct,
                    win=realized_return_pct > 0,
                    exit_reason=exit_reason,
                    trim1_hit=trim1_hit,
                    trim2_hit=trim2_hit,
                    final_target_hit=final_hit,
                )
                all_trades.append(trade)
                by_symbol_strategy[f"{trade.symbol}_{trade.strategy}"].append(trade)

    overall_by_strategy: dict[str, list[ReplayTrade]] = defaultdict(list)
    for trade in all_trades:
        overall_by_strategy[trade.strategy].append(trade)

    return {
        "start_date": start_date,
        "end_date": end_date,
        "symbols": symbols,
        "top_n_levels": top_n_levels,
        "mock_signal_basis": "interest levels derived from local option chain premium/volume/open-interest clustering when UW history is unavailable",
        "policy_mode": policy.mode_name,
        "stop_loss_pct": stop_loss_pct,
        "overall": {
            strategy: _summary(rows) for strategy, rows in sorted(overall_by_strategy.items())
        },
        "by_symbol_strategy": {
            key: _summary(rows) for key, rows in sorted(by_symbol_strategy.items())
        },
        "sample_trades": [asdict(trade) for trade in all_trades[:25]],
        "all_trades": [asdict(trade) for trade in all_trades] if include_all_trades else None,
        "diagnostics": {symbol: dict(counter) for symbol, counter in diagnostics.items()},
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Replay high-vol option trades from local /data interest levels."
    )
    parser.add_argument("--symbols", nargs="+", default=["SPY", "TSLA", "META", "NVDA", "AMD"])
    parser.add_argument("--start-date", default="2025-01-02")
    parser.add_argument("--end-date", default="2025-12-12")
    parser.add_argument("--top-n-levels", type=int, default=5)
    parser.add_argument("--stop-loss-pct", type=float, default=20.0)
    args = parser.parse_args()

    payload = run_replay(
        symbols=[symbol.upper() for symbol in args.symbols],
        start_date=args.start_date,
        end_date=args.end_date,
        top_n_levels=max(args.top_n_levels, 1),
        stop_loss_pct=max(args.stop_loss_pct, 1.0),
    )
    print(json.dumps(payload, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
