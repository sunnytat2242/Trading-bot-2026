from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from engine.early_momentum import (
    EarlyMomentumCandidateInput,
    append_shadow_event_row,
    apply_momentum_capacity_reservation,
    build_shadow_event_row,
    enrich_shadow_event_rows,
    evaluate_early_momentum_candidate,
    merge_orb_result,
    rank_early_momentum_candidates,
)
from engine.intraday_trigger import IntradayTriggerResult


def _input(**overrides) -> EarlyMomentumCandidateInput:
    data = {
        "ticker": "AMD",
        "sector_name": "semiconductors",
        "sector_heat_score": 84.0,
        "sector_heat_rank": 1,
        "intraday_return": 0.012,
        "relative_strength_vs_sector": 0.004,
        "distance_to_20d_high_pct": -0.006,
        "vwap_relation_pct": 0.003,
        "time_adjusted_rvol": 2.2,
        "avg_dollar_volume_20": 500_000_000.0,
        "option_spread_pct": 0.04,
        "is_leveraged_etf": False,
    }
    data.update(overrides)
    return EarlyMomentumCandidateInput(**data)


def _orb(triggered: bool = True) -> IntradayTriggerResult:
    return IntradayTriggerResult(
        triggered=triggered,
        direction="long" if triggered else "",
        reason="AMD: ORB long break" if triggered else "AMD: no ORB break",
        orb_high=101.0,
        orb_low=99.0,
        trigger_bar_close=101.8 if triggered else 100.5,
        trigger_bar_volume=180_000,
        orb_volume_avg=100_000,
        volume_ratio=1.8,
        trigger_time_et="09:45",
        reason_code="orb_long_break" if triggered else "orb_no_breakout",
    )


def test_early_momentum_candidate_passes_as_shadow_watchlist_before_orb():
    result = evaluate_early_momentum_candidate(_input())

    assert result.admitted is True
    assert result.entry_lane == "early_sector_momentum"
    assert result.score >= 80.0
    assert result.allow_credit_spreads is False
    assert "early_sector_watchlist" in result.reason_codes
    assert result.fingerprint["sector_heat_score"] == pytest.approx(84.0)
    assert result.fingerprint["early_momentum_score"] == pytest.approx(result.score)


def test_early_momentum_blocks_leveraged_etf_options_by_default():
    result = evaluate_early_momentum_candidate(_input(ticker="SOXL", is_leveraged_etf=True))

    assert result.admitted is False
    assert "leveraged_etf_options_blocked" in result.reason_codes


def test_orb_merge_only_promotes_existing_early_watchlist_candidate():
    watchlist = evaluate_early_momentum_candidate(_input())
    promoted = merge_orb_result(watchlist, _orb())

    assert promoted.admitted is True
    assert promoted.fingerprint["orb_triggered"] is True
    assert promoted.fingerprint["orb_direction"] == "long"
    assert promoted.fingerprint["entry_lane"] == "early_sector_momentum"

    rejected = evaluate_early_momentum_candidate(_input(sector_heat_score=45.0))
    not_promoted = merge_orb_result(rejected, _orb())

    assert not_promoted.admitted is False
    assert not_promoted.fingerprint.get("orb_triggered") is not True


def test_top_n_ranking_and_capacity_reservation_skip_lower_ranked_candidates():
    candidates = [
        merge_orb_result(evaluate_early_momentum_candidate(_input(ticker="AMD")), _orb()),
        merge_orb_result(
            evaluate_early_momentum_candidate(
                _input(ticker="INTC", relative_strength_vs_sector=0.010, time_adjusted_rvol=3.5)
            ),
            _orb(),
        ),
        merge_orb_result(
            evaluate_early_momentum_candidate(
                _input(ticker="MU", relative_strength_vs_sector=0.002, time_adjusted_rvol=1.7)
            ),
            _orb(),
        ),
    ]

    ranked = rank_early_momentum_candidates(candidates)
    decisions = apply_momentum_capacity_reservation(
        ranked,
        daily_premium_capacity=10_000.0,
        reserved_capacity_pct=0.30,
        starter_premium=1_200.0,
        max_entries=2,
    )

    admitted = [item for item in decisions if item.action == "reserve_for_entry"]
    skipped = [item for item in decisions if item.action == "skip"]

    assert [item.candidate.ticker for item in admitted] == ["INTC", "AMD"]
    assert skipped[0].candidate.ticker == "MU"
    assert skipped[0].reason == "opportunity_cost_lower_rank"
    assert admitted[0].candidate.fingerprint["reserved_momentum_capacity_used"] == pytest.approx(
        1200.0
    )


def test_shadow_event_row_contains_promotion_inputs():
    candidate = merge_orb_result(evaluate_early_momentum_candidate(_input()), _orb())
    row = build_shadow_event_row(
        candidate,
        observed_at=datetime(2026, 4, 24, 14, 45, tzinfo=UTC),
        option_return_30m=0.12,
        underlying_return_30m=0.006,
    )

    assert row["trade_date"] == "2026-04-24"
    assert row["ticker"] == "AMD"
    assert row["lane"] == "early_sector_momentum"
    assert row["option_return_30m"] == pytest.approx(0.12)
    assert row["early_momentum_score"] == pytest.approx(candidate.score)


def test_shadow_event_writer_appends_csv_with_stable_headers(tmp_path):
    candidate = merge_orb_result(evaluate_early_momentum_candidate(_input()), _orb())
    row = build_shadow_event_row(
        candidate,
        observed_at=datetime(2026, 4, 24, 14, 45, tzinfo=UTC),
        option_return_30m=0.12,
        underlying_return_30m=0.006,
    )
    path = tmp_path / "early_sector_shadow.csv"

    append_shadow_event_row(row, path=path)
    append_shadow_event_row({**row, "ticker": "INTC", "symbol": "INTC"}, path=path)
    append_shadow_event_row(row, path=path)

    text = path.read_text(encoding="utf-8")
    assert text.count("trade_date,") == 1
    assert len(text.strip().splitlines()) == 3
    assert "AMD" in text
    assert "INTC" in text


@pytest.mark.asyncio
async def test_shadow_event_enrichment_reuses_forward_return_shape():
    async def fetch_bars(symbol, timeframe, start, end, limit=80):
        assert symbol == "AMD"
        assert timeframe == "1Min"
        return [
            SimpleNamespace(timestamp=datetime(2026, 4, 24, 14, 45, tzinfo=UTC), close=100.0),
            SimpleNamespace(timestamp=datetime(2026, 4, 24, 14, 50, tzinfo=UTC), close=101.0),
            SimpleNamespace(timestamp=datetime(2026, 4, 24, 15, 0, tzinfo=UTC), close=102.0),
            SimpleNamespace(timestamp=datetime(2026, 4, 24, 15, 15, tzinfo=UTC), close=103.0),
        ]

    rows = [
        {
            "trade_date": "2026-04-24",
            "observed_at_et": "2026-04-24T10:45:00-04:00",
            "ticker": "AMD",
            "symbol": "AMD",
            "side": "CALL",
            "lane": "early_sector_momentum",
            "entry_underlying_price": "100.0",
            "option_return_30m": "",
            "underlying_return_30m": "",
        }
    ]

    enriched = await enrich_shadow_event_rows(rows, fetch_bars=fetch_bars)

    assert enriched[0]["underlying_return_30m"] == pytest.approx(0.03)
    assert enriched[0]["fwd_5m_return"] == pytest.approx(0.01)
    assert enriched[0]["fwd_15m_return"] == pytest.approx(0.02)
    assert enriched[0]["fwd_30m_return"] == pytest.approx(0.03)
