"""
Unit tests for the options policy resolver.

Step 1 goal:
- add options-mode scaffolding with no behavior change
- prove the default policy reproduces the current options thresholds
"""

from config.settings import Settings
from strategy.options_policy import is_aggressive_paper_options_mode, resolve_options_policy


def test_default_aggressive_policy_matches_current_options_defaults():
    policy = resolve_options_policy()

    assert policy.mode_name == "aggressive"
    assert policy.max_risk_per_trade_pct == 0.05
    assert policy.force_market_entry is False
    assert policy.max_open_positions == 8
    assert policy.max_per_sector == 2
    assert policy.portfolio_beta_cap == 5.0
    assert policy.min_dte == 14
    assert policy.max_dte == 45
    assert policy.preferred_dte_min == 14
    assert policy.preferred_dte_max == 30
    assert policy.delta_min == 0.25
    assert policy.delta_max == 0.70
    assert policy.target_delta == 0.45
    assert policy.max_spread_pct == 0.10
    assert policy.max_spread_abs_floor == 0.25
    assert policy.max_spread_abs_mid_multiplier == 0.08
    assert policy.min_open_interest == 250
    assert policy.min_daily_volume == 50
    assert policy.min_confirming_indicators == 1
    assert policy.min_ai_conviction == 35
    assert policy.min_underlying_price == 15.0
    assert policy.min_underlying_adv20 == 50_000_000.0
    assert policy.max_strike_distance_pct == 0.15
    assert policy.strike_distance_weight == 100
    assert policy.dte_weight == 1.0
    assert policy.delta_weight == 10
    assert policy.spread_pct_weight == 10
    assert policy.volume_penalty_no_print == 2.0
    assert policy.position_size_multiplier == 1.0
    assert policy.min_remaining_dte_exit == 5
    # Profit ladder + early winner protection
    assert policy.early_profit_protect_gain_pct == 0.10
    assert policy.early_profit_floor_exit_pct == 0.00
    assert policy.fresh_trade_early_profit_floor_exit_pct == 0.02
    assert policy.low_dte_early_profit_floor_exit_pct == 0.05
    assert policy.fresh_trade_first_profit_trim_gain_pct == 0.15
    assert policy.first_profit_trim_gain_pct == 0.20
    assert policy.first_profit_trim_fraction == 0.25
    assert policy.second_profit_trim_gain_pct == 0.60
    assert policy.second_profit_trim_fraction == 0.25
    assert policy.final_profit_exit_gain_pct == 1.00
    assert policy.post_trim_giveback_exit_pct == 0.12
    assert policy.low_dte_post_trim_giveback_exit_pct == 0.06
    # Time stop + DTE-tiered decay stop (optimised)
    assert policy.time_stop_days == 10
    assert policy.time_stop_min_gain_pct == 0.10
    assert policy.decay_stop_short_dte_pct == 0.20
    assert policy.decay_stop_mid_dte_pct == 0.35


def test_stable_policy_is_defined_but_not_defaulted():
    policy = resolve_options_policy("stable")

    assert policy.mode_name == "stable"
    assert policy.max_risk_per_trade_pct == 0.05
    assert policy.force_market_entry is False
    assert policy.max_open_positions == 5
    assert policy.max_per_sector == 2
    assert policy.portfolio_beta_cap == 5.0
    assert policy.min_dte == 14
    assert policy.max_dte == 30
    assert policy.preferred_dte_min == 18
    assert policy.preferred_dte_max == 28
    assert policy.delta_min == 0.30
    assert policy.delta_max == 0.45
    assert policy.target_delta == 0.35
    assert policy.max_spread_pct == 0.08
    assert policy.max_spread_abs_floor == 0.12
    assert policy.max_spread_abs_mid_multiplier == 0.04
    assert policy.min_open_interest == 1000
    assert policy.min_daily_volume == 250
    assert policy.min_confirming_indicators == 3
    assert policy.min_ai_conviction == 65
    assert policy.min_underlying_price == 20.0
    assert policy.min_underlying_adv20 == 100_000_000.0
    assert policy.max_strike_distance_pct == 0.07
    assert policy.strike_distance_weight == 120
    assert policy.dte_weight == 1.5
    assert policy.delta_weight == 12
    assert policy.spread_pct_weight == 16
    assert policy.volume_penalty_no_print == 4.0
    assert policy.position_size_multiplier == 0.85
    assert policy.min_remaining_dte_exit == 7
    assert policy.early_profit_protect_gain_pct == 0.10
    assert policy.early_profit_floor_exit_pct == 0.00
    assert policy.fresh_trade_early_profit_floor_exit_pct == 0.02
    assert policy.low_dte_early_profit_floor_exit_pct == 0.05
    assert policy.fresh_trade_first_profit_trim_gain_pct == 0.15
    assert policy.first_profit_trim_gain_pct == 0.20
    assert policy.first_profit_trim_fraction == 0.25
    assert policy.second_profit_trim_gain_pct == 0.50
    assert policy.second_profit_trim_fraction == 0.50
    assert policy.final_profit_exit_gain_pct == 1.00
    assert policy.post_trim_giveback_exit_pct == 0.12
    assert policy.low_dte_post_trim_giveback_exit_pct == 0.08
    assert policy.time_stop_days == 14
    assert policy.time_stop_min_gain_pct == 0.10
    assert policy.decay_stop_short_dte_pct == 0.25
    assert policy.decay_stop_mid_dte_pct == 0.40


def test_unknown_policy_mode_fails_clearly():
    try:
        resolve_options_policy("unknown")
    except ValueError as exc:
        assert "unknown" in str(exc)
    else:
        raise AssertionError("resolve_options_policy should reject unknown mode")


def test_standard_entry_dte_policy_is_swing_not_zero_dte():
    """Strategy-audit C1 invariant: standard (non-reversal) options entries use
    a 14+ DTE swing window, not a 0-DTE window. CLAUDE.md previously claimed
    0-DTE focus; this test guards against any future regression that would
    lower the standard-entry `min_dte` floor below 14 days.

    Note: aggressive-mode reversal trades carry a separate, shorter-dated DTE
    override (`reversal_min_dte` / `reversal_max_dte`) — those are validated
    by `test_aggressive_reversal_overrides_use_short_dte_window` below. This
    test deliberately does NOT assert anything about the reversal window.

    If a 0-DTE strategy is ever genuinely intended for standard entries,
    update this test in the same commit that lowers `min_dte` and update
    CLAUDE.md / README to match.
    """
    aggressive = resolve_options_policy("aggressive")
    stable = resolve_options_policy("stable")

    # Both modes must enter at least 14 DTE on the standard (non-reversal) path.
    assert aggressive.min_dte >= 14, (
        f"aggressive.min_dte={aggressive.min_dte} below 14-day swing floor; "
        "CLAUDE.md describes a 14-45 DTE swing bot, not 0-DTE"
    )
    assert stable.min_dte >= 14, f"stable.min_dte={stable.min_dte} below 14-day swing floor"

    # max_dte must be a real positive horizon (i.e. NOT same-day expiry).
    assert aggressive.max_dte >= aggressive.min_dte
    assert stable.max_dte >= stable.min_dte
    assert aggressive.max_dte >= 14
    assert stable.max_dte >= 14

    # Preferred window must sit inside [min_dte, max_dte].
    assert (
        aggressive.min_dte
        <= aggressive.preferred_dte_min
        <= aggressive.preferred_dte_max
        <= aggressive.max_dte
    )
    assert stable.min_dte <= stable.preferred_dte_min <= stable.preferred_dte_max <= stable.max_dte

    # Time stop must be a multi-day window — incompatible with 0-DTE same-day expiry.
    assert aggressive.time_stop_days >= 1
    assert stable.time_stop_days >= 1


def test_aggressive_reversal_overrides_use_short_dte_window():
    """Strategy-audit C1 corollary: aggressive-mode reversal trades may use a
    shorter-dated DTE window than the 14+ DTE standard entry policy. Reversal
    trades are intentionally short-horizon (counter-trend confluence with
    tight time-to-decision), and the policy already documents this with
    `reversal_min_dte` / `reversal_max_dte` distinct from `min_dte` / `max_dte`.

    This test exists so the "C1 swing floor" narrative is not over-applied to
    the reversal path. It locks the existing reversal DTE window so a future
    config change cannot silently widen reversal trades into the standard
    swing horizon (or shrink them to 0-DTE) without updating this assertion.
    """
    aggressive = resolve_options_policy("aggressive")

    # Reversal mode must actually be on; otherwise the window values are moot
    # and the test below would silently pass against a disabled feature.
    assert aggressive.reversal_enabled is True

    # Lock the exact aggressive reversal override window. If a future config
    # change widens or shrinks these bounds, this test must be updated in the
    # same commit and the docstring above re-justified.
    assert aggressive.reversal_min_dte == 5
    assert aggressive.reversal_max_dte == 14

    # Structural invariants: reversal window must sit at or below the standard
    # min_dte=14 floor (i.e. it is a short-horizon override, not a widening of
    # the standard 14-45 swing window). Equality at min_dte=14 is allowed and
    # matches the current policy: a 14-DTE option is the boundary case where
    # `is_reversal_trade` decides which path applies.
    assert aggressive.reversal_max_dte >= aggressive.reversal_min_dte
    assert aggressive.reversal_max_dte <= aggressive.min_dte, (
        f"reversal_max_dte={aggressive.reversal_max_dte} should sit at or below the "
        f"standard min_dte={aggressive.min_dte}; reversal is intentionally a "
        "short-horizon override, not a widening of the swing window."
    )


def test_policy_can_resolve_from_injected_settings(tmp_path):
    (tmp_path / "settings.yaml").write_text(
        """
mode: paper
broker: alpaca
trade_mode: options
options:
  options_mode: stable
risk:
  max_risk_per_trade_pct: 0.01
        """.strip()
    )

    settings_obj = Settings(config_path=tmp_path / "settings.yaml")
    policy = resolve_options_policy(settings_obj=settings_obj)

    assert policy.mode_name == "stable"


def test_is_aggressive_paper_options_mode_requires_paper_options_aggressive(tmp_path):
    (tmp_path / "settings.yaml").write_text(
        """
mode: paper
broker: alpaca
trade_mode: options
options:
  options_mode: aggressive
        """.strip()
    )

    settings_obj = Settings(config_path=tmp_path / "settings.yaml")

    assert is_aggressive_paper_options_mode(settings_obj) is True
