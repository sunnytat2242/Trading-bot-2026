from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest

from core.clock import ET
from engine.intraday_trigger import detect_orb_trigger


def _bar(
    hour: int,
    minute: int,
    *,
    open: float,
    high: float,
    low: float,
    close: float,
    volume: float,
):
    return SimpleNamespace(
        timestamp=datetime(2026, 4, 17, hour, minute, tzinfo=ET),
        open=open,
        high=high,
        low=low,
        close=close,
        volume=volume,
    )


@pytest.mark.asyncio
async def test_detect_orb_trigger_fires_long_break_with_volume():
    bars = [
        _bar(9, 30, open=100.0, high=101.0, low=99.5, close=100.5, volume=100.0),
        _bar(9, 35, open=100.5, high=102.0, low=100.0, close=101.5, volume=100.0),
        _bar(9, 40, open=101.5, high=101.8, low=100.8, close=101.2, volume=100.0),
        _bar(9, 45, open=101.2, high=103.0, low=101.1, close=102.6, volume=160.0),
    ]

    result = await detect_orb_trigger(
        ticker="NVDA",
        bars_5m=bars,
        stage2=True,
        stage4=False,
        now_et=datetime(2026, 4, 17, 10, 0, tzinfo=ET),
    )

    assert result.triggered is True
    assert result.direction == "long"
    assert result.reason_code == "orb_long_break"
    assert result.orb_high == pytest.approx(102.0)
    assert result.volume_ratio == pytest.approx(1.6)


@pytest.mark.asyncio
async def test_detect_orb_trigger_fires_short_break_with_volume():
    bars = [
        _bar(9, 30, open=100.0, high=101.0, low=99.0, close=100.0, volume=120.0),
        _bar(9, 35, open=100.0, high=100.8, low=99.2, close=99.8, volume=120.0),
        _bar(9, 40, open=99.8, high=100.2, low=99.1, close=99.7, volume=120.0),
        _bar(9, 45, open=99.7, high=99.8, low=98.2, close=98.8, volume=180.0),
    ]

    result = await detect_orb_trigger(
        ticker="TSLA",
        bars_5m=bars,
        stage2=False,
        stage4=True,
        now_et=datetime(2026, 4, 17, 10, 0, tzinfo=ET),
    )

    assert result.triggered is True
    assert result.direction == "short"
    assert result.reason_code == "orb_short_break"
    assert result.orb_low == pytest.approx(99.0)
    assert result.volume_ratio == pytest.approx(1.5)


@pytest.mark.asyncio
async def test_detect_orb_trigger_suppresses_long_when_only_stage4():
    bars = [
        _bar(9, 30, open=100.0, high=101.0, low=99.5, close=100.5, volume=100.0),
        _bar(9, 35, open=100.5, high=102.0, low=100.0, close=101.5, volume=100.0),
        _bar(9, 40, open=101.5, high=101.8, low=100.8, close=101.2, volume=100.0),
        _bar(9, 45, open=101.2, high=103.0, low=101.1, close=102.6, volume=180.0),
    ]

    result = await detect_orb_trigger(
        ticker="AMD",
        bars_5m=bars,
        stage2=False,
        stage4=True,
        now_et=datetime(2026, 4, 17, 10, 0, tzinfo=ET),
    )

    assert result.triggered is False
    assert result.reason_code == "orb_stage_mismatch"
    assert result.direction == "long"


@pytest.mark.asyncio
async def test_detect_orb_trigger_suppresses_short_when_only_stage2():
    bars = [
        _bar(9, 30, open=100.0, high=101.0, low=99.0, close=100.0, volume=120.0),
        _bar(9, 35, open=100.0, high=100.8, low=99.2, close=99.8, volume=120.0),
        _bar(9, 40, open=99.8, high=100.2, low=99.1, close=99.7, volume=120.0),
        _bar(9, 45, open=99.7, high=99.8, low=98.2, close=98.8, volume=180.0),
    ]

    result = await detect_orb_trigger(
        ticker="AMZN",
        bars_5m=bars,
        stage2=True,
        stage4=False,
        now_et=datetime(2026, 4, 17, 10, 0, tzinfo=ET),
    )

    assert result.triggered is False
    assert result.reason_code == "orb_stage_mismatch"
    assert result.direction == "short"


@pytest.mark.asyncio
async def test_detect_orb_trigger_rejects_when_volume_too_low():
    bars = [
        _bar(9, 30, open=100.0, high=101.0, low=99.5, close=100.5, volume=100.0),
        _bar(9, 35, open=100.5, high=102.0, low=100.0, close=101.5, volume=100.0),
        _bar(9, 40, open=101.5, high=101.8, low=100.8, close=101.2, volume=100.0),
        _bar(9, 45, open=101.2, high=103.0, low=101.1, close=102.6, volume=120.0),
    ]

    result = await detect_orb_trigger(
        ticker="MU",
        bars_5m=bars,
        stage2=True,
        stage4=False,
        now_et=datetime(2026, 4, 17, 10, 0, tzinfo=ET),
    )

    assert result.triggered is False
    assert result.reason_code == "orb_volume_too_low"
    assert result.volume_ratio == pytest.approx(1.2)


@pytest.mark.asyncio
async def test_detect_orb_trigger_rejects_before_opening_range_complete():
    bars = [
        _bar(9, 30, open=100.0, high=101.0, low=99.5, close=100.5, volume=100.0),
        _bar(9, 35, open=100.5, high=102.0, low=100.0, close=101.5, volume=100.0),
        _bar(9, 40, open=101.5, high=101.8, low=100.8, close=101.2, volume=100.0),
    ]

    result = await detect_orb_trigger(
        ticker="AAPL",
        bars_5m=bars,
        stage2=True,
        stage4=False,
        now_et=datetime(2026, 4, 17, 9, 40, tzinfo=ET),
    )

    assert result.triggered is False
    assert result.reason_code == "orb_not_ready"


@pytest.mark.asyncio
async def test_detect_orb_trigger_rejects_after_window_closed():
    bars = [
        _bar(9, 30, open=100.0, high=101.0, low=99.5, close=100.5, volume=100.0),
        _bar(9, 35, open=100.5, high=102.0, low=100.0, close=101.5, volume=100.0),
        _bar(9, 40, open=101.5, high=101.8, low=100.8, close=101.2, volume=100.0),
        _bar(9, 45, open=101.2, high=103.0, low=101.1, close=102.6, volume=160.0),
    ]

    result = await detect_orb_trigger(
        ticker="MSFT",
        bars_5m=bars,
        stage2=True,
        stage4=False,
        now_et=datetime(2026, 4, 17, 11, 31, tzinfo=ET),
    )

    assert result.triggered is False
    assert result.reason_code == "orb_window_closed"


@pytest.mark.asyncio
async def test_detect_orb_trigger_handles_empty_single_and_out_of_order_bars():
    empty_result = await detect_orb_trigger(
        ticker="QQQ",
        bars_5m=[],
        stage2=True,
        stage4=False,
        now_et=datetime(2026, 4, 17, 10, 0, tzinfo=ET),
    )
    assert empty_result.triggered is False
    assert empty_result.reason_code == "orb_not_ready"

    single_result = await detect_orb_trigger(
        ticker="QQQ",
        bars_5m=[_bar(9, 30, open=100.0, high=101.0, low=99.0, close=100.0, volume=100.0)],
        stage2=True,
        stage4=False,
        now_et=datetime(2026, 4, 17, 10, 0, tzinfo=ET),
    )
    assert single_result.triggered is False
    assert single_result.reason_code == "orb_not_ready"

    out_of_order_result = await detect_orb_trigger(
        ticker="QQQ",
        bars_5m=[
            _bar(9, 45, open=101.2, high=103.0, low=101.1, close=102.6, volume=160.0),
            _bar(9, 40, open=101.5, high=101.8, low=100.8, close=101.2, volume=100.0),
            _bar(9, 30, open=100.0, high=101.0, low=99.5, close=100.5, volume=100.0),
            _bar(9, 35, open=100.5, high=102.0, low=100.0, close=101.5, volume=100.0),
        ],
        stage2=True,
        stage4=False,
        now_et=datetime(2026, 4, 17, 10, 0, tzinfo=ET),
    )
    assert out_of_order_result.triggered is True
    assert out_of_order_result.reason_code == "orb_long_break"
    assert out_of_order_result.trigger_time_et == "09:45"
