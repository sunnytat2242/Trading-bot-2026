from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from config.settings import IndexReactionConfig, settings
from engines.index_reaction.models import PriceZone, SessionPositioningSnapshot
from services.uw_normalization import build_uw_context_record, normalize_uw_trade
from services.uw_parsers import extract_ticker, resolve_strike


@dataclass(slots=True)
class _ScoredFlow:
    strike: float
    score: float
    bias: str
    kind: str
    dte_bucket: str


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
    if premium < cfg.min_flow_premium:
        return 0.0

    score = math.log10(max(premium, 1.0) / cfg.min_flow_premium + 1.0) * 3.0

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
    likely_closing_count = 0

    for row in flow_rows or []:
        if not isinstance(row, dict):
            continue
        row_symbol = extract_ticker(row)
        if row_symbol not in allowed_symbols:
            continue
        symbol_rows.append(row)

        strike = _normalize_context_strike(
            target_symbol=symbol,
            source_symbol=row_symbol,
            strike=resolve_strike(row),
            cfg=cfg,
        )
        if strike is None or strike <= 0.0:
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
        if score <= 0.0:
            continue

        bias = str(normalized.get("bullish_bearish_bias") or "mixed")
        directional_confidence = str(normalized.get("directional_confidence") or "")
        kind = "support" if strike <= underlying_price else "resistance"
        dte_bucket = _resolve_expiration_bucket(row, as_of=snapshot_time)
        expiration_profile[dte_bucket] += 1
        normalized_rows.append(normalized)
        bias_counts[bias] += 1
        if directional_confidence:
            directional_confidence_counts[directional_confidence] += 1
        if bool(normalized.get("likely_closing_flow")):
            likely_closing_count += 1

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
        bullish_flow_count=int(bias_counts.get("bullish", 0)),
        bearish_flow_count=int(bias_counts.get("bearish", 0)),
        mixed_flow_count=int(bias_counts.get("mixed", 0)),
        context_only_flow_count=int(directional_confidence_counts.get("context_only", 0)),
        likely_closing_flow_count=int(likely_closing_count),
        invalidation_reason="snapshot expires or zones materially change",
    )
