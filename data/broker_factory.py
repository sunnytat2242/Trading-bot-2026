"""
Broker factory — creates and exposes the active_broker singleton.

Configuration (settings.yaml):

    broker: ibkr       # use IBKR for everything
    broker: alpaca     # use Alpaca (stock-only; options require ibkr)

The rest of the codebase imports active_broker from here and never
imports ibkr_connector or alpaca_connector directly.

    from data.broker_factory import active_broker

Backward-compat: settings.alpaca.enabled=True is treated as broker=alpaca
when settings.broker is absent.
"""

from __future__ import annotations

import logging

from config.settings import settings
from data.broker_base import BrokerBase

logger = logging.getLogger(__name__)


def _create_broker() -> BrokerBase:
    broker_name = getattr(settings, "broker", None)

    # Back-compat: if no `broker` key, derive from legacy alpaca.enabled flag
    if not broker_name:
        broker_name = "alpaca" if settings.alpaca.enabled else "ibkr"

    broker_name = broker_name.lower()

    if broker_name == "alpaca":
        from data.alpaca_broker import AlpacaBroker
        logger.info("Broker: Alpaca (stock-only; scanner limited; options via beta API)")
        return AlpacaBroker()

    if broker_name == "ibkr":
        from data.ibkr_broker import IBKRBroker
        logger.info("Broker: IBKR (full capabilities: scanner, options, Greeks)")
        return IBKRBroker()

    raise ValueError(
        f"Unknown broker '{broker_name}' in settings. "
        f"Valid values: 'ibkr', 'alpaca'."
    )


# ── Singleton ─────────────────────────────────────────────────────────────────
# Created once at import time. Everything imports from here.

active_broker: BrokerBase = _create_broker()
