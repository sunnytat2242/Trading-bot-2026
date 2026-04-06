from __future__ import annotations

import logging
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from config.settings import settings
from engines.options.models import INDEX_ETF_TICKERS
from services.uw_parsers import (
    coerce_bool as _coerce_bool,
)
from services.uw_parsers import (
    coerce_float as _coerce_float,
)
from services.uw_parsers import (
    extract_ticker,
)
from services.uw_parsers import (
    normalize_text as _normalize_text,
)
from services.uw_parsers import (
    parse_timestamp as _parse_timestamp,
)
from strategy.whale_filter import infer_opening_signal

logger = logging.getLogger(__name__)

ET = ZoneInfo("US/Eastern")
_FRESH_MINUTES = 60.0
_AGING_MINUTES = 240.0
_REGULAR_SESSION_AGING_MINUTES = 18 * 60.0
_STALE_IGNORE_MINUTES = 12 * 60.0
_GROUP_WINDOW_MINUTES = 3.0
_INDEX_MACRO_PROXY_TICKERS = frozenset({"SPX", "SPXW", "SPY", "QQQ"}) | frozenset(INDEX_ETF_TICKERS)


def _resolve_trade_time(row: dict[str, Any]) -> datetime | None:
    for field in ("created_at", "trade_time", "executed_at", "updated_at", "timestamp"):
        parsed = _parse_timestamp(row.get(field))
        if parsed is not None:
            return parsed
    logger.info("[UW_NORMALIZE] Missing usable trade timestamp for %s", extract_ticker(row) or "?")
    return None


def _resolve_side(row: dict[str, Any]) -> str:
    explicit = _normalize_text(row.get("side"))
    if explicit in {"ask", "bid", "mid"}:
        return explicit
    ask_premium = _coerce_float(row.get("total_ask_side_prem")) or 0.0
    bid_premium = _coerce_float(row.get("total_bid_side_prem")) or 0.0
    mid_premium = _coerce_float(row.get("total_mid_side_prem")) or 0.0
    if ask_premium > max(bid_premium, mid_premium):
        return "ask"
    if bid_premium > max(ask_premium, mid_premium):
        return "bid"
    return "mid"


def _resolve_session_label(trade_time: datetime | None) -> str:
    if trade_time is None:
        return "unknown"
    ts_et = trade_time.astimezone(ET)
    if ts_et.weekday() >= 5:
        return "off_hours"
    current = ts_et.time()
    if current < time(9, 30):
        return "premarket"
    if current >= time(16, 0):
        return "postmarket"
    return "regular"


def _classify_execution_quality(side: str) -> str:
    if side == "ask":
        return "ask_aggressive"
    if side == "bid":
        return "bid_aggressive"
    if side == "mid":
        return "mid"
    return "mixed"


def _resolve_bias(*, option_type: str, side: str) -> str:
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


def _classify_vol_oi_quality(volume_oi_ratio: float | None) -> str:
    if volume_oi_ratio is None:
        return "unknown"
    if volume_oi_ratio >= 2.0:
        return "strong"
    if volume_oi_ratio >= 1.2:
        return "supported"
    return "weak"


def _classify_recency_bucket(age_minutes: float | None, *, session_label: str | None = None) -> str:
    if age_minutes is None:
        return "unknown"
    if age_minutes <= _FRESH_MINUTES:
        return "fresh"
    aging_limit = _REGULAR_SESSION_AGING_MINUTES if session_label == "regular" else _AGING_MINUTES
    if age_minutes <= aging_limit:
        return "aging"
    return "stale"


def _uses_index_session_weight(index_macro_proxy: bool, session_label: str | None) -> bool:
    return bool(index_macro_proxy) and session_label in {"premarket", "postmarket", "off_hours"}


def _classify_opening_confidence(
    *,
    row: dict[str, Any],
    opening_signal: bool,
    volume_oi_ratio: float | None,
    side: str,
) -> str:
    explicit_opening = _coerce_bool(row.get("all_opening_trades"))
    if explicit_opening is True:
        return "opening_confirmed" if side == "ask" else "likely_opening"
    if opening_signal:
        if side != "ask":
            return "unclear"
        if (volume_oi_ratio or 0.0) >= 2.0 and side == "ask":
            return "opening_confirmed"
        return "likely_opening"
    if side in {"mid", "bid"} or (volume_oi_ratio or 0.0) <= 1.0:
        return "likely_closing"
    return "unclear"


def _resolve_market_tide_direction(rows: list[dict[str, Any]] | None) -> str:
    if not rows:
        return "unavailable"
    directional_samples: list[str] = []
    for row in rows[-2:]:
        net_call = _coerce_float(row.get("net_call_premium")) or 0.0
        net_put = _coerce_float(row.get("net_put_premium")) or 0.0
        net_premium = net_call + net_put
        total = abs(net_call) + abs(net_put)
        if total <= 1e-9:
            continue
        if abs(net_premium) / total < 0.10:
            continue
        directional_samples.append("bullish" if net_premium > 0 else "bearish")
    if not directional_samples:
        return "neutral"
    if len(set(directional_samples)) != 1:
        return "mixed"
    return directional_samples[-1]


def _classify_market_tide_alignment(*, dominant_bias: str, market_tide_direction: str) -> str:
    if market_tide_direction == "unavailable":
        return "unavailable"
    if dominant_bias == "mixed" or market_tide_direction in {"neutral", "mixed"}:
        return "neutral"
    return "supportive" if dominant_bias == market_tide_direction else "contradictory"


def normalize_uw_trade(
    row: dict[str, Any],
    *,
    render_time: datetime | None = None,
    report_window_start: datetime | None = None,
    report_window_end: datetime | None = None,
) -> dict[str, Any]:
    symbol = extract_ticker(row)
    trade_time = _resolve_trade_time(row)
    trade_time_et = trade_time.astimezone(ET) if trade_time is not None else None
    age_minutes: float | None = None
    if trade_time is not None and render_time is not None:
        age_minutes = max(
            (render_time.astimezone(UTC) - trade_time.astimezone(UTC)).total_seconds() / 60.0,
            0.0,
        )
    in_claimed_window: bool | None = None
    if trade_time is not None and report_window_start is not None and report_window_end is not None:
        in_claimed_window = report_window_start <= trade_time <= report_window_end
        if not in_claimed_window:
            logger.info(
                "[UW_NORMALIZE] Trade %s outside claimed window %s-%s",
                symbol or "?",
                report_window_start.astimezone(ET).strftime("%H:%M"),
                report_window_end.astimezone(ET).strftime("%H:%M"),
            )

    side = _resolve_side(row)
    execution_quality = _classify_execution_quality(side)
    option_type = _normalize_text(row.get("type"))
    bias = _resolve_bias(option_type=option_type, side=side)
    total_premium = _coerce_float(row.get("total_premium")) or 0.0
    ask_premium = _coerce_float(row.get("total_ask_side_prem"))
    bid_premium = _coerce_float(row.get("total_bid_side_prem"))
    mid_premium = _coerce_float(row.get("total_mid_side_prem"))
    if ask_premium is None and side == "ask":
        ask_premium = total_premium
    if bid_premium is None and side == "bid":
        bid_premium = total_premium
    if mid_premium is None and side == "mid":
        mid_premium = total_premium
    ask_premium = ask_premium or 0.0
    bid_premium = bid_premium or 0.0
    mid_premium = mid_premium or 0.0
    volume_oi_ratio = _coerce_float(row.get("volume_oi_ratio"))
    if volume_oi_ratio is None:
        volume = _coerce_float(row.get("volume")) or 0.0
        open_interest = _coerce_float(row.get("open_interest")) or 0.0
        if volume > 0.0 and open_interest > 0.0:
            volume_oi_ratio = volume / open_interest
    opening_signal = infer_opening_signal(row)
    opening_confidence = _classify_opening_confidence(
        row=row,
        opening_signal=opening_signal,
        volume_oi_ratio=volume_oi_ratio,
        side=side,
    )
    session_label = _resolve_session_label(trade_time)
    index_macro_proxy = symbol in _INDEX_MACRO_PROXY_TICKERS
    recency_bucket = _classify_recency_bucket(
        age_minutes,
        session_label=(
            "regular"
            if _uses_index_session_weight(index_macro_proxy, session_label)
            else session_label
        ),
    )
    multileg_heavy = bool(
        _coerce_bool(row.get("has_multileg")) or _coerce_bool(row.get("is_multileg"))
    )
    likely_closing_flow = opening_confidence == "likely_closing"
    hedge_like = likely_closing_flow or (
        index_macro_proxy and execution_quality != "ask_aggressive"
    )
    vol_oi_quality_label = _classify_vol_oi_quality(volume_oi_ratio)

    caution_flags: list[str] = []
    reasons: list[str] = []
    if trade_time_et is None:
        caution_flags.append("missing_trade_timestamp")
    if in_claimed_window is False:
        caution_flags.append("outside_claimed_window")
    if session_label in {"premarket", "postmarket", "off_hours"}:
        caution_flags.append(f"{session_label}_context")
    if recency_bucket == "stale":
        caution_flags.append("stale_flow")
    if execution_quality == "mid":
        caution_flags.append("mid_execution")
    elif execution_quality == "bid_aggressive":
        caution_flags.append("bid_aggressive_execution")
    if likely_closing_flow:
        caution_flags.append("likely_closing_flow")
    if multileg_heavy:
        caution_flags.append("multileg_heavy")
    if index_macro_proxy:
        caution_flags.append("index_macro_proxy")

    if bias != "mixed":
        reasons.append(f"{bias}_flow")
    if opening_confidence == "opening_confirmed":
        reasons.append("opening_confirmed")
    elif opening_confidence == "likely_opening":
        reasons.append("likely_opening")
    if vol_oi_quality_label in {"strong", "supported"}:
        reasons.append(f"vol_oi_{vol_oi_quality_label}")

    directional_confidence = "low"
    usage_mode = "display_only"
    if total_premium <= 0.0 or not symbol:
        directional_confidence = "context_only"
        usage_mode = "ignore"
    elif recency_bucket == "stale":
        directional_confidence = "context_only"
        usage_mode = "ignore" if (age_minutes or 0.0) > _STALE_IGNORE_MINUTES else "display_only"
    elif likely_closing_flow or multileg_heavy:
        directional_confidence = "context_only"
        usage_mode = "display_only"
    elif index_macro_proxy and execution_quality != "ask_aggressive":
        directional_confidence = "context_only"
        usage_mode = "display_only"
    elif session_label in {"premarket", "postmarket", "off_hours"} and not index_macro_proxy:
        directional_confidence = "low"
        usage_mode = "prep_context_only"
    elif bias == "mixed":
        directional_confidence = "low"
        usage_mode = "display_only"
    elif (
        execution_quality == "ask_aggressive"
        and opening_confidence in {"opening_confirmed", "likely_opening"}
        and vol_oi_quality_label in {"strong", "supported"}
        and recency_bucket in {"fresh", "aging"}
    ):
        directional_confidence = "high" if recency_bucket == "fresh" else "medium"
        usage_mode = "ranking_tiebreak_only"
    else:
        directional_confidence = "medium" if execution_quality == "ask_aggressive" else "low"
        usage_mode = "prep_context_only" if directional_confidence == "medium" else "display_only"

    structure_confidence = "single_leg_clean"
    if multileg_heavy:
        structure_confidence = "multileg_heavy"
    elif hedge_like:
        structure_confidence = "hedge_like"

    return {
        "symbol": symbol,
        "ticker": symbol,
        "trade_time_et": trade_time_et.isoformat() if trade_time_et is not None else None,
        "trade_date_et": trade_time_et.date().isoformat() if trade_time_et is not None else None,
        "report_window_start": report_window_start.astimezone(ET).isoformat()
        if report_window_start is not None
        else None,
        "report_window_end": report_window_end.astimezone(ET).isoformat()
        if report_window_end is not None
        else None,
        "age_minutes_at_render": round(age_minutes, 2) if age_minutes is not None else None,
        "session_label": session_label,
        "in_claimed_window": in_claimed_window,
        "dominant_side": side,
        "execution_quality": execution_quality,
        "bullish_bearish_bias": bias,
        "repeat_same_direction_count": 1 if bias != "mixed" else 0,
        "ask_side_bias_ratio": round(ask_premium / total_premium, 4) if total_premium > 0 else None,
        "opening_confidence": opening_confidence,
        "recency_bucket": recency_bucket,
        "multileg_heavy": multileg_heavy,
        "possible_paired_structure": False,
        "hedge_like": hedge_like,
        "index_macro_proxy": index_macro_proxy,
        "structure_confidence": structure_confidence,
        "vol_oi_quality_label": vol_oi_quality_label,
        "directional_confidence": directional_confidence,
        "usage_mode": usage_mode,
        "reasons": reasons,
        "caution_flags": caution_flags,
        "premium_total": round(total_premium, 2),
        "ask_premium": round(ask_premium, 2),
        "bid_premium": round(bid_premium, 2),
        "mid_premium": round(mid_premium, 2),
        "call_premium": round(total_premium, 2) if option_type == "call" else 0.0,
        "put_premium": round(total_premium, 2) if option_type == "put" else 0.0,
        "volume_oi_ratio": round(volume_oi_ratio, 4) if volume_oi_ratio is not None else None,
        "opening_signal": bool(opening_signal),
        "likely_closing_flow": likely_closing_flow,
        "top_contract_type": option_type.upper() if option_type else "?",
        "top_contract_expiry": str(row.get("expiry") or row.get("expiration") or "?"),
        "top_contract_strike": str(row.get("strike") or row.get("strike_price") or "?"),
        "raw_row": row,
    }


def filter_latest_relevant_uw_rows(
    rows: list[dict[str, Any]] | None,
    *,
    render_time: datetime | None,
    max_age_minutes: float,
    require_in_window: bool = False,
    report_window_start: datetime | None = None,
    report_window_end: datetime | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    if not isinstance(rows, list) or not rows:
        return [], {"stale_dropped": 0, "undated_dropped": 0, "window_dropped": 0}

    max_alert_age = timedelta(minutes=max_age_minutes) if max_age_minutes > 0 else None
    kept: list[dict[str, Any]] = []
    stale_dropped = 0
    undated_dropped = 0
    window_dropped = 0

    for row in rows:
        if not isinstance(row, dict):
            continue
        trade_time = _resolve_trade_time(row)
        if max_alert_age is not None:
            if trade_time is None or render_time is None:
                undated_dropped += 1
                continue
            if render_time.astimezone(UTC) - trade_time.astimezone(UTC) > max_alert_age:
                stale_dropped += 1
                continue
        if (
            require_in_window
            and trade_time is not None
            and report_window_start is not None
            and report_window_end is not None
        ):
            if not (report_window_start <= trade_time <= report_window_end):
                window_dropped += 1
                continue
        elif require_in_window and trade_time is None:
            window_dropped += 1
            continue
        kept.append(row)

    if stale_dropped or undated_dropped or window_dropped:
        logger.info(
            "[UW_NORMALIZE] latest-relevant filter dropped stale=%s undated=%s window=%s (max_age=%sm require_in_window=%s)",
            stale_dropped,
            undated_dropped,
            window_dropped,
            int(round(max_age_minutes)),
            require_in_window,
        )
    return kept, {
        "stale_dropped": stale_dropped,
        "undated_dropped": undated_dropped,
        "window_dropped": window_dropped,
    }


def _cluster_rows(rows: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    clusters: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    current_symbol = ""
    current_expiry = ""
    current_time: datetime | None = None
    for row in rows:
        row_symbol = extract_ticker(row, include_symbol_field=True)
        row_expiry = str(row.get("top_contract_expiry") or "?")
        trade_time = (
            _parse_timestamp(row.get("trade_time_et")) if row.get("trade_time_et") else None
        )
        if not current:
            current = [row]
            current_symbol = row_symbol
            current_expiry = row_expiry
            current_time = trade_time
            continue
        same_symbol = row_symbol == current_symbol
        same_expiry = row_expiry == current_expiry
        near_in_time = (
            trade_time is not None
            and current_time is not None
            and abs((trade_time - current_time).total_seconds()) <= (_GROUP_WINDOW_MINUTES * 60.0)
        )
        if (
            same_symbol
            and same_expiry
            and (near_in_time or trade_time is None or current_time is None)
        ):
            current.append(row)
            if trade_time is not None and (current_time is None or trade_time > current_time):
                current_time = trade_time
            continue
        clusters.append(current)
        current = [row]
        current_symbol = row_symbol
        current_expiry = row_expiry
        current_time = trade_time
    if current:
        clusters.append(current)
    return clusters


def _build_context_score(
    *,
    premium_total: float,
    repeat_same_direction_count: int,
    execution_quality: str,
    opening_confidence: str,
    vol_oi_quality_label: str,
    recency_bucket: str,
    session_label: str,
    market_tide_alignment: str,
    structure_confidence: str,
    index_macro_proxy: bool,
) -> tuple[int, dict[str, float]]:
    components: dict[str, float] = {"base": 30.0}
    strong_premium = max(float(settings.uw.flow_strong_premium), 1.0)
    premium_ratio = min(max(premium_total / strong_premium, 0.0), 6.0)
    components["premium_strength"] = round(min(10.0, premium_ratio * 1.8), 2)
    components["repeat_direction"] = round(min(repeat_same_direction_count, 4) * 2.0, 2)
    components["execution_quality"] = {
        "ask_aggressive": 5.0,
        "mid": -4.0,
        "bid_aggressive": -6.0,
        "mixed": -2.0,
    }.get(execution_quality, -2.0)
    components["opening_confidence"] = {
        "opening_confirmed": 7.0,
        "likely_opening": 3.0,
        "unclear": -2.0,
        "likely_closing": -8.0,
    }.get(opening_confidence, -2.0)
    components["vol_oi_quality"] = {
        "strong": 5.0,
        "supported": 2.0,
        "weak": -6.0,
        "unknown": -2.0,
    }.get(vol_oi_quality_label, -2.0)
    components["recency"] = {
        "fresh": 6.0,
        "aging": 2.0,
        "stale": -8.0,
        "unknown": -3.0,
    }.get(recency_bucket, -3.0)
    session_context_label = (
        "regular_confirmed"
        if index_macro_proxy
        and session_label in {"premarket_only", "postmarket_only", "mixed_off_hours"}
        else session_label
    )
    components["session_context"] = {
        "regular_confirmed": 7.0,
        "mixed_with_regular": 3.0,
        "premarket_only": -6.0,
        "postmarket_only": -8.0,
        "mixed_off_hours": -4.0,
        "unknown": -2.0,
    }.get(session_context_label, -2.0)
    components["market_tide"] = {
        "supportive": 3.0,
        "neutral": 0.0,
        "contradictory": -3.0,
        "unavailable": 0.0,
    }.get(market_tide_alignment, 0.0)
    components["structure"] = {
        "single_leg_clean": 0.0,
        "possible_paired_structure": -8.0,
        "multileg_heavy": -10.0,
        "hedge_like": -8.0,
    }.get(structure_confidence, -4.0)
    score = max(0, min(100, int(round(sum(components.values())))))
    return score, components


def determine_uw_usage_mode(context: dict[str, Any]) -> str:
    if context.get("usage_mode"):
        return str(context["usage_mode"])
    if context.get("recency_bucket") == "stale":
        return "display_only"
    if context.get("structure_confidence") != "single_leg_clean":
        return "display_only"
    if context.get("session_label") in {
        "premarket_only",
        "postmarket_only",
        "mixed_off_hours",
    } and not context.get("index_macro_proxy"):
        return "prep_context_only"
    if context.get("directional_confidence") in {"high", "medium"}:
        return "ranking_tiebreak_only"
    return "display_only"


def render_uw_reasons(context: dict[str, Any]) -> tuple[list[str], list[str]]:
    reasons = list(context.get("reasons") or [])
    caution_flags = list(context.get("caution_flags") or [])
    if context.get("market_tide_alignment") == "supportive":
        reasons.append("tide_aligned")
    elif context.get("market_tide_alignment") == "contradictory":
        caution_flags.append("tide_contradictory")
    if context.get("possible_paired_structure"):
        caution_flags.append("possible_paired_structure")
    return reasons, caution_flags


def build_uw_context_record(
    *,
    symbol: str,
    rows: list[dict[str, Any]],
    market_tide_rows: list[dict[str, Any]] | None = None,
    render_time: datetime | None = None,
    report_window_start: datetime | None = None,
    report_window_end: datetime | None = None,
) -> dict[str, Any] | None:
    normalized_rows = [
        normalize_uw_trade(
            row,
            render_time=render_time,
            report_window_start=report_window_start,
            report_window_end=report_window_end,
        )
        for row in rows
        if isinstance(row, dict)
    ]
    normalized_rows = [row for row in normalized_rows if row.get("symbol")]
    if not normalized_rows:
        return None

    premium_total = sum(float(row.get("premium_total") or 0.0) for row in normalized_rows)
    if premium_total <= 0.0:
        return None
    ask_premium = sum(float(row.get("ask_premium") or 0.0) for row in normalized_rows)
    bid_premium = sum(float(row.get("bid_premium") or 0.0) for row in normalized_rows)
    mid_premium = sum(float(row.get("mid_premium") or 0.0) for row in normalized_rows)
    call_premium = sum(float(row.get("call_premium") or 0.0) for row in normalized_rows)
    put_premium = sum(float(row.get("put_premium") or 0.0) for row in normalized_rows)
    bullish_premium = sum(
        float(row.get("premium_total") or 0.0)
        for row in normalized_rows
        if row.get("bullish_bearish_bias") == "bullish"
    )
    bearish_premium = sum(
        float(row.get("premium_total") or 0.0)
        for row in normalized_rows
        if row.get("bullish_bearish_bias") == "bearish"
    )
    dominant_bias = "mixed"
    if bullish_premium > bearish_premium * 1.10 and bullish_premium > 0.0:
        dominant_bias = "bullish"
    elif bearish_premium > bullish_premium * 1.10 and bearish_premium > 0.0:
        dominant_bias = "bearish"

    latest_trade_time = max(
        (
            _parse_timestamp(row.get("trade_time_et"))
            for row in normalized_rows
            if row.get("trade_time_et")
        ),
        default=None,
    )
    age_minutes = None
    if latest_trade_time is not None and render_time is not None:
        age_minutes = max(
            (render_time.astimezone(UTC) - latest_trade_time.astimezone(UTC)).total_seconds()
            / 60.0,
            0.0,
        )
    session_counts = {
        "regular": sum(1 for row in normalized_rows if row.get("session_label") == "regular"),
        "premarket": sum(1 for row in normalized_rows if row.get("session_label") == "premarket"),
        "postmarket": sum(1 for row in normalized_rows if row.get("session_label") == "postmarket"),
        "off_hours": sum(1 for row in normalized_rows if row.get("session_label") == "off_hours"),
    }
    regular_hours_confirmed = session_counts["regular"] > 0 and dominant_bias != "mixed"
    if regular_hours_confirmed:
        session_label = (
            "mixed_with_regular"
            if (
                session_counts["premarket"]
                + session_counts["postmarket"]
                + session_counts["off_hours"]
            )
            > 0
            else "regular_confirmed"
        )
    elif (
        session_counts["premarket"] > 0
        and (session_counts["postmarket"] + session_counts["off_hours"]) == 0
    ):
        session_label = "premarket_only"
    elif (session_counts["postmarket"] + session_counts["off_hours"]) > 0 and session_counts[
        "premarket"
    ] == 0:
        session_label = "postmarket_only"
    elif (
        session_counts["premarket"] + session_counts["postmarket"] + session_counts["off_hours"]
    ) > 0:
        session_label = "mixed_off_hours"
    else:
        session_label = "unknown"
    index_macro_proxy = bool(
        normalized_rows[0].get("index_macro_proxy")
        or str(symbol).upper() in _INDEX_MACRO_PROXY_TICKERS
    )
    recency_bucket = _classify_recency_bucket(
        age_minutes,
        session_label=(
            "regular"
            if regular_hours_confirmed
            or (
                index_macro_proxy
                and session_label in {"premarket_only", "postmarket_only", "mixed_off_hours"}
            )
            else session_label
        ),
    )

    dominant_side = max(
        {"ask": ask_premium, "bid": bid_premium, "mid": mid_premium}.items(),
        key=lambda item: item[1],
    )[0]
    execution_quality = _classify_execution_quality(dominant_side)
    repeat_same_direction_count = sum(
        1 for row in normalized_rows if row.get("bullish_bearish_bias") == dominant_bias
    )
    ask_side_bias_ratio = round(ask_premium / premium_total, 4) if premium_total > 0 else None

    opening_confirmed_count = sum(
        1 for row in normalized_rows if row.get("opening_confidence") == "opening_confirmed"
    )
    likely_opening_count = sum(
        1
        for row in normalized_rows
        if row.get("opening_confidence") in {"opening_confirmed", "likely_opening"}
    )
    likely_closing_flow = sum(
        1 for row in normalized_rows if row.get("opening_confidence") == "likely_closing"
    ) >= max(1, len(normalized_rows) // 2)
    if likely_closing_flow:
        opening_confidence = "likely_closing"
    elif regular_hours_confirmed and opening_confirmed_count >= max(1, len(normalized_rows) // 2):
        opening_confidence = "opening_confirmed"
    elif likely_opening_count > 0:
        opening_confidence = "likely_opening"
    else:
        opening_confidence = "unclear"

    volume_oi_values = [
        float(row["volume_oi_ratio"])
        for row in normalized_rows
        if row.get("volume_oi_ratio") is not None
    ]
    avg_volume_oi_ratio = (
        sum(volume_oi_values) / len(volume_oi_values) if volume_oi_values else None
    )
    vol_oi_quality_label = _classify_vol_oi_quality(avg_volume_oi_ratio)
    possible_paired_structure = bool(
        index_macro_proxy
        and bullish_premium > 0.0
        and bearish_premium > 0.0
        and min(bullish_premium, bearish_premium) / max(bullish_premium, bearish_premium) >= 0.35
    )
    multileg_heavy = sum(1 for row in normalized_rows if row.get("multileg_heavy")) > (
        len(normalized_rows) / 2
    )
    hedge_like = bool(
        likely_closing_flow
        or possible_paired_structure
        or (index_macro_proxy and execution_quality != "ask_aggressive")
    )
    if possible_paired_structure:
        structure_confidence = "possible_paired_structure"
    elif multileg_heavy:
        structure_confidence = "multileg_heavy"
    elif hedge_like:
        structure_confidence = "hedge_like"
    else:
        structure_confidence = "single_leg_clean"

    market_tide_alignment = _classify_market_tide_alignment(
        dominant_bias=dominant_bias,
        market_tide_direction=_resolve_market_tide_direction(market_tide_rows),
    )

    if recency_bucket == "stale":
        directional_confidence = "context_only"
    elif possible_paired_structure or multileg_heavy or likely_closing_flow:
        directional_confidence = "context_only"
    elif index_macro_proxy and execution_quality != "ask_aggressive":
        directional_confidence = "context_only"
    elif dominant_bias == "mixed":
        directional_confidence = "low"
    elif (
        session_label in {"premarket_only", "postmarket_only", "mixed_off_hours"}
        and not regular_hours_confirmed
        and not index_macro_proxy
    ):
        directional_confidence = "low"
    elif (
        execution_quality == "ask_aggressive"
        and opening_confidence in {"opening_confirmed", "likely_opening"}
        and vol_oi_quality_label in {"strong", "supported"}
        and recency_bucket in {"fresh", "aging"}
    ):
        directional_confidence = (
            "high" if (regular_hours_confirmed or index_macro_proxy) else "medium"
        )
    else:
        directional_confidence = (
            "medium" if (regular_hours_confirmed or index_macro_proxy) else "low"
        )

    context = {
        "symbol": symbol,
        "trade_time_et": latest_trade_time.astimezone(ET).isoformat()
        if latest_trade_time
        else None,
        "trade_date_et": latest_trade_time.astimezone(ET).date().isoformat()
        if latest_trade_time
        else None,
        "report_window_start": report_window_start.astimezone(ET).isoformat()
        if report_window_start is not None
        else None,
        "report_window_end": report_window_end.astimezone(ET).isoformat()
        if report_window_end is not None
        else None,
        "age_minutes_at_render": round(age_minutes, 2) if age_minutes is not None else None,
        "session_label": session_label,
        "in_claimed_window": all(
            row.get("in_claimed_window") is not False for row in normalized_rows
        )
        if report_window_start is not None and report_window_end is not None
        else None,
        "dominant_side": dominant_side,
        "execution_quality": execution_quality,
        "bullish_bearish_bias": dominant_bias,
        "repeat_same_direction_count": repeat_same_direction_count,
        "ask_side_bias_ratio": ask_side_bias_ratio,
        "opening_confidence": opening_confidence,
        "recency_bucket": recency_bucket,
        "multileg_heavy": multileg_heavy,
        "possible_paired_structure": possible_paired_structure,
        "hedge_like": hedge_like,
        "index_macro_proxy": index_macro_proxy,
        "structure_confidence": structure_confidence,
        "vol_oi_quality_label": vol_oi_quality_label,
        "directional_confidence": directional_confidence,
        "premium_total": round(premium_total, 2),
        "ask_premium": round(ask_premium, 2),
        "bid_premium": round(bid_premium, 2),
        "mid_premium": round(mid_premium, 2),
        "call_premium": round(call_premium, 2),
        "put_premium": round(put_premium, 2),
        "regular_hours_confirmed": regular_hours_confirmed,
        "likely_closing_flow": likely_closing_flow,
        "top_contract_count": len(normalized_rows),
        "same_strike_repeat_count": max(
            [
                sum(
                    1
                    for row in normalized_rows
                    if row.get("top_contract_strike") == candidate.get("top_contract_strike")
                )
                for candidate in normalized_rows
            ],
            default=0,
        ),
        "same_expiry_repeat_count": max(
            [
                sum(
                    1
                    for row in normalized_rows
                    if row.get("top_contract_expiry") == candidate.get("top_contract_expiry")
                )
                for candidate in normalized_rows
            ],
            default=0,
        ),
        "stale_flow_flag": recency_bucket == "stale",
        "top_contract_type": max(
            normalized_rows,
            key=lambda row: float(row.get("premium_total") or 0.0),
        ).get("top_contract_type", "?"),
        "top_contract_expiry": max(
            normalized_rows,
            key=lambda row: float(row.get("premium_total") or 0.0),
        ).get("top_contract_expiry", "?"),
        "top_contract_strike": max(
            normalized_rows,
            key=lambda row: float(row.get("premium_total") or 0.0),
        ).get("top_contract_strike", "?"),
    }
    context["usage_mode"] = determine_uw_usage_mode(
        {
            **context,
            "usage_mode": (
                "ignore"
                if recency_bucket == "stale" and (age_minutes or 0.0) > _STALE_IGNORE_MINUTES
                else ""
            ),
        }
    )
    score, score_components = _build_context_score(
        premium_total=premium_total,
        repeat_same_direction_count=repeat_same_direction_count,
        execution_quality=execution_quality,
        opening_confidence=opening_confidence,
        vol_oi_quality_label=vol_oi_quality_label,
        recency_bucket=recency_bucket,
        session_label=session_label,
        market_tide_alignment=market_tide_alignment,
        structure_confidence=structure_confidence,
        index_macro_proxy=index_macro_proxy,
    )
    context["context_score"] = score
    context["score_components"] = score_components
    context["market_tide_alignment"] = market_tide_alignment
    context["uw_trust_tier"] = (
        "A"
        if context["usage_mode"] == "ranking_tiebreak_only" and directional_confidence == "high"
        else "B"
        if context["usage_mode"] in {"prep_context_only", "ranking_tiebreak_only"}
        else "C"
    )
    reasons: list[str] = []
    cautions: list[str] = []
    if regular_hours_confirmed:
        reasons.append("regular-hours flow present")
    elif session_label == "premarket_only":
        cautions.append("premarket-only context")
    elif session_label == "postmarket_only":
        cautions.append("postmarket-only context")
    if repeat_same_direction_count >= 2 and dominant_bias != "mixed":
        reasons.append(f"repeated {dominant_bias} prints")
    if execution_quality == "ask_aggressive":
        reasons.append("ask-side participation")
    elif execution_quality == "mid":
        cautions.append("mid-heavy execution")
    elif execution_quality == "bid_aggressive":
        cautions.append("bid-heavy execution")
    if vol_oi_quality_label == "strong":
        reasons.append("strong vol/OI support")
    elif vol_oi_quality_label in {"weak", "unknown"}:
        cautions.append("weak vol/OI support")
    if opening_confidence == "opening_confirmed":
        reasons.append("opening-confirmed flow")
    elif opening_confidence == "likely_closing":
        cautions.append("likely closing / hedge-like")
    if market_tide_alignment == "supportive":
        reasons.append("tide aligned")
    elif market_tide_alignment == "contradictory":
        cautions.append("tide contradictory")
    if possible_paired_structure:
        cautions.append("possible paired structure")
    if multileg_heavy:
        cautions.append("multi-leg heavy")
    if recency_bucket == "stale":
        cautions.append("stale flow")
    if context["in_claimed_window"] is False:
        cautions.append("outside claimed report window")
    context["reasons"] = reasons
    context["caution_flags"] = cautions
    return context


def group_related_uw_flows(
    rows: list[dict[str, Any]],
    *,
    render_time: datetime | None = None,
    report_window_start: datetime | None = None,
    report_window_end: datetime | None = None,
    market_tide_rows: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    normalized_rows = [
        normalize_uw_trade(
            row,
            render_time=render_time,
            report_window_start=report_window_start,
            report_window_end=report_window_end,
        )
        for row in rows
        if isinstance(row, dict)
    ]
    normalized_rows = sorted(
        normalized_rows,
        key=lambda row: (
            str(row.get("symbol") or ""),
            _parse_timestamp(row.get("trade_time_et")) or datetime.min.replace(tzinfo=UTC),
        ),
    )
    clusters = _cluster_rows(normalized_rows)
    contexts: list[dict[str, Any]] = []
    for cluster in clusters:
        if not cluster:
            continue
        symbol = str(cluster[0].get("symbol") or "").strip().upper()
        raw_rows = [dict(item.get("raw_row") or {}) for item in cluster]
        context = build_uw_context_record(
            symbol=symbol,
            rows=raw_rows,
            market_tide_rows=market_tide_rows,
            render_time=render_time,
            report_window_start=report_window_start,
            report_window_end=report_window_end,
        )
        if context is None:
            continue
        contexts.append(context)
    contexts.sort(
        key=lambda item: (
            float(item.get("context_score") or 0.0),
            float(item.get("premium_total") or 0.0),
            str(item.get("symbol") or ""),
        ),
        reverse=True,
    )
    if contexts:
        logger.info(
            "[UW_NORMALIZE] grouped %s rows into %s context clusters",
            len(rows),
            len(contexts),
        )
    return contexts
