"""
Configuration loader — single source of truth.

Usage:
    from config.settings import settings
    print(settings.ibkr.host)
    print(settings.risk.max_risk_per_trade_pct)
"""

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import yaml


# ---- Path resolution ----

_CONFIG_DIR = Path(__file__).parent
_PROJECT_ROOT = _CONFIG_DIR.parent
_SETTINGS_FILE = _CONFIG_DIR / "settings.yaml"
_SECRETS_FILE = _CONFIG_DIR / "secrets.env"


def _load_secrets() -> dict[str, str]:
    """Load key=value pairs from secrets.env (if it exists)."""
    secrets = {}
    if _SECRETS_FILE.exists():
        for line in _SECRETS_FILE.read_text().splitlines():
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


def _load_yaml() -> dict:
    """Load and resolve settings.yaml."""
    with open(_SETTINGS_FILE) as f:
        raw = yaml.safe_load(f)
    secrets = _load_secrets()
    return _resolve_env_vars(raw, secrets)


# ---- Config dataclasses ----
# These provide attribute access with type hints.
# Any new section in settings.yaml needs a corresponding class here.

@dataclass
class IBKRConfig:
    host: str = "127.0.0.1"
    port: int = 7497
    client_id: int = 1
    timeout_sec: int = 30
    max_data_lines: int = 100
    snapshot_scan_size: int = 50
    greeks_stream_size: int = 8
    persistent_stream_size: int = 3
    watchdog_interval_sec: int = 5
    reconnect_delay_sec: float = 1.5
    max_reconnect_attempts: int = 10
    snapshot_pacing_sec: float = 0.2
    greeks_settle_sec: float = 1.0


@dataclass
class DatabaseConfig:
    host: str = "localhost"
    port: int = 5432
    name: str = "trading_bot"
    user: str = "bot"
    password: str = ""
    pool_min: int = 2
    pool_max: int = 10

    @property
    def dsn(self) -> str:
        return f"postgresql://{self.user}:{self.password}@{self.host}:{self.port}/{self.name}"

    @property
    def async_dsn(self) -> str:
        return f"postgresql+asyncpg://{self.user}:{self.password}@{self.host}:{self.port}/{self.name}"


@dataclass
class PolygonConfig:
    api_key: str = ""
    base_url: str = "https://api.polygon.io"
    news_poll_interval_sec: int = 300
    rate_limit_per_min: int = 5


@dataclass
class TelegramConfig:
    bot_token: str = ""
    chat_id: str = ""
    enabled: bool = True


@dataclass
class RiskConfig:
    max_risk_per_trade_pct: float = 0.01
    daily_loss_cap_pct: float = 0.015
    daily_protect_trigger_usd: float = 500
    max_open_positions: int = 5
    max_per_sector: int = 2
    max_correlated_positions: int = 3
    correlation_block_threshold: float = 0.75
    correlation_resume_threshold: float = 0.65
    correlation_lookback_days: int = 10
    portfolio_beta_cap: float = 2.0
    max_premium_at_risk_pct: float = 0.08
    max_daily_slippage_pct: float = 0.005
    pdt_limit: int = 3
    account_min_for_no_pdt: int = 25000


@dataclass
class SizingConfig:
    streak_scale: dict = field(default_factory=lambda: {
        "loss_2": 0.75, "loss_3": 0.50, "loss_4_plus": 0.25,
        "win_3": 1.00, "win_5_plus": 1.25
    })
    drawdown_ladder: dict = field(default_factory=lambda: {
        "pct_5": 0.75, "pct_8": 0.50, "pct_10": 0, "pct_15": -1
    })


@dataclass
class OptionsConfig:
    min_dte: int = 7
    preferred_dte_min: int = 14
    preferred_dte_max: int = 30
    min_open_interest: int = 500
    preferred_open_interest: int = 1000
    max_spread_pct: float = 0.10
    max_spread_abs: float = 0.15
    min_daily_volume: int = 100
    premium_decay_stop_pct: float = 0.40
    premium_check_interval_min: int = 30
    delta_min: float = 0.30
    delta_max: float = 0.50


@dataclass
class SignalConfig:
    ml_confidence_threshold: float = 0.60
    ensemble_min_models_agree: int = 2
    min_confirming_indicators: int = 2
    min_rr_ratio: float = 3.0
    min_rr_ratio_swing: float = 5.0
    min_edge_multiplier: float = 2.0
    min_pattern_win_rate: float = 0.55
    min_pattern_occurrences: int = 30
    high_confidence_override: float = 0.80


@dataclass
class RegimeConfig:
    adx_trending_threshold: int = 25
    adx_mean_rev_threshold: int = 20
    hurst_trending_threshold: float = 0.55
    hurst_mean_rev_threshold: float = 0.45
    vix_crisis_percentile: int = 90
    vix_high_vol_percentile: int = 70
    vix_low_vol_percentile: int = 20
    realized_vol_high_ratio: float = 1.5
    spy_direction_change_choppy: int = 3
    update_interval_min: int = 30
    hurst_lookback_days: int = 60


@dataclass
class MarketHoursConfig:
    no_trade_open_min: int = 30
    no_trade_close_min: int = 15
    pre_market_scan_time: str = "08:30"
    market_open: str = "09:30"
    market_close: str = "16:00"
    timezone: str = "US/Eastern"


@dataclass
class DataConfig:
    historical_daily_years: int = 2
    historical_1h_months: int = 6
    historical_5m_days: int = 30
    iv_surface_tickers: int = 20
    iv_surface_history_weeks: int = 52
    bar_partition_months: int = 12
    feature_warmup_bars: int = 252


# ---- Master settings object ----

class Settings:
    """
    Master configuration — loaded once at startup.

    Access any setting via attribute:
        settings.ibkr.port
        settings.risk.daily_loss_cap_pct
        settings.options.min_dte
    """

    def __init__(self):
        raw = _load_yaml()
        self.mode: str = raw.get("mode", "paper")
        self.ibkr = IBKRConfig(**raw.get("ibkr", {}))
        self.database = DatabaseConfig(**raw.get("database", {}))
        self.polygon = PolygonConfig(**raw.get("polygon", {}))
        self.telegram = TelegramConfig(**raw.get("telegram", {}))
        self.risk = RiskConfig(**raw.get("risk", {}))
        self.sizing = SizingConfig(**raw.get("sizing", {}))
        self.options = OptionsConfig(**raw.get("options", {}))
        self.signals = SignalConfig(**raw.get("signals", {}))
        self.regime = RegimeConfig(**raw.get("regime", {}))
        self.market_hours = MarketHoursConfig(**raw.get("market_hours", {}))
        self.data = DataConfig(**raw.get("data", {}))

    @property
    def is_live(self) -> bool:
        return self.mode == "live"

    @property
    def is_paper(self) -> bool:
        return self.mode == "paper"

    def __repr__(self):
        return f"Settings(mode={self.mode}, ibkr_port={self.ibkr.port})"


# ---- Singleton ----
# Import this everywhere: from config.settings import settings

settings = Settings()
