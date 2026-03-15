"""
Main entry point — paper trading mode.

Usage:
    python scripts/run_paper.py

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
import signal
import sys
from pathlib import Path

# Apply nest_asyncio to allow nested event loops (required for ib_insync)
import nest_asyncio
nest_asyncio.apply()

# Add project root to path
sys.path.insert(0, str(Path(__file__).parent.parent))

from config.settings import settings
from core.events import event_bus, EventType
from core.clock import market_clock
from db.connection import db
from data.ibkr_connector import ibkr
from data.corporate_actions import corp_action_pipeline
from data.market_data import market_data_pipeline
from risk.pdt_counter import pdt_counter
from risk.kill_switch import kill_switch
from monitoring.telegram_alerts import telegram_alerter

logger = logging.getLogger(__name__)


async def startup() -> bool:
    """Initialize all systems. Returns False if any critical step fails."""

    logger.info(f"Starting trading bot (mode={settings.mode})")
    logger.info(f"Market open: {market_clock.is_market_open()}")

    # 1. Database
    await db.init()
    if not await db.health_check():
        logger.critical("Database health check failed")
        return False
    logger.info("Database connected")

    # 2. Load persisted state
    await pdt_counter.load_state()
    logger.info(
        f"PDT state: {pdt_counter.day_trade_count} day trades, "
        f"swing_only={pdt_counter.swing_only_mode}"
    )

    # 3. Connect to IBKR
    connected = await ibkr.connect()
    if not connected:
        logger.critical("Failed to connect to IBKR")
        return False

    account = await ibkr.get_account_summary()
    logger.info(f"IBKR connected — account: {account}")

    # 4. Wire up event bus
    event_bus.subscribe(EventType.FILL_RECEIVED, pdt_counter.on_fill)
    event_bus.subscribe(EventType.FILL_RECEIVED, kill_switch.on_fill)
    event_bus.subscribe(EventType.POSITION_UPDATED, kill_switch.on_position_update)
    logger.info("Event bus wired")

    # 5. Start corporate action pipeline
    await corp_action_pipeline.start()

    # 6. Start kill switch fallback polling
    await kill_switch.start_fallback_polling()

    # 7. Start Telegram monitoring agent
    tg_started = await telegram_alerter.start()
    if tg_started:
        await telegram_alerter.send_startup_message()
        logger.info("Telegram alerter started — monitoring active")
    else:
        logger.info("Telegram alerter not started (disabled or missing credentials)")

    logger.info("All systems initialized")
    return True


async def main_loop():
    """
    Main trading loop — runs during market hours.

    Phase 1: Only runs data collection (scan, store, features).
    Phase 2+: Adds signal generation and order execution.
    """
    # Get watchlist
    rows = await db.fetch(
        "SELECT ticker FROM instruments WHERE in_watchlist = true ORDER BY ticker"
    )
    watchlist = [r["ticker"] for r in rows]
    logger.info(f"Watchlist: {len(watchlist)} tickers")

    while True:
        try:
            if market_clock.is_market_open():
                if market_clock.is_tradeable():
                    # Run scan cycle
                    logger.info("Running scan cycle...")
                    candidates = await market_data_pipeline.run_scan_cycle(watchlist)
                    logger.info(f"Scan complete: {len(candidates)} qualified options")

                    # TODO Phase 2: Generate features for candidates
                    # TODO Phase 2: Run ML model for signals
                    # TODO Phase 3: Execute trades

                elif market_clock.is_first_n_minutes():
                    logger.debug("In first 30 min — no trades (Rule 7)")
                elif market_clock.is_last_n_minutes():
                    logger.debug("In last 15 min — no trades (Rule 7)")

                # Sleep until next scan cycle
                await asyncio.sleep(settings.regime.update_interval_min * 60)

            elif market_clock.is_pre_market():
                logger.info("Pre-market — running initial scan")
                # Pre-market scan (snapshot only, no trading)
                await market_data_pipeline.stage1_snapshot_scan(watchlist)
                await asyncio.sleep(300)  # re-scan every 5 min pre-market

            else:
                # Market closed — sleep until next check
                next_open = market_clock.next_market_open()
                logger.info(f"Market closed. Next open: {next_open}")
                await asyncio.sleep(60)

        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Main loop error: {e}", exc_info=True)
            await asyncio.sleep(30)


async def shutdown():
    """Clean shutdown of all systems."""
    logger.info("Shutting down...")
    # Send shutdown alert before disconnecting
    try:
        await telegram_alerter.send_shutdown_message()
    except Exception as e:
        logger.warning(f"Failed to send shutdown alert: {e}")
    await telegram_alerter.stop()
    await market_data_pipeline.cancel_all_persistent()
    await corp_action_pipeline.stop()
    await ibkr.disconnect()
    await db.close()
    logger.info("Shutdown complete")


async def run():
    """Full lifecycle: startup → main loop → shutdown."""
    if not await startup():
        logger.critical("Startup failed — exiting")
        return

    # Handle SIGINT/SIGTERM gracefully
    loop = asyncio.get_event_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, lambda: asyncio.ensure_future(shutdown()))

    try:
        await main_loop()
    except KeyboardInterrupt:
        pass
    finally:
        await shutdown()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler("trading_bot.log"),
        ],
    )
    asyncio.run(run())
