from __future__ import annotations

from dataclasses import dataclass

from engines.zero_dte.models import (
    ExpectedMove,
    OptionChainQuote,
    OptionLegQuote,
    SessionPhase,
    StrategyCandidate,
    StrategyType,
)


@dataclass(frozen=True)
class IronCondorBuildPolicy:
    wing_width_points: float = 20.0
    min_credit: float = 3.50


class ZeroDTEStructureBuilder:
    """Build a conservative iron condor candidate from a same-day option chain."""

    def __init__(self, policy: IronCondorBuildPolicy | None = None) -> None:
        self.policy = policy or IronCondorBuildPolicy()

    def build_iron_condor(
        self,
        *,
        symbol: str,
        snapshot_time,
        session_phase: SessionPhase,
        expected_move: ExpectedMove,
        chain: list[OptionChainQuote],
        reason_codes: list[str] | None = None,
    ) -> StrategyCandidate:
        same_day = [quote for quote in chain if quote.expiry == snapshot_time.date()]
        if not same_day:
            raise ValueError("no same-day chain available for iron condor build")

        indexed = {(quote.right, quote.strike, quote.expiry): quote for quote in same_day}
        lower_em = expected_move.lower_expected_move
        upper_em = expected_move.upper_expected_move
        width = self.policy.wing_width_points

        put_candidates = sorted(
            [quote for quote in same_day if quote.right == "PUT" and quote.strike <= lower_em],
            key=lambda quote: quote.strike,
            reverse=True,
        )
        call_candidates = sorted(
            [quote for quote in same_day if quote.right == "CALL" and quote.strike >= upper_em],
            key=lambda quote: quote.strike,
        )

        for short_put in put_candidates:
            long_put = indexed.get(("PUT", round(short_put.strike - width, 4), short_put.expiry))
            if long_put is None:
                continue
            for short_call in call_candidates:
                long_call = indexed.get(("CALL", round(short_call.strike + width, 4), short_call.expiry))
                if long_call is None:
                    continue
                entry_credit = self._entry_credit(short_put, long_put, short_call, long_call)
                if entry_credit < self.policy.min_credit:
                    continue
                return self._candidate(
                    symbol=symbol,
                    snapshot_time=snapshot_time,
                    session_phase=session_phase,
                    short_put=short_put,
                    long_put=long_put,
                    short_call=short_call,
                    long_call=long_call,
                    entry_credit=entry_credit,
                    width=width,
                    reason_codes=reason_codes or [],
                )

        raise ValueError("no tradable iron condor found outside expected move")

    def estimate_debit_to_close(
        self,
        candidate: StrategyCandidate,
        chain: list[OptionChainQuote],
    ) -> float | None:
        indexed = {(quote.right, quote.strike, quote.expiry): quote for quote in chain}
        debit = 0.0
        for leg in candidate.legs:
            quote = indexed.get((leg.right, leg.strike, leg.expiry))
            if quote is None:
                return None
            if leg.action == "SELL":
                debit += quote.ask
            else:
                debit -= quote.bid
        return round(max(0.0, debit), 4)

    def _entry_credit(
        self,
        short_put: OptionChainQuote,
        long_put: OptionChainQuote,
        short_call: OptionChainQuote,
        long_call: OptionChainQuote,
    ) -> float:
        credit = (short_put.bid - long_put.ask) + (short_call.bid - long_call.ask)
        return round(max(0.0, credit), 4)

    def _candidate(
        self,
        *,
        symbol: str,
        snapshot_time,
        session_phase: SessionPhase,
        short_put: OptionChainQuote,
        long_put: OptionChainQuote,
        short_call: OptionChainQuote,
        long_call: OptionChainQuote,
        entry_credit: float,
        width: float,
        reason_codes: list[str],
    ) -> StrategyCandidate:
        trade_suffix = snapshot_time.strftime("%Y%m%d_%H%M%S")
        trade_id = f"zero_dte_{trade_suffix}_ic"
        candidate_id = f"{trade_id}_candidate"
        max_loss = round((width * 100.0) - (entry_credit * 100.0), 2)

        return StrategyCandidate(
            candidate_id=candidate_id,
            trade_id=trade_id,
            strategy=StrategyType.IRON_CONDOR_0DTE,
            symbol=symbol,
            snapshot_time=snapshot_time,
            session_phase=session_phase,
            legs=[
                self._leg("short_put", "SELL", short_put),
                self._leg("long_put", "BUY", long_put),
                self._leg("short_call", "SELL", short_call),
                self._leg("long_call", "BUY", long_call),
            ],
            entry_net_credit=entry_credit,
            width_points=width,
            max_loss=max_loss,
            reason_codes=list(reason_codes) + ["credit_above_floor", "wings_matched"],
            score=round(entry_credit / max(max_loss, 1.0), 6),
        )

    def _leg(self, leg_id: str, action: str, quote: OptionChainQuote) -> OptionLegQuote:
        return OptionLegQuote(
            leg_id=leg_id,
            action=action,
            right=quote.right,
            strike=quote.strike,
            expiry=quote.expiry,
            quantity=1,
            option_symbol=quote.option_symbol,
            bid=quote.bid,
            ask=quote.ask,
            mid=quote.mid,
            delta=quote.delta,
        )


zero_dte_structure_builder = ZeroDTEStructureBuilder()
