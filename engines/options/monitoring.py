from __future__ import annotations

from datetime import datetime

from .models import MonitoredPosition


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
    ) -> MonitoredPosition:
        pnl_pct = 0.0
        if entry_price > 0:
            pnl_pct = (current_price / entry_price) - 1.0
        mid = current_price if current_price > 0 else (bid + ask) / 2
        spread_pct = ((ask - bid) / mid) if mid > 0 and ask >= bid else float("inf")
        dte = (expiry - quote_time.date()).days
        holding_days = 0
        if entry_time is not None:
            holding_days = max(0, (quote_time.date() - entry_time.date()).days)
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
        )
