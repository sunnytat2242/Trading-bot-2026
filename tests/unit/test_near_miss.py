from __future__ import annotations

import csv
import os
from datetime import UTC, datetime

import pytest

from core.models import Bar, Timeframe
from engine.near_miss import (
    append_near_miss_csv,
    build_near_miss_record,
    compute_forward_returns_from_bars,
    enrich_near_miss_rows,
    load_near_miss_summary,
    summarize_near_miss_rows,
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


def test_append_near_miss_csv_migrates_existing_header(tmp_path):
    output_path = tmp_path / "near_miss.csv"
    output_path.write_text(
        "\n".join(
            [
                "timestamp,symbol,side,reject_stage,reject_reason,near_miss_score",
                "2026-03-27T16:17:00+00:00,OLD,CALL,freshness_gate,late_after_breakout,0.4",
            ]
        ),
        encoding="utf-8",
    )
    record = build_near_miss_record(
        timestamp=datetime(2026, 3, 27, 16, 18, tzinfo=UTC),
        symbol="NEW",
        side="CALL",
        reject_stage="freshness_gate",
        reject_reason="late_after_breakout",
        rv_actual=1.3,
        rv_threshold=1.2,
        intraday_chg_actual=0.01,
        intraday_chg_threshold=0.0075,
        break_distance_actual=0.02,
        break_distance_threshold=0.01,
        spot_price_actual=120.0,
        flow_primary_detected=True,
        flow_primary_direction="bullish",
        flow_primary_confidence=0.8,
        flow_primary_reason_code="flow_override_minervini",
        avg_dollar_volume_20=125_000_000.0,
        liquid_adv_threshold=50_000_000.0,
        liquid_underlying=True,
    )

    append_near_miss_csv(record, output_path=output_path)

    with output_path.open("r", newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    assert len(rows) == 2
    assert rows[0]["symbol"] == "OLD"
    assert rows[1]["symbol"] == "NEW"
    assert rows[1]["flow_primary_direction"] == "bullish"
    assert rows[1]["liquid_underlying"] == "True"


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


def test_summarize_near_miss_rows_groups_reasons_and_returns():
    summary = summarize_near_miss_rows(
        [
            {
                "reject_stage": "freshness_gate",
                "reject_reason": "low_relative_volume_for_time_of_day",
                "near_miss_score": "0.6",
                "fwd_15m_return": "-0.02",
                "fwd_30m_return": "-0.03",
            },
            {
                "reject_stage": "freshness_gate",
                "reject_reason": "low_relative_volume_for_time_of_day",
                "near_miss_score": "0.8",
                "fwd_15m_return": "-0.01",
            },
        ]
    )

    assert summary["total_rows"] == 2
    assert summary["by_stage"]["freshness_gate"] == 2
    assert summary["top_reasons"]["low_relative_volume_for_time_of_day"] == 2


def test_summarize_near_miss_rows_builds_uw_bullish_late_breakout_review():
    summary = summarize_near_miss_rows(
        [
            {
                "symbol": "TSLA",
                "side": "CALL",
                "reject_stage": "freshness_gate",
                "reject_reason": "late_after_breakout: no close at/above 20-day high",
                "near_miss_score": "0.7",
                "fwd_15m_return": "-0.001",
                "fwd_30m_return": "0.002",
                "flow_primary_detected": "True",
                "flow_primary_direction": "bullish",
                "liquid_underlying": "True",
            },
            {
                "symbol": "QQQ",
                "side": "CALL",
                "reject_stage": "freshness_gate",
                "reject_reason": "late_after_breakout: no close at/above 20-day high",
                "near_miss_score": "0.9",
                "fwd_15m_return": "-0.002",
                "fwd_30m_return": "0.001",
                "flow_primary_detected": "True",
                "flow_primary_direction": "bullish",
                "liquid_underlying": "True",
            },
            {
                "symbol": "PFE",
                "side": "CALL",
                "reject_stage": "freshness_gate",
                "reject_reason": "late_after_breakout: no close at/above 20-day high",
                "near_miss_score": "0.6",
                "fwd_15m_return": "0.010",
                "fwd_30m_return": "0.020",
                "flow_primary_detected": "False",
                "flow_primary_direction": "bullish",
                "liquid_underlying": "True",
            },
        ]
    )

    review = summary["uw_bullish_late_after_breakout_review"]
    assert review["total_rows"] == 2
    assert review["avg_fwd_15m_return"] == pytest.approx(-0.0015)
    assert review["avg_fwd_30m_return"] == pytest.approx(0.0015)
    assert review["top_symbols"]["TSLA"] == 1


def test_load_near_miss_summary_filters_recent_rows(tmp_path):
    report_path = tmp_path / "near_miss_rejections_enriched.csv"
    recent_ts = datetime.now(UTC)
    stale_ts = recent_ts.replace(year=recent_ts.year - 1)
    report_path.write_text(
        "\n".join(
            [
                "timestamp,symbol,reject_stage,reject_reason,near_miss_score,fwd_15m_return,fwd_30m_return",
                f"{recent_ts.isoformat()},BUR,freshness_gate,low_relative_volume_for_time_of_day,0.7,-0.02,-0.03",
                f"{stale_ts.isoformat()},BUR,freshness_gate,late_entry,0.2,0.01,0.02",
            ]
        ),
        encoding="utf-8",
    )

    summary = load_near_miss_summary(report_path=report_path, days=30)

    assert summary["total_rows"] == 1
    assert summary["top_reasons"]["low_relative_volume_for_time_of_day"] == 1


def test_load_near_miss_summary_prefers_fresher_raw_rows(tmp_path, monkeypatch):
    import engine.near_miss as near_miss

    raw_path = tmp_path / "near_miss_rejections.csv"
    enriched_path = tmp_path / "near_miss_rejections_enriched.csv"
    recent_ts = datetime.now(UTC)

    raw_path.write_text(
        "\n".join(
            [
                "timestamp,symbol,reject_stage,reject_reason,near_miss_score",
                f"{recent_ts.isoformat()},TSLA,freshness_gate,raw_reason,0.9",
            ]
        ),
        encoding="utf-8",
    )
    enriched_path.write_text(
        "\n".join(
            [
                "timestamp,symbol,reject_stage,reject_reason,near_miss_score,fwd_15m_return,fwd_30m_return",
                f"{recent_ts.isoformat()},TSLA,freshness_gate,enriched_reason,0.2,-0.01,-0.02",
            ]
        ),
        encoding="utf-8",
    )
    raw_mtime = recent_ts.timestamp()
    enriched_mtime = raw_mtime - 3600
    os.utime(raw_path, (raw_mtime, raw_mtime))
    os.utime(enriched_path, (enriched_mtime, enriched_mtime))

    monkeypatch.setattr(near_miss, "NEAR_MISS_REPORT_PATH", raw_path)
    monkeypatch.setattr(near_miss, "NEAR_MISS_ENRICHED_REPORT_PATH", enriched_path)

    summary = near_miss.load_near_miss_summary(days=30)

    assert summary["total_rows"] == 1
    assert summary["top_reasons"]["raw_reason"] == 1
