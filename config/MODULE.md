# config/ — Configuration Module

**Status:** Implemented
**Phase:** 1 (Foundation)

## Purpose

Single source of truth for all bot configuration. Every parameter, credential, and tunable value is loaded from here. No module should hardcode configuration values — everything flows through `config.settings`.

## Files

### `settings.py` — Configuration Loader

**Import:** `from config.settings import settings`

Loads `settings.yaml` and resolves `${VAR}` references from `secrets.env` or OS environment variables. Exposes a singleton `settings` object with typed attribute access.

**Key Functions:**
- `_load_secrets()` — Parses `secrets.env` (key=value pairs, # comments, quotes stripped)
- `_resolve_env_vars(obj, secrets)` — Recursively resolves `${VAR}` patterns in config values (checks secrets.env first, then OS env)
- `_load_yaml()` — Loads and resolves `settings.yaml`

**Config Dataclasses:**

| Class | Section | Key Parameters |
|---|---|---|
| `IBKRConfig` | `ibkr` | host, port, client_id, max_data_lines (100), snapshot_scan_size (50), greeks_stream_size (8) |
| `DatabaseConfig` | `database` | host, port, name, user, password, pool_min/max. Properties: `dsn`, `async_dsn` |
| `PolygonConfig` | `polygon` | api_key, base_url, rate_limit_per_min (5 free tier) |
| `TelegramConfig` | `telegram` | bot_token, chat_id, enabled |
| `RiskConfig` | `risk` | max_risk_per_trade_pct (1%), daily_loss_cap_pct (1.5%), max_open_positions (5), pdt_limit (3) |
| `SizingConfig` | `sizing` | streak_scale (loss/win multipliers), drawdown_ladder (5/8/10/15% thresholds) |
| `OptionsConfig` | `options` | DTE range (7-30), min OI (500), max spread (10%/$0.15), delta range (0.30-0.50) |
| `SignalConfig` | `signals` | ml_confidence_threshold (0.60), min_rr_ratio (3.0), min_edge_multiplier (2.0) |
| `RegimeConfig` | `regime` | ADX/Hurst thresholds, VIX percentiles, update_interval_min (30) |
| `MarketHoursConfig` | `market_hours` | no_trade_open_min (30), no_trade_close_min (15), timezone (US/Eastern) |
| `DataConfig` | `data` | historical lookbacks (2yr daily, 6mo 1h, 30d 5m), feature_warmup_bars (252) |

**Master Settings Class:**
- `settings.mode` — `"paper"`, `"live"`, or `"dev"`
- `settings.is_live` / `settings.is_paper` — convenience properties
- Singleton: `settings = Settings()` — imported everywhere

### `settings.yaml` — Configuration Values

All tunable parameters with comments referencing the trading rules they implement. Sections match the dataclass names above. Additional sections not yet mapped to dataclasses:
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
