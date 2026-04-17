"""
Scenario tests for the shared UW flow pipeline.

Validates data integrity across the full chain:
  whale_engine / telegram_alerts (producers)
    -> uw_alert_artifact (shared persistence)
    -> runtime (consumer: snapshot build, intraday overlay, hydrate fallback)
    -> trigger_engine (entry decisions from snapshot data)

Each test exercises a realistic scenario end-to-end without live API calls.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from config.settings import IndexReactionConfig
from data.brokers.base import BrokerBar, BrokerSnapshot, OptionContract, OptionSnapshot
from engines.index_reaction.gamma_regime import classify_gamma_regime
from engines.index_reaction.models import (
    GammaRegimeSnapshot,
    PriceZone,
    SessionPositioningSnapshot,
)
from engines.index_reaction.runtime import IndexReactionRuntime
from engines.index_reaction.snapshot_builder import build_session_positioning_snapshot
from engines.index_reaction.trigger_engine import evaluate_index_entry_trigger
from engines.options.models import OptionCandidate
from services.uw_alert_artifact import (
    load_index_flow_records,
    persist_index_flow_records,
    summarize_index_flow_artifact,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _cfg(tmp_path: Path, **overrides) -> IndexReactionConfig:
    defaults = dict(
        symbols=("SPY", "QQQ"),
        snapshot_directory=str(tmp_path),
        min_flow_premium=5_000_000.0,
        strong_flow_premium=10_000_000.0,
        material_update_premium=10_000_000.0,
        snapshot_lookback_hours=18,
        snapshot_ttl_hours=18,
        zone_top_n=3,
        zone_cluster_width_pct=0.003,
        min_zone_score=2.5,
        near_atm_pct=0.01,
    )
    defaults.update(overrides)
    return IndexReactionConfig(**defaults)


def _flow_row(
    ticker: str = "SPY",
    *,
    strike: float = 510.0,
    premium: float = 12_000_000.0,
    option_type: str = "call",
    side: str = "ask",
    volume: int = 3000,
    oi: int = 1000,
    expiration: str = "2026-04-04",
    timestamp: str = "2026-03-31T14:00:00Z",
    row_id: str | None = None,
    all_opening: bool = True,
    vol_oi_ratio: float = 3.0,
) -> dict:
    row: dict = {
        "ticker": ticker,
        "type": option_type,
        "strike": strike,
        "total_premium": premium,
        "side": side,
        "volume": volume,
        "open_interest": oi,
        "expiration": expiration,
        "created_at": timestamp,
        "all_opening_trades": all_opening,
        "volume_oi_ratio": vol_oi_ratio,
    }
    if row_id is not None:
        row["id"] = row_id
    return row


def _bar(base: datetime, close: float, volume: int, minutes_ago: int) -> BrokerBar:
    return BrokerBar(
        symbol="SPY",
        timestamp=base - timedelta(minutes=minutes_ago),
        open=close - 0.10,
        high=close + 0.10,
        low=close - 0.20,
        close=close,
        volume=volume,
    )


def _snap(symbol: str = "SPY", last: float = 510.0) -> BrokerSnapshot:
    return BrokerSnapshot(
        symbol=symbol,
        last=last,
        bid=last - 0.1,
        ask=last + 0.1,
        volume=1_500_000,
    )


def _gamma_trend(symbol: str = "SPY", price: float = 510.0) -> GammaRegimeSnapshot:
    return classify_gamma_regime(
        symbol=symbol,
        price=price,
        flip_level=price - 2.0,
        gex_sign="negative",
        gex_magnitude=4.0,
        nearest_wall=price + 10.0,
        as_of=datetime(2026, 3, 31, 14, 0, tzinfo=UTC),
    )


def _candidate(symbol: str = "SPY", strike: float = 510.0) -> OptionCandidate:
    contract = OptionContract(
        underlying=symbol,
        contract_id=f"{symbol}260417C00{int(strike*1000):08d}",
        expiry=date.today() + timedelta(days=14),
        strike=strike,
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
        ticker=symbol,
        contract=contract,
        snapshot=snapshot,
        underlying_price=strike + 0.6,
        score=0.85,
        reasons=["bullish_breakout_confirmed"],
    )


def _make_runtime(
    cfg: IndexReactionConfig,
    *,
    gamma=None,
    candidate=None,
    hydrator=None,
    account_equity: float = 50_000.0,
) -> IndexReactionRuntime:
    class _StaticGamma:
        async def get_snapshot(self, **kw):
            return gamma

    runtime = IndexReactionRuntime(
        config=cfg,
        broker=AsyncMock(),
        uw_client=AsyncMock(),
        gamma_provider=_StaticGamma(),
        candidate_selector=AsyncMock(return_value=candidate),
        shared_flow_hydrator=hydrator or AsyncMock(return_value=0),
    )
    runtime._uw_client.get_market_tide = AsyncMock(return_value=[])
    runtime._broker.get_account = AsyncMock(
        return_value=type("Account", (), {"equity": account_equity})()
    )
    return runtime


# ===========================================================================
# SCENARIO 1: Artifact persist → load → filter round-trip
# ===========================================================================


class TestArtifactRoundTrip:
    """Verify persist/load/dedup/filter through the shared artifact layer."""

    def test_persist_load_filters_by_symbol(self, tmp_path):
        cfg = _cfg(tmp_path)
        persist_index_flow_records(
            [
                _flow_row("SPY", strike=510, row_id="spy-1"),
                _flow_row("QQQ", strike=440, row_id="qqq-1"),
                _flow_row("IWM", strike=220, row_id="iwm-1"),  # not in symbols
            ],
            config=cfg,
        )
        spy_rows = load_index_flow_records(config=cfg, symbols=("SPY",))
        qqq_rows = load_index_flow_records(config=cfg, symbols=("QQQ",))
        all_rows = load_index_flow_records(config=cfg, symbols=("SPY", "QQQ"))

        assert len(spy_rows) == 1
        assert spy_rows[0]["ticker"] == "SPY"
        assert len(qqq_rows) == 1
        assert len(all_rows) == 2
        # IWM should not be persisted at all (not in cfg.symbols)
        everything = load_index_flow_records(config=cfg)
        assert all(r["ticker"] in ("SPY", "QQQ") for r in everything)

    def test_dedup_by_id_keeps_latest(self, tmp_path):
        cfg = _cfg(tmp_path)
        persist_index_flow_records(
            [_flow_row("SPY", strike=510, premium=10_000_000, row_id="spy-dup")],
            config=cfg,
            now=datetime(2026, 3, 31, 14, 0, tzinfo=UTC),
        )
        persist_index_flow_records(
            [_flow_row("SPY", strike=510, premium=15_000_000, row_id="spy-dup")],
            config=cfg,
            now=datetime(2026, 3, 31, 14, 5, tzinfo=UTC),
        )
        rows = load_index_flow_records(config=cfg, symbols=("SPY",))
        assert len(rows) == 1
        assert rows[0]["total_premium"] == 15_000_000  # last-write wins

    def test_dedup_without_id_uses_composite_key(self, tmp_path):
        cfg = _cfg(tmp_path)
        # Same strike/expiry/timestamp/premium/side → collide
        row_a = _flow_row("SPY", strike=510, premium=12_000_000, timestamp="2026-03-31T14:00:00Z")
        row_b = _flow_row("SPY", strike=510, premium=12_000_000, timestamp="2026-03-31T14:00:00Z")
        persist_index_flow_records([row_a, row_b], config=cfg)
        rows = load_index_flow_records(config=cfg, symbols=("SPY",))
        assert len(rows) == 1

    def test_newer_than_filter(self, tmp_path):
        cfg = _cfg(tmp_path)
        persist_index_flow_records(
            [
                _flow_row("SPY", strike=508, timestamp="2026-03-31T10:00:00Z", row_id="old"),
                _flow_row("SPY", strike=510, timestamp="2026-03-31T14:00:00Z", row_id="new"),
            ],
            config=cfg,
        )
        cutoff = datetime(2026, 3, 31, 12, 0, tzinfo=UTC)
        rows = load_index_flow_records(config=cfg, symbols=("SPY",), newer_than=cutoff)
        assert len(rows) == 1
        assert rows[0]["strike"] == 510

    def test_summarize_reflects_persisted_data(self, tmp_path):
        cfg = _cfg(tmp_path)
        persist_index_flow_records(
            [
                _flow_row("SPY", strike=510, timestamp="2026-03-31T14:00:00Z", row_id="s1"),
                _flow_row("SPY", strike=512, timestamp="2026-03-31T14:10:00Z", row_id="s2"),
                _flow_row("QQQ", strike=440, timestamp="2026-03-31T14:05:00Z", row_id="q1"),
            ],
            config=cfg,
        )
        summary = summarize_index_flow_artifact(config=cfg)
        assert summary["exists"] is True
        assert summary["record_count"] == 3
        assert summary["per_symbol"]["SPY"] == 2
        assert summary["per_symbol"]["QQQ"] == 1
        assert "2026-03-31T14:10:00" in summary["latest_timestamp"]

    def test_max_records_cap(self, tmp_path):
        cfg = _cfg(tmp_path)
        rows = [
            _flow_row(
                "SPY",
                strike=500 + i,
                row_id=f"row-{i}",
                timestamp=f"2026-03-31T{10 + i // 60:02d}:{i % 60:02d}:00Z",
            )
            for i in range(120)
        ]
        persist_index_flow_records(rows, config=cfg)
        loaded = load_index_flow_records(config=cfg)
        assert len(loaded) <= cfg.artifact_max_total_records


# ===========================================================================
# SCENARIO 2: Snapshot builder consumes artifact data correctly
# ===========================================================================


class TestSnapshotBuilderFromArtifact:
    """Verify snapshot_builder produces correct state from artifact flow rows."""

    def test_bullish_pressure_from_call_heavy_flow(self, tmp_path):
        cfg = _cfg(tmp_path, min_flow_premium=3_000_000.0)
        flow_rows = [
            _flow_row(
                "SPY",
                strike=512,
                premium=15_000_000,
                option_type="call",
                side="ask",
                row_id=f"bull-{i}",
                timestamp=f"2026-03-31T14:{i:02d}:00Z",
            )
            for i in range(4)
        ]
        snapshot = build_session_positioning_snapshot(
            symbol="SPY",
            flow_rows=flow_rows,
            underlying_price=510.0,
            as_of=datetime(2026, 3, 31, 14, 30, tzinfo=UTC),
            config=cfg,
        )
        assert snapshot.state == "bullish_pressure"
        assert snapshot.bullish_flow_score > snapshot.bearish_flow_score
        assert snapshot.source_flow_count > 0
        assert len(snapshot.resistance_zones) > 0

    def test_bearish_pressure_from_put_heavy_flow(self, tmp_path):
        cfg = _cfg(tmp_path, min_flow_premium=3_000_000.0)
        flow_rows = [
            _flow_row(
                "SPY",
                strike=505,
                premium=15_000_000,
                option_type="put",
                side="ask",
                row_id=f"bear-{i}",
                timestamp=f"2026-03-31T14:{i:02d}:00Z",
            )
            for i in range(4)
        ]
        snapshot = build_session_positioning_snapshot(
            symbol="SPY",
            flow_rows=flow_rows,
            underlying_price=510.0,
            as_of=datetime(2026, 3, 31, 14, 30, tzinfo=UTC),
            config=cfg,
        )
        assert snapshot.state == "bearish_pressure"
        assert snapshot.bearish_flow_score > snapshot.bullish_flow_score
        assert len(snapshot.support_zones) > 0

    def test_compression_from_balanced_flow(self, tmp_path):
        cfg = _cfg(tmp_path, min_flow_premium=3_000_000.0)
        flow_rows = [
            _flow_row(
                "SPY",
                strike=512,
                premium=15_000_000,
                option_type="call",
                side="ask",
                row_id=f"bull-{i}",
                timestamp=f"2026-03-31T14:{i:02d}:00Z",
            )
            for i in range(4)
        ] + [
            _flow_row(
                "SPY",
                strike=508,
                premium=15_000_000,
                option_type="put",
                side="ask",
                row_id=f"bear-{i}",
                timestamp=f"2026-03-31T14:{i+10:02d}:00Z",
            )
            for i in range(4)
        ]
        snapshot = build_session_positioning_snapshot(
            symbol="SPY",
            flow_rows=flow_rows,
            underlying_price=510.0,
            as_of=datetime(2026, 3, 31, 14, 30, tzinfo=UTC),
            config=cfg,
        )
        assert snapshot.state in ("compression", "neutral")

    def test_neutral_from_no_flow(self, tmp_path):
        cfg = _cfg(tmp_path)
        snapshot = build_session_positioning_snapshot(
            symbol="SPY",
            flow_rows=[],
            underlying_price=510.0,
            as_of=datetime(2026, 3, 31, 14, 30, tzinfo=UTC),
            config=cfg,
        )
        assert snapshot.state == "neutral"
        assert snapshot.source_flow_count == 0

    def test_below_premium_rows_are_filtered(self, tmp_path):
        cfg = _cfg(tmp_path, min_flow_premium=5_000_000.0)
        flow_rows = [
            _flow_row("SPY", strike=510, premium=2_000_000, row_id="low-prem"),
        ]
        snapshot = build_session_positioning_snapshot(
            symbol="SPY",
            flow_rows=flow_rows,
            underlying_price=510.0,
            as_of=datetime(2026, 3, 31, 14, 30, tzinfo=UTC),
            config=cfg,
        )
        assert snapshot.state == "neutral"
        assert snapshot.source_flow_count == 0

    def test_zones_cluster_near_strikes(self, tmp_path):
        cfg = _cfg(tmp_path, min_flow_premium=3_000_000.0, zone_cluster_width_pct=0.003)
        # Strikes 510.0 and 510.5 should cluster (0.5/510 < 0.3%)
        flow_rows = [
            _flow_row(
                "SPY", strike=510.0, premium=10_000_000, option_type="call", side="ask", row_id="c1"
            ),
            _flow_row(
                "SPY", strike=510.5, premium=10_000_000, option_type="call", side="ask", row_id="c2"
            ),
        ]
        snapshot = build_session_positioning_snapshot(
            symbol="SPY",
            flow_rows=flow_rows,
            underlying_price=508.0,
            as_of=datetime(2026, 3, 31, 14, 30, tzinfo=UTC),
            config=cfg,
        )
        # Both above 508 → resistance, should cluster into 1 zone
        assert len(snapshot.resistance_zones) == 1
        assert snapshot.resistance_zones[0].hit_count == 2


# ===========================================================================
# SCENARIO 3: Trigger engine decisions from snapshot data
# ===========================================================================


class TestTriggerEngineScenarios:
    """Verify trigger_engine produces correct entry decisions from snapshot + bars."""

    def _base_time(self):
        return datetime(2026, 3, 31, 14, 0, tzinfo=UTC)

    def test_bullish_breakout_fires_call(self):
        base = self._base_time()
        positioning = SessionPositioningSnapshot(
            symbol="SPY",
            created_at=base - timedelta(hours=2),
            valid_until=base + timedelta(hours=6),
            state="bullish_pressure",
            confidence=0.8,
            pressure_score=6.0,
            bullish_flow_score=8.0,
            bearish_flow_score=2.0,
            actionable_flow_count=5,
            bullish_flow_count=4,
            bearish_flow_count=1,
            support_zones=(),
            resistance_zones=(
                PriceZone(
                    level=510.0,
                    strength=0.8,
                    score=5.0,
                    hit_count=3,
                    kind="resistance",
                    dominant_bias="bullish",
                ),
            ),
        )
        bars = [
            _bar(base, 509.5, 1000, 4),
            _bar(base, 509.8, 1200, 3),
            _bar(base, 510.2, 2200, 2),  # breaks 510 level
            _bar(base, 510.4, 2500, 1),  # confirms
            _bar(base, 510.5, 2600, 0),
        ]
        gamma = _gamma_trend("SPY", 510.5)
        snap = _snap("SPY", 510.5)
        snap.timestamp = base

        decision = evaluate_index_entry_trigger(
            positioning=positioning,
            gamma=gamma,
            snapshot=snap,
            recent_bars=bars,
        )
        assert decision is not None
        assert decision.option_type == "call"
        assert decision.reason == "bullish_breakout_confirmed"
        assert decision.confidence > 0.5

    def test_bearish_breakdown_fires_put(self):
        base = self._base_time()
        positioning = SessionPositioningSnapshot(
            symbol="SPY",
            created_at=base - timedelta(hours=2),
            valid_until=base + timedelta(hours=6),
            state="bearish_pressure",
            confidence=0.8,
            pressure_score=-6.0,
            bullish_flow_score=2.0,
            bearish_flow_score=8.0,
            actionable_flow_count=5,
            bullish_flow_count=1,
            bearish_flow_count=4,
            support_zones=(
                PriceZone(
                    level=505.0,
                    strength=0.8,
                    score=5.0,
                    hit_count=3,
                    kind="support",
                    dominant_bias="bearish",
                ),
            ),
            resistance_zones=(),
        )
        bars = [
            _bar(base, 505.5, 1000, 4),
            _bar(base, 505.2, 1200, 3),
            _bar(base, 504.8, 2200, 2),  # breaks 505 level
            _bar(base, 504.6, 2500, 1),  # confirms
            _bar(base, 504.5, 2600, 0),
        ]
        gamma = _gamma_trend("SPY", 504.5)
        snap = _snap("SPY", 504.5)
        snap.timestamp = base

        decision = evaluate_index_entry_trigger(
            positioning=positioning,
            gamma=gamma,
            snapshot=snap,
            recent_bars=bars,
        )
        assert decision is not None
        assert decision.option_type == "put"
        assert decision.reason == "bearish_breakdown_confirmed"

    def test_no_trigger_without_volume_confirmation(self):
        base = self._base_time()
        positioning = SessionPositioningSnapshot(
            symbol="SPY",
            created_at=base - timedelta(hours=2),
            valid_until=base + timedelta(hours=6),
            state="bullish_pressure",
            confidence=0.8,
            pressure_score=6.0,
            bullish_flow_score=8.0,
            bearish_flow_score=2.0,
            resistance_zones=(
                PriceZone(
                    level=510.0,
                    strength=0.8,
                    score=5.0,
                    hit_count=3,
                    kind="resistance",
                    dominant_bias="bullish",
                ),
            ),
        )
        # All bars have same low volume → ratio ≈ 1.0 < 1.5
        bars = [_bar(base, 510.0 + i * 0.1, 1000, 4 - i) for i in range(5)]
        gamma = _gamma_trend("SPY", 510.4)
        snap = _snap("SPY", 510.4)
        snap.timestamp = base

        decision = evaluate_index_entry_trigger(
            positioning=positioning,
            gamma=gamma,
            snapshot=snap,
            recent_bars=bars,
        )
        assert decision is None

    def test_no_trigger_when_gamma_is_not_trend(self):
        base = self._base_time()
        positioning = SessionPositioningSnapshot(
            symbol="SPY",
            created_at=base - timedelta(hours=2),
            valid_until=base + timedelta(hours=6),
            state="bullish_pressure",
            confidence=0.8,
            pressure_score=6.0,
            bullish_flow_score=8.0,
            bearish_flow_score=2.0,
            resistance_zones=(
                PriceZone(
                    level=510.0,
                    strength=0.8,
                    score=5.0,
                    hit_count=3,
                    kind="resistance",
                    dominant_bias="bullish",
                ),
            ),
        )
        bars = [
            _bar(base, 509.5, 1000, 4),
            _bar(base, 510.2, 2200, 2),
            _bar(base, 510.4, 2500, 1),
            _bar(base, 510.5, 2600, 0),
        ]
        # GEX positive + near wall → "pin" regime, not "trend"
        gamma = classify_gamma_regime(
            symbol="SPY",
            price=510.5,
            flip_level=500.0,
            gex_sign="positive",
            gex_magnitude=4.0,
            nearest_wall=511.0,
            as_of=base,
        )
        snap = _snap("SPY", 510.5)
        snap.timestamp = base

        decision = evaluate_index_entry_trigger(
            positioning=positioning,
            gamma=gamma,
            snapshot=snap,
            recent_bars=bars,
        )
        assert decision is None

    def test_no_trigger_on_expired_snapshot(self):
        base = self._base_time()
        positioning = SessionPositioningSnapshot(
            symbol="SPY",
            created_at=base - timedelta(hours=20),
            valid_until=base - timedelta(hours=1),  # already expired
            state="bullish_pressure",
            confidence=0.8,
            pressure_score=6.0,
            bullish_flow_score=8.0,
            bearish_flow_score=2.0,
            resistance_zones=(
                PriceZone(
                    level=510.0,
                    strength=0.8,
                    score=5.0,
                    hit_count=3,
                    kind="resistance",
                    dominant_bias="bullish",
                ),
            ),
        )
        bars = [
            _bar(base, 510.2, 2200, 2),
            _bar(base, 510.4, 2500, 1),
            _bar(base, 510.5, 2600, 0),
        ]
        gamma = _gamma_trend("SPY", 510.5)
        snap = _snap("SPY", 510.5)
        snap.timestamp = base

        decision = evaluate_index_entry_trigger(
            positioning=positioning,
            gamma=gamma,
            snapshot=snap,
            recent_bars=bars,
        )
        assert decision is None

    def test_no_trigger_on_neutral_state(self):
        base = self._base_time()
        positioning = SessionPositioningSnapshot(
            symbol="SPY",
            created_at=base - timedelta(hours=2),
            valid_until=base + timedelta(hours=6),
            state="neutral",
            confidence=0.3,
            pressure_score=0.0,
            bullish_flow_score=0.0,
            bearish_flow_score=0.0,
            resistance_zones=(
                PriceZone(
                    level=510.0,
                    strength=0.5,
                    score=3.0,
                    hit_count=1,
                    kind="resistance",
                    dominant_bias="mixed",
                ),
            ),
        )
        bars = [
            _bar(base, 510.2, 2200, 2),
            _bar(base, 510.4, 2500, 1),
            _bar(base, 510.5, 2600, 0),
        ]
        gamma = _gamma_trend("SPY", 510.5)
        snap = _snap("SPY", 510.5)
        snap.timestamp = base

        decision = evaluate_index_entry_trigger(
            positioning=positioning,
            gamma=gamma,
            snapshot=snap,
            recent_bars=bars,
        )
        assert decision is None


# ===========================================================================
# SCENARIO 4: Runtime hydrate fallback + intraday overlay
# ===========================================================================


class TestRuntimeFlowIntegration:
    """Runtime reads shared artifact, hydrates on empty, overlays intraday."""

    @pytest.mark.asyncio
    async def test_hydrate_called_only_when_artifact_empty(self, tmp_path):
        cfg = _cfg(tmp_path, min_flow_premium=3_000_000.0)
        hydrate_called = []

        async def _tracking_hydrator():
            hydrate_called.append(True)
            persist_index_flow_records(
                [_flow_row("SPY", strike=512, row_id="hydrated-1")],
                config=cfg,
            )
            return 1

        runtime = _make_runtime(cfg, hydrator=_tracking_hydrator)
        runtime._broker.get_snapshots = AsyncMock(
            return_value={"SPY": _snap("SPY", 510.0), "QQQ": _snap("QQQ", 440.0)}
        )
        # No artifact exists → hydrate should fire
        await runtime.build_and_persist_snapshots(
            now=datetime(2026, 3, 31, 13, 30, tzinfo=UTC),
        )
        assert len(hydrate_called) == 1

    @pytest.mark.asyncio
    async def test_hydrate_not_called_when_artifact_has_data(self, tmp_path):
        cfg = _cfg(tmp_path, min_flow_premium=3_000_000.0)
        persist_index_flow_records(
            [
                _flow_row(
                    "SPY", strike=512, row_id="pre-existing-spy", timestamp="2026-03-31T08:00:00Z"
                ),
                _flow_row(
                    "QQQ", strike=440, row_id="pre-existing-qqq", timestamp="2026-03-31T08:05:00Z"
                ),
            ],
            config=cfg,
        )
        hydrate_mock = AsyncMock(return_value=0)
        runtime = _make_runtime(cfg, hydrator=hydrate_mock)
        runtime._broker.get_snapshots = AsyncMock(
            return_value={"SPY": _snap("SPY", 510.0), "QQQ": _snap("QQQ", 440.0)}
        )
        await runtime.build_and_persist_snapshots(
            now=datetime(2026, 3, 31, 13, 30, tzinfo=UTC),
        )
        hydrate_mock.assert_not_called()

    def test_intraday_overlay_merges_material_flow(self, tmp_path):
        cfg = _cfg(tmp_path, material_update_premium=10_000_000.0, min_flow_premium=3_000_000.0)
        runtime = _make_runtime(cfg)
        base_snapshot = SessionPositioningSnapshot(
            symbol="SPY",
            created_at=datetime(2026, 3, 31, 12, 0, tzinfo=UTC),
            valid_until=datetime(2026, 4, 1, 6, 0, tzinfo=UTC),
            state="bullish_pressure",
            confidence=0.7,
            pressure_score=5.0,
            bullish_flow_score=7.0,
            bearish_flow_score=2.0,
            source_flow_count=3,
            source_rows_considered=5,
            resistance_zones=(
                PriceZone(
                    level=510.0,
                    strength=0.7,
                    score=4.0,
                    hit_count=2,
                    kind="resistance",
                    dominant_bias="bullish",
                ),
            ),
        )
        # Persist a $15M flow that should be material
        persist_index_flow_records(
            [
                _flow_row(
                    "SPY",
                    strike=515.0,
                    premium=15_000_000,
                    timestamp="2026-03-31T14:05:00Z",
                    row_id="material-1",
                )
            ],
            config=cfg,
        )
        merged = runtime._overlay_shared_intraday_alerts(
            symbol="SPY",
            positioning=base_snapshot,
            price=510.5,
            now_utc=datetime(2026, 3, 31, 14, 10, tzinfo=UTC),
        )
        assert merged.source_flow_count > base_snapshot.source_flow_count

    def test_intraday_overlay_skips_immaterial_flow(self, tmp_path):
        cfg = _cfg(tmp_path, material_update_premium=10_000_000.0, min_flow_premium=3_000_000.0)
        runtime = _make_runtime(cfg)
        base_snapshot = SessionPositioningSnapshot(
            symbol="SPY",
            created_at=datetime(2026, 3, 31, 12, 0, tzinfo=UTC),
            valid_until=datetime(2026, 4, 1, 6, 0, tzinfo=UTC),
            state="bullish_pressure",
            confidence=0.7,
            pressure_score=5.0,
            bullish_flow_score=7.0,
            bearish_flow_score=2.0,
            source_flow_count=3,
            source_rows_considered=5,
            resistance_zones=(
                PriceZone(
                    level=510.0,
                    strength=0.7,
                    score=4.0,
                    hit_count=2,
                    kind="resistance",
                    dominant_bias="bullish",
                ),
            ),
        )
        # $5M at a strike within existing zone range → immaterial
        persist_index_flow_records(
            [
                _flow_row(
                    "SPY",
                    strike=510.5,
                    premium=5_000_000,
                    timestamp="2026-03-31T14:05:00Z",
                    row_id="small-1",
                )
            ],
            config=cfg,
        )
        merged = runtime._overlay_shared_intraday_alerts(
            symbol="SPY",
            positioning=base_snapshot,
            price=510.5,
            now_utc=datetime(2026, 3, 31, 14, 10, tzinfo=UTC),
        )
        # No material rows → snapshot unchanged
        assert merged.source_flow_count == base_snapshot.source_flow_count

    def test_intraday_overlay_does_not_reprocess_old_alerts(self, tmp_path):
        cfg = _cfg(tmp_path, material_update_premium=10_000_000.0, min_flow_premium=3_000_000.0)
        runtime = _make_runtime(cfg)
        base = SessionPositioningSnapshot(
            symbol="SPY",
            created_at=datetime(2026, 3, 31, 12, 0, tzinfo=UTC),
            valid_until=datetime(2026, 4, 1, 6, 0, tzinfo=UTC),
            state="bullish_pressure",
            confidence=0.7,
            pressure_score=5.0,
            bullish_flow_score=7.0,
            bearish_flow_score=2.0,
            source_flow_count=3,
            source_rows_considered=5,
            resistance_zones=(
                PriceZone(
                    level=510.0,
                    strength=0.7,
                    score=4.0,
                    hit_count=2,
                    kind="resistance",
                    dominant_bias="bullish",
                ),
            ),
        )
        persist_index_flow_records(
            [
                _flow_row(
                    "SPY",
                    strike=515.0,
                    premium=15_000_000,
                    timestamp="2026-03-31T14:05:00Z",
                    row_id="once-only",
                )
            ],
            config=cfg,
        )
        # First overlay picks it up
        merged_1 = runtime._overlay_shared_intraday_alerts(
            symbol="SPY",
            positioning=base,
            price=510.5,
            now_utc=datetime(2026, 3, 31, 14, 10, tzinfo=UTC),
        )
        assert merged_1.source_flow_count > base.source_flow_count
        # Second overlay with same data should be no-op (timestamp cursor advanced)
        merged_2 = runtime._overlay_shared_intraday_alerts(
            symbol="SPY",
            positioning=merged_1,
            price=510.5,
            now_utc=datetime(2026, 3, 31, 14, 15, tzinfo=UTC),
        )
        assert merged_2.source_flow_count == merged_1.source_flow_count


# ===========================================================================
# SCENARIO 5: Producer → artifact → consumer multi-symbol
# ===========================================================================


class TestProducerConsumerMultiSymbol:
    """Simulate whale_engine + telegram writing, runtime consuming for SPY + QQQ."""

    @pytest.mark.asyncio
    async def test_multi_symbol_artifact_to_snapshot(self, tmp_path):
        cfg = _cfg(tmp_path, min_flow_premium=3_000_000.0)
        # Simulate whale_engine persisting SPY + QQQ alerts
        persist_index_flow_records(
            [
                _flow_row(
                    "SPY",
                    strike=512,
                    premium=15_000_000,
                    option_type="call",
                    side="ask",
                    row_id="spy-w1",
                    timestamp="2026-03-31T08:30:00Z",
                ),
                _flow_row(
                    "SPY",
                    strike=508,
                    premium=12_000_000,
                    option_type="put",
                    side="ask",
                    row_id="spy-w2",
                    timestamp="2026-03-31T08:35:00Z",
                ),
                _flow_row(
                    "QQQ",
                    strike=445,
                    premium=10_000_000,
                    option_type="call",
                    side="ask",
                    row_id="qqq-w1",
                    timestamp="2026-03-31T08:32:00Z",
                ),
            ],
            config=cfg,
        )
        # Simulate telegram hourly digest adding more
        persist_index_flow_records(
            [
                _flow_row(
                    "SPY",
                    strike=511,
                    premium=20_000_000,
                    option_type="call",
                    side="ask",
                    row_id="spy-t1",
                    timestamp="2026-03-31T09:00:00Z",
                ),
                _flow_row(
                    "QQQ",
                    strike=442,
                    premium=11_000_000,
                    option_type="put",
                    side="ask",
                    row_id="qqq-t1",
                    timestamp="2026-03-31T09:05:00Z",
                ),
            ],
            config=cfg,
        )

        # Runtime builds snapshots from this combined data
        runtime = _make_runtime(cfg)
        runtime._broker.get_snapshots = AsyncMock(
            return_value={
                "SPY": _snap("SPY", 510.0),
                "QQQ": _snap("QQQ", 443.0),
            }
        )
        built = await runtime.build_and_persist_snapshots(
            now=datetime(2026, 3, 31, 13, 30, tzinfo=UTC),
        )

        assert "SPY" in built
        assert "QQQ" in built
        # SPY has 3 rows (spy-w1, spy-w2, spy-t1), QQQ has 2 (qqq-w1, qqq-t1)
        assert built["SPY"].source_rows_considered >= 3
        assert built["QQQ"].source_rows_considered >= 2

    @pytest.mark.asyncio
    async def test_no_cross_contamination_between_symbols(self, tmp_path):
        cfg = _cfg(tmp_path, min_flow_premium=3_000_000.0)
        persist_index_flow_records(
            [
                _flow_row(
                    "SPY",
                    strike=512,
                    premium=15_000_000,
                    row_id="spy-only",
                    timestamp="2026-03-31T10:00:00Z",
                ),
            ],
            config=cfg,
        )
        runtime = _make_runtime(cfg)
        runtime._broker.get_snapshots = AsyncMock(
            return_value={
                "SPY": _snap("SPY", 510.0),
                "QQQ": _snap("QQQ", 443.0),
            }
        )
        built = await runtime.build_and_persist_snapshots(
            now=datetime(2026, 3, 31, 13, 30, tzinfo=UTC),
        )
        # QQQ snapshot should have no flow data from SPY
        assert built["QQQ"].source_flow_count == 0
        assert built["QQQ"].state == "neutral"
        assert built["SPY"].source_flow_count >= 1


# ===========================================================================
# SCENARIO 6: Full end-to-end — artifact → snapshot → trigger → decision
# ===========================================================================


class TestEndToEndPipeline:
    """Full pipeline: persist flow → build snapshot → evaluate trigger → get decision."""

    @pytest.mark.asyncio
    async def test_bullish_flow_produces_call_entry(self, tmp_path):
        cfg = _cfg(tmp_path, min_flow_premium=3_000_000.0, allow_trading_without_gamma=True)
        base = datetime(2026, 3, 31, 14, 0, tzinfo=UTC)

        # Step 1: Producer writes bullish flow
        persist_index_flow_records(
            [
                _flow_row(
                    "SPY",
                    strike=512,
                    premium=15_000_000,
                    option_type="call",
                    side="ask",
                    row_id=f"e2e-{i}",
                    timestamp=f"2026-03-31T08:{30+i}:00Z",
                )
                for i in range(5)
            ],
            config=cfg,
        )

        # Step 2: Build snapshot from artifact data
        flow_rows = load_index_flow_records(config=cfg, symbols=("SPY",))
        snapshot = build_session_positioning_snapshot(
            symbol="SPY",
            flow_rows=flow_rows,
            underlying_price=510.0,
            as_of=base,
            config=cfg,
        )
        assert snapshot.state == "bullish_pressure"
        assert len(snapshot.resistance_zones) > 0

        # Step 3: Evaluate trigger with price action confirming the breakout
        ref_level = snapshot.resistance_zones[0].level
        bars = [
            _bar(base, ref_level - 0.5, 1000, 4),
            _bar(base, ref_level - 0.3, 1000, 3),
            _bar(base, ref_level + 0.1, 2200, 2),
            _bar(base, ref_level + 0.2, 2500, 1),
            _bar(base, ref_level + 0.3, 2600, 0),
        ]
        gamma = _gamma_trend("SPY", ref_level + 0.3)
        snap = _snap("SPY", ref_level + 0.3)
        snap.timestamp = base

        decision = evaluate_index_entry_trigger(
            positioning=snapshot,
            gamma=gamma,
            snapshot=snap,
            recent_bars=bars,
            config=cfg,
        )
        assert decision is not None
        assert decision.option_type == "call"
        assert decision.symbol == "SPY"

    @pytest.mark.asyncio
    async def test_max_trades_per_day_enforced(self, tmp_path):
        cfg = _cfg(
            tmp_path,
            max_trades_per_day=1,
            dry_run=True,
            min_flow_premium=3_000_000.0,
            allow_trading_without_gamma=True,
            entry_start_time="09:30",
            entry_end_time="15:30",
        )

        persist_index_flow_records(
            [
                _flow_row(
                    "SPY",
                    strike=512,
                    premium=15_000_000,
                    option_type="call",
                    side="ask",
                    row_id=f"max-{i}",
                    timestamp=f"2026-03-31T08:{30+i}:00Z",
                )
                for i in range(5)
            ]
            + [
                _flow_row(
                    "QQQ",
                    strike=445,
                    premium=15_000_000,
                    option_type="call",
                    side="ask",
                    row_id=f"max-q-{i}",
                    timestamp=f"2026-03-31T08:{30+i}:00Z",
                )
                for i in range(5)
            ],
            config=cfg,
        )

        gamma = _gamma_trend("SPY", 512.3)
        runtime = _make_runtime(
            cfg, gamma=gamma, candidate=_candidate("SPY", 512.0), account_equity=100_000.0
        )
        runtime._broker.get_snapshots = AsyncMock(
            side_effect=[
                {"SPY": _snap("SPY", 510.0), "QQQ": _snap("QQQ", 443.0)},
                {"SPY": _snap("SPY", 512.3), "QQQ": _snap("QQQ", 445.3)},
                {"SPY": _snap("SPY", 512.3), "QQQ": _snap("QQQ", 445.3)},
            ]
        )
        base = datetime(2026, 3, 31, 14, 0, tzinfo=UTC)
        runtime._broker.get_bars = AsyncMock(
            return_value=[
                _bar(base, 511.5, 1000, 4),
                _bar(base, 511.8, 1000, 3),
                _bar(base, 512.1, 2200, 2),
                _bar(base, 512.2, 2500, 1),
                _bar(base, 512.3, 2600, 0),
            ]
        )

        await runtime.build_and_persist_snapshots(now=datetime(2026, 3, 31, 13, 30, tzinfo=UTC))
        decisions = await runtime.run_cycle(now=base, dry_run=True)

        # max_trades_per_day=1 → at most 1 entry
        assert len(decisions) <= 1

    @pytest.mark.asyncio
    async def test_snapshot_persist_and_reload_preserves_state(self, tmp_path):
        cfg = _cfg(tmp_path, min_flow_premium=3_000_000.0)
        persist_index_flow_records(
            [
                _flow_row(
                    "SPY",
                    strike=512,
                    premium=15_000_000,
                    option_type="call",
                    side="ask",
                    row_id="persist-1",
                    timestamp="2026-03-31T08:30:00Z",
                ),
            ],
            config=cfg,
        )
        runtime = _make_runtime(cfg)
        runtime._broker.get_snapshots = AsyncMock(
            return_value={"SPY": _snap("SPY", 510.0), "QQQ": _snap("QQQ", 443.0)}
        )
        build_time = datetime(2026, 3, 31, 13, 30, tzinfo=UTC)
        built = await runtime.build_and_persist_snapshots(now=build_time)
        # Reload from disk
        loaded = runtime.load_snapshots(now=build_time)

        for symbol in built:
            assert loaded[symbol].state == built[symbol].state
            assert loaded[symbol].confidence == built[symbol].confidence
            assert loaded[symbol].pressure_score == built[symbol].pressure_score
            assert len(loaded[symbol].support_zones) == len(built[symbol].support_zones)
            assert len(loaded[symbol].resistance_zones) == len(built[symbol].resistance_zones)
            assert loaded[symbol].source_flow_count == built[symbol].source_flow_count

        # Verify the JSON file is well-formed
        path = tmp_path / f"session_snapshot_{build_time.strftime('%Y%m%d')}.json"
        assert path.exists()
        payload = json.loads(path.read_text())
        assert "snapshots" in payload
        assert "SPY" in payload["snapshots"]
