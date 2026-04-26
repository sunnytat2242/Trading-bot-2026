# Documentation Master

Status: current docs control plane as of 2026-04-26

This document is the starting point for documentation review, agent assignment,
and future cleanup. It separates current source-of-truth docs from active
strategy work, research notes, and archived history.

## Source-Of-Truth Order

When prose and code disagree, use this order:

1. Code and tests
2. `README.md`
3. Package `MODULE.md` files
4. Current docs listed below
5. Archived docs for historical context only

## Current Runtime And Operator Docs

Use this group for agents validating what runs today.

- [../README.md](/Users/sirichaparala/Desktop/Trading-bot-2026/README.md) - operator workflow and runtime commands
- [design_document_full.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/design_document_full.md) - current architecture overview
- [README.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/README.md) - docs guide and archive rules
- [workflow_spec.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/workflow_spec.md) - core scan-to-entry workflow
- [options_flow.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/options_flow.md) - options-specific flow
- [trader_workflow_diagram.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/trader_workflow_diagram.md) - trader-readable runtime flow
- [paper_trading_log_review_checklist.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/paper_trading_log_review_checklist.md) - live-session review checklist
- [agent_workflow_standard.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/agent_workflow_standard.md) - agent work rules

Code cross-check anchors:

- `scripts/run_paper.py`
- `engine/scan_cycle.py`
- `config/settings.py`
- `execution/order_manager.py`
- `monitoring/telegram_alerts.py`

## Module Reference Docs

Use this group for agents that need bounded module-level reviews.

- [module-map.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/module-map.md)
- [modules/scan-cycle.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/modules/scan-cycle.md)
- [modules/signal-gate.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/modules/signal-gate.md)
- [modules/ai-verdict.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/modules/ai-verdict.md)
- [modules/macro-filter.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/modules/macro-filter.md)
- [modules/portfolio-constructor.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/modules/portfolio-constructor.md)
- [modules/portfolio-risk.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/modules/portfolio-risk.md)
- [modules/position-sizer.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/modules/position-sizer.md)
- [modules/whale-filter.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/modules/whale-filter.md)
- [modules/whale-engine.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/modules/whale-engine.md)
- [modules/options-direction-engine.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/modules/options-direction-engine.md)
- [modules/strategy-center-models.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/modules/strategy-center-models.md)

## Active Strategy And Backlog Docs

Use this group for strategy agents working on near-term behavior.

- [current_strategy_deep_review_2026-04-20.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/current_strategy_deep_review_2026-04-20.md)
- [strategy_improvement_backlog_2026-04-20.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/strategy_improvement_backlog_2026-04-20.md)
- [phase_b2_implementation_spec_2026-04-20.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/phase_b2_implementation_spec_2026-04-20.md)
- [early_sector_momentum_orb_plan_2026-04-25.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/early_sector_momentum_orb_plan_2026-04-25.md)
- [early_sector_b2_tdd_workflow_2026-04-26.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/early_sector_b2_tdd_workflow_2026-04-26.md)
- [strategy_fix_order_20260402.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/strategy_fix_order_20260402.md)
- [strategy_gate_reference_20260402.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/strategy_gate_reference_20260402.md)
- [options_strategy_improvement_plan.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/options_strategy_improvement_plan.md)
- [options_engine_target_spec.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/options_engine_target_spec.md)
- [options_modes_strategy_spec.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/options_modes_strategy_spec.md)

Important current mismatch:

- B2 selector code exists in `engine/credit_spread_b2.py`.
- The live scan path still uses `_fetch_credit_spread_contracts(...)` in `engine/scan_cycle.py`.
- Keep B2 work assigned separately from generic docs cleanup until that wiring is intentional.

## Index Reaction And Range Premium Docs

Use this group for index-specific agents.

- [index_flow_strategy.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/index_flow_strategy.md)
- [index_reaction_interest_map_strategy_20260404.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/index_reaction_interest_map_strategy_20260404.md)
- [index_reaction_gamma_snapshot_format.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/index_reaction_gamma_snapshot_format.md)
- [index_reaction_gamma_snapshot.example.json](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/index_reaction_gamma_snapshot.example.json)
- [index_reaction_iron_corridor_strategy.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/index_reaction_iron_corridor_strategy.md)
- [index_range_premium_module_2026-04-21.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/index_range_premium_module_2026-04-21.md)

Code cross-check anchors:

- `engines/index_reaction/`
- `scripts/run_index_reaction.py`
- `scripts/run_index_reaction_structure_replay.py`

## Research, Reviews, And Learning Docs

Use this group for agents doing review, metrics, and post-trade learning.

- [trade_review_2026-04-20.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/trade_review_2026-04-20.md)
- [trading_reviews/2026-04-20_daily_review.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/trading_reviews/2026-04-20_daily_review.md)
- [strategy_review_packet_20260416.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/strategy_review_packet_20260416.md)
- [change_summary_2026-04-20.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/change_summary_2026-04-20.md)
- [near_miss_lane_research_20260401.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/near_miss_lane_research_20260401.md)
- [high_momentum_validation_20260331_20260401.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/high_momentum_validation_20260331_20260401.md)
- [replay_gap_analysis_20260401.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/replay_gap_analysis_20260401.md)
- [early_sector_momentum_sim_results_2026-04-25.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/early_sector_momentum_sim_results_2026-04-25.md)
- [options_strategy_experiment_log.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/options_strategy_experiment_log.md)
- [paper_trading_learning_loop.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/paper_trading_learning_loop.md)
- [trade_feedback_service_architecture.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/trade_feedback_service_architecture.md)
- [trade_feedback_query_spec.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/trade_feedback_query_spec.md)
- [trade_feedback_metrics_spec.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/trade_feedback_metrics_spec.md)

## Architecture And Refactor Workstreams

Use this group for agents planning boundaries without changing strategy behavior.

- [engine_separation_architecture.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/engine_separation_architecture.md)
- [engine_interfaces_package_map.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/engine_interfaces_package_map.md)
- [engine_separation_test_matrix.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/engine_separation_test_matrix.md)
- [scheduler_monitoring_engine_split.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/scheduler_monitoring_engine_split.md)
- [stock_parity_contract.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/stock_parity_contract.md)
- [scan_fair_coverage_architecture.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/scan_fair_coverage_architecture.md)
- [refactor-implementation-backlog.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/refactor-implementation-backlog.md)
- [duplicate-rules.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/duplicate-rules.md)
- [low-value-steps.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/low-value-steps.md)
- [safe-combination-opportunities.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/safe-combination-opportunities.md)
- [review_issues_monitoring.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/review_issues_monitoring.md)

## Archived Docs

Archived docs are retained for context and should not be assigned as current
source-of-truth unless a current doc explicitly points to them.

- [archive/legacy-architecture/](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/archive/legacy-architecture/) - older architecture/design docs replaced by `design_document_full.md`
- [archive/phase-reviews-202603/](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/archive/phase-reviews-202603/) - March phase reviews and research baseline
- [archive/completed-checklists/](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/archive/completed-checklists/) - completed or superseded checklists
- [archive/historical-strategy-notes/](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/archive/historical-strategy-notes/) - dated strategy notes and 0DTE rewrite reviews
- [archive/old-rollout-plans/](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/archive/old-rollout-plans/) - superseded rollout plans retained for decision history

## Suggested Agent Split

1. Runtime doc agent: verify `README.md`, `design_document_full.md`, `workflow_spec.md`, and `options_flow.md` against `scripts/run_paper.py` and `engine/scan_cycle.py`.
2. B2 spread agent: wire or explicitly defer `engine/credit_spread_b2.py` in the live scan path, then update `phase_b2_implementation_spec_2026-04-20.md`.
3. Early-sector agent: validate shadow-mode docs against `engine/sector_heat.py`, `engine/early_momentum.py`, `engine/scan_cycle.py`, and `learning/learning_runner.py`.
4. Index reaction agent: verify index docs against `engines/index_reaction/` and replay/export scripts.
5. Trade feedback agent: verify query, metric, and service docs against `services/trade_feedback/` and `scripts/run_trade_feedback.py`.
6. Refactor agent: review architecture split docs and identify which are still plans versus implemented boundaries.
