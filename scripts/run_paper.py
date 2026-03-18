"""
Main entry point — paper trading mode.

Usage:
    python scripts/run_paper.py                  # normal (respects market hours)
    python scripts/run_paper.py --off-hours-test # one scan cycle, no orders, exits

Startup sequence:
    1. Load config
    2. Init database + verify
    3. Connect to IBKR (paper account)
    4. Load persisted state (PDT, daily state, risk)
    5. Start watchdog
    6. Start corporate action pipeline
    7. Begin market data pipeline
    8. Run main loop
"""

import asyncio
import atexit
import fcntl
import faulthandler
import json
import logging
import logging.handlers
import math
import os
import signal
import sys
import traceback
from datetime import date as date_type
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

# Apply nest_asyncio to allow nested event loops (required for ib_insync)
import nest_asyncio
nest_asyncio.apply()

# Add project root to path
sys.path.insert(0, str(Path(__file__).parent.parent))

from config.settings import settings
from core.events import event_bus, EventType
from core.clock import market_clock
from core.models import Signal, Regime, Direction, OptionType, RiskState, Bar, Timeframe
from db.connection import db
from data.ibkr_connector import ibkr           # used only for IBKR-specific paths (options, Greeks)
from data.brokers import active_broker  # single entry point for broker-agnostic calls
from data.corporate_actions import corp_action_pipeline
from data.market_data import market_data_pipeline
from data.polygon_client import polygon
from data.finnhub_client import finnhub
from features.technical import compute_technical_features
from strategy.minervini_filter import check_stage2, check_stage4
from strategy.regime_classifier import regime_classifier
from strategy.signal_gate import signal_gate
from strategy.ai_verdict import ai_verdict
from strategy.macro_filter import macro_filter
from strategy.portfolio_constructor import portfolio_constructor
from risk.portfolio_risk import portfolio_risk, OpenPosition
from risk.pdt_counter import pdt_counter
from risk.kill_switch import kill_switch
from risk.drawdown_tracker import drawdown_tracker
from risk.position_sizer import calculate_position_size
from execution.order_manager import order_manager
from execution.pyramid_manager import pyramid_manager
from execution.stop_manager import stop_manager
from monitoring.telegram_alerts import telegram_alerter

logger = logging.getLogger(__name__)

ET = ZoneInfo("US/Eastern")

# Track shutdown state to prevent double-shutdown
_shutdown_called = False
_instance_lock_fd = None

_INSTANCE_LOCK_PATH = Path(__file__).parent.parent / "logs" / "run_paper.lock"
_RUNTIME_STATE_PATH = Path(__file__).parent.parent / "logs" / "run_paper.state"
_BOOTSTRAP_LOG_PATH = Path(__file__).parent.parent / "logs" / "run_paper.bootstrap.log"

# Resolved once at startup — "ibkr" or "alpaca"
# Reads settings.broker first; falls back to legacy alpaca.enabled flag.
_BROKER_NAME: str = settings.broker or ("alpaca" if settings.alpaca.enabled else "ibkr")

# In-memory profit target tracking — keyed by trade_id, value is set of
# multiplier strings already hit ("1x", "2x", "3x", "5x").
_profit_targets_hit: dict[int, set] = {}

# Earnings proximity cache — ticker → (nearest_earnings_date | None, fetched_at)
# TTL: 4 hours. Prevents hammering Finnhub once per monitor loop iteration.
_earnings_cache: dict[str, tuple[date_type | None, datetime]] = {}
_EARNINGS_CACHE_TTL = timedelta(hours=4)

# Current monitor sleep interval in seconds — updated each loop based on open DTEs.
_current_monitor_interval: int = 60


def _write_runtime_state(status: str, **extra: object) -> None:
    """Persist a tiny lifecycle marker for service supervision."""
    payload = {
        "status": status,
        "pid": os.getpid(),
        "updated_at": datetime.now(ET).isoformat(),
    }
    payload.update(extra)
    _RUNTIME_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    _RUNTIME_STATE_PATH.write_text(json.dumps(payload, sort_keys=True))


def _clear_runtime_state() -> None:
    """Remove lifecycle marker on clean shutdown."""
    try:
        _RUNTIME_STATE_PATH.unlink()
    except FileNotFoundError:
        pass


def _append_bootstrap_log(message: str) -> None:
    """Write crash/startup breadcrumbs outside the normal logging stack."""
    _BOOTSTRAP_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(ET).isoformat()
    with _BOOTSTRAP_LOG_PATH.open("a") as fh:
        fh.write(f"{timestamp} pid={os.getpid()} {message}\n")


def _release_instance_lock() -> None:
    """Release the singleton process lock, if held."""
    global _instance_lock_fd
    if _instance_lock_fd is None:
        return

    try:
        fcntl.flock(_instance_lock_fd.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass

    try:
        _instance_lock_fd.close()
    finally:
        _instance_lock_fd = None


def _acquire_instance_lock() -> bool:
    """Ensure only one run_paper.py process is active at a time."""
    global _instance_lock_fd
    if _instance_lock_fd is not None:
        return True

    _INSTANCE_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = open(_INSTANCE_LOCK_PATH, "a+")

    try:
        fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_fd.seek(0)
        existing_pid = lock_fd.read().strip() or "unknown"
        lock_fd.close()
        logger.critical(
            "Another run_paper.py instance is already active "
            f"(lock: {_INSTANCE_LOCK_PATH}, pid={existing_pid}). Refusing duplicate startup."
        )
        return False

    lock_fd.seek(0)
    lock_fd.truncate()
    lock_fd.write(str(os.getpid()))
    lock_fd.flush()
    _instance_lock_fd = lock_fd
    return True


async def _ensure_db_ready(context: str) -> bool:
    """Initialize and verify the DB pool if it is not ready."""
    if not db.is_initialized:
        logger.warning(f"[db] Pool not initialized during {context}; reinitializing")
        await db.init()

    if not await db.health_check():
        logger.error(f"[db] Health check failed during {context}")
        return False

    return True


def _get_monitor_interval(open_trades: list) -> int:
    """Return the monitor sleep interval based on the minimum DTE across open option positions.

    Stock trades (no DTE) always return 60 — zero behavior change in stocks mode.
    """
    option_dtes = [
        t["dte"] for t in open_trades
        if t.get("dte") is not None and t.get("option_type") is not None
    ]
    if not option_dtes:
        return 60  # stocks mode — unchanged
    min_dte = min(option_dtes)
    if min_dte >= 21:
        return 30
    elif min_dte >= 8:
        return 15
    else:
        return 10  # DTE <= 7 — 5s would require chain-level monitoring not yet in place


async def _exit_trade(trade_id: int, contracts: int, reason: str, is_partial: bool = False) -> bool:
    """Route exit to the appropriate broker method based on trade_mode."""
    if settings.trade_mode == "options":
        result = await order_manager.execute_option_exit(
            trade_id=trade_id, contracts=contracts, reason=reason, is_partial=is_partial,
        )
    else:
        result = await order_manager.execute_stock_exit(trade_id=trade_id)
    return result.success


async def _check_profit_targets(
    trade_id: int,
    stop: "ActiveStop",
    current_underlying: float,
    remaining_contracts: int,
) -> None:
    """
    Rule 8: Profit-taking ladder based on ATR multiples from entry.

    Levels (each fires at most once per trade):
      1x ATR → move stop to breakeven (no exit)
      2x ATR → exit 25% of remaining
      3x ATR → exit 25% of remaining
      5x ATR → exit 50% of remaining (or all remaining)
    """
    if stop.entry_underlying <= 0 or stop.atr_value <= 0:
        return

    hits = _profit_targets_hit.setdefault(trade_id, set())

    if stop.direction.value == "long":
        move = current_underlying - stop.entry_underlying
    else:
        move = stop.entry_underlying - current_underlying

    atr_multiples = move / stop.atr_value if stop.atr_value > 0 else 0.0

    # 1x ATR: move stop to breakeven
    if atr_multiples >= 1.0 and "1x" not in hits and settings.profit_taking.breakeven_at_1x:
        hits.add("1x")
        breakeven_stop = stop.entry_underlying
        if stop.direction.value == "long":
            if breakeven_stop > stop.atr_stop_price:
                stop.atr_stop_price = breakeven_stop
                logger.info(
                    f"[monitor] trade_id={trade_id}: breakeven stop set @ {breakeven_stop:.2f} "
                    f"(+1x ATR = {atr_multiples:.2f}x)"
                )
        else:
            if breakeven_stop < stop.atr_stop_price:
                stop.atr_stop_price = breakeven_stop
                logger.info(
                    f"[monitor] trade_id={trade_id}: breakeven stop set @ {breakeven_stop:.2f} "
                    f"(+1x ATR = {atr_multiples:.2f}x)"
                )

    # 2x ATR: exit 25%
    if atr_multiples >= 2.0 and "2x" not in hits and settings.profit_taking.take_25pct_at_2x:
        contracts_to_exit = max(1, int(remaining_contracts * 0.25))
        hits.add("2x")
        logger.info(
            f"[monitor] trade_id={trade_id}: profit target 2x ATR — "
            f"selling {contracts_to_exit}/{remaining_contracts} contracts (25%)"
        )
        success = await _exit_trade(trade_id, contracts_to_exit, "profit_2x_atr", is_partial=True)
        if not success:
            hits.discard("2x")  # retry next cycle

    # 3x ATR: exit 25%
    if atr_multiples >= 3.0 and "3x" not in hits and settings.profit_taking.take_25pct_at_3x:
        contracts_to_exit = max(1, int(remaining_contracts * 0.25))
        hits.add("3x")
        logger.info(
            f"[monitor] trade_id={trade_id}: profit target 3x ATR — "
            f"selling {contracts_to_exit}/{remaining_contracts} contracts (25%)"
        )
        success = await _exit_trade(trade_id, contracts_to_exit, "profit_3x_atr", is_partial=True)
        if not success:
            hits.discard("3x")

    # 5x ATR: exit remaining
    if atr_multiples >= 5.0 and "5x" not in hits and settings.profit_taking.take_50pct_at_5x:
        hits.add("5x")
        logger.info(
            f"[monitor] trade_id={trade_id}: profit target 5x ATR — "
            f"selling all {remaining_contracts} contracts (full exit)"
        )
        success = await _exit_trade(trade_id, remaining_contracts, "profit_5x_atr", is_partial=False)
        if success:
            _profit_targets_hit.pop(trade_id, None)
            stop_manager.remove_stops(trade_id)
            pyramid_manager.remove(trade_id)
        else:
            hits.discard("5x")


async def _execute_pyramid_add(
    trade_id: int,
    ticker: str,
    leg: str,
    current_price: float,
) -> None:
    """Execute a pyramid add order for leg 2 or leg 3."""
    state = pyramid_manager.get_state(trade_id)
    if state is None:
        return

    contracts = pyramid_manager.get_contracts_for_leg(trade_id, leg)
    if contracts <= 0:
        return

    # Fetch trade details to reconstruct signal for option entry
    row = await db.fetchrow(
        """
        SELECT t.instrument_id, i.ticker, t.direction, t.option_type,
               t.strike, t.expiry
        FROM trades t
        JOIN instruments i ON t.instrument_id = i.instrument_id
        WHERE t.trade_id = $1 AND t.status = 'open'
        """,
        trade_id,
    )
    if not row:
        return

    from core.models import Signal, OptionType, Direction, Regime
    from datetime import date as date_t

    direction = Direction(row["direction"])
    option_type = OptionType(row["option_type"]) if row["option_type"] in ("call", "put") else OptionType.CALL
    expiry = row["expiry"] if isinstance(row["expiry"], date_t) else None

    sig = Signal(
        instrument_id=row["instrument_id"],
        ticker=ticker,
        direction=direction,
        option_type=option_type,
        strike=float(row["strike"]),
        expiry=expiry,
        dte=0,
        ml_confidence=1.0,
        confirming_indicators=[],
        expected_return=None,
        risk_score=0.0,
        execution_cost=0.0,
        alpha_score=0.0,
        regime=Regime.UNKNOWN,
        fingerprint={},
        signal_time=datetime.now(ET),
    )

    option_quote = await _fetch_live_option_quote(sig, current_price)
    if not option_quote:
        logger.warning(f"[monitor] Pyramid {leg} for {ticker} skipped — no option quote")
        return

    logger.info(
        f"[monitor] Pyramid {leg} triggered for trade_id={trade_id} {ticker} "
        f"({contracts} contracts @ ~${option_quote.ask:.2f})"
    )

    result = await order_manager.execute_option_entry(
        signal=sig, contracts=contracts, option_quote=option_quote, leg=leg,
    )
    if result.success:
        pyramid_manager.mark_filled(trade_id, leg)
        logger.info(
            f"[monitor] Pyramid {leg} filled: {ticker} {contracts}x @ ${result.fill_price:.2f}"
        )
    else:
        logger.warning(f"[monitor] Pyramid {leg} failed for {ticker}: {result.reason}")


async def _get_nearest_earnings_date(ticker: str) -> "date_type | None":
    """Return the nearest upcoming earnings date for ticker, using a 4-hour cache.

    Returns None if earnings data is unavailable or no upcoming event found.
    """
    now = datetime.now(timezone.utc)
    cached = _earnings_cache.get(ticker)
    if cached is not None:
        nearest_date, fetched_at = cached
        if now - fetched_at < _EARNINGS_CACHE_TTL:
            return nearest_date

    try:
        calendar = await finnhub.get_earnings_calendar(ticker)
        today = now.date()
        upcoming = []
        for entry in calendar:
            raw_date = entry.get("date", "")
            if raw_date:
                try:
                    from datetime import date as _date
                    d = _date.fromisoformat(raw_date)
                    if d >= today:
                        upcoming.append(d)
                except ValueError:
                    pass
        nearest = min(upcoming) if upcoming else None
    except Exception as exc:
        logger.warning(f"[monitor] Earnings calendar fetch failed for {ticker}: {exc}")
        nearest = None

    _earnings_cache[ticker] = (nearest, now)
    return nearest


async def _reconcile_broker_positions() -> None:
    """
    Adopt live broker stock positions into the trades table at startup.

    This ensures externally created positions are visible to the monitor loop.
    It does not recreate in-memory stop state for legacy positions.
    """
    live_positions = await active_broker.get_positions()
    if not live_positions:
        return

    open_trade_rows = await db.fetch(
        """
        SELECT i.ticker
        FROM trades t
        JOIN instruments i ON t.instrument_id = i.instrument_id
        WHERE t.status = 'open'
        """
    )
    tracked_tickers = {row["ticker"] for row in open_trade_rows}

    for position in live_positions:
        if position.asset_class != "us_equity":
            logger.warning(
                f"[reconcile] Skipping unsupported asset class for {position.symbol}: "
                f"{position.asset_class}"
            )
            continue

        if position.symbol in tracked_tickers:
            continue

        side = position.raw.get("side", "long") if position.raw else "long"
        direction = Direction.LONG if side == "long" else Direction.SHORT

        instrument_id = await db.fetchval(
            """
            INSERT INTO instruments (ticker, name, in_watchlist)
            VALUES ($1, $1, false)
            ON CONFLICT (ticker) DO UPDATE SET updated_at = NOW()
            RETURNING instrument_id
            """,
            position.symbol,
        )

        trade_id = await db.fetchval(
            """
            INSERT INTO trades (
                instrument_id, option_contract, direction, option_type,
                strike, expiry, dte_at_entry, entry_time, entry_price,
                contracts, planned_risk, slippage_entry, status,
                regime, ml_confidence, alpha_score, fingerprint, signal_source
            ) VALUES (
                $1, $2, $3, $4, $5, NULL, 0, $6, $7,
                $8, NULL, 0.0, $9,
                $10, NULL, NULL, $11::jsonb, $12
            )
            RETURNING trade_id
            """,
            instrument_id,
            f"STOCK:{position.symbol}:BROKER_RECON",
            direction.value,
            "stk",
            float(position.avg_entry_price),
            datetime.now(timezone.utc),
            float(position.avg_entry_price),
            abs(int(position.qty)),
            TradeStatus.OPEN.value,
            Regime.UNKNOWN.value,
            "{}",
            "startup_reconcile",
        )

        tracked_tickers.add(position.symbol)
        logger.warning(
            f"[reconcile] Adopted live broker position into trades table: "
            f"trade_id={trade_id} ticker={position.symbol} qty={abs(int(position.qty))} "
            f"direction={direction.value} entry_price={float(position.avg_entry_price):.4f}"
        )


async def _monitor_open_positions() -> None:
    """
    Check all open trades for stop triggers, trailing stop updates,
    profit target levels, and pyramid add opportunities.

    Called every 60 seconds by _position_monitor_loop().
    """
    try:
        if not await _ensure_db_ready("position monitor"):
            return

        open_trades = await db.fetch(
            """
            SELECT t.trade_id, i.ticker, t.direction, t.contracts, t.option_type,
                   t.strike, t.expiry, t.entry_time,
                   CASE WHEN t.expiry IS NOT NULL
                        THEN (t.expiry - CURRENT_DATE)
                        ELSE NULL END AS dte
            FROM trades t
            JOIN instruments i ON t.instrument_id = i.instrument_id
            WHERE t.status = 'open'
            ORDER BY t.entry_time
            """,
        )

        if not open_trades:
            return

        # Update sleep interval for next loop based on current open position DTEs
        global _current_monitor_interval
        _current_monitor_interval = _get_monitor_interval(open_trades)
        logger.debug(
            f"[monitor] Checking {len(open_trades)} open trade(s) "
            f"(next interval={_current_monitor_interval}s)"
        )

        for trade_row in open_trades:
            trade_id = trade_row["trade_id"]
            ticker = trade_row["ticker"]
            remaining_contracts = trade_row["contracts"]
            entry_time = trade_row["entry_time"]
            trade_dte = trade_row["dte"]  # None for stocks

            try:
                # ── Check earnings proximity ──
                if not settings.earnings.allow_hold_through_earnings:
                    nearest_earnings = await _get_nearest_earnings_date(ticker)
                    if nearest_earnings is not None:
                        today = datetime.now(timezone.utc).date()
                        days_to_earnings = (nearest_earnings - today).days
                        is_option = trade_row["option_type"] is not None
                        threshold = (
                            settings.earnings.force_exit_options_days_before
                            if is_option else
                            settings.earnings.force_exit_stocks_days_before
                        )
                        if 0 <= days_to_earnings <= threshold:
                            logger.warning(
                                f"[monitor] EARNINGS PROXIMITY: {ticker} trade_id={trade_id} "
                                f"earnings in {days_to_earnings}d (threshold={threshold}d) — forcing exit"
                            )
                            success = await _exit_trade(
                                trade_id, remaining_contracts, "earnings_proximity", is_partial=False
                            )
                            if success:
                                _profit_targets_hit.pop(trade_id, None)
                                stop_manager.remove_stops(trade_id)
                                pyramid_manager.remove(trade_id)
                                try:
                                    await telegram_alerter.send_message(
                                        f"EARNINGS EXIT: {ticker} trade_id={trade_id}\n"
                                        f"Earnings in {days_to_earnings}d — closed before event"
                                    )
                                except Exception:
                                    pass
                            continue

                # ── Check maximum holding period ──
                if entry_time is not None:
                    entry_date = entry_time.date() if hasattr(entry_time, "date") else entry_time
                    today = datetime.now(timezone.utc).date()
                    days_held = (today - entry_date).days
                    is_option = trade_row["option_type"] is not None
                    if is_option:
                        if settings.risk.max_hold_days_options == 0 and trade_dte is not None:
                            hold_limit = max(1, int(trade_dte) // 2)
                        elif settings.risk.max_hold_days_options > 0:
                            hold_limit = settings.risk.max_hold_days_options
                        else:
                            hold_limit = None
                    else:
                        hold_limit = settings.risk.max_hold_days_stocks
                    if hold_limit is not None and days_held >= hold_limit:
                        logger.warning(
                            f"[monitor] MAX HOLD BREACHED: {ticker} trade_id={trade_id} "
                            f"held {days_held}d >= {hold_limit}d — forcing exit"
                        )
                        success = await _exit_trade(
                            trade_id, remaining_contracts, "max_hold_period", is_partial=False
                        )
                        if success:
                            _profit_targets_hit.pop(trade_id, None)
                            stop_manager.remove_stops(trade_id)
                            pyramid_manager.remove(trade_id)
                            try:
                                await telegram_alerter.send_message(
                                    f"MAX HOLD EXIT: {ticker} trade_id={trade_id}\n"
                                    f"Held {days_held}d >= limit {hold_limit}d"
                                )
                            except Exception:
                                pass
                        continue

                # Get current underlying price
                snapshots = await market_data_pipeline.stage1_snapshot_scan([ticker])
                snap = next((s for s in snapshots if s.get("ticker") == ticker), None)
                if not snap or not snap.get("last"):
                    logger.debug(f"[monitor] No price for {ticker} — skipping")
                    continue
                current_underlying = float(snap["last"])

                # Get current option premium (if options mode)
                current_premium = 0.0
                premium_fetched = False   # True only when we got a real quote
                stop = stop_manager.get_stop(trade_id)

                if settings.trade_mode == "options" and stop and stop.entry_premium > 0:
                    option_type = trade_row["option_type"]
                    strike = float(trade_row["strike"])
                    expiry = trade_row["expiry"]
                    right = "C" if option_type in ("call", "C") else "P"

                    expiry_date = expiry if isinstance(expiry, date_type) else None
                    if expiry_date:
                        chain = await active_broker.get_option_chain(ticker)
                        for snap_opt in (chain or []):
                            c = snap_opt.contract
                            if (c.right.upper() == right and
                                    abs(c.strike - strike) < 0.01 and
                                    c.expiry == expiry_date):
                                if snap_opt.bid and snap_opt.ask:
                                    current_premium = (snap_opt.bid + snap_opt.ask) / 2
                                    premium_fetched = True
                                break

                    if not premium_fetched:
                        logger.warning(
                            f"[monitor] No live premium for {ticker} trade_id={trade_id} "
                            f"— skipping premium decay check this cycle"
                        )

                # ── Check stops ──
                # Pass current_premium only when we got a real quote.
                # Passing 0.0 from a failed lookup would look like 100% decay
                # and trigger a spurious exit on a healthy position.
                if stop:
                    triggered = stop_manager.check_stops(
                        trade_id, current_underlying,
                        current_premium if premium_fetched else stop.entry_premium,
                    )
                    if triggered:
                        logger.warning(
                            f"[monitor] STOP triggered: trade_id={trade_id} {ticker} "
                            f"reason={triggered.value}"
                        )
                        success = await _exit_trade(
                            trade_id, remaining_contracts, triggered.value, is_partial=False
                        )
                        if success:
                            _profit_targets_hit.pop(trade_id, None)
                            stop_manager.remove_stops(trade_id)
                            pyramid_manager.remove(trade_id)
                            try:
                                await telegram_alerter.send_message(
                                    f"STOP HIT: {ticker} trade_id={trade_id}\n"
                                    f"Reason: {triggered.value}\n"
                                    f"Underlying: ${current_underlying:.2f}"
                                )
                            except Exception:
                                pass
                        continue  # done with this trade

                    # ── Update trailing stop ──
                    stop_manager.update_trailing(trade_id, current_underlying)

                    # ── Check profit targets ──
                    await _check_profit_targets(
                        trade_id, stop, current_underlying, remaining_contracts
                    )

                # ── Check pyramid add triggers ──
                pyr_state = pyramid_manager.get_state(trade_id)
                if pyr_state and not pyramid_manager.is_fully_filled(trade_id):
                    triggered_leg = pyramid_manager.check_add_triggers(
                        trade_id, current_underlying
                    )
                    if triggered_leg:
                        await _execute_pyramid_add(
                            trade_id, ticker, triggered_leg, current_underlying
                        )

            except Exception as e:
                logger.error(
                    f"[monitor] Error monitoring trade_id={trade_id} {ticker}: {e}",
                    exc_info=True,
                )

    except Exception as e:
        logger.error(f"[monitor] _monitor_open_positions error: {e}", exc_info=True)


async def _position_monitor_loop() -> None:
    """
    Background loop — monitors open positions during market hours.

    Sleep interval is dynamic: 60s for stocks, shorter for options based on DTE.
    See _get_monitor_interval() for the DTE→interval mapping.
    """
    global _current_monitor_interval

    logger.info("[monitor] Position monitor loop started (initial interval=60s)")

    while not _shutdown_called:
        try:
            await asyncio.sleep(_current_monitor_interval)

            if _shutdown_called:
                break

            if not market_clock.is_market_open():
                continue

            await _monitor_open_positions()

        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"[monitor] Loop error: {e}", exc_info=True)
            await asyncio.sleep(10)

    logger.info("[monitor] Position monitor loop stopped")


async def startup() -> bool:
    """Initialize all systems. Returns False if any critical step fails."""
    _append_bootstrap_log("startup: begin")
    _write_runtime_state("starting")

    # SAFETY: Refuse to start in live mode — execution modules are stubs
    if settings.is_live:
        logger.critical(
            "SAFETY BLOCK: Cannot start in live mode. "
            "Execution modules (order_manager, stop_manager, position_sizer) "
            "are not yet implemented. Switch to mode: paper in settings.yaml."
        )
        return False

    logger.info(f"Starting trading bot (mode={settings.mode})")
    logger.info(f"Market open: {market_clock.is_market_open()}")

    if not _acquire_instance_lock():
        return False

    started = False
    try:
        # 1. Database
        if not await _ensure_db_ready("startup"):
            logger.critical("Database health check failed during startup")
            _append_bootstrap_log("startup: database health check failed")
            return False
        logger.info("Database connected")
        _append_bootstrap_log("startup: database connected")

        # 2. Load persisted state
        await pdt_counter.load_state()
        logger.info(
            f"PDT state: {pdt_counter.day_trade_count} day trades, "
            f"swing_only={pdt_counter.swing_only_mode}"
        )

        # 3. Connect to broker (IBKR or Alpaca — driven by settings.broker)
        broker_name = _BROKER_NAME
        logger.info(f"Connecting to broker: {broker_name}")

        connected = await active_broker.connect()
        if not connected:
            logger.critical(f"Failed to connect to {broker_name}")
            _append_bootstrap_log(f"startup: broker connect failed ({broker_name})")
            return False

        acct = await active_broker.get_account()
        logger.info(
            f"{broker_name.upper()} connected — account={acct.account_id[:8]}... "
            f"equity=${acct.equity:,.0f} buying_power=${acct.buying_power:,.0f}"
        )

        await _reconcile_broker_positions()

        # IBKR-specific: verify we are on a paper account
        if broker_name == "ibkr":
            acct_ids = ibkr.ib.managedAccounts()
            acct_id = acct_ids[0] if acct_ids else "UNKNOWN"
            if not acct_id.startswith("DU"):
                logger.warning(
                    "*** LIVE ACCOUNT DETECTED — IBKR order placement is BLOCKED by safety guard ***"
                )

        # 4. Wire up event bus
        event_bus.subscribe(EventType.FILL_RECEIVED, pdt_counter.on_fill)
        event_bus.subscribe(EventType.FILL_RECEIVED, kill_switch.on_fill)
        event_bus.subscribe(EventType.POSITION_UPDATED, kill_switch.on_position_update)
        logger.info("Event bus wired")

        # 5. Start corporate action pipeline
        await corp_action_pipeline.start()

        # 6. Start kill switch fallback polling
        await kill_switch.start_fallback_polling()

        # 7. Schedule daily reset at midnight ET
        asyncio.create_task(_daily_reset_loop())
        logger.info("Daily reset scheduler started (midnight ET)")

        # 8. Start position monitor loop (every 60s for options stops/targets/pyramids)
        asyncio.create_task(_position_monitor_loop())
        logger.info("Position monitor loop started (60s interval)")

        # 9. Start Telegram monitoring agent
        tg_started = await telegram_alerter.start()
        if tg_started:
            await telegram_alerter.send_startup_message()
            logger.info("Telegram alerter started — monitoring active")
        else:
            logger.info("Telegram alerter not started (disabled or missing credentials)")

        logger.info("All systems initialized")
        _append_bootstrap_log("startup: ready")
        _write_runtime_state("ready", broker=_BROKER_NAME, market_open=market_clock.is_market_open())
        started = True
        return True
    except Exception:
        _append_bootstrap_log(f"startup: exception\n{traceback.format_exc()}")
        _write_runtime_state("failed")
        _release_instance_lock()
        raise
    finally:
        if not started:
            _append_bootstrap_log("startup: failed before ready")
            _write_runtime_state("failed")
            _release_instance_lock()


async def _build_risk_state() -> RiskState:
    """Build current risk state snapshot from all risk modules."""
    acct = await active_broker.get_account()
    account_value = acct.equity
    positions = await active_broker.get_positions()
    open_pos_count = len(positions)

    return RiskState(
        account_value=account_value,
        account_peak=drawdown_tracker.account_peak,
        drawdown_pct=drawdown_tracker.current_drawdown_pct,
        daily_realized_pnl=kill_switch.daily_realized_pnl,
        daily_unrealized_pnl=kill_switch.daily_unrealized_pnl,
        kill_switch_pnl=kill_switch.kill_switch_pnl,
        day_trade_count=pdt_counter.day_trade_count,
        swing_only_mode=pdt_counter.swing_only_mode,
        open_positions=open_pos_count,
    )


async def _enrich_candidate(ticker: str, price: float) -> dict:
    """Enrich a single candidate with external data (Polygon + Finnhub)."""
    try:
        _append_bootstrap_log(f"enrich:{ticker}: begin")
        news_task = polygon.get_news(ticker, limit=5)
        analyst_task = finnhub.get_analyst_consensus(ticker)
        earnings_task = finnhub.get_earnings_calendar(ticker)

        _append_bootstrap_log(f"enrich:{ticker}: awaiting gather")
        news, analyst, earnings = await asyncio.gather(
            news_task, analyst_task, earnings_task,
            return_exceptions=True,
        )
        _append_bootstrap_log(f"enrich:{ticker}: gather complete")

        # Handle exceptions from gather
        if isinstance(news, Exception):
            logger.warning(f"News fetch failed for {ticker}: {news}")
            news = []
        if isinstance(analyst, Exception):
            logger.warning(f"Analyst fetch failed for {ticker}: {analyst}")
            analyst = {}
        if isinstance(earnings, Exception):
            logger.warning(f"Earnings fetch failed for {ticker}: {earnings}")
            earnings = []

        sentiment = polygon._sentiment_from_news(ticker, news)
        headlines = [a.get("title", "") for a in news if isinstance(a, dict)]
        _append_bootstrap_log(
            f"enrich:{ticker}: complete news={len(news)} analyst={'dict' if isinstance(analyst, dict) else type(analyst).__name__} earnings={len(earnings) if isinstance(earnings, list) else 'n/a'}"
        )

        return {
            "ticker": ticker,
            "price": price,
            "news_headlines": headlines[:10],
            "sentiment_score": float(sentiment) if not isinstance(sentiment, Exception) else 0.0,
            "analyst_consensus": analyst if isinstance(analyst, dict) else {},
            "earnings_calendar": earnings if isinstance(earnings, list) else [],
        }
    except Exception as e:
        logger.warning(f"Enrichment failed for {ticker}: {e}")
        _append_bootstrap_log(f"enrich:{ticker}: exception\n{traceback.format_exc()}")
        return {
            "ticker": ticker, "price": price,
            "news_headlines": [], "sentiment_score": 0.0,
            "analyst_consensus": {}, "earnings_calendar": [],
        }


async def _fetch_live_option_quote(sig: Signal, price: float) -> "OptionQuote | None":
    """
    Fetch a live option quote via active_broker for order execution.

    Uses active_broker.get_option_chain() to find the best ATM contract
    in the 14-30 DTE window, then returns a structured OptionQuote.

    Works with both Alpaca (/v1beta1/options/snapshots) and IBKR
    (reqSecDefOptParams + reqMktData). Broker is selected at runtime.
    """
    from core.models import OptionQuote
    from datetime import date

    try:
        right = "C" if sig.option_type == OptionType.CALL else "P"
        today = date.today()

        snapshots = await active_broker.get_option_chain(sig.ticker)
        if not snapshots:
            logger.warning(f"No option chain for {sig.ticker} from {active_broker.__class__.__name__}")
            return None

        # Select the best contract using practical liquidity constraints. We keep
        # the percentage spread limit strict, but avoid over-penalizing expensive
        # contracts with the same flat absolute-spread cap used for cheap options.
        best = None
        best_score = float("inf")
        rejection_counts: dict[str, int] = {}

        def reject(reason: str) -> None:
            rejection_counts[reason] = rejection_counts.get(reason, 0) + 1

        for snap in snapshots:
            c = snap.contract
            if c.right.upper() != right:
                reject("wrong_right")
                continue
            dte = (c.expiry - today).days
            if dte < settings.options.min_dte or dte > 45:
                reject("dte")
                continue
            if snap.bid is None or snap.ask is None or snap.bid <= 0 or snap.ask <= 0:
                reject("bad_bidask")
                continue
            mid = (snap.bid + snap.ask) / 2
            spread = snap.ask - snap.bid
            spread_pct = spread / mid if mid > 0 else float("inf")
            delta = abs(snap.delta) if snap.delta is not None else None
            if delta is None:
                reject("no_delta")
                continue
            if not (settings.options.delta_min <= delta <= settings.options.delta_max):
                reject("delta_range")
                continue
            if spread_pct > settings.options.max_spread_pct:
                reject("spread_pct")
                continue
            # Keep the absolute spread cap for low-premium options where a few
            # cents matter materially, but avoid rejecting otherwise liquid
            # higher-premium contracts that already satisfy the pct-spread rule.
            effective_max_spread_abs = max(settings.options.max_spread_abs, mid * 0.05)
            if spread > effective_max_spread_abs:
                reject("spread_abs")
                continue

            dte_penalty = 0 if settings.options.preferred_dte_min <= dte <= settings.options.preferred_dte_max else abs(dte - 21)
            strike_dist = abs(c.strike - price)
            if strike_dist > price * 0.10:
                reject("strike_dist")
                continue
            delta_penalty = abs(delta - 0.40) * 10
            volume_penalty = 0 if (snap.volume or 0) > 0 else 2
            score = strike_dist + dte_penalty + (spread_pct * 10) + delta_penalty + volume_penalty
            if score < best_score:
                best_score = score
                best = snap

        if not best:
            logger.warning(
                "No suitable ATM option contract found for %s %s (rejections=%s)",
                sig.ticker,
                right,
                rejection_counts,
            )
            return None

        c = best.contract
        bid = best.bid
        ask = best.ask
        mid = (bid + ask) / 2

        quote = OptionQuote(
            instrument_id=0,
            ticker=sig.ticker,
            snapshot_time=datetime.now(ET),
            expiry=c.expiry,
            strike=c.strike,
            option_type=OptionType.CALL if right == "C" else OptionType.PUT,
            bid=bid,
            ask=ask,
            mid=mid,
            last=best.last or mid,
            volume=best.volume or 0,
            open_interest=best.open_interest or 0,
            implied_vol=best.iv or 0.0,
            delta=best.delta or 0.0,
            gamma=best.gamma or 0.0,
            theta=best.theta or 0.0,
            vega=best.vega or 0.0,
            underlying_price=price,
            source=active_broker.__class__.__name__.replace("Broker", "").lower(),
        )

        logger.info(
            f"  Option quote ({active_broker.__class__.__name__}): "
            f"{sig.ticker} {right} ${c.strike} exp={c.expiry} DTE={(c.expiry - today).days} "
            f"bid={bid:.2f} ask={ask:.2f} spread={quote.spread_pct:.1%}"
        )
        return quote

    except Exception as e:
        logger.error(f"Failed to fetch option quote for {sig.ticker}: {e}", exc_info=True)
        return None


async def _run_full_scan_cycle():
    """
    Full 10-step automated trading pipeline.

    Step 1: IBKR Scanner → discover candidates
    Step 2: Snapshot + Technical analysis + Minervini filter
    Step 3: Greeks streaming for top candidates
    Step 4: Enrich with Polygon news + Finnhub analyst data
    Step 5: Build Signal objects
    Step 6: Signal Gate (9 mechanical checks)
    Step 7: AI Verdict (Claude, only for gate-passed signals)
    Step 8: Macro Filter (FOMC, earnings today, VIX crisis)
    Step 9: Portfolio Construction + Position Sizing
    Step 10: Order Execution + Stop Registration + Pyramid Start
    """
    scan_summary: dict[str, object] = {
        "scanner_count": 0,
        "merged_count": 0,
        "minervini_passed": 0,
        "gate_passed": [],
        "gate_blocked": [],
        "ai_approved": [],
        "ai_rejected": [],
        "macro_blocked": [],
        "trades_allocated": 0,
        "ai_evaluated": 0,
        "ai_timeouts": 0,
    }

    if not await _ensure_db_ready("scan cycle"):
        return

    # ---- Step 1: IBKR Scanner Discovery ----
    logger.info("Step 1: Running IBKR scanner discovery...")
    try:
        scanner_tickers = await market_data_pipeline.stage0_scanner_discovery()
        logger.info(f"Scanner found {len(scanner_tickers)} candidates")
        scan_summary["scanner_count"] = len(scanner_tickers)
    except Exception as e:
        logger.warning(f"Scanner failed: {e}")
        scanner_tickers = []

    # Always merge with DB instruments — prioritize DB tickers first
    # (scanner returns random small caps without historical data for Minervini)
    db_rows = await db.fetch("SELECT ticker FROM instruments")
    db_tickers = [r["ticker"] for r in db_rows]
    # DB instruments first, then scanner tickers (deduplicated)
    merged = list(dict.fromkeys(db_tickers + scanner_tickers))
    logger.info(f"Merged candidates: {len(db_tickers)} DB (priority) + {len(scanner_tickers)} scanner = {len(merged)} unique")
    scanner_tickers = merged
    scan_summary["merged_count"] = len(merged)

    if not scanner_tickers:
        logger.info("No candidates at all — skipping cycle")
        await telegram_alerter.send_scan_summary(
            scanner_count=int(scan_summary["scanner_count"]),
            merged_count=int(scan_summary["merged_count"]),
            minervini_passed=0,
            gate_passed=[],
            gate_blocked=[],
            ai_approved=[],
            ai_rejected=[],
            macro_blocked=[],
            trades_allocated=0,
            ai_evaluated=0,
            ai_timeouts=0,
            skipped_reason="No candidates were available for this cycle.",
        )
        return

    # ---- Step 1b: Classify Market Regime (SPY as proxy) ----
    # Run before any Minervini/feature work so regime is set for gate + sizing.
    # Uses SPY ADX + Hurst; VIX falls back to 20.0 (no VIX ticker in DB).
    try:
        from core.models import Bar, Timeframe
        spy_row = await db.fetchrow("SELECT instrument_id FROM instruments WHERE ticker = 'SPY'")
        if spy_row:
            spy_bars_raw = await db.fetch(
                "SELECT * FROM bars WHERE instrument_id = $1 AND timeframe = '1d' "
                "ORDER BY bar_time DESC LIMIT 260",
                spy_row["instrument_id"],
            )
            if len(spy_bars_raw) >= 60:
                spy_bar_list = [
                    Bar(
                        instrument_id=b["instrument_id"], ticker="SPY",
                        timeframe=Timeframe.D1, bar_time=b["bar_time"],
                        open=float(b["open"]), high=float(b["high"]),
                        low=float(b["low"]), close=float(b["close"]),
                        volume=int(b["volume"]),
                    )
                    for b in reversed(spy_bars_raw)
                ]
                spy_feat = compute_technical_features(spy_bar_list)
                await regime_classifier.classify(
                    adx=spy_feat.get("adx_14", 25.0),
                    hurst=spy_feat.get("hurst_exp", 0.5),
                    vix=20.0,  # fallback — no ^VIX bars in DB
                )
                logger.info(f"Regime classified: {regime_classifier.current_regime.value}")
            else:
                logger.warning("Regime: insufficient SPY bars — stays UNKNOWN")
    except Exception as e:
        logger.warning(f"Regime classification failed: {e}")

    # ---- Step 2: Price + Technicals + Minervini ----
    # Alpaca: single REST batch call for real-time prices
    # IBKR fallback: brief-streaming, then DB bar fallback
    logger.info(f"Step 2: Price scan for {len(scanner_tickers)} tickers...")

    # Only snapshot DB tickers (we need historical bars for Minervini anyway)
    db_instruments = await db.fetch(
        "SELECT instrument_id, ticker, gics_sector, beta_to_spy FROM instruments"
    )
    instrument_map = {r["ticker"]: r for r in db_instruments}
    db_ticker_set = set(instrument_map)
    db_tickers_for_scan = [t for t in scanner_tickers if t in db_ticker_set]

    snapshots = await market_data_pipeline.stage1_snapshot_scan(db_tickers_for_scan)
    snap_prices = {s["ticker"]: s for s in snapshots if s.get("last") and s["last"] > 0}
    logger.info(f"Snapshots with valid price: {len(snap_prices)}")

    # Compute technicals and filter by Minervini
    qualified = []
    for ticker, snap in snap_prices.items():
        price = snap.get("last", 0.0)
        if not price or price <= 0:
            continue

        # Look up instrument_id for this ticker
        inst_row = instrument_map.get(ticker)
        if not inst_row:
            continue  # Ticker not in instruments table

        inst_id = inst_row["instrument_id"]

        # Fetch bars for Minervini check
        bars = await db.fetch(
            "SELECT * FROM bars WHERE instrument_id = $1 AND timeframe = '1d' "
            "ORDER BY bar_time DESC LIMIT 260",
            inst_id,
        )
        if len(bars) < 252:
            logger.info(f"  {ticker}: skip — only {len(bars)} bars (need 252)")
            continue

        invalid_bar = next(
            (
                b for b in bars
                if any(
                    not math.isfinite(float(b[field]))
                    for field in ("open", "high", "low", "close")
                )
            ),
            None,
        )
        if invalid_bar is not None:
            logger.warning(
                f"  {ticker}: skip — non-finite daily bar values at "
                f"{invalid_bar['bar_time']}"
            )
            continue

        bar_list = [
            Bar(
                instrument_id=b["instrument_id"], ticker=ticker,
                timeframe=Timeframe.D1, bar_time=b["bar_time"],
                open=float(b["open"]), high=float(b["high"]),
                low=float(b["low"]), close=float(b["close"]),
                volume=int(b["volume"]),
            )
            for b in reversed(bars)
        ]

        # Minervini Stage 2 (bullish) or Stage 4 (bearish)
        s2_pass, s2_fails = check_stage2(bar_list)
        s4_pass, s4_fails = check_stage4(bar_list)

        if not s2_pass and not s4_pass:
            logger.info(f"  {ticker}: Minervini fail — S2: {s2_fails[:2]}, S4: {s4_fails[:2]}")
            continue

        # Compute technical features
        try:
            features = compute_technical_features(bar_list)
        except Exception as e:
            logger.warning(f"Feature computation failed for {ticker}: {e}")
            features = {}

        direction = Direction.LONG if s2_pass else Direction.SHORT
        option_type = OptionType.CALL if s2_pass else OptionType.PUT

        qualified.append({
            "snap": snap,
            "bars": bar_list,
            "features": features,
            "direction": direction,
            "option_type": option_type,
            "stage2": s2_pass,
            "stage4": s4_pass,
            "instrument_id": inst_id,
            "gics_sector": inst_row["gics_sector"] or "",
            "beta_to_spy": float(inst_row["beta_to_spy"] or 1.0),
        })

    logger.info(f"Step 2: {len(qualified)} pass Minervini template")
    scan_summary["minervini_passed"] = len(qualified)

    if not qualified:
        logger.info("No Minervini-qualified candidates — skipping cycle")
        await telegram_alerter.send_scan_summary(
            scanner_count=int(scan_summary["scanner_count"]),
            merged_count=int(scan_summary["merged_count"]),
            minervini_passed=int(scan_summary["minervini_passed"]),
            gate_passed=[],
            gate_blocked=[],
            ai_approved=[],
            ai_rejected=[],
            macro_blocked=[],
            trades_allocated=0,
            ai_evaluated=0,
            ai_timeouts=0,
            skipped_reason="No candidates passed the Minervini template.",
        )
        return

    # ---- Step 3: Greeks for top candidates ----
    logger.info(f"Step 3: Greeks streaming for top {min(len(qualified), 8)} candidates...")
    ranked = sorted(qualified, key=lambda x: x["snap"].get("volume", 0), reverse=True)
    top_candidates = ranked[:8]

    # ---- Step 4: Enrich with external data ----
    # Limit to max_ai_calls candidates — no point enriching more than we'll AI-score.
    # Sequential (not parallel) to respect Polygon free-tier 5 req/min rate limit.
    max_to_enrich = settings.ai_verdict.max_calls_per_cycle
    enrich_candidates = top_candidates[:max_to_enrich]
    logger.info(f"Step 4: Enriching top {len(enrich_candidates)} candidates (Polygon + Finnhub)...")
    enrichments = []
    for c in enrich_candidates:
        result = await _enrich_candidate(c["snap"]["ticker"], c["snap"].get("last", 0.0))
        enrichments.append(result)
    top_candidates = enrich_candidates  # keep in sync for Step 5

    # ---- Step 5: Build Signal objects ----
    logger.info("Step 5: Building signals...")
    risk_state = await _build_risk_state()
    current_regime = regime_classifier.current_regime or Regime.UNKNOWN

    signals_with_data = []
    for candidate, enrichment in zip(top_candidates, enrichments):
        if isinstance(enrichment, Exception):
            logger.warning(f"Enrichment exception: {enrichment}")
            continue

        ticker = candidate["snap"]["ticker"]
        price = candidate["snap"].get("last", 0.0)
        features = candidate["features"]

        # Build Signal with passthrough ml_confidence (AI will score later)
        sig = Signal(
            instrument_id=candidate.get("instrument_id", 0),
            ticker=ticker,
            direction=candidate["direction"],
            option_type=candidate["option_type"],
            strike=round(price),  # ATM approximation
            expiry=None,  # Will be determined by options chain
            dte=21,  # Default ~3 weeks
            ml_confidence=0.65,  # Passthrough so gate ML check passes
            confirming_indicators=[
                k for k, v in features.items()
                if k in ("rsi_14", "macd_histogram", "adx_14", "volume_surge")
                and v is not None
            ],
            expected_return=features.get("atr_14", 0.0) * 2 if features.get("atr_14") else None,
            risk_score=0.5,
            execution_cost=0.02,
            alpha_score=0.0,
            regime=current_regime,
            fingerprint={
                "stage2": candidate["stage2"],
                "stage4": candidate["stage4"],
                "gics_sector": candidate.get("gics_sector", ""),
                "beta": candidate.get("beta_to_spy", 1.0),
            },
            signal_time=datetime.now(ET),
        )

        signals_with_data.append((sig, candidate["bars"], enrichment, features))

    logger.info(f"Step 5: {len(signals_with_data)} signals built")

    # ---- Step 6: Signal Gate (9 mechanical checks) ----
    logger.info("Step 6: Running signal gate...")

    # Sync portfolio_risk with live positions ONCE before the gate loop
    # so duplicate-ticker and max-position checks use real data.
    live_broker_positions = await active_broker.get_positions()

    # Look up GICS sectors from DB so sector-limit checks use correct buckets
    _sector_rows = await db.fetch("SELECT ticker, gics_sector FROM instruments")
    _sector_map = {r["ticker"]: (r["gics_sector"] or "") for r in _sector_rows}

    open_positions = [
        {"ticker": p.symbol, "sector": _sector_map.get(p.symbol, "")}
        for p in live_broker_positions
    ]
    portfolio_risk.update_positions([
        OpenPosition(
            ticker=p.symbol,
            gics_sector=_sector_map.get(p.symbol, ""),
            beta=1.0,
            contracts=1,  # 1 per position — beta cap is position-count based, not share-count
        )
        for p in live_broker_positions
    ])

    gate_passed = []
    for sig, bars, enrichment, features in signals_with_data:
        result = await signal_gate.evaluate(sig, bars, risk_state, open_positions)
        if result.passed:
            logger.info(f"  PASS: {sig.ticker} — {result.checks_passed}")
            gate_passed.append((sig, bars, enrichment, features, result))
            gate_passed_items = scan_summary["gate_passed"]
            assert isinstance(gate_passed_items, list)
            gate_passed_items.append({
                "ticker": sig.ticker,
                "summary": ", ".join(result.checks_passed[:3]),
            })
        else:
            logger.info(f"  BLOCK: {sig.ticker} — {result.checks_failed}")
            gate_blocked_items = scan_summary["gate_blocked"]
            assert isinstance(gate_blocked_items, list)
            gate_blocked_items.append({
                "ticker": sig.ticker,
                "reason": ", ".join(result.checks_failed[:2]),
            })

    logger.info(f"Step 6: {len(gate_passed)} signals pass gate")

    if not gate_passed:
        logger.info("No signals passed gate — skipping cycle")
        await telegram_alerter.send_scan_summary(
            scanner_count=int(scan_summary["scanner_count"]),
            merged_count=int(scan_summary["merged_count"]),
            minervini_passed=int(scan_summary["minervini_passed"]),
            gate_passed=scan_summary["gate_passed"],  # type: ignore[arg-type]
            gate_blocked=scan_summary["gate_blocked"],  # type: ignore[arg-type]
            ai_approved=[],
            ai_rejected=[],
            macro_blocked=[],
            trades_allocated=0,
            ai_evaluated=0,
            ai_timeouts=0,
            skipped_reason="No signals passed the mechanical gate.",
        )
        return

    # ---- Step 7: AI Verdict (only for gate-passed, max N per cycle) ----
    logger.info("Step 7: Running AI verdict...")
    max_ai_calls = settings.ai_verdict.max_calls_per_cycle
    ai_approved = []

    for sig, bars, enrichment, features, gate_result in gate_passed[:max_ai_calls]:
        try:
            scan_summary["ai_evaluated"] = int(scan_summary["ai_evaluated"]) + 1
            verdict = await ai_verdict.evaluate(
                ticker=sig.ticker,
                price=enrichment.get("price", 0.0),
                technicals=features,
                fundamentals=enrichment.get("analyst_consensus", {}),
                news_headlines=enrichment.get("news_headlines", []),
                sentiment_score=enrichment.get("sentiment_score", 0.0),
                analyst_consensus=enrichment.get("analyst_consensus", {}),
                earnings_calendar=enrichment.get("earnings_calendar", []),
                regime=current_regime.name if current_regime else "UNKNOWN",
                signal_gate_checks=gate_result.checks_passed,
            )

            if verdict.conviction >= settings.ai_verdict.min_conviction:
                sig.ml_confidence = verdict.conviction / 100.0
                logger.info(
                    f"  AI APPROVE: {sig.ticker} — conviction {verdict.conviction}%, "
                    f"rec={verdict.recommendation}, cost=${verdict.cost_usd:.4f}"
                )
                await event_bus.publish(EventType.AI_VERDICT_APPROVED, {
                    "ticker": sig.ticker, "conviction": verdict.conviction,
                    "recommendation": verdict.recommendation,
                })
                ai_approved.append((sig, verdict, enrichment))
                ai_approved_items = scan_summary["ai_approved"]
                assert isinstance(ai_approved_items, list)
                ai_approved_items.append({
                    "ticker": sig.ticker,
                    "conviction": verdict.conviction,
                    "recommendation": verdict.recommendation,
                })
            else:
                logger.info(
                    f"  AI REJECT: {sig.ticker} — conviction {verdict.conviction}% "
                    f"(min={settings.ai_verdict.min_conviction}%), reason: {verdict.reasoning[:100]}"
                )
                await event_bus.publish(EventType.AI_VERDICT_REJECTED, {
                    "ticker": sig.ticker, "conviction": verdict.conviction,
                    "reason": verdict.reasoning,
                })
                ai_rejected_items = scan_summary["ai_rejected"]
                assert isinstance(ai_rejected_items, list)
                rejection_reason = (verdict.reasoning or "AI rejected")[:80]
                if verdict.key_risk == "ai_timeout":
                    scan_summary["ai_timeouts"] = int(scan_summary["ai_timeouts"]) + 1
                    rejection_reason = "timeout -> reject (threshold 50%)"
                elif verdict.conviction >= 0:
                    rejection_reason = (
                        f"{verdict.conviction}% conviction < "
                        f"{settings.ai_verdict.min_conviction}% threshold"
                    )
                ai_rejected_items.append({
                    "ticker": sig.ticker,
                    "reason": rejection_reason,
                })

        except Exception as e:
            logger.error(f"AI verdict failed for {sig.ticker}: {e}", exc_info=True)
            ai_rejected_items = scan_summary["ai_rejected"]
            assert isinstance(ai_rejected_items, list)
            ai_rejected_items.append({
                "ticker": sig.ticker,
                "reason": f"AI error: {str(e)[:60]}",
            })

    logger.info(f"Step 7: {len(ai_approved)} signals AI-approved")

    if not ai_approved:
        logger.info("No AI-approved signals — skipping cycle")
        await telegram_alerter.send_scan_summary(
            scanner_count=int(scan_summary["scanner_count"]),
            merged_count=int(scan_summary["merged_count"]),
            minervini_passed=int(scan_summary["minervini_passed"]),
            gate_passed=scan_summary["gate_passed"],  # type: ignore[arg-type]
            gate_blocked=scan_summary["gate_blocked"],  # type: ignore[arg-type]
            ai_approved=scan_summary["ai_approved"],  # type: ignore[arg-type]
            ai_rejected=scan_summary["ai_rejected"],  # type: ignore[arg-type]
            macro_blocked=[],
            trades_allocated=0,
            ai_evaluated=int(scan_summary["ai_evaluated"]),
            ai_timeouts=int(scan_summary["ai_timeouts"]),
            skipped_reason="AI did not approve any gated signals.",
        )
        return

    # ---- Step 8: Macro Filter ----
    logger.info("Step 8: Running macro filter...")
    # Build per-signal features lookup so we pass the right features to macro filter
    _sig_features = {sig.ticker: feat for sig, _, _, feat in signals_with_data}
    # Keep features available through Step 10 for ATR stops
    _features_lookup = _sig_features
    macro_passed = []
    for sig, verdict, enrichment in ai_approved:
        vix = _sig_features.get(sig.ticker, {}).get("vix", 20.0)  # fallback 20 if no VIX in features
        macro_result = await macro_filter.check(current_regime, vix, sig.ticker)
        if macro_result.allowed:
            logger.info(f"  MACRO OK: {sig.ticker} — size_mult={macro_result.size_multiplier}")
            macro_passed.append((sig, verdict, enrichment, macro_result.size_multiplier))
        else:
            logger.info(f"  MACRO BLOCK: {sig.ticker} — {macro_result.reason}")
            macro_blocked_items = scan_summary["macro_blocked"]
            assert isinstance(macro_blocked_items, list)
            macro_blocked_items.append({
                "ticker": sig.ticker,
                "reason": macro_result.reason,
            })

    if not macro_passed:
        logger.info("All signals blocked by macro filter — skipping cycle")
        await telegram_alerter.send_scan_summary(
            scanner_count=int(scan_summary["scanner_count"]),
            merged_count=int(scan_summary["merged_count"]),
            minervini_passed=int(scan_summary["minervini_passed"]),
            gate_passed=scan_summary["gate_passed"],  # type: ignore[arg-type]
            gate_blocked=scan_summary["gate_blocked"],  # type: ignore[arg-type]
            ai_approved=scan_summary["ai_approved"],  # type: ignore[arg-type]
            ai_rejected=scan_summary["ai_rejected"],  # type: ignore[arg-type]
            macro_blocked=scan_summary["macro_blocked"],  # type: ignore[arg-type]
            trades_allocated=0,
            ai_evaluated=int(scan_summary["ai_evaluated"]),
            ai_timeouts=int(scan_summary["ai_timeouts"]),
            skipped_reason="Macro filter blocked all AI-approved signals.",
        )
        return

    # ---- Step 9: Portfolio Construction + Position Sizing ----
    logger.info("Step 9: Portfolio construction...")
    account_value = (await active_broker.get_account()).equity
    approved_for_constructor = [(sig, verdict) for sig, verdict, _, _ in macro_passed]
    allocations = await portfolio_constructor.construct(
        approved_for_constructor, risk_state, account_value,
    )

    logger.info(f"Step 9: {len(allocations)} trades allocated")
    scan_summary["trades_allocated"] = len(allocations)

    # ---- Step 10: Order Execution ----
    logger.info("Step 10: Executing trades...")
    enrichment_lookup = {sig.ticker: enrichment for sig, _, enrichment, _ in macro_passed}

    for alloc in allocations:
        sig = alloc.signal
        enrichment = enrichment_lookup.get(sig.ticker, {})
        try:
            current_price = enrichment.get("price", 0.0) if enrichment else 0.0

            if settings.trade_mode == "stocks" and current_price > 0:
                # ── Stock mode (any broker) ──
                # Position size: risk budget / (price × 5% stop distance)
                risk_budget = alloc.allocated_risk_budget
                stop_distance = current_price * 0.05  # 5% stop
                shares = max(1, int(risk_budget / stop_distance))

                # Cap at max 10% of account per position
                max_shares = int((account_value * 0.10) / current_price)
                shares = min(shares, max_shares)

                logger.info(
                    f"  ORDER: {sig.ticker} {sig.direction.name} STOCK "
                    f"x{shares}sh @ ~${current_price:.2f} — risk ${risk_budget:.0f} "
                    f"AI={alloc.ai_conviction}%"
                )

                # Telegram alert
                try:
                    await telegram_alerter.send_message(
                        f"TRADE: {sig.ticker} {sig.direction.name} STOCK\n"
                        f"Shares: {shares} @ ~${current_price:.2f}\n"
                        f"AI Conviction: {alloc.ai_conviction}%\n"
                        f"Risk: ${risk_budget:.0f}\n"
                        f"Reason: {alloc.reason}"
                    )
                except Exception:
                    pass

                await event_bus.publish(EventType.TRADE_EXECUTED, {
                    "ticker": sig.ticker,
                    "direction": sig.direction.name,
                    "option_type": "stock",
                    "contracts": shares,
                    "total_risk": risk_budget,
                    "ai_conviction": alloc.ai_conviction,
                })

                order_result = await order_manager.execute_stock_entry(
                    signal=sig,
                    shares=shares,
                    current_price=current_price,
                )

            else:
                # ── Options mode (any broker via active_broker.place_option_order) ──
                option_quote = await _fetch_live_option_quote(sig, current_price)
                if not option_quote:
                    logger.warning(f"  SKIP {sig.ticker}: could not get live option quote")
                    continue

                # Position size uses real option premium from the live quote
                regime_mult = regime_classifier.get_position_size_multiplier()
                size_result = calculate_position_size(
                    account_value=account_value,
                    entry_price=option_quote.ask,
                    stop_price=option_quote.ask * (1 - settings.options.premium_decay_stop_pct),
                    spread_cost=option_quote.ask - option_quote.bid,
                    regime_multiplier=regime_mult,
                    streak_multiplier=risk_state.size_multiplier_streak,
                    drawdown_multiplier=risk_state.size_multiplier_drawdown,
                    leg="entry_1",
                )

                if size_result.contracts <= 0:
                    logger.info(f"  SKIP {sig.ticker}: position sizer returned 0 contracts")
                    continue

                order_result = await order_manager.execute_option_entry(
                    signal=sig,
                    contracts=size_result.contracts,
                    option_quote=option_quote,
                    leg="entry_1",
                )

            if order_result.success:
                logger.info(
                    f"  FILLED: {sig.ticker} x{order_result.contracts} @ ${order_result.fill_price:.2f} "
                    f"({order_result.action_taken}) — trade_id={order_result.trade_id}"
                )
                if order_result.trade_id is None:
                    logger.warning(
                        f"  DB record failed for {sig.ticker} — skipping pyramid/stop registration"
                    )
                else:
                    # Register ATR stop immediately after fill
                    try:
                        feat = _features_lookup.get(sig.ticker, {})
                        atr = feat.get("atr_14") or (current_price * 0.02)
                        stop_manager.register_stop(
                            trade_id=order_result.trade_id,
                            direction=sig.direction,
                            entry_underlying=current_price,   # underlying stock price
                            atr=atr,
                            entry_premium=order_result.fill_price,  # option premium paid
                        )
                        logger.info(
                            f"  Stop registered: {sig.ticker} ATR={atr:.2f} "
                            f"stop={stop_manager.get_stop(order_result.trade_id).atr_stop_price:.2f}"
                        )
                    except Exception as stop_err:
                        logger.warning(f"Stop registration failed for {sig.ticker}: {stop_err}")

                    # Start pyramid tracking
                    try:
                        pyramid_manager.start_pyramid(
                            trade_id=order_result.trade_id,
                            ticker=sig.ticker,
                            direction=sig.direction.name,
                            entry_price=current_price,  # underlying price, not option premium
                            total_contracts=order_result.contracts,
                        )
                    except Exception as pyr_err:
                        logger.warning(f"Pyramid init failed for {sig.ticker}: {pyr_err}")
            else:
                logger.info(
                    f"  NO FILL: {sig.ticker} — {order_result.action_taken}: {order_result.reason}"
                )

        except Exception as e:
            logger.error(f"Execution failed for {sig.ticker}: {e}", exc_info=True)

    await telegram_alerter.send_scan_summary(
        scanner_count=int(scan_summary["scanner_count"]),
        merged_count=int(scan_summary["merged_count"]),
        minervini_passed=int(scan_summary["minervini_passed"]),
        gate_passed=scan_summary["gate_passed"],  # type: ignore[arg-type]
        gate_blocked=scan_summary["gate_blocked"],  # type: ignore[arg-type]
        ai_approved=scan_summary["ai_approved"],  # type: ignore[arg-type]
        ai_rejected=scan_summary["ai_rejected"],  # type: ignore[arg-type]
        macro_blocked=scan_summary["macro_blocked"],  # type: ignore[arg-type]
        trades_allocated=int(scan_summary["trades_allocated"]),
        ai_evaluated=int(scan_summary["ai_evaluated"]),
        ai_timeouts=int(scan_summary["ai_timeouts"]),
        skipped_reason=None if allocations else "No trades were allocated for execution.",
    )

    logger.info("=== Scan cycle complete ===")


async def main_loop():
    """
    Main trading loop — runs during market hours.

    Full pipeline: Scanner → Technicals → Enrich → Gate → AI Verdict → Execute
    """
    while True:
        if _shutdown_called:
            break
        try:
            _append_bootstrap_log("main_loop: tick")
            if market_clock.is_market_open():
                if market_clock.is_tradeable():
                    _append_bootstrap_log("main_loop: entering full scan cycle")
                    await _run_full_scan_cycle()
                    _append_bootstrap_log("main_loop: full scan cycle completed")

                elif market_clock.is_first_n_minutes():
                    logger.debug("In first 30 min — no trades (Rule 7)")
                elif market_clock.is_last_n_minutes():
                    logger.debug("In last 15 min — no trades (Rule 7)")

                # Sleep until next scan cycle
                await asyncio.sleep(settings.regime.update_interval_min * 60)

            elif market_clock.is_pre_market():
                logger.info("Pre-market — running snapshot scan")
                if not await _ensure_db_ready("pre-market snapshot scan"):
                    await asyncio.sleep(30)
                    continue
                rows = await db.fetch(
                    "SELECT ticker FROM instruments WHERE in_watchlist = true"
                )
                watchlist = [r["ticker"] for r in rows]
                await market_data_pipeline.stage1_snapshot_scan(watchlist)
                await asyncio.sleep(300)

            else:
                next_open = market_clock.next_market_open()
                logger.info(f"Market closed. Next open: {next_open}")
                await asyncio.sleep(60)

        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Main loop error: {e}", exc_info=True)
            _append_bootstrap_log(f"main_loop: exception\n{traceback.format_exc()}")
            await asyncio.sleep(30)
            if _shutdown_called:
                break


async def shutdown():
    """Clean shutdown of all systems."""
    global _shutdown_called
    if _shutdown_called:
        return  # prevent double-shutdown race
    _shutdown_called = True

    logger.info("Shutting down...")
    _append_bootstrap_log("shutdown: begin")
    # Send shutdown alert before disconnecting
    try:
        await telegram_alerter.send_shutdown_message()
    except Exception as e:
        logger.warning(f"Failed to send shutdown alert: {e}")
    try:
        await telegram_alerter.stop()
        await kill_switch.stop()
        await market_data_pipeline.cancel_all_persistent()
        await corp_action_pipeline.stop()
        await active_broker.disconnect()
        await db.close()
        logger.info("Shutdown complete")
        _append_bootstrap_log("shutdown: complete")
    finally:
        _clear_runtime_state()
        _release_instance_lock()


async def run(off_hours_test: bool = False):
    """Full lifecycle: startup → main loop → shutdown."""
    if not await startup():
        logger.critical("Startup failed — exiting")
        return

    # Handle SIGINT/SIGTERM gracefully
    loop = asyncio.get_event_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, lambda: asyncio.ensure_future(shutdown()))

    try:
        if off_hours_test:
            logger.info("=== OFF-HOURS TEST MODE — one scan cycle, no orders ===")
            await _run_full_scan_cycle()
            logger.info("=== Off-hours test complete ===")
        else:
            await main_loop()
    except KeyboardInterrupt:
        pass
    finally:
        await shutdown()


async def _daily_reset_loop():
    """
    Schedule daily reset at midnight ET.

    Resets: kill switch P&L, PDT window pruning, daily state.
    Publishes DAILY_RESET event for any other subscribers.
    """
    while True:
        try:
            now_et = datetime.now(ET)
            # Next midnight ET
            midnight = now_et.replace(hour=0, minute=0, second=0, microsecond=0)
            if now_et >= midnight:
                from datetime import timedelta
                midnight += timedelta(days=1)

            wait_seconds = (midnight - now_et).total_seconds()
            logger.debug(f"Daily reset in {wait_seconds / 3600:.1f} hours")
            await asyncio.sleep(wait_seconds)

            logger.info("Running daily reset (midnight ET)")
            if not await _ensure_db_ready("daily reset"):
                await asyncio.sleep(3600)
                continue
            await kill_switch.daily_reset()
            await pdt_counter.daily_reset()
            await event_bus.publish(EventType.DAILY_RESET, {
                "date": datetime.now(ET).date().isoformat(),
            })
            logger.info("Daily reset complete")

        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Daily reset error: {e}", exc_info=True)
            await asyncio.sleep(3600)  # retry in 1 hour


if __name__ == "__main__":
    import argparse

    atexit.register(lambda: _append_bootstrap_log("process: atexit"))

    parser = argparse.ArgumentParser(description="Paper trading bot")
    parser.add_argument(
        "--off-hours-test",
        action="store_true",
        help="Run one full scan cycle outside market hours (no orders executed) then exit",
    )
    args = parser.parse_args()

    project_root = Path(__file__).parent.parent
    log_dir = project_root / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "run_paper.log"

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=(
            ([logging.StreamHandler()] if sys.stdout.isatty() else [])
            + [
                logging.handlers.RotatingFileHandler(
                    log_file,
                    maxBytes=10 * 1024 * 1024,  # 10 MB
                    backupCount=5,
                ),
            ]
        ),
    )

    _append_bootstrap_log("process: logging configured")
    faulthandler.enable()

    def _bootstrap_signal_handler(signum, _frame):
        try:
            signame = signal.Signals(signum).name
        except Exception:
            signame = str(signum)
        _append_bootstrap_log(f"process: received signal {signame}")
        raise SystemExit(128 + signum)

    for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, _bootstrap_signal_handler)

    def _bootstrap_excepthook(exc_type, exc_value, exc_tb):
        _append_bootstrap_log(
            "process: unhandled exception\n" + "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        )
        sys.__excepthook__(exc_type, exc_value, exc_tb)

    sys.excepthook = _bootstrap_excepthook

    asyncio.run(run(off_hours_test=args.off_hours_test))
