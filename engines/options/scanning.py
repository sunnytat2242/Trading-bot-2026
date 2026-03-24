from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone

from data.brokers.base import BrokerBar, BrokerBase, OptionSnapshot

from .models import DirectionDecision, FilterThresholds, OptionCandidate, OptionType, ScanResult


class ScanFilterEngine:
    def __init__(
        self,
        broker: BrokerBase,
        *,
        thresholds: FilterThresholds | None = None,
    ) -> None:
        self._broker = broker
        self._thresholds = thresholds or FilterThresholds()

    async def scan(
        self,
        tickers: list[str],
        direction: DirectionDecision,
        *,
        max_candidates: int = 10,
    ) -> ScanResult:
        if direction.option_type is None:
            return ScanResult(
                decision=direction,
                candidates=[],
                rejected={ticker: ["market bias is neutral"] for ticker in tickers},
            )

        snapshots = await self._broker.get_snapshots(tickers)
        accepted: list[OptionCandidate] = []
        rejected: dict[str, list[str]] = defaultdict(list)
        end = datetime.now(timezone.utc)
        start = end - timedelta(days=90)

        for ticker in tickers:
            snapshot = snapshots.get(ticker)
            if snapshot is None:
                rejected[ticker].append("missing underlying snapshot")
                continue
            if snapshot.last < self._thresholds.min_underlying_price:
                rejected[ticker].append("underlying price too low")
                continue
            if snapshot.volume < self._thresholds.min_underlying_volume:
                rejected[ticker].append("underlying volume too low")
                continue

            setup_score, setup_reasons = await self._score_underlying_setup(
                ticker=ticker,
                option_type=direction.option_type,
                start=start,
                end=end,
            )
            if setup_score < self._thresholds.min_setup_score:
                rejected[ticker].extend(setup_reasons or ["underlying setup is weak"])
                continue

            chain = await self._broker.get_option_chain(ticker)
            contract_candidates = self._filter_chain(
                ticker=ticker,
                chain=chain,
                option_type=direction.option_type,
                underlying_price=float(snapshot.last),
                setup_score=setup_score,
                setup_reasons=setup_reasons,
            )
            if not contract_candidates:
                rejected[ticker].append("no contracts passed options filters")
                continue
            accepted.extend(contract_candidates[:2])

        accepted.sort(key=lambda item: item.score, reverse=True)
        return ScanResult(
            decision=direction,
            candidates=accepted[:max_candidates],
            rejected=dict(rejected),
        )

    def _filter_chain(
        self,
        *,
        ticker: str,
        chain: list[OptionSnapshot],
        option_type: OptionType,
        underlying_price: float,
        setup_score: float,
        setup_reasons: list[str],
    ) -> list[OptionCandidate]:
        accepted: list[OptionCandidate] = []

        for snapshot in chain:
            contract = snapshot.contract
            if contract.right != ("C" if option_type == OptionType.CALL else "P"):
                continue

            reasons: list[str] = []
            dte = (contract.expiry - contract.expiry.today()).days
            if dte < self._thresholds.min_dte or dte > self._thresholds.max_dte:
                continue

            delta = abs(float(snapshot.delta or 0.0))
            if delta < self._thresholds.min_abs_delta or delta > self._thresholds.max_abs_delta:
                continue

            bid = float(snapshot.bid or 0.0)
            ask = float(snapshot.ask or 0.0)
            if bid <= 0 or ask <= 0 or ask < bid:
                continue

            mid = (bid + ask) / 2
            spread_pct = (ask - bid) / mid if mid > 0 else float("inf")
            if spread_pct > self._thresholds.max_spread_pct:
                continue

            if int(snapshot.open_interest or 0) < self._thresholds.min_open_interest:
                continue
            if int(snapshot.volume or 0) < self._thresholds.min_volume:
                continue
            if ask > self._thresholds.max_ask_price:
                continue

            delta_score = max(
                0.0,
                1.0 - abs(delta - self._thresholds.target_abs_delta) / 0.20,
            )
            spread_score = max(0.0, 1.0 - (spread_pct / self._thresholds.max_spread_pct))
            oi_score = min(1.0, int(snapshot.open_interest or 0) / (self._thresholds.min_open_interest * 3))
            volume_score = min(1.0, int(snapshot.volume or 0) / (self._thresholds.min_volume * 3))

            score = round(
                (0.30 * delta_score)
                + (0.25 * spread_score)
                + (0.15 * oi_score)
                + (0.10 * volume_score)
                + (0.20 * setup_score),
                4,
            )

            reasons.extend(setup_reasons[:2])
            reasons.append(f"delta {delta:.2f} in target zone")
            reasons.append(f"spread {spread_pct:.1%} is tradable")
            reasons.append("open interest and volume are healthy")

            accepted.append(
                OptionCandidate(
                    ticker=ticker,
                    contract=contract,
                    snapshot=snapshot,
                    underlying_price=underlying_price,
                    score=score,
                    reasons=reasons,
                )
            )

        accepted.sort(key=lambda item: item.score, reverse=True)
        return accepted

    async def _score_underlying_setup(
        self,
        *,
        ticker: str,
        option_type: OptionType,
        start: datetime,
        end: datetime,
    ) -> tuple[float, list[str]]:
        bars = await self._broker.get_bars(ticker, "1Day", start, end, limit=90)
        if len(bars) < self._thresholds.min_trend_bars:
            return 0.0, ["insufficient underlying trend history"]

        closes = [float(bar.close) for bar in bars]
        last = closes[-1]
        sma_20 = sum(closes[-20:]) / 20
        sma_50 = sum(closes[-50:]) / 50
        five_day_return = (last / closes[-6]) - 1.0 if closes[-6] > 0 else 0.0
        twenty_day_high = max(closes[-20:])
        twenty_day_low = min(closes[-20:])

        score = 0.0
        reasons: list[str] = []

        if option_type == OptionType.CALL:
            if last > sma_20:
                score += 0.35
                reasons.append("underlying is above the 20-day trend")
            else:
                reasons.append("underlying is below the 20-day trend")
            if sma_20 > sma_50:
                score += 0.25
                reasons.append("20-day trend is above the 50-day trend")
            else:
                reasons.append("20-day trend is not above the 50-day trend")
            if five_day_return > 0.02:
                score += 0.25
                reasons.append("underlying gained over the last week")
            else:
                reasons.append("underlying lacks positive 5-day momentum")
            if last >= twenty_day_high * 0.97:
                score += 0.15
                reasons.append("price is pressing recent highs")
            else:
                reasons.append("price is not near a recent breakout zone")
        else:
            if last < sma_20:
                score += 0.35
                reasons.append("underlying is below the 20-day trend")
            else:
                reasons.append("underlying is above the 20-day trend")
            if sma_20 < sma_50:
                score += 0.25
                reasons.append("20-day trend is below the 50-day trend")
            else:
                reasons.append("20-day trend is not below the 50-day trend")
            if five_day_return < -0.02:
                score += 0.25
                reasons.append("underlying lost over the last week")
            else:
                reasons.append("underlying lacks negative 5-day momentum")
            if last <= twenty_day_low * 1.03:
                score += 0.15
                reasons.append("price is pressing recent lows")
            else:
                reasons.append("price is not near a recent breakdown zone")

        return round(score, 4), reasons
