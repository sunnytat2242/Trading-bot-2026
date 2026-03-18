"""
End-to-end pipeline smoke test — bypasses market-hours gate.

Runs the full scan cycle (Steps 1-7) against live Alpaca data so we can
verify everything works before market opens.  Does NOT execute orders.

Usage:
    python scripts/test_pipeline.py
"""
from __future__ import annotations

import asyncio
import logging
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).parent.parent))

import nest_asyncio
nest_asyncio.apply()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("pipeline_test")

ET = ZoneInfo("US/Eastern")


async def run():
    from config.settings import settings
    from core.models import Signal, Regime, Direction, OptionType, RiskState, Bar, Timeframe
    from db.connection import db
    from data.brokers import active_broker
    from data.market_data import market_data_pipeline
    from data.polygon_client import polygon
    from data.finnhub_client import finnhub
    from features.technical import compute_technical_features
    from strategy.minervini_filter import check_stage2, check_stage4
    from strategy.regime_classifier import regime_classifier
    from strategy.signal_gate import signal_gate
    from strategy.ai_verdict import ai_verdict
    from strategy.macro_filter import macro_filter
    from risk.portfolio_risk import portfolio_risk, OpenPosition
    from risk.pdt_counter import pdt_counter
    from risk.kill_switch import kill_switch
    from risk.drawdown_tracker import drawdown_tracker

    try:
        # ── Init ──────────────────────────────────────────────────────────────
        await db.init()
        logger.info("DB connected")

        await pdt_counter.load_state()
        connected = await active_broker.connect()
        if not connected:
            logger.error("Broker connect failed — aborting")
            return

        acct = await active_broker.get_account()
        logger.info(f"Broker: {active_broker.__class__.__name__}  equity=${acct.equity:,.0f}")

        # ── Step 1: Scanner ───────────────────────────────────────────────────
        logger.info("\n=== STEP 1: Scanner Discovery ===")
        try:
            scanner_tickers = await market_data_pipeline.stage0_scanner_discovery()
            logger.info(f"Scanner returned {len(scanner_tickers)} tickers: {scanner_tickers[:10]}...")
        except Exception as e:
            logger.warning(f"Scanner failed: {e} — using DB only")
            scanner_tickers = []

        db_rows = await db.fetch("SELECT ticker FROM instruments")
        db_tickers = [r["ticker"] for r in db_rows]
        merged = list(dict.fromkeys(db_tickers + scanner_tickers))
        logger.info(f"Merged: {len(db_tickers)} DB + {len(scanner_tickers)} scanner = {len(merged)} unique")

        # ── Step 2: Snapshots + Minervini ─────────────────────────────────────
        logger.info("\n=== STEP 2: Snapshots + Minervini ===")
        db_instruments = await db.fetch(
            "SELECT instrument_id, ticker, gics_sector, beta_to_spy FROM instruments"
        )
        instrument_map = {r["ticker"]: r for r in db_instruments}
        db_tickers_for_scan = [t for t in merged if t in instrument_map]

        snapshots = await market_data_pipeline.stage1_snapshot_scan(db_tickers_for_scan)
        snap_prices = {s["ticker"]: s for s in snapshots if s.get("last") and s["last"] > 0}
        logger.info(f"Priced tickers: {len(snap_prices)}/{len(db_tickers_for_scan)}")

        qualified = []
        for ticker, snap in snap_prices.items():
            price = snap.get("last", 0.0)
            inst_row = instrument_map.get(ticker)
            if not inst_row:
                continue

            inst_id = inst_row["instrument_id"]
            bars = await db.fetch(
                "SELECT * FROM bars WHERE instrument_id = $1 AND timeframe = '1d' "
                "ORDER BY bar_time DESC LIMIT 260",
                inst_id,
            )
            if len(bars) < 252:
                logger.info(f"  {ticker}: skip — only {len(bars)} bars")
                continue

            try:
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
            except (TypeError, ValueError) as e:
                logger.info(f"  {ticker}: skip — invalid bar row ({e})")
                continue

            s2_pass, s2_fails = check_stage2(bar_list)
            s4_pass, s4_fails = check_stage4(bar_list)

            if not s2_pass and not s4_pass:
                logger.info(f"  {ticker} @ ${price:.2f}: Minervini FAIL — {s2_fails[:2]}")
                continue

            try:
                features = compute_technical_features(bar_list)
            except Exception as e:
                logger.warning(f"  {ticker}: features failed: {e}")
                features = {}

            direction = Direction.LONG if s2_pass else Direction.SHORT
            logger.info(f"  {ticker} @ ${price:.2f}: Minervini PASS ({direction.name})")

            qualified.append({
                "snap": snap,
                "bars": bar_list,
                "features": features,
                "direction": direction,
                "option_type": OptionType.CALL if s2_pass else OptionType.PUT,
                "stage2": s2_pass,
                "stage4": s4_pass,
                "instrument_id": inst_id,
                "gics_sector": inst_row["gics_sector"] or "",
                "beta_to_spy": float(inst_row["beta_to_spy"] or 1.0),
            })

        logger.info(f"Minervini qualified: {len(qualified)}/{len(snap_prices)}")

        if not qualified:
            logger.warning("No Minervini candidates — stopping here")
            return

        # ── Step 3: Rank top 8 ────────────────────────────────────────────────
        logger.info("\n=== STEP 3: Rank Top Candidates ===")
        ranked = sorted(qualified, key=lambda x: x["snap"].get("volume", 0), reverse=True)
        top_candidates = ranked[:8]
        logger.info(f"Top {len(top_candidates)}: {[c['snap']['ticker'] for c in top_candidates]}")

        # ── Step 4: Enrich ────────────────────────────────────────────────────
        logger.info("\n=== STEP 4: Enrich (Polygon + Finnhub) ===")
        async def enrich(ticker, price):
            try:
                news, sentiment, analyst, earnings = await asyncio.gather(
                    polygon.get_news(ticker, limit=5),
                    polygon.get_sentiment_score(ticker),
                    finnhub.get_analyst_consensus(ticker),
                    finnhub.get_earnings_calendar(ticker),
                    return_exceptions=True,
                )
                headlines = [a.get("title", "") for a in (news or []) if isinstance(a, dict)]
                return {
                    "ticker": ticker, "price": price,
                    "news_headlines": headlines[:5],
                    "sentiment_score": float(sentiment) if not isinstance(sentiment, Exception) else 0.0,
                    "analyst_consensus": analyst if isinstance(analyst, dict) else {},
                    "earnings_calendar": earnings if isinstance(earnings, list) else [],
                }
            except Exception as e:
                logger.warning(f"Enrich failed for {ticker}: {e}")
                return {"ticker": ticker, "price": price, "news_headlines": [],
                        "sentiment_score": 0.0, "analyst_consensus": {}, "earnings_calendar": []}

        # Sequential to respect Polygon 5 req/min free-tier limit
        max_to_enrich = min(3, settings.ai_verdict.max_calls_per_cycle)
        top_candidates = top_candidates[:max_to_enrich]
        enrichments = []
        for c in top_candidates:
            result = await enrich(c["snap"]["ticker"], c["snap"].get("last", 0.0))
            enrichments.append(result)

        # ── Step 5: Build Signals ─────────────────────────────────────────────
        logger.info("\n=== STEP 5: Build Signals ===")
        current_regime = regime_classifier.current_regime or Regime.UNKNOWN
        risk_state = RiskState(
            account_value=acct.equity,
            account_peak=acct.equity,
            drawdown_pct=0.0,
            daily_realized_pnl=0.0,
            daily_unrealized_pnl=0.0,
            kill_switch_pnl=False,
            day_trade_count=pdt_counter.day_trade_count,
            swing_only_mode=pdt_counter.swing_only_mode,
            open_positions=0,
        )

        signals_with_data = []
        for candidate, enrichment in zip(top_candidates, enrichments):
            if isinstance(enrichment, Exception):
                continue
            ticker = candidate["snap"]["ticker"]
            price = candidate["snap"].get("last", 0.0)
            features = candidate["features"]

            sig = Signal(
                instrument_id=candidate.get("instrument_id", 0),
                ticker=ticker,
                direction=candidate["direction"],
                option_type=candidate["option_type"],
                strike=round(price),
                expiry=None,
                dte=21,
                ml_confidence=0.65,
                confirming_indicators=[
                    k for k, v in features.items()
                    if k in ("rsi_14", "macd_histogram", "adx_14", "volume_surge") and v is not None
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
            logger.info(f"  Signal: {ticker} {candidate['direction'].name} @ ${price:.2f}  indicators={sig.confirming_indicators}")
            signals_with_data.append((sig, candidate["bars"], enrichment, features))

        logger.info(f"Signals built: {len(signals_with_data)}")

        # ── Step 6: Signal Gate ───────────────────────────────────────────────
        logger.info("\n=== STEP 6: Signal Gate ===")
        live_positions = await active_broker.get_positions()
        _sector_rows = await db.fetch("SELECT ticker, gics_sector FROM instruments")
        _sector_map = {r["ticker"]: (r["gics_sector"] or "") for r in _sector_rows}
        portfolio_risk.update_positions([
            OpenPosition(
                ticker=p.symbol,
                gics_sector=_sector_map.get(p.symbol, ""),
                beta=1.0,
                contracts=1,  # 1 per position — beta cap is position-count based, not share-count
            )
            for p in live_positions
        ])

        gate_passed = []
        for sig, bars, enrichment, features in signals_with_data:
            result = await signal_gate.evaluate(sig, bars, risk_state, [])
            status = "PASS" if result.passed else "BLOCK"
            detail = result.checks_passed if result.passed else result.checks_failed
            logger.info(f"  {status}: {sig.ticker} — {detail}")
            if result.passed:
                gate_passed.append((sig, bars, enrichment, features, result))

        logger.info(f"Gate passed: {len(gate_passed)}/{len(signals_with_data)}")

        if not gate_passed:
            logger.warning("No signals passed gate")
            return

        # ── Step 7: AI Verdict ────────────────────────────────────────────────
        logger.info("\n=== STEP 7: AI Verdict ===")
        max_ai = min(3, settings.ai_verdict.max_calls_per_cycle)  # limit to 3 for test
        ai_approved = []

        for sig, bars, enrichment, features, gate_result in gate_passed[:max_ai]:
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
                outcome = "APPROVE" if verdict.conviction >= settings.ai_verdict.min_conviction else "REJECT"
                logger.info(
                    f"  AI {outcome}: {sig.ticker}  conviction={verdict.conviction}%  "
                    f"rec={verdict.recommendation}  cost=${verdict.cost_usd:.4f}"
                )
                logger.info(f"    Reasoning: {verdict.reasoning[:200]}")
                if verdict.conviction >= settings.ai_verdict.min_conviction:
                    sig.ml_confidence = verdict.conviction / 100.0
                    ai_approved.append((sig, verdict, enrichment))
            except Exception as e:
                logger.error(f"  AI verdict failed for {sig.ticker}: {e}", exc_info=True)

        logger.info(f"\n{'='*60}")
        logger.info("PIPELINE SUMMARY")
        logger.info(f"  Scanner tickers:     {len(scanner_tickers)}")
        logger.info(f"  Priced (Alpaca):     {len(snap_prices)}")
        logger.info(f"  Minervini pass:      {len(qualified)}")
        logger.info(f"  Gate pass:           {len(gate_passed)}")
        logger.info(f"  AI approved:         {len(ai_approved)}")
        if ai_approved:
            logger.info(f"  Would trade:         {[s.ticker for s, _, _ in ai_approved]}")
        logger.info(f"{'='*60}")
        logger.info("Test complete")
    finally:
        await polygon.close()
        await finnhub.close()
        await active_broker.disconnect()
        await db.close()


if __name__ == "__main__":
    asyncio.run(run())
