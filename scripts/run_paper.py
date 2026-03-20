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
import logging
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
from app.process_bootstrap import configure_process_logging, install_process_guards
from app.runtime_state import (
    append_bootstrap_log,
    clear_runtime_state,
    read_runtime_state,
    write_runtime_state,
)
from app.service_lock import acquire_instance_lock, release_instance_lock
from engine.scan_cycle import ScanCycleDependencies, run_full_scan_cycle as run_engine_scan_cycle
from core.events import event_bus, EventType
from core.clock import market_clock
from core.models import Signal, Regime, Direction, OptionType, RiskState, Bar, Timeframe
from db.connection import db
from data.ibkr_connector import ibkr           # used only for IBKR-specific paths (options, Greeks)
from data.execution import execution_broker
from data.corporate_actions import corp_action_pipeline
from data.market import market_data_provider
from data.research import research_service
from features.technical import compute_technical_features
from strategy.minervini_filter import check_stage2, check_stage4
from strategy.regime_classifier import regime_classifier, seed_classifier_from_cached_vix
from strategy.signal_gate import signal_gate
from strategy.ai_verdict import ai_verdict
from strategy.macro_filter import macro_filter
from strategy.portfolio_constructor import portfolio_constructor
from strategy.options_policy import resolve_options_policy
from risk.portfolio_risk import portfolio_risk, OpenPosition
from risk.pdt_counter import pdt_counter
from risk.kill_switch import kill_switch
from risk.drawdown_tracker import drawdown_tracker
from risk.position_sizer import calculate_position_size
from execution.service import execution_service
from execution.reconciliation import (
    broker_identity,
    db_trade_identity,
    startup_reconciliation_service,
)
from execution.order_manager import order_manager
from execution.pyramid_manager import pyramid_manager
from execution.stop_manager import stop_manager
from monitoring.telegram_alerts import telegram_alerter
from monitoring.service_health import monitoring_state

logger = logging.getLogger(__name__)

ET = ZoneInfo("US/Eastern")

# Track shutdown state to prevent double-shutdown
_shutdown_called = False

# Resolved once at startup — "ibkr" or "alpaca"
# Reads settings.broker first; falls back to legacy alpaca.enabled flag.
_BROKER_NAME: str = settings.broker or ("alpaca" if settings.alpaca.enabled else "ibkr")

# In-memory profit target tracking — keyed by trade_id, value is set of
# multiplier strings already hit ("1x", "2x", "3x", "5x").
_profit_targets_hit: dict[int, set] = {}
_premium_quote_miss_counts: dict[int, int] = {}
_option_peak_premiums: dict[int, float] = {}

# Earnings proximity cache — ticker → (nearest_earnings_date | None, fetched_at)
# TTL: 4 hours. Prevents hammering Finnhub once per monitor loop iteration.
_earnings_cache: dict[str, tuple[date_type | None, datetime]] = {}
_EARNINGS_CACHE_TTL = timedelta(hours=4)

# Current monitor sleep interval in seconds — updated each loop based on open DTEs.
_current_monitor_interval: int = 60


async def _ensure_db_ready(context: str) -> bool:
    """Initialize and verify the DB pool if it is not ready."""
    if not db.is_initialized:
        logger.warning(f"[db] Pool not initialized during {context}; reinitializing")
        await db.init()

    if not await db.health_check():
        logger.error(f"[db] Health check failed during {context}")
        return False

    return True


def _collect_db_only_open_trade_ids(
    reconciliation_items: list,
    *,
    source: str,
) -> set[int]:
    """Collect DB-only open trade ids so runtime logic can avoid managing ghost positions."""
    trade_ids: set[int] = set()

    for item in reconciliation_items:
        if getattr(item, "issue_type", None) != "db_only_open_trade":
            continue
        trade_id = getattr(item, "db_trade_id", None)
        if trade_id is None:
            continue
        trade_id = int(trade_id)
        identity = getattr(item, "identity", None)
        logger.warning(
            "[reconcile] Ignoring db-only open trade for live management: trade_id=%s label=%s source=%s",
            trade_id,
            identity.label() if identity is not None else f"trade_id={trade_id}",
            source,
        )
        trade_ids.add(trade_id)
    return trade_ids


def _bootstrap_options_regime_cache() -> float | None:
    """Seed cached VIX history for options mode so regime sizing can classify on first scan."""
    if settings.trade_mode != "options":
        return None

    current_vix = seed_classifier_from_cached_vix(regime_classifier)
    logger.info(
        "Seeded options regime cache from VIX history: latest=%.2f samples=%d",
        current_vix,
        regime_classifier.get_status()["vix_history_length"],
    )
    return current_vix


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
    try:
        if settings.trade_mode == "options":
            result = await order_manager.execute_option_exit(
                trade_id=trade_id, contracts=contracts, reason=reason, is_partial=is_partial,
            )
        else:
            result = await order_manager.execute_stock_exit(trade_id=trade_id)
    except Exception as exc:
        logger.error("Trade exit execution error for trade_id=%s: %s", trade_id, exc, exc_info=True)
        try:
            await telegram_alerter.send_trade_error_alert(
                trade_id=trade_id,
                contracts=contracts,
                reason=reason,
                error=str(exc),
            )
        except Exception as alert_error:
            logger.warning("Failed to send trade execution error alert for trade_id=%s: %s", trade_id, alert_error)
        return False
    if not result.success:
        try:
            error_text = getattr(result, "reason", None) or getattr(result, "error", None) or "execution_failed"
            await telegram_alerter.send_trade_error_alert(
                trade_id=trade_id,
                contracts=contracts,
                reason=reason,
                error=str(error_text),
            )
        except Exception as alert_error:
            logger.warning("Failed to send trade execution error alert for trade_id=%s: %s", trade_id, alert_error)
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


async def _check_option_profit_targets(
    trade_id: int,
    stop: "ActiveStop",
    current_premium: float,
    remaining_contracts: int,
    *,
    remaining_dte: int | None = None,
    options_policy: "OptionsModePolicy | None" = None,
) -> None:
    """Option-aware profit ladder for long-premium options."""
    if settings.trade_mode != "options" or stop.entry_premium <= 0 or current_premium <= 0:
        return
    if stop.direction != Direction.LONG:
        return

    policy = options_policy or resolve_options_policy(settings_obj=settings)
    if policy.mode_name != "aggressive":
        return

    gain_pct = (current_premium / stop.entry_premium) - 1.0
    hits = _profit_targets_hit.setdefault(trade_id, set())

    first_hit_key = "opt_first_trim"
    second_hit_key = "opt_second_trim"
    final_hit_key = "opt_final_exit"
    effective_giveback_exit_pct = policy.post_trim_giveback_exit_pct
    if remaining_dte is not None and int(remaining_dte) <= (policy.min_remaining_dte_exit + 2):
        effective_giveback_exit_pct = min(
            effective_giveback_exit_pct,
            policy.low_dte_post_trim_giveback_exit_pct,
        )

    # Strategy C for aggressive mode is a full exit on the first profit hit,
    # so single-lot trades never enter runner logic.
    if remaining_contracts == 1 and gain_pct >= policy.first_profit_trim_gain_pct and first_hit_key not in hits:
        hits.add(first_hit_key)
        success = await _exit_trade(
            trade_id,
            1,
            "premium_profit_full_exit",
            is_partial=False,
        )
        if success:
            _profit_targets_hit.pop(trade_id, None)
            _premium_quote_miss_counts.pop(trade_id, None)
            _option_peak_premiums.pop(trade_id, None)
            stop_manager.remove_stops(trade_id)
            pyramid_manager.remove(trade_id)
        else:
            hits.discard(first_hit_key)
        return

    # Multi-lot aggressive trades also fully exit on the first profit hit when
    # the mode policy sets first_profit_trim_fraction to 1.0.
    if gain_pct >= policy.first_profit_trim_gain_pct and first_hit_key not in hits:
        hits.add(first_hit_key)
        if remaining_contracts >= 2:
            contracts_to_exit = max(
                1,
                int(math.ceil(remaining_contracts * policy.first_profit_trim_fraction)),
            )
            is_full_exit = contracts_to_exit >= remaining_contracts
            success = await _exit_trade(
                trade_id,
                contracts_to_exit,
                "premium_profit_first_trim" if not is_full_exit else "premium_profit_full_exit",
                is_partial=not is_full_exit,
            )
            if not success:
                hits.discard(first_hit_key)
            elif is_full_exit:
                _profit_targets_hit.pop(trade_id, None)
                _premium_quote_miss_counts.pop(trade_id, None)
                _option_peak_premiums.pop(trade_id, None)
                stop_manager.remove_stops(trade_id)
                pyramid_manager.remove(trade_id)
                return
            else:
                _option_peak_premiums[trade_id] = max(
                    current_premium,
                    _option_peak_premiums.get(trade_id, current_premium),
                )
    elif first_hit_key in hits:
        peak_premium = max(_option_peak_premiums.get(trade_id, current_premium), current_premium)
        _option_peak_premiums[trade_id] = peak_premium
        if peak_premium > 0:
            giveback_pct = 1.0 - (current_premium / peak_premium)
            if (
                giveback_pct >= effective_giveback_exit_pct
                and gain_pct > 0
                and remaining_contracts > 0
            ):
                success = await _exit_trade(
                    trade_id,
                    remaining_contracts,
                    "premium_giveback_after_trim",
                    is_partial=False,
                )
                if success:
                    _profit_targets_hit.pop(trade_id, None)
                    _premium_quote_miss_counts.pop(trade_id, None)
                    _option_peak_premiums.pop(trade_id, None)
                    stop_manager.remove_stops(trade_id)
                    pyramid_manager.remove(trade_id)
                    return

    if gain_pct >= policy.second_profit_trim_gain_pct and second_hit_key not in hits:
        hits.add(second_hit_key)
        contracts_to_exit = max(
            1,
            int(math.ceil(remaining_contracts * policy.second_profit_trim_fraction)),
        )
        success = await _exit_trade(
            trade_id,
            min(contracts_to_exit, remaining_contracts),
            "premium_profit_second_trim",
            is_partial=remaining_contracts > 1,
        )
        if not success:
            hits.discard(second_hit_key)

    if gain_pct >= policy.final_profit_exit_gain_pct and final_hit_key not in hits:
        hits.add(final_hit_key)
        success = await _exit_trade(trade_id, remaining_contracts, "premium_profit_100pct", is_partial=False)
        if success:
            _profit_targets_hit.pop(trade_id, None)
            _premium_quote_miss_counts.pop(trade_id, None)
            _option_peak_premiums.pop(trade_id, None)
            stop_manager.remove_stops(trade_id)
            pyramid_manager.remove(trade_id)
        else:
            hits.discard(final_hit_key)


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
        calendar = await research_service.get_earnings_calendar(ticker)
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


def _should_force_option_exit_for_remaining_dte(
    remaining_dte: int | None,
    options_policy: "OptionsModePolicy | None" = None,
) -> bool:
    if settings.trade_mode != "options" or remaining_dte is None:
        return False

    policy = options_policy or resolve_options_policy(settings_obj=settings)
    return int(remaining_dte) < policy.min_remaining_dte_exit


def _is_pid_running(pid: int) -> bool:
    try:
        import os
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _build_broker_position_map(broker_positions: list) -> dict[tuple, object]:
    position_map: dict[tuple, object] = {}
    for broker_position in broker_positions:
        identity = broker_identity(broker_position)
        if identity is None:
            continue
        position_map[identity.as_key()] = broker_position
    return position_map


def _resolve_live_contracts(trade_row, broker_position_map: dict[tuple, object]) -> int:
    broker_position = broker_position_map.get(db_trade_identity(trade_row).as_key())
    if broker_position is None:
        return int(trade_row["contracts"])

    live_contracts = abs(int(broker_position.qty))
    db_contracts = abs(int(trade_row["contracts"]))
    if live_contracts != db_contracts:
        logger.warning(
            "[monitor] Using broker quantity for trade_id=%s %s: broker=%s db=%s",
            trade_row["trade_id"],
            trade_row["ticker"],
            live_contracts,
            db_contracts,
        )
    return live_contracts


def _resolve_trade_thesis_direction(trade_row) -> Direction:
    """Resolve the underlying thesis direction for live trade management."""
    option_type = (trade_row.get("option_type") or "").lower() if isinstance(trade_row, dict) else (
        (trade_row["option_type"] or "").lower()
    )
    direction_value = trade_row.get("direction") if isinstance(trade_row, dict) else trade_row["direction"]

    if direction_value == "long" and option_type in {"put", "p"}:
        return Direction.SHORT
    if direction_value == "long":
        return Direction.LONG
    return Direction.SHORT


def _should_force_assignment_exit(*, trade_row, current_underlying: float, remaining_dte: int | None) -> bool:
    if remaining_dte is None or int(remaining_dte) > 3:
        return False
    if trade_row["direction"] != "short":
        return False

    option_type = (trade_row["option_type"] or "").lower()
    strike = float(trade_row["strike"]) if trade_row["strike"] is not None else None
    if strike is None:
        return False

    if option_type in {"put", "p"}:
        return current_underlying < strike
    if option_type in {"call", "c"}:
        return current_underlying > strike
    return False


def _should_force_stale_option_quote_exit(*, trade_row, miss_count: int, remaining_dte: int | None) -> bool:
    if miss_count < 3:
        return False
    if settings.trade_mode != "options":
        return False

    policy = resolve_options_policy(settings_obj=settings)
    if remaining_dte is None:
        return False
    threshold = policy.min_remaining_dte_exit + 2
    if trade_row["direction"] == "short":
        threshold = max(threshold, 7)
    return int(remaining_dte) <= threshold


async def _run_startup_reconciliation() -> dict:
    """Reconcile broker positions against DB state and persist a startup report."""
    live_positions = await execution_broker.get_positions()
    report = await startup_reconciliation_service.reconcile_startup_positions(live_positions)

    summary = report.summary()
    summary["db_only_unmanaged_count"] = len(_collect_db_only_open_trade_ids(
        report.items,
        source="startup_reconciliation",
    ))
    logger.info(
        "[reconcile] Startup reconciliation: matched=%s broker_only=%s db_only=%s "
        "qty_mismatch=%s repaired=%s unsupported=%s unmanaged=%s",
        summary["matched_count"],
        summary["broker_only_count"],
        summary["db_only_count"],
        summary["qty_mismatch_count"],
        summary["repair_actions_count"],
        summary["unsupported_count"],
        summary["db_only_unmanaged_count"],
    )

    for item in report.items:
        level = logger.warning if item.issue_type in {"db_only_open_trade", "quantity_mismatch", "unsupported_broker_position"} else logger.info
        level(
            "[reconcile] %s action=%s label=%s broker_qty=%s db_qty=%s db_trade_id=%s",
            item.issue_type,
            item.action,
            item.identity.label(),
            item.broker_qty,
            item.db_qty,
            item.db_trade_id,
        )

    await monitoring_state.record_event(
        "INFO",
        "STARTUP_RECONCILIATION_COMPLETE",
        (
            "Startup reconciliation completed: "
            f"matched={summary['matched_count']} "
            f"broker_only={summary['broker_only_count']} "
            f"db_only={summary['db_only_count']} "
            f"qty_mismatch={summary['qty_mismatch_count']} "
            f"repaired={summary['repair_actions_count']}"
        ),
        payload=summary,
    )

    for item in report.items:
        if item.issue_type == "broker_only_position" and item.action == "adopted_into_db":
            severity = "INFO"
            event_type = "STARTUP_RECONCILE_ADOPTED"
        elif item.issue_type == "unsupported_broker_position":
            severity = "WARNING"
            event_type = "STARTUP_RECONCILE_UNSUPPORTED"
        elif item.issue_type == "db_only_open_trade":
            severity = "WARNING"
            event_type = "STARTUP_RECONCILE_DB_ONLY"
        elif item.issue_type == "quantity_mismatch":
            severity = "WARNING"
            event_type = "STARTUP_RECONCILE_QTY_MISMATCH"
        else:
            continue
        await monitoring_state.record_event(
            severity,
            event_type,
            f"{item.identity.label()} ({item.action})",
            payload={
                "asset_class": item.identity.asset_class,
                "ticker": item.identity.ticker,
                "broker_qty": item.broker_qty,
                "db_qty": item.db_qty,
                "db_trade_id": item.db_trade_id,
                **item.details,
            },
        )

    return summary


async def _monitor_open_positions() -> None:
    """
    Check all open trades for stop triggers, trailing stop updates,
    profit target levels, and pyramid add opportunities.

    Called every 60 seconds by _position_monitor_loop().
    """
    try:
        if not await _ensure_db_ready("position monitor"):
            return

        broker_positions = await execution_broker.get_positions()
        runtime_report = await startup_reconciliation_service.reconcile_runtime_positions(broker_positions)
        ignored_db_only_trade_ids = _collect_db_only_open_trade_ids(
            runtime_report.items,
            source="runtime_reconciliation",
        )
        if runtime_report.items or runtime_report.repair_actions_count:
            summary = runtime_report.summary()
            logger.warning(
                "[monitor] Runtime reconciliation: matched=%s broker_only=%s db_only=%s "
                "qty_mismatch=%s repaired=%s unsupported=%s unmanaged=%s",
                summary["matched_count"],
                summary["broker_only_count"],
                summary["db_only_count"],
                summary["qty_mismatch_count"],
                summary["repair_actions_count"],
                summary["unsupported_count"],
                len(ignored_db_only_trade_ids),
            )
        broker_position_map = _build_broker_position_map(broker_positions)

        open_trades = await db.fetch(
            """
            SELECT t.trade_id, i.ticker, t.direction, t.contracts, t.entry_price, t.option_type,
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

        managed_open_trades = [
            trade_row
            for trade_row in open_trades
            if trade_row["trade_id"] not in ignored_db_only_trade_ids
        ]
        if not managed_open_trades:
            return

        # Update sleep interval for next loop based on current open position DTEs
        global _current_monitor_interval
        _current_monitor_interval = _get_monitor_interval(managed_open_trades)
        logger.debug(
            f"[monitor] Checking {len(managed_open_trades)}/{len(open_trades)} managed open trade(s) "
            f"(next interval={_current_monitor_interval}s)"
        )

        for trade_row in managed_open_trades:
            trade_id = trade_row["trade_id"]
            ticker = trade_row["ticker"]
            remaining_contracts = _resolve_live_contracts(trade_row, broker_position_map)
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
                                _premium_quote_miss_counts.pop(trade_id, None)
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
                        if _should_force_option_exit_for_remaining_dte(
                            remaining_dte=trade_dte,
                        ):
                            remaining_dte = int(trade_dte) if trade_dte is not None else 0
                            hold_floor = resolve_options_policy(settings_obj=settings).min_remaining_dte_exit
                            logger.warning(
                                f"[monitor] REMAINING DTE FLOOR: {ticker} trade_id={trade_id} "
                                f"remaining {remaining_dte}d < floor {hold_floor}d — forcing exit"
                            )
                            success = await _exit_trade(
                                trade_id, remaining_contracts, "remaining_dte_floor", is_partial=False
                            )
                            if success:
                                _profit_targets_hit.pop(trade_id, None)
                                _premium_quote_miss_counts.pop(trade_id, None)
                                stop_manager.remove_stops(trade_id)
                                pyramid_manager.remove(trade_id)
                                try:
                                    await telegram_alerter.send_message(
                                        f"REMAINING DTE EXIT: {ticker} trade_id={trade_id}\n"
                                        f"Remaining DTE {remaining_dte}d < floor {hold_floor}d"
                                    )
                                except Exception:
                                    pass
                            continue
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
                            _premium_quote_miss_counts.pop(trade_id, None)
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
                snapshots = await market_data_provider.stage1_snapshot_scan([ticker])
                snap = next((s for s in snapshots if s.get("ticker") == ticker), None)
                if not snap or not snap.get("last"):
                    logger.debug(f"[monitor] No price for {ticker} — skipping")
                    continue
                current_underlying = float(snap["last"])

                # Get current option premium (if options mode)
                current_premium = 0.0
                premium_fetched = False   # True only when we got a real quote
                stop = stop_manager.get_stop(trade_id)

                if (
                    trade_row["option_type"] not in (None, "stk")
                    and stop is None
                    and float(trade_row["entry_price"] or 0) > 0
                ):
                    direction = _resolve_trade_thesis_direction(trade_row)
                    stop = stop_manager.register_stop(
                        trade_id=trade_id,
                        direction=direction,
                        entry_underlying=current_underlying,
                        atr=0.0,
                        entry_premium=float(trade_row["entry_price"]),
                    )
                    logger.warning(
                        "[monitor] Reconstructed premium-only stop for trade_id=%s %s after restart/reconcile",
                        trade_id,
                        ticker,
                    )

                if _should_force_assignment_exit(
                    trade_row=trade_row,
                    current_underlying=current_underlying,
                    remaining_dte=int(trade_dte) if trade_dte is not None else None,
                ):
                    logger.warning(
                        f"[monitor] ASSIGNMENT RISK: {ticker} trade_id={trade_id} "
                        f"remaining_dte={trade_dte} — forcing exit"
                    )
                    success = await _exit_trade(trade_id, remaining_contracts, "assignment_risk", is_partial=False)
                    if success:
                        _profit_targets_hit.pop(trade_id, None)
                        _premium_quote_miss_counts.pop(trade_id, None)
                        stop_manager.remove_stops(trade_id)
                        pyramid_manager.remove(trade_id)
                    continue

                if settings.trade_mode == "options" and stop and stop.entry_premium > 0:
                    option_type = trade_row["option_type"]
                    strike = float(trade_row["strike"])
                    expiry = trade_row["expiry"]
                    right = "C" if option_type in ("call", "C") else "P"

                    expiry_date = expiry if isinstance(expiry, date_type) else None
                    if expiry_date:
                        chain = await market_data_provider.get_option_chain(ticker)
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
                        misses = _premium_quote_miss_counts.get(trade_id, 0) + 1
                        _premium_quote_miss_counts[trade_id] = misses
                        logger.warning(
                            f"[monitor] No live premium for {ticker} trade_id={trade_id} "
                            f"(miss #{misses}) — skipping premium decay check this cycle"
                        )
                        if _should_force_stale_option_quote_exit(
                            trade_row=trade_row,
                            miss_count=misses,
                            remaining_dte=int(trade_dte) if trade_dte is not None else None,
                        ):
                            success = await _exit_trade(
                                trade_id,
                                remaining_contracts,
                                "stale_option_quote",
                                is_partial=False,
                            )
                            if success:
                                _profit_targets_hit.pop(trade_id, None)
                                _premium_quote_miss_counts.pop(trade_id, None)
                                stop_manager.remove_stops(trade_id)
                                pyramid_manager.remove(trade_id)
                            continue
                    else:
                        _premium_quote_miss_counts.pop(trade_id, None)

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
                            _premium_quote_miss_counts.pop(trade_id, None)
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
                    if premium_fetched:
                        await _check_option_profit_targets(
                            trade_id,
                            stop,
                            current_premium,
                            remaining_contracts,
                            remaining_dte=int(trade_dte) if trade_dte is not None else None,
                            options_policy=resolve_options_policy(settings_obj=settings),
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
    previous_state = read_runtime_state()
    append_bootstrap_log("startup: begin")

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

    lock_acquired, lock_pid = acquire_instance_lock()
    if not lock_acquired:
        logger.critical(
            "Another run_paper.py instance is already active "
            f"(lock pid={lock_pid}). Refusing duplicate startup."
        )
        return False

    started = False
    try:
        write_runtime_state("starting")
        # 1. Database
        if not await _ensure_db_ready("startup"):
            logger.critical("Database health check failed during startup")
            append_bootstrap_log("startup: database health check failed")
            return False
        await execution_service.ensure_schema()
        await startup_reconciliation_service.ensure_schema()
        await monitoring_state.ensure_schema()
        stale_runtime_recovered = False
        stale_runtime_details = None
        if previous_state and previous_state.get("pid") != os.getpid():
            previous_pid = int(previous_state.get("pid", 0) or 0)
            if previous_pid and not _is_pid_running(previous_pid):
                stale_runtime_recovered = True
                stale_runtime_details = {
                    "previous_pid": previous_pid,
                    "previous_status": previous_state.get("status"),
                    "updated_at": previous_state.get("updated_at"),
                }
                append_bootstrap_log(
                    f"startup: replacing stale runtime state pid={previous_pid} "
                    f"status={previous_state.get('status', 'unknown')}"
                )
        await monitoring_state.write_heartbeat(
            "starting",
            details={
                "mode": settings.mode,
                "broker": settings.broker,
                "trade_mode": settings.trade_mode,
                "stale_runtime_recovered": stale_runtime_recovered,
            },
        )
        if stale_runtime_recovered and stale_runtime_details:
            await monitoring_state.record_event(
                "WARNING",
                "STALE_RUNTIME_STATE_RECOVERED",
                "Recovered stale runtime state from prior dead process",
                payload=stale_runtime_details,
            )
        logger.info("Database connected")
        append_bootstrap_log("startup: database connected")
        _bootstrap_options_regime_cache()

        # 2. Load persisted state
        await pdt_counter.load_state()
        logger.info(
            f"PDT state: {pdt_counter.day_trade_count} day trades, "
            f"swing_only={pdt_counter.swing_only_mode}"
        )

        # 3. Connect to broker (IBKR or Alpaca — driven by settings.broker)
        broker_name = _BROKER_NAME
        logger.info(f"Connecting to broker: {broker_name}")

        connected = await execution_broker.connect()
        if not connected:
            logger.critical(f"Failed to connect to {broker_name}")
            append_bootstrap_log(f"startup: broker connect failed ({broker_name})")
            return False

        acct = await execution_broker.get_account()
        logger.info(
            f"{broker_name.upper()} connected — account={acct.account_id[:8]}... "
            f"equity=${acct.equity:,.0f} buying_power=${acct.buying_power:,.0f}"
        )

        reconciliation_summary = await _run_startup_reconciliation()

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
        append_bootstrap_log("startup: ready")
        write_runtime_state("ready", broker=_BROKER_NAME, market_open=market_clock.is_market_open())
        await monitoring_state.write_heartbeat(
            "ready",
            details={
                "market_open": market_clock.is_market_open(),
                "broker": _BROKER_NAME,
                "trade_mode": settings.trade_mode,
                "startup_reconciliation": reconciliation_summary,
                "stale_runtime_recovered": stale_runtime_recovered,
            },
        )
        await monitoring_state.record_event(
            "INFO",
            "STARTUP_READY",
            "Trading runtime reached ready state",
            payload={"broker": _BROKER_NAME, "trade_mode": settings.trade_mode},
        )
        started = True
        return True
    except Exception:
        append_bootstrap_log(f"startup: exception\n{traceback.format_exc()}")
        write_runtime_state("failed")
        try:
            await monitoring_state.record_event(
                "CRITICAL",
                "STARTUP_FAILED",
                "Startup raised an exception",
                payload={"traceback": traceback.format_exc()[:4000]},
            )
        except Exception:
            pass
        release_instance_lock()
        raise
    finally:
        if not started:
            append_bootstrap_log("startup: failed before ready")
            try:
                write_runtime_state("failed")
            except Exception as state_err:
                logger.warning(f"Failed to persist startup failure state: {state_err}")
            release_instance_lock()


async def _build_risk_state() -> RiskState:
    """Build current risk state snapshot from all risk modules."""
    acct = await execution_broker.get_account()
    account_value = acct.equity
    positions = await execution_broker.get_positions()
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
        append_bootstrap_log(f"enrich:{ticker}: begin")
        append_bootstrap_log(f"enrich:{ticker}: awaiting gather")
        enrichment = await research_service.enrich_candidate(ticker, price)
        append_bootstrap_log(f"enrich:{ticker}: gather complete")
        append_bootstrap_log(
            "enrich:{ticker}: complete news={news_count} analyst={analyst_type} earnings={earnings_count}".format(
                ticker=ticker,
                news_count=len(enrichment.get("news_headlines", [])),
                analyst_type="dict" if isinstance(enrichment.get("analyst_consensus"), dict) else type(enrichment.get("analyst_consensus")).__name__,
                earnings_count=len(enrichment.get("earnings_calendar", [])),
            )
        )
        return enrichment
    except Exception as e:
        logger.warning(f"Enrichment failed for {ticker}: {e}")
        append_bootstrap_log(f"enrich:{ticker}: exception\n{traceback.format_exc()}")
        return {
            "ticker": ticker, "price": price,
            "news_headlines": [], "sentiment_score": 0.0,
            "analyst_consensus": {}, "earnings_calendar": [],
        }


async def _fetch_live_option_quote(
    sig: Signal,
    price: float,
    policy: "OptionsModePolicy | None" = None,
) -> "OptionQuote | None":
    """
    Fetch a live option quote via the market-data provider for order execution.

    Uses market_data_provider.get_option_chain() to find the best tradeable
    contract inside the active options policy window, then returns a structured
    OptionQuote.

    Works with both Alpaca (/v1beta1/options/snapshots) and IBKR
    (reqSecDefOptParams + reqMktData). Broker is selected at runtime.
    """
    from core.models import OptionQuote
    from datetime import date

    try:
        right = "C" if sig.option_type == OptionType.CALL else "P"
        today = date.today()
        policy = policy or resolve_options_policy(settings_obj=settings)
        effective_underlying_price = max(float(price or 0.0), 0.01)

        snapshots = await market_data_provider.get_option_chain(sig.ticker)
        if not snapshots:
            logger.warning(f"No option chain for {sig.ticker} from {market_data_provider.provider_name}")
            return None

        # Select the best contract using practical liquidity constraints. Restrict
        # to the nearest valid expiries first, then score candidates with soft
        # penalties instead of hard-rejecting every near-miss on delta/OI/volume.
        best = None
        best_score = float("inf")
        rejection_counts: dict[str, int] = {}

        def reject(reason: str) -> None:
            rejection_counts[reason] = rejection_counts.get(reason, 0) + 1

        def dte_penalty_for(dte_value: int) -> float:
            if policy.preferred_dte_min <= dte_value <= policy.preferred_dte_max:
                return 0.0
            if dte_value < policy.preferred_dte_min:
                return float(policy.preferred_dte_min - dte_value)
            return float(dte_value - policy.preferred_dte_max)

        target_dte = (policy.preferred_dte_min + policy.preferred_dte_max) / 2
        right_filtered: list[tuple[object, int]] = []
        for snap in snapshots:
            c = snap.contract
            if c.right.upper() != right:
                reject("wrong_right")
                continue
            dte = (c.expiry - today).days
            if dte < policy.min_dte or dte > policy.max_dte:
                reject("dte")
                continue
            right_filtered.append((snap, dte))

        if not right_filtered:
            logger.warning(
                "No suitable ATM option contract found for %s %s (rejections=%s)",
                sig.ticker,
                right,
                rejection_counts,
            )
            return None

        preferred_expiries = sorted(
            {snap.contract.expiry for snap, _dte in right_filtered},
            key=lambda expiry: abs((expiry - today).days - target_dte),
        )[:3]
        preferred_expiry_set = set(preferred_expiries)

        for snap, dte in right_filtered:
            c = snap.contract
            if c.expiry not in preferred_expiry_set:
                reject("expiry_rank")
                continue
            if snap.bid is None or snap.ask is None or snap.bid <= 0 or snap.ask <= 0:
                reject("bad_bidask")
                continue
            mid = (snap.bid + snap.ask) / 2
            spread = snap.ask - snap.bid
            spread_pct = spread / mid if mid > 0 else float("inf")
            delta = abs(snap.delta) if snap.delta is not None else None
            raw_open_interest = getattr(snap, "open_interest", None)
            open_interest = (
                int(raw_open_interest) if raw_open_interest is not None else None
            )
            raw_volume = getattr(snap, "volume", None)
            volume = int(raw_volume) if raw_volume is not None else None
            if spread_pct > policy.max_spread_pct:
                reject("spread_pct")
                continue
            # Keep the absolute spread cap for low-premium options where a few
            # cents matter materially, but avoid rejecting otherwise liquid
            # higher-premium contracts that already satisfy the pct-spread rule.
            effective_max_spread_abs = max(
                policy.max_spread_abs_floor,
                mid * policy.max_spread_abs_mid_multiplier,
            )
            if spread > effective_max_spread_abs:
                reject("spread_abs")
                continue
            if (volume or 0) <= 0 and (open_interest or 0) <= 0:
                reject("no_liquidity_signal")
                continue
            min_volume_floor = max(1, policy.min_daily_volume // 5)
            min_open_interest_floor = max(1, policy.min_open_interest // 4)
            if (volume or 0) < min_volume_floor and (open_interest or 0) < min_open_interest_floor:
                reject("insufficient_liquidity_floor")
                continue

            dte_penalty = dte_penalty_for(dte)
            strike_dist = abs(c.strike - effective_underlying_price)
            if strike_dist > effective_underlying_price * policy.max_strike_distance_pct:
                reject("strike_dist")
                continue
            delta_penalty = 0.0
            if delta is None:
                delta_penalty += policy.delta_weight * 0.5
            else:
                delta_penalty += abs(delta - policy.target_delta) * policy.delta_weight
                if delta < policy.delta_min or delta > policy.delta_max:
                    delta_penalty += policy.delta_weight * 0.5

            liquidity_penalty = 0.0
            if volume is None or volume <= 0:
                liquidity_penalty += policy.volume_penalty_no_print
            elif volume < policy.min_daily_volume:
                liquidity_penalty += (
                    (policy.min_daily_volume - volume)
                    / max(policy.min_daily_volume, 1)
                )
            if open_interest is not None and open_interest < policy.min_open_interest:
                liquidity_penalty += (
                    (policy.min_open_interest - open_interest)
                    / max(policy.min_open_interest, 1)
                )

            score = (
                (strike_dist / effective_underlying_price) * policy.strike_distance_weight
                + dte_penalty * policy.dte_weight
                + delta_penalty
                + spread_pct * policy.spread_pct_weight
                + liquidity_penalty
            )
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
            source=market_data_provider.provider_name,
        )

        logger.info(
            f"  Option quote ({market_data_provider.provider_name}): "
            f"{sig.ticker} {right} ${c.strike} exp={c.expiry} DTE={(c.expiry - today).days} "
            f"bid={bid:.2f} ask={ask:.2f} spread={quote.spread_pct:.1%}"
        )
        return quote

    except Exception as e:
        logger.error(f"Failed to fetch option quote for {sig.ticker}: {e}", exc_info=True)
        return None


async def _run_full_scan_cycle(*, allow_execution: bool = True):
    await run_engine_scan_cycle(
        ScanCycleDependencies(
            ensure_db_ready=_ensure_db_ready,
            enrich_candidate=_enrich_candidate,
            build_risk_state=_build_risk_state,
            fetch_live_option_quote=_fetch_live_option_quote,
            logger=logger,
            et=ET,
            allow_execution=allow_execution,
        )
    )


async def main_loop():
    """
    Main trading loop — runs during market hours.

    Full pipeline: Scanner → Technicals → Enrich → Gate → AI Verdict → Execute
    """
    while True:
        if _shutdown_called:
            break
        try:
            append_bootstrap_log("main_loop: tick")
            if db.is_initialized:
                await monitoring_state.write_heartbeat(
                    "running",
                    details={
                        "market_open": market_clock.is_market_open(),
                        "tradeable": market_clock.is_tradeable(),
                        "pre_market": market_clock.is_pre_market(),
                    },
                )
            if market_clock.is_market_open():
                if market_clock.is_tradeable():
                    append_bootstrap_log("main_loop: entering full scan cycle")
                    try:
                        await _run_full_scan_cycle()
                    except Exception as scan_error:
                        try:
                            await telegram_alerter.send_scan_error_alert(error=str(scan_error))
                        except Exception as alert_error:
                            logger.warning("Failed to send scan error alert: %s", alert_error)
                        raise
                    append_bootstrap_log("main_loop: full scan cycle completed")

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
                await market_data_provider.stage1_snapshot_scan(watchlist)
                await asyncio.sleep(300)

            else:
                next_open = market_clock.next_market_open()
                logger.info(f"Market closed. Next open: {next_open}")
                await asyncio.sleep(60)

        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Main loop error: {e}", exc_info=True)
            append_bootstrap_log(f"main_loop: exception\n{traceback.format_exc()}")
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
    append_bootstrap_log("shutdown: begin")
    try:
        if db.is_initialized:
            await monitoring_state.write_heartbeat("stopping", details={"shutdown_called": True})
            await monitoring_state.record_event("INFO", "SHUTDOWN_BEGIN", "Shutdown started")
    except Exception:
        pass
    # Send shutdown alert before disconnecting
    try:
        await telegram_alerter.send_shutdown_message()
    except Exception as e:
        logger.warning(f"Failed to send shutdown alert: {e}")
    try:
        await telegram_alerter.stop()
        await kill_switch.stop()
        await market_data_provider.cancel_all_persistent()
        await corp_action_pipeline.stop()
        await research_service.close()
        await execution_broker.disconnect()
        if db.is_initialized:
            await monitoring_state.write_heartbeat("stopped", details={"shutdown_called": True})
            await monitoring_state.record_event("INFO", "SHUTDOWN_COMPLETE", "Shutdown completed")
        await db.close()
        logger.info("Shutdown complete")
        append_bootstrap_log("shutdown: complete")
    finally:
        clear_runtime_state()
        release_instance_lock()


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
            try:
                await _run_full_scan_cycle(allow_execution=False)
            except Exception as scan_error:
                try:
                    await telegram_alerter.send_scan_error_alert(error=str(scan_error))
                except Exception as alert_error:
                    logger.warning("Failed to send scan error alert: %s", alert_error)
                raise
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


def main(argv: list[str] | None = None) -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Paper trading bot")
    parser.add_argument(
        "--off-hours-test",
        action="store_true",
        help="Run one full scan cycle outside market hours (no orders executed) then exit",
    )
    args = parser.parse_args(argv)

    project_root = Path(__file__).parent.parent
    log_dir = project_root / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "run_paper.log"

    configure_process_logging(log_file)
    install_process_guards()

    asyncio.run(run(off_hours_test=args.off_hours_test))


if __name__ == "__main__":
    main()
