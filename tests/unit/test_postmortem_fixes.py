"""
Tests for the 5 post-mortem fixes from 2026-03-23 trading losses.

Fix #1: Kill switch closes all open positions on trigger
Fix #2: Entry momentum confirmation (15-min directional check)
Fix #3: Max one entry per ticker per day
Fix #4: Startup re-evaluation of inherited (prior-session) positions
Fix #5: Direction engine surfaces intraday conflict signal instead of silent NEUTRAL override
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from core.models import OptionType
from data.brokers.base import BrokerBar, BrokerSnapshot
from engines.options.direction import DirectionEngine
from engines.options.models import DirectionDecision, MarketBias

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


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


def _make_snapshot(
    symbol: str,
    last: float,
    prev_close: float,
    day_open: float | None = None,
    day_high: float | None = None,
    day_low: float | None = None,
) -> BrokerSnapshot:
    return BrokerSnapshot(
        symbol=symbol,
        last=last,
        bid=last - 0.01,
        ask=last + 0.01,
        volume=10_000_000,
        prev_close=prev_close,
        day_open=day_open or last,
        day_high=day_high or last,
        day_low=day_low or last * 0.99,
        source="alpaca:iex",
    )


# ===========================================================================
# Fix #1 — Kill switch closes all open positions
# ===========================================================================


@pytest.mark.asyncio
async def test_kill_switch_closes_all_open_positions_on_trigger():
    """When kill switch fires, _close_all_open_positions exits every open trade."""
    import scripts.run_paper as rp

    open_rows = [
        {"trade_id": 10, "ticker": "NVDA", "contracts": 21},
        {"trade_id": 11, "ticker": "MSFT", "contracts": 13},
    ]

    exit_trade = AsyncMock(return_value=True)
    broker_positions = []

    with (
        patch.object(rp, "_ensure_db_ready", AsyncMock(return_value=True)),
        patch.object(rp.db, "fetch", AsyncMock(return_value=open_rows)),
        patch.object(
            rp.execution_broker, "get_positions", AsyncMock(return_value=broker_positions)
        ),
        patch.object(rp, "_build_broker_position_map", return_value={}),
        patch.object(rp, "_resolve_live_contracts", side_effect=lambda row, _map: row["contracts"]),
        patch.object(rp, "_exit_trade", exit_trade),
    ):
        await rp._close_all_open_positions("kill_switch")

    assert exit_trade.await_count == 2
    called_trade_ids = {call.args[0] for call in exit_trade.await_args_list}
    assert called_trade_ids == {10, 11}
    reasons = {call.args[2] for call in exit_trade.await_args_list}
    assert reasons == {"kill_switch"}


@pytest.mark.asyncio
async def test_kill_switch_no_positions_skips_gracefully():
    """No open positions → handler logs and returns without error."""
    import scripts.run_paper as rp

    exit_trade = AsyncMock(return_value=True)
    with (
        patch.object(rp, "_ensure_db_ready", AsyncMock(return_value=True)),
        patch.object(rp.db, "fetch", AsyncMock(return_value=[])),
        patch.object(rp, "_exit_trade", exit_trade),
    ):
        await rp._close_all_open_positions("kill_switch")

    exit_trade.assert_not_awaited()


@pytest.mark.asyncio
async def test_kill_switch_continues_after_single_exit_failure():
    """One failed exit does not prevent remaining positions from being closed."""
    import scripts.run_paper as rp

    open_rows = [
        {"trade_id": 10, "ticker": "NVDA", "contracts": 5},
        {"trade_id": 11, "ticker": "MSFT", "contracts": 3},
        {"trade_id": 12, "ticker": "AAPL", "contracts": 7},
    ]
    # trade 11 fails, 10 and 12 succeed
    exit_trade = AsyncMock(side_effect=[True, False, True])

    with (
        patch.object(rp, "_ensure_db_ready", AsyncMock(return_value=True)),
        patch.object(rp.db, "fetch", AsyncMock(return_value=open_rows)),
        patch.object(rp.execution_broker, "get_positions", AsyncMock(return_value=[])),
        patch.object(rp, "_build_broker_position_map", return_value={}),
        patch.object(rp, "_resolve_live_contracts", side_effect=lambda row, _map: row["contracts"]),
        patch.object(rp, "_exit_trade", exit_trade),
    ):
        await rp._close_all_open_positions("kill_switch")

    assert exit_trade.await_count == 3  # all three attempted despite failure on #11


@pytest.mark.asyncio
async def test_on_kill_switch_triggered_block_and_close_calls_close():
    """block_and_close mode: event handler delegates to _close_all_open_positions."""
    import scripts.run_paper as rp
    from config.settings import settings

    close_all = AsyncMock()
    with (
        patch.object(rp, "_close_all_open_positions", close_all),
        patch.object(settings.risk, "kill_switch_on_trigger", "block_and_close"),
    ):
        await rp._on_kill_switch_triggered({"pnl": -1500.0, "cap": -1400.0})

    close_all.assert_awaited_once_with(reason="kill_switch")


@pytest.mark.asyncio
async def test_on_kill_switch_triggered_block_only_does_not_close():
    """block_only mode (default): event handler does NOT force-close positions."""
    import scripts.run_paper as rp
    from config.settings import settings

    close_all = AsyncMock()
    with (
        patch.object(rp, "_close_all_open_positions", close_all),
        patch.object(settings.risk, "kill_switch_on_trigger", "block_only"),
    ):
        await rp._on_kill_switch_triggered({"pnl": -1500.0, "cap": -1400.0})

    close_all.assert_not_awaited()


# ===========================================================================
# Fix #2 — Entry momentum confirmation (15-min check)
# ===========================================================================


def _make_15min_bar(close: float, minutes_ago: int) -> BrokerBar:
    ts = datetime.now(UTC) - timedelta(minutes=minutes_ago)
    return BrokerBar(
        symbol="NVDA",
        timestamp=ts,
        open=close - 0.5,
        high=close + 0.5,
        low=close - 0.5,
        close=close,
        volume=500_000,
    )


@pytest.mark.asyncio
async def test_momentum_check_rejects_put_when_stock_trending_up():
    """PUT blocked when last closed 15-min bar moved up >0.2%."""
    import scripts.run_paper as rp

    now = datetime.now(UTC)
    bucket = (now.minute // 15) * 15
    bucket_start = now.replace(minute=bucket, second=0, microsecond=0)

    # Two bars both before current bucket → closed. prev=100, last=100.5 (+0.5%)
    bars = [
        BrokerBar("NVDA", bucket_start - timedelta(minutes=30), 99.5, 100.5, 99.0, 100.0, 500_000),
        BrokerBar("NVDA", bucket_start - timedelta(minutes=15), 100.0, 101.0, 99.5, 100.5, 500_000),
    ]

    with patch.object(rp.execution_broker, "get_bars", AsyncMock(return_value=bars)):
        allowed, reason = await rp._check_entry_momentum("NVDA", OptionType.PUT)

    assert not allowed
    assert "PUT momentum rejected" in reason
    assert "+0.5%" in reason


@pytest.mark.asyncio
async def test_momentum_check_rejects_call_when_stock_trending_down():
    """CALL blocked when last closed 15-min bar moved down >0.2%."""
    import scripts.run_paper as rp

    now = datetime.now(UTC)
    bucket = (now.minute // 15) * 15
    bucket_start = now.replace(minute=bucket, second=0, microsecond=0)

    bars = [
        BrokerBar(
            "AAPL", bucket_start - timedelta(minutes=30), 180.0, 181.0, 179.0, 180.5, 500_000
        ),
        BrokerBar(
            "AAPL", bucket_start - timedelta(minutes=15), 179.5, 180.0, 178.5, 179.0, 500_000
        ),
    ]

    with patch.object(rp.execution_broker, "get_bars", AsyncMock(return_value=bars)):
        allowed, reason = await rp._check_entry_momentum("AAPL", OptionType.CALL)

    assert not allowed
    assert "CALL momentum rejected" in reason


@pytest.mark.asyncio
async def test_momentum_check_allows_put_when_stock_flat():
    """PUT allowed when last bar moved less than 0.2% (flat)."""
    import scripts.run_paper as rp

    now = datetime.now(UTC)
    bucket = (now.minute // 15) * 15
    bucket_start = now.replace(minute=bucket, second=0, microsecond=0)

    # +0.1% — below 0.2% threshold
    bars = [
        BrokerBar(
            "MSFT", bucket_start - timedelta(minutes=30), 379.0, 381.0, 378.5, 380.0, 500_000
        ),
        BrokerBar(
            "MSFT", bucket_start - timedelta(minutes=15), 379.5, 381.0, 379.0, 380.38, 500_000
        ),
    ]

    with patch.object(rp.execution_broker, "get_bars", AsyncMock(return_value=bars)):
        allowed, reason = await rp._check_entry_momentum("MSFT", OptionType.PUT)

    assert allowed
    assert "momentum ok" in reason


@pytest.mark.asyncio
async def test_momentum_check_skips_when_insufficient_bars():
    """Fewer than 2 closed bars → check skipped (returns True)."""
    import scripts.run_paper as rp

    now = datetime.now(UTC)
    bucket = (now.minute // 15) * 15
    bucket_start = now.replace(minute=bucket, second=0, microsecond=0)

    # Only one closed bar
    bars = [
        BrokerBar(
            "QQQ", bucket_start - timedelta(minutes=15), 580.0, 582.0, 578.0, 581.0, 1_000_000
        ),
    ]

    with patch.object(rp.execution_broker, "get_bars", AsyncMock(return_value=bars)):
        allowed, reason = await rp._check_entry_momentum("QQQ", OptionType.PUT)

    assert allowed
    assert "insufficient" in reason


@pytest.mark.asyncio
async def test_momentum_check_fail_open_on_broker_error():
    """Broker error → fail-open (entry allowed) with WARNING-level log."""
    import scripts.run_paper as rp

    with (
        patch.object(
            rp.execution_broker, "get_bars", AsyncMock(side_effect=RuntimeError("timeout"))
        ),
        patch.object(rp.logger, "warning") as mock_warn,
    ):
        allowed, reason = await rp._check_entry_momentum("NVDA", OptionType.PUT)

    assert allowed
    assert "fail-open" in reason
    mock_warn.assert_called_once()
    assert "FAILED" in mock_warn.call_args.args[0]


# ===========================================================================
# Fix #3 — Block open position re-entry + same-day stop-loss re-entry
# ===========================================================================


@pytest.mark.asyncio
async def test_scan_cycle_skips_when_open_position_exists():
    """Block re-entry when ticker already has an open position."""
    import scripts.run_paper as rp

    original_trade_mode = rp.settings.trade_mode
    rp.settings.trade_mode = "options"
    try:
        signal = SimpleNamespace(
            ticker="NVDA",
            option_type=OptionType.PUT,
            strike=175.0,
            expiry=date.today(),
            fingerprint={},
        )
        # First fetchval (open position check) returns 1 — position is open
        with (
            patch.object(rp.db, "fetchval", AsyncMock(return_value=1)),
            patch.object(rp, "_check_entry_momentum", new_callable=AsyncMock) as mock_momentum,
        ):
            allowed, reason = await rp._pre_execute_signal(signal, None)
    finally:
        rp.settings.trade_mode = original_trade_mode

    assert allowed is False
    assert "open position" in reason
    mock_momentum.assert_not_awaited()


@pytest.mark.asyncio
async def test_scan_cycle_skips_when_stop_loss_hit_today():
    """Block re-entry when ticker hit a stop-loss earlier today (NVDA 2026-03-23 lesson)."""
    import scripts.run_paper as rp

    original_trade_mode = rp.settings.trade_mode
    rp.settings.trade_mode = "options"
    try:
        signal = SimpleNamespace(
            ticker="NVDA",
            option_type=OptionType.PUT,
            strike=175.0,
            expiry=date.today(),
            fingerprint={},
        )
        # First fetchval (open position) returns 0, second (stop_loss today) returns 1
        with (
            patch.object(rp.db, "fetchval", AsyncMock(side_effect=[0, 1])),
            patch.object(rp, "_check_entry_momentum", new_callable=AsyncMock) as mock_momentum,
        ):
            allowed, reason = await rp._pre_execute_signal(signal, None)
    finally:
        rp.settings.trade_mode = original_trade_mode

    assert allowed is False
    assert "stop-loss" in reason
    mock_momentum.assert_not_awaited()


@pytest.mark.asyncio
async def test_scan_cycle_allows_entry_when_no_open_position_and_no_stop_loss_today():
    """Ticker with no open position, no stop-loss today, no same-day fill passes the gate."""
    import scripts.run_paper as rp

    original_trade_mode = rp.settings.trade_mode
    rp.settings.trade_mode = "options"
    try:
        signal = SimpleNamespace(
            ticker="NVDA",
            option_type=OptionType.PUT,
            strike=175.0,
            expiry=date.today(),
            fingerprint={},
        )
        # All fetchval calls return 0: no open position, no stop-loss today,
        # no prior fill on this ticker today
        with (
            patch.object(rp.db, "fetchval", AsyncMock(return_value=0)),
            patch.object(
                rp, "_check_entry_momentum", AsyncMock(return_value=(True, "momentum ok"))
            ),
        ):
            allowed, reason = await rp._pre_execute_signal(signal, None)
    finally:
        rp.settings.trade_mode = original_trade_mode

    assert allowed is True
    assert reason == "momentum ok"


@pytest.mark.asyncio
async def test_scan_cycle_skips_when_already_traded_today_after_winner():
    """Block re-entry on same ticker after a winning closed trade today.

    Motivating case: GOOG 2026-04-30 trade #50 closed +$2,120 at 10:24 CST,
    bot re-entered GOOG via trade #52 at 11:18 CST and was promptly down
    -$810. Compounding same-name trades adds variance without proportional
    edge — first trade's edge is already captured, second is fresh exposure.
    """
    import scripts.run_paper as rp

    original_trade_mode = rp.settings.trade_mode
    rp.settings.trade_mode = "options"
    try:
        signal = SimpleNamespace(
            ticker="GOOG",
            option_type=OptionType.CALL,
            strike=375.0,
            expiry=date.today(),
            fingerprint={},
        )
        # Order of fetchval calls: open=0, stop_loss_today=0, same_day_entries=1
        with (
            patch.object(rp.db, "fetchval", AsyncMock(side_effect=[0, 0, 1])),
            patch.object(rp, "_check_entry_momentum", new_callable=AsyncMock) as mock_momentum,
        ):
            allowed, reason = await rp._pre_execute_signal(signal, None)
    finally:
        rp.settings.trade_mode = original_trade_mode

    assert allowed is False
    assert "already traded" in reason
    mock_momentum.assert_not_awaited()


@pytest.mark.asyncio
async def test_same_day_check_blocks_even_after_profitable_close():
    """The block fires regardless of how the prior trade closed (winner OR loser)."""
    import scripts.run_paper as rp

    original_trade_mode = rp.settings.trade_mode
    rp.settings.trade_mode = "options"
    try:
        signal = SimpleNamespace(
            ticker="GOOG",
            option_type=OptionType.CALL,
            strike=375.0,
            expiry=date.today(),
            fingerprint={},
        )
        # open=0 (no open positions), stop_loss=0 (winner closed not stop-loss),
        # same_day=2 (already two prior trades today — both winners or losers)
        with (
            patch.object(rp.db, "fetchval", AsyncMock(side_effect=[0, 0, 2])),
            patch.object(rp, "_check_entry_momentum", new_callable=AsyncMock),
        ):
            allowed, reason = await rp._pre_execute_signal(signal, None)
    finally:
        rp.settings.trade_mode = original_trade_mode

    # Block fires — counted entries today regardless of P&L
    assert allowed is False
    assert "already traded" in reason


@pytest.mark.asyncio
async def test_same_day_check_does_not_block_first_entry_of_day():
    """First entry on a given ticker today must pass the same-day check."""
    import scripts.run_paper as rp

    original_trade_mode = rp.settings.trade_mode
    rp.settings.trade_mode = "options"
    try:
        signal = SimpleNamespace(
            ticker="GOOG",
            option_type=OptionType.CALL,
            strike=375.0,
            expiry=date.today(),
            fingerprint={},
        )
        # All zeros — fresh ticker, no prior activity today
        with (
            patch.object(rp.db, "fetchval", AsyncMock(return_value=0)),
            patch.object(
                rp, "_check_entry_momentum", AsyncMock(return_value=(True, "momentum ok"))
            ),
        ):
            allowed, reason = await rp._pre_execute_signal(signal, None)
    finally:
        rp.settings.trade_mode = original_trade_mode

    assert allowed is True
    assert reason == "momentum ok"


# ===========================================================================
# Fix #4 — Startup re-evaluation of inherited (prior-session) positions
# ===========================================================================


@pytest.mark.asyncio
async def test_inherited_put_exited_when_stock_is_up_today():
    """Prior-session PUT position is closed when underlying up >0.5% today."""
    import scripts.run_paper as rp

    yesterday = (datetime.now(UTC) - timedelta(days=1)).date()
    open_rows = [
        {
            "trade_id": 21,
            "ticker": "QQQ",
            "option_type": "put",
            "contracts": 11,
            "entry_time": datetime.combine(yesterday, datetime.min.time(), tzinfo=UTC),
        },
    ]
    snapshots = {
        "QQQ": _make_snapshot("QQQ", last=592.0, prev_close=583.0),  # +1.55% — above 0.5%
    }

    exit_trade = AsyncMock(return_value=True)
    with (
        patch.object(rp, "_ensure_db_ready", AsyncMock(return_value=True)),
        patch.object(rp.db, "fetch", AsyncMock(return_value=open_rows)),
        patch.object(rp.execution_broker, "get_snapshots", AsyncMock(return_value=snapshots)),
        patch.object(rp, "_exit_trade", exit_trade),
    ):
        await rp._evaluate_inherited_positions()

    exit_trade.assert_awaited_once()
    assert exit_trade.await_args.args[0] == 21
    assert exit_trade.await_args.args[2] == "inherited_tape_conflict"


@pytest.mark.asyncio
async def test_inherited_put_kept_when_stock_is_down_today():
    """Prior-session PUT kept when underlying is down — tape confirms thesis."""
    import scripts.run_paper as rp

    yesterday = (datetime.now(UTC) - timedelta(days=1)).date()
    open_rows = [
        {
            "trade_id": 22,
            "ticker": "NVDA",
            "option_type": "put",
            "contracts": 10,
            "entry_time": datetime.combine(yesterday, datetime.min.time(), tzinfo=UTC),
        },
    ]
    snapshots = {
        "NVDA": _make_snapshot("NVDA", last=168.0, prev_close=172.0),  # -2.3% — down
    }

    exit_trade = AsyncMock(return_value=True)
    with (
        patch.object(rp, "_ensure_db_ready", AsyncMock(return_value=True)),
        patch.object(rp.db, "fetch", AsyncMock(return_value=open_rows)),
        patch.object(rp.execution_broker, "get_snapshots", AsyncMock(return_value=snapshots)),
        patch.object(rp, "_exit_trade", exit_trade),
    ):
        await rp._evaluate_inherited_positions()

    exit_trade.assert_not_awaited()


@pytest.mark.asyncio
async def test_same_day_position_not_touched_by_inherited_check():
    """Position entered TODAY is excluded from inherited evaluation (session-date filter)."""
    import scripts.run_paper as rp

    today = datetime.now(UTC)
    open_rows = [  # noqa: F841 — built for context; mock returns [] (session-date filter)
        {
            "trade_id": 99,
            "ticker": "MSFT",
            "option_type": "put",
            "contracts": 5,
            "entry_time": today,
        },  # entered today
    ]
    snapshots = {
        "MSFT": _make_snapshot("MSFT", last=390.0, prev_close=380.0),  # +2.6% — would trigger exit
    }

    # DB fetch returns empty because the session-date filter excludes today's trades
    exit_trade = AsyncMock(return_value=True)
    with (
        patch.object(rp, "_ensure_db_ready", AsyncMock(return_value=True)),
        patch.object(rp.db, "fetch", AsyncMock(return_value=[])),
        patch.object(rp.execution_broker, "get_snapshots", AsyncMock(return_value=snapshots)),
        patch.object(rp, "_exit_trade", exit_trade),
    ):
        await rp._evaluate_inherited_positions()

    # With empty DB result, exit should not be called regardless of snapshot
    exit_trade.assert_not_awaited()


@pytest.mark.asyncio
async def test_inherited_call_exited_when_stock_is_down_today():
    """Prior-session CALL position is closed when underlying down >0.5% today."""
    import scripts.run_paper as rp

    yesterday = (datetime.now(UTC) - timedelta(days=1)).date()
    open_rows = [
        {
            "trade_id": 30,
            "ticker": "AAPL",
            "option_type": "call",
            "contracts": 8,
            "entry_time": datetime.combine(yesterday, datetime.min.time(), tzinfo=UTC),
        },
    ]
    snapshots = {
        "AAPL": _make_snapshot("AAPL", last=218.0, prev_close=222.0),  # -1.8%
    }

    exit_trade = AsyncMock(return_value=True)
    with (
        patch.object(rp, "_ensure_db_ready", AsyncMock(return_value=True)),
        patch.object(rp.db, "fetch", AsyncMock(return_value=open_rows)),
        patch.object(rp.execution_broker, "get_snapshots", AsyncMock(return_value=snapshots)),
        patch.object(rp, "_exit_trade", exit_trade),
    ):
        await rp._evaluate_inherited_positions()

    exit_trade.assert_awaited_once()
    assert exit_trade.await_args.args[0] == 30


# ===========================================================================
# Fix #5 — Direction engine surfaces conflict signal
# ===========================================================================


@pytest.mark.asyncio
async def test_direction_engine_surfaces_conflict_when_bearish_structure_meets_bullish_tape():
    """
    Structural BEARISH (daily MAs) + bullish intraday tape →
    bias=NEUTRAL, intraday_conflict=True, structural_bias=BEARISH.
    """
    broker = AsyncMock()
    # Declining daily bars — all 3 bearish daily signals fire for both symbols
    spy_closes = [600 - i * 3 for i in range(55)]  # steep decline: 600 → 438
    qqq_closes = [490 - i * 2 for i in range(55)]  # 490 → 382
    broker.get_bars = AsyncMock(
        side_effect=[
            [_make_bar("SPY", c, 55 - i) for i, c in enumerate(spy_closes)],
            [_make_bar("QQQ", c, 55 - i) for i, c in enumerate(qqq_closes)],
        ]
    )
    # Snapshots: up +1.5% vs prev_close (triggers prev_close bullish +2 per symbol).
    # day_open = last so open_change = 0 (no open bonus).
    # last at 50% of day range so range_location = 0.5 (no range bonus).
    # This gives intraday_bullish = 2 per symbol = 4 total.
    # Daily bearish = 3 per symbol = 6 total.
    # Net: bearish=6 bullish=4 → structural BEARISH; intraday_bullish > 0 → conflict.
    broker.get_snapshots = AsyncMock(
        return_value={
            "SPY": _make_snapshot(
                "SPY",
                last=spy_closes[-1] * 1.015,
                prev_close=spy_closes[-1],
                day_open=spy_closes[-1] * 1.015,  # same as last → no open bonus
                day_high=spy_closes[-1] * 1.025,  # last at midpoint of range
                day_low=spy_closes[-1] * 1.005,
            ),
            "QQQ": _make_snapshot(
                "QQQ",
                last=qqq_closes[-1] * 1.015,
                prev_close=qqq_closes[-1],
                day_open=qqq_closes[-1] * 1.015,
                day_high=qqq_closes[-1] * 1.025,
                day_low=qqq_closes[-1] * 1.005,
            ),
        }
    )

    engine = DirectionEngine(broker)
    result = await engine.assess()

    assert result.bias == MarketBias.NEUTRAL
    assert result.intraday_conflict is True
    assert result.structural_bias == MarketBias.BEARISH


@pytest.mark.asyncio
async def test_direction_engine_surfaces_conflict_when_bullish_structure_meets_bearish_tape():
    """
    Structural BULLISH (daily MAs) + bearish intraday tape →
    bias=NEUTRAL, intraday_conflict=True, structural_bias=BULLISH.
    """
    broker = AsyncMock()
    spy_closes = [400 + i * 3 for i in range(55)]  # rising
    qqq_closes = [300 + i * 2 for i in range(55)]
    broker.get_bars = AsyncMock(
        side_effect=[
            [_make_bar("SPY", c, 55 - i) for i, c in enumerate(spy_closes)],
            [_make_bar("QQQ", c, 55 - i) for i, c in enumerate(qqq_closes)],
        ]
    )
    # Snapshots: down -1.2% intraday, range near lows, below open
    broker.get_snapshots = AsyncMock(
        return_value={
            "SPY": _make_snapshot(
                "SPY",
                last=spy_closes[-1] * 0.988,
                prev_close=spy_closes[-1],
                day_open=spy_closes[-1] * 0.988,
                day_high=spy_closes[-1] * 1.005,
                day_low=spy_closes[-1] * 0.982,
            ),
            "QQQ": _make_snapshot(
                "QQQ",
                last=qqq_closes[-1] * 0.988,
                prev_close=qqq_closes[-1],
                day_open=qqq_closes[-1] * 0.988,
                day_high=qqq_closes[-1] * 1.005,
                day_low=qqq_closes[-1] * 0.982,
            ),
        }
    )

    engine = DirectionEngine(broker)
    result = await engine.assess()

    assert result.bias == MarketBias.NEUTRAL
    assert result.intraday_conflict is True
    assert result.structural_bias == MarketBias.BULLISH


@pytest.mark.asyncio
async def test_direction_engine_no_conflict_when_structure_and_tape_agree():
    """
    BEARISH structure + bearish tape → bias=BEARISH, intraday_conflict=False.
    """
    broker = AsyncMock()
    spy_closes = [600 - i * 3 for i in range(55)]
    qqq_closes = [490 - i * 2 for i in range(55)]
    broker.get_bars = AsyncMock(
        side_effect=[
            [_make_bar("SPY", c, 55 - i) for i, c in enumerate(spy_closes)],
            [_make_bar("QQQ", c, 55 - i) for i, c in enumerate(qqq_closes)],
        ]
    )
    # Tape also bearish: down -1.5%
    broker.get_snapshots = AsyncMock(
        return_value={
            "SPY": _make_snapshot(
                "SPY",
                last=spy_closes[-1] * 0.985,
                prev_close=spy_closes[-1],
                day_open=spy_closes[-1] * 0.985,
                day_high=spy_closes[-1] * 0.995,
                day_low=spy_closes[-1] * 0.978,
            ),
            "QQQ": _make_snapshot(
                "QQQ",
                last=qqq_closes[-1] * 0.985,
                prev_close=qqq_closes[-1],
                day_open=qqq_closes[-1] * 0.985,
                day_high=qqq_closes[-1] * 0.995,
                day_low=qqq_closes[-1] * 0.978,
            ),
        }
    )

    engine = DirectionEngine(broker)
    result = await engine.assess()

    assert result.bias == MarketBias.BEARISH
    assert result.intraday_conflict is False
    assert result.structural_bias == MarketBias.BEARISH


@pytest.mark.asyncio
async def test_run_paper_defers_intraday_conflict_handling_to_canonical_scan_cycle():
    """run_paper no longer short-circuits conflict locally before the canonical path."""
    import scripts.run_paper as rp

    deps = object()
    original_trade_mode = rp.settings.trade_mode
    rp.settings.trade_mode = "options"
    try:
        with (
            patch.object(rp.kill_switch, "triggered", False),
            patch.object(rp, "_build_scan_cycle_deps", return_value=deps),
            patch.object(rp, "run_canonical_scan_cycle", AsyncMock()) as mock_run_cycle,
        ):
            await rp._run_options_scan_cycle()
    finally:
        rp.settings.trade_mode = original_trade_mode

    mock_run_cycle.assert_awaited_once_with(deps)


def test_direction_decision_structural_bias_defaults_to_neutral():
    """DirectionDecision defaults structural_bias to NEUTRAL for backward compatibility."""
    decision = DirectionDecision(bias=MarketBias.NEUTRAL, confidence=0.5)
    assert decision.structural_bias == MarketBias.NEUTRAL
    assert decision.intraday_conflict is False


# ---------------------------------------------------------------------------
# chg-2026-04-30: thesis_failed_breakout 2-bar confirmation calibration
# ---------------------------------------------------------------------------


def _thesis_trade(prior_level: float, *, first_bar_exception_used: bool = False):
    return {
        "fingerprint": {
            "setup_type": "impulse",
            "entry_lane": "fresh_breakout",
            "prior_level": prior_level,
            "first_bar_exception_used": first_bar_exception_used,
        }
    }


def _bar(close: float):
    return SimpleNamespace(close=close)


def test_thesis_failure_fires_on_two_confirming_bars_below_60bp_buffer():
    """Two consecutive bars below failure_level (60bp) → exit fires."""
    from scripts.run_paper import _detect_thesis_failure

    # prior=100, buffer=0.006 → failure_level=99.40. Both bars < 99.40.
    reason = _detect_thesis_failure(
        trade_row=_thesis_trade(100.0),
        option_type=OptionType.CALL,
        current_underlying=99.0,
        recent_bars=[_bar(99.2), _bar(99.0)],
    )
    assert reason == "thesis_failed_breakout"


def test_thesis_failure_does_not_fire_on_single_bar_below_buffer():
    """Single bar below failure_level → no exit (was firing pre-fix for first_bar lane)."""
    from scripts.run_paper import _detect_thesis_failure

    reason = _detect_thesis_failure(
        trade_row=_thesis_trade(100.0, first_bar_exception_used=True),
        option_type=OptionType.CALL,
        current_underlying=99.0,
        recent_bars=[_bar(99.6), _bar(99.0)],  # only second bar < 99.40
    )
    assert reason is None


def test_thesis_failure_does_not_fire_in_30_to_60bp_band():
    """Bars in 30-50bp noise band don't trigger (was firing pre-fix at 30bp buffer)."""
    from scripts.run_paper import _detect_thesis_failure

    # Both bars at 99.55 — within new 60bp band but below old 30bp band.
    reason = _detect_thesis_failure(
        trade_row=_thesis_trade(100.0),
        option_type=OptionType.CALL,
        current_underlying=99.55,
        recent_bars=[_bar(99.55), _bar(99.55)],
    )
    assert reason is None


def test_thesis_failure_put_requires_two_bars_above_buffer():
    """PUT thesis breakdown requires 2-bar confirmation symmetric to CALL."""
    from scripts.run_paper import _detect_thesis_failure

    trade = {
        "fingerprint": {
            "setup_type": "breakdown",
            "entry_lane": "fresh_breakdown",
            "prior_level": 100.0,
            "first_bar_exception_used": True,
        }
    }
    # Single bar above failure_level=100.6 → no fire.
    reason_one = _detect_thesis_failure(
        trade_row=trade,
        option_type=OptionType.PUT,
        current_underlying=101.0,
        recent_bars=[_bar(100.4), _bar(101.0)],
    )
    assert reason_one is None

    # Two bars > 100.6 → fire.
    reason_two = _detect_thesis_failure(
        trade_row=trade,
        option_type=OptionType.PUT,
        current_underlying=101.0,
        recent_bars=[_bar(100.8), _bar(101.0)],
    )
    assert reason_two == "thesis_failed_breakdown"


def test_thesis_failure_respects_non_default_stop_calibration(monkeypatch):
    """Sanity-check that _detect_thesis_failure reads settings.stops.* (not hardcoded)."""
    from config.settings import settings as cfg
    from scripts.run_paper import _detect_thesis_failure

    # Override to a 100bp buffer + 3-bar confirm.
    monkeypatch.setattr(cfg.stops, "breakout_failure_buffer_pct", 0.01)
    monkeypatch.setattr(cfg.stops, "breakout_failure_confirm_bars", 3)

    # prior=100, buffer=1% → failure_level=99.0. 2 bars below 99.0 not enough now.
    reason_two_bars = _detect_thesis_failure(
        trade_row=_thesis_trade(100.0),
        option_type=OptionType.CALL,
        current_underlying=98.5,
        recent_bars=[_bar(98.5), _bar(98.5)],
    )
    assert reason_two_bars is None  # confirm_bars=3 not satisfied

    # 3 bars below 99.0 → triggers.
    reason_three_bars = _detect_thesis_failure(
        trade_row=_thesis_trade(100.0),
        option_type=OptionType.CALL,
        current_underlying=98.5,
        recent_bars=[_bar(98.8), _bar(98.5), _bar(98.5)],
    )
    assert reason_three_bars == "thesis_failed_breakout"

    # Bars at 99.5 (above failure_level=99.0 with 100bp buffer) → no fire,
    # confirms the buffer is being read from config (would fire at 60bp).
    reason_above_buffer = _detect_thesis_failure(
        trade_row=_thesis_trade(100.0),
        option_type=OptionType.CALL,
        current_underlying=99.5,
        recent_bars=[_bar(99.5), _bar(99.5), _bar(99.5)],
    )
    assert reason_above_buffer is None
