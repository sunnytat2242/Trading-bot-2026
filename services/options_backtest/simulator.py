from __future__ import annotations

import hashlib
from dataclasses import asdict
from datetime import UTC, datetime
from math import ceil

from services.options_backtest.exit_strategies import ExitStrategyDefinition, resolve_strategy
from services.options_backtest.fixtures import FIXTURE_NAMES, build_fixture
from services.options_backtest.models import (
    BacktestExitEvent,
    BacktestPosition,
    BacktestQuote,
    BacktestResult,
    BacktestRunManifest,
)


class OptionsBacktestSimulator:
    """Deterministic fixture-driven exit simulator."""

    def build_manifest(
        self,
        *,
        strategy_variants: list[str],
        fixture_names: list[str],
        random_seed: int = 0,
        code_sha: str = "local-dev",
        simulation_started_at: datetime | None = None,
    ) -> BacktestRunManifest:
        config_hash = hashlib.sha256(
            "|".join(strategy_variants + fixture_names).encode("utf-8")
        ).hexdigest()[:12]
        return BacktestRunManifest(
            code_sha=code_sha,
            data_snapshot_id="fixture-phase1",
            config_hash=config_hash,
            timezone="UTC",
            random_seed=random_seed,
            simulation_started_at=simulation_started_at or datetime(2026, 3, 19, 0, 0, tzinfo=UTC),
            strategy_variants=strategy_variants,
            ticker_universe=["XOM"],
            date_range={"start": "2026-03-19", "end": "2026-03-19"},
            execution_assumption_profile="mid_path_bid_side_exit",
        )

    def run_fixture(self, fixture_name: str, strategy_variant: str) -> BacktestResult:
        position, quotes = build_fixture(fixture_name, strategy_variant)
        strategy = resolve_strategy(strategy_variant)
        return self._replay(position, quotes, strategy)

    def run_position_path(
        self,
        *,
        position: BacktestPosition,
        quotes: list[BacktestQuote],
    ) -> BacktestResult:
        strategy = resolve_strategy(position.strategy_variant)
        return self._replay(position, quotes, strategy)

    def run(
        self, fixture_names: list[str] | None = None, strategy_variants: list[str] | None = None
    ) -> dict:
        resolved_fixture_names = sorted(fixture_names or FIXTURE_NAMES)
        resolved_strategy_variants = sorted(
            strategy_variants or list(resolve_strategy.__globals__["STRATEGIES"].keys())
        )
        manifest = self.build_manifest(
            strategy_variants=resolved_strategy_variants,
            fixture_names=resolved_fixture_names,
        )
        results = [
            self.run_fixture(fixture_name, strategy_variant)
            for fixture_name in resolved_fixture_names
            for strategy_variant in resolved_strategy_variants
        ]
        ordered_results = sorted(
            results,
            key=lambda result: (result.ticker, result.entry_timestamp, result.strategy_variant),
        )
        return {
            "manifest": asdict(manifest)
            | {"simulation_started_at": manifest.simulation_started_at.isoformat()},
            "results": [result.to_dict() for result in ordered_results],
        }

    def _replay(
        self,
        position: BacktestPosition,
        quotes: list[BacktestQuote],
        strategy: ExitStrategyDefinition,
    ) -> BacktestResult:
        remaining_contracts = position.contracts
        realized_pnl = 0.0
        peak_unrealized = 0.0
        peak_mid_after_trim: float | None = None
        first_trim_hit = False
        second_trim_hit = False
        events: list[BacktestExitEvent] = []
        exit_timestamp = None
        final_exit_price = None
        final_reason = "open"

        for quote in quotes:
            current_open_pnl = (quote.mid - position.entry_price) * remaining_contracts * 100.0
            peak_unrealized = max(peak_unrealized, realized_pnl + current_open_pnl)
            gain_pct = (quote.mid / position.entry_price) - 1.0

            if first_trim_hit:
                peak_mid_after_trim = max(peak_mid_after_trim or quote.mid, quote.mid)
                effective_giveback = strategy.giveback_exit_pct
                if quote.dte <= strategy.low_dte_threshold:
                    effective_giveback = min(effective_giveback, strategy.low_dte_giveback_exit_pct)
                if peak_mid_after_trim and peak_mid_after_trim > 0:
                    giveback_pct = 1.0 - (quote.mid / peak_mid_after_trim)
                    if giveback_pct >= effective_giveback:
                        event = BacktestExitEvent(
                            quote.timestamp,
                            "giveback_exit",
                            remaining_contracts,
                            quote.bid,
                        )
                        events.append(event)
                        realized_pnl += (
                            (quote.bid - position.entry_price) * remaining_contracts * 100.0
                        )
                        remaining_contracts = 0
                        exit_timestamp = quote.timestamp
                        final_exit_price = quote.bid
                        final_reason = event.reason
                        break

            if remaining_contracts == 1:
                if gain_pct >= strategy.single_contract_full_exit_gain_pct:
                    event = BacktestExitEvent(quote.timestamp, "full_profit_exit", 1, quote.bid)
                    events.append(event)
                    realized_pnl += (quote.bid - position.entry_price) * 100.0
                    remaining_contracts = 0
                    exit_timestamp = quote.timestamp
                    final_exit_price = quote.bid
                    final_reason = event.reason
                    break
                continue

            if not first_trim_hit and gain_pct >= strategy.first_trim_gain_pct:
                contracts_to_exit = max(1, ceil(remaining_contracts * strategy.first_trim_fraction))
                event = BacktestExitEvent(
                    quote.timestamp, "first_trim", contracts_to_exit, quote.bid
                )
                events.append(event)
                realized_pnl += (quote.bid - position.entry_price) * contracts_to_exit * 100.0
                remaining_contracts -= contracts_to_exit
                first_trim_hit = True
                peak_mid_after_trim = quote.mid
                if remaining_contracts == 0:
                    exit_timestamp = quote.timestamp
                    final_exit_price = quote.bid
                    final_reason = event.reason
                    break
                continue

            if (
                remaining_contracts > 1
                and strategy.second_trim_gain_pct is not None
                and strategy.second_trim_fraction is not None
                and not second_trim_hit
                and gain_pct >= strategy.second_trim_gain_pct
            ):
                contracts_to_exit = max(
                    1, ceil(remaining_contracts * strategy.second_trim_fraction)
                )
                contracts_to_exit = min(contracts_to_exit, remaining_contracts)
                event = BacktestExitEvent(
                    quote.timestamp, "second_trim", contracts_to_exit, quote.bid
                )
                events.append(event)
                realized_pnl += (quote.bid - position.entry_price) * contracts_to_exit * 100.0
                remaining_contracts -= contracts_to_exit
                second_trim_hit = True
                if remaining_contracts == 0:
                    exit_timestamp = quote.timestamp
                    final_exit_price = quote.bid
                    final_reason = event.reason
                    break

        if remaining_contracts > 0 and events:
            final_reason = "open_runner"
        elif remaining_contracts > 0 and not events and len(quotes) <= 1:
            final_reason = "no_exit_due_to_missing_quote"
        elif remaining_contracts > 0 and not events:
            final_reason = "open"

        hold_minutes = 0.0
        if exit_timestamp is not None:
            hold_minutes = (exit_timestamp - position.entry_timestamp).total_seconds() / 60.0

        percent_of_peak_captured = 0.0
        if peak_unrealized > 0:
            percent_of_peak_captured = realized_pnl / peak_unrealized

        return BacktestResult(
            strategy_variant=strategy.name,
            ticker=position.ticker,
            option_type=position.option_type,
            strike=position.strike,
            expiry=position.expiry,
            entry_timestamp=position.entry_timestamp,
            exit_timestamp=exit_timestamp,
            entry_executable_price=position.entry_price,
            final_exit_price=final_exit_price,
            contracts=position.contracts,
            exit_events=sorted(
                events,
                key=lambda event: (event.event_timestamp, event.reason, event.contracts_exited),
            ),
            realized_pnl=round(realized_pnl, 2),
            peak_unrealized_pnl=round(peak_unrealized, 2),
            percent_of_peak_captured=round(percent_of_peak_captured, 4),
            hold_minutes=round(hold_minutes, 2),
            final_reason=final_reason,
        )
