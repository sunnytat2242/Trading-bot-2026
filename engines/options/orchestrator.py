"""Options orchestrator — thin sub-engine container.

Strategy-audit C3 (2026-04-28): the orchestrator's `build_scan` and
`build_entry_plan` methods + the `self.scanner = ScanFilterEngine(...)`
attribute were the only consumers of `ScanFilterEngine.scan` / its
`_score_underlying_setup` Donchian-on-closes scoring, and neither method
had any production caller. They were removed alongside the dead engine
methods. The orchestrator now exposes only the four sub-engines that
production code actually uses (`direction`, `trading`, `monitoring`,
`exits`); `run_paper.py` only ever reaches in for `.monitoring.build_snapshot`.

If a future change wants a "build a scan + entry plan" API, the
appropriate place is `engine/scan_cycle.py` (the live scan loop), not
this thin container.
"""

from __future__ import annotations

from data.execution import execution_broker
from execution.service import execution_service

from .direction import DirectionEngine
from .exits import ExitStrategy
from .monitoring import MonitoringEngine
from .trading import TradingEngine


class OptionsOrchestrator:
    def __init__(self) -> None:
        self.direction = DirectionEngine(execution_broker)
        self.trading = TradingEngine(execution_service)
        self.monitoring = MonitoringEngine()
        self.exits = ExitStrategy()


options_orchestrator = OptionsOrchestrator()
