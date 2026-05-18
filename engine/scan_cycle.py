from __future__ import annotations

import asyncio
import csv
import json
import logging
import math
import re
import time
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from config.settings import settings
from core.clock import market_clock
from core.events import EventType, event_bus
from core.models import (
    Bar,
    Direction,
    OptionExposure,
    OptionQuote,
    OptionType,
    Regime,
    Signal,
    Timeframe,
)
from data.execution import execution_broker
from data.historical import backfill
from data.market import market_data_provider
from db.connection import db
from engine.early_momentum import (
    EarlyMomentumCandidate,
    EarlyMomentumCandidateInput,
    append_shadow_event_row,
    build_shadow_event_row,
    evaluate_early_momentum_candidate,
    merge_orb_result,
)
from engine.hmc_evaluator import HMCContext, HMCDecision, HMCEvaluator
from engine.intraday_session_regime import (
    classify_intraday_session_regime,
    resolve_intraday_session_regime_size_multiplier,
)
from engine.intraday_trigger import detect_orb_trigger
from engine.mega_cap_override_tracker import persist_mega_cap_same_bar_override_pass
from engine.near_miss import persist_same_bar_bearish_near_miss, persist_stale_call_near_miss
from engine.sector_heat import (
    SectorBasket,
    SectorHeatResult,
    SectorMemberSnapshot,
    rank_hot_sectors,
)
from engine.trade_expression import annotate_signal_with_trade_expression
from engine.whale_engine import whale_engine
from engines.index_reaction.gamma_regime import build_gamma_snapshot_from_uw, classify_gamma_regime
from engines.options.direction import DirectionEngine
from engines.options.models import INDEX_ETF_TICKERS, MEGA_CAP_TICKERS, FilterThresholds, MarketBias
from engines.options.scanning import (
    compute_hv as _compute_hv,
)
from engines.options.scanning import (
    compute_option_economics_metrics as _compute_option_economics_metrics,
)
from engines.options.scanning import (
    infer_option_setup_type as _infer_option_setup_type,
)
from engines.options.scanning import (
    veto_reason_for_option_economics as _veto_reason_for_option_economics,
)
from execution.models import ExecutionIntent, StructuredExecutionLegPlan, StructuredExecutionPlan
from execution.order_manager import order_manager
from execution.pyramid_manager import pyramid_manager
from execution.reconciliation import broker_identity
from execution.service import execution_service
from execution.stop_manager import stop_manager
from features.technical import compute_confirming_indicators, compute_technical_features
from monitoring.service_health import monitoring_state
from monitoring.telegram_alerts import telegram_alerter
from risk.portfolio_risk import (
    OpenPosition,
    build_option_exposure,
    portfolio_risk,
    required_option_greek_fields,
)
from risk.position_sizer import (
    OPTIONS_MULTIPLIER,
    calculate_credit_spread_size,
    calculate_position_size,
    max_premium_check,
)
from services.unusual_whales_client import unusual_whales
from services.uw_parsers import coerce_float as _coerce_optional_float
from strategy.ai_verdict import AIVerdictResult, ai_verdict, is_ai_trade_approved
from strategy.macro_filter import macro_filter
from strategy.minervini_filter import check_stage2, check_stage4
from strategy.options_policy import (
    OptionsModePolicy,
    is_aggressive_paper_options_mode,
    resolve_options_policy,
)
from strategy.portfolio_constructor import portfolio_constructor
from strategy.regime_classifier import regime_classifier
from strategy.signal_gate import signal_gate
from strategy.whale_filter import classify_market_tide_bias, evaluate_primary_flow_signal

_scan_cycle_lock = asyncio.Lock()
_READINESS_MAX_BAR_AGE_DAYS = 10
_LIVE_SCAN_WARMUP_BUDGET_SEC = 20
_LIVE_SCAN_WARMUP_CONCURRENCY = 4
_LIVE_SCAN_ELIGIBLE_TICKER_RE = re.compile(r"^[A-Z]{1,5}(?:\.[A-Z])?$")
_NON_OPTIONABLE_FIVE_CHAR_SUFFIXES = frozenset({"R", "U", "W"})
_UW_PHASE2_PREP_DIR = (
    Path(__file__).resolve().parent.parent / "data" / "research" / "uw_next_session_prep"
)
_UW_PHASE2_EARLY_SESSION_MAX_MIN = 120
logger = logging.getLogger(__name__)
_EARLY_SECTOR_BASKETS = (
    SectorBasket(
        name="semiconductors",
        etf="SMH",
        members=(
            "SMH",
            "SOXX",
            "SOXL",
            "NVDA",
            "AMD",
            "INTC",
            "MU",
            "AVGO",
            "ASML",
            "ARM",
            "QCOM",
            "TSM",
        ),
    ),
    SectorBasket(
        name="mega_cap_tech",
        etf="XLK",
        members=("QQQ", "XLK", "AAPL", "MSFT", "NVDA", "META", "GOOGL", "AMZN"),
    ),
    SectorBasket(
        name="financials",
        etf="XLF",
        members=("XLF", "JPM", "GS", "BAC", "MS", "C"),
    ),
    SectorBasket(
        name="energy",
        etf="XLE",
        members=("XLE", "XOM", "CVX", "COP"),
    ),
)
_EARLY_SECTOR_TICKER_TO_BASKET = {
    symbol: basket.name for basket in _EARLY_SECTOR_BASKETS for symbol in basket.members
}
_LEVERAGED_ETF_TICKERS = frozenset({"SOXL", "SOXS", "TQQQ", "SQQQ", "UPRO", "SPXU", "TNA", "TZA"})
_FUNNEL_STAGE_KEYS = (
    "candidates_found",
    "passed_signal_gate",
    "passed_macro_filter",
    "passed_contract_filter",
    "passed_portfolio_risk",
    "passed_ev_veto",
    "executed",
)


@dataclass
class ScanCycleDependencies:
    ensure_db_ready: Callable[[str], Awaitable[bool]]
    enrich_candidate: Callable[[str, float], Awaitable[dict]]
    build_risk_state: Callable[[], Awaitable]
    fetch_live_option_quote: Callable[[Signal, float], Awaitable]
    logger: object
    et: object
    allow_execution: bool = True
    pre_execute_signal: (
        Callable[[Signal, OptionQuote | None], Awaitable[tuple[bool, str]]] | None
    ) = None
    # Optional: returns days until next earnings for a ticker, or None if unknown.
    # Used by the credit spread earnings-proximity gate.
    get_earnings_days: Callable[[str], Awaitable[int | None]] | None = None


@dataclass(frozen=True)
class CreditSpreadEligibilityDecision:
    eligible: bool
    status: str
    reason_codes: tuple[str, ...] = ()
    block_reason: str | None = None


_CREDIT_SPREAD_EXPRESSIONS = frozenset({"bull_put_spread", "bear_call_spread"})

# Move type labels surfaced in block reasons and logs.
_MOVE_TYPE_EVENT = "event"  # new information repricing — continuation expected
_MOVE_TYPE_TREND = "trend"  # technical trend, pullback-continuation structure
_MOVE_TYPE_CHOP = "chop"  # noise / oscillation, mean-reversion applicable


def _classify_move_type(
    *,
    intraday_move_abs: float,
    iv_hv_ratio: float,
    days_to_earnings: int | None,
) -> str:
    """
    Classify the underlying price move as event, trend, or chop.

    Event: new information is actively repricing the stock. Selling premium here
    is structurally wrong — the market is long gamma, not short.
    Trend: technical continuation, breakout/pullback structure. Standard signals apply.
    Chop: low-amplitude oscillation. Mean-reversion / theta decay strategies work.

    This is the root-cause layer missing before 2026-04-20. The velocity filter and
    IV/HV ratio are both proxies for event detection; surfacing the classification
    explicitly makes every block reason interpretable in logs.
    """
    # Earnings within 7 days = market is explicitly anticipating a binary event.
    if days_to_earnings is not None and 0 <= days_to_earnings <= 7:
        return _MOVE_TYPE_EVENT
    # Options market pricing 2x+ historical vol = implied catalyst present.
    if iv_hv_ratio >= 2.0:
        return _MOVE_TYPE_EVENT
    # Large intraday move without confirmed IV event = most likely trend/catalyst.
    if intraday_move_abs >= 0.05:
        return _MOVE_TYPE_TREND
    return _MOVE_TYPE_CHOP


def _credit_spread_net_credit(short_quote: OptionQuote, long_quote: OptionQuote) -> float:
    return round(float(short_quote.bid or 0.0) - float(long_quote.ask or 0.0), 4)


def _credit_spread_expected_value(
    *, spread_width: float, net_credit: float, short_delta_abs: float
) -> float:
    max_loss = max(spread_width - net_credit, 0.0)
    win_prob = max(0.0, 1.0 - short_delta_abs)
    loss_prob = min(max(short_delta_abs, 0.0), 1.0)
    return (win_prob * net_credit) - (loss_prob * max_loss)


def _evaluate_credit_spread_eligibility(sig: Signal) -> CreditSpreadEligibilityDecision:
    fingerprint = sig.fingerprint or {}
    expr_type = str(fingerprint.get("expression_type") or "").strip().lower()
    if expr_type not in _CREDIT_SPREAD_EXPRESSIONS:
        return CreditSpreadEligibilityDecision(
            eligible=False,
            status="not_applicable",
            reason_codes=("not_credit_spread_expression",),
        )

    state = str(fingerprint.get("expression_state") or "").strip().lower()
    entry_lane = str(fingerprint.get("entry_lane") or "").strip().lower()
    setup_type = str(fingerprint.get("setup_type") or "").strip().lower()
    session_regime = str(fingerprint.get("intraday_session_regime") or "").strip().lower()
    bars_since_event_raw = fingerprint.get("bars_since_event")
    bars_since_event = None if bars_since_event_raw is None else int(bars_since_event_raw)

    reason_codes = ["credit_spread_expression_candidate"]

    if state != "late_stable":
        return CreditSpreadEligibilityDecision(
            eligible=False,
            status="blocked",
            reason_codes=tuple(reason_codes + ["spread_state_not_late_stable"]),
            block_reason=f"credit spread requires late_stable state (got {state or 'unknown'})",
        )
    reason_codes.append("spread_state_late_stable")

    if bars_since_event is None or bars_since_event <= 1:
        return CreditSpreadEligibilityDecision(
            eligible=False,
            status="blocked",
            reason_codes=tuple(reason_codes + ["spread_bars_since_event_too_early"]),
            block_reason=(
                "credit spread requires at least 2 bars since event "
                f"(got {bars_since_event if bars_since_event is not None else 'unknown'})"
            ),
        )
    reason_codes.append("spread_timing_ok")

    if setup_type == "impulse":
        return CreditSpreadEligibilityDecision(
            eligible=False,
            status="blocked",
            reason_codes=tuple(reason_codes + ["spread_setup_type_impulse_blocked"]),
            block_reason="credit spread blocked on impulse setup; continuation required",
        )
    reason_codes.append("spread_setup_non_impulse")

    if entry_lane in {"fresh_breakout", "gap_extension"}:
        return CreditSpreadEligibilityDecision(
            eligible=False,
            status="blocked",
            reason_codes=tuple(reason_codes + ["spread_entry_lane_blocked"]),
            block_reason=f"credit spread blocked on entry lane {entry_lane}",
        )
    reason_codes.append("spread_entry_lane_ok")

    if session_regime == "chop" and state == "early_breakout":
        return CreditSpreadEligibilityDecision(
            eligible=False,
            status="blocked",
            reason_codes=tuple(reason_codes + ["spread_breakout_chop_conflict"]),
            block_reason="credit spread blocked on breakout/chop conflict",
        )

    return CreditSpreadEligibilityDecision(
        eligible=True,
        status="eligible",
        reason_codes=tuple(reason_codes + ["spread_qualified_b1"]),
    )


def _write_credit_spread_eligibility_metadata(
    sig: Signal, decision: CreditSpreadEligibilityDecision
) -> None:
    fingerprint = sig.fingerprint or {}
    sig.fingerprint = fingerprint
    fingerprint["spread_eligibility_status"] = decision.status
    fingerprint["spread_eligibility"] = bool(decision.eligible)
    fingerprint["spread_eligibility_reason_codes"] = list(decision.reason_codes)
    fingerprint["spread_eligibility_block_reason"] = decision.block_reason or ""


def _validate_credit_spread_entry(
    *,
    sig: Signal,
    snapshot_price: float,
    short_quote: OptionQuote,
    long_quote: OptionQuote,
    spread_width: float,
    options_policy: OptionsModePolicy | None,
    hv_20: float = 0.0,
    short_iv: float = 0.0,
    days_to_earnings: int | None = None,
) -> str | None:
    expr_type = str(sig.fingerprint.get("expression_type") or "")
    is_bull_put = expr_type == "bull_put_spread"
    policy = options_policy or _resolve_active_options_policy()
    net_credit = _credit_spread_net_credit(short_quote, long_quote)
    if spread_width <= 0 or net_credit <= 0:
        return "credit spread economics invalid"

    # ── Root-cause gate: classify the move type before allowing premium sale ──
    #
    # The 2026-04-20 failure (NKTR -$3,360, MXL -$935 unrealised) showed that
    # the system treated ALL move types identically. Selling premium on an event/
    # discovery move is structurally wrong: the market expects continuation, IV
    # stays elevated, and the spread loses even when the stock moves the right way.
    #
    # Two independent signals detect event moves:
    #   1. IV/HV ratio >= 2.0  — options market is pricing 2x+ historical vol,
    #      a proxy for "the market knows a catalyst is present."
    #   2. Earnings within 14 days — stock is in an anticipation regime.
    #
    # Both trigger _MOVE_TYPE_EVENT and hard-block premium collection.

    intraday_move_abs = abs(float(sig.fingerprint.get("entry_intraday_chg", 0.0) or 0.0))
    iv_hv_ratio = (short_iv / hv_20) if hv_20 > 0 and short_iv > 0 else 0.0
    move_type = _classify_move_type(
        intraday_move_abs=intraday_move_abs,
        iv_hv_ratio=iv_hv_ratio,
        days_to_earnings=days_to_earnings,
    )

    # Gate 1: IV/HV ratio — market is pricing an event, not mean reversion.
    max_iv_hv = settings.trade_expression.credit_spread_max_iv_hv_ratio
    if max_iv_hv > 0 and iv_hv_ratio > max_iv_hv:
        return (
            f"credit spread blocked [{move_type}]: IV/HV={iv_hv_ratio:.1f}x "
            f"exceeds {max_iv_hv:.1f}x — options market is pricing a discovery move"
        )

    # Gate 2: Earnings proximity — binary event imminent, IV structurally elevated.
    min_days = settings.trade_expression.credit_spread_min_days_from_earnings
    if min_days > 0 and days_to_earnings is not None and 0 <= days_to_earnings <= min_days:
        return (
            f"credit spread blocked [{move_type}]: earnings in {days_to_earnings}d "
            f"(min {min_days}d clearance required)"
        )

    # Gate 3: Velocity — large intraday move signals momentum or event in progress.
    max_intraday = settings.trade_expression.credit_spread_max_stock_intraday_move_pct
    if max_intraday > 0 and intraday_move_abs > max_intraday:
        return (
            f"credit spread blocked [{move_type}]: intraday move {intraday_move_abs:.1%} "
            f"exceeds max {max_intraday:.0%}"
        )

    if policy is not None:
        if not short_quote.passes_liquidity_filter(
            min_oi=policy.min_open_interest,
            max_spread_pct=policy.max_spread_pct,
            max_spread_abs=policy.max_spread_abs_floor,
            min_volume=policy.min_daily_volume,
        ):
            return "credit spread short leg failed liquidity filter"
        if not long_quote.passes_liquidity_filter(
            min_oi=policy.min_open_interest,
            max_spread_pct=policy.max_spread_pct,
            max_spread_abs=policy.max_spread_abs_floor,
            min_volume=policy.min_daily_volume,
        ):
            return "credit spread long leg failed liquidity filter"

    short_delta_abs = abs(float(short_quote.delta or 0.0))
    if short_delta_abs > settings.trade_expression.credit_spread_max_short_delta_abs:
        return (
            "credit spread short leg delta too high "
            f"({short_delta_abs:.2f} > {settings.trade_expression.credit_spread_max_short_delta_abs:.2f})"
        )

    min_credit_ratio = settings.trade_expression.credit_spread_min_credit_pct_of_width
    credit_ratio = net_credit / spread_width
    if credit_ratio < min_credit_ratio:
        return (
            "credit spread net credit too small for width "
            f"({credit_ratio:.1%} < {min_credit_ratio:.0%})"
        )

    min_ev = settings.trade_expression.credit_spread_min_ev
    expected_value = _credit_spread_expected_value(
        spread_width=spread_width,
        net_credit=net_credit,
        short_delta_abs=short_delta_abs,
    )
    if expected_value <= min_ev:
        return "credit spread expected value too low " f"({expected_value:.2f} <= {min_ev:.2f})"

    if snapshot_price > 0:
        if is_bull_put:
            if short_quote.strike >= snapshot_price:
                return "bull put spread short strike is not OTM"
            breakeven = float(short_quote.strike) - net_credit
            buffer_pct = (snapshot_price - breakeven) / snapshot_price
        else:
            if short_quote.strike <= snapshot_price:
                return "bear call spread short strike is not OTM"
            breakeven = float(short_quote.strike) + net_credit
            buffer_pct = (breakeven - snapshot_price) / snapshot_price

        min_buffer_pct = settings.trade_expression.credit_spread_min_breakeven_buffer_pct
        if buffer_pct < min_buffer_pct:
            return (
                "credit spread breakeven buffer too small "
                f"({buffer_pct:.2%} < {min_buffer_pct:.2%})"
            )

    return None


async def _fetch_credit_spread_contracts(
    sig: Signal,
    snapshot_price: float,
    fetch_live_option_quote: object,
) -> tuple[OptionQuote, OptionQuote, float] | None:
    """
    Return (short_quote, long_quote, spread_width) for a credit spread signal, or None.

    For BULL_PUT_SPREAD: short = near-ATM PUT, long = PUT at (short_strike - width).
    For BEAR_CALL_SPREAD: short = near-ATM CALL, long = CALL at (short_strike + width).

    Uses settings.trade_expression.credit_spread_width as the spread width.
    """
    expr_type = str(sig.fingerprint.get("expression_type") or "")
    is_bull_put = expr_type == "bull_put_spread"
    target_right = OptionType.PUT if is_bull_put else OptionType.CALL
    spread_width = float(settings.trade_expression.credit_spread_width)

    # Fetch the short leg by overriding the signal's option_type
    short_sig = replace(sig, option_type=target_right)
    try:
        short_quote = await fetch_live_option_quote(short_sig, snapshot_price)
    except Exception as exc:
        logger.warning("Credit spread short leg fetch failed for %s: %s", sig.ticker, exc)
        return None
    if short_quote is None:
        logger.info("Credit spread: no short leg quote available for %s", sig.ticker)
        return None

    short_strike = float(short_quote.strike)
    long_target_strike = short_strike - spread_width if is_bull_put else short_strike + spread_width

    # Find the long leg in the chain nearest to the target strike
    try:
        chain = await execution_broker.get_option_chain(sig.ticker)
    except Exception as exc:
        logger.warning("Credit spread chain fetch failed for %s: %s", sig.ticker, exc)
        return None
    if not chain:
        logger.info("Credit spread: empty chain for %s", sig.ticker)
        return None

    right_char = "P" if is_bull_put else "C"
    best_snap = None
    best_dist = float("inf")
    for snap in chain:
        c = snap.contract
        if c.right.upper() != right_char:
            continue
        if c.expiry != short_quote.expiry:
            continue
        dist = abs(c.strike - long_target_strike)
        if dist < best_dist:
            best_dist = dist
            best_snap = snap

    if best_snap is None or best_snap.bid is None or best_snap.ask is None:
        logger.info(
            "Credit spread: no long leg found near strike %.2f for %s",
            long_target_strike,
            sig.ticker,
        )
        return None

    long_strike = float(best_snap.contract.strike)
    long_mid = ((best_snap.bid or 0.0) + (best_snap.ask or 0.0)) / 2.0
    actual_width = abs(short_strike - long_strike)

    long_quote = OptionQuote(
        instrument_id=sig.instrument_id,
        ticker=sig.ticker,
        snapshot_time=datetime.now(UTC),
        expiry=best_snap.contract.expiry,
        strike=long_strike,
        option_type=target_right,
        bid=float(best_snap.bid or 0.0),
        ask=float(best_snap.ask or 0.0),
        mid=long_mid,
        volume=int(best_snap.volume or 0),
        open_interest=int(best_snap.open_interest or 0),
        implied_vol=float(best_snap.iv or 0.0),
        delta=float(best_snap.delta or 0.0),
        underlying_price=snapshot_price,
    )

    net_credit = _credit_spread_net_credit(short_quote, long_quote)
    if net_credit <= 0:
        logger.info(
            "Credit spread: net_credit=%.4f <= 0 for %s (short=%.2f long=%.2f) — skip",
            net_credit,
            sig.ticker,
            short_quote.bid,
            long_quote.ask,
        )
        return None

    return short_quote, long_quote, actual_width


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


def _should_use_uw_flow_primary_mode() -> bool:
    return (
        settings.trade_mode == "options"
        and bool(settings.unusual_whales.enabled)
        and bool(settings.unusual_whales.api_key)
        and (bool(settings.uw.enable_flow_primary_mode) or bool(settings.uw.enable_flow_override))
    )


def _should_use_dealer_tape_flow() -> bool:
    cfg = settings.dealer_tape_flow
    if settings.trade_mode != "options" or not bool(cfg.enabled):
        return False
    if cfg.paper_only and not settings.is_paper:
        return False
    return bool(settings.unusual_whales.enabled) and bool(settings.unusual_whales.api_key)


def _resolve_dealer_tape_discovery_tickers(
    *,
    flow_rows_by_ticker: dict[str, list[dict]] | None = None,
) -> list[str]:
    if not _should_use_dealer_tape_flow():
        return []
    configured_tickers = [
        str(ticker or "").strip().upper()
        for ticker in settings.dealer_tape_flow.tickers
        if str(ticker or "").strip()
    ]
    alert_tickers = [
        str(ticker or "").strip().upper()
        for ticker, rows in (flow_rows_by_ticker or {}).items()
        if str(ticker or "").strip() and rows
    ]
    return list(dict.fromkeys(configured_tickers + alert_tickers))


def _should_load_uw_flow_context() -> bool:
    return _should_use_uw_flow_primary_mode() or _should_use_dealer_tape_flow()


def _resolve_signal_thesis_source(signal: Signal) -> str:
    fingerprint = signal.fingerprint or {}
    if bool(fingerprint.get("is_reversal_trade")):
        return "reversal"
    thesis_source = str(fingerprint.get("thesis_source") or "").strip().lower()
    return thesis_source or "minervini"


def _trade_expression_block_reason(signal: Signal) -> str | None:
    cfg = settings.trade_expression
    if not bool(cfg.enabled) or bool(cfg.shadow_mode):
        return None

    fingerprint = signal.fingerprint or {}
    expression_type = str(fingerprint.get("expression_type") or "").strip().lower()
    if expression_type != "reject":
        return None

    reason_codes = fingerprint.get("expression_reason_codes") or []
    if isinstance(reason_codes, list | tuple):
        reason_text = ", ".join(str(code) for code in reason_codes[:3] if str(code).strip())
    else:
        reason_text = str(reason_codes or "").strip()
    return f"trade_expression_reject: {reason_text}" if reason_text else "trade_expression_reject"


def _build_recovery_regime_diagnostics(session_regime=None) -> dict[str, object]:
    diagnostics: dict[str, object] = {
        "feature_enabled": bool(settings.regime.enable_recovery_regime),
        "current_regime": (
            regime_classifier.current_regime.value
            if regime_classifier.current_regime
            else "unknown"
        ),
        "vix_bucket": "",
        "intraday_session_label": getattr(session_regime, "label", "") if session_regime else "",
        "proxy_change_pct": (
            float(getattr(session_regime, "proxy_change_pct", 0.0) or 0.0)
            if session_regime is not None
            else None
        ),
        "breadth_balance": (
            float(getattr(session_regime, "breadth_balance", 0.0) or 0.0)
            if session_regime is not None
            and getattr(session_regime, "breadth_balance", None) is not None
            else None
        ),
        "recovery_regime_active": False,
        "activation_reason": "",
        "inactive_reason": "",
    }
    status = regime_classifier.get_status()
    vix_bucket = str(status.get("vix_bucket") or "").upper()
    diagnostics["vix_bucket"] = vix_bucket

    if not bool(settings.regime.enable_recovery_regime):
        diagnostics["inactive_reason"] = "feature_disabled"
        return diagnostics
    if regime_classifier.current_regime != Regime.HIGH_VOL:
        diagnostics["inactive_reason"] = "top_level_regime_not_high_vol"
        return diagnostics
    if vix_bucket not in {"RECOVERY", "STRESSED"}:
        diagnostics["inactive_reason"] = "vix_bucket_not_recovery_or_stressed"
        return diagnostics
    if session_regime is None:
        if vix_bucket == "RECOVERY":
            diagnostics["recovery_regime_active"] = True
            diagnostics["activation_reason"] = "recovery_bucket_without_session_context"
        else:
            diagnostics["inactive_reason"] = "session_context_required_for_stressed_bucket"
        return diagnostics
    if getattr(session_regime, "label", "") != "trend_up":
        diagnostics["inactive_reason"] = "session_label_not_trend_up"
        return diagnostics
    if float(getattr(session_regime, "proxy_change_pct", 0.0) or 0.0) <= 0.0:
        diagnostics["inactive_reason"] = "proxy_move_not_positive"
        return diagnostics
    if float(getattr(session_regime, "breadth_balance", 0.0) or 0.0) <= 0.0:
        diagnostics["inactive_reason"] = "breadth_not_positive"
        return diagnostics

    diagnostics["recovery_regime_active"] = True
    diagnostics["activation_reason"] = "high_vol_recovery_conditions_met"
    return diagnostics


def _sync_scan_summary_stage_counts(scan_summary: dict[str, object]) -> None:
    freshness_clean = int(scan_summary.get("freshness_passed_clean_count", 0) or 0)
    freshness_orb = int(scan_summary.get("freshness_passed_orb_count", 0) or 0)
    freshness_dealer_tape = int(scan_summary.get("freshness_passed_dealer_tape_count", 0) or 0)
    freshness_override = int(scan_summary.get("freshness_passed_override_count", 0) or 0)
    freshness_stacked = int(scan_summary.get("freshness_passed_stacked_recovery_count", 0) or 0)
    scan_summary["freshness_passed_count"] = (
        freshness_clean
        + freshness_orb
        + freshness_dealer_tape
        + freshness_override
        + freshness_stacked
    )
    funnel_counts = scan_summary.get("funnel_counts", {})
    if isinstance(funnel_counts, dict):
        scan_summary["passed_normalized_option_gate_count"] = int(
            funnel_counts.get("passed_signal_gate", 0) or 0
        )
        scan_summary["passed_contract_preflight_count"] = int(
            funnel_counts.get("passed_contract_filter", 0) or 0
        )
        scan_summary["passed_exact_size_portfolio_risk_count"] = int(
            funnel_counts.get("passed_portfolio_risk", 0) or 0
        )
        scan_summary["executable_trade_candidates_count"] = int(
            funnel_counts.get("passed_portfolio_risk", 0) or 0
        )


async def _load_uw_flow_primary_context(
    *,
    candidate_count: int,
) -> tuple[dict[str, list[dict]], list[dict]]:
    if not _should_load_uw_flow_context():
        return {}, []

    max_age_minutes = float(getattr(settings.whale_engine, "alert_max_age_minutes", 60.0) or 60.0)
    newer_than = None
    if max_age_minutes > 0:
        newer_than = (
            (datetime.now(UTC) - timedelta(minutes=max_age_minutes))
            .isoformat()
            .replace("+00:00", "Z")
        )

    flow_limit = max(25, min(200, max(candidate_count, 1) * 3))
    flow_rows_raw, market_tide_raw = await asyncio.gather(
        unusual_whales.get_flow_alerts(
            None,
            limit=flow_limit,
            min_premium=float(settings.uw.flow_min_premium),
            newer_than=newer_than,
        ),
        unusual_whales.get_market_tide(interval_5m=True),
        return_exceptions=True,
    )

    flow_rows = flow_rows_raw if isinstance(flow_rows_raw, list) else []
    market_tide = market_tide_raw if isinstance(market_tide_raw, list) else []
    grouped_rows: dict[str, list[dict]] = defaultdict(list)
    for row in flow_rows:
        if not isinstance(row, dict):
            continue
        ticker = str(row.get("ticker") or row.get("ticker_symbol") or "").strip().upper()
        if not ticker:
            continue
        grouped_rows[ticker].append(row)
    return dict(grouped_rows), market_tide


def _has_intraday_confirmation_for_flow(
    *,
    option_type: OptionType,
    freshness_meta: dict,
) -> bool:
    intraday_chg = float(freshness_meta.get("intraday_chg", 0.0) or 0.0)
    break_distance = float(
        freshness_meta.get(
            "live_break_distance_pct",
            freshness_meta.get("break_distance_pct", 0.0),
        )
        or 0.0
    )
    if option_type == OptionType.CALL:
        return intraday_chg > 0.0 and break_distance > 0.0
    return intraday_chg < 0.0 and break_distance > 0.0


def _is_recovery_regime_active(session_regime=None) -> bool:
    diagnostics = _build_recovery_regime_diagnostics(session_regime)
    return bool(diagnostics.get("recovery_regime_active", False))


def _has_recovery_probe_continuation(*, option_type: OptionType, freshness_meta: dict) -> bool:
    if option_type != OptionType.CALL:
        return False
    if bool(freshness_meta.get("recovery_breakout_confirmed")):
        return True
    cfg = settings.freshness_gate
    intraday_chg = float(freshness_meta.get("intraday_chg", 0.0) or 0.0)
    live_break_distance = float(
        freshness_meta.get("live_break_distance_pct", freshness_meta.get("break_distance_pct", 0.0))
        or 0.0
    )
    volume_ratio = float(freshness_meta.get("volume_ratio", 0.0) or 0.0)
    return (
        live_break_distance >= cfg.call_continuation_break_distance_min
        and intraday_chg >= cfg.call_continuation_intraday_follow_through_min
        and volume_ratio >= cfg.call_continuation_volume_ratio_min
    )


def _resolve_macro_momentum_freshness_override(
    *,
    ticker: str,
    option_type: OptionType,
    bars: list[Bar],
    snap_last: float,
    intraday_chg: float,
    volume_ratio: float,
    near_miss_context: dict[str, float | str | bool | None],
) -> tuple[bool, str, dict[str, float | bool | str | None]]:
    """Allow accepted macro-momentum theses to count as a freshness catalyst.

    This keeps macro momentum inside the shared freshness gate instead of
    inventing a separate post-thesis lane. We only activate it for candidates
    that already came through the macro-momentum thesis path.
    """

    if str(near_miss_context.get("thesis_source") or "") != "macro_momentum":
        return False, "", {}

    cfg = settings.macro_momentum
    freshness_cfg = settings.freshness_gate
    if not cfg.enabled or len(bars) < 20 or snap_last <= 0:
        return False, "", {}

    baseline_closes = [b.close for b in bars[-20:]]
    sma20 = sum(baseline_closes) / 20.0 if baseline_closes else 0.0
    if sma20 <= 0:
        return False, "", {}

    price_vs_sma20_pct = float(
        near_miss_context.get("macro_momentum_price_vs_sma20_pct", (snap_last / sma20) - 1.0) or 0.0
    )
    setup_type = str(near_miss_context.get("macro_momentum_setup_type") or "continuation")

    if option_type == OptionType.CALL:
        required_intraday = max(
            float(cfg.min_intraday_move_pct),
            float(freshness_cfg.call_continuation_intraday_follow_through_min),
        )
        required_volume = max(
            float(cfg.min_time_adjusted_relative_volume),
            float(freshness_cfg.call_continuation_volume_ratio_min),
        )
        required_price_alignment = max(float(cfg.min_price_vs_sma20_pct), 0.0)
        if (
            intraday_chg < required_intraday
            or volume_ratio < required_volume
            or price_vs_sma20_pct < required_price_alignment
        ):
            return False, "", {}
        return (
            True,
            (
                f"macro momentum CALL continuation confirmed "
                f"(intraday={intraday_chg:+.2%}, rv={volume_ratio:.2f}x, "
                f"price_vs_sma20={price_vs_sma20_pct:+.2%})"
            ),
            {
                "macro_momentum_continuation_exception_used": True,
                "macro_momentum_freshness_override_used": True,
                "macro_momentum_setup_type": setup_type,
                "price_vs_sma20_pct": price_vs_sma20_pct,
                "entry_lane": "macro_momentum_continuation",
            },
        )

    required_intraday = max(
        float(cfg.min_intraday_move_pct),
        float(freshness_cfg.put_continuation_intraday_follow_through_min),
    )
    required_volume = max(
        float(cfg.min_time_adjusted_relative_volume),
        float(freshness_cfg.put_continuation_volume_ratio_min),
    )
    required_price_alignment = max(float(cfg.min_price_vs_sma20_pct), 0.0)
    if (
        intraday_chg > -required_intraday
        or volume_ratio < required_volume
        or price_vs_sma20_pct > -required_price_alignment
    ):
        return False, "", {}
    return (
        True,
        (
            f"macro momentum PUT continuation confirmed "
            f"(intraday={intraday_chg:+.2%}, rv={volume_ratio:.2f}x, "
            f"price_vs_sma20={price_vs_sma20_pct:+.2%})"
        ),
        {
            "macro_momentum_continuation_exception_used": True,
            "macro_momentum_freshness_override_used": True,
            "macro_momentum_setup_type": setup_type,
            "price_vs_sma20_pct": price_vs_sma20_pct,
            "entry_lane": "macro_momentum_continuation",
        },
    )


async def _evaluate_intraday_recovery_breakout(
    *,
    ticker: str,
    option_type: OptionType,
    bars: list[Bar],
    snap: dict[str, object],
    now_et: datetime,
    cache: dict[str, list[object] | None],
) -> tuple[bool, str, dict[str, float | bool | str | None]]:
    meta: dict[str, float | bool | str | None] = {
        "recovery_breakout_confirmed": False,
        "recovery_breakout_reason": "",
    }
    if option_type != OptionType.CALL:
        return False, "recovery breakout only supports CALL setups", meta
    if len(bars) < 2:
        return False, "insufficient daily bars for prior-day breakout check", meta

    prior_day_high = float(bars[-1].high)
    snap_last = _coerce_optional_float(snap.get("last"))
    snap_vwap = _coerce_optional_float(snap.get("vwap"))
    if snap_last is None or snap_last <= 0:
        return False, "snapshot last unavailable", meta
    if snap_last <= prior_day_high:
        return False, "live price has not reclaimed prior-day high", meta

    session_bars = await _load_regular_session_intraday_bars(
        ticker=ticker,
        now_et=now_et,
        cache=cache,
        lookback_days=2,
    )

    if not session_bars:
        return False, "no regular-session 5m bars available", meta

    resolved_vwap, vwap_source = _resolve_session_vwap(
        session_bars=session_bars,
        snap_vwap=snap_vwap,
    )
    if resolved_vwap is None or resolved_vwap <= 0:
        return False, "session vwap unavailable", meta
    if snap_last <= resolved_vwap:
        return False, "live price is still below VWAP", meta

    latest_metrics = _build_latest_session_bar_metrics(
        session_bars=session_bars,
        lookback_bars=max(2, int(settings.freshness_gate.recovery_breakout_volume_lookback_bars)),
    )
    if latest_metrics is None:
        return False, "not enough recent 5m bars for breakout quality", meta
    latest_close = float(latest_metrics["latest_close"])
    latest_open = float(latest_metrics["latest_open"])
    if latest_close <= prior_day_high:
        return False, "latest 5m close did not clear prior-day high", meta
    if latest_close <= resolved_vwap:
        return False, "latest 5m close is still below VWAP", meta

    volume_ratio = float(latest_metrics["volume_ratio"])
    if volume_ratio < settings.freshness_gate.recovery_breakout_volume_ratio_min:
        return False, "latest 5m bar volume did not expand versus recent bars", meta

    close_fraction = float(latest_metrics["close_fraction"])
    if close_fraction < settings.freshness_gate.recovery_breakout_close_fraction_min:
        return False, "latest 5m breakout bar closed too weak", meta
    if latest_close < latest_open:
        return False, "latest 5m breakout bar closed red", meta

    meta.update(
        {
            "recovery_breakout_confirmed": True,
            "recovery_breakout_reason": "prior_day_high_vwap_reclaim",
            "recovery_breakout_prior_day_level": prior_day_high,
            "recovery_breakout_vwap": resolved_vwap,
            "recovery_breakout_vwap_source": vwap_source,
            "recovery_breakout_bar_close": latest_close,
            "recovery_breakout_bar_volume_ratio": volume_ratio,
            "recovery_breakout_bar_close_fraction": close_fraction,
        }
    )
    return True, "prior-day high + VWAP recovery breakout confirmed", meta


async def _load_regular_session_intraday_bars(
    *,
    ticker: str,
    now_et: datetime,
    cache: dict[str, list[object] | None],
    lookback_days: int,
) -> list[object]:
    if ticker not in cache:
        start_utc = market_clock.to_utc(now_et - timedelta(days=lookback_days))
        end_utc = market_clock.to_utc(now_et + timedelta(minutes=5))
        cache[ticker] = await execution_broker.get_bars(
            ticker,
            "5Min",
            start_utc,
            end_utc,
            limit=500,
        )

    intraday_bars = cache.get(ticker) or []
    session_bars: list[object] = []
    for intraday_bar in intraday_bars:
        try:
            ts_et = market_clock.to_et(intraday_bar.timestamp)
        except Exception:
            continue
        if ts_et.date() != now_et.date():
            continue
        if ts_et > now_et:
            continue
        if not market_clock.is_market_open(ts_et):
            continue
        session_bars.append(intraday_bar)
    return session_bars


def _resolve_session_vwap(
    *,
    session_bars: list[object],
    snap_vwap: float | None,
) -> tuple[float | None, str]:
    resolved_vwap = snap_vwap if snap_vwap is not None and snap_vwap > 0 else None
    vwap_source = "snapshot"
    if resolved_vwap is not None:
        return resolved_vwap, vwap_source

    latest_bar = session_bars[-1] if session_bars else None
    latest_bar_vwap = _coerce_optional_float(getattr(latest_bar, "vwap", None))
    if latest_bar_vwap is not None and latest_bar_vwap > 0:
        return latest_bar_vwap, "latest_5m_bar"

    total_notional = 0.0
    total_volume = 0.0
    for session_bar in session_bars:
        bar_volume = float(getattr(session_bar, "volume", 0.0) or 0.0)
        if bar_volume <= 0:
            continue
        bar_vwap = _coerce_optional_float(getattr(session_bar, "vwap", None))
        price_proxy = (
            bar_vwap
            if bar_vwap is not None and bar_vwap > 0
            else float(getattr(session_bar, "close", 0.0) or 0.0)
        )
        if price_proxy <= 0:
            continue
        total_notional += price_proxy * bar_volume
        total_volume += bar_volume
    if total_volume > 0:
        return total_notional / total_volume, "session_5m_fallback"
    return None, "unavailable"


def _build_latest_session_bar_metrics(
    *,
    session_bars: list[object],
    lookback_bars: int,
) -> dict[str, float] | None:
    if not session_bars:
        return None
    latest_bar = session_bars[-1]
    recent_bars = session_bars[-(lookback_bars + 1) : -1]
    if len(recent_bars) < lookback_bars:
        return None

    latest_close = float(getattr(latest_bar, "close", 0.0) or 0.0)
    latest_open = float(getattr(latest_bar, "open", latest_close) or latest_close)
    latest_high = float(getattr(latest_bar, "high", latest_close) or latest_close)
    latest_low = float(getattr(latest_bar, "low", latest_close) or latest_close)
    latest_volume = float(getattr(latest_bar, "volume", 0.0) or 0.0)
    recent_avg_volume = sum(float(getattr(bar, "volume", 0.0) or 0.0) for bar in recent_bars) / len(
        recent_bars
    )
    volume_ratio = latest_volume / recent_avg_volume if recent_avg_volume > 0 else 0.0
    bar_range = max(latest_high - latest_low, 0.0)
    close_fraction = (
        1.0 if bar_range <= 0 else max(0.0, min(1.0, (latest_close - latest_low) / bar_range))
    )
    return {
        "latest_close": latest_close,
        "latest_open": latest_open,
        "latest_high": latest_high,
        "latest_low": latest_low,
        "latest_volume": latest_volume,
        "volume_ratio": volume_ratio,
        "close_fraction": close_fraction,
    }


def _count_recent_structure_closes(
    *,
    session_bars: list[object],
    level: float,
    vwap: float,
    option_type: OptionType,
) -> int:
    count = 0
    for session_bar in reversed(session_bars):
        close = _coerce_optional_float(getattr(session_bar, "close", None))
        if close is None or close <= 0:
            break
        if option_type == OptionType.CALL:
            if close > level and close > vwap:
                count += 1
                continue
        else:
            if close < level and close < vwap:
                count += 1
                continue
        break
    return count


async def _evaluate_core_intraday_structure_override(
    *,
    ticker: str,
    option_type: OptionType,
    bars: list[Bar],
    snap: dict[str, object],
    now_et: datetime,
    cache: dict[str, list[object] | None],
) -> tuple[bool, str, dict[str, float | bool | str | None]]:
    cfg = settings.freshness_gate
    meta: dict[str, float | bool | str | None] = {
        "core_intraday_structure_confirmed": False,
        "core_intraday_structure_reason": "",
    }
    if not cfg.core_intraday_structure_override_enabled:
        return False, "core intraday structure override disabled", meta
    if len(bars) < 22:
        return False, "insufficient daily bars for intraday structure check", meta
    if not market_clock.is_market_open(now_et):
        return False, "intraday structure override requires regular-session data", meta

    snap_last = _coerce_optional_float(snap.get("last"))
    snap_vwap = _coerce_optional_float(snap.get("vwap"))
    if snap_last is None or snap_last <= 0:
        return False, "snapshot last unavailable", meta

    lows = [bar.low for bar in bars]
    highs = [bar.high for bar in bars]
    prior_low20 = min(lows[-21:-1])
    prior_high20 = max(highs[-21:-1])
    level = prior_high20 if option_type == OptionType.CALL else prior_low20

    session_bars = await _load_regular_session_intraday_bars(
        ticker=ticker,
        now_et=now_et,
        cache=cache,
        lookback_days=2,
    )
    if not session_bars:
        return False, "no regular-session 5m bars available", meta

    resolved_vwap, vwap_source = _resolve_session_vwap(
        session_bars=session_bars,
        snap_vwap=snap_vwap,
    )
    if resolved_vwap is None or resolved_vwap <= 0:
        return False, "session vwap unavailable", meta

    latest_metrics = _build_latest_session_bar_metrics(
        session_bars=session_bars,
        lookback_bars=max(2, int(cfg.core_intraday_structure_volume_lookback_bars)),
    )
    if latest_metrics is None:
        return False, "not enough recent 5m bars for intraday structure check", meta

    latest_close = float(latest_metrics["latest_close"])
    latest_open = float(latest_metrics["latest_open"])
    volume_ratio = float(latest_metrics["volume_ratio"])
    close_fraction = float(latest_metrics["close_fraction"])
    consecutive_closes = _count_recent_structure_closes(
        session_bars=session_bars,
        level=level,
        vwap=resolved_vwap,
        option_type=option_type,
    )

    if volume_ratio < cfg.core_intraday_structure_volume_ratio_min:
        return False, "latest 5m bar volume did not confirm structure", meta
    if consecutive_closes < cfg.core_intraday_structure_min_consecutive_closes:
        return False, "not enough consecutive 5m closes beyond trigger", meta

    if option_type == OptionType.CALL:
        if snap_last <= level:
            return False, "live price has not cleared the breakout trigger", meta
        if snap_last <= resolved_vwap:
            return False, "live price is still below VWAP", meta
        if latest_close <= level:
            return False, "latest 5m close did not clear breakout trigger", meta
        if latest_close <= resolved_vwap:
            return False, "latest 5m close is still below VWAP", meta
        if close_fraction < cfg.core_intraday_structure_close_fraction_min:
            return False, "latest 5m breakout bar closed too weak", meta
        if latest_close < latest_open:
            return False, "latest 5m breakout bar closed red", meta
        reason = "5m breakout structure confirmed"
    else:
        if snap_last >= level:
            return False, "live price has not cleared the breakdown trigger", meta
        if snap_last >= resolved_vwap:
            return False, "live price is still above VWAP", meta
        if latest_close >= level:
            return False, "latest 5m close did not clear breakdown trigger", meta
        if latest_close >= resolved_vwap:
            return False, "latest 5m close is still above VWAP", meta
        if close_fraction > (1.0 - cfg.core_intraday_structure_close_fraction_min):
            return False, "latest 5m breakdown bar closed too weak", meta
        if latest_close > latest_open:
            return False, "latest 5m breakdown bar closed green", meta
        reason = "5m breakdown structure confirmed"

    meta.update(
        {
            "core_intraday_structure_confirmed": True,
            "core_intraday_structure_override_used": True,
            "core_intraday_structure_reason": reason,
            "core_intraday_structure_level": level,
            "core_intraday_structure_vwap": resolved_vwap,
            "core_intraday_structure_vwap_source": vwap_source,
            "core_intraday_structure_bar_close": latest_close,
            "core_intraday_structure_bar_volume_ratio": volume_ratio,
            "core_intraday_structure_bar_close_fraction": close_fraction,
            "core_intraday_structure_consecutive_closes": consecutive_closes,
            "entry_lane": "intraday_structure_continuation",
        }
    )
    return True, reason, meta


async def _resolve_dealer_gamma_context(
    *,
    ticker: str,
    price: float,
    cache: dict[str, dict[str, object]],
) -> dict[str, object]:
    if ticker in cache:
        return dict(cache[ticker])

    meta: dict[str, object] = {
        "dealer_gamma_available": False,
        "dealer_gamma_reason": "unavailable",
        "dealer_gamma_flip_level": None,
        "dealer_gamma_regime": "",
        "dealer_gamma_gex_sign": "",
        "dealer_gamma_nearest_wall": None,
        "dealer_gamma_confidence": 0.0,
        "dealer_gamma_supportive": False,
    }
    if not settings.unusual_whales.enabled or not settings.unusual_whales.api_key:
        meta["dealer_gamma_reason"] = "uw_disabled"
        cache[ticker] = dict(meta)
        return dict(meta)
    try:
        greek_rows, strike_rows = await asyncio.gather(
            unusual_whales.get_greek_exposure(ticker, timeframe="2M"),
            unusual_whales.get_spot_exposures_by_strike(ticker, limit=200),
            return_exceptions=True,
        )
    except Exception as exc:
        meta["dealer_gamma_reason"] = f"request_failed:{exc.__class__.__name__}"
        cache[ticker] = dict(meta)
        return dict(meta)

    greek_rows = greek_rows if isinstance(greek_rows, list) else []
    strike_rows = strike_rows if isinstance(strike_rows, list) else []
    if not strike_rows:
        meta["dealer_gamma_reason"] = "no_strike_rows"
        cache[ticker] = dict(meta)
        return dict(meta)

    try:
        snapshot = build_gamma_snapshot_from_uw(
            symbol=ticker,
            greek_rows=greek_rows,
            strike_rows=strike_rows,
        )
        regime = classify_gamma_regime(
            symbol=ticker,
            price=price,
            flip_level=float(snapshot.get("flip_level") or 0.0),
            gex_sign=str(snapshot.get("gex_sign") or "unknown"),
            gex_magnitude=float(snapshot.get("gex_magnitude") or 0.0),
            nearest_wall=snapshot.get("nearest_wall"),
            provider="uw",
        )
    except Exception as exc:
        meta["dealer_gamma_reason"] = f"classify_failed:{exc.__class__.__name__}"
        cache[ticker] = dict(meta)
        return dict(meta)

    meta.update(
        {
            "dealer_gamma_available": True,
            "dealer_gamma_reason": "ok",
            "dealer_gamma_flip_level": float(snapshot.get("flip_level") or 0.0),
            "dealer_gamma_regime": regime.regime,
            "dealer_gamma_gex_sign": regime.gex_sign,
            "dealer_gamma_nearest_wall": snapshot.get("nearest_wall"),
            "dealer_gamma_confidence": float(regime.confidence or 0.0),
        }
    )
    cache[ticker] = dict(meta)
    return dict(meta)


def _dealer_gamma_supports_tape_setup(
    *,
    option_type: OptionType,
    price: float,
    gamma_meta: dict[str, object],
) -> tuple[bool, str]:
    if not bool(gamma_meta.get("dealer_gamma_available")):
        return False, str(gamma_meta.get("dealer_gamma_reason") or "gamma_unavailable")

    regime = str(gamma_meta.get("dealer_gamma_regime") or "")
    flip_level = float(gamma_meta.get("dealer_gamma_flip_level") or 0.0)
    if settings.dealer_tape_flow.require_trend_gamma_regime and regime != "trend":
        return False, f"gamma_regime={regime or 'unknown'}"
    if flip_level <= 0:
        return False, "gamma_flip_missing"
    if option_type == OptionType.CALL and price < flip_level:
        return False, f"price_below_gamma_flip ({price:.2f}<{flip_level:.2f})"
    if option_type == OptionType.PUT and price > flip_level:
        return False, f"price_above_gamma_flip ({price:.2f}>{flip_level:.2f})"
    return True, "gamma_aligned"


async def _evaluate_dealer_tape_flow_thesis(
    *,
    ticker: str,
    bars: list[Bar],
    snap: dict[str, object],
    now_et: datetime,
    avg_dollar_volume_20: float,
    intraday_bar_cache: dict[str, list[object] | None],
    gamma_cache: dict[str, dict[str, object]],
    flow_rows: list[dict[str, object]] | None,
) -> dict[str, object] | None:
    cfg = settings.dealer_tape_flow
    if not _should_use_dealer_tape_flow():
        return None
    if not market_clock.is_market_open(now_et):
        return {
            "matched": False,
            "primary_reason": "market_not_open",
            "reason": "dealer tape requires live regular-session evaluation",
        }
    has_fresh_flow_rows = bool(flow_rows)
    if cfg.tickers and ticker not in cfg.tickers and not has_fresh_flow_rows:
        return {
            "matched": False,
            "primary_reason": "ticker_not_enabled",
            "reason": f"{ticker} not in dealer_tape_flow allowlist and has no fresh alert flow",
        }
    if len(bars) < 20:
        return {
            "matched": False,
            "primary_reason": "insufficient_bars",
            "reason": f"insufficient daily bars: {len(bars)} < 20",
        }
    if avg_dollar_volume_20 < cfg.min_avg_dollar_volume_20:
        return {
            "matched": False,
            "primary_reason": "illiquid_underlying",
            "reason": (
                f"adv20=${avg_dollar_volume_20:,.0f} < " f"${cfg.min_avg_dollar_volume_20:,.0f}"
            ),
        }

    snap_last = _coerce_optional_float(snap.get("last"))
    snap_vwap = _coerce_optional_float(snap.get("vwap"))
    if snap_last is None or snap_last <= 0:
        return {
            "matched": False,
            "primary_reason": "snapshot_last_missing",
            "reason": "snapshot last unavailable",
        }

    session_bars = await _load_regular_session_intraday_bars(
        ticker=ticker,
        now_et=now_et,
        cache=intraday_bar_cache,
        lookback_days=cfg.intraday_bar_lookback_days,
    )
    if not session_bars:
        return {
            "matched": False,
            "primary_reason": "session_bars_missing",
            "reason": "no regular-session 5m bars available",
        }

    resolved_vwap, vwap_source = _resolve_session_vwap(
        session_bars=session_bars, snap_vwap=snap_vwap
    )
    if resolved_vwap is None or resolved_vwap <= 0:
        return {
            "matched": False,
            "primary_reason": "session_vwap_missing",
            "reason": "session vwap unavailable",
        }
    latest_metrics = _build_latest_session_bar_metrics(
        session_bars=session_bars,
        lookback_bars=max(2, int(cfg.volume_lookback_bars)),
    )
    if latest_metrics is None:
        return {
            "matched": False,
            "primary_reason": "insufficient_intraday_bars",
            "reason": "not enough 5m bars for dealer tape quality check",
        }

    prior_day_low = float(bars[-1].low)
    prior_day_high = float(bars[-1].high)
    prior_close = float(bars[-1].close)
    sma20 = sum(b.close for b in bars[-20:]) / 20.0
    price_vs_sma20_pct = ((snap_last / sma20) - 1.0) if sma20 > 0 else 0.0
    if price_vs_sma20_pct > cfg.max_price_vs_sma20_pct:
        return {
            "matched": False,
            "primary_reason": "not_damaged_enough",
            "reason": (
                f"price_vs_sma20={price_vs_sma20_pct:+.2%} > " f"{cfg.max_price_vs_sma20_pct:+.2%}"
            ),
        }

    intraday_chg = ((snap_last / prior_close) - 1.0) if prior_close > 0 else 0.0
    session_low = min(float(getattr(bar, "low", snap_last) or snap_last) for bar in session_bars)
    gamma_meta = await _resolve_dealer_gamma_context(
        ticker=ticker, price=snap_last, cache=gamma_cache
    )
    flow_result = evaluate_primary_flow_signal(
        flow_rows,
        underlying_price=snap_last,
        current_date=now_et.date(),
        flow_min_premium=float(settings.uw.flow_min_premium),
        flow_strong_premium=float(settings.uw.flow_strong_premium),
        require_ask_side=bool(settings.uw.flow_require_ask_side),
        require_volume_gt_oi=bool(settings.uw.flow_require_volume_gt_oi),
        flow_max_dte_days=int(settings.uw.flow_max_dte_days),
        flow_fail_closed_on_missing=bool(settings.uw.flow_fail_closed_on_missing),
    )

    breakdown_pass = (
        cfg.breakdown_enabled
        and latest_metrics["latest_close"]
        <= prior_day_low * (1.0 - cfg.breakdown_prior_day_break_pct)
        and snap_last <= prior_day_low * (1.0 - cfg.breakdown_prior_day_break_pct)
        and latest_metrics["latest_close"] < resolved_vwap
        and snap_last < resolved_vwap
        and intraday_chg <= -cfg.breakdown_intraday_move_min
        and latest_metrics["volume_ratio"] >= cfg.breakdown_volume_ratio_min
        and latest_metrics["close_fraction"] <= cfg.breakdown_close_fraction_max
        and latest_metrics["latest_close"] <= latest_metrics["latest_open"]
    )
    if breakdown_pass:
        gamma_ok = True
        gamma_reason = "gamma_not_required"
        if cfg.require_gamma_alignment:
            gamma_ok, gamma_reason = _dealer_gamma_supports_tape_setup(
                option_type=OptionType.PUT,
                price=snap_last,
                gamma_meta=gamma_meta,
            )
        if gamma_ok:
            return {
                "matched": True,
                "thesis_direction": Direction.SHORT,
                "option_type": OptionType.PUT,
                "setup_type": "breakdown_continuation",
                "reason": (
                    f"{ticker} dealer tape PUT (pd_low break, vwap reject, "
                    f"rv={latest_metrics['volume_ratio']:.2f}x, intraday={intraday_chg:+.2%}, "
                    f"gamma={gamma_reason})"
                ),
                "intraday_chg": intraday_chg,
                "volume_ratio": float(latest_metrics["volume_ratio"]),
                "price_vs_sma20_pct": price_vs_sma20_pct,
                "prior_day_level": prior_day_low,
                "session_vwap": resolved_vwap,
                "session_vwap_source": vwap_source,
                "flow_primary_direction": flow_result.direction,
                "flow_primary_confidence": float(flow_result.confidence or 0.0),
                "flow_primary_premium": float(flow_result.premium or 0.0),
                "thesis_size_multiplier": 1.0,
                **gamma_meta,
            }

    first_thirty_high = max(
        float(getattr(bar, "high", snap_last) or snap_last)
        for bar in session_bars[: min(len(session_bars), 6)]
    )
    recent_close_window = [
        float(getattr(bar, "close", 0.0) or 0.0) for bar in session_bars[-4:-1] if bar is not None
    ]
    recent_close_break = bool(recent_close_window) and latest_metrics["latest_close"] >= max(
        recent_close_window
    )
    reversal_pass = (
        cfg.reversal_enabled
        and session_low <= prior_day_low * (1.0 - cfg.reversal_flush_below_prior_low_min)
        and latest_metrics["latest_close"] > prior_close
        and snap_last > prior_close * (1.0 + cfg.reversal_intraday_move_min)
        and latest_metrics["latest_close"] > resolved_vwap
        and snap_last > resolved_vwap
        and latest_metrics["volume_ratio"] >= cfg.reversal_volume_ratio_min
        and latest_metrics["close_fraction"] >= cfg.reversal_close_fraction_min
        and latest_metrics["latest_close"] >= latest_metrics["latest_open"]
        and (
            len(session_bars) < 6
            or latest_metrics["latest_close"] >= first_thirty_high
            or recent_close_break
        )
    )
    if reversal_pass:
        gamma_ok = True
        gamma_reason = "gamma_not_required"
        if cfg.require_gamma_alignment:
            gamma_ok, gamma_reason = _dealer_gamma_supports_tape_setup(
                option_type=OptionType.CALL,
                price=snap_last,
                gamma_meta=gamma_meta,
            )
        if gamma_ok:
            return {
                "matched": True,
                "thesis_direction": Direction.LONG,
                "option_type": OptionType.CALL,
                "setup_type": "capitulation_reversal",
                "reason": (
                    f"{ticker} dealer tape CALL (flush/reclaim, vwap hold, "
                    f"rv={latest_metrics['volume_ratio']:.2f}x, intraday={intraday_chg:+.2%}, "
                    f"gamma={gamma_reason})"
                ),
                "intraday_chg": intraday_chg,
                "volume_ratio": float(latest_metrics["volume_ratio"]),
                "price_vs_sma20_pct": price_vs_sma20_pct,
                "prior_day_level": prior_day_high,
                "prior_close_level": prior_close,
                "session_vwap": resolved_vwap,
                "session_vwap_source": vwap_source,
                "flow_primary_direction": flow_result.direction,
                "flow_primary_confidence": float(flow_result.confidence or 0.0),
                "flow_primary_premium": float(flow_result.premium or 0.0),
                "thesis_size_multiplier": float(cfg.reversal_position_size_multiplier),
                **gamma_meta,
            }

    return {
        "matched": False,
        "primary_reason": "dealer_tape_criteria_not_met",
        "reason": (
            f"dealer tape unmet (intraday={intraday_chg:+.2%}, "
            f"rv={latest_metrics['volume_ratio']:.2f}x, price_vs_sma20={price_vs_sma20_pct:+.2%})"
        ),
        "intraday_chg": intraday_chg,
        "volume_ratio": float(latest_metrics["volume_ratio"]),
        "price_vs_sma20_pct": price_vs_sma20_pct,
        **gamma_meta,
    }


def _resolve_effective_freshness_max_bars(
    *,
    ticker: str,
    market_regime: Regime | None,
    session_regime_label: str | None,
) -> tuple[int, bool]:
    cfg = settings.freshness_gate
    is_index_etf = ticker in INDEX_ETF_TICKERS
    max_bars = cfg.max_bars_index_etf if is_index_etf else cfg.max_bars_stock
    widened = False
    if market_regime == Regime.HIGH_VOL and str(session_regime_label or "").lower() == "chop":
        extra_bars = (
            cfg.high_vol_chop_extra_bars_index_etf
            if is_index_etf
            else cfg.high_vol_chop_extra_bars_stock
        )
        if extra_bars > 0:
            max_bars += extra_bars
            widened = True
    return max_bars, widened


def _has_grinding_put_continuation(
    *,
    closes: list[float],
    intraday_chg: float,
    volume_ratio: float,
    market_regime: Regime | None,
    session_regime_label: str | None,
) -> tuple[bool, dict[str, float | int | bool]]:
    cfg = settings.freshness_gate
    if (
        not cfg.grinding_put_continuation_enabled
        or market_regime != Regime.HIGH_VOL
        or str(session_regime_label or "").lower() != "chop"
    ):
        return False, {}
    lookback = int(cfg.grinding_put_lookback_bars)
    if len(closes) < lookback:
        return False, {}
    window = closes[-lookback:]
    start_close = float(window[0] or 0.0)
    prev_close = float(window[-2] or 0.0) if lookback >= 2 else 0.0
    end_close = float(window[-1] or 0.0)
    if start_close <= 0.0 or prev_close <= 0.0 or end_close <= 0.0:
        return False, {}
    cumulative_move = (end_close / start_close) - 1.0
    last_bar_move = (end_close / prev_close) - 1.0
    down_intervals = sum(
        1 for left, right in zip(window[:-1], window[1:], strict=False) if right < left
    )
    lowest_close_in_window = end_close <= min(window)
    enough_cumulative_move = cumulative_move <= -cfg.grinding_put_cumulative_move_min
    enough_last_bar_move = last_bar_move <= -cfg.grinding_put_last_bar_move_min
    enough_volume = volume_ratio >= cfg.grinding_put_volume_ratio_min
    intraday_aligned = intraday_chg <= 0.0
    enough_down_intervals = down_intervals >= max(2, lookback - 2)
    passed = (
        enough_cumulative_move
        and enough_last_bar_move
        and enough_volume
        and intraday_aligned
        and enough_down_intervals
        and lowest_close_in_window
    )
    return passed, {
        "grinding_put_lookback_bars": lookback,
        "grinding_put_cumulative_move_pct": cumulative_move,
        "grinding_put_last_bar_move_pct": last_bar_move,
        "grinding_put_down_intervals": down_intervals,
        "grinding_put_lowest_close_in_window": lowest_close_in_window,
        "grinding_put_volume_ok": enough_volume,
        "grinding_put_intraday_aligned": intraday_aligned,
    }


def _resolve_flow_primary_rank_score(*, confidence: float, tide_bias_adjustment: float) -> float:
    return round((max(confidence, 0.0) * 0.10) + max(tide_bias_adjustment, 0.0), 4)


def _should_use_uw_phase2_priority(now_et: datetime | None) -> bool:
    if settings.trade_mode != "options":
        return False
    if not (
        bool(settings.uw.next_session_rank_influence_enabled)
        or bool(settings.uw.next_session_ai_budget_priority_enabled)
        or bool(settings.uw.next_session_enrichment_priority_enabled)
    ):
        return False
    if now_et is None or not market_clock.is_market_open(now_et):
        return False
    minutes_since_open = market_clock.minutes_since_open(now_et)
    return 0 <= minutes_since_open <= _UW_PHASE2_EARLY_SESSION_MAX_MIN


def _load_uw_phase2_prep_snapshot(
    now_et: datetime | None,
) -> tuple[dict[str, dict[str, object]], str]:
    if not _should_use_uw_phase2_priority(now_et):
        return {}, "phase2_inactive"
    if now_et is None:
        return {}, "missing_now_et"

    prep_date = now_et.date()
    snapshot_path = (
        _UW_PHASE2_PREP_DIR / f"uw_next_session_prep_{prep_date.strftime('%Y%m%d')}.json"
    )
    if not snapshot_path.exists():
        logger.info("[UW_PHASE2] Prep artifact missing for %s — ignoring", prep_date.isoformat())
        return {}, "artifact_missing"

    try:
        payload = json.loads(snapshot_path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("[UW_PHASE2] Prep artifact malformed at %s: %s", snapshot_path, exc)
        return {}, "artifact_malformed"

    if not isinstance(payload, dict):
        logger.warning("[UW_PHASE2] Prep artifact malformed at %s: payload not dict", snapshot_path)
        return {}, "artifact_malformed"

    payload_date = str(payload.get("prep_date") or "").strip()
    if payload_date != prep_date.isoformat():
        logger.info(
            "[UW_PHASE2] Prep artifact stale (%s != %s) — ignoring",
            payload_date or "missing",
            prep_date.isoformat(),
        )
        return {}, "artifact_stale"

    board = payload.get("board")
    if not isinstance(board, list):
        logger.warning(
            "[UW_PHASE2] Prep artifact malformed at %s: board missing/list invalid", snapshot_path
        )
        return {}, "artifact_malformed"

    symbol_map: dict[str, dict[str, object]] = {}
    for row in board:
        if not isinstance(row, dict):
            continue
        symbol = str(row.get("symbol") or "").strip().upper()
        if not symbol:
            continue
        symbol_map[symbol] = row

    logger.info(
        "[UW_PHASE2] Loaded prep artifact %s with %s symbols",
        payload_date,
        len(symbol_map),
    )
    return symbol_map, payload_date


def _resolve_uw_phase2_priority_boost(
    prep_row: dict[str, object] | None,
    *,
    artifact_date: str,
) -> tuple[float, str]:
    if not isinstance(prep_row, dict):
        return 0.0, "uw_prep_no_match"

    tier = str(prep_row.get("uw_trust_tier") or "").strip().upper()
    session_label = str(prep_row.get("session_label") or "").strip().lower()
    regular_hours_confirmed = bool(prep_row.get("regular_hours_confirmed"))
    stale_flow = bool(prep_row.get("stale_flow_flag"))
    likely_closing_flow = bool(prep_row.get("likely_closing_flow"))
    multileg_heavy = bool(prep_row.get("multileg_heavy"))

    if stale_flow:
        return 0.0, f"uw_prep_{artifact_date}_stale"
    if likely_closing_flow:
        return 0.0, f"uw_prep_{artifact_date}_closing_like"
    if multileg_heavy:
        return 0.0, f"uw_prep_{artifact_date}_multileg_heavy"

    if (
        tier == "A"
        and regular_hours_confirmed
        and session_label in {"regular_confirmed", "mixed_with_regular"}
    ):
        return 3.0, f"uw_prep_{artifact_date}_tier_a_regular_confirmed"
    if (
        tier == "B"
        and regular_hours_confirmed
        and session_label in {"regular_confirmed", "mixed_with_regular"}
    ):
        return 1.5, f"uw_prep_{artifact_date}_tier_b_regular_confirmed"
    if tier == "A" and session_label == "mixed_with_regular":
        return 1.0, f"uw_prep_{artifact_date}_tier_a_mixed_with_regular"
    if tier == "C" or session_label in {"premarket_only", "postmarket_only", "mixed_off_hours"}:
        return 0.0, f"uw_prep_{artifact_date}_context_only"
    return 0.0, f"uw_prep_{artifact_date}_no_effect"


def _compute_phase2_base_priority(signal: Signal) -> float:
    snapshot_volume = float(signal.fingerprint.get("snapshot_volume", 0.0) or 0.0)
    flow_rank = float(signal.fingerprint.get("flow_primary_rank_score", 0.0) or 0.0)
    return min(snapshot_volume / 1_000_000.0, 20.0) + (flow_rank * 10.0)


def _apply_uw_phase2_priority_ordering(
    queue: list[tuple[Signal, object, object, object]],
    *,
    now_et: datetime | None,
    stage_label: str,
) -> list[tuple[Signal, object, object, object]]:
    if not queue or not _should_use_uw_phase2_priority(now_et):
        return queue

    prep_rows_by_symbol, artifact_date = _load_uw_phase2_prep_snapshot(now_et)
    if not prep_rows_by_symbol:
        return queue

    decorated: list[tuple[float, float, int, tuple[Signal, object, object, object]]] = []
    matched_count = 0
    original_order = [item[0].ticker for item in queue]
    for index, item in enumerate(queue):
        sig = item[0]
        prep_row = prep_rows_by_symbol.get(sig.ticker)
        boost, reason = _resolve_uw_phase2_priority_boost(prep_row, artifact_date=artifact_date)
        if prep_row is not None:
            matched_count += 1
        if isinstance(sig.fingerprint, dict):
            sig.fingerprint["uw_phase2_snapshot_matched"] = prep_row is not None
            sig.fingerprint["uw_phase2_artifact_date"] = artifact_date
            sig.fingerprint["uw_phase2_priority_boost"] = float(boost)
            sig.fingerprint["uw_phase2_reason"] = reason
            sig.fingerprint["uw_phase2_trust_tier"] = (
                str(prep_row.get("uw_trust_tier") or "") if prep_row else ""
            )
        base_priority = _compute_phase2_base_priority(sig)
        effective_priority = base_priority + boost
        decorated.append((effective_priority, base_priority, -index, item))

    reordered = [item for _, _, _, item in sorted(decorated, reverse=True)]
    changed_count = sum(
        1
        for before, after in zip(
            original_order, [item[0].ticker for item in reordered], strict=False
        )
        if before != after
    )
    logger.info(
        "[UW_PHASE2] %s ordering applied: artifact_date=%s matched=%s changed=%s",
        stage_label,
        artifact_date,
        matched_count,
        changed_count,
    )
    return reordered


def _resolve_active_options_position_size_multiplier(
    options_policy: OptionsModePolicy | None = None,
) -> float:
    if settings.trade_mode != "options":
        return 1.0
    return (options_policy or _resolve_active_options_policy()).position_size_multiplier


def _resolve_live_vix_value(
    *,
    features: dict | None = None,
    direction_decision=None,
    default: float = 20.0,
) -> float:
    """Return the best available live VIX reading for scan-cycle decisions."""
    if features:
        raw = features.get("vix")
        if raw is not None:
            try:
                value = float(raw)
            except (TypeError, ValueError):
                value = 0.0
            if value > 0:
                return value
    if direction_decision is not None:
        try:
            value = float(getattr(direction_decision, "vix_level", 0.0) or 0.0)
        except (TypeError, ValueError):
            value = 0.0
        if value > 0:
            return value
    return float(regime_classifier.get_latest_vix(default))


def _use_mechanical_paper_aggressive_approval(
    options_policy: OptionsModePolicy | None = None,
) -> bool:
    if not settings.ai_verdict.paper_aggressive_mechanical_approval_enabled:
        return False
    if not settings.is_paper or settings.trade_mode != "options":
        return False
    policy = options_policy or _resolve_active_options_policy()
    return policy is not None and policy.mode_name == "aggressive"


def _evaluate_macro_momentum_thesis(
    *,
    ticker: str,
    bars: list[Bar],
    snap: dict,
    now_et: datetime | None,
    bypass_tickers_check: bool = False,
) -> dict[str, object] | None:
    """Return an optional macro-momentum thesis for configured high-beta names.

    This path is intentionally narrow and opt-in. It only activates when the
    feature is enabled and the ticker is explicitly allowlisted, so the default
    Minervini flow remains untouched.

    bypass_tickers_check=True skips the allowlist/enabled check — used by the
    intraday crash flip path when a large catalyst overrides Minervini stage.
    """
    cfg = settings.macro_momentum
    if not bypass_tickers_check and (not cfg.enabled or ticker not in cfg.tickers):
        return None
    if len(bars) < 20:
        return {
            "matched": False,
            "primary_reason": "insufficient_bars",
            "reason": f"insufficient bars: {len(bars)} < 20",
        }

    snap_last = float(snap.get("last") or 0.0)
    snap_volume = float(snap.get("volume") or 0.0)
    snapshot_prev_close = float(snap.get("prev_close") or 0.0)
    closes = [b.close for b in bars]
    volumes = [b.volume for b in bars]
    baseline_closes = closes
    baseline_volumes = volumes

    # Alpaca daily bars can include today's in-progress session. Use the
    # snapshot's explicit prev_close when available, and keep rolling baselines
    # anchored to completed sessions only.
    if now_et is not None and len(bars) >= 2:
        try:
            last_bar_et = bars[-1].bar_time.astimezone(now_et.tzinfo)
            if last_bar_et.date() == now_et.date():
                baseline_closes = closes[:-1]
                baseline_volumes = volumes[:-1]
        except Exception:
            baseline_closes = closes
            baseline_volumes = volumes

    prev_close = snapshot_prev_close or (baseline_closes[-1] if baseline_closes else 0.0)
    sma20 = sum(baseline_closes[-20:]) / 20.0 if len(baseline_closes) >= 20 else 0.0
    avg_vol20 = sum(baseline_volumes[-20:]) / 20.0 if len(baseline_volumes) >= 20 else 0.0
    if snap_last <= 0 or prev_close <= 0 or sma20 <= 0 or avg_vol20 <= 0:
        return {
            "matched": False,
            "primary_reason": "invalid_snapshot_or_history",
            "reason": (
                f"invalid data (last={snap_last:.2f}, prev_close={prev_close:.2f}, "
                f"sma20={sma20:.2f}, avg_vol20={avg_vol20:.0f})"
            ),
        }

    intraday_chg = (snap_last / prev_close) - 1.0
    price_vs_sma20_pct = (snap_last / sma20) - 1.0
    volume_ratio, expected_volume_now, volume_curve_fraction = _time_adjusted_relative_volume(
        avg_daily_volume=avg_vol20,
        intraday_volume=snap_volume,
        now_et=now_et,
    )

    direction: Direction | None = None
    thesis_direction: Direction | None = None
    option_type: OptionType | None = None
    if (
        intraday_chg >= cfg.min_intraday_move_pct
        and volume_ratio >= cfg.min_time_adjusted_relative_volume
        and price_vs_sma20_pct >= cfg.min_price_vs_sma20_pct
    ):
        direction = Direction.LONG
        thesis_direction = Direction.LONG
        option_type = OptionType.CALL
    elif (
        intraday_chg <= -cfg.min_intraday_move_pct
        and volume_ratio >= cfg.min_time_adjusted_relative_volume
        and price_vs_sma20_pct <= -cfg.min_price_vs_sma20_pct
    ):
        direction = Direction.LONG
        thesis_direction = Direction.SHORT
        option_type = OptionType.PUT

    if option_type is None or thesis_direction is None or direction is None:
        details: list[str] = []
        primary_reason = "weak_intraday_move"
        if abs(intraday_chg) < cfg.min_intraday_move_pct:
            details.append(
                f"intraday={intraday_chg:+.2%} inside +/-{cfg.min_intraday_move_pct:.2%} trigger"
            )
        else:
            if volume_ratio < cfg.min_time_adjusted_relative_volume:
                primary_reason = "low_relative_volume"
                details.append(
                    f"rv={volume_ratio:.2f}x < {cfg.min_time_adjusted_relative_volume:.2f}x"
                )
            if intraday_chg > 0 and price_vs_sma20_pct < cfg.min_price_vs_sma20_pct:
                if primary_reason == "weak_intraday_move":
                    primary_reason = "price_not_aligned"
                details.append(
                    f"bullish move below sma20 ({price_vs_sma20_pct:+.2%} < "
                    f"{cfg.min_price_vs_sma20_pct:+.2%})"
                )
            elif intraday_chg < 0 and price_vs_sma20_pct > -cfg.min_price_vs_sma20_pct:
                if primary_reason == "weak_intraday_move":
                    primary_reason = "price_not_aligned"
                details.append(
                    f"bearish move above sma20 ({price_vs_sma20_pct:+.2%} > "
                    f"{-cfg.min_price_vs_sma20_pct:+.2%})"
                )
            if not details:
                details.append("criteria not met")
        return {
            "matched": False,
            "primary_reason": primary_reason,
            "reason": "; ".join(details),
            "intraday_chg": intraday_chg,
            "volume_ratio": volume_ratio,
            "price_vs_sma20_pct": price_vs_sma20_pct,
            "expected_volume_now": expected_volume_now,
            "volume_curve_fraction": volume_curve_fraction,
        }

    return {
        "matched": True,
        "direction": direction,
        "thesis_direction": thesis_direction,
        "option_type": option_type,
        "intraday_chg": intraday_chg,
        "volume_ratio": volume_ratio,
        "price_vs_sma20_pct": price_vs_sma20_pct,
        "expected_volume_now": expected_volume_now,
        "volume_curve_fraction": volume_curve_fraction,
        "reason": (
            f"{ticker} {option_type.value.upper()} macro momentum "
            f"(intraday={intraday_chg:+.2%}, rv={volume_ratio:.2f}x, "
            f"price_vs_sma20={price_vs_sma20_pct:+.2%})"
        ),
    }


async def _evaluate_macro_momentum_recovery_thesis(
    *,
    ticker: str,
    bars: list[Bar],
    snap: dict[str, object],
    now_et: datetime,
    intraday_bar_cache: dict[str, list[object] | None],
) -> dict[str, object] | None:
    """Allow macro momentum names to enter on a confirmed repair rally.

    This keeps the recovery logic inside the existing macro momentum lane rather
    than adding a new thesis source. The trade is still long-only and still
    requires time-adjusted volume support; the difference is that we accept a
    prior-day-high + VWAP reclaim even before the 20-day breakout freshness path
    would normally mark the move as "fresh".
    """

    cfg = settings.macro_momentum
    if not cfg.enabled or ticker not in cfg.tickers:
        return None
    if len(bars) < 20:
        return None

    snap_last = float(snap.get("last") or 0.0)
    snap_volume = float(snap.get("volume") or 0.0)
    snapshot_prev_close = float(snap.get("prev_close") or 0.0)
    closes = [b.close for b in bars]
    volumes = [b.volume for b in bars]
    baseline_closes = closes
    baseline_volumes = volumes

    if len(bars) >= 2:
        try:
            last_bar_et = bars[-1].bar_time.astimezone(now_et.tzinfo)
            if last_bar_et.date() == now_et.date():
                baseline_closes = closes[:-1]
                baseline_volumes = volumes[:-1]
        except Exception:
            baseline_closes = closes
            baseline_volumes = volumes

    prev_close = snapshot_prev_close or (baseline_closes[-1] if baseline_closes else 0.0)
    sma20 = sum(baseline_closes[-20:]) / 20.0 if len(baseline_closes) >= 20 else 0.0
    avg_vol20 = sum(baseline_volumes[-20:]) / 20.0 if len(baseline_volumes) >= 20 else 0.0
    if snap_last <= 0 or prev_close <= 0 or sma20 <= 0 or avg_vol20 <= 0:
        return None

    intraday_chg = (snap_last / prev_close) - 1.0
    if intraday_chg <= 0:
        return None

    price_vs_sma20_pct = (snap_last / sma20) - 1.0
    volume_ratio, expected_volume_now, volume_curve_fraction = _time_adjusted_relative_volume(
        avg_daily_volume=avg_vol20,
        intraday_volume=snap_volume,
        now_et=now_et,
    )
    if volume_ratio < cfg.min_time_adjusted_relative_volume:
        return None

    (
        recovery_breakout_ok,
        _recovery_reason,
        recovery_breakout_meta,
    ) = await _evaluate_intraday_recovery_breakout(
        ticker=ticker,
        option_type=OptionType.CALL,
        bars=bars,
        snap=snap,
        now_et=now_et,
        cache=intraday_bar_cache,
    )
    if not recovery_breakout_ok:
        return None

    return {
        "matched": True,
        "direction": Direction.LONG,
        "thesis_direction": Direction.LONG,
        "option_type": OptionType.CALL,
        "setup_type": "recovery_breakout",
        "intraday_chg": intraday_chg,
        "volume_ratio": volume_ratio,
        "price_vs_sma20_pct": price_vs_sma20_pct,
        "expected_volume_now": expected_volume_now,
        "volume_curve_fraction": volume_curve_fraction,
        "recovery_breakout_meta": dict(recovery_breakout_meta),
        "reason": (
            f"{ticker} CALL macro momentum recovery "
            f"(intraday={intraday_chg:+.2%}, rv={volume_ratio:.2f}x, "
            f"price_vs_sma20={price_vs_sma20_pct:+.2%})"
        ),
    }


def _describe_signal_setup(signal: Signal) -> str:
    thesis_source = _resolve_signal_thesis_source(signal)
    if thesis_source == "reversal":
        return "Reversal"
    if thesis_source == "dealer_tape_flow":
        setup_type = str((signal.fingerprint or {}).get("dealer_tape_setup_type") or "").strip()
        if setup_type:
            return f"Dealer tape ({setup_type.replace('_', ' ')})"
        return "Dealer tape"
    if thesis_source == "uw_flow":
        return "UW flow"
    if thesis_source == "macro_momentum":
        return "Macro momentum"
    fingerprint = signal.fingerprint or {}
    if fingerprint.get("stage2"):
        return "Stage 2"
    if fingerprint.get("stage4"):
        return "Stage 4"
    return "Directional setup"


def _resolve_ai_setup_code(signal: Signal) -> str:
    fingerprint = signal.fingerprint or {}
    if fingerprint.get("thesis_source") == "dealer_tape_flow":
        return "dealer_tape_flow"
    if fingerprint.get("thesis_source") == "macro_momentum":
        return "macro_momentum"
    if fingerprint.get("stage2"):
        return "stage2"
    if fingerprint.get("stage4"):
        return "stage4"
    return "directional"


def _ensure_scan_counter_container(
    scan_summary: dict[str, object],
    key: str,
    *,
    allowed_keys: tuple[str, ...] | None = None,
) -> dict[str, int]:
    container = scan_summary.setdefault(key, {})
    if not isinstance(container, dict):
        container = {}
        scan_summary[key] = container
    if allowed_keys is not None:
        for item in allowed_keys:
            container.setdefault(item, 0)
    return container  # type: ignore[return-value]


def _record_pipeline_pass(
    scan_summary: dict[str, object],
    stage: str,
    *,
    amount: int = 1,
) -> None:
    funnel_counts = _ensure_scan_counter_container(
        scan_summary,
        "funnel_counts",
        allowed_keys=_FUNNEL_STAGE_KEYS,
    )
    funnel_counts[stage] = int(funnel_counts.get(stage, 0) or 0) + max(int(amount), 0)


def _classify_block_category(
    *,
    stage: str,
    reason: str,
    key_risk: str = "",
) -> str:
    normalized_reason = f"{stage} {key_risk} {reason}".lower()
    if (
        stage in {"premium_cap", "portfolio_risk"}
        or "portfolio_risk" in normalized_reason
        or "premium headroom" in normalized_reason
        or "net delta" in normalized_reason
        or "gross vega" in normalized_reason
        or "gross gamma" in normalized_reason
    ):
        return "portfolio_risk"
    if (
        stage in {"macro_filter"}
        or "earnings" in normalized_reason
        or "fomc" in normalized_reason
        or "macro" in normalized_reason
    ):
        return "event_risk"
    if (
        stage in {"contract_filter"}
        or "spread" in normalized_reason
        or "quote" in normalized_reason
        or "open interest" in normalized_reason
        or "volume" in normalized_reason
        or "contract" in normalized_reason
        or "liquid" in normalized_reason
    ):
        return "liquidity"
    if (
        stage in {"ev_veto"}
        or "ev proxy" in normalized_reason
        or "iv too expensive" in normalized_reason
        or "iv_expensiveness" in normalized_reason
        or "option economics" in normalized_reason
    ):
        return "option_economics"
    if stage in {"freshness_gate"} or "freshness" in normalized_reason:
        return "freshness_gate"
    if (
        stage in {"signal_gate"}
        or "stage2" in normalized_reason
        or "stage4" in normalized_reason
        or "rr_ratio" in normalized_reason
        or "same bar" in normalized_reason
        or "underlying_quality" in normalized_reason
    ):
        return "signal_quality"
    if stage in {"ai_approval"} or "timeout -> reject" in normalized_reason:
        return "ai_quality"
    return "catastrophic_risk"


def _reason_code_from_stage_and_reason(
    *,
    stage: str,
    reason: str | None,
    key_risk: str = "",
    verdict: str = "",
) -> str:
    """Return a stable machine-readable reason code for block analytics."""
    stage_text = str(stage or "").strip().lower()
    reason_text = str(reason or "").strip().lower()
    key_risk_text = str(key_risk or "").strip().lower()
    verdict_text = str(verdict or "").strip().lower()
    combined = " ".join(part for part in (stage_text, key_risk_text, reason_text) if part)

    if reason_text and re.fullmatch(r"[a-z0-9_]+", reason_text):
        return reason_text

    prefixed_reason, sep, _rest = reason_text.partition(":")
    if sep and re.fullmatch(r"[a-z0-9_]+", prefixed_reason.strip()):
        if prefixed_reason.strip() == "portfolio_risk" and "missing greeks" in reason_text:
            return "data_quality_missing_greeks"
        return prefixed_reason.strip()

    if "missing greeks" in combined:
        return "data_quality_missing_greeks"
    if "not an approval label" in combined:
        return "ai_label_not_approved"
    if "timeout -> reject" in combined or key_risk_text == "ai_timeout":
        return "ai_timeout"
    if (
        key_risk_text == "contract_unavailable"
        or "no tradable live option contract/quote" in combined
    ):
        return "contract_unavailable"
    if key_risk_text == "iv_expensiveness" or "iv too expensive" in combined:
        return "iv_expensiveness"
    if key_risk_text == "underlying_quality" or "underlying quality" in combined:
        return "underlying_quality"
    if "wide spread" in combined:
        return "wide_spread"
    if "open interest too low" in combined:
        return "low_open_interest"
    if "option volume too low" in combined:
        return "low_option_volume"
    if "quote unusable" in combined:
        return "unusable_quote"
    if "delta out of range" in combined:
        return "delta_out_of_range"
    if "dte out of range" in combined:
        return "dte_out_of_range"
    if "rr_ratio" in combined:
        return "rr_ratio"
    if "freshness" in combined:
        return "freshness_gate"
    if "stage2" in combined:
        return "stage2_blocked"
    if "stage4" in combined:
        return "stage4_blocked"
    if "enrichment error" in combined:
        return "ai_enrichment_error"
    if "conviction" in combined and "threshold" in combined:
        return "ai_conviction_below_threshold"
    if stage_text == "ai_approval" and verdict_text == "reject":
        return "ai_explicit_reject"
    if stage_text == "macro_filter":
        return "macro_block"
    if stage_text == "signal_gate":
        return "signal_gate_block"
    if stage_text == "contract_filter":
        return "contract_filter_block"
    return f"{stage_text or 'unknown'}_block"


def _record_hard_block(
    scan_summary: dict[str, object],
    *,
    stage: str,
    reason: str,
    category: str | None = None,
    key_risk: str = "",
    reason_code: str | None = None,
) -> None:
    audit = scan_summary.setdefault(
        "hard_block_audit",
        {
            "by_category": {},
            "by_stage": {},
            "by_reason": {},
            "by_reason_code": {},
        },
    )
    if not isinstance(audit, dict):
        audit = {"by_category": {}, "by_stage": {}, "by_reason": {}, "by_reason_code": {}}
        scan_summary["hard_block_audit"] = audit

    category_counts = audit.setdefault("by_category", {})
    stage_counts = audit.setdefault("by_stage", {})
    reason_counts = audit.setdefault("by_reason", {})
    reason_code_counts = audit.setdefault("by_reason_code", {})
    assert isinstance(category_counts, dict)
    assert isinstance(stage_counts, dict)
    assert isinstance(reason_counts, dict)
    assert isinstance(reason_code_counts, dict)

    resolved_category = category or _classify_block_category(
        stage=stage,
        reason=reason,
        key_risk=key_risk,
    )
    resolved_reason_code = reason_code or _reason_code_from_stage_and_reason(
        stage=stage,
        reason=reason,
        key_risk=key_risk,
    )
    category_counts[resolved_category] = int(category_counts.get(resolved_category, 0) or 0) + 1
    stage_counts[stage] = int(stage_counts.get(stage, 0) or 0) + 1
    reason_counts[reason] = int(reason_counts.get(reason, 0) or 0) + 1
    reason_code_counts[resolved_reason_code] = (
        int(reason_code_counts.get(resolved_reason_code, 0) or 0) + 1
    )


def _freshness_reason_bucket(reason: str) -> str:
    text = str(reason or "").strip()
    if not text:
        return "unknown"
    bucket, sep, _rest = text.partition(":")
    normalized = bucket.strip()
    return normalized if sep and normalized else text


def _record_freshness_block(scan_summary: dict[str, object], reason: str) -> None:
    scan_summary["freshness_blocked"] = int(scan_summary.get("freshness_blocked", 0) or 0) + 1
    scan_summary["freshness_blocked_count"] = (
        int(scan_summary.get("freshness_blocked_count", 0) or 0) + 1
    )
    grouped_reasons = scan_summary.setdefault("freshness_block_reasons", {})
    if not isinstance(grouped_reasons, dict):
        grouped_reasons = {}
        scan_summary["freshness_block_reasons"] = grouped_reasons
    bucket = _freshness_reason_bucket(reason)
    grouped_reasons[bucket] = int(grouped_reasons.get(bucket, 0) or 0) + 1


def _fmt_freshness_metric(
    value: object,
    *,
    precision: int = 2,
    scale: float = 1.0,
    suffix: str = "",
) -> str:
    numeric = _coerce_optional_float(value)
    if numeric is None:
        return "n/a"
    return f"{numeric * scale:.{precision}f}{suffix}"


def _log_freshness_event(
    *,
    ticker: str,
    option_type: OptionType,
    event: str,
    reason: str,
    meta: dict[str, object] | None = None,
) -> None:
    payload = meta or {}
    logger.info(
        "  %s: %s option_type=%s reason=%s volume_ratio=%s close_fraction=%s "
        "consecutive_closes=%s trigger_level=%s vwap=%s break_distance=%s intraday_change=%s",
        ticker,
        event,
        option_type.name,
        reason,
        _fmt_freshness_metric(
            payload.get("core_intraday_structure_bar_volume_ratio", payload.get("volume_ratio")),
            precision=2,
            suffix="x",
        ),
        _fmt_freshness_metric(
            payload.get("core_intraday_structure_bar_close_fraction"),
            precision=1,
            scale=100.0,
            suffix="%",
        ),
        int(payload.get("core_intraday_structure_consecutive_closes", 0) or 0),
        _fmt_freshness_metric(
            payload.get("core_intraday_structure_level", payload.get("prior_level")), precision=2
        ),
        _fmt_freshness_metric(payload.get("core_intraday_structure_vwap"), precision=2),
        _fmt_freshness_metric(
            payload.get("live_break_distance_pct", payload.get("break_distance_pct")),
            precision=2,
            scale=100.0,
            suffix="%",
        ),
        _fmt_freshness_metric(payload.get("intraday_chg"), precision=2, scale=100.0, suffix="%"),
    )


def _format_top_reason_counts(reason_counts: dict[str, object], *, limit: int = 3) -> str:
    if not reason_counts:
        return "none"
    ranked = sorted(
        (
            (str(reason), int(count or 0))
            for reason, count in reason_counts.items()
            if int(count or 0) > 0
        ),
        key=lambda item: (-item[1], item[0]),
    )
    if not ranked:
        return "none"
    return ", ".join(f"{reason}={count}" for reason, count in ranked[: max(int(limit), 1)])


def _resolve_late_near_miss_payload(
    *,
    symbol: str,
    option_type: OptionType,
    now_et: datetime,
    reason: str,
    rv_actual: float,
    rv_threshold: float | None,
    intraday_chg_actual: float,
    intraday_chg_threshold: float | None,
    break_distance_actual: float,
    break_distance_threshold: float | None,
    spot_price_actual: float | None,
    near_miss_context: dict[str, object],
) -> dict[str, object]:
    return {
        "timestamp": now_et,
        "symbol": symbol,
        "reject_stage": "freshness_gate",
        "reject_reason": reason,
        "rv_actual": rv_actual,
        "rv_threshold": rv_threshold,
        "intraday_chg_actual": intraday_chg_actual,
        "intraday_chg_threshold": intraday_chg_threshold,
        "break_distance_actual": break_distance_actual,
        "break_distance_threshold": break_distance_threshold,
        "spot_price_actual": spot_price_actual,
        "flow_primary_detected": bool(near_miss_context.get("flow_primary_detected")),
        "flow_primary_direction": str(near_miss_context.get("flow_primary_direction") or "")
        or None,
        "flow_primary_confidence": (
            float(near_miss_context.get("flow_primary_confidence", 0.0) or 0.0)
            if near_miss_context.get("flow_primary_confidence") is not None
            else None
        ),
        "flow_primary_reason_code": str(near_miss_context.get("flow_primary_reason_code") or "")
        or None,
        "avg_dollar_volume_20": (
            float(near_miss_context.get("avg_dollar_volume_20", 0.0) or 0.0)
            if near_miss_context.get("avg_dollar_volume_20") is not None
            else None
        ),
        "liquid_adv_threshold": (
            float(near_miss_context.get("liquid_adv_threshold", 0.0) or 0.0)
            if near_miss_context.get("liquid_adv_threshold") is not None
            else None
        ),
        "liquid_underlying": bool(near_miss_context.get("liquid_underlying")),
        "side": option_type.name,
    }


def _annotate_rv_bypass_candidate(
    *,
    meta: dict,
    option_type: OptionType,
    volume_ratio: float,
    intraday_chg: float,
    ticker: str | None = None,
    is_index_etf: bool = False,
    session_regime_label: str | None = None,
    flow_qualified: bool = False,
    live_break_distance: float | None = None,
    bars_since_event: int | None = None,
) -> str | None:
    cfg = settings.freshness_gate
    direction_confirmed = (
        intraday_chg >= cfg.rv_bypass_tier1_intraday_min
        if option_type == OptionType.CALL
        else intraday_chg <= -cfg.rv_bypass_tier1_intraday_min
    )
    tier: str | None = None
    if volume_ratio >= cfg.rv_bypass_tier2_rv_threshold:
        tier = "tier2"
    elif volume_ratio >= cfg.rv_bypass_tier1_rv_threshold and direction_confirmed:
        tier = "tier1"

    meta["rv_bypass_shadow_admit"] = bool(tier and cfg.rv_bypass_shadow_mode)
    meta["rv_bypass_active_admit"] = bool(tier and not cfg.rv_bypass_shadow_mode)
    meta["rv_bypass_tier"] = tier
    meta["rv_bypass_direction_confirmed"] = direction_confirmed
    meta["rv_bypass_shadow_mode"] = cfg.rv_bypass_shadow_mode
    if tier:
        meta["rv_bypass_reason"] = f"{tier}_rv_bypass"

    if ticker is not None:
        try:
            from engine.rv_bypass_telemetry import write_rv_bypass_decision_row

            write_rv_bypass_decision_row(
                path=cfg.rv_bypass_telemetry_path,
                ticker=ticker,
                side=option_type.name,
                tier=tier,
                volume_ratio=volume_ratio,
                intraday_chg=intraday_chg,
                direction_confirmed=direction_confirmed,
                shadow_mode=cfg.rv_bypass_shadow_mode,
                is_index_etf=is_index_etf,
                session_regime=session_regime_label,
                flow_qualified=flow_qualified,
                live_break_distance=live_break_distance,
                bars_since_event=bars_since_event,
            )
        except Exception as exc:  # noqa: BLE001 — telemetry must never break the trade path
            logger.warning("RV bypass telemetry write failed: %s", exc, exc_info=True)
    return tier


def _evaluate_late_call_high_rv_chop_override(
    *,
    ticker: str,
    is_index_etf: bool,
    volume_ratio: float,
    intraday_chg: float,
    live_break_distance: float,
    bars_since_event: int,
    call_rv_bypass_block_reason: str | None,
    flow_qualified: bool,
    session_regime_label: str | None,
    now_et: datetime | None,
) -> tuple[bool, str | None, str | None]:
    """Decide whether the late-CALL high-RV chop override should admit.

    Background — chg-2026-05-05. See CLAUDE.md "Late CALL high-RV chop
    override" entry for the full counter-factual analysis. The current
    `_call_rv_bypass_block_reason` returns ``rv_bypass_blocked_chop_no_flow_below_trigger``
    when (chop session + below-trigger + no flow). 30 days of paper rejections
    show the rv>=20x sub-bucket has a 70.6% direction-aware win rate — the
    block is over-cutting at the high-RV tail.

    Returns ``(should_admit, decision_kind, reject_reason)`` where:
    * ``should_admit`` — True iff the lane is enabled and not in shadow mode.
    * ``decision_kind`` — one of ``"admit"``, ``"shadow_admit"``, ``"reject"``,
      or ``None`` when the lane does not apply (no telemetry emitted).
    * ``reject_reason`` — non-None only when ``decision_kind == "reject"``;
      a short label for the failing criterion (telemetry-only).

    The lane only fires when the SOLE blocker is ``chop_no_flow_below_trigger``
    — if any of the existing standard / high-RV-bypass / HMC paths admit on
    their own, the override never runs (it lives inside the else-branch
    after those paths). Index ETFs are excluded because the counter-factual
    bucket for index ETFs at high RV is too small (n<5) to support the
    relaxation.

    **Stale-event guard** (chg-2026-05-05, post-review): the override
    explicitly enforces ``bars_since_event <= call_continuation_rv_bypass_max_bars_since_event``
    so candidates that are stale relative to the underlying breakout cannot
    be admitted via this lane. Without this guard the new lane would have
    silently bypassed ``_has_stale_rv_bypass_continuation_risk`` in
    [engine/trade_expression/selector.py](engine/trade_expression/selector.py),
    which only inspects lanes whose ``entry_lane`` contains ``rv_bypass`` or
    equals ``call_continuation`` — re-opening the exact stale-chop continuation
    risk that check was created to close. The selector regex is also
    extended to cover the override as defense-in-depth.
    """

    cfg = settings.freshness_gate

    if not cfg.late_call_high_rv_chop_override_enabled:
        return False, None, None
    if is_index_etf:
        return False, None, None
    # Apply ONLY to the chop_no_flow blocked subset — that is the population
    # the counter-factual measured. Other block reasons (stale, no_flow) have
    # smaller n in the dataset and different population-level edge.
    if call_rv_bypass_block_reason != "rv_bypass_blocked_chop_no_flow_below_trigger":
        return False, None, None
    # Defense in depth: if real flow is qualified, the standard rv-bypass
    # path should already admit — never reroute through the override.
    if flow_qualified:
        return False, None, None

    fail_reason: str | None = None
    if volume_ratio < cfg.late_call_high_rv_chop_override_min_rv:
        fail_reason = (
            f"rv_below_threshold:{volume_ratio:.1f}x<"
            f"{cfg.late_call_high_rv_chop_override_min_rv:.1f}x"
        )
    elif live_break_distance < cfg.late_call_high_rv_chop_override_min_break_distance:
        fail_reason = (
            f"break_below_floor:{live_break_distance:.2%}<"
            f"{cfg.late_call_high_rv_chop_override_min_break_distance:.1%}"
        )
    elif intraday_chg < cfg.late_call_high_rv_chop_override_min_intraday:
        fail_reason = (
            f"intraday_below_floor:{intraday_chg:.2%}<"
            f"{cfg.late_call_high_rv_chop_override_min_intraday:.2%}"
        )
    elif (
        bars_since_event < 0
        or bars_since_event > cfg.call_continuation_rv_bypass_max_bars_since_event
    ):
        # Stale-event guard. The downstream selector
        # `_has_stale_rv_bypass_continuation_risk` would normally reject
        # `chop_no_flow_below_trigger` candidates with `bars_since_event > 10`,
        # but only inspects lanes whose `entry_lane` contains `rv_bypass`. The
        # override uses a distinct lane name, so we enforce the same staleness
        # cap here. Reuses `call_continuation_rv_bypass_max_bars_since_event`
        # so a single setting drives both the existing bypass and this override.
        fail_reason = (
            f"stale_event:bars_since_event={bars_since_event}>"
            f"{cfg.call_continuation_rv_bypass_max_bars_since_event}"
        )
    elif not _bypass_time_window_ok(
        cfg.late_call_high_rv_chop_override_max_minutes_before_close,
        now_et,
    ):
        fail_reason = "late_session_window"

    decision_kind: str
    should_admit: bool
    if fail_reason is not None:
        decision_kind = "reject"
        should_admit = False
    elif cfg.late_call_high_rv_chop_override_shadow_mode:
        decision_kind = "shadow_admit"
        should_admit = False
    else:
        decision_kind = "admit"
        should_admit = True

    try:
        _write_late_high_rv_chop_telemetry(
            ticker=ticker,
            decision_kind=decision_kind,
            volume_ratio=volume_ratio,
            intraday_chg=intraday_chg,
            live_break_distance=live_break_distance,
            session_regime_label=session_regime_label,
            now_et=now_et,
            fail_reason=fail_reason,
        )
    except Exception as exc:  # noqa: BLE001 — telemetry must never break the trade path
        logger.warning("late_high_rv_chop_override telemetry write failed: %s", exc, exc_info=True)

    logger.info(
        "[late_high_rv_chop_review] ticker=%s decision=%s rv=%.1fx intraday=%.2f%% "
        "brk=%.2f%% session_regime=%s reason=%s",
        ticker,
        decision_kind,
        volume_ratio,
        intraday_chg * 100.0,
        live_break_distance * 100.0,
        session_regime_label or "n/a",
        fail_reason or "ok",
    )

    return should_admit, decision_kind, fail_reason


def _write_late_high_rv_chop_telemetry(
    *,
    ticker: str,
    decision_kind: str,
    volume_ratio: float,
    intraday_chg: float,
    live_break_distance: float,
    session_regime_label: str | None,
    now_et: datetime | None,
    fail_reason: str | None,
) -> None:
    """Append one row per override evaluation to the telemetry CSV.

    Schema is frozen — new columns must be appended, never reordered.
    """
    cfg = settings.freshness_gate
    path = Path(cfg.late_call_high_rv_chop_override_telemetry_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    is_new = not path.exists()
    ts = (now_et or market_clock.now_et()).isoformat()
    with path.open("a", newline="") as handle:
        writer = csv.writer(handle)
        if is_new:
            writer.writerow(
                [
                    "timestamp",
                    "ticker",
                    "decision_kind",
                    "volume_ratio",
                    "intraday_chg",
                    "live_break_distance",
                    "session_regime",
                    "fail_reason",
                ]
            )
        writer.writerow(
            [
                ts,
                ticker,
                decision_kind,
                f"{volume_ratio:.4f}",
                f"{intraday_chg:.6f}",
                f"{live_break_distance:.6f}",
                session_regime_label or "",
                fail_reason or "",
            ]
        )


def _call_rv_bypass_block_reason(
    *,
    bars_since_event: int,
    live_break_distance: float,
    near_miss_context: dict[str, float | str | bool | None],
    session_regime_label: str | None,
) -> str | None:
    cfg = settings.freshness_gate
    flow_detected = bool(near_miss_context.get("flow_primary_detected", False))
    near_trigger = live_break_distance >= cfg.call_continuation_rv_bypass_near_trigger_min
    stale_event = (
        bars_since_event < 0
        or bars_since_event > cfg.call_continuation_rv_bypass_max_bars_since_event
    )
    session_regime = str(session_regime_label or "").strip().lower()

    if flow_detected or near_trigger:
        return None

    if cfg.call_continuation_rv_bypass_block_chop_without_flow and session_regime == "chop":
        return "rv_bypass_blocked_chop_no_flow_below_trigger"
    if cfg.call_continuation_rv_bypass_require_flow_or_near_trigger and stale_event:
        return "rv_bypass_blocked_stale_no_flow_below_trigger"
    if cfg.call_continuation_rv_bypass_require_flow_or_near_trigger:
        return "rv_bypass_blocked_no_flow_below_trigger"
    return None


def _persist_late_near_miss_with_diagnostics(
    *,
    near_miss_payload: dict[str, object] | None,
    flow_primary_result,
    intraday_confirmation_ok: bool,
    recovery_regime_active: bool,
    flow_freshness_reason_code: str,
    recovery_probe_min_confidence: float,
    uw_flow_primary_mode_enabled: bool,
    uw_flow_override_enabled: bool,
    uw_recovery_probe_override_enabled: bool,
) -> None:
    if not near_miss_payload:
        return

    payload = dict(near_miss_payload)
    payload.update(
        {
            "flow_freshness_qualifies": bool(getattr(flow_primary_result, "qualifies", False)),
            "flow_freshness_strong_premium": bool(
                getattr(flow_primary_result, "strong_premium", False)
            ),
            "flow_freshness_confidence": float(
                getattr(flow_primary_result, "confidence", 0.0) or 0.0
            ),
            "flow_freshness_confidence_threshold": float(recovery_probe_min_confidence),
            "intraday_confirmation_ok": bool(intraday_confirmation_ok),
            "recovery_regime_active": bool(recovery_regime_active),
            "uw_flow_primary_mode_enabled": bool(uw_flow_primary_mode_enabled),
            "uw_flow_override_enabled": bool(uw_flow_override_enabled),
            "uw_recovery_probe_override_enabled": bool(uw_recovery_probe_override_enabled),
            "flow_freshness_reason_code": str(flow_freshness_reason_code or "") or None,
        }
    )
    side = str(payload.pop("side", "") or "").upper()
    if side == "PUT":
        persist_same_bar_bearish_near_miss(**payload)
    else:
        persist_stale_call_near_miss(**payload)


def _select_freshness_unusual_whales_row(
    rows: list[dict[str, object]],
) -> dict[str, object] | None:
    if not rows:
        return None

    regular_rows = [row for row in rows if str(row.get("market_time") or "").strip().lower() == "r"]
    candidates = regular_rows or rows
    return max(
        candidates,
        key=lambda row: _coerce_optional_float(row.get("total_volume") or row.get("volume")) or 0.0,
    )


async def _apply_freshness_live_data_overrides(
    ticker: str,
    snap: dict[str, object],
    *,
    now_et: datetime,
    cache: dict[str, dict[str, object] | None],
    scan_summary: dict[str, object],
) -> dict[str, object]:
    if settings.freshness_gate.live_volume_source != "unusual_whales":
        return snap

    if ticker not in cache:
        cache[ticker] = _select_freshness_unusual_whales_row(
            await unusual_whales.get_stock_ohlc(
                ticker,
                "1d",
                date=now_et.date().isoformat(),
                limit=10,
            )
        )

    row = cache.get(ticker)
    if not row:
        scan_summary["freshness_live_volume_missing_count"] = (
            int(scan_summary.get("freshness_live_volume_missing_count", 0) or 0) + 1
        )
        return snap

    updated = dict(snap)
    applied = False

    whale_last = _coerce_optional_float(row.get("close"))
    if whale_last is not None and whale_last > 0:
        updated["last"] = whale_last
        applied = True

    whale_volume = _coerce_optional_float(row.get("total_volume"))
    if whale_volume is None or whale_volume <= 0:
        whale_volume = _coerce_optional_float(row.get("volume"))
    if whale_volume is not None and whale_volume > 0:
        updated["volume"] = whale_volume
        applied = True

    if not applied:
        scan_summary["freshness_live_volume_missing_count"] = (
            int(scan_summary.get("freshness_live_volume_missing_count", 0) or 0) + 1
        )
        return snap

    scan_summary["freshness_live_volume_override_applied_count"] = (
        int(scan_summary.get("freshness_live_volume_override_applied_count", 0) or 0) + 1
    )
    updated["source"] = f"{snap.get('source') or 'alpaca'}+unusual_whales:freshness"
    return updated


def _diff_usage_snapshots(
    before: dict[str, object],
    after: dict[str, object],
) -> dict[str, object]:
    before_total = int(before.get("total_calls", 0) or 0)
    after_total = int(after.get("total_calls", 0) or 0)
    before_success = int(before.get("successful_calls", 0) or 0)
    after_success = int(after.get("successful_calls", 0) or 0)
    before_failed = int(before.get("failed_calls", 0) or 0)
    after_failed = int(after.get("failed_calls", 0) or 0)

    before_buckets = before.get("by_bucket")
    after_buckets = after.get("by_bucket")
    before_bucket_counts = before_buckets if isinstance(before_buckets, dict) else {}
    after_bucket_counts = after_buckets if isinstance(after_buckets, dict) else {}
    delta_buckets: dict[str, int] = {}
    for bucket in set(before_bucket_counts) | set(after_bucket_counts):
        delta = int(after_bucket_counts.get(bucket, 0) or 0) - int(
            before_bucket_counts.get(bucket, 0) or 0
        )
        if delta > 0:
            delta_buckets[bucket] = delta

    return {
        "total_calls": max(0, after_total - before_total),
        "successful_calls": max(0, after_success - before_success),
        "failed_calls": max(0, after_failed - before_failed),
        "by_bucket": dict(sorted(delta_buckets.items())),
    }


def _format_reversal_status_line(
    direction_decision,
    reversal_whale_result=None,
) -> str:
    def _confidence_text(value: object) -> str:
        try:
            numeric = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return "N/A"
        return f"{numeric:.2f}"

    whale_verdict = str(getattr(reversal_whale_result, "verdict", "") or "").strip().lower()
    whale_reason = str(getattr(reversal_whale_result, "reason", "") or "").strip() or "n/a"
    whale_confidence = _confidence_text(getattr(reversal_whale_result, "confidence", None))

    if whale_verdict == "veto":
        return (
            "REVERSAL STATUS: vetoed by whale "
            f"(reason={whale_reason}, confidence={whale_confidence})"
        )

    if direction_decision is None:
        return "REVERSAL STATUS: direction assessment unavailable"

    bias = getattr(getattr(direction_decision, "bias", None), "value", "unknown")
    intraday_conflict = bool(getattr(direction_decision, "intraday_conflict", False))
    if not bool(getattr(direction_decision, "is_reversal", False)):
        return (
            "REVERSAL STATUS: not triggered "
            f"(bias={bias}, conflict={'yes' if intraday_conflict else 'no'})"
        )

    reversal_info = getattr(direction_decision, "reversal_info", None)
    reversal_type = getattr(reversal_info, "reversal_type", "unknown")
    reversal_strength = float(getattr(reversal_info, "strength", 0.0) or 0.0)
    prefix = (
        "REVERSAL STATUS: " f"type={reversal_type} strength={reversal_strength:.2f} bias={bias}"
    )

    if whale_verdict == "confirm":
        return (
            f"{prefix} confirmed by whale "
            f"(reason={whale_reason}, confidence={whale_confidence})"
        )
    if whale_verdict == "neutral":
        return (
            f"{prefix} active without whale confirmation "
            f"(reason={whale_reason}, confidence={whale_confidence})"
        )
    if whale_verdict:
        return (
            f"{prefix} active with whale verdict={whale_verdict} "
            f"(reason={whale_reason}, confidence={whale_confidence})"
        )
    return f"{prefix} active (whale confirmation not run)"


def _apply_whale_filter_to_macro_passed(
    macro_passed: list[tuple],
    *,
    scan_summary: dict[str, object],
    logger: object,
) -> list[tuple]:
    filtered: list[tuple] = []

    for sig, verdict, enrichment, macro_size_multiplier, option_quote in macro_passed:
        whale_result = whale_engine.evaluate_signal(sig, enrichment)
        sig.fingerprint["whale_filter_reason"] = whale_result.reason
        sig.fingerprint["whale_filter_allow"] = whale_result.allow
        sig.fingerprint["whale_score_adjust"] = whale_result.score_adjust
        sig.fingerprint["whale_trade_score"] = whale_result.trade_score
        sig.fingerprint["whale_size_boost_multiplier"] = (
            whale_engine.resolve_paper_size_boost_multiplier(
                ticker=sig.ticker,
                is_reversal_trade=bool(sig.fingerprint.get("is_reversal_trade")),
                whale_trade_score=whale_result.trade_score,
            )
        )

        if not whale_result.allow:
            logger.info("  WHALE BLOCK: %s — %s", sig.ticker, whale_result.reason)
            _record_hard_block(
                scan_summary,
                stage="whale_filter",
                reason=str(whale_result.reason or "whale filter block"),
                category=(
                    "event_risk" if whale_result.reason == "event_risk_flow" else "whale_filter"
                ),
            )
            continue

        if whale_result.score_adjust > 0:
            logger.info(
                "  WHALE BOOST: %s — +%d rank score",
                sig.ticker,
                whale_result.score_adjust,
            )

        filtered.append((sig, verdict, enrichment, macro_size_multiplier, option_quote))

    return filtered


def _average_dollar_volume_lookback(
    bars: list[Bar],
    *,
    lookback: int = 20,
) -> float:
    if not bars:
        return 0.0
    recent = bars[-lookback:]
    if not recent:
        return 0.0
    total = sum(float(bar.close) * float(bar.volume) for bar in recent)
    return total / len(recent)


def _passes_mechanical_underlying_quality(
    signal: Signal,
    bars: list[Bar],
    *,
    snapshot_price: float,
    options_policy: OptionsModePolicy,
) -> tuple[bool, str, float]:
    ticker = signal.ticker.upper()
    avg_dollar_volume_20 = _average_dollar_volume_lookback(bars, lookback=20)

    if not _is_live_scan_warmup_eligible_ticker(ticker):
        return False, "non-standard ticker", avg_dollar_volume_20
    if snapshot_price < options_policy.min_underlying_price:
        return (
            False,
            f"price ${snapshot_price:.2f} below ${options_policy.min_underlying_price:.2f}",
            avg_dollar_volume_20,
        )
    if avg_dollar_volume_20 < options_policy.min_underlying_adv20:
        return (
            False,
            (
                f"ADV20 ${avg_dollar_volume_20/1_000_000:.1f}M below "
                f"${options_policy.min_underlying_adv20/1_000_000:.0f}M"
            ),
            avg_dollar_volume_20,
        )
    return True, "ok", avg_dollar_volume_20


def _build_mechanical_approval_verdict(
    signal: Signal,
    option_quote: OptionQuote,
    *,
    avg_dollar_volume_20: float,
) -> AIVerdictResult:
    def _safe_int(value: object) -> int:
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    def _safe_float(value: object) -> float:
        try:
            return float(value or 0.0)
        except (TypeError, ValueError):
            return 0.0

    volume = _safe_int(getattr(option_quote, "volume", 0))
    open_interest = _safe_int(getattr(option_quote, "open_interest", 0))
    spread_pct = _safe_float(getattr(option_quote, "spread_pct", 0.0))
    dte = _safe_int(getattr(option_quote, "dte", 0))

    conviction = 65
    conviction += min(10, max(0, len(signal.confirming_indicators) - 1) * 5)
    if signal.fingerprint.get("snapshot_volume", 0) >= 2_000_000:
        conviction += 5
    if volume > 0:
        conviction += 5
    if open_interest >= 500:
        conviction += 5
    conviction = max(55, min(90, conviction))

    key_risk = "theta_decay"
    if spread_pct > 0.08:
        key_risk = "spread_widening"
    elif dte <= 7:
        key_risk = "short_dte_decay"

    reasoning = (
        "Approved mechanically after the full gate and a live option-chain preflight. "
        f"Underlying liquidity is strong (~${avg_dollar_volume_20/1_000_000:.0f}M ADV20) "
        "and the selected contract has a tradable live quote."
    )

    return AIVerdictResult(
        conviction=conviction,
        recommendation="buy",
        reasoning=reasoning,
        key_risk=key_risk,
    )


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
        if isinstance(rsi, int | float) and rsi >= 50:
            confirming.append("rsi_bullish")
        if isinstance(macd_histogram, int | float) and macd_histogram > 0:
            confirming.append("macd_bullish")
    else:
        if isinstance(rsi, int | float) and rsi <= 50:
            confirming.append("rsi_bearish")
        if isinstance(macd_histogram, int | float) and macd_histogram < 0:
            confirming.append("macd_bearish")

    if isinstance(adx, int | float) and adx >= 20:
        confirming.append("adx_trending")
    if volume_surge:
        confirming.append("volume_surge")

    return confirming


async def _load_local_daily_bars(instrument_id: int, ticker: str | None = None) -> list[dict]:
    """Load daily bars for a symbol.

    Tries Alpaca live adjusted bars first (no local data needed, works for any
    symbol immediately). Falls back to the local DB `bars` table if Alpaca
    is unavailable or returns insufficient data.
    """
    if ticker:
        try:
            from datetime import timedelta

            from data.execution import execution_broker

            end = datetime.now(UTC)
            start = end - timedelta(days=380)  # 380 calendar days ≈ 265 trading days
            broker_bars = await execution_broker.get_bars(ticker, "1Day", start, end, limit=280)
            if len(broker_bars) >= 30:
                return [
                    {
                        "instrument_id": instrument_id,
                        "bar_time": b.timestamp,
                        "open": b.open,
                        "high": b.high,
                        "low": b.low,
                        "close": b.close,
                        "volume": b.volume,
                    }
                    for b in reversed(broker_bars)  # most recent first to match DB order
                ]
        except Exception as exc:
            logger.debug("Alpaca bars fetch failed for %s, falling back to DB: %s", ticker, exc)

    return await db.fetch(
        "SELECT * FROM bars WHERE instrument_id = $1 AND timeframe = '1d' "
        "ORDER BY bar_time DESC LIMIT 260",
        instrument_id,
    )


async def _load_local_daily_bar_coverage(instrument_id: int):
    return await db.fetchrow(
        "SELECT COUNT(*) AS cnt, MAX(bar_time) AS last_bar "
        "FROM bars WHERE instrument_id = $1 AND timeframe = '1d'",
        instrument_id,
    )


def _build_instrument_map(rows: list[dict]) -> dict[str, dict]:
    return {
        r["ticker"]: {
            "instrument_id": r["instrument_id"],
            "ticker": r["ticker"],
            "gics_sector": r["gics_sector"] or "",
            "beta_to_spy": float(r["beta_to_spy"] or 1.0),
        }
        for r in rows
    }


async def _ensure_instrument_row(ticker: str) -> tuple[int | None, bool]:
    existing_id = await db.fetchval(
        "SELECT instrument_id FROM instruments WHERE ticker = $1",
        ticker,
    )
    if existing_id is not None:
        return int(existing_id), False

    try:
        created_id = await db.fetchval(
            "INSERT INTO instruments (ticker, name, gics_sector, gics_industry, in_watchlist) "
            "VALUES ($1, $1, 'Unknown', 'Unknown', false) "
            "ON CONFLICT (ticker) DO UPDATE SET name = EXCLUDED.name "
            "RETURNING instrument_id",
            ticker,
        )
        return (int(created_id), True) if created_id is not None else (None, False)
    except Exception:
        row = await db.fetchrow(
            "SELECT instrument_id FROM instruments WHERE ticker = $1",
            ticker,
        )
        if row and row.get("instrument_id") is not None:
            return int(row["instrument_id"]), False
        return None, False


def _is_live_scan_warmup_eligible_ticker(ticker: str) -> bool:
    normalized = str(ticker or "").strip().upper()
    if not _LIVE_SCAN_ELIGIBLE_TICKER_RE.fullmatch(normalized):
        return False
    if len(normalized) == 5 and normalized[-1] in _NON_OPTIONABLE_FIVE_CHAR_SUFFIXES:
        return False
    return True


def _filter_live_scan_candidate_tickers(tickers: list[str]) -> tuple[list[str], list[str]]:
    accepted: list[str] = []
    rejected: list[str] = []
    seen: set[str] = set()

    for ticker in tickers:
        normalized = str(ticker or "").strip().upper()
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        if _is_live_scan_warmup_eligible_ticker(normalized):
            accepted.append(normalized)
        else:
            rejected.append(normalized)

    return accepted, rejected


def _apply_index_etf_exclusion(
    merged: list[str],
    *,
    trade_mode: str,
    exclude_index_etfs: bool,
) -> tuple[list[str], list[str]]:
    # Owned by run_index_reaction in options mode; in stock mode SPY/QQQ/IWM
    # are valid candidates and the flag must not strip them.
    if trade_mode != "options" or not exclude_index_etfs:
        return merged, []
    excluded = [t for t in merged if t in INDEX_ETF_TICKERS]
    if not excluded:
        return merged, []
    remaining = [t for t in merged if t not in INDEX_ETF_TICKERS]
    return remaining, excluded


def _resolve_live_scan_warmup_budget_sec() -> int:
    try:
        return max(0, int(settings.scheduler.live_scan_prep_budget_sec))
    except Exception:
        return _LIVE_SCAN_WARMUP_BUDGET_SEC


def _resolve_live_scan_snapshot_price_floor() -> float:
    options_policy = _resolve_active_options_policy()
    if options_policy is not None:
        return float(options_policy.min_underlying_price)
    return 10.0


def _filter_snapshot_prices_by_min_price(
    snapshots_by_ticker: dict[str, dict],
    *,
    min_price: float,
) -> tuple[dict[str, dict], list[tuple[str, float]]]:
    accepted: dict[str, dict] = {}
    rejected: list[tuple[str, float]] = []

    for ticker, snapshot in snapshots_by_ticker.items():
        price = float(snapshot.get("last", 0.0) or 0.0)
        if price < min_price:
            rejected.append((ticker, price))
            continue
        accepted[ticker] = snapshot

    return accepted, rejected


def _needs_same_cycle_warmup(
    coverage_row,
    *,
    now_utc: datetime,
) -> bool:
    count = int(coverage_row["cnt"] or 0) if coverage_row else 0
    last_bar = coverage_row["last_bar"] if coverage_row else None
    if count < settings.data.feature_warmup_bars:
        return True
    if last_bar is None:
        return True
    return last_bar < now_utc - timedelta(days=_READINESS_MAX_BAR_AGE_DAYS)


async def _prepare_priced_tickers_for_scan(
    tickers: list[str],
    instrument_map: dict[str, dict],
    *,
    now_utc: datetime,
    logger,
) -> tuple[dict[str, dict], dict[str, int]]:
    prep_stats = {
        "instrument_created": 0,
        "backfill_requested": 0,
        "backfilled_tickers": 0,
        "backfilled_bars": 0,
        "backfill_errors": 0,
        "backfill_deferred": 0,
    }
    if not tickers:
        return instrument_map, prep_stats

    warmup_budget_sec = _resolve_live_scan_warmup_budget_sec()
    deadline = time.monotonic() + warmup_budget_sec
    backfill_targets: list[str] = []
    for ticker in tickers:
        inst_row = instrument_map.get(ticker)
        inst_id = int(inst_row["instrument_id"]) if inst_row is not None else None
        if inst_id is None:
            if not _is_live_scan_warmup_eligible_ticker(ticker):
                continue
            inst_id, created = await _ensure_instrument_row(ticker)
            if created:
                prep_stats["instrument_created"] += 1
        if inst_id is None:
            continue
        coverage_row = await _load_local_daily_bar_coverage(inst_id)
        if _needs_same_cycle_warmup(coverage_row, now_utc=now_utc):
            backfill_targets.append(ticker)

    if backfill_targets:
        prep_stats["backfill_requested"] = len(backfill_targets)
        logger.info(
            "Same-cycle scan prep: enrolling/warming %s priced tickers",
            len(backfill_targets),
        )
        batch_size = max(1, settings.scheduler.scan_prep_backfill_batch_size)
        for start in range(0, len(backfill_targets), batch_size):
            remaining_budget = deadline - time.monotonic()
            if remaining_budget <= 0:
                prep_stats["backfill_deferred"] = len(backfill_targets) - start
                logger.info(
                    "Same-cycle scan prep hit %ss budget; deferring %s tickers",
                    warmup_budget_sec,
                    prep_stats["backfill_deferred"],
                )
                break
            batch = backfill_targets[start : start + batch_size]
            try:
                batch_stats = await asyncio.wait_for(
                    backfill.backfill_daily(
                        batch,
                        concurrency=min(_LIVE_SCAN_WARMUP_CONCURRENCY, len(batch)),
                    ),
                    timeout=remaining_budget,
                )
            except TimeoutError:
                prep_stats["backfill_deferred"] = len(backfill_targets) - start
                logger.warning(
                    "Same-cycle scan prep timed out after %.1fs; deferring %s tickers",
                    max(0.0, remaining_budget),
                    prep_stats["backfill_deferred"],
                )
                break
            except Exception as e:
                prep_stats["backfill_errors"] += len(batch)
                logger.warning(
                    "Same-cycle scan prep batch failed for %s tickers: %s",
                    len(batch),
                    e,
                )
                continue
            prep_stats["backfilled_tickers"] += int(batch_stats.get("tickers", 0) or 0)
            prep_stats["backfilled_bars"] += int(batch_stats.get("bars", 0) or 0)
            prep_stats["backfill_errors"] += int(batch_stats.get("errors", 0) or 0)

    refreshed_rows = await db.fetch(
        "SELECT instrument_id, ticker, gics_sector, beta_to_spy FROM instruments"
    )
    return _build_instrument_map(refreshed_rows), prep_stats


# ---------------------------------------------------------------------------
# Freshness gate — lightweight event-based entry filter
# ---------------------------------------------------------------------------
# IV expensiveness gate: reject a contract when its implied vol exceeds HV20
# by this multiple.  Single source of truth: FilterThresholds.max_iv_over_hv.
_MAX_IV_OVER_HV: float = FilterThresholds().max_iv_over_hv

# HMC concurrency counters. `_hmc_open_position_count` is refreshed once per
# scan cycle from the trades table; `_hmc_session_admit_count` is reset to 0 at
# cycle start and incremented after each successful HMC admission. Both are
# read by `_try_hmc_admission` so the evaluator can enforce
# `max_concurrent` / `max_per_session` caps. See I8/I9 in
# docs/hmc_admission_lane_implementation_rules_2026-04-28.md.
_hmc_open_position_count: int = 0
_hmc_session_admit_count: int = 0


async def _refresh_hmc_open_position_count() -> int:
    """Fetch the count of open positions whose entry_lane is an HMC lane.

    `entry_lane` is stored inside the `fingerprint` JSON column on `trades`.
    Returns 0 on any DB error so the lane fails open (caps not enforced) rather
    than blocking the scan cycle.
    """
    try:
        if not db.is_initialized:
            return 0
        row = await db.fetchval(
            """
            SELECT COUNT(*)::int
            FROM trades
            WHERE status = 'open'
              AND fingerprint->>'entry_lane' LIKE 'hmc\\_%' ESCAPE '\\'
            """
        )
        return int(row or 0)
    except Exception as exc:  # noqa: BLE001 — counter is best-effort
        logger.warning("HMC open-position count refresh failed: %s", exc, exc_info=True)
        return 0


def _reset_hmc_session_counters() -> None:
    """Reset per-cycle HMC counters. Called at scan cycle init."""
    global _hmc_session_admit_count
    _hmc_session_admit_count = 0


def _iv_is_too_expensive(quote_iv: float, hv_20: float) -> bool:
    """Return True when the option's IV exceeds HV20 × _MAX_IV_OVER_HV.

    Silently bypasses the check (returns False) when ``hv_20 == 0`` —
    consistent with the inline guard that protected both the preflight and
    execution paths before this helper was extracted.
    """
    return hv_20 > 0 and quote_iv > hv_20 * _MAX_IV_OVER_HV


# Spread threshold above which a first-bar entry without institutional flow is blocked.
# First-bar breakouts already carry higher fakeout risk; wide spreads compound that risk
# by making it expensive to exit quickly. Flow confirmation is required to proceed.
_FIRST_BAR_WIDE_SPREAD_THRESHOLD = 0.08


def _first_bar_wide_spread_no_flow(fingerprint: dict, spread_pct: float) -> bool:
    """Return True when the entry should be blocked.

    Blocks when all three hold:
    - entry is same-bar / gap-extension risk, with no confirmation bar
    - no qualified UW flow for this ticker (flow_detected but rejected does not count)
    - option spread exceeds threshold (contract is too illiquid for a risky entry)
    """
    first_bar_or_gap_extension = bool(fingerprint.get("first_bar_exception_used", False)) or bool(
        fingerprint.get("gap_extension_classified", False)
        or str(fingerprint.get("entry_lane") or "").strip().lower() == "gap_extension"
    )
    return (
        first_bar_or_gap_extension
        and not bool(fingerprint.get("flow_qualified", False))
        and spread_pct > _FIRST_BAR_WIDE_SPREAD_THRESHOLD
    )


# Higher-timeframe SMA period for bias alignment check.
_HTF_SMA_PERIOD = 50
_INTRADAY_VOLUME_CURVE = (
    (0, 0.06),
    (5, 0.10),
    (15, 0.16),
    (30, 0.24),
    (60, 0.38),
    (90, 0.49),
    (120, 0.58),
    (180, 0.74),
    (240, 0.84),
    (300, 0.93),
    (390, 1.00),
)


def _intraday_curve_fraction(now_et: datetime | None) -> float:
    """
    Approximate cumulative regular-session volume fraction by time of day.

    This is intentionally lightweight: a fixed front-loaded curve is enough to
    avoid comparing 10:30 ET partial-day volume with a full-day average.
    """
    if now_et is None:
        return 1.0
    if market_clock.is_pre_market(now_et):
        return 0.03
    minutes_since_open = market_clock.minutes_since_open(now_et)
    if minutes_since_open < 0:
        return 1.0
    minutes = max(0, min(minutes_since_open, 390))
    for idx, (minute_mark, fraction) in enumerate(_INTRADAY_VOLUME_CURVE):
        if minutes == minute_mark:
            return fraction
        if minutes < minute_mark:
            prev_minute, prev_fraction = _INTRADAY_VOLUME_CURVE[idx - 1]
            span = max(minute_mark - prev_minute, 1)
            weight = (minutes - prev_minute) / span
            return prev_fraction + ((fraction - prev_fraction) * weight)
    return 1.0


def _time_adjusted_relative_volume(
    *,
    avg_daily_volume: float,
    intraday_volume: float,
    now_et: datetime | None,
) -> tuple[float, float, float]:
    curve_fraction = _intraday_curve_fraction(now_et)
    expected_volume_now = max(avg_daily_volume * curve_fraction, 1.0)
    volume_ratio = intraday_volume / expected_volume_now if avg_daily_volume > 0 else 0.0
    return volume_ratio, expected_volume_now, curve_fraction


def _snapshot_return(snapshot: dict) -> float:
    for key in ("change_pct", "change_percent", "pct_change", "percent_change"):
        raw = snapshot.get(key)
        if raw is None:
            continue
        value = float(raw or 0.0)
        return value / 100.0 if abs(value) > 1.0 else value
    last = float(snapshot.get("last") or 0.0)
    prev_close = float(
        snapshot.get("prev_close")
        or snapshot.get("previous_close")
        or snapshot.get("prior_close")
        or 0.0
    )
    return (last / prev_close) - 1.0 if last > 0 and prev_close > 0 else 0.0


def _snapshot_above_vwap(snapshot: dict) -> bool:
    last = float(snapshot.get("last") or 0.0)
    vwap = float(snapshot.get("vwap") or snapshot.get("session_vwap") or 0.0)
    if last <= 0 or vwap <= 0:
        return _snapshot_return(snapshot) >= 0
    return last >= vwap


def _snapshot_option_spread_pct(snapshot: dict) -> float:
    bid = float(snapshot.get("bid") or 0.0)
    ask = float(snapshot.get("ask") or 0.0)
    if bid <= 0 or ask <= 0 or ask < bid:
        return 0.0
    mid = (bid + ask) / 2.0
    return (ask - bid) / mid if mid > 0 else 0.0


def _build_sector_member_snapshots(
    snapshots_by_ticker: dict[str, dict],
) -> dict[str, SectorMemberSnapshot]:
    rows: dict[str, SectorMemberSnapshot] = {}
    now_et = market_clock.now_et()
    for ticker, snapshot in snapshots_by_ticker.items():
        ticker_upper = str(ticker or "").upper()
        intraday_return = _snapshot_return(snapshot)
        volume_ratio = float(snapshot.get("relative_volume") or snapshot.get("rvol") or 0.0)
        if volume_ratio <= 0:
            volume_ratio, _, _ = _time_adjusted_relative_volume(
                avg_daily_volume=float(
                    snapshot.get("avg_volume_20") or snapshot.get("avg_volume") or 0.0
                ),
                intraday_volume=float(snapshot.get("volume") or 0.0),
                now_et=now_et,
            )
        rows[ticker_upper] = SectorMemberSnapshot(
            ticker=ticker_upper,
            intraday_return=intraday_return,
            volume_ratio=volume_ratio,
            above_vwap=_snapshot_above_vwap(snapshot),
            is_green=intraday_return > 0,
        )
    return rows


def _rank_early_sector_heat_from_snapshots(
    snapshots_by_ticker: dict[str, dict],
) -> list[SectorHeatResult]:
    if not bool(settings.early_sector_momentum.enabled):
        return []
    member_snapshots = _build_sector_member_snapshots(snapshots_by_ticker)
    qqq_return = member_snapshots.get("QQQ").intraday_return if "QQQ" in member_snapshots else 0.0
    spy_return = member_snapshots.get("SPY").intraday_return if "SPY" in member_snapshots else 0.0
    return rank_hot_sectors(
        baskets=_EARLY_SECTOR_BASKETS,
        snapshots=member_snapshots,
        qqq_return=qqq_return,
        spy_return=spy_return,
        min_heat_score=float(settings.early_sector_momentum.min_sector_heat_score),
    )[: int(settings.early_sector_momentum.max_hot_sectors)]


def _emit_sector_evaluator_summary(scan_summary: dict) -> None:
    """Emit a per-cycle ``[sector_evaluator]`` log line with the early_sector
    shadow counters.

    The early_sector_momentum engine is wired in and configured on (with
    ``shadow_mode=True`` keeping it write-only), but no
    ``logs/early_sector_shadow.csv`` rows have appeared in production. Either
    the gates are too tight or the evaluator is being skipped before its
    counters increment. This line surfaces the per-cycle counters plus top
    reject reasons without changing any behavior, so 2 weeks of these lines
    tell us whether to relax thresholds, fix wiring, or accept that the
    engine is narrowly scoped by design.

    Silent when the cycle didn't evaluate any candidates (avoids logspam on
    cycles with no hot sector). The hot_sectors entry alone is informative
    when present even if no ticker mapped to a basket.
    """
    evaluated = int(scan_summary.get("early_sector_shadow_evaluated_count", 0) or 0)
    admitted = int(scan_summary.get("early_sector_shadow_admitted_count", 0) or 0)
    hot_sectors = scan_summary.get("early_sector_hot_sectors", []) or []
    if evaluated == 0 and admitted == 0 and not hot_sectors:
        return
    reject_reasons = scan_summary.get("early_sector_shadow_reject_reasons", {}) or {}
    logger.info(
        "[sector_evaluator] evaluated=%d admitted=%d hot_sectors=%s reject_reasons=%s",
        evaluated,
        admitted,
        list(hot_sectors),
        dict(reject_reasons) if isinstance(reject_reasons, dict) else {},
    )


async def _evaluate_early_sector_shadow_candidate(
    *,
    ticker: str,
    snap: dict,
    bars: list[Bar],
    sector_heat_by_name: dict[str, SectorHeatResult],
    avg_dollar_volume_20: float,
    intraday_bar_cache: dict[str, list[object] | None],
    scan_summary: dict,
) -> EarlyMomentumCandidate | None:
    cfg = settings.early_sector_momentum
    if not (settings.trade_mode == "options" and cfg.enabled and cfg.shadow_mode):
        return None
    ticker_upper = ticker.upper()
    basket_name = _EARLY_SECTOR_TICKER_TO_BASKET.get(ticker_upper)
    if not basket_name:
        return None
    sector_heat = sector_heat_by_name.get(basket_name)
    if sector_heat is None or not sector_heat.is_hot:
        return None
    if len(bars) < 22:
        return None

    snap_last = float(snap.get("last") or 0.0)
    prev_close = float(bars[-1].close or 0.0)
    prior_high20 = max(float(bar.high) for bar in bars[-21:-1])
    intraday_return = (snap_last / prev_close) - 1.0 if snap_last > 0 and prev_close > 0 else 0.0
    distance_to_20d_high_pct = (
        (snap_last / prior_high20) - 1.0 if snap_last > 0 and prior_high20 > 0 else 0.0
    )
    time_adjusted_rvol, _, _ = _time_adjusted_relative_volume(
        avg_daily_volume=sum(float(bar.volume) for bar in bars[-21:-1]) / 20.0,
        intraday_volume=float(snap.get("volume") or 0.0),
        now_et=market_clock.now_et(),
    )
    candidate = evaluate_early_momentum_candidate(
        EarlyMomentumCandidateInput(
            ticker=ticker_upper,
            sector_name=basket_name,
            sector_heat_score=sector_heat.heat_score,
            sector_heat_rank=sector_heat.rank,
            intraday_return=intraday_return,
            relative_strength_vs_sector=intraday_return - sector_heat.etf_return,
            distance_to_20d_high_pct=distance_to_20d_high_pct,
            vwap_relation_pct=(
                (snap_last / float(snap.get("vwap") or snap.get("session_vwap") or snap_last)) - 1.0
                if snap_last > 0
                else 0.0
            ),
            time_adjusted_rvol=time_adjusted_rvol,
            avg_dollar_volume_20=avg_dollar_volume_20,
            option_spread_pct=_snapshot_option_spread_pct(snap),
            is_leveraged_etf=ticker_upper in _LEVERAGED_ETF_TICKERS,
        ),
        min_sector_heat_score=float(cfg.min_sector_heat_score),
        min_entry_score=float(cfg.min_entry_score),
        min_time_adjusted_rvol=float(cfg.min_time_adjusted_rvol),
        min_intraday_move_pct=float(cfg.min_intraday_move_pct),
        min_avg_dollar_volume_20=float(cfg.min_avg_dollar_volume_20),
        min_distance_to_20d_high_pct=float(cfg.min_distance_to_20d_high_pct),
        max_distance_above_20d_high_pct=float(cfg.max_distance_above_20d_high_pct),
        block_leveraged_etf_options=bool(cfg.block_leveraged_etf_options),
    )
    candidate.fingerprint["entry_underlying_price"] = snap_last
    scan_summary["early_sector_shadow_evaluated_count"] = (
        int(scan_summary.get("early_sector_shadow_evaluated_count", 0) or 0) + 1
    )
    if not candidate.admitted:
        reject_reasons = scan_summary.setdefault("early_sector_shadow_reject_reasons", {})
        if isinstance(reject_reasons, dict):
            reason = candidate.reason_codes[0] if candidate.reason_codes else "unknown"
            reject_reasons[reason] = int(reject_reasons.get(reason, 0) or 0) + 1
        return candidate

    if bool(cfg.require_orb):
        if not market_clock.is_market_open(market_clock.now_et()):
            return candidate
        bars_5m = await _load_regular_session_intraday_bars(
            ticker=ticker_upper,
            now_et=market_clock.now_et(),
            cache=intraday_bar_cache,
            lookback_days=1,
        )
        orb_result = await detect_orb_trigger(
            ticker=ticker_upper,
            bars_5m=bars_5m,
            stage2=True,
            stage4=False,
            now_et=market_clock.now_et(),
            opening_range_bars=int(cfg.opening_range_bars),
            volume_multiple=float(cfg.orb_volume_multiple),
            latest_entry_minute=int(cfg.latest_orb_entry_minute),
        )
        candidate = merge_orb_result(candidate, orb_result)

    if candidate.admitted:
        append_shadow_event_row(
            build_shadow_event_row(candidate, observed_at=datetime.now(UTC)),
        )
        scan_summary["early_sector_shadow_admitted_count"] = (
            int(scan_summary.get("early_sector_shadow_admitted_count", 0) or 0) + 1
        )
    return candidate


def _record_mega_cap_same_bar_override_pass_if_needed(
    *,
    ticker: str,
    option_type: OptionType,
    freshness_meta: dict,
    setup_type: str,
    spot_price: float | None,
    now_et: datetime | None,
) -> None:
    if option_type != OptionType.PUT:
        return
    if not freshness_meta.get("mega_cap_same_bar_override_used", False):
        return
    cfg = settings.freshness_gate
    persist_mega_cap_same_bar_override_pass(
        timestamp=now_et,
        symbol=ticker,
        side="PUT",
        setup_type=setup_type,
        pass_stage="freshness_gate_pass",
        adjusted_relative_volume=freshness_meta.get("volume_ratio"),
        adjusted_relative_volume_threshold=cfg.mega_cap_put_same_bar_relative_volume_ratio_min,
        break_distance_actual=freshness_meta.get("live_break_distance_pct"),
        break_distance_threshold=cfg.mega_cap_put_same_bar_break_distance_min,
        intraday_chg_actual=freshness_meta.get("intraday_chg"),
        bars_since_event=freshness_meta.get("bars_since_event"),
        spot_price_actual=spot_price,
    )


def _try_hmc_admission(
    *,
    ticker: str,
    option_type: OptionType,
    cfg,
    volume_ratio: float,
    intraday_chg: float,
    live_break_distance: float,
    bars_since_event: int,
    avg_vol_20: float,
    is_index_etf: bool,
    flow_qualified: bool,
    session_regime_label: str | None,
    market_regime: Regime | None,
) -> HMCDecision:
    """Build an HMCContext from local freshness-gate state and evaluate.

    Reversal trades never reach the freshness gate (call site enforces I5),
    so `is_reversal_trade=False` here.

    `open_hmc_count` is read from `_hmc_open_position_count`, which is
    refreshed once per scan cycle from the `trades` table (entries with
    `fingerprint->>'entry_lane' LIKE 'hmc_%'`). `session_hmc_count` is read
    from `_hmc_session_admit_count`, which resets to 0 at scan-cycle init and
    is incremented here after each successful live admission.

    Telemetry: every decision (admit/shadow/reject) writes one row to the
    configured shadow CSV (I11). Failures to write telemetry are swallowed
    so they cannot break the trading path.
    """
    global _hmc_session_admit_count
    ctx = HMCContext(
        ticker=ticker,
        option_type=option_type,
        volume_ratio=volume_ratio,
        intraday_chg=intraday_chg,
        live_break_distance=live_break_distance,
        bars_since_event=bars_since_event,
        avg_vol_20=avg_vol_20,
        is_index_etf=is_index_etf,
        is_reversal_trade=False,
        flow_qualified=flow_qualified,
        session_regime_label=session_regime_label,
        open_hmc_count=_hmc_open_position_count,
        session_hmc_count=_hmc_session_admit_count,
        market_regime=market_regime,
    )
    decision = HMCEvaluator(cfg).evaluate(ctx)
    if decision.admit:
        _hmc_session_admit_count += 1
    try:
        from engine.hmc_telemetry import write_hmc_decision_row

        write_hmc_decision_row(decision, path=cfg.high_momentum_continuation_telemetry_path)
    except Exception as exc:  # noqa: BLE001 — telemetry must never break the trade path
        # Telemetry failure must not propagate — the trade path is more important.
        # Log so silent telemetry loss is at least observable.
        logger.warning("HMC telemetry write failed: %s", exc, exc_info=True)
    return decision


def _bypass_time_window_ok(
    max_minutes_before_close: int,
    now_et: datetime | None,
) -> bool:
    """Late-session guard for the call_continuation_high_rv_bypass lane.

    Returns True (admit allowed) when the bypass time guard is disabled
    (max_minutes_before_close == 0), when the eval time isn't available,
    OR when minutes_until_close > max_minutes_before_close.

    Returns False (block) when the market is closed or when we're inside the
    last `max_minutes_before_close` minutes of the session — RV ratios get
    unreliable EOD because the denominator is a full-day average and any
    small late-session volume spike inflates the multiple.
    """
    if max_minutes_before_close <= 0:
        return True
    eval_time = now_et if now_et is not None else market_clock.now_et()
    try:
        minutes = market_clock.minutes_until_close(eval_time)
    except Exception:
        # Clock unavailable (weekend / holiday) — fail open, the freshness
        # gate's other checks still apply.
        return True
    if minutes < 0:
        # Market closed
        return False
    return minutes > max_minutes_before_close


def _passes_freshness_gate(
    ticker: str,
    option_type: OptionType,
    bars: list[Bar],
    snap: dict,
    *,
    now_et: datetime | None = None,
    market_regime: Regime | None = None,
    session_regime_label: str | None = None,
    near_miss_context: dict[str, float | str | bool | None] | None = None,
) -> tuple[bool, str, dict[str, float | int | bool | None]]:
    """
    Lightweight event-based freshness check for Minervini-derived candidates.

    Blocks entries where the underlying has drifted into Stage 2/4 territory with
    no recent price event — the Minervini condition can persist for months, but
    options are time-limited and theta costs money every day without a catalyst.

    Design: this is a freshness overlay only.  It does NOT replicate the full
    backtest confirmation-score composite (bearish_score >= 5, confirmation >= 6).
    That is an explicit choice — the composite requires multi-month return windows
    (ret21/ret63/ret126/RS) that the live snapshot path does not expose cleanly.

    Reference: validated in scripts/run_local_options_daily_backtest.py Phase 3
    review — bars_since_breakdown <= 4 gate converted ETF PnL from -$2,349 to
    +$615 and overall PnL from -$2,237 to +$205.

    Implementation notes:
    - Uses bar lows/highs for prior_low20/prior_high20 (not closes), matching
      the backtest's df["low"].rolling(20).min().shift(1) logic.
    - Today's intraday direction uses snap["last"] vs bar_list[-1].close (last
      completed daily bar = yesterday's close), because today's bar does not
      exist mid-session.
    - Reversal trades must NOT call this gate — they are deliberately counter-
      trend and will always fail a freshness check in the wrong direction.
    - Index ETFs (INDEX_ETF_TICKERS) use a 2-bar threshold; stocks use 4.
    - Time-of-day-adjusted relative volume is used for same-bar exceptions so
      early-session selloffs are not compared against a full-day volume baseline.
    """
    if len(bars) < 22:
        # Not enough history — fail open rather than blocking a valid trade.
        return True, "insufficient bars — freshness gate skipped", {}

    cfg = settings.freshness_gate
    lows = [b.low for b in bars]
    highs = [b.high for b in bars]
    closes = [b.close for b in bars]
    volumes = [b.volume for b in bars]

    # Prior 20-bar extreme, excluding today (consistent with backtest's shift(1)).
    # bars[-1] is yesterday's completed bar; bars[-21:-1] are the 20 before that.
    prior_low20 = min(lows[-21:-1])
    prior_high20 = max(highs[-21:-1])

    is_index_etf = ticker in INDEX_ETF_TICKERS
    is_mega_cap = ticker in MEGA_CAP_TICKERS
    max_bars, high_vol_chop_window_widened = _resolve_effective_freshness_max_bars(
        ticker=ticker,
        market_regime=market_regime,
        session_regime_label=session_regime_label,
    )

    # Today's intraday change vs yesterday's close.
    # snap["last"] is the live price; closes[-1] is the last completed daily bar.
    snap_last = float(snap.get("last") or 0.0)
    prev_close_proxy = closes[-1]
    intraday_chg = (
        (snap_last / prev_close_proxy) - 1.0 if snap_last > 0 and prev_close_proxy > 0 else 0.0
    )

    # Volume ratio: intraday snapshot volume vs time-of-day-adjusted expected
    # volume derived from the 20-bar average full-day volume.
    avg_vol_20 = sum(volumes[-21:-1]) / 20.0 if len(volumes) >= 21 else 0.0
    snap_volume = float(snap.get("volume") or 0.0)
    volume_ratio, expected_volume_now, volume_curve_fraction = _time_adjusted_relative_volume(
        avg_daily_volume=avg_vol_20,
        intraday_volume=snap_volume,
        now_et=now_et,
    )

    etf_label = "index ETF" if is_index_etf else "stock"
    near_miss_context = dict(near_miss_context or {})

    if option_type == OptionType.PUT:
        # bars_since_event: bars back to most recent close at/below prior_low20.
        bse = next((i for i, c in enumerate(reversed(closes)) if c <= prior_low20), -1)
        break_distance = (prior_low20 - closes[-1]) / prior_low20 if prior_low20 > 0 else 0.0
        live_break_reference = min(snap_last, closes[-1]) if snap_last > 0 else closes[-1]
        live_break_distance = (
            (prior_low20 - live_break_reference) / prior_low20 if prior_low20 > 0 else 0.0
        )
        first_bar_exception_used = False
        meta = {
            "prior_level": prior_low20,
            "bars_since_event": bse,
            "intraday_chg": intraday_chg,
            "volume_ratio": volume_ratio,
            "avg_vol_20": avg_vol_20,
            "expected_volume_now": expected_volume_now,
            "volume_curve_fraction": volume_curve_fraction,
            "break_distance_pct": break_distance,
            "live_break_distance_pct": live_break_distance,
            "first_bar_exception_used": first_bar_exception_used,
            "put_continuation_exception_used": False,
            "put_grinding_continuation_exception_used": False,
            "is_index_etf": is_index_etf,
            "is_mega_cap": is_mega_cap,
            "mega_cap_same_bar_override_used": False,
            "macro_momentum_continuation_exception_used": False,
            "high_vol_chop_window_widened": high_vol_chop_window_widened,
            "entry_lane": "fresh_breakout",
        }
        # Require: at least one of the last max_bars completed closes broke below
        # the 20-day low.  No breakdown = stock is just drifting in Stage 4.
        recent_closes = closes[-max_bars:]
        if not any(c <= prior_low20 for c in recent_closes):
            macro_override_ok, macro_override_reason, macro_override_meta = (
                _resolve_macro_momentum_freshness_override(
                    ticker=ticker,
                    option_type=option_type,
                    bars=bars,
                    snap_last=snap_last,
                    intraday_chg=intraday_chg,
                    volume_ratio=volume_ratio,
                    near_miss_context=near_miss_context,
                )
            )
            if macro_override_ok:
                meta.update(macro_override_meta)
                return True, macro_override_reason, meta
            rv_bypass_tier = _annotate_rv_bypass_candidate(
                meta=meta,
                option_type=option_type,
                volume_ratio=volume_ratio,
                intraday_chg=intraday_chg,
                ticker=ticker,
                is_index_etf=is_index_etf,
                session_regime_label=session_regime_label,
                flow_qualified=bool(near_miss_context.get("flow_qualified") or False),
                live_break_distance=live_break_distance,
                bars_since_event=bse,
            )
            if live_break_distance < cfg.late_continuation_min_live_break_distance_pct:
                meta["rv_bypass_shadow_admit"] = False
                meta["rv_bypass_active_admit"] = False
                meta["break_distance_sanity_reject"] = True
                meta["entry_lane"] = "recovery_reroute"
                reason = (
                    f"late_breakdown_recovery_reroute: live_break={live_break_distance:.2%} "
                    f"< {cfg.late_continuation_min_live_break_distance_pct:.1%}"
                )
                near_miss_payload = _resolve_late_near_miss_payload(
                    symbol=ticker,
                    option_type=option_type,
                    now_et=now_et,
                    reason=reason,
                    rv_actual=volume_ratio,
                    rv_threshold=cfg.rv_bypass_tier1_rv_threshold,
                    intraday_chg_actual=intraday_chg,
                    intraday_chg_threshold=-cfg.rv_bypass_tier1_intraday_min,
                    break_distance_actual=live_break_distance,
                    break_distance_threshold=cfg.late_continuation_min_live_break_distance_pct,
                    spot_price_actual=snap_last if snap_last > 0 else None,
                    near_miss_context=near_miss_context,
                )
                meta["pending_near_miss"] = near_miss_payload
                if not bool(near_miss_context.get("defer_near_miss_persistence")):
                    persist_same_bar_bearish_near_miss(
                        **{key: value for key, value in near_miss_payload.items() if key != "side"}
                    )
                return False, reason, meta
            if rv_bypass_tier and not cfg.rv_bypass_shadow_mode:
                meta["put_continuation_exception_used"] = True
                meta["entry_lane"] = f"put_continuation_{rv_bypass_tier}_rv_bypass"
                return (
                    True,
                    f"fresh PUT RV bypass confirmed ({etf_label}, {rv_bypass_tier}, rv={volume_ratio:.1f}x)",
                    meta,
                )
            has_live_continuation_break = (
                live_break_distance >= cfg.put_continuation_break_distance_min
            )
            has_live_continuation_volume = volume_ratio >= cfg.put_continuation_volume_ratio_min
            has_live_continuation_intraday = (
                intraday_chg <= -cfg.put_continuation_intraday_follow_through_min
            )
            if (
                has_live_continuation_break
                and has_live_continuation_volume
                and has_live_continuation_intraday
            ):
                meta["put_continuation_exception_used"] = True
                meta["entry_lane"] = "put_continuation"
            else:
                grinding_continuation_ok, grinding_meta = _has_grinding_put_continuation(
                    closes=closes,
                    intraday_chg=intraday_chg,
                    volume_ratio=volume_ratio,
                    market_regime=market_regime,
                    session_regime_label=session_regime_label,
                )
                meta.update(grinding_meta)
                if grinding_continuation_ok:
                    meta["put_grinding_continuation_exception_used"] = True
                    meta["entry_lane"] = "grinding_put_continuation"
                else:
                    # HMC admission lane — see
                    # docs/hmc_admission_lane_implementation_rules_2026-04-28.md (I1-I12).
                    hmc_decision = _try_hmc_admission(
                        ticker=ticker,
                        option_type=option_type,
                        cfg=cfg,
                        volume_ratio=volume_ratio,
                        intraday_chg=intraday_chg,
                        live_break_distance=live_break_distance,
                        bars_since_event=bse,
                        avg_vol_20=avg_vol_20,
                        is_index_etf=is_index_etf,
                        flow_qualified=bool(near_miss_context.get("flow_qualified") or False),
                        session_regime_label=session_regime_label,
                        market_regime=market_regime,
                    )
                    if hmc_decision.admit:
                        meta["entry_lane"] = f"hmc_{hmc_decision.tier}"
                        meta["hmc_tier"] = hmc_decision.tier
                        meta["hmc_size_multiplier"] = cfg.high_momentum_continuation_size_multiplier
                        return True, hmc_decision.reason, meta
                    if hmc_decision.tier is not None:
                        # Shadow-mode: tier qualified but admit suppressed.
                        meta["hmc_shadow_admit"] = hmc_decision.tier
                    missing_checks: list[str] = []
                    if not has_live_continuation_break:
                        missing_checks.append(
                            f"live_break={live_break_distance:.2%} < "
                            f"{cfg.put_continuation_break_distance_min:.1%}"
                        )
                    if not has_live_continuation_volume:
                        missing_checks.append(
                            f"rv={volume_ratio:.1f}x < {cfg.put_continuation_volume_ratio_min:.1f}x"
                        )
                    if not has_live_continuation_intraday:
                        missing_checks.append(
                            f"intraday={intraday_chg:.2%} > "
                            f"{-cfg.put_continuation_intraday_follow_through_min:.2%}"
                        )
                    reason = (
                        f"late_after_breakdown: no close at/below 20-day low within "
                        f"{max_bars} bars ({etf_label})"
                    )
                    if missing_checks:
                        reason = f"{reason}; continuation unmet ({'; '.join(missing_checks)})"
                    near_miss_payload = _resolve_late_near_miss_payload(
                        symbol=ticker,
                        option_type=option_type,
                        now_et=now_et,
                        reason=reason,
                        rv_actual=volume_ratio,
                        rv_threshold=cfg.put_continuation_volume_ratio_min,
                        intraday_chg_actual=intraday_chg,
                        intraday_chg_threshold=-cfg.put_continuation_intraday_follow_through_min,
                        break_distance_actual=live_break_distance,
                        break_distance_threshold=cfg.put_continuation_break_distance_min,
                        spot_price_actual=snap_last if snap_last > 0 else None,
                        near_miss_context=near_miss_context,
                    )
                    meta["pending_near_miss"] = near_miss_payload
                    if not bool(near_miss_context.get("defer_near_miss_persistence")):
                        persist_same_bar_bearish_near_miss(
                            **{
                                key: value
                                for key, value in near_miss_payload.items()
                                if key != "side"
                            }
                        )
                    return (
                        False,
                        reason,
                        meta,
                    )
        # Same-bar bearish entries are allowed only when downside momentum is
        # genuinely strong once volume is normalized for time of day. This keeps
        # us from rejecting valid fast selloffs just because we are comparing
        # partial-day volume to a full-day average.
        if bse == 0:
            has_min_break = live_break_distance >= cfg.first_bar_exception_break_distance_min
            has_rel_vol = volume_ratio >= cfg.first_bar_put_relative_volume_ratio_min
            has_intraday_follow_through = (
                intraday_chg <= -cfg.first_bar_put_intraday_follow_through_min
            )
            # chg-2026-05-01: strong-break shortcut now requires intraday flat-or-down.
            # Without this, large breaks could enter even with stock UP intraday — the
            # exact pattern of the 5 historical losing PUT first_bar_exception trades.
            has_strong_break = (
                live_break_distance >= cfg.first_bar_put_strong_break_distance_min
                and intraday_chg <= cfg.first_bar_put_strong_break_intraday_max
            )

            if is_mega_cap:
                has_mega_cap_rel_vol = (
                    volume_ratio >= cfg.mega_cap_put_same_bar_relative_volume_ratio_min
                )
                has_mega_cap_break = (
                    live_break_distance >= cfg.mega_cap_put_same_bar_break_distance_min
                )
                if not (has_mega_cap_rel_vol and has_mega_cap_break):
                    missing_checks: list[str] = []
                    if not has_mega_cap_rel_vol:
                        missing_checks.append(
                            f"rv={volume_ratio:.1f}x < "
                            f"{cfg.mega_cap_put_same_bar_relative_volume_ratio_min:.1f}x"
                        )
                    if not has_mega_cap_break:
                        missing_checks.append(
                            f"break={live_break_distance:.2%} < "
                            f"{cfg.mega_cap_put_same_bar_break_distance_min:.1%}"
                        )
                    reason = (
                        f"mega-cap follow-through required: {ticker} same-bar PUT breakdown "
                        f"({' ; '.join(missing_checks)})"
                    )
                    persist_same_bar_bearish_near_miss(
                        timestamp=now_et,
                        symbol=ticker,
                        reject_stage="freshness_gate",
                        reject_reason=reason,
                        rv_actual=volume_ratio,
                        rv_threshold=cfg.mega_cap_put_same_bar_relative_volume_ratio_min,
                        intraday_chg_actual=intraday_chg,
                        intraday_chg_threshold=None,
                        break_distance_actual=live_break_distance,
                        break_distance_threshold=cfg.mega_cap_put_same_bar_break_distance_min,
                        spot_price_actual=snap_last if snap_last > 0 else None,
                    )
                    return False, reason, meta
                meta["first_bar_exception_used"] = True
                meta["mega_cap_same_bar_override_used"] = True
            else:
                confirmed = has_min_break and (
                    has_rel_vol and (has_intraday_follow_through or has_strong_break)
                )

                if not confirmed:
                    if not has_min_break:
                        reason = (
                            "first_bar_breakdown_lacks_confirmation: "
                            f"{ticker} below trigger by only {live_break_distance:.2%} "
                            f"(need >{cfg.first_bar_exception_break_distance_min:.1%})"
                        )
                    elif not has_rel_vol:
                        reason = (
                            "low_relative_volume_for_time_of_day: "
                            f"{ticker} PUT breakdown on bar[-1] "
                            f"(rv={volume_ratio:.1f}x, expected_now={expected_volume_now:,.0f}, "
                            f"intraday={intraday_chg:.2%})"
                        )
                    else:
                        reason = (
                            "first_bar_breakdown_lacks_confirmation: "
                            f"{ticker} PUT breakdown on bar[-1] "
                            f"(rv={volume_ratio:.1f}x, intraday={intraday_chg:.2%}, "
                            f"break={live_break_distance:.2%})"
                        )
                    persist_same_bar_bearish_near_miss(
                        timestamp=now_et,
                        symbol=ticker,
                        reject_stage="freshness_gate",
                        reject_reason=reason,
                        rv_actual=volume_ratio,
                        rv_threshold=cfg.first_bar_put_relative_volume_ratio_min,
                        intraday_chg_actual=intraday_chg,
                        intraday_chg_threshold=-cfg.first_bar_put_intraday_follow_through_min,
                        break_distance_actual=live_break_distance,
                        break_distance_threshold=cfg.first_bar_exception_break_distance_min,
                        spot_price_actual=snap_last if snap_last > 0 else None,
                    )
                    return (
                        False,
                        reason,
                        meta,
                    )
                meta["first_bar_exception_used"] = True
        # Require: stock is not strongly up intraday — a PUT on a stock that is
        # surging today burns premium while waiting for direction.
        if intraday_chg > 0.005:
            return False, (f"PUT freshness blocked: {ticker} up {intraday_chg:.1%} intraday"), meta
        if meta["put_continuation_exception_used"]:
            _log_freshness_event(
                ticker=ticker,
                option_type=option_type,
                event="PUT continuation exception passed",
                reason="fresh PUT continuation confirmed",
                meta=meta,
            )
            return (
                True,
                (
                    f"fresh PUT continuation confirmed ({etf_label}, live break "
                    f"{live_break_distance:.2%}, rv={volume_ratio:.1f}x)"
                ),
                meta,
            )
        if meta["put_grinding_continuation_exception_used"]:
            return (
                True,
                (
                    f"fresh PUT grinding continuation confirmed ({etf_label}, "
                    f"{int(meta.get('grinding_put_lookback_bars', 0) or 0)}-bar slide, "
                    f"cum={float(meta.get('grinding_put_cumulative_move_pct', 0.0) or 0.0):.2%}, "
                    f"rv={volume_ratio:.1f}x)"
                ),
                meta,
            )
        return True, f"fresh PUT breakdown confirmed ({etf_label}, {max_bars}-bar window)", meta

    else:  # CALL
        bse = next((i for i, c in enumerate(reversed(closes)) if c >= prior_high20), -1)
        break_distance = (closes[-1] - prior_high20) / prior_high20 if prior_high20 > 0 else 0.0
        live_break_reference = max(snap_last, closes[-1]) if snap_last > 0 else closes[-1]
        live_break_distance = (
            (live_break_reference - prior_high20) / prior_high20 if prior_high20 > 0 else 0.0
        )
        latest_open = float(getattr(bars[-1], "open", 0.0) or 0.0) if bars else 0.0
        open_gap_extension = (
            (latest_open - prior_high20) / prior_high20
            if prior_high20 > 0 and latest_open > 0
            else 0.0
        )
        first_bar_exception_used = False
        meta = {
            "prior_level": prior_high20,
            "bars_since_event": bse,
            "intraday_chg": intraday_chg,
            "volume_ratio": volume_ratio,
            "avg_vol_20": avg_vol_20,
            "expected_volume_now": expected_volume_now,
            "volume_curve_fraction": volume_curve_fraction,
            "break_distance_pct": break_distance,
            "live_break_distance_pct": live_break_distance,
            "open_gap_extension_pct": open_gap_extension,
            "first_bar_exception_used": first_bar_exception_used,
            "call_first_bar_relaxed_exception_used": False,
            "call_continuation_exception_used": False,
            "call_continuation_rv_bypass_used": False,
            "is_index_etf": is_index_etf,
            "is_mega_cap": is_mega_cap,
            "mega_cap_same_bar_override_used": False,
            "gap_extension_classified": False,
            "macro_momentum_continuation_exception_used": False,
            "high_vol_chop_window_widened": high_vol_chop_window_widened,
            "entry_lane": "fresh_breakout",
        }
        recent_closes = closes[-max_bars:]
        if not any(c >= prior_high20 for c in recent_closes):
            macro_override_ok, macro_override_reason, macro_override_meta = (
                _resolve_macro_momentum_freshness_override(
                    ticker=ticker,
                    option_type=option_type,
                    bars=bars,
                    snap_last=snap_last,
                    intraday_chg=intraday_chg,
                    volume_ratio=volume_ratio,
                    near_miss_context=near_miss_context,
                )
            )
            if macro_override_ok:
                meta.update(macro_override_meta)
                return True, macro_override_reason, meta
            rv_bypass_tier = _annotate_rv_bypass_candidate(
                meta=meta,
                option_type=option_type,
                volume_ratio=volume_ratio,
                intraday_chg=intraday_chg,
                ticker=ticker,
                is_index_etf=is_index_etf,
                session_regime_label=session_regime_label,
                flow_qualified=bool(near_miss_context.get("flow_qualified") or False),
                live_break_distance=live_break_distance,
                bars_since_event=bse,
            )
            call_rv_bypass_block_reason = _call_rv_bypass_block_reason(
                bars_since_event=bse,
                live_break_distance=live_break_distance,
                near_miss_context=near_miss_context,
                session_regime_label=session_regime_label,
            )
            if call_rv_bypass_block_reason:
                meta["call_continuation_rv_bypass_blocked"] = True
                meta["call_continuation_rv_bypass_block_reason"] = call_rv_bypass_block_reason
            if live_break_distance < cfg.late_continuation_min_live_break_distance_pct:
                meta["rv_bypass_shadow_admit"] = False
                meta["rv_bypass_active_admit"] = False
                meta["break_distance_sanity_reject"] = True
                meta["entry_lane"] = "recovery_reroute"
                reason = (
                    f"late_breakout_recovery_reroute: live_break={live_break_distance:.2%} "
                    f"< {cfg.late_continuation_min_live_break_distance_pct:.1%}"
                )
                near_miss_payload = _resolve_late_near_miss_payload(
                    symbol=ticker,
                    option_type=option_type,
                    now_et=now_et,
                    reason=reason,
                    rv_actual=volume_ratio,
                    rv_threshold=cfg.rv_bypass_tier1_rv_threshold,
                    intraday_chg_actual=intraday_chg,
                    intraday_chg_threshold=cfg.rv_bypass_tier1_intraday_min,
                    break_distance_actual=live_break_distance,
                    break_distance_threshold=cfg.late_continuation_min_live_break_distance_pct,
                    spot_price_actual=snap_last if snap_last > 0 else None,
                    near_miss_context=near_miss_context,
                )
                meta["pending_near_miss"] = near_miss_payload
                if not bool(near_miss_context.get("defer_near_miss_persistence")):
                    persist_stale_call_near_miss(
                        **{key: value for key, value in near_miss_payload.items() if key != "side"}
                    )
                return False, reason, meta
            if rv_bypass_tier and not cfg.rv_bypass_shadow_mode and not call_rv_bypass_block_reason:
                meta["call_continuation_exception_used"] = True
                meta["entry_lane"] = f"call_continuation_{rv_bypass_tier}_rv_bypass"
                return (
                    True,
                    f"fresh CALL RV bypass confirmed ({etf_label}, {rv_bypass_tier}, rv={volume_ratio:.1f}x)",
                    meta,
                )
            has_live_continuation_break = (
                live_break_distance >= cfg.call_continuation_break_distance_min
            )
            has_live_continuation_volume = volume_ratio >= cfg.call_continuation_volume_ratio_min
            has_live_continuation_intraday = (
                intraday_chg >= cfg.call_continuation_intraday_follow_through_min
            )
            if (
                has_live_continuation_break
                and has_live_continuation_volume
                and has_live_continuation_intraday
            ):
                meta["call_continuation_exception_used"] = True
                meta["entry_lane"] = "call_continuation"
            elif (
                volume_ratio >= cfg.call_continuation_high_rv_bypass_min
                and intraday_chg >= cfg.call_continuation_high_rv_bypass_intraday_min
                and live_break_distance >= cfg.call_continuation_high_rv_bypass_min_break_distance
                and not call_rv_bypass_block_reason
                and _bypass_time_window_ok(
                    cfg.call_continuation_high_rv_bypass_max_minutes_before_close,
                    now_et,
                )
            ):
                meta["call_continuation_exception_used"] = True
                meta["call_continuation_rv_bypass_used"] = True
                meta["entry_lane"] = "call_continuation_rv_bypass"
            else:
                # Late CALL high-RV chop override (chg-2026-05-05).
                # Runs BEFORE HMC because it is the narrower override —
                # it only applies when the SOLE blocker is
                # rv_bypass_blocked_chop_no_flow_below_trigger and the
                # candidate clears the very-high-RV / near-level / non-falling
                # criteria documented in CLAUDE.md. Lane is single-name only.
                # Default-OFF + shadow-mode ensures bit-identical behavior
                # when the flag is disabled.
                (
                    late_chop_admit,
                    late_chop_decision,
                    _late_chop_fail,
                ) = _evaluate_late_call_high_rv_chop_override(
                    ticker=ticker,
                    is_index_etf=is_index_etf,
                    volume_ratio=volume_ratio,
                    intraday_chg=intraday_chg,
                    live_break_distance=live_break_distance,
                    bars_since_event=bse,
                    call_rv_bypass_block_reason=call_rv_bypass_block_reason,
                    flow_qualified=bool(near_miss_context.get("flow_qualified") or False),
                    session_regime_label=session_regime_label,
                    now_et=now_et,
                )
                if late_chop_decision == "shadow_admit":
                    meta["late_high_rv_chop_shadow_admit"] = True
                if late_chop_admit:
                    meta["call_continuation_exception_used"] = True
                    meta["late_high_rv_chop_override_used"] = True
                    meta["entry_lane"] = "late_high_rv_chop_override"
                    meta["late_high_rv_chop_size_multiplier"] = (
                        cfg.late_call_high_rv_chop_override_size_multiplier
                    )
                    return (
                        True,
                        (
                            f"late CALL high-RV chop override admitted "
                            f"({etf_label}, rv={volume_ratio:.1f}x, "
                            f"intraday={intraday_chg:.2%}, "
                            f"live_break={live_break_distance:.2%})"
                        ),
                        meta,
                    )
                # HMC admission lane — see
                # docs/hmc_admission_lane_implementation_rules_2026-04-28.md (I1-I12).
                hmc_decision = _try_hmc_admission(
                    ticker=ticker,
                    option_type=option_type,
                    cfg=cfg,
                    volume_ratio=volume_ratio,
                    intraday_chg=intraday_chg,
                    live_break_distance=live_break_distance,
                    bars_since_event=bse,
                    avg_vol_20=avg_vol_20,
                    is_index_etf=is_index_etf,
                    flow_qualified=bool(near_miss_context.get("flow_qualified") or False),
                    session_regime_label=session_regime_label,
                    market_regime=market_regime,
                )
                if hmc_decision.admit:
                    meta["entry_lane"] = f"hmc_{hmc_decision.tier}"
                    meta["hmc_tier"] = hmc_decision.tier
                    meta["hmc_size_multiplier"] = cfg.high_momentum_continuation_size_multiplier
                    return True, hmc_decision.reason, meta
                if hmc_decision.tier is not None:
                    # Shadow-mode: tier qualified but admit suppressed.
                    meta["hmc_shadow_admit"] = hmc_decision.tier
                missing_checks: list[str] = []
                if not has_live_continuation_break:
                    missing_checks.append(
                        f"live_break={live_break_distance:.2%} < "
                        f"{cfg.call_continuation_break_distance_min:.1%}"
                    )
                if not has_live_continuation_volume:
                    missing_checks.append(
                        f"rv={volume_ratio:.1f}x < {cfg.call_continuation_volume_ratio_min:.1f}x"
                    )
                if not has_live_continuation_intraday:
                    missing_checks.append(
                        f"intraday={intraday_chg:.2%} < "
                        f"{cfg.call_continuation_intraday_follow_through_min:.2%}"
                    )
                if call_rv_bypass_block_reason:
                    missing_checks.append(call_rv_bypass_block_reason)
                reason = (
                    f"late_after_breakout: no close at/above 20-day high within "
                    f"{max_bars} bars ({etf_label})"
                )
                if missing_checks:
                    reason = f"{reason}; continuation unmet ({'; '.join(missing_checks)})"
                near_miss_payload = _resolve_late_near_miss_payload(
                    symbol=ticker,
                    option_type=option_type,
                    now_et=now_et,
                    reason=reason,
                    rv_actual=volume_ratio,
                    rv_threshold=cfg.call_continuation_volume_ratio_min,
                    intraday_chg_actual=intraday_chg,
                    intraday_chg_threshold=cfg.call_continuation_intraday_follow_through_min,
                    break_distance_actual=live_break_distance,
                    break_distance_threshold=cfg.call_continuation_break_distance_min,
                    spot_price_actual=snap_last if snap_last > 0 else None,
                    near_miss_context=near_miss_context,
                )
                meta["pending_near_miss"] = near_miss_payload
                if not bool(near_miss_context.get("defer_near_miss_persistence")):
                    persist_stale_call_near_miss(
                        **{key: value for key, value in near_miss_payload.items() if key != "side"}
                    )
                return (
                    False,
                    reason,
                    meta,
                )
        if bse == 0 and (
            open_gap_extension >= cfg.call_gap_up_open_extension_min
            or live_break_distance >= cfg.call_fresh_breakout_max_extension_pct
        ):
            # Hard cap: parabolic chase territory. Past this much extension above
            # the 20-day high the trade has poor R:R and is structurally chasing.
            # Uses live_break_distance only because it correctly references the
            # live snapshot price (max(snap_last, closes[-1])); open_gap_extension
            # is computed from bars[-1].open which is yesterday's open during a
            # live mid-day scan, so it isn't a safe input for a hard reject.
            if live_break_distance >= cfg.call_extension_block_pct:
                meta["entry_lane"] = "extension_blocked"
                reason = (
                    f"CALL extension chase blocked "
                    f"({etf_label}, live_break={live_break_distance:.2%} "
                    f"vs cap {cfg.call_extension_block_pct:.2%})"
                )
                return False, reason, meta
            meta["entry_lane"] = "gap_extension"
            meta["gap_extension_classified"] = True
            return (
                True,
                (
                    f"CALL gap-up extension classified beyond fresh breakout "
                    f"({etf_label}, open_gap={open_gap_extension:.2%}, "
                    f"live_break={live_break_distance:.2%})"
                ),
                meta,
            )
        if bse == 0 and is_mega_cap:
            has_mega_cap_rel_vol = (
                volume_ratio >= cfg.mega_cap_call_same_bar_relative_volume_ratio_min
            )
            has_mega_cap_break = (
                live_break_distance >= cfg.mega_cap_call_same_bar_break_distance_min
            )
            if not (has_mega_cap_rel_vol and has_mega_cap_break):
                missing_checks: list[str] = []
                if not has_mega_cap_rel_vol:
                    missing_checks.append(
                        f"rv={volume_ratio:.1f}x < "
                        f"{cfg.mega_cap_call_same_bar_relative_volume_ratio_min:.1f}x"
                    )
                if not has_mega_cap_break:
                    missing_checks.append(
                        f"break={live_break_distance:.2%} < "
                        f"{cfg.mega_cap_call_same_bar_break_distance_min:.1%}"
                    )
                return (
                    False,
                    (
                        f"mega-cap follow-through required: {ticker} same-bar CALL breakout "
                        f"({' ; '.join(missing_checks)})"
                    ),
                    meta,
                )
            meta["first_bar_exception_used"] = True
            meta["mega_cap_same_bar_override_used"] = True
            return (
                True,
                (
                    f"fresh CALL breakout confirmed ({etf_label}, mega-cap same-bar override, "
                    f"live break={live_break_distance:.2%}, rv={volume_ratio:.2f}x)"
                ),
                meta,
            )
        # General first-bar fakeout guard for CALLs.
        if bse == 0:
            exceptional = (
                volume_ratio > cfg.first_bar_exception_volume_ratio_min
                and break_distance > cfg.first_bar_exception_break_distance_min
            )
            strong_break_exception = (
                break_distance >= cfg.call_first_bar_strong_break_distance_min
                and volume_ratio >= cfg.call_first_bar_relaxed_volume_ratio_min
            )
            if not (exceptional or strong_break_exception):
                return (
                    False,
                    (
                        f"first-bar block: {ticker} CALL breakout on bar[-1] "
                        f"(vol={volume_ratio:.2f}x, break={break_distance:.2%}) — "
                        f"classic needs vol>{cfg.first_bar_exception_volume_ratio_min:.2f}x "
                        f"AND break>{cfg.first_bar_exception_break_distance_min:.2%}; "
                        f"relaxed needs break>={cfg.call_first_bar_strong_break_distance_min:.2%} "
                        f"AND vol>={cfg.call_first_bar_relaxed_volume_ratio_min:.2f}x"
                    ),
                    meta,
                )
            meta["first_bar_exception_used"] = True
            meta["call_first_bar_relaxed_exception_used"] = (
                strong_break_exception and not exceptional
            )
        if intraday_chg < -0.005:
            return (
                False,
                (f"CALL freshness blocked: {ticker} down {abs(intraday_chg):.1%} intraday"),
                meta,
            )
        if meta["call_first_bar_relaxed_exception_used"]:
            return (
                True,
                (
                    f"fresh CALL breakout confirmed ({etf_label}, strong-break exception, "
                    f"break={break_distance:.2%}, rv={volume_ratio:.2f}x)"
                ),
                meta,
            )
        if meta.get("call_continuation_exception_used"):
            _log_freshness_event(
                ticker=ticker,
                option_type=option_type,
                event="CALL continuation exception passed",
                reason="fresh CALL continuation confirmed",
                meta=meta,
            )
            return (
                True,
                (
                    f"fresh CALL continuation confirmed ({etf_label}, live break "
                    f"{live_break_distance:.2%}, rv={volume_ratio:.1f}x)"
                ),
                meta,
            )
        return True, f"fresh CALL breakout confirmed ({etf_label}, {max_bars}-bar window)", meta


def _classify_local_readiness(
    bars: list[dict],
    *,
    now_utc: datetime,
) -> tuple[str, str]:
    if len(bars) < settings.data.feature_warmup_bars:
        return "warming", f"only_{len(bars)}_bars"

    latest_bar_time = bars[0].get("bar_time")
    if latest_bar_time is None:
        return "unavailable", "missing_latest_bar_time"
    if latest_bar_time < now_utc - timedelta(days=_READINESS_MAX_BAR_AGE_DAYS):
        return "warming", "stale_daily_bars"

    invalid_bar = next(
        (
            b
            for b in bars
            if any(not math.isfinite(float(b[field])) for field in ("open", "high", "low", "close"))
        ),
        None,
    )
    if invalid_bar is not None:
        return "unavailable", "invalid_daily_bars"

    return "ready", ""


def _resolve_live_position_ticker(position: object) -> str:
    """Return the underlying ticker for a broker position."""
    identity = broker_identity(position)
    if identity is not None:
        return identity.ticker
    return str(getattr(position, "symbol", "") or "")


async def _load_open_reversal_tickers_for_live_positions(
    live_broker_positions: list,
) -> set[str]:
    """Return broker-held underlying tickers that map to open reversal trades in the DB.

    The broker feed does not carry trustworthy reversal metadata, so the scan-cycle
    gate must hydrate that identity from persisted open trades before enforcing
    reversal_max_concurrent.
    """
    live_tickers = sorted(
        {
            ticker
            for ticker in (
                _resolve_live_position_ticker(position) for position in live_broker_positions
            )
            if ticker
        }
    )
    if not live_tickers:
        return set()

    rows = await db.fetch(
        """
        SELECT DISTINCT i.ticker
        FROM trades t
        JOIN instruments i ON i.instrument_id = t.instrument_id
        WHERE t.status = 'open'
          AND t.is_reversal_trade = TRUE
          AND i.ticker = ANY($1::text[])
        """,
        live_tickers,
    )
    return {str(row["ticker"]) for row in rows if row.get("ticker")}


def _build_live_portfolio_state(
    live_broker_positions: list,
    instrument_map: dict[str, dict],
    *,
    open_reversal_tickers: set[str] | None = None,
) -> tuple[set[str], list[OpenPosition], list[OpenPosition], dict[str, int], float]:
    """Normalize live broker positions into underlying-level portfolio state.

    Returns:
        held_tickers:          set of ticker strings currently held
        open_positions:        typed OpenPosition list for signal_gate (reversal cap check)
        portfolio_positions:   same list, also used by portfolio_risk (Greek/sector checks)
        sector_counts:         sector → position count mapping
        portfolio_beta:        sum of absolute betas across underlyings

    Both open_positions and portfolio_positions reference the same list object.
    Broker-sourced positions get is_reversal_trade from the DB-backed
    open_reversal_tickers view because the broker feed itself does not carry
    trustworthy reversal identity.
    """
    open_reversal_tickers = open_reversal_tickers or set()
    holdings: dict[str, dict[str, float | str | int]] = {}

    for position in live_broker_positions:
        ticker = _resolve_live_position_ticker(position)
        instrument = instrument_map.get(ticker, {})
        contracts = 1
        try:
            contracts = max(1, abs(int(getattr(position, "qty", 1) or 1)))
        except (TypeError, ValueError):
            contracts = 1
        holding = holdings.setdefault(
            ticker,
            {
                "ticker": ticker,
                "sector": instrument.get("gics_sector") or "Unknown",
                "beta": float(instrument.get("beta_to_spy", 1.0) or 1.0),
                "contracts": 0,
            },
        )
        holding["contracts"] = int(holding.get("contracts", 0) or 0) + contracts

    sector_counts = Counter(str(item["sector"]) for item in holdings.values())
    portfolio_positions = [
        OpenPosition(
            ticker=str(item["ticker"]),
            gics_sector=str(item["sector"]),
            beta=float(item["beta"]),
            contracts=int(item.get("contracts", 1) or 1),
            is_reversal_trade=str(item["ticker"]) in open_reversal_tickers,
        )
        for item in holdings.values()
    ]
    # For options, raw contract count is not a stable portfolio-beta proxy.
    # Count one beta contribution per underlying exposure so the live risk
    # snapshot stays interpretable and does not explode on multi-contract lots.
    portfolio_beta = sum(abs(float(item["beta"])) for item in holdings.values())
    return (
        set(holdings.keys()),
        portfolio_positions,  # open_positions — typed, replaces former list[dict]
        portfolio_positions,
        dict(sector_counts),
        portfolio_beta,
    )


def _build_gate_open_position_from_signal(signal: Signal) -> OpenPosition:
    """Build the gate-only same-cycle position placeholder for reversal concurrency.

    This view is intentionally lightweight and only exists so later Step 4 gate
    evaluations can see earlier gate-approved reversal candidates in the same cycle.
    It is not used for option-book Greeks or execution sizing.
    """
    fingerprint = signal.fingerprint or {}
    return OpenPosition(
        ticker=signal.ticker,
        gics_sector=str(fingerprint.get("gics_sector", "") or "Unknown"),
        beta=float(fingerprint.get("beta", 1.0) or 1.0),
        contracts=1,
        asset_class="option" if signal.option_type is not None else "stock",
        is_reversal_trade=bool(fingerprint.get("is_reversal_trade", False)),
    )


def _build_candidate_option_exposure(
    *,
    signal: Signal,
    option_quote: OptionQuote,
    contracts: int,
) -> OptionExposure:
    """Build the candidate option exposure used by the portfolio Greek gate."""
    available_greeks = set(getattr(option_quote, "available_greeks", ()) or ())
    if not available_greeks:
        available_greeks = {
            greek
            for greek in ("delta", "gamma", "theta", "vega")
            if hasattr(option_quote, greek) and getattr(option_quote, greek) is not None
        }
    required_fields = required_option_greek_fields()
    missing_fields = [field for field in required_fields if field not in available_greeks]
    underlying_price = float(getattr(option_quote, "underlying_price", 0.0) or 0.0)
    if "gamma" in required_fields and underlying_price <= 0:
        missing_fields.append("underlying_price")

    return build_option_exposure(
        ticker=signal.ticker,
        expiry=option_quote.expiry,
        contracts=contracts,
        entry_price=option_quote.ask,
        underlying_price=underlying_price,
        delta=getattr(option_quote, "delta", None),
        gamma=getattr(option_quote, "gamma", None),
        theta=getattr(option_quote, "theta", None),
        vega=getattr(option_quote, "vega", None),
        position_sign=(1 if signal.direction == Direction.LONG else -1),
        missing_fields=tuple(missing_fields),
    )


def _record_option_economics_metrics(
    signal: Signal, metrics: dict[str, float], *, veto_reason: str | None = None
) -> None:
    """Persist option-economics telemetry onto the signal fingerprint."""
    fingerprint = signal.fingerprint or {}
    signal.fingerprint = fingerprint
    for key in (
        "theta_burden",
        "spread_tax",
        "iv_richness_soft_penalty",
        "premium_to_move_ratio",
        "expected_underlying_move",
        "expected_option_gain_dollars",
        "spread_cost_dollars",
        "theta_decay_dollars",
        "iv_richness_penalty_dollars",
        "ev_proxy",
        "ev_proxy_ratio",
        "term_structure_penalty",
        "dte_preference_penalty",
    ):
        if key in metrics:
            fingerprint[key] = float(metrics[key])
    if veto_reason is not None:
        fingerprint["ev_veto_reason"] = veto_reason


def _record_prefixed_option_economics_metrics(
    signal: Signal,
    metrics: dict[str, float],
    *,
    prefix: str,
) -> None:
    """Persist prefixed learning-only option-economics telemetry."""
    fingerprint = signal.fingerprint or {}
    signal.fingerprint = fingerprint
    for key in (
        "theta_burden",
        "spread_tax",
        "iv_richness_soft_penalty",
        "premium_to_move_ratio",
        "expected_underlying_move",
        "expected_option_gain_dollars",
        "spread_cost_dollars",
        "theta_decay_dollars",
        "iv_richness_penalty_dollars",
        "ev_proxy",
        "ev_proxy_ratio",
        "term_structure_penalty",
        "dte_preference_penalty",
    ):
        if key in metrics:
            fingerprint[f"{prefix}_{key}"] = float(metrics[key])


def _record_gate_option_preflight_snapshot(
    signal: Signal,
    option_quote: OptionQuote,
    *,
    snapshot_price: float,
    features: dict | None = None,
) -> None:
    """Capture gate-time option quote + economics for learning only.

    This telemetry is intentionally non-blocking: any exception is swallowed so
    learning instrumentation can never affect approvals or execution.
    """
    try:
        fingerprint = signal.fingerprint or {}
        signal.fingerprint = fingerprint
        gate_bid = float(getattr(option_quote, "bid", 0.0) or 0.0)
        gate_ask = float(getattr(option_quote, "ask", 0.0) or 0.0)
        gate_mid = float(getattr(option_quote, "mid", 0.0) or 0.0)
        if gate_mid <= 0 and gate_bid > 0 and gate_ask > 0:
            gate_mid = (gate_bid + gate_ask) / 2.0
        fingerprint["gate_quote_bid"] = gate_bid
        fingerprint["gate_quote_ask"] = gate_ask
        fingerprint["gate_quote_mid"] = gate_mid
        fingerprint["gate_quote_spread_pct"] = float(
            getattr(option_quote, "spread_pct", 0.0) or 0.0
        )
        fingerprint["gate_quote_volume"] = int(getattr(option_quote, "volume", 0) or 0)
        fingerprint["gate_quote_open_interest"] = int(
            getattr(option_quote, "open_interest", 0) or 0
        )
        fingerprint["gate_quote_delta"] = float(getattr(option_quote, "delta", 0.0) or 0.0)
        fingerprint["gate_quote_gamma"] = float(getattr(option_quote, "gamma", 0.0) or 0.0)
        fingerprint["gate_quote_theta"] = float(getattr(option_quote, "theta", 0.0) or 0.0)
        fingerprint["gate_quote_vega"] = float(getattr(option_quote, "vega", 0.0) or 0.0)
        fingerprint["gate_quote_iv"] = float(getattr(option_quote, "implied_vol", 0.0) or 0.0)
        fingerprint["gate_quote_dte"] = int(getattr(option_quote, "dte", 0) or 0)
        fingerprint["gate_quote_underlying_price"] = float(
            getattr(option_quote, "underlying_price", snapshot_price) or snapshot_price
        )

        option_economics = _compute_option_economics_metrics(
            ask=gate_ask,
            bid=gate_bid,
            dte=int(getattr(option_quote, "dte", 0) or 0),
            implied_vol=float(getattr(option_quote, "implied_vol", 0.0) or 0.0),
            hv_20=float(fingerprint.get("hv_20", 0.0) or 0.0),
            delta=float(getattr(option_quote, "delta", 0.0) or 0.0),
            gamma=float(getattr(option_quote, "gamma", 0.0) or 0.0),
            theta=float(getattr(option_quote, "theta", 0.0) or 0.0),
            underlying_price=float(
                getattr(option_quote, "underlying_price", snapshot_price) or snapshot_price
            ),
            atr_14=float((features or {}).get("atr_14", 0.0) or 0.0),
        )
        _record_prefixed_option_economics_metrics(
            signal,
            option_economics,
            prefix="gate",
        )
    except Exception:
        logger.debug(
            "Gate option learning telemetry failed for %s",
            signal.ticker,
            exc_info=True,
        )


def _build_learning_signal_item(
    signal: Signal,
    *,
    stage: str,
    reason: str | None = None,
    option_quote: OptionQuote | None = None,
    extra: dict[str, object] | None = None,
    reason_code: str | None = None,
) -> dict[str, object]:
    """Build a compact learning row for scan-cycle metadata."""
    fingerprint = signal.fingerprint or {}
    item: dict[str, object] = {
        "ticker": signal.ticker,
        "direction": signal.resolved_thesis_direction.name,
        "option_type": signal.option_type.name if signal.option_type is not None else "",
        "stage": stage,
        "reason": reason,
        "signal_time": signal.signal_time.isoformat(),
        "setup_type": fingerprint.get("setup_type"),
        "entry_lane": fingerprint.get("entry_lane"),
        "bars_since_event": fingerprint.get("bars_since_event"),
        "snapshot_price": fingerprint.get("snapshot_price"),
        "entry_intraday_chg": fingerprint.get("entry_intraday_chg"),
        "htf_bias_aligned": fingerprint.get("htf_bias_aligned"),
        "intraday_session_regime": fingerprint.get("intraday_session_regime"),
        "preflight_spread_pct": fingerprint.get("preflight_spread_pct"),
        "preflight_open_interest": fingerprint.get("preflight_open_interest"),
        "preflight_volume": fingerprint.get("preflight_volume"),
        "gate_quote_bid": fingerprint.get("gate_quote_bid"),
        "gate_quote_ask": fingerprint.get("gate_quote_ask"),
        "gate_quote_mid": fingerprint.get("gate_quote_mid"),
        "gate_quote_spread_pct": fingerprint.get("gate_quote_spread_pct"),
        "gate_quote_volume": fingerprint.get("gate_quote_volume"),
        "gate_quote_open_interest": fingerprint.get("gate_quote_open_interest"),
        "gate_quote_delta": fingerprint.get("gate_quote_delta"),
        "gate_quote_gamma": fingerprint.get("gate_quote_gamma"),
        "gate_quote_theta": fingerprint.get("gate_quote_theta"),
        "gate_quote_vega": fingerprint.get("gate_quote_vega"),
        "gate_quote_iv": fingerprint.get("gate_quote_iv"),
        "gate_quote_dte": fingerprint.get("gate_quote_dte"),
        "gate_quote_underlying_price": fingerprint.get("gate_quote_underlying_price"),
        "gate_expected_option_gain_dollars": fingerprint.get("gate_expected_option_gain_dollars"),
        "gate_spread_cost_dollars": fingerprint.get("gate_spread_cost_dollars"),
        "gate_ev_proxy": fingerprint.get("gate_ev_proxy"),
        "gate_ev_proxy_ratio": fingerprint.get("gate_ev_proxy_ratio"),
    }
    if option_quote is not None:
        gate_bid = float(getattr(option_quote, "bid", 0.0) or 0.0)
        gate_ask = float(getattr(option_quote, "ask", 0.0) or 0.0)
        gate_mid = float(getattr(option_quote, "mid", 0.0) or 0.0)
        if gate_mid <= 0 and gate_bid > 0 and gate_ask > 0:
            gate_mid = (gate_bid + gate_ask) / 2.0
        item.setdefault("gate_quote_bid", gate_bid)
        item.setdefault("gate_quote_ask", gate_ask)
        item.setdefault("gate_quote_mid", gate_mid)
        item.setdefault(
            "gate_quote_spread_pct",
            float(getattr(option_quote, "spread_pct", 0.0) or 0.0),
        )
        item.setdefault(
            "gate_quote_open_interest", int(getattr(option_quote, "open_interest", 0) or 0)
        )
        item.setdefault("gate_quote_volume", int(getattr(option_quote, "volume", 0) or 0))
    if extra:
        item.update(extra)
    if reason_code is not None or item.get("reason") not in {None, ""}:
        resolved_reason_code = reason_code or _reason_code_from_stage_and_reason(
            stage=stage,
            reason=str(item.get("reason") or ""),
            key_risk=str(item.get("key_risk") or ""),
            verdict=str(item.get("verdict") or ""),
        )
        item["reason_code"] = resolved_reason_code
    return {key: value for key, value in item.items() if value is not None and value != ""}


def _open_position_from_option_exposure(
    *,
    signal: Signal,
    contracts: int,
    exposure: OptionExposure,
) -> OpenPosition:
    """Normalize a newly opened option trade into portfolio-risk state."""
    fingerprint = signal.fingerprint or {}
    return OpenPosition(
        ticker=signal.ticker,
        gics_sector=str(fingerprint.get("gics_sector", "") or "Unknown"),
        beta=float(fingerprint.get("beta", 1.0) or 1.0),
        contracts=int(contracts),
        asset_class="option",
        option_exposures=[exposure],
        option_greeks_complete=not exposure.missing_fields,
        option_greeks_missing_symbols=(
            [f"{signal.ticker}: {', '.join(exposure.missing_fields)}"]
            if exposure.missing_fields
            else []
        ),
        is_reversal_trade=bool(fingerprint.get("is_reversal_trade", False)),
    )


def _find_matching_option_snapshot(chain: list, identity) -> object | None:
    """Return the matching option-chain snapshot for a parsed broker position identity."""
    for snapshot in chain or []:
        contract = snapshot.contract
        if (
            str(contract.right or "").upper() == str(identity.option_side or "").upper()
            and contract.expiry == identity.expiry
            and abs(float(contract.strike) - float(identity.strike or 0.0)) < 0.01
        ):
            return snapshot
    return None


async def _build_option_exposure_portfolio_positions(
    *,
    base_positions: list[OpenPosition],
    live_broker_positions: list,
    additional_option_positions: list[OpenPosition] | None = None,
) -> list[OpenPosition]:
    """
    Enrich the base portfolio state with option-book exposures for live option positions.

    Used in both the live signal-gate preflight and the final execution path so
    option-book concentration checks see the current broker book in Greek terms.
    """
    additional_option_positions = additional_option_positions or []
    option_positions: list[tuple[object, object]] = []
    for position in live_broker_positions:
        identity = broker_identity(position)
        if identity is None or identity.asset_class != "option":
            continue
        if identity.expiry is None or identity.strike is None or identity.option_side is None:
            continue
        option_positions.append((position, identity))

    if not option_positions and not additional_option_positions:
        return list(base_positions)

    underlyings = sorted({identity.ticker for _, identity in option_positions})
    snapshot_map: dict[str, object] = {}
    chain_cache: dict[str, list] = {}
    if underlyings:
        try:
            snapshot_map = await execution_broker.get_snapshots(underlyings)
        except Exception as exc:
            logger.warning(
                "Option Greek portfolio check: underlying snapshot fetch failed: %s", exc
            )
        for ticker in underlyings:
            try:
                chain_cache[ticker] = await execution_broker.get_option_chain(ticker)
            except Exception as exc:
                logger.warning(
                    "Option Greek portfolio check: option chain fetch failed for %s: %s",
                    ticker,
                    exc,
                )
                chain_cache[ticker] = []

    exposures_by_ticker: dict[str, list[OptionExposure]] = defaultdict(list)
    missing_by_ticker: dict[str, list[str]] = defaultdict(list)
    required_fields = required_option_greek_fields()

    for position, identity in option_positions:
        match = _find_matching_option_snapshot(chain_cache.get(identity.ticker, []), identity)
        if match is None:
            missing_by_ticker[identity.ticker].append(f"{position.symbol}: contract_not_found")
            continue

        underlying_snapshot = snapshot_map.get(identity.ticker)
        underlying_price = float(getattr(underlying_snapshot, "last", 0.0) or 0.0)
        missing_fields = [field for field in required_fields if getattr(match, field, None) is None]
        if "gamma" in required_fields and underlying_price <= 0:
            missing_fields.append("underlying_price")

        try:
            qty = int(getattr(position, "qty", 0) or 0)
        except (TypeError, ValueError):
            qty = 0
        try:
            entry_price = float(getattr(position, "avg_entry_price", 0.0) or 0.0)
        except (TypeError, ValueError):
            entry_price = 0.0
        exposure = build_option_exposure(
            ticker=identity.ticker,
            expiry=identity.expiry,
            contracts=abs(qty),
            entry_price=entry_price,
            underlying_price=underlying_price,
            delta=getattr(match, "delta", None),
            gamma=getattr(match, "gamma", None),
            theta=getattr(match, "theta", None),
            vega=getattr(match, "vega", None),
            position_sign=(1 if qty >= 0 else -1),
            missing_fields=tuple(missing_fields),
        )
        exposures_by_ticker[identity.ticker].append(exposure)
        if missing_fields:
            missing_by_ticker[identity.ticker].append(
                f"{position.symbol}: {', '.join(sorted(set(missing_fields)))}"
            )

    merged_positions: dict[str, OpenPosition] = {
        position.ticker: OpenPosition(
            ticker=position.ticker,
            gics_sector=position.gics_sector,
            beta=position.beta,
            contracts=position.contracts,
            daily_returns=position.daily_returns,
            asset_class=position.asset_class,
            option_exposures=list(position.option_exposures),
            option_greeks_complete=position.option_greeks_complete,
            option_greeks_missing_symbols=list(position.option_greeks_missing_symbols),
        )
        for position in base_positions
    }

    for ticker, exposures in exposures_by_ticker.items():
        base = merged_positions.get(ticker)
        if base is None:
            continue
        base.asset_class = "option"
        base.option_exposures = exposures
        base.option_greeks_complete = len(missing_by_ticker.get(ticker, [])) == 0
        base.option_greeks_missing_symbols = list(missing_by_ticker.get(ticker, []))

    for position in additional_option_positions:
        merged_positions[position.ticker] = position

    return list(merged_positions.values())


def _estimate_live_option_premium(position: object) -> float:
    """Return the cash committed (cost basis) for an open option position.

    Uses avg_entry_price × qty × 100 — the actual capital deployed — rather
    than current market_value.  Market value grows as winning positions move in
    our favour, which would incorrectly crowd out new entries even though no
    additional cash has been committed.  Cost basis is constant after entry and
    accurately reflects how much premium budget is consumed.
    """
    asset_class = str(getattr(position, "asset_class", "") or "").lower()
    if asset_class not in {"option", "us_option"}:
        return 0.0

    try:
        qty = abs(int(getattr(position, "qty", 0) or 0))
    except (TypeError, ValueError):
        qty = 0
    try:
        avg_entry_price = float(getattr(position, "avg_entry_price", 0.0) or 0.0)
    except (TypeError, ValueError):
        avg_entry_price = 0.0
    if qty > 0 and avg_entry_price > 0:
        return qty * avg_entry_price * OPTIONS_MULTIPLIER
    return 0.0


async def run_full_scan_cycle(deps: ScanCycleDependencies) -> None:
    try:
        await asyncio.wait_for(_scan_cycle_lock.acquire(), timeout=0.001)
    except TimeoutError:
        deps.logger.warning("Scan cycle already running — skipping overlapping invocation")
        return

    try:
        await _run_full_scan_cycle_impl(deps)
    finally:
        _scan_cycle_lock.release()


async def _run_full_scan_cycle_impl(deps: ScanCycleDependencies) -> None:
    """
    Full 10-step automated trading pipeline.

    This module owns scan-cycle orchestration only. Lower-level helpers remain
    injected so Phase 2 can stay behavior-preserving.
    """
    logger = deps.logger
    ET = deps.et
    cycle_started_at = time.perf_counter()
    uw_usage_before = unusual_whales.get_usage_snapshot(now_et=market_clock.now_et())
    freshness_live_data_cache: dict[str, dict[str, object] | None] = {}

    scan_summary: dict[str, object] = {
        "scanner_count": 0,
        "merged_count": 0,
        "source_bucket_counts": {},
        "funnel_counts": {stage: 0 for stage in _FUNNEL_STAGE_KEYS},
        "hard_block_audit": {
            "by_category": {},
            "by_stage": {},
            "by_reason": {},
            "by_reason_code": {},
        },
        "db_backed_count": 0,
        "priced_count": 0,
        "priced_count_raw": 0,
        "price_floor_filtered_count": 0,
        "ready_count": 0,
        "warming_count": 0,
        "unavailable_count": 0,
        "inline_instrument_created": 0,
        "inline_backfill_requested": 0,
        "inline_backfilled_tickers": 0,
        "inline_backfilled_bars": 0,
        "inline_backfill_errors": 0,
        "inline_backfill_deferred": 0,
        "minervini_passed": 0,
        "macro_momentum_passed_count": 0,
        "macro_momentum_rejected_count": 0,
        "macro_momentum_reject_reasons": {},
        "dealer_tape_flow_passed_count": 0,
        "dealer_tape_flow_rejected_count": 0,
        "dealer_tape_flow_breakdown_count": 0,
        "dealer_tape_flow_reversal_count": 0,
        "dealer_tape_flow_reject_reasons": {},
        "minervini_ambiguous_count": 0,
        "freshness_passed_count": 0,
        "freshness_passed_clean_count": 0,
        "freshness_passed_orb_count": 0,
        "freshness_passed_override_count": 0,
        "freshness_passed_stacked_recovery_count": 0,
        "freshness_passed_dealer_tape_count": 0,
        "freshness_blocked": 0,
        "freshness_blocked_count": 0,
        "freshness_block_reasons": {},
        "core_intraday_structure_override_evaluated_count": 0,
        "core_intraday_structure_override_count": 0,
        "core_intraday_structure_override_reject_count": 0,
        "call_continuation_exception_passed_count": 0,
        "put_continuation_exception_passed_count": 0,
        "orb_trigger_evaluated_count": 0,
        "orb_trigger_passed_count": 0,
        "orb_trigger_rejected_count": 0,
        "orb_trigger_reject_reasons": {},
        "step2_qualified_count": 0,
        "approval_mode": "ai",
        "ai_queue_count": 0,
        "ai_queue_cap": settings.ai_verdict.max_calls_per_cycle,
        "ai_deferred_count": 0,
        "top_candidates_count": 0,
        "enriched_count": 0,
        "signals_built_count": 0,
        "passed_normalized_option_gate_count": 0,
        "passed_contract_preflight_count": 0,
        "passed_exact_size_portfolio_risk_count": 0,
        "executable_trade_candidates_count": 0,
        "gate_passed": [],
        "gate_blocked": [],
        "ai_approved": [],
        "ai_rejected": [],
        "macro_blocked": [],
        "contract_blocked": [],
        "ev_veto_blocked": [],
        "trades_allocated": 0,
        "trades_executed": 0,
        "ai_evaluated": 0,
        "ai_timeouts": 0,
        "scan_duration_ms": 0,
        "reversal_mode_active": False,
        "reversal_whale_verdict": "",
        "reversal_whale_reason": "",
        "reversal_whale_confidence": None,
        "reversal_whale_telemetry": {},
        "whale_trade_alerts_sent": 0,
        "reversal_trades_executed": 0,
        "intraday_session_regime": {},
        "recovery_regime_diagnostics": {},
        "freshness_live_volume_source": settings.freshness_gate.live_volume_source,
        "freshness_live_volume_override_applied_count": 0,
        "freshness_live_volume_missing_count": 0,
        "uw_usage_cycle": {},
        "uw_usage_day_total": 0,
    }

    if not await deps.ensure_db_ready("scan cycle"):
        return

    # HMC concurrency counters: must run after the DB pool is ready so the
    # open-position query returns real counts instead of 0 on cold start.
    global _hmc_open_position_count
    _reset_hmc_session_counters()
    _hmc_open_position_count = await _refresh_hmc_open_position_count()

    cycle_id = await monitoring_state.start_scan_cycle(
        market_state=(
            "market_open"
            if market_clock.is_market_open()
            else "pre_market"
            if market_clock.is_pre_market()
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
        # Codex P1 review on PR #53: the sector_evaluator log line was
        # originally only emitted on the happy-path exit at the bottom of
        # this function, creating a blind spot on reject-heavy cycles
        # (those that return early at "no candidates" / "no signals passed
        # gate" / etc.). Hooking the emit into finalize_cycle — which
        # every cycle exit path calls right before returning — guarantees
        # the line fires regardless of how the cycle terminates.
        _emit_sector_evaluator_summary(scan_summary)
        _sync_scan_summary_stage_counts(scan_summary)
        scan_summary["scan_duration_ms"] = int((time.perf_counter() - cycle_started_at) * 1000)
        uw_usage_after = unusual_whales.get_usage_snapshot(now_et=market_clock.now_et())
        uw_usage_cycle = _diff_usage_snapshots(uw_usage_before, uw_usage_after)
        scan_summary["uw_usage_cycle"] = uw_usage_cycle
        scan_summary["uw_usage_day_total"] = int(uw_usage_after.get("total_calls", 0) or 0)
        if int(uw_usage_cycle.get("total_calls", 0) or 0) > 0:
            logger.info(
                "Unusual Whales usage: cycle=%s calls (%s) | day_total=%s calls",
                int(uw_usage_cycle.get("total_calls", 0) or 0),
                _format_top_reason_counts(
                    uw_usage_cycle.get("by_bucket", {})
                    if isinstance(uw_usage_cycle.get("by_bucket"), dict)
                    else {},
                    limit=5,
                ),
                int(uw_usage_after.get("total_calls", 0) or 0),
            )
        await monitoring_state.finish_scan_cycle(
            cycle_id,
            scan_summary,
            skipped_reason=skipped_reason,
            trades_executed_count=int(scan_summary["trades_executed"]),
            metadata={
                "funnel_counts": scan_summary.get("funnel_counts", {}),
                "hard_block_audit": scan_summary.get("hard_block_audit", {}),
                "intraday_session_regime": scan_summary.get("intraday_session_regime", {}),
                "recovery_regime_diagnostics": scan_summary.get("recovery_regime_diagnostics", {}),
                "contract_blocked": scan_summary.get("contract_blocked", []),
                "ev_veto_blocked": scan_summary.get("ev_veto_blocked", []),
                "reversal_whale": {
                    "verdict": scan_summary.get("reversal_whale_verdict", ""),
                    "reason": scan_summary.get("reversal_whale_reason", ""),
                    "confidence": scan_summary.get("reversal_whale_confidence"),
                    "telemetry": scan_summary.get("reversal_whale_telemetry", {}),
                },
                "uw_usage_cycle": scan_summary.get("uw_usage_cycle", {}),
                "uw_usage_day_total": scan_summary.get("uw_usage_day_total", 0),
            },
        )

    async def send_scan_summary(skipped_reason: str | None = None) -> None:
        # Only alert when there is something actionable: a trade executed,
        # or at least one signal survived all mechanical filters (ai_approved).
        # Silent cycles (all blocked early) generate too much noise.
        trades_executed = int(scan_summary["trades_executed"])
        approved_count = len(scan_summary["ai_approved"])
        if trades_executed == 0 and approved_count == 0:
            logger.debug("Suppressing scan summary alert — no actionable signals this cycle")
            return
        await telegram_alerter.send_scan_summary(
            scanner_count=int(scan_summary["scanner_count"]),
            merged_count=int(scan_summary["merged_count"]),
            source_bucket_counts=scan_summary["source_bucket_counts"],
            db_backed_count=int(scan_summary["db_backed_count"]),
            priced_count=int(scan_summary["priced_count"]),
            ready_count=int(scan_summary["ready_count"]),
            warming_count=int(scan_summary["warming_count"]),
            unavailable_count=int(scan_summary["unavailable_count"]),
            minervini_passed=int(scan_summary["minervini_passed"]),
            minervini_ambiguous_count=int(scan_summary.get("minervini_ambiguous_count", 0) or 0),
            freshness_enabled=settings.trade_mode == "options",
            freshness_passed_count=int(scan_summary.get("freshness_passed_count", 0) or 0),
            freshness_blocked_count=int(scan_summary.get("freshness_blocked_count", 0) or 0),
            freshness_block_reasons=scan_summary.get("freshness_block_reasons", {}),
            approval_mode=str(scan_summary.get("approval_mode", "ai")),
            ai_queue_count=int(scan_summary["ai_queue_count"]),
            ai_queue_cap=int(scan_summary["ai_queue_cap"]),
            ai_deferred_count=int(scan_summary["ai_deferred_count"]),
            top_candidates_count=int(scan_summary["top_candidates_count"]),
            enriched_count=int(scan_summary["enriched_count"]),
            signals_built_count=int(scan_summary["signals_built_count"]),
            gate_passed=scan_summary["gate_passed"],
            gate_blocked=scan_summary["gate_blocked"],
            ai_approved=scan_summary["ai_approved"],
            ai_rejected=scan_summary["ai_rejected"],
            macro_blocked=scan_summary["macro_blocked"],
            trades_allocated=int(scan_summary["trades_allocated"]),
            ai_evaluated=int(scan_summary["ai_evaluated"]),
            ai_timeouts=int(scan_summary["ai_timeouts"]),
            scan_duration_ms=int(scan_summary["scan_duration_ms"]),
            skipped_reason=skipped_reason,
        )

    logger.info("Step 1: Running IBKR scanner discovery...")
    try:
        scanner_details = await market_data_provider.stage0_scanner_discovery_details()
        scanner_tickers = list(scanner_details.get("tickers", []))
        scan_summary["source_bucket_counts"] = dict(scanner_details.get("source_bucket_counts", {}))
        logger.info(f"Scanner found {len(scanner_tickers)} candidates")
        scan_summary["scanner_count"] = len(scanner_tickers)
    except Exception as e:
        logger.warning(f"Scanner failed: {e}")
        scanner_tickers = []
        scan_summary["source_bucket_counts"] = {}

    db_rows = await db.fetch("SELECT ticker FROM instruments WHERE in_watchlist = true")
    db_tickers = [r["ticker"] for r in db_rows]
    dealer_tape_seed_tickers = _resolve_dealer_tape_discovery_tickers()
    uw_flow_rows_by_ticker: dict[str, list[dict]] = {}
    uw_market_tide_rows: list[dict] = []
    if _should_load_uw_flow_context():
        initial_candidate_count = len(
            {
                str(ticker or "").strip().upper()
                for ticker in db_tickers + scanner_tickers + dealer_tape_seed_tickers
                if str(ticker or "").strip()
            }
        )
        uw_flow_rows_by_ticker, uw_market_tide_rows = await _load_uw_flow_primary_context(
            candidate_count=max(initial_candidate_count, 1)
        )
        logger.info(
            "UW flow context: %s ticker rows, market_tide_samples=%s",
            len(uw_flow_rows_by_ticker),
            len(uw_market_tide_rows),
        )
    dealer_tape_tickers = _resolve_dealer_tape_discovery_tickers(
        flow_rows_by_ticker=uw_flow_rows_by_ticker
    )
    source_bucket_counts = dict(scan_summary["source_bucket_counts"])
    source_bucket_counts["db_watchlist"] = len(db_tickers)
    if dealer_tape_tickers:
        source_bucket_counts["dealer_tape_universe"] = len(dealer_tape_tickers)
    scan_summary["source_bucket_counts"] = source_bucket_counts
    merged = list(
        dict.fromkeys(
            str(ticker or "").strip().upper()
            for ticker in db_tickers + scanner_tickers + dealer_tape_tickers
            if str(ticker or "").strip()
        )
    )
    raw_merged_count = len(merged)
    filtered_symbols: list[str] = []
    if settings.trade_mode == "options":
        merged, filtered_symbols = _filter_live_scan_candidate_tickers(merged)
    merged, index_etf_excluded = _apply_index_etf_exclusion(
        merged,
        trade_mode=settings.trade_mode,
        exclude_index_etfs=getattr(settings.options, "exclude_index_etfs", False),
    )
    logger.info(
        f"Merged candidates: {len(db_tickers)} DB watchlist + "
        f"{len(scanner_tickers)} scanner + "
        f"{len(dealer_tape_tickers)} dealer_tape = {raw_merged_count} unique"
    )
    if filtered_symbols:
        sample = ", ".join(filtered_symbols[:8])
        remainder = len(filtered_symbols) - min(len(filtered_symbols), 8)
        suffix = f" (+{remainder} more)" if remainder > 0 else ""
        logger.info(
            "Symbol hygiene filtered %s non-standard/non-optionable tickers before snapshot scan: %s%s",
            len(filtered_symbols),
            sample,
            suffix,
        )
    if index_etf_excluded:
        logger.info(
            "Index ETF exclusion: dropped %d tickers (%s) — owned by run_index_reaction engine",
            len(index_etf_excluded),
            ", ".join(sorted(index_etf_excluded)),
        )
    scanner_tickers = merged
    scan_summary["merged_count"] = len(merged)
    scan_summary["merged_count_raw"] = raw_merged_count
    scan_summary["symbol_hygiene_filtered_count"] = len(filtered_symbols)
    funnel_counts = _ensure_scan_counter_container(
        scan_summary,
        "funnel_counts",
        allowed_keys=_FUNNEL_STAGE_KEYS,
    )
    funnel_counts["candidates_found"] = len(merged)

    if whale_engine.should_run_trade_alerts() or whale_engine.should_run_index_volume_alerts():
        try:
            whale_trade_alerts, whale_index_volume_alerts = await asyncio.wait_for(
                asyncio.gather(
                    (
                        whale_engine.collect_unusual_trade_alerts(watchlist_tickers=db_tickers)
                        if whale_engine.should_run_trade_alerts()
                        else asyncio.sleep(0, result=[])
                    ),
                    (
                        whale_engine.collect_unusual_index_volume_alerts()
                        if whale_engine.should_run_index_volume_alerts()
                        else asyncio.sleep(0, result=[])
                    ),
                ),
                timeout=20.0,
            )
            for alert in whale_trade_alerts:
                sent = await telegram_alerter.send_message(alert.message, alert.alert_type)
                if sent:
                    scan_summary["whale_trade_alerts_sent"] = (
                        int(scan_summary.get("whale_trade_alerts_sent", 0) or 0) + 1
                    )
            for alert in whale_index_volume_alerts:
                sent = await telegram_alerter.send_message(alert.message, alert.alert_type)
                if sent:
                    scan_summary["whale_index_volume_alerts_sent"] = (
                        int(scan_summary.get("whale_index_volume_alerts_sent", 0) or 0) + 1
                    )
        except Exception as exc:
            logger.warning("Whale alerts failed: %s", exc)

    if not scanner_tickers:
        logger.info("No candidates at all — skipping cycle")
        await finalize_cycle("No candidates were available for this cycle.")
        await send_scan_summary("No candidates were available for this cycle.")
        return

    try:
        spy_row = await db.fetchrow("SELECT instrument_id FROM instruments WHERE ticker = 'SPY'")
        if spy_row:
            spy_bars_raw = await db.fetch(
                "SELECT * FROM bars WHERE instrument_id = $1 AND timeframe = '1d' "
                "ORDER BY bar_time DESC LIMIT 260",
                spy_row["instrument_id"],
            )
            spy_bar_list: list[Bar] = []
            if len(spy_bars_raw) >= 60:
                spy_bar_list = [
                    Bar(
                        instrument_id=b["instrument_id"],
                        ticker="SPY",
                        timeframe=Timeframe.D1,
                        bar_time=b["bar_time"],
                        open=float(b["open"]),
                        high=float(b["high"]),
                        low=float(b["low"]),
                        close=float(b["close"]),
                        volume=int(b["volume"]),
                    )
                    for b in reversed(spy_bars_raw)
                ]
            else:
                # DB has insufficient SPY bars (e.g. after a DB wipe) — fall back to Alpaca API.
                logger.warning(
                    "Regime: only %d SPY bars in DB (need 60) — fetching from Alpaca API",
                    len(spy_bars_raw),
                )
                try:
                    _end = datetime.now(UTC)
                    _start = _end - timedelta(days=400)
                    _inst_id = int(spy_row["instrument_id"])
                    broker_bars = await execution_broker.get_bars(
                        "SPY", "1Day", _start, _end, limit=300
                    )
                    if len(broker_bars) >= 60:
                        spy_bar_list = [
                            Bar(
                                instrument_id=_inst_id,
                                ticker="SPY",
                                timeframe=Timeframe.D1,
                                bar_time=b.timestamp,
                                open=b.open,
                                high=b.high,
                                low=b.low,
                                close=b.close,
                                volume=int(b.volume),
                            )
                            for b in broker_bars
                        ]
                        logger.info("Regime: loaded %d SPY bars from Alpaca API", len(spy_bar_list))
                    else:
                        logger.warning(
                            "Regime: Alpaca returned only %d SPY bars — stays UNKNOWN",
                            len(broker_bars),
                        )
                except Exception as _api_err:
                    logger.warning(
                        "Regime: Alpaca SPY bar fetch failed: %s — stays UNKNOWN", _api_err
                    )

            if spy_bar_list:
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
    except Exception as e:
        logger.warning(f"Regime classification failed: {e}")

    # Assess market direction for reversal mode.
    # DirectionEngine fetches live SPY/QQQ bars + snapshots from the broker and
    # scores structural-vs-tape confluence.  If a counter-trend setup is detected
    # (e.g. bearish structure + oversold RSI + big intraday bounce), it returns
    # is_reversal=True and bias=BULLISH (or BEARISH for a fade), which downstream
    # uses to override the per-ticker Minervini option_type and apply tighter sizing.
    _direction_decision = None
    _reversal_whale_result = None
    if settings.trade_mode == "options" and settings.reversal.enabled:
        try:
            from data.execution import execution_broker as _exec_broker

            _direction_decision = await DirectionEngine(_exec_broker).assess()
            if _direction_decision.is_reversal:
                if whale_engine.should_run_reversal_confirmation():
                    _reversal_whale_result = await whale_engine.assess_reversal(_direction_decision)
                    scan_summary["reversal_whale_verdict"] = _reversal_whale_result.verdict
                    scan_summary["reversal_whale_reason"] = _reversal_whale_result.reason
                    scan_summary["reversal_whale_confidence"] = _reversal_whale_result.confidence
                    if whale_engine.reversal_telemetry_enabled():
                        scan_summary["reversal_whale_telemetry"] = dict(
                            _reversal_whale_result.context
                        )
                    _conf = _reversal_whale_result.confidence
                    _conf_str = f"{_conf:.2f}" if _conf is not None else "N/A"
                    logger.info(
                        "REVERSAL UW %s: %s confidence=%s context=%s",
                        _reversal_whale_result.verdict.upper(),
                        _reversal_whale_result.reason,
                        _conf_str,
                        _reversal_whale_result.context,
                    )
                    if _reversal_whale_result.verdict == "veto":
                        _direction_decision = whale_engine.neutralize_reversal_decision(
                            _direction_decision,
                            reason=_reversal_whale_result.reason,
                        )

                if _direction_decision is not None and _direction_decision.is_reversal:
                    ri = _direction_decision.reversal_info
                    scan_summary["reversal_mode_active"] = True
                    logger.info(
                        f"REVERSAL MODE active: type={ri.reversal_type} "
                        f"strength={ri.strength:.2f} signals={ri.signals}"
                    )
            else:
                logger.debug(
                    f"Direction: bias={_direction_decision.bias.value} "
                    f"conflict={_direction_decision.intraday_conflict}"
                )
            logger.info(
                _format_reversal_status_line(
                    _direction_decision,
                    _reversal_whale_result,
                )
            )
        except Exception as _dir_err:
            logger.warning(f"Direction assessment failed (reversal mode skipped): {_dir_err}")

    logger.info(f"Step 2: Price scan for {len(scanner_tickers)} tickers...")

    db_instruments = await db.fetch(
        "SELECT instrument_id, ticker, gics_sector, beta_to_spy FROM instruments"
    )
    instrument_map = _build_instrument_map(db_instruments)
    scan_summary["db_backed_count"] = sum(1 for t in scanner_tickers if t in instrument_map)
    logger.info(
        f"Known-instrument candidates before readiness filter: {int(scan_summary['db_backed_count'])}"
    )

    snapshots = await market_data_provider.stage1_snapshot_scan(scanner_tickers)
    snap_prices = {s["ticker"]: s for s in snapshots if s.get("last") and s["last"] > 0}
    raw_priced_count = len(snap_prices)
    logger.info(f"Snapshots with valid price: {raw_priced_count}")
    scan_summary["priced_count_raw"] = raw_priced_count

    price_floor = _resolve_live_scan_snapshot_price_floor()
    snap_prices, price_floor_filtered = _filter_snapshot_prices_by_min_price(
        snap_prices,
        min_price=price_floor,
    )
    if price_floor_filtered:
        sample = ", ".join(f"{ticker}=${price:.2f}" for ticker, price in price_floor_filtered[:8])
        remainder = len(price_floor_filtered) - min(len(price_floor_filtered), 8)
        suffix = f" (+{remainder} more)" if remainder > 0 else ""
        logger.info(
            "Top-level price floor filtered %s tickers below $%.2f before readiness: %s%s",
            len(price_floor_filtered),
            price_floor,
            sample,
            suffix,
        )
    scan_summary["price_floor_filtered_count"] = len(price_floor_filtered)
    scan_summary["priced_count"] = len(snap_prices)

    qualified = []
    now_utc = datetime.now(UTC)
    instrument_map, prep_stats = await _prepare_priced_tickers_for_scan(
        list(snap_prices.keys()),
        instrument_map,
        now_utc=now_utc,
        logger=logger,
    )
    scan_summary["inline_instrument_created"] = prep_stats["instrument_created"]
    scan_summary["inline_backfill_requested"] = prep_stats["backfill_requested"]
    scan_summary["inline_backfilled_tickers"] = prep_stats["backfilled_tickers"]
    scan_summary["inline_backfilled_bars"] = prep_stats["backfilled_bars"]
    scan_summary["inline_backfill_errors"] = prep_stats["backfill_errors"]
    scan_summary["inline_backfill_deferred"] = prep_stats["backfill_deferred"]
    if prep_stats["instrument_created"] or prep_stats["backfill_requested"]:
        logger.info(
            "Same-cycle scan prep complete: created=%s, requested=%s, backfilled=%s, deferred=%s, errors=%s",
            prep_stats["instrument_created"],
            prep_stats["backfill_requested"],
            prep_stats["backfilled_tickers"],
            prep_stats["backfill_deferred"],
            prep_stats["backfill_errors"],
        )

    recovery_session_regime = classify_intraday_session_regime(
        snapshot_rows=list(snap_prices.values()),
        qualified_candidates=[],
    )
    recovery_diagnostics = _build_recovery_regime_diagnostics(recovery_session_regime)
    recovery_regime_active = bool(recovery_diagnostics.get("recovery_regime_active", False))
    recovery_intraday_bar_cache: dict[str, list[object] | None] = {}
    dealer_tape_gamma_cache: dict[str, dict[str, object]] = {}
    early_sector_heat_ranked = _rank_early_sector_heat_from_snapshots(snap_prices)
    early_sector_heat_by_name = {item.basket_name: item for item in early_sector_heat_ranked}
    if early_sector_heat_ranked:
        scan_summary["early_sector_hot_sectors"] = [
            {
                "basket": item.basket_name,
                "score": item.heat_score,
                "rank": item.rank,
                "etf": item.etf,
            }
            for item in early_sector_heat_ranked
            if item.is_hot
        ]
        logger.info(
            "Early sector shadow hot sectors: %s",
            ", ".join(
                f"{item.basket_name}={item.heat_score:.1f}"
                for item in early_sector_heat_ranked
                if item.is_hot
            )
            or "none",
        )
    scan_summary["recovery_regime_detected"] = recovery_regime_active
    scan_summary["recovery_regime_diagnostics"] = recovery_diagnostics
    logger.info(
        "Recovery diagnostics: enabled=%s regime=%s vix_bucket=%s session=%s proxy=%.2f%% breadth=%s active=%s reason=%s",
        recovery_diagnostics.get("feature_enabled", False),
        recovery_diagnostics.get("current_regime", "unknown"),
        recovery_diagnostics.get("vix_bucket", ""),
        recovery_diagnostics.get("intraday_session_label", ""),
        float(recovery_diagnostics.get("proxy_change_pct", 0.0) or 0.0) * 100.0,
        (
            f"{float(recovery_diagnostics['breadth_balance']):.2f}"
            if recovery_diagnostics.get("breadth_balance") is not None
            else "n/a"
        ),
        recovery_regime_active,
        recovery_diagnostics.get("activation_reason")
        or recovery_diagnostics.get("inactive_reason", ""),
    )
    if recovery_regime_active:
        logger.info(
            "Recovery regime active: proxy=%s move=%.2f%% breadth=%s score=%s",
            recovery_session_regime.market_proxy or "none",
            (recovery_session_regime.proxy_change_pct or 0.0) * 100.0,
            (
                f"{recovery_session_regime.breadth_balance:.2f}"
                if recovery_session_regime.breadth_balance is not None
                else "n/a"
            ),
            recovery_session_regime.score,
        )

    for ticker, snap in snap_prices.items():
        price = snap.get("last", 0.0)
        if not price or price <= 0:
            continue

        inst_row = instrument_map.get(ticker)
        if not inst_row:
            scan_summary["warming_count"] = int(scan_summary["warming_count"]) + 1
            logger.info(f"  {ticker}: warming — instrument missing")
            continue

        inst_id = inst_row["instrument_id"]
        try:
            bars = await _load_local_daily_bars(inst_id, ticker=ticker)
        except Exception as e:
            scan_summary["unavailable_count"] = int(scan_summary["unavailable_count"]) + 1
            logger.warning(f"  {ticker}: unavailable — daily bar load failed: {e}")
            continue

        readiness_state, readiness_reason = _classify_local_readiness(
            bars,
            now_utc=now_utc,
        )
        if readiness_state == "warming":
            scan_summary["warming_count"] = int(scan_summary["warming_count"]) + 1
            logger.info(f"  {ticker}: warming — {readiness_reason}")
            continue
        if readiness_state == "unavailable":
            scan_summary["unavailable_count"] = int(scan_summary["unavailable_count"]) + 1
            logger.warning(f"  {ticker}: unavailable — {readiness_reason}")
            continue

        scan_summary["ready_count"] = int(scan_summary["ready_count"]) + 1

        bar_list = [
            Bar(
                instrument_id=b["instrument_id"],
                ticker=ticker,
                timeframe=Timeframe.D1,
                bar_time=b["bar_time"],
                open=float(b["open"]),
                high=float(b["high"]),
                low=float(b["low"]),
                close=float(b["close"]),
                volume=int(b["volume"]),
            )
            for b in reversed(bars)
        ]

        s2_pass, s2_fails = check_stage2(bar_list)
        s4_pass, s4_fails = check_stage4(bar_list)
        avg_dollar_volume_20 = _average_dollar_volume_lookback(bar_list, lookback=20)
        try:
            await _evaluate_early_sector_shadow_candidate(
                ticker=ticker,
                snap=snap,
                bars=bar_list,
                sector_heat_by_name=early_sector_heat_by_name,
                avg_dollar_volume_20=avg_dollar_volume_20,
                intraday_bar_cache=recovery_intraday_bar_cache,
                scan_summary=scan_summary,
            )
        except Exception as exc:
            logger.warning("Early sector shadow evaluation failed for %s: %s", ticker, exc)
        thesis_source = "minervini"
        bypass_minervini_gate = False
        macro_momentum_meta: dict[str, float | str] = {}
        macro_momentum_match = None
        dealer_tape_meta: dict[str, object] = {}
        dealer_tape_match = None
        flow_primary_result = evaluate_primary_flow_signal(
            uw_flow_rows_by_ticker.get(ticker),
            underlying_price=price,
            current_date=market_clock.now_et().date(),
            flow_min_premium=float(settings.uw.flow_min_premium),
            flow_strong_premium=float(settings.uw.flow_strong_premium),
            require_ask_side=bool(settings.uw.flow_require_ask_side),
            require_volume_gt_oi=bool(settings.uw.flow_require_volume_gt_oi),
            flow_max_dte_days=int(settings.uw.flow_max_dte_days),
            flow_fail_closed_on_missing=bool(settings.uw.flow_fail_closed_on_missing),
        )
        flow_override_used = "none"
        flow_reason_code = str(flow_primary_result.reason_code or "flow_not_present")
        flow_tide_bias_adjustment = 0.0
        flow_tide_reason = "market_tide_unavailable"
        flow_primary_rank_score = 0.0

        if settings.trade_mode == "options":
            # Options mode: require at least one Minervini stage to fire for a clear
            # directional thesis. When neither passes, the trend is ambiguous — skip.
            # (Previously fell through to an MA20 fallback which produced wrong direction
            # in correcting markets, e.g. QQQ/NVDA PUTs during a broad-market rally.)
            if not s2_pass and not s4_pass:
                if bool(settings.uw.enable_flow_primary_mode) and flow_primary_result.qualifies:
                    thesis_source = "uw_flow"
                    bypass_minervini_gate = True
                    flow_override_used = "minervini"
                    flow_reason_code = "flow_override_minervini"
                    scan_summary["uw_flow_primary_created_count"] = (
                        int(scan_summary.get("uw_flow_primary_created_count", 0) or 0) + 1
                    )
                    scan_summary["uw_flow_override_minervini_count"] = (
                        int(scan_summary.get("uw_flow_override_minervini_count", 0) or 0) + 1
                    )
                    logger.info(
                        "  %s: UW flow primary thesis created — premium=$%.0f direction=%s "
                        "confidence=%.2f reason=%s",
                        ticker,
                        flow_primary_result.premium,
                        flow_primary_result.direction or "unknown",
                        flow_primary_result.confidence,
                        flow_reason_code,
                    )
                else:
                    dealer_tape_match = await _evaluate_dealer_tape_flow_thesis(
                        ticker=ticker,
                        bars=bar_list,
                        snap=snap,
                        now_et=market_clock.now_et(),
                        avg_dollar_volume_20=avg_dollar_volume_20,
                        intraday_bar_cache=recovery_intraday_bar_cache,
                        gamma_cache=dealer_tape_gamma_cache,
                        flow_rows=uw_flow_rows_by_ticker.get(ticker),
                    )
                    if dealer_tape_match is not None and bool(dealer_tape_match.get("matched")):
                        if int(scan_summary.get("dealer_tape_flow_passed_count", 0) or 0) >= int(
                            settings.dealer_tape_flow.max_candidates_per_cycle
                        ):
                            logger.info(
                                "  %s: dealer tape matched but cycle cap %s reached — skipping",
                                ticker,
                                settings.dealer_tape_flow.max_candidates_per_cycle,
                            )
                            continue
                        thesis_source = "dealer_tape_flow"
                        bypass_minervini_gate = True
                        dealer_tape_meta = dict(dealer_tape_match)
                        scan_summary["dealer_tape_flow_passed_count"] = (
                            int(scan_summary.get("dealer_tape_flow_passed_count", 0) or 0) + 1
                        )
                        if dealer_tape_match.get("setup_type") == "breakdown_continuation":
                            scan_summary["dealer_tape_flow_breakdown_count"] = (
                                int(scan_summary.get("dealer_tape_flow_breakdown_count", 0) or 0)
                                + 1
                            )
                        elif dealer_tape_match.get("setup_type") == "capitulation_reversal":
                            scan_summary["dealer_tape_flow_reversal_count"] = (
                                int(scan_summary.get("dealer_tape_flow_reversal_count", 0) or 0) + 1
                            )
                        logger.info(
                            "  %s: dealer tape thesis accepted — %s | flow=%s conf=%.2f premium=$%.0f gamma=%s flip=%s wall=%s",
                            ticker,
                            str(dealer_tape_match.get("reason") or "dealer tape setup"),
                            str(dealer_tape_match.get("flow_primary_direction") or "none"),
                            float(dealer_tape_match.get("flow_primary_confidence", 0.0) or 0.0),
                            float(dealer_tape_match.get("flow_primary_premium", 0.0) or 0.0),
                            str(dealer_tape_match.get("dealer_gamma_regime") or "unknown"),
                            (
                                f"{float(dealer_tape_match.get('dealer_gamma_flip_level') or 0.0):.2f}"
                                if dealer_tape_match.get("dealer_gamma_flip_level") is not None
                                else "n/a"
                            ),
                            (
                                f"{float(dealer_tape_match.get('dealer_gamma_nearest_wall') or 0.0):.2f}"
                                if dealer_tape_match.get("dealer_gamma_nearest_wall") is not None
                                else "n/a"
                            ),
                        )
                    else:
                        if dealer_tape_match is not None:
                            scan_summary["dealer_tape_flow_rejected_count"] = (
                                int(scan_summary.get("dealer_tape_flow_rejected_count", 0) or 0) + 1
                            )
                            dealer_reject_reasons = scan_summary.get(
                                "dealer_tape_flow_reject_reasons", {}
                            )
                            if not isinstance(dealer_reject_reasons, dict):
                                dealer_reject_reasons = {}
                                scan_summary["dealer_tape_flow_reject_reasons"] = (
                                    dealer_reject_reasons
                                )
                            primary_reason = str(
                                dealer_tape_match.get("primary_reason") or "criteria_not_met"
                            )
                            dealer_reject_reasons[primary_reason] = (
                                int(dealer_reject_reasons.get(primary_reason, 0) or 0) + 1
                            )
                            logger.info(
                                "  %s: dealer tape rejected — %s",
                                ticker,
                                str(dealer_tape_match.get("reason") or "criteria not met"),
                            )
                        macro_momentum_match = _evaluate_macro_momentum_thesis(
                            ticker=ticker,
                            bars=bar_list,
                            snap=snap,
                            now_et=market_clock.now_et(),
                        )
                        if macro_momentum_match is not None and not bool(
                            macro_momentum_match.get("matched")
                        ):
                            macro_recovery_match = await _evaluate_macro_momentum_recovery_thesis(
                                ticker=ticker,
                                bars=bar_list,
                                snap=snap,
                                now_et=market_clock.now_et(),
                                intraday_bar_cache=recovery_intraday_bar_cache,
                            )
                            if macro_recovery_match is not None and bool(
                                macro_recovery_match.get("matched")
                            ):
                                macro_momentum_match = macro_recovery_match
                    if (
                        dealer_tape_match is None or not bool(dealer_tape_match.get("matched"))
                    ) and macro_momentum_match is None:
                        scan_summary["minervini_ambiguous_count"] = (
                            int(scan_summary.get("minervini_ambiguous_count", 0) or 0) + 1
                        )
                        if flow_primary_result.flow_detected and flow_reason_code in {
                            "flow_missing_data_blocked",
                            "flow_rejected_low_quality",
                            "flow_conflict_blocked",
                        }:
                            logger.info(
                                "  %s: UW flow did not qualify — %s",
                                ticker,
                                flow_reason_code,
                            )
                        logger.info(
                            f"  {ticker}: Minervini ambiguous — neither S2 nor S4 met "
                            f"(S2: {s2_fails[:2]}, S4: {s4_fails[:2]}) — skipping"
                        )
                        continue
                    if (
                        dealer_tape_match is None or not bool(dealer_tape_match.get("matched"))
                    ) and not bool(macro_momentum_match.get("matched")):
                        scan_summary["minervini_ambiguous_count"] = (
                            int(scan_summary.get("minervini_ambiguous_count", 0) or 0) + 1
                        )
                        scan_summary["macro_momentum_rejected_count"] = (
                            int(scan_summary.get("macro_momentum_rejected_count", 0) or 0) + 1
                        )
                        macro_reject_reasons = scan_summary.get("macro_momentum_reject_reasons", {})
                        if not isinstance(macro_reject_reasons, dict):
                            macro_reject_reasons = {}
                            scan_summary["macro_momentum_reject_reasons"] = macro_reject_reasons
                        primary_reason = str(
                            macro_momentum_match.get("primary_reason") or "criteria_not_met"
                        )
                        macro_reject_reasons[primary_reason] = (
                            int(macro_reject_reasons.get(primary_reason, 0) or 0) + 1
                        )
                        if flow_primary_result.flow_detected and flow_reason_code in {
                            "flow_missing_data_blocked",
                            "flow_rejected_low_quality",
                            "flow_conflict_blocked",
                        }:
                            logger.info(
                                "  %s: UW flow did not qualify — %s",
                                ticker,
                                flow_reason_code,
                            )
                        logger.info(
                            f"  {ticker}: Minervini ambiguous — neither S2 nor S4 met "
                            f"(S2: {s2_fails[:2]}, S4: {s4_fails[:2]}) — skipping"
                        )
                        logger.info(
                            "  %s: macro momentum rejected — %s",
                            ticker,
                            str(macro_momentum_match.get("reason") or "criteria not met"),
                        )
                        continue
                    if dealer_tape_match is None or not bool(dealer_tape_match.get("matched")):
                        if int(scan_summary.get("macro_momentum_passed_count", 0) or 0) >= int(
                            settings.macro_momentum.max_candidates_per_cycle
                        ):
                            logger.info(
                                "  %s: macro momentum matched but cycle cap %s reached — skipping",
                                ticker,
                                settings.macro_momentum.max_candidates_per_cycle,
                            )
                            continue
                        thesis_source = "macro_momentum"
                        bypass_minervini_gate = True
                        macro_momentum_meta = {
                            "intraday_chg": float(macro_momentum_match["intraday_chg"]),
                            "volume_ratio": float(macro_momentum_match["volume_ratio"]),
                            "price_vs_sma20_pct": float(macro_momentum_match["price_vs_sma20_pct"]),
                            "expected_volume_now": float(
                                macro_momentum_match["expected_volume_now"]
                            ),
                            "volume_curve_fraction": float(
                                macro_momentum_match["volume_curve_fraction"]
                            ),
                        }
                        scan_summary["macro_momentum_passed_count"] = (
                            int(scan_summary.get("macro_momentum_passed_count", 0) or 0) + 1
                        )
                        logger.info(
                            "  %s: macro momentum thesis accepted — %s",
                            ticker,
                            macro_momentum_match["reason"],
                        )
        else:
            if not s2_pass and not s4_pass:
                scan_summary["minervini_ambiguous_count"] = (
                    int(scan_summary.get("minervini_ambiguous_count", 0) or 0) + 1
                )
                logger.info(f"  {ticker}: Minervini fail — S2: {s2_fails[:2]}, S4: {s4_fails[:2]}")
                continue

        if thesis_source == "minervini":
            scan_summary["minervini_passed"] = int(scan_summary.get("minervini_passed", 0) or 0) + 1

        try:
            features = compute_technical_features(bar_list)
        except Exception as e:
            logger.warning(f"Feature computation failed for {ticker}: {e}")
            features = {}

        # Compute confirming indicators independently of the full ML feature pipeline.
        # compute_confirming_indicators needs only 35 bars (vs 200 for the full pipeline).
        # For bars < 35, fall back to Alpaca's indicator API so data gaps never block trades.
        _CONFIRMING_KEYS = ("rsi_14", "macd_histogram", "adx_14", "volume_surge")
        if all(k in features for k in _CONFIRMING_KEYS):
            # All four confirming keys present in the full feature dict — use them directly.
            confirming_features: dict[str, float] = {k: features[k] for k in _CONFIRMING_KEYS}
        elif len(bar_list) >= 35:
            try:
                confirming_features = compute_confirming_indicators(bar_list)
            except Exception as e:
                logger.warning("Confirming indicator compute failed for %s: %s", ticker, e)
                confirming_features = {}
        else:
            # Fewer than 35 bars — use Alpaca's indicator API as a last resort.
            try:
                from data.alpaca_connector import alpaca as _alpaca_conn

                confirming_features = await _alpaca_conn.get_indicators(ticker)
                if confirming_features:
                    logger.info(
                        "  %s: confirming indicators sourced from Alpaca API "
                        "(only %d bars in DB)",
                        ticker,
                        len(bar_list),
                    )
            except Exception as e:
                logger.warning(
                    "  %s: Alpaca indicator fallback failed (%s) — confirming_features={}",
                    ticker,
                    e,
                )
                confirming_features = {}

        if settings.trade_mode == "options":
            features["vix"] = _resolve_live_vix_value(
                features=features,
                direction_decision=_direction_decision,
                default=20.0,
            )

        thesis_direction = Direction.LONG if s2_pass else Direction.SHORT
        if settings.trade_mode == "options":
            direction = Direction.LONG
            # Reversal mode: override Minervini direction with market-level counter-trend
            # signal when DirectionEngine detected a high-confidence bounce or fade.
            if _direction_decision is not None and _direction_decision.is_reversal:
                _reversal_opt_type = (
                    OptionType.CALL
                    if _direction_decision.bias == MarketBias.BULLISH
                    else OptionType.PUT
                )
                # Structural alignment gate (Minervini-thesis tickers only).
                # A CALL bounce requires S2 (bullish structure); a PUT fade requires S4.
                # Bypass-path tickers (uw_flow, dealer_tape, macro_momentum) are exempt —
                # they have an independent directional signal that supersedes Minervini.
                if thesis_source == "minervini":
                    _struct_ok = (
                        _reversal_opt_type == OptionType.CALL and s2_pass and not s4_pass
                    ) or (_reversal_opt_type == OptionType.PUT and s4_pass and not s2_pass)
                    if not _struct_ok:
                        _reversal_stage = "S2" if s2_pass else ("S4" if s4_pass else "none")
                        _reversal_dir = (
                            "CALL bounce" if _reversal_opt_type == OptionType.CALL else "PUT fade"
                        )
                        logger.info(
                            "  %s: reversal %s skipped — per-stock structure (%s) contradicts macro thesis",
                            ticker,
                            _reversal_dir,
                            _reversal_stage,
                        )
                        scan_summary["reversal_structural_block_count"] = (
                            int(scan_summary.get("reversal_structural_block_count", 0) or 0) + 1
                        )
                        continue
                option_type = _reversal_opt_type
                _is_reversal_trade = True
            elif thesis_source == "macro_momentum" and macro_momentum_match is not None:
                option_type = macro_momentum_match["option_type"]
                thesis_direction = macro_momentum_match["thesis_direction"]
                _is_reversal_trade = False
            elif thesis_source == "dealer_tape_flow" and dealer_tape_match is not None:
                option_type = dealer_tape_match["option_type"]
                thesis_direction = dealer_tape_match["thesis_direction"]
                _is_reversal_trade = False
            elif thesis_source == "uw_flow" and flow_primary_result.option_type is not None:
                option_type = flow_primary_result.option_type
                thesis_direction = (
                    Direction.LONG if option_type == OptionType.CALL else Direction.SHORT
                )
                _is_reversal_trade = False
            elif s2_pass:
                # Direction is derived purely from Minervini: S2 → CALL, S4 → PUT.
                # Both-fail tickers are already skipped above so we always have at least one.
                option_type = OptionType.CALL
                _is_reversal_trade = False
            else:
                option_type = OptionType.PUT
                _is_reversal_trade = False
        else:
            direction = thesis_direction
            option_type = OptionType.CALL if s2_pass else OptionType.PUT
            _is_reversal_trade = False

        if (
            settings.trade_mode == "options"
            and flow_primary_result.qualifies
            and flow_primary_result.option_type == option_type
        ):
            flow_tide_bias_adjustment, flow_tide_reason = classify_market_tide_bias(
                uw_market_tide_rows,
                option_type=option_type,
            )
            flow_primary_rank_score = _resolve_flow_primary_rank_score(
                confidence=flow_primary_result.confidence,
                tide_bias_adjustment=flow_tide_bias_adjustment,
            )
        elif flow_primary_result.qualifies and flow_primary_result.option_type != option_type:
            flow_reason_code = "flow_conflict_with_thesis"

        if (
            settings.trade_mode == "options"
            and thesis_source == "uw_flow"
            and option_type == OptionType.CALL
        ):
            rsi_14 = float(features.get("rsi_14", 0.0) or 0.0)
            stoch_k = float(
                features.get("stoch_k")
                or features.get("stochastic_k")
                or features.get("stoch_k_14")
                or 0.0
            )
            if rsi_14 >= 70.0 or stoch_k >= 85.0:
                flow_reason_code = "flow_restricted_blocked_overbought_breakout_long"
                logger.info(
                    "  %s: UW flow blocked — overbought long (rsi=%.1f stoch=%.1f)",
                    ticker,
                    rsi_14,
                    stoch_k,
                )
                _record_hard_block(
                    scan_summary,
                    stage="whale_flow_primary",
                    reason="overbought breakout long remains blocked",
                    reason_code=flow_reason_code,
                )
                continue

        # ---- Higher-timeframe SMA-50 bias check (options mode, non-reversal) ----
        # Stage 2 (CALL): price should trade above SMA-50 for trend alignment.
        # Stage 4 (PUT): price should trade below SMA-50.
        # Misalignment → 20% size penalty stored in fingerprint; not a hard block.
        # Reversal trades bypass — they are counter-trend by design.
        _htf_bias_aligned = True
        _sma50: float | None = None
        _price_vs_sma50_pct = 0.0
        if settings.trade_mode == "options" and not _is_reversal_trade:
            _sig_closes_htf = [b.close for b in bar_list]
            if len(_sig_closes_htf) >= _HTF_SMA_PERIOD:
                _sma50 = sum(_sig_closes_htf[-_HTF_SMA_PERIOD:]) / _HTF_SMA_PERIOD
                _cur_price = float(snap.get("last") or _sig_closes_htf[-1])
                _price_vs_sma50_pct = ((_cur_price / _sma50) - 1.0) if _sma50 > 0 else 0.0
                if option_type == OptionType.PUT:
                    _htf_bias_aligned = _cur_price < _sma50
                else:
                    _htf_bias_aligned = _cur_price > _sma50
                if not _htf_bias_aligned:
                    logger.debug(
                        "  %s: HTF bias misaligned (price=%.2f vs SMA50=%.2f, %s) — size penalty",
                        ticker,
                        _cur_price,
                        _sma50,
                        "PUT needs price<SMA50"
                        if option_type == OptionType.PUT
                        else "CALL needs price>SMA50",
                    )

        # ---- Freshness gate (options mode) ----
        # Always compute for telemetry. Gate blocks entry only for non-reversal trades.
        # Reversal entries are deliberately counter-trend and bypass the block.
        _fresh_meta: dict = {}
        if settings.trade_mode == "options":
            orb_now_et = market_clock.now_et()
            near_miss_options_policy = _resolve_active_options_policy()
            liquid_adv_threshold = float(
                getattr(near_miss_options_policy, "min_underlying_adv20", 0.0) or 0.0
            )
            recovery_probe_active = False
            freshness_snap = snap
            orb_trigger = None
            orb_bypass_freshness = False
            if (
                settings.intraday_trigger.orb_enabled
                and not _is_reversal_trade
                and (s2_pass or s4_pass)
                and market_clock.is_market_open(orb_now_et)
            ):
                scan_summary["orb_trigger_evaluated_count"] = (
                    int(scan_summary.get("orb_trigger_evaluated_count", 0) or 0) + 1
                )
                try:
                    bars_5m = await _load_regular_session_intraday_bars(
                        ticker=ticker,
                        now_et=orb_now_et,
                        cache=recovery_intraday_bar_cache,
                        lookback_days=1,
                    )
                    orb_trigger = await detect_orb_trigger(
                        ticker=ticker,
                        bars_5m=bars_5m,
                        stage2=s2_pass,
                        stage4=s4_pass,
                        now_et=orb_now_et,
                        opening_range_bars=settings.intraday_trigger.orb_bars,
                        volume_multiple=settings.intraday_trigger.orb_volume_multiple,
                        latest_entry_minute=settings.intraday_trigger.orb_latest_entry_min,
                    )
                except Exception as exc:
                    logger.warning("ORB trigger evaluation failed for %s: %s", ticker, exc)

                orb_reject_reasons = scan_summary.get("orb_trigger_reject_reasons", {})
                if not isinstance(orb_reject_reasons, dict):
                    orb_reject_reasons = {}
                    scan_summary["orb_trigger_reject_reasons"] = orb_reject_reasons

                if orb_trigger is not None and orb_trigger.triggered:
                    trigger_direction = "bullish" if orb_trigger.direction == "long" else "bearish"
                    flow_aligned = (
                        flow_primary_result.qualifies
                        and flow_primary_result.direction == trigger_direction
                    )
                    if (not settings.intraday_trigger.require_flow_confirmation) or flow_aligned:
                        prior_level = (
                            orb_trigger.orb_high
                            if orb_trigger.direction == "long"
                            else orb_trigger.orb_low
                        )
                        intraday_chg = (
                            ((float(snap.get("last") or 0.0) / bar_list[-1].close) - 1.0)
                            if float(snap.get("last") or 0.0) > 0 and bar_list[-1].close > 0
                            else 0.0
                        )
                        break_distance_pct = 0.0
                        if prior_level > 0:
                            if orb_trigger.direction == "long":
                                break_distance_pct = (
                                    orb_trigger.trigger_bar_close - prior_level
                                ) / prior_level
                            else:
                                break_distance_pct = (
                                    prior_level - orb_trigger.trigger_bar_close
                                ) / prior_level
                        orb_bypass_freshness = True
                        _fresh = True
                        _fresh_reason = orb_trigger.reason
                        _fresh_meta = {
                            "entry_lane": "orb_trigger",
                            "setup_type": "orb_breakout",
                            "prior_level": prior_level,
                            "bars_since_event": 0,
                            "intraday_chg": intraday_chg,
                            "volume_ratio": orb_trigger.volume_ratio,
                            "avg_vol_20": 0.0,
                            "expected_volume_now": 0.0,
                            "volume_curve_fraction": 0.0,
                            "break_distance_pct": break_distance_pct,
                            "live_break_distance_pct": break_distance_pct,
                            "first_bar_exception_used": False,
                            "call_first_bar_relaxed_exception_used": False,
                            "call_continuation_exception_used": False,
                            "call_continuation_rv_bypass_used": False,
                            "put_continuation_exception_used": False,
                            "put_grinding_continuation_exception_used": False,
                            "is_index_etf": ticker in INDEX_ETF_TICKERS,
                            "is_mega_cap": ticker in MEGA_CAP_TICKERS,
                            "mega_cap_same_bar_override_used": False,
                            "macro_momentum_continuation_exception_used": False,
                            "high_vol_chop_window_widened": False,
                            "orb_high": orb_trigger.orb_high,
                            "orb_low": orb_trigger.orb_low,
                            "orb_trigger_close": orb_trigger.trigger_bar_close,
                            "orb_trigger_volume": orb_trigger.trigger_bar_volume,
                            "orb_trigger_volume_avg": orb_trigger.orb_volume_avg,
                            "orb_trigger_reason": orb_trigger.reason,
                            "orb_trigger_reason_code": orb_trigger.reason_code,
                            "orb_trigger_time_et": orb_trigger.trigger_time_et,
                            "orb_flow_aligned": flow_aligned,
                            "orb_bypassed_freshness_gate": True,
                        }
                        scan_summary["orb_trigger_passed_count"] = (
                            int(scan_summary.get("orb_trigger_passed_count", 0) or 0) + 1
                        )
                        logger.info(
                            "  %s: ORB trigger bypass — %s (direction=%s, volume_ratio=%.2fx)",
                            ticker,
                            orb_trigger.reason,
                            orb_trigger.direction,
                            orb_trigger.volume_ratio,
                        )
                    else:
                        scan_summary["orb_trigger_rejected_count"] = (
                            int(scan_summary.get("orb_trigger_rejected_count", 0) or 0) + 1
                        )
                        orb_reject_reasons["orb_flow_unaligned"] = (
                            int(orb_reject_reasons.get("orb_flow_unaligned", 0) or 0) + 1
                        )
                elif orb_trigger is not None:
                    scan_summary["orb_trigger_rejected_count"] = (
                        int(scan_summary.get("orb_trigger_rejected_count", 0) or 0) + 1
                    )
                    reject_reason_code = str(orb_trigger.reason_code or "orb_not_triggered")
                    orb_reject_reasons[reject_reason_code] = (
                        int(orb_reject_reasons.get(reject_reason_code, 0) or 0) + 1
                    )

            if orb_bypass_freshness:
                pass
            elif thesis_source == "dealer_tape_flow":
                _fresh = True
                _fresh_reason = str(
                    dealer_tape_meta.get("reason") or "dealer tape event freshness confirmed"
                )
                _fresh_meta = {
                    "entry_lane": str(dealer_tape_meta.get("setup_type") or "dealer_tape_flow"),
                    "setup_type": str(dealer_tape_meta.get("setup_type") or ""),
                    "bars_since_event": 0,
                    "intraday_chg": float(dealer_tape_meta.get("intraday_chg", 0.0) or 0.0),
                    "volume_ratio": float(dealer_tape_meta.get("volume_ratio", 0.0) or 0.0),
                    "prior_level": dealer_tape_meta.get("prior_day_level"),
                    "prior_close_level": dealer_tape_meta.get("prior_close_level"),
                    "session_vwap": dealer_tape_meta.get("session_vwap"),
                    "session_vwap_source": dealer_tape_meta.get("session_vwap_source", ""),
                    "dealer_tape_freshness_bypassed": True,
                    "dealer_tape_setup_type": dealer_tape_meta.get("setup_type", ""),
                }
                logger.info(
                    "  %s: dealer tape freshness bypass — event=%s",
                    ticker,
                    str(dealer_tape_meta.get("setup_type") or "dealer_tape_flow"),
                )
            elif (
                thesis_source == "macro_momentum"
                and macro_momentum_match is not None
                and str(macro_momentum_match.get("setup_type") or "") == "recovery_breakout"
            ):
                recovery_breakout_meta = dict(
                    macro_momentum_match.get("recovery_breakout_meta") or {}
                )
                _fresh = True
                _fresh_reason = str(
                    macro_momentum_match.get("reason")
                    or "macro momentum recovery breakout freshness confirmed"
                )
                _fresh_meta = {
                    "entry_lane": "recovery_breakout",
                    "setup_type": "recovery_breakout",
                    "bars_since_event": 0,
                    "intraday_chg": float(macro_momentum_match.get("intraday_chg", 0.0) or 0.0),
                    "volume_ratio": float(macro_momentum_match.get("volume_ratio", 0.0) or 0.0),
                    "expected_volume_now": float(
                        macro_momentum_match.get("expected_volume_now", 0.0) or 0.0
                    ),
                    "volume_curve_fraction": float(
                        macro_momentum_match.get("volume_curve_fraction", 0.0) or 0.0
                    ),
                    "prior_level": recovery_breakout_meta.get("recovery_breakout_prior_day_level"),
                    "session_vwap": recovery_breakout_meta.get("recovery_breakout_vwap"),
                    "macro_momentum_recovery_freshness_bypassed": True,
                    **recovery_breakout_meta,
                }
                logger.info(
                    "  %s: macro momentum recovery freshness bypass — event=%s",
                    ticker,
                    str(
                        recovery_breakout_meta.get("recovery_breakout_reason")
                        or "recovery_breakout"
                    ),
                )
            else:
                if not _is_reversal_trade:
                    freshness_snap = await _apply_freshness_live_data_overrides(
                        ticker,
                        snap,
                        now_et=market_clock.now_et(),
                        cache=freshness_live_data_cache,
                        scan_summary=scan_summary,
                    )
                _fresh, _fresh_reason, _fresh_meta = _passes_freshness_gate(
                    ticker,
                    option_type,
                    bar_list,
                    freshness_snap,
                    now_et=market_clock.now_et(),
                    market_regime=regime_classifier.current_regime,
                    session_regime_label=recovery_session_regime.label,
                    near_miss_context={
                        "thesis_source": thesis_source,
                        "defer_near_miss_persistence": True,
                        "flow_primary_detected": bool(
                            flow_primary_result.qualifies
                            and flow_primary_result.option_type == option_type
                        ),
                        "flow_primary_direction": str(flow_primary_result.direction or ""),
                        "flow_primary_confidence": float(flow_primary_result.confidence or 0.0),
                        "flow_primary_reason_code": flow_reason_code,
                        "avg_dollar_volume_20": float(avg_dollar_volume_20 or 0.0),
                        "liquid_adv_threshold": liquid_adv_threshold,
                        "liquid_underlying": bool(
                            near_miss_options_policy is not None
                            and avg_dollar_volume_20 >= liquid_adv_threshold
                        ),
                        "macro_momentum_intraday_chg": float(
                            macro_momentum_meta.get("intraday_chg", 0.0) or 0.0
                        ),
                        "macro_momentum_volume_ratio": float(
                            macro_momentum_meta.get("volume_ratio", 0.0) or 0.0
                        ),
                        "macro_momentum_price_vs_sma20_pct": float(
                            macro_momentum_meta.get("price_vs_sma20_pct", 0.0) or 0.0
                        ),
                        "macro_momentum_setup_type": (
                            str(macro_momentum_match.get("setup_type") or "")
                            if macro_momentum_match is not None
                            else ""
                        ),
                    },
                )
                if freshness_snap is not snap:
                    _fresh_meta["live_volume_source"] = settings.freshness_gate.live_volume_source
                    _fresh_meta["live_data_source"] = str(freshness_snap.get("source") or "")
            if not _is_reversal_trade and thesis_source != "dealer_tape_flow":
                if not _fresh:
                    if str(_fresh_reason).startswith(
                        ("late_after_breakout", "late_after_breakdown")
                    ):
                        scan_summary["core_intraday_structure_override_evaluated_count"] = (
                            int(
                                scan_summary.get(
                                    "core_intraday_structure_override_evaluated_count",
                                    0,
                                )
                                or 0
                            )
                            + 1
                        )
                        (
                            core_structure_ok,
                            core_structure_reason,
                            core_structure_meta,
                        ) = await _evaluate_core_intraday_structure_override(
                            ticker=ticker,
                            option_type=option_type,
                            bars=bar_list,
                            snap=freshness_snap,
                            now_et=market_clock.now_et(),
                            cache=recovery_intraday_bar_cache,
                        )
                        if core_structure_ok:
                            _fresh = True
                            _fresh_reason = core_structure_reason
                            _fresh_meta.update(core_structure_meta)
                            scan_summary["core_intraday_structure_override_count"] = (
                                int(
                                    scan_summary.get("core_intraday_structure_override_count", 0)
                                    or 0
                                )
                                + 1
                            )
                            _log_freshness_event(
                                ticker=ticker,
                                option_type=option_type,
                                event="core intraday structure override passed",
                                reason=core_structure_reason,
                                meta=_fresh_meta,
                            )
                        else:
                            scan_summary["core_intraday_structure_override_reject_count"] = (
                                int(
                                    scan_summary.get(
                                        "core_intraday_structure_override_reject_count",
                                        0,
                                    )
                                    or 0
                                )
                                + 1
                            )
                            if core_structure_meta:
                                _fresh_meta.update(core_structure_meta)
                            _log_freshness_event(
                                ticker=ticker,
                                option_type=option_type,
                                event="core intraday structure override failed",
                                reason=core_structure_reason,
                                meta=_fresh_meta,
                            )
                    if _fresh:
                        logger.debug("  %s: freshness gate passed — %s", ticker, _fresh_reason)
                        continue_flow_override = False
                    else:
                        continue_flow_override = True
                else:
                    continue_flow_override = False
                if continue_flow_override:
                    can_use_flow_freshness_override = False
                    flow_freshness_reason_code = ""
                    uw_flow_primary_mode_enabled = _should_use_uw_flow_primary_mode()
                    uw_flow_override_enabled = bool(settings.uw.enable_flow_override)
                    uw_recovery_probe_override_enabled = bool(
                        settings.uw.enable_recovery_probe_override
                    )
                    intraday_confirmation_ok = _has_intraday_confirmation_for_flow(
                        option_type=option_type,
                        freshness_meta=_fresh_meta,
                    )
                    recovery_breakout_reason = ""
                    if (
                        option_type == OptionType.CALL
                        and bool(settings.uw.enable_recovery_probe_override)
                        and flow_override_used == "minervini"
                        and flow_primary_result.direction == "bullish"
                        and flow_primary_result.strong_premium
                        and flow_primary_result.confidence
                        >= settings.uw.recovery_probe_min_confidence
                    ):
                        (
                            recovery_breakout_ok,
                            recovery_breakout_reason,
                            recovery_breakout_meta,
                        ) = await _evaluate_intraday_recovery_breakout(
                            ticker=ticker,
                            option_type=option_type,
                            bars=bar_list,
                            snap=freshness_snap,
                            now_et=market_clock.now_et(),
                            cache=recovery_intraday_bar_cache,
                        )
                        _fresh_meta.update(recovery_breakout_meta)
                        if recovery_breakout_ok:
                            _fresh_meta["recovery_breakout_confirmed"] = True
                    recovery_probe_intraday_ok = intraday_confirmation_ok or bool(
                        _fresh_meta.get("recovery_breakout_confirmed")
                    )
                    allows_bullish_stacked_override = (
                        flow_override_used == "minervini"
                        and option_type == OptionType.CALL
                        and flow_primary_result.direction == "bullish"
                        and flow_primary_result.strong_premium
                        and flow_primary_result.confidence
                        >= settings.uw.recovery_probe_min_confidence
                        and recovery_probe_intraday_ok
                    )
                    allows_stacked_recovery_override = (
                        uw_recovery_probe_override_enabled
                        and recovery_regime_active
                        and allows_bullish_stacked_override
                        and _has_recovery_probe_continuation(
                            option_type=option_type,
                            freshness_meta=_fresh_meta,
                        )
                    )
                    if flow_primary_result.qualifies and (
                        uw_flow_override_enabled or uw_recovery_probe_override_enabled
                    ):
                        if not flow_primary_result.strong_premium:
                            flow_freshness_reason_code = "flow_override_insufficient_premium"
                        elif not recovery_probe_intraday_ok:
                            flow_freshness_reason_code = (
                                "flow_override_missing_intraday_confirmation"
                            )
                        elif (
                            flow_override_used == "minervini"
                            and uw_recovery_probe_override_enabled
                            and not allows_bullish_stacked_override
                        ):
                            if (
                                option_type != OptionType.CALL
                                or flow_primary_result.direction != "bullish"
                            ):
                                flow_freshness_reason_code = "flow_override_recovery_long_only"
                            elif (
                                flow_primary_result.confidence
                                < settings.uw.recovery_probe_min_confidence
                            ):
                                flow_freshness_reason_code = (
                                    "flow_override_recovery_confidence_too_low"
                                )
                        elif flow_override_used == "minervini":
                            if allows_stacked_recovery_override:
                                can_use_flow_freshness_override = True
                                recovery_probe_active = True
                            elif uw_recovery_probe_override_enabled:
                                if not recovery_regime_active:
                                    flow_freshness_reason_code = (
                                        "flow_override_recovery_regime_required"
                                    )
                                elif not _has_recovery_probe_continuation(
                                    option_type=option_type,
                                    freshness_meta=_fresh_meta,
                                ):
                                    flow_freshness_reason_code = (
                                        "flow_override_recovery_weak_bounce"
                                    )
                                    if recovery_breakout_reason:
                                        _fresh_meta["recovery_breakout_reason"] = (
                                            recovery_breakout_reason
                                        )
                        elif uw_flow_override_enabled:
                            can_use_flow_freshness_override = True
                        elif flow_override_used != "none":
                            flow_freshness_reason_code = "flow_override_multiple_required_blocked"
                    elif not uw_flow_primary_mode_enabled:
                        flow_freshness_reason_code = "uw_flow_primary_mode_disabled"
                    elif not flow_primary_result.qualifies:
                        flow_freshness_reason_code = "flow_primary_not_qualified"
                    else:
                        flow_freshness_reason_code = "flow_override_disabled"

                    if can_use_flow_freshness_override:
                        if recovery_probe_active:
                            flow_override_used = "minervini+freshness"
                            flow_reason_code = "flow_override_stacked_recovery"
                        else:
                            flow_override_used = "freshness"
                            flow_reason_code = "flow_override_freshness"
                        scan_summary["uw_flow_override_freshness_count"] = (
                            int(scan_summary.get("uw_flow_override_freshness_count", 0) or 0) + 1
                        )
                        if recovery_probe_active:
                            scan_summary["uw_stacked_override_used_count"] = (
                                int(scan_summary.get("uw_stacked_override_used_count", 0) or 0) + 1
                            )
                            scan_summary["bullish_recovery_freshness_exception_used_count"] = (
                                int(
                                    scan_summary.get(
                                        "bullish_recovery_freshness_exception_used_count", 0
                                    )
                                    or 0
                                )
                                + 1
                            )
                            scan_summary["recovery_advanced_count"] = (
                                int(scan_summary.get("recovery_advanced_count", 0) or 0) + 1
                            )
                            scan_summary["uw_flow_override_stacked_recovery_count"] = (
                                int(
                                    scan_summary.get("uw_flow_override_stacked_recovery_count", 0)
                                    or 0
                                )
                                + 1
                            )
                        logger.info(
                            "  %s: UW flow %s override — premium=$%.0f confidence=%.2f%s",
                            ticker,
                            "stacked recovery" if recovery_probe_active else "freshness",
                            flow_primary_result.premium,
                            flow_primary_result.confidence,
                            (
                                f" trigger={_fresh_meta.get('recovery_breakout_reason')}"
                                if recovery_probe_active
                                and _fresh_meta.get("recovery_breakout_reason")
                                else ""
                            ),
                        )
                        _fresh_meta["flow_override_used"] = flow_override_used
                        if recovery_probe_active:
                            _fresh_meta["recovery_probe_active"] = True
                            _fresh_meta["recovery_probe_size_multiplier"] = float(
                                settings.uw.recovery_probe_size_multiplier
                            )
                    else:
                        if flow_freshness_reason_code:
                            flow_reason_code = flow_freshness_reason_code
                            logger.info(
                                "  %s: UW flow override not used — %s%s",
                                ticker,
                                flow_reason_code,
                                (
                                    f" ({recovery_breakout_reason})"
                                    if recovery_breakout_reason
                                    else ""
                                ),
                            )
                        # --- Intraday crash flip ---
                        # A Stage 2 (CALL) stock that drops >= crash threshold intraday
                        # has a live catalyst that overrides its structural bull thesis.
                        # Re-evaluate for PUT momentum before discarding the ticker.
                        _crash_intraday = float(_fresh_meta.get("intraday_chg", 0.0) or 0.0)
                        _crash_flip_attempted = False
                        if (
                            settings.freshness_gate.intraday_crash_flip_enabled
                            and thesis_source == "minervini"
                            and option_type == OptionType.CALL
                            and _crash_intraday
                            <= -settings.freshness_gate.intraday_crash_flip_min_pct
                        ):
                            _crash_flip_attempted = True
                            _flip_put_match = _evaluate_macro_momentum_thesis(
                                ticker=ticker,
                                bars=bar_list,
                                snap=snap,
                                now_et=market_clock.now_et(),
                                bypass_tickers_check=True,
                            )
                            if (
                                _flip_put_match is not None
                                and bool(_flip_put_match.get("matched"))
                                and _flip_put_match.get("option_type") == OptionType.PUT
                            ):
                                thesis_source = "macro_momentum"
                                bypass_minervini_gate = True
                                option_type = OptionType.PUT
                                thesis_direction = Direction.SHORT
                                _is_reversal_trade = False
                                macro_momentum_match = _flip_put_match
                                macro_momentum_meta = {
                                    "intraday_chg": float(_flip_put_match["intraday_chg"]),
                                    "volume_ratio": float(_flip_put_match["volume_ratio"]),
                                    "price_vs_sma20_pct": float(
                                        _flip_put_match["price_vs_sma20_pct"]
                                    ),
                                    "expected_volume_now": float(
                                        _flip_put_match.get("expected_volume_now", 0.0)
                                    ),
                                    "volume_curve_fraction": float(
                                        _flip_put_match.get("volume_curve_fraction", 0.0)
                                    ),
                                }
                                _fresh = True
                                _fresh_reason = (
                                    f"intraday crash flip → PUT "
                                    f"(crash={_crash_intraday:.1%}, "
                                    f"rv={macro_momentum_meta['volume_ratio']:.2f}x)"
                                )
                                _fresh_meta["entry_lane"] = "intraday_crash_flip"
                                _fresh_meta["intraday_crash_flip_used"] = True
                                # Recompute HTF bias for PUT direction (price < SMA50)
                                if _sma50 is not None:
                                    _cur_price_flip = float(snap.get("last") or bar_list[-1].close)
                                    _htf_bias_aligned = _cur_price_flip < _sma50
                                scan_summary["intraday_crash_flip_count"] = (
                                    int(scan_summary.get("intraday_crash_flip_count", 0) or 0) + 1
                                )
                                logger.info(
                                    "  %s: intraday crash flip → PUT "
                                    "(Stage 2 CALL blocked, crash=%s, rv=%.2fx)",
                                    ticker,
                                    f"{_crash_intraday:.1%}",
                                    macro_momentum_meta["volume_ratio"],
                                )
                                # Fall through — do NOT continue; let ticker proceed as PUT

                        if not _fresh:
                            _block_reason_str = str(_fresh_reason)
                            if _crash_flip_attempted:
                                _block_reason_str += " (crash flip momentum unconfirmed)"
                            _persist_late_near_miss_with_diagnostics(
                                near_miss_payload=_fresh_meta.get("pending_near_miss"),
                                flow_primary_result=flow_primary_result,
                                intraday_confirmation_ok=intraday_confirmation_ok,
                                recovery_regime_active=recovery_regime_active,
                                flow_freshness_reason_code=flow_freshness_reason_code,
                                recovery_probe_min_confidence=(
                                    settings.uw.recovery_probe_min_confidence
                                ),
                                uw_flow_primary_mode_enabled=uw_flow_primary_mode_enabled,
                                uw_flow_override_enabled=uw_flow_override_enabled,
                                uw_recovery_probe_override_enabled=(
                                    uw_recovery_probe_override_enabled
                                ),
                            )
                            _log_freshness_event(
                                ticker=ticker,
                                option_type=option_type,
                                event="freshness_gate_blocked",
                                reason=_block_reason_str,
                                meta=_fresh_meta,
                            )
                            _record_freshness_block(scan_summary, _block_reason_str)
                            _record_hard_block(
                                scan_summary,
                                stage="freshness_gate",
                                reason=_block_reason_str,
                                reason_code=flow_reason_code if flow_freshness_reason_code else "",
                            )
                            continue
                _fresh_meta.pop("pending_near_miss", None)
                logger.debug("  %s: freshness gate passed — %s", ticker, _fresh_reason)

        qualified.append(
            {
                "snap": snap,
                "bars": bar_list,
                "features": features,
                "confirming_features": confirming_features,
                "direction": direction,
                "thesis_direction": thesis_direction,
                "option_type": option_type,
                "stage2": s2_pass,
                "stage4": s4_pass,
                "instrument_id": inst_id,
                "gics_sector": inst_row["gics_sector"] or "",
                "beta_to_spy": float(inst_row["beta_to_spy"] or 1.0),
                "snapshot_volume": int(snap.get("volume", 0) or 0),
                "snapshot_price": float(snap.get("last", 0.0) or 0.0),
                "snapshot_bid": float(snap.get("bid") or 0.0),
                "snapshot_ask": float(snap.get("ask") or 0.0),
                "avg_dollar_volume_20": avg_dollar_volume_20,
                "thesis_source": thesis_source,
                "bypass_minervini_gate": bypass_minervini_gate,
                "is_reversal_trade": _is_reversal_trade,
                "freshness_meta": _fresh_meta,
                "htf_bias_aligned": _htf_bias_aligned,
                "sma_50": _sma50,
                "price_vs_sma50_pct": _price_vs_sma50_pct,
                "macro_momentum_intraday_chg": macro_momentum_meta.get("intraday_chg", 0.0),
                "macro_momentum_volume_ratio": macro_momentum_meta.get("volume_ratio", 0.0),
                "macro_momentum_price_vs_sma20_pct": macro_momentum_meta.get(
                    "price_vs_sma20_pct", 0.0
                ),
                "dealer_tape_setup_type": dealer_tape_meta.get("setup_type", ""),
                "dealer_tape_reason": dealer_tape_meta.get("reason", ""),
                "dealer_tape_intraday_chg": float(dealer_tape_meta.get("intraday_chg", 0.0) or 0.0),
                "dealer_tape_volume_ratio": float(dealer_tape_meta.get("volume_ratio", 0.0) or 0.0),
                "dealer_tape_price_vs_sma20_pct": float(
                    dealer_tape_meta.get("price_vs_sma20_pct", 0.0) or 0.0
                ),
                "dealer_tape_prior_day_level": dealer_tape_meta.get("prior_day_level"),
                "dealer_tape_prior_close_level": dealer_tape_meta.get("prior_close_level"),
                "dealer_tape_session_vwap": dealer_tape_meta.get("session_vwap"),
                "dealer_tape_gamma_available": bool(
                    dealer_tape_meta.get("dealer_gamma_available", False)
                ),
                "dealer_tape_gamma_regime": dealer_tape_meta.get("dealer_gamma_regime", ""),
                "dealer_tape_flip_level": dealer_tape_meta.get("dealer_gamma_flip_level"),
                "dealer_tape_gex_sign": dealer_tape_meta.get("dealer_gamma_gex_sign", ""),
                "dealer_tape_nearest_wall": dealer_tape_meta.get("dealer_gamma_nearest_wall"),
                "dealer_tape_gamma_confidence": float(
                    dealer_tape_meta.get("dealer_gamma_confidence", 0.0) or 0.0
                ),
                "thesis_size_multiplier": float(
                    dealer_tape_meta.get("thesis_size_multiplier", 1.0) or 1.0
                ),
                "flow_detected": flow_primary_result.flow_detected,
                "flow_qualified": flow_primary_result.qualifies,
                "flow_primary_confidence": flow_primary_result.confidence,
                "flow_primary_premium": flow_primary_result.premium,
                "flow_primary_direction": flow_primary_result.direction,
                "flow_primary_side": flow_primary_result.side,
                "flow_primary_override_used": flow_override_used,
                "flow_primary_reason_code": flow_reason_code,
                "recovery_probe_active": bool(_fresh_meta.get("recovery_probe_active", False)),
                "recovery_probe_size_multiplier": float(
                    _fresh_meta.get("recovery_probe_size_multiplier", 1.0) or 1.0
                ),
                "flow_tide_bias_adjustment": flow_tide_bias_adjustment,
                "flow_tide_reason": flow_tide_reason,
                "flow_primary_rank_score": flow_primary_rank_score,
            }
        )
        if bool(_fresh_meta.get("orb_bypassed_freshness_gate", False)):
            scan_summary["freshness_passed_orb_count"] = (
                int(scan_summary.get("freshness_passed_orb_count", 0) or 0) + 1
            )
        elif flow_override_used == "minervini+freshness":
            scan_summary["freshness_passed_stacked_recovery_count"] = (
                int(scan_summary.get("freshness_passed_stacked_recovery_count", 0) or 0) + 1
            )
        elif thesis_source == "dealer_tape_flow":
            scan_summary["freshness_passed_dealer_tape_count"] = (
                int(scan_summary.get("freshness_passed_dealer_tape_count", 0) or 0) + 1
            )
        elif (
            flow_override_used == "freshness"
            or bool(_fresh_meta.get("core_intraday_structure_override_used", False))
            or bool(_fresh_meta.get("call_continuation_exception_used", False))
            or bool(_fresh_meta.get("put_continuation_exception_used", False))
            or bool(_fresh_meta.get("put_grinding_continuation_exception_used", False))
        ):
            scan_summary["freshness_passed_override_count"] = (
                int(scan_summary.get("freshness_passed_override_count", 0) or 0) + 1
            )
        else:
            scan_summary["freshness_passed_clean_count"] = (
                int(scan_summary.get("freshness_passed_clean_count", 0) or 0) + 1
            )
        if bool(_fresh_meta.get("call_continuation_exception_used", False)):
            scan_summary["call_continuation_exception_passed_count"] = (
                int(scan_summary.get("call_continuation_exception_passed_count", 0) or 0) + 1
            )
        if bool(_fresh_meta.get("put_continuation_exception_used", False)):
            scan_summary["put_continuation_exception_passed_count"] = (
                int(scan_summary.get("put_continuation_exception_passed_count", 0) or 0) + 1
            )

    session_regime = classify_intraday_session_regime(
        snapshot_rows=list(snap_prices.values()),
        qualified_candidates=qualified,
    )
    scan_summary["intraday_session_regime"] = session_regime.to_metadata()
    scan_summary["intraday_session_regime"]["size_multiplier_default"] = (
        resolve_intraday_session_regime_size_multiplier(regime_label=session_regime.label)
    )
    logger.info(
        "Intraday session regime: %s | proxy=%s ref=%s move=%.2f%% breadth=%s candidate_balance=%s score=%s",
        session_regime.label,
        session_regime.market_proxy or "none",
        session_regime.proxy_reference or "n/a",
        (session_regime.proxy_change_pct or 0.0) * 100.0,
        (
            f"{session_regime.breadth_balance:.2f}"
            if session_regime.breadth_balance is not None
            else "n/a"
        ),
        (
            f"{session_regime.candidate_balance:.2f}"
            if session_regime.candidate_balance is not None
            else "n/a"
        ),
        session_regime.score,
    )

    logger.info(
        "Step 2 readiness: "
        f"{int(scan_summary['ready_count'])} ready, "
        f"{int(scan_summary['warming_count'])} warming, "
        f"{int(scan_summary['unavailable_count'])} unavailable"
    )
    scan_summary["step2_qualified_count"] = len(qualified)
    _sync_scan_summary_stage_counts(scan_summary)
    logger.info(
        "Step 2 thesis: %s clear Minervini directional theses, %s dealer tape bypass theses, %s macro momentum bypass theses, "
        "%s UW flow-created theses, %s ambiguous",
        int(scan_summary["minervini_passed"]),
        int(scan_summary.get("dealer_tape_flow_passed_count", 0) or 0),
        int(scan_summary.get("macro_momentum_passed_count", 0) or 0),
        int(scan_summary.get("uw_flow_primary_created_count", 0) or 0),
        int(scan_summary.get("minervini_ambiguous_count", 0) or 0),
    )
    if settings.trade_mode == "options" and settings.dealer_tape_flow.enabled:
        logger.info(
            "Step 2 dealer tape: %s passed (%s breakdown, %s reversal), %s rejected",
            int(scan_summary.get("dealer_tape_flow_passed_count", 0) or 0),
            int(scan_summary.get("dealer_tape_flow_breakdown_count", 0) or 0),
            int(scan_summary.get("dealer_tape_flow_reversal_count", 0) or 0),
            int(scan_summary.get("dealer_tape_flow_rejected_count", 0) or 0),
        )
        dealer_reject_reasons = scan_summary.get("dealer_tape_flow_reject_reasons", {})
        if isinstance(dealer_reject_reasons, dict) and dealer_reject_reasons:
            logger.info(
                "Step 2 dealer tape blockers: %s",
                _format_top_reason_counts(dealer_reject_reasons),
            )
    if settings.trade_mode == "options" and settings.macro_momentum.enabled:
        logger.info(
            "Step 2 macro momentum: %s passed, %s rejected",
            int(scan_summary.get("macro_momentum_passed_count", 0) or 0),
            int(scan_summary.get("macro_momentum_rejected_count", 0) or 0),
        )
        macro_reject_reasons = scan_summary.get("macro_momentum_reject_reasons", {})
        if isinstance(macro_reject_reasons, dict) and macro_reject_reasons:
            logger.info(
                "Step 2 macro momentum blockers: %s",
                _format_top_reason_counts(macro_reject_reasons),
            )
    if settings.trade_mode == "options":
        if settings.intraday_trigger.orb_enabled:
            logger.info(
                "Step 2 ORB: %s evaluated, %s passed, %s rejected",
                int(scan_summary.get("orb_trigger_evaluated_count", 0) or 0),
                int(scan_summary.get("orb_trigger_passed_count", 0) or 0),
                int(scan_summary.get("orb_trigger_rejected_count", 0) or 0),
            )
            orb_reject_reasons = scan_summary.get("orb_trigger_reject_reasons", {})
            if isinstance(orb_reject_reasons, dict) and orb_reject_reasons:
                logger.info(
                    "Step 2 ORB blockers: %s",
                    _format_top_reason_counts(orb_reject_reasons),
                )
        logger.info(
            "Step 2 freshness: %s passed (%s clean, %s ORB, %s dealer tape, %s override, %s stacked recovery), %s blocked",
            int(scan_summary.get("freshness_passed_count", 0) or 0),
            int(scan_summary.get("freshness_passed_clean_count", 0) or 0),
            int(scan_summary.get("freshness_passed_orb_count", 0) or 0),
            int(scan_summary.get("freshness_passed_dealer_tape_count", 0) or 0),
            int(scan_summary.get("freshness_passed_override_count", 0) or 0),
            int(scan_summary.get("freshness_passed_stacked_recovery_count", 0) or 0),
            int(scan_summary.get("freshness_blocked_count", 0) or 0),
        )
        freshness_block_reasons = scan_summary.get("freshness_block_reasons", {})
        if isinstance(freshness_block_reasons, dict) and freshness_block_reasons:
            logger.info(
                "Step 2 freshness blockers: %s",
                _format_top_reason_counts(freshness_block_reasons),
            )
        if int(scan_summary.get("core_intraday_structure_override_evaluated_count", 0) or 0) > 0:
            logger.info(
                "Step 2 freshness overrides: core_intraday_structure=%s/%s passed/rejected (evaluated=%s), CALL continuation=%s, PUT continuation=%s",
                int(scan_summary.get("core_intraday_structure_override_count", 0) or 0),
                int(scan_summary.get("core_intraday_structure_override_reject_count", 0) or 0),
                int(scan_summary.get("core_intraday_structure_override_evaluated_count", 0) or 0),
                int(scan_summary.get("call_continuation_exception_passed_count", 0) or 0),
                int(scan_summary.get("put_continuation_exception_passed_count", 0) or 0),
            )
        if settings.freshness_gate.live_volume_source != "alpaca":
            logger.info(
                "Step 2 freshness live volume: source=%s overrides=%s missing=%s",
                settings.freshness_gate.live_volume_source,
                int(scan_summary.get("freshness_live_volume_override_applied_count", 0) or 0),
                int(scan_summary.get("freshness_live_volume_missing_count", 0) or 0),
            )
        if _should_use_uw_flow_primary_mode():
            logger.info(
                "Step 2 UW flow: primary_created=%s minervini_overrides=%s freshness_overrides=%s stacked_overrides=%s recovery_exceptions=%s",
                int(scan_summary.get("uw_flow_primary_created_count", 0) or 0),
                int(scan_summary.get("uw_flow_override_minervini_count", 0) or 0),
                int(scan_summary.get("uw_flow_override_freshness_count", 0) or 0),
                int(scan_summary.get("uw_stacked_override_used_count", 0) or 0),
                int(scan_summary.get("bullish_recovery_freshness_exception_used_count", 0) or 0),
            )
    logger.info(
        "Step 2: %s candidates qualified for signal building",
        int(scan_summary.get("step2_qualified_count", 0) or 0),
    )

    if not qualified:
        total_thesis_count = (
            int(scan_summary.get("minervini_passed", 0) or 0)
            + int(scan_summary.get("dealer_tape_flow_passed_count", 0) or 0)
            + int(scan_summary.get("macro_momentum_passed_count", 0) or 0)
            + int(scan_summary.get("uw_flow_primary_created_count", 0) or 0)
        )
        if total_thesis_count == 0:
            if (
                settings.dealer_tape_flow.enabled
                and settings.macro_momentum.enabled
                and _should_use_uw_flow_primary_mode()
            ):
                no_cand_msg = (
                    "No candidates had a clear directional thesis (Minervini S2/S4, dealer tape, "
                    "macro momentum bypass, or UW flow)."
                )
            elif settings.dealer_tape_flow.enabled and settings.macro_momentum.enabled:
                no_cand_msg = (
                    "No candidates had a clear directional thesis (Minervini S2/S4, dealer tape, "
                    "or macro momentum bypass)."
                )
            elif settings.dealer_tape_flow.enabled and _should_use_uw_flow_primary_mode():
                no_cand_msg = (
                    "No candidates had a clear directional thesis (Minervini S2/S4, dealer tape, "
                    "or UW flow)."
                )
            elif settings.macro_momentum.enabled and _should_use_uw_flow_primary_mode():
                no_cand_msg = (
                    "No candidates had a clear directional thesis "
                    "(Minervini S2/S4, macro momentum bypass, or UW flow)."
                )
            elif _should_use_uw_flow_primary_mode():
                no_cand_msg = (
                    "No candidates had a clear directional thesis " "(Minervini S2/S4 or UW flow)."
                )
            elif settings.macro_momentum.enabled:
                no_cand_msg = (
                    "No candidates had a clear directional thesis "
                    "(Minervini S2/S4 or macro momentum)."
                )
            else:
                no_cand_msg = "No candidates had a clear Minervini directional thesis (S2 or S4)."
        elif (
            settings.trade_mode == "options"
            and int(scan_summary.get("freshness_blocked_count", 0) or 0) > 0
        ):
            if (
                settings.dealer_tape_flow.enabled
                and settings.macro_momentum.enabled
                and _should_use_uw_flow_primary_mode()
            ):
                no_cand_msg = (
                    "No directional candidates from Minervini, dealer tape, macro momentum, or UW flow "
                    "survived the freshness gate."
                )
            elif settings.dealer_tape_flow.enabled and settings.macro_momentum.enabled:
                no_cand_msg = (
                    "No directional candidates from Minervini, dealer tape, or macro momentum "
                    "survived the freshness gate."
                )
            elif settings.dealer_tape_flow.enabled and _should_use_uw_flow_primary_mode():
                no_cand_msg = (
                    "No directional candidates from Minervini, dealer tape, or UW flow "
                    "survived the freshness gate."
                )
            elif settings.dealer_tape_flow.enabled:
                no_cand_msg = (
                    "No clear Minervini or dealer tape candidates survived the freshness gate."
                )
            elif settings.macro_momentum.enabled and _should_use_uw_flow_primary_mode():
                no_cand_msg = (
                    "No directional candidates from Minervini, macro momentum, or UW flow "
                    "survived the freshness gate."
                )
            elif _should_use_uw_flow_primary_mode():
                no_cand_msg = (
                    "No clear Minervini or UW flow candidates survived the freshness gate."
                )
            elif settings.macro_momentum.enabled:
                no_cand_msg = "No clear directional candidates survived the freshness gate."
            else:
                no_cand_msg = "No clear Minervini candidates survived the freshness gate."
        else:
            no_cand_msg = "No candidates qualified for signal building."
        logger.info(no_cand_msg)
        await finalize_cycle(no_cand_msg)
        await send_scan_summary(no_cand_msg)
        return

    if settings.macro_momentum.enabled or settings.dealer_tape_flow.enabled:
        logger.info("Step 3: Building signals for all qualified directional candidates...")
    else:
        logger.info("Step 3: Building signals for all Minervini-qualified candidates...")
    risk_state = await deps.build_risk_state()
    current_regime = regime_classifier.current_regime or Regime.UNKNOWN
    options_policy = _resolve_active_options_policy()

    # Pre-compute reversal whale fingerprint fields once — shared across all candidates.
    _reversal_whale_fp: dict[str, object] = {}
    if (
        _reversal_whale_result is not None
        and _direction_decision
        and _direction_decision.is_reversal
    ):
        _reversal_whale_fp = {
            "reversal_whale_verdict": _reversal_whale_result.verdict,
            "reversal_whale_reason": _reversal_whale_result.reason,
            "reversal_whale_confidence": _reversal_whale_result.confidence,
        }
        if whale_engine.reversal_telemetry_enabled():
            _ctx = _reversal_whale_result.context
            _reversal_whale_fp.update(
                {
                    "reversal_whale_strictness_mode": _ctx.get("strictness_mode", ""),
                    "reversal_whale_supportive_tides": _ctx.get("supportive_tides", 0),
                    "reversal_whale_contradictory_tides": _ctx.get("contradictory_tides", 0),
                    "reversal_whale_supportive_gamma": _ctx.get("supportive_gamma", 0),
                    "reversal_whale_contradictory_gamma": _ctx.get("contradictory_gamma", 0),
                    "reversal_whale_supportive_charm": _ctx.get("supportive_charm", 0),
                    "reversal_whale_contradictory_charm": _ctx.get("contradictory_charm", 0),
                    "reversal_whale_supportive_category_hits": _ctx.get(
                        "supportive_category_hits", 0
                    ),
                    "reversal_whale_contradictory_category_hits": _ctx.get(
                        "contradictory_category_hits", 0
                    ),
                }
            )

    signals_with_data = []
    for candidate in qualified:
        ticker = candidate["snap"]["ticker"]

        # Block non-reversal directional index ETF entries in HIGH_VOL / CRISIS regimes.
        # These produced -$9,785 over 9 trades (2026-04-13 review): regime mismatch is the
        # dominant failure mode for directional index bets during elevated-vol environments.
        if (
            ticker in INDEX_ETF_TICKERS
            and current_regime in {Regime.HIGH_VOL, Regime.CRISIS}
            and not candidate.get("is_reversal_trade", False)
        ):
            logger.info(
                "  REGIME BLOCK: %s — directional index ETF entry blocked in %s regime",
                ticker,
                current_regime.value,
            )
            _record_hard_block(
                scan_summary,
                stage="regime_guard",
                reason=f"index_etf_directional_blocked_{current_regime.value}",
                category="regime_risk",
            )
            continue

        price = candidate["snap"].get("last", 0.0)
        features = candidate["features"]
        confirming_features = candidate.get("confirming_features") or {}
        _sig_closes = [b.close for b in candidate["bars"]]
        _sig_hv20 = _compute_hv(_sig_closes)
        _freshness_meta = candidate.get("freshness_meta", {}) or {}
        _dealer_tape_setup_type = str(candidate.get("dealer_tape_setup_type") or "").strip()
        _setup_type = (
            _dealer_tape_setup_type
            if _dealer_tape_setup_type
            else _infer_option_setup_type(
                is_reversal=bool(candidate.get("is_reversal_trade", False)),
                bars_since_event=_freshness_meta.get("bars_since_event"),
                break_distance_pct=_freshness_meta.get("break_distance_pct"),
            )
        )
        _entry_lane = str(_freshness_meta.get("entry_lane") or "")
        _record_mega_cap_same_bar_override_pass_if_needed(
            ticker=ticker,
            option_type=candidate["option_type"],
            freshness_meta=_freshness_meta,
            setup_type=_setup_type,
            spot_price=price if price else None,
            now_et=market_clock.now_et(),
        )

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
                confirming_features,
                option_type=candidate["option_type"],
            ),
            expected_return=features.get("atr_14", 0.0) * 2 if features.get("atr_14") else None,
            risk_score=0.5,
            execution_cost=0.02,
            alpha_score=0.0,
            regime=current_regime,
            vix_at_entry=_resolve_live_vix_value(
                features=features,
                direction_decision=_direction_decision,
                default=20.0,
            ),
            fingerprint={
                "stage2": candidate["stage2"],
                "stage4": candidate["stage4"],
                "gics_sector": candidate.get("gics_sector", ""),
                "beta": candidate.get("beta_to_spy", 1.0),
                "snapshot_volume": candidate.get("snapshot_volume", 0),
                "snapshot_price": candidate.get("snapshot_price", 0.0),
                "avg_dollar_volume_20": candidate.get("avg_dollar_volume_20", 0.0),
                "thesis_source": candidate.get("thesis_source", "minervini"),
                "bypass_minervini_gate": candidate.get("bypass_minervini_gate", False),
                "is_reversal_trade": candidate.get("is_reversal_trade", False),
                "reversal_strength": (
                    _direction_decision.reversal_info.strength
                    if _direction_decision and _direction_decision.is_reversal
                    else 0.0
                ),
                "reversal_type": (
                    _direction_decision.reversal_info.reversal_type
                    if _direction_decision and _direction_decision.is_reversal
                    else ""
                ),
                **_reversal_whale_fp,
                # Freshness telemetry — persisted for postmortem analysis.
                # prior_level: 20-day low (PUT) or high (CALL) at entry time.
                # bars_since_event: bars back to most recent qualifying close (-1 = none).
                # entry_intraday_chg: live price vs prior daily close at scan time.
                # entry_volume_ratio: today's snapshot volume vs 20-bar avg bar volume.
                "prior_level": _freshness_meta.get("prior_level"),
                "bars_since_event": _freshness_meta.get("bars_since_event", -1),
                "entry_intraday_chg": _freshness_meta.get("intraday_chg", 0.0),
                "entry_volume_ratio": _freshness_meta.get("volume_ratio", 0.0),
                "break_distance_pct": _freshness_meta.get("break_distance_pct", 0.0),
                "orb_flow_aligned": _freshness_meta.get("orb_flow_aligned", False),
                "orb_bypassed_freshness_gate": _freshness_meta.get(
                    "orb_bypassed_freshness_gate", False
                ),
                "first_bar_exception_used": _freshness_meta.get("first_bar_exception_used", False),
                "macro_momentum_continuation_exception_used": _freshness_meta.get(
                    "macro_momentum_continuation_exception_used", False
                ),
                "is_index_etf": _freshness_meta.get("is_index_etf", False),
                "is_mega_cap": _freshness_meta.get("is_mega_cap", False),
                "mega_cap_same_bar_override_used": _freshness_meta.get(
                    "mega_cap_same_bar_override_used", False
                ),
                "intraday_session_regime": session_regime.label,
                "intraday_session_regime_score": session_regime.score,
                "setup_type": _setup_type,
                "entry_lane": _entry_lane or "fresh_breakout",
                # HMC admission telemetry — propagated for sizing (I7) and attribution.
                # When the freshness gate admits via HMC, hmc_size_multiplier (default 0.5)
                # is read here and passed to calculate_position_size as lane_multiplier so
                # the sizing reduction actually applies. hmc_tier is informational.
                "hmc_size_multiplier": float(
                    _freshness_meta.get("hmc_size_multiplier", 1.0) or 1.0
                ),
                "hmc_tier": _freshness_meta.get("hmc_tier"),
                "hmc_shadow_admit": _freshness_meta.get("hmc_shadow_admit"),
                # Late-CALL high-RV chop override (chg-2026-05-05). When the
                # override admits, late_high_rv_chop_size_multiplier carries
                # the cfg multiplier; otherwise it is 1.0 (no-op). Composed
                # with hmc_size_multiplier at sizing time.
                "late_high_rv_chop_size_multiplier": float(
                    _freshness_meta.get("late_high_rv_chop_size_multiplier", 1.0) or 1.0
                ),
                "late_high_rv_chop_shadow_admit": bool(
                    _freshness_meta.get("late_high_rv_chop_shadow_admit", False)
                ),
                # 20-day historical volatility (annualised) at signal time.
                # Used at contract selection to reject IV-expensive options.
                "hv_20": _sig_hv20,
                # Higher-timeframe bias: True when price aligns with SMA-50 direction.
                # False triggers a size penalty at execution (not a hard block).
                "htf_bias_aligned": candidate.get("htf_bias_aligned", True),
                "sma_50": candidate.get("sma_50"),
                "price_vs_sma50_pct": candidate.get("price_vs_sma50_pct", 0.0),
                "macro_momentum_intraday_chg": candidate.get("macro_momentum_intraday_chg", 0.0),
                "macro_momentum_volume_ratio": candidate.get("macro_momentum_volume_ratio", 0.0),
                "macro_momentum_price_vs_sma20_pct": candidate.get(
                    "macro_momentum_price_vs_sma20_pct", 0.0
                ),
                "dealer_tape_setup_type": candidate.get("dealer_tape_setup_type", ""),
                "dealer_tape_reason": candidate.get("dealer_tape_reason", ""),
                "dealer_tape_intraday_chg": candidate.get("dealer_tape_intraday_chg", 0.0),
                "dealer_tape_volume_ratio": candidate.get("dealer_tape_volume_ratio", 0.0),
                "dealer_tape_price_vs_sma20_pct": candidate.get(
                    "dealer_tape_price_vs_sma20_pct", 0.0
                ),
                "dealer_tape_prior_day_level": candidate.get("dealer_tape_prior_day_level"),
                "dealer_tape_prior_close_level": candidate.get("dealer_tape_prior_close_level"),
                "dealer_tape_session_vwap": candidate.get("dealer_tape_session_vwap"),
                "dealer_tape_gamma_available": candidate.get("dealer_tape_gamma_available", False),
                "dealer_tape_gamma_regime": candidate.get("dealer_tape_gamma_regime", ""),
                "dealer_tape_flip_level": candidate.get("dealer_tape_flip_level"),
                "dealer_tape_gex_sign": candidate.get("dealer_tape_gex_sign", ""),
                "dealer_tape_nearest_wall": candidate.get("dealer_tape_nearest_wall"),
                "dealer_tape_gamma_confidence": candidate.get("dealer_tape_gamma_confidence", 0.0),
                "thesis_size_multiplier": candidate.get("thesis_size_multiplier", 1.0),
                "flow_detected": candidate.get("flow_detected", False),
                "flow_qualified": candidate.get("flow_qualified", False),
                "flow_primary_confidence": candidate.get("flow_primary_confidence", 0.0),
                "flow_primary_premium": candidate.get("flow_primary_premium", 0.0),
                "flow_primary_direction": candidate.get("flow_primary_direction", ""),
                "flow_primary_side": candidate.get("flow_primary_side", ""),
                "flow_primary_override_used": candidate.get("flow_primary_override_used", "none"),
                "flow_primary_reason_code": candidate.get("flow_primary_reason_code", ""),
                "recovery_probe_active": candidate.get("recovery_probe_active", False),
                "recovery_probe_size_multiplier": candidate.get(
                    "recovery_probe_size_multiplier", 1.0
                ),
                "recovery_breakout_confirmed": _freshness_meta.get(
                    "recovery_breakout_confirmed", False
                ),
                "recovery_breakout_reason": _freshness_meta.get("recovery_breakout_reason", ""),
                "recovery_breakout_prior_day_level": _freshness_meta.get(
                    "recovery_breakout_prior_day_level"
                ),
                "recovery_breakout_vwap": _freshness_meta.get("recovery_breakout_vwap"),
                "recovery_breakout_bar_volume_ratio": _freshness_meta.get(
                    "recovery_breakout_bar_volume_ratio"
                ),
                "recovery_breakout_bar_close_fraction": _freshness_meta.get(
                    "recovery_breakout_bar_close_fraction"
                ),
                "core_intraday_structure_confirmed": _freshness_meta.get(
                    "core_intraday_structure_confirmed", False
                ),
                "core_intraday_structure_override_used": _freshness_meta.get(
                    "core_intraday_structure_override_used", False
                ),
                "core_intraday_structure_reason": _freshness_meta.get(
                    "core_intraday_structure_reason", ""
                ),
                "core_intraday_structure_level": _freshness_meta.get(
                    "core_intraday_structure_level"
                ),
                "core_intraday_structure_vwap": _freshness_meta.get("core_intraday_structure_vwap"),
                "core_intraday_structure_bar_volume_ratio": _freshness_meta.get(
                    "core_intraday_structure_bar_volume_ratio"
                ),
                "core_intraday_structure_bar_close_fraction": _freshness_meta.get(
                    "core_intraday_structure_bar_close_fraction"
                ),
                "core_intraday_structure_consecutive_closes": _freshness_meta.get(
                    "core_intraday_structure_consecutive_closes", 0
                ),
                "flow_tide_bias_adjustment": candidate.get("flow_tide_bias_adjustment", 0.0),
                "flow_tide_reason": candidate.get("flow_tide_reason", ""),
                "flow_primary_rank_score": candidate.get("flow_primary_rank_score", 0.0),
            },
            signal_time=datetime.now(ET),
        )
        if settings.trade_expression.enabled:
            annotate_signal_with_trade_expression(sig)
        signals_with_data.append((sig, candidate["bars"], features))

    logger.info(f"Step 3: {len(signals_with_data)} signals built")
    scan_summary["signals_built_count"] = len(signals_with_data)

    logger.info("Step 4: Running signal gate on all built signals...")
    mechanical_approval_mode = _use_mechanical_paper_aggressive_approval(options_policy)
    live_broker_positions = await execution_broker.get_positions()
    open_reversal_tickers: set[str] = set()
    if live_broker_positions:
        try:
            open_reversal_tickers = await _load_open_reversal_tickers_for_live_positions(
                live_broker_positions
            )
        except Exception as exc:
            logger.warning(
                "Failed to hydrate broker-held reversal identity for signal gate: %s",
                exc,
            )
    (
        held_tickers,
        open_positions,
        normalized_portfolio_positions,
        sector_counts,
        portfolio_beta,
    ) = _build_live_portfolio_state(
        live_broker_positions,
        instrument_map,
        open_reversal_tickers=open_reversal_tickers,
    )
    current_live_option_premium = sum(
        _estimate_live_option_premium(position) for position in live_broker_positions
    )
    portfolio_constructor.update_held_tickers(held_tickers)
    if settings.trade_mode == "options":
        gate_portfolio_positions = await _build_option_exposure_portfolio_positions(
            base_positions=normalized_portfolio_positions,
            live_broker_positions=live_broker_positions,
        )
    else:
        gate_portfolio_positions = normalized_portfolio_positions
    portfolio_risk.update_positions(gate_portfolio_positions)
    risk_state.open_positions = len(held_tickers)
    risk_state.sector_exposure = sector_counts
    risk_state.portfolio_beta = portfolio_beta
    logger.info(
        "Live portfolio state: %s broker positions -> %s underlying exposures",
        len(live_broker_positions),
        len(held_tickers),
    )
    # Keep a dedicated Step 4 gate view so reversal_max_concurrent can see both
    # broker-held reversals and earlier same-cycle gate-approved reversals without
    # mutating the portfolio-risk snapshots used later in the pipeline.
    gate_open_positions = list(open_positions)

    gate_passed = []
    gate_preflight_option_quote_lookup: dict[str, OptionQuote] = {}
    for sig, bars, features in signals_with_data:
        expression_block_reason = _trade_expression_block_reason(sig)
        if expression_block_reason:
            logger.info("  BLOCK: %s — %s", sig.ticker, expression_block_reason)
            gate_blocked_items = scan_summary["gate_blocked"]
            assert isinstance(gate_blocked_items, list)
            _record_hard_block(
                scan_summary,
                stage="trade_expression",
                reason=expression_block_reason,
            )
            gate_blocked_items.append(
                _build_learning_signal_item(
                    sig,
                    stage="trade_expression",
                    reason=expression_block_reason,
                )
            )
            continue

        gate_asset_class = "stock"
        candidate_option_exposure: OptionExposure | None = None
        fail_closed_on_missing_option_greeks = False
        account_value_for_gate: float | None = None
        if settings.trade_mode == "options":
            gate_asset_class = "option"
            fail_closed_on_missing_option_greeks = True
            account_value_for_gate = float(risk_state.account_value or 0.0)
            snapshot_price = float(
                sig.fingerprint.get("snapshot_price", 0.0) or (bars[-1].close if bars else 0.0)
            )
            gate_option_quote = await deps.fetch_live_option_quote(sig, snapshot_price)
            if gate_option_quote is not None:
                gate_preflight_option_quote_lookup[sig.ticker] = gate_option_quote
                _record_gate_option_preflight_snapshot(
                    sig,
                    gate_option_quote,
                    snapshot_price=snapshot_price,
                    features=features,
                )
                # Signal-gate portfolio risk runs before final sizing/allocation, so
                # Step 4 uses a normalized 1-contract exposure as a cheap option-book
                # screen even in off-hours / dry-run mode. Step 10 repeats the same
                # portfolio-risk check with the exact planned contract count before
                # any real execution is allowed.
                candidate_option_exposure = _build_candidate_option_exposure(
                    signal=sig,
                    option_quote=gate_option_quote,
                    contracts=1,
                )

        result = await signal_gate.evaluate(
            sig,
            bars,
            risk_state,
            gate_open_positions,
            options_policy=options_policy,
            asset_class=gate_asset_class,
            candidate_option_exposure=candidate_option_exposure,
            account_value=account_value_for_gate,
            fail_closed_on_missing_option_greeks=fail_closed_on_missing_option_greeks,
            mechanical_approval_mode=mechanical_approval_mode,
        )
        if result.passed:
            logger.info(f"  PASS: {sig.ticker} — {result.checks_passed}")
            gate_passed.append((sig, bars, features, result))
            _record_pipeline_pass(scan_summary, "passed_signal_gate")
            gate_passed_items = scan_summary["gate_passed"]
            assert isinstance(gate_passed_items, list)
            rr_check = next(
                (check for check in result.checks_passed if check.startswith("rr_ratio")),
                "",
            )
            setup_label = _describe_signal_setup(sig)
            gate_passed_items.append(
                _build_learning_signal_item(
                    sig,
                    stage="signal_gate_pass",
                    extra={
                        "setup": setup_label,
                        "rr_ratio": rr_check.replace("rr_ratio ", "", 1) if rr_check else "",
                    },
                )
            )
            if bool(sig.fingerprint and sig.fingerprint.get("is_reversal_trade")):
                # Step 4 must treat earlier same-cycle reversal approvals as open
                # for later candidates, even before Step 10 exact-size checks run.
                gate_open_positions.append(_build_gate_open_position_from_signal(sig))
        else:
            logger.info(f"  BLOCK: {sig.ticker} — {result.checks_failed}")
            gate_blocked_items = scan_summary["gate_blocked"]
            assert isinstance(gate_blocked_items, list)
            _record_hard_block(
                scan_summary,
                stage="signal_gate",
                reason=", ".join(result.checks_failed[:2]),
            )
            gate_blocked_items.append(
                _build_learning_signal_item(
                    sig,
                    stage="signal_gate",
                    reason=", ".join(result.checks_failed[:2]),
                    option_quote=gate_preflight_option_quote_lookup.get(sig.ticker),
                )
            )

    logger.info(f"Step 4: {len(gate_passed)} signals pass gate")

    if not gate_passed:
        logger.info("No signals passed gate — skipping cycle")
        await finalize_cycle("No signals passed the mechanical gate.")
        await send_scan_summary("No signals passed the mechanical gate.")
        return

    min_ai_conviction = _resolve_active_ai_conviction_threshold(options_policy)
    ai_approved: list[tuple[Signal, AIVerdictResult, dict, OptionQuote | None]] = []
    ranked_for_selection = sorted(
        gate_passed,
        key=lambda item: (
            float(item[0].fingerprint.get("snapshot_volume", 0) or 0.0),
            float(item[0].fingerprint.get("flow_primary_rank_score", 0.0) or 0.0),
        ),
        reverse=True,
    )
    if not mechanical_approval_mode and bool(settings.uw.next_session_rank_influence_enabled):
        ranked_for_selection = _apply_uw_phase2_priority_ordering(
            ranked_for_selection,
            now_et=market_clock.now_et(),
            stage_label="ranked_for_selection",
        )
    scan_summary["top_candidates_count"] = len(ranked_for_selection)

    if mechanical_approval_mode:
        scan_summary["approval_mode"] = "mechanical_options"
        scan_summary["ai_queue_count"] = len(ranked_for_selection)
        scan_summary["ai_queue_cap"] = len(ranked_for_selection)
        scan_summary["ai_deferred_count"] = 0
        logger.info(
            "Step 5: Paper aggressive options mode — mechanically approving %s gated candidates "
            "with live option preflight (AI advisory disabled)...",
            len(ranked_for_selection),
        )

        ai_rejected_items = scan_summary["ai_rejected"]
        ai_approved_items = scan_summary["ai_approved"]
        assert isinstance(ai_rejected_items, list)
        assert isinstance(ai_approved_items, list)

        for sig, bars, _features, _gate_result in ranked_for_selection:
            snapshot_price = float(sig.fingerprint.get("snapshot_price", 0.0) or 0.0)
            scan_summary["ai_evaluated"] = int(scan_summary["ai_evaluated"]) + 1

            # ── Credit spread fast path ────────────────────────────────────────
            _cs_expr = str(sig.fingerprint.get("expression_type") or "")
            if (
                settings.trade_expression.enable_credit_spreads
                and not settings.trade_expression.shadow_mode
                and _cs_expr in _CREDIT_SPREAD_EXPRESSIONS
                and deps.allow_execution
            ):
                _cs_eligibility = _evaluate_credit_spread_eligibility(sig)
                _write_credit_spread_eligibility_metadata(sig, _cs_eligibility)
                if not _cs_eligibility.eligible:
                    _cs_reason = _cs_eligibility.block_reason or "credit spread eligibility blocked"
                    logger.info("  SKIP %s credit spread: %s", sig.ticker, _cs_reason)
                    _record_hard_block(
                        scan_summary,
                        stage="contract_filter",
                        reason=_cs_reason,
                    )
                    continue
                _cs_result = await _fetch_credit_spread_contracts(
                    sig=sig,
                    snapshot_price=snapshot_price,
                    fetch_live_option_quote=deps.fetch_live_option_quote,
                )
                if _cs_result is None:
                    _record_hard_block(
                        scan_summary,
                        stage="contract_filter",
                        reason=f"credit spread: no suitable contracts for {sig.ticker}",
                    )
                    continue
                _cs_short_quote, _cs_long_quote, _cs_width = _cs_result
                _cs_hv_20 = float(sig.fingerprint.get("hv_20") or 0.0)
                _cs_short_iv = float(getattr(_cs_short_quote, "implied_vol", 0.0) or 0.0)
                _cs_days_to_earnings: int | None = None
                if deps.get_earnings_days is not None:
                    try:
                        _cs_days_to_earnings = await deps.get_earnings_days(sig.ticker)
                    except Exception:
                        pass  # earnings lookup failure is non-fatal; gate is skipped
                _cs_block_reason = _validate_credit_spread_entry(
                    sig=sig,
                    snapshot_price=snapshot_price,
                    short_quote=_cs_short_quote,
                    long_quote=_cs_long_quote,
                    spread_width=_cs_width,
                    options_policy=options_policy,
                    hv_20=_cs_hv_20,
                    short_iv=_cs_short_iv,
                    days_to_earnings=_cs_days_to_earnings,
                )
                if _cs_block_reason:
                    logger.info("  SKIP %s credit spread: %s", sig.ticker, _cs_block_reason)
                    _record_hard_block(
                        scan_summary,
                        stage="contract_filter",
                        reason=_cs_block_reason,
                    )
                    continue
                _cs_net_credit = _credit_spread_net_credit(_cs_short_quote, _cs_long_quote)
                _cs_account_value = (await execution_broker.get_account()).equity
                _cs_regime_mult = regime_classifier.get_position_size_multiplier()
                _cs_policy = options_policy or _resolve_active_options_policy()
                _cs_size = calculate_credit_spread_size(
                    account_value=_cs_account_value,
                    spread_width=_cs_width,
                    net_credit_per_spread=_cs_net_credit,
                    regime_multiplier=_cs_regime_mult,
                    max_risk_pct=_cs_policy.max_risk_per_trade_pct if _cs_policy else None,
                )
                if _cs_size.contracts <= 0:
                    logger.info(
                        "  SKIP %s credit spread: sizer returned 0 (%s)",
                        sig.ticker,
                        _cs_size.reason,
                    )
                    _record_hard_block(
                        scan_summary,
                        stage="portfolio_risk",
                        reason=f"credit spread sizer 0 contracts ({_cs_size.reason})",
                    )
                    continue
                # Build execution_ready structure plan
                _cs_right_str = "PUT" if _cs_expr == "bull_put_spread" else "CALL"
                _cs_plan = StructuredExecutionPlan(
                    family="credit_spread",
                    template_id=_cs_expr,
                    execution_mode="live_credit_spread",
                    execution_ready=True,
                    live_behavior="credit_spread_entry",
                    underlying_ticker=sig.ticker,
                    state=str(sig.fingerprint.get("expression_state") or ""),
                    expression_type=_cs_expr,
                    legacy_execution_fallback=str(
                        sig.fingerprint.get("legacy_expression_type") or ""
                    ),
                    confidence=float(sig.fingerprint.get("expression_confidence") or 0.62),
                    target_dte_min=int(_cs_short_quote.dte),
                    target_dte_max=int(_cs_short_quote.dte),
                    legs=tuple(
                        [
                            StructuredExecutionLegPlan(
                                leg_id="short_leg",
                                action="SELL",
                                right=_cs_right_str,
                            ),
                            StructuredExecutionLegPlan(
                                leg_id="long_leg",
                                action="BUY",
                                right=_cs_right_str,
                            ),
                        ]
                    ),
                )
                sig.fingerprint["credit_spread_width"] = _cs_width
                sig.fingerprint["credit_spread_net_credit"] = _cs_net_credit
                _cs_order = await order_manager.execute_credit_spread_entry(
                    signal=sig,
                    contracts=_cs_size.contracts,
                    short_quote=_cs_short_quote,
                    long_quote=_cs_long_quote,
                    spread_width=_cs_width,
                    structure_plan=_cs_plan,
                )
                if _cs_order.success:
                    scan_summary["trades_executed"] = int(scan_summary["trades_executed"]) + 1
                    _record_pipeline_pass(scan_summary, "executed")
                    logger.info(
                        "  CREDIT SPREAD ENTRY: %s %s %dx net_credit=%.4f trade_id=%s",
                        sig.ticker,
                        _cs_expr,
                        _cs_size.contracts,
                        _cs_net_credit,
                        _cs_order.trade_id,
                    )
                else:
                    logger.warning("  CREDIT SPREAD FAILED: %s — %s", sig.ticker, _cs_order.reason)
                continue
            # ── End credit spread fast path ───────────────────────────────────

            passes_quality, quality_reason, avg_dollar_volume_20 = (
                _passes_mechanical_underlying_quality(
                    sig,
                    bars,
                    snapshot_price=snapshot_price,
                    options_policy=options_policy,
                )
            )
            if not passes_quality:
                logger.info("  MECH REJECT: %s — %s", sig.ticker, quality_reason)
                ai_rejected_items.append(
                    _build_learning_signal_item(
                        sig,
                        stage="ai_approval",
                        reason=quality_reason,
                        extra={
                            "conviction": 0,
                            "recommendation": "avoid",
                            "key_risk": "underlying_quality",
                        },
                    )
                )
                _record_hard_block(
                    scan_summary,
                    stage="ai_approval",
                    reason=quality_reason,
                    key_risk="underlying_quality",
                )
                continue

            option_quote = gate_preflight_option_quote_lookup.get(sig.ticker)
            if option_quote is None and deps.allow_execution:
                option_quote = await deps.fetch_live_option_quote(sig, snapshot_price)
            if option_quote is None:
                if deps.allow_execution:
                    logger.info(
                        "  MECH REJECT: %s — no tradable live option contract/quote",
                        sig.ticker,
                    )
                else:
                    logger.info(
                        "  MECH REJECT: %s — no option quote available for preflight review",
                        sig.ticker,
                    )
                ai_rejected_items.append(
                    _build_learning_signal_item(
                        sig,
                        stage="contract_filter",
                        reason="no tradable live option contract/quote",
                        extra={
                            "conviction": 0,
                            "recommendation": "avoid",
                            "key_risk": "contract_unavailable",
                        },
                    )
                )
                contract_blocked_items = scan_summary["contract_blocked"]
                assert isinstance(contract_blocked_items, list)
                contract_blocked_items.append(
                    _build_learning_signal_item(
                        sig,
                        stage="contract_filter",
                        reason="no tradable live option contract/quote",
                    )
                )
                _record_hard_block(
                    scan_summary,
                    stage="contract_filter",
                    reason="no tradable live option contract/quote",
                    key_risk="contract_unavailable",
                )
                continue
            _hv20 = float(sig.fingerprint.get("hv_20") or 0.0)
            _quote_iv = float(getattr(option_quote, "implied_vol", 0.0) or 0.0)
            if _iv_is_too_expensive(_quote_iv, _hv20):
                logger.info(
                    "  MECH REJECT: %s — IV too expensive (IV=%.0f%% > %.1fx HV20=%.0f%%)",
                    sig.ticker,
                    _quote_iv * 100,
                    _MAX_IV_OVER_HV,
                    _hv20 * 100,
                )
                ai_rejected_items.append(
                    _build_learning_signal_item(
                        sig,
                        stage="contract_filter",
                        reason=(
                            f"IV too expensive: {_quote_iv:.0%} > "
                            f"{_MAX_IV_OVER_HV}x HV20 ({_hv20:.0%})"
                        ),
                        option_quote=option_quote,
                        extra={
                            "conviction": 0,
                            "recommendation": "avoid",
                            "key_risk": "iv_expensiveness",
                        },
                    )
                )
                contract_blocked_items = scan_summary["contract_blocked"]
                assert isinstance(contract_blocked_items, list)
                contract_blocked_items.append(
                    _build_learning_signal_item(
                        sig,
                        stage="contract_filter",
                        reason=(
                            f"IV too expensive: {_quote_iv:.0%} > "
                            f"{_MAX_IV_OVER_HV}x HV20 ({_hv20:.0%})"
                        ),
                        option_quote=option_quote,
                    )
                )
                _record_hard_block(
                    scan_summary,
                    stage="contract_filter",
                    reason=(
                        f"IV too expensive: {_quote_iv:.0%} > "
                        f"{_MAX_IV_OVER_HV}x HV20 ({_hv20:.0%})"
                    ),
                    key_risk="iv_expensiveness",
                )
                continue

            verdict = _build_mechanical_approval_verdict(
                sig,
                option_quote,
                avg_dollar_volume_20=avg_dollar_volume_20,
            )
            try:
                preflight_spread_pct = float(getattr(option_quote, "spread_pct", 0.0) or 0.0)
            except (TypeError, ValueError):
                preflight_spread_pct = 0.0
            try:
                preflight_open_interest = int(getattr(option_quote, "open_interest", 0) or 0)
            except (TypeError, ValueError):
                preflight_open_interest = 0
            try:
                preflight_volume = int(getattr(option_quote, "volume", 0) or 0)
            except (TypeError, ValueError):
                preflight_volume = 0

            sig.execution_cost = max(sig.execution_cost, preflight_spread_pct)
            sig.fingerprint["preflight_spread_pct"] = preflight_spread_pct
            sig.fingerprint["preflight_open_interest"] = preflight_open_interest
            sig.fingerprint["preflight_volume"] = preflight_volume
            sig.ml_confidence = verdict.conviction / 100.0
            enrichment = {
                "price": snapshot_price,
                "approval_mode": "mechanical_options",
            }
            _record_pipeline_pass(scan_summary, "passed_contract_filter")
            sig.fingerprint["contract_filter_passed"] = True
            ai_approved.append((sig, verdict, enrichment, option_quote))
            ai_approved_items.append(
                _build_learning_signal_item(
                    sig,
                    stage="mechanical_preflight",
                    option_quote=option_quote,
                    extra={
                        "conviction": verdict.conviction,
                        "recommendation": "mechanical_buy",
                        "key_risk": verdict.key_risk,
                    },
                )
            )
            logger.info(
                "  MECH APPROVE: %s — conviction %s, spread %.1f%%, oi=%s, vol=%s",
                sig.ticker,
                verdict.conviction,
                (option_quote.spread_pct * 100.0) if option_quote is not None else 0.0,
                option_quote.open_interest if option_quote is not None else 0,
                option_quote.volume if option_quote is not None else 0,
            )
    else:
        scan_summary["approval_mode"] = "ai"
        logger.info("Step 5: Ranking gated signals for AI queue...")
        ai_queue = ranked_for_selection
        if not bool(settings.uw.next_session_rank_influence_enabled) and (
            bool(settings.uw.next_session_ai_budget_priority_enabled)
            or bool(settings.uw.next_session_enrichment_priority_enabled)
        ):
            ai_queue = _apply_uw_phase2_priority_ordering(
                ai_queue,
                now_et=market_clock.now_et(),
                stage_label="ai_queue",
            )
        ai_deferred = []
        scan_summary["ai_queue_count"] = len(ai_queue)
        scan_summary["ai_queue_cap"] = len(ai_queue)
        scan_summary["ai_deferred_count"] = len(ai_deferred)
        logger.info(
            "Step 5: Enriching %s/%s gated candidates for AI%s...",
            len(ai_queue),
            len(ranked_for_selection),
            (f" ({len(ai_deferred)} deferred by AI cycle budget)" if ai_deferred else ""),
        )

        ai_semaphore = asyncio.Semaphore(max(1, settings.ai_verdict.max_parallel_calls))

        _enrich_timeout_sec = (settings.ai_verdict.max_latency_ms / 1000.0) * 5

        async def _evaluate_ai_candidate(sig, bars, features, gate_result):
            async with ai_semaphore:
                try:
                    enrichment = await asyncio.wait_for(
                        deps.enrich_candidate(sig.ticker, bars[-1].close if bars else 0.0),
                        timeout=_enrich_timeout_sec,
                    )
                except TimeoutError as exc:
                    enrichment = exc
                if isinstance(enrichment, Exception):
                    return ("enrichment_error", sig, enrichment)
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
                        "options_mode": options_policy.mode_name
                        if options_policy is not None
                        else None,
                        "thesis_source": _resolve_signal_thesis_source(sig),
                        "thesis_direction": sig.resolved_thesis_direction.value,
                        "position_side": sig.direction.value,
                        "option_type": sig.option_type.value if sig.option_type is not None else "",
                        "setup": _resolve_ai_setup_code(sig),
                        "setup_provenance": _describe_signal_setup(sig),
                        "rationale": (
                            "bullish long premium call swing"
                            if sig.option_type == OptionType.CALL
                            else "bearish long premium put swing"
                        )
                        if settings.trade_mode == "options"
                        else "stock directional trade",
                        # Setup context for richer AI evaluation
                        "hv_20": sig.fingerprint.get("hv_20", 0.0),
                        "setup_type": sig.fingerprint.get("setup_type", "continuation"),
                        "confirming_indicators": sig.confirming_indicators,
                        "bars_since_event": sig.fingerprint.get("bars_since_event", -1),
                        "entry_intraday_chg": sig.fingerprint.get("entry_intraday_chg", 0.0),
                        "beta": sig.fingerprint.get("beta", 1.0),
                        "flow_primary_confidence": sig.fingerprint.get(
                            "flow_primary_confidence", 0.0
                        ),
                        "flow_primary_override_used": sig.fingerprint.get(
                            "flow_primary_override_used", "none"
                        ),
                        "flow_primary_direction": sig.fingerprint.get("flow_primary_direction", ""),
                        "recovery_probe_active": sig.fingerprint.get(
                            "recovery_probe_active", False
                        ),
                        "vix": _resolve_live_vix_value(
                            features=features,
                            direction_decision=_direction_decision,
                            default=20.0,
                        ),
                    },
                )
                return ("ok", sig, verdict, enrichment)

        ai_results = await asyncio.gather(
            *(
                _evaluate_ai_candidate(sig, bars, features, gate_result)
                for sig, bars, features, gate_result in ai_queue
            ),
            return_exceptions=True,
        )

        for result in ai_results:
            if isinstance(result, Exception):
                logger.error(f"AI verdict task failed: {result}", exc_info=True)
                ai_rejected_items = scan_summary["ai_rejected"]
                assert isinstance(ai_rejected_items, list)
                ai_rejected_items.append(
                    {
                        "ticker": "unknown",
                        "reason": f"AI task error: {str(result)[:60]}",
                        "reason_code": "ai_task_error",
                    }
                )
                continue

            status = result[0]
            if status == "enrichment_error":
                _, sig, enrichment_error = result
                logger.warning(f"Enrichment exception for {sig.ticker}: {enrichment_error}")
                ai_rejected_items = scan_summary["ai_rejected"]
                assert isinstance(ai_rejected_items, list)
                ai_rejected_items.append(
                    _build_learning_signal_item(
                        sig,
                        stage="ai_approval",
                        reason=f"Enrichment error: {str(enrichment_error)[:60]}",
                        reason_code="ai_enrichment_error",
                    )
                )
                _record_hard_block(
                    scan_summary,
                    stage="ai_approval",
                    reason=f"Enrichment error: {str(enrichment_error)[:60]}",
                    reason_code="ai_enrichment_error",
                )
                continue

            _, sig, verdict, enrichment = result
            scan_summary["enriched_count"] = int(scan_summary["enriched_count"]) + 1
            scan_summary["ai_evaluated"] = int(scan_summary["ai_evaluated"]) + 1

            if is_ai_trade_approved(verdict, min_ai_conviction):
                _vv = getattr(verdict, "verdict", "") or ""
                sig.ml_confidence = (
                    verdict.conviction / 100.0
                    if verdict.conviction
                    else (0.85 if _vv == "approve" else 0.65)
                )
                _v = getattr(verdict, "verdict", "") or ""
                _vfmt = f"verdict={_v}, " if _v else ""
                logger.info(
                    f"  AI APPROVE: {sig.ticker} — {_vfmt}"
                    f"conviction {verdict.conviction}%, "
                    f"rec={verdict.recommendation}, cost=${verdict.cost_usd:.4f}"
                )
                await event_bus.publish(
                    EventType.AI_VERDICT_APPROVED,
                    {
                        "ticker": sig.ticker,
                        "verdict": _v or "approve",
                        "conviction": verdict.conviction,
                        "recommendation": verdict.recommendation,
                    },
                )
                ai_approved.append(
                    (sig, verdict, enrichment, gate_preflight_option_quote_lookup.get(sig.ticker))
                )
                if gate_preflight_option_quote_lookup.get(sig.ticker) is not None:
                    _record_pipeline_pass(scan_summary, "passed_contract_filter")
                    sig.fingerprint["contract_filter_passed"] = True
                ai_approved_items = scan_summary["ai_approved"]
                assert isinstance(ai_approved_items, list)
                ai_approved_items.append(
                    _build_learning_signal_item(
                        sig,
                        stage="ai_approval",
                        option_quote=gate_preflight_option_quote_lookup.get(sig.ticker),
                        extra={
                            "verdict": _v,
                            "conviction": verdict.conviction,
                            "recommendation": verdict.recommendation,
                            "key_risk": verdict.key_risk,
                        },
                    )
                )
            else:
                _v = getattr(verdict, "verdict", "") or ""
                _vfmt = f"verdict={_v}, " if _v else ""
                logger.info(
                    f"  AI REJECT: {sig.ticker} — {_vfmt}"
                    f"conviction {verdict.conviction}% "
                    f"(min={min_ai_conviction}%, rec={verdict.recommendation}), "
                    f"reason: {verdict.reasoning[:100]}"
                )
                await event_bus.publish(
                    EventType.AI_VERDICT_REJECTED,
                    {
                        "ticker": sig.ticker,
                        "verdict": _v or "reject",
                        "conviction": verdict.conviction,
                        "reason": verdict.reasoning,
                    },
                )
                ai_rejected_items = scan_summary["ai_rejected"]
                assert isinstance(ai_rejected_items, list)
                _AI_UNAVAILABLE_KEYS = frozenset(
                    {"ai_timeout", "parse_error", "api_billing", "api_error", "budget_exceeded"}
                )
                _AI_TIMEOUT_KEYS = frozenset({"ai_timeout", "parse_error"})
                if verdict.key_risk in _AI_UNAVAILABLE_KEYS:
                    if verdict.key_risk in _AI_TIMEOUT_KEYS:
                        scan_summary["ai_timeouts"] = int(scan_summary["ai_timeouts"]) + 1
                    scan_summary["ai_unavailable_count"] = (
                        int(scan_summary.get("ai_unavailable_count", 0) or 0) + 1
                    )
                    rejection_reason: str = f"AI unavailable ({verdict.key_risk}) -> reject"
                    rejection_reason_code = "ai_unavailable"
                    logger.warning(
                        "  %s: AI unavailable (%s) — trade blocked by ai_unavailable_policy",
                        sig.ticker,
                        verdict.key_risk,
                    )
                elif _v == "reject":
                    rejection_reason = verdict.reasoning[:80] or "AI vetoed"
                    rejection_reason_code = "ai_explicit_reject"
                elif verdict.conviction >= min_ai_conviction and not is_ai_trade_approved(
                    verdict, min_ai_conviction
                ):
                    rejection_reason = (
                        f"recommendation '{verdict.recommendation}' is not an approval label"
                    )
                    rejection_reason_code = "ai_label_not_approved"
                else:
                    rejection_reason = (
                        f"{verdict.conviction}% conviction < {min_ai_conviction}% threshold"
                    )
                    rejection_reason_code = "ai_conviction_below_threshold"
                ai_rejected_items.append(
                    _build_learning_signal_item(
                        sig,
                        stage="ai_approval",
                        reason=rejection_reason,
                        option_quote=gate_preflight_option_quote_lookup.get(sig.ticker),
                        reason_code=rejection_reason_code,
                        extra={
                            "verdict": _v,
                            "conviction": verdict.conviction,
                            "recommendation": verdict.recommendation,
                            "key_risk": verdict.key_risk,
                        },
                    )
                )
                _record_hard_block(
                    scan_summary,
                    stage="ai_approval",
                    reason=rejection_reason,
                    key_risk=str(verdict.key_risk or ""),
                    reason_code=rejection_reason_code,
                )

    approval_label = (
        "mechanically approved"
        if scan_summary.get("approval_mode") == "mechanical_options"
        else "AI-approved"
    )
    logger.info("Step 5: %s signals %s", len(ai_approved), approval_label)

    if not ai_approved:
        _ai_unavailable = int(scan_summary.get("ai_unavailable_count", 0) or 0)
        _ai_evaluated = int(scan_summary.get("ai_evaluated", 0) or 0)
        if scan_summary.get("approval_mode") == "mechanical_options":
            approval_skip_reason = "Mechanical preflight did not approve any gated signals."
        elif _ai_unavailable > 0 and _ai_unavailable == _ai_evaluated:
            approval_skip_reason = (
                f"AI unavailable (API error) — {_ai_unavailable} signal(s) blocked by "
                "ai_unavailable_policy. Check API key / billing status."
            )
            logger.warning(approval_skip_reason)
        elif _ai_unavailable > 0:
            approval_skip_reason = (
                f"AI did not approve any gated signals "
                f"({_ai_unavailable}/{_ai_evaluated} blocked by API unavailability)."
            )
        else:
            approval_skip_reason = "AI did not approve any gated signals."
        if scan_summary.get("approval_mode") != "mechanical_options":
            logger.info(approval_skip_reason)
        await finalize_cycle(approval_skip_reason)
        await send_scan_summary(approval_skip_reason)
        return

    logger.info("Step 8: Running macro filter...")
    _sig_features = {sig.ticker: feat for sig, _, feat in signals_with_data}
    _features_lookup = _sig_features
    macro_passed = []
    for sig, verdict, enrichment, option_quote in ai_approved:
        vix = _resolve_live_vix_value(
            features=_sig_features.get(sig.ticker),
            default=(sig.vix_at_entry or 20.0),
        )
        try:
            macro_result = await macro_filter.check(
                current_regime,
                vix,
                sig.ticker,
                signal=sig,
                ai_recommendation=verdict.recommendation,
                ai_conviction=verdict.conviction,
                features=_sig_features.get(sig.ticker),
            )
        except TypeError as exc:
            if "unexpected keyword argument" not in str(exc):
                raise
            macro_result = await macro_filter.check(current_regime, vix, sig.ticker)
        macro_reason_code = str(getattr(macro_result, "reason_code", "") or "")
        if macro_result.allowed:
            if isinstance(sig.fingerprint, dict):
                sig.fingerprint["macro_size_multiplier"] = float(macro_result.size_multiplier)
                sig.fingerprint["macro_reason_code"] = macro_reason_code
                if macro_reason_code == "regime_restricted_allowed_reduced_size":
                    sig.fingerprint["crisis_restricted_mode_allowed"] = True
                    sig.fingerprint["crisis_restricted_time_stop_days"] = int(
                        settings.regime.crisis_reduced_time_stop_days
                    )
            logger.info(f"  MACRO OK: {sig.ticker} — size_mult={macro_result.size_multiplier}")
            _record_pipeline_pass(scan_summary, "passed_macro_filter")
            macro_passed.append(
                (sig, verdict, enrichment, macro_result.size_multiplier, option_quote)
            )
        else:
            logger.info(f"  MACRO BLOCK: {sig.ticker} — {macro_result.reason}")
            _record_hard_block(
                scan_summary,
                stage="macro_filter",
                reason=str(macro_result.reason or "macro block"),
                reason_code=macro_reason_code,
            )
            macro_blocked_items = scan_summary["macro_blocked"]
            assert isinstance(macro_blocked_items, list)
            macro_blocked_items.append(
                _build_learning_signal_item(
                    sig,
                    stage="macro_filter",
                    reason=str(macro_result.reason or "macro block"),
                    option_quote=option_quote,
                    reason_code=macro_reason_code,
                )
            )

    if not macro_passed:
        macro_skip_reason = (
            "Macro filter blocked all mechanically approved signals."
            if scan_summary.get("approval_mode") == "mechanical_options"
            else "Macro filter blocked all AI-approved signals."
        )
        logger.info("All signals blocked by macro filter — skipping cycle")
        await finalize_cycle(macro_skip_reason)
        await send_scan_summary(macro_skip_reason)
        return

    whale_passed = macro_passed
    if whale_engine.should_run_filter():
        logger.info("Step 8b: Running whale flow filter...")
        whale_passed = _apply_whale_filter_to_macro_passed(
            macro_passed,
            scan_summary=scan_summary,
            logger=logger,
        )
    else:
        logger.info("Step 8b: Whale engine/filter disabled — skipping")

    if not whale_passed:
        whale_skip_reason = (
            "Whale filter blocked all mechanically approved signals."
            if scan_summary.get("approval_mode") == "mechanical_options"
            else "Whale filter blocked all AI-approved signals."
        )
        logger.info("All signals blocked by whale filter — skipping cycle")
        await finalize_cycle(whale_skip_reason)
        await send_scan_summary(whale_skip_reason)
        return

    logger.info("Step 9: Portfolio construction...")
    account_value = (await execution_broker.get_account()).equity
    approved_for_constructor = [(sig, verdict) for sig, verdict, _, _, _ in whale_passed]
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
        await send_scan_summary("Execution disabled in off-hours test mode.")
        logger.info("=== Scan cycle complete ===")
        return

    logger.info("Step 10: Executing trades...")
    enrichment_lookup = {sig.ticker: enrichment for sig, _, enrichment, _, _ in whale_passed}
    preflight_option_quote_lookup = {
        sig.ticker: option_quote
        for sig, _, _, _, option_quote in whale_passed
        if option_quote is not None
    }
    cycle_option_premium_reserved = 0.0
    same_cycle_option_positions: list[OpenPosition] = []

    for alloc in allocations:
        sig = alloc.signal
        enrichment = enrichment_lookup.get(sig.ticker, {})
        try:
            current_price = (enrichment.get("price", 0.0) if enrichment else 0.0) or float(
                sig.fingerprint.get("snapshot_price", 0.0) or 0.0
            )
            _sig_is_reversal = bool(sig.fingerprint and sig.fingerprint.get("is_reversal_trade"))

            if settings.trade_mode == "stocks" and current_price > 0:
                snap_bid = float(sig.fingerprint.get("snapshot_bid") or 0.0)
                snap_ask = float(sig.fingerprint.get("snapshot_ask") or 0.0)
                if snap_bid > 0 and snap_ask > snap_bid:
                    spread_pct = (snap_ask - snap_bid) / current_price
                    max_spread = float(settings.trade_expression.max_stock_entry_spread_pct)
                    if spread_pct > max_spread:
                        logger.info(
                            "  SKIP %s: bid-ask spread %.2f%% > max %.2f%% (bid=%.2f ask=%.2f)",
                            sig.ticker,
                            spread_pct * 100,
                            max_spread * 100,
                            snap_bid,
                            snap_ask,
                        )
                        continue

                if deps.pre_execute_signal is not None:
                    allowed, reason = await deps.pre_execute_signal(sig, None)
                    if not allowed:
                        logger.info("  SKIP %s: %s", sig.ticker, reason)
                        continue
                    if reason:
                        logger.info("  Pre-execution check for %s: %s", sig.ticker, reason)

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

                await event_bus.publish(
                    EventType.TRADE_EXECUTED,
                    {
                        "ticker": sig.ticker,
                        "direction": sig.direction.name,
                        "option_type": "stock",
                        "contracts": shares,
                        "total_risk": risk_budget,
                        "ai_conviction": alloc.ai_conviction,
                    },
                )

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
                if option_quote is None:
                    option_quote = preflight_option_quote_lookup.get(sig.ticker)
                if not option_quote:
                    logger.warning(f"  SKIP {sig.ticker}: could not get live option quote")
                    contract_blocked_items = scan_summary["contract_blocked"]
                    assert isinstance(contract_blocked_items, list)
                    contract_blocked_items.append(
                        _build_learning_signal_item(
                            sig,
                            stage="contract_filter",
                            reason="could not get live option quote",
                        )
                    )
                    _record_hard_block(
                        scan_summary,
                        stage="contract_filter",
                        reason="could not get live option quote",
                    )
                    continue
                if not bool(sig.fingerprint.get("contract_filter_passed")):
                    _record_pipeline_pass(scan_summary, "passed_contract_filter")
                    sig.fingerprint["contract_filter_passed"] = True

                _hv20 = float(sig.fingerprint.get("hv_20") or 0.0)
                _quote_iv = float(getattr(option_quote, "implied_vol", 0.0) or 0.0)
                if _iv_is_too_expensive(_quote_iv, _hv20):
                    logger.info(
                        "  SKIP %s: IV too expensive (IV=%.0f%% > %.1fx HV20=%.0f%%)",
                        sig.ticker,
                        _quote_iv * 100,
                        _MAX_IV_OVER_HV,
                        _hv20 * 100,
                    )
                    contract_blocked_items = scan_summary["contract_blocked"]
                    assert isinstance(contract_blocked_items, list)
                    contract_blocked_items.append(
                        _build_learning_signal_item(
                            sig,
                            stage="contract_filter",
                            reason=(
                                f"IV too expensive: {_quote_iv:.0%} > "
                                f"{_MAX_IV_OVER_HV}x HV20 ({_hv20:.0%})"
                            ),
                            option_quote=option_quote,
                        )
                    )
                    _record_hard_block(
                        scan_summary,
                        stage="contract_filter",
                        reason=(
                            f"IV too expensive: {_quote_iv:.0%} > "
                            f"{_MAX_IV_OVER_HV}x HV20 ({_hv20:.0%})"
                        ),
                    )
                    continue

                _exec_spread_pct = float(getattr(option_quote, "spread_pct", 0.0) or 0.0)
                if _first_bar_wide_spread_no_flow(sig.fingerprint, _exec_spread_pct):
                    logger.info(
                        "  SKIP %s: first_bar entry with wide spread (%.1f%%) requires "
                        "flow confirmation",
                        sig.ticker,
                        _exec_spread_pct * 100,
                    )
                    contract_blocked_items = scan_summary["contract_blocked"]
                    assert isinstance(contract_blocked_items, list)
                    contract_blocked_items.append(
                        _build_learning_signal_item(
                            sig,
                            stage="contract_filter",
                            reason="first_bar_wide_spread_no_flow",
                            option_quote=option_quote,
                        )
                    )
                    _record_hard_block(
                        scan_summary,
                        stage="contract_filter",
                        reason="first_bar_wide_spread_no_flow",
                    )
                    continue

                # DTE bounds are enforced by OptionsModePolicy at contract
                # selection time (policy.min_dte / policy.max_dte). The previous
                # entry_dte_floor filter was a duplicate setting and was removed
                # in favor of the single policy source of truth.

                if deps.pre_execute_signal is not None:
                    allowed, reason = await deps.pre_execute_signal(sig, option_quote)
                    if not allowed:
                        logger.info("  SKIP %s: %s", sig.ticker, reason)
                        _record_hard_block(
                            scan_summary,
                            stage="pre_execute_hook",
                            reason=str(reason),
                        )
                        continue
                    if reason:
                        logger.info("  Pre-execution check for %s: %s", sig.ticker, reason)

                regime_mult = regime_classifier.get_position_size_multiplier()
                # Use a reduced multiplier for reversal/counter-trend trades.
                if _sig_is_reversal and active_options_policy is not None:
                    _mode_mult = active_options_policy.reversal_position_size_multiplier
                else:
                    _mode_mult = _resolve_active_options_position_size_multiplier(options_policy)

                # HTF bias penalty folds into mode_multiplier so it shows in the
                # combined_multiplier audit trail without adding a new parameter.
                _htf_aligned = bool(sig.fingerprint.get("htf_bias_aligned", True))
                if not _htf_aligned:
                    _mode_mult *= settings.sizing_cascade.htf_bias_penalty

                _whale_size_boost = float(
                    sig.fingerprint.get("whale_size_boost_multiplier", 1.0) or 1.0
                )
                if _whale_size_boost > 1.0:
                    _mode_mult *= _whale_size_boost
                    logger.info(
                        "  %s: whale paper size boost ×%.2f (score=%s)",
                        sig.ticker,
                        _whale_size_boost,
                        sig.fingerprint.get("whale_trade_score", 0),
                    )

                _recovery_probe_mult = float(
                    sig.fingerprint.get("recovery_probe_size_multiplier", 1.0) or 1.0
                )
                if sig.fingerprint.get("recovery_probe_active") and _recovery_probe_mult < 1.0:
                    _mode_mult *= _recovery_probe_mult
                    logger.info(
                        "  %s: recovery probe size reduction ×%.2f (override=%s)",
                        sig.ticker,
                        _recovery_probe_mult,
                        sig.fingerprint.get("flow_primary_override_used", "none"),
                    )

                _thesis_size_mult = float(sig.fingerprint.get("thesis_size_multiplier", 1.0) or 1.0)
                if _thesis_size_mult < 1.0:
                    _mode_mult *= _thesis_size_mult
                    logger.info(
                        "  %s: setup size reduction ×%.2f (%s)",
                        sig.ticker,
                        _thesis_size_mult,
                        str(
                            sig.fingerprint.get("dealer_tape_setup_type")
                            or _resolve_signal_thesis_source(sig)
                        ),
                    )

                # Cascade: VIX-based penalty and confirmation-timing penalty.
                # These are independent risk dimensions and stack multiplicatively.
                _cascade = settings.sizing_cascade
                _vix_val = _resolve_live_vix_value(
                    features=_features_lookup.get(sig.ticker),
                    default=(sig.vix_at_entry or 20.0),
                )
                _vix_mult = (
                    _cascade.vix_multiplier_high if _vix_val >= _cascade.vix_high_threshold else 1.0
                )
                _bse_raw = sig.fingerprint.get("bars_since_event")
                _bse = int(_bse_raw) if _bse_raw is not None else -1
                _paper_aggressive_options = is_aggressive_paper_options_mode(settings_obj=settings)
                if _bse == 0:
                    _confirm_mult = _cascade.confirmation_mult_bar0
                    if _paper_aggressive_options:
                        _confirm_mult = max(
                            _confirm_mult,
                            _cascade.paper_aggressive_confirmation_mult_bar0,
                        )
                elif _bse == 1:
                    _confirm_mult = _cascade.confirmation_mult_bar1
                else:
                    _confirm_mult = 1.0
                _session_regime_mult = resolve_intraday_session_regime_size_multiplier(
                    regime_label=session_regime.label,
                    _option_type=sig.option_type,
                )
                sig.fingerprint["intraday_session_regime_size_multiplier"] = _session_regime_mult

                # HMC lane sizing reduction (I7). When the freshness gate admitted
                # via HMC, hmc_size_multiplier is set to cfg.high_momentum_continuation_size_multiplier
                # (default 0.5). For all other entry lanes it is 1.0 (no-op).
                # The late-CALL high-RV chop override (chg-2026-05-05) carries its
                # own multiplier in late_high_rv_chop_size_multiplier — composed
                # multiplicatively here so both lanes can apply if the same trade
                # qualifies (in practice they are mutually exclusive paths).
                _lane_mult = float(sig.fingerprint.get("hmc_size_multiplier", 1.0) or 1.0)
                _lane_mult *= float(
                    sig.fingerprint.get("late_high_rv_chop_size_multiplier", 1.0) or 1.0
                )

                size_result = calculate_position_size(
                    account_value=account_value,
                    entry_price=option_quote.ask,
                    stop_price=option_quote.ask * (1 - settings.options.premium_decay_stop_pct),
                    spread_cost=option_quote.ask - option_quote.bid,
                    regime_multiplier=regime_mult,
                    max_risk_pct=active_options_policy.max_risk_per_trade_pct,
                    risk_budget_override=alloc.allocated_risk_budget,
                    streak_multiplier=1.0,
                    drawdown_multiplier=1.0,
                    mode_multiplier=_mode_mult,
                    leg="options_entry",
                    vix_multiplier=_vix_mult,
                    confirmation_multiplier=_confirm_mult,
                    session_regime_multiplier=_session_regime_mult,
                    lane_multiplier=_lane_mult,
                    allow_minimum_one_contract=is_aggressive_paper_options_mode(
                        settings_obj=settings
                    ),
                )
                if _vix_mult < 1.0 or _confirm_mult < 1.0 or _session_regime_mult < 1.0:
                    logger.info(
                        "  %s: cascade size penalty — VIX=%.1f (×%.2f), bse=%d (×%.2f), "
                        "session=%s (×%.2f), HTF=%s (×%.2f) → %d contracts",
                        sig.ticker,
                        _vix_val,
                        _vix_mult,
                        _bse,
                        _confirm_mult,
                        session_regime.label,
                        _session_regime_mult,
                        "aligned" if _htf_aligned else "misaligned",
                        1.0 if _htf_aligned else settings.sizing_cascade.htf_bias_penalty,
                        size_result.contracts,
                    )
                if size_result.minimum_contract_floor_used:
                    logger.info(
                        "  %s: minimum 1-contract floor applied after cascade penalties "
                        "(budget=$%.0f, risk/contract=$%.0f, combined=%.2f)",
                        sig.ticker,
                        size_result.risk_budget,
                        size_result.risk_per_contract,
                        size_result.combined_multiplier,
                    )

                if size_result.contracts <= 0:
                    size_reason = getattr(size_result, "reason", None)
                    reason_suffix = f" ({size_reason})" if size_reason else ""
                    logger.info(
                        f"  SKIP {sig.ticker}: position sizer returned 0 contracts{reason_suffix}"
                    )
                    _record_hard_block(
                        scan_summary,
                        stage="portfolio_risk",
                        reason="position sizer returned 0 contracts",
                    )
                    continue

                premium_ok, premium_reason = max_premium_check(
                    contracts=size_result.contracts,
                    entry_price=option_quote.ask,
                    account_value=account_value,
                )
                if not premium_ok:
                    logger.info("  SKIP %s: %s", sig.ticker, premium_reason)
                    _record_hard_block(
                        scan_summary,
                        stage="premium_cap",
                        reason=str(premium_reason),
                    )
                    continue
                max_total_premium = account_value * settings.risk.max_premium_at_risk_pct
                premium_headroom = (
                    max_total_premium - current_live_option_premium - cycle_option_premium_reserved
                )
                if premium_headroom <= 0:
                    logger.info(
                        "  SKIP %s: no premium headroom (used $%.0f of $%.0f cap)",
                        sig.ticker,
                        current_live_option_premium + cycle_option_premium_reserved,
                        max_total_premium,
                    )
                    _record_hard_block(
                        scan_summary,
                        stage="premium_cap",
                        reason=(
                            f"no premium headroom (used "
                            f"${current_live_option_premium + cycle_option_premium_reserved:.0f} "
                            f"of ${max_total_premium:.0f} cap)"
                        ),
                    )
                    continue
                contracts_for_execution = size_result.contracts
                proposed_premium = contracts_for_execution * option_quote.ask * OPTIONS_MULTIPLIER
                if proposed_premium > premium_headroom:
                    contracts_for_execution = max(
                        0, math.floor(premium_headroom / (option_quote.ask * OPTIONS_MULTIPLIER))
                    )
                    if contracts_for_execution <= 0:
                        logger.info(
                            "  SKIP %s: headroom $%.0f too small for 1 contract at $%.2f",
                            sig.ticker,
                            premium_headroom,
                            option_quote.ask,
                        )
                        _record_hard_block(
                            scan_summary,
                            stage="premium_cap",
                            reason=(
                                f"headroom ${premium_headroom:.0f} too small for "
                                f"1 contract at ${option_quote.ask:.2f}"
                            ),
                        )
                        continue
                    logger.info(
                        "  TRIM %s: reduced from %d to %d contracts to fit $%.0f headroom",
                        sig.ticker,
                        size_result.contracts,
                        contracts_for_execution,
                        premium_headroom,
                    )
                    proposed_premium = (
                        contracts_for_execution * option_quote.ask * OPTIONS_MULTIPLIER
                    )

                _sig_features_now = _features_lookup.get(sig.ticker, {}) or {}
                option_economics = _compute_option_economics_metrics(
                    ask=float(option_quote.ask or 0.0),
                    bid=float(option_quote.bid or 0.0),
                    dte=int(option_quote.dte),
                    implied_vol=float(getattr(option_quote, "implied_vol", 0.0) or 0.0),
                    hv_20=float(sig.fingerprint.get("hv_20", 0.0) or 0.0),
                    delta=float(getattr(option_quote, "delta", 0.0) or 0.0),
                    gamma=float(getattr(option_quote, "gamma", 0.0) or 0.0),
                    theta=float(getattr(option_quote, "theta", 0.0) or 0.0),
                    underlying_price=float(
                        getattr(option_quote, "underlying_price", current_price) or current_price
                    ),
                    atr_14=(
                        float(_sig_features_now.get("atr_14", 0.0) or 0.0)
                        if _sig_features_now
                        else 0.0
                    ),
                )
                ev_veto_reason = _veto_reason_for_option_economics(option_economics)
                _record_option_economics_metrics(sig, option_economics, veto_reason=ev_veto_reason)
                if ev_veto_reason is not None:
                    logger.info("  SKIP %s: %s", sig.ticker, ev_veto_reason)
                    ev_veto_blocked_items = scan_summary["ev_veto_blocked"]
                    assert isinstance(ev_veto_blocked_items, list)
                    ev_veto_blocked_items.append(
                        _build_learning_signal_item(
                            sig,
                            stage="ev_veto",
                            reason=str(ev_veto_reason),
                            option_quote=option_quote,
                        )
                    )
                    _record_hard_block(
                        scan_summary,
                        stage="ev_veto",
                        reason=str(ev_veto_reason),
                    )
                    continue
                _record_pipeline_pass(scan_summary, "passed_ev_veto")

                # Step 10 is the exact-size enforcement pass for option-book risk.
                # Rebuild exposure from the selected live quote and final planned
                # contract count so the execution path can block concentrated trades
                # that were intentionally allowed through the normalized Step 4 screen.
                candidate_exposure = _build_candidate_option_exposure(
                    signal=sig,
                    option_quote=option_quote,
                    contracts=contracts_for_execution,
                )
                option_check_positions = await _build_option_exposure_portfolio_positions(
                    base_positions=normalized_portfolio_positions,
                    live_broker_positions=live_broker_positions,
                    additional_option_positions=same_cycle_option_positions,
                )
                portfolio_risk.update_positions(option_check_positions)
                exposure_check = portfolio_risk.check_new_entry(
                    ticker=sig.ticker,
                    gics_sector=str(sig.fingerprint.get("gics_sector", "") or "Unknown"),
                    beta=float(sig.fingerprint.get("beta", 1.0) or 1.0),
                    asset_class="option",
                    candidate_option_exposure=candidate_exposure,
                    account_value=float(account_value),
                    fail_closed_on_missing_option_greeks=True,
                )
                if not exposure_check.allowed:
                    logger.info(
                        "  SKIP %s: %s",
                        sig.ticker,
                        exposure_check.reason,
                    )
                    _record_hard_block(
                        scan_summary,
                        stage="portfolio_risk",
                        reason=str(exposure_check.reason),
                    )
                    continue
                _record_pipeline_pass(scan_summary, "passed_portfolio_risk")

                order_result = await execution_service.execute(
                    ExecutionIntent(
                        signal=sig,
                        asset_class="option",
                        quantity=contracts_for_execution,
                        current_price=current_price,
                        option_quote=option_quote,
                        risk_budget=size_result.risk_budget,
                        ai_conviction=alloc.ai_conviction,
                        allocation_reason=alloc.reason,
                        leg="options_entry",
                        portfolio_greek_snapshot=exposure_check.portfolio_greek_snapshot,
                        candidate_option_exposure=candidate_exposure,
                        post_trade_portfolio_greek_snapshot=(
                            exposure_check.post_trade_portfolio_greek_snapshot
                        ),
                    )
                )

            if order_result.success:
                scan_summary["trades_executed"] = int(scan_summary["trades_executed"]) + 1
                _record_pipeline_pass(scan_summary, "executed")
                if settings.trade_mode == "options":
                    cycle_option_premium_reserved += max(
                        0.0,
                        float(order_result.contracts or 0)
                        * float(order_result.fill_price or 0.0)
                        * OPTIONS_MULTIPLIER,
                    )
                    if order_result.contracts > 0:
                        filled_exposure = build_option_exposure(
                            ticker=sig.ticker,
                            expiry=option_quote.expiry,
                            contracts=int(order_result.contracts),
                            entry_price=float(order_result.fill_price or option_quote.ask or 0.0),
                            underlying_price=float(
                                getattr(option_quote, "underlying_price", current_price)
                                or current_price
                            ),
                            delta=getattr(option_quote, "delta", None),
                            gamma=getattr(option_quote, "gamma", None),
                            theta=getattr(option_quote, "theta", None),
                            vega=getattr(option_quote, "vega", None),
                            position_sign=(1 if sig.direction == Direction.LONG else -1),
                            missing_fields=candidate_exposure.missing_fields,
                        )
                        same_cycle_option_positions.append(
                            _open_position_from_option_exposure(
                                signal=sig,
                                contracts=int(order_result.contracts),
                                exposure=filled_exposure,
                            )
                        )
                logger.info(
                    f"  FILLED: {sig.ticker} x{order_result.contracts} @ ${order_result.fill_price:.2f} "
                    f"({order_result.action_taken}) — trade_id={order_result.trade_id}"
                )
                if _sig_is_reversal:
                    scan_summary["reversal_trades_executed"] = (
                        int(scan_summary["reversal_trades_executed"]) + 1
                    )
                if _sig_is_reversal and _direction_decision is not None:
                    _ri = _direction_decision.reversal_info
                    await telegram_alerter.send_message(
                        f"[REVERSAL] {sig.ticker} "
                        f"{sig.option_type.value if sig.option_type else ''} "
                        f"x{order_result.contracts} @ ${order_result.fill_price:.2f}\n"
                        f"Type: {_ri.reversal_type} | Strength: {_ri.strength:.0%}\n"
                        f"Signals: {', '.join(_ri.signals)}\n"
                        f"TP: +20% | SL: -12% | Size: 40% normal",
                        "reversal_fill",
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
    await send_scan_summary(None if allocations else "No trades were allocated for execution.")

    logger.info("=== Scan cycle complete ===")
