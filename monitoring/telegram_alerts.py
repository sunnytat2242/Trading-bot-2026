"""
Telegram alert engine — autonomous monitoring agent.

Sends Telegram messages when human intervention is needed:
    - IBKR connection lost / restored
    - Kill switch triggered
    - PDT limit reached
    - Regime changed
    - Data gap detected (no bars for 15+ min during market hours)
    - Daily EOD summary at market close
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
import logging
from datetime import datetime, time, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

import telegram

from config.settings import settings
from core.events import event_bus, EventType
from core.clock import market_clock
from monitoring.db_queries import monitoring_queries

logger = logging.getLogger(__name__)

ET = ZoneInfo("US/Eastern")

# Rate limit: suppress duplicate alerts of the same type within this window
RATE_LIMIT_SECONDS = 60

# Health check interval during market hours (seconds)
HEALTH_CHECK_INTERVAL = 300  # 5 minutes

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
        self._bot: Optional[telegram.Bot] = None
        self._chat_id: str = ""
        self._enabled: bool = False
        self._health_task: Optional[asyncio.Task] = None
        self._eod_task: Optional[asyncio.Task] = None
        self._last_alert_times: dict[str, datetime] = {}
        self._running: bool = False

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

            # Start background loops
            self._health_task = asyncio.create_task(self._health_check_loop())
            self._eod_task = asyncio.create_task(self._eod_summary_loop())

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

        if self._eod_task and not self._eod_task.done():
            self._eod_task.cancel()
            try:
                await self._eod_task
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
                text=text,
                parse_mode="HTML",
            )
            self._last_alert_times[alert_type] = now
            logger.info(f"Telegram alert sent: {alert_type}")
            return True
        except Exception as e:
            logger.error(f"Failed to send Telegram message: {e}")
            return False

    async def send_startup_message(self):
        """Send bot startup notification."""
        now_et = datetime.now(ET)
        market_status = (
            "Market OPEN" if market_clock.is_market_open()
            else "Pre-market" if market_clock.is_pre_market()
            else "Market CLOSED"
        )
        next_open = market_clock.next_market_open()

        msg = (
            f"<b>Trading Bot Started</b>\n"
            f"\n"
            f"Mode: {settings.mode}\n"
            f"Time: {now_et.strftime('%Y-%m-%d %H:%M ET')}\n"
            f"Market: {market_status}\n"
        )
        if not market_clock.is_market_open():
            msg += f"Next open: {next_open.strftime('%A %H:%M ET')}\n"

        msg += f"\nAll systems initialized."
        await self.send_message(msg, "startup")

    async def send_shutdown_message(self):
        """Send bot shutdown notification."""
        now_et = datetime.now(ET)
        msg = (
            f"<b>Trading Bot Shutting Down</b>\n"
            f"\n"
            f"Time: {now_et.strftime('%Y-%m-%d %H:%M ET')}\n"
            f"\n"
            f"<b>Action needed:</b> Restart the bot before next market open."
        )
        await self.send_message(msg, "shutdown")

    # ── Event handlers ────────────────────────────────────────────

    async def _on_connection_lost(self, data: Any):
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
        msg = (
            f"<b>IBKR Connection Restored</b>\n"
            f"\n"
            f"Time: {datetime.now(ET).strftime('%H:%M:%S ET')}\n"
            f"No action needed."
        )
        await self.send_message(msg, "connection_restored")

    async def _on_kill_switch(self, data: Any):
        reason = data.get("reason", "unknown") if isinstance(data, dict) else str(data or "unknown")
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
        msg = (
            f"<b>Drawdown Alert</b>\n"
            f"\n"
            f"Level: {level}\n"
            f"Time: {datetime.now(ET).strftime('%H:%M:%S ET')}\n"
            f"\n"
            f"<b>Action needed:</b> Review position sizing and risk limits."
        )
        await self.send_message(msg, "drawdown")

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

                # Check for data gaps
                bars_recent = await monitoring_queries.get_bars_count_since(
                    DATA_GAP_THRESHOLD_MIN
                )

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

                elif bars_recent == -1:
                    # Query itself failed — DB might be down
                    health = await monitoring_queries.get_system_health()
                    if not health.get("db_ok", False):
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

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Health check error: {e}", exc_info=True)
                await asyncio.sleep(60)  # Back off on error

        logger.info("Health check loop stopped")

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
        """Build and send the end-of-day summary message."""
        summary = await monitoring_queries.get_daily_summary()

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
        total_pnl = (summary.get("realized_pnl", 0) or 0) + (summary.get("unrealized_pnl", 0) or 0)
        pnl_emoji = "+" if total_pnl >= 0 else ""

        # Tomorrow info
        tomorrow = market_clock.next_trading_day()
        tomorrow_str = tomorrow.strftime("%A %Y-%m-%d")

        msg = (
            f"<b>End-of-Day Summary</b>\n"
            f"{now_et.strftime('%A %Y-%m-%d')}\n"
            f"\n"
            f"<b>Data Collection:</b>\n"
            f"  Bars: {summary['bars_today']:,}\n"
            f"  Option snapshots: {summary['snaps_today']:,}\n"
            f"  Features: {summary['features_today']:,}\n"
            f"  Tickers tracked: {summary['tickers_today']}\n"
            f"\n"
            f"<b>Trading:</b>\n"
            f"  Trades today: {summary['trade_count']}\n"
            f"  P&L: {pnl_emoji}${total_pnl:,.2f}\n"
        )

        # Risk flags
        flags = []
        if summary.get("protect_mode"):
            flags.append("Protect mode ACTIVE")
        if summary.get("swing_only"):
            flags.append("Swing-only mode ACTIVE")
        if summary.get("risk_events"):
            flags.append(f"{len(summary['risk_events'])} risk event(s)")
        if summary.get("error_count", 0) > 0:
            flags.append(f"{summary['error_count']} error(s) logged")

        if flags:
            msg += f"\n<b>Flags:</b>\n"
            for f in flags:
                msg += f"  - {f}\n"

        msg += f"\n<b>Next trading day:</b> {tomorrow_str}\n"

        # Action items
        actions = []
        if summary.get("bars_today", 0) == 0:
            actions.append("No bars collected — check IBKR data subscription")
        if summary.get("error_count", 0) > 10:
            actions.append("High error count — review logs")
        if summary.get("risk_events"):
            actions.append("Risk events occurred — review details in EOD report")

        if actions:
            msg += f"\n<b>Action needed:</b>\n"
            for a in actions:
                msg += f"  - {a}\n"
        else:
            msg += f"\nNo issues detected."

        await self.send_message(msg, "eod_summary")


# ── Singleton ─────────────────────────────────────────────────
telegram_alerter = TelegramAlerter()
