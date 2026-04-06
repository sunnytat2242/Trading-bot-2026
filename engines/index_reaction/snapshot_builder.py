from __future__ import annotations

import logging
import math
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from config.settings import IndexReactionConfig, settings
from engines.index_reaction.models import InterestLevel, PriceZone, SessionPositioningSnapshot
from services.uw_normalization import build_uw_context_record, normalize_uw_trade
from services.uw_parsers import (
    coerce_bool,
    coerce_float,
    extract_ticker,
    resolve_strike,
    row_timestamp,
)

logger = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")


@dataclass(slots=True)
class _ScoredFlow:
    strike: float
    score: float
    bias: str
    kind: str
    dte_bucket: str


@dataclass(slots=True)
class _InterestLevelAccumulator:
    level_price: float
    expiry_bucket: str
    total_premium: float = 0.0
    call_premium: float = 0.0
    put_premium: float = 0.0
    volume: int = 0
    open_interest: int = 0
    latest_ts: datetime | None = None
    row_count: int = 0
    off_hours_premium: float = 0.0
    dark_pool_premium: float = 0.0
    spx_context_premium: float = 0.0
    source_symbols: set[str] | None = None
    expiries: set[str] | None = None

    def __post_init__(self) -> None:
        if self.source_symbols is None:
            self.source_symbols = set()
        if self.expiries is None:
            self.expiries = set()


def _resolve_side_key(row: dict[str, Any]) -> str:
    explicit = str(row.get("side") or "").strip().lower()
    if explicit in {"ask", "bid", "mid"}:
        return explicit
    ask_premium = coerce_float(row.get("total_ask_side_prem")) or 0.0
    bid_premium = coerce_float(row.get("total_bid_side_prem")) or 0.0
    mid_premium = coerce_float(row.get("total_mid_side_prem")) or 0.0
    if ask_premium > max(bid_premium, mid_premium):
        return "ask"
    if bid_premium > max(ask_premium, mid_premium):
        return "bid"
    return "mid"


def _session_label(timestamp: datetime | None) -> str:
    if timestamp is None:
        return "unknown"
    ts_et = timestamp.astimezone(ET)
    if ts_et.weekday() >= 5:
        return "off_hours"
    current = ts_et.time()
    if current < datetime.strptime("09:30", "%H:%M").time():
        return "premarket"
    if current >= datetime.strptime("16:00", "%H:%M").time():
        return "postmarket"
    return "regular"


def _is_dark_pool_row(row: dict[str, Any]) -> bool:
    venue = str(row.get("venue") or row.get("exchange") or "").strip().lower()
    trade_kind = str(row.get("trade_kind") or row.get("category") or "").strip().lower()
    return (
        "dark" in venue
        or "ats" in venue
        or "dark_pool" in trade_kind
        or "off_exchange" in trade_kind
    )


def _level_price_from_row(
    *,
    target_symbol: str,
    row: dict[str, Any],
    cfg: IndexReactionConfig,
) -> float | None:
    strike = _normalize_context_strike(
        target_symbol=target_symbol,
        source_symbol=extract_ticker(row),
        strike=resolve_strike(row),
        cfg=cfg,
    )
    if strike is not None and strike > 0:
        return strike
    if _is_dark_pool_row(row):
        for key in ("price", "underlying_price", "trade_price"):
            value = coerce_float(row.get(key))
            if value and value > 0:
                return float(value)
    return None


def _bucket_timestamp(timestamp: datetime, *, window_minutes: int) -> datetime:
    if window_minutes <= 0:
        return timestamp
    minute_bucket = (timestamp.minute // window_minutes) * window_minutes
    return timestamp.replace(minute=minute_bucket, second=0, microsecond=0)


def _aggregate_flow_rows(
    rows: list[dict[str, Any]],
    *,
    cfg: IndexReactionConfig,
) -> list[dict[str, Any]]:
    if cfg.snapshot_aggregate_window_minutes <= 0 or len(rows) <= 1:
        return list(rows)

    grouped: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    for row in rows:
        timestamp = row_timestamp(row)
        bucket = (
            _bucket_timestamp(timestamp, window_minutes=cfg.snapshot_aggregate_window_minutes)
            if timestamp is not None
            else None
        )
        key = (
            extract_ticker(row),
            str(row.get("type") or "").strip().lower(),
            resolve_strike(row),
            str(
                row.get("expiry") or row.get("expiration") or row.get("expiration_date") or ""
            ).strip(),
            _resolve_side_key(row),
            bucket.isoformat() if bucket is not None else "unknown",
        )
        grouped.setdefault(key, []).append(row)

    aggregated: list[dict[str, Any]] = []
    for bucket_rows in grouped.values():
        if len(bucket_rows) == 1:
            aggregated.append(bucket_rows[0])
            continue

        ordered = sorted(
            bucket_rows,
            key=lambda item: row_timestamp(item) or datetime.min.replace(tzinfo=UTC),
        )
        base = dict(ordered[-1])
        ask_total = sum(coerce_float(item.get("total_ask_side_prem")) or 0.0 for item in ordered)
        bid_total = sum(coerce_float(item.get("total_bid_side_prem")) or 0.0 for item in ordered)
        mid_total = sum(coerce_float(item.get("total_mid_side_prem")) or 0.0 for item in ordered)
        premium_total = sum(coerce_float(item.get("total_premium")) or 0.0 for item in ordered)
        volume_total = sum(int(coerce_float(item.get("volume")) or 0.0) for item in ordered)
        open_interest_max = max(
            int(coerce_float(item.get("open_interest")) or 0.0) for item in ordered
        )
        explicit_opening_values = [
            coerce_bool(item.get("all_opening_trades"))
            for item in ordered
            if coerce_bool(item.get("all_opening_trades")) is not None
        ]
        latest_ts = row_timestamp(ordered[-1])
        base["total_ask_side_prem"] = round(ask_total, 4)
        base["total_bid_side_prem"] = round(bid_total, 4)
        base["total_mid_side_prem"] = round(mid_total, 4)
        base["total_premium"] = round(premium_total, 4)
        base["volume"] = volume_total
        base["open_interest"] = open_interest_max
        base["volume_oi_ratio"] = (
            round(volume_total / open_interest_max, 6) if open_interest_max > 0 else None
        )
        base["side"] = _resolve_side_key(base)
        base["has_multileg"] = any(bool(item.get("has_multileg")) for item in ordered)
        if explicit_opening_values:
            base["all_opening_trades"] = all(explicit_opening_values)
        if latest_ts is not None:
            base["created_at"] = latest_ts.isoformat()
        base["_aggregated_row_count"] = len(ordered)
        aggregated.append(base)

    return aggregated


def build_interest_levels(
    *,
    symbol: str,
    flow_rows: list[dict[str, Any]] | None,
    underlying_price: float,
    as_of: datetime | None = None,
    config: IndexReactionConfig | None = None,
    source_symbols: tuple[str, ...] | None = None,
    top_n: int = 15,
) -> tuple[InterestLevel, ...]:
    cfg = config or settings.index_reaction
    snapshot_time = as_of or datetime.now(UTC)
    allowed_symbols = {item.upper() for item in (source_symbols or (symbol.upper(),))}
    symbol_rows: list[dict[str, Any]] = []
    for row in flow_rows or []:
        if not isinstance(row, dict):
            continue
        row_symbol = extract_ticker(row)
        if row_symbol not in allowed_symbols:
            continue
        symbol_rows.append(row)

    aggregated_rows = _aggregate_flow_rows(symbol_rows, cfg=cfg)
    grouped: dict[tuple[float, str], _InterestLevelAccumulator] = {}

    for row in aggregated_rows:
        level_price = _level_price_from_row(target_symbol=symbol, row=row, cfg=cfg)
        if level_price is None or level_price <= 0:
            continue
        ts = row_timestamp(row)
        expiry_bucket = (
            "dark_pool"
            if _is_dark_pool_row(row)
            else _resolve_expiration_bucket(row, as_of=snapshot_time)
        )
        key = (round(level_price, 4), expiry_bucket)
        bucket = grouped.setdefault(
            key,
            _InterestLevelAccumulator(
                level_price=round(level_price, 4), expiry_bucket=expiry_bucket
            ),
        )
        premium = max(coerce_float(row.get("total_premium")) or 0.0, 0.0)
        option_type = str(row.get("type") or "").strip().lower()
        row_symbol = extract_ticker(row)
        bucket.total_premium += premium
        if option_type == "call":
            bucket.call_premium += premium
        elif option_type == "put":
            bucket.put_premium += premium
        bucket.volume += int(coerce_float(row.get("volume")) or 0.0)
        bucket.open_interest = max(
            bucket.open_interest, int(coerce_float(row.get("open_interest")) or 0.0)
        )
        bucket.row_count += int(row.get("_aggregated_row_count") or 1)
        bucket.source_symbols.add(row_symbol)
        raw_expiry = str(
            row.get("expiry") or row.get("expiration") or row.get("expiration_date") or ""
        ).strip()
        if raw_expiry:
            bucket.expiries.add(raw_expiry)
        if ts is not None and (bucket.latest_ts is None or ts > bucket.latest_ts):
            bucket.latest_ts = ts
        session_label = _session_label(ts)
        if session_label != "regular":
            bucket.off_hours_premium += premium
        if _is_dark_pool_row(row):
            bucket.dark_pool_premium += premium
        if symbol.upper() == "SPY" and row_symbol in set(cfg.spy_context_symbols):
            bucket.spx_context_premium += premium

    if not grouped:
        return ()

    premiums = sorted(
        bucket.total_premium for bucket in grouped.values() if bucket.total_premium > 0
    )
    median_premium = premiums[len(premiums) // 2] if premiums else 1.0

    levels: list[InterestLevel] = []
    for bucket in grouped.values():
        if bucket.total_premium <= 0:
            continue
        distance_pct = (
            abs(bucket.level_price - underlying_price) / underlying_price
            if underlying_price > 0
            else None
        )
        spot_scale = max(cfg.near_atm_pct * 2.0, 0.0025)
        spot_weight = (
            math.exp(-(distance_pct or 0.0) / spot_scale) if distance_pct is not None else 0.6
        )
        recency_minutes = (
            max((snapshot_time - bucket.latest_ts).total_seconds() / 60.0, 0.0)
            if bucket.latest_ts is not None
            else None
        )
        recency_weight = (
            math.exp(-(recency_minutes or 0.0) / 360.0) if recency_minutes is not None else 0.7
        )
        expiry_weight = {
            "0_3d": 1.2,
            "4_14d": 1.0,
            "15d_plus": 0.75,
            "dark_pool": 0.9,
            "unknown": 0.8,
        }.get(bucket.expiry_bucket, 0.8)
        off_hours_share = (
            bucket.off_hours_premium / bucket.total_premium if bucket.total_premium > 0 else 0.0
        )
        off_hours_weight = 1.0 - (0.25 * off_hours_share)
        context_share = (
            bucket.spx_context_premium / bucket.total_premium if bucket.total_premium > 0 else 0.0
        )
        source_reinforcement = (
            1.0
            + (0.12 * max(len(bucket.expiries) - 1, 0))
            + (0.10 * max(len(bucket.source_symbols) - 1, 0))
        )
        context_reinforcement = 1.0 + (0.20 * context_share)
        premium_norm = math.log1p(bucket.total_premium) / max(math.log1p(median_premium), 1.0)
        importance = (
            premium_norm
            * spot_weight
            * recency_weight
            * expiry_weight
            * off_hours_weight
            * source_reinforcement
            * context_reinforcement
        )
        volume_oi_ratio = (
            round(bucket.volume / bucket.open_interest, 6) if bucket.open_interest > 0 else None
        )
        levels.append(
            InterestLevel(
                symbol=symbol.upper(),
                level_price=round(bucket.level_price, 2),
                expiry_bucket=bucket.expiry_bucket,
                source_mix=tuple(sorted(bucket.source_symbols)),
                importance_score=round(importance, 4),
                total_premium=round(bucket.total_premium, 2),
                call_premium=round(bucket.call_premium, 2),
                put_premium=round(bucket.put_premium, 2),
                volume=bucket.volume,
                open_interest=bucket.open_interest,
                volume_oi_ratio=volume_oi_ratio,
                recency_minutes=round(recency_minutes, 2) if recency_minutes is not None else None,
                distance_from_spot_pct=round(distance_pct * 100.0, 4)
                if distance_pct is not None
                else None,
                row_count=bucket.row_count,
                distinct_expiry_count=len(bucket.expiries),
                off_hours_contribution=round(off_hours_share, 4),
                dark_pool_contribution=round(bucket.dark_pool_premium / bucket.total_premium, 4)
                if bucket.total_premium > 0
                else 0.0,
                spx_context_reinforcement=round(context_share, 4),
            )
        )

    levels.sort(
        key=lambda item: (
            item.importance_score,
            item.total_premium,
            -abs(item.distance_from_spot_pct or 0.0),
        ),
        reverse=True,
    )
    return tuple(levels[:top_n])


def _actionability_blockers(normalized: dict[str, Any]) -> tuple[str, ...]:
    blockers: list[str] = []
    if str(normalized.get("directional_confidence") or "") == "context_only":
        blockers.append("directional_context_only")
    if bool(normalized.get("likely_closing_flow")):
        blockers.append("likely_closing_flow")
    if bool(normalized.get("multileg_heavy")):
        blockers.append("multileg_heavy")
    if (
        bool(normalized.get("index_macro_proxy"))
        and str(normalized.get("execution_quality") or "") != "ask_aggressive"
    ):
        blockers.append("index_non_ask_execution")
    if str(normalized.get("bullish_bearish_bias") or "") == "mixed":
        blockers.append("mixed_bias")
    return tuple(blockers)


def _is_context_inference_candidate(
    normalized: dict[str, Any],
    *,
    cfg: IndexReactionConfig,
) -> bool:
    if not cfg.snapshot_allow_context_inference:
        return False
    if str(normalized.get("directional_confidence") or "") != "context_only":
        return False
    if str(normalized.get("bullish_bearish_bias") or "") not in {"bullish", "bearish"}:
        return False
    if str(normalized.get("execution_quality") or "") != "ask_aggressive":
        return False
    if bool(normalized.get("multileg_heavy")):
        return False
    if bool(normalized.get("stale_flow_flag")):
        return False
    premium = max(float(normalized.get("premium_total") or 0.0), 0.0)
    return premium >= cfg.snapshot_context_min_premium


def _is_actionable_zone_flow(
    normalized: dict[str, Any],
    *,
    cfg: IndexReactionConfig,
) -> bool:
    directional_confidence = str(normalized.get("directional_confidence") or "")
    if directional_confidence == "context_only":
        return _is_context_inference_candidate(normalized, cfg=cfg)
    if bool(normalized.get("likely_closing_flow")):
        return False
    return True


def _is_zone_building_flow(
    normalized: dict[str, Any],
    *,
    score: float,
    cfg: IndexReactionConfig,
) -> bool:
    if score <= 0.0:
        return False
    if not cfg.snapshot_dual_channel_mode:
        return _is_actionable_zone_flow(normalized, cfg=cfg)

    premium = max(float(normalized.get("premium_total") or 0.0), 0.0)
    if premium < cfg.snapshot_zone_min_premium:
        return False

    bias = str(normalized.get("bullish_bearish_bias") or "")
    if bias not in {"bullish", "bearish"}:
        return False

    if (
        cfg.snapshot_zone_require_ask_aggressive
        and str(normalized.get("execution_quality") or "") != "ask_aggressive"
    ):
        return False

    directional_confidence = str(normalized.get("directional_confidence") or "")
    if directional_confidence == "context_only":
        return _is_context_inference_candidate(normalized, cfg=cfg)

    return _is_actionable_zone_flow(normalized, cfg=cfg)


def _resolve_expiration_bucket(row: dict[str, Any], *, as_of: datetime) -> str:
    raw = row.get("expiration") or row.get("expiry") or row.get("expiration_date")
    text = str(raw or "").strip()
    if not text:
        return "unknown"
    try:
        expiry = datetime.fromisoformat(text[:10]).date()
    except ValueError:
        return "unknown"
    dte = (expiry - as_of.date()).days
    if dte <= 3:
        return "0_3d"
    if dte <= 14:
        return "4_14d"
    return "15d_plus"


def _score_normalized_flow(
    normalized: dict[str, Any],
    *,
    strike: float | None,
    underlying_price: float,
    cfg: IndexReactionConfig,
) -> float:
    premium = max(float(normalized.get("premium_total") or 0.0), 0.0)
    inferred_context = _is_context_inference_candidate(normalized, cfg=cfg)
    premium_floor = cfg.snapshot_context_min_premium if inferred_context else cfg.min_flow_premium
    if premium < premium_floor:
        return 0.0

    score = math.log10(max(premium, 1.0) / premium_floor + 1.0) * 3.0
    if inferred_context:
        score *= cfg.snapshot_context_score_multiplier

    opening_confidence = str(normalized.get("opening_confidence") or "")
    if opening_confidence == "opening_confirmed":
        score += 1.5
    elif opening_confidence == "likely_opening":
        score += 0.75

    vol_oi_quality = str(normalized.get("vol_oi_quality_label") or "")
    if vol_oi_quality == "strong":
        score += 1.5
    elif vol_oi_quality == "supported":
        score += 0.75

    if bool(normalized.get("multileg_heavy")):
        score -= 1.0
    if bool(normalized.get("stale_flow_flag")):
        score -= 1.5

    if strike is not None and underlying_price > 0:
        distance_pct = abs(strike - underlying_price) / underlying_price
        if distance_pct <= cfg.near_atm_pct:
            score += 0.75

    market_tide_alignment = str(normalized.get("market_tide_alignment") or "")
    if market_tide_alignment == "supportive":
        score += 0.5
    elif market_tide_alignment == "contradictory":
        score -= 0.5

    return round(max(score, 0.0), 4)


def _cluster_zones(
    flows: list[_ScoredFlow],
    *,
    top_n: int,
    cluster_width_pct: float,
) -> tuple[PriceZone, ...]:
    if not flows:
        return ()

    ordered = sorted(flows, key=lambda item: item.strike)
    clusters: list[list[_ScoredFlow]] = []
    current: list[_ScoredFlow] = []

    for flow in ordered:
        if not current:
            current = [flow]
            continue
        anchor = current[-1].strike
        threshold = max(anchor * cluster_width_pct, 0.5)
        if abs(flow.strike - anchor) <= threshold:
            current.append(flow)
        else:
            clusters.append(current)
            current = [flow]
    if current:
        clusters.append(current)

    zones: list[PriceZone] = []
    for cluster in clusters:
        total_score = sum(item.score for item in cluster)
        if total_score <= 0:
            continue
        weighted_level = sum(item.strike * item.score for item in cluster) / total_score
        bias_counts = Counter(item.bias for item in cluster if item.bias)
        kind = cluster[0].kind
        zones.append(
            PriceZone(
                level=round(weighted_level, 2),
                strength=round(min(total_score / 8.0, 1.0), 4),
                score=round(total_score, 4),
                hit_count=len(cluster),
                kind=kind,
                dominant_bias=bias_counts.most_common(1)[0][0] if bias_counts else "mixed",
            )
        )

    zones.sort(key=lambda item: (item.score, item.hit_count, item.level), reverse=True)
    return tuple(zones[:top_n])


def _classify_snapshot_state(
    *,
    bullish_score: float,
    bearish_score: float,
    min_zone_score: float,
) -> str:
    if bullish_score >= min_zone_score and bearish_score >= min_zone_score:
        dominant = max(bullish_score, bearish_score)
        trailing = min(bullish_score, bearish_score)
        if trailing > 0 and dominant / trailing <= 1.5:
            return "compression"
    if bullish_score >= max(bearish_score * 1.5, min_zone_score):
        return "bullish_pressure"
    if bearish_score >= max(bullish_score * 1.5, min_zone_score):
        return "bearish_pressure"
    return "neutral"


def _compute_confidence(*, bullish_score: float, bearish_score: float, zone_count: int) -> float:
    total = bullish_score + bearish_score
    if total <= 0:
        return 0.0
    separation = abs(bullish_score - bearish_score) / total
    coverage = min(total / 12.0, 1.0)
    zone_factor = min(zone_count / 4.0, 1.0)
    confidence = 0.25 + (0.45 * separation) + (0.20 * coverage) + (0.10 * zone_factor)
    return round(min(confidence, 1.0), 4)


def _normalize_context_strike(
    *,
    target_symbol: str,
    source_symbol: str,
    strike: float | None,
    cfg: IndexReactionConfig,
) -> float | None:
    if strike is None:
        return None
    if target_symbol.upper() == "SPY" and source_symbol.upper() in set(cfg.spy_context_symbols):
        return round(strike / 10.0, 4)
    return strike


def build_session_positioning_snapshot(
    *,
    symbol: str,
    flow_rows: list[dict[str, Any]] | None,
    source_symbols: tuple[str, ...] | None = None,
    underlying_price: float,
    market_tide_rows: list[dict[str, Any]] | None = None,
    as_of: datetime | None = None,
    config: IndexReactionConfig | None = None,
) -> SessionPositioningSnapshot:
    cfg = config or settings.index_reaction
    snapshot_time = as_of or datetime.now(UTC)
    allowed_symbols = {item.upper() for item in (source_symbols or (symbol.upper(),))}
    symbol_rows: list[dict[str, Any]] = []
    normalized_rows: list[dict[str, Any]] = []
    scored_support: list[_ScoredFlow] = []
    scored_resistance: list[_ScoredFlow] = []
    bullish_score = 0.0
    bearish_score = 0.0
    expiration_profile: Counter[str] = Counter()
    bias_counts: Counter[str] = Counter()
    directional_confidence_counts: Counter[str] = Counter()
    opening_confidence_counts: Counter[str] = Counter()
    usage_mode_counts: Counter[str] = Counter()
    actionability_blocker_counts: Counter[str] = Counter()
    likely_closing_count = 0
    invalid_strike_count = 0
    low_score_count = 0
    actionable_flow_count = 0
    inferred_actionable_flow_count = 0

    for row in flow_rows or []:
        if not isinstance(row, dict):
            continue
        row_symbol = extract_ticker(row)
        if row_symbol not in allowed_symbols:
            continue
        symbol_rows.append(row)

    aggregated_rows = _aggregate_flow_rows(symbol_rows, cfg=cfg)

    for row in aggregated_rows:
        row_symbol = extract_ticker(row)
        strike = _normalize_context_strike(
            target_symbol=symbol,
            source_symbol=row_symbol,
            strike=resolve_strike(row),
            cfg=cfg,
        )
        if strike is None or strike <= 0.0:
            invalid_strike_count += 1
            continue

        normalized = normalize_uw_trade(
            row,
            render_time=snapshot_time,
            report_window_start=None,
            report_window_end=None,
        )
        score = _score_normalized_flow(
            normalized,
            strike=strike,
            underlying_price=underlying_price,
            cfg=cfg,
        )
        directional_confidence = str(normalized.get("directional_confidence") or "")
        opening_confidence = str(normalized.get("opening_confidence") or "")
        usage_mode = str(normalized.get("usage_mode") or "")
        if directional_confidence:
            directional_confidence_counts[directional_confidence] += 1
        if opening_confidence:
            opening_confidence_counts[opening_confidence] += 1
        if usage_mode:
            usage_mode_counts[usage_mode] += 1

        if score <= 0.0:
            low_score_count += 1
            continue

        bias = str(normalized.get("bullish_bearish_bias") or "mixed")
        kind = "support" if strike <= underlying_price else "resistance"
        dte_bucket = _resolve_expiration_bucket(row, as_of=snapshot_time)
        expiration_profile[dte_bucket] += 1
        normalized_rows.append(normalized)
        bias_counts[bias] += 1
        if bool(normalized.get("likely_closing_flow")):
            likely_closing_count += 1

        blockers = _actionability_blockers(normalized)
        inferred_actionable = _is_context_inference_candidate(normalized, cfg=cfg)
        if not _is_zone_building_flow(normalized, score=score, cfg=cfg):
            actionability_blocker_counts.update(blockers)
            continue

        actionable_flow_count += 1
        if inferred_actionable:
            inferred_actionable_flow_count += 1
        scored = _ScoredFlow(
            strike=strike,
            score=score,
            bias=bias,
            kind=kind,
            dte_bucket=dte_bucket,
        )
        if kind == "support":
            scored_support.append(scored)
        else:
            scored_resistance.append(scored)

        if bias == "bullish":
            bullish_score += score
        elif bias == "bearish":
            bearish_score += score

    support_zones = _cluster_zones(
        scored_support,
        top_n=cfg.zone_top_n,
        cluster_width_pct=cfg.zone_cluster_width_pct,
    )
    resistance_zones = _cluster_zones(
        scored_resistance,
        top_n=cfg.zone_top_n,
        cluster_width_pct=cfg.zone_cluster_width_pct,
    )
    state = _classify_snapshot_state(
        bullish_score=bullish_score,
        bearish_score=bearish_score,
        min_zone_score=cfg.min_zone_score,
    )

    overall_context = build_uw_context_record(
        symbol=symbol.upper(),
        rows=symbol_rows,
        market_tide_rows=market_tide_rows,
        render_time=snapshot_time,
    )
    market_tide_bias = (
        str(overall_context.get("market_tide_alignment") or "unavailable")
        if overall_context is not None
        else "unavailable"
    )

    if symbol_rows and (
        actionable_flow_count == 0
        or state == "neutral"
        or not support_zones
        or not resistance_zones
    ):
        logger.info(
            "[index_reaction] Snapshot build diag %s rows=%s aggregated=%s invalid_strike=%s low_score=%s "
            "scored=%s actionable=%s inferred=%s support=%s resistance=%s state=%s "
            "directional=%s opening=%s usage=%s blockers=%s",
            symbol.upper(),
            len(symbol_rows),
            len(aggregated_rows),
            invalid_strike_count,
            low_score_count,
            len(normalized_rows),
            actionable_flow_count,
            inferred_actionable_flow_count,
            len(support_zones),
            len(resistance_zones),
            state,
            dict(directional_confidence_counts),
            dict(opening_confidence_counts),
            dict(usage_mode_counts),
            dict(actionability_blocker_counts),
        )

    return SessionPositioningSnapshot(
        symbol=symbol.upper(),
        created_at=snapshot_time,
        valid_until=snapshot_time + timedelta(hours=cfg.snapshot_ttl_hours),
        state=state,
        confidence=_compute_confidence(
            bullish_score=bullish_score,
            bearish_score=bearish_score,
            zone_count=len(support_zones) + len(resistance_zones),
        ),
        pressure_score=round(bullish_score - bearish_score, 4),
        bullish_flow_score=round(bullish_score, 4),
        bearish_flow_score=round(bearish_score, 4),
        support_zones=support_zones,
        resistance_zones=resistance_zones,
        market_tide_bias=market_tide_bias,
        expiration_profile=dict(expiration_profile),
        source_flow_count=len(normalized_rows),
        source_rows_considered=len(symbol_rows),
        invalid_strike_flow_count=int(invalid_strike_count),
        low_score_flow_count=int(low_score_count),
        actionable_flow_count=int(actionable_flow_count),
        inferred_actionable_flow_count=int(inferred_actionable_flow_count),
        bullish_flow_count=int(bias_counts.get("bullish", 0)),
        bearish_flow_count=int(bias_counts.get("bearish", 0)),
        mixed_flow_count=int(bias_counts.get("mixed", 0)),
        context_only_flow_count=int(directional_confidence_counts.get("context_only", 0)),
        likely_closing_flow_count=int(likely_closing_count),
        directional_confidence_profile=dict(directional_confidence_counts),
        opening_confidence_profile=dict(opening_confidence_counts),
        usage_mode_profile=dict(usage_mode_counts),
        actionability_blocker_profile=dict(actionability_blocker_counts),
        invalidation_reason="snapshot expires or zones materially change",
    )
