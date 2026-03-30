from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from core.models import OptionType


@dataclass(slots=True)
class WhaleFilterResult:
    allow: bool
    reason: str
    score_adjust: int
    trade_score: int = 0


def _coerce_float(value: Any) -> float | None:
    if value in {None, ""}:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _coerce_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    normalized = _normalize_text(value)
    if normalized in {"true", "1", "yes", "y"}:
        return True
    if normalized in {"false", "0", "no", "n", ""}:
        return False
    return bool(value)


def _coerce_optional_bool(value: Any) -> bool | None:
    if value in {None, ""}:
        return None
    return _coerce_bool(value)


def _normalize_text(value: Any) -> str:
    if value is None:
        return ""
    if hasattr(value, "value"):
        value = value.value
    if hasattr(value, "name") and not isinstance(value, str):
        value = value.name
    return str(value).strip().lower()


def _resolve_trade_direction(trade: Any) -> str:
    option_type = getattr(trade, "option_type", None)
    if option_type == OptionType.CALL:
        return "CALL"
    if option_type == OptionType.PUT:
        return "PUT"

    direction = getattr(trade, "direction", None)
    normalized = _normalize_text(direction).upper()
    if normalized in {"CALL", "PUT"}:
        return normalized
    return ""


def is_opening_flow(volume: Any, open_interest: Any) -> bool:
    current_volume = _coerce_float(volume) or 0.0
    current_open_interest = _coerce_float(open_interest) or 0.0
    if current_volume <= 0.0 or current_open_interest <= 0.0:
        return False
    return current_volume > current_open_interest * 1.2


def _opening_signal_from_native_fields(
    whale_data: dict[str, Any],
    *,
    prefer_native_signals: bool,
) -> bool | None:
    if not prefer_native_signals:
        return None

    all_opening = _coerce_optional_bool(whale_data.get("all_opening_trades"))
    if all_opening is not None:
        return all_opening

    native_votes = [
        vote
        for vote in (
            _coerce_optional_bool(whale_data.get("vol_greater_oi")),
            _coerce_optional_bool(whale_data.get("size_greater_oi")),
        )
        if vote is not None
    ]
    if native_votes:
        return any(native_votes)

    volume_oi_ratio = _coerce_float(whale_data.get("volume_oi_ratio"))
    if volume_oi_ratio is not None:
        return volume_oi_ratio > 1.2

    return None


def infer_opening_signal(row: dict[str, Any]) -> bool:
    """Consolidated opening-signal inference used by both whale_filter and whale_engine.

    Checks, in order:
    1. ``all_opening_trades`` boolean field
    2. ``vol_greater_oi`` / ``size_greater_oi`` votes
    3. ``volume_oi_ratio > 1.2``
    4. Fallback: ``volume > open_interest * 1.2``
    5. Default: False
    """
    all_opening = _coerce_optional_bool(row.get("all_opening_trades"))
    if all_opening is not None:
        return all_opening

    native_votes = [
        vote
        for vote in (
            _coerce_optional_bool(row.get("vol_greater_oi")),
            _coerce_optional_bool(row.get("size_greater_oi")),
        )
        if vote is not None
    ]
    if native_votes:
        return any(native_votes)

    volume_oi_ratio = _coerce_float(row.get("volume_oi_ratio"))
    if volume_oi_ratio is not None:
        return volume_oi_ratio > 1.2

    volume = _coerce_float(row.get("volume")) or 0.0
    open_interest = _coerce_float(row.get("open_interest")) or 0.0
    if volume <= 0.0 or open_interest <= 0.0:
        return False
    return volume > open_interest * 1.2


def is_aggressive_flow(side: Any) -> bool:
    normalized_side = _normalize_text(side)
    if normalized_side:
        return normalized_side == "ask"
    return False


def is_valid_flow(
    whale_data: dict[str, Any],
    *,
    prefer_native_opening_signals: bool = True,
) -> tuple[bool, str]:
    npp_zscore = _coerce_float(whale_data.get("npp_zscore"))
    if npp_zscore is None or npp_zscore < 0.8:
        return False, "weak_flow"

    if prefer_native_opening_signals:
        opening_signal = infer_opening_signal(whale_data)
    else:
        opening_signal = is_opening_flow(
            whale_data.get("volume"),
            whale_data.get("open_interest"),
        )
    if not opening_signal:
        return False, "likely_closing_flow"

    has_multileg_key = "is_multileg" in whale_data or "has_multileg" in whale_data
    is_multileg_raw = (
        whale_data.get("is_multileg")
        if "is_multileg" in whale_data
        else whale_data.get("has_multileg")
    )
    if not has_multileg_key and npp_zscore > 1.5:
        return False, "multileg_unknown_high_zscore"
    if _coerce_bool(is_multileg_raw):
        return False, "multileg_uncertain"

    side = whale_data.get("side")
    if side in {None, ""}:
        ask_side_prem = _coerce_float(whale_data.get("total_ask_side_prem")) or 0.0
        bid_side_prem = _coerce_float(whale_data.get("total_bid_side_prem")) or 0.0
        if ask_side_prem > bid_side_prem:
            side = "ask"
        elif bid_side_prem > ask_side_prem:
            side = "bid"
        else:
            side = "mid"

    if not is_aggressive_flow(side):
        return False, "not_aggressive"

    return True, "valid_flow"


def _compute_trade_score(
    *,
    trade_direction: str,
    uwd_direction: str,
    flow_structure: str,
    npp_zscore: float | None,
    valid_flow: bool,
    strong_flow: bool,
) -> int:
    if not valid_flow or npp_zscore is None:
        return 0

    score = 20
    score += min(30, max(0, int(round((npp_zscore - 0.8) * 18))))

    if flow_structure == "one_sided":
        score += 10

    aligned = (trade_direction == "CALL" and uwd_direction == "bullish") or (
        trade_direction == "PUT" and uwd_direction == "bearish"
    )
    if aligned:
        score += 25
        if strong_flow:
            score += 15
    elif uwd_direction == "mixed":
        score += 5

    return max(0, min(score, 100))


def evaluate_whale_filter(
    trade: Any,
    whale_data: dict[str, Any] | None,
    *,
    strong_ncp_net_threshold: float = 25_000_000.0,
    prefer_native_opening_signals: bool = True,
) -> WhaleFilterResult:
    if not isinstance(whale_data, dict):
        return WhaleFilterResult(allow=True, reason="no_whale_data", score_adjust=0, trade_score=0)

    trade_direction = _resolve_trade_direction(trade)
    npp_zscore = _coerce_float(whale_data.get("npp_zscore"))
    ncp_net = _coerce_float(whale_data.get("ncp_net")) or 0.0
    uwd_direction = _normalize_text(whale_data.get("uwd_direction"))
    flow_structure = _normalize_text(whale_data.get("flow_structure"))

    if npp_zscore is None:
        return WhaleFilterResult(allow=True, reason="no_whale_data", score_adjust=0, trade_score=0)

    valid_flow, invalid_reason = is_valid_flow(
        whale_data,
        prefer_native_opening_signals=prefer_native_opening_signals,
    )
    if not valid_flow:
        return WhaleFilterResult(
            allow=invalid_reason != "multileg_unknown_high_zscore",
            reason=invalid_reason,
            score_adjust=0,
            trade_score=0,
        )

    if npp_zscore > 2.5 and flow_structure == "two_sided":
        return WhaleFilterResult(
            allow=False, reason="event_risk_flow", score_adjust=0, trade_score=0
        )

    strong_flow = abs(ncp_net) > strong_ncp_net_threshold and npp_zscore > 1.5
    if strong_flow:
        if trade_direction == "CALL" and uwd_direction == "bearish":
            return WhaleFilterResult(
                allow=False,
                reason="flow_contradiction",
                score_adjust=0,
                trade_score=0,
            )
        if trade_direction == "PUT" and uwd_direction == "bullish":
            return WhaleFilterResult(
                allow=False,
                reason="flow_contradiction",
                score_adjust=0,
                trade_score=0,
            )

    score_adjust = 0
    if npp_zscore >= 1.0:
        if trade_direction == "CALL" and uwd_direction == "bullish":
            score_adjust = 5
        elif trade_direction == "PUT" and uwd_direction == "bearish":
            score_adjust = 5

    trade_score = _compute_trade_score(
        trade_direction=trade_direction,
        uwd_direction=uwd_direction,
        flow_structure=flow_structure,
        npp_zscore=npp_zscore,
        valid_flow=valid_flow,
        strong_flow=strong_flow,
    )

    return WhaleFilterResult(
        allow=True,
        reason="flow_ok",
        score_adjust=score_adjust,
        trade_score=trade_score,
    )
