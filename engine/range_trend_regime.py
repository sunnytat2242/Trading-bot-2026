from __future__ import annotations

from dataclasses import dataclass
from statistics import mean
from typing import Any


@dataclass(frozen=True, slots=True)
class RangeTrendRegimeSnapshot:
    regime: str
    range_high: float
    range_low: float
    atr_ratio: float
    ma_slope: float
    support_touches: int
    resistance_touches: int
    structure_flat: bool
    vol_compressed: bool
    is_trending: bool
    breakout_up: bool
    breakout_down: bool
    bar_count: int

    def to_metadata(self) -> dict[str, Any]:
        return {
            "regime": self.regime,
            "range_high": self.range_high,
            "range_low": self.range_low,
            "atr_ratio": self.atr_ratio,
            "ma_slope": self.ma_slope,
            "support_touches": self.support_touches,
            "resistance_touches": self.resistance_touches,
            "structure_flat": self.structure_flat,
            "vol_compressed": self.vol_compressed,
            "is_trending": self.is_trending,
            "breakout_up": self.breakout_up,
            "breakout_down": self.breakout_down,
            "bar_count": self.bar_count,
        }


def _ordered_bars(bars: list[Any]) -> list[Any]:
    return sorted(
        bars,
        key=lambda bar: getattr(bar, "timestamp", getattr(bar, "bar_time", 0)),
    )


def _simple_moving_average_series(values: list[float], *, period: int) -> list[float | None]:
    if period <= 0:
        return [None for _ in values]
    series: list[float | None] = []
    running_sum = 0.0
    for index, value in enumerate(values):
        running_sum += value
        if index >= period:
            running_sum -= values[index - period]
        if index + 1 < period:
            series.append(None)
        else:
            series.append(running_sum / period)
    return series


def _atr_series(bars: list[Any], *, period: int) -> list[float | None]:
    if period <= 0:
        return [None for _ in bars]
    true_ranges: list[float] = []
    prev_close: float | None = None
    for bar in bars:
        high = float(getattr(bar, "high", 0.0) or 0.0)
        low = float(getattr(bar, "low", 0.0) or 0.0)
        close = float(getattr(bar, "close", 0.0) or 0.0)
        if prev_close is None:
            tr = max(high - low, 0.0)
        else:
            tr = max(high - low, abs(high - prev_close), abs(low - prev_close), 0.0)
        true_ranges.append(tr)
        prev_close = close
    return _simple_moving_average_series(true_ranges, period=period)


def classify_range_trend_regime(
    *,
    bars: list[Any],
    current_price: float | None = None,
    lookback_bars: int = 20,
    touch_tolerance_pct: float = 0.002,
    ma_period: int = 20,
    ma_slope_lookback_bars: int = 10,
    ma_slope_threshold: float = 0.002,
    atr_period: int = 14,
    atr_avg_bars: int = 50,
    atr_compression_threshold: float = 0.80,
    breakout_threshold_pct: float = 0.002,
) -> RangeTrendRegimeSnapshot:
    ordered = _ordered_bars(list(bars or []))
    if not ordered:
        return RangeTrendRegimeSnapshot(
            regime="transition",
            range_high=0.0,
            range_low=0.0,
            atr_ratio=0.0,
            ma_slope=0.0,
            support_touches=0,
            resistance_touches=0,
            structure_flat=False,
            vol_compressed=False,
            is_trending=False,
            breakout_up=False,
            breakout_down=False,
            bar_count=0,
        )

    analysis_window = ordered[-lookback_bars:]

    current_close = float(
        current_price if current_price is not None else getattr(ordered[-1], "close", 0.0) or 0.0
    )

    recent_high = max(float(getattr(bar, "high", 0.0) or 0.0) for bar in analysis_window)
    recent_low = min(float(getattr(bar, "low", 0.0) or 0.0) for bar in analysis_window)

    high_tolerance = max(abs(recent_high) * touch_tolerance_pct, 0.0)
    low_tolerance = max(abs(recent_low) * touch_tolerance_pct, 0.0)
    resistance_touches = sum(
        1
        for bar in analysis_window
        if abs(float(getattr(bar, "high", 0.0) or 0.0) - recent_high) <= high_tolerance
    )
    support_touches = sum(
        1
        for bar in analysis_window
        if abs(float(getattr(bar, "low", 0.0) or 0.0) - recent_low) <= low_tolerance
    )
    structure_flat = resistance_touches >= 2 and support_touches >= 2

    closes = [float(getattr(bar, "close", 0.0) or 0.0) for bar in ordered]
    ma_series = _simple_moving_average_series(closes, period=ma_period)
    ma_now = ma_series[-1]
    ma_past = (
        ma_series[-(ma_slope_lookback_bars + 1)]
        if len(ma_series) > ma_slope_lookback_bars
        else None
    )
    ma_slope = 0.0
    if isinstance(ma_now, float) and isinstance(ma_past, float) and ma_past > 0.0:
        ma_slope = (ma_now - ma_past) / ma_past
    is_trending = abs(ma_slope) > ma_slope_threshold

    atr_values = [
        value for value in _atr_series(ordered, period=atr_period) if isinstance(value, float)
    ]
    atr_now = atr_values[-1] if atr_values else 0.0
    atr_avg = mean(atr_values[-atr_avg_bars:]) if atr_values else 0.0
    atr_ratio = (atr_now / atr_avg) if atr_avg > 0.0 else 0.0
    vol_compressed = atr_avg > 0.0 and atr_ratio < atr_compression_threshold

    breakout_up = current_close > (recent_high * (1.0 + breakout_threshold_pct))
    breakout_down = current_close < (recent_low * (1.0 - breakout_threshold_pct))
    strong_breakout = breakout_up or breakout_down

    if strong_breakout:
        regime = "trend"
    elif structure_flat and vol_compressed and not is_trending:
        regime = "range"
    elif is_trending:
        regime = "trend"
    else:
        regime = "transition"

    if regime == "range":
        if resistance_touches < 2 or support_touches < 2:
            regime = "transition"
        if atr_ratio > 1.0:
            regime = "transition"

    return RangeTrendRegimeSnapshot(
        regime=regime,
        range_high=recent_high,
        range_low=recent_low,
        atr_ratio=round(atr_ratio, 6),
        ma_slope=round(ma_slope, 6),
        support_touches=support_touches,
        resistance_touches=resistance_touches,
        structure_flat=structure_flat,
        vol_compressed=vol_compressed,
        is_trending=is_trending,
        breakout_up=breakout_up,
        breakout_down=breakout_down,
        bar_count=len(ordered),
    )
