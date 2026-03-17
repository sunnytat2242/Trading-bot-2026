"""
Broker adapter package.

Public API — import from here, not from sub-modules:

    from data.brokers import active_broker
    from data.brokers import BrokerBase, BrokerCapabilityError
    from data.brokers import BrokerOrder, BrokerPosition, BrokerAccount, ...
"""

from data.brokers.base import (
    BrokerBase,
    BrokerCapabilityError,
    BrokerOrder,
    BrokerPosition,
    BrokerAccount,
    BrokerExecution,
    BrokerBar,
    BrokerQuote,
    BrokerTradeTick,
    BrokerSnapshot,
    ScannerResult,
    OptionContract,
    OptionSnapshot,
    PnLResult,
)
from data.brokers.factory import active_broker

__all__ = [
    "active_broker",
    "BrokerBase",
    "BrokerCapabilityError",
    "BrokerOrder",
    "BrokerPosition",
    "BrokerAccount",
    "BrokerExecution",
    "BrokerBar",
    "BrokerQuote",
    "BrokerTradeTick",
    "BrokerSnapshot",
    "ScannerResult",
    "OptionContract",
    "OptionSnapshot",
    "PnLResult",
]
