"""
Unit tests for Pydantic config validation.

Verifies that invalid configs are rejected at startup instead of
silently producing wrong behavior.

Run: pytest tests/unit/test_settings_validation.py -v
"""

import pytest
from pydantic import ValidationError

from config.settings import (
    RiskConfig, OptionsConfig, RegimeConfig, IBKRConfig,
    DatabaseConfig, SignalConfig, Settings,
)


class TestRiskConfigValidation:
    def test_valid_defaults(self):
        config = RiskConfig()
        assert config.max_risk_per_trade_pct == 0.01
        assert config.daily_loss_cap_pct == 0.015

    def test_negative_loss_cap_rejected(self):
        with pytest.raises(ValidationError):
            RiskConfig(daily_loss_cap_pct=-0.05)

    def test_excessive_risk_per_trade_rejected(self):
        with pytest.raises(ValidationError):
            RiskConfig(max_risk_per_trade_pct=2.0)

    def test_zero_risk_rejected(self):
        with pytest.raises(ValidationError):
            RiskConfig(max_risk_per_trade_pct=0)

    def test_inverted_correlation_thresholds_rejected(self):
        """resume threshold must be < block threshold."""
        with pytest.raises(ValidationError):
            RiskConfig(
                correlation_block_threshold=0.60,
                correlation_resume_threshold=0.80,
            )

    def test_equal_correlation_thresholds_rejected(self):
        with pytest.raises(ValidationError):
            RiskConfig(
                correlation_block_threshold=0.75,
                correlation_resume_threshold=0.75,
            )


class TestOptionsConfigValidation:
    def test_valid_defaults(self):
        config = OptionsConfig()
        assert config.preferred_dte_min == 14
        assert config.preferred_dte_max == 30

    def test_inverted_dte_range_rejected(self):
        with pytest.raises(ValidationError):
            OptionsConfig(preferred_dte_min=30, preferred_dte_max=14)

    def test_inverted_delta_range_rejected(self):
        with pytest.raises(ValidationError):
            OptionsConfig(delta_min=0.50, delta_max=0.30)

    def test_min_dte_exceeds_preferred_rejected(self):
        with pytest.raises(ValidationError):
            OptionsConfig(min_dte=20, preferred_dte_min=14)


class TestRegimeConfigValidation:
    def test_valid_defaults(self):
        config = RegimeConfig()
        assert config.adx_trending_threshold == 25
        assert config.hurst_mean_rev_threshold == 0.45

    def test_inverted_vix_percentiles_rejected(self):
        with pytest.raises(ValidationError):
            RegimeConfig(
                vix_low_vol_percentile=80,
                vix_high_vol_percentile=50,
                vix_crisis_percentile=90,
            )

    def test_inverted_hurst_thresholds_rejected(self):
        with pytest.raises(ValidationError):
            RegimeConfig(
                hurst_mean_rev_threshold=0.60,
                hurst_trending_threshold=0.40,
            )


class TestIBKRConfigValidation:
    def test_valid_defaults(self):
        config = IBKRConfig()
        assert config.port == 7497

    def test_negative_port_rejected(self):
        with pytest.raises(ValidationError):
            IBKRConfig(port=-1)

    def test_zero_timeout_rejected(self):
        with pytest.raises(ValidationError):
            IBKRConfig(timeout_sec=0)


class TestSettingsSingleton:
    def test_settings_load(self):
        """The main settings singleton should load without error."""
        settings = Settings()
        assert settings.mode in ("paper", "live", "dev")
        assert settings.ibkr.port > 0
        assert 0 < settings.risk.max_risk_per_trade_pct <= 0.10

    def test_dsn_property(self):
        config = DatabaseConfig(host="localhost", port=5432, name="test", user="u", password="p")
        assert "postgresql://u:p@localhost:5432/test" == config.dsn
        assert "postgresql+asyncpg://u:p@localhost:5432/test" == config.async_dsn
