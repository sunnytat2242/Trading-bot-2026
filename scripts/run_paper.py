"""
Main entry point for the options-only paper trading runtime.

Usage:
    python scripts/run_paper.py                  # normal (respects market hours)
    python scripts/run_paper.py --off-hours-test # one scan cycle, no orders, exits

Startup sequence:
    1. Load config
    2. Init database + verify
    3. Verify options-only mode
    4. Connect to the configured broker
    5. Load persisted state (PDT, daily state, risk)
    6. Start corporate action pipeline
    7. Start monitoring loops
    8. Run main loop
"""

import asyncio
import json
import logging
import os
import signal
import sys
import traceback
from datetime import UTC, datetime, timedelta
from datetime import date as date_type
from pathlib import Path
from zoneinfo import ZoneInfo

# Apply nest_asyncio to allow nested event loops (required for ib_insync)
import nest_asyncio

nest_asyncio.apply()

# Add project root to path
sys.path.insert(0, str(Path(__file__).parent.parent))

from app.process_bootstrap import configure_process_logging, install_process_guards
from app.runtime_state import (
    append_bootstrap_log,
    clear_runtime_state,
    read_runtime_state,
    write_runtime_state,
)
from app.service_lock import acquire_instance_lock, release_instance_lock
from config.settings import settings
from core.clock import market_clock
from core.events import EventType, event_bus
from core.models import OptionQuote, OptionType, RiskState, Signal
from data.corporate_actions import corp_action_pipeline
from data.execution import execution_broker
from data.ibkr_connector import ibkr  # used only for IBKR-specific paths (options, Greeks)
from data.market import market_data_provider
from data.research import research_service
from db.connection import db
from engine.scan_cycle import ScanCycleDependencies
from engine.scan_cycle import run_full_scan_cycle as run_canonical_scan_cycle
from engines.options import options_orchestrator
from engines.options.exits import ExitRules, ExitStrategy
from engines.options.models import INDEX_ETF_TICKERS
from engines.options.scanning import (
    infer_option_setup_type,
    resolve_setup_preferred_dte_window,
)
from execution.fill_tracker import fill_tracker
from execution.order_manager import order_manager
from execution.reconciliation import (
    broker_identity,
    db_trade_identity,
    startup_reconciliation_service,
)
from execution.service import execution_service
from monitoring.service_health import monitoring_state
from monitoring.telegram_alerts import telegram_alerter
from risk.drawdown_tracker import drawdown_tracker
from risk.kill_switch import kill_switch
from risk.pdt_counter import pdt_counter
from strategy.options_policy import OptionsModePolicy, resolve_options_policy
from strategy.regime_classifier import regime_classifier, seed_classifier_from_cached_vix

logger = logging.getLogger(__name__)

ET = ZoneInfo("US/Eastern")

# Legacy fallbacks. Live config reads from settings.stops.breakout_failure_*.
# Kept for backward compatibility with any external import.
_BREAKOUT_FAILURE_BUFFER_PCT = 0.006
_BREAKOUT_FAILURE_CONFIRM_BARS = 2

# Track shutdown state to prevent double-shutdown
_shutdown_called = False

# Resolved once at startup — "ibkr" or "alpaca".
_BROKER_NAME: str = settings.broker or ("alpaca" if settings.alpaca.enabled else "ibkr")

_profit_targets_hit: dict[int, set] = {}
_premium_quote_miss_counts: dict[int, int] = {}
_runner_peak_pnl_pct: dict[int, float] = {}
# Trade IDs that have already taken a partial post_trim_giveback exit and are
# now in "runner mode" — the remaining contracts are evaluated against the
# wider runner_giveback_trail_pct trail instead of the standard 12% giveback.
# In-memory only: lost on restart. Worst-case fallback after a restart is
# that the runner gets re-evaluated under the standard 12% giveback (i.e.
# legacy behavior), which is conservative — no risk of looser exits than
# pre-refactor. Cleared by _clear_trade_monitor_state when a trade closes.
_runner_armed_trade_ids: set[int] = set()
_MONITOR_PROFIT_STATE_KEY = "monitor_profit_state"

# Earnings proximity cache — ticker → (nearest_earnings_date | None, fetched_at)
# TTL: 4 hours. Prevents hammering Finnhub once per monitor loop iteration.
_earnings_cache: dict[str, tuple[date_type | None, datetime]] = {}
_EARNINGS_CACHE_TTL = timedelta(hours=4)

# Current monitor sleep interval in seconds — updated each loop based on open DTEs.
_current_monitor_interval: int = 60
_logged_unmanaged_open_trade_ids: set[int] = set()


async def _ensure_db_ready(context: str) -> bool:
    """Initialize and verify the DB pool if it is not ready."""
    if not db.is_initialized:
        logger.warning(f"[db] Pool not initialized during {context}; reinitializing")
        await db.init()

    if not await db.health_check():
        logger.error(f"[db] Health check failed during {context}")
        return False

    return True


def _collect_unmanaged_open_trade_ids(
    reconciliation_items: list,
    *,
    source: str,
) -> set[int]:
    """Collect risky open-trade ids that runtime logic should not auto-manage."""
    trade_ids: set[int] = set()

    for item in reconciliation_items:
        issue_type = getattr(item, "issue_type", None)
        trade_id = getattr(item, "db_trade_id", None)
        if trade_id is None:
            continue
        trade_id = int(trade_id)
        identity = getattr(item, "identity", None)

        message: str | None = None
        if issue_type == "db_only_open_trade":
            message = (
                "[reconcile] Ignoring db-only open trade for live management: "
                "trade_id=%s label=%s source=%s"
            )
        elif issue_type == "quantity_mismatch":
            broker_qty = getattr(item, "broker_qty", None)
            db_qty = getattr(item, "db_qty", None)
            if (
                broker_qty is not None
                and db_qty is not None
                and int(broker_qty) != 0
                and int(db_qty) != 0
                and ((int(broker_qty) > 0) != (int(db_qty) > 0))
            ):
                message = (
                    "[reconcile] Ignoring sign-mismatched open trade for live management: "
                    "trade_id=%s label=%s source=%s"
                )

        if message is None:
            continue
        if trade_id not in _logged_unmanaged_open_trade_ids:
            logger.warning(
                message,
                trade_id,
                identity.label() if identity is not None else f"trade_id={trade_id}",
                source,
            )
            _logged_unmanaged_open_trade_ids.add(trade_id)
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
    """User-defined fixed monitoring cadence for live exits."""
    return 60


def _detect_underlying_trend_reversal(
    *, option_type: OptionType, bars: list, ticker: str = ""
) -> bool:
    """
    Exit if the stock trend reverses against the open option thesis.

    Evaluated every 60s using only fully closed 15-minute bars.
    Trend reversal requires N consecutive closed bars against the thesis:
    - CALL: close < EMA20 AND EMA8 < EMA20
    - PUT:  close > EMA20 AND EMA8 > EMA20

    N=2 (30 min) for stocks.
    N=4 (1 hour) for index ETFs (SPY/QQQ/IWM/DIA/VTI/VOO) — a single
    bounce hour on a volatile day is noise, not a genuine trend reversal.
    """
    # Index ETFs need more confirmation to avoid exiting on intraday bounces
    consecutive_bars_required = 4 if ticker.upper() in INDEX_ETF_TICKERS else 2

    if len(bars) < 20:
        return False

    now = datetime.now(UTC)
    current_bucket_minute = (now.minute // 15) * 15
    current_bucket_start = now.replace(minute=current_bucket_minute, second=0, microsecond=0)

    closed_bars = [
        bar
        for bar in bars
        if getattr(bar, "timestamp", None) is not None
        and bar.timestamp < current_bucket_start
        and getattr(bar, "close", None) is not None
    ]
    if len(closed_bars) < 20:
        return False

    closes = [float(bar.close) for bar in closed_bars]

    def _ema(values: list[float], period: int) -> list[float]:
        alpha = 2.0 / (period + 1)
        ema_values: list[float] = []
        ema_prev = values[0]
        ema_values.append(ema_prev)
        for value in values[1:]:
            ema_prev = (value * alpha) + (ema_prev * (1.0 - alpha))
            ema_values.append(ema_prev)
        return ema_values

    ema8 = _ema(closes, 8)
    ema20 = _ema(closes, 20)
    last_n = list(
        zip(
            closes[-consecutive_bars_required:],
            ema8[-consecutive_bars_required:],
            ema20[-consecutive_bars_required:],
            strict=False,
        )
    )

    if option_type == OptionType.CALL:
        return all(close < e20 and e8 < e20 for close, e8, e20 in last_n)
    return all(close > e20 and e8 > e20 for close, e8, e20 in last_n)


def _trade_fingerprint_dict(trade_row) -> dict:
    raw = _row_value(trade_row, "fingerprint", {})
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except Exception:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _trade_monitor_profit_state(trade_row) -> dict:
    fingerprint = _trade_fingerprint_dict(trade_row)
    state = fingerprint.get(_MONITOR_PROFIT_STATE_KEY)
    return state if isinstance(state, dict) else {}


def _restore_runner_peak_state(trade_id: int, trade_row) -> float | None:
    persisted_peak = _row_value(_trade_monitor_profit_state(trade_row), "runner_peak_pnl_pct")
    if persisted_peak is None:
        return _runner_peak_pnl_pct.get(trade_id)
    try:
        peak_value = float(persisted_peak)
    except (TypeError, ValueError):
        return _runner_peak_pnl_pct.get(trade_id)
    if peak_value <= 0:
        return _runner_peak_pnl_pct.get(trade_id)

    restored_peak = max(_runner_peak_pnl_pct.get(trade_id, peak_value), peak_value)
    _runner_peak_pnl_pct[trade_id] = restored_peak
    return restored_peak


async def _persist_runner_peak_state(
    *,
    trade_id: int,
    trade_row,
    peak_pnl_pct: float,
    policy: "OptionsModePolicy",
) -> None:
    fingerprint = _trade_fingerprint_dict(trade_row)
    existing_state = _trade_monitor_profit_state(trade_row)
    persisted_peak = _row_value(existing_state, "runner_peak_pnl_pct")
    try:
        persisted_peak_value = float(persisted_peak) if persisted_peak is not None else None
    except (TypeError, ValueError):
        persisted_peak_value = None

    rounded_peak = round(float(peak_pnl_pct), 6)
    if rounded_peak <= 0:
        return
    if persisted_peak_value is not None and rounded_peak <= round(persisted_peak_value, 6):
        return

    monitor_state = {
        "runner_peak_pnl_pct": rounded_peak,
        "early_profit_armed": rounded_peak >= policy.early_profit_protect_gain_pct,
        "updated_at": datetime.now(UTC).isoformat(),
    }
    await db.execute(
        """
        UPDATE trades
        SET fingerprint = jsonb_set(
            COALESCE(fingerprint, '{}'::jsonb),
            '{monitor_profit_state}',
            $2::jsonb,
            true
        )
        WHERE trade_id = $1
          AND status = 'open'
        """,
        trade_id,
        json.dumps(monitor_state),
    )

    fingerprint[_MONITOR_PROFIT_STATE_KEY] = monitor_state
    if isinstance(trade_row, dict):
        trade_row["fingerprint"] = fingerprint


def _detect_thesis_failure(
    *,
    trade_row,
    option_type: OptionType,
    current_underlying: float,
    recent_bars: list,
) -> str | None:
    fingerprint = _trade_fingerprint_dict(trade_row)
    prior_level = float(fingerprint.get("prior_level") or 0.0)
    if prior_level <= 0:
        return None

    entry_lane = str(fingerprint.get("entry_lane") or "").strip().lower()
    setup_type = str(fingerprint.get("setup_type") or "").strip().lower()
    # chg-2026-04-30: first_bar_exception_used no longer special-cases the trigger;
    # all thesis-failure exits use confirm_bars below.

    # Exclude the current in-progress 15-minute bar so a partial bar can't
    # count toward confirm_bars (CodeRabbit feedback chg-2026-04-30).
    now_utc = datetime.now(UTC)
    current_bucket_start = now_utc.replace(
        minute=(now_utc.minute // 15) * 15,
        second=0,
        microsecond=0,
    )
    closes = [
        float(getattr(bar, "close", 0.0) or 0.0)
        for bar in recent_bars
        if getattr(bar, "close", None) is not None
        and (getattr(bar, "timestamp", None) is None or bar.timestamp < current_bucket_start)
    ]
    # Read calibration from config (chg-2026-04-30). Use explicit None checks
    # so a configured 0/0.0 isn't silently replaced by the module fallback.
    buffer_raw = getattr(settings.stops, "breakout_failure_buffer_pct", None)
    buffer_pct = float(buffer_raw if buffer_raw is not None else _BREAKOUT_FAILURE_BUFFER_PCT)
    confirm_raw = getattr(settings.stops, "breakout_failure_confirm_bars", None)
    confirm_bars = int(confirm_raw if confirm_raw is not None else _BREAKOUT_FAILURE_CONFIRM_BARS)
    if option_type == OptionType.CALL:
        is_breakout_setup = entry_lane in {
            "fresh_breakout",
            "call_continuation",
        } or setup_type in {"impulse", "continuation", "breakout"}
        if not is_breakout_setup:
            return None

        failure_level = prior_level * (1.0 - buffer_pct)
        # 2-bar confirmation now required for ALL trades, regardless of entry
        # lane. The previous first_bar_exception_used branch fired on a single
        # bar below failure_level — a hair-trigger that cut healthy entries
        # on routine intraday noise. (chg-2026-04-30)
        confirmed_failure = len(closes) >= confirm_bars and all(
            close < failure_level for close in closes[-confirm_bars:]
        )
        if confirmed_failure:
            return "thesis_failed_breakout"
        return None

    is_breakdown_setup = entry_lane in {
        "fresh_breakdown",
        "put_continuation",
        "grinding_put_continuation",
    } or setup_type in {"breakdown_continuation", "continuation", "breakdown"}
    if not is_breakdown_setup:
        return None

    failure_level = prior_level * (1.0 + buffer_pct)
    confirmed_failure = len(closes) >= confirm_bars and all(
        close > failure_level for close in closes[-confirm_bars:]
    )
    if confirmed_failure:
        return "thesis_failed_breakdown"
    return None


async def _close_all_open_positions(reason: str) -> None:
    """
    Exit every open option position immediately.

    Called when the kill switch fires so that the loss cap actually bounds
    total exposure — not just new entries.  Uses the same _exit_trade path
    as the normal monitor so all DB bookkeeping and Telegram alerts fire.

    Contract count is resolved against live broker positions (same as the monitor)
    so that partial fills or broker-DB mismatches don't result in over/under-close.
    """
    try:
        if not await _ensure_db_ready("kill switch position close"):
            return
        open_trades = await db.fetch(
            """
            SELECT t.trade_id, i.ticker, t.contracts, t.option_type, t.strike, t.expiry, t.direction
            FROM trades t
            JOIN instruments i ON t.instrument_id = i.instrument_id
            WHERE t.status = 'open'
            ORDER BY t.entry_time
            """,
        )
        if not open_trades:
            logger.info("[kill_switch] No open positions to close")
            return

        # Resolve live contract counts from broker (same logic as monitor loop)
        try:
            broker_positions = await execution_broker.get_positions()
            broker_position_map = _build_broker_position_map(broker_positions)
        except Exception as exc:
            logger.warning(
                "[kill_switch] Could not fetch live positions — using DB contract counts: %s", exc
            )
            broker_position_map = {}

        logger.warning(
            "[kill_switch] Closing %d open position(s) after kill switch triggered",
            len(open_trades),
        )
        for row in open_trades:
            trade_id = row["trade_id"]
            ticker = row["ticker"]
            contracts = _resolve_live_contracts(row, broker_position_map)
            try:
                success = await _exit_trade(trade_id, contracts, reason)
                if success:
                    logger.info(
                        "[kill_switch] Closed trade_id=%s %s (%d contracts)",
                        trade_id,
                        ticker,
                        contracts,
                    )
                else:
                    logger.error(
                        "[kill_switch] Failed to close trade_id=%s %s — manual exit required",
                        trade_id,
                        ticker,
                    )
            except Exception as exc:
                logger.error(
                    "[kill_switch] Error closing trade_id=%s %s: %s",
                    trade_id,
                    ticker,
                    exc,
                    exc_info=True,
                )
    except Exception as exc:
        logger.error("[kill_switch] _close_all_open_positions error: %s", exc, exc_info=True)


async def _on_kill_switch_triggered(event_data: dict) -> None:
    """Event handler — runs when kill switch fires."""
    pnl = event_data.get("pnl", 0.0)
    cap = event_data.get("cap", 0.0)
    on_trigger = settings.risk.kill_switch_on_trigger
    if on_trigger == "block_and_close":
        logger.warning(
            "[kill_switch] Event received — closing all open positions (pnl=%.2f cap=%.2f)",
            pnl,
            cap,
        )
        await _close_all_open_positions(reason="kill_switch")
    else:
        logger.warning(
            "[kill_switch] Event received — blocking new entries only, "
            "letting existing stops run (pnl=%.2f cap=%.2f on_trigger=%s)",
            pnl,
            cap,
            on_trigger,
        )


async def _exit_trade(trade_id: int, contracts: int, reason: str, is_partial: bool = False) -> bool:
    """Exit an open option trade via the broker execution layer."""
    try:
        result = await order_manager.execute_option_exit(
            trade_id=trade_id,
            contracts=contracts,
            reason=reason,
            is_partial=is_partial,
        )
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
            logger.warning(
                "Failed to send trade execution error alert for trade_id=%s: %s",
                trade_id,
                alert_error,
            )
        return False
    if not result.success:
        try:
            error_text = (
                getattr(result, "reason", None)
                or getattr(result, "error", None)
                or "execution_failed"
            )
            await telegram_alerter.send_trade_error_alert(
                trade_id=trade_id,
                contracts=contracts,
                reason=reason,
                error=str(error_text),
            )
        except Exception as alert_error:
            logger.warning(
                "Failed to send trade execution error alert for trade_id=%s: %s",
                trade_id,
                alert_error,
            )
    return result.success


async def _get_nearest_earnings_date(ticker: str) -> "date_type | None":
    """Return the nearest upcoming earnings date for ticker, using a 4-hour cache.

    Returns None if earnings data is unavailable or no upcoming event found.
    """
    now = datetime.now(UTC)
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


def _should_force_stale_option_quote_exit(
    *, trade_row, miss_count: int, remaining_dte: int | None
) -> bool:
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


def _clear_trade_monitor_state(trade_id: int) -> None:
    _profit_targets_hit.pop(trade_id, None)
    _premium_quote_miss_counts.pop(trade_id, None)
    _runner_peak_pnl_pct.pop(trade_id, None)
    _runner_armed_trade_ids.discard(trade_id)
    _eod_sweep_exited_trade_ids.discard(trade_id)


def _prune_monitor_state(open_trade_ids: set[int]) -> None:
    for cache in (_profit_targets_hit, _premium_quote_miss_counts, _runner_peak_pnl_pct):
        stale_trade_ids = set(cache) - open_trade_ids
        for trade_id in stale_trade_ids:
            cache.pop(trade_id, None)
    for stale in _runner_armed_trade_ids - open_trade_ids:
        _runner_armed_trade_ids.discard(stale)
    for stale in _eod_sweep_exited_trade_ids - open_trade_ids:
        _eod_sweep_exited_trade_ids.discard(stale)


def _row_value(row, key: str, default=None):
    try:
        value = row[key]
    except (KeyError, TypeError, IndexError):
        return default
    return default if value is None else value


def _round_half_up(value: float) -> int:
    return int(value + 0.5)


def _cumulative_trim_target(original_contracts: int, cumulative_fraction: float) -> int:
    if original_contracts <= 1 or cumulative_fraction <= 0:
        return 0
    return max(
        1,
        min(original_contracts - 1, _round_half_up(original_contracts * cumulative_fraction)),
    )


def _restore_profit_target_state(
    *,
    trade_id: int,
    trade_row,
    remaining_contracts: int,
    policy: "OptionsModePolicy",
) -> tuple[set[str], int, int]:
    state = _profit_targets_hit.setdefault(trade_id, set())
    _restore_runner_peak_state(trade_id, trade_row)
    exited_contracts = int(_row_value(trade_row, "exited_contracts", 0) or 0)
    original_contracts = int(
        _row_value(trade_row, "original_contracts", remaining_contracts + exited_contracts)
    )
    original_contracts = max(original_contracts, remaining_contracts)
    already_exited = max(0, original_contracts - remaining_contracts)

    first_target = _cumulative_trim_target(original_contracts, policy.first_profit_trim_fraction)
    second_target = _cumulative_trim_target(
        original_contracts,
        policy.first_profit_trim_fraction + policy.second_profit_trim_fraction,
    )
    if first_target > 0 and already_exited >= first_target:
        state.add("trim1")
    if second_target > first_target and already_exited >= second_target:
        state.add("trim2")

    return state, original_contracts, already_exited


def _runner_giveback_threshold(position_dte: int, policy: "OptionsModePolicy") -> float:
    low_dte_threshold = max(policy.min_remaining_dte_exit + 1, 7)
    if position_dte <= low_dte_threshold:
        return policy.low_dte_post_trim_giveback_exit_pct
    return policy.post_trim_giveback_exit_pct


def _is_fresh_trade_session(trade_row, quote_time: datetime) -> bool:
    entry_time = _row_value(trade_row, "entry_time")
    if not isinstance(entry_time, datetime):
        return False
    entry_et = entry_time.astimezone(ET)
    quote_et = quote_time.astimezone(ET)
    return entry_et.date() == quote_et.date()


def _first_profit_trim_threshold(
    *,
    trade_row,
    quote_time: datetime,
    policy: "OptionsModePolicy",
) -> float:
    if _is_fresh_trade_session(trade_row, quote_time):
        return policy.fresh_trade_first_profit_trim_gain_pct
    return policy.first_profit_trim_gain_pct


def _early_profit_floor_exit_threshold(
    *,
    trade_row,
    position_dte: int,
    quote_time: datetime,
    policy: "OptionsModePolicy",
) -> float:
    low_dte_threshold = max(policy.min_remaining_dte_exit + 1, 7)
    if position_dte <= low_dte_threshold:
        return policy.low_dte_early_profit_floor_exit_pct
    if _is_fresh_trade_session(trade_row, quote_time):
        return policy.fresh_trade_early_profit_floor_exit_pct
    return policy.early_profit_floor_exit_pct


def _update_runner_peak(trade_id: int, pnl_pct: float) -> float:
    peak = max(_runner_peak_pnl_pct.get(trade_id, pnl_pct), pnl_pct)
    _runner_peak_pnl_pct[trade_id] = peak
    return peak


def _update_runner_peak_with_change(trade_id: int, pnl_pct: float) -> tuple[float, bool]:
    prior_peak = _runner_peak_pnl_pct.get(trade_id)
    peak = _update_runner_peak(trade_id, pnl_pct)
    changed = prior_peak is None or round(peak, 6) > round(prior_peak, 6)
    return peak, changed


_eod_sweep_exited_trade_ids: set[int] = set()


def _should_eod_profit_sweep(
    *,
    trade_id: int,
    unrealized_pnl_pct: float,
) -> bool:
    """Return True if the position should be closed by the EOD profit sweep.

    Fires when: sweep is enabled, we are within the configured minutes-before-close
    window, and the position is at or above the minimum gain threshold.
    """
    if not settings.stops.eod_profit_sweep_enabled:
        return False
    if trade_id in _eod_sweep_exited_trade_ids:
        return False
    minutes_left = market_clock.minutes_until_close()
    if minutes_left < 0:
        return False
    if minutes_left > settings.stops.eod_profit_sweep_minutes_before_close:
        return False
    return unrealized_pnl_pct >= settings.stops.eod_profit_sweep_min_gain_pct


def _plan_profit_ladder_action(
    *,
    trade_id: int,
    trade_row,
    remaining_contracts: int,
    position_view,
    policy: "OptionsModePolicy",
    peak_pnl_pct: float,
) -> tuple[int, str, bool, set[str]] | None:
    if position_view.is_reversal_trade or remaining_contracts <= 0:
        return None

    state, original_contracts, already_exited = _restore_profit_target_state(
        trade_id=trade_id,
        trade_row=trade_row,
        remaining_contracts=remaining_contracts,
        policy=policy,
    )
    early_profit_armed = peak_pnl_pct >= policy.early_profit_protect_gain_pct

    if (
        position_view.trend_reversal
        and position_view.unrealized_pnl_pct > 0
        and (early_profit_armed or "trim1" in state)
    ):
        return remaining_contracts, "profit_protect_trend_reversal", False, set()

    if "trim1" in state:
        is_runner = trade_id in _runner_armed_trade_ids
        if is_runner:
            # Already on the runner trail — wider giveback before exit.
            giveback_exit_pct = float(policy.runner_giveback_trail_pct or 0.0)
        else:
            giveback_exit_pct = _runner_giveback_threshold(position_view.dte, policy)
        if (
            peak_pnl_pct > position_view.unrealized_pnl_pct
            and (peak_pnl_pct - position_view.unrealized_pnl_pct) >= giveback_exit_pct
        ):
            ticker = str(_row_value(trade_row, "ticker", "") or "").strip().upper()
            # Low-DTE positions already use a tighter giveback threshold
            # (low_dte_post_trim_giveback_exit_pct ≈ 6% on aggressive) precisely
            # because theta + mean-reversion risk dominates inside the cliff.
            # Promoting them to the wider runner trail (≈ 25%) would materially
            # loosen risk control at exactly the wrong time. Match the existing
            # low-DTE cutoff used by _runner_giveback_threshold.
            low_dte_cutoff = max(int(policy.min_remaining_dte_exit or 0) + 1, 7)
            is_low_dte = int(position_view.dte) <= low_dte_cutoff
            should_split = (
                bool(policy.runner_giveback_split_enabled)
                and not is_runner  # already on runner — full exit on next breach
                and remaining_contracts >= 2  # need at least 2 to split
                and not is_low_dte  # near-expiry: keep tighter full-exit giveback
                and not (
                    bool(policy.runner_giveback_index_etfs_full_exit)
                    and ticker in INDEX_ETF_TICKERS
                )
            )
            if should_split:
                runner_fraction = max(0.0, min(1.0, float(policy.runner_giveback_runner_fraction)))
                contracts_to_keep = max(1, int(round(remaining_contracts * runner_fraction)))
                contracts_to_exit = remaining_contracts - contracts_to_keep
                if contracts_to_exit >= 1:
                    return contracts_to_exit, "post_trim_giveback_partial", True, set()
            return remaining_contracts, "post_trim_giveback", False, set()

    if early_profit_armed and "trim1" not in state:
        profit_floor_exit_pct = _early_profit_floor_exit_threshold(
            trade_row=trade_row,
            position_dte=position_view.dte,
            quote_time=position_view.quote_time,
            policy=policy,
        )
        if position_view.unrealized_pnl_pct <= profit_floor_exit_pct:
            return remaining_contracts, "profit_floor_breach", False, set()

    if remaining_contracts <= 1:
        return None

    first_trim_gain_pct = _first_profit_trim_threshold(
        trade_row=trade_row,
        quote_time=position_view.quote_time,
        policy=policy,
    )
    first_target = _cumulative_trim_target(original_contracts, policy.first_profit_trim_fraction)
    second_target = _cumulative_trim_target(
        original_contracts,
        policy.first_profit_trim_fraction + policy.second_profit_trim_fraction,
    )
    remaining_room = max(0, remaining_contracts - 1)

    if (
        policy.second_profit_trim_gain_pct > 0
        and "trim2" not in state
        and position_view.unrealized_pnl_pct >= policy.second_profit_trim_gain_pct
        and second_target > first_target
    ):
        contracts_to_exit = min(max(0, second_target - already_exited), remaining_room)
        if contracts_to_exit > 0:
            return contracts_to_exit, "profit_trim_2", True, {"trim1", "trim2"}

    if (
        first_trim_gain_pct > 0
        and "trim1" not in state
        and position_view.unrealized_pnl_pct >= first_trim_gain_pct
    ):
        contracts_to_exit = min(max(0, first_target - already_exited), remaining_room)
        if contracts_to_exit > 0:
            return contracts_to_exit, "profit_trim_1", True, {"trim1"}

    return None


async def _evaluate_inherited_positions() -> None:
    """
    Re-evaluate positions inherited from a prior session against today's intraday tape.

    A position that was valid when entered two days ago may be on the wrong side of
    today's market.  Rather than waiting for the normal monitor cycle (up to 60s) or
    stop-loss (which already locks in a large loss), we check each inherited position's
    underlying direction vs. intraday tape immediately at startup and exit those that
    are fighting today's move.

    Rule:
      - Open PUT + underlying up >0.5% today  → exit (tape against thesis)
      - Open CALL + underlying down >0.5% today → exit (tape against thesis)
    """
    _INHERIT_TAPE_THRESHOLD = 0.005  # 0.5%

    try:
        if not await _ensure_db_ready("inherited position evaluation"):
            return

        # Only evaluate positions entered in a PRIOR session (not today).
        # A same-day restart must not exit positions opened earlier this morning
        # just because intraday has moved 0.5% since entry.
        open_trades = await db.fetch(
            """
            SELECT t.trade_id, i.ticker, t.option_type, t.contracts
            FROM trades t
            JOIN instruments i ON t.instrument_id = i.instrument_id
            WHERE t.status = 'open'
              AND DATE(t.entry_time AT TIME ZONE 'America/New_York')
                  < (CURRENT_TIMESTAMP AT TIME ZONE 'America/New_York')::date
            ORDER BY t.entry_time
            """,
        )
        if not open_trades:
            return

        tickers = list({row["ticker"] for row in open_trades})
        try:
            snapshots = await execution_broker.get_snapshots(tickers)
        except Exception as exc:
            logger.warning(
                "[startup] Could not fetch snapshots for inherited position check: %s", exc
            )
            return

        for row in open_trades:
            trade_id = row["trade_id"]
            ticker = row["ticker"]
            option_type_str = str(row["option_type"] or "").lower()
            contracts = row["contracts"]

            snap = snapshots.get(ticker)
            if snap is None:
                continue

            last = float(getattr(snap, "last", 0.0) or 0.0)
            prev_close = float(getattr(snap, "prev_close", 0.0) or 0.0)
            if prev_close <= 0:
                continue

            intraday_chg = (last / prev_close) - 1.0

            exit_reason = None
            if option_type_str == "put" and intraday_chg > _INHERIT_TAPE_THRESHOLD:
                exit_reason = (
                    f"inherited_position_tape_conflict: {ticker} is up {intraday_chg:.1%} today "
                    "— PUT position is fighting today's tape"
                )
            elif option_type_str == "call" and intraday_chg < -_INHERIT_TAPE_THRESHOLD:
                exit_reason = (
                    f"inherited_position_tape_conflict: {ticker} is down {abs(intraday_chg):.1%} today "
                    "— CALL position is fighting today's tape"
                )

            if exit_reason:
                logger.warning(
                    "[startup] Exiting inherited position trade_id=%s %s (%s): %s",
                    trade_id,
                    ticker,
                    option_type_str,
                    exit_reason,
                )
                await _exit_trade(trade_id, contracts, "inherited_tape_conflict")
    except Exception as exc:
        logger.error("[startup] _evaluate_inherited_positions error: %s", exc, exc_info=True)


async def _run_startup_reconciliation() -> dict:
    """Reconcile broker positions against DB state and persist a startup report."""
    live_positions = await execution_broker.get_positions()
    report = await startup_reconciliation_service.reconcile_startup_positions(live_positions)

    summary = report.summary()
    summary["unmanaged_count"] = len(
        _collect_unmanaged_open_trade_ids(
            report.items,
            source="startup_reconciliation",
        )
    )
    logger.info(
        "[reconcile] Startup reconciliation: matched=%s broker_only=%s db_only=%s "
        "qty_mismatch=%s repaired=%s unsupported=%s unmanaged=%s",
        summary["matched_count"],
        summary["broker_only_count"],
        summary["db_only_count"],
        summary["qty_mismatch_count"],
        summary["repair_actions_count"],
        summary["unsupported_count"],
        summary["unmanaged_count"],
    )

    for item in report.items:
        level = (
            logger.warning
            if item.issue_type
            in {"db_only_open_trade", "quantity_mismatch", "unsupported_broker_position"}
            else logger.info
        )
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
    await _monitor_open_option_positions()


async def _monitor_open_option_positions() -> None:
    """
    Clean-slate options monitor:
    observe position state -> ask exit strategy -> execute exit if needed.
    """
    try:
        if not await _ensure_db_ready("position monitor"):
            return

        broker_positions = await execution_broker.get_positions()
        runtime_report = await startup_reconciliation_service.reconcile_runtime_positions(
            broker_positions
        )
        logged_unmanaged_before = len(_logged_unmanaged_open_trade_ids)
        ignored_unmanaged_trade_ids = _collect_unmanaged_open_trade_ids(
            runtime_report.items,
            source="runtime_reconciliation",
        )
        new_unmanaged_warnings = len(_logged_unmanaged_open_trade_ids) - logged_unmanaged_before
        non_db_only_items = [
            item
            for item in runtime_report.items
            if getattr(item, "issue_type", None) not in {"db_only_open_trade", "quantity_mismatch"}
        ]
        if non_db_only_items or runtime_report.repair_actions_count or new_unmanaged_warnings > 0:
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
                len(ignored_unmanaged_trade_ids),
            )
        broker_position_map = _build_broker_position_map(broker_positions)

        open_trades = await db.fetch(
            """
            SELECT t.trade_id, i.ticker, t.direction, t.contracts, t.entry_price, t.option_type,
                   t.strike, t.expiry, t.entry_time, t.is_reversal_trade, t.fingerprint,
                   COALESCE((
                       SELECT SUM(tl.contracts)
                       FROM trade_legs tl
                       WHERE tl.trade_id = t.trade_id
                         AND tl.leg_type = 'partial_exit'
                   ), 0) AS exited_contracts,
                   t.contracts + COALESCE((
                       SELECT SUM(tl.contracts)
                       FROM trade_legs tl
                       WHERE tl.trade_id = t.trade_id
                         AND tl.leg_type = 'partial_exit'
                   ), 0) AS original_contracts,
                   CASE WHEN t.expiry IS NOT NULL
                        THEN (t.expiry - CURRENT_DATE)
                        ELSE NULL END AS dte
            FROM trades t
            JOIN instruments i ON t.instrument_id = i.instrument_id
            WHERE t.status = 'open'
            ORDER BY t.entry_time
            """,
        )

        option_trades = [
            trade_row for trade_row in open_trades if trade_row["option_type"] not in (None, "stk")
        ]
        if not option_trades:
            _prune_monitor_state(set())
            return

        managed_open_trades = [
            trade_row
            for trade_row in option_trades
            if trade_row["trade_id"] not in ignored_unmanaged_trade_ids
        ]
        if not managed_open_trades:
            _prune_monitor_state(set())
            return
        _prune_monitor_state({int(trade_row["trade_id"]) for trade_row in managed_open_trades})

        global _current_monitor_interval
        _current_monitor_interval = _get_monitor_interval(managed_open_trades)
        logger.debug(
            f"[monitor] Checking {len(managed_open_trades)}/{len(option_trades)} managed open option trade(s) "
            f"(next interval={_current_monitor_interval}s)"
        )

        # Build a policy-aware ExitStrategy so the live monitor uses the active
        # options policy for final profit exits, time stops, and DTE-aware decay
        # stops. Partial trims and post-trim giveback exits are handled below.
        _active_policy = resolve_options_policy(settings_obj=settings)
        _exit_strategy = ExitStrategy(
            ExitRules(
                take_profit_pct=_active_policy.final_profit_exit_gain_pct,
                time_stop_days=_active_policy.time_stop_days,
                time_stop_min_gain_pct=_active_policy.time_stop_min_gain_pct,
                decay_stop_short_dte_pct=_active_policy.decay_stop_short_dte_pct,
                decay_stop_mid_dte_pct=_active_policy.decay_stop_mid_dte_pct,
                credit_spread_profit_pct=settings.trade_expression.credit_spread_profit_pct,
                credit_spread_adverse_cost_multiple=(
                    settings.trade_expression.credit_spread_adverse_cost_multiple
                ),
                credit_spread_loss_pct=settings.trade_expression.credit_spread_loss_pct,
                credit_spread_short_strike_breach_buffer_pct=(
                    settings.trade_expression.credit_spread_short_strike_breach_buffer_pct
                ),
            )
        )

        for trade_row in managed_open_trades:
            trade_id = trade_row["trade_id"]
            ticker = trade_row["ticker"]
            remaining_contracts = _resolve_live_contracts(trade_row, broker_position_map)
            trade_dte = trade_row["dte"]

            try:
                if not settings.earnings.allow_hold_through_earnings:
                    nearest_earnings = await _get_nearest_earnings_date(ticker)
                    if nearest_earnings is not None:
                        today = datetime.now(UTC).date()
                        days_to_earnings = (nearest_earnings - today).days
                        threshold = settings.earnings.force_exit_options_days_before
                        if 0 <= days_to_earnings <= threshold:
                            logger.warning(
                                "[monitor] EARNINGS PROXIMITY: %s trade_id=%s earnings in %sd",
                                ticker,
                                trade_id,
                                days_to_earnings,
                            )
                            success = await _exit_trade(
                                trade_id,
                                remaining_contracts,
                                "earnings_proximity",
                                is_partial=False,
                            )
                            if success:
                                _clear_trade_monitor_state(trade_id)
                            continue

                if _should_force_option_exit_for_remaining_dte(remaining_dte=trade_dte):
                    logger.warning(
                        "[monitor] REMAINING DTE FLOOR: %s trade_id=%s remaining_dte=%s",
                        ticker,
                        trade_id,
                        trade_dte,
                    )
                    success = await _exit_trade(
                        trade_id, remaining_contracts, "remaining_dte_floor", is_partial=False
                    )
                    if success:
                        _clear_trade_monitor_state(trade_id)
                    continue

                underlying_snapshot_map = await execution_broker.get_snapshots([ticker])
                underlying_snapshot = underlying_snapshot_map.get(ticker)
                if underlying_snapshot is None or not underlying_snapshot.last:
                    logger.debug("[monitor] No underlying snapshot for %s", ticker)
                    continue
                current_underlying = float(underlying_snapshot.last)

                right = "C" if (trade_row["option_type"] or "").lower() in {"call", "c"} else "P"
                expiry_date = (
                    trade_row["expiry"] if isinstance(trade_row["expiry"], date_type) else None
                )
                strike = float(trade_row["strike"] or 0.0)
                if expiry_date is None or strike <= 0:
                    continue

                # ── Credit spread monitoring path ─────────────────────────────
                _fp = _trade_fingerprint_dict(trade_row)
                if _fp.get("is_credit_spread"):
                    _cs_short_strike = float(_fp.get("credit_spread_short_strike") or strike)
                    _cs_long_strike = float(_fp.get("credit_spread_long_strike") or 0.0)
                    _cs_right = str(_fp.get("credit_spread_right") or right)
                    _cs_net_credit = float(_fp.get("credit_spread_net_credit") or 0.0)
                    chain = await execution_broker.get_option_chain(ticker)
                    _cs_short_snap = None
                    _cs_long_snap = None
                    for _snap in chain or []:
                        _c = _snap.contract
                        if _c.right.upper() != _cs_right or _c.expiry != expiry_date:
                            continue
                        if abs(_c.strike - _cs_short_strike) < 0.01:
                            _cs_short_snap = _snap
                        if _cs_long_strike > 0 and abs(_c.strike - _cs_long_strike) < 0.01:
                            _cs_long_snap = _snap
                    if _cs_short_snap is None or _cs_long_snap is None:
                        misses = _premium_quote_miss_counts.get(trade_id, 0) + 1
                        _premium_quote_miss_counts[trade_id] = misses
                        logger.warning(
                            "[monitor] Credit spread legs missing for %s trade_id=%s (miss #%s)",
                            ticker,
                            trade_id,
                            misses,
                        )
                        continue
                    _premium_quote_miss_counts.pop(trade_id, None)
                    recent_bars = await execution_broker.get_bars(
                        ticker,
                        "15Min",
                        datetime.now(UTC) - timedelta(hours=14),
                        datetime.now(UTC),
                        limit=40,
                    )
                    thesis_option_type = (
                        OptionType.CALL
                        if _fp.get("expression_type") == "bull_put_spread"
                        else OptionType.PUT
                    )
                    trend_reversal = _detect_underlying_trend_reversal(
                        option_type=thesis_option_type,
                        bars=recent_bars,
                        ticker=ticker,
                    )
                    thesis_failure_reason = _detect_thesis_failure(
                        trade_row=trade_row,
                        option_type=thesis_option_type,
                        current_underlying=current_underlying,
                        recent_bars=recent_bars,
                    )
                    # Mark the spread at the actual close cost: buy back the short leg
                    # at the ask and sell the hedge at the bid.
                    _cs_short_bid = float(_cs_short_snap.bid or 0.0)
                    _cs_short_ask = float(_cs_short_snap.ask or 0.0)
                    _cs_long_bid = float(_cs_long_snap.bid or 0.0)
                    _cs_long_ask = float(_cs_long_snap.ask or 0.0)
                    _cs_mark_bid = max(0.0, _cs_short_bid - _cs_long_ask)
                    _cs_mark_ask = max(0.0, _cs_short_ask - _cs_long_bid)
                    option_type_cs = OptionType.CALL if _cs_right == "C" else OptionType.PUT
                    position_view = options_orchestrator.monitoring.build_snapshot(
                        trade_id=trade_id,
                        ticker=ticker,
                        option_type=option_type_cs,
                        expiry=expiry_date,
                        strike=_cs_short_strike,
                        contracts=remaining_contracts,
                        entry_price=_cs_net_credit,
                        current_price=_cs_mark_ask,
                        underlying_price=current_underlying,
                        quote_time=datetime.now(UTC),
                        bid=_cs_mark_bid,
                        ask=_cs_mark_ask,
                        entry_time=trade_row["entry_time"],
                        trend_reversal=trend_reversal,
                        thesis_failure_reason=thesis_failure_reason,
                        is_credit_spread=True,
                        net_credit_received=_cs_net_credit,
                        long_strike=_cs_long_strike,
                    )
                    exit_decision = _exit_strategy.decide(position_view)
                    if exit_decision.action == "exit":
                        logger.warning(
                            "[monitor] CREDIT SPREAD EXIT: trade_id=%s %s reason=%s pnl=%.1f%%",
                            trade_id,
                            ticker,
                            exit_decision.reason,
                            position_view.unrealized_pnl_pct * 100,
                        )
                        try:
                            _cs_exit_result = await order_manager.execute_credit_spread_exit(
                                trade_id=trade_id,
                                contracts=remaining_contracts,
                                reason=exit_decision.reason,
                            )
                            if _cs_exit_result.success:
                                _clear_trade_monitor_state(trade_id)
                        except Exception as _cs_exc:
                            logger.error(
                                "[monitor] Credit spread exit error trade_id=%s: %s",
                                trade_id,
                                _cs_exc,
                            )
                    continue
                # ── End credit spread monitoring path ─────────────────────────

                chain = await execution_broker.get_option_chain(ticker)
                matching_snapshot = None
                for snap_opt in chain or []:
                    c = snap_opt.contract
                    if (
                        c.right.upper() == right
                        and c.expiry == expiry_date
                        and abs(c.strike - strike) < 0.01
                    ):
                        matching_snapshot = snap_opt
                        break

                if (
                    matching_snapshot is None
                    or not matching_snapshot.bid
                    or not matching_snapshot.ask
                ):
                    misses = _premium_quote_miss_counts.get(trade_id, 0) + 1
                    _premium_quote_miss_counts[trade_id] = misses
                    logger.warning(
                        "[monitor] No live premium for %s trade_id=%s (miss #%s)",
                        ticker,
                        trade_id,
                        misses,
                    )
                    if _should_force_stale_option_quote_exit(
                        trade_row=trade_row,
                        miss_count=misses,
                        remaining_dte=int(trade_dte) if trade_dte is not None else None,
                    ):
                        success = await _exit_trade(
                            trade_id, remaining_contracts, "stale_option_quote", is_partial=False
                        )
                        if success:
                            _clear_trade_monitor_state(trade_id)
                    continue
                _premium_quote_miss_counts.pop(trade_id, None)

                current_premium = (float(matching_snapshot.bid) + float(matching_snapshot.ask)) / 2
                recent_bars = await execution_broker.get_bars(
                    ticker,
                    "15Min",
                    datetime.now(UTC) - timedelta(hours=14),
                    datetime.now(UTC),
                    limit=40,
                )
                option_type = OptionType.CALL if right == "C" else OptionType.PUT
                trend_reversal = _detect_underlying_trend_reversal(
                    option_type=option_type,
                    bars=recent_bars,
                    ticker=ticker,
                )
                thesis_failure_reason = _detect_thesis_failure(
                    trade_row=trade_row,
                    option_type=option_type,
                    current_underlying=current_underlying,
                    recent_bars=recent_bars,
                )
                position_view = options_orchestrator.monitoring.build_snapshot(
                    trade_id=trade_id,
                    ticker=ticker,
                    option_type=option_type,
                    expiry=expiry_date,
                    strike=strike,
                    contracts=remaining_contracts,
                    entry_price=float(trade_row["entry_price"] or 0.0),
                    current_price=current_premium,
                    underlying_price=current_underlying,
                    quote_time=datetime.now(UTC),
                    bid=float(matching_snapshot.bid),
                    ask=float(matching_snapshot.ask),
                    trend_reversal=trend_reversal,
                    is_reversal_trade=bool(trade_row["is_reversal_trade"]),
                    entry_time=trade_row["entry_time"],
                    thesis_failure_reason=thesis_failure_reason,
                )
                _restore_runner_peak_state(trade_id, trade_row)
                peak_pnl_pct, peak_changed = _update_runner_peak_with_change(
                    trade_id,
                    position_view.unrealized_pnl_pct,
                )
                if peak_changed:
                    try:
                        await _persist_runner_peak_state(
                            trade_id=trade_id,
                            trade_row=trade_row,
                            peak_pnl_pct=peak_pnl_pct,
                            policy=_active_policy,
                        )
                    except Exception as exc:
                        logger.warning(
                            "[monitor] Failed to persist runner peak state for trade_id=%s: %s",
                            trade_id,
                            exc,
                        )
                if _should_eod_profit_sweep(
                    trade_id=trade_id,
                    unrealized_pnl_pct=position_view.unrealized_pnl_pct,
                ):
                    logger.warning(
                        "[monitor] EOD_PROFIT_SWEEP: trade_id=%s %s pnl=%.1f%% dte=%s "
                        "minutes_to_close=%s",
                        trade_id,
                        ticker,
                        position_view.unrealized_pnl_pct * 100,
                        position_view.dte,
                        market_clock.minutes_until_close(),
                    )
                    success = await _exit_trade(
                        trade_id,
                        remaining_contracts,
                        "eod_profit_sweep",
                        is_partial=False,
                    )
                    if success:
                        _eod_sweep_exited_trade_ids.add(trade_id)
                        _clear_trade_monitor_state(trade_id)
                    continue

                exit_decision = _exit_strategy.decide(position_view)
                if exit_decision.action == "exit" and exit_decision.reason != "trend_reversal":
                    logger.warning(
                        "[monitor] EXIT decision: trade_id=%s %s reason=%s pnl=%.1f%% dte=%s spread=%.1f%%",
                        trade_id,
                        ticker,
                        exit_decision.reason,
                        position_view.unrealized_pnl_pct * 100,
                        position_view.dte,
                        position_view.spread_pct * 100,
                    )
                    success = await _exit_trade(
                        trade_id,
                        remaining_contracts,
                        exit_decision.reason,
                        is_partial=False,
                    )
                    if success:
                        _clear_trade_monitor_state(trade_id)
                    continue

                ladder_action = _plan_profit_ladder_action(
                    trade_id=trade_id,
                    trade_row=trade_row,
                    remaining_contracts=remaining_contracts,
                    position_view=position_view,
                    policy=_active_policy,
                    peak_pnl_pct=peak_pnl_pct,
                )
                if ladder_action is not None:
                    contracts_to_exit, reason, is_partial, milestones = ladder_action
                    logger.warning(
                        "[monitor] LADDER decision: trade_id=%s %s reason=%s qty=%s pnl=%.1f%% dte=%s",
                        trade_id,
                        ticker,
                        reason,
                        contracts_to_exit,
                        position_view.unrealized_pnl_pct * 100,
                        position_view.dte,
                    )
                    # Structured single-line review record. Captures peak vs.
                    # current pnl so offline analysis can compute "money left
                    # on the table" without correlating multiple log entries.
                    # Used to validate the runner_giveback_split flag before
                    # flipping it from default-off to default-on.
                    logger.info(
                        "[ladder_review] trade_id=%s ticker=%s reason=%s exit_qty=%s "
                        "remaining_qty=%s current_pnl_pct=%.4f peak_pnl_pct=%.4f "
                        "dte=%s runner_armed=%s split_enabled=%s",
                        trade_id,
                        ticker,
                        reason,
                        contracts_to_exit,
                        max(0, remaining_contracts - contracts_to_exit),
                        position_view.unrealized_pnl_pct,
                        peak_pnl_pct,
                        position_view.dte,
                        trade_id in _runner_armed_trade_ids,
                        bool(_active_policy.runner_giveback_split_enabled),
                    )
                    success = await _exit_trade(
                        trade_id,
                        contracts_to_exit,
                        reason,
                        is_partial=is_partial,
                    )
                    if success:
                        if reason == "post_trim_giveback_partial":
                            # Trade is now on the runner trail — subsequent
                            # giveback checks use runner_giveback_trail_pct
                            # instead of the standard 12%. The peak re-anchor
                            # below (in the is_partial branch) measures the
                            # wider trail from now-current pnl, not the
                            # pre-giveback high that triggered this exit.
                            _runner_armed_trade_ids.add(trade_id)
                        if is_partial:
                            _profit_targets_hit.setdefault(trade_id, set()).update(milestones)
                            _runner_peak_pnl_pct[trade_id] = position_view.unrealized_pnl_pct
                            try:
                                await _persist_runner_peak_state(
                                    trade_id=trade_id,
                                    trade_row=trade_row,
                                    peak_pnl_pct=position_view.unrealized_pnl_pct,
                                    policy=_active_policy,
                                )
                            except Exception as exc:
                                logger.warning(
                                    "[monitor] Failed to persist post-trim runner peak for trade_id=%s: %s",
                                    trade_id,
                                    exc,
                                )
                        else:
                            _clear_trade_monitor_state(trade_id)
                    continue

                if exit_decision.action == "exit":
                    logger.warning(
                        "[monitor] EXIT decision: trade_id=%s %s reason=%s pnl=%.1f%% dte=%s spread=%.1f%%",
                        trade_id,
                        ticker,
                        exit_decision.reason,
                        position_view.unrealized_pnl_pct * 100,
                        position_view.dte,
                        position_view.spread_pct * 100,
                    )
                    success = await _exit_trade(
                        trade_id,
                        remaining_contracts,
                        exit_decision.reason,
                        is_partial=False,
                    )
                    if success:
                        _clear_trade_monitor_state(trade_id)
                    continue

                if exit_decision.action == "review":
                    logger.warning(
                        "[monitor] REVIEW decision: trade_id=%s %s reason=%s",
                        trade_id,
                        ticker,
                        exit_decision.reason,
                    )

            except Exception as e:
                logger.error(
                    f"[monitor] Error monitoring trade_id={trade_id} {ticker}: {e}",
                    exc_info=True,
                )

    except Exception as e:
        logger.error(f"[monitor] _monitor_open_option_positions error: {e}", exc_info=True)


async def _position_monitor_loop() -> None:
    """
    Background loop — monitors open positions during market hours.

    Sleep interval is dynamic based on open option DTE.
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

        if settings.trade_mode != "options":
            logger.critical("run_paper now supports options mode only")
            append_bootstrap_log("startup: rejected non-options trade_mode")
            return False

        _bootstrap_options_regime_cache()

        # 2. Load persisted state
        await pdt_counter.load_state()
        logger.info(
            f"PDT state: {pdt_counter.day_trade_count} day trades, "
            f"swing_only={pdt_counter.swing_only_mode}"
        )
        await kill_switch.load_state()
        if kill_switch.triggered:
            logger.warning("Kill switch already triggered today — no new entries will be placed")

        # 3. Connect to broker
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

        # Restore today's P&L from broker before allowing any scan cycle to run.
        # Fail-closed: if broker doesn't respond, kill switch triggers to prevent
        # trading on zero P&L after a mid-session restart.
        await kill_switch.restore_pnl_on_startup()
        if kill_switch.triggered:
            logger.warning(
                "Kill switch triggered after P&L restore — no new entries will be placed"
            )

        reconciliation_summary = await _run_startup_reconciliation()

        # Evaluate inherited positions from prior sessions against today's tape.
        # Must run after reconciliation so adopted positions are in the DB.
        if market_clock.is_market_open():
            await _evaluate_inherited_positions()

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
        event_bus.subscribe(EventType.KILL_SWITCH_TRIGGERED, _on_kill_switch_triggered)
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


async def _run_full_scan_cycle(*, allow_execution: bool = True):
    if settings.trade_mode != "options":
        raise RuntimeError("run_paper now supports options mode only")
    await _run_options_scan_cycle(allow_execution=allow_execution)


_MOMENTUM_FLAT_THRESHOLD = 0.002  # 0.2% — within this band the 15-min move is "flat"


async def _check_entry_momentum(ticker: str, option_type: OptionType) -> tuple[bool, str]:
    """
    Confirm the underlying is moving in the thesis direction over the last closed
    15-minute bar before allowing entry.

    Rule:
      PUT  — last closed 15-min bar must be flat or down (move <= +0.2%)
      CALL — last closed 15-min bar must be flat or up   (move >= -0.2%)

    Returns (allowed, reason_string).
    Skips the check (returns True) when fewer than 2 closed bars are available.
    """
    try:
        now = datetime.now(UTC)
        bars = await execution_broker.get_bars(
            ticker,
            "15Min",
            now - timedelta(hours=2),
            now,
            limit=10,
        )
        current_bucket_minute = (now.minute // 15) * 15
        bucket_start = now.replace(minute=current_bucket_minute, second=0, microsecond=0)
        closed = [
            b
            for b in bars
            if getattr(b, "timestamp", None) is not None and b.timestamp < bucket_start
        ]
        if len(closed) < 2:
            return True, "insufficient 15-min history — momentum check skipped"

        last_close = float(closed[-1].close)
        prev_close = float(closed[-2].close)
        move = (last_close / prev_close - 1.0) if prev_close > 0 else 0.0

        if option_type == OptionType.PUT and move > _MOMENTUM_FLAT_THRESHOLD:
            return False, (
                f"PUT momentum rejected: {ticker} +{move:.1%} last 15-min bar — "
                "tape moving up, not confirming bearish entry"
            )
        if option_type == OptionType.CALL and move < -_MOMENTUM_FLAT_THRESHOLD:
            return False, (
                f"CALL momentum rejected: {ticker} {move:.1%} last 15-min bar — "
                "tape moving down, not confirming bullish entry"
            )
        return True, f"momentum ok: {ticker} {move:+.1%} last 15-min bar"
    except Exception as exc:
        logger.warning(
            "[options] Momentum check FAILED for %s: %s — fail-open, entry allowed but unconfirmed",
            ticker,
            exc,
        )
        return True, "momentum check error — fail-open"


def _resolve_signal_option_window(signal: Signal) -> tuple[float, int, int, int, int]:
    policy = resolve_options_policy(settings_obj=settings)
    fingerprint = signal.fingerprint or {}
    is_reversal = bool(fingerprint.get("is_reversal_trade"))

    if is_reversal and policy.reversal_enabled:
        min_dte = policy.reversal_min_dte
        max_dte = policy.reversal_max_dte
        preferred_min = min_dte
        preferred_max = max_dte
    else:
        min_dte = policy.min_dte
        max_dte = policy.max_dte
        preferred_min = policy.preferred_dte_min
        preferred_max = policy.preferred_dte_max

    setup_type = str(
        fingerprint.get("setup_type")
        or infer_option_setup_type(
            is_reversal=is_reversal,
            bars_since_event=fingerprint.get("bars_since_event"),
            break_distance_pct=fingerprint.get("break_distance_pct"),
        )
    )
    preferred_min, preferred_max = resolve_setup_preferred_dte_window(
        setup_type,
        min_dte=min_dte,
        max_dte=max_dte,
        preferred_min=preferred_min,
        preferred_max=preferred_max,
    )

    signal.fingerprint = fingerprint
    fingerprint["setup_type"] = setup_type
    fingerprint["preferred_dte_min"] = preferred_min
    fingerprint["preferred_dte_max"] = preferred_max

    target_delta = float(policy.target_delta)
    if preferred_max <= 0:
        preferred_max = signal.dte if signal.dte > 0 else max_dte
    return target_delta, min_dte, max_dte, preferred_min, preferred_max


def _build_option_quote_from_snapshot(
    signal: Signal,
    snapshot,
    *,
    current_price: float,
) -> OptionQuote | None:
    bid = float(snapshot.bid or 0.0)
    ask = float(snapshot.ask or 0.0)
    if bid <= 0 or ask <= 0 or ask < bid:
        return None

    right = str(snapshot.contract.right or "").upper()
    if right not in {"C", "P"}:
        return None

    option_type = OptionType.CALL if right == "C" else OptionType.PUT
    mid = (bid + ask) / 2.0
    available_greeks = tuple(
        greek
        for greek, raw in (
            ("delta", snapshot.delta),
            ("gamma", snapshot.gamma),
            ("theta", snapshot.theta),
            ("vega", snapshot.vega),
        )
        if raw is not None
    )
    return OptionQuote(
        instrument_id=signal.instrument_id,
        ticker=signal.ticker,
        snapshot_time=datetime.now(UTC),
        expiry=snapshot.contract.expiry,
        strike=float(snapshot.contract.strike),
        option_type=option_type,
        bid=bid,
        ask=ask,
        mid=mid,
        last=float(snapshot.last) if snapshot.last is not None else mid,
        volume=int(snapshot.volume or 0),
        open_interest=int(snapshot.open_interest or 0),
        implied_vol=float(snapshot.iv or 0.0),
        delta=float(snapshot.delta or 0.0),
        gamma=float(snapshot.gamma or 0.0),
        theta=float(snapshot.theta or 0.0),
        vega=float(snapshot.vega or 0.0),
        underlying_price=current_price,
        available_greeks=available_greeks,
        source=f"{_BROKER_NAME}_option_chain",
    )


async def _fetch_live_option_quote(signal: Signal, current_price: float) -> OptionQuote | None:
    """
    Select a liquid contract for the canonical scan cycle.

    The signal supplies direction and a target DTE, but not a fully specified
    contract. We choose the best available contract from the live broker chain
    using the active options policy.
    """
    try:
        chain = await execution_broker.get_option_chain(signal.ticker)
    except Exception as exc:
        logger.warning("[options] Live option chain fetch failed for %s: %s", signal.ticker, exc)
        return None

    if not chain:
        logger.warning("[options] No option chain returned for %s", signal.ticker)
        return None

    target_delta, min_dte, max_dte, preferred_min, preferred_max = _resolve_signal_option_window(
        signal
    )
    target_dte = signal.dte if signal.dte > 0 else round((preferred_min + preferred_max) / 2)
    desired_right = "C" if signal.option_type == OptionType.CALL else "P"
    fingerprint = signal.fingerprint or {}
    reference_price = current_price or float(
        fingerprint.get("snapshot_price", 0.0) or signal.strike or 0.0
    )

    def _passes_base_filters(snapshot) -> bool:
        if str(snapshot.contract.right or "").upper() != desired_right:
            return False
        if signal.expiry and snapshot.contract.expiry != signal.expiry:
            return False
        dte = (snapshot.contract.expiry - date_type.today()).days
        if dte < min_dte or dte > max_dte:
            return False
        bid = float(snapshot.bid or 0.0)
        ask = float(snapshot.ask or 0.0)
        if bid <= 0 or ask <= 0 or ask < bid:
            return False
        return True

    base_candidates = [snapshot for snapshot in chain if _passes_base_filters(snapshot)]
    if not base_candidates:
        logger.warning(
            "[options] No contracts matched %s %s DTE window %s-%s",
            signal.ticker,
            desired_right,
            min_dte,
            max_dte,
        )
        return None

    policy = resolve_options_policy(settings_obj=settings)
    has_open_interest_data = any(snapshot.open_interest is not None for snapshot in base_candidates)

    def _strike_distance_pct(snapshot) -> float:
        if reference_price <= 0:
            return 0.0
        return abs(float(snapshot.contract.strike) - reference_price) / reference_price

    # When the broker doesn't return OI for any contract, require 5× the normal
    # volume minimum as a liquidity proxy. Mirrors engines/options/scanning.py.
    effective_min_daily_volume = (
        policy.min_daily_volume if has_open_interest_data else policy.min_daily_volume * 5
    )

    strict_candidates = []
    for snapshot in base_candidates:
        strike_distance_pct = _strike_distance_pct(snapshot)
        if strike_distance_pct > policy.max_strike_distance_pct:
            continue
        if has_open_interest_data and int(snapshot.open_interest or 0) < policy.min_open_interest:
            continue
        if int(snapshot.volume or 0) < effective_min_daily_volume:
            continue
        delta = abs(float(snapshot.delta or 0.0)) if snapshot.delta is not None else None
        if delta is not None and not (policy.delta_min <= delta <= policy.delta_max):
            continue
        quote = _build_option_quote_from_snapshot(signal, snapshot, current_price=reference_price)
        if quote is None:
            continue
        if quote.spread_pct > policy.max_spread_pct:
            continue
        strict_candidates.append(snapshot)

    if not strict_candidates:
        logger.warning(
            "[options] No contracts pass strict OI/volume/spread/delta filters for %s "
            "(base=%d, has_oi_data=%s, min_vol=%d) — rejecting signal",
            signal.ticker,
            len(base_candidates),
            has_open_interest_data,
            effective_min_daily_volume,
        )
        return None

    candidate_pool = strict_candidates
    logger.debug("[options] %s strict option candidates=%s", signal.ticker, len(strict_candidates))

    def _candidate_rank(snapshot) -> tuple[float, ...]:
        dte = (snapshot.contract.expiry - date_type.today()).days
        quote = _build_option_quote_from_snapshot(signal, snapshot, current_price=reference_price)
        spread_pct = quote.spread_pct if quote is not None else float("inf")
        delta_penalty = (
            abs(abs(float(snapshot.delta or 0.0)) - target_delta)
            if snapshot.delta is not None
            else 9.0
        )
        open_interest_penalty = -float(snapshot.open_interest or 0)
        volume_penalty = -float(snapshot.volume or 0)
        in_preferred_window = 0.0 if preferred_min <= dte <= preferred_max else 1.0
        return (
            in_preferred_window,
            abs(dte - target_dte),
            _strike_distance_pct(snapshot),
            delta_penalty,
            spread_pct,
            open_interest_penalty,
            volume_penalty,
        )

    selected = min(candidate_pool, key=_candidate_rank)
    quote = _build_option_quote_from_snapshot(signal, selected, current_price=reference_price)
    if quote is None:
        return None

    logger.info(
        "[options] Selected live contract %s %s %.2f exp=%s bid=%.2f ask=%.2f dte=%s",
        signal.ticker,
        quote.option_type.value,
        quote.strike,
        quote.expiry,
        quote.bid,
        quote.ask,
        quote.dte,
    )
    return quote


async def _pre_execute_signal(signal: Signal, option_quote: OptionQuote | None) -> tuple[bool, str]:
    if settings.trade_mode != "options":
        return True, ""

    # Block if there is already an open position in this ticker.
    open_count = await db.fetchval(
        """
        SELECT COUNT(*) FROM trades t
        JOIN instruments i ON t.instrument_id = i.instrument_id
        WHERE i.ticker = $1 AND t.status = 'open'
        """,
        signal.ticker,
    )
    if int(open_count or 0) > 0:
        return False, f"{signal.ticker} already has an open position — skipping"

    # Block re-entry after a stop-loss exit on the same ticker today.
    # Chasing a losing trade on the same day compounds losses (NVDA 2026-03-23 lesson).
    stop_loss_today = await db.fetchval(
        """
        SELECT COUNT(*) FROM trades t
        JOIN instruments i ON t.instrument_id = i.instrument_id
        WHERE i.ticker = $1
          AND t.stop_type_hit = 'stop_loss'
          AND DATE(t.exit_time AT TIME ZONE 'America/New_York')
              = (CURRENT_TIMESTAMP AT TIME ZONE 'America/New_York')::date
        """,
        signal.ticker,
    )
    if int(stop_loss_today or 0) > 0:
        return (
            False,
            f"{signal.ticker} hit a stop-loss earlier today — no re-entry allowed same day",
        )

    # Block re-entry after ANY filled trade on the same ticker today, even
    # winners. Compounding GOOG-style trades (close at +X%, re-enter, second
    # leg often gives back) adds variance without proportional edge:
    #   GOOG 2026-04-30 trade #50 +$2,120 → trade #52 −$810 mark within 30 min
    # The first trade's edge is already captured; the second is fresh
    # exposure on a name we just closed. Skip and let scan_cycle find a
    # different setup.
    same_day_entries = await db.fetchval(
        """
        SELECT COUNT(*) FROM trades t
        JOIN instruments i ON t.instrument_id = i.instrument_id
        WHERE i.ticker = $1
          AND DATE(t.entry_time AT TIME ZONE 'America/New_York')
              = (CURRENT_TIMESTAMP AT TIME ZONE 'America/New_York')::date
        """,
        signal.ticker,
    )
    if int(same_day_entries or 0) > 0:
        return (
            False,
            f"{signal.ticker} already traded once today — no same-day re-entry",
        )

    momentum_ok, momentum_reason = await _check_entry_momentum(signal.ticker, signal.option_type)
    if not momentum_ok:
        await monitoring_state.record_event(
            "INFO",
            "OPTIONS_ENTRY_BLOCKED_MOMENTUM",
            momentum_reason,
            payload={
                "ticker": signal.ticker,
                "option_type": signal.option_type.value,
                "strike": option_quote.strike if option_quote is not None else signal.strike,
                "expiry": (
                    option_quote.expiry.isoformat()
                    if option_quote is not None and option_quote.expiry
                    else signal.expiry.isoformat()
                    if signal.expiry
                    else None
                ),
            },
        )
        return False, momentum_reason

    return True, momentum_reason


async def _get_earnings_days_for_ticker(ticker: str) -> int | None:
    """Wrapper around the cached earnings lookup for ScanCycleDependencies."""
    nearest = await _get_nearest_earnings_date(ticker)
    if nearest is None:
        return None
    from datetime import UTC, datetime

    today = datetime.now(UTC).date()
    days = (nearest - today).days
    return days if days >= 0 else None


def _build_scan_cycle_deps(*, allow_execution: bool) -> ScanCycleDependencies:
    return ScanCycleDependencies(
        ensure_db_ready=_ensure_db_ready,
        enrich_candidate=research_service.enrich_candidate,
        build_risk_state=_build_risk_state,
        fetch_live_option_quote=_fetch_live_option_quote,
        logger=logger,
        et=ET,
        allow_execution=allow_execution,
        pre_execute_signal=_pre_execute_signal,
        get_earnings_days=_get_earnings_days_for_ticker,
    )


async def _run_options_scan_cycle(*, allow_execution: bool = True) -> None:
    # Hard gate 1: kill switch blocks new entries for the rest of the trading day.
    # In-memory state is set when cap is hit; also reloaded from DB on restart.
    if kill_switch.triggered:
        logger.info("[options] Kill switch active — skipping scan cycle, no new entries today")
        return

    await run_canonical_scan_cycle(_build_scan_cycle_deps(allow_execution=allow_execution))


def _is_past_post_close_buffer(now: datetime | None = None) -> bool:
    """Return True once today's configured post-close buffer has elapsed."""
    now_et = market_clock.to_et(now or market_clock.now_et())
    if not market_clock.is_trading_day(now_et.date()):
        return False

    close_time = market_clock.market_close_time(now_et.date())
    close_dt = now_et.replace(
        hour=close_time.hour,
        minute=close_time.minute,
        second=0,
        microsecond=0,
    )
    buffer_end = close_dt + timedelta(minutes=settings.scheduler.post_close_buffer_min)
    return now_et >= buffer_end


async def main_loop():
    """
    Main trading loop for the options engine.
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
                rows = await db.fetch("SELECT ticker FROM instruments WHERE in_watchlist = true")
                watchlist = [r["ticker"] for r in rows]
                await market_data_provider.stage1_snapshot_scan(watchlist)
                await asyncio.sleep(300)

            else:
                if _is_past_post_close_buffer():
                    logger.info("Post-close buffer elapsed — exiting runtime for clean shutdown")
                    append_bootstrap_log("main_loop: post-close buffer elapsed")
                    break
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
        # Cancel any remaining background tasks so the event loop can exit cleanly
        current = asyncio.current_task()
        for task in asyncio.all_tasks():
            if task is not current:
                task.cancel()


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
            await regime_classifier.daily_reset()
            await kill_switch.daily_reset()
            await pdt_counter.daily_reset()
            await fill_tracker.daily_reset()
            _eod_sweep_exited_trade_ids.clear()
            await event_bus.publish(
                EventType.DAILY_RESET,
                {
                    "date": datetime.now(ET).date().isoformat(),
                },
            )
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
