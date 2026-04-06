from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from config.settings import IndexReactionConfig
from data.brokers.base import BrokerBar, BrokerSnapshot, OptionContract, OptionSnapshot
from engines.index_reaction.gamma_regime import classify_gamma_regime
from engines.index_reaction.models import PriceZone, SessionPositioningSnapshot
from engines.index_reaction.runtime import IndexReactionRuntime
from engines.options.models import OptionCandidate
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
    contract = OptionContract(
        underlying="SPY",
        contract_id="SPY260417C00510000",
        expiry=date.today() + timedelta(days=14),
        strike=510.0,
        right="C",
    )
    snapshot = OptionSnapshot(
        contract=contract,
        timestamp=datetime.now(UTC),
        bid=4.8,
        ask=5.0,
        last=4.9,
        volume=800,
        open_interest=2000,
        delta=0.42,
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
        score=0.85,
        reasons=["bullish_breakout_confirmed"],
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

    built = await runtime.build_and_persist_snapshots(now=datetime(2026, 3, 31, 13, 30, tzinfo=UTC))
    loaded = runtime.load_snapshots(now=datetime(2026, 3, 31, 14, 0, tzinfo=UTC))

    assert "SPY" in built
    assert "SPY" in loaded
    assert loaded["SPY"].state == built["SPY"].state
    assert loaded["SPY"].resistance_zones
    uw_client.get_flow_alerts.assert_not_called()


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
        ],
        config=cfg,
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
    assert any(abs(zone.level - 434.0) < 0.25 for zone in built["QQQ"].support_zones)
    assert any(abs(zone.level - 445.0) < 0.25 for zone in built["QQQ"].resistance_zones)


@pytest.mark.asyncio
async def test_runtime_run_cycle_executes_dry_run_entry(tmp_path: Path):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
        allow_trading_without_gamma=False,
        gamma_provider="none",
        dry_run=True,
        entry_start_time="09:30",
        entry_end_time="15:30",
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

    await runtime.build_and_persist_snapshots(now=datetime(2026, 3, 31, 13, 30, tzinfo=UTC))
    decisions = await runtime.run_cycle(now=datetime(2026, 3, 31, 14, 0, tzinfo=UTC), dry_run=True)

    assert len(decisions) == 1
    assert decisions[0].option_type == "call"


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
        await runtime.build_and_persist_snapshots(now=datetime(2026, 4, 1, 17, 30, tzinfo=UTC))
        decisions = await runtime.run_cycle(
            now=datetime(2026, 4, 1, 18, 0, tzinfo=UTC), dry_run=True
        )

    assert decisions == []
    assert "No trade SPY" in caplog.text
    assert "volume_confirm_failed(" in caplog.text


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
        await runtime.build_and_persist_snapshots(now=datetime(2026, 4, 1, 17, 30, tzinfo=UTC))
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
    assert "2026-03-31:11:00" in runtime._completed_intraday_snapshot_slots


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
