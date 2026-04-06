from __future__ import annotations

import argparse
import json
import random
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from statistics import mean, median

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from strategy.options_policy import resolve_options_policy


@dataclass(frozen=True)
class WinnerBucket:
    name: str
    realized_pnl_pct: float
    probability_within_wins: float


@dataclass(frozen=True)
class SymbolModel:
    symbol: str
    monthly_trades: int
    win_rate: float
    avg_loss_pct: float
    winner_buckets: tuple[WinnerBucket, ...]
    basis: str


def _resolved_ladder_realizations() -> dict[str, float]:
    policy = resolve_options_policy("aggressive")
    trim1 = policy.first_profit_trim_fraction
    trim2 = policy.second_profit_trim_fraction
    remaining_after_trim1 = 1.0 - trim1
    remaining_after_trim2 = 1.0 - trim1 - trim2

    hit_30_then_giveback = (trim1 * policy.first_profit_trim_gain_pct) + (
        remaining_after_trim1
        * (policy.first_profit_trim_gain_pct - policy.post_trim_giveback_exit_pct)
    )
    hit_60_then_giveback = (
        (trim1 * policy.first_profit_trim_gain_pct)
        + (trim2 * policy.second_profit_trim_gain_pct)
        + (
            remaining_after_trim2
            * (policy.second_profit_trim_gain_pct - policy.post_trim_giveback_exit_pct)
        )
    )
    hit_100_final = (
        (trim1 * policy.first_profit_trim_gain_pct)
        + (trim2 * policy.second_profit_trim_gain_pct)
        + (remaining_after_trim2 * policy.final_profit_exit_gain_pct)
    )
    return {
        "hit_30_then_giveback_pct": round(hit_30_then_giveback * 100.0, 2),
        "hit_60_then_giveback_pct": round(hit_60_then_giveback * 100.0, 2),
        "hit_100_final_pct": round(hit_100_final * 100.0, 2),
    }


def _build_symbol_models(stop_loss_pct: float) -> list[SymbolModel]:
    ladder = _resolved_ladder_realizations()

    moderate = ladder["hit_30_then_giveback_pct"]
    strong = ladder["hit_60_then_giveback_pct"]
    runner = ladder["hit_100_final_pct"]

    return [
        SymbolModel(
            symbol="SPY",
            monthly_trades=4,
            win_rate=0.58,
            avg_loss_pct=-stop_loss_pct,
            winner_buckets=(
                WinnerBucket("moderate_reaction", strong, 0.60),
                WinnerBucket("runner_reaction", runner, 0.40),
            ),
            basis=(
                "Anchored to the current SPY option and underlying reaction studies. "
                "Reaction is strongest, but win rate is discounted below the tiny observed sample."
            ),
        ),
        SymbolModel(
            symbol="TSLA",
            monthly_trades=3,
            win_rate=0.50,
            avg_loss_pct=-stop_loss_pct,
            winner_buckets=(
                WinnerBucket("moderate_breakout", moderate, 0.55),
                WinnerBucket("strong_breakout", strong, 0.35),
                WinnerBucket("runner", runner, 0.10),
            ),
            basis=(
                "Based on TSLA showing some interaction edge but noisier behavior than SPY. "
                "Winners skew more moderate; reversals are violent, so win rate is kept conservative."
            ),
        ),
        SymbolModel(
            symbol="NVDA",
            monthly_trades=3,
            win_rate=0.54,
            avg_loss_pct=-stop_loss_pct,
            winner_buckets=(
                WinnerBucket("moderate_reaction", moderate, 0.45),
                WinnerBucket("strong_reaction", strong, 0.40),
                WinnerBucket("runner", runner, 0.15),
            ),
            basis=(
                "Mocked from current system evidence plus NVDA's high option liquidity/volatility. "
                "Set between SPY and TSLA because we do not yet have overlapping UW+option replay."
            ),
        ),
        SymbolModel(
            symbol="AMD",
            monthly_trades=2,
            win_rate=0.52,
            avg_loss_pct=-stop_loss_pct,
            winner_buckets=(
                WinnerBucket("moderate_breakout", moderate, 0.55),
                WinnerBucket("strong_breakout", strong, 0.35),
                WinnerBucket("runner", runner, 0.10),
            ),
            basis=(
                "Mocked proxy using AMD as another liquid high-volatility options name. "
                "Assumed slightly weaker than NVDA."
            ),
        ),
        SymbolModel(
            symbol="META",
            monthly_trades=2,
            win_rate=0.46,
            avg_loss_pct=-stop_loss_pct,
            winner_buckets=(
                WinnerBucket("moderate", moderate, 0.65),
                WinnerBucket("strong", strong, 0.30),
                WinnerBucket("runner", runner, 0.05),
            ),
            basis=(
                "Penalty model. META was the weakest in earlier stock-level exploration, "
                "so it stays in the basket as a drag/stress test rather than a favorite."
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


def _simulate_month(
    *,
    models: list[SymbolModel],
    starting_balance: float,
    risk_per_trade_pct: float,
    rng: random.Random,
) -> dict[str, float | int]:
    balance = starting_balance
    peak = starting_balance
    max_drawdown_pct = 0.0
    wins = 0
    losses = 0
    trade_count = 0

    for model in models:
        for _ in range(model.monthly_trades):
            trade_count += 1
            risk_budget = balance * risk_per_trade_pct
            premium_deployed = risk_budget / (abs(model.avg_loss_pct) / 100.0)
            if rng.random() <= model.win_rate:
                pnl_pct = _pick_winner_return(model, rng)
                wins += 1
            else:
                pnl_pct = model.avg_loss_pct
                losses += 1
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


def project_month(
    *,
    starting_balance: float,
    stop_loss_pct: float,
    simulations: int,
    seed: int,
) -> dict:
    policy = resolve_options_policy("aggressive")
    ladder = _resolved_ladder_realizations()
    models = _build_symbol_models(stop_loss_pct)
    rng = random.Random(seed)
    paths = [
        _simulate_month(
            models=models,
            starting_balance=starting_balance,
            risk_per_trade_pct=policy.max_risk_per_trade_pct,
            rng=rng,
        )
        for _ in range(simulations)
    ]
    ending_balances = sorted(path["ending_balance"] for path in paths)
    returns = sorted(path["total_return_pct"] for path in paths)
    drawdowns = sorted(path["max_drawdown_pct"] for path in paths)
    losing_month_prob = sum(1 for value in returns if value < 0) / len(returns) if returns else 0.0

    def pct(values: list[float], q: float) -> float:
        if not values:
            return 0.0
        idx = min(max(int(round((len(values) - 1) * q)), 0), len(values) - 1)
        return float(values[idx])

    return {
        "starting_balance": starting_balance,
        "simulation_count": simulations,
        "assumptions": {
            "trade_mode": "options_only",
            "basket": [model.symbol for model in models],
            "monthly_trades_total": sum(model.monthly_trades for model in models),
            "per_trade_risk_pct_of_account": policy.max_risk_per_trade_pct,
            "hard_stop_loss_pct": stop_loss_pct,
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
        "symbol_models": [asdict(model) for model in models],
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
            "losing_month_probability": round(losing_month_prob, 4),
        },
        "notes": [
            "SPY assumptions are anchored to the actual option and underlying studies we ran.",
            "TSLA and META are anchored loosely to earlier level-interaction studies.",
            "NVDA and AMD are explicit mocks because we do not yet have overlapping UW interest-map history plus option bars for them.",
            "Options are sized using the current aggressive options policy risk budget: 2% account risk per trade.",
            "Because the account only has 10k, the model compounds after each trade and assumes the 20% stop is enforceable.",
        ],
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Project one-month PnL for the current high-vol options system."
    )
    parser.add_argument("--starting-balance", type=float, default=10000.0)
    parser.add_argument("--stop-loss-pct", type=float, default=20.0)
    parser.add_argument("--simulations", type=int, default=20000)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()

    payload = project_month(
        starting_balance=max(args.starting_balance, 1000.0),
        stop_loss_pct=max(args.stop_loss_pct, 1.0),
        simulations=max(args.simulations, 1000),
        seed=args.seed,
    )
    print(json.dumps(payload, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
