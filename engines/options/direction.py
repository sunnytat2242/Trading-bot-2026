from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from data.brokers.base import BrokerBar, BrokerBase, BrokerSnapshot

from .models import DirectionDecision, MarketBias, ReversalInfo


class DirectionEngine:
    def __init__(self, broker: BrokerBase) -> None:
        self._broker = broker

    async def assess(self) -> DirectionDecision:
        end = datetime.now(timezone.utc)
        start = end - timedelta(days=45)
        spy_bars, qqq_bars = await self._load_market_bars(start=start, end=end)
        snapshots = await self._load_market_snapshots(["SPY", "QQQ"])

        bullish_score = 0
        bearish_score = 0
        intraday_bullish_total = 0
        intraday_bearish_total = 0
        reasons: list[str] = []
        max_score = 0.0

        for symbol, bars in (("SPY", spy_bars), ("QQQ", qqq_bars)):
            if len(bars) < 21:
                reasons.append(f"{symbol} has insufficient history")
                continue

            daily_bullish, daily_bearish, daily_reasons = self._score_daily_trend(symbol, bars)
            intraday_bullish, intraday_bearish, intraday_reasons = self._score_intraday_tape(
                symbol,
                snapshots.get(symbol),
            )

            bullish_score += daily_bullish + intraday_bullish
            bearish_score += daily_bearish + intraday_bearish
            intraday_bullish_total += intraday_bullish
            intraday_bearish_total += intraday_bearish
            reasons.extend(daily_reasons)
            reasons.extend(intraday_reasons)
            max_score += 7.0

        if bullish_score >= bearish_score + 2:
            structural = MarketBias.BULLISH
            structural_confidence = min(1.0, bullish_score / max(max_score, 1.0))
            # Intraday conflict: structural BULLISH but tape is net bearish today.
            # Surface the conflict in the decision object; the policy layer blocks entry.
            if intraday_bearish_total > intraday_bullish_total:
                reasons.append(
                    "BULLISH structural signal conflicts with net-bearish intraday tape"
                )
                reversal = self._assess_reversal(
                    structural=structural,
                    spy_bars=spy_bars,
                    qqq_bars=qqq_bars,
                    spy_snapshot=snapshots.get("SPY"),
                    qqq_snapshot=snapshots.get("QQQ"),
                )
                if reversal is not None:
                    reasons.append(
                        f"Reversal (fade) detected: strength={reversal.strength:.2f} "
                        f"signals={reversal.signals}"
                    )
                    return DirectionDecision(
                        bias=MarketBias.BEARISH,
                        confidence=reversal.strength,
                        reasons=reasons,
                        intraday_conflict=True,
                        structural_bias=structural,
                        reversal_info=reversal,
                    )
                return DirectionDecision(
                    bias=MarketBias.NEUTRAL,
                    confidence=0.5,
                    reasons=reasons,
                    intraday_conflict=True,
                    structural_bias=structural,
                )
            return DirectionDecision(
                bias=structural,
                confidence=structural_confidence,
                reasons=reasons,
                intraday_conflict=False,
                structural_bias=structural,
            )
        if bearish_score >= bullish_score + 2:
            structural = MarketBias.BEARISH
            structural_confidence = min(1.0, bearish_score / max(max_score, 1.0))
            # Intraday conflict: structural BEARISH but tape is net bullish today.
            # Surface the conflict; policy layer blocks PUT entries on green tape days.
            if intraday_bullish_total > intraday_bearish_total:
                reasons.append(
                    "BEARISH structural signal conflicts with net-bullish intraday tape"
                )
                reversal = self._assess_reversal(
                    structural=structural,
                    spy_bars=spy_bars,
                    qqq_bars=qqq_bars,
                    spy_snapshot=snapshots.get("SPY"),
                    qqq_snapshot=snapshots.get("QQQ"),
                )
                if reversal is not None:
                    reasons.append(
                        f"Reversal (bounce) detected: strength={reversal.strength:.2f} "
                        f"signals={reversal.signals}"
                    )
                    return DirectionDecision(
                        bias=MarketBias.BULLISH,
                        confidence=reversal.strength,
                        reasons=reasons,
                        intraday_conflict=True,
                        structural_bias=structural,
                        reversal_info=reversal,
                    )
                return DirectionDecision(
                    bias=MarketBias.NEUTRAL,
                    confidence=0.5,
                    reasons=reasons,
                    intraday_conflict=True,
                    structural_bias=structural,
                )
            return DirectionDecision(
                bias=structural,
                confidence=structural_confidence,
                reasons=reasons,
                intraday_conflict=False,
                structural_bias=structural,
            )
        return DirectionDecision(
            bias=MarketBias.NEUTRAL,
            confidence=0.5,
            reasons=reasons or ["Market internals are mixed"],
            intraday_conflict=False,
            structural_bias=MarketBias.NEUTRAL,
        )

    def _score_daily_trend(
        self,
        symbol: str,
        bars: list[BrokerBar],
    ) -> tuple[int, int, list[str]]:
        bullish_score = 0
        bearish_score = 0
        reasons: list[str] = []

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

        return bullish_score, bearish_score, reasons

    def _score_intraday_tape(
        self,
        symbol: str,
        snapshot: BrokerSnapshot | None,
    ) -> tuple[int, int, list[str]]:
        bullish_score = 0
        bearish_score = 0
        reasons: list[str] = []

        if snapshot is None:
            reasons.append(f"{symbol} intraday snapshot unavailable")
            return bullish_score, bearish_score, reasons

        last = float(snapshot.last or 0.0)
        prev_close = float(snapshot.prev_close or 0.0)
        day_open = float(snapshot.day_open or 0.0)
        day_high = float(snapshot.day_high or 0.0)
        day_low = float(snapshot.day_low or 0.0)

        if prev_close > 0:
            intraday_change = (last / prev_close) - 1.0
            if intraday_change >= 0.005:
                bullish_score += 2
                reasons.append(f"{symbol} is up {intraday_change:.1%} intraday versus prior close")
            elif intraday_change <= -0.005:
                bearish_score += 2
                reasons.append(f"{symbol} is down {abs(intraday_change):.1%} intraday versus prior close")

        if day_open > 0:
            open_change = (last / day_open) - 1.0
            if open_change >= 0.003:
                bullish_score += 1
                reasons.append(f"{symbol} is trading above today's open")
            elif open_change <= -0.003:
                bearish_score += 1
                reasons.append(f"{symbol} is trading below today's open")

        if day_high > day_low:
            range_location = (last - day_low) / (day_high - day_low)
            if range_location >= 0.75:
                bullish_score += 1
                reasons.append(f"{symbol} is pressing intraday highs")
            elif range_location <= 0.25:
                bearish_score += 1
                reasons.append(f"{symbol} is pressing intraday lows")

        return bullish_score, bearish_score, reasons

    # ------------------------------------------------------------------ #
    # Reversal detection                                                   #
    # ------------------------------------------------------------------ #

    def _assess_reversal(
        self,
        *,
        structural: MarketBias,
        spy_bars: list[BrokerBar],
        qqq_bars: list[BrokerBar],
        spy_snapshot: BrokerSnapshot | None,
        qqq_snapshot: BrokerSnapshot | None,
    ) -> Optional[ReversalInfo]:
        """Score counter-trend reversal confluence for SPY + QQQ.

        Returns a ReversalInfo if confluence ≥ 0.40, otherwise None.

        Scoring (max 1.0):
          RSI-14 extreme (< 30 oversold / > 70 overbought)  → +0.35
          RSI-14 2-bar confirmation (both last 2 days at extreme) → +0.15
          Intraday magnitude ≥ ±1.5 % vs prior close        → +0.25
          QQQ confirming same direction ≥ ±1.0 %            → +0.25
        """
        _MIN_STRENGTH = 0.40

        if structural == MarketBias.NEUTRAL:
            return None
        if spy_snapshot is None:
            return None

        closes = [float(b.close) for b in spy_bars if b.close]
        if len(closes) < 16:
            return None

        # Determine which direction we're looking for
        bounce = structural == MarketBias.BEARISH  # bouncing UP against bearish structure
        score = 0.0
        signals: list[str] = []

        # ---- Signal 1: RSI-14 extreme ----
        rsi = self._rsi14(closes)
        if bounce and rsi < 30:
            score += 0.35
            signals.append(f"SPY RSI-14 oversold ({rsi:.1f})")
        elif not bounce and rsi > 70:
            score += 0.35
            signals.append(f"SPY RSI-14 overbought ({rsi:.1f})")

        # ---- Signal 2: RSI-14 2-bar confirmation ----
        if len(closes) >= 17:
            rsi_prev = self._rsi14(closes[:-1])
            if bounce and rsi_prev < 30 and rsi < 30:
                score += 0.15
                signals.append("SPY RSI-14 oversold 2 consecutive bars")
            elif not bounce and rsi_prev > 70 and rsi > 70:
                score += 0.15
                signals.append("SPY RSI-14 overbought 2 consecutive bars")

        # ---- Signal 3: Intraday magnitude ----
        prev_close = float(spy_snapshot.prev_close or 0.0)
        last = float(spy_snapshot.last or 0.0)
        if prev_close > 0 and last > 0:
            intraday_chg = (last / prev_close) - 1.0
            if bounce and intraday_chg >= 0.015:
                score += 0.25
                signals.append(f"SPY bouncing +{intraday_chg:.1%} intraday vs prior close")
            elif not bounce and intraday_chg <= -0.015:
                score += 0.25
                signals.append(f"SPY fading {intraday_chg:.1%} intraday vs prior close")

        # ---- Signal 4: QQQ confirmation ----
        if qqq_snapshot is not None:
            qqq_prev = float(qqq_snapshot.prev_close or 0.0)
            qqq_last = float(qqq_snapshot.last or 0.0)
            if qqq_prev > 0 and qqq_last > 0:
                qqq_chg = (qqq_last / qqq_prev) - 1.0
                if bounce and qqq_chg >= 0.010:
                    score += 0.25
                    signals.append(f"QQQ confirming bounce +{qqq_chg:.1%}")
                elif not bounce and qqq_chg <= -0.010:
                    score += 0.25
                    signals.append(f"QQQ confirming fade {qqq_chg:.1%}")

        if score < _MIN_STRENGTH:
            return None

        reversal_type = "bounce" if bounce else "fade"
        return ReversalInfo(
            reversal_type=reversal_type,
            strength=min(1.0, score),
            signals=signals,
        )

    @staticmethod
    def _rsi14(closes: list[float]) -> float:
        """Simple 14-period RSI (non-smoothed initial calculation)."""
        if len(closes) < 15:
            return 50.0
        deltas = [closes[i] - closes[i - 1] for i in range(len(closes) - 14, len(closes))]
        gains = [d for d in deltas if d > 0]
        losses = [-d for d in deltas if d < 0]
        avg_gain = sum(gains) / 14 if gains else 0.0
        avg_loss = sum(losses) / 14 if losses else 0.0
        if avg_loss == 0:
            return 100.0
        rs = avg_gain / avg_loss
        return 100.0 - (100.0 / (1.0 + rs))

    async def _load_market_bars(
        self,
        *,
        start: datetime,
        end: datetime,
    ) -> tuple[list[BrokerBar], list[BrokerBar]]:
        spy = await self._broker.get_bars("SPY", "1Day", start, end, limit=60)
        qqq = await self._broker.get_bars("QQQ", "1Day", start, end, limit=60)
        return spy, qqq

    async def _load_market_snapshots(
        self,
        symbols: list[str],
    ) -> dict[str, BrokerSnapshot]:
        try:
            return await self._broker.get_snapshots(symbols)
        except Exception:
            return {}
