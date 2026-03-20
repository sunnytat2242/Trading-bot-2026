from __future__ import annotations

from data.brokers.alpaca import AlpacaBroker
from data.brokers.ibkr import IBKRBroker
from data.execution import execution_broker
from data.market.base import MarketDataCapabilities
from data.market_data import market_data_pipeline


class BrokerBackedMarketDataProvider:
    """
    Compatibility facade that separates market-data responsibilities from
    execution-broker responsibilities without changing the current runtime path.
    """

    def __init__(self) -> None:
        self._pipeline = market_data_pipeline
        self._execution_broker = execution_broker
        self.capabilities = self._infer_capabilities()

    def _infer_capabilities(self) -> MarketDataCapabilities:
        if isinstance(self._execution_broker, AlpacaBroker):
            return MarketDataCapabilities(
                supports_scanner=True,
                supports_stock_snapshots=True,
                supports_option_chain=True,
                supports_live_greeks=False,
                supports_historical_bars=True,
            )

        if isinstance(self._execution_broker, IBKRBroker):
            return MarketDataCapabilities(
                supports_scanner=True,
                supports_stock_snapshots=True,
                supports_option_chain=True,
                supports_live_greeks=True,
                supports_historical_bars=True,
            )

        return MarketDataCapabilities(
            supports_scanner=False,
            supports_stock_snapshots=True,
            supports_option_chain=False,
            supports_live_greeks=False,
            supports_historical_bars=True,
        )

    @property
    def provider_name(self) -> str:
        return self._execution_broker.__class__.__name__.replace("Broker", "").lower()

    async def stage0_scanner_discovery(self) -> list[str]:
        return await self._pipeline.stage0_scanner_discovery()

    async def stage0_scanner_discovery_details(self) -> dict[str, object]:
        return await self._pipeline.stage0_scanner_discovery_details()

    async def stage1_snapshot_scan(self, tickers: list[str]) -> list[dict]:
        return await self._pipeline.stage1_snapshot_scan(tickers)

    async def get_option_chain(self, ticker: str):
        return await self._execution_broker.get_option_chain(ticker)

    async def get_snapshots(self, tickers: list[str]):
        return await self._execution_broker.get_snapshots(tickers)

    async def cancel_all_persistent(self) -> None:
        await self._pipeline.cancel_all_persistent()


market_data_provider = BrokerBackedMarketDataProvider()
