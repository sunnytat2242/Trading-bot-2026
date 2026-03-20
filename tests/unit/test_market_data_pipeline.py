from __future__ import annotations

from types import SimpleNamespace

import pytest

from config.settings import settings
from data.market_data import MarketDataPipeline


class _FakeScannerResult:
    def __init__(self, symbol: str):
        self.symbol = symbol


class _FakeSnapshot:
    def __init__(self, symbol: str, last: float, bid: float, ask: float, volume: int):
        self.symbol = symbol
        self.last = last
        self.bid = bid
        self.ask = ask
        self.volume = volume
        self.spread = ask - bid


@pytest.mark.asyncio
async def test_stage0_prefers_ibkr_scanner_when_available(monkeypatch):
    pipeline = MarketDataPipeline()

    class _AnalysisBroker:
        async def scan(self, scan_type: str, number_of_rows: int):
            return [_FakeScannerResult("AAPL"), _FakeScannerResult("MSFT")]

    async def _analysis_broker():
        return _AnalysisBroker()

    monkeypatch.setattr(pipeline, "_get_ibkr_analysis_broker", _analysis_broker)

    class _ActiveBroker:
        async def scan(self, scan_type: str, number_of_rows: int):
            raise AssertionError("active_broker.scan should not be used when IBKR analysis is available")

    monkeypatch.setattr("data.market_data.active_broker", _ActiveBroker())

    tickers = await pipeline.stage0_scanner_discovery()

    assert "AAPL" in tickers
    assert "MSFT" in tickers


@pytest.mark.asyncio
async def test_stage0_scanner_details_include_per_source_counts(monkeypatch):
    pipeline = MarketDataPipeline()

    class _AnalysisBroker:
        async def scan(self, scan_type: str, number_of_rows: int):
            if scan_type == "TOP_PERC_GAIN":
                return [_FakeScannerResult("AAPL"), _FakeScannerResult("MSFT")]
            if scan_type == "HIGH_VS_13W_HL":
                return [_FakeScannerResult("AAPL"), _FakeScannerResult("NVDA")]
            if scan_type == "HOT_BY_VOLUME":
                return [_FakeScannerResult("TSLA")]
            return []

    async def _analysis_broker():
        return _AnalysisBroker()

    monkeypatch.setattr(pipeline, "_get_ibkr_analysis_broker", _analysis_broker)

    details = await pipeline.stage0_scanner_discovery_details()

    assert details["tickers"] == ["AAPL", "MSFT", "NVDA", "TSLA"]
    assert details["source_bucket_counts"] == {
        "top_perc_gain": 2,
        "high_vs_13w_hl": 2,
        "hot_by_volume": 1,
    }


@pytest.mark.asyncio
async def test_stage1_hybrid_uses_ibkr_then_alpaca_fallback(monkeypatch):
    pipeline = MarketDataPipeline()
    monkeypatch.setattr(pipeline, "_is_alpaca_execution_broker", lambda: True)

    class _AnalysisBroker:
        async def get_snapshots(self, symbols: list[str]):
            return {
                "AAPL": _FakeSnapshot("AAPL", 200.0, 199.9, 200.1, 1_000_000),
            }

    async def _analysis_broker():
        return _AnalysisBroker()

    monkeypatch.setattr(pipeline, "_get_ibkr_analysis_broker", _analysis_broker)
    monkeypatch.setattr(
        pipeline,
        "_stage1_alpaca",
        lambda tickers: _async_value([
            {
                "ticker": "MSFT",
                "last": 300.0,
                "bid": 299.9,
                "ask": 300.1,
                "volume": 2_000_000,
                "spread": 0.2,
            }
        ]),
    )

    rows = await pipeline.stage1_snapshot_scan(["AAPL", "MSFT"])

    assert [row["ticker"] for row in rows] == ["AAPL", "MSFT"]
    assert rows[0]["last"] == 200.0
    assert rows[0]["volume"] == 1_000_000
    assert rows[0]["spread"] == pytest.approx(0.2)
    assert rows[1]["last"] == 300.0
    assert rows[1]["volume"] == 2_000_000


@pytest.mark.asyncio
async def test_stage1_hybrid_scans_all_tickers_in_batches(monkeypatch):
    pipeline = MarketDataPipeline()
    original_scan_size = settings.ibkr.snapshot_scan_size
    settings.ibkr.snapshot_scan_size = 2

    calls: list[list[str]] = []

    class _AnalysisBroker:
        async def get_snapshots(self, symbols: list[str]):
            calls.append(list(symbols))
            return {
                symbols[0]: _FakeSnapshot(symbols[0], 200.0, 199.9, 200.1, 500_000),
            }

    async def _analysis_broker():
        return _AnalysisBroker()

    monkeypatch.setattr(pipeline, "_get_ibkr_analysis_broker", _analysis_broker)
    monkeypatch.setattr(
        pipeline,
        "_stage1_alpaca",
        lambda tickers: _async_value([
            {
                "ticker": ticker,
                "last": 300.0 + idx,
                "bid": 299.9 + idx,
                "ask": 300.1 + idx,
                "volume": 2_000_000,
                "spread": 0.2,
            }
            for idx, ticker in enumerate(tickers)
        ]),
    )

    try:
        rows = await pipeline.stage1_snapshot_scan(["AAPL", "MSFT", "NVDA", "TSLA", "SPY"])
    finally:
        settings.ibkr.snapshot_scan_size = original_scan_size

    assert calls == [["AAPL", "MSFT"], ["NVDA", "TSLA"], ["SPY"]]
    assert [row["ticker"] for row in rows] == ["AAPL", "MSFT", "NVDA", "TSLA", "SPY"]


@pytest.mark.asyncio
async def test_stage1_alpaca_scans_all_tickers_in_batches(monkeypatch):
    pipeline = MarketDataPipeline()
    original_scan_size = settings.ibkr.snapshot_scan_size
    settings.ibkr.snapshot_scan_size = 2

    calls: list[list[str]] = []

    class _ActiveBroker:
        async def get_snapshots(self, symbols: list[str]):
            calls.append(list(symbols))
            return {
                symbol: _FakeSnapshot(symbol, 100.0 + idx, 99.9 + idx, 100.1 + idx, 1_000_000)
                for idx, symbol in enumerate(symbols)
            }

    monkeypatch.setattr("data.market_data.active_broker", _ActiveBroker())

    try:
        rows = await pipeline._stage1_alpaca(["AAPL", "MSFT", "NVDA", "TSLA", "SPY"])
    finally:
        settings.ibkr.snapshot_scan_size = original_scan_size

    assert calls == [["AAPL", "MSFT"], ["NVDA", "TSLA"], ["SPY"]]
    assert [row["ticker"] for row in rows] == ["AAPL", "MSFT", "NVDA", "TSLA", "SPY"]


@pytest.mark.asyncio
async def test_stage1_alpaca_continues_after_batch_failure(monkeypatch):
    pipeline = MarketDataPipeline()
    original_scan_size = settings.ibkr.snapshot_scan_size
    settings.ibkr.snapshot_scan_size = 2

    calls: list[list[str]] = []

    class _ActiveBroker:
        async def get_snapshots(self, symbols: list[str]):
            calls.append(list(symbols))
            if symbols == ["AAPL", "MSFT"]:
                raise RuntimeError("temporary batch failure")
            return {
                symbol: _FakeSnapshot(symbol, 100.0 + idx, 99.9 + idx, 100.1 + idx, 1_000_000)
                for idx, symbol in enumerate(symbols)
            }

    monkeypatch.setattr("data.market_data.active_broker", _ActiveBroker())

    try:
        rows = await pipeline._stage1_alpaca(["AAPL", "MSFT", "NVDA", "TSLA"])
    finally:
        settings.ibkr.snapshot_scan_size = original_scan_size

    assert calls == [["AAPL", "MSFT"], ["NVDA", "TSLA"]]
    assert [row["ticker"] for row in rows] == ["NVDA", "TSLA"]


async def _async_value(value):
    return value
