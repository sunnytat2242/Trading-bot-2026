# Change Summary - 2026-04-20

## Purpose

This document summarizes the current repo changes being pushed as of `2026-04-20`.
It is intended as a reviewer-facing snapshot of what changed, why it changed, and
which areas of the system were affected.

This summary is based on the current working tree, not just a single feature.

## High-Level Themes

The pending changes fall into six broad categories:

1. Trade expression and freshness classification improvements
2. Credit spread safety, exits, and recovery handling
3. Reconciliation and broker execution reliability
4. Risk and regime logic updates
5. Review/export tooling and daily review documentation
6. Test coverage expansion around the above changes

## What Changed

### 1. Trade expression and freshness classification

Files:

- `engine/scan_cycle.py`
- `engine/trade_expression/classifier.py`
- `engine/trade_expression/selector.py`
- `config/settings.py`
- `config/settings.base.yaml`
- `config/settings.paper.yaml`
- `config/settings.yaml`

Summary:

- Added stronger freshness gating for same-day breakout setups.
- Added explicit gap-extension handling so already-extended moves are less likely to be mislabeled as `fresh_breakout`.
- Updated trade-expression classification and selection so weak or late same-day setups do not flow through the same path as cleaner early breakouts.
- Added new trade-expression settings for:
  - credit spread quality
  - gap extension thresholds
  - spread entry constraints

Why it matters:

- This addresses the pattern seen in trades like `NKTR`, where a late move was being treated as a fresh one.

### 2. Credit spread entry quality and exit logic

Files:

- `engines/options/exits.py`
- `scripts/run_paper.py`
- `execution/order_manager.py`
- `config/settings.py`

Summary:

- Tightened credit spread exit handling.
- Added short-strike breach exits.
- Added an earlier `adverse_expansion` exit when spread close cost reaches `2.0x` entry credit.
- Tightened loss thresholds used by the live monitor.
- Credit spread exits now use atomic multi-leg orders when both legs are still open.
- Added remaining-leg recovery behavior when a spread is already partially unwound at the broker.
- Normalized stored trade fingerprints so JSON-string rows do not break spread exit execution.

Why it matters:

- This was the main operational risk area found during review.
- It directly addresses the runtime failures and partial unwind problems seen around `NKTR`.

### 3. Reconciliation and broker execution reliability

Files:

- `execution/reconciliation.py`
- `data/brokers/alpaca.py`
- `data/brokers/base.py`
- `execution/order_manager.py`

Summary:

- Improved matching between broker option legs and DB trades.
- Fixed reconciliation behavior for credit spreads whose long hedge leg is the only remaining live position.
- Improved multi-leg Alpaca option support and position parsing.
- Added helper behavior for reconstructing or closing partially unwound spreads cleanly.

Why it matters:

- This reduces the chance of the bot treating a real live position as “unmanaged” or trying to close the wrong shape of position.

### 4. Risk, regime, and supporting strategy updates

Files:

- `risk/portfolio_risk.py`
- `engine/range_trend_regime.py`
- `engines/index_reaction/runtime.py`
- `data/historical.py`
- `data/vix_history.csv`
- `scripts/pre_market_prep.py`

Summary:

- Updated parts of the risk framework and portfolio controls.
- Modified range/trend regime logic.
- Updated index-reaction runtime behavior and tests.
- Updated historical data support and VIX seed data.
- Refined pre-market preparation logic and related tests.

Why it matters:

- These changes support the broader stability and environment-classification work around entries and risk selection.

### 5. Review and export tooling

Files:

- `docs/trade_review_2026-04-20.md`
- `docs/trading_reviews/2026-04-20_daily_review.md`
- `config/config_changelog.json`
- `scripts/export_to_review_agent.py`
- `scripts/replay_historical.py`
- `config/MODULE.md`

Summary:

- Added a structured trade review document for the April 20 session.
- Added / updated daily review documentation for third-party audit.
- Added config changelog tracking scaffolding.
- Added export tooling for review-agent workflows.
- Updated `gates_config.json` export coverage so the review agent now receives live
  `trade_expression` controls alongside freshness, signal, and risk settings.
- Kept the review export aligned with active changelog entries and near-miss gate
  measurements so external feedback can reference exact YAML field names.
- Expanded the daily trade export so reviewer inputs now include same-day open trades
  and a separate `open_positions.json` broker/open-book snapshot.
- Added historical replay tooling.

Why it matters:

- These files improve reviewability, traceability, and external audit readiness.

### 6. Test coverage expansion

Files:

- `tests/unit/test_credit_spread_exits.py`
- `tests/unit/test_credit_spread_scan_cycle.py`
- `tests/unit/test_execution_reconciliation.py`
- `tests/unit/test_freshness_gate.py`
- `tests/unit/test_order_manager_option_pricing.py`
- `tests/unit/test_run_paper_options_monitoring.py`
- `tests/unit/test_trade_expression_selector.py`
- `tests/unit/test_index_reaction_runtime.py`
- `tests/unit/test_portfolio_risk.py`
- `tests/unit/test_pre_market_prep.py`
- `tests/unit/test_range_trend_regime.py`
- `tests/unit/test_settings_validation.py`
- `tests/unit/test_signal_gate.py`

Summary:

- Added direct tests for:
  - credit spread entry hard blocks
  - credit spread exit behavior
  - partial spread exit recovery
  - reconciliation of spread legs
  - gap-extension freshness classification
  - selector/classifier changes
  - monitoring path behavior
- Updated related risk/runtime tests where behavior shifted.

Why it matters:

- The changes are not just code edits; they are backed by targeted unit coverage around the exact failure modes discovered.

## Most Important Functional Outcomes

The most important current outcomes of this change set are:

1. Late same-day moves are less likely to be treated as fresh breakouts.
2. Credit spreads have better entry guardrails.
3. Credit spreads have safer and earlier exit paths.
4. Partially unwound spreads can be recovered more safely.
5. Reconciliation between broker and DB is better for multi-leg option positions.
6. The repo now contains reviewer-facing documentation for the `2026-04-20` session.
7. The index reaction engine now phantom-closes expired corridor rows with no
   remaining broker legs, so stale DB state cannot block new `SPY` entries.

## Files Added

- `config/config_changelog.json`
- `docs/change_summary_2026-04-20.md`
- `docs/trade_review_2026-04-20.md`
- `docs/trading_reviews/2026-04-20_daily_review.md`
- `scripts/export_to_review_agent.py`
- `scripts/replay_historical.py`

## Notes

- This summary does not claim every change originated from one subtask; it documents the current pending state of the repository before push.
- The largest trade-policy changes are concentrated in freshness classification, credit spread handling, and reconciliation.
