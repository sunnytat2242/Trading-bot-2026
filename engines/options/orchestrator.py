from __future__ import annotations

from data.execution import execution_broker
from execution.service import execution_service

from .direction import DirectionEngine
from .exits import ExitStrategy
from .models import EntryPlan, ScanResult, build_option_quote_from_candidate, build_signal_from_candidate
from .monitoring import MonitoringEngine
from .scanning import ScanFilterEngine
from .trading import TradingEngine


class OptionsOrchestrator:
    def __init__(self) -> None:
        self.direction = DirectionEngine(execution_broker)
        self.scanner = ScanFilterEngine(execution_broker)
        self.trading = TradingEngine(execution_service)
        self.monitoring = MonitoringEngine()
        self.exits = ExitStrategy()

    async def build_scan(self, tickers: list[str]) -> ScanResult:
        direction = await self.direction.assess()
        return await self.scanner.scan(tickers, direction)

    def build_entry_plan(self, scan: ScanResult, *, contracts: int = 1) -> EntryPlan | None:
        if not scan.candidates:
            return None
        candidate = scan.candidates[0]
        signal = build_signal_from_candidate(candidate=candidate, decision=scan.decision)
        option_quote = build_option_quote_from_candidate(candidate)
        return EntryPlan(
            signal=signal,
            option_quote=option_quote,
            quantity=contracts,
            reason="top ranked options candidate from clean-slate engine",
        )


options_orchestrator = OptionsOrchestrator()
