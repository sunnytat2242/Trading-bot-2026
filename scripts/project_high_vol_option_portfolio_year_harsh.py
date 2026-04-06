from __future__ import annotations

import argparse
import json
import random
import sys
from dataclasses import dataclass
from pathlib import Path
from statistics import mean, median

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@dataclass(frozen=True)
class WinnerBucket:
    name: str
    realized_pnl_pct: float
    probability_within_wins: float


@dataclass(frozen=True)
class SymbolModel:
    symbol: str
    monthly_trades: int
    base_win_rate: float
    avg_loss_pct: float
    winner_buckets: tuple[WinnerBucket, ...]


def _build_harsh_models(stop_loss_pct: float) -> list[SymbolModel]:
    return [
        SymbolModel(
            symbol="SPY",
            monthly_trades=4,
            base_win_rate=0.50,
            avg_loss_pct=-stop_loss_pct,
            winner_buckets=(
                WinnerBucket("small", 12.0, 0.35),
                WinnerBucket("moderate", 25.0, 0.35),
                WinnerBucket("strong", 45.0, 0.20),
                WinnerBucket("runner", 70.0, 0.10),
            ),
        ),
        SymbolModel(
            symbol="TSLA",
            monthly_trades=3,
            base_win_rate=0.44,
            avg_loss_pct=-stop_loss_pct,
            winner_buckets=(
                WinnerBucket("small", 15.0, 0.40),
                WinnerBucket("moderate", 30.0, 0.35),
                WinnerBucket("strong", 50.0, 0.20),
                WinnerBucket("runner", 80.0, 0.05),
            ),
        ),
        SymbolModel(
            symbol="NVDA",
            monthly_trades=3,
            base_win_rate=0.46,
            avg_loss_pct=-stop_loss_pct,
            winner_buckets=(
                WinnerBucket("small", 15.0, 0.35),
                WinnerBucket("moderate", 28.0, 0.35),
                WinnerBucket("strong", 48.0, 0.20),
                WinnerBucket("runner", 75.0, 0.10),
            ),
        ),
        SymbolModel(
            symbol="AMD",
            monthly_trades=2,
            base_win_rate=0.43,
            avg_loss_pct=-stop_loss_pct,
            winner_buckets=(
                WinnerBucket("small", 12.0, 0.40),
                WinnerBucket("moderate", 24.0, 0.35),
                WinnerBucket("strong", 42.0, 0.20),
                WinnerBucket("runner", 65.0, 0.05),
            ),
        ),
        SymbolModel(
            symbol="META",
            monthly_trades=2,
            base_win_rate=0.40,
            avg_loss_pct=-stop_loss_pct,
            winner_buckets=(
                WinnerBucket("small", 10.0, 0.45),
                WinnerBucket("moderate", 20.0, 0.35),
                WinnerBucket("strong", 35.0, 0.15),
                WinnerBucket("runner", 55.0, 0.05),
            ),
        ),
    ]


def _pick_winner_return(model: SymbolModel, rng: random.Random) -> float:
    draw = rng.random()
    cumulative = 0.0
    for bucket in model.winner_buckets:
        cumulative += bucket.probability_within_wins
        if draw <= cumulative:
            return bucket.realized_pnl_pct
    return model.winner_buckets[-1].realized_pnl_pct


def _apply_month_regime(base_win_rate: float, month_index: int, rng: random.Random) -> float:
    roll = rng.random()
    if roll < 0.15:
        return max(0.25, base_win_rate - 0.12)
    if roll < 0.35:
        return max(0.28, base_win_rate - 0.06)
    if roll > 0.90:
        return min(0.65, base_win_rate + 0.05)
    return base_win_rate


def _simulate_month(
    *,
    models: list[SymbolModel],
    starting_balance: float,
    risk_per_trade_pct: float,
    rng: random.Random,
    month_index: int,
) -> dict:
    balance = starting_balance
    peak = starting_balance
    max_drawdown_pct = 0.0
    wins = 0
    losses = 0
    trade_count = 0
    consecutive_losses = 0

    for model in models:
        adjusted_win_rate = _apply_month_regime(model.base_win_rate, month_index, rng)
        for _ in range(model.monthly_trades):
            trade_count += 1
            effective_win_rate = adjusted_win_rate
            if consecutive_losses >= 2:
                effective_win_rate = max(0.20, effective_win_rate - 0.10)

            risk_budget = balance * risk_per_trade_pct
            premium_deployed = risk_budget / (abs(model.avg_loss_pct) / 100.0)

            if rng.random() <= effective_win_rate:
                pnl_pct = _pick_winner_return(model, rng)
                wins += 1
                consecutive_losses = 0
            else:
                loss_multiplier = 1.0
                if rng.random() < 0.10:
                    loss_multiplier = 1.15
                pnl_pct = model.avg_loss_pct * loss_multiplier
                losses += 1
                consecutive_losses += 1

            balance += premium_deployed * (pnl_pct / 100.0)
            peak = max(peak, balance)
            if peak > 0:
                max_drawdown_pct = max(max_drawdown_pct, ((peak - balance) / peak) * 100.0)

    return {
        "ending_balance": round(balance, 2),
        "total_return_pct": round(((balance / starting_balance) - 1.0) * 100.0, 4),
        "wins": wins,
        "losses": losses,
        "trades": trade_count,
        "win_rate": round(wins / trade_count, 4) if trade_count else 0.0,
        "max_drawdown_pct": round(max_drawdown_pct, 4),
    }


def project_year_harsh(
    *,
    starting_balance: float,
    stop_loss_pct: float,
    simulations: int,
    seed: int,
    deployment_fraction: float,
) -> dict:
    models = _build_harsh_models(stop_loss_pct)
    risk_per_trade_pct = deployment_fraction * (stop_loss_pct / 100.0)
    rng = random.Random(seed)
    paths: list[dict] = []

    for _ in range(simulations):
        balance = starting_balance
        annual_peak = starting_balance
        annual_max_drawdown_pct = 0.0
        monthly_returns: list[float] = []
        for month_index in range(12):
            month = _simulate_month(
                models=models,
                starting_balance=balance,
                risk_per_trade_pct=risk_per_trade_pct,
                rng=rng,
                month_index=month_index,
            )
            balance = float(month["ending_balance"])
            monthly_returns.append(float(month["total_return_pct"]))
            annual_peak = max(annual_peak, balance)
            if annual_peak > 0:
                annual_max_drawdown_pct = max(
                    annual_max_drawdown_pct,
                    ((annual_peak - balance) / annual_peak) * 100.0,
                )
        paths.append(
            {
                "ending_balance": balance,
                "total_return_pct": ((balance / starting_balance) - 1.0) * 100.0,
                "max_drawdown_pct": annual_max_drawdown_pct,
                "monthly_returns": monthly_returns,
            }
        )

    ending = sorted(p["ending_balance"] for p in paths)
    returns = sorted(p["total_return_pct"] for p in paths)
    drawdowns = sorted(p["max_drawdown_pct"] for p in paths)
    losing_year_prob = sum(1 for x in returns if x < 0) / len(returns)

    def pct(values: list[float], q: float) -> float:
        idx = min(max(int(round((len(values) - 1) * q)), 0), len(values) - 1)
        return float(values[idx])

    avg_month = [round(mean(p["monthly_returns"][i] for p in paths), 4) for i in range(12)]
    med_month = [round(median(p["monthly_returns"][i] for p in paths), 4) for i in range(12)]

    return {
        "starting_balance": starting_balance,
        "deployment_fraction": deployment_fraction,
        "effective_risk_per_trade_pct_of_account": risk_per_trade_pct,
        "simulation_count": simulations,
        "assumptions": {
            "basket": [model.symbol for model in models],
            "monthly_trades_total": sum(model.monthly_trades for model in models),
            "annual_trades_total": sum(model.monthly_trades for model in models) * 12,
            "hard_stop_loss_pct": stop_loss_pct,
            "harsh_features": [
                "lower win rates",
                "more mediocre winners",
                "monthly bad-regime penalties",
                "losing streak penalty",
                "10% chance of overshooting stop by 15%",
            ],
        },
        "results": {
            "expected_ending_balance": round(mean(ending), 2),
            "median_ending_balance": round(median(ending), 2),
            "expected_return_pct": round(mean(returns), 4),
            "median_return_pct": round(median(returns), 4),
            "p10_return_pct": round(pct(returns, 0.10), 4),
            "p25_return_pct": round(pct(returns, 0.25), 4),
            "p75_return_pct": round(pct(returns, 0.75), 4),
            "p90_return_pct": round(pct(returns, 0.90), 4),
            "expected_max_drawdown_pct": round(mean(drawdowns), 4),
            "p90_max_drawdown_pct": round(pct(drawdowns, 0.90), 4),
            "losing_year_probability": round(losing_year_prob, 4),
            "avg_monthly_return_path": avg_month,
            "median_monthly_return_path": med_month,
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Harsh 1-year projection for the current high-vol options system."
    )
    parser.add_argument("--starting-balance", type=float, default=10000.0)
    parser.add_argument("--stop-loss-pct", type=float, default=20.0)
    parser.add_argument("--simulations", type=int, default=20000)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--deployment-fraction", type=float, default=0.50)
    args = parser.parse_args()

    payload = project_year_harsh(
        starting_balance=max(args.starting_balance, 1000.0),
        stop_loss_pct=max(args.stop_loss_pct, 1.0),
        simulations=max(args.simulations, 1000),
        seed=args.seed,
        deployment_fraction=max(min(args.deployment_fraction, 1.0), 0.01),
    )
    print(json.dumps(payload, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
