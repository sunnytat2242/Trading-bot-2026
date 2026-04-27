from __future__ import annotations

import csv
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from core.clock import market_clock
from core.models import Bar
from engine.intraday_trigger import IntradayTriggerResult
from engine.near_miss import compute_forward_returns_from_bars

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SHADOW_EVENT_PATH = PROJECT_ROOT / "logs" / "early_sector_shadow.csv"
SHADOW_EVENT_FIELDS = (
    "trade_date",
    "observed_at_et",
    "ticker",
    "symbol",
    "side",
    "lane",
    "sector_heat_score",
    "early_momentum_score",
    "orb_triggered",
    "orb_reason_code",
    "orb_trigger_time_et",
    "entry_underlying_price",
    "fwd_5m_return",
    "fwd_15m_return",
    "fwd_30m_return",
    "option_return_30m",
    "underlying_return_30m",
)


@dataclass(frozen=True, slots=True)
class EarlyMomentumCandidateInput:
    ticker: str
    sector_name: str
    sector_heat_score: float
    sector_heat_rank: int
    intraday_return: float
    relative_strength_vs_sector: float
    distance_to_20d_high_pct: float
    vwap_relation_pct: float
    time_adjusted_rvol: float
    avg_dollar_volume_20: float
    option_spread_pct: float
    is_leveraged_etf: bool = False
    catalyst_score: float = 0.0
    flow_alignment: float = 0.0


@dataclass(frozen=True, slots=True)
class EarlyMomentumCandidate:
    ticker: str
    sector_name: str
    admitted: bool
    score: float
    rank: int
    entry_lane: str
    reason_codes: tuple[str, ...]
    allow_credit_spreads: bool
    fingerprint: dict[str, Any]


@dataclass(frozen=True, slots=True)
class CapacityDecision:
    candidate: EarlyMomentumCandidate
    action: str
    reason: str
    reserved_capacity_used: float
    capacity_remaining: float


def _clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return max(low, min(high, value))


def _score_candidate(data: EarlyMomentumCandidateInput) -> float:
    heat = _clamp(data.sector_heat_score)
    rs = _clamp(data.relative_strength_vs_sector / 0.01 * 100.0)
    proximity = _clamp(100.0 - abs(data.distance_to_20d_high_pct) / 0.03 * 100.0)
    vwap = 100.0 if data.vwap_relation_pct >= 0 else 0.0
    rvol = _clamp(data.time_adjusted_rvol / 2.0 * 100.0)
    intraday = _clamp(data.intraday_return / 0.012 * 100.0)
    liquidity = _clamp(data.avg_dollar_volume_20 / 100_000_000.0 * 100.0)
    spread = _clamp(100.0 - data.option_spread_pct / 0.10 * 100.0)
    catalyst = _clamp(data.catalyst_score * 100.0)
    flow = _clamp(data.flow_alignment * 100.0)
    return round(
        heat * 0.25
        + rs * 0.05
        + proximity * 0.20
        + vwap * 0.15
        + rvol * 0.15
        + intraday * 0.10
        + liquidity * 0.05
        + spread * 0.05
        + catalyst * 0.03
        + flow * 0.02,
        4,
    )


def evaluate_early_momentum_candidate(
    data: EarlyMomentumCandidateInput,
    *,
    min_sector_heat_score: float = 70.0,
    min_entry_score: float = 80.0,
    min_time_adjusted_rvol: float = 1.2,
    min_intraday_move_pct: float = 0.003,
    min_avg_dollar_volume_20: float = 100_000_000.0,
    min_distance_to_20d_high_pct: float = -0.02,
    max_distance_above_20d_high_pct: float = 0.01,
    max_option_spread_pct: float = 0.08,
    block_leveraged_etf_options: bool = True,
) -> EarlyMomentumCandidate:
    score = _score_candidate(data)
    reason_codes: list[str] = []
    if data.sector_heat_score < min_sector_heat_score:
        reason_codes.append("sector_heat_below_threshold")
    if score < min_entry_score:
        reason_codes.append("early_momentum_score_below_threshold")
    if data.time_adjusted_rvol < min_time_adjusted_rvol:
        reason_codes.append("rvol_below_threshold")
    if data.intraday_return < min_intraday_move_pct:
        reason_codes.append("intraday_move_below_threshold")
    if data.avg_dollar_volume_20 < min_avg_dollar_volume_20:
        reason_codes.append("avg_dollar_volume_below_threshold")
    if data.distance_to_20d_high_pct < min_distance_to_20d_high_pct:
        reason_codes.append("too_far_below_20d_high")
    if data.distance_to_20d_high_pct > max_distance_above_20d_high_pct:
        reason_codes.append("already_extended_above_20d_high")
    if data.vwap_relation_pct < 0:
        reason_codes.append("below_vwap")
    if data.option_spread_pct > max_option_spread_pct:
        reason_codes.append("option_spread_too_wide")
    if data.is_leveraged_etf and block_leveraged_etf_options:
        reason_codes.append("leveraged_etf_options_blocked")

    admitted = not reason_codes
    if admitted:
        reason_codes.append("early_sector_watchlist")

    fingerprint: dict[str, Any] = {
        "entry_lane": "early_sector_momentum",
        "entry_underlying_price": 0.0,
        "sector_heat_score": float(data.sector_heat_score),
        "sector_heat_rank": int(data.sector_heat_rank),
        "sector_heat_basket": data.sector_name,
        "early_momentum_score": score,
        "early_momentum_reason_codes": list(reason_codes),
        "relative_strength_vs_sector": float(data.relative_strength_vs_sector),
        "distance_to_20d_high_pct": float(data.distance_to_20d_high_pct),
        "vwap_relation_pct": float(data.vwap_relation_pct),
        "time_adjusted_rvol": float(data.time_adjusted_rvol),
        "allow_credit_spreads": False,
    }
    return EarlyMomentumCandidate(
        ticker=data.ticker.upper(),
        sector_name=data.sector_name,
        admitted=admitted,
        score=score,
        rank=0,
        entry_lane="early_sector_momentum",
        reason_codes=tuple(reason_codes),
        allow_credit_spreads=False,
        fingerprint=fingerprint,
    )


def merge_orb_result(
    candidate: EarlyMomentumCandidate,
    orb_result: IntradayTriggerResult,
) -> EarlyMomentumCandidate:
    if not candidate.admitted:
        return candidate
    fingerprint = dict(candidate.fingerprint)
    fingerprint.update(
        {
            "orb_enabled": True,
            "orb_triggered": bool(orb_result.triggered),
            "orb_direction": orb_result.direction,
            "orb_high": float(orb_result.orb_high),
            "orb_low": float(orb_result.orb_low),
            "orb_trigger_time_et": orb_result.trigger_time_et,
            "orb_trigger_volume_ratio": float(orb_result.volume_ratio),
            "orb_reason_code": orb_result.reason_code,
        }
    )
    reason_codes = list(candidate.reason_codes)
    if orb_result.triggered:
        reason_codes.append("orb_confirmed")
    else:
        reason_codes.append(orb_result.reason_code)
    return replace(
        candidate,
        admitted=bool(orb_result.triggered),
        reason_codes=tuple(reason_codes),
        fingerprint=fingerprint,
    )


def rank_early_momentum_candidates(
    candidates: list[EarlyMomentumCandidate],
) -> list[EarlyMomentumCandidate]:
    eligible = [candidate for candidate in candidates if candidate.admitted]
    ranked = sorted(eligible, key=lambda item: item.score, reverse=True)
    return [replace(candidate, rank=idx) for idx, candidate in enumerate(ranked, start=1)]


def apply_momentum_capacity_reservation(
    ranked_candidates: list[EarlyMomentumCandidate],
    *,
    daily_premium_capacity: float,
    reserved_capacity_pct: float,
    starter_premium: float,
    max_entries: int,
) -> list[CapacityDecision]:
    reserved_capacity = max(0.0, daily_premium_capacity * reserved_capacity_pct)
    used = 0.0
    decisions: list[CapacityDecision] = []
    for candidate in ranked_candidates:
        fingerprint = dict(candidate.fingerprint)
        if len([item for item in decisions if item.action == "reserve_for_entry"]) >= max_entries:
            fingerprint["opportunity_cost_skip_reason"] = "opportunity_cost_lower_rank"
            skipped = replace(candidate, fingerprint=fingerprint)
            decisions.append(
                CapacityDecision(skipped, "skip", "opportunity_cost_lower_rank", used, 0.0)
            )
            continue
        if used + starter_premium > reserved_capacity:
            fingerprint["opportunity_cost_skip_reason"] = "risk_capacity_reserved_or_full"
            skipped = replace(candidate, fingerprint=fingerprint)
            decisions.append(
                CapacityDecision(skipped, "skip", "risk_capacity_reserved_or_full", used, 0.0)
            )
            continue
        used += starter_premium
        fingerprint["reserved_momentum_capacity_used"] = used
        fingerprint["momentum_capacity_remaining"] = max(0.0, reserved_capacity - used)
        fingerprint["opportunity_rank"] = candidate.rank
        reserved = replace(candidate, fingerprint=fingerprint)
        decisions.append(
            CapacityDecision(
                reserved,
                "reserve_for_entry",
                "reserved_for_top_ranked_momentum",
                used,
                max(0.0, reserved_capacity - used),
            )
        )
    return decisions


def build_shadow_event_row(
    candidate: EarlyMomentumCandidate,
    *,
    observed_at: datetime,
    option_return_30m: float | None = None,
    underlying_return_30m: float | None = None,
) -> dict[str, Any]:
    observed_et = market_clock.to_et(observed_at)
    return {
        "trade_date": observed_et.date().isoformat(),
        "observed_at_et": observed_et.isoformat(),
        "ticker": candidate.ticker,
        "symbol": candidate.ticker,
        "side": "CALL",
        "lane": candidate.entry_lane,
        "sector_heat_score": candidate.fingerprint.get("sector_heat_score"),
        "early_momentum_score": candidate.score,
        "orb_triggered": candidate.fingerprint.get("orb_triggered", False),
        "orb_reason_code": candidate.fingerprint.get("orb_reason_code", ""),
        "orb_trigger_time_et": candidate.fingerprint.get("orb_trigger_time_et", ""),
        "entry_underlying_price": candidate.fingerprint.get("entry_underlying_price", ""),
        "fwd_5m_return": "",
        "fwd_15m_return": "",
        "fwd_30m_return": "",
        "option_return_30m": option_return_30m,
        "underlying_return_30m": underlying_return_30m,
    }


def append_shadow_event_row(
    row: dict[str, Any],
    *,
    path: Path = DEFAULT_SHADOW_EVENT_PATH,
    dedupe: bool = True,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_header = not path.exists() or path.stat().st_size == 0
    normalized = {field: row.get(field, "") for field in SHADOW_EVENT_FIELDS}
    if dedupe and path.exists() and path.stat().st_size > 0:
        dedupe_key = (
            str(normalized.get("trade_date") or ""),
            str(normalized.get("ticker") or ""),
            str(normalized.get("orb_reason_code") or ""),
            str(normalized.get("orb_trigger_time_et") or ""),
        )
        with path.open(newline="", encoding="utf-8") as handle:
            for existing in csv.DictReader(handle):
                existing_key = (
                    str(existing.get("trade_date") or ""),
                    str(existing.get("ticker") or ""),
                    str(existing.get("orb_reason_code") or ""),
                    str(existing.get("orb_trigger_time_et") or ""),
                )
                if existing_key == dedupe_key:
                    return path
    with path.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(SHADOW_EVENT_FIELDS))
        if write_header:
            writer.writeheader()
        writer.writerow(normalized)
    return path


def _safe_float(value: Any) -> float | None:
    if value in {None, ""}:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _row_timestamp(row: dict[str, Any]) -> datetime | None:
    raw = row.get("observed_at_et") or row.get("timestamp") or ""
    if not raw:
        return None
    try:
        ts = datetime.fromisoformat(str(raw))
    except ValueError:
        return None
    if ts.tzinfo is None:
        return ts.replace(tzinfo=UTC)
    return ts


async def enrich_shadow_event_rows(
    rows: list[dict[str, Any]],
    *,
    fetch_bars: Callable[[str, str, datetime, datetime], Awaitable[list[Bar | Any]]],
) -> list[dict[str, Any]]:
    enriched: list[dict[str, Any]] = []
    for row in rows:
        enriched_row = dict(row)
        symbol = str(row.get("ticker") or row.get("symbol") or "").strip().upper()
        ts = _row_timestamp(row)
        base_price = _safe_float(row.get("entry_underlying_price"))
        if base_price is None:
            base_price = _safe_float(row.get("orb_trigger_close"))
        if base_price is None:
            base_price = _safe_float(row.get("trigger_bar_close"))

        if not symbol or ts is None or base_price is None:
            enriched_row.update(
                {
                    "fwd_5m_return": None,
                    "fwd_15m_return": None,
                    "fwd_30m_return": None,
                    "underlying_return_30m": row.get("underlying_return_30m") or None,
                }
            )
            enriched.append(enriched_row)
            continue

        start = ts.astimezone(UTC)
        end = start + timedelta(minutes=35)
        bars = await fetch_bars(symbol, "1Min", start, end, limit=80)
        forward = compute_forward_returns_from_bars(
            timestamp=ts,
            base_price=base_price,
            bars=bars,
            bar_minutes=1,
        )
        enriched_row.update(forward)
        if row.get("underlying_return_30m") in {None, ""}:
            enriched_row["underlying_return_30m"] = forward["fwd_30m_return"]
        enriched.append(enriched_row)
    return enriched


async def enrich_shadow_event_csv(
    *,
    input_path: Path = DEFAULT_SHADOW_EVENT_PATH,
    output_path: Path | None = None,
    fetch_bars: Callable[[str, str, datetime, datetime], Awaitable[list[Bar | Any]]],
) -> list[dict[str, Any]]:
    if not input_path.exists():
        return []
    with input_path.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    enriched = await enrich_shadow_event_rows(rows, fetch_bars=fetch_bars)
    destination = output_path or input_path
    fieldnames = list(
        dict.fromkeys([*SHADOW_EVENT_FIELDS, *[key for row in enriched for key in row]])
    )
    with destination.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(enriched)
    return enriched
