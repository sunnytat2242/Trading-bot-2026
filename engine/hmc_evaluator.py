"""High-Momentum Continuation (HMC) admission lane evaluator.

The HMC lane is a controlled bypass inside the freshness gate. When a
candidate fails the standard 4-bar freshness check AND the existing RV
bypass paths, the HMC evaluator may still admit it if it presents an
extreme volume signature with intraday alignment, structural integrity,
and adequate liquidity.

Lane behavior is governed by `FreshnessGateConfig.high_momentum_continuation_*`
keys. Default-off; shipped as shadow-mode-first.

See docs/hmc_admission_lane_implementation_rules_2026-04-28.md for the
numbered invariants (I1-I12) this module enforces. Each invariant has a
named test in tests/unit/test_hmc_evaluator.py.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Literal

from config.settings import FreshnessGateConfig
from core.models import OptionType, Regime

HMCTier = Literal["tier1", "tier2"]


@dataclass(frozen=True)
class HMCContext:
    """Inputs the freshness gate hands to the evaluator.

    All fields are required and must be populated by the caller. Sentinel
    values (negative volume_ratio, etc.) trigger the I12 fail-closed path.
    """

    ticker: str
    option_type: OptionType
    volume_ratio: float
    intraday_chg: float
    live_break_distance: float
    bars_since_event: int
    avg_vol_20: float
    is_index_etf: bool
    is_reversal_trade: bool
    flow_qualified: bool
    session_regime_label: str | None
    open_hmc_count: int
    session_hmc_count: int
    market_regime: Regime | None = None


@dataclass(frozen=True)
class HMCDecision:
    """Result returned to the caller.

    `admit=True` means the freshness gate should pass this candidate via the
    HMC lane. `tier` may be set even when `admit=False` (shadow mode), so
    telemetry can record what would have admitted live.
    """

    admit: bool
    tier: HMCTier | None
    reason: str
    telemetry: dict[str, Any] = field(default_factory=dict)


def _build_telemetry(
    ctx: HMCContext, *, decision: str, tier: HMCTier | None, reason: str
) -> dict[str, Any]:
    """Required-keys snapshot for the shadow CSV. See I11."""
    return {
        "decision": decision,
        "tier": tier,
        "reason": reason,
        "ticker": ctx.ticker,
        "side": ctx.option_type.value
        if hasattr(ctx.option_type, "value")
        else str(ctx.option_type),
        "volume_ratio": ctx.volume_ratio,
        "intraday_chg": ctx.intraday_chg,
        "live_break_distance": ctx.live_break_distance,
        "bars_since_event": ctx.bars_since_event,
        "avg_vol_20": ctx.avg_vol_20,
        "is_index_etf": ctx.is_index_etf,
        "session_regime": ctx.session_regime_label,
        "flow_qualified": ctx.flow_qualified,
        "open_hmc_count": ctx.open_hmc_count,
        "session_hmc_count": ctx.session_hmc_count,
    }


class HMCEvaluator:
    """Admission decision for the HMC lane.

    Stateless wrt market data; the only state is the `cfg` passed at
    construction. A new evaluator can be constructed cheaply per scan cycle
    or shared across calls — both are safe.
    """

    def __init__(self, cfg: FreshnessGateConfig) -> None:
        self._cfg = cfg

    def evaluate(self, ctx: HMCContext) -> HMCDecision:
        cfg = self._cfg

        # I1 / I2: disabled short-circuit.
        if not cfg.high_momentum_continuation_enabled:
            return HMCDecision(
                admit=False,
                tier=None,
                reason="hmc_disabled",
                telemetry=_build_telemetry(
                    ctx, decision="disabled", tier=None, reason="hmc_disabled"
                ),
            )

        # I5: reversal exclusion. Defense-in-depth — call site should not invoke
        # HMC for reversals, but enforce here too.
        if ctx.is_reversal_trade:
            reason = "hmc_rejected_reversal_excluded"
            return HMCDecision(
                admit=False,
                tier=None,
                reason=reason,
                telemetry=_build_telemetry(ctx, decision="reject", tier=None, reason=reason),
            )

        # I12: fail-closed on invalid context. Reject when:
        #   - any required numeric is negative (sentinel for missing/invalid data)
        #   - any float used in subsequent comparisons is non-finite (NaN/inf)
        #     would otherwise silently break >= / <= ordering checks
        #   - capacity counters are negative (ought to be impossible via Pydantic
        #     ge=0 in settings, but defense-in-depth at the boundary)
        if (
            ctx.volume_ratio < 0
            or ctx.avg_vol_20 < 0
            or ctx.bars_since_event < 0
            or ctx.open_hmc_count < 0
            or ctx.session_hmc_count < 0
            or not math.isfinite(ctx.volume_ratio)
            or not math.isfinite(ctx.avg_vol_20)
            or not math.isfinite(ctx.intraday_chg)
            or not math.isfinite(ctx.live_break_distance)
        ):
            reason = "hmc_rejected_insufficient_context"
            return HMCDecision(
                admit=False,
                tier=None,
                reason=reason,
                telemetry=_build_telemetry(ctx, decision="reject", tier=None, reason=reason),
            )

        # I8: concurrency caps. Fail before tier work so callers can record
        # "would have admitted but cap reached" if they want via the telemetry.
        if ctx.open_hmc_count >= cfg.high_momentum_continuation_max_concurrent:
            reason = (
                f"hmc_rejected_concurrent_cap "
                f"(open={ctx.open_hmc_count} >= max={cfg.high_momentum_continuation_max_concurrent})"
            )
            return HMCDecision(
                admit=False,
                tier=None,
                reason=reason,
                telemetry=_build_telemetry(ctx, decision="reject", tier=None, reason=reason),
            )
        if ctx.session_hmc_count >= cfg.high_momentum_continuation_max_per_session:
            reason = (
                f"hmc_rejected_per_session_cap "
                f"(session={ctx.session_hmc_count} >= max={cfg.high_momentum_continuation_max_per_session})"
            )
            return HMCDecision(
                admit=False,
                tier=None,
                reason=reason,
                telemetry=_build_telemetry(ctx, decision="reject", tier=None, reason=reason),
            )

        # I9: stale-event ceiling.
        if ctx.bars_since_event > cfg.high_momentum_continuation_max_bars_since_event:
            reason = (
                f"hmc_rejected_too_stale "
                f"(bars_since_event={ctx.bars_since_event} > max={cfg.high_momentum_continuation_max_bars_since_event})"
            )
            return HMCDecision(
                admit=False,
                tier=None,
                reason=reason,
                telemetry=_build_telemetry(ctx, decision="reject", tier=None, reason=reason),
            )

        # I3 (a): tier qualification by RV.
        tier1_threshold = cfg.high_momentum_continuation_volume_ratio_min
        tier2_threshold = cfg.high_momentum_continuation_extreme_volume_ratio_min

        # Defense: inverted YAML (tier2 <= tier1) would silently misclassify.
        # Fail closed with a distinct reason so the misconfiguration is visible.
        if tier2_threshold <= tier1_threshold:
            reason = (
                f"hmc_rejected_misconfigured_tiers "
                f"(tier2={tier2_threshold:.2f}x must be > tier1={tier1_threshold:.2f}x)"
            )
            return HMCDecision(
                admit=False,
                tier=None,
                reason=reason,
                telemetry=_build_telemetry(ctx, decision="reject", tier=None, reason=reason),
            )

        if ctx.volume_ratio >= tier2_threshold:
            tier: HMCTier | None = "tier2"
        elif ctx.volume_ratio >= tier1_threshold:
            tier = "tier1"
        else:
            reason = (
                f"hmc_rejected_below_tier1_volume "
                f"(rv={ctx.volume_ratio:.2f}x < {tier1_threshold:.2f}x)"
            )
            return HMCDecision(
                admit=False,
                tier=None,
                reason=reason,
                telemetry=_build_telemetry(ctx, decision="reject", tier=None, reason=reason),
            )

        # I4: index ETFs require Tier-2.
        if ctx.is_index_etf and tier != "tier2":
            reason = (
                f"hmc_rejected_index_etf_requires_tier2 "
                f"(rv={ctx.volume_ratio:.2f}x < tier2={tier2_threshold:.2f}x)"
            )
            return HMCDecision(
                admit=False,
                tier=None,
                reason=reason,
                telemetry=_build_telemetry(ctx, decision="reject", tier=None, reason=reason),
            )

        # I3 (b): intraday directional alignment.
        alignment_min = cfg.high_momentum_continuation_intraday_alignment_min
        is_call = ctx.option_type == OptionType.CALL
        if is_call:
            aligned = ctx.intraday_chg >= alignment_min
        else:
            aligned = ctx.intraday_chg <= -alignment_min
        if not aligned:
            reason = (
                f"hmc_rejected_intraday_alignment "
                f"(intraday={ctx.intraday_chg:+.2%}, required {'>=' if is_call else '<='}"
                f" {alignment_min if is_call else -alignment_min:+.2%})"
            )
            return HMCDecision(
                admit=False,
                tier=None,
                reason=reason,
                telemetry=_build_telemetry(ctx, decision="reject", tier=None, reason=reason),
            )

        # I3 (c): live break-distance envelope.
        floor = cfg.high_momentum_continuation_live_break_distance_floor
        if ctx.live_break_distance < floor:
            reason = (
                f"hmc_rejected_break_distance_floor "
                f"(live_break={ctx.live_break_distance:+.2%} < floor={floor:+.2%})"
            )
            return HMCDecision(
                admit=False,
                tier=None,
                reason=reason,
                telemetry=_build_telemetry(ctx, decision="reject", tier=None, reason=reason),
            )

        # I3 (d): ADV20 liquidity gate.
        min_adv20 = cfg.high_momentum_continuation_min_adv20
        if ctx.avg_vol_20 < min_adv20:
            reason = (
                f"hmc_rejected_below_min_adv20 "
                f"(adv20={ctx.avg_vol_20:,.0f} < min={min_adv20:,.0f})"
            )
            return HMCDecision(
                admit=False,
                tier=None,
                reason=reason,
                telemetry=_build_telemetry(ctx, decision="reject", tier=None, reason=reason),
            )

        # All gates passed — candidate qualifies.

        # I10: shadow-mode suppression. Tier is recorded so telemetry shows what
        # would have admitted live; admit flag stays False.
        if cfg.high_momentum_continuation_shadow_mode:
            reason = f"hmc_shadow_admit_{tier}"
            return HMCDecision(
                admit=False,
                tier=tier,
                reason=reason,
                telemetry=_build_telemetry(ctx, decision="shadow_admit", tier=tier, reason=reason),
            )

        # Live admit.
        reason = f"hmc_admit_{tier} (rv={ctx.volume_ratio:.1f}x, intraday={ctx.intraday_chg:+.2%}, bse={ctx.bars_since_event})"
        return HMCDecision(
            admit=True,
            tier=tier,
            reason=reason,
            telemetry=_build_telemetry(ctx, decision="admit", tier=tier, reason=reason),
        )
