from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock

from config.settings import settings
from core.models import OptionType
from data.brokers.base import BrokerBar, BrokerSnapshot, OptionContract, OptionSnapshot
from engines.options.direction import DirectionEngine
from engines.options.exits import ExitStrategy
from engines.options.models import DirectionDecision, FilterThresholds, MarketBias
from engines.options.monitoring import MonitoringEngine
from engines.options.scanning import (
    ScanFilterEngine,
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


async def test_scan_filter_engine_keeps_only_liquid_put_contracts():
    broker = AsyncMock()
    broker.get_snapshots = AsyncMock(
        return_value={
            "NVDA": BrokerSnapshot(
                symbol="NVDA", last=120.0, bid=119.9, ask=120.1, volume=2_000_000
            ),
        }
    )
    broker.get_bars = AsyncMock(
        return_value=[_make_bar("NVDA", 160 - i, 60 - i) for i in range(60)]
    )
    broker.get_option_chain = AsyncMock(
        return_value=[
            OptionSnapshot(
                contract=OptionContract(
                    underlying="NVDA",
                    contract_id="NVDA260417P00115000",
                    expiry=date.today() + timedelta(days=14),
                    strike=115.0,
                    right="P",
                ),
                bid=2.4,
                ask=2.6,
                volume=500,
                open_interest=2_000,
                delta=-0.41,
            ),
            OptionSnapshot(
                contract=OptionContract(
                    underlying="NVDA",
                    contract_id="NVDA260417P00100000",
                    expiry=date.today() + timedelta(days=2),
                    strike=100.0,
                    right="P",
                ),
                bid=1.0,
                ask=1.8,
                volume=10,
                open_interest=50,
                delta=-0.10,
            ),
        ]
    )
    engine = ScanFilterEngine(broker, thresholds=FilterThresholds(max_iv_over_hv=0.0))
    direction = DirectionDecision(bias=MarketBias.BEARISH, confidence=0.9, reasons=["market weak"])

    result = await engine.scan(["NVDA"], direction)

    assert len(result.candidates) == 1
    assert result.candidates[0].contract.contract_id == "NVDA260417P00115000"


async def test_scan_filter_engine_reranks_accepted_contracts_by_option_economics():
    broker = AsyncMock()
    broker.get_snapshots = AsyncMock(
        return_value={
            "NVDA": BrokerSnapshot(
                symbol="NVDA",
                last=120.0,
                bid=119.9,
                ask=120.1,
                volume=2_000_000,
                prev_close=118.0,
            ),
        }
    )
    broker.get_bars = AsyncMock(
        return_value=[_make_bar("NVDA", 100 + i * 0.6, 60 - i) for i in range(60)]
    )
    broker.get_option_chain = AsyncMock(
        return_value=[
            OptionSnapshot(
                contract=OptionContract(
                    underlying="NVDA",
                    contract_id="NVDA260417C00120000",
                    expiry=date.today() + timedelta(days=14),
                    strike=120.0,
                    right="C",
                ),
                bid=5.50,
                ask=6.00,
                volume=500,
                open_interest=3_500,
                iv=0.40,
                delta=0.40,
                theta=-0.18,
            ),
            OptionSnapshot(
                contract=OptionContract(
                    underlying="NVDA",
                    contract_id="NVDA260417C00125000",
                    expiry=date.today() + timedelta(days=14),
                    strike=125.0,
                    right="C",
                ),
                bid=2.90,
                ask=3.00,
                volume=180,
                open_interest=800,
                iv=0.25,
                delta=0.46,
                theta=-0.05,
            ),
        ]
    )
    engine = ScanFilterEngine(broker, thresholds=FilterThresholds(max_iv_over_hv=0.0))
    direction = DirectionDecision(
        bias=MarketBias.BULLISH, confidence=0.9, reasons=["market strong"]
    )

    original_min_ev = settings.option_ev.min_ev_proxy_dollars
    original_min_ratio = settings.option_ev.min_ev_proxy_premium_ratio
    settings.option_ev.min_ev_proxy_dollars = 0.0
    settings.option_ev.min_ev_proxy_premium_ratio = 0.0
    try:
        result = await engine.scan(["NVDA"], direction)
    finally:
        settings.option_ev.min_ev_proxy_dollars = original_min_ev
        settings.option_ev.min_ev_proxy_premium_ratio = original_min_ratio

    assert len(result.candidates) == 2
    assert result.candidates[0].contract.contract_id == "NVDA260417C00125000"
    assert result.candidates[0].score > result.candidates[1].score
    assert (
        result.candidates[0].metrics["premium_to_move_ratio"]
        < result.candidates[1].metrics["premium_to_move_ratio"]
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


async def test_scan_filter_engine_rejects_calls_when_underlying_setup_is_weak():
    broker = AsyncMock()
    broker.get_snapshots = AsyncMock(
        return_value={
            "AAPL": BrokerSnapshot(
                symbol="AAPL", last=120.0, bid=119.9, ask=120.1, volume=2_500_000
            ),
        }
    )
    broker.get_bars = AsyncMock(
        return_value=[_make_bar("AAPL", 150 - i, 60 - i) for i in range(60)]
    )
    broker.get_option_chain = AsyncMock(
        return_value=[
            OptionSnapshot(
                contract=OptionContract(
                    underlying="AAPL",
                    contract_id="AAPL260417C00120000",
                    expiry=date.today() + timedelta(days=14),
                    strike=120.0,
                    right="C",
                ),
                bid=2.4,
                ask=2.5,
                volume=500,
                open_interest=2_000,
                delta=0.41,
            ),
        ]
    )
    engine = ScanFilterEngine(broker)
    direction = DirectionDecision(
        bias=MarketBias.BULLISH, confidence=0.9, reasons=["market strong"]
    )

    result = await engine.scan(["AAPL"], direction)

    assert result.candidates == []
    assert "AAPL" in result.rejected


async def test_scan_filter_engine_does_not_apply_hard_intraday_volume_gate_to_iex_snapshots():
    broker = AsyncMock()
    broker.get_snapshots = AsyncMock(
        return_value={
            "TSLA": BrokerSnapshot(
                symbol="TSLA",
                last=380.0,
                bid=379.9,
                ask=380.1,
                volume=50_000,
                source="alpaca:iex",
            ),
        }
    )
    broker.get_bars = AsyncMock(
        return_value=[_make_bar("TSLA", 450 - i, 60 - i) for i in range(60)]
    )
    broker.get_option_chain = AsyncMock(
        return_value=[
            OptionSnapshot(
                contract=OptionContract(
                    underlying="TSLA",
                    contract_id="TSLA260417P00370000",
                    expiry=date.today() + timedelta(days=14),
                    strike=370.0,
                    right="P",
                ),
                bid=5.9,
                ask=6.1,
                volume=500,
                open_interest=2_000,
                delta=-0.41,
            ),
        ]
    )
    engine = ScanFilterEngine(broker)
    direction = DirectionDecision(bias=MarketBias.BEARISH, confidence=0.9, reasons=["market weak"])

    result = await engine.scan(["TSLA"], direction)

    assert len(result.candidates) == 1
    assert result.candidates[0].ticker == "TSLA"


async def test_scan_filter_engine_intraday_bullish_reversal_can_pass_setup():
    broker = AsyncMock()
    daily_closes = [100 + i for i in range(55)] + [148, 144, 140, 136, 132]
    broker.get_snapshots = AsyncMock(
        return_value={
            "AAPL": BrokerSnapshot(
                symbol="AAPL",
                last=145.0,
                bid=144.9,
                ask=145.1,
                volume=40_000,
                source="alpaca:iex",
                day_open=135.0,
                day_high=146.0,
                day_low=134.0,
                prev_close=132.0,
            ),
        }
    )
    broker.get_bars = AsyncMock(
        return_value=[
            _make_bar("AAPL", close, len(daily_closes) - index)
            for index, close in enumerate(daily_closes)
        ]
    )
    broker.get_option_chain = AsyncMock(
        return_value=[
            OptionSnapshot(
                contract=OptionContract(
                    underlying="AAPL",
                    contract_id="AAPL260417C00145000",
                    expiry=date.today() + timedelta(days=14),
                    strike=145.0,
                    right="C",
                ),
                bid=2.4,
                ask=2.6,
                volume=500,
                open_interest=2_000,
                delta=0.41,
            ),
        ]
    )
    engine = ScanFilterEngine(broker)
    direction = DirectionDecision(
        bias=MarketBias.BULLISH, confidence=0.9, reasons=["market strong"]
    )

    result = await engine.scan(["AAPL"], direction)

    assert len(result.candidates) == 1
    assert result.candidates[0].ticker == "AAPL"


async def test_scan_filter_engine_keeps_standard_volume_floor_for_non_iex_snapshots():
    broker = AsyncMock()
    broker.get_snapshots = AsyncMock(
        return_value={
            "TSLA": BrokerSnapshot(
                symbol="TSLA",
                last=380.0,
                bid=379.9,
                ask=380.1,
                volume=500_000,
                source="alpaca:sip",
            ),
        }
    )
    broker.get_bars = AsyncMock(
        return_value=[_make_bar("TSLA", 450 - i, 60 - i) for i in range(60)]
    )
    broker.get_option_chain = AsyncMock(return_value=[])
    engine = ScanFilterEngine(broker)
    direction = DirectionDecision(bias=MarketBias.BEARISH, confidence=0.9, reasons=["market weak"])

    result = await engine.scan(["TSLA"], direction)

    assert result.candidates == []
    assert result.rejected["TSLA"] == ["underlying volume too low"]


async def test_scan_filter_engine_does_not_treat_missing_open_interest_as_zero():
    broker = AsyncMock()
    broker.get_snapshots = AsyncMock(
        return_value={
            "NVDA": BrokerSnapshot(
                symbol="NVDA", last=120.0, bid=119.9, ask=120.1, volume=2_000_000
            ),
        }
    )
    broker.get_bars = AsyncMock(
        return_value=[_make_bar("NVDA", 160 - i, 60 - i) for i in range(60)]
    )
    broker.get_option_chain = AsyncMock(
        return_value=[
            OptionSnapshot(
                contract=OptionContract(
                    underlying="NVDA",
                    contract_id="NVDA260417P00115000",
                    expiry=date.today() + timedelta(days=14),
                    strike=115.0,
                    right="P",
                ),
                bid=2.4,
                ask=2.6,
                volume=500,
                open_interest=None,
                delta=-0.41,
            ),
        ]
    )
    engine = ScanFilterEngine(broker)
    direction = DirectionDecision(bias=MarketBias.BEARISH, confidence=0.9, reasons=["market weak"])

    result = await engine.scan(["NVDA"], direction)

    assert len(result.candidates) == 1
    assert result.candidates[0].ticker == "NVDA"


async def test_scan_filter_engine_reports_contract_filter_breakdown():
    broker = AsyncMock()
    broker.get_snapshots = AsyncMock(
        return_value={
            "TSLA": BrokerSnapshot(
                symbol="TSLA",
                last=380.0,
                bid=379.9,
                ask=380.1,
                volume=500_000,
                source="alpaca:iex",
            ),
        }
    )
    broker.get_bars = AsyncMock(
        return_value=[_make_bar("TSLA", 450 - i, 60 - i) for i in range(60)]
    )
    broker.get_option_chain = AsyncMock(
        return_value=[
            OptionSnapshot(
                contract=OptionContract(
                    underlying="TSLA",
                    contract_id="TSLA260401P00370000",
                    expiry=date.today() + timedelta(days=2),
                    strike=370.0,
                    right="P",
                ),
                bid=2.0,
                ask=2.2,
                volume=500,
                open_interest=2_000,
                delta=-0.41,
            ),
            OptionSnapshot(
                contract=OptionContract(
                    underlying="TSLA",
                    contract_id="TSLA260417P00350000",
                    expiry=date.today() + timedelta(days=14),
                    strike=350.0,
                    right="P",
                ),
                bid=2.0,
                ask=2.2,
                volume=500,
                open_interest=2_000,
                delta=-0.10,
            ),
            OptionSnapshot(
                contract=OptionContract(
                    underlying="TSLA",
                    contract_id="TSLA260417P00360000",
                    expiry=date.today() + timedelta(days=14),
                    strike=360.0,
                    right="P",
                ),
                bid=2.0,
                ask=2.2,
                volume=500,
                open_interest=100,
                delta=-0.40,
            ),
        ]
    )
    engine = ScanFilterEngine(
        broker,
        thresholds=FilterThresholds(
            min_underlying_volume=1_000_000, min_underlying_volume_iex=250_000
        ),
    )
    direction = DirectionDecision(bias=MarketBias.BEARISH, confidence=0.9, reasons=["market weak"])

    result = await engine.scan(["TSLA"], direction)

    assert result.candidates == []
    assert result.rejected["TSLA"][0].startswith("no contracts passed options filters")
    assert "dte=1" in result.rejected["TSLA"][0]
    assert "delta=1" in result.rejected["TSLA"][0]
    assert "open_interest=1" in result.rejected["TSLA"][0]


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


async def test_scan_filter_rejects_put_candidate_when_stock_is_up_intraday():
    """PUT entry rejected when the stock itself is up on the day.

    Even if the overall market direction is bearish, a PUT on a stock that
    is rallying today will bleed premium while waiting for direction.
    """
    broker = AsyncMock()
    broker.get_snapshots = AsyncMock(
        return_value={
            "MSFT": BrokerSnapshot(
                symbol="MSFT",
                last=392.0,
                bid=391.9,
                ask=392.1,
                volume=2_000_000,
                prev_close=385.0,  # MSFT +1.8% today — tape not confirming PUT
            ),
        }
    )
    # Declining bars (structurally bearish individual stock)
    broker.get_bars = AsyncMock(
        return_value=[_make_bar("MSFT", 420 - i, 60 - i) for i in range(60)]
    )
    broker.get_option_chain = AsyncMock(
        return_value=[
            OptionSnapshot(
                contract=OptionContract(
                    underlying="MSFT",
                    contract_id="MSFT260402P00380000",
                    expiry=date.today() + timedelta(days=10),
                    strike=380.0,
                    right="P",
                ),
                bid=5.4,
                ask=5.7,
                volume=500,
                open_interest=2_000,
                delta=-0.41,
            ),
        ]
    )
    engine = ScanFilterEngine(broker)
    direction = DirectionDecision(bias=MarketBias.BEARISH, confidence=0.9, reasons=["market weak"])

    result = await engine.scan(["MSFT"], direction)

    assert result.candidates == []
    assert "MSFT" in result.rejected
    assert any("up" in reason for reason in result.rejected["MSFT"])


async def test_scan_filter_rejects_call_candidate_when_stock_is_down_intraday():
    """CALL entry rejected when the stock is down on the day."""
    broker = AsyncMock()
    broker.get_snapshots = AsyncMock(
        return_value={
            "AAPL": BrokerSnapshot(
                symbol="AAPL",
                last=195.0,
                bid=194.9,
                ask=195.1,
                volume=2_000_000,
                prev_close=200.0,  # AAPL -2.5% today — tape not confirming CALL
            ),
        }
    )
    # Rising bars (structurally bullish)
    broker.get_bars = AsyncMock(
        return_value=[_make_bar("AAPL", 180 + i, 60 - i) for i in range(60)]
    )
    broker.get_option_chain = AsyncMock(
        return_value=[
            OptionSnapshot(
                contract=OptionContract(
                    underlying="AAPL",
                    contract_id="AAPL260402C00200000",
                    expiry=date.today() + timedelta(days=10),
                    strike=200.0,
                    right="C",
                ),
                bid=3.4,
                ask=3.6,
                volume=500,
                open_interest=2_000,
                delta=0.41,
            ),
        ]
    )
    engine = ScanFilterEngine(broker)
    direction = DirectionDecision(
        bias=MarketBias.BULLISH, confidence=0.9, reasons=["market strong"]
    )

    result = await engine.scan(["AAPL"], direction)

    assert result.candidates == []
    assert "AAPL" in result.rejected
    assert any("down" in reason for reason in result.rejected["AAPL"])


async def test_scan_filter_allows_put_when_stock_is_flat_intraday():
    """PUT is allowed when stock is flat (within ±0.5%) — only hard intraday moves block."""
    broker = AsyncMock()
    broker.get_snapshots = AsyncMock(
        return_value={
            "MSFT": BrokerSnapshot(
                symbol="MSFT",
                last=382.0,
                bid=381.9,
                ask=382.1,
                volume=2_000_000,
                prev_close=381.0,  # +0.26% — within flat threshold, gate should not fire
            ),
        }
    )
    broker.get_bars = AsyncMock(
        return_value=[_make_bar("MSFT", 420 - i, 60 - i) for i in range(60)]
    )
    broker.get_option_chain = AsyncMock(
        return_value=[
            OptionSnapshot(
                contract=OptionContract(
                    underlying="MSFT",
                    contract_id="MSFT260402P00375000",
                    expiry=date.today() + timedelta(days=10),
                    strike=375.0,
                    right="P",
                ),
                bid=5.4,
                ask=5.7,
                volume=500,
                open_interest=2_000,
                delta=-0.41,
            ),
        ]
    )
    engine = ScanFilterEngine(broker)
    direction = DirectionDecision(bias=MarketBias.BEARISH, confidence=0.9, reasons=["market weak"])

    result = await engine.scan(["MSFT"], direction)

    assert (
        len(result.candidates) == 1
    ), "Flat intraday move (+0.26%) should not block a PUT — only confirmed up moves do"
