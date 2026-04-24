"""
Unit tests for Pydantic config validation.

Verifies that invalid configs are rejected at startup instead of
silently producing wrong behavior.

Run: pytest tests/unit/test_settings_validation.py -v
"""

from pathlib import Path

import pytest
from pydantic import ValidationError

from config.settings import (
    DatabaseConfig,
    DealerTapeFlowConfig,
    FreshnessGateConfig,
    IBKRConfig,
    IndexReactionConfig,
    IntradaySessionRegimeConfig,
    MacroMomentumConfig,
    OptionEVConfig,
    OptionExitExecutionConfig,
    OptionsConfig,
    RegimeConfig,
    RiskConfig,
    Settings,
    SizingCascadeConfig,
    UnusualWhalesConfig,
    UWFlowConfig,
    WhaleEngineConfig,
    WhaleFilterConfig,
)


class TestRiskConfigValidation:
    def test_valid_defaults(self):
        config = RiskConfig()
        assert config.max_risk_per_trade_pct == 0.10
        assert config.daily_loss_cap_pct == 0.015
        assert config.max_abs_portfolio_net_delta_shares > 0
        assert config.max_abs_portfolio_net_delta_pct_equity > 0
        assert config.max_gross_premium_pct_equity > 0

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
        assert config.options_mode == "aggressive"

    def test_inverted_dte_range_rejected(self):
        with pytest.raises(ValidationError):
            OptionsConfig(preferred_dte_min=30, preferred_dte_max=14)

    def test_inverted_delta_range_rejected(self):
        with pytest.raises(ValidationError):
            OptionsConfig(delta_min=0.50, delta_max=0.30)

    def test_min_dte_exceeds_preferred_rejected(self):
        with pytest.raises(ValidationError):
            OptionsConfig(min_dte=20, preferred_dte_min=14)

    def test_invalid_options_mode_rejected(self):
        with pytest.raises(ValidationError):
            OptionsConfig(options_mode="scalper")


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


class TestFreshnessGateConfigValidation:
    def test_valid_defaults(self):
        config = FreshnessGateConfig()
        assert config.max_bars_stock == 4
        assert config.max_bars_index_etf == 2
        assert config.first_bar_exception_volume_ratio_min == 3.0
        assert config.first_bar_put_relative_volume_ratio_min > 0.0
        assert config.first_bar_put_intraday_follow_through_min > 0.0
        assert config.put_continuation_break_distance_min > 0.0
        assert config.put_continuation_volume_ratio_min > 0.0
        assert config.call_first_bar_strong_break_distance_min > (
            config.first_bar_exception_break_distance_min
        )
        assert config.call_first_bar_relaxed_volume_ratio_min > 0.0
        assert config.mega_cap_put_same_bar_relative_volume_ratio_min > (
            config.first_bar_put_relative_volume_ratio_min
        )
        assert config.mega_cap_put_same_bar_break_distance_min > (
            config.first_bar_exception_break_distance_min
        )

    def test_invalid_bar_window_rejected(self):
        with pytest.raises(ValidationError):
            FreshnessGateConfig(max_bars_stock=0)

    def test_invalid_break_distance_rejected(self):
        with pytest.raises(ValidationError):
            FreshnessGateConfig(first_bar_exception_break_distance_min=0.0)

    def test_invalid_first_bar_put_relative_volume_rejected(self):
        with pytest.raises(ValidationError):
            FreshnessGateConfig(first_bar_put_relative_volume_ratio_min=0.0)

    def test_invalid_put_continuation_break_distance_rejected(self):
        with pytest.raises(ValidationError):
            FreshnessGateConfig(put_continuation_break_distance_min=0.0)

    def test_invalid_mega_cap_same_bar_break_distance_rejected(self):
        with pytest.raises(ValidationError):
            FreshnessGateConfig(mega_cap_put_same_bar_break_distance_min=0.0)


class TestIntradaySessionRegimeConfigValidation:
    def test_valid_defaults(self):
        config = IntradaySessionRegimeConfig()
        assert config.proxy_move_open_threshold_pct > 0.0
        assert config.breadth_balance_threshold > 0.0
        assert config.trend_score_threshold >= 1

    def test_invalid_threshold_rejected(self):
        with pytest.raises(ValidationError):
            IntradaySessionRegimeConfig(breadth_balance_threshold=1.5)


class TestMacroMomentumConfigValidation:
    def test_valid_defaults(self):
        config = MacroMomentumConfig()
        assert config.enabled is False
        assert "SPY" in config.tickers
        assert config.min_intraday_move_pct > 0.0

    def test_tickers_are_normalized(self):
        config = MacroMomentumConfig(tickers=(" spy ", "tsla", "SPY"))
        assert config.tickers == ("SPY", "TSLA")

    def test_invalid_max_candidates_rejected(self):
        with pytest.raises(ValidationError):
            MacroMomentumConfig(max_candidates_per_cycle=0)


class TestDealerTapeFlowConfigValidation:
    def test_manual_tickers_are_normalized(self):
        config = DealerTapeFlowConfig(ticker_source="manual", tickers=(" spy ", "tsla", "SPY"))
        assert config.tickers == ("SPY", "TSLA")

    def test_enabled_manual_mode_requires_tickers(self):
        with pytest.raises(ValidationError):
            DealerTapeFlowConfig(enabled=True, ticker_source="manual", tickers=())

    def test_seed_universe_reuses_seed_instruments(self):
        config = DealerTapeFlowConfig(ticker_source="seed_universe")
        assert "TSLA" in config.tickers
        assert "SPY" not in config.tickers
        assert "QQQ" not in config.tickers
        assert len(config.tickers) > 20


class TestWhaleFilterConfigValidation:
    def test_valid_defaults(self):
        config = WhaleFilterConfig()
        assert config.enabled is True
        assert config.strong_ncp_net_threshold > 0.0
        assert config.prefer_native_opening_signals is True

    def test_invalid_threshold_rejected(self):
        with pytest.raises(ValidationError):
            WhaleFilterConfig(strong_ncp_net_threshold=0.0)


class TestUnusualWhalesConfigValidation:
    def test_valid_defaults(self):
        config = UnusualWhalesConfig()
        assert config.enabled is False
        assert config.rate_limit_per_min > 0

    def test_invalid_rate_limit_rejected(self):
        with pytest.raises(ValidationError):
            UnusualWhalesConfig(rate_limit_per_min=0)


class TestSizingCascadeConfigValidation:
    def test_valid_defaults(self):
        config = SizingCascadeConfig()
        assert config.vix_high_threshold == 22.0
        assert config.confirmation_mult_bar0 == 0.5
        assert config.paper_aggressive_confirmation_mult_bar0 >= config.confirmation_mult_bar0
        assert config.htf_bias_penalty == 0.80
        assert config.regime_chop_mult == 0.80

    def test_invalid_confirmation_multiplier_rejected(self):
        with pytest.raises(ValidationError):
            SizingCascadeConfig(confirmation_mult_bar0=1.2)

    def test_invalid_regime_chop_multiplier_rejected(self):
        with pytest.raises(ValidationError):
            SizingCascadeConfig(regime_chop_mult=1.2)


class TestOptionEVConfigValidation:
    def test_valid_defaults(self):
        config = OptionEVConfig()
        assert config.first_target_atr_multiple == 1.0
        assert config.min_ev_proxy_dollars >= 0.0
        assert config.ranking_base_score_weight <= 1.0

    def test_invalid_component_weights_rejected(self):
        with pytest.raises(ValidationError):
            OptionEVConfig(
                ranking_theta_weight=0.0,
                ranking_spread_weight=0.0,
                ranking_iv_weight=0.0,
                ranking_move_weight=0.0,
                ranking_term_structure_weight=0.0,
                ranking_dte_preference_weight=0.0,
            )


class TestOptionExitExecutionConfigValidation:
    def test_valid_defaults(self):
        config = OptionExitExecutionConfig()
        assert config.tight_spread_pct == 0.05
        assert config.medium_spread_pct > config.tight_spread_pct
        assert config.marketable_timeout_sec == 20
        assert config.passive_retry_timeout_sec == 20
        assert config.max_exit_retries >= 0

    def test_invalid_spread_bucket_order_rejected(self):
        with pytest.raises(ValidationError):
            OptionExitExecutionConfig(
                tight_spread_pct=0.12,
                medium_spread_pct=0.10,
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
        assert settings.active_profiles == ["paper", "alpaca-options"]
        assert settings.freshness_gate.max_bars_stock >= settings.freshness_gate.max_bars_index_etf
        assert settings.freshness_gate.live_volume_source in ("alpaca", "unusual_whales")
        assert isinstance(settings.whale_engine.enabled, bool)
        assert settings.whale_filter.strong_ncp_net_threshold > 0.0
        assert settings.unusual_whales.rate_limit_per_min > 0
        assert settings.sizing_cascade.confirmation_mult_bar0 <= 1.0
        assert settings.option_ev.min_ev_proxy_dollars >= 0.0
        assert (
            settings.option_exit_execution.medium_spread_pct
            > settings.option_exit_execution.tight_spread_pct
        )

    def test_whale_engine_config_defaults(self):
        config = WhaleEngineConfig()
        assert config.enabled is False
        assert config.alerts_enabled is False
        assert config.index_alerts_enabled is False
        assert config.watchlist_alerts_enabled is False
        assert config.index_volume_alerts_enabled is False
        assert config.alert_flow_limit >= 1
        assert config.alert_min_total_premium > 0.0
        assert 0 <= config.alert_min_score <= 100
        assert config.alert_max_age_minutes >= 0.0
        assert config.index_volume_alert_recent_bars >= 1
        assert config.index_volume_alert_baseline_bars >= 5
        assert config.index_volume_alert_min_ratio > 1.0
        assert config.index_volume_alert_min_total_volume >= 0
        assert config.reversal_enabled is False
        assert config.reversal_telemetry_enabled is True
        assert config.reversal_confidence_enabled is True
        assert config.reversal_strictness_mode == "loose"
        assert config.reversal_required_tide_samples >= 1
        assert config.reversal_min_tide_alignment_votes >= 1
        assert config.reversal_spot_strike_limit >= 1
        assert 0.0 < config.reversal_spot_wall_distance_pct <= 0.20
        assert config.reversal_stock_volume_enabled is False
        assert config.reversal_stock_volume_recent_bars >= 1
        assert config.reversal_stock_volume_baseline_bars >= 5
        assert config.reversal_stock_volume_min_ratio > 1.0
        assert config.reversal_stock_volume_min_move_pct >= 0.0
        assert config.paper_size_boost_enabled is False
        assert 0 <= config.paper_size_boost_min_score <= 100
        assert config.paper_size_boost_aggressiveness >= 0.0

    def test_uw_flow_config_defaults(self):
        config = UWFlowConfig()
        assert config.enable_flow_primary_mode is False
        assert config.enable_flow_override is False
        assert config.flow_min_premium > 0.0
        assert config.flow_strong_premium >= config.flow_min_premium
        assert config.flow_max_dte_days > 0
        assert config.flow_fail_closed_on_missing is True

    def test_index_reaction_config_defaults(self):
        config = IndexReactionConfig()
        assert config.enabled is False
        assert config.runtime_enabled is False
        assert config.symbols == ("SPY", "QQQ")
        assert config.spy_context_symbols == ("SPX", "SPXW")
        assert config.premarket_snapshot_times == ("08:00", "09:20")
        assert config.intraday_snapshot_times == ("10:00", "11:00", "13:30")
        assert config.snapshot_actionable_sessions == ("premarket", "regular")
        assert config.snapshot_aggregate_window_minutes == 5
        assert config.snapshot_allow_context_inference is False
        assert config.snapshot_context_min_premium <= config.min_flow_premium
        assert 0.0 < config.snapshot_context_score_multiplier <= 1.0
        assert config.snapshot_dual_channel_mode is False
        assert config.snapshot_zone_min_premium <= config.min_flow_premium
        assert config.snapshot_zone_require_ask_aggressive is True
        assert config.snapshot_ttl_hours >= 1
        assert config.zone_top_n >= 1
        assert config.strong_flow_premium >= config.min_flow_premium
        assert config.gamma_provider in {"none", "file"}
        assert config.gamma_max_age_hours >= config.gamma_warn_age_hours
        assert config.volume_recent_bars < config.volume_lookback_bars
        assert config.artifact_min_records_per_symbol <= config.artifact_max_total_records
        assert config.volume_confirm_multiple > 1.0

    def test_index_reaction_invalid_premarket_snapshot_times_rejected(self):
        with pytest.raises(ValidationError):
            IndexReactionConfig(premarket_snapshot_times=("09:20", "08:00"))

    def test_index_reaction_invalid_intraday_snapshot_times_rejected(self):
        with pytest.raises(ValidationError):
            IndexReactionConfig(intraday_snapshot_times=("13:30", "11:00"))

    def test_index_reaction_invalid_volume_recent_bars_rejected(self):
        with pytest.raises(ValidationError):
            IndexReactionConfig(volume_lookback_bars=5, volume_recent_bars=5)

    def test_index_reaction_invalid_context_min_premium_rejected(self):
        with pytest.raises(ValidationError):
            IndexReactionConfig(
                min_flow_premium=5_000_000.0,
                snapshot_allow_context_inference=True,
                snapshot_context_min_premium=6_000_000.0,
            )

    def test_index_reaction_invalid_zone_min_premium_rejected(self):
        with pytest.raises(ValidationError):
            IndexReactionConfig(
                min_flow_premium=5_000_000.0,
                snapshot_dual_channel_mode=True,
                snapshot_zone_min_premium=6_000_000.0,
            )

    def test_dsn_property(self):
        config = DatabaseConfig(host="localhost", port=5432, name="test", user="u", password="p")
        assert "postgresql://u:p@localhost:5432/test" == config.dsn
        assert "postgresql+asyncpg://u:p@localhost:5432/test" == config.async_dsn


class TestProfileComposition:
    def test_profile_manifest_load(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        (tmp_path / "settings.base.yaml").write_text(
            """
database:
  host: localhost
  port: 5432
  name: trading_bot
  user: bot
  password: "${DB_PASSWORD}"
risk:
  max_risk_per_trade_pct: 0.01
freshness_gate:
  max_bars_stock: 5
  max_bars_index_etf: 3
sizing_cascade:
  confirmation_mult_bar0: 0.6
option_ev:
  min_ev_proxy_dollars: 7.5
option_exit_execution:
  passive_timeout_sec: 15
            """.strip()
        )
        (tmp_path / "settings.paper.yaml").write_text("mode: paper\n")
        (tmp_path / "settings.alpaca-options.yaml").write_text(
            "broker: alpaca\ntrade_mode: options\n"
        )
        (tmp_path / "settings.test-overrides.yaml").write_text(
            "paper_test_ignore_fomc: true\npaper_test_ignore_kill_switch: true\n"
        )
        (tmp_path / "settings.yaml").write_text(
            """
profiles:
  - paper
  - alpaca-options
            """.strip()
        )
        (tmp_path / "secrets.env").write_text("DB_PASSWORD=secret\n")

        settings = Settings(config_path=tmp_path / "settings.yaml")
        assert settings.mode == "paper"
        assert settings.broker == "alpaca"
        assert settings.trade_mode == "options"
        assert settings.active_profiles == ["paper", "alpaca-options"]
        assert settings.database.password == "secret"
        assert settings.options.options_mode == "aggressive"
        assert settings.freshness_gate.max_bars_stock == 5
        assert settings.sizing_cascade.confirmation_mult_bar0 == 0.6
        assert settings.option_ev.min_ev_proxy_dollars == 7.5
        assert settings.option_exit_execution.passive_timeout_sec == 15

    def test_extra_profile_load(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        (tmp_path / "settings.base.yaml").write_text("risk:\n  max_risk_per_trade_pct: 0.01\n")
        (tmp_path / "settings.paper.yaml").write_text("mode: paper\n")
        (tmp_path / "settings.alpaca-options.yaml").write_text(
            "broker: alpaca\ntrade_mode: options\n"
        )
        (tmp_path / "settings.test-overrides.yaml").write_text(
            "paper_test_ignore_fomc: true\npaper_test_ignore_kill_switch: true\npaper_test_ignore_close_window: true\n"
        )
        (tmp_path / "settings.yaml").write_text(
            """
profiles:
  - paper
  - alpaca-options
            """.strip()
        )
        monkeypatch.setenv("TRADING_BOT_EXTRA_PROFILES", "test-overrides")

        settings = Settings(config_path=tmp_path / "settings.yaml")
        assert settings.paper_test_ignore_fomc is True
        assert settings.paper_test_ignore_kill_switch is True
        assert settings.paper_test_ignore_close_window is True
        assert settings.active_profiles == ["paper", "alpaca-options", "test-overrides"]

    def test_profile_override_env(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        (tmp_path / "settings.base.yaml").write_text("risk:\n  max_risk_per_trade_pct: 0.01\n")
        (tmp_path / "settings.paper.yaml").write_text("mode: paper\n")
        (tmp_path / "settings.live.yaml").write_text("mode: live\n")
        (tmp_path / "settings.alpaca-options.yaml").write_text(
            "broker: alpaca\ntrade_mode: options\n"
        )
        (tmp_path / "settings.alpaca-stocks.yaml").write_text(
            "broker: alpaca\ntrade_mode: stocks\n"
        )
        (tmp_path / "settings.yaml").write_text(
            """
profiles:
  - paper
  - alpaca-options
            """.strip()
        )
        monkeypatch.setenv("TRADING_BOT_PROFILE", "live,alpaca-stocks")

        settings = Settings(config_path=tmp_path / "settings.yaml")
        assert settings.mode == "live"
        assert settings.trade_mode == "stocks"
        assert settings.active_profiles == ["live", "alpaca-stocks"]

    def test_missing_profile_fails_clearly(self, tmp_path: Path):
        (tmp_path / "settings.base.yaml").write_text("risk:\n  max_risk_per_trade_pct: 0.01\n")
        (tmp_path / "settings.yaml").write_text(
            """
profiles:
  - missing-profile
            """.strip()
        )

        with pytest.raises(FileNotFoundError, match="missing-profile"):
            Settings(config_path=tmp_path / "settings.yaml")

    def test_legacy_flat_config_still_loads(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        (tmp_path / "settings.yaml").write_text(
            """
mode: paper
broker: alpaca
trade_mode: options
database:
  host: localhost
  port: 5432
  name: trading_bot
  user: bot
  password: "${DB_PASSWORD}"
risk:
  max_risk_per_trade_pct: 0.01
            """.strip()
        )
        (tmp_path / "secrets.env").write_text("DB_PASSWORD=legacy-secret\n")

        settings = Settings(config_path=tmp_path / "settings.yaml")
        assert settings.mode == "paper"
        assert settings.broker == "alpaca"
        assert settings.trade_mode == "options"
        assert settings.database.password == "legacy-secret"
        assert settings.active_profiles == []
