from __future__ import annotations

import asyncio
import json
import logging
from collections import Counter
from dataclasses import asdict, replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from config.settings import IndexReactionConfig, settings
from core.clock import market_clock
from core.models import Direction, OptionType, Regime
from data.execution import execution_broker
from engine.whale_engine import whale_engine
from engines.index_reaction.gamma_regime import (
    GammaProvider,
    build_gamma_provider,
    describe_gamma_snapshot_source,
    refresh_gamma_snapshot_from_uw,
)
from engines.index_reaction.models import (
    GammaRegimeSnapshot,
    IndexEntryDecision,
    PriceZone,
    SessionPositioningSnapshot,
)
from engines.index_reaction.snapshot_builder import build_session_positioning_snapshot
from engines.index_reaction.trigger_engine import explain_index_entry_trigger
from engines.options.live_selection import select_top_option_candidate
from engines.options.models import (
    DirectionDecision,
    MarketBias,
    build_option_quote_from_candidate,
    build_signal_from_candidate,
)
from execution.models import ExecutionIntent
from execution.service import execution_service
from risk.position_sizer import calculate_position_size, max_premium_check
from services.unusual_whales_client import unusual_whales
from services.uw_alert_artifact import (
    index_flow_artifact_symbols,
    load_index_flow_records,
    summarize_index_flow_artifact,
)
from services.uw_parsers import extract_ticker, resolve_strike, row_timestamp
from strategy.options_policy import resolve_options_policy

logger = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")


def _snapshot_dir(config: IndexReactionConfig) -> Path:
    return Path(config.snapshot_directory)


def _parse_time_string(value: str) -> tuple[int, int]:
    hour_str, minute_str = str(value).split(":", 1)
    return int(hour_str), int(minute_str)


def _snapshot_path(config: IndexReactionConfig, trading_day: date) -> Path:
    return _snapshot_dir(config) / f"session_snapshot_{trading_day.strftime('%Y%m%d')}.json"


def _snapshot_row_session_label(row: dict[str, Any]) -> str:
    ts = row_timestamp(row)
    if ts is None:
        return "unknown"
    ts_et = ts.astimezone(ET)
    if ts_et.weekday() >= 5:
        return "off_hours"
    current = ts_et.time()
    if current < time(9, 30):
        return "premarket"
    if current >= time(16, 0):
        return "postmarket"
    return "regular"


def _filter_snapshot_source_rows(
    rows: list[dict[str, Any]],
    *,
    allowed_sessions: tuple[str, ...],
) -> tuple[list[dict[str, Any]], Counter[str], Counter[str]]:
    allowed = {str(item or "").strip().lower() for item in allowed_sessions}
    kept: list[dict[str, Any]] = []
    session_counts: Counter[str] = Counter()
    dropped_counts: Counter[str] = Counter()
    for row in rows:
        label = _snapshot_row_session_label(row)
        session_counts[label] += 1
        if label in allowed:
            kept.append(row)
        else:
            dropped_counts[label] += 1
    return kept, session_counts, dropped_counts


def _serialize_snapshot(snapshot: SessionPositioningSnapshot) -> dict[str, Any]:
    payload = asdict(snapshot)
    payload["created_at"] = snapshot.created_at.isoformat()
    payload["valid_until"] = snapshot.valid_until.isoformat()
    return payload


def _deserialize_zone(row: dict[str, Any]) -> PriceZone:
    return PriceZone(
        level=float(row.get("level") or 0.0),
        strength=float(row.get("strength") or 0.0),
        score=float(row.get("score") or 0.0),
        hit_count=int(row.get("hit_count") or 0),
        kind=str(row.get("kind") or ""),
        dominant_bias=str(row.get("dominant_bias") or "mixed"),
    )


def _deserialize_snapshot(row: dict[str, Any]) -> SessionPositioningSnapshot:
    return SessionPositioningSnapshot(
        symbol=str(row.get("symbol") or "").upper(),
        created_at=datetime.fromisoformat(str(row.get("created_at"))),
        valid_until=datetime.fromisoformat(str(row.get("valid_until"))),
        state=str(row.get("state") or "neutral"),
        confidence=float(row.get("confidence") or 0.0),
        pressure_score=float(row.get("pressure_score") or 0.0),
        bullish_flow_score=float(row.get("bullish_flow_score") or 0.0),
        bearish_flow_score=float(row.get("bearish_flow_score") or 0.0),
        support_zones=tuple(_deserialize_zone(item) for item in row.get("support_zones") or []),
        resistance_zones=tuple(
            _deserialize_zone(item) for item in row.get("resistance_zones") or []
        ),
        market_tide_bias=str(row.get("market_tide_bias") or "unavailable"),
        expiration_profile={
            str(key): int(value) for key, value in dict(row.get("expiration_profile") or {}).items()
        },
        source_flow_count=int(row.get("source_flow_count") or 0),
        source_rows_considered=int(row.get("source_rows_considered") or 0),
        invalid_strike_flow_count=int(row.get("invalid_strike_flow_count") or 0),
        low_score_flow_count=int(row.get("low_score_flow_count") or 0),
        actionable_flow_count=int(row.get("actionable_flow_count") or 0),
        bullish_flow_count=int(row.get("bullish_flow_count") or 0),
        bearish_flow_count=int(row.get("bearish_flow_count") or 0),
        mixed_flow_count=int(row.get("mixed_flow_count") or 0),
        context_only_flow_count=int(row.get("context_only_flow_count") or 0),
        likely_closing_flow_count=int(row.get("likely_closing_flow_count") or 0),
        directional_confidence_profile={
            str(key): int(value)
            for key, value in dict(row.get("directional_confidence_profile") or {}).items()
        },
        opening_confidence_profile={
            str(key): int(value)
            for key, value in dict(row.get("opening_confidence_profile") or {}).items()
        },
        usage_mode_profile={
            str(key): int(value) for key, value in dict(row.get("usage_mode_profile") or {}).items()
        },
        actionability_blocker_profile={
            str(key): int(value)
            for key, value in dict(row.get("actionability_blocker_profile") or {}).items()
        },
        invalidation_reason=str(row.get("invalidation_reason") or ""),
    )


def _merge_zone_sets(
    base_zones: tuple[PriceZone, ...],
    overlay_zones: tuple[PriceZone, ...],
    *,
    top_n: int,
    cluster_width_pct: float,
) -> tuple[PriceZone, ...]:
    merged = list(base_zones)
    for zone in overlay_zones:
        matched_index: int | None = None
        for index, existing in enumerate(merged):
            threshold = max(existing.level * cluster_width_pct, 0.5)
            if abs(existing.level - zone.level) <= threshold:
                matched_index = index
                break
        if matched_index is None:
            merged.append(zone)
            continue

        existing = merged[matched_index]
        total_score = existing.score + zone.score
        weighted_level = (
            ((existing.level * existing.score) + (zone.level * zone.score)) / total_score
            if total_score > 0
            else zone.level
        )
        merged[matched_index] = PriceZone(
            level=round(weighted_level, 2),
            strength=round(min(total_score / 8.0, 1.0), 4),
            score=round(total_score, 4),
            hit_count=existing.hit_count + zone.hit_count,
            kind=existing.kind,
            dominant_bias=zone.dominant_bias
            if zone.score >= existing.score
            else existing.dominant_bias,
        )

    merged.sort(key=lambda item: (item.score, item.hit_count, item.level), reverse=True)
    return tuple(merged[:top_n])


def _build_fallback_zone(
    *,
    level: float,
    kind: str,
    cfg: IndexReactionConfig,
) -> PriceZone:
    return PriceZone(
        level=round(level, 2),
        strength=0.35,
        score=round(max(cfg.min_zone_score, 1.0), 4),
        hit_count=1,
        kind=kind,
        dominant_bias="mixed",
    )


class IndexReactionRuntime:
    def __init__(
        self,
        *,
        config: IndexReactionConfig | None = None,
        gamma_provider: GammaProvider | None = None,
        broker=None,
        uw_client=None,
        execution_service_obj=None,
        candidate_selector=None,
        shared_flow_hydrator=None,
    ) -> None:
        self.config = config or settings.index_reaction
        self._gamma_provider = gamma_provider or build_gamma_provider(self.config)
        self._broker = broker or execution_broker
        self._uw_client = uw_client or unusual_whales
        self._execution_service = execution_service_obj or execution_service
        self._candidate_selector = candidate_selector or select_top_option_candidate
        self._shared_flow_hydrator = (
            shared_flow_hydrator or whale_engine.hydrate_index_flow_artifact
        )
        self._entered_symbols: set[str] = set()
        self._entered_trade_count = 0
        self._state_trading_day: date | None = None
        self._completed_premarket_snapshot_slots: set[str] = set()
        self._completed_intraday_snapshot_slots: set[str] = set()
        self._last_intraday_alert_at: dict[str, datetime] = {}
        self._last_no_trade_signature: dict[str, tuple[str, ...]] = {}
        self._last_gamma_warning_signature: dict[str, str] = {}
        self._last_gamma_refresh_attempt_at: datetime | None = None

    async def close(self) -> None:
        gamma_close = getattr(self._gamma_provider, "close", None)
        if callable(gamma_close):
            maybe_awaitable = gamma_close()
            if asyncio.iscoroutine(maybe_awaitable):
                await maybe_awaitable

        uw_close = getattr(self._uw_client, "close", None)
        if callable(uw_close):
            maybe_awaitable = uw_close()
            if asyncio.iscoroutine(maybe_awaitable):
                await maybe_awaitable

    @property
    def symbols(self) -> tuple[str, ...]:
        return self.config.symbols

    def _reset_daily_state_if_needed(self, now_utc: datetime) -> None:
        trading_day = market_clock.to_et(now_utc).date()
        if self._state_trading_day == trading_day:
            return
        self._state_trading_day = trading_day
        self._entered_symbols.clear()
        self._entered_trade_count = 0
        self._completed_premarket_snapshot_slots.clear()
        self._completed_intraday_snapshot_slots.clear()
        self._last_intraday_alert_at.clear()
        self._last_no_trade_signature.clear()
        self._last_gamma_warning_signature.clear()
        self._last_gamma_refresh_attempt_at = None

    async def _refresh_gamma_snapshot_if_needed(self, now_utc: datetime) -> bool:
        if self.config.gamma_provider != "file":
            return False
        status = describe_gamma_snapshot_source(config=self.config, as_of=now_utc)
        if status.get("exists") and not status.get("warn_stale"):
            return False
        if self._last_gamma_refresh_attempt_at is not None:
            elapsed = (now_utc - self._last_gamma_refresh_attempt_at).total_seconds()
            if elapsed < 3600:
                return False
        self._last_gamma_refresh_attempt_at = now_utc
        try:
            refreshed = await refresh_gamma_snapshot_from_uw(
                uw_client=self._uw_client,
                symbols=self.symbols,
                config=self.config,
                as_of=now_utc,
            )
        except Exception as exc:
            logger.warning("[index_reaction] Failed to refresh gamma snapshot from UW: %s", exc)
            return False
        logger.info(
            "[index_reaction] Refreshed gamma snapshot from UW path=%s generated_at=%s symbols=%s",
            refreshed["path"],
            refreshed["generated_at"],
            list(refreshed["snapshots"].keys()),
        )
        return True

    def _is_entry_window(self, now_et: datetime) -> bool:
        if not market_clock.is_market_open(now_et):
            return False
        if market_clock.is_last_n_minutes(now_et):
            return False
        start_hour, start_minute = _parse_time_string(self.config.entry_start_time)
        end_hour, end_minute = _parse_time_string(self.config.entry_end_time)
        current_minutes = now_et.hour * 60 + now_et.minute
        start_minutes = start_hour * 60 + start_minute
        end_minutes = end_hour * 60 + end_minute
        return start_minutes <= current_minutes <= end_minutes

    def _flow_source_symbols(self, symbol: str) -> tuple[str, ...]:
        normalized = symbol.upper()
        ordered = [normalized]
        if normalized == "SPY":
            for context_symbol in self.config.spy_context_symbols:
                candidate = str(context_symbol or "").strip().upper()
                if candidate and candidate not in ordered:
                    ordered.append(candidate)
        return tuple(ordered)

    def _is_material_intraday_row(
        self,
        *,
        row: dict[str, Any],
        positioning: SessionPositioningSnapshot,
    ) -> bool:
        try:
            premium = float(row.get("total_premium") or 0.0)
        except (TypeError, ValueError):
            premium = 0.0
        if premium >= self.config.material_update_premium:
            return True

        strike = resolve_strike(row)
        if strike is None:
            return False
        all_levels = [
            zone.level for zone in positioning.support_zones + positioning.resistance_zones
        ]
        if not all_levels:
            return True
        lower_bound = min(all_levels)
        upper_bound = max(all_levels)
        threshold = max(
            max(abs(lower_bound), abs(upper_bound)) * self.config.zone_cluster_width_pct, 0.5
        )
        return strike < (lower_bound - threshold) or strike > (upper_bound + threshold)

    def _merge_positioning_snapshots(
        self,
        *,
        base: SessionPositioningSnapshot,
        overlay: SessionPositioningSnapshot,
    ) -> SessionPositioningSnapshot:
        support_zones = _merge_zone_sets(
            base.support_zones,
            overlay.support_zones,
            top_n=self.config.zone_top_n,
            cluster_width_pct=self.config.zone_cluster_width_pct,
        )
        resistance_zones = _merge_zone_sets(
            base.resistance_zones,
            overlay.resistance_zones,
            top_n=self.config.zone_top_n,
            cluster_width_pct=self.config.zone_cluster_width_pct,
        )
        expiration_profile = Counter(base.expiration_profile)
        expiration_profile.update(overlay.expiration_profile)
        overlay_is_actionable = overlay.source_flow_count > 0 and overlay.state != "neutral"
        merged_state = overlay.state if overlay_is_actionable else base.state
        merged_confidence = max(base.confidence, overlay.confidence)
        return replace(
            base,
            state=merged_state,
            confidence=merged_confidence,
            pressure_score=round(base.pressure_score + overlay.pressure_score, 4),
            bullish_flow_score=round(base.bullish_flow_score + overlay.bullish_flow_score, 4),
            bearish_flow_score=round(base.bearish_flow_score + overlay.bearish_flow_score, 4),
            support_zones=support_zones,
            resistance_zones=resistance_zones,
            expiration_profile=dict(expiration_profile),
            source_flow_count=base.source_flow_count + overlay.source_flow_count,
            source_rows_considered=base.source_rows_considered + overlay.source_rows_considered,
            invalidation_reason="snapshot expires, shared UW alerts update zones, or zones materially change",
        )

    async def _build_fallback_positioning_snapshot(
        self,
        *,
        symbol: str,
        price: float,
        now_utc: datetime,
    ) -> SessionPositioningSnapshot | None:
        if price <= 0:
            return None

        support_levels: list[float] = []
        resistance_levels: list[float] = []
        now_et = market_clock.to_et(now_utc)
        get_bars = getattr(self._broker, "get_bars", None)
        if not callable(get_bars):
            return None

        try:
            daily_rows = await get_bars(
                symbol,
                "1Day",
                now_utc - timedelta(days=10),
                now_utc + timedelta(minutes=5),
                limit=5,
            )
        except Exception:
            daily_rows = []
        if not isinstance(daily_rows, list | tuple):
            daily_rows = []

        prior_completed_bar = None
        for bar in sorted(
            daily_rows, key=lambda item: item.timestamp if item is not None else now_utc
        ):
            try:
                bar_et = market_clock.to_et(bar.timestamp)
            except Exception:
                continue
            if bar_et.date() >= now_et.date():
                continue
            prior_completed_bar = bar
        if prior_completed_bar is not None:
            support_levels.append(float(prior_completed_bar.low))
            resistance_levels.append(float(prior_completed_bar.high))

        if market_clock.is_market_open(now_et):
            session_start_et = datetime.combine(now_et.date(), time(9, 30), tzinfo=now_et.tzinfo)
            try:
                intraday_rows = await get_bars(
                    symbol,
                    self.config.bar_timeframe,
                    market_clock.to_utc(session_start_et),
                    now_utc + timedelta(minutes=5),
                    limit=max(int(self.config.bar_lookback_minutes), 30),
                )
            except Exception:
                intraday_rows = []
            if not isinstance(intraday_rows, list | tuple):
                intraday_rows = []

            session_bars = []
            for bar in intraday_rows:
                try:
                    bar_et = market_clock.to_et(bar.timestamp)
                except Exception:
                    continue
                if bar_et.date() != now_et.date():
                    continue
                if bar_et > now_et:
                    continue
                if not market_clock.is_market_open(bar_et):
                    continue
                session_bars.append(bar)

            opening_range_bars = [
                bar
                for bar in session_bars
                if market_clock.to_et(bar.timestamp).time() < time(9, 45)
            ]
            if opening_range_bars:
                support_levels.append(min(float(bar.low) for bar in opening_range_bars))
                resistance_levels.append(max(float(bar.high) for bar in opening_range_bars))

        def _build_zones(levels: list[float], kind: str) -> tuple[PriceZone, ...]:
            deduped: list[float] = []
            for level in sorted(levels):
                threshold = max(abs(level) * self.config.zone_cluster_width_pct, 0.5)
                if deduped and abs(level - deduped[-1]) <= threshold:
                    deduped[-1] = round((deduped[-1] + level) / 2.0, 4)
                else:
                    deduped.append(level)
            return tuple(
                _build_fallback_zone(level=level, kind=kind, cfg=self.config)
                for level in deduped[: self.config.zone_top_n]
            )

        support_zones = _build_zones(support_levels, "support")
        resistance_zones = _build_zones(resistance_levels, "resistance")
        if not support_zones and not resistance_zones:
            return None

        state = "compression" if support_zones and resistance_zones else "neutral"
        confidence = 0.35 if state == "compression" else 0.2
        return SessionPositioningSnapshot(
            symbol=symbol,
            created_at=now_utc,
            valid_until=now_utc + timedelta(hours=self.config.snapshot_ttl_hours),
            state=state,
            confidence=confidence,
            pressure_score=0.0,
            bullish_flow_score=0.0,
            bearish_flow_score=0.0,
            support_zones=support_zones,
            resistance_zones=resistance_zones,
            market_tide_bias="unavailable",
            expiration_profile={},
            source_flow_count=0,
            source_rows_considered=0,
            invalid_strike_flow_count=0,
            low_score_flow_count=0,
            actionable_flow_count=0,
            bullish_flow_count=0,
            bearish_flow_count=0,
            mixed_flow_count=0,
            context_only_flow_count=0,
            likely_closing_flow_count=0,
            directional_confidence_profile={},
            opening_confidence_profile={},
            usage_mode_profile={},
            actionability_blocker_profile={},
            invalidation_reason=(
                "snapshot expires, prior-day/opening-range fallback levels refresh intraday, "
                "or shared UW alerts update zones"
            ),
        )

    def _apply_fallback_positioning_snapshot(
        self,
        *,
        base: SessionPositioningSnapshot,
        fallback: SessionPositioningSnapshot,
    ) -> SessionPositioningSnapshot:
        support_zones = base.support_zones or fallback.support_zones
        resistance_zones = base.resistance_zones or fallback.resistance_zones
        use_fallback_state = (
            base.state == "neutral"
            and base.bullish_flow_score <= 0
            and base.bearish_flow_score <= 0
            and bool(support_zones)
            and bool(resistance_zones)
        )
        return replace(
            base,
            state=fallback.state if use_fallback_state else base.state,
            confidence=max(base.confidence, fallback.confidence),
            support_zones=support_zones,
            resistance_zones=resistance_zones,
            invalidation_reason=(base.invalidation_reason or fallback.invalidation_reason),
        )

    def _gamma_age_hours(
        self,
        *,
        gamma: GammaRegimeSnapshot | None,
        now_utc: datetime,
    ) -> float | None:
        if gamma is None:
            return None
        return max((now_utc - gamma.as_of).total_seconds() / 3600.0, 0.0)

    def _is_gamma_expired(
        self,
        *,
        gamma: GammaRegimeSnapshot | None,
        now_utc: datetime,
    ) -> bool:
        age_hours = self._gamma_age_hours(gamma=gamma, now_utc=now_utc)
        return age_hours is not None and age_hours >= self.config.gamma_max_age_hours

    def _maybe_log_gamma_staleness(
        self,
        *,
        symbol: str,
        gamma: GammaRegimeSnapshot | None,
        now_utc: datetime,
    ) -> list[str]:
        age_hours = self._gamma_age_hours(gamma=gamma, now_utc=now_utc)
        if age_hours is None:
            return []
        reasons: list[str] = []
        if age_hours >= self.config.gamma_warn_age_hours:
            warning_signature = f"{gamma.as_of.isoformat()}|{gamma.regime}|{gamma.provider}"
            if self._last_gamma_warning_signature.get(symbol) != warning_signature:
                self._last_gamma_warning_signature[symbol] = warning_signature
                logger.warning(
                    "[index_reaction] %s gamma snapshot age %.2fh exceeds warn threshold %.2fh (as_of=%s provider=%s regime=%s)",
                    symbol,
                    age_hours,
                    float(self.config.gamma_warn_age_hours),
                    gamma.as_of.isoformat(),
                    gamma.provider,
                    gamma.regime,
                )
            reasons.append(f"gamma_stale={age_hours:.2f}h")
        if age_hours >= self.config.gamma_max_age_hours:
            reasons.append(f"gamma_expired={age_hours:.2f}h")
        return reasons

    def _log_no_trade_reasons(
        self,
        *,
        symbol: str,
        reasons: list[str],
        price: float,
        positioning: SessionPositioningSnapshot,
        gamma: GammaRegimeSnapshot | None,
    ) -> None:
        signature = tuple(sorted(str(reason) for reason in reasons))
        if self._last_no_trade_signature.get(symbol) == signature:
            return
        self._last_no_trade_signature[symbol] = signature
        neutral_diag = ""
        if positioning.state == "neutral":
            neutral_diag = (
                " snapshot_diag="
                f"rows={positioning.source_rows_considered} "
                f"scored={positioning.source_flow_count} "
                f"invalid_strike={positioning.invalid_strike_flow_count} "
                f"low_score={positioning.low_score_flow_count} "
                f"actionable={positioning.actionable_flow_count} "
                f"bullish_rows={positioning.bullish_flow_count} "
                f"bearish_rows={positioning.bearish_flow_count} "
                f"mixed_rows={positioning.mixed_flow_count} "
                f"context_only={positioning.context_only_flow_count} "
                f"likely_closing={positioning.likely_closing_flow_count}"
            )
            if positioning.actionability_blocker_profile:
                neutral_diag += f" blockers={positioning.actionability_blocker_profile}"
            if positioning.directional_confidence_profile:
                neutral_diag += f" directional={positioning.directional_confidence_profile}"
            if positioning.opening_confidence_profile:
                neutral_diag += f" opening={positioning.opening_confidence_profile}"
            if positioning.usage_mode_profile:
                neutral_diag += f" usage={positioning.usage_mode_profile}"
        logger.info(
            "[index_reaction] No trade %s price=%.2f state=%s confidence=%.2f gamma=%s reasons=%s%s",
            symbol,
            price,
            positioning.state,
            positioning.confidence,
            gamma.regime if gamma is not None else "missing",
            list(signature),
            neutral_diag,
        )

    def _build_grouped_flow_rows(
        self,
        *,
        flow_rows: list[dict[str, Any]],
    ) -> tuple[dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]]]:
        grouped: dict[str, list[dict[str, Any]]] = {symbol: [] for symbol in self.symbols}
        for row in flow_rows:
            if not isinstance(row, dict):
                continue
            row_symbol = extract_ticker(row)
            for target_symbol in self.symbols:
                if row_symbol in self._flow_source_symbols(target_symbol):
                    grouped[target_symbol].append(row)
        grouped_summary: dict[str, dict[str, Any]] = {}
        for symbol in self.symbols:
            rows = grouped.get(symbol) or []
            latest_row_ts = max(
                (timestamp for timestamp in (row_timestamp(row) for row in rows) if timestamp),
                default=None,
            )
            grouped_summary[symbol] = {
                "rows": len(rows),
                "latest": latest_row_ts.isoformat() if latest_row_ts is not None else "",
                "sources": list(self._flow_source_symbols(symbol)),
            }
        return grouped, grouped_summary

    def _overlay_shared_intraday_alerts(
        self,
        *,
        symbol: str,
        positioning: SessionPositioningSnapshot,
        price: float,
        now_utc: datetime,
    ) -> SessionPositioningSnapshot:
        newer_than = self._last_intraday_alert_at.get(symbol, positioning.created_at)
        records = load_index_flow_records(
            config=self.config,
            symbols=self._flow_source_symbols(symbol),
            newer_than=newer_than,
        )
        material_rows = [
            row
            for row in records
            if self._is_material_intraday_row(row=row, positioning=positioning)
        ]
        if not material_rows:
            return positioning

        overlay = build_session_positioning_snapshot(
            symbol=symbol,
            flow_rows=material_rows,
            source_symbols=self._flow_source_symbols(symbol),
            underlying_price=price,
            market_tide_rows=None,
            as_of=now_utc,
            config=self.config,
        )
        latest_timestamp = max(
            (
                timestamp
                for timestamp in (row_timestamp(row) for row in material_rows)
                if timestamp is not None
            ),
            default=now_utc,
        )
        self._last_intraday_alert_at[symbol] = latest_timestamp
        logger.info(
            "[index_reaction] Applied %s shared UW alert row(s) to %s intraday overlay",
            len(material_rows),
            symbol,
        )
        return self._merge_positioning_snapshots(base=positioning, overlay=overlay)

    def _active_premarket_snapshot_slot(self, now_et: datetime) -> str | None:
        if not market_clock.is_pre_market(now_et):
            return None

        window_starts = [
            time(*_parse_time_string(value)) for value in self.config.premarket_snapshot_times
        ]
        current_time = now_et.time()
        market_open = time(9, 30)

        for index, start_time in enumerate(window_starts):
            end_time = window_starts[index + 1] if index + 1 < len(window_starts) else market_open
            if start_time <= current_time < end_time:
                return f"{now_et.date().isoformat()}:{start_time.strftime('%H:%M')}"
        return None

    def _should_run_premarket_snapshot(self, now_utc: datetime) -> bool:
        now_et = market_clock.to_et(now_utc)
        slot_key = self._active_premarket_snapshot_slot(now_et)
        if slot_key is None:
            return False
        return slot_key not in self._completed_premarket_snapshot_slots

    def _active_intraday_snapshot_slot(self, now_et: datetime) -> str | None:
        if not market_clock.is_market_open(now_et):
            return None
        if market_clock.is_last_n_minutes(now_et):
            return None
        if not self.config.intraday_snapshot_times:
            return None

        window_starts = [
            time(*_parse_time_string(value)) for value in self.config.intraday_snapshot_times
        ]
        current_time = now_et.time()
        cutoff_time = time(*_parse_time_string(self.config.entry_end_time))

        for index, start_time in enumerate(window_starts):
            end_time = window_starts[index + 1] if index + 1 < len(window_starts) else cutoff_time
            if start_time <= current_time < end_time:
                return f"{now_et.date().isoformat()}:{start_time.strftime('%H:%M')}"
        return None

    def _should_run_intraday_snapshot(self, now_utc: datetime) -> bool:
        now_et = market_clock.to_et(now_utc)
        slot_key = self._active_intraday_snapshot_slot(now_et)
        if slot_key is None:
            return False
        return slot_key not in self._completed_intraday_snapshot_slots

    async def build_and_persist_snapshots(
        self,
        *,
        now: datetime | None = None,
    ) -> dict[str, SessionPositioningSnapshot]:
        now_utc = now or datetime.now(UTC)
        await self._refresh_gamma_snapshot_if_needed(now_utc)
        snapshots = await self._broker.get_snapshots(list(self.symbols))
        newer_than = now_utc - timedelta(hours=self.config.snapshot_lookback_hours)
        flow_rows = load_index_flow_records(
            config=self.config,
            symbols=index_flow_artifact_symbols(self.config),
            newer_than=newer_than,
        )
        hydrated = False
        if not flow_rows:
            hydrated_rows = await self._shared_flow_hydrator()
            if hydrated_rows:
                hydrated = True
                flow_rows = load_index_flow_records(
                    config=self.config,
                    symbols=index_flow_artifact_symbols(self.config),
                    newer_than=newer_than,
                )
        grouped, grouped_summary = self._build_grouped_flow_rows(flow_rows=flow_rows)
        if not hydrated and any(
            (grouped_summary.get(symbol) or {}).get("rows", 0) == 0 for symbol in self.symbols
        ):
            hydrated_rows = await self._shared_flow_hydrator()
            if hydrated_rows:
                flow_rows = load_index_flow_records(
                    config=self.config,
                    symbols=index_flow_artifact_symbols(self.config),
                    newer_than=newer_than,
                )
                grouped, grouped_summary = self._build_grouped_flow_rows(flow_rows=flow_rows)
        flow_summary = summarize_index_flow_artifact(
            config=self.config,
            symbols=index_flow_artifact_symbols(self.config),
        )
        market_tide_raw = await self._uw_client.get_market_tide(interval_5m=True)
        market_tide_rows = market_tide_raw if isinstance(market_tide_raw, list) else []
        logger.info(
            "[index_reaction] Loaded %s shared UW flow row(s) for snapshot build "
            "(artifact_exists=%s latest=%s per_symbol=%s)",
            len(flow_rows),
            flow_summary["exists"],
            flow_summary["latest_timestamp"] or "n/a",
            flow_summary["per_symbol"],
        )

        built: dict[str, SessionPositioningSnapshot] = {}
        for symbol in self.symbols:
            snap = snapshots.get(symbol) if isinstance(snapshots, dict) else None
            price = float(getattr(snap, "last", 0.0) or 0.0)
            if price <= 0:
                continue
            source_rows = grouped.get(symbol) or []
            filtered_rows, session_counts, dropped_counts = _filter_snapshot_source_rows(
                source_rows,
                allowed_sessions=self.config.snapshot_actionable_sessions,
            )
            if dropped_counts:
                logger.info(
                    "[index_reaction] Filtered snapshot rows for %s kept=%s dropped=%s allowed=%s sessions=%s dropped_by_session=%s",
                    symbol,
                    len(filtered_rows),
                    sum(dropped_counts.values()),
                    list(self.config.snapshot_actionable_sessions),
                    dict(session_counts),
                    dict(dropped_counts),
                )
            positioning = build_session_positioning_snapshot(
                symbol=symbol,
                flow_rows=filtered_rows,
                source_symbols=self._flow_source_symbols(symbol),
                underlying_price=price,
                market_tide_rows=market_tide_rows,
                as_of=now_utc,
                config=self.config,
            )
            if (
                not positioning.support_zones
                or not positioning.resistance_zones
                or positioning.state == "neutral"
            ):
                fallback_snapshot = await self._build_fallback_positioning_snapshot(
                    symbol=symbol,
                    price=price,
                    now_utc=now_utc,
                )
                if fallback_snapshot is not None:
                    original_state = positioning.state
                    original_support_count = len(positioning.support_zones)
                    original_resistance_count = len(positioning.resistance_zones)
                    positioning = self._apply_fallback_positioning_snapshot(
                        base=positioning,
                        fallback=fallback_snapshot,
                    )
                    if (
                        positioning.state != original_state
                        or len(positioning.support_zones) != original_support_count
                        or len(positioning.resistance_zones) != original_resistance_count
                    ):
                        logger.info(
                            "[index_reaction] Applied fallback structure for %s state=%s support=%s resistance=%s",
                            symbol,
                            positioning.state,
                            len(positioning.support_zones),
                            len(positioning.resistance_zones),
                        )
            built[symbol] = positioning

        path = _snapshot_path(self.config, market_clock.to_et(now_utc).date())
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "generated_at": now_utc.isoformat(),
            "snapshots": {
                symbol: _serialize_snapshot(snapshot) for symbol, snapshot in built.items()
            },
        }
        path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        logger.info("[index_reaction] Persisted %s session snapshot(s) to %s", len(built), path)
        logger.info("[index_reaction] Snapshot build flow summary: %s", grouped_summary)
        return built

    def load_snapshots(
        self, *, now: datetime | None = None
    ) -> dict[str, SessionPositioningSnapshot]:
        now_utc = now or datetime.now(UTC)
        path = _snapshot_path(self.config, market_clock.to_et(now_utc).date())
        if not path.exists():
            return {}
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        snapshots_payload = payload.get("snapshots")
        if not isinstance(snapshots_payload, dict):
            return {}
        loaded: dict[str, SessionPositioningSnapshot] = {}
        stale_symbols: list[str] = []
        for symbol, snapshot in snapshots_payload.items():
            if not isinstance(snapshot, dict):
                continue
            deserialized = _deserialize_snapshot(snapshot)
            if deserialized.valid_until <= now_utc:
                stale_symbols.append(str(symbol).upper())
                continue
            loaded[str(symbol).upper()] = deserialized
        if stale_symbols:
            logger.info(
                "[index_reaction] Ignoring stale snapshot(s) for %s from %s",
                stale_symbols,
                path,
            )
        return loaded

    async def _fetch_recent_bars(self, symbol: str, now_utc: datetime):
        start = now_utc - timedelta(minutes=self.config.bar_lookback_minutes)
        timeframe = self.config.bar_timeframe
        if self._broker.__class__.__name__.lower().startswith("ibkr") and timeframe == "1Min":
            timeframe = "1 min"
        return await self._broker.get_bars(
            symbol,
            timeframe,
            start,
            now_utc,
            limit=max(self.config.volume_lookback_bars + self.config.confirmation_bars, 10),
        )

    def _build_direction_decision(self, option_type: str, confidence: float) -> DirectionDecision:
        bias = MarketBias.BULLISH if option_type == "call" else MarketBias.BEARISH
        return DirectionDecision(
            bias=bias,
            confidence=confidence,
            reasons=["index_reaction_trigger"],
            structural_bias=bias,
            vix_level=0.0,
        )

    def _map_gamma_regime(self, gamma: GammaRegimeSnapshot | None) -> Regime:
        if gamma is None:
            return Regime.UNKNOWN
        if gamma.regime == "trend":
            return Regime.HIGH_VOL
        if gamma.regime in {"range", "pin"}:
            return Regime.LOW_VOL
        return Regime.UNKNOWN

    async def execute_decision(
        self,
        *,
        decision: IndexEntryDecision,
        positioning: SessionPositioningSnapshot,
        gamma: GammaRegimeSnapshot | None,
        price: float,
        now: datetime | None = None,
        dry_run: bool | None = None,
    ) -> bool:
        current_time = now or datetime.now(UTC)
        self._reset_daily_state_if_needed(current_time)
        if self._entered_trade_count >= self.config.max_trades_per_day:
            return False
        if decision.symbol in self._entered_symbols:
            return False

        candidate = await self._candidate_selector(
            broker=self._broker,
            ticker=decision.symbol,
            option_type=OptionType.CALL if decision.option_type == "call" else OptionType.PUT,
            underlying_price=price,
            setup_score=max(decision.confidence, 0.55),
            setup_reasons=[decision.reason],
        )
        return await self._execute_with_candidate(
            candidate=candidate,
            decision=decision,
            positioning=positioning,
            gamma=gamma,
            price=price,
            now=now,
            dry_run=dry_run,
        )

    async def _execute_with_candidate(
        self,
        *,
        candidate,
        decision: IndexEntryDecision,
        positioning: SessionPositioningSnapshot,
        gamma: GammaRegimeSnapshot | None,
        price: float,
        now: datetime | None = None,
        dry_run: bool | None = None,
    ) -> bool:
        if candidate is None:
            logger.info("[index_reaction] No option candidate matched for %s", decision.symbol)
            return False

        signal_decision = self._build_direction_decision(decision.option_type, decision.confidence)
        signal = build_signal_from_candidate(
            candidate=candidate,
            decision=signal_decision,
            regime=self._map_gamma_regime(gamma),
        )
        signal.direction = Direction.LONG
        signal.fingerprint.update(
            {
                "strategy_engine": "index_reaction",
                "snapshot_state": positioning.state,
                "pressure_score": positioning.pressure_score,
                "reference_level": decision.reference_level,
                "gamma_regime": gamma.regime if gamma is not None else "unavailable",
                "gamma_flip_level": gamma.flip_level if gamma is not None else None,
                "setup_type": "impulse",
                "underlying_price": price,
            }
        )

        quote = build_option_quote_from_candidate(candidate)
        policy = resolve_options_policy(settings_obj=settings)
        account = await self._broker.get_account()
        now_et = market_clock.to_et(now or datetime.now(UTC))
        mode_multiplier = self.config.after_2pm_size_mult if now_et.hour >= 14 else 1.0
        stop_pct = (
            policy.decay_stop_short_dte_pct if quote.dte <= 14 else policy.decay_stop_mid_dte_pct
        )
        size_result = calculate_position_size(
            account_value=float(account.equity or 0.0),
            entry_price=quote.ask,
            stop_price=quote.ask * max(0.0, 1.0 - stop_pct),
            spread_cost=max(quote.ask - quote.bid, 0.0),
            regime_multiplier=1.0,
            max_risk_pct=policy.max_risk_per_trade_pct,
            mode_multiplier=mode_multiplier,
            leg="options_entry",
        )
        if size_result.contracts <= 0:
            logger.info(
                "[index_reaction] Size blocked for %s: %s",
                decision.symbol,
                size_result.reason or "no contracts",
            )
            return False
        passes_premium, premium_reason = max_premium_check(
            size_result.contracts,
            quote.ask,
            float(account.equity or 0.0),
        )
        if not passes_premium:
            logger.info(
                "[index_reaction] Premium cap blocked %s: %s", decision.symbol, premium_reason
            )
            return False

        is_dry_run = self.config.dry_run if dry_run is None else dry_run
        if is_dry_run:
            self._entered_symbols.add(decision.symbol)
            self._entered_trade_count += 1
            logger.info(
                "[index_reaction] DRY RUN entry %s %s %sx %s %.2f exp=%s",
                decision.symbol,
                quote.option_type.value,
                size_result.contracts,
                decision.reason,
                quote.strike,
                quote.expiry,
            )
            return True

        intent = ExecutionIntent(
            signal=signal,
            asset_class="option",
            quantity=size_result.contracts,
            current_price=quote.mid,
            option_quote=quote,
            risk_budget=size_result.risk_budget,
            allocation_reason=f"index_reaction:{decision.reason}",
            leg="options_entry",
        )
        result = await self._execution_service.execute(intent)
        if result.success:
            self._entered_symbols.add(decision.symbol)
            self._entered_trade_count += 1
        return result.success

    async def run_cycle(
        self,
        *,
        now: datetime | None = None,
        dry_run: bool | None = None,
    ) -> list[IndexEntryDecision]:
        now_utc = now or datetime.now(UTC)
        self._reset_daily_state_if_needed(now_utc)
        now_et = market_clock.to_et(now_utc)
        if not self._is_entry_window(now_et):
            return []
        await self._refresh_gamma_snapshot_if_needed(now_utc)

        positioning_map: dict[str, SessionPositioningSnapshot]
        if self._should_run_intraday_snapshot(now_utc):
            positioning_map = await self.build_and_persist_snapshots(now=now_utc)
            slot_key = self._active_intraday_snapshot_slot(now_et)
            if slot_key is not None and positioning_map:
                self._completed_intraday_snapshot_slots.add(slot_key)
        else:
            positioning_map = self.load_snapshots(now=now_utc)
            expected_symbols = {symbol.upper() for symbol in self.symbols}
            if not positioning_map or any(
                symbol not in positioning_map for symbol in expected_symbols
            ):
                positioning_map = await self.build_and_persist_snapshots(now=now_utc)

        stock_snapshots = await self._broker.get_snapshots(list(self.symbols))
        decisions: list[IndexEntryDecision] = []
        for symbol in self.symbols:
            positioning = positioning_map.get(symbol)
            snapshot = stock_snapshots.get(symbol) if isinstance(stock_snapshots, dict) else None
            if positioning is None or snapshot is None or float(snapshot.last or 0.0) <= 0:
                continue
            positioning = self._overlay_shared_intraday_alerts(
                symbol=symbol,
                positioning=positioning,
                price=float(snapshot.last),
                now_utc=now_utc,
            )
            bars = await self._fetch_recent_bars(symbol, now_utc)
            gamma = await self._gamma_provider.get_snapshot(
                symbol=symbol,
                price=float(snapshot.last),
                as_of=now_utc,
            )
            gamma_reasons = self._maybe_log_gamma_staleness(
                symbol=symbol,
                gamma=gamma,
                now_utc=now_utc,
            )
            if self._is_gamma_expired(gamma=gamma, now_utc=now_utc):
                self._log_no_trade_reasons(
                    symbol=symbol,
                    reasons=gamma_reasons or ["gamma_expired"],
                    price=float(snapshot.last),
                    positioning=positioning,
                    gamma=gamma,
                )
                continue
            decision, trigger_reasons = explain_index_entry_trigger(
                positioning=positioning,
                gamma=gamma,
                snapshot=snapshot,
                recent_bars=bars,
                config=self.config,
            )
            if decision is None:
                self._log_no_trade_reasons(
                    symbol=symbol,
                    reasons=[*gamma_reasons, *trigger_reasons] or ["no_trigger"],
                    price=float(snapshot.last),
                    positioning=positioning,
                    gamma=gamma,
                )
                continue
            self._last_no_trade_signature.pop(symbol, None)
            executed = await self.execute_decision(
                decision=decision,
                positioning=positioning,
                gamma=gamma,
                price=float(snapshot.last),
                now=now_utc,
                dry_run=dry_run,
            )
            if executed:
                decisions.append(decision)
        return decisions

    async def run_forever(self, *, dry_run: bool | None = None) -> None:
        while True:
            now_utc = datetime.now(UTC)
            self._reset_daily_state_if_needed(now_utc)
            now_et = market_clock.to_et(now_utc)
            if not market_clock.is_market_open(now_et):
                if market_clock.is_pre_market(now_et):
                    if self._should_run_premarket_snapshot(now_utc):
                        await self.build_and_persist_snapshots(now=now_utc)
                        slot_key = self._active_premarket_snapshot_slot(now_et)
                        if slot_key is not None:
                            self._completed_premarket_snapshot_slots.add(slot_key)
                await asyncio.sleep(self.config.poll_interval_sec)
                continue
            await self.run_cycle(now=now_utc, dry_run=dry_run)
            await asyncio.sleep(self.config.poll_interval_sec)
