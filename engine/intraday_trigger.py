from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from core.clock import market_clock


@dataclass(frozen=True, slots=True)
class IntradayTriggerResult:
    triggered: bool
    direction: str
    reason: str
    orb_high: float
    orb_low: float
    trigger_bar_close: float
    trigger_bar_volume: float
    orb_volume_avg: float
    volume_ratio: float
    trigger_time_et: str
    reason_code: str


def _bar_timestamp_et(bar: Any) -> datetime | None:
    timestamp = getattr(bar, "timestamp", None)
    if timestamp is None:
        timestamp = getattr(bar, "bar_time", None)
    if timestamp is None:
        return None
    try:
        return market_clock.to_et(timestamp)
    except Exception:
        return None


def _empty_result(*, reason: str, reason_code: str) -> IntradayTriggerResult:
    return IntradayTriggerResult(
        triggered=False,
        direction="",
        reason=reason,
        orb_high=0.0,
        orb_low=0.0,
        trigger_bar_close=0.0,
        trigger_bar_volume=0.0,
        orb_volume_avg=0.0,
        volume_ratio=0.0,
        trigger_time_et="",
        reason_code=reason_code,
    )


async def detect_orb_trigger(
    *,
    ticker: str,
    bars_5m: list,
    stage2: bool,
    stage4: bool,
    now_et: datetime,
    opening_range_bars: int = 3,
    volume_multiple: float = 1.3,
    latest_entry_minute: int = 120,
) -> IntradayTriggerResult:
    now_et = market_clock.to_et(now_et)
    minutes_since_open = market_clock.minutes_since_open(now_et)
    opening_range_minutes = opening_range_bars * 5

    if minutes_since_open > latest_entry_minute:
        return _empty_result(
            reason=f"{ticker}: ORB window closed after {latest_entry_minute} minutes",
            reason_code="orb_window_closed",
        )

    rth_bars: list[tuple[datetime, Any]] = []
    for bar in bars_5m:
        ts_et = _bar_timestamp_et(bar)
        if ts_et is None:
            continue
        if ts_et.date() != now_et.date():
            continue
        if ts_et > now_et:
            continue
        if not market_clock.is_market_open(ts_et):
            continue
        rth_bars.append((ts_et, bar))
    rth_bars.sort(key=lambda item: item[0])

    if len(rth_bars) < opening_range_bars:
        return _empty_result(
            reason=f"{ticker}: ORB not ready — need {opening_range_bars} opening-range bars",
            reason_code="orb_not_ready",
        )

    if minutes_since_open < opening_range_minutes:
        return _empty_result(
            reason=f"{ticker}: ORB not ready — opening range still forming",
            reason_code="orb_not_ready",
        )

    orb_bars = [
        (ts_et, bar)
        for ts_et, bar in rth_bars
        if 0 <= market_clock.minutes_since_open(ts_et) < opening_range_minutes
    ]
    if len(orb_bars) < opening_range_bars:
        return _empty_result(
            reason=f"{ticker}: ORB not ready — incomplete opening-range bars",
            reason_code="orb_not_ready",
        )
    orb_bars = orb_bars[:opening_range_bars]

    trigger_candidates = [
        (ts_et, bar)
        for ts_et, bar in rth_bars
        if market_clock.minutes_since_open(ts_et) >= opening_range_minutes
    ]
    if not trigger_candidates:
        return _empty_result(
            reason=f"{ticker}: ORB not ready — no completed trigger bar yet",
            reason_code="orb_not_ready",
        )

    orb_high = max(float(getattr(bar, "high", 0.0) or 0.0) for _, bar in orb_bars)
    orb_low = min(float(getattr(bar, "low", 0.0) or 0.0) for _, bar in orb_bars)
    orb_volume_avg = sum(float(getattr(bar, "volume", 0.0) or 0.0) for _, bar in orb_bars) / len(
        orb_bars
    )
    trigger_ts_et, trigger_bar = trigger_candidates[-1]
    trigger_close = float(getattr(trigger_bar, "close", 0.0) or 0.0)
    trigger_volume = float(getattr(trigger_bar, "volume", 0.0) or 0.0)
    volume_ratio = (trigger_volume / orb_volume_avg) if orb_volume_avg > 0 else 0.0

    breakout_direction = ""
    reason_code = "orb_no_breakout"
    reason = (
        f"{ticker}: no ORB break — close {trigger_close:.2f} remained inside "
        f"{orb_low:.2f}-{orb_high:.2f}"
    )
    if trigger_close > orb_high:
        breakout_direction = "long"
        reason_code = "orb_stage_mismatch"
        reason = f"{ticker}: bullish ORB break conflicts with Stage 4-only backdrop"
    elif trigger_close < orb_low:
        breakout_direction = "short"
        reason_code = "orb_stage_mismatch"
        reason = f"{ticker}: bearish ORB break conflicts with Stage 2-only backdrop"

    if not breakout_direction:
        return IntradayTriggerResult(
            triggered=False,
            direction="",
            reason=reason,
            orb_high=orb_high,
            orb_low=orb_low,
            trigger_bar_close=trigger_close,
            trigger_bar_volume=trigger_volume,
            orb_volume_avg=orb_volume_avg,
            volume_ratio=volume_ratio,
            trigger_time_et=trigger_ts_et.strftime("%H:%M"),
            reason_code=reason_code,
        )

    if breakout_direction == "long" and stage4 and not stage2:
        return IntradayTriggerResult(
            triggered=False,
            direction=breakout_direction,
            reason=reason,
            orb_high=orb_high,
            orb_low=orb_low,
            trigger_bar_close=trigger_close,
            trigger_bar_volume=trigger_volume,
            orb_volume_avg=orb_volume_avg,
            volume_ratio=volume_ratio,
            trigger_time_et=trigger_ts_et.strftime("%H:%M"),
            reason_code=reason_code,
        )

    if breakout_direction == "short" and stage2 and not stage4:
        return IntradayTriggerResult(
            triggered=False,
            direction=breakout_direction,
            reason=reason,
            orb_high=orb_high,
            orb_low=orb_low,
            trigger_bar_close=trigger_close,
            trigger_bar_volume=trigger_volume,
            orb_volume_avg=orb_volume_avg,
            volume_ratio=volume_ratio,
            trigger_time_et=trigger_ts_et.strftime("%H:%M"),
            reason_code=reason_code,
        )

    if volume_ratio <= volume_multiple:
        trigger_label = "above ORB high" if breakout_direction == "long" else "below ORB low"
        return IntradayTriggerResult(
            triggered=False,
            direction=breakout_direction,
            reason=(
                f"{ticker}: ORB break {trigger_label} lacked volume "
                f"({volume_ratio:.2f}x < {volume_multiple:.2f}x)"
            ),
            orb_high=orb_high,
            orb_low=orb_low,
            trigger_bar_close=trigger_close,
            trigger_bar_volume=trigger_volume,
            orb_volume_avg=orb_volume_avg,
            volume_ratio=volume_ratio,
            trigger_time_et=trigger_ts_et.strftime("%H:%M"),
            reason_code="orb_volume_too_low",
        )

    reason_code = "orb_long_break" if breakout_direction == "long" else "orb_short_break"
    trigger_label = "above ORB high" if breakout_direction == "long" else "below ORB low"
    return IntradayTriggerResult(
        triggered=True,
        direction=breakout_direction,
        reason=(
            f"{ticker}: ORB {breakout_direction} break {trigger_label} at "
            f"{trigger_ts_et.strftime('%H:%M')} ET ({volume_ratio:.2f}x volume)"
        ),
        orb_high=orb_high,
        orb_low=orb_low,
        trigger_bar_close=trigger_close,
        trigger_bar_volume=trigger_volume,
        orb_volume_avg=orb_volume_avg,
        volume_ratio=volume_ratio,
        trigger_time_et=trigger_ts_et.strftime("%H:%M"),
        reason_code=reason_code,
    )
