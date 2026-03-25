from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from typing import Any


@dataclass(frozen=True)
class BacktestQuote:
    timestamp: datetime
    bid: float
    ask: float
    mid: float
    underlying_price: float
    dte: int


@dataclass(frozen=True)
class BacktestPosition:
    ticker: str
    option_type: str
    strike: float
    expiry: date
    entry_timestamp: datetime
    entry_price: float
    contracts: int
    strategy_variant: str


@dataclass(frozen=True)
class BacktestExitEvent:
    event_timestamp: datetime
    reason: str
    contracts_exited: int
    exit_price: float


@dataclass(frozen=True)
class BacktestRunManifest:
    code_sha: str
    data_snapshot_id: str
    config_hash: str
    timezone: str
    random_seed: int
    simulation_started_at: datetime
    strategy_variants: list[str]
    ticker_universe: list[str]
    date_range: dict[str, str]
    execution_assumption_profile: str


@dataclass
class BacktestResult:
    strategy_variant: str
    ticker: str
    option_type: str
    strike: float
    expiry: date
    entry_timestamp: datetime
    exit_timestamp: datetime | None
    entry_executable_price: float
    final_exit_price: float | None
    contracts: int
    exit_events: list[BacktestExitEvent] = field(default_factory=list)
    realized_pnl: float = 0.0
    peak_unrealized_pnl: float = 0.0
    percent_of_peak_captured: float = 0.0
    hold_minutes: float = 0.0
    final_reason: str = "open"

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["entry_timestamp"] = self.entry_timestamp.isoformat()
        payload["expiry"] = self.expiry.isoformat()
        payload["exit_timestamp"] = self.exit_timestamp.isoformat() if self.exit_timestamp else None
        payload["exit_events"] = [
            {
                "event_timestamp": event.event_timestamp.isoformat(),
                "reason": event.reason,
                "contracts_exited": event.contracts_exited,
                "exit_price": event.exit_price,
            }
            for event in self.exit_events
        ]
        return payload
