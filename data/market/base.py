from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class MarketDataCapabilities:
    supports_scanner: bool
    supports_stock_snapshots: bool
    supports_option_chain: bool
    supports_live_greeks: bool
    supports_historical_bars: bool
