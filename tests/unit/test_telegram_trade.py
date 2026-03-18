from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from core.models import Bar, Regime, RiskState, Timeframe
from execution.order_manager import OrderResult
from strategy.ai_verdict import AIVerdictResult
from strategy.portfolio_constructor import AllocationResult
from strategy.signal_gate import GateResult

from scripts import telegram_bot as tb


def _make_bars(ticker: str, count: int = 260, close_start: float = 100.0) -> list[Bar]:
    now = datetime.now(timezone.utc)
    bars = []
    for idx in range(count):
        close = close_start + idx * 0.2
        bars.append(
            Bar(
                instrument_id=1,
                ticker=ticker,
                timeframe=Timeframe.D1,
                bar_time=now - timedelta(days=count - idx),
                open=close - 0.5,
                high=close + 1.0,
                low=close - 1.0,
                close=close,
                volume=1_000_000,
            )
        )
    return bars


class _FakeDB:
    async def fetch(self, query: str):
        if "gics_sector" in query:
            return [{"ticker": "AAPL", "gics_sector": "Technology"}]
        return []


@dataclass
class _FakeBroker:
    connected: bool = True

    @property
    def is_connected(self) -> bool:
        return self.connected

    async def connect(self) -> bool:
        self.connected = True
        return True

    async def get_account(self):
        return SimpleNamespace(equity=100_000.0)

    async def get_positions(self):
        return []

    async def get_snapshots(self, symbols: list[str]):
        return {symbols[0]: SimpleNamespace(last=125.0)}


@pytest.mark.asyncio
async def test_trade_blocks_when_market_not_tradeable(monkeypatch):
    monkeypatch.setattr(tb.settings, "trade_mode", "stocks")
    monkeypatch.setattr(tb.settings, "mode", "paper")
    monkeypatch.setattr(tb.market_clock, "is_tradeable", lambda: False)

    result = await tb._evaluate_trade_request("AAPL")

    assert result["ok"] is False
    assert result["stage"] == "clock"


@pytest.mark.asyncio
async def test_trade_returns_gate_failure_reason(monkeypatch):
    fake_broker = _FakeBroker()
    monkeypatch.setattr(tb, "active_broker", fake_broker)
    monkeypatch.setattr(tb, "db", _FakeDB())
    monkeypatch.setattr(tb.settings, "trade_mode", "stocks")
    monkeypatch.setattr(tb.settings, "mode", "paper")
    monkeypatch.setattr(tb.market_clock, "is_tradeable", lambda: True)
    monkeypatch.setattr(tb, "get_instrument", lambda ticker: _async_value({"instrument_id": 1, "ticker": ticker}))
    monkeypatch.setattr(tb, "load_bars", lambda instrument_id, ticker: _async_value(_make_bars(ticker)))
    monkeypatch.setattr(tb, "compute_technical_features", lambda bars: {
        "atr_14": 3.0,
        "rsi_14": 55.0,
        "macd_histogram": 0.3,
        "adx_14": 30.0,
        "volume_surge": 1.8,
    })
    monkeypatch.setattr(tb, "check_stage2", lambda bars: (True, []))
    monkeypatch.setattr(tb, "check_stage4", lambda bars: (False, ["not bearish"]))
    monkeypatch.setattr(tb, "_load_current_regime", lambda: _async_value((Regime.TRENDING, 18.0)))
    monkeypatch.setattr(tb, "_build_trade_risk_state", lambda: _async_value(RiskState(account_value=100_000.0)))
    monkeypatch.setattr(tb, "_enrich_trade_candidate", lambda ticker, price: _async_value({
        "ticker": ticker,
        "price": price,
        "news_headlines": [],
        "sentiment_score": 0.1,
        "analyst_consensus": {},
        "earnings_calendar": [],
    }))
    monkeypatch.setattr(tb.portfolio_constructor, "update_held_tickers", lambda tickers: None)
    monkeypatch.setattr(tb.portfolio_risk, "update_positions", lambda positions: None)
    monkeypatch.setattr(tb.signal_gate, "evaluate", lambda *args, **kwargs: _async_value(GateResult(
        passed=False,
        reason="blocked: portfolio_risk: duplicate ticker",
        checks_passed=["minervini_stage2"],
        checks_failed=["portfolio_risk: duplicate ticker"],
    )))

    result = await tb._evaluate_trade_request("AAPL")

    assert result["ok"] is False
    assert result["stage"] == "signal_gate"
    assert "duplicate ticker" in result["reason"]


@pytest.mark.asyncio
async def test_trade_executes_when_all_checks_pass(monkeypatch):
    fake_broker = _FakeBroker()
    monkeypatch.setattr(tb, "active_broker", fake_broker)
    monkeypatch.setattr(tb, "db", _FakeDB())
    monkeypatch.setattr(tb.settings, "trade_mode", "stocks")
    monkeypatch.setattr(tb.settings, "mode", "paper")
    monkeypatch.setattr(tb.settings.ai_verdict, "min_conviction", 50)
    monkeypatch.setattr(tb.market_clock, "is_tradeable", lambda: True)
    monkeypatch.setattr(tb, "get_instrument", lambda ticker: _async_value({"instrument_id": 1, "ticker": ticker}))
    monkeypatch.setattr(tb, "load_bars", lambda instrument_id, ticker: _async_value(_make_bars(ticker)))
    monkeypatch.setattr(tb, "compute_technical_features", lambda bars: {
        "atr_14": 4.0,
        "rsi_14": 58.0,
        "macd_histogram": 0.4,
        "adx_14": 28.0,
        "volume_surge": 2.0,
    })
    monkeypatch.setattr(tb, "check_stage2", lambda bars: (True, []))
    monkeypatch.setattr(tb, "check_stage4", lambda bars: (False, ["not bearish"]))
    monkeypatch.setattr(tb, "_load_current_regime", lambda: _async_value((Regime.TRENDING, 17.0)))
    monkeypatch.setattr(tb, "_build_trade_risk_state", lambda: _async_value(RiskState(account_value=100_000.0)))
    monkeypatch.setattr(tb, "_enrich_trade_candidate", lambda ticker, price: _async_value({
        "ticker": ticker,
        "price": price,
        "news_headlines": ["Momentum continues"],
        "sentiment_score": 0.5,
        "analyst_consensus": {"buy": 10},
        "earnings_calendar": [],
    }))
    monkeypatch.setattr(tb.portfolio_constructor, "update_held_tickers", lambda tickers: None)
    monkeypatch.setattr(tb.portfolio_risk, "update_positions", lambda positions: None)
    monkeypatch.setattr(tb.signal_gate, "evaluate", lambda *args, **kwargs: _async_value(GateResult(
        passed=True,
        reason="all checks passed",
        checks_passed=["minervini_stage2", "portfolio_risk"],
        checks_failed=[],
    )))
    monkeypatch.setattr(tb.ai_verdict, "evaluate", lambda **kwargs: _async_value(AIVerdictResult(
        conviction=72,
        recommendation="buy",
        reasoning="Trend and momentum align.",
        key_risk="market reversal",
    )))
    monkeypatch.setattr(tb.macro_filter, "check", lambda regime, vix, ticker: _async_value(SimpleNamespace(
        allowed=True,
        size_multiplier=1.0,
        reason="All macro checks passed",
    )))
    monkeypatch.setattr(tb.portfolio_constructor, "construct", lambda approved, risk_state, account_value: _async_value([
        AllocationResult(
            ticker="AAPL",
            signal=approved[0][0],
            ai_conviction=72,
            allocated_risk_budget=1000.0,
            rank_score=1.23,
            size_multiplier=1.0,
            reason="rank=1.23 conviction=72",
        )
    ]))
    monkeypatch.setattr(tb.order_manager, "execute_stock_entry", lambda signal, shares, current_price: _async_value(
        OrderResult(
            success=True,
            trade_id=42,
            fill_price=125.25,
            contracts=shares,
            slippage=0.25,
            action_taken="market",
            reason="filled",
        )
    ))

    result = await tb._evaluate_trade_request("AAPL")

    assert result["ok"] is True
    assert result["ticker"] == "AAPL"
    assert result["trade_id"] == 42
    assert result["shares"] == 80


async def _async_value(value):
    return value
