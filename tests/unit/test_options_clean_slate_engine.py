from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock

from core.models import OptionType
from data.brokers.base import BrokerBar, BrokerSnapshot
from engines.options.direction import DirectionEngine
from engines.options.exits import ExitStrategy
from engines.options.models import MarketBias
from engines.options.monitoring import MonitoringEngine
from engines.options.scanning import (
    infer_option_setup_type,
    resolve_setup_preferred_dte_window,
)


def _make_bar(symbol: str, close: float, days_ago: int) -> BrokerBar:
    ts = datetime.now(UTC) - timedelta(days=days_ago)
    return BrokerBar(
        symbol=symbol,
        timestamp=ts,
        open=close - 1,
        high=close + 1,
        low=close - 2,
        close=close,
        volume=1_000_000,
    )


async def _make_direction_engine(
    spy_closes: list[float], qqq_closes: list[float]
) -> DirectionEngine:
    broker = AsyncMock()
    broker.get_bars = AsyncMock(
        side_effect=[
            [
                _make_bar("SPY", close, len(spy_closes) - index)
                for index, close in enumerate(spy_closes)
            ],
            [
                _make_bar("QQQ", close, len(qqq_closes) - index)
                for index, close in enumerate(qqq_closes)
            ],
        ]
    )
    broker.get_snapshots = AsyncMock(return_value={})
    return DirectionEngine(broker)


async def test_direction_engine_returns_bullish_when_spy_and_qqq_trend_up():
    engine = await _make_direction_engine(
        spy_closes=[100 + i for i in range(25)],
        qqq_closes=[200 + i for i in range(25)],
    )

    result = await engine.assess()

    assert result.bias == MarketBias.BULLISH
    assert result.option_type == OptionType.CALL


async def test_direction_engine_moderate_intraday_rally_does_not_override_daily_downtrend():
    """Strategy-audit H2 (2026-04-28): direction scoring is now weight-symmetric.
    A moderate intraday rally (3 bullish branches firing per ticker) over a
    moderate daily downtrend (3 bearish branches firing per ticker) ties
    bullish=bearish=6 and produces NEUTRAL — not BULLISH. Pre-fix, the +2
    weight on intraday-vs-prev-close inflated bullish to +8 and tipped the
    decision to BULLISH on weight asymmetry alone.

    For intraday to legitimately override a same-strength daily trend, the
    rally must be strong enough on additional branches (or come with reversal
    confluence in the dedicated reversal path). See the strong-rally test
    below.
    """
    broker = AsyncMock()
    broker.get_bars = AsyncMock(
        side_effect=[
            [_make_bar("SPY", 125 - i, 25 - i) for i in range(25)],
            [_make_bar("QQQ", 225 - i, 25 - i) for i in range(25)],
        ]
    )
    broker.get_snapshots = AsyncMock(
        return_value={
            "SPY": BrokerSnapshot(
                symbol="SPY",
                last=112.0,
                bid=111.9,
                ask=112.1,
                volume=1_000_000,
                day_open=109.0,
                day_high=112.5,
                day_low=108.5,
                prev_close=108.0,
            ),
            "QQQ": BrokerSnapshot(
                symbol="QQQ",
                last=212.0,
                bid=211.9,
                ask=212.1,
                volume=1_000_000,
                day_open=208.0,
                day_high=212.5,
                day_low=207.5,
                prev_close=206.0,
            ),
        }
    )
    engine = DirectionEngine(broker)

    result = await engine.assess()

    # Tied 6-6 score: symmetric +2 threshold not cleared either side -> NEUTRAL.
    assert result.bias == MarketBias.NEUTRAL
    # Intraday-vs-prev-close branch should still log its bullish observation
    # for both SPY and QQQ even though the aggregate decision is NEUTRAL.
    assert any("intraday versus prior close" in reason for reason in result.reasons)


async def test_direction_engine_scoring_is_weight_symmetric():
    """Strategy-audit H2: a perfectly mirrored bullish/bearish setup must produce
    NEUTRAL (no winner). Pre-fix the asymmetric +2 intraday weight made one
    side score higher than the other for the same magnitude of signal.

    Setup: identical bar series for SPY (rising) and QQQ (falling) of equal
    magnitude, with intraday tape mirrored (SPY rallying / QQQ selling off).
    The daily and intraday contributions cancel; result must be NEUTRAL.
    """
    broker = AsyncMock()
    broker.get_bars = AsyncMock(
        side_effect=[
            [_make_bar("SPY", 100 + i, 25 - i) for i in range(25)],  # rising
            [_make_bar("QQQ", 225 - i, 25 - i) for i in range(25)],  # falling
        ]
    )
    broker.get_snapshots = AsyncMock(
        return_value={
            "SPY": BrokerSnapshot(
                symbol="SPY",
                last=128.0,
                bid=127.9,
                ask=128.1,
                volume=1_000_000,
                day_open=125.0,
                day_high=128.5,
                day_low=124.5,
                prev_close=124.0,
            ),
            "QQQ": BrokerSnapshot(
                symbol="QQQ",
                last=197.0,
                bid=196.9,
                ask=197.1,
                volume=1_000_000,
                day_open=200.0,
                day_high=200.5,
                day_low=196.5,
                prev_close=201.0,
            ),
        }
    )
    engine = DirectionEngine(broker)

    result = await engine.assess()

    assert result.bias == MarketBias.NEUTRAL, (
        "Mirrored bullish/bearish setup must produce NEUTRAL with symmetric "
        "weights. Asymmetry indicates the pre-2026-04-28 H2 bug has resurfaced."
    )


def test_infer_option_setup_type_prefers_reversal_and_fresh_impulse_context():
    assert infer_option_setup_type(is_reversal=True) == "reversal"
    assert (
        infer_option_setup_type(
            is_reversal=False,
            bars_since_event=0,
            break_distance_pct=0.01,
        )
        == "impulse"
    )
    assert (
        infer_option_setup_type(
            is_reversal=False,
            bars_since_event=3,
            break_distance_pct=0.002,
        )
        == "continuation"
    )


def test_resolve_setup_preferred_dte_window_shifts_by_setup_speed():
    impulse_min, impulse_max = resolve_setup_preferred_dte_window(
        "impulse",
        min_dte=7,
        max_dte=21,
        preferred_min=12,
        preferred_max=18,
    )
    continuation_min, continuation_max = resolve_setup_preferred_dte_window(
        "continuation",
        min_dte=7,
        max_dte=21,
        preferred_min=12,
        preferred_max=18,
    )
    reversal_min, reversal_max = resolve_setup_preferred_dte_window(
        "reversal",
        min_dte=7,
        max_dte=21,
        preferred_min=12,
        preferred_max=18,
    )

    assert impulse_max < continuation_max
    assert continuation_min > impulse_min
    assert reversal_min >= 7
    assert reversal_max <= 21


def test_exit_strategy_exits_profit_and_low_dte_positions():
    monitor = MonitoringEngine()
    strategy = ExitStrategy()

    profit_position = monitor.build_snapshot(
        trade_id=1,
        ticker="NVDA",
        option_type=OptionType.CALL,
        expiry=date.today() + timedelta(days=10),
        strike=120.0,
        contracts=1,
        entry_price=2.0,
        current_price=4.1,  # >100% gain — triggers new TP threshold
        underlying_price=121.0,
        quote_time=datetime.now(UTC),
        bid=4.0,
        ask=4.2,
    )
    low_dte_position = monitor.build_snapshot(
        trade_id=2,
        ticker="NVDA",
        option_type=OptionType.CALL,
        expiry=date.today() + timedelta(days=2),
        strike=120.0,
        contracts=1,
        entry_price=2.0,
        current_price=2.1,
        underlying_price=121.0,
        quote_time=datetime.now(UTC),
        bid=2.0,
        ask=2.2,
    )

    assert strategy.decide(profit_position).reason == "take_profit"
    assert strategy.decide(low_dte_position).reason == "low_dte"


# ─────────────────────────────────────────────────────────────────────────────
# Intraday tape alignment tests (2026-03-23 lesson: don't buy PUTs on green days)
# ─────────────────────────────────────────────────────────────────────────────


async def test_direction_engine_vetoes_bearish_when_intraday_tape_is_bullish():
    """Structural downtrend + green tape today → NEUTRAL veto, not BEARISH.

    This is the exact pattern that caused MSFT/QQQ/NVDA losses on 2026-03-23:
    both SPY and QQQ were below their 20-day MAs (structurally bearish) but
    rallying intraday.

    Score breakdown for this setup (both symbols identical pattern):
      Daily  : bearish=3 (last<sma20, sma5<sma20, 5d_return<-1%)
      Intraday: bullish=2 (up +1.5% vs prev_close), bearish=0
    Totals  : bearish_score=6, bullish_score=4 → structural BEARISH fires.
    Veto    : intraday_bullish_total(4) > intraday_bearish_total(0) → NEUTRAL.
    """
    broker = AsyncMock()
    # Strongly declining bars — all three daily bearish signals fire
    broker.get_bars = AsyncMock(
        side_effect=[
            [_make_bar("SPY", 600 - i * 3, 25 - i) for i in range(25)],  # 600→528
            [_make_bar("QQQ", 490 - i * 2, 25 - i) for i in range(25)],  # 490→442
        ]
    )
    # Snapshots: both up ~1.5% on the day, open/range kept neutral to avoid bonus points
    broker.get_snapshots = AsyncMock(
        return_value={
            "SPY": BrokerSnapshot(
                symbol="SPY",
                last=536.0,
                bid=535.9,
                ask=536.1,
                volume=2_000_000,
                prev_close=528.0,  # +1.5% intraday — green tape
                day_open=535.5,  # open_change ≈ +0.09%: below 0.3% threshold → no score
                day_high=540.0,
                day_low=525.0,  # range_loc=0.73 < 0.75 → no score
            ),
            "QQQ": BrokerSnapshot(
                symbol="QQQ",
                last=448.6,
                bid=448.5,
                ask=448.7,
                volume=2_000_000,
                prev_close=442.0,  # +1.5% intraday — green tape
                day_open=448.2,  # open_change ≈ +0.09% → no score
                day_high=453.0,
                day_low=439.0,  # range_loc=0.69 < 0.75 → no score
            ),
        }
    )
    engine = DirectionEngine(broker)

    result = await engine.assess()

    assert result.bias == MarketBias.NEUTRAL, (
        "Structurally bearish market with bullish intraday tape must return NEUTRAL, "
        "not BEARISH — prevents PUT entries on green rally days"
    )
    assert any("conflicts with" in r for r in result.reasons)


async def test_direction_engine_no_conflict_on_sector_divergence_spy_up_qqq_down():
    """Sector divergence: SPY flat/up, QQQ down → bearish entry allowed, no conflict.

    This is the March 24 2026 pattern: tech sells off (-0.8% QQQ) while broad market
    is slightly positive (+0.3% SPY). Structural BEARISH + QQQ leading lower = valid PUT setup.

    Score breakdown (new 0.5% intraday threshold):
      Daily  : bearish=3 per symbol (both below 20-day MA)
      SPY intraday: +0.3% vs prev_close → below 0.5% threshold → 0 bullish; above open → +1 bullish
      QQQ intraday: -0.8% vs prev_close → above 0.5% threshold → +2 bearish; below open → +1 bearish
    Totals  : bullish_score=1 (SPY above open), bearish_score=6+3=9
    Conflict: intraday_bullish_total(1) > intraday_bearish_total(3)? NO → no conflict.
    Confidence: 9/14 = 0.64 → above 0.55 threshold → TRADE.
    """
    broker = AsyncMock()
    broker.get_bars = AsyncMock(
        side_effect=[
            [_make_bar("SPY", 600 - i * 3, 25 - i) for i in range(25)],  # declining
            [_make_bar("QQQ", 490 - i * 2, 25 - i) for i in range(25)],  # declining
        ]
    )
    spy_prev = 528.0
    qqq_prev = 442.0
    broker.get_snapshots = AsyncMock(
        return_value={
            "SPY": BrokerSnapshot(
                symbol="SPY",
                last=spy_prev * 1.003,
                bid=0,
                ask=0,
                volume=1_000_000,
                prev_close=spy_prev,  # +0.3% — below 0.5% threshold → no prev_close score
                day_open=spy_prev * 1.000,  # last > open → above open +0.3% ≥ 0.3% → +1 bullish
                day_high=spy_prev * 1.01,
                day_low=spy_prev * 0.99,
            ),
            "QQQ": BrokerSnapshot(
                symbol="QQQ",
                last=qqq_prev * 0.992,
                bid=0,
                ask=0,
                volume=1_000_000,
                prev_close=qqq_prev,  # -0.8% — above 0.5% threshold → +2 bearish
                day_open=qqq_prev * 0.996,  # last < open → -0.4% ≤ -0.3% → +1 bearish
                day_high=qqq_prev * 1.005,
                day_low=qqq_prev * 0.985,
            ),
        }
    )
    engine = DirectionEngine(broker)

    result = await engine.assess()

    assert result.bias == MarketBias.BEARISH, (
        "SPY flat + QQQ down 0.8% on a structurally bearish market must return BEARISH — "
        "tech sector leading lower is a valid PUT entry, not a conflict"
    )
    assert result.intraday_conflict is False
    assert result.confidence > 0.55


async def test_direction_engine_vetoes_bullish_when_intraday_tape_is_bearish():
    """Structural uptrend + red tape today → NEUTRAL veto, not BULLISH.

    Score breakdown:
      Daily  : bullish=3 per symbol (last>sma20, sma5>sma20, 5d_return>+1%)
      Intraday: bearish=2 per symbol (down -1.2% vs prev_close), bullish=0
    Totals  : bullish_score=6, bearish_score=4 → structural BULLISH fires.
    Veto    : intraday_bearish_total(4) > intraday_bullish_total(0) → NEUTRAL.
    """
    broker = AsyncMock()
    # Strongly rising bars — all three daily bullish signals fire
    broker.get_bars = AsyncMock(
        side_effect=[
            [_make_bar("SPY", 540 + i * 2, 25 - i) for i in range(25)],  # 540→588
            [_make_bar("QQQ", 450 + i * 2, 25 - i) for i in range(25)],  # 450→498
        ]
    )
    # Snapshots: both down ~1.2% on the day, open/range kept neutral
    broker.get_snapshots = AsyncMock(
        return_value={
            "SPY": BrokerSnapshot(
                symbol="SPY",
                last=583.0,
                bid=582.9,
                ask=583.1,
                volume=2_000_000,
                prev_close=590.0,  # -1.2% intraday — red tape
                day_open=583.0,  # open_change=0 → no score
                day_high=592.0,
                day_low=579.0,  # range_loc=0.31 > 0.25 → no score
            ),
            "QQQ": BrokerSnapshot(
                symbol="QQQ",
                last=494.0,
                bid=493.9,
                ask=494.1,
                volume=2_000_000,
                prev_close=500.0,  # -1.2% intraday — red tape
                day_open=494.0,  # open_change=0 → no score
                day_high=502.0,
                day_low=490.0,  # range_loc=0.33 > 0.25 → no score
            ),
        }
    )
    engine = DirectionEngine(broker)

    result = await engine.assess()

    assert (
        result.bias == MarketBias.NEUTRAL
    ), "Structurally bullish market with bearish intraday tape must return NEUTRAL"
    assert any("conflicts with" in r for r in result.reasons)
