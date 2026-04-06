from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from core.models import OptionType

logger = logging.getLogger(__name__)
_STRICT_PRIMARY_FLOW_SIDE_WARNING_EMITTED = False
_PRIMARY_FLOW_GROUP_WINDOW_SECONDS = 180


@dataclass(slots=True)
class WhaleFilterResult:
    allow: bool
    reason: str
    score_adjust: int
    trade_score: int = 0


@dataclass(slots=True)
class PrimaryFlowSignalResult:
    qualifies: bool
    reason_code: str
    direction: str = ""
    option_type: OptionType | None = None
    confidence: float = 0.0
    premium: float = 0.0
    side: str = ""
    strong_premium: bool = False
    flow_detected: bool = False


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


def _coerce_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None
    return parsed.date()


def _resolve_primary_flow_side(row: dict[str, Any]) -> str:
    explicit_side = _normalize_text(row.get("side"))
    if explicit_side in {"ask", "bid", "mid"}:
        return explicit_side

    ask_premium = _coerce_float(row.get("total_ask_side_prem")) or 0.0
    bid_premium = _coerce_float(row.get("total_bid_side_prem")) or 0.0
    if ask_premium > bid_premium:
        return "ask"
    if bid_premium > ask_premium:
        return "bid"
    return "mid"


def _resolve_primary_flow_option_type(row: dict[str, Any]) -> OptionType | None:
    normalized = _normalize_text(row.get("type"))
    if normalized == "call":
        return OptionType.CALL
    if normalized == "put":
        return OptionType.PUT
    return None


def _resolve_primary_flow_time(row: dict[str, Any]) -> datetime | None:
    for field in ("created_at", "trade_time", "executed_at", "updated_at", "timestamp"):
        value = row.get(field)
        if value in {None, ""}:
            continue
        text = str(value).strip()
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            continue
        return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return None


def _resolve_primary_flow_direction(
    option_type: OptionType | None,
    side: str,
    *,
    require_ask_side: bool,
) -> str:
    """Return the strict primary-flow direction classification.

    Safety note:
    Primary-flow qualification intentionally remains strict-side-only today:
    CALLs require ask-side aggression and PUTs require bid-side aggression.
    The ``require_ask_side`` flag is preserved for config compatibility, but
    does not currently broaden qualification when disabled.
    """
    _ = require_ask_side
    if option_type == OptionType.CALL:
        if side == "ask":
            return "bullish"
        return "mixed"
    if option_type == OptionType.PUT:
        if side == "bid":
            return "bearish"
        return "mixed"
    return "mixed"


def _estimate_otm_pct(
    *,
    option_type: OptionType,
    strike: float | None,
    underlying_price: float | None,
) -> float | None:
    strike_value = _coerce_float(strike)
    underlying_value = _coerce_float(underlying_price)
    if (
        strike_value is None
        or strike_value <= 0.0
        or underlying_value is None
        or underlying_value <= 0.0
    ):
        return None
    if option_type == OptionType.CALL:
        return max((strike_value - underlying_value) / underlying_value, 0.0)
    return max((underlying_value - strike_value) / underlying_value, 0.0)


def _compute_primary_flow_confidence(
    *,
    premium: float,
    strong_premium_threshold: float,
    volume_oi_ratio: float,
) -> float:
    premium_ratio = min(max(premium / max(strong_premium_threshold, 1.0), 0.0), 2.0)
    volume_ratio = min(max(volume_oi_ratio, 0.0), 3.0)
    confidence = 0.35 + (0.35 * (premium_ratio / 2.0)) + (0.30 * (volume_ratio / 3.0))
    return round(max(0.0, min(confidence, 1.0)), 4)


def _aggregate_primary_flow_rows(flow_rows: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    if not flow_rows:
        return []

    normalized_rows = [row for row in flow_rows if isinstance(row, dict)]
    if not normalized_rows:
        return []

    grouped_rows = sorted(
        normalized_rows,
        key=lambda row: (
            str(row.get("ticker") or row.get("ticker_symbol") or "").strip().upper(),
            _normalize_text(row.get("type")),
            _resolve_primary_flow_side(row),
            str(
                row.get("expiry")
                or row.get("expiration")
                or row.get("expiration_date")
                or row.get("date_expiration")
                or ""
            ),
            _resolve_primary_flow_time(row) or datetime.min.replace(tzinfo=UTC),
        ),
    )

    clusters: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    current_key: tuple[str, str, str, str] | None = None
    current_time: datetime | None = None

    for row in grouped_rows:
        row_key = (
            str(row.get("ticker") or row.get("ticker_symbol") or "").strip().upper(),
            _normalize_text(row.get("type")),
            _resolve_primary_flow_side(row),
            str(
                row.get("expiry")
                or row.get("expiration")
                or row.get("expiration_date")
                or row.get("date_expiration")
                or ""
            ),
        )
        trade_time = _resolve_primary_flow_time(row)
        if not current:
            current = [row]
            current_key = row_key
            current_time = trade_time
            continue

        near_in_time = (
            trade_time is not None
            and current_time is not None
            and abs((trade_time - current_time).total_seconds())
            <= _PRIMARY_FLOW_GROUP_WINDOW_SECONDS
        )
        if row_key == current_key and (near_in_time or trade_time is None or current_time is None):
            current.append(row)
            if trade_time is not None and (current_time is None or trade_time > current_time):
                current_time = trade_time
            continue

        clusters.append(current)
        current = [row]
        current_key = row_key
        current_time = trade_time

    if current:
        clusters.append(current)

    aggregated: list[dict[str, Any]] = []
    for cluster in clusters:
        representative = max(
            cluster, key=lambda row: _coerce_float(row.get("total_premium")) or 0.0
        )
        premium_total = sum((_coerce_float(row.get("total_premium")) or 0.0) for row in cluster)
        volume_total = sum((_coerce_float(row.get("volume")) or 0.0) for row in cluster)
        open_interest_max = max((_coerce_float(row.get("open_interest")) or 0.0) for row in cluster)
        ask_premium_total = sum(
            (_coerce_float(row.get("total_ask_side_prem")) or 0.0)
            if row.get("total_ask_side_prem") not in {None, ""}
            else (
                (_coerce_float(row.get("total_premium")) or 0.0)
                if _resolve_primary_flow_side(row) == "ask"
                else 0.0
            )
            for row in cluster
        )
        bid_premium_total = sum(
            (_coerce_float(row.get("total_bid_side_prem")) or 0.0)
            if row.get("total_bid_side_prem") not in {None, ""}
            else (
                (_coerce_float(row.get("total_premium")) or 0.0)
                if _resolve_primary_flow_side(row) == "bid"
                else 0.0
            )
            for row in cluster
        )
        latest_trade_time = max(
            (_resolve_primary_flow_time(row) for row in cluster if _resolve_primary_flow_time(row)),
            default=None,
        )

        aggregated_row = dict(representative)
        aggregated_row["total_premium"] = round(premium_total, 2)
        aggregated_row["volume"] = round(volume_total, 2)
        aggregated_row["open_interest"] = round(open_interest_max, 2)
        aggregated_row["total_ask_side_prem"] = round(ask_premium_total, 2)
        aggregated_row["total_bid_side_prem"] = round(bid_premium_total, 2)
        if latest_trade_time is not None:
            aggregated_row["created_at"] = latest_trade_time.isoformat().replace("+00:00", "Z")
        aggregated.append(aggregated_row)

    return aggregated


def classify_market_tide_bias(
    market_tide_rows: list[dict[str, Any]] | None,
    *,
    option_type: OptionType | None,
) -> tuple[float, str]:
    if option_type is None or not market_tide_rows:
        return 0.0, "market_tide_unavailable"

    directional_samples: list[str] = []
    for row in market_tide_rows[-2:]:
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
        return 0.0, "market_tide_neutral"

    if len(set(directional_samples)) != 1:
        return 0.0, "market_tide_mixed"

    tide_direction = directional_samples[-1]
    if (option_type == OptionType.CALL and tide_direction == "bullish") or (
        option_type == OptionType.PUT and tide_direction == "bearish"
    ):
        return 0.05, "market_tide_supportive"
    return 0.0, "market_tide_neutral"


def evaluate_primary_flow_signal(
    flow_rows: list[dict[str, Any]] | None,
    *,
    underlying_price: float | None,
    current_date: date | None = None,
    flow_min_premium: float = 500_000.0,
    flow_strong_premium: float = 1_000_000.0,
    require_ask_side: bool = True,
    require_volume_gt_oi: bool = True,
    flow_max_dte_days: int = 60,
    flow_fail_closed_on_missing: bool = True,
    max_otm_pct: float = 0.10,
) -> PrimaryFlowSignalResult:
    global _STRICT_PRIMARY_FLOW_SIDE_WARNING_EMITTED
    if not flow_rows:
        return PrimaryFlowSignalResult(
            qualifies=False,
            reason_code="flow_not_present",
            flow_detected=False,
        )

    if not require_ask_side and not _STRICT_PRIMARY_FLOW_SIDE_WARNING_EMITTED:
        logger.warning(
            "Primary flow classifier remains strict-side-only for safety; "
            "flow_require_ask_side=false does not broaden CALL/PUT direction qualification."
        )
        _STRICT_PRIMARY_FLOW_SIDE_WARNING_EMITTED = True

    as_of_date = current_date or datetime.now(UTC).date()
    qualified_rows: list[PrimaryFlowSignalResult] = []
    qualified_directions: set[str] = set()
    saw_row = False

    for row in _aggregate_primary_flow_rows(flow_rows):
        if not isinstance(row, dict):
            continue
        saw_row = True
        premium = _coerce_float(row.get("total_premium"))
        option_type = _resolve_primary_flow_option_type(row)
        side = _resolve_primary_flow_side(row)
        volume = _coerce_float(row.get("volume"))
        open_interest = _coerce_float(row.get("open_interest"))
        expiry = _coerce_date(
            row.get("expiry")
            or row.get("expiration")
            or row.get("expiration_date")
            or row.get("date_expiration")
        )

        required_values = (premium, option_type, volume, open_interest, expiry)
        if any(value is None for value in required_values):
            if flow_fail_closed_on_missing:
                return PrimaryFlowSignalResult(
                    qualifies=False,
                    reason_code="flow_missing_data_blocked",
                    flow_detected=True,
                )
            continue

        premium = float(premium)
        volume = float(volume)
        open_interest = float(open_interest)
        dte_days = (expiry - as_of_date).days if expiry is not None else -1
        if premium < flow_min_premium:
            continue
        if dte_days < 0 or dte_days > flow_max_dte_days:
            continue
        if require_volume_gt_oi and not (volume > open_interest):
            continue

        direction = _resolve_primary_flow_direction(
            option_type,
            side,
            require_ask_side=require_ask_side,
        )
        if direction == "mixed":
            continue

        otm_pct = _estimate_otm_pct(
            option_type=option_type,
            strike=(row.get("strike") or row.get("strike_price") or row.get("exercise_price")),
            underlying_price=underlying_price,
        )
        if otm_pct is not None and otm_pct > max_otm_pct:
            continue

        volume_oi_ratio = volume / max(open_interest, 1.0)
        result = PrimaryFlowSignalResult(
            qualifies=True,
            reason_code="flow_primary_signal_created",
            direction=direction,
            option_type=option_type,
            confidence=_compute_primary_flow_confidence(
                premium=premium,
                strong_premium_threshold=flow_strong_premium,
                volume_oi_ratio=volume_oi_ratio,
            ),
            premium=premium,
            side=side,
            strong_premium=premium >= flow_strong_premium,
            flow_detected=True,
        )
        qualified_rows.append(result)
        qualified_directions.add(direction)

    if len(qualified_directions) > 1:
        return PrimaryFlowSignalResult(
            qualifies=False,
            reason_code="flow_conflict_blocked",
            flow_detected=True,
        )

    if qualified_rows:
        return max(
            qualified_rows,
            key=lambda item: (item.strong_premium, item.confidence, item.premium),
        )

    return PrimaryFlowSignalResult(
        qualifies=False,
        reason_code="flow_rejected_low_quality",
        flow_detected=saw_row,
    )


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
