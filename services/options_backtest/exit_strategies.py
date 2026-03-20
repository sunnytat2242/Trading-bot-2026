from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ExitStrategyDefinition:
    name: str
    single_contract_full_exit_gain_pct: float
    first_trim_gain_pct: float
    first_trim_fraction: float
    second_trim_gain_pct: float | None
    second_trim_fraction: float | None
    giveback_exit_pct: float
    low_dte_giveback_exit_pct: float
    low_dte_threshold: int


STRATEGY_A = ExitStrategyDefinition(
    name="strategy_a_current_aggressive",
    single_contract_full_exit_gain_pct=0.35,
    first_trim_gain_pct=0.15,
    first_trim_fraction=0.25,
    second_trim_gain_pct=0.35,
    second_trim_fraction=0.50,
    giveback_exit_pct=0.10,
    low_dte_giveback_exit_pct=0.05,
    low_dte_threshold=7,
)

STRATEGY_B = ExitStrategyDefinition(
    name="strategy_b_daily_profit",
    single_contract_full_exit_gain_pct=0.20,
    first_trim_gain_pct=0.15,
    first_trim_fraction=0.25,
    second_trim_gain_pct=0.25,
    second_trim_fraction=0.50,
    giveback_exit_pct=0.07,
    low_dte_giveback_exit_pct=0.07,
    low_dte_threshold=7,
)

STRATEGY_C = ExitStrategyDefinition(
    name="strategy_c_fast_full_exit",
    single_contract_full_exit_gain_pct=0.15,
    first_trim_gain_pct=0.15,
    first_trim_fraction=1.0,
    second_trim_gain_pct=None,
    second_trim_fraction=None,
    giveback_exit_pct=0.0,
    low_dte_giveback_exit_pct=0.0,
    low_dte_threshold=7,
)

STRATEGY_D = ExitStrategyDefinition(
    name="strategy_d_balanced_runner",
    single_contract_full_exit_gain_pct=0.25,
    first_trim_gain_pct=0.15,
    first_trim_fraction=0.50,
    second_trim_gain_pct=0.30,
    second_trim_fraction=1.0,
    giveback_exit_pct=0.05,
    low_dte_giveback_exit_pct=0.05,
    low_dte_threshold=7,
)

STRATEGIES: dict[str, ExitStrategyDefinition] = {
    STRATEGY_A.name: STRATEGY_A,
    STRATEGY_B.name: STRATEGY_B,
    STRATEGY_C.name: STRATEGY_C,
    STRATEGY_D.name: STRATEGY_D,
}


def resolve_strategy(name: str) -> ExitStrategyDefinition:
    try:
        return STRATEGIES[name]
    except KeyError as exc:
        raise ValueError(f"Unknown strategy variant: {name}") from exc
