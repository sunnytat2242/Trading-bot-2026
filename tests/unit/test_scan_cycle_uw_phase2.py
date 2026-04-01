from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from config.settings import settings
from core.models import Direction, OptionType, Regime, Signal
from engine.scan_cycle import (
    _apply_uw_phase2_priority_ordering,
    _resolve_uw_phase2_priority_boost,
)


@contextmanager
def _temporary_phase2_settings(**overrides):
    originals = {}
    for key, value in overrides.items():
        if "__" in key:
            section_name, field_name = key.split("__", 1)
            section = getattr(settings, section_name)
            originals[key] = getattr(section, field_name)
            setattr(section, field_name, value)
        else:
            originals[key] = getattr(settings, key)
            setattr(settings, key, value)
    try:
        yield
    finally:
        for key, value in originals.items():
            if "__" in key:
                section_name, field_name = key.split("__", 1)
                setattr(getattr(settings, section_name), field_name, value)
            else:
                setattr(settings, key, value)


def _make_signal(
    ticker: str, *, snapshot_volume: float = 1_000_000.0, flow_rank: float = 0.0
) -> Signal:
    return Signal(
        instrument_id=1,
        ticker=ticker,
        direction=Direction.LONG,
        option_type=OptionType.CALL,
        strike=100.0,
        expiry=(datetime.now(UTC) + timedelta(days=21)).date(),
        dte=21,
        ml_confidence=0.7,
        confirming_indicators=["rsi_bullish"],
        expected_return=None,
        risk_score=0.2,
        execution_cost=0.02,
        alpha_score=0.6,
        regime=Regime.TRENDING,
        fingerprint={
            "snapshot_volume": snapshot_volume,
            "flow_primary_rank_score": flow_rank,
        },
        signal_time=datetime.now(UTC),
        thesis_direction=Direction.LONG,
    )


def _write_prep_snapshot(
    snapshot_dir: Path, *, prep_date: datetime.date, board: list[dict]
) -> None:
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    path = snapshot_dir / f"uw_next_session_prep_{prep_date.strftime('%Y%m%d')}.json"
    payload = {
        "prep_date": prep_date.isoformat(),
        "generated_at": datetime.now(UTC).isoformat(),
        "context_only": True,
        "execution_authority": False,
        "board": board,
    }
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_uw_phase2_tier_a_regular_confirmed_can_reorder_already_valid_names(monkeypatch, tmp_path):
    now_et = datetime(2026, 3, 31, 10, 15, tzinfo=UTC)
    _write_prep_snapshot(
        tmp_path,
        prep_date=now_et.date(),
        board=[
            {
                "symbol": "TSLA",
                "uw_trust_tier": "A",
                "session_label": "regular_confirmed",
                "regular_hours_confirmed": True,
                "stale_flow_flag": False,
                "likely_closing_flow": False,
                "multileg_heavy": False,
            }
        ],
    )
    monkeypatch.setattr("engine.scan_cycle._UW_PHASE2_PREP_DIR", tmp_path)
    monkeypatch.setattr("engine.scan_cycle.market_clock.is_market_open", lambda now: True)
    monkeypatch.setattr("engine.scan_cycle.market_clock.minutes_since_open", lambda now: 45)

    queue = [
        (_make_signal("AAPL"), None, None, None),
        (_make_signal("TSLA"), None, None, None),
    ]

    with _temporary_phase2_settings(
        trade_mode="options",
        uw__next_session_ai_budget_priority_enabled=True,
        uw__next_session_rank_influence_enabled=False,
        uw__next_session_enrichment_priority_enabled=False,
    ):
        reordered = _apply_uw_phase2_priority_ordering(queue, now_et=now_et, stage_label="ai_queue")

    assert [item[0].ticker for item in reordered] == ["TSLA", "AAPL"]
    assert reordered[0][0].fingerprint["uw_phase2_snapshot_matched"] is True
    assert reordered[0][0].fingerprint["uw_phase2_priority_boost"] == 3.0
    assert reordered[0][0].fingerprint["uw_phase2_reason"].endswith("tier_a_regular_confirmed")


def test_uw_phase2_premarket_only_tier_c_gets_no_meaningful_advantage(monkeypatch, tmp_path):
    now_et = datetime(2026, 3, 31, 10, 20, tzinfo=UTC)
    _write_prep_snapshot(
        tmp_path,
        prep_date=now_et.date(),
        board=[
            {
                "symbol": "TSLA",
                "uw_trust_tier": "C",
                "session_label": "premarket_only",
                "regular_hours_confirmed": False,
                "stale_flow_flag": False,
                "likely_closing_flow": False,
                "multileg_heavy": False,
            }
        ],
    )
    monkeypatch.setattr("engine.scan_cycle._UW_PHASE2_PREP_DIR", tmp_path)
    monkeypatch.setattr("engine.scan_cycle.market_clock.is_market_open", lambda now: True)
    monkeypatch.setattr("engine.scan_cycle.market_clock.minutes_since_open", lambda now: 30)

    queue = [
        (_make_signal("AAPL"), None, None, None),
        (_make_signal("TSLA"), None, None, None),
    ]

    with _temporary_phase2_settings(
        trade_mode="options",
        uw__next_session_ai_budget_priority_enabled=True,
    ):
        reordered = _apply_uw_phase2_priority_ordering(queue, now_et=now_et, stage_label="ai_queue")

    assert [item[0].ticker for item in reordered] == ["AAPL", "TSLA"]
    assert reordered[1][0].fingerprint["uw_phase2_priority_boost"] == 0.0
    assert reordered[1][0].fingerprint["uw_phase2_reason"].endswith("context_only")


def test_uw_phase2_malformed_snapshot_fails_soft(monkeypatch, tmp_path):
    now_et = datetime(2026, 3, 31, 10, 5, tzinfo=UTC)
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "uw_next_session_prep_20260331.json").write_text("{not-json", encoding="utf-8")
    monkeypatch.setattr("engine.scan_cycle._UW_PHASE2_PREP_DIR", tmp_path)
    monkeypatch.setattr("engine.scan_cycle.market_clock.is_market_open", lambda now: True)
    monkeypatch.setattr("engine.scan_cycle.market_clock.minutes_since_open", lambda now: 15)

    queue = [
        (_make_signal("AAPL"), None, None, None),
        (_make_signal("TSLA"), None, None, None),
    ]

    with _temporary_phase2_settings(
        trade_mode="options",
        uw__next_session_ai_budget_priority_enabled=True,
    ):
        reordered = _apply_uw_phase2_priority_ordering(queue, now_et=now_et, stage_label="ai_queue")

    assert [item[0].ticker for item in reordered] == ["AAPL", "TSLA"]
    assert "uw_phase2_priority_boost" not in reordered[0][0].fingerprint


def test_uw_phase2_stale_snapshot_has_no_effect(monkeypatch, tmp_path):
    now_et = datetime(2026, 3, 31, 10, 5, tzinfo=UTC)
    _write_prep_snapshot(
        tmp_path,
        prep_date=now_et.date() - timedelta(days=1),
        board=[
            {
                "symbol": "TSLA",
                "uw_trust_tier": "A",
                "session_label": "regular_confirmed",
                "regular_hours_confirmed": True,
                "stale_flow_flag": False,
                "likely_closing_flow": False,
                "multileg_heavy": False,
            }
        ],
    )
    monkeypatch.setattr("engine.scan_cycle._UW_PHASE2_PREP_DIR", tmp_path)
    monkeypatch.setattr("engine.scan_cycle.market_clock.is_market_open", lambda now: True)
    monkeypatch.setattr("engine.scan_cycle.market_clock.minutes_since_open", lambda now: 15)

    queue = [
        (_make_signal("AAPL"), None, None, None),
        (_make_signal("TSLA"), None, None, None),
    ]

    with _temporary_phase2_settings(
        trade_mode="options",
        uw__next_session_ai_budget_priority_enabled=True,
    ):
        reordered = _apply_uw_phase2_priority_ordering(queue, now_et=now_et, stage_label="ai_queue")

    assert [item[0].ticker for item in reordered] == ["AAPL", "TSLA"]
    assert "uw_phase2_priority_boost" not in reordered[1][0].fingerprint


def test_uw_phase2_disabled_restores_prior_behavior(monkeypatch, tmp_path):
    now_et = datetime(2026, 3, 31, 10, 40, tzinfo=UTC)
    _write_prep_snapshot(
        tmp_path,
        prep_date=now_et.date(),
        board=[
            {
                "symbol": "TSLA",
                "uw_trust_tier": "A",
                "session_label": "regular_confirmed",
                "regular_hours_confirmed": True,
                "stale_flow_flag": False,
                "likely_closing_flow": False,
                "multileg_heavy": False,
            }
        ],
    )
    monkeypatch.setattr("engine.scan_cycle._UW_PHASE2_PREP_DIR", tmp_path)
    monkeypatch.setattr("engine.scan_cycle.market_clock.is_market_open", lambda now: True)
    monkeypatch.setattr("engine.scan_cycle.market_clock.minutes_since_open", lambda now: 35)

    queue = [
        (_make_signal("AAPL"), None, None, None),
        (_make_signal("TSLA"), None, None, None),
    ]

    with _temporary_phase2_settings(
        trade_mode="options",
        uw__next_session_ai_budget_priority_enabled=False,
        uw__next_session_rank_influence_enabled=False,
        uw__next_session_enrichment_priority_enabled=False,
    ):
        reordered = _apply_uw_phase2_priority_ordering(queue, now_et=now_et, stage_label="ai_queue")

    assert [item[0].ticker for item in reordered] == ["AAPL", "TSLA"]
    assert "uw_phase2_priority_boost" not in reordered[0][0].fingerprint


def test_uw_phase2_boosts_are_small_and_bounded():
    boost, reason = _resolve_uw_phase2_priority_boost(
        {
            "uw_trust_tier": "A",
            "session_label": "regular_confirmed",
            "regular_hours_confirmed": True,
            "stale_flow_flag": False,
            "likely_closing_flow": False,
            "multileg_heavy": False,
        },
        artifact_date="2026-03-31",
    )

    assert boost == 3.0
    assert boost <= 3.0
    assert reason == "uw_prep_2026-03-31_tier_a_regular_confirmed"
