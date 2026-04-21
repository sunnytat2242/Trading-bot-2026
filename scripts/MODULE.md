# scripts/ — Entry Points, Scheduler & Utilities

**Status:** Active operator and research entry-point directory

## Purpose

Holds the repo's executable scripts: the main runtime entrypoint, scheduler and operator tooling, setup and validation helpers, enrichment/reporting jobs, and research/backtest utilities.

This file is intentionally a current map, not an exhaustive design spec. Script inventory changes faster than most other docs, so exact behavior should always be checked in each script's docstring.

Non-trivial changes to the operational scripts should still follow [docs/agent_workflow_standard.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/agent_workflow_standard.md).

## Canonical Runtime And Ops Entry Points

### `run_paper.py`

Canonical options-focused paper/live trading runtime.

Common uses:

```bash
venv/bin/python scripts/run_paper.py
venv/bin/python scripts/run_paper.py --off-hours-test
./manage.sh trade-start
```

### `scheduler.py`

Daily lifecycle orchestrator for pre-market prep, runtime launch, supervision, and orderly shutdown.

### `manage.sh`

Primary operator wrapper for database, runtime, scheduler, monitoring, and test commands.

### `install_scheduler.sh`

LaunchAgent helper for installing and managing the scheduler on macOS.

## Validation And Readiness Scripts

- `pre_market_check.py` — targeted systems checks before market open
- `pre_market_prep.py` — morning briefing and readiness/enrichment workflow
- `validate_system.py` — broader end-to-end validation helpers
- `test_pipeline.py` — live-path smoke test without normal market-hours gating
- `monitor_agent.py` — runtime monitoring helper

Operational note:

- `pre_market_prep.py` now prefers Unusual Whales 1-minute pre-market bars for
  the `SPY` / `QQQ` / `IWM` market-pulse prices, with Alpaca snapshot fallback.
  This is intentionally limited to three ETF calls per briefing run so the
  morning pulse stays live without materially increasing UW API usage.
- `pre_market_prep.py` now treats pre-market gap rows as confirmed data only:
  Alpaca is used to screen candidates, then up to eight displayed gap names are
  confirmed with UW 1-minute pre-market bars. Unconfirmed rows are suppressed
  instead of being published as current gaps.

## Data, Init, And Enrichment Scripts

- `init_db.py` and `init_zero_dte_schema.py` — schema setup
- `full_backfill.py` and `seed_historical.py` — historical/bootstrap data helpers
- `enrich_near_miss_report.py`
- `enrich_rejected_candidate_report.py`
- `enrich_trade_excursion_report.py`
- `enrich_mega_cap_override_report.py`
- `fetch_underlying_parquet.py`

## Reporting And Review Scripts

- `eod_report.py`
- `run_trade_feedback.py`
- `run_trade_review_scorecard.py`
- `save_trade_review_label.py`

## Research And Backtest Scripts

- `run_options_backtest.py`
- `run_local_options_daily_backtest.py`
- `run_strategy_family_backtests.py`
- `run_walkforward_config_sweep.py`
- `run_walkforward_realistic_stress.py`
- `run_reversal_backtest.py`
- `run_weekend_options_experiments.py`
- `run_zero_dte_backtest.py`
- `run_zero_dte_dry_run.py`
- `run_zero_dte_session.py`
- `optimize_strategy.py`
- `quick_optimize.py`
- `simulate_design_comparison.py`

## Operator-Facing Convenience Scripts

- `telegram_bot.py` — interactive operator bot
- `scan_opportunities.py` — scan-and-notify utility
- `launch_run_paper_detached.py` — detached runtime launcher helper

## Notes

- `seed_historical.py` is still a thin wrapper around the historical data helper path.
- Many scripts under this directory are research or one-off utilities; the live source of truth remains `run_paper.py`, `scheduler.py`, `manage.sh`, and the root `README.md`.
