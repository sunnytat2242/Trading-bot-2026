from __future__ import annotations

import csv
from datetime import UTC, datetime

import pytest

from core.models import Bar, Timeframe
from engine.mega_cap_override_tracker import (
    append_mega_cap_override_csv,
    build_mega_cap_override_record,
    enrich_mega_cap_override_rows,
    render_mega_cap_override_summary,
    summarize_enriched_mega_cap_override_rows,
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


def test_build_mega_cap_override_record_and_persist(tmp_path):
    output_path = tmp_path / "mega_cap_override.csv"
    record = build_mega_cap_override_record(
        timestamp=datetime(2026, 3, 27, 16, 17, tzinfo=UTC),
        symbol="META",
        side="PUT",
        setup_type="impulse",
        pass_stage="freshness_gate_pass",
        adjusted_relative_volume=1.95,
        adjusted_relative_volume_threshold=1.8,
        break_distance_actual=0.026,
        break_distance_threshold=0.02,
        intraday_chg_actual=-0.0015,
        bars_since_event=0,
        spot_price_actual=523.4,
    )

    append_mega_cap_override_csv(record, output_path=output_path)

    with output_path.open("r", newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    assert len(rows) == 1
    assert rows[0]["symbol"] == "META"
    assert rows[0]["setup_type"] == "impulse"
    assert rows[0]["mega_cap_same_bar_override_used"] == "True"


@pytest.mark.asyncio
async def test_enrich_mega_cap_override_rows_appends_forward_returns():
    rows = [
        {
            "timestamp": "2026-03-27T16:17:00+00:00",
            "symbol": "META",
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
        assert ticker == "META"
        assert timeframe == "1Min"
        return [
            _bar(datetime(2026, 3, 27, 16, 21, tzinfo=UTC), 98.0),
            _bar(datetime(2026, 3, 27, 16, 31, tzinfo=UTC), 95.0),
            _bar(datetime(2026, 3, 27, 16, 46, tzinfo=UTC), 90.0),
        ]

    enriched = await enrich_mega_cap_override_rows(rows, fetch_bars=fake_fetch_bars)

    assert enriched[0]["fwd_5m_return"] == pytest.approx(-0.02)
    assert enriched[0]["fwd_15m_return"] == pytest.approx(-0.05)
    assert enriched[0]["fwd_30m_return"] == pytest.approx(-0.10)


def test_summarize_enriched_mega_cap_override_rows():
    rows = [
        {
            "symbol": "META",
            "fwd_5m_return": "-0.01",
            "fwd_15m_return": "-0.03",
            "fwd_30m_return": "-0.04",
        },
        {
            "symbol": "META",
            "fwd_5m_return": "0.00",
            "fwd_15m_return": "-0.01",
            "fwd_30m_return": "-0.02",
        },
        {
            "symbol": "MSFT",
            "fwd_5m_return": "0.01",
            "fwd_15m_return": "0.02",
            "fwd_30m_return": "-0.01",
        },
    ]

    summary = summarize_enriched_mega_cap_override_rows(rows)

    assert summary["total_cases"] == 3
    assert summary["avg_fwd_15m_return"] == pytest.approx((-0.03 - 0.01 + 0.02) / 3)
    assert summary["put_win_rate_15m"] == pytest.approx(2 / 3)
    assert summary["put_win_rate_30m"] == pytest.approx(1.0)
    assert summary["per_symbol"]["META"]["count"] == 2

    rendered = render_mega_cap_override_summary(summary)
    assert "Mega-Cap Same-Bar PUT Override Summary" in rendered
    assert "META: count=2" in rendered
