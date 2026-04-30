"""
Order manager — places orders via broker adapters with execution policy.

Options entries already use spread-aware routing. Options exits now do too,
while preserving immediate risk-reduction behavior for urgent exits.

Usage:
    from execution.order_manager import order_manager
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import asdict, dataclass, is_dataclass, replace
from datetime import UTC, date, datetime
from types import SimpleNamespace
from zlib import crc32

import httpx
from ib_insync import LimitOrder, MarketOrder, Option, Trade

from config.settings import settings
from core.clock import market_clock
from core.events import EventType, event_bus
from core.models import (
    Direction,
    LegType,
    OptionQuote,
    OptionType,
    OrderAction,
    Signal,
    TradeStatus,
)
from data.alpaca_connector import alpaca as alpaca_conn
from data.brokers.alpaca import AlpacaBroker
from data.execution import execution_broker
from data.ibkr_connector import ibkr
from db.connection import db
from execution.fill_tracker import fill_tracker
from execution.models import StructuredExecutionPlan
from strategy.options_policy import resolve_options_policy

logger = logging.getLogger(__name__)

# ── SAFETY: Paper-only guard ──
# Live accounts start with 'U', paper accounts start with 'DU'.
# This prevents accidental real-money trades when connected to a live TWS
# session for market data access.
PAPER_ACCOUNT_PREFIX = "DU"


def _aggressive_options_force_market_entry() -> bool:
    return settings.trade_mode == "options" and resolve_options_policy().force_market_entry


def _extract_alpaca_filled_quantity(order: dict) -> int:
    try:
        return int(float(order.get("filled_qty", 0) or 0))
    except (TypeError, ValueError):
        return 0


def _trade_fingerprint_dict(raw_fingerprint: object) -> dict[str, object]:
    """Normalize stored trade fingerprints from DB rows into dictionaries."""
    if isinstance(raw_fingerprint, str):
        try:
            raw_fingerprint = json.loads(raw_fingerprint)
        except json.JSONDecodeError:
            return {}
    if isinstance(raw_fingerprint, dict):
        return raw_fingerprint
    return {}


def _position_qty(position: object) -> int:
    if hasattr(position, "qty"):
        return int(position.qty or 0)
    if hasattr(position, "get"):
        return int(float(position.get("qty", 0) or 0))
    return 0


def _position_symbol(position: object) -> str:
    if hasattr(position, "symbol"):
        return str(position.symbol or "")
    if hasattr(position, "get"):
        return str(position.get("symbol", "") or "")
    return ""


def _extract_alpaca_fill_price(order: dict) -> float:
    try:
        return float(order.get("filled_avg_price", 0) or 0)
    except (TypeError, ValueError):
        return 0.0


def _assert_paper_account() -> None:
    """Raise RuntimeError if connected to a live (non-paper) account."""
    accounts = ibkr.ib.managedAccounts()
    if not accounts:
        raise RuntimeError("No IBKR accounts found — cannot place orders")
    acct = accounts[0]
    if not acct.startswith(PAPER_ACCOUNT_PREFIX):
        raise RuntimeError(
            f"SAFETY BLOCK: Refusing to place order on live account {acct}. "
            f"Only paper accounts (prefix '{PAPER_ACCOUNT_PREFIX}') are allowed. "
            f"Connect to paper trading TWS or set account to paper mode."
        )


def _trade_pnl_multiplier(option_type: str | None) -> int:
    """Return the cash multiplier used when converting premium moves into P&L."""
    normalized = str(option_type or "").strip().lower()
    return 1 if normalized in {"stk", "stock"} else 100


def _realized_leg_pnl(
    *,
    entry_price: float,
    exit_price: float,
    quantity: int,
    direction: str,
    multiplier: int,
) -> float:
    """Compute realized P&L for one filled exit leg."""
    if str(direction).lower() == Direction.SHORT.value:
        price_delta = entry_price - exit_price
    else:
        price_delta = exit_price - entry_price
    return price_delta * quantity * multiplier


def _trade_leg_order_type(reason: str | None) -> str | None:
    """Fit the exit reason into trade_legs.order_type without breaking writes."""
    normalized = str(reason or "").strip()
    return normalized[:20] or None


def _format_contract_expiry(expiry: date | datetime | str | None) -> str:
    """Normalize a contract expiry into YYYYMMDD for alerts and PDT tracking."""
    if expiry is None:
        return ""
    if isinstance(expiry, datetime):
        return expiry.strftime("%Y%m%d")
    if isinstance(expiry, date):
        return expiry.strftime("%Y%m%d")
    digits = "".join(ch for ch in str(expiry) if ch.isdigit())
    return digits[:8] if len(digits) >= 8 else str(expiry)


def _stable_contract_id(*parts: object) -> int:
    """Create a deterministic positive pseudo-conId for non-IBKR fill events."""
    key = "|".join(str(part) for part in parts)
    return crc32(key.encode("utf-8")) & 0xFFFFFFFF


def _format_option_local_symbol(
    ticker: str, expiry_yyyymmdd: str, right: str, strike: float
) -> str:
    """Best-effort OSI-style local symbol for alert formatting."""
    if not expiry_yyyymmdd:
        return ticker
    strike_component = int(round(float(strike) * 1000))
    return f"{ticker}{expiry_yyyymmdd[2:]}{right}{strike_component:08d}"


async def _compute_trade_realized_pnl(trade_id: int) -> float | None:
    """Aggregate realized P&L from recorded exit legs for one trade."""
    trade = await db.fetchrow(
        """
        SELECT entry_price, direction, option_type
        FROM trades
        WHERE trade_id = $1
        """,
        trade_id,
    )
    if not trade:
        return None

    legs = await db.fetch(
        """
        SELECT fill_price, contracts
        FROM trade_legs
        WHERE trade_id = $1
          AND leg_type = ANY($2::text[])
        """,
        trade_id,
        [LegType.PARTIAL_EXIT.value, LegType.FULL_EXIT.value],
    )

    entry_price = float(trade["entry_price"] or 0.0)
    direction = str(trade["direction"] or Direction.LONG.value)
    multiplier = _trade_pnl_multiplier(trade["option_type"])
    return round(
        sum(
            _realized_leg_pnl(
                entry_price=entry_price,
                exit_price=float(leg["fill_price"] or 0.0),
                quantity=int(leg["contracts"] or 0),
                direction=direction,
                multiplier=multiplier,
            )
            for leg in legs
        ),
        2,
    )


# Execution policy thresholds
_MARKETABLE_SPREAD_PCT = 0.05  # <= 5%: marketable limit
_PASSIVE_SPREAD_PCT = 0.10  # 5-10%: passive limit with timeout
_PASSIVE_TIMEOUT_SEC = 30  # seconds to wait for passive fill
_PASSIVE_RETRY_MARKET_MAX_SPREAD_PCT = 0.06  # aggressive paper only; wider spreads are abandoned
_RETRY_MARKET_TIMEOUT_SEC = 15


@dataclass
class OrderResult:
    """Result of an order execution attempt."""

    success: bool
    trade_id: int | None  # DB trade_id after recording
    fill_price: float
    contracts: int
    slippage: float  # fill_price - expected_price
    action_taken: str  # "marketable_limit", "passive_limit", "cancelled"
    reason: str
    broker_order_id: str | None = None
    requested_qty: int = 0
    filled_qty: int = 0


@dataclass(frozen=True)
class FillWaitResult:
    """Result of waiting on a broker order to fill."""

    filled: bool
    fill_price: float
    filled_qty: int = 0


@dataclass(frozen=True)
class OptionExitQuoteContext:
    """Current quote context used to plan a spread-aware option exit."""

    quote: OptionQuote | None
    freshness: str
    age_sec: float | None
    refresh_count: int = 0


@dataclass(frozen=True)
class OptionExitAttemptPlan:
    """One step in the option exit escalation ladder."""

    order_type: str  # "market" | "limit"
    price_style: str | None  # "marketable_touch" | "passive_mid" | None
    timeout_sec: int
    path_label: str


class OrderManager:
    """
    Manages order placement, fill tracking, and DB recording.

    Uses spread-based execution policy to minimize slippage on options orders.
    All orders go through IBKR via ib_insync's placeOrder().
    """

    def __init__(self) -> None:
        self._pending_orders: dict[int, dict] = {}  # permId -> order info
        self._trade_structure_schema_ready = False

    async def _ensure_trade_structure_schema(self) -> None:
        if self._trade_structure_schema_ready:
            return
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS trade_structures (
                structure_id BIGSERIAL PRIMARY KEY,
                trade_id INTEGER NOT NULL UNIQUE REFERENCES trades(trade_id) ON DELETE CASCADE,
                family TEXT NOT NULL,
                template_id TEXT NOT NULL,
                execution_mode TEXT NOT NULL,
                execution_ready BOOLEAN NOT NULL DEFAULT FALSE,
                live_behavior TEXT NOT NULL DEFAULT 'legacy_fallback',
                underlying_ticker TEXT,
                state TEXT,
                expression_type TEXT,
                legacy_execution_fallback TEXT,
                confidence NUMERIC(12,6),
                target_dte_min INTEGER,
                target_dte_max INTEGER,
                reason_codes JSONB NOT NULL DEFAULT '[]'::jsonb,
                metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS trade_structure_legs (
                structure_leg_id BIGSERIAL PRIMARY KEY,
                structure_id BIGINT NOT NULL REFERENCES trade_structures(structure_id) ON DELETE CASCADE,
                leg_id TEXT NOT NULL,
                action TEXT NOT NULL,
                "right" TEXT NOT NULL,
                quantity_ratio INTEGER NOT NULL DEFAULT 1,
                role TEXT,
                target_delta NUMERIC(12,6),
                target_width NUMERIC(12,6),
                metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        await db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_trade_structures_trade
                ON trade_structures(trade_id)
            """
        )
        await db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_trade_structure_legs_structure
                ON trade_structure_legs(structure_id)
            """
        )
        self._trade_structure_schema_ready = True

    async def _persist_trade_structure_plan(
        self,
        *,
        trade_id: int,
        structure_plan: StructuredExecutionPlan,
    ) -> None:
        await self._ensure_trade_structure_schema()
        structure_id = await db.fetchval(
            """
            INSERT INTO trade_structures (
                trade_id, family, template_id, execution_mode, execution_ready,
                live_behavior, underlying_ticker, state, expression_type,
                legacy_execution_fallback, confidence, target_dte_min,
                target_dte_max, reason_codes, metadata
            ) VALUES (
                $1, $2, $3, $4, $5,
                $6, $7, $8, $9,
                $10, $11, $12,
                $13, $14::jsonb, $15::jsonb
            )
            ON CONFLICT (trade_id) DO UPDATE SET
                family = EXCLUDED.family,
                template_id = EXCLUDED.template_id,
                execution_mode = EXCLUDED.execution_mode,
                execution_ready = EXCLUDED.execution_ready,
                live_behavior = EXCLUDED.live_behavior,
                underlying_ticker = EXCLUDED.underlying_ticker,
                state = EXCLUDED.state,
                expression_type = EXCLUDED.expression_type,
                legacy_execution_fallback = EXCLUDED.legacy_execution_fallback,
                confidence = EXCLUDED.confidence,
                target_dte_min = EXCLUDED.target_dte_min,
                target_dte_max = EXCLUDED.target_dte_max,
                reason_codes = EXCLUDED.reason_codes,
                metadata = EXCLUDED.metadata,
                updated_at = NOW()
            RETURNING structure_id
            """,
            trade_id,
            structure_plan.family,
            structure_plan.template_id,
            structure_plan.execution_mode,
            structure_plan.execution_ready,
            structure_plan.live_behavior,
            structure_plan.underlying_ticker,
            structure_plan.state,
            structure_plan.expression_type,
            structure_plan.legacy_execution_fallback,
            structure_plan.confidence,
            structure_plan.target_dte_min,
            structure_plan.target_dte_max,
            json.dumps(list(structure_plan.reason_codes)),
            json.dumps(_serialize_plain_data(structure_plan.metadata)),
        )
        if not structure_id:
            return
        await db.execute(
            "DELETE FROM trade_structure_legs WHERE structure_id = $1",
            structure_id,
        )
        for leg in structure_plan.legs:
            await db.execute(
                """
                INSERT INTO trade_structure_legs (
                    structure_id, leg_id, action, "right", quantity_ratio,
                    role, target_delta, target_width, metadata
                ) VALUES (
                    $1, $2, $3, $4, $5,
                    $6, $7, $8, $9::jsonb
                )
                """,
                structure_id,
                leg.leg_id,
                leg.action,
                leg.right,
                leg.quantity_ratio,
                leg.role,
                leg.target_delta,
                leg.target_width,
                json.dumps(
                    _serialize_plain_data(
                        {
                            key: value
                            for key, value in asdict(leg).items()
                            if key
                            not in {
                                "leg_id",
                                "action",
                                "right",
                                "quantity_ratio",
                                "role",
                                "target_delta",
                                "target_width",
                            }
                        }
                    )
                ),
            )

    def _classify_option_exit_mode(self, *, reason: str, is_partial: bool) -> str:
        """Map existing exit reasons into execution modes.

        This intentionally reuses the current monitor/stop reasons rather than
        introducing a new strategy layer.
        """

        normalized = str(reason or "").strip().lower()
        urgent_markers = (
            "stop_loss",
            "kill_switch",
            "stale_option_quote",
            "remaining_dte_floor",
            "earnings_proximity",
            "forced_risk",
            "risk_reduction",
            "thesis_failed",
            "tape_conflict",
            "trend_reversal",
        )
        profit_markers = (
            "take_profit",
            "profit_trim",
            "post_trim_giveback",
            "profit_floor_breach",
            "profit_protect",
            "premium_profit",
            "scale_out",
            "trim",
        )
        if any(marker in normalized for marker in profit_markers):
            return "profit_harvest_exit"
        if any(marker in normalized for marker in urgent_markers):
            return "urgent_risk_exit"
        if is_partial:
            return "profit_harvest_exit"
        return "normal_exit"

    def _bucket_option_exit_spread(self, spread_pct: float | None) -> str:
        cfg = settings.option_exit_execution
        spread = float(spread_pct or 0.0)
        if spread <= cfg.tight_spread_pct:
            return "tight"
        if spread <= cfg.medium_spread_pct:
            return "medium"
        return "wide"

    def _compute_option_exit_limit_price(
        self,
        *,
        price_style: str,
        quote: OptionQuote,
        exit_direction: Direction,
    ) -> float:
        if price_style == "passive_mid":
            return round(quote.mid, 2)
        if price_style == "marketable_touch":
            return self._compute_limit_price(
                action=OrderAction.MARKETABLE_LIMIT,
                mid=quote.mid,
                ask=quote.ask,
                bid=quote.bid,
                direction=exit_direction,
            )
        raise ValueError(f"Unsupported option exit price_style={price_style}")

    def _build_option_exit_attempts(
        self,
        *,
        exit_mode: str,
        spread_bucket: str,
        now: datetime | None = None,
    ) -> list[OptionExitAttemptPlan]:
        cfg = settings.option_exit_execution
        max_retries = cfg.max_exit_retries

        if exit_mode == "urgent_risk_exit":
            return [
                OptionExitAttemptPlan(
                    order_type="market",
                    price_style=None,
                    timeout_sec=cfg.marketable_timeout_sec,
                    path_label="market",
                )
            ]

        if exit_mode == "profit_harvest_exit":
            attempts: list[OptionExitAttemptPlan] = []
            if cfg.allow_profit_harvest_passive:
                attempts.append(
                    OptionExitAttemptPlan(
                        order_type="limit",
                        price_style="passive_mid",
                        timeout_sec=cfg.passive_timeout_sec,
                        path_label="passive_limit",
                    )
                )
            else:
                attempts.append(
                    OptionExitAttemptPlan(
                        order_type="limit",
                        price_style="marketable_touch",
                        timeout_sec=cfg.marketable_timeout_sec,
                        path_label="marketable_limit",
                    )
                )
            if max_retries >= 1:
                attempts.append(
                    OptionExitAttemptPlan(
                        order_type="limit",
                        price_style="marketable_touch",
                        timeout_sec=cfg.passive_retry_timeout_sec,
                        path_label="marketable_limit",
                    )
                )
            # End-of-session market-order fallback. When the trim is fired
            # within N minutes of close AND every limit attempt above times
            # out, append a market order so the locked-in profit doesn't
            # round-trip overnight (INTC trade_id=49 on 2026-04-29).
            #
            # Set profit_harvest_eod_market_fallback_minutes_to_close = 0 in
            # config to disable. Otherwise we read the live ET clock here so
            # the same builder works in both production and unit tests
            # (tests inject `now` explicitly).
            eod_window = int(cfg.profit_harvest_eod_market_fallback_minutes_to_close)
            if eod_window > 0:
                # Use injected now (testing) or the live ET clock (production).
                eval_time = now or market_clock.now_et()
                try:
                    minutes_to_close = market_clock.minutes_until_close(eval_time)
                except Exception as exc:
                    # If the clock can't compute (e.g., weekend, holiday),
                    # don't append the fallback — fall back to the existing
                    # ladder. Logging is best-effort.
                    logger.debug(
                        "Profit-harvest EOD fallback skipped — clock unavailable: %s",
                        exc,
                    )
                    minutes_to_close = None
                if minutes_to_close is not None and 0 <= minutes_to_close <= eod_window:
                    attempts.append(
                        OptionExitAttemptPlan(
                            order_type="market",
                            price_style=None,
                            timeout_sec=cfg.marketable_timeout_sec,
                            path_label="market_eod_fallback",
                        )
                    )
            return attempts

        # normal_exit: preserve some price discipline, but guarantee eventual
        # liquidation with a final market fallback when retries are exhausted.
        attempts: list[OptionExitAttemptPlan]
        if spread_bucket == "tight":
            attempts = [
                OptionExitAttemptPlan(
                    order_type="limit",
                    price_style="marketable_touch",
                    timeout_sec=cfg.marketable_timeout_sec,
                    path_label="marketable_limit",
                )
            ]
        else:
            attempts = [
                OptionExitAttemptPlan(
                    order_type="limit",
                    price_style="passive_mid",
                    timeout_sec=cfg.passive_timeout_sec,
                    path_label="passive_limit",
                )
            ]
            if max_retries >= 1:
                attempts.append(
                    OptionExitAttemptPlan(
                        order_type="limit",
                        price_style="marketable_touch",
                        timeout_sec=cfg.passive_retry_timeout_sec,
                        path_label="marketable_limit",
                    )
                )
        if max_retries >= 1:
            attempts.append(
                OptionExitAttemptPlan(
                    order_type="market",
                    price_style=None,
                    timeout_sec=cfg.passive_retry_timeout_sec,
                    path_label="market",
                )
            )
        return attempts

    def _build_option_exit_quote(
        self,
        *,
        ticker: str,
        option_type: str,
        strike: float,
        expiry: date,
        snapshot,
        fetched_at: datetime,
    ) -> OptionQuote | None:
        bid = float(snapshot.bid or 0.0)
        ask = float(snapshot.ask or 0.0)
        if bid <= 0 or ask <= 0 or ask < bid:
            return None

        available_greeks = tuple(
            greek
            for greek, value in (
                ("delta", snapshot.delta),
                ("gamma", snapshot.gamma),
                ("theta", snapshot.theta),
                ("vega", snapshot.vega),
            )
            if value is not None
        )
        snapshot_time = getattr(snapshot, "timestamp", None) or fetched_at
        return OptionQuote(
            instrument_id=0,
            ticker=ticker,
            snapshot_time=snapshot_time,
            expiry=expiry,
            strike=strike,
            option_type=OptionType.CALL if option_type in ("call", "c") else OptionType.PUT,
            bid=bid,
            ask=ask,
            mid=round((bid + ask) / 2, 4),
            last=float(snapshot.last) if snapshot.last is not None else None,
            volume=int(snapshot.volume or 0),
            open_interest=int(snapshot.open_interest or 0),
            implied_vol=float(snapshot.iv or 0.0),
            delta=float(snapshot.delta or 0.0),
            gamma=float(snapshot.gamma or 0.0),
            theta=float(snapshot.theta or 0.0),
            vega=float(snapshot.vega or 0.0),
            underlying_price=0.0,
            available_greeks=available_greeks,
            source=getattr(snapshot.contract, "exchange", "") or "broker",
        )

    def _build_matching_alpaca_option_quote(
        self,
        *,
        ticker: str,
        option_type: str,
        strike: float,
        expiry: date,
        snapshots: list[object] | None,
        fetched_at: datetime,
    ) -> OptionQuote | None:
        right = "C" if option_type in ("call", "c") else "P"
        for snap in snapshots or []:
            contract = getattr(snap, "contract", None)
            if contract is None:
                continue
            if (
                str(getattr(contract, "right", "") or "").upper() == right
                and getattr(contract, "expiry", None) == expiry
                and abs(float(getattr(contract, "strike", 0.0) or 0.0) - strike) < 0.01
            ):
                return self._build_option_exit_quote(
                    ticker=ticker,
                    option_type=option_type,
                    strike=strike,
                    expiry=expiry,
                    snapshot=snap,
                    fetched_at=fetched_at,
                )
        return None

    async def _refresh_alpaca_option_entry_quote(
        self,
        *,
        ticker: str,
        option_type: OptionType,
        strike: float,
        expiry: date,
    ) -> OptionQuote | None:
        try:
            snapshots = await execution_broker.get_option_chain(ticker)
        except Exception as exc:
            logger.warning(
                "Failed to refresh option chain for entry quote %s exp=%s strike=%s: %s",
                ticker,
                expiry,
                strike,
                exc,
            )
            return None
        return self._build_matching_alpaca_option_quote(
            ticker=ticker,
            option_type=option_type.value,
            strike=strike,
            expiry=expiry,
            snapshots=snapshots,
            fetched_at=datetime.now(UTC),
        )

    async def _load_option_exit_quote_context(
        self,
        *,
        ticker: str,
        option_type: str,
        strike: float,
        expiry: date,
        allow_refresh: bool,
    ) -> OptionExitQuoteContext:
        attempts = 2 if allow_refresh else 1
        cfg = settings.option_exit_execution
        last_age: float | None = None
        last_quote: OptionQuote | None = None

        for refresh_count in range(attempts):
            fetched_at = datetime.now(UTC)
            try:
                snapshots = await execution_broker.get_option_chain(ticker)
            except Exception as exc:
                logger.warning(
                    "Failed to fetch option chain for exit quote %s exp=%s strike=%s: %s",
                    ticker,
                    expiry,
                    strike,
                    exc,
                )
                snapshots = []

            matching_snapshot = None
            right = "C" if option_type in ("call", "c") else "P"
            for snap in snapshots or []:
                contract = snap.contract
                if (
                    contract.right.upper() == right
                    and contract.expiry == expiry
                    and abs(float(contract.strike) - strike) < 0.01
                ):
                    matching_snapshot = snap
                    break

            if matching_snapshot is None:
                continue

            quote = self._build_option_exit_quote(
                ticker=ticker,
                option_type=option_type,
                strike=strike,
                expiry=expiry,
                snapshot=matching_snapshot,
                fetched_at=fetched_at,
            )
            if quote is None:
                continue

            age_sec = max(0.0, (datetime.now(UTC) - quote.snapshot_time).total_seconds())
            last_age = age_sec
            last_quote = quote
            if age_sec <= cfg.stale_quote_max_age_sec:
                freshness = "refreshed" if refresh_count > 0 else "fresh"
                return OptionExitQuoteContext(
                    quote=quote,
                    freshness=freshness,
                    age_sec=age_sec,
                    refresh_count=refresh_count,
                )

        freshness = "stale" if last_age is not None else "missing"
        return OptionExitQuoteContext(
            quote=last_quote,
            freshness=freshness,
            age_sec=last_age,
            refresh_count=max(0, attempts - 1),
        )

    def _determine_action(self, spread_pct: float) -> OrderAction:
        """Determine execution action based on bid-ask spread percentage."""
        if spread_pct <= _MARKETABLE_SPREAD_PCT:
            return OrderAction.MARKETABLE_LIMIT
        elif spread_pct <= _PASSIVE_SPREAD_PCT:
            return OrderAction.PASSIVE_LIMIT
        else:
            return OrderAction.CANCEL

    def _compute_limit_price(
        self,
        action: OrderAction,
        mid: float,
        ask: float,
        bid: float,
        direction: Direction,
    ) -> float:
        """
        Compute limit price based on execution action and trade direction.

        For BUY (entry long / exit short):
            - Marketable: cross to ask
            - Passive: mid
        For SELL (exit long / entry short):
            - Marketable: cross to bid
            - Passive: mid
        """
        if action == OrderAction.PASSIVE_LIMIT:
            return round(mid, 2)

        # Marketable limit: cross the inside market so the order can execute
        # immediately if the quoted ask/bid is still available.
        if direction == Direction.LONG:
            return round(ask, 2)
        else:
            return round(bid, 2)

    def _resolve_alpaca_option_entry_order(
        self,
        action: OrderAction,
        spread_pct: float,
        limit_price: float,
    ) -> tuple[str, float | None]:
        """
        Resolve Alpaca option entry order parameters.

        Aggressive options entries always route as market orders.
        Stable options keep the existing limit-order behavior.
        """
        del spread_pct  # reserved for future spread-sensitive routing

        if _aggressive_options_force_market_entry():
            del action
            return "market", None

        return "limit", limit_price

    def _should_retry_alpaca_option_entry_as_market(
        self,
        action: OrderAction,
        spread_pct: float,
    ) -> bool:
        """Whether a passive Alpaca option entry should escalate once to market."""
        return (
            settings.is_paper
            and settings.options.options_mode == "aggressive"
            and not _aggressive_options_force_market_entry()
            and settings.trade_mode == "options"
            and action == OrderAction.PASSIVE_LIMIT
            and spread_pct <= _PASSIVE_RETRY_MARKET_MAX_SPREAD_PCT
        )

    async def _publish_order_placed_event(
        self,
        *,
        ticker: str,
        side: str,
        quantity: int,
        order_type: str,
        order_id: str | int | None,
        limit_price: float | None,
        action: str,
        leg: str,
        asset_class: str,
        reason: str | None = None,
    ) -> None:
        """Publish a normalized order-placed payload for monitoring/Telegram."""
        side_label = str(side or "?").upper()
        payload = {
            "ticker": ticker,
            "direction": side_label,
            "side": side_label,
            "contracts": quantity,
            "limit_price": limit_price,
            "order_type": order_type,
            "action": action,
            "leg": leg,
            "order_id": order_id,
            "asset_class": asset_class,
        }
        if reason:
            payload["reason"] = reason
        await event_bus.publish(EventType.ORDER_PLACED, payload)

    async def _publish_fill_received_event(
        self,
        *,
        ticker: str,
        asset_class: str,
        side: str,
        quantity: int,
        fill_price: float,
        order_id: str | int | None,
        trade_id: int | None = None,
        reason: str | None = None,
        is_partial: bool = False,
        realized_pnl: float | None = None,
        expiry: date | datetime | str | None = None,
        strike: float | None = None,
        right: str | None = None,
    ) -> None:
        """Publish a broker-agnostic fill event for Alpaca/live monitoring."""
        timestamp = datetime.now(UTC)
        side_label = str(side or "").upper()
        execution_side = {"BUY": "BOT", "SELL": "SLD"}.get(side_label, side_label)

        if asset_class == "option":
            expiry_yyyymmdd = _format_contract_expiry(expiry)
            normalized_right = str(right or "").upper()
            normalized_strike = float(strike or 0.0)
            con_id = _stable_contract_id(
                "option",
                ticker,
                expiry_yyyymmdd,
                normalized_right,
                f"{normalized_strike:.3f}",
            )
            contract = SimpleNamespace(
                localSymbol=_format_option_local_symbol(
                    ticker, expiry_yyyymmdd, normalized_right, normalized_strike
                ),
                symbol=ticker,
                strike=normalized_strike,
                right=normalized_right,
                lastTradeDateOrContractMonth=expiry_yyyymmdd,
                conId=con_id,
            )
        else:
            con_id = _stable_contract_id("stock", ticker)
            contract = SimpleNamespace(
                localSymbol=ticker,
                symbol=ticker,
                strike=0.0,
                right="",
                lastTradeDateOrContractMonth="",
                conId=con_id,
            )

        execution = SimpleNamespace(
            side=execution_side,
            shares=int(quantity),
            price=float(fill_price),
            realizedPNL=float(realized_pnl or 0.0),
            time=timestamp,
        )
        fill = SimpleNamespace(contract=contract, execution=execution)
        trade = SimpleNamespace(order=SimpleNamespace(permId=order_id))

        await event_bus.publish(
            EventType.FILL_RECEIVED,
            {
                "trade": trade,
                "fill": fill,
                "perm_id": order_id,
                "con_id": con_id,
                "time": timestamp,
                "trade_id": trade_id,
                "reason": reason,
                "is_partial": is_partial,
                "asset_class": asset_class,
            },
        )

    async def _record_alpaca_partial_option_fill(
        self,
        *,
        order_id: str,
        requested_contracts: int,
        limit_price: float,
        signal: Signal,
        leg: str,
        action_taken: str,
        reason: str,
        structure_plan: StructuredExecutionPlan | None = None,
    ) -> OrderResult | None:
        if not hasattr(alpaca_conn, "get_order"):
            return None
        order = await alpaca_conn.get_order(order_id)
        filled_qty = _extract_alpaca_filled_quantity(order)
        fill_price = _extract_alpaca_fill_price(order)
        if filled_qty <= 0 or fill_price <= 0:
            return None

        slippage = round(fill_price - limit_price, 4)
        trade_id = await self._record_trade_entry(
            signal=signal,
            fill_price=fill_price,
            contracts=filled_qty,
            slippage=slippage,
            leg=leg,
            structure_plan=structure_plan,
        )
        await self._publish_fill_received_event(
            ticker=signal.ticker,
            asset_class="option",
            side="buy" if signal.direction == Direction.LONG else "sell",
            quantity=filled_qty,
            fill_price=fill_price,
            order_id=order_id,
            trade_id=trade_id,
            reason=reason,
            is_partial=True,
            expiry=signal.expiry,
            strike=signal.strike,
            right="C" if signal.option_type == OptionType.CALL else "P",
        )
        logger.warning(
            f"Option entry partially filled before timeout: {signal.ticker} "
            f"{filled_qty}/{requested_contracts}x @ ${fill_price:.2f} "
            f"(trade_id={trade_id})"
        )
        return OrderResult(
            success=True,
            trade_id=trade_id,
            fill_price=fill_price,
            contracts=filled_qty,
            slippage=slippage,
            action_taken=action_taken,
            reason=reason,
            broker_order_id=order_id,
            requested_qty=requested_contracts,
            filled_qty=filled_qty,
        )

    def _build_ib_contract(self, signal: Signal) -> Option:
        """Build an ib_insync Option contract from a Signal."""
        right = "C" if signal.option_type == OptionType.CALL else "P"
        if signal.expiry is None:
            raise ValueError(
                f"Signal.expiry is None for {signal.ticker} — cannot build IBKR contract"
            )
        expiry_str = signal.expiry.strftime("%Y%m%d")
        return Option(
            symbol=signal.ticker,
            lastTradeDateOrContractMonth=expiry_str,
            strike=signal.strike,
            right=right,
            exchange="SMART",
        )

    async def _wait_for_fill(self, trade: Trade, timeout_sec: float) -> FillWaitResult:
        """
        Wait for a trade to fill within timeout.

        Returns fill status plus any partial quantity already executed.
        """
        elapsed = 0.0
        poll_interval = 0.5

        while elapsed < timeout_sec:
            await asyncio.sleep(poll_interval)
            elapsed += poll_interval

            filled_qty = int(trade.orderStatus.filled or 0)
            fill_price = float(trade.orderStatus.avgFillPrice or 0.0)

            if trade.isDone():
                if trade.orderStatus.status == "Filled":
                    return FillWaitResult(True, fill_price, filled_qty)
                if filled_qty > 0:
                    return FillWaitResult(False, fill_price, filled_qty)
                # Cancelled or error
                return FillWaitResult(False, 0.0, 0)

            # Check for partial fills
            if filled_qty > 0:
                logger.info(
                    f"Partial fill: {filled_qty}/" f"{trade.order.totalQuantity} @ " f"{fill_price}"
                )

        filled_qty = int(trade.orderStatus.filled or 0)
        fill_price = float(trade.orderStatus.avgFillPrice or 0.0)
        return FillWaitResult(False, fill_price, filled_qty)

    async def _record_trade_entry(
        self,
        signal: Signal,
        fill_price: float,
        contracts: int,
        slippage: float,
        leg: str,
        structure_plan: StructuredExecutionPlan | None = None,
    ) -> int | None:
        """Record a new trade entry in the database. Returns trade_id."""
        try:
            if signal.expiry is None:
                raise ValueError(
                    f"Signal.expiry is None for {signal.ticker} — "
                    f"expiry must be set before recording an option trade entry"
                )
            instrument_id = await self._resolve_trade_instrument_id(signal)
            option_contract = (
                f"{signal.ticker} "
                f"{signal.expiry.strftime('%Y%m%d')} "
                f"{signal.strike} "
                f"{'C' if signal.option_type == OptionType.CALL else 'P'}"
            )
            trade_id = await db.fetchval(
                """
                INSERT INTO trades (
                    instrument_id, option_contract, direction, option_type,
                    strike, expiry, dte_at_entry, entry_time, entry_price,
                    contracts, planned_risk, slippage_entry, status,
                    regime, ml_confidence, alpha_score, fingerprint, vix_at_entry
                ) VALUES (
                    $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13,
                    $14, $15, $16, $17, $18
                )
                RETURNING trade_id
                """,
                instrument_id,
                option_contract,
                signal.direction.value,
                signal.option_type.value,
                signal.strike,
                signal.expiry,
                signal.dte,
                datetime.now(UTC),
                fill_price,
                contracts,
                signal.risk_score,
                slippage,
                TradeStatus.OPEN.value,
                signal.regime.value,
                signal.ml_confidence,
                signal.alpha_score,
                json.dumps(signal.fingerprint) if signal.fingerprint else "{}",
                signal.vix_at_entry or None,
            )
            logger.info(f"Recorded trade entry: trade_id={trade_id} {signal.ticker}")
            if trade_id is not None and structure_plan is not None:
                try:
                    await self._persist_trade_structure_plan(
                        trade_id=int(trade_id),
                        structure_plan=structure_plan,
                    )
                except Exception as exc:
                    logger.warning(
                        "Structured trade plan persistence failed for trade_id=%s ticker=%s: %s",
                        trade_id,
                        signal.ticker,
                        exc,
                    )
            return trade_id
        except Exception as e:
            # Re-raise so the caller (execute_option_entry / execute_entry) returns
            # success=False rather than success=True with trade_id=None.
            # A fill without a DB record leaves an unmonitored broker position.
            logger.error(
                f"CRITICAL: DB record failed for {signal.ticker} fill — "
                f"broker position exists but is untracked. Manual check required. Error: {e}"
            )
            raise

    async def _resolve_trade_instrument_id(self, signal: Signal) -> int:
        """Return a valid instrument_id, creating a placeholder instruments row if needed."""
        instrument_id = int(signal.instrument_id or 0)
        if instrument_id > 0:
            return instrument_id
        if not signal.ticker:
            raise ValueError("Signal.ticker is required to resolve instrument_id")

        instrument_id = await db.fetchval(
            """
            INSERT INTO instruments (ticker, name, in_watchlist)
            VALUES ($1, $1, false)
            ON CONFLICT (ticker) DO UPDATE SET updated_at = NOW()
            RETURNING instrument_id
            """,
            signal.ticker,
        )
        if not instrument_id:
            raise RuntimeError(f"Failed to resolve instrument_id for ticker {signal.ticker}")
        logger.info(
            "Resolved instrument_id=%s for %s before recording trade",
            instrument_id,
            signal.ticker,
        )
        return int(instrument_id)

    async def _record_trade_exit(
        self,
        trade_id: int,
        exit_price: float,
        contracts: int,
        reason: str,
    ) -> bool:
        """Update an existing trade record with exit info."""
        try:
            trade_exists = await db.fetchval(
                "SELECT EXISTS(SELECT 1 FROM trades WHERE trade_id = $1)",
                trade_id,
            )
            if not trade_exists:
                logger.error("Failed to record trade exit: trade_id=%s not found", trade_id)
                return False

            fill_time = datetime.now(UTC)
            await db.execute(
                """
                INSERT INTO trade_legs (
                    trade_id, leg_type, fill_time, fill_price, contracts, order_type
                ) VALUES ($1, $2, $3, $4, $5, $6)
                """,
                trade_id,
                LegType.FULL_EXIT.value,
                fill_time,
                exit_price,
                contracts,
                _trade_leg_order_type(reason),
            )

            actual_pnl = await _compute_trade_realized_pnl(trade_id)

            await db.execute(
                """
                UPDATE trades SET
                    exit_time = $1,
                    exit_price = $2,
                    actual_pnl = $3,
                    status = $4,
                    stop_type_hit = $5
                WHERE trade_id = $6
                """,
                fill_time,
                exit_price,
                actual_pnl or 0.0,
                TradeStatus.CLOSED.value,
                reason,
                trade_id,
            )
            logger.info(f"Recorded trade exit: trade_id={trade_id} reason={reason}")
            return True
        except Exception as e:
            logger.error(f"Failed to record trade exit for trade_id={trade_id}: {e}")
            return False

    async def _recent_alpaca_orders(self, limit: int = 200) -> list[dict]:
        client = await alpaca_conn.api_client()
        resp = await client.get(
            "/orders",
            params={"status": "all", "limit": limit, "nested": "true"},
        )
        resp.raise_for_status()
        payload = resp.json()
        return payload if isinstance(payload, list) else []

    async def _latest_alpaca_close_fill_price(
        self,
        *,
        option_symbol: str,
        position_intent: str,
    ) -> float | None:
        try:
            orders = await self._recent_alpaca_orders()
        except Exception as exc:
            logger.warning(
                "Unable to load Alpaca order history for %s %s: %s",
                option_symbol,
                position_intent,
                exc,
            )
            return None

        for order in orders:
            if (
                str(order.get("symbol", "") or "") == option_symbol
                and str(order.get("position_intent", "") or "") == position_intent
                and str(order.get("status", "") or "").lower() == "filled"
            ):
                try:
                    return float(order.get("filled_avg_price", 0) or 0)
                except (TypeError, ValueError):
                    return None
        return None

    async def execute_entry(
        self,
        signal: Signal,
        contracts: int,
        option_quote: OptionQuote,
        leg: str = "entry_1",
        structure_plan: StructuredExecutionPlan | None = None,
    ) -> OrderResult:
        """
        Execute entry using spread-based policy.

        Spread policy:
            - spread <= 5%: marketable limit at the quoted ask/bid
            - spread 5-10%: passive limit at mid, wait 30s, cancel if no fill
            - spread > 10%: don't trade (too illiquid)

        Uses ibkr.ib.placeOrder() from ib_insync.
        Publishes ORDER_PLACED event.
        Records trade in DB.
        """
        ticker = signal.ticker
        spread_pct = option_quote.spread_pct

        # Determine execution action
        action = self._determine_action(spread_pct)

        if action == OrderAction.CANCEL:
            logger.warning(
                f"Entry blocked for {ticker}: spread {spread_pct:.1%} > "
                f"{_PASSIVE_SPREAD_PCT:.0%} (too illiquid)"
            )
            return OrderResult(
                success=False,
                trade_id=None,
                fill_price=0.0,
                contracts=0,
                slippage=0.0,
                action_taken="cancelled",
                reason=f"spread {spread_pct:.1%} exceeds 10% illiquidity threshold",
            )

        # Compute limit price
        limit_price = self._compute_limit_price(
            action=action,
            mid=option_quote.mid,
            ask=option_quote.ask,
            bid=option_quote.bid,
            direction=signal.direction,
        )

        # Build contract and order
        contract = self._build_ib_contract(signal)
        side = "BUY" if signal.direction == Direction.LONG else "SELL"
        order = (
            MarketOrder(side, contracts)
            if _aggressive_options_force_market_entry()
            else LimitOrder(side, contracts, limit_price)
        )

        try:
            # SAFETY: Block orders on live accounts
            _assert_paper_account()

            # Place order via IBKR
            logger.info(
                f"Placing {order.__class__.__name__}/{action.value} entry: {side} {contracts}x "
                f"{ticker} @ "
                f"{'market' if isinstance(order, MarketOrder) else f'{limit_price:.2f}'} "
                f"(mid={option_quote.mid:.2f} "
                f"spread={spread_pct:.1%})"
            )
            trade = ibkr.ib.placeOrder(contract, order)

            # Track pending order
            perm_id = trade.order.permId
            self._pending_orders[perm_id] = {
                "signal": signal,
                "contracts": contracts,
                "limit_price": limit_price,
                "action": action,
                "leg": leg,
                "placed_at": datetime.now(UTC),
            }

            # Publish event
            await self._publish_order_placed_event(
                ticker=ticker,
                side=side,
                quantity=contracts,
                order_type=order.__class__.__name__,
                order_id=perm_id,
                limit_price=limit_price,
                action=action.value,
                leg=leg,
                asset_class="option",
            )

            # Wait for fill
            timeout = 10.0 if action == OrderAction.MARKETABLE_LIMIT else _PASSIVE_TIMEOUT_SEC
            fill_result = await self._wait_for_fill(trade, timeout)

            if fill_result.filled:
                fill_price = fill_result.fill_price
                filled_qty = fill_result.filled_qty or contracts
                slippage = round(fill_price - option_quote.mid, 4)
                # Remove from pending
                self._pending_orders.pop(perm_id, None)

                # Record in DB
                trade_id = await self._record_trade_entry(
                    signal=signal,
                    fill_price=fill_price,
                    contracts=filled_qty,
                    slippage=slippage,
                    leg=leg,
                    structure_plan=structure_plan,
                )

                # Track execution quality
                if trade_id:
                    await fill_tracker.record_fill(
                        trade_id=trade_id,
                        expected_fill=option_quote.mid,
                        actual_fill=fill_price,
                        spread_at_signal=option_quote.ask - option_quote.bid,
                    )

                logger.info(
                    f"Entry filled: {ticker} {filled_qty}x @ {fill_price:.2f} "
                    f"(slippage={slippage:+.4f}, trade_id={trade_id})"
                )
                return OrderResult(
                    success=True,
                    trade_id=trade_id,
                    fill_price=fill_price,
                    contracts=filled_qty,
                    slippage=slippage,
                    action_taken=action.value,
                    reason="filled",
                    requested_qty=contracts,
                    filled_qty=filled_qty,
                )
            elif fill_result.filled_qty > 0:
                filled_qty = fill_result.filled_qty
                fill_price = fill_result.fill_price or limit_price
                slippage = round(fill_price - option_quote.mid, 4)

                logger.warning(
                    f"Entry partial fill for {ticker}: {filled_qty}/{contracts} "
                    f"filled before timeout; cancelling remainder"
                )
                ibkr.ib.cancelOrder(order)
                self._pending_orders.pop(perm_id, None)

                await event_bus.publish(
                    EventType.ORDER_TIMEOUT,
                    {
                        "ticker": ticker,
                        "perm_id": perm_id,
                        "action": action.value,
                        "requested_qty": contracts,
                        "filled_qty": filled_qty,
                    },
                )

                trade_id = await self._record_trade_entry(
                    signal=signal,
                    fill_price=fill_price,
                    contracts=filled_qty,
                    slippage=slippage,
                    leg=leg,
                )

                logger.warning(
                    f"Recorded partial entry: {ticker} {filled_qty}/{contracts}x @ "
                    f"{fill_price:.2f} (trade_id={trade_id}); remainder cancelled"
                )
                return OrderResult(
                    success=True,
                    trade_id=trade_id,
                    fill_price=fill_price,
                    contracts=filled_qty,
                    slippage=slippage,
                    action_taken=action.value,
                    reason=f"partial fill {filled_qty}/{contracts}; remainder cancelled after {timeout}s",
                    requested_qty=contracts,
                    filled_qty=filled_qty,
                )
            else:
                # Timeout — cancel the order
                logger.warning(f"Entry timeout for {ticker} after {timeout}s — cancelling")
                ibkr.ib.cancelOrder(order)
                self._pending_orders.pop(perm_id, None)

                await event_bus.publish(
                    EventType.ORDER_TIMEOUT,
                    {
                        "ticker": ticker,
                        "perm_id": perm_id,
                        "action": action.value,
                        "requested_qty": contracts,
                        "filled_qty": 0,
                    },
                )

                return OrderResult(
                    success=False,
                    trade_id=None,
                    fill_price=0.0,
                    contracts=0,
                    slippage=0.0,
                    action_taken="cancelled",
                    reason=f"no fill within {timeout}s ({action.value})",
                    requested_qty=contracts,
                    filled_qty=0,
                )

        except Exception as e:
            logger.error(f"Order execution failed for {ticker}: {e}", exc_info=True)
            return OrderResult(
                success=False,
                trade_id=None,
                fill_price=0.0,
                contracts=0,
                slippage=0.0,
                action_taken="cancelled",
                reason=f"execution error: {e}",
            )

    async def cancel_order(self, perm_id: int) -> bool:
        """
        Cancel a pending order by permId.

        Returns True if cancellation was sent successfully.
        """
        try:
            order_info = self._pending_orders.get(perm_id)
            if not order_info:
                logger.warning(f"Cancel: permId={perm_id} not in pending orders")
                return False

            # Find the trade in IBKR's order map
            trade = ibkr.order_map.get(perm_id)
            if trade is None:
                logger.warning(f"Cancel: permId={perm_id} not found in IBKR order map")
                self._pending_orders.pop(perm_id, None)
                return False

            ibkr.ib.cancelOrder(trade.order)
            self._pending_orders.pop(perm_id, None)

            await event_bus.publish(
                EventType.ORDER_CANCELLED,
                {
                    "perm_id": perm_id,
                    "ticker": order_info.get("signal", {}).ticker
                    if hasattr(order_info.get("signal"), "ticker")
                    else "unknown",
                },
            )

            logger.info(f"Cancelled order permId={perm_id}")
            return True

        except Exception as e:
            logger.error(f"Failed to cancel order permId={perm_id}: {e}")
            return False

    # ================================================================
    # Option execution via active_broker (broker-agnostic)
    # ================================================================

    async def execute_option_entry(
        self,
        signal: Signal,
        contracts: int,
        option_quote: OptionQuote,
        leg: str = "entry_1",
        structure_plan: StructuredExecutionPlan | None = None,
    ) -> OrderResult:
        """
        Execute an option entry via execution_broker.place_option_order().

        Broker-agnostic replacement for execute_entry() which was IBKR-only.
        Uses the same spread-based limit price policy as execute_entry().
        Routes to AlpacaBroker.place_option_order() or IBKRBroker equivalent.
        """
        ticker = signal.ticker
        spread_pct = option_quote.spread_pct

        # IBKR path: delegate entirely to execute_entry() — no double-order
        if not isinstance(execution_broker, AlpacaBroker):
            return await self.execute_entry(signal, contracts, option_quote, leg, structure_plan)

        action = self._determine_action(spread_pct)
        if action == OrderAction.CANCEL:
            logger.warning(
                f"Option entry blocked for {ticker}: spread {spread_pct:.1%} > "
                f"{_PASSIVE_SPREAD_PCT:.0%} (too illiquid)"
            )
            return OrderResult(
                success=False,
                trade_id=None,
                fill_price=0.0,
                contracts=0,
                slippage=0.0,
                action_taken="cancelled",
                reason=f"spread {spread_pct:.1%} exceeds illiquidity threshold",
                requested_qty=contracts,
            )

        limit_price = self._compute_limit_price(
            action=action,
            mid=option_quote.mid,
            ask=option_quote.ask,
            bid=option_quote.bid,
            direction=signal.direction,
        )

        right = "C" if signal.option_type == OptionType.CALL else "P"
        side = "buy" if signal.direction == Direction.LONG else "sell"
        position_intent = "buy_to_open" if side == "buy" else "sell_to_open"
        entry_signal = replace(
            signal,
            strike=option_quote.strike,
            expiry=signal.expiry or option_quote.expiry,
            dte=option_quote.dte if option_quote.dte >= 0 else signal.dte,
            option_type=option_quote.option_type,
        )

        # expiry is a date object (OptionQuote.expiry: date)
        expiry = option_quote.expiry

        try:
            order_type, broker_limit_price = self._resolve_alpaca_option_entry_order(
                action=action,
                spread_pct=spread_pct,
                limit_price=limit_price,
            )
            price_label = (
                f"market ({action.value})" if order_type == "market" else f"limit={limit_price:.2f}"
            )
            logger.info(
                f"Placing option entry via {execution_broker.__class__.__name__}: "
                f"{side} {contracts}x {ticker} {right} ${option_quote.strike} "
                f"exp={expiry} @ {price_label} "
                f"(classified={action.value} routed={order_type}) "
                f"(mid={option_quote.mid:.2f} spread={spread_pct:.1%})"
            )

            broker_order = await execution_broker.place_option_order(
                symbol=ticker,
                right=right,
                expiry=expiry,
                strike=option_quote.strike,
                qty=contracts,
                side=side,
                order_type=order_type,
                limit_price=broker_limit_price,
                position_intent=position_intent,
            )
            order_id = broker_order.order_id

            await self._publish_order_placed_event(
                ticker=ticker,
                side=side,
                quantity=contracts,
                order_type=order_type,
                order_id=order_id,
                limit_price=broker_limit_price,
                action=action.value,
                leg=leg,
                asset_class="option",
            )

            filled, fill_price = await alpaca_conn.wait_for_fill(order_id, timeout_sec=30)

            if filled:
                slippage = round(fill_price - limit_price, 4)
                trade_id = await self._record_trade_entry(
                    signal=entry_signal,
                    fill_price=fill_price,
                    contracts=contracts,
                    slippage=slippage,
                    leg=leg,
                    structure_plan=structure_plan,
                )
                await self._publish_fill_received_event(
                    ticker=ticker,
                    asset_class="option",
                    side=side,
                    quantity=contracts,
                    fill_price=fill_price,
                    order_id=order_id,
                    trade_id=trade_id,
                    reason="entry_fill",
                    expiry=expiry,
                    strike=option_quote.strike,
                    right=right,
                )
                logger.info(
                    f"Option entry filled: {ticker} {contracts}x @ ${fill_price:.2f} "
                    f"(slippage={slippage:+.4f}, trade_id={trade_id})"
                )
                return OrderResult(
                    success=True,
                    trade_id=trade_id,
                    fill_price=fill_price,
                    contracts=contracts,
                    slippage=slippage,
                    action_taken=action.value,
                    reason="filled",
                    broker_order_id=order_id,
                    requested_qty=contracts,
                    filled_qty=contracts,
                )
            partial_fill_result = await self._record_alpaca_partial_option_fill(
                order_id=order_id,
                requested_contracts=contracts,
                limit_price=limit_price,
                signal=entry_signal,
                leg=leg,
                action_taken=action.value,
                reason="partial_fill_timeout",
                structure_plan=structure_plan,
            )
            if partial_fill_result is not None:
                await execution_broker.cancel_order(order_id)
                return partial_fill_result
            await execution_broker.cancel_order(order_id)

            active_limit_price = limit_price
            active_spread_pct = spread_pct
            timeout_reason = "fill timeout"
            final_broker_order_id = order_id

            if action == OrderAction.PASSIVE_LIMIT:
                refreshed_quote = await self._refresh_alpaca_option_entry_quote(
                    ticker=ticker,
                    option_type=entry_signal.option_type,
                    strike=option_quote.strike,
                    expiry=expiry,
                )
                if (
                    refreshed_quote is not None
                    and refreshed_quote.spread_pct <= _PASSIVE_SPREAD_PCT
                ):
                    active_spread_pct = refreshed_quote.spread_pct
                    active_limit_price = self._compute_limit_price(
                        action=OrderAction.MARKETABLE_LIMIT,
                        mid=refreshed_quote.mid,
                        ask=refreshed_quote.ask,
                        bid=refreshed_quote.bid,
                        direction=signal.direction,
                    )
                    timeout_reason = "fill timeout after repriced limit retry"
                    logger.warning(
                        "Option entry timeout for %s — retrying once with refreshed limit "
                        "(old_spread=%.1f%% new_spread=%.1f%% limit=%.2f)",
                        ticker,
                        spread_pct * 100.0,
                        active_spread_pct * 100.0,
                        active_limit_price,
                    )

                    repriced_order = await execution_broker.place_option_order(
                        symbol=ticker,
                        right=right,
                        expiry=expiry,
                        strike=option_quote.strike,
                        qty=contracts,
                        side=side,
                        order_type="limit",
                        limit_price=active_limit_price,
                        position_intent=position_intent,
                    )
                    repriced_order_id = repriced_order.order_id
                    final_broker_order_id = repriced_order_id

                    await self._publish_order_placed_event(
                        ticker=ticker,
                        side=side,
                        quantity=contracts,
                        order_type="limit",
                        order_id=repriced_order_id,
                        limit_price=active_limit_price,
                        action=f"{action.value}_repriced_limit",
                        leg=leg,
                        asset_class="option",
                    )

                    repriced_filled, repriced_fill_price = await alpaca_conn.wait_for_fill(
                        repriced_order_id, timeout_sec=_PASSIVE_TIMEOUT_SEC
                    )

                    if repriced_filled:
                        slippage = round(repriced_fill_price - active_limit_price, 4)
                        trade_id = await self._record_trade_entry(
                            signal=entry_signal,
                            fill_price=repriced_fill_price,
                            contracts=contracts,
                            slippage=slippage,
                            leg=leg,
                            structure_plan=structure_plan,
                        )
                        await self._publish_fill_received_event(
                            ticker=ticker,
                            asset_class="option",
                            side=side,
                            quantity=contracts,
                            fill_price=repriced_fill_price,
                            order_id=repriced_order_id,
                            trade_id=trade_id,
                            reason="entry_fill_after_reprice",
                            expiry=expiry,
                            strike=option_quote.strike,
                            right=right,
                        )
                        logger.info(
                            f"Option entry filled after repriced passive retry: {ticker} "
                            f"{contracts}x @ ${repriced_fill_price:.2f} "
                            f"(slippage={slippage:+.4f}, trade_id={trade_id})"
                        )
                        return OrderResult(
                            success=True,
                            trade_id=trade_id,
                            fill_price=repriced_fill_price,
                            contracts=contracts,
                            slippage=slippage,
                            action_taken=f"{action.value}_repriced_limit",
                            reason="filled_after_reprice",
                            broker_order_id=repriced_order_id,
                            requested_qty=contracts,
                            filled_qty=contracts,
                        )
                    partial_repriced_fill = await self._record_alpaca_partial_option_fill(
                        order_id=repriced_order_id,
                        requested_contracts=contracts,
                        limit_price=active_limit_price,
                        signal=entry_signal,
                        leg=leg,
                        action_taken=f"{action.value}_repriced_limit",
                        reason="partial_fill_timeout_after_reprice",
                        structure_plan=structure_plan,
                    )
                    if partial_repriced_fill is not None:
                        await execution_broker.cancel_order(repriced_order_id)
                        return partial_repriced_fill

                    await execution_broker.cancel_order(repriced_order_id)

            if self._should_retry_alpaca_option_entry_as_market(action, active_spread_pct):
                logger.warning(
                    f"Option entry timeout for {ticker} — retrying once as market "
                    f"(spread={active_spread_pct:.1%})"
                )

                retry_order = await execution_broker.place_option_order(
                    symbol=ticker,
                    right=right,
                    expiry=expiry,
                    strike=option_quote.strike,
                    qty=contracts,
                    side=side,
                    order_type="market",
                    limit_price=None,
                    position_intent=position_intent,
                )
                retry_order_id = retry_order.order_id

                await self._publish_order_placed_event(
                    ticker=ticker,
                    side=side,
                    quantity=contracts,
                    order_type="market",
                    order_id=retry_order_id,
                    limit_price=None,
                    action=f"{action.value}_retry_market",
                    leg=leg,
                    asset_class="option",
                )

                retry_filled, retry_fill_price = await alpaca_conn.wait_for_fill(
                    retry_order_id, timeout_sec=_RETRY_MARKET_TIMEOUT_SEC
                )

                if retry_filled:
                    slippage = round(retry_fill_price - active_limit_price, 4)
                    trade_id = await self._record_trade_entry(
                        signal=entry_signal,
                        fill_price=retry_fill_price,
                        contracts=contracts,
                        slippage=slippage,
                        leg=leg,
                        structure_plan=structure_plan,
                    )
                    await self._publish_fill_received_event(
                        ticker=ticker,
                        asset_class="option",
                        side=side,
                        quantity=contracts,
                        fill_price=retry_fill_price,
                        order_id=retry_order_id,
                        trade_id=trade_id,
                        reason="entry_fill_after_retry",
                        expiry=expiry,
                        strike=option_quote.strike,
                        right=right,
                    )
                    logger.info(
                        f"Option entry filled after passive->market retry: {ticker} "
                        f"{contracts}x @ ${retry_fill_price:.2f} "
                        f"(slippage={slippage:+.4f}, trade_id={trade_id})"
                    )
                    return OrderResult(
                        success=True,
                        trade_id=trade_id,
                        fill_price=retry_fill_price,
                        contracts=contracts,
                        slippage=slippage,
                        action_taken=f"{action.value}_retry_market",
                        reason="filled_after_retry",
                        broker_order_id=retry_order_id,
                        requested_qty=contracts,
                        filled_qty=contracts,
                    )
                partial_retry_fill = await self._record_alpaca_partial_option_fill(
                    order_id=retry_order_id,
                    requested_contracts=contracts,
                    limit_price=active_limit_price,
                    signal=entry_signal,
                    leg=leg,
                    action_taken=f"{action.value}_retry_market",
                    reason="partial_fill_timeout_after_retry",
                    structure_plan=structure_plan,
                )
                if partial_retry_fill is not None:
                    await execution_broker.cancel_order(retry_order_id)
                    return partial_retry_fill

                await execution_broker.cancel_order(retry_order_id)
                logger.warning(f"Option entry retry timeout for {ticker} — cancelled")
                return OrderResult(
                    success=False,
                    trade_id=None,
                    fill_price=0.0,
                    contracts=0,
                    slippage=0.0,
                    action_taken="cancelled",
                    reason="fill timeout after passive->market retry",
                    broker_order_id=retry_order_id,
                    requested_qty=contracts,
                )

            logger.warning(f"Option entry timeout for {ticker} — cancelled")
            return OrderResult(
                success=False,
                trade_id=None,
                fill_price=0.0,
                contracts=0,
                slippage=0.0,
                action_taken="cancelled",
                reason=timeout_reason,
                broker_order_id=final_broker_order_id,
                requested_qty=contracts,
            )

        except Exception as e:
            logger.error(f"Option execution failed for {ticker}: {e}", exc_info=True)
            return OrderResult(
                success=False,
                trade_id=None,
                fill_price=0.0,
                contracts=0,
                slippage=0.0,
                action_taken="cancelled",
                reason=f"execution error: {e}",
                requested_qty=contracts,
            )

    async def execute_credit_spread_entry(
        self,
        signal: Signal,
        contracts: int,
        short_quote: OptionQuote,
        long_quote: OptionQuote,
        spread_width: float,
        structure_plan: StructuredExecutionPlan | None = None,
    ) -> OrderResult:
        """
        Enter a credit spread: SELL short_quote + BUY long_quote.

        net_credit = short_fill_price - long_fill_price is stored as entry_price.
        Spread metadata (long_strike, spread_width, etc.) is written to signal.fingerprint
        so the monitoring loop can reconstruct both legs.
        """
        if not isinstance(execution_broker, AlpacaBroker):
            return OrderResult(
                success=False,
                trade_id=None,
                fill_price=0.0,
                contracts=0,
                slippage=0.0,
                action_taken="cancelled",
                reason="credit spread entry only supported on Alpaca broker",
                requested_qty=contracts,
            )

        ticker = signal.ticker
        right = "P" if signal.fingerprint.get("expression_type") == "bull_put_spread" else "C"
        expiry = short_quote.expiry
        short_strike = short_quote.strike
        long_strike = long_quote.strike

        net_credit = round(short_quote.bid - long_quote.ask, 4)
        is_alpaca_paper = str(settings.broker or "").strip().lower() == "alpaca" and bool(
            getattr(settings, "is_paper", False)
        )
        net_limit_price = (
            None if is_alpaca_paper else (round(net_credit, 2) if net_credit > 0 else None)
        )

        logger.info(
            "Placing credit spread entry: %s %s-wide %s spread, " "%dx SELL %.2f / BUY %.2f exp=%s",
            ticker,
            spread_width,
            "PUT" if right == "P" else "CALL",
            contracts,
            short_strike,
            long_strike,
            expiry,
        )

        try:
            order = await execution_broker.place_multi_leg_option_order(
                underlying=ticker,
                legs=[
                    {
                        "right": right,
                        "expiry": expiry,
                        "strike": short_strike,
                        "side": "sell",
                        "position_intent": "sell_to_open",
                    },
                    {
                        "right": right,
                        "expiry": expiry,
                        "strike": long_strike,
                        "side": "buy",
                        "position_intent": "buy_to_open",
                    },
                ],
                qty=contracts,
                net_limit_price=net_limit_price,
            )
        except Exception as exc:
            logger.error("Credit spread order placement failed for %s: %s", ticker, exc)
            return OrderResult(
                success=False,
                trade_id=None,
                fill_price=0.0,
                contracts=0,
                slippage=0.0,
                action_taken="cancelled",
                reason=f"broker order error: {exc}",
                requested_qty=contracts,
            )

        order_filled, filled_credit = await alpaca_conn.wait_for_fill(
            order.order_id, timeout_sec=30
        )

        if not order_filled:
            try:
                await execution_broker.cancel_order(order.order_id)
            except Exception:
                pass
            return OrderResult(
                success=False,
                trade_id=None,
                fill_price=0.0,
                contracts=0,
                slippage=0.0,
                action_taken="cancelled",
                reason="credit spread order fill timeout",
                requested_qty=contracts,
            )

        raw_fill_credit = round(
            float(filled_credit or 0.0) or float(getattr(order, "filled_avg_price", 0.0) or 0.0),
            4,
        )
        # Alpaca mleg fills may report credit spreads as a negative average
        # price because the order is entered on the sell side. Normalize to the
        # cash credit received so the DB and monitor use a consistent sign.
        net_credit = round(abs(raw_fill_credit), 4)
        if net_credit <= 0:
            logger.warning(
                "Credit spread net_credit=%.4f <= 0 for %s — debit spread, aborting record",
                net_credit,
                ticker,
            )
            return OrderResult(
                success=False,
                trade_id=None,
                fill_price=0.0,
                contracts=0,
                slippage=0.0,
                action_taken="cancelled",
                reason=f"net_credit={net_credit:.4f} <= 0",
                requested_qty=contracts,
            )

        # Annotate fingerprint so monitoring can reconstruct both legs
        fp = signal.fingerprint or {}
        fp["is_credit_spread"] = True
        fp["credit_spread_right"] = right
        fp["credit_spread_short_strike"] = short_strike
        fp["credit_spread_long_strike"] = long_strike
        fp["credit_spread_spread_width"] = spread_width
        fp["credit_spread_net_credit"] = net_credit
        fp["credit_spread_raw_fill_price"] = raw_fill_credit
        fp["credit_spread_order_id"] = order.order_id
        signal.fingerprint = fp

        entry_signal = replace(
            signal,
            strike=short_strike,
            expiry=expiry,
            dte=short_quote.dte if short_quote.dte >= 0 else signal.dte,
            option_type=OptionType.PUT if right == "P" else OptionType.CALL,
            direction=Direction.SHORT,
        )

        try:
            trade_id = await self._record_trade_entry(
                signal=entry_signal,
                fill_price=net_credit,
                contracts=contracts,
                slippage=0.0,
                leg="options_entry",
                structure_plan=structure_plan,
            )
        except Exception as exc:
            logger.error(
                "CRITICAL: DB record failed for credit spread %s — "
                "broker positions exist but untracked: %s",
                ticker,
                exc,
            )
            return OrderResult(
                success=False,
                trade_id=None,
                fill_price=net_credit,
                contracts=contracts,
                slippage=0.0,
                action_taken="filled_unrecorded",
                reason=f"db_record_failed: {exc}",
                requested_qty=contracts,
            )

        logger.info(
            "Credit spread entry recorded: %s %dx net_credit=%.4f trade_id=%s",
            ticker,
            contracts,
            net_credit,
            trade_id,
        )
        return OrderResult(
            success=True,
            trade_id=trade_id,
            fill_price=net_credit,
            contracts=contracts,
            slippage=0.0,
            action_taken="credit_spread_entry",
            reason="filled",
            broker_order_id=order.order_id,
            requested_qty=contracts,
            filled_qty=contracts,
        )

    async def execute_credit_spread_exit(
        self,
        trade_id: int,
        contracts: int,
        reason: str,
    ) -> OrderResult:
        """
        Close a credit spread: BUY the short leg + SELL the long leg.

        Looks up both leg details from the trade's fingerprint.
        """
        if not isinstance(execution_broker, AlpacaBroker):
            return OrderResult(
                success=False,
                trade_id=trade_id,
                fill_price=0.0,
                contracts=0,
                slippage=0.0,
                action_taken="cancelled",
                reason="credit spread exit only supported on Alpaca broker",
            )

        row = await db.fetchrow(
            """
            SELECT t.instrument_id, i.ticker, t.option_type, t.strike,
                   t.expiry, t.entry_price, t.contracts, t.fingerprint
            FROM trades t
            JOIN instruments i ON t.instrument_id = i.instrument_id
            WHERE t.trade_id = $1 AND t.status = 'open'
            """,
            trade_id,
        )
        if not row:
            return OrderResult(
                success=False,
                trade_id=trade_id,
                fill_price=0.0,
                contracts=0,
                slippage=0.0,
                action_taken="cancelled",
                reason="credit spread trade not found or not open",
            )

        ticker = row["ticker"]
        fp = _trade_fingerprint_dict(row["fingerprint"])
        right = str(fp.get("credit_spread_right") or "P")
        short_strike = float(fp.get("credit_spread_short_strike") or float(row["strike"]))
        long_strike = float(fp.get("credit_spread_long_strike") or 0.0)
        net_credit = float(row["entry_price"] or 0.0)
        expiry = row["expiry"]

        from datetime import date as date_t

        if isinstance(expiry, str):
            expiry = date_t(int(expiry[:4]), int(expiry[4:6]), int(expiry[6:8]))

        short_symbol = AlpacaBroker._build_occ_symbol(ticker, right, expiry, short_strike)
        long_symbol = AlpacaBroker._build_occ_symbol(ticker, right, expiry, long_strike)

        short_qty = 0
        long_qty = 0
        try:
            broker_positions = await execution_broker.get_positions()
            for position in broker_positions:
                symbol = _position_symbol(position)
                qty = _position_qty(position)
                if symbol == short_symbol:
                    short_qty = qty
                elif symbol == long_symbol:
                    long_qty = qty
        except Exception as exc:
            logger.warning(
                "Unable to inspect broker leg state for credit spread exit trade_id=%s: %s",
                trade_id,
                exc,
            )

        short_open = short_qty < 0
        long_open = long_qty > 0

        logger.info(
            "Closing credit spread: %s %dx short=%.2f long=%.2f reason=%s "
            "(short_open=%s long_open=%s)",
            ticker,
            contracts,
            short_strike,
            long_strike,
            reason,
            short_open,
            long_open,
        )

        action_taken = "credit_spread_exit"
        broker_order_id: str | None = None
        realized_pnl: float | None = None
        exit_price: float | None = None

        if short_open and long_open:
            try:
                order = await execution_broker.place_multi_leg_option_order(
                    underlying=ticker,
                    legs=[
                        {
                            "right": right,
                            "expiry": expiry,
                            "strike": short_strike,
                            "side": "buy",
                            "position_intent": "buy_to_close",
                        },
                        {
                            "right": right,
                            "expiry": expiry,
                            "strike": long_strike,
                            "side": "sell",
                            "position_intent": "sell_to_close",
                        },
                    ],
                    qty=contracts,
                    net_limit_price=None,
                )
            except Exception as exc:
                logger.error("Credit spread close order failed for %s: %s", ticker, exc)
                return OrderResult(
                    success=False,
                    trade_id=trade_id,
                    fill_price=0.0,
                    contracts=0,
                    slippage=0.0,
                    action_taken="cancelled",
                    reason=f"broker error: {exc}",
                )

            order_filled, filled_exit_cost = await alpaca_conn.wait_for_fill(
                order.order_id,
                timeout_sec=30,
            )

            if not order_filled:
                try:
                    await execution_broker.cancel_order(order.order_id)
                except Exception:
                    pass
                logger.warning(
                    "Credit spread close order timed out for %s order_id=%s",
                    ticker,
                    order.order_id,
                )
                return OrderResult(
                    success=False,
                    trade_id=trade_id,
                    fill_price=0.0,
                    contracts=0,
                    slippage=0.0,
                    action_taken="cancelled",
                    reason="credit spread exit fill timeout",
                )

            raw_exit_cost = round(
                float(filled_exit_cost or 0.0)
                or float(getattr(order, "filled_avg_price", 0.0) or 0.0),
                4,
            )
            net_exit_cost = abs(raw_exit_cost)
            realized_pnl = round((net_credit - net_exit_cost) * contracts * 100, 2)
            exit_price = round(net_exit_cost, 4)
            broker_order_id = order.order_id
        elif short_open or long_open:
            remaining_is_short = short_open
            remaining_strike = short_strike if remaining_is_short else long_strike
            remaining_side = "buy" if remaining_is_short else "sell"
            remaining_intent = "buy_to_close" if remaining_is_short else "sell_to_close"
            remaining_qty = abs(short_qty) if remaining_is_short else abs(long_qty)
            close_qty = min(max(remaining_qty, 0), contracts) or contracts
            counterpart_symbol = long_symbol if remaining_is_short else short_symbol
            counterpart_intent = "sell_to_close" if remaining_is_short else "buy_to_close"

            logger.warning(
                "Credit spread trade_id=%s is already partially unwound at broker; "
                "closing remaining %s leg only (qty=%s)",
                trade_id,
                "short" if remaining_is_short else "long",
                close_qty,
            )

            try:
                order = await execution_broker.place_option_order(
                    symbol=ticker,
                    right=right,
                    expiry=expiry,
                    strike=remaining_strike,
                    qty=close_qty,
                    side=remaining_side,
                    order_type="market",
                    limit_price=None,
                    position_intent=remaining_intent,
                )
            except Exception as exc:
                logger.error("Credit spread remaining-leg close failed for %s: %s", ticker, exc)
                return OrderResult(
                    success=False,
                    trade_id=trade_id,
                    fill_price=0.0,
                    contracts=0,
                    slippage=0.0,
                    action_taken="cancelled",
                    reason=f"broker error: {exc}",
                )

            order_filled, remaining_fill_price = await alpaca_conn.wait_for_fill(
                order.order_id,
                timeout_sec=30,
            )
            if not order_filled:
                try:
                    await execution_broker.cancel_order(order.order_id)
                except Exception:
                    pass
                return OrderResult(
                    success=False,
                    trade_id=trade_id,
                    fill_price=0.0,
                    contracts=0,
                    slippage=0.0,
                    action_taken="cancelled",
                    reason="credit spread remaining-leg exit fill timeout",
                )

            action_taken = "credit_spread_exit_recovery"
            broker_order_id = order.order_id
            sibling_fill_price = await self._latest_alpaca_close_fill_price(
                option_symbol=counterpart_symbol,
                position_intent=counterpart_intent,
            )
            if sibling_fill_price is not None:
                net_exit_cost = (
                    remaining_fill_price - sibling_fill_price
                    if remaining_is_short
                    else sibling_fill_price - remaining_fill_price
                )
                exit_price = round(net_exit_cost, 4)
                realized_pnl = round((net_credit - net_exit_cost) * close_qty * 100, 2)
            else:
                exit_price = round(float(remaining_fill_price or 0.0), 4)
                realized_pnl = None
        else:
            logger.warning(
                "Credit spread trade_id=%s has no remaining broker legs; attempting DB close from order history",
                trade_id,
            )
            short_close_price = await self._latest_alpaca_close_fill_price(
                option_symbol=short_symbol,
                position_intent="buy_to_close",
            )
            long_close_price = await self._latest_alpaca_close_fill_price(
                option_symbol=long_symbol,
                position_intent="sell_to_close",
            )
            action_taken = "credit_spread_exit_recovery"
            if short_close_price is not None and long_close_price is not None:
                net_exit_cost = short_close_price - long_close_price
                exit_price = round(net_exit_cost, 4)
                realized_pnl = round((net_credit - net_exit_cost) * contracts * 100, 2)
            else:
                exit_price = 0.0
                realized_pnl = None

        try:
            await db.execute(
                """
                UPDATE trades
                SET status = 'closed',
                    exit_time = NOW(),
                    exit_price = $1,
                    actual_pnl = $2,
                    stop_type_hit = $3
                WHERE trade_id = $4
                """,
                exit_price,
                realized_pnl,
                reason,
                trade_id,
            )
        except Exception as exc:
            logger.error("Failed to record credit spread exit for trade_id=%s: %s", trade_id, exc)

        logger.info(
            "Credit spread exit recorded: %s trade_id=%s pnl=$%.2f exit_cost=%.4f",
            ticker,
            trade_id,
            realized_pnl,
            exit_price,
        )
        return OrderResult(
            success=True,
            trade_id=trade_id,
            fill_price=float(exit_price or 0.0),
            contracts=contracts,
            slippage=0.0,
            action_taken=action_taken,
            reason=reason,
            broker_order_id=broker_order_id,
            requested_qty=contracts,
            filled_qty=contracts,
        )

    async def execute_option_exit(
        self,
        trade_id: int,
        contracts: int,
        reason: str,
        is_partial: bool = False,
    ) -> OrderResult:
        """
        Exit an option position via execution_broker (broker-agnostic).

        Partial exits (is_partial=True) record to trade_legs and decrement
        trades.contracts without closing the trade. Full exits mark status='closed'.
        """
        attempt_id: int | None = None
        order_id: str | None = None
        try:
            row = await db.fetchrow(
                """
                SELECT t.instrument_id, i.ticker, t.direction, t.option_type,
                       t.strike, t.expiry, t.entry_price, t.contracts
                FROM trades t
                JOIN instruments i ON t.instrument_id = i.instrument_id
                WHERE t.trade_id = $1 AND t.status = 'open'
                """,
                trade_id,
            )
            if not row:
                return OrderResult(
                    success=False,
                    trade_id=trade_id,
                    fill_price=0.0,
                    contracts=0,
                    slippage=0.0,
                    action_taken="cancelled",
                    reason="trade not found or not open",
                )

            ticker = row["ticker"]
            direction = row["direction"]
            option_type = row["option_type"]
            strike = float(row["strike"])
            expiry = row["expiry"]  # date object from DB

            right = "C" if option_type in ("call", "C") else "P"
            side = "sell" if direction == "long" else "buy"
            position_intent = "sell_to_close" if side == "sell" else "buy_to_close"
            exit_direction = Direction.SHORT if side == "sell" else Direction.LONG
            exit_mode = self._classify_option_exit_mode(reason=reason, is_partial=is_partial)

            from datetime import date as date_t

            if isinstance(expiry, str):
                expiry_date = date_t(int(expiry[:4]), int(expiry[4:6]), int(expiry[6:8]))
            else:
                expiry_date = expiry  # already a date

            quote_context = await self._load_option_exit_quote_context(
                ticker=ticker,
                option_type=option_type,
                strike=strike,
                expiry=expiry_date,
                allow_refresh=exit_mode != "urgent_risk_exit",
            )
            current_quote = quote_context.quote
            current_mid = (
                float(current_quote.mid)
                if current_quote is not None
                else float(row["entry_price"] or 0.0)
            )
            spread_bucket = (
                self._bucket_option_exit_spread(current_quote.spread_pct)
                if current_quote is not None
                else "unknown"
            )
            attempt_plans = self._build_option_exit_attempts(
                exit_mode=exit_mode,
                spread_bucket=spread_bucket,
            )
            initial_target = None
            if (
                current_quote is not None
                and attempt_plans
                and attempt_plans[0].price_style is not None
            ):
                initial_target = self._compute_option_exit_limit_price(
                    price_style=attempt_plans[0].price_style,
                    quote=current_quote,
                    exit_direction=exit_direction,
                )
            exit_attempt_payload = {
                "reason": reason,
                "exit_mode": exit_mode,
                "spread_bucket": spread_bucket,
                "quote_freshness": quote_context.freshness,
                "quote_age_sec": quote_context.age_sec,
                "quote_refresh_count": quote_context.refresh_count,
                "initial_exit_price_target": initial_target,
                "planned_exit_path": [plan.path_label for plan in attempt_plans],
                "requested_qty": contracts,
            }
            attempt_id = await self._create_exit_attempt(
                trade_id=trade_id,
                ticker=ticker,
                asset_class="option",
                requested_qty=contracts,
                broker_order_id=None,
                reference_price=current_mid,
                reason=reason,
                payload_extra=exit_attempt_payload,
            )
            logger.info(
                "Preparing option exit: %s %sx %s %s $%s "
                "(reason=%s, trade_id=%s, partial=%s, mode=%s, spread_bucket=%s, quote=%s)",
                side,
                contracts,
                ticker,
                right,
                strike,
                reason,
                trade_id,
                is_partial,
                exit_mode,
                spread_bucket,
                quote_context.freshness,
            )

            allow_stale_profit_harvest_quote = (
                current_quote is not None
                and quote_context.freshness == "stale"
                and exit_mode == "profit_harvest_exit"
            )
            if allow_stale_profit_harvest_quote:
                logger.warning(
                    "Proceeding with stale live option quote for profit harvest exit: "
                    "trade_id=%s ticker=%s age=%.2fs reason=%s",
                    trade_id,
                    ticker,
                    float(quote_context.age_sec or 0.0),
                    reason,
                )

            if (
                current_quote is not None
                and quote_context.freshness == "stale"
                and exit_mode not in {"urgent_risk_exit", "profit_harvest_exit"}
            ):
                current_quote = None

            if current_quote is None and exit_mode != "urgent_risk_exit":
                final_reason = f"no fresh option quote for {exit_mode} ({reason})"
                await self._finalize_exit_attempt(
                    attempt_id,
                    trade_id=trade_id,
                    broker_order_id=None,
                    status="cancelled",
                    requested_qty=contracts,
                    filled_qty=0,
                    fill_price=0.0,
                    slippage=0.0,
                    reason=final_reason,
                    payload_extra={
                        "escalated": False,
                        "retry_count": 0,
                        "timeout_count": 0,
                        "final_execution_path": "quote_refresh_failed",
                    },
                )
                return OrderResult(
                    success=False,
                    trade_id=trade_id,
                    fill_price=0.0,
                    contracts=contracts,
                    slippage=0.0,
                    action_taken="cancelled",
                    reason=final_reason,
                    requested_qty=contracts,
                )

            order_ids: list[str] = []
            path_steps: list[str] = []
            timeout_count = 0
            current_spread_bucket = spread_bucket
            current_quote_freshness = quote_context.freshness
            retries_used = 0
            final_fill_price = 0.0
            final_reference_price = current_mid

            index = 0
            while index < len(attempt_plans):
                plan = attempt_plans[index]

                # Defense-in-depth: re-check the EOD gate at execution time.
                # The fallback was appended at builder time based on minutes-to-
                # close, but by the time we reach this attempt (after limit
                # timeouts, ~40-90s later) the market may have closed or moved
                # outside the configured window. Skipping a stale fallback is
                # safer than firing a post-close market order.
                if plan.path_label == "market_eod_fallback":
                    eod_window = int(
                        settings.option_exit_execution.profit_harvest_eod_market_fallback_minutes_to_close
                    )
                    try:
                        minutes_to_close = market_clock.minutes_until_close(market_clock.now_et())
                    except Exception as exc:
                        logger.debug(
                            "EOD fallback skipped at exec time — clock unavailable: %s",
                            exc,
                        )
                        minutes_to_close = None
                    if minutes_to_close is None or not (0 <= minutes_to_close <= eod_window):
                        logger.debug(
                            "EOD fallback skipped at exec time — minutes_to_close=%s outside window=%s",
                            minutes_to_close,
                            eod_window,
                        )
                        index += 1
                        continue

                if plan.order_type == "limit" and current_quote is None:
                    market_fallback_idx = next(
                        (
                            candidate_idx
                            for candidate_idx in range(index, len(attempt_plans))
                            if attempt_plans[candidate_idx].order_type == "market"
                        ),
                        None,
                    )
                    if market_fallback_idx is None:
                        break
                    index = market_fallback_idx
                    plan = attempt_plans[index]

                limit_price = None
                if plan.order_type == "limit":
                    assert current_quote is not None
                    limit_price = self._compute_option_exit_limit_price(
                        price_style=plan.price_style or "passive_mid",
                        quote=current_quote,
                        exit_direction=exit_direction,
                    )
                    final_reference_price = float(current_quote.mid)

                try:
                    broker_order = await execution_broker.place_option_order(
                        symbol=ticker,
                        right=right,
                        expiry=expiry_date,
                        strike=strike,
                        qty=contracts,
                        side=side,
                        order_type=plan.order_type,
                        limit_price=limit_price,
                        position_intent=position_intent,
                    )
                except httpx.HTTPStatusError as http_err:
                    if http_err.response.status_code == 422 and side in ("sell", "buy_to_close"):
                        # 422 on a close order means Alpaca doesn't have this position
                        # (expired, already settled, or paper-trading quirk).
                        # Mark the trade closed at current mid so it doesn't loop forever.
                        phantom_price = (
                            current_mid if current_mid > 0 else float(row["entry_price"] or 0.0)
                        )
                        logger.warning(
                            "422 on close order — phantom position: trade_id=%s %s %s $%s exp=%s "
                            "Closing DB record at price=%.2f (broker has no position).",
                            trade_id,
                            ticker,
                            right,
                            strike,
                            expiry_date,
                            phantom_price,
                        )
                        if not is_partial:
                            await self._record_trade_exit(
                                trade_id, phantom_price, contracts, reason
                            )
                        return OrderResult(
                            success=True,
                            trade_id=trade_id,
                            fill_price=phantom_price,
                            contracts=contracts,
                            slippage=0.0,
                            action_taken="phantom_close",
                            reason=f"422_phantom_position:{reason}",
                            broker_order_id=None,
                            requested_qty=contracts,
                            filled_qty=contracts,
                        )
                    raise
                order_id = broker_order.order_id
                order_ids.append(order_id)
                path_steps.append(plan.path_label)

                await self._publish_order_placed_event(
                    ticker=ticker,
                    side=side,
                    quantity=contracts,
                    order_type=plan.order_type,
                    order_id=order_id,
                    limit_price=limit_price,
                    action=plan.path_label,
                    leg="partial_exit" if is_partial else "full_exit",
                    asset_class="option",
                    reason=reason,
                )

                logger.info(
                    "Placing option exit step %s/%s: %s %sx %s %s $%s "
                    "@ %s%s (mode=%s reason=%s trade_id=%s)",
                    index + 1,
                    len(attempt_plans),
                    side,
                    contracts,
                    ticker,
                    right,
                    strike,
                    plan.order_type,
                    f" limit={limit_price:.2f}" if limit_price is not None else "",
                    exit_mode,
                    reason,
                    trade_id,
                )

                if isinstance(execution_broker, AlpacaBroker):
                    filled, fill_price = await alpaca_conn.wait_for_fill(
                        order_id,
                        timeout_sec=plan.timeout_sec,
                    )
                else:
                    filled, fill_price = True, final_reference_price

                if filled:
                    final_fill_price = fill_price
                    break

                timeout_count += 1
                retries_used = timeout_count
                await execution_broker.cancel_order(order_id)
                logger.warning(
                    "Option exit step timed out: trade_id=%s ticker=%s step=%s mode=%s",
                    trade_id,
                    ticker,
                    plan.path_label,
                    exit_mode,
                )

                if (
                    index + 1 < len(attempt_plans)
                    and attempt_plans[index + 1].order_type != "market"
                ):
                    prior_quote = current_quote
                    refreshed_context = await self._load_option_exit_quote_context(
                        ticker=ticker,
                        option_type=option_type,
                        strike=strike,
                        expiry=expiry_date,
                        allow_refresh=True,
                    )
                    if refreshed_context.quote is not None:
                        current_quote = refreshed_context.quote
                        current_spread_bucket = self._bucket_option_exit_spread(
                            current_quote.spread_pct
                        )
                    elif prior_quote is not None:
                        logger.warning(
                            "Option exit quote refresh unavailable after timeout: "
                            "trade_id=%s ticker=%s step=%s freshness=%s; "
                            "reusing last quote for next step",
                            trade_id,
                            ticker,
                            plan.path_label,
                            refreshed_context.freshness,
                        )
                        current_quote = prior_quote
                    else:
                        current_quote = None
                    current_quote_freshness = refreshed_context.freshness
                index += 1

            if final_fill_price > 0:
                slippage = round(final_fill_price - final_reference_price, 4)
                fill_price = final_fill_price
                filled = True
            else:
                fill_price = 0.0
                slippage = 0.0
                filled = False

            if filled:
                realized_pnl = _realized_leg_pnl(
                    entry_price=float(row["entry_price"] or 0.0),
                    exit_price=fill_price,
                    quantity=contracts,
                    direction=direction,
                    multiplier=_trade_pnl_multiplier(option_type),
                )
                if is_partial:
                    recorded = await self._record_partial_exit(
                        trade_id, fill_price, contracts, reason
                    )
                else:
                    recorded = await self._record_trade_exit(
                        trade_id, fill_price, contracts, reason
                    )

                # Track execution quality on exits too
                await fill_tracker.record_fill(
                    trade_id=trade_id,
                    expected_fill=final_reference_price,
                    actual_fill=fill_price,
                )

                if not recorded:
                    await self._finalize_exit_attempt(
                        attempt_id,
                        trade_id=trade_id,
                        broker_order_id=order_id,
                        status="filled",
                        requested_qty=contracts,
                        filled_qty=contracts,
                        fill_price=fill_price,
                        slippage=slippage,
                        reason=f"filled but DB sync failed ({reason})",
                        payload_extra={
                            "exit_mode": exit_mode,
                            "spread_bucket": current_spread_bucket,
                            "quote_freshness": current_quote_freshness,
                            "escalated": len(path_steps) > 1,
                            "retry_count": retries_used,
                            "timeout_count": timeout_count,
                            "final_execution_path": "->".join(path_steps) or "market",
                            "order_ids": order_ids,
                        },
                    )
                    logger.error(
                        "Option exit filled but trade persistence failed: trade_id=%s order_id=%s reason=%s",
                        trade_id,
                        order_id,
                        reason,
                    )
                    return OrderResult(
                        success=False,
                        trade_id=trade_id,
                        fill_price=fill_price,
                        contracts=contracts,
                        slippage=slippage,
                        action_taken="->".join(path_steps) or "market",
                        reason=f"exit filled but DB sync failed ({reason})",
                        broker_order_id=order_id,
                        requested_qty=contracts,
                        filled_qty=contracts,
                    )

                await self._finalize_exit_attempt(
                    attempt_id,
                    trade_id=trade_id,
                    broker_order_id=order_id,
                    status="filled",
                    requested_qty=contracts,
                    filled_qty=contracts,
                    fill_price=fill_price,
                    slippage=slippage,
                    reason=f"filled ({reason})",
                    payload_extra={
                        "exit_mode": exit_mode,
                        "spread_bucket": current_spread_bucket,
                        "quote_freshness": current_quote_freshness,
                        "quote_age_sec": quote_context.age_sec,
                        "escalated": len(path_steps) > 1,
                        "retry_count": retries_used,
                        "timeout_count": timeout_count,
                        "final_execution_path": "->".join(path_steps) or "market",
                        "order_ids": order_ids,
                    },
                )
                if isinstance(execution_broker, AlpacaBroker):
                    await self._publish_fill_received_event(
                        ticker=ticker,
                        asset_class="option",
                        side=side,
                        quantity=contracts,
                        fill_price=fill_price,
                        order_id=order_id,
                        trade_id=trade_id,
                        reason=reason,
                        is_partial=is_partial,
                        realized_pnl=realized_pnl,
                        expiry=expiry_date,
                        strike=strike,
                        right=right,
                    )
                logger.info(
                    f"Option exit filled: {ticker} {contracts}x @ ${fill_price:.2f} "
                    f"(reason={reason}, slippage={slippage:+.4f})"
                )
                return OrderResult(
                    success=True,
                    trade_id=trade_id,
                    fill_price=fill_price,
                    contracts=contracts,
                    slippage=slippage,
                    action_taken="->".join(path_steps) or "market",
                    reason=f"exit filled ({reason})",
                    broker_order_id=order_id,
                    requested_qty=contracts,
                    filled_qty=contracts,
                )
            else:
                await execution_broker.cancel_order(order_id)
                await self._finalize_exit_attempt(
                    attempt_id,
                    trade_id=trade_id,
                    broker_order_id=order_id,
                    status="cancelled",
                    requested_qty=contracts,
                    filled_qty=0,
                    fill_price=0.0,
                    slippage=0.0,
                    reason=f"exit timeout ({reason})",
                    payload_extra={
                        "exit_mode": exit_mode,
                        "spread_bucket": current_spread_bucket,
                        "quote_freshness": current_quote_freshness,
                        "quote_age_sec": quote_context.age_sec,
                        "escalated": len(path_steps) > 1,
                        "retry_count": retries_used,
                        "timeout_count": timeout_count,
                        "final_execution_path": "->".join(path_steps) or "unfilled",
                        "order_ids": order_ids,
                    },
                )
                logger.warning(f"Option exit timeout for {ticker} trade_id={trade_id}")
                return OrderResult(
                    success=False,
                    trade_id=trade_id,
                    fill_price=0.0,
                    contracts=contracts,
                    slippage=0.0,
                    action_taken="cancelled",
                    reason=f"exit timeout ({reason})",
                    broker_order_id=order_id,
                    requested_qty=contracts,
                )

        except Exception as e:
            await self._finalize_exit_attempt(
                attempt_id,
                trade_id=trade_id,
                broker_order_id=order_id,
                status="failed",
                requested_qty=contracts,
                filled_qty=0,
                fill_price=0.0,
                slippage=0.0,
                reason=f"exit error: {e}",
                payload_extra={
                    "exit_mode": self._classify_option_exit_mode(
                        reason=reason, is_partial=is_partial
                    ),
                    "final_execution_path": "error",
                },
            )
            logger.error(f"Option exit failed for trade_id={trade_id}: {e}", exc_info=True)
            return OrderResult(
                success=False,
                trade_id=trade_id,
                fill_price=0.0,
                contracts=0,
                slippage=0.0,
                action_taken="cancelled",
                reason=f"exit error: {e}",
                requested_qty=contracts,
            )

    async def _record_partial_exit(
        self,
        trade_id: int,
        exit_price: float,
        contracts: int,
        reason: str,
    ) -> bool:
        """
        Record a partial exit:
        1. Insert into trade_legs.
        2. Decrement trades.contracts.
        3. If contracts remaining == 0, close the trade (status='closed').
        """
        try:
            fill_time = datetime.now(UTC)
            # Insert exit leg
            await db.execute(
                """
                INSERT INTO trade_legs (
                    trade_id, leg_type, fill_time, fill_price, contracts, order_type
                ) VALUES ($1, $2, $3, $4, $5, $6)
                """,
                trade_id,
                "partial_exit",
                fill_time,
                exit_price,
                contracts,
                _trade_leg_order_type(reason),
            )

            # Decrement contracts and close if zero
            remaining = await db.fetchval(
                """
                UPDATE trades
                SET contracts = contracts - $1
                WHERE trade_id = $2
                RETURNING contracts
                """,
                contracts,
                trade_id,
            )

            if remaining is not None and remaining <= 0:
                actual_pnl = await _compute_trade_realized_pnl(trade_id)
                await db.execute(
                    """
                    UPDATE trades SET status = $1, exit_time = $2, exit_price = $3,
                                      actual_pnl = $4, stop_type_hit = $5
                    WHERE trade_id = $6
                    """,
                    TradeStatus.CLOSED.value,
                    fill_time,
                    exit_price,
                    actual_pnl or 0.0,
                    reason,
                    trade_id,
                )
                logger.info(f"Trade fully exited via partial exits: trade_id={trade_id}")
            else:
                logger.info(
                    f"Partial exit recorded: trade_id={trade_id} "
                    f"contracts_exited={contracts} remaining={remaining} reason={reason}"
                )
            return True
        except Exception as e:
            logger.error(f"Failed to record partial exit for trade_id={trade_id}: {e}")
            return False

    async def _create_exit_attempt(
        self,
        *,
        trade_id: int,
        ticker: str,
        asset_class: str,
        requested_qty: int,
        broker_order_id: str | None,
        reference_price: float | None,
        reason: str,
        payload_extra: dict | None = None,
    ) -> int | None:
        """Best-effort order_attempts insert for broker exits."""
        try:
            payload = {
                "reason": reason,
                "requested_qty": requested_qty,
                "broker_order_id": broker_order_id,
            }
            if payload_extra:
                payload.update(payload_extra)
            return await db.fetchval(
                """
                INSERT INTO order_attempts (
                    trade_id, ticker, broker_order_id, action, asset_class,
                    status, requested_qty, limit_price, reason, payload
                ) VALUES (
                    $1, $2, $3, $4, $5, $6, $7, $8, $9, $10::jsonb
                )
                RETURNING attempt_id
                """,
                trade_id,
                ticker,
                broker_order_id,
                "exit",
                asset_class,
                "pending",
                requested_qty,
                reference_price,
                reason,
                json.dumps(payload),
            )
        except Exception as exc:
            logger.warning(
                "Failed to create exit order_attempt for trade_id=%s order_id=%s: %s",
                trade_id,
                broker_order_id,
                exc,
            )
            return None

    async def _finalize_exit_attempt(
        self,
        attempt_id: int | None,
        *,
        trade_id: int,
        broker_order_id: str | None,
        status: str,
        requested_qty: int,
        filled_qty: int,
        fill_price: float,
        slippage: float,
        reason: str,
        payload_extra: dict | None = None,
    ) -> None:
        """Best-effort order_attempts update for broker exits."""
        if attempt_id is None:
            return
        try:
            payload = {
                "requested_qty": requested_qty,
                "filled_qty": filled_qty,
                "fill_price": fill_price if fill_price > 0 else None,
                "slippage": slippage,
                "result_reason": reason,
            }
            if payload_extra:
                payload.update(payload_extra)
            await db.execute(
                """
                UPDATE order_attempts
                SET trade_id = $1,
                    broker_order_id = $2,
                    status = $3,
                    filled_qty = $4,
                    fill_price = $5,
                    reason = $6,
                    payload = COALESCE(payload, '{}'::jsonb) || $7::jsonb,
                    updated_at = $8
                WHERE attempt_id = $9
                """,
                trade_id,
                broker_order_id,
                status,
                filled_qty,
                fill_price if fill_price > 0 else None,
                reason,
                json.dumps(payload),
                datetime.now(UTC),
                attempt_id,
            )
        except Exception as exc:
            logger.warning(
                "Failed to finalize exit order_attempt attempt_id=%s trade_id=%s: %s",
                attempt_id,
                trade_id,
                exc,
            )

    # ================================================================
    # Stock execution via execution_broker (broker-agnostic)
    # ================================================================

    async def execute_stock_entry(
        self,
        signal: Signal,
        shares: int,
        current_price: float,
    ) -> OrderResult:
        """
        Execute a stock entry via execution_broker (broker-agnostic).

        Uses market orders for simplicity — paper trading has no real slippage.
        Records trade in DB with option_contract set to "STOCK".
        """
        ticker = signal.ticker
        side = "buy" if signal.direction == Direction.LONG else "sell"

        try:
            logger.info(
                f"Placing stock entry via {execution_broker.__class__.__name__}: "
                f"{side} {shares} {ticker} @ market (est ${current_price:.2f})"
            )

            broker_order = await execution_broker.place_order(
                symbol=ticker,
                qty=shares,
                side=side,
                order_type="market",
                time_in_force="day",
            )
            order_id = broker_order.order_id

            await self._publish_order_placed_event(
                ticker=ticker,
                side=side,
                quantity=shares,
                order_type="market",
                order_id=order_id,
                limit_price=current_price,
                action="market",
                leg="stock_entry",
                asset_class="stock",
            )

            if isinstance(execution_broker, AlpacaBroker):
                filled, fill_price = await alpaca_conn.wait_for_fill(order_id, timeout_sec=30)
            else:
                # IBKR and other brokers — simplified synchronous assumption for paper mode
                filled, fill_price = True, current_price

            if filled:
                slippage = round(fill_price - current_price, 4)

                # Record in DB — use "STOCK" as option_contract for stock trades
                trade_id = await self._record_stock_trade(
                    signal=signal,
                    fill_price=fill_price,
                    shares=shares,
                    slippage=slippage,
                    alpaca_order_id=order_id,
                )
                if isinstance(execution_broker, AlpacaBroker):
                    await self._publish_fill_received_event(
                        ticker=ticker,
                        asset_class="stock",
                        side=side,
                        quantity=shares,
                        fill_price=fill_price,
                        order_id=order_id,
                        trade_id=trade_id,
                        reason="stock_entry_fill",
                    )

                logger.info(
                    f"Stock entry filled: {ticker} {shares}sh @ ${fill_price:.2f} "
                    f"(slippage={slippage:+.4f}, trade_id={trade_id})"
                )
                return OrderResult(
                    success=True,
                    trade_id=trade_id,
                    fill_price=fill_price,
                    contracts=shares,
                    slippage=slippage,
                    action_taken="market",
                    reason="filled",
                    broker_order_id=order_id,
                    requested_qty=shares,
                    filled_qty=shares,
                )
            else:
                await execution_broker.cancel_order(order_id)
                logger.warning(f"Stock entry timeout for {ticker} — cancelled")
                return OrderResult(
                    success=False,
                    trade_id=None,
                    fill_price=0.0,
                    contracts=0,
                    slippage=0.0,
                    action_taken="cancelled",
                    reason="fill timeout",
                    broker_order_id=order_id,
                    requested_qty=shares,
                )

        except Exception as e:
            logger.error(f"Stock entry failed for {ticker}: {e}", exc_info=True)
            return OrderResult(
                success=False,
                trade_id=None,
                fill_price=0.0,
                contracts=0,
                slippage=0.0,
                action_taken="cancelled",
                reason=f"execution error: {e}",
                requested_qty=shares,
            )

    async def execute_stock_exit(
        self,
        trade_id: int,
    ) -> OrderResult:
        """Exit a stock position via execution_broker (broker-agnostic)."""
        attempt_id: int | None = None
        order_id: str | None = None
        try:
            row = await db.fetchrow(
                """
                SELECT t.instrument_id, i.ticker, t.direction, t.entry_price,
                       t.contracts as shares
                FROM trades t
                JOIN instruments i ON t.instrument_id = i.instrument_id
                WHERE t.trade_id = $1 AND t.status = 'open'
                """,
                trade_id,
            )

            if not row:
                return OrderResult(
                    success=False,
                    trade_id=trade_id,
                    fill_price=0.0,
                    contracts=0,
                    slippage=0.0,
                    action_taken="cancelled",
                    reason="trade not found or not open",
                )

            ticker = row["ticker"]
            shares = row["shares"]
            side = "sell" if row["direction"] == "long" else "buy"

            broker_order = await execution_broker.place_order(
                symbol=ticker,
                qty=shares,
                side=side,
                order_type="market",
                time_in_force="day",
            )
            order_id = broker_order.order_id
            attempt_id = await self._create_exit_attempt(
                trade_id=trade_id,
                ticker=ticker,
                asset_class="stock",
                requested_qty=shares,
                broker_order_id=order_id,
                reference_price=float(row["entry_price"] or 0.0),
                reason="stock_exit",
            )
            await self._publish_order_placed_event(
                ticker=ticker,
                side=side,
                quantity=shares,
                order_type="market",
                order_id=order_id,
                limit_price=None,
                action="market",
                leg="stock_exit",
                asset_class="stock",
                reason="stock_exit",
            )

            if isinstance(execution_broker, AlpacaBroker):
                filled, fill_price = await alpaca_conn.wait_for_fill(order_id, timeout_sec=30)
            else:
                filled, fill_price = True, float(row["entry_price"])

            if filled:
                slippage = round(fill_price - float(row["entry_price"]), 4)
                realized_pnl = _realized_leg_pnl(
                    entry_price=float(row["entry_price"] or 0.0),
                    exit_price=fill_price,
                    quantity=int(shares or 0),
                    direction=row["direction"],
                    multiplier=1,
                )
                recorded = await self._record_trade_exit(trade_id, fill_price, shares, "stock_exit")

                if not recorded:
                    await self._finalize_exit_attempt(
                        attempt_id,
                        trade_id=trade_id,
                        broker_order_id=order_id,
                        status="filled",
                        requested_qty=shares,
                        filled_qty=shares,
                        fill_price=fill_price,
                        slippage=slippage,
                        reason="filled but DB sync failed (stock_exit)",
                    )
                    logger.error(
                        "Stock exit filled but trade persistence failed: trade_id=%s order_id=%s",
                        trade_id,
                        order_id,
                    )
                    return OrderResult(
                        success=False,
                        trade_id=trade_id,
                        fill_price=fill_price,
                        contracts=shares,
                        slippage=slippage,
                        action_taken="market",
                        reason="exit filled but DB sync failed (stock_exit)",
                        broker_order_id=order_id,
                        requested_qty=shares,
                        filled_qty=shares,
                    )

                await self._finalize_exit_attempt(
                    attempt_id,
                    trade_id=trade_id,
                    broker_order_id=order_id,
                    status="filled",
                    requested_qty=shares,
                    filled_qty=shares,
                    fill_price=fill_price,
                    slippage=slippage,
                    reason="filled",
                )
                if isinstance(execution_broker, AlpacaBroker):
                    await self._publish_fill_received_event(
                        ticker=ticker,
                        asset_class="stock",
                        side=side,
                        quantity=int(shares or 0),
                        fill_price=fill_price,
                        order_id=order_id,
                        trade_id=trade_id,
                        reason="stock_exit",
                        realized_pnl=realized_pnl,
                    )
                logger.info(f"Stock exit filled: {ticker} {shares}sh @ ${fill_price:.2f}")
                return OrderResult(
                    success=True,
                    trade_id=trade_id,
                    fill_price=fill_price,
                    contracts=shares,
                    slippage=slippage,
                    action_taken="market",
                    reason="exit filled",
                    broker_order_id=order_id,
                    requested_qty=shares,
                    filled_qty=shares,
                )
            else:
                await execution_broker.cancel_order(order_id)
                await self._finalize_exit_attempt(
                    attempt_id,
                    trade_id=trade_id,
                    broker_order_id=order_id,
                    status="cancelled",
                    requested_qty=shares,
                    filled_qty=0,
                    fill_price=0.0,
                    slippage=0.0,
                    reason="exit timeout",
                )
                return OrderResult(
                    success=False,
                    trade_id=trade_id,
                    fill_price=0.0,
                    contracts=shares,
                    slippage=0.0,
                    action_taken="cancelled",
                    reason="exit timeout",
                    broker_order_id=order_id,
                    requested_qty=shares,
                )

        except Exception as e:
            await self._finalize_exit_attempt(
                attempt_id,
                trade_id=trade_id,
                broker_order_id=order_id,
                status="failed",
                requested_qty=0,
                filled_qty=0,
                fill_price=0.0,
                slippage=0.0,
                reason=f"exit error: {e}",
            )
            logger.error(f"Stock exit failed for trade_id={trade_id}: {e}", exc_info=True)
            return OrderResult(
                success=False,
                trade_id=trade_id,
                fill_price=0.0,
                contracts=0,
                slippage=0.0,
                action_taken="cancelled",
                reason=f"exit error: {e}",
                requested_qty=0,
            )

    async def _record_stock_trade(
        self,
        signal: Signal,
        fill_price: float,
        shares: int,
        slippage: float,
        alpaca_order_id: str = "",
    ) -> int | None:
        """Record a stock trade in the trades table."""
        try:
            instrument_id = await self._resolve_trade_instrument_id(signal)
            trade_id = await db.fetchval(
                """
                INSERT INTO trades (
                    instrument_id, option_contract, direction, option_type,
                    strike, expiry, dte_at_entry, entry_time, entry_price,
                    contracts, planned_risk, slippage_entry, status,
                    regime, ml_confidence, alpha_score, fingerprint, vix_at_entry
                ) VALUES (
                    $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13,
                    $14, $15, $16, $17, $18
                )
                RETURNING trade_id
                """,
                instrument_id,
                f"STOCK:{signal.ticker}:{alpaca_order_id[:8]}",
                signal.direction.value,
                "stk",  # Not an option — VARCHAR(4) limit
                fill_price,  # Use fill_price as "strike" for stocks
                None,  # No expiry for stocks
                0,  # No DTE for stocks
                datetime.now(UTC),
                fill_price,
                shares,
                signal.risk_score,
                slippage,
                TradeStatus.OPEN.value,
                signal.regime.value if signal.regime else "unknown",
                signal.ml_confidence,
                signal.alpha_score,
                json.dumps(signal.fingerprint) if signal.fingerprint else "{}",
                signal.vix_at_entry or None,
            )
            logger.info(f"Recorded stock trade: trade_id={trade_id} {signal.ticker} {shares}sh")
            return trade_id
        except Exception as e:
            # Re-raise so execute_stock_entry returns success=False rather than
            # success=True with trade_id=None — prevents an unmonitored broker position.
            logger.error(
                f"CRITICAL: DB record failed for {signal.ticker} stock fill — "
                f"broker position exists but is untracked. Manual check required. Error: {e}"
            )
            raise

    @property
    def pending_count(self) -> int:
        """Number of orders currently pending fill."""
        return len(self._pending_orders)


# ---- Singleton ----
order_manager = OrderManager()


def _serialize_plain_data(value):
    if is_dataclass(value):
        return _serialize_plain_data(asdict(value))
    if isinstance(value, dict):
        return {str(key): _serialize_plain_data(raw) for key, raw in value.items()}
    if isinstance(value, list | tuple):
        return [_serialize_plain_data(item) for item in value]
    if isinstance(value, datetime | date):
        return value.isoformat()
    return value
