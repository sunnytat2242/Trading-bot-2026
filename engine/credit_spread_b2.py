from __future__ import annotations

from dataclasses import dataclass
from math import inf

from config.settings import settings
from core.models import OptionQuote, OptionType, Signal

SELECTOR_VERSION = "b2_v1"


@dataclass(frozen=True, slots=True)
class CreditSpreadEnvironmentDecision:
    passed: bool
    status: str
    reason_codes: tuple[str, ...]
    block_reason: str = ""


@dataclass(frozen=True, slots=True)
class CreditSpreadSelection:
    short_quote: OptionQuote
    long_quote: OptionQuote
    spread_width: float
    net_credit: float
    credit_to_width: float
    breakeven_buffer_pct: float
    expected_value: float
    candidates_considered: int
    score: float


def _net_credit(short_quote: OptionQuote, long_quote: OptionQuote) -> float:
    return float(short_quote.bid or 0.0) - float(long_quote.ask or 0.0)


def _expected_value(*, spread_width: float, net_credit: float, short_delta_abs: float) -> float:
    max_loss = max(spread_width - net_credit, 0.0)
    win_prob = max(0.0, 1.0 - short_delta_abs)
    loss_prob = min(max(short_delta_abs, 0.0), 1.0)
    return (win_prob * net_credit) - (loss_prob * max_loss)


def evaluate_credit_spread_environment(
    *,
    sig: Signal,
    snapshot_price: float,
    hv_20: float,
    representative_iv: float,
    days_to_earnings: int | None,
) -> CreditSpreadEnvironmentDecision:
    fingerprint = sig.fingerprint or {}
    reason_codes: list[str] = []
    expr_type = str(fingerprint.get("expression_type") or "").strip().lower()
    state = str(fingerprint.get("expression_state") or "").strip().lower()
    entry_lane = str(fingerprint.get("entry_lane") or "").strip().lower()
    setup_type = str(fingerprint.get("setup_type") or "").strip().lower()
    intraday_move_abs = abs(float(fingerprint.get("entry_intraday_chg", 0.0) or 0.0))

    if expr_type not in {"bull_put_spread", "bear_call_spread"}:
        reason_codes.append("not_credit_spread_expression")
    if state != "late_stable":
        reason_codes.append("spread_state_not_late_stable")
    if entry_lane == "early_sector_momentum":
        reason_codes.append("early_sector_lane_blocks_credit_spread")
    if setup_type == "impulse":
        reason_codes.append("spread_setup_type_impulse_blocked")
    if snapshot_price <= 0:
        reason_codes.append("snapshot_price_invalid")

    max_intraday = settings.trade_expression.credit_spread_max_stock_intraday_move_pct
    if max_intraday > 0 and intraday_move_abs > max_intraday:
        reason_codes.append("spread_intraday_velocity_too_high")

    iv_hv_ratio = (representative_iv / hv_20) if hv_20 > 0 and representative_iv > 0 else 0.0
    max_iv_hv = settings.trade_expression.credit_spread_max_iv_hv_ratio
    if max_iv_hv > 0 and iv_hv_ratio > max_iv_hv:
        reason_codes.append("spread_iv_hv_event_risk")

    min_days = settings.trade_expression.credit_spread_min_days_from_earnings
    if min_days > 0 and days_to_earnings is not None and 0 <= days_to_earnings <= min_days:
        reason_codes.append("spread_earnings_too_close")

    if reason_codes:
        return CreditSpreadEnvironmentDecision(
            passed=False,
            status="blocked",
            reason_codes=tuple(reason_codes),
            block_reason=", ".join(reason_codes),
        )
    return CreditSpreadEnvironmentDecision(
        passed=True,
        status="passed",
        reason_codes=("spread_environment_passed",),
    )


def _right_for_expression(expr_type: str) -> OptionType:
    return OptionType.PUT if expr_type == "bull_put_spread" else OptionType.CALL


def _is_otm_short(expr_type: str, strike: float, snapshot_price: float) -> bool:
    if expr_type == "bull_put_spread":
        return strike < snapshot_price
    return strike > snapshot_price


def _breakeven_buffer_pct(
    *, expr_type: str, snapshot_price: float, short_strike: float, net_credit: float
) -> float:
    if snapshot_price <= 0:
        return -inf
    if expr_type == "bull_put_spread":
        breakeven = short_strike - net_credit
        return (snapshot_price - breakeven) / snapshot_price
    breakeven = short_strike + net_credit
    return (breakeven - snapshot_price) / snapshot_price


def _candidate_score(
    *,
    short_delta_abs: float,
    credit_to_width: float,
    breakeven_buffer_pct: float,
    expected_value: float,
    short_quote: OptionQuote,
    long_quote: OptionQuote,
) -> float:
    delta_score = max(0.0, 1.0 - abs(short_delta_abs - 0.25) / 0.25) * 30.0
    credit_score = min(max(credit_to_width / 0.30, 0.0), 1.0) * 25.0
    buffer_score = min(max(breakeven_buffer_pct / 0.05, 0.0), 1.0) * 20.0
    ev_score = min(max((expected_value + 1.0) / 2.0, 0.0), 1.0) * 15.0
    liquidity_score = (
        min(short_quote.volume, 2000) / 2000.0 * 5.0 + min(long_quote.volume, 2000) / 2000.0 * 5.0
    )
    return delta_score + credit_score + buffer_score + ev_score + liquidity_score


def select_credit_spread_contracts(
    *,
    sig: Signal,
    snapshot_price: float,
    chain: list[OptionQuote],
    spread_width: float,
    hv_20: float = 0.0,
    days_to_earnings: int | None = None,
    min_credit_to_width: float = 0.10,
) -> CreditSpreadSelection | None:
    fingerprint = sig.fingerprint or {}
    sig.fingerprint = fingerprint
    expr_type = str(fingerprint.get("expression_type") or "").strip().lower()
    target_right = _right_for_expression(expr_type)
    representative_iv = max((float(quote.implied_vol or 0.0) for quote in chain), default=0.0)

    env = evaluate_credit_spread_environment(
        sig=sig,
        snapshot_price=snapshot_price,
        hv_20=hv_20,
        representative_iv=representative_iv,
        days_to_earnings=days_to_earnings,
    )
    fingerprint["spread_environment_status"] = env.status
    fingerprint["spread_environment_reason_codes"] = list(env.reason_codes)
    fingerprint["spread_environment_block_reason"] = env.block_reason
    if not env.passed:
        fingerprint["spread_short_leg_candidates_considered"] = 0
        fingerprint["spread_selector_version"] = SELECTOR_VERSION
        return None

    quotes = [
        quote
        for quote in chain
        if quote.option_type == target_right
        and quote.bid > 0
        and quote.ask > 0
        and _is_otm_short(expr_type, float(quote.strike), snapshot_price)
    ]
    by_strike = {float(quote.strike): quote for quote in quotes}
    best: CreditSpreadSelection | None = None
    candidates_considered = 0

    for short_quote in quotes:
        short_strike = float(short_quote.strike)
        short_delta_abs = abs(float(short_quote.delta or 0.0))
        candidates_considered += 1
        if short_delta_abs > settings.trade_expression.credit_spread_max_short_delta_abs:
            continue
        long_strike = (
            short_strike - spread_width
            if expr_type == "bull_put_spread"
            else short_strike + spread_width
        )
        long_quote = by_strike.get(float(long_strike))
        if long_quote is None:
            continue
        net_credit = _net_credit(short_quote, long_quote)
        if net_credit <= 0:
            continue
        actual_width = abs(short_strike - float(long_quote.strike))
        if actual_width <= 0:
            continue
        credit_to_width = net_credit / actual_width
        if credit_to_width < min_credit_to_width:
            continue
        buffer_pct = _breakeven_buffer_pct(
            expr_type=expr_type,
            snapshot_price=snapshot_price,
            short_strike=short_strike,
            net_credit=net_credit,
        )
        min_buffer_pct = settings.trade_expression.credit_spread_min_breakeven_buffer_pct
        if buffer_pct < min_buffer_pct:
            continue
        expected_value = _expected_value(
            spread_width=actual_width,
            net_credit=net_credit,
            short_delta_abs=short_delta_abs,
        )
        score = _candidate_score(
            short_delta_abs=short_delta_abs,
            credit_to_width=credit_to_width,
            breakeven_buffer_pct=buffer_pct,
            expected_value=expected_value,
            short_quote=short_quote,
            long_quote=long_quote,
        )
        selection = CreditSpreadSelection(
            short_quote=short_quote,
            long_quote=long_quote,
            spread_width=actual_width,
            net_credit=net_credit,
            credit_to_width=credit_to_width,
            breakeven_buffer_pct=buffer_pct,
            expected_value=expected_value,
            candidates_considered=candidates_considered,
            score=score,
        )
        if best is None or selection.score > best.score:
            best = selection

    fingerprint["spread_short_leg_candidates_considered"] = candidates_considered
    fingerprint["spread_selector_version"] = SELECTOR_VERSION
    if best is None:
        fingerprint["spread_selection_status"] = "no_suitable_spread"
        return None

    best = CreditSpreadSelection(
        short_quote=best.short_quote,
        long_quote=best.long_quote,
        spread_width=best.spread_width,
        net_credit=best.net_credit,
        credit_to_width=best.credit_to_width,
        breakeven_buffer_pct=best.breakeven_buffer_pct,
        expected_value=best.expected_value,
        candidates_considered=candidates_considered,
        score=best.score,
    )
    fingerprint["spread_selection_status"] = "selected"
    fingerprint["spread_selected_short_strike"] = float(best.short_quote.strike)
    fingerprint["spread_selected_short_delta"] = abs(float(best.short_quote.delta or 0.0))
    fingerprint["spread_selected_credit_to_width"] = best.credit_to_width
    fingerprint["spread_selected_breakeven_buffer_pct"] = best.breakeven_buffer_pct
    fingerprint["spread_selected_expected_value"] = best.expected_value
    return best
