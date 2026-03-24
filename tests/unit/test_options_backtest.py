from __future__ import annotations

from services.options_backtest.metrics import summarize_results
from services.options_backtest.simulator import OptionsBacktestSimulator


def test_simulator_is_deterministic_for_same_inputs():
    simulator = OptionsBacktestSimulator()

    run_one = simulator.run(
        fixture_names=["green_then_giveback", "single_contract_winner"],
        strategy_variants=["strategy_a_current_aggressive", "strategy_b_daily_profit"],
    )
    run_two = simulator.run(
        fixture_names=["green_then_giveback", "single_contract_winner"],
        strategy_variants=["strategy_a_current_aggressive", "strategy_b_daily_profit"],
    )

    assert run_one["results"] == run_two["results"]
    assert run_one["manifest"]["config_hash"] == run_two["manifest"]["config_hash"]


def test_strategy_a_holds_single_contract_until_thirty_five_percent():
    simulator = OptionsBacktestSimulator()

    result = simulator.run_fixture("single_contract_winner", "strategy_a_current_aggressive")

    assert result.final_reason == "open"
    assert result.realized_pnl == 0.0


def test_strategy_b_exits_single_contract_at_twenty_percent():
    simulator = OptionsBacktestSimulator()

    result = simulator.run_fixture("single_contract_winner", "strategy_b_daily_profit")

    assert result.final_reason == "full_profit_exit"
    assert result.realized_pnl > 0
    assert len(result.exit_events) == 1


def test_strategy_c_exits_single_contract_at_fifteen_percent():
    simulator = OptionsBacktestSimulator()

    result = simulator.run_fixture("single_contract_winner", "strategy_c_fast_full_exit")

    assert result.final_reason == "full_profit_exit"
    assert result.realized_pnl > 0
    assert len(result.exit_events) == 1


def test_strategy_d_holds_single_contract_until_twenty_five_percent():
    simulator = OptionsBacktestSimulator()

    result = simulator.run_fixture("single_contract_winner", "strategy_d_balanced_runner")

    assert result.final_reason == "open"
    assert result.realized_pnl == 0.0


def test_strategy_a_exits_single_contract_at_thirty_five_percent():
    simulator = OptionsBacktestSimulator()

    result = simulator.run_fixture("single_contract_large_winner", "strategy_a_current_aggressive")

    assert result.final_reason == "full_profit_exit"
    assert len(result.exit_events) == 1


def test_green_then_giveback_produces_giveback_exit():
    simulator = OptionsBacktestSimulator()

    result = simulator.run_fixture("green_then_giveback", "strategy_a_current_aggressive")

    assert [event.reason for event in result.exit_events] == ["first_trim", "giveback_exit"]
    assert result.final_reason == "giveback_exit"


def test_low_dte_fixture_tightens_giveback_for_strategy_a():
    simulator = OptionsBacktestSimulator()

    result = simulator.run_fixture("low_dte_giveback", "strategy_a_current_aggressive")

    assert result.final_reason == "giveback_exit"


def test_quote_gap_fixture_resolves_to_missing_quote_outcome():
    simulator = OptionsBacktestSimulator()

    result = simulator.run_fixture("quote_gap", "strategy_a_current_aggressive")

    assert result.final_reason == "no_exit_due_to_missing_quote"


def test_layered_exit_produces_first_and_second_trim_for_three_plus_contracts():
    simulator = OptionsBacktestSimulator()

    result = simulator.run_fixture("layered_exit", "strategy_a_current_aggressive")

    assert [event.reason for event in result.exit_events] == ["first_trim", "second_trim", "full_profit_exit"]
    assert result.final_reason == "full_profit_exit"


def test_strategy_c_fully_exits_on_first_trim_for_multi_contract_trade():
    simulator = OptionsBacktestSimulator()

    result = simulator.run_fixture("green_then_giveback", "strategy_c_fast_full_exit")

    assert [event.reason for event in result.exit_events] == ["first_trim"]
    assert result.final_reason == "first_trim"


def test_strategy_d_trims_half_then_exits_runner_on_second_profit_target():
    simulator = OptionsBacktestSimulator()

    result = simulator.run_fixture("layered_exit", "strategy_d_balanced_runner")

    assert [event.reason for event in result.exit_events] == ["first_trim", "second_trim"]
    assert result.final_reason == "second_trim"


def test_results_are_canonically_ordered():
    simulator = OptionsBacktestSimulator()

    payload = simulator.run(
        fixture_names=["single_contract_winner", "green_then_giveback"],
        strategy_variants=["strategy_b_daily_profit", "strategy_a_current_aggressive"],
    )

    variants = [row["strategy_variant"] for row in payload["results"]]
    assert variants == sorted(variants)


def test_metrics_summary_is_grouped_by_strategy():
    simulator = OptionsBacktestSimulator()
    payload = simulator.run(
        fixture_names=["single_contract_winner", "green_then_giveback"],
        strategy_variants=["strategy_a_current_aggressive", "strategy_b_daily_profit"],
    )

    summary = summarize_results(payload["results"])

    assert sorted(summary) == ["strategy_a_current_aggressive", "strategy_b_daily_profit"]
    assert "win_rate" in summary["strategy_b_daily_profit"]


def test_metrics_summary_includes_all_four_strategies():
    simulator = OptionsBacktestSimulator()
    payload = simulator.run(
        fixture_names=["single_contract_winner"],
        strategy_variants=[
            "strategy_a_current_aggressive",
            "strategy_b_daily_profit",
            "strategy_c_fast_full_exit",
            "strategy_d_balanced_runner",
        ],
    )

    summary = summarize_results(payload["results"])

    assert sorted(summary) == [
        "strategy_a_current_aggressive",
        "strategy_b_daily_profit",
        "strategy_c_fast_full_exit",
        "strategy_d_balanced_runner",
    ]
