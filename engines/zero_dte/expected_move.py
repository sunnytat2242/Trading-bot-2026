from __future__ import annotations

from math import sqrt

from engines.zero_dte.models import ExpectedMove, MarketSnapshot, OptionChainQuote


class ZeroDTEExpectedMoveEngine:
    """Estimate the same-day move from the ATM straddle, with vol fallback."""

    def compute(
        self,
        snapshot: MarketSnapshot,
        chain: list[OptionChainQuote],
    ) -> ExpectedMove:
        em_points, premium_richness_score = self._expected_move_points(snapshot, chain)
        move_consumed_pct = max(
            abs(snapshot.price - snapshot.open),
            snapshot.high - snapshot.low,
        ) / max(em_points, 1e-9)

        return ExpectedMove(
            symbol=snapshot.symbol,
            price=snapshot.price,
            expected_move_points=round(em_points, 4),
            upper_expected_move=round(snapshot.price + em_points, 4),
            lower_expected_move=round(snapshot.price - em_points, 4),
            move_consumed_pct=round(move_consumed_pct, 4),
            premium_richness_score=premium_richness_score,
        )

    def _expected_move_points(
        self,
        snapshot: MarketSnapshot,
        chain: list[OptionChainQuote],
    ) -> tuple[float, float | None]:
        atm_points = self._atm_straddle_points(snapshot, chain)
        if atm_points is not None:
            richness = None
            if snapshot.vix1d is not None:
                baseline = snapshot.price * ((snapshot.vix1d / 100.0) / sqrt(252.0))
                if baseline > 0:
                    richness = round(atm_points / baseline, 4)
            return atm_points, richness

        if snapshot.vix1d is not None:
            points = snapshot.price * ((snapshot.vix1d / 100.0) / sqrt(252.0))
            return points, 1.0

        if snapshot.vix is not None:
            points = snapshot.price * ((snapshot.vix / 100.0) / sqrt(252.0))
            return points, None

        raise ValueError("cannot compute expected move without chain or volatility context")

    def _atm_straddle_points(
        self,
        snapshot: MarketSnapshot,
        chain: list[OptionChainQuote],
    ) -> float | None:
        same_day = [
            quote
            for quote in chain
            if quote.expiry == snapshot.timestamp.date()
        ]
        if not same_day:
            return None

        strikes: dict[float, dict[str, OptionChainQuote]] = {}
        for quote in same_day:
            strikes.setdefault(quote.strike, {})[quote.right] = quote

        paired = [
            (strike, quotes["CALL"], quotes["PUT"])
            for strike, quotes in strikes.items()
            if "CALL" in quotes and "PUT" in quotes
        ]
        if not paired:
            return None

        strike, call_quote, put_quote = min(
            paired,
            key=lambda item: abs(item[0] - snapshot.price),
        )
        del strike
        return round((call_quote.mid or 0.0) + (put_quote.mid or 0.0), 4)


zero_dte_expected_move_engine = ZeroDTEExpectedMoveEngine()
