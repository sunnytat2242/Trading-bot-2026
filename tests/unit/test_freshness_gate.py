"""
Unit tests for engine.scan_cycle._passes_freshness_gate.

The gate is a lightweight event-based filter that blocks Minervini Stage 2/4
candidates where no fresh price event (breakdown / breakout) has occurred within
the last N bars.  Reversal trades bypass the gate at the call site.

Key implementation detail the tests must account for:
  - `prior_low20 = min(lows[-21:-1])` includes bars[-21] through bars[-2].
  - `recent_closes = closes[-max_bars:]` includes bars[-max_bars] through bars[-1].
  - Bars in positions [-max_bars:-1] appear in BOTH windows.
    Consequence: a breakdown bar at bars[-N] for N >= 2 also sets the prior_low20.
    The check `close <= prior_low20` is only True when `close == low` at that bar
    (the bar's close touches its own low, which becomes the prior window floor).
  - bars[-1] is excluded from prior_low20 — a breakdown there is always clean.
  - `prev_close_proxy = closes[-1]` is yesterday's close. `snap["last"]` is today's
    live price. For PUTs: snap_last must not be up > 0.5% vs closes[-1].
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from config.settings import settings
from core.models import Bar, OptionType, Regime, Timeframe
from engine.scan_cycle import (
    _evaluate_core_intraday_structure_override,
    _evaluate_intraday_recovery_breakout,
    _has_intraday_confirmation_for_flow,
    _passes_freshness_gate,
)

ET = ZoneInfo("US/Eastern")

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_bar(
    close: float,
    *,
    low: float | None = None,
    high: float | None = None,
) -> Bar:
    return Bar(
        instrument_id=0,
        ticker="TEST",
        timeframe=Timeframe.D1,
        bar_time=datetime.now(UTC),
        open=close,
        high=high if high is not None else close + 1.0,
        low=low if low is not None else close - 1.0,
        close=close,
        volume=1_000_000,
    )


def _flat_bars(n: int = 60, close: float = 100.0) -> list[Bar]:
    return [_make_bar(close) for _ in range(n)]


def _snap(last: float | None, *, volume: float | int | None = 0) -> dict:
    return {"last": last, "ticker": "TEST", "volume": volume}


def _intraday_bar(
    bar_time: datetime,
    *,
    open: float,
    high: float,
    low: float,
    close: float,
    volume: int,
    vwap: float | None = None,
):
    return SimpleNamespace(
        timestamp=bar_time,
        open=open,
        high=high,
        low=low,
        close=close,
        volume=volume,
        vwap=vwap,
    )


# ---------------------------------------------------------------------------
# PUT tests — stocks (max_bars = 4)
# ---------------------------------------------------------------------------


def test_same_bar_put_breakdown_blocked_without_exceptional_confirmation():
    """
    Same-bar breakdowns are blocked by default to avoid fakeouts.
    Non-mega-cap names may override this only with exceptional volume + distance.
    """
    bars = _flat_bars(60, close=100.0)  # lows = 99.0
    bars[-1] = _make_bar(98.0)  # breakdown: 98.0 <= prior_low20=99.0
    passed, reason, meta = _passes_freshness_gate("ROKU", OptionType.PUT, bars, _snap(last=97.5))
    assert not passed, f"Expected blocked but got: {reason}"
    assert "low_relative_volume_for_time_of_day" in reason
    assert meta["bars_since_event"] == 0
    assert meta["first_bar_exception_used"] is False
    assert meta["break_distance_pct"] > 0.0
    assert meta["is_mega_cap"] is False


def test_same_bar_put_breakdown_records_near_miss(monkeypatch):
    captured: dict = {}

    def _capture(**kwargs):
        captured.update(kwargs)
        return None

    monkeypatch.setattr("engine.scan_cycle.persist_same_bar_bearish_near_miss", _capture)

    bars = _flat_bars(60, close=100.0)
    bars[-1] = _make_bar(98.0)
    passed, reason, meta = _passes_freshness_gate(
        "ROKU",
        OptionType.PUT,
        bars,
        _snap(last=97.5),
        now_et=datetime(2026, 3, 27, 10, 0, tzinfo=ET),
    )

    assert not passed
    assert "low_relative_volume_for_time_of_day" in reason
    assert captured["symbol"] == "ROKU"
    assert captured["reject_stage"] == "freshness_gate"
    assert captured["reject_reason"] == reason
    assert captured["rv_actual"] == meta["volume_ratio"]
    assert captured["break_distance_actual"] == meta["live_break_distance_pct"]


def test_same_bar_put_breakdown_passes_with_exceptional_confirmation():
    bars = _flat_bars(60, close=100.0)
    bars[-1] = _make_bar(98.0)
    passed, reason, meta = _passes_freshness_gate(
        "ROKU",
        OptionType.PUT,
        bars,
        _snap(last=97.5, volume=4_000_000),
    )
    assert passed, reason
    assert meta["bars_since_event"] == 0
    assert meta["first_bar_exception_used"] is True
    assert meta["volume_ratio"] == 4.0


def test_same_bar_put_breakdown_uses_time_adjusted_relative_volume():
    bars = _flat_bars(60, close=100.0)
    bars[-1] = _make_bar(98.0)
    passed, reason, meta = _passes_freshness_gate(
        "ROKU",
        OptionType.PUT,
        bars,
        _snap(last=97.0, volume=400_000),
        now_et=datetime(2026, 3, 27, 10, 0, tzinfo=ET),
    )
    assert passed, reason
    assert meta["expected_volume_now"] < meta["avg_vol_20"]
    assert meta["volume_ratio"] > 1.5
    assert meta["first_bar_exception_used"] is True


def test_same_bar_put_breakdown_blocked_when_time_adjusted_volume_is_still_weak():
    bars = _flat_bars(60, close=100.0)
    bars[-1] = _make_bar(98.0)
    passed, reason, meta = _passes_freshness_gate(
        "ROKU",
        OptionType.PUT,
        bars,
        _snap(last=97.6, volume=150_000),
        now_et=datetime(2026, 3, 27, 10, 0, tzinfo=ET),
    )
    assert not passed
    assert "low_relative_volume_for_time_of_day" in reason
    assert meta["volume_ratio"] < 1.5
    assert meta["first_bar_exception_used"] is False


def test_stale_put_blocked_when_no_recent_breakdown():
    """
    No bar in the last 4 has a close at/below prior_low20 — stale Stage 4 drift.
    All bars at flat 100.0, prior_low20=99.0, recent closes all 100.0 → blocked.
    """
    bars = _flat_bars(60, close=100.0)
    passed, reason, _ = _passes_freshness_gate("ROKU", OptionType.PUT, bars, _snap(last=100.0))
    assert not passed, f"Expected blocked but got: {reason}"
    assert "late_after_breakdown" in reason


def test_stale_put_tier1_rv_shadow_requires_negative_intraday():
    bars = [_make_bar(105.0, low=99.0, high=106.0) for _ in range(60)]
    passed, reason, meta = _passes_freshness_gate(
        "ROKU",
        OptionType.PUT,
        bars,
        _snap(last=104.5, volume=10_000_000),
    )
    assert not passed, reason
    assert meta["rv_bypass_shadow_admit"] is True
    assert meta["rv_bypass_tier"] == "tier1"

    passed, reason, meta = _passes_freshness_gate(
        "ROKU",
        OptionType.PUT,
        bars,
        _snap(last=105.2, volume=10_000_000),
    )
    assert not passed, reason
    assert meta["rv_bypass_shadow_admit"] is False
    assert meta["rv_bypass_tier"] is None


def test_stale_put_records_near_miss_with_continuation_thresholds(monkeypatch):
    captured: dict = {}

    def _capture(**kwargs):
        captured.update(kwargs)
        return None

    monkeypatch.setattr("engine.scan_cycle.persist_same_bar_bearish_near_miss", _capture)

    bars = _flat_bars(60, close=100.0)
    passed, reason, meta = _passes_freshness_gate(
        "ROKU",
        OptionType.PUT,
        bars,
        _snap(last=100.0, volume=100_000),
        now_et=datetime(2026, 3, 27, 10, 0, tzinfo=ET),
    )

    assert not passed
    assert "late_after_breakdown" in reason
    assert "continuation unmet" in reason
    assert captured["symbol"] == "ROKU"
    assert captured["reject_stage"] == "freshness_gate"
    assert captured["reject_reason"] == reason
    assert captured["rv_actual"] == meta["volume_ratio"]
    assert captured["rv_threshold"] == 1.2
    assert captured["break_distance_actual"] == meta["live_break_distance_pct"]
    assert captured["break_distance_threshold"] == 0.005  # chg-007 lowered from 0.0075


def test_fresh_put_breakdown_3_bars_ago_passes():
    """
    Breakdown at bars[-3] (within 4-bar stock window).

    bars[-3] is in lows[-21:-1], so prior_low20 is dragged down to that bar's low.
    By setting close=low=198.0, the check close <= prior_low20 holds exactly.
    snap_last (199.0) vs closes[-1] (200.0) = -0.5% → intraday check does not block.
    """
    bars = _flat_bars(60, close=200.0)  # lows = 199.0
    bars[-3] = _make_bar(198.0, low=198.0)  # close == low → sets prior_low20=198.0
    # closes[-4:] = [200, 198, 200, 200]; 198 <= 198 → breakdown ✓
    # snap_last=199 vs closes[-1]=200: -0.5% → OK
    passed, reason, _ = _passes_freshness_gate("AAPL", OptionType.PUT, bars, _snap(last=199.0))
    assert passed, reason


def test_put_breakdown_5_bars_ago_blocked():
    """
    Breakdown at bars[-5] is outside the 4-bar window — blocked.
    bars[-5] is in prior_low20 window, dragging it to 198.0.
    recent_closes[-4:] are all 200.0 → none <= 198.0 → blocked.
    """
    bars = _flat_bars(60, close=200.0)
    bars[-5] = _make_bar(198.0, low=198.0)  # sets prior_low20=198.0
    # closes[-4:] = [200, 200, 200, 200]; none <= 198 → blocked ✓
    passed, reason, _ = _passes_freshness_gate("ROKU", OptionType.PUT, bars, _snap(last=200.0))
    assert not passed, f"Expected blocked but got: {reason}"
    assert "late_after_breakdown" in reason


def test_put_breakdown_5_bars_ago_passes_in_high_vol_chop():
    bars = _flat_bars(60, close=200.0)
    bars[-5] = _make_bar(198.0, low=198.0)
    passed, reason, meta = _passes_freshness_gate(
        "ROKU",
        OptionType.PUT,
        bars,
        _snap(last=199.5),
        market_regime=Regime.HIGH_VOL,
        session_regime_label="chop",
    )
    assert passed, reason
    assert "6-bar window" in reason
    assert meta["high_vol_chop_window_widened"] is True


def test_stale_put_passes_with_strong_live_continuation():
    bars = _flat_bars(60, close=100.0)
    passed, reason, meta = _passes_freshness_gate(
        "ROKU",
        OptionType.PUT,
        bars,
        _snap(last=97.9, volume=1_300_000),
    )
    assert passed, reason
    assert "continuation" in reason
    assert meta["put_continuation_exception_used"] is True
    assert meta["live_break_distance_pct"] >= 0.01
    assert meta["volume_ratio"] >= 1.2


def test_stale_put_passes_at_relaxed_continuation_thresholds():
    bars = _flat_bars(60, close=100.0)
    passed, reason, meta = _passes_freshness_gate(
        "ROKU",
        OptionType.PUT,
        bars,
        _snap(last=98.2, volume=1_200_000),
    )
    assert passed, reason
    assert "continuation" in reason
    assert meta["put_continuation_exception_used"] is True
    assert 0.0075 <= meta["live_break_distance_pct"] < 0.01


def test_stale_put_passes_with_grinding_continuation_in_high_vol_chop():
    bars = _flat_bars(60, close=100.0)
    bars[-10] = _make_bar(94.0, low=94.0)
    bars[-5] = _make_bar(99.0)
    bars[-4] = _make_bar(98.2)
    bars[-3] = _make_bar(97.1)
    bars[-2] = _make_bar(96.1)
    bars[-1] = _make_bar(95.0)
    passed, reason, meta = _passes_freshness_gate(
        "ROKU",
        OptionType.PUT,
        bars,
        _snap(last=94.6, volume=1_100_000),
        now_et=datetime(2026, 4, 1, 11, 0, tzinfo=ET),
        market_regime=Regime.HIGH_VOL,
        session_regime_label="chop",
    )
    assert passed, reason
    assert "grinding continuation" in reason
    assert meta["put_grinding_continuation_exception_used"] is True
    assert meta["grinding_put_cumulative_move_pct"] <= -0.03
    assert meta["grinding_put_last_bar_move_pct"] <= -0.006


def test_put_blocked_when_stock_up_intraday():
    """
    PUT with a fresh prior-bar breakdown is blocked when the stock is up >0.5% intraday.
    """
    bars = _flat_bars(60, close=100.0)
    bars[-2] = _make_bar(98.0, low=98.0)
    # 101.0 / 100.0 - 1 = +1.0% > 0.5% → blocked by intraday check
    passed, reason, _ = _passes_freshness_gate("ROKU", OptionType.PUT, bars, _snap(last=101.0))
    assert not passed, f"Expected blocked but got: {reason}"
    assert "intraday" in reason


def test_put_passes_when_stock_flat_intraday():
    """Fresh breakdown passes when intraday change is within the ±0.5% band."""
    bars = _flat_bars(60, close=100.0)
    bars[-2] = _make_bar(98.0, low=98.0)
    # 100.3 / 100.0 - 1 = +0.3% → within threshold → passes
    passed, reason, _ = _passes_freshness_gate("ROKU", OptionType.PUT, bars, _snap(last=100.3))
    assert passed, reason


def test_put_passes_when_stock_down_intraday():
    """Fresh breakdown passes when stock is down on the day — thesis confirmed."""
    bars = _flat_bars(60, close=100.0)
    bars[-2] = _make_bar(98.0, low=98.0)
    # 99.5 / 100.0 - 1 = -0.5% → down today → passes
    passed, reason, _ = _passes_freshness_gate("ROKU", OptionType.PUT, bars, _snap(last=99.5))
    assert passed, reason


# ---------------------------------------------------------------------------
# CALL tests — stocks (max_bars = 4)
# ---------------------------------------------------------------------------


def test_same_bar_call_breakout_blocked_without_exceptional_confirmation():
    """
    Same-bar breakouts are blocked by default unless confirmation is exceptional.
    """
    bars = _flat_bars(60, close=100.0)  # highs = 101.0
    bars[-1] = _make_bar(103.0, high=104.0)  # breakout: 103.0 >= prior_high20=101.0
    passed, reason, meta = _passes_freshness_gate("ROKU", OptionType.CALL, bars, _snap(last=103.5))
    assert not passed, f"Expected blocked but got: {reason}"
    assert "first-bar block" in reason
    assert "relaxed needs break>=" in reason
    assert meta["bars_since_event"] == 0
    assert meta["first_bar_exception_used"] is False


def test_same_bar_call_breakout_passes_with_exceptional_confirmation():
    bars = _flat_bars(60, close=100.0)
    bars[-1] = _make_bar(103.0, high=104.0)
    passed, reason, meta = _passes_freshness_gate(
        "ROKU",
        OptionType.CALL,
        bars,
        _snap(last=103.5, volume=4_000_000),
    )
    assert passed, reason
    assert meta["bars_since_event"] == 0
    assert meta["first_bar_exception_used"] is True


def test_same_bar_call_breakout_passes_with_strong_break_and_relaxed_volume():
    bars = _flat_bars(60, close=100.0)
    bars[-1] = _make_bar(103.0, high=104.0)
    passed, reason, meta = _passes_freshness_gate(
        "ROKU",
        OptionType.CALL,
        bars,
        _snap(last=103.5, volume=1_100_000),
    )
    assert passed, reason
    assert "strong-break exception" in reason
    assert meta["first_bar_exception_used"] is True
    assert meta["call_first_bar_relaxed_exception_used"] is True


def test_same_bar_call_breakout_passes_with_extreme_break_and_low_relaxed_volume():
    bars = _flat_bars(60, close=100.0)
    bars[-1] = _make_bar(102.95, high=103.5)
    passed, reason, meta = _passes_freshness_gate(
        "ROKU",
        OptionType.CALL,
        bars,
        _snap(last=103.1, volume=400_000),
    )
    assert passed, reason
    assert "strong-break exception" in reason
    assert "break=" in reason
    assert "rv=" in reason
    assert meta["call_first_bar_relaxed_exception_used"] is True


def test_same_bar_call_gap_extension_is_not_labeled_fresh_breakout():
    bars = _flat_bars(60, close=100.0)
    bars[-1] = Bar(
        instrument_id=0,
        ticker="TEST",
        timeframe=Timeframe.D1,
        bar_time=datetime.now(UTC),
        open=105.0,
        high=106.0,
        low=104.5,
        close=105.2,
        volume=4_000_000,
    )
    passed, reason, meta = _passes_freshness_gate(
        "ROKU",
        OptionType.CALL,
        bars,
        _snap(last=105.3, volume=4_000_000),
    )
    assert passed, reason
    assert meta["bars_since_event"] == 0
    assert meta["entry_lane"] == "gap_extension"
    assert meta["gap_extension_classified"] is True
    assert meta["open_gap_extension_pct"] >= settings.freshness_gate.call_gap_up_open_extension_min
    assert "gap-up extension" in reason


def test_same_bar_call_breakout_still_blocked_when_break_not_extreme_enough():
    bars = _flat_bars(60, close=100.0)
    bars[-1] = _make_bar(102.8, high=103.2)
    passed, reason, meta = _passes_freshness_gate(
        "ROKU",
        OptionType.CALL,
        bars,
        _snap(last=102.9, volume=1_000_000),
    )
    assert not passed, reason
    assert "first-bar block" in reason
    assert meta["call_first_bar_relaxed_exception_used"] is False


def test_stale_call_blocked():
    """No breakout above 20-day high in last 4 bars — blocked."""
    bars = _flat_bars(60, close=100.0)  # highs = 101.0
    # recent closes all 100.0 < prior_high20=101.0 → blocked
    passed, reason, _ = _passes_freshness_gate("ROKU", OptionType.CALL, bars, _snap(last=100.5))
    assert not passed, f"Expected blocked but got: {reason}"
    assert "late_after_breakout" in reason


def test_stale_call_extreme_rv_is_shadow_admit_not_live_entry():
    bars = [_make_bar(95.0, low=94.0, high=101.0) for _ in range(60)]
    passed, reason, meta = _passes_freshness_gate(
        "ROKU",
        OptionType.CALL,
        bars,
        _snap(last=95.0, volume=30_000_000),
    )
    assert not passed, reason
    assert "late_after_breakout" in reason
    assert meta["rv_bypass_shadow_admit"] is True
    assert meta["rv_bypass_tier"] == "tier2"
    assert meta["entry_lane"] == "fresh_breakout"


def test_stale_call_tier1_rv_shadow_requires_positive_intraday():
    bars = [_make_bar(95.0, low=94.0, high=101.0) for _ in range(60)]
    passed, reason, meta = _passes_freshness_gate(
        "ROKU",
        OptionType.CALL,
        bars,
        _snap(last=95.5, volume=10_000_000),
    )
    assert not passed, reason
    assert meta["rv_bypass_shadow_admit"] is True
    assert meta["rv_bypass_tier"] == "tier1"

    passed, reason, meta = _passes_freshness_gate(
        "ROKU",
        OptionType.CALL,
        bars,
        _snap(last=94.9, volume=10_000_000),
    )
    assert not passed, reason
    assert meta["rv_bypass_shadow_admit"] is False
    assert meta["rv_bypass_tier"] is None


def test_stale_call_deep_negative_break_distance_is_recovery_reroute():
    # Threshold is late_continuation_min_live_break_distance_pct=-0.10, so
    # use a spot well below -10% from prior_high20=101 to trigger the reroute.
    # bars[].close=88.0, snap last=87.5; live_break uses max(snap_last,
    # closes[-1]) = max(87.5, 88.0) = 88.0 → (88-101)/101 ≈ -12.87% < -10% cap.
    bars = [_make_bar(88.0, low=87.0, high=101.0) for _ in range(60)]
    passed, reason, meta = _passes_freshness_gate(
        "ROKU",
        OptionType.CALL,
        bars,
        _snap(last=87.5, volume=30_000_000),
    )
    assert not passed, reason
    assert "late_breakout_recovery_reroute" in reason
    assert meta["break_distance_sanity_reject"] is True
    assert meta["entry_lane"] == "recovery_reroute"


def test_call_breakout_5_bars_ago_passes_in_high_vol_chop():
    bars = _flat_bars(60, close=200.0)
    bars[-5] = _make_bar(202.0, high=202.0)
    passed, reason, meta = _passes_freshness_gate(
        "ROKU",
        OptionType.CALL,
        bars,
        _snap(last=201.0),
        market_regime=Regime.HIGH_VOL,
        session_regime_label="chop",
    )
    assert passed, reason
    assert "6-bar window" in reason
    assert meta["high_vol_chop_window_widened"] is True


def test_stale_call_captures_live_break_distance_for_flow_override():
    bars = _flat_bars(60, close=100.0)  # highs = 101.0
    passed, reason, meta = _passes_freshness_gate("ROKU", OptionType.CALL, bars, _snap(last=102.5))
    assert not passed, f"Expected blocked but got: {reason}"
    assert "late_after_breakout" in reason
    assert "continuation unmet" in reason
    assert meta["break_distance_pct"] < 0.0
    assert meta["live_break_distance_pct"] > 0.0
    assert _has_intraday_confirmation_for_flow(option_type=OptionType.CALL, freshness_meta=meta)


def test_stale_call_continuation_passes_with_looser_thresholds():
    # chg-010/011 lowered break_distance_min (0.0075→0.005) and intraday_min (0.005→0.002).
    # snap_last=101.8: live_break=(101.8-101.0)/101.0≈+0.79%>0.5%, intraday=(101.8-100)/100=+1.8%>0.2%
    # volume_ratio=1.2 (snap 1.2M vs avg 1M, full-day fraction when now_et=None)
    # All three continuation conditions now pass → exception fires.
    bars = _flat_bars(60, close=100.0)
    passed, reason, meta = _passes_freshness_gate(
        "ROKU",
        OptionType.CALL,
        bars,
        _snap(last=101.8, volume=1_200_000),
    )
    assert passed, f"Expected continuation exception to pass but got: {reason}"
    assert meta["call_continuation_exception_used"] is True
    assert meta["entry_lane"] == "call_continuation"


def test_stale_call_passes_when_macro_momentum_thesis_is_still_strong(monkeypatch):
    monkeypatch.setattr(settings.macro_momentum, "enabled", True)

    bars = _flat_bars(60, close=100.0)
    bars[-10] = _make_bar(110.0, high=110.0, low=109.0)
    for idx in range(-9, 0):
        bars[idx] = _make_bar(104.0, high=104.5, low=103.5)

    passed, reason, meta = _passes_freshness_gate(
        "TSLA",
        OptionType.CALL,
        bars,
        _snap(last=107.0, volume=1_500_000),
        near_miss_context={"thesis_source": "macro_momentum"},
    )

    assert passed, reason
    assert "macro momentum CALL continuation confirmed" in reason
    assert meta["entry_lane"] == "macro_momentum_continuation"
    assert meta["macro_momentum_continuation_exception_used"] is True
    assert meta["price_vs_sma20_pct"] > 0.0


def test_stale_call_records_uw_primary_context_in_near_miss(monkeypatch):
    captured: dict = {}

    def _capture(**kwargs):
        captured.update(kwargs)
        return None

    monkeypatch.setattr("engine.scan_cycle.persist_stale_call_near_miss", _capture)

    bars = _flat_bars(60, close=100.0)
    passed, reason, _meta = _passes_freshness_gate(
        "ROKU",
        OptionType.CALL,
        bars,
        _snap(last=102.5),
        now_et=datetime(2026, 3, 27, 10, 0, tzinfo=ET),
        near_miss_context={
            "flow_primary_detected": True,
            "flow_primary_direction": "bullish",
            "flow_primary_confidence": 0.82,
            "flow_primary_reason_code": "flow_override_minervini",
            "avg_dollar_volume_20": 125_000_000.0,
            "liquid_adv_threshold": 50_000_000.0,
            "liquid_underlying": True,
        },
    )

    assert not passed
    assert "late_after_breakout" in reason
    assert captured["flow_primary_detected"] is True
    assert captured["flow_primary_direction"] == "bullish"
    assert captured["flow_primary_confidence"] == pytest.approx(0.82)
    assert captured["flow_primary_reason_code"] == "flow_override_minervini"
    assert captured["liquid_underlying"] is True


def test_stale_call_defers_near_miss_persistence_when_requested(monkeypatch):
    captured: dict = {}

    def _capture(**kwargs):
        captured.update(kwargs)
        return None

    monkeypatch.setattr("engine.scan_cycle.persist_stale_call_near_miss", _capture)

    bars = _flat_bars(60, close=100.0)
    passed, reason, meta = _passes_freshness_gate(
        "ROKU",
        OptionType.CALL,
        bars,
        _snap(last=102.5),
        now_et=datetime(2026, 3, 27, 10, 0, tzinfo=ET),
        near_miss_context={
            "defer_near_miss_persistence": True,
            "flow_primary_detected": True,
            "flow_primary_direction": "bullish",
            "flow_primary_confidence": 0.82,
            "flow_primary_reason_code": "flow_override_minervini",
        },
    )

    assert not passed
    assert "late_after_breakout" in reason
    assert captured == {}
    assert meta["pending_near_miss"]["symbol"] == "ROKU"
    assert meta["pending_near_miss"]["flow_primary_direction"] == "bullish"
    assert meta["pending_near_miss"]["side"] == "CALL"


def test_fresh_call_breakout_3_bars_ago_passes():
    """
    Breakout at bars[-3] within the 4-bar stock window.
    bars[-3] is in prior_high20 window; close=high=102.0 so close >= prior_high20 exactly.
    """
    bars = _flat_bars(60, close=100.0)  # highs = 101.0
    bars[-3] = _make_bar(102.0, high=102.0)  # close == high → sets prior_high20=102.0
    # closes[-4:] = [100, 102, 100, 100]; 102 >= 102 → breakout ✓
    # snap_last=101 vs closes[-1]=100: +1.0% → OK (not down enough to block CALL)
    passed, reason, _ = _passes_freshness_gate("ROKU", OptionType.CALL, bars, _snap(last=101.0))
    assert passed, reason


def test_call_breakout_5_bars_ago_blocked():
    """Breakout 5 bars ago → outside 4-bar window → blocked."""
    bars = _flat_bars(60, close=100.0)
    bars[-5] = _make_bar(102.0, high=102.0)  # sets prior_high20=102.0
    # closes[-4:] = [100, 100, 100, 100]; none >= 102 → blocked
    passed, reason, _ = _passes_freshness_gate("ROKU", OptionType.CALL, bars, _snap(last=100.0))
    assert not passed, f"Expected blocked but got: {reason}"
    assert "late_after_breakout" in reason


def test_call_blocked_when_stock_down_intraday():
    """CALL with fresh breakout blocked when stock is down >0.5% intraday."""
    bars = _flat_bars(60, close=100.0)
    bars[-2] = _make_bar(102.0, high=102.0)
    # 99.0 / 100.0 - 1 = -1.0% < -0.5% → blocked
    passed, reason, _ = _passes_freshness_gate("ROKU", OptionType.CALL, bars, _snap(last=99.0))
    assert not passed, f"Expected blocked but got: {reason}"
    assert "intraday" in reason


# ---------------------------------------------------------------------------
# High-RV bypass tests (chg-012)
# ---------------------------------------------------------------------------


def test_stale_call_rv_bypass_passes_with_extreme_flow():
    """High RV passes when price is at/above the 20-day high (chg-2026-04-30)."""
    # bars[-21:-1] highs = 101.0 → prior_high20 = 101.0.
    # New thresholds (chg-2026-04-30): require live_break >= 0% AND intraday >= +0.3%.
    # Use last=101.5: intraday=(101.5-100.0)/100.0=+1.5%, live_break=(101.5-101.0)/101.0≈+0.5%.
    bars = _flat_bars(60, close=100.0)
    passed, reason, meta = _passes_freshness_gate(
        "MRVL",
        OptionType.CALL,
        bars,
        _snap(last=101.5, volume=50_000_000),
        now_et=datetime(2026, 4, 24, 10, 30, tzinfo=ET),
    )
    assert passed, f"Expected rv bypass to pass but got: {reason}"
    assert meta["call_continuation_rv_bypass_used"] is True
    assert meta["call_continuation_exception_used"] is True
    assert meta["entry_lane"] == "call_continuation_rv_bypass"


def test_stale_call_rv_bypass_blocks_wmt_like_no_flow_chop_below_trigger():
    """High RV alone must not admit a stale no-flow continuation in chop."""
    bars = _flat_bars(60, close=100.0)
    bars[-50] = _make_bar(102.0, high=103.0)  # stale event: 49 bars back

    passed, reason, meta = _passes_freshness_gate(
        "WMT",
        OptionType.CALL,
        bars,
        _snap(last=100.0, volume=50_000_000),
        now_et=datetime(2026, 4, 27, 13, 49, tzinfo=ET),
        session_regime_label="chop",
        near_miss_context={"flow_primary_detected": False},
    )

    assert not passed
    assert "late_after_breakout" in reason
    assert "rv_bypass_blocked_chop_no_flow_below_trigger" in reason
    assert meta["call_continuation_rv_bypass_used"] is False
    assert meta["call_continuation_rv_bypass_blocked"] is True
    assert meta["bars_since_event"] == 49


def test_stale_call_rv_bypass_blocks_below_trigger_even_with_flow():
    """chg-2026-04-30: even with flow, below-trigger is blocked (break_distance >= 0% required)."""
    bars = _flat_bars(60, close=100.0)
    bars[-50] = _make_bar(102.0, high=103.0)

    # last=100.5: intraday=+0.5% (passes new 0.3% gate); live_break=(100.5-101)/101≈-0.5%
    # (fails new 0% gate). Isolates that flow alone cannot rescue below-trigger.
    passed, reason, meta = _passes_freshness_gate(
        "MRVL",
        OptionType.CALL,
        bars,
        _snap(last=100.5, volume=50_000_000),
        now_et=datetime(2026, 4, 27, 13, 49, tzinfo=ET),
        session_regime_label="chop",
        near_miss_context={"flow_primary_detected": True},
    )

    # New thresholds: break_distance must be >= 0%. Flow no longer rescues below trigger.
    assert not passed, reason
    assert "late_after_breakout" in reason
    assert meta["call_continuation_rv_bypass_used"] is False


def test_stale_call_rv_bypass_blocked_when_stock_too_far_below_high():
    """chg-012: rv>=5x but break_distance < -5% → AXTI-class misclassification blocked."""
    # prior_high20 = 101.0; snap last=95.0 → live_break=(95-101)/101 ≈ -5.94% < -5%
    bars = _flat_bars(60, close=100.0)
    passed, reason, meta = _passes_freshness_gate(
        "AXTI",
        OptionType.CALL,
        bars,
        _snap(last=95.0, volume=50_000_000),
        now_et=datetime(2026, 4, 24, 10, 30, tzinfo=ET),
    )
    assert not passed
    assert "late_after_breakout" in reason
    assert meta["call_continuation_rv_bypass_used"] is False


def test_stale_call_rv_bypass_blocked_when_intraday_negative():
    """chg-012: rv>=5x but intraday < 0 → bypass not triggered (momentum fade protection)."""
    # snap last=98.5: intraday=(98.5-100.0)/100.0=-1.5% < 0 → blocked
    bars = _flat_bars(60, close=100.0)
    passed, reason, meta = _passes_freshness_gate(
        "MRVL",
        OptionType.CALL,
        bars,
        _snap(last=98.5, volume=50_000_000),
        now_et=datetime(2026, 4, 24, 10, 30, tzinfo=ET),
    )
    assert not passed
    assert "late_after_breakout" in reason
    assert meta["call_continuation_rv_bypass_used"] is False


def test_stale_call_rv_bypass_blocked_when_rv_too_low():
    """chg-012: rv < 5x → standard continuation rules apply, no bypass."""
    # Small snap volume so rv < 5.0; live price flat-positive but no bypass
    bars = _flat_bars(60, close=100.0)
    passed, reason, meta = _passes_freshness_gate(
        "ROKU",
        OptionType.CALL,
        bars,
        _snap(last=100.5, volume=1_200_000),
        now_et=datetime(2026, 4, 24, 10, 30, tzinfo=ET),
    )
    assert not passed
    assert "late_after_breakout" in reason
    assert meta["call_continuation_rv_bypass_used"] is False


# ---------------------------------------------------------------------------
# Index ETF tests — stricter 2-bar threshold
# ---------------------------------------------------------------------------


def test_etf_put_same_bar_blocked_without_exceptional_confirmation():
    """SPY PUT on the first breakdown bar is blocked unless confirmation is exceptional."""
    bars = _flat_bars(60, close=500.0)
    bars[-1] = _make_bar(498.0)  # 498.0 <= prior_low20=499.0
    passed, reason, meta = _passes_freshness_gate("SPY", OptionType.PUT, bars, _snap(last=497.5))
    assert not passed
    assert "first_bar_breakdown_lacks_confirmation" in reason
    assert meta["is_index_etf"] is True


def test_etf_put_breakdown_2_bars_ago_passes():
    """SPY PUT: breakdown exactly 2 bars ago is at the ETF limit — passes."""
    bars = _flat_bars(60, close=500.0)  # lows = 499.0
    bars[-2] = _make_bar(498.0, low=498.0)  # close=low=498.0 → prior_low20=498.0
    # closes[-2:] = [498, 500]; 498 <= 498 → breakdown ✓
    # snap_last=499 vs closes[-1]=500: -0.2% → OK
    passed, reason, _ = _passes_freshness_gate("SPY", OptionType.PUT, bars, _snap(last=499.0))
    assert passed, reason
    assert "index ETF" in reason


def test_etf_put_breakdown_3_bars_ago_passes():
    """SPY PUT: breakdown 3 bars ago → within 3-bar ETF threshold (chg-009) → passes."""
    bars = _flat_bars(60, close=500.0)
    bars[-3] = _make_bar(498.0, low=498.0)  # sets prior_low20=498.0
    # closes[-3:] includes the 498.0 close → within 3-bar window
    passed, reason, _ = _passes_freshness_gate("SPY", OptionType.PUT, bars, _snap(last=499.0))
    assert passed, f"Expected to pass with 3-bar ETF window but got: {reason}"
    assert "index ETF" in reason


def test_etf_put_breakdown_4_bars_ago_blocked():
    """SPY PUT: breakdown 4 bars ago → outside 3-bar ETF threshold (chg-009) → blocked."""
    bars = _flat_bars(60, close=500.0)
    bars[-4] = _make_bar(498.0, low=498.0)  # sets prior_low20=498.0
    # closes[-3:] = [500, 500, 500]; none <= 498 → blocked
    passed, reason, _ = _passes_freshness_gate("SPY", OptionType.PUT, bars, _snap(last=500.0))
    assert not passed, f"Expected blocked but got: {reason}"
    assert "late_after_breakdown" in reason
    assert "index ETF" in reason


def test_qqq_uses_3bar_etf_threshold():
    """QQQ breakdown 3 bars ago passes under the 3-bar ETF window (chg-009)."""
    bars = _flat_bars(60, close=450.0)
    bars[-3] = _make_bar(448.0, low=448.0)
    passed, reason, _ = _passes_freshness_gate("QQQ", OptionType.PUT, bars, _snap(last=449.0))
    assert passed, f"Expected to pass under 3-bar ETF window but got: {reason}"
    assert "index ETF" in reason


def test_mega_cap_same_bar_put_blocked_even_with_exceptional_confirmation():
    bars = _flat_bars(60, close=100.0)
    bars[-1] = _make_bar(98.0)
    passed, reason, meta = _passes_freshness_gate(
        "AAPL",
        OptionType.PUT,
        bars,
        _snap(last=97.5, volume=4_000_000),
    )
    assert not passed
    assert "mega-cap follow-through required" in reason
    assert meta["is_mega_cap"] is True
    assert meta["bars_since_event"] == 0
    assert meta["mega_cap_same_bar_override_used"] is False


def test_mega_cap_same_bar_put_passes_with_strong_override():
    bars = _flat_bars(60, close=100.0)
    bars[-1] = _make_bar(97.0)
    passed, reason, meta = _passes_freshness_gate(
        "META",
        OptionType.PUT,
        bars,
        _snap(last=96.8, volume=2_000_000),
    )
    assert passed, reason
    assert meta["is_mega_cap"] is True
    assert meta["bars_since_event"] == 0
    assert meta["mega_cap_same_bar_override_used"] is True
    assert meta["first_bar_exception_used"] is True


def test_non_mega_cap_same_bar_put_still_uses_standard_confirmation():
    bars = _flat_bars(60, close=100.0)
    bars[-1] = _make_bar(97.5)
    passed, reason, meta = _passes_freshness_gate(
        "ROKU",
        OptionType.PUT,
        bars,
        _snap(last=97.5, volume=1_600_000),
    )
    assert passed, reason
    assert meta["is_mega_cap"] is False
    assert meta["first_bar_exception_used"] is True


def test_mega_cap_same_bar_call_still_blocked():
    bars = _flat_bars(60, close=100.0)
    bars[-1] = _make_bar(103.0, high=104.0)
    passed, reason, meta = _passes_freshness_gate(
        "AAPL",
        OptionType.CALL,
        bars,
        _snap(last=101.5, volume=1_000_000),
    )
    assert not passed
    assert "mega-cap follow-through required" in reason
    assert meta["is_mega_cap"] is True
    assert meta["mega_cap_same_bar_override_used"] is False


def test_stale_put_passes_when_macro_momentum_thesis_is_still_strong(monkeypatch):
    monkeypatch.setattr(settings.macro_momentum, "enabled", True)

    bars = _flat_bars(60, close=100.0)
    bars[-10] = _make_bar(90.0, high=91.0, low=90.0)
    for idx in range(-9, 0):
        bars[idx] = _make_bar(96.0, high=96.5, low=95.5)

    passed, reason, meta = _passes_freshness_gate(
        "NVDA",
        OptionType.PUT,
        bars,
        _snap(last=94.0, volume=1_500_000),
        near_miss_context={"thesis_source": "macro_momentum"},
    )

    assert passed, reason
    assert "macro momentum PUT continuation confirmed" in reason
    assert meta["entry_lane"] == "macro_momentum_continuation"
    assert meta["macro_momentum_continuation_exception_used"] is True
    assert meta["price_vs_sma20_pct"] < 0.0


def test_mega_cap_same_bar_call_passes_with_strong_override():
    bars = _flat_bars(60, close=100.0)
    bars[-1] = _make_bar(103.0, high=104.0)
    passed, reason, meta = _passes_freshness_gate(
        "AAPL",
        OptionType.CALL,
        bars,
        _snap(last=103.5, volume=2_000_000),
    )
    assert passed, reason
    assert meta["is_mega_cap"] is True
    assert meta["bars_since_event"] == 0
    assert meta["mega_cap_same_bar_override_used"] is True
    assert meta["first_bar_exception_used"] is True


def test_etf_stale_call_uses_live_break_distance_for_intraday_confirmation():
    bars = _flat_bars(60, close=500.0)  # highs = 501.0
    passed, reason, meta = _passes_freshness_gate("SPY", OptionType.CALL, bars, _snap(last=503.5))
    assert not passed
    assert "late_after_breakout" in reason
    assert "index ETF" in reason
    assert meta["live_break_distance_pct"] > 0.0
    assert _has_intraday_confirmation_for_flow(option_type=OptionType.CALL, freshness_meta=meta)


def test_non_etf_breakdown_3_bars_ago_passes():
    """Non-index ETFs/stocks can still pass within the standard 4-bar window."""
    bars = _flat_bars(60, close=200.0)
    bars[-3] = _make_bar(198.0, low=198.0)
    # snap_last=199 vs closes[-1]=200: -0.5% → OK
    passed, reason, _ = _passes_freshness_gate("UBER", OptionType.PUT, bars, _snap(last=199.0))
    assert passed, reason
    assert "stock" in reason


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


def test_insufficient_bars_fails_open():
    """Gate skips (passes) when bar history is too short to compute threshold."""
    bars = _flat_bars(10, close=100.0)
    passed, reason, _ = _passes_freshness_gate("AAPL", OptionType.PUT, bars, _snap(last=95.0))
    assert passed
    assert "skipped" in reason


def test_missing_snap_last_skips_intraday_check():
    """
    When snap["last"] is None, intraday check is skipped.
    A fresh breakdown should still pass.
    """
    bars = _flat_bars(60, close=100.0)
    bars[-2] = _make_bar(98.0, low=98.0)
    passed, reason, _ = _passes_freshness_gate("ROKU", OptionType.PUT, bars, _snap(None))
    assert passed, reason


@pytest.mark.asyncio
async def test_intraday_recovery_breakout_confirms_prior_day_high_vwap_reclaim(monkeypatch):
    bars = _flat_bars(60, close=100.0)
    bars[-1] = _make_bar(100.0, high=103.0, low=99.0)
    now_et = datetime(2026, 4, 1, 10, 5, tzinfo=ET)
    intraday_bars = [
        _intraday_bar(
            datetime(2026, 4, 1, 13, 45, tzinfo=UTC),
            open=101.0,
            high=102.0,
            low=100.8,
            close=101.6,
            volume=1000,
        ),
        _intraday_bar(
            datetime(2026, 4, 1, 13, 50, tzinfo=UTC),
            open=101.7,
            high=102.5,
            low=101.6,
            close=102.2,
            volume=1100,
        ),
        _intraday_bar(
            datetime(2026, 4, 1, 13, 55, tzinfo=UTC),
            open=102.2,
            high=102.9,
            low=102.0,
            close=102.6,
            volume=1200,
        ),
        _intraday_bar(
            datetime(2026, 4, 1, 14, 0, tzinfo=UTC),
            open=102.7,
            high=104.2,
            low=102.6,
            close=104.0,
            volume=1500,
        ),
    ]

    async def _mock_get_bars(*args, **kwargs):
        return intraday_bars

    monkeypatch.setattr("engine.scan_cycle.execution_broker.get_bars", _mock_get_bars)

    passed, reason, meta = await _evaluate_intraday_recovery_breakout(
        ticker="TSLA",
        option_type=OptionType.CALL,
        bars=bars,
        snap={"last": 104.1, "vwap": 103.2},
        now_et=now_et,
        cache={},
    )

    assert passed, reason
    assert meta["recovery_breakout_confirmed"] is True
    assert meta["recovery_breakout_reason"] == "prior_day_high_vwap_reclaim"
    assert meta["recovery_breakout_prior_day_level"] == pytest.approx(103.0)
    assert meta["recovery_breakout_bar_volume_ratio"] == pytest.approx(1500 / 1100)


@pytest.mark.asyncio
async def test_intraday_recovery_breakout_rejects_weak_latest_bar(monkeypatch):
    bars = _flat_bars(60, close=100.0)
    bars[-1] = _make_bar(100.0, high=103.0, low=99.0)
    now_et = datetime(2026, 4, 1, 10, 5, tzinfo=ET)
    intraday_bars = [
        _intraday_bar(
            datetime(2026, 4, 1, 13, 45, tzinfo=UTC),
            open=101.0,
            high=102.0,
            low=100.8,
            close=101.6,
            volume=1000,
        ),
        _intraday_bar(
            datetime(2026, 4, 1, 13, 50, tzinfo=UTC),
            open=101.7,
            high=102.5,
            low=101.6,
            close=102.2,
            volume=1100,
        ),
        _intraday_bar(
            datetime(2026, 4, 1, 13, 55, tzinfo=UTC),
            open=102.2,
            high=102.9,
            low=102.0,
            close=102.6,
            volume=1200,
        ),
        _intraday_bar(
            datetime(2026, 4, 1, 14, 0, tzinfo=UTC),
            open=103.9,
            high=104.2,
            low=103.0,
            close=103.2,
            volume=1400,
        ),
    ]

    async def _mock_get_bars(*args, **kwargs):
        return intraday_bars

    monkeypatch.setattr("engine.scan_cycle.execution_broker.get_bars", _mock_get_bars)

    passed, reason, meta = await _evaluate_intraday_recovery_breakout(
        ticker="TSLA",
        option_type=OptionType.CALL,
        bars=bars,
        snap={"last": 103.4, "vwap": 103.1},
        now_et=now_et,
        cache={},
    )

    assert not passed
    assert "closed too weak" in reason or "closed red" in reason
    assert meta["recovery_breakout_confirmed"] is False


@pytest.mark.asyncio
async def test_intraday_recovery_breakout_uses_session_vwap_when_snapshot_missing(monkeypatch):
    bars = _flat_bars(60, close=100.0)
    bars[-1] = _make_bar(100.0, high=103.0, low=99.0)
    now_et = datetime(2026, 4, 1, 10, 5, tzinfo=ET)
    intraday_bars = [
        _intraday_bar(
            datetime(2026, 4, 1, 13, 45, tzinfo=UTC),
            open=101.0,
            high=102.0,
            low=100.8,
            close=101.6,
            volume=1000,
            vwap=101.2,
        ),
        _intraday_bar(
            datetime(2026, 4, 1, 13, 50, tzinfo=UTC),
            open=101.7,
            high=102.5,
            low=101.6,
            close=102.2,
            volume=1100,
            vwap=101.8,
        ),
        _intraday_bar(
            datetime(2026, 4, 1, 13, 55, tzinfo=UTC),
            open=102.2,
            high=102.9,
            low=102.0,
            close=102.6,
            volume=1200,
            vwap=102.3,
        ),
        _intraday_bar(
            datetime(2026, 4, 1, 14, 0, tzinfo=UTC),
            open=102.7,
            high=104.2,
            low=102.6,
            close=104.0,
            volume=1500,
            vwap=103.1,
        ),
    ]

    async def _mock_get_bars(*args, **kwargs):
        return intraday_bars

    monkeypatch.setattr("engine.scan_cycle.execution_broker.get_bars", _mock_get_bars)

    passed, reason, meta = await _evaluate_intraday_recovery_breakout(
        ticker="TSLA",
        option_type=OptionType.CALL,
        bars=bars,
        snap={"last": 104.1, "vwap": None},
        now_et=now_et,
        cache={},
    )

    assert passed, reason
    assert meta["recovery_breakout_confirmed"] is True
    assert meta["recovery_breakout_vwap"] == pytest.approx(103.1)
    assert meta["recovery_breakout_vwap_source"] == "latest_5m_bar"


@pytest.mark.asyncio
async def test_core_intraday_structure_override_confirms_bullish_5m_breakout(monkeypatch):
    original_enabled = settings.freshness_gate.core_intraday_structure_override_enabled
    settings.freshness_gate.core_intraday_structure_override_enabled = True
    try:
        bars = _flat_bars(60, close=100.0)
        now_et = datetime(2026, 4, 1, 10, 5, tzinfo=ET)
        intraday_bars = [
            _intraday_bar(
                datetime(2026, 4, 1, 13, 45, tzinfo=UTC),
                open=100.4,
                high=100.9,
                low=100.2,
                close=100.8,
                volume=1000,
                vwap=100.6,
            ),
            _intraday_bar(
                datetime(2026, 4, 1, 13, 50, tzinfo=UTC),
                open=100.8,
                high=101.3,
                low=100.7,
                close=101.1,
                volume=1050,
                vwap=100.8,
            ),
            _intraday_bar(
                datetime(2026, 4, 1, 13, 55, tzinfo=UTC),
                open=101.0,
                high=101.8,
                low=100.95,
                close=101.6,
                volume=1200,
                vwap=101.0,
            ),
            _intraday_bar(
                datetime(2026, 4, 1, 14, 0, tzinfo=UTC),
                open=101.5,
                high=102.3,
                low=101.4,
                close=102.1,
                volume=1500,
                vwap=101.2,
            ),
        ]

        async def _mock_get_bars(*args, **kwargs):
            return intraday_bars

        monkeypatch.setattr("engine.scan_cycle.execution_broker.get_bars", _mock_get_bars)

        passed, reason, meta = await _evaluate_core_intraday_structure_override(
            ticker="TSLA",
            option_type=OptionType.CALL,
            bars=bars,
            snap={"last": 102.2, "vwap": 101.2},
            now_et=now_et,
            cache={},
        )

        assert passed, reason
        assert meta["core_intraday_structure_confirmed"] is True
        assert meta["core_intraday_structure_override_used"] is True
        assert meta["entry_lane"] == "intraday_structure_continuation"
        assert meta["core_intraday_structure_consecutive_closes"] >= 1
    finally:
        settings.freshness_gate.core_intraday_structure_override_enabled = original_enabled


@pytest.mark.asyncio
async def test_core_intraday_structure_override_confirms_bearish_5m_breakdown(monkeypatch):
    original_enabled = settings.freshness_gate.core_intraday_structure_override_enabled
    settings.freshness_gate.core_intraday_structure_override_enabled = True
    try:
        bars = _flat_bars(60, close=100.0)
        now_et = datetime(2026, 4, 1, 10, 5, tzinfo=ET)
        intraday_bars = [
            _intraday_bar(
                datetime(2026, 4, 1, 13, 45, tzinfo=UTC),
                open=99.7,
                high=99.8,
                low=99.0,
                close=99.1,
                volume=1000,
                vwap=99.5,
            ),
            _intraday_bar(
                datetime(2026, 4, 1, 13, 50, tzinfo=UTC),
                open=99.1,
                high=99.2,
                low=98.6,
                close=98.8,
                volume=1050,
                vwap=99.2,
            ),
            _intraday_bar(
                datetime(2026, 4, 1, 13, 55, tzinfo=UTC),
                open=98.8,
                high=98.9,
                low=98.2,
                close=98.4,
                volume=1200,
                vwap=98.9,
            ),
            _intraday_bar(
                datetime(2026, 4, 1, 14, 0, tzinfo=UTC),
                open=98.4,
                high=98.5,
                low=97.8,
                close=98.0,
                volume=1500,
                vwap=98.6,
            ),
        ]

        async def _mock_get_bars(*args, **kwargs):
            return intraday_bars

        monkeypatch.setattr("engine.scan_cycle.execution_broker.get_bars", _mock_get_bars)

        passed, reason, meta = await _evaluate_core_intraday_structure_override(
            ticker="TSLA",
            option_type=OptionType.PUT,
            bars=bars,
            snap={"last": 97.9, "vwap": 98.6},
            now_et=now_et,
            cache={},
        )

        assert passed, reason
        assert meta["core_intraday_structure_confirmed"] is True
        assert meta["core_intraday_structure_override_used"] is True
        assert meta["entry_lane"] == "intraday_structure_continuation"
        assert meta["core_intraday_structure_consecutive_closes"] >= 1
    finally:
        settings.freshness_gate.core_intraday_structure_override_enabled = original_enabled


@pytest.mark.asyncio
async def test_core_intraday_structure_override_rejects_weak_bearish_5m_bar(monkeypatch):
    original_enabled = settings.freshness_gate.core_intraday_structure_override_enabled
    settings.freshness_gate.core_intraday_structure_override_enabled = True
    try:
        bars = _flat_bars(60, close=100.0)
        now_et = datetime(2026, 4, 1, 10, 5, tzinfo=ET)
        intraday_bars = [
            _intraday_bar(
                datetime(2026, 4, 1, 13, 45, tzinfo=UTC),
                open=99.8,
                high=99.9,
                low=99.3,
                close=99.4,
                volume=1000,
                vwap=99.7,
            ),
            _intraday_bar(
                datetime(2026, 4, 1, 13, 50, tzinfo=UTC),
                open=99.5,
                high=99.6,
                low=99.0,
                close=99.2,
                volume=1100,
                vwap=99.5,
            ),
            _intraday_bar(
                datetime(2026, 4, 1, 13, 55, tzinfo=UTC),
                open=99.2,
                high=99.4,
                low=98.8,
                close=99.0,
                volume=1200,
                vwap=99.3,
            ),
            _intraday_bar(
                datetime(2026, 4, 1, 14, 0, tzinfo=UTC),
                open=98.9,
                high=99.4,
                low=98.8,
                close=99.2,
                volume=1500,
                vwap=99.2,
            ),
        ]

        async def _mock_get_bars(*args, **kwargs):
            return intraday_bars

        monkeypatch.setattr("engine.scan_cycle.execution_broker.get_bars", _mock_get_bars)

        passed, reason, meta = await _evaluate_core_intraday_structure_override(
            ticker="TSLA",
            option_type=OptionType.PUT,
            bars=bars,
            snap={"last": 98.9, "vwap": 99.2},
            now_et=now_et,
            cache={},
        )

        assert not passed
        assert (
            "closed too weak" in reason
            or "closed green" in reason
            or "consecutive 5m closes" in reason
        )
        assert meta["core_intraday_structure_confirmed"] is False
    finally:
        settings.freshness_gate.core_intraday_structure_override_enabled = original_enabled


# ---------------------------------------------------------------------------
# chg-2026-04-30: Tightened high-RV bypass thresholds (post-MU postmortem)
# ---------------------------------------------------------------------------


def test_high_rv_bypass_blocks_mu_like_below_high_with_zero_intraday():
    """MU 2026-04-30: -2.83% below high, +0.03% intraday, 44x RV → must be blocked."""
    bars = _flat_bars(60, close=100.0)
    # prior_high20 = 101.0; last=98.15 → live_break ≈ -2.82%, intraday ≈ -1.85%
    passed, reason, meta = _passes_freshness_gate(
        "MU",
        OptionType.CALL,
        bars,
        _snap(last=98.15, volume=50_000_000),
        now_et=datetime(2026, 4, 30, 14, 19, tzinfo=ET),
    )
    assert not passed, reason
    assert meta["call_continuation_rv_bypass_used"] is False


def test_high_rv_bypass_blocks_when_intraday_below_threshold():
    """Isolates the +0.3% intraday gate: break_distance and time-window pass."""
    # Use bars where prior_high=100.0 (default high=close+1=101 → drop +1 bump
    # by setting high=close). Then live price slightly above prior_high but
    # only just barely above prior_close so intraday < +0.3% in isolation.
    bars = [_make_bar(100.0, high=100.0, low=99.5) for _ in range(60)]
    # last=100.15: live_break=(100.15-100.0)/100.0=+0.15% (≥0% ✓);
    # intraday=(100.15-100.0)/100.0=+0.15% (< +0.3% threshold).
    passed, reason, meta = _passes_freshness_gate(
        "MRVL",
        OptionType.CALL,
        bars,
        _snap(last=100.15, volume=50_000_000),
        now_et=datetime(2026, 4, 30, 11, 0, tzinfo=ET),
    )
    assert not passed, reason
    assert meta["call_continuation_rv_bypass_used"] is False


def test_high_rv_bypass_blocks_when_below_20day_high():
    """Live break_distance = -0.5% (below 20-day high) → bypass rejected."""
    bars = _flat_bars(60, close=100.0)
    # last=100.5: intraday=+0.5% (passes), live_break=(100.5-101)/101=-0.5% (fails new 0%).
    passed, reason, meta = _passes_freshness_gate(
        "MRVL",
        OptionType.CALL,
        bars,
        _snap(last=100.5, volume=50_000_000),
        now_et=datetime(2026, 4, 30, 11, 0, tzinfo=ET),
    )
    assert not passed, reason
    assert meta["call_continuation_rv_bypass_used"] is False


def test_high_rv_bypass_blocks_in_last_60_minutes_of_session():
    """Time-of-day cutoff: bypass disabled after 3:00 PM ET (within 60 min of close)."""
    bars = _flat_bars(60, close=100.0)
    # last=101.5 satisfies intraday + break_distance, but 15:30 ET is within 60 min cutoff.
    passed, reason, meta = _passes_freshness_gate(
        "MRVL",
        OptionType.CALL,
        bars,
        _snap(last=101.5, volume=50_000_000),
        now_et=datetime(2026, 4, 30, 15, 30, tzinfo=ET),
    )
    assert not passed, reason
    assert meta["call_continuation_rv_bypass_used"] is False


def test_high_rv_bypass_admits_well_before_close():
    """13:30 ET → >60 min to close → bypass allowed if other thresholds pass."""
    bars = _flat_bars(60, close=100.0)
    passed, reason, meta = _passes_freshness_gate(
        "MRVL",
        OptionType.CALL,
        bars,
        _snap(last=101.5, volume=50_000_000),
        now_et=datetime(2026, 4, 30, 13, 30, tzinfo=ET),
    )
    assert passed, reason
    assert meta.get("call_continuation_rv_bypass_used") is True


def test_high_rv_bypass_admits_at_exact_break_distance_zero():
    """Equality boundary: live_break_distance == 0.0 (last == prior_high20) → admitted."""
    bars = _flat_bars(60, close=100.0)  # prior_high20 = 101.0
    passed, reason, meta = _passes_freshness_gate(
        "MRVL",
        OptionType.CALL,
        bars,
        _snap(last=101.0, volume=50_000_000),  # live_break = 0.0, intraday = +1%
        now_et=datetime(2026, 4, 30, 13, 30, tzinfo=ET),
    )
    assert passed, reason
    assert meta.get("call_continuation_rv_bypass_used") is True


def test_bypass_time_window_helper_boundary_at_60_minutes():
    """Equality boundary: helper uses strict `>` — exactly 60 min rejects, 61 min admits."""
    from engine.scan_cycle import _bypass_time_window_ok

    # 3:00 PM ET = exactly 60 min to 4:00 PM close. Strict `>` → reject.
    assert _bypass_time_window_ok(60, datetime(2026, 4, 30, 15, 0, tzinfo=ET)) is False
    # 2:59 PM ET = 61 min remaining → admit.
    assert _bypass_time_window_ok(60, datetime(2026, 4, 30, 14, 59, tzinfo=ET)) is True
    # max_minutes_before_close=0 disables the guard entirely.
    assert _bypass_time_window_ok(0, datetime(2026, 4, 30, 15, 30, tzinfo=ET)) is True


# ---------------------------------------------------------------------------
# chg-2026-05-01 regression tests
# After SPY 724C #58 -$2,366 trade, two tightenings were applied:
#   Fix B: first_bar_exception_break_distance_min  0.005 → 0.007
#   Fix A: first_bar_put_strong_break path now also requires intraday_chg <= 0
# ---------------------------------------------------------------------------


def test_call_first_bar_exception_blocks_marginal_break_below_0_7pct():
    """
    Regression for Fix B: a CALL fresh-breakout entry with break_distance ~0.6%
    must be blocked under the new 0.7% threshold even when volume is otherwise
    exceptional. This is the exact pattern of SPY 724C 2026-05-01 (-$2,366):
    break_distance=0.63%, volume_ratio=17.4x — the trade passed under the old
    0.5% threshold and lost.
    """
    bars = _flat_bars(60, close=100.0)  # prior_high20 = 101.0, avg_vol_20 = 1.0M
    # close=101.61 → break_distance = (101.61 - 101) / 101 = 0.604% (between old 0.5% and new 0.7%)
    bars[-1] = _make_bar(101.61, high=101.7)
    passed, reason, meta = _passes_freshness_gate(
        "ROKU",
        OptionType.CALL,
        bars,
        _snap(last=101.7, volume=4_000_000),  # vol_ratio=4.0 (>3.0 min)
    )
    assert not passed, f"Expected blocked under new 0.7% threshold; got: {reason}"
    assert "first-bar block" in reason
    assert meta["bars_since_event"] == 0
    assert meta["first_bar_exception_used"] is False
    # Sanity: confirm break is in the targeted band (0.5%–0.7%)
    assert 0.005 < meta["live_break_distance_pct"] < 0.007


def test_call_first_bar_exception_passes_when_break_above_0_7pct():
    """
    Positive control for Fix B: a CALL with break ≥ 0.7% AND exceptional volume
    must still pass the classic first_bar_exception path. Ensures the new
    threshold is a tightening, not an outright kill of the lane.
    """
    bars = _flat_bars(60, close=100.0)
    # close=101.81 → break_distance = (101.81 - 101) / 101 = 0.802% (above new 0.7% threshold)
    bars[-1] = _make_bar(101.81, high=102.0)
    passed, reason, meta = _passes_freshness_gate(
        "ROKU",
        OptionType.CALL,
        bars,
        _snap(last=101.85, volume=4_000_000),
    )
    assert passed, f"0.8% break with 4x vol should still pass; got: {reason}"
    assert meta["first_bar_exception_used"] is True


def test_put_first_bar_strong_break_blocked_when_intraday_positive():
    """
    Regression for Fix A: a PUT first_bar_exception that would have passed via
    the 'strong break' shortcut (break ≥ 1.5%) must now ALSO require
    intraday_chg ≤ 0. Pattern of all 5 historical PUT first_bar_exception
    losses (NKTR -$3,360, MXL -$880, CRM x2, IGV) — every one had positive
    intraday_chg between +0.02% and +0.24% (below the existing +0.5% PUT
    blocker on line 4026, so they slipped through).
    """
    bars = _flat_bars(60, close=100.0)  # prior_low20 = 99.0
    # close=97.4 → break_distance = (99 - 97.4) / 99 = 1.616% (≥ 1.5% strong-break threshold)
    bars[-1] = _make_bar(97.4, low=97.0)
    # snap.last=97.65 → intraday_chg = (97.65 - 97.4)/97.4 = +0.257%
    # Positive but < 0.5% so the existing line 4026 PUT-blocker does NOT fire
    passed, reason, meta = _passes_freshness_gate(
        "ROKU",
        OptionType.PUT,
        bars,
        _snap(last=97.65, volume=2_000_000),  # vol_ratio=2.0 (>1.5 min)
    )
    assert not passed, f"Strong-break PUT with positive intraday must be blocked; got: {reason}"
    # Pre-fix this would have passed via has_strong_break=True; post-fix the
    # confirmation path fails and the gate emits the same first_bar reason
    # template as other first_bar_exception rejects.
    assert "first_bar_breakdown_lacks_confirmation" in reason or "first-bar block" in reason
    assert meta["first_bar_exception_used"] is False


def test_put_first_bar_strong_break_passes_when_intraday_negative():
    """
    Positive control for Fix A: same strong-break setup but intraday_chg slightly
    negative — must still pass via the strong-break shortcut. Confirms the fix
    is a narrow tightening, not a kill of the strong-break lane.
    """
    bars = _flat_bars(60, close=100.0)
    bars[-1] = _make_bar(97.4, low=97.0)
    # snap.last=97.25 → intraday_chg = (97.25 - 97.4)/97.4 = -0.154% (slightly down)
    passed, reason, meta = _passes_freshness_gate(
        "ROKU",
        OptionType.PUT,
        bars,
        _snap(last=97.25, volume=2_000_000),
    )
    assert passed, f"Strong-break PUT with negative intraday must still pass; got: {reason}"
    assert meta["first_bar_exception_used"] is True


# ---------------------------------------------------------------------------
# Late CALL high-RV chop override tests (chg-2026-05-05)
#
# Override only fires when:
#   1. Standard CALL continuation declines (price below trigger / weak intraday)
#   2. High-RV bypass declines (intraday < 0.3% or live_break < 0%)
#   3. Block reason is rv_bypass_blocked_chop_no_flow_below_trigger
#   4. rv >= 20x, live_break >= -3%, intraday >= 0%, single-name only
# Default-OFF + shadow-mode-by-default ensures the lane ships dark and is
# enabled only after telemetry confirms the policy in live regime.
# ---------------------------------------------------------------------------


def _late_chop_setup_bars() -> list[Bar]:
    """Bars producing a recent (within rv_bypass_max_bars_since_event=10)
    breakout AND a stale recent_closes window.

    Layout:
    * 60 flat bars at close=100 (default highs=101).
    * bars[-7] crossed prior_high20 with close=102, high=102. Sets
      prior_high20 = max(highs[-21:-1]) = 102 and bars_since_event = 6
      (within the 10-bar rv_bypass cap).
    * recent_closes = closes[-4:] = [100, 100, 100, 100] — none ≥ 102, so
      the gate enters the stale `else:` branch where the override evaluates.

    With snap.last in [100.0, 102.0) the candidate satisfies the override's
    live_break_distance >= -3% / intraday_chg >= 0% envelope while still
    being below the 0% floor of the existing high-RV bypass — the override
    is the only lane that can admit this trade.
    """
    bars = _flat_bars(60, close=100.0)
    bars[-7] = _make_bar(102.0, high=102.0)
    return bars


def test_late_high_rv_chop_override_default_off_no_admit(monkeypatch):
    """Flag default OFF — override never fires; gate falls through to reject.

    Regression guard: ensures the chg-2026-05-05 lane is bit-identical to the
    pre-change behavior unless the operator explicitly flips the flag.
    """
    monkeypatch.setattr(settings.freshness_gate, "late_call_high_rv_chop_override_enabled", False)
    bars = _late_chop_setup_bars()
    # snap last=100.0 → live_break=(100-101)/101≈-0.99%; intraday=0%; rv=25x
    passed, reason, meta = _passes_freshness_gate(
        "AMD",
        OptionType.CALL,
        bars,
        _snap(last=100.0, volume=25_000_000),
        now_et=datetime(2026, 5, 5, 10, 30, tzinfo=ET),
        session_regime_label="chop",
        near_miss_context={"flow_primary_detected": False},
    )
    assert not passed, reason
    assert "late_after_breakout" in reason
    assert "rv_bypass_blocked_chop_no_flow_below_trigger" in reason
    assert meta.get("late_high_rv_chop_override_used") is None
    assert meta.get("late_high_rv_chop_shadow_admit") is None


def test_late_high_rv_chop_override_shadow_mode_qualifies_but_does_not_admit(monkeypatch):
    """Shadow mode: criteria pass, but admission is suppressed."""
    monkeypatch.setattr(settings.freshness_gate, "late_call_high_rv_chop_override_enabled", True)
    monkeypatch.setattr(
        settings.freshness_gate, "late_call_high_rv_chop_override_shadow_mode", True
    )
    bars = _late_chop_setup_bars()
    passed, reason, meta = _passes_freshness_gate(
        "AMD",
        OptionType.CALL,
        bars,
        _snap(last=100.0, volume=25_000_000),
        now_et=datetime(2026, 5, 5, 10, 30, tzinfo=ET),
        session_regime_label="chop",
        near_miss_context={"flow_primary_detected": False},
    )
    assert not passed, reason
    assert meta.get("late_high_rv_chop_shadow_admit") is True
    assert meta.get("late_high_rv_chop_override_used") is None


def test_late_high_rv_chop_override_live_admit(monkeypatch):
    """Flag enabled + shadow off + all criteria met → admit with size multiplier."""
    monkeypatch.setattr(settings.freshness_gate, "late_call_high_rv_chop_override_enabled", True)
    monkeypatch.setattr(
        settings.freshness_gate, "late_call_high_rv_chop_override_shadow_mode", False
    )
    bars = _late_chop_setup_bars()
    passed, reason, meta = _passes_freshness_gate(
        "AMD",
        OptionType.CALL,
        bars,
        _snap(last=100.0, volume=25_000_000),
        now_et=datetime(2026, 5, 5, 10, 30, tzinfo=ET),
        session_regime_label="chop",
        near_miss_context={"flow_primary_detected": False},
    )
    assert passed, reason
    assert "late CALL high-RV chop override admitted" in reason
    assert meta["entry_lane"] == "late_high_rv_chop_override"
    assert meta["call_continuation_exception_used"] is True
    assert meta["late_high_rv_chop_override_used"] is True
    assert meta["late_high_rv_chop_size_multiplier"] == pytest.approx(0.5)


def test_late_high_rv_chop_override_rejected_when_rv_too_low(monkeypatch):
    """RV below 20x → override declines and gate falls through to reject.

    With now_et=10:30 ET, curve_fraction≈0.18 so rv=intraday_vol/(avg*0.18).
    avg_vol_20=1M → 1.5M intraday → rv≈8.3x (< 20x override min, > 5x bypass min).
    """
    monkeypatch.setattr(settings.freshness_gate, "late_call_high_rv_chop_override_enabled", True)
    monkeypatch.setattr(
        settings.freshness_gate, "late_call_high_rv_chop_override_shadow_mode", False
    )
    bars = _late_chop_setup_bars()
    passed, reason, meta = _passes_freshness_gate(
        "AMD",
        OptionType.CALL,
        bars,
        _snap(last=100.0, volume=2_500_000),
        now_et=datetime(2026, 5, 5, 10, 30, tzinfo=ET),
        session_regime_label="chop",
        near_miss_context={"flow_primary_detected": False},
    )
    # Sanity: ensure scenario is in the right rv bucket (between bypass_min=5 and
    # override_min=20). If this assertion drifts later, the test is no longer
    # exercising the intended boundary.
    assert 5.0 <= meta["volume_ratio"] < 20.0, meta["volume_ratio"]
    assert not passed, reason
    assert "late_after_breakout" in reason


def test_late_high_rv_chop_override_rejected_when_break_too_deep(monkeypatch):
    """live_break < -3% → outside override envelope; reject."""
    monkeypatch.setattr(settings.freshness_gate, "late_call_high_rv_chop_override_enabled", True)
    monkeypatch.setattr(
        settings.freshness_gate, "late_call_high_rv_chop_override_shadow_mode", False
    )
    bars = _late_chop_setup_bars()
    # snap last=97.0 → live_break=(97-101)/101≈-3.96% (below -3% floor)
    passed, reason, _ = _passes_freshness_gate(
        "AMD",
        OptionType.CALL,
        bars,
        _snap(last=97.0, volume=25_000_000),
        now_et=datetime(2026, 5, 5, 10, 30, tzinfo=ET),
        session_regime_label="chop",
        near_miss_context={"flow_primary_detected": False},
    )
    assert not passed, reason
    assert "late_after_breakout" in reason


def test_late_high_rv_chop_override_rejected_when_intraday_negative(monkeypatch):
    """intraday < 0% → reject (lane requires non-falling stock)."""
    monkeypatch.setattr(settings.freshness_gate, "late_call_high_rv_chop_override_enabled", True)
    monkeypatch.setattr(
        settings.freshness_gate, "late_call_high_rv_chop_override_shadow_mode", False
    )
    bars = _late_chop_setup_bars()
    # snap last=99.5 → live_break=(99.5-101)/101≈-1.49% (within -3%)
    # but intraday=(99.5-100)/100=-0.5% (negative) → reject
    passed, reason, _ = _passes_freshness_gate(
        "AMD",
        OptionType.CALL,
        bars,
        _snap(last=99.5, volume=25_000_000),
        now_et=datetime(2026, 5, 5, 10, 30, tzinfo=ET),
        session_regime_label="chop",
        near_miss_context={"flow_primary_detected": False},
    )
    assert not passed, reason
    assert "late_after_breakout" in reason


def test_late_high_rv_chop_override_rejected_when_event_is_stale(monkeypatch):
    """bars_since_event > rv_bypass_max_bars_since_event (default 10) → reject.

    Defense against the gap raised in Codex P1: without this cap, a stale
    chop_no_flow_below_trigger candidate (bars_since_event > 10) could be
    admitted via the new lane and bypass `_has_stale_rv_bypass_continuation_risk`
    in trade_expression/selector.py, since that check only inspects lanes
    whose entry_lane contains `rv_bypass`. Re-using the same staleness cap
    keeps the lane bounded and lets a single setting drive both checks.
    """
    monkeypatch.setattr(settings.freshness_gate, "late_call_high_rv_chop_override_enabled", True)
    monkeypatch.setattr(
        settings.freshness_gate, "late_call_high_rv_chop_override_shadow_mode", False
    )
    # Custom bars: only a single breakout 15 bars back (bse=14, > 10 cap).
    # snap.last=100 keeps live_break ≈ -1.96% (within override's -3% floor)
    # and intraday=0% (passes the override's intraday floor) so the only
    # failing criterion is the stale-event guard.
    bars = _flat_bars(60, close=100.0)
    bars[-15] = _make_bar(102.0, high=102.0)
    passed, reason, meta = _passes_freshness_gate(
        "AMD",
        OptionType.CALL,
        bars,
        _snap(last=100.0, volume=25_000_000),
        now_et=datetime(2026, 5, 5, 10, 30, tzinfo=ET),
        session_regime_label="chop",
        near_miss_context={"flow_primary_detected": False},
    )
    # Stale event must NOT admit via override even with all other criteria green.
    assert not passed, reason
    assert meta.get("late_high_rv_chop_override_used") is None
    assert (
        meta["bars_since_event"]
        > settings.freshness_gate.call_continuation_rv_bypass_max_bars_since_event
    )


def test_late_high_rv_chop_override_excludes_index_etfs(monkeypatch):
    """Index ETFs (SPY/QQQ/...) are excluded from the override (single-name only)."""
    monkeypatch.setattr(settings.freshness_gate, "late_call_high_rv_chop_override_enabled", True)
    monkeypatch.setattr(
        settings.freshness_gate, "late_call_high_rv_chop_override_shadow_mode", False
    )
    bars = _late_chop_setup_bars()
    passed, reason, meta = _passes_freshness_gate(
        "SPY",  # index ETF
        OptionType.CALL,
        bars,
        _snap(last=100.0, volume=25_000_000),
        now_et=datetime(2026, 5, 5, 10, 30, tzinfo=ET),
        session_regime_label="chop",
        near_miss_context={"flow_primary_detected": False},
    )
    assert not passed, reason
    assert meta.get("late_high_rv_chop_override_used") is None
    assert meta.get("late_high_rv_chop_shadow_admit") is None


def test_late_high_rv_chop_override_skipped_when_block_reason_is_not_chop(monkeypatch):
    """Override only applies to the chop_no_flow_below_trigger sub-population.

    With session_regime!="chop" and stale event (>10 bars back), the block
    reason becomes ``stale_no_flow_below_trigger`` — the override declines.
    """
    monkeypatch.setattr(settings.freshness_gate, "late_call_high_rv_chop_override_enabled", True)
    monkeypatch.setattr(
        settings.freshness_gate, "late_call_high_rv_chop_override_shadow_mode", False
    )
    bars = _late_chop_setup_bars()
    bars[-50] = _make_bar(102.0, high=103.0)  # event 49 bars back → stale
    passed, reason, meta = _passes_freshness_gate(
        "AMD",
        OptionType.CALL,
        bars,
        _snap(last=100.0, volume=25_000_000),
        now_et=datetime(2026, 5, 5, 10, 30, tzinfo=ET),
        session_regime_label="trending",  # not chop
        near_miss_context={"flow_primary_detected": False},
    )
    assert not passed, reason
    assert meta.get("late_high_rv_chop_override_used") is None
    # When session is not chop, block becomes stale_no_flow — not the override's domain.
    assert (
        "stale_no_flow_below_trigger" in reason
        or meta.get("call_continuation_rv_bypass_block_reason")
        != "rv_bypass_blocked_chop_no_flow_below_trigger"
    )
