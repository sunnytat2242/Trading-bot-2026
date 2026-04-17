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


def test_classify_range_trend_regime_detects_transition_when_messy():
    base = datetime(2026, 4, 16, 14, 0, tzinfo=UTC)
    bars: list[BrokerBar] = []
    for index in range(60):
        phase = index % 6
        if phase == 0:
            close = 100.4
        elif phase == 1:
            close = 99.8
        elif phase == 2:
            close = 100.1
        elif phase == 3:
            close = 99.9
        elif phase == 4:
            close = 100.2
        else:
            close = 99.7
        high = close + (0.45 if index % 4 == 0 else 0.30)
        low = close - (0.40 if index % 5 == 0 else 0.28)
        bars.append(_bar(base + timedelta(minutes=index), close=close, high=high, low=low))

    snapshot = classify_range_trend_regime(bars=bars, current_price=99.95)

    assert snapshot.regime == "transition"
    assert snapshot.structure_flat is False or snapshot.vol_compressed is False
