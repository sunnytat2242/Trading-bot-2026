# config/ — Configuration Module

**Status:** Implemented
**Phase:** 1 (Foundation)

## Purpose

Single source of truth for all bot configuration. Every parameter, credential, and tunable value is loaded from here. No module should hardcode configuration values — everything flows through `config.settings`.

## Files

### `settings.py` — Configuration Loader

**Import:** `from config.settings import settings`

Loads configuration either from:
- a legacy flat `settings.yaml`, or
- a profile manifest `settings.yaml` composed with `settings.base.yaml` and one or more named profile files.

Environment variable references `${VAR}` are resolved from `secrets.env` or OS environment variables. Exposes a singleton `settings` object with typed attribute access.

### `config_changelog.json` — Parameter Change Log

Append-only record of every threshold change made to `settings.base.yaml`.
Each entry contains: `id`, `applied_date`, `section.field`, `old_value`, `new_value`,
`hypothesis`, `success_criteria`, `rollback_triggers`, and `baseline_metrics`.

This file is exported inside `gates_config.json` by `export_to_review_agent.py` so the
review agent can split `daily_summaries.json` into before/after windows and generate
`reports/comparisons/<id>.md` automatically after each trading day.

**Process for making a parameter change:**
1. Add an entry to `config_changelog.json` (status: `"active"`)
2. Make the corresponding change in `settings.base.yaml` with a `# chg-XXX` comment
3. If the parameter is new (not yet in the Pydantic model), add a code wire-up note in the changelog entry
4. Run `export_to_review_agent.py` — the changelog propagates to `gates_config.json`
5. After 20 trading days run `python -m strategy_lab.jobs comparison` in review_agent to evaluate

### `export_to_review_agent.py` — Review-Agent Export Flow

After market close, `scripts/export_to_review_agent.py` writes the daily files consumed by
the external review agent. The most important one for parameter review is
`gates_config.json`.

Current export flow:
- reads `config/settings.base.yaml` through `config.settings` and snapshots the current
  gate sections, including `freshness_gate`, `signals`, `risk`, and `trade_expression`
- reads `config/config_changelog.json` and embeds active parameter changes with
  hypotheses, success criteria, and rollback triggers
- reads the near-miss reject CSV and preserves per-reject `gate_measurements` so the
  review agent can compare actual values versus thresholds
- writes `gates_config.json` into the review agent data directory alongside
  `trades.json`, `open_positions.json`, `rejects.json`, and `outcomes_input.json`

Current export scope:
- `trades.json` contains all trades opened on the trade date, whether they are still
  open or already closed, with structure metadata and recorded leg fills when available
- `open_positions.json` contains the latest broker open-book snapshot plus any DB-open
  trades that were not represented in that latest broker snapshot batch

This is what lets the review agent reference exact YAML field names such as
`freshness_gate.call_fresh_breakout_max_extension_pct` or
`trade_expression.credit_spread_loss_pct` instead of making vague recommendations.

**Key Functions:**
- `_load_secrets()` — Parses `secrets.env` (key=value pairs, # comments, quotes stripped)
- `_resolve_env_vars(obj, secrets)` — Recursively resolves `${VAR}` patterns in config values (checks secrets.env first, then OS env)
- `_load_yaml()` — Loads and resolves either a flat config or a profile-composed config

**Profile Composition:**
- `settings.base.yaml` — shared defaults
- `settings.paper.yaml` — paper mode
- `settings.live.yaml` — live mode
- `settings.alpaca-options.yaml` — Alpaca options workflow
- `settings.alpaca-stocks.yaml` — Alpaca stocks workflow
- `settings.test-overrides.yaml` — explicit test-only escape hatches

**Manifest Env Overrides:**
- `TRADING_BOT_PROFILE=paper,alpaca-options` — replace profile list
- `TRADING_BOT_EXTRA_PROFILES=test-overrides` — append extra profiles

**Config Dataclasses:**

| Class | Section | Key Parameters |
|---|---|---|
| `IBKRConfig` | `ibkr` | host, port, client_id, max_data_lines (100), snapshot_scan_size (50), greeks_stream_size (8) |
| `DatabaseConfig` | `database` | host, port, name, user, password, pool_min/max. Properties: `dsn`, `async_dsn` |
| `PolygonConfig` | `polygon` | api_key, base_url, rate_limit_per_min (5 free tier) |
| `TelegramConfig` | `telegram` | bot_token, chat_id, enabled |
| `RiskConfig` | `risk` | max_risk_per_trade_pct (1%), daily_loss_cap_pct (1.5%), max_open_positions (5), pdt_limit (3) |
| `SizingConfig` | `sizing` | streak_scale (loss/win multipliers), drawdown_ladder (5/8/10/15% thresholds) |
| `OptionsConfig` | `options` | `options_mode` (`aggressive` default), DTE range (7-30), min OI (500), max spread (10%/$0.15), delta range (0.30-0.50) |
| `SignalConfig` | `signals` | ml_confidence_threshold (0.60), min_rr_ratio (3.0), min_edge_multiplier (2.0) |
| `RegimeConfig` | `regime` | ADX/Hurst thresholds, VIX percentiles, update_interval_min (30) |
| `MarketHoursConfig` | `market_hours` | no_trade_open_min (30), no_trade_close_min (15), timezone (US/Eastern) |
| `DataConfig` | `data` | historical lookbacks (2yr daily, 6mo 1h, 30d 5m), feature_warmup_bars (252) |

**Master Settings Class:**
- `settings.mode` — `"paper"`, `"live"`, or `"dev"`
- `settings.is_live` / `settings.is_paper` — convenience properties
- `settings.active_profiles` — resolved profile list, or `[]` for legacy flat config
- Singleton: `settings = Settings()` — imported everywhere

### `settings.yaml` — Configuration Values

The active `settings.yaml` is now a manifest that names runtime profiles and optional local overrides. The shared tunables live in `settings.base.yaml` plus profile files. Additional sections not yet mapped to dataclasses:
- `protect_mode` — Rule 3 override thresholds
- `execution` — marketable/passive limit spread thresholds
- `pyramiding` — 50/30/20 split with trigger percentages
- `stops` — ATR multipliers and gamma-adjusted tightening
- `profit_taking` — Profit ladder (breakeven at 1x, 25% at 2x/3x, 50% at 5x)
- `review` — Weekly review thresholds
- `paper_trading` — Go-live gates (150 trades, 3 months, Sharpe > 0.8)
- `ml` — Retrain schedule, PSI thresholds, IC retirement

### `secrets.env.example` — Credential Template

Template for `secrets.env` (gitignored). Required keys:
- `DB_PASSWORD`
- `POLYGON_API_KEY`
- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_CHAT_ID`

## Dependencies

- `pyyaml` (YAML parsing)
- `os` (environment variable fallback)

## Consumed By

Every module in the project imports `from config.settings import settings`.
