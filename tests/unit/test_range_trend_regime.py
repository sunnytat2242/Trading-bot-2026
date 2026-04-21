from __future__ import annotations

from datetime import UTC, datetime, timedelta

from data.brokers.base import BrokerBar
from engine.range_trend_regime import classify_range_trend_regime


def _bar(ts: datetime, close: float, high: float, low: float) -> BrokerBar:
    return BrokerBar(
        symbol="SPY",
        timestamp=ts,
        open=close,
        high=high,
        low=low,
        close=close,
        volume=1000,
    )


def test_classify_range_trend_regime_detects_range():
    base = datetime(2026, 4, 16, 14, 0, tzinfo=UTC)
    bars: list[BrokerBar] = []
    for index in range(40):
        close = 100.0 + (0.5 if index % 2 == 0 else -0.5)
        bars.append(
            _bar(
                base + timedelta(minutes=index),
                close=close,
                high=close + 0.8,
                low=close - 0.8,
            )
        )
    compressed_pattern = [
        (100.00, 100.20, 99.80),
        (100.03, 100.19, 99.81),
        (99.98, 100.20, 99.80),
        (100.02, 100.18, 99.82),
        (100.00, 100.20, 99.80),
        (100.01, 100.19, 99.81),
        (99.99, 100.20, 99.80),
        (100.02, 100.18, 99.82),
        (100.00, 100.20, 99.80),
        (100.01, 100.19, 99.81),
        (99.99, 100.20, 99.80),
        (100.02, 100.18, 99.82),
        (100.00, 100.20, 99.80),
        (100.01, 100.19, 99.81),
        (99.99, 100.20, 99.80),
        (100.02, 100.18, 99.82),
        (100.00, 100.20, 99.80),
        (100.01, 100.19, 99.81),
        (99.99, 100.20, 99.80),
        (100.00, 100.18, 99.82),
    ]
    for offset, (close, high, low) in enumerate(compressed_pattern, start=40):
        bars.append(_bar(base + timedelta(minutes=offset), close=close, high=high, low=low))

    snapshot = classify_range_trend_regime(bars=bars, current_price=100.00)

    assert snapshot.regime == "range"
    assert snapshot.structure_flat is True
    assert snapshot.vol_compressed is True
    assert snapshot.is_trending is False
    assert snapshot.support_touches >= 2
    assert snapshot.resistance_touches >= 2


def test_classify_range_trend_regime_detects_trend_on_breakout():
    base = datetime(2026, 4, 16, 14, 0, tzinfo=UTC)
    bars: list[BrokerBar] = []
    for index in range(60):
        close = 100.0 + (index * 0.08)
        bars.append(
            _bar(
                base + timedelta(minutes=index),
                close=close,
                high=close + 0.12,
                low=close - 0.10,
            )
        )
    bars.append(
        _bar(
            base + timedelta(minutes=60),
            close=106.4,
            high=106.6,
            low=105.9,
        )
    )

    snapshot = classify_range_trend_regime(bars=bars, current_price=106.4)

    assert snapshot.regime == "trend"
    assert snapshot.is_trending is True or snapshot.breakout_up is True


def test_classify_range_trend_regime_detects_transition_on_vol_spike():
    # 50 quiet bars build a low ATR average, then 10 wide-range bars spike atr_ratio > 1.0.
    # Flat structure + no trend, but elevated vol → transition (corridor should not fire).
    base = datetime(2026, 4, 16, 14, 0, tzinfo=UTC)
    bars: list[BrokerBar] = []
    for index in range(50):
        close = 100.0 + (0.05 if index % 2 == 0 else -0.05)
        bars.append(
            _bar(base + timedelta(minutes=index), close=close, high=close + 0.06, low=close - 0.06)
        )
    for index in range(10):
        close = 100.0 + (0.05 if index % 2 == 0 else -0.05)
        bars.append(
            _bar(
                base + timedelta(minutes=50 + index),
                close=close,
                high=close + 0.80,
                low=close - 0.80,
            )
        )

    snapshot = classify_range_trend_regime(bars=bars, current_price=100.00)

    assert snapshot.regime == "transition"
    assert snapshot.atr_ratio > 1.10


def test_classify_range_trend_regime_detects_range_at_average_vol():
    # Flat, consolidating market with ATR at historical average (0.80 < atr_ratio <= 1.0).
    # Old logic required vol_compressed (atr_ratio < 0.80) and missed this case.
    # New logic: flat structure + no trend + atr_ratio <= 1.0 → range → corridor eligible.
    base = datetime(2026, 4, 16, 14, 0, tzinfo=UTC)
    bars: list[BrokerBar] = []
    # 40 historically wider bars to set a higher ATR average.
    for index in range(40):
        close = 100.0 + (0.10 if index % 2 == 0 else -0.10)
        bars.append(
            _bar(base + timedelta(minutes=index), close=close, high=close + 0.45, low=close - 0.45)
        )
    # 20 recent bars slightly quieter — atr_ratio lands between 0.80 and 1.0.
    for index in range(20):
        close = 100.0 + (0.08 if index % 2 == 0 else -0.08)
        bars.append(
            _bar(
                base + timedelta(minutes=40 + index),
                close=close,
                high=close + 0.28,
                low=close - 0.28,
            )
        )

    snapshot = classify_range_trend_regime(bars=bars, current_price=100.00)

    assert snapshot.regime == "range"
    assert snapshot.structure_flat is True
    assert snapshot.is_trending is False
    assert (
        snapshot.atr_ratio <= 1.0
    )  # not elevated — corridor eligible regardless of vol_compressed
