from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from data.brokers.alpaca import AlpacaBroker
from engines.zero_dte.models import (
    ExitAction,
    ExitDecision,
    IntradayBar,
    MarketSnapshot,
    OptionChainQuote,
    PositionState,
    PositionStatus,
    RiskSeverity,
)
from engines.zero_dte.timing import zero_dte_timing_engine
from services.zero_dte.candidate_service import zero_dte_candidate_service
from services.zero_dte.persistence import zero_dte_persistence

ET = ZoneInfo("US/Eastern")
logger = logging.getLogger(__name__)

# Exit thresholds
PROFIT_TARGET_PCT = 0.50  # close when 50% of credit captured
STOP_LOSS_MULTIPLE = 2.0  # close if debit reaches 2x entry credit


class ZeroDTELiveSession:
    """Wire Alpaca live data → zero_dte engine → paper execution → DB persistence.

    Each day:
      1. Entry window (9:35–10:00 ET): evaluate signal, enter condor if selected.
      2. Management (10:00–15:00 ET): monitor every cycle, exit at TP or SL.
      3. Force-flat (15:00 ET): close any remaining position at market.

    All entries, intraday marks, and exits are persisted to the zero_dte_* tables
    so the accumulated data can be replayed for backtesting.
    """

    # ── Market data ───────────────────────────────────────────────────────────

    async def fetch_market_inputs(
        self,
        broker: AlpacaBroker,
        symbol: str,
        now: datetime,
    ) -> tuple[MarketSnapshot, list[IntradayBar], list[OptionChainQuote]]:
        """Fetch intraday bars + 0DTE chain, convert to zero_dte model types."""
        today = now.astimezone(ET).date()

        # Last 20 1-min bars (covers ~20 min of open)
        bar_start = now - timedelta(minutes=30)
        broker_bars = await broker.get_bars(symbol, "1Min", bar_start, now, limit=25)

        intraday_bars = [
            IntradayBar(
                timestamp=b.timestamp,
                open=b.open,
                high=b.high,
                low=b.low,
                close=b.close,
                volume=float(b.volume),
                vwap=b.vwap,
            )
            for b in broker_bars
            if b.open > 0 and b.high > 0 and b.low > 0 and b.close > 0
        ]

        if not intraday_bars:
            raise ValueError(f"No intraday bars returned for {symbol}")

        latest = intraday_bars[-1]
        open_price = intraday_bars[0].open
        high_price = max(b.high for b in intraday_bars)
        low_price = min(b.low for b in intraday_bars)
        vwap = latest.vwap

        vix, vix1d = await self._estimate_vix(broker)

        snapshot = MarketSnapshot(
            symbol=symbol,
            timestamp=now,
            price=latest.close,
            open=open_price,
            high=high_price,
            low=low_price,
            vwap=vwap,
            vix=vix,
            vix1d=vix1d,
        )

        # Fetch full chain, keep only today's expiry with valid bid/ask
        raw_chain = await broker.get_option_chain(symbol)
        chain: list[OptionChainQuote] = []
        for snap in raw_chain:
            if snap.contract.expiry != today:
                continue
            if snap.bid is None or snap.ask is None or snap.ask <= 0:
                continue
            right = "CALL" if snap.contract.right.upper() in ("C", "CALL") else "PUT"
            chain.append(
                OptionChainQuote(
                    option_symbol=snap.contract.contract_id,
                    right=right,
                    strike=float(snap.contract.strike),
                    expiry=snap.contract.expiry,
                    bid=float(snap.bid),
                    ask=float(snap.ask),
                    delta=snap.delta,
                )
            )

        if len(chain) < 4:
            diagnostics = self._describe_same_day_chain(raw_chain, today)
            logger.info(
                "[0DTE] %s: limited same-day chain raw=%d same_day=%d same_day_with_quotes=%d "
                "expiries=%s",
                symbol,
                diagnostics["raw_total"],
                diagnostics["same_day_total"],
                diagnostics["same_day_with_quotes"],
                diagnostics["expiry_sample"],
            )

        return snapshot, intraday_bars, chain

    def _describe_same_day_chain(self, raw_chain: list[object], today) -> dict[str, object]:
        expiry_counts: dict[str, int] = {}
        same_day_total = 0
        same_day_with_quotes = 0

        for snap in raw_chain:
            expiry = getattr(getattr(snap, "contract", None), "expiry", None)
            if expiry is None:
                continue
            expiry_key = str(expiry)
            expiry_counts[expiry_key] = expiry_counts.get(expiry_key, 0) + 1
            if expiry != today:
                continue
            same_day_total += 1
            bid = getattr(snap, "bid", None)
            ask = getattr(snap, "ask", None)
            if bid is not None and ask is not None and ask > 0:
                same_day_with_quotes += 1

        expiry_sample = sorted(expiry_counts)[:6]
        return {
            "raw_total": len(raw_chain),
            "same_day_total": same_day_total,
            "same_day_with_quotes": same_day_with_quotes,
            "expiry_sample": expiry_sample,
        }

    async def _estimate_vix(self, broker: AlpacaBroker) -> tuple[float | None, float | None]:
        """Use VXX price as a VIX proxy (VXX ≈ 0.85x VIX historically).
        VIX1D is estimated as 115% of the VIX proxy for a normal term structure.
        Returns (None, None) if VXX data is unavailable.
        """
        try:
            now = datetime.now(UTC)
            bars = await broker.get_bars("VXX", "1Min", now - timedelta(minutes=15), now, limit=5)
            if bars:
                vxx = bars[-1].close
                vix_est = round(vxx * 0.85, 2)
                vix1d_est = round(vix_est * 1.15, 2)
                return vix_est, vix1d_est
        except Exception as exc:
            logger.debug(f"[0DTE] VXX fetch failed: {exc}")
        return None, None

    # ── Entry ─────────────────────────────────────────────────────────────────

    async def run_entry_window(
        self,
        broker: AlpacaBroker,
        symbol: str,
        now: datetime,
    ) -> PositionState | None:
        """Evaluate signal and enter condor if selected. Returns PositionState or None."""
        try:
            snapshot, bars, chain = await self.fetch_market_inputs(broker, symbol, now)
        except Exception as exc:
            logger.warning(f"[0DTE] Market data fetch failed: {exc}")
            return None

        if len(chain) < 4:
            logger.info(f"[0DTE] Insufficient chain ({len(chain)} contracts) — skip")
            return None

        dry_run = await zero_dte_candidate_service.dry_run(
            snapshot=snapshot,
            bars=bars,
            chain=chain,
            persist_candidate=True,
        )

        logger.info(
            "[0DTE] Eval: phase=%s day_type=%s strategy=%s confidence=%.2f",
            dry_run.session_phase.value,
            dry_run.market_context.day_type.value,
            dry_run.selection.selected_strategy.value,
            dry_run.selection.confidence,
        )

        if dry_run.candidate is None:
            return None

        candidate = dry_run.candidate
        logger.info(
            "[0DTE] Candidate: %s credit=%.2f width=%.0fpts max_loss=%.0f",
            candidate.strategy.value,
            candidate.entry_net_credit,
            candidate.width_points,
            candidate.max_loss,
        )

        place_result = await self._place_condor_legs(broker, candidate)
        if place_result is None:
            logger.warning("[0DTE] Order placement failed — no position opened")
            return None

        filled_credit, placed_leg_records = place_result

        position = PositionState(
            trade_id=candidate.trade_id,
            strategy=candidate.strategy,
            symbol=candidate.symbol,
            status=PositionStatus.OPEN,
            opened_at=now,
            entry_credit=filled_credit,
        )

        # Save legs BEFORE marking position open so the monitoring loop never
        # sees an open position with empty legs (which would cause qty=1 closes).
        await zero_dte_persistence.save_position_legs(
            trade_id=candidate.trade_id,
            legs=placed_leg_records,
        )
        await zero_dte_persistence.save_position_open(
            candidate=candidate,
            filled_credit=filled_credit,
            opened_at=now,
        )

        logger.info(
            "[0DTE] Position opened: trade_id=%s filled_credit=%.2f",
            candidate.trade_id[:8],
            filled_credit,
        )
        return position

    async def _place_condor_legs(
        self, broker: AlpacaBroker, candidate
    ) -> tuple[float, list[dict]] | None:
        """Place each leg as an individual limit order at mid-price.

        Returns (total_net_credit_dollars, placed_leg_records) or None on failure.
        Credit is scaled by each leg's quantity so multi-contract entries are
        correctly accounted for.
        """
        total_credit = 0.0
        placed_leg_records: list[dict] = []

        for leg in candidate.legs:
            mid = leg.mid if leg.mid is not None else (((leg.bid or 0) + (leg.ask or 0)) / 2.0)
            side = "sell" if leg.action == "SELL" else "buy"
            try:
                order = await broker.place_option_order(
                    symbol=candidate.symbol,
                    right=leg.right,
                    expiry=leg.expiry,
                    strike=leg.strike,
                    qty=leg.quantity,
                    side=side,
                    order_type="limit",
                    limit_price=round(mid, 2) if mid > 0 else None,
                )
                fill = float(order.filled_avg_price or mid or 0)
                sign = 1.0 if leg.action == "SELL" else -1.0
                total_credit += sign * fill * 100.0 * leg.quantity
                placed_leg_records.append(
                    {
                        "leg_id": leg.leg_id,
                        "action": leg.action,
                        "right_type": leg.right,
                        "strike": leg.strike,
                        "expiry": leg.expiry,
                        "quantity": leg.quantity,
                        "entry_price": round(fill, 4),
                    }
                )
                logger.info(
                    "[0DTE] Leg %s (%s %s %.0f qty=%s) → order=%s fill=%.2f",
                    leg.leg_id,
                    side,
                    leg.right,
                    leg.strike,
                    leg.quantity,
                    order.order_id,
                    fill,
                )
            except Exception as exc:
                logger.error("[0DTE] Leg %s placement failed: %s", leg.leg_id, exc)
                return None

        # Fall back to model credit if fills are suspicious
        if total_credit <= 0:
            contracts = max(leg.quantity for leg in candidate.legs) if candidate.legs else 1
            total_credit = candidate.entry_net_credit * 100.0 * contracts

        return total_credit, placed_leg_records

    # ── Monitoring ────────────────────────────────────────────────────────────

    async def monitor_position(
        self,
        broker: AlpacaBroker,
        position: PositionState,
        now: datetime,
    ) -> ExitDecision:
        """Check TP/SL thresholds and record intraday mark. Returns exit decision."""
        phase = zero_dte_timing_engine.get_phase(now)

        if zero_dte_timing_engine.should_force_flat(now):
            return ExitDecision(
                action=ExitAction.FORCE_FLAT,
                reason_codes=["force_flat_time"],
                severity=RiskSeverity.WARNING,
            )

        candidate_data = await zero_dte_persistence.get_candidate_for_trade(position.trade_id)
        if candidate_data is None:
            logger.warning("[0DTE] No candidate data for %s", position.trade_id[:8])
            return ExitDecision(action=ExitAction.HOLD, reason_codes=["no_candidate_data"])

        try:
            raw_chain = await broker.get_option_chain(position.symbol)
            today = now.astimezone(ET).date()
            chain_map: dict[tuple[str, float], object] = {
                (
                    "CALL" if snap.contract.right.upper() in ("C", "CALL") else "PUT",
                    float(snap.contract.strike),
                ): snap
                for snap in raw_chain
                if snap.contract.expiry == today
            }
        except Exception as exc:
            logger.warning("[0DTE] Chain fetch failed during monitor: %s", exc)
            return ExitDecision(action=ExitAction.HOLD, reason_codes=["chain_fetch_error"])

        debit_to_close = self._compute_debit_to_close(candidate_data["legs"], chain_map)
        if debit_to_close is None:
            logger.debug("[0DTE] Insufficient chain data for debit estimate")
            return ExitDecision(action=ExitAction.HOLD, reason_codes=["insufficient_chain_data"])

        entry_credit = position.entry_credit  # dollars (already per-contract × 100)
        current_pnl = entry_credit - debit_to_close * 100.0
        profit_capture = current_pnl / entry_credit if entry_credit > 0 else 0.0

        await zero_dte_persistence.save_position_mark(
            trade_id=position.trade_id,
            debit_to_close=debit_to_close,
            pnl=current_pnl,
            phase=phase.value,
        )

        logger.info(
            "[0DTE] Mark %s: debit=%.2f pnl=%+.2f capture=%.0f%%",
            position.trade_id[:8],
            debit_to_close,
            current_pnl,
            profit_capture * 100,
        )

        if profit_capture >= PROFIT_TARGET_PCT:
            return ExitDecision(
                action=ExitAction.TAKE_PROFIT,
                reason_codes=[f"profit_capture_{profit_capture:.0%}"],
            )

        if debit_to_close * 100.0 >= entry_credit * STOP_LOSS_MULTIPLE:
            return ExitDecision(
                action=ExitAction.STOP_OUT,
                reason_codes=["stop_loss_2x_credit"],
                severity=RiskSeverity.WARNING,
            )

        return ExitDecision(action=ExitAction.HOLD, reason_codes=[])

    def _compute_debit_to_close(
        self,
        legs: list[dict],
        chain_map: dict,
    ) -> float | None:
        """Sum mid prices of all legs to estimate debit required to close the condor."""
        total = 0.0
        for leg in legs:
            right = leg["right_type"].upper()
            strike = float(leg["strike"])
            snap = chain_map.get((right, strike))
            if snap is None or snap.bid is None or snap.ask is None:
                return None
            mid = (float(snap.bid) + float(snap.ask)) / 2.0
            # To close: buy back SELL legs (cost), sell back BUY legs (credit)
            if leg["action"].upper() == "SELL":
                total += mid
            else:
                total -= mid
        return max(0.0, total)

    # ── Exit ──────────────────────────────────────────────────────────────────

    async def close_position(
        self,
        broker: AlpacaBroker,
        position: PositionState,
        exit_decision: ExitDecision,
        now: datetime,
    ) -> None:
        """Place closing orders for all legs and persist the outcome."""
        logger.info(
            "[0DTE] Closing %s reason=%s",
            position.trade_id[:8],
            exit_decision.action.value,
        )

        candidate_data = await zero_dte_persistence.get_candidate_for_trade(position.trade_id)
        order_type = "market" if exit_decision.action == ExitAction.FORCE_FLAT else "limit"

        exit_debit_dollars = 0.0
        if candidate_data and candidate_data.get("legs"):
            for leg in candidate_data["legs"]:
                close_side = "buy" if leg["action"].upper() == "SELL" else "sell"
                qty = int(leg.get("quantity") or 1)
                try:
                    order = await broker.place_option_order(
                        symbol=position.symbol,
                        right=leg["right_type"],
                        expiry=leg["expiry"],
                        strike=float(leg["strike"]),
                        qty=qty,
                        side=close_side,
                        order_type=order_type,
                    )
                    fill = float(order.filled_avg_price or 0)
                    if close_side == "buy":
                        exit_debit_dollars += fill * 100.0 * qty
                    else:
                        exit_debit_dollars -= fill * 100.0 * qty
                except Exception as exc:
                    logger.error("[0DTE] Close leg failed: %s", exc)

        realized_pnl = position.entry_credit - exit_debit_dollars
        exit_debit_per_contract = exit_debit_dollars / 100.0

        await zero_dte_persistence.save_position_close(
            trade_id=position.trade_id,
            exit_debit=exit_debit_per_contract,
            realized_pnl=realized_pnl,
            exit_reason=exit_decision.action.value,
            closed_at=now,
        )

        logger.info(
            "[0DTE] Closed %s: credit=%.2f exit_debit=%.2f pnl=%+.2f",
            position.trade_id[:8],
            position.entry_credit,
            exit_debit_dollars,
            realized_pnl,
        )


zero_dte_live_session = ZeroDTELiveSession()
