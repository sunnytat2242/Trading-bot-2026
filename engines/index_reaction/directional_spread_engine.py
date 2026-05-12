"""Directional credit-spread engine for the index_reaction strategy.

Builds 2-leg `StrategyCandidate`s — `PUT_CREDIT_SPREAD_0DTE` (bull put spread)
or `CALL_CREDIT_SPREAD_0DTE` (bear call spread) — for use on high-conviction
directional mornings where a 4-leg iron corridor would dilute the thesis.

Wiring lives in `engines.index_reaction.runtime._preview_iron_corridor_candidate`:
when `settings.index_reaction.directional_spread_enabled` is True AND the
morning_market_bias artifact reports a high-conviction directional thesis,
the runtime builds a directional credit spread INSTEAD of an iron corridor.

The 2-leg structure reuses the corridor's leg-id naming (`short_put`/`long_put`
or `short_call`/`long_call`) so the existing monitor / fill / close pipeline
runs unchanged — strategy-type guards in `runtime.py` skip corridor-specific
post-construction checks (bias_guard, range_failure_exit) for these candidates.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

from engines.zero_dte.models import (
    OptionChainQuote,
    OptionLegQuote,
    SessionPhase,
    StrategyCandidate,
    StrategyType,
)


@dataclass(frozen=True, slots=True)
class IndexDirectionalSpreadPolicy:
    """Per-symbol policy for directional credit spreads.

    Mirrors `IndexCorridorPolicy` for the spread case. Width and minimum
    credit are independent from the corridor policy because spreads have
    a different risk/reward shape (one-sided exposure).
    """

    execution_symbol: str = "SPY"
    execution_price_multiplier: float = 1.0
    same_day_only: bool = True
    wing_width_points: float = 5.0
    min_credit: float = 0.25
    # Minimum credit-to-width ratio. Ensures the premium justifies the
    # max-loss exposure. 0.05 = need $0.25 on a $5-wide spread, aligning
    # with min_credit. At VIX ~17, 50bp OTM 0-DTE SPY puts yield $0.10-$0.20;
    # the ratio scales with width so SPX 50-pt spreads need $2.50 minimum.
    # Previous 0.15 (=$0.75 on $5) was unreachable in low-vol regimes —
    # every historical directional spread had $0.10-$0.17 credit.
    min_credit_width_ratio: float = 0.05
    # Distance from spot to the short strike, as a fraction of spot price.
    # 0.005 = 50bp OTM. The corridor builder uses absolute points; this uses
    # a percentage so the same default works on SPY (~720) and SPX (~7,200).
    short_strike_buffer_pct: float = 0.005
    # Maximum acceptable distance from spot to short strike, as a fraction.
    # Prevents picking far-OTM strikes that collect almost no premium.
    short_strike_max_distance_pct: float = 0.025


def _spread_credit(short_quote: OptionChainQuote, long_quote: OptionChainQuote) -> float:
    short_price = float(short_quote.bid + short_quote.ask) / 2.0
    long_price = float(long_quote.bid + long_quote.ask) / 2.0
    return round(max(short_price - long_price, 0.0), 4)


def _leg(leg_id: str, action: str, quote: OptionChainQuote) -> OptionLegQuote:
    return OptionLegQuote(
        leg_id=leg_id,
        action=action,
        option_symbol=quote.option_symbol,
        right=quote.right,
        strike=quote.strike,
        expiry=quote.expiry,
        bid=quote.bid,
        ask=quote.ask,
        mid=round((quote.bid + quote.ask) / 2.0, 4),
        delta=quote.delta,
    )


def _valid_quotes(chain: list[OptionChainQuote], *, expiry: date) -> list[OptionChainQuote]:
    out: list[OptionChainQuote] = []
    for quote in chain:
        if quote.expiry != expiry:
            continue
        if quote.bid is None or quote.ask is None:
            continue
        if float(quote.bid) <= 0.0 or float(quote.ask) <= 0.0:
            continue
        if float(quote.ask) < float(quote.bid):
            continue
        out.append(quote)
    return out


def _resolve_expiry(
    chain: list[OptionChainQuote],
    *,
    snapshot_time: datetime,
    same_day_only: bool,
) -> date:
    today = snapshot_time.date()
    expiries = sorted({quote.expiry for quote in chain})
    if not expiries:
        raise ValueError("no expiries available in option chain")
    if same_day_only:
        if today in expiries:
            return today
        raise ValueError(f"same-day expiry {today.isoformat()} not in chain")
    future = [e for e in expiries if e >= today]
    if not future:
        raise ValueError("no future expiries available in option chain")
    return future[0]


def build_bull_put_spread_candidate(
    *,
    symbol: str,
    spot_price: float,
    chain: list[OptionChainQuote],
    snapshot_time: datetime,
    policy: IndexDirectionalSpreadPolicy,
    session_phase: SessionPhase = SessionPhase.PRIMARY_ENTRY_WINDOW,
    reason_codes: list[str] | None = None,
) -> StrategyCandidate:
    """Build a bull-put credit spread: SELL short_put, BUY lower long_put.

    Selects the closest strike that satisfies:
        spot * (1 - max_distance_pct) <= short_put_strike <= spot * (1 - buffer_pct)
    Then BUYs the next strike below at width = wing_width_points.

    Profits if expiry close >= short_put_strike (full credit). Max loss is
    (width - net_credit) per contract, occurring if expiry close <= long_put_strike.
    """
    expiry = _resolve_expiry(chain, snapshot_time=snapshot_time, same_day_only=policy.same_day_only)
    eligible = _valid_quotes(chain, expiry=expiry)
    if not eligible:
        raise ValueError("no tradable quotes available for bull_put_spread")

    upper_short_bound = spot_price * (1.0 - float(policy.short_strike_buffer_pct))
    lower_short_bound = spot_price * (1.0 - float(policy.short_strike_max_distance_pct))

    # Short-put candidates: PUTs with strike below spot but within the buffer/max bands.
    short_candidates = sorted(
        [
            q
            for q in eligible
            if q.right == "PUT" and lower_short_bound <= q.strike <= upper_short_bound
        ],
        key=lambda q: q.strike,
        reverse=True,  # closest to spot first (highest premium)
    )
    if not short_candidates:
        raise ValueError("no short_put strikes within buffer/max distance bands")

    best: StrategyCandidate | None = None
    best_score: float | None = None
    width = float(policy.wing_width_points)

    for short_put in short_candidates:
        long_put_strike_target = short_put.strike - width
        long_put_candidates = sorted(
            [
                q
                for q in eligible
                if q.right == "PUT" and q.strike <= short_put.strike - width + 0.01
            ],
            key=lambda q: q.strike,
            reverse=True,
        )
        if not long_put_candidates:
            continue
        # Pick the long_put whose strike is *closest* to the target width — protects
        # against gaps in the strike grid (e.g., $5 strikes vs $1 strikes).
        long_put = min(
            long_put_candidates,
            key=lambda q: abs(q.strike - long_put_strike_target),
        )
        actual_width = round(short_put.strike - long_put.strike, 2)
        if actual_width <= 0:
            continue

        credit = _spread_credit(short_put, long_put)
        if credit < float(policy.min_credit):
            continue

        # Credit-to-width ratio gate: reject structurally bad risk/reward.
        # E.g. $0.11 on a $5 spread = 2.2% — risking $489 for $11. At 15%
        # floor, need at least $0.75 on $5 width.
        credit_width_ratio = credit / max(actual_width, 0.01)
        if credit_width_ratio < float(policy.min_credit_width_ratio):
            continue

        max_loss = round((actual_width * 100.0) - (credit * 100.0), 2)
        if max_loss <= 0:
            continue

        # Score: prefer higher credit, with a small penalty for very wide actual_width
        # (which inflates max_loss without proportionally raising credit on
        # gappy strike grids).
        score = round(credit / max(actual_width, 0.01), 4)

        trade_suffix = snapshot_time.strftime("%Y%m%d_%H%M%S")
        reason_list = list(reason_codes or [])
        reason_list.extend(
            [
                "directional_spread_bull_put",
                f"short_strike_distance_pct={(spot_price - short_put.strike) / spot_price:.4f}",
                f"width={actual_width:.2f}",
            ]
        )
        candidate = StrategyCandidate(
            candidate_id=f"index_reaction_{trade_suffix}_bull_put_candidate",
            trade_id=f"index_reaction_{trade_suffix}_bull_put",
            strategy=StrategyType.PUT_CREDIT_SPREAD_0DTE,
            symbol=symbol,
            snapshot_time=snapshot_time,
            session_phase=session_phase,
            legs=[
                _leg("short_put", "SELL", short_put),
                _leg("long_put", "BUY", long_put),
            ],
            entry_net_credit=credit,
            width_points=actual_width,
            max_loss=max_loss,
            reason_codes=reason_list,
            score=score,
        )
        if best_score is None or score > best_score:
            best = candidate
            best_score = score

    if best is None:
        raise ValueError("no tradable bull_put_spread found in eligible strike band")
    return best


def build_bear_call_spread_candidate(
    *,
    symbol: str,
    spot_price: float,
    chain: list[OptionChainQuote],
    snapshot_time: datetime,
    policy: IndexDirectionalSpreadPolicy,
    session_phase: SessionPhase = SessionPhase.PRIMARY_ENTRY_WINDOW,
    reason_codes: list[str] | None = None,
) -> StrategyCandidate:
    """Build a bear-call credit spread: SELL short_call, BUY higher long_call.

    Mirror of `build_bull_put_spread_candidate` for the bearish side. Profits
    if expiry close <= short_call_strike. Max loss = (width - net_credit) at
    expiry close >= long_call_strike.
    """
    expiry = _resolve_expiry(chain, snapshot_time=snapshot_time, same_day_only=policy.same_day_only)
    eligible = _valid_quotes(chain, expiry=expiry)
    if not eligible:
        raise ValueError("no tradable quotes available for bear_call_spread")

    lower_short_bound = spot_price * (1.0 + float(policy.short_strike_buffer_pct))
    upper_short_bound = spot_price * (1.0 + float(policy.short_strike_max_distance_pct))

    short_candidates = sorted(
        [
            q
            for q in eligible
            if q.right == "CALL" and lower_short_bound <= q.strike <= upper_short_bound
        ],
        key=lambda q: q.strike,  # closest to spot first
    )
    if not short_candidates:
        raise ValueError("no short_call strikes within buffer/max distance bands")

    best: StrategyCandidate | None = None
    best_score: float | None = None
    width = float(policy.wing_width_points)

    for short_call in short_candidates:
        long_call_strike_target = short_call.strike + width
        long_call_candidates = sorted(
            [
                q
                for q in eligible
                if q.right == "CALL" and q.strike >= short_call.strike + width - 0.01
            ],
            key=lambda q: q.strike,
        )
        if not long_call_candidates:
            continue
        long_call = min(
            long_call_candidates,
            key=lambda q: abs(q.strike - long_call_strike_target),
        )
        actual_width = round(long_call.strike - short_call.strike, 2)
        if actual_width <= 0:
            continue

        credit = _spread_credit(short_call, long_call)
        if credit < float(policy.min_credit):
            continue

        credit_width_ratio = credit / max(actual_width, 0.01)
        if credit_width_ratio < float(policy.min_credit_width_ratio):
            continue

        max_loss = round((actual_width * 100.0) - (credit * 100.0), 2)
        if max_loss <= 0:
            continue

        score = round(credit / max(actual_width, 0.01), 4)

        trade_suffix = snapshot_time.strftime("%Y%m%d_%H%M%S")
        reason_list = list(reason_codes or [])
        reason_list.extend(
            [
                "directional_spread_bear_call",
                f"short_strike_distance_pct={(short_call.strike - spot_price) / spot_price:.4f}",
                f"width={actual_width:.2f}",
            ]
        )
        candidate = StrategyCandidate(
            candidate_id=f"index_reaction_{trade_suffix}_bear_call_candidate",
            trade_id=f"index_reaction_{trade_suffix}_bear_call",
            strategy=StrategyType.CALL_CREDIT_SPREAD_0DTE,
            symbol=symbol,
            snapshot_time=snapshot_time,
            session_phase=session_phase,
            legs=[
                _leg("short_call", "SELL", short_call),
                _leg("long_call", "BUY", long_call),
            ],
            entry_net_credit=credit,
            width_points=actual_width,
            max_loss=max_loss,
            reason_codes=reason_list,
            score=score,
        )
        if best_score is None or score > best_score:
            best = candidate
            best_score = score

    if best is None:
        raise ValueError("no tradable bear_call_spread found in eligible strike band")
    return best


def is_directional_spread_strategy(strategy: StrategyType | str | None) -> bool:
    """True if the strategy is a 2-leg directional credit spread.

    Used by `runtime.py` to skip corridor-specific post-construction checks
    (bias_guard, range_failure_exit, neutral side-credit balance) for
    directional spreads.
    """
    if strategy is None:
        return False
    if isinstance(strategy, str):
        try:
            strategy = StrategyType(strategy)
        except ValueError:
            return False
    return strategy in {
        StrategyType.PUT_CREDIT_SPREAD_0DTE,
        StrategyType.CALL_CREDIT_SPREAD_0DTE,
    }
