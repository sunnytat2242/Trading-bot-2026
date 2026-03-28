from __future__ import annotations

import csv
import json
from datetime import UTC, datetime

import pytest

from core.models import Bar, Timeframe
from engine.mega_cap_override_tracker import (
    append_mega_cap_override_csv,
    build_mega_cap_override_learning_payload,
    build_mega_cap_override_learning_recommendations,
    build_mega_cap_override_record,
    enrich_mega_cap_override_rows,
    render_mega_cap_override_learning_report,
    render_mega_cap_override_summary,
    save_mega_cap_override_learning_review,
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
async def test_enrich_mega_cap_override_rows_appends_forward_and_benchmark_returns():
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
        assert timeframe == "1Min"
        if ticker == "META":
            return [
                _bar(datetime(2026, 3, 27, 16, 21, tzinfo=UTC), 98.0),
                _bar(datetime(2026, 3, 27, 16, 31, tzinfo=UTC), 95.0),
                _bar(datetime(2026, 3, 27, 16, 46, tzinfo=UTC), 90.0),
            ]
        if ticker == "SPY":
            return [
                _bar(datetime(2026, 3, 27, 16, 17, tzinfo=UTC), 100.0),
                _bar(datetime(2026, 3, 27, 16, 21, tzinfo=UTC), 99.0),
                _bar(datetime(2026, 3, 27, 16, 31, tzinfo=UTC), 97.0),
                _bar(datetime(2026, 3, 27, 16, 46, tzinfo=UTC), 96.0),
            ]
        raise AssertionError(f"Unexpected ticker: {ticker}")

    enriched = await enrich_mega_cap_override_rows(
        rows,
        fetch_bars=fake_fetch_bars,
        benchmark_symbol="SPY",
    )

    assert enriched[0]["fwd_5m_return"] == pytest.approx(-0.02)
    assert enriched[0]["fwd_15m_return"] == pytest.approx(-0.05)
    assert enriched[0]["fwd_30m_return"] == pytest.approx(-0.10)
    assert enriched[0]["benchmark_fwd_5m_return"] == pytest.approx(-0.01)
    assert enriched[0]["benchmark_fwd_15m_return"] == pytest.approx(-0.03)
    assert enriched[0]["benchmark_fwd_30m_return"] == pytest.approx(-0.04)
    assert enriched[0]["excess_vs_benchmark_15m_return"] == pytest.approx(-0.02)


def test_summarize_and_recommend_mega_cap_override_learning():
    rows = [
        {
            "symbol": "META",
            "fwd_5m_return": "-0.01",
            "fwd_15m_return": "-0.03",
            "fwd_30m_return": "-0.04",
            "excess_vs_benchmark_15m_return": "-0.02",
            "excess_vs_benchmark_30m_return": "-0.03",
        },
        {
            "symbol": "META",
            "fwd_5m_return": "0.00",
            "fwd_15m_return": "-0.01",
            "fwd_30m_return": "-0.02",
            "excess_vs_benchmark_15m_return": "-0.01",
            "excess_vs_benchmark_30m_return": "-0.02",
        },
        {
            "symbol": "META",
            "fwd_5m_return": "-0.01",
            "fwd_15m_return": "-0.02",
            "fwd_30m_return": "-0.03",
            "excess_vs_benchmark_15m_return": "-0.01",
            "excess_vs_benchmark_30m_return": "-0.02",
        },
        {
            "symbol": "META",
            "fwd_5m_return": "-0.02",
            "fwd_15m_return": "-0.04",
            "fwd_30m_return": "-0.05",
            "excess_vs_benchmark_15m_return": "-0.03",
            "excess_vs_benchmark_30m_return": "-0.04",
        },
        {
            "symbol": "META",
            "fwd_5m_return": "-0.01",
            "fwd_15m_return": "-0.03",
            "fwd_30m_return": "-0.03",
            "excess_vs_benchmark_15m_return": "-0.02",
            "excess_vs_benchmark_30m_return": "-0.02",
        },
    ]

    summary = summarize_enriched_mega_cap_override_rows(rows, benchmark_symbol="SPY")
    recommendations = build_mega_cap_override_learning_recommendations(
        rows,
        benchmark_symbol="SPY",
    )

    assert summary["total_cases"] == 5
    assert summary["avg_fwd_15m_return"] == pytest.approx((-0.03 - 0.01 - 0.02 - 0.04 - 0.03) / 5)
    assert summary["avg_excess_vs_benchmark_15m_return"] == pytest.approx(
        (-0.02 - 0.01 - 0.01 - 0.03 - 0.02) / 5
    )
    assert summary["put_win_rate_30m"] == pytest.approx(1.0)
    assert summary["per_symbol"]["META"]["count"] == 5

    assert (
        recommendations[0]["rule_being_tested"]
        == "current live mega-cap same-bar PUT override for META"
    )
    assert recommendations[0]["action_type"] == "KEEP"
    assert recommendations[0]["confidence_level"] == "medium"

    rendered = render_mega_cap_override_summary(summary)
    assert "Avg excess vs SPY 15m" in rendered

    learning_report = render_mega_cap_override_learning_report(summary, recommendations)
    assert "Recommendations:" in learning_report
    assert "KEEP current live mega-cap same-bar PUT override for META" in learning_report


def test_save_mega_cap_override_learning_review(tmp_path):
    payload = build_mega_cap_override_learning_payload(
        input_path=tmp_path / "source.csv",
        enriched_output_path=tmp_path / "source_enriched.csv",
        summary={"benchmark_symbol": "SPY", "total_cases": 5},
        recommendations=[
            {
                "rule_being_tested": "current live mega-cap same-bar PUT override for META",
                "exact_condition": "Keep unchanged while collecting more cases.",
                "why": "Observed negative forward returns in the current override sample.",
                "sample_size": 5,
                "confidence_level": "medium",
                "action_type": "KEEP",
            }
        ],
    )

    json_path = tmp_path / "mega_cap_override_latest.json"
    csv_path = tmp_path / "mega_cap_override_latest.csv"
    save_mega_cap_override_learning_review(payload, json_path=json_path, csv_path=csv_path)

    saved = json.loads(json_path.read_text(encoding="utf-8"))
    csv_text = csv_path.read_text(encoding="utf-8")

    assert saved["benchmark_symbol"] == "SPY"
    assert saved["recommendations"][0]["action_type"] == "KEEP"
    assert (
        "rule_being_tested,exact_condition,why,sample_size,confidence_level,action_type" in csv_text
    )
    assert "current live mega-cap same-bar PUT override for META" in csv_text
