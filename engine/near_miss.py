from __future__ import annotations

import csv
import os
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, fields
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from core.models import Bar

NEAR_MISS_REPORT_PATH = Path(__file__).resolve().parent.parent / "logs" / "near_miss_rejections.csv"


@dataclass(slots=True)
class NearMissRecord:
    timestamp: str
    symbol: str
    side: str
    reject_stage: str
    reject_reason: str
    rv_actual: float | None
    rv_threshold: float | None
    rv_gap: float | None
    intraday_chg_actual: float | None
    intraday_chg_threshold: float | None
    intraday_gap: float | None
    break_distance_actual: float | None
    break_distance_threshold: float | None
    break_gap: float | None
    near_miss_score: float
    spot_price_actual: float | None = None
    fwd_5m_return: float | None = None
    fwd_15m_return: float | None = None
    fwd_30m_return: float | None = None
    flow_primary_detected: bool | None = None
    flow_primary_direction: str | None = None
    flow_primary_confidence: float | None = None
    flow_primary_reason_code: str | None = None
    flow_freshness_qualifies: bool | None = None
    flow_freshness_strong_premium: bool | None = None
    flow_freshness_confidence: float | None = None
    flow_freshness_confidence_threshold: float | None = None
    intraday_confirmation_ok: bool | None = None
    recovery_regime_active: bool | None = None
    uw_flow_primary_mode_enabled: bool | None = None
    uw_flow_override_enabled: bool | None = None
    uw_recovery_probe_override_enabled: bool | None = None
    flow_freshness_reason_code: str | None = None
    avg_dollar_volume_20: float | None = None
    liquid_adv_threshold: float | None = None
    liquid_underlying: bool | None = None


_NEAR_MISS_FIELDNAMES = [field.name for field in fields(NearMissRecord)]


def _coerce_timestamp(timestamp: datetime | None) -> datetime:
    if timestamp is None:
        return datetime.now(UTC)
    if timestamp.tzinfo is None:
        return timestamp.replace(tzinfo=UTC)
    return timestamp


def _positive_gap(actual: float | None, threshold: float | None) -> float | None:
    if actual is None or threshold is None:
        return None
    return max(threshold - actual, 0.0)


def _negative_gap(actual: float | None, threshold: float | None) -> float | None:
    if actual is None or threshold is None:
        return None
    return max(actual - threshold, 0.0)


def _positive_closeness(actual: float | None, threshold: float | None) -> float | None:
    if actual is None or threshold is None or threshold <= 0:
        return None
    return max(0.0, min(actual / threshold, 1.0))


def _negative_closeness(actual: float | None, threshold: float | None) -> float | None:
    if actual is None or threshold is None or threshold >= 0:
        return None
    downside_progress = max(-actual, 0.0)
    return max(0.0, min(downside_progress / abs(threshold), 1.0))


def _mean(values: list[float | None]) -> float:
    clean = [v for v in values if v is not None]
    if not clean:
        return 0.0
    return sum(clean) / len(clean)


def _safe_float(value: Any) -> float | None:
    if value in {None, ""}:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _resolve_near_miss_summary_path(report_path: Path | None = None) -> Path | None:
    if report_path is not None:
        return report_path
    if NEAR_MISS_REPORT_PATH.exists():
        return NEAR_MISS_REPORT_PATH
    return None


def build_near_miss_record(
    *,
    timestamp: datetime | None,
    symbol: str,
    side: str,
    reject_stage: str,
    reject_reason: str,
    rv_actual: float | None,
    rv_threshold: float | None,
    intraday_chg_actual: float | None,
    intraday_chg_threshold: float | None,
    break_distance_actual: float | None,
    break_distance_threshold: float | None,
    spot_price_actual: float | None = None,
    flow_primary_detected: bool | None = None,
    flow_primary_direction: str | None = None,
    flow_primary_confidence: float | None = None,
    flow_primary_reason_code: str | None = None,
    flow_freshness_qualifies: bool | None = None,
    flow_freshness_strong_premium: bool | None = None,
    flow_freshness_confidence: float | None = None,
    flow_freshness_confidence_threshold: float | None = None,
    intraday_confirmation_ok: bool | None = None,
    recovery_regime_active: bool | None = None,
    uw_flow_primary_mode_enabled: bool | None = None,
    uw_flow_override_enabled: bool | None = None,
    uw_recovery_probe_override_enabled: bool | None = None,
    flow_freshness_reason_code: str | None = None,
    avg_dollar_volume_20: float | None = None,
    liquid_adv_threshold: float | None = None,
    liquid_underlying: bool | None = None,
) -> NearMissRecord:
    ts = _coerce_timestamp(timestamp)
    rv_gap = _positive_gap(rv_actual, rv_threshold)
    intraday_gap = _negative_gap(intraday_chg_actual, intraday_chg_threshold)
    break_gap = _positive_gap(break_distance_actual, break_distance_threshold)
    near_miss_score = _mean(
        [
            _positive_closeness(rv_actual, rv_threshold),
            _negative_closeness(intraday_chg_actual, intraday_chg_threshold),
            _positive_closeness(break_distance_actual, break_distance_threshold),
        ]
    )
    return NearMissRecord(
        timestamp=ts.isoformat(),
        symbol=symbol,
        side=side,
        reject_stage=reject_stage,
        reject_reason=reject_reason,
        rv_actual=rv_actual,
        rv_threshold=rv_threshold,
        rv_gap=rv_gap,
        intraday_chg_actual=intraday_chg_actual,
        intraday_chg_threshold=intraday_chg_threshold,
        intraday_gap=intraday_gap,
        break_distance_actual=break_distance_actual,
        break_distance_threshold=break_distance_threshold,
        break_gap=break_gap,
        near_miss_score=near_miss_score,
        spot_price_actual=spot_price_actual,
        flow_primary_detected=flow_primary_detected,
        flow_primary_direction=flow_primary_direction,
        flow_primary_confidence=flow_primary_confidence,
        flow_primary_reason_code=flow_primary_reason_code,
        flow_freshness_qualifies=flow_freshness_qualifies,
        flow_freshness_strong_premium=flow_freshness_strong_premium,
        flow_freshness_confidence=flow_freshness_confidence,
        flow_freshness_confidence_threshold=flow_freshness_confidence_threshold,
        intraday_confirmation_ok=intraday_confirmation_ok,
        recovery_regime_active=recovery_regime_active,
        uw_flow_primary_mode_enabled=uw_flow_primary_mode_enabled,
        uw_flow_override_enabled=uw_flow_override_enabled,
        uw_recovery_probe_override_enabled=uw_recovery_probe_override_enabled,
        flow_freshness_reason_code=flow_freshness_reason_code,
        avg_dollar_volume_20=avg_dollar_volume_20,
        liquid_adv_threshold=liquid_adv_threshold,
        liquid_underlying=liquid_underlying,
    )


def _normalize_existing_row(row: dict[str, Any]) -> dict[str, Any]:
    normalized = {field_name: row.get(field_name, "") for field_name in _NEAR_MISS_FIELDNAMES}
    return normalized


def _rewrite_near_miss_csv_with_current_schema(path: Path) -> None:
    with path.open("r", newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=_NEAR_MISS_FIELDNAMES)
        writer.writeheader()
        for row in rows:
            writer.writerow(_normalize_existing_row(row))


def append_near_miss_csv(
    record: NearMissRecord,
    *,
    output_path: Path | None = None,
) -> None:
    path = output_path or NEAR_MISS_REPORT_PATH
    if output_path is None and os.getenv("PYTEST_CURRENT_TEST"):
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    row = asdict(record)
    if path.exists():
        with path.open("r", newline="", encoding="utf-8") as handle:
            reader = csv.reader(handle)
            existing_header = next(reader, [])
        if existing_header and existing_header != _NEAR_MISS_FIELDNAMES:
            _rewrite_near_miss_csv_with_current_schema(path)
    with path.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=_NEAR_MISS_FIELDNAMES)
        if handle.tell() == 0:
            writer.writeheader()
        writer.writerow(row)


def persist_same_bar_bearish_near_miss(
    *,
    timestamp: datetime | None,
    symbol: str,
    reject_stage: str,
    reject_reason: str,
    rv_actual: float | None,
    rv_threshold: float | None,
    intraday_chg_actual: float | None,
    intraday_chg_threshold: float | None,
    break_distance_actual: float | None,
    break_distance_threshold: float | None,
    spot_price_actual: float | None = None,
    flow_primary_detected: bool | None = None,
    flow_primary_direction: str | None = None,
    flow_primary_confidence: float | None = None,
    flow_primary_reason_code: str | None = None,
    flow_freshness_qualifies: bool | None = None,
    flow_freshness_strong_premium: bool | None = None,
    flow_freshness_confidence: float | None = None,
    flow_freshness_confidence_threshold: float | None = None,
    intraday_confirmation_ok: bool | None = None,
    recovery_regime_active: bool | None = None,
    uw_flow_primary_mode_enabled: bool | None = None,
    uw_flow_override_enabled: bool | None = None,
    uw_recovery_probe_override_enabled: bool | None = None,
    flow_freshness_reason_code: str | None = None,
    avg_dollar_volume_20: float | None = None,
    liquid_adv_threshold: float | None = None,
    liquid_underlying: bool | None = None,
    output_path: Path | None = None,
) -> NearMissRecord:
    record = build_near_miss_record(
        timestamp=timestamp,
        symbol=symbol,
        side="PUT",
        reject_stage=reject_stage,
        reject_reason=reject_reason,
        rv_actual=rv_actual,
        rv_threshold=rv_threshold,
        intraday_chg_actual=intraday_chg_actual,
        intraday_chg_threshold=intraday_chg_threshold,
        break_distance_actual=break_distance_actual,
        break_distance_threshold=break_distance_threshold,
        spot_price_actual=spot_price_actual,
        flow_primary_detected=flow_primary_detected,
        flow_primary_direction=flow_primary_direction,
        flow_primary_confidence=flow_primary_confidence,
        flow_primary_reason_code=flow_primary_reason_code,
        flow_freshness_qualifies=flow_freshness_qualifies,
        flow_freshness_strong_premium=flow_freshness_strong_premium,
        flow_freshness_confidence=flow_freshness_confidence,
        flow_freshness_confidence_threshold=flow_freshness_confidence_threshold,
        intraday_confirmation_ok=intraday_confirmation_ok,
        recovery_regime_active=recovery_regime_active,
        uw_flow_primary_mode_enabled=uw_flow_primary_mode_enabled,
        uw_flow_override_enabled=uw_flow_override_enabled,
        uw_recovery_probe_override_enabled=uw_recovery_probe_override_enabled,
        flow_freshness_reason_code=flow_freshness_reason_code,
        avg_dollar_volume_20=avg_dollar_volume_20,
        liquid_adv_threshold=liquid_adv_threshold,
        liquid_underlying=liquid_underlying,
    )
    append_near_miss_csv(record, output_path=output_path)
    return record


def persist_stale_call_near_miss(
    *,
    timestamp: datetime | None,
    symbol: str,
    reject_stage: str,
    reject_reason: str,
    rv_actual: float | None,
    rv_threshold: float | None,
    intraday_chg_actual: float | None,
    intraday_chg_threshold: float | None,
    break_distance_actual: float | None,
    break_distance_threshold: float | None,
    spot_price_actual: float | None = None,
    flow_primary_detected: bool | None = None,
    flow_primary_direction: str | None = None,
    flow_primary_confidence: float | None = None,
    flow_primary_reason_code: str | None = None,
    flow_freshness_qualifies: bool | None = None,
    flow_freshness_strong_premium: bool | None = None,
    flow_freshness_confidence: float | None = None,
    flow_freshness_confidence_threshold: float | None = None,
    intraday_confirmation_ok: bool | None = None,
    recovery_regime_active: bool | None = None,
    uw_flow_primary_mode_enabled: bool | None = None,
    uw_flow_override_enabled: bool | None = None,
    uw_recovery_probe_override_enabled: bool | None = None,
    flow_freshness_reason_code: str | None = None,
    avg_dollar_volume_20: float | None = None,
    liquid_adv_threshold: float | None = None,
    liquid_underlying: bool | None = None,
    output_path: Path | None = None,
) -> NearMissRecord:
    """Record a near-miss for stale CALL freshness rejections.

    Symmetric with persist_same_bar_bearish_near_miss but side="CALL".
    """
    record = build_near_miss_record(
        timestamp=timestamp,
        symbol=symbol,
        side="CALL",
        reject_stage=reject_stage,
        reject_reason=reject_reason,
        rv_actual=rv_actual,
        rv_threshold=rv_threshold,
        intraday_chg_actual=intraday_chg_actual,
        intraday_chg_threshold=intraday_chg_threshold,
        break_distance_actual=break_distance_actual,
        break_distance_threshold=break_distance_threshold,
        spot_price_actual=spot_price_actual,
        flow_primary_detected=flow_primary_detected,
        flow_primary_direction=flow_primary_direction,
        flow_primary_confidence=flow_primary_confidence,
        flow_primary_reason_code=flow_primary_reason_code,
        flow_freshness_qualifies=flow_freshness_qualifies,
        flow_freshness_strong_premium=flow_freshness_strong_premium,
        flow_freshness_confidence=flow_freshness_confidence,
        flow_freshness_confidence_threshold=flow_freshness_confidence_threshold,
        intraday_confirmation_ok=intraday_confirmation_ok,
        recovery_regime_active=recovery_regime_active,
        uw_flow_primary_mode_enabled=uw_flow_primary_mode_enabled,
        uw_flow_override_enabled=uw_flow_override_enabled,
        uw_recovery_probe_override_enabled=uw_recovery_probe_override_enabled,
        flow_freshness_reason_code=flow_freshness_reason_code,
        avg_dollar_volume_20=avg_dollar_volume_20,
        liquid_adv_threshold=liquid_adv_threshold,
        liquid_underlying=liquid_underlying,
    )
    append_near_miss_csv(record, output_path=output_path)
    return record


def _bar_timestamp(bar: Bar | Any) -> datetime | None:
    ts = getattr(bar, "bar_time", None)
    if ts is None:
        ts = getattr(bar, "timestamp", None)
    if ts is None:
        return None
    if ts.tzinfo is None:
        return ts.replace(tzinfo=UTC)
    return ts


def _target_close(
    bars: list[Bar | Any],
    *,
    target_time: datetime,
    bar_minutes: int,
) -> float | None:
    for bar in sorted(bars, key=lambda b: _bar_timestamp(b) or datetime.max.replace(tzinfo=UTC)):
        ts = _bar_timestamp(bar)
        if ts is None:
            continue
        if ts + timedelta(minutes=bar_minutes) >= target_time:
            return float(bar.close)
    return None


def compute_forward_returns_from_bars(
    *,
    timestamp: datetime | str,
    base_price: float | None,
    bars: list[Bar | Any],
    bar_minutes: int = 1,
) -> dict[str, float | None]:
    if isinstance(timestamp, str):
        ts = datetime.fromisoformat(timestamp)
    else:
        ts = timestamp
    ts = _coerce_timestamp(ts)
    if base_price is None or base_price <= 0:
        return {
            "fwd_5m_return": None,
            "fwd_15m_return": None,
            "fwd_30m_return": None,
        }

    def _ret(minutes: int) -> float | None:
        target_price = _target_close(
            bars,
            target_time=ts + timedelta(minutes=minutes),
            bar_minutes=bar_minutes,
        )
        if target_price is None or base_price <= 0:
            return None
        return (target_price / base_price) - 1.0

    return {
        "fwd_5m_return": _ret(5),
        "fwd_15m_return": _ret(15),
        "fwd_30m_return": _ret(30),
    }


async def enrich_near_miss_rows(
    rows: list[dict[str, str]],
    *,
    fetch_bars: Callable[[str, str, datetime, datetime], Awaitable[list[Bar | Any]]],
) -> list[dict[str, Any]]:
    enriched: list[dict[str, Any]] = []
    for row in rows:
        symbol = (row.get("symbol") or "").strip()
        raw_timestamp = row.get("timestamp") or ""
        base_price = None
        if row.get("spot_price_actual") not in {None, ""}:
            base_price = float(row["spot_price_actual"])

        try:
            ts = datetime.fromisoformat(raw_timestamp)
        except ValueError:
            enriched_row = dict(row)
            enriched_row.update(
                {
                    "fwd_5m_return": None,
                    "fwd_15m_return": None,
                    "fwd_30m_return": None,
                }
            )
            enriched.append(enriched_row)
            continue

        start = _coerce_timestamp(ts).astimezone(UTC)
        end = start + timedelta(minutes=35)
        bars = await fetch_bars(symbol, "1Min", start, end, limit=80)
        enriched_row = dict(row)
        enriched_row.update(
            compute_forward_returns_from_bars(
                timestamp=ts,
                base_price=base_price,
                bars=bars,
                bar_minutes=1,
            )
        )
        enriched.append(enriched_row)
    return enriched


def summarize_near_miss_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    by_stage: Counter[str] = Counter()
    by_reason: Counter[str] = Counter()
    all_scores: list[float] = []
    all_15m: list[float] = []
    all_30m: list[float] = []
    uw_bullish_breakout_rows: list[dict[str, Any]] = []

    for row in rows:
        stage = str(row.get("reject_stage") or "unknown")
        reason = str(row.get("reject_reason") or "unknown")
        by_stage[stage] += 1
        by_reason[reason] += 1
        score = _safe_float(row.get("near_miss_score"))
        ret_15 = _safe_float(row.get("fwd_15m_return"))
        ret_30 = _safe_float(row.get("fwd_30m_return"))
        if score is not None:
            all_scores.append(score)
        if ret_15 is not None:
            all_15m.append(ret_15)
        if ret_30 is not None:
            all_30m.append(ret_30)
        flow_detected = str(row.get("flow_primary_detected") or "").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        flow_direction = str(row.get("flow_primary_direction") or "").strip().lower()
        liquid_underlying = str(row.get("liquid_underlying") or "").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        side = str(row.get("side") or "").strip().upper()
        if (
            side == "CALL"
            and "late_after_breakout" in reason
            and flow_detected
            and flow_direction == "bullish"
            and liquid_underlying
        ):
            uw_bullish_breakout_rows.append(row)

    uw_15m = [_safe_float(row.get("fwd_15m_return")) for row in uw_bullish_breakout_rows]
    uw_30m = [_safe_float(row.get("fwd_30m_return")) for row in uw_bullish_breakout_rows]
    uw_scores = [_safe_float(row.get("near_miss_score")) for row in uw_bullish_breakout_rows]
    uw_symbols = Counter(str(row.get("symbol") or "unknown") for row in uw_bullish_breakout_rows)

    return {
        "total_rows": len(rows),
        "avg_near_miss_score": _mean(all_scores) if all_scores else None,
        "avg_fwd_15m_return": _mean(all_15m) if all_15m else None,
        "avg_fwd_30m_return": _mean(all_30m) if all_30m else None,
        "by_stage": dict(by_stage.most_common()),
        "top_reasons": dict(by_reason.most_common(10)),
        "uw_bullish_late_after_breakout_review": {
            "total_rows": len(uw_bullish_breakout_rows),
            "avg_near_miss_score": _mean([v for v in uw_scores if v is not None])
            if any(v is not None for v in uw_scores)
            else None,
            "avg_fwd_15m_return": _mean([v for v in uw_15m if v is not None])
            if any(v is not None for v in uw_15m)
            else None,
            "avg_fwd_30m_return": _mean([v for v in uw_30m if v is not None])
            if any(v is not None for v in uw_30m)
            else None,
            "top_symbols": dict(uw_symbols.most_common(5)),
        },
    }


def load_near_miss_summary(
    *,
    report_path: Path | None = None,
    days: int | None = None,
) -> dict[str, Any]:
    path = _resolve_near_miss_summary_path(report_path)
    if path is None or not path.exists():
        return {}
    with path.open("r", newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    if not rows:
        return {}
    if days is not None and days > 0:
        cutoff = datetime.now(UTC) - timedelta(days=days)
        filtered: list[dict[str, Any]] = []
        for row in rows:
            raw_timestamp = str(row.get("timestamp") or "")
            try:
                ts = datetime.fromisoformat(raw_timestamp)
            except ValueError:
                continue
            ts = _coerce_timestamp(ts)
            if ts >= cutoff:
                filtered.append(row)
        rows = filtered
    if not rows:
        return {}
    return summarize_near_miss_rows(rows)
