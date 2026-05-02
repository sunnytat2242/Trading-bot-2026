"""
Telegram alert engine — autonomous monitoring agent.

Sends Telegram messages when human intervention is needed:
    - IBKR connection lost / restored
    - Kill switch triggered
    - PDT limit reached
    - Regime changed
    - Data gap detected (no bars for 15+ min during market hours)
    - Trade executed (fill received — entry/exit with P&L)
    - Daily EOD P&L sheet at market close
    - Bot startup / shutdown notifications

Usage:
    from monitoring.telegram_alerts import telegram_alerter

    # During startup:
    await telegram_alerter.start()

    # During shutdown:
    await telegram_alerter.stop()
"""

from __future__ import annotations

import asyncio
import html
import logging
from collections import deque
from datetime import datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import telegram

from config.settings import settings
from core.clock import market_clock
from core.events import EventType, event_bus
from monitoring.db_queries import monitoring_queries
from monitoring.reporting import (
    ScanSummaryView,
    format_operator_snapshot,
    render_open_positions_block,
    render_position_heartbeat,
    render_scan_summary,
    render_shutdown_message,
    render_startup_message,
)
from monitoring.service_health import monitoring_state
from services.unusual_whales_client import unusual_whales
from services.uw_alert_artifact import (
    build_index_flow_record,
    index_flow_artifact_symbols,
    persist_index_flow_records,
)
from services.uw_normalization import filter_latest_relevant_uw_rows, group_related_uw_flows
from services.uw_parsers import extract_ticker

logger = logging.getLogger(__name__)

ET = ZoneInfo("US/Eastern")

# Rate limit: suppress duplicate alerts of the same type within this window
RATE_LIMIT_SECONDS = 60

# Health check interval during market hours (seconds)
HEALTH_CHECK_INTERVAL = 300  # 5 minutes

# Position heartbeat interval during market hours (seconds)
POSITION_HEARTBEAT_INTERVAL = 3600  # 60 minutes

# Data gap threshold: alert if no bars collected for this many minutes
DATA_GAP_THRESHOLD_MIN = 15

# EOD summary time (4:05 PM ET — 5 min after close)
EOD_SUMMARY_TIME = time(16, 5)


class TelegramAlerter:
    """
    Autonomous monitoring agent that watches the trading bot
    and sends Telegram alerts when human intervention is needed.
    """

    def __init__(self):
        self._bot: telegram.Bot | None = None
        self._chat_id: str = ""
        self._enabled: bool = False
        self._health_task: asyncio.Task | None = None
        self._position_task: asyncio.Task | None = None
        self._eod_task: asyncio.Task | None = None
        self._uw_hourly_task: asyncio.Task | None = None
        self._last_alert_times: dict[str, datetime] = {}
        self._running: bool = False
        self._ai_cycle_history: deque[dict[str, int]] = deque(maxlen=20)
        self._last_ai_approval_at: datetime | None = None
        self._last_known_regime: str | None = None  # suppress restart spam
        self._last_uw_hourly_report_at: datetime | None = None

    # ── Lifecycle ─────────────────────────────────────────────────

    async def start(self) -> bool:
        """
        Initialize the Telegram bot and subscribe to events.
        Returns True if enabled and ready, False if disabled/misconfigured.
        """
        if not settings.telegram.enabled:
            logger.info("Telegram alerts disabled in config")
            return False

        if not settings.telegram.bot_token or not settings.telegram.chat_id:
            logger.warning(
                "Telegram alerts enabled but bot_token or chat_id is empty. "
                "Add credentials to config/secrets.env"
            )
            return False

        try:
            self._bot = telegram.Bot(token=settings.telegram.bot_token)
            self._chat_id = settings.telegram.chat_id
            self._enabled = True
            self._running = True

            # Subscribe to critical events
            event_bus.subscribe(EventType.CONNECTION_LOST, self._on_connection_lost)
            event_bus.subscribe(EventType.CONNECTION_RESTORED, self._on_connection_restored)
            event_bus.subscribe(EventType.KILL_SWITCH_TRIGGERED, self._on_kill_switch)
            event_bus.subscribe(EventType.PDT_LIMIT_REACHED, self._on_pdt_limit)
            event_bus.subscribe(EventType.REGIME_CHANGED, self._on_regime_changed)
            event_bus.subscribe(EventType.PROTECT_MODE_ENTERED, self._on_protect_mode)
            event_bus.subscribe(EventType.DRAWDOWN_THRESHOLD_HIT, self._on_drawdown)

            # Subscribe to trade events
            event_bus.subscribe(EventType.FILL_RECEIVED, self._on_fill_received)
            event_bus.subscribe(EventType.ORDER_PLACED, self._on_order_placed)
            event_bus.subscribe(EventType.ORDER_CANCELLED, self._on_order_cancelled)

            # Start background loops
            self._health_task = asyncio.create_task(self._health_check_loop())
            self._position_task = asyncio.create_task(self._position_heartbeat_loop())
            self._eod_task = asyncio.create_task(self._eod_summary_loop())
            if settings.whale_engine.hourly_telegram_alerts_enabled:
                self._uw_hourly_task = asyncio.create_task(self._uw_hourly_flow_digest_loop())

            logger.info("Telegram alerter started")
            return True

        except Exception as e:
            logger.error(f"Failed to start Telegram alerter: {e}")
            self._enabled = False
            return False

    async def stop(self):
        """Clean shutdown — cancel background tasks."""
        self._running = False

        if self._health_task and not self._health_task.done():
            self._health_task.cancel()
            try:
                await self._health_task
            except asyncio.CancelledError:
                pass

        if self._position_task and not self._position_task.done():
            self._position_task.cancel()
            try:
                await self._position_task
            except asyncio.CancelledError:
                pass

        if self._eod_task and not self._eod_task.done():
            self._eod_task.cancel()
            try:
                await self._eod_task
            except asyncio.CancelledError:
                pass

        if self._uw_hourly_task and not self._uw_hourly_task.done():
            self._uw_hourly_task.cancel()
            try:
                await self._uw_hourly_task
            except asyncio.CancelledError:
                pass

        # Unsubscribe from events
        event_bus.unsubscribe(EventType.CONNECTION_LOST, self._on_connection_lost)
        event_bus.unsubscribe(EventType.CONNECTION_RESTORED, self._on_connection_restored)
        event_bus.unsubscribe(EventType.KILL_SWITCH_TRIGGERED, self._on_kill_switch)
        event_bus.unsubscribe(EventType.PDT_LIMIT_REACHED, self._on_pdt_limit)
        event_bus.unsubscribe(EventType.REGIME_CHANGED, self._on_regime_changed)
        event_bus.unsubscribe(EventType.PROTECT_MODE_ENTERED, self._on_protect_mode)
        event_bus.unsubscribe(EventType.DRAWDOWN_THRESHOLD_HIT, self._on_drawdown)
        event_bus.unsubscribe(EventType.FILL_RECEIVED, self._on_fill_received)
        event_bus.unsubscribe(EventType.ORDER_PLACED, self._on_order_placed)
        event_bus.unsubscribe(EventType.ORDER_CANCELLED, self._on_order_cancelled)

        logger.info("Telegram alerter stopped")

    # ── Message sending ───────────────────────────────────────────

    async def send_message(self, text: str, alert_type: str = "general") -> bool:
        """
        Send a Telegram message. Rate-limited per alert_type.
        Returns True if sent, False if suppressed or failed.
        """
        if not self._enabled or not self._bot:
            return False

        # Rate limiting
        now = datetime.now()
        last_sent = self._last_alert_times.get(alert_type)
        if last_sent and (now - last_sent).total_seconds() < RATE_LIMIT_SECONDS:
            logger.debug(f"Rate-limited alert: {alert_type}")
            return False

        try:
            await self._bot.send_message(
                chat_id=self._chat_id,
                text=self._sanitize_html(text),
                parse_mode="HTML",
            )
            self._last_alert_times[alert_type] = now
            logger.info(f"Telegram alert sent: {alert_type}")
            return True
        except Exception as e:
            logger.error(f"Failed to send Telegram message: {e}")
            return False

    def _sanitize_html(self, text: str) -> str:
        """Escape dynamic HTML while preserving the small set of tags we use."""
        placeholders = {
            "<b>": "__TG_B_OPEN__",
            "</b>": "__TG_B_CLOSE__",
            "<i>": "__TG_I_OPEN__",
            "</i>": "__TG_I_CLOSE__",
            "<code>": "__TG_CODE_OPEN__",
            "</code>": "__TG_CODE_CLOSE__",
            "&amp;": "__TG_AMP__",
        }

        sanitized = text
        for original, placeholder in placeholders.items():
            sanitized = sanitized.replace(original, placeholder)

        sanitized = html.escape(sanitized, quote=False)

        for original, placeholder in placeholders.items():
            sanitized = sanitized.replace(placeholder, original)

        return sanitized

    async def send_startup_message(self):
        """Send bot startup notification."""
        now_et = datetime.now(ET)
        snapshot = await monitoring_state.build_operator_snapshot(include_positions=False)
        msg = render_startup_message(snapshot, now_et)
        await self.send_message(msg, "startup")

    async def send_shutdown_message(self):
        """Send bot shutdown notification."""
        now_et = datetime.now(ET)
        snapshot = await monitoring_state.build_operator_snapshot(include_positions=False)
        msg = render_shutdown_message(snapshot, now_et)
        await self.send_message(msg, "shutdown")

    async def send_scan_summary(
        self,
        *,
        scanner_count: int,
        merged_count: int,
        minervini_passed: int,
        minervini_ambiguous_count: int = 0,
        freshness_enabled: bool = False,
        freshness_passed_count: int = 0,
        freshness_blocked_count: int = 0,
        freshness_block_reasons: dict[str, int] | None = None,
        approval_mode: str = "ai",
        gate_passed: list[dict[str, Any]],
        gate_blocked: list[dict[str, Any]],
        ai_approved: list[dict[str, Any]],
        ai_rejected: list[dict[str, Any]],
        macro_blocked: list[dict[str, Any]],
        trades_allocated: int,
        source_bucket_counts: dict[str, int] | None = None,
        db_backed_count: int = 0,
        priced_count: int = 0,
        ready_count: int = 0,
        warming_count: int = 0,
        unavailable_count: int = 0,
        ai_queue_count: int = 0,
        ai_queue_cap: int = 0,
        ai_deferred_count: int = 0,
        top_candidates_count: int = 0,
        enriched_count: int = 0,
        signals_built_count: int = 0,
        ai_evaluated: int = 0,
        ai_timeouts: int = 0,
        scan_duration_ms: int = 0,
        skipped_reason: str | None = None,
    ) -> bool:
        """Send a concise post-scan status update to Telegram."""
        now_et = datetime.now(ET)
        if approval_mode == "ai" and ai_approved:
            self._last_ai_approval_at = now_et
        if approval_mode == "ai" and ai_evaluated > 0:
            self._ai_cycle_history.append(
                {
                    "evaluated": ai_evaluated,
                    "timeouts": ai_timeouts,
                    "approved": len(ai_approved),
                }
            )

        positions_summary = await self._build_positions_summary()
        msg = render_scan_summary(
            ScanSummaryView(
                scanner_count=scanner_count,
                merged_count=merged_count,
                minervini_passed=minervini_passed,
                minervini_ambiguous_count=minervini_ambiguous_count,
                freshness_enabled=freshness_enabled,
                freshness_passed_count=freshness_passed_count,
                freshness_blocked_count=freshness_blocked_count,
                freshness_block_reasons=freshness_block_reasons,
                approval_mode=approval_mode,
                gate_passed=gate_passed,
                gate_blocked=gate_blocked,
                ai_approved=ai_approved,
                ai_rejected=ai_rejected,
                macro_blocked=macro_blocked,
                trades_allocated=trades_allocated,
                source_bucket_counts=source_bucket_counts,
                db_backed_count=db_backed_count,
                priced_count=priced_count,
                ready_count=ready_count,
                warming_count=warming_count,
                unavailable_count=unavailable_count,
                ai_queue_count=ai_queue_count,
                ai_queue_cap=ai_queue_cap,
                ai_deferred_count=ai_deferred_count,
                top_candidates_count=top_candidates_count,
                enriched_count=enriched_count,
                signals_built_count=signals_built_count,
                ai_evaluated=ai_evaluated,
                ai_timeouts=ai_timeouts,
                scan_duration_ms=scan_duration_ms,
                skipped_reason=skipped_reason,
                last_ai_approval_at=self._last_ai_approval_at,
                ai_cycle_history=tuple(self._ai_cycle_history),
                positions_summary=positions_summary,
            ),
            now_et,
        )

        return await self.send_message(msg[:4000], "scan_summary")

    async def send_trade_error_alert(
        self,
        *,
        trade_id: int,
        contracts: int,
        reason: str,
        error: str,
    ) -> bool:
        """Send a focused alert when a trade execution fails."""
        msg = (
            f"<b>Trade Execution Error</b>\n"
            f"\n"
            f"Time: {datetime.now(ET).strftime('%H:%M:%S ET')}\n"
            f"Trade ID: {trade_id}\n"
            f"Contracts: {contracts}\n"
            f"Reason: {reason}\n"
            f"Error: {error}"
        )
        return await self.send_message(msg, f"trade_error_{trade_id}")

    async def send_scan_error_alert(self, *, error: str) -> bool:
        """Send a focused alert when a scan cycle fails hard."""
        msg = (
            f"<b>Scan Cycle Error</b>\n"
            f"\n"
            f"Time: {datetime.now(ET).strftime('%H:%M:%S ET')}\n"
            f"Error: {error}"
        )
        return await self.send_message(msg, "scan_cycle_error")

    def _get_field(self, obj: Any, key: str, default: Any = None) -> Any:
        """Support dict-like and attribute-style broker payloads."""
        if isinstance(obj, dict):
            return obj.get(key, default)
        return getattr(obj, key, default)

    async def _build_positions_summary(self) -> str:
        """Build a concise open-positions + P&L block from live broker state."""
        try:
            snapshot = await monitoring_state.build_operator_snapshot(include_positions=True)
        except Exception as e:
            logger.warning("Telegram position summary fetch failed: %s", e)
            return ""
        return format_operator_snapshot(snapshot)

    # ── Event handlers ────────────────────────────────────────────

    async def _on_connection_lost(self, data: Any):
        await monitoring_state.record_event(
            "ERROR",
            "CONNECTION_LOST",
            "Broker connection lost",
            payload={"data": data if isinstance(data, dict) else str(data or "")},
        )
        msg = (
            f"<b>IBKR Connection Lost</b>\n"
            f"\n"
            f"Time: {datetime.now(ET).strftime('%H:%M:%S ET')}\n"
            f"\n"
            f"<b>Action needed:</b>\n"
            f"1. Check if TWS/Gateway is still running\n"
            f"2. Verify API settings in TWS (port {settings.ibkr.port})\n"
            f"3. Bot will attempt auto-reconnect ({settings.ibkr.max_reconnect_attempts} attempts)"
        )
        await self.send_message(msg, "connection_lost")

    async def _on_connection_restored(self, data: Any):
        await monitoring_state.record_event(
            "INFO",
            "CONNECTION_RESTORED",
            "Broker connection restored",
            payload={"data": data if isinstance(data, dict) else str(data or "")},
        )
        msg = (
            f"<b>IBKR Connection Restored</b>\n"
            f"\n"
            f"Time: {datetime.now(ET).strftime('%H:%M:%S ET')}\n"
            f"No action needed."
        )
        await self.send_message(msg, "connection_restored")

    async def _on_kill_switch(self, data: Any):
        reason = data.get("reason", "unknown") if isinstance(data, dict) else str(data or "unknown")
        await monitoring_state.record_event(
            "CRITICAL",
            "KILL_SWITCH_TRIGGERED",
            f"Kill switch triggered: {reason}",
            payload={"reason": reason},
        )
        msg = (
            f"<b>KILL SWITCH TRIGGERED</b>\n"
            f"\n"
            f"Time: {datetime.now(ET).strftime('%H:%M:%S ET')}\n"
            f"Reason: {reason}\n"
            f"\n"
            f"<b>All trading halted.</b>\n"
            f"\n"
            f"<b>Action needed:</b>\n"
            f"1. Review open positions\n"
            f"2. Check daily P&L in IBKR\n"
            f"3. Manually reset kill switch after investigation"
        )
        await self.send_message(msg, "kill_switch")

    async def _on_pdt_limit(self, data: Any):
        await monitoring_state.record_event(
            "WARNING",
            "PDT_LIMIT_REACHED",
            "PDT limit reached",
            payload={"limit": settings.risk.pdt_limit},
        )
        msg = (
            f"<b>PDT Limit Reached</b>\n"
            f"\n"
            f"Day trade count: {settings.risk.pdt_limit}/{settings.risk.pdt_limit}\n"
            f"Time: {datetime.now(ET).strftime('%H:%M:%S ET')}\n"
            f"\n"
            f"Bot switched to <b>swing-only mode</b> (no day trades).\n"
            f"This resets on a rolling 5-business-day window."
        )
        await self.send_message(msg, "pdt_limit")

    async def _on_regime_changed(self, data: Any):
        if isinstance(data, dict):
            old = data.get("old_regime", "?")
            new = data.get("new_regime", "?")
        else:
            old, new = "?", str(data or "?")
        # Suppress restart spam: only alert when the regime actually changes
        if new == self._last_known_regime:
            logger.debug(
                "Suppressing regime_changed alert — same regime as before restart (%s)", new
            )
            return
        self._last_known_regime = new
        msg = (
            f"<b>Market Regime Changed</b>\n"
            f"\n"
            f"From: {old}\n"
            f"To: {new}\n"
            f"Time: {datetime.now(ET).strftime('%H:%M:%S ET')}\n"
            f"\n"
            f"Strategy parameters auto-adjusted."
        )
        await self.send_message(msg, "regime_changed")

    async def _on_protect_mode(self, data: Any):
        await monitoring_state.record_event(
            "WARNING",
            "PROTECT_MODE_ENTERED",
            "Protect mode activated",
            payload={"trigger": settings.risk.daily_protect_trigger_usd},
        )
        msg = (
            f"<b>Protect Mode Activated</b>\n"
            f"\n"
            f"Daily P&L threshold reached (${settings.risk.daily_protect_trigger_usd}).\n"
            f"Time: {datetime.now(ET).strftime('%H:%M:%S ET')}\n"
            f"\n"
            f"No new entries allowed (except high-confidence override)."
        )
        await self.send_message(msg, "protect_mode")

    async def _on_drawdown(self, data: Any):
        level = data.get("level", "?") if isinstance(data, dict) else str(data or "?")
        await monitoring_state.record_event(
            "WARNING",
            "DRAWDOWN_ALERT",
            f"Drawdown alert level {level}",
            payload={"level": level},
        )
        msg = (
            f"<b>Drawdown Alert</b>\n"
            f"\n"
            f"Level: {level}\n"
            f"Time: {datetime.now(ET).strftime('%H:%M:%S ET')}\n"
            f"\n"
            f"<b>Action needed:</b> Review position sizing and risk limits."
        )
        await self.send_message(msg, "drawdown")

    # ── Trade event handlers ──────────────────────────────────────

    async def _on_fill_received(self, data: Any):
        """Alert on every trade fill — entry or exit with P&L."""
        if not isinstance(data, dict):
            return

        fill = data.get("fill")
        trade = data.get("trade")
        reason = data.get("reason")
        trade_id = data.get("trade_id")
        is_partial = bool(data.get("is_partial"))
        asset_class = str(data.get("asset_class") or "").lower()

        if not fill or not trade:
            # Minimal fill data — still send basic alert
            msg = (
                f"<b>Trade Fill</b>\n"
                f"\n"
                f"Time: {datetime.now(ET).strftime('%H:%M:%S ET')}\n"
                f"Details: {data}"
            )
            await self.send_message(msg, f"fill_{data.get('perm_id', 'unknown')}")
            return

        try:
            contract = fill.contract
            execution = fill.execution

            symbol = contract.localSymbol or contract.symbol or "?"
            side = execution.side  # "BOT" or "SLD"
            qty = execution.shares
            price = execution.price
            perm_id = trade.order.permId
            realized_pnl = getattr(execution, "realizedPNL", 0.0) or 0.0

            # Determine if this is an entry or exit
            is_buy = side in ("BOT", "BUY")
            action = "BOUGHT" if is_buy else "SOLD"

            # Build contract description
            is_option = asset_class == "option" or bool(
                getattr(contract, "right", "")
                and getattr(contract, "lastTradeDateOrContractMonth", "")
            )
            if is_option:
                contract_desc = (
                    f"{contract.symbol} "
                    f"${contract.strike:.0f} "
                    f"{contract.right} "
                    f"{contract.lastTradeDateOrContractMonth}"
                )
                total_cost = qty * price * 100
                qty_label = "contract(s)"
            else:
                contract_desc = symbol
                total_cost = qty * price
                qty_label = "share(s)"

            detail_lines = []
            if trade_id is not None:
                detail_lines.append(f"Trade ID: {trade_id}")
            if reason:
                detail_lines.append(f"Reason: {reason}")
            if realized_pnl:
                detail_lines.append(f"Realized P/L: ${realized_pnl:,.2f}")
            detail_text = "\n".join(detail_lines)
            if detail_text:
                detail_text = f"{detail_text}\n"

            msg = (
                f"<b>Trade Executed</b>\n"
                f"\n"
                f"{'PARTIAL ' if is_partial else ''}{action}: {contract_desc}\n"
                f"Qty: {qty} {qty_label} @ ${price:.2f}\n"
                f"Total: ${total_cost:,.2f}\n"
                f"{detail_text}"
                f"Time: {datetime.now(ET).strftime('%H:%M:%S ET')}\n"
                f"Order ID: {perm_id}"
            )

            # Use unique alert_type per order to avoid rate limiting different fills
            await self.send_message(msg, f"fill_{perm_id}")

        except Exception as e:
            logger.error(f"Error formatting fill alert: {e}")
            msg = (
                f"<b>Trade Fill</b>\n"
                f"\n"
                f"Time: {datetime.now(ET).strftime('%H:%M:%S ET')}\n"
                f"(Details unavailable — check logs)"
            )
            await self.send_message(msg, "fill_error")

    async def _on_order_placed(self, data: Any):
        """Alert when a new order is submitted."""
        if not isinstance(data, dict):
            return

        ticker = data.get("ticker", "?")
        direction = data.get("direction") or data.get("side") or "?"
        contracts = data.get("contracts", "?")
        order_type = data.get("order_type", "?")
        limit_price = data.get("limit_price")
        qty_label = "share(s)" if data.get("asset_class") == "stock" else "contract(s)"

        price_str = f" @ ${limit_price:.2f}" if limit_price else ""

        msg = (
            f"<b>Order Placed</b>\n"
            f"\n"
            f"{direction.upper()} {ticker}\n"
            f"Qty: {contracts} {qty_label}{price_str}\n"
            f"Type: {order_type}\n"
            f"Time: {datetime.now(ET).strftime('%H:%M:%S ET')}"
        )
        await self.send_message(msg, f"order_{data.get('order_id', 'new')}")

    async def _on_order_cancelled(self, data: Any):
        """Alert when an order is cancelled."""
        if not isinstance(data, dict):
            return

        ticker = data.get("ticker", "?")
        reason = data.get("reason", "manual/timeout")

        msg = (
            f"<b>Order Cancelled</b>\n"
            f"\n"
            f"Ticker: {ticker}\n"
            f"Reason: {reason}\n"
            f"Time: {datetime.now(ET).strftime('%H:%M:%S ET')}"
        )
        await self.send_message(msg, f"cancel_{data.get('order_id', 'unknown')}")

    # ── Health check loop ─────────────────────────────────────────

    async def _health_check_loop(self):
        """
        Periodic health check during market hours.
        Detects silent failures like data gaps and DB issues.
        """
        logger.info("Health check loop started")

        while self._running:
            try:
                await asyncio.sleep(HEALTH_CHECK_INTERVAL)

                if not self._running:
                    break

                # Only check during market hours
                if not market_clock.is_market_open():
                    continue

                # DB health is always relevant.
                health = await monitoring_queries.get_system_health()
                await monitoring_state.write_heartbeat(
                    "running" if health.get("db_ok", False) else "degraded",
                    details={
                        "market_open": market_clock.is_market_open(),
                        "tradeable": market_clock.is_tradeable(),
                        "recent_errors_1h": health.get("recent_errors_1h", 0),
                    },
                )
                if not health.get("db_ok", False):
                    await monitoring_state.record_event(
                        "ERROR",
                        "DB_UNREACHABLE",
                        "Database health check failed",
                        payload={"health": health},
                    )
                    msg = (
                        f"<b>Database Unreachable</b>\n"
                        f"\n"
                        f"Time: {datetime.now(ET).strftime('%H:%M:%S ET')}\n"
                        f"\n"
                        f"<b>Action needed:</b>\n"
                        f"1. Check Docker: <code>docker-compose ps</code>\n"
                        f"2. Restart if needed: <code>docker-compose restart db</code>"
                    )
                    await self.send_message(msg, "db_down")
                    continue

                # Alpaca-managed workflows rely on live snapshots and
                # account/position polling, not continuous bar persistence.
                # A bars-table gap is therefore expected and should not alert.
                if settings.broker == "alpaca":
                    logger.debug("Skipping bar-gap alert for Alpaca workflow")
                    continue

                # Check for data gaps only in workflows that should be writing bars.
                bars_recent = await monitoring_queries.get_bars_count_since(DATA_GAP_THRESHOLD_MIN)

                if bars_recent == 0:
                    msg = (
                        f"<b>Data Gap Detected</b>\n"
                        f"\n"
                        f"No bars collected in the last {DATA_GAP_THRESHOLD_MIN} minutes.\n"
                        f"Time: {datetime.now(ET).strftime('%H:%M:%S ET')}\n"
                        f"\n"
                        f"<b>Possible causes:</b>\n"
                        f"1. IBKR data subscription issue\n"
                        f"2. Market data pipeline stalled\n"
                        f"3. Database write failure\n"
                        f"\n"
                        f"<b>Action needed:</b> Check bot logs and IBKR TWS."
                    )
                    await self.send_message(msg, "data_gap")

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Health check error: {e}", exc_info=True)
                await asyncio.sleep(60)  # Back off on error

        logger.info("Health check loop stopped")

    async def _position_heartbeat_loop(self):
        """Send a periodic in-session status heartbeat with positions and P&L."""
        logger.info("Position heartbeat loop started")

        while self._running:
            try:
                await asyncio.sleep(POSITION_HEARTBEAT_INTERVAL)

                if not self._running:
                    break

                if not market_clock.is_market_open():
                    continue

                snapshot = await monitoring_state.build_operator_snapshot(include_positions=True)
                summary = format_operator_snapshot(snapshot)
                if not summary:
                    continue

                now_et = datetime.now(ET)
                msg = render_position_heartbeat(snapshot, now_et)
                await self.send_message(msg[:4000], "position_heartbeat")

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Position heartbeat error: {e}", exc_info=True)
                await asyncio.sleep(60)

        logger.info("Position heartbeat loop stopped")

    def _parse_uw_timestamp(self, value: Any) -> datetime | None:
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=ET)

    def _coerce_uw_bool(self, value: Any) -> bool | None:
        if isinstance(value, bool):
            return value
        if value is None:
            return None
        normalized = str(value).strip().lower()
        if normalized in {"true", "1", "yes", "y"}:
            return True
        if normalized in {"false", "0", "no", "n"}:
            return False
        return None

    def _resolve_uw_opening_signal(self, row: dict[str, Any]) -> bool:
        explicit = self._coerce_uw_bool(row.get("all_opening_trades"))
        if explicit is not None:
            return explicit
        native_votes = [
            vote
            for vote in (
                self._coerce_uw_bool(row.get("vol_greater_oi")),
                self._coerce_uw_bool(row.get("size_greater_oi")),
            )
            if vote is not None
        ]
        if native_votes:
            return any(native_votes)
        volume_oi_ratio = float(row.get("volume_oi_ratio") or 0.0)
        if volume_oi_ratio > 0.0:
            return volume_oi_ratio > 1.2
        volume = float(row.get("volume") or 0.0)
        open_interest = float(row.get("open_interest") or 0.0)
        if volume <= 0.0 or open_interest <= 0.0:
            return False
        return volume > open_interest * 1.2

    def _resolve_uw_direction_hint(self, row: dict[str, Any], side: str) -> str:
        option_type = str(row.get("type") or "").strip().lower()
        if option_type == "call":
            if side == "ask":
                return "bullish"
            if side == "bid":
                return "bearish"
        elif option_type == "put":
            if side == "ask":
                return "bearish"
            if side == "bid":
                return "bullish"
        return "mixed"

    def _resolve_uw_conviction_label(
        self,
        *,
        premium: float,
        side: str,
        volume_oi_ratio: float,
        opening_signal: bool,
        is_multileg: bool,
    ) -> str:
        score = 0
        if premium >= max(
            float(settings.whale_engine.hourly_telegram_min_total_premium) * 2.0, 20_000_000.0
        ):
            score += 2
        else:
            score += 1
        if side == "ask":
            score += 2
        elif side == "mid":
            score += 1
        if opening_signal:
            score += 2
        if volume_oi_ratio >= 2.0:
            score += 2
        elif volume_oi_ratio >= 1.2:
            score += 1
        if is_multileg:
            score -= 3
        if score >= 6:
            return "high"
        if score >= 3:
            return "medium"
        return "low"

    def _format_uw_trader_read(
        self,
        *,
        direction: str,
        side: str,
        opening_signal: bool,
        volume_oi_ratio: float,
        is_multileg: bool,
    ) -> tuple[str, str]:
        if direction == "bullish":
            setup = "Bullish flow supports upside continuation only if spot confirms."
        elif direction == "bearish":
            setup = "Bearish flow supports downside continuation only if spot confirms."
        else:
            setup = "Mixed flow; treat as context, not a clean directional read."

        cautions: list[str] = []
        if not opening_signal:
            cautions.append("flow may be closing or hedge-related")
        if side == "mid":
            cautions.append("mid execution lowers directional confidence")
        elif side == "bid":
            cautions.append("bid-side execution often signals less aggressive intent")
        if volume_oi_ratio <= 1.2:
            cautions.append("volume not clearly above OI")
        if is_multileg:
            cautions.append("multi-leg structure can mask the true thesis")

        caution_text = (
            "; ".join(cautions) if cautions else "wait for price confirmation before acting"
        )
        return setup, caution_text

    def _format_uw_hourly_digest_message(
        self,
        *,
        contexts: list[dict[str, Any]],
        window_start: datetime,
        window_end: datetime,
    ) -> str:
        window_start_et = window_start.astimezone(ET)
        window_end_et = window_end.astimezone(ET)
        market_label = "OPEN" if market_clock.is_market_open() else "CLOSED"
        render_mode = "live_window" if market_label == "OPEN" else "recap"
        lines = [
            "<b>UW Hourly Flow Digest</b>",
            "",
            f"Report Window: <code>{window_start_et.strftime('%H:%M')}–{window_end_et.strftime('%H:%M ET')}</code>",
            f"Render Time: <code>{window_end_et.strftime('%H:%M ET')}</code> | Market: <code>{market_label}</code> | Mode: <code>{render_mode}</code>",
            (
                f"Filter: <code>premium >= "
                f"${settings.whale_engine.hourly_telegram_min_total_premium:,.0f}</code>"
            ),
            "",
        ]
        if market_label == "CLOSED":
            lines.append(
                "Note: market is closed; this is a recap and may include earlier regular-session prints."
            )
            lines.append("")
        for context in contexts:
            ticker = str(context.get("symbol") or "?")
            option_type = str(context.get("top_contract_type") or "?").upper()
            strike = str(context.get("top_contract_strike") or "?")
            expiry = str(context.get("top_contract_expiry") or "?")
            premium = float(context.get("premium_total") or 0.0)
            trade_time = self._parse_uw_timestamp(context.get("trade_time_et"))
            trade_label = (
                trade_time.astimezone(ET).strftime("%H:%M ET") if trade_time else "unknown"
            )
            age = context.get("age_minutes_at_render")
            age_label = f"{int(round(float(age)))}m" if age is not None else "unknown"
            reasons = ", ".join((context.get("reasons") or [])[:3]) or "context only"
            caution_text = (
                "; ".join((context.get("caution_flags") or [])[:4]) or "wait for price confirmation"
            )
            lines.extend(
                [
                    f"<b>{ticker}</b> <code>{option_type}</code> <code>{expiry}</code> <code>{strike}</code>",
                    (
                        f"Trade: <code>{trade_label}</code> | Age: <code>{age_label}</code> | "
                        f"Session: <code>{context.get('session_label', 'unknown')}</code>"
                    ),
                    (
                        f"Bias: <code>{context.get('bullish_bearish_bias', 'mixed')}</code> | "
                        f"Confidence: <code>{context.get('directional_confidence', 'context_only')}</code> | "
                        f"Usage: <code>{context.get('usage_mode', 'display_only')}</code>"
                    ),
                    (
                        f"Execution: <code>{context.get('execution_quality', 'mixed')}</code> | "
                        f"Opening: <code>{context.get('opening_confidence', 'unclear')}</code> | "
                        f"Vol/OI: <code>{context.get('vol_oi_quality_label', 'unknown')}</code>"
                    ),
                    (
                        f"Premium: <code>${premium:,.0f}</code> | Structure: <code>{context.get('structure_confidence', 'unknown')}</code> | "
                        f"In Window: <code>{'yes' if context.get('in_claimed_window') is True else 'no' if context.get('in_claimed_window') is False else '?'}</code>"
                    ),
                    f"Reason: {reasons}",
                    f"Caution: {caution_text}",
                    "",
                ]
            )
        return "\n".join(lines).rstrip()

    async def _send_uw_hourly_flow_digest(self) -> bool:
        if (
            not self._enabled
            or not settings.whale_engine.hourly_telegram_alerts_enabled
            or not settings.unusual_whales.enabled
            or not settings.unusual_whales.api_key
        ):
            return False

        now_utc = datetime.now(ZoneInfo("UTC"))
        interval_seconds = int(settings.whale_engine.hourly_telegram_interval_sec)
        window_start = self._last_uw_hourly_report_at or (
            now_utc - timedelta(seconds=interval_seconds)
        )
        newer_than = window_start.isoformat().replace("+00:00", "Z")
        older_than = now_utc.isoformat().replace("+00:00", "Z")
        rows = await unusual_whales.get_flow_alerts(
            None,
            limit=max(10, int(settings.whale_engine.hourly_telegram_max_alerts) * 5),
            min_premium=float(settings.whale_engine.hourly_telegram_min_total_premium),
            newer_than=newer_than,
            older_than=older_than,
        )
        self._last_uw_hourly_report_at = now_utc
        if not isinstance(rows, list) or not rows:
            return False

        min_premium = float(settings.whale_engine.hourly_telegram_min_total_premium)
        max_age_minutes = float(settings.whale_engine.alert_max_age_minutes or 0.0)
        rows, _stats = filter_latest_relevant_uw_rows(
            rows,
            render_time=now_utc,
            max_age_minutes=max_age_minutes,
            require_in_window=True,
            report_window_start=window_start,
            report_window_end=now_utc,
        )
        qualifying: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            row_id = str(row.get("id") or "")
            if row_id and row_id in seen_ids:
                continue
            premium = float(row.get("total_premium") or 0.0)
            if premium < min_premium:
                continue
            if row_id:
                seen_ids.add(row_id)
            qualifying.append(row)
        if not qualifying:
            return False

        index_records = [
            build_index_flow_record(row)
            for row in qualifying
            if extract_ticker(row) in index_flow_artifact_symbols(settings.index_reaction)
        ]
        if index_records:
            persist_index_flow_records(index_records, config=settings.index_reaction, now=now_utc)

        contexts = group_related_uw_flows(
            qualifying,
            render_time=now_utc,
            report_window_start=window_start,
            report_window_end=now_utc,
        )
        if not contexts:
            return False
        limited = contexts[: int(settings.whale_engine.hourly_telegram_max_alerts)]
        msg = self._format_uw_hourly_digest_message(
            contexts=limited,
            window_start=window_start,
            window_end=now_utc,
        )
        alert_bucket = now_utc.astimezone(ET).strftime("%Y%m%d%H")
        return await self.send_message(msg[:4000], f"uw_hourly_flow_{alert_bucket}")

    async def _uw_hourly_flow_digest_loop(self):
        logger.info("UW hourly flow digest loop started")

        interval_seconds = int(settings.whale_engine.hourly_telegram_interval_sec)
        while self._running:
            try:
                await asyncio.sleep(interval_seconds)

                if not self._running:
                    break

                await self._send_uw_hourly_flow_digest()

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"UW hourly flow digest error: {e}", exc_info=True)
                await asyncio.sleep(60)

        logger.info("UW hourly flow digest loop stopped")

    # ── EOD summary loop ──────────────────────────────────────────

    async def _eod_summary_loop(self):
        """
        Sends a daily summary at 4:05 PM ET (5 min after market close).
        """
        logger.info("EOD summary loop started")

        while self._running:
            try:
                now_et = datetime.now(ET)

                # Calculate seconds until next EOD summary time
                target = now_et.replace(
                    hour=EOD_SUMMARY_TIME.hour,
                    minute=EOD_SUMMARY_TIME.minute,
                    second=0,
                    microsecond=0,
                )
                if now_et >= target:
                    # Already past today's target, schedule for tomorrow
                    target += timedelta(days=1)

                wait_seconds = (target - now_et).total_seconds()
                logger.debug(f"EOD summary scheduled in {wait_seconds / 3600:.1f} hours")

                await asyncio.sleep(wait_seconds)

                if not self._running:
                    break

                # Only send on trading days
                if not market_clock.is_trading_day():
                    continue

                # Fetch and send the summary
                await self._send_eod_summary()

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"EOD summary error: {e}", exc_info=True)
                await asyncio.sleep(3600)  # Retry in 1 hour

        logger.info("EOD summary loop stopped")

    async def _send_eod_summary(self):
        """Build and send the end-of-day P&L sheet + summary."""
        summary = await monitoring_queries.get_daily_summary()
        latest_cycle = summary.get("latest_cycle")

        if "error" in summary:
            msg = (
                f"<b>EOD Summary — Error</b>\n"
                f"\n"
                f"Failed to fetch daily summary: {summary['error']}\n"
                f"Check database and bot logs."
            )
            await self.send_message(msg, "eod_summary")
            return

        now_et = datetime.now(ET)
        realized = summary.get("realized_pnl", 0) or 0
        unrealized = summary.get("unrealized_pnl", 0) or 0
        total_pnl = realized + unrealized

        # Tomorrow info
        tomorrow = market_clock.next_trading_day()
        tomorrow_str = tomorrow.strftime("%A %Y-%m-%d")

        # ── Part 1: P&L Overview ──
        pnl_icon = "+" if total_pnl >= 0 else ""
        realized_icon = "+" if realized >= 0 else ""
        unrealized_icon = "+" if unrealized >= 0 else ""

        msg = (
            f"<b>End-of-Day P&L Report</b>\n"
            f"{now_et.strftime('%A %Y-%m-%d')}\n"
            f"\n"
            f"<b>P&L Summary:</b>\n"
            f"  Realized:   {realized_icon}${realized:,.2f}\n"
            f"  Unrealized: {unrealized_icon}${unrealized:,.2f}\n"
            f"  <b>Total:     {pnl_icon}${total_pnl:,.2f}</b>\n"
        )
        if summary.get("unrealized_pnl_source") == "broker_position_snapshots":
            msg += "  Source: broker-truth (fresh)\n"
        else:
            status = summary.get("broker_truth_status", "unknown")
            msg += f"  Source: daily_state fallback ({status})\n"

        # ── Part 2: Trade-by-Trade Breakdown ──
        trades = await monitoring_queries.get_todays_trades()

        if trades:
            winners = [t for t in trades if (t["pnl"] or 0) > 0]
            losers = [t for t in trades if (t["pnl"] or 0) < 0]
            open_trades = [t for t in trades if t["status"] == "open"]
            closed_trades = [t for t in trades if t["status"] == "closed"]

            msg += (
                f"\n<b>Trades ({len(trades)}):</b>\n"
                f"  Closed: {len(closed_trades)} "
                f"(W: {len(winners)} / L: {len(losers)})\n"
                f"  Open:   {len(open_trades)}\n"
            )

            # Win rate
            if closed_trades:
                win_rate = len(winners) / len(closed_trades) * 100
                msg += f"  Win rate: {win_rate:.0f}%\n"

                # Avg win / avg loss
                if winners:
                    avg_win = sum(t["pnl"] for t in winners) / len(winners)
                    msg += f"  Avg win:  +${avg_win:,.2f}\n"
                if losers:
                    avg_loss = sum(t["pnl"] for t in losers) / len(losers)
                    msg += f"  Avg loss: ${avg_loss:,.2f}\n"

                # Largest win/loss
                best = max(closed_trades, key=lambda t: t["pnl"] or 0)
                worst = min(closed_trades, key=lambda t: t["pnl"] or 0)
                if (best["pnl"] or 0) > 0:
                    msg += f"  Best:  {best['ticker']} +${best['pnl']:,.2f}\n"
                if (worst["pnl"] or 0) < 0:
                    msg += f"  Worst: {worst['ticker']} ${worst['pnl']:,.2f}\n"

            # Individual trade lines
            msg += "\n<b>Trade Details:</b>\n"
            for t in trades:
                pnl = t["pnl"]
                status = t["status"]
                direction = t["direction"].upper()[:1]  # L or S

                if status == "closed" and pnl is not None:
                    pnl_str = f"+${pnl:,.2f}" if pnl >= 0 else f"${pnl:,.2f}"
                    icon = "+" if pnl >= 0 else "-"
                else:
                    pnl_str = "OPEN"
                    icon = "~"

                opt = f" {t['option_type'].upper()[:1]}" if t["option_type"] else ""
                strike = f"${t['strike']:.0f}" if t["strike"] else ""
                entry = f"${t['entry_price']:.2f}" if t["entry_price"] else "?"

                msg += (
                    f"  {icon} {t['ticker']}{opt} {strike} "
                    f"{direction} {t['contracts']}x@{entry} "
                    f"→ {pnl_str}\n"
                )

        else:
            msg += "\n<i>No trades today (Phase 1: data collection)</i>\n"

        # ── Part 3: Open Positions ──
        open_positions = await monitoring_queries.get_open_positions()
        if open_positions:
            msg += "\n" + render_open_positions_block(open_positions) + "\n"

        # ── Part 4: Data Collection Stats ──
        msg += (
            f"\n<b>Data Collection:</b>\n"
            f"  Bars: {summary['bars_today']:,}\n"
            f"  Snapshots: {summary['snaps_today']:,}\n"
            f"  Features: {summary['features_today']:,}\n"
            f"  Tickers: {summary['tickers_today']}\n"
        )

        # ── Part 5: Risk Flags ──
        flags = []
        if summary.get("protect_mode"):
            flags.append("Protect mode ACTIVE")
        if summary.get("swing_only"):
            flags.append("Swing-only mode ACTIVE")
        if summary.get("risk_events"):
            flags.append(f"{len(summary['risk_events'])} risk event(s)")
        if summary.get("error_count", 0) > 0:
            flags.append(f"{summary['error_count']} error(s)")

        if flags:
            msg += f"\n<b>Flags:</b> {' | '.join(flags)}\n"

        msg += f"\n<b>Next trading day:</b> {tomorrow_str}"
        if latest_cycle:
            metadata = latest_cycle.get("metadata")
            cycle_meta = metadata if isinstance(metadata, dict) else {}
            approval_mode = str(cycle_meta.get("approval_mode", "ai") or "ai")
            approval_label = (
                "Mechanical preflight" if approval_mode == "mechanical_options" else "AI"
            )
            source_counts = cycle_meta.get("source_bucket_counts") or {}
            source_line = ""
            if source_counts:
                source_line = (
                    "  Sources "
                    + " | ".join(f"{label} {count}" for label, count in source_counts.items())
                    + "\n"
                )
            ai_queue_line = (
                f"{approval_label} queue {cycle_meta.get('ai_queue_count', 0)}/"
                f"{cycle_meta.get('ai_queue_cap', 0)} | "
            )
            if cycle_meta.get("ai_deferred_count", 0):
                ai_queue_line += f"Deferred {cycle_meta.get('ai_deferred_count', 0)} | "
            msg += (
                f"\n<b>Latest Cycle:</b>\n"
                f"  Scanner {latest_cycle.get('scanner_count', 0)} | "
                f"Merged {cycle_meta.get('merged_count', 0)} | "
                f"Priced {latest_cycle.get('priced_count', 0)}\n"
                f"{source_line}"
                f"  Ready {cycle_meta.get('ready_count', 0)} | "
                f"Warming {cycle_meta.get('warming_count', 0)} | "
                f"Unavailable {cycle_meta.get('unavailable_count', 0)}\n"
                f"  Minervini {latest_cycle.get('minervini_pass_count', 0)} | "
                f"{ai_queue_line}"
                f"Enriched {cycle_meta.get('enriched_count', 0)} | "
                f"Built {cycle_meta.get('signals_built_count', 0)} | "
                f"Gate {latest_cycle.get('gate_pass_count', 0)} | "
                f"{approval_label} approved {latest_cycle.get('ai_approved_count', 0)} | "
                f"Executed {latest_cycle.get('trades_executed_count', 0)}\n"
                f"  Duration {cycle_meta.get('scan_duration_ms', 0)} ms\n"
            )

        # ── Part 6: Action Items ──
        actions = []
        if summary.get("bars_today", 0) == 0:
            actions.append("No bars — check IBKR subscription")
        if summary.get("error_count", 0) > 10:
            actions.append("High error count — review logs")
        if summary.get("risk_events"):
            actions.append("Risk events — run eod_report.py for details")

        if actions:
            msg += "\n\n<b>Action needed:</b>\n"
            for a in actions:
                msg += f"  - {a}\n"

        # Send — Telegram has a 4096 char limit, split if needed
        if len(msg) > 4000:
            # Send P&L summary first, then trade details
            split_idx = msg.find("<b>Trade Details:</b>")
            if split_idx > 0:
                await self.send_message(msg[:split_idx], "eod_summary_1")
                await self.send_message(msg[split_idx:], "eod_summary_2")
            else:
                await self.send_message(msg[:4000], "eod_summary_1")
                await self.send_message(msg[4000:], "eod_summary_2")
        else:
            await self.send_message(msg, "eod_summary")


# ── Singleton ─────────────────────────────────────────────────
telegram_alerter = TelegramAlerter()
