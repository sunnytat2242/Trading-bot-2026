from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from engines.index_reaction.models import (
    GammaRegimeSnapshot,
    IndexIronCorridorPlan,
    IndexRangeEstimate,
    PriceZone,
    SessionPositioningSnapshot,
)
from engines.zero_dte.models import (
    OptionChainQuote,
    OptionLegQuote,
    SessionPhase,
    StrategyCandidate,
    StrategyType,
)


@dataclass(frozen=True, slots=True)
class IndexCorridorPolicy:
    execution_symbol: str = "SPX"
    execution_price_multiplier: float = 1.0
    target_dte_days: int = 0
    same_day_only: bool = True
    wing_width_points: float = 15.0
    min_credit: float = 1.0
    min_buffer_pct: float = 0.0015
    directional_tilt_strength: float = 0.35
    trend_width_scale: float = 1.12
    range_width_scale: float = 0.95
    pin_width_scale: float = 0.90
    min_neutral_side_credit_share: float = 0.20
    # Minimum points between spot and either short strike at entry. 0 disables.
    min_short_strike_buffer_points: float = 0.0


def _support_reference(zones: tuple[PriceZone, ...], price: float) -> PriceZone | None:
    if not zones:
        return None
    below = [zone for zone in zones if zone.level <= price]
    if below:
        return max(below, key=lambda zone: zone.level)
    return min(zones, key=lambda zone: abs(zone.level - price))


def _resistance_reference(zones: tuple[PriceZone, ...], price: float) -> PriceZone | None:
    if not zones:
        return None
    above = [zone for zone in zones if zone.level >= price]
    if above:
        return min(above, key=lambda zone: zone.level)
    return min(zones, key=lambda zone: abs(zone.level - price))


def _clamp(value: float, lower: float, upper: float) -> float:
    return max(lower, min(value, upper))


def _state_bias_score(positioning: SessionPositioningSnapshot) -> float:
    if positioning.state == "bullish_pressure":
        return 0.35
    if positioning.state == "bearish_pressure":
        return -0.35
    if positioning.state == "compression":
        return 0.0
    pressure_score = float(positioning.pressure_score or 0.0)
    if pressure_score == 0.0:
        return 0.0
    return _clamp(pressure_score / 12.0, -0.15, 0.15)


def _market_tide_bias_score(positioning: SessionPositioningSnapshot) -> float:
    label = str(positioning.market_tide_bias or "").strip().lower()
    if not label:
        return 0.0
    bullish_tokens = ("bull", "risk_on", "up")
    bearish_tokens = ("bear", "risk_off", "down")
    if any(token in label for token in bullish_tokens):
        return 0.15
    if any(token in label for token in bearish_tokens):
        return -0.15
    return 0.0


def _gamma_bias_score(gamma: GammaRegimeSnapshot | None, price: float) -> float:
    if gamma is None:
        return 0.0
    if gamma.regime == "unstable":
        return 0.0
    if gamma.regime == "trend":
        direction = 1.0 if price >= float(gamma.flip_level or 0.0) else -1.0
        return direction * max(0.10, min(float(gamma.confidence or 0.0), 1.0) * 0.25)
    return 0.0


def _gamma_width_scale(gamma: GammaRegimeSnapshot | None, policy: IndexCorridorPolicy) -> float:
    if gamma is None:
        return 1.0
    if gamma.regime == "trend":
        return policy.trend_width_scale
    if gamma.regime == "range":
        return policy.range_width_scale
    if gamma.regime == "pin":
        return policy.pin_width_scale
    return 1.0


def _bias_label(score: float) -> str:
    if score >= 0.18:
        return "bullish"
    if score <= -0.18:
        return "bearish"
    return "neutral"


def explain_index_corridor_range(
    *,
    symbol: str,
    price: float,
    positioning: SessionPositioningSnapshot,
    gamma: GammaRegimeSnapshot | None = None,
    as_of: datetime | None = None,
    policy: IndexCorridorPolicy | None = None,
) -> tuple[IndexRangeEstimate | None, list[str]]:
    cfg = policy or IndexCorridorPolicy()
    if price <= 0:
        return None, ["invalid_price"]
    if gamma is not None and gamma.regime == "unstable":
        return None, ["gamma_regime=unstable"]

    support = _support_reference(positioning.support_zones, price)
    resistance = _resistance_reference(positioning.resistance_zones, price)
    if support is None or resistance is None:
        return None, ["range_reference_missing"]
    if support.level >= resistance.level:
        return None, ["range_reference_inverted"]

    min_buffer = max(price * cfg.min_buffer_pct, 1.0)
    downside_buffer = max(price - support.level, min_buffer)
    upside_buffer = max(resistance.level - price, min_buffer)

    width_scale = _gamma_width_scale(gamma, cfg)
    downside_buffer *= width_scale
    upside_buffer *= width_scale

    bias_score = _clamp(
        _state_bias_score(positioning)
        + _market_tide_bias_score(positioning)
        + _gamma_bias_score(gamma, price),
        -1.0,
        1.0,
    )
    bias = _bias_label(bias_score)
    tilt = min(abs(bias_score), 1.0) * cfg.directional_tilt_strength
    if bias == "bullish":
        downside_buffer *= max(0.55, 1.0 - tilt)
        upside_buffer *= 1.0 + (tilt * 0.75)
    elif bias == "bearish":
        downside_buffer *= 1.0 + (tilt * 0.75)
        upside_buffer *= max(0.55, 1.0 - tilt)

    lower_bound = round(price - downside_buffer, 2)
    upper_bound = round(price + upside_buffer, 2)
    if lower_bound >= upper_bound:
        return None, ["projected_range_invalid"]

    zone_strength = min((support.strength + resistance.strength) / 2.0, 1.0)
    gamma_confidence = min(float(gamma.confidence or 0.0), 1.0) if gamma is not None else 0.0
    # UW flow is additive confirmation (15%), not the primary signal.
    # Primary signals are gamma positioning (30%) and S/R zone quality (25%).
    confidence = round(
        min(
            0.98,
            0.20
            + (gamma_confidence * 0.30)
            + (zone_strength * 0.25)
            + (min(float(positioning.confidence or 0.0), 1.0) * 0.15)
            + (min(abs(bias_score), 1.0) * 0.10),
        ),
        4,
    )

    reasons = [
        f"snapshot_state={positioning.state}",
        f"directional_bias={bias}",
        f"support_ref={support.level:.2f}",
        f"resistance_ref={resistance.level:.2f}",
    ]
    if gamma is not None:
        reasons.append(f"gamma_regime={gamma.regime}")

    estimate = IndexRangeEstimate(
        symbol=symbol.upper(),
        as_of=as_of or datetime.now(UTC),
        price=round(price, 2),
        lower_bound=lower_bound,
        upper_bound=upper_bound,
        midpoint=round((lower_bound + upper_bound) / 2.0, 2),
        downside_buffer=round(price - lower_bound, 2),
        upside_buffer=round(upper_bound - price, 2),
        directional_bias=bias,
        confidence=confidence,
        support_reference=round(support.level, 2),
        resistance_reference=round(resistance.level, 2),
        gamma_regime=gamma.regime if gamma is not None else "unavailable",
        reasons=tuple(reasons),
    )
    return estimate, reasons


def build_index_iron_corridor_plan(
    *,
    symbol: str,
    price: float,
    positioning: SessionPositioningSnapshot,
    gamma: GammaRegimeSnapshot | None = None,
    as_of: datetime | None = None,
    policy: IndexCorridorPolicy | None = None,
) -> tuple[IndexIronCorridorPlan | None, list[str]]:
    cfg = policy or IndexCorridorPolicy()
    estimate, reasons = explain_index_corridor_range(
        symbol=symbol,
        price=price,
        positioning=positioning,
        gamma=gamma,
        as_of=as_of,
        policy=cfg,
    )
    if estimate is None:
        return None, reasons

    plan_time = as_of or estimate.as_of
    expiry = (
        plan_time.date()
        if cfg.same_day_only
        else plan_time.date() + timedelta(days=cfg.target_dte_days)
    )
    multiplier = max(float(cfg.execution_price_multiplier or 1.0), 0.0001)
    plan = IndexIronCorridorPlan(
        underlying_symbol=symbol.upper(),
        execution_symbol=cfg.execution_symbol.upper(),
        as_of=plan_time,
        expiry=expiry,
        price=round(estimate.price * multiplier, 2),
        lower_bound=round(estimate.lower_bound * multiplier, 2),
        upper_bound=round(estimate.upper_bound * multiplier, 2),
        midpoint=round(estimate.midpoint * multiplier, 2),
        directional_bias=estimate.directional_bias,
        confidence=estimate.confidence,
        wing_width_points=cfg.wing_width_points,
        target_credit_floor=cfg.min_credit,
        support_reference=(
            round(estimate.support_reference * multiplier, 2)
            if estimate.support_reference is not None
            else None
        ),
        resistance_reference=(
            round(estimate.resistance_reference * multiplier, 2)
            if estimate.resistance_reference is not None
            else None
        ),
        gamma_regime=estimate.gamma_regime,
        reasons=estimate.reasons,
    )
    return plan, reasons


def _resolve_target_expiry(
    chain: list[OptionChainQuote],
    *,
    snapshot_time: datetime,
    policy: IndexCorridorPolicy,
) -> date:
    expiries = sorted({quote.expiry for quote in chain})
    if not expiries:
        raise ValueError("no option expiries available for iron corridor build")
    if policy.same_day_only:
        expiry = snapshot_time.date()
        if expiry not in expiries:
            raise ValueError("no same-day chain available for iron corridor build")
        return expiry

    target_expiry = snapshot_time.date() + timedelta(days=policy.target_dte_days)
    return min(expiries, key=lambda expiry: (abs((expiry - target_expiry).days), expiry))


def _valid_quotes(
    chain: list[OptionChainQuote],
    *,
    expiry: date,
) -> list[OptionChainQuote]:
    return [
        quote
        for quote in chain
        if quote.expiry == expiry
        and quote.bid is not None
        and quote.ask is not None
        and quote.ask >= quote.bid
        and quote.ask > 0.0
    ]


def _pick_long_put(
    quotes: list[OptionChainQuote],
    *,
    short_strike: float,
    width_points: float,
) -> OptionChainQuote | None:
    candidates = [
        quote
        for quote in quotes
        if quote.right == "PUT" and quote.strike <= round(short_strike - width_points, 4)
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda quote: quote.strike)


def _pick_long_call(
    quotes: list[OptionChainQuote],
    *,
    short_strike: float,
    width_points: float,
) -> OptionChainQuote | None:
    candidates = [
        quote
        for quote in quotes
        if quote.right == "CALL" and quote.strike >= round(short_strike + width_points, 4)
    ]
    if not candidates:
        return None
    return min(candidates, key=lambda quote: quote.strike)


def _entry_credit(
    short_put: OptionChainQuote,
    long_put: OptionChainQuote,
    short_call: OptionChainQuote,
    long_call: OptionChainQuote,
) -> float:
    credit = (short_put.bid - long_put.ask) + (short_call.bid - long_call.ask)
    return round(max(0.0, credit), 4)


def _spread_credit(short_quote: OptionChainQuote, long_quote: OptionChainQuote) -> float:
    return round(max(0.0, float(short_quote.bid) - float(long_quote.ask)), 4)


def _side_credit_shares(
    *,
    put_credit: float,
    call_credit: float,
) -> tuple[float, float]:
    total_credit = max(put_credit + call_credit, 0.0)
    if total_credit <= 0.0:
        return 0.0, 0.0
    return round(put_credit / total_credit, 4), round(call_credit / total_credit, 4)


def _neutral_credit_balance_ok(
    *,
    directional_bias: str,
    put_credit: float,
    call_credit: float,
    policy: IndexCorridorPolicy,
) -> bool:
    if directional_bias != "neutral":
        return True
    put_share, call_share = _side_credit_shares(put_credit=put_credit, call_credit=call_credit)
    min_share = max(0.0, min(float(policy.min_neutral_side_credit_share or 0.0), 0.49))
    return min(put_share, call_share) >= min_share


def _corridor_score(
    *,
    entry_credit: float,
    width: float,
    confidence: float,
    put_credit: float,
    call_credit: float,
    directional_bias: str,
) -> float:
    base_score = (entry_credit / width) * max(confidence, 0.25)
    put_share, _ = _side_credit_shares(put_credit=put_credit, call_credit=call_credit)
    target_put_share = 0.50
    if directional_bias == "bullish":
        target_put_share = 0.60
    elif directional_bias == "bearish":
        target_put_share = 0.40
    imbalance = abs(put_share - target_put_share)
    balance_multiplier = max(0.10, 1.0 - (imbalance * 1.5))
    return round(base_score * balance_multiplier, 6)


def _leg(leg_id: str, action: str, quote: OptionChainQuote) -> OptionLegQuote:
    return OptionLegQuote(
        leg_id=leg_id,
        action=action,
        right=quote.right,
        strike=quote.strike,
        expiry=quote.expiry,
        quantity=1,
        option_symbol=quote.option_symbol,
        bid=quote.bid,
        ask=quote.ask,
        mid=quote.mid,
        delta=quote.delta,
    )


def diagnose_iron_corridor_candidate_failure(
    *,
    plan: IndexIronCorridorPlan,
    chain: list[OptionChainQuote],
    snapshot_time: datetime,
    policy: IndexCorridorPolicy | None = None,
) -> dict[str, Any]:
    """Summarize why a corridor candidate could not be built from the live chain."""
    cfg = policy or IndexCorridorPolicy(
        execution_symbol=plan.execution_symbol,
        target_dte_days=max((plan.expiry - snapshot_time.date()).days, 0),
        same_day_only=(plan.expiry == snapshot_time.date()),
        wing_width_points=plan.wing_width_points,
        min_credit=plan.target_credit_floor,
    )

    try:
        expiry = _resolve_target_expiry(chain, snapshot_time=snapshot_time, policy=cfg)
    except ValueError as exc:
        return {
            "reason": str(exc),
            "expiry": None,
            "eligible_quotes": 0,
            "put_candidates": 0,
            "call_candidates": 0,
            "combos_considered": 0,
            "combos_above_credit_floor": 0,
            "best_credit": None,
            "credit_floor": plan.target_credit_floor,
        }

    eligible = _valid_quotes(chain, expiry=expiry)
    put_candidates = sorted(
        [quote for quote in eligible if quote.right == "PUT" and quote.strike <= plan.lower_bound],
        key=lambda quote: quote.strike,
        reverse=True,
    )
    call_candidates = sorted(
        [quote for quote in eligible if quote.right == "CALL" and quote.strike >= plan.upper_bound],
        key=lambda quote: quote.strike,
    )
    if not put_candidates or not call_candidates:
        return {
            "reason": "no short strikes available outside projected corridor bounds",
            "expiry": expiry.isoformat(),
            "eligible_quotes": len(eligible),
            "put_candidates": len(put_candidates),
            "call_candidates": len(call_candidates),
            "combos_considered": 0,
            "combos_above_credit_floor": 0,
            "best_credit": None,
            "credit_floor": plan.target_credit_floor,
        }

    combos_considered = 0
    combos_above_credit_floor = 0
    combos_meeting_balance_rule = 0
    no_long_put_paths = 0
    no_long_call_paths = 0
    short_buffer_rejections = 0
    best_combo: dict[str, float] | None = None

    diag_min_buffer = max(float(cfg.min_short_strike_buffer_points or 0.0), 0.0)
    for short_put in put_candidates:
        if diag_min_buffer > 0.0 and (plan.price - short_put.strike) < diag_min_buffer:
            short_buffer_rejections += len(call_candidates)
            continue
        long_put = _pick_long_put(
            eligible, short_strike=short_put.strike, width_points=cfg.wing_width_points
        )
        if long_put is None:
            no_long_put_paths += len(call_candidates)
            continue
        for short_call in call_candidates:
            if diag_min_buffer > 0.0 and (short_call.strike - plan.price) < diag_min_buffer:
                short_buffer_rejections += 1
                continue
            long_call = _pick_long_call(
                eligible,
                short_strike=short_call.strike,
                width_points=cfg.wing_width_points,
            )
            if long_call is None:
                no_long_call_paths += 1
                continue
            combos_considered += 1
            put_credit = _spread_credit(short_put, long_put)
            call_credit = _spread_credit(short_call, long_call)
            credit = round(put_credit + call_credit, 4)
            if best_combo is None or credit > best_combo["credit"]:
                best_combo = {
                    "credit": credit,
                    "put_credit": put_credit,
                    "call_credit": call_credit,
                    "short_put": short_put.strike,
                    "long_put": long_put.strike,
                    "short_call": short_call.strike,
                    "long_call": long_call.strike,
                }
            if credit >= plan.target_credit_floor:
                combos_above_credit_floor += 1
                if _neutral_credit_balance_ok(
                    directional_bias=plan.directional_bias,
                    put_credit=put_credit,
                    call_credit=call_credit,
                    policy=cfg,
                ):
                    combos_meeting_balance_rule += 1

    if combos_considered == 0:
        if short_buffer_rejections > 0 and no_long_put_paths == 0 and no_long_call_paths == 0:
            reason = "all short strikes within minimum spot buffer"
        elif no_long_put_paths > 0 and no_long_call_paths == 0:
            reason = "no long put wing available at required width"
        elif no_long_call_paths > 0 and no_long_put_paths == 0:
            reason = "no long call wing available at required width"
        else:
            reason = "no wings available at required width"
    elif combos_above_credit_floor == 0:
        reason = "all candidate corridors below credit floor"
    elif combos_meeting_balance_rule == 0 and plan.directional_bias == "neutral":
        reason = "all neutral candidate corridors too one-sided"
    else:
        reason = "candidate unavailable for an unspecified builder constraint"

    return {
        "reason": reason,
        "expiry": expiry.isoformat(),
        "eligible_quotes": len(eligible),
        "put_candidates": len(put_candidates),
        "call_candidates": len(call_candidates),
        "combos_considered": combos_considered,
        "combos_above_credit_floor": combos_above_credit_floor,
        "combos_meeting_balance_rule": combos_meeting_balance_rule,
        "best_credit": best_combo["credit"] if best_combo is not None else None,
        "best_combo": best_combo,
        "credit_floor": plan.target_credit_floor,
        "wing_width_points": cfg.wing_width_points,
        "min_neutral_side_credit_share": cfg.min_neutral_side_credit_share,
        "no_long_put_paths": no_long_put_paths,
        "no_long_call_paths": no_long_call_paths,
        "short_buffer_rejections": short_buffer_rejections,
        "min_short_strike_buffer_points": diag_min_buffer,
    }


def build_iron_corridor_candidate(
    *,
    plan: IndexIronCorridorPlan,
    chain: list[OptionChainQuote],
    snapshot_time: datetime,
    session_phase: SessionPhase = SessionPhase.PRIMARY_ENTRY_WINDOW,
    policy: IndexCorridorPolicy | None = None,
    reason_codes: list[str] | None = None,
) -> StrategyCandidate:
    cfg = policy or IndexCorridorPolicy(
        execution_symbol=plan.execution_symbol,
        target_dte_days=max((plan.expiry - snapshot_time.date()).days, 0),
        same_day_only=(plan.expiry == snapshot_time.date()),
        wing_width_points=plan.wing_width_points,
        min_credit=plan.target_credit_floor,
    )
    expiries = {quote.expiry for quote in chain}
    expiry = (
        plan.expiry
        if plan.expiry in expiries
        else _resolve_target_expiry(chain, snapshot_time=snapshot_time, policy=cfg)
    )
    eligible = _valid_quotes(chain, expiry=expiry)
    if not eligible:
        raise ValueError("no tradable quotes available for iron corridor build")

    put_candidates = sorted(
        [quote for quote in eligible if quote.right == "PUT" and quote.strike <= plan.lower_bound],
        key=lambda quote: quote.strike,
        reverse=True,
    )
    call_candidates = sorted(
        [quote for quote in eligible if quote.right == "CALL" and quote.strike >= plan.upper_bound],
        key=lambda quote: quote.strike,
    )
    if not put_candidates or not call_candidates:
        raise ValueError("no short strikes available outside projected corridor bounds")

    best_candidate: StrategyCandidate | None = None
    best_score: float | None = None

    min_buffer = max(float(cfg.min_short_strike_buffer_points or 0.0), 0.0)
    for short_put in put_candidates:
        if min_buffer > 0.0 and (plan.price - short_put.strike) < min_buffer:
            continue
        long_put = _pick_long_put(
            eligible, short_strike=short_put.strike, width_points=cfg.wing_width_points
        )
        if long_put is None:
            continue
        for short_call in call_candidates:
            if min_buffer > 0.0 and (short_call.strike - plan.price) < min_buffer:
                continue
            long_call = _pick_long_call(
                eligible,
                short_strike=short_call.strike,
                width_points=cfg.wing_width_points,
            )
            if long_call is None:
                continue
            put_credit = _spread_credit(short_put, long_put)
            call_credit = _spread_credit(short_call, long_call)
            entry_credit = round(put_credit + call_credit, 4)
            if entry_credit < plan.target_credit_floor:
                continue
            if not _neutral_credit_balance_ok(
                directional_bias=plan.directional_bias,
                put_credit=put_credit,
                call_credit=call_credit,
                policy=cfg,
            ):
                continue

            put_width = short_put.strike - long_put.strike
            call_width = long_call.strike - short_call.strike
            width = round(max(put_width, call_width), 2)
            max_loss = round((width * 100.0) - (entry_credit * 100.0), 2)
            if max_loss <= 0:
                continue

            trade_suffix = snapshot_time.strftime("%Y%m%d_%H%M%S")
            reason_list = list(reason_codes or [])
            reason_list.extend(
                [
                    f"corridor_bias_{plan.directional_bias}",
                    f"gamma_{plan.gamma_regime}",
                    f"range_{plan.lower_bound:.2f}_{plan.upper_bound:.2f}",
                    "short_strikes_outside_projected_range",
                ]
            )
            score = _corridor_score(
                entry_credit=entry_credit,
                width=width,
                confidence=plan.confidence,
                put_credit=put_credit,
                call_credit=call_credit,
                directional_bias=plan.directional_bias,
            )
            candidate = StrategyCandidate(
                candidate_id=f"index_reaction_{trade_suffix}_corridor_candidate",
                trade_id=f"index_reaction_{trade_suffix}_corridor",
                strategy=StrategyType.IRON_CONDOR_0DTE,
                symbol=plan.execution_symbol,
                snapshot_time=snapshot_time,
                session_phase=session_phase,
                legs=[
                    _leg("short_put", "SELL", short_put),
                    _leg("long_put", "BUY", long_put),
                    _leg("short_call", "SELL", short_call),
                    _leg("long_call", "BUY", long_call),
                ],
                entry_net_credit=entry_credit,
                width_points=width,
                max_loss=max_loss,
                reason_codes=reason_list,
                score=score,
            )
            if best_score is None or score > best_score:
                best_candidate = candidate
                best_score = score

    if best_candidate is not None:
        return best_candidate

    if plan.directional_bias == "neutral":
        raise ValueError("no balanced neutral iron corridor found outside projected range")
    raise ValueError("no tradable iron corridor found outside projected range")
