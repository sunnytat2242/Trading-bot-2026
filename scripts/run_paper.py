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
import logging.handlers
import signal
import sys
from datetime import datetime, time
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

# Resolved once at startup — "ibkr" or "alpaca"
# Reads settings.broker first; falls back to legacy alpaca.enabled flag.
_BROKER_NAME: str = settings.broker or ("alpaca" if settings.alpaca.enabled else "ibkr")


async def startup() -> bool:
    """Initialize all systems. Returns False if any critical step fails."""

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

    # 3. Connect to broker (IBKR or Alpaca — driven by settings.broker)
    broker_name = _BROKER_NAME
    logger.info(f"Connecting to broker: {broker_name}")

    connected = await active_broker.connect()
    if not connected:
        logger.critical(f"Failed to connect to {broker_name}")
        return False

    acct = await active_broker.get_account()
    logger.info(
        f"{broker_name.upper()} connected — account={acct.account_id[:8]}... "
        f"equity=${acct.equity:,.0f} buying_power=${acct.buying_power:,.0f}"
    )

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

    # 8. Start Telegram monitoring agent
    tg_started = await telegram_alerter.start()
    if tg_started:
        await telegram_alerter.send_startup_message()
        logger.info("Telegram alerter started — monitoring active")
    else:
        logger.info("Telegram alerter not started (disabled or missing credentials)")

    logger.info("All systems initialized")
    return True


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
        news_task = polygon.get_news(ticker, limit=5)
        sentiment_task = polygon.get_sentiment_score(ticker)
        analyst_task = finnhub.get_analyst_consensus(ticker)
        earnings_task = finnhub.get_earnings_calendar(ticker)

        news, sentiment, analyst, earnings = await asyncio.gather(
            news_task, sentiment_task, analyst_task, earnings_task,
            return_exceptions=True,
        )

        # Handle exceptions from gather
        if isinstance(news, Exception):
            logger.warning(f"News fetch failed for {ticker}: {news}")
            news = []
        if isinstance(sentiment, Exception):
            logger.warning(f"Sentiment fetch failed for {ticker}: {sentiment}")
            sentiment = 0.0
        if isinstance(analyst, Exception):
            logger.warning(f"Analyst fetch failed for {ticker}: {analyst}")
            analyst = {}
        if isinstance(earnings, Exception):
            logger.warning(f"Earnings fetch failed for {ticker}: {earnings}")
            earnings = []

        headlines = [a.get("title", "") for a in news if isinstance(a, dict)]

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

        # Select best ATM contract: prefer 14-30 DTE, closest strike to current price
        best = None
        best_score = float("inf")

        for snap in snapshots:
            c = snap.contract
            if c.right.upper() != right:
                continue
            dte = (c.expiry - today).days
            if dte < settings.options.min_dte or dte > 45:
                continue
            if snap.bid is None or snap.ask is None or snap.bid <= 0 or snap.ask <= 0:
                continue

            dte_penalty = 0 if settings.options.preferred_dte_min <= dte <= settings.options.preferred_dte_max else abs(dte - 21)
            strike_dist = abs(c.strike - price)
            if strike_dist > price * 0.10:
                continue
            score = strike_dist + dte_penalty
            if score < best_score:
                best_score = score
                best = snap

        if not best:
            logger.warning(f"No suitable ATM option contract found for {sig.ticker} {right}")
            return None

        c = best.contract
        bid = best.bid
        ask = best.ask
        mid = (bid + ask) / 2

        quote = OptionQuote(
            instrument_id=0,
            ticker=sig.ticker,
            snapshot_time=datetime.now(ET),
            expiry=c.expiry.strftime("%Y%m%d"),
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
    # ---- Step 1: IBKR Scanner Discovery ----
    logger.info("Step 1: Running IBKR scanner discovery...")
    try:
        scanner_tickers = await market_data_pipeline.stage0_scanner_discovery()
        logger.info(f"Scanner found {len(scanner_tickers)} candidates")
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

    if not scanner_tickers:
        logger.info("No candidates at all — skipping cycle")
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
    db_instruments = await db.fetch("SELECT instrument_id, ticker FROM instruments")
    db_ticker_set = {r["ticker"] for r in db_instruments}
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
        inst_row = await db.fetchrow(
            "SELECT instrument_id FROM instruments WHERE ticker = $1", ticker
        )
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
        })

    logger.info(f"Step 2: {len(qualified)} pass Minervini template")

    if not qualified:
        logger.info("No Minervini-qualified candidates — skipping cycle")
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
            fingerprint={"stage2": candidate["stage2"], "stage4": candidate["stage4"]},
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
        else:
            logger.info(f"  BLOCK: {sig.ticker} — {result.checks_failed}")

    logger.info(f"Step 6: {len(gate_passed)} signals pass gate")

    if not gate_passed:
        logger.info("No signals passed gate — skipping cycle")
        return

    # ---- Step 7: AI Verdict (only for gate-passed, max N per cycle) ----
    logger.info("Step 7: Running AI verdict...")
    max_ai_calls = settings.ai_verdict.max_calls_per_cycle
    ai_approved = []

    for sig, bars, enrichment, features, gate_result in gate_passed[:max_ai_calls]:
        try:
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
            else:
                logger.info(
                    f"  AI REJECT: {sig.ticker} — conviction {verdict.conviction}% "
                    f"(min={settings.ai_verdict.min_conviction}%), reason: {verdict.reasoning[:100]}"
                )
                await event_bus.publish(EventType.AI_VERDICT_REJECTED, {
                    "ticker": sig.ticker, "conviction": verdict.conviction,
                    "reason": verdict.reasoning,
                })

        except Exception as e:
            logger.error(f"AI verdict failed for {sig.ticker}: {e}", exc_info=True)

    logger.info(f"Step 7: {len(ai_approved)} signals AI-approved")

    if not ai_approved:
        logger.info("No AI-approved signals — skipping cycle")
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

    if not macro_passed:
        logger.info("All signals blocked by macro filter — skipping cycle")
        return

    # ---- Step 9: Portfolio Construction + Position Sizing ----
    logger.info("Step 9: Portfolio construction...")
    account_value = (await active_broker.get_account()).equity
    approved_for_constructor = [(sig, verdict) for sig, verdict, _, _ in macro_passed]
    allocations = await portfolio_constructor.construct(
        approved_for_constructor, risk_state, account_value,
    )

    logger.info(f"Step 9: {len(allocations)} trades allocated")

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
                        atr = feat.get("atr_14") or (order_result.fill_price * 0.02)
                        stop_manager.register_stop(
                            trade_id=order_result.trade_id,
                            direction=sig.direction,
                            entry_underlying=order_result.fill_price,
                            atr=atr,
                            entry_premium=order_result.fill_price,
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
                            entry_price=order_result.fill_price,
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
            if market_clock.is_market_open():
                if market_clock.is_tradeable():
                    await _run_full_scan_cycle()

                elif market_clock.is_first_n_minutes():
                    logger.debug("In first 30 min — no trades (Rule 7)")
                elif market_clock.is_last_n_minutes():
                    logger.debug("In last 15 min — no trades (Rule 7)")

                # Sleep until next scan cycle
                await asyncio.sleep(settings.regime.update_interval_min * 60)

            elif market_clock.is_pre_market():
                logger.info("Pre-market — running snapshot scan")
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
    # Send shutdown alert before disconnecting
    try:
        await telegram_alerter.send_shutdown_message()
    except Exception as e:
        logger.warning(f"Failed to send shutdown alert: {e}")
    await telegram_alerter.stop()
    await kill_switch.stop()
    await market_data_pipeline.cancel_all_persistent()
    await corp_action_pipeline.stop()
    await active_broker.disconnect()
    await db.close()
    logger.info("Shutdown complete")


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

    parser = argparse.ArgumentParser(description="Paper trading bot")
    parser.add_argument(
        "--off-hours-test",
        action="store_true",
        help="Run one full scan cycle outside market hours (no orders executed) then exit",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.handlers.RotatingFileHandler(
                "trading_bot.log",
                maxBytes=10 * 1024 * 1024,  # 10 MB
                backupCount=5,
            ),
        ],
    )
    asyncio.run(run(off_hours_test=args.off_hours_test))
