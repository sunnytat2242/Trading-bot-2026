from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from statistics import mean, median

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.project_high_vol_option_portfolio_month import (
    _build_symbol_models,
    _resolved_ladder_realizations,
    _simulate_month,
)
from strategy.options_policy import resolve_options_policy


def project_year(
    *,
    starting_balance: float,
    stop_loss_pct: float,
    simulations: int,
    seed: int,
    deployment_mode: str,
) -> dict:
    policy = resolve_options_policy("aggressive")
    models = _build_symbol_models(stop_loss_pct)
    ladder = _resolved_ladder_realizations()

    if deployment_mode == "full_account":
        risk_per_trade_pct = stop_loss_pct / 100.0
    elif deployment_mode == "policy_2pct":
        risk_per_trade_pct = policy.max_risk_per_trade_pct
    else:
        raise ValueError(f"Unsupported deployment_mode: {deployment_mode}")

    import random

    rng = random.Random(seed)
    annual_paths: list[dict] = []
    monthly_returns_by_path: list[list[float]] = []
    monthly_end_balances_by_path: list[list[float]] = []

    for _ in range(simulations):
        balance = starting_balance
        annual_peak = starting_balance
        annual_max_drawdown_pct = 0.0
        yearly_wins = 0
        yearly_losses = 0
        yearly_trades = 0
        month_returns: list[float] = []
        month_balances: list[float] = []

        for _month in range(12):
            month = _simulate_month(
                models=models,
                starting_balance=balance,
                risk_per_trade_pct=risk_per_trade_pct,
                rng=rng,
            )
            balance = float(month["ending_balance"])
            yearly_wins += int(month["wins"])
            yearly_losses += int(month["losses"])
            yearly_trades += int(month["trades"])
            month_returns.append(float(month["total_return_pct"]))
            month_balances.append(balance)
            annual_peak = max(annual_peak, balance)
            if annual_peak > 0:
                annual_max_drawdown_pct = max(
                    annual_max_drawdown_pct,
                    ((annual_peak - balance) / annual_peak) * 100.0,
                )

        annual_paths.append(
            {
                "ending_balance": round(balance, 2),
                "total_return_pct": round(((balance / starting_balance) - 1.0) * 100.0, 4),
                "max_drawdown_pct": round(annual_max_drawdown_pct, 4),
                "wins": yearly_wins,
                "losses": yearly_losses,
                "trades": yearly_trades,
                "win_rate": round(yearly_wins / yearly_trades, 4) if yearly_trades else 0.0,
            }
        )
        monthly_returns_by_path.append(month_returns)
        monthly_end_balances_by_path.append(month_balances)

    ending_balances = sorted(path["ending_balance"] for path in annual_paths)
    returns = sorted(path["total_return_pct"] for path in annual_paths)
    drawdowns = sorted(path["max_drawdown_pct"] for path in annual_paths)
    losing_year_prob = sum(1 for value in returns if value < 0) / len(returns) if returns else 0.0

    def pct(values: list[float], q: float) -> float:
        if not values:
            return 0.0
        idx = min(max(int(round((len(values) - 1) * q)), 0), len(values) - 1)
        return float(values[idx])

    avg_monthly_returns = [
        round(mean(month[idx] for month in monthly_returns_by_path), 4) for idx in range(12)
    ]
    median_monthly_returns = [
        round(median(month[idx] for month in monthly_returns_by_path), 4) for idx in range(12)
    ]

    return {
        "starting_balance": starting_balance,
        "simulation_count": simulations,
        "deployment_mode": deployment_mode,
        "assumptions": {
            "trade_mode": "options_only",
            "basket": [model.symbol for model in models],
            "monthly_trades_total": sum(model.monthly_trades for model in models),
            "annual_trades_total": sum(model.monthly_trades for model in models) * 12,
            "hard_stop_loss_pct": stop_loss_pct,
            "per_trade_risk_pct_of_account": risk_per_trade_pct,
            "profit_system": {
                "mode": policy.mode_name,
                "first_trim_gain_pct": policy.first_profit_trim_gain_pct * 100.0,
                "first_trim_fraction": policy.first_profit_trim_fraction,
                "second_trim_gain_pct": policy.second_profit_trim_gain_pct * 100.0,
                "second_trim_fraction": policy.second_profit_trim_fraction,
                "final_exit_gain_pct": policy.final_profit_exit_gain_pct * 100.0,
                "post_trim_giveback_exit_pct": policy.post_trim_giveback_exit_pct * 100.0,
                "derived_realizations_pct": ladder,
            },
        },
        "results": {
            "expected_ending_balance": round(mean(ending_balances), 2),
            "median_ending_balance": round(median(ending_balances), 2),
            "expected_return_pct": round(mean(returns), 4),
            "median_return_pct": round(median(returns), 4),
            "p10_return_pct": round(pct(returns, 0.10), 4),
            "p25_return_pct": round(pct(returns, 0.25), 4),
            "p75_return_pct": round(pct(returns, 0.75), 4),
            "p90_return_pct": round(pct(returns, 0.90), 4),
            "expected_max_drawdown_pct": round(mean(drawdowns), 4),
            "p90_max_drawdown_pct": round(pct(drawdowns, 0.90), 4),
            "losing_year_probability": round(losing_year_prob, 4),
            "avg_monthly_return_path": avg_monthly_returns,
            "median_monthly_return_path": median_monthly_returns,
        },
        "notes": [
            "This is 12 consecutive compounded months using the same current strategy assumptions each month.",
            "SPY assumptions are the most grounded. Other symbols still include explicit mock layers.",
            "Full-account mode means the premium deployed each trade is effectively the whole account because the stop is 20%.",
        ],
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Project one-year PnL for the current high-vol options system."
    )
    parser.add_argument("--starting-balance", type=float, default=10000.0)
    parser.add_argument("--stop-loss-pct", type=float, default=20.0)
    parser.add_argument("--simulations", type=int, default=20000)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument(
        "--deployment-mode",
        choices=("policy_2pct", "full_account"),
        default="full_account",
    )
    args = parser.parse_args()

    payload = project_year(
        starting_balance=max(args.starting_balance, 1000.0),
        stop_loss_pct=max(args.stop_loss_pct, 1.0),
        simulations=max(args.simulations, 1000),
        seed=args.seed,
        deployment_mode=args.deployment_mode,
    )
    print(json.dumps(payload, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
