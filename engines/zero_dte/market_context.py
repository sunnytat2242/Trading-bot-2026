from __future__ import annotations

from engines.zero_dte.models import DayType, IntradayBar, MarketContext, MarketSnapshot, StrategyType


class ZeroDTEMarketContextEngine:
    """Classify a narrow intraday context for the MVP 0DTE engine."""

    def classify(self, snapshot: MarketSnapshot, bars: list[IntradayBar]) -> MarketContext:
        reason_codes: list[str] = []

        if snapshot.stale:
            return MarketContext(
                day_type=DayType.NO_TRADE,
                confidence=1.0,
                recommended_strategies=[],
                risk_mode="halted",
                reason_codes=["stale_snapshot"],
            )

        if snapshot.event_day:
            return MarketContext(
                day_type=DayType.HIGH_EVENT_RISK,
                confidence=1.0,
                recommended_strategies=[],
                risk_mode="restricted",
                reason_codes=["event_day_lockout"],
            )

        if snapshot.vwap is None or len(bars) < 3:
            return MarketContext(
                day_type=DayType.NO_TRADE,
                confidence=0.0,
                recommended_strategies=[],
                risk_mode="unknown",
                reason_codes=["insufficient_intraday_context"],
            )

        recent = bars[-3:]
        recent_trend_pct = (recent[-1].close - recent[0].close) / max(snapshot.price, 1e-9)
        price_vs_vwap_pct = (snapshot.price - snapshot.vwap) / max(snapshot.vwap, 1e-9)
        opening_range_pct = (snapshot.high - snapshot.low) / max(snapshot.open, 1e-9)

        if opening_range_pct >= 0.012:
            return MarketContext(
                day_type=DayType.HIGH_EVENT_RISK,
                confidence=0.8,
                recommended_strategies=[],
                risk_mode="restricted",
                reason_codes=["opening_range_too_wide"],
            )

        if abs(price_vs_vwap_pct) <= 0.0015 and abs(recent_trend_pct) <= 0.0015:
            reason_codes.extend(["price_near_vwap", "opening_balance_holding"])
            return MarketContext(
                day_type=DayType.NEUTRAL_BALANCED,
                confidence=0.72,
                recommended_strategies=[StrategyType.IRON_CONDOR_0DTE],
                risk_mode="normal",
                reason_codes=reason_codes,
            )

        if price_vs_vwap_pct >= 0.001 and recent_trend_pct > 0:
            reason_codes.extend(["above_vwap", "recent_bullish_drive"])
            return MarketContext(
                day_type=DayType.DIRECTIONAL_BULLISH,
                confidence=0.7,
                recommended_strategies=[StrategyType.PUT_CREDIT_SPREAD_0DTE],
                risk_mode="directional",
                reason_codes=reason_codes,
            )

        if price_vs_vwap_pct <= -0.001 and recent_trend_pct < 0:
            reason_codes.extend(["below_vwap", "recent_bearish_drive"])
            return MarketContext(
                day_type=DayType.DIRECTIONAL_BEARISH,
                confidence=0.7,
                recommended_strategies=[StrategyType.CALL_CREDIT_SPREAD_0DTE],
                risk_mode="directional",
                reason_codes=reason_codes,
            )

        return MarketContext(
            day_type=DayType.NEUTRAL_BALANCED,
            confidence=0.55,
            recommended_strategies=[StrategyType.IRON_CONDOR_0DTE],
            risk_mode="normal",
            reason_codes=["mixed_intraday_signals"],
        )


zero_dte_market_context_engine = ZeroDTEMarketContextEngine()
