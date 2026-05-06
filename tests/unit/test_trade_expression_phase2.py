from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime

from config.settings import settings
from core.models import Direction, OptionType, Regime, Signal
from engine.scan_cycle import _trade_expression_block_reason


@contextmanager
def _temporary_trade_expression_settings(**overrides):
    original = {
        "enabled": settings.trade_expression.enabled,
        "shadow_mode": settings.trade_expression.shadow_mode,
    }
    for key, value in overrides.items():
        setattr(settings.trade_expression, key, value)
    try:
        yield
    finally:
        for key, value in original.items():
            setattr(settings.trade_expression, key, value)


def _signal(expression_type: str, reason_codes: list[str] | None = None) -> Signal:
    return Signal(
        instrument_id=1,
        ticker="AAPL",
        direction=Direction.LONG,
        thesis_direction=Direction.LONG,
        option_type=OptionType.CALL,
        strike=200.0,
        expiry=None,
        dte=21,
        ml_confidence=0.8,
        confirming_indicators=["rsi_bullish"],
        expected_return=None,
        risk_score=0.2,
        execution_cost=0.02,
        alpha_score=0.4,
        regime=Regime.TRENDING,
        fingerprint={
            "expression_type": expression_type,
            "expression_reason_codes": reason_codes or [],
        },
        signal_time=datetime.utcnow(),
    )


def test_trade_expression_block_reason_none_when_feature_disabled():
    sig = _signal("reject", ["reversal_risk_reject"])
    with _temporary_trade_expression_settings(enabled=False, shadow_mode=False):
        assert _trade_expression_block_reason(sig) is None


def test_trade_expression_block_reason_none_in_shadow_mode():
    sig = _signal("reject", ["reversal_risk_reject"])
    with _temporary_trade_expression_settings(enabled=True, shadow_mode=True):
        assert _trade_expression_block_reason(sig) is None


def test_trade_expression_block_reason_none_for_non_reject_expression():
    sig = _signal("long_call")
    with _temporary_trade_expression_settings(enabled=True, shadow_mode=False):
        assert _trade_expression_block_reason(sig) is None


def test_trade_expression_block_reason_returns_reason_for_active_reject():
    sig = _signal("reject", ["reversal_risk_reject", "late_but_stable"])
    with _temporary_trade_expression_settings(enabled=True, shadow_mode=False):
        reason = _trade_expression_block_reason(sig)
    assert reason == "trade_expression_reject: reversal_risk_reject, late_but_stable"


def test_trade_expression_yaml_defaults_enforce_rejects_in_production():
    """Pin the post-2026-05-05 production defaults at the YAML layer so a
    future config edit can't silently re-enter shadow mode without showing
    up as a test diff.

    Why YAML-layer rather than runtime settings: the conftest auto-fixture
    `_reset_trade_expression_settings_for_tests` forces shadow_mode=True for
    every test (so the expression layer doesn't hard-block legacy off-hours
    scan tests). That means asserting on `settings.trade_expression.shadow_mode`
    can't see the real default — only the YAML on disk can.

    Reasoning lives in CLAUDE.md "Trade Expression: REJECT enforcement
    (chg-2026-05-05)" section. Headline data: 14-day DB study (n=23 closed
    trades) showed REJECT decisions block 5 losers vs 1 winner — net
    +$4,419 of avoided loss.
    """
    import yaml

    from config.settings import _CONFIG_DIR

    # Both files MUST keep the trade_expression block. Codex P2 review on
    # PR #52 caught the original "if not te: continue" — if the section were
    # silently removed from both YAMLs, runtime would fall back to model
    # defaults (shadow_mode=True, enabled=False) and the enforcement this
    # commit is shipping would quietly disappear. An explicit assertion that
    # the section exists in each targeted file makes the guard effective.
    for name in ("settings.base.yaml", "settings.paper.yaml"):
        with open(_CONFIG_DIR / name) as f:
            cfg = yaml.safe_load(f) or {}
        te = cfg.get("trade_expression")
        assert isinstance(te, dict), (
            f"{name}: trade_expression section is missing — without it, runtime "
            "falls back to model defaults (shadow_mode=True) and the REJECT "
            "enforcement this PR ships is silently disabled."
        )
        # REJECT enforcement is live.
        assert te.get("shadow_mode") is False, (
            f"{name}: trade_expression.shadow_mode must be False — flipping it back "
            "to True silently disables the REJECT enforcement that ships in this PR."
        )
        # Structure conversion stays off until separately validated. Only
        # n=2 historical bull_put_spread candidates exist, both losers —
        # that is not a basis for shipping live structure conversion.
        assert te.get("enable_credit_spreads") is False, (
            f"{name}: enable_credit_spreads must remain False until structure "
            "conversion has its own data-driven validation."
        )
        assert te.get("enable_debit_spreads") is False
        assert te.get("enable_iron_condors") is False
