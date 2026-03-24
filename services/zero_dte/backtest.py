from __future__ import annotations

from dataclasses import dataclass

from engines.zero_dte.models import (
    BacktestRunResult,
    BacktestTradeResult,
    IntradayBar,
    MarketSnapshot,
    OptionChainQuote,
)
from engines.zero_dte.structure_builder import zero_dte_structure_builder
from engines.zero_dte.timing import zero_dte_timing_engine
from services.zero_dte.candidate_service import zero_dte_candidate_service


@dataclass(frozen=True)
class ZeroDTEReplayFrame:
    snapshot: MarketSnapshot
    bars: list[IntradayBar]
    chain: list[OptionChainQuote]


@dataclass(frozen=True)
class ZeroDTEBacktestPolicy:
    profit_target_pct: float = 0.35
    stop_loss_multiple: float = 1.8


class ZeroDTEBacktestService:
    """Replay timestamped session frames through the same dry-run path."""

    def __init__(self, policy: ZeroDTEBacktestPolicy | None = None) -> None:
        self.policy = policy or ZeroDTEBacktestPolicy()

    async def run_fixture(
        self,
        *,
        fixture_name: str,
        frames: list[ZeroDTEReplayFrame],
    ) -> BacktestRunResult:
        ordered_frames = sorted(frames, key=lambda frame: frame.snapshot.timestamp)
        no_trade_frames = 0
        trades: list[BacktestTradeResult] = []
        active_candidate = None
        active_trade = None

        for frame in ordered_frames:
            if active_trade is None:
                dry_run = await zero_dte_candidate_service.dry_run(
                    snapshot=frame.snapshot,
                    bars=frame.bars,
                    chain=frame.chain,
                    persist_candidate=False,
                )
                if dry_run.candidate is None:
                    no_trade_frames += 1
                    continue

                active_candidate = dry_run.candidate
                active_trade = BacktestTradeResult(
                    trade_id=active_candidate.trade_id,
                    candidate_id=active_candidate.candidate_id,
                    strategy=active_candidate.strategy,
                    symbol=active_candidate.symbol,
                    entry_time=frame.snapshot.timestamp,
                    entry_credit=active_candidate.entry_net_credit,
                )
                trades.append(active_trade)
                continue

            debit_to_close = zero_dte_structure_builder.estimate_debit_to_close(active_candidate, frame.chain)
            if debit_to_close is None:
                continue

            exit_reason = None
            if debit_to_close <= active_trade.entry_credit * (1.0 - self.policy.profit_target_pct):
                exit_reason = "take_profit"
            elif debit_to_close >= active_trade.entry_credit * self.policy.stop_loss_multiple:
                exit_reason = "stop_out"
            elif zero_dte_timing_engine.should_force_flat(frame.snapshot.timestamp):
                exit_reason = "force_flat"

            if exit_reason is None:
                continue

            active_trade.exit_time = frame.snapshot.timestamp
            active_trade.exit_debit = debit_to_close
            active_trade.realized_pnl = round((active_trade.entry_credit - debit_to_close) * 100.0, 2)
            active_trade.exit_reason = exit_reason
            active_trade = None
            active_candidate = None

        if active_trade is not None and ordered_frames:
            final_frame = ordered_frames[-1]
            debit_to_close = zero_dte_structure_builder.estimate_debit_to_close(active_candidate, final_frame.chain)
            if debit_to_close is not None:
                active_trade.exit_time = final_frame.snapshot.timestamp
                active_trade.exit_debit = debit_to_close
                active_trade.realized_pnl = round((active_trade.entry_credit - debit_to_close) * 100.0, 2)
                active_trade.exit_reason = "end_of_data"

        wins = sum(1 for trade in trades if trade.realized_pnl > 0)
        losses = sum(1 for trade in trades if trade.realized_pnl < 0)
        net_realized = round(sum(trade.realized_pnl for trade in trades), 2)

        return BacktestRunResult(
            fixture_name=fixture_name,
            trades=trades,
            total_trades=len(trades),
            wins=wins,
            losses=losses,
            net_realized_pnl=net_realized,
            no_trade_frames=no_trade_frames,
        )


zero_dte_backtest_service = ZeroDTEBacktestService()
