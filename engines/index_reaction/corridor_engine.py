from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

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
    confidence = round(
        min(
            0.98,
            0.20
            + (min(float(positioning.confidence or 0.0), 1.0) * 0.45)
            + (zone_strength * 0.20)
            + (gamma_confidence * 0.15)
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

    for short_put in put_candidates:
        long_put = _pick_long_put(
            eligible, short_strike=short_put.strike, width_points=cfg.wing_width_points
        )
        if long_put is None:
            continue
        for short_call in call_candidates:
            long_call = _pick_long_call(
                eligible,
                short_strike=short_call.strike,
                width_points=cfg.wing_width_points,
            )
            if long_call is None:
                continue
            entry_credit = _entry_credit(short_put, long_put, short_call, long_call)
            if entry_credit < plan.target_credit_floor:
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
            score = round((entry_credit / width) * max(plan.confidence, 0.25), 6)
            return StrategyCandidate(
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

    raise ValueError("no tradable iron corridor found outside projected range")
