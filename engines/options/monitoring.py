from __future__ import annotations

from datetime import date, datetime, timedelta

from core.clock import market_clock

from .models import MonitoredPosition


def _business_days_held(entry_date: date, current_date: date) -> int:
    """Count NYSE trading days held in the half-open interval (entry_date, current_date].

    Strategy-audit H6 (2026-04-28): pre-fix this counted weekdays only, which
    over-counted whenever a US market holiday fell inside the holding window.
    The 10d / 14d time_stop_days policy values are tuned against the NYSE
    trading calendar (`scripts/quick_optimize.py` iterates trading bars), so
    using a weekday-only count meant the live time stop fired up to ~10%
    earlier than the optimisation values implied around major-holiday weeks
    (Thanksgiving, Christmas, July 4).

    Now delegates to `core.clock.market_clock.trading_days_between(start, end)`
    which is half-open [start, end). To preserve the original semantic of
    "trading days strictly after entry_date, up to and including current_date",
    we shift both bounds by one day so the call covers
    [entry_date + 1, current_date + 1) == (entry_date, current_date].

    Returns 0 when current_date <= entry_date (same-day or backwards-clock).
    """
    if current_date <= entry_date:
        return 0

    return market_clock.trading_days_between(
        entry_date + timedelta(days=1),
        current_date + timedelta(days=1),
    )


class MonitoringEngine:
    def build_snapshot(
        self,
        *,
        trade_id: int,
        ticker: str,
        option_type,
        expiry,
        strike: float,
        contracts: int,
        entry_price: float,
        current_price: float,
        underlying_price: float,
        quote_time: datetime,
        bid: float,
        ask: float,
        trend_reversal: bool = False,
        is_reversal_trade: bool = False,
        entry_time: datetime | None = None,
        thesis_failure_reason: str | None = None,
        is_credit_spread: bool = False,
        net_credit_received: float = 0.0,
        long_strike: float | None = None,
    ) -> MonitoredPosition:
        pnl_pct = 0.0
        if is_credit_spread:
            # For credit spreads, entry_price = net credit, current_price = net spread mark.
            # Profit when the spread decays (current_price falls below entry_price).
            if entry_price > 0:
                pnl_pct = (entry_price - current_price) / entry_price
        elif entry_price > 0:
            pnl_pct = (current_price / entry_price) - 1.0
        mid = current_price if current_price > 0 else (bid + ask) / 2
        spread_pct = ((ask - bid) / mid) if mid > 0 and ask >= bid else float("inf")
        dte = (expiry - quote_time.date()).days
        holding_days = 0
        if entry_time is not None:
            holding_days = _business_days_held(entry_time.date(), quote_time.date())
        return MonitoredPosition(
            trade_id=trade_id,
            ticker=ticker,
            option_type=option_type,
            expiry=expiry,
            strike=strike,
            contracts=contracts,
            entry_price=entry_price,
            current_price=current_price,
            underlying_price=underlying_price,
            quote_time=quote_time,
            unrealized_pnl_pct=pnl_pct,
            dte=dte,
            spread_pct=spread_pct,
            trend_reversal=trend_reversal,
            is_reversal_trade=is_reversal_trade,
            holding_days=holding_days,
            thesis_failure_reason=thesis_failure_reason,
            is_credit_spread=is_credit_spread,
            net_credit_received=net_credit_received,
            long_strike=long_strike,
        )
