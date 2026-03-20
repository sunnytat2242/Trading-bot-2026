from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Awaitable, Callable

from config.settings import settings
from core.clock import market_clock
from core.events import event_bus, EventType
from core.models import Bar, Direction, OptionType, Regime, Signal, Timeframe
from data.execution import execution_broker
from data.market import market_data_provider
from db.connection import db
from execution.models import ExecutionIntent
from execution.service import execution_service
from execution.order_manager import order_manager
from execution.pyramid_manager import pyramid_manager
from execution.stop_manager import stop_manager
from features.technical import compute_technical_features
from monitoring.service_health import monitoring_state
from monitoring.telegram_alerts import telegram_alerter
from risk.portfolio_risk import OpenPosition, portfolio_risk
from risk.position_sizer import calculate_position_size
from strategy.ai_verdict import ai_verdict
from strategy.macro_filter import macro_filter
from strategy.minervini_filter import check_stage2, check_stage4
from strategy.options_policy import OptionsModePolicy, resolve_options_policy
from strategy.portfolio_constructor import portfolio_constructor
from strategy.regime_classifier import regime_classifier
from strategy.signal_gate import signal_gate


@dataclass
class ScanCycleDependencies:
    ensure_db_ready: Callable[[str], Awaitable[bool]]
    enrich_candidate: Callable[[str, float], Awaitable[dict]]
    build_risk_state: Callable[[], Awaitable]
    fetch_live_option_quote: Callable[[Signal, float], Awaitable]
    logger: object
    et: object
    allow_execution: bool = True


def _resolve_active_options_policy() -> OptionsModePolicy | None:
    if settings.trade_mode != "options":
        return None
    return resolve_options_policy(settings_obj=settings)


def _resolve_active_ai_conviction_threshold(
    options_policy: OptionsModePolicy | None = None,
) -> int:
    if settings.trade_mode != "options":
        return settings.ai_verdict.min_conviction
    return (options_policy or _resolve_active_options_policy()).min_ai_conviction


def _resolve_active_options_position_size_multiplier(
    options_policy: OptionsModePolicy | None = None,
) -> float:
    if settings.trade_mode != "options":
        return 1.0
    return (options_policy or _resolve_active_options_policy()).position_size_multiplier


def _extract_confirming_indicators(
    features: dict,
    *,
    option_type: OptionType,
    trade_mode: str | None = None,
) -> list[str]:
    active_trade_mode = trade_mode or settings.trade_mode
    if active_trade_mode != "options":
        return [
            key
            for key, value in features.items()
            if key in ("rsi_14", "macd_histogram", "adx_14", "volume_surge") and value is not None
        ]

    confirming: list[str] = []
    rsi = features.get("rsi_14")
    macd_histogram = features.get("macd_histogram")
    adx = features.get("adx_14")
    volume_surge = features.get("volume_surge")

    if option_type == OptionType.CALL:
        if isinstance(rsi, (int, float)) and rsi >= 50:
            confirming.append("rsi_bullish")
        if isinstance(macd_histogram, (int, float)) and macd_histogram > 0:
            confirming.append("macd_bullish")
    else:
        if isinstance(rsi, (int, float)) and rsi <= 50:
            confirming.append("rsi_bearish")
        if isinstance(macd_histogram, (int, float)) and macd_histogram < 0:
            confirming.append("macd_bearish")

    if isinstance(adx, (int, float)) and adx >= 20:
        confirming.append("adx_trending")
    if volume_surge:
        confirming.append("volume_surge")

    return confirming


async def run_full_scan_cycle(deps: ScanCycleDependencies) -> None:
    """
    Full 10-step automated trading pipeline.

    This module owns scan-cycle orchestration only. Lower-level helpers remain
    injected so Phase 2 can stay behavior-preserving.
    """
    logger = deps.logger
    ET = deps.et

    scan_summary: dict[str, object] = {
        "scanner_count": 0,
        "merged_count": 0,
        "priced_count": 0,
        "minervini_passed": 0,
        "gate_passed": [],
        "gate_blocked": [],
        "ai_approved": [],
        "ai_rejected": [],
        "macro_blocked": [],
        "trades_allocated": 0,
        "trades_executed": 0,
        "ai_evaluated": 0,
        "ai_timeouts": 0,
    }

    if not await deps.ensure_db_ready("scan cycle"):
        return

    cycle_id = await monitoring_state.start_scan_cycle(
        market_state=(
            "market_open" if market_clock.is_market_open()
            else "pre_market" if market_clock.is_pre_market()
            else "market_closed"
        ),
        broker_profile=f"{settings.mode}:{settings.broker}",
        trade_mode=settings.trade_mode,
        metadata={
            "paper_test_ignore_fomc": settings.paper_test_ignore_fomc,
            "paper_test_ignore_kill_switch": settings.paper_test_ignore_kill_switch,
            "paper_test_ignore_close_window": settings.paper_test_ignore_close_window,
        },
    )

    async def finalize_cycle(skipped_reason: str | None = None) -> None:
        await monitoring_state.finish_scan_cycle(
            cycle_id,
            scan_summary,
            skipped_reason=skipped_reason,
            trades_executed_count=int(scan_summary["trades_executed"]),
        )

    logger.info("Step 1: Running IBKR scanner discovery...")
    try:
        scanner_tickers = await market_data_provider.stage0_scanner_discovery()
        logger.info(f"Scanner found {len(scanner_tickers)} candidates")
        scan_summary["scanner_count"] = len(scanner_tickers)
    except Exception as e:
        logger.warning(f"Scanner failed: {e}")
        scanner_tickers = []

    db_rows = await db.fetch("SELECT ticker FROM instruments")
    db_tickers = [r["ticker"] for r in db_rows]
    merged = list(dict.fromkeys(db_tickers + scanner_tickers))
    logger.info(
        f"Merged candidates: {len(db_tickers)} DB (priority) + "
        f"{len(scanner_tickers)} scanner = {len(merged)} unique"
    )
    scanner_tickers = merged
    scan_summary["merged_count"] = len(merged)

    if not scanner_tickers:
        logger.info("No candidates at all — skipping cycle")
        await finalize_cycle("No candidates were available for this cycle.")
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

    try:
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
                current_vix = (
                    regime_classifier.get_latest_vix(20.0)
                    if settings.trade_mode == "options"
                    else 20.0
                )
                await regime_classifier.classify(
                    adx=spy_feat.get("adx_14", 25.0),
                    hurst=spy_feat.get("hurst_exp", 0.5),
                    vix=current_vix,
                )
                logger.info(f"Regime classified: {regime_classifier.current_regime.value}")
            else:
                logger.warning("Regime: insufficient SPY bars — stays UNKNOWN")
    except Exception as e:
        logger.warning(f"Regime classification failed: {e}")

    logger.info(f"Step 2: Price scan for {len(scanner_tickers)} tickers...")

    db_instruments = await db.fetch(
        "SELECT instrument_id, ticker, gics_sector, beta_to_spy FROM instruments"
    )
    instrument_map = {r["ticker"]: r for r in db_instruments}
    db_tickers_for_scan = [t for t in scanner_tickers if t in instrument_map]

    snapshots = await market_data_provider.stage1_snapshot_scan(db_tickers_for_scan)
    snap_prices = {s["ticker"]: s for s in snapshots if s.get("last") and s["last"] > 0}
    logger.info(f"Snapshots with valid price: {len(snap_prices)}")
    scan_summary["priced_count"] = len(snap_prices)

    qualified = []
    for ticker, snap in snap_prices.items():
        price = snap.get("last", 0.0)
        if not price or price <= 0:
            continue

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

        s2_pass, s2_fails = check_stage2(bar_list)
        s4_pass, s4_fails = check_stage4(bar_list)

        if not s2_pass and not s4_pass:
            logger.info(f"  {ticker}: Minervini fail — S2: {s2_fails[:2]}, S4: {s4_fails[:2]}")
            continue

        try:
            features = compute_technical_features(bar_list)
        except Exception as e:
            logger.warning(f"Feature computation failed for {ticker}: {e}")
            features = {}

        thesis_direction = Direction.LONG if s2_pass else Direction.SHORT
        if settings.trade_mode == "options":
            direction = Direction.LONG
        else:
            direction = thesis_direction
        option_type = OptionType.CALL if s2_pass else OptionType.PUT

        qualified.append({
            "snap": snap,
            "bars": bar_list,
            "features": features,
            "direction": direction,
            "thesis_direction": thesis_direction,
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
        await finalize_cycle("No candidates passed the Minervini template.")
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

    logger.info(f"Step 3: Greeks streaming for top {min(len(qualified), 8)} candidates...")
    ranked = sorted(qualified, key=lambda x: x["snap"].get("volume", 0), reverse=True)
    top_candidates = ranked[:8]

    max_to_enrich = settings.ai_verdict.max_calls_per_cycle
    enrich_candidates = top_candidates[:max_to_enrich]
    logger.info(f"Step 4: Enriching top {len(enrich_candidates)} candidates (Polygon + Finnhub)...")
    enrichments = []
    for c in enrich_candidates:
        result = await deps.enrich_candidate(c["snap"]["ticker"], c["snap"].get("last", 0.0))
        enrichments.append(result)
    top_candidates = enrich_candidates

    logger.info("Step 5: Building signals...")
    risk_state = await deps.build_risk_state()
    current_regime = regime_classifier.current_regime or Regime.UNKNOWN
    options_policy = _resolve_active_options_policy()

    signals_with_data = []
    for candidate, enrichment in zip(top_candidates, enrichments):
        if isinstance(enrichment, Exception):
            logger.warning(f"Enrichment exception: {enrichment}")
            continue

        ticker = candidate["snap"]["ticker"]
        price = candidate["snap"].get("last", 0.0)
        features = candidate["features"]

        sig = Signal(
            instrument_id=candidate.get("instrument_id", 0),
            ticker=ticker,
            direction=candidate["direction"],
            thesis_direction=candidate["thesis_direction"],
            option_type=candidate["option_type"],
            strike=round(price),
            expiry=None,
            dte=21,
            ml_confidence=0.65,
            confirming_indicators=_extract_confirming_indicators(
                features,
                option_type=candidate["option_type"],
            ),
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

    logger.info("Step 6: Running signal gate...")
    live_broker_positions = await execution_broker.get_positions()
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
            contracts=1,
        )
        for p in live_broker_positions
    ])

    gate_passed = []
    for sig, bars, enrichment, features in signals_with_data:
        result = await signal_gate.evaluate(
            sig,
            bars,
            risk_state,
            open_positions,
            options_policy=options_policy,
        )
        if result.passed:
            logger.info(f"  PASS: {sig.ticker} — {result.checks_passed}")
            gate_passed.append((sig, bars, enrichment, features, result))
            gate_passed_items = scan_summary["gate_passed"]
            assert isinstance(gate_passed_items, list)
            rr_check = next(
                (check for check in result.checks_passed if check.startswith("rr_ratio")),
                "",
            )
            setup_label = "Stage 2" if sig.fingerprint.get("stage2") else "Stage 4"
            gate_passed_items.append({
                "ticker": sig.ticker,
                "direction": sig.resolved_thesis_direction.name,
                "setup": setup_label,
                "rr_ratio": rr_check.replace("rr_ratio ", "", 1) if rr_check else "",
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
        await finalize_cycle("No signals passed the mechanical gate.")
        await telegram_alerter.send_scan_summary(
            scanner_count=int(scan_summary["scanner_count"]),
            merged_count=int(scan_summary["merged_count"]),
            minervini_passed=int(scan_summary["minervini_passed"]),
            gate_passed=scan_summary["gate_passed"],
            gate_blocked=scan_summary["gate_blocked"],
            ai_approved=[],
            ai_rejected=[],
            macro_blocked=[],
            trades_allocated=0,
            ai_evaluated=0,
            ai_timeouts=0,
            skipped_reason="No signals passed the mechanical gate.",
        )
        return

    logger.info("Step 7: Running AI verdict...")
    max_ai_calls = settings.ai_verdict.max_calls_per_cycle
    min_ai_conviction = _resolve_active_ai_conviction_threshold(options_policy)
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
                trade_context={
                    "trade_mode": settings.trade_mode,
                    "options_mode": options_policy.mode_name if options_policy is not None else None,
                    "thesis_direction": sig.resolved_thesis_direction.value,
                    "position_side": sig.direction.value,
                    "option_type": sig.option_type.value if sig.option_type is not None else "",
                    "setup": "stage2" if sig.fingerprint.get("stage2") else "stage4",
                    "rationale": (
                        "bullish long premium call swing"
                        if sig.option_type == OptionType.CALL
                        else "bearish long premium put swing"
                    ) if settings.trade_mode == "options" else "stock directional trade",
                },
            )

            if verdict.conviction >= min_ai_conviction:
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
                    "direction": sig.resolved_thesis_direction.name,
                    "conviction": verdict.conviction,
                    "recommendation": verdict.recommendation,
                    "key_risk": verdict.key_risk,
                })
            else:
                logger.info(
                    f"  AI REJECT: {sig.ticker} — conviction {verdict.conviction}% "
                    f"(min={min_ai_conviction}%), reason: {verdict.reasoning[:100]}"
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
                        f"{min_ai_conviction}% threshold"
                    )
                ai_rejected_items.append({
                    "ticker": sig.ticker,
                    "direction": sig.resolved_thesis_direction.name,
                    "conviction": verdict.conviction,
                    "recommendation": verdict.recommendation,
                    "reason": rejection_reason,
                    "key_risk": verdict.key_risk,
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
        await finalize_cycle("AI did not approve any gated signals.")
        await telegram_alerter.send_scan_summary(
            scanner_count=int(scan_summary["scanner_count"]),
            merged_count=int(scan_summary["merged_count"]),
            minervini_passed=int(scan_summary["minervini_passed"]),
            gate_passed=scan_summary["gate_passed"],
            gate_blocked=scan_summary["gate_blocked"],
            ai_approved=scan_summary["ai_approved"],
            ai_rejected=scan_summary["ai_rejected"],
            macro_blocked=[],
            trades_allocated=0,
            ai_evaluated=int(scan_summary["ai_evaluated"]),
            ai_timeouts=int(scan_summary["ai_timeouts"]),
            skipped_reason="AI did not approve any gated signals.",
        )
        return

    logger.info("Step 8: Running macro filter...")
    _sig_features = {sig.ticker: feat for sig, _, _, feat in signals_with_data}
    _features_lookup = _sig_features
    macro_passed = []
    for sig, verdict, enrichment in ai_approved:
        vix = _sig_features.get(sig.ticker, {}).get("vix", 20.0)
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
        await finalize_cycle("Macro filter blocked all AI-approved signals.")
        await telegram_alerter.send_scan_summary(
            scanner_count=int(scan_summary["scanner_count"]),
            merged_count=int(scan_summary["merged_count"]),
            minervini_passed=int(scan_summary["minervini_passed"]),
            gate_passed=scan_summary["gate_passed"],
            gate_blocked=scan_summary["gate_blocked"],
            ai_approved=scan_summary["ai_approved"],
            ai_rejected=scan_summary["ai_rejected"],
            macro_blocked=scan_summary["macro_blocked"],
            trades_allocated=0,
            ai_evaluated=int(scan_summary["ai_evaluated"]),
            ai_timeouts=int(scan_summary["ai_timeouts"]),
            skipped_reason="Macro filter blocked all AI-approved signals.",
        )
        return

    logger.info("Step 9: Portfolio construction...")
    account_value = (await execution_broker.get_account()).equity
    approved_for_constructor = [(sig, verdict) for sig, verdict, _, _ in macro_passed]
    active_options_policy = options_policy or _resolve_active_options_policy()
    allocations = await portfolio_constructor.construct(
        approved_for_constructor,
        risk_state,
        account_value,
        max_risk_pct=(
            active_options_policy.max_risk_per_trade_pct
            if settings.trade_mode == "options"
            else None
        ),
    )

    logger.info(f"Step 9: {len(allocations)} trades allocated")
    scan_summary["trades_allocated"] = len(allocations)

    if not deps.allow_execution:
        logger.info("Step 10: Off-hours test mode — execution disabled")
        await finalize_cycle("Execution disabled in off-hours test mode.")
        await telegram_alerter.send_scan_summary(
            scanner_count=int(scan_summary["scanner_count"]),
            merged_count=int(scan_summary["merged_count"]),
            minervini_passed=int(scan_summary["minervini_passed"]),
            gate_passed=scan_summary["gate_passed"],
            gate_blocked=scan_summary["gate_blocked"],
            ai_approved=scan_summary["ai_approved"],
            ai_rejected=scan_summary["ai_rejected"],
            macro_blocked=scan_summary["macro_blocked"],
            trades_allocated=int(scan_summary["trades_allocated"]),
            ai_evaluated=int(scan_summary["ai_evaluated"]),
            ai_timeouts=int(scan_summary["ai_timeouts"]),
            skipped_reason="Execution disabled in off-hours test mode.",
        )
        logger.info("=== Scan cycle complete ===")
        return

    logger.info("Step 10: Executing trades...")
    enrichment_lookup = {sig.ticker: enrichment for sig, _, enrichment, _ in macro_passed}

    for alloc in allocations:
        sig = alloc.signal
        enrichment = enrichment_lookup.get(sig.ticker, {})
        try:
            current_price = enrichment.get("price", 0.0) if enrichment else 0.0

            if settings.trade_mode == "stocks" and current_price > 0:
                risk_budget = alloc.allocated_risk_budget
                stop_distance = current_price * 0.05
                shares = max(1, int(risk_budget / stop_distance))
                max_shares = int((account_value * 0.10) / current_price)
                shares = min(shares, max_shares)

                logger.info(
                    f"  ORDER: {sig.ticker} {sig.direction.name} STOCK "
                    f"x{shares}sh @ ~${current_price:.2f} — risk ${risk_budget:.0f} "
                    f"AI={alloc.ai_conviction}%"
                )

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

                order_result = await execution_service.execute(
                    ExecutionIntent(
                        signal=sig,
                        asset_class="stock",
                        quantity=shares,
                        current_price=current_price,
                        risk_budget=risk_budget,
                        ai_conviction=alloc.ai_conviction,
                        allocation_reason=alloc.reason,
                        leg="stock_entry",
                    )
                )

            else:
                option_quote = await deps.fetch_live_option_quote(sig, current_price)
                if not option_quote:
                    logger.warning(f"  SKIP {sig.ticker}: could not get live option quote")
                    continue

                regime_mult = regime_classifier.get_position_size_multiplier()
                size_result = calculate_position_size(
                    account_value=account_value,
                    entry_price=option_quote.ask,
                    stop_price=option_quote.ask * (1 - settings.options.premium_decay_stop_pct),
                    spread_cost=option_quote.ask - option_quote.bid,
                    regime_multiplier=regime_mult,
                    max_risk_pct=active_options_policy.max_risk_per_trade_pct,
                    streak_multiplier=risk_state.size_multiplier_streak,
                    drawdown_multiplier=risk_state.size_multiplier_drawdown,
                    mode_multiplier=_resolve_active_options_position_size_multiplier(
                        options_policy,
                    ),
                    leg="entry_1",
                )

                if size_result.contracts <= 0:
                    logger.info(f"  SKIP {sig.ticker}: position sizer returned 0 contracts")
                    continue

                order_result = await execution_service.execute(
                    ExecutionIntent(
                        signal=sig,
                        asset_class="option",
                        quantity=size_result.contracts,
                        current_price=current_price,
                        option_quote=option_quote,
                        risk_budget=size_result.risk_budget,
                        ai_conviction=alloc.ai_conviction,
                        allocation_reason=alloc.reason,
                        leg="entry_1",
                    )
                )

            if order_result.success:
                scan_summary["trades_executed"] = int(scan_summary["trades_executed"]) + 1
                logger.info(
                    f"  FILLED: {sig.ticker} x{order_result.contracts} @ ${order_result.fill_price:.2f} "
                    f"({order_result.action_taken}) — trade_id={order_result.trade_id}"
                )
                if order_result.trade_id is None:
                    logger.warning(
                        f"  DB record failed for {sig.ticker} — skipping pyramid/stop registration"
                    )
                else:
                    try:
                        feat = _features_lookup.get(sig.ticker, {})
                        atr = feat.get("atr_14") or (current_price * 0.02)
                        stop_manager.register_stop(
                            trade_id=order_result.trade_id,
                            direction=sig.resolved_thesis_direction,
                            entry_underlying=current_price,
                            atr=atr,
                            entry_premium=order_result.fill_price,
                        )
                        logger.info(
                            f"  Stop registered: {sig.ticker} ATR={atr:.2f} "
                            f"stop={stop_manager.get_stop(order_result.trade_id).atr_stop_price:.2f}"
                        )
                    except Exception as stop_err:
                        logger.warning(f"Stop registration failed for {sig.ticker}: {stop_err}")

                    try:
                        pyramid_manager.start_pyramid(
                            trade_id=order_result.trade_id,
                            ticker=sig.ticker,
                            direction=sig.resolved_thesis_direction.name,
                            entry_price=current_price,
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

    await finalize_cycle(None if allocations else "No trades were allocated for execution.")
    await telegram_alerter.send_scan_summary(
        scanner_count=int(scan_summary["scanner_count"]),
        merged_count=int(scan_summary["merged_count"]),
        minervini_passed=int(scan_summary["minervini_passed"]),
        gate_passed=scan_summary["gate_passed"],
        gate_blocked=scan_summary["gate_blocked"],
        ai_approved=scan_summary["ai_approved"],
        ai_rejected=scan_summary["ai_rejected"],
        macro_blocked=scan_summary["macro_blocked"],
        trades_allocated=int(scan_summary["trades_allocated"]),
        ai_evaluated=int(scan_summary["ai_evaluated"]),
        ai_timeouts=int(scan_summary["ai_timeouts"]),
        skipped_reason=None if allocations else "No trades were allocated for execution.",
    )

    logger.info("=== Scan cycle complete ===")
