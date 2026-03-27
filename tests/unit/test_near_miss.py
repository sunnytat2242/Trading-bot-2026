from __future__ import annotations

import csv
from datetime import UTC, datetime

import pytest

from core.models import Bar, Timeframe
from engine.near_miss import (
    append_near_miss_csv,
    build_near_miss_record,
    compute_forward_returns_from_bars,
    enrich_near_miss_rows,
)


def _bar(ts: datetime, close: float) -> Bar:
    return Bar(
        instrument_id=1,
        ticker="TEST",
        timeframe=Timeframe.M5,
        bar_time=ts,
        open=close,
        high=close,
        low=close,
        close=close,
        volume=100,
    )


def test_build_near_miss_record_computes_gaps_and_score():
    record = build_near_miss_record(
        timestamp=datetime(2026, 3, 27, 16, 17, tzinfo=UTC),
        symbol="COIN",
        side="PUT",
        reject_stage="freshness_gate",
        reject_reason="low_relative_volume_for_time_of_day",
        rv_actual=1.1,
        rv_threshold=1.5,
        intraday_chg_actual=0.0,
        intraday_chg_threshold=-0.0075,
        break_distance_actual=0.012,
        break_distance_threshold=0.005,
        spot_price_actual=175.25,
    )

    assert record.rv_gap == pytest.approx(0.4)
    assert record.intraday_gap == pytest.approx(0.0075)
    assert record.break_gap == 0.0
    assert 0.0 < record.near_miss_score < 1.0


def test_append_near_miss_csv_writes_header_and_row(tmp_path):
    output_path = tmp_path / "near_miss.csv"
    record = build_near_miss_record(
        timestamp=datetime(2026, 3, 27, 16, 17, tzinfo=UTC),
        symbol="MARA",
        side="PUT",
        reject_stage="freshness_gate",
        reject_reason="low_relative_volume_for_time_of_day",
        rv_actual=1.1,
        rv_threshold=1.5,
        intraday_chg_actual=0.0,
        intraday_chg_threshold=-0.0075,
        break_distance_actual=0.008,
        break_distance_threshold=0.005,
        spot_price_actual=19.8,
    )

    append_near_miss_csv(record, output_path=output_path)

    with output_path.open("r", newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    assert len(rows) == 1
    assert rows[0]["symbol"] == "MARA"
    assert rows[0]["reject_stage"] == "freshness_gate"
    assert rows[0]["spot_price_actual"] == "19.8"


def test_compute_forward_returns_from_bars_uses_bar_end_time():
    base_time = datetime(2026, 3, 27, 16, 17, tzinfo=UTC)
    bars = [
        _bar(datetime(2026, 3, 27, 16, 21, tzinfo=UTC), 95.0),
        _bar(datetime(2026, 3, 27, 16, 31, tzinfo=UTC), 90.0),
        _bar(datetime(2026, 3, 27, 16, 46, tzinfo=UTC), 85.0),
    ]

    enriched = compute_forward_returns_from_bars(
        timestamp=base_time,
        base_price=100.0,
        bars=bars,
    )

    assert enriched["fwd_5m_return"] == pytest.approx(-0.05)
    assert enriched["fwd_15m_return"] == pytest.approx(-0.10)
    assert enriched["fwd_30m_return"] == pytest.approx(-0.15)


@pytest.mark.asyncio
async def test_enrich_near_miss_rows_appends_forward_returns():
    rows = [
        {
            "timestamp": "2026-03-27T16:17:00+00:00",
            "symbol": "BUR",
            "spot_price_actual": "100.0",
        }
    ]

    async def fake_fetch_bars(
        ticker: str,
        timeframe: str,
        start: datetime,
        end: datetime,
        limit: int = 0,
    ) -> list[Bar]:
        assert ticker == "BUR"
        assert timeframe == "1Min"
        return [
            _bar(datetime(2026, 3, 27, 16, 21, tzinfo=UTC), 95.0),
            _bar(datetime(2026, 3, 27, 16, 31, tzinfo=UTC), 90.0),
            _bar(datetime(2026, 3, 27, 16, 46, tzinfo=UTC), 85.0),
        ]

    enriched = await enrich_near_miss_rows(rows, fetch_bars=fake_fetch_bars)

    assert enriched[0]["fwd_5m_return"] == pytest.approx(-0.05)
    assert enriched[0]["fwd_15m_return"] == pytest.approx(-0.10)
    assert enriched[0]["fwd_30m_return"] == pytest.approx(-0.15)
