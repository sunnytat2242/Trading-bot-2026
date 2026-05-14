from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest

import engines.index_reaction.runtime as runtime_module
from config.settings import IndexReactionConfig
from data.brokers.base import (
    BrokerBar,
    BrokerPosition,
    BrokerSnapshot,
    OptionContract,
    OptionSnapshot,
)
from engine.range_trend_regime import RangeTrendRegimeSnapshot
from engines.index_reaction.gamma_regime import classify_gamma_regime
from engines.index_reaction.models import (
    GammaRegimeSnapshot,
    IndexEntryDecision,
    IndexIronCorridorPlan,
    PriceZone,
    SessionPositioningSnapshot,
)
from engines.index_reaction.range_premium_engine import RangePremiumEvaluation
from engines.index_reaction.runtime import IndexReactionRuntime
from engines.options.models import OptionCandidate
from engines.zero_dte.models import OptionLegQuote, SessionPhase, StrategyCandidate, StrategyType
from services.uw_alert_artifact import persist_index_flow_records


class _StaticGammaProvider:
    def __init__(self, snapshot):
        self._snapshot = snapshot

    async def get_snapshot(self, *, symbol: str, price: float, as_of: datetime | None = None):
        _ = (symbol, price, as_of)
        return self._snapshot


class _ClosableProvider:
    def __init__(self):
        self.closed = False

    async def get_snapshot(self, *, symbol: str, price: float, as_of: datetime | None = None):
        _ = (symbol, price, as_of)
        return None

    async def close(self):
        self.closed = True


def _stub_kill_switch_safe(broker: AsyncMock, *, equity: float = 100_000.0) -> AsyncMock:
    """Add the get_pnl/get_account stubs the index_reaction kill switch needs.

    Tests that build a runtime with ``broker=AsyncMock()`` get a mock whose
    method-call defaults are not valid PnLResult/Account objects, so the
    kill switch's ``evaluate()`` fails — and now (post Codex review) that
    fails closed and short-circuits the rest of the corridor pipeline. Tests
    asserting on downstream gates (confidence, fallback compression, bias)
    must therefore install benign stubs here so the kill switch passes.
    """
    broker.get_pnl = AsyncMock(
        return_value=SimpleNamespace(daily_realized_pnl=0.0, daily_unrealized_pnl=0.0)
    )
    broker.get_account = AsyncMock(return_value=SimpleNamespace(equity=equity))
    return broker


def _make_snapshot() -> SessionPositioningSnapshot:
    return SessionPositioningSnapshot(
        symbol="SPY",
        created_at=datetime(2026, 3, 31, 12, 0, tzinfo=UTC),
        valid_until=datetime(2026, 4, 1, 20, 0, tzinfo=UTC),
        state="bullish_pressure",
        confidence=0.8,
        pressure_score=6.0,
        bullish_flow_score=8.0,
        bearish_flow_score=2.0,
        support_zones=(
            PriceZone(
                level=508.0,
                strength=0.7,
                score=4.0,
                hit_count=2,
                kind="support",
                dominant_bias="bullish",
            ),
        ),
        resistance_zones=(
            PriceZone(
                level=510.0,
                strength=0.8,
                score=5.0,
                hit_count=2,
                kind="resistance",
                dominant_bias="bullish",
            ),
        ),
    )


def _make_bar(close: float, volume: int, minutes_ago: int) -> BrokerBar:
    return BrokerBar(
        symbol="SPY",
        timestamp=datetime.now(UTC) - timedelta(minutes=minutes_ago),
        open=close - 0.1,
        high=close + 0.1,
        low=close - 0.2,
        close=close,
        volume=volume,
    )


def _make_bar_at(base_time: datetime, close: float, volume: int, minutes_ago: int) -> BrokerBar:
    return BrokerBar(
        symbol="SPY",
        timestamp=base_time - timedelta(minutes=minutes_ago),
        open=close - 0.1,
        high=close + 0.1,
        low=close - 0.2,
        close=close,
        volume=volume,
    )


def _make_candidate() -> OptionCandidate:
    return _make_candidate_contract(strike=510.0, expiry_days=14, score=0.85)


def _make_candidate_contract(
    *,
    strike: float,
    expiry_days: int,
    score: float = 0.85,
    right: str = "C",
    bid: float | None = None,
    ask: float | None = None,
    delta: float = 0.42,
    volume: int = 800,
) -> OptionCandidate:
    contract = OptionContract(
        underlying="SPY",
        contract_id=(
            f"SPY{(date.today() + timedelta(days=expiry_days)).strftime('%y%m%d')}"
            f"{right}{int(strike * 1000):08d}"
        ),
        expiry=date.today() + timedelta(days=expiry_days),
        strike=strike,
        right=right,
    )
    snapshot = OptionSnapshot(
        contract=contract,
        timestamp=datetime.now(UTC),
        bid=4.8 if bid is None else bid,
        ask=5.0 if ask is None else ask,
        last=4.9,
        volume=volume,
        open_interest=2000,
        delta=delta,
        gamma=0.03,
        theta=-0.08,
        vega=0.12,
        iv=0.20,
    )
    return OptionCandidate(
        ticker="SPY",
        contract=contract,
        snapshot=snapshot,
        underlying_price=510.6,
        score=score,
        reasons=["bullish_breakout_confirmed"],
    )


def _make_chain_snapshot(
    *,
    underlying: str,
    expiry: date,
    strike: float,
    right: str,
    bid: float,
    ask: float,
    delta: float,
) -> OptionSnapshot:
    contract = OptionContract(
        underlying=underlying,
        contract_id=f"{underlying}{expiry.strftime('%y%m%d')}{right}{int(strike * 1000):08d}",
        expiry=expiry,
        strike=strike,
        right=right,
    )
    return OptionSnapshot(
        contract=contract,
        timestamp=datetime(2026, 3, 31, 14, 0, tzinfo=UTC),
        bid=bid,
        ask=ask,
        last=round((bid + ask) / 2.0, 2),
        volume=1200,
        open_interest=2500,
        delta=delta,
        gamma=0.02,
        theta=-0.04,
        vega=0.08,
        iv=0.18,
    )


def _make_open_corridor_candidate_data(
    *,
    symbol: str = "SPY",
    expiry: date = date(2026, 4, 13),
    lower_bound: float = 678.0,
    upper_bound: float = 683.0,
) -> dict:
    return {
        "candidate": {
            "trade_id": "index_reaction_trade_1",
            "symbol": symbol,
            "metadata": {
                "engine": "index_reaction",
                "source_symbol": "SPY",
                "projected_range": {
                    "lower_bound": lower_bound,
                    "upper_bound": upper_bound,
                    "midpoint": round((lower_bound + upper_bound) / 2.0, 2),
                    "directional_bias": "neutral",
                    "confidence": 0.72,
                },
            },
        },
        "legs": [
            {
                "leg_id": "short_put",
                "action": "SELL",
                "right_type": "PUT",
                "strike": 677.0,
                "expiry": expiry,
                "quantity": 3,
                "option_symbol": f"{symbol}{expiry.strftime('%y%m%d')}P00677000",
            },
            {
                "leg_id": "long_put",
                "action": "BUY",
                "right_type": "PUT",
                "strike": 675.0,
                "expiry": expiry,
                "quantity": 3,
                "option_symbol": f"{symbol}{expiry.strftime('%y%m%d')}P00675000",
            },
            {
                "leg_id": "short_call",
                "action": "SELL",
                "right_type": "CALL",
                "strike": 684.0,
                "expiry": expiry,
                "quantity": 3,
                "option_symbol": f"{symbol}{expiry.strftime('%y%m%d')}C00684000",
            },
            {
                "leg_id": "long_call",
                "action": "BUY",
                "right_type": "CALL",
                "strike": 686.0,
                "expiry": expiry,
                "quantity": 3,
                "option_symbol": f"{symbol}{expiry.strftime('%y%m%d')}C00686000",
            },
        ],
    }


def _make_open_corridor_position_row(
    *,
    symbol: str = "SPY",
    entry_credit: float = 48.0,
    current_pnl: float | None = None,
    current_debit_to_close: float | None = None,
) -> dict:
    return {
        "trade_id": "index_reaction_trade_1",
        "candidate_id": "index_reaction_candidate_1",
        "symbol": symbol,
        "strategy_type": "iron_condor_0dte",
        "status": "open",
        "opened_at": datetime(2026, 4, 13, 15, 0, tzinfo=UTC),
        "entry_credit": entry_credit,
        "current_debit_to_close": current_debit_to_close,
        "current_pnl": current_pnl,
    }


def _make_corridor_candidate(
    *,
    symbol: str = "SPY",
    expiry: date = date(2026, 4, 16),
    quantity: int = 9,
) -> StrategyCandidate:
    return StrategyCandidate(
        candidate_id="index_reaction_candidate_test",
        trade_id="index_reaction_trade_test",
        strategy=StrategyType.IRON_CONDOR_0DTE,
        symbol=symbol,
        snapshot_time=datetime(2026, 4, 16, 14, 57, tzinfo=UTC),
        session_phase=SessionPhase.PRIMARY_ENTRY_WINDOW,
        legs=[
            OptionLegQuote(
                leg_id="long_put",
                action="BUY",
                right="PUT",
                strike=675.0,
                expiry=expiry,
                quantity=quantity,
                bid=0.08,
                ask=0.10,
                mid=0.09,
            ),
            OptionLegQuote(
                leg_id="long_call",
                action="BUY",
                right="CALL",
                strike=707.0,
                expiry=expiry,
                quantity=quantity,
                bid=0.08,
                ask=0.10,
                mid=0.09,
            ),
            OptionLegQuote(
                leg_id="short_put",
                action="SELL",
                right="PUT",
                strike=680.0,
                expiry=expiry,
                quantity=quantity,
                bid=0.40,
                ask=0.42,
                mid=0.41,
            ),
            OptionLegQuote(
                leg_id="short_call",
                action="SELL",
                right="CALL",
                strike=702.0,
                expiry=expiry,
                quantity=quantity,
                bid=0.40,
                ask=0.42,
                mid=0.41,
            ),
        ],
        entry_net_credit=0.60,
        width_points=5.0,
        max_loss=440.0,
        reason_codes=["test_corridor"],
    )


def _make_call_heavy_corridor_candidate(
    *,
    symbol: str = "SPY",
    expiry: date = date(2026, 4, 24),
    quantity: int = 20,
) -> StrategyCandidate:
    candidate = _make_corridor_candidate(symbol=symbol, expiry=expiry, quantity=quantity)
    candidate.legs = [
        leg.model_copy(update={"bid": 0.06, "ask": 0.07, "mid": 0.065})
        if leg.leg_id == "long_put"
        else leg.model_copy(update={"bid": 0.14, "ask": 0.15, "mid": 0.145})
        if leg.leg_id == "short_put"
        else leg.model_copy(update={"bid": 0.07, "ask": 0.08, "mid": 0.075})
        if leg.leg_id == "long_call"
        else leg.model_copy(update={"bid": 0.72, "ask": 0.74, "mid": 0.73})
        if leg.leg_id == "short_call"
        else leg
        for leg in candidate.legs
    ]
    candidate.entry_net_credit = 0.71
    candidate.max_loss = 429.0
    return candidate


def _write_morning_bias(
    path: Path,
    *,
    trading_day: date,
    direction: str,
    confidence: str = "medium",
    uw_actionable: bool = False,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "date": trading_day.isoformat(),
                "generated_at": datetime.combine(trading_day, datetime.min.time(), UTC).isoformat(),
                "direction": direction,
                "confidence": confidence,
                "score": 2.7 if direction == "bullish" else 0.0,
                "component_scores": {"macro": 2.0, "news": 0.7, "uw": 0.0},
                "drivers": ["test"],
                "uw_actionable": uw_actionable,
            }
        ),
        encoding="utf-8",
    )


def _make_corridor_plan(*, symbol: str = "SPY") -> IndexIronCorridorPlan:
    return IndexIronCorridorPlan(
        underlying_symbol=symbol,
        execution_symbol=symbol,
        as_of=datetime(2026, 4, 24, 13, 46, tzinfo=UTC),
        expiry=date(2026, 4, 24),
        price=713.2,
        lower_bound=700.66,
        upper_bound=711.10,
        midpoint=705.88,
        directional_bias="neutral",
        confidence=0.51,
        wing_width_points=5.0,
        target_credit_floor=0.25,
        support_reference=700.66,
        resistance_reference=711.10,
        gamma_regime="trend",
        reasons=("test_corridor",),
    )


def _alpaca_http_error(status_code: int, body: str) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://paper-api.alpaca.markets/v2/orders")
    response = httpx.Response(status_code, request=request, text=body)
    return httpx.HTTPStatusError(
        f"Client error '{status_code}' for url '{request.url}'",
        request=request,
        response=response,
    )


def _make_range_trend_regime(regime: str) -> RangeTrendRegimeSnapshot:
    return RangeTrendRegimeSnapshot(
        regime=regime,
        range_high=512.0,
        range_low=508.0,
        atr_ratio=0.75 if regime == "range" else 1.15,
        ma_slope=0.003 if regime == "trend" else 0.0001,
        support_touches=3 if regime == "range" else 1,
        resistance_touches=3 if regime == "range" else 1,
        structure_flat=regime == "range",
        vol_compressed=regime == "range",
        is_trending=regime == "trend",
        breakout_up=regime == "trend",
        breakout_down=False,
        bar_count=30,
    )


@pytest.mark.asyncio
async def test_runtime_builds_and_loads_snapshot_artifact(tmp_path: Path):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        min_flow_premium=5_000_000.0,
    )
    broker = AsyncMock()
    broker.get_snapshots = AsyncMock(
        return_value={
            "SPY": BrokerSnapshot(symbol="SPY", last=510.0, bid=509.9, ask=510.1, volume=1_000_000)
        }
    )
    broker.get_bars = AsyncMock()
    uw_client = AsyncMock()
    uw_client.get_flow_alerts = AsyncMock(
        return_value=[
            {
                "ticker": "SPY",
                "type": "call",
                "strike": 512.0,
                "total_premium": 12_000_000.0,
                "side": "ask",
                "volume": 3000,
                "open_interest": 1000,
                "expiration": "2026-04-04",
                "created_at": "2026-03-31T08:15:00Z",
            }
        ]
    )
    uw_client.get_market_tide = AsyncMock(return_value=[])
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=broker,
        uw_client=uw_client,
        shared_flow_hydrator=AsyncMock(return_value=0),
    )

    built = await runtime.build_and_persist_snapshots(now=datetime(2026, 3, 31, 13, 30, tzinfo=UTC))
    loaded = runtime.load_snapshots(now=datetime(2026, 3, 31, 14, 0, tzinfo=UTC))

    assert "SPY" in built
    assert "SPY" in loaded
    assert loaded["SPY"].state == built["SPY"].state
    assert loaded["SPY"].resistance_zones
    uw_client.get_flow_alerts.assert_awaited_once()


@pytest.mark.asyncio
async def test_runtime_builds_spy_snapshot_from_spx_context_rows(tmp_path: Path):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        spy_context_symbols=("SPX", "SPXW"),
        snapshot_directory=str(tmp_path),
        min_flow_premium=5_000_000.0,
    )
    broker = AsyncMock()
    broker.get_snapshots = AsyncMock(
        return_value={
            "SPY": BrokerSnapshot(symbol="SPY", last=510.0, bid=509.9, ask=510.1, volume=1_000_000)
        }
    )
    uw_client = AsyncMock()
    uw_client.get_flow_alerts = AsyncMock(
        return_value=[
            {
                "ticker": "SPX",
                "type": "put",
                "strike": 5050.0,
                "total_premium": 25_000_000.0,
                "side": "ask",
                "volume": 2200,
                "open_interest": 800,
                "expiration": "2026-04-04",
                "created_at": "2026-03-31T08:15:00Z",
            }
        ]
    )
    uw_client.get_market_tide = AsyncMock(return_value=[])
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=broker,
        uw_client=uw_client,
        shared_flow_hydrator=AsyncMock(return_value=0),
    )

    built = await runtime.build_and_persist_snapshots(now=datetime(2026, 3, 31, 13, 30, tzinfo=UTC))

    assert "SPY" in built
    assert built["SPY"].source_flow_count == 1
    assert built["SPY"].bearish_flow_score > 0
    assert any(abs(zone.level - 505.0) < 0.25 for zone in built["SPY"].support_zones)


@pytest.mark.asyncio
async def test_runtime_filters_postmarket_rows_from_snapshot_build(tmp_path: Path):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        min_flow_premium=100_000.0,
        snapshot_actionable_sessions=("regular",),
    )
    broker = AsyncMock()
    broker.get_snapshots = AsyncMock(
        return_value={
            "SPY": BrokerSnapshot(symbol="SPY", last=510.0, bid=509.9, ask=510.1, volume=1_000_000)
        }
    )
    broker.get_bars = AsyncMock(return_value=[])
    uw_client = AsyncMock()
    uw_client.get_market_tide = AsyncMock(return_value=[])
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=broker,
        uw_client=uw_client,
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    persist_index_flow_records(
        [
            {
                "ticker": "SPY",
                "type": "call",
                "strike": 512.0,
                "total_premium": 500_000.0,
                "side": "ask",
                "volume": 3000,
                "open_interest": 1000,
                "expiration": "2026-04-04",
                "created_at": "2026-03-31T20:30:00Z",
            }
        ],
        config=cfg,
    )

    built = await runtime.build_and_persist_snapshots(now=datetime(2026, 3, 31, 21, 0, tzinfo=UTC))

    assert "SPY" in built
    assert built["SPY"].source_rows_considered == 0
    assert built["SPY"].source_flow_count == 0
    assert built["SPY"].support_zones == ()
    assert built["SPY"].resistance_zones == ()
    assert built["SPY"].state == "neutral"


@pytest.mark.asyncio
async def test_runtime_applies_fallback_structure_when_no_flow_zones(tmp_path: Path):
    cfg = IndexReactionConfig(
        symbols=("QQQ",),
        snapshot_directory=str(tmp_path),
        min_flow_premium=5_000_000.0,
    )
    broker = AsyncMock()
    broker.get_snapshots = AsyncMock(
        return_value={
            "QQQ": BrokerSnapshot(symbol="QQQ", last=440.0, bid=439.9, ask=440.1, volume=900_000)
        }
    )
    broker.get_bars = AsyncMock(
        return_value=[
            BrokerBar(
                symbol="QQQ",
                timestamp=datetime(2026, 3, 28, 20, 0, tzinfo=UTC),
                open=432.0,
                high=438.0,
                low=430.0,
                close=436.0,
                volume=1_000_000,
            ),
            BrokerBar(
                symbol="QQQ",
                timestamp=datetime(2026, 3, 30, 20, 0, tzinfo=UTC),
                open=436.0,
                high=445.0,
                low=434.0,
                close=441.0,
                volume=1_200_000,
            ),
        ]
    )
    uw_client = AsyncMock()
    uw_client.get_market_tide = AsyncMock(return_value=[])
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=broker,
        uw_client=uw_client,
        shared_flow_hydrator=AsyncMock(return_value=0),
    )

    built = await runtime.build_and_persist_snapshots(now=datetime(2026, 3, 31, 13, 30, tzinfo=UTC))

    assert "QQQ" in built
    assert built["QQQ"].state == "compression"
    assert built["QQQ"].support_zones
    assert built["QQQ"].resistance_zones
    # pd_low=434.0 and S1=435.0 merge to ~434.5; pd_high=445.0 and R1=446.0 merge to ~445.5
    assert any(abs(zone.level - 434.0) < 0.75 for zone in built["QQQ"].support_zones)
    assert any(abs(zone.level - 445.0) < 0.75 for zone in built["QQQ"].resistance_zones)


@pytest.mark.asyncio
async def test_runtime_blocks_spy_entries_during_transition_regime(
    tmp_path: Path, caplog, monkeypatch
):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        gamma_provider="none",
        dry_run=True,
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(return_value=_make_candidate()),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    runtime.build_and_persist_snapshots = AsyncMock(return_value={"SPY": _make_snapshot()})
    runtime._manage_open_corridor_positions = AsyncMock(return_value=set())
    runtime._open_position_underlyings = AsyncMock(return_value=set())
    runtime._fetch_recent_bars = AsyncMock(return_value=[_make_bar(510.0, 1_000, 0)])
    runtime._overlay_shared_intraday_alerts = lambda **kwargs: kwargs["positioning"]
    runtime._maybe_log_gamma_staleness = lambda **kwargs: []
    runtime._is_gamma_expired = lambda **kwargs: False
    runtime._broker.get_snapshots = AsyncMock(
        return_value={
            "SPY": BrokerSnapshot(symbol="SPY", last=510.0, bid=509.9, ask=510.1, volume=1_000_000)
        }
    )
    preview_mock = AsyncMock()
    execute_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(runtime, "_preview_iron_corridor_candidate", preview_mock)
    monkeypatch.setattr(runtime, "execute_decision", execute_mock)
    monkeypatch.setattr(
        runtime_module,
        "classify_range_trend_regime",
        lambda **kwargs: _make_range_trend_regime("transition"),
    )
    monkeypatch.setattr(
        runtime_module,
        "explain_index_entry_trigger",
        lambda **kwargs: pytest.fail("momentum trigger should not run in transition"),
    )

    with caplog.at_level("INFO"):
        decisions = await runtime.run_cycle(
            now=datetime(2026, 3, 31, 14, 0, tzinfo=UTC),
            dry_run=True,
        )

    assert decisions == []
    preview_mock.assert_not_awaited()
    execute_mock.assert_not_awaited()
    assert "transition_no_trade" in caplog.text


@pytest.mark.asyncio
async def test_runtime_routes_spy_range_regime_to_corridor_only(tmp_path: Path, monkeypatch):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        gamma_provider="none",
        dry_run=True,
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(return_value=_make_candidate()),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    runtime.build_and_persist_snapshots = AsyncMock(return_value={"SPY": _make_snapshot()})
    runtime._manage_open_corridor_positions = AsyncMock(return_value=set())
    runtime._open_position_underlyings = AsyncMock(return_value=set())
    runtime._fetch_recent_bars = AsyncMock(return_value=[_make_bar(510.0, 1_000, 0)])
    runtime._overlay_shared_intraday_alerts = lambda **kwargs: kwargs["positioning"]
    runtime._maybe_log_gamma_staleness = lambda **kwargs: []
    runtime._is_gamma_expired = lambda **kwargs: False
    runtime._broker.get_snapshots = AsyncMock(
        return_value={
            "SPY": BrokerSnapshot(symbol="SPY", last=510.0, bid=509.9, ask=510.1, volume=1_000_000)
        }
    )

    async def preview_corridor(**kwargs):
        runtime._last_corridor_candidate_by_symbol["SPY"] = _make_corridor_candidate(symbol="SPY")
        runtime._last_corridor_plan_by_symbol["SPY"] = IndexIronCorridorPlan(
            underlying_symbol="SPY",
            execution_symbol="SPY",
            as_of=datetime(2026, 3, 31, 14, 0, tzinfo=UTC),
            expiry=date(2026, 3, 31),
            price=510.0,
            lower_bound=508.0,
            upper_bound=512.0,
            midpoint=510.0,
            directional_bias="neutral",
            confidence=0.7,
            wing_width_points=5.0,
            target_credit_floor=0.70,
        )

    preview_mock = AsyncMock(side_effect=preview_corridor)
    execute_corridor_mock = AsyncMock()
    monkeypatch.setattr(runtime, "_preview_iron_corridor_candidate", preview_mock)
    monkeypatch.setattr(runtime, "_execute_iron_corridor_candidate", execute_corridor_mock)
    monkeypatch.setattr(
        runtime_module,
        "classify_range_trend_regime",
        lambda **kwargs: _make_range_trend_regime("range"),
    )
    monkeypatch.setattr(
        runtime_module,
        "explain_index_entry_trigger",
        lambda **kwargs: pytest.fail("momentum trigger should not run for range corridor"),
    )

    decisions = await runtime.run_cycle(
        now=datetime(2026, 3, 31, 14, 0, tzinfo=UTC),
        dry_run=True,
    )

    assert decisions == []
    preview_mock.assert_awaited_once()
    execute_corridor_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_runtime_routes_enabled_range_premium_without_legacy_corridor(
    tmp_path: Path, monkeypatch
):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        gamma_provider="none",
        dry_run=False,
        intraday_snapshot_times=(),
        range_premium_enabled=True,
        range_premium_paper_only=True,
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(return_value=_make_candidate()),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    runtime.build_and_persist_snapshots = AsyncMock(
        return_value={"SPY": replace(_make_snapshot(), state="compression")}
    )
    runtime._manage_open_corridor_positions = AsyncMock(return_value=set())
    runtime._open_position_underlyings = AsyncMock(return_value=set())
    runtime._fetch_recent_bars = AsyncMock(return_value=[_make_bar(510.0, 1_000, 0)])
    runtime._overlay_shared_intraday_alerts = lambda **kwargs: kwargs["positioning"]
    runtime._maybe_log_gamma_staleness = lambda **kwargs: []
    runtime._is_gamma_expired = lambda **kwargs: False
    runtime._broker.get_snapshots = AsyncMock(
        return_value={
            "SPY": BrokerSnapshot(symbol="SPY", last=510.0, bid=509.9, ask=510.1, volume=1_000_000)
        }
    )
    runtime._broker.get_option_chain = AsyncMock(return_value=[])
    preview_mock = AsyncMock()
    execute_corridor_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(runtime, "_preview_iron_corridor_candidate", preview_mock)
    monkeypatch.setattr(runtime, "_execute_iron_corridor_candidate", execute_corridor_mock)
    monkeypatch.setattr(
        runtime_module,
        "classify_range_trend_regime",
        lambda **kwargs: _make_range_trend_regime("range"),
    )
    monkeypatch.setattr(
        runtime_module,
        "evaluate_range_premium_trade",
        lambda **kwargs: RangePremiumEvaluation(
            evaluated=True,
            qualified=True,
            reject_reason=None,
            range_confidence=0.82,
            lower_bound=508.0,
            upper_bound=512.0,
            midpoint=510.0,
            range_width=4.0,
            structure_type="iron_condor",
            paper_only=True,
            reason_codes=("range_premium",),
            plan=IndexIronCorridorPlan(
                underlying_symbol="SPY",
                execution_symbol="SPY",
                as_of=datetime(2026, 3, 31, 14, 0, tzinfo=UTC),
                expiry=date(2026, 3, 31),
                price=510.0,
                lower_bound=508.0,
                upper_bound=512.0,
                midpoint=510.0,
                directional_bias="neutral",
                confidence=0.82,
                wing_width_points=5.0,
                target_credit_floor=0.30,
            ),
            candidate=_make_corridor_candidate(symbol="SPY"),
        ),
    )

    decisions = await runtime.run_cycle(
        now=datetime(2026, 3, 31, 14, 0, tzinfo=UTC),
        dry_run=False,
    )

    assert decisions == []
    preview_mock.assert_not_awaited()
    execute_corridor_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_runtime_blocks_directional_trade_when_regime_is_range(
    tmp_path: Path, caplog, monkeypatch
):
    cfg = IndexReactionConfig(
        symbols=("QQQ",),
        snapshot_directory=str(tmp_path),
        gamma_provider="none",
        dry_run=True,
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(return_value=_make_candidate()),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    runtime.build_and_persist_snapshots = AsyncMock(
        return_value={"QQQ": replace(_make_snapshot(), symbol="QQQ")}
    )
    runtime._manage_open_corridor_positions = AsyncMock(return_value=set())
    runtime._open_position_underlyings = AsyncMock(return_value=set())
    runtime._fetch_recent_bars = AsyncMock(return_value=[_make_bar(510.0, 1_000, 0)])
    runtime._overlay_shared_intraday_alerts = lambda **kwargs: kwargs["positioning"]
    runtime._maybe_log_gamma_staleness = lambda **kwargs: []
    runtime._is_gamma_expired = lambda **kwargs: False
    runtime._broker.get_snapshots = AsyncMock(
        return_value={
            "QQQ": BrokerSnapshot(symbol="QQQ", last=510.0, bid=509.9, ask=510.1, volume=1_000_000)
        }
    )
    execute_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(runtime, "execute_decision", execute_mock)
    monkeypatch.setattr(
        runtime_module,
        "classify_range_trend_regime",
        lambda **kwargs: _make_range_trend_regime("range"),
    )
    monkeypatch.setattr(
        runtime_module,
        "explain_index_entry_trigger",
        lambda **kwargs: pytest.fail("momentum trigger should not run in range regime"),
    )

    with caplog.at_level("INFO"):
        decisions = await runtime.run_cycle(
            now=datetime(2026, 3, 31, 14, 0, tzinfo=UTC),
            dry_run=True,
        )

    assert decisions == []
    execute_mock.assert_not_awaited()
    assert "range_blocks_momentum" in caplog.text


@pytest.mark.asyncio
async def test_runtime_allows_spy_directional_trade_when_regime_is_trend(
    tmp_path: Path, monkeypatch
):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        gamma_provider="none",
        dry_run=True,
        allow_price_action_fallback=True,
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(return_value=_make_candidate()),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    trend_snapshot = replace(_make_snapshot(), actionable_flow_count=0)
    runtime.build_and_persist_snapshots = AsyncMock(return_value={"SPY": trend_snapshot})
    runtime._manage_open_corridor_positions = AsyncMock(return_value=set())
    runtime._open_position_underlyings = AsyncMock(return_value=set())
    runtime._fetch_recent_bars = AsyncMock(return_value=[_make_bar(510.0, 1_000, 0)])
    runtime._overlay_shared_intraday_alerts = lambda **kwargs: kwargs["positioning"]
    runtime._maybe_log_gamma_staleness = lambda **kwargs: []
    runtime._is_gamma_expired = lambda **kwargs: False
    runtime._broker.get_snapshots = AsyncMock(
        return_value={
            "SPY": BrokerSnapshot(symbol="SPY", last=510.5, bid=510.4, ask=510.6, volume=1_000_000)
        }
    )
    preview_mock = AsyncMock()
    execute_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(runtime, "_preview_iron_corridor_candidate", preview_mock)
    monkeypatch.setattr(runtime, "execute_decision", execute_mock)
    monkeypatch.setattr(
        runtime_module,
        "classify_range_trend_regime",
        lambda **kwargs: _make_range_trend_regime("trend"),
    )
    monkeypatch.setattr(
        runtime_module,
        "explain_index_entry_trigger",
        lambda **kwargs: (
            IndexEntryDecision(
                symbol="SPY",
                decision="buy_call",
                reason="trend_breakout",
                option_type="call",
                reference_level=510.0,
                snapshot_state="bullish_pressure",
                gamma_regime="unavailable",
                confidence=0.75,
            ),
            ["trend_breakout"],
        ),
    )

    decisions = await runtime.run_cycle(
        now=datetime(2026, 3, 31, 14, 0, tzinfo=UTC),
        dry_run=True,
    )

    assert len(decisions) == 1
    assert decisions[0].symbol == "SPY"
    preview_mock.assert_not_awaited()
    execute_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_runtime_run_cycle_executes_dry_run_entry(tmp_path: Path, monkeypatch):
    # Use QQQ (no corridor policy) so this test exercises the single-leg
    # directional path.  SPY now exclusively uses the iron corridor route.
    cfg = IndexReactionConfig(
        symbols=("QQQ",),
        snapshot_directory=str(tmp_path),
        allow_trading_without_gamma=False,
        gamma_provider="none",
        dry_run=True,
        entry_start_time="09:30",
        entry_end_time="15:30",
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(
            classify_gamma_regime(
                symbol="QQQ",
                price=510.6,
                flip_level=509.0,
                gex_sign="negative",
                gex_magnitude=4.0,
                nearest_wall=520.0,
                as_of=datetime(2026, 3, 31, 14, 0, tzinfo=UTC),
                config=cfg,
            )
        ),
        candidate_selector=AsyncMock(return_value=_make_candidate()),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    persist_index_flow_records(
        [
            {
                "ticker": "QQQ",
                "type": "call",
                "strike": 510.0,
                "total_premium": 12_000_000.0,
                "side": "ask",
                "volume": 3000,
                "open_interest": 1000,
                "expiration": "2026-04-04",
                "created_at": "2026-03-31T08:15:00Z",
            }
        ],
        config=cfg,
    )
    runtime._uw_client.get_market_tide = AsyncMock(return_value=[])
    runtime._broker.get_account = AsyncMock(
        return_value=type("Account", (), {"equity": 50_000.0})()
    )
    runtime._broker.get_snapshots = AsyncMock(
        side_effect=[
            {
                "QQQ": BrokerSnapshot(
                    symbol="QQQ", last=509.5, bid=509.4, ask=509.6, volume=1_200_000
                )
            },
            {
                "QQQ": BrokerSnapshot(
                    symbol="QQQ", last=510.6, bid=510.5, ask=510.7, volume=1_500_000
                )
            },
        ]
    )
    runtime._broker.get_bars = AsyncMock(
        return_value=[
            _make_bar_at(datetime(2026, 3, 31, 14, 0, tzinfo=UTC), 509.7, 1000, 3),
            _make_bar_at(datetime(2026, 3, 31, 14, 0, tzinfo=UTC), 509.8, 1200, 2),
            _make_bar_at(datetime(2026, 3, 31, 14, 0, tzinfo=UTC), 510.2, 2200, 1),
            _make_bar_at(datetime(2026, 3, 31, 14, 0, tzinfo=UTC), 510.5, 2600, 0),
        ]
    )
    monkeypatch.setattr(
        runtime_module,
        "classify_range_trend_regime",
        lambda **kwargs: _make_range_trend_regime("trend"),
    )

    runtime._uw_client.get_flow_alerts = AsyncMock(
        return_value=[
            {
                "ticker": "QQQ",
                "type": "call",
                "strike": 510.0,
                "total_premium": 12_000_000.0,
                "side": "ask",
                "volume": 3000,
                "open_interest": 1000,
                "expiration": "2026-04-04",
                "created_at": "2026-03-31T08:15:00Z",
            }
        ]
    )
    decisions = await runtime.run_cycle(now=datetime(2026, 3, 31, 14, 0, tzinfo=UTC), dry_run=True)

    assert len(decisions) == 1
    assert decisions[0].option_type == "call"


@pytest.mark.asyncio
async def test_runtime_prefers_uw_aligned_candidate_for_contract_selection(tmp_path: Path):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        min_flow_premium=5_000_000.0,
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        candidate_selector=AsyncMock(
            return_value=[
                _make_candidate_contract(strike=670.0, expiry_days=18, score=0.74, delta=0.35),
                _make_candidate_contract(strike=665.0, expiry_days=7, score=0.70, delta=0.37),
            ]
        ),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    persist_index_flow_records(
        [
            {
                "ticker": "SPY",
                "type": "call",
                "strike": 665.0,
                "total_premium": 18_000_000.0,
                "side": "ask",
                "volume": 2600,
                "open_interest": 1200,
                "expiration": "2026-04-13",
                "created_at": "2026-04-06T13:35:00Z",
            },
            {
                "ticker": "SPY",
                "type": "call",
                "strike": 670.0,
                "total_premium": 10_000_000.0,
                "side": "ask",
                "volume": 1400,
                "open_interest": 900,
                "expiration": "2026-04-24",
                "created_at": "2026-04-06T13:30:00Z",
            },
        ],
        config=cfg,
    )
    decision = IndexEntryDecision(
        symbol="SPY",
        decision="enter",
        reason="bullish_breakout_confirmed",
        option_type="call",
        reference_level=658.0,
        snapshot_state="compression",
        gamma_regime="trend",
        confidence=0.72,
    )

    candidate, flow_target = await runtime._select_candidate_for_decision(
        decision=decision,
        price=658.5,
        now_utc=datetime(2026, 4, 6, 14, 32, tzinfo=UTC),
    )

    assert candidate is not None
    assert candidate.contract.strike == 665.0
    assert flow_target is not None
    assert flow_target.level_price == 665.0
    assert flow_target.expiry_bucket == "4_14d"


@pytest.mark.asyncio
async def test_runtime_requires_same_day_uw_target_for_contract_selection(tmp_path: Path):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        min_flow_premium=5_000_000.0,
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        candidate_selector=AsyncMock(
            return_value=[
                _make_candidate_contract(strike=665.0, expiry_days=7, score=0.70, delta=0.37),
            ]
        ),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    persist_index_flow_records(
        [
            {
                "ticker": "SPY",
                "type": "call",
                "strike": 665.0,
                "total_premium": 18_000_000.0,
                "side": "ask",
                "volume": 2600,
                "open_interest": 1200,
                "expiration": "2026-04-13",
                "created_at": "2026-04-03T13:35:00Z",
            }
        ],
        config=cfg,
    )
    decision = IndexEntryDecision(
        symbol="SPY",
        decision="enter",
        reason="bullish_breakout_confirmed",
        option_type="call",
        reference_level=658.0,
        snapshot_state="compression",
        gamma_regime="trend",
        confidence=0.72,
    )

    candidate, flow_target = await runtime._select_candidate_for_decision(
        decision=decision,
        price=658.5,
        now_utc=datetime(2026, 4, 6, 14, 32, tzinfo=UTC),
    )

    assert candidate is None
    assert flow_target is None


@pytest.mark.asyncio
async def test_runtime_logs_no_trade_reasons_for_neutral_spy(tmp_path: Path, caplog):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        dry_run=True,
        entry_start_time="09:30",
        entry_end_time="15:30",
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(
            classify_gamma_regime(
                symbol="SPY",
                price=656.0,
                flip_level=559.0,
                gex_sign="negative",
                gex_magnitude=4.0,
                nearest_wall=565.0,
                as_of=datetime(2026, 3, 31, 21, 30, tzinfo=UTC),
                config=cfg,
            )
        ),
        candidate_selector=AsyncMock(return_value=None),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    runtime._uw_client.get_market_tide = AsyncMock(return_value=[])
    runtime._broker.get_snapshots = AsyncMock(
        side_effect=[
            {"SPY": BrokerSnapshot(symbol="SPY", last=656.0, bid=655.9, ask=656.1, volume=900_000)},
            {"SPY": BrokerSnapshot(symbol="SPY", last=656.0, bid=655.9, ask=656.1, volume=900_000)},
        ]
    )
    runtime._broker.get_bars = AsyncMock(
        return_value=[
            _make_bar_at(datetime(2026, 4, 1, 18, 0, tzinfo=UTC), 655.5, 1000, 3),
            _make_bar_at(datetime(2026, 4, 1, 18, 0, tzinfo=UTC), 655.6, 900, 2),
            _make_bar_at(datetime(2026, 4, 1, 18, 0, tzinfo=UTC), 655.7, 950, 1),
            _make_bar_at(datetime(2026, 4, 1, 18, 0, tzinfo=UTC), 655.8, 1000, 0),
        ]
    )
    persist_index_flow_records(
        [
            {
                "ticker": "SPX",
                "type": "put",
                "strike": 6600.0,
                "total_premium": 30_000_000.0,
                "side": "mid",
                "volume": 3000,
                "open_interest": 2000,
                "expiration": "2026-04-30",
                "created_at": "2026-04-01T14:45:00Z",
            }
        ],
        config=cfg,
    )

    with caplog.at_level("INFO"):
        decisions = await runtime.run_cycle(
            now=datetime(2026, 4, 1, 18, 0, tzinfo=UTC), dry_run=True
        )

    assert decisions == []
    assert "No trade SPY" in caplog.text
    assert "transition_no_trade" in caplog.text


@pytest.mark.asyncio
async def test_runtime_skips_duplicate_symbol_when_open_position_exists(tmp_path: Path):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        allow_trading_without_gamma=False,
        gamma_provider="none",
        dry_run=True,
        entry_start_time="09:30",
        entry_end_time="15:30",
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(
            classify_gamma_regime(
                symbol="SPY",
                price=510.6,
                flip_level=509.0,
                gex_sign="negative",
                gex_magnitude=4.0,
                nearest_wall=520.0,
                as_of=datetime(2026, 3, 31, 14, 0, tzinfo=UTC),
                config=cfg,
            )
        ),
        candidate_selector=AsyncMock(return_value=_make_candidate()),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    persist_index_flow_records(
        [
            {
                "ticker": "SPY",
                "type": "call",
                "strike": 510.0,
                "total_premium": 12_000_000.0,
                "side": "ask",
                "volume": 3000,
                "open_interest": 1000,
                "expiration": "2026-04-04",
                "created_at": "2026-03-31T08:15:00Z",
            }
        ],
        config=cfg,
    )
    runtime._uw_client.get_market_tide = AsyncMock(return_value=[])
    runtime._broker.get_account = AsyncMock(
        return_value=type("Account", (), {"equity": 50_000.0})()
    )
    runtime._broker.get_positions = AsyncMock(
        return_value=[
            BrokerPosition(
                symbol="SPY260417C00510000",
                qty=2,
                avg_entry_price=5.0,
                market_value=1_000.0,
                unrealized_pl=0.0,
                unrealized_plpc=0.0,
                asset_class="us_option",
            )
        ]
    )
    runtime._broker.get_snapshots = AsyncMock(
        side_effect=[
            {
                "SPY": BrokerSnapshot(
                    symbol="SPY", last=509.5, bid=509.4, ask=509.6, volume=1_200_000
                )
            },
            {
                "SPY": BrokerSnapshot(
                    symbol="SPY", last=510.6, bid=510.5, ask=510.7, volume=1_500_000
                )
            },
        ]
    )
    runtime._broker.get_bars = AsyncMock(
        return_value=[
            _make_bar_at(datetime(2026, 3, 31, 14, 0, tzinfo=UTC), 509.7, 1000, 3),
            _make_bar_at(datetime(2026, 3, 31, 14, 0, tzinfo=UTC), 509.8, 1200, 2),
            _make_bar_at(datetime(2026, 3, 31, 14, 0, tzinfo=UTC), 510.2, 2200, 1),
            _make_bar_at(datetime(2026, 3, 31, 14, 0, tzinfo=UTC), 510.5, 2600, 0),
        ]
    )

    decisions = await runtime.run_cycle(now=datetime(2026, 3, 31, 14, 0, tzinfo=UTC), dry_run=True)

    assert decisions == []
    assert "SPY" in runtime._entered_symbols
    runtime._candidate_selector.assert_not_awaited()


@pytest.mark.asyncio
async def test_runtime_early_skips_after_position_closed_same_day(tmp_path: Path, caplog):
    """Once a SPY corridor closes, the next cycle must short-circuit on
    `already_traded_today` BEFORE building a new candidate.

    Without this early skip, the cycle would refresh gamma, fetch the chain,
    construct the corridor, and run the bias guard, only to be rejected at
    the deep `_execute_iron_corridor_candidate` block. Repro: 2026-05-01
    SPY corridor closed at 10:40:05; the engine then built and rejected 6
    candidates between 10:40 and 10:43 — wasted gamma/chain pulls.
    """
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        allow_trading_without_gamma=False,
        gamma_provider="none",
        dry_run=True,
        entry_start_time="09:30",
        entry_end_time="15:30",
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(
            classify_gamma_regime(
                symbol="SPY",
                price=510.6,
                flip_level=509.0,
                gex_sign="negative",
                gex_magnitude=4.0,
                nearest_wall=520.0,
                as_of=datetime(2026, 3, 31, 14, 0, tzinfo=UTC),
                config=cfg,
            )
        ),
        candidate_selector=AsyncMock(return_value=_make_candidate()),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    persist_index_flow_records(
        [
            {
                "ticker": "SPY",
                "type": "call",
                "strike": 510.0,
                "total_premium": 12_000_000.0,
                "side": "ask",
                "volume": 3000,
                "open_interest": 1000,
                "expiration": "2026-04-04",
                "created_at": "2026-03-31T08:15:00Z",
            }
        ],
        config=cfg,
    )
    runtime._uw_client.get_market_tide = AsyncMock(return_value=[])
    runtime._broker.get_account = AsyncMock(
        return_value=type("Account", (), {"equity": 50_000.0})()
    )
    # No open broker position — the morning corridor already closed.
    runtime._broker.get_positions = AsyncMock(return_value=[])
    # Seed the trading day so _reset_daily_state_if_needed is a no-op
    # (simulates "earlier today, same session", not a fresh process).
    runtime._state_trading_day = date(2026, 3, 31)
    # SPY was recorded as traded today (added at successful entry, or
    # hydrated from DB at start-of-day). Mark hydration done so the
    # DB-backed sync is skipped (it would clobber _entered_symbols on the
    # first call when the test DB is unavailable).
    runtime._entered_symbols.add("SPY")
    runtime._entered_trade_count = 1
    runtime._count_hydrated_for_day = True
    runtime._broker.get_snapshots = AsyncMock(
        return_value={
            "SPY": BrokerSnapshot(symbol="SPY", last=510.6, bid=510.5, ask=510.7, volume=1_500_000)
        }
    )
    runtime._broker.get_bars = AsyncMock(
        return_value=[
            _make_bar_at(datetime(2026, 3, 31, 14, 0, tzinfo=UTC), 509.7, 1000, 3),
            _make_bar_at(datetime(2026, 3, 31, 14, 0, tzinfo=UTC), 509.8, 1200, 2),
            _make_bar_at(datetime(2026, 3, 31, 14, 0, tzinfo=UTC), 510.2, 2200, 1),
            _make_bar_at(datetime(2026, 3, 31, 14, 0, tzinfo=UTC), 510.5, 2600, 0),
        ]
    )

    with caplog.at_level("INFO"):
        decisions = await runtime.run_cycle(
            now=datetime(2026, 3, 31, 14, 0, tzinfo=UTC), dry_run=True
        )

    assert decisions == []
    assert "already_traded_today" in caplog.text
    # Key invariant: short-circuit happens BEFORE candidate construction.
    runtime._candidate_selector.assert_not_awaited()


@pytest.mark.asyncio
async def test_runtime_logs_spx_iron_corridor_candidate_preview(
    tmp_path: Path, caplog, monkeypatch
):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        allow_trading_without_gamma=False,
        gamma_provider="none",
        dry_run=True,
        entry_start_time="09:30",
        entry_end_time="15:30",
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(
            classify_gamma_regime(
                symbol="SPY",
                price=510.2,
                flip_level=509.0,
                gex_sign="negative",
                gex_magnitude=4.0,
                nearest_wall=515.0,
                as_of=datetime(2026, 3, 31, 14, 0, tzinfo=UTC),
                config=cfg,
            )
        ),
        candidate_selector=AsyncMock(return_value=_make_candidate()),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    _stub_kill_switch_safe(runtime._broker)
    monkeypatch.setattr(
        runtime_module.zero_dte_persistence,
        "save_candidate",
        AsyncMock(),
    )
    monkeypatch.setattr(
        runtime_module.zero_dte_persistence,
        "save_risk_decision",
        AsyncMock(),
    )
    persist_index_flow_records(
        [
            {
                "ticker": "SPY",
                "type": "put",
                "strike": 508.0,
                "total_premium": 11_000_000.0,
                "side": "ask",
                "volume": 2800,
                "open_interest": 1200,
                "expiration": "2026-03-31",
                "created_at": "2026-03-31T13:20:00Z",
            },
            {
                "ticker": "SPY",
                "type": "call",
                "strike": 512.0,
                "total_premium": 12_500_000.0,
                "side": "ask",
                "volume": 3100,
                "open_interest": 1400,
                "expiration": "2026-03-31",
                "created_at": "2026-03-31T13:24:00Z",
            },
        ],
        config=cfg,
    )
    runtime._uw_client.get_market_tide = AsyncMock(return_value=[])
    runtime._broker.get_account = AsyncMock(
        return_value=type("Account", (), {"equity": 200_000.0})()
    )
    runtime._broker.get_snapshots = AsyncMock(
        side_effect=[
            {
                "SPY": BrokerSnapshot(
                    symbol="SPY",
                    last=510.0,
                    bid=509.9,
                    ask=510.1,
                    volume=1_200_000,
                )
            },
            {
                "SPY": BrokerSnapshot(
                    symbol="SPY",
                    last=510.2,
                    bid=510.1,
                    ask=510.3,
                    volume=1_350_000,
                )
            },
        ]
    )
    runtime._broker.get_bars = AsyncMock(
        return_value=[
            _make_bar_at(datetime(2026, 3, 31, 14, 0, tzinfo=UTC), 509.9, 900, 3),
            _make_bar_at(datetime(2026, 3, 31, 14, 0, tzinfo=UTC), 510.0, 950, 2),
            _make_bar_at(datetime(2026, 3, 31, 14, 0, tzinfo=UTC), 510.1, 920, 1),
            _make_bar_at(datetime(2026, 3, 31, 14, 0, tzinfo=UTC), 510.2, 910, 0),
        ]
    )
    runtime._broker.get_option_chain = AsyncMock(
        return_value=[
            # Wing width is now $5 (raised from $2 to ensure liquid strikes).
            # short put=507, long put=502 (507-5); short call=513, long call=518 (513+5)
            _make_chain_snapshot(
                underlying="SPY",
                expiry=date(2026, 3, 31),
                strike=507.0,
                right="P",
                bid=1.10,
                ask=1.25,
                delta=-0.22,
            ),
            _make_chain_snapshot(
                underlying="SPY",
                expiry=date(2026, 3, 31),
                strike=502.0,
                right="P",
                bid=0.45,
                ask=0.55,
                delta=-0.15,
            ),
            _make_chain_snapshot(
                underlying="SPY",
                expiry=date(2026, 3, 31),
                strike=513.0,
                right="C",
                bid=1.05,
                ask=1.20,
                delta=0.21,
            ),
            _make_chain_snapshot(
                underlying="SPY",
                expiry=date(2026, 3, 31),
                strike=518.0,
                right="C",
                bid=0.40,
                ask=0.50,
                delta=0.14,
            ),
        ]
    )
    monkeypatch.setattr(
        runtime_module,
        "classify_range_trend_regime",
        lambda **kwargs: _make_range_trend_regime("range"),
    )

    runtime._uw_client.get_flow_alerts = AsyncMock(
        return_value=[
            {
                "ticker": "SPY",
                "type": "put",
                "strike": 508.0,
                "total_premium": 11_000_000.0,
                "side": "ask",
                "volume": 2800,
                "open_interest": 1200,
                "expiration": "2026-03-31",
                "created_at": "2026-03-31T13:20:00Z",
            },
            {
                "ticker": "SPY",
                "type": "call",
                "strike": 512.0,
                "total_premium": 12_500_000.0,
                "side": "ask",
                "volume": 3100,
                "open_interest": 1400,
                "expiration": "2026-03-31",
                "created_at": "2026-03-31T13:24:00Z",
            },
        ]
    )

    with caplog.at_level("INFO"):
        decisions = await runtime.run_cycle(
            now=datetime(2026, 3, 31, 14, 0, tzinfo=UTC),
            dry_run=True,
        )

    assert decisions == []
    assert "Iron corridor candidate SPY exec=SPY" in caplog.text
    assert "DRY RUN corridor entry source=SPY exec=SPY" in caplog.text
    assert "SPY" in runtime._last_corridor_plan_by_symbol
    assert runtime._last_corridor_candidate_by_symbol["SPY"].symbol == "SPY"
    runtime._candidate_selector.assert_not_awaited()
    runtime._broker.get_option_chain.assert_awaited_once_with("SPY")


@pytest.mark.asyncio
async def test_runtime_skips_corridor_when_plan_confidence_below_threshold(
    tmp_path: Path, caplog, monkeypatch
):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        allow_trading_without_gamma=False,
        gamma_provider="none",
        dry_run=True,
        corridor_min_confidence=0.50,
        entry_start_time="09:30",
        entry_end_time="15:30",
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(return_value=_make_candidate()),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    _stub_kill_switch_safe(runtime._broker)
    monkeypatch.setattr(runtime._broker, "get_option_chain", AsyncMock(return_value=[]))

    low_conf_snapshot = replace(
        _make_snapshot(),
        confidence=0.20,
        pressure_score=0.0,
        bullish_flow_score=0.0,
        bearish_flow_score=0.0,
        support_zones=(
            PriceZone(
                level=508.0,
                strength=0.10,
                score=1.0,
                hit_count=1,
                kind="support",
                dominant_bias="neutral",
            ),
        ),
        resistance_zones=(
            PriceZone(
                level=512.0,
                strength=0.10,
                score=1.0,
                hit_count=1,
                kind="resistance",
                dominant_bias="neutral",
            ),
        ),
        actionable_flow_count=1,
    )

    with caplog.at_level("INFO"):
        await runtime._preview_iron_corridor_candidate(
            symbol="SPY",
            price=510.0,
            positioning=low_conf_snapshot,
            gamma=None,
            now_utc=datetime(2026, 3, 31, 14, 0, tzinfo=UTC),
        )

    assert "corridor_confidence_below_min" in caplog.text
    assert "SPY" not in runtime._last_corridor_plan_by_symbol
    assert "SPY" not in runtime._last_corridor_candidate_by_symbol
    runtime._broker.get_option_chain.assert_not_awaited()


@pytest.mark.asyncio
async def test_runtime_skips_fallback_compression_corridor_without_actionable_flow(
    tmp_path: Path, caplog, monkeypatch
):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        allow_trading_without_gamma=False,
        gamma_provider="none",
        dry_run=True,
        corridor_min_confidence=0.30,
        corridor_block_fallback_compression=True,
        entry_start_time="09:30",
        entry_end_time="15:30",
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(return_value=_make_candidate()),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    _stub_kill_switch_safe(runtime._broker)
    monkeypatch.setattr(runtime._broker, "get_option_chain", AsyncMock(return_value=[]))

    fallback_snapshot = replace(
        _make_snapshot(),
        state="compression",
        confidence=0.60,
        pressure_score=0.0,
        bullish_flow_score=0.0,
        bearish_flow_score=0.0,
        actionable_flow_count=0,
    )

    with caplog.at_level("INFO"):
        await runtime._preview_iron_corridor_candidate(
            symbol="SPY",
            price=510.0,
            positioning=fallback_snapshot,
            gamma=None,
            now_utc=datetime(2026, 3, 31, 14, 0, tzinfo=UTC),
        )

    assert "fallback_compression_without_actionable_flow" in caplog.text
    assert "SPY" not in runtime._last_corridor_plan_by_symbol
    assert "SPY" not in runtime._last_corridor_candidate_by_symbol
    runtime._broker.get_option_chain.assert_not_awaited()


@pytest.mark.asyncio
async def test_runtime_blocks_neutral_corridor_when_gamma_regime_is_trend(
    tmp_path: Path, caplog, monkeypatch
):
    """2026-05-04 SPY repro: gamma=trend with no clear directional bias must be skipped."""
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        allow_trading_without_gamma=False,
        gamma_provider="none",
        dry_run=True,
        corridor_min_confidence=0.30,
        corridor_block_fallback_compression=False,
        corridor_block_gamma_trend_neutral=True,
        entry_start_time="09:30",
        entry_end_time="15:30",
        intraday_snapshot_times=(),
    )
    # Construct a trend-regime gamma snapshot with confidence < 0.72 so the
    # bias_score stays inside the neutral band (|score|<0.18). The 2026-05-04
    # SPY entry that triggered this rule had confidence=0.56.
    trend_gamma = GammaRegimeSnapshot(
        symbol="SPY",
        as_of=datetime(2026, 5, 4, 12, 53, tzinfo=UTC),
        flip_level=509.0,
        price=510.6,
        distance_from_flip_pct=0.003,
        gex_sign="negative",
        gex_magnitude=4.0,
        nearest_wall=520.0,
        nearest_wall_distance_pct=0.018,
        regime="trend",
        confidence=0.56,
        provider="file",
    )

    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(trend_gamma),
        candidate_selector=AsyncMock(return_value=_make_candidate()),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    _stub_kill_switch_safe(runtime._broker)
    monkeypatch.setattr(runtime._broker, "get_option_chain", AsyncMock(return_value=[]))

    neutral_snapshot = replace(
        _make_snapshot(),
        state="compression",
        confidence=0.55,
        pressure_score=0.0,
        bullish_flow_score=0.0,
        bearish_flow_score=0.0,
        market_tide_bias="unavailable",
        actionable_flow_count=1,
    )

    with caplog.at_level("INFO"):
        await runtime._preview_iron_corridor_candidate(
            symbol="SPY",
            price=510.6,
            positioning=neutral_snapshot,
            gamma=trend_gamma,
            now_utc=datetime(2026, 5, 4, 12, 53, tzinfo=UTC),
        )

    assert "gamma_trend_neutral_corridor_mismatch" in caplog.text
    assert "SPY" not in runtime._last_corridor_plan_by_symbol
    assert "SPY" not in runtime._last_corridor_candidate_by_symbol
    runtime._broker.get_option_chain.assert_not_awaited()


@pytest.mark.asyncio
async def test_runtime_blocks_corridor_when_index_kill_switch_breached(
    tmp_path: Path, caplog, monkeypatch
):
    """Index account kill switch must block new corridor entries when broker
    P&L breaches the daily loss cap. This is independent of run_paper's kill
    switch since the index account is a separate Alpaca login.
    """
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        allow_trading_without_gamma=True,
        gamma_provider="none",
        dry_run=True,
        corridor_min_confidence=0.30,
        corridor_block_fallback_compression=False,
        corridor_block_gamma_trend_neutral=False,
        entry_start_time="09:30",
        entry_end_time="15:30",
        intraday_snapshot_times=(),
    )
    # Broker reports an underwater day P&L beyond the 5% daily cap on
    # an $80k account → cap = $4,000, P&L = -$5,000 → breach.
    broker = AsyncMock()
    broker.is_connected = True
    broker.get_pnl = AsyncMock(
        return_value=SimpleNamespace(
            daily_realized_pnl=-5000.0,
            daily_unrealized_pnl=0.0,
        )
    )
    broker.get_account = AsyncMock(return_value=SimpleNamespace(equity=80000.0))
    broker.get_option_chain = AsyncMock(return_value=[])

    runtime = IndexReactionRuntime(
        config=cfg,
        broker=broker,
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(return_value=_make_candidate()),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )

    # Force the kill switch's daily_loss_cap_pct check to use 5%.
    monkeypatch.setattr("risk.kill_switch.settings.risk.daily_loss_cap_pct", 0.05)

    snapshot = _make_snapshot()
    with caplog.at_level("INFO"):
        await runtime._preview_iron_corridor_candidate(
            symbol="SPY",
            price=510.0,
            positioning=snapshot,
            gamma=None,
            now_utc=datetime(2026, 5, 4, 14, 0, tzinfo=UTC),
        )

    assert "kill_switch_active" in caplog.text
    assert "SPY" not in runtime._last_corridor_plan_by_symbol
    assert "SPY" not in runtime._last_corridor_candidate_by_symbol
    # Most importantly: chain fetch must be short-circuited so we never even
    # try to size a position once the cap is breached.
    broker.get_option_chain.assert_not_awaited()
    assert runtime._kill_switch.triggered is True


@pytest.mark.asyncio
async def test_runtime_kill_switch_fails_closed_on_broker_error(tmp_path: Path, caplog):
    """
    If the broker query raises (auth expired, rate limit, network), the gate
    must fail closed. Codex review on PR #49 flagged the original code for
    falling open: it caught the exception, fell back to ``triggered=False``
    in memory, and let entries proceed without a valid P&L check — exactly
    when the cap can't be trusted.
    """
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        allow_trading_without_gamma=True,
        gamma_provider="none",
        dry_run=True,
        corridor_min_confidence=0.30,
        corridor_block_fallback_compression=False,
        corridor_block_gamma_trend_neutral=False,
        entry_start_time="09:30",
        entry_end_time="15:30",
        intraday_snapshot_times=(),
    )
    broker = AsyncMock()
    broker.is_connected = True
    broker.get_pnl = AsyncMock(side_effect=RuntimeError("alpaca timeout"))
    broker.get_account = AsyncMock(side_effect=RuntimeError("alpaca timeout"))
    broker.get_option_chain = AsyncMock(return_value=[])

    runtime = IndexReactionRuntime(
        config=cfg,
        broker=broker,
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(return_value=_make_candidate()),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )

    snapshot = _make_snapshot()
    with caplog.at_level("INFO"):
        await runtime._preview_iron_corridor_candidate(
            symbol="SPY",
            price=510.0,
            positioning=snapshot,
            gamma=None,
            now_utc=datetime(2026, 5, 4, 14, 0, tzinfo=UTC),
        )

    # Cycle is blocked even though triggered stays False — fail-closed at
    # the call site, not by mutating the kill switch's persistent state.
    # The next cycle gets a fresh shot once the broker is healthy.
    assert "kill_switch_evaluate_error" in caplog.text
    assert runtime._kill_switch.triggered is False
    broker.get_option_chain.assert_not_awaited()


def test_runtime_resets_index_kill_switch_on_trading_day_rollover(tmp_path: Path):
    """
    A breach on one trading day must not lock out entries on the next.
    _reset_daily_state_if_needed runs on every cycle and clears in-memory
    state when the date advances.
    """
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        allow_trading_without_gamma=True,
        gamma_provider="none",
        dry_run=True,
        entry_start_time="09:30",
        entry_end_time="15:30",
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(return_value=_make_candidate()),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )

    # Simulate a breach on day 1.
    runtime._kill_switch.triggered = True
    runtime._kill_switch.daily_realized_pnl = -5000.0
    runtime._state_trading_day = date(2026, 5, 4)

    # Roll the clock forward to day 2 — the reset path runs synchronously.
    runtime._reset_daily_state_if_needed(datetime(2026, 5, 5, 14, 0, tzinfo=UTC))

    assert runtime._state_trading_day == date(2026, 5, 5)
    assert runtime._kill_switch.triggered is False
    assert runtime._kill_switch.daily_realized_pnl == 0.0


@pytest.mark.asyncio
async def test_runtime_passes_through_when_index_kill_switch_within_cap(
    tmp_path: Path, monkeypatch
):
    """When broker P&L is well within cap, the kill-switch gate is a no-op
    and the rest of the corridor evaluation pipeline runs as before.
    """
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        allow_trading_without_gamma=True,
        gamma_provider="none",
        dry_run=True,
        corridor_min_confidence=0.30,
        corridor_block_fallback_compression=False,
        corridor_block_gamma_trend_neutral=False,
        entry_start_time="09:30",
        entry_end_time="15:30",
        intraday_snapshot_times=(),
    )
    broker = AsyncMock()
    broker.is_connected = True
    broker.get_pnl = AsyncMock(
        return_value=SimpleNamespace(daily_realized_pnl=-100.0, daily_unrealized_pnl=-50.0)
    )
    broker.get_account = AsyncMock(return_value=SimpleNamespace(equity=80000.0))
    broker.get_option_chain = AsyncMock(return_value=[])

    runtime = IndexReactionRuntime(
        config=cfg,
        broker=broker,
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(return_value=_make_candidate()),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )

    monkeypatch.setattr("risk.kill_switch.settings.risk.daily_loss_cap_pct", 0.05)

    snapshot = _make_snapshot()
    await runtime._preview_iron_corridor_candidate(
        symbol="SPY",
        price=510.0,
        positioning=snapshot,
        gamma=None,
        now_utc=datetime(2026, 5, 4, 14, 0, tzinfo=UTC),
    )

    # Within cap → kill switch should not have tripped, chain fetch proceeds.
    assert runtime._kill_switch.triggered is False
    broker.get_option_chain.assert_awaited_once_with("SPY")


@pytest.mark.asyncio
async def test_runtime_allows_neutral_corridor_when_gamma_block_disabled(
    tmp_path: Path, caplog, monkeypatch
):
    """Disabling corridor_block_gamma_trend_neutral preserves legacy behavior."""
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        allow_trading_without_gamma=False,
        gamma_provider="none",
        dry_run=True,
        corridor_min_confidence=0.30,
        corridor_block_fallback_compression=False,
        corridor_block_gamma_trend_neutral=False,
        entry_start_time="09:30",
        entry_end_time="15:30",
        intraday_snapshot_times=(),
    )
    trend_gamma = GammaRegimeSnapshot(
        symbol="SPY",
        as_of=datetime(2026, 5, 4, 12, 53, tzinfo=UTC),
        flip_level=509.0,
        price=510.6,
        distance_from_flip_pct=0.003,
        gex_sign="negative",
        gex_magnitude=4.0,
        nearest_wall=520.0,
        nearest_wall_distance_pct=0.018,
        regime="trend",
        confidence=0.56,
        provider="file",
    )

    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(trend_gamma),
        candidate_selector=AsyncMock(return_value=_make_candidate()),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    _stub_kill_switch_safe(runtime._broker)
    monkeypatch.setattr(runtime._broker, "get_option_chain", AsyncMock(return_value=[]))

    neutral_snapshot = replace(
        _make_snapshot(),
        state="compression",
        confidence=0.55,
        pressure_score=0.0,
        bullish_flow_score=0.0,
        bearish_flow_score=0.0,
        market_tide_bias="unavailable",
        actionable_flow_count=1,
    )

    with caplog.at_level("INFO"):
        await runtime._preview_iron_corridor_candidate(
            symbol="SPY",
            price=510.6,
            positioning=neutral_snapshot,
            gamma=trend_gamma,
            now_utc=datetime(2026, 5, 4, 12, 53, tzinfo=UTC),
        )

    assert "gamma_trend_neutral_corridor_mismatch" not in caplog.text
    # Plan should still be built (gate is skipped), get_option_chain is then awaited
    runtime._broker.get_option_chain.assert_awaited_once_with("SPY")


@pytest.mark.asyncio
async def test_runtime_blocks_call_heavy_corridor_against_bullish_morning_bias(
    tmp_path: Path,
    monkeypatch,
):
    bias_path = tmp_path / "morning_market_bias.json"
    _write_morning_bias(bias_path, trading_day=date(2026, 4, 24), direction="bullish")
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        gamma_provider="none",
        dry_run=True,
        corridor_morning_bias_path=str(bias_path),
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    save_candidate = AsyncMock()
    save_risk_decision = AsyncMock()
    monkeypatch.setattr(runtime_module.zero_dte_persistence, "save_candidate", save_candidate)
    monkeypatch.setattr(
        runtime_module.zero_dte_persistence,
        "save_risk_decision",
        save_risk_decision,
    )

    handled = await runtime._execute_iron_corridor_candidate(
        source_symbol="SPY",
        candidate=_make_call_heavy_corridor_candidate(),
        plan=_make_corridor_plan(),
        gamma=None,
        price=713.2,
        now_utc=datetime(2026, 4, 24, 13, 46, tzinfo=UTC),
        dry_run=True,
        positioning=_make_snapshot(),
        bars=[
            _make_bar_at(datetime(2026, 4, 24, 13, 46, tzinfo=UTC), 712.8, 1000, 2),
            _make_bar_at(datetime(2026, 4, 24, 13, 46, tzinfo=UTC), 713.0, 1100, 1),
            _make_bar_at(datetime(2026, 4, 24, 13, 46, tzinfo=UTC), 713.2, 1200, 0),
        ],
        session_regime=_make_range_trend_regime("range"),
    )

    assert handled is True
    assert runtime._entered_trade_count == 0
    save_candidate.assert_awaited_once()
    save_risk_decision.assert_awaited_once()
    decision = save_risk_decision.await_args.kwargs["decision"]
    assert decision.approved is False
    assert "call_heavy_corridor_against_bullish_bias" in decision.risk_reason_codes


@pytest.mark.asyncio
async def test_runtime_allows_balanced_corridor_with_neutral_morning_bias(
    tmp_path: Path,
    monkeypatch,
):
    bias_path = tmp_path / "morning_market_bias.json"
    _write_morning_bias(bias_path, trading_day=date(2026, 4, 24), direction="neutral")
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        gamma_provider="none",
        dry_run=True,
        corridor_morning_bias_path=str(bias_path),
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    monkeypatch.setattr(runtime_module.zero_dte_persistence, "save_candidate", AsyncMock())
    monkeypatch.setattr(runtime_module.zero_dte_persistence, "save_risk_decision", AsyncMock())

    handled = await runtime._execute_iron_corridor_candidate(
        source_symbol="SPY",
        candidate=_make_corridor_candidate(),
        plan=_make_corridor_plan(),
        gamma=None,
        price=705.8,
        now_utc=datetime(2026, 4, 24, 13, 46, tzinfo=UTC),
        dry_run=True,
        positioning=None,
        bars=[],
        session_regime=_make_range_trend_regime("range"),
    )

    assert handled is True
    assert runtime._entered_trade_count == 1
    assert "SPY" in runtime._entered_symbols


@pytest.mark.asyncio
async def test_runtime_ignores_local_stop_lockout_without_broker_position(
    tmp_path: Path,
    monkeypatch,
):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        gamma_provider="none",
        dry_run=True,
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    save_candidate = AsyncMock()
    monkeypatch.setattr(runtime_module.zero_dte_persistence, "save_candidate", save_candidate)
    monkeypatch.setattr(runtime_module.zero_dte_persistence, "save_risk_decision", AsyncMock())
    runtime._broker.get_positions = AsyncMock(return_value=[])
    runtime._corridor_stopped_out_symbols.add("SPY")

    handled = await runtime._execute_iron_corridor_candidate(
        source_symbol="SPY",
        candidate=_make_corridor_candidate(),
        plan=_make_corridor_plan(),
        gamma=None,
        price=705.8,
        now_utc=datetime(2026, 4, 24, 18, 0, tzinfo=UTC),
        dry_run=True,
    )

    assert handled is True
    assert runtime._entered_trade_count == 1
    save_candidate.assert_awaited_once()


@pytest.mark.asyncio
async def test_runtime_blocks_corridor_when_broker_position_is_open(
    tmp_path: Path,
    monkeypatch,
):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        gamma_provider="none",
        dry_run=True,
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    save_candidate = AsyncMock()
    monkeypatch.setattr(runtime_module.zero_dte_persistence, "save_candidate", save_candidate)
    runtime._broker.get_positions = AsyncMock(
        return_value=[
            BrokerPosition(
                symbol="SPY260424P00709000",
                qty=-1,
                avg_entry_price=0.4,
                market_value=-40.0,
                unrealized_pl=0.0,
                unrealized_plpc=0.0,
                asset_class="us_option",
            )
        ]
    )

    handled = await runtime._execute_iron_corridor_candidate(
        source_symbol="SPY",
        candidate=_make_corridor_candidate(),
        plan=_make_corridor_plan(),
        gamma=None,
        price=705.8,
        now_utc=datetime(2026, 4, 24, 18, 0, tzinfo=UTC),
        dry_run=True,
    )

    assert handled is True
    assert runtime._entered_trade_count == 0
    save_candidate.assert_not_awaited()


@pytest.mark.asyncio
async def test_runtime_executes_spxw_corridor_entry_for_spy(tmp_path: Path, monkeypatch):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        allow_trading_without_gamma=False,
        gamma_provider="none",
        dry_run=False,
        entry_start_time="09:30",
        entry_end_time="15:30",
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(
            classify_gamma_regime(
                symbol="SPY",
                price=510.2,
                flip_level=509.0,
                gex_sign="negative",
                gex_magnitude=4.0,
                nearest_wall=515.0,
                as_of=datetime(2026, 3, 31, 14, 0, tzinfo=UTC),
                config=cfg,
            )
        ),
        candidate_selector=AsyncMock(return_value=_make_candidate()),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    _stub_kill_switch_safe(runtime._broker)
    save_candidate = AsyncMock()
    save_risk_decision = AsyncMock()
    save_position_open = AsyncMock()
    save_position_legs = AsyncMock()
    monkeypatch.setattr(runtime_module.zero_dte_persistence, "save_candidate", save_candidate)
    monkeypatch.setattr(
        runtime_module.zero_dte_persistence,
        "save_risk_decision",
        save_risk_decision,
    )
    monkeypatch.setattr(
        runtime_module.zero_dte_persistence,
        "save_position_open",
        save_position_open,
    )
    monkeypatch.setattr(
        runtime_module.zero_dte_persistence,
        "save_position_legs",
        save_position_legs,
    )
    persist_index_flow_records(
        [
            {
                "ticker": "SPY",
                "type": "put",
                "strike": 508.0,
                "total_premium": 11_000_000.0,
                "side": "ask",
                "volume": 2800,
                "open_interest": 1200,
                "expiration": "2026-03-31",
                "created_at": "2026-03-31T13:20:00Z",
            },
            {
                "ticker": "SPY",
                "type": "call",
                "strike": 512.0,
                "total_premium": 12_500_000.0,
                "side": "ask",
                "volume": 3100,
                "open_interest": 1400,
                "expiration": "2026-03-31",
                "created_at": "2026-03-31T13:24:00Z",
            },
        ],
        config=cfg,
    )
    runtime._uw_client.get_market_tide = AsyncMock(return_value=[])
    runtime._broker.get_positions = AsyncMock(return_value=[])
    runtime._broker.get_account = AsyncMock(
        return_value=type("Account", (), {"equity": 200_000.0})()
    )
    runtime._broker.get_snapshots = AsyncMock(
        side_effect=[
            {
                "SPY": BrokerSnapshot(
                    symbol="SPY",
                    last=510.0,
                    bid=509.9,
                    ask=510.1,
                    volume=1_200_000,
                )
            },
            {
                "SPY": BrokerSnapshot(
                    symbol="SPY",
                    last=510.2,
                    bid=510.1,
                    ask=510.3,
                    volume=1_350_000,
                )
            },
        ]
    )
    runtime._broker.get_bars = AsyncMock(
        return_value=[
            _make_bar_at(datetime(2026, 3, 31, 14, 0, tzinfo=UTC), 509.9, 900, 3),
            _make_bar_at(datetime(2026, 3, 31, 14, 0, tzinfo=UTC), 510.0, 950, 2),
            _make_bar_at(datetime(2026, 3, 31, 14, 0, tzinfo=UTC), 510.1, 920, 1),
            _make_bar_at(datetime(2026, 3, 31, 14, 0, tzinfo=UTC), 510.2, 910, 0),
        ]
    )
    # Wing width is now $5 (raised from $2); update long strikes accordingly.
    # short put=507, long put=502 (507-5); short call=513, long call=518 (513+5)
    runtime._broker.get_option_chain = AsyncMock(
        return_value=[
            _make_chain_snapshot(
                underlying="SPY",
                expiry=date(2026, 3, 31),
                strike=507.0,
                right="P",
                bid=1.10,
                ask=1.25,
                delta=-0.22,
            ),
            _make_chain_snapshot(
                underlying="SPY",
                expiry=date(2026, 3, 31),
                strike=502.0,
                right="P",
                bid=0.45,
                ask=0.55,
                delta=-0.15,
            ),
            _make_chain_snapshot(
                underlying="SPY",
                expiry=date(2026, 3, 31),
                strike=513.0,
                right="C",
                bid=1.05,
                ask=1.20,
                delta=0.21,
            ),
            _make_chain_snapshot(
                underlying="SPY",
                expiry=date(2026, 3, 31),
                strike=518.0,
                right="C",
                bid=0.40,
                ask=0.50,
                delta=0.14,
            ),
        ]
    )
    runtime._broker.place_multi_leg_option_order = AsyncMock(
        return_value=type(
            "Order", (), {"filled_avg_price": 1.10, "status": "filled", "order_id": "mleg1"}
        )()
    )
    monkeypatch.setattr(
        runtime_module,
        "classify_range_trend_regime",
        lambda **kwargs: _make_range_trend_regime("range"),
    )

    runtime._uw_client.get_flow_alerts = AsyncMock(
        return_value=[
            {
                "ticker": "SPY",
                "type": "put",
                "strike": 508.0,
                "total_premium": 11_000_000.0,
                "side": "ask",
                "volume": 2800,
                "open_interest": 1200,
                "expiration": "2026-03-31",
                "created_at": "2026-03-31T13:20:00Z",
            },
            {
                "ticker": "SPY",
                "type": "call",
                "strike": 512.0,
                "total_premium": 12_500_000.0,
                "side": "ask",
                "volume": 3100,
                "open_interest": 1400,
                "expiration": "2026-03-31",
                "created_at": "2026-03-31T13:24:00Z",
            },
        ]
    )
    decisions = await runtime.run_cycle(
        now=datetime(2026, 3, 31, 14, 0, tzinfo=UTC),
        dry_run=False,
    )

    assert decisions == []
    runtime._broker.place_multi_leg_option_order.assert_awaited_once()
    call_kwargs = runtime._broker.place_multi_leg_option_order.await_args_list[0].kwargs
    assert call_kwargs["underlying"] == "SPY"
    assert len(call_kwargs["legs"]) == 4
    assert "SPY" in runtime._entered_symbols
    runtime._candidate_selector.assert_not_awaited()
    save_candidate.assert_awaited()
    save_risk_decision.assert_awaited()
    save_position_legs.assert_awaited_once()
    save_position_open.assert_awaited_once()


@pytest.mark.asyncio
async def test_runtime_corridor_mleg_failure_returns_none(
    tmp_path: Path,
    monkeypatch,
):
    # With mleg execution, a failure from the broker is atomic — no partial legs
    # to roll back. _place_corridor_legs should return None cleanly.
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        gamma_provider="none",
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    candidate = _make_corridor_candidate(quantity=9)
    runtime._broker.place_multi_leg_option_order = AsyncMock(
        side_effect=_alpaca_http_error(
            403,
            '{"code":40310000,"message":"insufficient options buying power"}',
        )
    )

    result = await runtime._place_corridor_legs(
        source_symbol="SPY",
        candidate=candidate,
        contracts=1,
    )

    assert result is None
    runtime._broker.place_multi_leg_option_order.assert_awaited_once()
    # No rollback needed — mleg is atomic, no orphaned legs.


@pytest.mark.asyncio
async def test_open_position_underlyings_maps_spxw_back_to_spy(tmp_path: Path):
    cfg = IndexReactionConfig(
        symbols=("SPY", "QQQ"),
        snapshot_directory=str(tmp_path),
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    runtime._broker.get_positions = AsyncMock(
        return_value=[
            BrokerPosition(
                symbol="SPXW260331P05075000",
                qty=-1,
                avg_entry_price=4.5,
                market_value=-450.0,
                unrealized_pl=0.0,
                unrealized_plpc=0.0,
                asset_class="us_option",
            )
        ]
    )

    blocked = await runtime._open_position_underlyings()

    assert blocked == {"SPY"}


@pytest.mark.asyncio
async def test_runtime_manages_open_corridor_take_profit_outside_entry_window(
    tmp_path: Path,
    monkeypatch,
    caplog,
):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        gamma_provider="none",
        entry_start_time="09:30",
        entry_end_time="10:00",
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    open_positions = AsyncMock(return_value=[_make_open_corridor_position_row(entry_credit=144.0)])
    candidate_for_trade = AsyncMock(return_value=_make_open_corridor_candidate_data())
    save_mark = AsyncMock()
    save_close = AsyncMock()
    monkeypatch.setattr(runtime_module.zero_dte_persistence, "get_open_positions", open_positions)
    monkeypatch.setattr(
        runtime_module.zero_dte_persistence,
        "get_candidate_for_trade",
        candidate_for_trade,
    )
    monkeypatch.setattr(runtime_module.zero_dte_persistence, "save_position_mark", save_mark)
    monkeypatch.setattr(runtime_module.zero_dte_persistence, "save_position_close", save_close)
    monkeypatch.setattr(runtime_module.asyncio, "sleep", AsyncMock())
    runtime._broker.get_orders = AsyncMock(return_value=[])
    runtime._broker.get_option_chain = AsyncMock(
        return_value=[
            _make_chain_snapshot(
                underlying="SPY",
                expiry=date(2026, 4, 13),
                strike=677.0,
                right="P",
                bid=0.07,
                ask=0.09,
                delta=-0.20,
            ),
            _make_chain_snapshot(
                underlying="SPY",
                expiry=date(2026, 4, 13),
                strike=675.0,
                right="P",
                bid=0.01,
                ask=0.03,
                delta=-0.08,
            ),
            _make_chain_snapshot(
                underlying="SPY",
                expiry=date(2026, 4, 13),
                strike=684.0,
                right="C",
                bid=0.07,
                ask=0.09,
                delta=0.16,
            ),
            _make_chain_snapshot(
                underlying="SPY",
                expiry=date(2026, 4, 13),
                strike=686.0,
                right="C",
                bid=0.01,
                ask=0.02,
                delta=0.07,
            ),
        ]
    )
    runtime._broker.place_option_order = AsyncMock(
        side_effect=[
            type("Order", (), {"status": "pending_new", "order_id": "c1"})(),
            type("Order", (), {"status": "pending_new", "order_id": "c2"})(),
            type("Order", (), {"status": "pending_new", "order_id": "c3"})(),
            type("Order", (), {"status": "pending_new", "order_id": "c4"})(),
        ]
    )
    runtime._broker.place_multi_leg_option_order = AsyncMock(
        side_effect=[
            type(
                "Order", (), {"filled_avg_price": 0.13, "status": "filled", "order_id": "put_close"}
            )(),
            type(
                "Order",
                (),
                {"filled_avg_price": 0.05, "status": "filled", "order_id": "call_close"},
            )(),
        ]
    )
    runtime._broker.get_positions = AsyncMock(return_value=[])
    caplog.set_level("INFO")

    decisions = await runtime.run_cycle(
        now=datetime(2026, 4, 13, 18, 0, tzinfo=UTC),
        dry_run=False,
    )

    assert decisions == []
    save_mark.assert_awaited_once_with(
        trade_id="index_reaction_trade_1",
        debit_to_close=0.48,
        pnl=96.0,
        phase="reduction_window",
        short_put_distance_points=None,
        short_call_distance_points=None,
    )
    save_close.assert_awaited_once()
    runtime._broker.place_option_order.assert_not_called()
    assert runtime._broker.place_multi_leg_option_order.await_count == 2
    first_close = runtime._broker.place_multi_leg_option_order.await_args_list[0].kwargs
    assert first_close["legs"][0]["side"] == "buy"
    assert first_close["legs"][0]["position_intent"] == "buy_to_close"
    assert first_close["qty"] == 3
    assert first_close["legs"][0]["strike"] == 677.0
    assert "debit_total=0.48" in caplog.text
    assert "debit_per_condor=0.1600" in caplog.text
    assert "qty=3" in caplog.text


@pytest.mark.asyncio
async def test_runtime_corridor_runner_holds_safe_profit_beyond_base_target(
    tmp_path: Path,
    monkeypatch,
    caplog,
):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        gamma_provider="none",
        intraday_snapshot_times=(),
        corridor_profit_target_pct=0.75,
        corridor_profit_runner_enabled=True,
        corridor_profit_runner_activation_pct=0.50,
        corridor_profit_runner_trailing_floor_pct=0.40,
        corridor_profit_runner_min_short_distance_pct=0.0025,
        corridor_profit_runner_latest_hold_time="14:15",
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    save_mark = AsyncMock()
    save_close = AsyncMock()
    monkeypatch.setattr(runtime_module.zero_dte_persistence, "save_position_mark", save_mark)
    monkeypatch.setattr(runtime_module.zero_dte_persistence, "save_position_close", save_close)
    runtime._broker.get_orders = AsyncMock(return_value=[])
    runtime._broker.get_positions = AsyncMock(return_value=[])
    runtime._broker.get_option_chain = AsyncMock(
        return_value=[
            _make_chain_snapshot(
                underlying="SPY",
                expiry=date(2026, 4, 13),
                strike=677.0,
                right="P",
                bid=0.07,
                ask=0.09,
                delta=-0.20,
            ),
            _make_chain_snapshot(
                underlying="SPY",
                expiry=date(2026, 4, 13),
                strike=675.0,
                right="P",
                bid=0.01,
                ask=0.03,
                delta=-0.08,
            ),
            _make_chain_snapshot(
                underlying="SPY",
                expiry=date(2026, 4, 13),
                strike=684.0,
                right="C",
                bid=0.07,
                ask=0.09,
                delta=0.16,
            ),
            _make_chain_snapshot(
                underlying="SPY",
                expiry=date(2026, 4, 13),
                strike=686.0,
                right="C",
                bid=0.01,
                ask=0.02,
                delta=0.07,
            ),
        ]
    )
    base_time = datetime(2026, 4, 13, 18, 0, tzinfo=UTC)
    runtime._fetch_recent_bars = AsyncMock(
        return_value=[
            _make_bar_at(base_time, 680.4, 1200, 1),
            _make_bar_at(base_time, 680.5, 1500, 0),
        ]
    )
    caplog.set_level("INFO")

    closed = await runtime._monitor_open_corridor_position(
        position_row=_make_open_corridor_position_row(entry_credit=144.0),
        candidate_data=_make_open_corridor_candidate_data(),
        now_utc=base_time,
    )

    assert closed is False
    save_mark.assert_awaited_once()
    save_close.assert_not_awaited()
    assert "Corridor runner holding" in caplog.text
    assert "target=75%" in caplog.text


@pytest.mark.asyncio
async def test_runtime_corridor_runner_closes_when_short_strike_too_close(
    tmp_path: Path,
    monkeypatch,
):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        gamma_provider="none",
        intraday_snapshot_times=(),
        corridor_profit_target_pct=0.75,
        corridor_profit_runner_enabled=True,
        corridor_profit_runner_activation_pct=0.50,
        corridor_profit_runner_trailing_floor_pct=0.40,
        corridor_profit_runner_min_short_distance_pct=0.0025,
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    save_close = AsyncMock()
    monkeypatch.setattr(runtime_module.zero_dte_persistence, "save_position_mark", AsyncMock())
    monkeypatch.setattr(runtime_module.zero_dte_persistence, "save_position_close", save_close)
    monkeypatch.setattr(runtime_module.asyncio, "sleep", AsyncMock())
    runtime._broker.get_orders = AsyncMock(return_value=[])
    runtime._broker.get_positions = AsyncMock(return_value=[])
    runtime._broker.get_option_chain = AsyncMock(
        return_value=[
            _make_chain_snapshot(
                underlying="SPY",
                expiry=date(2026, 4, 13),
                strike=677.0,
                right="P",
                bid=0.07,
                ask=0.09,
                delta=-0.20,
            ),
            _make_chain_snapshot(
                underlying="SPY",
                expiry=date(2026, 4, 13),
                strike=675.0,
                right="P",
                bid=0.01,
                ask=0.03,
                delta=-0.08,
            ),
            _make_chain_snapshot(
                underlying="SPY",
                expiry=date(2026, 4, 13),
                strike=684.0,
                right="C",
                bid=0.07,
                ask=0.09,
                delta=0.16,
            ),
            _make_chain_snapshot(
                underlying="SPY",
                expiry=date(2026, 4, 13),
                strike=686.0,
                right="C",
                bid=0.01,
                ask=0.02,
                delta=0.07,
            ),
        ]
    )
    runtime._broker.place_multi_leg_option_order = AsyncMock(
        side_effect=[
            type(
                "Order", (), {"filled_avg_price": 0.13, "status": "filled", "order_id": "put_close"}
            )(),
            type(
                "Order",
                (),
                {"filled_avg_price": 0.05, "status": "filled", "order_id": "call_close"},
            )(),
        ]
    )
    base_time = datetime(2026, 4, 13, 18, 0, tzinfo=UTC)
    runtime._fetch_recent_bars = AsyncMock(
        return_value=[
            _make_bar_at(base_time, 683.3, 1200, 1),
            _make_bar_at(base_time, 683.6, 1500, 0),
        ]
    )

    closed = await runtime._monitor_open_corridor_position(
        position_row=_make_open_corridor_position_row(entry_credit=144.0),
        candidate_data=_make_open_corridor_candidate_data(),
        now_utc=base_time,
    )

    assert closed is True
    assert runtime._broker.place_multi_leg_option_order.await_count == 2
    close_kwargs = save_close.await_args.kwargs
    assert close_kwargs["exit_reason"] == "take_profit"


@pytest.mark.asyncio
async def test_runtime_corridor_close_persists_actual_fill_debit_over_estimate(
    tmp_path: Path,
    monkeypatch,
):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        gamma_provider="none",
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    position_row = _make_open_corridor_position_row(entry_credit=144.0)
    candidate_data = _make_open_corridor_candidate_data()
    save_close = AsyncMock()
    monkeypatch.setattr(runtime_module.zero_dte_persistence, "save_position_close", save_close)
    monkeypatch.setattr(runtime_module.asyncio, "sleep", AsyncMock())
    runtime._broker.get_orders = AsyncMock(return_value=[])
    runtime._broker.get_positions = AsyncMock(return_value=[])
    runtime._broker.place_multi_leg_option_order = AsyncMock(
        side_effect=[
            type(
                "Order", (), {"filled_avg_price": 0.13, "status": "filled", "order_id": "put_close"}
            )(),
            type(
                "Order",
                (),
                {"filled_avg_price": 0.05, "status": "filled", "order_id": "call_close"},
            )(),
        ]
    )

    closed = await runtime._close_open_corridor_position(
        position_row=position_row,
        candidate_data=candidate_data,
        exit_decision=runtime_module.ExitDecision(
            action=runtime_module.ExitAction.TAKE_PROFIT,
            reason_codes=["profit_capture_67%"],
        ),
        now_utc=datetime(2026, 4, 13, 18, 0, tzinfo=UTC),
        estimated_debit_to_close=0.48,
    )

    assert closed is True
    assert runtime._broker.place_option_order.await_count == 0
    assert runtime._broker.place_multi_leg_option_order.await_count == 2
    first_close = runtime._broker.place_multi_leg_option_order.await_args_list[0].kwargs
    assert first_close["qty"] == 3
    save_close.assert_awaited_once_with(
        trade_id="index_reaction_trade_1",
        exit_debit=0.54,
        realized_pnl=90.0,
        exit_reason="take_profit",
        closed_at=datetime(2026, 4, 13, 18, 0, tzinfo=UTC),
    )


@pytest.mark.asyncio
async def test_runtime_corridor_close_uses_vertical_mlegs_to_avoid_uncovered_exit(
    tmp_path: Path,
    monkeypatch,
):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        gamma_provider="none",
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    position_row = _make_open_corridor_position_row(entry_credit=144.0)
    candidate_data = _make_open_corridor_candidate_data()
    save_close = AsyncMock()
    monkeypatch.setattr(runtime_module.zero_dte_persistence, "save_position_close", save_close)
    monkeypatch.setattr(runtime_module.asyncio, "sleep", AsyncMock())
    runtime._broker.get_orders = AsyncMock(return_value=[])
    runtime._broker.get_positions = AsyncMock(return_value=[])
    runtime._broker.place_multi_leg_option_order = AsyncMock(
        side_effect=[
            type(
                "Order", (), {"filled_avg_price": 0.22, "status": "filled", "order_id": "put_close"}
            )(),
            type(
                "Order",
                (),
                {"filled_avg_price": 0.32, "status": "filled", "order_id": "call_close"},
            )(),
        ]
    )

    closed = await runtime._close_open_corridor_position(
        position_row=position_row,
        candidate_data=candidate_data,
        exit_decision=runtime_module.ExitDecision(
            action=runtime_module.ExitAction.TAKE_PROFIT,
            reason_codes=["profit_capture_67%"],
        ),
        now_utc=datetime(2026, 4, 13, 18, 0, tzinfo=UTC),
        estimated_debit_to_close=0.80,
    )

    assert closed is True
    runtime._broker.place_option_order.assert_not_called()
    assert runtime._broker.place_multi_leg_option_order.await_count == 2
    first_close = runtime._broker.place_multi_leg_option_order.await_args_list[0].kwargs
    second_close = runtime._broker.place_multi_leg_option_order.await_args_list[1].kwargs
    assert first_close["legs"] == [
        {
            "right": "PUT",
            "expiry": date(2026, 4, 13),
            "strike": 677.0,
            "side": "buy",
            "position_intent": "buy_to_close",
        },
        {
            "right": "PUT",
            "expiry": date(2026, 4, 13),
            "strike": 675.0,
            "side": "sell",
            "position_intent": "sell_to_close",
        },
    ]
    assert second_close["legs"] == [
        {
            "right": "CALL",
            "expiry": date(2026, 4, 13),
            "strike": 684.0,
            "side": "buy",
            "position_intent": "buy_to_close",
        },
        {
            "right": "CALL",
            "expiry": date(2026, 4, 13),
            "strike": 686.0,
            "side": "sell",
            "position_intent": "sell_to_close",
        },
    ]
    save_close.assert_awaited_once_with(
        trade_id="index_reaction_trade_1",
        exit_debit=1.62,
        realized_pnl=-18.0,
        exit_reason="take_profit",
        closed_at=datetime(2026, 4, 13, 18, 0, tzinfo=UTC),
    )


@pytest.mark.asyncio
async def test_runtime_corridor_stop_out_registers_spy_directional_handoff(
    tmp_path: Path,
    monkeypatch,
):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        gamma_provider="none",
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    position_row = _make_open_corridor_position_row(entry_credit=144.0)
    candidate_data = _make_open_corridor_candidate_data()
    save_close = AsyncMock()
    monkeypatch.setattr(runtime_module.zero_dte_persistence, "save_position_close", save_close)
    monkeypatch.setattr(runtime_module.asyncio, "sleep", AsyncMock())
    runtime._broker.get_orders = AsyncMock(return_value=[])
    runtime._broker.get_positions = AsyncMock(return_value=[])
    runtime._broker.place_multi_leg_option_order = AsyncMock(
        side_effect=[
            type(
                "Order", (), {"filled_avg_price": 0.22, "status": "filled", "order_id": "put_close"}
            )(),
            type(
                "Order",
                (),
                {"filled_avg_price": 0.32, "status": "filled", "order_id": "call_close"},
            )(),
        ]
    )
    base_time = datetime(2026, 4, 13, 18, 0, tzinfo=UTC)
    runtime._fetch_recent_bars = AsyncMock(
        return_value=[
            _make_bar_at(base_time, 686.8, 1200, 1),
            _make_bar_at(base_time, 687.6, 1500, 0),
        ]
    )

    closed = await runtime._close_open_corridor_position(
        position_row=position_row,
        candidate_data=candidate_data,
        exit_decision=runtime_module.ExitDecision(
            action=runtime_module.ExitAction.STOP_OUT,
            reason_codes=["stop_loss_2x_credit"],
            severity=runtime_module.RiskSeverity.WARNING,
        ),
        now_utc=base_time,
        estimated_debit_to_close=1.62,
    )

    assert closed is True
    handoff = runtime._active_corridor_stop_handoff(symbol="SPY", now_utc=base_time)
    assert handoff is not None
    assert handoff["direction"] == "up"
    assert handoff["reference_level"] == pytest.approx(684.0)


@pytest.mark.asyncio
async def test_runtime_force_flats_open_corridor_in_force_flat_window(
    tmp_path: Path,
    monkeypatch,
):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        gamma_provider="none",
        entry_start_time="09:30",
        entry_end_time="10:00",
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    monkeypatch.setattr(
        runtime_module.zero_dte_persistence,
        "get_open_positions",
        AsyncMock(return_value=[_make_open_corridor_position_row()]),
    )
    monkeypatch.setattr(
        runtime_module.zero_dte_persistence,
        "get_candidate_for_trade",
        AsyncMock(return_value=_make_open_corridor_candidate_data()),
    )
    monkeypatch.setattr(
        runtime_module.zero_dte_persistence,
        "save_position_mark",
        AsyncMock(),
    )
    save_close = AsyncMock()
    monkeypatch.setattr(runtime_module.zero_dte_persistence, "save_position_close", save_close)
    monkeypatch.setattr(runtime_module.asyncio, "sleep", AsyncMock())
    runtime._broker.get_orders = AsyncMock(return_value=[])
    runtime._broker.get_option_chain = AsyncMock()
    runtime._broker.place_multi_leg_option_order = AsyncMock(
        side_effect=[
            type("Order", (), {"status": "pending_new", "order_id": "f1"})(),
            type("Order", (), {"status": "pending_new", "order_id": "f2"})(),
        ]
    )
    runtime._broker.get_positions = AsyncMock(return_value=[])

    # 19:35 UTC = 15:35 ET — inside the new per-engine force_flat window
    # [15:30, 15:45). Was 18:45 UTC / 14:45 ET when the runtime used the
    # shared singleton's [14:30, 15:00) window; the per-engine override moved
    # the boundary later for index_reaction.
    decisions = await runtime.run_cycle(
        now=datetime(2026, 4, 13, 19, 35, tzinfo=UTC),
        dry_run=False,
    )

    assert decisions == []
    runtime._broker.get_option_chain.assert_not_called()
    save_close.assert_awaited_once()
    assert runtime._broker.place_multi_leg_option_order.await_count == 2
    first_close = runtime._broker.place_multi_leg_option_order.await_args_list[0].kwargs
    assert first_close["qty"] == 3
    assert first_close["legs"][0]["side"] == "buy"
    assert first_close["legs"][0]["strike"] == 677.0


@pytest.mark.asyncio
async def test_runtime_phantom_closes_expired_corridor_without_broker_legs(
    tmp_path: Path,
    monkeypatch,
):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        gamma_provider="none",
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    position_row = _make_open_corridor_position_row(entry_credit=144.0)
    candidate_data = _make_open_corridor_candidate_data(expiry=date(2026, 4, 20))
    save_close = AsyncMock()
    monkeypatch.setattr(runtime_module.zero_dte_persistence, "save_position_close", save_close)
    runtime._broker.get_orders = AsyncMock(return_value=[])
    runtime._broker.get_positions = AsyncMock(return_value=[])
    runtime._broker.get_option_chain = AsyncMock()

    closed = await runtime._monitor_open_corridor_position(
        position_row=position_row,
        candidate_data=candidate_data,
        now_utc=datetime(2026, 4, 21, 14, 0, tzinfo=UTC),
    )

    assert closed is True
    runtime._broker.get_option_chain.assert_not_called()
    save_close.assert_awaited_once_with(
        trade_id="index_reaction_trade_1",
        exit_debit=0.0,
        realized_pnl=144.0,
        exit_reason="expired_no_broker_position",
        closed_at=datetime(2026, 4, 21, 14, 0, tzinfo=UTC),
    )


@pytest.mark.asyncio
async def test_runtime_exits_open_corridor_when_projected_range_breaks_with_confirmation(
    tmp_path: Path,
    monkeypatch,
):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        gamma_provider="none",
        intraday_snapshot_times=(),
        breakout_max_distance_pct=0.005,
        confirmation_bars=2,
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    position_row = _make_open_corridor_position_row(entry_credit=144.0)
    candidate_data = _make_open_corridor_candidate_data(lower_bound=678.0, upper_bound=683.0)
    runtime._broker.get_orders = AsyncMock(return_value=[])
    runtime._broker.get_positions = AsyncMock(return_value=[])
    runtime._broker.get_option_chain = AsyncMock()
    runtime._fetch_recent_bars = AsyncMock(
        return_value=[
            BrokerBar(
                symbol="SPY",
                timestamp=datetime(2026, 4, 13, 17, 50, tzinfo=UTC),
                open=686.5,
                high=686.9,
                low=686.3,
                close=686.8,
                volume=1200,
            ),
            BrokerBar(
                symbol="SPY",
                timestamp=datetime(2026, 4, 13, 17, 55, tzinfo=UTC),
                open=687.0,
                high=687.8,
                low=686.9,
                close=687.6,
                volume=1500,
            ),
        ]
    )
    close_open = AsyncMock(return_value=True)
    runtime._close_open_corridor_position = close_open

    closed = await runtime._monitor_open_corridor_position(
        position_row=position_row,
        candidate_data=candidate_data,
        now_utc=datetime(2026, 4, 13, 18, 0, tzinfo=UTC),
    )

    assert closed is True
    runtime._broker.get_option_chain.assert_not_called()
    assert "SPY" in runtime._symbols_in_directional_reentry_cooldown(
        datetime(2026, 4, 13, 18, 0, tzinfo=UTC)
    )
    close_kwargs = close_open.await_args.kwargs
    assert close_kwargs["exit_decision"].action == runtime_module.ExitAction.STOP_OUT
    assert close_kwargs["exit_decision"].reason_codes[0] == "range_failed_upside"


@pytest.mark.asyncio
async def test_runtime_execute_decision_blocks_directional_reentry_during_cooldown(tmp_path: Path):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        gamma_provider="none",
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    runtime._register_directional_reentry_cooldown(
        symbols={"SPY"},
        now_utc=datetime(2026, 4, 13, 18, 0, tzinfo=UTC),
    )
    decision = IndexEntryDecision(
        symbol="SPY",
        decision="enter",
        reason="bullish_breakout_confirmed",
        option_type="call",
        reference_level=683.0,
        snapshot_state="compression",
        gamma_regime="trend",
        confidence=0.72,
    )

    executed = await runtime.execute_decision(
        decision=decision,
        positioning=_make_snapshot(),
        gamma=None,
        price=687.0,
        now=datetime(2026, 4, 13, 18, 1, tzinfo=UTC),
        dry_run=True,
    )

    assert executed is False


@pytest.mark.asyncio
async def test_runtime_allows_spy_transition_handoff_after_corridor_stop_out(
    tmp_path: Path, monkeypatch
):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        gamma_provider="none",
        dry_run=True,
        intraday_snapshot_times=(),
    )
    trend_gamma = classify_gamma_regime(
        symbol="SPY",
        price=510.6,
        flip_level=509.0,
        gex_sign="negative",
        gex_magnitude=4.0,
        nearest_wall=520.0,
        as_of=datetime(2026, 3, 31, 14, 0, tzinfo=UTC),
        config=cfg,
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(trend_gamma),
        candidate_selector=AsyncMock(return_value=_make_candidate()),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    runtime.build_and_persist_snapshots = AsyncMock(return_value={"SPY": _make_snapshot()})
    runtime._manage_open_corridor_positions = AsyncMock(return_value=set())
    runtime._open_position_underlyings = AsyncMock(return_value=set())
    base_time = datetime(2026, 3, 31, 14, 0, tzinfo=UTC)
    runtime._fetch_recent_bars = AsyncMock(
        return_value=[
            _make_bar_at(base_time, 510.7, 1_000, 1),
            _make_bar_at(base_time, 511.1, 1_200, 0),
        ]
    )
    runtime._overlay_shared_intraday_alerts = lambda **kwargs: kwargs["positioning"]
    runtime._maybe_log_gamma_staleness = lambda **kwargs: []
    runtime._is_gamma_expired = lambda **kwargs: False
    runtime._broker.get_snapshots = AsyncMock(
        return_value={
            "SPY": BrokerSnapshot(symbol="SPY", last=511.1, bid=511.0, ask=511.2, volume=1_000_000)
        }
    )
    runtime._register_corridor_stop_handoff(
        symbol="SPY",
        direction="up",
        reference_level=510.0,
        now_utc=datetime(2026, 3, 31, 13, 57, tzinfo=UTC),
    )
    execute_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(runtime, "execute_decision", execute_mock)
    monkeypatch.setattr(
        runtime_module,
        "classify_range_trend_regime",
        lambda **kwargs: _make_range_trend_regime("transition"),
    )
    decision = IndexEntryDecision(
        symbol="SPY",
        decision="enter",
        reason="bullish_breakout_confirmed",
        option_type="call",
        reference_level=510.0,
        snapshot_state="compression",
        gamma_regime="trend",
        confidence=0.72,
    )
    monkeypatch.setattr(
        runtime_module,
        "explain_index_entry_trigger",
        lambda **kwargs: (decision, []),
    )

    decisions = await runtime.run_cycle(now=base_time, dry_run=True)

    assert decisions == [decision]
    execute_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_runtime_blocks_trade_without_same_day_actionable_uw_flow(
    tmp_path: Path, caplog, monkeypatch
):
    # Use QQQ (no corridor policy) so the single-leg UW flow filter is exercised.
    # SPY now exclusively routes through the iron corridor path.
    cfg = IndexReactionConfig(
        symbols=("QQQ",),
        snapshot_directory=str(tmp_path),
        allow_trading_without_gamma=False,
        gamma_provider="none",
        dry_run=True,
        entry_start_time="09:30",
        entry_end_time="15:30",
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(
            classify_gamma_regime(
                symbol="QQQ",
                price=510.6,
                flip_level=509.0,
                gex_sign="negative",
                gex_magnitude=4.0,
                nearest_wall=520.0,
                as_of=datetime(2026, 4, 6, 14, 0, tzinfo=UTC),
                config=cfg,
            )
        ),
        candidate_selector=AsyncMock(return_value=_make_candidate()),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    persist_index_flow_records(
        [
            {
                "ticker": "QQQ",
                "type": "call",
                "strike": 510.0,
                "total_premium": 12_000_000.0,
                "side": "ask",
                "volume": 3000,
                "open_interest": 1000,
                "expiration": "2026-04-04",
                "created_at": "2026-04-03T15:15:00Z",
            }
        ],
        config=cfg,
    )
    qqq_positioning = replace(
        _make_snapshot(),
        symbol="QQQ",
        created_at=datetime(2026, 4, 6, 13, 30, tzinfo=UTC),
        valid_until=datetime(2026, 4, 6, 20, 0, tzinfo=UTC),
        state="bullish_pressure",
        confidence=0.72,
        pressure_score=5.0,
        bullish_flow_score=6.0,
        bearish_flow_score=1.0,
        actionable_flow_count=2,
        bullish_flow_count=2,
        bearish_flow_count=0,
        support_zones=(
            PriceZone(
                level=508.0,
                strength=0.6,
                score=3.0,
                hit_count=1,
                kind="support",
                dominant_bias="bullish",
            ),
        ),
        resistance_zones=(
            PriceZone(
                level=510.0,
                strength=0.8,
                score=4.5,
                hit_count=2,
                kind="resistance",
                dominant_bias="bullish",
            ),
        ),
    )
    runtime.build_and_persist_snapshots = AsyncMock(return_value={"QQQ": qqq_positioning})
    runtime._broker.get_account = AsyncMock(
        return_value=type("Account", (), {"equity": 50_000.0})()
    )
    runtime._broker.get_positions = AsyncMock(return_value=[])
    runtime._broker.get_snapshots = AsyncMock(
        return_value={
            "QQQ": BrokerSnapshot(symbol="QQQ", last=510.6, bid=510.5, ask=510.7, volume=1_500_000)
        }
    )
    runtime._broker.get_bars = AsyncMock(
        return_value=[
            _make_bar_at(datetime(2026, 4, 6, 14, 0, tzinfo=UTC), 509.7, 1000, 3),
            _make_bar_at(datetime(2026, 4, 6, 14, 0, tzinfo=UTC), 509.8, 1200, 2),
            _make_bar_at(datetime(2026, 4, 6, 14, 0, tzinfo=UTC), 510.2, 2200, 1),
            _make_bar_at(datetime(2026, 4, 6, 14, 0, tzinfo=UTC), 510.5, 2600, 0),
        ]
    )
    monkeypatch.setattr(
        runtime_module,
        "classify_range_trend_regime",
        lambda **kwargs: _make_range_trend_regime("trend"),
    )
    with caplog.at_level("INFO"):
        decisions = await runtime.run_cycle(
            now=datetime(2026, 4, 6, 14, 0, tzinfo=UTC), dry_run=True
        )

    assert decisions == []
    assert "uw_same_day_flow_missing" in caplog.text
    runtime._candidate_selector.assert_not_awaited()


@pytest.mark.asyncio
async def test_runtime_blocks_expired_gamma_snapshot(tmp_path: Path, caplog):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        gamma_warn_age_hours=8,
        gamma_max_age_hours=12,
        dry_run=True,
        entry_start_time="09:30",
        entry_end_time="15:30",
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(
            classify_gamma_regime(
                symbol="SPY",
                price=510.6,
                flip_level=509.0,
                gex_sign="negative",
                gex_magnitude=4.0,
                nearest_wall=520.0,
                as_of=datetime(2026, 3, 31, 0, 0, tzinfo=UTC),
                config=cfg,
            )
        ),
        candidate_selector=AsyncMock(return_value=_make_candidate()),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    runtime._uw_client.get_market_tide = AsyncMock(return_value=[])
    runtime._broker.get_snapshots = AsyncMock(
        side_effect=[
            {
                "SPY": BrokerSnapshot(
                    symbol="SPY", last=509.5, bid=509.4, ask=509.6, volume=1_200_000
                )
            },
            {
                "SPY": BrokerSnapshot(
                    symbol="SPY", last=510.6, bid=510.5, ask=510.7, volume=1_500_000
                )
            },
        ]
    )
    runtime._broker.get_bars = AsyncMock(
        return_value=[
            _make_bar_at(datetime(2026, 4, 1, 18, 0, tzinfo=UTC), 509.7, 1000, 3),
            _make_bar_at(datetime(2026, 4, 1, 18, 0, tzinfo=UTC), 509.8, 1200, 2),
            _make_bar_at(datetime(2026, 4, 1, 18, 0, tzinfo=UTC), 510.2, 2200, 1),
            _make_bar_at(datetime(2026, 4, 1, 18, 0, tzinfo=UTC), 510.5, 2600, 0),
        ]
    )
    persist_index_flow_records(
        [
            {
                "ticker": "SPY",
                "type": "call",
                "strike": 510.0,
                "total_premium": 12_000_000.0,
                "side": "ask",
                "volume": 3000,
                "open_interest": 1000,
                "expiration": "2026-04-04",
                "created_at": "2026-03-31T08:15:00Z",
            }
        ],
        config=cfg,
    )

    with caplog.at_level("INFO"):
        decisions = await runtime.run_cycle(
            now=datetime(2026, 4, 1, 18, 0, tzinfo=UTC), dry_run=True
        )

    assert decisions == []
    assert "gamma_expired" in caplog.text


@pytest.mark.asyncio
async def test_runtime_refreshes_stale_file_gamma_from_uw(tmp_path: Path):
    gamma_path = tmp_path / "gamma_snapshot.json"
    gamma_path.write_text(
        '{\n  "generated_at": "2026-03-31T00:00:00+00:00",\n  "snapshots": {\n    "SPY": {\n      "symbol": "SPY",\n      "as_of": "2026-03-31T00:00:00+00:00",\n      "flip_level": 500.0,\n      "gex_sign": "negative",\n      "gex_magnitude": 1.0,\n      "nearest_wall": 505.0\n    }\n  }\n}\n',
        encoding="utf-8",
    )
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        gamma_provider="file",
        gamma_snapshot_path=str(gamma_path),
        gamma_warn_age_hours=8,
        gamma_max_age_hours=24,
        dry_run=True,
        entry_start_time="09:30",
        entry_end_time="15:30",
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        candidate_selector=AsyncMock(return_value=None),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    runtime._uw_client.get_market_tide = AsyncMock(return_value=[])
    runtime._uw_client.get_greek_exposure = AsyncMock(
        return_value=[{"call_gamma": -10.0, "put_gamma": 1.0}]
    )
    runtime._uw_client.get_spot_exposures_by_strike = AsyncMock(
        return_value=[
            {"strike": 500.0, "call_gamma_oi": -8.0, "put_gamma_oi": 1.0, "price": 510.0},
            {"strike": 520.0, "call_gamma_oi": 10.0, "put_gamma_oi": 1.0, "price": 510.0},
        ]
    )
    runtime._broker.get_snapshots = AsyncMock(
        side_effect=[
            {
                "SPY": BrokerSnapshot(
                    symbol="SPY", last=509.5, bid=509.4, ask=509.6, volume=1_200_000
                )
            },
            {
                "SPY": BrokerSnapshot(
                    symbol="SPY", last=510.6, bid=510.5, ask=510.7, volume=1_500_000
                )
            },
        ]
    )
    runtime._broker.get_bars = AsyncMock(
        return_value=[
            _make_bar_at(datetime(2026, 4, 1, 18, 0, tzinfo=UTC), 509.7, 1000, 3),
            _make_bar_at(datetime(2026, 4, 1, 18, 0, tzinfo=UTC), 509.8, 1200, 2),
            _make_bar_at(datetime(2026, 4, 1, 18, 0, tzinfo=UTC), 510.2, 2200, 1),
            _make_bar_at(datetime(2026, 4, 1, 18, 0, tzinfo=UTC), 510.5, 2600, 0),
        ]
    )
    persist_index_flow_records(
        [
            {
                "ticker": "SPY",
                "type": "call",
                "strike": 510.0,
                "total_premium": 12_000_000.0,
                "side": "ask",
                "volume": 3000,
                "open_interest": 1000,
                "expiration": "2026-04-04",
                "created_at": "2026-04-01T08:15:00Z",
            }
        ],
        config=cfg,
    )

    await runtime.build_and_persist_snapshots(now=datetime(2026, 4, 1, 17, 30, tzinfo=UTC))

    payload = gamma_path.read_text(encoding="utf-8")
    assert '"provider": "uw"' in payload
    runtime._uw_client.get_greek_exposure.assert_awaited_once_with("SPY", timeframe="2M")


@pytest.mark.asyncio
async def test_runtime_build_snapshot_hydrates_shared_flow_artifact_when_missing(tmp_path: Path):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        min_flow_premium=5_000_000.0,
    )
    broker = AsyncMock()
    broker.get_snapshots = AsyncMock(
        return_value={
            "SPY": BrokerSnapshot(symbol="SPY", last=510.0, bid=509.9, ask=510.1, volume=1_000_000)
        }
    )
    uw_client = AsyncMock()
    uw_client.get_market_tide = AsyncMock(return_value=[])

    async def _hydrate():
        persist_index_flow_records(
            [
                {
                    "ticker": "SPY",
                    "type": "call",
                    "strike": 512.0,
                    "total_premium": 12_000_000.0,
                    "side": "ask",
                    "volume": 3000,
                    "open_interest": 1000,
                    "expiration": "2026-04-04",
                    "created_at": "2026-03-31T08:15:00Z",
                }
            ],
            config=cfg,
        )
        return 1

    runtime = IndexReactionRuntime(
        config=cfg,
        broker=broker,
        uw_client=uw_client,
        shared_flow_hydrator=_hydrate,
    )

    built = await runtime.build_and_persist_snapshots(now=datetime(2026, 3, 31, 13, 30, tzinfo=UTC))

    assert "SPY" in built


@pytest.mark.asyncio
async def test_runtime_load_snapshots_filters_expired_rows(tmp_path: Path):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        snapshot_ttl_hours=1,
        min_flow_premium=5_000_000.0,
    )
    broker = AsyncMock()
    broker.get_snapshots = AsyncMock(
        return_value={
            "SPY": BrokerSnapshot(symbol="SPY", last=510.0, bid=509.9, ask=510.1, volume=1_000_000)
        }
    )
    uw_client = AsyncMock()
    uw_client.get_market_tide = AsyncMock(return_value=[])
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=broker,
        uw_client=uw_client,
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    persist_index_flow_records(
        [
            {
                "ticker": "SPY",
                "type": "call",
                "strike": 512.0,
                "total_premium": 12_000_000.0,
                "side": "ask",
                "volume": 3000,
                "open_interest": 1000,
                "expiration": "2026-04-04",
                "created_at": "2026-03-31T08:15:00Z",
            }
        ],
        config=cfg,
    )

    await runtime.build_and_persist_snapshots(now=datetime(2026, 3, 31, 13, 30, tzinfo=UTC))
    loaded = runtime.load_snapshots(now=datetime(2026, 3, 31, 15, 0, tzinfo=UTC))

    assert loaded == {}


@pytest.mark.asyncio
async def test_runtime_close_shuts_down_clients(tmp_path: Path):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
    )
    gamma_provider = _ClosableProvider()
    uw_client = AsyncMock()
    uw_client.close = AsyncMock()
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=uw_client,
        gamma_provider=gamma_provider,
    )

    await runtime.close()

    assert gamma_provider.closed is True
    uw_client.close.assert_awaited_once()


def test_runtime_runs_only_one_snapshot_per_premarket_window(tmp_path: Path):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        premarket_snapshot_times=("08:00", "09:20"),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
    )
    first_window = datetime(2026, 3, 31, 12, 30, tzinfo=UTC)  # 08:30 ET
    second_window = datetime(2026, 3, 31, 13, 25, tzinfo=UTC)  # 09:25 ET

    assert runtime._should_run_premarket_snapshot(first_window) is True

    runtime._completed_premarket_snapshot_slots.add("2026-03-31:08:00")
    assert runtime._should_run_premarket_snapshot(first_window) is False
    assert runtime._should_run_premarket_snapshot(second_window) is True
    runtime._completed_premarket_snapshot_slots.add("2026-03-31:09:20")
    assert runtime._should_run_premarket_snapshot(second_window) is False


def test_runtime_runs_only_one_snapshot_per_intraday_window(tmp_path: Path):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        intraday_snapshot_times=("11:00", "13:30"),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
    )
    first_window = datetime(2026, 3, 31, 16, 5, tzinfo=UTC)  # 11:05 ET
    second_window = datetime(2026, 3, 31, 17, 0, tzinfo=UTC)  # 13:00 ET
    third_window = datetime(2026, 3, 31, 17, 35, tzinfo=UTC)  # 13:35 ET

    assert runtime._should_run_intraday_snapshot(first_window) is True

    runtime._completed_intraday_snapshot_slots.add("2026-03-31:11:00")
    assert runtime._should_run_intraday_snapshot(second_window) is False
    assert runtime._should_run_intraday_snapshot(third_window) is True

    runtime._completed_intraday_snapshot_slots.add("2026-03-31:13:30")
    assert runtime._should_run_intraday_snapshot(third_window) is False


def test_runtime_entry_window_starts_15_minutes_after_open(tmp_path: Path):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
    )
    et = ZoneInfo("America/New_York")
    before_window = datetime(2026, 3, 31, 9, 40, tzinfo=et)
    at_window = datetime(2026, 3, 31, 9, 45, tzinfo=et)

    assert runtime._is_entry_window(before_window) is False
    assert runtime._is_entry_window(at_window) is True


def test_runtime_overlays_shared_intraday_alert_rows(tmp_path: Path):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        material_update_premium=10_000_000.0,
        min_flow_premium=5_000_000.0,
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
    )
    base = _make_snapshot()
    persist_index_flow_records(
        [
            {
                "ticker": "SPY",
                "type": "call",
                "strike": 515.0,
                "expiration": "2026-04-04",
                "total_premium": 15_000_000.0,
                "side": "ask",
                "volume": 3000,
                "open_interest": 1000,
                "created_at": "2026-03-31T14:05:00Z",
                "all_opening_trades": True,
                "volume_oi_ratio": 3.0,
            }
        ],
        config=cfg,
    )

    merged = runtime._overlay_shared_intraday_alerts(
        symbol="SPY",
        positioning=base,
        price=510.5,
        now_utc=datetime(2026, 3, 31, 14, 10, tzinfo=UTC),
    )

    assert merged.source_flow_count > base.source_flow_count
    assert any(zone.level >= 514.5 for zone in merged.resistance_zones)


@pytest.mark.asyncio
async def test_runtime_rebuilds_snapshot_in_intraday_window(tmp_path: Path):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        intraday_snapshot_times=("11:00", "13:30"),
        entry_start_time="09:30",
        entry_end_time="15:30",
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(return_value=None),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    persisted_snapshot = replace(
        _make_snapshot(),
        created_at=datetime(2026, 3, 31, 13, 30, tzinfo=UTC),
        valid_until=datetime(2026, 4, 1, 7, 30, tzinfo=UTC),
    )
    path = Path(cfg.snapshot_directory) / "session_snapshot_20260331.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '{\n  "generated_at": "2026-03-31T13:30:00+00:00",\n  "snapshots": {\n'
        '    "SPY": {\n'
        '      "symbol": "SPY",\n'
        '      "created_at": "2026-03-31T13:30:00+00:00",\n'
        '      "valid_until": "2026-04-01T07:30:00+00:00",\n'
        '      "state": "bullish_pressure",\n'
        '      "confidence": 0.8,\n'
        '      "pressure_score": 6.0,\n'
        '      "bullish_flow_score": 8.0,\n'
        '      "bearish_flow_score": 2.0,\n'
        '      "support_zones": [],\n'
        '      "resistance_zones": [],\n'
        '      "market_tide_bias": "unavailable",\n'
        '      "expiration_profile": {},\n'
        '      "source_flow_count": 1,\n'
        '      "source_rows_considered": 1,\n'
        '      "invalidation_reason": ""\n'
        "    }\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    rebuilt_snapshot = replace(
        persisted_snapshot,
        created_at=datetime(2026, 3, 31, 16, 5, tzinfo=UTC),
        source_flow_count=4,
    )
    runtime.build_and_persist_snapshots = AsyncMock(return_value={"SPY": rebuilt_snapshot})  # type: ignore[method-assign]
    runtime._broker.get_snapshots = AsyncMock(
        return_value={
            "SPY": BrokerSnapshot(symbol="SPY", last=510.6, bid=510.5, ask=510.7, volume=1_500_000)
        }
    )
    runtime._broker.get_bars = AsyncMock(
        return_value=[
            _make_bar_at(datetime(2026, 3, 31, 16, 5, tzinfo=UTC), 509.7, 1000, 3),
            _make_bar_at(datetime(2026, 3, 31, 16, 5, tzinfo=UTC), 509.8, 1200, 2),
        ]
    )

    await runtime.run_cycle(now=datetime(2026, 3, 31, 16, 5, tzinfo=UTC), dry_run=True)

    runtime.build_and_persist_snapshots.assert_awaited_once()


def test_runtime_resets_daily_trade_state_on_new_trading_day(tmp_path: Path):
    cfg = IndexReactionConfig(
        symbols=("SPY", "QQQ"),
        snapshot_directory=str(tmp_path),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
    )
    runtime._entered_symbols.update({"SPY", "QQQ"})
    runtime._entered_trade_count = 2
    runtime._completed_premarket_snapshot_slots.add("2026-03-31:08:00")
    runtime._last_intraday_alert_at["SPY"] = datetime(2026, 3, 31, 14, 0, tzinfo=UTC)
    runtime._state_trading_day = date(2026, 3, 31)

    runtime._reset_daily_state_if_needed(datetime(2026, 4, 1, 13, 30, tzinfo=UTC))

    assert runtime._state_trading_day == date(2026, 4, 1)
    assert runtime._entered_symbols == set()
    assert runtime._entered_trade_count == 0
    assert runtime._completed_premarket_snapshot_slots == set()
    assert runtime._last_intraday_alert_at == {}


def test_daily_reset_discards_legacy_stop_lockout_file(tmp_path: Path):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        gamma_provider="none",
    )
    runtime = IndexReactionRuntime(config=cfg, broker=AsyncMock(), uw_client=AsyncMock())
    runtime._corridor_stop_lockout_file = tmp_path / "stop_lockout.json"
    runtime._corridor_stop_lockout_file.write_text(
        json.dumps({"date": "2026-04-26", "symbols": ["SPY"]}),
        encoding="utf-8",
    )

    runtime._reset_daily_state_if_needed(datetime(2026, 4, 26, 13, 30, tzinfo=UTC))

    assert runtime._corridor_stopped_out_symbols == set()
    assert not runtime._corridor_stop_lockout_file.exists()


def test_stop_lockout_not_reloaded_on_new_day(tmp_path: Path):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        gamma_provider="none",
    )
    runtime = IndexReactionRuntime(config=cfg, broker=AsyncMock(), uw_client=AsyncMock())
    runtime._corridor_stop_lockout_file = tmp_path / "stop_lockout.json"
    runtime._state_trading_day = date(2026, 4, 25)
    runtime._corridor_stopped_out_symbols.add("SPY")
    runtime._persist_stop_lockout()

    reloaded = runtime._load_stop_lockout_for_day(date(2026, 4, 26))
    assert reloaded == set()


# ---------------------------------------------------------------------------
# _hydrate_entered_trade_count_if_needed tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_entered_trade_count_hydrated_from_db_on_day_start(
    tmp_path: Path,
    monkeypatch,
):
    """On the first cycle after startup, _entered_trade_count is loaded from DB
    so a restart on the same day does not reset the daily budget.
    """
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        gamma_provider="none",
        dry_run=True,
        max_trades_per_day=2,
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
    )
    get_count = AsyncMock(return_value=2)
    get_traded_symbols = AsyncMock(return_value=set())
    monkeypatch.setattr(
        runtime_module.zero_dte_persistence,
        "get_todays_trade_count",
        get_count,
    )
    monkeypatch.setattr(
        runtime_module.zero_dte_persistence,
        "get_todays_traded_symbols",
        get_traded_symbols,
    )

    await runtime._hydrate_entered_trade_count_if_needed(date(2026, 4, 27))

    assert runtime._entered_trade_count == 2
    assert runtime._count_hydrated_for_day is True
    get_count.assert_awaited_once_with(
        trading_day=date(2026, 4, 27),
        symbols=["SPY"],
    )
    get_traded_symbols.assert_awaited_once_with(
        trading_day=date(2026, 4, 27),
        symbols=["SPY"],
    )


@pytest.mark.asyncio
async def test_count_hydration_skipped_on_subsequent_calls(tmp_path: Path, monkeypatch):
    """Hydration only queries DB once per trading day; further calls are no-ops."""
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        gamma_provider="none",
        dry_run=True,
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
    )
    runtime._count_hydrated_for_day = True
    runtime._entered_trade_count = 1

    get_count = AsyncMock(return_value=99)
    get_traded_symbols = AsyncMock(return_value=set())
    monkeypatch.setattr(
        runtime_module.zero_dte_persistence,
        "get_todays_trade_count",
        get_count,
    )
    monkeypatch.setattr(
        runtime_module.zero_dte_persistence,
        "get_todays_traded_symbols",
        get_traded_symbols,
    )

    await runtime._hydrate_entered_trade_count_if_needed(date(2026, 4, 27))

    # Both DB calls skipped because the day-flag was already set.
    get_count.assert_not_awaited()
    get_traded_symbols.assert_not_awaited()
    assert runtime._entered_trade_count == 1


@pytest.mark.asyncio
async def test_max_trades_per_day_enforced_after_count_hydration(
    tmp_path: Path,
    monkeypatch,
):
    """After DB hydration returns count == max_trades_per_day, a new corridor
    entry is blocked — simulating a restart after two same-day entries.

    The public entry point (execute_decision / run_cycle) calls hydration;
    we verify that by calling _hydrate_entered_trade_count_if_needed directly,
    then confirming _execute_iron_corridor_candidate honours the updated count.
    """
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        gamma_provider="none",
        dry_run=True,
        max_trades_per_day=2,
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    monkeypatch.setattr(
        runtime_module.zero_dte_persistence,
        "get_todays_trade_count",
        AsyncMock(return_value=2),
    )
    monkeypatch.setattr(
        runtime_module.zero_dte_persistence,
        "get_todays_traded_symbols",
        AsyncMock(return_value=set()),
    )
    save_candidate = AsyncMock()
    monkeypatch.setattr(runtime_module.zero_dte_persistence, "save_candidate", save_candidate)
    monkeypatch.setattr(runtime_module.zero_dte_persistence, "save_risk_decision", AsyncMock())
    runtime._broker.get_positions = AsyncMock(return_value=[])

    # Simulate what run_cycle / execute_decision does: hydrate first
    assert runtime._entered_trade_count == 0
    await runtime._hydrate_entered_trade_count_if_needed(date(2026, 4, 27))
    assert runtime._entered_trade_count == 2

    handled = await runtime._execute_iron_corridor_candidate(
        source_symbol="SPY",
        candidate=_make_corridor_candidate(),
        plan=_make_corridor_plan(),
        gamma=None,
        price=705.8,
        now_utc=datetime(2026, 4, 27, 14, 0, tzinfo=UTC),
        dry_run=True,
    )

    # Entry is blocked because count == max_trades_per_day
    assert handled is True
    save_candidate.assert_not_awaited()


@pytest.mark.asyncio
async def test_same_day_reentry_blocked_for_already_traded_symbol(
    tmp_path: Path,
    monkeypatch,
):
    """Block a corridor entry on a symbol that was already traded today.

    Mirrors the equity-scan PR #30 same-day re-entry block. Today's SPY
    sequence (2026-04-30 corridor #1 +$1,876 → corridor #2 -$1,200)
    motivated this. _entered_symbols comes from in-memory tracking AND
    DB hydration — both routes feed the block.
    """
    cfg = IndexReactionConfig(
        symbols=("SPY", "QQQ"),
        snapshot_directory=str(tmp_path),
        gamma_provider="none",
        dry_run=True,
        max_trades_per_day=2,  # would otherwise allow a 2nd entry
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    # Simulate a successful prior SPY entry today (in-memory state)
    runtime._entered_symbols.add("SPY")
    # Trade count below max (1 of 2) — only the same-symbol check should fire
    runtime._entered_trade_count = 1

    save_candidate = AsyncMock()
    monkeypatch.setattr(runtime_module.zero_dte_persistence, "save_candidate", save_candidate)
    monkeypatch.setattr(runtime_module.zero_dte_persistence, "save_risk_decision", AsyncMock())
    runtime._broker.get_positions = AsyncMock(return_value=[])

    handled = await runtime._execute_iron_corridor_candidate(
        source_symbol="SPY",
        candidate=_make_corridor_candidate(),
        plan=_make_corridor_plan(),
        gamma=None,
        price=712.5,
        now_utc=datetime(2026, 4, 30, 14, 0, tzinfo=UTC),
        dry_run=True,
    )

    assert handled is True  # block returns True (handled, but no entry)
    save_candidate.assert_not_awaited()


@pytest.mark.asyncio
async def test_same_day_reentry_block_does_not_affect_different_symbol(
    tmp_path: Path,
    monkeypatch,
):
    """SPY traded today must not block a QQQ entry — cross-symbol days remain allowed."""
    cfg = IndexReactionConfig(
        symbols=("SPY", "QQQ"),
        snapshot_directory=str(tmp_path),
        gamma_provider="none",
        dry_run=True,
        max_trades_per_day=2,
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    runtime._entered_symbols.add("SPY")  # SPY traded earlier
    runtime._entered_trade_count = 1

    # Mock the persistence call that fires immediately AFTER the same-day block
    # — observing this lets us assert "block did not fire" without coupling to
    # the rest of the entry pipeline.
    persist_candidate = AsyncMock()
    monkeypatch.setattr(runtime, "_persist_corridor_candidate", persist_candidate)
    monkeypatch.setattr(runtime_module.zero_dte_persistence, "save_risk_decision", AsyncMock())
    runtime._broker.get_positions = AsyncMock(return_value=[])

    await runtime._execute_iron_corridor_candidate(
        source_symbol="QQQ",  # different symbol
        candidate=_make_corridor_candidate(symbol="QQQ"),  # execution_symbol also QQQ
        plan=_make_corridor_plan(symbol="QQQ"),  # plan symbol consistent with candidate
        gamma=None,
        price=440.0,
        now_utc=datetime(2026, 4, 30, 14, 0, tzinfo=UTC),
        dry_run=True,
    )

    # Block should NOT fire — QQQ wasn't traded today. Execution continued
    # past the same-day check into _persist_corridor_candidate.
    persist_candidate.assert_awaited()


@pytest.mark.asyncio
async def test_same_day_reentry_block_survives_restart_via_db_hydration(
    tmp_path: Path,
    monkeypatch,
):
    """After a runtime restart, _entered_symbols is rebuilt from DB.

    Simulates: yesterday's process opened SPY then crashed; today's process
    starts up, calls _hydrate_entered_trade_count_if_needed, which now also
    pulls the set of traded symbols. A subsequent SPY corridor attempt is
    blocked.
    """
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        gamma_provider="none",
        dry_run=True,
        max_trades_per_day=2,
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    # Fresh runtime (post-restart) — in-memory set is empty
    assert runtime._entered_symbols == set()

    monkeypatch.setattr(
        runtime_module.zero_dte_persistence,
        "get_todays_trade_count",
        AsyncMock(return_value=1),
    )
    monkeypatch.setattr(
        runtime_module.zero_dte_persistence,
        "get_todays_traded_symbols",
        AsyncMock(return_value={"SPY"}),
    )
    save_candidate = AsyncMock()
    monkeypatch.setattr(runtime_module.zero_dte_persistence, "save_candidate", save_candidate)
    monkeypatch.setattr(runtime_module.zero_dte_persistence, "save_risk_decision", AsyncMock())
    runtime._broker.get_positions = AsyncMock(return_value=[])

    # Hydration runs at start of day / restart
    await runtime._hydrate_entered_trade_count_if_needed(date(2026, 4, 30))
    assert runtime._entered_trade_count == 1
    assert "SPY" in runtime._entered_symbols  # ← key assertion

    # New SPY corridor attempt — should be blocked by same-day re-entry check
    handled = await runtime._execute_iron_corridor_candidate(
        source_symbol="SPY",
        candidate=_make_corridor_candidate(),
        plan=_make_corridor_plan(),
        gamma=None,
        price=712.5,
        now_utc=datetime(2026, 4, 30, 14, 0, tzinfo=UTC),
        dry_run=True,
    )

    assert handled is True
    save_candidate.assert_not_awaited()


@pytest.mark.asyncio
async def test_daily_reset_clears_count_hydration_flag(tmp_path: Path):
    """When the trading day rolls over, _count_hydrated_for_day is reset so
    the new day gets a fresh DB query.
    """
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        gamma_provider="none",
    )
    runtime = IndexReactionRuntime(config=cfg, broker=AsyncMock(), uw_client=AsyncMock())
    runtime._state_trading_day = date(2026, 4, 26)
    runtime._count_hydrated_for_day = True
    runtime._entered_trade_count = 2

    runtime._reset_daily_state_if_needed(datetime(2026, 4, 27, 13, 30, tzinfo=UTC))

    assert runtime._count_hydrated_for_day is False
    assert runtime._entered_trade_count == 0


# ---------------------------------------------------------------------------
# corridor_min_entry_net_credit gate tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_corridor_min_entry_net_credit_blocks_thin_premium(
    tmp_path: Path,
    monkeypatch,
):
    """A candidate with net_credit below corridor_min_entry_net_credit is blocked
    before any DB persistence or broker call, reproducing the T2/T3 scenario where
    compressed premium degraded the risk-reward ratio.
    """
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        gamma_provider="none",
        dry_run=True,
        corridor_min_entry_net_credit=0.40,
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    monkeypatch.setattr(
        runtime_module.zero_dte_persistence,
        "get_todays_trade_count",
        AsyncMock(return_value=0),
    )
    save_candidate = AsyncMock()
    monkeypatch.setattr(
        runtime_module.zero_dte_persistence,
        "save_candidate",
        save_candidate,
    )
    runtime._broker.get_positions = AsyncMock(return_value=[])

    thin_candidate = _make_corridor_candidate()
    thin_candidate.entry_net_credit = 0.27  # below 0.40 floor

    handled = await runtime._execute_iron_corridor_candidate(
        source_symbol="SPY",
        candidate=thin_candidate,
        plan=_make_corridor_plan(),
        gamma=None,
        price=705.8,
        now_utc=datetime(2026, 4, 27, 13, 43, tzinfo=UTC),
        dry_run=True,
    )

    assert handled is True
    assert runtime._entered_trade_count == 0
    save_candidate.assert_not_awaited()


@pytest.mark.asyncio
async def test_corridor_min_entry_net_credit_allows_adequate_premium(
    tmp_path: Path,
    monkeypatch,
):
    """A candidate with net_credit at or above corridor_min_entry_net_credit passes
    the gate and proceeds to the normal entry flow.
    """
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        gamma_provider="none",
        dry_run=True,
        corridor_min_entry_net_credit=0.40,
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    monkeypatch.setattr(
        runtime_module.zero_dte_persistence,
        "get_todays_trade_count",
        AsyncMock(return_value=0),
    )
    save_candidate = AsyncMock()
    monkeypatch.setattr(
        runtime_module.zero_dte_persistence,
        "save_candidate",
        save_candidate,
    )
    monkeypatch.setattr(
        runtime_module.zero_dte_persistence,
        "save_risk_decision",
        AsyncMock(),
    )
    runtime._broker.get_positions = AsyncMock(return_value=[])

    adequate_candidate = _make_corridor_candidate()
    adequate_candidate.entry_net_credit = 0.74  # above 0.40 floor

    await runtime._execute_iron_corridor_candidate(
        source_symbol="SPY",
        candidate=adequate_candidate,
        plan=_make_corridor_plan(),
        gamma=None,
        price=705.8,
        now_utc=datetime(2026, 4, 27, 10, 15, tzinfo=UTC),
        dry_run=True,
    )

    # Gate passed — save_candidate was called (trade entered the normal path)
    save_candidate.assert_awaited_once()


@pytest.mark.asyncio
async def test_corridor_min_entry_net_credit_zero_disables_gate(
    tmp_path: Path,
    monkeypatch,
):
    """corridor_min_entry_net_credit=0 disables the minimum-credit check entirely,
    allowing thin-credit candidates through (legacy behavior).
    """
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        gamma_provider="none",
        dry_run=True,
        corridor_min_entry_net_credit=0.0,
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    monkeypatch.setattr(
        runtime_module.zero_dte_persistence,
        "get_todays_trade_count",
        AsyncMock(return_value=0),
    )
    save_candidate = AsyncMock()
    monkeypatch.setattr(
        runtime_module.zero_dte_persistence,
        "save_candidate",
        save_candidate,
    )
    monkeypatch.setattr(
        runtime_module.zero_dte_persistence,
        "save_risk_decision",
        AsyncMock(),
    )
    runtime._broker.get_positions = AsyncMock(return_value=[])

    thin_candidate = _make_corridor_candidate()
    thin_candidate.entry_net_credit = 0.05  # very thin but gate is disabled

    await runtime._execute_iron_corridor_candidate(
        source_symbol="SPY",
        candidate=thin_candidate,
        plan=_make_corridor_plan(),
        gamma=None,
        price=705.8,
        now_utc=datetime(2026, 4, 27, 10, 15, tzinfo=UTC),
        dry_run=True,
    )

    save_candidate.assert_awaited_once()


@pytest.mark.asyncio
async def test_corridor_fallback_to_directional_spread_on_candidate_failure(
    tmp_path: Path, caplog, monkeypatch
):
    """When corridor candidate builder fails (e.g. no call strikes) and
    the plan has a directional bias, fall back to a directional spread
    using the plan's bias rather than returning empty-handed."""
    bias_path = tmp_path / "morning_market_bias.json"
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        allow_trading_without_gamma=False,
        gamma_provider="none",
        dry_run=True,
        entry_start_time="09:30",
        entry_end_time="15:30",
        intraday_snapshot_times=(),
        directional_spread_enabled=True,
        direction_predictor_router_enabled=True,
        direction_predictor_telemetry_enabled=False,
        corridor_morning_bias_path=str(bias_path),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(
            classify_gamma_regime(
                symbol="SPY",
                price=740.0,
                flip_level=735.0,
                gex_sign="positive",
                gex_magnitude=3.0,
                nearest_wall=745.0,
                as_of=datetime(2026, 5, 11, 14, 0, tzinfo=UTC),
                config=cfg,
            )
        ),
        candidate_selector=AsyncMock(return_value=_make_candidate()),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    _stub_kill_switch_safe(runtime._broker)

    bullish_plan = IndexIronCorridorPlan(
        underlying_symbol="SPY",
        execution_symbol="SPY",
        as_of=datetime(2026, 5, 11, 14, 0, tzinfo=UTC),
        expiry=date(2026, 5, 11),
        price=740.0,
        lower_bound=736.0,
        upper_bound=828.0,
        midpoint=782.0,
        directional_bias="bullish",
        confidence=0.78,
        wing_width_points=5.0,
        target_credit_floor=0.25,
        support_reference=736.0,
        resistance_reference=828.0,
        gamma_regime="compression",
        reasons=("bullish_pressure",),
    )

    monkeypatch.setattr(
        runtime_module,
        "build_index_iron_corridor_plan",
        lambda **kw: (bullish_plan, ["bullish_pressure"]),
    )

    def _corridor_fails(**kw):
        raise ValueError("no short strikes available outside projected corridor bounds")

    monkeypatch.setattr(runtime_module, "build_iron_corridor_candidate", _corridor_fails)

    monkeypatch.setattr(
        runtime_module,
        "diagnose_iron_corridor_candidate_failure",
        lambda **kw: {"put_candidates": 32, "call_candidates": 0},
    )

    # spot=740, buffer=0.5% → upper_short=736.3, max_distance=2.5% → lower_short=721.5
    # short_put at 735 is within [721.5, 736.3]; long_put at 730 gives width=5
    chain = [
        _make_chain_snapshot(
            underlying="SPY",
            expiry=date(2026, 5, 11),
            strike=735.0,
            right="P",
            bid=1.10,
            ask=1.25,
            delta=-0.30,
        ),
        _make_chain_snapshot(
            underlying="SPY",
            expiry=date(2026, 5, 11),
            strike=730.0,
            right="P",
            bid=0.30,
            ask=0.40,
            delta=-0.10,
        ),
    ]
    runtime._broker.get_option_chain = AsyncMock(return_value=chain)

    _write_morning_bias(
        bias_path,
        trading_day=date(2026, 5, 11),
        direction="bullish",
        confidence="high",
    )

    gamma = classify_gamma_regime(
        symbol="SPY",
        price=740.0,
        flip_level=735.0,
        gex_sign="positive",
        gex_magnitude=3.0,
        nearest_wall=745.0,
        as_of=datetime(2026, 5, 11, 14, 0, tzinfo=UTC),
        config=cfg,
    )
    positioning = _make_snapshot()
    bars = [
        _make_bar_at(datetime(2026, 5, 11, 14, 0, tzinfo=UTC), 739.5, 900, 3),
        _make_bar_at(datetime(2026, 5, 11, 14, 0, tzinfo=UTC), 739.8, 950, 2),
        _make_bar_at(datetime(2026, 5, 11, 14, 0, tzinfo=UTC), 740.0, 920, 1),
        _make_bar_at(datetime(2026, 5, 11, 14, 0, tzinfo=UTC), 740.2, 910, 0),
    ]
    session_regime = _make_range_trend_regime("trend")

    import logging

    with caplog.at_level(logging.INFO):
        await runtime._preview_iron_corridor_candidate(
            symbol="SPY",
            price=740.0,
            positioning=positioning,
            gamma=gamma,
            now_utc=datetime(2026, 5, 11, 14, 0, tzinfo=UTC),
            bars=bars,
            session_regime=session_regime,
        )

    stored = runtime._last_corridor_candidate_by_symbol.get("SPY")
    assert (
        stored is not None
    ), "Expected directional spread fallback to store a candidate when corridor fails"
    assert stored.strategy == StrategyType.PUT_CREDIT_SPREAD_0DTE
    assert any("corridor_fallback_directional" in rc for rc in stored.reason_codes)
    assert "Corridor failed" in caplog.text


# ---------------------------------------------------------------------------
# Fix 3 & 4: Trend gate + ATR floor in pretrade checks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pretrade_blocks_neutral_corridor_when_live_trend_is_directional(
    tmp_path: Path,
    caplog,
    monkeypatch,
):
    """Neutral corridor on a trending tape (Fix 3) — the pretrade gate must block."""
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        allow_trading_without_gamma=True,
        gamma_provider="none",
        dry_run=True,
        corridor_min_confidence=0.10,
        corridor_block_fallback_compression=False,
        corridor_block_gamma_trend_neutral=False,
        corridor_block_neutral_when_trending=True,
        corridor_live_trend_guard_enabled=True,
        entry_start_time="09:30",
        entry_end_time="15:30",
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(return_value=_make_candidate()),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    _stub_kill_switch_safe(runtime._broker)
    monkeypatch.setattr(runtime._broker, "get_option_chain", AsyncMock(return_value=[]))

    neutral_pos = replace(
        _make_snapshot(),
        state="compression",
        confidence=0.55,
        pressure_score=0.0,
        bullish_flow_score=0.0,
        bearish_flow_score=0.0,
        market_tide_bias="unavailable",
        actionable_flow_count=0,
    )
    bullish_bars = [
        _make_bar(509.0, 1000, 30),
        _make_bar(510.0, 1000, 20),
        _make_bar(512.0, 1000, 10),
    ]

    with caplog.at_level("INFO"):
        await runtime._preview_iron_corridor_candidate(
            symbol="SPY",
            price=512.0,
            positioning=neutral_pos,
            gamma=None,
            now_utc=datetime(2026, 5, 14, 14, 0, tzinfo=UTC),
            bars=bullish_bars,
        )

    assert "neutral_corridor_blocked_live_trend_bullish" in caplog.text
    assert "SPY" not in runtime._last_corridor_plan_by_symbol


@pytest.mark.asyncio
async def test_pretrade_allows_neutral_corridor_when_live_trend_is_neutral(
    tmp_path: Path,
    caplog,
    monkeypatch,
):
    """Flat tape + neutral corridor should pass the trend gate (Fix 3 negative case)."""
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        allow_trading_without_gamma=True,
        gamma_provider="none",
        dry_run=True,
        corridor_min_confidence=0.10,
        corridor_block_fallback_compression=False,
        corridor_block_gamma_trend_neutral=False,
        corridor_block_neutral_when_trending=True,
        corridor_live_trend_guard_enabled=True,
        entry_start_time="09:30",
        entry_end_time="15:30",
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(return_value=_make_candidate()),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    _stub_kill_switch_safe(runtime._broker)
    monkeypatch.setattr(runtime._broker, "get_option_chain", AsyncMock(return_value=[]))

    neutral_pos = replace(
        _make_snapshot(),
        state="compression",
        confidence=0.55,
        pressure_score=0.0,
        bullish_flow_score=0.0,
        bearish_flow_score=0.0,
        market_tide_bias="unavailable",
        actionable_flow_count=0,
    )
    flat_bars = [
        _make_bar(510.0, 1000, 30),
        _make_bar(510.05, 1000, 20),
        _make_bar(510.02, 1000, 10),
    ]

    with caplog.at_level("INFO"):
        await runtime._preview_iron_corridor_candidate(
            symbol="SPY",
            price=510.02,
            positioning=neutral_pos,
            gamma=None,
            now_utc=datetime(2026, 5, 14, 14, 0, tzinfo=UTC),
            bars=flat_bars,
        )

    assert "neutral_corridor_blocked_live_trend" not in caplog.text


def test_compute_atr_from_bars_basic():
    """ATR helper (Fix 4) must return a plausible value from synthetic bars."""
    bars = [
        SimpleNamespace(high=512.0, low=508.0, close=510.0),
        SimpleNamespace(high=513.0, low=509.0, close=511.0),
        SimpleNamespace(high=514.0, low=507.0, close=509.0),
        SimpleNamespace(high=515.0, low=510.0, close=513.0),
        SimpleNamespace(high=514.0, low=509.0, close=510.0),
    ]
    atr = IndexReactionRuntime._compute_atr_from_bars(bars, period=4)
    assert atr > 0, "ATR must be positive with valid bars"
    assert 3.0 < atr < 8.0, f"Expected ATR near 5.0 for these bars, got {atr:.2f}"


def test_compute_atr_from_bars_empty():
    """ATR helper should return 0.0 for insufficient data."""
    assert IndexReactionRuntime._compute_atr_from_bars([], period=14) == 0.0
    assert (
        IndexReactionRuntime._compute_atr_from_bars(
            [SimpleNamespace(high=1, low=0, close=0.5)], period=14
        )
        == 0.0
    )


# ---------------------------------------------------------------------------
# Fix 5: VIX proxy (VIXY) wiring
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_refresh_vix_change_populates_predictor_input(tmp_path: Path):
    """_refresh_vix_change must populate _vix_change_cache from VIXY bars (Fix 5)."""
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        allow_trading_without_gamma=True,
        gamma_provider="none",
        dry_run=True,
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(return_value=_make_candidate()),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    vixy_bars = [
        SimpleNamespace(close=20.0),
        SimpleNamespace(close=19.0),
    ]
    runtime._broker.get_bars = AsyncMock(return_value=vixy_bars)
    now = datetime(2026, 5, 14, 14, 0, tzinfo=UTC)
    await runtime._refresh_vix_change(now)
    assert runtime._vix_change_cache is not None
    assert abs(runtime._vix_change_cache - (-0.05)) < 1e-9
    assert runtime._vix_change_cache_at == now


@pytest.mark.asyncio
async def test_refresh_vix_change_handles_broker_failure(tmp_path: Path):
    """Broker failure in VIX fetch must not crash the runtime (Fix 5)."""
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        allow_trading_without_gamma=True,
        gamma_provider="none",
        dry_run=True,
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(return_value=_make_candidate()),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    runtime._broker.get_bars = AsyncMock(side_effect=Exception("broker down"))
    now = datetime(2026, 5, 14, 14, 0, tzinfo=UTC)
    await runtime._refresh_vix_change(now)
    assert runtime._vix_change_cache is None


# ---------------------------------------------------------------------------
# Fix 6: premarket_etf forwarding + premarket_gap computation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_load_morning_market_bias_forwards_premarket_etf(tmp_path: Path):
    """Morning bias artifact with premarket_etf must forward it (Fix 6)."""
    from core.clock import market_clock

    now_utc = datetime(2026, 5, 14, 14, 0, tzinfo=UTC)
    trading_day = market_clock.to_et(now_utc).date().isoformat()
    artifact = {
        "date": trading_day,
        "direction": "bullish",
        "confidence": "high",
        "score": 2.5,
        "premarket_etf": {
            "SPY": {"change_pct": 0.98},
            "QQQ": {"change_pct": 1.20},
            "IWM": {"change_pct": 0.50},
        },
    }
    bias_path = tmp_path / "morning_market_bias.json"
    bias_path.write_text(json.dumps(artifact))

    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        corridor_morning_bias_path=str(bias_path),
        allow_trading_without_gamma=True,
        gamma_provider="none",
        dry_run=True,
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(return_value=_make_candidate()),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    bias = runtime._load_morning_market_bias(now_utc)
    assert bias["premarket_etf"] is not None
    assert "SPY" in bias["premarket_etf"]
    assert bias["premarket_etf"]["SPY"]["change_pct"] == 0.98


@pytest.mark.asyncio
async def test_build_direction_predictor_inputs_computes_premarket_gap(tmp_path: Path):
    """Predictor inputs should compute premarket_gap_pct from forwarded premarket_etf (Fix 6)."""
    from core.clock import market_clock

    now_utc = datetime(2026, 5, 14, 14, 0, tzinfo=UTC)
    trading_day = market_clock.to_et(now_utc).date().isoformat()
    artifact = {
        "date": trading_day,
        "direction": "bullish",
        "confidence": "high",
        "score": 2.5,
        "premarket_etf": {
            "SPY": {"change_pct": 1.0},
            "QQQ": {"change_pct": 2.0},
            "IWM": {"change_pct": 0.0},
        },
    }
    bias_path = tmp_path / "morning_market_bias.json"
    bias_path.write_text(json.dumps(artifact))

    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        corridor_morning_bias_path=str(bias_path),
        allow_trading_without_gamma=True,
        gamma_provider="none",
        dry_run=True,
        intraday_snapshot_times=(),
    )
    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGammaProvider(None),
        candidate_selector=AsyncMock(return_value=_make_candidate()),
        shared_flow_hydrator=AsyncMock(return_value=0),
    )
    inputs = runtime._build_direction_predictor_inputs(
        now_utc=now_utc,
        bars=None,
        session_regime=None,
        gamma=None,
        price=510.0,
    )
    assert inputs.premarket_gap_pct is not None
    expected_gap = (1.0 / 100.0 + 2.0 / 100.0 + 0.0 / 100.0) / 3.0
    assert abs(inputs.premarket_gap_pct - expected_gap) < 1e-9
