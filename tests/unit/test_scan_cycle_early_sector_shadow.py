from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

import engine.scan_cycle as sc
from core.models import Bar, Timeframe
from engine.sector_heat import SectorHeatResult


def _bars() -> list[Bar]:
    start = datetime(2026, 3, 1, tzinfo=UTC)
    bars: list[Bar] = []
    for idx in range(25):
        close = 100.0 + idx * 0.4
        bars.append(
            Bar(
                instrument_id=1,
                ticker="AMD",
                timeframe=Timeframe.D1,
                bar_time=start + timedelta(days=idx),
                open=close - 0.5,
                high=close + 0.8,
                low=close - 1.0,
                close=close,
                volume=1_000_000,
            )
        )
    return bars


def _hot_sector() -> SectorHeatResult:
    return SectorHeatResult(
        basket_name="semiconductors",
        etf="SMH",
        heat_score=86.0,
        rank=1,
        is_hot=True,
        etf_return=0.012,
        vs_qqq=0.008,
        vs_spy=0.009,
        breadth_green_pct=0.80,
        breadth_above_vwap_pct=0.80,
        volume_ratio=2.0,
        catalyst_score=0.0,
        flow_alignment=0.0,
        reason_codes=("sector_hot",),
    )


class _SettingsPatch:
    def __init__(self, **values):
        self.values = values
        self.originals = {}

    def __enter__(self):
        for key, value in self.values.items():
            section_name, field_name = key.split("__", 1)
            section = getattr(sc.settings, section_name)
            self.originals[key] = getattr(section, field_name)
            setattr(section, field_name, value)

    def __exit__(self, *_):
        for key, value in self.originals.items():
            section_name, field_name = key.split("__", 1)
            setattr(getattr(sc.settings, section_name), field_name, value)


@pytest.mark.asyncio
async def test_scan_cycle_early_sector_shadow_writes_row_without_execution(monkeypatch):
    writer = Mock()
    monkeypatch.setattr(sc, "append_shadow_event_row", writer)
    monkeypatch.setattr(sc.market_clock, "now_et", lambda: datetime(2026, 4, 24, 14, 0, tzinfo=UTC))
    monkeypatch.setattr(sc.market_clock, "is_market_open", lambda *_: True)

    with _SettingsPatch(
        early_sector_momentum__enabled=True,
        early_sector_momentum__shadow_mode=True,
        early_sector_momentum__require_orb=False,
        early_sector_momentum__min_entry_score=80.0,
        early_sector_momentum__block_leveraged_etf_options=True,
    ):
        candidate = await sc._evaluate_early_sector_shadow_candidate(
            ticker="AMD",
            snap={"ticker": "AMD", "last": 110.0, "volume": 1_000_000, "vwap": 108.5},
            bars=_bars(),
            sector_heat_by_name={"semiconductors": _hot_sector()},
            avg_dollar_volume_20=500_000_000.0,
            intraday_bar_cache={},
            scan_summary={},
        )

    assert candidate is not None
    assert candidate.admitted is True
    assert writer.call_count == 1
    row = writer.call_args.args[0]
    assert row["ticker"] == "AMD"
    assert row["lane"] == "early_sector_momentum"


@pytest.mark.asyncio
async def test_scan_cycle_early_sector_shadow_blocks_leveraged_etf_options(monkeypatch):
    writer = Mock()
    monkeypatch.setattr(sc, "append_shadow_event_row", writer)

    with _SettingsPatch(
        early_sector_momentum__enabled=True,
        early_sector_momentum__shadow_mode=True,
        early_sector_momentum__require_orb=False,
        early_sector_momentum__block_leveraged_etf_options=True,
    ):
        candidate = await sc._evaluate_early_sector_shadow_candidate(
            ticker="SOXL",
            snap={"ticker": "SOXL", "last": 109.8, "volume": 1_000_000, "vwap": 108.5},
            bars=_bars(),
            sector_heat_by_name={"semiconductors": _hot_sector()},
            avg_dollar_volume_20=500_000_000.0,
            intraday_bar_cache={},
            scan_summary={},
        )

    assert candidate is not None
    assert candidate.admitted is False
    assert "leveraged_etf_options_blocked" in candidate.reason_codes
    assert writer.call_count == 0
