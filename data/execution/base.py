from __future__ import annotations

from dataclasses import dataclass

from data.brokers.base import BrokerBase


@dataclass(frozen=True)
class ExecutionCapabilities:
    supports_account: bool
    supports_positions: bool
    supports_stock_execution: bool
    supports_option_execution: bool
    supports_pnl: bool


ExecutionBrokerBase = BrokerBase
