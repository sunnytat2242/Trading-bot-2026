"""
Configuration loader — single source of truth.

Uses Pydantic v2 for runtime validation. Invalid configs are rejected
at startup with clear error messages (e.g., negative loss cap, inverted
DTE range). Learned from ThetaGang's battle-tested config system.

Usage:
    from config.settings import settings
    print(settings.ibkr.host)
    print(settings.risk.max_risk_per_trade_pct)
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

from config.instruments import SEED_INSTRUMENTS

logger = logging.getLogger(__name__)

_DEALER_TAPE_SEED_TICKERS: tuple[str, ...] = tuple(
    symbol
    for symbol, _name, sector, _industry in SEED_INSTRUMENTS
    if str(sector or "").strip().upper() != "ETF"
)


# ---- Path resolution ----

_CONFIG_DIR = Path(__file__).parent
_PROJECT_ROOT = _CONFIG_DIR.parent
_SETTINGS_FILE = _CONFIG_DIR / "settings.yaml"
_SECRETS_FILE = _CONFIG_DIR / "secrets.env"
_PROFILE_PREFIX = "settings."
_PROFILE_SUFFIX = ".yaml"


def _load_secrets(secrets_file: Path | None = None) -> dict[str, str]:
    """Load key=value pairs from secrets.env (if it exists)."""
    secrets = {}
    path = secrets_file or _SECRETS_FILE
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                secrets[key.strip()] = value.strip().strip('"').strip("'")
    return secrets


def _resolve_env_vars(obj: Any, secrets: dict[str, str]) -> Any:
    """Recursively resolve ${VAR} references in config values."""
    if isinstance(obj, str):
        pattern = re.compile(r"\$\{(\w+)\}")

        def replacer(match):
            var_name = match.group(1)
            # Check secrets.env first, then OS env
            return secrets.get(var_name, os.environ.get(var_name, match.group(0)))

        return pattern.sub(replacer, obj)
    elif isinstance(obj, dict):
        return {k: _resolve_env_vars(v, secrets) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [_resolve_env_vars(item, secrets) for item in obj]
    return obj


def _load_yaml_file(path: Path) -> dict[str, Any]:
    """Load a single YAML file into a dict."""
    with open(path) as f:
        raw = yaml.safe_load(f) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"Config file must contain a YAML mapping: {path}")
    return raw


def _deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge overlay into base without mutating inputs."""
    merged = dict(base)
    for key, value in overlay.items():
        if key in merged and isinstance(merged[key], dict) and isinstance(value, dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _parse_profile_list(value: str | None) -> list[str]:
    if not value:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def _profile_path(config_dir: Path, profile_name: str) -> Path:
    return config_dir / f"{_PROFILE_PREFIX}{profile_name}{_PROFILE_SUFFIX}"


def _load_yaml(config_path: Path | None = None) -> tuple[dict[str, Any], list[str], str]:
    """
    Load configuration with compatibility for both:
    - legacy flat settings.yaml
    - profile manifest settings.yaml + layered profile files
    """
    path = config_path or _SETTINGS_FILE
    raw = _load_yaml_file(path)
    local_secrets = path.parent / "secrets.env"
    secrets = _load_secrets(local_secrets if local_secrets.exists() else _SECRETS_FILE)

    if "profiles" not in raw:
        return _resolve_env_vars(raw, secrets), [], str(path)

    config_dir = path.parent
    base_path = config_dir / "settings.base.yaml"
    active_profiles = list(raw.get("profiles", []))

    env_profiles = _parse_profile_list(os.environ.get("TRADING_BOT_PROFILE"))
    if env_profiles:
        active_profiles = env_profiles

    extra_profiles = _parse_profile_list(os.environ.get("TRADING_BOT_EXTRA_PROFILES"))
    for profile in extra_profiles:
        if profile not in active_profiles:
            active_profiles.append(profile)

    merged: dict[str, Any] = {}
    if base_path.exists():
        merged = _load_yaml_file(base_path)

    for profile_name in active_profiles:
        profile_path = _profile_path(config_dir, profile_name)
        if not profile_path.exists():
            raise FileNotFoundError(f"Config profile '{profile_name}' not found at {profile_path}")
        merged = _deep_merge(merged, _load_yaml_file(profile_path))

    manifest_overrides = {
        key: value for key, value in raw.items() if key not in {"profiles", "overrides"}
    }
    if manifest_overrides:
        merged = _deep_merge(merged, manifest_overrides)
    if isinstance(raw.get("overrides"), dict):
        merged = _deep_merge(merged, raw["overrides"])

    return _resolve_env_vars(merged, secrets), active_profiles, str(path)


# ---- Config models (Pydantic v2) ----
# These provide attribute access with runtime validation.
# Any new section in settings.yaml needs a corresponding class here.


class IBKRConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = Field(default=7497, gt=0, le=65535)
    client_id: int = Field(default=1, ge=0)
    timeout_sec: int = Field(default=30, gt=0)
    max_data_lines: int = Field(default=100, gt=0, le=200)
    snapshot_scan_size: int = Field(default=50, gt=0)
    greeks_stream_size: int = Field(default=8, gt=0)
    persistent_stream_size: int = Field(default=3, gt=0)
    watchdog_interval_sec: int = Field(default=5, gt=0)
    reconnect_delay_sec: float = Field(default=1.5, gt=0)
    max_reconnect_attempts: int = Field(default=10, gt=0)
    snapshot_pacing_sec: float = Field(default=0.2, ge=0)
    greeks_settle_sec: float = Field(default=1.0, ge=0)

    model_config = {"frozen": False}


class DatabaseConfig(BaseModel):
    host: str = "localhost"
    port: int = Field(default=5432, gt=0, le=65535)
    name: str = "trading_bot"
    user: str = "bot"
    password: str = ""
    pool_min: int = Field(default=2, gt=0)
    pool_max: int = Field(default=10, gt=0)

    model_config = {"frozen": False}

    @property
    def dsn(self) -> str:
        return f"postgresql://{self.user}:{self.password}@{self.host}:{self.port}/{self.name}"

    @property
    def async_dsn(self) -> str:
        return (
            f"postgresql+asyncpg://{self.user}:{self.password}@{self.host}:{self.port}/{self.name}"
        )


class PolygonConfig(BaseModel):
    api_key: str = ""
    base_url: str = "https://api.polygon.io"
    news_poll_interval_sec: int = Field(default=300, gt=0)
    rate_limit_per_min: int = Field(default=5, gt=0)

    model_config = {"frozen": False}


class TelegramConfig(BaseModel):
    bot_token: str = ""
    chat_id: str = ""
    enabled: bool = True

    model_config = {"frozen": False}


class RiskConfig(BaseModel):
    max_risk_per_trade_pct: float = Field(default=0.10, gt=0, le=0.10)
    daily_loss_cap_pct: float = Field(default=0.015, gt=0, le=0.20)
    daily_protect_trigger_usd: float = Field(default=500, gt=0)
    max_open_positions: int = Field(default=5, gt=0, le=50)
    max_per_sector: int = Field(default=2, gt=0)
    max_correlated_positions: int = Field(default=3, gt=0)
    correlation_block_threshold: float = Field(default=0.75, gt=0, le=1.0)
    correlation_resume_threshold: float = Field(default=0.65, gt=0, le=1.0)
    correlation_lookback_days: int = Field(default=10, gt=0)
    portfolio_beta_cap: float = Field(default=2.0, gt=0)
    max_premium_at_risk_pct: float = Field(default=0.08, gt=0, le=1.0)
    max_abs_portfolio_net_delta_shares: float = Field(default=1000.0, ge=0)
    max_abs_portfolio_net_delta_pct_equity: float = Field(default=0.01, ge=0, le=1.0)
    max_abs_ticker_net_delta_shares: float = Field(default=500.0, ge=0)
    max_abs_ticker_net_delta_pct_equity: float = Field(default=0.005, ge=0, le=1.0)
    max_gross_premium_pct_equity: float = Field(default=0.15, ge=0, le=1.0)
    max_ticker_gross_premium_pct_equity: float = Field(default=0.06, ge=0, le=1.0)
    max_single_expiry_premium_pct_equity: float = Field(default=0.10, ge=0, le=1.0)
    max_front_week_premium_pct_equity: float = Field(default=0.08, ge=0, le=1.0)
    max_gross_vega_dollars_per_iv_point: float = Field(default=3000.0, ge=0)
    max_ticker_gross_vega_dollars_per_iv_point: float = Field(default=1500.0, ge=0)
    max_gross_gamma_1pct_dollars: float = Field(default=2000.0, ge=0)
    max_daily_slippage_pct: float = Field(default=0.005, ge=0, le=0.10)
    pdt_limit: int = Field(default=3, ge=0, le=3)
    kill_switch_on_trigger: str = Field(
        default="block_only", pattern="^(block_only|block_and_close)$"
    )
    account_min_for_no_pdt: int = Field(default=25000, gt=0)
    max_hold_days_stocks: int = Field(default=20, gt=0)
    max_hold_days_options: int = Field(default=0, ge=0)  # 0 = use DTE/2 dynamically

    model_config = {"frozen": False}

    @model_validator(mode="after")
    def check_correlation_thresholds(self):
        if self.correlation_resume_threshold >= self.correlation_block_threshold:
            raise ValueError(
                f"correlation_resume_threshold ({self.correlation_resume_threshold}) "
                f"must be less than correlation_block_threshold ({self.correlation_block_threshold})"
            )
        return self


class SizingConfig(BaseModel):
    streak_scale: dict = Field(
        default_factory=lambda: {
            "loss_2": 0.75,
            "loss_3": 0.50,
            "loss_4_plus": 0.25,
            "win_3": 1.00,
            "win_5_plus": 1.25,
        }
    )
    drawdown_ladder: dict = Field(
        default_factory=lambda: {"pct_5": 0.75, "pct_8": 0.50, "pct_10": 0, "pct_15": -1}
    )

    model_config = {"frozen": False}


class OptionsConfig(BaseModel):
    options_mode: Literal["aggressive", "stable"] = "aggressive"
    aggressive_max_risk_per_trade_pct: float = Field(default=0.02, gt=0, le=0.10)
    min_dte: int = Field(default=7, ge=0)
    preferred_dte_min: int = Field(default=14, ge=0)
    preferred_dte_max: int = Field(default=30, gt=0)
    min_open_interest: int = Field(default=500, ge=0)
    preferred_open_interest: int = Field(default=1000, ge=0)
    max_spread_pct: float = Field(default=0.10, gt=0, le=1.0)
    max_spread_abs: float = Field(default=0.15, gt=0)
    min_daily_volume: int = Field(default=100, ge=0)
    premium_decay_stop_pct: float = Field(default=0.40, gt=0, le=1.0)
    premium_check_interval_min: int = Field(default=30, gt=0)
    delta_min: float = Field(default=0.30, gt=0, le=1.0)
    delta_max: float = Field(default=0.50, gt=0, le=1.0)
    # Exclude broad-market index ETFs (SPY/QQQ/IWM/DIA/VTI/VOO) from the
    # main options scanner. The dedicated index_reaction engine owns those
    # underlyings on its own paper account; excluding them here prevents
    # cross-engine SPY/QQQ overlap on the same account family.
    exclude_index_etfs: bool = False

    model_config = {"frozen": False}

    @model_validator(mode="after")
    def check_dte_range(self):
        if self.preferred_dte_min >= self.preferred_dte_max:
            raise ValueError(
                f"preferred_dte_min ({self.preferred_dte_min}) "
                f"must be less than preferred_dte_max ({self.preferred_dte_max})"
            )
        if self.min_dte > self.preferred_dte_min:
            raise ValueError(
                f"min_dte ({self.min_dte}) must be ≤ preferred_dte_min ({self.preferred_dte_min})"
            )
        return self

    @model_validator(mode="after")
    def check_delta_range(self):
        if self.delta_min >= self.delta_max:
            raise ValueError(
                f"delta_min ({self.delta_min}) must be less than delta_max ({self.delta_max})"
            )
        return self


class TradeExpressionConfig(BaseModel):
    enabled: bool = False
    shadow_mode: bool = True
    fail_closed_on_missing_inputs: bool = True
    enable_debit_spreads: bool = False
    enable_credit_spreads: bool = False
    enable_iron_condors: bool = False
    allow_legacy_directional_fallback: bool = True
    # Credit spread execution parameters
    credit_spread_width: float = Field(default=5.0, gt=0)
    credit_spread_profit_pct: float = Field(default=0.50, gt=0, le=1.0)
    credit_spread_adverse_cost_multiple: float = Field(default=2.0, gt=1.0)
    credit_spread_loss_pct: float = Field(default=1.25, gt=0)
    credit_spread_short_strike_breach_buffer_pct: float = Field(default=0.0, ge=0, le=1.0)
    credit_spread_max_short_delta_abs: float = Field(default=0.30, gt=0, le=1.0)
    credit_spread_min_credit_pct_of_width: float = Field(default=0.30, gt=0, le=1.0)
    credit_spread_min_ev: float = Field(default=0.0, ge=0)
    credit_spread_min_breakeven_buffer_pct: float = Field(default=0.01, ge=0, le=1.0)
    # Block credit spreads on stocks already in a strong intraday momentum move.
    # Raised from 0.08 → 0.05 after 2026-04-20: NKTR +19% and MXL +22% spread
    # losses showed that IV expansion on catalyst-day entries destroys economics.
    credit_spread_max_stock_intraday_move_pct: float = Field(default=0.05, ge=0, le=1.0)
    # Root-cause gates (2026-04-20 post-mortem):
    # IV/HV ratio: if options market is pricing 2x+ historical vol, a catalyst is
    # anticipated — this is a discovery move, not a fluctuation. Selling premium
    # against it is structurally wrong regardless of velocity or credit ratio.
    # Set to 0.0 to disable (e.g. when implied_vol data unavailable).
    credit_spread_max_iv_hv_ratio: float = Field(default=2.0, ge=0)
    # Earnings proximity: stock in an event-anticipation regime within N days.
    # The IV elevation and binary outcome make premium collection unreliable.
    # Set to 0 to disable.
    credit_spread_min_days_from_earnings: int = Field(default=14, ge=0)
    # Block stock market orders when bid-ask spread exceeds this % of price.
    # Prevents market-order slippage on wide-spread ETFs like SOXL.
    max_stock_entry_spread_pct: float = Field(default=0.005, ge=0, le=1.0)

    model_config = {"frozen": False}


class SignalConfig(BaseModel):
    ml_confidence_threshold: float = Field(default=0.60, ge=0, le=1.0)
    ensemble_min_models_agree: int = Field(default=2, gt=0)
    min_confirming_indicators: int = Field(default=2, ge=0)
    min_rr_ratio: float = Field(default=3.0, gt=0)
    min_rr_ratio_swing: float = Field(default=5.0, gt=0)
    min_edge_multiplier: float = Field(default=2.0, gt=0)
    min_pattern_win_rate: float = Field(default=0.55, gt=0, le=1.0)
    min_pattern_occurrences: int = Field(default=30, gt=0)
    high_confidence_override: float = Field(default=0.80, ge=0, le=1.0)

    model_config = {"frozen": False}


class RegimeConfig(BaseModel):
    adx_trending_threshold: int = Field(default=25, gt=0, le=100)
    adx_mean_rev_threshold: int = Field(default=20, gt=0, le=100)
    hurst_trending_threshold: float = Field(default=0.55, gt=0, le=1.0)
    hurst_mean_rev_threshold: float = Field(default=0.45, gt=0, le=1.0)
    use_absolute_vix_thresholds: bool = False
    vix_crisis_percentile: int = Field(default=90, gt=0, le=100)
    vix_high_vol_percentile: int = Field(default=70, gt=0, le=100)
    vix_low_vol_percentile: int = Field(default=20, gt=0, le=100)
    vix_calm_threshold: float = Field(default=15.0, gt=0.0)
    vix_normal_threshold: float = Field(default=20.0, gt=0.0)
    vix_elevated_threshold: float = Field(default=25.0, gt=0.0)
    vix_crisis_threshold: float = Field(default=35.0, gt=0.0)
    vix_extreme_crisis_threshold: float = Field(default=50.0, gt=0.0)
    realized_vol_high_ratio: float = Field(default=1.5, gt=0)
    spy_direction_change_choppy: int = Field(default=3, gt=0)
    update_interval_min: int = Field(default=30, gt=0)
    hurst_lookback_days: int = Field(default=60, gt=0)
    crisis_policy: Literal["block_all", "restricted"] = "block_all"
    crisis_position_size_multiplier: float = Field(default=0.33, gt=0.0, le=1.0)
    crisis_require_large_cap_or_liquid: bool = True
    crisis_large_cap_tickers: list[str] = Field(default_factory=list)
    crisis_min_underlying_adv20: float = Field(default=100_000_000.0, gt=0.0)
    crisis_block_overbought_breakout_longs: bool = True
    crisis_fail_closed_on_missing_metadata: bool = True
    crisis_allowed_ai_recommendations: list[str] = Field(
        default_factory=lambda: ["buy", "strong_buy", "mechanical_buy"]
    )
    crisis_allowed_setup_types: list[str] = Field(default_factory=lambda: ["continuation"])
    crisis_reduced_time_stop_days: int = Field(default=5, ge=0)
    enable_recovery_regime: bool = False

    # VIX trend downgrade: CRISIS → HIGH_VOL when VIX is declining from recent peak.
    # Paper-only feature flag. Only applies in the 90-max_percentile band.
    vix_trend_downgrade_enabled: bool = False
    vix_trend_downgrade_min_decline_pct: float = Field(default=5.0, gt=0.0)
    vix_trend_downgrade_max_percentile: float = Field(default=95.0, gt=0.0, le=100.0)
    vix_trend_downgrade_lookback: int = Field(default=3, ge=2, le=10)

    model_config = {"frozen": False}

    @model_validator(mode="after")
    def check_vix_percentiles(self):
        if not (
            self.vix_low_vol_percentile < self.vix_high_vol_percentile < self.vix_crisis_percentile
        ):
            raise ValueError(
                f"VIX percentiles must be in order: "
                f"low ({self.vix_low_vol_percentile}) < "
                f"high ({self.vix_high_vol_percentile}) < "
                f"crisis ({self.vix_crisis_percentile})"
            )
        return self

    @model_validator(mode="after")
    def check_hurst_thresholds(self):
        if self.hurst_mean_rev_threshold >= self.hurst_trending_threshold:
            raise ValueError(
                f"hurst_mean_rev_threshold ({self.hurst_mean_rev_threshold}) "
                f"must be less than hurst_trending_threshold ({self.hurst_trending_threshold})"
            )
        return self

    @model_validator(mode="after")
    def check_absolute_vix_thresholds(self):
        if not (
            self.vix_calm_threshold
            < self.vix_normal_threshold
            < self.vix_elevated_threshold
            < self.vix_crisis_threshold
            < self.vix_extreme_crisis_threshold
        ):
            raise ValueError(
                "Absolute VIX thresholds must be in order: "
                f"calm ({self.vix_calm_threshold}) < "
                f"normal ({self.vix_normal_threshold}) < "
                f"elevated ({self.vix_elevated_threshold}) < "
                f"crisis ({self.vix_crisis_threshold}) < "
                f"extreme ({self.vix_extreme_crisis_threshold})"
            )
        return self


class MarketHoursConfig(BaseModel):
    no_trade_open_min: int = Field(default=30, ge=0)
    no_trade_close_min: int = Field(default=15, ge=0)
    pre_market_scan_time: str = "08:30"
    market_open: str = "09:30"
    market_close: str = "16:00"
    timezone: str = "US/Eastern"

    model_config = {"frozen": False}


class DataConfig(BaseModel):
    historical_daily_years: int = Field(default=2, gt=0)
    historical_1h_months: int = Field(default=6, gt=0)
    historical_5m_days: int = Field(default=30, gt=0)
    daily_backfill_timeout_sec: int = Field(default=15, gt=0)
    iv_surface_tickers: int = Field(default=20, gt=0)
    iv_surface_history_weeks: int = Field(default=52, gt=0)
    bar_partition_months: int = Field(default=12, gt=0)
    feature_warmup_bars: int = Field(default=252, gt=0)

    model_config = {"frozen": False}


class AnthropicConfig(BaseModel):
    api_key: str = ""
    model: str = "claude-haiku-4-5-20251001"
    max_tokens: int = Field(default=1024, gt=0)
    enabled: bool = True
    deep_model: str = ""  # empty = same as model; e.g. "claude-sonnet-4-20250514"
    deep_max_tokens: int = Field(default=4096, gt=0)
    daily_cost_limit_usd: float = Field(default=5.0, ge=0)

    model_config = {"frozen": False}


class AutoLearningConfig(BaseModel):
    enabled: bool = True
    promotion_evaluator_enabled: bool = True
    use_ai_review_context: bool = True
    auto_apply_paper_promotions: bool = False
    human_approval_required_for_live: bool = True
    min_shadow_trading_days: int = Field(default=5, ge=1, le=60)
    min_shadow_trades: int = Field(default=15, ge=1, le=500)
    min_option_30m_win_rate: float = Field(default=0.55, ge=0.0, le=1.0)
    min_avg_option_30m_return: float = Field(default=0.0, ge=-1.0, le=10.0)
    min_median_option_30m_return: float = Field(default=0.0, ge=-1.0, le=10.0)
    max_severe_fakeouts: int = Field(default=2, ge=0, le=100)
    severe_fakeout_option_return: float = Field(default=-0.35, ge=-1.0, le=0.0)
    paper_max_trades_per_day: int = Field(default=1, ge=1, le=10)
    paper_max_starter_risk_pct: float = Field(default=0.025, gt=0.0, le=0.10)
    promotion_output_dir: str = "data/learning_reviews"

    model_config = {"frozen": False}


class FinnhubConfig(BaseModel):
    api_key: str = ""
    base_url: str = "https://finnhub.io"
    rate_limit_per_min: int = Field(default=60, gt=0)

    model_config = {"frozen": False}


class WhaleEngineConfig(BaseModel):
    """Master switch for the isolated whale-flow runtime module."""

    enabled: bool = False
    alerts_enabled: bool = False
    index_alerts_enabled: bool = False
    watchlist_alerts_enabled: bool = False
    index_volume_alerts_enabled: bool = False
    alert_flow_limit: int = Field(default=5, ge=1, le=50)
    alert_min_total_premium: float = Field(default=250_000.0, gt=0.0)
    alert_min_score: int = Field(default=50, ge=0, le=100)
    alert_max_age_minutes: float = Field(default=60.0, ge=0.0, le=1440.0)
    hourly_telegram_alerts_enabled: bool = False
    hourly_telegram_interval_sec: int = Field(default=3600, ge=300, le=86400)
    hourly_telegram_min_total_premium: float = Field(default=10_000_000.0, gt=0.0)
    hourly_telegram_max_alerts: int = Field(default=3, ge=1, le=10)
    index_volume_alert_recent_bars: int = Field(default=5, ge=1, le=30)
    index_volume_alert_baseline_bars: int = Field(default=30, ge=5, le=2500)
    index_volume_alert_min_ratio: float = Field(default=3.0, gt=1.0, le=50.0)
    index_volume_alert_min_move_pct: float = Field(default=0.10, ge=0.0, le=20.0)
    index_volume_alert_min_total_volume: int = Field(default=250_000, ge=0)
    reversal_enabled: bool = False
    reversal_telemetry_enabled: bool = True
    reversal_confidence_enabled: bool = True
    reversal_strictness_mode: Literal["loose", "balanced", "strict"] = "loose"
    reversal_required_tide_samples: int = Field(default=2, ge=1, le=5)
    reversal_min_tide_alignment_votes: int = Field(default=2, ge=1, le=3)
    reversal_tide_min_directional_share: float = Field(default=0.10, ge=0.0, le=1.0)
    reversal_exposure_significance_ratio: float = Field(default=0.75, gt=0.0, le=5.0)
    reversal_greek_timeframe: str = "2M"
    reversal_spot_strike_limit: int = Field(default=100, ge=1, le=500)
    reversal_spot_wall_distance_pct: float = Field(default=0.02, gt=0.0, le=0.20)
    reversal_stock_volume_enabled: bool = False
    reversal_stock_volume_recent_bars: int = Field(default=5, ge=1, le=30)
    reversal_stock_volume_baseline_bars: int = Field(default=30, ge=5, le=2500)
    reversal_stock_volume_min_ratio: float = Field(default=2.0, gt=1.0, le=50.0)
    reversal_stock_volume_min_move_pct: float = Field(default=0.10, ge=0.0, le=20.0)
    paper_size_boost_enabled: bool = False
    paper_size_boost_min_score: int = Field(default=60, ge=0, le=100)
    paper_size_boost_aggressiveness: float = Field(default=0.50, ge=0.0, le=3.0)

    model_config = {"frozen": False}


class UnusualWhalesConfig(BaseModel):
    """Config for the optional Unusual Whales enrichment module."""

    enabled: bool = False
    api_key: str = ""
    base_url: str = "https://api.unusualwhales.com/api"
    rate_limit_per_min: int = Field(default=30, gt=0)

    model_config = {"frozen": False}


class UWFlowConfig(BaseModel):
    """Feature-flagged UW flow-primary settings for the early scan funnel."""

    enable_flow_primary_mode: bool = False
    enable_flow_override: bool = False
    next_session_prep_enabled: bool = False
    next_session_snapshot_enabled: bool = False
    next_session_rank_influence_enabled: bool = False
    next_session_ai_budget_priority_enabled: bool = False
    next_session_enrichment_priority_enabled: bool = False
    flow_min_premium: float = Field(default=500_000.0, gt=0.0)
    flow_strong_premium: float = Field(default=1_000_000.0, gt=0.0)
    # Compatibility knob only for now; the primary-flow classifier remains
    # strict-side-only and does not broaden CALL/PUT direction when disabled.
    flow_require_ask_side: bool = True
    flow_require_volume_gt_oi: bool = True
    flow_max_dte_days: int = Field(default=60, ge=1, le=365)
    flow_fail_closed_on_missing: bool = True
    enable_recovery_probe_override: bool = False
    recovery_probe_min_confidence: float = Field(default=0.80, ge=0.0, le=1.0)
    recovery_probe_size_multiplier: float = Field(default=0.33, gt=0.0, le=0.5)

    model_config = {"frozen": False}

    @model_validator(mode="after")
    def validate_premium_thresholds(self):
        if self.flow_strong_premium < self.flow_min_premium:
            raise ValueError(
                "flow_strong_premium must be greater than or equal to flow_min_premium"
            )
        return self


class IndexReactionConfig(BaseModel):
    """Config for the standalone SPY/QQQ index reaction engine."""

    enabled: bool = False
    runtime_enabled: bool = False
    symbols: tuple[str, ...] = ("SPY", "QQQ")
    spy_context_symbols: tuple[str, ...] = ("SPX", "SPXW")
    premarket_snapshot_times: tuple[str, ...] = ("08:00", "09:20")
    intraday_snapshot_times: tuple[str, ...] = ("10:00", "11:00", "13:30")
    snapshot_actionable_sessions: tuple[str, ...] = ("premarket", "regular")
    snapshot_aggregate_window_minutes: int = Field(default=5, ge=0, le=60)
    # Maximum age of artifact rows considered for the live-flow-empty
    # resilience fallback in build_and_persist_snapshots. Anything older is
    # treated as stale and ignored so prior-session rows can't override
    # current intraday state. 24h covers an overnight gap; tighten for
    # tighter freshness, loosen up to a week if needed for low-traffic
    # symbols.
    artifact_fallback_max_age_hours: float = Field(default=24.0, gt=0.0, le=168.0)
    snapshot_allow_context_inference: bool = False
    snapshot_context_min_premium: float = Field(default=1_500_000.0, gt=0.0)
    snapshot_context_score_multiplier: float = Field(default=0.60, gt=0.0, le=1.0)
    snapshot_dual_channel_mode: bool = False
    snapshot_zone_min_premium: float = Field(default=3_000_000.0, gt=0.0)
    snapshot_zone_require_ask_aggressive: bool = True
    snapshot_lookback_hours: int = Field(default=18, ge=1, le=48)
    snapshot_ttl_hours: int = Field(default=18, ge=1, le=48)
    snapshot_directory: str = "data/research/index_reaction"
    zone_top_n: int = Field(default=3, ge=1, le=10)
    zone_cluster_width_pct: float = Field(default=0.003, gt=0.0, le=0.05)
    min_flow_premium: float = Field(default=5_000_000.0, gt=0.0)
    strong_flow_premium: float = Field(default=10_000_000.0, gt=0.0)
    max_dte_days: int = Field(default=14, ge=1, le=90)
    near_atm_pct: float = Field(default=0.01, gt=0.0, le=0.10)
    min_zone_score: float = Field(default=2.5, gt=0.0, le=50.0)
    material_update_premium: float = Field(default=10_000_000.0, gt=0.0)
    material_zone_change_pct: float = Field(default=0.20, gt=0.0, le=1.0)
    gamma_provider: Literal["none", "file"] = "none"
    gamma_snapshot_path: str = ""
    allow_trading_without_gamma: bool = False
    allow_price_action_fallback: bool = (
        True  # trade breakout/breakdown from prior-day/OR levels when UW flow is absent
    )
    gamma_warn_age_hours: int = Field(default=8, ge=1, le=72)
    gamma_max_age_hours: int = Field(default=24, ge=1, le=168)
    gamma_refresh_cooldown_sec: int = Field(default=300, ge=60, le=3600)
    gamma_near_flip_pct: float = Field(default=0.003, gt=0.0, le=0.05)
    gamma_near_wall_pct: float = Field(default=0.003, gt=0.0, le=0.05)
    artifact_max_total_records: int = Field(default=200, ge=20, le=2000)
    artifact_min_records_per_symbol: int = Field(default=25, ge=1, le=250)
    poll_interval_sec: int = Field(default=120, ge=1, le=300)
    bar_timeframe: str = "1Min"
    bar_lookback_minutes: int = Field(default=20, ge=3, le=240)
    confirmation_bars: int = Field(default=2, ge=1, le=5)
    volume_lookback_bars: int = Field(default=10, ge=3, le=50)
    volume_recent_bars: int = Field(default=3, ge=1, le=10)
    volume_confirm_multiple: float = Field(default=1.5, gt=1.0, le=10.0)
    range_trend_lookback_bars: int = Field(default=20, ge=5, le=100)
    range_trend_touch_tolerance_pct: float = Field(default=0.002, gt=0.0, le=0.02)
    range_trend_ma_period: int = Field(default=20, ge=5, le=100)
    range_trend_ma_slope_lookback_bars: int = Field(default=10, ge=1, le=50)
    range_trend_ma_slope_threshold: float = Field(default=0.002, gt=0.0, le=0.05)
    range_trend_atr_period: int = Field(default=14, ge=2, le=50)
    range_trend_atr_avg_bars: int = Field(default=50, ge=10, le=200)
    range_trend_atr_compression_threshold: float = Field(default=0.80, gt=0.0, le=3.0)
    range_trend_breakout_threshold_pct: float = Field(default=0.002, gt=0.0, le=0.05)
    crash_regime_drop_pct: float = Field(default=0.015, gt=0.0, le=0.10)
    crash_volume_confirm_multiple: float = Field(default=0.85, gt=0.0, le=10.0)
    breakout_max_distance_pct: float = Field(default=0.005, gt=0.0, le=0.05)
    late_entry_block_pct: float = Field(default=0.015, gt=0.0, le=0.10)
    corridor_min_confidence: float = Field(default=0.50, ge=0.0, le=1.0)
    corridor_block_fallback_compression: bool = True
    corridor_bias_guard_enabled: bool = True
    corridor_morning_bias_path: str = "data/runtime/morning_market_bias.json"
    corridor_live_trend_guard_enabled: bool = True
    corridor_neutral_min_side_credit_share: float = Field(default=0.30, ge=0.0, le=0.50)
    corridor_no_uw_min_side_credit_share: float = Field(default=0.35, ge=0.0, le=0.50)
    corridor_directional_max_opposing_side_credit_share: float = Field(
        default=0.55, ge=0.50, le=1.0
    )
    # When the morning_market_bias artifact reports a high-conviction directional
    # call (bullish/bearish + confidence=high) and `live_trend_bias` is not
    # opposing, require the corridor to actually tilt that way at construction —
    # mere "not opposed" is not enough. Reuses the existing 0.55 threshold via
    # corridor_directional_max_opposing_side_credit_share, applied symmetrically
    # as an *aligned-side floor*. Backstop for the structural hole exposed by
    # the 2026-05-06 SPY corridor: morning was bullish/high (score=3.1), corridor
    # was 50/50 balanced, SPY rallied 1%+, lost -$713. Block reason emitted:
    # `unaligned_corridor_against_high_conviction_bullish_bias` /
    # `..._bearish_bias`. Backtest evidence: n=2 activations across the audited
    # 2026-04-27..2026-05-06 window (1 winner correctly retained, 1 loser
    # correctly blocked) — empirical sample is thin; structural justification
    # (parity with corridor_block_gamma_trend_neutral) is the primary argument.
    corridor_block_unaligned_high_conviction_directional: bool = True
    # Directional credit-spread engine: route high-conviction directional
    # mornings to a 2-leg bull_put_spread / bear_call_spread INSTEAD of a
    # 4-leg iron corridor. The corridor's call/put wings dilute a strongly
    # directional thesis — a single-side credit spread captures the same
    # directional decay without the opposing-wing drag. Engine is in
    # `engines.index_reaction.directional_spread_engine`. Default OFF;
    # operator enables manually after initial paper validation. Backtest
    # evidence is thin (n=2 high-conviction-bullish trades), so the
    # all-bullish counterfactual was actually a small loss vs corridor —
    # see CLAUDE.md "Directional credit spreads" for the data-driven
    # caveats. Routing only fires when:
    #   1. directional_spread_enabled is True
    #   2. morning_market_bias direction in {bullish, bearish}
    #   3. morning_market_bias confidence >= directional_spread_min_confidence
    # If routing fires but the spread builder fails (no strikes / credit
    # below min), the runtime falls back to the corridor path.
    directional_spread_enabled: bool = True
    # Confidence floor on the morning artifact. "high" is strictest; "medium"
    # widens the door to days like 2026-04-29 (bullish/medium). Per backtest:
    # at "medium" we'd have built spreads on 2 trades that the corridor
    # already TP'd healthily — no clear win.
    directional_spread_min_confidence: str = "high"
    # Width of the credit spread (points between short and long strike).
    # Matches the corridor wing default for SPY (5.0). SPX/SPXW would scale
    # by the multiplier — kept symbol-agnostic at the policy layer; the
    # runtime applies the multiplier when building the policy.
    directional_spread_wing_width_points: float = Field(default=5.0, gt=0.0, le=50.0)
    # Distance (as fraction of spot) from spot to the short strike. 0.005 =
    # 50bp OTM. Tighter strikes collect more premium but raise probability
    # of breach; looser strikes are safer but the credit floor may exclude
    # them. The corridor uses absolute points; the spread engine uses
    # percentage so the same default works for SPY (~720) and SPX (~7,200).
    directional_spread_short_strike_buffer_pct: float = Field(default=0.002, gt=0.0, le=0.05)
    # Maximum distance from spot to short strike. Beyond this the credit
    # is too small to be worth the directional exposure.
    directional_spread_short_strike_max_distance_pct: float = Field(default=0.025, gt=0.0, le=0.10)
    # Minimum credit (per spread) at entry. Below this the trade isn't
    # worth the round-trip slippage and stop-out risk.
    directional_spread_min_credit: float = Field(default=0.25, gt=0.0, le=10.0)
    # Minimum credit-to-width ratio. Ensures the premium justifies the
    # max-loss exposure. 0.05 = need at least $0.25 on a $5-wide spread
    # (aligns with min_credit). Scales with width: SPX 50-pt spread needs
    # $2.50. Previous 0.15 (=$0.75 on $5) was unreachable at VIX <20.
    directional_spread_min_credit_width_ratio: float = Field(default=0.05, ge=0.0, le=1.0)

    # ─── Direction predictor + router + pivot watcher ─────────────────────
    # The predictor combines morning_bias, premarket gap, live trend, gamma
    # context, and VIX change into a single direction call (bullish/bearish/
    # neutral + confidence). The router replaces the raw morning_bias check
    # in `_should_route_to_directional_spread` with this richer signal.
    # The pivot watcher closes open directional positions early when the
    # predictor flips against the entry thesis. See CLAUDE.md "Direction
    # predictor" for full design + validation criteria.
    #
    # Telemetry is ALWAYS ON when the engine has open positions or evaluates
    # a candidate — gives operator real prediction-vs-outcome data for
    # validating the predictor before flipping the routing/pivot flags.
    direction_predictor_telemetry_enabled: bool = True
    direction_predictor_telemetry_path: str = "logs/direction_predictor_review.csv"
    # Use the predictor (instead of raw morning_bias) as the routing input
    # for `_should_route_to_directional_spread`. Default ON when
    # `directional_spread_enabled` is True — the spread engine and the
    # predictor are designed together; using one without the other is
    # incoherent.
    direction_predictor_router_enabled: bool = True
    # Minimum predictor confidence to admit a directional spread entry.
    # Below this floor we route to the corridor (lower-variance default).
    direction_predictor_router_min_confidence: float = Field(default=0.50, ge=0.0, le=1.0)
    # Pivot watcher: close an open directional spread early when the
    # predictor flips against the entry thesis with high conviction.
    # When True, the monitor loop calls `_check_predictor_pivot` on each
    # cycle for any open directional spread. If the predictor opposes
    # the entry strategy at confidence >= pivot_threshold, the position
    # is closed early (before the standard 1.5x credit stop).
    direction_predictor_pivot_enabled: bool = True
    # On pivot exit, automatically open the opposite-side spread (if the
    # predictor's confidence still meets router_min_confidence). Captures
    # the new direction in one cycle instead of waiting for next entry.
    # Bounded by max_pivots_per_day to prevent ping-pong.
    direction_predictor_pivot_auto_reopen: bool = True
    # Maximum pivots per (source_symbol, trading_day). One pivot = either
    # a close (auto_reopen=False) or a close+reopen pair (auto_reopen=True).
    # Default 1 means a position can flip direction at most once per day.
    direction_predictor_max_pivots_per_day: int = Field(default=1, ge=0, le=5)
    # Confidence floor for a pivot decision. Conservative (0.50) so the
    # predictor must be confidently *opposing* the position before we
    # close early.
    direction_predictor_pivot_threshold: float = Field(default=0.50, ge=0.0, le=1.0)
    # Minimum hold time before a pivot can fire (seconds). Prevents
    # ping-pong on the first-cycle predictor flip after entry.
    direction_predictor_pivot_min_hold_seconds: int = Field(default=300, ge=0, le=3600)
    # Neutral threshold for the predictor: |score| below this is neutral.
    # Default 0.15 means roughly "two weak signals must agree." Lower =
    # more directional calls = more spread entries; higher = more corridor.
    direction_predictor_neutral_threshold: float = Field(default=0.15, ge=0.05, le=0.50)

    corridor_stop_out_locks_symbol_for_day: bool = True
    corridor_min_entry_net_credit: float = Field(default=0.0, ge=0.0)
    # Block neutral-bias corridors when the gamma regime is "trend". A trend
    # regime predicts directional movement, which structurally contradicts
    # the mean-reversion thesis of a neutral iron corridor. Backtest across
    # 15 historical corridors (2026-04-14..2026-05-04) showed gamma=trend +
    # bias=neutral entries netted -$1,765 over 5 trades; range and pin
    # regimes were unaffected.
    corridor_block_gamma_trend_neutral: bool = True
    corridor_block_neutral_when_trending: bool = True
    corridor_min_range_atr_multiplier: float = Field(default=0.6, ge=0.0, le=5.0)
    # Minimum distance (in price points) from spot to either short strike at
    # entry. Default 1.6 catches the 2026-05-04 SPY entry (1.50-pt buffer,
    # -$1,425 stop-out) without rejecting any winner in the historical
    # dataset (next-tightest winner had a 1.82-pt buffer). Set to 0 to
    # disable.
    corridor_min_short_strike_buffer_points: float = Field(default=1.6, ge=0.0, le=50.0)
    corridor_profit_target_pct: float = Field(default=0.50, gt=0.0, le=1.0)
    corridor_profit_runner_enabled: bool = False
    corridor_profit_runner_activation_pct: float = Field(default=0.50, gt=0.0, le=1.0)
    corridor_profit_runner_trailing_floor_pct: float = Field(default=0.40, gt=0.0, le=1.0)
    corridor_profit_runner_min_short_distance_pct: float = Field(default=0.0025, ge=0.0, le=0.05)
    corridor_profit_runner_latest_hold_time: str = "14:15"
    # Early-tier trailing stop. Activates much sooner than the +50% runner so
    # quick reversals from a modest gain (e.g. 2026-05-04 SPY: peaked +12%
    # capture at 10:08, collapsed to -55% in 12 minutes, stopped out -$1,425)
    # don't leak into the full stop-loss multiple. Only governs trades whose
    # high_capture stays below corridor_profit_runner_activation_pct — once a
    # trade trips the +50% tier, that tier owns the exit.
    corridor_early_runner_enabled: bool = False
    corridor_early_runner_activation_pct: float = Field(default=0.10, gt=0.0, le=1.0)
    corridor_early_runner_giveback_pct: float = Field(default=0.05, gt=0.0, le=1.0)
    # Configurable stop-loss multiple of entry credit. Replaces the previous
    # hardcoded CORRIDOR_STOP_LOSS_MULTIPLE = 1.5 in runtime.py. Bounded
    # 1.0×–5.0× to keep the corridor's defined-risk character — a 5× multiple
    # would be near max_loss anyway, anything beyond is meaningless.
    corridor_stop_loss_multiple: float = Field(default=1.5, ge=1.0, le=5.0)
    # Per-engine timing-policy override. The shared zero_dte_timing_engine
    # singleton is used by the standalone 0DTE service; index_reaction runs a
    # different strategy profile (defined-risk corridors with mid-day theta)
    # so it gets its own ZeroDTETimingPolicy constructed from these fields.
    # The reduction_end / force_flat_end pair pushes the close-out window 1
    # hour later than the singleton defaults so theta has more time to work.
    timing_reduction_end: str = "15:30"
    timing_force_flat_end: str = "15:45"
    timing_management_end: str = "13:30"
    timing_secondary_entry_end: str = "10:30"
    range_premium_enabled: bool = False
    range_premium_paper_only: bool = True
    range_premium_allowed_symbols: tuple[str, ...] = ("SPY", "QQQ")
    range_premium_min_confidence: float = Field(default=0.70, ge=0.0, le=1.0)
    range_premium_max_breakout_risk: float = Field(default=0.35, ge=0.0, le=1.0)
    range_premium_min_range_width_pct: float = Field(default=0.003, gt=0.0, le=0.10)
    range_premium_max_range_width_pct: float = Field(default=0.030, gt=0.0, le=0.20)
    range_premium_min_distance_from_bounds_pct: float = Field(default=0.003, gt=0.0, le=0.10)
    range_premium_min_short_strike_distance_pct: float = Field(default=0.004, gt=0.0, le=0.10)
    range_premium_min_credit: float = Field(default=0.30, gt=0.0, le=20.0)
    range_premium_min_credit_to_width_ratio: float = Field(default=0.20, gt=0.0, le=1.0)
    range_premium_max_spread_width: float = Field(default=5.0, gt=0.0, le=50.0)
    range_premium_max_bid_ask_width: float = Field(default=0.25, gt=0.0, le=5.0)
    range_premium_min_open_interest: int = Field(default=500, ge=0, le=1_000_000)
    range_premium_min_volume: int = Field(default=50, ge=0, le=1_000_000)
    range_premium_max_position_risk: float = Field(default=1_000.0, gt=0.0, le=1_000_000.0)
    range_premium_latest_entry_time: str = "14:30"
    range_premium_allow_one_sided_credit_spread_fallback: bool = False
    range_premium_require_positive_gamma_for_range: bool = True
    range_premium_reject_if_gamma_unstable: bool = True
    range_premium_max_short_delta_abs: float = Field(default=0.30, gt=0.0, le=1.0)
    range_premium_profit_target_pct: float = Field(default=0.50, gt=0.0, le=1.0)
    range_premium_stop_loss_multiple: float = Field(default=1.50, gt=0.0, le=10.0)
    range_premium_force_exit_time: str = "15:45"
    entry_start_time: str = "09:45"
    entry_end_time: str = "15:30"
    max_trades_per_day: int = Field(default=2, ge=1, le=10)
    after_2pm_size_mult: float = Field(default=0.5, gt=0.0, le=1.0)
    # Per-engine override for the index_reaction sizing path. When set,
    # _execute_iron_corridor_candidate uses this instead of the global
    # risk.max_risk_per_trade_pct so the corridor strategy can run hotter
    # without scaling the equity options scan in lock-step. Capped at 10%
    # to keep within the parent risk envelope. Set to 0.0 to disable the
    # override and fall back to policy.max_risk_per_trade_pct at runtime.
    max_risk_per_trade_pct: float = Field(default=0.10, ge=0.0, le=0.10)
    # Hard cap on contracts per corridor entry. Combined with the risk
    # budget formula, this is the absolute upper bound on a single corridor
    # position even on accounts with very large equity.
    max_contracts_per_corridor: int = Field(default=40, ge=1, le=200)
    allow_neutral_dual_direction_in_trend: bool = True
    dry_run: bool = True

    model_config = {"frozen": False}

    @model_validator(mode="after")
    def _validate_timing_overrides(self) -> IndexReactionConfig:
        """Parse the timing-override strings at config-load time and enforce
        the chronological ordering the per-instance ZeroDTETimingPolicy needs.

        Fail-fast at startup with a clear error rather than waiting for the
        runtime fallback in IndexReactionRuntime._build_timing_engine to mask
        a typo and silently revert to the shared singleton.
        """
        from datetime import time as _time

        fields = (
            ("timing_secondary_entry_end", self.timing_secondary_entry_end),
            ("timing_management_end", self.timing_management_end),
            ("timing_reduction_end", self.timing_reduction_end),
            ("timing_force_flat_end", self.timing_force_flat_end),
        )
        parsed: list[tuple[str, _time]] = []
        for name, value in fields:
            try:
                parsed.append((name, _time.fromisoformat(str(value))))
            except (ValueError, TypeError) as exc:
                raise ValueError(
                    f"index_reaction.{name}={value!r} is not a valid HH:MM time: {exc}"
                ) from exc
        # Enforce strict chronological ordering. The per-instance timing
        # policy is meaningless if the windows overlap or invert.
        for (a_name, a), (b_name, b) in zip(parsed, parsed[1:], strict=False):
            if a >= b:
                raise ValueError(
                    f"index_reaction timing overrides out of order: "
                    f"{a_name}={a.strftime('%H:%M')} must be strictly before "
                    f"{b_name}={b.strftime('%H:%M')}"
                )
        return self

    @field_validator("symbols", mode="before")
    @classmethod
    def _normalize_symbols(cls, value: Any) -> tuple[str, ...]:
        if value is None or value == "":
            return ("SPY", "QQQ")
        if isinstance(value, str):
            raw_values = [value]
        else:
            raw_values = list(value)
        normalized: list[str] = []
        for item in raw_values:
            symbol = str(item or "").strip().upper()
            if symbol and symbol not in normalized:
                normalized.append(symbol)
        return tuple(normalized) or ("SPY", "QQQ")

    @field_validator("spy_context_symbols", mode="before")
    @classmethod
    def _normalize_spy_context_symbols(cls, value: Any) -> tuple[str, ...]:
        if value is None:
            return ("SPX", "SPXW")
        if value == "":
            return ()
        raw_values = [value] if isinstance(value, str) else list(value)
        normalized: list[str] = []
        for item in raw_values:
            symbol = str(item or "").strip().upper()
            if symbol and symbol not in normalized:
                normalized.append(symbol)
        return tuple(normalized)

    @field_validator("range_premium_allowed_symbols", mode="before")
    @classmethod
    def _normalize_range_premium_allowed_symbols(cls, value: Any) -> tuple[str, ...]:
        if value is None or value == "":
            return ("SPY", "QQQ")
        raw_values = [value] if isinstance(value, str) else list(value)
        normalized: list[str] = []
        for item in raw_values:
            symbol = str(item or "").strip().upper()
            if symbol and symbol not in normalized:
                normalized.append(symbol)
        return tuple(normalized) or ("SPY", "QQQ")

    @field_validator("premarket_snapshot_times", mode="before")
    @classmethod
    def _normalize_premarket_snapshot_times(cls, value: Any) -> tuple[str, ...]:
        if value is None or value == "":
            return ("08:00", "09:20")
        raw_values = [value] if isinstance(value, str) else list(value)
        normalized: list[str] = []
        for item in raw_values:
            text = str(item or "").strip()
            if not text:
                continue
            hour_str, minute_str = text.split(":", 1)
            hour = int(hour_str)
            minute = int(minute_str)
            normalized_time = f"{hour:02d}:{minute:02d}"
            if normalized_time not in normalized:
                normalized.append(normalized_time)
        return tuple(normalized) or ("08:00", "09:20")

    @field_validator("intraday_snapshot_times", mode="before")
    @classmethod
    def _normalize_intraday_snapshot_times(cls, value: Any) -> tuple[str, ...]:
        if value is None:
            return ("11:00", "13:30")
        if value == "":
            return ()
        raw_values = [value] if isinstance(value, str) else list(value)
        normalized: list[str] = []
        for item in raw_values:
            text = str(item or "").strip()
            if not text:
                continue
            hour_str, minute_str = text.split(":", 1)
            hour = int(hour_str)
            minute = int(minute_str)
            normalized_time = f"{hour:02d}:{minute:02d}"
            if normalized_time not in normalized:
                normalized.append(normalized_time)
        return tuple(normalized)

    @field_validator("snapshot_actionable_sessions", mode="before")
    @classmethod
    def _normalize_snapshot_actionable_sessions(cls, value: Any) -> tuple[str, ...]:
        if value is None or value == "":
            return ("premarket", "regular")
        raw_values = [value] if isinstance(value, str) else list(value)
        normalized: list[str] = []
        allowed = {"premarket", "regular", "postmarket", "off_hours", "unknown"}
        for item in raw_values:
            label = str(item or "").strip().lower()
            if not label:
                continue
            if label not in allowed:
                raise ValueError(
                    "snapshot_actionable_sessions must only contain premarket, regular, postmarket, off_hours, or unknown"
                )
            if label not in normalized:
                normalized.append(label)
        return tuple(normalized) or ("premarket", "regular")

    @model_validator(mode="after")
    def _validate_gamma_age_thresholds(self):
        if self.gamma_max_age_hours < self.gamma_warn_age_hours:
            raise ValueError(
                "gamma_max_age_hours must be greater than or equal to gamma_warn_age_hours"
            )
        return self

    @model_validator(mode="after")
    def validate_thresholds(self):
        if self.strong_flow_premium < self.min_flow_premium:
            raise ValueError(
                "strong_flow_premium must be greater than or equal to min_flow_premium"
            )
        if (
            self.snapshot_allow_context_inference
            and self.snapshot_context_min_premium > self.min_flow_premium
        ):
            raise ValueError(
                "snapshot_context_min_premium must be less than or equal to min_flow_premium"
            )
        if (
            self.snapshot_dual_channel_mode
            and self.snapshot_zone_min_premium > self.min_flow_premium
        ):
            raise ValueError(
                "snapshot_zone_min_premium must be less than or equal to min_flow_premium"
            )
        prior_minutes: int | None = None
        for value in self.premarket_snapshot_times:
            hour_str, minute_str = value.split(":", 1)
            hour = int(hour_str)
            minute = int(minute_str)
            total_minutes = hour * 60 + minute
            if total_minutes < (8 * 60) or total_minutes >= (9 * 60 + 30):
                raise ValueError("premarket_snapshot_times must fall within 08:00-09:29 ET")
            if prior_minutes is not None and total_minutes <= prior_minutes:
                raise ValueError("premarket_snapshot_times must be strictly increasing")
            prior_minutes = total_minutes
        prior_minutes = None
        for value in self.intraday_snapshot_times:
            hour_str, minute_str = value.split(":", 1)
            hour = int(hour_str)
            minute = int(minute_str)
            total_minutes = hour * 60 + minute
            if total_minutes < (10 * 60) or total_minutes >= (15 * 60 + 30):
                raise ValueError("intraday_snapshot_times must fall within 10:00-15:29 ET")
            if prior_minutes is not None and total_minutes <= prior_minutes:
                raise ValueError("intraday_snapshot_times must be strictly increasing")
            prior_minutes = total_minutes
        if self.volume_recent_bars >= self.volume_lookback_bars:
            raise ValueError("volume_recent_bars must be less than volume_lookback_bars")
        if self.artifact_min_records_per_symbol > self.artifact_max_total_records:
            raise ValueError(
                "artifact_min_records_per_symbol must be less than or equal to artifact_max_total_records"
            )
        if self.range_premium_max_range_width_pct < self.range_premium_min_range_width_pct:
            raise ValueError(
                "range_premium_max_range_width_pct must be greater than or equal to range_premium_min_range_width_pct"
            )
        if self.range_premium_latest_entry_time >= self.range_premium_force_exit_time:
            raise ValueError(
                "range_premium_latest_entry_time must be earlier than range_premium_force_exit_time"
            )
        return self


class EarningsConfig(BaseModel):
    force_exit_stocks_days_before: int = Field(default=1, ge=0)
    force_exit_options_days_before: int = Field(default=1, ge=0)
    allow_hold_through_earnings: bool = False
    # Block new entries this many calendar days before earnings.
    # Avoids entering a trade that will be forced-exited the next day.
    entry_blackout_days_before: int = Field(default=2, ge=0)

    model_config = {"frozen": False}


class AIVerdictConfig(BaseModel):
    min_conviction: int = Field(default=70, ge=0, le=100)
    max_calls_per_cycle: int = Field(default=5, gt=0)
    max_parallel_calls: int = Field(default=3, gt=0)
    max_latency_ms: int = Field(default=3000, gt=0)
    ai_unavailable_policy: str = Field(default="reject")  # "reject" | "skip"
    paper_aggressive_mechanical_approval_enabled: bool = False

    model_config = {"frozen": False}


class AlpacaConfig(BaseModel):
    api_key: str = ""
    api_secret: str = ""
    base_url: str = "https://paper-api.alpaca.markets/v2"
    data_url: str = "https://data.alpaca.markets"
    stock_feed: Literal["iex", "sip"] = "iex"
    enabled: bool = False

    model_config = {"frozen": False}


class StopsConfig(BaseModel):
    atr_initial_multiplier: float = Field(default=1.5, gt=0)
    atr_breakeven_trigger: float = Field(default=2.0, gt=0)
    atr_trail_trigger: float = Field(default=4.0, gt=0)
    atr_trail_multiplier: float = Field(default=1.0, gt=0)
    gamma_adjusted_atr_threshold: float = Field(default=0.05, ge=0)
    # thesis_failed_breakout calibration. The OLD values (0.003 buffer with
    # single-bar trigger when first_bar_exception_used) was a hair-trigger:
    # 30bp is inside routine intraday noise, and one bar below was enough to
    # cut healthy trades. Bumped to 0.006 (60bp) and 2-bar confirmation
    # required for ALL trades, regardless of entry lane.
    breakout_failure_buffer_pct: float = Field(default=0.006, gt=0.0, le=0.10)
    # ge=2: single-bar confirmation is the hair-trigger we explicitly removed.
    breakout_failure_confirm_bars: int = Field(default=2, ge=2, le=10)

    # EOD profit sweep: close profitable positions before market close to avoid
    # overnight gap risk. Triggered when minutes_until_close <= sweep window AND
    # unrealized_pnl_pct >= min threshold. Lesson from 2026-05-11: MU/TXN/EWY
    # held overnight with unrealized gains, gapped down on 5/12 selloff, exited
    # at -28% to -29%.
    eod_profit_sweep_enabled: bool = True
    eod_profit_sweep_minutes_before_close: int = Field(default=15, ge=5, le=60)
    eod_profit_sweep_min_gain_pct: float = Field(default=0.0, ge=0.0, le=1.0)

    model_config = {"frozen": False}


class ProfitTakingConfig(BaseModel):
    breakeven_at_1x: bool = True
    take_25pct_at_2x: bool = True
    take_25pct_at_3x: bool = True
    take_50pct_at_5x: bool = True

    model_config = {"frozen": False}


class ReversalConfig(BaseModel):
    """Parameters governing the counter-trend reversal trading mode.

    When DirectionEngine.assess() detects a structural-vs-tape conflict with
    sufficient confluence (RSI extreme + intraday magnitude + QQQ confirmation),
    it fires reversal_info on the DirectionDecision.  These settings control
    what happens next: sizing, DTE window, max concurrent, and thresholds.
    """

    enabled: bool = True
    # Raised from 0.40 → 0.55: requires ≥2 independent signals to pass.
    # At 0.40, a single RSI extreme alone could reach threshold; 0.55 forces
    # meaningful confluence (e.g. RSI + intraday move, or RSI + VIX confirmation).
    min_strength: float = Field(default=0.55, ge=0.0, le=1.0)
    rsi_oversold_threshold: float = Field(default=30.0, ge=5.0, le=50.0)
    rsi_overbought_threshold: float = Field(default=70.0, ge=50.0, le=95.0)
    min_intraday_move_pct: float = Field(default=0.015, ge=0.0)
    position_size_multiplier: float = Field(default=0.40, ge=0.0, le=1.0)
    min_dte: int = Field(default=5, ge=0)
    max_dte: int = Field(default=14, ge=0)
    take_profit_pct: float = Field(default=0.20, ge=0.0, le=1.0)
    stop_loss_pct: float = Field(default=0.12, ge=0.0, le=1.0)
    max_concurrent: int = Field(default=1, ge=1)
    # Gap regime guard: block reversal when overnight gap exceeds this threshold.
    # Research shows >1% gaps have only 28–33% fill rate (continuation dominates).
    # Fading a large gap is counter-trend AND counter-momentum — double jeopardy.
    gap_block_threshold: float = Field(default=0.010, ge=0.0, le=0.10)
    # VIX confirmation: minimum VIX change (%) required to score the VIX signal.
    # bounce (CALL): VIX must have dropped ≥ threshold → fear unwinding confirmed.
    # fade  (PUT):   VIX must have risen  ≥ threshold → fear building confirmed.
    # Non-confirmation doesn't block the trade; it just withholds the +0.20 score.
    vix_confirm_drop_pct: float = Field(default=0.03, ge=0.0, le=0.20)

    model_config = {"frozen": False}


class FreshnessGateConfig(BaseModel):
    """Config for live event-freshness entry filtering."""

    max_bars_stock: int = Field(default=4, ge=1, le=10)
    max_bars_index_etf: int = Field(default=2, ge=1, le=10)
    high_vol_chop_extra_bars_stock: int = Field(default=2, ge=0, le=5)
    high_vol_chop_extra_bars_index_etf: int = Field(default=1, ge=0, le=5)
    live_volume_source: Literal["alpaca", "unusual_whales"] = "alpaca"
    first_bar_exception_volume_ratio_min: float = Field(default=3.0, gt=0.0, le=10.0)
    # Raised 2026-05-01 from 0.005 → 0.007 after evidence review of 25 historical
    # CALL first_bar_exception trades: the <0.7%-break bucket was net -$3,653 across
    # 4 trades (3 losers, 1 small winner). SPY 724C 2026-05-01 (-$2,366) entered at
    # 0.63%, GE -$1,500 at 0.58%, GS -$25 at 0.61%. Tightening to 0.7% removes that
    # marginal-break bucket while preserving DELL +$3,360 (1.19%) and similar.
    first_bar_exception_break_distance_min: float = Field(default=0.007, gt=0.0, le=0.05)
    first_bar_put_relative_volume_ratio_min: float = Field(default=1.5, gt=0.0, le=10.0)
    first_bar_put_intraday_follow_through_min: float = Field(default=0.0075, gt=0.0, le=0.10)
    first_bar_put_strong_break_distance_min: float = Field(default=0.015, gt=0.0, le=0.20)
    # Added 2026-05-01: PUT first_bar_exception's "strong break" bypass route
    # (line 3938 in scan_cycle.py) lets large-break PUTs skip the intraday
    # follow-through requirement. All 5 historical PUT first_bar_exception trades
    # took this route with positive intraday_chg (+0.02% to +0.24%) and lost
    # ($5,377 cumulative). Default 0.0 requires intraday_chg ≤ 0 (flat-or-down)
    # before the strong-break shortcut applies. Set to a positive value to
    # restore the prior permissive behavior; set to a negative value (e.g. -0.001)
    # to require slight downward momentum.
    first_bar_put_strong_break_intraday_max: float = Field(default=0.0, ge=-0.05, le=0.05)
    put_continuation_break_distance_min: float = Field(default=0.0075, gt=0.0, le=0.20)
    put_continuation_volume_ratio_min: float = Field(default=1.2, gt=0.0, le=10.0)
    put_continuation_intraday_follow_through_min: float = Field(default=0.005, gt=0.0, le=0.10)
    mega_cap_put_same_bar_relative_volume_ratio_min: float = Field(default=1.8, gt=0.0, le=10.0)
    mega_cap_put_same_bar_break_distance_min: float = Field(default=0.020, gt=0.0, le=0.20)
    mega_cap_call_same_bar_relative_volume_ratio_min: float = Field(default=1.8, gt=0.0, le=10.0)
    mega_cap_call_same_bar_break_distance_min: float = Field(default=0.020, gt=0.0, le=0.20)
    mega_cap_min_bars_since_event: int = Field(default=1, ge=1, le=5)
    call_gap_up_open_extension_min: float = Field(default=0.03, gt=0.0, le=0.20)
    call_fresh_breakout_max_extension_pct: float = Field(default=0.05, gt=0.0, le=0.30)
    # Hard cap for parabolic-chase rejection: beyond this threshold the entry
    # is refused outright (not just reclassified as gap_extension). R:R on
    # already-extended breakouts is structurally poor — better to wait for pullback.
    # Must be strictly greater than call_fresh_breakout_max_extension_pct so
    # "reclassify first, hard-reject later" semantics cannot collapse.
    call_extension_block_pct: float = Field(default=0.10, gt=0.0, le=0.50)

    @model_validator(mode="after")
    def _validate_extension_thresholds(self) -> FreshnessGateConfig:
        if self.call_extension_block_pct <= self.call_fresh_breakout_max_extension_pct:
            raise ValueError(
                f"call_extension_block_pct ({self.call_extension_block_pct:.3f}) must be "
                f"strictly greater than call_fresh_breakout_max_extension_pct "
                f"({self.call_fresh_breakout_max_extension_pct:.3f}) so the gap_extension "
                f"reclassification range remains non-empty."
            )
        return self

    call_first_bar_strong_break_distance_min: float = Field(default=0.019, gt=0.0, le=0.20)
    call_first_bar_relaxed_volume_ratio_min: float = Field(default=0.4, gt=0.0, le=10.0)
    # CALL continuation exception standard lane.
    # Keep this price-confirmed; below-level extreme-flow cases use the
    # high-RV bypass fields below instead of broadening the standard lane.
    call_continuation_break_distance_min: float = Field(default=0.005, gt=0.0, le=0.20)
    call_continuation_volume_ratio_min: float = Field(default=1.2, gt=0.0, le=10.0)
    call_continuation_intraday_follow_through_min: float = Field(default=0.002, gt=0.0, le=0.10)
    # High-RV bypass: extreme institutional flow overrides standard price/intraday thresholds.
    # Safety bound: stock must not be more than 5% below the 20-day high (excludes deep-pullback misclassifications).
    # Production guard rails keep this from treating high relative volume as standalone flow.
    call_continuation_high_rv_bypass_min: float = Field(default=5.0, gt=0.0, le=50.0)
    # Tightened 2026-04-30 after MU trade #56 entered at -2.83% below 20-day high
    # with +0.03% intraday change via this bypass and lost in 3 minutes. Bypass
    # is for genuine breakouts with extreme flow, not stale faded setups
    # admitted on volume alone.
    # ge floors enforce the chg-2026-04-30 invariants at config load time:
    #   intraday_min must be ≥ +0.3% (no permissive 0% revert via YAML)
    #   min_break_distance must be ≥ 0% (no admitting below 20-day high)
    call_continuation_high_rv_bypass_intraday_min: float = Field(default=0.003, ge=0.003, le=0.10)
    call_continuation_high_rv_bypass_min_break_distance: float = Field(default=0.0, ge=0.0, le=0.10)
    # Late-session RV ratios are unreliable (full-day-average denominator means
    # a small late-session spike inflates the multiple without representing
    # genuine institutional flow). Block bypass admission within N minutes of
    # close. Set to 0 to disable the time guard.
    call_continuation_high_rv_bypass_max_minutes_before_close: int = Field(default=60, ge=0, le=180)
    call_continuation_rv_bypass_near_trigger_min: float = Field(default=-0.005, ge=-1.0, le=0.0)
    call_continuation_rv_bypass_max_bars_since_event: int = Field(default=10, ge=1, le=100)
    call_continuation_rv_bypass_require_flow_or_near_trigger: bool = True
    call_continuation_rv_bypass_block_chop_without_flow: bool = True
    # Late CALL high-RV chop override (chg-2026-05-05). Counter-factual on 30
    # days of late_after_breakout rejections (n=17 post-2026-04-30 with
    # rv>=20x, brk>=-3%, intraday>=0%) showed 70.6% direction-aware win rate
    # vs 51.3% across all CALL rejections. Today's 6 high-RV missed signals
    # (AMD 47x, LRCX 22x, etc.) all closed green and would have qualified.
    # Lane is single-name only (index ETFs require tier-2 HMC). Sample-size
    # disclosure: n=17 in the post-tightening window — admit lane carries a
    # 0.5x size multiplier composed on top of existing multipliers.
    #
    # Phase 1 is paper trading. Shadow mode would just delay the live data we
    # need to validate the policy without putting real money at risk. The
    # `_enabled` flag still has to be flipped on explicitly; once enabled the
    # lane admits live in paper. If/when the bot graduates to live capital,
    # revisit `_shadow_mode` default before flipping `_enabled` there.
    late_call_high_rv_chop_override_enabled: bool = False
    late_call_high_rv_chop_override_shadow_mode: bool = False
    late_call_high_rv_chop_override_min_rv: float = Field(default=20.0, gt=0.0, le=100.0)
    late_call_high_rv_chop_override_min_break_distance: float = Field(
        default=-0.03, ge=-0.10, le=0.0
    )
    late_call_high_rv_chop_override_min_intraday: float = Field(default=0.0, ge=0.0, le=0.05)
    late_call_high_rv_chop_override_max_minutes_before_close: int = Field(default=60, ge=0, le=180)
    late_call_high_rv_chop_override_size_multiplier: float = Field(default=0.5, gt=0.0, le=1.0)
    late_call_high_rv_chop_override_telemetry_path: str = "logs/late_high_rv_chop_review.csv"
    rv_bypass_shadow_mode: bool = True
    rv_bypass_telemetry_path: str = "logs/rv_bypass_shadow.csv"
    rv_bypass_tier1_rv_threshold: float = Field(default=10.0, gt=0.0, le=100.0)
    rv_bypass_tier1_intraday_min: float = Field(default=0.001, ge=0.0, le=0.10)
    rv_bypass_tier2_rv_threshold: float = Field(default=30.0, gt=0.0, le=250.0)
    late_continuation_min_live_break_distance_pct: float = Field(default=-0.10, ge=-1.0, le=0.0)
    core_intraday_structure_override_enabled: bool = True
    core_intraday_structure_volume_ratio_min: float = Field(default=1.1, gt=0.0, le=10.0)
    core_intraday_structure_volume_lookback_bars: int = Field(default=3, ge=2, le=10)
    core_intraday_structure_close_fraction_min: float = Field(default=0.65, ge=0.0, le=1.0)
    core_intraday_structure_min_consecutive_closes: int = Field(default=1, ge=1, le=3)
    recovery_breakout_volume_ratio_min: float = Field(default=1.05, gt=0.0, le=10.0)
    recovery_breakout_volume_lookback_bars: int = Field(default=3, ge=2, le=10)
    recovery_breakout_close_fraction_min: float = Field(default=0.60, ge=0.0, le=1.0)
    grinding_put_continuation_enabled: bool = True
    grinding_put_lookback_bars: int = Field(default=5, ge=3, le=10)
    grinding_put_cumulative_move_min: float = Field(default=0.03, gt=0.0, le=0.20)
    grinding_put_last_bar_move_min: float = Field(default=0.006, gt=0.0, le=0.10)
    grinding_put_volume_ratio_min: float = Field(default=1.0, gt=0.0, le=10.0)
    high_momentum_continuation_enabled: bool = False
    high_momentum_continuation_high_vol_chop_only: bool = True
    high_momentum_continuation_max_bars_since_event: int = Field(default=10, ge=3, le=20)
    high_momentum_continuation_lookback_bars: int = Field(default=3, ge=2, le=6)
    high_momentum_continuation_break_distance_min: float = Field(default=0.020, gt=0.0, le=0.20)
    high_momentum_continuation_volume_ratio_min: float = Field(default=8.0, gt=0.0, le=50.0)
    high_momentum_continuation_extreme_volume_ratio_min: float = Field(
        default=25.0, gt=0.0, le=100.0
    )
    high_momentum_continuation_same_bar_break_distance_min: float = Field(
        default=0.0075, gt=0.0, le=0.20
    )
    high_momentum_continuation_recent_retrace_tolerance: float = Field(
        default=0.03, gt=0.0, le=0.20
    )
    high_momentum_continuation_adverse_intraday_tolerance: float = Field(
        default=0.003, ge=0.0, le=0.05
    )
    high_momentum_continuation_cumulative_move_min: float = Field(default=0.010, gt=0.0, le=0.20)
    high_momentum_continuation_last_bar_move_min: float = Field(default=0.003, gt=0.0, le=0.10)
    high_momentum_continuation_min_adv20: float = Field(default=50_000_000.0, ge=0.0)
    # ---- HMC admission-lane behavior (added 2026-04-28) ----
    # See docs/hmc_admission_lane_implementation_rules_2026-04-28.md for invariants.
    # The lane reuses the volume-ratio / extreme-volume / max-bars-since-event /
    # min-adv20 thresholds defined above; these new keys govern admission behavior.
    high_momentum_continuation_shadow_mode: bool = True  # I10: ship shadow first
    high_momentum_continuation_size_multiplier: float = Field(
        default=0.5, gt=0.0, le=1.0
    )  # I7: applied on top of existing multipliers
    high_momentum_continuation_max_concurrent: int = Field(default=2, ge=0, le=10)  # I8
    high_momentum_continuation_max_per_session: int = Field(default=3, ge=0, le=20)  # I8
    high_momentum_continuation_intraday_alignment_min: float = Field(
        default=0.001, ge=0.0, le=0.10
    )  # I3: directional alignment magnitude
    high_momentum_continuation_live_break_distance_floor: float = Field(
        default=-0.05, ge=-1.0, le=0.0
    )  # I3: not-too-deep envelope
    high_momentum_continuation_telemetry_path: str = "logs/hmc_shadow.csv"  # I11
    # Intraday crash flip: when a Stage 2 (CALL) stock is freshness-blocked but has
    # crashed >= this threshold intraday, flip to PUT momentum evaluation before skipping.
    # A large earnings-day drop overrides the structural bull thesis.
    intraday_crash_flip_enabled: bool = True
    intraday_crash_flip_min_pct: float = Field(default=0.02, ge=0.01, le=0.30)

    model_config = {"frozen": False}


class EarlySectorMomentumConfig(BaseModel):
    enabled: bool = False
    shadow_mode: bool = True
    paper_only: bool = True
    min_sector_heat_score: float = Field(default=70.0, ge=0.0, le=100.0)
    min_entry_score: float = Field(default=80.0, ge=0.0, le=100.0)
    max_hot_sectors: int = Field(default=2, ge=1, le=20)
    max_watchlist_names_per_sector: int = Field(default=5, ge=1, le=50)
    max_candidates_per_day: int = Field(default=2, ge=1, le=20)
    max_trades_per_day: int = Field(default=1, ge=1, le=10)
    max_starter_risk_pct: float = Field(default=0.025, gt=0.0, le=0.10)
    require_orb: bool = True
    require_vwap: bool = True
    latest_orb_entry_minute: int = Field(default=120, ge=15, le=390)
    opening_range_bars: int = Field(default=3, ge=1, le=6)
    orb_volume_multiple: float = Field(default=1.3, gt=0.0, le=10.0)
    min_time_adjusted_rvol: float = Field(default=1.2, gt=0.0, le=20.0)
    min_intraday_move_pct: float = Field(default=0.003, ge=0.0, le=1.0)
    min_avg_dollar_volume_20: float = Field(default=100_000_000.0, ge=0.0)
    min_distance_to_20d_high_pct: float = Field(default=-0.02, ge=-1.0, le=1.0)
    max_distance_above_20d_high_pct: float = Field(default=0.01, ge=-1.0, le=1.0)
    reserved_premium_capacity_pct: float = Field(default=0.30, ge=0.0, le=1.0)
    reservation_release_time_et: str = "11:30"
    block_leveraged_etf_options: bool = True
    allow_credit_spreads: bool = False

    model_config = {"frozen": False}


class IntradayTriggerConfig(BaseModel):
    orb_enabled: bool = False
    orb_bars: int = Field(default=3, ge=1, le=6)
    orb_volume_multiple: float = Field(default=1.3, gt=0.0, le=10.0)
    orb_latest_entry_min: int = Field(default=120, ge=15, le=390)
    require_flow_confirmation: bool = True

    model_config = {"frozen": False}


class MacroMomentumConfig(BaseModel):
    """Optional macro/high-beta momentum thesis path for options scans.

    Disabled by default so the canonical Minervini flow remains unchanged until
    explicitly enabled. When enabled, only allowlisted tickers are eligible and
    they still rejoin the normal freshness → whale → AI → sizing pipeline.
    """

    enabled: bool = False
    tickers: tuple[str, ...] = ("SPY", "QQQ", "TSLA", "NVDA")
    min_intraday_move_pct: float = Field(default=0.0125, ge=0.0, le=0.10)
    min_time_adjusted_relative_volume: float = Field(default=0.75, ge=0.0, le=10.0)
    min_price_vs_sma20_pct: float = Field(default=0.0, ge=0.0, le=0.10)
    max_candidates_per_cycle: int = Field(default=3, ge=1, le=20)

    model_config = {"frozen": False}

    @model_validator(mode="after")
    def normalize_tickers(self):
        normalized = tuple(
            dict.fromkeys(
                str(ticker or "").strip().upper()
                for ticker in self.tickers
                if str(ticker or "").strip()
            )
        )
        self.tickers = normalized
        return self


class DealerTapeFlowConfig(BaseModel):
    """Paper-only dealer-tape discovery path for damaged but liquid names.

    This path is intentionally separate from Minervini trend health. It is
    designed to discover two tape patterns that a trend-template scan misses:

    - downside continuation after a clean prior-day-low break
    - capitulation reversal after a flush/reclaim sequence

    The resulting candidates still rejoin the normal signal gate → contract
    selection → EV → sizing → execution pipeline.
    """

    enabled: bool = False
    paper_only: bool = True
    ticker_source: Literal["manual", "seed_universe"] = "manual"
    tickers: tuple[str, ...] = ()
    max_candidates_per_cycle: int = Field(default=2, ge=1, le=20)
    min_avg_dollar_volume_20: float = Field(default=100_000_000.0, ge=0.0)
    max_price_vs_sma20_pct: float = Field(default=0.0, ge=-0.50, le=0.20)
    intraday_bar_lookback_days: int = Field(default=2, ge=1, le=5)
    volume_lookback_bars: int = Field(default=3, ge=2, le=10)

    breakdown_enabled: bool = True
    breakdown_prior_day_break_pct: float = Field(default=0.0025, ge=0.0, le=0.05)
    breakdown_intraday_move_min: float = Field(default=0.02, ge=0.0, le=0.20)
    breakdown_volume_ratio_min: float = Field(default=1.2, ge=0.0, le=10.0)
    breakdown_close_fraction_max: float = Field(default=0.45, ge=0.0, le=1.0)

    reversal_enabled: bool = True
    reversal_flush_below_prior_low_min: float = Field(default=0.005, ge=0.0, le=0.10)
    reversal_intraday_move_min: float = Field(default=0.005, ge=0.0, le=0.20)
    reversal_volume_ratio_min: float = Field(default=1.1, ge=0.0, le=10.0)
    reversal_close_fraction_min: float = Field(default=0.60, ge=0.0, le=1.0)
    reversal_position_size_multiplier: float = Field(default=0.50, ge=0.0, le=1.0)

    require_gamma_alignment: bool = True
    require_trend_gamma_regime: bool = True

    model_config = {"frozen": False}

    @model_validator(mode="after")
    def normalize_tickers(self):
        raw_tickers = self.tickers
        if self.ticker_source == "seed_universe":
            raw_tickers = _DEALER_TAPE_SEED_TICKERS
        normalized = tuple(
            dict.fromkeys(
                str(ticker or "").strip().upper()
                for ticker in raw_tickers
                if str(ticker or "").strip()
            )
        )
        if self.enabled and self.ticker_source == "manual" and not normalized:
            raise ValueError(
                "dealer_tape_flow.enabled=true with ticker_source=manual requires non-empty tickers"
            )
        self.tickers = normalized
        return self


class WhaleFilterConfig(BaseModel):
    """Config for the optional whale-flow filter layer."""

    enabled: bool = True
    strong_ncp_net_threshold: float = Field(default=25_000_000.0, gt=0.0)
    prefer_native_opening_signals: bool = True

    model_config = {"frozen": False}


class IntradaySessionRegimeConfig(BaseModel):
    """Lightweight intraday session regime classifier thresholds.

    Phase 1 is diagnostics-only: classify each scan cycle as chop, trend_up,
    or trend_down using a small, explainable set of live inputs.
    """

    proxy_move_open_threshold_pct: float = Field(default=0.0035, ge=0.0, le=0.05)
    proxy_move_vwap_threshold_pct: float = Field(default=0.0025, ge=0.0, le=0.05)
    breadth_balance_threshold: float = Field(default=0.15, ge=0.0, le=1.0)
    candidate_balance_threshold: float = Field(default=0.20, ge=0.0, le=1.0)
    trend_score_threshold: int = Field(default=2, ge=1, le=4)

    model_config = {"frozen": False}


class SizingCascadeConfig(BaseModel):
    """Cascade multipliers applied on top of regime/drawdown/streak sizing.

    Each multiplier represents an independent risk dimension and stacks
    multiplicatively with the others.  Final position size =
        base_size × regime_mult × streak/drawdown_mult × mode_mult
                  × vix_mult × confirmation_mult × session_regime_mult
    """

    # VIX-based penalty: elevated vol means more expensive premium decay risk.
    vix_high_threshold: float = Field(default=22.0, gt=0)
    vix_multiplier_high: float = Field(default=0.7, gt=0, le=1.0)

    # Confirmation timing: penalise entries on the same bar as the event (bse=0)
    # or the very next bar (bse=1).  bse >= 2 gets full size.
    confirmation_mult_bar0: float = Field(default=0.5, gt=0, le=1.0)
    confirmation_mult_bar1: float = Field(default=0.75, gt=0, le=1.0)
    paper_aggressive_confirmation_mult_bar0: float = Field(default=0.65, gt=0, le=1.0)

    # Higher-timeframe bias: penalise trades against the SMA-50 trend direction.
    htf_bias_penalty: float = Field(default=0.80, gt=0, le=1.0)
    # Phase 2 intraday session regime sizing: chop only. Trend-up / trend-down
    # stay neutral for now to avoid widening the hot-path logic.
    regime_chop_mult: float = Field(default=0.80, gt=0, le=1.0)

    model_config = {"frozen": False}


class OptionEVConfig(BaseModel):
    """Soft expected-value heuristics for contract ranking and final vetoing."""

    first_target_atr_multiple: float = Field(default=1.0, gt=0.0, le=5.0)
    min_expected_move_pct: float = Field(default=0.01, gt=0.0, le=0.10)
    atr_lookback: int = Field(default=14, ge=2, le=50)
    min_delta_for_move_value: float = Field(default=0.25, gt=0.0, le=1.0)

    ranking_base_score_weight: float = Field(default=0.55, ge=0.0, le=1.0)
    ranking_theta_weight: float = Field(default=0.15, ge=0.0, le=1.0)
    ranking_spread_weight: float = Field(default=0.30, ge=0.0, le=1.0)
    ranking_iv_weight: float = Field(default=0.20, ge=0.0, le=1.0)
    ranking_move_weight: float = Field(default=0.25, ge=0.0, le=1.0)
    ranking_term_structure_weight: float = Field(default=0.10, ge=0.0, le=1.0)

    theta_burden_bad: float = Field(default=0.35, gt=0.0)
    spread_tax_bad: float = Field(default=0.12, gt=0.0, le=1.0)
    iv_richness_bad: float = Field(default=0.75, gt=0.0)
    premium_to_move_bad: float = Field(default=4.0, gt=0.0)
    term_structure_penalty_bad: float = Field(default=0.25, gt=0.0)
    dte_preference_bad: float = Field(default=7.0, gt=0.0)
    term_structure_strike_band_pct: float = Field(default=0.03, gt=0.0, le=0.20)
    term_structure_grace_ratio: float = Field(default=0.05, ge=0.0, le=1.0)

    ranking_dte_preference_weight: float = Field(default=0.10, ge=0.0, le=1.0)

    setup_impulse_max_bars_since_event: int = Field(default=1, ge=0, le=10)
    setup_impulse_min_break_distance_pct: float = Field(default=0.005, ge=0.0, le=0.10)
    impulse_preferred_dte_shift_days: int = Field(default=4, ge=0, le=30)
    continuation_preferred_dte_shift_days: int = Field(default=4, ge=0, le=30)
    reversal_preferred_dte_min: int = Field(default=7, ge=0, le=60)
    reversal_preferred_dte_max: int = Field(default=12, ge=0, le=60)

    theta_hold_days_short_dte: float = Field(default=2.0, gt=0.0, le=10.0)
    theta_hold_days_long_dte: float = Field(default=3.0, gt=0.0, le=20.0)
    short_dte_threshold: int = Field(default=10, ge=1, le=60)
    iv_richness_penalty_weight: float = Field(default=0.20, ge=0.0, le=2.0)
    min_ev_proxy_dollars: float = Field(default=5.0, ge=0.0)
    min_ev_proxy_premium_ratio: float = Field(default=0.02, ge=0.0, le=5.0)

    model_config = {"frozen": False}

    @model_validator(mode="after")
    def validate_weights(self):
        base = self.ranking_base_score_weight
        if base > 1.0:
            raise ValueError("ranking_base_score_weight must be <= 1.0")
        component_sum = (
            self.ranking_theta_weight
            + self.ranking_spread_weight
            + self.ranking_iv_weight
            + self.ranking_move_weight
            + self.ranking_term_structure_weight
            + self.ranking_dte_preference_weight
        )
        if component_sum <= 0.0:
            raise ValueError("at least one option EV ranking component weight must be > 0")
        if self.reversal_preferred_dte_min > self.reversal_preferred_dte_max:
            raise ValueError("reversal_preferred_dte_min must be <= reversal_preferred_dte_max")
        return self


class OptionExitExecutionConfig(BaseModel):
    """Execution policy for option exits.

    Entries already use spread-aware routing. This config gives exits a smaller
    three-mode execution framework:
      - urgent_risk_exit: immediate/aggressive risk reduction
      - normal_exit: spread-aware exit with a small escalation ladder
      - profit_harvest_exit: passive-first exit to preserve winner edge
    """

    tight_spread_pct: float = Field(default=0.05, gt=0.0, le=1.0)
    medium_spread_pct: float = Field(default=0.12, gt=0.0, le=1.0)
    marketable_timeout_sec: int = Field(default=20, ge=1, le=120)
    passive_timeout_sec: int = Field(default=20, ge=1, le=300)
    passive_retry_timeout_sec: int = Field(default=20, ge=1, le=120)
    max_exit_retries: int = Field(default=2, ge=0, le=5)
    allow_profit_harvest_passive: bool = True
    stale_quote_max_age_sec: float = Field(default=5.0, ge=0.0, le=60.0)
    # If a profit-harvest exit is in flight when there are <= N minutes until
    # market close AND every limit attempt in the ladder has timed out,
    # escalate to a market order so the locked-in profit doesn't evaporate
    # overnight. Set to 0 to disable the fallback entirely.
    #
    # Trigger originated from INTC trade_id=49 on 2026-04-29: profit_trim_1
    # fired at 14:55 ET for +15.4% capture, two passive limit attempts timed
    # out within 90s, no fallback fired, position held overnight, gapped
    # down, eventually exited at -$260 instead of capturing the partial.
    profit_harvest_eod_market_fallback_minutes_to_close: int = Field(default=30, ge=0, le=60)

    model_config = {"frozen": False}

    @model_validator(mode="after")
    def validate_spread_buckets(self):
        if self.tight_spread_pct >= self.medium_spread_pct:
            raise ValueError(
                "tight_spread_pct must be less than medium_spread_pct "
                f"({self.tight_spread_pct} >= {self.medium_spread_pct})"
            )
        return self


class SchedulerConfig(BaseModel):
    pre_market_start: str = "07:30"
    trading_start_buffer_min: int = Field(default=5, ge=1)
    post_close_buffer_min: int = Field(default=20, ge=5)
    scan_prep_budget_min: int = Field(default=20, ge=1)
    live_scan_prep_budget_sec: int = Field(default=20, ge=1)
    scan_prep_backfill_batch_size: int = Field(default=10, ge=1)
    max_restart_attempts: int = Field(default=3, ge=1)
    pre_market_client_id: int = Field(default=2, ge=0)
    news_scan_top_n: int = Field(default=20, ge=5)
    gap_threshold_pct: float = Field(default=2.0, ge=0.5)

    model_config = {"frozen": False}


# ---- Sensitive fields (redacted in log output) ----

_SENSITIVE_FIELDS = {"password", "api_key", "api_secret", "bot_token"}


# ---- Master settings object ----


class Settings:
    """
    Master configuration — loaded once at startup.

    Access any setting via attribute:
        settings.ibkr.port
        settings.risk.daily_loss_cap_pct
        settings.options.min_dte
    """

    def __init__(self, config_path: Path | None = None):
        raw, active_profiles, source_path = _load_yaml(config_path)
        self.config_path = Path(source_path)
        self.active_profiles: list[str] = active_profiles
        self.mode: str = raw.get("mode", "paper")
        # "ibkr" | "alpaca" — single source of truth for broker selection.
        # Falls back to "alpaca" if alpaca.enabled=true (legacy compat),
        # otherwise defaults to "ibkr".
        self.broker: str = raw.get("broker", "")
        # "stocks" → trade shares via active_broker.place_order()
        # "options" → trade option contracts via active_broker.place_option_order()
        self.trade_mode: str = raw.get("trade_mode", "stocks")
        # Temporary paper-testing escape hatch for strategy validation days.
        # Kept top-level so it is easy to toggle without touching live settings.
        self.paper_test_ignore_fomc: bool = bool(raw.get("paper_test_ignore_fomc", False))
        self.paper_test_ignore_kill_switch: bool = bool(
            raw.get("paper_test_ignore_kill_switch", False)
        )
        self.paper_test_ignore_close_window: bool = bool(
            raw.get("paper_test_ignore_close_window", False)
        )
        self.ibkr = IBKRConfig(**raw.get("ibkr", {}))
        self.database = DatabaseConfig(**raw.get("database", {}))
        self.polygon = PolygonConfig(**raw.get("polygon", {}))
        self.telegram = TelegramConfig(**raw.get("telegram", {}))
        self.risk = RiskConfig(**raw.get("risk", {}))
        self.sizing = SizingConfig(**raw.get("sizing", {}))
        self.options = OptionsConfig(**raw.get("options", {}))
        self.trade_expression = TradeExpressionConfig(**raw.get("trade_expression", {}))
        self.signals = SignalConfig(**raw.get("signals", {}))
        self.regime = RegimeConfig(**raw.get("regime", {}))
        self.market_hours = MarketHoursConfig(**raw.get("market_hours", {}))
        self.data = DataConfig(**raw.get("data", {}))
        self.anthropic = AnthropicConfig(**raw.get("anthropic", {}))
        self.auto_learning = AutoLearningConfig(**raw.get("auto_learning", {}))
        self.finnhub = FinnhubConfig(**raw.get("finnhub", {}))
        self.whale_engine = WhaleEngineConfig(**raw.get("whale_engine", {}))
        self.unusual_whales = UnusualWhalesConfig(**raw.get("unusual_whales", {}))
        self.uw = UWFlowConfig(**raw.get("uw", {}))
        # IndexReactionConfig — apply runtime_overrides.json on top of YAML.
        # The auto-tuner (engines.index_reaction.auto_tuner) writes this
        # file nightly with parameter changes. Bot picks up overrides on
        # next restart (daemon already restarts daily). Deleting the file
        # reverts to YAML-only behavior.
        index_reaction_raw = dict(raw.get("index_reaction", {}))
        try:
            import json as _json

            overrides_path = _PROJECT_ROOT / "config" / "runtime_overrides.json"
            if overrides_path.exists():
                overrides = _json.loads(overrides_path.read_text(encoding="utf-8"))
                ir_overrides = (
                    overrides.get("index_reaction", {}) if isinstance(overrides, dict) else {}
                )
                if isinstance(ir_overrides, dict) and ir_overrides:
                    index_reaction_raw.update(ir_overrides)
                    logging.getLogger(__name__).info(
                        "[index_reaction] Applied %d runtime override(s) from %s: %s",
                        len(ir_overrides),
                        overrides_path,
                        sorted(ir_overrides.keys()),
                    )
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "[index_reaction] Failed to read runtime_overrides.json (%s) — "
                "using YAML defaults",
                exc,
            )
        self.index_reaction = IndexReactionConfig(**index_reaction_raw)
        self.earnings = EarningsConfig(**raw.get("earnings", {}))
        self.ai_verdict = AIVerdictConfig(**raw.get("ai_verdict", {}))
        self.alpaca = AlpacaConfig(**raw.get("alpaca", {}))
        self.scheduler = SchedulerConfig(**raw.get("scheduler", {}))
        self.stops = StopsConfig(**raw.get("stops", {}))
        self.profit_taking = ProfitTakingConfig(**raw.get("profit_taking", {}))
        self.reversal = ReversalConfig(**raw.get("reversal", {}))
        self.freshness_gate = FreshnessGateConfig(**raw.get("freshness_gate", {}))
        self.early_sector_momentum = EarlySectorMomentumConfig(
            **raw.get("early_sector_momentum", {})
        )
        self.intraday_trigger = IntradayTriggerConfig(**raw.get("intraday_trigger", {}))
        self.macro_momentum = MacroMomentumConfig(**raw.get("macro_momentum", {}))
        self.dealer_tape_flow = DealerTapeFlowConfig(**raw.get("dealer_tape_flow", {}))
        self.whale_filter = WhaleFilterConfig(**raw.get("whale_filter", {}))
        self.intraday_session_regime = IntradaySessionRegimeConfig(
            **raw.get("intraday_session_regime", {})
        )
        self.sizing_cascade = SizingCascadeConfig(**raw.get("sizing_cascade", {}))
        self.option_ev = OptionEVConfig(**raw.get("option_ev", {}))
        self.option_exit_execution = OptionExitExecutionConfig(
            **raw.get("option_exit_execution", {})
        )

    @property
    def is_live(self) -> bool:
        return self.mode == "live"

    @property
    def is_paper(self) -> bool:
        return self.mode == "paper"

    def log_config_summary(self) -> None:
        """Log all active settings at startup. Redacts sensitive fields."""
        logger.info(
            f"=== Configuration Summary (mode={self.mode}, broker={self.broker or 'auto'}, "
            f"profiles={self.active_profiles or ['legacy-flat']}) ==="
        )
        sections = [
            ("ibkr", self.ibkr),
            ("database", self.database),
            ("polygon", self.polygon),
            ("telegram", self.telegram),
            ("risk", self.risk),
            ("sizing", self.sizing),
            ("options", self.options),
            ("trade_expression", self.trade_expression),
            ("signals", self.signals),
            ("regime", self.regime),
            ("market_hours", self.market_hours),
            ("data", self.data),
            ("anthropic", self.anthropic),
            ("auto_learning", self.auto_learning),
            ("finnhub", self.finnhub),
            ("whale_engine", self.whale_engine),
            ("unusual_whales", self.unusual_whales),
            ("uw", self.uw),
            ("index_reaction", self.index_reaction),
            ("earnings", self.earnings),
            ("ai_verdict", self.ai_verdict),
            ("alpaca", self.alpaca),
            ("scheduler", self.scheduler),
            ("stops", self.stops),
            ("profit_taking", self.profit_taking),
            ("reversal", self.reversal),
            ("freshness_gate", self.freshness_gate),
            ("early_sector_momentum", self.early_sector_momentum),
            ("macro_momentum", self.macro_momentum),
            ("dealer_tape_flow", self.dealer_tape_flow),
            ("whale_filter", self.whale_filter),
            ("intraday_session_regime", self.intraday_session_regime),
            ("sizing_cascade", self.sizing_cascade),
            ("option_ev", self.option_ev),
            ("option_exit_execution", self.option_exit_execution),
        ]
        for section_name, config in sections:
            if isinstance(config, BaseModel):
                fields = config.model_dump()
            else:
                fields = vars(config)
            parts = []
            for key, value in fields.items():
                if key in _SENSITIVE_FIELDS and value:
                    parts.append(f"{key}=***REDACTED***")
                else:
                    parts.append(f"{key}={value}")
            logger.info(f"  [{section_name}] {', '.join(parts)}")
        logger.info("=== End Configuration ===")

    def __repr__(self):
        return (
            f"Settings(mode={self.mode}, trade_mode={self.trade_mode}, "
            f"profiles={self.active_profiles or ['legacy-flat']}, ibkr_port={self.ibkr.port})"
        )


# ---- Singleton ----
# Import this everywhere: from config.settings import settings

settings = Settings()
