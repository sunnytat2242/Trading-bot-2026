from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock

from core.models import OptionType
from data.brokers.base import BrokerBar, BrokerSnapshot, OptionContract, OptionSnapshot
from engines.options.direction import DirectionEngine
from engines.options.exits import ExitStrategy
from engines.options.models import DirectionDecision, MarketBias
from engines.options.monitoring import MonitoringEngine
from engines.options.scanning import ScanFilterEngine


def _make_bar(symbol: str, close: float, days_ago: int) -> BrokerBar:
    ts = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return BrokerBar(
        symbol=symbol,
        timestamp=ts,
        open=close - 1,
        high=close + 1,
        low=close - 2,
        close=close,
        volume=1_000_000,
    )


async def _make_direction_engine(spy_closes: list[float], qqq_closes: list[float]) -> DirectionEngine:
    broker = AsyncMock()
    broker.get_bars = AsyncMock(
        side_effect=[
            [_make_bar("SPY", close, len(spy_closes) - index) for index, close in enumerate(spy_closes)],
            [_make_bar("QQQ", close, len(qqq_closes) - index) for index, close in enumerate(qqq_closes)],
        ]
    )
    return DirectionEngine(broker)


async def test_direction_engine_returns_bullish_when_spy_and_qqq_trend_up():
    engine = await _make_direction_engine(
        spy_closes=[100 + i for i in range(25)],
        qqq_closes=[200 + i for i in range(25)],
    )

    result = await engine.assess()

    assert result.bias == MarketBias.BULLISH
    assert result.option_type == OptionType.CALL


async def test_scan_filter_engine_keeps_only_liquid_put_contracts():
    broker = AsyncMock()
    broker.get_snapshots = AsyncMock(
        return_value={
            "NVDA": BrokerSnapshot(symbol="NVDA", last=120.0, bid=119.9, ask=120.1, volume=2_000_000),
        }
    )
    broker.get_bars = AsyncMock(
        return_value=[_make_bar("NVDA", 160 - i, 60 - i) for i in range(60)]
    )
    broker.get_option_chain = AsyncMock(
        return_value=[
            OptionSnapshot(
                contract=OptionContract(
                    underlying="NVDA",
                    contract_id="NVDA260417P00115000",
                    expiry=date.today() + timedelta(days=14),
                    strike=115.0,
                    right="P",
                ),
                bid=2.4,
                ask=2.6,
                volume=500,
                open_interest=2_000,
                delta=-0.41,
            ),
            OptionSnapshot(
                contract=OptionContract(
                    underlying="NVDA",
                    contract_id="NVDA260417P00100000",
                    expiry=date.today() + timedelta(days=2),
                    strike=100.0,
                    right="P",
                ),
                bid=1.0,
                ask=1.8,
                volume=10,
                open_interest=50,
                delta=-0.10,
            ),
        ]
    )
    engine = ScanFilterEngine(broker)
    direction = DirectionDecision(bias=MarketBias.BEARISH, confidence=0.9, reasons=["market weak"])

    result = await engine.scan(["NVDA"], direction)

    assert len(result.candidates) == 1
    assert result.candidates[0].contract.contract_id == "NVDA260417P00115000"


async def test_scan_filter_engine_rejects_calls_when_underlying_setup_is_weak():
    broker = AsyncMock()
    broker.get_snapshots = AsyncMock(
        return_value={
            "AAPL": BrokerSnapshot(symbol="AAPL", last=120.0, bid=119.9, ask=120.1, volume=2_500_000),
        }
    )
    broker.get_bars = AsyncMock(
        return_value=[_make_bar("AAPL", 150 - i, 60 - i) for i in range(60)]
    )
    broker.get_option_chain = AsyncMock(
        return_value=[
            OptionSnapshot(
                contract=OptionContract(
                    underlying="AAPL",
                    contract_id="AAPL260417C00120000",
                    expiry=date.today() + timedelta(days=14),
                    strike=120.0,
                    right="C",
                ),
                bid=2.4,
                ask=2.5,
                volume=500,
                open_interest=2_000,
                delta=0.41,
            ),
        ]
    )
    engine = ScanFilterEngine(broker)
    direction = DirectionDecision(bias=MarketBias.BULLISH, confidence=0.9, reasons=["market strong"])

    result = await engine.scan(["AAPL"], direction)

    assert result.candidates == []
    assert "AAPL" in result.rejected


def test_exit_strategy_exits_profit_and_low_dte_positions():
    monitor = MonitoringEngine()
    strategy = ExitStrategy()

    profit_position = monitor.build_snapshot(
        trade_id=1,
        ticker="NVDA",
        option_type=OptionType.CALL,
        expiry=date.today() + timedelta(days=10),
        strike=120.0,
        contracts=1,
        entry_price=2.0,
        current_price=3.0,
        underlying_price=121.0,
        quote_time=datetime.now(timezone.utc),
        bid=2.9,
        ask=3.1,
    )
    low_dte_position = monitor.build_snapshot(
        trade_id=2,
        ticker="NVDA",
        option_type=OptionType.CALL,
        expiry=date.today() + timedelta(days=2),
        strike=120.0,
        contracts=1,
        entry_price=2.0,
        current_price=2.1,
        underlying_price=121.0,
        quote_time=datetime.now(timezone.utc),
        bid=2.0,
        ask=2.2,
    )

    assert strategy.decide(profit_position).reason == "take_profit"
    assert strategy.decide(low_dte_position).reason == "low_dte"
