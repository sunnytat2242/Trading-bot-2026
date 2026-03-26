from __future__ import annotations

from datetime import UTC, datetime, timedelta

from config.settings import settings
from data.brokers.base import BrokerBar, BrokerBase, BrokerSnapshot

from .models import DirectionDecision, MarketBias, ReversalInfo


class DirectionEngine:
    def __init__(self, broker: BrokerBase) -> None:
        self._broker = broker

    async def assess(self) -> DirectionDecision:
        end = datetime.now(UTC)
        start = end - timedelta(days=45)
        spy_bars, qqq_bars = await self._load_market_bars(start=start, end=end)
        snapshots = await self._load_market_snapshots(["SPY", "QQQ", "VIX"])
        _vix_snap = snapshots.get("VIX")
        vix_level = float(_vix_snap.last or 0.0) if _vix_snap else 0.0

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

        # ---- Bull market PUT-bias guard ----
        # SMA crossover (5>20) is structurally bearish during range-bound markets,
        # producing a systematic PUT bias even when the broader trend is up.
        # When SPY is above its 20-day SMA AND VIX < 20 (low-fear bull regime),
        # raise the bearish threshold: require +3 over bullish (not just +2) so
        # a single SMA crossover can't tip us into PUT-only mode on its own.
        bearish_threshold = 2
        if len(spy_bars) >= 20 and vix_level > 0 and vix_level < 20:
            spy_closes = [float(b.close) for b in spy_bars]
            spy_sma20 = sum(spy_closes[-20:]) / 20
            if spy_closes[-1] > spy_sma20:
                bearish_threshold = 3
                reasons.append(
                    "bull market mode (SPY > SMA-20, VIX < 20): PUT requires +3 conviction margin"
                )

        if bullish_score >= bearish_score + 2:
            structural = MarketBias.BULLISH
            structural_confidence = min(1.0, bullish_score / max(max_score, 1.0))
            # Intraday conflict: structural BULLISH but tape is net bearish today.
            # Surface the conflict in the decision object; the policy layer blocks entry.
            if intraday_bearish_total > intraday_bullish_total:
                reasons.append("BULLISH structural signal conflicts with net-bearish intraday tape")
                reversal = self._assess_reversal(
                    structural=structural,
                    spy_bars=spy_bars,
                    qqq_bars=qqq_bars,
                    spy_snapshot=snapshots.get("SPY"),
                    qqq_snapshot=snapshots.get("QQQ"),
                    vix_snapshot=snapshots.get("VIX"),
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
                        vix_level=vix_level,
                    )
                return DirectionDecision(
                    bias=MarketBias.NEUTRAL,
                    confidence=0.5,
                    reasons=reasons,
                    intraday_conflict=True,
                    structural_bias=structural,
                    vix_level=vix_level,
                )
            return DirectionDecision(
                bias=structural,
                confidence=structural_confidence,
                reasons=reasons,
                intraday_conflict=False,
                structural_bias=structural,
                vix_level=vix_level,
            )
        if bearish_score >= bullish_score + bearish_threshold:
            structural = MarketBias.BEARISH
            structural_confidence = min(1.0, bearish_score / max(max_score, 1.0))
            # Intraday conflict: structural BEARISH but tape is net bullish today.
            # Surface the conflict; policy layer blocks PUT entries on green tape days.
            if intraday_bullish_total > intraday_bearish_total:
                reasons.append("BEARISH structural signal conflicts with net-bullish intraday tape")
                reversal = self._assess_reversal(
                    structural=structural,
                    spy_bars=spy_bars,
                    qqq_bars=qqq_bars,
                    spy_snapshot=snapshots.get("SPY"),
                    qqq_snapshot=snapshots.get("QQQ"),
                    vix_snapshot=snapshots.get("VIX"),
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
                        vix_level=vix_level,
                    )
                return DirectionDecision(
                    bias=MarketBias.NEUTRAL,
                    confidence=0.5,
                    reasons=reasons,
                    intraday_conflict=True,
                    structural_bias=structural,
                    vix_level=vix_level,
                )
            return DirectionDecision(
                bias=structural,
                confidence=structural_confidence,
                reasons=reasons,
                intraday_conflict=False,
                structural_bias=structural,
                vix_level=vix_level,
            )
        return DirectionDecision(
            bias=MarketBias.NEUTRAL,
            confidence=0.5,
            reasons=reasons or ["Market internals are mixed"],
            intraday_conflict=False,
            structural_bias=MarketBias.NEUTRAL,
            vix_level=vix_level,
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
                reasons.append(
                    f"{symbol} is down {abs(intraday_change):.1%} intraday versus prior close"
                )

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
        vix_snapshot: BrokerSnapshot | None = None,
    ) -> ReversalInfo | None:
        """Score counter-trend reversal confluence for SPY + QQQ.

        Returns a ReversalInfo if confluence ≥ min_strength, otherwise None.

        Scoring (max 1.20, capped to 1.0):
          RSI-14 extreme (< 30 oversold / > 70 overbought)  → +0.35
          RSI-14 2-bar confirmation (both last 2 days at extreme) → +0.15
          Intraday magnitude ≥ ±1.5 % vs prior close        → +0.25
          QQQ confirming same direction ≥ ±1.0 %            → +0.25
          VIX confirmation (fear unwinding / building)       → +0.20
        """
        _MIN_STRENGTH = settings.reversal.min_strength

        if structural == MarketBias.NEUTRAL:
            return None
        if spy_snapshot is None:
            return None

        closes = [float(b.close) for b in spy_bars if b.close]
        if len(closes) < 29:  # Wilder's RSI requires ≥ 29 closes
            return None

        # Determine which direction we're looking for (needed for directional gap check below)
        bounce = structural == MarketBias.BEARISH  # bouncing UP against bearish structure
        score = 0.0
        signals: list[str] = []

        # Shared snapshot values (computed once, reused by gap guard and signal 3)
        prev_close = float(spy_snapshot.prev_close or 0.0)
        last = float(spy_snapshot.last or 0.0)

        # ---- Gap regime guard ----
        # An overnight gap in the SAME direction as the reversal trade is a
        # continuation signal — the market already moved that way overnight and
        # fading it has only 28–33% fill probability.
        # A gap in the OPPOSITE direction is actually a tailwind (mean-reversion
        # back toward the reversal target), so it is allowed through.
        #
        # Unknown day_open (None / 0) = gap unknown = block the trade.
        # Better to skip one valid setup than enter on unknown gap risk.
        #
        # Examples (gap_block_threshold = 1%):
        #   bounce (CALL): gap_pct = +1.5% → block (chasing an up-gap with a call)
        #   bounce (CALL): gap_pct = -1.5% → allow (buying after a down-gap bounce)
        #   fade  (PUT):   gap_pct = -1.5% → block (chasing a down-gap with a put)
        #   fade  (PUT):   gap_pct = +1.5% → allow (selling after an up-gap fade)
        _gap_block = settings.reversal.gap_block_threshold
        _day_open = float(spy_snapshot.day_open or 0.0)
        if _day_open <= 0 or prev_close <= 0:
            return None  # day_open unavailable — gap unknown, skip to be safe
        _gap_pct = (_day_open - prev_close) / prev_close
        if bounce and _gap_pct > _gap_block:
            return None  # large up-gap on a bounce = chasing continuation
        if not bounce and _gap_pct < -_gap_block:
            return None  # large down-gap on a fade = chasing continuation

        # Note gap regime in signals for observability
        if abs(_gap_pct) <= 0.002:  # < 0.2% — highest-probability fade zone
            signals.append(f"SPY small gap ({_gap_pct:+.1%}) → high fade probability")

        # ---- Signal 1: RSI-14 extreme ----
        rsi = self._rsi14(closes)
        if bounce and rsi < 30:
            score += 0.35
            signals.append(f"SPY RSI-14 oversold ({rsi:.1f})")
        elif not bounce and rsi > 70:
            score += 0.35
            signals.append(f"SPY RSI-14 overbought ({rsi:.1f})")

        # ---- Signal 2: RSI-14 2-bar confirmation ----
        # Requires 30 closes so closes[:-1] still has 29 for Wilder's RSI.
        if len(closes) >= 30:
            rsi_prev = self._rsi14(closes[:-1])
            if bounce and rsi_prev < 30 and rsi < 30:
                score += 0.15
                signals.append("SPY RSI-14 oversold 2 consecutive bars")
            elif not bounce and rsi_prev > 70 and rsi > 70:
                score += 0.15
                signals.append("SPY RSI-14 overbought 2 consecutive bars")

        # ---- Signal 3: Intraday magnitude ----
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

        # ---- Signal 5: VIX direction confirmation ----
        # On a genuine bounce, fear should be genuinely unwinding (VIX falling).
        # On a genuine fade, fear should be building (VIX rising or flat).
        # Non-confirmation (VIX moving the wrong way) doesn't block the trade but
        # the missing +0.20 makes it harder to reach the higher min_strength threshold.
        if vix_snapshot is not None:
            vix_prev = float(vix_snapshot.prev_close or 0.0)
            vix_last = float(vix_snapshot.last or 0.0)
            _vix_threshold = settings.reversal.vix_confirm_drop_pct
            if vix_prev > 0 and vix_last > 0:
                vix_chg_pct = (vix_last - vix_prev) / vix_prev
                if bounce and vix_chg_pct <= -_vix_threshold:
                    # VIX dropping ≥ threshold: fear genuinely unwinding → CALL bounce confirmed
                    score += 0.20
                    signals.append(f"VIX confirming bounce (dropped {abs(vix_chg_pct):.1%})")
                elif not bounce and vix_chg_pct >= _vix_threshold:
                    # VIX rising ≥ threshold: fear building → PUT fade confirmed
                    score += 0.20
                    signals.append(f"VIX confirming fade (rose {vix_chg_pct:.1%})")
                elif bounce and vix_chg_pct > 0:
                    signals.append(f"VIX non-confirmation: rising {vix_chg_pct:.1%} during bounce")
                elif not bounce and vix_chg_pct < 0:
                    signals.append(
                        f"VIX non-confirmation: falling {abs(vix_chg_pct):.1%} during fade"
                    )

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
        """Wilder-smoothed 14-period RSI.

        Uses the standard Wilder (1978) method: seed avg_gain/avg_loss with the
        simple average of the first 14 deltas, then apply EMA smoothing
        (multiplier = 1/14) over all remaining deltas.

        Requires ≥ 29 closes so that closes[:-1] (used for 2-bar check) also
        has enough data. Returns 50.0 (neutral) when data is insufficient.
        """
        if len(closes) < 29:
            return 50.0
        deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
        # Seed: SMA of first 14 deltas
        avg_gain = sum(max(0.0, d) for d in deltas[:14]) / 14
        avg_loss = sum(max(0.0, -d) for d in deltas[:14]) / 14
        # Wilder's smoothing over all remaining deltas
        for d in deltas[14:]:
            avg_gain = (avg_gain * 13 + max(0.0, d)) / 14
            avg_loss = (avg_loss * 13 + max(0.0, -d)) / 14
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
