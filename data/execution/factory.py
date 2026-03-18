from __future__ import annotations

from data.brokers import active_broker
from data.brokers.alpaca import AlpacaBroker
from data.brokers.base import BrokerBase
from data.brokers.ibkr import IBKRBroker
from data.execution.base import ExecutionCapabilities


def _infer_execution_capabilities(broker: BrokerBase) -> ExecutionCapabilities:
    if isinstance(broker, AlpacaBroker):
        return ExecutionCapabilities(
            supports_account=True,
            supports_positions=True,
            supports_stock_execution=True,
            supports_option_execution=True,
            supports_pnl=True,
        )

    if isinstance(broker, IBKRBroker):
        return ExecutionCapabilities(
            supports_account=True,
            supports_positions=True,
            supports_stock_execution=True,
            supports_option_execution=True,
            supports_pnl=True,
        )

    return ExecutionCapabilities(
        supports_account=True,
        supports_positions=True,
        supports_stock_execution=True,
        supports_option_execution=False,
        supports_pnl=True,
    )


execution_broker: BrokerBase = active_broker
execution_capabilities = _infer_execution_capabilities(execution_broker)
