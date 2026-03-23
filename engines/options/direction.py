from __future__ import annotations

from datetime import datetime, timedelta, timezone

from data.brokers.base import BrokerBar, BrokerBase

from .models import DirectionDecision, MarketBias


class DirectionEngine:
    def __init__(self, broker: BrokerBase) -> None:
        self._broker = broker

    async def assess(self) -> DirectionDecision:
        end = datetime.now(timezone.utc)
        start = end - timedelta(days=45)
        spy_bars, qqq_bars = await self._load_market_bars(start=start, end=end)

        bullish_score = 0
        bearish_score = 0
        reasons: list[str] = []

        for symbol, bars in (("SPY", spy_bars), ("QQQ", qqq_bars)):
            if len(bars) < 21:
                reasons.append(f"{symbol} has insufficient history")
                continue

            closes = [float(bar.close) for bar in bars]
            last = closes[-1]
            sma_20 = sum(closes[-20:]) / 20
            sma_5 = sum(closes[-5:]) / 5
            five_day_return = (last / closes[-6]) - 1 if closes[-6] > 0 else 0.0

            if last > sma_20:
                bullish_score += 1
                reasons.append(f"{symbol} above 20-day trend")
            else:
                bearish_score += 1
                reasons.append(f"{symbol} below 20-day trend")

            if sma_5 > sma_20:
                bullish_score += 1
                reasons.append(f"{symbol} short-term momentum is up")
            else:
                bearish_score += 1
                reasons.append(f"{symbol} short-term momentum is down")

            if five_day_return > 0.01:
                bullish_score += 1
                reasons.append(f"{symbol} gained over the last week")
            elif five_day_return < -0.01:
                bearish_score += 1
                reasons.append(f"{symbol} lost over the last week")

        if bullish_score >= bearish_score + 2:
            return DirectionDecision(
                bias=MarketBias.BULLISH,
                confidence=min(1.0, bullish_score / 6.0),
                reasons=reasons,
            )
        if bearish_score >= bullish_score + 2:
            return DirectionDecision(
                bias=MarketBias.BEARISH,
                confidence=min(1.0, bearish_score / 6.0),
                reasons=reasons,
            )
        return DirectionDecision(
            bias=MarketBias.NEUTRAL,
            confidence=0.5,
            reasons=reasons or ["Market internals are mixed"],
        )

    async def _load_market_bars(
        self,
        *,
        start: datetime,
        end: datetime,
    ) -> tuple[list[BrokerBar], list[BrokerBar]]:
        spy = await self._broker.get_bars("SPY", "1Day", start, end, limit=60)
        qqq = await self._broker.get_bars("QQQ", "1Day", start, end, limit=60)
        return spy, qqq
