from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from config.settings import IndexReactionConfig, settings
from core.clock import market_clock
from engine.range_trend_regime import RangeTrendRegimeSnapshot
from engines.index_reaction.corridor_engine import (
    IndexCorridorPolicy,
    build_index_iron_corridor_plan,
    build_iron_corridor_candidate,
)
from engines.index_reaction.models import (
    GammaRegimeSnapshot,
    IndexIronCorridorPlan,
    PriceZone,
    SessionPositioningSnapshot,
)
from engines.zero_dte.models import OptionChainQuote, StrategyCandidate


@dataclass(frozen=True, slots=True)
class RangeBounds:
    lower_bound: float
    upper_bound: float
    midpoint: float
    width: float
    support_reference: float | None
    resistance_reference: float | None
    source: str


@dataclass(frozen=True, slots=True)
class RangeQualificationResult:
    range_qualified: bool
    range_confidence: float
    range_reject_reason: str | None
    range_upper_bound: float | None
    range_lower_bound: float | None
    midpoint: float | None = None
    range_width: float | None = None
    breakout_risk: float | None = None
    reason_codes: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True, slots=True)
class RangePremiumEvaluation:
    evaluated: bool
    qualified: bool
    reject_reason: str | None
    range_confidence: float
    lower_bound: float | None
    upper_bound: float | None
    midpoint: float | None = None
    range_width: float | None = None
    structure_type: str | None = None
    paper_only: bool = True
    reason_codes: tuple[str, ...] = field(default_factory=tuple)
    plan: IndexIronCorridorPlan | None = None
    candidate: StrategyCandidate | None = None


def range_premium_enabled_for_symbol(
    *,
    symbol: str,
    config: IndexReactionConfig | None = None,
) -> bool:
    cfg = config or settings.index_reaction
    normalized = str(symbol or "").strip().upper()
    return bool(cfg.range_premium_enabled) and normalized in {
        item.upper() for item in cfg.range_premium_allowed_symbols
    }


def _clamp(value: float, lower: float, upper: float) -> float:
    return max(lower, min(value, upper))


def _parse_time_string(value: str) -> tuple[int, int]:
    hour_str, minute_str = str(value).split(":", 1)
    return int(hour_str), int(minute_str)


def _is_late_entry(*, now_utc: datetime, config: IndexReactionConfig) -> bool:
    now_et = market_clock.to_et(now_utc)
    hour, minute = _parse_time_string(config.range_premium_latest_entry_time)
    return (now_et.hour, now_et.minute) > (hour, minute)


def _nearest_support(zones: tuple[PriceZone, ...], price: float) -> PriceZone | None:
    below = [zone for zone in zones if zone.level <= price]
    if below:
        return max(below, key=lambda zone: zone.level)
    return max(zones, key=lambda zone: zone.level) if zones else None


def _nearest_resistance(zones: tuple[PriceZone, ...], price: float) -> PriceZone | None:
    above = [zone for zone in zones if zone.level >= price]
    if above:
        return min(above, key=lambda zone: zone.level)
    return min(zones, key=lambda zone: zone.level) if zones else None


def build_expected_range(
    *,
    price: float,
    positioning: SessionPositioningSnapshot,
    session_regime: RangeTrendRegimeSnapshot,
    config: IndexReactionConfig | None = None,
) -> tuple[RangeBounds | None, str | None, tuple[str, ...]]:
    cfg = config or settings.index_reaction
    if price <= 0:
        return None, "invalid_price", ("invalid_price",)

    support = _nearest_support(positioning.support_zones, price)
    resistance = _nearest_resistance(positioning.resistance_zones, price)
    source = "positioning_zones"
    lower = float(support.level) if support is not None else 0.0
    upper = float(resistance.level) if resistance is not None else 0.0

    if lower <= 0 or upper <= 0 or lower >= upper:
        source = "range_regime_bounds"
        lower = float(session_regime.range_low or 0.0)
        upper = float(session_regime.range_high or 0.0)
        support = None
        resistance = None

    if lower <= 0 or upper <= 0 or lower >= upper:
        return None, "inconsistent_range_bounds", ("inconsistent_range_bounds",)

    width = upper - lower
    width_pct = width / max(price, 0.01)
    if width_pct < cfg.range_premium_min_range_width_pct:
        return None, "range_bounds_too_narrow", ("range_bounds_too_narrow", source)
    if width_pct > cfg.range_premium_max_range_width_pct:
        return None, "range_bounds_too_wide", ("range_bounds_too_wide", source)

    return (
        RangeBounds(
            lower_bound=round(lower, 2),
            upper_bound=round(upper, 2),
            midpoint=round((lower + upper) / 2.0, 2),
            width=round(width, 2),
            support_reference=round(support.level, 2) if support is not None else None,
            resistance_reference=round(resistance.level, 2) if resistance is not None else None,
            source=source,
        ),
        None,
        (source,),
    )


def qualify_range_session(
    *,
    symbol: str,
    price: float,
    positioning: SessionPositioningSnapshot,
    session_regime: RangeTrendRegimeSnapshot,
    gamma: GammaRegimeSnapshot | None,
    now_utc: datetime,
    config: IndexReactionConfig | None = None,
) -> RangeQualificationResult:
    cfg = config or settings.index_reaction
    normalized = str(symbol or "").strip().upper()

    if not bool(cfg.range_premium_enabled):
        return RangeQualificationResult(False, 0.0, "range_premium_disabled", None, None)
    if normalized not in {item.upper() for item in cfg.range_premium_allowed_symbols}:
        return RangeQualificationResult(False, 0.0, "symbol_not_allowed", None, None)
    if _is_late_entry(now_utc=now_utc, config=cfg):
        return RangeQualificationResult(False, 0.0, "entry_too_late", None, None)
    if session_regime.regime != "range":
        return RangeQualificationResult(False, 0.0, "session_not_range", None, None)
    if positioning.state != "compression":
        return RangeQualificationResult(
            False,
            round(float(positioning.confidence or 0.0), 4),
            "snapshot_not_compression",
            None,
            None,
        )
    if gamma is None:
        return RangeQualificationResult(False, 0.0, "gamma_missing", None, None)
    if cfg.range_premium_reject_if_gamma_unstable and gamma.regime == "unstable":
        return RangeQualificationResult(False, 0.0, "gamma_unstable", None, None)
    if cfg.range_premium_require_positive_gamma_for_range:
        if str(gamma.gex_sign or "").lower() != "positive":
            return RangeQualificationResult(False, 0.0, "gamma_not_range_friendly", None, None)
        if gamma.regime not in {"range", "pin"}:
            return RangeQualificationResult(False, 0.0, "gamma_not_range_friendly", None, None)

    bounds, reject_reason, bound_reasons = build_expected_range(
        price=price,
        positioning=positioning,
        session_regime=session_regime,
        config=cfg,
    )
    if bounds is None:
        return RangeQualificationResult(
            False, 0.0, reject_reason, None, None, reason_codes=bound_reasons
        )

    distance_to_lower_pct = (price - bounds.lower_bound) / max(price, 0.01)
    distance_to_upper_pct = (bounds.upper_bound - price) / max(price, 0.01)
    if distance_to_upper_pct < cfg.range_premium_min_distance_from_bounds_pct:
        return RangeQualificationResult(
            False,
            0.0,
            "spot_too_close_to_upper_bound",
            bounds.upper_bound,
            bounds.lower_bound,
            midpoint=bounds.midpoint,
            range_width=bounds.width,
            reason_codes=(*bound_reasons, "spot_too_close_to_upper_bound"),
        )
    if distance_to_lower_pct < cfg.range_premium_min_distance_from_bounds_pct:
        return RangeQualificationResult(
            False,
            0.0,
            "spot_too_close_to_lower_bound",
            bounds.upper_bound,
            bounds.lower_bound,
            midpoint=bounds.midpoint,
            range_width=bounds.width,
            reason_codes=(*bound_reasons, "spot_too_close_to_lower_bound"),
        )

    breakout_risk = _clamp(
        (0.35 if (session_regime.breakout_up or session_regime.breakout_down) else 0.0)
        + min(
            abs(float(session_regime.ma_slope or 0.0))
            / max(cfg.range_trend_ma_slope_threshold, 1e-6),
            1.0,
        )
        * 0.30
        + min(max(float(session_regime.atr_ratio or 0.0) - 1.0, 0.0) / 0.50, 1.0) * 0.35,
        0.0,
        1.0,
    )
    if breakout_risk > cfg.range_premium_max_breakout_risk:
        return RangeQualificationResult(
            False,
            0.0,
            "breakout_risk_too_high",
            bounds.upper_bound,
            bounds.lower_bound,
            midpoint=bounds.midpoint,
            range_width=bounds.width,
            breakout_risk=round(breakout_risk, 4),
            reason_codes=(*bound_reasons, "breakout_risk_too_high"),
        )

    # UW flow is additive confirmation (20%), not the deciding factor.
    # A clean structural range (gamma + flat + vol + touches) can qualify without UW.
    # UW absence should not veto a trade that price structure endorses.
    confidence = _clamp(
        (min(float(gamma.confidence or 0.0), 1.0) * 0.35)
        + (0.20 if session_regime.structure_flat else 0.0)
        + (0.15 if session_regime.vol_compressed else 0.0)
        + (
            min(
                (
                    float(session_regime.support_touches or 0)
                    + float(session_regime.resistance_touches or 0)
                )
                / 8.0,
                1.0,
            )
            * 0.10
        )
        + (min(float(positioning.confidence or 0.0), 1.0) * 0.20),
        0.0,
        1.0,
    )
    if confidence < cfg.range_premium_min_confidence:
        return RangeQualificationResult(
            False,
            round(confidence, 4),
            "range_confidence_below_min",
            bounds.upper_bound,
            bounds.lower_bound,
            midpoint=bounds.midpoint,
            range_width=bounds.width,
            breakout_risk=round(breakout_risk, 4),
            reason_codes=(*bound_reasons, "range_confidence_below_min"),
        )

    return RangeQualificationResult(
        True,
        round(confidence, 4),
        None,
        bounds.upper_bound,
        bounds.lower_bound,
        midpoint=bounds.midpoint,
        range_width=bounds.width,
        breakout_risk=round(breakout_risk, 4),
        reason_codes=(*bound_reasons, "range_qualified"),
    )


def _range_premium_policy(*, symbol: str, config: IndexReactionConfig) -> IndexCorridorPolicy:
    return IndexCorridorPolicy(
        execution_symbol=str(symbol or "").strip().upper(),
        execution_price_multiplier=1.0,
        same_day_only=True,
        wing_width_points=float(config.range_premium_max_spread_width),
        min_credit=float(config.range_premium_min_credit),
    )


def _safe_float(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _normalize_chain(
    raw_chain: list[Any],
) -> tuple[list[OptionChainQuote], dict[str, dict[str, float | int | None]]]:
    quotes: list[OptionChainQuote] = []
    metrics: dict[str, dict[str, float | int | None]] = {}
    for snap in raw_chain or []:
        contract = getattr(snap, "contract", None)
        if contract is None:
            continue
        expiry = getattr(contract, "expiry", None)
        right = str(getattr(contract, "right", "") or "").upper()
        if expiry is None or right not in {"C", "P", "CALL", "PUT"}:
            continue
        bid = _safe_float(getattr(snap, "bid", None))
        ask = _safe_float(getattr(snap, "ask", None))
        if bid is None or ask is None or ask <= 0 or ask < bid:
            continue
        option_symbol = str(getattr(contract, "contract_id", "") or "") or None
        quote = OptionChainQuote(
            option_symbol=option_symbol,
            right="CALL" if right in {"C", "CALL"} else "PUT",
            strike=float(getattr(contract, "strike", 0.0) or 0.0),
            expiry=expiry,
            bid=bid,
            ask=ask,
            delta=_safe_float(getattr(snap, "delta", None)),
        )
        quotes.append(quote)
        if option_symbol:
            metrics[option_symbol] = {
                "bid_ask_width": round(ask - bid, 4),
                "volume": int(getattr(snap, "volume", 0) or 0),
                "open_interest": int(getattr(snap, "open_interest", 0) or 0),
                "delta_abs": abs(float(quote.delta)) if quote.delta is not None else None,
            }
    return quotes, metrics


def _is_liquid_option(
    *,
    option_symbol: str | None,
    metrics: dict[str, dict[str, float | int | None]],
    config: IndexReactionConfig,
) -> bool:
    if not option_symbol or option_symbol not in metrics:
        return False
    row = metrics[option_symbol]
    return (
        float(row.get("bid_ask_width") or 999.0) <= float(config.range_premium_max_bid_ask_width)
        and int(row.get("volume") or 0) >= int(config.range_premium_min_volume)
        and int(row.get("open_interest") or 0) >= int(config.range_premium_min_open_interest)
    )


def _filter_chain_for_condor(
    *,
    chain: list[OptionChainQuote],
    metrics: dict[str, dict[str, float | int | None]],
    price: float,
    qualification: RangeQualificationResult,
    config: IndexReactionConfig,
) -> list[OptionChainQuote]:
    lower_bound = float(qualification.range_lower_bound or 0.0)
    upper_bound = float(qualification.range_upper_bound or 0.0)
    long_put_floor = lower_bound - float(config.range_premium_max_spread_width)
    long_call_floor = upper_bound + float(config.range_premium_max_spread_width)
    filtered: list[OptionChainQuote] = []
    for quote in chain:
        option_symbol = quote.option_symbol
        width = float(metrics.get(option_symbol or "", {}).get("bid_ask_width") or 999.0)
        if width > (float(config.range_premium_max_bid_ask_width) * 2.0):
            continue
        if quote.right == "PUT":
            if quote.strike <= long_put_floor:
                filtered.append(quote)
                continue
            if quote.strike > lower_bound:
                continue
        else:
            if quote.strike >= long_call_floor:
                filtered.append(quote)
                continue
            if quote.strike < upper_bound:
                continue

        if not _is_liquid_option(option_symbol=option_symbol, metrics=metrics, config=config):
            continue
        if abs(quote.strike - price) / max(price, 0.01) < float(
            config.range_premium_min_short_strike_distance_pct
        ):
            continue
        if quote.delta is not None and abs(float(quote.delta)) > float(
            config.range_premium_max_short_delta_abs
        ):
            continue
        filtered.append(quote)
    return filtered


def _has_viable_short_candidates(
    *,
    chain: list[OptionChainQuote],
    price: float,
    qualification: RangeQualificationResult,
    config: IndexReactionConfig,
) -> bool:
    lower_bound = float(qualification.range_lower_bound or 0.0)
    upper_bound = float(qualification.range_upper_bound or 0.0)
    has_put = False
    has_call = False
    for quote in chain:
        if abs(quote.strike - price) / max(price, 0.01) < float(
            config.range_premium_min_short_strike_distance_pct
        ):
            continue
        if quote.delta is not None and abs(float(quote.delta)) > float(
            config.range_premium_max_short_delta_abs
        ):
            continue
        if quote.right == "PUT" and quote.strike <= lower_bound:
            has_put = True
        if quote.right == "CALL" and quote.strike >= upper_bound:
            has_call = True
    return has_put and has_call


def select_iron_condor_legs(
    *,
    symbol: str,
    price: float,
    qualification: RangeQualificationResult,
    raw_chain: list[Any],
    snapshot_time: datetime,
    config: IndexReactionConfig | None = None,
) -> RangePremiumEvaluation:
    cfg = config or settings.index_reaction
    if not raw_chain:
        return RangePremiumEvaluation(
            evaluated=True,
            qualified=False,
            reject_reason="option_chain_unavailable",
            range_confidence=qualification.range_confidence,
            lower_bound=qualification.range_lower_bound,
            upper_bound=qualification.range_upper_bound,
            midpoint=qualification.midpoint,
            range_width=qualification.range_width,
            reason_codes=("option_chain_unavailable",),
        )

    chain, metrics = _normalize_chain(raw_chain)
    if not _has_viable_short_candidates(
        chain=chain,
        price=price,
        qualification=qualification,
        config=cfg,
    ):
        return RangePremiumEvaluation(
            evaluated=True,
            qualified=False,
            reject_reason="no_clean_condor_strikes",
            range_confidence=qualification.range_confidence,
            lower_bound=qualification.range_lower_bound,
            upper_bound=qualification.range_upper_bound,
            midpoint=qualification.midpoint,
            range_width=qualification.range_width,
            reason_codes=("no_clean_condor_strikes",),
        )
    filtered_chain = _filter_chain_for_condor(
        chain=chain,
        metrics=metrics,
        price=price,
        qualification=qualification,
        config=cfg,
    )
    if not _has_viable_short_candidates(
        chain=filtered_chain,
        price=price,
        qualification=qualification,
        config=cfg,
    ):
        return RangePremiumEvaluation(
            evaluated=True,
            qualified=False,
            reject_reason="liquidity_below_min",
            range_confidence=qualification.range_confidence,
            lower_bound=qualification.range_lower_bound,
            upper_bound=qualification.range_upper_bound,
            midpoint=qualification.midpoint,
            range_width=qualification.range_width,
            reason_codes=("liquidity_below_min",),
        )
    if not filtered_chain:
        return RangePremiumEvaluation(
            evaluated=True,
            qualified=False,
            reject_reason="liquidity_below_min",
            range_confidence=qualification.range_confidence,
            lower_bound=qualification.range_lower_bound,
            upper_bound=qualification.range_upper_bound,
            midpoint=qualification.midpoint,
            range_width=qualification.range_width,
            reason_codes=("liquidity_below_min",),
        )

    policy = _range_premium_policy(symbol=symbol, config=cfg)
    positioning = SessionPositioningSnapshot(
        symbol=symbol,
        created_at=snapshot_time,
        valid_until=snapshot_time,
        state="compression",
        confidence=qualification.range_confidence,
        pressure_score=0.0,
        bullish_flow_score=0.0,
        bearish_flow_score=0.0,
        support_zones=(
            PriceZone(
                level=float(qualification.range_lower_bound or 0.0),
                strength=qualification.range_confidence,
                score=qualification.range_confidence,
                hit_count=1,
                kind="support",
                dominant_bias="mixed",
            ),
        ),
        resistance_zones=(
            PriceZone(
                level=float(qualification.range_upper_bound or 0.0),
                strength=qualification.range_confidence,
                score=qualification.range_confidence,
                hit_count=1,
                kind="resistance",
                dominant_bias="mixed",
            ),
        ),
    )
    plan, plan_reasons = build_index_iron_corridor_plan(
        symbol=symbol,
        price=price,
        positioning=positioning,
        gamma=None,
        as_of=snapshot_time,
        policy=policy,
    )
    if plan is None:
        return RangePremiumEvaluation(
            evaluated=True,
            qualified=False,
            reject_reason="no_clean_condor_strikes",
            range_confidence=qualification.range_confidence,
            lower_bound=qualification.range_lower_bound,
            upper_bound=qualification.range_upper_bound,
            midpoint=qualification.midpoint,
            range_width=qualification.range_width,
            reason_codes=tuple(plan_reasons or ("no_clean_condor_strikes",)),
        )

    try:
        candidate = build_iron_corridor_candidate(
            plan=plan,
            chain=filtered_chain,
            snapshot_time=snapshot_time,
            reason_codes=[
                "range_premium",
                "range_premium_iron_condor",
                f"profit_target_pct={cfg.range_premium_profit_target_pct:.2f}",
                f"stop_loss_multiple={cfg.range_premium_stop_loss_multiple:.2f}",
                f"force_exit_time={cfg.range_premium_force_exit_time}",
            ],
        )
    except Exception:
        if cfg.range_premium_allow_one_sided_credit_spread_fallback:
            reject_reason = "one_sided_credit_spread_fallback_not_implemented"
        else:
            reject_reason = "no_clean_condor_strikes"
        return RangePremiumEvaluation(
            evaluated=True,
            qualified=False,
            reject_reason=reject_reason,
            range_confidence=qualification.range_confidence,
            lower_bound=qualification.range_lower_bound,
            upper_bound=qualification.range_upper_bound,
            midpoint=qualification.midpoint,
            range_width=qualification.range_width,
            reason_codes=(reject_reason,),
        )

    credit_to_width_ratio = candidate.entry_net_credit / max(candidate.width_points, 0.01)
    if candidate.entry_net_credit < cfg.range_premium_min_credit:
        return RangePremiumEvaluation(
            evaluated=True,
            qualified=False,
            reject_reason="credit_below_min",
            range_confidence=qualification.range_confidence,
            lower_bound=qualification.range_lower_bound,
            upper_bound=qualification.range_upper_bound,
            midpoint=qualification.midpoint,
            range_width=qualification.range_width,
            reason_codes=("credit_below_min",),
        )
    if credit_to_width_ratio < cfg.range_premium_min_credit_to_width_ratio:
        return RangePremiumEvaluation(
            evaluated=True,
            qualified=False,
            reject_reason="credit_to_width_below_min",
            range_confidence=qualification.range_confidence,
            lower_bound=qualification.range_lower_bound,
            upper_bound=qualification.range_upper_bound,
            midpoint=qualification.midpoint,
            range_width=qualification.range_width,
            reason_codes=("credit_to_width_below_min",),
        )
    if candidate.width_points > cfg.range_premium_max_spread_width:
        return RangePremiumEvaluation(
            evaluated=True,
            qualified=False,
            reject_reason="spread_width_too_large",
            range_confidence=qualification.range_confidence,
            lower_bound=qualification.range_lower_bound,
            upper_bound=qualification.range_upper_bound,
            midpoint=qualification.midpoint,
            range_width=qualification.range_width,
            reason_codes=("spread_width_too_large",),
        )
    if candidate.max_loss > cfg.range_premium_max_position_risk:
        return RangePremiumEvaluation(
            evaluated=True,
            qualified=False,
            reject_reason="max_position_risk_exceeded",
            range_confidence=qualification.range_confidence,
            lower_bound=qualification.range_lower_bound,
            upper_bound=qualification.range_upper_bound,
            midpoint=qualification.midpoint,
            range_width=qualification.range_width,
            reason_codes=("max_position_risk_exceeded",),
        )

    short_put = next((leg for leg in candidate.legs if leg.leg_id == "short_put"), None)
    short_call = next((leg for leg in candidate.legs if leg.leg_id == "short_call"), None)
    if short_put is None or short_call is None:
        return RangePremiumEvaluation(
            evaluated=True,
            qualified=False,
            reject_reason="no_clean_condor_strikes",
            range_confidence=qualification.range_confidence,
            lower_bound=qualification.range_lower_bound,
            upper_bound=qualification.range_upper_bound,
            midpoint=qualification.midpoint,
            range_width=qualification.range_width,
            reason_codes=("no_clean_condor_strikes",),
        )
    if short_put.strike > float(
        qualification.range_lower_bound or 0.0
    ) or short_call.strike < float(qualification.range_upper_bound or 0.0):
        return RangePremiumEvaluation(
            evaluated=True,
            qualified=False,
            reject_reason="short_strike_inside_expected_range",
            range_confidence=qualification.range_confidence,
            lower_bound=qualification.range_lower_bound,
            upper_bound=qualification.range_upper_bound,
            midpoint=qualification.midpoint,
            range_width=qualification.range_width,
            reason_codes=("short_strike_inside_expected_range",),
        )

    candidate = candidate.model_copy(
        update={
            "reason_codes": [
                *candidate.reason_codes,
                f"range_confidence={qualification.range_confidence:.2f}",
                f"credit_to_width={credit_to_width_ratio:.2f}",
            ]
        }
    )
    return RangePremiumEvaluation(
        evaluated=True,
        qualified=True,
        reject_reason=None,
        range_confidence=qualification.range_confidence,
        lower_bound=qualification.range_lower_bound,
        upper_bound=qualification.range_upper_bound,
        midpoint=qualification.midpoint,
        range_width=qualification.range_width,
        structure_type="iron_condor",
        paper_only=bool(cfg.range_premium_paper_only),
        reason_codes=tuple(candidate.reason_codes),
        plan=plan,
        candidate=candidate,
    )


def evaluate_range_premium_trade(
    *,
    symbol: str,
    price: float,
    positioning: SessionPositioningSnapshot,
    session_regime: RangeTrendRegimeSnapshot,
    gamma: GammaRegimeSnapshot | None,
    raw_chain: list[Any],
    now_utc: datetime | None = None,
    config: IndexReactionConfig | None = None,
) -> RangePremiumEvaluation:
    cfg = config or settings.index_reaction
    now = now_utc or datetime.now(UTC)
    qualification = qualify_range_session(
        symbol=symbol,
        price=price,
        positioning=positioning,
        session_regime=session_regime,
        gamma=gamma,
        now_utc=now,
        config=cfg,
    )
    if not qualification.range_qualified:
        return RangePremiumEvaluation(
            evaluated=True,
            qualified=False,
            reject_reason=qualification.range_reject_reason,
            range_confidence=qualification.range_confidence,
            lower_bound=qualification.range_lower_bound,
            upper_bound=qualification.range_upper_bound,
            midpoint=qualification.midpoint,
            range_width=qualification.range_width,
            reason_codes=qualification.reason_codes,
        )
    return select_iron_condor_legs(
        symbol=symbol,
        price=price,
        qualification=qualification,
        raw_chain=raw_chain,
        snapshot_time=now,
        config=cfg,
    )
